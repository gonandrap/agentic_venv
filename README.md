# `port-session` — Cross-Vendor AI Coding Session & Environment Porter

Seamlessly continue an active or paused coding session across **Anthropic Claude Code (`claude` v2.1.x)**, **OpenAI Codex CLI (`codex` v0.174.0)**, and **Google Antigravity (`agy` v1.5.29)**—preserving conversation context, tasks & plans, Git branch, dirty working tree (`staged`, `unstaged`, `untracked`, and gitignored `.env*`), and full workspace customizations without secret leakage or vendor lock-in.

---

## Core Value Proposition

Switching coding harnesses mid-task (due to rate limits, model strengths, or offline/sandbox constraints) normally strands conversation history, active checklists, uncommitted edits, and harness-specific configurations. `port-session` bridges all **6 directional pairs** (`claude <-> codex`, `claude <-> agy`, `codex <-> agy`) via:

1. **Hub-and-Spoke Canonical Session IR:** Reconstructs active conversation branches (Claude UUID DAGs & streaming `msg_*` coalescing, Codex rollouts & `state_5.sqlite` RO snapshots, Antigravity step logs & `brain/` artifacts) with deterministic 1:1 repair of interrupted/backgrounded tool calls.
2. **Strategy C Hybrid Context Reinstatement:** Always materializes a secret-scrubbed, token-budgeted **Context Capsule (`capsule.md`, `<= 8,000` tokens)** backed by a host-isolated `0700`/`0600` **Lossless Archive** (`session_ir.json`, line-numbered `transcript.md`, `> 16 KB` & media `blobs/`), paired with validated native resume ledgers on `claude` and `codex` (auto-downgrading to `capsule` bootstrap on any read-back mismatch) and a 3-plugin bundle on `agy`.
3. **Lossless Dirty-Worktree Isolation:** Clones `HEAD` (including detached and unborn/orphan branches), staged index diffs, unstaged edits, intent-to-add files, untracked files/symlinks, allowlisted gitignored local configs (`.env*`, `CLAUDE.local.md`), and submodules with Step-7 `git status --porcelain=v2` equivalence verification.
4. **Full Environment & 13-Layer Memory Translation:** Translates rules, repo/session/subagent memories, skills, legacy commands, subagents, plugins, lifecycle hooks, MCP servers, and a non-escalating 5-tier permission lattice.
5. **Two-Phase Commit (2PC) & Byte-Clean Rollback:** Never retires (`archive` / `delete`) a source session before Phase 1A cryptographic backup and Phase 1C target validation succeed; `port-session rollback <port-id>` reverses target edits, removes linked worktrees, and restores archived/deleted source sessions cleanly.

---

## Architecture Overview

```mermaid
flowchart LR
    subgraph Sources["Source Harnesses"]
        S_CL["Claude Code v2.1.x (.jsonl DAG + Auto Memory)"]
        S_CX["Codex CLI v0.174.0 (rollout + state_5.sqlite)"]
        S_AG["Antigravity v1.5.29 (brain/ + summaries.db)"]
    end

    subgraph Core["port-session 2PC Core"]
        P1A["Phase 1A: 0700/0600 Backup + Liveness Guards"]
        IR["Canonical SessionIR + EnvironmentBundle"]
        SCRUB["4-Stage Scrubber + >16 KB Blob Externalizer"]
        WT["Steps 0-7 Dirty Git Worktree Cloner"]
        P1C["Phase 1C: Target Read-Back + Schema Validator"]
        P2["Phase 2: Source Disposition + Supervised Child"]
    end

    subgraph Targets["Target Harnesses"]
        T_CL["claude --resume uuidv4 + capsule.md"]
        T_CX["codex -C cwd -p ps-hex resume uuidv7"]
        T_AG["agy -i bootstrap + ps/pv/pu plugins"]
    end

    S_CL & S_CX & S_AG --> P1A --> IR --> SCRUB
    IR --> WT --> P1C
    SCRUB --> P1C --> P2 --> T_CL & T_CX & T_AG
```

---

## Installation & Quickstart

Requires **Python `>= 3.12`** and `git` (runtime dependencies: `pydantic>=2.0`, `tomlkit>=0.12`, `pyyaml>=6.0`).

```bash
uv venv .venv --python 3.12
uv pip install --python .venv/bin/python -e ".[dev]"
```

### Interactive 5-Step TTY Wizard
Run `port-session` with no arguments inside any project directory to launch the interactive wizard (Source Session $\rightarrow$ Target Harness $\rightarrow$ Source Disposition $\rightarrow$ Worktree Mode $\rightarrow$ Preflight Confirmation + Supervised Launch):

```bash
port-session
```

### Headless & Scripted CLI Examples

```bash
# Port latest Claude session in current repo to Codex in an isolated dirty-cloned worktree
port-session port --from claude --to codex --on-source keep --trust-target --yes

# Port Codex session to Antigravity in-place, archiving the source session after validation
port-session port <session-id> --from codex --to agy --on-source archive --no-launch --yes

# Dry-run readiness & schema-v2 manifest preview (zero filesystem or archive writes)
port-session port --from agy --to claude --dry-run --json

# Discover sessions, inspect sessions or completed ports, view history, and check host health
port-session list --from all --all
port-session inspect <session-id-or-port-id>
port-session history --all
port-session doctor

# Instant surgical rollback (reverts target configs/fences, removes worktree, restores source)
port-session rollback ps-4f2a
```


---

## Source Disposition (`--on-source`) & Dirty-Worktree Matrix (`--worktree`)

`port-session` never delegates checkout creation to `claude --worktree` or `codex --worktree` (which initialize clean `HEAD` checkouts and discard uncommitted edits). Instead, it resolves `--on-source` × `--worktree` deterministically:

| `--on-source` | Source State / Location | `--worktree auto` (Default) | `--worktree in-place` | `--worktree new` (`new-worktree`) |
| :--- | :--- | :--- | :--- | :--- |
| **`keep`** | Idle (`IDLE`) | **`new`** (`<main>/.worktrees/port-<port-id>` on `port/<port-id>/<branch>`) | Interactive confirm or `--force-inplace-with-keep` (`WARN_SHARED_WORKTREE_CONFLICT_RISK`) | **`new`** |
| **`keep`** | Active (`--allow-active`) | **`new`** (Mandatory; snapshots in-flight turn safely) | **Blocked** (`Exit 2`, `ERR_ACTIVE_INPLACE_FORBIDDEN`) | **`new`** |
| **`archive`** | Standard repo or `.claude`/`$CODEX_HOME` worktree | **`in-place`** (Source retired in Phase 2 after validation) | **`in-place`** | **`new`** |
| **`delete`** | Standard repo or `.claude`/`$CODEX_HOME` worktree | **`in-place`** (`--evacuate-vendor-worktree` opts into `new`) | **`in-place`** | **`new`** |
| **`archive` \| `delete`** | Ephemeral `agy` worktree (`~/.gemini/antigravity-cli/worktrees/*`) | **`new`** (Mandatory evacuation before Phase 2 `clean`) | **Blocked** (`Exit 2`, `ERR_EPHEMERAL_SOURCE_WORKTREE_DELETED`) | **`new`** |

- **Offline Antigravity Archive Safety:** When live Antigravity LS RPC (`UpdateConversation`) is unreachable, `--on-source archive` snapshots checkpointed `.db` + `brain/<id>/` to `~/.port_session/archived-sources/agy/<id>/` (`0700`) and runs `agy conversations clean --yes <id>` only with interactive confirmation or `--confirm-offline-agy-archive` (downgrading unconfirmed headless runs safely to `keep` with `WARN_AGY_OFFLINE_ARCHIVE_KEPT`).

---

## 6-Way Environment & 13-Layer Memory Porting Matrix

| Capability | `claude` (v2.1.x) | `codex` (v0.174.0) | `agy` (v1.5.29) | Isolation & Security Guarantees |
| :--- | :--- | :--- | :--- | :--- |
| **Rules & `@import`** | `CLAUDE.md`, `CLAUDE.local.md`, `.claude/rules/*.md` (double-quoted `paths:`) | Tier-3 fenced `AGENTS.md` / `AGENTS.override.md` (`<= 32 KiB` cap + overflow) | `GEMINI.md`, `.agents/rules/ps-*.md` (`trigger:` frontmatter, `<= 24 KB`) | Newly created workspace files excluded via `$GIT_COMMON_DIR/info/exclude` unless `--commit-env`. |
| **13-Layer Memory Firewall** | Repo Auto Memory (`projects/<common-slug>/memory/`), `.claude/agent-memory/`, `tasks/`, `plans/` | `memories_1.sqlite` (`stage1_outputs`), `goals_1.sqlite` (`thread_goals`) | `brain/<id>/{task,implementation_plan,walkthrough,scratch}.md` | Cross-repo global memory (`~/.claude/CLAUDE.md`, `memory_summary.md`, `~/.gemini/GEMINI.md`) **excluded by default** (`--include-global-memory[=ephemeral\|fenced]`). |
| **Skills, Commands, & Subagents** | `.claude/skills/`, legacy `.claude/commands/`, `.claude/agents/` | `.agents/skills/`, subagent role profiles | `.agents/skills/` (`<= 24 KB` paginated), `.agents/agents/` (`mainAgent: false`) | External symlink traversal outside workspace/source skill roots blocked; `!` dynamic shell directives rewritten on `-> codex`/`agy`. |
| **Plugins (`ps`/`pv`/`pu`)** | `.claude/plugins/` | `.codex/plugins/`, profile configs | `.agents/plugins/{ps,pv}-<hex>/` (`<= 8` chars) + `~/.gemini/config/plugins/pu-<hex>/` | Zero `variables` in active `ps-<hex>`/`pu-<hex>` plugins (prevents silent disablement); `<= 14`-char server keys keep `mcp_<plugin>_<srv>_<tool> <= 64` chars. |
| **Lifecycle Hooks** | `.claude/settings.local.json` (`exit 2` block / JSON decisions) | `.codex/hooks.json` or `$CODEX_HOME/hooks.json` CWD-gated wrapper on linked worktrees | `.agents/plugins/ps-<hex>/hooks.json` (`Shim A` translates `exit 2` $\rightarrow$ `{"decision":"deny"}`) | `Shim A` & `Reverse Shim B` preserve blocking semantics across harnesses; shortened MCP tool names rewritten in hook matchers. |
| **MCP Scope & Secrets** | `.mcp.json` (workspace) + `0600` `--mcp-config` (local/secret) | Layer-2 `.codex/config.toml` + Layer-3 `0600` `$CODEX_HOME/ps-<hex>.config.toml` | `ps-<hex>` (clean workspace), `pv-<hex>` (var-gated HTTP), `pu-<hex>` (`0700` local/user) | **Zero secret promotion:** literal secrets demote out of repo configs (`WARN_MCP_SECRET_DEMOTED_TO_LOCAL_SCOPE`); `${VAR}` preserved symbolically via `/bin/sh -c` or `mcp-remote` (`--mcp-http-bridge`). |
| **5-Tier Permissions** | `--permission-mode` + `.claude/settings.local.json` (`//` root-anchored paths) | `-s` / `-a`, `[sandbox_workspace_write]`, Starlark `.codex/rules/ps-<hex>.rules` | `0600` `--settings` (`"agentMode": ""` on Tier 1) + `command(...)`/`read_file(...)`/`mcp(...)` | **Non-escalating lattice:** Tier-4 `bypassPermissions` / `danger-full-access` clamps down to Tier-3 OS sandbox unless `--allow-dangerous-permissions` is passed. |

---

## Dual-Storage Archive Layout & 7-Section Context Capsule (`capsule.md`)

Every port separates host-isolated lossless archival artifacts (`0700` dirs / `0600` files) from workspace-scoped, secret-scrubbed handoff context:

```text
~/.port_session/                                  # Host archive root (override via $PORT_SESSION_HOME, mode 0700)
├── by-id/
│   └── ps-4f2a -> ../archives/<port-uuid>        # Fast CLI lookup symlink for <port-id>
├── archived-sources/{claude,codex,agy}/<id>/     # Retired source snapshots on --on-source archive (mode 0700)
└── archives/<port-uuid>/                         # Immutable per-port 2PC & rollback bundle (mode 0700)
    ├── session_ir.json                           # Canonical lossless SessionIR (mode 0600)
    ├── transcript.md                             # Line-numbered untruncated text transcript (mode 0600)
    ├── manifest.json                             # Content-free Schema-v2 audit manifest (mode 0600)
    ├── rollback.json                             # Schema-v2 2PC lifecycle & surgical mutation ledger (mode 0600)
    ├── backup/source/ & backups/*.bak            # Phase 1A source backup + pre-edit target snapshots (mode 0600)
    └── blobs/<sha256>.<ext>                      # Externalized >16 KB outputs & decoded media (mode 0600)

<target_wt>/.port_session/<port-id>/              # Excluded via $GIT_COMMON_DIR/info/exclude (mode 0700)
├── capsule.md                                    # Secret-scrubbed handoff summary <= 8,000 tokens (mode 0600)
└── manifest.json                                 # Mirrored content-free Schema-v2 audit manifest (mode 0600)
```

`capsule.md` enforces a deterministic `8,000`-token (`32 KiB`) ceiling across 7 ordered sections—trimming oldest whole `IRTurn` records in Section 5 first while preserving Sections 1–3 and 6–7 intact:
1. **`## 1. Session Lineage`** (`250 tok`): `<port-id>`, `<port-uuid>`, `<src>@<ver> -> <dst>@<ver>`, `strategy_executed`, and fallback reason.
2. **`## 2. Git, Worktree & Dirty-State Summary`** (`600 tok`): `target_cwd` (`realpath`), branch, `HEAD`, staged/unstaged/untracked/ignored counts, and explicit guardrail against `git checkout` / reverting dirty edits.
3. **`## 3. Active Tasks & Plan Checklist`** (`1,000 tok`): Unified `[ ]` / `[-]` / `[x]` checklist & plan summary across Claude `tasks/`, Codex `goals_1.sqlite`, and Antigravity `brain/{task,implementation_plan}.md`.
4. **`## 4. Key Decisions & Compaction Context`** (`1,200 tok`): Source compaction checkpoints and architectural constraints.
5. **`## 5. Pair-Atomic Recent Turn Window`** (`3,800 tok`): Latest complete `User -> AssistantStep*` turns (`1:1` tool pairs) with `#L<start>-L<end>` pointers to `transcript.md` for elided earlier turns.
6. **`## 6. Ported Environment & Degradations`** (`550 tok`): Active plugins/configs (`ps-<hex>`, `pv-<hex>`, `pu-<hex>`) and explicit `WARN_*` / `INFO_*` diagnostic codes.
7. **`## 7. Archive & Externalized Blob Pointers`** (`400 tok`): Paths, byte sizes, and `sha256` prefixes for externalized `blobs/` (with `--expose-archive` sandbox guidance).

---

## Transactional Safety, Supervised Launch, & Exit Codes

All archive and capsule trees (`~/.port_session/`, `<workdir>/.port_session/<port-id>/`, `PORT_SESSION_HOME`) enforce `0700` directory and `0600` atomic file permissions. Target CLIs run as **supervised child processes** (`subprocess.run`):
- **`finally:` Ephemeral Cleanup:** Automatically unlinks `0600` ephemeral `--settings` / `--mcp-config` files and `~/.gemini/config/plugins/pu-<hex>/` on target exit (unless `--persist-user-mcp`).
- **Early-Crash Guard (`< 5.0s`):** If the target CLI exits non-zero within `< 5.0s` after `--on-source archive|delete`, `port-session` prompts `[Y/n]` (or auto-reverts immediately under `--auto-rollback-on-crash` with exit code `3`), restoring the retired source session and workspace cleanly.

| Exit Code | Meaning | Guarantees & Representative `ERR_*` Codes |
| :---: | :--- | :--- |
| **`0`** | **Success** | Phase 1A–1C + Phase 2 completed (and supervised child exited cleanly, or `--dry-run` / `--no-launch` succeeded). |
| **`1`** | **Internal / OS Error** | Unexpected runtime exception prior to destructive target/source state transitions (`ERR_INTERNAL_ERROR`). |
| **`2`** | **Preflight / Safety Block** | **Zero destructive mutations:** `ERR_INVALID_ARGUMENTS`, `ERR_SOURCE_SESSION_ACTIVE`, `ERR_ACTIVE_DISPOSITION_FORBIDDEN`, `ERR_ACTIVE_INPLACE_FORBIDDEN`, `ERR_GIT_SEQUENCER_IN_PROGRESS`, `ERR_SANDBOX_HOST_REQUIRED`, `ERR_ROLLBACK_WORKTREE_DIRTY`, `ERR_ROLLBACK_MODIFIED_BY_USER`, `ERR_AGY_DB_BUSY`, `ERR_CODEX_DB_BUSY`. |
| **`3`** | **Atomic Auto-Rollback** | Mid-flight failure after Phase 1B target mutation (`ERR_TARGET_VALIDATION_FAILED`, `ERR_WORKTREE_CLONE_MISMATCH`, `ERR_TARGET_EARLY_CRASH`); target reverted via `rollback.json`, source intact (`rolled_back: true`). |

---

## CLI Subcommand & Flag Reference

| Subcommand | Flags & Supported Aliases | Purpose |
| :--- | :--- | :--- |
| **`port`** *(default)* | `[session_pos]`, `--from {claude,codex,agy,auto}`, `--to {claude,codex,agy}`, `--session <id\|latest>`, `--cwd`/`--workdir <dir>`, `--strategy {hybrid,capsule}`, `--on-source {keep,archive,delete}`, `--worktree`/`--worktree-mode {auto,in-place,new,new-worktree}`, `--worktree-dir <dir>`, `--target-branch <name>`, `--allow-active`/`--force-live`, `--confirm-offline-agy-archive`, `--force-inplace-with-keep`, `--evacuate-vendor-worktree`, `--shallow-dir-clone`, `--skip-env-files`, `--no-copy-ignored-local`, `--max-ignored-file-mb <N>`, `--auto-rollback-on-crash`, `--no-env`, `--commit-env`, `--include-global-memory [{off,ephemeral,fenced}]`, `--persist-global-memory`, `--include-global-skills`, `--import-user-plugins`, `--include-user-mcp`, `--persist-user-mcp`, `--mcp-http-bridge`, `--trust-target`/`--no-trust-target`, `--enable-ported-hooks`/`--no-enable-ported-hooks`, `--force-degraded-hooks`, `--allow-dangerous-permissions`, `--target-model <id>`, `--target-effort <lvl>`, `--no-redact`, `--expose-archive`, `--dry-run`, `--no-launch`, `--launch`, `-y`/`--yes`, `--json` | Execute 2PC cross-vendor session + environment port (bare flags without a subcommand auto-dispatch to `port`; `--json` implies `--no-launch` unless `--launch` is passed and outputs flattened Schema-v2 JSON). |
| **`list`** | `--from {claude,codex,agy,all}`, `--cwd`/`--workdir <dir>`, `--all`/`--all-workspaces`, `--include-exec`, `--limit <N>`, `--json` | Read-only discovery across Claude project slugs, Codex RO SQLite backups + post-watermark rollouts, and Antigravity summaries. |
| **`inspect`** | `<ref>`, `--from {claude,codex,agy}`, `--cwd`/`--workdir <dir>`, `--json` | Zero-mutation IR/environment readiness report for `<session-id>`, or `manifest.json` + `rollback.json` drift check for `<port-id>`. |
| **`rollback`** | `<port_ref>`, `--force`, `--restore-snapshot`, `--no-restore-source`, `--strict-db-restore`, `--json` | Surgical fence/key/TOML/JSON reversal (or `--restore-snapshot`), `new` worktree teardown, and source session restoration. |
| **`history`** | `--cwd`/`--workdir <dir>`, `--all`/`--all-workspaces`, `--limit <N>`, `--json` | Audit trail across `~/.port_session/archives/*/manifest.json` (`ACTIVE` vs `ROLLED_BACK`). |
| **`doctor`** | `--cwd`/`--workdir <dir>`, `--json` | Verify vendor CLI versions, `0700` `~/.port_session`, RO SQLite access, host sandbox permissions, and Git `info/exclude`. |

### Headless `--json` Machine Contract (`schema_version: 2`)

Passing `--json` implies `--no-launch` (unless `--launch` is explicitly added), routes all progress/warnings strictly to `stderr`, and emits a single flattened Schema-v2 JSON payload on `stdout`:

```json
{
  "schema_version": 2,
  "port_id": "ps-4f2a",
  "port_uuid": "0193b5e2-7c40-7a11-9b88-4f2a1c90e3d1",
  "direction": "claude->codex",
  "strategy_requested": "hybrid",
  "strategy_executed": "hybrid",
  "fallback_reason": null,
  "rolled_back": false,
  "source": { "vendor": "claude", "cli_version": "2.1.7", "session_id": "31f3f224-...", "disposition": "keep" },
  "target": { "vendor": "codex", "cli_version": "0.174.0", "session_id": "0193b5e2-...", "target_cwd": "/repo/.worktrees/port-ps-4f2a" },
  "counts": { "ir_turns": 28, "injected_turns": 14, "repaired_dangling_tools": 0, "externalized_blobs": 2, "redactions": 1, "dropped_events": 0 },
  "degradation_codes": ["INFO_MODEL_TIER_MAPPED"],
  "capsule_path": "/repo/.worktrees/port-ps-4f2a/.port_session/ps-4f2a/capsule.md",
  "archive_dir": "/Users/dev/.port_session/archives/0193b5e2-7c40-7a11-9b88-4f2a1c90e3d1",
  "launch_argv": ["codex", "-C", "/repo/.worktrees/port-ps-4f2a", "-p", "ps-4f2a", "resume", "0193b5e2-..."],
  "exit_code": 0,
  "error_code": null
}
```

---

## Development & Hermetic Offline Test Suite

The test suite (`138` tests across unit, SQLite WAL, real Git worktrees/submodules/orphans, and all `6` cross-vendor pairs × `{keep, archive, delete}` with SHA-256 post-rollback verification) runs 100% offline with zero network or paid API calls:

```bash
.venv/bin/pytest -v
```

---

## Specifications & Ground-Truth Research

- **System Architecture & Specifications (`docs/specs/`):**
  - [`docs/specs/architecture.md`](docs/specs/architecture.md) — Python 3.12 package DAG, Canonical IR schemas, and adapter/translator contracts (`ARCH-01`)
  - [`docs/specs/01-lifecycle-git-worktrees.md`](docs/specs/01-lifecycle-git-worktrees.md) — Session discovery, liveness hazards, 2PC state machine, and Steps 0–7 dirty worktree cloner (`SPEC-01`)
  - [`docs/specs/02-environment-memory-matrix.md`](docs/specs/02-environment-memory-matrix.md) — 6-way rules, 13-layer memory, skills, plugins, hooks, MCPs, and 5-tier permissions (`SPEC-02`)
  - [`docs/specs/03-context-capsule-ux.md`](docs/specs/03-context-capsule-ux.md) — Strategy C `capsule.md`, leaf redaction, blob externalization, and CLI/`--json` UX (`SPEC-03`)
- **Empirical Harness Research (`docs/research/`):**
  - [`docs/research/01-antigravity-agy.md`](docs/research/01-antigravity-agy.md) — Google Antigravity (`agy` v1.5.29) storage, SQLite/LS RPC, and 64-char plugin constraints
  - [`docs/research/02-claude-code.md`](docs/research/02-claude-code.md) — Anthropic Claude Code (`claude` v2.1.x) JSONL UUID DAG, Auto Memory, and settings hierarchy
  - [`docs/research/03-openai-codex.md`](docs/research/03-openai-codex.md) — OpenAI Codex CLI (`codex` v0.174.0) rollout JSONL, `state_5.sqlite` watermarks, and 4-layer TOML
  - [`docs/research/04-oss-landscape.md`](docs/research/04-oss-landscape.md) — Open-source cross-harness session portability landscape analysis
