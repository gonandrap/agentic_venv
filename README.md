# `agentic-venv` — Conda-Style Virtual Environments, Ephemeral `run`, & Lossless Cross-Vendor Snapshots for Coding Agents

`agentic-venv` brings **Conda (`create` + `activate`) and `uvx` (ephemeral `run`) semantics** to agentic coding harnesses across **Anthropic Claude Code (`claude`)**, **OpenAI Codex CLI (`codex`)**, and **Google Antigravity (`agy`)**. It unifies zero-disk isolated environment management, static harness packaging, and stateful cross-vendor session/worktree migration (replacing `port-session`) into a single CLI and deterministic `.avenv` archive format.

---

## Why `agentic-venv`?

1. **True 0% Repo & User-Config Disk Change (`activate` & `run`):**
   - **`create` + `activate` (Persisted Venv, like `conda create` + `conda activate`):** Creates `~/.agentic-venv/envs/<name>` and spawns an interactive subshell `(<name>) $` with recursion-safe `PATH` shims (`claude`, `codex`, or `agy`) and a `deactivate` shell function (`zsh`, `bash`, POSIX `sh`). **Zero** files are copied into your project directory, `<workdir>/.git/info/exclude` is untouched, and `~/.claude`, `~/.codex`, and `~/.gemini/config` are never mutated while real OS `$HOME` (`git`, `ssh`, `gh`, `gcloud`, `uv`, macOS Keychain) stays intact.
   - **`run` (Ephemeral Venv, like `uvx` / `docker run --rm`):** Materializes a one-shot temporary venv under `/tmp/av-ephemeral-*`, launches the vendor CLI (interactively or `--headless`), and deletes it on exit — leaving **zero** persisted venvs in `agentic-venv list` and **zero** mutations in `<workdir>`.
2. **Orthogonal Two-Plane `.avenv` Snapshots (`harness | content | both`):**
   - **`harness` plane:** `rules`, `skills` (with embedded multi-file scripts/assets), `agents` (subagents), `plugins`, `hooks`, `mcp`, `permissions`, `project_memory` — exportable even on **sessionless repos** (`export harness`).
   - **`content` plane:** `transcript` (canonical `SessionIR` turns & `1:1` tool pairs), `tasks`, `session_memory`, and `worktree` (`origin` URL, `git bundle` of unpushed commits, binary `staged.patch` + `unstaged.patch`, and `.env*`-scrubbed `untracked.tar`).
3. **Unified `--from` Onboarding & Cross-Machine Reproduction:** `agentic-venv create <name> --from <snap.avenv | venv | dir>` automatically dispatches `.avenv` archives (inferring `--vendor` from `manifest.source_vendor` when omitted), existing persisted venvs (same-machine vendor switch), or project directories. Passing `--clone-into <dir>` clones `origin` (or unpacks `unpushed.bundle`), replays uncommitted edits with `git status --porcelain=v2` verification, checks required binaries/env vars, and resolves unmappable vendor features (`--on-unmapped ask|skip|fail`).
4. **Lossless Circular Multi-Hop & Return-to-Origin (`claude -> agy -> codex -> claude`):** Every venv and `.avenv` retains canonical unwrapped `ir/harness_ir.json` + cumulative `ir/content_ir.json`. Vendor-proprietary capabilities (e.g., a WebSocket `ws://` MCP or `Notification` hook marked `inactive` during an `agy`/`codex` stint) survive intact and re-materialize automatically when returning to `claude` or layering a delta via `agentic-venv apply`.

---

## Architecture Overview

```mermaid
flowchart LR
    subgraph EnvStore["~/.agentic-venv/envs/&lt;name&gt; (0700)"]
        META["venv.json (lineage, pinned_session_id, inactive_items)"]
        SHIM["bin/&lt;vendor&gt; + deactivate (recursion-safe PATH shim)"]
        HIR["ir/harness_ir.json + embedded_files/"]
        CIR["ir/content_ir.json (cumulative IRTurn[])"]
        VHOME["vendor_home/{claude,claude-plugin,codex,agy-settings.json}"]
        STAGE["workspace_staging/overlay (zero-disk --add-dir staging)"]
    end

    subgraph Ephemeral["/tmp/av-ephemeral-* (0700, auto-deleted)"]
        ERUN["Ephemeral VenvStore (run: 0% disk &amp; 0 persisted state)"]
    end

    subgraph Archive["Deterministic .avenv (PAX tar.gz + SHA-256)"]
        MAN["manifest.json (mode, parts, req_bins, req_envs)"]
        AH["harness/{harness_ir.json, files/**}"]
        AC["content/{content_ir.json, blobs/*, git/*}"]
    end

    subgraph Vendors["Zero-Disk Target Runtimes (Real $HOME &amp; Workdir Untouched)"]
        CL["claude (CLAUDE_CONFIG_DIR + --plugin-dir + --add-dir)"]
        CX["codex --no-daemon (CODEX_HOME rules/skills/hooks)"]
        AG["agy (--settings + --add-dir overlay/.agents + capsule.md)"]
    end

    EnvStore <-->|"create --from / export / import / switch / apply"| Archive
    Archive -->|"run &lt;snap.avenv&gt; (skip_git_unpack by default)"| Ephemeral
    EnvStore -->|"activate (&lt;name&gt;) $ -> _shim-exec -> sync"| Vendors
    Ephemeral -->|"one-shot launch + rm -rf"| Vendors
```

---

## Installation & Quickstart

### Zero-Trace Host Install (Recommended)

Requires `git` plus `uv`, `pipx`, or **Python `>= 3.12`**:

```bash
curl -fsSL https://raw.githubusercontent.com/gonandrap/agentic_venv/main/install.sh | bash
```

Resolves the newest `agentic-venv-X.Y.Z` release tag, shallow-clones into a `0700` temporary directory deleted unconditionally on exit, and installs a non-editable wheel into `~/.local/bin/agentic-venv` (via `uv tool`, `pipx`, or `~/.local/share/agentic-venv/venv`) — leaving zero source files on disk and never touching `~/.agentic-venv` or host vendor configs.

- **Self-Update & Auto-Check:** Interactive TTY invocations check for newer releases once per hour (24-hour snooze on decline; set `AGENTIC_VENV_NO_UPDATE_CHECK=1` to disable) and offer a one-keystroke upgrade on `stderr`, or run `agentic-venv update [--check] [--tag <ver>] [-y]` explicitly.

### Local Development Checkout

Requires **Python `>= 3.12`** and `git` (`pydantic>=2.0`, `tomlkit>=0.12`, `pyyaml>=6.0`).

```bash
uv venv .venv --python 3.12
uv pip install --python .venv/bin/python -e ".[dev]"
```

### 1. Conda-Style Persisted Venv Workflow (`create` + `activate`)

```bash
# Create a persisted venv from project rules + selective user skills/MCPs (0% repo/user disk change)
agentic-venv create cl-feat --from . --vendor claude --scope both --include-user skills,mcp

# Enter an isolated Conda-style subshell: (cl-feat) $
agentic-venv activate cl-feat
# Inside (cl-feat) $: run git, pytest, and `claude` naturally — turns/memories/skills sync after every invocation!
#   (cl-feat) $ claude
#   (cl-feat) $ claude -p "Run pytest and summarize failures"
#   (cl-feat) $ agentic-venv deactivate   # or bare `deactivate`

# Or run a single command inside the activated subshell for scripts/CI
agentic-venv activate cl-feat -c 'claude -p "Verify edge cases"'

# Inspect persisted venvs, host-global leak transparency, and CLI health
agentic-venv list
agentic-venv inspect cl-feat
agentic-venv doctor --workdir .
```

### 2. `uvx`-Style Ephemeral Execution (`run`)

```bash
# Run a .avenv snapshot ephemerally in another vendor without persisting a venv or touching repo git files
agentic-venv run team-harness.avenv --vendor codex -p . --headless "Audit auth middleware"

# Run a one-shot clean-room or directory-seeded session with extra vendor flags after `--`
agentic-venv run --from . --vendor agy --headless "Summarize module boundaries" -- --verbose

# Throwaway fork of an existing persisted venv (persisted `cl-feat` is never mutated; bare `run cl-feat` fails closed with Exit 2)
agentic-venv run --from cl-feat --vendor codex --headless "Try alternative refactor"
```

### 3. Granular `harness | content | both` Export & Semantic Diff

```bash
# Sessionless static harness export (works with ZERO sessions!)
agentic-venv export harness --from-vendor claude --from-dir . --scope both --include-user skills,mcp -o team-harness.avenv

# Full session + harness + dirty git worktree snapshot from a managed venv
agentic-venv export session cl-feat -o checkpoint.avenv

# Content-only delta (transcript, tasks, session_memory, worktree)
agentic-venv export content cl-feat -o delta.avenv

# Semantic two-plane diff between any two `.avenv` archives or managed venvs
agentic-venv diff team-harness.avenv checkpoint.avenv
```

### 4. Mid-Flight Vendor Switch, Cross-Machine Clone, & Return-to-Origin `apply`

```bash
# Unified `create --from <venv>` (or `switch`): carries transcript, harness, and lineage to another vendor
agentic-venv create agy-stint --from cl-feat --vendor agy --new-worktree --yes

# Cross-machine reproduction (`create --from <file.avenv>` defaults `--vendor` to archive source vendor if omitted)
agentic-venv create cx-remote --from checkpoint.avenv --vendor codex --clone-into ~/work/repo-cx --on-unmapped skip --yes

# Layer work completed in another vendor back into your original venv (preserving original harness + .env* secrets!)
agentic-venv apply delta.avenv --into cl-feat

# Instantly revert an `apply` checkpoint (restores pre-apply git HEAD, dirty patches, .env*, and session state)
agentic-venv rollback cl-feat --yes
```

### 5. Opt-In Static Graduation (`promote` / `unpromote`)

```bash
# Preview or statically export rules/skills/MCPs/hooks into a repo or ~/.claude | ~/.codex | ~/.gemini/config (no monitoring hooks)
agentic-venv promote team-harness.avenv --to codex --target-dir ./my-repo --dry-run
agentic-venv promote cl-feat --to agy --scope user --parts rules,skills,mcp --yes

# Cleanly revert any promotion via its recorded journal ID
agentic-venv unpromote av-4f2a --yes
```

---

## Zero-Disk Vendor Isolation & Security Guarantees

| Vendor | 100% Zero-Disk Runtime Mechanism (`<workdir>` & `.git/info/exclude` Untouched) | Auth & Host-Global Handling |
| :--- | :--- | :--- |
| **Claude Code (`claude`)** | `CLAUDE_CONFIG_DIR=<venv>/vendor_home/claude` + unpacked `--plugin-dir <venv>/vendor_home/claude-plugin` (skills/subagents) + `--add-dir <venv>/workspace_staging/overlay` (`CLAUDE_CODE_ADDITIONAL_DIRECTORIES_CLAUDE_MD=1` for rules) + `--settings` / `--mcp-config` / `--append-system-prompt-file`. | Bridges read-only `oauthAccount` + trust flags and symlinks `.credentials.json` (plus macOS Keychain JSONL-path resume bridge) without copying user `mcpServers`. |
| **Codex CLI (`codex`)** | `CODEX_HOME=<venv>/vendor_home/codex` holds all compiled `AGENTS.md`, `skills/<name>/SKILL.md`, Starlark `rules/*.rules`, `hooks.json`, and `config.toml`; interactive launches pass `--no-daemon`. | Symlinks `0600` `auth.json` (never exported into `.avenv`); masks unrequested `~/.agents/skills/*` via `[[skills.config]] enabled = false`. |
| **Antigravity (`agy`)** | `--settings <venv>/vendor_home/agy-settings.json` + `--add-dir <venv>/workspace_staging/overlay` (loads `.agents/{agents,skills,plugins,rules,hooks.json}` and `.agentic_venv/capsule.md` directly from staging). | Zero writes to `~/.gemini/config` (11 protected paths enforced); `doctor`/`inspect`/`activate`/`run` surface `~/.gemini/*` globals and `--strict-isolation` fails closed (`Exit 2`). |

- **Zero Secret Leakage in `.avenv` Archives:** Bridged credential files (`auth.json`, `.credentials.json`, `.claude.json`, `oauth_creds.json`) are hard-blocked from archives; `.env*` files are converted to `<SET_ME>` key templates while `${ENV_VAR}` symbolic references remain intact; archives validate PAX path safety and deterministic SHA-256 digests before extraction.

---

## Unified CLI Reference & Exit Codes

| Command | Summary |
| :--- | :--- |
| `create <name> [--from <src>] [--vendor <v>]` | Create persisted venv from `.avenv` archive, existing venv, directory, or clean scope (`--scope`, `--include-user`, `--parts`, `--clone-into`, `--new-worktree`, `--on-unmapped`, `--install-missing`, `-p`, `-y`). |
| `activate <name>` | Spawn Conda-style isolated subshell `(<name>) $` with `<venv>/bin/<vendor>` shim and `deactivate` (`--shell`, `-c/--command`, `--strict-isolation`, `--no-cd`, `--allow-nested`). |
| `run [source] [--from <src>] [--vendor <v>]` | Execute `uvx`-style one-shot ephemeral venv in `/tmp` (`-p/--workdir`, `--from-dir`, `--scope`, `--include-user`, `--parts`, `--headless`, `--strict-isolation`, `--clone-into`, `-- <extra_args>`). Bare `run <persisted-venv>` fails closed (`Exit 2`). |
| `export [session\|harness\|content]` | Package managed venv or direct `--from-dir`/`--from-vendor` into `.avenv` (`--scope`, `--include-user`, `--include`). |
| `import <file.avenv> --name <n> --to <v>` | Explicit `.avenv` onboarding alias (`--clone-into`, `--new-worktree`, `--on-unmapped`, `--install-missing`). |
| `switch <src-venv> --to <v> --name <n>` | Sync live venv, export snapshot, and import into target vendor (`--new-worktree` default; `--no-copy-env-secrets`). |
| `apply <delta.avenv> --into <venv>` | Journaled checkpoint advance onto existing venv (`--include` defaults to `content`; fails closed on divergence unless `--force`). |
| `diff <a.avenv\|venvA> <b.avenv\|venvB>` | Semantic two-plane diff across rules, skills, agents, plugins, hooks, MCPs, permissions, memories, tasks, turns, and git patches. |
| `promote` / `unpromote` | Statically graduate selected `--parts` to `--scope user` or `--target-dir <dir>` with fenced blocks and reversible undo journals. |
| `list` / `inspect` / `destroy` / `doctor` | Enumerate/inspect persisted venvs & `.avenv` files, destroy venvs (`--keep-worktree`), and verify CLI/SQLite/host-global health. |
| `update [--check] [--tag <ver>] [-y]` | Check for newer `agentic-venv-X.Y.Z` releases (`--check [--json]`) or run a zero-trace self-update via tag-pinned `install.sh` (`--force`, `--bin-dir`). |
| `adopt` / `port` / `history` / `rollback` | Best-effort `adopt` of unwrapped native sessions (with explicit degradation warning), plus full backward-compatible `port` / `history` / `rollback`. |

**Exit Codes:** `0` Success · `1` Internal/OS error · `2` Preflight / validation / unmapped / strict-isolation block (zero destructive mutations) · `3` Atomic auto-rollback.

---

## Releasing (`/shipit`)

Releases are cut from already-merged `origin/main` via [`scripts/shipit.sh`](scripts/shipit.sh) (or the cross-vendor `/shipit` skill in `.agents/skills/shipit/` and `.claude/skills/shipit/`):

```bash
# Preview target version, branch, tag, and first-parent changelog without mutating anything
scripts/shipit.sh --dry-run patch

# Cut release/agentic-venv-X.Y.Z + annotated tag agentic-venv-X.Y.Z in a throwaway worktree (main is never modified)
scripts/shipit.sh [patch|minor|major|X.Y.Z] [--base <40-char-sha>]
```

---

## Development & Hermetic Offline Test Suite

```bash
.venv/bin/pytest -q
```

See [`docs/superpowers/specs/2026-12-13-conda-activate-ephemeral-run-design.md`](docs/superpowers/specs/2026-12-13-conda-activate-ephemeral-run-design.md) and [`docs/superpowers/specs/2026-12-12-agentic-venv-design.md`](docs/superpowers/specs/2026-12-12-agentic-venv-design.md) for the complete architecture specifications and [`docs/specs/`](docs/specs/) + [`docs/research/`](docs/research/) for vendor storage and translator internals.
