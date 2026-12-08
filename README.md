# kanbanger

**MCP-first task management** — your AI assistant manages a markdown kanban board, optionally synced to GitHub Projects V2.

<p align="center">
  <img src="assets/kanbanger_board.gif" alt="A kanbanger-managed GitHub Projects board: cards flow left to right through TODO, DOING, REVIEW and DONE. Nothing reaches DONE without human approval." width="100%">
</p>

<p align="center"><em>The live GitHub Projects board, driven by kanbanger. A card can't reach <strong>DONE</strong> until it passes <strong>REVIEW</strong> — the human-approval gate, enforced server-side.</em></p>

kanbanger is an **MCP (Model Context Protocol) server** that gives AI assistants structured tools to manage your tasks. The board lives in plain markdown (`_kanban.md`) in your project root; the AI adds, moves, and syncs tasks through validated tools instead of editing files by hand.

## How it works

- **The board is a markdown file.** `_kanban.md` in your project root, five columns: **BACKLOG → TODO → DOING → REVIEW → DONE.** Readable and diffable like any other file in the repo:

  ```markdown
  # Project Kanban

  ## BACKLOG
  *   [ ] Work explicitly paused or deferred by the user

  ## TODO
  *   [ ] Agreed work awaiting execution (default for new tasks)

  ## DOING
  *   [ ] Currently active work

  ## REVIEW
  *   [ ] AI-completed work awaiting human approval

  ## DONE
  *   [x] Completed, human-approved work
  ```

  A board with only four columns gets the REVIEW column added automatically at server start.

  **TODO is the default for new agreed tasks, regardless of priority.** Use
  **BACKLOG only when the user explicitly pauses or defers work**. A task that
  has not started belongs in TODO unless the user has deferred it. DOING means
  active work; REVIEW means AI-completed work awaiting human approval.

- **AI drives it through MCP tools.** `add_task`, `move_task`, `list_tasks`, … — every change is validated, locked, and written atomically. Agents never hand-edit the file. Full rules for AI agents: [LLM_GUIDANCE.md](LLM_GUIDANCE.md).

- **REVIEW gates DONE.** AI-completed work goes to REVIEW via `propose_done`; a human approves it to DONE via `approve_done` (or sends it back with `reject_review`). The server enforces this — moving a task into DONE from any column other than REVIEW is refused with a `gate_violation` error.

- **Install once, board per project.** One global `kanbanger-mcp` on PATH serves every project; each project keeps its own `_kanban.md` + `.mcp.json`, so boards never mix.

- **GitHub sync is optional and currently one-way (markdown → GitHub Projects).** Configure it and the board pushes to a GitHub Projects V2 board. The markdown stays the source of truth; edits made on the GitHub side are not pulled back.

### Why the gate exists

AI-completed work isn't durable until a human has looked at it. Without that checkpoint, "done" on the board and "actually validated" quietly drift apart — a task can read as finished when nobody has confirmed it. REVIEW is the visible queue of work waiting on that confirmation, and the server enforces the boundary itself rather than relying on the AI to remember it.

Rejection isn't a dead end either: `reject_review` opens a new `Rework: <title>` task at the top of TODO, so feedback becomes the next actionable task instead of a comment that gets lost.

When callers pass optional `session_id`, `role`, `stage`, or `model` fields,
Kanbanger records task provenance in `.kanban.json` under `.kanban.lock`. Only
`role` and `session_id` drive reviewer checks (`stage` and `model` record
provenance only): calls carrying a non-reviewer `role`, or a `session_id`
matching the task's assigned or proposing session or a session recorded with a
non-reviewer role, are refused on `approve_done`, `reject_review`, and
`move_task` into DONE with `unauthorized_worker_approval`, except
`role="human_cli"`, which is exempt from session matching. Legacy calls that
omit both `session_id` and `role` remain allowed (leaving `.kanban.json`
untouched when `stage` and `model` are also omitted), and checks rely on
supplied or hook-stamped metadata rather than cryptographic caller
authentication. Human operators can also approve, reject, or inspect the queue
directly from a terminal with `kanbanger approve`, `kanbanger reject`, and
`kanbanger list`.

## Quick start

**Claude Code marketplace option:** Install [uv/uvx](https://docs.astral.sh/uv/getting-started/installation/)
and Git on the host's `PATH` (Python 3.10+ must be available or downloadable by uv),
then install with one command in an interactive Claude Code **2.1.275+** session:

```text
/plugin install kanbanger --marketplace earlyprototype/early-prototype
```

Accept the normal marketplace confirmation and complete installation in the
plugin panel. For older versions, use the two-step fallback:

```text
/plugin marketplace add earlyprototype/early-prototype
/plugin install kanbanger@early-prototype
```

Complete installation in the panel, then ask for `setup_project()` in your project
and restart the session to load its guidance. No global Kanbanger installation is
required. See the [plugin guide](https://github.com/earlyprototype/early-prototype/blob/main/plugins/kanbanger/README.md)
for first use, migration and separate manual Cursor/Codex MCP routes. First launch
downloads the pinned server and dependencies.

**Using an existing Kanbanger plugin?** Ask your assistant to call
`setup_project()`. Plugin launchers should set `KANBANGER_INSTALL_MODE=plugin`
in the server environment; `setup_project(install_mode="plugin")` is an explicit
override. This creates the board and agent guidance without creating or changing
any `.mcp.json`. If tools disappear, re-enable the existing plugin and restart
the host session. No global Kanbanger executable is required for plugin setup.

The following steps describe a standalone installation.

```mermaid
graph LR
    A[Install once<br/>pipx] --> B[kanbanger init<br/>per project]
    B --> C[Restart the<br/>Claude session]
    C --> D[AI manages tasks]
    D --> E[Optional: sync<br/>to GitHub]

    style A fill:#4CAF50
    style B fill:#2196F3
    style D fill:#9C27B0
    style E fill:#4CAF50
```

### 1. Install kanbanger (once per machine)

```bash
pipx install kanbanger
```

Or install straight from git:

```bash
pipx install git+https://github.com/earlyprototype/kanbanger.git
```

Plain `pip install` and `uv tool install` work the same way. No git client? Install from the source zip:

```bash
pip install https://github.com/earlyprototype/kanbanger/archive/refs/heads/main.zip
```

This puts four commands on PATH: `kanbanger-mcp` (the MCP server), `kanbanger` (CLI), `kanban-sync`, and `kanban-doctor`. With pipx, run `pipx ensurepath` if the commands don't resolve. With `pip install --user` on Windows, make sure Python's user `Scripts` directory is on PATH (pip prints the exact path in a warning if it isn't).

### 2. Provision your project (once per project)

From your project's root directory:

```bash
kanbanger init
```

It scaffolds `_kanban.md` (an existing board is never clobbered), writes a `.mcp.json` that targets the global `kanbanger-mcp` command, and adds the agent touchpoint to `CLAUDE.md`. Idempotent — safe to re-run. (Equivalent: ask your AI to call the `setup_project` MCP tool.) See **[INSTALL.md](INSTALL.md)** for the full flow.

**Alternative — register once for every project:** instead of per-project `.mcp.json`, register the server at user scope with one command:

```bash
claude mcp add --scope user kanbanger -- kanbanger-mcp
```

Every Claude Code session then has the kanbanger tools; the server binds each project's own `_kanban.md` from the session's working directory. You can still run `kanbanger init` per project to scaffold the board and the `CLAUDE.md` touchpoint.

### 3. Restart the Claude session

`.mcp.json` is read at session start, so open a fresh session after init. On first contact, if the project has no board yet, the assistant tells you Kanbanger isn't set up here and **asks** whether to set it up — say yes and it provisions the canonical 5-column `_kanban.md` for you.

### 4. Use it

**With AI (MCP mode):**

```
You: "Add a task to implement user auth to TODO"
AI: [add_task] ✅ Task added

You: "I'm starting on auth"
AI: [move_task TODO → DOING] ✅ Moved

You: "Auth is finished"
AI: [propose_done] ✅ Moved to REVIEW — awaiting your approval

You: "Looks good — approve it"
AI: [approve_done] ✅ Done
```

**Manual mode (still works):**

```bash
# Edit _kanban.md in your editor, then:
kanban-sync _kanban.md --dry-run   # local CREATE/UPDATE/ARCHIVE plan; no credentials needed
kanban-sync _kanban.md             # sync to GitHub
```

## GitHub Projects V2 sync

Optional. Sync is currently **one-way** (markdown → GitHub Projects). Tasks become draft issues on the Project; tasks removed locally are archived (not deleted) on GitHub; sync state lives in a `.kanban.json` sidecar next to the board.

### One-time GitHub setup

**1. Create a GitHub Project (V2).** User-level (`github.com/users/<you>/projects`) or org-level both work.

**2. Link the Project to your repository.** On the repo: Projects tab → "Link a project". This is mandatory — kanbanger discovers projects through the repository's linked-projects list, so an unlinked project is invisible to sync even if you own it.

**3. One-time: set the project's Status options** to exactly `Backlog, Todo, InProgress, Review, Done` (rename GitHub's default 'In Progress'; add 'Backlog' and 'Review'). Automating this is tracked.

**4. Note the project number.** It's the `N` in the project URL (`github.com/users/<you>/projects/N`). Optional — when unset, the first project linked to the repo is used — but set it whenever more than one project is linked.

**5.** Create a ***Classic Personal Access Token***.

> **Click path (it's well hidden):** GitHub → your avatar → **Settings** → **Developer settings** (bottom of left sidebar) → **Personal access tokens** → **Tokens (classic)** → **Generate new token (classic)** → scopes: `repo` + `project`.

- Fine-grained tokens (`github_pat_…`) **do not work** — they cannot access the Projects V2 GraphQL API.
- OAuth tokens from `gh auth token` (`gho_…`) work, but are replaced whenever `gh auth login` runs again; `kanban-doctor` warns about them. Prefer a dedicated classic PAT for anything long-lived.

### Supplying the credentials

Three values: `GITHUB_TOKEN`, `GITHUB_REPO` (`owner/repo`), and (recommended) `GITHUB_PROJECT_NUMBER`. Where they go depends on the path:

**MCP path** (AI calls `sync_to_github`): put them in the project's gitignored `.claude/settings.local.json` `env` block — Claude Code injects it into the MCP server spawn. The project's `.mcp.json` carries only empty `${VAR:-}` placeholders; never paste real values there.

```json
{
  "env": {
    "GITHUB_TOKEN": "ghp_...",
    "GITHUB_REPO": "owner/repo",
    "GITHUB_PROJECT_NUMBER": "6"
  }
}
```

**CLI path** (`kanban-sync`): put them in a `.env` file in the project root. The `.env` deliberately **overrides** the shell environment, so a stale exported `GITHUB_REPO` from another project can't silently route your sync to the wrong board. On Windows, save `.env` as UTF-8 **without** BOM — see [INSTALL.md](INSTALL.md) for the details.

MCP preflight requires `GITHUB_TOKEN` and `GITHUB_REPO` in the server process
environment; a workspace `.env` alone is insufficient. After that check, the
sync CLI subprocess still loads `.env` and can override inherited values.

### First sync

1. Restart the Claude session so the MCP server picks up the new env values.
2. Ask your assistant to run a dry-run sync (`sync_to_github` with `dry_run`). It returns the local CREATE/UPDATE/ARCHIVE plan without credentials, network access, or a `.kanban.json` write. (`kanban-doctor` remains the manual/CI diagnostic.)
3. Real run: ask for a sync — `sync_to_github()` creates draft issues for new tasks, archives removed ones, and writes the `.kanban.json` state sidecar. (CLI: `kanban-sync _kanban.md`.)

## Commands

| Command | Purpose |
|---------|---------|
| `kanbanger init` | Provision a project (board + `.mcp.json` + touchpoint) |
| `kanbanger approve <title> [--project-dir DIR]` | Approve a REVIEW task to DONE from the terminal (`role="human_cli"`) |
| `kanbanger reject <title> --reason <reason> [--project-dir DIR]` | Reject a REVIEW task and create `Rework: <title>` in TODO |
| `kanbanger list [--column COL] [--verbose] [--project-dir DIR]` | List tasks from the terminal (filter by column or show provenance) |
| `kanban-doctor` | Preflight / diagnose a project's install and sync config |
| `kanban-doctor --local-only` | Assert a board is local-only (missing sync config skips, not fails) |
| `kanban-sync _kanban.md --dry-run` | Print the local CREATE/UPDATE/ARCHIVE plan (no GitHub configuration or network access) |
| `kanban-sync _kanban.md` | Sync to GitHub |
| `python -m kanbanger --help` | MCP server options |

**Or just ask your AI:** "Add task X to TODO", "Move task Y to DOING", "Sync to GitHub".

## MCP Tool Reference

Your AI assistant gets these **tools**:

| Tool | Purpose |
|------|---------|
| `setup_project(install_mode?)` | Provision this workspace; plugin mode reuses existing server wiring |
| `add_task(title, column, description?)` | Add a task |
| `move_task(title, from_column, to_column)` | Move a task between columns |
| `delete_task(title, column)` | Remove a task |
| `list_tasks(column?, verbose?)` | View tasks |
| `propose_done(title)` | Move AI-completed work to REVIEW |
| `approve_done(title)` | Approve a REVIEW task to DONE (human decision) |
| `reject_review(title, reason)` | Send a REVIEW task back with feedback |
| `doctor(network?)` | Health-check the workspace binding, board file, and sync config |
| `sync_to_github(dry_run?)` | Preview locally with `dry_run`; otherwise sync to GitHub |
| `convert_task_to_issue(title)` | Permanently convert one tracked draft to an Issue in `GITHUB_REPO`. Use the exact title from `get_sync_status()`. Returns the Issue number and URL. |
| `get_sync_status()` | Check sync state |

`add_task`, `move_task`, `propose_done`, `approve_done`, and `reject_review` also accept optional `session_id`, `role`, `stage`, and `model` fields (all defaulting to `None`). When provided, provenance is persisted atomically in `.kanban.json` (`assigned_session`, `role`, `stage`, `model`, `updated_at`, `proposed_by`, `approved_by`, `rejected_by`) and surfaced by `list_tasks(verbose=True)`. Only `role` and `session_id` participate in reviewer checks (`stage` and `model` record provenance only); calls that omit all provenance fields keep the standard board and sync behavior unchanged.

These **resources** (always visible):

- `kanban://current-board` — live board state
- `kanban://stats` — task counts
- `kanban://sync-status` — GitHub sync info
- `kanban://config` — effective server configuration

And these **prompts**:

- `kanban_awareness` — reminds AI about the board
- `task_planning` — helps break down goals
- `daily_standup` — morning review
- `review_gate_etiquette` — how to use the REVIEW gate
- `github_sync_check` — sync reminders

## Configuration reference

### `.mcp.json` (written by provisioning)

`kanbanger init` (or `setup_project` in standalone mode) writes a `.mcp.json` in your project root that targets the single global install. Plugin mode leaves this file untouched:

```json
{
  "mcpServers": {
    "kanbanger": {
      "command": "kanbanger-mcp",
      "args": [],
      "env": {
        "KANBANGER_WORKSPACE": "${KANBANGER_WORKSPACE:-/abs/path/to/project}",
        "GITHUB_TOKEN": "${GITHUB_TOKEN:-}",
        "GITHUB_REPO": "${GITHUB_REPO:-}",
        "GITHUB_PROJECT_NUMBER": "${GITHUB_PROJECT_NUMBER:-}"
      }
    }
  }
}
```

`${VAR:-default}` is Claude Code's substitution syntax (not Cursor's `${env:VAR}`). The GitHub slots are empty placeholders by design — supply real values per the [credentials section](#supplying-the-credentials) above.

### Environment variables

| Variable | Purpose |
|----------|---------|
| `KANBANGER_WORKSPACE` | Directory containing `_kanban.md` (defaults to the resolved project dir) |
| `GITHUB_TOKEN` | Classic PAT with `repo` + `project` scopes |
| `GITHUB_REPO` | `owner/repo` the Project is linked to |
| `GITHUB_PROJECT_NUMBER` | Project number from the project URL (optional; first linked project used when unset) |
| `KANBANGER_SYNC_TIMEOUT_SEC` | Timeout for the `sync_to_github` tool's sync run (default 60) |

### `.kanban.json` (sync state sidecar)

Created next to the board on first real sync. It pairs local task titles with their GitHub item ids so re-syncs update instead of duplicate. It's machine-state, not content — provisioning already adds it to `.gitignore`. If it's deleted, the next sync re-creates state (and can duplicate items already on the Project), so leave it alone.

Overlapping syncs for the same board take turns. Each reads the board and its saved bindings under the board lock.
Boards in separate directories can sync at the same time.

Before creating a card, sync saves a `pending_create` record in `.kanban.json` and includes its unique token in a comment in the draft body. If the response is lost or the binding cannot be saved, the next sync looks for that comment in the recorded Project. A single match restores the item ID. Sync saves the ID before setting the status, so a failed status update retries against the same card.

Sync restores the previous sidecar and its modification time when connection setup fails, including TLS certificate verification failures. It also restores the sidecar for HTTP 401, 403, or 429 and for an explicit GraphQL rate limit or permission denial that prevented CREATE. If no sidecar existed, sync removes the one it just wrote. Retry after the connection, access, or rate limit issue clears. A partial mutation result keeps the create pending for reconciliation.

While a create is pending, the pre-commit hook blocks the commit and `kanban://sync-status` reports `synced: false`. If recovery finds zero or multiple matches, sync stops. Inspect the draft bodies in the recorded Project. If the intended card exists, restore the reported comment on that card alone and rerun sync. If you have confirmed that the create never took effect, stop the hooks, remove only `pending_create` from `.kanban.json`, and rerun sync.

### The board-id marker

Provisioning inserts one comment under the board's title:

```markdown
<!-- kanbanger:board-id: 3f2a… -->
```

It is the board's stable identity — sync and the server use it to make sure they're talking to the right board. Don't delete it. It's the only change ever made to a pre-existing board; every other byte is preserved.

## Multiple projects

One global install serves every project; each project keeps its own board and config:

```
ProjectA/
├── .mcp.json                     # Targets the global kanbanger-mcp
├── _kanban.md                    # ProjectA's own board
└── .claude/settings.local.json   # GitHub creds (gitignored)

ProjectB/
├── .mcp.json
├── _kanban.md
└── .claude/settings.local.json
```

Run `kanbanger init` once per project — each server spawn is scoped to its project's workspace, so boards never mix.

## Git hooks (optional enforcement)

Want to ensure the board is always synced? Install the git hooks:

```bash
bash git-hooks/install-hooks.sh
```

- **Pre-commit**: checks the board is synced before commit
- **Post-commit**: auto-syncs after commit

The hooks are bash scripts; on Windows, Git runs them via Git Bash (bundled with Git for Windows). See [git-hooks/README.md](git-hooks/README.md).

## Troubleshooting

**Run `kanban-doctor` first.** It checks the install, the board, the credentials, and Projects V2 access, and prints a specific fix for each failure. It also reports:

- the **binding line** — which workspace, board file, and board key a server launched here would use;
- **config sources** — where each GitHub value came from (shell env / workspace `.env` / not set), and whether the ambient environment disagrees with what the project's `.mcp.json` would supply;
- **local-only mode** — a healthy board with no GitHub sync configured is a fully supported state: the sync checks skip instead of fail and the doctor exits 0. Pass `--local-only` to assert it explicitly.

### MCP tools not showing

**Fresh machine?** The project's `.mcp.json` targets the global `kanbanger-mcp` command — if kanbanger isn't installed on this machine, the server can't spawn. Install once (`pipx install git+https://github.com/earlyprototype/kanbanger.git`) and restart. Then:

1. **Check the config exists:** `ls .mcp.json`
2. **Check the global command resolves:** `kanbanger-mcp --help`
3. **Restart Claude Code** — required after any `.mcp.json` change.
4. **Run the doctor** — `kanban-doctor` reports common install problems.

### Sync failures

1. **Run `kanban-doctor`** — it validates the token, repo, and Project in one pass.
2. **Check the Project setup:** is the Project linked to the repo, and does its Status field have exactly `Backlog, Todo, InProgress, Review, Done`? (See [GitHub Projects V2 sync](#github-projects-v2-sync).)

### Wrong workspace

If the MCP server can't find `_kanban.md`:

1. **Use the project-local config** — `.mcp.json` in the project root (not global)
2. **Check the workspace** — did Claude Code open the correct folder?
3. **Restart Claude Code** — reloads configuration

## FAQ

**Q: Can I use the CLI without MCP?**
A: Yes — `kanban-sync _kanban.md` works standalone.

**Q: Does this work with MCP clients other than Claude Code?**
A: Any MCP client that can launch a stdio server can run `kanbanger-mcp`. The generated `.mcp.json` uses Claude Code's `${VAR:-}` env-placeholder syntax — adapt the config format for other clients.

**Q: What if I already use GitHub Projects?**
A: Sync is currently one-way (markdown → GitHub Projects). Your Project becomes a view of your markdown; remote-side edits are not pulled back.

**Q: Can I use multiple GitHub Projects?**
A: Yes — one project per workspace, each configured independently.

**Q: Is PyPI available?**
A: Yes — `pipx install kanbanger` (or plain `pip install kanbanger`).

## Documentation

- **[INSTALL.md](INSTALL.md)** — install once + provision per project (the authoritative setup guide)
- **[Setup flow diagram](docs/setup-flow.md)** — visual guide
- **[LLM guidance](LLM_GUIDANCE.md)** — MCP-first rules for AI agents (use the tools, never hand-edit)
- **[Contributing](CONTRIBUTING.md)** — how to contribute

## License

MIT — see [LICENSE](LICENSE)

---

**Made with ❤️ for developers who want AI-assisted task management without leaving their editor.**

