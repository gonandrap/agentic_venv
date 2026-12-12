# `agentic-venv` — Isolated Virtual Environments & Lossless Cross-Vendor Snapshots for Coding Agents

`agentic-venv` brings **Conda / Python `.venv` semantics** to agentic coding harnesses across **Anthropic Claude Code (`claude`)**, **OpenAI Codex CLI (`codex`)**, and **Google Antigravity (`agy`)**. It unifies Turn-0 isolated environment management, static harness packaging (superseding [`gonandrap/harness_exporter`](https://github.com/gonandrap/harness_exporter)), and stateful cross-vendor session/worktree migration (replacing `port-session`) into a single CLI and deterministic `.avenv` archive format.

---

## Why `agentic-venv`?

1. **Zero User-Config Pollution by Default:** Creating or running an `agentic-venv` isolates vendor runtime state (`CLAUDE_CONFIG_DIR`, `CODEX_HOME`, `agy --settings` + untracked workspace overlays) while preserving real OS `$HOME` so `git`, `ssh`, `gh`, `gcloud`, `uv`, and macOS Keychain keep working. `~/.claude`, `~/.codex`, and `~/.gemini/config` are never mutated unless you explicitly run `agentic-venv promote`.
2. **Orthogonal Two-Plane `.avenv` Snapshots (`harness | content | both`):**
   - **`harness` plane:** `rules`, `skills` (with embedded multi-file scripts/assets), `agents` (subagents), `plugins`, `hooks`, `mcp`, `permissions`, `project_memory` — exportable even on **sessionless repos** (`export harness`).
   - **`content` plane:** `transcript` (canonical `SessionIR` turns & `1:1` tool pairs), `tasks`, `session_memory`, and `worktree` (`origin` URL, `git bundle` of unpushed commits, binary `staged.patch` + `unstaged.patch`, and `.env*`-scrubbed `untracked.tar`).
3. **Cross-Machine Reproduction & Interactive Onboarding:** `agentic-venv import <bundle.avenv> --to <vendor> --clone-into <dir>` clones `origin` (or unpacks local `unpushed.bundle`), replays uncommitted edits with `git status --porcelain=v2` verification, checks required local binaries/env vars, and resolves unmappable vendor features (`--on-unmapped ask|skip|fail`).
4. **Lossless Circular Multi-Hop & Return-to-Origin (`claude -> agy -> codex -> claude`):** Every venv and `.avenv` retains canonical unwrapped `ir/harness_ir.json` + cumulative `ir/content_ir.json`. Vendor-proprietary capabilities (e.g., a WebSocket `ws://` MCP or `Notification` hook marked `inactive` during an `agy`/`codex` stint) survive intact and re-materialize automatically when returning to `claude` or layering a delta via `agentic-venv apply`.

---

## Architecture Overview

```mermaid
flowchart LR
    subgraph EnvStore["~/.agentic-venv/envs/&lt;name&gt; (0700)"]
        META["venv.json (lineage, pinned_session_id, inactive_items)"]
        HIR["ir/harness_ir.json + embedded_files/"]
        CIR["ir/content_ir.json (cumulative IRTurn[])"]
        VHOME["vendor_home/{claude,codex,agy-settings.json}"]
        STAGE["workspace_staging/overlay (dynamic mount)"]
    end

    subgraph Archive["Deterministic .avenv (USTAR tar.gz + SHA-256)"]
        MAN["manifest.json (mode, parts, req_bins, req_envs)"]
        AH["harness/{harness_ir.json, files/**}"]
        AC["content/{content_ir.json, blobs/*, git/*}"]
    end

    subgraph Vendors["Isolated Target Runtimes (Real $HOME Intact)"]
        CL["claude (CLAUDE_CONFIG_DIR + OAuth bridge)"]
        CX["codex --no-daemon (CODEX_HOME + skills mask)"]
        AG["agy --settings + .agents/ + capsule.md"]
    end

    EnvStore <-->|"export / import / switch / apply"| Archive
    EnvStore -->|"run (mount -> sync -> unmount)"| Vendors
```

---

## Installation & Quickstart

Requires **Python `>= 3.12`** and `git` (`pydantic>=2.0`, `tomlkit>=0.12`, `pyyaml>=6.0`).

```bash
uv venv .venv --python 3.12
uv pip install --python .venv/bin/python -e ".[dev]"
```

### 1. Conda-Style Isolated Venv Workflow

```bash
# Create a clean isolated venv (or seed from repo project rules + selective user skills/MCPs)
agentic-venv create cl-feat --vendor claude --workdir . --from-dir . --scope both --include-user skills,mcp

# Launch interactively (or run headless prompts / pass extra vendor flags after `--`)
agentic-venv run cl-feat
agentic-venv run cl-feat --headless "Run pytest and summarize failures"
agentic-venv run cl-feat --strict-isolation -- --verbose

# Inspect active venvs, host-global leak transparency, and CLI health
agentic-venv list
agentic-venv inspect cl-feat
agentic-venv doctor --workdir .
```

### 2. Granular `harness | content | both` Export & Semantic Diff

```bash
# Sessionless static harness export (superseding harness_exporter; works with ZERO sessions!)
agentic-venv export harness --from-vendor claude --from-dir . --scope both --include-user skills,mcp -o team-harness.avenv

# Full session + harness + dirty git worktree snapshot from a managed venv
agentic-venv export session cl-feat -o checkpoint.avenv

# Content-only delta (transcript, tasks, session_memory, worktree)
agentic-venv export content cl-feat -o delta.avenv

# Semantic two-plane diff between any two `.avenv` archives or managed venvs
agentic-venv diff team-harness.avenv checkpoint.avenv
```

### 3. Mid-Flight Vendor Switch, Cross-Machine Clone, & Return-to-Origin `apply`

```bash
# Same-machine switch into a dedicated dirty-cloned worktree (copies local 0600 .env* secrets by default)
agentic-venv switch cl-feat --to agy --name agy-stint --yes

# Cross-machine reproduction: clones origin (or embedded bundle), replays dirty patches, onboards env
agentic-venv import checkpoint.avenv --name cx-remote --to codex --clone-into ~/work/repo-cx --on-unmapped skip --yes

# Layer work completed in another vendor back into your original venv (preserving original harness + .env* secrets!)
agentic-venv apply delta.avenv --into cl-feat

# Instantly revert an `apply` checkpoint (restores pre-apply git HEAD, dirty patches, .env*, and session state)
agentic-venv rollback cl-feat --yes
```

### 4. Graduating Customizations (`promote` / `unpromote`)

```bash
# Preview or promote venv/.avenv customizations into a repo (for git commit) or ~/.claude | ~/.codex | ~/.gemini/config
agentic-venv promote team-harness.avenv --to codex --target-dir ./my-repo --dry-run
agentic-venv promote cl-feat --to agy --scope user --parts rules,skills,mcp --yes

# Cleanly revert any promotion via its recorded journal ID
agentic-venv unpromote av-4f2a --yes
```

---

## Vendor Isolation & Security Guarantees

| Vendor | Isolation Mechanism | Auth & Host-Global Handling |
| :--- | :--- | :--- |
| **Claude Code (`claude`)** | `CLAUDE_CONFIG_DIR=<venv>/vendor_home/claude`; `--bare` + explicit `--settings` / `--mcp-config` / `--append-system-prompt-file` when `--scope empty\|user`. | Seeds read-only `oauthAccount` + trust flags and symlinks `.credentials.json` without copying user `mcpServers`. |
| **Codex CLI (`codex`)** | `CODEX_HOME=<venv>/vendor_home/codex`; interactive launches pass `--no-daemon` to prevent global `~/.codex` daemon bleed. | Symlinks `0600` `auth.json` (never exported into `.avenv`); masks unrequested `~/.agents/skills/*` via `[[skills.config]] enabled = false`. |
| **Antigravity (`agy`)** | Ephemeral `0600` `--settings <venv>/vendor_home/agy-settings.json` + dynamically mounted `.agents/` & `.agentic_venv/capsule.md`. | Zero writes to `~/.gemini/config` (11 protected paths enforced); `doctor`/`inspect`/`run` surface `~/.gemini/*` globals and `--strict-isolation` fails closed (`Exit 2`). |

- **Zero Secret Leakage in `.avenv` Archives:** Bridged credential files (`auth.json`, `.credentials.json`, `.claude.json`, `oauth_creds.json`) are hard-blocked from archives; `.env*` files are converted to `<SET_ME>` key templates while `${ENV_VAR}` symbolic references remain intact; archives validate USTAR path safety and deterministic SHA-256 digests before extraction.

---

## Unified CLI Reference & Exit Codes

| Command | Summary |
| :--- | :--- |
| `create <name> --vendor <v>` | Create isolated venv (`--scope empty\|project\|user\|both`, `--include-user`, `--parts`, `--from-file`, `--new-worktree`, `-p`). |
| `run <name\|-p dir>` | Mount overlay, bridge auth, launch/resume isolated vendor CLI (`--headless`, `--strict-isolation`, `-- <args>`), sync new turns/skills/memories, unmount. |
| `export [session\|harness\|content]` | Package managed venv or direct `--from-dir`/`--from-vendor` into `.avenv` (`--scope`, `--include-user`, `--include`). |
| `import <file.avenv> --name <n> --to <v>` | Unpack `.avenv`, clone/replay git worktree (`--clone-into`, `--new-worktree`), run binary/env/capability onboarding (`--on-unmapped`, `--install-missing`). |
| `switch <src-venv> --to <v> --name <n>` | Sync live venv, export snapshot, and import into target vendor (`--new-worktree` default; `--no-copy-env-secrets`). |
| `apply <delta.avenv> --into <venv>` | Journaled checkpoint advance onto existing venv (`--include` defaults to `content`; fails closed on divergence unless `--force`). |
| `diff <a.avenv\|venvA> <b.avenv\|venvB>` | Semantic two-plane diff across rules, skills, agents, plugins, hooks, MCPs, permissions, memories, tasks, turns, and git patches. |
| `promote` / `unpromote` | Graduate selected `--parts` to `--scope user` or `--target-dir <dir>` with fenced blocks and reversible promotion journals. |
| `list` / `inspect` / `destroy` / `doctor` | Enumerate/inspect venvs & `.avenv` files, destroy venvs (`--keep-worktree`), and verify CLI/SQLite/host-global health. |
| `adopt` / `port` / `history` / `rollback` | Best-effort `adopt` of unwrapped native sessions (with explicit degradation warning), plus full backward-compatible `port` / `history` / `rollback`. |

**Exit Codes:** `0` Success · `1` Internal/OS error · `2` Preflight / validation / unmapped / strict-isolation block (zero destructive mutations) · `3` Atomic auto-rollback.

---

## Development & Hermetic Offline Test Suite

```bash
.venv/bin/pytest -q
```

See [`docs/superpowers/specs/2026-12-12-agentic-venv-design.md`](docs/superpowers/specs/2026-12-12-agentic-venv-design.md) for the complete architecture specification and [`docs/specs/`](docs/specs/) + [`docs/research/`](docs/research/) for vendor storage and translator internals.
