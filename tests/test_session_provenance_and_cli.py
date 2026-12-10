"""Tests for session/role provenance tracking, worker self-approval refusal, and review CLI."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from kanban_doctor import run_doctor
from kanbanger import cli
from kanbanger import tools as tools_mod
from kanbanger.server import create_server
from sync_kanban import (
    ConfigurationError,
    GitHubAPIError,
    GitHubClient,
    LocalBoard,
    StateManager,
    Syncer,
    build_sync_plan,
    _flatten_local_tasks,
)


_BOARD_TEMPLATE = """\
# Test Kanban

## BACKLOG

## TODO

## DOING

## REVIEW

## DONE
"""


def _write_board(directory: Path, extra_review: str | None = None) -> Path:
    board = directory / "_kanban.md"
    text = _BOARD_TEMPLATE
    if extra_review:
        text = text.replace("## REVIEW\n", f"## REVIEW\n*   [ ] {extra_review}\n", 1)
    board.write_text(text, encoding="utf-8")
    return board


# ---------------------------------------------------------------------------
# 1. Legacy zero-metadata compatibility & sync_kanban compatibility
# ---------------------------------------------------------------------------


def test_legacy_zero_metadata_calls_never_create_or_touch_sidecar(
    registered_tools, kanban_workspace: Path
):
    sidecar = kanban_workspace / ".kanban.json"
    assert not sidecar.exists()

    assert "Successfully added" in registered_tools["add_task"]("Legacy task", "TODO", "details")
    assert not sidecar.exists()

    assert "Successfully moved" in registered_tools["move_task"]("Legacy task", "TODO", "DOING")
    assert not sidecar.exists()

    proposed = json.loads(registered_tools["propose_done"]("Legacy task"))
    assert proposed["success"] is True
    assert not sidecar.exists()

    verbose = json.loads(registered_tools["list_tasks"](verbose=True))
    assert verbose["REVIEW"] == [{"title": "Legacy task", "description": "details"}]

    approved = json.loads(registered_tools["approve_done"]("Legacy task"))
    assert approved["success"] is True
    assert not sidecar.exists()


def test_legacy_calls_preserve_existing_sync_sidecar_byte_for_byte(
    registered_tools, kanban_workspace: Path
):
    registered_tools["add_task"]("Synced task", "DOING")
    state = StateManager(str(kanban_workspace / "_kanban.md"))
    state.set_project_info("R_repo", "PVT_proj")
    state.update_task("Synced task", "PVTI_123", "InProgress")
    state.save()

    sidecar = kanban_workspace / ".kanban.json"
    before = sidecar.read_bytes()

    assert json.loads(registered_tools["propose_done"]("Synced task"))["success"] is True
    assert json.loads(registered_tools["approve_done"]("Synced task"))["success"] is True
    assert sidecar.read_bytes() == before


def test_sync_kanban_compatible_with_provenance_alongside_item_id_and_status(
    registered_tools, kanban_workspace: Path
):
    state = StateManager(str(kanban_workspace / "_kanban.md"))
    state.set_project_info("R_repo", "PVT_proj")
    state.update_task("Tracked task", "PVTI_abc", "Todo")
    state.save()

    registered_tools["add_task"](
        "Tracked task",
        "TODO",
        session_id="worker-1",
        role="worker",
        stage="S1",
        model="gemini-2.5-pro",
    )
    registered_tools["move_task"](
        "Tracked task",
        "TODO",
        "DOING",
        session_id="worker-1",
        role="worker",
    )
    registered_tools["propose_done"](
        "Tracked task",
        session_id="worker-1",
        role="worker",
        model="gemini-2.5-pro",
    )

    reloaded = StateManager(str(kanban_workspace / "_kanban.md"))
    loaded_data = reloaded.load(read_only=True)
    record = loaded_data["tasks"]["Tracked task"]
    assert record["item_id"] == "PVTI_abc"
    assert record["status"] == "Todo"
    assert record["assigned_session"] == "worker-1"
    assert record["stage"] == "S1"
    assert record["proposed_by"]["session_id"] == "worker-1"

    local_flat = _flatten_local_tasks(LocalBoard(str(kanban_workspace / "_kanban.md")).parse())
    plan = build_sync_plan(local_flat, loaded_data["tasks"])
    assert plan == {
        "operations": [
            {
                "action": "UPDATE",
                "title": "Tracked task",
                "from_status": "Todo",
                "to_status": "Review",
                "item_id": "PVTI_abc",
            }
        ],
        "summary": {"create": 0, "update": 1, "archive": 0},
    }

    # Updating remote status preserves local provenance fields.
    reloaded.update_task("Tracked task", "PVTI_abc", "Review")
    reloaded.save()
    after_sync = StateManager(str(kanban_workspace / "_kanban.md")).load(read_only=True)
    assert after_sync["tasks"]["Tracked task"]["status"] == "Review"
    assert after_sync["tasks"]["Tracked task"]["assigned_session"] == "worker-1"
    assert after_sync["tasks"]["Tracked task"]["proposed_by"]["session_id"] == "worker-1"


def test_unsynced_provenance_records_remain_compatible_with_dry_run_sync_and_doctor(
    registered_tools, kanban_workspace: Path
):
    registered_tools["add_task"](
        "Local task",
        "DOING",
        session_id="sess-local",
        role="worker",
        stage="S2",
        model="claude-sonnet",
    )
    preview = json.loads(registered_tools["sync_to_github"](dry_run=True))
    assert preview["success"] is True
    assert preview["plan"]["operations"] == [
        {
            "action": "CREATE",
            "title": "Local task",
            "from_status": None,
            "to_status": "InProgress",
            "item_id": None,
        }
    ]

    sync_status = json.loads(registered_tools["get_sync_status"]())
    assert sync_status["synced_tasks"] == 0
    assert sync_status["github_items"] == []
    assert sync_status["github_item_ids"] == []

    report = run_doctor(kanban_workspace, no_network=True, local_only_flag=True)
    schema_checks = [r for r in report.results if r.name == ".kanban.json schema"]
    assert len(schema_checks) == 1
    assert schema_checks[0].status == "PASS"


# ---------------------------------------------------------------------------
# 2. Full lifecycle provenance persistence & list_tasks(verbose=True)
# ---------------------------------------------------------------------------


def test_full_approval_lifecycle_provenance_and_verbose_listing(
    registered_tools, kanban_workspace: Path
):
    registered_tools["add_task"](
        "[GATE S1] Coverage Check",
        "TODO",
        "4-plane evidence",
        session_id="sess-dispatch",
        role="steward",
        stage="S1",
        model="gemini-2.5-pro",
    )
    registered_tools["move_task"](
        "[GATE S1] Coverage Check",
        "TODO",
        "DOING",
        session_id="sess-worker-1",
        role="worker",
        model="gemini-2.5-flash",
    )
    proposed = json.loads(
        registered_tools["propose_done"](
            "[GATE S1] Coverage Check",
            session_id="sess-worker-1",
            role="worker",
            model="gemini-2.5-flash",
        )
    )
    assert proposed["success"] is True

    verbose_review = json.loads(
        registered_tools["list_tasks"](column="REVIEW", verbose=True)
    )["REVIEW"]
    assert len(verbose_review) == 1
    card = verbose_review[0]
    assert card["title"] == "[GATE S1] Coverage Check"
    assert card["description"] == "4-plane evidence"
    assert card["assigned_session"] == "sess-worker-1"
    assert card["role"] == "worker"
    assert card["stage"] == "S1"
    assert card["model"] == "gemini-2.5-flash"
    assert card["updated_at"].endswith("Z")
    assert card["proposed_by"]["session_id"] == "sess-worker-1"
    assert card["proposed_by"]["role"] == "worker"
    assert card["proposed_by"]["model"] == "gemini-2.5-flash"
    assert card["proposed_by"]["at"].endswith("Z")

    approved = json.loads(
        registered_tools["approve_done"](
            "[GATE S1] Coverage Check",
            session_id="sess-pm-9",
            role="pm",
        )
    )
    assert approved["success"] is True

    state = json.loads((kanban_workspace / ".kanban.json").read_text(encoding="utf-8"))
    stored = state["tasks"]["[GATE S1] Coverage Check - 4-plane evidence"]
    assert stored["assigned_session"] == "sess-worker-1"
    assert stored["stage"] == "S1"
    assert stored["proposed_by"]["session_id"] == "sess-worker-1"
    assert stored["approved_by"]["session_id"] == "sess-pm-9"
    assert stored["approved_by"]["role"] == "pm"
    assert stored["approved_by"]["at"].endswith("Z")


def test_full_rejection_lifecycle_provenance_and_verbose_listing(
    registered_tools, kanban_workspace: Path
):
    registered_tools["add_task"](
        "Draft synthesis",
        "DOING",
        session_id="sess-worker-2",
        role="worker",
        stage="S2",
        model="claude-sonnet",
    )
    assert json.loads(
        registered_tools["propose_done"](
            "Draft synthesis",
            session_id="sess-worker-2",
            role="worker",
            model="claude-sonnet",
        )
    )["success"] is True

    rejected = json.loads(
        registered_tools["reject_review"](
            "Draft synthesis",
            reason="Missing contradiction check",
            session_id="sess-human-1",
            role="human_principal",
        )
    )
    assert rejected["success"] is True
    assert rejected["rework"]["title"] == "Rework: Draft synthesis"

    todo_verbose = json.loads(
        registered_tools["list_tasks"](column="TODO", verbose=True)
    )["TODO"]
    assert len(todo_verbose) == 1
    assert todo_verbose[0]["title"] == "Rework: Draft synthesis"
    assert "Missing contradiction check" in (todo_verbose[0]["description"] or "")

    state = json.loads((kanban_workspace / ".kanban.json").read_text(encoding="utf-8"))
    rewritten_key = (
        "Draft synthesis - REJECTED: Missing contradiction check; "
        "rework: Rework: Draft synthesis"
    )
    assert "Draft synthesis" not in state["tasks"]
    stored = state["tasks"][rewritten_key]
    assert stored["assigned_session"] == "sess-worker-2"
    assert stored["proposed_by"]["session_id"] == "sess-worker-2"
    assert stored["rejected_by"] == {
        "session_id": "sess-human-1",
        "role": "human_principal",
        "reason": "Missing contradiction check",
        "at": stored["rejected_by"]["at"],
    }
    assert stored["rejected_by"]["at"].endswith("Z")

    done_verbose = json.loads(
        registered_tools["list_tasks"](column="DONE", verbose=True)
    )["DONE"]
    assert done_verbose[0]["title"] == "Draft synthesis"
    assert done_verbose[0]["rejected_by"]["reason"] == "Missing contradiction check"


# ---------------------------------------------------------------------------
# 3. Worker self-approval & worker-role refusal
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_role", ["worker", "clean_room_worker", "author", "ideator", ""])
def test_worker_role_refused_on_approve_and_reject_without_mutating_files(
    registered_tools, kanban_workspace: Path, bad_role: str
):
    registered_tools["add_task"](
        "Guarded task",
        "DOING",
        session_id="sess-w1",
        role="worker",
    )
    registered_tools["propose_done"]("Guarded task", session_id="sess-w1", role="worker")

    board_path = kanban_workspace / "_kanban.md"
    state_path = kanban_workspace / ".kanban.json"
    board_before = board_path.read_bytes()
    state_before = state_path.read_bytes()

    # Another session carrying a worker role cannot approve or reject.
    approve_res = json.loads(
        registered_tools["approve_done"](
            "Guarded task", session_id="sess-other", role=bad_role
        )
    )
    assert approve_res["success"] is False
    assert approve_res["error_code"] == "unauthorized_worker_approval"
    assert board_path.read_bytes() == board_before
    assert state_path.read_bytes() == state_before

    reject_res = json.loads(
        registered_tools["reject_review"](
            "Guarded task",
            reason="Attempted worker reject",
            session_id="sess-other",
            role=bad_role,
        )
    )
    assert reject_res["success"] is False
    assert reject_res["error_code"] == "unauthorized_worker_approval"
    assert board_path.read_bytes() == board_before
    assert state_path.read_bytes() == state_before

    move_res = json.loads(
        registered_tools["move_task"](
            "Guarded task",
            "REVIEW",
            "DONE",
            session_id="sess-other",
            role=bad_role,
        )
    )
    assert move_res["success"] is False
    assert move_res["error_code"] == "unauthorized_worker_approval"
    assert board_path.read_bytes() == board_before
    assert state_path.read_bytes() == state_before


def test_matching_session_id_refused_even_when_role_is_none_or_spoofed_pm(
    registered_tools, kanban_workspace: Path
):
    registered_tools["add_task"]("Assigned task", "DOING", session_id="sess-assign")
    registered_tools["propose_done"]("Assigned task", session_id="sess-propose")

    board_path = kanban_workspace / "_kanban.md"
    state_path = kanban_workspace / ".kanban.json"
    board_before = board_path.read_bytes()
    state_before = state_path.read_bytes()

    for caller_sid in ("sess-assign", "sess-propose"):
        for spoof_role in (None, "pm", "human", "human_principal"):
            res_approve = json.loads(
                registered_tools["approve_done"](
                    "Assigned task", session_id=caller_sid, role=spoof_role
                )
            )
            assert res_approve["success"] is False
            assert res_approve["error_code"] == "unauthorized_worker_approval"

            res_reject = json.loads(
                registered_tools["reject_review"](
                    "Assigned task",
                    reason="self reject attempt",
                    session_id=caller_sid,
                    role=spoof_role,
                )
            )
            assert res_reject["success"] is False
            assert res_reject["error_code"] == "unauthorized_worker_approval"

    assert board_path.read_bytes() == board_before
    assert state_path.read_bytes() == state_before

    # human_cli explicitly overrides matching session_id per specification.
    cli_override = json.loads(
        registered_tools["approve_done"](
            "Assigned task", session_id="sess-assign", role="human_cli"
        )
    )
    assert cli_override["success"] is True


@pytest.mark.parametrize("good_role", ["human", "HUMAN", "human_cli", "Human_Principal", "PM"])
def test_authorized_reviewer_roles_succeed_case_insensitively(
    registered_tools, kanban_workspace: Path, good_role: str
):
    title = f"Task for {good_role}"
    registered_tools["add_task"](title, "DOING", session_id="worker-99", role="worker")
    registered_tools["propose_done"](title, session_id="worker-99", role="worker")

    res = json.loads(
        registered_tools["approve_done"](
            title, session_id="reviewer-1", role=good_role
        )
    )
    assert res["success"] is True


def test_fastmcp_server_accepts_provenance_and_enforces_worker_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    _write_board(tmp_path)
    monkeypatch.setenv("KANBANGER_WORKSPACE", str(tmp_path))
    server = create_server()

    def call(name: str, arguments: dict) -> str:
        out = asyncio.run(server.call_tool(name, arguments))
        blocks = out[0] if isinstance(out, tuple) else out
        return "\n".join(b.text for b in blocks if hasattr(b, "text"))

    call("add_task", {
        "title": "Wire task",
        "column": "DOING",
        "session_id": "wire-worker",
        "role": "worker",
    })
    assert json.loads(call("propose_done", {
        "title": "Wire task",
        "session_id": "wire-worker",
        "role": "worker",
    }))["success"] is True

    denied = json.loads(call("approve_done", {
        "title": "Wire task",
        "session_id": "wire-worker",
    }))
    assert denied["success"] is False
    assert denied["error_code"] == "unauthorized_worker_approval"

    allowed = json.loads(call("approve_done", {
        "title": "Wire task",
        "role": "human",
    }))
    assert allowed["success"] is True


# ---------------------------------------------------------------------------
# 4. CLI subcommands: approve, reject, list & workspace binding isolation
# ---------------------------------------------------------------------------


def test_cli_approve_stamps_human_cli_and_moves_to_done(
    tmp_path: Path, capsys: pytest.CaptureFixture
):
    _write_board(tmp_path, extra_review="Gate S2")

    rc = cli.main(["approve", "Gate S2", "--project-dir", str(tmp_path)])
    captured = capsys.readouterr()

    assert rc == 0
    assert captured.err == ""
    payload = json.loads(captured.out)
    assert payload["success"] is True
    assert payload["task"]["to_column"] == "DONE"

    board_text = (tmp_path / "_kanban.md").read_text(encoding="utf-8")
    assert "*   [x] Gate S2" in board_text.split("## DONE")[1]

    state = json.loads((tmp_path / ".kanban.json").read_text(encoding="utf-8"))
    assert state["tasks"]["Gate S2"]["approved_by"]["role"] == "human_cli"
    assert state["tasks"]["Gate S2"]["approved_by"]["session_id"] is None
    assert state["tasks"]["Gate S2"]["approved_by"]["at"].endswith("Z")


def test_cli_approve_returns_exit_1_on_missing_task_wrong_column_or_missing_board(
    tmp_path: Path, capsys: pytest.CaptureFixture
):
    empty_dir = tmp_path / "no_board"
    empty_dir.mkdir()
    assert cli.main(["approve", "Anything", "--project-dir", str(empty_dir)]) == 1
    assert json.loads(capsys.readouterr().err)["error_code"] == "kanban_not_found"

    assert cli.main(["approve", "Anything", "--project-dir", str(tmp_path / "missing_dir")]) == 1
    assert "ERROR:" in capsys.readouterr().err

    proj = tmp_path / "proj"
    proj.mkdir()
    board = _write_board(proj)
    board.write_text(
        board.read_text(encoding="utf-8").replace("## DOING\n", "## DOING\n*   [ ] In flight\n", 1),
        encoding="utf-8",
    )

    assert cli.main(["approve", "Missing task", "--project-dir", str(proj)]) == 1
    assert json.loads(capsys.readouterr().err)["error_code"] == "task_not_found"

    assert cli.main(["approve", "In flight", "--project-dir", str(proj)]) == 1
    assert json.loads(capsys.readouterr().err)["error_code"] == "invalid_state"


def test_cli_reject_stamps_human_cli_spawns_rework_and_validates_reason(
    tmp_path: Path, capsys: pytest.CaptureFixture
):
    board_path = _write_board(tmp_path, extra_review="Gate S3")
    sidecar_path = tmp_path / ".kanban.json"
    board_before = board_path.read_bytes()
    assert not sidecar_path.exists()

    # Missing or blank --reason returns exit code 1 without mutating the board or sidecar.
    assert cli.main(["reject", "Gate S3", "--project-dir", str(tmp_path)]) == 1
    assert json.loads(capsys.readouterr().err)["error_code"] == "missing_reason"
    assert board_path.read_bytes() == board_before
    assert not sidecar_path.exists()

    assert cli.main(["reject", "Gate S3", "--reason", "   ", "--project-dir", str(tmp_path)]) == 1
    assert json.loads(capsys.readouterr().err)["error_code"] == "missing_reason"
    assert board_path.read_bytes() == board_before
    assert not sidecar_path.exists()

    rc = cli.main([
        "reject",
        "Gate S3",
        "--reason",
        "Need blinded stream C",
        "--project-dir",
        str(tmp_path),
    ])
    captured = capsys.readouterr()
    assert rc == 0
    assert captured.err == ""
    payload = json.loads(captured.out)
    assert payload["success"] is True
    assert payload["rework"]["title"] == "Rework: Gate S3"
    assert payload["rework"]["column"] == "TODO"

    assert cli.main(["list", "--column", "TODO", "--verbose", "--project-dir", str(tmp_path)]) == 0
    todo_payload = json.loads(capsys.readouterr().out)
    assert list(todo_payload.keys()) == ["TODO"]
    assert len(todo_payload["TODO"]) == 1
    assert todo_payload["TODO"][0]["title"] == "Rework: Gate S3"
    assert "Need blinded stream C" in (todo_payload["TODO"][0]["description"] or "")

    state = json.loads(sidecar_path.read_text(encoding="utf-8"))
    rewritten_gate = (
        "Gate S3 - REJECTED: Need blinded stream C; rework: Rework: Gate S3"
    )
    assert state["tasks"][rewritten_gate]["rejected_by"]["role"] == "human_cli"
    assert state["tasks"][rewritten_gate]["rejected_by"]["reason"] == "Need blinded stream C"


def test_cli_list_filters_columns_and_surfaces_verbose_provenance(
    tmp_path: Path, capsys: pytest.CaptureFixture
):
    _write_board(tmp_path, extra_review="Review item")
    cli.main(["approve", "Review item", "--project-dir", str(tmp_path)])
    capsys.readouterr()

    assert cli.main(["list", "--column", "DONE", "--verbose", "--project-dir", str(tmp_path)]) == 0
    filtered = json.loads(capsys.readouterr().out)
    assert list(filtered.keys()) == ["DONE"]
    done_list = filtered["DONE"]
    assert len(done_list) == 1
    assert done_list[0]["title"] == "Review item"
    assert done_list[0]["approved_by"]["role"] == "human_cli"

    assert cli.main(["list", "--column", "BOGUS", "--project-dir", str(tmp_path)]) == 1
    assert json.loads(capsys.readouterr().err)["error_code"] == "invalid_column"


def test_cli_project_dir_overrides_ambient_kanbanger_workspace_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
):
    board_a = tmp_path / "board_a"
    board_b = tmp_path / "board_b"
    board_b_sub = board_b / "nested" / "dir"
    board_a.mkdir()
    board_b_sub.mkdir(parents=True)

    _write_board(board_a, extra_review="Shared Gate")
    _write_board(board_b, extra_review="Shared Gate")
    board_a_before = (board_a / "_kanban.md").read_bytes()

    # Pin KANBANGER_WORKSPACE to board_a, then target board_b via --project-dir.
    monkeypatch.setenv("KANBANGER_WORKSPACE", str(board_a))
    rc = cli.main(["approve", "Shared Gate", "--project-dir", str(board_b_sub)])
    capsys.readouterr()

    assert rc == 0
    assert (board_a / "_kanban.md").read_bytes() == board_a_before
    assert not (board_a / ".kanban.json").exists()
    assert "*   [x] Shared Gate" in (board_b / "_kanban.md").read_text(encoding="utf-8").split("## DONE")[1]
    assert os.environ["KANBANGER_WORKSPACE"] == str(board_a)

    # Without --project-dir and with KANBANGER_WORKSPACE unset, cwd walk-up resolves board_a.
    monkeypatch.delenv("KANBANGER_WORKSPACE", raising=False)
    a_sub = board_a / "child"
    a_sub.mkdir()
    monkeypatch.chdir(a_sub)
    assert cli.main(["approve", "Shared Gate"]) == 0
    capsys.readouterr()
    assert "*   [x] Shared Gate" in (board_a / "_kanban.md").read_text(encoding="utf-8").split("## DONE")[1]


def test_cli_subprocess_exit_codes_and_lock_file_creation(tmp_path: Path):
    _write_board(tmp_path, extra_review="Subprocess task")
    repo_root = Path(__file__).resolve().parents[1]
    env = dict(os.environ)
    env["PYTHONUTF8"] = "1"
    env.pop("KANBANGER_WORKSPACE", None)

    ok_run = subprocess.run(
        [sys.executable, "-m", "kanbanger.cli", "approve", "Subprocess task", "--project-dir", str(tmp_path)],
        cwd=str(repo_root),
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    assert ok_run.returncode == 0, ok_run.stderr
    assert json.loads(ok_run.stdout)["success"] is True
    assert (tmp_path / ".kanban.lock").exists()

    fail_run = subprocess.run(
        [sys.executable, "-m", "kanbanger.cli", "approve", "Subprocess task", "--project-dir", str(tmp_path)],
        cwd=str(repo_root),
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    assert fail_run.returncode == 1
    assert json.loads(fail_run.stderr)["error_code"] == "invalid_state"


def test_cross_worker_and_registered_session_refusal_plus_unsynced_delete_cleanup(
    registered_tools, kanban_workspace: Path
):
    registered_tools["add_task"]("Worker A task", "DOING", session_id="sess-a", role="worker")
    registered_tools["add_task"]("Worker B task", "DOING", session_id="sess-b", role="worker")
    registered_tools["propose_done"]("Worker B task", session_id="sess-b", role="worker")

    # Worker A cannot approve Worker B's task even when omitting role on approve_done.
    cross = json.loads(
        registered_tools["approve_done"]("Worker B task", session_id="sess-a")
    )
    assert cross["success"] is False
    assert cross["error_code"] == "unauthorized_worker_approval"

    # A session bound in top-level state["sessions"] with a worker role is also refused.
    state_file = kanban_workspace / ".kanban.json"
    state_data = json.loads(state_file.read_text(encoding="utf-8"))
    state_data["sessions"] = {"sess-hook-worker": {"session_id": "sess-hook-worker", "role": "clean_room"}}
    state_file.write_text(json.dumps(state_data, indent=2), encoding="utf-8")

    hook_denied = json.loads(
        registered_tools["approve_done"]("Worker B task", session_id="sess-hook-worker")
    )
    assert hook_denied["success"] is False
    assert hook_denied["error_code"] == "unauthorized_worker_approval"

    # Deleting an unsynced provenance task removes its stale local entry from .kanban.json.
    assert "Successfully deleted" in registered_tools["delete_task"]("Worker A task", "DOING")
    after_delete = json.loads(state_file.read_text(encoding="utf-8"))
    assert "Worker A task" not in after_delete["tasks"]
    assert "Worker B task" in after_delete["tasks"]


def test_whitespace_padded_session_id_is_normalized_and_cannot_bypass_refusal(
    registered_tools, kanban_workspace: Path
):
    # Whitespace-only session_id with no other metadata is treated as None (no sidecar write).
    registered_tools["add_task"]("Blank sid task", "TODO", session_id="   \t ")
    assert not (kanban_workspace / ".kanban.json").exists()

    # Padded session_id on write + padded or stripped session_id on approve/reject/move.
    registered_tools["add_task"]("WS Task", "DOING", session_id="  s_ws  ", role="worker")
    registered_tools["propose_done"]("WS Task", session_id="\ts_ws\n", role="worker")

    state_path = kanban_workspace / ".kanban.json"
    saved = json.loads(state_path.read_text(encoding="utf-8"))
    assert saved["tasks"]["WS Task"]["assigned_session"] == "s_ws"
    assert saved["tasks"]["WS Task"]["proposed_by"]["session_id"] == "s_ws"

    for probe_sid in (" s_ws ", "s_ws", "\ts_ws "):
        res_a = json.loads(registered_tools["approve_done"]("WS Task", session_id=probe_sid))
        assert res_a["success"] is False
        assert res_a["error_code"] == "unauthorized_worker_approval"

        res_r = json.loads(
            registered_tools["reject_review"]("WS Task", reason="pad", session_id=probe_sid)
        )
        assert res_r["success"] is False
        assert res_r["error_code"] == "unauthorized_worker_approval"

        res_m = json.loads(
            registered_tools["move_task"]("WS Task", "REVIEW", "DONE", session_id=probe_sid)
        )
        assert res_m["success"] is False
        assert res_m["error_code"] == "unauthorized_worker_approval"

    # Externally written unstripped IDs in .kanban.json are also caught on read.
    saved["tasks"]["WS Task"]["assigned_session"] = "  ext_assign  "
    saved["tasks"]["WS Task"]["proposed_by"]["session_id"] = "  ext_prop  "
    saved["sessions"] = {"  ext_sess  ": {"session_id": "  ext_sess  ", "role": "worker"}}
    state_path.write_text(json.dumps(saved, indent=2), encoding="utf-8")

    for ext_sid in ("ext_assign", " ext_assign ", "ext_prop", " ext_sess ", "ext_sess"):
        denied = json.loads(registered_tools["approve_done"]("WS Task", session_id=ext_sid))
        assert denied["success"] is False
        assert denied["error_code"] == "unauthorized_worker_approval"


def test_provenance_writes_preserve_checkpoint_status_for_never_synced_and_synced_boards(
    registered_tools, kanban_workspace: Path
):
    board_path = kanban_workspace / "_kanban.md"
    sm = StateManager(str(board_path))

    # 1. Never-synced board: local provenance writes must report checkpoint_status == "missing".
    registered_tools["add_task"]("Unsynced 1", "DOING", session_id="w-1", role="worker")
    assert sm.checkpoint_status() == "missing"

    registered_tools["propose_done"]("Unsynced 1", session_id="w-1", role="worker")
    assert sm.checkpoint_status() == "missing"

    assert cli.main(["approve", "Unsynced 1", "--project-dir", str(kanban_workspace)]) == 0
    assert sm.checkpoint_status() == "missing"

    # Deleting the only unsynced provenance task on a never-synced board removes .kanban.json.
    registered_tools["delete_task"]("Unsynced 1", "DONE")
    assert not (kanban_workspace / ".kanban.json").exists()

    # 2. Previously-synced board: right after sync save, checkpoint_status is "current".
    registered_tools["add_task"]("Synced 1", "DOING", session_id="w-2", role="worker")
    sm.load()
    sm.set_project_info("R_repo", "PVT_proj")
    sm.update_task("Synced 1", "PVTI_1", "InProgress")
    sm.save()
    assert sm.checkpoint_status() == "current"

    # Subsequent local provenance mutations must mark checkpoint_status "stale", never "current".
    registered_tools["propose_done"]("Synced 1", session_id="w-2", role="worker")
    assert sm.checkpoint_status() == "stale"

    # Re-sync brings it back to "current".
    sm.load()
    sm.update_task("Synced 1", "PVTI_1", "Review")
    sm.save()
    assert sm.checkpoint_status() == "current"

    # Human CLI approval updates both _kanban.md and .kanban.json without masking staleness.
    assert cli.main(["approve", "Synced 1", "--project-dir", str(kanban_workspace)]) == 0
    assert sm.checkpoint_status() == "stale"


# ---------------------------------------------------------------------------
# 5. Round-2 review regressions
# ---------------------------------------------------------------------------


def test_title_whitespace_is_canonicalized_across_board_provenance_and_review_guards(
    registered_tools, kanban_workspace: Path
):
    # Leading/trailing whitespace is trimmed on add_task, while injected prefixes remain rejected.
    bad_hdr = json.loads(registered_tools["add_task"]("  ## Injected  ", "TODO"))
    assert bad_hdr["success"] is False
    assert bad_hdr["error_code"] == "invalid_title"

    bad_bullet = json.loads(registered_tools["add_task"]("  * [ ] Fake  ", "TODO"))
    assert bad_bullet["success"] is False
    assert bad_bullet["error_code"] == "invalid_title"

    res = registered_tools["add_task"](
        "  Trimmed Task  ",
        "DOING",
        session_id="worker-trim",
    )
    assert res == "Successfully added task 'Trimmed Task' to DOING"

    board_text = (kanban_workspace / "_kanban.md").read_text(encoding="utf-8")
    assert "*   [ ] Trimmed Task\n" in board_text
    state = json.loads((kanban_workspace / ".kanban.json").read_text(encoding="utf-8"))
    assert "Trimmed Task" in state["tasks"]
    assert "  Trimmed Task  " not in state["tasks"]

    # Verbose listing surfaces metadata attached to the canonical title.
    doing_verbose = json.loads(registered_tools["list_tasks"](column="DOING", verbose=True))["DOING"]
    assert doing_verbose == [
        {
            "title": "Trimmed Task",
            "description": None,
            "assigned_session": "worker-trim",
            "updated_at": doing_verbose[0]["updated_at"],
        }
    ]

    # propose_done with padded title matches and moves cleanly.
    proposed = json.loads(registered_tools["propose_done"]("  Trimmed Task  "))
    assert proposed["success"] is True
    assert proposed["task"]["title"] == "Trimmed Task"

    # Worker without explicit role cannot self-approve with either canonical or padded title.
    for probe_title in ("Trimmed Task", "  Trimmed Task  "):
        denied = json.loads(
            registered_tools["approve_done"](probe_title, session_id="worker-trim")
        )
        assert denied["success"] is False
        assert denied["error_code"] == "unauthorized_worker_approval"

    # Approving with padded title as an authorized reviewer works and updates canonical key.
    approved = json.loads(
        registered_tools["approve_done"]("  Trimmed Task  ", session_id="pm-1", role="pm")
    )
    assert approved["success"] is True
    state = json.loads((kanban_workspace / ".kanban.json").read_text(encoding="utf-8"))
    assert list(state["tasks"].keys()) == ["Trimmed Task"]
    assert state["tasks"]["Trimmed Task"]["approved_by"]["session_id"] == "pm-1"

    # move_task and delete_task also canonicalize surrounding whitespace.
    assert "Successfully moved 'Trimmed Task'" in registered_tools["move_task"](
        "  Trimmed Task  ", "DONE", "TODO"
    )
    assert "Successfully deleted task 'Trimmed Task'" in registered_tools["delete_task"](
        "  Trimmed Task  ", "TODO"
    )
    assert not (kanban_workspace / ".kanban.json").exists()


def test_session_reassignment_clears_stale_role_and_model_while_stage_update_preserves_them(
    registered_tools, kanban_workspace: Path
):
    registered_tools["add_task"](
        "Reassign task",
        "TODO",
        session_id="worker-1",
        role="worker",
        stage="S1",
        model="gemini-2.5-flash",
    )
    # Updating stage alone keeps the existing assignee's role and model.
    registered_tools["move_task"]("Reassign task", "TODO", "DOING", stage="S2")
    state = json.loads((kanban_workspace / ".kanban.json").read_text(encoding="utf-8"))
    rec = state["tasks"]["Reassign task"]
    assert rec["assigned_session"] == "worker-1"
    assert rec["role"] == "worker"
    assert rec["model"] == "gemini-2.5-flash"
    assert rec["stage"] == "S2"

    # Reassigning to a different session without role/model clears stale worker role and model.
    registered_tools["move_task"]("Reassign task", "DOING", "TODO", session_id="pm-b")
    state = json.loads((kanban_workspace / ".kanban.json").read_text(encoding="utf-8"))
    rec = state["tasks"]["Reassign task"]
    assert rec["assigned_session"] == "pm-b"
    assert "role" not in rec
    assert "model" not in rec
    assert rec["stage"] == "S2"

    # pm-b is NOT falsely branded as a worker when reviewing another worker's task.
    registered_tools["add_task"]("Other task", "DOING", session_id="worker-2", role="worker")
    registered_tools["propose_done"]("Other task", session_id="worker-2", role="worker")
    approved = json.loads(
        registered_tools["approve_done"]("Other task", session_id="pm-b", role="pm")
    )
    assert approved["success"] is True


def test_zero_metadata_approve_and_reject_leave_provenance_sidecar_unchanged(
    registered_tools, kanban_workspace: Path
):
    sidecar = kanban_workspace / ".kanban.json"

    # Approve path: REVIEW card already carries proposal provenance.
    registered_tools["add_task"]("Legacy approve", "DOING", session_id="w-1", role="worker")
    registered_tools["propose_done"]("Legacy approve", session_id="w-1", role="worker")
    before_approve = sidecar.read_bytes()

    approved = json.loads(registered_tools["approve_done"]("Legacy approve"))
    assert approved["success"] is True
    assert sidecar.read_bytes() == before_approve

    # Reject path: REVIEW card already carries proposal provenance; reason alone must not write.
    registered_tools["add_task"]("Legacy reject", "DOING", session_id="w-2", role="worker")
    registered_tools["propose_done"]("Legacy reject", session_id="w-2", role="worker")
    before_reject = sidecar.read_bytes()

    rejected = json.loads(
        registered_tools["reject_review"]("Legacy reject", reason="Needs verification")
    )
    assert rejected["success"] is True
    assert sidecar.read_bytes() == before_reject


def test_move_task_from_review_to_done_records_approval_without_overwriting_assignee(
    registered_tools, kanban_workspace: Path
):
    registered_tools["add_task"](
        "Review move task",
        "DOING",
        session_id="worker-1",
        role="worker",
        stage="S1",
        model="gemini-2.5-flash",
    )
    registered_tools["propose_done"](
        "Review move task",
        session_id="worker-1",
        role="worker",
        model="gemini-2.5-flash",
    )

    registered_tools["move_task"](
        "Review move task",
        "REVIEW",
        "DONE",
        session_id="pm-1",
        role="pm",
        model="claude-opus",
    )

    columns = json.loads(registered_tools["list_tasks"]())
    assert "Review move task" not in columns["REVIEW"]
    assert "Review move task" in columns["DONE"]

    state = json.loads((kanban_workspace / ".kanban.json").read_text(encoding="utf-8"))
    rec = state["tasks"]["Review move task"]
    assert rec["assigned_session"] == "worker-1"
    assert rec["role"] == "worker"
    assert rec["model"] == "gemini-2.5-flash"
    assert rec["approved_by"]["session_id"] == "pm-1"
    assert rec["approved_by"]["role"] == "pm"
    assert rec["approved_by"]["model"] == "claude-opus"
    assert rec["approved_by"]["at"].endswith("Z")


def test_approve_and_reject_validate_destination_columns_before_mutating_board(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    # Board missing DONE: approve_done and reject_review must return column_not_in_board with zero mutation.
    no_done = tmp_path / "no_done"
    no_done.mkdir()
    board_no_done = no_done / "_kanban.md"
    board_no_done.write_text(
        "# Board\n\n## TODO\n\n## REVIEW\n*   [ ] Pending card\n",
        encoding="utf-8",
    )
    before_no_done = board_no_done.read_bytes()

    approve_err = json.loads(
        tools_mod.approve_done("Pending card", role="human_cli", workspace=str(no_done))
    )
    assert approve_err["success"] is False
    assert approve_err["error_code"] == "column_not_in_board"
    assert board_no_done.read_bytes() == before_no_done
    assert not (no_done / ".kanban.json").exists()

    reject_no_done = json.loads(
        tools_mod.reject_review(
            "Pending card", reason="missing done", role="human_cli", workspace=str(no_done)
        )
    )
    assert reject_no_done["success"] is False
    assert reject_no_done["error_code"] == "column_not_in_board"
    assert board_no_done.read_bytes() == before_no_done
    assert not (no_done / ".kanban.json").exists()

    # Board with REVIEW and DONE but missing TODO: reject_review must fail with zero mutation.
    no_todo = tmp_path / "no_todo"
    no_todo.mkdir()
    board_no_todo = no_todo / "_kanban.md"
    board_no_todo.write_text(
        "# Board\n\n## REVIEW\n*   [ ] Pending card\n\n## DONE\n",
        encoding="utf-8",
    )
    before_no_todo = board_no_todo.read_bytes()

    reject_no_todo = json.loads(
        tools_mod.reject_review(
            "Pending card", reason="missing todo", role="human_cli", workspace=str(no_todo)
        )
    )
    assert reject_no_todo["success"] is False
    assert reject_no_todo["error_code"] == "column_not_in_board"
    assert board_no_todo.read_bytes() == before_no_todo
    assert not (no_todo / ".kanban.json").exists()


def test_checkbox_replacement_only_mutates_leading_checkbox_preserving_title_and_desc(
    registered_tools, kanban_workspace: Path
):
    registered_tools["add_task"](
        "Check [ ] state",
        "DOING",
        description="keep [ ] and [x] intact",
        session_id="w-box",
        role="worker",
    )
    assert json.loads(
        registered_tools["propose_done"]("Check [ ] state", session_id="w-box", role="worker")
    )["success"] is True

    assert json.loads(
        registered_tools["approve_done"]("Check [ ] state", session_id="pm-box", role="pm")
    )["success"] is True

    board_text = (kanban_workspace / "_kanban.md").read_text(encoding="utf-8")
    done_section = board_text.split("## DONE")[1]
    assert "*   [x] Check [ ] state - keep [ ] and [x] intact" in done_section

    # Verbose listing still matches the original title and surfaces approved_by.
    done_verbose = json.loads(
        registered_tools["list_tasks"](column="DONE", verbose=True)
    )["DONE"]
    assert len(done_verbose) == 1
    assert done_verbose[0]["title"] == "Check [ ] state"
    assert done_verbose[0]["description"] == "keep [ ] and [x] intact"
    assert done_verbose[0]["approved_by"]["session_id"] == "pm-box"

    # Moving back from DONE to DOING unchecks only the leading checkbox.
    assert "Successfully moved" in registered_tools["move_task"](
        "Check [ ] state", "DONE", "DOING"
    )
    board_text = (kanban_workspace / "_kanban.md").read_text(encoding="utf-8")
    doing_section = board_text.split("## DOING")[1].split("## REVIEW")[0]
    assert "*   [ ] Check [ ] state - keep [ ] and [x] intact" in doing_section


def test_sidecar_write_failure_rolls_back_board_and_reports_rollback_failure_explicitly(
    registered_tools, kanban_workspace: Path, monkeypatch: pytest.MonkeyPatch
):
    board_path = kanban_workspace / "_kanban.md"
    registered_tools["add_task"]("Atomic card", "DOING", session_id="w-1", role="worker")
    registered_tools["propose_done"]("Atomic card", session_id="w-1", role="worker")

    board_before = board_path.read_bytes()
    mtime_before = board_path.stat().st_mtime_ns

    def _fail_sidecar(*_args, **_kwargs):
        raise OSError("simulated sidecar failure")

    monkeypatch.setattr(tools_mod, "record_task_approval", _fail_sidecar)
    err = json.loads(
        registered_tools["approve_done"]("Atomic card", session_id="pm-1", role="pm")
    )
    assert err["success"] is False
    assert err["error_code"] == "write_failed"
    assert err["context"]["board_rolled_back"] is True
    assert board_path.read_bytes() == board_before
    assert board_path.stat().st_mtime_ns == mtime_before

    # When rollback itself fails, surface board_rolled_back=False and rollback_error explicitly.
    def _fail_rollback(*_args, **_kwargs):
        raise OSError("simulated rollback failure")

    monkeypatch.setattr(tools_mod, "atomic_write_bytes", _fail_rollback)
    err2 = json.loads(
        registered_tools["approve_done"]("Atomic card", session_id="pm-1", role="pm")
    )
    assert err2["success"] is False
    assert err2["error_code"] == "write_failed"
    assert err2["context"]["board_rolled_back"] is False
    assert "simulated rollback failure" in err2["context"]["rollback_error"]


def test_list_tasks_verbose_acquires_kanban_lock_across_board_and_sidecar_reads(
    registered_tools, kanban_workspace: Path, monkeypatch: pytest.MonkeyPatch
):
    board_path = kanban_workspace / "_kanban.md"
    sidecar_path = kanban_workspace / ".kanban.json"
    registered_tools["add_task"]("Locked read", "TODO", session_id="w-1", role="worker")

    real_lock = tools_mod.kanban_lock
    published = {"done": False}
    from contextlib import contextmanager

    @contextmanager
    def _publishing_lock(ws: str):
        should_mutate = not published["done"]
        with real_lock(ws):
            if should_mutate:
                published["done"] = True
                # Simulate a concurrent writer committing both board and sidecar
                # right before the verbose reader acquires the lock.
                text = board_path.read_text(encoding="utf-8")
                board_path.write_text(
                    text.replace(
                        "*   [ ] Locked read",
                        "*   [ ] Locked read\n*   [ ] Post-lock row",
                        1,
                    ),
                    encoding="utf-8",
                )
                state = json.loads(sidecar_path.read_text(encoding="utf-8"))
                state["tasks"]["Post-lock row"] = {
                    "assigned_session": "w-post-lock",
                    "role": "worker",
                }
                sidecar_path.write_text(json.dumps(state, indent=2), encoding="utf-8")
            yield
            if should_mutate:
                # Publish a different sidecar snapshot on lock exit so a reader
                # that calls read_state() after releasing the lock observes the
                # post-unlock value instead of the in-lock snapshot.
                state = json.loads(sidecar_path.read_text(encoding="utf-8"))
                state["tasks"]["Post-lock row"] = {
                    "assigned_session": "w-after-unlock",
                    "role": "worker",
                }
                sidecar_path.write_text(json.dumps(state, indent=2), encoding="utf-8")

    monkeypatch.setattr(tools_mod, "kanban_lock", _publishing_lock)

    # Non-verbose listing skips locking (does not trigger the lock fixture).
    non_verbose = json.loads(registered_tools["list_tasks"](verbose=False))
    assert "Post-lock row" not in non_verbose["TODO"]
    assert published["done"] is False

    # Verbose listing reads the board AFTER acquiring the lock, so it observes
    # both the post-acquisition board row and its matching provenance snapshot.
    verbose = json.loads(registered_tools["list_tasks"](verbose=True))
    by_title = {item["title"]: item for item in verbose["TODO"]}
    assert "Post-lock row" in by_title
    assert by_title["Post-lock row"]["assigned_session"] == "w-post-lock"
    assert by_title["Locked read"]["assigned_session"] == "w-1"


class _OfflineDraftProject(GitHubClient):
    """Minimal offline GitHubClient stub for first-sync and pending-CREATE recovery."""

    def __init__(self):
        self.cards: dict[str, dict] = {}
        self.next_item_num = 1
        self.archived_item_ids: list[str] = []
        self.lose_response = False
        self.project_id = "PVT_proj"

    def get_repo_project(self, owner, repo, project_number):
        return "R_repo", self.project_id, "PVTSSF_status", {
            "Backlog": "opt_backlog",
            "Todo": "opt_todo",
            "InProgress": "opt_doing",
            "Review": "opt_review",
            "Done": "opt_done",
        }

    def _query(self, query, variables, **kwargs):
        if "addProjectV2DraftIssue" in query:
            item_id = f"PVTI_{self.next_item_num}"
            self.next_item_num += 1
            self.cards[item_id] = {
                "title": variables["title"],
                "body": variables["body"],
            }
            if self.lose_response:
                self.lose_response = False
                raise GitHubAPIError("response lost")
            return {"data": {"addProjectV2DraftIssue": {"projectItem": {"id": item_id}}}}
        if "items(first:" in query:
            return {
                "data": {
                    "node": {
                        "items": {
                            "nodes": [
                                {"id": key, "content": card}
                                for key, card in self.cards.items()
                            ],
                            "pageInfo": {"hasNextPage": False, "endCursor": None},
                        }
                    }
                }
            }
        if "updateProjectV2ItemFieldValue" in query:
            self.cards[variables["itemId"]]["status"] = variables["optionId"]
            return {}
        if "archiveProjectV2Item" in query:
            self.archived_item_ids.append(variables["itemId"])
            self.cards.pop(variables["itemId"], None)
            return {}
        raise AssertionError(f"Unexpected query: {query}")


def test_described_and_plain_cards_bind_provenance_through_first_sync_and_post_sync_mcp(
    registered_tools, kanban_workspace: Path
):
    board_path = kanban_workspace / "_kanban.md"
    sidecar_path = kanban_workspace / ".kanban.json"

    registered_tools["add_task"](
        "Coverage",
        "TODO",
        description="Check totals",
        session_id="w-desc",
        role="worker",
        stage="S1",
    )
    registered_tools["add_task"](
        "Plain card",
        "TODO",
        session_id="w-plain",
        role="worker",
    )

    project = _OfflineDraftProject()
    Syncer(LocalBoard(str(board_path)), StateManager(str(board_path)), project).sync("owner/repo")

    saved = json.loads(sidecar_path.read_text(encoding="utf-8"))
    # Described card migrated onto full synced key with provenance; no unbound bare key left.
    assert "Coverage" not in saved["tasks"]
    desc_rec = saved["tasks"]["Coverage - Check totals"]
    assert desc_rec["item_id"].startswith("PVTI_")
    assert desc_rec["status"] == "Todo"
    assert desc_rec["assigned_session"] == "w-desc"
    assert desc_rec["role"] == "worker"
    assert desc_rec["stage"] == "S1"

    # Plain card keeps binding under its plain title with provenance intact.
    plain_rec = saved["tasks"]["Plain card"]
    assert plain_rec["item_id"].startswith("PVTI_")
    assert plain_rec["status"] == "Todo"
    assert plain_rec["assigned_session"] == "w-plain"

    # Verbose listing after sync still surfaces provenance for the described card.
    todo_verbose = json.loads(registered_tools["list_tasks"](column="TODO", verbose=True))["TODO"]
    by_title = {item["title"]: item for item in todo_verbose}
    assert by_title["Coverage"]["description"] == "Check totals"
    assert by_title["Coverage"]["assigned_session"] == "w-desc"
    assert by_title["Plain card"]["assigned_session"] == "w-plain"

    # Post-sync MCP transitions update the synced full-title key without creating a bare duplicate.
    registered_tools["move_task"](
        "Coverage", "TODO", "DOING", session_id="w-desc", role="worker"
    )
    registered_tools["propose_done"](
        "Coverage", session_id="w-desc", role="worker"
    )
    # Worker self-approval is still refused against the synced full-title record.
    denied = json.loads(registered_tools["approve_done"]("Coverage", session_id="w-desc"))
    assert denied["success"] is False
    assert denied["error_code"] == "unauthorized_worker_approval"

    approved = json.loads(
        registered_tools["approve_done"]("Coverage", session_id="pm-1", role="pm")
    )
    assert approved["success"] is True
    saved = json.loads(sidecar_path.read_text(encoding="utf-8"))
    assert "Coverage" not in saved["tasks"]
    assert saved["tasks"]["Coverage - Check totals"]["approved_by"]["session_id"] == "pm-1"

    # A later plain card named "Coverage" syncs cleanly without inheriting stale provenance.
    registered_tools["add_task"]("Coverage", "TODO")
    Syncer(LocalBoard(str(board_path)), StateManager(str(board_path)), project).sync("owner/repo")
    saved = json.loads(sidecar_path.read_text(encoding="utf-8"))
    assert saved["tasks"]["Coverage"]["status"] == "Todo"
    assert "assigned_session" not in saved["tasks"]["Coverage"]
    assert "role" not in saved["tasks"]["Coverage"]


@pytest.mark.parametrize(
    ("title", "description", "expected_key"),
    [
        ("Coverage", "Check totals", "Coverage - Check totals"),
        ("Plain recovery", "", "Plain recovery"),
    ],
    ids=["described-card", "plain-card"],
)
def test_pending_create_recovery_binds_provenance_for_described_and_plain_cards(
    registered_tools,
    kanban_workspace: Path,
    title: str,
    description: str,
    expected_key: str,
):
    board_path = kanban_workspace / "_kanban.md"
    sidecar_path = kanban_workspace / ".kanban.json"

    registered_tools["add_task"](
        title,
        "TODO",
        description=description,
        session_id="w-rec",
        role="worker",
        stage="S3",
    )

    project = _OfflineDraftProject()
    project.lose_response = True
    with pytest.raises(GitHubAPIError, match="response lost"):
        Syncer(LocalBoard(str(board_path)), StateManager(str(board_path)), project).sync(
            "owner/repo"
        )

    pending_state = json.loads(sidecar_path.read_text(encoding="utf-8"))
    assert pending_state["pending_create"]["title"] == expected_key

    # Recovery sync binds the draft item and carries the provenance onto the synced key.
    Syncer(LocalBoard(str(board_path)), StateManager(str(board_path)), project).sync("owner/repo")
    recovered = json.loads(sidecar_path.read_text(encoding="utf-8"))
    assert "pending_create" not in recovered
    assert list(recovered["tasks"].keys()) == [expected_key]
    rec = recovered["tasks"][expected_key]
    assert rec["item_id"] == "PVTI_1"
    assert rec["status"] == "Todo"
    assert rec["assigned_session"] == "w-rec"
    assert rec["role"] == "worker"
    assert rec["stage"] == "S3"


@pytest.mark.parametrize("bad_title", [["unhashable"], {"nested": "obj"}, 123, None, ""])
def test_non_string_pending_create_title_raises_configuration_error_not_type_error(
    registered_tools, kanban_workspace: Path, bad_title
):
    board_path = kanban_workspace / "_kanban.md"
    sidecar_path = kanban_workspace / ".kanban.json"
    sidecar_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "project_id": "PVT_proj",
                "tasks": {},
                "pending_create": {
                    "title": bad_title,
                    "token": "a" * 32,
                },
            }
        ),
        encoding="utf-8",
    )

    with pytest.raises(ConfigurationError, match="pending create"):
        StateManager(str(board_path)).load(read_only=True)

    preview = json.loads(registered_tools["sync_to_github"](dry_run=True))
    assert preview["success"] is False
    assert preview["error_code"] == "configuration_error"


def test_rejecting_synced_described_card_preserves_provenance_before_and_after_sync(
    registered_tools, kanban_workspace: Path
):
    board_path = kanban_workspace / "_kanban.md"
    sidecar_path = kanban_workspace / ".kanban.json"

    registered_tools["add_task"](
        "Task",
        "DOING",
        description="details",
        session_id="w-1",
        role="worker",
        stage="S1",
        model="gemini-2.5-flash",
    )
    assert json.loads(
        registered_tools["propose_done"](
            "Task",
            session_id="w-1",
            role="worker",
            model="gemini-2.5-flash",
        )
    )["success"] is True

    project = _OfflineDraftProject()
    Syncer(LocalBoard(str(board_path)), StateManager(str(board_path)), project).sync("owner/repo")

    synced_before = json.loads(sidecar_path.read_text(encoding="utf-8"))
    orig_item_id = synced_before["tasks"]["Task - details"]["item_id"]
    assert orig_item_id == "PVTI_1"

    rejected = json.loads(
        registered_tools["reject_review"](
            "Task",
            reason="Missing edge case",
            session_id="pm-1",
            role="pm",
        )
    )
    assert rejected["success"] is True

    rewritten_key = (
        "Task - details [REJECTED: Missing edge case; rework: Rework: Task]"
    )
    after_reject = json.loads(sidecar_path.read_text(encoding="utf-8"))
    # Old synced record keeps its binding so next sync archives the old remote card.
    assert after_reject["tasks"]["Task - details"]["item_id"] == orig_item_id
    assert after_reject["tasks"]["Task - details"]["status"] == "Review"
    # Rewritten card carries full provenance immediately.
    rewritten_rec = after_reject["tasks"][rewritten_key]
    assert "item_id" not in rewritten_rec
    assert rewritten_rec["assigned_session"] == "w-1"
    assert rewritten_rec["role"] == "worker"
    assert rewritten_rec["stage"] == "S1"
    assert rewritten_rec["model"] == "gemini-2.5-flash"
    assert rewritten_rec["proposed_by"]["session_id"] == "w-1"
    assert rewritten_rec["rejected_by"]["session_id"] == "pm-1"
    assert rewritten_rec["rejected_by"]["role"] == "pm"
    assert rewritten_rec["rejected_by"]["reason"] == "Missing edge case"

    # list_tasks(verbose=True) immediately surfaces provenance before next sync.
    done_before_sync = json.loads(
        registered_tools["list_tasks"](column="DONE", verbose=True)
    )["DONE"]
    assert len(done_before_sync) == 1
    assert done_before_sync[0]["title"] == "Task"
    assert "details" in done_before_sync[0]["description"]
    assert done_before_sync[0]["assigned_session"] == "w-1"
    assert done_before_sync[0]["proposed_by"]["session_id"] == "w-1"
    assert done_before_sync[0]["rejected_by"]["reason"] == "Missing edge case"

    # Next sync archives the old remote card and binds provenance onto the rewritten card.
    Syncer(LocalBoard(str(board_path)), StateManager(str(board_path)), project).sync("owner/repo")
    after_sync = json.loads(sidecar_path.read_text(encoding="utf-8"))
    assert "Task - details" not in after_sync["tasks"]
    assert orig_item_id not in project.cards
    synced_rewritten = after_sync["tasks"][rewritten_key]
    rewritten_item_id = synced_rewritten["item_id"]
    rework_key = "Rework: Task - Reason: Missing edge case; Original task: Task"
    rework_item_id = after_sync["tasks"][rework_key]["item_id"]
    assert rewritten_item_id.startswith("PVTI_")
    assert rewritten_item_id != orig_item_id
    assert rework_item_id != rewritten_item_id
    assert synced_rewritten["status"] == "Done"
    assert synced_rewritten["assigned_session"] == "w-1"
    assert synced_rewritten["role"] == "worker"
    assert synced_rewritten["stage"] == "S1"
    assert synced_rewritten["proposed_by"]["session_id"] == "w-1"
    assert synced_rewritten["rejected_by"]["session_id"] == "pm-1"

    # list_tasks(verbose=True) still surfaces full provenance after sync.
    done_after_sync = json.loads(
        registered_tools["list_tasks"](column="DONE", verbose=True)
    )["DONE"]
    assert len(done_after_sync) == 1
    assert done_after_sync[0]["assigned_session"] == "w-1"
    assert done_after_sync[0]["rejected_by"]["session_id"] == "pm-1"

    # Zero-metadata rejection on a synced described card still leaves .kanban.json untouched,
    # and existing remote cards keep their original IDs after syncing ZeroMeta.
    registered_tools["add_task"]("ZeroMeta", "DOING", description="notes", session_id="w-z", role="worker")
    registered_tools["propose_done"]("ZeroMeta", session_id="w-z", role="worker")
    Syncer(LocalBoard(str(board_path)), StateManager(str(board_path)), project).sync("owner/repo")
    after_zerometa_sync = json.loads(sidecar_path.read_text(encoding="utf-8"))
    zerometa_item_id = after_zerometa_sync["tasks"]["ZeroMeta - notes"]["item_id"]
    assert zerometa_item_id not in {orig_item_id, rewritten_item_id, rework_item_id}
    assert project.cards[rewritten_item_id]["title"] == rewritten_key
    assert project.cards[rework_item_id]["title"] == rework_key
    assert project.cards[zerometa_item_id]["title"] == "ZeroMeta - notes"
    before_zero = sidecar_path.read_bytes()
    assert json.loads(
        registered_tools["reject_review"]("ZeroMeta", reason="Legacy reject")
    )["success"] is True
    assert sidecar_path.read_bytes() == before_zero


def test_unsynced_plain_and_described_cards_with_same_bare_title_keep_distinct_provenance(
    registered_tools, kanban_workspace: Path
):
    board_path = kanban_workspace / "_kanban.md"
    sidecar_path = kanban_workspace / ".kanban.json"

    registered_tools["add_task"](
        "Coverage",
        "TODO",
        session_id="plain-worker",
        role="worker",
    )
    registered_tools["add_task"](
        "Coverage",
        "DOING",
        description="Check totals",
        session_id="described-worker",
        role="worker",
    )
    # Also add a described card with NO metadata alongside a plain card with metadata.
    registered_tools["add_task"](
        "SoloPlain",
        "TODO",
        session_id="solo-plain-worker",
        role="worker",
    )
    registered_tools["add_task"](
        "SoloPlain",
        "DOING",
        description="No meta described",
    )

    state = json.loads(sidecar_path.read_text(encoding="utf-8"))
    assert state["tasks"]["Coverage"]["assigned_session"] == "plain-worker"
    assert state["tasks"]["Coverage - Check totals"]["assigned_session"] == "described-worker"
    assert state["tasks"]["SoloPlain"]["assigned_session"] == "solo-plain-worker"
    assert "SoloPlain - No meta described" not in state["tasks"]

    # Verbose listing keeps plain and described provenance completely separate.
    verbose = json.loads(registered_tools["list_tasks"](verbose=True))
    todo_by_title = {item["title"]: item for item in verbose["TODO"]}
    doing_by_title = {item["title"]: item for item in verbose["DOING"]}
    assert todo_by_title["Coverage"]["assigned_session"] == "plain-worker"
    assert doing_by_title["Coverage"]["assigned_session"] == "described-worker"
    assert todo_by_title["SoloPlain"]["assigned_session"] == "solo-plain-worker"
    assert "assigned_session" not in doing_by_title["SoloPlain"]

    # Moving the described card and deleting it affects only the described key.
    assert "Successfully moved" in registered_tools["move_task"](
        "Coverage", "DOING", "REVIEW", session_id="described-worker", role="worker"
    )
    denied = json.loads(
        registered_tools["move_task"](
            "Coverage", "REVIEW", "DONE", session_id="described-worker"
        )
    )
    assert denied["success"] is False
    assert denied["error_code"] == "unauthorized_worker_approval"

    assert "Successfully deleted" in registered_tools["delete_task"]("Coverage", "REVIEW")
    after_delete = json.loads(sidecar_path.read_text(encoding="utf-8"))
    assert "Coverage - Check totals" not in after_delete["tasks"]
    assert after_delete["tasks"]["Coverage"]["assigned_session"] == "plain-worker"

    # Re-add described card and verify first sync binds both cards distinctly.
    registered_tools["add_task"](
        "Coverage",
        "DOING",
        description="Check totals",
        session_id="described-worker-2",
        role="worker",
    )
    project = _OfflineDraftProject()
    Syncer(LocalBoard(str(board_path)), StateManager(str(board_path)), project).sync("owner/repo")
    synced = json.loads(sidecar_path.read_text(encoding="utf-8"))
    assert synced["tasks"]["Coverage"]["assigned_session"] == "plain-worker"
    assert synced["tasks"]["Coverage - Check totals"]["assigned_session"] == "described-worker-2"
    assert synced["tasks"]["Coverage"]["item_id"] != synced["tasks"]["Coverage - Check totals"]["item_id"]


def test_legacy_bare_title_provenance_record_still_migrates_on_first_sync(
    registered_tools, kanban_workspace: Path
):
    board_path = kanban_workspace / "_kanban.md"
    sidecar_path = kanban_workspace / ".kanban.json"

    # Seed a described card on the board and a legacy bare-title unsynced record in .kanban.json.
    registered_tools["add_task"]("LegacyDesc", "TODO", description="with details")
    sidecar_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "repo_node_id": None,
                "project_id": None,
                "board_key": None,
                "tasks": {
                    "LegacyDesc": {
                        "assigned_session": "w-legacy",
                        "role": "worker",
                        "stage": "S1",
                    }
                },
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    project = _OfflineDraftProject()
    Syncer(LocalBoard(str(board_path)), StateManager(str(board_path)), project).sync("owner/repo")

    migrated = json.loads(sidecar_path.read_text(encoding="utf-8"))
    assert "LegacyDesc" not in migrated["tasks"]
    rec = migrated["tasks"]["LegacyDesc - with details"]
    assert rec["item_id"] == "PVTI_1"
    assert rec["status"] == "Todo"
    assert rec["assigned_session"] == "w-legacy"
    assert rec["role"] == "worker"


def test_delete_last_local_task_preserves_unknown_top_level_sidecar_fields(
    registered_tools, kanban_workspace: Path
):
    sidecar_path = kanban_workspace / ".kanban.json"
    registered_tools["add_task"]("Temp task", "TODO", session_id="w-temp", role="worker")

    data = json.loads(sidecar_path.read_text(encoding="utf-8"))
    data["future_extension"] = {"keep": True}
    sidecar_path.write_text(json.dumps(data, indent=2), encoding="utf-8")

    assert "Successfully deleted" in registered_tools["delete_task"]("Temp task", "TODO")
    assert sidecar_path.exists()
    after = json.loads(sidecar_path.read_text(encoding="utf-8"))
    assert after["tasks"] == {}
    assert after["future_extension"] == {"keep": True}


def test_list_tasks_verbose_returns_structured_read_failed_when_lock_unavailable(
    registered_tools, kanban_workspace: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
):
    def _deny_lock(_ws: str):
        raise PermissionError("cannot create .kanban.lock")

    monkeypatch.setattr(tools_mod, "kanban_lock", _deny_lock)

    raw = registered_tools["list_tasks"](verbose=True)
    payload = json.loads(raw)
    assert payload["success"] is False
    assert payload["error_code"] == "read_failed"

    rc = cli.main(["list", "--verbose", "--project-dir", str(kanban_workspace)])
    assert rc == 1
    assert json.loads(capsys.readouterr().err)["error_code"] == "read_failed"


def test_verbose_listing_resolves_unfiltered_task_map_before_projecting_provenance(
    registered_tools, kanban_workspace: Path
):
    sidecar_path = kanban_workspace / ".kanban.json"
    registered_tools["add_task"]("Coverage", "TODO", description="Check totals")
    sidecar_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "repo_node_id": "R_repo",
                "project_id": "PVT_proj",
                "board_key": None,
                "tasks": {
                    "Coverage": {
                        "item_id": "PVTI_plain",
                        "status": "Done",
                        "assigned_session": "w-plain-old",
                        "role": "worker",
                    },
                    "Coverage - Check totals": {
                        "item_id": "PVTI_desc",
                        "status": "Todo",
                    },
                },
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    todo_verbose = json.loads(
        registered_tools["list_tasks"](column="TODO", verbose=True)
    )["TODO"]
    assert todo_verbose == [{"title": "Coverage", "description": "Check totals"}]


def test_sync_prunes_orphaned_unsynced_local_provenance_without_remote_archive(
    registered_tools, kanban_workspace: Path
):
    board_path = kanban_workspace / "_kanban.md"
    sidecar_path = kanban_workspace / ".kanban.json"

    registered_tools["add_task"]("Manual delete", "TODO", session_id="w-orphan", role="worker")
    registered_tools["add_task"]("Keep card", "TODO", session_id="w-keep", role="worker")

    # Simulate manual removal of the unsynced provenance-bearing row from _kanban.md.
    text = board_path.read_text(encoding="utf-8")
    board_path.write_text(text.replace("*   [ ] Manual delete\n", ""), encoding="utf-8")

    project = _OfflineDraftProject()
    Syncer(LocalBoard(str(board_path)), StateManager(str(board_path)), project).sync("owner/repo")

    assert project.archived_item_ids == []
    saved = json.loads(sidecar_path.read_text(encoding="utf-8"))
    assert "Manual delete" not in saved["tasks"]
    assert saved["tasks"]["Keep card"]["assigned_session"] == "w-keep"

    # Re-adding a metadata-free card with the same title does not inherit stale provenance.
    registered_tools["add_task"]("Manual delete", "TODO")
    Syncer(LocalBoard(str(board_path)), StateManager(str(board_path)), project).sync("owner/repo")
    saved2 = json.loads(sidecar_path.read_text(encoding="utf-8"))
    assert "assigned_session" not in saved2["tasks"]["Manual delete"]
    assert "role" not in saved2["tasks"]["Manual delete"]


def test_zero_metadata_rejection_of_synced_plain_card_carries_provenance_on_next_sync(
    registered_tools, kanban_workspace: Path
):
    board_path = kanban_workspace / "_kanban.md"
    sidecar_path = kanban_workspace / ".kanban.json"

    registered_tools["add_task"]("PlainSync", "DOING", session_id="w-ps", role="worker", stage="S1")
    registered_tools["propose_done"]("PlainSync", session_id="w-ps", role="worker")

    project = _OfflineDraftProject()
    Syncer(LocalBoard(str(board_path)), StateManager(str(board_path)), project).sync("owner/repo")

    before_zero = sidecar_path.read_bytes()
    assert json.loads(
        registered_tools["reject_review"]("PlainSync", reason="Rework needed")
    )["success"] is True
    assert sidecar_path.read_bytes() == before_zero

    # Next sync binds the rewritten DONE card with carried-over provenance and archives PlainSync.
    Syncer(LocalBoard(str(board_path)), StateManager(str(board_path)), project).sync("owner/repo")
    after = json.loads(sidecar_path.read_text(encoding="utf-8"))
    rewritten_key = "PlainSync - REJECTED: Rework needed; rework: Rework: PlainSync"
    rework_key = "Rework: PlainSync - Reason: Rework needed; Original task: PlainSync"
    assert "PlainSync" not in after["tasks"]
    assert after["tasks"][rewritten_key]["assigned_session"] == "w-ps"
    assert after["tasks"][rewritten_key]["proposed_by"]["session_id"] == "w-ps"
    assert "assigned_session" not in after["tasks"][rework_key]


def test_sync_status_resource_reports_provenance_only_sidecar_as_unsynced(
    registered_tools, kanban_workspace: Path
):
    from kanbanger.resources import register_resources
    from tests.conftest import _StubMCPServer

    server = _StubMCPServer()
    register_resources(server)

    registered_tools["add_task"](
        "Local provenance task",
        "DOING",
        session_id="sess-local-only",
        role="worker",
    )
    assert (kanban_workspace / ".kanban.json").exists()

    before_sync = json.loads(server.resources["github_sync_status"]())
    assert before_sync == {
        "synced": False,
        "synced_tasks": 0,
        "message": "No sync state found. Board has not been synced to GitHub yet.",
    }

    board_path = kanban_workspace / "_kanban.md"
    project = _OfflineDraftProject()
    Syncer(LocalBoard(str(board_path)), StateManager(str(board_path)), project).sync("owner/repo")

    after_sync = json.loads(server.resources["github_sync_status"]())
    assert after_sync["synced"] is True
    assert after_sync["synced_tasks"] == 1
    assert after_sync["local_task_titles"] == ["Local provenance task"]


def test_never_synced_sidecar_with_extension_field_stays_unsynced_after_last_task_deleted(
    registered_tools, kanban_workspace: Path
):
    from kanbanger.resources import register_resources
    from tests.conftest import _StubMCPServer

    board_path = kanban_workspace / "_kanban.md"
    sidecar_path = kanban_workspace / ".kanban.json"
    server = _StubMCPServer()
    register_resources(server)

    registered_tools["add_task"]("Only local", "TODO", session_id="w-only", role="worker")
    data = json.loads(sidecar_path.read_text(encoding="utf-8"))
    data["future_extension"] = {"keep": True}
    sidecar_path.write_text(json.dumps(data, indent=2), encoding="utf-8")

    assert "Successfully deleted" in registered_tools["delete_task"]("Only local", "TODO")
    assert sidecar_path.exists()
    preserved = json.loads(sidecar_path.read_text(encoding="utf-8"))
    assert preserved["tasks"] == {}
    assert preserved["future_extension"] == {"keep": True}

    status = json.loads(server.resources["github_sync_status"]())
    assert status["synced"] is False
    assert status["synced_tasks"] == 0
    assert StateManager(str(board_path)).checkpoint_status() == "missing"

    # By contrast, an empty sidecar with an actual GitHub project binding stays synced.
    preserved["repo_node_id"] = "R_repo"
    preserved["project_id"] = "PVT_proj"
    sidecar_path.write_text(json.dumps(preserved, indent=2), encoding="utf-8")
    synced_empty = json.loads(server.resources["github_sync_status"]())
    assert synced_empty["synced"] is True
    assert synced_empty["synced_tasks"] == 0

    # Invalid task-map values must still report an error rather than unsynced provenance.
    sidecar_path.write_text(
        json.dumps({"schema_version": 1, "repo_node_id": None, "project_id": None, "tasks": []}),
        encoding="utf-8",
    )
    bad_status = json.loads(server.resources["github_sync_status"]())
    assert "error" in bad_status


def test_legacy_bare_title_provenance_attaches_to_at_most_one_described_card(
    registered_tools, kanban_workspace: Path
):
    board_path = kanban_workspace / "_kanban.md"
    sidecar_path = kanban_workspace / ".kanban.json"

    registered_tools["add_task"]("Coverage", "TODO", description="first")
    registered_tools["add_task"]("Coverage", "DOING", description="second")
    sidecar_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "repo_node_id": None,
                "project_id": None,
                "board_key": None,
                "tasks": {
                    "Coverage": {
                        "assigned_session": "w-legacy",
                        "role": "worker",
                    }
                },
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    before_sync = json.loads(registered_tools["list_tasks"](verbose=True))
    assert before_sync["TODO"][0]["description"] == "first"
    assert before_sync["TODO"][0]["assigned_session"] == "w-legacy"
    assert before_sync["DOING"][0]["description"] == "second"
    assert "assigned_session" not in before_sync["DOING"][0]

    project = _OfflineDraftProject()
    Syncer(LocalBoard(str(board_path)), StateManager(str(board_path)), project).sync("owner/repo")

    after_sync = json.loads(registered_tools["list_tasks"](verbose=True))
    assert after_sync["TODO"][0]["assigned_session"] == "w-legacy"
    assert "assigned_session" not in after_sync["DOING"][0]


def test_preamble_bullet_does_not_suppress_legacy_bare_title_provenance_lookup(
    registered_tools, kanban_workspace: Path
):
    board_path = kanban_workspace / "_kanban.md"
    sidecar_path = kanban_workspace / ".kanban.json"

    registered_tools["add_task"]("Coverage", "TODO", description="Check totals")
    text = board_path.read_text(encoding="utf-8")
    board_path.write_text(
        text.replace("## BACKLOG", "* Coverage\n\n## BACKLOG", 1),
        encoding="utf-8",
    )
    sidecar_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "repo_node_id": None,
                "project_id": None,
                "board_key": None,
                "tasks": {
                    "Coverage": {
                        "assigned_session": "w-preamble",
                        "role": "worker",
                    }
                },
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    verbose = json.loads(registered_tools["list_tasks"](column="TODO", verbose=True))["TODO"]
    assert verbose[0]["title"] == "Coverage"
    assert verbose[0]["assigned_session"] == "w-preamble"

    # A real plain card inside a column still suppresses fallback.
    registered_tools["add_task"]("Coverage", "BACKLOG")
    verbose_with_plain = json.loads(registered_tools["list_tasks"](verbose=True))
    assert verbose_with_plain["BACKLOG"][0]["assigned_session"] == "w-preamble"
    assert "assigned_session" not in verbose_with_plain["TODO"][0]


def test_multiline_description_normalizes_so_provenance_lookup_matches(
    registered_tools, kanban_workspace: Path
):
    registered_tools["add_task"](
        "Multiline desc",
        "TODO",
        description="First line\nSecond line\r\nThird line",
        session_id="w-ml",
        role="worker",
    )
    registered_tools["add_task"](
        "Single desc",
        "TODO",
        description="Keep  single-line  spacing",
        session_id="w-sl",
        role="worker",
    )

    todo = json.loads(registered_tools["list_tasks"](column="TODO", verbose=True))["TODO"]
    by_title = {item["title"]: item for item in todo}
    assert by_title["Multiline desc"]["description"] == "First line Second line Third line"
    assert by_title["Multiline desc"]["assigned_session"] == "w-ml"
    assert by_title["Single desc"]["description"] == "Keep  single-line  spacing"
    assert by_title["Single desc"]["assigned_session"] == "w-sl"


def test_multiline_rejection_reason_keeps_single_line_rows_and_audit_record(
    registered_tools, kanban_workspace: Path, capsys: pytest.CaptureFixture
):
    registered_tools["add_task"]("MultiRej", "DOING", description="scope A", session_id="w-mr", role="worker")
    registered_tools["propose_done"]("MultiRej", session_id="w-mr", role="worker")

    rc = cli.main([
        "reject",
        "MultiRej",
        "--reason",
        "Missing tests\nAlso update docs",
        "--project-dir",
        str(kanban_workspace),
    ])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["success"] is True
    assert payload["rework"]["reason"] == "Missing tests Also update docs"

    done = json.loads(registered_tools["list_tasks"](column="DONE", verbose=True))["DONE"]
    assert len(done) == 1
    assert "Missing tests Also update docs" in done[0]["description"]
    assert done[0]["assigned_session"] == "w-mr"
    assert done[0]["rejected_by"]["role"] == "human_cli"
    assert done[0]["rejected_by"]["reason"] == "Missing tests Also update docs"

    todo = json.loads(registered_tools["list_tasks"](column="TODO", verbose=True))["TODO"]
    assert any(
        item["title"] == "Rework: MultiRej"
        and "Missing tests Also update docs" in (item["description"] or "")
        for item in todo
    )


def test_separate_rejections_of_same_bare_title_keep_distinct_done_records_and_history(
    registered_tools, kanban_workspace: Path
):
    board_path = kanban_workspace / "_kanban.md"
    sidecar_path = kanban_workspace / ".kanban.json"

    registered_tools["add_task"]("Task", "DOING", description="first scope", session_id="w-1", role="worker")
    registered_tools["propose_done"]("Task", session_id="w-1", role="worker")
    rej1 = json.loads(
        registered_tools["reject_review"](
            "Task", reason="Needs tests", session_id="pm-1", role="pm"
        )
    )
    assert rej1["success"] is True

    registered_tools["add_task"]("Task", "DOING", description="second scope", session_id="w-2", role="worker")
    registered_tools["propose_done"]("Task", session_id="w-2", role="worker")
    rej2 = json.loads(
        registered_tools["reject_review"](
            "Task", reason="Needs tests", session_id="pm-2", role="pm"
        )
    )
    assert rej2["success"] is True

    done_before_sync = json.loads(
        registered_tools["list_tasks"](column="DONE", verbose=True)
    )["DONE"]
    assert len(done_before_sync) == 2
    by_session = {item["assigned_session"]: item for item in done_before_sync}
    assert set(by_session.keys()) == {"w-1", "w-2"}
    assert "first scope" in by_session["w-1"]["description"]
    assert by_session["w-1"]["proposed_by"]["session_id"] == "w-1"
    assert by_session["w-1"]["rejected_by"]["session_id"] == "pm-1"
    assert "second scope" in by_session["w-2"]["description"]
    assert by_session["w-2"]["proposed_by"]["session_id"] == "w-2"
    assert by_session["w-2"]["rejected_by"]["session_id"] == "pm-2"

    todo = json.loads(registered_tools["list_tasks"](column="TODO", verbose=True))["TODO"]
    assert len(todo) == 2

    project = _OfflineDraftProject()
    Syncer(LocalBoard(str(board_path)), StateManager(str(board_path)), project).sync("owner/repo")
    synced = json.loads(sidecar_path.read_text(encoding="utf-8"))
    done_synced = {
        key: rec
        for key, rec in synced["tasks"].items()
        if rec.get("status") == "Done"
    }
    assert len(done_synced) == 2
    first_rec = next(rec for key, rec in done_synced.items() if "first scope" in key)
    second_rec = next(rec for key, rec in done_synced.items() if "second scope" in key)
    assert (first_rec["assigned_session"], first_rec["rejected_by"]["session_id"]) == (
        "w-1",
        "pm-1",
    )
    assert (second_rec["assigned_session"], second_rec["rejected_by"]["session_id"]) == (
        "w-2",
        "pm-2",
    )


@pytest.mark.parametrize("pre_sync", [True, False], ids=["synced-card", "unsynced-card"])
def test_zero_metadata_rejection_of_described_card_preserves_provenance_through_sync(
    registered_tools, kanban_workspace: Path, pre_sync: bool
):
    board_path = kanban_workspace / "_kanban.md"
    sidecar_path = kanban_workspace / ".kanban.json"

    registered_tools["add_task"](
        "DescZero",
        "DOING",
        description="details",
        session_id="w-dz",
        role="worker",
        stage="S2",
    )
    registered_tools["propose_done"]("DescZero", session_id="w-dz", role="worker")

    project = _OfflineDraftProject()
    if pre_sync:
        Syncer(LocalBoard(str(board_path)), StateManager(str(board_path)), project).sync("owner/repo")

    before_zero = sidecar_path.read_bytes()
    rejected = json.loads(
        registered_tools["reject_review"]("DescZero", reason="Legacy review reject")
    )
    assert rejected["success"] is True
    # Metadata-free rejection leaves .kanban.json untouched.
    assert sidecar_path.read_bytes() == before_zero

    # Verbose DONE listing preserves provenance even before sync.
    done_pre = json.loads(registered_tools["list_tasks"](column="DONE", verbose=True))["DONE"]
    assert len(done_pre) == 1
    assert done_pre[0]["assigned_session"] == "w-dz"
    assert done_pre[0]["proposed_by"]["session_id"] == "w-dz"

    # Next sync binds provenance onto the rewritten DONE key and drops/archives old source key.
    Syncer(LocalBoard(str(board_path)), StateManager(str(board_path)), project).sync("owner/repo")
    after_sync = json.loads(sidecar_path.read_text(encoding="utf-8"))
    rewritten_key = (
        "DescZero - details [REJECTED: Legacy review reject; rework: Rework: DescZero]"
    )
    assert "DescZero - details" not in after_sync["tasks"]
    rec = after_sync["tasks"][rewritten_key]
    assert rec["status"] == "Done"
    assert rec["assigned_session"] == "w-dz"
    assert rec["role"] == "worker"
    assert rec["stage"] == "S2"
    assert rec["proposed_by"]["session_id"] == "w-dz"
    if pre_sync:
        assert project.archived_item_ids == ["PVTI_1"]
    else:
        assert project.archived_item_ids == []

    done_post = json.loads(registered_tools["list_tasks"](column="DONE", verbose=True))["DONE"]
    assert len(done_post) == 1
    assert done_post[0]["assigned_session"] == "w-dz"
    assert done_post[0]["proposed_by"]["session_id"] == "w-dz"


def test_metadata_free_rejection_preserves_literal_marker_and_leading_spaces_in_description(
    registered_tools, kanban_workspace: Path
):
    board_path = kanban_workspace / "_kanban.md"
    sidecar_path = kanban_workspace / ".kanban.json"

    registered_tools["add_task"](
        "MarkerTask",
        "DOING",
        description="before [REJECTED: note",
        session_id="w-mark",
        role="worker",
    )
    registered_tools["propose_done"]("MarkerTask", session_id="w-mark", role="worker")
    registered_tools["add_task"](
        "SpacedTask",
        "DOING",
        description="  padded details",
        session_id="w-pad",
        role="worker",
    )
    registered_tools["propose_done"]("SpacedTask", session_id="w-pad", role="worker")

    before = sidecar_path.read_bytes()
    assert json.loads(
        registered_tools["reject_review"]("MarkerTask", reason="Needs fix")
    )["success"] is True
    assert json.loads(
        registered_tools["reject_review"]("SpacedTask", reason="Needs spacing")
    )["success"] is True
    assert sidecar_path.read_bytes() == before

    done_pre = json.loads(registered_tools["list_tasks"](column="DONE", verbose=True))["DONE"]
    by_title_pre = {item["title"]: item for item in done_pre}
    assert by_title_pre["MarkerTask"]["assigned_session"] == "w-mark"
    assert by_title_pre["SpacedTask"]["assigned_session"] == "w-pad"

    project = _OfflineDraftProject()
    Syncer(LocalBoard(str(board_path)), StateManager(str(board_path)), project).sync("owner/repo")
    synced = json.loads(sidecar_path.read_text(encoding="utf-8"))
    marker_key = (
        "MarkerTask - before [REJECTED: note "
        "[REJECTED: Needs fix; rework: Rework: MarkerTask]"
    )
    spaced_key = (
        "SpacedTask -   padded details "
        "[REJECTED: Needs spacing; rework: Rework: SpacedTask]"
    )
    assert synced["tasks"][marker_key]["assigned_session"] == "w-mark"
    assert synced["tasks"][spaced_key]["assigned_session"] == "w-pad"
    assert "MarkerTask - before [REJECTED: note" not in synced["tasks"]
    assert "SpacedTask -   padded details" not in synced["tasks"]


def test_re_rejecting_synced_rejected_card_without_metadata_resolves_preceding_key(
    registered_tools, kanban_workspace: Path
):
    board_path = kanban_workspace / "_kanban.md"
    sidecar_path = kanban_workspace / ".kanban.json"

    registered_tools["add_task"](
        "RepeatRej", "DOING", description="details", session_id="w-rr", role="worker"
    )
    registered_tools["propose_done"]("RepeatRej", session_id="w-rr", role="worker")
    assert json.loads(
        registered_tools["reject_review"](
            "RepeatRej", reason="First pass", session_id="pm-1", role="pm"
        )
    )["success"] is True

    project = _OfflineDraftProject()
    Syncer(LocalBoard(str(board_path)), StateManager(str(board_path)), project).sync("owner/repo")
    first_key = (
        "RepeatRej - details [REJECTED: First pass; rework: Rework: RepeatRej]"
    )
    after_first = json.loads(sidecar_path.read_text(encoding="utf-8"))
    first_item_id = after_first["tasks"][first_key]["item_id"]

    # Move back from DONE to REVIEW and reject again without metadata.
    assert "Successfully moved" in registered_tools["move_task"](
        "RepeatRej", "DONE", "REVIEW"
    )
    before_second_reject = sidecar_path.read_bytes()
    rej2 = json.loads(
        registered_tools["reject_review"]("RepeatRej", reason="Second pass")
    )
    assert rej2["success"] is True
    assert sidecar_path.read_bytes() == before_second_reject

    # Pre-sync verbose DONE listing still surfaces the preceding card's provenance.
    done_pre = json.loads(registered_tools["list_tasks"](column="DONE", verbose=True))["DONE"]
    assert len(done_pre) == 1
    assert done_pre[0]["assigned_session"] == "w-rr"
    assert done_pre[0]["rejected_by"]["session_id"] == "pm-1"

    # Next sync binds provenance from the immediately preceding annotated key and archives it.
    Syncer(LocalBoard(str(board_path)), StateManager(str(board_path)), project).sync("owner/repo")
    after_second = json.loads(sidecar_path.read_text(encoding="utf-8"))
    assert first_key not in after_second["tasks"]
    assert first_item_id in project.archived_item_ids
    second_done = [
        rec for rec in after_second["tasks"].values() if rec.get("status") == "Done"
    ]
    assert len(second_done) == 1
    assert second_done[0]["assigned_session"] == "w-rr"
    assert second_done[0]["proposed_by"]["session_id"] == "w-rr"
    assert second_done[0]["rejected_by"]["session_id"] == "pm-1"


def test_single_owner_bound_provenance_copy_across_double_zero_meta_rejection_and_sync(
    registered_tools, kanban_workspace: Path
):
    board_path = kanban_workspace / "_kanban.md"
    sidecar_path = kanban_workspace / ".kanban.json"

    registered_tools["add_task"](
        "BoundTwice", "DOING", description="details", session_id="w-orig", role="worker"
    )
    registered_tools["propose_done"]("BoundTwice", session_id="w-orig", role="worker")
    project = _OfflineDraftProject()
    Syncer(LocalBoard(str(board_path)), StateManager(str(board_path)), project).sync("owner/repo")

    # First metadata-free rejection.
    assert json.loads(
        registered_tools["reject_review"]("BoundTwice", reason="First reject")
    )["success"] is True

    # Before syncing, add a second identical described card (no provenance) and reject without metadata.
    registered_tools["add_task"]("BoundTwice", "DOING", description="details")
    registered_tools["propose_done"]("BoundTwice")
    assert json.loads(
        registered_tools["reject_review"]("BoundTwice", reason="Second reject")
    )["success"] is True

    done_pre = json.loads(registered_tools["list_tasks"](column="DONE", verbose=True))["DONE"]
    assert len(done_pre) == 2
    pre_owners = [item["title"] for item in done_pre if item.get("assigned_session") == "w-orig"]
    assert len(pre_owners) == 1

    Syncer(LocalBoard(str(board_path)), StateManager(str(board_path)), project).sync("owner/repo")
    done_post = json.loads(registered_tools["list_tasks"](column="DONE", verbose=True))["DONE"]
    assert len(done_post) == 2
    post_owners = [item["title"] for item in done_post if item.get("assigned_session") == "w-orig"]
    assert post_owners == pre_owners


def test_legacy_bare_record_migrates_to_full_key_on_metadata_move_and_stays_attached(
    registered_tools, kanban_workspace: Path
):
    sidecar_path = kanban_workspace / ".kanban.json"

    registered_tools["add_task"]("Coverage", "TODO", description="first")
    registered_tools["add_task"]("Coverage", "DOING", description="second")
    sidecar_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "repo_node_id": None,
                "project_id": None,
                "board_key": None,
                "tasks": {
                    "Coverage": {
                        "assigned_session": "w-first",
                        "role": "worker",
                    }
                },
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    assert "Successfully moved" in registered_tools["move_task"](
        "Coverage", "TODO", "REVIEW", stage="S2"
    )

    saved = json.loads(sidecar_path.read_text(encoding="utf-8"))
    assert "Coverage" not in saved["tasks"]
    assert saved["tasks"]["Coverage - first"]["assigned_session"] == "w-first"
    assert saved["tasks"]["Coverage - first"]["stage"] == "S2"

    verbose = json.loads(registered_tools["list_tasks"](verbose=True))
    assert verbose["REVIEW"][0]["assigned_session"] == "w-first"
    assert verbose["REVIEW"][0]["stage"] == "S2"
    assert "assigned_session" not in verbose["DOING"][0]

    # Review gate still refuses self-approval by the original worker on the moved REVIEW card.
    denied = json.loads(
        registered_tools["approve_done"]("Coverage", session_id="w-first")
    )
    assert denied["success"] is False
    assert denied["error_code"] == "unauthorized_worker_approval"


def test_repeated_sections_align_legacy_owner_and_collision_detection(
    registered_tools, kanban_workspace: Path
):
    board_path = kanban_workspace / "_kanban.md"
    sidecar_path = kanban_workspace / ".kanban.json"

    # Empty TODO before DOING, then a second TODO after DOING, plus repeated DONE sections.
    board_path.write_text(
        "# Kanban\n\n"
        "## TODO\n\n"
        "## DOING\n"
        "*   [ ] Coverage - second\n\n"
        "## TODO\n"
        "*   [ ] Coverage - first\n"
        "*   [ ] Rework: Collide - Reason: older; Original task: Collide\n\n"
        "## REVIEW\n"
        "*   [ ] Collide - fresh scope\n\n"
        "## DONE\n\n"
        "## DONE\n"
        "*   [x] Collide - earlier scope\n",
        encoding="utf-8",
    )
    sidecar_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "repo_node_id": None,
                "project_id": None,
                "board_key": None,
                "tasks": {
                    "Coverage": {
                        "assigned_session": "w-grouped",
                        "role": "worker",
                    }
                },
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    # Pre-sync verbose listing and first sync both select Coverage - first in grouped TODO.
    before = json.loads(registered_tools["list_tasks"](verbose=True))
    assert before["TODO"][0]["description"] == "first"
    assert before["TODO"][0]["assigned_session"] == "w-grouped"
    assert "assigned_session" not in before["DOING"][0]

    # Rejecting Collide detects collisions in the SECOND TODO and SECOND DONE sections.
    rej = json.loads(
        registered_tools["reject_review"](
            "Collide", reason="Needs update", session_id="pm-1", role="pm"
        )
    )
    assert rej["success"] is True
    assert rej["rework"]["title"] == "Rework: Collide (#2)"
    done_list = json.loads(registered_tools["list_tasks"](column="DONE", verbose=True))["DONE"]
    assert {item["title"] for item in done_list} == {"Collide", "Collide (rejected #2)"}

    project = _OfflineDraftProject()
    Syncer(LocalBoard(str(board_path)), StateManager(str(board_path)), project).sync("owner/repo")
    after = json.loads(registered_tools["list_tasks"](verbose=True))
    todo_cov = next(item for item in after["TODO"] if item["title"] == "Coverage")
    assert todo_cov["assigned_session"] == "w-grouped"
    assert "assigned_session" not in after["DOING"][0]


def test_approve_and_reject_select_review_card_even_when_plain_card_exists_in_todo(
    registered_tools, kanban_workspace: Path, capsys: pytest.CaptureFixture
):
    registered_tools["add_task"]("Coverage", "TODO", session_id="w-todo", role="worker")
    registered_tools["add_task"](
        "Coverage", "DOING", description="review scope", session_id="w-rev", role="worker"
    )
    assert json.loads(
        registered_tools["propose_done"]("Coverage", session_id="w-rev", role="worker")
    )["success"] is True

    # Worker who owns the REVIEW card cannot self-approve it even though TODO has plain Coverage.
    denied = json.loads(
        registered_tools["approve_done"]("Coverage", session_id="w-rev")
    )
    assert denied["success"] is False
    assert denied["error_code"] == "unauthorized_worker_approval"

    # CLI approve targets the REVIEW card and leaves the TODO card intact.
    rc = cli.main(["approve", "Coverage", "--project-dir", str(kanban_workspace)])
    assert rc == 0
    assert json.loads(capsys.readouterr().out)["success"] is True
    board_after = json.loads(registered_tools["list_tasks"](verbose=True))
    assert [item["title"] for item in board_after["TODO"]] == ["Coverage"]
    assert board_after["DONE"][0]["description"] == "review scope"
    assert board_after["DONE"][0]["approved_by"]["role"] == "human_cli"

    # Same REVIEW-first lookup works for reject_review / CLI reject, while missing REVIEW keeps invalid_state.
    still_in_todo = json.loads(
        registered_tools["reject_review"]("Coverage", reason="Wrong col", role="human_cli")
    )
    assert still_in_todo["success"] is False
    assert still_in_todo["error_code"] == "invalid_state"
    assert still_in_todo["context"]["current_column"] == "TODO"


def test_single_line_normalizer_handles_long_whitespace_runs_in_linear_time():
    long_spaces = "a" + (" " * 20000) + "b"
    assert tools_mod._normalize_single_line_text(long_spaces) == long_spaces
    assert tools_mod._normalize_single_line_text("a  b\n  c  d") == "a  b c  d"



