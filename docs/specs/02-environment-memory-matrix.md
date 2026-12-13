# Cross-Vendor Environment, Customizations, & Memory Porting Specification

**Document ID:** `SPEC-02`  
**Target Harnesses (Verified Ground Truth):**
- **Anthropic Claude Code (`claude`):** CLI `v2.1.x` (`~/.claude/`, `~/.claude.json`, `.claude/`, `.mcp.json`)
- **OpenAI Codex CLI (`codex`):** CLI `v0.174.0` (`$CODEX_HOME` / `~/.codex/`, `.codex/`, `.agents/`)
- **Google Antigravity (`agy`):** CLI `v1.5.29` (`~/.gemini/config/`, `~/.gemini/antigravity-cli/`, `.agents/`)

**Directional Pairs Covered (All 6):**
`claude -> agy` | `agy -> claude` | `claude -> codex` | `codex -> claude` | `codex -> agy` | `agy -> codex`

---

## 1. Core Isolation, Hygiene, & Rollback Architecture

### 1.1 Deterministic Port Identifiers (`<port-uuid>` & Partitioned `<= 8`-Char Slugs)

Every `port-session` execution generates a canonical UUIDv7 `<port-uuid>` and a family of short hyphenated slugs:

1. **`<port-uuid>` (RFC 9562 UUIDv7, Python 3.12+ Compatible):**
   - Lowercase UUIDv7 (e.g., `0193b5e2-7c40-7a11-9b88-4f2a1c90e3d1`), used for archive storage under `~/.port_session/archives/<port-uuid>/` (`0700`).
   - *Python 3.12 Implementation Note:* Because stdlib `uuid.uuid7()` was added in Python 3.14, `port-session` generates RFC 9562 UUIDv7 deterministically in 6 lines over `time.time_ns() // 1_000_000` (48-bit UTC ms) + version `0x7` + 12-bit `rand_a` + variant `0b10` + 62-bit `rand_b` from `os.urandom(10)`.
2. **`<hex>` Short Token & Collision Resolution:**
   - Extract `<hex> = port_uuid.replace("-", "")[20:24]` (4 random hex characters from `rand_b`, avoiding the fixed version/variant nibbles; e.g., `4f2a` from `0193b5e2-7c40-7a11-9b88-4f2a1c90e3d1`).
   - If `ps-<hex>`, `pv-<hex>`, or `pu-<hex>` already exists in target `.port_session/`, `.agents/plugins/`, `~/.gemini/config/plugins/`, or `$CODEX_HOME/`, widen `<hex>` to `port_uuid.replace("-", "")[20:25]` (`5` hex chars, e.g., `4f2a1`).
3. **Standardized Hyphenated `<port-id>` (`ps-<hex>`) & Antigravity 3-Namespace Partition:**
   - Primary `<port-id>` is **always hyphenated** (`ps-<hex>`, `7–8` chars, e.g., `ps-4f2a`) across **all** vendors, filenames, TOML profiles (`$CODEX_HOME/ps-4f2a.config.toml` via `codex -p ps-4f2a`), rules, and rollback markers.
   - **Critical Antigravity Namespace Partition (`<= 8` chars each):** Because `agy` treats `plugin.json` `"name"` as a **global unique key** (silently dropping lower-precedence plugins on name collision) AND disables an **entire plugin** whenever any single MCP server in it declares `"variables"`, `port-session` partitions `agy` plugins into three non-colliding `<= 8`-character namespaces:
     - **`ps-<hex>` (`7–8` chars):** Workspace active plugin `<workdir>/.agents/plugins/ps-<hex>/` (workspace hooks + ready-to-run `stdio` and static/bridged `http` MCP servers; **zero `"variables"` allowed**).
     - **`pv-<hex>` (`7–8` chars):** Workspace `variables`-gated HTTP MCP plugin `<workdir>/.agents/plugins/pv-<hex>/` (isolates unbridged `${ENV_VAR}` HTTP MCP servers so `ps-<hex>` hooks and `stdio` MCPs stay **enabled** on startup).
     - **`pu-<hex>` (`7–8` chars):** Outside-repo `0700` machine-local/user plugin `~/.gemini/config/plugins/pu-<hex>/` (holds local/secret-demoted/user MCPs and ephemeral global memory; auto-cleaned when the `agy` child process exits unless `--persist-user-mcp` is set).

### 1.2 Four-Tier Non-Destructive File Mutation Hierarchy

`port-session` **MUST NEVER** overwrite a pre-existing vendor customization file in-place without isolation markers and a cryptographic backup. Translations select the highest supported isolation tier for each target artifact:

| Tier | Mechanism | Target Examples | Lifecycle & Rollback Action |
| :--- | :--- | :--- | :--- |
| **Tier 1 (Ephemeral CLI / Outside-Repo Profile)** | Session-scoped CLI flags, child-exit-cleaned global plugin, or outside-repo profile | `agy --settings <0600-json>` + `~/.gemini/config/plugins/pu-<hex>/`, `claude --settings <0600-json>` / `--mcp-config <0600-json>` / `--append-system-prompt-file`, `codex -c ... -p ps-<hex>` (`$CODEX_HOME/ps-<hex>.config.toml`) | CLI flags vanish on exit; `pu-<hex>` auto-removed on `agy` exit (unless `--persist-user-mcp`); `$CODEX_HOME/ps-<hex>.config.toml` **retained across sessions** so `codex -p ps-<hex> resume` works, and unlinked on `port-session rollback <port-id>` |
| **Tier 2 (Additive Modular File/Dir)** | Dedicated `ps-<hex>` / `pv-<hex>` files/plugins in modular scan directories | `<workdir>/.agents/plugins/{ps,pv}-<hex>/`, `<workdir>/.agents/rules/ps-<hex>-*.md`, `<workdir>/.claude/rules/ps-<hex>-*.md` | Unlink `ps-<hex>*` / `pv-<hex>*` paths after `post_sha256` verification; prune empty dirs created by `port-session` |
| **Tier 3 (Fenced Markdown Block)** | Delimited idempotent block appended to single-file Markdown surfaces | `AGENTS.md`, `CLAUDE.local.md`, `MEMORY.md` (index pointer only) | Strip exact lines from `<!-- BEGIN PORT-SESSION:ps-<hex> ... -->` through `<!-- END PORT-SESSION:ps-<hex> -->` while preserving concurrent user edits outside the fence |
| **Tier 4 (AST-Preserving Key Merge)** | Comment-preserving AST (`tomlkit`) or scoped JSON key insertion | `.codex/config.toml`, `$CODEX_HOME/config.toml`, `$CODEX_HOME/hooks.json`, `.mcp.json`, `~/.claude.json`, `.agents/hooks.json` | Remove exact inserted AST keys/fences (`"ps-<hex>"` hook group, tracked MCP server keys, `[projects."..."]` trust entry if added by `port-session`) |

#### Exact Tier 3 Markdown Fence Grammar
```markdown
<!-- BEGIN PORT-SESSION:ps-4f2a source=claude session=31f3f224-f440-41ac-9244-b27ff054116d -->
...ported instructions or memory index pointer...
<!-- END PORT-SESSION:ps-4f2a -->
```
- **Re-Port Idempotency:** If a block for the same `source` + `session` already exists in the target file, replace that block in-place rather than appending a duplicate.
- **Zero-Byte File Prevention on Rollback:** If stripping a Tier 3 block (or Tier 4 AST key) leaves a file with 0 non-whitespace bytes **and** `rollback.json` records `existed_before: false`, `port-session rollback` **MUST unlink the file** rather than writing a 0-byte file (critical for Codex `AGENTS.override.md`, where a 0-byte file mutes `AGENTS.md`).

### 1.3 Submodule/Bare-Safe Git Resolution & Per-Port `info/exclude` Hygiene

#### A. Canonical `resolve_git_roots(cwd)` Algorithm (Submodule & Bare-Repo Worktree Safe)
Naive `dirname $(git rev-parse --git-common-dir)` breaks on **Git submodules** (`<super>/.git/modules/<sub>` $\rightarrow$ `<super>/.git/modules`) and **bare-repo worktrees** (`/dev/repo.git` $\rightarrow$ `/dev/`, colliding sibling repos!). Every Git root lookup in `port-session` **MUST** execute:

1. Run `git -C "<cwd>" rev-parse --path-format=absolute --git-dir --git-common-dir --show-toplevel`. If exit code $\ne 0$, return `GitRoots(is_git=False, worktree_root=realpath(cwd), common_repo_id_path=realpath(cwd), main_checkout_root=realpath(cwd))`.
2. Let `git_dir = realpath(line1)`, `common_dir = realpath(line2)`, `toplevel = realpath(line3)`.
3. **Case 1 — Standard Checkout or Linked Worktree of Non-Bare Repo (`basename(common_dir) == ".git"`):**
   - `worktree_root = toplevel`
   - `main_checkout_root = realpath(dirname(common_dir))`
   - `common_repo_id_path = main_checkout_root` (matches Claude Code's `<encodeProjectPath>` for shared `memory/`).
4. **Case 2 — Git Submodule (`git_dir == common_dir` and `basename(common_dir) != ".git"`, e.g. `<super>/.git/modules/<sub>`):**
   - `worktree_root = toplevel`, `main_checkout_root = toplevel`, `common_repo_id_path = toplevel` (isolates submodule state cleanly from `<super>/.git/modules`).
5. **Case 3 — Linked Worktree of a Bare Repository (`git_dir != common_dir` and `basename(common_dir) != ".git"`, e.g. `/dev/repo.git`):**
   - Parse `git -C "<cwd>" worktree list --porcelain`. If a non-bare primary worktree entry exists, set `main_checkout_root` to its `realpath`; otherwise `main_checkout_root = toplevel`.
   - Set `common_repo_id_path = common_dir` (`/dev/repo.git`, which encodes uniquely to `-dev-repo-git` without colliding `/dev/`).

#### B. Per-Port Namespaced `$GIT_COMMON_DIR/info/exclude` Registration
By default (`--commit-env` **not** set), **every** new workspace path materialized by `port-session` (`existed_before == False`) MUST be hidden from `git status` and `git add .` without touching tracked `.gitignore` and without colliding across concurrent linked worktrees:

1. Resolve the exclude file path dynamically via:
   ```bash
   git -C "<workdir>" rev-parse --path-format=absolute --git-path info/exclude
   ```
   - **NEVER** hardcode `<workdir>/.git/info/exclude` (in linked worktrees and submodules, `<workdir>/.git` is a `gitdir:` file, raising `ENOTDIR`). If `git rev-parse` exits non-zero, skip without error.
2. `mkdir -p` parent `info/` and append a **per-`<port-id>` namespaced fence** listing `/.port_session/` plus the exact worktree-relative path of **every** newly created (`existed_before == False`) file or directory in `<workdir>` (including `.agents/plugins/ps-<hex>/`, `.agents/plugins/pv-<hex>/`, `.agents/rules/ps-<hex>-*.md`, copied `.agents/skills/<name>/`, `.agents/agents/*.md`, `.claude/rules/ps-<hex>-*.md`, `.claude/skills/<name>/`, `.claude/agents/*.md`, `.claude/settings.local.json`, `CLAUDE.local.md`, `.mcp.json`, `.codex/config.toml`, `.codex/rules/ps-<hex>.rules`):
   ```gitignore
   # BEGIN PORT-SESSION-EXCLUDE:ps-4f2a
   /.port_session/
   /.agents/plugins/ps-4f2a/
   /.agents/plugins/pv-4f2a/
   /.agents/rules/ps-4f2a-memory.md
   /.agents/skills/deploy-preview/
   # END PORT-SESSION-EXCLUDE:ps-4f2a
   ```
   - *Multi-Worktree Rollback Safety:* Because `$GIT_COMMON_DIR/info/exclude` is shared across all linked worktrees of a repository, `port-session rollback ps-4f2a` strips **only** `# BEGIN PORT-SESSION-EXCLUDE:ps-4f2a` ... `# END PORT-SESSION-EXCLUDE:ps-4f2a`, leaving active exclude blocks for other worktrees (`ps-9b1c`) untouched!
   - *(When `--commit-env` is passed, only `/.port_session/` is written to `info/exclude`.)*

### 1.4 Cryptographic Pre-Edit Backup & `rollback.json` Contract

Before mutating or creating **any** file, `port-session` records an atomic entry in `~/.port_session/archives/<port-uuid>/rollback.json` (mode `0600`):

```json
{
  "schema_version": 2,
  "port_uuid": "0193b5e2-7c40-7a11-9b88-4f2a1c90e3d1",
  "port_id": "ps-4f2a",
  "agy_plugin_ids": ["ps-4f2a", "pv-4f2a", "pu-4f2a"],
  "source_vendor": "claude",
  "target_vendor": "agy",
  "workdir_realpath": "/Users/dev/repo",
  "git_exclude_path": "/Users/dev/repo/.git/info/exclude",
  "created_dirs": ["/Users/dev/repo/.agents/plugins", "/Users/dev/repo/.agents/plugins/ps-4f2a"],
  "mutations": [
    {
      "abs_path": "/Users/dev/repo/AGENTS.md",
      "existed_before": true,
      "action": "fenced_edit",
      "fence_id": "ps-4f2a",
      "pre_sha256": "e3b0c442...",
      "post_sha256": "9f86d081...",
      "pre_mode": 420,
      "backup_rel_path": "backups/001_AGENTS.md.bak"
    }
  ]
}
```
- **Rollback Execution (`port-session rollback <port-id-or-uuid> [--force] [--restore-snapshot]`):**
  1. Process `mutations` in **reverse order**.
  2. For `"action": "created"`: if current file SHA-256 differs from `post_sha256` and `--force` is not passed, preserve the file and emit `ERR_ROLLBACK_MODIFIED_BY_USER`; otherwise `unlink`.
  3. For `"action": "fenced_edit" | "json_merge" | "toml_merge"`: parse current file and surgically remove only `<port-id>` fences/keys (including `# BEGIN PORT-SESSION-EXCLUDE:<port-id>` in `git_exclude_path`). Only restore `backup_rel_path` wholesale when `--restore-snapshot` is passed.
  4. Remove any remaining `~/.gemini/config/plugins/pu-<hex>/` directory and `"pu-<hex>"` key in `~/.gemini/config/config.json` (if accessible), plus `$CODEX_HOME/ps-<hex>.config.toml`.
  5. Remove directories in `created_dirs` in reverse depth order via non-recursive `rmdir` (silently skipping non-empty directories).

### 1.5 Content-Free Schema-v2 Audit Manifest (`manifest.json`)

Written to `<workdir>/.port_session/<port-id>/manifest.json` (`0600`) and mirrored in `~/.port_session/archives/<port-uuid>/manifest.json`. Contains **zero** secret values, **zero** prompt text, and **zero** env var values:

```json
{
  "schema_version": 2,
  "port_id": "ps-4f2a",
  "port_uuid": "0193b5e2-7c40-7a11-9b88-4f2a1c90e3d1",
  "direction": "claude->agy",
  "environment_items": [
    {
      "category": "mcp_server",
      "logical_name": "sentry",
      "source_scope": "project",
      "target_scope": "workspace_variables_plugin",
      "source_digest_sha256": "a1b2c3...",
      "target_rel_path": ".agents/plugins/pv-4f2a/mcp_config.json",
      "status": "shimmed",
      "warning_codes": ["WARN_AGY_MCP_VAR_SETUP_REQUIRED"]
    }
  ]
}
```

---

## 2. Rules & Instruction `.md` Files

### 2.1 Vendor Capabilities, Precedence, & Hard Limits

| Property | Claude Code (`claude` v2.1.x) | OpenAI Codex (`codex` v0.174.0) | Google Antigravity (`agy` v1.5.29) |
| :--- | :--- | :--- | :--- |
| **Global User Files** | `~/.claude/CLAUDE.md`, `~/.claude/rules/*.md` | `~/.codex/AGENTS.override.md` **else** `~/.codex/AGENTS.md` (max 1) + `config.toml` `instructions` / `developer_instructions` | `~/.gemini/GEMINI.md`, `~/.gemini/AGENTS.md`, `~/.gemini/config/{GEMINI,AGENTS}.md`, `~/.gemini/config/rules/*.md` |
| **Workspace Root Files** | `./CLAUDE.md` **or** `./.claude/CLAUDE.md` (tracked) + `./CLAUDE.local.md` (gitignored) | `./AGENTS.override.md` > `./AGENTS.md` > `project_doc_fallback_filenames` (**max 1 file per dir!**) | `./GEMINI.md` **and** `./AGENTS.md` (**both** loaded, realpath-deduplicated) + `<plugin>/rules/AGENTS.md` |
| **Subdirectory Discovery** | Ancestors `../CLAUDE.md` eager at startup; child `./sub/CLAUDE.md` **lazy-loaded** when files in `./sub/` touched | Walked **eagerly** root $\rightarrow$ `cwd` along active CWD chain (**max 1 file per dir**; sibling subdirs outside CWD chain NOT loaded) | Walked **eagerly** `cwd` $\rightarrow$ `.git` root (`GEMINI.md`, `AGENTS.md`, `.agents/rules/*.md`) |
| **Modular / Path-Scoped Rules** | `.claude/rules/**/*.md` (recursive scan; optional YAML `paths: ["glob1", "glob2"]` — **must be double-quoted**!) | **None** (no path-glob Markdown rules; `.codex/rules/*.rules` is Starlark command execpolicy only) | `.agents/rules/*.md` (**flat scan** unless `rules.json`; **mandatory `trigger:` YAML frontmatter** or silently dropped!) |
| **`@import` Expansion** | `@path` up to **4 hops** (relative to importing file). **External `@../` or `@~/` triggers interactive approval dialog** (silently disabled in `-p` or if unapproved!) | **Not supported** (`@path` treated as literal text) | `@[label](path)` and `@path` expanded **before** the 24,000-byte per-file check |
| **Byte / Token Caps & Truncation** | No fixed per-file byte cap (bounded by model context window) | **`project_doc_max_bytes = 32768` (32 KiB)** combined across project walk (`~/.codex/AGENTS.md` exempt). **Silently tail-truncates mid-line** past 32,768 bytes! | **24,000 bytes (24 KB) per file** after `@` expansion (line-boundary truncated) + **20,000-token `defaultRulesBudget`** across all `always_on`/global rules (excess demoted to file-path pointers using `description`/`summary`) |
| **Critical Trap** | Unquoted `*` or `{` in `.claude/rules/*.md` `paths:` fails YAML parse and drops rule | **0-byte or whitespace-only `AGENTS.override.md` mutes `AGENTS.md` in that directory** (does NOT fall back!) | `.agents/rules/*.md` without valid `trigger:` frontmatter is **silently discarded**; `globs:` has **no brace expansion** |

### 2.2 Deterministic Transformation Algorithms

#### A. Safe `@import` Resolver (When Exporting From `claude` or `agy`)
When translating to `codex` (which lacks `@import`), or when translating external `@../` / `@~/` imports into `claude` or `agy`:
1. Parse Markdown AST to ignore `@...` inside fenced code blocks (` ``` ` / `~~~`) and inline code spans (`` ` ``).
2. Resolve `@path` / `@[label](path)` relative to `dirname(importing_file)` up to **depth = 4**, tracking canonical `realpath` set to break symlink/import cycles (`WARN_RULE_IMPORT_CYCLE_BROKEN`).
3. **Containment Classification:**
   - **In-Repo Import (`realpath(target)` inside `realpath(workdir)`):**
     - Target = `codex`: Inline expanded content inside `<!-- INLINED @rel/path -->` (up to budget) or preserve as Markdown link `[rel/path](rel/path)` if exceeding remaining byte cap.
     - Target = `claude` or `agy`: Preserve native `@rel/path` verbatim (unless post-expansion size in `agy` would exceed `24,000` bytes, in which case split per Algorithm C).
   - **External Import (`@../...` or `@~/...` outside `realpath(workdir)`):**
     - **NEVER** emit `@../` or `@~/` in **any** project-scoped `claude` file (`CLAUDE.md`, `.claude/rules/*.md`) or `agy` workspace manifest.
     - Materialize resolved external text into `<workdir>/.port_session/<port-id>/inlined/<slug>.md` (`0600`, secret-scrubbed if user-scoped) and inline directly or reference via in-repo relative `@.port_session/<port-id>/inlined/<slug>.md` (`WARN_EXTERNAL_IMPORT_MATERIALIZED`).

#### B. Bidirectional Glob Compiler (`claude` `.claude/rules/` $\leftrightarrow$ `agy` `.agents/rules/` $\leftrightarrow$ `codex`)

1. **`claude` (`paths:` YAML list) $\rightarrow$ `agy` (`trigger: glob`, `globs:` string):**
   - If source `.claude/rules/<subpath>/<name>.md` has **no** `paths:` key: emit `<workdir>/.agents/rules/ps-<hex>-<flat-slug>.md` with:
     ```yaml
     ---
     trigger: always_on
     description: "Ported unconditional rule from .claude/rules/<subpath>/<name>.md"
     ---
     ```
   - If source has `paths: [...]`:
     1. Expand all brace expressions recursively (`src/**/*.{ts,tsx}` $\rightarrow$ `["src/**/*.ts", "src/**/*.tsx"]`; `{a,b}/{c,d}.py` $\rightarrow$ 4 patterns).
     2. Prefix any pattern not already starting with `**/`, `/`, or `*` with `**/` (`src/**/*.ts` $\rightarrow$ `**/src/**/*.ts`) because `agy` matches `globs` against absolute file paths.
     3. Join patterns into a **single comma-separated string** and emit:
        ```yaml
        ---
        trigger: glob
        globs: "**/src/**/*.ts, **/src/**/*.tsx"
        description: "Ported path-scoped rule (.claude/rules/<name>.md)"
        ---
        ```
2. **`agy` (`.agents/rules/*.md`) $\rightarrow$ `claude` (`.claude/rules/ps-<hex>-*.md`):**
   - `trigger: always_on` $\rightarrow$ `.claude/rules/ps-<hex>-<name>.md` (no `paths:` frontmatter; loads at startup).
   - `trigger: glob` $\rightarrow$ split `globs` on `,`, trim whitespace, strip synthetic leading `**/` when followed by a workspace directory name, **wrap every pattern in double quotes**, and emit YAML `paths:` list:
     ```yaml
     ---
     paths:
       - "src/**/*.ts"
       - "src/**/*.tsx"
     ---
     ```
   - `trigger: model_decision` $\rightarrow$ convert into progressive-disclosure Skill `<workdir>/.claude/skills/ps-<hex>-<name>/SKILL.md` using the rule's `description:` frontmatter (`WARN_RULE_MODEL_DECISION_TO_SKILL`).
   - `trigger: manual` $\rightarrow$ convert into user-only slash skill `<workdir>/.claude/skills/ps-<hex>-<name>/SKILL.md` with `disable-model-invocation: true`, `user-invocable: true`.
3. **`claude` / `agy` Path-Scoped Rules $\rightarrow$ `codex`:**
   - Materialize rule bodies under `<workdir>/.port_session/<port-id>/rules/<slug>.md` (`0600`).
   - Inject a compact **Conditional Rule Routing Index** (`<= 2 KiB`) into the merged Codex `developer_instructions` (see Algorithm D below):
     ```markdown
     When reading or editing files matching these globs, FIRST read the corresponding rule file:
     - `src/api/**/*.ts` -> `.port_session/ps-4f2a/rules/api.md`
     ```
   - Emit `WARN_CODEX_GLOB_RULES_INDEXED`.

#### C. Byte-Cap & Token-Budget Overflow Splitting
1. **Targeting `agy` (24,000-byte per-file cap & 20,000-token `defaultRulesBudget`):**
   - Measure UTF-8 byte length **after** expanding any `@` includes.
   - If `bytes <= 23_500`: write single file with mandatory `trigger:` + 1-sentence `description:` frontmatter.
   - If `bytes > 23_500`: split deterministically on Markdown `## ` (H2) headings (falling back to line boundaries) into `ps-<hex>-<slug>-part01.md`, `part02.md`, ... (each `<= 22,000` UTF-8 bytes), each carrying valid `trigger:` + section-specific `description:` frontmatter (`WARN_AGY_RULE_SPLIT_24KB`).
2. **Targeting `codex` (32,768-byte `project_doc_max_bytes` silent tail-truncation & 0-byte `AGENTS.override.md` trap):**
   - **Pre-Flight Check 1 (`AGENTS.override.md` Mute Trap):** In every directory from `worktree_root` to `<workdir>`, check if `AGENTS.override.md` exists:
     - If `AGENTS.override.md` exists and is **0 bytes or whitespace-only**, Codex intentionally mutes `AGENTS.md` in that directory! **NEVER** write ported rules to `AGENTS.md`: deliver via Codex Merged Config (Algorithm D) and emit `WARN_CODEX_EMPTY_OVERRIDE_MUTES_AGENTS_MD`.
     - If `AGENTS.override.md` exists and is **non-empty**, `AGENTS.md` is shadowed; deliver via Algorithm D (default) or fenced block in `AGENTS.override.md` under `--commit-env` (`WARN_CODEX_OVERRIDE_SHADOWS_AGENTS_MD`).
   - **Pre-Flight Check 2 (32 KiB Cap Calculation):** Sum UTF-8 bytes of all active instruction files along `worktree_root -> <workdir>` plus any ported `AGENTS.md` text. If `total_bytes > 32_768`, set `needed_max_bytes = min(ceil_4k(total_bytes), 131072)`, externalize sections $> 64\text{ KiB}$ into `.port_session/<port-id>/rules/`, and apply `project_doc_max_bytes = max(existing_cap, needed_max_bytes)` via Algorithm D (`WARN_CODEX_DOC_CAP_RAISED`).

#### D. Codex 4-Layer Precedence & Non-Clobbering Config Merger (`Layer 1 -c` > `Layer 2 .codex/config.toml` > `Layer 3 -p ps-<hex>` > `Layer 4 ~/.codex/config.toml`)
In `codex-cli 0.174.0`, trusted `<workdir>/.codex/config.toml` (**Layer 2**) overrides `-p ps-<hex>` (`$CODEX_HOME/ps-<hex>.config.toml`, **Layer 3**), and scalar keys (`developer_instructions`, `project_doc_max_bytes`, `project_doc_fallback_filenames`, `writable_roots`) **replace** lower layers rather than concatenating! Therefore, `port-session` **MUST**:
1. **Read & Merge Existing Layers First:** Parse `$CODEX_HOME/config.toml` (Layer 4) and `<workdir>/.codex/config.toml` (Layer 2, if present) via `tomlkit`:
   - `merged_dev_instructions = "\n\n---\n\n".join(filter(None, [layer4_dev_instr, layer2_dev_instr_stripped_of_prior_ps_fence, ported_repo_instr, ported_private_instr]))`
   - `merged_max_bytes = max(layer4_max_bytes or 32768, layer2_max_bytes or 32768, needed_max_bytes)`
   - `merged_fallbacks = unique_ordered([*layer4_fallbacks, *layer2_fallbacks, *ported_fallbacks])`
   - `merged_writable_roots = unique_ordered([*layer4_roots, *layer2_roots, *ported_add_dirs])`
   - `merged_network_access = bool(layer4_net and layer2_net and ported_net)` (non-escalating logical `AND`).
2. **Persist Repo-Scoped Keys in Layer 2 (When Trusted) So Plain `codex resume <UUID>` Works:**
   - When `<workdir>` is trusted, write repo-scoped keys (`project_doc_max_bytes`, `project_doc_fallback_filenames`, repo MCPs, and repo-derived `developer_instructions` wrapped in `<!-- BEGIN PORT-SESSION:ps-<hex> -->`) into `<workdir>/.codex/config.toml` (`tomlkit` AST edit, git-excluded via `info/exclude` if `existed_before == False` and `--commit-env` is false). Plain `codex resume <UUID>` will load these automatically!
3. **Isolate Machine-Private Keys in Layer 3 (`$CODEX_HOME/ps-<hex>.config.toml`, `0600`) + Layer 1 `-c` Override When Shadowed:**
   - Write machine-private data (`MEMORY.md`, `CLAUDE.local.md`, `--include-global-memory=ephemeral`, local/user MCPs, or all settings when `--no-trust-target` disables Layer 2) into `$CODEX_HOME/ps-<hex>.config.toml` (`0600`), **retaining the file after session exit** (only deleted on `port-session rollback <port-id>`).
   - **Shadow Guard:** Whenever `<workdir>` is trusted AND `<workdir>/.codex/config.toml` defines a scalar key (`developer_instructions`, `project_doc_max_bytes`, `writable_roots`, `network_access`) that differs from Layer 3's merged value, pass `-c <key>=<toml_literal(merged_value)>` (Layer 1) on the `codex` CLI invocation AND print on exit: `Resume with local memory/MCP profile: codex -C <workdir> -p ps-<hex> resume <UUID>`.

### 2.3 Six-Pair Rules & Local Instructions Translation Matrix

| Pair | Tracked Root Instructions | Local Gitignored Overrides (`CLAUDE.local.md` / `AGENTS.override.md`) | Child Subdirectory Instructions |
| :--- | :--- | :--- | :--- |
| **`claude -> agy`** | `./CLAUDE.md` / `./.claude/CLAUDE.md` $\rightarrow$ `.agents/rules/ps-<hex>-claude-root.md` (`trigger: always_on`, split if $>23.5\text{ KB}$). Leaves existing `GEMINI.md` & `AGENTS.md` untouched! | `./CLAUDE.local.md` $\rightarrow$ `.agents/rules/ps-<hex>-claude-local.md` (`trigger: always_on`, git-excluded). Also copied across when porting into a new Git worktree! | Child `./sub/CLAUDE.md` $\rightarrow$ `.agents/rules/ps-<hex>-sub-<slug>.md` with `trigger: glob`, `globs: "**/sub/**"` (preserves Claude's lazy-on-file-touch semantics!). |
| **`agy -> claude`** | If `<workdir>/AGENTS.md` exists and `<workdir>/CLAUDE.md` does not: create `CLAUDE.local.md` (default, git-excluded) or fenced `CLAUDE.md` (`--commit-env`) referencing `@AGENTS.md` + `@GEMINI.md`. If `CLAUDE.md` already exists: write `GEMINI.md` delta into `.claude/rules/ps-<hex>-agy-gemini.md`. | `.agents/rules/*.md` (excluding `ps-*`) $\rightarrow$ `.claude/rules/ps-<hex>-*.md` per Section 2.2.B.2 (git-excluded unless `--commit-env`). | Child `./sub/GEMINI.md` / `./sub/AGENTS.md` $\rightarrow$ `.claude/rules/ps-<hex>-sub-<slug>.md` with `paths: ["sub/**"]`. |
| **`claude -> codex`** | Apply Algorithm D: merge `["CLAUDE.md", ".claude/CLAUDE.md"]` into `project_doc_fallback_filenames` when no `AGENTS.md` / `AGENTS.override.md` exists; if `AGENTS.md` already exists (shadowing fallbacks!), merge `CLAUDE.md` delta into `developer_instructions` (or fenced block in `AGENTS.md` under `--commit-env`). | `./CLAUDE.local.md` $\rightarrow$ merged `developer_instructions` in `$CODEX_HOME/ps-<hex>.config.toml` (`0600` + Layer-1 `-c` if Layer 2 sets `developer_instructions`). **Never** create `AGENTS.override.md` by default! | Child `./sub/CLAUDE.md` outside CWD chain $\rightarrow$ indexed in `developer_instructions` (Codex only walks `root -> cwd`). |
| **`codex -> claude`** | `./AGENTS.md` $\rightarrow$ `.claude/rules/ps-<hex>-codex-agents.md` containing `@AGENTS.md` (in-repo 1-hop import). | Non-empty `./AGENTS.override.md` $\rightarrow$ `./CLAUDE.local.md` fenced block (`<!-- BEGIN PORT-SESSION:ps-<hex> -->`), suppressing `@AGENTS.md` rule so Claude mirrors Codex's override shadowing (`WARN_CODEX_OVERRIDE_APPLIED`). | Ancestor/CWD `AGENTS.md` files along `root -> cwd` $\rightarrow$ `.claude/rules/ps-<hex>-dir-<slug>.md` (`paths: ["<rel_dir>/**"]`). |
| **`codex -> agy`** | `./AGENTS.md` is **natively loaded by `agy` with zero edits!** Only `config.toml` `instructions`/`developer_instructions` need writing to `.agents/rules/ps-<hex>-codex-dev.md` (`trigger: always_on`). | Non-empty `./AGENTS.override.md` $\rightarrow$ `.agents/rules/ps-<hex>-codex-override.md` (`trigger: always_on`) with explicit precedence header (`WARN_AGY_BOTH_AGENTS_AND_OVERRIDE_ACTIVE`). | Along `cwd -> root`, `agy` natively walks and loads `AGENTS.md`! |
| **`agy -> codex`** | `./AGENTS.md` loads natively in `codex` (unless muted by `AGENTS.override.md`). `./GEMINI.md` $\rightarrow$ add `"GEMINI.md"` to `project_doc_fallback_filenames` via Algorithm D if no `AGENTS.md` exists; if **both** `AGENTS.md` and `GEMINI.md` exist in the same dir, merge `GEMINI.md` into `developer_instructions` via Algorithm D! | `.agents/rules/*.md` (`always_on` / `glob`) $\rightarrow$ merged `developer_instructions` + Conditional Rule Routing Index via Algorithm D. | Child `GEMINI.md` $\rightarrow$ indexed in `developer_instructions` when `AGENTS.md` coexists in same directory. |

---

## 3. Memory Files Investigation & Deterministic Porting Rules

### 3.1 Master Comparative Table of All Memory Types (`claude` vs `agy` vs `codex`)

| Vendor & Memory Tier | Exact On-Disk Path | Scope & Authorship | Git Tracked? | Startup Load & Hard Caps | Truncation / Overflow Behavior | Worktree Interaction |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **`claude` 1. Global User Instructions** | `~/.claude/CLAUDE.md` (+ `~/.claude/rules/*.md`) | **Global User** (human/agent edited) | No | Loaded in full every session (`--bare` skips) | Bounded only by model context | Shared globally across all repos & worktrees |
| **`claude` 2. Project Local Memory** | `<workdir>/CLAUDE.local.md` | **Worktree-Local** (personal machine overrides) | No (gitignored) | Loaded in full at startup | Bounded by model context | **Isolated per checkout!** New `git worktree` lacks `CLAUDE.local.md` unless copied |
| **`claude` 3. Auto Memory Index** | `~/.claude/projects/<encode(common_repo_id_path)>/memory/MEMORY.md` | **Repo-Shared** (autonomous Claude writes; opt-out: `autoMemoryEnabled: false` or `CLAUDE_CODE_DISABLE_AUTO_MEMORY=1`) | **Never** | **Strictly first 200 lines OR 25,000 bytes (25 KB)** injected into system prompt | **Lines 201+ or bytes >25 KB silently truncated!** Must remain a concise index | **Shared across all worktrees** of the same repo via `resolve_git_roots()`! |
| **`claude` 4. Auto Memory Topic Files** | `~/.claude/projects/<encode(common_repo_id_path)>/memory/<topic>.md` | **Repo-Shared** (`name`, `description`, `type: user\|feedback\|project\|reference` YAML frontmatter) | **Never** | **0 bytes at startup** (loaded on demand via `Read` tool from `MEMORY.md` links) | Unlimited file count; read selectively | **Shared across all worktrees** of the same repo |
| **`claude` 5. Subagent Persistent Memory** | `~/.claude/agent-memory/<agent>/` (`user`), `.claude/agent-memory/<agent>/` (`project`), `.claude/agent-memory-local/<agent>/` (`local`) | **Per-Subagent** (`memory:` key in `.claude/agents/<agent>.md`) | `project` only | Loaded only when named subagent spawns | Scoped to subagent context | `local` is per-worktree; `project` is branch-tracked; `user` is global |
| **`claude` 6. Session Working Tasks & Plans** | `~/.claude/tasks/<session-uuid>/<id>.json` + `~/.claude/plans/<slug>.md` (default, or `settings.json` `plansDirectory`) | **Session-Scoped** (`TaskCreate`/`TaskUpdate` & `plan` mode) | No | Hydrated on `claude --resume <uuid>` or `--session-id <uuid>` | JSON task graph (`pending`, `in_progress`, `completed`, `blocks`, `blockedBy`) | Bound to `<session-uuid>` regardless of worktree |
| **`agy` 1. Global User Memory** | `~/.gemini/GEMINI.md` (`## Gemini Added Memories` section) + `~/.gemini/config/{GEMINI,AGENTS}.md` | **Global User** (human + agent auto-appended bullets; shared with Gemini CLI) | No | Injected every session as `<RULE[user_global]>` | **24,000 bytes/file** cap + shares **20,000-token `defaultRulesBudget`** | Shared globally across all workspaces & worktrees |
| **`agy` 2. Workspace Learned Memory** | `<workdir>/GEMINI.md`, `<workdir>/AGENTS.md`, `<workdir>/.agents/rules/*.md` | **Workspace-Scoped** (updated interactively via `/learn`) | Repo-dependent | `always_on` loaded up to **24,000 bytes/file** and **20,000-token aggregate budget** | `/learn` condenses or splits into `.agents/rules/*.md`; over-budget rules demoted to path pointers | Walked `cwd -> .git` boundary of active worktree |
| **`agy` 3. Session Brain Artifacts** | `~/.gemini/antigravity-cli/brain/<conversation-id>/{task.md, implementation_plan.md, walkthrough.md, scratch/}` (+ `*.metadata.json`) | **Session-Scoped** (`write_file` / `edit_file` with `ArtifactMetadata`) | **Never** | Bound to `<conversation-id>` (`Artifact Directory Path` injected into system prompt) | Per-read `read_file` window (800 lines / 46,080 bytes) | Stored centrally in `antigravity-cli/brain/<id>/` independent of worktree |
| **`codex` 1. Global Static Instructions** | `$CODEX_HOME/AGENTS.override.md` **else** `$CODEX_HOME/AGENTS.md` | **Global User** (human/agent edited) | No | Loaded in full every session (**exempt** from `project_doc_max_bytes`!) | No 32 KiB cap on `$CODEX_HOME/AGENTS.md` | Shared globally across all repos & worktrees |
| **`codex` 2. Stage-1 Thread Memories** | `$CODEX_HOME/memories_1.sqlite` (`stage1_outputs` table: `thread_id`, `raw_memory`, `rollout_summary`, `rollout_slug`) | **Session-Extracted** (background worker when `[features] memories = true`; opt-out per thread: `memory_mode = 'disabled'`) | **Never** | Feeding input to Stage 2; **not** injected raw unless queried | SQLite text rows keyed by `thread_id` | Keyed by `thread_id` (portable per-session memory source!) |
| **`codex` 3. Stage-2 Consolidated Summary** | `$CODEX_HOME/memories_v2/memory_summary.md` (legacy: `$CODEX_HOME/memories/`) | **Global Cross-Project User Memory** (consolidated across all user threads!) | **Never** | Injected into developer prompt when `[features] memories = true` | Bounded to **`< 10 KiB`** by Stage-2 consolidator | **Global across all user repos** (contains multi-project facts!) |
| **`codex` 4. Session Goals & Plan State** | `$CODEX_HOME/goals_1.sqlite` (`thread_goals` table) + `update_plan` tool items in `rollout-*.jsonl` | **Session-Scoped** | **Never** | Active for `thread_id` on `codex resume <uuid>` | Token/time budget & objective metadata | Keyed by `thread_id` |

### 3.2 Mandatory Scope Firewall: Project/Session Memory vs. Global User Memory

> [!CAUTION]
> **Hard Product Rule — Zero Global Memory Pollution or Cross-Repo Leakage:**
> 1. **Project & Session Memories are PORTED BY DEFAULT** (`claude` Auto Memory `MEMORY.md` + `<topic>.md`, `.claude/agent-memory{,-local}/`, `CLAUDE.local.md`, `~/.claude/tasks/<uuid>/`, `~/.claude/plans/`; `agy` workspace `GEMINI.md`/`.agents/rules/` + `brain/<id>/{task,implementation_plan,walkthrough,scratch}`; `codex` session-specific `memories_1.sqlite` `stage1_outputs WHERE thread_id = <source_uuid>` + `goals_1.sqlite` `WHERE thread_id = <source_uuid>`).
> 2. **Global User Memories are EXCLUDED BY DEFAULT** (`~/.claude/CLAUDE.md`, `~/.claude/agent-memory/`, `~/.gemini/GEMINI.md` `## Gemini Added Memories`, `~/.codex/AGENTS.md`, and Codex's cross-project `$CODEX_HOME/memories_v2/memory_summary.md`).
>    - *Why `memories_v2/memory_summary.md` is classified as Global:* Stage 2 consolidates Stage-1 outputs across **every repository the user works on**. Writing it into `<workdir>` would leak private facts from unrelated repositories into `docker build` contexts or cloud sync!
> 3. **Opt-In `--include-global-memory[=ephemeral|fenced]` Behavior (Strictly Outside `<workdir>`!):**
>    - **`--include-global-memory` (or `=ephemeral`, default when flag passed):** Scrubs high-entropy tokens and stages source global memory **exclusively outside `<workdir>`** in `0600` files:
>      - `-> claude`: `--append-system-prompt-file ~/.port_session/archives/<port-uuid>/global-memory.md`
>      - `-> codex`: `$CODEX_HOME/ps-<hex>.config.toml` `developer_instructions` (+ Layer-1 `-c` if shadowed per Section 2.2.D)
>      - `-> agy`: `~/.gemini/config/plugins/pu-<hex>/rules/AGENTS.md` (`0600`, inside the `0700` `pu-<hex>` plugin directory that is automatically removed when the `agy` child process exits!)
>      - **NEVER writes global memory into `<workdir>/` and NEVER modifies `~/.gemini/GEMINI.md`, `~/.claude/CLAUDE.md`, or `~/.codex/AGENTS.md`.**
>    - **`--include-global-memory=fenced --persist-global-memory`:** Requires explicit interactive confirmation (or `--yes`). Backs up target global file to `rollback.json` and appends a Tier 3 `<!-- BEGIN PORT-SESSION:ps-<hex> -->` block (for `agy`, placed *above* `## Gemini Added Memories` so Antigravity's bullet-list parser is undisturbed).

### 3.3 Exact 6-Pair Project & Session Memory Porting Specification

#### 1. `claude -> agy`
- **Source Extraction:**
  1. Compute `common_repo_id_path` via `resolve_git_roots(<src_cwd>)` (Section 1.3.A — submodule and bare-repo worktree safe!).
  2. Locate `~/.claude/projects/<encodeProjectPath(common_repo_id_path)>/memory/` (using 200-char prefix scan + `cwd`/`projectPath` verification if $>200$ chars).
  3. Read `MEMORY.md`, all `<topic>.md` files, workspace subagent memories (`.claude/agent-memory/<agent>/` and `.claude/agent-memory-local/<agent>/`), `~/.claude/tasks/<src_uuid>/*.json`, and any session plan in `plansDirectory` / `~/.claude/plans/*.md`.
- **Target Materialization (Byte-Bounded & Absolute-Path Safe):**
  1. Copy `<topic>.md` files to `<workdir_realpath>/.port_session/<port-id>/memory/<topic>.md` (`0600`).
  2. Rewrite relative Markdown links inside `MEMORY.md` (`[label](feedback_testing.md)`) to **absolute filesystem paths** (`[label](<workdir_realpath>/.port_session/<port-id>/memory/feedback_testing.md)`) so `agy`'s `read_file(Path=...)` resolves them unambiguously without `../../` base-path confusion.
  3. **Post-Rewrite UTF-8 Byte Pagination (`<= 24,000`-byte `agy` cap):** Measure UTF-8 byte length `B` of the rewritten `MEMORY.md` (including YAML frontmatter `trigger: always_on`, `description: "Ported Claude Auto Memory index"`):
     - If `B <= 23_500`: write single file `<workdir>/.agents/rules/ps-<hex>-memory.md`.
     - If `B > 23_500` (for **any** upper size, e.g. 30–50 KB+ after path expansion): split on line boundaries so `<workdir>/.agents/rules/ps-<hex>-memory.md` is `<= 22,000` UTF-8 bytes, write all remaining lines into `<workdir_realpath>/.port_session/<port-id>/memory/overflow-index.md` (`0600`), and append `\nAdditional memory index entries: <workdir_realpath>/.port_session/<port-id>/memory/overflow-index.md\n` (`WARN_MEMORY_INDEX_PAGINATED`).
  4. **Subagent Persistent Memory (Row 5):** Copy `.claude/agent-memory/<agent>/` and `.claude/agent-memory-local/<agent>/` into `<workdir_realpath>/.port_session/<port-id>/agent-memory/<agent>/` (`0600`) and append `Before starting, read persistent agent notes in <workdir_realpath>/.port_session/<port-id>/agent-memory/<agent>/.` to the ported `.agents/agents/<mapped_agent>.md` body (user-scoped `~/.claude/agent-memory/<agent>/` is staged in `~/.port_session/archives/<port-uuid>/agent-memory/<agent>/` via `--add-dir` only when `--include-global-memory` is set).
  5. Render `~/.claude/tasks/<src_uuid>/*.json` (`pending` $\rightarrow$ `- [ ]`, `in_progress` $\rightarrow$ `- [/]`, `completed` $\rightarrow$ `- [x]`, preserving `blockedBy`) and plan `.md` into `<workdir>/.port_session/<port-id>/artifacts/{task.md, implementation_plan.md}` for Turn-1 `brain/<new-id>/` adoption via `agy -i`.

#### 2. `agy -> claude`
- **Source Extraction:**
  1. Read `~/.gemini/antigravity-cli/brain/<src_id>/{task.md, implementation_plan.md, walkthrough.md}` and non-empty files in `brain/<src_id>/scratch/`.
  2. *(Note: Workspace `.agents/rules/*.md`—including `/learn` rules—are already ported once to `.claude/rules/ps-<hex>-*.md` in Section 2.2.B.2. Do **NOT** copy `.agents/rules/*.md` into `MEMORY.md`, preventing double-injection!)*
- **Target Materialization (Enforcing Claude's Hard 200-Line / 25 KB `MEMORY.md` Cliff & Zero External `@~/` Imports):**
  1. Compute `common_repo_id_path` via `resolve_git_roots(<workdir>)` $\rightarrow$ `target_mem_dir = ~/.claude/projects/<encodeProjectPath(common_repo_id_path)>/memory/`.
  2. If `walkthrough.md` or `scratch/*` has durable session context, write `target_mem_dir/ps-<hex>-agy-context.md` with Claude v2.1+ YAML frontmatter:
     ```markdown
     ---
     name: Ported Antigravity Session Walkthrough & Scratch Notes (ps-4f2a)
     description: Architectural findings, verification results, and scratch notes from Antigravity session
     type: project
     ---
     ```
  3. **Strict `MEMORY.md` Budget Guard (`<= 190 lines` AND `<= 24,000 bytes`):**
     - Prepare a 3-line fenced pointer block:
       ```markdown
       <!-- BEGIN PORT-SESSION:ps-4f2a -->
       - [Antigravity Session Context](ps-4f2a-agy-context.md) — Walkthrough & scratch findings
       <!-- END PORT-SESSION:ps-4f2a -->
       ```
     - Measure `existing_lines` and `existing_bytes` of `target_mem_dir/MEMORY.md`:
       - If `existing_lines + 3 <= 190` **and** `existing_bytes + block_bytes <= 24_000`: back up `MEMORY.md` to `rollback.json` and append the 3-line fenced pointer.
       - **Overflow Fallback (Zero External `@~/` Import!):** If `MEMORY.md` is already $> 187$ lines or $> 23,800$ bytes, leave `MEMORY.md` untouched, copy full notes to `<workdir>/.port_session/<port-id>/memory/agy-context.md` (`0600`), and write a self-contained `<= 4,000`-byte summary **directly inline** inside `<workdir>/.claude/rules/ps-<hex>-memory-pointer.md` referencing `.port_session/<port-id>/memory/agy-context.md` for `Read` (`WARN_CLAUDE_MEMORY_MD_AT_CAPACITY`).
  4. **Task, Plan, & `--session-id` Binding:**
     - Parse `brain/<src_id>/task.md` checkboxes (`- [ ]`, `- [/]`, `- [x]`) into `~/.claude/tasks/<new_session_uuid>/<1..N>.json` (`id`, `subject`, `description`, `activeForm`, `status`, `blocks: []`, `blockedBy: []`).
     - Resolve `plans_dir` from target `.claude/settings{.local,}.json` `plansDirectory` if configured, **else `~/.claude/plans/`** (Claude's default global plans directory, backed up in `rollback.json`), and write `<plans_dir>/ps-<hex>-plan.md`.
     - On Strategy A, launch `claude --resume <new_session_uuid>`; on Strategy B fallback, pass **`claude --session-id <new_session_uuid> --append-system-prompt-file ...`** so `~/.claude/tasks/<new_session_uuid>/` binds to the live session!

#### 3. `claude -> codex`
- **Source Extraction:** Same as `claude -> agy` (`MEMORY.md`, `<topic>.md`, `.claude/agent-memory{,-local}/`, `~/.claude/tasks/<src_uuid>/`, plans).
- **Target Materialization:**
  1. Copy `<topic>.md` files to `<workdir>/.port_session/<port-id>/memory/<topic>.md` (`0600`) and `.claude/agent-memory{,-local}/<agent>/` to `<workdir>/.port_session/<port-id>/agent-memory/<agent>/` (`0600`, referenced from `.agents/skills/agent-<name>/SKILL.md`).
  2. Rewrite topic links in `MEMORY.md` to `.port_session/<port-id>/memory/<topic>.md` and merge `MEMORY.md` (`<= 12 KiB`; overflow in `.port_session/<port-id>/memory/overflow-index.md`) into `$CODEX_HOME/ps-<hex>.config.toml` `developer_instructions` (+ Layer-1 `-c` shadow guard if `<workdir>/.codex/config.toml` also sets `developer_instructions`, per Section 2.2.D).
  3. Render `~/.claude/tasks/<src_uuid>/*.json` and plan path into `<workdir>/.port_session/<port-id>/capsule.md` AND emit a synthetic `update_plan` summary in the ported rollout's initial context block.

#### 4. `codex -> claude`
- **Source Extraction (Online-Safe SQLite Snapshot):**
  1. Open `$CODEX_HOME/memories_1.sqlite` and `$CODEX_HOME/goals_1.sqlite` (if present) using `sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)` and `conn.backup(temp_mem_db)`.
  2. Query `SELECT raw_memory, rollout_summary, rollout_slug FROM stage1_outputs WHERE thread_id = ?` (`<source_uuid>`) and `SELECT objective, status, token_budget, tokens_used FROM thread_goals WHERE thread_id = ?`, plus latest `update_plan` items from `rollout-*.jsonl`.
  3. *(Skip `$CODEX_HOME/memories_v2/memory_summary.md` unless `--include-global-memory` is passed.)*
- **Target Materialization:**
  1. If `stage1_outputs` row exists for `<source_uuid>`, write `ps-<hex>-codex-thread.md` (`type: project`) inside `~/.claude/projects/<encodeProjectPath(common_repo_id_path)>/memory/` and insert a 3-line fenced pointer into `MEMORY.md` using the exact `<= 190 lines` / `<= 24,000 bytes` guard and inline `.claude/rules/ps-<hex>-memory-pointer.md` fallback from `agy -> claude`.
  2. Convert `thread_goals` + `update_plan` items into `~/.claude/tasks/<new_session_uuid>/<id>.json` (passing `--session-id <new_session_uuid>` on Strategy B fallback).

#### 5. `codex -> agy`
- **Source Extraction:** Same online `sqlite3.backup` extraction of `memories_1.sqlite` (`WHERE thread_id = <source_uuid>`) + `goals_1.sqlite` + `rollout-*.jsonl` `update_plan` (`memories_v2/memory_summary.md` only if `--include-global-memory`).
- **Target Materialization:**
  1. Write thread `raw_memory` + `rollout_summary` to `<workdir>/.agents/rules/ps-<hex>-codex-memory.md` (`trigger: always_on`, byte-paginated at `<= 22,000` bytes into `<workdir_realpath>/.port_session/<port-id>/memory/overflow-index.md` if $> 23,500$ bytes).
  2. Materialize `thread_goals` + `update_plan` checklist into `<workdir>/.port_session/<port-id>/artifacts/task.md` for Turn-1 `brain/<new-id>/task.md` adoption via `agy -i`.

#### 6. `agy -> codex`
- **Source Extraction:** `brain/<src_id>/{task.md, implementation_plan.md, walkthrough.md, scratch/}`.
- **Target Materialization:**
  1. Stage `task.md`, `implementation_plan.md`, and `walkthrough.md` (plus `scratch/*`) into `<workdir>/.port_session/<port-id>/artifacts/` (`0600`).
  2. Merge concise summary + pointers to `.port_session/<port-id>/artifacts/{task,implementation_plan,walkthrough}.md` (`<= 12 KiB`) into `$CODEX_HOME/ps-<hex>.config.toml` `developer_instructions` (+ Layer-1 `-c` shadow guard per Section 2.2.D).

---

## 4. Skills, Slash Commands, Subagents, & Plugins

### 4.1 `SKILL.md` Normalization & Physical Materialization Rules

| Property | Claude Code (`claude` v2.1.x) | OpenAI Codex (`codex` v0.174.0) | Google Antigravity (`agy` v1.5.29) |
| :--- | :--- | :--- | :--- |
| **Workspace Paths** | `.claude/skills/<name>/SKILL.md` | `.agents/skills/<name>/SKILL.md` (preferred), `.codex/skills/<name>/SKILL.md` | `.agents/skills/<name>/SKILL.md` (walked `cwd -> .git` root) |
| **User Global Paths** | `~/.claude/skills/<name>/SKILL.md` | `~/.agents/skills/<name>/SKILL.md`, `$CODEX_HOME/skills/<name>/SKILL.md` | `~/.gemini/config/skills/`, `~/.gemini/skills/`, `~/.agents/skills/` (`~/.gemini` wins on collision) |
| **Missing Frontmatter / `name` Mismatch** | Tolerated (falls back to folder name) | Requires `name` + `description` | **Hard-dropped silently!** Frontmatter is mandatory, `description` must be non-empty, and `name` **MUST match `<skill-name>` folder name** |
| **External Symlinks in Workspace** | Allowed | Allowed | **REJECTED (`v1.5.16–1.5.29+` workspace confinement)!** External symlinks, `../`, and external absolute paths in workspace `.agents/` are skipped |
| **Body Size Limit** | Context-bounded | Context-bounded | **`24,000` bytes** (`agy plugin validate` warns/truncates above 24 KB; overflow belongs in `references/`) |
| **Dynamic Substitutions** | `$ARGUMENTS`, `$0`, `$1`, `${CLAUDE_SESSION_ID}`, `` !`shell cmd` `` pre-exec, `context: fork` | Natural-language activation (`$skill-name` mention) | Natural-language activation or `/<skill-name>` slash command (`disable-slash-command`, `disable-model-invocation`) |

#### Deterministic `SKILL.md` Compiler Steps (Applied on Every Workspace Skill Port)
1. **Scope Filtering:** Only workspace-scoped skills (`.claude/skills/`, `.codex/skills/`, `.agents/skills/`) are ported into target workspace directories by default (and every newly created target skill folder is registered in `# BEGIN PORT-SESSION-EXCLUDE:<port-id>` unless `--commit-env` is set). Vendor-private global skills (`~/.claude/skills/`, `$CODEX_HOME/skills/`, `~/.gemini/config/skills/`) are ported only when `--include-global-skills` is passed (strictly into user-level target directories).
2. **Slug & Frontmatter Normalization:**
   - Normalize `<skill-name>` folder to lowercase kebab-case `^[a-z0-9]+(-[a-z0-9]+)*$` (max 50 chars).
   - Parse or synthesize YAML frontmatter: set `name: <skill-name>` (exact folder match) and ensure non-empty single-paragraph `description` (extracted from opening paragraph if absent, max 500 chars).
   - Preserve cross-compatible flags (`disable-model-invocation`); strip vendor-private keys (`context`, `agent`, `allowed-tools`, `argument-hint`) when targeting `agy`/`codex` (`WARN_SKILL_FRONTMATTER_STRIPPED`).
3. **Physical Deep Copy (Mandatory for `agy` & Worktree Isolation):**
   - Copy `<skill-dir>/` (`SKILL.md`, `scripts/`, `references/`, `assets/`, `examples/`) into target (`<workdir>/.agents/skills/<skill-name>/` for `agy`/`codex`, or `<workdir>/.claude/skills/<skill-name>/` for `claude`) using **physical file copies** (`symlinks=False`).
   - **External Symlink Escape Guard:** Before dereferencing any symlink inside a source skill folder, verify `realpath(symlink_target)` resides inside `realpath(source_skill_dir)` or `realpath(source_workdir)`. Any symlink escaping outside is refused and skipped with `ERR_SKILL_EXTERNAL_SYMLINK_BLOCKED`.
4. **Substitution & Size Normalization:**
   - Targeting `agy` or `codex` from `claude`:
     - Rewrite `$ARGUMENTS`, `$ARGUMENTS[n]`, `$0`, `$1` to `<user-provided arguments>` and prepend `> Apply this workflow to the target arguments specified in the user's request.`
     - Rewrite Claude `` !`cmd` `` pre-execution directives to `` (run command `cmd` first and use its output) `` (`WARN_SKILL_DYNAMIC_SHELL_REWRITTEN`).
   - Targeting `agy` when `SKILL.md` exceeds `23,500` UTF-8 bytes: move sections after the first H2 boundary past byte `16,000` into `<skill-dir>/references/extended-instructions.md` and append `Read <workdir_realpath>/.agents/skills/<skill-name>/references/extended-instructions.md for the remaining steps.` (`WARN_AGY_SKILL_BODY_PAGINATED`).

### 4.2 Legacy Slash Commands & Prompts $\rightarrow$ `SKILL.md` Translation

- **Sources:** Claude `.claude/commands/**/*.md` (workspace) / `~/.claude/commands/**/*.md` (`--include-global-skills`) and Codex `~/.codex/prompts/*.md` (`--include-global-skills`).
- **Target Mapping:**
  - **Into `agy` or `codex`:** Compile `<subpath>/<cmd>.md` into `<target_skills_root>/ps-<hex>-<subpath>-<cmd>/SKILL.md` (or `<subpath>-<cmd>/SKILL.md` when `--commit-env` is set and no collision exists), setting `name` to folder name, `description` from frontmatter or opening sentence, and rewriting `$ARGUMENTS` / `$1` per Section 4.1.
  - **Into `claude`:** `agy` workflows (`.agents/workflows/*.md`) or skills with `disable-model-invocation: true` map to `.claude/skills/<name>/SKILL.md` with `disable-model-invocation: true`, `user-invocable: true`.

### 4.3 Custom Subagent Translation Matrix (`agents/*.md`)

| Field / Capability | Claude (`.claude/agents/<name>.md`) | Antigravity (`.agents/agents/<name>.md`) | Codex (`codex` v0.174.0) |
| :--- | :--- | :--- | :--- |
| **Reserved / Collision Names** | `general-purpose`, `Explore`, `Plan` | `self`, `browser`, `research`, `deepagent`, `review-agent` (**prefix `claude-<name>` on clash!**) | `review-agent` (built-in skill) |
| **Role Flags** | Implicitly both subagent & `--agent <name>` | **Must set `subagent: true`, `mainAgent: false`** (or `mainAgent: true` if active session ran `claude --agent <name>`) | Subagents packaged as Skills (`skills/<name>/SKILL.md` + optional `agents/openai.yaml`) |
| **Tool Grants** | Omitted `tools:` = **ALL tools**; `disallowedTools:` subtracts | Omitted `tools:` = **restricted read-only subset!** **MUST always emit explicit `tools:` list!** | Controlled by session sandbox + skill instructions |
| **Model Key** | `sonnet`, `opus`, `haiku`, `inherit` | `inherit \| flash_lite \| flash \| pro` (**NEVER copy `opus`/`sonnet`—always emit `model: inherit`!**) | Session/profile model |
| **Worktree / Sandbox Isolation** | `isolation: worktree`, `permissionMode: plan` | `commandExecutionPolicy: sandbox` (when `permissionMode` is restrictive) | Managed via `codex` subagent/worktree flags |

#### Deterministic Tool-Grant Compiler (`claude` $\leftrightarrow$ `agy`)
- **If Claude subagent omits `tools:`:** Start from `[read_file, edit_file, write_file, run_command, manage_task, search_web, send_message]`, removing equivalents of any `disallowedTools` (`Write` $\rightarrow$ `write_file`; `Edit` $\rightarrow$ `edit_file`; `Bash` $\rightarrow$ `run_command`, `manage_task`).
- **If Claude subagent specifies `tools:`:** Map `Read`/`Glob`/`Grep` $\rightarrow$ `read_file`; `Edit`/`MultiEdit` $\rightarrow$ `edit_file`; `Write` $\rightarrow$ `write_file`; `Bash` $\rightarrow$ `run_command`, `manage_task`; `WebSearch`/`WebFetch` $\rightarrow$ `search_web`; `Task`/`Agent` $\rightarrow$ `send_message`.
- **Targeting `codex` from `claude` or `agy`:** Compile each custom subagent `<name>.md` into `<workdir>/.agents/skills/agent-<name>/SKILL.md` (`description: "Specialized subagent workflow: <orig_description>"`, git-excluded unless `--commit-env`) and emit `WARN_SUBAGENT_CONVERTED_TO_SKILL`.

### 4.4 Plugin Translation, 3-Plugin Partitioning, & `agy` 64-Character MCP Tool Limit

#### Plugin Bundle Structural Mapping

| Component | Claude Plugin (`my-plugin/`) | Codex Plugin (Agent Plugins v1 `my-plugin/`) | Antigravity Plugins (`ps-<hex>`, `pv-<hex>`, `pu-<hex>`) |
| :--- | :--- | :--- | :--- |
| **Manifest Path** | `.claude-plugin/plugin.json` (optional; `name` only required key) | `plugin.json` (`$schema: https://agent-plugins.org/schemas/1.0.0/plugin.schema.json`) or `.codex-plugin/plugin.json` | **`plugin.json` at plugin root** (export also checks `.antigravity-plugin/plugin.json` & `.gemini-plugin/plugin.json`) |
| **MCP Config Path** | `.mcp.json` | `mcp.json` (or legacy `.mcp.json`) | **`mcp_config.json`** (export also reads Agent Plugins `mcp.json`) |
| **Hooks Path** | `hooks/hooks.json` | `hooks/hooks.json` (`extensions["com.openai"].hooks`) | **`hooks.json` STRICTLY AT `ps-<hex>/hooks.json` ROOT** (**NEVER** `hooks/hooks.json`, and **NEVER** inside `pv-<hex>`!) |
| **Rules Path** | *(Via `CLAUDE.md` / skills)* | *(Via `skills/`)* | `rules/AGENTS.md` (plain Markdown, always active while plugin enabled) |
| **Path Env Vars** | `${CLAUDE_PLUGIN_ROOT}` | `PLUGIN_ROOT`, `PLUGIN_DATA`, `CLAUDE_PLUGIN_ROOT` | `${PLUGIN_ROOT}` & `${PLUGIN_DATA}` string-expanded in `mcp_config.json` `command`/`args` (and passed as process env vars `$PLUGIN_ROOT` / `$PLUGIN_DATA` in `hooks.json`!) |

#### Enforcing Antigravity's Hard 64-Character `mcp_<plugin>_<server>_<tool>` Limit & `variables` Isolation
In `agy` `v1.5.25+`:
1. Every plugin MCP tool is registered as `mcp_<plugin_name>_<server_name>_<tool_name>` with a **hard 64-ASCII-character ceiling**.
2. `plugin.json` `"name"` is a **global unique key** (duplicate `"name"` drops lower-precedence plugins silently).
3. If **any** server in a plugin declares `"variables"`, **`agy` starts that entire plugin DISABLED**!

Therefore, `port-session` enforces four deterministic invariants:
1. **3-Way Partitioned Short Names (`<= 8` Chars Each):**
   - `ps-<hex>` (`7–8` chars) at `<workdir>/.agents/plugins/ps-<hex>/`: holds workspace `hooks.json` + ready-to-run `stdio` / static-`http` / bridged-`http` MCP servers. **Zero `"variables"` permitted**—guaranteed active on Turn 1!
   - `pv-<hex>` (`7–8` chars) at `<workdir>/.agents/plugins/pv-<hex>/`: created *only* when workspace HTTP MCP servers declare `"variables"` (and `--mcp-http-bridge` is false). Starts disabled without affecting `ps-<hex>`!
   - `pu-<hex>` (`7–8` chars) at `~/.gemini/config/plugins/pu-<hex>/` (`0700` dir, `0600` files): holds machine-local (`~/.claude.json` `projects[cwd].mcpServers`), secret-demoted, and `--include-user-mcp` servers (env-auth HTTP servers in `pu-<hex>` always use the `/bin/sh` `mcp-remote` stdio bridge so `pu-<hex>` has zero `"variables"` and works immediately!). When `pu-<hex>` is materialized and `--persist-user-mcp` is false, `port-session` runs `agy` as a foreground child process with inherited TTY FDs and signal forwarding (`SIGINT`/`SIGTERM`/`SIGHUP`) and **unlinks `pu-<hex>` immediately on `agy` exit** so machine-local MCPs never leak into other workspaces!
2. **Server Key Compression (`<= 14` Characters) & Cross-Reference Map (`mcp_server_map`):**
   - If `<orig_server_name>` exceeds 14 characters, shorten deterministically to `<short_srv> = <first8>-<4hex(sha256(orig))>` (13 chars, e.g., `"atlassia-9c1e"`), record `mcp_server_map[orig_server_name] = (plugin_id, short_srv)` for Section 5.2 (hook matchers), Section 5.3 (`Shim A`), and Section 7.2 (`mcp(...)` permissions), and emit `WARN_AGY_MCP_SERVER_SHORTENED`.
   - *Character Budget Proof:* Even with an 8-char collision ID (`ps-4f2a1`) and max 14-char server name, `"mcp_ps-4f2a1_<14char>_"` is $4 + 8 + 1 + 14 + 1 = 28$ chars (`27` chars for 7-char `ps-4f2a`), leaving **36–37+ characters** for `<tool_name>`!
3. **Post-Write Validation:** Run `agy plugin validate <plugin_dir> --strict --json` during staging (treating the expected `variables` off-until-filled notice on `pv-<hex>` as informational, and blocking/repairing any error on `ps-<hex>` or `pu-<hex>`).
4. **User-Scope Claude Plugins:** `~/.claude/plugins/` bundles remain untouched unless `--import-user-plugins` is passed (delegating to `agy plugin import claude`).

---

## 5. Lifecycle Hooks Compatibility Matrix & Behavior Shims

### 5.1 Complete Cross-Vendor Hook Event Matrix

| Source Event | `claude` (v2.1.x) | `codex` (v0.174.0 — `PascalCase` in `hooks.json`) | `agy` (v1.5.29 — Named Hook Groups) | Deterministic Cross-Vendor Translation Rule |
| :--- | :--- | :--- | :--- | :--- |
| **`SessionStart`** | Supported (`startup\|resume\|clear\|compact`) | Supported | Supported (flat handler list) | **Direct port** across all 6 pairs via `Shim A` (`EVENT="SessionStart"`) / `Reverse Shim B`. |
| **`UserPromptSubmit`** | Supported (blocks on exit `2` / `decision: "block"`) | Supported (blocks on exit `2` / `onFailure: "block"`) | **No `UserPromptSubmit`** $\rightarrow$ **Shim via `PreInvocation`!** | `claude <-> codex`: direct. `-> agy`: bind to `PreInvocation` via `Shim A` (`EVENT="PreInvocation"`, `ORIG_EVENT="UserPromptSubmit"`, debounced on `invocationNum == 0`). |
| **`PreToolUse`** | Supported (`matcher` regex; blocks on exit `2` or `permissionDecision: "deny"`) | Supported (`matcher` regex; blocks on exit `2` / JSON) | Supported (`matcher` regex; **FAILS OPEN on exit != 0!** Must exit `0` + `{"decision":"deny"}`) | **Direct + Mandatory Shim** (`claude/codex -> agy` wraps in `Shim A` with `EVENT="PreToolUse"`; `agy -> claude/codex` wraps in `Reverse Shim B`; rewrite `matcher` per Section 5.2). |
| **`PostToolUse`** | Supported (`matcher` regex; receives tool output) | Supported (`matcher` regex) | Supported (`matcher` regex; **no raw tool output in stdin**; `{}` or `{"overwriteResult":"..."}` only) | Port via `Shim A` (`EVENT="PostToolUse"`) / `Reverse Shim B`; emit `WARN_AGY_POST_TOOL_NO_STDOUT_PAYLOAD` when porting to `agy`. |
| **`Stop`** | Supported (`decision: "block"` or exit `2` forces continuation) | Supported | Supported (`decision: "continue"` forces continuation; check `continuationActive`) | Port across all 6 pairs via `Shim A` (`EVENT="Stop"`, `continuationActive` loop guard) / `Reverse Shim B`. |
| **`PermissionRequest`** | Supported (`matcher` regex) | Supported (`matcher` regex) | Unsupported | `claude <-> codex`: direct. `-> agy`: fold static rules into `--settings` `permissions` or `PreToolUse`; emit `WARN_HOOK_EVENT_UNSUPPORTED`. |
| **`PreInvocation` / `PreModelRequest`** | Unsupported | `PreModelRequest` | `PreInvocation` | `codex <-> agy`: map directly (`PreModelRequest <-> PreInvocation`). `-> claude`: degrade to `UserPromptSubmit` (`invocationNum == 0` equivalent) via `Reverse Shim B` + `WARN_HOOK_PER_CALL_DEGRADED_TO_TURN`. |
| **`PostInvocation` / `PostModelRequest`** | Unsupported | `PostModelRequest` | `PostInvocation` | `codex <-> agy`: map directly (`Shim A` `EVENT="PostInvocation"`). `-> claude`: skip + `WARN_HOOK_EVENT_UNSUPPORTED`. |
| **`SubagentStart` / `SubagentStop`** | Supported | Supported | Unsupported | `claude <-> codex`: direct. `-> agy`: skip + `WARN_HOOK_EVENT_UNSUPPORTED`. |
| **`PreCompact` / `PostCompact`** | `PreCompact` only | Both `PreCompact` & `PostCompact` | Unsupported | `claude <-> codex`: `PreCompact` direct; `PostCompact` skipped on `claude` (`WARN_HOOK_EVENT_UNSUPPORTED`). `-> agy`: skip + `WARN_HOOK_EVENT_UNSUPPORTED`. |
| **`SessionEnd`** | Supported (1.5s cap) | Supported | Unsupported | `claude <-> codex`: direct. `-> agy`: skip + `WARN_HOOK_EVENT_UNSUPPORTED`. |
| **`PostToolUseFailure`** | Supported | Unsupported (inside `PostToolUse`) | Unsupported (`PostToolUse` sets `"error"`!) | `claude -> agy`: map into `PostToolUse` via `Shim A` (`EVENT="PostToolUse"`, `ORIG_EVENT="PostToolUseFailure"`, gated on `bool(payload.get("error"))`). `claude -> codex`: skip + `WARN_HOOK_EVENT_UNSUPPORTED`. |
| **`Interrupt`** | Unsupported | Supported | Unsupported (`Stop` `terminationReason == "USER_CANCELED"`) | `codex -> agy`: map into `Stop` via `Shim A` (`EVENT="Stop"`, `ORIG_EVENT="Interrupt"`, gated on `terminationReason == "USER_CANCELED"`, always returning `{"decision":"allow"}`). `-> claude`: skip + `WARN_HOOK_EVENT_UNSUPPORTED`. |
| **`Notification` / `notify`** | `Notification` hook | User-only `notify = [...]` in `~/.codex/config.toml` | Unsupported | Skip across workspace ports (`WARN_HOOK_NOTIFICATION_SKIPPED`). |
| **`WorktreeCreate` / `WorktreeRemove`** | Supported | Unsupported | Unsupported | Skip + `WARN_HOOK_WORKTREE_LIFECYCLE_SKIPPED` (`port-session` manages target worktree directly). |

### 5.2 Deterministic Tool-Name `matcher` Regex Compiler (Shortened-MCP Aware)

Before writing target `hooks.json`, tokenize alternation branches in `matcher` and rewrite canonical tool names (using `mcp_server_map` from Section 4.4 whenever an MCP server name was shortened to `<= 14` chars for `agy`):

| Semantic Capability | `claude` Matcher Token | `codex` Matcher Token | `agy` Matcher Token (`<short_srv> = mcp_server_map.get(srv, srv)`) |
| :--- | :--- | :--- | :--- |
| **Shell Execution** | `Bash` | `shell_command\|exec_command\|local_shell` | `run_command` |
| **File Edit / Patch** | `Edit\|MultiEdit\|NotebookEdit` | `apply_patch` | `edit_file` |
| **File Creation / Write** | `Write` | `apply_patch` | `write_file` |
| **File Read / Search** | `Read\|Glob\|Grep` | `shell_command\|exec_command` | `read_file\|view_file\|grep_search\|find_by_name` |
| **Web Access** | `WebFetch\|WebSearch` | `web_search` | `search_web` |
| **MCP Tools** | `mcp__<orig_srv>__<tool>` (`mcp__.*`) | `mcp__<orig_srv>__<tool>` (`mcp__.*`) | `mcp_(?:(?:ps\|pv\|pu)-[0-9a-f]+_)?<short_srv>_<tool>` (`mcp_.*`) |
| **Catch-All** | `""` or `".*"` or `"*"` | `".*"` | `"*"` |

### 5.3 Behavior Shims (`claude`/`codex` $\leftrightarrow$ `agy`)

#### Critical Antigravity Confinement & Fail-Open Invariants
1. **Plugin Command Confinement & `variables` Isolation (`agy` v1.5.29):**
   - Ported hooks for `agy` live inside `<workdir>/.agents/plugins/ps-<hex>/hooks.json` (at **plugin root**, NEVER `hooks/hooks.json`, and NEVER inside `pv-<hex>` which carries `variables`!).
   - Because `agy` skips plugin hook commands that are not bare `PATH` binaries or `./` relative paths inside `<plugin-dir>`, every shim is materialized physically at `<workdir>/.agents/plugins/ps-<hex>/scripts/shim-<event>-<idx>.py` (`chmod 0700`, `#!/usr/bin/env python3`) and invoked as `"command": "./scripts/shim-<event>-<idx>.py"`.
   - Top-level `<plugin>/hooks.json` uses named hook group `{"ps-4f2a": {"enabled": true, ...}}` (never `{"hooks": {...}}`).
2. **Fail-Open & Payload Translation Requirements:**
   - `agy` fails open on any non-zero hook exit code (including exit `2`!), sets process `cwd` to `<plugin-dir>` instead of workspace `cwd`, uses camelCase protojson (`toolCall.name`, `toolCall.args.{CommandLine,Path,Content,Target,Replacement,Edits}`), and fails protojson deserialization on any unrecognized stdout key!

#### Reference Implementation: `Shim A` (`claude`/`codex` $\rightarrow$ `agy` Adapter — `.agents/plugins/ps-<hex>/scripts/shim-<event>-<idx>.py`)
Constants (`EVENT`, `ORIG_EVENT`, `TARGET_CMD` as `repr(raw_command_str)` with **no** pre-wrapped `/bin/sh -c`, `TIMEOUT_SEC`, `ON_FAILURE`, and `MCP_SERVER_REV` mapping `<short_srv> -> <orig_srv>`) are baked at generation time:

```python
#!/usr/bin/env python3
# Auto-generated by port-session (<port-id>): deterministic claude/codex -> agy hook shim
import json, os, re, subprocess, sys

EVENT = "PreToolUse"          # PreToolUse | PreInvocation | PostInvocation | PostToolUse | SessionStart | Stop
ORIG_EVENT = "PreToolUse"     # e.g. UserPromptSubmit, PostToolUseFailure, Interrupt
TARGET_CMD = "python3 ./scripts/guard.py"  # Raw command string (executed once via /bin/sh -c)
TIMEOUT_SEC = 30
ON_FAILURE = "continue"       # "block" if source Codex hook set onFailure="block", else "continue"
MCP_SERVER_REV = {}           # e.g. {"atlassia-9c1e": "atlassian-jira-enterprise"}

raw_in = sys.stdin.read()
try:
    payload = json.loads(raw_in) if raw_in.strip() else {}
except Exception:
    payload = {}

# 1. Event-specific firing guards (debounce & conditional sub-events)
if EVENT == "PreInvocation" and ORIG_EVENT == "UserPromptSubmit":
    if payload.get("invocationNum", 0) != 0:
        sys.stdout.write("{}\n")
        sys.exit(0)

if EVENT == "PostToolUse" and ORIG_EVENT == "PostToolUseFailure":
    if not payload.get("error"):
        sys.stdout.write("{}\n")
        sys.exit(0)

if EVENT == "Stop":
    if ORIG_EVENT == "Interrupt" and payload.get("terminationReason") != "USER_CANCELED":
        sys.stdout.write(json.dumps({"decision": "allow"}) + "\n")
        sys.exit(0)
    if ORIG_EVENT != "Interrupt" and payload.get("continuationActive") is True:
        sys.stdout.write(json.dumps({"decision": "allow"}) + "\n")
        sys.exit(0)

# 2. Synthesize dual-compatible stdin (complete tool names, MCP un-shortening, & Write/Edit/Bash args)
tc = payload.get("toolCall") or {}
agy_tool = tc.get("name") or ""
agy_args = tc.get("args") if isinstance(tc.get("args"), dict) else {}

TOOL_REV = {
    "run_command": "Bash",
    "edit_file": "Edit",
    "write_file": "Write",
    "read_file": "Read",
    "view_file": "Read",
    "grep_search": "Grep",
    "find_by_name": "Glob",
    "search_web": "WebSearch",
}
mapped_tool = TOOL_REV.get(agy_tool)
if not mapped_tool and agy_tool.startswith("mcp_"):
    m = re.match(r"^mcp_(?:(?:ps|pv|pu)-[0-9a-f]+_)?([^_]+)_(.+)$", agy_tool)
    if m:
        short_srv, t_name = m.group(1), m.group(2)
        orig_srv = MCP_SERVER_REV.get(short_srv, short_srv)
        mapped_tool = f"mcp__{orig_srv}__{t_name}"
mapped_tool = mapped_tool or agy_tool

claude_input = dict(agy_args)
if "CommandLine" in agy_args:
    claude_input.setdefault("command", agy_args["CommandLine"])
if "Path" in agy_args:
    claude_input.setdefault("file_path", agy_args["Path"])
if "Content" in agy_args:
    claude_input.setdefault("content", agy_args["Content"])
if "Target" in agy_args:
    claude_input.setdefault("old_string", agy_args["Target"])
if "Replacement" in agy_args:
    claude_input.setdefault("new_string", agy_args["Replacement"])
if isinstance(agy_args.get("Edits"), list):
    edits_list = [
        {"old_string": e.get("Target", ""), "new_string": e.get("Replacement", "")}
        for e in agy_args["Edits"] if isinstance(e, dict)
    ]
    claude_input.setdefault("edits", edits_list)
    claude_input.setdefault("old_string", "\n".join(e["old_string"] for e in edits_list))
    claude_input.setdefault("new_string", "\n".join(e["new_string"] for e in edits_list))

compat_stdin = {
    **payload,
    "session_id": payload.get("conversationId", ""),
    "transcript_path": payload.get("transcriptPath", ""),
    "hook_event_name": ORIG_EVENT,
    "tool_name": mapped_tool,
    "tool_input": claude_input,
    "tool_use_id": tc.get("id", ""),
    "prompt": payload.get("lastUserInput", ""),
}

ws_cwd = payload.get("cwd") or os.getcwd()
run_cwd = ws_cwd if os.path.isdir(ws_cwd) else os.getcwd()
env = {**os.environ, "CLAUDE_PROJECT_DIR": run_cwd}

try:
    proc = subprocess.run(
        ["/bin/sh", "-c", TARGET_CMD],
        input=json.dumps(compat_stdin),
        capture_output=True, text=True, cwd=run_cwd, env=env, timeout=TIMEOUT_SEC
    )
    rc, out, err = proc.returncode, proc.stdout.strip(), proc.stderr.strip()
except subprocess.TimeoutExpired:
    rc, out, err = 124, "", f"Hook timed out after {TIMEOUT_SEC}s"

# 3. Null-safe stdout parsing & strict protojson emission (ALWAYS exit 0!)
parsed = None
if out.startswith("{"):
    try:
        obj = json.loads(out)
        if isinstance(obj, dict):
            parsed = obj
    except Exception:
        parsed = None

hso = (parsed.get("hookSpecificOutput") or {}) if isinstance(parsed, dict) else {}
if not isinstance(hso, dict):
    hso = {}

if EVENT == "PreToolUse":
    if rc == 2 or (rc != 0 and ON_FAILURE == "block"):
        sys.stdout.write(json.dumps({"decision": "deny", "reason": err or out or f"Blocked by ported hook (exit {rc})"}) + "\n")
    elif rc == 0 and parsed is not None:
        dec = hso.get("permissionDecision") or parsed.get("decision") or "allow"
        if dec == "block":
            dec = "deny"
        if dec not in ("allow", "deny", "ask", "force_ask"):
            dec = "allow"
        res = {"decision": dec}
        reason = hso.get("permissionDecisionReason") or parsed.get("reason")
        if reason:
            res["reason"] = str(reason)
        upd = hso.get("updatedInput")
        if isinstance(upd, dict):
            ov = {}
            if "command" in upd and "CommandLine" in agy_args: ov["CommandLine"] = upd["command"]
            if "file_path" in upd and "Path" in agy_args: ov["Path"] = upd["file_path"]
            if "content" in upd and "Content" in agy_args: ov["Content"] = upd["content"]
            if "old_string" in upd and "Target" in agy_args: ov["Target"] = upd["old_string"]
            if "new_string" in upd and "Replacement" in agy_args: ov["Replacement"] = upd["new_string"]
            if ov:
                res["overwrite"] = ov
        sys.stdout.write(json.dumps(res) + "\n")
    else:
        sys.stdout.write("{}\n")
elif EVENT == "PostToolUse":
    if rc == 0 and parsed is not None and isinstance(parsed.get("overwriteResult"), str):
        sys.stdout.write(json.dumps({"overwriteResult": parsed["overwriteResult"]}) + "\n")
    else:
        sys.stdout.write("{}\n")
elif EVENT == "PreInvocation":
    if rc == 2 or (parsed is not None and parsed.get("decision") == "block") or (rc != 0 and ON_FAILURE == "block"):
        msg = (parsed.get("reason") if parsed else None) or err or out or "Prompt blocked by ported hook"
        sys.stdout.write(json.dumps({"injectSteps": [{"errorMessage": {"userMessage": str(msg)}}], "terminationBehavior": "terminate"}) + "\n")
    elif rc == 0:
        if parsed is not None and isinstance(parsed.get("injectSteps"), list):
            tb = parsed.get("terminationBehavior", "")
            sys.stdout.write(json.dumps({"injectSteps": parsed["injectSteps"], "terminationBehavior": tb if tb in ("", "terminate") else ""}) + "\n")
        else:
            ctx = hso.get("additionalContext") or (parsed.get("systemMessage") if parsed else None) or (out if (out and not out.startswith("{")) else "")
            if ctx:
                sys.stdout.write(json.dumps({"injectSteps": [{"systemMessage": {"systemMessage": str(ctx)}}], "terminationBehavior": ""}) + "\n")
            else:
                sys.stdout.write("{}\n")
    else:
        sys.stdout.write("{}\n")
elif EVENT == "PostInvocation":
    if rc == 0 and parsed is not None:
        steps = parsed.get("injectSteps") if isinstance(parsed.get("injectSteps"), list) else []
        tb = parsed.get("terminationBehavior", "")
        sys.stdout.write(json.dumps({"injectSteps": steps, "terminationBehavior": tb if tb in ("", "force_continue", "terminate") else ""}) + "\n")
    else:
        sys.stdout.write("{}\n")
elif EVENT == "SessionStart":
    if rc == 0:
        if parsed is not None and isinstance(parsed.get("injectSteps"), list):
            sys.stdout.write(json.dumps({"injectSteps": parsed["injectSteps"]}) + "\n")
        else:
            ctx = hso.get("additionalContext") or (parsed.get("systemMessage") if parsed else None) or (out if (out and not out.startswith("{")) else "")
            sys.stdout.write(json.dumps({"injectSteps": [{"systemMessage": {"systemMessage": str(ctx)}}]} if ctx else {}) + "\n")
    else:
        sys.stdout.write("{}\n")
elif EVENT == "Stop":
    if ORIG_EVENT == "Interrupt":
        sys.stdout.write(json.dumps({"decision": "allow"}) + "\n")
    elif rc == 2 or (parsed is not None and parsed.get("decision") in ("block", "continue")):
        reason = (parsed.get("reason") if parsed else None) or err or out or "Continuing per ported Stop hook"
        sys.stdout.write(json.dumps({"decision": "continue", "reason": str(reason)}) + "\n")
    else:
        sys.stdout.write(json.dumps({"decision": "allow"}) + "\n")
else:
    sys.stdout.write("{}\n")
sys.exit(0)
```

#### Reference Implementation: `Reverse Shim B` (`agy` $\rightarrow$ `claude` / `codex` Adapter)
Materialized at `<workdir>/.port_session/<port-id>/hooks/rev-shim-<event>-<idx>.py` (`0700`):
- **Safe `ORIG_HOOK_DIR_REL` CWD Resolution (Zero `FileNotFoundError`):** Records the repo-relative directory where the source `agy` `hooks.json` lived (e.g., `".agents"` or `".agents/plugins/team-kit"`). At runtime, resolves `candidate = os.path.join(ws_cwd, ORIG_HOOK_DIR_REL)` and uses `candidate` **only if `os.path.isdir(candidate)`**, falling back cleanly to `ws_cwd` when `.agents/` does not exist in the target worktree!
- **Full `stdin` & `stdout` Translation:**

```python
#!/usr/bin/env python3
# Auto-generated by port-session (<port-id>): deterministic agy -> claude/codex reverse hook shim
import json, os, subprocess, sys

TARGET_EVENT = "PreToolUse"       # PreToolUse | PostToolUse | UserPromptSubmit | SessionStart | Stop
ORIG_AGY_EVENT = "PreToolUse"     # PreToolUse | PostToolUse | PreInvocation | SessionStart | Stop
ORIG_HOOK_DIR_REL = ".agents"
TARGET_CMD = "./scripts/safety-check.sh"
TIMEOUT_SEC = 30

raw_in = sys.stdin.read()
try:
    payload = json.loads(raw_in) if raw_in.strip() else {}
except Exception:
    payload = {}

ws_cwd = payload.get("cwd") or os.getcwd()
cand_cwd = os.path.normpath(os.path.join(ws_cwd, ORIG_HOOK_DIR_REL)) if ORIG_HOOK_DIR_REL else ws_cwd
run_cwd = cand_cwd if os.path.isdir(cand_cwd) else (ws_cwd if os.path.isdir(ws_cwd) else os.getcwd())

t_name = payload.get("tool_name") or ""
t_in = payload.get("tool_input") if isinstance(payload.get("tool_input"), dict) else {}
TOOL_FWD = {
    "Bash": "run_command", "shell_command": "run_command", "exec_command": "run_command",
    "Edit": "edit_file", "MultiEdit": "edit_file", "apply_patch": "edit_file",
    "Write": "write_file", "Read": "read_file", "Grep": "grep_search", "Glob": "find_by_name",
    "WebSearch": "search_web", "WebFetch": "search_web",
}
agy_tool = TOOL_FWD.get(t_name, t_name.replace("mcp__", "mcp_").replace("__", "_") if t_name.startswith("mcp__") else t_name)
agy_args = dict(t_in)
if "command" in t_in: agy_args.setdefault("CommandLine", t_in["command"])
if "file_path" in t_in: agy_args.setdefault("Path", t_in["file_path"])
if "content" in t_in: agy_args.setdefault("Content", t_in["content"])
if "old_string" in t_in: agy_args.setdefault("Target", t_in["old_string"])
if "new_string" in t_in: agy_args.setdefault("Replacement", t_in["new_string"])

agy_stdin = {
    **payload,
    "conversationId": payload.get("session_id", ""),
    "workspacePaths": [ws_cwd],
    "transcriptPath": payload.get("transcript_path", ""),
    "hookEventName": ORIG_AGY_EVENT,
    "cwd": ws_cwd,
    "lastUserInput": payload.get("prompt", ""),
    "invocationNum": 0,
    "toolCall": {"id": payload.get("tool_use_id", ""), "name": agy_tool, "args": agy_args},
}

try:
    proc = subprocess.run(
        ["/bin/sh", "-c", TARGET_CMD],
        input=json.dumps(agy_stdin),
        capture_output=True, text=True, cwd=run_cwd, timeout=TIMEOUT_SEC
    )
    rc, out = proc.returncode, proc.stdout.strip()
except subprocess.TimeoutExpired:
    sys.exit(0)  # Matches agy fail-open semantics on hook timeout/crash

if rc != 0 or not out.startswith("{"):
    sys.exit(0)
try:
    res = json.loads(out)
except Exception:
    sys.exit(0)
if not isinstance(res, dict):
    sys.exit(0)

if TARGET_EVENT == "PreToolUse":
    dec = res.get("decision", "allow")
    reason = str(res.get("reason") or "Blocked by ported Antigravity hook")
    if dec == "deny":
        sys.stderr.write(reason + "\n")
        sys.exit(2)
    hso = {"hookEventName": "PreToolUse", "permissionDecision": "ask" if dec in ("ask", "force_ask") else "allow"}
    if res.get("reason"):
        hso["permissionDecisionReason"] = reason
    ov = res.get("overwrite")
    if isinstance(ov, dict):
        upd = dict(t_in)
        if "CommandLine" in ov: upd["command"] = ov["CommandLine"]
        if "Path" in ov: upd["file_path"] = ov["Path"]
        if "Content" in ov: upd["content"] = ov["Content"]
        if "Target" in ov: upd["old_string"] = ov["Target"]
        if "Replacement" in ov: upd["new_string"] = ov["Replacement"]
        hso["updatedInput"] = upd
    sys.stdout.write(json.dumps({"hookSpecificOutput": hso}) + "\n")
elif TARGET_EVENT in ("UserPromptSubmit", "SessionStart"):
    steps = res.get("injectSteps") if isinstance(res.get("injectSteps"), list) else []
    errs = [s["errorMessage"]["userMessage"] for s in steps if isinstance(s, dict) and isinstance(s.get("errorMessage"), dict) and s["errorMessage"].get("userMessage")]
    if res.get("terminationBehavior") == "terminate":
        sys.stderr.write(("\n".join(errs) or "Terminated by ported Antigravity hook") + "\n")
        sys.exit(2)
    msgs = [s["systemMessage"]["systemMessage"] for s in steps if isinstance(s, dict) and isinstance(s.get("systemMessage"), dict) and s["systemMessage"].get("systemMessage")]
    if msgs:
        sys.stdout.write(json.dumps({"hookSpecificOutput": {"hookEventName": TARGET_EVENT, "additionalContext": "\n".join(msgs)}}) + "\n")
elif TARGET_EVENT == "Stop":
    if res.get("decision") == "continue":
        sys.stderr.write(str(res.get("reason") or "Continue working per ported Stop hook") + "\n")
        sys.exit(2)
sys.exit(0)
```

### 5.4 Codex Two-Stage Trust Gate & Linked-Worktree `.codex/hooks.json` Workaround

Porting project-scoped hooks or MCP configs **into `codex` (`0.174.0`)** resolves three verified runtime traps deterministically:

1. **Trap 1 — Unmarked Repo Disables `.codex/`, and Interactive `codex` Rejects `--trust`:**
   - Absent `[projects."<realpath>"]` in `$CODEX_HOME/config.toml` disables 100% of `.codex/config.toml`, `.codex/hooks.json`, and `.codex/rules/`, while interactive `codex` / `codex resume` **rejects `--trust` with exit code `2`** (`--trust` is `exec`/`review`-only).
   - **Deterministic Rule:** Compute `roots = resolve_git_roots(workdir)` (Section 1.3.A: `wt_real = roots.worktree_root`, `main_real = roots.main_checkout_root`). Check `$CODEX_HOME/config.toml` via `tomlkit`. If untrusted, prompt interactively (`Grant Codex project trust to <wt_real>? [Y/n]`, pre-answered via `--trust-target` / `--no-trust-target`), back up `$CODEX_HOME/config.toml` to `rollback.json`, and insert `[projects."<wt_real>"] trust_level = "trusted"` (plus `[projects."<main_real>"]` when `wt_real != main_real`).
2. **Trap 2 — Linked Git Worktree `.codex/hooks.json` Blind Spot:**
   - Inside a linked Git worktree (`wt_real != main_real`), `codex` `0.174.0` ignores `<wt_real>/.codex/hooks.json` and `<wt_real>/.codex/config.toml` `[[hooks.*]]`, reading project hooks only from `<main_real>/.codex/hooks.json`!
   - **Deterministic Workaround (CWD-Gated User-Hook Shim):** Materialize hook scripts inside `<wt_real>/.port_session/<port-id>/hooks/` and register a `<2ms` **CWD-Gated Wrapper** in `$CODEX_HOME/hooks.json` (`0600`, tracked in `rollback.json` via unique path `~/.port_session/archives/<port-uuid>/codex-wt-gate-<idx>.py`):
     ```python
     cwd = os.path.realpath(json.loads(raw_stdin).get("cwd", ""))
     if cwd != WT_REAL and not cwd.startswith(WT_REAL + os.sep):
         sys.exit(0)
     ```
     `port-session rollback <port-id>` removes all entries referencing `~/.port_session/archives/<port-uuid>/` from `$CODEX_HOME/hooks.json`.
3. **Trap 3 — Gate 2 Per-Hook SHA-256 `trustStatus: "untrusted"`:**
   - Prompt user (`Enable N ported hooks for this Codex session via --dangerously-bypass-hook-trust? [y/N]` or `--enable-ported-hooks`) and emit `WARN_CODEX_HOOK_TRUST_EPHEMERAL` reminding the user to run `/hooks` in TUI to persist approval.

### 5.5 Non-Portable Hook Handler Types (`prompt`, `agent`, `http`, `mcp_tool`)

| Source Handler `type` | `claude` | `codex` | `agy` | Deterministic Degradation & Safety Policy |
| :--- | :--- | :--- | :--- | :--- |
| **`command`** | Native | Native (`timeoutSec`) | Native (`timeout`, `command` only) | Fully portable across all 6 pairs (with `Shim A` & `Reverse Shim B`). |
| **`http`** | Native (`url`, `headers`, `allowedEnvVars`) | Unsupported | Unsupported | **Auto-shim to `command`:** Generate local Python `urllib.request` command script forwarding stdin JSON to `url` with only `allowedEnvVars` expanded from `os.environ` (`WARN_HOOK_HTTP_SHIMMED_TO_COMMAND`). |
| **`mcp_tool`** | Plugin/MCP only | Native (`server`, `tool`, `input`) | Unsupported | Skip + emit `WARN_HOOK_MCP_TOOL_UNSUPPORTED` (require interactive confirmation or `--force-degraded-hooks` if `onFailure == "block"` on `PreToolUse`). |
| **`prompt` / `agent`** | Native | Native | Unsupported | `claude <-> codex`: port where schema matches, else skip. `-> agy`: skip + emit `WARN_HOOK_LLM_VALIDATOR_DROPPED` (require interactive confirmation or `--force-degraded-hooks` if guarding `Bash`/`Write`/`Edit` on `PreToolUse`). |

---

## 6. MCP Servers & Zero-Plaintext Secret Safety

### 6.1 Strict Scope Preservation Matrix (Zero Secret Promotion & 3-Plugin `agy` Partition)

> [!CAUTION]
> **Inviolable Security Invariant:** `port-session` **MUST NEVER** promote a `user`-scoped, `local`-scoped, or secret-bearing MCP server into a workspace/repository file (`.mcp.json`, `<repo>/.codex/config.toml`, or `<repo>/.agents/plugins/`).

| Source Scope | Source Location | Target = `claude` | Target = `codex` | Target = `agy` |
| :--- | :--- | :--- | :--- | :--- |
| **Workspace / Repo Shared** | `claude`: `<repo>/.mcp.json`<br>`codex`: `<repo>/.codex/config.toml` `[mcp_servers]`<br>`agy`: `<repo>/.agents/plugins/*/mcp_config.json` (or `mcp.json`) | `<workdir>/.mcp.json` (key-merged; **mandatory `"type"` on URL entries!**) | `<workdir>/.codex/config.toml` `[mcp_servers.<name>]` via `tomlkit` (+ project trust; falls back to `$CODEX_HOME/ps-<hex>.config.toml` if `--no-trust-target`) | **Without `"variables"`:** `<workdir>/.agents/plugins/ps-<hex>/mcp_config.json` (active on Turn 1!).<br>**With `"variables"`:** `<workdir>/.agents/plugins/pv-<hex>/mcp_config.json` (isolated so `ps-<hex>` hooks/`stdio` MCPs stay active!). |
| **Machine-Local Per-Project** *(+ secret-demoted repo MCPs)* | `claude`: `~/.claude.json` `projects[absPath].mcpServers` | `~/.claude.json` `projects[realpath(workdir)].mcpServers` **OR** `0600` `--mcp-config ~/.port_session/archives/<port-uuid>/ephemeral-mcp.json` | Outside-repo `0600` `$CODEX_HOME/ps-<hex>.config.toml` `[mcp_servers.<name>]` via `codex -p ps-<hex>` | Outside-repo `0700` `~/.gemini/config/plugins/pu-<hex>/mcp_config.json` (`0600` file, `"name": "pu-<hex>"` — **never collides with `ps-<hex>`!** Auto-removed on `agy` exit unless `--persist-user-mcp`) |
| **Global User Scope** *(Opt-in `--include-user-mcp` only)* | `claude`: `~/.claude.json` top-level `mcpServers`<br>`codex`: `$CODEX_HOME/config.toml` `[mcp_servers]`<br>`agy`: `~/.gemini/config/mcp_config.json` | Ephemeral `0600` `--mcp-config` file (default) or `~/.claude.json` top-level `mcpServers` (`--persist-user-mcp`) | Outside-repo `0600` `$CODEX_HOME/ps-<hex>.config.toml` (`-p ps-<hex>`) or `$CODEX_HOME/config.toml` (`--persist-user-mcp`) | `~/.gemini/config/plugins/pu-<hex>/mcp_config.json` (`0600`, auto-removed on `agy` exit unless `--persist-user-mcp`) |

### 6.2 Environment Variable Indirection, `${VAR:-default}` Shell Wrapping, & Secret Hygiene

1. **Zero Port-Time Env Dereferencing:** `port-session` parses raw JSON/TOML ASTs and **NEVER** calls `os.environ.get(VAR)` to inline secret values onto disk.
2. **Exact Env-Var, `${VAR:-default}`, & Auth Header Compiler:**
   - **Pure Stdio Passthrough (`"FOO": "${FOO}"` / `env_vars = ["FOO"]`):**
     - `-> codex`: Emit `env_vars = ["FOO"]` (never `FOO = "${FOO}"` in `[mcp_servers.x.env]`).
     - `-> agy`: **Omit `"FOO"` from `env` completely** so the stdio subprocess inherits `FOO` directly from the host shell environment with zero `"variables"` gating!
     - `-> claude`: Emit `"env": {"FOO": "${FOO}"}`.
   - **Parameterized / Defaulted Interpolation (`${VAR}` or `${VAR:-default}` in `claude` `command`, `args`, `url`, or composite `env` values):**
     - Neither Codex `config.toml` nor Antigravity `mcp_config.json` (except `${PLUGIN_ROOT}` and `${PLUGIN_DATA}`) expands `${VAR}` or `${VAR:-default}` inside `command`, `args`, `url`, or composite `env` values (e.g., `"args": ["-y", "srv", "${WORKSPACE_DIR:-.}"]` or `"env": {"LOG": "${LOG:-info}"}`).
     - **Deterministic Runtime Shell Wrapper (`claude -> codex` / `agy`):** Whenever a non-`${PLUGIN_ROOT}`/`${PLUGIN_DATA}` `${VAR...}` expression appears in stdio `command`, `args`, or composite `env`, wrap the server in `/bin/sh -c` so the child shell expands defaults at runtime with zero port-time secret exposure:
       ```json
       {
         "command": "/bin/sh",
         "args": [
           "-c",
           "export LOG=\"${LOG:-info}\"; exec npx -y srv \"${WORKSPACE_DIR:-.}\""
         ]
       }
       ```
       If `${VAR...}` appears inside `url`, wrap via `/bin/sh -c 'exec npx -y mcp-remote "${MCP_URL:-https://...}"'`. Emit `WARN_MCP_SHELL_ENV_EXPANSION_WRAPPED`.
   - **HTTP Bearer Tokens & Secret Headers:**
     - `codex` `bearer_token_env_var = "MCP_TOKEN"` $\rightarrow$
       - `claude`: `"headers": {"Authorization": "Bearer ${MCP_TOKEN}"}`
       - `agy`:
         - For `pu-<hex>` (or workspace MCPs when `--mcp-http-bridge` is set): wrap via `/bin/sh -c 'exec npx -y mcp-remote "$0" --header "Authorization: Bearer ${MCP_TOKEN}"' <url>` so `$MCP_TOKEN` is inherited immediately with zero UI setup!
         - For workspace MCPs when `--mcp-http-bridge` is false: emit into **isolated companion plugin `pv-<hex>`** with `"headers": {"Authorization": "Bearer ${MCP_TOKEN}"}` + `"variables": [{"name": "MCP_TOKEN", "title": "MCP_TOKEN", "description": "Bearer token"}]` + `WARN_AGY_MCP_VAR_SETUP_REQUIRED` (`customization://pv-<hex>`), keeping `ps-<hex>` (`hooks.json` + `stdio` MCPs) **100% active**!
     - `claude` / `agy` `"headers": {"Authorization": "Bearer ${MCP_TOKEN}", "X-Key": "${KEY}"}` $\rightarrow$
       - `codex`: Map `"Bearer ${VAR}"` $\rightarrow$ `bearer_token_env_var = "VAR"`; map single-var `"H": "${VAR}"` $\rightarrow$ `env_http_headers = { "H" = "VAR" }` (for `${VAR:-default}` in headers, wrap via `/bin/sh` + `mcp-remote` + `WARN_MCP_SHELL_ENV_EXPANSION_WRAPPED`).
3. **Plaintext Secret Detection in Workspace Configs:**
   - Scan workspace-scoped source MCP `env` and `headers` values for literal secrets (un-parameterized `Bearer <token>`, `sk-...`, `ghp_...`, `xoxb-...`, `AIza...`, Shannon entropy $> 4.2$ on $>20$-char tokens).
   - If detected: **refuse to write into `<workdir>/`**, demote that server to the **Machine-Local Per-Project (`0600` outside-repo: `pu-<hex>` / `ps-<hex>.config.toml` / `--mcp-config`)** tier, and emit `WARN_MCP_SECRET_DEMOTED_TO_LOCAL_SCOPE`.
4. **Canonical `cwd` & `${CLAUDE_PLUGIN_ROOT}` Resolution:**
   - Resolve relative `cwd`, `~`, and `${workspaceFolder}` to `realpath` when targeting `agy` (`mcp_config.json` `cwd` gets zero variable expansion and resolves relative to `<plugin-dir>`).
   - Rewrite `${CLAUDE_PLUGIN_ROOT}` $\leftrightarrow$ `${PLUGIN_ROOT}` in plugin `command`/`args`.

### 6.3 Transport Compatibility & Mandatory Schema Guards

| Source Transport | `claude` (`.mcp.json`) | `codex` (`config.toml`) | `agy` (`mcp_config.json`) |
| :--- | :--- | :--- | :--- |
| **`stdio`** (`command` + `args`) | `"type": "stdio"` (emit explicitly) | `command = "..."`, `args = [...]` | `"command": "..."`, `"args": [...]` (**strip `"type"`, `"timeout"`, `"trust"`, `"alwaysAllow"`!**) |
| **Streamable HTTP** (`/mcp`) | **`"type": "http"` MANDATORY!** (Omitting `"type"` on `"url"` silently drops server!) | `url = "https://..."` | `"url": "https://..."` (**strip `"type"`!**) |
| **Legacy HTTP+SSE** (`"type": "sse"` or URL ending `/sse`) | `"type": "sse"`, `"url": "..."` (natively supported!) | **Not supported natively** $\rightarrow$ `command = "npx"`, `args = ["-y", "mcp-remote", "<sse-url>"]` (`WARN_MCP_SSE_BRIDGED_VIA_MCP_REMOTE`) | **Not supported natively** $\rightarrow$ `"command": "npx"`, `"args": ["-y", "mcp-remote", "<sse-url>"]` (`WARN_MCP_SSE_BRIDGED_VIA_MCP_REMOTE`) |
| **WebSocket** (`"type": "ws"` / `wss://`) | `"type": "ws"`, `"url": "wss://..."` | Unsupported $\rightarrow$ skip + `WARN_MCP_WS_UNSUPPORTED` | Unsupported $\rightarrow$ skip + `WARN_MCP_WS_UNSUPPORTED` |

---

## 7. Permissions, OS Sandbox, Additional Directories, & Model/Effort Mapping

### 7.1 The Non-Escalation Permission & Sandbox Lattice

> [!IMPORTANT]
> **Critical `agy` v1.5.16+ Default Mode Trap & `claude` Tier-3 Sandbox Requirement:**
> 1. Omitting `--mode` on `agy` starts in **`auto` mode**! Restrictive source sessions **MUST** explicitly pass `--mode plan`, `--settings '{"agentMode":""}'`, or `--mode accept-edits`!
> 2. On `claude`, `--permission-mode auto` enables classifier auto-approval **without** OS sandboxing unless `"sandbox": {"enabled": true}` is also passed via `--settings` (and `dontAsk` auto-denies unlisted tools rather than sandboxing).

`port-session` maps every source session onto a 5-tier security lattice and enforces `target_tier <= source_tier` unless explicitly overridden:

| Security Tier | Claude Code (`claude` v2.1.x) | OpenAI Codex (`codex` v0.174.0) | Google Antigravity (`agy` v1.5.29) | Cross-Vendor Mapping Rule |
| :--- | :--- | :--- | :--- | :--- |
| **Tier 0: Read-Only / Plan** | `--permission-mode plan` | `-s read-only -a on-request` | `--mode plan --sandbox` | **Exact 3-way bijection.** Zero file writes or unapproved mutations allowed. |
| **Tier 1: Prompt Before Edits & Commands** | `--permission-mode default` (or `dontAsk` mapped conservatively to `default` interactively) | `-s workspace-write -a on-request` *(emit `WARN_CODEX_WORKSPACE_WRITE_ALLOWS_EDITS`; offer `-s read-only`)* | **`--settings '{"agentMode":""}' --sandbox`** *(Forces classic prompt-before-edit `Default` mode instead of `agy`'s `auto` default!)* | Preserves interactive confirmation before mutating workspace files in `claude` and `agy`. |
| **Tier 2: Auto-Edit Workspace, Prompt Commands** | `--permission-mode acceptEdits` | `-s workspace-write -a on-request` | `--mode accept-edits --sandbox` | **Exact 3-way bijection.** Workspace edits auto-approved; shell commands gated/sandboxed. |
| **Tier 3: Autonomous OS-Sandboxed** | **`--permission-mode auto --settings <0600-json>`** *(with `{"sandbox":{"enabled":true,"autoAllowBashIfSandboxed":true}}`!)* | `--approve-for-me` (`-s workspace-write` + Guardian) or `-s workspace-write -a never` | `--mode auto --sandbox` | Autonomous execution **strictly confined within OS terminal sandbox** on all 3 harnesses! |
| **Tier 4: Unrestricted Host Bypass (DANGEROUS)** | `--dangerously-skip-permissions` (`bypassPermissions`) | `--dangerously-bypass-approvals-and-sandbox` (`-s danger-full-access -a never`) | `--dangerously-skip-permissions` (without `--sandbox`) | **NEVER AUTO-MAPPED!** Automatically **clamped down to Tier 3** (`WARN_DANGEROUS_PERMISSIONS_CLAMPED`) unless `--allow-dangerous-permissions` + interactive confirmation! |

### 7.2 Granular `allow` / `ask` / `deny` Rule Compiler (Double-Slash & Trust Safe)

Evaluation priority **`deny > ask > allow`** MUST be preserved across all translations:

1. **`claude` (`permissions.{allow,ask,deny}`) $\leftrightarrow$ `agy` (`0600` `--settings` JSON `permissions.{allow,ask,deny}`):**
   - **Commands:** `Bash(git status *)` $\leftrightarrow$ `command(git status)` or `command(regex:^git status( .*)?$)` for internal wildcards.
   - **Paths (`claude -> agy`):** Resolve `./rel` against `<workdir_realpath>`, `~/` against `$HOME`, and Claude **`//abs/path`** (double leading slash = filesystem root!) to `/abs/path` (`Read(...)` $\rightarrow$ `read_file(/abs/path)`, `Edit(...)`/`Write(...)` $\rightarrow$ `write_file(/abs/path)`). Note that Claude single-slash `/sub/path` resolves to `<workdir_realpath>/sub/path`!
   - **Paths (`agy -> claude` — Mandatory Double-Slash `//` Anchor!):**
     - In Claude Code, `/Users/alice/.ssh` (single slash) is anchored **relative to the project root** (`<workdir>/Users/alice/.ssh`) and **FAILS OPEN** on `/Users/alice/.ssh`!
     - Given `agy` `read_file(P)` or `write_file(P)`:
       - If `realpath(P)` is inside `<workdir_realpath>`: emit `./<relpath>` (and `./<relpath>/**` if directory/non-glob prefix).
       - If `P` is **outside** `<workdir_realpath>`: emit **`//<abs_path.lstrip('/')>`** AND **`//<abs_path.lstrip('/')>/**`** (unless ending in `*`) so absolute paths are strictly anchored at filesystem root `/`.
       - Map `agy` `write_file(P)` to **BOTH** `Edit(<anchored>)` **AND** `Write(<anchored>)` (plus `NotebookEdit(<anchored>)` on `deny`)!
   - **Web & Shortened MCP Permissions:**
     - `WebFetch(domain:docs.python.org)` $\leftrightarrow$ `read_url(docs.python.org)`.
     - Using `mcp_server_map` (Section 4.4): `mcp__<orig_srv>__<tool>` $\rightarrow$ emit **both** `mcp(<short_srv>/<tool>)` **and** `mcp(<plugin_id>_<short_srv>/<tool>)` in `agy` `--settings` `permissions` so both unprefixed and `<plugin>_<server>` evaluators match (`mcp__<orig_srv>` $\rightarrow$ `mcp(<short_srv>/*)` + `mcp(<plugin_id>_<short_srv>/*)`).
   - Delivered to `agy` via `--settings ~/.port_session/archives/<port-uuid>/agy-settings.json` (`0600`), never mutating `~/.gemini/antigravity-cli/settings.json`.
2. **`claude` / `agy` Granular Rules $\rightarrow$ `codex` (Zero Untrusted Escalation & Exact Starlark `.rules` Grammar):**
   - **Strict Scope & Trust Guard (`NEVER` Escalate Untrusted Repo `allow` to `$CODEX_HOME/rules/`!):**
     - If `<workdir>` is **trusted** (`trust_level = "trusted"`): compile workspace `deny` (`"forbidden"`), `ask` (`"prompt"`), and simple prefix `allow` (`"allow"`) command rules into `<workdir>/.codex/rules/ps-<hex>.rules` (git-excluded unless `--commit-env`).
     - If `<workdir>` is **untrusted** (`--no-trust-target`): **NEVER** write workspace `allow` rules to `$CODEX_HOME/rules/` (skip workspace `allow` rules and emit `WARN_CODEX_UNTRUSTED_ALLOW_SKIPPED`!). User-global `deny`/`ask` rules (if opted in) stay user-scoped.
   - **Exact Codex Execpolicy Starlark Grammar (`<workdir>/.codex/rules/ps-<hex>.rules`):**
     ```python
     # Auto-generated by port-session (ps-4f2a) — Codex Starlark execpolicy
     prefix_rule(
         pattern = ["rm", "-rf"],
         decision = "forbidden",   # "forbidden" (deny) | "prompt" (ask) | "allow" (allow)
     )
     prefix_rule(
         pattern = ["git", "push"],
         decision = "prompt",
     )
     ```
     For regex/complex `deny` command patterns not expressible as token prefixes, also generate a fail-closed `PreToolUse` (`matcher: "^(shell_command|exec_command|local_shell)$"`) command guard (`WARN_CODEX_DENY_ENFORCED_VIA_HOOK`).
   - **Workspace File Read Denies (`Read(./.env)` / `read_file(...)`):** Because Codex's OS `workspace-write`/`read-only` sandboxes permit reading in-workspace files like `.env`, emit `WARN_CODEX_FILE_READ_DENY_GAP` and attach a best-effort `PreToolUse` shell-inspection guard blocking reads of denied paths when hooks are enabled.
   - **Network Access:** Merge `network_access = false` via Section 2.2.D (`ps-<hex>.config.toml` + Layer-1 `-c` if shadowed) when source ran with `--sandbox` or restricted network domains.

### 7.3 Additional Workspace Directories (`--add-dir`)

- **Sources:** `claude` `--add-dir` + `settings{.local,}.json` `permissions.additionalDirectories`; `codex` `[sandbox_workspace_write] writable_roots` + `--add-dir`; `agy` `--add-dir`.
- **Target Translation:** Canonicalize via `realpath` (skipping missing directories with `WARN_ADD_DIR_MISSING`):
  - `-> claude`: repeatable `--add-dir <realpath>` + `.claude/settings.local.json` `permissions.additionalDirectories` (git-excluded if created).
  - `-> codex`: repeatable `--add-dir <realpath>` + merged `writable_roots` via Section 2.2.D (`$CODEX_HOME/ps-<hex>.config.toml` + Layer-1 `-c` if Layer 2 sets `writable_roots`).
  - `-> agy`: repeatable `--add-dir <realpath>` on `agy -i`.

### 7.4 Deterministic Model Tier & Reasoning Effort Mapping

| Capability Tier | `claude` Models / Aliases | `codex` Models | `agy` Models / Subagent Tiers | Default Port Policy (When `--target-model` Omitted) |
| :--- | :--- | :--- | :--- | :--- |
| **Frontier / Deep Reasoning** | `opus`, `opusplan`, `claude-opus-4-*` | `gpt-5.4`, `o3` | `pro` / user's configured Pro model | Omit `--model` if target default is already Frontier/Balanced, or map `claude`: `--model opus`, `codex`: `-m gpt-5.4`, `agy`: omit CLI `--model` (respects user `settings.json` provider/quota) and emit `INFO_MODEL_TIER_MAPPED`. |
| **Balanced Coding (Default)** | `sonnet`, `claude-sonnet-4-*` | `gpt-5.4` / default | `gemini-4-carbon-medium` / `flash` / default | Defer to target CLI's configured default (`settings.json` / `config.toml`) and emit `INFO_MODEL_TIER_MAPPED`. |
| **Fast / Lightweight** | `haiku`, `claude-haiku-4-*` | `gpt-5.4-mini` / `codex-mini` | `flash_lite` / `flash` | Map `claude`: `--model haiku`; for `codex`/`agy`, defer to default with `--effort low` (`INFO_MODEL_TIER_MAPPED`). |

#### Exact Reasoning Effort Bijection (`--target-effort` Override Supported)

| Source Effort | $\rightarrow$ `claude --effort` | $\rightarrow$ `codex -c model_reasoning_effort=...` | $\rightarrow$ `agy --effort` |
| :--- | :--- | :--- | :--- |
| `none` (`agy`) / `minimal` (`codex`) | `low` (`WARN_EFFORT_ROUNDED_UP`) | `minimal` | `none` |
| `low` | `low` | `low` | `low` |
| `medium` *(unspecified default)* | `medium` | `medium` | `medium` |
| `high` | `high` | `high` | `high` |
| `xhigh` (`codex` / `agy`) | `max` | `xhigh` | `xhigh` |
| `max` (`claude` / `agy`) | `max` | `xhigh` | `max` |

---

## 8. CLI Flags, Interactive Prompts, & Warning Catalog

### 8.1 Environment & Memory CLI Flags (`port-session`)

| Flag | Default | Deterministic Behavior |
| :--- | :--- | :--- |
| `--no-env` | `false` | Skips rules, skills, subagents, plugins, hooks, and MCP porting (ports transcript/capsule + git state + safe permission clamp only). |
| `--commit-env` | `false` | Materializes workspace customizations without adding them to `# BEGIN PORT-SESSION-EXCLUDE:<port-id>` in `$GIT_COMMON_DIR/info/exclude` (`/.port_session/` remains excluded). |
| `--include-global-memory[=ephemeral\|fenced]` | Off (`false`) | Opts in to `~/.claude/CLAUDE.md`, `~/.claude/agent-memory/`, `~/.gemini/GEMINI.md`, `~/.codex/AGENTS.md`, and `$CODEX_HOME/memories_v2/memory_summary.md`. Defaults to `ephemeral` (staged strictly outside `<workdir>`!). |
| `--persist-global-memory` | `false` | Requires `--include-global-memory=fenced` + confirmation; appends fenced block into target `~/.*` global memory file. |
| `--include-global-skills` | `false` | Ports vendor-private global skills/commands (`~/.claude/{skills,commands}/`, `$CODEX_HOME/{skills,prompts}/`, `~/.gemini/config/skills/`) into user-scope target skill dirs. |
| `--import-user-plugins` | `false` | Runs `agy plugin import claude` for enabled user-scope `~/.claude/plugins/` when targeting `agy`. |
| `--include-user-mcp` | `false` | Includes global user-scoped MCP servers in outside-repo `0600` config (`--mcp-config`, `$CODEX_HOME/ps-<hex>.config.toml`, `~/.gemini/config/plugins/pu-<hex>/`). |
| `--persist-user-mcp` | `false` | Keeps `~/.gemini/config/plugins/pu-<hex>/` after `agy` exits (or merges into `~/.claude.json` / `$CODEX_HOME/config.toml`). |
| `--mcp-http-bridge` | `false` | Wraps workspace `${ENV_VAR}` HTTP MCP servers via `/bin/sh` + `npx -y mcp-remote` on `agy` so they live in active `ps-<hex>` instead of `variables`-disabled `pv-<hex>`. |
| `--trust-target` / `--no-trust-target` | Interactive prompt | Pre-answers Codex `[projects."<realpath>"] trust_level = "trusted"` prompt. |
| `--enable-ported-hooks` | Interactive prompt | Passes `--dangerously-bypass-hook-trust` on the launched `codex` session after user opt-in. |
| `--force-degraded-hooks` | `false` | Proceeds without interactive block when non-portable `PreToolUse` `prompt`/`agent`/`mcp_tool` guards must be dropped. |
| `--allow-dangerous-permissions` | `false` | Preserves Tier 4 (`--dangerously-skip-permissions` / `danger-full-access`) instead of clamping to Tier 3 (`auto` + OS sandbox). |
| `--target-model <id>` | Auto (tier/default) | Explicit model identifier passed to target CLI (`--model` / `-m`). |
| `--target-effort <lvl>` | Mapped from source | Explicit reasoning effort override passed to target CLI. |
| `port-session rollback <port-id>` | Subcommand | Reverses all workspace, `$GIT_COMMON_DIR/info/exclude`, `pu-<hex>`, `ps-<hex>.config.toml`, and user-config mutations in `rollback.json` (`--force`, `--restore-snapshot`). |

### 8.2 Complete Deterministic Audit Warning, Info, & Error Code Catalog (`manifest.json`)

| Code | Severity | Emitted When |
| :--- | :--- | :--- |
| `INFO_MODEL_TIER_MAPPED` | Info | Source model mapped semantically to target capability tier or target user default (`--target-model` omitted). |
| `WARN_EXTERNAL_IMPORT_MATERIALIZED` | Warning | Out-of-repo `@../` or `@~/` rule import copied into `.port_session/<port-id>/inlined/` to avoid Claude approval block / `agy` confinement skip. |
| `WARN_RULE_IMPORT_CYCLE_BROKEN` | Warning | Circular `@path` include chain detected and broken at hop $\le 4$. |
| `WARN_AGY_RULE_SPLIT_24KB` | Warning | Rule exceeded `agy`'s 24,000-byte per-file cap after `@` expansion and was split across `part01..N.md`. |
| `WARN_RULE_MODEL_DECISION_TO_SKILL` | Warning | `agy` `trigger: model_decision` rule compiled into a Claude progressive-disclosure `SKILL.md`. |
| `WARN_CODEX_GLOB_RULES_INDEXED` | Warning | Path-scoped `.claude/rules/` or `.agents/rules/` (`trigger: glob`) converted into a Codex Conditional Rule Routing Index. |
| `WARN_CODEX_EMPTY_OVERRIDE_MUTES_AGENTS_MD` | Warning | Target directory has a 0-byte/whitespace `AGENTS.override.md` muting `AGENTS.md`; instructions routed via merged `developer_instructions`. |
| `WARN_CODEX_OVERRIDE_SHADOWS_AGENTS_MD` | Warning | Non-empty `AGENTS.override.md` shadows `AGENTS.md` in target directory. |
| `WARN_CODEX_OVERRIDE_APPLIED` | Warning | Source non-empty `AGENTS.override.md` ported to `CLAUDE.local.md` while suppressing shadowed `AGENTS.md` (`codex -> claude`). |
| `WARN_AGY_BOTH_AGENTS_AND_OVERRIDE_ACTIVE` | Warning | Both `AGENTS.md` and ported `AGENTS.override.md` are active in `agy` (`codex -> agy`); precedence header injected. |
| `WARN_CODEX_DOC_CAP_RAISED` | Warning | Combined project instructions exceeded 32,768 bytes (`project_doc_max_bytes` raised via merged config to prevent silent tail-truncation). |
| `WARN_MEMORY_INDEX_PAGINATED` | Warning | Rewritten `MEMORY.md` exceeded `23,500` UTF-8 bytes and was byte-paginated at `<= 22,000` bytes into `.port_session/<port-id>/memory/overflow-index.md`. |
| `WARN_CLAUDE_MEMORY_MD_AT_CAPACITY` | Warning | Target `MEMORY.md` exceeded 187 lines or 23,800 bytes; inline `<= 4 KB` summary written to `.claude/rules/ps-<hex>-memory-pointer.md` (zero external `@~/` import). |
| `ERR_SKILL_EXTERNAL_SYMLINK_BLOCKED` | Error (Item Skipped) | Symlink inside source skill directory resolved outside workspace/skill root; refused for security & `agy` confinement compliance. |
| `WARN_SKILL_FRONTMATTER_STRIPPED` | Warning | Vendor-specific `SKILL.md` frontmatter keys (`context: fork`, `allowed-tools`, `argument-hint`) stripped for target compatibility. |
| `WARN_SKILL_DYNAMIC_SHELL_REWRITTEN` | Warning | Claude `` !`cmd` `` dynamic prompt shell execution rewritten to explicit step instructions. |
| `WARN_AGY_SKILL_BODY_PAGINATED` | Warning | `SKILL.md` > 23,500 UTF-8 bytes split into `references/extended-instructions.md` for `agy`. |
| `WARN_SUBAGENT_CONVERTED_TO_SKILL` | Warning | Custom subagent `.md` compiled into `.agents/skills/agent-<name>/SKILL.md` for Codex. |
| `WARN_AGY_MCP_SERVER_SHORTENED` | Warning | MCP server key shortened to $\le 14$ chars (`mcp_server_map`) so `mcp_<plugin>_<server>_<tool>` stays $\le 64$ chars in `agy` (leaving 36–37+ chars for `<tool>`). |
| `WARN_AGY_MCP_VAR_SETUP_REQUIRED` | Action Required | Workspace HTTP MCP server with `${ENV_VAR}` header isolated into `.agents/plugins/pv-<hex>/` (starts disabled until filled in `customization://pv-<hex>`, leaving `ps-<hex>` active). |
| `WARN_MCP_SHELL_ENV_EXPANSION_WRAPPED` | Warning | MCP server with `${VAR}` / `${VAR:-default}` in `command`/`args`/`url`/composite `env` wrapped in `/bin/sh -c` for runtime shell expansion on `codex` / `agy`. |
| `WARN_MCP_SECRET_DEMOTED_TO_LOCAL_SCOPE` | Security Warning | Literal high-entropy secret detected in workspace MCP config; server demoted to outside-repo `0600` local tier (`pu-<hex>` / `ps-<hex>.config.toml` / `--mcp-config`). |
| `WARN_MCP_SSE_BRIDGED_VIA_MCP_REMOTE` | Warning | Legacy HTTP+SSE MCP server wrapped via `npx -y mcp-remote <url>` for `agy` or `codex`. |
| `WARN_MCP_WS_UNSUPPORTED` | Warning | WebSocket (`ws://`/`wss://`) MCP server skipped on `codex` / `agy`. |
| `WARN_AGY_POST_TOOL_NO_STDOUT_PAYLOAD` | Warning | `PostToolUse` hook ported to `agy`, where `stdin` omits raw tool stdout (only `toolCall` + `error` provided). |
| `WARN_HOOK_PER_CALL_DEGRADED_TO_TURN` | Warning | Per-model-call `PreInvocation` / `PreModelRequest` hook mapped to per-turn `UserPromptSubmit` on `claude`. |
| `WARN_CODEX_HOOK_TRUST_EPHEMERAL` | Warning | `--dangerously-bypass-hook-trust` applies only to the launched `codex` process; run `/hooks` in TUI to persist approval. |
| `WARN_HOOK_HTTP_SHIMMED_TO_COMMAND` | Warning | Claude `type: "http"` hook wrapped as local Python `urllib.request` command hook. |
| `WARN_HOOK_LLM_VALIDATOR_DROPPED` | Security Warning | Non-portable `type: "prompt" \| "agent"` hook dropped on target. |
| `WARN_HOOK_MCP_TOOL_UNSUPPORTED` | Security Warning | Codex `type: "mcp_tool"` hook dropped on target. |
| `WARN_HOOK_EVENT_UNSUPPORTED` | Warning | Vendor-specific lifecycle event has no target equivalent and was skipped. |
| `WARN_HOOK_NOTIFICATION_SKIPPED` | Warning | Machine-personal `Notification` / `notify` desktop alert hook skipped during workspace port. |
| `WARN_HOOK_WORKTREE_LIFECYCLE_SKIPPED` | Warning | `WorktreeCreate` / `WorktreeRemove` hook skipped (`port-session` manages target worktree directly). |
| `WARN_DANGEROUS_PERMISSIONS_CLAMPED` | Security Notice | Source Tier 4 unrestricted mode clamped to Tier 3 (`auto` + OS sandbox) because `--allow-dangerous-permissions` was not set. |
| `WARN_CODEX_WORKSPACE_WRITE_ALLOWS_EDITS` | Security Notice | Source Tier 1 (`default` prompt-on-edit) mapped to Codex `-s workspace-write -a on-request`, which permits in-workspace edits without per-edit confirmation. |
| `WARN_CODEX_UNTRUSTED_ALLOW_SKIPPED` | Security Notice | Workspace `allow` command rules skipped because target repo was left untrusted (`--no-trust-target`), preventing escalation to `$CODEX_HOME/rules/`. |
| `WARN_CODEX_DENY_ENFORCED_VIA_HOOK` | Warning | Regex/complex command `deny` rule enforced via fail-closed `PreToolUse` command guard alongside Starlark `prefix_rule`. |
| `WARN_CODEX_FILE_READ_DENY_GAP` | Security Warning | Source `Read(...)` / `read_file(...)` deny rule cannot be enforced by Codex's OS `workspace-write` sandbox alone; best-effort `PreToolUse` shell guard attached. |
| `WARN_ADD_DIR_MISSING` | Warning | Source `--add-dir` / `additionalDirectories` / `writable_roots` path did not exist on disk and was skipped. |
| `WARN_EFFORT_ROUNDED_UP` | Info / Warning | Source `none` (`agy`) or `minimal` (`codex`) effort mapped to `low` (lowest supported `--effort` value in `claude`). |
| `ERR_ROLLBACK_MODIFIED_BY_USER` | Error (File Preserved) | `port-session rollback` skipped deleting a `created` file because its SHA-256 changed after porting (re-run with `--force` to delete). |
