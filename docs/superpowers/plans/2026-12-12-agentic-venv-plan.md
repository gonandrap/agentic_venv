# `agentic-venv` Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Replace `port-session` with `agentic-venv`, a Conda-style isolated virtual environment and two-plane (`.avenv` `harness | content | both`) snapshot manager across Claude Code (`claude`), OpenAI Codex CLI (`codex`), and Google Antigravity (`agy`) that supersedes `harness_exporter` and guarantees lossless circular multi-hop porting (`claude -> agy -> codex -> claude`).

**Architecture:** Refactor `src/port_session/` into `src/agentic_venv/` while preserving all verified vendor adapters, translators, secret redactors, and 2PC git primitives. Layer four cohesive subsystems on top: (1) canonical selector & lineage models (`selectors.py`, `models.py`), (2) deterministic `.avenv` `.tar.gz` packager + git bundle/patch engine + semantic `diff` (`archive.py`, `diff.py`, `git_ops.py`), (3) Conda-style isolated venv store (`~/.agentic-venv/envs/<name>` or `-p <dir>`) with read-only auth bridges, dynamic `<workdir>` mount/unmount, and live delta sync (`venv_store.py`), and (4) interactive/non-interactive onboarding `import`, journaled `apply`/`rollback`, user/project `promote`/`unpromote`, and unified `agentic-venv` CLI (`onboard.py`, `promote.py`, `cli.py`).

**Tech Stack:** Python `>=3.12`, `pydantic>=2.10`, `tomlkit>=0.13`, `pyyaml>=6.0`, stdlib `tarfile`/`gzip`/`sqlite3`/`hashlib`, `pytest>=8.3`, Git CLI (`>=2.38`).

**Spec:** `docs/superpowers/specs/2026-12-12-agentic-venv-design.md`

## Global Constraints

- Package name is `agentic-venv` (`src/agentic_venv`), CLI binary is `agentic-venv` (`python -m agentic_venv`), default store root is `AGENTIC_VENV_HOME` or `~/.agentic-venv` (`0700`).
- Never mutate `~/.claude`, `~/.codex`, or `~/.gemini/config/` during `create`, `run`, `export`, `import`, `switch`, or `apply`; only `promote --scope user` may write to user-level vendor configs (with undo journal in `~/.agentic-venv/promotions/<id>.json` and never touching `PROTECTED_USER_GEMINI_PATHS`: `.env`, `config/config.json`, `config/import_manifest.json`, `antigravity-cli/settings.json`, `antigravity-cli/jetski_state.pbtxt`, `policies/main.toml`, `trustedFolders.json`, `trusted_hooks.json`, `oauth_creds.json`, `google_accounts.json`).
- Never override OS `$HOME` during `agentic-venv run`; isolate via `CLAUDE_CONFIG_DIR=<venv>/vendor_home/claude`, `CODEX_HOME=<venv>/vendor_home/codex` (passing `--no-daemon` on interactive `codex` / `codex resume`), and `<workdir>/.agents/` (`av-<4hex>` namespaced) + `agy --settings <venv>/vendor_home/agy-settings.json` (`0600`).
- Never export OAuth credentials (`auth.json`, `.credentials.json`, `oauth_creds.json`, `.claude.json`) or plaintext `.env*`/MCP secrets into `.avenv` archives; scrub `.env*` secret values to `<SET_ME>` templates by default (`redact=True`).
- Never mutate or delete Git-tracked harness files (`CLAUDE.md`, `AGENTS.md`, `GEMINI.md`, `.claude/settings.json`) inside shared `--workdir`, and never leak `workspace_staging/` overlay paths into `staged.patch`, `unstaged.patch`, or `untracked.tar`.
- Preserve unmappable vendor items inside `ir/harness_ir.json` (marked in `venv.json.inactive_items`) and preserve cumulative structured `IRTurn[]` history inside `ir/content_ir.json` across `agy` capsule hops so `V1 -> V2 -> V3 -> V1` round-trips are lossless.
- All sandboxed `git` subprocesses in code and tests MUST set `GIT_CONFIG_GLOBAL=/dev/null` and `GIT_CONFIG_NOSYSTEM=1`. Chunk large file writes (`<=280` lines per call).

## Review Focus

1. **Tarball path-traversal or symlink escape in `.avenv` import:** A crafted `.avenv` containing `../`, leading `/`, or symlink/hardlink/device tar entries must fail closed (`ERR_ARCHIVE_UNSAFE_MEMBER`, exit `2`) before extracting a single byte to disk.
2. **Overlay files leaking into exported Git patches:** When a venv mounts untracked `.agents/plugins/av-1234/` or `.agentic_venv/capsule.md` into `<workdir>`, `pack_git_content` must exclude all `workspace_staging` overlay paths so `untracked.tar` and `porcelain_v2_digest` capture only real user code edits.
3. **Tracked `CLAUDE.md` / `AGENTS.md` clobber on dynamic unmount:** If `<workdir>` already has a Git-tracked `CLAUDE.md` or `.agents/skills/foo/SKILL.md`, `run_venv`'s `finally:` unmount must only remove files recorded as created by `workspace_staging` and never unlink pre-existing tracked or user files.
4. **Duplicate turn multiplication across multi-hop `sync_from_live_venv`:** When `claude (2 turns) -> codex` synthesizes 2 turns into `CODEX_HOME` rollout and the user runs 1 new turn in `codex` (total 3 turns in rollout), `sync_from_live_venv` must slice turns `[seeded_turn_count:]` (`[2:]` -> 1 delta turn) rather than re-appending all 3 turns (`2 + 3 = 5` duplicate turns!).
5. **Diverged target venv overwritten silently by `apply`:** If `venv-claude` ran an extra local turn or commit after exporting to `agy`, `apply agy-delta.avenv --into venv-claude` without `--force` must raise `ERR_VENV_DIVERGED` (exit `2`) before touching the worktree or session ledger.

---

### Task 1: Package Rename (`port_session` -> `agentic_venv`), Part Selectors, & Venv/Snapshot IR Models

**Files:**
- Modify: `pyproject.toml`, `.gitignore`
- Rename: `src/port_session/` -> `src/agentic_venv/` (`git mv`)
- Modify: `src/agentic_venv/**/*.py`, `tests/**/*.py` (rename `port_session` imports -> `agentic_venv`, `PortSessionError` kept as alias for `AgenticVenvError` so all existing adapter/translator tests stay green)
- Create: `src/agentic_venv/selectors.py`
- Modify: `src/agentic_venv/models.py`, `src/agentic_venv/utils/paths.py`
- Create: `tests/test_venv_models_and_selectors.py`

**Interfaces:**
- Consumes: Existing Pydantic `StrictModel`, `EnvironmentBundle`, `SessionIR`, `VendorId`, `DiagnosticWarning`, `ExitCode`.
- Produces:
  - `AgenticVenvError` (with `PortSessionError = AgenticVenvError` alias in `src/agentic_venv/models.py`).
  - `SnapshotMode = Literal["harness", "content", "both"]`
  - `ScopeMode = Literal["empty", "project", "user", "both"]`
  - `HARNESS_PARTS: frozenset[str] = frozenset({"rules", "skills", "agents", "plugins", "hooks", "mcp", "permissions", "project_memory"})`
  - `CONTENT_PARTS: frozenset[str] = frozenset({"transcript", "tasks", "session_memory", "worktree"})`
  - `ALL_PARTS: frozenset[str] = HARNESS_PARTS | CONTENT_PARTS`
  - `parse_part_tokens(raw: str | Sequence[str] | None, default_mode: SnapshotMode = "both") -> set[str]` in `src/agentic_venv/selectors.py` (expands `"all"` -> `ALL_PARTS`, `"harness"` -> `HARNESS_PARTS`, `"content"` -> `CONTENT_PARTS`, `"memory"` -> `{"project_memory", "session_memory"}`; raises `AgenticVenvError("ERR_INVALID_PART", ..., ExitCode.PREFLIGHT_BLOCKED)` on unknown tokens).
  - `filter_environment_bundle(bundle: EnvironmentBundle, parts: set[str], scope: ScopeMode, user_parts: set[str] | None = None) -> EnvironmentBundle` in `src/agentic_venv/selectors.py`.
  - `filter_session_ir(ir: SessionIR, parts: set[str]) -> SessionIR` in `src/agentic_venv/selectors.py`.
  - `get_agentic_venv_home() -> Path` in `src/agentic_venv/utils/paths.py` (`AGENTIC_VENV_HOME` or `~/.agentic-venv`, `ensure_dir_0700`).
  - Strict models in `src/agentic_venv/models.py`:
    - `LineageHop(hop_index: int, vendor: VendorId, venv_name: str, session_id: str | None = None, turn_count: int = 0, timestamp: str)`
    - `InactiveItemRecord(category: str, logical_name: str, origin_vendor: VendorId, reason: str, warning_code: str)`
    - `VenvMetadata(schema_version: Literal[1] = 1, venv_id: str, name: str, vendor: VendorId, created_at: str, workdir_realpath: str, worktree_managed: bool = False, git_common_root: str | None = None, git_origin_url: str | None = None, pinned_session_id: str | None = None, seeded_turn_count: int = 0, synced_turn_count: int = 0, base_harness_digest: str = "", overlay_mounted: bool = False, overlay_created_relpaths: list[str] = [], inactive_items: list[InactiveItemRecord] = [], lineage: list[LineageHop] = [], host_global_warnings: list[str] = [])`
    - `GitBundleMeta(origin_url: str | None = None, branch: str | None = None, head_sha: str | None = None, merge_base_sha: str | None = None, has_bundle: bool = False, bundle_is_full_clone: bool = False, porcelain_v2_digest: str = "", env_template_files: dict[str, str] = {})`
    - `AvenvManifest(schema_version: Literal[1] = 1, mode: SnapshotMode, source_vendor: VendorId, source_venv_name: str = "", exported_at: str, bundle_sha256: str, parts_included: list[str], required_binaries: list[str] = [], required_env_vars: list[str] = [], inactive_items: list[InactiveItemRecord] = [], lineage: list[LineageHop] = [], counts: dict[str, int] = {})`
    - `PromotionJournal(promotion_id: str, created_at: str, target_vendor: VendorId, scope: Literal["user", "project"], target_root: str, created_paths: list[str] = [], backup_files: dict[str, str] = {}, fence_targets: list[str] = [])`

- [ ] **Step 1: Rename package & update packaging**
  - Run `GIT_CONFIG_GLOBAL=/dev/null git mv src/port_session src/agentic_venv`, update `pyproject.toml` (`name = "agentic-venv"`, `[project.scripts] agentic-venv = "agentic_venv.cli:main"`), add `.agentic_venv/` and `.superpowers/` to `.gitignore`, update imports in `src/agentic_venv/` and `tests/`, and update `.venv` editable `.pth` / console script so `.venv/bin/agentic-venv` resolves `agentic_venv.cli:main` offline without network access.

- [ ] **Step 2: Write failing tests in `tests/test_venv_models_and_selectors.py`**
  - Test `parse_part_tokens("harness,memory")`, `parse_part_tokens("rules,skills,worktree")`, unknown token -> `ERR_INVALID_PART`, `filter_environment_bundle` for `scope="project"`, `scope="user"`, and `scope="both"` with selective `user_parts={"skills", "mcp"}`, `filter_session_ir` stripping `turns`/`tasks` selectively, `get_agentic_venv_home()` `0700` mode, and `VenvMetadata`/`AvenvManifest` extra-field rejection (`StrictModel`).

- [ ] **Step 3: Run test to verify RED**
  - Run: `.venv/bin/pytest tests/test_venv_models_and_selectors.py -v`
  - Expected: FAIL (`ModuleNotFoundError: No module named 'agentic_venv.selectors'`).

- [ ] **Step 4: Implement `selectors.py`, new models in `models.py`, and `get_agentic_venv_home()` in `utils/paths.py`**

- [ ] **Step 5: Run full test suite & commit**
  - Run: `.venv/bin/pytest -q`
  - Expected: All migrated + new tests PASS.
  - Commit: `feat(core): rename package to agentic-venv and add snapshot/venv IR models`

---

### Task 2: Portable `.avenv` Archive Engine, Cross-Machine Git Bundle/Patch Packager, & Semantic `diff`

**Files:**
- Modify: `src/agentic_venv/git_ops.py`
- Create: `src/agentic_venv/archive.py`
- Create: `src/agentic_venv/diff.py`
- Create: `tests/test_archive_and_diff.py`

**Interfaces:**
- Consumes: Task 1 models & selectors, `scrub_text`, `compute_porcelain_v2_digest`.
- Produces:
  - In `src/agentic_venv/git_ops.py`:
    - `scrub_dotenv_to_template(raw_env_text: str) -> tuple[str, list[str]]` (replaces non-empty values for secret-like keys or high-entropy tokens with `<SET_ME>`, returning `(template_text, placeholder_keys)`).
    - `merge_dotenv_template(template_text: str, existing_env_path: Path | None) -> str` (restores existing local values on keys whose template value is `<SET_ME>`).
    - `pack_git_content(workdir: str, out_dir: Path, exclude_rel_paths: set[str] | None = None, redact_secrets: bool = True) -> GitBundleMeta` (writes `git_meta.json`, `unpushed.bundle` [incremental `origin/<base>..HEAD` when `origin` ref exists locally, else full `git bundle create unpushed.bundle --all` fallback], `staged.patch`, `unstaged.patch`, `untracked.tar` excluding `exclude_rel_paths` and `.agentic_venv/`/`.port_session/`, plus scrubbed `env_template_files`).
    - `unpack_git_content(git_dir: Path, target_dir: Path, clone_if_missing: bool = False, preserve_existing_env_secrets: bool = True) -> GitBundleMeta` (if `target_dir` missing or not a git repo and `clone_if_missing`: clones `origin_url` when reachable or clones directly from `unpushed.bundle` when `bundle_is_full_clone` or offline; fetches `unpushed.bundle` if `head_sha` missing, resets to `head_sha` on `branch`, replays `staged.patch` + `unstaged.patch` + `untracked.tar`, merges `.env*` templates at `0600`).
  - In `src/agentic_venv/archive.py`:
    - `LoadedAvenv(manifest: AvenvManifest, extract_dir: Path, harness_ir: EnvironmentBundle | None, embedded_files: dict[str, bytes], content_ir: SessionIR | None, git_meta: GitBundleMeta | None, git_dir: Path | None)`
    - `collect_embedded_files(bundle: EnvironmentBundle) -> dict[str, bytes]` (walks skill folders, workspace/ported plugin folders, and referenced local hook scripts into relative keys `"skills/<name>/..."`, `"plugins/<name>/..."`, rejecting symlinks escaping source root).
    - `write_avenv_archive(out_path: Path, mode: SnapshotMode, parts: set[str], source_vendor: VendorId, harness_ir: EnvironmentBundle | None = None, embedded_files: dict[str, bytes] | None = None, content_ir: SessionIR | None = None, git_pack_dir: Path | None = None, lineage: list[LineageHop] | None = None, inactive_items: list[InactiveItemRecord] | None = None, source_venv_name: str = "", redact: bool = True) -> AvenvManifest` (deterministic gzipped POSIX tar, `mtime=0`, `uid=0`, `gid=0`, sorted paths; computes `bundle_sha256` over sorted member `(name, sha256(bytes))` excluding `manifest.json`'s `exported_at`/`bundle_sha256`; fails closed if OAuth filenames like `auth.json`/`.credentials.json`/`oauth_creds.json` appear in `embedded_files`).
    - `read_avenv_archive(avenv_path: Path, extract_dir: Path) -> LoadedAvenv` (rejects `..`, absolute paths, symlinks, hardlinks, FIFOs/devices with `ERR_ARCHIVE_UNSAFE_MEMBER`; verifies `bundle_sha256` with `ERR_ARCHIVE_DIGEST_MISMATCH`).
  - In `src/agentic_venv/diff.py`:
    - `diff_snapshots(path_or_loaded_a: Path | LoadedAvenv, path_or_loaded_b: Path | LoadedAvenv) -> dict[str, Any]` (returns `{digest_a, digest_b, digest_equal, has_changes, changes: {rules, skills, agents, plugins, hooks, mcp_servers, permissions, memories, tasks, turns, git}}`).
    - `format_diff_report(diff: dict[str, Any]) -> str`.

- [ ] **Step 1: Write failing tests in `tests/test_archive_and_diff.py`**
  - Test deterministic `.avenv` SHA-256 across two exports at different timestamps (`digest_equal is True`).
  - Test Review Focus #1: crafted `.avenv` with `../evil` and symlink member -> raises `ERR_ARCHIVE_UNSAFE_MEMBER` with zero files extracted.
  - Test Review Focus #2: `pack_git_content` with `exclude_rel_paths={".agents/plugins/av-1111/plugin.json"}` excludes overlay file from `untracked.tar` and `porcelain_v2_digest`, scrubs `.env.local` `API_SECRET=sk-ant-api03-XYZ` to `<SET_ME>`, packs unpushed commits on both `origin`-backed (using local bare repo as `origin`) and `origin`-less repos, and `unpack_git_content(..., clone_if_missing=True)` reproduces exact staged + unstaged + untracked state on simulated Machine B while preserving pre-existing Machine B `.env.local` secrets.
  - Test `diff_snapshots` & `format_diff_report` across `harness`-only, `content`-only, and `both` `.avenv` files.

- [ ] **Step 2: Run test to verify RED**
  - Run: `.venv/bin/pytest tests/test_archive_and_diff.py -v`
  - Expected: FAIL (`ModuleNotFoundError: No module named 'agentic_venv.archive'`).

- [ ] **Step 3: Implement `git_ops.py` extensions, `archive.py`, and `diff.py`**

- [ ] **Step 4: Verify GREEN & commit**
  - Run: `.venv/bin/pytest tests/test_archive_and_diff.py tests/test_transactions_and_git.py -v`
  - Expected: PASS.
  - Commit: `feat(archive): add deterministic .avenv packager, git bundle/patch sync, and diff engine`

---

### Task 3: Conda-Style Isolated Venv Store, Auth Bridges, Dynamic Overlay Mount, & Live Sync (`venv_store.py`)

**Files:**
- Create: `src/agentic_venv/venv_store.py`
- Create: `tests/test_venv_store.py`

**Interfaces:**
- Consumes: Task 1 & Task 2 modules, `ClaudeAdapter`, `CodexAdapter`, `AgyAdapter`, `TransactionManager`.
- Produces (`src/agentic_venv/venv_store.py`):
  - `detect_host_globals(vendor: VendorId) -> list[str]` (enumerates present host paths that remain visible when `$HOME` is preserved: for `agy`, `~/.gemini/GEMINI.md`, `~/.gemini/config/{plugins,rules,skills,agents,hooks.json,mcp_config.json}`, `~/.agents/skills/*`; for `codex`, `~/.agents/skills/*` if not masked).
  - `class VenvStore`:
    - `__init__(self, home: Path | None = None)`
    - `list_venvs(self) -> list[VenvMetadata]`
    - `load_venv(self, name_or_prefix: str | Path) -> tuple[Path, VenvMetadata]`
    - `create_venv(self, name: str, vendor: VendorId, workdir: str | None = None, prefix: Path | None = None, new_worktree: str | bool = False, scope: ScopeMode | None = None, from_vendor: VendorId | None = None, from_dir: str | None = None, include_user_parts: set[str] | None = None, parts: set[str] | None = None, seed_harness: EnvironmentBundle | None = None, seed_embedded_files: dict[str, bytes] | None = None, seed_content: SessionIR | None = None, seed_lineage: list[LineageHop] | None = None, seed_inactive: list[InactiveItemRecord] | None = None) -> tuple[Path, VenvMetadata]`
      - Default `scope`: `"project"` when `from_dir` or `from_vendor` is given, else `"empty"`.
      - Isolates `vendor_home/claude`, `vendor_home/codex` (including `[[skills.config]]` `enabled = false` entries for unrequested `~/.agents/skills/*` and `projects[workdir].trust_level = "trusted"`), or `vendor_home/agy-settings.json` (`0600`).
      - Materializes untracked `av-<4hex>-*` workspace overlay into `workspace_staging/overlay/` (mounted permanently if `worktree_managed=True`, else mounted dynamically during `run_venv` so shared `workdir` stays clean at rest and Git-tracked `CLAUDE.md`/`AGENTS.md`/`GEMINI.md` are never touched).
      - Evaluates target compatibility: items unsupported by `vendor` (e.g., `ws://` MCP or `Notification` hook on `codex`/`agy`, `prompt`/`http` `PreToolUse` validator on `agy`) are recorded in `venv.json.inactive_items` while **remaining intact inside `ir/harness_ir.json`**.
      - If `seed_content` has turns, synthesizes resumable ledger inside isolated `vendor_home/{claude,codex}` (or `.agentic_venv/capsule.md` for `agy`), setting `seeded_turn_count = synced_turn_count = len(seed_content.turns)`.
    - `mount_overlay(self, venv_dir: Path) -> list[str]` & `unmount_overlay(self, venv_dir: Path) -> None` (tracks exact created paths in `venv.json.overlay_created_relpaths` + `.git/info/exclude` fence `# BEGIN agentic-venv <name>`; never removes pre-existing user or Git-tracked files).
    - `run_venv(self, name_or_prefix: str | Path, headless_prompt: str | None = None, extra_args: list[str] | None = None, strict_isolation: bool = False, runner_fn: Callable[..., int] | None = None) -> int`
      - If `strict_isolation` and `detect_host_globals(meta.vendor)` is non-empty -> raises `AgenticVenvError("ERR_STRICT_ISOLATION_VIOLATION", ..., ExitCode.PREFLIGHT_BLOCKED)`.
      - Bridges read-only auth (`oauthAccount` into `$CLAUDE_CONFIG_DIR/.claude.json` + `~/.claude/.credentials.json` symlink if present; `~/.codex/auth.json` symlink into `CODEX_HOME/auth.json` if present) without copying user `mcpServers` or settings.
      - Passes `--no-daemon` on interactive `codex` / `codex resume` (omitted on `codex exec`), `--bare` on `claude` when `scope in ("empty", "user")` to suppress repo `CLAUDE.md`, pins `pinned_session_id` on Turn 0, runs `sync_from_live_venv(venv_dir)` and `unmount_overlay` (when `not meta.worktree_managed`) in `finally:`.
    - `sync_from_live_venv(self, venv_dir: Path) -> tuple[EnvironmentBundle, SessionIR]`
      - Slices newly appended native ledger turns `[meta.seeded_turn_count:]` and appends only new delta turns beyond `meta.synced_turn_count` onto `ir/content_ir.json` (preserving all prior ancestor turns across `agy` capsule hops!), refreshes tasks/memories/new skills, and preserves all `inactive_items` inside `ir/harness_ir.json`.
    - `export_venv(self, name_or_prefix: str | Path, out_path: Path, mode: SnapshotMode = "both", include_parts: set[str] | None = None, redact: bool = True) -> AvenvManifest`
    - `destroy_venv(self, name_or_prefix: str | Path, keep_worktree: bool = False) -> None`

- [ ] **Step 1: Write failing tests in `tests/test_venv_store.py`**
  - Test `create_venv` (`empty`, `project`, `user`, `both` w/ selective `include_user_parts`) across `claude`, `codex`, `agy`, asserting zero mutations to `$HOME/.claude`, `$HOME/.codex`, `$HOME/.gemini/config`.
  - Test Review Focus #3: shared `workdir` with pre-existing Git-tracked `CLAUDE.md` and `AGENTS.md` -> `run_venv` mounts/unmounts `av-*` overlay cleanly without modifying or unlinking tracked `CLAUDE.md`/`AGENTS.md`; two different venvs run sequentially on same `workdir` without collision.
  - Test Review Focus #4: venv seeded with 2 ancestor turns runs 1 new mock turn (native ledger now has 3 turns on `claude`/`codex`, or 1 capsule-bootstrapped turn on `agy`) -> `sync_from_live_venv` produces exactly `3` cumulative turns (zero duplication!) and retains an unmappable `ws://` MCP inside `ir/harness_ir.json` across an `agy` venv.
  - Test `--strict-isolation` blocking when `~/.gemini/GEMINI.md` exists on `agy`.

- [ ] **Step 2: Run test to verify RED**
  - Run: `.venv/bin/pytest tests/test_venv_store.py -v`
  - Expected: FAIL (`ModuleNotFoundError: No module named 'agentic_venv.venv_store'`).

- [ ] **Step 3: Implement `src/agentic_venv/venv_store.py`**

- [ ] **Step 4: Verify GREEN & commit**
  - Run: `.venv/bin/pytest tests/test_venv_store.py -v`
  - Expected: PASS.
  - Commit: `feat(venv): add isolated Conda-style venv store, auth bridges, dynamic overlay, and live sync`

---

### Task 4: Onboarding Engine (`import` / `switch`), Return-to-Origin Checkpoint Advance (`apply` / `rollback`), & `promote` / `unpromote`

**Files:**
- Create: `src/agentic_venv/onboard.py`
- Create: `src/agentic_venv/promote.py`
- Create: `tests/test_onboard_apply_promote.py`

**Interfaces:**
- Consumes: Tasks 1–3 (`VenvStore`, `read_avenv_archive`, `write_avenv_archive`, `unpack_git_content`, `filter_environment_bundle`, `filter_session_ir`).
- Produces:
  - In `src/agentic_venv/onboard.py`:
    - `import_avenv(store: VenvStore, avenv_path: Path, name: str, to_vendor: VendorId, workdir: str | None = None, clone_into: str | None = None, new_worktree: str | bool = False, prefix: Path | None = None, mode: Literal["auto", "both", "harness", "content"] = "auto", include_parts: set[str] | None = None, on_unmapped: Literal["ask", "skip", "fail"] = "skip", install_missing: Literal["ask", "auto", "skip"] = "skip", prompt_fn: Callable[[str], str] | None = None, getpass_fn: Callable[[str], str] | None = None) -> tuple[Path, VenvMetadata]`
      - Extracts `.avenv` safely, provisions repo/worktree from `content/git/` (`clone_if_missing=True` when `clone_into` is set or `workdir` missing), checks `required_binaries` (`shutil.which`) and `<SET_ME>` `.env*` keys (prompts via `getpass_fn` in `"ask"` mode; never auto-executes `npm`/`brew`/shell commands!), resolves unmappable items (`"fail"` -> `ERR_UNMAPPED_CAPABILITY` exit `2`; `"ask"` -> prompts `[s]kip / [f]allback / [a]bort`; `"skip"` -> records in `inactive_items` while preserving inside `ir/harness_ir.json`), and creates the target venv via `store.create_venv`.
    - `switch_venv(store: VenvStore, source_ref: str | Path, to_vendor: VendorId, target_name: str, new_worktree: str | bool = True, copy_env_secrets: bool = True, on_unmapped: Literal["ask", "skip", "fail"] = "skip") -> tuple[Path, VenvMetadata]`
      - Syncs source venv, exports temporary `.avenv`, imports into `target_name` (`to_vendor`), and when `copy_env_secrets=True` on same machine copies source `.env*` files (`0600`) directly into the new worktree.
    - `apply_avenv_into_venv(store: VenvStore, avenv_path: Path, target_ref: str | Path, include_parts: set[str] | None = None, force: bool = False) -> VenvMetadata`
      - Defaults `include_parts` to `CONTENT_PARTS` so target venv's original `ir/harness_ir.json` (including proprietary MCPs/hooks!) stays intact unless `"harness"` or harness sub-parts are explicitly passed.
      - Syncs target venv first and checks divergence: if target venv has extra turns beyond its last exported lineage hop (or new git commits not in incoming history) and `not force`, raises `AgenticVenvError("ERR_VENV_DIVERGED", ..., ExitCode.PREFLIGHT_BLOCKED)`.
      - Writes reversible snapshot to `<venv_dir>/journal.json` (backing up prior `ir/`, `venv.json`, session ledger, and git `HEAD`/patches), unpacks incoming `content/git/` (`preserve_existing_env_secrets=True`), updates `ir/content_ir.json` with cumulative turns/tasks/memories, re-synthesizes a fresh resumable `pinned_session_id` in `vendor_home/`, and updates `venv.json`.
    - `rollback_venv_apply(store: VenvStore, target_ref: str | Path) -> VenvMetadata`
      - Restores `<venv_dir>` and its worktree git/dirty state from `<venv_dir>/journal.json`.
  - In `src/agentic_venv/promote.py`:
    - `PROTECTED_USER_GEMINI_PATHS: frozenset[str]` (exact 11-path set from Global Constraints).
    - `promote_source(store: VenvStore, source_ref: str | Path, to_vendor: VendorId | None = None, scope: Literal["user", "project"] = "user", target_dir: str | None = None, parts: set[str] | None = None, dry_run: bool = False) -> PromotionJournal`
      - Accepts either a venv name/prefix or `.avenv` file path.
      - `scope="project"` (`--target-dir <dir>`): writes committable target-native files (`CLAUDE.md`/`.claude/*`, `AGENTS.md`/`.codex/*`, `GEMINI.md`/`.agents/*`) without `.git/info/exclude` hiding.
      - `scope="user"`: merges `# BEGIN agentic-venv <promotion_id>` fenced blocks into `~/.claude/CLAUDE.md`, `~/.codex/AGENTS.md`, or `~/.gemini/GEMINI.md`, copies skills, packages `agy` MCPs/hooks into `~/.gemini/config/plugins/av-<4hex>/` (never touching `PROTECTED_USER_GEMINI_PATHS`), and saves `~/.agentic-venv/promotions/<promotion_id>.json` (`0600`).
    - `unpromote(store: VenvStore, promotion_id: str) -> None` (reverts fenced blocks, backups, and created files recorded in `PromotionJournal`).

- [ ] **Step 1: Write failing tests in `tests/test_onboard_apply_promote.py`**
  - Test `import_avenv` on simulated Machine B (`clone_into`) with unmappable `ws://` MCP (`on_unmapped="fail"` -> exit `2`, `on_unmapped="ask"` -> interactive skip/abort, `on_unmapped="skip"` -> recorded in `inactive_items` and preserved in `ir/harness_ir.json`) and `<SET_ME>` `.env.local` prompting via `getpass_fn`.
  - Test Review Focus #5: `apply_avenv_into_venv` raises `ERR_VENV_DIVERGED` when target venv added a diverging turn after export (succeeds with `force=True`); on clean return-to-origin (`claude -> agy -> apply into claude`), preserves original `claude` proprietary MCP/hook, advances dirty git worktree while keeping `claude`'s local `.env.local` secret, mints new `pinned_session_id` with cumulative turns, and `rollback_venv_apply` restores pre-apply state byte-for-byte.
  - Test `promote_source` (`scope="user"` + `scope="project"`, `dry_run=True` leaves zero mutations, `PROTECTED_USER_GEMINI_PATHS` untouched) + `unpromote` round-trip.

- [ ] **Step 2: Run test to verify RED**
  - Run: `.venv/bin/pytest tests/test_onboard_apply_promote.py -v`
  - Expected: FAIL (`ModuleNotFoundError: No module named 'agentic_venv.onboard'`).

- [ ] **Step 3: Implement `src/agentic_venv/onboard.py` and `src/agentic_venv/promote.py`**

- [ ] **Step 4: Verify GREEN & commit**
  - Run: `.venv/bin/pytest tests/test_onboard_apply_promote.py -v`
  - Expected: PASS.
  - Commit: `feat(onboard): add cross-machine import, return-to-origin apply/rollback, and user/project promote`

---

### Task 5: Unified `agentic-venv` CLI, Direct Repo/User Export, Hermetic 3-Origin Circular Matrix, & Documentation

**Files:**
- Modify: `src/agentic_venv/cli.py`, `src/agentic_venv/__main__.py`
- Modify: `tests/test_e2e_matrix.py` (keep/adapt core adapter integration coverage alongside new CLI)
- Create: `tests/test_cli_and_circular_matrix.py`
- Modify: `README.md`

**Interfaces:**
- Consumes: Tasks 1–4 (`VenvStore`, `import_avenv`, `switch_venv`, `apply_avenv_into_venv`, `rollback_venv_apply`, `promote_source`, `unpromote`, `diff_snapshots`, `format_diff_report`, `write_avenv_archive`).
- Produces (`src/agentic_venv/cli.py`):
  - `build_parser() -> argparse.ArgumentParser` & `main(argv: list[str] | None = None) -> int` supporting all spec §5.2 commands:
    - `create`, `run`, `list`, `inspect`, `destroy`, `doctor`
    - `export` — supports positional mode `agentic-venv export session|harness|content ...` AND `--mode both|harness|content`, exporting either a managed venv (`<name>` / `-p <dir>`) OR directly from a directory/user config (`--from-dir <dir>` / `--from-vendor <vendor>` / `--scope project|user|both` / `--include-user <parts|all>` / `--session <id|latest>` / `--include <parts|all>`) without requiring a session when `harness` mode is selected!
    - `import`, `apply`, `switch`, `diff`, `promote`, `unpromote`, `rollback`, `adopt` (prints explicit degradation notice banner on unwrapped native session adoption).
    - Standardized exit codes `0 | 1 | 2 | 3` and `--json` output across all commands.

- [ ] **Step 1: Write failing tests in `tests/test_cli_and_circular_matrix.py`**
  - Test `agentic-venv export harness --from-vendor claude --from-dir <empty_sessionless_repo> --include-user skills,mcp -o h.avenv` (succeeds with ZERO sessions in repo, superseding `harness_exporter`!) and `agentic-venv export session <venv> --include harness,memory,worktree -o s.avenv`.
  - Test **Hermetic 3-Origin Circular Matrix**:
    1. `claude -> agy -> codex -> claude`
    2. `agy -> codex -> claude -> agy`
    3. `codex -> claude -> agy -> codex`
    Each circle seeds a dirty git repo (staged + unstaged + untracked + `.env.local`), multi-part harness (including a vendor-specific unmappable item such as a `ws://` MCP or `Notification` hook), project + session memories, tasks, and Turn-1 transcript, executes a simulated Turn-2 at Hop 2 and Turn-3 at Hop 3, returns to the origin vendor on Hop 4, and asserts:
    - Origin `ir/harness_ir.json` == Final `ir/harness_ir.json` (including the unmappable item preserved across interim vendors!).
    - Final `ir/content_ir.json` contains all 3 cumulative turns (`Turn-1`, `Turn-2`, `Turn-3`), all memories, and all tasks in exact chronological order with zero duplicated turns.
    - Final worktree `porcelain=v2` digest matches expected dirty git state.

- [ ] **Step 2: Run test to verify RED**
  - Run: `.venv/bin/pytest tests/test_cli_and_circular_matrix.py -v`
  - Expected: FAIL (new `agentic-venv` subcommands not yet wired in `cli.py`).

- [ ] **Step 3: Implement unified `cli.py`, update `README.md` for `agentic-venv`, and align any legacy CLI call sites in `tests/test_e2e_matrix.py` (or retain `port` subcommand alias if trivial)**

- [ ] **Step 4: Run full repository test suite & commit**
  - Run: `.venv/bin/pytest -q` and `.venv/bin/agentic-venv --help`
  - Expected: 100% PASS, zero warnings.
  - Commit: `feat(cli): ship unified agentic-venv CLI, circular round-trip matrix, and docs`
