# `port-session` Python 3.12 MVP System Architecture

**Document ID:** `ARCH-01`  
**Binding Upstream Specs:** `SPEC-01` (`01-lifecycle-git-worktrees.md`), `SPEC-02` (`02-environment-memory-matrix.md`), `SPEC-03` (`03-context-capsule-ux.md`), plus Round-2 review polish notes (`docs/specs/reviews/*.review.md`).  
**Target Harnesses:** Claude Code (`claude` v2.1.x), OpenAI Codex CLI (`codex` v0.174.0), Google Antigravity (`agy` v1.5.29).

---

## 1. Tech Stack, Sandbox Verification, & Minimal Dependencies

### 1.1 Empirical Offline Sandbox Verification
Verified directly inside the macOS workspace sandbox:
- **Interpreter:** CPython `3.12.8` at `/usr/local/bin/python3` (`stdlib`: `sqlite3`, `tomllib`, `json`, `hashlib`, `subprocess`, `pathlib`, `dataclasses`, `shutil`, `uuid`, `re`, `math`, `argparse`, `signal`, `stat`, `os`).
- **Offline `uv` Wheel Cache (`/Users/gonzalo.raposo/.cache/uv`):** Empirically verified `100%` installable offline (`--offline`) in `350ms` with zero network calls: `hatchling==1.33.0`, `pydantic==2.14.4` (`pydantic-core==2.50.5`), `tomlkit==0.15.3`, `pyyaml==6.0.3`, and `pytest==9.2.0`.
- **Mandatory Sandbox `uv` Flag:** Bare `uv venv --python 3.12` probes `/opt/miniconda3/bin/python3` and fails with sandbox `EPERM (os error 1)`. All `uv` commands inside the sandbox **MUST** pass `--python /usr/local/bin/python3`:
  ```bash
  uv venv .venv --offline --python /usr/local/bin/python3
  uv pip install --offline --python .venv/bin/python -e ".[dev]"
  .venv/bin/pytest
  ```
- **Minimal Dependency Policy:** Runtime dependencies are strictly limited to **`pydantic>=2.0`** (Canonical IR + Strategy C read-back validation), **`tomlkit>=0.12`** (Tier-4 comment-preserving AST edits on Codex `.toml`), and **`pyyaml>=6.0`** (frontmatter parsing; paired with explicit double-quoted glob emitter). CLI parsing and TTY prompts use pure `stdlib` (`argparse`, `sys.stdin`) for exact exit-code `2` control and zero framework bloat.

### 1.2 `pyproject.toml` Contract
```toml
[build-system]
requires = ["hatchling"]
build-backend = "hatchling.build"
[project]
name = "port-session"
version = "0.1.0"
requires-python = ">=3.12"
dependencies = ["pydantic>=2.0", "tomlkit>=0.12", "pyyaml>=6.0"]
[project.optional-dependencies]
dev = ["pytest>=8.0"]
[project.scripts]
port-session = "port_session.cli:main"
[tool.pytest.ini_options]
testpaths = ["tests"]
addopts = "-q --strict-markers"
```

---

## 2. Package Layout & Acyclic Module Dependency Graph

```text
src/port_session/
├── __init__.py                 # __version__ = "0.1.0"
├── __main__.py                 # python -m port_session -> cli.main()
├── models.py                   # Canonical IR, PortOptions, Write/PortResults, ManifestV2, RollbackJournalV2
├── utils/
│   ├── paths.py                # realpath, resolve_git_roots, info/exclude fences, slugs, UUIDv7/v4, RO sqlite
│   ├── redact.py               # SEC_* leaf scrubber, entropy detector, >16 KB & media blob externalizer
│   ├── toml_merge.py           # tomlkit AST editor, Codex 4-layer merger, segment-key & dotted -c helpers
│   └── frontmatter.py          # YAML frontmatter parser/quoted-glob emitter, Tier-3 Markdown fence manager
├── git_ops.py                  # Sequencer guard, worktree matrix, Steps 0-7 dirty cloner, CoW cloner, porcelain-v2
├── transactions.py             # 2PC state machine, 0700/0600 archive writer, mutation ledger, rollback engine
├── translators/
│   ├── rules_memory.py         # @import resolver, glob/byte-cap rule compiler, 6-pair memory + tasks/plans
│   ├── skills_plugins.py       # SKILL.md compiler, symlink guard, legacy commands, subagents, plugin assets
│   ├── hooks.py                # 15-event compiler, matcher regex rewriter, Shim A, Reverse Shim B, Codex wt gate
│   ├── mcp_permissions.py      # <=14c MCP map, ps/pv/pu routing, env/bridges, 5-tier lattice, .rules, model/effort
│   └── capsule.py              # 4-stage scrub/blob pipeline, Turn Alternation Normalizer, capsule.md + tail slice
├── adapters/
│   ├── base.py                 # VendorAdapter Protocol (zero translator-imported result models)
│   ├── claude.py               # Claude v2.1.x discovery, liveness, DAG reader, JSONL writer/validator, dispose
│   ├── codex.py                # Codex v0.174.0 RO-backup SQLite discovery, rollout writer/validator, watermark sync
│   └── agy.py                  # Antigravity v1.5.29 DB/brain discovery, LS/WAL liveness, capsule + plugin writer
├── orchestrator.py             # port, rollback, list, inspect, history, doctor + supervised subprocess.run child
└── cli.py                      # argparse parser, flag aliases, 5-step TTY wizard, preflight box, --json emitter
```

```mermaid
flowchart TD
    CLI["cli.py / __main__.py"] --> ORCH["orchestrator.py"]
    ORCH --> AD["adapters/{base,claude,codex,agy}.py"] & TX["transactions.py"] & GIT["git_ops.py"] & TR["translators/*"]
    AD --> TR & TX & UT["utils/{paths,redact,toml_merge,frontmatter}.py"]
    TR --> TX & UT
    TX --> GIT & UT
    GIT --> UT --> MOD["models.py"]
```
*(Strict Acyclic Rule: `translators/*` and `transactions.py` never import `adapters/*` at runtime; `transactions.py` imports `VendorAdapter` and `adapters/base.py` imports `TransactionManager` strictly under `from __future__ import annotations` + `if TYPE_CHECKING:`.)*

---

## 3. Canonical IR, Options, & Audit Schemas (`models.py`)

All cross-module types inherit `StrictModel` (`ConfigDict(extra="forbid")`) in `src/port_session/models.py`:

```python
VendorId = Literal["claude", "codex", "agy"]
DispositionMode = Literal["keep", "archive", "delete"]
WorktreeMode = Literal["auto", "in-place", "new"]
StrategyMode = Literal["hybrid", "capsule"]
LifecycleState = Literal["INIT", "BACKED_UP", "TARGET_MATERIALIZED", "TARGET_VALIDATED", "SOURCE_DISPOSED", "COMPLETED", "ROLLED_BACK"]
LivenessStatus = Literal["IDLE", "LIVE_FOREGROUND", "LIVE_BACKGROUND_TASK", "RECENT_WRITE_LOCK"]
SecurityTier = Literal[0, 1, 2, 3, 4]

class ExitCode(IntEnum): SUCCESS = 0; INTERNAL_ERROR = 1; PREFLIGHT_BLOCKED = 2; AUTO_ROLLED_BACK = 3
class StrictModel(BaseModel): model_config = ConfigDict(extra="forbid")
class PortIds(StrictModel):
    port_uuid: str; hex_token: str; port_id: str; agy_pv_id: str; agy_pu_id: str; target_session_id: str
class DiagnosticWarning(StrictModel):
    code: str; severity: Literal["info", "warning", "security", "action_required", "error"]; message: str; item_ref: str | None = None
class SessionSummary(StrictModel):
    vendor: VendorId; session_id: str; cwd_realpath: str; ledger_path: str; title: str = ""; preview: str = ""
    updated_at_ms: int = 0; git_branch: str | None = None; liveness: LivenessStatus = "IDLE"
class LivenessReport(StrictModel): status: LivenessStatus; signals: list[str] = []; has_background_tasks: bool = False
class IRToolPair(StrictModel):
    call_id: str; call_kind: Literal["function", "custom", "builtin_self_contained"] = "function"; tool_name: str
    arguments: dict[str, Any] = {}; output_text: str = ""; blob_sha256: str | None = None; blob_rel_path: str | None = None
    blob_bytes: int | None = None; status: Literal["ok", "error", "interrupted_repaired", "running_detached", "cleared"] = "ok"
class IRAssistantStep(StrictModel): thinking: list[str] = []; text: str = ""; tool_pairs: list[IRToolPair] = []
class IRTurn(StrictModel):
    turn_index: int; timestamp: str; user_kind: Literal["human", "system_notification", "compaction_summary"]
    user_text: str; steps: list[IRAssistantStep] = []; transcript_line_span: tuple[int, int] = (1, 1)
class CompactionCheckpoint(StrictModel): summary_text: str; timestamp: str = ""
class TaskChecklistItem(StrictModel):
    item_id: str; subject: str; description: str = ""; status: Literal["pending", "in_progress", "completed"] = "pending"; blocked_by: list[str] = []
class SessionIR(StrictModel):
    source_vendor: VendorId; source_cli_version: str; session_id: str; source_cwd_realpath: str; title: str = ""
    source_model: str | None = None; source_effort: str | None = None; plan_markdown: str | None = None; dropped_events: int = 0
    compaction_checkpoints: list[CompactionCheckpoint] = []; tasks: list[TaskChecklistItem] = []
    turns: list[IRTurn] = []; archival_pre_compaction_turns: list[IRTurn] = []
class GitRoots(StrictModel):
    is_git: bool; git_dir: str | None = None; common_dir: str | None = None; worktree_root: str; main_checkout_root: str
    common_repo_id_path: str; case_kind: Literal["standard_or_linked", "submodule", "bare_linked", "non_git"]
class GitWorktreeState(StrictModel):
    roots: GitRoots; head_sha: str | None = None; branch: str | None = None; is_unborn: bool = False
    active_sequencer: str | None = None; is_agy_ephemeral_worktree: bool = False; staged_files: list[str] = []
    unstaged_files: list[str] = []; untracked_files: list[str] = []; copied_ignored_files: list[str] = []; submodule_statuses: dict[str, str] = {}

class RuleItem(StrictModel):
    logical_name: str; source_abs_path: str; rel_dir: str = ""; body_markdown: str; sha256: str
    source_scope: Literal["workspace_root", "workspace_local", "workspace_subdir", "modular", "global"]
    trigger: Literal["always_on", "glob", "model_decision", "manual"] = "always_on"; globs: list[str] = []; description: str = ""
class MemoryItem(StrictModel):
    logical_name: str; content: str; sha256: str; agent_name: str | None = None; source_abs_path: str | None = None
    kind: Literal["auto_index", "topic", "subagent", "walkthrough", "scratch", "codex_stage1", "global"]
    scope: Literal["repo_shared", "worktree_local", "session", "subagent_project", "subagent_local", "global"]
class SkillItem(StrictModel):
    name: str; scope: Literal["workspace", "global"]; source_dir: str; description: str; body_markdown: str; sha256: str
    disable_model_invocation: bool = False; user_invocable: bool = True; is_legacy_command: bool = False; extra_frontmatter: dict[str, Any] = {}
class SubagentItem(StrictModel):
    name: str; scope: Literal["workspace", "global"]; description: str; body_markdown: str; sha256: str; was_main_agent: bool = False
    tools: list[str] | None = None; disallowed_tools: list[str] = []; model: str | None = None; permission_mode: str | None = None
class HookItem(StrictModel):
    event: str; handler_type: Literal["command", "http", "prompt", "agent", "mcp_tool"] = "command"; matcher: str = ""; command: str = ""
    prompt: str = ""; model: str | None = None; url: str | None = None; headers: dict[str, str] = {}; allowed_env_vars: list[str] = []
    timeout_sec: int = 30; on_failure: Literal["continue", "block"] = "continue"; orig_hook_dir_rel: str = ""; plugin_root_dir: str | None = None; sha256: str
class MCPServerItem(StrictModel):
    name: str; scope: Literal["workspace", "local_project", "global_user"]; transport: Literal["stdio", "http", "sse", "ws"]; sha256: str
    command: str | None = None; args: list[str] = []; url: str | None = None; env: dict[str, str] = {}; env_vars_passthrough: list[str] = []
    headers: dict[str, str] = {}; bearer_token_env_var: str | None = None; cwd: str | None = None; plugin_root_dir: str | None = None
class PluginItem(StrictModel):
    name: str; scope: Literal["workspace", "global"]; source_dir: str; rules_markdown: str = ""; sha256: str
    skills: list[SkillItem] = []; hooks: list[HookItem] = []; mcp_servers: list[MCPServerItem] = []
class PermissionRule(StrictModel):
    decision: Literal["allow", "ask", "deny"]; kind: Literal["command", "file_read", "file_write", "web_domain", "mcp_tool"]; target_expr: str; is_regex: bool = False
class PermissionProfile(StrictModel):
    tier: SecurityTier = 1; network_restricted: bool = False; additional_dirs: list[str] = []; rules: list[PermissionRule] = []
class EnvironmentBundle(StrictModel):
    source_vendor: VendorId; source_session_id: str; src_roots: GitRoots; source_model: str | None = None; source_effort: str | None = None
    tasks: list[TaskChecklistItem] = []; plan_markdown: str | None = None; rules: list[RuleItem] = []; memories: list[MemoryItem] = []
    skills: list[SkillItem] = []; subagents: list[SubagentItem] = []; plugins: list[PluginItem] = []; hooks: list[HookItem] = []
    mcp_servers: list[MCPServerItem] = []; permissions: PermissionProfile = Field(default_factory=PermissionProfile)

class PortOptions(StrictModel):
    source_vendor: VendorId | Literal["auto"] = "auto"; target_vendor: VendorId | None = None; session_ref: str | None = None
    cwd_realpath: str; strategy: StrategyMode = "hybrid"; on_source: DispositionMode = "keep"; on_source_explicit: bool = False
    worktree_mode: WorktreeMode = "auto"; worktree_dir: str | None = None; target_branch: str | None = None; allow_active: bool = False
    confirm_offline_agy_archive: bool = False; force_inplace_with_keep: bool = False; evacuate_vendor_worktree: bool = False
    shallow_dir_clone: bool = False; skip_env_files: bool = False; no_copy_ignored_local: bool = False; max_ignored_file_mb: int = 50
    auto_rollback_on_crash: bool = False; no_env: bool = False; commit_env: bool = False
    include_global_memory: Literal["off", "ephemeral", "fenced"] = "off"; persist_global_memory: bool = False
    include_global_skills: bool = False; import_user_plugins: bool = False; include_user_mcp: bool = False
    persist_user_mcp: bool = False; mcp_http_bridge: bool = False; trust_target: bool | None = None
    enable_ported_hooks: bool | None = None; force_degraded_hooks: bool = False; allow_dangerous_permissions: bool = False
    target_model: str | None = None; target_effort: str | None = None; no_redact: bool = False; expose_archive: bool = False
    dry_run: bool = False; no_launch: bool = False; force_launch: bool = False; yes: bool = False; json_output: bool = False; interactive_tty: bool = False

class ManifestEnvItem(StrictModel):
    category: Literal["rule", "memory", "skill", "subagent", "plugin", "hook", "mcp_server", "permission"]
    logical_name: str; source_scope: str; target_scope: str; source_digest_sha256: str; target_rel_path: str
    status: Literal["ported", "shimmed", "split", "demoted", "skipped"]; warning_codes: list[str] = []
class SessionWriteResult(StrictModel):
    target_session_id: str; strategy_executed: StrategyMode; fallback_reason: str | None = None; injected_turns: int = 0
    ledger_abs_path: str | None = None; ledger_sha256: str | None = None; bootstrap_resume_arg: str | None = None; warnings: list[DiagnosticWarning] = []
class EnvWriteResult(StrictModel):
    manifest_items: list[ManifestEnvItem] = []; warnings: list[DiagnosticWarning] = []; cli_flags: list[str] = []
    ephemeral_paths: list[str] = []; agy_plugin_ids: list[str] = []; mcp_server_map: dict[str, tuple[str, str]] = {}
    generated_hooks: list[HookItem] = []
class ManifestV2(StrictModel):
    schema_version: Literal[2] = 2; port_id: str; port_uuid: str; direction: str; created_at: str
    source: dict[str, Any]; target: dict[str, Any]; strategy_requested: StrategyMode
    strategy_executed: StrategyMode; fallback_reason: str | None = None; rolled_back: bool = False
    counts: dict[str, int]; redaction_disabled: bool = False
    environment_items: list[ManifestEnvItem] = []; degradation_codes: list[str] = []; digests: dict[str, str | None]
class PortResult(StrictModel):
    manifest: ManifestV2 | None = None; capsule_path: str | None = None; archive_dir: str | None = None
    launch_argv: list[str] = []; exit_code: ExitCode = ExitCode.SUCCESS; error_code: str | None = None
class PortSessionError(Exception):
    def __init__(self, code: str, message: str, exit_code: ExitCode = ExitCode.PREFLIGHT_BLOCKED, result: PortResult | None = None) -> None: ...
class WorktreeJournal(StrictModel):
    mode: Literal["in-place", "new"]; is_git: bool = True; main_checkout_root: str | None = None
    created_worktree_path: str | None = None; created_branch: str | None = None; post_clone_porcelain_sha256: str | None = None
class SourceDispositionJournal(StrictModel):
    session_id: str; source_cwd_realpath: str; mode: DispositionMode; was_active: bool = False
    backup_dir: str; archived_source_dir: str | None = None; target_session_id: str; target_injected_turns: int = 0
class MutationRecord(StrictModel):
    abs_path: str; existed_before: bool; action: Literal["created", "fenced_edit", "json_merge", "toml_merge"]
    fence_id: str | None = None; tracked_key_paths: list[list[str]] = []; array_match_substr: str | None = None
    pre_sha256: str | None = None; post_sha256: str; pre_mode: int | None = None; backup_rel_path: str | None = None
class RollbackJournalV2(StrictModel):
    schema_version: Literal[2] = 2; port_uuid: str; port_id: str; lifecycle_state: LifecycleState = "INIT"
    created_at: str; agy_plugin_ids: list[str] = []; source_vendor: VendorId; target_vendor: VendorId
    workdir_realpath: str; git_exclude_path: str | None = None; git_worktree: WorktreeJournal
    source_disposition: SourceDispositionJournal; created_dirs: list[str] = []; mutations: list[MutationRecord] = []
```

---

## 4. Core Infrastructure Contracts (`utils/`, `git_ops.py`, `transactions.py`)

### 4.1 `utils/` Signatures & Polish Invariants
```python
# utils/paths.py
def canonical_path(path: str | Path) -> str: ...                      # os.path.realpath() everywhere (macOS /tmp -> /private/tmp)
def resolve_git_roots(cwd: str) -> GitRoots: ...                      # SPEC-02 §1.3.A Cases 1-3 + non-git
def git_exclude_upsert(workdir: str, port_id: str, rel_paths: list[str]) -> str | None: ...
def git_exclude_remove(exclude_path: str, port_id: str) -> None: ...  # Strips ONLY # BEGIN/END PORT-SESSION-EXCLUDE:<port_id>
def encode_claude_project_slug(real_cwd: str) -> str: ...             # re.sub(r"[^a-zA-Z0-9]", "-", real_cwd.rstrip("/\\") or "/")
def find_claude_project_dirs(claude_dir: Path, real_cwd: str) -> list[Path]: ...  # <=200 exact + >200 prefix scan w/ cwd verify
def generate_uuid7() -> str: ...                                      # RFC 9562 48b ms + 0x7 + 12b rand_a + 0b10 + 62b rand_b
def generate_uuid4() -> str: ...                                      # RFC 4122 UUIDv4 (mandatory for claude --session-id/--resume)
def derive_port_ids(roots: GitRoots, dst: VendorId, worktree_dir: str | None, codex_home: Path, agy_cfg_dir: Path) -> PortIds: ...
def ensure_dir_0700(path: Path) -> Path: ...
def atomic_write_0600(path: Path, data: bytes | str) -> str: ...      # 0600 temp + fsync(fd) + os.replace + fsync(dir) -> sha256
def sqlite_ro_backup(db_path: Path) -> sqlite3.Connection: ...        # file:<db>?mode=ro -> .backup(:memory:); zero WAL locks

# utils/redact.py
SEC_ENV_ASSIGN_RE: re.Pattern[str]                                    # Verbatim SPEC-03 §3.1 regex
def shannon_entropy(s: str) -> float: ...
def is_high_entropy_secret_candidate(raw: str) -> bool: ...           # Verbatim SPEC-03 §3.1 classifier
def scrub_text(text: str) -> tuple[str, int]: ...                     # Returns (scrubbed_str, redaction_count)
def externalize_and_scrub_ir(ir: SessionIR, blobs_dir: Path, redact: bool) -> tuple[SessionIR, int, int]: ...

# utils/toml_merge.py (uses segment lists list[list[str]] so keys containing '.' like '/Users/gonzalo.raposo/...' never split)
def merge_codex_4layer_config(layer4_path: Path, layer2_path: Path, repo_patch: dict[str, Any],
                              private_patch: dict[str, Any], port_id: str, trusted: bool) -> tuple[str | None, str, list[str]]: ...
def upsert_codex_project_trust(cfg_path: Path, trusted_paths: list[str]) -> tuple[str, list[list[str]]]: ...
def remove_ported_toml_keys(toml_text: str, port_id: str, tracked_key_paths: list[list[str]], backup_toml_text: str | None = None) -> str: ...

# utils/frontmatter.py
def parse_frontmatter(md: str) -> tuple[dict[str, Any], str]: ...
def emit_frontmatter(meta: dict[str, Any], body: str, quote_list_keys: tuple[str, ...] = ("paths",)) -> str: ...
def upsert_markdown_fence(text: str, port_id: str, meta_kv: str, body: str, before_heading: str | None = None) -> str: ...
def strip_markdown_fence(text: str, port_id: str) -> str: ...
```
- **ID & Polish Invariants:** `derive_port_ids` pre-binds `target_session_id` (`UUIDv4` when `dst == "claude"`, `UUIDv7` when `dst in ("codex", "agy")`) and checks `ps`/`pv`/`pu` `[20:24] -> [20:25]` collisions against `roots`/`worktree_dir`/`codex_home`/`agy_cfg_dir` *before* `resolve_worktree_plan`. `git_exclude_upsert` wraps Step 0's `/.worktrees/` and `/.port_session/` (`/<wt_rel_workdir>/.port_session/` on subdirs) inside `# BEGIN/END PORT-SESSION-EXCLUDE:<port-id>`; `merge_codex_4layer_config` emits full dotted CLI overrides (`-c sandbox_workspace_write.writable_roots=...`, `-c sandbox_workspace_write.network_access=false`).

### 4.2 Git Operations (`git_ops.py`) & Two-Phase Commit (`transactions.py`)
```python
# git_ops.py & transactions.py (`transactions.py` uses `from __future__ import annotations` + `if TYPE_CHECKING:` for VendorAdapter)
def inspect_git_state(cwd: str) -> GitWorktreeState: ...
def detect_active_sequencer(wt_root: str) -> str | None: ...
def resolve_worktree_plan(opts: PortOptions, git_state: GitWorktreeState, liveness: LivenessReport, ids: PortIds) -> tuple[Literal["in-place", "new"], str, str, list[DiagnosticWarning]]: ...
def clone_dirty_worktree(src_wt: str, dst_wt: str, ids: PortIds, stage_dir: Path, opts: PortOptions) -> tuple[str | None, str, list[str], list[DiagnosticWarning]]: ...
def clone_plain_dir_cow(src_dir: str, dst_dir: str, shallow: bool = False) -> DiagnosticWarning: ...
def compute_porcelain_v2_digest(wt_root: str) -> str: ...
def teardown_worktree_on_rollback(journal: RollbackJournalV2, force: bool = False) -> None: ...

class TransactionManager:
    def __init__(self, archive_root: Path, ids: PortIds) -> None: ...
    def initialize(self, journal: RollbackJournalV2) -> None: ...
    def transition(self, state: LifecycleState) -> None: ...
    def record_created_dir(self, path: Path) -> None: ...
    def write_created_file(self, path: Path, content: bytes | str, mode: int = 0o600) -> MutationRecord: ...
    def apply_fenced_edit(self, path: Path, fence_id: str, new_text: str) -> MutationRecord: ...
    def apply_json_merge(self, path: Path, tracked_key_paths: list[list[str]], mutator: Callable[[dict[str, Any]], dict[str, Any]], array_match_substr: str | None = None, mode: int | None = None) -> MutationRecord: ...
    def apply_toml_merge(self, path: Path, tracked_key_paths: list[list[str]], new_toml: str, mode: int | None = None) -> MutationRecord: ...
    @classmethod
    def execute_rollback(cls, port_ref: str, adapters: dict[VendorId, "VendorAdapter"], archive_base: Path, force: bool = False, restore_snapshot: bool = False, restore_source: bool = True, strict_db_restore: bool = False) -> tuple[RollbackJournalV2, list[DiagnosticWarning]]: ...
```
- **Rollback Invariants (`SPEC-01 §2.2.4`, `SPEC-02 §§1.2, 1.4`):** `execute_rollback` traverses `tracked_key_paths` as exact key segments (restoring overwritten pre-existing keys from `backup_rel_path`, deleting added keys, and pruning JSON list elements matching `array_match_substr`), unlinks `existed_before == False` files left with `0` non-whitespace bytes, calls `target_adapter.cleanup_target_session(journal, force)`, tears down `new` worktrees, and aggregates warnings from `restore_source`.

---

## 5. Vendor Adapter Protocol & Concrete Harnesses (`adapters/`)

```python
class VendorAdapter(Protocol):
    vendor: VendorId
    def detect_cli_version(self) -> str | None: ...
    def discover_sessions(self, cwd_realpath: str | None, include_all: bool = False, include_exec: bool = False) -> list[SessionSummary]: ...
    def check_liveness(self, session_id: str, ledger_path: str | None = None) -> LivenessReport: ...
    def backup_source(self, session_id: str, backup_dir: Path, allow_active: bool = False) -> dict[str, Any]: ...
    def read_session(self, session_id: str, backup_dir: Path | None = None, allow_active: bool = False) -> tuple[SessionIR, list[DiagnosticWarning]]: ...
    def read_environment(self, session_ir: SessionIR, src_roots: GitRoots, opts: PortOptions) -> tuple[EnvironmentBundle, list[DiagnosticWarning]]: ...
    def write_environment(self, bundle: EnvironmentBundle, dst_roots: GitRoots, target_cwd: str, ids: PortIds, tx: TransactionManager, opts: PortOptions) -> EnvWriteResult: ...
    def write_session(self, scrubbed_ir: SessionIR, tail_turns: list[IRTurn], capsule_md: str, capsule_path: Path, target_wt: str, target_cwd: str, ids: PortIds, tx: TransactionManager, opts: PortOptions) -> SessionWriteResult: ...
    def validate_target(self, session_res: SessionWriteResult, env_res: EnvWriteResult, capsule_path: Path, target_wt: str, target_cwd: str) -> None: ...
    def build_launch_command(self, session_ir: SessionIR, session_res: SessionWriteResult, env_res: EnvWriteResult, capsule_path: Path, target_cwd: str, ids: PortIds, opts: PortOptions) -> list[str]: ...
    def cleanup_target_session(self, journal: RollbackJournalV2, force: bool = False) -> list[DiagnosticWarning]: ...
    def dispose_source(self, session_id: str, mode: DispositionMode, archived_sources_root: Path, opts: PortOptions) -> tuple[str | None, list[DiagnosticWarning]]: ...
    def restore_source(self, disp: SourceDispositionJournal, strict_db_restore: bool = False) -> list[DiagnosticWarning]: ...
```
- **Adapter Guarantees:** (1) `read_session` reads from `backup_dir` during `port` and read-only from live disk/SQLite backup when `backup_dir is None` (`inspect`/`--dry-run`); (2) `cleanup_target_session` runs `codex delete --force <target_session_id>` (if turn count unchanged unless `force`) or globs `CLAUDE_DIR/projects/<sanitized[:200]>-*/<target_session_id>.jsonl`; (3) `CodexAdapter.restore_source` binds the fresh UTC `threads.rollout_path` when `last_watermark` advanced and zero writers hold `state_5.sqlite`; (4) `builtin_self_contained` renders as a synthetic `1:1` tool pair; (5) `write_session` uses `ids.target_session_id` and auto-downgrades `hybrid -> capsule` on read-back mismatch.

---

## 6. Cross-Vendor Translators (`translators/`)

```python
# Fixed write_environment pipeline order:
# 1. translate_rules_and_memories -> 2. compile_skills_subagents_plugins -> 3. translate_mcp_and_permissions
#    (sole owner of <=14c MCP shortening, ps/pv/pu MCP routing, mcp_server_map, generated_hooks, & map_model_and_effort)
# -> 4. translate_hooks ([*bundle.hooks, *mcp_res.generated_hooks], mcp_server_map) -> 5. finalize agy plugin.json & validate.
def translate_rules_and_memories(bundle: EnvironmentBundle, dst: VendorId, dst_roots: GitRoots,
                                 target_cwd: str, ids: PortIds, tx: TransactionManager, opts: PortOptions) -> EnvWriteResult: ...
def compile_skills_subagents_plugins(bundle: EnvironmentBundle, dst: VendorId, dst_roots: GitRoots, ids: PortIds, tx: TransactionManager, opts: PortOptions) -> EnvWriteResult: ...
def translate_mcp_and_permissions(bundle: EnvironmentBundle, dst: VendorId, dst_roots: GitRoots,
                                  target_cwd: str, ids: PortIds, tx: TransactionManager, opts: PortOptions) -> EnvWriteResult: ...
def map_model_and_effort(src: VendorId, dst: VendorId, source_model: str | None, source_effort: str | None, opts: PortOptions) -> tuple[list[str], list[DiagnosticWarning]]: ...
def translate_hooks(hooks: list[HookItem], src: VendorId, dst: VendorId, dst_roots: GitRoots,
                    mcp_server_map: dict[str, tuple[str, str]], ids: PortIds, tx: TransactionManager, opts: PortOptions) -> EnvWriteResult: ...
def render_archival_transcript(ir: SessionIR) -> tuple[str, list[IRTurn]]: ...
def normalize_turns_for_target(turns: list[IRTurn], dst: VendorId, handoff_note: str) -> list[IRTurn]: ...
def slice_tail_window(turns: list[IRTurn], max_tokens: int = 64_000, max_bytes: int = 262_144) -> list[IRTurn]: ...
def render_capsule_markdown(ir: SessionIR, git_state: GitWorktreeState, env_res: EnvWriteResult, all_warnings: list[DiagnosticWarning],
                            ids: PortIds, dst: VendorId, dst_ver: str, strategy: StrategyMode, target_cwd: str, wt_mode: str, archive_dir: Path, expose_archive: bool) -> str: ...
```
- **Hook & Capsule Guarantees:** `Shim A` populates `MCP_SERVER_REV` with **all** ported MCP keys matched longest-`<short_srv>_`-first (`SPEC-02 M-R2-1`). Whenever `write_session` downgrades `strategy_executed` (`hybrid -> capsule`) or appends warnings, `orchestrator.port` re-renders and atomically overwrites `capsule.md` with `all_warnings` and `session_res.strategy_executed` *before* `validate_target` and `manifest.json` digest calculation.

---

## 7. Orchestrator, Supervised Launcher, CLI, & Offline TDD Strategy

```python
# orchestrator.py
class Orchestrator:
    def __init__(self, adapters: dict[VendorId, VendorAdapter] | None = None, port_home: Path | None = None) -> None: ...
    def port(self, opts: PortOptions) -> PortResult: ...
    def rollback(self, port_ref: str, force: bool = False, restore_snapshot: bool = False,
                 restore_source: bool = True, strict_db_restore: bool = False) -> tuple[RollbackJournalV2, list[DiagnosticWarning]]: ...
    def list_sessions(self, vendor: VendorId | Literal["all"], cwd: str | None, include_all: bool, include_exec: bool, limit: int) -> list[SessionSummary]: ...
    def inspect_target(self, ref: str, vendor: VendorId | None, cwd: str) -> dict[str, Any]: ...
    def history(self, cwd: str | None, include_all: bool, limit: int) -> list[ManifestV2]: ...
    def doctor(self, cwd: str) -> dict[str, Any]: ...
    def launch_supervised_child(self, argv: list[str], target_cwd: str, ephemeral_paths: list[str],
                                journal: RollbackJournalV2, opts: PortOptions) -> ExitCode: ...

# cli.py
def build_parser() -> argparse.ArgumentParser: ...   # Custom error() -> exit 2 ERR_INVALID_ARGUMENTS; default 'port' subcommand
def main(argv: list[str] | None = None) -> int: ...  # Flattens ManifestV2 | PortResult(exclude={'manifest'}) on --json; maps PortSessionError -> 0|1|2|3
```
- **Supervised Launcher & Offline TDD Suite (`tests/`):** `launch_supervised_child` runs `subprocess.run(argv, cwd=target_cwd, check=False)` forwarding `SIGINT`/`SIGTERM`/`SIGHUP`, unlinking `ephemeral_paths` (`pu-<hex>/`, `0600` temp configs) in `finally:`, and prompting/auto-executing `< 5.0s` crash rollback (`--auto-rollback-on-crash` -> exit `3`). `tests/` covers unit, real temporary `git` worktree/SQLite WAL integration, and mock-CLI 6-pair E2E matrices with zero network or paid API calls.
