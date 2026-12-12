# `agentic-venv` Architecture & Product Design Specification

> **Date:** 2026-12-12  
> **Status:** Draft (Pending Builder Check & Partner Approval)  
> **Replaces:** `port-session` (in this repository) and supersedes [`gonandrap/harness_exporter`](https://github.com/gonandrap/harness_exporter)

---

## 1. Intent & Why

Developers working across **Claude Code (`claude`)**, **OpenAI Codex CLI (`codex`)**, and **Google Antigravity (`agy`)** hit three coupled problems today:

1. **Vendor Lock & Quota Exhaustion Mid-Flight:** When a vendor rate-limits or runs out of credits mid-task, continuing in another vendor loses active worktrees, uncommitted edits, agent memories, skills, hooks, MCP servers, or conversation history—and returning to the original vendor later drops proprietary capabilities that the interim vendor lacked.
2. **Global Config Pollution & Irreproducible Benchmarks:** Customizing `~/.claude`, `~/.codex`, or `~/.gemini` mutates machine-wide state, making it impossible to benchmark two harness configurations side-by-side cleanly or hand a teammate a deterministic setup.
3. **Split Tooling (`harness_exporter` vs `port_session`):** Static harness export (without a session) and stateful session migration (with transcripts, memories, and dirty worktrees) share 90% of the same vendor schemas, secret redaction, and translation logic, yet lived in separate tools.

**Vision:** `agentic-venv` brings **Conda / Python `.venv` semantics** to agentic coding harnesses. An `agentic-venv` is a self-contained, vendor-bound virtual environment (`claude` | `codex` | `agy`) created before starting work, isolated from user-level configs, and exportable/importable as versioned `.avenv` snapshots carrying **`harness`**, **`content`**, or **`both`** across directories, vendors, and machines.

---

## 2. Goals, Non-Goals, & Anti-Goals

### 2.1 Goals
1. **Replace `port-session` & Supersede `harness_exporter` in One CLI (`agentic-venv`):**
   - Replace package `port_session` with `agentic_venv` and CLI entrypoint `agentic-venv`.
   - Support both **sessionful** (`both` / `content`) and **sessionless** (`harness`-only) creation, export, import, diffing, and promotion across all 3 vendors (`claude <-> codex <-> agy`, all 6 directional pairs + same-vendor reproduction).
2. **Turn-0 Environment Isolation (Zero User-Config Pollution by Default):**
   - Creating or running an `agentic-venv` never mutates `~/.claude`, `~/.codex`, or `~/.gemini/config/plugins` unless the user explicitly runs `agentic-venv promote`.
   - Support granular source extraction scopes: `project`-only (from a specific `--from-dir`), `user`-only, or `project + selective user parts` (`--include-user rules,skills,agents,plugins,hooks,mcp,permissions,memory` or `all`).
3. **Orthogonal Two-Plane Snapshots (`--mode harness | content | both`):**
   - **`harness` plane:** `rules`, `skills` (with embedded support files), `agents` (subagents), `plugins`, `hooks`, `mcp`, `permissions`, `project_memory`.
   - **`content` plane:** `transcript` (canonical `SessionIR` turns + tool pairs), `tasks` (active checklists/plans), `session_memory` (facts persisted during work), `worktree` (`origin` URL, base commit SHA, `git bundle` of unpushed commits, and secret-scrubbed binary patches for staged/unstaged/untracked files).
   - Exported to a single versionable `.avenv` archive with deterministic SHA-256 content digests and semantic `agentic-venv diff <a.avenv> <b.avenv>`.
4. **Cross-Machine Reproduction & Interactive Onboarding:**
   - Importing a `.avenv` on another machine clones `origin` if needed, fetches unpushed commits from the embedded `git bundle`, replays dirty patches, checks required local binaries/env vars/MCPs, Materializes target equivalents, and notifies/prompts (`skip | fallback | abort`, or `--on-unmapped skip|fail` non-interactively) when a source feature has no target analog.
5. **Lossless Multi-Hop & Return-to-Origin Merging (`claude -> agy -> codex -> claude`):**
   - Preserve canonical lossless `HarnessIR` + `ContentIR` inside every venv and `.avenv` snapshot so unmappable vendor-proprietary items (e.g., a Claude-only MCP/validator hook skipped during an `agy` stint) survive intact and re-materialize when returning to `claude` or layering a `content`-only delta (`agentic-venv apply <agy-content.avenv> --into <claude-venv>`).

### 2.2 Non-Goals (MVP)
- **Importing pre-existing unwrapped native sessions (`adopt`) as a primary lossless guarantee:** MVP focuses on Turn-0 `agentic-venv` environments. *[Leader Call: Because our native `claude`/`codex`/`agy` ledger readers already exist, we retain `agentic-venv adopt` as an explicit best-effort helper that prints a clear degradation warning banner, without blocking MVP on unwrapped edge cases.]*
- **Cloud-hosted snapshot registry or daemon collaboration bus:** Snapshots are portable `.avenv` files versioned with Git/artifact storage; no background collaboration server (`session-cartographer` daemon) is required.
- **Migrating live OS child processes across machines/vendors:** Running background PIDs cannot move across processes; their logs/status are captured into `ContentIR`.

### 2.3 Anti-Goals (Failure Even If It "Works")
- **Leaking OAuth tokens, Keychain credentials, or plaintext `.env*`/MCP secrets into `.avenv` files.**
- **Contaminating benchmark runs with unrequested global `~/.claude` or `~/.codex` settings.**
- **Silently dropping unmappable MCPs/hooks/skills during import without notifying the user or recording them in the lossless IR.**
- **Breaking developer CLI tools (`git`, `ssh`, `gh`, `gcloud`, `uv`) inside agent shells by overriding OS `$HOME`.**

---

## 3. Constraints & Verified Vendor Mechanics

1. **Claude Code (`claude 2.1.346`):**
   - `CLAUDE_CONFIG_DIR=<venv>/vendor_home/claude` isolates both the config directory (`CLAUDE.md`, `settings.json`, `rules/`, `skills/`, `agents/`, `commands/`, `tasks/`, `projects/`) and state file (`$CLAUDE_CONFIG_DIR/.claude.json`).
   - Real `$HOME` stays intact so macOS Keychain (`Claude Code-credentials`) and developer tools work; on `run`, `agentic-venv` seeds `$CLAUDE_CONFIG_DIR/.claude.json` with read-only `oauthAccount` + `hasCompletedOnboarding: true` + `projects[workdir].hasTrustDialogAccepted: true` (and symlinks `~/.claude/.credentials.json` on file-credential hosts) without copying user `mcpServers`.
   - Native `--resume <uuid>` requires valid `uuid`/`parentUuid` DAG, 1:1 `tool_use`/`tool_result`, and zero unsigned foreign `thinking` blocks.
2. **OpenAI Codex CLI (`codex 0.174.0`):**
   - `CODEX_HOME=<venv>/vendor_home/codex` isolates `config.toml`, `<name>.config.toml` (`CONFIG_PROFILE_V2`), `AGENTS.md`, `hooks.json`, `rules/`, `skills/`, `sessions/`, and `state_5.sqlite`.
   - Read-only auth bridge symlinks `~/.codex/auth.json` (`0600`) into `CODEX_HOME/auth.json` on `run` (never exported into `.avenv`).
   - Interactive `codex` / `codex resume` must be launched with `--no-daemon` so Codex uses an in-process `app-server` bound to the isolated `CODEX_HOME` rather than attaching to a global `~/.codex` daemon (`codex exec` already runs in-process and rejects `--no-daemon`).
   - Cross-vendor ports must not hardcode `-m gpt-5.4` (rejected on ChatGPT-authenticated Codex accounts) or leak foreign `source_model` / `"auto"` effort into `turn_context.payload`.
3. **Google Antigravity (`agy 1.5.29`):**
   - `agy` resolves `~/.gemini` via `os.UserHomeDir()`, so overriding `$HOME` is off-limits (Anti-Goal #4). Instead, `agy` venvs isolate workspace customizations inside `<workdir>/.agents/` (namespaced `av-<4hex>` plugins/rules/skills) + ephemeral `--settings <venv>/vendor_home/agy-settings.json` (`0600`), with zero writes to `~/.gemini/config/`.
   - **Host-Global Leak Transparency & `--strict-isolation` `[Leader Call]`:** Preserving `$HOME` means `agy 1.5.29` still sees host `~/.gemini/GEMINI.md`, `~/.gemini/config/{plugins,rules,skills,agents,hooks.json,mcp_config.json}`, and `~/.agents/skills/*` (and `codex 0.174.0` scans `~/.agents/skills/*` unless disabled in `CODEX_HOME/config.toml`). `doctor`, `inspect`, and `run` enumerate any present host-global items, `CODEX_HOME/config.toml` disables unrequested `~/.agents/skills/*` entries via `[[skills.config]] enabled = false`, and an opt-in `--strict-isolation` flag fails preflight (exit `2`) if unmasked host globals exist during strict benchmarks.
   - Because `agy` stores authoritative turns in internal protobuf `CortexStep` SQLite DBs (`~/.gemini/antigravity-cli/conversations/<id>.db`) while `transcript_full.jsonl` is a one-way UTF-8 export mirror, `agy` targets reinstate context via `.agentic_venv/capsule.md` + `agy -i` (interactive) / `agy -p` (headless), while Turn-0 `venv.json` pins the active `agy` `conversation_id` and `ir/content_ir.json` preserves full structured ancestor `IRTurn[]` history across hops!

---

## 4. Approaches Considered

| Approach | Summary | Trade-offs | Verdict |
| :--- | :--- | :--- | :--- |
| **A. Conda-Style Env Store + Isolated Vendor Homes + `.avenv` Tar Archive** | Named envs in `~/.agentic-venv/envs/<name>` (or `-p <dir>`), real `$HOME` preserved, `CLAUDE_CONFIG_DIR` + `CODEX_HOME` + `agy` `.agents` + `--settings`, lossless `ir/{harness,content}_ir.json`, gzipped tar `.avenv` snapshots. | Full user-config isolation for Claude & Codex (`skills.config` masking `~/.agents/skills`), working shell toolchains, clean binary git-bundle packaging, lossless multi-hop IR. Host `~/.gemini/*` globals on `agy` are surfaced by `doctor`/`inspect` and blockable via `--strict-isolation`. | **Selected (Partner Approved)** |
| **B. Repo-Local `.avenv/` Overlay + Single `.avenv.json`** | Mutates `<repo>/.claude`, `.codex`, `.agents` directly under live user homes; base64-packs git bundles in JSON. | Global `~/.claude` / `~/.codex` contaminate benchmarks; single active env per directory; bloated JSON. | Rejected |
| **C. Full Fake-`$HOME` (`HOME=<venv>/home`) for All 3 Vendors** | Overrides OS `$HOME` for `claude`, `codex`, and `agy`. | Breaks `ssh`, `gh`, `gcloud`, `aws`, `uv`, and Keychain lookup inside agent tool calls. | Rejected |

---

## 5. Architecture, CLI Surface, & Snapshot Format

### 5.1 Partner-Decided Architecture
1. **CLI & Package Name:** `agentic-venv` (Python package `agentic_venv`), replacing `port-session` directly; repository pushes to `https://github.com/gonandrap/harness_exporter` (to be renamed on GitHub later).
2. **Turn-0 Virtual Environment Lifecycle:** Users create an `agentic-venv` before starting work, work inside it, snapshot/export it on quota lock or milestone (`harness | content | both`), import/replicate it on the same or another computer into another vendor, resolve unmapped items interactively during onboarding, and optionally merge `content` deltas back onto the original vendor's `agentic-venv`.
3. **Remote Git Reproduction:** Cross-machine snapshots assume the base repository can be cloned from `origin` and carry only `origin` URL + `git bundle` of unpushed commits + scrubbed staged/unstaged/untracked diffs (never raw `.env*` secrets).
4. **Validation Mandate:** Expand test matrix for granular `session` / `harness` / `content` / `both` exports, directory vs user-scope granularity, and `.avenv` file round-trips, **then execute live 3-origin circular E2E tests** starting from each vendor:
   - `claude -> agy -> codex -> claude`
   - `agy -> codex -> claude -> agy`
   - `codex -> claude -> agy -> codex`

### 5.2 Unified CLI Surface (`agentic-venv`) — *[Leader Call on Subcommand Ergonomics]*

```text
# 1. Lifecycle & Execution (Conda-style)
agentic-venv create <name> --vendor <claude|codex|agy> [--workdir <dir> | --new-worktree [<dir>]]
    [--from-vendor <claude|codex|agy>] [--from-dir <dir>]
    [--scope <empty|project|user|both>] [--include-user <parts|all>]
    [--parts <harness-parts|all>] [--from-file <bundle.avenv>] [-p|--prefix <venv-dir>]

agentic-venv run <name|-p dir> [--headless "<prompt>" | -- <extra-vendor-args>...]
agentic-venv list [--json]
agentic-venv inspect <name|file.avenv> [--json]
agentic-venv destroy <name|-p dir> [--keep-worktree] [--yes]
agentic-venv doctor [--workdir <dir>] [--json]

# 2. Granular Export & Import (Superseding harness_exporter + Session Porting)
#    Supports explicit subcommands (`export session`, `export harness`, `export content`)
#    OR `--mode both|harness|content` for ergonomic parity:
agentic-venv export [session|harness|content] <name|--from-dir dir> -o <path.avenv>
    [--from-vendor <claude|codex|agy>] [--session <id|latest>]
    [--scope <project|user|both>] [--include-user <parts|all>]
    [--include <harness,memory,worktree,tasks,transcript|subparts|all>]
    [--no-redact] [--json]

agentic-venv import <path.avenv> --name <new-name> --to <claude|codex|agy>
    [--workdir <dir> | --clone-into <dir> | --new-worktree [<dir>]]
    [--mode <auto|both|harness|content>]
    [--include <parts|all>]
    [--on-unmapped <ask|skip|fail>] [--install-missing <ask|auto|skip>]
    [-p|--prefix <venv-dir>] [--yes] [--json]

# 3. Return-to-Origin Layering, Diffing, Promotion, Rollback, & Direct Switch Shortcut
agentic-venv apply <content-or-both.avenv> --into <existing-venv> [--include <transcript,memory,worktree,tasks,harness|all>] [--force]
agentic-venv switch <source-venv> --to <claude|codex|agy> --name <target-venv> [--new-worktree] [--no-copy-env-secrets]
agentic-venv diff <a.avenv|venvA> <b.avenv|venvB> [--json]
agentic-venv promote <name|file.avenv> [--to <claude|codex|agy>] [--scope user | --target-dir <dir>] [--parts <parts|all>] [--dry-run] [--yes]
agentic-venv unpromote <promotion-id> [--yes]
agentic-venv rollback <venv-name> [--yes]
agentic-venv adopt <session-id|latest> --from <claude|codex|agy> --name <venv-name> [--workdir <dir>]  # Non-MVP helper w/ loss warning
```

**Selectable Part Tokens (`--parts` / `--include` / `--include-user`):**
- **Macro planes:** `all`, `harness`, `content`, `memory` (selects `project_memory + session_memory`).
- **Harness sub-parts:** `rules`, `skills`, `agents`, `plugins`, `hooks`, `mcp`, `permissions`, `project_memory`.
- **Content sub-parts:** `transcript`, `tasks`, `session_memory`, `worktree`.

### 5.3 On-Disk Layout (`~/.agentic-venv/envs/<name>/` or `-p <prefix>/`)

```text
~/.agentic-venv/envs/<name>/                   # 0700
├── venv.json                                  # Metadata, vendor, workdir_realpath, pinned_session_id, active/inactive capabilities, lineage[]
├── ir/
│   ├── harness_ir.json                        # Lossless EnvironmentBundle + embedded_files map (retains unmappable items from prior vendors!)
│   └── content_ir.json                        # Lossless SessionIR (cumulative turns across hops, tasks, session_memory)
├── vendor_home/                               # 0700 — Isolated vendor runtime home
│   ├── claude/                                # Used as CLAUDE_CONFIG_DIR when vendor == "claude"
│   ├── codex/                                 # Used as CODEX_HOME when vendor == "codex"
│   └── agy-settings.json                      # 0600 — Passed via `agy --settings` when vendor == "agy"
├── workspace_staging/                         # Tracked list + backup of files materialized into <workdir> (.agents/, .claude/, .codex/, capsule.md)
└── journal.json                               # Two-Phase Commit & rollback ledger for clean `destroy` / failed `import`
```

**Workspace Overlay Hygiene & Default `create --scope` `[Leader Call]`:**
- **Default `--scope` on `create`:** Defaults to `project` when `--from-dir` or `--from-vendor` is given, and `empty` when neither `--from-*` nor `--from-file` is passed (clean blank venv like `python -m venv`).
- **Dynamic Mount/Unmount vs Dedicated Worktree:**
  - When a venv owns a dedicated worktree (`--new-worktree`), workspace overlay files (`av-<4hex>-*` rules/skills/plugins, `.mcp.json`, `.claude/settings.local.json`, `.codex/config.toml`, `.agentic_venv/capsule.md`) remain staged in that worktree and hidden via `.git/info/exclude`.
  - When sharing an existing `--workdir`, `agentic-venv run` dynamically mounts the venv's untracked `av-<4hex>-*` workspace overlay before launching the CLI and unmounts it in `finally:` (after syncing any newly created user artifacts back into `ir/`), allowing multiple venvs to benchmark the same `--workdir` sequentially without colliding.
- **Tracked Repo Files Never Mutated:** Git-tracked harness files (`CLAUDE.md`, `AGENTS.md`, `GEMINI.md`, `.claude/settings.json`) are never overwritten or deleted; venv-scoped rules/MCPs/hooks route through `vendor_home/` and untracked `av-<4hex>-*` files, and `export` filters out `workspace_staging/` overlay paths so `staged.patch`, `unstaged.patch`, and `untracked.tar` contain only real project changes. When benchmarking `--scope empty` or `--scope user` on Claude, `--bare` + explicit `--settings` / `--mcp-config` / `--append-system-prompt-file` suppresses repo `CLAUDE.md` discovery.
- Before `agentic-venv export` or `switch`, `sync_from_live_venv()` refreshes `ir/harness_ir.json` and `ir/content_ir.json` from `vendor_home/` + `<workdir>`, merging new turns/memories/skills while preserving `inactive_for_current_vendor` items from prior hops.

### 5.4 Portable `.avenv` Archive Specification (`.tar.gz`, Deterministic Digest)

An `.avenv` file is a gzipped POSIX `ustar` archive (`mtime=0`, `uid=0`, `gid=0`, sorted member order for deterministic SHA-256) containing:

```text
bundle.avenv (tar.gz)
├── manifest.json                 # schema_version=1, mode ("harness"|"content"|"both"), bundle_sha256, source_vendor, parts_included,
│                                 # required_env_vars[], required_binaries[], capability_matrix[], lineage[]
├── harness/                      # Present when mode in ("harness", "both")
│   ├── harness_ir.json           # Canonical EnvironmentBundle (secret-scrubbed; ${ENV_VAR} placeholders preserved)
│   └── files/                    # Embedded multi-file payloads for skills/<name>/**, plugins/<name>/**, hooks/**
└── content/                      # Present when mode in ("content", "both")
    ├── content_ir.json           # Canonical SessionIR (turns, tool_pairs, tasks, session_memory, compaction checkpoints)
    ├── blobs/                    # >16 KB externalized tool outputs (<sha256>.txt)
    └── git/                      # Present when `worktree` part included & source is a git repo
        ├── git_meta.json         # origin_url, branch, head_sha, merge_base_sha, porcelain_v2_digest, scrubbed_env_templates
        ├── unpushed.bundle       # `git bundle create` of commits between origin/<default-or-upstream>..HEAD (if any unpushed commits exist)
        ├── staged.patch          # `git diff --cached --binary --no-renames HEAD`
        ├── unstaged.patch        # `git diff --binary --no-renames`
        └── untracked.tar         # Non-ignored untracked files + `.env*.template` keys with secret values replaced by `<SET_ME>`
```

### 5.5 Onboarding & Unmappable Feature Resolution (`agentic-venv import`)

When `agentic-venv import <file.avenv> --to <target_vendor>` runs:
1. **Git & Worktree Provisioning (if `content/git/` present) `[Leader Call on origin-less & local switch]`:**
   - **Repos with `origin`:** `export` packs incremental `unpushed.bundle` (`origin/<upstream-or-default>..HEAD`, or `--all` if no remote-tracking ref exists locally). On `import --clone-into <dir>`, runs `git clone <origin_url> <dir>` when `<dir>` is missing, fetches `unpushed.bundle`, checks out `<branch>` at `head_sha`, and replays `staged.patch`, `unstaged.patch`, and `untracked.tar`, verifying `porcelain=v2` parity.
   - **Local repos without `origin`:** `export` falls back to `git bundle create unpushed.bundle --all` so local greenfield repos and offline circular E2E tests clone directly from `unpushed.bundle` without requiring a remote server.
   - **`.env*` Secrets Across Machines vs Same-Machine `switch`:** `.avenv` files always scrub secret values in `.env*` to `<SET_ME>` templates (Anti-Goal #1). On same-machine `agentic-venv switch --new-worktree` (unless `--no-copy-env-secrets` is set), local `.env*` files are copied directly with `0600` permissions so local dev continues uninterrupted.
2. **Dependency & Environment Onboarding Check (`--install-missing <ask|auto|skip>`) `[Leader Call on Security Boundary]`:**
   - Checks `required_binaries` (`shutil.which`) and `required_env_vars` / `<SET_ME>` `.env*` placeholders; **never auto-executes arbitrary third-party package-manager commands (`npm`, `pip`, `brew`, shell installers)**.
   - In `ask` mode (TTY default): prompts via `getpass` to populate `<SET_ME>` keys into `0600` `.env.local`, offers `[y/N]` confirmation only for native vendor CLI registrations (`claude/codex/agy plugin` or `mcp`), and prints actionable install hints for missing host binaries with `[c]ontinue / [a]bort`. In `auto` mode, runs only non-arbitrary vendor plugin/MCP registrations; in `skip` / `--yes` mode, writes `.env.local.template` (`0600`) and logs warnings.
   - Evaluates every item in `harness_ir.json` against `target_vendor`:
     - **Exact / Shimmed Equivalent:** Materializes automatically (e.g., `SKILL.md` -> `.agents/skills/`, `exit 2` `PreToolUse` hook -> `agy` `Shim A`, `model_decision` rule -> `claude` skill).
     - **Installable Missing Runtime (`--install-missing`):** Notifies user of missing CLI/MCP prerequisites or env vars (`<SET_ME>` in `.env.local.template`).
     - **No Target Analog (Unmappable):** e.g., WebSocket `ws://` MCP on `codex`/`agy`, `Notification` hook on `codex`/`agy`, `prompt`/`http` `PreToolUse` validator on `agy`, or vendor-proprietary plugin binary.
       - Interactive (`--on-unmapped ask`, TTY default): Displays each unmappable item + reason and prompts `[s]kip for this vendor (keep in snapshot IR) / [f]allback shim (if degraded option exists) / [a]bort`.
       - Non-interactive (`--yes` or `--on-unmapped skip`): Skips materialization on `target_vendor` with structured warning in `manifest`, **keeping the item inside `ir/harness_ir.json`** (`inactive_for_current_vendor`)!
       - Strict (`--on-unmapped fail`): Aborts cleanly via 2PC rollback with exit code `2`.

### 5.6 Lossless Circular Migration & Return-to-Origin (`claude -> agy -> codex -> claude`)

How `agentic-venv` guarantees **first == last semantic equivalence** across `Start(V1) -> V2 -> V3 -> V1`:
1. **Harness Fidelity Across All Hops:**
   - `V1` creates `ir/harness_ir.json` with canonical `RuleItem`s, `SkillItem`s, `SubagentItem`s, `PluginItem`s, `HookItem`s (unwrapped original commands!), `MCPServerItem`s, and `PermissionProfile`.
   - When exported to `V2` and then `V3`, `ir/harness_ir.json` travels intact inside every `.avenv`! Even if `V2` (`agy`) had to mark a `V1` item `inactive` (or wrap a hook in `Shim A`), `V3` and the final `V1` compile **from the canonical unwrapped `ir/harness_ir.json`**, never re-parsing `ps-*` shims!
2. **Content (Session + Memory + Worktree) Fidelity Across All Hops:**
   - Turn-0 `run` records `pinned_session_id` and `synced_turn_count` in `venv.json`.
   - On `export`, `sync_from_live_venv()` reads only the **new** native turns appended in the current vendor since `synced_turn_count` and appends them to `ir/content_ir.json`!
   - Thus, even though `agy` uses `capsule` bootstrap at runtime, `ir/content_ir.json` inside the `agy` venv retains **all structured ancestor `IRTurn[]` turns from `claude` + any new `agy` turns**, so Hop 2 (`agy -> codex`) and Hop 3 (`codex -> claude`) synthesize the **entire cumulative conversation history** back into native `codex` and `claude` `.jsonl` transcripts!
   - Likewise, if the user kept `venv-claude` locally and exported `agy-delta.avenv` (`content` or `both`), running `agentic-venv apply agy-delta.avenv --into venv-claude` executes a **journaled checkpoint advance** `[Leader Call]`:
     1. Verifies `venv-claude`'s lineage/turn count has not diverged since the handoff point (failing closed with `ERR_VENV_DIVERGED` unless `--force`).
     2. Snapshots `venv-claude`'s pre-apply git/session state into `journal.json` (reversible via `agentic-venv rollback venv-claude`), advances the worktree cleanly to incoming `head_sha` + incoming `staged.patch`/`unstaged.patch`/`untracked.tar` (preserving existing local `.env*` secret values where incoming template has `<SET_ME>`).
     3. Defaults `--include` to `content` (`transcript,tasks,session_memory,worktree`) so `venv-claude`'s original `ir/harness_ir.json` (including proprietary Claude MCPs/hooks) stays untouched unless `harness` is explicitly included, updates `ir/content_ir.json` with cumulative turns/memories/tasks, and synthesizes a fresh resumable `pinned_session_id` in `vendor_home/claude`.

### 5.7 Promotion Semantics (`agentic-venv promote` / `unpromote`) `[Leader Call]`
- `--target-dir <repo_dir>` (project scope): Materializes target-native customization files (`CLAUDE.md`/`.claude/*`, `AGENTS.md`/`.codex/*`, or `GEMINI.md`/`.agents/*`) directly into `<repo_dir>` without `.git/info/exclude` hiding so they can be committed to version control.
- `--scope user` (default): Graduates selected `--parts` into `~/.claude`, `~/.codex`, or `~/.gemini/config/` using fenced `# BEGIN agentic-venv <name>` blocks for instruction files, `av-<4hex>` plugin bundles under `~/.gemini/config/plugins/` (respecting `agy`'s 64-char MCP identifier cap and never touching protected auth/state files like `oauth_creds.json` or `antigravity-cli/settings.json`), and records an undo journal at `~/.agentic-venv/promotions/<id>.json` reversible via `agentic-venv unpromote <id>`.

---

## 6. What Is Left to the Builder (Implementation Details)

1. Exact internal module split under `src/agentic_venv/` (migrating and adapting existing `models.py`, `git_ops.py`, `transactions.py`, `adapters/{claude,codex,agy}.py`, `translators/*`, plus new `venv_store.py`, `archive.py`, `diff.py`, `onboard.py`, `promote.py`, and `cli.py`).
2. Exact Turn-0 session-ID capture mechanics per CLI during `agentic-venv run`:
   - `claude`: pre-generate UUIDv4 and pass `--session-id <uuid>` on initial `run`, then `--resume <uuid>` on subsequent `run`s.
   - `codex`: synthesize initial session UUID or capture newest rollout in isolated `CODEX_HOME/sessions/`, then `codex --no-daemon ... resume <uuid>` on subsequent `run`s.
   - `agy`: discover newest conversation row for `<workdir>` in `conversation_summaries.db` created after `run` start timestamp (or `agy -p --output-format json` `conversation_id` in headless mode), persist in `venv.json`, and pass `--resume <conversation_id>` on subsequent `run`s.
3. Exact CLI output table formatting and exit code mapping (`0` success, `1` internal/runtime error, `2` preflight/unmapped blocked, `3` auto-rolled-back).
