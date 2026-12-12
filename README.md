# `harness_exporter` (`codex-harness` & `agy-harness`)

Dynamic cross-agent harness builder, portable snapshot format, and lifecycle manager. Extract harnesses from **Claude Code** and/or **Antigravity (AGY / Gemini CLI)** — at user scope, project scope, or any selective mix — version them as single-file `*.harness.json` snapshots for benchmarking, and emit directly into **OpenAI Codex CLI `0.174.0`** (`bin/codex-harness`) or **Antigravity / Gemini CLI** (`bin/agy-harness`).

## Cross-Target Portable Snapshots (`export` -> `diff` -> `import`)

Export once from any source vendor/project into a deterministic, self-contained single file (`*.harness.json`, canonical SHA-256 `digest` excluding volatile timestamps), version it in git for benchmark pinning, diff revisions, and import the **same** snapshot into **either** Codex or AGY:

```bash
# 1. Export once (default: --embed-skills ON so skill files are self-contained & diffable)
./bin/codex-harness export --vendor both --from /path/to/repo --include-user \
  --output benchmarks/baseline.harness.json
# (Or run `./bin/agy-harness export ...` — identical .harness.json format!)
# Pass --no-embed-skills to keep skill source paths as references only.

# 2. Version in git & compare revisions across instructions, skills, agents, rules, hooks, MCP, TUI, and features
./bin/codex-harness diff benchmarks/baseline.harness.json benchmarks/candidate.harness.json
./bin/codex-harness diff benchmarks/baseline.harness.json benchmarks/candidate.harness.json --json

# 3. Import the SAME .harness.json into Codex OR AGY
./bin/codex-harness import benchmarks/baseline.harness.json --name bench-v1 --attach /path/to/repo --trust
./bin/agy-harness   import benchmarks/baseline.harness.json --name bench-v1 --attach /path/to/repo
```

## Direct Harness Creation (`create`)

Both `./bin/codex-harness create` (saved under `harnesses/`) and `./bin/agy-harness create` (saved under `agy-harnesses/`) support all 3 extraction flows:

### 1. User-only harness (all 7 user-level parts)
```bash
./bin/codex-harness create --vendor claude              # -> harnesses/claude-user
./bin/codex-harness create --vendor agy                 # -> harnesses/agy-user
./bin/codex-harness create --vendor both --name global  # -> harnesses/global
./bin/agy-harness   create --vendor claude              # -> agy-harnesses/claude-user
```

### 2. Project-only harness (zero user config mixed in)
```bash
./bin/codex-harness create --vendor claude --from /path/to/repo
./bin/agy-harness   create --vendor claude --from /path/to/repo --output /tmp/my-agy-harness
```

### 3. Project + full or selective user config
Project rules, skills, agents, and MCP servers override user-level collisions; instructions concatenate `user -> project` with origin headers.
```bash
# Project + ALL user-level parts (bare --include-user or --include-user all)
./bin/codex-harness create --vendor claude --from /path/to/repo --include-user

# Project + SELECTIVE user-level parts
# Valid parts: instructions,skills,agents,permissions,hooks,mcp,statusline
./bin/codex-harness create --vendor both --from /path/to/repo \
  --include-user instructions,skills,statusline --name repo-plus-style

# Preview extraction & validation without writing files
./bin/codex-harness create --vendor both --from /path/to/repo --include-user --dry-run

# Create and attach in one shot
./bin/codex-harness create --vendor claude --from /path/to/repo --include-user --attach /path/to/repo --trust
./bin/agy-harness   create --vendor claude --from /path/to/repo --include-user --attach /path/to/repo
```

Override source home directories (`--claude-home`, `--gemini-home`, `--agents-home`) for isolated profiles (e.g. `~/.claude-contribution`):
```bash
./bin/codex-harness create --vendor claude --claude-home ~/.claude-contribution --name contrib
./bin/codex-harness create --vendor agy --gemini-home ~/.gemini --agents-home ~/.agents --name agy-custom
```

## Managing Harnesses

### Codex (`bin/codex-harness`)
On a fresh clone, create or import a harness first (saved under gitignored `harnesses/`), then pass `--harness <saved-name|path>` (or omit `--harness` only if you maintain a local gitignored root bundle):
```bash
./bin/codex-harness list                                        # built-in default + harnesses/*
./bin/codex-harness inspect claude-user                         # manifest counts, digest, unmapped items
./bin/codex-harness attach /path/to/repo --harness claude-user --trust
./bin/codex-harness status /path/to/repo
./bin/codex-harness detach /path/to/repo                        # removes managed .codex/ & info/exclude block
./bin/codex-harness run --harness claude-user                   # isolated CODEX_HOME (custom MCP statusline)
./bin/codex-harness promote --harness claude-user --dry-run     # preview graduation to ~/.codex/
./bin/codex-harness promote --harness claude-user
```

### Antigravity / Gemini CLI (`bin/agy-harness`)
Manages `.gemini/` bundles cleanly (attaches always-on `.gemini/rules/harness-*.md` without shadowing repo `AGENTS.md`/`GEMINI.md`/`CLAUDE.md`, keeps `git status` clean via `.git/info/exclude`, never touches `~/.gemini/.env` or protected AGY system files):
```bash
./bin/agy-harness list                                          # agy-harnesses/*
./bin/agy-harness inspect claude-user                           # manifest counts, digest, unmapped items
./bin/agy-harness attach /path/to/repo --harness claude-user    # optional: --force
./bin/agy-harness status /path/to/repo
./bin/agy-harness detach /path/to/repo                          # removes managed .gemini/ & info/exclude block
./bin/agy-harness promote --harness claude-user --dry-run       # preview graduation to ~/.gemini/
./bin/agy-harness promote --harness claude-user
```

## Architecture & Bundle Layout

- `codex_harness/models.py` — Vendor-neutral IR (`ExtractRequest`, `HarnessSpec`, merge precedence).
- `codex_harness/snapshot.py` — Portable single-file `.harness.json` export, deterministic SHA-256 digest, skill embedding/materialization, and regression diffing.
- `codex_harness/extractors/{claude,agy}.py` — Stdlib-only Claude Code & AGY/Gemini CLI extractors (never read/emit plaintext secrets).
- `codex_harness/emitter.py` + `codex_harness/cli.py` + `bin/codex-harness` — `--strict-config`-valid Codex `0.174.0` emitter and CLI.
- `codex_harness/agy_emitter.py` + `codex_harness/agy_cli.py` + `bin/agy-harness` — AGY / Gemini CLI emitter (`rules/`, `skills/`, `agents/`, `policies/harness.toml`, `hooks/`, `settings.json`, `mcp_config.json`) and CLI.
- Portable runtime helpers: `hooks/*.py` (builtin lifecycle hooks) and `statusline/server.py` (custom Codex MCP statusline).
- Generated & machine-local bundles (`harnesses/`, `agy-harnesses/`, and any optional local root bundle `profiles/`, `user-promote/`, `rules/`, `hooks/hooks.json`, `agents/`, `skills/`) are gitignored by default.

## Onboarding Notes

- Authenticate Atlassian MCP once: `codex mcp login atlassian`
- For Google Developer Knowledge MCP, export `DEVELOPERKNOWLEDGE_API_KEY` in your shell environment.
