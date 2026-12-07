"""
kanbanger.cli: human-facing console entry points.

Subcommands:
    kanbanger init [PROJECT_DIR]
    kanbanger approve <title> [--project-dir DIR]
    kanbanger reject <title> --reason <reason> [--project-dir DIR]
    kanbanger list [--column COL] [--verbose] [--project-dir DIR]
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Optional, Tuple

from .binding import find_board_dir, resolve_workspace
from .provision import provision_project
from .tools import approve_done, list_tasks, reject_review


def _resolve_cli_workspace(project_dir_arg: Optional[str]) -> Tuple[Optional[str], int]:
    """Resolve the workspace directory for CLI review/list subcommands.

    When `--project-dir` is omitted, follows ADR 0002 workspace resolution
    (`KANBANGER_WORKSPACE` env pin, then walk-up `_kanban.md` discovery from
    cwd, then cwd). When `--project-dir` is explicitly provided, resolves that
    directory directly without letting an ambient `KANBANGER_WORKSPACE` pin
    redirect the command to a different board.
    """
    if project_dir_arg is None:
        return str(resolve_workspace()), 0

    project_path = Path(project_dir_arg).resolve()
    if not project_path.is_dir():
        print(f"ERROR: project directory not found: {project_path}", file=sys.stderr)
        return None, 1

    target = find_board_dir(project_path) or project_path
    return str(target), 0


def _emit_tool_result(raw: str) -> int:
    """Print tool JSON output to stdout on success (exit 0) or stderr on error (exit 1)."""
    try:
        payload = json.loads(raw)
    except (ValueError, TypeError):
        print(raw)
        return 0

    if isinstance(payload, dict) and payload.get("success") is False:
        print(raw, file=sys.stderr)
        return 1

    print(raw)
    return 0


def init(argv=None) -> int:
    """Provision a project (default: cwd) for kanbanger. Idempotent.

    Uses standalone mode regardless of ambient plugin environment markers.
    Returns a process exit code (0 success, 1 on a bad project dir).
    """
    parser = argparse.ArgumentParser(
        prog="kanbanger init",
        description="Provision a project for kanbanger (idempotent). Scaffolds "
                    "_kanban.md, the CLAUDE.md agent touchpoint, .mcp.json with "
                    "empty GitHub-sync placeholders, and .gitignore hygiene. "
                    "Uses standalone setup even in a plugin-marked environment.",
    )
    parser.add_argument(
        "project_dir",
        nargs="?",
        default=".",
        help="Project directory to provision (default: current working directory)",
    )
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return 0 if exc.code in (0, None) else 1

    project_dir = Path(args.project_dir).resolve()
    if not project_dir.is_dir():
        print(f"ERROR: project directory not found: {project_dir}", file=sys.stderr)
        return 1

    try:
        result = provision_project(project_dir)
    except FileNotFoundError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1
    print(result.summary())
    return 0


def approve(argv=None) -> int:
    """Approve a task in REVIEW and move it to DONE with `human_cli` provenance."""
    parser = argparse.ArgumentParser(
        prog="kanbanger approve",
        description="Approve a REVIEW task and move it to DONE.",
    )
    parser.add_argument(
        "title",
        help="Exact title of the task currently in REVIEW.",
    )
    parser.add_argument(
        "--project-dir",
        default=None,
        help="Project directory containing _kanban.md (default: current workspace).",
    )
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return 0 if exc.code in (0, None) else 1

    workspace, err_code = _resolve_cli_workspace(args.project_dir)
    if workspace is None:
        return err_code

    raw = approve_done(args.title, role="human_cli", workspace=workspace)
    return _emit_tool_result(raw)


def reject(argv=None) -> int:
    """Reject a task in REVIEW with a reason and open a Rework task in TODO."""
    parser = argparse.ArgumentParser(
        prog="kanbanger reject",
        description="Reject a REVIEW task with feedback and spawn Rework: <title> in TODO.",
    )
    parser.add_argument(
        "title",
        help="Exact title of the task currently in REVIEW.",
    )
    parser.add_argument(
        "--reason",
        default=None,
        help="Required reason for rejecting the task.",
    )
    parser.add_argument(
        "--project-dir",
        default=None,
        help="Project directory containing _kanban.md (default: current workspace).",
    )
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return 0 if exc.code in (0, None) else 1

    workspace, err_code = _resolve_cli_workspace(args.project_dir)
    if workspace is None:
        return err_code

    raw = reject_review(
        args.title,
        reason=args.reason,
        role="human_cli",
        workspace=workspace,
    )
    return _emit_tool_result(raw)


def list_cmd(argv=None) -> int:
    """List board tasks from the terminal, optionally filtered by column or verbose."""
    parser = argparse.ArgumentParser(
        prog="kanbanger list",
        description="Inspect tasks on the kanban board from the terminal.",
    )
    parser.add_argument(
        "-c",
        "--column",
        default=None,
        help="Optional column filter (for example REVIEW, DOING, TODO, BACKLOG, DONE).",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Include task descriptions and provenance metadata from .kanban.json.",
    )
    parser.add_argument(
        "--project-dir",
        default=None,
        help="Project directory containing _kanban.md (default: current workspace).",
    )
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return 0 if exc.code in (0, None) else 1

    workspace, err_code = _resolve_cli_workspace(args.project_dir)
    if workspace is None:
        return err_code

    raw = list_tasks(
        column=args.column,
        verbose=args.verbose,
        workspace=workspace,
    )
    return _emit_tool_result(raw)


def main(argv=None) -> int:
    """Dispatch `kanbanger <subcommand>`."""
    parser = argparse.ArgumentParser(
        prog="kanbanger",
        description="Kanbanger command-line interface.",
    )
    subparsers = parser.add_subparsers(dest="command")
    subparsers.add_parser(
        "init",
        help="Provision the current (or given) project for kanbanger.",
        add_help=False,
    )
    subparsers.add_parser(
        "approve",
        help="Approve a REVIEW task to DONE.",
        add_help=False,
    )
    subparsers.add_parser(
        "reject",
        help="Reject a REVIEW task with --reason and create a Rework task in TODO.",
        add_help=False,
    )
    subparsers.add_parser(
        "list",
        help="List tasks on the board (optionally filtered by --column or --verbose).",
        add_help=False,
    )

    try:
        args, rest = parser.parse_known_args(argv)
    except SystemExit as exc:
        return 0 if exc.code in (0, None) else 1

    if args.command == "init":
        return init(rest)
    if args.command == "approve":
        return approve(rest)
    if args.command == "reject":
        return reject(rest)
    if args.command == "list":
        return list_cmd(rest)

    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
