# OpenAI Codex CLI (`codex`) — Technical Architecture, Storage & Interoperability Report

> **Target Binary Verified Locally:** `codex-cli 0.174.0` (`/opt/homebrew/bin/codex`, macOS arm64, Rust `codex-rs` runtime)
> **Verification Methodology:** Ground-truth CLI inspection (`--help`, `features list`, `doctor --json`, `debug prompt-input`, `mcp add/list`), compiler-generated protocol JSON Schemas (`codex app-server generate-json-schema --experimental`), `CODEX_ROLLOUT_TRACE_ROOT` wire-payload inspection (`POST /v1/responses`), SQLite `.schema` dumps, and live isolated sandbox experiments (`CODEX_HOME=/tmp/codex_probe`) testing synthesized rollout discovery, `migrate-rollouts`, `archive`/`unarchive`/`delete`, project/hook trust gates, and `app-server` JSON-RPC (`config/read`, `hooks/list`, `skills/list`, `thread/list`, `thread/read`, `thread/resume`), cross-referenced against `openai/codex` and official OpenAI Codex documentation.

---

## 1. Executive Summary & Architectural Overview

Modern OpenAI Codex CLI (`codex-cli 0.174.0`, built on the Rust `codex-rs` workspace) is no longer a standalone stateless CLI wrapper: it is a unified **client + local `app-server` daemon** system shared across the TUI CLI, `codex exec`, VS Code extension, and Codex Desktop app.

Key architectural takeaways for `port_session`:

1. **Dual-Layer Session Storage (JSONL Source of Truth + SQLite Index):**
   - Durable transcripts live as append-only JSONL ledgers at `$CODEX_HOME/sessions/YYYY/MM/DD/rollout-<YYYY-MM-DDTHH-MM-SS>-<UUID>.jsonl` (and flat `$CODEX_HOME/archived_sessions/rollout-<TS>-<UUID>.jsonl` when archived).
   - `$CODEX_HOME/state_5.sqlite` caches materialized thread metadata (`threads` table) alongside `memories_1.sqlite`, `goals_1.sqlite`, `queue_1.sqlite`, and `logs_2.sqlite`.
2. **Synthesized Rollouts Are Resumable & Auto-Indexed—With Critical Storage & Wire Invariants:**
   - **Direct UUID Lookup (`codex resume <UUID>`, `codex exec resume <UUID>`, `codex fork <UUID>`, `codex archive <UUID>`):** Works immediately on a synthesized `rollout-*.jsonl` file **even without a SQLite row**, falling back to filename scan (`*-<UUID>.jsonl`).
   - **Gotcha #1 — Watermark-Based Auto-Backfill (`backfill_state.last_watermark`):** When `app-server` starts, incremental backfill scans `sessions/` only for relative rollout paths **lexicographically greater** than `backfill_state.last_watermark`. A synthesized rollout written under an older historical date folder (`sessions/2026/11/01/...`) after newer sessions exist will be skipped by `thread/list` unless written under the **current UTC date/timestamp** (`sessions/<NOW_YYYY>/<NOW_MM>/<NOW_DD>/rollout-<NOW_TS>-<UUID>.jsonl`) or explicitly upserted into `state_5.sqlite`.
   - **Gotcha #2 — `event_msg` Required for Picker Visibility & UI Turn Hydration:** `state_5.sqlite` filters interactive thread lists via a partial index requiring `preview <> ''` and `source IN ('cli', 'vscode', ...)`. Codex populates `preview` / `first_user_message` and UI `thread.turns` from `event_msg` records (`user_message` / `agent_message` in legacy mode, or `item_completed` in paginated mode)—**not** from `response_item` alone. A rollout containing only `response_item` entries loads model context on explicit `codex resume <UUID>` but is **invisible** in the `codex resume` picker and renders `turns: []` in UI clients.
   - **Gotcha #3 — Stateless Responses API Wire Invariants (`POST /v1/responses` with `"store": false`):**
     - **Never emit `response_item` `type: "reasoning"` for foreign thinking blocks:** Codex forwards `response_item` entries verbatim in `request.input[]`, and OpenAI's stateless Responses API rejects `reasoning` items lacking a valid OpenAI cryptographic `encrypted_content` token (`400 Bad Request`). Map foreign thinking exclusively to `event_msg` (`agent_reasoning`) or `message` (`phase: "commentary"`).
     - **Strict non-empty `call_id` 1:1 pairing & stringified `arguments`:** `function_call` (`arguments` as JSON string) must pair 1:1 with `function_call_output` by non-empty `call_id` (and `custom_tool_call` with `custom_tool_call_output`); `null`/empty `call_id` causes `400 Bad Request`, while cross-variant or broken pairs trigger silent output deletion or synthetic `"aborted"` injection.
3. **Legacy vs. Paginated Rollout History (`history_mode`):**
   - Codex `0.174.0` supports both `"legacy"` rollouts (unnumbered `RolloutLine` items) and `"paginated"` rollouts (`ordinal: 0..N`, `history_mode: "paginated"`, structured `task_started` / `item_completed` / `task_complete` events, plus `world_state` snapshots). `codex migrate-rollouts --apply` converts legacy rollouts to paginated in-place once indexed in `state_5.sqlite`.
4. **Rich Environment Surface & Security Gates:**
   - **Unmarked Project Trust Gate:** Untrusted/unmarked repositories silently disable `.codex/config.toml` (including project MCP servers), `.codex/hooks.json`, and `.codex/rules/`—requiring `[projects."<realpath>"] trust_level = "trusted"` in `~/.codex/config.toml` (note: `--trust` only exists on headless `codex exec` and `codex review`, **not** interactive `codex` or `codex resume`). Meanwhile, `<repo>/AGENTS.md` and `<repo>/.agents/skills/` load regardless of project trust.
   - **Linked Git Worktree Hook Blind Spot:** Linked Git worktrees (`git worktree add`) resolve project hooks exclusively from `<main_repo_root>/.codex/hooks.json` and silently ignore `<worktree>/.codex/hooks.json`.

---

## 2. CLI Surface Reference (Verified Local Ground Truth: `v0.174.0`)

### 2.1 Top-Level Synopsis & Global Flags

```text
Usage: codex [OPTIONS] [PROMPT]
       codex [OPTIONS] <COMMAND> [ARGS]
```

| Flag | Syntax / Values | Verified Behavior & Subcommand Exceptions (`0.174.0`) |
| :--- | :--- | :--- |
| `-c, --config` | `<key=value>` | Dotted-path override of `config.toml` (value parsed as TOML, fallback raw string). Repeatable. |
| `--enable` / `--disable` | `<FEATURE>` | Equivalent to `-c features.<name>=true` / `false`. Repeatable. |
| `-p, --profile` | `<CONFIG_PROFILE_V2>` | Layers `$CODEX_HOME/<name>.config.toml` on top of base `~/.codex/config.toml`. |
| `-m, --model` | `<MODEL>` | Model override (e.g., `gpt-5.4`, `o3`). |
| `--oss` | boolean | Use local open-source model provider (`lmstudio` or `ollama` via `--local-provider`). |
| `-s, --sandbox` | `read-only` \| `workspace-write` \| `danger-full-access` | Shell/filesystem sandbox mode. |
| `-a, --ask-for-approval` | `on-request` \| `never` | Approval policy (note: CLI `--help` in `0.174.0` only advertises `on-request` and `never`; `untrusted` is deprecated at CLI surface though still present in protocol enum). |
| `--approve-for-me` | boolean | Routes approval requests through automatic Guardian review using `workspace-write` sandbox. |
| `--dangerously-bypass-approvals-and-sandbox` | boolean | Disables all confirmation prompts and sandboxing (`externalSandbox` mode). |
| `--dangerously-bypass-hook-trust` | boolean | Bypasses per-hook SHA-256 trust verification (**Gate 2**) for this invocation without persisting trust. **Does not** bypass untrusted project `.codex/` gating (**Gate 1**). |
| `-C, --cd` | `<DIR>` | Sets agent working root directory (canonicalized via `realpath` internally for CWD matching). |
| `--worktree` | boolean | Runs session in a new Codex-managed detached Git worktree under `$CODEX_HOME/worktrees/`. |
| `--add-dir` | `<DIR>` | Grants write access to additional directories alongside primary workspace. |
| `-i, --image` | `<FILE>...` | Attaches image(s) to initial/resumed prompt. |
| `--search` | boolean | Enables live native `web_search` tool without per-call approval. |
| `--strict-config` | boolean | Errors out if `config.toml` contains unrecognized fields. **Exception:** Not supported on `codex mcp` (`Error: '--strict-config' is not supported for 'codex mcp'`). |
| `--remote` | `ws://...` \| `wss://...` \| `unix://[PATH]` | Connects TUI/CLI to a remote or Unix-socket `app-server` (`--remote-auth-token-env <ENV_VAR>`). |
| `--cloud` / `--env` | `--cloud [--env <ENV_ID>]` | Opens thread on Codex Cloud using optional saved Cloud environment. |
| `--no-daemon` | boolean | Runs with an in-process embedded `app-server` instead of the shared background daemon. **Exception:** TUI / `resume` / `fork` / `agents` / `remote-control` only; **rejected** by `codex exec` (`unexpected argument '--no-daemon'`, as `exec` already runs in-process unless `--remote` is passed). |
| `--no-alt-screen` | boolean | Runs TUI inline without alternate screen buffer. |

> **Warning — No `--trust` Flag on Interactive `codex` / `codex resume`:** Both `codex --trust` and `codex resume --trust` fail immediately with exit code `2` (`error: unexpected argument '--trust' found`). `--trust` is strictly limited to headless `codex exec` (`codex exec resume --trust`) and `codex review --trust`.

### 2.2 Session Lifecycle & Orchestration Subcommands

| Subcommand | Usage | Key Flags & Behavior |
| :--- | :--- | :--- |
| `codex resume` | `codex resume [OPTIONS] [SESSION_ID] [PROMPT]` | Interactive session resume. Picker by default (filtered by canonical `realpath(cwd)`). `--last` picks most recent; `--all` disables CWD filtering; `--include-non-interactive` includes `codex exec` threads; accepts UUID or session name (UUID takes precedence). Supports `-C`, `--worktree`, `-m`, `-s`, `-a`, `-p` (**does NOT support `--trust`**). |
| `codex fork` | `codex fork [OPTIONS] [SESSION_ID] [PROMPT]` | Clones an existing interactive session into a new UUID/rollout and opens TUI. Supports `--last`, `--all`, `--worktree`, `-C`, `-m`, etc. |
| `codex archive` | `codex archive [OPTIONS] <SESSION>` | Moves session rollout from `sessions/YYYY/MM/DD/` to flat `archived_sessions/` and marks `archived=1` in `state_5.sqlite`. Accepts UUID or session name. |
| `codex unarchive` | `codex unarchive [OPTIONS] <SESSION>` | Restores archived rollout back into `sessions/YYYY/MM/DD/` (derived from filename timestamp) and sets `archived=0`. |
| `codex delete` | `codex delete [OPTIONS] [--force] <SESSION>` | Permanently deletes rollout file on disk and `threads` row (plus cascading child rows) in `state_5.sqlite`. `--force` skips confirmation prompt (requires `<SESSION>` to be a UUID). |
| `codex agents` | `codex agents [OPTIONS]` | Opens multi-session TUI command center (`--cloud`, `--remote`, `--no-daemon`, `-C`). |
| `codex queue` | `codex queue --thread <THREAD> --message <TEXT> [--resume]` | Enqueues a user message into `queue_1.sqlite` (`queued_items`) for an existing session UUID or name; `--resume` attempts to wake/resume the thread on the daemon. |
| `codex migrate-rollouts` | `codex migrate-rollouts [--apply] [--thread <ID>] [--max-mib-per-second <MIB>] [--json] [--verbose]` | Dry-run inspects (default) or migrates (`--apply`) legacy JSONL rollouts in-place to `history_mode: "paginated"` (`ordinal`-indexed lines). Requires thread metadata to exist in `state_5.sqlite`. |
| `codex migrate-nfs-db` | `codex migrate-nfs-db [--staging-dir <DIR>]` | `[experimental]` Migrates SQLite DBs in `$CODEX_HOME` from WAL mode to `DELETE` journal mode for NFS mounts. |

### 2.3 Non-Interactive (`exec`), Review, MCP, Plugin, Features & Debug Subcommands

- **`codex exec` (alias `e`):**
  - `codex exec [OPTIONS] [PROMPT]` (reads `stdin` if `-` or piped; appends `<stdin>` block if both prompt arg and piped stdin exist; runs in-process without `--no-daemon`).
  - Additional headless flags: `--json` (streams JSONL events to stdout), `-o, --output-last-message <FILE>`, `--output-schema <FILE>`, `--ephemeral` (no disk session files), `--skip-git-repo-check`, `--trust` (persists project `trust_level = "trusted"` even with `--ephemeral`; does not override an explicitly `"untrusted"` project), `--ignore-user-config`, `--ignore-rules`, `--thread-source <SOURCE>`.
  - Nested subcommands:
    - `codex exec resume [OPTIONS] [SESSION_ID] [PROMPT]` (`--last`, `--all`, `--json`, `-o`, `--ephemeral`, `--trust`, etc.)
    - `codex exec fork [OPTIONS] <SESSION_ID> [PROMPT]` (headless fork + turn execution)
    - `codex exec review` / top-level `codex review [--uncommitted | --base <BRANCH> | --commit <SHA>] [--title <TITLE>] [--trust] [PROMPT]`
- **`codex mcp` (does NOT accept `--strict-config`):**
  - `codex mcp list [--json]`
  - `codex mcp get [--json] <NAME>`
  - `codex mcp add <NAME> [--env KEY=VAL]... -- <COMMAND>...` (stdio; writes exclusively to user `$CODEX_HOME/config.toml`)
  - `codex mcp add <NAME> --url <URL> [--bearer-token-env-var <ENV>] [--oauth-client-id <ID>] [--oauth-client-secret <SEC>] [--oauth-client-registration auto|cimd|dcr] [--oauth-resource <RES>]` (streamable HTTP; writes exclusively to user `$CODEX_HOME/config.toml`)
  - `codex mcp remove <NAME>`
  - `codex mcp login <NAME> [--no-browser] [--scopes <S1,S2>] [--oauth-client-registration auto|cimd|dcr]` / `codex mcp logout <NAME>`
- **`codex plugin`:**
  - `codex plugin list [-m <MARKETPLACE>] [--available] [--json]`
  - `codex plugin add <PLUGIN[@MARKETPLACE]> [-m <MARKETPLACE>] [--json]`
  - `codex plugin remove <PLUGIN[@MARKETPLACE]> [-m <MARKETPLACE>] [--json]`
  - `codex plugin marketplace <add|list|upgrade|remove>`: `add <SOURCE> [--ref <REF>] [--sparse <PATH>] [--json]` where `<SOURCE>` accepts local path, `owner/repo[@ref]`, HTTPS Git URL, or SSH Git URL.
- **`codex features`:**
  - `codex features <list|enable|disable>` — inspects or persists `[features]` flags in `config.toml`.
  - **Notable `0.174.0` Feature States (verified via `codex features list`):**
    - Enabled (`true`) & `stable`: `hooks`, `plugins`, `plugin_sharing`, `remote_plugin`, `apps`, `goals`, `guardian_approval`, `shell_tool`, `unified_exec`, `shell_snapshot`, `mcp_connection_sharing`, `mcp_lazy_stdio_startup`, `skill_mcp_dependency_install`, `tui_workspace`, `workspace_dependencies`.
    - Disabled (`false`) & `stable`: `memories`, `multi_agent_v2`, `recommended_plugins`, `secret_auth_storage`.
    - `under development` (`false`): `external_agent_memory_import`, `background_paginated_rollout_migration`, `local_thread_store_compression`, `skip_host_skill_discovery`, `agent_message_board`.
    - Graduated/Always-On (`removed` with effective state `true`): `sqlite`, `worktrees`, `tui_app_server`, `steer`, `item_ids`.
- **`codex debug` / `codex doctor` / `codex app-server` & Wire Tracing:**
  - `codex doctor [--json] [--summary] [--network-only]` — inspects auth, config layers, daemon sockets, git, and `sqlite home`.
  - `codex debug models` (raw model catalog JSON), `codex debug prompt-input [PROMPT]` (renders exact developer/user `ResponseItem` array sent to the LLM), `codex debug app-server send-message-v2`.
  - `codex app-server [--listen stdio://|unix://...|ws://IP:PORT] [--print-startup-config]` + `daemon`, `proxy`, `generate-ts`, `generate-json-schema [--experimental] --out <DIR>`.
  - **`CODEX_ROLLOUT_TRACE_ROOT=<dir>` (Environment Variable):** In `0.174.0`, setting `CODEX_ROLLOUT_TRACE_ROOT` writes `<dir>/trace.jsonl` plus Zstandard-compressed payloads (`<dir>/payloads/000001.zst`) capturing exact `prepared_prompt` items and the serialized `inference_request` (`POST /v1/responses` JSON body) *before* network completion—ideal for offline integration testing of `port_session`'s Codex rollout synthesis.

---

## 3. `$CODEX_HOME` Storage Layout & SQLite Databases

`$CODEX_HOME` defaults to `~/.codex` (overridable via the `CODEX_HOME` environment variable).

### 3.1 Complete Directory Layout (`codex-cli 0.174.0`)

```text
~/.codex/ ($CODEX_HOME)
├── config.toml                       # User-level TOML configuration, MCP servers, project trust, hooks
├── <profile>.config.toml             # Config Profile v2 overlays (loaded via `-p <profile>`)
├── auth.json                         # OAuth / API key credentials (when cli_auth_credentials_store = "file")
├── installation_id                   # Persistent UUIDv4 installation identifier
├── .sandbox_migration                # Internal sandbox state marker
├── AGENTS.md                         # Global user instructions (exempt from project_doc_max_bytes)
├── AGENTS.override.md                # Global user override instructions (shadows AGENTS.md even if 0-byte!)
├── hooks.json                        # Global user lifecycle hooks (alternative to inline [[hooks.<Event>]])
├── history.jsonl                     # Global TUI prompt input history (append-only JSONL)
├── state_5.sqlite (+ -shm, -wal)     # Primary thread metadata index, projects, backfill & migration state
├── memories_1.sqlite (+ -shm, -wal)  # Memory extraction jobs & Stage-1 per-thread memory outputs
├── goals_1.sqlite (+ -shm, -wal)     # Long-running thread goals & token/time budgets
├── queue_1.sqlite (+ -shm, -wal)     # Queued user messages per thread (`codex queue`)
├── logs_2.sqlite (+ -wal)            # Structured diagnostic runtime logs indexed by thread_id
├── sessions/
│   └── YYYY/MM/DD/                   # UTC creation date directories
│       └── rollout-YYYY-MM-DDTHH-MM-SS-<uuid>.jsonl
├── archived_sessions/                # Flat directory (NO YYYY/MM/DD nesting!)
│   └── rollout-YYYY-MM-DDTHH-MM-SS-<uuid>.jsonl
├── worktrees/                        # Managed detached Git worktrees (`codex --worktree`)
│   └── <4-hex-hash>/<repo-name>/
├── skills/
│   ├── .system/                      # Auto-unpacked bundled skills (skill-creator, skill-installer, openai-docs, review-agent, imagegen, create-statusline)
│   └── <skill-name>/SKILL.md         # Legacy/Codex-specific user skills (alongside ~/.agents/skills/)
├── memories/ or memories_v2/         # Consolidated Markdown memory summaries (e.g., memory_summary.md)
├── shell_snapshots/                  # Cached login-shell environment snapshots
├── app-server-daemon/                # Daemon PID files & settings.json
├── app-server-control/               # Unix domain socket (`app-server-control.sock`)
└── log/                              # File-based daemon/TUI logs
```

### 3.2 `state_5.sqlite` Schema (Verified via `sqlite3 .schema`)

`state_5.sqlite` is the core thread index (SQLite WAL mode by default). Its primary `threads` table schema in `0.174.0`:

```sql
CREATE TABLE threads (
    id TEXT PRIMARY KEY,                              -- Session/thread UUID
    rollout_path TEXT NOT NULL,                       -- Absolute path to rollout-*.jsonl
    created_at INTEGER NOT NULL,                      -- Unix epoch seconds
    updated_at INTEGER NOT NULL,                      -- Unix epoch seconds
    source TEXT NOT NULL,                             -- 'cli', 'vscode', 'exec', '{"custom":"..."}', etc.
    model_provider TEXT NOT NULL,                     -- e.g., 'openai'
    cwd TEXT NOT NULL,                                -- Canonical realpath workspace path
    title TEXT NOT NULL,                              -- Derived from first user_message event
    sandbox_policy TEXT NOT NULL,                     -- JSON-serialized permission/sandbox profile
    approval_mode TEXT NOT NULL,                      -- e.g., 'on-request', 'never'
    tokens_used INTEGER NOT NULL DEFAULT 0,
    has_user_event INTEGER NOT NULL DEFAULT 0,
    archived INTEGER NOT NULL DEFAULT 0,              -- 0 = active, 1 = archived
    archived_at INTEGER,                              -- Unix epoch seconds when archived
    git_sha TEXT,
    git_branch TEXT,
    git_origin_url TEXT,
    cli_version TEXT NOT NULL DEFAULT '',
    first_user_message TEXT NOT NULL DEFAULT '',
    agent_nickname TEXT,
    agent_role TEXT,
    memory_mode TEXT NOT NULL DEFAULT 'enabled',      -- 'enabled' | 'disabled'
    model TEXT,
    reasoning_effort TEXT,
    agent_path TEXT,
    created_at_ms INTEGER,                            -- Auto-populated via AFTER INSERT trigger if NULL
    updated_at_ms INTEGER,                            -- Auto-populated via AFTER INSERT trigger if NULL
    thread_source TEXT,
    preview TEXT NOT NULL DEFAULT '',                 -- REQUIRED <> '' for interactive picker visibility!
    recency_at INTEGER NOT NULL DEFAULT 0,            -- Auto-populated via AFTER INSERT trigger if 0
    recency_at_ms INTEGER NOT NULL DEFAULT 0,
    history_mode TEXT NOT NULL DEFAULT 'legacy',      -- 'legacy' | 'paginated'
    name TEXT,                                        -- Optional user-assigned session name
    is_pinned INTEGER NOT NULL DEFAULT 0,
    thread_section_id TEXT REFERENCES thread_sections(id) ON DELETE SET NULL,
    section_position INTEGER,
    section_entered_at_ms INTEGER,
    project_id TEXT REFERENCES projects(id) ON DELETE SET NULL,
    originator TEXT,                                  -- e.g., 'codex_cli_rs'
    daybreak_enabled BOOLEAN,
    creator_user_id TEXT,
    creator_account_id TEXT,
    attached_thread_parent_id TEXT
);
```

**Critical Partial Index Governing Session Picker Visibility (`thread/list` & `codex resume`):**

```sql
CREATE INDEX idx_threads_interactive_recency_at_ms
    ON threads(archived, recency_at_ms DESC, id DESC)
    WHERE archived = 0
      AND preview <> ''
      AND attached_thread_parent_id IS NULL
      AND source IN ('cli', 'vscode', '{"custom":"atlas"}', '{"custom":"chatgpt"}');
```

> **Implication for `port_session`:** Any ported session MUST have `archived = 0`, `preview <> ''`, `attached_thread_parent_id IS NULL`, `cwd = realpath(target_dir)`, and `source = "cli"` (not `"exec"`, unless `--include-non-interactive` is passed) to appear in `codex resume` / `codex agents` / Desktop sidebar!

**Companion Tables in `state_5.sqlite`:**
- `backfill_state (id=1, status, last_watermark, last_success_at, updated_at)` — tracks incremental filesystem-to-SQLite rollout indexing (`last_watermark` is e.g. `"sessions/2026/12/11/rollout-2026-12-11T17-00-00-<uuid>.jsonl"`).
- `rollout_migration_state` & `rollout_migration_skipped_rollouts` — tracks `legacy` -> `paginated` rollout migration progress.
- `thread_spawn_edges (parent_thread_id, child_thread_id PRIMARY KEY, status)` — tracks subagent / forked parent-child lineage.
- `thread_dynamic_tools`, `thread_attachments`, `thread_read_receipts`, `projects`, `project_roots`, `thread_sections`, `session_model_ids`, `external_agent_config_imports`.

### 3.3 Other SQLite Databases & `history.jsonl`

- **`memories_1.sqlite`:**
  - `stage1_outputs (thread_id PRIMARY KEY, source_updated_at, raw_memory, rollout_summary, rollout_slug, generated_at, usage_count, last_usage, selected_for_phase2, selected_for_phase2_source_updated_at)`
  - `jobs (kind, job_key, status, worker_id, ownership_token, started_at, finished_at, lease_until, retry_at, retry_remaining, last_error, input_watermark, last_success_watermark)`
  - `consolidation_progress (singleton=1, max_thread_count)`
- **`queue_1.sqlite`:** `queued_items (id, thread_id, payload_json, queue_order, created_at_ms, updated_at_ms)` + `queued_thread_revisions`.
- **`goals_1.sqlite`:** `thread_goals (thread_id, goal_id, objective, status, token_budget, tokens_used, time_used_seconds, created_at_ms, updated_at_ms)`.
- **`history.jsonl`:** Global TUI up-arrow prompt history controlled by `[history] persistence = "save-all" | "none"` and `max_bytes` in `config.toml`:
  ```json
  {"session_id":"01990000-0000-7000-8000-000000000001","ts":1797008402,"text":"Fix the bug in auth.rs"}
  ```

---

## 4. Rollout JSONL Transcript Schema (`rollout-*.jsonl`)

### 4.1 Filename & Envelope (`RolloutLine`)

- **Active path:** `$CODEX_HOME/sessions/YYYY/MM/DD/rollout-YYYY-MM-DDTHH-MM-SS-<uuid>.jsonl` (colons in ISO time replaced by hyphens; UUIDv7 standard, UUIDv4 also accepted).
- **Line envelope (`RolloutLine`):**
  ```typescript
  type KnownRolloutLineType =
    | "session_meta"
    | "turn_context"
    | "response_item"
    | "event_msg"
    | "compacted"
    | "world_state";

  interface RolloutLine {
    timestamp: string; // RFC 3339 UTC millisecond timestamp, e.g. "2026-12-11T17:00:00.000Z"
    ordinal?: number;  // 0, 1, 2, ... (present & strictly monotonic when history_mode == "paginated")
    type: KnownRolloutLineType | (string & {}); // Outbound parsers MUST ignore unrecognized future types!
    payload: SessionMeta | TurnContextItem | ResponseItem | EventMsg | CompactedItem | WorldStatePayload | unknown;
  }
  ```
  > **Forward-Compatibility Requirement for Outbound Readers:** Live `codex-cli 0.174.0` rollouts emit `"type": "world_state"` lines (`{"timestamp": ..., "ordinal": 20, "type": "world_state", "payload": {"full": true, "state": ...}}`) when `deferred_tool_world_state` is active. Outbound parsers must treat `RolloutLine.type` as an open union and skip unknown record types gracefully rather than failing validation.

### 4.2 Canonical Paginated Rollout Example (Verified Output of `codex migrate-rollouts --apply`)

The following 8-line JSONL transcript was verified directly against `codex-cli 0.174.0` (`migrate-rollouts --apply`, `thread/list`, and `thread/resume`):

```jsonl
{"timestamp":"2026-12-11T17:00:00.000Z","ordinal":0,"type":"session_meta","payload":{"session_id":"01990000-0000-7000-8000-000000000001","id":"01990000-0000-7000-8000-000000000001","timestamp":"2026-12-11T17:00:00.000Z","cwd":"/Users/gonzalo.raposo/contribution/port_session","originator":"codex_cli_rs","cli_version":"0.174.0","source":"cli","model_provider":"openai","base_instructions":null,"history_mode":"paginated","git":{"commit_hash":"deadbeef","branch":"main","repository_url":"https://github.com/example/port_session.git"}}}
{"timestamp":"2026-12-11T17:00:01.000Z","ordinal":1,"type":"turn_context","payload":{"turn_id":"turn_01","cwd":"/Users/gonzalo.raposo/contribution/port_session","approval_policy":"on-request","model":"gpt-5.4","summary":"auto","sandbox_policy":{"type":"workspace-write","network_access":false,"exclude_tmpdir_env_var":false,"exclude_slash_tmp":false}}}
{"timestamp":"2026-12-11T17:00:02.000Z","ordinal":2,"type":"response_item","payload":{"type":"message","role":"user","content":[{"type":"input_text","text":"Synthesized user prompt from ported session"}]}}
{"timestamp":"2026-12-11T17:00:03.000Z","ordinal":3,"type":"event_msg","payload":{"type":"task_started","turn_id":"turn_01","started_at":1797008403,"model_context_window":null,"collaboration_mode_kind":"default"}}
{"timestamp":"2026-12-11T17:00:03.000Z","ordinal":4,"type":"event_msg","payload":{"type":"item_completed","thread_id":"01990000-0000-7000-8000-000000000001","turn_id":"turn_01","item":{"type":"UserMessage","id":"item-1","content":[{"type":"text","text":"Synthesized user prompt from ported session","text_elements":[]}]},"completed_at_ms":1797008403000}}
{"timestamp":"2026-12-11T17:00:04.000Z","ordinal":5,"type":"response_item","payload":{"type":"message","role":"assistant","content":[{"type":"output_text","text":"Synthesized assistant reply from ported session"}]}}
{"timestamp":"2026-12-11T17:00:05.000Z","ordinal":6,"type":"event_msg","payload":{"type":"item_completed","thread_id":"01990000-0000-7000-8000-000000000001","turn_id":"turn_01","item":{"type":"AgentMessage","id":"item-2","content":[{"type":"Text","text":"Synthesized assistant reply from ported session"}]},"completed_at_ms":1797008405000}}
{"timestamp":"2026-12-11T17:00:05.000Z","ordinal":7,"type":"event_msg","payload":{"type":"task_complete","turn_id":"turn_01","last_agent_message":null,"completed_at":1797008405}}
```

*(In `"legacy"` mode without `ordinal`, lines 3–4 and 6–7 can simply be `{"type":"event_msg","payload":{"type":"user_message","message":"..."}}` and `{"type":"event_msg","payload":{"type":"agent_message","message":"..."}}`—both hydrate `preview` and `turns` cleanly in `0.174.0`!)*

### 4.3 `RolloutItem` Payload Variants & Responses API Wire Invariants

1. **`session_meta` (MUST be Line 0):**
   - `id` (`string`, UUID) & `session_id` (`string`, UUID — matches `id` in paginated schema)
   - `timestamp` (`string`, RFC 3339 UTC)
   - `cwd` (`string`, **canonical `realpath`** absolute directory path)
   - `originator` (`string`, e.g., `"codex_cli_rs"`, `"codex_exec"`, `"codex_vscode"`)
   - `cli_version` (`string`, e.g., `"0.174.0"`)
   - `source` (`"cli"` | `"vscode"` | `"exec"` | `{"subagent": ...}` | `{"custom": ...}`)
   - `model_provider` (`string`, e.g., `"openai"`)
   - `base_instructions` (`null` or `{"text": "...", "provenance": ...}`)
   - `history_mode` (`"legacy"` | `"paginated"`, omitted in older legacy rollouts)
   - `forked_from_id` (`string | null`, optional parent session UUID when created by `codex fork`)
   - `git` (`{"commit_hash": string | null, "branch": string | null, "repository_url": string | null}`)
2. **`turn_context`:**
   - `turn_id` (`string`), `cwd` (`string`, canonical `realpath`), `model` (`string`), `effort` / `summary` (`string`)
   - `approval_policy` (`"on-request"` | `"never"` | `"untrusted"` | `{"granular": ...}`)
   - `sandbox_policy` (`{"type": "workspace-write" | "read-only" | "danger-full-access", ...}`)
   - `permission_profile` (resolved filesystem/network ruleset)
3. **`response_item` (Model-Visible Responses API Items — All 18 Variants in `v2.schemas.json`):**
   - **Conversational & Inter-Agent (2):**
     1. `message`: `{"type": "message", "role": "user" | "assistant" | "developer", "content": [{"type": "input_text", "text": "..."} | {"type": "output_text", "text": "..."} | {"type": "input_image", "image_url": "..."}], "phase"?: "commentary" | "final_answer"}`
     2. `agent_message`: Inter-agent collaboration payload (`author`, `recipient`, `content`)
   - **Reasoning (1):**
     3. `reasoning`: `{"type": "reasoning", "summary": [{"type": "summary_text", "text": "..."}], "content"?: [...], "encrypted_content"?: "..."}` *(OpenAI-native only—never synthesize for foreign agents; see Wire Invariant #1 below!)*
   - **Tool Calls & Outputs (8):**
     4. `function_call`: `{"type": "function_call", "name": "shell_command" | "exec_command" | ..., "arguments": "{...}", "call_id": "call_..."}` (`arguments` MUST be a JSON-serialized string)
     5. `function_call_output`: `{"type": "function_call_output", "call_id": "call_...", "output": "..." | FunctionCallOutputContentItem[]}`
     6. `custom_tool_call`: Grammar/freeform tool invocation such as `apply_patch` or JS `exec` (`{"type": "custom_tool_call", "name": "apply_patch", "input": "*** Begin Patch...", "call_id": "call_..."}`)
     7. `custom_tool_call_output`: `{"type": "custom_tool_call_output", "call_id": "call_...", "output": "..." | FunctionCallOutputContentItem[]}`
     8. `local_shell_call`
     9. `tool_search_call`
     10. `tool_search_output`
     11. `web_search_call`
   - **Media, Tool Declarations, Compaction & Fallback (7):**
     12. `image_generation_call`
     13. `additional_tools` (`role: "developer"`, dynamic tool namespaces)
     14. `compaction` (`encrypted_content`)
     15. `compaction_trigger`
     16. `context_compaction`
     17. `configuration_update` (`reasoning`)
     18. `other` (forward-compatibility catch-all variant)
4. **`event_msg` (UI Projection, Picker Indexing & Telemetry):**
   - Legacy UI events: `user_message` (`{"type": "user_message", "message": "..."}`), `agent_message` (`{"type": "agent_message", "message": "..."}`), `agent_reasoning` (`{"type": "agent_reasoning", "text": "..."}`).
   - Paginated/Lifecycle events: `task_started`, `item_completed` (`UserMessage`, `AgentMessage`, etc.), `task_complete`, `token_count`, `turn_aborted`.
5. **`compacted` (Context Compression Checkpoint):**
   - `{"message": "...", "replacement_history": [ResponseItem, ...]}` (or `window_id` in paginated compaction). On resume, Codex scans backward to the latest `compacted` entry, seeds model context with `replacement_history`, and replays only subsequent `response_item` entries.
6. **`world_state` (Deferred Tool / Environment State Snapshot):**
   - `{"full": true | false, "state": {...}}` — captures incremental or full tool/environment state deltas alongside paginated turns.

#### Critical OpenAI Responses API Wire Invariants on Resume (`POST /v1/responses`)

Verified via `CODEX_ROLLOUT_TRACE_ROOT` inspection of live `codex exec resume <UUID>` requests: Codex always calls `POST /v1/responses` statelessly with `"store": false` and `"include": ["reasoning.encrypted_content"]`. Any synthesized rollout MUST obey three strict wire invariants:

1. **Foreign `reasoning` `response_item` Prohibition (HTTP 400 Hazard):**
   - Codex forwards `response_item` `"type": "reasoning"` records verbatim into `request.input[]`. Under `"store": false`, OpenAI's Responses API rejects `reasoning` input items that lack a valid OpenAI-issued cryptographic `encrypted_content` blob (`400 Bad Request`).
   - **Rule:** When porting from Claude Code (`thinking`) or Antigravity (`thought`), **never** write `response_item` `"type": "reasoning"`. Emit foreign thinking **only** as UI-level `event_msg` (`{"type": "agent_reasoning", "text": "..."}`)—which populates UI history without entering `request.input[]`—or fold concise notes into `response_item` `message` (`role: "assistant"`, `phase: "commentary"`).
2. **Mandatory Non-Empty `call_id` (Null/Empty `call_id` Bypasses Sanitizer -> HTTP 400):**
   - Although `FunctionCallOutputResponseItem` in `v2.schemas.json` types `call_id` as `string | null`, Codex's internal orphan sanitizer only filters unmatched `function_call_output` items when `call_id` is a non-null, non-empty string. A `null`, omitted, or `""` `call_id` passes straight into `POST /v1/responses` `input[]` and fails with `400 Bad Request`.
3. **Variant-Strict 1:1 `call_id` Bijection, Stringified `arguments`, & Pair-Atomic Windowing:**
   - `function_call` (`arguments` MUST be `JSON.stringify(args_obj)`, **not** a raw JSON object) must pair 1:1 by non-empty `call_id` with `function_call_output` (whose `output` must be a `string` or `FunctionCallOutputContentItem[]` limited to `input_text`, `input_image`, `input_audio`, `encrypted_content`—never Claude `text`/`image` blocks).
   - `custom_tool_call` (`input`: raw string) must pair 1:1 by `call_id` with `custom_tool_call_output`. Cross-variant pairing (e.g., `custom_tool_call` + `function_call_output` with the same `call_id`) causes Codex to **silently delete the real output** and synthesize `{"type": "custom_tool_call_output", "call_id": "...", "output": "aborted"}`!
   - History windowing/truncation MUST never split a call/output pair: an unpaired `function_call` receives synthetic `"output": "aborted"`, while an orphan `function_call_output` (with non-empty `call_id`) is **silently dropped**.

#### Outbound Export Hazard — Synthetic Codex Scaffolding Inside `response_item`

In live `0.174.0` rollouts, Codex persists its own runtime scaffolding directly as `response_item` `message` entries in `rollout-*.jsonl`:
- `<INSTRUCTIONS>...</INSTRUCTIONS>` (`AGENTS.md` bundle, persisted as `role: "user"`)
- `<environment_context>...</environment_context>` (`cwd`, `shell`, `filesystem`, persisted as `role: "user"`)
- `<skills_instructions>...</skills_instructions>`, `<multi_agent_role>...</multi_agent_role>`, `<multi_agent_mode>...</multi_agent_mode>` (persisted as `role: "developer"`)

**Outbound Rule:** When exporting a Codex session to another agent, `port_session` MUST strip Codex harness/developer scaffolding messages (identifiable via `internal_chat_message_metadata_passthrough.content_item_kinds` != `["user.text"]` / provenance `type: "harness" | "tool"`, or by XML envelope prefixes `<INSTRUCTIONS>`, `<environment_context>`, `<skills_instructions>`, `<multi_agent_`) so stale Codex system prompts and skill catalogs are not injected as fake user/developer messages in the target agent.

---

## 5. Session Porting Mechanics, Empirical Verification & Worktrees

### 5.1 Live Sandbox Verification Matrix (`codex-cli 0.174.0`)

We empirically tested synthesized rollout scenarios in an isolated `CODEX_HOME` (`/tmp/codex_probe`):

| Scenario | SQLite Pre-Populated? | Included `event_msg` (`user_message`)? | `codex resume <UUID>` / `thread/resume` | `codex resume` Picker / `thread/list` | `codex archive` / `unarchive` / `delete` |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **1. Fresh `CODEX_HOME`** | No (`backfill` runs initial scan) | Yes | **PASS** (hydrates model history + UI `turns`) | **PASS** (`preview` populated) | **PASS** |
| **2. Existing `state_5.sqlite` (path > `last_watermark`)** | No manual SQL; auto-backfilled on startup | **No** (only `response_item`) | **PASS** (model context loads, but `turns: []`) | **FAIL (Hidden!)** (`preview == ""` excluded by index) | **PASS** |
| **3. Existing `state_5.sqlite` (path > `last_watermark`)** | No manual SQL; auto-backfilled on startup | **Yes** | **PASS** (full `turns` + model context) | **PASS** (auto-indexed on daemon/CLI start) | **PASS** |
| **4. `migrate-rollouts --thread <UUID> --apply`** | Before vs. After `app-server` backfill | Yes | Fails if run *before* SQLite row exists (`missing_sqlite_metadata`); **PASS** after backfill or SQLite insert | **PASS** (`history_mode` upgraded to `"paginated"`) | **PASS** |
| **5. Foreign `response_item` `reasoning` (`encrypted_content: null`) or `call_id: null`** | Auto-backfilled | Yes | **FAIL (`400 Bad Request`)** on `POST /v1/responses` turn submission | **PASS** | **PASS** |

### 5.2 Recommended Porting Strategy (Inbound -> Codex)

To port a foreign session (from Claude Code or Antigravity) into Codex so that `codex resume <UUID>`, the interactive `codex resume` picker, and subsequent `POST /v1/responses` turns all succeed:

1. **Canonicalize Target Workspace Path (`REAL_CWD = realpath(target_dir)`):**
   - Mandatory on macOS (e.g., `/tmp/...` -> `/private/tmp/...`, `/var/...` -> `/private/var/...`) and symlinked repos so `threads.cwd` matches `codex resume` CWD filtering and `[projects."<REAL_CWD>"]` trust entries.
2. **Generate a UUIDv7 (or UUIDv4)** `<UUID>` and use the **current UTC timestamp** `<NOW>` for the directory and filename (`~/.codex/sessions/YYYY/MM/DD/rollout-YYYY-MM-DDTHH-MM-SS-<UUID>.jsonl`). Using `<NOW>` guarantees the relative path sorts **after** `backfill_state.last_watermark`, triggering automatic SQLite indexing on the next `codex` invocation without direct SQLite writes.
3. **Write `session_meta` (Line 0)** with `"source": "cli"`, `"originator": "codex_cli_rs"`, `"cwd": "<REAL_CWD>"`, and `"git": {"commit_hash": "...", "branch": "...", "repository_url": "..."}`.
4. **Write `turn_context`** establishing `"cwd": "<REAL_CWD>"`, `model`, `approval_policy`, and `sandbox_policy`.
5. **Emit Wire-Safe Paired `response_item` + `event_msg` Records** for every ported turn:
   - **User turn:** `response_item` (`role: "user"`, `input_text`) **AND** `event_msg` (`{"type": "user_message", "message": "..."}`).
   - **Foreign reasoning / thinking:** `event_msg` (`{"type": "agent_reasoning", "text": "..."}`) **ONLY**—never `response_item` `"type": "reasoning"`.
   - **Tool calls & outputs:** Pair-atomic `function_call` (`arguments`: `JSON.stringify(args)`, non-empty `call_id`) + `function_call_output` (matching non-empty `call_id`, `output` as `string` or `input_text`/`input_image` items). For interrupted source tool calls lacking an output, synthesize a matching `function_call_output` (`output: "interrupted prior to session port"`).
   - **Assistant turn:** `response_item` (`role: "assistant"`, `output_text`) **AND** `event_msg` (`{"type": "agent_message", "message": "..."}`).
6. **Ensure Project Trust If `.codex/` Customizations Exist:**
   - If the port writes `<REAL_CWD>/.codex/config.toml` or `<REAL_CWD>/.codex/hooks.json`, verify or set `[projects."<REAL_CWD>"] trust_level = "trusted"` in `~/.codex/config.toml` (with user consent), because unmarked repos silently ignore `.codex/` and interactive `codex resume` has **no** `--trust` flag.
7. **Resume Command:** Launch `codex -C <REAL_CWD> resume <UUID>` (interactive TUI) or `codex exec -C <REAL_CWD> resume [--trust] <UUID> "<followup>"` (headless).
   - *Alternative App-Server API:* `app-server` also exposes `thread/start` + `thread/injectItems` (raw `ResponseItem[]` injection, subject to the same Responses API wire invariants) and `thread/resume` / `thread/fork` with an explicit `path` parameter (`ThreadResumeParams.path`).

### 5.3 Managed Git Worktrees (`--worktree`), Linked Worktree Caveats & Session Cleanup

- **Worktree Location & Naming:** Passing `codex --worktree` (or `codex resume --worktree`, `codex fork --worktree`) creates a detached-HEAD Git worktree outside the repo at:
  ```text
  $CODEX_HOME/worktrees/<4-char-hash>/<repo-basename>
  ```
  (e.g., `~/.codex/worktrees/3f9a/port_session`).
- **Worktree Initialization Details:**
  - Created via `git worktree add --detach` at `HEAD` so local branch names are not polluted.
  - On macOS, Codex writes `.metadata_never_index` inside the worktree root to prevent Spotlight indexing spikes.
  - **`.worktreeinclude`:** If `<repo>/.worktreeinclude` exists (gitignore-style glob patterns), matching gitignored files (e.g., `.env`, `.env.local`) are automatically copied from the source repo into the new managed worktree.
- **Critical Linked Git Worktree Hook Blind Spot:**
  - Inside **any** linked Git worktree (`git worktree add` or `--worktree`), Codex loads `<worktree>/.codex/config.toml` non-hook settings (`developer_instructions`, `[mcp_servers.*]`) when trusted, **but resolves project hooks exclusively from `<main_repo_root>/.codex/hooks.json`** (via `--git-common-dir`)!
  - Both `<worktree>/.codex/hooks.json` and `[[hooks.*]]` inside `<worktree>/.codex/config.toml` are **100% silently ignored with zero warnings**, even when both `<main_repo_root>` and `<worktree>` have `trust_level = "trusted"`. Worktree-targeted hook ports must therefore use `<main_repo_root>/.codex/hooks.json`, user `$CODEX_HOME/hooks.json`, or a plugin.
- **Cleanup Behavior (`archive` / `delete`):**
  - `codex archive <SESSION>` relocates `sessions/YYYY/MM/DD/rollout-<TS>-<UUID>.jsonl` -> `archived_sessions/rollout-<TS>-<UUID>.jsonl` and sets `threads.archived = 1`, `threads.archived_at = <epoch>`.
  - `codex delete [--force] <SESSION>` unlinks the rollout `.jsonl` file and deletes the `threads` row in `state_5.sqlite` (`ON DELETE CASCADE` cleans up `thread_dynamic_tools`, `thread_attachments`, `guardian_review_feedback`). Managed worktrees under `~/.codex/worktrees/` are tracked separately by workspace/desktop cleanup policies rather than automatically force-deleted if uncommitted changes exist.

---

## 6. Environment & Customization Surface

### 6.1 Instructions & Rules (`AGENTS.md` Hierarchy & Truncation Hazards)

Codex constructs its instruction chain at session start as follows (empirically verified via `codex debug prompt-input` on `0.174.0`):

1. **Global User Scope (`$CODEX_HOME` — Exempt From `project_doc_max_bytes`):**
   - Checks `~/.codex/AGENTS.override.md` first; **only if `AGENTS.override.md` does not exist** on disk does Codex load `~/.codex/AGENTS.md` (at most **one** global file).
   - **Global Byte-Cap Exemption:** `~/.codex/AGENTS{.override,}.md` does **not** count toward `project_doc_max_bytes` (e.g., a 30 KiB `~/.codex/AGENTS.md` + 10 KiB `<repo>/AGENTS.md` delivers all 40 KiB intact under the default 32 KiB cap).
   - Plus optional `instructions` / `developer_instructions` strings in `config.toml`.
2. **Project Directory Walk (Git Root -> `cwd` — Loaded Even If Project Is Untrusted/Unmarked):**
   - Walks downward from project/Git root to `cwd`. In **each** directory along the path, selects **at most one** existing file in priority order:
     1. `AGENTS.override.md`
     2. `AGENTS.md`
     3. Each filename in `project_doc_fallback_filenames = [...]` (configured in `config.toml`, e.g., `["CLAUDE.md", ".agents.md", "TEAM_GUIDE.md"]`—note that if `project_doc_fallback_filenames` is set inside `<repo>/.codex/config.toml`, it only takes effect if the project is trusted!).
   - **Critical Empty-Override Mute Hazard:** A **0-byte (`""`) or whitespace-only (`"   \n\t\n"`) `AGENTS.override.md` does NOT fall back to `AGENTS.md`**—it acts as an intentional mute switch that completely suppresses `AGENTS.md` and fallback files in that directory! If `<repo>/AGENTS.override.md` exists (even empty) and `port_session` writes ported instructions/memories into `<repo>/AGENTS.md`, **100% of `<repo>/AGENTS.md` will be silently ignored**. `port_session` must check for `AGENTS.override.md` before writing `AGENTS.md` and warn the user.
3. **Silent 32 KiB Tail-Truncation Hazard (`project_doc_max_bytes`):**
   - Project files discovered during the root -> `cwd` walk are concatenated root-first inside a `role: "user"` `<INSTRUCTIONS>` block and capped by `project_doc_max_bytes` in `config.toml` (default: `32768` bytes / 32 KiB).
   - **Overflow Behavior:** When combined project docs exceed `project_doc_max_bytes`, Codex **silently slices off everything past byte 32,768 mid-line with zero warning**. Because deeper subdirectory `AGENTS.md` files and durable memories appended to the end of `<repo>/AGENTS.md` sit at the tail, they are **destroyed first**! `port_session` must compute total UTF-8 byte length across the root -> `cwd` chain and either warn/raise `project_doc_max_bytes` (via user config / `-c project_doc_max_bytes=<N>`) or place critical instructions ahead of bulk content.
4. **Runtime Context Injection:** Codex injects `<environment_context>` (`<cwd>`, `<shell>`, `<current_date>`, `<timezone>`, `<filesystem><workspace_roots>...`) as a structured `role: "user"` message prior to user turns.

### 6.2 Configuration Layers, Project Trust Gate & Profiles (`config.toml`)

**7-Layer Precedence Order (Highest to Lowest — Verified via `ConfigLayerSource` in `v2.schemas.json`):**
1. CLI flags (`-m`, `-s`, `-a`, `--enable`, etc.) and `-c key=value` (`sessionFlags`)
2. Project config `.codex/config.toml` walking root -> `cwd`, closest wins (**loaded ONLY if project is explicitly trusted**)
3. Profile v2 file `$CODEX_HOME/<profile>.config.toml` (selected via `-p / --profile <profile>`) or legacy `[profiles.<name>]`
4. User config `$CODEX_HOME/config.toml` (`~/.codex/config.toml`)
5. Enterprise Cloud-managed config (`enterpriseManaged`)
6. System / MDM managed config (`/etc/codex/config.toml`, `/etc/codex/managed_config.toml`, macOS MDM)
7. Packaged defaults (`packagedDefaults`)

#### Project Trust Gate & Mandatory `realpath` Canonicalization

- **Default Unmarked State Disables `.codex/`:** When `<target_repo>` has no `[projects."<path>"]` entry in `~/.codex/config.toml` (the normal case when porting into a repo previously used only with Claude Code or Antigravity), `config/read` marks the `.codex/` project layer as **disabled**:
  - **Ignored when unmarked/untrusted:** `<repo>/.codex/config.toml` (including `[mcp_servers.*]`, `developer_instructions`, `project_doc_fallback_filenames`), `<repo>/.codex/hooks.json`, and `<repo>/.codex/rules/`.
  - **Still loaded when unmarked/untrusted:** `<repo>/AGENTS.md` (`AGENTS.override.md`) and `<repo>/.agents/skills/<name>/SKILL.md`!
- **Mandatory `realpath` Key Matching:** Codex matches `[projects."<path>"]` keys strictly against the canonical `realpath` of the directory (and in linked Git worktrees, checks `[projects."<realpath(main_repo_root)>"]` or `[projects."<realpath(worktree)>"]`). On macOS, writing `[projects."/tmp/repo"]` fails completely because Codex resolves `/private/tmp/repo`.

**Core `config.toml` Schema & Project Trust:**

```toml
#:schema https://developers.openai.com/codex/config-schema.json

model = "gpt-5.4"
model_provider = "openai"
model_reasoning_effort = "high"          # "minimal" | "low" | "medium" | "high" | "xhigh" (model-dependent)
model_reasoning_summary = "auto"         # "auto" | "concise" | "detailed" | "none"
model_verbosity = "medium"               # "low" | "medium" | "high"
approval_policy = "on-request"           # "on-request" | "never" | { granular = { sandbox_approval = true, rules = true, mcp_elicitations = true, request_permissions = false, skill_approval = false } }
sandbox_mode = "workspace-write"         # "read-only" | "workspace-write" | "danger-full-access"
instructions = "Global baseline instructions"
developer_instructions = "Injected developer-role instructions"
project_doc_fallback_filenames = ["CLAUDE.md", ".agents.md"]
project_doc_max_bytes = 65536
notify = ["python3", "/Users/me/.codex/notify.py"]  # User-level ONLY (ignored in .codex/config.toml)

[sandbox_workspace_write]
writable_roots = ["/extra/writable/path"]
network_access = false
exclude_slash_tmp = false
exclude_tmpdir_env_var = false

[history]
persistence = "save-all"                 # "save-all" | "none"
max_bytes = 104857600

[features]
hooks = true
plugins = true
memories = true

# Path key MUST be canonical realpath!
[projects."/Users/gonzalo.raposo/contribution/port_session"]
trust_level = "trusted"                  # "trusted" | "untrusted"
```

> **Execpolicy `.rules` Files:** Codex also loads Starlark-like command execution policy `.rules` files from `~/.codex/rules/` and **trusted** `<repo>/.codex/rules/` (bypassable via `--ignore-rules` on `codex exec`).

### 6.3 Skills (`SKILL.md`)

Codex implements the portable **Agent Skills** specification with progressive disclosure (only `name`, `description`, and `path` are injected at startup; full `SKILL.md` is read on activation or `$skill-name` mention). Notably, `<repo>/.agents/skills/` is discovered **even when the project is unmarked/untrusted**.

**4 Discovery Scopes (`SkillScope` in `v2.schemas.json`):**
1. **`repo`:** `<dir>/.agents/skills/<name>/SKILL.md` (preferred cross-vendor path) and `<dir>/.codex/skills/<name>/SKILL.md` walking from repo root to `cwd`.
2. **`user`:** `~/.agents/skills/<name>/SKILL.md` (preferred) and `$CODEX_HOME/skills/<name>/SKILL.md`.
3. **`admin`:** `/etc/codex/skills/<name>/SKILL.md`.
4. **`system`:** `$CODEX_HOME/skills/.system/<name>/SKILL.md` (auto-materialized by Codex on startup: `skill-creator`, `skill-installer`, `openai-docs`, `review-agent`, `imagegen`, `create-statusline`).

*(Additional roots can be registered dynamically via `skills/extraRoots/set`, and individual skills enabled/disabled by name or path in `config.toml`.)*

**Skill Directory & `SKILL.md` Format:**
```text
<skill-name>/
├── SKILL.md          # Required: YAML frontmatter (`name`, `description`) + Markdown body
├── SKILL.json        # Optional: UI/interface metadata (`interface.short_description`, icons)
├── agents/           # Optional: openai.yaml / subagent display & invocation config
├── scripts/          # Optional: helper executables
├── references/       # Optional: deep reference docs loaded on demand
└── assets/           # Optional: templates/static files
```

### 6.4 Plugins (`codex plugin` — Agent Plugins v1 & Legacy `.codex-plugin`)

Plugins are enabled by default in `0.174.0` (`features.plugins = true`) and bundle **skills**, **MCP servers**, **hooks**, **apps**, and **scheduled tasks**.

- **Portable Agent Plugins v1 Layout (Recommended in 2026):**
  ```text
  my-plugin/
  ├── plugin.json           # Root manifest ($schema: https://agent-plugins.org/schemas/1.0.0/plugin.schema.json)
  ├── mcp.json              # Bundled MCP servers ($schema: https://agent-plugins.org/schemas/1.0.0/mcp.schema.json)
  ├── skills/<name>/SKILL.md
  └── hooks/hooks.json      # Referenced via extensions["com.openai"].hooks or auto-discovered
  ```
  Example `plugin.json`:
  ```json
  {
    "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
    "name": "my-plugin",
    "version": "1.0.0",
    "description": "Portable agent plugin",
    "extensions": {
      "com.openai": {
        "hooks": "./hooks/hooks.json"
      }
    }
  }
  ```
- **Legacy Compatibility Layout:** `.codex-plugin/plugin.json` + `.mcp.json` + `skills/` + `hooks/hooks.json`.
- **Runtime Env Vars Provided to Plugins:** `PLUGIN_ROOT`, `PLUGIN_DATA` (plus compatibility alias `CLAUDE_PLUGIN_ROOT`).
- **Marketplaces:** Configured in `config.toml` under `[marketplaces.<name>]` or via `codex plugin marketplace add <local-path | owner/repo | git-url>` and installed via `codex plugin add <plugin>@<marketplace>`.

### 6.5 Lifecycle Hooks (`hooks.json` & `[[hooks.<Event>]]`)

Hooks are `stable` and **enabled by default** (`features.hooks = true`) in `codex-cli 0.174.0`.

- **Configuration Locations (`HookSource`):**
  - User: `$CODEX_HOME/hooks.json` or inline `[[hooks.<Event>]]` array-of-tables in `$CODEX_HOME/config.toml`
  - Project (**trusted main repository root only**): `<main_repo_root>/.codex/hooks.json` or inline `[[hooks.<Event>]]` in `<main_repo_root>/.codex/config.toml` (**Warning:** Linked Git worktrees completely ignore `<worktree>/.codex/hooks.json` and `<worktree>/.codex/config.toml` `[[hooks.*]]`!)
  - Plugin: `<plugin>/hooks/hooks.json`
  - Managed: System / MDM / Enterprise Cloud requirements
- **14 Lifecycle Events & Casing Conventions:**
  - **`hooks.json` & `config.toml` require `PascalCase`** (matching Claude Code event names), whereas JSON-RPC `HookEventName` in `v2.schemas.json` serializes as `camelCase` (`preToolUse`, `sessionStart`, etc.) and internal Rust identifiers use `snake_case` (`pre_tool_use`):
  - Session & Subagent: `SessionStart`, `SessionEnd`, `SubagentStart`, `SubagentStop`
  - Turn & Prompt: `UserPromptSubmit`, `Stop`, `Interrupt`
  - Model & Context: `PreModelRequest`, `PostModelRequest`, `PreCompact`, `PostCompact`
  - Tool & Permissions: `PreToolUse`, `PermissionRequest`, `PostToolUse`
- **4 Handler Types (`ConfiguredHookHandler` in `v2.schemas.json`):**
  1. `"command"`: `{ "type": "command", "command": "...", "commandWindows"?: "...", "async": false, "timeoutSec"?: 30, "onFailure"?: "continue" | "block", "statusMessage"?: "...", "additionalContextLimit"?: 2500 }`
  2. `"mcp_tool"`: `{ "type": "mcp_tool", "server": "...", "tool": "...", "input": {...}, "timeoutSec"?: 30, "onFailure"?: "continue" | "block", "additionalContextLimit"?: 2500 }`
  3. `"prompt"`: `{ "type": "prompt" }`
  4. `"agent"`: `{ "type": "agent" }`
- **Schema Examples (`hooks.json` vs. Inline `config.toml` Array-of-Tables):**
  ```json
  // hooks.json (PascalCase event keys)
  {
    "hooks": {
      "PreToolUse": [
        {
          "matcher": "^(Bash|shell_command|exec_command)$",
          "hooks": [
            {
              "type": "command",
              "command": "python3 /abs/path/guard.py",
              "async": false,
              "timeoutSec": 15,
              "onFailure": "block"
            }
          ]
        }
      ]
    }
  }
  ```
  ```toml
  # Inline config.toml MUST use [[hooks.<PascalCaseEvent>]] array-of-tables syntax (NOT [hooks.PreToolUse])
  [[hooks.PreToolUse]]
  matcher = "^(Bash|shell_command|exec_command)$"

  [[hooks.PreToolUse.hooks]]
  type = "command"
  command = "python3 /abs/path/guard.py"
  async = false
  timeout_sec = 15
  on_failure = "block"
  ```
- **Two-Stage Hook Trust Model (`HookTrustStatus`: `managed` | `trusted` | `untrusted` | `modified`):**
  Project-local hooks must pass **two sequential security gates**:
  1. **Gate 1 — Project Trust (`[projects."<realpath(main_repo_root)>"] trust_level = "trusted"`):** Without project trust, `<main_repo_root>/.codex/hooks.json` is not even loaded (`hooks/list` returns `[]`). **`--dangerously-bypass-hook-trust` CANNOT bypass Gate 1!**
  2. **Gate 2 — Per-Hook SHA-256 Definition Trust:** Every non-managed hook handler is hashed by exact definition. New (`untrusted`) or edited (`modified`) hooks are **skipped** at runtime until reviewed and approved interactively via `/hooks` in the TUI—or bypassed for a single invocation via `--dangerously-bypass-hook-trust` (which does not persist trust).

### 6.6 MCP Servers (`[mcp_servers.<name>]`) & Secret Scope Isolation

Verified directly via `codex mcp add` and `codex mcp list --json` in `0.174.0`:

```toml
# Stdio MCP server
[mcp_servers.my_stdio]
command = "npx"
args = ["-y", "@upstash/context7-mcp"]
env_vars = ["PASSTHROUGH_VAR"]        # Inherited from host env WITHOUT storing secret on disk!
cwd = "/optional/working/dir"
enabled = true
startup_timeout_sec = 20              # Default: 10
tool_timeout_sec = 90                 # Default: 60
enabled_tools = ["resolve-library-id", "get-library-docs"]
disabled_tools = []

[mcp_servers.my_stdio.env]
NON_SECRET_FLAG = "true"

# Streamable HTTP MCP server
[mcp_servers.my_http]
url = "https://mcp.example.com/mcp"
bearer_token_env_var = "MCP_TOKEN"    # Reads Bearer token from host env var at runtime
http_headers = { "X-Custom" = "val" }
env_http_headers = { "X-Api-Key" = "API_KEY_ENV_VAR" } # Header value read from host env var
enabled = true
```

#### Critical Security Rules When Porting MCP Servers Into Codex

1. **Strict Scope Preservation (Never Leak User MCP Configs Into `<repo>/.codex/config.toml`):**
   - `codex mcp add` writes exclusively to user-scoped `$CODEX_HOME/config.toml` (it has no project-scope flag).
   - User-scoped source MCP servers (e.g., from Claude Code `~/.claude.json` or Antigravity `~/.gemini/config/mcp_config.json`) frequently contain personal API keys or tokens and **MUST ONLY** be written to user scope: `$CODEX_HOME/config.toml`, an isolated profile `$CODEX_HOME/<port-profile>.config.toml` (`chmod 0600`, loaded via `-p <port-profile>`), or ephemeral `-c` CLI flags—**never** `<repo>/.codex/config.toml` where secrets could be committed to Git.
   - Only repository-scoped source MCP configs (e.g., `<repo>/.mcp.json`) may be translated to `<repo>/.codex/config.toml` (which also requires `[projects."<realpath>"] trust_level = "trusted"` in `~/.codex/config.toml` to load).
2. **Preserve Env-Var Indirection (Never Dereference `${VAR}` Secrets):**
   - Translate source `${VAR}` / `$VAR` references into Codex's native indirection fields—`env_vars = ["VAR"]` (stdio), `bearer_token_env_var = "VAR"` (HTTP `Authorization: Bearer ${VAR}`), and `env_http_headers = { "Header-Name" = "VAR" }` (HTTP custom headers)—never resolving runtime environment values into plaintext TOML!

---

## 7. Memory Files & Built-In External Agent Import

### 7.1 Persistent Memory System (`memories` / Memory v2)

Codex has two distinct persistent instruction/memory mechanisms:

1. **Explicit Static Instructions:** `~/.codex/AGENTS.md` (and `<repo>/AGENTS.md`), edited directly by the user or agent.
2. **Automated Cross-Session Memory Pipeline (`[features] memories = true`):**
   - `stable` in `0.174.0` (opt-in via `codex features enable memories`).
   - **Stage 1 (`memories_1.sqlite -> stage1_outputs`):** Background worker (`jobs` table) processes completed session rollouts into per-thread `raw_memory`, `rollout_summary`, and `rollout_slug`. Individual threads can opt out via `threads.memory_mode = 'disabled'` (`thread/memoryMode/set`).
   - **Stage 2 Consolidation (`memories_v2/memory_summary.md` / `memories/`):** Synthesizes selected Stage-1 outputs into a bounded (<10 KiB) Markdown summary (`memory_summary.md`) injected into the developer prompt of future threads (inspectable via `thread/memory/read` and `memory/status`, resettable via `memory/reset`).

### 7.2 Native External Agent Migration Protocol (`ExternalAgentConfig`)

Inspection of `v2.schemas.json` and `state_5.sqlite` (`external_agent_config_imports`) revealed that Codex `0.174.0` has native app-server RPC methods (`externalAgentConfig/detect`, `externalAgentConfig/import`) and an `external_agent_memory_import` feature flag (`under development`) supporting 10 migration item types:
`AGENTS_MD`, `CONFIG`, `SKILLS`, `PLUGINS`, `MCP_SERVER_CONFIG`, `SUBAGENTS`, `HOOKS`, `COMMANDS`, `MEMORY`, and `SESSIONS`.

---

## 8. Actionable Takeaways for `port_session`

| Capability | Outbound (Codex -> Other Agent) | Inbound (Other Agent -> Codex) |
| :--- | :--- | :--- |
| **Transcripts** | Read `$CODEX_HOME/sessions/YYYY/MM/DD/rollout-*.jsonl` (or `archived_sessions/`). Tolerate `world_state` and unknown future `RolloutLine.type` values. Respect latest `compacted.replacement_history`; **strip synthetic Codex scaffolding `response_item` messages** (`<INSTRUCTIONS>`, `<environment_context>`, `<skills_instructions>`, `<multi_agent_*>` / non-`user.text` provenance) before mapping `message`, `reasoning`, `function_call`/`output`, and `custom_tool_call`/`output`. | Canonicalize `REAL_CWD = realpath(cwd)`. Write `$CODEX_HOME/sessions/<NOW_YYYY>/<NOW_MM>/<NOW_DD>/rollout-<NOW_TS>-<UUID>.jsonl` with `session_meta` (`source: "cli"`, `cwd: REAL_CWD`), `turn_context`, and paired `response_item` + `event_msg` (`user_message`/`agent_message`). **Wire rules:** (1) map foreign thinking **only** to `event_msg` `agent_reasoning` (never `response_item` `reasoning`); (2) enforce pair-atomic 1:1 non-empty `call_id` matching within `function_call`/`function_call_output` (`arguments` JSON-stringified) and `custom_tool_call`/`custom_tool_call_output`. Resume via `codex -C <REAL_CWD> resume <UUID>`. |
| **Rules** | Read `~/.codex/AGENTS{.override,}.md` + root-to-CWD `AGENTS{.override,}.md` + `project_doc_fallback_filenames` + `config.toml` `instructions`/`developer_instructions`. | Check if `<dir>/AGENTS.override.md` exists first (**even a 0-byte/whitespace `AGENTS.override.md` mutes `AGENTS.md`!**). Write `<repo>/AGENTS.md` (loaded even when repo is untrusted), verify root-to-CWD project docs stay under `project_doc_max_bytes` (`32768` B default, otherwise silently tail-truncated—global `~/.codex/AGENTS.md` is exempt), and raise `project_doc_max_bytes` if needed. |
| **Skills** | Read `~/.agents/skills/*/SKILL.md`, `~/.codex/skills/*/SKILL.md`, `<repo>/.agents/skills/*/SKILL.md`, `<repo>/.codex/skills/*/SKILL.md`. | Copy/symlink skills into `.agents/skills/<name>/SKILL.md` (natively shared across Codex and Antigravity, and loaded even when `<repo>` is untrusted/unmarked). |
| **MCP Servers** | Parse `[mcp_servers.<name>]` in `~/.codex/config.toml` and trusted `<repo>/.codex/config.toml` (or run `codex mcp list --json`, without `--strict-config`). | **Preserve scope & secret indirection:** Map user-scoped MCP servers ONLY to `$CODEX_HOME/config.toml` or `0600` `$CODEX_HOME/<port>.config.toml` (`-p`)—**never** `<repo>/.codex/config.toml`. Map repo-scoped `.mcp.json` to `<repo>/.codex/config.toml` + set `[projects."<REAL_CWD>"] trust_level = "trusted"` in `~/.codex/config.toml` (interactive `codex`/`codex resume` has **no** `--trust` flag; `--trust` is `exec`/`review`-only). Translate `${VAR}` to `env_vars`, `bearer_token_env_var`, and `env_http_headers`. |
| **Hooks** | Parse `~/.codex/hooks.json`, `<main_repo_root>/.codex/hooks.json`, and `[[hooks.<Event>]]` / `notify` in `config.toml`. | Write `PascalCase` events (`PreToolUse`, `PostToolUse`, `SessionStart`, `UserPromptSubmit`, `Stop`) to `$CODEX_HOME/hooks.json` or `<main_repo_root>/.codex/hooks.json` (**never** `<worktree>/.codex/hooks.json`, which linked Git worktrees completely ignore!). Enforce **both** trust gates: Gate 1 (`[projects."<realpath(main_repo_root)>"] trust_level = "trusted"`) and Gate 2 (`/hooks` approval or `--dangerously-bypass-hook-trust`). |
| **Memories** | Read `~/.codex/memories_v2/memory_summary.md` (if `features.memories = true`) and `memories_1.sqlite` `stage1_outputs`. | Append portable durable facts to `~/.codex/AGENTS.md` (exempt from 32 KiB cap) or `<repo>/AGENTS.md` (only after verifying no `AGENTS.override.md` shadows it and total project doc bytes fit within `project_doc_max_bytes`, since tail-truncation destroys appended content first). |
