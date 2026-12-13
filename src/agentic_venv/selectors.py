"""Part token parsing and scope/part IR filtering for agentic-venv."""

from __future__ import annotations

from collections.abc import Sequence

from agentic_venv.models import (
    AgenticVenvError,
    EnvironmentBundle,
    ExitCode,
    MemoryItem,
    PermissionProfile,
    ScopeMode,
    SessionIR,
    SnapshotMode,
)

HARNESS_PARTS: frozenset[str] = frozenset(
    {"rules", "skills", "agents", "plugins", "hooks", "mcp", "permissions", "project_memory"}
)
CONTENT_PARTS: frozenset[str] = frozenset(
    {"transcript", "tasks", "session_memory", "worktree"}
)
ALL_PARTS: frozenset[str] = HARNESS_PARTS | CONTENT_PARTS


def _default_parts_for_mode(default_mode: SnapshotMode) -> set[str]:
    if default_mode == "harness":
        return set(HARNESS_PARTS)
    if default_mode == "content":
        return set(CONTENT_PARTS)
    if default_mode == "both":
        return set(ALL_PARTS)
    raise AgenticVenvError(
        "ERR_INVALID_PART",
        f"Unknown snapshot mode '{default_mode}'.",
        ExitCode.PREFLIGHT_BLOCKED,
    )


def parse_part_tokens(
    raw: str | Sequence[str] | None,
    default_mode: SnapshotMode = "both",
) -> set[str]:
    """Expand comma-separated / sequence part tokens into canonical part names."""
    if raw is None:
        return _default_parts_for_mode(default_mode)
    if isinstance(raw, str):
        if not raw.strip():
            return _default_parts_for_mode(default_mode)
        chunks = [raw]
    else:
        if len(raw) == 0:
            return _default_parts_for_mode(default_mode)
        chunks = list(raw)

    tokens = [tok.strip() for chunk in chunks for tok in chunk.split(",") if tok.strip()]
    if not tokens:
        raise AgenticVenvError(
            "ERR_INVALID_PART",
            "Part selector resolved to zero tokens.",
            ExitCode.PREFLIGHT_BLOCKED,
        )

    expanded: set[str] = set()
    for tok in tokens:
        if tok == "all":
            expanded.update(ALL_PARTS)
        elif tok == "harness":
            expanded.update(HARNESS_PARTS)
        elif tok == "content":
            expanded.update(CONTENT_PARTS)
        elif tok == "memory":
            expanded.update({"project_memory", "session_memory"})
        elif tok in ALL_PARTS:
            expanded.add(tok)
        else:
            valid = ", ".join(sorted([*ALL_PARTS, "all", "harness", "content", "memory"]))
            raise AgenticVenvError(
                "ERR_INVALID_PART",
                f"Unknown part token '{tok}'. Valid tokens: {valid}",
                ExitCode.PREFLIGHT_BLOCKED,
            )
    return expanded


def _filter_memories(
    memories: Sequence[MemoryItem],
    proj_parts: set[str],
    usr_parts: set[str],
) -> list[MemoryItem]:
    kept: list[MemoryItem] = []
    for mem in memories:
        if mem.scope == "session":
            if "session_memory" in proj_parts:
                kept.append(mem.model_copy(deep=True))
        elif mem.scope == "global":
            if "project_memory" in usr_parts:
                kept.append(mem.model_copy(deep=True))
        else:
            if "project_memory" in proj_parts:
                kept.append(mem.model_copy(deep=True))
    return kept


def filter_environment_bundle(
    bundle: EnvironmentBundle,
    parts: set[str],
    scope: ScopeMode,
    user_parts: set[str] | None = None,
) -> EnvironmentBundle:
    """Filter an EnvironmentBundle by scope ('empty'|'project'|'user'|'both') and part tokens."""
    if scope not in ("empty", "project", "user", "both"):
        raise AgenticVenvError(
            "ERR_INVALID_ARGUMENTS",
            f"Invalid scope '{scope}'.",
            ExitCode.PREFLIGHT_BLOCKED,
        )

    if scope == "empty":
        proj_parts: set[str] = set()
        usr_parts: set[str] = set()
    elif scope == "project":
        proj_parts = set(parts)
        usr_parts = set()
    elif scope == "user":
        proj_parts = set()
        usr_parts = set(parts & user_parts) if user_parts is not None else set(parts)
    else:  # scope == "both"
        proj_parts = set(parts)
        usr_parts = (set(parts) & set(user_parts)) if user_parts is not None else set(parts)

    rules = [
        r.model_copy(deep=True)
        for r in bundle.rules
        if (
            (r.source_scope in ("global", "global_user") and "rules" in usr_parts)
            or (r.source_scope not in ("global", "global_user") and "rules" in proj_parts)
        )
    ]
    skills = [
        s.model_copy(deep=True)
        for s in bundle.skills
        if (
            (s.scope == "global" and "skills" in usr_parts)
            or (s.scope != "global" and "skills" in proj_parts)
        )
    ]
    subagents = [
        a.model_copy(deep=True)
        for a in bundle.subagents
        if (
            (a.scope == "global" and "agents" in usr_parts)
            or (a.scope != "global" and "agents" in proj_parts)
        )
    ]
    def keep_plugin(p: Any) -> bool:
        return (p.scope == "global" and "plugins" in usr_parts) or (
            p.scope != "global" and "plugins" in proj_parts
        )

    plugins = [p.model_copy(deep=True) for p in bundle.plugins if keep_plugin(p)]
    dropped_plugin_roots = {p.source_dir for p in bundle.plugins if p.source_dir and not keep_plugin(p)}
    hooks = (
        [
            h.model_copy(deep=True)
            for h in bundle.hooks
            if not (h.plugin_root_dir and h.plugin_root_dir in dropped_plugin_roots)
        ]
        if "hooks" in proj_parts
        else []
    )
    mcp_servers = [
        m.model_copy(deep=True)
        for m in bundle.mcp_servers
        if (
            (m.scope == "global_user" and "mcp" in usr_parts)
            or (m.scope != "global_user" and "mcp" in proj_parts)
        )
    ]
    permissions = (
        bundle.permissions.model_copy(deep=True)
        if "permissions" in proj_parts
        else PermissionProfile()
    )
    memories = _filter_memories(bundle.memories, proj_parts, usr_parts)
    tasks = [t.model_copy(deep=True) for t in bundle.tasks] if "tasks" in proj_parts else []
    plan_markdown = (
        bundle.plan_markdown
        if ("tasks" in proj_parts or "session_memory" in proj_parts)
        else None
    )

    return bundle.model_copy(
        deep=True,
        update={
            "tasks": tasks,
            "plan_markdown": plan_markdown,
            "rules": rules,
            "memories": memories,
            "skills": skills,
            "subagents": subagents,
            "plugins": plugins,
            "hooks": hooks,
            "mcp_servers": mcp_servers,
            "permissions": permissions,
        },
    )


def filter_session_ir(ir: SessionIR, parts: set[str]) -> SessionIR:
    """Filter SessionIR transcript turns, compaction checkpoints, and task checklist by parts."""
    keep_tx = "transcript" in parts
    keep_tasks = "tasks" in parts
    keep_plan = keep_tx or keep_tasks or ("session_memory" in parts)
    return ir.model_copy(
        deep=True,
        update={
            "turns": [t.model_copy(deep=True) for t in ir.turns] if keep_tx else [],
            "archival_pre_compaction_turns": (
                [t.model_copy(deep=True) for t in ir.archival_pre_compaction_turns] if keep_tx else []
            ),
            "compaction_checkpoints": (
                [c.model_copy(deep=True) for c in ir.compaction_checkpoints] if keep_tx else []
            ),
            "tasks": [t.model_copy(deep=True) for t in ir.tasks] if keep_tasks else [],
            "plan_markdown": ir.plan_markdown if keep_plan else None,
        },
    )
