"""
kanban-project-sync

Sync a markdown kanban board to GitHub Projects.
"""
import copy
import re
import os
import sys
import json
import shutil
import ssl
import argparse
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Dict, Iterator, List, NoReturn, Optional, Set, Tuple
from uuid import uuid4

from kanban_io import (
    PROVENANCE_KEYS,
    atomic_write_bytes,
    atomic_write_json,
    extract_board_key,
    extract_rejected_source_key,
    is_provenance_only_state,
    is_unsynced_provenance_record,
    kanban_lock,
    normalize_section_bucket,
    parse_task_title_with_description,
    plan_provenance_ownership,
    read_board_key,
    unlink_with_retry,
)


def _load_cli_dotenv() -> None:
    """Load the worker's nearest .env with workspace settings taking precedence."""
    try:
        from dotenv import find_dotenv, load_dotenv
    except ImportError:
        return
    try:
        load_dotenv(find_dotenv(usecwd=True), override=True)
    except (OSError, UnicodeError) as exc:
        raise ConfigurationError(f"Could not load workspace .env: {exc}") from exc


# GitHub GraphQL endpoint
GITHUB_API = "https://api.github.com/graphql"
GITHUB_TIMEOUT_SEC = 30

# R8: state file schema version. Persisted in .kanban.json so future
# kanbanger versions can detect and migrate older state shapes.
# v0 = pre-R8 (no field present); v1 = current. v0 and v1 are
# structurally identical, so v0 files self-upgrade on next save.
SCHEMA_VERSION = 1


# E1: typed exceptions raised by the sync_kanban library so callers
# (CLI entry-point, MCP subprocess wrapper, future direct importers)
# can distinguish failure categories instead of pattern-matching on
# stdout. Library code raises; CLI catches at __main__.
class KanbangerError(Exception):
    """Base class for all kanbanger library errors."""


class GitHubAPIError(KanbangerError):
    """A GitHub GraphQL/HTTP call failed: HTTP non-200, GraphQL
    error array, or a missing field that the GraphQL contract
    promised."""


class GitHubRequestNotExecuted(GitHubAPIError):
    """The request failed before GitHub could apply the mutation."""


class GitHubRequestNotSent(GitHubRequestNotExecuted):
    """The connection failed before the request could reach GitHub."""


class ProjectNotFoundError(KanbangerError):
    """No GitHub Project matched the requested repo/number."""


class ConfigurationError(KanbangerError):
    """Required configuration is missing or invalid: env var, file
    path, or runtime dependency."""


def _create_marker(token: str) -> str:
    return f"<!-- kanbanger:create-id: {token} -->"


def _split_repository(repo: str) -> tuple[str, str]:
    parts = repo.split('/')
    if len(parts) != 2 or not all(parts):
        raise ConfigurationError("GITHUB_REPO must be 'owner/repo'")
    return parts[0], parts[1]


def build_sync_plan(
    local_flat: dict[str, str], state_tasks: dict[str, dict]
) -> dict:
    """Return the local-source-of-truth changes required by a sync."""
    operations = []
    summary = {"create": 0, "update": 0, "archive": 0}

    for title, to_status in local_flat.items():
        stored = state_tasks.get(title)
        if stored is None or not stored.get("item_id"):
            operations.append({
                "action": "CREATE",
                "title": title,
                "from_status": None,
                "to_status": to_status,
                "item_id": None,
            })
            summary["create"] += 1
        elif stored.get("status") != to_status:
            operations.append({
                "action": "UPDATE",
                "title": title,
                "from_status": stored.get("status"),
                "to_status": to_status,
                "item_id": stored.get("item_id"),
            })
            summary["update"] += 1

    for title, stored in state_tasks.items():
        if title not in local_flat and stored.get("item_id"):
            operations.append({
                "action": "ARCHIVE",
                "title": title,
                "from_status": stored.get("status"),
                "to_status": None,
                "item_id": stored.get("item_id"),
            })
            summary["archive"] += 1

    return {"operations": operations, "summary": summary}


def _flatten_local_tasks(tasks: Dict[str, List[Dict]]) -> dict[str, str]:
    return {
        task["title"]: column
        for column, column_tasks in tasks.items()
        for task in column_tasks
    }


class LocalBoard:
    """Handles parsing of markdown kanban files."""
    
    def __init__(self, file_path: str):
        self.file_path = file_path
        self.tasks: Dict[str, List[Dict]] = {}
        self.board_key: Optional[str] = None
    
    def parse(self) -> Dict[str, List[Dict]]:
        """Parse a markdown kanban file and return tasks by column.

        D4: same-title rows in the same section are deduped (first
        occurrence wins) with a stderr warning. Without dedup the
        sync path would create duplicate GitHub items for what looks
        like one logical task to the user.

        D8: dedup uses the stripped title (text before any ` - desc`
        separator) computed via the shared
        `kanban_io.parse_task_title_with_description` helper — same
        semantics as the MCP-tools side. Without the shared helper the
        two parsers drifted and `* [ ] X` + `* [ ] X - extra` pushed
        as two separate GH items even though MCP-tools dedup'd them.
        The pushed `title` field still carries the full post-checkbox
        text so the description survives to GitHub on the first
        occurrence; only the dedup key is the stripped form.
        """
        try:
            with open(self.file_path, 'r', encoding='utf-8') as f:
                content = f.read()
        except (OSError, UnicodeDecodeError) as exc:
            raise ConfigurationError(
                f"Unable to read kanban board: {self.file_path} ({exc})"
            ) from exc

        self.board_key = extract_board_key(content)
        tasks = {}
        seen_per_section: Dict[str, set] = {}
        current_section = None

        # Detect section headers (## N. TITLE or ## TITLE)
        section_pattern = re.compile(r'^##\s+(?:\d+\.\s+)?(.+)', re.IGNORECASE)
        task_pattern = re.compile(r'^\*\s+\[([ xX])\]\s+(.+)')

        for line in content.split('\n'):
            # Check for section header
            section_match = section_pattern.match(line.strip())
            if section_match:
                section_name = section_match.group(1).strip()
                current_section = normalize_section_bucket(section_name)

                tasks.setdefault(current_section, [])
                seen_per_section.setdefault(current_section, set())
                continue

            # Check for task item
            if current_section:
                task_match = task_pattern.match(line.strip())
                if task_match:
                    is_done = task_match.group(1).lower() == 'x'
                    title = task_match.group(2).strip()
                    parsed = parse_task_title_with_description(line)
                    dedup_key = parsed[0] if parsed is not None else title
                    if dedup_key in seen_per_section[current_section]:
                        print(
                            f"Warning: duplicate task title in section "
                            f"'{current_section}': '{dedup_key}'. Keeping "
                            f"first occurrence; dropping subsequent "
                            f"duplicate to prevent duplicate GitHub items "
                            f"on sync.",
                            file=sys.stderr,
                        )
                        continue
                    seen_per_section[current_section].add(dedup_key)
                    tasks[current_section].append({
                        'title': title,
                        'done': is_done
                    })

        self.tasks = tasks
        return tasks


def _unique_state_keys(pairs: list[tuple[str, object]]) -> dict:
    record = dict(pairs)
    if len(record) != len(pairs):
        raise ValueError("duplicate keys in a sync state object")
    return record


def _reject_non_json_constant(value: str) -> NoReturn:
    raise ValueError(f"invalid JSON number: {value}")


class StateManager:
    """Manages the .kanban.json sidecar file for state tracking."""
    
    def __init__(self, kanban_file_path: str):
        self.kanban_file = Path(kanban_file_path)
        self.state_file = self.kanban_file.parent / ".kanban.json"
        self.state = self._empty_state()

    @staticmethod
    def _empty_state() -> Dict:
        return {
            "schema_version": SCHEMA_VERSION,
            "repo_node_id": None,
            "project_id": None,
            # ADR 0002: the minted board key this state belongs to. None
            # until the first sync against a keyed board adopts it.
            "board_key": None,
            "tasks": {}
        }

    def load(self, *, read_only: bool = False) -> Dict:
        """Load state from .kanban.json if it exists.

        Corrupt JSON or state structure is copied aside and reset on a real
        sync. The reset can duplicate existing remote cards because it treats
        the board as never synced. ``read_only=True`` refuses corrupt state
        without changing it or creating a recovery copy.
        """
        try:
            state_exists = self.state_file.exists()
        except OSError as exc:
            raise ConfigurationError(
                f"Unable to read sync state: {self.state_file} ({exc})"
            ) from exc
        if state_exists:
            loaded = None
            try:
                with open(self.state_file, 'r', encoding='utf-8') as f:
                    loaded = json.load(
                        f,
                        object_pairs_hook=_unique_state_keys if read_only else None,
                        parse_constant=_reject_non_json_constant if read_only else None,
                    )
                if not isinstance(loaded, dict):
                    raise ValueError("top-level JSON value is not an object")
                tasks = loaded.get("tasks")
                if not isinstance(tasks, dict):
                    raise ValueError("'tasks' is missing or not an object")
                if "pending_create" in loaded:
                    pending = loaded["pending_create"]
                    p_title = pending.get("title") if isinstance(pending, dict) else None
                    existing_pending = (
                        tasks.get(p_title)
                        if isinstance(p_title, str)
                        else None
                    )
                    already_bound = (
                        isinstance(existing_pending, dict)
                        and bool(existing_pending.get("item_id"))
                    )
                    if not (
                        isinstance(pending, dict)
                        and isinstance(p_title, str)
                        and p_title
                        and not already_bound
                        and isinstance(pending.get("token"), str)
                        and re.fullmatch(r"[0-9a-f]{32}", pending["token"])
                        and isinstance(loaded.get("project_id"), str)
                        and loaded["project_id"]
                    ):
                        raise ValueError("invalid pending create record")
                for task in tasks.values():
                    if not isinstance(task, dict):
                        raise ValueError("every task record must be an object")
                    if is_unsynced_provenance_record(task):
                        continue
                    if not isinstance(task.get("item_id"), str) or not task["item_id"]:
                        raise ValueError(
                            "every task record must contain a non-empty string "
                            "'item_id'"
                        )
                    if "status" not in task or not (
                        task["status"] is None or isinstance(task["status"], str)
                    ):
                        raise ValueError(
                            "every task record must contain a string or null "
                            "'status'"
                        )
            except OSError as exc:
                raise ConfigurationError(
                    f"Unable to read sync state: {self.state_file} ({exc})"
                ) from exc
            except (json.JSONDecodeError, UnicodeDecodeError, ValueError) as exc:
                if isinstance(exc, json.JSONDecodeError):
                    detail = f"{exc.msg} at line {exc.lineno} col {exc.colno}"
                else:
                    detail = str(exc)
                if isinstance(loaded, dict) and "pending_create" in loaded:
                    raise ConfigurationError(
                        f"Reconcile the pending create in {self.state_file} "
                        f"before another CREATE ({detail})."
                    ) from exc
                if read_only:
                    raise ConfigurationError(
                        f"Sync state is corrupt: {self.state_file} "
                        f"({detail})"
                    ) from exc
                timestamp = datetime.now().strftime("%Y%m%dT%H%M%S")
                backup_path = self.state_file.with_name(
                    f"{self.state_file.name}.corrupt-{timestamp}"
                )
                try:
                    shutil.copy2(self.state_file, backup_path)
                except Exception as copy_exc:
                    backup_note = (
                        f"backup attempt failed: {copy_exc!r}; "
                        f"original left in place at {self.state_file}"
                    )
                else:
                    backup_note = f"backed up to {backup_path}"
                print(
                    f"Warning: .kanban.json is corrupt "
                    f"({detail}); "
                    f"{backup_note}. Resetting to empty state — sync "
                    f"history is lost; subsequent sync runs will treat "
                    f"the board as never-synced.",
                    file=sys.stderr,
                )
                self.state = self._empty_state()
                return self.state
            self.state = loaded
            # R8: backwards-compat. Pre-R8 state files have no
            # schema_version; v0 and v1 are structurally identical, so
            # silently upgrade in-memory (next save persists the field).
            loaded_version = self.state.get("schema_version")
            # Read-only checks must see an explicit null as stored. A normal
            # sync still repairs it on the next save.
            if "schema_version" not in self.state or (loaded_version is None and not read_only):
                self.state["schema_version"] = SCHEMA_VERSION
            elif (
                isinstance(loaded_version, (int, float))
                and loaded_version > SCHEMA_VERSION
            ):
                print(
                    f"Warning: .kanban.json schema_version={loaded_version} "
                    f"is newer than this kanbanger version "
                    f"(supports v{SCHEMA_VERSION}). Reading what is "
                    f"recognised; unknown fields are preserved on save.",
                    file=sys.stderr,
                )
        else:
            self.state = self._empty_state()
        return self.state

    def load_for_preview(self) -> None:
        """A local preview cannot resolve the outcome of a pending CREATE."""
        self.load(read_only=True)
        if "pending_create" in self.state:
            title = self.state["pending_create"]["title"]
            raise ConfigurationError(
                f"Run sync to recover the pending create for {title!r} "
                "before previewing further changes."
            )

    def checkpoint_status(self) -> str:
        """Read the intent and timestamp from the same checkpoint for pre-commit."""
        try:
            with self.state_file.open(encoding="utf-8") as checkpoint:
                state = json.load(checkpoint)
                mtime = os.fstat(checkpoint.fileno()).st_mtime_ns
            if not isinstance(state, dict):
                raise ValueError("expected a JSON object")
            if "pending_create" in state:
                raise ConfigurationError(
                    f"Pending create. Run kanban-sync {self.kanban_file} "
                    "to reconcile it before committing."
                )
            if is_provenance_only_state(state):
                return "missing"
            return "stale" if self.kanban_file.stat().st_mtime_ns > mtime else "current"
        except (OSError, ValueError) as exc:
            raise ConfigurationError(f"Cannot check kanban sync state: {exc}") from exc
    
    def save(self):
        """Acquire the board lock and save the current state atomically."""
        workspace = str(self.kanban_file.parent)
        with kanban_lock(workspace):
            self.save_locked()

    def save_locked(self):
        """Persist a checkpoint while the caller holds the board lock."""
        atomic_write_json(str(self.state_file), self.state)

    def begin_create(self, title: str) -> str:
        """Checkpoint the intent under the board lock before sending CREATE."""
        token = uuid4().hex
        self.state["pending_create"] = {"title": title, "token": token}
        self.save_locked()
        return _create_marker(token)

    @contextmanager
    def create_intent(self, title: str) -> Iterator[str]:
        """Restore the previous checkpoint when CREATE could not take effect."""
        try:
            with self.state_file.open("rb") as checkpoint:
                previous_mtime = os.fstat(checkpoint.fileno()).st_mtime_ns
                previous_contents = checkpoint.read()
        except FileNotFoundError:
            previous_contents = None
        marker = self.begin_create(title)
        try:
            yield marker
        except GitHubRequestNotExecuted:
            if previous_contents is None:
                unlink_with_retry(self.state_file)
            else:
                # In-memory metadata may already refer to a newly selected Project.
                # The pre-commit hook also uses the checkpoint's modification time.
                atomic_write_bytes(
                    self.state_file, previous_contents, mtime_ns=previous_mtime
                )
            self.load()
            raise

    def finish_create(
        self,
        item_id: str,
        *,
        active_titles: Optional[Set[str]] = None,
        provenance_owners: Optional[Dict[str, str]] = None,
    ) -> None:
        """Replace the intent with its binding in one locked checkpoint."""
        if not isinstance(item_id, str) or not item_id:
            raise GitHubAPIError("Missing item ID for pending create")
        self.update_task(
            self.state["pending_create"]["title"],
            item_id,
            None,
            active_titles=active_titles,
            provenance_owners=provenance_owners,
        )
        del self.state["pending_create"]
        self.save_locked()
    
    def verify_board_key(self, board_key: Optional[str]) -> None:
        """Guard the sync state against a copied / swapped board (ADR 0002).

        `.kanban.json` pairs LOCAL task titles with REMOTE GitHub item ids.
        If the board file and the state file stop belonging to each other —
        the classic cause being a copied project directory, where both
        copies carry the SAME minted board key but only one of them should
        keep driving the original GitHub project items — silent
        cross-driving would corrupt the remote project. The minted board
        key makes the pairing checkable:

          * `board_key` is None (legacy unkeyed board): no check — old
            boards keep syncing exactly as before.
          * state has no recorded key yet: ADOPT the board's key (first
            sync against a keyed board, or migration of pre-key state);
            persisted by the next save().
          * recorded key == board key: the pair belongs together; no-op.
          * recorded key != board key: REFUSE with ConfigurationError —
            "sync state belongs to a different board (copied?)". The user
            deletes the stale .kanban.json (fresh sync state for this
            copy) or restores the right board.

        NOTE: this detects state-vs-board mismatch. The full duplication
        case — two faithful copies (same key, same state) BOTH syncing to
        one GitHub project from different folders — needs a remote-side
        marker to disambiguate and is out of scope here (flagged in issue
        #15 step 4).
        """
        if board_key is None:
            return
        recorded = self.state.get("board_key")
        if recorded is None:
            self.state["board_key"] = board_key
            return
        if recorded != board_key:
            raise ConfigurationError(
                f"sync state belongs to a different board (copied?): "
                f"{self.state_file} records board key {recorded}, but "
                f"{self.kanban_file} carries board key {board_key}. "
                f"If this project directory was copied, delete "
                f"{self.state_file} to start fresh sync state for this "
                f"copy (the original copy keeps the existing state); "
                f"otherwise restore the matching board file."
            )

    def get_item_id(self, task_title: str) -> Optional[str]:
        """Get the GitHub item ID for a task title."""
        return self.state["tasks"].get(task_title, {}).get("item_id")
    
    def get_status(self, task_title: str) -> Optional[str]:
        """Get the stored status for a task title."""
        return self.state["tasks"].get(task_title, {}).get("status")
    
    def update_task(
        self,
        task_title: str,
        item_id: str,
        status: Optional[str],
        *,
        active_titles: Optional[Set[str]] = None,
        provenance_owners: Optional[Dict[str, str]] = None,
    ):
        """Update or add a task in the state, preserving any provenance fields.

        Uses the shared single-owner `provenance_owners` mapping when supplied
        so each unsynced bare-title record or inactive rejection source record
        can be bound or copied onto at most one card.
        """
        tasks = self.state["tasks"]
        existing = tasks.get(task_title)
        if not isinstance(existing, dict) and " - " in task_title:
            if provenance_owners is not None:
                source_key = provenance_owners.pop(task_title, None)
                if source_key and source_key != task_title:
                    source_record = tasks.get(source_key)
                    if is_unsynced_provenance_record(source_record):
                        existing = tasks.pop(source_key)
                        tasks[task_title] = existing
                    elif isinstance(source_record, dict) and source_record.get("item_id"):
                        copied = {
                            k: copy.deepcopy(v)
                            for k, v in source_record.items()
                            if k in PROVENANCE_KEYS
                        }
                        if copied:
                            existing = copied
                            tasks[task_title] = existing
            else:
                rejected_source = extract_rejected_source_key(
                    task_title, known_keys=tasks
                )
                if (
                    rejected_source
                    and rejected_source != task_title
                    and (active_titles is None or rejected_source not in active_titles)
                ):
                    source_record = tasks.get(rejected_source)
                    if is_unsynced_provenance_record(source_record):
                        existing = tasks.pop(rejected_source)
                        tasks[task_title] = existing
                    elif isinstance(source_record, dict) and source_record.get("item_id"):
                        copied = {
                            k: copy.deepcopy(v)
                            for k, v in source_record.items()
                            if k in PROVENANCE_KEYS
                        }
                        if copied:
                            existing = copied
                            tasks[task_title] = existing
                if not isinstance(existing, dict):
                    fallback_bare = (
                        rejected_source.split(" - ", 1)[0].strip()
                        if rejected_source
                        else task_title.split(" - ", 1)[0].strip()
                    )
                    if (
                        fallback_bare
                        and fallback_bare != task_title
                        and (active_titles is None or fallback_bare not in active_titles)
                    ):
                        bare_record = tasks.get(fallback_bare)
                        if is_unsynced_provenance_record(bare_record):
                            existing = tasks.pop(fallback_bare)
                            tasks[task_title] = existing
        if isinstance(existing, dict):
            existing["item_id"] = item_id
            existing["status"] = status
        else:
            tasks[task_title] = {
                "item_id": item_id,
                "status": status
            }
    
    def remove_task(self, task_title: str):
        """Remove a task from the state."""
        if task_title in self.state["tasks"]:
            del self.state["tasks"][task_title]

    def _has_synced_tasks(self) -> bool:
        return any(
            isinstance(task, dict) and bool(task.get("item_id"))
            for task in self.state["tasks"].values()
        )
    
    def verify_repository(self, repo_node_id: str) -> None:
        """Keep tracked item IDs bound to their original repository."""
        saved_id = self.state.get("repo_node_id")
        if self._has_synced_tasks() and saved_id and saved_id != repo_node_id:
            raise ConfigurationError(
                "The configured repository differs from the one recorded in "
                ".kanban.json. Use the repository that owns this sync state."
            )

    def set_project_info(self, repo_node_id: str, project_id: str):
        """Set the repository and project IDs."""
        self.verify_repository(repo_node_id)
        saved_project = self.state.get("project_id")
        if self._has_synced_tasks() and saved_project and saved_project != project_id:
            raise ConfigurationError(
                "Tracked items belong to a different Project. "
                "Select the Project recorded in .kanban.json."
            )
        self.state["repo_node_id"] = repo_node_id
        self.state["project_id"] = project_id


class GitHubClient:
    """Handles GitHub GraphQL API interactions."""
    
    def __init__(self, token: str):
        if "\r" in token or "\n" in token:
            raise ConfigurationError("The GitHub token contains a line break.")
        self.token = token
        self.headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json"
        }
        try:
            import requests
            self.requests = requests
        except ImportError:
            raise ConfigurationError(
                "requests not installed. Run: pip install requests"
            )
    
    @staticmethod
    def _created_item_id(payload: Dict) -> Optional[str]:
        """Return the draft item ID from a CREATE payload when present."""
        data = payload.get("data")
        if not isinstance(data, dict):
            return None
        mutation = data.get("addProjectV2DraftIssue")
        if not isinstance(mutation, dict):
            return None
        item = mutation.get("projectItem")
        if not isinstance(item, dict):
            return None
        item_id = item.get("id")
        if isinstance(item_id, str) and item_id:
            return item_id
        return None

    @staticmethod
    def _create_rejected(payload: Dict) -> bool:
        """Only a rejection of the request or mutation itself permits a new CREATE."""
        mutation = "addProjectV2DraftIssue"
        if payload.get("data") not in (None, {mutation: None}):
            return False
        for error in payload["errors"]:
            code = error.get("type")
            extensions = error.get("extensions")
            if code is None and isinstance(extensions, dict):
                code = extensions.get("code")
            path = error.get("path")
            if code == "RATE_LIMITED" and path in (None, [], [mutation]):
                continue
            if code == "FORBIDDEN" and path == [mutation]:
                continue
            return False
        return True

    def _query(self, query: str, variables: Dict, *, creating: bool = False) -> Dict:
        """Execute a GraphQL query."""
        try:
            response = self.requests.post(
                GITHUB_API,
                headers=self.headers,
                json={"query": query, "variables": variables},
                timeout=GITHUB_TIMEOUT_SEC,
                allow_redirects=not creating,
            )
        except self.requests.exceptions.InvalidHeader:
            # Requests includes the rejected header value in the exception.
            raise GitHubAPIError("GitHub API request failed: invalid request header") from None
        except self.requests.RequestException as exc:
            from urllib3.connection import CertificateError
            from urllib3.exceptions import ConnectTimeoutError, MaxRetryError, ProxyError
            from urllib3.exceptions import SSLError as Urllib3SSLError

            # A proxy can lose a response after forwarding CREATE. Only a
            # failure to establish the connection proves it was never sent.
            cause = exc.args[0] if exc.args else None
            if isinstance(cause, MaxRetryError):
                cause = cause.reason
            if isinstance(cause, ProxyError):
                cause = cause.args[1] if len(cause.args) == 2 else None
            if isinstance(cause, Urllib3SSLError) and cause.args:
                cause = cause.args[0]
            setup_errors = (ConnectTimeoutError, ssl.SSLCertVerificationError, CertificateError)
            if creating and (
                isinstance(exc, self.requests.ConnectTimeout)
                or isinstance(cause, setup_errors)
            ):
                raise GitHubRequestNotSent(f"GitHub API request failed: {exc}") from exc
            raise GitHubAPIError(f"GitHub API request failed: {exc}") from exc
        
        if response.status_code != 200:
            message = (
                f"GitHub API returned status {response.status_code}: "
                f"{response.text}"
            )
            if creating and response.status_code in (401, 403, 407, 413, 422, 429):
                try:
                    payload = response.json()
                except ValueError:
                    payload = None
                if isinstance(payload, dict):
                    if self._created_item_id(payload) is not None:
                        return payload
                    if response.status_code in (407, 413, 422):
                        # The status confirms the request never executed. A
                        # 407 proxy challenge and a 413 or 422 validation
                        # rejection arrive before the mutation runs, so the
                        # checkpoint is restored without GraphQL rejection
                        # proof.
                        raise GitHubRequestNotExecuted(message)
                    if "errors" in payload:
                        errors = payload["errors"]
                        if not errors or not isinstance(errors, list) or not all(
                            isinstance(error, dict) for error in errors
                        ):
                            raise GitHubAPIError(
                                message + " with ambiguous GraphQL errors"
                            )
                        if not self._create_rejected(payload):
                            raise GitHubAPIError(
                                message + " with possible mutation execution"
                            )
                    else:
                        data = payload.get("data")
                        if data not in (None, {}, {"addProjectV2DraftIssue": None}):
                            raise GitHubAPIError(
                                message + " with unexpected mutation data"
                            )
                raise GitHubRequestNotExecuted(message)
            raise GitHubAPIError(message)

        try:
            data = response.json()
        except ValueError as exc:
            raise GitHubAPIError(f"GitHub API returned invalid JSON: {exc}") from exc
        if not isinstance(data, dict):
            raise GitHubAPIError("GitHub API returned JSON that is not an object")
        if "errors" in data:
            errors = data["errors"]
            if not errors or not isinstance(errors, list) or not all(
                isinstance(error, dict) for error in errors
            ):
                raise GitHubAPIError("GitHub API returned malformed GraphQL errors")
            details = "\n".join(f"  - {error.get('message', error)}" for error in errors)
            message = f"GraphQL errors:\n{details}"
            if creating and self._create_rejected(data):
                raise GitHubRequestNotExecuted(message)
            raise GitHubAPIError(message)
        
        return data
    
    def get_repository_id(self, repo: str) -> str:
        """Resolve the configured repository without enumerating Project items."""
        owner, name = _split_repository(repo)
        query = """
        query($owner: String!, $repo: String!) {
            repository(owner: $owner, name: $repo) { id }
        }
        """
        result = self._query(query, {"owner": owner, "repo": name})
        try:
            repo_id = result["data"]["repository"]["id"]
        except (KeyError, TypeError) as exc:
            raise GitHubAPIError(f"Could not resolve repository {repo}") from exc
        if not isinstance(repo_id, str) or not repo_id.strip():
            raise GitHubAPIError(f"GitHub returned no repository ID for {repo}")
        return repo_id

    def get_repo_project(self, owner: str, repo_name: str, project_number: Optional[int] = None) -> Tuple[str, str, str, Dict]:
        """
        Get project information via repository lookup.
        Returns: (repo_node_id, project_id, status_field_id, status_options)
        """
        query = """
        query($owner: String!, $repo: String!) {
            repository(owner: $owner, name: $repo) {
                id
                projectsV2(first: 10) {
                    nodes {
                        id
                        number
                        title
                        fields(first: 20) {
                            nodes {
                                ... on ProjectV2SingleSelectField {
                                    id
                                    name
                                    options {
                                        id
                                        name
                                    }
                                }
                            }
                        }
                    }
                }
            }
        }
        """
        
        variables = {"owner": owner, "repo": repo_name}
        
        data = self._query(query, variables)
        
        repo = data["data"]["repository"]
        repo_node_id = repo["id"]
        projects = repo["projectsV2"]["nodes"]
        
        if not projects:
            raise ProjectNotFoundError(
                f"No projects found linked to {owner}/{repo_name}"
            )

        # Find the right project
        project = None
        if project_number:
            project = next((p for p in projects if p["number"] == project_number), None)
            if not project:
                raise ProjectNotFoundError(
                    f"Project #{project_number} not found"
                )
        else:
            project = projects[0]
            print(f"Info: Using project #{project['number']}: {project['title']}")

        project_id = project["id"]

        # Find the Status field
        status_field = None
        for field in project["fields"]["nodes"]:
            if field and field.get("name") in ["Status", "status"]:
                status_field = field
                break

        if not status_field:
            raise GitHubAPIError("No 'Status' field found in project")
        
        status_field_id = status_field["id"]
        status_options = {opt["name"]: opt["id"] for opt in status_field["options"]}
        
        return repo_node_id, project_id, status_field_id, status_options
    
    def get_project_items(self, project_id: str) -> List[Dict]:
        """Get all items from a project."""
        query = """
        query($projectId: ID!, $cursor: String) {
            node(id: $projectId) {
                ... on ProjectV2 {
                    items(first: 100, after: $cursor) {
                        pageInfo {
                            hasNextPage
                            endCursor
                        }
                        nodes {
                            id
                            content {
                                ... on DraftIssue {
                                    title
                                    body
                                }
                            }
                            fieldValues(first: 10) {
                                nodes {
                                    ... on ProjectV2ItemFieldSingleSelectValue {
                                        name
                                        field {
                                            ... on ProjectV2SingleSelectField {
                                                name
                                            }
                                        }
                                    }
                                }
                            }
                        }
                    }
                }
            }
        }
        """
        
        items = []
        cursor = None
        
        while True:
            variables = {"projectId": project_id, "cursor": cursor}
            data = self._query(query, variables)
            
            project = data["data"]["node"]
            page_items = project["items"]["nodes"]
            
            for item in page_items:
                if item.get("content") and item["content"].get("title"):
                    # Extract status
                    status = None
                    for field_value in item.get("fieldValues", {}).get("nodes", []):
                        if field_value and field_value.get("field", {}).get("name") == "Status":
                            status = field_value.get("name")
                            break
                    
                    items.append({
                        "id": item["id"],
                        "title": item["content"]["title"],
                        "body": item["content"].get("body") or "",
                        "status": status
                    })
            
            page_info = project["items"]["pageInfo"]
            if not page_info["hasNextPage"]:
                break
            cursor = page_info["endCursor"]
        
        return items
    
    def create_draft_issue(self, project_id: str, title: str, body: str = "") -> str:
        """Create a draft issue in the project. Returns the item ID."""
        mutation = """
        mutation($projectId: ID!, $title: String!, $body: String) {
            addProjectV2DraftIssue(input: {projectId: $projectId, title: $title, body: $body}) {
                projectItem {
                    id
                }
            }
        }
        """
        
        variables = {
            "projectId": project_id,
            "title": title,
            "body": body
        }
        
        # A timeout on a redirected POST says nothing about the original CREATE.
        data = self._query(mutation, variables, creating=True)
        return data["data"]["addProjectV2DraftIssue"]["projectItem"]["id"]
    
    def convert_draft_to_issue(self, item_id: str, repo_id: str) -> tuple[int, str]:
        """Convert the tracked Project item and return its Issue number and URL."""
        mutation = """
        mutation($itemId: ID!, $repositoryId: ID!) {
            convertProjectV2DraftIssueItemToIssue(input: {
                itemId: $itemId, repositoryId: $repositoryId
            }) {
                item {
                    id
                    content { ... on Issue { number url } }
                }
            }
        }
        """
        result = self._query(mutation, {"itemId": item_id, "repositoryId": repo_id})
        try:
            item = result["data"]["convertProjectV2DraftIssueItemToIssue"]["item"]
            returned_id = item["id"]
            number = item["content"]["number"]
            url = item["content"]["url"]
        except (KeyError, TypeError) as exc:
            raise GitHubAPIError("GitHub did not confirm the converted Issue") from exc
        if (returned_id != item_id or type(number) is not int
                or not isinstance(url, str) or not url):
            raise GitHubAPIError("GitHub did not confirm the Issue for the tracked item")
        return number, url

    def update_item_status(self, project_id: str, item_id: str, status_field_id: str, status_option_id: str):
        """Update the status field of a project item."""
        mutation = """
        mutation($projectId: ID!, $itemId: ID!, $fieldId: ID!, $optionId: String!) {
            updateProjectV2ItemFieldValue(input: {
                projectId: $projectId,
                itemId: $itemId,
                fieldId: $fieldId,
                value: {singleSelectOptionId: $optionId}
            }) {
                projectV2Item {
                    id
                }
            }
        }
        """
        
        variables = {
            "projectId": project_id,
            "itemId": item_id,
            "fieldId": status_field_id,
            "optionId": status_option_id
        }
        
        self._query(mutation, variables)
    
    def archive_item(self, project_id: str, item_id: str):
        """Archive a project item."""
        mutation = """
        mutation($projectId: ID!, $itemId: ID!) {
            archiveProjectV2Item(input: {projectId: $projectId, itemId: $itemId}) {
                item {
                    id
                }
            }
        }
        """
        
        variables = {
            "projectId": project_id,
            "itemId": item_id
        }
        
        self._query(mutation, variables)


class Syncer:
    """Orchestrates the synchronization between local kanban and GitHub project."""
    
    def __init__(self, board: LocalBoard, state: StateManager, client: GitHubClient):
        self.board = board
        self.state = state
        self.client = client
        self.status_field_id = None
        self.status_options = {}
    
    def sync(self, repo: str, project_number: Optional[int] = None):
        """Perform the full synchronization, serializing the plan, GitHub mutations and checkpoints."""
        owner, repo_name = _split_repository(repo)

        with kanban_lock(str(self.state.kanban_file.parent)):
            self._sync_locked(owner, repo_name, project_number)

    def _recover_pending_create(
        self,
        project_id: str,
        *,
        active_titles: Optional[Set[str]] = None,
        provenance_owners: Optional[Dict[str, str]] = None,
    ) -> None:
        pending = self.state.state.get("pending_create")
        if pending is None:
            return
        saved_project = self.state.state["project_id"]
        title = pending["title"]
        if project_id != saved_project:
            raise ConfigurationError(
                f"The pending create for {title!r} belongs to Project {saved_project}. "
                "Select that Project to recover the card before another CREATE."
            )
        marker = _create_marker(pending["token"])
        matches = [
            item["id"] for item in self.client.get_project_items(project_id)
            if marker in item["body"].splitlines()
        ]
        if len(matches) != 1:
            raise ConfigurationError(
                f"Found {len(matches)} draft cards for the pending create of {title!r} "
                f"in Project {project_id}. Reconcile {marker} before another CREATE."
            )
        item_id = matches[0]
        if any(task.get("item_id") == item_id for task in self.state.state["tasks"].values()):
            raise ConfigurationError(
                f"The card matching the pending create for {title!r} is already bound. "
                f"Reconcile {marker} in Project {project_id} before another CREATE."
            )
        self.state.finish_create(
            item_id,
            active_titles=active_titles,
            provenance_owners=provenance_owners,
        )

    def _sync_locked(
        self, owner: str, repo_name: str, project_number: Optional[int]
    ):
        """Plan from the latest board and bindings, then checkpoint each mutation."""
        print(f"Parsing {self.board.file_path}...")
        local_tasks = self.board.parse()
        local_flat = _flatten_local_tasks(local_tasks)
        ordered_local_titles = list(local_flat.keys())
        active_titles = set(ordered_local_titles)
        
        print(f"Loading state from {self.state.state_file}...")
        self.state.load()

        # ADR 0002 copied-board guard: refuse BEFORE any network call if
        # this state file belongs to a different board than the one on
        # disk (raises ConfigurationError). Unkeyed legacy boards skip the
        # check; a keyed board's key is adopted into state on first sync.
        self.state.verify_board_key(self.board.board_key)

        print(f"Connecting to GitHub repository {owner}/{repo_name}...")
        repo_node_id, project_id, status_field_id, status_options = self.client.get_repo_project(
            owner, repo_name, project_number
        )
        
        self.status_field_id = status_field_id
        self.status_options = status_options

        ownership_titles = list(ordered_local_titles)
        pending = self.state.state.get("pending_create")
        if isinstance(pending, dict):
            pending_title = pending.get("title")
            if isinstance(pending_title, str) and pending_title not in active_titles:
                ownership_titles.append(pending_title)
        provenance_owners = plan_provenance_ownership(
            ownership_titles, self.state.state
        )
        
        # Resolve the previous run before planning, even if its task was removed.
        self._recover_pending_create(
            project_id,
            active_titles=active_titles,
            provenance_owners=provenance_owners,
        )
        self.state.set_project_info(repo_node_id, project_id)
        
        print(f"\nSynchronizing...")
        plan = build_sync_plan(local_flat, self.state.state["tasks"])

        for operation in plan["operations"]:
            action = operation["action"]
            title = operation["title"]
            desired_status = operation["to_status"]
            item_id = operation["item_id"]

            if action == "CREATE":
                # New task - create it
                print(f"  [CREATE] {title} => {desired_status}")
                with self.state.create_intent(title) as marker:
                    item_id = self.client.create_draft_issue(project_id, title, body=marker)
                # D7+D12 (via finish_create): persist item_id with status=None
                # first. The confirmed status is only persisted AFTER the status
                # update mutation succeeds. Prevents the stuck-no-status
                # idempotency bug where a transient failure between
                # create_draft_issue and update_item_status leaves state
                # desynced from GH (state thinks status set; GH has none;
                # next sync sees stored == desired and skips forever).
                self.state.finish_create(
                    item_id,
                    active_titles=active_titles,
                    provenance_owners=provenance_owners,
                )

                # Set initial status
                if desired_status in self.status_options:
                    self.client.update_item_status(
                        project_id, item_id, status_field_id,
                        self.status_options[desired_status]
                    )
                    # Confirmed — persist status
                    self.state.update_task(
                        title,
                        item_id,
                        desired_status,
                        active_titles=active_titles,
                        provenance_owners=provenance_owners,
                    )
                    self.state.save_locked()
                else:
                    # No matching Status option on the Project. Item is
                    # created with no Status; state stays at None so the
                    # next sync will [UPDATE]-retry. Loud + persistent:
                    # the user must add the option or remove the kanban
                    # entry. (Closes the partymix REVIEW-sync gap class
                    # — audit D11.)
                    print(
                        f"  WARNING: '{desired_status}' has no matching "
                        f"Status option on the GitHub Project; item "
                        f"created with no Status. Sync will retry next "
                        f"run.",
                        file=sys.stderr,
                    )
            elif action == "UPDATE":
                # A recovered card also needs its first confirmed status.
                print(
                    f"  [UPDATE] {title}: {operation['from_status']} "
                    f"=> {desired_status}"
                )
                if desired_status in self.status_options:
                    self.client.update_item_status(
                        project_id, item_id, status_field_id,
                        self.status_options[desired_status]
                    )
                    # Confirmed — persist
                    self.state.update_task(title, item_id, desired_status)
                    self.state.save_locked()
                else:
                    # No matching Status option. Skip the update; state
                    # stays at stored_status. Sync will keep flagging
                    # until the option is added or the kanban entry is
                    # removed.
                    print(
                        f"  WARNING: '{desired_status}' has no matching "
                        f"Status option on the GitHub Project; status "
                        f"not updated. Sync will retry next run.",
                        file=sys.stderr,
                    )
            else:  # ARCHIVE
                print(f"  [ARCHIVE] {title}")
                self.client.archive_item(project_id, item_id)
                self.state.remove_task(title)
                # D7: persist after each archive so the local state matches
                # the GH-side archive even if the loop is interrupted.
                self.state.save_locked()

        # Prune orphaned unsynced local provenance records whose board lines
        # were removed outside MCP (without archiving any remote item).
        # Runs after plan operations so active described cards and pending
        # creates have already bound or migrated their provenance.
        orphaned_local = [
            title
            for title, record in self.state.state["tasks"].items()
            if title not in local_flat and is_unsynced_provenance_record(record)
        ]
        for orphan_title in orphaned_local:
            self.state.remove_task(orphan_title)

        # End-of-loop save remains as a defensive flush; a no-op when
        # per-item saves already covered every mutation, but cheap and
        # keeps the existing "Sync complete" semantics intact.
        print(f"\nSaving state...")
        self.state.save_locked()
        print(f"Sync complete!")


def _main():
    # Fix console encoding for Windows; 'replace' (R11) so a stray byte cannot raise into the parent's pipe drain.
    if sys.platform == 'win32':
        import codecs
        sys.stdout = codecs.getwriter('utf-8')(sys.stdout.buffer, 'replace')
        sys.stderr = codecs.getwriter('utf-8')(sys.stderr.buffer, 'replace')
    
    parser = argparse.ArgumentParser(description='Sync markdown kanban to GitHub Projects')
    parser.add_argument('kanban_file', help='Path to the markdown kanban file')
    parser.add_argument('--repo', help='GitHub repo (owner/name)')
    parser.add_argument('--project', type=int, help='GitHub Project number (optional if only one project linked)')
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--dry-run', action='store_true', help='Print local sync plan without GitHub access')
    mode.add_argument('--check-state', action='store_true',
                      help='Check the saved sync checkpoint for pre-commit without GitHub access')
    
    args = parser.parse_args()
    
    if not os.path.exists(args.kanban_file):
        raise ConfigurationError(f"File not found: {args.kanban_file}")

    if args.check_state:
        print(StateManager(args.kanban_file).checkpoint_status())
        return

    _load_cli_dotenv()
    if args.repo is None:
        args.repo = os.environ.get('GITHUB_REPO')
    if args.project is None and os.environ.get('GITHUB_PROJECT_NUMBER'):
        try:
            args.project = int(os.environ['GITHUB_PROJECT_NUMBER'])
        except ValueError:
            parser.error("GITHUB_PROJECT_NUMBER must be an integer")

    # Initialize components
    board = LocalBoard(args.kanban_file)

    if args.dry_run:
        state = StateManager(args.kanban_file)
        state.load_for_preview()
        state.verify_board_key(read_board_key(args.kanban_file))
        print(json.dumps(build_sync_plan(
            _flatten_local_tasks(board.parse()), state.state["tasks"]
        )))
        return

    if not args.repo:
        raise ConfigurationError(
            "--repo or GITHUB_REPO environment variable required"
        )

    token = os.environ.get('GITHUB_TOKEN')
    if not token:
        raise ConfigurationError("GITHUB_TOKEN environment variable not set")
    
    state = StateManager(args.kanban_file)
    client = GitHubClient(token)
    syncer = Syncer(board, state, client)
    
    syncer.sync(args.repo, args.project)


def main():
    """Run the console entry point without leaking expected errors as traces."""
    try:
        _main()
    except KanbangerError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    # E1: catch typed library errors and present them with the same
    # 'Error: <message>' shape callers used to print directly. Same
    # exit code (1), same human-facing text; messages now uniformly
    # land on stderr (was a mix of stdout + stderr previously).
    # Other exceptions propagate with their traceback — those are bugs.
    try:
        sys.exit(main())
    finally:
        # R11: flush before exit so the parent sees a clean EOF on its pipes.
        try:
            sys.stdout.flush()
        except Exception:
            pass
        try:
            sys.stderr.flush()
        except Exception:
            pass
