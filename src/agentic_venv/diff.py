"""Semantic two-plane snapshot diff engine for `.avenv` archives and LoadedAvenv objects."""

from __future__ import annotations

from contextlib import ExitStack
import hashlib
import json
from pathlib import Path, PurePosixPath
import tempfile
from typing import Any

from agentic_venv.archive import LoadedAvenv, read_avenv_archive
from agentic_venv.models import (
    EnvironmentBundle,
    GitBundleMeta,
    HookItem,
    MCPServerItem,
    MemoryItem,
    PermissionProfile,
    PluginItem,
    RuleItem,
    SessionIR,
    SkillItem,
    SubagentItem,
    TaskChecklistItem,
)


def _map_diff(map_a: dict[str, Any], map_b: dict[str, Any]) -> dict[str, Any]:
    keys_a = set(map_a.keys())
    keys_b = set(map_b.keys())
    added = sorted(keys_b - keys_a)
    removed = sorted(keys_a - keys_b)
    modified = sorted(k for k in (keys_a & keys_b) if map_a[k] != map_b[k])
    return {
        "added": added,
        "removed": removed,
        "modified": modified,
        "changed": bool(added or removed or modified),
    }


def _embedded_prefix_digest(embedded_files: dict[str, bytes], prefix: str) -> str:
    h = hashlib.sha256()
    for k in sorted(embedded_files):
        if k == prefix or k.startswith(prefix + "/"):
            file_sha = hashlib.sha256(embedded_files[k]).hexdigest()
            h.update(f"{k}\0{file_sha}\n".encode("utf-8"))
    return h.hexdigest()


def _rules_map(h: EnvironmentBundle | None) -> dict[str, Any]:
    if h is None:
        return {}
    out: dict[str, Any] = {}
    for r in h.rules:
        key = f"{r.rel_dir}/{r.logical_name}" if r.rel_dir else r.logical_name
        out[key] = (r.body_markdown, r.sha256, r.trigger, tuple(r.globs), r.source_scope, r.description)
    return out


def _skills_map(h: EnvironmentBundle | None, embedded: dict[str, bytes]) -> dict[str, Any]:
    if h is None:
        return {}
    out: dict[str, Any] = {}
    for s in h.skills:
        out[s.name] = (
            s.body_markdown,
            s.description,
            s.sha256,
            s.scope,
            s.disable_model_invocation,
            s.user_invocable,
            _embedded_prefix_digest(embedded, f"skills/{s.name}"),
        )
    return out


def _agents_map(h: EnvironmentBundle | None) -> dict[str, Any]:
    if h is None:
        return {}
    out: dict[str, Any] = {}
    for a in h.subagents:
        out[a.name] = (
            a.body_markdown,
            a.description,
            a.sha256,
            a.scope,
            tuple(a.tools) if a.tools is not None else None,
            tuple(a.disallowed_tools),
            a.model,
            a.permission_mode,
        )
    return out


def _plugins_map(h: EnvironmentBundle | None, embedded: dict[str, bytes]) -> dict[str, Any]:
    if h is None:
        return {}
    out: dict[str, Any] = {}
    for p in h.plugins:
        ser_skills = tuple(
            (
                s.name,
                s.body_markdown,
                s.description,
                s.sha256,
                s.scope,
                s.disable_model_invocation,
                s.user_invocable,
            )
            for s in p.skills
        )
        ser_hooks = tuple(
            (
                hk.event,
                hk.matcher,
                hk.handler_type,
                hk.command,
                hk.prompt,
                hk.url,
                tuple(sorted(hk.headers.items())),
                tuple(hk.allowed_env_vars),
                hk.timeout_sec,
                hk.on_failure,
                hk.sha256,
            )
            for hk in p.hooks
        )
        ser_mcp = tuple(
            (
                m.name,
                m.scope,
                m.transport,
                m.command,
                tuple(m.args),
                m.url,
                tuple(sorted(m.env.items())),
                tuple(m.env_vars_passthrough),
                tuple(sorted(m.headers.items())),
                m.bearer_token_env_var,
            )
            for m in p.mcp_servers
        )
        out[p.name] = (
            p.rules_markdown,
            p.sha256,
            p.scope,
            ser_skills,
            ser_hooks,
            ser_mcp,
            _embedded_prefix_digest(embedded, f"plugins/{p.name}"),
        )
    return out


def _hooks_map(h: EnvironmentBundle | None, embedded: dict[str, bytes] | None = None) -> dict[str, Any]:
    emb = embedded or {}
    hook_emb_digests = {
        k: hashlib.sha256(emb[k]).hexdigest()
        for k in sorted(emb)
        if k == "hooks" or k.startswith("hooks/")
    }
    if h is None:
        return dict(hook_emb_digests)
    out: dict[str, Any] = {}
    matched_emb_keys: set[str] = set()
    for idx, hk in enumerate(h.hooks):
        target_id = hk.command or hk.url or hk.prompt[:48] or str(idx)
        base_k = f"{hk.event}[{hk.matcher or '*'}]:{hk.handler_type}:{target_id}"
        k = base_k if base_k not in out else f"{base_k}#{idx}"
        cmd_emb: list[tuple[str, str]] = []
        if hk.command:
            for ek, edig in hook_emb_digests.items():
                rel = ek[len("hooks/") :] if ek.startswith("hooks/") else ek
                if rel and (rel in hk.command or PurePosixPath(rel).name in hk.command):
                    cmd_emb.append((ek, edig))
                    matched_emb_keys.add(ek)
        out[k] = (
            hk.command,
            hk.prompt,
            hk.url,
            tuple(sorted(hk.headers.items())),
            tuple(hk.allowed_env_vars),
            hk.timeout_sec,
            hk.on_failure,
            hk.sha256,
            tuple(cmd_emb),
        )
    for ek, edig in hook_emb_digests.items():
        if ek not in matched_emb_keys:
            out[ek] = edig
    return out


def _mcp_map(h: EnvironmentBundle | None) -> dict[str, Any]:
    if h is None:
        return {}
    out: dict[str, Any] = {}
    for m in h.mcp_servers:
        out[m.name] = (
            m.scope,
            m.transport,
            m.command,
            tuple(m.args),
            m.url,
            tuple(sorted(m.env.items())),
            tuple(m.env_vars_passthrough),
            tuple(sorted(m.headers.items())),
            m.bearer_token_env_var,
        )
    return out


def _permissions_diff(h_a: EnvironmentBundle | None, h_b: EnvironmentBundle | None) -> dict[str, Any]:
    p_a = h_a.permissions if h_a is not None else PermissionProfile()
    p_b = h_b.permissions if h_b is not None else PermissionProfile()
    rules_a = {f"{r.decision}:{r.kind}:{r.target_expr}" + ("(re)" if r.is_regex else "") for r in p_a.rules}
    rules_b = {f"{r.decision}:{r.kind}:{r.target_expr}" + ("(re)" if r.is_regex else "") for r in p_b.rules}
    added = sorted(rules_b - rules_a)
    removed = sorted(rules_a - rules_b)
    modified: list[str] = []
    if p_a.tier != p_b.tier:
        modified.append(f"tier({p_a.tier}->{p_b.tier})")
    if p_a.network_restricted != p_b.network_restricted:
        modified.append(f"network_restricted({p_a.network_restricted}->{p_b.network_restricted})")
    if sorted(p_a.additional_dirs) != sorted(p_b.additional_dirs):
        modified.append("additional_dirs")
    return {
        "tier_a": p_a.tier,
        "tier_b": p_b.tier,
        "added": added,
        "removed": removed,
        "modified": modified,
        "changed": bool(added or removed or modified),
    }


def _memories_map(h: EnvironmentBundle | None) -> dict[str, Any]:
    if h is None:
        return {}
    out: dict[str, Any] = {}
    counts: dict[str, int] = {}
    for m in h.memories:
        counts[m.logical_name] = counts.get(m.logical_name, 0) + 1
    for m in h.memories:
        prefix = f"{m.agent_name}/" if m.agent_name else ""
        key = f"{m.scope}:{prefix}{m.logical_name}" if counts[m.logical_name] > 1 else f"{prefix}{m.logical_name}"
        out[key] = (m.content, m.sha256, m.kind, m.scope)
    return out


def _tasks_map(h: EnvironmentBundle | None, c: SessionIR | None) -> dict[str, Any]:
    items: list[TaskChecklistItem] = c.tasks if c is not None else (h.tasks if h is not None else [])
    plan = c.plan_markdown if (c is not None and c.plan_markdown is not None) else (h.plan_markdown if h is not None else None)
    out: dict[str, Any] = {}
    for t in items:
        out[t.item_id] = (t.subject, t.description, t.status, tuple(t.blocked_by))
    if plan is not None:
        out["__plan_markdown__"] = plan
    return out


def _turns_diff(c_a: SessionIR | None, c_b: SessionIR | None) -> dict[str, Any]:
    turns_a = c_a.turns if c_a is not None else []
    turns_b = c_b.turns if c_b is not None else []
    cp_a = [cp.summary_text for cp in c_a.compaction_checkpoints] if c_a is not None else []
    cp_b = [cp.summary_text for cp in c_b.compaction_checkpoints] if c_b is not None else []

    def _turn_sig(turn: Any) -> str:
        payload = {
            "user_kind": turn.user_kind,
            "user_text": turn.user_text,
            "steps": [s.model_dump(mode="json") for s in turn.steps],
        }
        return json.dumps(payload, sort_keys=True, separators=(",", ":"))

    common = min(len(turns_a), len(turns_b))
    modified = [f"turn[{i}]" for i in range(common) if _turn_sig(turns_a[i]) != _turn_sig(turns_b[i])]
    added = [f"turn[{i}]" for i in range(common, len(turns_b))]
    removed = [f"turn[{i}]" for i in range(common, len(turns_a))]
    cp_changed = cp_a != cp_b
    if cp_changed:
        modified.append("compaction_checkpoints")
    return {
        "count_a": len(turns_a),
        "count_b": len(turns_b),
        "delta": len(turns_b) - len(turns_a),
        "added": added,
        "removed": removed,
        "modified": modified,
        "changed": bool(added or removed or modified or cp_changed),
    }


def _file_sha256_or_empty(d: Path | None, name: str) -> str:
    if d is None:
        return ""
    p = d / name
    if not p.is_file():
        return ""
    return hashlib.sha256(p.read_bytes()).hexdigest()


def _git_diff(a: LoadedAvenv, b: LoadedAvenv) -> dict[str, Any]:
    ga: GitBundleMeta | None = a.git_meta
    gb: GitBundleMeta | None = b.git_meta
    patch_sig_a = (
        _file_sha256_or_empty(a.git_dir, "staged.patch"),
        _file_sha256_or_empty(a.git_dir, "unstaged.patch"),
        _file_sha256_or_empty(a.git_dir, "untracked.tar"),
    )
    patch_sig_b = (
        _file_sha256_or_empty(b.git_dir, "staged.patch"),
        _file_sha256_or_empty(b.git_dir, "unstaged.patch"),
        _file_sha256_or_empty(b.git_dir, "untracked.tar"),
    )
    dirty_patches_changed = patch_sig_a != patch_sig_b
    meta_changed = ga != gb
    return {
        "present_a": ga is not None,
        "present_b": gb is not None,
        "branch_a": ga.branch if ga else None,
        "branch_b": gb.branch if gb else None,
        "head_a": ga.head_sha if ga else None,
        "head_b": gb.head_sha if gb else None,
        "porcelain_digest_a": ga.porcelain_v2_digest if ga else "",
        "porcelain_digest_b": gb.porcelain_v2_digest if gb else "",
        "dirty_patches_changed": dirty_patches_changed,
        "changed": bool(meta_changed or dirty_patches_changed),
    }


def _resolve_loaded(item: str | Path | LoadedAvenv, stack: ExitStack) -> LoadedAvenv:
    if isinstance(item, LoadedAvenv):
        return item
    path = Path(item)
    tmp_dir = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="avenv-diff-")))
    return read_avenv_archive(path, tmp_dir)


def diff_snapshots(
    path_or_loaded_a: str | Path | LoadedAvenv,
    path_or_loaded_b: str | Path | LoadedAvenv,
) -> dict[str, Any]:
    """Compute semantic diff across two `.avenv` snapshots across harness and content planes."""
    with ExitStack() as stack:
        a = _resolve_loaded(path_or_loaded_a, stack)
        b = _resolve_loaded(path_or_loaded_b, stack)

        changes: dict[str, Any] = {
            "rules": _map_diff(_rules_map(a.harness_ir), _rules_map(b.harness_ir)),
            "skills": _map_diff(
                _skills_map(a.harness_ir, a.embedded_files),
                _skills_map(b.harness_ir, b.embedded_files),
            ),
            "agents": _map_diff(_agents_map(a.harness_ir), _agents_map(b.harness_ir)),
            "plugins": _map_diff(
                _plugins_map(a.harness_ir, a.embedded_files),
                _plugins_map(b.harness_ir, b.embedded_files),
            ),
            "hooks": _map_diff(
                _hooks_map(a.harness_ir, a.embedded_files),
                _hooks_map(b.harness_ir, b.embedded_files),
            ),
            "mcp_servers": _map_diff(_mcp_map(a.harness_ir), _mcp_map(b.harness_ir)),
            "permissions": _permissions_diff(a.harness_ir, b.harness_ir),
            "memories": _map_diff(_memories_map(a.harness_ir), _memories_map(b.harness_ir)),
            "tasks": _map_diff(_tasks_map(a.harness_ir, a.content_ir), _tasks_map(b.harness_ir, b.content_ir)),
            "turns": _turns_diff(a.content_ir, b.content_ir),
            "git": _git_diff(a, b),
        }

        digest_a = a.manifest.bundle_sha256
        digest_b = b.manifest.bundle_sha256
        digest_equal = digest_a == digest_b
        has_changes = any(bool(sec.get("changed")) for sec in changes.values())

        return {
            "digest_a": digest_a,
            "digest_b": digest_b,
            "digest_equal": digest_equal,
            "has_changes": has_changes,
            "changes": changes,
        }


def format_diff_report(diff: dict[str, Any]) -> str:
    """Format a human-readable semantic diff summary."""
    dig_a = str(diff.get("digest_a", ""))[:12]
    dig_b = str(diff.get("digest_b", ""))[:12]
    lines = [f"Snapshot A: {dig_a}", f"Snapshot B: {dig_b}"]

    if not diff.get("has_changes") and diff.get("digest_equal"):
        lines.append("No differences (digests identical).")
        return "\n".join(lines)
    if not diff.get("has_changes"):
        lines.append("No semantic differences.")
        return "\n".join(lines)

    changes = diff.get("changes", {})
    for cat in (
        "rules",
        "skills",
        "agents",
        "plugins",
        "hooks",
        "mcp_servers",
        "permissions",
        "memories",
        "tasks",
    ):
        sec = changes.get(cat, {})
        if not sec.get("changed"):
            continue
        lines.append(f"[{cat}]")
        for item in sec.get("added", []):
            lines.append(f"  + {item}")
        for item in sec.get("removed", []):
            lines.append(f"  - {item}")
        for item in sec.get("modified", []):
            lines.append(f"  ~ {item}")

    turns_sec = changes.get("turns", {})
    if turns_sec.get("changed"):
        lines.append(
            f"[turns] {turns_sec.get('count_a', 0)} -> {turns_sec.get('count_b', 0)} "
            f"(delta {turns_sec.get('delta', 0):+d})"
        )
        for item in turns_sec.get("added", []):
            lines.append(f"  + {item}")
        for item in turns_sec.get("removed", []):
            lines.append(f"  - {item}")
        for item in turns_sec.get("modified", []):
            lines.append(f"  ~ {item}")

    git_sec = changes.get("git", {})
    if git_sec.get("changed"):
        lines.append(
            f"[git] branch {git_sec.get('branch_a')} -> {git_sec.get('branch_b')}, "
            f"HEAD {(git_sec.get('head_a') or 'none')[:12]} -> {(git_sec.get('head_b') or 'none')[:12]}"
        )
        if git_sec.get("dirty_patches_changed"):
            lines.append("  ~ dirty worktree patches modified")

    return "\n".join(lines)
