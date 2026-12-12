"""Normalized intermediate representation (IR) for Codex 0.174.0 harness bundles."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

HARNESS_PARTS: tuple[str, ...] = (
    "instructions",
    "skills",
    "agents",
    "permissions",
    "hooks",
    "mcp",
    "statusline",
)

BUILTIN_HOOK_SCRIPTS: tuple[str, ...] = (
    "caveman-activate.py",
    "caveman-mode-tracker.py",
    "superpowers-bootstrap.py",
    "contribution-guard.py",
    "security-reminder.py",
)

SUPPORTED_HOOK_EVENTS: tuple[str, ...] = (
    "SessionStart",
    "SessionEnd",
    "UserPromptSubmit",
    "PreToolUse",
    "PostToolUse",
    "PreCompact",
    "SubagentStart",
    "SubagentStop",
    "Stop",
)

DEFAULT_MODEL = "gpt-6.2-sol"
DEFAULT_REASONING_EFFORT = "high"
DEFAULT_APPROVAL_POLICY = "on-request"
DEFAULT_SANDBOX_MODE = "workspace-write"
DEFAULT_WEB_SEARCH = "live"
DEFAULT_TUI_THEME = "ansi"
DEFAULT_STATUS_LINE: tuple[str, ...] = (
    "model-with-reasoning",
    "current-dir",
    "git-branch",
    "context-used",
    "context-remaining",
    "five-hour-limit",
    "weekly-limit",
)


def _scope_rank(scope: str) -> int:
    return 1 if scope == "project" else 0


def _freeze_pattern(pattern: list[Any]) -> tuple[Any, ...]:
    out: list[Any] = []
    for item in pattern:
        if isinstance(item, list):
            out.append(tuple(str(x) for x in item))
        else:
            out.append(str(item))
    return tuple(out)


@dataclass(frozen=True)
class ExtractRequest:
    """Parameters governing vendor harness extraction.

    Semantics:
    - If ``project_dir is None``: extract ALL ``HARNESS_PARTS`` from user level.
    - If ``project_dir is not None``: extract ALL ``HARNESS_PARTS`` from
      ``project_dir``, PLUS only the parts listed in ``include_user`` from user
      level (empty tuple = project-only; ``HARNESS_PARTS`` = all user parts;
      subset = selective user parts).
    """

    vendor: str
    project_dir: Path | None = None
    include_user: tuple[str, ...] = ()
    claude_home: Path = field(default_factory=lambda: Path.home() / ".claude")
    gemini_home: Path = field(default_factory=lambda: Path.home() / ".gemini")
    agents_home: Path = field(default_factory=lambda: Path.home() / ".agents")

    def __post_init__(self) -> None:
        if self.vendor not in ("claude", "agy", "both"):
            raise ValueError(f"Unsupported vendor: {self.vendor!r}")
        if self.project_dir is not None and not isinstance(self.project_dir, Path):
            object.__setattr__(self, "project_dir", Path(self.project_dir))
        if not isinstance(self.claude_home, Path):
            object.__setattr__(self, "claude_home", Path(self.claude_home))
        if not isinstance(self.gemini_home, Path):
            object.__setattr__(self, "gemini_home", Path(self.gemini_home))
        if not isinstance(self.agents_home, Path):
            object.__setattr__(self, "agents_home", Path(self.agents_home))
        normalized_parts = tuple(self.include_user)
        invalid = [p for p in normalized_parts if p not in HARNESS_PARTS]
        if invalid:
            raise ValueError(
                f"Unknown harness part(s): {', '.join(invalid)}. "
                f"Valid parts: {', '.join(HARNESS_PARTS)}"
            )
        object.__setattr__(self, "include_user", normalized_parts)

    def wants_user_part(self, part: str) -> bool:
        """Return True when ``part`` should be extracted from user-level config."""
        if part not in HARNESS_PARTS:
            raise ValueError(f"Unknown harness part: {part!r}")
        if self.project_dir is None:
            return True
        return part in self.include_user

    def wants_project_part(self, part: str) -> bool:
        """Return True when ``part`` should be extracted from project-level config."""
        if part not in HARNESS_PARTS:
            raise ValueError(f"Unknown harness part: {part!r}")
        return self.project_dir is not None

    def effective_user_parts(self) -> tuple[str, ...]:
        """Return the tuple of user-level parts active for this request."""
        if self.project_dir is None:
            return HARNESS_PARTS
        return self.include_user


@dataclass
class InstructionBlock:
    source: str
    scope: str  # "user" | "project"
    title: str
    content: str


@dataclass
class SkillRef:
    name: str
    source_path: Path
    scope: str  # "user" | "project"
    vendor: str


@dataclass
class AgentSpec:
    name: str
    description: str
    developer_instructions: str
    model: str | None = None
    reasoning_effort: str | None = None
    features: dict[str, bool] = field(default_factory=dict)
    source: str = ""
    scope: str = "user"


@dataclass
class RuleSpec:
    pattern: list[str | list[str]]
    decision: str  # "allow" | "prompt" | "forbidden"
    justification: str = ""
    match: list[str] = field(default_factory=list)
    not_match: list[str] = field(default_factory=list)
    source: str = ""
    scope: str = "user"


@dataclass
class BashGuardRule:
    """Mid-command glob/regex deny rule enforced via PreToolUse(Bash) hook."""

    pattern: str
    reason: str
    source: str = ""
    scope: str = "user"
    is_regex: bool = False


@dataclass
class HookSpec:
    event: str
    matcher: str | None = None
    command: str = ""
    timeout: int = 5
    status_message: str | None = None
    source: str = ""
    scope: str = "user"
    builtin_script: str | None = None


@dataclass
class McpServerSpec:
    name: str
    transport: str  # "stdio" | "http"
    command: str | None = None
    args: list[str] = field(default_factory=list)
    url: str | None = None
    cwd: str | None = None
    env_vars: list[str] = field(default_factory=list)
    env_http_headers: dict[str, str] = field(default_factory=dict)
    bearer_token_env_var: str | None = None
    enabled_tools: list[str] = field(default_factory=list)
    disabled_tools: list[str] = field(default_factory=list)
    enabled: bool = True
    source: str = ""
    scope: str = "user"


@dataclass
class TuiSpec:
    theme: str | None = None
    status_line: list[str] = field(default_factory=list)
    use_custom_statusline: bool = False


@dataclass
class UnmappedItem:
    vendor: str
    scope: str
    category: str
    item: str
    reason: str


@dataclass
class HarnessSpec:
    """Aggregated vendor-neutral harness specification targeting Codex 0.174.0."""

    instructions: list[InstructionBlock] = field(default_factory=list)
    skills: list[SkillRef] = field(default_factory=list)
    agents: list[AgentSpec] = field(default_factory=list)
    rules: list[RuleSpec] = field(default_factory=list)
    bash_guards: list[BashGuardRule] = field(default_factory=list)
    hooks: list[HookSpec] = field(default_factory=list)
    mcp_servers: list[McpServerSpec] = field(default_factory=list)
    tui: TuiSpec = field(default_factory=TuiSpec)
    unmapped: list[UnmappedItem] = field(default_factory=list)
    model: str | None = None
    reasoning_effort: str | None = None
    approval_policy: str | None = None
    sandbox_mode: str | None = None
    web_search: str | None = None
    features: dict[str, bool] = field(default_factory=dict)
    caveman_mode: str | None = None

    def normalized(self) -> HarnessSpec:
        """Return a deduplicated, precedence-normalized copy of this spec."""
        return HarnessSpec().merge(self)

    def merge(self, other: HarnessSpec) -> HarnessSpec:
        """Merge ``other`` into ``self`` returning a new ``HarnessSpec``.

        Precedence rules:
        - ``skills``, ``agents``, ``mcp_servers``: ``scope == "project"`` overrides
          ``scope == "user"`` on name collisions; within the same scope, ``other``
          (later) overrides ``self`` (earlier).
        - ``instructions``: concatenate ``user`` blocks first, then ``project``
          blocks, deduplicating identical normalized ``(title, content)`` pairs.
        - ``rules``: deduplicate by ``(decision, pattern)``, preferring project
          scope and preserving order.
        - ``bash_guards``: deduplicate by ``pattern``, preferring project scope.
        - ``hooks``: deduplicate by ``(event, matcher, builtin_script, command)``.
        - ``tui``: preserve non-None theme (``other`` wins if set), merge status
          line items without duplicates, OR ``use_custom_statusline``.
        - ``unmapped``: concatenate and deduplicate.
        """
        # 1. Instructions: user -> project, deduplicated
        user_instr: list[InstructionBlock] = []
        proj_instr: list[InstructionBlock] = []
        seen_instr: set[tuple[str, str]] = set()
        for block in (*self.instructions, *other.instructions):
            content = block.content.strip()
            if not content:
                continue
            key = (block.title.strip(), content)
            if key in seen_instr:
                continue
            seen_instr.add(key)
            cleaned = InstructionBlock(
                source=block.source,
                scope=block.scope,
                title=block.title.strip(),
                content=content,
            )
            if block.scope == "project":
                proj_instr.append(cleaned)
            else:
                user_instr.append(cleaned)

        # 2. Skills: project overrides user on name collision; later overrides same scope
        skills_map: dict[str, SkillRef] = {}
        for skill in (*self.skills, *other.skills):
            existing = skills_map.get(skill.name)
            if existing is None or _scope_rank(skill.scope) >= _scope_rank(existing.scope):
                skills_map[skill.name] = skill

        # 3. Agents: project overrides user on name collision; later overrides same scope
        agents_map: dict[str, AgentSpec] = {}
        for agent in (*self.agents, *other.agents):
            existing = agents_map.get(agent.name)
            if existing is None or _scope_rank(agent.scope) >= _scope_rank(existing.scope):
                agents_map[agent.name] = agent

        # 4. MCP servers: project overrides user on name collision; later overrides same scope
        mcp_map: dict[str, McpServerSpec] = {}
        for srv in (*self.mcp_servers, *other.mcp_servers):
            existing = mcp_map.get(srv.name)
            if existing is None or _scope_rank(srv.scope) >= _scope_rank(existing.scope):
                mcp_map[srv.name] = srv

        # 5. Rules: deduplicate by (decision, frozen pattern); project wins on collision
        rules_map: dict[tuple[str, tuple[Any, ...]], RuleSpec] = {}
        for rule in (*self.rules, *other.rules):
            if not rule.pattern:
                continue
            rkey = (rule.decision, _freeze_pattern(rule.pattern))
            existing = rules_map.get(rkey)
            if existing is None or _scope_rank(rule.scope) >= _scope_rank(existing.scope):
                rules_map[rkey] = rule

        # 6. Bash guards: deduplicate by (pattern, is_regex); project wins on collision
        guards_map: dict[tuple[str, bool], BashGuardRule] = {}
        for guard in (*self.bash_guards, *other.bash_guards):
            if not guard.pattern:
                continue
            gkey = (guard.pattern, bool(guard.is_regex))
            existing = guards_map.get(gkey)
            if existing is None or _scope_rank(guard.scope) >= _scope_rank(existing.scope):
                guards_map[gkey] = guard

        # 7. Hooks: deduplicate by (event, matcher, builtin_script, command)
        hooks_map: dict[tuple[str, str, str, str], HookSpec] = {}
        for hook in (*self.hooks, *other.hooks):
            hkey = (
                hook.event,
                hook.matcher or "",
                hook.builtin_script or "",
                hook.command.strip(),
            )
            existing = hooks_map.get(hkey)
            if existing is None or _scope_rank(hook.scope) >= _scope_rank(existing.scope):
                hooks_map[hkey] = hook

        # 8. TUI
        merged_status_line: list[str] = []
        for item in (*self.tui.status_line, *other.tui.status_line):
            if item not in merged_status_line:
                merged_status_line.append(item)
        merged_tui = TuiSpec(
            theme=other.tui.theme if other.tui.theme is not None else self.tui.theme,
            status_line=merged_status_line,
            use_custom_statusline=(
                self.tui.use_custom_statusline or other.tui.use_custom_statusline
            ),
        )

        # 9. Unmapped items
        unmapped_list: list[UnmappedItem] = []
        seen_unmapped: set[tuple[str, str, str, str, str]] = set()
        for u in (*self.unmapped, *other.unmapped):
            ukey = (u.vendor, u.scope, u.category, u.item, u.reason)
            if ukey not in seen_unmapped:
                seen_unmapped.add(ukey)
                unmapped_list.append(u)

        # 10. Scalar overrides & features
        merged_features = dict(self.features)
        merged_features.update(other.features)

        return HarnessSpec(
            instructions=[*user_instr, *proj_instr],
            skills=list(skills_map.values()),
            agents=list(agents_map.values()),
            rules=list(rules_map.values()),
            bash_guards=list(guards_map.values()),
            hooks=list(hooks_map.values()),
            mcp_servers=list(mcp_map.values()),
            tui=merged_tui,
            unmapped=unmapped_list,
            model=other.model if other.model is not None else self.model,
            reasoning_effort=(
                other.reasoning_effort
                if other.reasoning_effort is not None
                else self.reasoning_effort
            ),
            approval_policy=(
                other.approval_policy
                if other.approval_policy is not None
                else self.approval_policy
            ),
            sandbox_mode=(
                other.sandbox_mode
                if other.sandbox_mode is not None
                else self.sandbox_mode
            ),
            web_search=(
                other.web_search if other.web_search is not None else self.web_search
            ),
            features=merged_features,
            caveman_mode=(
                other.caveman_mode
                if other.caveman_mode is not None
                else self.caveman_mode
            ),
        )
