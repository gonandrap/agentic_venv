"""Canonical IR, options, results, and audit schemas for port-session (ARCH-01 §3)."""

from __future__ import annotations

from enum import IntEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

VendorId = Literal["claude", "codex", "agy"]
DispositionMode = Literal["keep", "archive", "delete"]
WorktreeMode = Literal["auto", "in-place", "new"]
StrategyMode = Literal["hybrid", "capsule"]
LifecycleState = Literal[
    "INIT",
    "BACKED_UP",
    "TARGET_MATERIALIZED",
    "TARGET_VALIDATED",
    "SOURCE_DISPOSED",
    "COMPLETED",
    "ROLLED_BACK",
]
LivenessStatus = Literal["IDLE", "LIVE_FOREGROUND", "LIVE_BACKGROUND_TASK", "RECENT_WRITE_LOCK"]
SecurityTier = Literal[0, 1, 2, 3, 4]
SnapshotMode = Literal["harness", "content", "both"]
ScopeMode = Literal["empty", "project", "user", "both"]


class ExitCode(IntEnum):
    SUCCESS = 0
    INTERNAL_ERROR = 1
    PREFLIGHT_BLOCKED = 2
    AUTO_ROLLED_BACK = 3


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class PortIds(StrictModel):
    port_uuid: str
    hex_token: str
    port_id: str
    agy_pv_id: str
    agy_pu_id: str
    target_session_id: str


class DiagnosticWarning(StrictModel):
    code: str
    severity: Literal["info", "warning", "security", "action_required", "error"]
    message: str
    item_ref: str | None = None


class SessionSummary(StrictModel):
    vendor: VendorId
    session_id: str
    cwd_realpath: str
    ledger_path: str
    title: str = ""
    preview: str = ""
    updated_at_ms: int = 0
    git_branch: str | None = None
    liveness: LivenessStatus = "IDLE"


class LivenessReport(StrictModel):
    status: LivenessStatus
    signals: list[str] = []
    has_background_tasks: bool = False


class IRToolPair(StrictModel):
    call_id: str
    call_kind: Literal["function", "custom", "builtin_self_contained"] = "function"
    tool_name: str
    arguments: dict[str, Any] = {}
    output_text: str = ""
    blob_sha256: str | None = None
    blob_rel_path: str | None = None
    blob_bytes: int | None = None
    status: Literal["ok", "error", "interrupted_repaired", "running_detached", "cleared"] = "ok"


class IRAssistantStep(StrictModel):
    thinking: list[str] = []
    text: str = ""
    tool_pairs: list[IRToolPair] = []


class IRTurn(StrictModel):
    turn_index: int
    timestamp: str
    user_kind: Literal["human", "system_notification", "compaction_summary"]
    user_text: str
    steps: list[IRAssistantStep] = []
    transcript_line_span: tuple[int, int] = (1, 1)


class CompactionCheckpoint(StrictModel):
    summary_text: str
    timestamp: str = ""


class TaskChecklistItem(StrictModel):
    item_id: str
    subject: str
    description: str = ""
    status: Literal["pending", "in_progress", "completed"] = "pending"
    blocked_by: list[str] = []


class SessionIR(StrictModel):
    source_vendor: VendorId
    source_cli_version: str
    session_id: str
    source_cwd_realpath: str
    title: str = ""
    source_model: str | None = None
    source_effort: str | None = None
    plan_markdown: str | None = None
    dropped_events: int = 0
    compaction_checkpoints: list[CompactionCheckpoint] = []
    tasks: list[TaskChecklistItem] = []
    turns: list[IRTurn] = []
    archival_pre_compaction_turns: list[IRTurn] = []


class GitRoots(StrictModel):
    is_git: bool
    git_dir: str | None = None
    common_dir: str | None = None
    worktree_root: str
    main_checkout_root: str
    common_repo_id_path: str
    case_kind: Literal["standard_or_linked", "submodule", "bare_linked", "non_git"]


class GitWorktreeState(StrictModel):
    roots: GitRoots
    head_sha: str | None = None
    branch: str | None = None
    is_unborn: bool = False
    active_sequencer: str | None = None
    is_agy_ephemeral_worktree: bool = False
    staged_files: list[str] = []
    unstaged_files: list[str] = []
    untracked_files: list[str] = []
    copied_ignored_files: list[str] = []
    submodule_statuses: dict[str, str] = {}


class RuleItem(StrictModel):
    logical_name: str
    source_abs_path: str
    rel_dir: str = ""
    body_markdown: str
    sha256: str
    source_scope: Literal["workspace_root", "workspace_local", "workspace_subdir", "modular", "global"]
    trigger: Literal["always_on", "glob", "model_decision", "manual"] = "always_on"
    globs: list[str] = []
    description: str = ""


class MemoryItem(StrictModel):
    logical_name: str
    content: str
    sha256: str
    agent_name: str | None = None
    source_abs_path: str | None = None
    kind: Literal["auto_index", "topic", "subagent", "walkthrough", "scratch", "codex_stage1", "global"]
    scope: Literal["repo_shared", "worktree_local", "session", "subagent_project", "subagent_local", "global"]


class SkillItem(StrictModel):
    name: str
    scope: Literal["workspace", "global"]
    source_dir: str
    description: str
    body_markdown: str
    sha256: str
    disable_model_invocation: bool = False
    user_invocable: bool = True
    is_legacy_command: bool = False
    extra_frontmatter: dict[str, Any] = {}


class SubagentItem(StrictModel):
    name: str
    scope: Literal["workspace", "global"]
    description: str
    body_markdown: str
    sha256: str
    was_main_agent: bool = False
    tools: list[str] | None = None
    disallowed_tools: list[str] = []
    model: str | None = None
    permission_mode: str | None = None


class HookItem(StrictModel):
    event: str
    handler_type: Literal["command", "http", "prompt", "agent", "mcp_tool"] = "command"
    matcher: str = ""
    command: str = ""
    prompt: str = ""
    model: str | None = None
    url: str | None = None
    headers: dict[str, str] = {}
    allowed_env_vars: list[str] = []
    timeout_sec: int = 30
    on_failure: Literal["continue", "block"] = "continue"
    orig_hook_dir_rel: str = ""
    plugin_root_dir: str | None = None
    sha256: str


class MCPServerItem(StrictModel):
    name: str
    scope: Literal["workspace", "local_project", "global_user"]
    transport: Literal["stdio", "http", "sse", "ws"]
    sha256: str
    command: str | None = None
    args: list[str] = []
    url: str | None = None
    env: dict[str, str] = {}
    env_vars_passthrough: list[str] = []
    headers: dict[str, str] = {}
    bearer_token_env_var: str | None = None
    cwd: str | None = None
    plugin_root_dir: str | None = None


class PluginItem(StrictModel):
    name: str
    scope: Literal["workspace", "global"]
    source_dir: str
    rules_markdown: str = ""
    sha256: str
    skills: list[SkillItem] = []
    hooks: list[HookItem] = []
    mcp_servers: list[MCPServerItem] = []


class PermissionRule(StrictModel):
    decision: Literal["allow", "ask", "deny"]
    kind: Literal["command", "file_read", "file_write", "web_domain", "mcp_tool"]
    target_expr: str
    is_regex: bool = False


class PermissionProfile(StrictModel):
    tier: SecurityTier = 1
    network_restricted: bool = False
    additional_dirs: list[str] = []
    rules: list[PermissionRule] = []


class EnvironmentBundle(StrictModel):
    source_vendor: VendorId
    source_session_id: str
    src_roots: GitRoots
    source_model: str | None = None
    source_effort: str | None = None
    tasks: list[TaskChecklistItem] = []
    plan_markdown: str | None = None
    rules: list[RuleItem] = []
    memories: list[MemoryItem] = []
    skills: list[SkillItem] = []
    subagents: list[SubagentItem] = []
    plugins: list[PluginItem] = []
    hooks: list[HookItem] = []
    mcp_servers: list[MCPServerItem] = []
    permissions: PermissionProfile = Field(default_factory=PermissionProfile)


class PortOptions(StrictModel):
    source_vendor: VendorId | Literal["auto"] = "auto"
    target_vendor: VendorId | None = None
    session_ref: str | None = None
    cwd_realpath: str
    strategy: StrategyMode = "hybrid"
    on_source: DispositionMode = "keep"
    on_source_explicit: bool = False
    worktree_mode: WorktreeMode = "auto"
    worktree_dir: str | None = None
    target_branch: str | None = None
    allow_active: bool = False
    confirm_offline_agy_archive: bool = False
    force_inplace_with_keep: bool = False
    evacuate_vendor_worktree: bool = False
    shallow_dir_clone: bool = False
    skip_env_files: bool = False
    no_copy_ignored_local: bool = False
    max_ignored_file_mb: int = 50
    auto_rollback_on_crash: bool = False
    no_env: bool = False
    commit_env: bool = False
    include_global_memory: Literal["off", "ephemeral", "fenced"] = "off"
    persist_global_memory: bool = False
    include_global_skills: bool = False
    import_user_plugins: bool = False
    include_user_mcp: bool = False
    persist_user_mcp: bool = False
    mcp_http_bridge: bool = False
    trust_target: bool | None = None
    enable_ported_hooks: bool | None = None
    force_degraded_hooks: bool = False
    allow_dangerous_permissions: bool = False
    target_model: str | None = None
    target_effort: str | None = None
    no_redact: bool = False
    expose_archive: bool = False
    dry_run: bool = False
    no_launch: bool = False
    force_launch: bool = False
    yes: bool = False
    json_output: bool = False
    interactive_tty: bool = False


class ManifestEnvItem(StrictModel):
    category: Literal["rule", "memory", "skill", "subagent", "plugin", "hook", "mcp_server", "permission"]
    logical_name: str
    source_scope: str
    target_scope: str
    source_digest_sha256: str
    target_rel_path: str
    status: Literal["ported", "shimmed", "split", "demoted", "skipped"]
    warning_codes: list[str] = []


class SessionWriteResult(StrictModel):
    target_session_id: str
    strategy_executed: StrategyMode
    fallback_reason: str | None = None
    injected_turns: int = 0
    ledger_abs_path: str | None = None
    ledger_sha256: str | None = None
    bootstrap_resume_arg: str | None = None
    warnings: list[DiagnosticWarning] = []


class EnvWriteResult(StrictModel):
    manifest_items: list[ManifestEnvItem] = []
    warnings: list[DiagnosticWarning] = []
    cli_flags: list[str] = []
    ephemeral_paths: list[str] = []
    agy_plugin_ids: list[str] = []
    mcp_server_map: dict[str, tuple[str, str]] = {}
    generated_hooks: list[HookItem] = []


class ManifestV2(StrictModel):
    schema_version: Literal[2] = 2
    port_id: str
    port_uuid: str
    direction: str
    created_at: str
    source: dict[str, Any]
    target: dict[str, Any]
    strategy_requested: StrategyMode
    strategy_executed: StrategyMode
    fallback_reason: str | None = None
    rolled_back: bool = False
    counts: dict[str, int]
    redaction_disabled: bool = False
    environment_items: list[ManifestEnvItem] = []
    degradation_codes: list[str] = []
    digests: dict[str, str | None]


class PortResult(StrictModel):
    manifest: ManifestV2 | None = None
    capsule_path: str | None = None
    archive_dir: str | None = None
    launch_argv: list[str] = []
    exit_code: ExitCode = ExitCode.SUCCESS
    error_code: str | None = None


class AgenticVenvError(Exception):
    def __init__(
        self,
        code: str,
        message: str,
        exit_code: ExitCode = ExitCode.PREFLIGHT_BLOCKED,
        result: PortResult | None = None,
    ) -> None:
        super().__init__(f"[{code}] {message}")
        self.code = code
        self.message = message
        self.exit_code = exit_code
        self.result = result


PortSessionError = AgenticVenvError


class WorktreeJournal(StrictModel):
    mode: Literal["in-place", "new"]
    is_git: bool = True
    main_checkout_root: str | None = None
    created_worktree_path: str | None = None
    created_branch: str | None = None
    post_clone_porcelain_sha256: str | None = None


class SourceDispositionJournal(StrictModel):
    session_id: str
    source_cwd_realpath: str
    mode: DispositionMode
    was_active: bool = False
    backup_dir: str
    archived_source_dir: str | None = None
    target_session_id: str
    target_injected_turns: int = 0


class MutationRecord(StrictModel):
    abs_path: str
    existed_before: bool
    action: Literal["created", "fenced_edit", "json_merge", "toml_merge"]
    fence_id: str | None = None
    tracked_key_paths: list[list[str]] = []
    array_match_substr: str | None = None
    pre_sha256: str | None = None
    post_sha256: str
    pre_mode: int | None = None
    backup_rel_path: str | None = None


class RollbackJournalV2(StrictModel):
    schema_version: Literal[2] = 2
    port_uuid: str
    port_id: str
    lifecycle_state: LifecycleState = "INIT"
    created_at: str
    agy_plugin_ids: list[str] = []
    source_vendor: VendorId
    target_vendor: VendorId
    workdir_realpath: str
    git_exclude_path: str | None = None
    git_worktree: WorktreeJournal
    source_disposition: SourceDispositionJournal
    created_dirs: list[str] = []
    mutations: list[MutationRecord] = []


class LineageHop(StrictModel):
    hop_index: int
    vendor: VendorId
    venv_name: str
    session_id: str | None = None
    turn_count: int = 0
    timestamp: str


class InactiveItemRecord(StrictModel):
    category: str
    logical_name: str
    origin_vendor: VendorId
    reason: str
    warning_code: str


class VenvMetadata(StrictModel):
    schema_version: Literal[1] = 1
    venv_id: str
    name: str
    vendor: VendorId
    created_at: str
    workdir_realpath: str
    worktree_managed: bool = False
    git_common_root: str | None = None
    git_origin_url: str | None = None
    pinned_session_id: str | None = None
    seeded_turn_count: int = 0
    synced_turn_count: int = 0
    base_harness_digest: str = ""
    overlay_mounted: bool = False
    overlay_created_relpaths: list[str] = []
    inactive_items: list[InactiveItemRecord] = []
    lineage: list[LineageHop] = []
    host_global_warnings: list[str] = []


class GitBundleMeta(StrictModel):
    origin_url: str | None = None
    branch: str | None = None
    head_sha: str | None = None
    merge_base_sha: str | None = None
    has_bundle: bool = False
    bundle_is_full_clone: bool = False
    porcelain_v2_digest: str = ""
    env_template_files: dict[str, str] = {}


class AvenvManifest(StrictModel):
    schema_version: Literal[1] = 1
    mode: SnapshotMode
    source_vendor: VendorId
    source_venv_name: str = ""
    exported_at: str
    bundle_sha256: str
    parts_included: list[str]
    required_binaries: list[str] = []
    required_env_vars: list[str] = []
    inactive_items: list[InactiveItemRecord] = []
    lineage: list[LineageHop] = []
    counts: dict[str, int] = {}


class PromotionJournal(StrictModel):
    promotion_id: str
    created_at: str
    target_vendor: VendorId
    scope: Literal["user", "project"]
    target_root: str
    created_paths: list[str] = []
    backup_files: dict[str, str] = {}
    fence_targets: list[str] = []
