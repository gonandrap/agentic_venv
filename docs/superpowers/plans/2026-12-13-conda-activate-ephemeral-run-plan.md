# Conda `activate` + Ephemeral `run` Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Refactor `agentic-venv` to Option 1 (Conda + `uvx` model): 100% zero-disk `<workdir>` execution across `claude`, `codex`, and `agy`; Conda-style `activate <name>` subshells with `PATH` shims and `deactivate`; ephemeral non-persisted `run`; and unified `create <name> --from <source>`.

**Architecture:** Compile and load all vendor customizations directly from `~/.agentic-venv/envs/<name>` (or `/tmp/av-ephemeral-*`) via `CLAUDE_CONFIG_DIR` + `--plugin-dir` + `--add-dir` (`claude`), `CODEX_HOME` (`codex`), and `--add-dir <overlay> --settings <agy-settings.json>` (`agy`) without mounting files into `<workdir>` or editing `.git/info/exclude`. Add `src/agentic_venv/shell_activate.py` to manage recursion-safe `<venv_dir>/bin/<vendor>` shims, `zsh`/`bash`/`sh` subshell rc wrappers, and `/tmp`-backed ephemeral `run`, then wire `activate`, ephemeral `run`, `create --from`, and `_shim-exec` in `src/agentic_venv/cli.py`.

**Tech Stack:** Python `>=3.12`, `pydantic>=2.0`, `tomlkit>=0.12`, `pyyaml>=6.0`, POSIX `sh`/`bash`/`zsh`, `pytest>=8.0`.

**Spec:** `docs/superpowers/specs/2026-12-13-conda-activate-ephemeral-run-design.md`

## Global Constraints

- Python `>=3.12` only; zero new third-party dependencies beyond `pydantic>=2.0`, `tomlkit>=0.12`, `pyyaml>=6.0`.
- **0% `<workdir>` Disk Mutation Invariant:** Neither `activate` nor `run` (nor `VenvStore.run_venv`) may write, symlink, or delete any file inside `meta.workdir_realpath` or modify `<workdir>/.git/info/exclude` (except when `--clone-into` or `--new-worktree` explicitly materializes a brand-new checkout).
- **0% Host User-Config Mutation Invariant:** `~/.claude`, `~/.codex`, and `~/.gemini/config/` (plus the 11 `PROTECTED_USER_GEMINI_PATHS`) are never modified by `create`, `activate`, or `run`.
- **Ephemeral `run` Non-Persistence Invariant:** `agentic-venv run` executes in a `0700` temporary directory (`tempfile.mkdtemp(prefix="av-ephemeral-")`), never writes to `get_agentic_venv_home() / "envs"`, never appears in `agentic-venv list`, and deletes its temporary directory unconditionally on exit.
- **Persisted Name Guard on `run`:** Passing an existing persisted venv name positionally to `agentic-venv run <name>` fails closed with `ExitCode.PREFLIGHT_BLOCKED` (`2`) and an actionable message pointing to `agentic-venv activate <name>` or `agentic-venv run --from <name>`.

## Review Focus

1. **User `.zshrc` / `.bashrc` overwriting `PATH` on subshell startup (`export PATH="/usr/bin:/bin"`):** `activate` MUST prepend `<venv_dir>/bin` *after* sourcing user rc files so `<venv_dir>/bin/<vendor>` still wins `which <vendor>`. (Pinned in Task 2.)
2. **Recursive shim self-invocation (`<venv_dir>/bin/claude` resolving `claude` back to `<venv_dir>/bin/claude`):** `_shim-exec` MUST strip `<venv_dir>/bin` (both raw path and `realpath`) from `PATH` before `shutil.which` AND pass the resolved absolute host binary + cleaned `PATH` to `run_venv`, failing closed with `ExitCode.PREFLIGHT_BLOCKED` (`2`) if the host binary does not exist. (Pinned in Task 2.)
3. **Zero-disk invariant *during* live CLI execution across `claude`, `codex`, and `agy`:** Inspecting `<workdir>` (`os.listdir` and `.git/info/exclude` and `git status --porcelain=v2 --ignored`) **inside** `runner_fn` while the vendor CLI is actively running must show zero added files or `.git/info/exclude` lines for all 3 vendors. (Pinned in Task 1.)
4. **Positional persisted venv name passed to `agentic-venv run <persisted-name>`:** Must fail closed (`ExitCode.PREFLIGHT_BLOCKED` = `2`) without executing or mutating `<persisted-name>`, whereas `agentic-venv run --from <persisted-name>` runs an isolated ephemeral copy without mutating `<persisted-name>`'s turn count or files. (Pinned in Task 2 & Task 3.)
5. **Ephemeral `run <snap.avenv>` when `<snap.avenv>` carries dirty git `worktree` patches:** Must NOT apply git patches or untracked tarballs onto the user's current `<workdir>` unless `--clone-into <dir>` is explicitly passed (`skip_git_unpack=True` by default in `run_ephemeral`). (Pinned in Task 2.)

---

### Task 1: Zero-Disk Runtime Compilation & Execution Across `claude`, `codex`, and `agy`

**Files:**
- Modify: `src/agentic_venv/venv_store.py`
- Modify: `src/agentic_venv/onboard.py`
- Test: `tests/test_venv_store.py`

**Interfaces:**
- Consumes: `VenvMetadata`, `EnvironmentBundle`, `SessionIR`, `ClaudeAdapter`, `CodexAdapter`, `AgyAdapter`
- Produces:
  - Updated `VenvStore._compile_venv_runtime(...)`:
    - `claude`: mirrors compiled skills & subagents into `<venv_dir>/vendor_home/claude/{skills,agents}` AND `<venv_dir>/vendor_home/claude-plugin/` (`.claude-plugin/plugin.json` `{"name": "av"}`, `skills/`, `agents/`), adds `--plugin-dir <claude_plugin_dir>` (when skills/subagents exist) and `--add-dir <overlay_root>` (when `overlay_root` has files such as `CLAUDE.md`).
    - `codex`: relocates any `build_wt` `AGENTS.md`, `.agents/skills/*`, `.codex/skills/*`, and `.codex/rules/*.rules` into `<venv_dir>/vendor_home/codex/` (`$CODEX_HOME/AGENTS.md`, `$CODEX_HOME/skills/`, `$CODEX_HOME/rules/`) so `CODEX_HOME` contains 100% of compiled Codex customizations.
    - `agy`: adds `--add-dir <overlay_root>` to `env_res.cli_flags` alongside `--settings <venv_dir>/vendor_home/agy-settings.json`, keeping `.agents/` and `.agentic_venv/capsule.md` inside `<overlay_root>` without touching `<workdir>`.
  - Updated `VenvStore.run_venv(self, name_or_path: str | Path, workdir_lookup: str | Path | None = None, headless_prompt: str | None = None, extra_args: list[str] | None = None, strict_isolation: bool = False, runner_fn: Callable[[list[str], dict[str, str], str], int] | None = None, resolved_executable: str | None = None, env_overrides: dict[str, str] | None = None) -> int`:
    - Never calls `mount_overlay` or `unmount_overlay` on `<workdir>`!
    - If `resolved_executable` is provided, uses `resolved_executable` as `argv[0]` instead of bare `"claude"`/`"codex"`/`"agy"`.
    - If `env_overrides` is provided (e.g. cleaned `PATH` from `_shim-exec`), applies them to `child_env` and passes them in `env_patch` to `runner_fn`.
    - When `extra_args` already contains `-p` or `--print` or `--prompt` on `claude`/`agy` (such as `claude -p "hi"` invoked via an activated shell shim!), handles headless/interactive invocation cleanly without duplicating `-p`.
    - For `agy` capsule bootstrap when `not meta.pinned_session_id` and `<overlay_root>/.agentic_venv/capsule.md` exists: uses `cap_path = venv_dir / "workspace_staging" / "overlay" / ".agentic_venv" / "capsule.md"` (`f"Read {cap_path} to restore prior session context, then answer:\n\n..."`) and strips both that prefix and legacy `"Read .agentic_venv/capsule.md ..."` in `sync_from_live_venv`.
  - Updated `import_avenv(..., skip_git_unpack: bool = False)` in `src/agentic_venv/onboard.py`: when `skip_git_unpack=True` (and `clone_into is None` and `not new_worktree`), skips unpacking `content/git/` onto `workdir` so ephemeral `run <snap.avenv>` preserves `0% disk change` on existing checkouts.

- [ ] **Step 1: Write failing zero-disk runtime tests in `tests/test_venv_store.py`**
  - Add `test_run_venv_zero_disk_mutation_during_execution_all_three_vendors`: creates seeded venvs (with rules, skills, subagents, MCP, hooks, and foreign turns) for `claude`, `codex`, and `agy` on a git repo `workdir`; inside `runner_fn`, asserts `git status --porcelain=v2 --ignored` is empty, `.git/info/exclude` is unchanged, no `.agents`/`CLAUDE.md`/`.agentic_venv` exists in `workdir`, and verifies `argv` carries `--plugin-dir` (`claude`), `CODEX_HOME` files (`codex`), and `--add-dir <overlay>` (`agy`).
  - Add `test_run_venv_respects_resolved_executable_and_env_overrides`.
  - Update any legacy assertion in `tests/test_venv_store.py` that asserted `mount_overlay` happened implicitly inside `run_venv` (while keeping explicit unit tests of `mount_overlay`/`unmount_overlay` methods passing if present).
- [ ] **Step 2: Run pytest on `tests/test_venv_store.py` to confirm new tests fail**
  - Run: `GIT_CONFIG_GLOBAL=/dev/null .venv/bin/pytest tests/test_venv_store.py -q`
- [ ] **Step 3: Implement zero-disk compilation & execution in `src/agentic_venv/venv_store.py` and `skip_git_unpack` in `src/agentic_venv/onboard.py`**
- [ ] **Step 4: Run `tests/test_venv_store.py` and `tests/test_onboard_apply_promote.py` and verify 100% pass**
- [ ] **Step 5: Commit Task 1**

---

### Task 2: Conda-Style `activate` Subshell, Recursion-Safe Shims, & Ephemeral `run` Engine

**Files:**
- Create: `src/agentic_venv/shell_activate.py`
- Test: `tests/test_activate_and_ephemeral_run.py`

**Interfaces:**
- Consumes: `VenvStore` (including `resolved_executable` & `env_overrides` on `run_venv`), `import_avenv(..., skip_git_unpack=...)`, `detect_host_globals`, `AgenticVenvError`, `ExitCode`
- Produces in `src/agentic_venv/shell_activate.py`:
  - `prepare_activation_shims(venv_dir: Path, vendor: VendorId, python_exe: str | None = None) -> Path`
  - `clean_shim_from_path(raw_path: str, shim_dir: Path) -> str`
  - `shim_exec_vendor(venv_dir: Path, vendor: VendorId, user_argv: list[str], store: VenvStore | None = None, runner_fn: Callable[[list[str], dict[str, str], str], int] | None = None) -> int`
  - `activate_venv(store: VenvStore, name: str, shell: str | None = None, command: str | None = None, strict_isolation: bool = False, no_cd: bool = False, allow_nested: bool = False) -> int`
  - `run_ephemeral(source: str | None = None, from_ref: str | None = None, vendor: VendorId | None = None, workdir: str | Path | None = None, scope: ScopeMode = "empty", include_user: set[str] | None = None, include_parts: set[str] | None = None, headless_prompt: str | None = None, extra_args: list[str] | None = None, strict_isolation: bool = False, on_unmapped: Literal["ask", "skip", "fail"] = "skip", install_missing: Literal["ask", "auto", "skip"] = "skip", clone_into: Path | None = None, store: VenvStore | None = None, runner_fn: Callable[[list[str], dict[str, str], str], int] | None = None) -> int`

- [ ] **Step 1: Write comprehensive failing tests in `tests/test_activate_and_ephemeral_run.py`**
  - `test_activate_zsh_and_bash_subshell_prompt_env_and_deactivate`: runs `activate_venv(..., shell="zsh", command="...")` and `shell="bash"`, verifying `AGENTIC_VENV==name`, `which <vendor>` points to `<venv_dir>/bin/<vendor>`, and `deactivate` exits `0`.
  - `test_activate_survives_user_rc_overwriting_path` (Review Focus #1): creates fake `HOME` with `.zshrc` / `.bashrc` containing `export PATH="/usr/bin:/bin"`, runs `activate_venv` WITHOUT `AGENTIC_VENV_NO_USER_RC`, and proves `which <vendor>` still resolves to `<venv_dir>/bin/<vendor>`!
  - `test_shim_exec_prevents_infinite_recursion_and_syncs_turns` (Review Focus #2): puts `<venv_dir>/bin` at front of `PATH` and a fake host `claude` binary in a mock host bin dir; invokes `<venv_dir>/bin/claude -p "hello"` inside `activate_venv`, verifying fake host `claude` runs once (no recursion), writes a turn to `CLAUDE_CONFIG_DIR` JSONL, and `synced_turn_count` updates in `venv.json` immediately! Also tests missing host binary -> `ExitCode.PREFLIGHT_BLOCKED` (`2`).
  - `test_activate_blocks_nested_activation_by_default`: with `AGENTIC_VENV=outer` set, `activate_venv` raises `ExitCode.PREFLIGHT_BLOCKED` (`2`) unless `allow_nested=True`.
  - `test_run_ephemeral_from_avenv_and_dir_leaves_zero_list_and_zero_workdir_changes` (Review Focus #5): builds a `.avenv` containing dirty git patches + rules + turns; runs `run_ephemeral(source=str(avenv), vendor="codex", workdir=clean_repo, runner_fn=...)`; asserts `store.list_venvs() == []`, `clean_repo` has zero dirty/untracked files (git patches NOT applied without `--clone-into`), and `/tmp/av-ephemeral-*` is cleaned up on exit!
  - `test_run_ephemeral_rejects_positional_persisted_venv_but_allows_from_clone` (Review Focus #4): creates persisted venv `my-env`; asserts `run_ephemeral(source="my-env", store=store)` raises `ExitCode.PREFLIGHT_BLOCKED` (`2`) mentioning `activate my-env`, while `run_ephemeral(from_ref="my-env", store=store, runner_fn=...)` succeeds without mutating `my-env`'s `synced_turn_count` or adding to `store.list_venvs()`.
- [ ] **Step 2: Run pytest on `tests/test_activate_and_ephemeral_run.py` to confirm failure**
- [ ] **Step 3: Implement `src/agentic_venv/shell_activate.py`**
- [ ] **Step 4: Run `tests/test_activate_and_ephemeral_run.py` and verify 100% pass**
- [ ] **Step 5: Commit Task 2**

---

### Task 3: Unified CLI (`create --from`, `activate`, Ephemeral `run`, `_shim-exec`), Matrix Tests, & Docs

**Files:**
- Modify: `src/agentic_venv/cli.py`
- Modify: `tests/test_cli_and_circular_matrix.py`
- Modify: `README.md`

**Interfaces:**
- Consumes: `activate_venv`, `run_ephemeral`, `shim_exec_vendor` from `agentic_venv.shell_activate`; `import_avenv`, `switch_venv` from `agentic_venv.onboard`; `VenvStore`
- Produces in `src/agentic_venv/cli.py`:
  - `agentic-venv create <name> [--vendor <v>] [--from <snap.avenv | venv | dir>] ...` (auto-dispatches `.avenv` -> `import_avenv`, persisted venv name -> `switch_venv`, directory -> `store.create_venv(..., from_dir=...)`; keeps `--from-file`, `--from-dir`, and `import` working).
  - `agentic-venv activate <name> [--shell <sh>] [-c/--command <cmd>] [--strict-isolation] [--no-cd] [--allow-nested]`
  - `agentic-venv run [source] [--from <src>] [--vendor|--to <v>] [-p/--workdir <dir>] [--scope ...] [--include-user ...] [--parts ...] [--headless <prompt>] [--strict-isolation] [--on-unmapped ask|skip|fail] [--install-missing ask|auto|skip] [--clone-into <dir>] [-- <extra_args>]`
  - Hidden `agentic-venv _shim-exec <venv_dir> <vendor> [args...]` (bypasses `argparse` flag eating on `args...` by intercepting `argv_list[0] == "_shim-exec"` at the start of `main()` so arbitrary vendor flags like `-p`, `--help`, `--model`, `--resume` pass through untouched!).

- [ ] **Step 1: Update & expand CLI tests in `tests/test_cli_and_circular_matrix.py`**
  - Test `create <name> --from <snap.avenv>` (both with explicit `--vendor` and defaulting `--vendor` to `manifest.source_vendor`), `create <name> --from <other-venv> --vendor <v>`, and `create <name> --from <dir> --vendor <v>`.
  - Test `activate <name> -c "<vendor> ..."` end-to-end via CLI `main()`.
  - Test ephemeral `run <snap.avenv> --vendor <v> --headless "..."` and `run --vendor <v> --from-dir <dir> --headless "..."` via CLI `main()`, asserting `list` has zero ephemeral entries and `<workdir>` has zero added files.
  - Test `run <persisted-name>` returns exit code `2` with guidance to use `activate <persisted-name>`.
  - Update any existing CLI test in `tests/test_cli_and_circular_matrix.py` that used the old persisted `run <venv-name>` syntax.
- [ ] **Step 2: Run pytest on `tests/test_cli_and_circular_matrix.py` to confirm new tests fail**
- [ ] **Step 3: Implement CLI changes in `src/agentic_venv/cli.py` and update `README.md` (architecture diagram, Quickstart `create` + `activate` + ephemeral `run`, vendor zero-disk isolation table, CLI reference table)**
- [ ] **Step 4: Run full test suite (`.venv/bin/pytest -q`) and verify 100% pass**
- [ ] **Step 5: Commit Task 3**
