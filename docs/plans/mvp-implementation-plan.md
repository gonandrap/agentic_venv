# `port-session` MVP Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build the offline-testable Python 3.12 `port-session` CLI (`claude` <-> `codex` <-> `agy`) implementing Two-Phase Commit session lifecycle disposition, lossless Steps `0–7` dirty-worktree cloning, 6-pair environment/memory translation, Strategy C hybrid context reinstatement, and deterministic `rollback`.

**Architecture:** Strict acyclic 6-layer DAG (`models` -> `utils` -> `{git_ops, transactions, translators}` -> `adapters` -> `orchestrator` -> `cli`). Every vendor session normalizes into a Pydantic v2 `SessionIR` + `EnvironmentBundle`, passes through a 4-stage lossless archive -> `>16 KB` blob externalizer -> IR leaf secret scrubber -> target serializer/validator pipeline, and launches the target CLI via a signal-forwarding `subprocess.run` supervisor.

**Tech Stack:** CPython `3.12.8` (`/usr/local/bin/python3`), `pydantic>=2.0`, `tomlkit>=0.12`, `pyyaml>=6.0`, `stdlib` (`argparse`, `sqlite3`, `tomllib`, `subprocess`, `hashlib`), and `pytest>=8.0` (all cached offline in `~/.cache/uv`).

**Spec:**
- `/Users/gonzalo.raposo/contribution/port_session/docs/specs/architecture.md` (`ARCH-01`)
- `/Users/gonzalo.raposo/contribution/port_session/docs/specs/01-lifecycle-git-worktrees.md` (`SPEC-01`)
- `/Users/gonzalo.raposo/contribution/port_session/docs/specs/02-environment-memory-matrix.md` (`SPEC-02`)
- `/Users/gonzalo.raposo/contribution/port_session/docs/specs/03-context-capsule-ux.md` (`SPEC-03`)

## Global Constraints

- **Offline Sandbox `uv` Bootstrap:** Always pass `--offline --python /usr/local/bin/python3` (`uv venv .venv --offline --python /usr/local/bin/python3 && uv pip install --offline --python .venv/bin/python -e ".[dev]"`) so `uv` never probes `/opt/miniconda3/bin/python3` (`EPERM`) or hits the network.
- **Sandbox-Safe Git & Hermetic `$HOME` Fixtures:** Every `git` subprocess MUST set `GIT_CONFIG_GLOBAL=/dev/null` and `GIT_CONFIG_NOSYSTEM=1` (plus `-c user.name=ps -c user.email=ps@local -c commit.gpgsign=false` in tests). `tests/conftest.py` MUST provide an `autouse` hermetic fixture redirecting `HOME`, `CLAUDE_CONFIG_DIR`, `CODEX_HOME`, `CLAUDE_CODE_TMPDIR`, and `ANTIGRAVITY_LS_ADDRESS=""` into `tmp_path` with mock `claude`/`codex`/`agy` `PATH` shims so host `~/.claude*`, `~/.codex`, `~/.gemini`, and `~/.port_session` are never touched.
- **Canonical Paths & File Modes:** Canonicalize all workspace/session paths via `os.path.realpath()` (`canonical_path`) at entry; create `~/.port_session/` and `.port_session/` directories at `0700` and write files via `0600` temp file + `os.fsync(fd)` + `os.replace` + directory `fsync`.
- **Standardized Exit Codes & Machine Errors:** `0` = success; `1` = unexpected internal error; `2` = preflight/active/sequencer/dirty-rollback safety block (zero destructive changes, `ERR_*` emitted); `3` = mid-flight validation/clone/`<5.0s`-crash failure after target mutation where automatic rollback ran (`ERR_*` emitted).
- **Supervised Child Process & Offline Tests:** Never call `os.execvp`; always use `subprocess.run(..., check=False)` with `finally:` cleanup of ephemeral `pu-<hex>/` and `0600` configs. Zero tests may make network or paid LLM API calls.

## Review Focus

1. **Truncated EOF JSONL line + unpaired in-flight tool call during `--allow-active` snapshot (`SPEC-01 §1.3`, `SPEC-03 §2.2`):** Strip trailing partial non-JSON bytes without failing parse and inject synthetic `is_error: true` tool results (`WARN_DANGLING_TOOL_REPAIRED` + `WARN_SOURCE_SESSION_ACTIVE_SNAPSHOT`) — pinned in `Task 4: test_claude_live_snapshot_truncates_partial_eof_and_repairs_dangling_tool` and `Task 5: test_codex_live_snapshot_repairs_unpaired_function_call`.
2. **Staged renames (`R100`), `git add -N` (`1 .A`), and unborn `0`-commit branches in `--worktree new` (`SPEC-01 §3.2`, `§4.1`):** Pass `--no-renames`, run `checkout-index -a -f`, unlink deleted/renamed-from paths in Python, and replay `1 .A` entries for a `0`-byte `porcelain=v2` diff — pinned in `Task 2: test_clone_dirty_worktree_renames_intent_to_add_and_orphan_branch`.
3. **`agy` `"variables"` plugin kill-switch & underscore MCP server names in `Shim A` (`SPEC-02 §4.4`, `§5.3` M-R2-1):** Isolate `${ENV_VAR}` HTTP MCPs into `pv-<hex>` so `ps-<hex>` hooks/stdio MCPs stay active, and match all ported `<short_srv>_` prefixes longest-first in `Shim A` — pinned in `Task 3: test_agy_plugin_partition_and_shim_a_longest_prefix_mcp` and `Task 6: test_agy_read_environment_and_validate_target_64char_mcp_zero_ps_variables`.
4. **Codex Layer-2 `.codex/config.toml` shadowing `-p ps-<hex>` & `0`-byte `AGENTS.override.md` rollback trap (`SPEC-02 §1.2`, `§2.2.D` M-R2-2):** Emit dotted `-c sandbox_workspace_write.writable_roots=...` overrides when shadowed and unlink `existed_before == False` files left empty on rollback — pinned in `Task 1: test_merge_codex_4layer_dotted_cli_overrides_and_dotted_project_keys` and `Task 2: test_rollback_unlinks_zero_byte_newly_created_fenced_file`.
5. **Live SQLite WAL writer lock during `codex` rollback (`SPEC-01 §2.2.4` C3 & M-R2-2):** Restore `rollout-*.jsonl` under a post-watermark UTC path first, skip raw SQLite writes when busy (`WARN_CODEX_DB_BUSY_DEFERRED_BACKFILL`), and bind the updated `threads.rollout_path` when idle — pinned in `Task 5: test_codex_rollback_busy_db_defers_sql_and_idle_updates_rollout_path`.

---

### Task 1: Scaffolding, Canonical IR (`models.py`), Adapter Protocol, & Core Utils (`utils/`)

**Files:**
- Create: `pyproject.toml`, `src/port_session/__init__.py`, `src/port_session/models.py`, `src/port_session/adapters/__init__.py`, `src/port_session/adapters/base.py`, `src/port_session/utils/__init__.py`, `src/port_session/utils/paths.py`, `src/port_session/utils/redact.py`, `src/port_session/utils/toml_merge.py`, `src/port_session/utils/frontmatter.py`
- Test: `tests/conftest.py`, `tests/test_models_and_utils.py`

**Interfaces:**
- Consumes: Python 3.12 `stdlib` + offline `pydantic>=2.0`, `tomlkit>=0.12`, `pyyaml>=6.0` (`adapters/base.py` imports `TransactionManager` strictly under `from __future__ import annotations` + `if TYPE_CHECKING:` so Task 1 imports cleanly before Task 2 exists).
- Produces: All `StrictModel` IR/schema/result/journal classes (`SessionIR`, `EnvironmentBundle`, `PortIds` w/ `target_session_id`, `SessionWriteResult`, `EnvWriteResult`, `PortResult`, `WorktreeJournal`, `SourceDispositionJournal`, `MutationRecord` w/ `tracked_key_paths: list[list[str]]` & `array_match_substr`, `ManifestV2`, `RollbackJournalV2`, `PortOptions`) + `PortSessionError`/`ExitCode` in `models.py` (`ARCH-01 §3`); `VendorAdapter` protocol in `adapters/base.py` (`ARCH-01 §5`); `canonical_path`, `resolve_git_roots`, `git_exclude_upsert` (accepts `worktree_root`-relative paths normalized with leading `/`), `git_exclude_remove`, `encode_claude_project_slug`, `find_claude_project_dirs`, `generate_uuid7`, `generate_uuid4`, `derive_port_ids`, `ensure_dir_0700`, `atomic_write_0600`, `sqlite_ro_backup` in `utils/paths.py`; `SEC_ENV_ASSIGN_RE`, `shannon_entropy`, `is_high_entropy_secret_candidate`, `scrub_text`, `externalize_and_scrub_ir` in `utils/redact.py`; `merge_codex_4layer_config` (`cli_c` returns `["-c", "key=toml_val", ...]` argv pairs), `upsert_codex_project_trust`, `remove_ported_toml_keys` in `utils/toml_merge.py`; `parse_frontmatter`, `emit_frontmatter`, `upsert_markdown_fence`, `strip_markdown_fence` in `utils/frontmatter.py`.

- [ ] **Step 1: Create `pyproject.toml`, offline `.venv`, `tests/conftest.py`, and failing tests in `tests/test_models_and_utils.py`**
  ```python
  def test_scrub_and_blob_externalizer_preserves_ids_and_skips_double_redaction(tmp_path):
      # SEC_ENV_ASSIGN / SEC_AUTH_HDR / SEC_ENTROPY MUST skip values already containing "[REDACTED:" so n == 1 holds
      clean, n = scrub_text("MAX_TOKENS=4096\nAPI_KEY=sk-ant-api03-1234567890abcdefghijkl\nID=toolu_01AbCdEfGhIjKlMnOpQrStUv")
      assert n == 1 and "MAX_TOKENS=4096" in clean and "[REDACTED:ANTHROPIC_KEY]" in clean and "toolu_01AbCdEf" in clean

  def test_resolve_git_roots_and_subdir_exclude_byte_clean_remove(tmp_path):
      # rel_paths are worktree_root-relative; monorepo subdir emits /packages/api/.port_session/ inside # BEGIN/END PORT-SESSION-EXCLUDE:ps-4f2a
      excl = git_exclude_upsert(str(repo / "packages/api"), "ps-4f2a", ["packages/api/.port_session/"])
      assert "/packages/api/.port_session/" in Path(excl).read_text()
      git_exclude_remove(excl, "ps-4f2a")
      assert Path(excl).read_text() == orig_exclude_bytes

  def test_merge_codex_4layer_dotted_cli_overrides_and_dotted_project_keys(tmp_path):
      # Seed Layer 2 (.codex/config.toml) shadow first; segment key paths preserve '/Users/gonzalo.raposo/...' without splitting on '.'
      (tmp_path / "p.toml").write_text("[sandbox_workspace_write]\nnetwork_access = true\nwritable_roots = []\n")
      l2, l3, cli_c = merge_codex_4layer_config(tmp_path / "u.toml", tmp_path / "p.toml", {}, {"network_access": False, "writable_roots": ["/a"]}, "ps-4f2a", trusted=True)
      txt, segs = upsert_codex_project_trust(tmp_path / "u.toml", ["/Users/gonzalo.raposo/repo/.worktrees/port-ps-4f2a"])
      assert segs == [["projects", "/Users/gonzalo.raposo/repo/.worktrees/port-ps-4f2a"]]
      assert "-c" in cli_c and "sandbox_workspace_write.network_access=false" in cli_c
  ```
  Also add tests for: hermetic `conftest.py` `$HOME` isolation, `StrictModel` `extra="forbid"`, `derive_port_ids(roots, dst, worktree_dir, ...)` (`UUIDv4` `target_session_id` on `claude`, `UUIDv7` on `codex`/`agy`, `[20:24] -> [20:25]` collision widening), `resolve_git_roots` Cases 1–3 + non-git, `>16,384 B` blob externalization (`0600`), double-quoted `paths:` in `emit_frontmatter`, and `sqlite_ro_backup`.
- [ ] **Step 2: Verify RED:** `.venv/bin/pytest tests/test_models_and_utils.py -v` -> Expected: FAIL (`ModuleNotFoundError`).
- [ ] **Step 3: Implement `models.py`, `adapters/base.py`, and `utils/{paths,redact,toml_merge,frontmatter}.py`** per `ARCH-01 §§3–5`, `SPEC-02 §§1.1–1.3, 2.2.D`, and `SPEC-03 §§3.1–3.2` (guarding `[REDACTED:` against secondary regex re-matching in `redact.py` and using `if TYPE_CHECKING:` for `TransactionManager` in `adapters/base.py`).
- [ ] **Step 4: Verify GREEN & Commit:** `.venv/bin/pytest tests/test_models_and_utils.py -v` -> PASS; `git add pyproject.toml src/ tests/conftest.py tests/test_models_and_utils.py && git commit -m "feat(core): add canonical IR models, adapter protocol, hermetic fixtures, and core utils"`

---

### Task 2: Transactional 2PC Engine (`transactions.py`) & Lossless Dirty-Worktree Engine (`git_ops.py`)

**Files:**
- Create: `src/port_session/transactions.py`, `src/port_session/git_ops.py`
- Test: `tests/test_transactions_and_git.py`

**Interfaces:**
- Consumes: `models.py`, `utils/{paths,frontmatter,toml_merge}.py`, and `VendorAdapter` under `if TYPE_CHECKING:` (zero runtime `adapters/*` import).
- Produces: `TransactionManager` (`initialize`, `transition`, `record_created_dir`, `write_created_file`, `apply_fenced_edit`, `apply_json_merge`, `apply_toml_merge`, `execute_rollback -> tuple[RollbackJournalV2, list[DiagnosticWarning]]`) in `transactions.py`; `inspect_git_state`, `detect_active_sequencer`, `resolve_worktree_plan`, `clone_dirty_worktree`, `clone_plain_dir_cow`, `compute_porcelain_v2_digest`, `teardown_worktree_on_rollback` in `git_ops.py` (`ARCH-01 §4.2`).

- [ ] **Step 1: Write failing tests in `tests/test_transactions_and_git.py`**
  ```python
  def test_rollback_unlinks_zero_byte_newly_created_fenced_file(tmp_path):
      # Applying a fenced edit to a non-existent AGENTS.override.md then rolling back MUST unlink the file (never 0 bytes)
      tx.apply_fenced_edit(tmp_path / "AGENTS.override.md", "ps-4f2a", "<!-- BEGIN PORT-SESSION:ps-4f2a -->\nhi\n<!-- END PORT-SESSION:ps-4f2a -->\n")
      journal, warns = TransactionManager.execute_rollback("ps-4f2a", adapters={}, archive_base=archive_base, restore_source=False)
      assert journal.lifecycle_state == "ROLLED_BACK" and not (tmp_path / "AGENTS.override.md").exists()
  ```
  Also add tests inside `tests/test_transactions_and_git.py` for:
  ```python
  def test_worktree_plan_blocks_active_inplace_and_ephemeral_agy_delete(tmp_path):
      with pytest.raises(PortSessionError) as exc1:
          resolve_worktree_plan(opts_active_inplace, git_state, LivenessReport(status="LIVE_FOREGROUND"), ids)
      assert exc1.value.code == "ERR_ACTIVE_INPLACE_FORBIDDEN" and exc1.value.exit_code == ExitCode.PREFLIGHT_BLOCKED
      with pytest.raises(PortSessionError) as exc2:
          resolve_worktree_plan(opts_agy_del_inplace, git_state_agy_ephemeral, LivenessReport(status="IDLE"), ids)
      assert exc2.value.code == "ERR_EPHEMERAL_SOURCE_WORKTREE_DELETED"

  def test_clone_dirty_worktree_renames_intent_to_add_and_orphan_branch(tmp_path):
      # Real git repo w/ R100 staged rename, binary staged+unstaged diff, `git add -N`, symlink, .env, and >50MB skipped ignored file
      branch, digest, copied_ign, warns = clone_dirty_worktree(str(src_wt), str(dst_wt), ids, stage_dir, opts)
      assert digest == compute_porcelain_v2_digest(str(src_wt))
      assert not (dst_wt / "old_renamed.py").exists() and (dst_wt / ".env").is_file()
  ```
  Plus tests for: `tracked_key_paths: list[list[str]]` restoring overwritten pre-existing keys from `backup_rel_path` on `/Users/gonzalo.raposo/...` keys, `array_match_substr` pruning in `hooks.json`, `cleanup_target_session` + `restore_source` warning aggregation, `ERR_ROLLBACK_MODIFIED_BY_USER`, `detect_active_sequencer` (`ERR_GIT_SEQUENCER_IN_PROGRESS`), unborn `0`-commit / detached `HEAD` / submodule `--reference` replay, `ERR_ROLLBACK_WORKTREE_DIRTY`, and `clone_plain_dir_cow`.
- [ ] **Step 2: Verify RED:** `.venv/bin/pytest tests/test_transactions_and_git.py -v` -> Expected: FAIL.
- [ ] **Step 3: Implement `transactions.py` and `git_ops.py`** per `SPEC-01 §§2.2, 3.1–3.3, 4.1` and `SPEC-02 §§1.2–1.4` (`execute_rollback` resolves `archive_base / "by-id" / port_ref`, `archive_base / "archives" / port_ref`, and fallback `archives/*/rollback.json` scan for Phase 1C pre-`by-id/` auto-rollback; `clone_dirty_worktree` uses Step 0 fenced `info/exclude`, `--no-renames`, `checkout-index -a -f`, Python NUL-safe unlink of `D` entries, and `1 .A ` replay).
- [ ] **Step 4: Verify GREEN & Commit:** `.venv/bin/pytest tests/test_transactions_and_git.py -v` -> PASS; `git add src/port_session/transactions.py src/port_session/git_ops.py tests/test_transactions_and_git.py && git commit -m "feat(tx,git): add 2PC rollback engine and lossless Steps 0-7 dirty worktree cloner"`

---

### Task 3: Cross-Vendor Translators & Strategy C Capsule Engine (`translators/`)

**Files:**
- Create: `src/port_session/translators/__init__.py`, `src/port_session/translators/rules_memory.py`, `src/port_session/translators/skills_plugins.py`, `src/port_session/translators/hooks.py`, `src/port_session/translators/mcp_permissions.py`, `src/port_session/translators/capsule.py`
- Test: `tests/test_translators_and_capsule.py`

**Interfaces:**
- Consumes: `models.py` (`EnvWriteResult`, `EnvironmentBundle`, `HookItem`, `PortIds`), `utils/{paths,redact,toml_merge,frontmatter}.py`, `transactions.py` (`TransactionManager`). Zero `adapters/*` imports!
- Produces: `translate_rules_and_memories`, `compile_skills_subagents_plugins`, `translate_mcp_and_permissions` + `map_model_and_effort` (sole owner of `<=14`-char MCP shortening, `ps`/`pv`/`pu` MCP routing, `mcp_server_map`, and `generated_hooks`), `translate_hooks`, `render_archival_transcript`, `normalize_turns_for_target`, `slice_tail_window`, `render_capsule_markdown` (`ARCH-01 §6`).

- [ ] **Step 1: Write failing tests in `tests/test_translators_and_capsule.py`**
  ```python
  def test_agy_plugin_partition_and_shim_a_longest_prefix_mcp(tmp_path):
      # Workspace HTTP MCP w/ ${TOKEN} -> pv-<hex> (variables); stdio + PreToolUse hook -> ps-<hex> (zero variables!)
      # Execute generated Shim A on {"toolCall":{"name":"mcp_ps-4f2a_my_stdio_query","args":{}}} -> maps to mcp__my_stdio__query
      mcp_res = translate_mcp_and_permissions(bundle, "agy", dst_roots, str(tmp_path), ids, tx, opts)
      translate_hooks([*bundle.hooks, *mcp_res.generated_hooks], "claude", "agy", dst_roots, mcp_res.mcp_server_map, ids, tx, opts)
      assert "variables" not in json.loads((tmp_path / ".agents/plugins/ps-4f2a/mcp_config.json").read_text()).get("mcpServers", {}).get("my_stdio", {})
      assert (tmp_path / ".agents/plugins/pv-4f2a/mcp_config.json").is_file()

  def test_mcp_shell_env_wrapper_secret_demotion_and_double_slash_claude_paths(tmp_path):
      # dst="codex" wraps ${WORKSPACE_DIR:-.} in `/bin/sh -c`; dst="claude" demotes literal sk-... & anchors //etc/passwd
      res_codex = translate_mcp_and_permissions(bundle_with_defaults_and_secret, "codex", dst_roots, str(tmp_path), ids, tx, opts)
      assert "WARN_MCP_SHELL_ENV_EXPANSION_WRAPPED" in {w.code for w in res_codex.warnings}
      res_claude = translate_mcp_and_permissions(bundle_with_defaults_and_secret, "claude", dst_roots, str(tmp_path), ids, tx, opts)
      assert {"WARN_MCP_SECRET_DEMOTED_TO_LOCAL_SCOPE", "WARN_DANGEROUS_PERMISSIONS_CLAMPED"} <= {w.code for w in res_claude.warnings}

  def test_normalize_turns_and_capsule_8000_token_budget(tmp_path):
      # Coalesces steps==[] notifications, appends ->claude bridge step after trailing tool_pairs, caps capsule.md <= 8000 tokens
      norm = normalize_turns_for_target(raw_turns, dst="claude", handoff_note="Confirm readiness.")
      assert all(len(t.steps) >= 1 for t in norm) and norm[-1].steps[-1].tool_pairs == []
      cap = render_capsule_markdown(ir, git_state, env_res, all_warnings, ids, "claude", "2.1.0", "hybrid", str(tmp_path), "new", tmp_path / "arch", False)
      assert len(cap.encode("utf-8")) <= 32_768
  ```
  Also add tests for: `@import` hop `<=4` cycle guard & external materialization, Tier-3 `source=<src> session=<id>` fence idempotency, `~/.claude/tasks/<ids.target_session_id>/*.json` + `plans/` + `.port_session/<port-id>/artifacts/` materialization, `map_model_and_effort` (`INFO_MODEL_TIER_MAPPED`, `WARN_EFFORT_ROUNDED_UP`), external skill symlink block (`ERR_SKILL_EXTERNAL_SYMLINK_BLOCKED`), subagent `model: inherit` + explicit `tools:`, `Reverse Shim B` missing `.agents` fallback, Codex `codex-wt-gate-0.py` + `generated_hooks` handoff, and untrusted Codex `allow` block.
- [ ] **Step 2: Verify RED:** `.venv/bin/pytest tests/test_translators_and_capsule.py -v` -> Expected: FAIL.
- [ ] **Step 3: Implement `translators/{rules_memory,skills_plugins,hooks,mcp_permissions,capsule}.py`** per `SPEC-02 §§2–7` and `SPEC-03 §§1.2, 2.3`.
- [ ] **Step 4: Verify GREEN & Commit:** `.venv/bin/pytest tests/test_translators_and_capsule.py -v` -> PASS; `git add src/port_session/translators/ tests/test_translators_and_capsule.py && git commit -m "feat(translators): add 6-pair rules/memory/skills/hooks/mcp compilers and Strategy C capsule engine"`

---

### Task 4: Anthropic Claude Code Adapter (`adapters/claude.py`)

**Files:**
- Create: `src/port_session/adapters/claude.py`
- Test: `tests/test_adapter_claude.py`

**Interfaces:**
- Consumes: `models.py` (`SessionWriteResult`, `EnvWriteResult`, `SourceDispositionJournal`, `RollbackJournalV2`), `adapters/base.py` (`VendorAdapter`), `utils/{paths,redact,frontmatter}.py`, `transactions.py` (`TransactionManager`), `translators/*`.
- Produces: `ClaudeAdapter` implementing full `VendorAdapter` protocol (`ARCH-01 §5`, `SPEC-01 §§1–3`, `SPEC-02 §§2–7`, `SPEC-03 §§1.3.A, 2.1–2.2`).

- [ ] **Step 1: Write failing tests in `tests/test_adapter_claude.py`**
  ```python
  def test_claude_discovery_excludes_sidechains_and_handles_long_slugs(tmp_path):
      # Excludes agent-*.jsonl, <id>/subagents/*.jsonl, and leaf isSidechain=True; resolves >200-char hashed dir via cwd/projectPath
      sessions = adapter.discover_sessions(cwd_realpath=long_cwd)
      assert [s.session_id for s in sessions] == [expected_main_uuid]

  def test_claude_live_snapshot_truncates_partial_eof_and_repairs_dangling_tool(tmp_path):
      # Indexes progress lines in full UUID map before filtering; coalesces split streaming msg_* lines; supports backup_dir=None RO inspect
      ir, warns = adapter.read_session(session_id, backup_dir=backup_dir, allow_active=True)
      assert ir.turns[-1].steps[-1].tool_pairs[-1].status == "interrupted_repaired"
      assert {"WARN_DANGLING_TOOL_REPAIRED", "WARN_SOURCE_SESSION_ACTIVE_SNAPSHOT"} <= {w.code for w in warns}

  def test_claude_write_session_validates_dag_bijection_and_long_path_bootstrap(tmp_path):
      # Uses ids.target_session_id (UUIDv4), single parentUuid=None chain, zero unsigned thinking, 1:1 toolu_ bijection, >200-char bootstrap
      res = adapter.write_session(ir, ir.turns, capsule_md, capsule_path, target_wt, long_cwd, ids, tx, opts)
      adapter.validate_target(res, env_res, capsule_path, target_wt, long_cwd)
      assert res.strategy_executed == "hybrid" and "--append-system-prompt-file" in adapter.build_launch_command(ir, res, env_res, capsule_path, long_cwd, ids, opts)

  def test_claude_read_and_write_environment_roundtrip(tmp_path):
      # Parses CLAUDE.md, .claude/rules/*.md, MEMORY.md + topic files, .claude/agent-memory*/, tasks/<id>/*.json, plans/, skills, hooks, .mcp.json & ~/.claude.json MCPs, and 5-tier permissions; executes 5-step write_environment pipeline
      bundle, r_warns = adapter.read_environment(ir, src_roots, opts)
      env_res = adapter.write_environment(bundle, dst_roots, str(tmp_path), ids, tx, opts)
      assert len(bundle.rules) > 0 and len(bundle.memories) > 0 and len(env_res.manifest_items) > 0
  ```
  Also add tests for: `check_liveness` (`sessions/<pid>.json` + `os.kill` + `ps -p <pid> -o comm=,args=` PID-reuse guard), `compact_boundary` / `logicalParentUuid` archival walk, `builtin_self_contained` synthetic `1:1` pair, Strategy C auto-downgrade `hybrid -> capsule` (`--session-id <ids.target_session_id>`), `cleanup_target_session` globbing `projects/<sanitized[:200]>-*/<target_session_id>.jsonl`, and `archive`/`delete`/`restore_source`.
- [ ] **Step 2: Verify RED:** `.venv/bin/pytest tests/test_adapter_claude.py -v` -> Expected: FAIL (`ModuleNotFoundError`).
- [ ] **Step 3: Implement `ClaudeAdapter` in `src/port_session/adapters/claude.py`**
  - Honor `${CLAUDE_CONFIG_DIR:-~/.claude}` and `~/.claude.json`; never string-invert `<encoded-project-path>`; enforce unbroken `parentUuid` chain, strict `user`/`assistant` alternation, and `0600` atomic writes.
- [ ] **Step 4: Verify GREEN:** `.venv/bin/pytest tests/test_adapter_claude.py -v` -> Expected: PASS.
- [ ] **Step 5: Commit:** `git add src/port_session/adapters/claude.py tests/test_adapter_claude.py && git commit -m "feat(claude): implement Claude Code v2.1.x session, env, validator, and lifecycle adapter"`

---

### Task 5: OpenAI Codex CLI Adapter (`adapters/codex.py`)

**Files:**
- Create: `src/port_session/adapters/codex.py`
- Test: `tests/test_adapter_codex.py`

**Interfaces:**
- Consumes: `models.py` (`SessionWriteResult`, `EnvWriteResult`, `SourceDispositionJournal`, `RollbackJournalV2`), `adapters/base.py` (`VendorAdapter`), `utils/{paths,redact,toml_merge,frontmatter}.py`, `transactions.py` (`TransactionManager`), `translators/*`.
- Produces: `CodexAdapter` implementing full `VendorAdapter` protocol (`ARCH-01 §5`, `SPEC-01 §§1–3`, `SPEC-02 §§2.2.D, 5.4, 6–7`, `SPEC-03 §§1.3.B, 2.1–2.2`).

- [ ] **Step 1: Write failing tests in `tests/test_adapter_codex.py`**
  ```python
  def test_codex_ro_backup_discovery_and_post_watermark_rollout_scan(tmp_path):
      # Reads state_5.sqlite via sqlite_ro_backup (COALESCE(updated_at_ms, updated_at*1000)), excludes subagents, scans > last_watermark
      sessions = adapter.discover_sessions(cwd_realpath=repo_cwd, include_exec=False)
      assert [s.session_id for s in sessions] == [unindexed_post_wm_uuid, indexed_cli_uuid]

  def test_codex_live_snapshot_repairs_unpaired_function_call(tmp_path):
      # Strips <INSTRUCTIONS>/<environment_context>, tracks dropped_events, handles encrypted compaction + custom_tool_call, repairs dangling call_id
      ir, warns = adapter.read_session(thread_uuid, backup_dir=backup_dir, allow_active=True)
      assert ir.turns[-1].steps[-1].tool_pairs[-1].status == "interrupted_repaired"

  def test_codex_write_session_watermark_clock_skew_and_zero_reasoning_items(tmp_path):
      # rollout_ts = max(now_utc, watermark_ts + 1s); thinking ONLY in event_msg.agent_reasoning; Turn-0 preview starts with real title
      res = adapter.write_session(ir, ir.turns, capsule_md, capsule_path, target_wt, target_cwd, ids, tx, opts)
      adapter.validate_target(res, env_res, capsule_path, target_wt, target_cwd)
      lines = [json.loads(x) for x in Path(res.ledger_abs_path).read_text().splitlines()]
      assert not any(x.get("type") == "response_item" and x.get("payload", {}).get("type") == "reasoning" for x in lines)

  def test_codex_rollback_busy_db_defers_sql_and_idle_updates_rollout_path(tmp_path, monkeypatch):
      # When watermark advanced: busy writer emits WARN_CODEX_DB_BUSY_DEFERRED_BACKFILL; idle writer binds fresh threads.rollout_path
      warns_busy = adapter.restore_source(disp_journal, strict_db_restore=False)
      assert any(w.code == "WARN_CODEX_DB_BUSY_DEFERRED_BACKFILL" for w in warns_busy)

  def test_codex_read_and_write_environment_sqlite_memories_and_4layer_toml(tmp_path):
      # Parses AGENTS*.md, .codex/config.toml, memories_1.sqlite stage1_outputs, goals_1.sqlite, skills, hooks, MCPs, & sandbox policy; runs 5-step write_environment
      bundle, r_warns = adapter.read_environment(ir, src_roots, opts)
      env_res = adapter.write_environment(bundle, dst_roots, str(tmp_path), ids, tx, opts)
      assert any(m.kind == "codex_stage1" for m in bundle.memories) and len(env_res.manifest_items) > 0
  ```
  Also add tests for: `strict_db_restore=True` raising `ERR_CODEX_DB_BUSY`, `cleanup_target_session` gating `codex delete --force <target_session_id>` on unchanged `target_injected_turns` unless `force=True`, `queue_1.sqlite` / `thread_spawn_edges` liveness checks, and Strategy C `hybrid -> capsule` fallback.
- [ ] **Step 2: Verify RED:** `.venv/bin/pytest tests/test_adapter_codex.py -v` -> Expected: FAIL (`ModuleNotFoundError`).
- [ ] **Step 3: Implement `CodexAdapter` in `src/port_session/adapters/codex.py`**
  - Honor `${CODEX_HOME:-~/.codex}`; use `sqlite_ro_backup` exclusively for `state_5.sqlite`, `memories_1.sqlite`, `goals_1.sqlite`, and `queue_1.sqlite` reads; never perform pre-launch SQLite writes.
- [ ] **Step 4: Verify GREEN:** `.venv/bin/pytest tests/test_adapter_codex.py -v` -> Expected: PASS.
- [ ] **Step 5: Commit:** `git add src/port_session/adapters/codex.py tests/test_adapter_codex.py && git commit -m "feat(codex): implement Codex v0.174.0 RO-SQLite discovery, watermark rollout writer, and WAL-safe restore"`

---

### Task 6: Google Antigravity (`agy`) Adapter (`adapters/agy.py`)

**Files:**
- Create: `src/port_session/adapters/agy.py`
- Test: `tests/test_adapter_agy.py`

**Interfaces:**
- Consumes: `models.py` (`SessionWriteResult`, `EnvWriteResult`, `SourceDispositionJournal`, `RollbackJournalV2`), `adapters/base.py` (`VendorAdapter`), `utils/{paths,redact,frontmatter}.py`, `transactions.py` (`TransactionManager`), `translators/*`.
- Produces: `AgyAdapter` implementing full `VendorAdapter` protocol (`ARCH-01 §5`, `SPEC-01 §§1–3`, `SPEC-02 §§1.1.3, 2–7`, `SPEC-03 §§1.3.C, 2.1–2.2`).

- [ ] **Step 1: Write failing tests in `tests/test_adapter_agy.py`**
  ```python
  def test_agy_discovery_uri_filter_prefix_disambiguation_and_eperm_guard(tmp_path):
      # Filters parent_conversation_id='' AND killed=0 AND '/antigravity-cli'; raises ERR_AMBIGUOUS_SESSION_PREFIX and ERR_SANDBOX_HOST_REQUIRED
      sessions = adapter.discover_sessions(cwd_realpath=ws_cwd)
      assert len(sessions) == 1 and sessions[0].session_id == cli_conv_id

  def test_agy_transcript_reader_dereferences_step_overflow_and_preserves_system_messages(tmp_path):
      # Dereferences file://.../steps/<idx>/output.txt, unwraps <USER_REQUEST>, keeps <SYSTEM_MESSAGE>, guards truncated JSON args
      ir, warns = adapter.read_session(cli_conv_id, backup_dir=backup_dir, allow_active=False)
      assert any(t.user_kind == "system_notification" for t in ir.turns)

  def test_agy_read_environment_and_validate_target_64char_mcp_zero_ps_variables(tmp_path):
      # Parses GEMINI.md, AGENTS.md, .agents/{rules,skills,agents,plugins,hooks.json}, brain/{task,implementation_plan,walkthrough,scratch}; materializes ps/pv/pu + 0600 agy-settings.json ("agentMode":"" on Tier 1) and validates <=8c plugin & <=64c MCP IDs offline in pure Python
      src_bundle, _ = adapter.read_environment(ir, src_roots, opts)
      env_res = adapter.write_environment(src_bundle, dst_roots, str(tmp_path), ids, tx, opts)
      ses_res = adapter.write_session(ir, ir.turns, capsule_md, capsule_path, str(tmp_path), str(tmp_path), ids, tx, opts)
      adapter.validate_target(ses_res, env_res, capsule_path, str(tmp_path), str(tmp_path))
      assert len(src_bundle.memories) > 0 and ses_res.strategy_executed == "capsule"
  ```
  Also add tests for: LS `GetConversation` / `UpdateConversation(archived: true|false)` mock HTTP endpoint vs offline host CLI (`WARN_AGY_OFFLINE_ARCHIVE_KEPT` when unconfirmed headless vs `--confirm-offline-agy-archive` snapshot + `agy conversations clean --yes <id>`), WAL checkpointed `.db` backup, and `ERR_AGY_DB_BUSY` guard on `restore_source`.
- [ ] **Step 2: Verify RED:** `.venv/bin/pytest tests/test_adapter_agy.py -v` -> Expected: FAIL (`ModuleNotFoundError`).
- [ ] **Step 3: Implement `AgyAdapter` in `src/port_session/adapters/agy.py`**
  - Never synthesize `conversations/<id>.db`; enforce JSON validity, `<= 8`-char plugin IDs (`ps-<hex>`, `pv-<hex>`, `pu-<hex>`), zero `variables` in `ps-<hex>`, `<= 64`-char `mcp_<plugin>_<srv>_<tool>`, and `"agentMode": ""` (Tier 1) natively in Python inside `validate_target` (calling `agy plugin validate <dir> --strict --json` only as an additive check when a real host `agy` binary is configured).
- [ ] **Step 4: Verify GREEN:** `.venv/bin/pytest tests/test_adapter_agy.py -v` -> Expected: PASS.
- [ ] **Step 5: Commit:** `git add src/port_session/adapters/agy.py tests/test_adapter_agy.py && git commit -m "feat(agy): implement Antigravity v1.5.29 DB/brain reader, 3-plugin bundle writer, and offline archive safety"`

---

### Task 7: Orchestrator, CLI, Supervised Child Launcher, & Full 6-Pair E2E Matrix

**Files:**
- Create: `src/port_session/orchestrator.py`, `src/port_session/cli.py`, `src/port_session/__main__.py`
- Test: `tests/test_e2e_matrix.py`

**Interfaces:**
- Consumes: `models.py` (`PortResult`, `PortOptions`, `ManifestV2`, `RollbackJournalV2`), `utils/*`, `git_ops.py`, `transactions.py`, `translators/*`, `adapters/{base,claude,codex,agy}.py`.
- Produces: `Orchestrator` (`port -> PortResult`, `rollback`, `list_sessions`, `inspect_target`, `history`, `doctor`, `launch_supervised_child`) in `orchestrator.py`; `build_parser`, `main` in `cli.py`; module entrypoint in `__main__.py` (`ARCH-01 §7`, `SPEC-03 §4`).

- [ ] **Step 1: Write failing E2E tests in `tests/test_e2e_matrix.py`**
  ```python
  @pytest.mark.parametrize("src,dst", [("claude","codex"),("codex","claude"),("claude","agy"),("agy","claude"),("codex","agy"),("agy","codex")])
  def test_e2e_all_six_directional_pairs_port_and_rollback_byte_clean(tmp_path, src, dst):
      # Seeds source rules/memories/MCPs + dirty git repo, runs Phase 1A->1B->1C->2, verifies flat ManifestV2+PortResult JSON & porcelain=v2, then verifies byte-identical post-rollback snapshot
      pre_snap = snapshot_tree_sha256(repo, fake_home)
      rc_port = main(["port", "--from", src, "--to", dst, "--cwd", str(repo), "--on-source", "archive", "--confirm-offline-agy-archive", "--trust-target", "--yes", "--json"])
      out = json.loads(capsys.readouterr().out)
      assert rc_port == 0 and out["schema_version"] == 2 and len(out["environment_items"]) > 0 and out["capsule_path"].endswith("capsule.md") and "sk-ant-" not in json.dumps(out)
      assert main(["rollback", out["port_id"], "--json"]) == 0 and snapshot_tree_sha256(repo, fake_home) == pre_snap

  def test_supervised_launcher_cleans_pu_plugin_and_auto_rollbacks_fast_crash(tmp_path):
      # Mock target CLI exits 1 after 0.1s with --on-source archive --auto-rollback-on-crash -> unlinks pu-<hex>/, restores source, returns exit 3
      rc = main(["port", "--from", "claude", "--to", "agy", "--cwd", str(repo), "--on-source", "archive", "--auto-rollback-on-crash", "--launch", "--yes", "--json"])
      assert rc == 3 and not (agy_cfg / "plugins" / pu_id).exists() and orig_claude_jsonl.is_file()

  def test_cli_subcommands_active_clamps_and_json_contract(tmp_path):
      # Verifies bare-arg default `port` pre-dispatch, RO `inspect`/`--dry-run` (zero archive dirs), `list`, `history`, `doctor`, and exit 2 clamps
      assert main(["--allow-active", "--on-source", "delete", "--to", "codex", "--yes", "--json"]) == 2
  ```
- [ ] **Step 2: Verify RED:** `.venv/bin/pytest tests/test_e2e_matrix.py -v` -> Expected: FAIL (`ModuleNotFoundError`).
- [ ] **Step 3: Implement `orchestrator.py`, `cli.py`, and `__main__.py`**
  - Wire full 2PC (`Phase 1A -> 1B -> 1C -> Phase 2`), re-rendering and atomically rewriting `capsule.md` whenever `write_session` downgrades `hybrid -> capsule` or appends warnings prior to `validate_target` and `manifest.json` SHA-256 calculation; auto-revert Phase 1B on exit `3` (`PortSessionError(..., result=...)`).
  - In `cli.py`: prepend `"port"` when `argv[0]` is not in `{"port", "list", "inspect", "rollback", "history", "doctor", "-h", "--help", "--version"}`; map `--launch -> PortOptions.force_launch=True`; implement `SIGINT`/`SIGTERM`/`SIGHUP`-forwarding `subprocess.run` supervisor and 5-step TTY wizard; emit flattened `(res.manifest.model_dump() if res.manifest else {}) | res.model_dump(exclude={"manifest"})` JSON on `port --json` (`SPEC-03 §4.3.2`).
- [ ] **Step 4: Run full offline suite & CLI smoke check**
  - Run: `.venv/bin/pytest -v && .venv/bin/port-session doctor --json` -> Expected: `100%` PASS across all 7 test modules, exit `0`.
- [ ] **Step 5: Commit:** `git add src/port_session/orchestrator.py src/port_session/cli.py src/port_session/__main__.py tests/test_e2e_matrix.py && git commit -m "feat(cli,orchestrator): wire 2PC orchestrator, supervised launcher, CLI UX, and 6-pair E2E matrix"`

---

## Execution Dependency, Parallelism, & Spec Coverage Matrix

- **Sequential Foundation (`Task 1 -> Task 2 -> Task 3`):** `Task 1` (`models`, `adapters/base`, `utils`, `conftest.py`) $\rightarrow$ `Task 2` (`transactions`, `git_ops`) $\rightarrow$ `Task 3` (`translators`, which import `TransactionManager` at runtime and therefore MUST run after `Task 2`).
- **3-Way Parallel Adapter Fan-Out (`Task 4 || Task 5 || Task 6`):** Once `Tasks 1–3` pass, `Task 4` (`claude.py`), `Task 5` (`codex.py`), and `Task 6` (`agy.py`) touch **100% disjoint source and test files** and execute safely in parallel subagents.
- **Final Integration Gate (`Task 7`):** Integrates `Tasks 1–6` (`orchestrator.py`, `cli.py`, `__main__.py`, `test_e2e_matrix.py`) and verifies the complete 6-pair E2E matrix offline.

| Binding Specification | Sections | Owning TDD Tasks |
| :--- | :--- | :--- |
| **`SPEC-01` (Lifecycle, Hazards, 2PC, Dirty Worktrees)** | `§1` Discovery/Liveness, `§2` 2PC/Rollback, `§3–4` Steps `0–7` & Edge Cases | `Task 2`, `Task 4`, `Task 5`, `Task 6`, `Task 7` |
| **`SPEC-02` (Environment, Customizations, & Memory)** | `§1` Isolation/Fences, `§2–3` Rules/Memory, `§4` Skills/Plugins, `§5` Hooks/Shims, `§6–8` MCP/Permissions | `Task 1`, `Task 2`, `Task 3`, `Task 4`, `Task 5`, `Task 6` |
| **`SPEC-03` (Strategy C Capsule, IR, Scrubbing, & UX)** | `§1` Strategy C/Launch, `§2` IR/Normalizer, `§3` Scrub/Blobs, `§4` CLI/`--json`/Wizard | `Task 1`, `Task 3`, `Task 4`, `Task 5`, `Task 6`, `Task 7` |
