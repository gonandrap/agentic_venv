# Release Workflow (`/shipit`), Zero-Trace Installer (`install.sh`), & CLI Auto-Updater Design Spec

**Date:** 2026-12-15
**Status:** Partner-approved (Public GitHub repository `https://github.com/gonandrap/agentic_venv`)

## 1. Intent & Goals

Before day-to-day adoption of `agentic-venv`, establish three release & distribution capabilities modeled on `gonandrap/agentic_os`:
1. **Release Workflow & `/shipit` Skill:**
   - GitHub Actions CI workflow (`.github/workflows/ci.yml`) validating PRs and `main` pushes.
   - `scripts/shipit.sh` script that cuts `release/agentic-venv-X.Y.Z` from already-merged `origin/main` inside a throwaway `git worktree` (`main` is never modified), bumps both `pyproject.toml` and `src/agentic_venv/__init__.py` to `X.Y.Z`, creates annotated tag `agentic-venv-X.Y.Z`, pushes branch + tag to `origin`, and publishes a GitHub Release with first-parent changelog notes.
   - Cross-vendor `/shipit` skill (`.agents/skills/shipit/SKILL.md` for `agy`/`codex` and `.claude/skills/shipit/SKILL.md` for `claude`) guiding agents through CI verification, `--dry-run` preview, and `scripts/shipit.sh` execution without re-running local test suites.
2. **Zero-Trace Host One-Liner Installer (`install.sh`):**
   - Public `curl | bash` installer:
     `curl -fsSL https://raw.githubusercontent.com/gonandrap/agentic_venv/main/install.sh | bash`
   - Resolves the newest `agentic-venv-X.Y.Z` release tag from `origin`, shallow-clones (`--depth 1 --branch <tag>`) into an ephemeral `mktemp -d` directory removed unconditionally by `trap ... EXIT`, and installs a compiled wheel (never editable) via `uv tool install`, `pipx install`, or an isolated venv under `~/.local/share/agentic-venv/venv` symlinked into `~/.local/bin/agentic-venv`. Leaves zero downloaded source files on disk.
3. **CLI Automatic Version Check & Self-Update (`src/agentic_venv/updater.py` + `src/agentic_venv/cli.py`):**
   - On interactive TTY commands (excluding `_shim-exec`, `--json`, `--version`, `-h`/`--help`, or when `AGENTIC_VENV_NO_UPDATE_CHECK` is truthy), checks GitHub (`api.github.com/repos/gonandrap/agentic_venv/releases/latest` with `git ls-remote` fallback, 1.5s timeout, 1h TTL cache + 24h snooze on decline).
   - When a newer `agentic-venv-X.Y.Z` release exists, prompts `A new version of agentic-venv is available: <cur> -> <latest>. Update now? [Y/n]: ` on `stderr`; if accepted, downloads `install.sh` from `refs/tags/agentic-venv-<latest>` into a mode-`0700` temp file (deleted in `finally:`), runs the zero-trace upgrade, and continues/re-execs cleanly. Also exposes explicit `agentic-venv update [--check] [--yes] [--tag <tag>]`.

## 2. Constraints & Anti-Goals

- Python `>=3.12` stdlib only for updater (`urllib.request`, `json`, `subprocess`, `tempfile`); zero new third-party dependencies.
- `main` branch `pyproject.toml` / `__version__` is never committed to during `shipit.sh`; version bump commits live strictly on `release/agentic-venv-X.Y.Z`.
- `install.sh` and self-update MUST remove all temporary source/script files on both normal exit and signals (`EXIT INT TERM`), and MUST NOT touch `~/.agentic-venv/envs/` or host vendor configs (`~/.claude`, `~/.codex`, `~/.gemini`).
- Offline / firewalled environments, rate-limited GitHub responses, non-TTY pipes, `--json` invocations, and `_shim-exec` activated-shell calls MUST never block, fail, or pollute `stdout` due to update checks.
