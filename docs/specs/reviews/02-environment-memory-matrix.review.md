# Adversarial Pair Review: `02-environment-memory-matrix.md` (`SPEC-02`)

**Deliverable Reviewed:** `/Users/gonzalo.raposo/contribution/port_session/docs/specs/02-environment-memory-matrix.md`  
**Cross-Referenced Ground Truth:**
- `/Users/gonzalo.raposo/contribution/port_session/docs/research/01-antigravity-agy.md` + live `agy` `1.5.29` (`agy --help`, `agy plugin validate --strict --json`)
- `/Users/gonzalo.raposo/contribution/port_session/docs/research/02-claude-code.md` + official `code.claude.com` CLI & permission spec (`v2.1.x`)
- `/Users/gonzalo.raposo/contribution/port_session/docs/research/03-openai-codex.md` + live `codex-cli` `0.174.0` (`codex --help`, `codex resume --help`, `codex debug prompt-input`, `codex doctor`)
- `/Users/gonzalo.raposo/contribution/port_session/docs/research/04-oss-landscape.md`

## Round 2 Re-Review Verdict

`VERDICT: APPROVED`

- **Critical Issues Remaining:** `0` (all 6 Round-1 Critical findings verified resolved)
- **Important Issues Remaining:** `0` (all 7 Round-1 Important findings verified resolved)
- **Minor Notes (Non-Blocking Implementation Polish):** `2`

---

## Round 2 Verification Matrix (All 17 Round-1 Findings)

| ID | Round-1 Finding | Resolution in Updated `SPEC-02` | Verification Status |
| :--- | :--- | :--- | :--- |
| **C1** | `agy` `"variables"` on any HTTP MCP server disables the entire `ps-<hex>` plugin (turning off co-bundled `PreToolUse` security hooks and `stdio` MCPs). | Sections 1.1.3, 4.4, 5.3, 6.1, and 6.2.2 strictly forbid `"variables"` inside `ps-<hex>` (`hooks.json` + ready-to-run `stdio`/static/bridged `http` MCPs) and isolate unbridged `"variables"` HTTP MCPs into companion plugin `.agents/plugins/pv-<hex>/`. | **Verified Fixed** |
| **C2** | `agy` global unique plugin `"name"` collision between workspace `ps-<hex>` and user `~/.gemini/config/plugins/ps-<hex>/` silently drops local/demoted/user MCPs. | Partitioned into three non-colliding `<= 8`-char namespaces: `ps-<hex>` (workspace active), `pv-<hex>` (workspace `variables`-gated HTTP MCPs), and `pu-<hex>` (`0700` `~/.gemini/config/plugins/pu-<hex>/`, auto-cleaned on foreground `agy` child exit unless `--persist-user-mcp`). | **Verified Fixed** |
| **C3** | `codex -p` Layer-3 precedence inversion beneath trusted `.codex/config.toml` (Layer 2), scalar clobbering of Layer-4 `~/.codex/config.toml`, and loss on plain `codex resume`. | Section 2.2.D defines a deterministic 4-layer AST merger (`Layer 1 -c` > `Layer 2 .codex/config.toml` > `Layer 3 -p ps-<hex>` > `Layer 4 ~/.codex/config.toml`), concatenates `developer_instructions`, unions `writable_roots`/`fallbacks`, writes repo-scoped keys to Layer 2 when trusted, retains `ps-<hex>.config.toml` until `rollback`, and passes Layer-1 `-c` overrides whenever Layer 2 shadows Layer 3. | **Verified Fixed** |
| **C4** | `Shim A` missing `PostToolUseFailure`/`Interrupt` guards, missing `PostToolUse`/`PostInvocation` handlers, missing `Write`/`Edit` `tool_input` keys, `NoneType` crash, and double `/bin/sh -c` wrapping. | Section 5.3 `Shim A` (lines 502–696) implements `error` & `USER_CANCELED` guards, `PostToolUse` (`overwriteResult`) & `PostInvocation` (`injectSteps`), full `Content`/`Target`/`Replacement`/`Edits` + `MCP_SERVER_REV` mapping, null-safe `hso` parsing, and raw `TARGET_CMD`. Compiled & unit-tested directly in Python 3 against all edge cases (`exit 0`). | **Verified Fixed (Unit-Tested)** |
| **C5** | Permission compiler privilege escalation (untrusted repo `allow` written to `$CODEX_HOME/rules/`) and fail-open single-slash `/path` in `agy -> claude`. | Section 7.2.1 enforces Claude's mandatory `//<abs_path>` + `/**` double-slash root anchor on outside-workspace paths and maps `write_file` to both `Edit` & `Write` (`+ NotebookEdit` on `deny`). Section 7.2.2 blocks untrusted workspace `allow` escalation (`WARN_CODEX_UNTRUSTED_ALLOW_SKIPPED`) and defines exact Starlark `prefix_rule(...)` grammar. | **Verified Fixed** |
| **C6** | Self-contradictory external `@~/.port_session/...` import emitted inside `<workdir>/.claude/rules/ps-<hex>-memory-pointer.md`. | Sections 2.2.A & 3.3.2 write a self-contained `<= 4,000`-byte inline summary inside `.claude/rules/ps-<hex>-memory-pointer.md` with zero `@~/` or `@../` imports. | **Verified Fixed** |
| **I1** | `dirname $(git rev-parse --git-common-dir)` fails on Git submodules and bare-repo worktrees. | Section 1.3.A defines `resolve_git_roots(cwd)` handling standard/linked non-bare worktrees (`basename == ".git"`), submodules (`git_dir == common_dir`), and bare-repo worktrees (`git worktree list --porcelain` + `common_dir`), applied across Sections 3.1, 3.3, and 5.4. | **Verified Fixed** |
| **I2** | `claude -> agy` `MEMORY.md` split by line number (`151+`) with `25,600`-byte cap and ambiguous `../../` links. | Section 3.3.1 rewrites topic links to `<workdir_realpath>/.port_session/<port-id>/memory/<topic>.md` and splits strictly by post-rewrite UTF-8 byte count (`<= 22,000` bytes on line boundaries) for any `B > 23,500` bytes. | **Verified Fixed** |
| **I3** | 13-row memory gaps (Row 5 `.claude/agent-memory*/` dropped, `agy` ephemeral global memory inside `<workdir>`, `.agents/rules/` double-ported, default `~/.claude/plans/` + `--session-id` missing). | Row 5 materialized in 3.3.1 & 3.3.3; `agy` `--include-global-memory=ephemeral` staged outside `<workdir>` in `pu-<hex>/rules/AGENTS.md`; `.agents/rules/*.md` excluded from `MEMORY.md` duplication; default `~/.claude/plans/` and Strategy B `--session-id <new_session_uuid>` specified. | **Verified Fixed** |
| **I4** | Static `info/exclude` globs incomplete & un-namespaced fence breaks concurrent worktree rollback. | Section 1.3.B uses `# BEGIN PORT-SESSION-EXCLUDE:<port-id>` ... `# END PORT-SESSION-EXCLUDE:<port-id>` and dynamically registers every `existed_before == False` workspace artifact. | **Verified Fixed** |
| **I5** | `Reverse Shim B` under-specified (`cwd` `FileNotFoundError`) & shortened MCP `<server_name>` not propagated to matchers/permissions. | Full `Reverse Shim B` Python implementation added in Section 5.3 (lines 703–804, unit-tested with nonexistent `.agents` dir); `mcp_server_map` propagated across Sections 4.4, 5.2, 5.3, and 7.2 (`mcp(<short_srv>/...)` + `mcp(<plugin_id>_<short_srv>/...)`). | **Verified Fixed (Unit-Tested)** |
| **I6** | Claude MCP `${VAR}` / `${VAR:-default}` in `command`/`args`/`url`/composite `env` fails on `codex` and `agy`. | Section 6.2.2 wraps parameterized stdio/URL invocations in `/bin/sh -c 'exec ...'` for runtime shell expansion with zero port-time `os.environ` dereferencing (`WARN_MCP_SHELL_ENV_EXPANSION_WRAPPED`). | **Verified Fixed** |
| **I7** | Tier 3 `claude` clamp omitted OS terminal sandboxing. | Section 7.1 removes `dontAsk` from Tier 3 and requires `{"sandbox":{"enabled":true,"autoAllowBashIfSandboxed":true}}` via `claude --settings <0600-json>`. | **Verified Fixed** |
| **M1–M4** | UUIDv7 `[20:24]` slice + Python 3.12 note, hyphenated `ps-<hex>` standardization, 36–37+ char tool budget + `.py` extension, and missing warning codes in Section 8.2. | All 4 resolved cleanly across Sections 1.1, 4.4, 5.3, and the 41-code catalog in Section 8.2. | **Verified Fixed** |

---

## Minor Notes (Non-Blocking Implementation Polish)

1. **M-R2-1 (`Shim A` unshortened MCP server names containing `_`, Section 5.3 line 556):** If an unshortened MCP server name (`<= 14` chars) contains underscores (e.g., `my_stdio`), `re.match(r"^mcp_(?:(?:ps|pv|pu)-[0-9a-f]+_)?([^_]+)_(.+)$", agy_tool)` splits on the first `_`. During implementation, populate `MCP_SERVER_REV` with *all* ported MCP server keys (including unshortened names) and match known `<short_srv>_` prefixes longest-first before falling back to `([^_]+)`.
2. **M-R2-2 (Monorepo Subdirectory CWD in `info/exclude` & Codex Nested `-c` Dotted Keys, Section 1.3.B line 81 & Section 2.2.D line 247):** When `<workdir>` is a subdirectory beneath `worktree_root`, emit `.port_session/` (unanchored) or `/<worktree_rel_workdir>/.port_session/` in `info/exclude`; and when passing Layer-1 `-c` shadow guards for `[sandbox_workspace_write]` fields in Codex, use full dotted TOML paths (`-c sandbox_workspace_write.writable_roots=...`, `-c sandbox_workspace_write.network_access=false`).
