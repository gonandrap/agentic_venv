# Adversarial Pair Review: `01-lifecycle-git-worktrees.md` (`SPEC-01`)

**Deliverable Reviewed:** `/Users/gonzalo.raposo/contribution/port_session/docs/specs/01-lifecycle-git-worktrees.md` (lines 1–300, Round 2 revision)  
**Cross-Referenced Ground Truth:**
- `/Users/gonzalo.raposo/contribution/port_session/docs/specs/02-environment-memory-matrix.md` (`SPEC-02`, §1.1–1.5, §5.4, §8)
- `/Users/gonzalo.raposo/contribution/port_session/docs/specs/03-context-capsule-ux.md` (`SPEC-03`, §1.1–1.3, §4.1–4.2)
- `/Users/gonzalo.raposo/contribution/port_session/docs/research/01-antigravity-agy.md`, `02-claude-code.md`, `03-openai-codex.md`
- Empirical Round 2 Git plumbing sandbox verification in `/tmp/port_git_r2_verify` (`GIT_CONFIG_GLOBAL=/dev/null git`, `git version 2.54.0`)

## Round 2 Re-Review Verdict

`VERDICT: APPROVED`

- **Critical Issues Remaining:** `0` (all 4 Round-1 Critical findings `C1`–`C4` verified resolved and empirically re-tested)
- **Important Issues Remaining:** `0` (all 6 Round-1 Important findings `I1`–`I6` verified resolved)
- **Minor Notes (Non-Blocking Implementation Polish):** `2` (all 3 Round-1 Minor items `M1`–`M3` resolved; 2 small implementation polish notes below)

---

## Round 2 Verification Matrix (All 13 Round-1 Findings + Cross-Spec Rulings)

| ID | Round-1 Finding | Resolution in Updated `SPEC-01` | Verification Status |
| :--- | :--- | :--- | :--- |
| **C1** | Staged renames (`2 RM` / `R100`) left ghost `? <old>` files in `$TARGET_WT`; `git add -N` (`1 .A`) degraded to `?`; macOS BSD `xargs -0 -I{}` 255-byte path limit. | `§3.2` Steps 2–3 (lines 173–204) pass `--no-renames` on all `git diff` invocations, unlink deleted/renamed-from paths via Python NUL-split `os.unlink`, and replay `1 .A ` entries via `git add -N`. Re-tested end-to-end in `git 2.54.0` across `1 AD`, `1 AM`, binary `1 MM`, `1 D.`+untracked, `1 .D`, `1 .A`, `1 MD`, `2 RM`, `1 .M`, and symlinks -> **0-byte porcelain diff**. | **Verified Fixed (Sandbox-Tested)** |
| **C2** | Unborn/orphan branch clone crashed Step 3 (`No such file or directory` due to missing `checkout-index -a -f`) and `<2.42` `git init` fallback crashed `rollback` (`worktree remove`). | `§3.2` Step 1–2 (lines 157–180) & `§4.1` Case 2 (line 263) unify `DIFF_BASE=4b825dc6...` through Step 2's `checkout-index -a -f`, using `worktree add --orphan` (`>= 2.42`) or ephemeral `commit-tree` + `worktree add --detach` + `symbolic-ref HEAD` + `read-tree --empty` (`< 2.42`), preserving `git worktree remove` rollback. | **Verified Fixed (Sandbox-Tested)** |
| **C3** | `codex` rollback executed unconditional `INSERT OR REPLACE` into live WAL SQLite DBs underneath `codex app-server`. | `§2.2.4` (line 98) & `§4.2` (lines 290, 293) restore `rollout-*.jsonl` first (above `last_watermark` if needed so `codex resume <id>` works immediately), check `lsof`/`ps` for live `codex`/`codex-app-server` writers, and skip out-of-band SQLite writes when busy (`WARN_CODEX_DB_BUSY_DEFERRED_BACKFILL`, or exit `2` `ERR_CODEX_DB_BUSY` with `--strict-db-restore`). | **Verified Fixed** |
| **C4** | 5 cross-spec conflicts (`rollback.json` v1 vs v2, exit codes `12..17` vs `0..3`, `subprocess.run` vs `execvp`, `handoff.md` / pre-launch `state_5.sqlite` check, Codex main-checkout hook pollution). | Harmonized across `§1`–`§4`: (1) `§3.3` (lines 220–252) uses `schema_version: 2` superset matching `SPEC-02 §1.4` + `lifecycle_state`/`git_worktree`/`source_disposition`; (2) exit codes standardized to `0..3` (lines 12, 283–292) & CLI flags harmonized (`--worktree`, `--cwd`, `--allow-active` + aliases); (3) supervised `subprocess.run` standardized (line 93); (4) Phase 1C validates `capsule.md` & watermark rollout (lines 88–89); (5) Codex linked-worktree hooks use `SPEC-02 §5.4` CWD-gated wrapper in `$CODEX_HOME/hooks.json` (line 125). | **Verified Fixed** |
| **I1** | Nested `<main_checkout_root>/.worktrees/port-<port-id>` inside `$SOURCE_WT` risked untracked pollution / self-copy. | `§3.2` Step 0 (lines 137–143) registers `/.worktrees/` and `/.port_session/` in `$GIT_COMMON_DIR/info/exclude` *before* Step 1, and Steps 4, 5, and 7 explicitly filter both directories. Verified in sandbox with nested `$SOURCE_WT/.worktrees/port-ps-4f2a`. | **Verified Fixed (Sandbox-Tested)** |
| **I2** | `<port-id>` header cited bits `[80:100]` instead of `SPEC-02`'s `[20:24]` hex slice (`[80:96]`). | Line 11 specifies `<hex> = port_uuid.replace("-", "")[20:24]` (bits `[80:96]`, widening to `[20:25]` on collision). | **Verified Fixed** |
| **I3** | `port/${SRC_BRANCH}-${PORT_HEX}` risked `refs/heads/` D/F collisions with existing `port/<prefix>` branches. | `§3.2` lines 151 & 160 namespace under `port/${PORT_ID}/${SRC_BRANCH}` (`port/ps-4f2a/feat/auth`). Verified alongside pre-existing `port/feat` branch with zero D/F conflict. | **Verified Fixed (Sandbox-Tested)** |
| **I4** | `agy` ephemeral worktree check omitted `brain/*/.system_generated/worktrees/*`. | `§2.1` (line 60) & `§3.1` (line 115) guard both `~/.gemini/antigravity-cli/worktrees/*` and `brain/*/.system_generated/worktrees/*`. | **Verified Fixed** |
| **I5** | Claude `>200`-char encoded path handling omitted in liveness (`§1.2`) and target binding (`§3.1`). | `§1.2` (line 35), `§2.2.2` (line 87), and `§3.1` (line 124) specify `<encoded-or-sanitized[:200]*>` scan and `claude --resume <abs_jsonl>` bootstrap staging. | **Verified Fixed** |
| **I6** | Codex `threads.updated_at_ms` nullability and missing `preview <> ''` / interactive `source` filter. | `§1.1` (line 26) & `§1.2` (line 36) use `COALESCE(updated_at_ms, updated_at * 1000)` and `preview <> '' AND source IN ('cli', 'vscode', '{"custom":"atlas"}', '{"custom":"chatgpt"}')`. | **Verified Fixed** |
| **M1–M3** | `ps comm=` truncation, submodule Step 7 porcelain check, and macOS `cp -cR` non-APFS / pre-existing target fallback. | Resolved in `§1.2` line 35 (`comm=,args=`), `§3.2` Steps 6–7 & `§4.1` Case 4b (recursive `--no-renames` + Step 7 check), and `§4.1` Case 6 (per-entry CoW + `ENOTSUP`/`EXDEV` `shutil` fallback). | **Verified Fixed** |

---

## Minor Notes (Non-Blocking Implementation Polish)

1. **M-R2-1 (Fence Wrapping in Step 0 `info/exclude`, `§3.2` lines 139–143 & `§4.1` Case 7 line 268):** During implementation, write Step 0's `/.worktrees/` and `/.port_session/` entries inside `# BEGIN PORT-SESSION-EXCLUDE:<port-id>` ... `# END PORT-SESSION-EXCLUDE:<port-id>` (rather than bare top-level lines) so Phase 1B extends a single per-port block and `port-session rollback <port-id>` leaves `$GIT_COMMON_DIR/info/exclude` byte-clean when the last port rolls back.
2. **M-R2-2 (`threads.rollout_path` Sync When Restoring Deleted Codex Rollout Under Fresh UTC Path, `§2.2.4` line 98):** When `codex` rollback writes a backed-up `rollout-*.jsonl` to a fresh current-UTC path (because `backfill_state.last_watermark` advanced) *and* zero Codex writers are active so `INSERT OR REPLACE` runs on `state_5.sqlite`, bind the updated `rollout_path` in the `threads` row rather than the old pre-delete path.
