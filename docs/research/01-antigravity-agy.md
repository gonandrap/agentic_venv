# Google Antigravity (`agy`) — Deep Technical Research for `port_session`

**Verified Target Version:** `agy` CLI `1.5.29` (macOS arm64, Language Server `cli-1.5.29`)  
**Verification Sources:** Local `agy --help` / subcommand `--help` outputs, `agentapi --help`, `agy changelog` (v1.5.x), built-in Antigravity skills (`agy-customizations`, `antigravity_guide`, `conversations`, `migrate-agent-settings`, `plugin`, `automation`, `native_swarm`, `migrate-workflows`), live session transcript inspection (`transcript.jsonl` and `transcript_full.jsonl`), and `antigravity.google/docs`.

---

## 1. Executive Summary & Architectural Verdict for `port_session`

Google Antigravity (`agy`) is an AI coding agent harness backed by a local Go-based Language Server (`LanguageServerService` / `ConversationService` over Connect HTTP+JSON) and shared across three surfaces: **Antigravity CLI (`agy`)**, **Antigravity 2.0 (Desktop App)**, and **Antigravity IDE**.

### Key Architectural Takeaways for Session Porting
1. **Exporting FROM `agy` Uses `conversation_summaries.db` for Discovery + `brain/<conversation-id>/` for Content:**
   - **Workspace-to-Session Discovery (`conversation_summaries.db`):** Neither `transcript_full.jsonl` nor `agy conversations list` exposes a conversation's working directory or workspace root. Host-side discovery must query the shared SQLite index `conversation_summaries.db` (`conversation_summaries` table: `conversation_id`, `workspace_uris`, `parent_conversation_id = ''`, `app_data_dir`, opened read-only `?mode=ro`), using `transcript_full.jsonl` tool-argument path heuristics only as a fallback.
   - **Transcripts & Artifacts (`brain/<conversation-id>/`):** Every `agy` CLI conversation writes human-readable JSONL transcripts under `~/.gemini/antigravity-cli/brain/<conversation-id>/.system_generated/logs/`:
     - `transcript_full.jsonl` (**preferred source**): untruncated step payloads (`USER_INPUT`, `PLANNER_RESPONSE`, `GENERIC`, and `SYSTEM_MESSAGE`) with typed JSON `tool_calls[].args` (plus `.system_generated/steps/<idx>/output.txt` overflow files for multi-KB tool outputs).
     - `transcript.jsonl`: compact mirror with `<truncated N bytes>` markers and double-stringified `tool_calls[].args` values.
   - Planning/working memory artifacts (`task.md`, `implementation_plan.md`, `walkthrough.md`, etc.) live directly in `~/.gemini/antigravity-cli/brain/<conversation-id>/`.
2. **Importing INTO `agy` MUST use `-i` (`--prompt-interactive`) + Handoff Context + Environment Bundle, NOT raw disk synthesis:**
   - `transcript.jsonl` and `transcript_full.jsonl` are **one-way audit/export mirrors**, not the primary store read on `--conversation` resume.
   - Authoritative conversation state is stored in per-conversation SQLite databases under `~/.gemini/antigravity-cli/conversations/<id>.db` (plus `.db-wal` and `conversation_summaries.db`) containing internal serialized `CortexStep` trajectory records, surface ownership tags, and step caches.
   - Synthesizing `brain/<id>/.system_generated/logs/transcript.jsonl` alone causes `agy --conversation <id>` to fail immediately with `conversation "<id>" not found` or `trajectory not found`. Even across official Antigravity surfaces, `agy acp` rejects desktop-app conversations with JSON-RPC `-32002`.
   - **Canonical Import Flow into `agy`:** Prepare target directory/worktree, materialize converted environment customizations (workspace `.agents/` or short-named reversible plugin + ephemeral `--settings`), write a structured Markdown handoff file, and `exec` `agy -i "<bootstrap prompt>" [flags]` inside the target working directory.
3. **Built-in Cross-Vendor Building Blocks Already Exist in `agy`:**
   - `agy` natively reads **both `GEMINI.md` and `AGENTS.md`** out of the box.
   - `agy` natively discovers cross-tool skills in **`~/.agents/skills/<name>/SKILL.md`** and **`.agents/skills/<name>/SKILL.md`**.
   - `agy plugin import claude` and `agy plugin import gemini` natively convert user-scope Claude Code plugins and Gemini CLI extensions, and Antigravity's plugin system (`plugins/<dir>/`, auto-discovered under `<workspace>/.agents/plugins/<dir>/` without needing `plugins.json`) cleanly bundles migrated rules, skills, subagents, hooks, and MCP servers into a single reversible unit.
4. **Critical `agy` Security, Naming & Scoping Gotchas:**
   - **No standalone workspace `.mcp.json`:** Unlike Claude Code, `agy` only loads MCP servers from global `~/.gemini/config/mcp_config.json` or from an enabled plugin's `<plugin>/mcp_config.json` (or `<plugin>/mcp.json` for Agent Plugins `$schema` bundles).
   - **64-character plugin MCP tool name limit:** Plugin MCP tools are prefixed `mcp_<plugin>_<server>_<tool>` with a **hard 64-character limit**; ported plugin `name` fields **must be `<= 8` characters** (e.g., `port` or `ps-<4hex>`) so tools are not dropped.
   - **Workspace `.agents/{plugins,skills}.json` & plugin `hooks.json` path confinement (`v1.5.16–1.5.20+`):** Workspace manifests reject `../`, absolute paths, and external symlinks; plugin `hooks.json` commands must be bare `PATH` binaries or `./` relative paths inside `<plugin-dir>` (otherwise write ported hooks to `<workspace>/.agents/hooks.json`).
   - **`auto` is the default `--mode` (`v1.5.16+`):** Omitting `--mode` starts sessions in `auto` mode (not prompt-on-edit); restrictive source sessions must explicitly pass `--mode plan` or `--settings '{"agentMode":""}'`.
   - **Offline `agy` has no CLI `archive` subcommand:** Outside a live Language Server (`$ANTIGRAVITY_LS_ADDRESS`), source disposition supports **Keep** or **Delete** (`agy conversations clean --yes <id>`), not Archive.
   - **No top-level `agy --worktree` CLI flag:** Unlike `claude --worktree` or `codex --worktree`, `agy` main CLI sessions run directly in the shell's `cwd` (while subagents/swarms manage internal worktrees under `~/.gemini/antigravity-cli/worktrees/`). `port_session` must manage the git worktree checkout itself and spawn `agy` with `cwd` set to that worktree path.

---

## 2. CLI Surface Reference (`agy` v1.5.29)

### 2.1 Top-Level `agy` Flags

```text
Usage: agy [flags] [subcommand]
```

| Flag | Alias | Type / Values | Description & Porting Relevance |
| :--- | :--- | :--- | :--- |
| `--prompt-interactive <str>` | `-i` | `string` | **Primary interactive import entry point.** Runs an initial prompt interactively and continues the TUI session. Can also be combined with `-r`/`-c` to send a prompt after history loads. |
| `--conversation <id>` | `-r`, `--resume` | `string` (UUID or unique prefix) | Resume a saved conversation by ID. Fails non-zero in `-p` mode if `<id>` does not exist in `~/.gemini/antigravity-cli/conversations/`. |
| `--continue` | `-c` | `bool` | Continue the most recent conversation in the current scope. |
| `--print <str>` | `-p`, `--prompt` | `string` | Run a single prompt non-interactively and print the response. Conflicts with `-i` (exits `2`). Exits `3` on model/agent error after partial stream. |
| `--print-timeout <dur>` | — | `duration` (default `0s`) | Time limit for `-p` mode (`0s` waits until completion). Sets `finished_reason: "print_timeout"` on expiry. |
| `--input-format <fmt>` | — | `text` \| `stream-json` | Input format for `-p` mode. `stream-json` reads one NDJSON message per line from `stdin` and runs a turn per line (requires `--output-format stream-json`). |
| `--output-format <fmt>` | — | `text` \| `json` \| `stream-json` | Output format for `-p` mode (default `text`). |
| `--json-schema <schema>` | — | `string` (JSON or file path) | Enforce structured JSON output on final result. |
| `--settings <json\|path>` | — | `string` | **Session-only ephemeral settings (never saved to disk).** Accepts an inline JSON object of `settings.json` keys or a file path (e.g., session `permissions`, `orchestrator`, `model`). |
| `--add-dir <dir>` | — | repeatable `string[]` | Add additional directory(ies) to the active workspace (grants workspace file read/write scope alongside `cwd`). |
| `--mode <mode>` | — | `accept-edits` \| `auto` \| `plan` | Execution mode for the session. **CRITICAL (`v1.5.16+`):** **`auto` is the default `Agent Mode`** when no `agentMode` is saved in `settings.json` (auto-approves workspace edits, sandboxed commands, non-workspace file reads, and additive/VCS non-workspace edits!). Never omit `--mode` assuming empty means prompt-before-edit: pass `--mode plan` for plan mode, `--mode accept-edits` for workspace-edit-only auto-approval, or `--settings '{"agentMode":""}'` to force classic prompt-before-edit `Default` mode. |
| `--sandbox` | — | `bool` | Run in OS-level terminal sandbox with filesystem and network restrictions enabled. |
| `--dangerously-skip-permissions` | — | `bool` | Auto-approve all tool permission requests without prompting. |
| `--model <name>` | — | `string` | Model ID or label for the current CLI session. |
| `--effort <level>` | — | `none`\|`low`\|`medium`\|`high`\|`xhigh`\|`max` | Reasoning/thinking effort level for the current CLI session. |
| `--agent <name>` | — | `string` | Custom main agent (`mainAgent: true` in `agents/<name>.md`) for the session. |
| `--project <id\|name>` | — | `string` | Project ID or name for the session (local or `--remote-agent`). |
| `--new-project` | — | `bool` | Create a new project for this session. |
| `--disable-slash-commands` | — | `bool` | Disable `/command` and skill expansion in `-p` mode. |
| `--remote-agent` | — | `bool` | Execute session conversations on remote cloud sandboxes rather than locally. |
| `--remote-control` | — | `bool` | Start a web/mobile Remote Control connection on session startup. |
| `--log-file <path>` | — | `string` | Override CLI log file path. |

### 2.2 `agy conversations` Subcommands

Manages local saved conversations in `~/.gemini/antigravity-cli/conversations/` and `brain/`.

* **`agy conversations list [--limit 20] [--sort size|age]`**
  * Lists saved conversations, sizes, and pre-compact backup disk usage (`--limit 0` shows all; default `--sort size`).
  * **Discovery Limitations:** Supports **only** `--limit` and `--sort` — **no `--json`, `--format`, or `--workspace` filter exists**, and its human-readable tab table (`ID\tSIZE\tMODIFIED\tSTATUS\tTITLE`, plus indented subagent rows `ID\tSIZE\tMODIFIED\tROLE\tTITLE`) has **no workspace/CWD column**. Use `conversation_summaries.db` (Section 3.4) for programmatic workspace-to-session lookup.
* **`agy conversations clean [--dry-run] [--keep-recent N] [--min-size <size>] [--older-than <dur>] [-y|--yes] [id...]`**
  * **Primary CLI deletion command for source-session cleanup.** Deletes specific conversation IDs (or conversations matching `--older-than 30d` / `--min-size 50MB`), removing SQLite DB records, `brain/<id>/` artifacts (including read-only files), pre-compact backups, subagent metadata, and `.system_generated/worktrees`.
* **`agy conversations compact [--dry-run] [--delete-backups] [--undo] [-y|--yes] [id...]`**
  * Shrinks idle saved conversations by deduplicating repeated turn metadata while preserving pre-compact backups.
* **No `agy conversations archive` Subcommand (Offline Limitation):** `agy conversations` only exposes `list`, `clean`, and `compact`. Archiving a conversation (`annotations.archived = true`) is only exposed over the live Language Server Connect RPC `ConversationService/UpdateConversation` (see Section 2.5 & Section 3.4).
* **Inside-`agy` Sandbox Note:** Running `agy conversations list/clean` from *inside* an `agy` sandboxed `run_command` fails with `operation not permitted` because `~/.gemini/antigravity-cli/conversations/` is sandbox-protected; host terminal execution (the standard `port_session` CLI invocation context) has full access, whereas an in-session `/port` skill must request `BypassSandbox: true` or instruct the user to run `port-session` in their host shell.

### 2.3 `agy mcp` Subcommands

Manages global MCP servers in `~/.gemini/config/mcp_config.json`.

* **`agy mcp add [-t|--type stdio|http] [-e|--env KEY=val]... [-H|--header "Key: Val"]... <name> <commandOrUrl> [-- args...]`**
  * Flags **must** precede `<name>`. `http`/`https` URLs auto-detect `--type http`.
* **`agy mcp remove <name>`**
* **`agy mcp list`**
* **`agy mcp enable <name>`** / **`agy mcp disable <name>`**

### 2.4 `agy plugin` (alias `agy plugins`) Subcommands

> **CLI `--help` Quirk:** Only `agy plugin --help` and `agy plugin validate --help` print help text. Passing `--help` to `list`, `import`, `install`, `uninstall`, `enable`, `disable`, or `link` is parsed as a positional target/option and fails with an error (e.g., `unknown list option "--help": only --json is supported`, `unknown import source or invalid path: --help`, `install target must be a directory: --help`).

* **`agy plugin list [--json]`** — Lists installed plugins (only `--json` is accepted).
* **`agy plugin import [claude | gemini | <path>] [--force]`** — Imports enabled user-scope Claude Code plugins (`~/.claude/plugins/`), Gemini CLI extensions (`~/.gemini/extensions/`), or a local plugin path, converting commands to skills, resolving `${CLAUDE_PLUGIN_ROOT}`, and translating supported hooks (`PreToolUse`, `PostToolUse`, `Stop`, `SessionStart`). Tracks imports in `~/.gemini/config/import_manifest.json`.
* **`agy plugin install <target>`** — Atomically installs a plugin directory or `plugin[@marketplace]`. Refuses external symlinks, FIFOs, or device files.
* **`agy plugin uninstall <name>`** — Uninstalls a user/imported plugin.
* **`agy plugin enable <dir>`** / **`agy plugin disable <dir>`** — Updates `"plugins": {"<dir>": {"enabled": bool}}` in `~/.gemini/config/config.json`.
* **`agy plugin validate [target] [--strict] [--json]`** — Validates `plugin.json`, `hooks.json`, `mcp_config.json` / `mcp.json`, `skills/`, `agents/`, `rules/`, and `*.json` manifests against loader rules.
* **`agy plugin link <mp> <target>`** — Generates marketplace link.

### 2.5 Other Subcommands & Companion Binaries

* **`agy agent` / `agy agents`** — Lists available main agents and subagents.
* **`agy models`** — Lists available models for the authenticated account.
* **`agy usage [--output-format text|json|stream-json] [--json]`** — Prints quota usage without opening a conversation.
* **`agy login [--no-browser] [--status]`** / **`agy logout`** — Manages OAuth authentication (`--status` exits `0` if signed in, `1` otherwise).
* **`agy acp [flags]`** — Starts the **Agent Client Protocol (ACP)** JSON-RPC server over `stdio` (`--add-dir`, `--agent`, `--app-data-dir`, `--gemini-dir`, `--process-per-session`, `--sandbox`, `--dangerously-skip-permissions`). Supports `session/new`, `session/load`, `session/resume`, `session/list`, and per-turn `session/fork`.
* **`agentapi` (`~/.gemini/antigravity-cli/bin/agentapi`)** — Internal helper binary placed on `PATH` inside agent shells and sidecars:
  * `agentapi new-conversation [--model=<flash_lite|flash|pro|model_id>] [--title=<title>] [--profile=<profile>] [--] <prompt>`
  * `agentapi send-message [--title=<title>] [--as-user [--model=...]] <recipient_id> <content>` (`--as-user` restricted to sidecars)
  * `agentapi get-conversation-metadata <conversation_id>`
* **Connect HTTP+JSON `ConversationService` (when an `agy` Language Server is running):**
  * Endpoint: `POST http://$ANTIGRAVITY_LS_ADDRESS/product.v1.ConversationService/<Method>` with headers `Content-Type: application/json`, `Connect-Protocol-Version: 1`, `x-antigravity-csrf-token: $ANTIGRAVITY_CSRF_TOKEN`.
  * Methods: `CreateConversation`, `ListConversations`, `GetConversation` (`runState`: `RUN_STATE_IDLE` | `RUN_STATE_RUNNING` | `RUN_STATE_CANCELLING`), `UpdateConversation` (`annotations`: `title`, `archived`, `pinned`, `starred`, `tags`, `conversationGroupId`), `DeleteConversation`.
* **Interactive TUI Slash Commands:** `/resume [<id-prefix>]`, `/fork`, `/rewind` (alias `/undo`), `/compact [<guidance>]`, `/diff`, `/config` (alias `/settings`), `/permissions`, `/mcp`, `/plugin`, `/skills`, `/agents`, `/hooks`, `/model`, `/effort`, `/theme`, `/learn`, `/context`, `/btw`, `/swarm`, `/automation`, `/clear`, `/exit` (alias `/quit`).

### 2.6 Runtime Environment Variables

Verified from live `agy` 1.5.29 environment and changelog:

| Variable | Example / Values | Purpose |
| :--- | :--- | :--- |
| `ANTIGRAVITY_AGENT` | `1` | Signals subprocesses that they are running inside Antigravity. |
| `ANTIGRAVITY_CONVERSATION_ID` | `<uuid>` | Current conversation (or subagent conversation) UUID. |
| `ANTIGRAVITY_ROOT_CONVERSATION_ID` | `<uuid>` | Top-level parent conversation UUID. |
| `ANTIGRAVITY_TRAJECTORY_ID` | `<uuid>` | Internal trajectory execution UUID. |
| `ANTIGRAVITY_APP_DATA_DIR` | `/Users/<user>/.gemini/antigravity-cli` | Active product App Data Directory. |
| `ANTIGRAVITY_LS_ADDRESS` | `localhost:<port>` | Ephemeral local Language Server Connect RPC address. |
| `ANTIGRAVITY_CSRF_TOKEN` | `<token>` | Per-process CSRF token for Language Server HTTP RPCs. |
| `ANTIGRAVITY_PROJECT_ID` | `default-cli-project` | Active project identifier. |
| `ANTIGRAVITY_AGENTAPI_EXE` | `/opt/homebrew/bin/agy` | Path to host `agy` executable. |
| `ANTIGRAVITY_SOURCE_METADATA` | `{"tool":{"conversationId":...}}` | JSON metadata identifying the invoking conversation, `stepIndex`, and `toolCall`. |
| `GEMINI_API_KEY` | `<key>` | Used when `modelProvider` is `"gemini"` in `settings.json`. |
| `AGY_CLI_AUTO_COMPACT_OVERRIDE` | `700000`, `800K`, `0.5M`, `80%` | Overrides automatic context compaction threshold. |
| `AGY_CLI_OSC94` | `on` \| `off` | Overrides OSC 9;4 terminal progress bar emission. |
| `PLUGIN_ROOT` / `PLUGIN_DATA` | `/path/to/plugin` | Injected as process env vars into plugin hooks and plugin MCP servers; `${PLUGIN_ROOT}` and `${PLUGIN_DATA}` are also string-expanded inside plugin `mcp_config.json` `command`/`args` (but NOT string-substituted into `hooks.json` `command`). |

---

## 3. Session, Database & Transcript Storage

### 3.1 Directory Layout Under `~/.gemini/`

Antigravity separates **shared cross-surface customizations** (`~/.gemini/config/`) from **surface-specific application data** (`~/.gemini/<surface>/`):

```text
~/.gemini/
├── GEMINI.md                                  # Global user instructions + "## Gemini Added Memories"
├── AGENTS.md                                  # Optional global AGENTS.md (deduplicated if symlinked)
├── skills/                                    # Optional legacy/shared user skills (<name>/SKILL.md)
├── config/                                    # Shared Antigravity Customization Root (CLI, App, IDE)
│   ├── config.json                            # Mode 0600 LS-managed state (plugin enable/disable, userSettings, grants)
│   ├── conversation_summaries.db              # Shared cross-surface SQLite summary index (may also sit at ~/.gemini/ or app_data_dir)
│   ├── projects/*.json                        # Project metadata records (e.g., default-cli-project)
│   ├── import_manifest.json                   # Tracks `agy plugin import` installations
│   ├── mcp_config.json                        # Global MCP server definitions
│   ├── hooks.json                             # Global lifecycle hooks
│   ├── GEMINI.md / AGENTS.md                  # Global rule files
│   ├── rules/                                 # Global modular rules (*.md with trigger frontmatter)
│   ├── rules.json                             # Global rule path/inheritance manifest
│   ├── skills/                                # Global skills (<name>/SKILL.md)
│   ├── skills.json                            # Global skill path/inheritance manifest
│   ├── agents/                                # Global custom agents (<name>.md)
│   ├── agents.json                            # Global custom agent manifest
│   ├── plugins/                               # Installed user & imported plugins (<dir>/plugin.json)
│   ├── plugins.json                           # Global plugin path/inheritance manifest
│   └── sidecars/                              # Scheduled automations (<sidecar-id>/sidecar.json)
└── antigravity-cli/                           # CLI App Data Directory (`antigravity/` for 2.0, `antigravity-ide/` for IDE)
    ├── settings.json                          # Sparse CLI preferences & permission rules
    ├── conversation_summaries.db              # Candidate per-surface/shared SQLite summary store location
    ├── bin/agentapi                           # Helper CLI for conversation/message RPCs
    ├── builtin/
    │   ├── skills/                            # Bundled built-in skills (20 skills in 1.5.29)
    │   └── plugins/                           # Bundled built-in plugins
    ├── plugin_data/                           # Persistent PLUGIN_DATA storage per installed plugin
    ├── sidecar_data/<sidecar-id>/             # Automation run events/ and logs/
    ├── worktrees/                             # Harness-managed Git worktrees for subagents & swarm workers
    ├── conversations/                         # Primary SQLite conversation storage (<uuid>.db, .db-wal, backups)
    └── brain/                                 # Per-conversation artifacts & system-generated JSONL transcripts
        └── <conversation-uuid>/
            ├── task.md                        # Optional user-facing task checklist artifact
            ├── task.md.metadata.json          # Artifact metadata companion
            ├── implementation_plan.md         # Optional plan artifact
            ├── walkthrough.md                 # Optional walkthrough artifact
            ├── scratch/                       # Conversation scratchpad & hook state files
            └── .system_generated/
                ├── logs/
                │   ├── transcript.jsonl       # Truncated/compact chronological step log
                │   └── transcript_full.jsonl  # Full untruncated chronological step log (typed args!)
                ├── steps/<step_idx>/
                │   └── output.txt             # Full overflow output for large tool executions
                ├── tasks/
                │   └── task-<step_idx>.log    # Background command / timer task logs
                ├── subagents/                 # Subagent linkage metadata
                └── worktrees/                 # Legacy/ephemeral per-conversation worktree refs
```

*(Note: `~/.agents/skills/<name>/SKILL.md` is also scanned globally for cross-tool Agent Skills, at lower precedence than `~/.gemini/`.)*

### 3.2 Exact `transcript.jsonl` & `transcript_full.jsonl` Schema

Verified directly from live sessions `7b401ce9-10e1-4ea0-baa2-678179370b4b` (lines 1–67) and `ca257b46-aca0-482d-ba60-452e0caccf77`. Each line is a single UTF-8 JSON object ordered by 0-based `step_index`. **Important:** Neither `transcript_full.jsonl` nor `transcript.jsonl` stores `cwd`, `workspacePaths`, or `workspaceUris` fields on step objects (see Section 3.4 for workspace-to-session discovery).

#### Variant 1: User Input Step (`type: "USER_INPUT"`, `source: "USER_EXPLICIT"`)
```json
{
  "step_index": 0,
  "source": "USER_EXPLICIT",
  "type": "USER_INPUT",
  "status": "DONE",
  "created_at": "2026-12-11T17:33:46Z",
  "content": "<USER_REQUEST>\n...\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\nThe current local time is: 2026-12-11T09:33:46-08:00.\n</ADDITIONAL_METADATA>\n<USER_SETTINGS_CHANGE>\n...\n</USER_SETTINGS_CHANGE>"
}
```
* **Parser Note for `port_session`:** `agy` wraps raw user text in `<USER_REQUEST>...</USER_REQUEST>` XML-like tags and appends system-injected `<ADDITIONAL_METADATA>` (timestamp only, never `cwd`) and `<USER_SETTINGS_CHANGE>` blocks. When exporting `agy` sessions to Claude Code or Codex, extract the inner body of `<USER_REQUEST>...</USER_REQUEST>` (falling back to full `content` if unwrapped) so harness wrapper noise is not leaked into target prompts.

#### Variant 2: Assistant / Planner Turn (`type: "PLANNER_RESPONSE"`, `source: "MODEL"`)
```json
{
  "step_index": 1,
  "source": "MODEL",
  "type": "PLANNER_RESPONSE",
  "status": "DONE",
  "created_at": "2026-12-11T17:33:47Z",
  "model": "gemini-4-carbon-medium",
  "input_tokens": 13558,
  "cache_read_tokens": 0,
  "output_tokens": 294,
  "content": "Optional assistant text reply shown to user...",
  "thinking": "**Exploring Skills**\n\n...",
  "tool_calls": [
    {
      "name": "run_command",
      "args": {
        "CommandLine": "ls -la /Users/gonzalo.raposo/contribution/port_session",
        "WaitMsBeforeAsync": 5000,
        "toolSummary": "Check workspace directory contents"
      }
    }
  ]
}
```
* `content`, `thinking`, and `tool_calls` are each omitted when empty (e.g., pure tool-call turns omit `content`; final text turns omit `tool_calls`).

#### Variant 3: Tool Result / Execution Step (`type: "GENERIC"`, `source: "MODEL"`)
```json
{
  "step_index": 5,
  "source": "MODEL",
  "type": "GENERIC",
  "status": "DONE",
  "created_at": "2026-12-11T17:33:54Z",
  "content": "Created At: 2026-12-11T09:33:54-08:00\nCompleted At: 2026-12-11T09:33:54-08:00\nCommand exited with code 0.\n\nCommand output:\n..."
}
```
* **Positional 1-to-1 Pairing Invariant (`DONE` | `RUNNING` | `ERROR` | `CLEARED`):**
  * `GENERIC` steps execute in strict positional order (`0..k-1`) corresponding to the immediately preceding `PLANNER_RESPONSE.tool_calls` array.
  * **Async Backgrounded Tools (`status: "RUNNING"`):** When `run_command` or `schedule` backgrounds after `WaitMsBeforeAsync` expires, its immediate positional `GENERIC` step is persisted with `"status": "RUNNING"` (`"Tool is running as a background task with task id: <conv-id>/task-<idx>..."`), while final completion arrives Steps later as a `SYSTEM_MESSAGE` (Variant 4).
  * **Errors & Evictions:** Failed tool calls record `"status": "ERROR"`; steps evicted from memory record `"status": "CLEARED"` (with empty/omitted `content`).
  * **CRITICAL Export Rule:** Export parsers **must** pair every positional `GENERIC` step (`DONE`, `RUNNING`, `ERROR`, or `CLEARED` with a `"[tool output cleared]"` placeholder) as the immediate `tool_result` / `function_call_output` for `tool_calls[i]`. Skipping `RUNNING` or `CLEARED` `GENERIC` steps leaves unpaired `tool_use_id` / `call_id` records that cause HTTP 400 rejections when resuming in Claude Code or Codex!
* **Per-Step Overflow Output Dereferencing:** Even in `transcript_full.jsonl`, single tool outputs exceeding the per-step inline size threshold store a preview containing `"The tool's output was truncated due to being too long. You can find the full output in a file at file:///.../.system_generated/steps/<idx>/output.txt"`. Exporters can match `file://([^\s]+/\.system_generated/steps/\d+/output\.txt)` and read that local file when full recovery is desired.
* **Subagent Spawn Metadata:** Subagent spawns appear as `GENERIC` tool outputs containing JSON with `"conversationId": "<child-uuid>"` and `"logAbsoluteUri": "file:///.../brain/<child-uuid>/.system_generated/logs/transcript.jsonl"`, enabling recursive subagent transcript export if desired.

#### Variant 4: System / Subagent / Async Wakeup Step (`type: "SYSTEM_MESSAGE"`, `source: "SYSTEM"`)
```json
{
  "step_index": 48,
  "source": "SYSTEM",
  "type": "SYSTEM_MESSAGE",
  "status": "DONE",
  "created_at": "2026-12-11T17:48:18Z",
  "content": "The following is a <SYSTEM_MESSAGE> not actually sent by the user. It is provided by the system as important information to pay attention to.\n\n<SYSTEM_MESSAGE>\n[Message] timestamp=2026-12-11T17:48:18Z sender=7024cfa9-010d-42da-b9ee-3e28b4c145c0 priority=MESSAGE_PRIORITY_HIGH content=Report written to ...\n</SYSTEM_MESSAGE>"
}
```
* **When Emitted:** Every subagent `send_message` delivery (`sender=<subagent-uuid>`), initial subagent prompt (`step_index: 0` in subagent transcripts), background `run_command` / `schedule` task completion (`sender=<conv-id>/task-<idx>`), and `SessionStart`/`PreInvocation` hook-injected `systemMessage` is recorded as `type: "SYSTEM_MESSAGE"` (`source: "SYSTEM"`), immediately followed by a new `PLANNER_RESPONSE`.
* **CRITICAL Export Rule:** Parsers **must not** ignore `SYSTEM_MESSAGE` steps! Dropping them discards all subagent reports and async background command outputs AND merges adjacent `PLANNER_RESPONSE` steps without an intervening user-role turn (violating strict user/assistant turn alternation in Claude Code `.jsonl` and Codex rollouts). Extract the inner `<SYSTEM_MESSAGE>...</SYSTEM_MESSAGE>` payload and normalize it into a user/system notification turn in the Canonical IR.

#### Critical Difference Between `transcript_full.jsonl` and `transcript.jsonl`

| Property | `transcript_full.jsonl` (**Use for Export!**) | `transcript.jsonl` (Fallback Only) |
| :--- | :--- | :--- |
| **Payload Truncation** | Untruncated full text of `content`, `thinking`, and `tool_calls` (except per-step overflow redirected to `.system_generated/steps/<idx>/output.txt`). | Inserts `\n<truncated N bytes>\n` inside long strings/JSON and appends `"truncated_fields": ["content"]` or `["tool_calls"]`. |
| **`tool_calls[].args` Encoding** | Native JSON types preserved (`{"WaitMsBeforeAsync": 5000, "Path": "/abs/path"}`). | Values inside `args` map are **double-JSON-stringified** (`{"WaitMsBeforeAsync": "5000", "Path": "\"/abs/path\""}`) and may be mid-JSON truncated! |

### 3.3 Why Direct Disk Synthesis is Infeasible & Recommended Import Strategy

1. **Internal SQLite Trajectory Authority:** `agy` stores its live and resumable conversation state in SQLite `.db` files under `~/.gemini/antigravity-cli/conversations/` plus the shared `conversation_summaries.db` index. The schema is internal, protobuf-backed (`CortexStep`), and surface-tagged (`agy acp` and `--conversation` validate trajectory ownership and step maps, failing with `conversation "<id>" not found`, `trajectory not found`, or `tool call id ... not found in map` if mismatched).
2. **Sandbox Boundary:** Inside `agy` itself, `~/.gemini/antigravity-cli/conversations/`, `conversation_summaries.db`, and `~/.gemini/config/config.json` are sandbox-protected paths (`operation not permitted` without `BypassSandbox: true`).
3. **Recommended Import Mechanism for `agy` Target:**
   - Materialize workspace state (git branch/worktree + dirty/untracked files) and environment bundle (see Section 4).
   - Write a comprehensive Markdown session handoff capsule (e.g., `<workspace>/.port_session/<port-id>/handoff.md` excluded via `<git-common-dir>/info/exclude`).
   - Launch `agy` interactively in the target working directory via:
     ```bash
     agy -i "Continuing a ported session from <source_vendor> (session <id>). Read .port_session/<port-id>/handoff.md first to restore full context, verify git status, and continue the active task." \
       --settings '<ephemeral_settings_json>' \
       [--add-dir /extra/dir] \
       [--mode plan|accept-edits|auto] \
       [--sandbox] \
       [--model <mapped_model>] \
       [--effort <mapped_effort>]
     ```
   - **Explicit Mode Mapping Guardrail:** Because `auto` is `agy`'s default `Agent Mode` (`v1.5.16+`), never omit `--mode` when importing a restrictive session: map plan mode -> `--mode plan`, workspace-edits-only -> `--mode accept-edits`, prompt-before-every-edit -> `--settings '{"agentMode":""}'`, and full-auto -> `--mode auto`.
   - On exit, `agy` automatically saves the new native SQLite conversation and prints its resume command (`agy --conversation <new-uuid>`).

### 3.4 Host-Side Session Discovery, Active Detection & Offline Disposition (`conversation_summaries.db`)

Because `transcript_full.jsonl` contains no `cwd`/`workspaceUris` field, `agy conversations list` has no `--json` or workspace column, and `ConversationService/ListConversations` requires a live Language Server (`$ANTIGRAVITY_LS_ADDRESS` + `$ANTIGRAVITY_CSRF_TOKEN`) and only returns `projectId`, **`port_session` running on the host CLI must discover `agy` sessions via `conversation_summaries.db`:**

1. **Primary Workspace-to-Session Query (`conversation_summaries.db`):**
   - Locate `conversation_summaries.db` (probe `~/.gemini/config/conversation_summaries.db`, `~/.gemini/antigravity-cli/conversation_summaries.db`, `~/.gemini/antigravity-cli/conversations/conversation_summaries.db`, and `~/.gemini/conversation_summaries.db`) and open strictly **read-only** (`sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)`):
   ```sql
   SELECT conversation_id, title, preview, step_count, last_modified_time,
          workspace_uris, status, source, project_id, agent_name,
          parent_conversation_id, nesting_depth, not_fully_idle, killed,
          last_user_input_time, last_user_input_step_index, app_data_dir, group_id
   FROM conversation_summaries
   WHERE parent_conversation_id = ''
     AND killed = 0
   ORDER BY last_modified_time DESC;
   ```
   - **Filtering Rules:**
     - **Top-level CLI sessions only:** `parent_conversation_id = ''` excludes spawned subagents/workflow children; filter `app_data_dir` matching `~/.gemini/antigravity-cli` (or ending in `/antigravity-cli`) so Antigravity 2.0/IDE sessions are distinguished cleanly.
     - **Workspace match:** Parse `workspace_uris` (JSON string array of `file:///...` URIs, e.g. `["file:///Users/alice/repo"]`) and match against `Path(cwd).resolve().as_uri()`.
   - **Fallback Heuristic (Only if `conversation_summaries.db` is unavailable or `workspace_uris` is empty):** Scan `~/.gemini/antigravity-cli/brain/*/.system_generated/logs/transcript_full.jsonl` and infer workspace affinity from absolute file paths in `read_file`/`edit_file`/`write_file`/`run_command` `tool_calls[].args`.
2. **Active / Running Session Detection:**
   - **Offline / Host CLI:** Check `not_fully_idle != 0` or `status` (`RUNNING`) in `conversation_summaries.db`, plus `lsof` / open-handle checks on `~/.gemini/antigravity-cli/conversations/<id>.db` and non-empty `<id>.db-wal` modified within the last few seconds.
   - **Inside Live `agy` Environment (when `$ANTIGRAVITY_LS_ADDRESS` & `$ANTIGRAVITY_CSRF_TOKEN` are set):** Query `POST http://$ANTIGRAVITY_LS_ADDRESS/product.v1.ConversationService/GetConversation` (`state.runState != "RUN_STATE_IDLE"`).
3. **Source Session Disposition (`Keep` vs `Archive` vs `Delete`):**
   - **Keep:** No-op on `agy` storage.
   - **Delete:** Run `agy conversations clean --yes <conversation-id>` from the host CLI (cleanly removes `<id>.db`, backups, `conversation_summaries` entry, `brain/<id>/`, and subagent worktrees).
   - **Archive (Live LS Only):** `agy conversations` has **no `archive` CLI subcommand**. If `$ANTIGRAVITY_LS_ADDRESS` and `$ANTIGRAVITY_CSRF_TOKEN` are present and reachable, call `ConversationService/UpdateConversation` with `{"conversationId": "<id>", "annotations": {"archived": true}}`. When running offline from a standard host shell where no LS token is available, `port_session` must inform the user that offline `agy` CLI supports **Keep** or **Delete** only (defaulting safely to **Keep** unless `--delete-source` is confirmed).

---

## 4. Full Environment & Customizations Specification

### 4.1 Discovery Locations & Precedence Order

Antigravity discovers customizations across workspace and global roots:
* **Workspace Customization Root Names:** `.agents/` (canonical), `.agent/`, `_agents/`, `_agent/` — scanned walking upward from `cwd` to the repository root (`.git` boundary).
* **Precedence Order (Highest to Lowest):**
  1. **Workspace Project** (hierarchical walk from `cwd` up to repo root)
  2. **Workspace Declared Manifests** (`.agents/skills.json`, `.agents/plugins.json`, `.agents/rules.json`, `.agents/agents.json`)
  3. **Global Discovery** (`~/.gemini/config/` and `~/.gemini/GEMINI.md` / `~/.gemini/AGENTS.md`)
  4. **Built-in Customizations** (`~/.gemini/antigravity-cli/builtin/`)
  5. **Global Declared Manifests** (`~/.gemini/config/{skills,plugins,rules,agents}.json`) and cross-tool `~/.agents/skills/`

### 4.2 Rules (`GEMINI.md`, `AGENTS.md`, `.agents/rules/*.md`, `rules.json`)

Antigravity supports **two distinct rule formats** with different frontmatter requirements:

#### A. Directory-Based Standalone Rules (`GEMINI.md` and `AGENTS.md`)
* **Locations:** Any directory from `cwd` up to repository root, plus global `~/.gemini/GEMINI.md`, `~/.gemini/AGENTS.md`, `~/.gemini/config/GEMINI.md`, `~/.gemini/config/AGENTS.md`.
* **Activation:** Always active for their directory subtree.
* **Frontmatter:** Optional; only leading YAML `description` or `summary` is read (used as pointer summary when over token budget).
* **Includes:** Supports `@[label](path)` / `@path` file expansion prior to size check.
* **Porting Bonus:** Because `agy` natively loads `AGENTS.md` alongside `GEMINI.md`, Codex's `AGENTS.md` works natively in `agy` with zero renaming, while Claude Code's `CLAUDE.md` must be mapped to `GEMINI.md`, `AGENTS.md`, or `.agents/rules/claude.md` (with `trigger: always_on`)!

#### B. Modular Rules (`.agents/rules/*.md` and `~/.gemini/config/rules/*.md`)
* **Scanning:** Flat-scans immediate `*.md` children of `rules/` (nested subdirectories require `rules.json`).
* **Frontmatter Requirement:** **Mandatory YAML frontmatter with `trigger`!** Missing or invalid `trigger` causes Antigravity to **silently discard** the file (except inside a plugin's `rules/AGENTS.md`, which is plain markdown and always on while the plugin is enabled, though `agy plugin validate` checks standalone `rules/*.md` triggers).
* **Valid `trigger` Values:**
  ```yaml
  ---
  trigger: always_on # | glob | model_decision | manual
  globs: "**/*.ts, **/*.tsx" # Required when trigger: glob (comma-separated string, no brace expansion!)
  description: "When to apply this rule" # Required when trigger: model_decision
  ---
  ```
  * **Glob syntax rule:** `globs` must be a **single comma-separated string** matched against absolute paths and filenames. YAML lists must be flattened, brace expansions (`*.{ts,tsx}`) expanded to `*.ts, *.tsx`, and workspace-relative subpaths prefixed with `**/` (`src/**/*.ts` -> `**/src/**/*.ts`).

#### C. Rule Size Limits & Token Budgets
* **Per-File Cap:** **24,000 bytes (24 KB)** after `@` include expansion (truncated on line boundaries if exceeded).
* **Aggregate Rules Budget:** **20,000 tokens** (`defaultRulesBudget`) across all `always_on` and global rules; excess rules are demoted to file-path pointers with their `description`/`summary`.
* **Deduplication:** Canonical realpath deduplication prevents symlinked `GEMINI.md`/`AGENTS.md` files from loading twice.

### 4.3 Skills (`skills/<name>/SKILL.md` & `skills.json`)

* **Locations:**
  * Workspace: `<dir>/.agents/skills/<skill-name>/SKILL.md` (walked from `cwd` to repo root)
  * Global primary: `~/.gemini/config/skills/<skill-name>/SKILL.md` and `~/.gemini/skills/<skill-name>/SKILL.md`
  * Global cross-tool fallback: `~/.agents/skills/<skill-name>/SKILL.md` (`~/.gemini` wins on name collision)
  * Plugin: `<plugin>/skills/<skill-name>/SKILL.md`
* **Directory Layout:**
  ```text
  skills/<skill-name>/
  ├── SKILL.md       # Required
  ├── scripts/       # Optional helper scripts
  ├── references/    # Optional progressive-disclosure docs
  ├── examples/      # Optional
  └── resources/     # Optional
  ```
* **Required Frontmatter (`SKILL.md`):**
  ```markdown
  ---
  name: my-skill-name
  description: "Clear third-person description of what the skill does and when to invoke it."
  ---
  ```
  * **Strict Loader Rules:** Unlike Claude Code (which tolerates `SKILL.md` without frontmatter), **Antigravity drops any `SKILL.md` missing frontmatter**, and `name` **must** match the `<skill-name>` folder name (lowercase kebab-case). Body size over 24 KB triggers a validator warning.
  * Optional frontmatter keys observed in built-in skills: `disable-slash-command: true`, `disable-model-invocation: true`, `metadata: { icon: "...", logo: "..." }`.
* **Slash Commands Mapping:** Antigravity deprecated `.agents/workflows/*.md` in favor of skills. Every skill automatically registers `/<skill-name>` in the TUI (unless `disable-slash-command: true`). Claude Code `~/.claude/commands/*.md` and Codex `~/.codex/prompts/*.md` translate directly into `skills/<cmd-name>/SKILL.md` (replacing `$ARGUMENTS` / `$1` with natural-language instructions).

### 4.4 Custom Agents / Subagents (`agents/<name>.md` & `agents.json`)

* **Locations:** `.agents/agents/<name>.md` (or `<name>/agent.md`), `~/.gemini/config/agents/<name>.md`, `plugins/<name>/agents/<name>.md`, or declared via `agents.json`.
* **Frontmatter Schema:**
  ```yaml
  ---
  name: custom-reviewer          # Required; must not collide with built-ins (self, browser, research, deepagent, review-agent)
  description: "When to invoke"  # Required
  mainAgent: false               # true allows `agy --agent <name>`
  subagent: true                 # true allows delegation via `invoke_subagent`
  model: inherit                 # inherit | flash_lite | flash | pro
  commandExecutionPolicy: sandbox # optional
  inheritMcp: true               # optional
  tools:                         # Always specify! Omitted tools defaults to a restricted read-only subset in migrations
    - read_file
    - edit_file
    - write_file
    - run_command
    - manage_task
    - search_web
    - send_message
  ---
  System prompt markdown body...
  ```
* **Model Frontmatter Constraint:** Never copy foreign vendor model IDs (such as `claude-sonnet-4-5`, `opus`, `gpt-5`, or `o3`) verbatim into `agents/<name>.md` `model:` frontmatter! `agy` only accepts tier aliases `inherit | flash_lite | flash | pro` (unknown model tiers error out); always map foreign subagent models to `inherit` (or omit `model` and drop `color`).
* **Claude Code -> Antigravity Tool Name Mapping (from `migrate-agent-settings`):**
  * `Read`, `Glob`, `Grep` -> `read_file` (and `grep_search`, `find_by_name`, `view_file`)
  * `Edit`, `MultiEdit` -> `edit_file`
  * `Write` -> `write_file`
  * `Bash` -> `run_command`, `manage_task`
  * `WebSearch`, `WebFetch` -> `search_web`

### 4.5 JSON Manifests (`skills.json`, `plugins.json`, `rules.json`, `agents.json`)

Placed in `.agents/` or `~/.gemini/config/`:

```json
{
  "inherits": [
    {
      "path": "/path/to/shared/skills.json",
      "include_only": ["linter-skill"],
      "exclude": ["deprecated-skill"]
    }
  ],
  "entries": [
    {
      "path": "tools/agents/skills",
      "include_only": ["category/my-skill"],
      "exclude": ["experimental-skill"]
    }
  ]
}
```
* **One-Level Scan Rule:** Each `entries[].path` directory is scanned **only one level deep** unless nested relative subpaths are explicitly named in `include_only`.
* **CRITICAL Workspace Confinement Rule (`v1.5.16–1.5.20+`, active in `1.5.29`):** In workspace `.agents/plugins.json` and `.agents/skills.json`, entries pointing outside the workspace or repository root via absolute paths, `../`, or external symlinks are **skipped** to protect against untrusted repositories. Global `~/.gemini/config/{plugins,skills}.json` manifests have no such restriction.

### 4.6 Plugins (`plugins/<dir>/plugin.json`)

Plugins bundle skills, agents, rules, hooks, and MCP servers into a single toggleable unit—making them **the cleanest container for porting an external session's environment into `agy`** (either workspace-scoped at `<workspace>/.agents/plugins/<short-dir>/`—which is **auto-discovered and enabled by default** without needing `.agents/plugins.json`—or globally at `~/.gemini/config/plugins/<short-dir>/`).

```text
plugins/<plugin-dir>/
├── plugin.json         # Primary manifest (JSONC supported)
│                       # (Export note: also check .antigravity-plugin/plugin.json & .gemini-plugin/plugin.json)
├── mcp_config.json     # Optional MCP servers (Export note: Agent Plugins $schema bundles use mcp.json instead!)
├── hooks.json          # Optional lifecycle hooks (MUST be at plugin root, NEVER hooks/hooks.json!)
├── skills/<s-name>/SKILL.md   # (or root skills.json)
├── agents/<a-name>.md         # (or root agents.json)
├── rules/AGENTS.md            # Consolidated plain-markdown rules (or rules/*.md with trigger, or root rules.json)
└── assets/logo.svg     # Optional relative logo (.svg/.png/.jpg/.webp)
```

* **Allowed `plugin.json` Top-Level Keys (unknown keys are silently dropped):**
  ```json
  {
    "name": "ps-a1b2",
    "displayName": "Ported Session Environment",
    "version": "1.0.0",
    "description": "Environment ported by port_session.",
    "logo": "assets/logo.svg",
    "suggestedPrompts": ["Continue session work"],
    "author": { "name": "port_session", "url": "https://example.com" },
    "homepage": "https://example.com",
    "repository": { "type": "git", "url": "https://example.com/repo.git" },
    "disabled": false
  }
  ```
  * **`name` Uniqueness & `<= 8`-Char Length Budget (CRITICAL):**
    1. `name` is a **global unique namespace key**: if two discovered plugins share the same `name`, the higher-priority/first-discovered wins and the other is **silently dropped**.
    2. **64-Character MCP Tool Name Hard Limit:** Plugin MCP servers are namespaced `<plugin>_<server>` and their exposed tools are named `mcp_<plugin>_<server>_<tool>`, enforced against a **hard 64-character limit** (`agy plugin validate` errors/warns when `mcp_<plugin>_<server>_` leaves too little room or exceeds 64 chars, causing tools to fail loading). **`port_session` MUST keep generated plugin `name` values `<= 8` characters** (e.g., `"port"` or `"ps-<4hex>"`) and avoid redundant server-name prefixes when bundling inside a plugin!
  * **Alternate Plugin Layouts for Export Discovery (`agy` -> Other):** When scanning installed plugins under `<workspace>/.agents/plugins/*/` and `~/.gemini/config/plugins/*/`, `port_session` must check:
    * Manifest at `<plugin>/plugin.json`, `<plugin>/.antigravity-plugin/plugin.json`, or `<plugin>/.gemini-plugin/plugin.json`.
    * MCP server config at `<plugin>/mcp_config.json` **and** `<plugin>/mcp.json` (used when `plugin.json` declares an Agent Plugins 1.1.0 `$schema`).
    * Optional root-level component manifests `skills.json`, `rules.json`, `agents.json`, and `sidecars.json` inside `<plugin>/`.
  * Enable/disable state is keyed by **install directory name** (`<plugin-dir>`) in `~/.gemini/config/config.json` (`{"plugins": {"<plugin-dir>": {"enabled": false}}}`), managed via `agy plugin enable <dir>` / `agy plugin disable <dir>`.

### 4.7 Lifecycle Hooks (`hooks.json`)

* **Locations:** `<workspace>/.agents/hooks.json`, `~/.gemini/config/hooks.json`, `<plugin-dir>/hooks.json`.
* **Top-Level Structure:** Map of **arbitrary hook group names** -> event definitions (note: differs from Claude Code's top-level `{"hooks": {"PreToolUse": [...]}}`; a Claude-style top-level `"hooks"` key is misread as a single hook named `"hooks"`!).

```json
{
  "ported-hooks": {
    "enabled": true,
    "SessionStart": [
      { "type": "command", "command": "./scripts/on-start.sh", "timeout": 30 }
    ],
    "PreToolUse": [
      {
        "matcher": "run_command|edit_file|write_file",
        "hooks": [
          { "type": "command", "command": "./scripts/pre-tool.sh", "timeout": 30 }
        ]
      }
    ],
    "PostToolUse": [
      {
        "matcher": "edit_file|write_file",
        "hooks": [
          { "type": "command", "command": "./scripts/post-edit.sh", "timeout": 15 }
        ]
      }
    ],
    "PreInvocation": [
      { "type": "command", "command": "./scripts/pre-model.sh" }
    ],
    "PostInvocation": [
      { "type": "command", "command": "./scripts/post-model.sh" }
    ],
    "Stop": [
      { "type": "command", "command": "./scripts/on-stop.sh" }
    ]
  }
}
```

#### Hook Execution Semantics & Contracts
* **Execution:** Synchronous only; `type: "command"` only (`sh -c` on Unix, `cmd /c` on Windows); `cwd` of the hook process is the **directory containing `hooks.json`** (while the JSON stdin payload's `"cwd"` field holds the agent's workspace working directory). Default `timeout`: `30` seconds.
* **CRITICAL Plugin `hooks.json` Command Path Confinement:**
  * Unlike workspace `<workspace>/.agents/hooks.json` (which permits arbitrary shell command strings), **plugin `<plugin-dir>/hooks.json` enforces strict command confinement**: every handler `command` must begin with either a **bare executable name** (resolved on `PATH`, e.g., `python3 ./scripts/shim.py`) or a **`./` relative path resolving strictly inside `<plugin-dir>`** (`hooks.json of plugin %s: %s handler %d has command %q, which is not a bare name or a ./ path in the plugin, and is skipped`; `../` escapes and external symlinks are also skipped).
  * **Porting Rule:** Either emit ported workspace hooks into `<workspace>/.agents/hooks.json`, OR if bundling inside `<workspace>/.agents/plugins/<short>/hooks.json`, materialize every exit-code-2 wrapper shim and referenced local script inside `<plugin-dir>/scripts/` and invoke it via `./scripts/<name>.sh`!
* **Encoding:** Strict **protojson camelCase** on `stdin` and `stdout`. Unrecognized stdout keys fail protojson parsing!
* **Error / Exit Code Semantics (CRITICAL DIFFERENCE FROM CLAUDE CODE):**
  * User and workspace hooks **FAIL OPEN** on non-zero exit codes, timeouts, missing binaries, or invalid JSON! (Claude Code blocks on exit code `2`; `agy` logs the error and **allows** the tool call!)
  * **To block a tool call in `agy` `PreToolUse`, the hook script MUST exit `0` and print `{"decision": "deny", "reason": "..."}` to `stdout`!** When porting Claude Code hooks to `agy`, `port_session` should wrap hook commands in a small adapter shim if exit-code-2 blocking semantics are needed.
* **Common `stdin` Fields:** `conversationId`, `workspacePaths`, `transcriptPath`, `artifactDirectoryPath`, `modelName`, `lastUserInput`, `hookEventName`, `cwd`.
* **Event-Specific Contracts:**
  * `PreToolUse` (`matcher` regex on tool name: `run_command`, `read_file`/`view_file`, `edit_file`, `write_file`, `browser_.*`, `*`):
    * `stdin`: adds `"toolCall": {"id": "...", "name": "...", "args": {...}}, "stepIdx": N`
    * `stdout`: `{"decision": "allow"|"deny"|"ask"|"force_ask", "reason": "...", "permissionOverrides": ["command(...)"], "overwrite": {"ArgKey": "newVal"}}`
  * `PostToolUse` (`matcher` regex):
    * `stdin`: adds `"toolCall": {...}, "stepIdx": N, "error": "..."` (note: does NOT include raw tool output)
    * `stdout`: `{}` or `{"overwriteResult": "..."}`
  * `SessionStart`:
    * `stdout`: `{"injectSteps": [{"systemMessage": {"systemMessage": "..."}}]}`
  * `PreInvocation` (fires before **every** model call in a turn; check `invocationNum == 0` to debounce once per user message):
    * `stdin`: adds `"invocationNum": N, "initialNumSteps": M`
    * `stdout`: `{"injectSteps": [...], "terminationBehavior": ""|"terminate"}`
  * `PostInvocation`:
    * `stdout`: `{"injectSteps": [...], "terminationBehavior": ""|"force_continue"|"terminate"}`
  * `Stop`:
    * `stdin`: adds `"executionNum": N, "terminationReason": "NO_TOOL_CALL"|..., "error": "", "fullyIdle": true, "continuationActive": bool`
    * `stdout`: `{"decision": "continue"|"allow", "reason": "..."}`

### 4.8 MCP Servers (`mcp_config.json`)

* **Locations:**
  1. Global: `~/.gemini/config/mcp_config.json`
  2. Plugin: `<plugin-dir>/mcp_config.json` (or `<plugin-dir>/mcp.json` for Agent Plugins 1.1.0 `$schema` bundles), located either globally (`~/.gemini/config/plugins/<dir>/`) or in the workspace (`<workspace>/.agents/plugins/<dir>/`).
  * **No standalone `<workspace>/.mcp.json` or `<workspace>/.agents/mcp_config.json`!** To port workspace-scoped MCP servers without polluting global `~/.gemini/config/mcp_config.json`, bundle them into `<workspace>/.agents/plugins/<short-dir>/mcp_config.json` alongside a minimal `plugin.json` whose `name` is `<= 8` chars (e.g., `"ps-a1b2"`, keeping `mcp_<plugin>_<server>_<tool>` within the 64-character hard limit)!
* **Schema (`mcp_config.json`):**
  ```json
  {
    "mcpServers": {
      "local-stdio": {
        "command": "npx",
        "args": ["-y", "@modelcontextprotocol/server-filesystem", "/abs/path"],
        "env": { "LOG_LEVEL": "info" },
        "cwd": "/abs/working/dir",
        "disabled": false
      },
      "bundled-server": {
        "command": "bash",
        "args": ["${PLUGIN_ROOT}/bin/server.sh", "--data=${PLUGIN_DATA}"]
      },
      "remote-streamable-http": {
        "url": "https://mcp.example.com/mcp",
        "headers": { "Authorization": "Bearer ${API_TOKEN}" },
        "variables": [
          { "name": "API_TOKEN", "title": "API Token", "description": "Auth token" }
        ]
      }
    }
  }
  ```
* **Allowed Server Keys:** `command`, `args`, `env`, `cwd`, `url` (or legacy `serverUrl`), `headers`, `disabled`, `variables`. Unknown keys (`type`, `timeout`, `trust`, `alwaysAllow`) should be stripped.
* **Transport Constraint:** Only `stdio` and **Streamable HTTP** (`/mcp`, MCP 2025-03-26) are supported. Legacy HTTP+SSE (`"type": "sse"` or `/sse`) is **not** natively supported; wrap SSE servers via `command: "npx", args: ["-y", "mcp-remote", "<sse-url>"]`.
* **Variable Expansion Rules in Plugin `mcp_config.json`:**
  1. **Built-in `${PLUGIN_ROOT}` and `${PLUGIN_DATA}` Auto-Expand:** Inside plugin `mcp_config.json` (`command` and `args`), `${PLUGIN_ROOT}` (the plugin install directory) and `${PLUGIN_DATA}` (`~/.gemini/antigravity-cli/plugin_data/<plugin>`) **are automatically substituted** without needing `variables` entries and without starting the plugin disabled! Thus `${CLAUDE_PLUGIN_ROOT}` in Claude `.mcp.json` maps cleanly to `${PLUGIN_ROOT}`.
  2. **OS Environment Variables Do NOT Auto-Expand:** Arbitrary `${VAR}` placeholders are **not** expanded from the OS environment unless `VAR` is declared in `variables` (which starts the plugin **disabled** until the user fills in values in the UI!). For `stdio` servers that simply pass through a host env var (`"FOO": "${FOO}"` or `"$FOO"`), drop `"FOO"` from `env` so the child process inherits `FOO` directly from the OS environment.

### 4.9 Permissions & Settings (`settings.json` & `--settings`)

* **Persistent Path:** `~/.gemini/antigravity-cli/settings.json` (sparse JSON).
* **Session-Only Ephemeral Override:** `agy --settings '<json>'` or `agy --settings /path/to/session-settings.json` — **ideal for `port_session`** to carry ported session permissions, model, and orchestrator config without mutating the user's global `settings.json`!
* **Schema:**
  ```json
  {
    "model": "gemini-4-carbon-medium",
    "modelProvider": "",
    "pickerGrouping": "grouped",
    "queuedMessages": "queue",
    "historySize": 2000,
    "clearScrollbackOnResize": true,
    "disableSlashCommands": false,
    "useTerminalCursor": false,
    "usageIndicators": ["context", "quota"],
    "trustedWorkspaces": ["/Users/alice/project"],
    "permissions": {
      "allow": [
        "command(git status)",
        "command(regex:npm run (build|lint|test))",
        "read_file(/var/log/app)",
        "write_file(/tmp/output)",
        "read_url(docs.python.org)",
        "mcp(github/list_issues)"
      ],
      "deny": [
        "command(rm -rf)",
        "command(sudo)",
        "read_file(/Users/alice/.ssh)"
      ],
      "ask": [
        "execute_url(console.cloud.google.com)",
        "mcp(postgres/execute_sql)"
      ]
    }
  }
  ```

### 4.10 Persistent Memory Architecture

Antigravity uses a **layered Markdown memory model**:
1. **Global User Memory (`~/.gemini/GEMINI.md`):**
   - Contains user-authored global instructions plus an auto-managed `## Gemini Added Memories` bullet list written when the agent saves persistent facts (shared with Gemini CLI).
   - Injected into every conversation's system prompt as `<RULE[user_global]>`.
2. **Global Modular Rules (`~/.gemini/config/rules/*.md`, `~/.gemini/config/GEMINI.md`, `~/.gemini/config/AGENTS.md`):**
   - Injected per file as `<RULE[/abs/path/to/rule.md]>`.
3. **Workspace / Project Memory (`<workspace>/GEMINI.md` and `<workspace>/AGENTS.md`):**
   - Discovered hierarchically up to the `.git` root.
   - Updated interactively via `/learn` (which checks the 24 KB per-file limit and condenses or splits into `.agents/rules/*.md` when full).
4. **Conversation-Scoped Working Memory (`~/.gemini/antigravity-cli/brain/<conversation-id>/`):**
   - Structured artifacts (`task.md`, `implementation_plan.md`, `walkthrough.md`) and `scratch/` files.
* **Porting Implications for Memory:**
  - **Never blindly overwrite `~/.gemini/GEMINI.md`** when importing from Claude Code (`~/.claude/CLAUDE.md` or auto-memory `~/.claude/projects/<enc>/memory/MEMORY.md`) or Codex (`~/.codex/memories/`).
  - **Project-scoped auto-memories** from Claude Code (`MEMORY.md` + topic `.md` files) map cleanly to either `<workspace>/.agents/rules/ported-memory.md` (`trigger: always_on`, <= 24 KB) or a skill/reference set if > 24 KB, keeping them scoped to the project without polluting global `~/.gemini/GEMINI.md`!

---

## 5. Git & Worktree Handling

1. **Main CLI Session Workspace Model:**
   - `agy` has **no `--worktree` CLI launch flag** in v1.5.29. It adopts the current working directory (`cwd`) at process launch as its primary workspace root, plus any directories passed via repeatable `--add-dir <path>`.
   - `agy` properly detects standard Git repositories, nested repositories, submodules (skipping recursive submodule worktree scans for performance while tracking commit pointers), and **linked Git worktrees** (`git worktree add`).
   - When `agy` is launched inside a linked Git worktree, its upward customization walk (`.agents/`, `GEMINI.md`, `AGENTS.md`) stops at that worktree's `.git` file boundary—meaning any tracked or untracked files inside that worktree are discovered identically to a normal checkout.
2. **Internal Subagent & Swarm Worktrees:**
   - When an `agy` session spawns isolated subagents or `/swarm` workers (`workspace: "share"` or `"branch"`), Antigravity creates harness-managed worktrees under `~/.gemini/antigravity-cli/worktrees/` (and tracks links in `brain/<id>/.system_generated/worktrees/`), automatically copying staged, unstaged, and untracked changes from the parent workspace.
   - Killing a subagent/worker or running `agy conversations clean <id>` deletes those internal subagent worktrees.
3. **Implications for `port_session` Worktree Management:**
   - **Porting INTO `agy`:** If the source session (e.g., `claude --worktree` or `codex --worktree`) lives in a vendor-managed worktree (like `.claude/worktrees/<name>` or `~/.codex/worktrees/...`), and the user chooses **Keep Source Session**, `port_session` should create a dedicated git worktree (e.g., `.worktrees/port-<short-id>` on a forked branch or detached/new branch with dirty+untracked patches applied) to avoid two harnesses mutating the same working tree, then `chdir` into that worktree and launch `agy -i ...`. If the user chooses **Delete/Archive Source Session**, `port_session` can either migrate the worktree to a neutral path (before deleting vendor state that might prune `.claude/worktrees/...`) or reuse the checkout safely.
   - **Porting FROM `agy`:** Resolve the session's workspace root from `conversation_summaries.db` (`workspace_uris` column, parsed from `file://` URI; fallback to tool-arg path heuristics in `transcript_full.jsonl` only if absent). Check `git rev-parse --git-dir` vs `--git-common-dir` (with `--show-superproject-working-tree` submodule guard) inside that workspace directory to detect whether the `agy` session was operating in the main checkout or a linked worktree (e.g., `.worktrees/<branch>`). If the user selects **Delete Source Session**, run `agy conversations clean --yes <conversation-id>` from the host CLI (which deletes `agy` internal `.db`, `brain/<id>/`, and internal subagent worktrees under `~/.gemini/antigravity-cli/worktrees/`, while leaving the user's git checkout / `.worktrees/<branch>` untouched).

---

## 6. Summary Cheat Sheet: Porting Matrix Involving `agy`

| Dimension | Exporting FROM `agy` | Importing INTO `agy` |
| :--- | :--- | :--- |
| **Session Discovery** | Query SQLite `conversation_summaries.db` read-only (`parent_conversation_id = ''`, `killed = 0`, `app_data_dir` matching `antigravity-cli`, match `workspace_uris` `file://` JSON array); fallback to `transcript_full.jsonl` tool-arg path heuristics. (`agy conversations list` has no `--json` or workspace column.) | Launch interactive `agy -i "<handoff prompt>"` in target `cwd`; native SQLite session created automatically. |
| **Transcript Parsing** | Parse `transcript_full.jsonl` across all **4 step variants**: `USER_INPUT` (strip `<USER_REQUEST>`), `PLANNER_RESPONSE` (`thinking` + typed `tool_calls`), positional `GENERIC` (`DONE`\|`RUNNING`\|`ERROR`\|`CLEARED`, dereferencing `.system_generated/steps/<idx>/output.txt` on overflow), and `SYSTEM_MESSAGE` (subagent reports & async task completions) + `brain/<id>/*.md` artifacts. | Write `.port_session/<id>/handoff.md` (excluded via `<git-common-dir>/info/exclude`) and reference in `-i` prompt. |
| **Active Run Check** | Host CLI: check `conversation_summaries.db` (`not_fully_idle != 0` / `status = 'RUNNING'`) + `lsof` / recent `.db-wal` on `conversations/<id>.db`. Live LS: `ConversationService/GetConversation` (`runState != "RUN_STATE_IDLE"`). | N/A (spawns fresh interactive `agy` session). |
| **Source Disposition** | **Keep**: no-op. **Delete**: `agy conversations clean --yes <id>` (host CLI). **Archive**: Live LS `UpdateConversation` (`archived: true`) only — **no offline `agy conversations archive` CLI subcommand exists** (warn & default to Keep offline). | N/A |
| **Rules / `.md` Files** | Export `GEMINI.md`, `AGENTS.md`, `.agents/rules/*.md` (preserving `trigger`/`globs`), `.agents/rules.json`. | `AGENTS.md` works as-is; `CLAUDE.md` -> `.agents/rules/claude.md` (`trigger: always_on`, <= 24 KB) or `AGENTS.md`. Convert `.mdc`/path-scoped rules to `trigger: glob` with comma-separated `globs`. |
| **Skills & Commands** | Export `.agents/skills/*/SKILL.md` (and optional global skills). | Copy to `.agents/skills/<name>/SKILL.md`; ensure valid YAML frontmatter with matching `name` and non-empty `description`. Convert commands/prompts to skills. |
| **Subagents** | Export `.agents/agents/*.md` and `agents.json`. | Write `.agents/agents/<name>.md` with `name`, `description`, `subagent: true`, `mainAgent: false`, `model: inherit` (never copy foreign Claude/OpenAI model IDs), and mapped `tools` list. |
| **Plugins** | Export `.agents/plugins/*/` and enabled `~/.gemini/config/plugins/*/`, checking `plugin.json`, `.antigravity-plugin/plugin.json`, `.gemini-plugin/plugin.json`, and root `{skills,rules,agents}.json`. | Run `agy plugin import claude` for global Claude plugins, or generate auto-discovered `<workspace>/.agents/plugins/<short>/plugin.json` with **`name` `<= 8` chars** (e.g., `ps-a1b2`). |
| **Hooks** | Export `.agents/hooks.json` & plugin `hooks.json`. | Prefer `<workspace>/.agents/hooks.json` (arbitrary shell commands allowed); if placed in `<plugin>/hooks.json`, materialize all exit-code-2 shims/scripts inside `<plugin>/scripts/` (`./scripts/...`). Exit `0` + stdout `{"decision":"deny","reason":"..."}` to block. |
| **MCP Servers** | Export `~/.gemini/config/mcp_config.json`, `<plugin>/mcp_config.json`, and Agent Plugins `<plugin>/mcp.json`. | Bundle workspace MCP servers into `<workspace>/.agents/plugins/<short>/mcp_config.json` (`name <= 8` chars for 64-char `mcp_<plugin>_<server>_<tool>` limit; `${CLAUDE_PLUGIN_ROOT}` -> `${PLUGIN_ROOT}`; wrap `/sse` via `npx -y mcp-remote <url>`; drop passthrough `"X":"${X}"` env entries). |
| **Permissions / Mode** | Read `~/.gemini/antigravity-cli/settings.json` (`agentMode`, `permissions`). | Explicitly map `--mode` (`auto` is default in `1.5.16+`! Use `--mode plan`, `--mode accept-edits`, or `--settings '{"agentMode":""}'` for restrictive sources) + ephemeral `--settings '{"permissions":{...}}'`. |
| **Memory Files** | Export `~/.gemini/GEMINI.md` (`## Gemini Added Memories`), workspace `GEMINI.md`, and `brain/<id>/*.md` artifacts. | Place source project auto-memories (`MEMORY.md`) into `.agents/rules/ported-memory.md` (`trigger: always_on`, <= 24 KB) + reference files if larger; never clobber `~/.gemini/GEMINI.md`. |
