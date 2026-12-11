# Session Lifecycle, Active Hazards, Source Disposition, & Git/Worktree Specification

**Document ID:** `SPEC-01`  
**Target Harnesses (Verified Ground Truth):**
- **Anthropic Claude Code (`claude`):** CLI `v2.1.x` (`${CLAUDE_CONFIG_DIR:-~/.claude}/`, `~/.claude.json`)
- **OpenAI Codex CLI (`codex`):** CLI `v0.174.0` (`${CODEX_HOME:-~/.codex}/`, `state_5.sqlite`)
- **Google Antigravity (`agy`):** CLI `v1.5.29` (`~/.gemini/antigravity-cli/`, `conversation_summaries.db`)

**Shared Conventions (Harmonized with `SPEC-02` & `SPEC-03`):**
- `<port-uuid>`: Lowercase RFC 9562 UUIDv7; archive root `~/.port_session/archives/<port-uuid>/` (`0700`).
- `<port-id>`: `ps-<hex>` where `<hex> = port_uuid.replace("-", "")[20:24]` (bits `[80:96]`, widening to `[20:25]` on collision; e.g. `ps-4f2a`); lookup symlink `~/.port_session/by-id/<port-id> -> ../archives/<port-uuid>`; workspace metadata dir `<workdir>/.port_session/<port-id>/`.
- **Standardized Process Exit Codes:** `0` = success; `1` = unexpected internal/OS error; `2` = preflight, validation, active-session, sequencer, or DB-busy block (zero destructive changes; machine `ERR_*` code emitted on stderr/JSON); `3` = mid-flight failure after target mutation where automatic rollback ran (`ERR_*` emitted).
- **Path Canonicalization:** Every workspace or session path (`real_cwd`) **MUST** pass through `os.path.realpath()` at CLI entry before comparison, `file://` URI formatting, SQLite lookup, or slug encoding (resolving macOS `/tmp -> /private/tmp` and `/var -> /private/var`).

---

## 1. Session Discovery & Active/Background Session Hazards

### 1.1 Workspace & Global Session Discovery Matrix

`port-session list [--from claude|codex|agy] [--cwd <dir> | --all]` (`--workdir` alias for `--cwd`) and `port-session port [<session-id>]` discover top-level user sessions deterministically:

| Vendor | Workspace Discovery (`real_cwd = os.path.realpath(cwd)`) | Global / ID Discovery (`--all` or `<session-id>`) | Subagent & Stale-Index Guards |
| :--- | :--- | :--- | :--- |
| **`claude`** | Compute `sanitized = re.sub(r"[^a-zA-Z0-9]", "-", real_cwd.rstrip("/\\") or "/")`. If `len(sanitized) <= 200`, scan `${CLAUDE_CONFIG_DIR:-~/.claude}/projects/<sanitized>/*.jsonl`. If `> 200`, scan `projects/<sanitized[:200]>*` and confirm ownership via `sessions-index.json` `projectPath == real_cwd` or last `"user"` JSONL line `cwd == real_cwd`. Merge metadata (`customTitle`, `summary`, `gitBranch`, `fileMtime`) from `sessions-index.json`. | Scan `projects/*/<id>.jsonl` (exact UUID) or match `customTitle` / `--name` in `projects/*/sessions-index.json` and `type: "custom-title"` JSONL records. **Never** invert `<encoded-project-path>` by string replacement (lossy on `/`, `.`, `_`, `-`). | Exclude `agent-*.jsonl`, `<id>/subagents/*.jsonl`, and `.jsonl` files whose leaf record has `"isSidechain": true` or `0` user/assistant records. Filesystem `*.jsonl` scan wins if `sessions-index.json` is missing/stale. |
| **`codex`** | Open `${CODEX_HOME:-~/.codex}/state_5.sqlite` read-only via SQLite Online Backup API (`sqlite3.connect(f"file:{db}?mode=ro", uri=True).backup(mem_db)`)—never locking live WAL writers. Query `SELECT id, rollout_path, cwd, title, preview, COALESCE(updated_at_ms, updated_at * 1000) AS effective_updated_ms, git_branch, git_sha, model, reasoning_effort, sandbox_policy, approval_mode, history_mode, name FROM threads WHERE archived = 0 AND attached_thread_parent_id IS NULL AND preview <> '' AND source IN ('cli', 'vscode', '{"custom":"atlas"}', '{"custom":"chatgpt"}') AND cwd = ? ORDER BY recency_at_ms DESC`. Supplement by scanning `$CODEX_HOME/sessions/YYYY/MM/DD/rollout-*-*.jsonl` lexicographically `> backfill_state.last_watermark` (`session_meta.payload.cwd == real_cwd`). | Same read-only backup query omitting `cwd = ?` (`--include-exec` drops the interactive `source IN (...)` filter to include `source = 'exec'`). Direct `<id>` lookup falls back to `$CODEX_HOME/sessions/*/*/*/rollout-*-<id>*.jsonl` if unindexed, plus `name = ?` lookup. | `attached_thread_parent_id IS NULL` + exclusion of `thread_spawn_edges.child_thread_id` suppresses spawned subagent threads. Verify `os.path.isfile(rollout_path)` before listing. |
| **`agy`** | Probe `~/.gemini/{config,antigravity-cli,antigravity-cli/conversations,.}/conversation_summaries.db` via `file:<db>?mode=ro`. Query `SELECT conversation_id, title, preview, step_count, last_modified_time, workspace_uris, status, not_fully_idle, app_data_dir FROM conversation_summaries WHERE parent_conversation_id = '' AND killed = 0 ORDER BY last_modified_time DESC`. Filter `app_data_dir` ending in `/antigravity-cli` and `Path(real_cwd).as_uri()` in JSON array `workspace_uris`. *Fallback (only if DB missing or `workspace_uris` empty)*: infer `cwd` from `Path`/`CommandLine` args in `~/.gemini/antigravity-cli/brain/*/.system_generated/logs/transcript_full.jsonl`. | Same query omitting `workspace_uris` filter (supports UUID prefix match if unambiguous; exit `2` `ERR_AMBIGUOUS_SESSION_PREFIX` if $>1$ match). Verify `brain/<id>/.system_generated/logs/transcript_full.jsonl` (or fallback `transcript.jsonl`) exists. | `parent_conversation_id = ''` and `killed = 0` exclude subagents and deleted threads; `app_data_dir` check isolates CLI sessions from Desktop/IDE trajectories. If `open()` raises `EPERM` (inside `agy` sandbox), exit `2` (`ERR_SANDBOX_HOST_REQUIRED`). |

### 1.2 Live Process & Background Task Hazard Detection

Before reading transcripts for export or mutating workspace state, `port-session` runs a deterministic multi-signal liveness check classifying the source session as `IDLE` or `ACTIVE` (`LIVE_FOREGROUND`, `LIVE_BACKGROUND_TASK`, or `RECENT_WRITE_LOCK`):

| Vendor | `LIVE_FOREGROUND` Signals (Active TUI / Daemon Turn) | `LIVE_BACKGROUND_TASK` Signals (Async Commands / Timers) | `RECENT_WRITE_LOCK` / In-Flight Transcript Signals |
| :--- | :--- | :--- | :--- |
| **`claude`** | `${CLAUDE_CONFIG_DIR:-~/.claude}/sessions/<pid>.json` has `"sessionId": "<id>"` **AND** `os.kill(pid, 0)` succeeds (or raises `EPERM`) **AND** `ps -p <pid> -o comm=,args=` matches `claude` (catches both native `claude` binary and `node .../claude` wrappers while guarding against OS PID reuse; stale `ESRCH` files are ignored). Note: `claude` rewrites `<pid>.json` in-place on `/resume` and `/clear`. | `${CLAUDE_CODE_TMPDIR:-/tmp/claude-<uid>}/<encoded-or-sanitized[:200]*>/<id>/tasks/*.output` has open write FD (`lsof`) or `mtime < 5s`; or `~/.claude/tasks/<id>/.lock` exists with live holder PID. | `<id>.jsonl` `mtime < 3s`, or active DAG leaf is an `assistant` `tool_use` with no subsequent `user` `tool_result`. |
| **`codex`** | Live process (`ps -axo pid=,comm=,args=`) matching `codex` with `resume <id>` / `fork <id>`, or `lsof` showing open write FD by `codex` / `codex-app-server` on `rollout-*-<id>.jsonl`. | `queue_1.sqlite` (read-only backup) has pending rows in `queued_items WHERE thread_id = ?`, or child `codex` subagent in `thread_spawn_edges` (`parent_thread_id = ?`, `status = 'running'`). | `state_5.sqlite` `COALESCE(updated_at_ms, updated_at * 1000) > now_ms - 5000`, `rollout-*.jsonl` `mtime < 3s`, or trailing `event_msg` `task_started` without matching `task_complete` / unpaired `function_call`. |
| **`agy`** | If `$ANTIGRAVITY_LS_ADDRESS` + `$ANTIGRAVITY_CSRF_TOKEN` set & reachable: `POST /product.v1.ConversationService/GetConversation` returns `state.runState != "RUN_STATE_IDLE"`. Offline: `conversation_summaries.db` has `status = 'RUNNING'` or `not_fully_idle != 0`, or `lsof` shows open writer on `conversations/<id>.db`. | `brain/<id>/.system_generated/tasks/task-*.log` has open write FD (`lsof`) or `mtime < 5s`, or transcript contains a `GENERIC` step with `"status": "RUNNING"` lacking a subsequent `SYSTEM_MESSAGE` (`sender=<id>/task-<idx>`). | `conversations/<id>.db-wal` non-empty with `mtime < 5s`, or `transcript_full.jsonl` `mtime < 3s`. |

### 1.3 Active Session Gate (`ERR_SOURCE_SESSION_ACTIVE` & `--allow-active`)

1. **Default Hard Block (`--allow-active` / alias `--force-live` not set):**
   - If any hazard signal fires, `port-session` exits `2` (`ERR_SOURCE_SESSION_ACTIVE`) **before** creating worktrees or touching files, printing the exact signal (`pid`, `task_id`, or `runState`) and instructions: *"Exit or finish the active session in `<vendor>`, or pass `--allow-active` to snapshot into an isolated git worktree while keeping the source session untouched."*
2. **Override Rules When `--allow-active` Is Passed:**
   - **Disposition Hard Clamp:** `--on-source archive` and `--on-source delete` are **unconditionally rejected** with exit `2` (`ERR_ACTIVE_DISPOSITION_FORBIDDEN`). Mutating/removing transcripts or SQLite rows underneath a running agent corrupts WAL state and crashes the live session; only `--on-source keep` is valid.
   - **Worktree Isolation Enforcement:** `--worktree in-place` is **rejected** with exit `2` (`ERR_ACTIVE_INPLACE_FORBIDDEN`). `--worktree auto` resolves deterministically to `new` (Section 3.1) so live source and target harnesses never race on the same working tree or `.git/index`.
   - **Consistent Snapshot & In-Flight Turn Repair:** Copy source transcript/DB files atomically to `~/.port_session/archives/<port-uuid>/backup/source/` first, truncate any partial trailing non-JSON line (incomplete write), append synthetic error results (`"[Tool interrupted: session snapshot ported live via --allow-active]"`, `is_error: true`) for any unpaired `tool_use` / `function_call` / `GENERIC:RUNNING` calls so target APIs (`claude`/`codex`) never fail HTTP `400`, and log `WARN_SOURCE_SESSION_ACTIVE_SNAPSHOT` (plus `WARN_ORPHAN_BACKGROUND_TASK` if async tasks were active) in `manifest.json`.

---

## 2. Source Session Disposition (`--on-source`) & Two-Phase Commit

### 2.1 Vendor-Specific Disposition Rules (`--on-source keep | archive | delete`)

Default is `--on-source keep` (interactive mode prompts `[K]eep (default) / [A]rchive / [D]elete` unless `--on-source` or `--yes` is passed). Shared repo-level memory (`~/.claude/projects/<encoded-git-root>/memory/`, `$CODEX_HOME/memories_1.sqlite` consolidated global summary, `~/.gemini/GEMINI.md`) is **never** deleted by session disposition.

| Vendor | `keep` (Default) | `archive` | `delete` |
| :--- | :--- | :--- | :--- |
| **`claude`** | No-op on `~/.claude/`. | Move `<project>/<id>.jsonl`, `<project>/<id>/` (subagents), `~/.claude/tasks/<id>/`, `~/.claude/file-history/<id>/`, and `~/.claude/todos/<id>-*.json` into `~/.port_session/archived-sources/claude/<id>/` (`0700`, writing `origin.json` with original paths + removed index entry). Atomically rewrite `<project>/sessions-index.json` via temp-file `os.replace()` removing `<id>`. | After Phase 1A backup & Phase 1C validation, unlink `<project>/<id>.jsonl`, `rmtree` `<project>/<id>/`, `~/.claude/tasks/<id>/`, `~/.claude/file-history/<id>/`, unlink `~/.claude/todos/<id>-*.json`, and atomically prune `<id>` from `sessions-index.json`. |
| **`codex`** | No-op on `$CODEX_HOME`. | Execute `codex archive <uuid>` (verified UUID; moves `sessions/YYYY/MM/DD/rollout-<TS>-<uuid>.jsonl` to `$CODEX_HOME/archived_sessions/` and sets `threads.archived = 1`, `archived_at = now` in `state_5.sqlite`). | After Phase 1A backup & Phase 1C validation, verify `<uuid>` matches `^[0-9a-fA-F-]{36}$` and execute `codex delete --force <uuid>` (deletes rollout JSONL and cascades `state_5.sqlite` child rows). |
| **`agy`** | No-op on `~/.gemini/antigravity-cli/`. | **Live LS (`$ANTIGRAVITY_LS_ADDRESS` + `$ANTIGRAVITY_CSRF_TOKEN` reachable):** `POST /product.v1.ConversationService/UpdateConversation` with `{"conversationId": "<id>", "annotations": {"archived": true}}`.<br>**Offline Host CLI (no native `agy conversations archive` exists):** Require interactive confirmation or `--confirm-offline-agy-archive`: copy checkpointed `conversations/<id>.db`, `conversation_summaries` row JSON, and `brain/<id>/` to `~/.port_session/archived-sources/agy/<id>/` (`0700`), then run `agy conversations clean --yes <id>`. If unconfirmed in headless mode, **never silently delete**—downgrade to `keep` and emit `WARN_AGY_OFFLINE_ARCHIVE_KEPT`. | After Phase 1A backup & Phase 1C validation, execute `agy conversations clean --yes <id>` from host CLI (deletes `conversations/<id>.db*`, pre-compact backups, `conversation_summaries` row, `brain/<id>/`, and ephemeral subagent worktrees under `~/.gemini/antigravity-cli/worktrees/` and `brain/<id>/.system_generated/worktrees/`). |

### 2.2 Two-Phase Commit Protocol & Deterministic Rollback (`port-session rollback <port-id>`)

`archive` and `delete` **MUST NEVER** execute before target state is materialized and validated. `port-session` persists `lifecycle_state` transitions (`fsync` on JSON + parent dir) in `~/.port_session/archives/<port-uuid>/rollback.json`:

```mermaid
stateDiagram-v2
    [*] --> INIT
    INIT --> BACKED_UP: Phase 1A (Full Source Snapshot + SHA-256)
    BACKED_UP --> TARGET_MATERIALIZED: Phase 1B (Worktree + Transcript/Capsule + Env)
    TARGET_MATERIALIZED --> TARGET_VALIDATED: Phase 1C (Target Invariant Checks Pass)
    TARGET_MATERIALIZED --> ROLLED_BACK: Validation Failed (Auto-Revert Target, Exit 3)
    TARGET_VALIDATED --> SOURCE_DISPOSED: Phase 2 (--on-source archive | delete)
    TARGET_VALIDATED --> COMPLETED: --on-source keep
    SOURCE_DISPOSED --> COMPLETED: Supervised Target Child Launch Succeeds
    SOURCE_DISPOSED --> ROLLED_BACK: port-session rollback <port-id>
```

1. **Phase 1A — Pre-Port Source Backup (`lifecycle_state = "BACKED_UP"`):**
   - Create `~/.port_session/archives/<port-uuid>/backup/source/` (`0700`). Copy verbatim (with `sha256` manifest in `source-state.json`):
     - `claude`: `<id>.jsonl`, `<id>/`, `tasks/<id>/`, `file-history/<id>/`, `todos/<id>-*.json`, and exact `sessions-index.json` entry.
     - `codex`: `rollout-*-<id>.jsonl` plus JSON row dumps from read-only backups of `state_5.sqlite` (`threads`, `thread_spawn_edges`, `thread_dynamic_tools`), `memories_1.sqlite` (`stage1_outputs`), `goals_1.sqlite` (`thread_goals`), and `queue_1.sqlite` (`queued_items`).
     - `agy`: `conversations/<id>.db` (via SQLite Online Backup API so WAL frames are checkpointed into a clean single-file `.db` backup), `brain/<id>/`, and the serialized `conversation_summaries` row from `conversation_summaries.db`.
2. **Phase 1B & 1C — Target Materialization & Hard Validation Barrier (`lifecycle_state = "TARGET_VALIDATED"`):**
   - Materialize target worktree (Section 3.2), target session/capsule artifacts (`SPEC-03`), and environment customizations (`SPEC-02`).
   - Validate target invariants before Phase 2:
     - **Target `claude`:** Parse every synthesized `.jsonl` line; verify unbroken `uuid <- parentUuid` chain from `parentUuid: null`, strict `user`/`assistant` alternation, 1:1 `tool_use.id == tool_result.tool_use_id`, zero unsigned `thinking` blocks, zero empty `content: []` turns, and valid `sessions-index.json` (when `<encoded-cwd> <= 200` chars or existing hashed dir reused).
     - **Target `codex`:** Verify synthesized `$CODEX_HOME/sessions/<UTC_YYYY>/<MM>/<DD>/rollout-<NOW_UTC_TS>-<uuid>.jsonl` has relative path lexicographically `> backfill_state.last_watermark` (checked read-only on `state_5.sqlite` if present; **no** pre-launch `state_5.sqlite` write required per `SPEC-03`), valid `session_meta` line 0 (`cwd == target_cwd`, `source == "cli"`), 1:1 non-empty `call_id` pairing, zero foreign `response_item.reasoning` items, and non-empty `event_msg` (`user_message`/`agent_message`) preview.
     - **Target `agy`:** Verify `<target_wt>/.port_session/<port-id>/capsule.md` is non-empty UTF-8, generated plugin `name` lengths `<= 8` chars, every `mcp_<plugin>_<server>_<tool>` identifier `<= 64` chars, and valid JSON syntax on `--settings` / `hooks.json` / `mcp_config.json`.
   - On any validation error: abort Phase 2, automatically revert Phase 1B target mutations, keep source 100% intact, and exit `3` (`ERR_TARGET_VALIDATION_FAILED`).
3. **Phase 2 — Source Disposition & Supervised Child Launch (`SOURCE_DISPOSED -> COMPLETED`):**
   - Execute Table 2.1 `archive` or `delete`, update `rollback.json` (`lifecycle_state = "SOURCE_DISPOSED"`), and create `~/.port_session/by-id/<port-id>`.
   - Spawn the target CLI (`claude`, `codex`, `agy`) as a **supervised child process** (`subprocess.run`, never `os.execvp`, harmonized across `SPEC-01`/`SPEC-02`/`SPEC-03`) so `port-session` can: (a) clean ephemeral `pu-<hex>` on exit (`SPEC-02 §1.2`), and (b) if the target CLI crashes within `< 5s` with non-zero exit status when `archive|delete` ran, prompt *"Target CLI exited `<code>` after `<N>s`. Roll back source session `<id>` now? [Y/n]"* (auto-rolling back with exit `3` in `--auto-rollback-on-crash` mode).
4. **Full Source & Target Restoration (`port-session rollback <port-id> [--force]`):**
   - **Target Reversal:** Revert `mutations`, `created_dirs`, `pu-<hex>`, `$CODEX_HOME/ps-<hex>.config.toml`, `$CODEX_HOME/hooks.json` CWD-gated shims, and `$GIT_COMMON_DIR/info/exclude` fences per `SPEC-02 §1.4`. If `git_worktree.mode == "new"`, verify `git -C <created_worktree_path> status --porcelain=v2 -z` digest matches `post_clone_porcelain_sha256` (else require `--force` or exit `2` `ERR_ROLLBACK_WORKTREE_DIRTY`), then run `git -C <main_repo> worktree remove --force <created_worktree_path>` (or `shutil.rmtree` for plain-dir clones) and `git -C <main_repo> branch -D <created_branch>` (if non-null). Delete synthesized target `.jsonl` / `codex delete --force <target_session_id>` (if turn count unchanged unless `--force`).
   - **Source Restoration:**
     - `claude`: Restore `<id>.jsonl`, `<id>/`, `tasks/<id>/`, `file-history/<id>/`, `todos/` from `archived_source_dir` or `backup_dir` (verifying `sha256`), and upsert the original entry into `sessions-index.json` (`fileMtime = floor(stat.st_mtime * 1000)`).
     - `codex`: If `mode == "archive"` and rollout exists in `archived_sessions/`, run `codex unarchive <id>`. If `mode == "delete"`, **first** copy backed-up `rollout-*.jsonl` back to `$CODEX_HOME/sessions/` (under a fresh current-UTC date/timestamp path if `backfill_state.last_watermark` has advanced past the original filename, keeping `id` identical so `codex resume <id>` works immediately!). Next, check `lsof` on `$CODEX_HOME/state_5.sqlite*` and `ps` for live `codex` / `codex-app-server` writers: if **any** writer is active, **never** run out-of-band SQLite writes over WAL—emit `WARN_CODEX_DB_BUSY_DEFERRED_BACKFILL` (relying on `app-server` watermark auto-backfill, or exit `2` `ERR_CODEX_DB_BUSY` if `--strict-db-restore` is passed); only when zero Codex writers are active, `INSERT OR REPLACE` backed-up rows into `state_5.sqlite`, `memories_1.sqlite`, and `goals_1.sqlite`.
     - `agy`: If LS `UpdateConversation(archived: true)` was used and LS is reachable, call `UpdateConversation(archived: false)`. If offline `archive` or `delete` ran: check `lsof` on `conversation_summaries.db` (abort with exit `2` `ERR_AGY_DB_BUSY` if live `agy` holds write lock), restore `conversations/<id>.db` (`0600`) and `brain/<id>/` from backup, and `INSERT OR REPLACE` the backed-up row into `conversation_summaries.db`.

---

## 3. Git & Worktree Conflict Matrix

### 3.1 Resolution Matrix (`--on-source` × `--worktree`)

`port-session` never delegates worktree creation to `claude --worktree` or `codex --worktree` (both initialize clean `HEAD` checkouts and **discard** staged index changes, unstaged edits, untracked files, and gitignored `.env` files, while `agy` v1.5.29 has no top-level `--worktree` flag). Instead, `port-session` resolves `--worktree auto | in-place | new` (default: `auto`; flag alias `--worktree-mode`, value alias `new-worktree` -> `new`) deterministically:

| `--on-source` | Source State / Location | `--worktree auto` (Default) | `--worktree in-place` | `--worktree new` (`new-worktree`) |
| :--- | :--- | :--- | :--- | :--- |
| **`keep`** | Idle (`IDLE`) | **`new`** — isolates source & target so neither clobbers the other's working tree or `.git/index`. | **Interactive Confirm Required** (`--force-inplace-with-keep` in headless mode); emits `WARN_SHARED_WORKTREE_CONFLICT_RISK`. | **`new`** |
| **`keep`** | Active (`--allow-active`) | **`new`** (Mandatory) | **Blocked (exit `2`, `ERR_ACTIVE_INPLACE_FORBIDDEN`)** — concurrent live agent mutation corrupts edits and git index locks. | **`new`** |
| **`archive`** | Standard repo or `.claude/worktrees/*` / `$CODEX_HOME/worktrees/*` | **`in-place`** — safe because source session is retired (`codex archive` and Claude file moves leave the git worktree intact). | **`in-place`** | **`new`** |
| **`delete`** | Standard repo or `.claude/worktrees/*` / `$CODEX_HOME/worktrees/*` | **`in-place`** — neither `codex delete` nor Claude session cleanup deletes `.claude/worktrees/*` or `$CODEX_HOME/worktrees/*` (`--evacuate-vendor-worktree` opts into `new`). | **`in-place`** | **`new`** |
| **`archive` \| `delete`** | Inside `agy` ephemeral `~/.gemini/antigravity-cli/worktrees/*` **or** `brain/*/.system_generated/worktrees/*` | **`new`** (Mandatory Evacuation) — `agy conversations clean` deletes both `agy` worktree locations! Clone dirty tree in Phase 1B **before** Phase 2 `clean`. | **Blocked (exit `2`, `ERR_EPHEMERAL_SOURCE_WORKTREE_DELETED`)** — `clean` wipes `cwd` during Phase 2. | **`new`** (Cloned in Phase 1B before Phase 2 `clean`) |

#### Target Worktree Path & Harness Launch Rules
1. **Default `<target_wt>` Location (`--worktree-dir <path>` overrides):**
   - Standard repo or linked worktree (`resolve_git_roots` Case 1): `<main_checkout_root>/.worktrees/port-<port-id>` (e.g., `/repo/.worktrees/port-ps-4f2a`).
   - Submodule, bare-repo worktree, or plain non-git dir (Cases 2, 3, or `is_git=False`): `<dirname(source_root)>/<basename(source_root)>-<port-id>`.
2. **Subdirectory Offset Preservation:**
   - Compute `rel_sub = os.path.relpath(real_source_cwd, source_wt_root)`. Set `target_cwd = os.path.realpath(os.path.join(target_wt, rel_sub))` (`mkdir -p` if needed).
3. **Target Harness Binding to `target_cwd`:**
   - **`claude`:** Compute `sanitized = re.sub(r"[^a-zA-Z0-9]", "-", target_cwd.rstrip("/\\") or "/")`. If `len(sanitized) <= 200` (or an existing `projects/<sanitized[:200]>-*` dir matches `target_cwd`), write `<project>/<new-uuid>.jsonl` (`"cwd": target_cwd`), upsert `sessions-index.json`, and run `claude --resume <new-uuid>` in `target_cwd`. If `len(sanitized) > 200` with no existing hashed project folder, stage `<abs_jsonl>` in `~/.port_session/archives/<port-uuid>/claude-bootstrap/<new-uuid>.jsonl` (`0600`) and run `claude --resume <abs_jsonl>` in `target_cwd` (`SPEC-03 §1.3.A`, letting Claude initialize its canonical hashed project directory). Copy `~/.claude.json` `projects[source_wt_root].mcpServers` to `projects[target_wt].mcpServers`; write shared Auto Memory to `<encoded-common-repo-id>/memory/`.
   - **`codex`:** Synthesize `$CODEX_HOME/sessions/<UTC_YYYY>/<MM>/<DD>/rollout-<NOW_UTC_TS>-<new-uuid>.jsonl` with `session_meta.payload.cwd = target_cwd`; mirror `[projects."<source_wt_root>"]` trust to `[projects."<target_wt>"]` (and `<main_checkout_root>`) if `--trust-target`; for linked worktrees (`target_wt != main_checkout_root`), materialize hook scripts in `<target_wt>/.port_session/<port-id>/hooks/` and register the CWD-gated wrapper (`~/.port_session/archives/<port-uuid>/codex-wt-gate-<idx>.py`) in `$CODEX_HOME/hooks.json` per `SPEC-02 §5.4` (**never** mutating `<main_checkout_root>/.codex/hooks.json`!); launch `codex -C <target_cwd> resume <new-uuid>`.
   - **`agy`:** Materialize `<target_wt>/.port_session/<port-id>/capsule.md` and `.agents/` customizations inside `<target_wt>`; launch `agy -i "<bootstrap>"` with process `cwd=target_cwd`.

---

### 3.2 Lossless Dirty-Worktree Cloning Algorithm

When `--worktree new` runs on a Git repository (`is_git == True`), `port-session` executes an **8-step (Steps `0–7`) deterministic Git plumbing pipeline** using temporary patch staging in `~/.port_session/archives/<port-uuid>/patches/` (`0700`):

```bash
# Precondition: No active merge/rebase/cherry-pick/revert/bisect or unmerged index (checked per §4.1 Case 1).

# Step 0: Exclude /.worktrees/ and /.port_session/ in $GIT_COMMON_DIR/info/exclude BEFORE git worktree add
# Prevents nested <main_checkout_root>/.worktrees/port-<port-id> from polluting $SOURCE_WT untracked status!
EXCLUDE_FILE="$(git -C "$SOURCE_WT" rev-parse --path-format=absolute --git-path info/exclude)"
mkdir -p "$(dirname "$EXCLUDE_FILE")"
for pat in '/.worktrees/' '/.port_session/'; do
  grep -qxF "$pat" "$EXCLUDE_FILE" 2>/dev/null || printf '\n%s\n' "$pat" >> "$EXCLUDE_FILE"
done

# Step 1: Create worktree at exact source HEAD (or unborn/orphan branch, including Git < 2.42 fallback)
# Namespacing under port/${PORT_ID}/... avoids refs/heads/ directory/file (D/F) hierarchy collisions!
SRC_BRANCH="$(git -C "$SOURCE_WT" symbolic-ref --quiet --short HEAD || true)"
if SRC_HEAD="$(git -C "$SOURCE_WT" rev-parse --verify --quiet HEAD^{commit})"; then
  DIFF_BASE="HEAD"
  if [ -n "$SRC_BRANCH" ]; then
    TARGET_BRANCH="port/${PORT_ID}/${SRC_BRANCH}"   # e.g., port/ps-4f2a/feat/auth
    git -C "$SOURCE_WT" worktree add --no-checkout -b "$TARGET_BRANCH" "$TARGET_WT" "$SRC_HEAD"
    git -C "$TARGET_WT" checkout -f
  else
    git -C "$SOURCE_WT" worktree add --detach "$TARGET_WT" "$SRC_HEAD"
  fi
else
  # Unborn / Orphan branch (0 commits): diff staged index against Git's canonical empty tree SHA
  DIFF_BASE="4b825dc642cb6eb9a060e54bf8d69288fbee4904"
  TARGET_BRANCH="port/${PORT_ID}/${SRC_BRANCH:-main}"
  if git worktree add -h 2>&1 | grep -q -- '--orphan'; then
    git -C "$SOURCE_WT" worktree add --orphan -b "$TARGET_BRANCH" "$TARGET_WT"
  else
    # Git < 2.42: create a true linked worktree via an ephemeral empty-tree commit (rollback-compatible!)
    TMP_COMMIT="$(GIT_AUTHOR_NAME=ps GIT_AUTHOR_EMAIL=ps@local GIT_COMMITTER_NAME=ps GIT_COMMITTER_EMAIL=ps@local \
      git -C "$SOURCE_WT" commit-tree "$DIFF_BASE" -m "port-session-orphan-seed")"
    git -C "$SOURCE_WT" worktree add --detach "$TARGET_WT" "$TMP_COMMIT"
    git -C "$TARGET_WT" symbolic-ref HEAD "refs/heads/$TARGET_BRANCH"
    git -C "$TARGET_WT" read-tree --empty
  fi
fi

# Step 2: Replicate Staged Index State (INDEX != DIFF_BASE), including binary files, modes, and renames
# CRITICAL: --no-renames decomposes R100 renames into D <old> + A <new> so <old> is unlinked cleanly!
git -C "$SOURCE_WT" diff --cached --no-renames --binary --no-ext-diff --no-textconv --full-index "$DIFF_BASE" \
  > "$STAGE_DIR/staged.patch"
if [ -s "$STAGE_DIR/staged.patch" ]; then
  git -C "$TARGET_WT" apply --cached --binary --whitespace=nowarn "$STAGE_DIR/staged.patch"
  # Sync working tree to staged index BEFORE Step 3 (mandatory on both normal and unborn/orphan HEAD!)
  git -C "$TARGET_WT" checkout-index -a -f
  # Unlink deleted & renamed-from paths in Python (avoids macOS BSD xargs -I{} 255-byte path limit)
  python3 -c 'import os, subprocess, sys
src, dst, base = sys.argv[1], sys.argv[2], sys.argv[3]
out = subprocess.check_output(["git", "-C", src, "diff", "--cached", "--no-renames", "--name-only", "--diff-filter=D", "-z", base])
for rel in out.split(b"\0"):
    if rel:
        p = os.path.join(dst, rel.decode("utf-8", "surrogateescape"))
        if os.path.lexists(p): os.unlink(p)
' "$SOURCE_WT" "$TARGET_WT" "$DIFF_BASE"
fi

# Step 3: Replicate Unstaged Tracked Diffs (WT != INDEX) + Intent-to-Add (git add -N / 1 .A) Replay
git -C "$SOURCE_WT" diff --no-renames --binary --no-ext-diff --no-textconv --full-index \
  > "$STAGE_DIR/unstaged.patch"
if [ -s "$STAGE_DIR/unstaged.patch" ]; then
  git -C "$TARGET_WT" apply --binary --whitespace=nowarn "$STAGE_DIR/unstaged.patch"
fi
python3 -c 'import subprocess, sys
src, dst = sys.argv[1], sys.argv[2]
for rec in subprocess.check_output(["git", "-C", src, "status", "--porcelain=v2", "-z"]).split(b"\0"):
    if rec.startswith(b"1 .A "):
        rel = rec.split(b" ", 8)[8].decode("utf-8", "surrogateescape")
        subprocess.check_call(["git", "-C", dst, "add", "-N", "--", rel])
' "$SOURCE_WT" "$TARGET_WT"
```

4. **Step 4 — Copy Untracked Non-Ignored Files (NUL-Safe, Symlink-Preserving, Self-Copy Filtered):**
   - Run `git -C "$SOURCE_WT" ls-files --others --exclude-standard -z`.
   - Skip any relative path under `.worktrees/` or `.port_session/`. Copy every remaining entry to `$TARGET_WT` preserving mode/mtime and recreating symlinks verbatim (`follow_symlinks=False`) without dereferencing targets.
5. **Step 5 — Copy Allowlisted Gitignored Local Configuration Files:**
   - Enumerate `git -C "$SOURCE_WT" ls-files --others --ignored --exclude-standard -z` and filter against:
     - **Default Allowlist (`--no-copy-ignored-local` disables):** `.env`, `.env.*` (`--skip-env-files` skips `.env*`), `CLAUDE.local.md`, `.claude/settings.local.json`, `AGENTS.override.md`, `.codex/config.toml` (when gitignored), `.npmrc`, `.pypirc`, `.tool-versions`, `.mise.local.toml`, `docker-compose.override.yml`, plus custom globs in `<SOURCE_WT>/.worktreeinclude`.
     - **Hard Denylist (Never Copied, Even If Matched by `.worktreeinclude`):** `node_modules/`, `.venv/`, `venv/`, `__pycache__/`, `.pytest_cache/`, `.mypy_cache/`, `.ruff_cache/`, `target/`, `dist/`, `build/`, `.next/`, `.turbo/`, `.gradle/`, `vendor/`, `.worktrees/`, `.claude/worktrees/`, `.port_session/`, `.git/`, and any single ignored file `> 50 MiB` (`--max-ignored-file-mb` overrides; logs `WARN_IGNORED_LARGE_FILE_SKIPPED`).
6. **Step 6 — Submodule Initialization & Dirty Replay:**
   - If `<SOURCE_WT>/.gitmodules` exists, execute Section 4.1 Case 4 (passing `--no-renames` during recursive Step 2/3 dirty replay).
7. **Step 7 — Post-Clone Equivalence Verification (Pre-Phase-2 Gate):**
   - Compare parsed `git -C "$SOURCE_WT" status --porcelain=v2 -z` against `git -C "$TARGET_WT" status --porcelain=v2 -z` (and recursively inside every initialized submodule), filtering out `.worktrees/` and `.port_session/`. Record `post_clone_porcelain_sha256` in `rollback.json`.
   - If any entry diverges, abort before Phase 1B env materialization and Phase 2 source disposition, remove `$TARGET_WT` + `$TARGET_BRANCH`, and exit `3` (`ERR_WORKTREE_CLONE_MISMATCH`).

### 3.3 Harmonized `rollback.json` Contract (`schema_version: 2`, Shared with `SPEC-02 §1.4`)

```json
{
  "schema_version": 2,
  "port_uuid": "0193b5e2-7c40-7a11-9b88-4f2a1c90e3d1",
  "port_id": "ps-4f2a",
  "lifecycle_state": "COMPLETED",
  "created_at": "2026-12-11T19:15:00Z",
  "agy_plugin_ids": [],
  "source_vendor": "claude",
  "target_vendor": "codex",
  "workdir_realpath": "/Users/alice/repo/.worktrees/port-ps-4f2a",
  "git_exclude_path": "/Users/alice/repo/.git/info/exclude",
  "git_worktree": {
    "mode": "new",
    "created_worktree_path": "/Users/alice/repo/.worktrees/port-ps-4f2a",
    "created_branch": "port/ps-4f2a/feat/auth",
    "post_clone_porcelain_sha256": "8f31c9..."
  },
  "source_disposition": {
    "session_id": "31f3f224-f440-41ac-9244-b27ff054116d",
    "source_cwd_realpath": "/Users/alice/repo",
    "mode": "archive",
    "was_active": false,
    "backup_dir": "/Users/alice/.port_session/archives/0193b5e2-7c40-7a11-9b88-4f2a1c90e3d1/backup/source",
    "archived_source_dir": "/Users/alice/.port_session/archived-sources/claude/31f3f224-f440-41ac-9244-b27ff054116d",
    "target_session_id": "0193b5e2-7c55-7000-8000-91a2b3c4d5e6"
  },
  "created_dirs": [],
  "mutations": []
}
```

---

## 4. Git & Filesystem Edge Cases

### 4.1 Deterministic Edge-Case Handling Matrix

| # | Edge Case | Detection Rule (Exact Plumbing) | Deterministic Product Behavior & Fallback |
| :--- | :--- | :--- | :--- |
| **1** | **In-Progress Merge / Rebase / Cherry-Pick / Revert / Bisect** | Check `os.path.exists(git_path(name))` via `git -C "$SOURCE_WT" rev-parse --path-format=absolute --git-path <name>` for `MERGE_HEAD`, `rebase-merge`, `rebase-apply`, `CHERRY_PICK_HEAD`, `REVERT_HEAD`, `BISECT_LOG`, OR non-empty `git -C "$SOURCE_WT" ls-files -u` (unmerged index stages `1/2/3`). | **Block `--worktree new`** with exit `2` (`ERR_GIT_SEQUENCER_IN_PROGRESS`), naming the active operation (`merge`, `rebase`, etc.) because Git cannot clone multi-stage unmerged index entries (`1/2/3`) or `.git/rebase-merge` state into a linked worktree.<br>**Actionable Options:** (a) Complete or `--abort` the git operation first, or (b) re-run with `--worktree in-place --on-source archive\|delete` (preserving `.git` sequencer state and unmerged index stages 100% intact). |
| **2** | **Unborn / Orphan Branch (`0` Commits)** | `git -C "$SOURCE_WT" rev-parse --is-inside-work-tree` is `true`, but `git -C "$SOURCE_WT" rev-parse --verify --quiet HEAD^{commit}` exits non-zero. | Handled directly by §3.2 Step 1–3: sets `DIFF_BASE=4b825dc642cb6eb9a060e54bf8d69288fbee4904`, creates linked orphan worktree via `worktree add --orphan` (Git `>= 2.42`) or ephemeral empty-tree `commit-tree` + `symbolic-ref` + `read-tree --empty` (Git `< 2.42`, preserving `git worktree remove` rollback compatibility), runs `apply --cached` + **`checkout-index -a -f`** before Step 3 unstaged + `.A` replay, and emits `INFO_ORPHAN_BRANCH_CLONED`. |
| **3** | **Detached `HEAD`** | `git -C "$SOURCE_WT" symbolic-ref --quiet HEAD` exits `1` while `HEAD^{commit}` succeeds. | `--worktree new` runs `git -C "$SOURCE_WT" worktree add --detach "$TARGET_WT" "$SRC_HEAD"` (unless `--target-branch <name>` is passed), applies Steps 2–7, and sets `created_branch: null` + `INFO_DETACHED_HEAD_PORTED`. |
| **4** | **Git Submodules (Inside Submodule vs Superproject)** | **4a (Inside Submodule):** `resolve_git_roots` (`SPEC-02 §1.3`) sees `git_dir == common_dir` under `<super>/.git/modules/<sub>`.<br>**4b (Superproject w/ `.gitmodules`):** `git -C "$SOURCE_WT" submodule status` lists child submodules (`-` uninitialized, ` ` clean, `+` commit drift, `U` conflict). | **4a:** Scope worktree/clone strictly to the submodule (`<dirname(sub)>/<basename(sub)>-<port-id>`), never touching `<super>/.git/modules` parent layout.<br>**4b:** Block `--worktree new` on `U` conflict (exit `2`, `ERR_GIT_SEQUENCER_IN_PROGRESS`). For initialized submodules (` ` or `+`), run `git -C "$TARGET_WT" submodule update --init --checkout --reference "$SOURCE_WT/$sm_path" -- "$sm_path"` (offline object borrow), checkout exact `$SOURCE_WT/$sm_path` `HEAD`, and recursively replay Steps 2–5 (`--no-renames`) + Step 7 porcelain verification (`WARN_SUBMODULE_SYNCED`). Preserve `-` uninitialized submodules (`INFO_SUBMODULE_UNINITIALIZED_PRESERVED`). |
| **5** | **Bare-Repository Linked Worktrees** | `resolve_git_roots` sees `git_dir != common_dir` and `basename(common_dir) != ".git"` (e.g. `/srv/repo.git` + `/srv/wt-main`). | Place `new` worktree at sibling `<dirname(source_wt)>/<basename(source_wt)>-<port-id>` (never inside bare `/srv/repo.git`). Key Claude shared Auto Memory to `encodeProjectPath(common_dir)` (`-srv-repo-git`) so sibling bare repos under `/srv/` never collide. |
| **6** | **Non-Git Plain Directory (`is_git == False`)** | `git -C "$SOURCE_CWD" rev-parse --git-dir` exits non-zero. | `in-place`: Reuse `realpath(cwd)` directly; skip `info/exclude`; emit `WARN_NON_GIT_UNTRACKED_ARTIFACTS`.<br>`new`: Create empty `<target_dir> = <dirname(cwd)>/<basename(cwd)>-<port-id>` (fail if exists), iterate top-level entries skipping `.port_session/` (plus `node_modules/`/`.venv/` when `--shallow-dir-clone`), and clone each entry via `cp -cR` (macOS APFS) or `cp --reflink=auto -a` (Linux), falling back automatically to `shutil.copy2`/`shutil.copytree(..., symlinks=True)` on `ENOTSUP`/`EXDEV` (`INFO_PLAIN_DIR_COW_CLONED`). |
| **7** | **macOS Symlinks & `.git` File `info/exclude`** | macOS `/tmp -> /private/tmp`, `/var -> /private/var`, custom workspace symlinks; linked worktrees & submodules where `<workdir>/.git` is a regular file (`gitdir: ...`), not a directory! | 1. Canonicalize all paths with `os.path.realpath()` before CWD matching, URI generation, SQLite queries, or `encodeProjectPath`.<br>2. **Never** open `<workdir>/.git/info/exclude` directly (`ENOTDIR` crash!). Always resolve via `git -C "<workdir>" rev-parse --path-format=absolute --git-path info/exclude` (`mkdir -p` parent `info/`), writing idempotent `# BEGIN PORT-SESSION-EXCLUDE:<port-id>` ... `# END PORT-SESSION-EXCLUDE:<port-id>` fences. |

---

### 4.2 Lifecycle, Disposition, & Worktree CLI Flags & Audit Codes (`manifest.json`)

| Flag / Code | Category | Default / Exit | Deterministic Meaning |
| :--- | :--- | :--- | :--- |
| `--cwd <dir>` (alias `--workdir`) | CLI Flag | `os.getcwd()` | Canonicalized (`realpath`) workspace directory for discovery or porting. |
| `--on-source <keep\|archive\|delete>` | CLI Flag | `keep` (or prompt) | Source session lifecycle action executed strictly in Phase 2 after `TARGET_VALIDATED`. |
| `--worktree <auto\|in-place\|new>` | CLI Flag | `auto` | Workspace strategy (aliases: `--worktree-mode`, `new-worktree` -> `new`). |
| `--worktree-dir <path>` | CLI Flag | Auto (§3.1) | Explicit filesystem path for `--worktree new` target checkout. |
| `--allow-active` (alias `--force-live`) | CLI Flag | `false` | Overrides `ERR_SOURCE_SESSION_ACTIVE`; forces `--on-source keep` and `--worktree new`. |
| `--confirm-offline-agy-archive` | CLI Flag | `false` | Confirms offline `agy` snapshot to `~/.port_session/archived-sources/agy/<id>/` + `agy conversations clean --yes <id>`. |
| `--skip-env-files` / `--no-copy-ignored-local` | CLI Flag | `false` | Excludes `.env*` files (or all gitignored local files) during Step 5 of `--worktree new`. |
| `ERR_SOURCE_SESSION_ACTIVE` | Error | Exit `2` | Source session has live PID, active background task, or active WAL/LS run without `--allow-active`. |
| `ERR_ACTIVE_DISPOSITION_FORBIDDEN` | Error | Exit `2` | `--allow-active` combined with `--on-source archive` or `delete`. |
| `ERR_ACTIVE_INPLACE_FORBIDDEN` | Error | Exit `2` | `--allow-active` combined with `--worktree in-place`. |
| `ERR_EPHEMERAL_SOURCE_WORKTREE_DELETED` | Error | Exit `2` | `--worktree in-place` requested when Phase 2 `agy conversations clean` would delete source worktree. |
| `ERR_SANDBOX_HOST_REQUIRED` | Error | Exit `2` | `port-session` invoked inside sandboxed `agy` tool without host access to `conversations/`. |
| `ERR_GIT_SEQUENCER_IN_PROGRESS` | Error | Exit `2` | Unmerged index or active merge/rebase/cherry-pick/revert/bisect blocks `--worktree new`. |
| `ERR_ROLLBACK_WORKTREE_DIRTY` | Error | Exit `2` | `rollback` refused to remove a `new` worktree modified after porting (pass `--force` to override). |
| `ERR_AGY_DB_BUSY` / `ERR_CODEX_DB_BUSY` | Error | Exit `2` | `rollback` refused raw SQLite write while live `agy` (or `codex` with `--strict-db-restore`) holds WAL writer. |
| `ERR_TARGET_VALIDATION_FAILED` | Error | Exit `3` | Phase 1C target invariant check failed; Phase 1B target auto-rolled back, source session untouched. |
| `ERR_WORKTREE_CLONE_MISMATCH` | Error | Exit `3` | Step 7 `git status --porcelain=v2` differed between source and target worktrees; target auto-rolled back. |
| `WARN_CODEX_DB_BUSY_DEFERRED_BACKFILL` | Manifest | Warning | `codex` rollback restored `rollout-*.jsonl` above `last_watermark` and skipped raw SQLite write due to live `app-server`. |
| `WARN_SOURCE_SESSION_ACTIVE_SNAPSHOT` | Manifest | Warning | Live session snapshotted via `--allow-active`; trailing in-flight tool calls closed with synthetic error output. |
| `WARN_ORPHAN_BACKGROUND_TASK` | Manifest | Warning | Source background command/timer remained running in source harness and is not migrated as a live OS process. |
| `WARN_AGY_OFFLINE_ARCHIVE_KEPT` | Manifest | Warning | Unconfirmed headless offline `agy` archive safely downgraded to `keep` instead of deleting source DB. |
| `WARN_SHARED_WORKTREE_CONFLICT_RISK` | Manifest | Warning | User forced `--worktree in-place` with `--on-source keep`. |
| `WARN_IGNORED_LARGE_FILE_SKIPPED` | Manifest | Warning | Allowlisted gitignored file exceeded `50 MiB` cap and was skipped during `--worktree new` copy. |
| `WARN_SUBMODULE_SYNCED` / `WARN_NON_GIT_UNTRACKED_ARTIFACTS` | Manifest | Warning | Dirty submodule replayed into `new` worktree, or `.port_session/` written in non-git dir without `info/exclude`. |
| `INFO_ORPHAN_BRANCH_CLONED` / `INFO_DETACHED_HEAD_PORTED` / `INFO_PLAIN_DIR_COW_CLONED` | Manifest | Info | Edge-case workspace clone completed via orphan worktree, detached HEAD, or APFS/reflink CoW copy. |
