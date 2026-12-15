# Release Workflow, Zero-Trace Installer, & CLI Auto-Updater Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add `scripts/shipit.sh` + `.github/workflows/ci.yml` + `/shipit` skill, zero-trace `install.sh` (`curl | bash`), and non-blocking GitHub version detection + interactive self-update in `agentic-venv`.

**Architecture:** `scripts/shipit.sh` cuts `release/agentic-venv-X.Y.Z` from merged `origin/main` in a throwaway `git worktree`, bumps both `pyproject.toml` and `src/agentic_venv/__init__.py`, tags `agentic-venv-X.Y.Z`, pushes branch + tag, and creates a GitHub Release. `install.sh` resolves the highest `agentic-venv-X.Y.Z` tag on `origin`, shallow-clones into `mktemp -d` (`trap rm -rf EXIT`), and installs only compiled binaries via `uv`/`pipx`/isolated venv. `src/agentic_venv/updater.py` performs a 1.5s-timeout cached GitHub release/tag check on interactive TTY runs (never on `_shim-exec` or `--json`), prompts on `stderr`, and executes tag-pinned `install.sh` zero-trace upgrades (plus explicit `agentic-venv update`).

**Tech Stack:** POSIX `bash`, GitHub Actions (`ubuntu-latest`, `uv`, Python `3.12`), Python `3.12` stdlib (`urllib.request`, `subprocess`, `tempfile`), `pytest>=8.0`.

**Spec:** `docs/superpowers/specs/2026-12-15-release-install-autoupdate-design.md`

## Global Constraints

- Python `>=3.12`; zero new third-party runtime dependencies beyond `pydantic>=2.0`, `tomlkit>=0.12`, `pyyaml>=6.0`.
- Release tags follow exact format `agentic-venv-X.Y.Z` and release branches follow `release/agentic-venv-X.Y.Z`; `main` is never committed to by `scripts/shipit.sh`.
- Both `pyproject.toml` (`version = "X.Y.Z"`) and `src/agentic_venv/__init__.py` (`__version__ = "X.Y.Z"`) MUST be bumped identically in the release commit so installed `agentic-venv --version` matches the tag.
- `install.sh` and self-update MUST leave zero downloaded source directories or temporary scripts behind (`trap ... EXIT`) and MUST NOT install editable (`-e`) links pointing into `/tmp`.
- Update checks MUST write prompts/messages strictly to `stderr` (never `stdout`), MUST skip `_shim-exec`, `--json`, `--version`, `-h`/`--help`, non-TTY invocations, and `AGENTIC_VENV_NO_UPDATE_CHECK=1`, and MUST swallow all network/HTTP/git timeouts silently.

## Review Focus

1. **Version desync between `pyproject.toml` and `src/agentic_venv/__init__.py` causing infinite update prompts:** `scripts/shipit.sh` MUST bump both files and verify `git diff --name-only` on the release commit touches both and nothing else (`resume_commit` checks both too). (Pinned in Task 1.)
2. **`curl ... | bash` stdin consumption & signal cleanup in `install.sh`:** Under `curl | bash`, stdin is the script stream (`install.sh` must never read stdin unintentionally) and `SRC` temp clone MUST be cleaned up even on clone/install failure (`trap cleanup EXIT`). (Pinned in Task 2.)
3. **Multi-digit semver comparison (`0.2.10` vs `0.2.9`):** Both `scripts/shipit.sh`, `install.sh`, and `src/agentic_venv/updater.py` MUST compare `(major, minor, patch)` numerically so `0.2.10 > 0.2.9` (not lexicographical string sort where `"0.2.9" > "0.2.10"`). (Pinned in Task 1, Task 2, & Task 3.)
4. **Update check polluting `--json` stdout, `_shim-exec` inside `activate`, or hanging offline:** `maybe_prompt_auto_update` MUST no-op immediately on `_shim-exec`, `--json`, `update`, non-TTY, or `AGENTIC_VENV_NO_UPDATE_CHECK=1`, enforce `<= 1.5s` HTTP timeout, and never raise on unreachable GitHub. (Pinned in Task 3.)
5. **Editable dev checkout clobbering during self-update:** `updater.py` detects editable installs (`direct_url.json` `dir_info.editable == true`) and skips auto-prompting on editable dev checkouts (while `agentic-venv update` warns clearly unless `--force` is passed). (Pinned in Task 3.)

---

### Task 1: Release Workflow (`scripts/shipit.sh`, `.github/workflows/ci.yml`, `/shipit` Skill, & `tests/test_shipit.py`)

**Files:**
- Create: `.github/workflows/ci.yml`
- Create: `scripts/shipit.sh`
- Create: `.agents/skills/shipit/SKILL.md`
- Create: `.claude/skills/shipit/SKILL.md`
- Test: `tests/test_shipit.py`

**Interfaces:**
- Consumes: `pyproject.toml` (`version = "..."`), `src/agentic_venv/__init__.py` (`__version__ = "..."`)
- Produces:
  - Executable `scripts/shipit.sh [--dry-run] [X.Y.Z|major|minor|patch] [--base <40-sha>]`
  - `.github/workflows/ci.yml` (`pull_request`, `push` on `main`, `workflow_dispatch` running `pytest -q` on Python `3.12`)
  - `.agents/skills/shipit/SKILL.md` and `.claude/skills/shipit/SKILL.md` (`name: shipit`, `description: Use when...` without workflow summary per `writing-skills` discovery guidelines)

- [ ] **Step 1: Write failing hermetic git tests in `tests/test_shipit.py`**
  - Set up a local bare `origin.git` + clone with `pyproject.toml` (`0.2.0`) and `src/agentic_venv/__init__.py` (`0.2.0`).
  - Test dirty tree rejection, `HEAD != origin/main` rejection, `v0.3.0` leading-`v` rejection, `--dry-run` zero mutation, explicit `0.2.0` initial cut, `patch` bump (`0.2.9` -> `0.2.10` numeric semver!), verifying `main` stays untouched while `origin` receives `release/agentic-venv-X.Y.Z` + annotated tag `agentic-venv-X.Y.Z` with BOTH `pyproject.toml` and `src/agentic_venv/__init__.py` bumped, `--base <40-sha>`, and `resume_commit` idempotency.
  - Also test `.agents/skills/shipit/SKILL.md` and `.claude/skills/shipit/SKILL.md` frontmatter validity (`name == "shipit"`, `description` starts with `"Use when"`).
- [ ] **Step 2: Run `pytest tests/test_shipit.py -q` to confirm RED failure**
- [ ] **Step 3: Implement `.github/workflows/ci.yml`, `scripts/shipit.sh` (`chmod 0755`), `.agents/skills/shipit/SKILL.md`, and `.claude/skills/shipit/SKILL.md`**
- [ ] **Step 4: Run `pytest tests/test_shipit.py -q` and verify 100% pass**
- [ ] **Step 5: Commit Task 1**

---

### Task 2: Zero-Trace Host One-Liner Installer (`install.sh` & `tests/test_install_script.py`)

**Files:**
- Create: `install.sh`
- Test: `tests/test_install_script.py`

**Interfaces:**
- Consumes: `agentic-venv-X.Y.Z` git tags on remote repo (`https://github.com/gonandrap/agentic_venv.git` by default, overridable via `--repo` / `AGENTIC_VENV_REPO`)
- Produces:
  - Executable `install.sh` supporting:
    `curl -fsSL https://raw.githubusercontent.com/gonandrap/agentic_venv/main/install.sh | bash`
    Flags: `--tag <agentic-venv-X.Y.Z|X.Y.Z>`, `--repo <url>`, `--bin-dir <dir>` (default `~/.local/bin`), `--prefix <dir>` (default `~/.local/share/agentic-venv`), `--method auto|uv|pipx|venv` (default `auto`), `--dry-run`, `-h|--help` (plus env vars `AGENTIC_VENV_TAG`, `AGENTIC_VENV_REPO`, `AGENTIC_VENV_BIN_DIR`, `AGENTIC_VENV_PREFIX`, `AGENTIC_VENV_INSTALL_METHOD`).
  - Resolves newest `agentic-venv-X.Y.Z` tag numerically (`0.2.10 > 0.2.9`), shallow-clones into `TMPDIR/agentic-venv-src.XXXXXX`, deletes `SRC` in `trap cleanup EXIT`, installs non-editable package into isolated tool env (`uv tool install --force` -> `pipx install --force` -> `python3 -m venv "$PREFIX/venv"` + `pip install --no-index/--find-links` or standard `pip install` + symlink `"$BIN_DIR/agentic-venv"`), verifies `AGENTIC_VENV_NO_UPDATE_CHECK=1 "$BIN_DIR/agentic-venv" --version`, and never creates `~/.agentic-venv` or leaves source files behind.

- [ ] **Step 1: Write failing tests in `tests/test_install_script.py`**
  - Test `--help` (including piped `cat install.sh | bash -s -- --help`), `--dry-run`, numeric tag resolution (`0.2.9` vs `0.2.10`), cleanup of `agentic-venv-src.*` when clone/install fails, and end-to-end offline local-wheel/venv install from a local bare git repo tagged `agentic-venv-0.2.10` (proving `"$BIN_DIR/agentic-venv" --version` outputs `agentic-venv 0.2.10`, zero `agentic-venv-src.*` dirs remain in `TMPDIR`, installed module `__file__` lives under `site-packages`, and `HOME/.agentic-venv` does not exist).
- [ ] **Step 2: Run `pytest tests/test_install_script.py -q` to confirm RED failure**
- [ ] **Step 3: Implement `install.sh` (`chmod 0755`)**
  - Note for offline hermetic testability: support optional `AGENTIC_VENV_PIP_ARGS` (e.g. `--no-build-isolation --no-deps` when installing into a pre-seeded venv in offline unit tests, empty in real runs!).
- [ ] **Step 4: Run `pytest tests/test_install_script.py -q` and verify 100% pass**
- [ ] **Step 5: Commit Task 2**

---

### Task 3: CLI Automatic Version Check, Interactive Self-Update, `update` Subcommand, & Docs

**Files:**
- Create: `src/agentic_venv/updater.py`
- Modify: `src/agentic_venv/cli.py`
- Modify: `README.md`
- Test: `tests/test_updater.py`

**Interfaces:**
- Consumes: `agentic_venv.__version__`, `install.sh` URL (`https://raw.githubusercontent.com/gonandrap/agentic_venv/refs/tags/agentic-venv-<ver>/install.sh`, overridable via `AGENTIC_VENV_REPO` / `AGENTIC_VENV_RELEASE_API_URL` / `AGENTIC_VENV_INSTALL_SCRIPT_URL` for hermetic testing)
- Produces:
  - `src/agentic_venv/updater.py`:
    - `parse_semver(ver_or_tag: str) -> tuple[int, int, int] | None`
    - `is_editable_install() -> bool`
    - `fetch_latest_remote_version(timeout_sec: float = 1.5) -> str | None` (queries GitHub `/releases/latest` JSON first, falls back to `git ls-remote --tags --refs`, swallows all errors)
    - `check_for_update(current_version: str = __version__, use_cache: bool = True, force_network: bool = False) -> str | None` (reads/writes `0600` `<agentic_venv_home>/cache/update_check.json` with `checked_at` 1h TTL and `declined_version` / `declined_at` 24h snooze)
    - `perform_self_update(target_version: str, bin_dir: Path | None = None, runner_fn: Callable[..., int] | None = None) -> int` (fetches tag-pinned `install.sh` into `0700` temp file, runs `bash <tmp_script> --tag agentic-venv-<target_version> [--bin-dir ...]`, cleans up temp script in `finally:`)
    - `maybe_prompt_auto_update(raw_args: list[str], stdin: Any = None, stderr: Any = None) -> None` (skips when `AGENTIC_VENV_NO_UPDATE_CHECK` truthy, `not raw_args`? Wait: even bare `agentic-venv` or subcommands can check if TTY, EXCEPT `_shim-exec`, `update`, `--json`, `-h`, `--help`, `--version`, non-TTY stdin/stderr, or `is_editable_install()`; prompts on `stderr`, runs `perform_self_update` on `y`/`yes`/empty, records snooze on `n`/`no`)
  - `src/agentic_venv/cli.py`:
    - Calls `maybe_prompt_auto_update(raw_args)` in `main()` right after `_shim-exec` fast-path!
    - Adds `agentic-venv update [--check] [--tag <ver>] [--yes / -y] [--force] [--json]` subcommand!
  - `README.md`:
    - Adds one-liner `curl -fsSL https://raw.githubusercontent.com/gonandrap/agentic_venv/main/install.sh | bash` at the top of Installation & Quickstart, documents `agentic-venv update` & `AGENTIC_VENV_NO_UPDATE_CHECK=1`, and documents `/shipit` (`scripts/shipit.sh`) under Release Workflow.

- [ ] **Step 1: Write failing tests in `tests/test_updater.py`**
  - Test `parse_semver` (`0.2.10 > 0.2.9`, `agentic-venv-1.0.0`, invalid strings -> `None`).
  - Test TTL cache & 24h decline snooze in `check_for_update`.
  - Test `maybe_prompt_auto_update` skips `_shim-exec`, `--json`, `--version`, `update`, non-TTY, `AGENTIC_VENV_NO_UPDATE_CHECK=1`, editable installs, and unreachable endpoints (zero crash, zero stdout output!).
  - Test interactive TTY prompt (`"y\n"` triggers `perform_self_update` and writes prompt to `stderr` only; `"n\n"` records 24h snooze and proceeds with command).
  - Test `agentic-venv update --check --json` and `agentic-venv update --yes` via `cli.main()`.
- [ ] **Step 2: Run `pytest tests/test_updater.py -q` to confirm RED failure**
- [ ] **Step 3: Implement `src/agentic_venv/updater.py`, wire `cli.py`, and update `README.md`**
- [ ] **Step 4: Run `pytest tests/test_updater.py -q` and full suite `pytest -q`**
- [ ] **Step 5: Commit Task 3**
