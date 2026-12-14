# `agentic-venv` Conda `activate` + Ephemeral `run` Design Spec (Option 1)

**Date:** 2026-12-13
**Status:** Partner-approved (Option 1)

## 1. Intent & Why

Users found the previous `run` / `import` / `create` / `promote` split confusing and potentially invasive:
- `run` sounded like one-shot execution while acting on persisted venvs and mounting temporary files into the working directory.
- Having separate `create`, `import`, and `promote` commands obscured which actions persisted a venv, which ran ephemerally, and which modified files on the host disk.

This design adopts **Option 1 (Conda + `uvx` Model)**:
1. **`create` + `activate` (Persisted Venv, 0% Repo/User Disk Change — like `conda create` + `conda activate`):**
   - `create <name> [--from <snap.avenv | venv | dir>] --vendor <v>` creates a persisted venv under `~/.agentic-venv/envs/<name>` (listed in `agentic-venv list`).
   - `activate <name>` spawns an interactive subshell `(<name>) $` with `PATH` shims for the venv's vendor CLI (`claude`, `codex`, or `agy`) and a `deactivate` shell function. Zero files are written into the project directory or `~/.claude` / `~/.codex` / `~/.gemini`. Typing `<vendor>` inside the subshell runs against the isolated venv and syncs session turns/memories/skills back into `<name>`.
2. **`run` (Ephemeral Venv, 0% Repo/User Disk Change, Never Persisted — like `uvx` / `docker run --rm`):**
   - `run [snap.avenv | dir] [--from <snap.avenv | venv | dir>] --vendor <v>` builds a temporary venv in `/tmp` (`av-ephemeral-*`), launches the vendor CLI directly (interactively or `--headless "<prompt>"`), and deletes the temporary venv on exit. Never touches `~/.agentic-venv/envs/` and never appears in `agentic-venv list`.
3. **`promote` / `unpromote` (Opt-In Static File Export Only, No Monitoring Hooks):**
   - Retained strictly for explicit one-time static graduation of rules/skills/MCPs/hooks to a repository or user config (`unpromote` reverts via journal). No background session-monitoring hooks are injected into host configs.

## 2. Goals, Non-Goals, & Anti-Goals

- **Goals:**
  - **True 0% `<workdir>` Disk Change** before, *during*, and after `activate` and `run` across `claude`, `codex`, and `agy` (no files copied into `<workdir>`, no `<workdir>/.git/info/exclude` mutations).
  - Authentic Conda-style `activate <name>` subshell (`zsh`, `bash`, POSIX `sh`) with `(<name>) ` prompt prefix, `deactivate` shell function, `AGENTIC_VENV` / `AGENTIC_VENV_DIR` env vars, and recursion-safe `<venv_dir>/bin/<vendor>` shim.
  - Ephemeral `run` (`uvx` semantics) leaving zero persisted state in `~/.agentic-venv/envs/` and zero mutations in `<workdir>`.
  - Unified `create <name> --from <source>` accepting `.avenv` archives, existing venv names, or directories (while keeping `import`, `--from-file`, and `--from-dir` working as backward-compatible aliases).
- **Non-Goals:**
  - Host-installed `SessionStart`/`Stop` monitoring hooks (rejected in favor of Option 1).
  - Modifying parent-shell environment without spawning a child shell (standard CLI binaries cannot mutate parent process env without `eval`/shell integration; spawning a child shell matches `poetry shell` / `pipenv shell` / subshell `conda` cleanly with zero `~/.zshrc` installation required).
- **Anti-Goals:**
  - Silent data loss if a user runs `agentic-venv run <persisted-venv-name>` expecting persistence: bare persisted venv names passed positionally to `run` MUST fail closed (`ExitCode.PREFLIGHT_BLOCKED` = `2`) with a hint to use `activate <name>` or `run --from <name>`.
  - Overwriting or dirtying `<workdir>` git files during ephemeral `run <snap.avenv>` unless `--clone-into <dir>` is explicitly supplied.

## 3. Approaches Considered

1. **Option 1 (Selected — Conda + `uvx` Model):** Ephemeral zero-disk `run`, persisted zero-disk `create` + subshell `activate`, and static-only `promote`. Selected for minimum host invasiveness and lowest cognitive load.
2. **Option 2 (Full 3-Tier Ladder with Hook-Monitored `import`):** Replaced `promote` with host-mutating `import` + `SessionStart`/`Stop` tracking hooks. Rejected due to host config invasiveness, Codex `~/.codex/config.toml` project-trust mutation requirements, and `agy` hook confinement constraints.
3. **Option 3 (Subshell-Free Wrapper `activate`):** `activate` launched vendor TUI directly without a shell. Rejected because exiting the TUI to run git/tests drops out of the active venv, breaking Conda expectations.

## 4. Technical Architecture

### 4.1 Zero-Disk Runtime Compilation & Invocation (`src/agentic_venv/venv_store.py`)
`VenvStore.run_venv` MUST NOT call `mount_overlay` or `unmount_overlay` on `meta.workdir_realpath` and MUST NOT touch `<workdir>/.git/info/exclude`:
- **Claude Code (`claude 2.1.346`):**
  - `_compile_venv_runtime` compiles skills and subagents into both `<venv_dir>/vendor_home/claude/{skills,agents}` AND an unpacked session plugin `<venv_dir>/vendor_home/claude-plugin/` (`.claude-plugin/plugin.json` `{"name": "av"}`, `skills/`, `agents/`).
  - Passes `--plugin-dir <claude_plugin_dir>` (when skills or subagents exist), `--add-dir <overlay_root>` (when `overlay_root` contains `CLAUDE.md` / rules), `--settings <claude_home>/settings.json`, `--mcp-config <claude_home>/mcp.json`, and `--append-system-prompt-file <claude_home>/system-prompt.md`.
  - Works identically under both `CLAUDE_CONFIG_DIR` isolation and the macOS Keychain `claude.ai` OAuth JSONL-path resume bridge.
- **Codex CLI (`codex 0.174.0`):**
  - `_compile_venv_runtime` places all compiled rules (`AGENTS.md`), skills (`skills/<name>/SKILL.md`), Starlark execpolicy rules (`rules/<id>.rules`), hooks (`hooks.json`), and MCP/profile configs inside `CODEX_HOME = <venv_dir>/vendor_home/codex`.
  - Any leftover files written to `build_wt` (`AGENTS.md`, `.agents/skills/*`, `.codex/rules/*`) are relocated into `CODEX_HOME` during compilation so `<workdir>` requires zero overlay files.
- **Antigravity (`agy 1.5.29`):**
  - Verified live: `agy --add-dir <venv_dir>/workspace_staging/overlay` discovers `.agents/` (`agents/`, `skills/`, `plugins/`, `rules/`, `hooks.json`) directly from `<overlay_root>`.
  - `run_venv` passes `--add-dir <overlay_root>` alongside `--settings <venv_dir>/vendor_home/agy-settings.json`.
  - When seeding foreign session turns without a native conversation ID, `capsule.md` remains at `<overlay_root>/.agentic_venv/capsule.md`, and the bootstrap prompt instructs `agy` to read `<overlay_root>/.agentic_venv/capsule.md` directly (stripping that exact prefix in `sync_from_live_venv`).

### 4.2 Conda-Style `activate` Subshell & Shim Architecture (`src/agentic_venv/shell_activate.py`)
- **Shim Directory (`<venv_dir>/bin/`):**
  - `0700` directory containing an executable POSIX shell script `<venv_dir>/bin/<meta.vendor>` (`0700`):
    ```sh
    #!/bin/sh
    exec "<sys.executable>" -m agentic_venv _shim-exec "<venv_dir>" "<vendor>" "$@"
    ```
  - `_shim-exec` (`shim_exec_vendor`) strips `<venv_dir>/bin` (both raw string and `realpath`) from `PATH`, locates the real host `<vendor>` executable via `shutil.which(vendor, path=clean_path)` (raising `ExitCode.PREFLIGHT_BLOCKED` `2` if missing), and calls `VenvStore.run_venv(venv_dir, extra_args=..., resolved_executable=real_bin, clean_path=clean_path)`.
  - Because `run_venv` runs `sync_from_live_venv(venv_dir)` immediately after each CLI invocation exits, transcripts, memories, and newly created skills are persisted after **every** command inside the activated shell, plus once more when the subshell itself exits.
- **Subshell Launch (`activate_venv`):**
  - Rejects missing venvs (`Exit 2`) and nested activation when `AGENTIC_VENV` is already set unless `--allow-nested` is passed (`Exit 2`).
  - Creates a temporary `0700` rc directory (`tempfile.mkdtemp(prefix="av-rc-")`) cleaned up in `finally:`:
    - **`zsh`:** Sets `ZDOTDIR=<rc_dir>` with `.zshenv` + `.zshrc` that restore `ZDOTDIR` to original `$ZDOTDIR`/`$HOME`, source user `~/.zshenv` and `~/.zshrc` (unless `AGENTIC_VENV_NO_USER_RC=1`), **then** prepend `<venv_dir>/bin` to `PATH`, export `AGENTIC_VENV=<name>` and `AGENTIC_VENV_DIR=<venv_dir>`, prefix `PROMPT="(<name>) ${PROMPT:-%# }"`, and define `deactivate() { exit 0; }`.
    - **`bash`:** Launches `bash --rcfile <rc_dir>/bashrc` sourcing `~/.bashrc` (unless `AGENTIC_VENV_NO_USER_RC=1`), **then** prepending `<venv_dir>/bin` to `PATH`, exporting `AGENTIC_VENV` / `AGENTIC_VENV_DIR`, setting `PS1="(<name>) ${PS1:-\\$ }"`, and defining `deactivate() { exit 0; }`.
    - **POSIX `sh` / other shells & `-c <command>` mode:** Prepends `<venv_dir>/bin` to `PATH`, exports `AGENTIC_VENV`, `AGENTIC_VENV_DIR`, `PS1`, and `ENV=<rc_dir>/shrc` (`deactivate() { exit 0; }`); when `-c / --command <cmd>` is supplied, runs `<shell> -c "<shim_setup>; <cmd>"` deterministically for scripts and CI tests.

### 4.3 Ephemeral `run` (`src/agentic_venv/shell_activate.py` + `src/agentic_venv/cli.py`)
- `agentic-venv run [source] [--from <src>] [--vendor|--to <v>] [-p <workdir>] [--headless <prompt>] [-- <extra_args>]`:
  - Positional `source` or `--from`:
    - Bare name matching an existing persisted venv in `store.envs_dir` **when passed positionally** -> fails closed (`Exit 2`) telling user to run `agentic-venv activate <name>` (or `agentic-venv run --from <name>` for an ephemeral throwaway copy).
    - `--from <persisted-venv>`: exports `<persisted-venv>` to a temp `.avenv` inside `temp_root` and imports into `temp_store` so the persisted venv is never mutated.
    - `<file.avenv>`: imports into `temp_store = VenvStore(home_dir=temp_root / "home")`. To uphold `0% disk change` on `workdir`, git `worktree` bundle/patches inside `<file.avenv>` are **only** unpacked onto disk if `--clone-into <new_dir>` was explicitly passed; otherwise `import_avenv(..., skip_git_unpack=True)` loads harness + session transcript against `workdir` without touching git files on disk!
    - `<dir>` or omitted: creates ephemeral venv in `temp_store` seeded from `<dir>` / `--scope` / `--include-user`.
  - Executes `temp_store.run_venv(...)` and `shutil.rmtree(temp_root, ignore_errors=True)` in `finally:`.
