# Adversarial Pair Review: `03-context-capsule-ux.md` (`SPEC-03`)

**Deliverable Reviewed:** `/Users/gonzalo.raposo/contribution/port_session/docs/specs/03-context-capsule-ux.md` (`SPEC-03`, `300` lines)  
**Cross-Referenced Specs & Ground Truth:**
- `/Users/gonzalo.raposo/contribution/port_session/docs/specs/01-lifecycle-git-worktrees.md` (`SPEC-01`)
- `/Users/gonzalo.raposo/contribution/port_session/docs/specs/02-environment-memory-matrix.md` (`SPEC-02`)
- `/Users/gonzalo.raposo/contribution/port_session/docs/research/01-antigravity-agy.md` (`agy` `v1.5.29`)
- `/Users/gonzalo.raposo/contribution/port_session/docs/research/02-claude-code.md` (`claude` `v2.1.x`)
- `/Users/gonzalo.raposo/contribution/port_session/docs/research/03-openai-codex.md` (`codex` `v0.174.0`)

## Round 2 Re-Review Verdict

`VERDICT: APPROVED`

- **Critical Issues Remaining:** `0` (all `4` Round-1 Critical findings verified resolved)
- **Important Issues Remaining:** `0` (all `5` Round-1 Important findings verified resolved)
- **Minor Notes (Non-Blocking Implementation Polish):** `2`

---

## Round 2 Verification Matrix (All 12 Round-1 Findings)

| ID | Round-1 Finding | Resolution in Updated `SPEC-03` (and `SPEC-01` Alignment) | Verification Status |
| :--- | :--- | :--- | :--- |
| **C1** | `os.execvp` launch contract contradicted `SPEC-01` / `SPEC-02`, breaking `pu-<hex>` cleanup and `<5s` crash rollback. | Header (L9), §1.3 (L115–120, L131–133, L143–144, L148–149), §4.2 (L291), and §4.3 (L299) replace `os.execvp` with supervised `subprocess.run(argv, cwd=target_cwd, check=False)` forwarding `SIGINT`/`SIGTERM`/`SIGHUP`, unlinking `pu-<hex>/` + ephemeral `0600` configs in `finally:`, and running `< 5.0s` crash rollback (`--auto-rollback-on-crash` -> exit `3`). | **Verified Fixed** |
| **C2** | Cross-spec drift on exit codes, CLI flags, worktree `auto` defaults/paths/branches, offline `agy` archive, `capsule.md` vs `handoff.md`, `manifest.json`, and `rollback.json`. | Standardized `0/1/2/3` + `ERR_*` across `SPEC-01` & `SPEC-03` (§4.2 L289–294); unified CLI surface & aliases in §4.1 (L262–269); aligned `keep`+`IDLE` -> `new` (`<main>/.worktrees/port-<port-id>`, `port/<port-id>/<src_branch>`), `--allow-active` clamps, and offline `agy` archive (`--confirm-offline-agy-archive` / `WARN_AGY_OFFLINE_ARCHIVE_KEPT`); updated `SPEC-01` L89/L126 to `capsule.md`; mirrored unified Schema-v2 `manifest.json` (`direction` + `environment_items[]`, parsed in Python) & `rollback.json` in `archives/<port-uuid>/`. | **Verified Fixed** |
| **C3** | `IRTurn` flattened multi-iteration tool loops, broke `user <-> assistant` alternation on repaired/prose-less tool steps & consecutive `SYSTEM_MESSAGE` turns, and polluted Codex `preview`. | §2.3 (L174–202) introduces `steps: list[IRAssistantStep]` and the 3-rule **Turn Alternation Normalizer** (coalescing `steps == []` adjacent user/notification turns, inserting a bridge `IRAssistantStep` on `-> claude` after trailing `tool_pairs`, and folding trailing unanswered user turns into the handoff pair). §1.3.B.2 (L138) prefixes Codex Turn-0 `user_message` with the real title/prompt ahead of capsule text. | **Verified Fixed (AST-Compiled)** |
| **C4** | `SEC_ENV_ASSIGN` & `SEC_ENTROPY` (`H >= 4.3`) redacted `MAX_TOKENS`, `""`, `null`, `false`, `${VAR}`, protocol IDs (`toolu_`, `msg_`), JSON `arguments`, prose, SQL, and relative/class paths. | §3.1 (L209–247) enforces Stage-3 pre-serialization IR leaf scrubbing (never touching `.jsonl` envelopes/IDs) with backtracking-safe `SEC_ENV_ASSIGN_RE` and `is_high_entropy_secret_candidate()`. Executed verbatim from `SPEC-03` L228–246 against `33` positive/negative unit assertions in Python 3 (`exit 0`). | **Verified Fixed (Unit-Tested)** |
| **I1** | Codex pre-launch `state_5.sqlite` row check deadlock & clock-skew watermark failure. | §1.3.B.1 & §1.3.B.3 (L136, L142) + `SPEC-01` §2.2.2 (L88) compute `rollout_ts = max(now_utc, watermark_ts + 1s)` and validate the rollout file + watermark invariant read-only with zero pre-launch SQLite writes. | **Verified Fixed** |
| **I2** | Unspecified Claude `<new-uuid>` version, root `"/"` slugging, and `>200`-char `--no-launch` / `rollback` cleanup gaps. | §1.3.A.1 (L122–124) mandates RFC 4122 UUIDv4, guards `target_cwd.rstrip("/\\") or "/"`, emits `INFO_CLAUDE_LONG_PATH_DIRECT_RESUME` under `--no-launch`, and globs `CLAUDE_DIR/projects/<sanitized[:200]>-*/<new-uuid>.jsonl` on `rollback`. | **Verified Fixed** |
| **I3** | Truncated stubs in archival `transcript.md`, unspecified blob-vs-scrub order, and sandbox read `EPERM` without `--expose-archive`. | §1.1 (L41) & §3.1 (L209–213) keep `transcript.md` text untruncated, enforce the 4-stage `archive -> blobs/ -> stub -> leaf-scrub -> serialize` order, annotate host-isolated archives under sandbox, and emit `WARN_UNREDACTED_ARCHIVE_EXPOSED_TO_SANDBOX` on `--expose-archive`. | **Verified Fixed** |
| **I4** | Missing `SPEC-02` target launch flags and missing `capsule.md` attachment on full-window `claude --resume`. | §1.3.A.3 (L131), §1.3.B.3 (L143), and §1.3.C.2 (L149) propagate full `SPEC-02` mapped flags (`--model`/`-m`, `--effort`, permission/bypass flags, `--add-dir`) and unconditionally attach `--append-system-prompt-file ...capsule.md` on `claude`. | **Verified Fixed** |
| **I5** | Source normalization gaps for Codex encrypted `compaction`, `custom_tool_call` / `web_search_call`, and `agy` truncated `args` JSON. | §2.1 (L161–162) & §2.3 (L177) fall back to full plaintext rollout items on encrypted-only compaction, model `call_kind="custom"` (`_custom_raw_input`) & `call_kind="builtin_self_contained"`, and guard `agy` `transcript.jsonl` `args` parsing with `try/except JSONDecodeError`. | **Verified Fixed** |
| **M1–M3** | Hardcoded `~/.claude/`, `0`-token heading slack in `capsule.md`, complete `info/exclude` registration, and undefined `--exec` on `--json`. | Resolved across L5, L42, L46–56 (`3,800 tok` §5 + `200 tok` overhead), L122, L160, L264–265, and L300 (`--launch` defined explicitly in §4.1). | **Verified Fixed** |

---

## Minor Notes (Non-Blocking Implementation Polish)

1. **M-R2-1 (`call_kind == "builtin_self_contained"` target emission, §1.3.A.2 / §1.3.B.2 & §2.3 L177):** When synthesizing target `.jsonl` from a Codex `IRToolPair` with `call_kind == "builtin_self_contained"` (`web_search_call` / `image_generation_call`), render it either as assistant commentary prose or as a synthetic 1:1 `tool_use`/`tool_result` (`function_call`/`function_call_output`) pair rather than a standalone tool-call item.
2. **M-R2-2 (`--strategy hybrid` fallback vs Phase 1C `ERR_TARGET_VALIDATION_FAILED`, §1.3 L15 / L132 / L144 vs §4.2 L294):** In code, run the Strategy C transcript validator inside Phase 1B/1C with automatic downgrade to `strategy_executed = "capsule"` (`fallback_reason` recorded in `manifest.json`), raising `ERR_TARGET_VALIDATION_FAILED` (exit `3` auto-rollback) only if the Capsule/Environment Phase 1C checks themselves fail.
