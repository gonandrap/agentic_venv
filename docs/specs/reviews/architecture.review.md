# Adversarial Pair Review: `architecture.md` (`ARCH-01`)

**Deliverable Reviewed:** `/Users/gonzalo.raposo/contribution/port_session/docs/specs/architecture.md` (lines `1–357`, Round 2 revision)  
**Cross-Referenced Upstream Specs & Ground Truth:**
- `/Users/gonzalo.raposo/contribution/port_session/docs/specs/01-lifecycle-git-worktrees.md` (`SPEC-01`, lines `1–300`)
- `/Users/gonzalo.raposo/contribution/port_session/docs/specs/02-environment-memory-matrix.md` (`SPEC-02`, lines `1–1048`)
- `/Users/gonzalo.raposo/contribution/port_session/docs/specs/03-context-capsule-ux.md` (`SPEC-03`, lines `1–300`)
- Round-2 polish notes in `/Users/gonzalo.raposo/contribution/port_session/docs/specs/reviews/*.review.md`

## Round 2 Re-Review Verdict

`VERDICT: APPROVED`

- **Critical Issues Remaining:** `0` (Round-1 Critical `C1` verified resolved)
- **Important Issues Remaining:** `0` (all `4` Round-1 Important findings `I1`–`I4` verified resolved)
- **Minor Notes (Non-Blocking Implementation Polish):** `1` (both Round-1 Minor items `M1`–`M2` resolved)

---

## 1. Empirical Sandbox, AST, Wire-Schema, & Offline `uv` Verification

1. **Python 3.12 AST & `StrictModel` Type-Hint Verification (`PASS`):**
   - Parsed all `6` fenced Python blocks in updated `architecture.md` via `ast.parse` on `/usr/local/bin/python3` (`CPython 3.12.8`) with zero syntax errors.
   - Executed all `6` blocks inside an isolated Pydantic v2 (`2.14.4`) harness:
     - All **`32` `StrictModel` subclasses** (`ConfigDict(extra="forbid")`) generated valid JSON schemas (`model_json_schema()`).
     - `typing.get_type_hints()` resolved cleanly across all **`32` models** and **`75` functions/methods** (`utils/*`, `git_ops.py`, `TransactionManager`, `VendorAdapter`, `translators/*`, `Orchestrator`, `cli.py`).
2. **Upstream Wire-Payload Validation (`PASS`):**
   - Validated the verbatim `rollback.json` JSON payload from `SPEC-01 §3.3` against `RollbackJournalV2.model_validate_json(...)` (`extra="forbid"`) -> **passed**.
   - Validated the verbatim `manifest.json` JSON payload from `SPEC-03 §1.2` against `ManifestV2.model_validate_json(...)` (`extra="forbid"`) -> **passed**.
3. **Offline `uv` Cache & `pyproject.toml` Verification (`PASS`):**
   - Materialized Section 1.2's `pyproject.toml` in a temporary directory and verified offline installation:
     ```bash
     uv venv .venv --offline --python /usr/local/bin/python3
     uv pip install --offline --python .venv/bin/python -e ".[dev]"
     .venv/bin/pytest
     ```
   - Installed all `13` cached wheels (`hatchling==1.33.0`, `pydantic==2.14.4`, `pydantic-core==2.50.5`, `tomlkit==0.15.3`, `pyyaml==6.0.3`, `pytest==9.2.0`, `pluggy==1.7.0`, `iniconfig==2.3.1`, `packaging==26.4`, `pygments==2.21.0`, `annotated-types==0.8.0`, `typing-extensions==4.16.0`, `typing-inspection==0.4.5`) in `26ms` with `--offline` and zero network calls.
4. **Acyclic Module Dependency Graph Verification (`PASS`):**
   - Verified strict topological ordering across Section 2 (`lines 73–82`):
     `cli.py` $\rightarrow$ `orchestrator.py` $\rightarrow$ `adapters/*` $\rightarrow$ `translators/*` $\rightarrow$ `transactions.py` $\rightarrow$ `git_ops.py` $\rightarrow$ `utils/*` $\rightarrow$ `models.py`
   - Zero runtime cycles exist (`SessionWriteResult` & `EnvWriteResult` reside in `models.py`, and `transactions.py` imports `VendorAdapter` exclusively under `from __future__ import annotations` + `if TYPE_CHECKING:`).

---

## 2. Round 2 Verification Matrix (All 7 Round-1 Findings)

| ID | Round-1 Finding | Resolution in Updated `ARCH-01` (`architecture.md`) | Verification Status |
| :--- | :--- | :--- | :--- |
| **`C1`** | `write_environment` & `EnvironmentBundle` omitted `target_session_id`, `tasks`, `plan_markdown`, `src`/`source_session_id`/`src_roots`, and `source_model`/`source_effort` mapping. | `PortIds` (L101–102, L260) pre-binds `target_session_id` (`UUIDv4` for `claude`, `UUIDv7` for `codex`/`agy`); `EnvironmentBundle` (L162–166) carries `source_vendor`, `source_session_id`, `src_roots`, `source_model`, `source_effort`, `tasks`, and `plan_markdown` (populated in `read_environment(session_ir, src_roots, opts)` at L299); `write_environment` (L300) accepts `dst_roots` + `ids`; `build_launch_command` (L303) accepts `session_ir`; and `map_model_and_effort` is declared at L324. | **Verified Fixed (Type-Checked)** |
| **`I1`** | Inverted `TR --> AD` runtime dependency (`SessionWriteResult`/`EnvWriteResult` in `adapters/base.py`) & unguarded `transactions.py <-> adapters/base.py` cycle. | `SessionWriteResult` and `EnvWriteResult` moved to `models.py` (L50, L65, L186–192); Section 2 Mermaid DAG updated (`TR --> TX & UT`, L78); `from __future__ import annotations` + `if TYPE_CHECKING:` mandated for `VendorAdapter` in `transactions.py` (L82, L264). | **Verified Fixed** |
| **`I2`** | `execute_rollback` dropped `restore_source` warnings, `VendorAdapter` lacked target session cleanup, untyped journal dicts, and dot-fragile `tracked_keys: list[str]`. | `WorktreeJournal` & `SourceDispositionJournal` typed as `StrictModel`s (L204–209, validated against `SPEC-01 §3.3` JSON); `MutationRecord.tracked_key_paths: list[list[str]]` + `array_match_substr` + backup-value restore specified across `models.py`/`toml_merge.py`/`transactions.py` (L210–213, L248–252, L280–285); `VendorAdapter.cleanup_target_session` added (L304, L308); `execute_rollback` returns `tuple[RollbackJournalV2, list[DiagnosticWarning]]` (L283). | **Verified Fixed (Wire-Tested)** |
| **`I3`** | Split `agy` `ps`/`pv`/`pu` & `mcp_server_map` ownership, missing permission-guard hook handoff, and missing `HookItem` fields. | `HookItem` extended with `prompt`, `model`, and `plugin_root_dir` (L148–150); `EnvWriteResult` adds `generated_hooks: list[HookItem]` (L192); `translate_mcp_and_permissions` designated sole owner of `<=14c` shortening, `ps`/`pv`/`pu` MCP routing, `mcp_server_map`, and `generated_hooks` with fixed 5-step pipeline documented at L315–318. | **Verified Fixed** |
| **`I4`** | Non-optional `read_session(..., backup_dir)` broke read-only `inspect`/`--dry-run`, `derive_port_ids` input cycle, and `capsule.md` fallback/warning staleness. | `derive_port_ids(roots, dst, worktree_dir, codex_home, agy_cfg_dir)` runs before `resolve_worktree_plan` (L236, L260); `read_session` sets `backup_dir: Path | None = None` (L298, L308); `render_capsule_markdown` takes `all_warnings` (L330–331) and `orchestrator.port` re-renders `capsule.md` on `hybrid -> capsule` fallback prior to `validate_target` (L333). | **Verified Fixed** |
| **`M1`** | Missing `SessionIR.dropped_events` & monorepo-safe `--json` `PortResult` envelope. | `SessionIR.dropped_events: int = 0` added (L122); `PortResult` added (L199–201), returned from `Orchestrator.port` (L343), and attached optionally to `PortSessionError` (L203) for `cli.py --json` (L355). | **Verified Fixed** |
| **`M2`** | Ambiguous explicit vs default interactive TTY flags on `PortOptions`. | `PortOptions.on_source_explicit: bool = False` (L170) and `enable_ported_hooks: bool | None = None` (L178) added. | **Verified Fixed** |

---

## 3. Upstream Spec Coverage Summary (`SPEC-01`, `SPEC-02`, `SPEC-03`)

| Spec Domain | Module & Method Contract in `ARCH-01` | Status |
| :--- | :--- | :--- |
| **Session Discovery & Liveness (`SPEC-01 §1`)** | `adapters/{claude,codex,agy}.discover_sessions`, `.check_liveness`, `utils/paths.{encode_claude_project_slug,find_claude_project_dirs,sqlite_ro_backup}` | **Complete** |
| **2PC Lifecycle, Disposition, & Rollback (`SPEC-01 §2`)** | `TransactionManager.{initialize,transition,execute_rollback}`, `VendorAdapter.{backup_source,validate_target,cleanup_target_session,dispose_source,restore_source}` | **Complete** |
| **Worktree Matrix & Steps `0–7` Dirty Cloner (`SPEC-01 §§3–4`)** | `git_ops.{inspect_git_state,detect_active_sequencer,resolve_worktree_plan,clone_dirty_worktree,clone_plain_dir_cow,compute_porcelain_v2_digest,teardown_worktree_on_rollback}` | **Complete** |
| **Isolation, `resolve_git_roots`, & `info/exclude` (`SPEC-02 §1`)** | `utils/paths.{resolve_git_roots,git_exclude_upsert,git_exclude_remove,derive_port_ids}`, `utils/frontmatter.{upsert_markdown_fence,strip_markdown_fence}` | **Complete** |
| **Rules, 13-Tier Memory, Scope Firewall, & Tasks/Plans (`SPEC-02 §§2–3`)** | `translators/rules_memory.translate_rules_and_memories`, `utils/toml_merge.{merge_codex_4layer_config,remove_ported_toml_keys}` | **Complete** |
| **Skills, Legacy Commands, Subagents, & Plugins (`SPEC-02 §4`)** | `translators/skills_plugins.compile_skills_subagents_plugins`, `AgyAdapter.write_environment` (`plugin.json` + `agy plugin validate`) | **Complete** |
| **15-Event Hooks, `Shim A`, `Reverse Shim B`, & Codex Gate (`SPEC-02 §5`)** | `translators/hooks.translate_hooks`, `utils/toml_merge.upsert_codex_project_trust` | **Complete** |
| **MCP Scope/Secret Guard, 5-Tier Lattice, `.rules`, Model/Effort (`SPEC-02 §§6–7`)** | `translators/mcp_permissions.{translate_mcp_and_permissions,map_model_and_effort}` | **Complete** |
| **Strategy C, Turn Normalizer, 4-Stage Scrub, & `>16 KB` Blobs (`SPEC-03 §§1–3`)** | `utils/redact.{scrub_text,externalize_and_scrub_ir}`, `translators/capsule.{render_archival_transcript,normalize_turns_for_target,slice_tail_window,render_capsule_markdown}`, `VendorAdapter.write_session` | **Complete** |
| **CLI Surface, 5-Step Wizard, Preflight Box, & Supervised Child (`SPEC-03 §4`)** | `Orchestrator.{port,rollback,list_sessions,inspect_target,history,doctor,launch_supervised_child}`, `cli.{build_parser,main}` | **Complete** |

---

## 4. Minor Notes (Non-Blocking Implementation Polish)

1. **`M-R2-1` (`--no-env` Fast-Path Inside `write_environment`, `SPEC-02 §8.1` L987 & `ARCH-01` L174, L315–318):** When `opts.no_env` is `True`, skip steps `1`, `2`, `4`, and `5` of `write_environment` (rules, memories, skills, subagents, plugins, hooks, and MCP servers) while still running the non-escalating permission/sandbox clamp and `map_model_and_effort` inside `translate_mcp_and_permissions` so Tier-4 source sessions remain safely clamped to Tier-3 OS sandboxing (`WARN_DANGEROUS_PERMISSIONS_CLAMPED`).
