# Anthropic Claude Code (`claude` CLI) — Architecture, Storage & Environment Specification

> **Target Subject:** Anthropic Claude Code (`claude` CLI, v2.1.x — 2025/2026 specification)  
> **Purpose:** Ground-truth reverse-engineering & official specification reference for cross-vendor session and environment porting (`port_session`).  
> **Verification Status:** Verified against official Claude Code documentation (`code.claude.com`), JSON Schema Store (`claude-code-settings.json`), and open-source transcript/CLI specifications. Version-dependent behaviors are explicitly marked.

---

## 1. Session Storage & Transcript Schema

Claude Code stores all user-level state, conversation transcripts, checkpoints, and auto-memory on the local filesystem. By default, the root configuration directory is `~/.claude/` (overridable via the `CLAUDE_CONFIG_DIR` environment variable), paired with a global state registry file at `~/.claude.json` (or `$CLAUDE_CONFIG_DIR/.claude.json`).

### 1.1 Directory Layout Under `~/.claude/` and `~/.claude.json`

```text
~/.claude.json                                    # Global state registry, OAuth/account metadata, user & local-scope MCP servers, per-project trust state
~/.claude/
├── CLAUDE.md                                     # Global user-level instructions loaded into every session
├── settings.json                                 # Global user settings, permissions, env vars, hooks, enabled plugins
├── history.jsonl                                 # Global chronological append-only log of user prompts across all projects
├── rules/                                        # Global modular user rules (*.md, optional paths: frontmatter)
├── skills/                                       # Global user skills (<skill-name>/SKILL.md)
├── commands/                                     # Legacy global custom slash commands (*.md)
├── agents/                                       # Global custom subagent definitions (*.md)
├── plugins/                                      # Installed marketplaces, cached plugin bundles, and ~/.claude/plugins/data/<id>/
├── ide/                                          # Active IDE WebSocket integration lockfiles (<port>.lock)
├── sessions/
│   └── <pid>.json                                # Live CLI/TUI process registry (updated in-place on /resume or /clear!)
├── tasks/
│   └── <session-uuid-or-CLAUDE_CODE_TASK_LIST_ID>/ # Persistent structured task state (v2.1+ replacement for todos/)
│       ├── <task-id>.json                        # Task object (id, subject, description, activeForm, status, blocks, blockedBy)
│       └── .lock                                 # Task list concurrency lockfile
├── plans/
│   └── <slug>.md                                 # Plan-mode implementation artifacts (overridable via settings.json plansDirectory)
├── file-history/
│   └── <session-uuid>/                           # Pre-edit file backups used by Esc+Esc / /rewind checkpoints
├── todos/                                        # Legacy per-session todo lists (<session-uuid>-agent-<id>.json; deprecated in v2.1+)
└── projects/
    └── <encoded-project-path>/                   # Per-CWD (for transcripts) or per-Git-root (for memory) namespace
        ├── sessions-index.json                   # Metadata cache powering interactive `claude --resume` / `/resume` picker
        ├── <session-uuid>.jsonl                  # Primary conversation transcript (append-only JSON Lines — Source of Truth)
        ├── <session-uuid>/                       # Per-session auxiliary directory (v2.1+)
        │   └── subagents/
        │       ├── agent-<agentId>.jsonl         # Isolated subagent transcript (joined via parent toolUseResult.agentId)
        │       └── agent-<agentId>.meta.json     # Subagent identity & metadata mapping
        ├── agent-<shortId>.jsonl                 # Legacy flat subagent transcript location (pre-v2.1)
        └── memory/                               # Auto Memory directory (keyed by Git common root when inside a repo)
            ├── MEMORY.md                         # Auto-loaded memory index (first 200 lines / 25 KB)
            └── <topic>.md                        # On-demand topic memory files (e.g., debugging.md, feedback_testing.md)

# Runtime Temporary Directory ($CLAUDE_CODE_TMPDIR; defaults to /tmp/claude-<uid>/ on macOS/Linux, %LOCALAPPDATA%\Temp\claude\ on Windows)
/tmp/claude-<uid>/
└── <encoded-project-path>/
    └── <session-uuid>/
        └── tasks/
            └── <task-id>.output                  # Live stdout/stderr stream for background Bash commands (run_in_background / Ctrl+B)
```

### 1.2 `<encoded-project-path>` Computation Rules

Claude Code maps an absolute filesystem path to a flat directory name inside `~/.claude/projects/` by replacing **every non-ASCII-alphanumeric character** with a hyphen (`-`), subject to a **200-character length cap with deterministic hash suffixing**.

#### Exact Transformation Function (`cli.js`)
```typescript
export function encodeProjectPathShort(absPath: string): string {
  // Canonicalize symlink/realpath first if OS resolves it (e.g. /var -> /private/var on macOS),
  // strip trailing slash (except root), then replace every non-[a-zA-Z0-9] char with '-'
  const normalized = absPath.replace(/[\\/]+$/, "");
  const sanitized = normalized.replace(/[^a-zA-Z0-9]/g, "-");
  if (sanitized.length <= 200) {
    return sanitized;
  }
  // >200 chars: Claude Code truncates to sanitized.slice(0, 200) and appends "-<hash(fullPath)>"
  // to stay safely below OS NAME_MAX (255 bytes). Because the internal hash digest is an
  // unexported cli.js implementation detail (version-dependent), see Export/Import rules below!
  throw new Error("Path exceeds 200 chars; resolve via prefix scan or claude --resume <file.jsonl>");
}
```

#### Exact Character Escaping Matrix ($\le 200$ Characters)

| Input Character | Escaped Output | Example Input | Encoded Directory Name |
| :--- | :--- | :--- | :--- |
| Forward slash (`/`) | `-` | `/Users/foo/bar` | `-Users-foo-bar` |
| Dot (`.`) | `-` | `/Users/gonzalo.raposo/app` | `-Users-gonzalo-raposo-app` |
| Underscore (`_`) | `-` | `/Users/gonzalo.raposo/contribution/port_session` | `-Users-gonzalo-raposo-contribution-port-session` |
| Hidden dir (`/.`) | `--` | `/Users/foo/.config/tool` | `-Users-foo--config-tool` |
| Space (` `) | `-` | `/Users/foo/My Project` | `-Users-foo-My-Project` |
| Hyphen (`-`) | `-` | `/Users/foo/my-app` | `-Users-foo-my-app` |
| Worktree path | `-` | `/Users/foo/repo/.claude/worktrees/feat-1` | `-Users-foo-repo--claude-worktrees-feat-1` |
| Windows drive & `\` | `-` | `C:\Users\foo\my_repo` | `C--Users-foo-my-repo` |
| Long path ($>200$ chars) | `slice(0,200)` + `-<hash>` | Deep monorepo / `.claude/worktrees/<very-long-branch>` | `<first-200-sanitized-chars>-<deterministic-hash>` |

> **Critical Porting Nuances:**
> 1. **Lossy (One-Way) Encoding:** Because `/`, `.`, `_`, ` `, and `-` all collapse to `-` (and paths $>200$ chars are truncated), you **cannot** reliably invert `<encoded-project-path>` back into a filesystem path by string replacement alone. **Always** read `cwd` from the `"user"` records in `<session-uuid>.jsonl` or `projectPath` from `sessions-index.json` when exporting from Claude Code.
> 2. **Handling $>200$-Character Paths Safely in `port_session`:**
>    - **On Export:** If `sanitized.length > 200`, scan candidate directories matching `~/.claude/projects/${sanitized.slice(0, 200)}*` and confirm exact ownership by comparing `sessions-index.json` `projectPath` or `.jsonl` record `cwd === realpath(targetDir)`.
>    - **On Import:** If `sanitized.length > 200`, first check if a matching `~/.claude/projects/${sanitized.slice(0, 200)}-*` directory already exists on disk (verifying `cwd`/`projectPath`) and reuse it. If no directory exists yet, remember that `claude --resume /abs/path/to/<session-uuid>.jsonl` loads a transcript from **any** path directly and initializes Claude Code's canonical hashed project folder on the next turn.
> 3. **Transcript Path vs. Auto-Memory Path in Git Worktrees:**
>    - **Session transcripts (`<session-uuid>.jsonl`)** are stored under `<encoded-cwd>` of the **specific worktree or subdirectory** where `claude` was launched (e.g., `-Users-foo-repo--claude-worktrees-feat-1`).
>    - **Auto Memory (`memory/MEMORY.md`)** is stored under `<encoded-git-common-root>` resolved from the parent Git repository root (`git rev-parse --git-common-dir`), so all worktrees of the same repository share one `memory/` directory.

---

### 1.3 `sessions-index.json` Schema

Located at `~/.claude/projects/<encoded-project-path>/sessions-index.json`. This file is a **derived metadata cache** used by the interactive `/resume` and `claude --resume` TUI picker.

```json
{
  "version": 1,
  "entries": [
    {
      "sessionId": "31f3f224-f440-41ac-9244-b27ff054116d",
      "fullPath": "/Users/gonzalo.raposo/.claude/projects/-Users-gonzalo-raposo-contribution-port-session/31f3f224-f440-41ac-9244-b27ff054116d.jsonl",
      "fileMtime": 1765474679000,
      "firstPrompt": "Implement the session converter for Claude Code",
      "customTitle": "claude-session-converter",
      "summary": "Implemented Claude Code JSONL session exporter and importer",
      "messageCount": 24,
      "created": "2026-12-11T17:10:00.000Z",
      "modified": "2026-12-11T17:37:59.000Z",
      "gitBranch": "main",
      "projectPath": "/Users/gonzalo.raposo/contribution/port_session",
      "isSidechain": false
    }
  ]
}
```

* **`version`** (`number`): Currently `1`.
* **`entries`** (`array`): List of session index objects.
* **`fileMtime`** (`number`): Unix epoch milliseconds (`stat.mtimeMs` of the `.jsonl` file).
* **`customTitle`** (`string`, optional): Set when `--name` or `/rename` was used.
* **`summary`** (`string`, optional): Auto-generated session title/summary.

#### Companion Runtime & Task State Schemas (`~/.claude/tasks/` & `~/.claude/sessions/`)

1. **Structured Tasks (`~/.claude/tasks/<session-uuid-or-CLAUDE_CODE_TASK_LIST_ID>/<id>.json`, v2.1+):**
   Replaces legacy `~/.claude/todos/`. Powered by built-in `TaskCreate`, `TaskUpdate`, `TaskGet`, and `TaskList` tools (directly portable to/from Antigravity `task.md` and Codex `update_plan`). Setting `CLAUDE_CODE_TASK_LIST_ID` shares a task directory across sessions.
   ```json
   {
     "id": "1",
     "subject": "Implement JSONL DAG parser",
     "description": "Index all UUID records before filtering progress/system nodes.",
     "activeForm": "Implementing JSONL DAG parser",
     "status": "in_progress",
     "blocks": ["2"],
     "blockedBy": [],
     "metadata": {}
   }
   ```
   *(`status` enum: `"pending" | "in_progress" | "completed"`.)*

2. **Live Session PID Registry (`~/.claude/sessions/<pid>.json`):**
   Written when a `claude` process starts and **updated dynamically in-place** when the user switches sessions via `/resume` or resets via `/clear` inside a running TUI:
   ```json
   {
     "pid": 48210,
     "sessionId": "31f3f224-f440-41ac-9244-b27ff054116d",
     "cwd": "/Users/gonzalo.raposo/contribution/port_session",
     "startedAt": 1765473000123,
     "kind": "interactive",
     "entrypoint": "cli",
     "name": "claude-session-converter"
   }
   ```

---

### 1.4 `<session-uuid>.jsonl` Exact Record Schema

Each `<session-uuid>.jsonl` file is UTF-8 encoded JSON Lines (one JSON object per line, `\n`-delimited). Conversational turns and progress events form a **directed acyclic graph (DAG)** via `uuid` and `parentUuid` (plus `logicalParentUuid` across compactions). When rewinding (`Esc+Esc`) or branching inside a session, multiple records share a `parentUuid`; Claude Code reconstructs the active branch by walking backward from the latest non-sidechain leaf `uuid`.

> **Two Mandatory Parser Rules for Real-World `.jsonl` Files:**
> 1. **Build the Full `uuid` $\rightarrow$ Record Map BEFORE Filtering `type`:** Real transcripts contain `"type": "progress"` (often **80–90% of all lines**) and `"type": "system"` records that sit directly inside the `uuid` $\leftarrow$ `parentUuid` chain! Filtering lines to `type === "user" || type === "assistant"` *before* walking `parentUuid` breaks parent links and truncates the transcript. Always index **every** line with a `uuid`, walk the DAG first, and filter out `progress`/`system`/`saved_hook_context` nodes *after* path reconstruction.
> 2. **Coalesce Consecutive `assistant` Records Sharing `message.id` (`msg_...`):** During streaming of a multi-block turn (`thinking` + `text` + parallel `tool_use` blocks), Claude Code appends **multiple consecutive `type: "assistant"` lines with the exact same `message.id`** (each holding one or a subset of `message.content` blocks and repeating `message.usage`), linked via `uuid`/`parentUuid`. Exporters **must** merge consecutive `assistant` nodes on the active branch that share `message.id` (concatenating `message.content` in order and deduplicating `message.usage`) so parallel `tool_use` blocks stay grouped ahead of their single `user` `tool_result` turn.

#### Common Envelope Fields (`user`, `assistant`, `progress`, `system` records)

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| `parentUuid` | `string \| null` | Yes | `uuid` of the immediately preceding DAG node, or `null` for session root **and** `compact_boundary` records! |
| `logicalParentUuid` | `string` | On `compact_boundary` | Pre-compaction leaf `uuid` bridging across a `compact_boundary` (`parentUuid: null`) to earlier history. |
| `isSidechain` | `boolean` | Yes | `false` for main thread turns; `true` for subagent/auxiliary sidechain executions. |
| `isCompactSummary` | `boolean` | On post-compact `user` | `true` on the synthetic `type: "user"` summary record immediately following a `compact_boundary`. |
| `userType` | `string` | Yes | Always `"external"` for standard CLI users. |
| `cwd` | `string` | Yes | Absolute working directory path at the moment the record was written. |
| `sessionId` | `string` | Yes | UUID v4 matching `<session-uuid>` filename. |
| `version` | `string` | Yes | Claude Code CLI semver (e.g., `"2.1.346"`). |
| `gitBranch` | `string` | Optional | Current Git branch name (e.g., `"main"`, `"HEAD"`, or `""` outside Git). |
| `type` | `string` | Yes | Record discriminator: `"user"`, `"assistant"`, `"progress"`, `"system"`, `"summary"`, `"custom-title"`, `"pr-link"`, `"file-history-snapshot"`, `"queue-operation"`, `"saved_hook_context"`. |
| `uuid` | `string` | Yes (DAG nodes) | Unique UUID v4 primary key for this specific JSONL line. |
| `timestamp` | `string` | Yes | ISO-8601 UTC timestamp (e.g., `"2026-12-11T17:37:59.123Z"`). |
| `message` | `object` | On `user`/`assistant` | Anthropic Messages API-shaped message object (`role`, `content`, plus `id`, `model`, `usage` on `assistant`). |
| `toolUseResult` | `object \| string` | On `tool_result` user turns | Rich harness metadata (`stdout`, `stderr`, `filenames`, patches; for `Task`/`Agent` subagent calls, `toolUseResult.agentId` joins to `<session-uuid>/subagents/agent-<agentId>.jsonl`). Optional on import! |
| `requestId` | `string` | Optional | Anthropic API `req_...` identifier on `assistant` records. |

#### Record Type 1: Human Prompt (`type: "user"`)
`message.content` can be either a plain `string` or an array of content blocks (`[{"type": "text", "text": "..."}]` or `"image"` blocks).

```json
{
  "parentUuid": null,
  "isSidechain": false,
  "userType": "external",
  "cwd": "/Users/gonzalo.raposo/contribution/port_session",
  "sessionId": "31f3f224-f440-41ac-9244-b27ff054116d",
  "version": "2.1.346",
  "gitBranch": "main",
  "type": "user",
  "message": {
    "role": "user",
    "content": "Inspect package.json and run the test suite."
  },
  "uuid": "e2dbdfef-3699-4d96-8027-24a09d5cd58d",
  "timestamp": "2026-12-11T17:10:01.100Z"
}
```

#### Record Type 2: Assistant Response (`type: "assistant"`)
Contains an Anthropic API `message` payload (`role: "assistant"`). On disk in native sessions, a turn like the one below is frequently emitted as **three consecutive `type: "assistant"` records sharing `"id": "msg_019Z8X7Y6W5V4U3T2S1R"`** (line A: `[thinking]`, line B: `[text]`, line C: `[tool_use]`), chained via `parentUuid`. When synthesizing a `.jsonl` on import, writing a single consolidated `assistant` record per turn (as shown below, minus unsigned `thinking`) is completely valid and cleaner.

```json
{
  "parentUuid": "e2dbdfef-3699-4d96-8027-24a09d5cd58d",
  "isSidechain": false,
  "userType": "external",
  "cwd": "/Users/gonzalo.raposo/contribution/port_session",
  "sessionId": "31f3f224-f440-41ac-9244-b27ff054116d",
  "version": "2.1.346",
  "gitBranch": "main",
  "type": "assistant",
  "message": {
    "id": "msg_019Z8X7Y6W5V4U3T2S1R",
    "type": "message",
    "role": "assistant",
    "model": "claude-sonnet-4-5-20250929",
    "content": [
      {
        "type": "thinking",
        "thinking": "Let me check package.json first and then execute npm test.",
        "signature": "ErUBCkYICBgCIkD..."
      },
      {
        "type": "text",
        "text": "I'll check `package.json` and run the tests."
      },
      {
        "type": "tool_use",
        "id": "toolu_01AbCdEfGhIjKlMnOpQrStUv",
        "name": "Bash",
        "input": {
          "command": "npm test",
          "description": "Run test suite"
        }
      }
    ],
    "stop_reason": "tool_use",
    "stop_sequence": null,
    "usage": {
      "input_tokens": 1842,
      "cache_creation_input_tokens": 0,
      "cache_read_input_tokens": 14200,
      "output_tokens": 135
    }
  },
  "requestId": "req_011CaBcDeFgHiJkLmNoPqRsT",
  "uuid": "7b84c7a2-1111-48cc-9b12-9c927f8a1102",
  "timestamp": "2026-12-11T17:10:04.450Z"
}
```

#### Record Type 3: Tool Execution Result (`type: "user"` with `tool_result`)
In the Anthropic Messages protocol, tool outputs are sent back inside a **`type: "user"`** record whose `message.role` is `"user"` and `message.content` contains `tool_result` blocks matching each `tool_use.id` from the parent `assistant` message.

```json
{
  "parentUuid": "7b84c7a2-1111-48cc-9b12-9c927f8a1102",
  "isSidechain": false,
  "userType": "external",
  "cwd": "/Users/gonzalo.raposo/contribution/port_session",
  "sessionId": "31f3f224-f440-41ac-9244-b27ff054116d",
  "version": "2.1.346",
  "gitBranch": "main",
  "type": "user",
  "message": {
    "role": "user",
    "content": [
      {
        "type": "tool_result",
        "tool_use_id": "toolu_01AbCdEfGhIjKlMnOpQrStUv",
        "content": "PASS src/converter.test.ts\nTests: 14 passed, 14 total",
        "is_error": false
      }
    ]
  },
  "toolUseResult": {
    "stdout": "PASS src/converter.test.ts\nTests: 14 passed, 14 total",
    "stderr": "",
    "interrupted": false,
    "isImage": false
  },
  "uuid": "9c123f8e-4444-42aa-8111-3a811c9f2203",
  "timestamp": "2026-12-11T17:10:07.890Z"
}
```

#### Non-Message / Control Record Types in `<session-uuid>.jsonl`

1. **`type: "summary"`** (Session auto-title / summary header or footer):
   ```json
   {
     "type": "summary",
     "summary": "Porting session transcripts to Claude Code JSONL",
     "leafUuid": "d4e5f6a7-8888-49bb-9222-1b922d0a3304"
   }
   ```
2. **`type: "custom-title"`** (Written by `/rename` or `--name`):
   ```json
   {
     "type": "custom-title",
     "customTitle": "auth-refactor-port",
     "sessionId": "31f3f224-f440-41ac-9244-b27ff054116d"
   }
   ```
3. **`type: "system"` (`subtype: "compact_boundary"`) + Post-Compaction `isCompactSummary: true` Pair:**
   When `/compact` or auto-compaction runs, Claude Code appends a `compact_boundary` record with **`"parentUuid": null`** (intentionally severing backward active-window traversal!) while storing the pre-compaction leaf UUID in **`"logicalParentUuid"`**, immediately followed by a synthetic `type: "user"` record flagged with **`"isCompactSummary": true`**:
   ```json
   {
     "parentUuid": null,
     "logicalParentUuid": "9c123f8e-4444-42aa-8111-3a811c9f2203",
     "isSidechain": false,
     "userType": "external",
     "cwd": "/Users/gonzalo.raposo/contribution/port_session",
     "sessionId": "31f3f224-f440-41ac-9244-b27ff054116d",
     "version": "2.1.346",
     "type": "system",
     "subtype": "compact_boundary",
     "content": "Conversation compacted",
     "compactMetadata": { "trigger": "manual", "preTokens": 148200 },
     "uuid": "a1111111-2222-4333-8444-555555555555",
     "timestamp": "2026-12-11T17:30:00.000Z"
   }
   {
     "parentUuid": "a1111111-2222-4333-8444-555555555555",
     "isSidechain": false,
     "isCompactSummary": true,
     "isVisibleInTranscriptOnly": true,
     "userType": "external",
     "cwd": "/Users/gonzalo.raposo/contribution/port_session",
     "sessionId": "31f3f224-f440-41ac-9244-b27ff054116d",
     "version": "2.1.346",
     "type": "user",
     "message": {
       "role": "user",
       "content": "This session is being continued from a previous conversation that ran out of context. The conversation is summarized below:\n..."
     },
     "uuid": "b2222222-3333-4444-9555-666666666666",
     "timestamp": "2026-12-11T17:30:00.050Z"
   }
   ```
4. **`type: "progress"`** (Live tool/subagent streaming progress — **participates in the `uuid`/`parentUuid` DAG!**):
   ```json
   {
     "parentUuid": "7b84c7a2-1111-48cc-9b12-9c927f8a1102",
     "isSidechain": false,
     "userType": "external",
     "cwd": "/Users/gonzalo.raposo/contribution/port_session",
     "sessionId": "31f3f224-f440-41ac-9244-b27ff054116d",
     "version": "2.1.346",
     "type": "progress",
     "data": { "type": "bash_progress", "output": "Running suite...\n" },
     "toolUseID": "bash-progress-1",
     "parentToolUseID": "toolu_01AbCdEfGhIjKlMnOpQrStUv",
     "uuid": "8d999999-0000-4111-8222-333333333333",
     "timestamp": "2026-12-11T17:10:05.500Z"
   }
   ```
5. **`type: "pr-link"`** (Written when a session opens/links a PR; powers `claude --from-pr`):
   ```json
   {
     "type": "pr-link",
     "sessionId": "31f3f224-f440-41ac-9244-b27ff054116d",
     "prNumber": 42,
     "prUrl": "https://github.com/example/port_session/pull/42",
     "prRepository": "example/port_session",
     "timestamp": "2026-12-11T17:35:00.000Z"
   }
   ```
6. **`type: "file-history-snapshot"`** (Pre-edit undo state linking to `~/.claude/file-history/<session-uuid>/`):
   ```json
   {
     "type": "file-history-snapshot",
     "messageId": "e2dbdfef-3699-4d96-8027-24a09d5cd58d",
     "snapshot": {
       "messageId": "e2dbdfef-3699-4d96-8027-24a09d5cd58d",
       "trackedFileBackups": {},
       "timestamp": "2026-12-11T17:10:01.100Z"
     },
     "isSnapshotUpdate": false
   }
   ```
7. **`type: "queue-operation"` & `type: "saved_hook_context"`**: `queue-operation` tracks prompts queued asynchronously while Claude was busy (`operation: "enqueue" | "dequeue"`); `saved_hook_context` persists hook-injected context across turns.

---

### 1.5 Native JSONL Synthesis Feasibility (Crucial for `port_session`)

**Verdict: 100% FEASIBLE AND NATIVELY SUPPORTED.**

Writing a synthesized `<session-uuid>.jsonl` file directly into `~/.claude/projects/<encoded-project-path>/<session-uuid>.jsonl` allows `claude --resume <session-uuid>` (or `claude --resume /abs/path/to/<session-uuid>.jsonl` or `claude --continue`) to **natively load and continue the imported conversation** with full message and tool-call history!

#### Strict Invariants Required When Synthesizing `<session-uuid>.jsonl`

To avoid silent parser skips or Anthropic API `400 Bad Request` errors upon the next user prompt after `--resume`, a synthesized `.jsonl` file **must** obey these six invariants:

1. **Valid UUID v4 Lineage (`uuid` & `parentUuid`):**
   - Generate a valid lowercase UUID v4 for `<session-uuid>`, and set `"sessionId": "<session-uuid>"` on every record.
   - Line 1 (`type: "user"`) must have `"parentUuid": null`.
   - Every subsequent `user`/`assistant` record must have `"parentUuid"` equal to the exact `"uuid"` of the immediately preceding `user`/`assistant` record (forming a single unbroken chain).
2. **Strict Role Alternation & `tool_use` / `tool_result` Pairing:**
   - The Anthropic Messages API requires strict `user` $\leftrightarrow$ `assistant` alternation (or consecutive records of the same role that Claude Code merges, though strict alternation is safest).
   - **Every** `{"type": "tool_use", "id": "toolu_..."}` block inside an `assistant` message **must** be immediately followed in the next `user` message by a matching `{"type": "tool_result", "tool_use_id": "toolu_..."}` block. Orphaned `tool_use` blocks (e.g., from an interrupted Codex/Antigravity session) must either be given a synthetic `{"type": "tool_result", "tool_use_id": "...", "content": "[Interrupted before completion]", "is_error": true}` or have the trailing incomplete `tool_use` stripped.
   - Ensure `tool_use.id` matches `^[a-zA-Z0-9_-]+$` (e.g., `toolu_01...`).
3. **NEVER Synthesize `thinking` Blocks Without Cryptographic Signatures — AND Never Emit Empty `content: []`:**
   - Anthropic's API cryptographically verifies `thinking.signature` against the exact block bytes and prefix. Synthesizing a `{"type": "thinking", "thinking": "...", "signature": ""}` block from OpenAI `codex` reasoning or Gemini `agy` thoughts will trigger **`400 Invalid 'signature' in 'thinking' block`** when the user sends their next message!
   - **Solution:** Coalesce split turn items (e.g., Codex standalone `reasoning` + `message` + `function_call` items) into unified assistant turns *first*, then **strip/omit** unsigned `thinking`/`redacted_thinking` blocks (Anthropic API natively permits prior assistant turns without `thinking` blocks).
   - **Empty Content Guard:** If stripping `thinking` blocks from a reasoning-only or interrupted turn leaves an `assistant` message with `"content": []` (or `""`), **drop that empty `assistant` record completely** (re-linking `parentUuid` to its predecessor) and **coalesce any resulting adjacent `user` records** into a single `user` message! Leaving `"content": []` in `.jsonl` triggers **`400 Bad Request: all messages must have non-empty content`** on `--resume`.
4. **Canonicalize `cwd` Before Computing `<encoded-project-path>`:**
   - Use `fs.realpathSync(targetDir)` (important on macOS where `/tmp` $\rightarrow$ `/private/tmp` and symlinks exist) for both `"cwd"` inside JSONL lines and `encodeProjectPath(realpath)`.
5. **Update `sessions-index.json` + `custom-title` for Picker Visibility:**
   - While `claude --resume <session-uuid>` works *even without* `sessions-index.json`, the interactive `/resume` TUI picker reads `sessions-index.json` when present. Upsert an entry into `sessions-index.json` (matching `fileMtime: Math.floor(stat.mtimeMs)`) and optionally append a `{"type": "custom-title", "customTitle": "...", "sessionId": "..."}` record so users can find the ported session by name.
6. **End Transcript on an `assistant` Turn (or Complete `tool_result` + `assistant` Turn):**
   - Ending the synthesized transcript on a `type: "assistant"` text message leaves Claude Code cleanly waiting for the user's next prompt upon `claude --resume <session-uuid>`.

---

## 2. CLI Flags & Session Lifecycle

### 2.1 Core CLI Flags Reference

| Flag | Short | Argument | Behavior & Porting Relevance |
| :--- | :--- | :--- | :--- |
| `<prompt>` | — | `"[text]"` | Starts an interactive session and immediately submits `<prompt>` as the first turn (unlike `-p`, stays interactive afterward). |
| `--resume` | `-r` | `[id \| name \| path.jsonl]` | Resumes an existing session by UUID, custom `--name`, or **direct `.jsonl` file path**. If no value is passed, opens the interactive session picker. Can combine with positional `"<prompt>"`. |
| `--continue` | `-c` | — | Automatically resumes the most recently modified session in the current working directory's `<encoded-project-path>`. |
| `--from-pr` | — | `[number \| url]` | Resumes a session linked to a GitHub/GitLab/Bitbucket PR/MR number or URL (queries `"type": "pr-link"` JSONL metadata, or opens filtered picker). |
| `--fork-session` | — | — | Used with `--resume` or `--continue`. Branches the transcript into a **new** `<session-uuid>.jsonl` file while leaving the original session untouched. |
| `--session-id` | — | `<uuid>` | Forces a **new** session to use the exact specified UUID v4 as its `<session-uuid>`. Errors if that session ID already exists unless resuming. |
| `--name` | `-n` | `<string>` | Sets a human-readable session title (writes `custom-title` and displays in `/resume` and terminal title). |
| `--print` | `-p` | `"[prompt]"` | Non-interactive (headless/SDK) mode: runs the prompt to completion (executing allowed tools), prints output to stdout, writes `.jsonl` (unless `--no-session-persistence`), and exits. |
| `--output-format` | — | `text \| json \| stream-json` | Used with `-p`. `stream-json` emits real-time newline-delimited JSON events (including `system` init with `session_id`). |
| `--input-format` | — | `text \| stream-json` | Used with `-p` for streaming multi-turn JSON input over `stdin`. |
| `--no-session-persistence` | — | — | Used with `-p` to prevent writing `<session-uuid>.jsonl` to `~/.claude/projects/`. |
| `--bare` | — | — | Minimal startup mode for scripted `-p` calls: skips auto-discovery of `CLAUDE.md`, rules, skills, plugins, hooks, MCP servers, and auto-memory. |
| `--system-prompt` | — | `"<text>"` | **Replaces** Claude Code's core default system prompt with custom text (CLAUDE.md still loads unless `--bare`). |
| `--system-prompt-file` | — | `<path>` | Replaces core system prompt with contents of `<path>`. |
| `--append-system-prompt` | — | `"<text>"` | **Appends** instructions to the end of Claude Code's default system prompt (safest way to inject transient porting context!). |
| `--append-system-prompt-file` | — | `<path>` | Appends contents of `<path>` to default system prompt. |
| `--worktree` | `-w` | `[name]` | Creates/enters an isolated Git worktree at `<repo>/.claude/worktrees/<name>` on branch `worktree-<name>` (auto-generates name if omitted). Also accepts PR/MR URLs/numbers. |
| `--add-dir` | — | `<dir...>` | Grants file read/write workspace access to additional directories outside CWD. **Transient:** not persisted in `.jsonl`; must be re-passed on `--resume` unless saved in `settings.json` `permissions.additionalDirectories`. |
| `--mcp-config` | — | `<file-or-json...>` | Dynamically loads MCP servers from JSON file(s) or inline JSON string(s). **Transient** across sessions. |
| `--strict-mcp-config` | — | — | Ignores `.mcp.json`, `~/.claude.json`, and plugin MCP servers; uses *only* servers passed via `--mcp-config`. |
| `--settings` | — | `<file-or-json>` | Loads additional settings overrides from a JSON file (up to 2 MiB) or inline JSON string. |
| `--setting-sources` | — | `user,project,local` | Comma-separated filter restricting which settings scopes are loaded (useful for clean-room porting/testing). |
| `--permission-mode` | — | `<mode>` | One of: `default`, `acceptEdits`, `plan`, `auto`, `dontAsk`, `bypassPermissions`. |
| `--allowedTools` / `--allowed-tools` | — | `<rule...>` | Tool permission rules auto-approved for the session, e.g. `"Bash(git *)" "Read" "Edit"`. |
| `--disallowedTools` / `--disallowed-tools` | — | `<rule...>` | Tool permission rules hard-denied and hidden/blocked for the session. |
| `--tools` | — | `<tool...>` | Restricts the built-in toolset available to the model (`""` disables all tools; `"default"` enables all; `"Bash,Read,Edit"` restricts). |
| `--dangerously-skip-permissions` | — | — | Equivalent to `bypassPermissions` mode; auto-approves all non-denied tool calls without prompting (intended for isolated containers/VMs). |
| `--model` | — | `<alias-or-id>` | Sets active model: `sonnet`, `opus`, `haiku`, `opusplan`, or full ID (e.g., `claude-sonnet-4-5-20250929`, `claude-opus-4-6`). |
| `--fallback-model` | — | `<alias-or-id>` | Used with `-p` to automatically fall back when primary model returns 529 overloaded. |
| `--effort` | — | `low \| medium \| high \| max` | Controls extended thinking / reasoning budget. |
| `--agent` | — | `<agent-name>` | Runs the main session thread using a named subagent configuration from `.claude/agents/`. |
| `--agents` | — | `<json>` | Dynamically defines custom subagents inline via JSON for the session. |
| `--plugin-dir` | — | `<path>` | Loads an unpacked local plugin directory for the session. |
| `--max-turns` | — | `<int>` | Caps agentic loop turns in `-p` mode. |
| `--max-budget-usd` | — | `<float>` | Caps API spend in `-p` mode. |

---

### 2.2 Interactive vs. Background/Headless (`-p`) Sessions & Active Session Detection

#### Interactive vs. Headless (`-p`) Behavior
- **Interactive (`claude` / `claude -r <id>`):** Attaches a TUI (Ink/React terminal app) to the TTY, runs `SessionStart` hooks, loads `CLAUDE.md` + `MEMORY.md` + MCP servers, appends every user/assistant/tool turn immediately to `<session-uuid>.jsonl` (unbuffered line-by-line writes, not held only in memory), and triggers `SessionEnd` hooks on `/exit` or EOF.
- **Headless (`claude -p "..."`):** Uses the exact same `.jsonl` storage engine unless `--no-session-persistence` is passed! You can synthesize or run a headless turn (`claude -p --session-id <uuid> "..."`) and subsequently attach interactively via `claude --resume <uuid>`, or vice versa.

#### Detecting If a Claude Code Session Is Currently Active / Running
Claude Code does **not** hold an exclusive `flock` advisory lock on `<session-uuid>.jsonl` between turns (it opens/appends per event), and users can switch sessions mid-flight via `/resume` or `/clear` without changing process `argv`. Therefore, `port_session` must layer checks in this exact priority order before mutating or deleting a session or worktree:

1. **Live Session Registry Check — `~/.claude/sessions/<pid>.json` (Primary #1 Check):**
   - Scan all `~/.claude/sessions/*.json` files (respecting `$CLAUDE_CONFIG_DIR`).
   - Each file records `{"pid": <num>, "sessionId": "<uuid>", "cwd": "/abs/path", "startedAt": <ms>, "kind": "interactive" | ..., "entrypoint": "cli" | ..., "name": "..."}` and **updates `sessionId` dynamically in-place** whenever `/resume` or `/clear` runs inside a live TUI!
   - Verify process liveness via `kill -0 <pid>` (POSIX). If alive and `sessionId === targetUuid` (or `cwd` is inside the target worktree), the session/worktree is **actively running**.
2. **OS Process + CWD / Worktree & Argv Fallback Check:**
   - Find running `claude` processes (`pgrep -x claude` or process table scan for `claude` / `@anthropic-ai/claude-code`) to catch `--bare` or older CLI builds.
   - Check `lsof -a -d cwd -p <pid> -Fn` (macOS) or `readlink /proc/<pid>/cwd` (Linux) against target workspace/worktree, and inspect `ps -o pid=,command= -p <pid>` for `--resume <session-uuid>` / `--session-id <session-uuid>`.
3. **Background Bash Tasks Check (`/tmp/claude-<uid>/...` / `$CLAUDE_CODE_TMPDIR`):**
   - Inspect `${CLAUDE_CODE_TMPDIR:-/tmp/claude-$(id -u)}/<encoded-project-path>/<session-uuid>/tasks/*.output` (Windows: `%LOCALAPPDATA%\Temp\claude\...`). Open file descriptors (`lsof +D ...`) or actively growing `.output` files indicate detached/background shell commands spawned by that session (`run_in_background: true` / `Ctrl+B`).
4. **IDE Lockfiles (`~/.claude/ide/*.lock`):**
   - Each `.lock` file is JSON containing `pid`, `workspaceFolders`, `ideName`, and `authToken`. Validate `kill -0 <pid>` to detect active IDE-attached workspaces.
5. **Transcript `mtime` Safety Guard:**
   - If `<session-uuid>.jsonl` has `Date.now() - stat.mtimeMs < 30_000`, treat the session as potentially mid-turn and warn unless `--force` is passed.

---

### 2.3 Clean Deletion or Archiving of a Session on Disk

To cleanly delete or archive all disk artifacts belonging to `<session-uuid>` without leaving orphaned files or broken `/resume` picker entries (after confirming no live PID owns `<session-uuid>` in `~/.claude/sessions/*.json`):

1. **Primary Transcript:** Remove (or move to archive) `~/.claude/projects/<encoded-project-path>/<session-uuid>.jsonl`.
2. **Subagent Transcripts Directory (v2.1+):** Remove `~/.claude/projects/<encoded-project-path>/<session-uuid>/` (contains `subagents/agent-*.jsonl` and `agent-*.meta.json`).
3. **Update `sessions-index.json`:** Read `~/.claude/projects/<encoded-project-path>/sessions-index.json` (if present), filter out the entry where `entry.sessionId === "<session-uuid>"`, and atomically write back the file.
4. **Persistent Task List (v2.1+):** Remove `~/.claude/tasks/<session-uuid>/` (contains `<id>.json` task files and `.lock`; leave custom named lists created via `CLAUDE_CODE_TASK_LIST_ID` intact).
5. **Undo File Checkpoints:** Remove `~/.claude/file-history/<session-uuid>/`.
6. **Background Task Runtime Outputs:** Remove `${CLAUDE_CODE_TMPDIR:-/tmp/claude-$(id -u)}/<encoded-project-path>/<session-uuid>/` (Windows: `%LOCALAPPDATA%\Temp\claude\<encoded-project-path>\<session-uuid>\`).
7. **Legacy Todo State:** Remove any matching `~/.claude/todos/<session-uuid>-*.json` files.
8. **Optional Global Prompt Log Scrub:** Filter lines matching `"sessionId":"<session-uuid>"` out of `~/.claude/history.jsonl` (only needed for privacy/purge operations; harmless to leave for normal archiving).

---

## 3. Full Environment & Customizations

### 3.1 Instructions & Modular Rules (`CLAUDE.md` & `.claude/rules/*.md`)

#### Load Hierarchy (All Discovered Files Concatenate in Precedence Order)

| Priority (Broad $\rightarrow$ Specific) | Path | Git Tracked? | Loaded When |
| :--- | :--- | :--- | :--- |
| **1. Managed Policy** | macOS: `/Library/Application Support/ClaudeCode/CLAUDE.md`<br>Linux/WSL: `/etc/claude-code/CLAUDE.md`<br>Windows: `C:\ProgramData\ClaudeCode\CLAUDE.md` | Enterprise MDM | Every session startup (cannot be disabled by user settings). |
| **2. User Global** | `~/.claude/CLAUDE.md` and `~/.claude/rules/*.md` | No | Every session startup across all projects. |
| **3. Ancestor Directories** | `../CLAUDE.md` walking up from CWD toward `/` | Repo-dependent | Session startup (useful in monorepos when CWD is a package subdir). |
| **4. Project Root** | `./CLAUDE.md` **or** `./.claude/CLAUDE.md` | Yes | Session startup. |
| **5. Project Local** | `./CLAUDE.local.md` | No (gitignored) | Session startup (personal/machine overrides). |
| **6. Project Rules** | `./.claude/rules/**/*.md` | Yes | Startup if unconditional; lazy-loaded on file touch if `paths:` is set. |
| **7. Child Subdirectories** | `./packages/foo/CLAUDE.md` | Yes | **Lazy-loaded on demand** only when Claude reads/edits files in that subtree. |

#### `@path/to/import` Syntax
Any `CLAUDE.md` or rule file can inline other files at load time using `@path` tokens (outside Markdown code blocks/spans):
```markdown
See @README.md for overview and @docs/architecture.md for boundaries.
Personal workflow overrides: @~/.claude/my-team-notes.md
```
- Supports relative paths (resolved relative to the importing file, **not** CWD), project paths, and `~/` paths.
- Recursively expands imports up to a strict **4-hop maximum depth**.
- **External `@import` Security Approval Gate:** When a project-scoped `CLAUDE.md` imports files **outside** the project root (e.g., `@../shared/rules.md` or `@~/.claude/my-team-notes.md`), Claude Code displays a **one-time interactive approval dialog**. If declined — or if launched non-interactively (`claude -p`) before interactive approval is recorded — external imports remain **silently disabled**! Therefore, `port_session` should inline translated cross-vendor rules or write imported files inside `.claude/` within the repo rather than emitting external `@../` or `@~/` imports in project `CLAUDE.md`.

#### `.claude/rules/*.md` YAML Frontmatter (`paths:` Globs)
Markdown files inside `.claude/rules/` (supports nested subdirectories like `.claude/rules/frontend/react.md`) optionally include YAML frontmatter with `paths`:
```markdown
---
paths:
  - "src/api/**/*.ts"
  - "packages/sdk/**/*.{ts,tsx}"
---
# API & SDK Conventions
- Validate all request payloads with Zod schemas before handler execution.
```
- **Without `paths:`**: Loaded unconditionally into context at session startup alongside `CLAUDE.md`.
- **With `paths:`**: Deferred at startup to save context tokens; injected dynamically when Claude reads/writes a matching path.
- **YAML Quoting Requirement:** Always wrap `paths:` entries in double quotes (`"*.ts"`, `"{src,lib}/**"`). Unquoted globs starting with `*` or `{` are parsed by YAML as alias indicators or flow mappings, causing silent rule load failure!

---

### 3.2 Settings & Permissions (`settings.json`)

#### Settings Precedence (Highest $\rightarrow$ Lowest)
1. **Managed Settings** (`managed-settings.json` in system `ClaudeCode` directory, MDM/plist/registry, or server-managed policy) — **cannot be overridden**.
2. **CLI Arguments** (`--settings`, `--permission-mode`, `--allowedTools`, `--disallowedTools`, `--model`).
3. **Local Project Settings** (`.claude/settings.local.json`) — personal, gitignored.
4. **Shared Project Settings** (`.claude/settings.json`) — team-shared in Git.
5. **User Global Settings** (`~/.claude/settings.json`).

#### Exact `settings.json` Schema
```json
{
  "$schema": "https://json.schemastore.org/claude-code-settings.json",
  "model": "sonnet",
  "autoMemoryEnabled": true,
  "plansDirectory": "./.claude/plans",
  "cleanupPeriodDays": 30,
  "attribution": {
    "commit": "Co-Authored-By: Claude <noreply@anthropic.com>",
    "pr": "Generated with Claude Code"
  },
  "env": {
    "CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS": "1",
    "NODE_ENV": "development"
  },
  "permissions": {
    "defaultMode": "acceptEdits",
    "allow": [
      "Bash(npm run *)",
      "Bash(git status *)",
      "Bash(git diff *)",
      "Read(~/.zshrc)",
      "mcp__github__get_pull_request"
    ],
    "ask": [
      "Bash(git push *)",
      "Bash(rm -rf *)"
    ],
    "deny": [
      "Read(./.env)",
      "Read(./.env.*)",
      "Read(./secrets/**)",
      "WebFetch(domain:internal.corp)"
    ],
    "additionalDirectories": [
      "../shared-schemas"
    ]
  },
  "enabledPlugins": {
    "code-review@claude-plugins-official": true
  },
  "hooks": {}
}
```
*(Note: `"includeCoAuthoredBy": boolean` was deprecated in v2.0.62+ in favor of `"attribution": { "commit": "...", "pr": "..." }`.)*

#### Permission Rule Syntax & Evaluation Order
- **Evaluation Order:** **`deny` $\rightarrow$ `ask` $\rightarrow$ `allow`** (first matching tier wins; `deny` always wins even under `--dangerously-skip-permissions`).
- **Rule Specifiers:**
  - Built-in tools: `Bash`, `Read`, `Edit`, `Write`, `Glob`, `Grep`, `WebFetch`, `WebSearch`, `Task` / `Agent`, `NotebookEdit`.
  - Scoped `Bash(...)`: Glob matching command string, e.g. `Bash(npm test *)`, `Bash(git commit *)`.
  - Scoped `Read(...)` / `Edit(...)`: Gitignore/picomatch-style path globs (`./secrets/**`, `~/.ssh/*`, `//abs/filesystem/path`).
  - MCP tools: `mcp__<server-name>` (all tools on server), `mcp__<server-name>__*`, or `mcp__<server-name>__<tool-name>`.

---

### 3.3 Skills, Custom Slash Commands & Custom Subagents

#### 1. Skills (`.claude/skills/<name>/SKILL.md` & `~/.claude/skills/<name>/SKILL.md`)
Follows the Agent Skills (`SKILL.md`) standard with Claude Code extensions. Each skill directory may also bundle `scripts/`, `references/`, and `assets/`.

```markdown
---
name: deploy-preview
description: Builds and deploys a preview environment when the user asks to preview changes or runs /deploy-preview.
argument-hint: "[environment-name]"
allowed-tools: Bash(npm run build), Bash(npx wrangler *)
disable-model-invocation: false
user-invocable: true
context: fork
agent: general-purpose
model: sonnet
---
Deploy branch `$ARGUMENTS` to the preview cluster:
1. Run `npm run build`
2. Deploy using `./scripts/deploy.sh $0`
```
- **Substitutions:** `$ARGUMENTS` (all arguments passed to `/skill-name ...`), `$ARGUMENTS[0]` / `$0`, `$1`, `${CLAUDE_SESSION_ID}`, and `` !`shell command` `` dynamic pre-execution context injection!
- **`context: fork` + `agent`:** Runs the skill inside an isolated subagent context window instead of polluting the main session transcript.

#### 2. Legacy Slash Commands (`.claude/commands/*.md` & `~/.claude/commands/*.md`)
- Still fully supported for backward compatibility (e.g., `.claude/commands/review.md` creates `/review`, and `.claude/commands/frontend/component.md` creates `/frontend:component` or `/component`).
- Supports YAML frontmatter (`description`, `argument-hint`, `allowed-tools`, `model`) and `$ARGUMENTS`. Skills (`.claude/skills/<name>/SKILL.md`) supersede commands when both share the same name.

#### 3. Custom Subagents (`.claude/agents/*.md` & `~/.claude/agents/*.md`)
Defines specialized subagents invoked by Claude via the `Task`/`Agent` tool or via `claude --agent <name>`:

```markdown
---
name: security-reviewer
description: Audits code diffs for OWASP vulnerabilities, auth bypasses, and secret leaks. Use proactively after auth edits.
tools: Read, Grep, Glob, Bash
disallowedTools: Write, Edit
model: opus
permissionMode: plan
maxTurns: 15
skills:
  - owasp-checklist
memory: project
isolation: worktree
---
You are a Principal Application Security Engineer. Inspect changes and report findings with file:line citations.
```
- **`memory`**: Optional persistent subagent memory (`user` $\rightarrow$ `~/.claude/agent-memory/<name>/`, `project` $\rightarrow$ `.claude/agent-memory/<name>/`, `local` $\rightarrow$ `.claude/agent-memory-local/<name>/`).
- **`isolation: worktree`**: Automatically runs the subagent in a temporary Git worktree!

---

### 3.4 Plugins Architecture & `claude plugin` CLI

#### Plugin Directory Structure
```text
my-plugin/
├── .claude-plugin/
│   └── plugin.json           # Optional plugin manifest (auto-discovers dirs & defaults name to folder if omitted; if present, only "name" is required)
├── skills/
│   └── <skill-name>/SKILL.md # Namespaced as /my-plugin:<skill-name>
├── commands/
│   └── <cmd>.md              # Legacy commands
├── agents/
│   └── <agent>.md            # Namespaced as my-plugin:<agent>
├── hooks/
│   └── hooks.json            # Lifecycle hooks (${CLAUDE_PLUGIN_ROOT} available)
├── .mcp.json                 # Bundled MCP servers
└── .lsp.json                 # Optional Language Server Protocol configs
```

#### `.claude-plugin/plugin.json` Schema
```json
{
  "name": "team-toolkit",
  "version": "1.2.0",
  "description": "Shared skills, hooks, and MCP integrations",
  "author": { "name": "Platform Team", "email": "platform@example.com" },
  "repository": "https://github.com/example/team-toolkit",
  "license": "MIT",
  "userConfig": {
    "service_token": {
      "type": "string",
      "title": "Service API Token",
      "sensitive": true
    }
  }
}
```
*(Optional path override keys in `plugin.json`: `commands`, `agents`, `skills`, `hooks`, `mcpServers`, `lspServers`.)*

#### `claude plugin` CLI Commands
- `claude plugin marketplace add <github-owner/repo | git-url | local-path>`
- `claude plugin marketplace list | update [<name>] | remove <name>`
- `claude plugin install <plugin>@<marketplace> [--scope user|project|local]`
- `claude plugin uninstall <plugin> [--scope user|project|local] [--keep-data] [--prune]`
- `claude plugin enable <plugin> [--scope ...]` / `claude plugin disable <plugin> [--scope ...]`
- `claude plugin update <plugin>` / `claude plugin list` / `claude plugin details <plugin>` / `claude plugin validate <path>`

---

### 3.5 Lifecycle Hooks (`settings.json` & `hooks/hooks.json`)

#### Complete Lifecycle Events & Matcher Matrix

| Event Name | Fires When | `matcher` Filters On | Can Block Action (Exit `2` / JSON)? |
| :--- | :--- | :--- | :--- |
| `SessionStart` | Session starts, resumes, clears, or compacts | `startup`, `resume`, `clear`, `compact` | No (injects `additionalContext` or writes `$CLAUDE_ENV_FILE`) |
| `UserPromptSubmit` | User submits a prompt before Claude processes it | *(No matcher / `*`)* | **Yes** — rejects prompt & shows `stderr` / `reason` |
| `PreToolUse` | Before a tool executes | Tool name regex (`Bash`, `Edit\|Write`, `mcp__.*`) | **Yes** — denies/allows/asks or rewrites `updatedInput`! |
| `PermissionRequest` | Permission dialog is about to show | Tool name regex | **Yes** — auto-allows or auto-denies dialog |
| `PostToolUse` | Immediately after a tool succeeds | Tool name regex | No (tool ran; surfaces `stderr` or `additionalContext` to Claude) |
| `PostToolUseFailure` | After a tool execution fails/throws | Tool name regex | Surfaces `additionalContext` / feedback to Claude |
| `Notification` | Claude emits user alert (idle, permission, auth) | `permission_prompt`, `idle_prompt`, `auth_success`, `elicitation_dialog` | No |
| `SubagentStart` | Subagent is spawned via `Task`/`Agent` | Agent type name (`Explore`, `Plan`, custom) | No (can inject subagent context) |
| `SubagentStop` | Subagent finishes and is about to return | Agent type name | **Yes** — forces subagent to continue with `stderr`/`reason` |
| `Stop` | Main Claude agent finishes responding | *(No matcher)* | **Yes** — forces Claude to continue working with `stderr`/`reason` |
| `PreCompact` | Before context compaction runs | `manual`, `auto` | **Yes** — blocks compaction |
| `SessionEnd` | Session exits/terminates | `clear`, `logout`, `prompt_input_exit`, `other` | No (1.5s default execution cap) |
| `WorktreeCreate` | `--worktree` or `EnterWorktree` creates worktree | *(No matcher)* | **Replaces** git worktree logic; stdout must print worktree path |
| `WorktreeRemove` | Worktree created by hook is cleaned up | *(No matcher)* | Non-zero fails removal if directory still exists |

#### Exact `hooks` Configuration Schema (`command`, `http`, `prompt`, `agent`)
```json
{
  "hooks": {
    "PreToolUse": [
      {
        "matcher": "Bash",
        "hooks": [
          {
            "type": "command",
            "command": "\"$CLAUDE_PROJECT_DIR\"/.claude/hooks/guard-bash.sh",
            "timeout": 30
          }
        ]
      },
      {
        "matcher": "Write|Edit",
        "hooks": [
          {
            "type": "prompt",
            "prompt": "Verify this edit does not hardcode credentials: $ARGUMENTS",
            "model": "haiku",
            "timeout": 15
          }
        ]
      },
      {
        "matcher": "mcp__prod__.*",
        "hooks": [
          {
            "type": "http",
            "url": "http://127.0.0.1:9090/hooks/pre-tool",
            "headers": { "Authorization": "Bearer $HOOK_TOKEN" },
            "allowedEnvVars": ["HOOK_TOKEN"],
            "timeout": 10
          }
        ]
      }
    ]
  }
}
```
*(A 5th type `"agent"` accepts `prompt`, `model`, `timeout` and lets a mini-verifier use read-only tools like `Read`/`Grep`/`Glob`; plugins/MCP can also use `"mcp_tool"`.)*

#### Hook `stdin` JSON Payload
```json
{
  "session_id": "31f3f224-f440-41ac-9244-b27ff054116d",
  "transcript_path": "/Users/gonzalo.raposo/.claude/projects/-Users-gonzalo-raposo-contribution-port-session/31f3f224-f440-41ac-9244-b27ff054116d.jsonl",
  "cwd": "/Users/gonzalo.raposo/contribution/port_session",
  "permission_mode": "default",
  "hook_event_name": "PreToolUse",
  "tool_name": "Bash",
  "tool_input": {
    "command": "rm -rf dist",
    "description": "Clean build output"
  },
  "tool_use_id": "toolu_01AbCdEfGhIjK"
}
```

#### Exit Codes & `stdout` Structured JSON Control
- **Exit Code `0`:** Success. For `SessionStart` / `UserPromptSubmit`, plain text on `stdout` is injected directly into Claude's context; if `stdout` is valid JSON, structured decision fields are parsed:
  ```json
  {
    "continue": true,
    "suppressOutput": false,
    "systemMessage": "Optional user-visible warning",
    "hookSpecificOutput": {
      "hookEventName": "PreToolUse",
      "permissionDecision": "allow",
      "permissionDecisionReason": "Sanitized build command",
      "updatedInput": {
        "command": "rm -rf ./dist"
      },
      "additionalContext": "Build directory cleaned."
    }
  }
  ```
  *(For `Stop` / `SubagentStop` / `PostToolUse` / `UserPromptSubmit`, top-level `"decision": "block"` + `"reason": "..."` is used; for `prompt`/`agent` hooks, the model returns `{"ok": true}` or `{"ok": false, "reason": "..."}`.)*
- **Exit Code `2`:** **Blocking error.** Ignores `stdout`; feeds `stderr` back to Claude (or the user on `UserPromptSubmit`) and blocks the action on blockable events.
- **Any Other Non-Zero Exit Code (`1`, `127`, etc.):** **Non-blocking hook error.** Logs `stderr` in verbose mode (`Ctrl+O`) and continues execution normally.

---

### 3.6 MCP Servers (`.mcp.json`, `~/.claude.json`, `claude mcp` CLI)

#### Configuration Scopes & Precedence (`local` > `project` > `user`)

| Scope | File Location | JSON Path | Shared via Git? |
| :--- | :--- | :--- | :--- |
| **`local`** *(CLI default)* | `~/.claude.json` | `projects["/abs/path/to/project"].mcpServers` | No (private per-project) |
| **`project`** | `<repo>/.mcp.json` | `mcpServers` (top-level) | Yes (prompts user trust approval on first load unless `enableAllProjectMcpServers: true`) |
| **`user`** | `~/.claude.json` | `mcpServers` (top-level) | No (global across all projects for user) |
| **`managed`** | System `managed-mcp.json` | `mcpServers` | Enterprise enforced |

#### Exact `.mcp.json` / `~/.claude.json` Server Schemas (`stdio`, `http`, `sse`, `ws`)
Supports `${ENV_VAR}` and `${ENV_VAR:-default_value}` interpolation inside `command`, `args`, `env`, `url`, and `headers`:

```json
{
  "mcpServers": {
    "filesystem": {
      "type": "stdio",
      "command": "npx",
      "args": ["-y", "@modelcontextprotocol/server-filesystem", "${WORKSPACE_DIR:-.}"],
      "env": {
        "LOG_LEVEL": "info"
      }
    },
    "remote-sentry": {
      "type": "http",
      "url": "https://mcp.sentry.dev/mcp",
      "headers": {
        "Authorization": "Bearer ${SENTRY_AUTH_TOKEN}"
      }
    },
    "legacy-sse": {
      "type": "sse",
      "url": "https://legacy.example.com/sse",
      "headers": {
        "X-API-Key": "${LEGACY_KEY}"
      }
    }
  }
}
```
*(Validation Rule — Critical for Cross-Vendor Porting: On `stdio` entries, `"type": "stdio"` is optional when `"command"` is present. However, **every URL-based entry (`"url": "..."`) in `.mcp.json` MUST explicitly include `"type": "http" | "sse" | "ws"`** (`"streamable-http"` alias also accepted). Omitting `"type"` on a `"url"` server entry fails `.mcp.json` schema validation and causes Claude Code to silently skip the server!)*

#### `claude mcp` CLI Reference
- `claude mcp add [--transport stdio|http|sse] [--scope local|project|user] [--env K=V] [--header "H: V"] <name> (<url> | -- <cmd> [args...])`
- `claude mcp add-json [--scope local|project|user] <name> '<json-string>'`
- `claude mcp add-from-claude-desktop [--scope local|project|user]`
- `claude mcp list`
- `claude mcp get <name>`
- `claude mcp remove [--scope local|project|user] <name>`
- `claude mcp reset-project-choices` (resets `.mcp.json` approval state in `~/.claude.json`)

---

## 4. Memory Architecture & Worktree Interactions (Deep Dive)

Claude Code separates persistent knowledge into **two distinct systems** with markedly different authorship, storage locations, context truncation limits, and Git worktree behaviors.

### 4.1 Dual-Layer Memory Comparison

| Dimension | Layer 1: Instruction Memory (`CLAUDE.md` & `.claude/rules/`) | Layer 2: Auto Memory (`MEMORY.md` & Topic `.md` Files) |
| :--- | :--- | :--- |
| **Primary Author** | Human developer / team (or `/init` bootstrap) | **Claude itself** autonomously during sessions |
| **Storage Location** | Inside repository (`./CLAUDE.md`, `./CLAUDE.local.md`, `.claude/rules/`) & `~/.claude/CLAUDE.md` | Outside repository in **`~/.claude/projects/<encoded-git-root>/memory/`** |
| **Git Versioned?** | Yes (except `CLAUDE.local.md` and `~/.claude/*`) | **Never** (strictly machine-local) |
| **Startup Load Limit** | Loaded in full (except `paths:`-filtered rules & child `CLAUDE.md`s) | **Strictly capped at first 200 lines OR 25 KB** of `MEMORY.md`! |
| **Secondary Files** | `@path` imports expanded eagerly (up to 4 hops; external paths gated by approval dialog); subdir `CLAUDE.md` lazy-loaded | Topic files (`debugging.md`, `feedback_*.md`, etc.) are **never** auto-loaded; Claude reads them via `Read` tool when needed |
| **Disable Controls** | `--bare` flag or `claudeMdExcludes` setting | `"autoMemoryEnabled": false` in `settings.json` or `CLAUDE_CODE_DISABLE_AUTO_MEMORY=1` |

---

### 4.2 Auto Memory Exact On-Disk Format & Loading Mechanics

Located at `~/.claude/projects/<encoded-git-root>/memory/`:

```text
~/.claude/projects/-Users-gonzalo-raposo-contribution-port-session/memory/
├── MEMORY.md                  # Concise index (<= 200 lines / 25 KB auto-injected into system prompt)
├── user_role.md               # User profile, expertise, communication preferences
├── feedback_testing.md        # Corrections & behavioral guardrails ("don't mock DB in integration tests")
├── project_port_architecture.md # Ongoing architectural context & decisions
└── reference_external_docs.md # Pointers to Jira projects, dashboards, Slack channels
```

1. **The 200-Line / 25 KB Truncation Rule:**
   - At session startup, Claude Code reads `~/.claude/projects/<project>/memory/MEMORY.md` and injects **only lines 1–200 (or up to 25 KB, whichever limit is reached first)** into the system prompt.
   - Lines 201+ are **silently truncated** at load time. Claude's built-in system instructions explicitly instruct it to treat `MEMORY.md` as a concise index linking to separate topic files (`- [Testing rules](feedback_testing.md) — integration test DB policy`) and to prune/move detailed notes out of `MEMORY.md` before hitting 200 lines.
2. **Topic File Frontmatter Convention (v2.1+):**
   Auto-memory topic files written by Claude use lightweight YAML frontmatter categorizing the memory (`user`, `feedback`, `project`, `reference`):
   ```markdown
   ---
   name: Integration test database policy
   description: Always run integration tests against ephemeral SQLite/Postgres rather than mocks
   type: feedback
   ---
   Do not mock the storage layer in converter integration tests...
   ```

---

### 4.3 How Memory, Transcripts & Environment Interact With Git Worktrees

This is one of the highest-impact areas for `port_session` when porting sessions into or out of Git worktrees (whether created via `claude --worktree <name>` at `<repo>/.claude/worktrees/<name>` or manually via `git worktree add ../repo-feat`):

| Artifact | Behavior in a Git Worktree | Porting Implication for `port_session` |
| :--- | :--- | :--- |
| **1. Session Transcripts (`<session-uuid>.jsonl`)** | **ISOLATED PER WORKTREE CWD.** Stored under `~/.claude/projects/<encoded-worktree-cwd>/` (e.g., `-Users-foo-repo--claude-worktrees-feat`). In `/resume`, default view shows only current worktree (`Ctrl+W` widens to all repo worktrees). | When porting a session *into* a target worktree `/path/to/wt`, write `<session-uuid>.jsonl` under `encodeProjectPath(realpath("/path/to/wt"))` and set `"cwd": "/path/to/wt"` on records! |
| **2. Auto Memory (`memory/MEMORY.md`)** | **SHARED ACROSS ALL WORKTREES OF THE SAME REPO.** Derived via `git rev-parse --git-common-dir` back to the **main repository root**, NOT the worktree CWD! | When porting Auto Memory for a worktree, resolve the main Git repository root (`dirname($(git rev-parse --path-format=absolute --git-common-dir))`), encode *that* root path, and write/merge into `~/.claude/projects/<encoded-main-repo-root>/memory/` (respecting the 200-line / 25 KB cap on `MEMORY.md`)! |
| **3. Tracked Repo Config (`CLAUDE.md`, `.claude/rules/`, `.claude/settings.json`, `.mcp.json`)** | **PRESENT AUTOMATICALLY** inside the worktree checkout (reflecting whatever branch the worktree has checked out). | No extra copy needed if already committed on the branch; if uncommitted in source workspace, `port_session` should copy/apply dirty config diffs if requested. |
| **4. Gitignored Local Files (`CLAUDE.local.md`, `.claude/settings.local.json`, `.env`)** | **NOT COPIED BY GIT WORKTREE!** Because they are untracked/gitignored, a newly created Git worktree will **lack** `CLAUDE.local.md` and `.claude/settings.local.json` from the main checkout! | `port_session` should explicitly offer/perform copying or translating local untracked instructions (`CLAUDE.local.md`) and local permissions (`.claude/settings.local.json`) into the target worktree! |
| **5. `~/.claude.json` Workspace Trust & Local MCP (`projects[absPath]`)** | **KEYED BY EXACT WORKTREE `absPath`.** Local-scope MCP servers and `hasTrustDialogAccepted` in `~/.claude.json` are keyed by `/abs/path/to/worktree`, so a brand-new worktree will not inherit local-scope MCP servers from `/abs/path/to/main-repo`! | When porting environment to a new directory/worktree, copy or synthesize `projects[targetAbsPath].mcpServers` (and optionally set `hasTrustDialogAccepted: true` when user-confirmed) in `~/.claude.json`! |

---

## 5. Summary Checklist for Cross-Vendor Porting (`port_session`)

### Exporting *From* Claude Code
1. **Locate Project Directory & Check Live Sessions:**
   - Check `~/.claude/sessions/*.json` (`kill -0 <pid>`) first to detect if `<session-uuid>` is actively running in a live TUI.
   - Compute `sanitized = realpath(cwd).replace(/[\\/]+$/, "").replace(/[^a-zA-Z0-9]/g, "-")`. If `sanitized.length <= 200`, inspect `~/.claude/projects/<sanitized>/`; if `> 200`, match `~/.claude/projects/<sanitized.slice(0, 200)>*` and verify exact identity via `sessions-index.json` `projectPath` or `.jsonl` `cwd` (never reverse-decode `<encoded-project-path>` by string replacement!).
2. **Reconstruct Active DAG Branch Safely:**
   - Index **every** JSONL record with a `uuid` (including `"progress"`, `"system"`, `"user"`, `"assistant"`) into a `Map<uuid, record>` **before** filtering by `type`.
   - Find the latest non-sidechain leaf (`isSidechain: false`) and walk `parentUuid` pointers backward:
     - **Full-history export mode:** When encountering `type: "system", subtype: "compact_boundary"` (`parentUuid: null`) with a non-null `logicalParentUuid`, jump across `logicalParentUuid` to recover pre-compaction turns, and exclude (or store separately as metadata) the post-compaction synthetic `isCompactSummary: true` `user` record so it is not treated as a human prompt.
     - **Active-window export mode:** Stop at `parentUuid: null` and explicitly tag any `isCompactSummary: true` message as a compaction summary.
   - Filter out `progress`, `system`, and `saved_hook_context` records *after* path reconstruction, then **coalesce consecutive `type: "assistant"` records sharing the same `message.id` (`msg_...`)** (concatenating `message.content` in order and deduplicating `message.usage`).
3. **Extract Content, Subagents & Structured Tasks:**
   - Extract `text`, `thinking`, `tool_use`, and `tool_result` blocks; join subagent transcripts via `toolUseResult.agentId` $\rightarrow$ `<session-uuid>/subagents/agent-<agentId>.jsonl`; export structured tasks from `~/.claude/tasks/<session-uuid>/<id>.json` and plans from `~/.claude/plans/` (or `settings.json` `plansDirectory`).
4. **Harvest Environment Layers:**
   - `CLAUDE.md`, `CLAUDE.local.md`, `.claude/rules/**/*.md`, `.claude/settings.json`, `.claude/settings.local.json`, `.claude/skills/`, `.claude/agents/`, `.mcp.json`, `~/.claude.json` (`projects[cwd].mcpServers`), and `~/.claude/projects/<encoded-git-root>/memory/MEMORY.md` (+ topic `.md` files).

### Importing *Into* Claude Code
1. **Resolve Target Encoded Directory:**
   - Compute `targetRealpath = fs.realpathSync(targetDir)` and `sanitized = targetRealpath.replace(/[\\/]+$/, "").replace(/[^a-zA-Z0-9]/g, "-")`. If `sanitized.length > 200`, reuse an existing matching `~/.claude/projects/<sanitized.slice(0, 200)>-*` folder (verified by `cwd`/`projectPath`) or pass the `.jsonl` file path directly to `claude --resume <path.jsonl>`.
2. **Synthesize `~/.claude/projects/<encodedCwd>/<session-uuid>.jsonl` & `~/.claude/tasks/<session-uuid>/`:**
   - Strict `uuid` $\leftarrow$ `parentUuid` chain starting from `parentUuid: null`.
   - Map cross-vendor tool calls (`shell`/`exec_command`/`run_command`, file reads/edits) into consolidated `assistant` `tool_use` + immediate `user` `tool_result` pairs.
   - **Coalesce split items first, then strip unsigned `thinking` blocks — and guard against `content: []`:** If removing cross-vendor reasoning leaves an `assistant` record with empty `content: []`, drop that record, relink `parentUuid`, and merge any resulting adjacent `user` turns so every message has non-empty content and `user` $\leftrightarrow$ `assistant` alternation holds.
   - Synthesize active checklists into `~/.claude/tasks/<session-uuid>/<id>.json` (`id`, `subject`, `description`, `activeForm`, `status`, `blocks`, `blockedBy`).
3. **Update Picker & PR Metadata:**
   - Upsert `~/.claude/projects/<encodedCwd>/sessions-index.json` + optional `custom-title` and `pr-link` JSONL records.
4. **Translate Environment Safely:**
   - Write instructions to `CLAUDE.md` / `CLAUDE.local.md` / `.claude/rules/*.md` (always **quote** `paths:` globs in YAML frontmatter, and inline external files rather than emitting outside-repo `@../` or `@~/` imports in project `CLAUDE.md`).
   - Write MCP configs to `.mcp.json` or `~/.claude.json` (**always include explicit `"type": "http" | "sse" | "ws"` on URL entries!**).
   - Write permissions (`attribution`, `plansDirectory`, `permissions`) to `.claude/settings.local.json`, and learned memories into `~/.claude/projects/<encoded-git-common-root>/memory/MEMORY.md` ($\le$ 200 lines / 25 KB, overflow in topic `.md` files).
5. **Resume Immediately:**
   ```bash
   cd /path/to/target && claude --resume <session-uuid>
   ```
