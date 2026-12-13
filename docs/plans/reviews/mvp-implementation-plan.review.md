# Adversarial Pair Review: `mvp-implementation-plan.md` (Round 2 Re-Review)

**Deliverable Reviewed:** `/Users/gonzalo.raposo/contribution/port_session/docs/plans/mvp-implementation-plan.md` (lines `1–338`, Round 2 revision)  
**Cross-Referenced Specs:**
- `/Users/gonzalo.raposo/contribution/port_session/docs/specs/architecture.md` (`ARCH-01`, lines `1–357`)
- `/Users/gonzalo.raposo/contribution/port_session/docs/specs/01-lifecycle-git-worktrees.md` (`SPEC-01`, lines `1–300`)
- `/Users/gonzalo.raposo/contribution/port_session/docs/specs/02-environment-memory-matrix.md` (`SPEC-02`, lines `1–1048`)
- `/Users/gonzalo.raposo/contribution/port_session/docs/specs/03-context-capsule-ux.md` (`SPEC-03`, lines `1–300`)

## Round 2 Review Verdict

`VERDICT: APPROVED`

- **Critical Issues Remaining:** `0` (`C1`–`C2` verified resolved)
- **Important Issues Remaining:** `0` (`I1`–`I2` verified resolved)
- **Minor Notes (Non-Blocking Implementation Polish):** `2` (`M1`–`M2` verified resolved; `2` tiny implementation notes `M-R2-1`–`M-R2-2` below)

---

## 1. Three-Axis Verification Summary

| Axis | Verification Scope | Round 2 Status | Evidence |
| :--- | :--- | :--- | :--- |
| **1. 1:1 Interface Consistency** | `21` modules, `33` schemas/enums, `13` `VendorAdapter` methods, `9` translators, `Orchestrator` & `cli` (`ARCH-01 §§2–7`) | **PASS** | All module paths, model/field names (`PortIds.target_session_id`, `MutationRecord.tracked_key_paths`), `utils/redact.py` exports (`L43`), `cli_c` `argv` pairs (`L43, L65`), and flattened `port --json` serialization (`L321`) match `ARCH-01` + `SPEC-03 §4.3.2` verbatim. |
| **2. File Disjointness & Acyclic DAG** | Sequential foundation (`Tasks 1 -> 2 -> 3`), 3-way parallel adapters (`Tasks 4 || 5 || 6`), integration (`Task 7`) | **PASS** | `adapters/base.py` guards `TransactionManager` under `if TYPE_CHECKING:` (`L42, L69`), `Task 3` runs strictly after `Task 2` (`L330`), and `Tasks 4, 5, 6` touch **100% disjoint source and test files** (`L331`). |
| **3. Spec Coverage & Offline TDD Rigor** | AST-verified `pytest` blocks, offline `uv`, hermetic `$HOME` + `GIT_CONFIG_GLOBAL=/dev/null`, 6-pair E2E | **PASS** | All `8` fenced Python blocks parsed via `ast.parse` on `/usr/local/bin/python3` (`exit 0`); hermetic `tests/conftest.py` (`L20, L39`), `read_environment` + `write_environment` tests (`Tasks 4–6`), and 6-pair E2E env + rollback snapshot checks (`L303–307`) are pinned. |

### Verified Disjoint File Ownership & Subagent Execution Schedule

| Execution Wave | Task(s) | Owned Source & Test Files (Zero Overlap Across All 7 Tasks) |
| :--- | :--- | :--- |
| **Wave 1 (Sequential)** | **Task 1** | `pyproject.toml`, `src/port_session/{__init__,models}.py`, `src/port_session/adapters/{__init__,base}.py`, `src/port_session/utils/{__init__,paths,redact,toml_merge,frontmatter}.py`, `tests/{conftest,test_models_and_utils}.py` |
| **Wave 2 (Sequential)** | **Task 2** | `src/port_session/{transactions,git_ops}.py`, `tests/test_transactions_and_git.py` |
| **Wave 3 (Sequential)** | **Task 3** | `src/port_session/translators/{__init__,rules_memory,skills_plugins,hooks,mcp_permissions,capsule}.py`, `tests/test_translators_and_capsule.py` |
| **Wave 4 (3-Way Parallel)** | **Task 4** | `src/port_session/adapters/claude.py`, `tests/test_adapter_claude.py` |
| **Wave 4 (3-Way Parallel)** | **Task 5** | `src/port_session/adapters/codex.py`, `tests/test_adapter_codex.py` |
| **Wave 4 (3-Way Parallel)** | **Task 6** | `src/port_session/adapters/agy.py`, `tests/test_adapter_agy.py` |
| **Wave 5 (Integration)** | **Task 7** | `src/port_session/{orchestrator,cli,__main__}.py`, `tests/test_e2e_matrix.py` |

---

## 2. Round 1 Finding Resolution Verification (`C1`–`C2`, `I1`–`I2`, `M1`–`M2`)

### Critical Findings — All Resolved

1. **`C1` (`Task 2 -> Task 3` Runtime Dependency & `adapters/base.py` `TYPE_CHECKING` Guard) — VERIFIED FIXED:**
   - `Task 1` (`lines 42, 69`) explicitly mandates `from __future__ import annotations` + `if TYPE_CHECKING:` for `TransactionManager` inside `src/port_session/adapters/base.py`, ensuring `Task 1` passes `pytest` before `src/port_session/transactions.py` exists.
   - Dependency Matrix (`line 330`) enforces strict sequential ordering `Task 1 -> Task 2 -> Task 3` before fanning out into 3-way parallel `Task 4 || Task 5 || Task 6` (`line 331`).

2. **`C2` (`scrub_text` Double-Redaction, Layer-2 `p.toml` Shadow Seed, & Flattened `port --json` Contract) — VERIFIED FIXED:**
   - `Task 1` (`lines 48–50, 69`) specifies that `SEC_ENV_ASSIGN`, `SEC_AUTH_HDR`, and `SEC_ENTROPY` skip candidate values already containing `"[REDACTED:"` without incrementing `n`, keeping `n == 1` and `"[REDACTED:ANTHROPIC_KEY]"` intact alongside verbatim `SEC_ENV_ASSIGN_RE`.
   - `Task 1` (`lines 43, 61–65`) seeds `(tmp_path / "p.toml").write_text("[sandbox_workspace_write]\nnetwork_access = true\nwritable_roots = []\n")` before `merge_codex_4layer_config(...)` and pins `cli_c` as `["-c", "key=toml_val", ...]` `argv` pairs.
   - `Task 7` (`lines 302, 306, 321`) specifies emitting flattened `(res.manifest.model_dump() if res.manifest else {}) | res.model_dump(exclude={"manifest"})` JSON on `port --json`, aligning `PortResult` (`ARCH-01 L199`) with `SPEC-03 §4.3.2` (`L300`) and `out["schema_version"] == 2`.

### Important Findings — All Resolved

3. **`I1` (`{Claude,Codex,Agy}Adapter.read_environment` / `write_environment` TDD & 6-Pair E2E Rollback Checks) — VERIFIED FIXED:**
   - Added dedicated failing roundtrip tests in `Task 4` (`test_claude_read_and_write_environment_roundtrip`, `lines 185–189`), `Task 5` (`test_codex_read_and_write_environment_sqlite_memories_and_4layer_toml`, `lines 234–238`), and `Task 6` (`test_agy_read_environment_and_validate_target_64char_mcp_zero_ps_variables`, `lines 271–277`).
   - Strengthened `Task 7` (`lines 303–307`) to assert `len(out["environment_items"]) > 0` and verify `snapshot_tree_sha256(repo, fake_home) == pre_snap` after `rollback`.

4. **`I2` (`dst="codex"` `/bin/sh -c` Wrapper Test, Hermetic `$HOME` `conftest.py`, & Offline `AgyAdapter.validate_target`) — VERIFIED FIXED:**
   - `Task 3` (`lines 136–140`) asserts `"WARN_MCP_SHELL_ENV_EXPANSION_WRAPPED"` on `dst="codex"` separately from `dst="claude"` secret demotion and `//etc/passwd` root anchoring.
   - Global Constraints (`line 20`) and `Task 1` (`lines 39, 45, 67, 70`) introduce `tests/conftest.py` with an `autouse` fixture isolating `HOME`, `CLAUDE_CONFIG_DIR`, `CODEX_HOME`, `CLAUDE_CODE_TMPDIR`, `ANTIGRAVITY_LS_ADDRESS=""`, `GIT_CONFIG_GLOBAL=/dev/null`, `GIT_CONFIG_NOSYSTEM=1`, and mock CLI `PATH` shims.
   - `Task 6` (`lines 272, 282`) specifies pure-Python offline enforcement of JSON syntax, `<=8`-char plugin IDs, zero `ps-<hex>` `variables`, `<=64`-char MCP tool IDs, and Tier-1 `"agentMode": ""` inside `AgyAdapter.validate_target`.

### Minor Findings — All Resolved

5. **`M1` & `M2` — VERIFIED FIXED:**
   - `SEC_ENV_ASSIGN_RE`, `shannon_entropy`, `is_high_entropy_secret_candidate`, and `worktree_root`-relative `git_exclude_upsert` paths documented in `Task 1` (`lines 43, 53`).
   - Pre-`by-id/` `execute_rollback` lookup (`Task 2 L110`), `--launch -> PortOptions.force_launch=True`, and bare-arg default `"port"` pre-dispatch (`Task 7 L316, L321`) documented and tested.

---

## 3. Non-Blocking Implementation Polish Notes (During Task 7 Execution)

1. **`M-R2-1` (`snapshot_tree_sha256` Scope in `test_e2e_matrix.py`, `Task 7 lines 303, 307`):** Because `port-session rollback` intentionally preserves the audit trail under `~/.port_session/archives/<port-uuid>/` (`rolled_back: true` in `manifest.json`, `lifecycle_state: "ROLLED_BACK"` in `rollback.json` for `port-session history`) and SQLite page/timestamp metadata (`sessions-index.json` `fileMtime` / WAL frames) may re-serialize on restore, implement `snapshot_tree_sha256(repo, fake_home)` to exclude `fake_home / ".port_session"` (and normalize SQLite row dumps / `sessions-index.json` `fileMtime` where applicable) while strictly hashing every byte of `repo` (including `.git/info/exclude` and worktree list) and vendor config files (`~/.claude*`, `~/.codex`, `~/.gemini`).
2. **`M-R2-2` (Empty `argv == []` Guard in `cli.py` Pre-Dispatch, `Task 7 line 321`):** When prepending `"port"` in `cli.py`, handle both empty `argv` (`not argv`, e.g. bare `port-session` launching the interactive TTY wizard) and `argv[0] not in {"port", "list", "inspect", "rollback", "history", "doctor", "-h", "--help", "--version"}` so `argv[0]` never raises `IndexError` on zero arguments.
