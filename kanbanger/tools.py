"""
Kanbanger MCP Tools

Callable functions that LLMs can use to interact with kanban boards.
"""

import io
import os
import re
import sys
import json
import difflib
import subprocess
import threading
from contextlib import redirect_stdout
from collections.abc import Mapping
from functools import partial
from pathlib import Path
from typing import Annotated, Optional, Tuple

from mcp.server.fastmcp import FastMCP
from pydantic import Field

# Root module, like kanban_io: the shared doctor core (issue #23). It never
# imports the mcp SDK; this package consumes its structured results.
from kanban_doctor import render_report, run_doctor
from kanban_io import (
    AUTHORIZED_REVIEWER_ROLES,
    PROVENANCE_KEYS,
    atomic_write_bytes,
    atomic_write_text,
    collect_board_task_entries,
    discover_columns,
    extract_full_task_text,
    extract_task_provenance,
    is_unsynced_provenance_record,
    kanban_lock,
    legacy_bare_provenance_owners,
    normalize_session_id,
    parse_task_title_with_description as _parse_task_title_with_description,
    read_all_task_provenance,
    read_state,
    record_task_approval,
    record_task_assignment,
    record_task_proposal,
    record_task_rejection,
    resolve_task_state_key,
    state_exists,
    state_path,
    unlink_with_retry,
    write_provenance_state,
)
from .binding import resolve_workspace
from .provision import provision_project, validate_install_mode

# S6: title-injection guard. Lines beginning with `* [` are kanban
# task entries and `## ` are column headers; allowing those patterns
# at the start of a stored title would let a malicious or careless
# add_task call create or shadow board structure.
_TASK_LINE_PREFIX_RE = re.compile(r"^\*\s+\[")
_LEADING_CHECKBOX_RE = re.compile(r"^(\s*[\*\-]\s+)\[[ xX]\]")
_LINE_BREAK_CHARS = frozenset("\r\n\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029")
_WHITESPACE_RUN_RE = re.compile(r"\s+")
_EMPTY_STATE_UNLINK_KEYS = frozenset({
    "schema_version",
    "repo_node_id",
    "project_id",
    "board_key",
    "tasks",
    "sessions",
})
TITLE_MAX_LEN = 500

# E2: stable snake_case error codes for structured MCP tool error
# returns. Stable identifiers let clients branch on failure category
# without parsing free-text messages. New codes are append-only.
ERROR_KANBAN_NOT_FOUND = "kanban_not_found"
ERROR_INVALID_COLUMN = "invalid_column"
ERROR_COLUMN_NOT_IN_BOARD = "column_not_in_board"
ERROR_INVALID_TITLE = "invalid_title"
ERROR_TASK_NOT_FOUND = "task_not_found"
ERROR_READ_FAILED = "read_failed"
ERROR_WRITE_FAILED = "write_failed"
ERROR_MISSING_GITHUB_TOKEN = "missing_github_token"
ERROR_MISSING_GITHUB_REPO = "missing_github_repo"
ERROR_SYNC_SUBPROCESS_FAILED = "sync_subprocess_failed"
ERROR_SYNC_TIMEOUT = "sync_timeout"
ERROR_GITHUB_API = "github_api_error"
ERROR_PROJECT_NOT_FOUND = "project_not_found"
ERROR_CONFIGURATION = "configuration_error"
# Review-gate primitives use this for "task exists but is in the wrong
# column for the operation." Used by propose_done, approve_done, and
# reject_review.
ERROR_INVALID_STATE = "invalid_state"
# reject_review demands a non-empty reason — empty rejections would
# create a Rework task with no actionable context.
ERROR_MISSING_REASON = "missing_reason"
# Direct creation in DONE and moves that bypass REVIEW return this code.
# The canonical path is propose_done(title), then approve_done(title).
ERROR_GATE_VIOLATION = "gate_violation"
# ADR 0002 (issue #15 step 4): the sync-state sidecar records the board's
# minted key; a mismatch means .kanban.json belongs to a DIFFERENT board
# than the one on disk (classic symptom: a copied project carrying someone
# else's sync state, or a board file swapped under an existing state).
ERROR_BOARD_KEY_MISMATCH = "board_key_mismatch"
# Worker sessions cannot self-approve or self-reject tasks in REVIEW.
ERROR_UNAUTHORIZED_WORKER_APPROVAL = "unauthorized_worker_approval"


def _error(code: str, message: str, **context) -> str:
    """E2: render a structured MCP error return as JSON.

    Shape: {"success": False, "error_code": code, "message": message,
    "context": {...optional recovery-aiding fields}}. Only error paths
    use this shape; success returns keep their existing shape to
    minimise client churn.
    """
    payload = {
        "success": False,
        "error_code": code,
        "message": message,
    }
    if context:
        payload["context"] = context
    return json.dumps(payload, indent=2)


def _ok(**payload) -> str:
    """Render a structured MCP tool success return as JSON.

    Mirrors `_error`'s shape with `success: True`. Used by the
    review-gate primitives where a structured return (task, transition,
    optional reason) is more useful than a plain success string. The
    audit-era tools (add_task, move_task, delete_task) keep their
    plain-string success returns to avoid client churn; only the new
    coordination primitives use this richer shape.
    """
    return json.dumps({"success": True, **payload}, indent=2)


def _missing_github_credentials(environ: Mapping[str, str]) -> Optional[str]:
    for name, code in (("GITHUB_TOKEN", ERROR_MISSING_GITHUB_TOKEN),
                       ("GITHUB_REPO", ERROR_MISSING_GITHUB_REPO)):
        if not environ.get(name):
            return _error(
                code, f"{name} environment variable not set. "
                "Run the `doctor` tool to diagnose sync configuration.",
            )
    return None


def _classify_sync_stderr(stderr: str) -> str:
    """E2: map sync_kanban subprocess stderr to a structured error_code.

    The subprocess raises typed exceptions from E1 and the CLI wrapper
    formats them as 'Error: <message>' on stderr. This mirror table
    avoids clients parsing free-text. Append-only: add a new branch
    for any new E1 exception class introduced in sync_kanban.
    """
    if not stderr:
        return ERROR_SYNC_SUBPROCESS_FAILED
    # Inspect each error line; first match wins.
    for line in stderr.splitlines():
        line = line.strip()
        if not line.startswith("Error:"):
            continue
        body = line[len("Error:"):].strip()
        if "GITHUB_TOKEN" in body:
            return ERROR_MISSING_GITHUB_TOKEN
        if "GITHUB_REPO" in body or "--repo" in body:
            return ERROR_MISSING_GITHUB_REPO
        if "belongs to a different board" in body:
            return ERROR_BOARD_KEY_MISMATCH
        if body.startswith("File not found"):
            return ERROR_KANBAN_NOT_FOUND
        if (
            body.startswith("GitHub API returned")
            or body.startswith("GraphQL errors")
            or body.startswith("GitHub API request failed")
        ):
            return ERROR_GITHUB_API
        if "No projects found" in body or "Project #" in body:
            return ERROR_PROJECT_NOT_FOUND
        if body.startswith("requests not installed"):
            return ERROR_CONFIGURATION
        if "No 'Status' field" in body:
            return ERROR_GITHUB_API
        return ERROR_CONFIGURATION  # generic Error: line we don't recognise
    return ERROR_SYNC_SUBPROCESS_FAILED


def _parse_task_title(line: str) -> Optional[str]:
    """Extract the title portion of a markdown task line, or None.

    Mirrors the parsing list_tasks already does: strip the leading bullet,
    optional `[ ]` / `[x]` checkbox, and any ` - description` suffix.
    Returns None for lines that aren't task entries.

    R5: this is the canonical title extraction used by move_task /
    delete_task for exact-equality comparison and near-match suggestions.
    D8: delegates to the shared `kanban_io.parse_task_title_with_description`
    so MCP-tools and sync_kanban use the same parser.
    """
    parsed = _parse_task_title_with_description(line)
    return parsed[0] if parsed is not None else None


def _normalize_single_line_text(text: str) -> str:
    """Collapse whitespace runs containing line breaks to spaces in linear time.

    Single-line text without any line-break character is returned verbatim.
    """
    if not any(ch in _LINE_BREAK_CHARS for ch in text):
        return text
    stripped = text.strip()
    if not stripped:
        return ""
    return _WHITESPACE_RUN_RE.sub(
        lambda m: " " if any(ch in _LINE_BREAK_CHARS for ch in m.group(0)) else m.group(0),
        stripped,
    )


def _format_rework_entries(
    title: str,
    reason: str,
    *,
    description: Optional[str] = None,
    done_title: Optional[str] = None,
    rework_title: Optional[str] = None,
) -> Tuple[str, str]:
    """Return the (done-line, rework-line) pair for a Pattern C reject.

    done-line:   re-emits the original task with [x] checkbox and a
                 REJECTED annotation + pointer to the Rework task.
                 When the original card carried a description, preserve it
                 so distinct described cards keep separate identities and
                 can still be linked back to their pre-rejection records.
    rework-line: the new Rework task with the reason as its description
                 plus a pointer back to the original.

    Lines are returned WITHOUT trailing newlines so they slot directly
    into a `content.split("\\n")` list — `'\\n'.join(...)` reconstitutes
    the file. Caller has already validated and normalized `reason`.
    """
    effective_done_title = done_title or title
    effective_rework_title = rework_title or f"Rework: {title}"
    annotation = f"REJECTED: {reason}; rework: {effective_rework_title}"
    if description:
        done_line = (
            f"*   [x] {effective_done_title} - {description} [{annotation}]"
        )
    else:
        done_line = f"*   [x] {effective_done_title} - {annotation}"
    rework_line = (
        f"*   [ ] {effective_rework_title} - "
        f"Reason: {reason}; Original task: {title}"
    )
    return done_line, rework_line


def _find_task_column(
    lines: list,
    title: str,
    *,
    preferred_column: Optional[str] = None,
) -> Tuple[Optional[str], Optional[int], Optional[str]]:
    """Walk the board and locate the task by exact-title equality.

    Iterates `lines` looking for `## <column>` headers and task entries.
    When `preferred_column` is provided (for example `"REVIEW"` in
    `approve_done`/`reject_review` or `"DOING"` in `propose_done`), returns a
    match in that column first so an earlier column carrying the same bare
    title does not mask the actionable card. Otherwise returns the first match
    in document order.
    """
    first_match: Tuple[Optional[str], Optional[int], Optional[str]] = (None, None, None)
    current_column: Optional[str] = None
    for i, line in enumerate(lines):
        s = line.strip()
        if s.startswith("## "):
            current_column = s[3:].strip() or None
            continue
        if current_column is None:
            continue
        parsed = _parse_task_title(line)
        if parsed is not None and parsed == title:
            if preferred_column is not None and current_column == preferred_column:
                return current_column, i, line
            if first_match[0] is None:
                first_match = (current_column, i, line)
                if preferred_column is None:
                    return first_match
    return first_match


def validate_task_title(title: str) -> Tuple[bool, Optional[str]]:
    """Return (ok, error_message) for a candidate task title.

    S6: pure validator (no normalization, no I/O) so callers can reuse
    it for E2's structured-error refactor and for future per-field
    validators. Rejects:
      - empty / whitespace-only titles
      - newlines (would split a task across markdown lines)
      - leading '## ' (would be parsed as a new column header)
      - leading '* [' patterns (would be parsed as a new task line)
      - titles over TITLE_MAX_LEN characters
    Caller is responsible for tab-to-space normalization before
    validation if desired.
    """
    if not title or not title.strip():
        return False, "title is empty"
    if "\n" in title:
        return False, "title contains a newline character"
    if title.startswith("## "):
        return False, (
            "title starts with '## ', which would be parsed as a new "
            "column header and corrupt the board"
        )
    if _TASK_LINE_PREFIX_RE.match(title):
        return False, (
            "title starts with '* [' (markdown task syntax), which "
            "would be parsed as a new task entry"
        )
    if len(title) > TITLE_MAX_LEN:
        return False, (
            f"title exceeds {TITLE_MAX_LEN} character limit "
            f"({len(title)} chars)"
        )
    return True, None


def get_workspace() -> str:
    """Get the current workspace directory (ADR 0002 binding precedence).

    Delegates to kanbanger.binding.resolve_workspace:
      KANBANGER_WORKSPACE env (explicit pin, back-compat with every
      provisioned .mcp.json) > walk-up discovery from the server cwd to
      the nearest ancestor containing `_kanban.md` > cwd fallback
      (unprovisioned workspace).

    S2 property preserved: always an absolute canonical path (`..`
    segments and symlinks collapsed) so resolution is predictable
    regardless of the process cwd.
    """
    return str(resolve_workspace())


def get_kanban_path() -> str:
    """Get the path to the kanban board file."""
    return os.path.join(get_workspace(), "_kanban.md")


def _resolve_target_workspace(workspace: Optional[str]) -> Tuple[str, str]:
    """Return `(workspace_dir, kanban_md_path)` for an explicit or default workspace."""
    ws = workspace if workspace is not None else get_workspace()
    return ws, os.path.join(ws, "_kanban.md")


def _check_reviewer_role_prelock(
    title: str,
    action: str,
    session_id: Optional[str],
    role: Optional[str],
) -> Optional[str]:
    """Refuse non-reviewer roles before acquiring `.kanban.lock`."""
    if role is None:
        return None
    norm_role = role.strip().lower()
    if norm_role not in AUTHORIZED_REVIEWER_ROLES:
        return _error(
            ERROR_UNAUTHORIZED_WORKER_APPROVAL,
            f"Caller role '{role}' is not authorized to run {action} on '{title}'. "
            "Only human or PM reviewers (human, human_cli, human_principal, pm) "
            "can approve or reject tasks in REVIEW.",
            title=title,
            action=action,
            role=role,
            session_id=session_id,
            allowed_roles=sorted(AUTHORIZED_REVIEWER_ROLES),
        )
    return None


def _column_bare_titles(lines: list, column: str) -> set:
    """Return bare task titles across every `## <column>` section on the board."""
    titles: set = set()
    current_column: Optional[str] = None
    for line in lines:
        s = line.strip()
        if s.startswith("## "):
            current_column = s[3:].strip() or None
            continue
        if current_column == column:
            parsed = _parse_task_title(line)
            if parsed is not None:
                titles.add(parsed)
    return titles


def _resolve_mutation_write_keys(
    state: Optional[dict],
    resolved_state_key: str,
    full_title: Optional[str],
) -> Tuple[str, Optional[str]]:
    """Return `(target_key, source_key_to_migrate)` for a metadata-bearing write.

    When a described card resolved to an unsynced legacy bare-title record,
    migrate that bare record onto the card's full key in the same locked write
    so moving the card cannot transfer the bare record to another card.
    """
    canonical_full = (
        full_title.strip()
        if isinstance(full_title, str) and full_title.strip()
        else None
    )
    if (
        canonical_full
        and canonical_full != resolved_state_key
        and isinstance(state, dict)
        and isinstance(state.get("tasks"), dict)
        and is_unsynced_provenance_record(state["tasks"].get(resolved_state_key))
    ):
        return canonical_full, resolved_state_key
    return resolved_state_key, None


def _resolve_board_task_state_key(
    lines: list,
    state: Optional[dict],
    title: str,
    full_title: Optional[str],
) -> str:
    """Resolve `state["tasks"]` key using column-bounded single-owner rules."""
    plain_titles, bare_owners, rejected_owners = legacy_bare_provenance_owners(
        lines, state
    )
    canonical_title = title.strip()
    canonical_full = (
        full_title.strip()
        if isinstance(full_title, str) and full_title.strip()
        else None
    )
    return resolve_task_state_key(
        state,
        canonical_title,
        full_title=canonical_full,
        plain_card_exists=(canonical_title in plain_titles),
        allow_bare_fallback=(
            canonical_full is not None
            and bare_owners.get(canonical_title) == canonical_full
        ),
        rejected_source_key=(
            rejected_owners.get(canonical_full) if canonical_full else None
        ),
    )


def _set_task_checkbox(line: str, checked: bool) -> str:
    """Update only the leading markdown checkbox on a task line."""
    box = "[x]" if checked else "[ ]"
    return _LEADING_CHECKBOX_RE.sub(rf"\1{box}", line, count=1)


def _read_board_snapshot(kanban_path: str) -> Tuple[str, bytes, int]:
    """Read `_kanban.md` under lock and capture raw bytes and mtime for rollback."""
    with open(kanban_path, "rb") as f:
        raw = f.read()
        mtime_ns = os.fstat(f.fileno()).st_mtime_ns
    text = raw.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
    return text, raw, mtime_ns


def _write_board_and_sidecar(
    kanban_path: str,
    new_content: str,
    original_bytes: bytes,
    original_mtime_ns: int,
    sidecar_fn=None,
) -> Optional[str]:
    """Write `_kanban.md` and optional sidecar under lock; restore board on sidecar failure."""
    try:
        atomic_write_text(kanban_path, new_content)
    except Exception as e:
        return _error(
            ERROR_WRITE_FAILED,
            f"Error writing kanban board: {str(e)}",
        )
    if sidecar_fn is None:
        return None
    try:
        sidecar_fn()
    except Exception as e:
        try:
            atomic_write_bytes(
                Path(kanban_path),
                original_bytes,
                mtime_ns=original_mtime_ns,
            )
        except Exception as rollback_err:
            return _error(
                ERROR_WRITE_FAILED,
                f"Error writing kanban state: {e}; "
                f"rollback of _kanban.md also failed: {rollback_err}",
                board_rolled_back=False,
                rollback_error=str(rollback_err),
            )
        return _error(
            ERROR_WRITE_FAILED,
            f"Error writing kanban state (board changes rolled back): {e}",
            board_rolled_back=True,
        )
    return None


def _check_reviewer_session_locked(
    title: str,
    action: str,
    session_id: Optional[str],
    role: Optional[str],
    state: Optional[dict],
    *,
    full_title: Optional[str] = None,
    state_key: Optional[str] = None,
) -> Optional[str]:
    """Refuse worker self-approval when `session_id` matches task provenance."""
    clean_sid = normalize_session_id(session_id)
    if clean_sid is None:
        return None
    norm_role = role.strip().lower() if isinstance(role, str) else None
    if norm_role == "human_cli":
        return None
    if not isinstance(state, dict):
        return None

    canonical_title = title.strip()
    tasks = state.get("tasks", {})
    if not isinstance(tasks, dict):
        tasks = {}

    if state_key is None:
        state_key = resolve_task_state_key(
            state,
            canonical_title,
            full_title=full_title,
        )
    task_record = tasks.get(state_key)
    if not isinstance(task_record, dict):
        for raw_key, candidate in tasks.items():
            if (
                isinstance(raw_key, str)
                and isinstance(candidate, dict)
                and raw_key.strip() == state_key
            ):
                task_record = candidate
                break

    if isinstance(task_record, dict):
        assigned_sid = normalize_session_id(
            task_record.get("assigned_session")
            if isinstance(task_record.get("assigned_session"), str)
            else None
        )
        proposed_by = task_record.get("proposed_by")
        raw_proposed_sid = (
            proposed_by.get("session_id")
            if isinstance(proposed_by, dict)
            else None
        )
        proposed_sid = normalize_session_id(
            raw_proposed_sid if isinstance(raw_proposed_sid, str) else None
        )
        if assigned_sid == clean_sid or proposed_sid == clean_sid:
            return _error(
                ERROR_UNAUTHORIZED_WORKER_APPROVAL,
                f"Session '{clean_sid}' cannot run {action} on its own task '{canonical_title}'. "
                "Worker sessions cannot approve or reject work they executed or proposed. "
                "Use `kanbanger approve` or `kanbanger reject` from a terminal.",
                title=canonical_title,
                action=action,
                session_id=session_id,
                role=role,
                assigned_session=assigned_sid,
                proposed_session=proposed_sid,
            )

    sessions = state.get("sessions")
    if isinstance(sessions, dict):
        for sess_key, sess_record in sessions.items():
            if not isinstance(sess_record, dict):
                continue
            key_match = isinstance(sess_key, str) and sess_key.strip() == clean_sid
            rec_sid = sess_record.get("session_id")
            val_match = isinstance(rec_sid, str) and rec_sid.strip() == clean_sid
            if key_match or val_match:
                sess_role = sess_record.get("role")
                if (
                    isinstance(sess_role, str)
                    and sess_role.strip().lower() not in AUTHORIZED_REVIEWER_ROLES
                ):
                    return _error(
                        ERROR_UNAUTHORIZED_WORKER_APPROVAL,
                        f"Session '{clean_sid}' is registered as worker role '{sess_role}' "
                        f"and cannot run {action} on '{canonical_title}'.",
                        title=canonical_title,
                        action=action,
                        session_id=session_id,
                        registered_role=sess_role,
                        allowed_roles=sorted(AUTHORIZED_REVIEWER_ROLES),
                    )

    for other_record in tasks.values():
        if not isinstance(other_record, dict):
            continue
        other_role = other_record.get("role")
        other_assigned = other_record.get("assigned_session")
        if (
            isinstance(other_assigned, str)
            and other_assigned.strip() == clean_sid
            and isinstance(other_role, str)
            and other_role.strip().lower() not in AUTHORIZED_REVIEWER_ROLES
        ):
            return _error(
                ERROR_UNAUTHORIZED_WORKER_APPROVAL,
                f"Session '{clean_sid}' is recorded with worker role '{other_role}' "
                f"and cannot run {action} on '{canonical_title}'.",
                title=canonical_title,
                action=action,
                session_id=session_id,
                registered_role=other_role,
                allowed_roles=sorted(AUTHORIZED_REVIEWER_ROLES),
            )
        other_prop = other_record.get("proposed_by")
        if isinstance(other_prop, dict):
            prop_role = other_prop.get("role")
            prop_sid = other_prop.get("session_id")
            if (
                isinstance(prop_sid, str)
                and prop_sid.strip() == clean_sid
                and isinstance(prop_role, str)
                and prop_role.strip().lower() not in AUTHORIZED_REVIEWER_ROLES
            ):
                return _error(
                    ERROR_UNAUTHORIZED_WORKER_APPROVAL,
                    f"Session '{clean_sid}' is recorded with worker role '{prop_role}' "
                    f"and cannot run {action} on '{canonical_title}'.",
                    title=canonical_title,
                    action=action,
                    session_id=session_id,
                    registered_role=prop_role,
                    allowed_roles=sorted(AUTHORIZED_REVIEWER_ROLES),
                )
    return None


def _add_task(
    title: str,
    column: str = "TODO",
    description: str = "",
    session_id: Optional[str] = None,
    role: Optional[str] = None,
    stage: Optional[str] = None,
    model: Optional[str] = None,
    *,
    workspace: Optional[str] = None,
) -> str:
    ws, kanban_path = _resolve_target_workspace(workspace)

    if not os.path.exists(kanban_path):
        return _error(
            ERROR_KANBAN_NOT_FOUND,
            f"Kanban board not found at {kanban_path}",
            kanban_path=kanban_path,
        )

    valid_columns = discover_columns(ws)
    if column not in valid_columns:
        return _error(
            ERROR_INVALID_COLUMN,
            f"Invalid column '{column}'. Must be one of: {', '.join(valid_columns)}",
            column=column,
            valid_columns=valid_columns,
        )

    title = title.replace("\t", " ")
    ok, err = validate_task_title(title)
    if not ok:
        return _error(ERROR_INVALID_TITLE, err)
    title = title.strip()
    ok, err = validate_task_title(title)
    if not ok:
        return _error(ERROR_INVALID_TITLE, err)

    if column == "DONE":
        return _error(
            ERROR_GATE_VIOLATION,
            "Direct add_task to DONE bypasses the REVIEW gate. Create work "
            "in DOING, then use propose_done(title) to move it to REVIEW "
            "and approve_done(title) to land in DONE.",
            title=title,
            column=column,
            canonical_path=["propose_done", "approve_done"],
        )

    has_meta = any(
        v is not None
        for v in (normalize_session_id(session_id), role, stage, model)
    )

    with kanban_lock(ws):
        try:
            content, original_bytes, original_mtime_ns = _read_board_snapshot(kanban_path)
        except Exception as e:
            return _error(
                ERROR_READ_FAILED,
                f"Error reading kanban board: {str(e)}",
            )

        state = None
        if has_meta:
            try:
                state = read_state(ws)
            except Exception as e:
                return _error(
                    ERROR_READ_FAILED,
                    f"Error reading kanban state: {str(e)}",
                )

        column_header = f"## {column}"
        if column_header not in content:
            return _error(
                ERROR_COLUMN_NOT_IN_BOARD,
                f"Column '{column}' not found in kanban board",
                column=column,
            )

        task_line = f"*   [ ] {title}"
        normalized_description = (
            _normalize_single_line_text(description) if description else ""
        )
        if normalized_description:
            task_line += f" - {normalized_description}"
        full_title = extract_full_task_text(task_line)

        lines = content.split('\n')
        col_start_idx = next(
            (i for i, line in enumerate(lines) if line.strip() == column_header),
            None,
        )
        if col_start_idx is None:
            return _error(
                ERROR_COLUMN_NOT_IN_BOARD,
                f"Column '{column}' not found in kanban board",
                column=column,
            )
        col_end_idx = next(
            (i for i in range(col_start_idx + 1, len(lines))
             if lines[i].strip().startswith("## ")),
            len(lines),
        )
        existing_tasks = [
            ln for ln in lines[col_start_idx + 1:col_end_idx]
            if ln.strip().startswith(("*", "-"))
        ]
        existing_tasks.append(task_line)
        new_section = [""] + existing_tasks + [""]
        lines = lines[:col_start_idx + 1] + new_section + lines[col_end_idx:]

        sidecar_fn = None
        if has_meta:
            state_key = full_title or title
            sidecar_fn = partial(
                record_task_assignment,
                ws,
                state_key,
                session_id=session_id,
                role=role,
                stage=stage,
                model=model,
                state=state,
            )

        if err_resp := _write_board_and_sidecar(
            kanban_path,
            '\n'.join(lines),
            original_bytes,
            original_mtime_ns,
            sidecar_fn=sidecar_fn,
        ):
            return err_resp

    return f"Successfully added task '{title}' to {column}"


def _move_task(
    title: str,
    from_column: str,
    to_column: str,
    session_id: Optional[str] = None,
    role: Optional[str] = None,
    stage: Optional[str] = None,
    model: Optional[str] = None,
    *,
    workspace: Optional[str] = None,
) -> str:
    if isinstance(title, str):
        title = title.strip()
    ws, kanban_path = _resolve_target_workspace(workspace)

    if not os.path.exists(kanban_path):
        return _error(
            ERROR_KANBAN_NOT_FOUND,
            f"Kanban board not found at {kanban_path}",
            kanban_path=kanban_path,
        )

    valid_columns = discover_columns(ws)
    if from_column not in valid_columns:
        return _error(
            ERROR_INVALID_COLUMN,
            f"Invalid from_column '{from_column}'",
            column=from_column,
            valid_columns=valid_columns,
        )
    if to_column not in valid_columns:
        return _error(
            ERROR_INVALID_COLUMN,
            f"Invalid to_column '{to_column}'",
            column=to_column,
            valid_columns=valid_columns,
        )

    if to_column == "DONE" and from_column != "REVIEW":
        actual_column = None
        try:
            with open(kanban_path, 'r', encoding='utf-8') as f:
                _peek_content = f.read()
            _peek_lines = _peek_content.split('\n')
            actual_column, _, _ = _find_task_column(_peek_lines, title)
        except Exception:
            actual_column = None
        return _error(
            ERROR_GATE_VIOLATION,
            f"Direct move_task to DONE from {from_column} bypasses the "
            f"REVIEW gate. The canonical path is propose_done(title) "
            f"to move DOING -> REVIEW, then approve_done(title) to "
            f"land in DONE. Use reject_review(title, reason) if the "
            f"work needs rework.",
            title=title,
            from_column=from_column,
            to_column=to_column,
            actual_column=actual_column,
            canonical_path=["propose_done", "approve_done"],
        )

    if to_column == "DONE":
        if refusal := _check_reviewer_role_prelock(title, "move_task", session_id, role):
            return refusal

    clean_sid = normalize_session_id(session_id)
    has_meta = any(
        v is not None
        for v in (clean_sid, role, stage, model)
    )
    need_state_for_gate = (
        to_column == "DONE"
        and clean_sid is not None
        and (role is None or role.strip().lower() != "human_cli")
        and state_exists(ws)
    )

    with kanban_lock(ws):
        try:
            content, original_bytes, original_mtime_ns = _read_board_snapshot(kanban_path)
        except Exception as e:
            return _error(
                ERROR_READ_FAILED,
                f"Error reading kanban board: {str(e)}",
            )

        state = None
        if has_meta or need_state_for_gate:
            try:
                state = read_state(ws)
            except Exception as e:
                return _error(
                    ERROR_READ_FAILED,
                    f"Error reading kanban state: {str(e)}",
                )

        lines = content.split('\n')

        task_line = None
        task_index = None
        in_from_column = False
        seen_titles: list = []

        for i, line in enumerate(lines):
            s = line.strip()
            if s == f"## {from_column}":
                in_from_column = True
                continue
            if s.startswith("## ") and in_from_column:
                break

            if in_from_column:
                parsed = _parse_task_title(line)
                if parsed is not None:
                    seen_titles.append(parsed)
                    if parsed == title:
                        task_line = line
                        task_index = i
                        break

        full_title = extract_full_task_text(task_line) if task_line is not None else None
        resolved_state_key = (
            _resolve_board_task_state_key(lines, state, title, full_title)
            if state is not None
            else None
        )

        if to_column == "DONE":
            if refusal := _check_reviewer_session_locked(
                title,
                "move_task",
                session_id,
                role,
                state,
                full_title=full_title,
                state_key=resolved_state_key,
            ):
                return refusal

        if task_line is None:
            suggestions = difflib.get_close_matches(title, seen_titles, n=3, cutoff=0.6)
            if suggestions:
                hint = ", ".join(repr(s) for s in suggestions)
                return _error(
                    ERROR_TASK_NOT_FOUND,
                    f"Task '{title}' not found in {from_column}. "
                    f"Did you mean: {hint}?",
                    title=title,
                    column=from_column,
                    available_titles=seen_titles,
                    suggestions=suggestions,
                )
            return _error(
                ERROR_TASK_NOT_FOUND,
                f"Task '{title}' not found in {from_column}",
                title=title,
                column=from_column,
                available_titles=seen_titles,
            )

        if not any(line.strip() == f"## {to_column}" for line in lines):
            return _error(
                ERROR_COLUMN_NOT_IN_BOARD,
                f"Column '{to_column}' not found in kanban board",
                title=title,
                column=to_column,
            )

        lines.pop(task_index)
        task_line = _set_task_checkbox(task_line, checked=(to_column == "DONE"))

        for i, line in enumerate(lines):
            if line.strip() == f"## {to_column}":
                lines.insert(i + 1, task_line)
                break

        sidecar_fn = None
        if has_meta:
            state_key = (
                resolved_state_key
                if resolved_state_key is not None
                else _resolve_board_task_state_key(lines, state, title, full_title)
            )
            write_key, migrate_from = _resolve_mutation_write_keys(
                state, state_key, full_title
            )
            if to_column == "DONE":
                sidecar_fn = partial(
                    record_task_approval,
                    ws,
                    write_key,
                    session_id=session_id,
                    role=role,
                    stage=stage,
                    model=model,
                    state=state,
                    source_title=migrate_from,
                )
            else:
                sidecar_fn = partial(
                    record_task_assignment,
                    ws,
                    write_key,
                    session_id=session_id,
                    role=role,
                    stage=stage,
                    model=model,
                    state=state,
                    source_title=migrate_from,
                )

        if err_resp := _write_board_and_sidecar(
            kanban_path,
            '\n'.join(lines),
            original_bytes,
            original_mtime_ns,
            sidecar_fn=sidecar_fn,
        ):
            return err_resp

    return f"Successfully moved '{title}' from {from_column} to {to_column}"


def _delete_task(
    title: str,
    column: str,
    *,
    workspace: Optional[str] = None,
) -> str:
    if isinstance(title, str):
        title = title.strip()
    ws, kanban_path = _resolve_target_workspace(workspace)

    if not os.path.exists(kanban_path):
        return _error(
            ERROR_KANBAN_NOT_FOUND,
            f"Kanban board not found at {kanban_path}",
            kanban_path=kanban_path,
        )

    valid_columns = discover_columns(ws)
    if column not in valid_columns:
        return _error(
            ERROR_INVALID_COLUMN,
            f"Invalid column '{column}'",
            column=column,
            valid_columns=valid_columns,
        )

    with kanban_lock(ws):
        try:
            content, original_bytes, original_mtime_ns = _read_board_snapshot(kanban_path)
        except Exception as e:
            return _error(
                ERROR_READ_FAILED,
                f"Error reading kanban board: {str(e)}",
            )

        lines = content.split('\n')

        task_index = None
        deleted_line = None
        in_column = False
        seen_titles: list = []

        for i, line in enumerate(lines):
            s = line.strip()
            if s == f"## {column}":
                in_column = True
                continue
            if s.startswith("## ") and in_column:
                break

            if in_column:
                parsed = _parse_task_title(line)
                if parsed is not None:
                    seen_titles.append(parsed)
                    if parsed == title:
                        task_index = i
                        deleted_line = line
                        break

        if task_index is None:
            suggestions = difflib.get_close_matches(title, seen_titles, n=3, cutoff=0.6)
            if suggestions:
                hint = ", ".join(repr(s) for s in suggestions)
                return _error(
                    ERROR_TASK_NOT_FOUND,
                    f"Task '{title}' not found in {column}. "
                    f"Did you mean: {hint}?",
                    title=title,
                    column=column,
                    available_titles=seen_titles,
                    suggestions=suggestions,
                )
            return _error(
                ERROR_TASK_NOT_FOUND,
                f"Task '{title}' not found in {column}",
                title=title,
                column=column,
                available_titles=seen_titles,
            )

        full_title = extract_full_task_text(deleted_line) if deleted_line is not None else None
        original_lines = list(lines)
        lines.pop(task_index)
        while (
            0 < task_index < len(lines)
            and lines[task_index].strip() == ""
            and lines[task_index - 1].strip() == ""
        ):
            lines.pop(task_index)

        unsynced_state_to_clean = None
        unlink_never_synced_sidecar = False
        if state_exists(ws):
            try:
                candidate_state = read_state(ws)
                state_key = _resolve_board_task_state_key(
                    original_lines, candidate_state, title, full_title
                )
                existing_record = candidate_state.get("tasks", {}).get(state_key)
                if isinstance(existing_record, dict) and not existing_record.get("item_id"):
                    del candidate_state["tasks"][state_key]
                    if (
                        set(candidate_state.keys()) <= _EMPTY_STATE_UNLINK_KEYS
                        and not candidate_state["tasks"]
                        and candidate_state.get("repo_node_id") is None
                        and candidate_state.get("project_id") is None
                        and not candidate_state.get("sessions")
                    ):
                        unlink_never_synced_sidecar = True
                    else:
                        unsynced_state_to_clean = candidate_state
            except (OSError, ValueError):
                unsynced_state_to_clean = None

        sidecar_fn = None
        if unlink_never_synced_sidecar:
            sidecar_fn = partial(unlink_with_retry, Path(state_path(ws)))
        elif unsynced_state_to_clean is not None:
            sidecar_fn = partial(write_provenance_state, ws, unsynced_state_to_clean)

        if err_resp := _write_board_and_sidecar(
            kanban_path,
            '\n'.join(lines),
            original_bytes,
            original_mtime_ns,
            sidecar_fn=sidecar_fn,
        ):
            return err_resp

    return f"Successfully deleted task '{title}' from {column}"


def _list_tasks(
    column: Optional[str] = None,
    verbose: bool = False,
    *,
    workspace: Optional[str] = None,
) -> str:
    ws, kanban_path = _resolve_target_workspace(workspace)

    if not os.path.exists(kanban_path):
        return _error(
            ERROR_KANBAN_NOT_FOUND,
            f"Kanban board not found at {kanban_path}",
            kanban_path=kanban_path,
        )

    raw_state: Optional[dict] = None
    if verbose:
        try:
            with kanban_lock(ws):
                with open(kanban_path, 'r', encoding='utf-8') as f:
                    content = f.read()
                if state_exists(ws):
                    try:
                        raw_state = read_state(ws)
                    except (OSError, ValueError):
                        raw_state = None
        except Exception as e:
            return _error(
                ERROR_READ_FAILED,
                f"Error reading kanban board: {str(e)}",
            )
    else:
        try:
            with open(kanban_path, 'r', encoding='utf-8') as f:
                content = f.read()
        except Exception as e:
            return _error(
                ERROR_READ_FAILED,
                f"Error reading kanban board: {str(e)}",
            )

    lines = content.split('\n')
    plain_titles_on_board: set = set()
    bare_owners: dict = {}
    rejected_owners: dict = {}
    if verbose:
        plain_titles_on_board, bare_owners, rejected_owners = (
            legacy_bare_provenance_owners(lines, raw_state)
        )

    raw_tasks = (
        raw_state.get("tasks", {})
        if isinstance(raw_state, dict) and isinstance(raw_state.get("tasks"), dict)
        else {}
    )
    tasks: dict = {}
    seen_per_column: dict = {}
    current_column = None

    for line in lines:
        if line.strip().startswith("## "):
            current_column = line.strip()[3:].strip()
            tasks.setdefault(current_column, [])
            seen_per_column.setdefault(current_column, set())
        elif current_column:
            parsed = _parse_task_title_with_description(line)
            if parsed is not None:
                title, description = parsed
                if title in seen_per_column[current_column]:
                    print(
                        f"Warning: duplicate task title in column "
                        f"'{current_column}': '{title}'. Keeping first "
                        f"occurrence; dropping subsequent duplicate.",
                        file=sys.stderr,
                    )
                    continue
                seen_per_column[current_column].add(title)
                if verbose:
                    item_dict = {"title": title, "description": description}
                    full_text = extract_full_task_text(line)
                    state_key = resolve_task_state_key(
                        raw_state,
                        title,
                        full_title=full_text,
                        plain_card_exists=(title in plain_titles_on_board),
                        allow_bare_fallback=(
                            full_text is not None
                            and bare_owners.get(title) == full_text
                        ),
                        rejected_source_key=(
                            rejected_owners.get(full_text) if full_text else None
                        ),
                    )
                    task_prov = extract_task_provenance(raw_tasks.get(state_key))
                    if task_prov:
                        item_dict.update(task_prov)
                    tasks[current_column].append(item_dict)
                else:
                    tasks[current_column].append(title)

    if column:
        if column in tasks:
            return json.dumps({column: tasks[column]}, indent=2)
        return _error(
            ERROR_INVALID_COLUMN,
            f"Invalid column '{column}'",
            column=column,
            valid_columns=list(tasks.keys()),
        )

    return json.dumps(tasks, indent=2)


def _propose_done(
    title: str,
    session_id: Optional[str] = None,
    role: Optional[str] = None,
    stage: Optional[str] = None,
    model: Optional[str] = None,
    *,
    workspace: Optional[str] = None,
) -> str:
    if isinstance(title, str):
        title = title.strip()
    ws, kanban_path = _resolve_target_workspace(workspace)
    if not os.path.exists(kanban_path):
        return _error(
            ERROR_KANBAN_NOT_FOUND,
            f"Kanban board not found at {kanban_path}",
            kanban_path=kanban_path,
        )

    has_meta = any(
        v is not None
        for v in (normalize_session_id(session_id), role, stage, model)
    )

    with kanban_lock(ws):
        try:
            content, original_bytes, original_mtime_ns = _read_board_snapshot(kanban_path)
        except Exception as e:
            return _error(
                ERROR_READ_FAILED,
                f"Error reading kanban board: {str(e)}",
            )

        state = None
        if has_meta:
            try:
                state = read_state(ws)
            except Exception as e:
                return _error(
                    ERROR_READ_FAILED,
                    f"Error reading kanban state: {str(e)}",
                )

        lines = content.split('\n')
        found_in_column, found_index, found_line = _find_task_column(
            lines, title, preferred_column="DOING"
        )

        if found_in_column is None:
            return _error(
                ERROR_TASK_NOT_FOUND,
                f"Task '{title}' not found in any column",
                title=title,
            )
        if found_in_column != "DOING":
            return _error(
                ERROR_INVALID_STATE,
                f"Task '{title}' is in {found_in_column}, not DOING. "
                f"propose_done moves DOING -> REVIEW only.",
                title=title,
                current_column=found_in_column,
                expected_column="DOING",
            )

        if not any(line.strip() == "## REVIEW" for line in lines):
            return _error(
                ERROR_COLUMN_NOT_IN_BOARD,
                "Column 'REVIEW' not found in kanban board",
                title=title,
                column="REVIEW",
            )

        full_title = extract_full_task_text(found_line)
        resolved_state_key = (
            _resolve_board_task_state_key(lines, state, title, full_title)
            if has_meta
            else None
        )
        lines.pop(found_index)
        for i, line in enumerate(lines):
            if line.strip() == "## REVIEW":
                lines.insert(i + 1, found_line)
                break

        sidecar_fn = None
        if has_meta:
            state_key = (
                resolved_state_key
                if resolved_state_key is not None
                else _resolve_board_task_state_key(lines, state, title, full_title)
            )
            write_key, migrate_from = _resolve_mutation_write_keys(
                state, state_key, full_title
            )
            sidecar_fn = partial(
                record_task_proposal,
                ws,
                write_key,
                session_id=session_id,
                role=role,
                stage=stage,
                model=model,
                state=state,
                source_title=migrate_from,
            )

        if err_resp := _write_board_and_sidecar(
            kanban_path,
            '\n'.join(lines),
            original_bytes,
            original_mtime_ns,
            sidecar_fn=sidecar_fn,
        ):
            return err_resp

    return _ok(task={"title": title, "from_column": "DOING",
                     "to_column": "REVIEW"})


def _approve_done(
    title: str,
    session_id: Optional[str] = None,
    role: Optional[str] = None,
    stage: Optional[str] = None,
    model: Optional[str] = None,
    *,
    workspace: Optional[str] = None,
) -> str:
    if isinstance(title, str):
        title = title.strip()
    ws, kanban_path = _resolve_target_workspace(workspace)
    if not os.path.exists(kanban_path):
        return _error(
            ERROR_KANBAN_NOT_FOUND,
            f"Kanban board not found at {kanban_path}",
            kanban_path=kanban_path,
        )

    if refusal := _check_reviewer_role_prelock(title, "approve_done", session_id, role):
        return refusal

    clean_sid = normalize_session_id(session_id)
    has_meta = any(
        v is not None
        for v in (clean_sid, role, stage, model)
    )
    need_state_for_gate = (
        clean_sid is not None
        and (role is None or role.strip().lower() != "human_cli")
        and state_exists(ws)
    )

    with kanban_lock(ws):
        try:
            content, original_bytes, original_mtime_ns = _read_board_snapshot(kanban_path)
        except Exception as e:
            return _error(
                ERROR_READ_FAILED,
                f"Error reading kanban board: {str(e)}",
            )

        state = None
        if has_meta or need_state_for_gate:
            try:
                state = read_state(ws)
            except Exception as e:
                return _error(
                    ERROR_READ_FAILED,
                    f"Error reading kanban state: {str(e)}",
                )

        lines = content.split('\n')
        found_in_column, found_index, found_line = _find_task_column(
            lines, title, preferred_column="REVIEW"
        )
        full_title = extract_full_task_text(found_line) if found_line is not None else None
        resolved_state_key = (
            _resolve_board_task_state_key(lines, state, title, full_title)
            if state is not None
            else None
        )

        if refusal := _check_reviewer_session_locked(
            title,
            "approve_done",
            session_id,
            role,
            state,
            full_title=full_title,
            state_key=resolved_state_key,
        ):
            return refusal

        if found_in_column is None:
            return _error(
                ERROR_TASK_NOT_FOUND,
                f"Task '{title}' not found in any column",
                title=title,
            )
        if found_in_column != "REVIEW":
            return _error(
                ERROR_INVALID_STATE,
                f"Task '{title}' is in {found_in_column}, not REVIEW. "
                f"approve_done moves REVIEW -> DONE only.",
                title=title,
                current_column=found_in_column,
                expected_column="REVIEW",
            )

        if not any(line.strip() == "## DONE" for line in lines):
            return _error(
                ERROR_COLUMN_NOT_IN_BOARD,
                "Column 'DONE' not found in kanban board",
                title=title,
                column="DONE",
            )

        lines.pop(found_index)
        done_line = _set_task_checkbox(found_line, checked=True)
        for i, line in enumerate(lines):
            if line.strip() == "## DONE":
                lines.insert(i + 1, done_line)
                break

        sidecar_fn = None
        if has_meta:
            state_key = (
                resolved_state_key
                if resolved_state_key is not None
                else _resolve_board_task_state_key(lines, state, title, full_title)
            )
            write_key, migrate_from = _resolve_mutation_write_keys(
                state, state_key, full_title
            )
            sidecar_fn = partial(
                record_task_approval,
                ws,
                write_key,
                session_id=session_id,
                role=role,
                stage=stage,
                model=model,
                state=state,
                source_title=migrate_from,
            )

        if err_resp := _write_board_and_sidecar(
            kanban_path,
            '\n'.join(lines),
            original_bytes,
            original_mtime_ns,
            sidecar_fn=sidecar_fn,
        ):
            return err_resp

    return _ok(task={"title": title, "from_column": "REVIEW",
                     "to_column": "DONE"})


def _reject_review(
    title: str,
    reason: str,
    session_id: Optional[str] = None,
    role: Optional[str] = None,
    stage: Optional[str] = None,
    model: Optional[str] = None,
    *,
    workspace: Optional[str] = None,
) -> str:
    if isinstance(title, str):
        title = title.strip()
    ws, kanban_path = _resolve_target_workspace(workspace)
    if not os.path.exists(kanban_path):
        return _error(
            ERROR_KANBAN_NOT_FOUND,
            f"Kanban board not found at {kanban_path}",
            kanban_path=kanban_path,
        )

    if refusal := _check_reviewer_role_prelock(title, "reject_review", session_id, role):
        return refusal

    if reason is None or not str(reason).strip():
        return _error(
            ERROR_MISSING_REASON,
            "reject_review requires a non-empty reason. A rejection "
            "without context would create a Rework task with no "
            "actionable description.",
            title=title,
        )
    reason = _normalize_single_line_text(str(reason))
    if not reason.strip():
        return _error(
            ERROR_MISSING_REASON,
            "reject_review requires a non-empty reason. A rejection "
            "without context would create a Rework task with no "
            "actionable description.",
            title=title,
        )

    clean_sid = normalize_session_id(session_id)
    has_meta = any(
        v is not None
        for v in (clean_sid, role, stage, model)
    )
    need_state_for_gate = (
        clean_sid is not None
        and (role is None or role.strip().lower() != "human_cli")
        and state_exists(ws)
    )

    with kanban_lock(ws):
        try:
            content, original_bytes, original_mtime_ns = _read_board_snapshot(kanban_path)
        except Exception as e:
            return _error(
                ERROR_READ_FAILED,
                f"Error reading kanban board: {str(e)}",
            )

        state = None
        if has_meta or need_state_for_gate:
            try:
                state = read_state(ws)
            except Exception as e:
                return _error(
                    ERROR_READ_FAILED,
                    f"Error reading kanban state: {str(e)}",
                )

        lines = content.split('\n')
        found_in_column, found_index, found_line = _find_task_column(
            lines, title, preferred_column="REVIEW"
        )
        full_title = extract_full_task_text(found_line) if found_line is not None else None
        orig_description = (
            full_title.split(" - ", 1)[1]
            if full_title is not None and " - " in full_title
            else None
        )
        resolved_state_key = (
            _resolve_board_task_state_key(lines, state, title, full_title)
            if state is not None
            else None
        )

        if refusal := _check_reviewer_session_locked(
            title,
            "reject_review",
            session_id,
            role,
            state,
            full_title=full_title,
            state_key=resolved_state_key,
        ):
            return refusal

        if found_in_column is None:
            return _error(
                ERROR_TASK_NOT_FOUND,
                f"Task '{title}' not found in any column",
                title=title,
            )
        if found_in_column != "REVIEW":
            return _error(
                ERROR_INVALID_STATE,
                f"Task '{title}' is in {found_in_column}, not REVIEW. "
                f"reject_review moves REVIEW -> DONE (with REJECTED "
                f"annotation) only.",
                title=title,
                current_column=found_in_column,
                expected_column="REVIEW",
            )

        todo_titles = _column_bare_titles(lines, "TODO")
        rework_title = f"Rework: {title}"
        rework_suffix = 2
        while rework_title in todo_titles:
            rework_title = f"Rework: {title} (#{rework_suffix})"
            rework_suffix += 1

        ok, err = validate_task_title(rework_title)
        if not ok:
            return _error(
                ERROR_INVALID_TITLE,
                f"Rework task title would be invalid: {err}. The original "
                f"title is too long (or contains a forbidden pattern) for "
                f"the 'Rework: ' prefix to be appended. Original title "
                f"length: {len(title)}; rework title length: "
                f"{len(rework_title)}; cap: {TITLE_MAX_LEN}.",
                title=title,
                rework_title=rework_title,
                original_title_length=len(title),
                rework_title_length=len(rework_title),
                max_length=TITLE_MAX_LEN,
                underlying_error=err,
            )

        missing_columns = [
            col for col in ("DONE", "TODO")
            if not any(line.strip() == f"## {col}" for line in lines)
        ]
        if missing_columns:
            return _error(
                ERROR_COLUMN_NOT_IN_BOARD,
                f"Required column(s) {', '.join(missing_columns)} not found in kanban board",
                title=title,
                column=missing_columns[0],
                missing_columns=missing_columns,
            )

        known_state_tasks: dict = {}
        if isinstance(state, dict) and isinstance(state.get("tasks"), dict):
            known_state_tasks = state["tasks"]
        elif state_exists(ws):
            try:
                peek_state = read_state(ws)
                if isinstance(peek_state.get("tasks"), dict):
                    known_state_tasks = peek_state["tasks"]
            except (OSError, ValueError):
                known_state_tasks = {}

        done_titles = _column_bare_titles(lines, "DONE")
        remaining_lines = lines[:found_index] + lines[found_index + 1:]
        _, _, other_board_full_titles = collect_board_task_entries(remaining_lines)

        done_title = title
        done_line, rework_line = _format_rework_entries(
            title,
            reason,
            description=orig_description,
            done_title=done_title,
            rework_title=rework_title,
        )
        rewritten_key = extract_full_task_text(done_line) or done_title
        done_suffix = 2
        while (
            done_title in done_titles
            or rewritten_key in known_state_tasks
            or rewritten_key in other_board_full_titles
        ):
            done_title = f"{title} (rejected #{done_suffix})"
            done_suffix += 1
            done_line, rework_line = _format_rework_entries(
                title,
                reason,
                description=orig_description,
                done_title=done_title,
                rework_title=rework_title,
            )
            rewritten_key = extract_full_task_text(done_line) or done_title

        ok_done, err_done = validate_task_title(done_title)
        if not ok_done:
            return _error(
                ERROR_INVALID_TITLE,
                f"Rejected DONE task title would be invalid: {err_done}.",
                title=title,
                done_title=done_title,
                max_length=TITLE_MAX_LEN,
                underlying_error=err_done,
            )

        lines.pop(found_index)

        for i, line in enumerate(lines):
            if line.strip() == "## DONE":
                lines.insert(i + 1, done_line)
                break
        for i, line in enumerate(lines):
            if line.strip() == "## TODO":
                lines.insert(i + 1, rework_line)
                break

        sidecar_fn = None
        if has_meta:
            source_key = (
                resolved_state_key
                if resolved_state_key is not None
                else _resolve_board_task_state_key(lines, state, title, full_title)
            )
            sidecar_fn = partial(
                record_task_rejection,
                ws,
                rewritten_key,
                reason,
                session_id=session_id,
                role=role,
                stage=stage,
                model=model,
                state=state,
                source_title=source_key,
            )

        if err_resp := _write_board_and_sidecar(
            kanban_path,
            '\n'.join(lines),
            original_bytes,
            original_mtime_ns,
            sidecar_fn=sidecar_fn,
        ):
            return err_resp

    annotation = f"REJECTED: {reason}; rework: {rework_title}"
    return _ok(
        original={
            "title": title,
            "from_column": "REVIEW",
            "to_column": "DONE",
            "annotation": annotation,
        },
        rework={
            "title": rework_title,
            "column": "TODO",
            "reason": reason,
        },
    )


add_task = _add_task
move_task = _move_task
delete_task = _delete_task
list_tasks = _list_tasks
propose_done = _propose_done
approve_done = _approve_done
reject_review = _reject_review


def register_tools(server: FastMCP):
    """Register all tools with the MCP server."""
    
    @server.tool()
    def add_task(
        title: Annotated[
            str, Field(description=(
                "Concise, action-oriented title on one line (up to 500 characters). "
                "Cannot start with '## ' or '* ['."
            ))
        ],
        column: Annotated[
            str, Field(description="Existing board column other than DONE.")
        ] = "TODO",
        description: Annotated[
            str, Field(description="Optional context shown after the title.")
        ] = "",
        session_id: Annotated[
            Optional[str],
            Field(description="Optional caller session identifier recorded in .kanban.json."),
        ] = None,
        role: Annotated[
            Optional[str],
            Field(description="Optional caller role recorded in .kanban.json."),
        ] = None,
        stage: Annotated[
            Optional[str],
            Field(description="Optional workflow stage identifier recorded in .kanban.json."),
        ] = None,
        model: Annotated[
            Optional[str],
            Field(description="Optional model identifier recorded in .kanban.json."),
        ] = None,
    ) -> str:
        """Use this when recording new work, such as a feature or a follow-up.

        New tasks go to TODO by default. Use BACKLOG only when the user
        explicitly pauses or defers the work.

        The workspace must contain _kanban.md. If the board is missing, this
        returns kanban_not_found. Ask the user before calling setup_project.

        Creating a task in DONE returns gate_violation. When work in DOING
        is complete, call propose_done(title) to send it to REVIEW. A human
        approves it with approve_done(title).

        Returns a confirmation on success or a JSON error with an error_code.
        """
        return _add_task(
            title,
            column=column,
            description=description,
            session_id=session_id,
            role=role,
            stage=stage,
            model=model,
        )

    @server.tool()
    def move_task(
        title: Annotated[str, Field(description="Exact title of the task to move.")],
        from_column: Annotated[
            str, Field(description="Board column that currently holds the task.")
        ],
        to_column: Annotated[
            str, Field(description="Destination board column. Use approve_done for DONE.")
        ],
        session_id: Annotated[
            Optional[str],
            Field(description="Optional caller session identifier recorded in .kanban.json."),
        ] = None,
        role: Annotated[
            Optional[str],
            Field(description="Optional caller role recorded in .kanban.json."),
        ] = None,
        stage: Annotated[
            Optional[str],
            Field(description="Optional workflow stage identifier recorded in .kanban.json."),
        ] = None,
        model: Annotated[
            Optional[str],
            Field(description="Optional model identifier recorded in .kanban.json."),
        ] = None,
    ) -> str:
        """Use this when changing a task's status, such as moving TODO to DOING.

        Never use move_task to reach DONE. A move to DONE from any column
        except REVIEW returns gate_violation. When work is ready, call
        propose_done(title) to move it from DOING to REVIEW. A human uses
        approve_done(title) to move it from REVIEW to DONE, or
        reject_review(title, reason) to request rework.

        The workspace must contain _kanban.md. If the board is missing, this
        returns kanban_not_found. Ask the user before calling setup_project.

        Moving a task out of DONE clears its checkbox. Returns a confirmation
        on success or a JSON error with an error_code.
        """
        return _move_task(
            title,
            from_column,
            to_column,
            session_id=session_id,
            role=role,
            stage=stage,
            model=model,
        )

    @server.tool()
    def delete_task(title: str, column: str) -> str:
        """
        Delete a task from the kanban board.

        Args:
            title: Exact title of the task to delete
            column: Column containing the task; any column present in the board

        Returns:
            Success message or error description

        Example:
            delete_task("Old deprecated feature", "BACKLOG")

        Warning:
            This permanently removes the task from the local markdown file.
            Consider moving to DONE instead of deleting for record keeping.
        """
        return _delete_task(title, column)

    @server.tool()
    def list_tasks(column: Optional[str] = None, verbose: bool = False) -> str:
        """
        List tasks from the kanban board.

        Args:
            column: Optional column filter (BACKLOG, TODO, DOING, REVIEW, DONE).
                   If not provided, returns tasks from all columns.
            verbose: If True, return [{title, description, ...}] per task instead
                   of titles-only. Includes session and provenance metadata from
                   .kanban.json when present for a task. Default False keeps
                   the existing titles-only shape for back-compat.

        Returns:
            JSON string with task information
        """
        return _list_tasks(column=column, verbose=verbose)
    
    @server.tool()
    def sync_to_github(dry_run: bool = False) -> str:
        """
        Sync the kanban board to GitHub Projects V2.
        
        Args:
            dry_run: If True, returns the local sync plan without configuration,
                network access, or state writes (default: False)
        
        Returns:
            Sync results or error message
        
        Example:
            sync_to_github(dry_run=True)  # Preview changes
            sync_to_github()  # Actually sync
        
        Real-sync requirements:
            - GITHUB_TOKEN environment variable must be set
            - GITHUB_REPO environment variable must be set
            - GITHUB_PROJECT_NUMBER environment variable (optional, will auto-detect)
        
        Note:
            This creates/updates/archives draft issues in the GitHub Project.
            Local _kanban.md is the source of truth.
        """
        workspace = get_workspace()
        kanban_path = get_kanban_path()

        if not os.path.exists(kanban_path):
            return _error(
                ERROR_KANBAN_NOT_FOUND,
                f"Kanban board not found at {kanban_path}",
                kanban_path=kanban_path,
            )

        if dry_run:
            from kanban_io import read_board_key
            from sync_kanban import (
                ConfigurationError,
                LocalBoard,
                StateManager,
                _flatten_local_tasks,
                build_sync_plan,
            )

            board = LocalBoard(kanban_path)
            state = StateManager(kanban_path)
            try:
                state.load_for_preview()
            except ConfigurationError as exc:
                return _error(ERROR_CONFIGURATION, str(exc))
            try:
                state.verify_board_key(read_board_key(kanban_path))
            except ConfigurationError as exc:
                return _error(ERROR_BOARD_KEY_MISMATCH, str(exc))
            try:
                plan = build_sync_plan(
                    _flatten_local_tasks(board.parse()), state.state["tasks"]
                )
            except ConfigurationError as exc:
                return _error(ERROR_READ_FAILED, str(exc))
            return _ok(mode="preview", plan=plan)

        if error := _missing_github_credentials(os.environ):
            return error
        
        TIMEOUT_SEC = int(os.getenv("KANBANGER_SYNC_TIMEOUT_SEC", "60"))

        # Audit R4: use sys.executable instead of bare "python" so the
        # subprocess always runs under the same interpreter as the MCP server.
        cmd = [sys.executable, "-m", "sync_kanban", kanban_path]
        def _drain(stream, sink):
            try:
                for chunk in iter(stream.readline, ''):
                    sink.append(chunk)
            finally:
                try:
                    stream.close()
                except Exception:
                    pass

        stdout_chunks: list[str] = []
        stderr_chunks: list[str] = []
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL,   # R11: do NOT inherit MCP server's stdin pipe
            cwd=workspace,
            text=True,
            encoding='utf-8',
            errors='replace',           # R11: tolerate any byte the child writes
        )
        t_out = threading.Thread(target=_drain, args=(proc.stdout, stdout_chunks), daemon=True)
        t_err = threading.Thread(target=_drain, args=(proc.stderr, stderr_chunks), daemon=True)
        t_out.start()
        t_err.start()
        try:
            rc = proc.wait(timeout=TIMEOUT_SEC)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
            t_out.join(timeout=2)
            t_err.join(timeout=2)
            return _error(
                ERROR_SYNC_TIMEOUT,
                f"sync_to_github timed out after {TIMEOUT_SEC}s "
                f"(set KANBANGER_SYNC_TIMEOUT_SEC to override; check "
                f"GITHUB_REPO env var and network reachability). "
                f"Run the `doctor` tool to diagnose sync configuration.",
                timeout_sec=TIMEOUT_SEC,
            )
        t_out.join(timeout=5)
        t_err.join(timeout=5)
        stdout = ''.join(stdout_chunks)
        stderr = ''.join(stderr_chunks)

        if rc == 0:
            mode = "preview" if dry_run else "complete"
            return f"Sync {mode}:\n\n{stdout}"

        # E2: subprocess failed. Translate the E1-prefixed stderr
        # ("Error: <msg>") back to a structured code so callers don't
        # parse free-text. Falls back to ERROR_SYNC_SUBPROCESS_FAILED
        # for unrecognised messages; full stderr always in context.
        # Issue #23: every classified sync failure points at the doctor
        # tool so failure -> diagnosis is self-serve for agents.
        return _error(
            _classify_sync_stderr(stderr),
            f"sync_to_github subprocess exited with code {rc}. "
            f"Run the `doctor` tool to diagnose sync configuration.",
            return_code=rc,
            stderr=stderr,
            stdout=stdout,
        )
    
    @server.tool()
    def convert_task_to_issue(title: str) -> str:
        """Permanently convert one tracked Project draft to an Issue in GITHUB_REPO.

        Use only on explicit request. Pass the exact tracked title shown by
        get_sync_status(). Returns item_id, issue_number and issue_url.
        """
        if error := _missing_github_credentials(os.environ):
            return error
        try:
            worker = subprocess.run(
                [sys.executable, "-m", "kanbanger._conversion", get_workspace()],
                cwd=Path(__file__).resolve().parents[1],
                input=json.dumps(title), capture_output=True, text=True,
                encoding="utf-8", errors="replace",
                timeout=int(os.getenv("KANBANGER_SYNC_TIMEOUT_SEC", "60")),
            )
        except subprocess.TimeoutExpired:
            return _error(
                ERROR_SYNC_TIMEOUT, "Conversion timed out. Check the Project item before retrying."
            )
        except (OSError, ValueError) as exc:
            return _error(ERROR_CONFIGURATION, str(exc))
        if worker.returncode:
            return _error(
                ERROR_SYNC_SUBPROCESS_FAILED,
                "Conversion worker failed. Check the Project item before retrying.",
            )
        return worker.stdout.strip()

    @server.tool()
    def get_sync_status() -> str:
        """
        Get the current GitHub sync status.
        
        Returns:
            JSON string with sync status information
        
        Output format:
            {
                "synced_tasks": 15,
                "state_file": "/path/to/.kanban.json",
                "last_sync": "2026-01-21T02:30:00Z"  (if available)
            }
        
        Note:
            This reads the .kanban.json state file which tracks
            the mapping between local tasks and GitHub Project items.
        """
        workspace = get_workspace()
        state_path = os.path.join(workspace, ".kanban.json")
        
        if not os.path.exists(state_path):
            return json.dumps({
                "synced_tasks": 0,
                "state_file": "not found",
                "message": "No sync state found. Run sync_to_github() first."
            }, indent=2)
        
        try:
            with open(state_path, 'r', encoding='utf-8') as f:
                state = json.load(f)
            
            # D6: read state["tasks"] to match StateManager writer convention
            # (sync_kanban.py:91,116,123). The legacy "items" key was never set,
            # so this previously reported zero synced tasks regardless of state.
            synced_items = {
                title: item
                for title, item in state.get("tasks", {}).items()
                if isinstance(item, dict) and item.get("item_id")
            }
            return json.dumps({
                "synced_tasks": len(synced_items),
                "state_file": state_path,
                "github_items": list(synced_items.keys()),
                "github_item_ids": [
                    item.get("item_id")
                    for item in synced_items.values()
                ],
            }, indent=2)
        except Exception as e:
            return json.dumps({
                "error": f"Error reading sync state: {str(e)}"
            }, indent=2)

    @server.tool()
    def propose_done(
        title: Annotated[
            str, Field(description="Exact title of the task currently in DOING.")
        ],
        session_id: Annotated[
            Optional[str],
            Field(description="Optional caller session identifier recorded in proposed_by."),
        ] = None,
        role: Annotated[
            Optional[str],
            Field(description="Optional caller role recorded in proposed_by."),
        ] = None,
        stage: Annotated[
            Optional[str],
            Field(description="Optional workflow stage identifier recorded in .kanban.json."),
        ] = None,
        model: Annotated[
            Optional[str],
            Field(description="Optional model identifier recorded in proposed_by."),
        ] = None,
    ) -> str:
        """
        Propose a task as done, moving it from DOING to REVIEW.

        Workers call this when finishing a task. A human or PM reviewer then
        approves with approve_done(title) or requests rework with
        reject_review(title, reason).
        """
        return _propose_done(
            title,
            session_id=session_id,
            role=role,
            stage=stage,
            model=model,
        )

    @server.tool()
    def approve_done(
        title: Annotated[
            str, Field(description="Exact title of the task currently in REVIEW.")
        ],
        session_id: Annotated[
            Optional[str],
            Field(description="Optional reviewer session identifier recorded in approved_by."),
        ] = None,
        role: Annotated[
            Optional[str],
            Field(description="Optional reviewer role (human, human_cli, human_principal, pm)."),
        ] = None,
        stage: Annotated[
            Optional[str],
            Field(description="Optional workflow stage identifier recorded in .kanban.json."),
        ] = None,
        model: Annotated[
            Optional[str],
            Field(description="Optional model identifier recorded in approved_by."),
        ] = None,
    ) -> str:
        """
        Approve a task in REVIEW, moving it to DONE.

        Reserved for human or PM reviewers. Worker roles and sessions matching
        the task's assigned_session or proposed_by.session_id are refused with
        unauthorized_worker_approval.
        """
        return _approve_done(
            title,
            session_id=session_id,
            role=role,
            stage=stage,
            model=model,
        )

    @server.tool()
    def reject_review(
        title: Annotated[
            str, Field(description="Exact title of the task currently in REVIEW.")
        ],
        reason: Annotated[
            str, Field(description="Required non-empty reason for rejecting the task.")
        ],
        session_id: Annotated[
            Optional[str],
            Field(description="Optional reviewer session identifier recorded in rejected_by."),
        ] = None,
        role: Annotated[
            Optional[str],
            Field(description="Optional reviewer role (human, human_cli, human_principal, pm)."),
        ] = None,
        stage: Annotated[
            Optional[str],
            Field(description="Optional workflow stage identifier recorded in .kanban.json."),
        ] = None,
        model: Annotated[
            Optional[str],
            Field(description="Optional model identifier recorded in rejected_by."),
        ] = None,
    ) -> str:
        """
        Reject work in REVIEW, recording the rejection in DONE and creating a
        Rework: <title> task at the top of TODO.

        Reserved for human or PM reviewers. Worker roles and sessions matching
        the task's assigned_session or proposed_by.session_id are refused with
        unauthorized_worker_approval.
        """
        return _reject_review(
            title,
            reason,
            session_id=session_id,
            role=role,
            stage=stage,
            model=model,
        )

    @server.tool()
    def setup_project(install_mode: Optional[str] = None) -> str:
        """
        Provision THIS workspace for kanbanger (idempotent first-contact setup).

        Run this when kanbanger is installed but the current project has no
        board yet, or you want to (re-)establish the agent touchpoint and MCP
        wiring. Safe to run repeatedly: existing files are never clobbered.

        Provisions, in the workspace (KANBANGER_WORKSPACE, else the nearest
        ancestor of the server's cwd containing `_kanban.md`, else the cwd —
        ADR 0002 binding precedence):
          - `_kanban.md`: the board, canonical 5-column schema
            (BACKLOG -> TODO -> DOING -> REVIEW -> DONE), with a stable
            board key minted in as an invisible HTML comment
            (`<!-- kanbanger:board-id: ... -->`). If a board already exists
            its CONTENT is left exactly as-is, with one sanctioned additive
            exception: a board lacking a key gets the single marker comment
            inserted under its title (all other bytes preserved, reported
            as updated/"minted board key"). A board that already carries a
            key is untouched and reported as already present.
          - `CLAUDE.md`: the agent onboarding stanza (drive the board via the
            MCP tools; never hand-edit `_kanban.md`; REVIEW gates DONE). Added
            if absent, refreshed in place if the marker block is already there.
            `AGENTS.md` gets the same stanza only if it already exists.
          - `.mcp.json` (standalone mode only): wires the project to the global
            `kanbanger-mcp` command, with EMPTY GitHub-sync placeholders. Written
            only if absent; an existing `.mcp.json` is left untouched. Plugin
            mode skips MCP wiring entirely and uses plugin recovery guidance.
          - `.gitignore`: ensures local runtime files stay out of version control.

        GitHub sync: the GITHUB_TOKEN / GITHUB_REPO / GITHUB_PROJECT_NUMBER
        slots in standalone `.mcp.json` are empty `${VAR:-}` placeholders. NO
        secret is ever written. For MCP sync, set TOKEN/REPO in the server's
        process environment through the host's launch configuration and restart
        the server. A workspace `.env` alone does not satisfy MCP preflight;
        the sync CLI subprocess still loads `.env` and may override env values.

        Args:
            install_mode: Optional 'standalone' or 'plugin' override. If omitted,
                use KANBANGER_INSTALL_MODE, then 'standalone' when unset. Plugin
                launchers should set KANBANGER_INSTALL_MODE=plugin. Invalid or
                empty modes return a configuration error before any file writes.

        Returns:
            A human-readable summary of what was created vs already present.

        Note: the minted board key is the board's stable identity (ADR 0002
        collision-proof binding) — it survives moving or renaming the
        project folder, and lets sync detect a copied board's state file.
        Discovery of WHICH board to use is derived at runtime
        (kanbanger.binding.resolve_binding): env pin > walk-up > cwd.
        """
        workspace = get_workspace()
        mode = (
            install_mode if install_mode is not None
            else os.environ.get("KANBANGER_INSTALL_MODE", "standalone")
        )
        try:
            validate_install_mode(mode)
        except ValueError as e:
            return _error(ERROR_CONFIGURATION, str(e), workspace=workspace)
        try:
            result = provision_project(workspace, install_mode=mode)
        except FileNotFoundError as e:
            return _error(
                ERROR_CONFIGURATION,
                f"Cannot provision: {e}. Set KANBANGER_WORKSPACE to an existing "
                "project directory (or launch the server from one).",
                workspace=workspace,
            )
        except Exception as e:
            return _error(
                ERROR_WRITE_FAILED,
                f"Provisioning failed: {e}",
                workspace=workspace,
            )
        return result.summary()

    @server.tool()
    def doctor(network: bool = False) -> str:
        """
        Run kanban-doctor health checks for THIS workspace and report a verdict.

        The same implementation as the `kanban-doctor` CLI (one core, no
        drift): verifies the ADR 0002 binding triple (workspace -> board ->
        key), board file health, .kanban.json sync-state schema,
        install/version integrity, and GitHub sync configuration with
        source attribution (shell env / workspace .env / .mcp.json).

        When to use:
            - First contact with a project: confirm the board the server is
              actually bound to before acting on it.
            - Right after setup_project: verify provisioning landed.
            - Whenever sync_to_github or get_sync_status errors: turn the
              failure into a named, remediated diagnosis.

        Args:
            network: If True, also run the GitHub network checks (token
                authentication, repo visibility, Projects V2 access, Status
                field options). Default False mirrors the CLI's --no-network:
                no network I/O is attempted, so the call is fast and safe
                anywhere, including offline.

        Returns:
            Human-readable report. The first line is the overall verdict:
              - "verdict: healthy" -- everything checks out
              - "verdict: healthy (local-only)" -- GitHub sync is not
                configured and the board is fully operational locally; a
                supported state, NOT a fault
              - "verdict: problems found" -- at least one FAIL; each [FAIL]
                line carries its remediation
            Then the binding triple, GitHub config sources, and per-section
            PASS/WARN/FAIL/SKIP results. A "board = none" binding plus a
            [WARN] on `_kanban.md in workspace` means the directory is
            unprovisioned -- offer setup_project.
        """
        workspace = get_workspace()
        try:
            # stdout is the MCP stdio transport. The doctor core is silent
            # when echo=False, but redirect defensively so a stray print in
            # a future check can never corrupt protocol framing.
            with redirect_stdout(io.StringIO()):
                report = run_doctor(workspace, no_network=not network)
            return render_report(report)
        except Exception as e:
            return _error(
                ERROR_CONFIGURATION,
                f"doctor run failed: {e}",
                workspace=workspace,
            )

