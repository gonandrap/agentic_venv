# Open-Source Landscape: Cross-Vendor AI Coding Session Porting & Environment Translation

> **Scope & Verification Note**
> Ground-truth CLI flags, subcommands, and local storage layouts for `agy` (`1.5.29`), `claude` (`v2.1.x` spec), and `codex` (`0.174.0`) were cross-verified against [01-antigravity-agy.md](file:///Users/gonzalo.raposo/contribution/port_session/docs/research/01-antigravity-agy.md), [02-claude-code.md](file:///Users/gonzalo.raposo/contribution/port_session/docs/research/02-claude-code.md), [03-openai-codex.md](file:///Users/gonzalo.raposo/contribution/port_session/docs/research/03-openai-codex.md), local `--help` outputs inside the macOS workspace sandbox, and public upstream repository/specification indexes (`search_web`). Where upstream manifest details are not publicly indexed or vary across CLI releases, they are explicitly marked below.

---

## Executive Summary

1. **`andyed/session-cartographer` solves concurrent multi-agent collaboration, NOT session migration.** It is a local-first MCP server and hook plugin (`~/.cartographer/` SQLite + JSONL + BM25 / optional warm semantic search) that lets simultaneously running sessions in Claude Code, Codex CLI, and Antigravity (`agy`) search shared history (`recall`) and pass live notes (`tell`, `standup`) with edit-collision guardrails (`PreToolUse` / `PreInvocation`). It **does not** convert native session transcripts, resume a session in another CLI, migrate git worktrees/dirty state, archive source sessions, or translate rules/skills/MCP/hooks. **Recommendation:** Do **not** depend on it as a library; build a purpose-built canonical IR for `port_session`, optionally borrowing its zero-LLM local transcript indexing concept for large archived transcripts.
2. **Existing OSS divides cleanly into two disconnected halves:**
   - **Transcript-only converters** (`xhluca/session-migrate`, `Dicklesworthstone/cross_agent_session_resumer` [`casr`], `bakhtiersizhaev/ai-session-bridge`, `inmzhang/transession`, `FacuVCanale/session-bridge`) translate chat/tool history JSONL/SQLite files, **explicitly stripping** MCP servers, rules (`CLAUDE.md`/`AGENTS.md`/`GEMINI.md`), skills, hooks, permissions, dirty files, and git worktrees.
   - **Static config syncers** (`intellectronica/ruler`, `dyoshikawa/rulesync`, `steipete/mcporter`) translate rules, skills (`SKILL.md`), subagents, and MCP configs across agents, **ignoring** live conversation state, git worktrees, and session lifecycles.
   - **Critical Legal Finding:** `Dicklesworthstone/cross_agent_session_resumer` (`casr`) uses a **non-OSI custom "MIT License with OpenAI/Anthropic Rider"** that virally strips all license rights from OpenAI, Anthropic, their affiliates, representatives, and automated/evaluation pipelines. **Never depend on `casr` or copy code from it.**
3. **Recommended Context Reinstatement Architecture for `port_session`: Strategy C (Capsule-Backed Hybrid).**
   - **Pure Strategy A (Native Transcript Injection)** is **brittle/unsafe for `agy` as a target**: while exporting *from* `agy` CLI `1.5.29` is clean via its untruncated UTF-8 audit mirror (`~/.gemini/antigravity-cli/brain/<id>/.system_generated/logs/transcript_full.jsonl`), authoritative resumable state lives in internal `CortexStep` SQLite databases (`~/.gemini/antigravity-cli/conversations/<uuid>.db`) with surface-ownership checks (`casr` marks `agy` `write: false`, and `xhluca/session-migrate` can only write Antigravity DBs via fragile host binary-digest pinning that breaks on `agy update`). Pure Strategy A is also **high-churn for `codex`** (which evolved from plain `rollout-*.jsonl` $\rightarrow$ transitional `session_index.jsonl` $\rightarrow$ `state_5.sqlite` watermark backfill + `event_msg` hydration + `codex migrate-rollouts` paginated thread history in `0.174.0`).
   - **Pure Strategy B (Structured Context Capsule + Native Interactive Bootstrap Prompt)** works universally across `agy -i`, `claude`, and `codex`, never breaks on vendor upgrades, and preserves 100% of transcripts in an externalized `0700` local archive, but loses native TUI scrollback bubbles in `claude`/`codex`.
   - **Strategy C (Hybrid)** always emits a lossless **Canonical Session Archive (`~/.port_session/archives/<id>/`, `0700`) + Secret-Scrubbed Context Capsule (`<workdir>/.port_session/<id>/capsule.md`, `0600`)** first, uses **verified, pair-atomic Native Transcript Injection** where open and safe (`claude`, `codex`), and seamlessly uses **Capsule + Interactive Bootstrap (`agy -i "<bootstrap>"`)** for `agy` targets or whenever target schema validation fails.

---

## 1. Deep Dive: `andyed/session-cartographer`

### 1.1 Repository Profile

| Field | Finding | Verification Status |
| :--- | :--- | :--- |
| **Repository URL** | `https://github.com/andyed/session-cartographer` | Verified |
| **Category** | Local-first multi-harness MCP server, hook plugin, and web explorer | Verified |
| **Target Harnesses** | Anthropic **Claude Code**, OpenAI **Codex CLI**, Google **Antigravity (`agy`)** | Verified |
| **Installation Model** | `git clone https://github.com/andyed/session-cartographer.git` + local MCP & hook registration | Verified via release announcements |
| **Runtime / Storage** | Local SQLite (`cartographer.db` + BM25 FTS) + append-only JSONL under `~/.cartographer/`, optional local warm daemon ("Turbo Mode") for vector/semantic embeddings, local web UI (`/carto`) | Verified architectural components; exact `package.json`/`pyproject.toml` dependency versions & `LICENSE` file text are **not yet indexed** in public web search |

> [!WARNING]
> **Unverified License Notice:** Because `andyed/session-cartographer` is a recently published repository whose `LICENSE` manifest is not yet indexed in public search caches, treat its code as **all-rights-reserved / unverified license** until inspected directly via a non-sandboxed clone. Do not copy source code from it.

### 1.2 Session Discovery & Event Capture Across Vendors

Rather than acting as an offline batch converter across every IDE on disk, `session-cartographer` hooks into **active** harness lifecycles across three CLI/IDE ecosystems (**Claude Code**, **Codex**, and **Antigravity `agy`**; Cursor is not a primary target of its 3-harness hook model):

1. **Lifecycle Hooks (`PreToolUse` / `PostToolUse` / `PreInvocation`):**
   - Registers `PreToolUse` (and post-execution capture hooks) in Claude Code and Codex CLI workflows, and `PreInvocation` hooks in Antigravity (`agy`).
   - Records file edits, shell commands, git commits, research notes, and session transcript events into local append-only `.jsonl` logs and indexes metadata into SQLite (`~/.cartographer/`) with **zero LLM token/API overhead** during capture.
2. **Session & File-Touch Tracking:**
   - Tracks active session IDs, working directories, and per-file modification timestamps across connected harnesses so any harness knows which peer session touched which file most recently.

### 1.3 Transcript Parsing & Context Reinstatement Mechanism

**How does `session-cartographer` reinstate context into a different vendor?**

It **uses MCP + Lifecycle Hook Injection**, **NOT** native session JSONL synthesis or one-shot Markdown handoff files:

- **Pull-based Cross-Agent Recall (`recall` / `/remember`):** Exposes MCP tools over `stdio` JSON-RPC (`recall`, `/remember`). When a developer switches to or runs a second harness (e.g., moving from Claude Code to `agy` or `codex`), the agent calls `recall` to run BM25 keyword search (serverless default) or sub-second local semantic vector search (`/turbo` warm backend) across transcripts, edits, commits, and notes captured from other harnesses.
- **Push-based Live Peer Messaging (`tell` & `standup`):**
  - `tell`: Sends a targeted note from one active session to another (e.g., *"Re-read `foo.js`, I just landed a commit under you"*). Claude Code and Codex surface queued messages on the next prompt/hook boundary; Antigravity (`agy`) injects them before the next model turn via its `PreInvocation` hook.
  - `standup`: Aggregates cross-session status updates across concurrently running agents.
- **Interactive Inspection (`/carto`):** Launches a local web UI displaying unified search across harnesses, session diffs, and a live execution flow map.

### 1.4 Coverage Matrix: Strengths vs. Gaps for `port_session`

| Capability | `andyed/session-cartographer` Coverage | Notes |
| :--- | :--- | :--- |
| **Live concurrent multi-agent coordination** | **Strong** | `tell`, `standup`, shared recall across running `claude`, `codex`, `agy` sessions |
| **Edit-collision prevention** | **Strong** | `PreToolUse` warns an agent before overwriting a file recently modified by another harness |
| **Zero-LLM local search across transcripts** | **Strong** | SQLite/BM25 out-of-the-box + optional `/turbo` warm semantic backend |
| **One-shot session handoff / native `--resume`** | **None** | Does not synthesize native `.jsonl`/SQLite sessions or generate standalone handoff capsules |
| **Source session archival / deletion** | **None** | Does not archive/clean old source sessions (`codex archive/delete`, `agy conversations clean`) |
| **Git worktree migration & dirty/untracked state** | **None** | Assumes agents already share or manually coordinate working directories |
| **Rules & memory file translation** | **None** | Does not translate `CLAUDE.md` $\leftrightarrow$ `AGENTS.md` $\leftrightarrow$ `GEMINI.md` or auto-memory stores |
| **Skills, plugins, hooks, & MCP config porting** | **None** | Requires manual installation of its own MCP server/hooks; does not port user MCPs or skills |
| **Sandbox & permission policy mapping** | **None** | Does not translate `--sandbox`, approval policies, or allow/deny tool rules |

### 1.5 Build vs. Depend Verdict on `session-cartographer`

- **Do NOT depend on `andyed/session-cartographer` as a library or runtime dependency.**
  1. **Architectural mismatch:** `session-cartographer` is a persistent cross-agent coordination bus requiring MCP server registration and hooks in every harness. `port_session` needs deterministic, standalone point-in-time session + environment migration (`source_vendor` $\rightarrow$ `target_vendor`) that works even on a vanilla installation without background daemons.
  2. **License & packaging risk:** No published npm/PyPI/crates package and unindexed license file.
- **Design pattern worth adapting (clean-room):** Storing the full raw source transcript in a local zero-LLM searchable archive alongside a compact handoff summary ensures the target agent can look up exact historical tool outputs (`grep`/BM25) without blowing up its initial context window.

---

## 2. Broader Open-Source Landscape

### 2.1 Cross-Agent Session Converters, Checkpointers, & Exporters

| Project | URL | License | Language | Maturity | Exact Scope |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **`session-migrate` (`smigrate` / OAV)** | `https://github.com/xhluca/session-migrate` | **MIT** | Python (`uv`) | Active; 18 harnesses | Parses native transcripts into a versioned event-timeline IR (`user`, `assistant`, `system`, `tool`, `image`, `tool_call`, `tool_result`) + **content-free Schema-v2 loss manifest**; projects to target harnesses (`claude`, `codex`, `antigravity` [binary-pinned], `cursor`, `pi`, `opencode`, etc.) |
| **`casr` (`cross_agent_session_resumer`)** | `https://github.com/Dicklesworthstone/cross_agent_session_resumer` | **MIT + OpenAI/Anthropic Rider (NON-OSI!)** | Rust | Mature CLI (`casr`) | Canonical IR converter with atomic `fsync` writes, read-back verification, `.bak` backups. Supports `claude`, `codex`, `gemini` R/W; **`agy` is READ-ONLY (`write: false`)** |
| **`ai-session-bridge`** | `https://github.com/bakhtiersizhaev/ai-session-bridge` | **MIT** | TypeScript (Node 18+/22.5+) | Active | Bidirectional `claude2codex` / `codex2claude` + Claude web JSON import; maps tool names (`Bash` $\leftrightarrow$ `exec_command`); writes Codex `rollout-*.jsonl` + legacy `session_index.jsonl` + `state_5.sqlite` |
| **`transession`** | `https://github.com/inmzhang/transession` | **MIT** | Rust | Focused utility | Bidirectional Claude Code $\leftrightarrow$ Codex CLI session translator via portable JSON IR; resolves session IDs and auto-launches target CLI |
| **`session-bridge`** | `https://github.com/FacuVCanale/session-bridge` | **MIT** | Python | Lightweight script | Bidirectional `claude-to-codex` / `codex-to-claude` JSONL converter with basic tool name mapping (`shell_command` $\leftrightarrow$ `Bash`) |
| **`entire` (`entireio/cli`)** | `https://github.com/entireio/cli` | **MIT** | Go | Funded OSS (`entire.io`) | Git-integrated AI session recorder; attaches prompts, transcripts, tool calls, token usage, and file diffs as Git checkpoints (`claude`, `codex`, `cursor`, `gemini`) for rewind/audit |
| **`SpecStory` (`getspecstory`)** | `https://github.com/specstoryai/getspecstory` | **Apache-2.0 / MIT** | Go | Mature CLI + IDE ext | Wrapper/syncer (`specstory run`, `specstory sync`) normalizing `claude`, `codex`, `cursor`, `gemini` sessions into versionable `.specstory/history/*.md` Markdown files |
| **`claude-code-log` (`cclog`)** | `https://github.com/daaain/claude-code-log` | **MIT** | Python | Mature viewer | Parses `~/.claude/projects/**/*.jsonl` transcripts into structured Markdown and interactive HTML timelines |

#### Key Technical Takeaways from Session Converters

> [!CAUTION]
> **Do NOT use or reference `Dicklesworthstone/cross_agent_session_resumer` (`casr`) code.**
> Its custom **"OpenAI/Anthropic Rider"** (`Copyright (c) 2026 Jeffrey Emanuel`) virally applies to all Derivative Works and explicitly revokes all license grants for OpenAI, LLC, Anthropic, PBC, their affiliates, anyone acting on their behalf, and any automated evaluation/ML pipeline. Clean-room only; zero dependency or code borrowing.

1. **Why `xhluca/session-migrate` is the closest MIT-licensed reference—and where its Antigravity writer proves Strategy C:**
   - Its 5-stage pipeline (**Source Reader $\rightarrow$ Bounded Parse $\rightarrow$ Versioned Event Timeline IR $\rightarrow$ Target Projection $\rightarrow$ Content-Free Schema-v2 Loss Manifest**) is the cleanest architectural precedent in OSS. Notably, its Schema-v2 manifest records only SHA-256 digests, `dropped_events` counters, and warning codes—**zero message or tool bodies**—preventing secret/prompt leakage in audit logs.
   - **Crucial Antigravity Writer Caveat:** Although `session-migrate` includes a clean-room Antigravity SQLite+Protobuf trajectory writer, it can only do so safely by enforcing **strict host binary-digest and version pinning** against a specific Antigravity binary—meaning routine `agy update` releases break native writes until codecs are re-pinned! Furthermore, `session-migrate` **deliberately strips** MCP runtime configs, hooks, rules/memory files, permission modes, git worktrees, and dirty/untracked workspace verification.
2. **Why `bakhtiersizhaev/ai-session-bridge` exposes the churn of Vendor Storage Engines:**
   - Early converters (`FacuVCanale/session-bridge`) only wrote `~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl`.
   - Transitional Codex releases added `~/.codex/session_index.jsonl` and `~/.codex/state_5.sqlite`, forcing `ai-session-bridge` to add direct SQLite table mutations.
   - By **`codex-cli 0.174.0`** (verified locally in [03-openai-codex.md](file:///Users/gonzalo.raposo/contribution/port_session/docs/research/03-openai-codex.md)), `session_index.jsonl` is **gone**, `codex app-server` manages `state_5.sqlite` via WAL mode + `backfill_state.last_watermark` lexicographical scanning, picker visibility requires `event_msg` records (`preview <> ''`), and `codex migrate-rollouts` is introducing `history_mode: "paginated"` (`ordinal`-indexed lines)—proving why native injection must avoid fighting live daemon SQLite locks and always maintain a Capsule fallback.

---

### 2.2 Cross-Agent Configuration, Rules, Skills, & Protocol Ecosystem

| Project / Standard | URL | License | Language / Spec | Maturity | Exact Scope & Leverage Assessment |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **`dyoshikawa/rulesync`** | `https://github.com/dyoshikawa/rulesync` | **MIT** | TypeScript | Mature, high velocity | **Bidirectional** (`init`, `generate`, `import`, `convert`, `fetch` via `.rulesync/`) across `claude`, `codex`, `gemini`, `cursor`, etc. Covers rules (`CLAUDE.md`, `GEMINI.md`, `AGENTS.md`), MCP servers, slash commands, ignore files, subagents, and skills. **Best OSS reference for config schema mappings.** |
| **`intellectronica/ruler`** | `https://github.com/intellectronica/ruler` | **MIT** | TypeScript | Mature (`@intellectronica/ruler`) | **Unidirectional** single-source-of-truth compiler from `.ruler/` + `ruler.toml` to 20+ agents (`CLAUDE.md`, `AGENTS.md`, `.mcp.json`, `.claude/skills/`, subagents, `.gitignore`). Less suited to ad-hoc `vendor A -> vendor B` porting without forcing `.ruler/` adoption. |
| **`steipete/mcporter`** | `https://github.com/steipete/mcporter` | **MIT** | TypeScript | Active | Converts MCP server definitions into direct CLI tool calls (`mcporter call ...`) usable by any shell-capable agent without context-window tool bloat; useful fallback when a target harness cannot load a specific MCP transport. |
| **`aaif-goose/goose`** *(formerly `block/goose`)* | `https://github.com/aaif-goose/goose` | **Apache-2.0** | Rust | Production (Linux Foundation AAIF) | Full open-source coding agent using SQLite session stores, native MCP client/host extensions, `AGENTS.md`, and modular skills/recipes. Useful clean-room reference for MCP + skill discovery. |
| **Agent Skills (`SKILL.md`)** | `https://agentskills.io` / `https://github.com/agentskills/agentskills` | **Apache-2.0** (spec/code), **CC-BY-4.0** (docs) | Open Standard (AAIF / Linux Foundation) | Industry standard | Portable `my-skill/SKILL.md` (YAML frontmatter `name`, `description` + Markdown body + `scripts/`, `references/`). **Supported natively by `claude`, `codex`, and `agy`** (`~/.agents/skills/`, `.agents/skills/`, `.claude/skills/`). **Gotcha:** `agy` v1.5.24+ workspace `.agents/{skills,plugins}.json` **rejects external symlinks, `../`, and external absolute paths**—workspace-ported skills for `agy` must be physically materialized/copied inside `.agents/skills/`! |
| **`AGENTS.md`** | `https://agents.md` / `https://github.com/agentsmd/agents.md` | **Apache-2.0 / MIT** | Open Standard (AAIF / Linux Foundation) | Industry standard | Root/nested Markdown instruction file read natively by **`codex`** and **`agy`**. For **`claude`** (which reads `CLAUDE.md` and `.claude/rules/`), `port_session` can bridge via `@AGENTS.md` import inside `CLAUDE.md` without duplicating content. |
| **Model Context Protocol (MCP)** | `https://modelcontextprotocol.io` | **MIT** | JSON-RPC 2.0 (`stdio`, HTTP/SSE) | Universal standard | Supported natively by `claude`, `codex`, and `agy`. **Critical Scoping & Secret Rules:** (1) `agy` has **no standalone workspace `.mcp.json`** (`agy mcp add` mutates global `~/.gemini/config/mcp_config.json`), so workspace-scoped MCPs for `agy` must be packaged in an enabled workspace plugin (`.agents/plugins/<ported>/mcp_config.json`); (2) **never escalate user-scoped MCP secrets into repo-scoped files**, and always preserve `${ENV_VAR}` / `bearer_token_env_var` indirection verbatim. |
| **Agent Client Protocol (ACP)** | `https://agentclientprotocol.com` / `https://github.com/zed-industries/agent-client-protocol` | **Apache-2.0** | JSON-RPC 2.0 (`stdio`) | Growing (`agy acp` built-in; Claude/Codex adapters) | Editor $\leftrightarrow$ Agent protocol (`session/new`, `session/load`, `session/prompt`). **Limitation:** `session/load` asks a single vendor's ACP server to reload *its own* prior session ID (and `agy acp` even rejects Antigravity Desktop trajectories with `-32002`); ACP does **not** inject foreign vendor transcripts. |

---

## 3. Architectural Synthesis for `port_session`: Context Reinstatement Strategies

### 3.1 Ground-Truth Vendor Capabilities Matrix (`agy`, `claude`, `codex`)

| Dimension | Antigravity (`agy` `1.5.29` verified) | Claude Code (`claude` `v2.1.x` spec) | Codex CLI (`codex` `0.174.0` verified) |
| :--- | :--- | :--- | :--- |
| **Authoritative On-Disk Store** | **Internal SQLite (`CortexStep`):** `~/.gemini/antigravity-cli/conversations/<uuid>.db` (`+ .db-wal`, shared summary DB, surface-ownership tags). *(Legacy/Desktop surfaces used `.pb` files.)* | **Semi-open DAG JSONL:** `~/.claude/projects/<encoded-cwd>/<uuid>.jsonl` (`uuid` $\leftrightarrow$ `parentUuid` tree; `sessions-index.json` picker cache; Auto Memory under `<encoded-git-common-root>/memory/`) | **Dual-Layer Rollout JSONL + Daemon SQLite:** `$CODEX_HOME/sessions/YYYY/MM/DD/rollout-<UTC_TS>-<uuid>.jsonl` + `state_5.sqlite` (`threads` table, `backfill_state.last_watermark`, `"legacy"` vs `"paginated"` history) |
| **Clean Transcript Export Source** | **Lossless UTF-8 JSONL Mirror:** `~/.gemini/antigravity-cli/brain/<id>/.system_generated/logs/transcript_full.jsonl` (typed `tool_calls[].args` + `thinking`) + `steps/<idx>/output.txt` + `brain/<id>/{task,implementation_plan,walkthrough}.md` | `~/.claude/projects/<encoded-cwd>/<uuid>.jsonl` (read real `cwd` from JSONL/index, never invert lossy `<encoded-cwd>` slug!) + `<uuid>/subagents/` | `$CODEX_HOME/sessions/YYYY/MM/DD/rollout-*.jsonl` (or `archived_sessions/rollout-*.jsonl`) |
| **Native Resume CLI** | `agy --resume <id>` / `agy --conversation <id>` / `agy -c` *(reads `<uuid>.db`, NOT `transcript_full.jsonl`!)* | `claude --resume <id_or_jsonl_path>` / `claude -c` / `--fork-session` | `codex resume [UUID] [PROMPT]` / `codex fork [UUID] [PROMPT]` *(UUID lookup scans `*-<UUID>.jsonl` directly)* |
| **Interactive Bootstrap CLI** | **`agy -i "<prompt>"`** (`--prompt-interactive`) | **`claude --append-system-prompt-file <path> "<prompt>"`** (via `execvp` argv, never shell `$(cat ...)`!) | **`codex -C <dir> "<prompt>"`** (or `codex resume <UUID> "<prompt>"`) |
| **Session Cleanup / Archival CLI** | `agy conversations list`, `agy conversations clean --yes <id>`, `agy conversations compact <id>` | Archive/move `<uuid>.jsonl` + update `sessions-index.json` (after liveness check) | `codex archive <SESSION>`, `codex unarchive <SESSION>`, `codex delete --force <UUID>` |
| **Environment, Plugin & Worktree Mechanics** | `--settings <json\|path>` (ephemeral!), `--add-dir <dir>`, `--mode`, `--sandbox`, **`agy plugin import [claude\|gemini]`**; **no `--worktree` flag** (must `chdir` to existing worktree); workspace MCP via `.agents/plugins/<ported>/mcp_config.json` (no external symlinks) | `--settings <file\|json>`, `--mcp-config <file>`, `--add-dir <dir>`, `--permission-mode`; `chdir` into existing worktree (do **not** pass `--worktree`, which creates a new worktree!) | `-c key=value` (TOML override), `-C <existing_worktree>` (do **not** pass `--worktree` when reusing an active worktree!), `--add-dir <dir>`, `-p <profile>`, `-s <sandbox_mode>` |

---

### 3.2 Comparing the Three Context Reinstatement Strategies

#### Strategy A: Pure Native Transcript Injection
*Synthesize the target vendor's internal on-disk database/JSONL format and invoke `<vendor> --resume <new-id>`.*

- **`agy` Target Assessment — FAIL (Brittle / Unsafe):**
  - While **reading** from `agy` CLI `1.5.29` is clean via `brain/<id>/.system_generated/logs/transcript_full.jsonl`, `transcript_full.jsonl` is a **one-way export mirror**: synthesizing it alone causes `agy --conversation <id>` to fail with `conversation "<id>" not found` or `trajectory not found`.
  - Writing resumable state into `~/.gemini/antigravity-cli/conversations/<uuid>.db` requires synthesizing undocumented internal protobuf-backed `CortexStep` records, step maps, and surface-ownership tags (`agy` is sandbox-protected against self-writes here, `casr` hardcodes `write: false`, and `xhluca/session-migrate` requires brittle binary-digest pinning that breaks on `agy update`).
- **`codex` Target Assessment — VIABLE IF WATERMARK & `event_msg` INVARIANTS MET, BUT VERSION-SENSITIVE:**
  - In `codex-cli 0.174.0`, direct `state_5.sqlite` mutation while `codex app-server` is running risks WAL contention and tight schema coupling across upgrades (`codex migrate-rollouts`, `history_mode: "paginated"`).
  - However, per live testing in [03-openai-codex.md](file:///Users/gonzalo.raposo/contribution/port_session/docs/research/03-openai-codex.md), `codex resume <UUID>` works **without mutating `state_5.sqlite`** when two invariants hold: (1) write `rollout-<NOW_UTC_TS>-<UUID>.jsonl` under `$CODEX_HOME/sessions/<NOW_YYYY>/<NOW_MM>/<NOW_DD>/` (current UTC date/time so `backfill_state.last_watermark` lexicographical scan auto-indexes it on `app-server` startup), and (2) emit `event_msg` (`user_message` / `agent_message`) records alongside `response_item` records so `preview <> ''` and UI `turns` hydrate properly. Even so, relying *exclusively* on Strategy A without a Capsule fallback leaves `port_session` exposed if future Codex versions retire legacy rollout parsing.
- **`claude` Target Assessment — VIABLE WITH STRICT DAG & API INVARIANTS:**
  - `claude --resume <uuid_or_path>` natively loads synthesized `~/.claude/projects/<encoded-cwd>/<uuid>.jsonl` files, giving full scrollable TUI history.
  - **Strict Invariants Required ([02-claude-code.md](file:///Users/gonzalo.raposo/contribution/port_session/docs/research/02-claude-code.md)):** (1) unbroken `uuid` $\leftrightarrow$ `parentUuid` chain starting from `parentUuid: null`; (2) `realpath(cwd)` canonicalization before `encodeProjectPath`; (3) strict `user` $\leftrightarrow$ `assistant` alternation and `tool_use` / `tool_result` ID pairing (synthesizing error `tool_result` or stripping trailing interrupted `tool_use` to prevent Anthropic API HTTP 400); (4) **never** forging `thinking.signature` on Codex/Gemini reasoning blocks (omit foreign `thinking` blocks to avoid `400 Invalid 'signature'`); (5) ending on an `assistant` turn and upserting `sessions-index.json` (`fileMtime`) + `custom-title`.

#### Strategy B: Pure Structured Context Capsule + Native Initial Prompt / Handshake
*Emit an externalized `0700` session archive (`~/.port_session/archives/<id>/`) + a compact, secret-scrubbed workspace capsule (`<workdir>/.port_session/<id>/capsule.md`, `0600`) and launch `<vendor>` interactively via `execvp` (no shell interpolation).*

- **`agy` Assessment — EXCELLENT:**
  - `agy -i "Read .port_session/<id>/capsule.md to restore full context from our prior session, verify git status, and continue."` (executed with `cwd=<workdir>`) launches the interactive TUI, loads the capsule on Turn 1, and persists a native `<new-uuid>.db` conversation automatically.
- **`codex` Assessment — EXCELLENT:**
  - `codex -C <workdir> "Read .port_session/<id>/capsule.md ..."` starts an interactive TUI session rooted in the exact workspace/worktree with zero `app-server` / rollout schema coupling.
- **`claude` Assessment — EXCELLENT:**
  - `claude --append-system-prompt-file .port_session/<id>/capsule.md "Confirm restored context from the appended port capsule, check git status, and await instructions."` (invoked directly via `execvp` argv array—**never** `$(cat ...)` shell substitution, avoiding `ps aux` argv exposure and `ARG_MAX` limits!).
- **Limitation of Pure Strategy B:**
  - In `claude` and `codex`, scrolling up in the TUI shows only the bootstrap turn rather than native historical chat bubbles, and spends ~2k–6k input tokens on Turn 1.

#### Strategy C: Capsule-Backed Hybrid (RECOMMENDED)
*Always materialize the externalized `0700` Lossless Archive + Secret-Scrubbed Workspace `capsule.md` + Content-Free `manifest.json` first; perform pair-atomic, byte/token-budgeted Native Transcript Injection for `claude` and `codex` (verified via typed read-back check), and use Capsule + Interactive Bootstrap (`agy -i`) natively for `agy` and as an automatic fallback for all targets.*

```mermaid
flowchart TD
    SRC["Source Session + Workspace\n(agy | claude | codex)"] --> EXTRACT["1. Safe Source Extractor\n- agy: brain/<id>/.system_generated/logs/transcript_full.jsonl + steps/ + *.md\n- claude: <uuid>.jsonl (walk leaf->root parentUuid DAG, real cwd)\n- codex: rollout-*.jsonl + sqlite3.backup snapshot\n- Snapshot Git branch, existing worktree path, dirty/untracked SHA-256"]
    EXTRACT --> IR["2. Canonical Session & Environment IR (Pydantic v2)\n- Event Timeline + >16KB/base64 media externalized to blobs/<sha256>\n- Scoped Environment Graph (user vs workspace MCP, rules, skills, sandbox)\n- Content-Free Schema-v2 Loss/Translation Manifest"]
    IR --> BUNDLE["3. Split Secure Port Storage\n- ~/.port_session/archives/<id>/ (0700): transcript.jsonl, transcript.md, blobs/\n- <workdir>/.port_session/<id>/ (0700/0600, git rev-parse --git-path info/exclude):\n  secret-scrubbed capsule.md + content-free manifest.json"]
    BUNDLE --> ENV["4. Scope-Preserving Environment Staging\n- User MCP -> user config / 0600 ephemeral flag (preserve ${ENV_VAR})\n- Workspace MCP -> .mcp.json | codex config | agy .agents/plugins/<ported>/\n- Copy SKILL.md into agy .agents/skills/ (no external symlinks)\n- chdir / -C into EXISTING worktree (never pass --worktree on reuse!)"]
    ENV --> TARGET{"5. Target Vendor Adapter"}

    TARGET -->|"claude"| CLAUDE_INJ["Synthesize ~/.claude/projects/<encoded-cwd>/<uuid>.jsonl\n- Pair-atomic byte/token tail window + Capsule summary\n- Valid parentUuid chain, paired tool_use/result, omit foreign thinking\n- Upsert sessions-index.json + Pydantic read-back check"]
    TARGET -->|"codex"| CODEX_INJ["Synthesize sessions/<NOW_UTC>/rollout-<NOW_TS>-<uuid>.jsonl\n- Pair-atomic tail window + Capsule summary\n- Emit both response_item & event_msg (preview <> '')\n- Zero live state_5.sqlite lock contention + read-back check"]
    TARGET -->|"agy (or --strategy capsule)"| CAPSULE_BOOT["Direct execvp Interactive Bootstrap\n- agy -i '<short bootstrap>' [--settings ...]\n- codex -C <workdir> '<short bootstrap>'\n- claude --append-system-prompt-file capsule.md '<short bootstrap>'"]

    CLAUDE_INJ -->|"Valid"| RESUME_CC["execvp: claude --resume <uuid>"]
    CLAUDE_INJ -->|"Validation Error"| CAPSULE_BOOT
    CODEX_INJ -->|"Valid"| RESUME_COD["execvp: codex -C <workdir> resume <uuid> '<delta>'"]
    CODEX_INJ -->|"Validation Error"| CAPSULE_BOOT

    RESUME_CC --> CLEAN["6. Liveness-Guarded Two-Phase Source Cleanup\n(--archive-source / --delete-source)"]
    RESUME_COD --> CLEAN
    CAPSULE_BOOT --> CLEAN
```

### 3.3 Side-by-Side Strategy Comparison Matrix

| Criterion | Strategy A: Pure Native Injection | Strategy B: Pure Capsule + Bootstrap | Strategy C: Hybrid (Recommended) |
| :--- | :--- | :--- | :--- |
| **Works with `agy` as Target** | **No / Brittle** (`<uuid>.db` `CortexStep` requires binary-digest pinning that breaks on `agy update`) | **Yes** (`agy -i "<bootstrap>"`) | **Yes** (uses Capsule + `agy -i` natively for `agy`) |
| **Works with `agy` as Source** | **Yes** (via `transcript_full.jsonl` + `steps/` + `brain/*.md`) | **Yes** (via `transcript_full.jsonl` + `steps/` + `brain/*.md`) | **Yes** (100% lossless via `transcript_full.jsonl` + `steps/` + `brain/<id>/*.md`, `<uuid>.db` backup fallback) |
| **Works with `claude` as Target** | Yes, if `parentUuid` DAG, `tool_use` pairing, & signature stripping hold | **Yes** (`claude --append-system-prompt-file` + prompt) | **Yes** (verified pair-atomic `.jsonl` + `--resume`, auto-fallback to Strategy B) |
| **Works with `codex` as Target** | Works in `0.174.0` via `<NOW_UTC>` rollout + `event_msg`, fragile across major storage migrations | **Yes** (`codex -C <dir> "<bootstrap>"`) | **Yes** (`<NOW_UTC>` rollout + `event_msg` + `codex resume`, auto-fallback to Strategy B) |
| **Survives CLI Upgrades** | **Poor** (schema shifts silently hide/reject sessions) | **100% Immune** (public CLI flags only) | **100% Resilient** (read-back validator falls back to Capsule with zero data loss) |
| **TUI Scrollback Experience** | Native bubbles (`claude`, `codex` only) | Starts at Turn 1 with structured summary | Native bubbles on `claude`/`codex` + clean Turn 1 capsule on `agy` |
| **Multi-MB Logs & Base64 Images** | Breaks context caps or `Grep` if dumped inline | **Handled cleanly** (externalized to `blobs/<sha256>`) | **Handled cleanly** (`blobs/<sha256>` externalization + pair-atomic byte/token windowing) |
| **Secret & Scope Safety** | High risk if raw `.env`/tokens copied across scopes | **Safe** with `0700` `~/.port_session/archives` + scope rules | **Safe** (`0700`/`0600` split storage, scrubbed `capsule.md`, content-free `manifest.json`, `${ENV_VAR}` preserved) |

---

## 4. Concrete Recommendations for `port_session`

1. **Build a Clean-Room MIT/Apache-2.0 Canonical IR Using Permissive Python Building Blocks:**
   - **Strict Dependency Ban:** Zero code or dependency from `casr` (viral OpenAI/Anthropic Rider) or `andyed/session-cartographer` (wrong problem domain + unindexed license).
   - **Recommended Permissive Python Libraries:**
     - **`tomlkit` (MIT)** *(never `tomli-w`!)*: Python's stdlib `tomllib` is read-only, and `tomli-w` destroys all developer comments, key ordering, and inline tables in `~/.codex/config.toml`. Use `tomlkit` for lossless, comment-preserving AST edits to `[mcp_servers.<name>]` and `[projects."<path>"]`.
     - **`pydantic` v2 (MIT)** *(or `msgspec`, **BSD-3-Clause**)*: Strict typed models for the Canonical Session IR, content-free `manifest.json`, and pre-launch read-back validation of synthesized Claude/Codex `.jsonl` ledgers.
     - **Python stdlib `sqlite3.Connection.backup`**: Consistent online snapshot reads of WAL-mode SQLite databases (`$CODEX_HOME/state_5.sqlite`, `~/.gemini/antigravity-cli/conversations/<uuid>.db`) into a temp file before querying, avoiding any lock contention with running daemons.
   - **Clean-Room Design Patterns to Adopt:**
     - From **`xhluca/session-migrate` (MIT)**: Bounded source reader $\rightarrow$ typed event timeline IR $\rightarrow$ **content-free Schema-v2 `manifest.json`** (SHA-256 digests, `dropped_events` counts, warning codes; zero message/tool bodies).
     - From **`dyoshikawa/rulesync` (MIT)**: Bidirectional schema mapping tables for rules (`CLAUDE.md` $\leftrightarrow$ `AGENTS.md` $\leftrightarrow$ `GEMINI.md`), MCP servers, skills, and subagents.

2. **Enforce Split Storage, Secret Scrubbing, & Blob Externalization on Every Port:**
   - **Archive Outside Workspace (`~/.port_session/archives/<port-id>/`, mode `0700` dir / `0600` files):**
     - Store full untruncated `transcript.jsonl`, line-numbered `transcript.md`, and content-addressed `blobs/<sha256>.<ext>` (for base64 images/PDFs and tool outputs **>16 KB**, keeping `transcript.md` fast and safe for agent `Grep`/`Read`) outside the repo root so secrets captured in historical shell outputs never leak into `docker build` contexts, `rsync`, or cloud-synced project folders. Grant agent read access on demand via `--add-dir ~/.port_session/archives/<port-id>` only when requested.
   - **Workspace Capsule (`<workdir>/.port_session/<port-id>/`, mode `0700` dir / `0600` files):**
     - Store only the secret-scrubbed `capsule.md` (high-confidence token/key/Bearer redaction + warning codes) and content-free `manifest.json`.
     - **Worktree-Safe Git Exclude:** Never hardcode `<workdir>/.git/info/exclude` (in linked Git worktrees, `<workdir>/.git` is a regular `gitdir:` file, causing `ENOTDIR`!). Resolve the exclude path dynamically via `git -C <workdir> rev-parse --git-path info/exclude` (which resolves to `$GIT_COMMON_DIR/info/exclude`), `mkdir -p` its parent `info/` directory, append `.port_session/` idempotently, and skip cleanly if `git rev-parse` exits non-zero (non-Git directory).

3. **Use `transcript_full.jsonl` for `agy` Export and `agy -i` + Capsule for `agy` Import:**
   - **Exporting FROM `agy` (`1.5.29`):** Read `~/.gemini/antigravity-cli/brain/<id>/.system_generated/logs/transcript_full.jsonl` (stripping `<USER_REQUEST>`/`<ADDITIONAL_METADATA>` harness wrappers on `USER_INPUT`, preserving typed JSON `tool_calls[].args` and `thinking` on `PLANNER_RESPONSE`, attaching `steps/<step_idx>/output.txt` overflow logs, and bundling `brain/<id>/{task,implementation_plan,walkthrough}.md`). Use `sqlite3.backup` on `conversations/<uuid>.db` only as a metadata/non-CLI fallback.
   - **Importing INTO `agy` (`1.5.29`):** Never synthesize `<uuid>.db`. Materialize workspace customizations inside `.agents/` (**copying** files physically because `agy` v1.5.24+ rejects external symlinks and `../`), package workspace-scoped MCP servers into `.agents/plugins/<ported>/mcp_config.json` (and optionally leverage `agy plugin import claude` / `agy plugin import gemini` for user-scope plugins), pass ephemeral session overrides via `agy --settings`, and `execvp` `agy -i "<short bootstrap prompt>"` inside `<workdir>`.

4. **Harden Native Injection for `claude` and `codex` with Pair-Atomic Windowing & Exact `0.174.0` / `v2.1.x` Invariants:**
   - **Pair-Atomic Byte/Token-Budgeted Tail Windowing:** Size injected history by byte + estimated token budget for the target model, slicing **only** at complete turn boundaries so a `tool_use` / `function_call` is **never** separated from its `tool_result` / `function_call_output`, and prepend `capsule.md` at the trim boundary when older turns are compacted.
   - **Claude Target (`v2.1.x`):** Canonicalize `realpath(cwd)` before `encodeProjectPath`; maintain an unbroken `parentUuid: null` $\rightarrow$ leaf UUID v4 chain; repair/strip trailing interrupted `tool_use` blocks; **omit** foreign `thinking` blocks (never emit empty/fake `signature`); end on an `assistant` turn; upsert `sessions-index.json` (`fileMtime`) + `custom-title`; and on Strategy B fallback, invoke `claude --append-system-prompt-file <path>` via `execvp` (never `$(cat ...)` shell expansion).
   - **Codex Target (`0.174.0`):** Do **not** write obsolete `session_index.jsonl` or fight live `codex app-server` WAL locks on `state_5.sqlite`. Write `rollout-<NOW_UTC_TS>-<UUID>.jsonl` under `$CODEX_HOME/sessions/<NOW_YYYY>/<NOW_MM>/<NOW_DD>/` (above `backfill_state.last_watermark`) containing **both** `response_item` and `event_msg` (`user_message` / `agent_message`) records so `preview <> ''` and UI `turns` hydrate automatically, then `execvp` `codex -C <workdir> resume <UUID> "<delta prompt>"`.

5. **Preserve Scope, Secrets, & Existing Git Worktrees Across Environment & Lifecycle Operations:**
   - **Strict Scope & Secret Hygiene:** Map user-scope MCPs/settings strictly to user-scope target files or `0600` ephemeral CLI flags (`claude --mcp-config`, `agy --settings`)—**never** writing user secrets into repo-scoped `.mcp.json` or `.agents/plugins/`. Preserve `${ENV_VAR}` and Codex `bearer_token_env_var` indirection verbatim without dereferencing runtime environment values.
   - **Existing Worktree Reuse (`chdir` / `-C`, NOT `--worktree`):** When porting a session already inside a linked Git worktree, verify SHA-256 checksums of staged, unstaged, and untracked files, then `chdir` directly into that **existing worktree path** (or pass `codex -C <existing_worktree>`). **Never** pass `claude --worktree` or `codex --worktree` when reusing an active worktree, as `--worktree` creates a brand-new worktree and strands uncommitted dirty/untracked files behind!
   - **Liveness-Guarded Two-Phase Source Cleanup:** Before honoring `--archive-source` or `--delete-source` (`codex archive`/`codex delete --force <UUID>`, `agy conversations clean --yes <id>`, or archiving Claude's `<uuid>.jsonl`), verify both (1) target read-back validation succeeded and (2) the source session is **not actively running** (check `ConversationService/GetConversation` `runState != RUN_STATE_RUNNING` in `agy` when LS is active, process/FD/`mtime` heuristics for `claude`, and daemon active-thread status for `codex`).
