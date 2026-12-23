# Notion Agents

**English** | [简体中文](README.zh-CN.md)

Assign an issue in Notion to **Codex**, **Claude Code**, **agy**, or **pi**. A worker on your Mac or Linux machine runs the agent in the project's local directory, posts the full answer on the issue, and moves the card to review. You can continue the session or ask another agent for a second opinion in the comments.

![Notion task table with expanded sub-issues, agent assignments, progress bars, and review results](docs/images/all-tasks.png)

<details>
<summary>View the same tasks on a Kanban board</summary>

![Notion Kanban board with tasks grouped by status from To do to Done](docs/images/kanban-board.png)

</details>

The worker uses Python 3.11+ and the standard library. It polls the Notion API every 30 seconds by default. Each agent uses its own local CLI, login, and permissions.

### Use the scheduler's Notion connection from any project

Install the small `ntn-agent` wrapper once, then point it at the worker's runtime config. Scheduler-launched agents receive this path automatically; manually opened agents can use it from any project directory. The wrapper injects the configured token only into the native `ntn` process and keeps personal `ntn` login state untouched.

```sh
pipx install /path/to/notion-agent-server
# ensure ~/.local/bin is on PATH, then:
export NOTION_AGENT_CONFIG=/path/to/notion-agent-server/config.toml
ntn-agent api /v1/users/me
```

If `pipx` is unavailable, use an isolated venv instead of system `pip`:

```sh
python3 -m venv ~/.local/share/notion-agent-venv
~/.local/share/notion-agent-venv/bin/python -m pip install /path/to/notion-agent-server
ln -sf ~/.local/share/notion-agent-venv/bin/ntn-agent ~/.local/bin/ntn-agent
```

The default config fallback is `~/.config/notion-agent/config.toml`.
Install the native `ntn` CLI on `PATH`. `ntn-agent` supports board and document operations via `api`, `pages`, `datasources`, and `files`. It uses the worker's `env_file` (default `.env`) or configured `token_file`, ignoring tokens in the calling shell. If neither file supplies a token, it fails instead of using a personal login. The worker itself still checks its environment first.

The [Notion board skill](skills/notion-board/SKILL.md) shows agents how to find issues, create drafts, dispatch work, and follow up using Notion tools or `ntn-agent`. Link the `skills/notion-board` folder into your agent’s skills directory to use it outside this repository.

## Quick start

### 1. Configure the worker

Install and sign in to the agent CLIs you plan to use. From the repository root, run the following commands once per machine.

```sh
python3 -m notion_agent init
python3 -m notion_agent machine macbook
```

`init` creates `config.toml`. The machine ID defaults to the hostname. Give each worker a unique ID and check the absolute paths of the configured CLIs. See [config.example.toml](config.example.toml) for available settings.

### 2. Connect your Notion workspace

1. Create a task board and a projects database using [the board schema](notion/board.json). The worker looks up the **Chinese property names and option values** shown in that file. The English labels in this guide explain what they mean.
2. Create an [internal Notion integration](https://www.notion.so/profile/integrations) in the same workspace. Enable reading, updating, and inserting content, plus reading and inserting comments. Under **Connections**, give it access to both databases and any optional pages or databases you configure.
3. In `config.toml`, set `data_source_id` to the task board's data source ID and `projects_data_source_id` to the projects data source ID. Replace the placeholder IDs with your own.
4. Create a local `.env` beside `config.toml` using [.env.example](.env.example) as a guide. Keep the file private with `chmod 600 .env`.

```dotenv
NOTION_TOKEN=your_integration_token
```

The worker reads the token from the environment, then `.env`, then the legacy `token_file` if configured. Set `env_file` to change the path. The parser accepts single-line assignments, quotes, comments, and an optional `export` prefix. It treats shell expressions as literal text. Git ignores `.env`, and the worker keeps its contents out of the agent's environment.

### 3. Add a project

Add a row to `Agent 项目配置` (project settings).

| Notion property | Example | Meaning |
| --- | --- | --- |
| 项目 | Atlas API | Project name |
| 执行机器 | macbook | Must match this worker's `machine_id` |
| 本机目录 | `/absolute/path/to/repo` | Existing directory on that machine |
| Worktree (optional) | `✓` / unchecked | Checkbox; when checked, each new card forces a built-in Git worktree; when unchecked, `.notion-agent.toml` or `direct` applies |

On each task, select one project using the `项目` relation. The worker uses the linked page ID, so renames and duplicate project names are safe. It reads the machine, working directory, optional `Worktree` mode, and instructions from that page. If the projects database becomes unavailable, the worker pauses new claims until it can read the routing information again. Toggling `Worktree` takes effect on the next poll without restarting the worker.

For older boards with project and machine dropdowns, leave `projects_data_source_id` empty and configure local paths under `[projects]` or use the CLI. Only these boards need `register` to sync dropdown options.

```sh
python3 -m notion_agent project research /absolute/path/to/materials
python3 -m notion_agent project app /absolute/path/to/repo
python3 -m notion_agent register
```

### 4. Check the setup and start polling

```sh
python3 -m notion_agent doctor
python3 -m notion_agent dry-run
python3 -m notion_agent run
```

| Command | What it does |
| --- | --- |
| `doctor` | Checks the configured CLI paths, Notion credentials, board schema, and project routing. Use a real task to verify logins, skills, MCP tools, and memory. |
| `dry-run` | Initializes local SQLite state and lists candidates and rejection reasons. Remote access is read-only. |
| `once` | Recovers pending deliveries, runs at most one eligible task, and exits when it finishes. Use this for a real test before installing a service. |
| `run` | Polls continuously and runs independent projects in parallel. |

Restart the service after changing the token, machine ID, state directory, task data source, or parent property.

## Dispatch a task

Write the request and acceptance criteria in the body of a new card. Set the following properties, then change the status to `待办`.

| Property | Value |
| --- | --- |
| 任务 · Title | A short description of the work |
| 项目 · Project | One linked project |
| 执行人 · Assignee | `Codex`, `Claude Code`, `agy`, or `pi` |
| 类型 · Type | Any nonempty option from the board. Project plugins can route tasks by type. |
| 状态 · Status | `草稿` (draft) while writing, then `待办` (to do) |

The worker moves the card to `执行中` (in progress) when it claims the task. The full Markdown answer appears in a collapsible entry under `对话记录` (conversation history). Each entry shows the author, time, and turn. Follow-up comments appear in gray. The worker skips its own conversation section when reading the task body.

- **Ready for review** · `待我验收` means the CLI exited successfully, its protocol reported success, and the agent's final JSON says the acceptance criteria were met. Check the result yourself and move the card to `完成` (done).
- **Needs attention** · `需处理` covers failed runs, unmet criteria, missing input, and detected permission denials from Claude Code or agy.
- **Back to draft** · A to-do card that fails validation (including a locked or missing prior session for the target agent, or a changed workspace binding) returns to `草稿`. Read `运行摘要` (run summary), fix the issue, and set it to `待办` again. The worker skips cards and project settings being edited, and retries temporary network failures.

Moving a card to `待办` dispatches to the card's **current effective assignee** (including inherited values on sub-items), equivalent to mentioning that agent. No agent is permanently locked as the issue's sole owner: each agent holds its own independent local session on the card. First participation creates a session; moving the card back to `待办` (with the same assignee or after switching assignees) or mentioning the agent reuses that agent's existing session with a new run ID, updated task content, intervening deliveries, and visible comments (including unmentioned supplements), while preserving workspace binding, locked-session protection, terminal-state checks, and per-card serialization.

For manual work, select `None` or a human assignee. You can leave the assignee blank on a card without an inherited value. `None` and human assignees are never auto-dispatched on `待办`, while explicit comment mentions still work. Comment `@` mentions only target the current turn and do not change the card's default assignee. Older boards can use `执行 Agent` for the assignee.

### Projects, instructions, and sub-items

Both code and research tasks run directly in the configured directory by default, including directories with uncommitted changes and non-Git projects. The scheduler uses the current checkout unless per-project Git worktrees are enabled. Authorize commits, pushes, and merges explicitly in the current request.

Each agent on an issue starts its own session. At session start the worker reads the optional workspace guide (`agent_guide_page_id`), the project page body, and any instructions supplied by the Harness. Together they can contain up to 64,000 UTF-8 bytes. The worker saves them alongside the progress and result protocol in the first run directory. Codex receives developer instructions, Claude Code an appended system prompt, agy a prefix to its first message, and pi an `--append-system-prompt` file (re-passed on resume because pi diffs system prompt sections across turns).

After the first successful turn, follow-ups resume the same session without resending those instructions. If startup failed after the CLI allocated a session ID, the worker sends the instructions again on recovery. Edits to them affect new sessions. The worker still checks routing and permissions on each run. For a change that must apply immediately, put it in the current assignment.

Enable Notion sub-items on the board to use parent tasks. Run `doctor` to check the detected parent property. For a custom name, set `parent_property` to the property that links a child to its parent.

- A child inherits each missing project, assignee, or type from the nearest ancestor with a value. Set the assignee to `None` to handle a child yourself.
- Each new run and follow-up receives the direct parent's current title, body, and link. More distant ancestors supply configuration only.
- Each child has its own status, comments, delegation settings, and review. Give it a body and move it to `待办`, or dispatch it by comment. Closing the parent leaves its children independent.

### Per-project Git worktrees

To run multiple cards concurrently on the same Git repository, point `本机目录` to the Git repository root and ensure `git` is available on `PATH`. Add the optional `Worktree` checkbox property to `Agent 项目配置` (see [the board schema](notion/board.json)):

- **Toggle directly in Notion**: When the `Worktree` column exists in `Agent 项目配置`, checking it forces each newly claimed card into its own built-in Git worktree so different cards on the same project can run in parallel. Leaving it unchecked falls back to `<project-root>/.notion-agent.toml`, or runs new cards serially in the project directory when unconfigured. No file in the repository and no worker restart are required; changes apply on the next poll.
- **Precedence and `.notion-agent.toml` fallback**: On a card's first claim, the workspace mode is resolved in this order:
  1. **`Worktree` checked in Notion**: Forces built-in `worktree`, overriding `provider = "direct"` in `<project-root>/.notion-agent.toml`.
  2. **`Worktree` unchecked, column absent, or local `[projects]` in `config.toml`**: Reads `workspace.provider` from `<project-root>/.notion-agent.toml` (so an unchecked box preserves a repository's `provider = "worktree"` setting):

```toml
[workspace]
provider = "worktree"
```

  3. **No `.notion-agent.toml` or unset `workspace.provider`**: Defaults to `direct` mode. Invalid configurations (such as a non-checkbox `Worktree` column, malformed `.notion-agent.toml`, or an unsupported `workspace.provider`) still fail validation cleanly.
- **Worktree lifecycle**: After the claim is confirmed in Notion, the worker creates one branch and directory per card from the repository's current committed `HEAD`, named `notion-agent/<card-key>` and `<state_dir>/worktrees/<card-key>`. Uncommitted changes, untracked files (such as `.env`), and local dependencies from the main checkout are not copied automatically. The run summary shows the branch, and `对话记录` records the worktree path and base commit. Worktrees and branches are kept after delivery (including after moving the card to `完成`); keep them if you plan to continue the session or run `explain`.
- **First-claim binding and safety**: Toggling `Worktree` or changing `.notion-agent.toml` only affects cards being claimed for the first time (or retrying after a prelaunch failure before any worktree or session was created). Existing cards keep their first-bound directory and mode across follow-up comments, multi-agent mentions, automatic handoffs, and worker restarts. Path, symlink, and branch verification remain enforced: changing a card's project or `本机目录`, moving/deleting a bound worktree, or switching its branch stops the turn for review. The same card always runs serially; different cards check mutual exclusion by actual execution directory (by Git worktree root via `git rev-parse --show-toplevel`, so the main checkout and an independent worktree—including a not-yet-created built-in worktree—can run concurrently, while cards sharing the same Git worktree serialize). Parallel runs only isolate working directories: cross-repository operations (such as merging a worktree branch into the main checkout, updating submodules, or modifying shared `.git` state or files outside the task's checkout) and external resources (ports, databases, build caches) can still interfere with each other.
- **Migrating existing `.notion-agent.toml` worktree projects**: Adding a new `Worktree` checkbox column in Notion initializes existing rows to unchecked (`false`), which does **not** override `.notion-agent.toml`—projects with `provider = "worktree"` keep using worktrees without interruption. Run `python3 -m notion_agent doctor` to confirm the column type is `checkbox`. To move control into Notion, check `Worktree` on those projects and remove `.notion-agent.toml` once all machines run the updated worker. To switch a repository configured with `provider = "worktree"` back to direct mode, keep `Worktree` unchecked in Notion and update or remove `workspace.provider` in `.notion-agent.toml`.

### Images and other content

The worker reads text, lists, nested blocks, code, tables, quotes, and links. It passes links through as references. Unsupported blocks such as attachments, subpages, synced blocks, embedded databases, and externally hosted images block dispatch. The run summary identifies the problem.

Upload PNG or JPEG images directly to the task or its direct parent. The worker preserves order and captions. It caches images by SHA-256 under `<state_dir>/image-cache/` and maps block IDs and edit times to cached files in SQLite. Identical images share a file. The `image_cache_days` setting defaults to 30 days since last use. Cleanup skips images used by active runs.

Image tasks require the live protocol. Codex uses App Server `localImage`, Claude Code uses `stream-json` image blocks, agy uses ACP `session/prompt` after an image capability check, and pi uses RPC `prompt.images` (checking `model.input` from `get_state`). Download, validation, or capability errors appear on the card.

## Continue a conversation

Type a plain-text mention in a page-level comment or an open discussion on the card. Mentions are case-insensitive. Both `@claude` and `@Claude Code` work.

```text
@codex Add a regression test for the pagination bug.
@claude Review the current changes and check the edge cases.
@agy Compare the updated behavior with the original requirements.
@pi Check the test coverage and summarize any gaps.
```

Post each request as a separate comment for a back-and-forth review. Comment `@` mentions only choose the agent for that turn and do not change the card's default assignee. Each agent independently holds and resumes its own local session on the card—whether triggered by `@` or by setting the card to `待办` after keeping or switching the assignee—and every turn generates a new run ID and updates the status, run summary, and latest run ID. Both follow-up mentions and `待办` runs include changes to the task body or direct parent, up to 48,000 characters of intervening deliveries, and up to 24,000 characters of new or edited visible comments (including unmentioned supplement comments; comment triggers include visible comments through the triggering comment, and the current instruction is preserved in full).

For example: Codex takes the first `待办` turn → you comment `@claude review the changes` (Claude starts its own session while the assignee stays Codex) → moving the card back to `待办` resumes Codex's session → changing the assignee to `Claude Code` and setting `待办` resumes Claude's session → switching back to `Codex` still resumes Codex's session.

Comments can dispatch work in open statuses (`草稿`, `待办`, `执行中`, `待我验收`, and `需处理`). Cards in `完成` (done) or `放弃` (abandoned) skip comment scanning, ignore `@` mentions, and keep their status unchanged. The worker rechecks the card's latest status before claiming so a task closed right after a scan is not picked up. Comments can supply the request when the task body is empty. The worker still checks the title, project, directory, task type, and target CLI. Keep the discussion open until the worker picks it up. The worker polls [page-level comments](https://developers.notion.com/guides/data-apis/working-with-comments) and skips inline block discussions.

### Scheduling and duplicate prevention

- Each poll processes comments before to-do cards from the same query. When both `待办` and a comment `@` trigger for the same card, comments take precedence and the card is not dispatched twice (and any fresh `@` comment for the same target agent arriving in the narrow window before a `待办` claim is included in that run and marked triggered so the next poll will not replay it). The same card always runs serially. Different cards check mutual exclusion by their actual execution directory, and non-Git projects do not require Git:
  - When both sides belong to Git working trees (including newly planned, not-yet-created built-in worktrees), the worker compares `git rev-parse --show-toplevel`: cards in the same Git worktree serialize (including different ordinary subdirectories), while cards in different Git worktrees can run concurrently—such as different worktrees of the same repository, the main checkout alongside an independent worktree, or a parent repository alongside an initialized submodule or ordinary nested repository.
  - When either side cannot determine a Git working tree, the worker falls back to checking overlap of the actual execution directories: identical or parent/child directories serialize (preserving symlink and path-alias detection), while independent directories can run concurrently.
  - Waiting cards retain their status. Note that concurrency only guards the working tree / directory boundary; cross-repository operations (such as merging into the main checkout, running `git submodule update`, touching shared `.git` metadata or files outside the execution directory) and shared external resources (ports, databases, caches) can still affect each other.
- Mention several agents to queue them in order. Each agent runs once per comment. Consecutive pending comments for the same agent on a card can be combined into one turn, with a separate receipt for each comment.
- SQLite stores receipts by comment ID and agent. Once a comment has triggered an agent, use a new comment for another request. Bot-authored `@` comments posted through the Notion API also dispatch work and live steers. The worker filters its own posted comments by recorded comment ID, including replies attributed to a personal token.
- The first initialization sets a cutoff for historical comments. The worker picks up later comments posted while it was offline. It skips comment scans on `完成` and `放弃` cards during both `run` and `once`, and records a per-card cutoff when a previously closed card is reopened so new `@` instructions work without replaying older `@` mentions from the closed period. Parent and child cards still schedule independently based on their own statuses.
- Because the worker relies on polling without a Notion status-history API, four boundaries apply: (1) if a card is closed, commented on, and reopened between two polls or while the worker is offline, the worker never observes the closed state and treats the mention as normal; (2) Notion truncates comment `created_time` and page `last_edited_time` to whole minutes, so an `@` posted while closed and a reopen within the same clock minute cannot be distinguished from an immediate post-reopen `@`; (3) if the worker is offline when a card is reopened, commented on, and edited again before the first scan after recovery, `last_edited_time` moves past that comment and it will be conservatively skipped (post a new comment to trigger); and (4) Notion page updates have no compare-and-swap check, so a manual close during the brief window between the final pre-claim check and the status write to `执行中` can still race with the write (a close immediately after the write is caught before launching the CLI).
- A rejected comment gets one notice per reason. The worker retries after configuration issues are fixed. Check the original session and working directory when a launch is uncertain, local records are missing, or routing has changed.

### Steer an active agent

While `run` is active, add a new comment on the same card mentioning the running agent with the extra instruction. The worker checks active cards every `poll_seconds`. A short turn can finish before the next poll. Mentioning a different agent queues a separate turn.

The reply tells you whether the instruction reached the active turn, will resume the session, was handled by a subsequent input, or has an uncertain outcome. If delivery is uncertain, check the result before sending a new comment. Completed tool actions remain in effect.

The worker records the initial open comment IDs to distinguish new comments within the same minute. If that read fails, its timestamp fallback can miss same-minute comments. After a prelaunch failure, the worker can resume a confirmed earlier session for the same card, agent, and directory.

Set `live_steer = false` on an agent to use one-shot CLI execution. The `once` command skips live comment polling. Codex App Server accepts `--sandbox`, `--model`, `-c`, feature flags, and `--strict-config`. Check any other `exec` arguments before switching.

### Delegate to another agent

Automatic delegation is enabled by default. The agent puts the handoff on the last visible line, immediately before its final acceptance JSON.

```text
@claude Review the routing changes and ask me to fix any issues.
```

Claude can end its reply with `@codex Fix the issues above` to resume the original Codex session. Quoted examples are ignored. The worker labels automatic turns `自动派单` or `自动续跑`.

The default `single` workflow enables handoffs on open cards without a fixed turn limit, and do not require a per-card delegation checkbox (any legacy `禁用 Agent 转派` or `允许 Agent 转派` property on older boards is ignored). Manual and external bot mentions remain available on open cards.

### Project workflows (experimental)

Select `Harness` on the Notion project. Leave it blank for `single`, choose [review](notion_agent/harnesses/review.py) for agy development and Codex review, or [scaffold](notion_agent/harnesses/scaffold.py) for a human checkpoint before implementation. A trusted project file at `.notion-agent/harness.py` overrides these choices. Select `关闭` to disable both workflows and automatic handoffs. Review the script before running `python3 -m notion_agent trust-harness /path/to/project` on the worker. Optionally add the rich-text column `流程阶段` to the task board to display the current workflow stage without overwriting progress summaries or assignee, while the issue body maintains an independent `流程历史` toggle section (boards without `流程阶段` and `single`/`关闭` remain compatible). [Event API and examples (Chinese)](examples/harness/README.md).

## Agent settings

### Enable agy

Sign in to agy as the user who runs the service. Add its absolute CLI path on each machine where you want to use it. The proxy and permission sections are optional.

```toml
[agents.agy]
command = "/Users/your-user/.local/bin/agy"
enabled = true

# [agents.agy.proxy_env]
# HTTPS_PROXY = "socks5://127.0.0.1:7890"

# Option 1: Open agy permissions (do not combine with ask/deny rules):
# [agents.agy.permissions]
# profile = "full_access"
#
# Option 2: Keep sandboxed workspace_write (default) with fine-grained rules:
# [agents.agy.permissions]
# profile = "workspace_write"
# deny = ["command(git push)"]
# ask = ["command(npm publish)"]
```

`proxy_env` accepts `HTTP_PROXY`, `HTTPS_PROXY`, `ALL_PROXY`, `NO_PROXY`, and their lowercase forms. These settings apply only to the agy subprocess. Set `acp_model` under `[agents.agy]` to select an authorized model.

Permission intent is configured via optional global `[permissions]` and per-agent `[agents.<name>.permissions]` tables, resolved once at claim time, and stored in each run snapshot (active runs keep their snapshot; subsequent follow-up turns resolve from the current config into the new run snapshot):

- **Per-agent capability boundaries** (unsupported combinations fail fast during config load and `doctor`):
  - **Codex**: `read_only`, `workspace_write`, `full_access`, or `custom`. Unified profiles explicitly pass both sandbox mode and `-c approval_policy="never"` on both `exec` (one-shot) and `app-server` (live). Omitted (`legacy_args`) and `custom` preserve user `args` and report `tool_approval = "unmanaged"` rather than falsely claiming `deny`.
  - **Claude Code**: `full_access` or `custom` (omitted preserves legacy `args`; `dontAsk`/`plan` are not aliased as sandboxed profiles).
  - **agy**: `workspace_write` (default) or `full_access`. `workspace_write` uses `--sandbox`, `auto` mode, and workspace-only settings, and supports `allow`/`ask`/`deny` rule lists. `full_access` uses `--dangerously-skip-permissions`, disables the terminal sandbox, enables non-workspace access, sets `toolPermission = "always-proceed"`, and skips switching to `auto` mode. Combining `full_access` with `ask`/`deny` rules is rejected until rule precedence under `--dangerously-skip-permissions` is verified end-to-end.
  - **pi**: `full_access` or `custom` (omitted preserves legacy `args`; pi runs tools directly with the current OS user permissions without a built-in sandbox, so `workspace_write` and `read_only` are rejected).
- **Consistent sandbox & approval boundaries across execution paths**: `tool_approval` is modeled separately from `profile` and validated so unsupported or path-inconsistent combinations fail fast before launch:
  - **Codex**: unified profiles support only `tool_approval = "deny"` (`exec` and `app-server` both enforce `-c approval_policy="never"`, and live callbacks decline stray requests); `legacy_args`/`custom` report `unmanaged` and reject explicit `tool_approval`.
  - **Claude Code**: `not_applicable` (no protocol approval callbacks).
  - **agy**: `workspace_write` allows only `tool_approval = "deny"`; `full_access` allows only `tool_approval = "auto_approve"` (because `--dangerously-skip-permissions` and `always-proceed` auto-approve inside the CLI, so `tool_approval = "deny"` cannot be reliably enforced and is rejected).
  - **pi**: `not_applicable` (no protocol tool-approval callback; interactive extension UI dialogs `select`/`confirm`/`input`/`editor` are automatically cancelled in unattended mode and logged as `notion_permission` audit entries).
  - Interactive user input (`requestUserInput`), MCP `elicitation`, dynamic permission grants (`item/permissions/requestApproval`), and unrecognized requests are always declined/rejected and logged as `notion_permission` audit entries in `events.jsonl`.
- **Legacy `args` compatibility**: existing Codex and Claude Code `args` remain unchanged unless a unified `profile` is configured, in which case conflicting or boundary-expanding flags (including short attached forms like `-sdanger-full-access`, `-a`, `-p`, `-c sandbox_mode=...`, `--add-dir`, `--cd`/`-C`, and `--worktree`/`-w`) raise a clear error; use `profile = "custom"` to keep custom `args` or extra directories.
- **Diagnostics**: `doctor` prints each agent's configured intent, source, and generated permission arguments; effective runtime permissions still depend on local CLI versions and external CLI configuration. See the [ACP guide](https://antigravity.google/docs/ide/extensions/acp/), [headless CLI guide](https://antigravity.google/docs/cli/headless/), and [permission rules](https://antigravity.google/docs/permissions/).

Run `doctor`, add `agy` to the board's assignee options and the optional execution log's `Agent` options, then use a test card to check both initial dispatch and an `@agy` follow-up.

### Enable pi

Configure `pi` on machines where the CLI is installed and authenticated. The worker always drives `pi` through `pi --mode rpc`, inherits the local machine's default model, extensions, and credentials (without hardcoding a model or switching accounts), and adds `--offline` and `--no-approve` by default unless overridden.

```toml
[agents.pi]
command = "/Users/your-user/.local/bin/pi"
enabled = true
# args = []

# If global [permissions] uses workspace_write/read_only, override pi explicitly:
# [agents.pi.permissions]
# profile = "full_access"
```

- Do not pass `--mode`, `--print`, `-p`, `--session`, `--session-id`, `--continue`, `-c`, `--resume`, `-r`, `--no-session`, or `--fork` in `[agents.pi].args`; the worker manages RPC mode and session files directly.
- Follow-ups verify that the recorded `session_file` still exists before spawning, resume via `--session <session_file>`, verify `sessionId` and `messageCount > 0` via `get_state`, re-attach `--append-system-prompt`, and check for session drift before exit.
- Running supplements use `prompt` with `streamingBehavior = "steer"` (converting smoothly to a new turn if the primary turn just settled), cancel interactive `extension_ui_request` dialogs, and guard leading `/` inputs so user text is not consumed as a slash command.
- Run `doctor`, add `pi` to the board's assignee options (and the optional execution log's `Agent` options), then test initial dispatch and `@pi` follow-up.

### Disable memory for one issue

Add the optional `禁用记忆` checkbox to your board. The worker reads it when starting a new process for a task, follow-up, or handoff. Existing session history stays visible when resuming a conversation.

Configure `disable_memory_args` per agent in each machine's `config.toml`. Normal tasks use `args`. When `禁用记忆` is checked, the worker appends `disable_memory_args` in order after `args` without hardcoding CLI switches or guessing MCP server names. Configure `disable_memory_args` on agents that have memory plugins installed on that machine; agents without `disable_memory_args` are treated as having no memory configured and run normally without extra flags (use `doctor` to verify each agent's configuration).

```toml
[agents.Codex]
args = ["--sandbox", "workspace-write"]
# Add "-c", "mcp_servers.<name>.enabled=false" only for standalone MCP servers registered on this machine.
disable_memory_args = ["--disable", "plugins", "--disable", "hooks", "--disable", "memories"]

[agents."Claude Code"]
args = ["--permission-mode", "dontAsk"]
disable_memory_args = ["--safe-mode"]
```

| Agent | Behavior when checked |
| --- | --- |
| Codex | Appends `agents.Codex.disable_memory_args` in order. Use `codex --disable plugins mcp list` under the service account to check whether standalone memory MCP servers exist on this machine; plugin-provided MCP servers stop when `--disable plugins` is set. Passing `mcp_servers.<name>.enabled=false` for an unregistered server makes Codex exit with `invalid transport`. |
| Claude Code | Appends `agents."Claude Code".disable_memory_args` in order (typically `["--safe-mode"]`, which also disables custom plugins, hooks, MCP, skills, and `CLAUDE.md` while keeping local terminal permissions). |
| agy | `disable_memory_args` is not accepted under `[agents.agy]`; when unconfigured, agy is treated as having no memory configured and runs normally on cards with `禁用记忆` checked (direct assignment, `@agy` comments, and handoffs). |

**Migrating from `memory_mcp_servers`**: The dedicated `memory_mcp_servers` key has been removed and `config.toml` loading fails with a migration hint if it is still present. Remove `memory_mcp_servers` from `[agents.Codex]` and configure `disable_memory_args` explicitly:

- If memory is provided only through plugins/hooks (no standalone memory MCP in `codex --disable plugins mcp list`): set `disable_memory_args = ["--disable", "plugins", "--disable", "hooks", "--disable", "memories"]`.
- If standalone memory MCP servers (for example `hindsight`) are registered in the machine's Codex config: append `"-c", "mcp_servers.hindsight.enabled=false"` to the same `disable_memory_args` array.
- Add `disable_memory_args = ["--safe-mode"]` under `[agents."Claude Code"]` if you use `禁用记忆` with Claude Code.

After changing `config.toml` or the schema, run `doctor` and restart the idle worker. Test the same session with the checkbox off, on, and off again. Compare launch arguments and memory service activity.

## Progress and timing

During a run, `运行摘要` displays a progress bar, the current stage, and estimated time remaining. Agents report after planning, on stage changes, and roughly every three minutes when possible. A long tool call can delay an update.

The worker places a `notion-agent` shim on `PATH` and injects per-run environment variables (`NOTION_AGENT_RUN_DIR`, `NOTION_AGENT_RUN_ID`, `NOTION_AGENT_ATTEMPT`) for Codex, Claude Code, agy, and pi. Agents report progress via the local CLI command (for example `notion-agent progress 35 8 "检查代码"`, or `null` when remaining minutes are unknown) instead of printing progress JSON in assistant text. The command requires no Notion credentials and atomically writes `progress.json` inside the current run directory so concurrent runs and retries never mix progress; if reporting fails (for example under a sandbox that blocks writes outside the workspace), the agent ignores the error and continues the main task. The worker reads `progress.json`, counts down from `reported_at` at the polling interval, and writes only changed summaries. An expired estimate displays `已超出预计时间` and the agent keeps working. Final replies and the `task_outcome` verdict protocol are unchanged.

The summary distinguishes claim delays, active execution, and delivery retries. For comments, claim delay runs from posting to acceptance. The worker tracks card-specific retry counts and wait times locally during outages and updates the current run when Notion recovers. Global scan failures appear in `status` and the service logs.

### Per-issue totals

To enable timing, add all three number properties to the task board. You can hide them from the card layout.

| Property | Meaning |
| --- | --- |
| 最近耗时（秒） | Latest duration in seconds |
| 累计耗时（秒） | Total duration in seconds |
| 执行次数 | Number of runs |

Duration runs from claim through execution, including startup. Queue time, human review, and delivery retries are excluded. Successful and failed turns by any agent count when both timestamps are available. Totals are recomputed from local history, so migrate that history with the project. After an interruption, the recorded end may be later than the actual exit.

### Optional execution log

Set `execution_data_source_id` to a shared execution database. Each run gets one row. The worker records the start, then fills in the date range, duration, and result at the end. Use a Notion timeline view to see when runs overlap.

| Property | Notion type and values |
| --- | --- |
| 执行 | Title |
| 任务 | Relation to the task board |
| Agent | Select with the enabled agent names |
| 执行时间 | Date range |
| 耗时（秒） | Number, recorded to millisecond precision |
| 结果 | Select with `执行中`, `待我验收`, `需处理` |
| 触发方式 | Select with `任务派单`, `评论续聊`, `自动派单`, `自动续跑` |
| 机器, 运行 ID | Two text properties for machine and run ID |
| 开始时间（原始）, 结束时间（原始） | Two text properties for precise ISO timestamps |

The worker reconciles uncertain row creation by run ID. Statistics failures go to the local `stats_outbox` and retry independently of task delivery, starting at 60 seconds and doubling up to one hour. Use `status` to inspect pending writes and `doctor` to check the schema.

## Explore a delivered result

Copy an issue link from **Share → Copy link**. On the machine that ran the task, open an independent session to ask the card's latest delivered assignee agent about its changes or tests.

```sh
python3 -m notion_agent explain "<Notion issue link>"
```

From a different directory, specify the configuration file.

```sh
python3 -m notion_agent --config /path/to/config.toml explain "<Notion issue link>"
```

The command accepts standard page links on `notion.so`, `*.notion.site`, and `app.notion.com/p/...`, plus board previews with `?p=<page-id>`. It reads local history and selects the latest delivered run for the card's effective assignee (including after switching assignees via `待办`), skipping one-turn `@` collaborator runs, pending deliveries, and manually resolved runs.

- Codex opens `codex fork --sandbox read-only --cd <project-directory> <SESSION_ID>`.
- Claude Code opens `claude --resume <SESSION_ID> --fork-session --permission-mode plan` in the project directory.

The command exits with an explanation for invalid links, missing sessions or directories, unavailable CLIs, and unsupported agents such as agy.

## Inspect and recover runs

```sh
python3 -m notion_agent status
python3 -m notion_agent logs RUN_ID
```

The default state directory is `.state/`. SQLite uses DELETE journal mode. Each `.state/runs/<run-id>/` directory contains the task snapshot, prompt, structured events, stderr, and final answer. The agent's work stays in the run's working directory (the project directory or the card's worktree).

- The worker saves a claim locally, confirms the status and `最近运行 ID` (latest run ID) in Notion, then starts the CLI. It saves the answer locally before posting the conversation entry, optional comment notice, and final status. Set `comments = false` to turn off start and completion notices.
- On a lost write response, the worker checks receipts and resumes missing blocks. An unconfirmed delivery blocks that issue while other projects can proceed. Manual changes to the run ID, routing, or status can put the run on `hold` for review.
- Read requests have a 15-second timeout. Transient network errors and server errors get up to two retries, timeouts up to one. Scan backoff is capped at 60 seconds for temporary errors and 300 seconds for rate limits or explicit rejections.
- On `SIGINT` or `SIGTERM`, the worker stops accepting work, terminates active agent process groups, and keeps pending results for recovery. On restart it checks the PID and process start time. A surviving process, a crash between launch and PID storage, or an interruption during Git worktree creation can block new claims in `hold` until reviewed. An interrupted run with a confirmed exit is preserved for review.
- Keep a unique machine ID and a separate persistent state directory per machine. Run one worker per machine and board. Local locks protect against duplicate workers on a host. Notion status changes provide no cross-machine locking.

To inspect a session manually, stop the worker first and check the card. Use `codex exec resume SESSION_ID`, `claude --resume SESSION_ID`, or `agy --conversation SESSION_ID`. A manually resumed session runs independently of the worker.

After verifying that the original process has stopped and checking its session and files, release a local block with the worker stopped.

```sh
python3 -m notion_agent resolve RUN_ID --confirm-stopped
```

This marks the local run as resolved and preserves its artifacts. Handle the card and result manually. To request a fresh run, keep the latest run ID and move the card back to `待办` on the original machine.

## Run as a background service

After a successful test run, generate service files on each target machine. The files include the current interpreter, working directory, and configuration paths.

```sh
python3 -m notion_agent service-files
```

### macOS · launchd

```sh
mkdir -p ~/Library/LaunchAgents
cp deploy/generated/top.mclab.notion-agent.plist ~/Library/LaunchAgents/
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/top.mclab.notion-agent.plist
launchctl print gui/$(id -u)/top.mclab.notion-agent
```

The worker starts at login and writes to `.state/service.log`. The Mac must be awake and online to claim tasks. To stop the service, run the following command.

```sh
launchctl bootout gui/$(id -u) ~/Library/LaunchAgents/top.mclab.notion-agent.plist
```

### Linux · systemd

```sh
mkdir -p ~/.config/systemd/user
cp deploy/generated/notion-agent.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now notion-agent
journalctl --user -u notion-agent -f
```

The user's systemd lingering configuration determines whether the worker stays active after logout. To stop and disable it, run the following command.

```sh
systemctl --user disable --now notion-agent
```

## Tests and compatibility

```sh
python3 -m unittest discover -s tests -v
```

Tests cover dispatch, project isolation, sub-items, multi-agent follow-ups, comment deduplication, session recovery, process identity, timeouts, delivery retries, and the `explain` command. The project has exercised live steering with Codex CLI `0.169.0`, Claude Code `2.1.308`, and agy `1.5.23`. Check your own CLI versions, permissions, and integrations with a test card under the actual service account.

Notion API references · [Query a data source](https://developers.notion.com/reference/query-a-data-source) · [Append block children](https://developers.notion.com/reference/patch-block-children) · [Update a data source](https://developers.notion.com/reference/update-a-data-source)
