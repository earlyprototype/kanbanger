"""
Kanbanger MCP I/O helpers — atomic file writes and cross-process locking.

Audit-driven foundation for tools.py mutations:
- R1: atomic_write_text / atomic_write_json (temp + fsync + os.replace).
- R2: kanban_lock (msvcrt on Windows, fcntl on POSIX) — stdlib only.
- D1: state-file read/update/remove helpers used under the same lock as
  markdown writes so the kanban + sidecar pair stay coherent across crashes.
- ADR 0002 (issue #15 step 4): board identity key primitives (mint /
  extract / insert / read). They live HERE — not in kanbanger.binding —
  for the same reason parse_task_title_with_description does (D8):
  sync_kanban (a root module) needs them too, and importing the
  `kanbanger` package from sync_kanban would drag the mcp SDK into a
  module that is otherwise runnable with just requests + dotenv.
"""

from __future__ import annotations

import copy
import errno
import json
import os
import re
import sys
import tempfile
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator, Optional, Tuple


_LOCK_FILENAME = ".kanban.lock"
_STATE_FILENAME = ".kanban.json"
_KANBAN_FILENAME = "_kanban.md"
_WINDOWS_FILE_ATTEMPTS = 5
_WINDOWS_FILE_RETRY_DELAY_SECONDS = 0.05

SCHEMA_VERSION = 1

PROVENANCE_KEYS = frozenset({
    "assigned_session",
    "role",
    "stage",
    "model",
    "updated_at",
    "proposed_by",
    "approved_by",
    "rejected_by",
})

AUTHORIZED_REVIEWER_ROLES = frozenset({
    "human",
    "human_cli",
    "human_principal",
    "pm",
})


# ---------------------------------------------------------------------------
# Board identity key (ADR 0002, issue #15 step 4)
#
# A board's identity is a stable ID MINTED INTO THE BOARD FILE at provision
# time — never the folder path (breaks on move/clone) and never a
# name-derived key (ADR 0002 non-goals). The key rides in an HTML comment
# directly under the board title, so it is invisible to humans reading the
# rendered markdown and ignored by every board parser (task lines start
# with `*`, column headers with `## ` — a `<!-- ... -->` line is neither).
#
# Marker shape (one line):   <!-- kanbanger:board-id: <key> -->
# Namespace matches the existing `<!-- kanbanger:start/end -->` touchpoint
# markers in kanbanger.provision.
# ---------------------------------------------------------------------------

# Tolerant reader: accept 8-64 chars of [A-Za-z0-9-] so hand-pasted dashed
# UUIDs (and future key formats) still read back; the canonical minted form
# is uuid4().hex (32 lowercase hex chars). The length floor stops the reader
# from latching onto arbitrary short junk in a lookalike comment.
_BOARD_KEY_RE = re.compile(
    r"^\s*<!--\s*kanbanger:board-id:\s*([0-9A-Za-z-]{8,64})\s*-->\s*$"
)


def mint_board_key() -> str:
    """Return a freshly minted board key: uuid4 as 32 lowercase hex chars.

    uuid4 gives 122 bits of randomness — collision-proof for board identity
    without any registry. The undashed hex form is a single regex-friendly
    token; a shortened form would save nothing (the marker is an invisible
    comment) while weakening the collision guarantee.
    """
    return uuid.uuid4().hex


def format_board_key_marker(board_key: str) -> str:
    """Render the single-line HTML-comment marker carrying `board_key`."""
    return f"<!-- kanbanger:board-id: {board_key} -->"


def extract_board_key(text: str) -> Optional[str]:
    """Return the board key found in `text`, or None if no marker present.

    Old boards without a key keep working everywhere — None simply means
    "unkeyed", never an error. First marker wins if several are present.
    """
    for line in text.splitlines():
        match = _BOARD_KEY_RE.match(line)
        if match:
            return match.group(1)
    return None


def read_board_key(board_path) -> Optional[str]:
    """Extract the board key from the board file at `board_path`.

    Returns None for: missing file, unreadable file, undecodable file, or a
    readable board that simply has no marker. Resolution must never crash on
    a sick board file — the board operations themselves surface read errors
    through their own structured-error paths.
    """
    try:
        text = Path(board_path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    return extract_board_key(text)


def insert_board_key(text: str, board_key: str) -> str:
    """Insert the board-key marker into board `text`; pure, byte-preserving.

    Placement: directly under the FIRST `# ` title line; at the very top if
    the board has no title line. Every existing byte of `text` is preserved
    — the only change is the one inserted marker line (terminated with the
    file's own newline style, CRLF or LF, so a CRLF board stays uniformly
    CRLF). The caller is responsible for checking the text is not already
    keyed (extract_board_key) — this function inserts unconditionally.
    """
    marker = format_board_key_marker(board_key)
    lines = text.splitlines(keepends=True)
    if not lines:
        return marker + "\n"

    newline = "\r\n" if lines[0].endswith("\r\n") else "\n"
    insert_at = 0
    for i, line in enumerate(lines):
        # lstrip a BOM (U+FEFF escape below) so a BOM-prefixed title still
        # counts as the title.
        if line.lstrip("﻿").startswith("# "):
            insert_at = i + 1
            break

    if insert_at > 0 and not lines[insert_at - 1].endswith(("\n", "\r")):
        # Title is the last line and unterminated: terminate it, then add
        # the marker WITHOUT a trailing newline — purely additive, the
        # original's no-trailing-newline shape is preserved.
        lines.insert(insert_at, newline + marker)
    else:
        lines.insert(insert_at, marker + newline)
    return "".join(lines)


def discover_columns(workspace: str) -> list:
    """Return the column names from `_kanban.md` in document order.

    column-config: single source of truth for "what columns exist on
    this board." Reads the kanban file and yields each `## section`
    header in the order they appear. The MCP tools' validation paths
    consult this so a board with REVIEW (or any custom-named column)
    can be added-to / moved-from / deleted-from without the validator
    falsely rejecting it; resources.get_kanban_stats consults the same
    helper to keep stats and validation aligned.

    The board is the only configuration — there's no separate column-
    config file. The "configurable column set" feature (required vs
    optional, transition gates, etc.) lives in the Phase 1
    coordination-primitives bundle. This helper just makes validation
    permissive in the same way the parser already is.

    Returns an empty list if the file is missing; callers handle
    that by returning their own structured error.
    """
    kanban_path = os.path.join(workspace, _KANBAN_FILENAME)
    if not os.path.exists(kanban_path):
        return []
    with open(kanban_path, "r", encoding="utf-8") as f:
        content = f.read()
    columns = []
    for line in content.split("\n"):
        stripped = line.strip()
        if stripped.startswith("## "):
            name = stripped[3:].strip()
            if name and name not in columns:
                columns.append(name)
    return columns


def ensure_review_column(workspace) -> bool:
    """Insert REVIEW into the board between DOING and DONE if absent.

    Returns True if migration was applied (4-column board upgraded
    to 5-column), False if REVIEW was already present (no-op) or
    the board doesn't exist.

    Acquires the kanban lock for the full read-modify-write so the
    migration is atomic against any other writer. Accepts either
    `str` or `pathlib.Path` for `workspace` so callers (server.py
    uses `str`; tests pass `Path` via the `kanban_workspace`
    fixture) don't need to coerce at the call site.
    """
    workspace = Path(workspace)
    kanban_path = workspace / _KANBAN_FILENAME
    if not kanban_path.exists():
        # No board to migrate; let downstream tools surface
        # kanban_not_found on their own terms.
        return False

    with kanban_lock(str(workspace)):
        text = kanban_path.read_text(encoding="utf-8")
        columns = discover_columns(str(workspace))
        if "REVIEW" in columns:
            return False

        # Insert `## REVIEW\n\n` before `## DONE` so column order
        # becomes BACKLOG -> TODO -> DOING -> REVIEW -> DONE. If
        # DONE is missing too (atypical), append REVIEW at the end
        # and let downstream operations handle the resulting board.
        done_marker = "## DONE"
        if done_marker in text:
            new_text = text.replace(done_marker,
                                    "## REVIEW\n\n" + done_marker, 1)
        else:
            new_text = text.rstrip() + "\n\n## REVIEW\n"

        atomic_write_text(str(kanban_path), new_text)
        return True


def parse_task_title_with_description(
    line: str,
) -> Optional[Tuple[str, Optional[str]]]:
    """Extract `(title, description_or_None)` from a markdown task line.

    D8: shared parser hoisted out of `kanbanger.tools` so both the
    MCP-tools code path AND the `sync_kanban.LocalBoard.parse` code path
    can use the same canonical helper. Without sharing, the two parsers
    drifted: tools.py stripped ` - description` from titles for dedup,
    sync_kanban kept the full post-checkbox text — so `* [ ] X` and
    `* [ ] X - extra` collapsed to one task on the MCP side but pushed
    as two separate items on the sync side.

    Description is whatever follows the FIRST ` - ` on the line; None
    if no separator. Returns None for non-task lines.
    """
    stripped = line.strip()
    if not stripped.startswith("*"):
        return None
    title = stripped[1:].strip()  # remove leading *
    if title.startswith("[ ]") or title.startswith("[x]") or title.startswith("[X]"):
        title = title[3:].strip()  # remove checkbox
    if " - " in title:
        title_part, desc_part = title.split(" - ", 1)
        return title_part.strip(), desc_part.strip()
    return title, None


def extract_full_task_text(line: str) -> Optional[str]:
    """Return the full post-checkbox text of a markdown task line.

    Matches the `title` key that `sync_kanban.LocalBoard.parse` stores in
    `.kanban.json` (preserving any ` - description` suffix).
    """
    stripped = line.strip()
    if not stripped.startswith("*"):
        return None
    body = stripped[1:].strip()
    if body.startswith("[ ]") or body.startswith("[x]") or body.startswith("[X]"):
        body = body[3:].strip()
    return body or None


_REJECTED_COLLISION_SUFFIX_RE = re.compile(
    r"^(?P<base>.+) \(rejected #(?P<num>\d+)\)$"
)
_REWORK_COLLISION_SUFFIX_RE = re.compile(
    r"^(?P<base>.+) \(#(?P<num>\d+)\)$"
)
_PLAIN_REJECTED_KEY_RE = re.compile(
    r"^(?P<head>.+?) - REJECTED: .*; rework: Rework: (?P<rework_target>.+)$"
)
_SECTION_HEADER_RE = re.compile(r"^##\s+(?:\d+\.\s+)?(.+)", re.IGNORECASE)


def normalize_section_bucket(section_name: str) -> str:
    """Map markdown column headers to canonical buckets matching `LocalBoard.parse`."""
    cleaned = section_name.strip()
    normalized = cleaned.upper()
    if "BACKLOG" in normalized:
        return "Backlog"
    if "TO DO" in normalized or "TODO" in normalized:
        return "Todo"
    if "DOING" in normalized or "IN PROGRESS" in normalized:
        return "InProgress"
    if "REVIEW" in normalized:
        return "Review"
    if "DONE" in normalized or "COMPLETE" in normalized:
        return "Done"
    return cleaned


def _match_rejected_base_title(head: str, rework_target: str) -> Optional[str]:
    """Return the original bare title when `head` and `rework_target` agree."""
    if head == rework_target:
        return head
    rework_match = _REWORK_COLLISION_SUFFIX_RE.match(rework_target)
    rework_base = rework_match.group("base") if rework_match else rework_target
    if head == rework_base:
        return head
    head_match = _REJECTED_COLLISION_SUFFIX_RE.match(head)
    if head_match:
        head_base = head_match.group("base")
        if head_base == rework_target or head_base == rework_base:
            return head_base
    return None


def extract_rejected_source_key(
    task_title: str,
    *,
    known_keys: Optional[object] = None,
) -> Optional[str]:
    """Derive the immediately preceding state key from a rewritten DONE rejection title.

    Removes only the final rejection annotation so re-rejected cards resolve to
    their immediately preceding annotated key, preserves literal rejection
    markers and exact leading whitespace in descriptions, and handles collision
    suffixes (`Title (rejected #2)` and `Rework: Title (#2)`).
    """
    if not isinstance(task_title, str) or "REJECTED: " not in task_title:
        return None
    stripped = task_title.strip()
    marker = " [REJECTED: "
    if stripped.endswith("]") and marker in stripped:
        candidates: list = []
        search_end = len(stripped)
        while True:
            idx = stripped.rfind(marker, 0, search_end)
            if idx == -1:
                break
            prefix = stripped[:idx]
            suffix = stripped[idx + len(marker):-1]
            rework_sep = "; rework: Rework: "
            rework_idx = suffix.rfind(rework_sep)
            if rework_idx != -1 and " - " in prefix:
                rework_target = suffix[rework_idx + len(rework_sep):].strip()
                head_raw, desc_raw = prefix.split(" - ", 1)
                base = _match_rejected_base_title(head_raw.strip(), rework_target)
                if base and desc_raw:
                    candidate = f"{base} - {desc_raw}"
                    if known_keys is not None and candidate in known_keys:
                        return candidate
                    candidates.append(candidate)
            search_end = idx
        if candidates:
            return candidates[0]
    plain_match = _PLAIN_REJECTED_KEY_RE.match(stripped)
    if plain_match:
        return _match_rejected_base_title(
            plain_match.group("head").strip(),
            plain_match.group("rework_target").strip(),
        )
    return None


def collect_board_task_entries(lines: list) -> Tuple[set, list, set]:
    """Collect task rows inside `## <column>` sections grouped like `LocalBoard.parse`.

    Ignores preamble lines before the first column header, groups repeated
    sections into the first-seen bucket for that section (matching both
    `list_tasks` and `LocalBoard.parse`), and applies per-bucket bare-title
    deduplication.

    Returns `(plain_titles, described_entries, active_full_titles)` where:
      - `plain_titles`: set of bare titles that appear without a description
      - `described_entries`: ordered list of `(bare_title, full_text)` pairs in
        grouped bucket order matching first-sync order
      - `active_full_titles`: set of all active task full-text keys on the board
    """
    plain_titles: set = set()
    active_full_titles: set = set()
    buckets: dict = {}
    seen_per_bucket: dict = {}
    current_bucket: Optional[str] = None

    for line in lines:
        stripped = line.strip()
        header_match = _SECTION_HEADER_RE.match(stripped)
        if header_match:
            name = header_match.group(1).strip()
            current_bucket = normalize_section_bucket(name) if name else None
            if current_bucket is not None:
                buckets.setdefault(current_bucket, [])
                seen_per_bucket.setdefault(current_bucket, set())
            continue
        if not current_bucket:
            continue
        parsed = parse_task_title_with_description(line)
        if parsed is None:
            continue
        bare_title, description = parsed
        if bare_title in seen_per_bucket[current_bucket]:
            continue
        seen_per_bucket[current_bucket].add(bare_title)
        full_text = extract_full_task_text(line)
        if full_text:
            active_full_titles.add(full_text)
        if description is None:
            plain_titles.add(bare_title)
        elif full_text:
            buckets[current_bucket].append((bare_title, full_text))

    described_entries = [
        entry
        for entries in buckets.values()
        for entry in entries
    ]
    return plain_titles, described_entries, active_full_titles


def plan_provenance_ownership(
    ordered_full_titles: list,
    state: Optional[dict],
) -> dict:
    """Compute the deterministic single-owner fallback map `{full_title: source_key}`.

    Shared by verbose listing / MCP tools and `sync_kanban` (both CREATE and
    pending-CREATE recovery) so each legacy unsynced bare-title record and each
    inactive rejection source record is claimed by at most one card and in the
    exact same order across pre-sync reads and sync binding.
    """
    tasks = (
        state.get("tasks")
        if isinstance(state, dict) and isinstance(state.get("tasks"), dict)
        else {}
    )
    active_full_titles: set = set()
    plain_titles: set = set()
    described_entries: list = []

    for full_text in ordered_full_titles:
        if not isinstance(full_text, str) or not full_text.strip():
            continue
        canonical = full_text.strip()
        active_full_titles.add(canonical)
        if " - " in canonical:
            bare_title = canonical.split(" - ", 1)[0].strip()
            described_entries.append((bare_title, canonical))
        else:
            plain_titles.add(canonical)

    owners: dict = {}
    claimed_keys: set = set()

    # If a rewritten rejection row is already bound/recorded in `tasks` (for
    # example from a metadata-bearing rejection or an earlier CREATE before an
    # interrupted sync), its source key is already claimed and must not be
    # copied onto another card.
    for _bare, full_text in described_entries:
        if full_text in tasks:
            existing_src = extract_rejected_source_key(full_text, known_keys=tasks)
            if existing_src and existing_src != full_text:
                claimed_keys.add(existing_src)

    for bare_title, full_text in described_entries:
        if full_text in tasks or full_text in owners:
            continue
        source_key = extract_rejected_source_key(full_text, known_keys=tasks)
        if (
            source_key
            and source_key != full_text
            and source_key not in active_full_titles
            and source_key not in claimed_keys
            and isinstance(tasks.get(source_key), dict)
        ):
            owners[full_text] = source_key
            claimed_keys.add(source_key)
            continue
        fallback_bare = (
            source_key.split(" - ", 1)[0].strip()
            if source_key
            else bare_title
        )
        if (
            fallback_bare
            and fallback_bare not in plain_titles
            and fallback_bare not in claimed_keys
            and fallback_bare in tasks
            and is_unsynced_provenance_record(tasks[fallback_bare])
        ):
            owners[full_text] = fallback_bare
            claimed_keys.add(fallback_bare)

    return owners


def legacy_bare_provenance_owners(
    lines: list,
    state: Optional[dict],
) -> Tuple[set, dict, dict]:
    """Compute single-owner fallback maps matching `sync_kanban` ownership.

    Returns `(plain_titles, bare_owners, rejected_owners)` derived from the
    shared `plan_provenance_ownership` rule over grouped board sections.
    """
    plain_titles, described_entries, active_full_titles = collect_board_task_entries(lines)
    ordered_full_titles = list(plain_titles) + [full_text for _, full_text in described_entries]
    # Keep `active_full_titles` complete even if a plain title was also listed.
    for full_text in active_full_titles:
        if full_text not in plain_titles and all(
            ft != full_text for _, ft in described_entries
        ):
            ordered_full_titles.append(full_text)
    planned = plan_provenance_ownership(ordered_full_titles, state)
    bare_owners: dict = {}
    rejected_owners: dict = {}
    for bare_title, full_text in described_entries:
        source_key = planned.get(full_text)
        if source_key is None:
            continue
        if source_key == bare_title:
            bare_owners[bare_title] = full_text
        else:
            rejected_owners[full_text] = source_key
    return plain_titles, bare_owners, rejected_owners


def resolve_task_state_key(
    state: Optional[dict],
    title: str,
    full_title: Optional[str] = None,
    *,
    plain_card_exists: bool = False,
    allow_bare_fallback: bool = True,
    rejected_source_key: Optional[str] = None,
) -> str:
    """Resolve the `state["tasks"]` key for an existing task.

    Cards are keyed in `.kanban.json` by their full post-checkbox text
    (`"Title"` for plain cards, `"Title - description"` for described cards)
    so plain and described cards with the same bare title never collide and
    local provenance aligns directly with `sync_kanban`.

    For backwards compatibility with pre-existing unsynced bare-title records,
    falls back to `title` only when `full_title` is not yet in `state["tasks"]`,
    no separate plain card with the same bare title exists on the board,
    `allow_bare_fallback` grants single-card ownership, and the bare-title
    entry is an unsynced provenance-only record.
    """
    canonical_title = title.strip()
    canonical_full = (
        full_title.strip()
        if isinstance(full_title, str) and full_title.strip()
        else None
    )
    if not canonical_full or canonical_full == canonical_title:
        return canonical_title
    tasks = state.get("tasks") if isinstance(state, dict) else None
    if isinstance(tasks, dict):
        if canonical_full in tasks:
            return canonical_full
        if (
            rejected_source_key
            and rejected_source_key in tasks
            and isinstance(tasks[rejected_source_key], dict)
        ):
            return rejected_source_key
        if (
            allow_bare_fallback
            and not plain_card_exists
            and canonical_title in tasks
            and is_unsynced_provenance_record(tasks[canonical_title])
        ):
            return canonical_title
    return canonical_full


def _retry_windows_file_operation(operation, *paths):
    """Allow ordinary Windows readers up to 200 ms to release the file."""
    for attempt in range(_WINDOWS_FILE_ATTEMPTS):
        try:
            return operation(*paths)
        except PermissionError:
            if sys.platform != "win32" or attempt == _WINDOWS_FILE_ATTEMPTS - 1:
                raise
            time.sleep(_WINDOWS_FILE_RETRY_DELAY_SECONDS)


def unlink_with_retry(path: Path) -> None:
    """Remove a file, retrying transient Windows sharing failures."""
    _retry_windows_file_operation(os.unlink, path)


def atomic_write_text(
    path: str,
    content: str,
    encoding: str = "utf-8",
    newline: Optional[str] = None,
    *,
    mtime_ns: Optional[int] = None,
) -> None:
    """Write text to path atomically.

    Pattern: write to a sibling tempfile in the same directory, fsync the
    bytes to disk, then os.replace() onto the final name. os.replace is
    atomic at the filesystem level (Windows since Python 3.3, POSIX always)
    when both paths are on the same volume — placing the tempfile alongside
    the target guarantees that. Replacement is atomic once successful.
    Ordinary Windows read handles can temporarily block replacement;
    Kanbanger retries those failures for at most 200 ms. Permanent failures
    are re-raised unchanged.

    `newline` is passed straight to open(): the default None keeps the
    historical behavior (\\n translated to the platform line separator);
    pass "" for no translation when the content's own line endings must be
    preserved byte-for-byte (e.g. the board-key mint into an existing
    board, ADR 0002).
    """
    with _atomic_writer(path, "w", mtime_ns, encoding=encoding, newline=newline) as f:
        f.write(content)


def atomic_write_bytes(path: Path, content: bytes, *, mtime_ns: int) -> None:
    """Restore the exact contents and modification time of a checkpoint."""
    with _atomic_writer(path, "wb", mtime_ns) as f:
        f.write(content)


@contextmanager
def _atomic_writer(path, mode, mtime_ns, **open_options):
    target_dir = os.path.dirname(os.path.abspath(path)) or "."
    fd, tmp_path = tempfile.mkstemp(
        prefix=os.path.basename(path) + ".tmp.",
        dir=target_dir,
    )
    try:
        with os.fdopen(fd, mode, **open_options) as f:
            yield f
            f.flush()
            os.fsync(f.fileno())
        if mtime_ns is not None:
            os.utime(tmp_path, ns=(os.stat(tmp_path).st_atime_ns, mtime_ns))
        _retry_windows_file_operation(os.replace, tmp_path, path)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def atomic_write_json(
    path: str, data: object, indent: int = 2, *, mtime_ns: Optional[int] = None
) -> None:
    """Atomic-write JSON. Same guarantees as atomic_write_text."""
    atomic_write_text(path, json.dumps(data, indent=indent), mtime_ns=mtime_ns)


def _lock_path(workspace: str) -> str:
    return os.path.join(workspace, _LOCK_FILENAME)


def state_path(workspace: str) -> str:
    return os.path.join(workspace, _STATE_FILENAME)


@contextmanager
def kanban_lock(workspace: str) -> Iterator[None]:
    """Cross-process exclusive lock on <workspace>/.kanban.lock.

    Stdlib-only: msvcrt on Windows, fcntl on POSIX. Blocking acquire so
    contending mutators serialize rather than fail. The lock file is
    created if absent and left in place after release (presence is
    harmless and avoids race-on-creation between contenders).

    Board edits and sync runs use this same lock, so each writer can read
    the preceding writer's changes before planning its own.
    Atomic writes (R1) protect against torn writes; the lock (R2)
    protects against lost updates.
    """
    os.makedirs(workspace, exist_ok=True)
    lock_path = _lock_path(workspace)
    # Open r+ if it already exists, else create. Keep the descriptor for the
    # platform lock primitive; no content is written.
    flags = os.O_RDWR | os.O_CREAT
    fd = os.open(lock_path, flags)
    try:
        if sys.platform == "win32":
            import msvcrt
            # Lock 1 byte at offset 0; LK_LOCK blocks until acquired.
            # msvcrt.locking requires a non-empty file region, so write a
            # placeholder byte if the file is empty. The region may extend
            # past EOF, including on a new lock file.
            if os.fstat(fd).st_size == 0:
                os.write(fd, b"\0")
                os.lseek(fd, 0, os.SEEK_SET)
            # LK_LOCK reports EDEADLK/EDEADLOCK after ten tries (ten seconds
            # of contention). A sync can take longer while waiting for
            # GitHub, so retry until acquired.
            while True:
                try:
                    msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
                    break
                except OSError as exc:
                    if exc.errno not in (errno.EDEADLK, errno.EDEADLOCK):
                        raise
            try:
                yield
            finally:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def utc_now_iso() -> str:
    """Return the current UTC timestamp in ISO-8601 Z format."""
    return (
        datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def normalize_session_id(session_id: Optional[str]) -> Optional[str]:
    """Strip surrounding whitespace from `session_id`; treat blank strings as None."""
    if session_id is None:
        return None
    stripped = session_id.strip()
    return stripped if stripped else None


def is_unsynced_provenance_record(task: object) -> bool:
    """Return True when a task dict holds local provenance prior to GitHub sync."""
    if not isinstance(task, dict):
        return False
    if task.get("item_id") is not None or task.get("status") is not None:
        return False
    return bool(PROVENANCE_KEYS & task.keys())


def is_provenance_only_state(state: object) -> bool:
    """Return True when `.kanban.json` holds only local metadata and has never synced."""
    if not isinstance(state, dict) or "pending_create" in state:
        return False
    if state.get("repo_node_id") is not None or state.get("project_id") is not None:
        return False
    tasks = state.get("tasks")
    if not isinstance(tasks, dict):
        return False
    if not tasks:
        return True
    return all(is_unsynced_provenance_record(task) for task in tasks.values())


def read_state(workspace: str) -> dict:
    """Read .kanban.json if present; return default schema if absent.

    Schema matches sync_kanban.StateManager:
        {"schema_version": 1, "repo_node_id": None, "project_id": None,
         "board_key": <minted key or None>, "tasks": {...}}
    """
    path = state_path(workspace)
    if not os.path.exists(path):
        return {
            "schema_version": SCHEMA_VERSION,
            "repo_node_id": None,
            "project_id": None,
            "board_key": read_board_key(os.path.join(workspace, _KANBAN_FILENAME)),
            "tasks": {},
        }
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict):
        raise ValueError("top-level JSON value in .kanban.json is not an object")
    tasks = data.get("tasks")
    if tasks is None:
        data["tasks"] = {}
    elif not isinstance(tasks, dict):
        raise ValueError("'tasks' in .kanban.json is not an object")
    return data


def write_state(
    workspace: str,
    state: dict,
    *,
    mtime_ns: Optional[int] = None,
) -> None:
    """Atomic-write state to .kanban.json under workspace."""
    atomic_write_json(state_path(workspace), state, mtime_ns=mtime_ns)


def write_provenance_state(workspace: str, state: dict) -> None:
    """Write `.kanban.json` for a local provenance update without masking sync staleness.

    `StateManager.checkpoint_status()` and `git-hooks/pre-commit` compare
    `_kanban.md`'s mtime against `.kanban.json`'s mtime to detect unsynced board
    edits. Because provenance writes happen after `_kanban.md` is updated, a
    fresh wall-clock mtime on `.kanban.json` would make an unsynced board edit
    look already synced (`"current"` instead of `"stale"`). Preserve the prior
    `.kanban.json` mtime (clamped strictly below `_kanban.md`'s mtime when both
    fall inside the same filesystem timestamp tick).
    """
    s_path = state_path(workspace)
    k_path = os.path.join(workspace, _KANBAN_FILENAME)

    prev_state_mtime_ns: Optional[int] = None
    try:
        if os.path.exists(s_path):
            prev_state_mtime_ns = os.stat(s_path).st_mtime_ns
    except OSError:
        prev_state_mtime_ns = None

    board_mtime_ns: Optional[int] = None
    try:
        if os.path.exists(k_path):
            board_mtime_ns = os.stat(k_path).st_mtime_ns
    except OSError:
        board_mtime_ns = None

    target_mtime_ns: Optional[int] = prev_state_mtime_ns
    if board_mtime_ns is not None:
        # Subtract at least 1 ms (1_000_000 ns) so even coarse 100-ns NTFS
        # rounding keeps `.kanban.json` strictly older than `_kanban.md`.
        older_than_board = max(0, board_mtime_ns - 1_000_000)
        if target_mtime_ns is None or target_mtime_ns >= board_mtime_ns:
            target_mtime_ns = older_than_board

    write_state(workspace, state, mtime_ns=target_mtime_ns)


def state_exists(workspace: str) -> bool:
    return os.path.exists(state_path(workspace))


def _ensure_task_record(state: dict, title: str) -> dict:
    """Return the mutable dict for `title` under `state["tasks"]`, preserving keys."""
    tasks = state.setdefault("tasks", {})
    existing = tasks.get(title)
    if not isinstance(existing, dict):
        existing = {}
        tasks[title] = existing
    return existing


def _migrate_unsynced_source_record(
    state: dict,
    title: str,
    source_title: Optional[str],
) -> None:
    """Move an unsynced legacy bare-title record onto `title` before updating."""
    source_key = (
        source_title.strip()
        if isinstance(source_title, str) and source_title.strip()
        else None
    )
    if not source_key or source_key == title:
        return
    tasks = state.setdefault("tasks", {})
    source_record = tasks.get(source_key)
    if is_unsynced_provenance_record(source_record) and title not in tasks:
        tasks[title] = tasks.pop(source_key)


def record_task_assignment(
    workspace: str,
    title: str,
    *,
    session_id: Optional[str] = None,
    role: Optional[str] = None,
    stage: Optional[str] = None,
    model: Optional[str] = None,
    state: Optional[dict] = None,
    source_title: Optional[str] = None,
) -> None:
    """Persist non-None assignment metadata on add_task / move_task.

    Caller must hold `kanban_lock(workspace)`. No-op when all metadata fields
    are None so legacy zero-metadata calls leave `.kanban.json` untouched.
    Existing sync keys (`item_id`, `status`) are preserved untouched.
    When `assigned_session` changes to a different session and `role` or
    `model` is omitted, stale values from the previous assignee are cleared.
    When `source_title` names a legacy unsynced bare-title record, migrate it
    onto `title` atomically so moving the card cannot transfer that bare record
    to another described card.
    """
    title = title.strip()
    session_id = normalize_session_id(session_id)
    if all(v is None for v in (session_id, role, stage, model)):
        return
    if state is None:
        state = read_state(workspace)
    _migrate_unsynced_source_record(state, title, source_title)
    entry = _ensure_task_record(state, title)
    prev_session = normalize_session_id(
        entry.get("assigned_session")
        if isinstance(entry.get("assigned_session"), str)
        else None
    )
    reassigned = session_id is not None and prev_session != session_id
    if session_id is not None:
        entry["assigned_session"] = session_id
    if role is not None:
        entry["role"] = role
    elif reassigned:
        entry.pop("role", None)
    if stage is not None:
        entry["stage"] = stage
    if model is not None:
        entry["model"] = model
    elif reassigned:
        entry.pop("model", None)
    entry["updated_at"] = utc_now_iso()
    write_provenance_state(workspace, state)


def record_task_proposal(
    workspace: str,
    title: str,
    *,
    session_id: Optional[str] = None,
    role: Optional[str] = None,
    stage: Optional[str] = None,
    model: Optional[str] = None,
    state: Optional[dict] = None,
    source_title: Optional[str] = None,
) -> None:
    """Persist `proposed_by` provenance on `propose_done`.

    Caller must hold `kanban_lock(workspace)`. No-op when all metadata fields
    are None so legacy zero-metadata calls leave `.kanban.json` untouched.
    """
    title = title.strip()
    session_id = normalize_session_id(session_id)
    if all(v is None for v in (session_id, role, stage, model)):
        return
    now = utc_now_iso()
    if state is None:
        state = read_state(workspace)
    _migrate_unsynced_source_record(state, title, source_title)
    entry = _ensure_task_record(state, title)
    if stage is not None:
        entry["stage"] = stage
    entry["proposed_by"] = {
        "session_id": session_id,
        "role": role,
        "model": model,
        "at": now,
    }
    entry["updated_at"] = now
    write_provenance_state(workspace, state)


def record_task_approval(
    workspace: str,
    title: str,
    *,
    session_id: Optional[str] = None,
    role: Optional[str] = None,
    stage: Optional[str] = None,
    model: Optional[str] = None,
    state: Optional[dict] = None,
    source_title: Optional[str] = None,
) -> None:
    """Persist `approved_by` provenance on `approve_done` or REVIEW-to-DONE move.

    Caller must hold `kanban_lock(workspace)`. No-op when all metadata fields
    (`session_id`, `role`, `stage`, `model`) are None so legacy zero-metadata
    calls leave `.kanban.json` untouched.
    """
    title = title.strip()
    session_id = normalize_session_id(session_id)
    if all(v is None for v in (session_id, role, stage, model)):
        return
    if state is None:
        state = read_state(workspace)
    _migrate_unsynced_source_record(state, title, source_title)

    now = utc_now_iso()
    entry = _ensure_task_record(state, title)
    if stage is not None:
        entry["stage"] = stage
    approved_by = {
        "session_id": session_id,
        "role": role,
        "at": now,
    }
    if model is not None:
        approved_by["model"] = model
    entry["approved_by"] = approved_by
    entry["updated_at"] = now
    write_provenance_state(workspace, state)


def record_task_rejection(
    workspace: str,
    title: str,
    reason: str,
    *,
    session_id: Optional[str] = None,
    role: Optional[str] = None,
    stage: Optional[str] = None,
    model: Optional[str] = None,
    state: Optional[dict] = None,
    source_title: Optional[str] = None,
) -> None:
    """Persist `rejected_by` provenance on `reject_review`.

    Caller must hold `kanban_lock(workspace)`. No-op when all metadata fields
    (`session_id`, `role`, `stage`, `model`) are None so legacy zero-metadata
    calls leave `.kanban.json` untouched.

    When `reject_review` rewrites the DONE line (from `source_title` to
    `title`), carry existing provenance onto `title`: preserve a synced
    `source_title` record's `item_id`/`status` for remote archive sync while
    copying its provenance onto `title`, or move an unsynced `source_title`
    record directly onto `title`.
    """
    title = title.strip()
    source_key = (
        source_title.strip()
        if isinstance(source_title, str) and source_title.strip()
        else None
    )
    session_id = normalize_session_id(session_id)
    if all(v is None for v in (session_id, role, stage, model)):
        return
    if state is None:
        state = read_state(workspace)

    tasks = state.setdefault("tasks", {})
    if source_key and source_key != title:
        source_record = tasks.get(source_key)
        if isinstance(source_record, dict):
            target_record = _ensure_task_record(state, title)
            for key in PROVENANCE_KEYS:
                if key in source_record and key not in target_record:
                    target_record[key] = copy.deepcopy(source_record[key])
            if not source_record.get("item_id"):
                tasks.pop(source_key, None)

    now = utc_now_iso()
    entry = _ensure_task_record(state, title)
    if stage is not None:
        entry["stage"] = stage
    rejected_by = {
        "session_id": session_id,
        "role": role,
        "reason": reason,
        "at": now,
    }
    if model is not None:
        rejected_by["model"] = model
    entry["rejected_by"] = rejected_by
    entry["updated_at"] = now
    write_provenance_state(workspace, state)


def extract_task_provenance(record: object) -> dict:
    """Return non-None provenance fields from a single task state record."""
    if not isinstance(record, dict):
        return {}
    return {
        k: v for k, v in record.items()
        if k in PROVENANCE_KEYS and v is not None
    }


def read_all_task_provenance(workspace: str) -> dict:
    """Return `{title: {provenance_fields...}}` from `.kanban.json` if present.

    Sync-only fields (`item_id`, `status`) are excluded so `list_tasks(verbose=True)`
    surfaces clean provenance metadata only for tasks that carry it.
    """
    if not state_exists(workspace):
        return {}
    try:
        state = read_state(workspace)
    except (OSError, ValueError):
        return {}
    tasks = state.get("tasks", {})
    if not isinstance(tasks, dict):
        return {}
    result = {}
    for title, record in tasks.items():
        prov = extract_task_provenance(record)
        if prov:
            result[title] = prov
    return result


def upsert_task_placeholder(state: dict, title: str, status: str) -> None:
    """Add or update a task entry in state. Preserves item_id if already set."""
    tasks = state.setdefault("tasks", {})
    existing = tasks.get(title)
    if existing is None:
        tasks[title] = {"item_id": None, "status": status}
    else:
        existing["status"] = status


def remove_task_entry(state: dict, title: str) -> None:
    tasks = state.get("tasks", {})
    if title in tasks:
        del tasks[title]
