# Context Reinstatement (Strategy C), Transcript Normalization, & CLI UX Specification

**Document ID:** `SPEC-03`  
**Target Harnesses (Verified Ground Truth):**
- **Anthropic Claude Code (`claude`):** CLI `v2.1.x` (`${CLAUDE_CONFIG_DIR:-~/.claude}/projects/<slug>/<uuid>.jsonl`, `sessions-index.json`)
- **OpenAI Codex CLI (`codex`):** CLI `v0.174.0` (`${CODEX_HOME:-~/.codex}/sessions/YYYY/MM/DD/rollout-<TS>-<uuid>.jsonl`, `state_5.sqlite`)
- **Google Antigravity (`agy`):** CLI `v1.5.29` (`~/.gemini/antigravity-cli/brain/<uuid>/`, `conversation_summaries.db`)

**Cross-Spec Alignment (`SPEC-01` & `SPEC-02`):** `<port-uuid>` = lowercase RFC 9562 UUIDv7; `<port-id>` = `ps-<hex>` (`port_uuid.replace("-","")[20:24]`, widening to `[20:25]` on collision; plus `pv-<hex>` / `pu-<hex>` for `agy` plugins); standardized exit codes `0 / 1 / 2 / 3` (`ERR_*` on `stderr`/JSON); canonicalized `os.path.realpath()` on all workspace/session paths; supervised `subprocess.run` child launch (never `os.execvp`).

---

## 1. Strategy C: Capsule-Backed Hybrid Context Reinstatement

`port-session` defaults to **Strategy C (`--strategy hybrid`)**: every port first materializes a secret-scrubbed **Context Capsule (`capsule.md`)** plus an outside-workspace **Lossless Archive**, then synthesizes a pair-atomic native transcript ledger for targets supporting safe disk resume (`claude`, `codex`), verified in Phase 1C (`SPEC-01 §2.2.2`) by a **Pydantic v2 read-back validator** that falls back automatically to interactive Capsule bootstrap (`--strategy capsule`) on any schema mismatch—and uses Capsule bootstrap natively for `agy`.

### 1.1 Dual-Storage Layout, File Modes, & Worktree-Safe Git Exclusion

```text
~/.port_session/                                  # Outside-repo user archive root (dir 0700)
├── by-id/
│   └── ps-4f2a -> ../archives/<port-uuid>        # Fast CLI lookup symlink for <port-id>
├── archived-sources/{claude,agy}/<session-id>/   # Offline source session archives per SPEC-01 §2.1 (dir 0700)
└── archives/
    └── <port-uuid>/                              # Per-port immutable archive & rollback bundle (dir 0700)
        ├── session_ir.json                       # Canonical lossless unredacted Session IR (file 0600)
        ├── transcript.md                         # Full untruncated line-numbered text transcript (file 0600)
        ├── manifest.json                         # Mirrored content-free Schema-v2 audit manifest (file 0600)
        ├── rollback.json                         # Unified Schema-v2 lifecycle + env mutation ledger (file 0600)
        ├── backup/                               # backup/source/ (SPEC-01 §2.2) + backups/*.bak (SPEC-02 §1.4)
        └── blobs/
            └── <sha256>.<ext>                    # Raw >16 KB tool outputs & decoded media blobs (dir 0700, files 0600)

<target_wt>/.port_session/                        # Excluded via $GIT_COMMON_DIR/info/exclude (dir 0700)
└── ps-4f2a/                                      # Scoped per-<port-id> workspace capsule (dir 0700)
    ├── capsule.md                                # Secret-scrubbed handoff summary, <= 8,000 tokens (file 0600)
    └── manifest.json                             # Content-free Schema-v2 audit manifest (file 0600)
```

1. **Permission Invariant:** Every directory under `~/.port_session/` and `<target_wt>/.port_session/` enforces `0700` (`os.chmod` post-`mkdir`), and every file is written via `0600` temp file + `fsync` + `os.replace`.
2. **Outside-Workspace Archive & Sandbox Visibility:** Untruncated `transcript.md` (preserving exact `#L<start>-L<end>` spans; only binary/base64 media payloads link to `blobs/`) and unredacted `blobs/` live exclusively in `~/.port_session/archives/<port-uuid>/`. When the target runs sandboxed without `--expose-archive`, `capsule.md` §7 annotates `(host-isolated archive; re-run with --expose-archive to grant sandbox read access)`. Passing `--expose-archive` adds `--add-dir ~/.port_session/archives/<port-uuid>` and emits `WARN_UNREDACTED_ARCHIVE_EXPOSED_TO_SANDBOX` to `stderr` + `manifest.json`.
3. **Submodule & Linked-Worktree Safe Git Exclude (`SPEC-01 §3.2`, `SPEC-02 §1.3.B`):** Resolve `git -C "<target_wt>" rev-parse --path-format=absolute --git-path info/exclude` (**never** `<target_wt>/.git/info/exclude`, avoiding `ENOTDIR` on `.git` files). If `rc == 0`, `mkdir -p` parent `info/` and write `# BEGIN PORT-SESSION-EXCLUDE:<port-id>` ... `# END PORT-SESSION-EXCLUDE:<port-id>` listing `/.worktrees/`, `/.port_session/`, and every newly created (`existed_before == False`) workspace customization path relative to `<target_wt>` (unless `--commit-env`, which excludes only `/.worktrees/` and `/.port_session/`). Skip cleanly if `rc != 0`.

### 1.2 Exact `capsule.md` Schema (`<= 8,000` Tokens) & Unified `manifest.json` (Schema v2)

Token budget uses `est_tokens = max(ceil(utf8_bytes / 3.6), word_count)` (hard ceiling: `8,000` tokens / `32,768` UTF-8 bytes, reserving `200 tok` for Markdown headings/fences across the 7 section caps below = `7,800 tok`). Over-budget trimming drops oldest whole `IRTurn` entries in **Section 5** first, then condenses **Section 4**, never splitting tool pairs or dropping **Sections 1–3, 6–7**.

| Section Header (Exact Order in `capsule.md`) | Max Budget | Required Deterministic Contents |
| :--- | :--- | :--- |
| `## 1. Session Lineage` | `250 tok` | `<port-id>`, `<port-uuid>`, `direction` (`<src>-><dst>`), source/target CLI versions & session IDs, UTC timestamp, `strategy_executed`. |
| `## 2. Git, Worktree & Dirty-State Summary` | `600 tok` | `target_cwd` (`realpath`), worktree mode (`new` \| `in-place`), branch, `HEAD` SHA, submodule status, and exact counts + top paths of **staged**, **unstaged**, **untracked**, and **copied ignored** files, plus: *"Do NOT revert or `git checkout` pre-existing dirty worktree changes."* |
| `## 3. Active Tasks & Plan Checklist` | `1,000 tok` | Unified `[ ]` / `[-]` / `[x]` checklist merged from `${CLAUDE_CONFIG_DIR:-~/.claude}/tasks/<id>/*.json` (or `todos/`), Codex `update_plan` / `goals_1.sqlite`, or `agy` `brain/<id>/{task,implementation_plan}.md`. |
| `## 4. Key Decisions & Compaction Context` | `1,200 tok` | Source compaction summaries (`isCompactSummary` / `compacted.message`), user constraints, and architectural invariants. |
| `## 5. Pair-Atomic Recent Turn Window` | `3,800 tok` | Latest complete `IRTurn` records (`User -> AssistantStep*` with 1:1 tool pairs); elided earlier turns cite `~/.port_session/archives/<port-uuid>/transcript.md#L<start>-L<end>`. |
| `## 6. Ported Environment & Degradations` | `550 tok` | Materialized artifacts (`ps-<hex>`, `pv-<hex>`, `pu-<hex>`, rules, skills, MCPs, sandbox/approval tier) + explicit warning codes (`SPEC-01 §4.2`, `SPEC-02 §8.2`). |
| `## 7. Archive & Externalized Blob Pointers` | `400 tok` | Paths to `transcript.md`, `session_ir.json`, and externalized `blobs/<sha256>.<ext>` (with byte sizes, SHA-256 prefixes, and sandbox read-access note). |

#### Exact `capsule.md` Wire Template
```markdown
# Ported Session Context Capsule (`ps-4f2a`)

## 1. Session Lineage
- **Port ID / UUID**: `ps-4f2a` (`0193b5e2-7c40-7a11-9b88-4f2a1c90e3d1`) | **At**: `2026-12-11T19:15:00Z`
- **Direction**: `agy@1.5.29` (`7b401ce9-...`) -> `codex@0.174.0` (`0193b5e2-...`) | **Strategy**: `hybrid`

## 2. Git, Worktree & Dirty-State Summary
- **Workdir**: `/Users/dev/repo/.worktrees/port-ps-4f2a` (`mode: new`, `branch: port/ps-4f2a/feat/auth`, `HEAD: a1b2c3d`)
- **Dirty State (DO NOT REVERT)**: `2` staged (`src/parser.py`, `src/ir.py`), `3` unstaged, `1` untracked (`tests/test_ir.py`)

## 3. Active Tasks & Plan Checklist
- [x] Index full UUID DAG before filtering Claude `progress` records
- [-] Wire Strategy C read-back validator and supervised `subprocess.run` launcher
- [ ] Add `port-session rollback` SHA-256 drift verification tests

## 4. Key Decisions & Compaction Context
- Foreign thinking mapped exclusively to Codex `event_msg.agent_reasoning` (never `response_item.reasoning`).

## 5. Pair-Atomic Recent Turn Window
*(Turns 1–14 archived at `~/.port_session/archives/0193b5e2-.../transcript.md#L1-L410`)*
- **Turn 15 (User)**: Verify `rollout-*.jsonl` picker indexing against `state_5.sqlite` `last_watermark`.
- **Turn 15 (Step 1 `run_command` -> `EXIT 0` -> Assistant)**: Confirmed `rollout_ts > watermark_ts` + `event_msg` populates `preview`.

## 6. Ported Environment & Degradations
- **Active**: `.codex/config.toml` (`2` MCPs), `$CODEX_HOME/ps-4f2a.config.toml` | **Warnings**: `WARN_DANGLING_TOOL_REPAIRED`

## 7. Archive & Externalized Blob Pointers
- Archive (host-isolated; pass `--expose-archive` if sandboxed): `~/.port_session/archives/0193b5e2-.../transcript.md` | Blobs (`3`): `blobs/9f86d081...txt` (`48,120 B`)
```

#### Unified Content-Free `manifest.json` (`schema_version: 2`, Harmonized with `SPEC-02 §1.5`)
Written identically to `<target_wt>/.port_session/<port-id>/manifest.json` and `~/.port_session/archives/<port-uuid>/manifest.json` (**zero** prompt/message/secret text even under `--no-redact`):
```json
{
  "schema_version": 2,
  "port_id": "ps-4f2a",
  "port_uuid": "0193b5e2-7c40-7a11-9b88-4f2a1c90e3d1",
  "direction": "agy->codex",
  "created_at": "2026-12-11T19:15:00Z",
  "source": { "vendor": "agy", "cli_version": "1.5.29", "session_id": "7b401ce9-10e1-4ea0-baa2-678179370b4b", "disposition": "keep" },
  "target": { "vendor": "codex", "cli_version": "0.174.0", "session_id": "0193b5e2-7c45-7d00-8111-9a8b7c6d5e4f", "target_cwd": "/Users/dev/repo/.worktrees/port-ps-4f2a" },
  "strategy_requested": "hybrid",
  "strategy_executed": "hybrid",
  "fallback_reason": null,
  "rolled_back": false,
  "counts": { "ir_turns": 28, "injected_turns": 14, "repaired_dangling_tools": 1, "externalized_blobs": 3, "redactions": 2, "dropped_events": 0 },
  "redaction_disabled": false,
  "environment_items": [
    { "category": "mcp_server", "logical_name": "github", "source_scope": "project", "target_scope": "workspace_config", "source_digest_sha256": "a1b2c3...", "target_rel_path": ".codex/config.toml", "status": "ported", "warning_codes": [] }
  ],
  "degradation_codes": ["WARN_DANGLING_TOOL_REPAIRED"],
  "digests": { "capsule_sha256": "e3b0c442...", "session_ir_sha256": "8f434346...", "target_ledger_sha256": "2c26b46b..." }
}
```

### 1.3 Per-Target Native Injection, Supervised Launch (`subprocess.run`), & Fallback

When `--strategy hybrid` targets `claude` or `codex`, `port-session` slices normalized `IRTurn` records (§2.3) into a **pair-atomic tail window** (`<= 64,000` tokens and `<= 256 KB` serialized JSONL, never slicing inside an `IRTurn`). All three targets launch as **supervised child processes** via `subprocess.run(argv, cwd=target_cwd, check=False)` inheriting TTY `stdin`/`stdout`/`stderr` and forwarding `SIGINT`/`SIGTERM`/`SIGHUP`:
- **`finally` Ephemeral Cleanup (`SPEC-02 §1.2`):** Unlinks ephemeral `0600` `--settings` / `--mcp-config` temp files and `~/.gemini/config/plugins/pu-<hex>/` (unless `--persist-user-mcp` is set).
- **Early-Crash Guard (`SPEC-01 §2.2.3`):** If the child exits non-zero within `< 5.0s` after Phase 2 `--on-source archive|delete`, prompt *"Target CLI exited `<code>` after `<N>s`. Roll back source session `<id>` now? [Y/n]"* (auto-rolling back with exit `3` when `--auto-rollback-on-crash` is set).

#### A. Target: Claude Code (`-> claude`, v2.1.x)
1. **UUIDv4 & Slug Resolution (`SPEC-01 §3.1.3`):** Generate **RFC 4122 UUIDv4** `<new-uuid>` (required by `claude --session-id` / `--resume`). Compute `sanitized = re.sub(r"[^a-zA-Z0-9]", "-", target_cwd.rstrip("/\\") or "/")` under `CLAUDE_DIR = ${CLAUDE_CONFIG_DIR:-~/.claude}`:
   - `len(sanitized) <= 200` (or existing `CLAUDE_DIR/projects/<sanitized[:200]>-*` matches `projectPath == target_cwd` / `.jsonl` `cwd == target_cwd`): write `<project-dir>/<new-uuid>.jsonl` (`0600`) and atomically upsert `sessions-index.json` (`fileMtime: floor(stat.st_mtime_ns / 1e6)`).
   - `len(sanitized) > 200` with no existing hashed dir: stage `<abs_jsonl> = ~/.port_session/archives/<port-uuid>/claude-bootstrap/<new-uuid>.jsonl` (`0600`), pass `<abs_jsonl>` directly to `claude --resume <abs_jsonl>` (initializing Claude's hashed folder on Turn 1), emit `INFO_CLAUDE_LONG_PATH_DIRECT_RESUME` with the exact `--resume <abs_jsonl>` command if `--no-launch` is set, and glob `CLAUDE_DIR/projects/<sanitized[:200]>-*/<new-uuid>.jsonl` during `rollback`.
2. **JSONL Synthesis & Wire Invariants:**
   - **Unbroken Root Chain:** Line 0 `"parentUuid": null`; each subsequent record links strictly to the prior `uuid` (`isSidechain: false`, `userType: "external"`, `cwd: target_cwd`, `sessionId: <new-uuid>`).
   - **Omit Foreign/Unsigned `thinking` & Empty Blocks:** Strip non-Anthropic `thinking` and any `thinking` lacking `signature`; drop empty `content: []` nodes, relink `parentUuid`, and coalesce any resulting same-role neighbors.
   - **Multi-Step Loop Expansion:** For each `IRTurn`, emit `user(user_text)`, then for each `step` in `turn.steps`: emit `assistant(text + tool_use[toolu_<24alnum>])`; if `step.tool_pairs` is non-empty, emit `user(tool_result[])` matching `1:1` in order. Per §2.3 Rule 2, if the final `step` of an `IRTurn` had `tool_pairs`, emit a bridge `assistant` (`stop_reason: "end_turn"`) before the next `IRTurn`. Append terminal handoff turn ending on `role: "assistant"` + `custom-title`.
3. **Phase 1C Validator, Supervised Launch, & Fallback:**
   - Validate single `parentUuid: null` -> leaf chain, strict `user`/`assistant` alternation, zero empty `content`, zero unsigned `thinking`, and 1:1 `tool_use_id` bijection; **always** attach `capsule.md` via `--append-system-prompt-file` so §§2–3 dirty-git/task rules stay active even when 100% of turns fit the tail window:
     `claude --resume <new-uuid-or-abs-jsonl> --append-system-prompt-file "<target_wt>/.port_session/<port-id>/capsule.md" [--settings <0600-json>] [--mcp-config <0600-json>] [--permission-mode <mode>|--dangerously-skip-permissions] [--model <id>] [--effort <lvl>] [--add-dir ...]`
   - **Fallback (Validator Error or `--strategy capsule`):** Unlink `<new-uuid>.jsonl`, revert `sessions-index.json`, set `strategy_executed: "capsule"`, and `subprocess.run`:
     `claude --session-id <new-uuid> --append-system-prompt-file "<target_wt>/.port_session/<port-id>/capsule.md" [mapped flags] "Session ported (<port-id>). Review the injected context capsule and confirm readiness."`

#### B. Target: OpenAI Codex (`-> codex`, v0.174.0)
1. **Clock-Skew-Safe Watermark Path (`SPEC-01 §2.2.2`):** Generate UUIDv7 `<new-uuid>`. Read `backfill_state.last_watermark` from `${CODEX_HOME:-~/.codex}/state_5.sqlite` via read-only `sqlite3` backup snapshot (if present), compute `rollout_ts = max(now_utc, watermark_ts + 1s)`, and write `$CODEX_HOME/sessions/<YYYY>/<MM>/<DD>/rollout-<YYYY-MM-DDTHH-MM-SS>-<new-uuid>.jsonl` (`0600`), guaranteeing `rel_path > last_watermark` with zero pre-launch SQLite write contention.
2. **Rollout, Preview, & Stateless `POST /v1/responses` Wire Invariants:**
   - **Headers & Picker Preview:** Emit Line 0 `session_meta` (`id` & `session_id`: `<new-uuid>`, `cwd: target_cwd`, `originator: "codex_cli_rs"`, `source: "cli"`, `git` metadata) + Line 1 `turn_context`. Prefix the very first `user` message (`response_item` + `event_msg.user_message`) with `<session_title_or_first_human_prompt>` ahead of any prepended `[Ported Session Context Capsule]` block so `state_5.sqlite` `threads.preview` shows the real task summary, not capsule boilerplate.
   - **Foreign Thinking -> `event_msg` ONLY:** Emit `IRAssistantStep.thinking` **only** as `event_msg` (`{"type": "agent_reasoning", "text": "..."}`)—**never** `response_item` `type: "reasoning"` (avoids `400 Bad Request` for missing `encrypted_content` under `"store": false`).
   - **Tool Bijection & Dual Events:** Emit `function_call` (`arguments`: `json.dumps(args_dict)`, non-empty `call_id: "call_<24hex>"`) + `function_call_output` (`call_id` 1:1; or `custom_tool_call` + `custom_tool_call_output` when `call_kind == "custom"` on `codex -> codex`), plus both `response_item` and `event_msg` (`user_message` / `agent_message`) on prose turns, ending with handoff summary referencing `.port_session/<port-id>/capsule.md`.
3. **Phase 1C Validator, Supervised Launch, & Fallback:**
   - Verify Line 0 `session_meta` (`cwd == target_cwd`), `rel_path > last_watermark`, zero `response_item.reasoning`, valid JSON-string `function_call.arguments`, non-empty 1:1 `call_id` bijection, and non-empty first `user_message`.
   - **Launch (`subprocess.run`):** `codex -C "<target_cwd>" [-p <port-id>] [-c ...] [-m <id>] [-s <sandbox>] [-a <approval>|--dangerously-bypass-approvals-and-sandbox] [--dangerously-bypass-hook-trust] [--add-dir ...] resume <new-uuid>`
   - **Fallback:** Unlink rollout, set `strategy_executed: "capsule"`, and `subprocess.run`: `codex -C "<target_cwd>" [mapped flags] "Read .port_session/<port-id>/capsule.md to restore ported session <port-id>, summarize active tasks in 3 bullets, and await instructions."`

#### C. Target: Google Antigravity (`-> agy`, v1.5.29)
1. **Capsule + Plugin Bundle (`strategy_executed: "capsule"`):** Never synthesize `conversations/<id>.db`. Materialize `.agents/plugins/{ps,pv}-<hex>/`, `~/.gemini/config/plugins/pu-<hex>/`, ephemeral `0600` settings JSON, and `<target_wt>/.port_session/<port-id>/capsule.md`.
2. **Supervised Launch (`subprocess.run` in `cwd=target_cwd`):**
   `agy -i "Read .port_session/<port-id>/capsule.md to restore ported session <port-id>, verify active tasks and dirty git state, and continue." --settings "<0600-settings.json>" [--mode plan|accept-edits|auto | --dangerously-skip-permissions] [--sandbox] [--model <id>] [--effort <lvl>] [--add-dir ...]`
   *(When mapped target mode is prompt-before-edit `Default`, omit `--mode` and set `"agentMode": ""` in `--settings` so `agy` `v1.5.16+` does not default to `auto`.)*

---

## 2. Transcript Parsing, Multi-Step IR, & Edge-Case Normalization

### 2.1 Source Compaction, DAG Reconstruction, & Wrapper Stripping

| Source | Primary Ledger Read | Compaction & Graph Traversal Rule | Wrapper / Noise Stripping & Tool Quirks |
| :--- | :--- | :--- | :--- |
| **`claude`** (`v2.1.x`) | `${CLAUDE_CONFIG_DIR:-~/.claude}/projects/<slug>/<uuid>.jsonl` + `tasks/<uuid>/*.json` | **1. Full-File `uuid` Map First:** Index *every* line with `uuid` (`progress` [80–90% of lines], `system`, `saved_hook_context`) **before** filtering `type`.<br>**2. Compaction Floor:** Walk from latest `isSidechain: false` leaf; at `subtype: "compact_boundary"` (`parentUuid: null`), promote child `isCompactSummary: true` into `CompactionCheckpoint`, and traverse `logicalParentUuid` solely for archival `transcript.md`. | **Coalesce Split Streaming Lines:** Merge consecutive active-branch `assistant` lines sharing `message.id` (`msg_...`), concatenating `content[]` and keeping final `usage`, before grouping sequential `assistant(tool_use) -> user(tool_result)` iterations into `IRTurn.steps[]`. |
| **`codex`** (`v0.174.0`) | `${CODEX_HOME:-~/.codex}/sessions/.../rollout-*-<uuid>.jsonl` (or `archived_sessions/`) | **1. Open-Union Reader:** Ignore `world_state` and unknown future `RolloutLine.type` variants.<br>**2. Plaintext vs Encrypted Compaction:** If `type: "compacted"` (`replacement_history`) exists, seed active IR from `replacement_history` + subsequent items. If only opaque `response_item` `compaction` (`encrypted_content`, no plaintext history) or `context_compaction` exists, fall back to full plaintext rollout items so context is never emptied. | **1. Strip Harness Scaffolding:** Drop `response_item.message` starting with `<INSTRUCTIONS>`, `<environment_context>`, `<skills_instructions>`, `<multi_agent_role>`, or `<multi_agent_mode>` (or `provenance.type in {"harness","tool"}`).<br>**2. Non-Standard Calls:** Treat self-contained `web_search_call` / `image_generation_call` as completed `IRToolPair(status="ok")` (no separate output line expected); store raw string `custom_tool_call.input` (`apply_patch`) as `arguments={"_custom_raw_input": str}`, `call_kind="custom"`. |
| **`agy`** (`v1.5.29`) | `brain/<uuid>/.system_generated/logs/transcript_full.jsonl` + `brain/<uuid>/*.md` *(fallback: `transcript.jsonl`, then RO backup of `<uuid>.db`)* | **1. Step Stream & Overflow:** Read `0..N` `step_index`; dereference `file://.../.system_generated/steps/<idx>/output.txt` on `GENERIC` steps.<br>**2. Truncated Fallback Guard:** On `transcript.jsonl` fallback, parse double-stringified `tool_calls[].args` inside `try / except JSONDecodeError` (storing `{"_truncated_raw": val}` when `\n<truncated N bytes>\n` corrupts JSON) and emit `WARN_SOURCE_TRANSCRIPT_TRUNCATED`. | **1. `USER_INPUT` Unwrapping:** Extract `<USER_REQUEST>...</USER_REQUEST>` body; strip `<ADDITIONAL_METADATA>` and `<USER_SETTINGS_CHANGE>`.<br>**2. Preserve `SYSTEM_MESSAGE`:** Extract `<SYSTEM_MESSAGE>...</SYSTEM_MESSAGE>` (subagent `send_message`, async `task-<idx>` completions, hook messages) into `IRTurn(user_kind="system_notification")`—never drop! |

### 2.2 Dangling, Interrupted, Backgrounded, & Evicted Tool Calls

| Source Tool State at Port Time | Detection Condition | Deterministic 1:1 IR Repair | Manifest Warning Code |
| :--- | :--- | :--- | :--- |
| **Interrupted / Crash / Live Snapshot** | `tool_use`, `function_call`/`custom_tool_call`, or `PLANNER_RESPONSE.tool_calls[i]` lacks matching result before next user turn or EOF (after truncating any partial non-JSON EOF line). | Inject immediate paired error result (`is_error: true` on Claude): `"[Ported session: tool execution was interrupted/in-progress at port time]"`. | `WARN_DANGLING_TOOL_REPAIRED` *(+ `WARN_SOURCE_SESSION_ACTIVE_SNAPSHOT` if `--allow-active`)* |
| **Async Backgrounded (`agy` `RUNNING` / `claude` bg task)** | `agy` positional `GENERIC` has `"status": "RUNNING"` (`task-<idx>`) or source background command/timer remains open at EOF. | Pair `tool_calls[i]` immediately with `"[Ported session: background task <id> spawned; status=RUNNING at step time]"`; keep any later completion `SYSTEM_MESSAGE` as its own chronological turn. | `WARN_ORPHAN_BACKGROUND_TASK` *(when uncompleted at port time, matching `SPEC-01 §4.2`)* |
| **Evicted (`agy` `CLEARED`) / Orphan Output** | `GENERIC` has `"status": "CLEARED"` (empty `content`), or orphan `tool_result`/`function_call_output` lacks preceding call. | Pair `CLEARED` with `"[Ported session: historical tool output cleared by source harness]"`; drop unmatched orphan outputs. | `WARN_CLEARED_TOOL_OUTPUT` / `WARN_ORPHAN_TOOL_OUTPUT_DROPPED` |

### 2.3 Multi-Step `session_ir.json` Schema & Turn Alternation Normalizer

```python
class IRToolPair(BaseModel):
    call_id: str                        # Non-empty ID; mapped to toolu_<24alnum> (claude) or call_<24hex> (codex)
    call_kind: Literal["function", "custom", "builtin_self_contained"] = "function"
    tool_name: str                      # e.g., "Bash", "exec_command", "apply_patch", "run_command"
    arguments: dict[str, Any]           # Typed dict (leaf strings scrubbed pre-serialization; json.dumps on -> codex)
    output_text: str                    # Scrubbed text or <=2 KB 40-line stub pointing to blobs/<sha256>.<ext>
    status: Literal["ok", "error", "interrupted_repaired", "running_detached", "cleared"]
    blob_sha256: str | None = None

class IRAssistantStep(BaseModel):
    thinking: list[str] = []            # Omitted on -> claude; event_msg.agent_reasoning ONLY on -> codex
    text: str = ""                      # Assistant prose emitted in this loop iteration
    tool_pairs: list[IRToolPair] = []   # Parallel 1:1 paired calls/results in this iteration

class IRTurn(BaseModel):
    turn_index: int                     # 0-based monotonic index on active non-sidechain branch
    timestamp: str                      # RFC 3339 UTC timestamp
    user_kind: Literal["human", "system_notification", "compaction_summary"]
    user_text: str                      # Coalesced human prompt(s) and/or <SYSTEM_MESSAGE> notifications
    steps: list[IRAssistantStep]        # Ordered multi-iteration agentic loop (1..K steps after normalization)
    transcript_line_span: tuple[int, int]
```

**Deterministic Turn Alternation Normalizer (Executed on IR Window Before Target Synthesis):**
1. **Consecutive User / Notification Coalescing:** Merge adjacent `IRTurn` entries where the earlier entry has `steps == []` (e.g., back-to-back `agy` `SYSTEM_MESSAGE` deliveries or queued user prompts) into a single `IRTurn.user_text` separated by `\n\n### [System Notification @ <ts>]\n`.
2. **Prose-Less Trailing Tool Step Bridge (`-> claude`):** If `turn.steps[-1].tool_pairs` is non-empty (meaning the model turn ended on a `user(tool_result[])` record without trailing assistant prose before the next `IRTurn`), append `IRAssistantStep(text="[Ported session: tool step completed prior to next input]")` on `-> claude` so `user(tool_result[])` never collides with the next `IRTurn`'s `user(user_text)`.
3. **Trailing Unanswered `user` Turn + Handoff Merge:** If the final `IRTurn` has `steps == []` (e.g., `Ctrl-C` after `USER_INPUT`), fold the terminal handoff prompt into that `user_text` and append one handoff `IRAssistantStep`—guaranteeing non-empty `steps` and ending on `role: "assistant"`.

---

## 3. Secret Scrubbing & Content-Addressed Blob Externalization

### 3.1 Execution Order & Pre-Serialization IR Leaf Redaction

To preserve archival fidelity while preventing wire-format corruption (`tool_use_id` / `call_id` mismatch or broken JSON `arguments`), `port-session` executes a strict **4-stage pipeline**:
1. **Lossless Archive Write:** Persist unredacted `session_ir.json` and untruncated text `transcript.md` (`0600`) to `~/.port_session/archives/<port-uuid>/`.
2. **Blob Externalization (§3.2):** Write raw unredacted `> 16 KB` tool outputs and binary/base64 media to `~/.port_session/archives/<port-uuid>/blobs/<sha256>.<ext>` (`0600`), replacing them on an **export clone** of the IR with `<= 2,048`-byte (`20` head + `20` tail line) stubs (`transcript.md` keeps untruncated text outputs so `#L<start>-L<end>` spans never drift; only base64 media links to `blobs/`).
3. **Pre-Serialization Leaf Scrubbing:** Run the table below **strictly on IR string leaves** (`user_text`, `IRAssistantStep.text`, `IRAssistantStep.thinking[]`, `IRToolPair.output_text` stub, leaf `str` values inside `IRToolPair.arguments` recursively, and `capsule.md` prose)—**never** on serialized `.jsonl` lines or envelope/protocol IDs (`uuid`, `parentUuid`, `sessionId`, `tool_use_id`, `call_id`, `message.id`, `requestId`).
4. **Target Serialization & Validation:** Serialize scrubbed IR into `capsule.md` and target `.jsonl`, then run Phase 1C validation.

| Rule ID | Pattern / Detector | Replacement Token | Verified Preservation Guarantees |
| :--- | :--- | :--- | :--- |
| `SEC_ANTHROPIC` | `\bsk-ant-[A-Za-z0-9_-]{20,}\b` | `[REDACTED:ANTHROPIC_KEY]` | Preserves `${ANTHROPIC_API_KEY}` templates. |
| `SEC_OPENAI` | `\bsk-(?:proj\|svcacct\|None)-[A-Za-z0-9_-]{20,}\b` \| `\bsk-[A-Za-z0-9]{32,}\b` | `[REDACTED:OPENAI_KEY]` | Skips short `sk-` test prefixes `< 20` chars. |
| `SEC_GITHUB` | `\b(?:ghp\|gho\|ghu\|ghs\|ghr)_[A-Za-z0-9]{36,}\b` \| `\bgithub_pat_[A-Za-z0-9_]{22,}\b` | `[REDACTED:GITHUB_TOKEN]` | Classic, OAuth, App, & fine-grained PATs. |
| `SEC_GOOGLE` | `\bAIza[0-9A-Za-z_-]{35}\b` \| `\bya29\.[0-9A-Za-z_-]{20,}\b` | `[REDACTED:GOOGLE_CREDENTIAL]` | Google API keys & OAuth2 `ya29.` tokens. |
| `SEC_AWS` | `\b(?:AKIA\|ASIA)[0-9A-Z]{16}\b` *(excluding `AKIAIOSFODNN7EXAMPLE`)* | `[REDACTED:AWS_ACCESS_KEY]` | Skips canonical AWS docs example key. |
| `SEC_AUTH_HDR` | `(?i)(Authorization\s*:\s*(?:Bearer\|Basic)\s+)[^\s"'` + "`" + `]+` \| `(https?://)[^/\s:@]+:[^/\s@]+@` | `\1[REDACTED:AUTH_SECRET]` | Preserves scheme, host/path, and `${VAR}`. |
| `SEC_PEM_KEY` | `-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]+?-----END [A-Z0-9 ]*PRIVATE KEY-----` | `[REDACTED:PRIVATE_KEY]` | RSA, EC, OPENSSH, and PKCS8 key blocks. |
| `SEC_ENV_ASSIGN` | Backtracking-safe regex below (`\1[REDACTED:ENV_SECRET]`) | `\1[REDACTED:ENV_SECRET]` | Preserves `MAX_TOKENS`, `input_tokens`, `*_COUNT/LIMIT/BUDGET/PATH/ENABLED`, `${VAR}`, `""`, `null`, booleans, ints, `<placeholder>`, `os.environ`/`process.env`. |
| `SEC_ENTROPY` | Quoted/assigned single token adjacent to secret keyword passing `is_high_entropy_secret_candidate()` | `[REDACTED:HIGH_ENTROPY]` | Skips prose/SQL with spaces, paths, UUIDs, Git/SRI digests, dotted classes, semver, and protocol IDs (`toolu_`, `call_`, `msg_`, `ps-`). |

```python
SEC_ENV_ASSIGN_RE = re.compile(
    r"(?im)^([ \t]*(?:export[ \t]+)?(?:[A-Z0-9_]*_)?(?:SECRET|TOKEN|PASSWORD|PASSWD|API_KEY|PRIVATE_KEY|ACCESS_KEY|CLIENT_SECRET)"
    r"(?:_[A-Z0-9]+)?(?<!_COUNT)(?<!_BUDGET)(?<!_LIMIT)(?<!_MAX)(?<!_MIN)(?<!_HEADER)(?<!_PATH)(?<!_FILE)(?<!_ENABLED)[ \t]*=[ \t]*)"
    r"(?![ \t]*(?:[\"\']?\$\{?[A-Za-z_]|\"\"[ \t]*(?:#|$)|\'\'[ \t]*(?:#|$)|(?:null|none|true|false|\d+)\b|<[^>]+>|(?:os\.(?:environ|getenv)|process\.env|std::env)|[#\r\n]|$))(\S[^\r\n#]*)"
)
SAFE_PREFIXES = ("toolu_", "call_", "msg_", "req_", "ps-", "pv-", "pu-", "sha1-", "sha256-", "sha384-", "sha512-", "sha256:", "http://", "https://", "file://", "${")

def is_high_entropy_secret_candidate(raw: str) -> bool:
    val = raw.strip("\"'`")
    if len(val) < 24 or any(c.isspace() for c in val) or val.startswith(SAFE_PREFIXES + ("/", "./", "../", "~/")):
        return False
    if re.fullmatch(r"[0-9a-fA-F-]{32,64}", val) or re.fullmatch(r"v?\d+\.\d+\.\d+[-+][0-9A-Za-z.-]+", val):
        return False  # UUIDv4/v7, 32..64-hex Git/SHA digests, semver / git-describe
    if not val.startswith("eyJ") and "." in val and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.]*", val):
        return False  # Dotted module/class names (keeps JWTs eyJ... eligible)
    if ("/" in val or "\\" in val) and re.search(r"\.[A-Za-z0-9]{1,6}$", val):
        return False  # Relative file paths (e.g., packages/auth/TokenValidator.tsx)
    classes = sum(bool(re.search(p, val)) for p in (r"[a-z]", r"[A-Z]", r"\d", r"[^A-Za-z0-9]"))
    return classes >= 3 and shannon_entropy(val) >= 4.3
```

- **`--no-redact` Opt-Out:** Skips Stage 3 leaf scrubbing on `capsule.md` and target `.jsonl`, prints `[WARN] --no-redact set: secrets may be written to <target_wt>/.port_session/<port-id>/capsule.md` on `stderr`, and sets `"redaction_disabled": true` in `manifest.json` (`manifest.json` itself remains 100% content-free).

### 3.2 Content-Addressed Blob Externalization (`blobs/<sha256>.<ext>`)

1. **Triggers:** (a) Any single tool output, dereferenced `agy` `steps/<idx>/output.txt`, or command stdout/stderr **`> 16,384` UTF-8 bytes (`16 KB`)**; (b) every inline base64/binary media item (`image/*`, `application/pdf`, `audio/*`) regardless of size.
2. **Storage & Stubs:** Write raw bytes to `~/.port_session/archives/<port-uuid>/blobs/<sha256>.<ext>` (`0600`, `.txt`/`.json`/`.diff`/`.png`/`.jpg`/`.webp`/`.pdf`). In `capsule.md` and target `.jsonl`, replace `> 16 KB` text with first `20` + last `20` UTF-8 lines (`<= 2,048 B` total) separated by `\n... [Externalized <bytes> B (sha256:<sha256[:12]>) -> ~/.port_session/archives/<port-uuid>/blobs/<sha256>.<ext>] ...\n` (passed through Stage 3 scrubbing), and replace media with `[Externalized <mime> (<bytes> B, sha256:<sha256[:12]>) -> .../blobs/<sha256>.<ext>]`.

---

## 4. CLI & Interactive UX (`port-session`)

### 4.1 Harmonized Subcommand Surface & Flag Contract (`SPEC-01` + `SPEC-02` + `SPEC-03`)

| Subcommand | Canonical Flags & Supported Aliases | Deterministic Product Rules (`SPEC-01` / `SPEC-02` Aligned) |
| :--- | :--- | :--- |
| **`port`** *(default)* | **Core:** `[<session-id>]`, `--from <claude\|codex\|agy\|auto>` (`auto`), `--to <claude\|codex\|agy>`, `--session <id\|latest>`, `--cwd <dir>` (alias `--workdir`), `--strategy <hybrid\|capsule>` (`hybrid`)<br>**Lifecycle & Git (`SPEC-01`):** `--on-source <keep\|archive\|delete>` (`keep`), `--worktree <auto\|in-place\|new>` (`auto`; aliases `--worktree-mode`, `new-worktree`->`new`), `--worktree-dir <path>`, `--target-branch <name>`, `--allow-active` (alias `--force-live`), `--confirm-offline-agy-archive`, `--force-inplace-with-keep`, `--evacuate-vendor-worktree`, `--shallow-dir-clone`, `--skip-env-files`, `--no-copy-ignored-local`, `--max-ignored-file-mb <N>`, `--auto-rollback-on-crash`<br>**Env & Security (`SPEC-02`/`03`):** `--no-env`, `--commit-env`, `--include-global-memory[=ephemeral\|fenced]`, `--persist-global-memory`, `--include-global-skills`, `--import-user-plugins`, `--include-user-mcp`, `--persist-user-mcp`, `--mcp-http-bridge`, `--trust-target`/`--no-trust-target`, `--enable-ported-hooks`, `--force-degraded-hooks`, `--allow-dangerous-permissions`, `--target-model <id>`, `--target-effort <lvl>`, `--no-redact`, `--expose-archive`<br>**Execution:** `--dry-run`, `--no-launch`, `--launch`, `-y`/`--yes`, `--json` | **1. Active Gate (`SPEC-01 §1.3`):** `ACTIVE` source exits `2` (`ERR_SOURCE_SESSION_ACTIVE`) unless `--allow-active`, which clamps `--on-source keep` (`archive\|delete` -> exit `2` `ERR_ACTIVE_DISPOSITION_FORBIDDEN`) and `--worktree new` (`in-place` -> exit `2` `ERR_ACTIVE_INPLACE_FORBIDDEN`).<br>**2. Worktree `auto` (`SPEC-01 §3.1`):** `keep`+`IDLE` -> `new` (`<main>/.worktrees/port-<port-id>` on branch `port/<port-id>/<src_branch>`, or `--detach`; `in-place` with `keep` requires confirm / `--force-inplace-with-keep`). `archive\|delete`+`IDLE` -> `in-place`, **except** inside `agy` ephemeral worktrees (`~/.gemini/antigravity-cli/worktrees/*` or `brain/*/.system_generated/worktrees/*`), where `auto` forces `new` evacuation and `in-place` exits `2` (`ERR_EPHEMERAL_SOURCE_WORKTREE_DELETED`).<br>**3. Offline `agy` Archive (`SPEC-01 §2.1`):** Live LS uses `UpdateConversation(archived: true)`; offline CLI prompts (or uses `--confirm-offline-agy-archive`) to snapshot into `~/.port_session/archived-sources/agy/<id>/` + `agy conversations clean --yes <id>`, downgrading unconfirmed headless runs to `keep` (`WARN_AGY_OFFLINE_ARCHIVE_KEPT`). |
| **`list`** | `--from <claude\|codex\|agy\|all>` (`all`), `--cwd <dir>` (alias `--workdir`), `--all` (alias `--all-workspaces`), `--include-exec`, `--limit <N>` (`20`), `--json` | Read-only discovery across `${CLAUDE_CONFIG_DIR:-~/.claude}/projects/`, `${CODEX_HOME:-~/.codex}/state_5.sqlite` backup + post-watermark scan, and `agy` `conversation_summaries.db` (`SPEC-01 §1.1`). |
| **`inspect`** | `<session-id\|port-id>`, `--from <vendor>`, `--cwd <dir>`, `--json` | Renders `manifest.json` + `rollback.json` drift state for `ps-*`, or dry-run IR/env readiness report for `<session-id>`. |
| **`rollback`** | `<port-id-or-uuid>`, `--force`, `--restore-snapshot`, `--no-restore-source`, `--strict-db-restore`, `--json` | Executes unified `rollback.json` (`schema_version: 2`, `SPEC-01 §2.2.4` + `SPEC-02 §1.4`): surgical fence/key reversal (or `--restore-snapshot` byte restore), `new` worktree removal (`ERR_ROLLBACK_WORKTREE_DIRTY` guard), and automatic archived/deleted source restoration (unless `--no-restore-source`). |
| **`history`** | `--cwd <dir>`, `--all`, `--limit <N>` (`25`), `--json` | Reads `~/.port_session/archives/*/manifest.json` (`port_id`, `direction`, `strategy_executed`, `rolled_back`). |
| **`doctor`** | `--cwd <dir>`, `--json` | Verifies `claude`/`codex`/`agy` binaries, SQLite RO access, `0700` `~/.port_session`, inside-`agy` sandbox `EPERM` (`ERR_SANDBOX_HOST_REQUIRED`), and `info/exclude`. |

### 4.2 Preflight Confirmation Summary Table & Standardized Exit Codes

Unless `-y`/`--yes` is passed, `port-session port` prints the preflight summary to `stderr` and prompts `Proceed with port ps-4f2a? [Y/n]`:

```text
┌─ port-session preflight (ps-4f2a) ──────────────────────────────────────────────────────────┐
│ Lineage        : agy@1.5.29 (7b401ce9)  ──►  codex@0.174.0 (0193b5e2-7c45-7d00-8111...)     │
│ Workspace      : /Users/dev/repo/.worktrees/port-ps-4f2a (new, branch: port/ps-4f2a/main)   │
│ Dirty Tree     : 2 staged, 3 unstaged, 1 untracked (cloned Steps 0-7; porcelain verified)   │
│ Strategy       : hybrid (14/28 turns in rollout JSONL + 4,120-tok capsule.md; fallback: on) │
│ Scrub & Blobs  : 2 leaf secrets redacted | 3 outputs (>16 KB) -> blobs/                     │
│ Environment    : 2 MCPs -> .codex/config.toml | 3 tasks -> capsule §3 | 1 warning:          │
│                  • WARN_DANGLING_TOOL_REPAIRED (step 66 interrupted -> synthetic error pair)│
│ Source Action  : keep (source status: IDLE; isolated via --worktree new)                    │
│ Undo Command   : port-session rollback ps-4f2a                                              │
└─────────────────────────────────────────────────────────────────────────────────────────────┘
```

| Exit Code | Meaning (`SPEC-01` / `SPEC-02` / `SPEC-03`) | Representative `ERR_*` Codes & Guaranteed State |
| :--- | :--- | :--- |
| **`0`** | **Success** | Phase 1A–1C + Phase 2 succeeded; supervised `subprocess.run` child completed (or exited cleanly on `--dry-run` / `--no-launch`). |
| **`1`** | **Unexpected Runtime / OS Error** | Unhandled I/O or internal exception occurred **before** destructive source/target changes. |
| **`2`** | **Preflight / Validation / Safety Block** | Zero destructive changes: invalid CLI args/TTY missing `--yes`, user declined prompt, `ERR_SOURCE_SESSION_ACTIVE`, `ERR_ACTIVE_DISPOSITION_FORBIDDEN`, `ERR_ACTIVE_INPLACE_FORBIDDEN`, `ERR_EPHEMERAL_SOURCE_WORKTREE_DELETED`, `ERR_SANDBOX_HOST_REQUIRED`, `ERR_GIT_SEQUENCER_IN_PROGRESS`, `ERR_ROLLBACK_WORKTREE_DIRTY`, `ERR_ROLLBACK_MODIFIED_BY_USER`, `ERR_AGY_DB_BUSY`, `ERR_CODEX_DB_BUSY`. |
| **`3`** | **Atomic Auto-Rollback Triggered** | Mid-flight failure after target mutation (`ERR_TARGET_VALIDATION_FAILED`, `ERR_WORKTREE_CLONE_MISMATCH`, or `< 5s` crash rollback); target workspace & harness automatically reverted via `rollback.json`, source session intact (`rolled_back: true`). |

### 4.3 Interactive Wizard Flow & `--json` Machine Contract

1. **5-Step Interactive TTY Wizard** *(when `stdin`/`stdout` are TTYs and `--to` or `--session` is omitted)*:
   **(1) Source Session** (`cwd`-filtered across `claude`/`codex`/`agy`, `[IDLE]`/`[ACTIVE]` badges, `Tab` toggles `--all`) $\rightarrow$ **(2) Target Harness** $\rightarrow$ **(3) Source Disposition** (`keep` default, `archive` [with offline `agy` snapshot notice], `delete`) $\rightarrow$ **(4) Worktree Mode** (pre-selected from §4.1 `auto` matrix: `new` for `keep`, `in-place` for `archive|delete` outside `agy` ephemeral worktrees) $\rightarrow$ **(5) Preflight Confirm** (`Enter`/`Y` runs Phase 1–2 + supervised `subprocess.run`).
2. **Headless `--json` Contract:** Unconditionally implies `--no-launch` unless `--launch` is explicitly passed; writes a single JSON object to `stdout` matching `manifest.json` Schema v2 plus `"exit_code": 0|1|2|3`, `"error_code": null | "ERR_..."`, `"capsule_path"`, `"archive_dir"`, and `"launch_argv": [...]`. All progress/warnings write strictly to `stderr`.
