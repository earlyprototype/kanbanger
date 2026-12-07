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
from kanbanger.server import create_server
from sync_kanban import LocalBoard, StateManager, build_sync_plan, _flatten_local_tasks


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
    stored = state["tasks"]["[GATE S1] Coverage Check"]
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

    state = json.loads((kanban_workspace / ".kanban.json").read_text(encoding="utf-8"))
    stored = state["tasks"]["Draft synthesis"]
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
    _write_board(tmp_path, extra_review="Gate S3")

    # Missing or blank --reason returns exit code 1 without mutating the board.
    assert cli.main(["reject", "Gate S3", "--project-dir", str(tmp_path)]) == 1
    assert json.loads(capsys.readouterr().err)["error_code"] == "missing_reason"

    assert cli.main(["reject", "Gate S3", "--reason", "   ", "--project-dir", str(tmp_path)]) == 1
    assert json.loads(capsys.readouterr().err)["error_code"] == "missing_reason"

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

    state = json.loads((tmp_path / ".kanban.json").read_text(encoding="utf-8"))
    assert state["tasks"]["Gate S3"]["rejected_by"]["role"] == "human_cli"
    assert state["tasks"]["Gate S3"]["rejected_by"]["reason"] == "Need blinded stream C"


def test_cli_list_filters_columns_and_surfaces_verbose_provenance(
    tmp_path: Path, capsys: pytest.CaptureFixture
):
    _write_board(tmp_path, extra_review="Review item")
    cli.main(["approve", "Review item", "--project-dir", str(tmp_path)])
    capsys.readouterr()

    assert cli.main(["list", "--column", "DONE", "--verbose", "--project-dir", str(tmp_path)]) == 0
    done_list = json.loads(capsys.readouterr().out)["DONE"]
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


