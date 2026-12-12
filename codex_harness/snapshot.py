"""Portable single-file .harness.json serialization, hashing, materialization, and diffing."""

from __future__ import annotations

import datetime
import hashlib
import json
import os
from pathlib import Path
from typing import Any

from codex_harness.models import (
    AgentSpec,
    BashGuardRule,
    HarnessSpec,
    HookSpec,
    InstructionBlock,
    McpServerSpec,
    RuleSpec,
    SkillRef,
    TuiSpec,
    UnmappedItem,
)

SCHEMA_VERSION = 1

_SKIP_DIR_NAMES = frozenset({"__pycache__", ".git", ".hg", ".svn", "node_modules"})
_SKIP_FILE_NAMES = frozenset({".DS_Store", "Thumbs.db"})


def _canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def compute_digest(
    spec_dict: dict[str, Any],
    embedded_skills: dict[str, dict[str, str]] | None = None,
) -> str:
    """Compute a deterministic SHA-256 hex digest excluding volatile timestamps.

    Accepts either ``compute_digest(spec_dict, embedded_skills)`` or
    ``compute_digest(payload_dict)``.
    """
    if embedded_skills is not None:
        canonical_target: Any = {
            "spec": spec_dict,
            "embedded_skills": embedded_skills,
        }
    elif "spec" in spec_dict and "embedded_skills" in spec_dict:
        canonical_target = {
            "spec": spec_dict["spec"],
            "embedded_skills": spec_dict["embedded_skills"],
        }
    else:
        canonical_target = {
            k: v for k, v in spec_dict.items() if k != "exported_at"
        }
    raw = _canonical_json(canonical_target).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def spec_to_dict(spec: HarnessSpec) -> dict[str, Any]:
    """Losslessly serialize ``HarnessSpec`` into a JSON-compatible dictionary."""
    return {
        "model": spec.model,
        "reasoning_effort": spec.reasoning_effort,
        "approval_policy": spec.approval_policy,
        "sandbox_mode": spec.sandbox_mode,
        "web_search": spec.web_search,
        "features": dict(sorted(spec.features.items())),
        "caveman_mode": spec.caveman_mode,
        "instructions": [
            {
                "source": b.source,
                "scope": b.scope,
                "title": b.title,
                "content": b.content,
            }
            for b in spec.instructions
        ],
        "skills": [
            {
                "name": s.name,
                "source_path": str(s.source_path),
                "scope": s.scope,
                "vendor": s.vendor,
            }
            for s in spec.skills
        ],
        "agents": [
            {
                "name": a.name,
                "description": a.description,
                "developer_instructions": a.developer_instructions,
                "model": a.model,
                "reasoning_effort": a.reasoning_effort,
                "features": dict(sorted(a.features.items())),
                "source": a.source,
                "scope": a.scope,
            }
            for a in spec.agents
        ],
        "rules": [
            {
                "pattern": r.pattern,
                "decision": r.decision,
                "justification": r.justification,
                "match": list(r.match),
                "not_match": list(r.not_match),
                "source": r.source,
                "scope": r.scope,
            }
            for r in spec.rules
        ],
        "bash_guards": [
            {
                "pattern": g.pattern,
                "reason": g.reason,
                "source": g.source,
                "scope": g.scope,
                "is_regex": bool(g.is_regex),
            }
            for g in spec.bash_guards
        ],
        "hooks": [
            {
                "event": h.event,
                "matcher": h.matcher,
                "command": h.command,
                "timeout": h.timeout,
                "status_message": h.status_message,
                "source": h.source,
                "scope": h.scope,
                "builtin_script": h.builtin_script,
            }
            for h in spec.hooks
        ],
        "mcp_servers": [
            {
                "name": m.name,
                "transport": m.transport,
                "command": m.command,
                "args": list(m.args),
                "url": m.url,
                "cwd": m.cwd,
                "env_vars": list(m.env_vars),
                "env_http_headers": dict(sorted(m.env_http_headers.items())),
                "bearer_token_env_var": m.bearer_token_env_var,
                "enabled_tools": list(m.enabled_tools),
                "disabled_tools": list(m.disabled_tools),
                "enabled": m.enabled,
                "source": m.source,
                "scope": m.scope,
            }
            for m in spec.mcp_servers
        ],
        "tui": {
            "theme": spec.tui.theme,
            "status_line": list(spec.tui.status_line),
            "use_custom_statusline": bool(spec.tui.use_custom_statusline),
        },
        "unmapped": [
            {
                "vendor": u.vendor,
                "scope": u.scope,
                "category": u.category,
                "item": u.item,
                "reason": u.reason,
            }
            for u in spec.unmapped
        ],
    }


def dict_to_spec(data: dict[str, Any]) -> HarnessSpec:
    """Reconstruct a ``HarnessSpec`` from its dictionary representation."""
    if not isinstance(data, dict):
        raise ValueError("Harness snapshot 'spec' must be a JSON object")

    tui_raw = data.get("tui") if isinstance(data.get("tui"), dict) else {}
    return HarnessSpec(
        model=data.get("model"),
        reasoning_effort=data.get("reasoning_effort"),
        approval_policy=data.get("approval_policy"),
        sandbox_mode=data.get("sandbox_mode"),
        web_search=data.get("web_search"),
        features={
            str(k): bool(v) for k, v in (data.get("features") or {}).items()
        },
        caveman_mode=data.get("caveman_mode"),
        instructions=[
            InstructionBlock(
                source=str(b.get("source", "")),
                scope=str(b.get("scope", "user")),
                title=str(b.get("title", "")),
                content=str(b.get("content", "")),
            )
            for b in (data.get("instructions") or [])
        ],
        skills=[
            SkillRef(
                name=str(s["name"]),
                source_path=Path(str(s["source_path"])),
                scope=str(s.get("scope", "user")),
                vendor=str(s.get("vendor", "unknown")),
            )
            for s in (data.get("skills") or [])
        ],
        agents=[
            AgentSpec(
                name=str(a["name"]),
                description=str(a.get("description", "")),
                developer_instructions=str(a.get("developer_instructions", "")),
                model=a.get("model"),
                reasoning_effort=a.get("reasoning_effort"),
                features={
                    str(k): bool(v) for k, v in (a.get("features") or {}).items()
                },
                source=str(a.get("source", "")),
                scope=str(a.get("scope", "user")),
            )
            for a in (data.get("agents") or [])
        ],
        rules=[
            RuleSpec(
                pattern=list(r.get("pattern") or []),
                decision=str(r.get("decision", "prompt")),
                justification=str(r.get("justification", "")),
                match=[str(x) for x in (r.get("match") or [])],
                not_match=[str(x) for x in (r.get("not_match") or [])],
                source=str(r.get("source", "")),
                scope=str(r.get("scope", "user")),
            )
            for r in (data.get("rules") or [])
        ],
        bash_guards=[
            BashGuardRule(
                pattern=str(g["pattern"]),
                reason=str(g.get("reason", "")),
                source=str(g.get("source", "")),
                scope=str(g.get("scope", "user")),
                is_regex=bool(g.get("is_regex", False)),
            )
            for g in (data.get("bash_guards") or [])
        ],
        hooks=[
            HookSpec(
                event=str(h["event"]),
                matcher=h.get("matcher"),
                command=str(h.get("command", "")),
                timeout=int(h.get("timeout", 5)),
                status_message=h.get("status_message"),
                source=str(h.get("source", "")),
                scope=str(h.get("scope", "user")),
                builtin_script=h.get("builtin_script"),
            )
            for h in (data.get("hooks") or [])
        ],
        mcp_servers=[
            McpServerSpec(
                name=str(m["name"]),
                transport=str(m.get("transport", "stdio")),
                command=m.get("command"),
                args=[str(x) for x in (m.get("args") or [])],
                url=m.get("url"),
                cwd=m.get("cwd"),
                env_vars=[str(x) for x in (m.get("env_vars") or [])],
                env_http_headers={
                    str(k): str(v)
                    for k, v in (m.get("env_http_headers") or {}).items()
                },
                bearer_token_env_var=m.get("bearer_token_env_var"),
                enabled_tools=[str(x) for x in (m.get("enabled_tools") or [])],
                disabled_tools=[str(x) for x in (m.get("disabled_tools") or [])],
                enabled=bool(m.get("enabled", True)),
                source=str(m.get("source", "")),
                scope=str(m.get("scope", "user")),
            )
            for m in (data.get("mcp_servers") or [])
        ],
        tui=TuiSpec(
            theme=tui_raw.get("theme"),
            status_line=[str(x) for x in (tui_raw.get("status_line") or [])],
            use_custom_statusline=bool(tui_raw.get("use_custom_statusline", False)),
        ),
        unmapped=[
            UnmappedItem(
                vendor=str(u.get("vendor", "unknown")),
                scope=str(u.get("scope", "user")),
                category=str(u.get("category", "")),
                item=str(u.get("item", "")),
                reason=str(u.get("reason", "")),
            )
            for u in (data.get("unmapped") or [])
        ],
    )


def _collect_embedded_skills(
    spec: HarnessSpec,
    *,
    max_skill_file_bytes: int,
) -> tuple[dict[str, dict[str, str]], list[UnmappedItem]]:
    embedded: dict[str, dict[str, str]] = {}
    notes: list[UnmappedItem] = []

    for skill in spec.skills:
        src = Path(skill.source_path)
        if not src.exists():
            notes.append(
                UnmappedItem(
                    vendor=skill.vendor,
                    scope=skill.scope,
                    category="embedded_skill",
                    item=skill.name,
                    reason=f"Skill source path does not exist: {src}",
                )
            )
            continue

        root_real = Path(os.path.realpath(src))
        files: dict[str, str] = {}

        if root_real.is_file():
            candidates = [(root_real.name, root_real)]
        else:
            candidates = []
            for dirpath, dirnames, filenames in os.walk(root_real):
                dirnames[:] = sorted(
                    d for d in dirnames if d not in _SKIP_DIR_NAMES
                )
                for fname in sorted(filenames):
                    if fname in _SKIP_FILE_NAMES:
                        continue
                    fpath = Path(dirpath) / fname
                    if fpath.is_symlink():
                        target_real = Path(os.path.realpath(fpath))
                        if (
                            target_real != root_real
                            and root_real not in target_real.parents
                        ):
                            notes.append(
                                UnmappedItem(
                                    vendor=skill.vendor,
                                    scope=skill.scope,
                                    category="embedded_skill",
                                    item=f"{skill.name}/{fpath.relative_to(root_real).as_posix()}",
                                    reason="Skipped symlink escaping skill directory",
                                )
                            )
                            continue
                    rel = fpath.relative_to(root_real).as_posix()
                    candidates.append((rel, fpath))

        for rel, fpath in candidates:
            try:
                size = fpath.stat().st_size
            except OSError as exc:
                notes.append(
                    UnmappedItem(
                        vendor=skill.vendor,
                        scope=skill.scope,
                        category="embedded_skill",
                        item=f"{skill.name}/{rel}",
                        reason=f"Unreadable skill file: {exc}",
                    )
                )
                continue

            if size > max_skill_file_bytes:
                notes.append(
                    UnmappedItem(
                        vendor=skill.vendor,
                        scope=skill.scope,
                        category="embedded_skill",
                        item=f"{skill.name}/{rel}",
                        reason=(
                            f"Skipped skill file larger than {max_skill_file_bytes} bytes "
                            f"({size} bytes)"
                        ),
                    )
                )
                continue

            try:
                raw = fpath.read_bytes()
            except OSError as exc:
                notes.append(
                    UnmappedItem(
                        vendor=skill.vendor,
                        scope=skill.scope,
                        category="embedded_skill",
                        item=f"{skill.name}/{rel}",
                        reason=f"Could not read skill file: {exc}",
                    )
                )
                continue

            if b"\x00" in raw:
                notes.append(
                    UnmappedItem(
                        vendor=skill.vendor,
                        scope=skill.scope,
                        category="embedded_skill",
                        item=f"{skill.name}/{rel}",
                        reason="Skipped binary skill file",
                    )
                )
                continue

            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError:
                notes.append(
                    UnmappedItem(
                        vendor=skill.vendor,
                        scope=skill.scope,
                        category="embedded_skill",
                        item=f"{skill.name}/{rel}",
                        reason="Skipped non-UTF-8 skill file",
                    )
                )
                continue

            files[rel] = text

        if files:
            embedded[skill.name] = files

    return embedded, notes


def validate_safe_relpath(rel_path: str) -> Path:
    """Validate that ``rel_path`` is a safe relative path without traversal."""
    if not isinstance(rel_path, str) or not rel_path or "\x00" in rel_path:
        raise ValueError(f"Unsafe embedded skill path: {rel_path!r}")
    normalized = rel_path.replace("\\", "/")
    if normalized.startswith("/"):
        raise ValueError(f"Absolute path not allowed in embedded skill: {rel_path!r}")
    p = Path(normalized)
    if p.is_absolute():
        raise ValueError(f"Absolute path not allowed in embedded skill: {rel_path!r}")
    for part in p.parts:
        if part in {"", ".", ".."} or ":" in part:
            raise ValueError(f"Path traversal not allowed in embedded skill: {rel_path!r}")
    return p


def materialize_embedded_skill(skill_dir: Path, files: dict[str, str]) -> list[Path]:
    """Write embedded skill files safely under ``skill_dir`` (rejecting traversal)."""
    root_resolved = skill_dir.resolve()
    validated: list[tuple[Path, str]] = []
    for rel, content in sorted(files.items()):
        safe_rel = validate_safe_relpath(rel)
        dst = (root_resolved / safe_rel).resolve()
        if root_resolved not in dst.parents:
            raise ValueError(f"Embedded skill path escapes target directory: {rel!r}")
        if not isinstance(content, str):
            raise ValueError(f"Embedded skill content for {rel!r} must be UTF-8 text")
        validated.append((dst, content))

    written: list[Path] = []
    root_resolved.mkdir(parents=True, exist_ok=True)
    for dst, content in validated:
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text(content, encoding="utf-8")
        written.append(dst)
    return written


def save_harness_file(
    spec: HarnessSpec,
    output_path: Path,
    *,
    source_meta: dict[str, Any] | None = None,
    embed_skills: bool = True,
    max_skill_file_bytes: int = 262144,
) -> dict[str, Any]:
    """Serialize ``spec`` into a portable, self-contained ``.harness.json`` file."""
    norm = spec.normalized()
    embedded_skills: dict[str, dict[str, str]] = {}
    if embed_skills:
        embedded_skills, embed_notes = _collect_embedded_skills(
            norm, max_skill_file_bytes=max_skill_file_bytes
        )
        if embed_notes:
            norm = norm.merge(HarnessSpec(unmapped=embed_notes))

    spec_dict = spec_to_dict(norm)
    digest = compute_digest(spec_dict, embedded_skills)

    meta_in = dict(source_meta or {})
    source = {
        "vendor": meta_in.get("vendor", "unknown"),
        "project_dir": (
            str(meta_in["project_dir"])
            if meta_in.get("project_dir") is not None
            else None
        ),
        "include_user": list(meta_in.get("include_user") or ()),
        "exported_at": meta_in.get("exported_at")
        or datetime.datetime.now(datetime.timezone.utc).isoformat(),
    }

    payload: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "digest": digest,
        "source": source,
        "spec": spec_dict,
        "embedded_skills": embedded_skills,
    }

    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(
        json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return payload


def load_harness_file(
    input_path: Path,
) -> tuple[HarnessSpec, dict[str, Any], dict[str, dict[str, str]]]:
    """Load and verify a ``.harness.json`` snapshot file."""
    src = Path(input_path)
    try:
        data = json.loads(src.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"Failed to read harness snapshot {src}: {exc}") from exc

    if not isinstance(data, dict):
        raise ValueError(f"Invalid harness snapshot format in {src}")

    version = data.get("schema_version")
    if version != SCHEMA_VERSION:
        raise ValueError(
            f"Unsupported harness snapshot schema_version={version!r} "
            f"(expected {SCHEMA_VERSION})"
        )

    spec_raw = data.get("spec")
    if not isinstance(spec_raw, dict):
        raise ValueError(f"Missing or invalid 'spec' in {src}")

    raw_embedded = data.get("embedded_skills")
    if raw_embedded is None:
        raw_embedded = {}
    if not isinstance(raw_embedded, dict):
        raise ValueError(f"Invalid 'embedded_skills' in {src}")

    embedded_skills: dict[str, dict[str, str]] = {}
    for skill_name, file_map in raw_embedded.items():
        if not isinstance(file_map, dict):
            raise ValueError(f"Invalid embedded skill map for {skill_name!r}")
        embedded_skills[str(skill_name)] = {
            str(k): str(v) for k, v in file_map.items()
        }

    spec = dict_to_spec(spec_raw)
    stored_digest = str(data.get("digest") or "")
    computed_digest = compute_digest(spec_raw, embedded_skills)

    source_raw = data.get("source") if isinstance(data.get("source"), dict) else {}
    meta: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "vendor": source_raw.get("vendor", "unknown"),
        "project_dir": source_raw.get("project_dir"),
        "include_user": list(source_raw.get("include_user") or ()),
        "exported_at": source_raw.get("exported_at"),
        "digest": stored_digest,
        "computed_digest": computed_digest,
        "digest_verified": bool(stored_digest and stored_digest == computed_digest),
        "snapshot_path": str(src.resolve()),
    }
    return spec, meta, embedded_skills


def _diff_keyed_maps(
    map_a: dict[str, Any], map_b: dict[str, Any]
) -> dict[str, list[str]]:
    keys_a = set(map_a.keys())
    keys_b = set(map_b.keys())
    added = sorted(keys_b - keys_a)
    removed = sorted(keys_a - keys_b)
    changed = sorted(
        k
        for k in (keys_a & keys_b)
        if _canonical_json(map_a[k]) != _canonical_json(map_b[k])
    )
    return {"added": added, "removed": removed, "changed": changed}


def _instruction_key(b: InstructionBlock) -> str:
    label = b.title.strip() or b.source or "untitled"
    return f"{b.scope}:{label}"


def _rule_key(r: RuleSpec) -> str:
    return f"{r.decision}:{_canonical_json(r.pattern)}"


def _hook_key(h: HookSpec) -> str:
    target = h.builtin_script or h.command
    return f"{h.event}:{h.matcher or '*'}:{target}"


def diff_harness_files(path_a: Path, path_b: Path) -> dict[str, Any]:
    """Compare two ``.harness.json`` files for benchmark regression tracking."""
    spec_a, meta_a, emb_a = load_harness_file(path_a)
    spec_b, meta_b, emb_b = load_harness_file(path_b)

    dict_a = spec_to_dict(spec_a)
    dict_b = spec_to_dict(spec_b)

    instr_a = {_instruction_key(b): b.__dict__ for b in spec_a.instructions}
    instr_b = {_instruction_key(b): b.__dict__ for b in spec_b.instructions}

    skills_a = {
        s.name: {
            "scope": s.scope,
            "vendor": s.vendor,
            "source_path": str(s.source_path),
            "embedded": emb_a.get(s.name),
        }
        for s in spec_a.skills
    }
    skills_b = {
        s.name: {
            "scope": s.scope,
            "vendor": s.vendor,
            "source_path": str(s.source_path),
            "embedded": emb_b.get(s.name),
        }
        for s in spec_b.skills
    }

    agents_a = {a["name"]: a for a in dict_a["agents"]}
    agents_b = {a["name"]: a for a in dict_b["agents"]}

    rules_a = {
        _rule_key(r): rd for r, rd in zip(spec_a.rules, dict_a["rules"])
    }
    rules_b = {
        _rule_key(r): rd for r, rd in zip(spec_b.rules, dict_b["rules"])
    }

    guards_a = {
        f"{'re:' if g.get('is_regex') else 'glob:'}{g['pattern']}": g
        for g in dict_a["bash_guards"]
    }
    guards_b = {
        f"{'re:' if g.get('is_regex') else 'glob:'}{g['pattern']}": g
        for g in dict_b["bash_guards"]
    }

    hooks_a = {
        _hook_key(h): hd for h, hd in zip(spec_a.hooks, dict_a["hooks"])
    }
    hooks_b = {
        _hook_key(h): hd for h, hd in zip(spec_b.hooks, dict_b["hooks"])
    }

    mcp_a = {m["name"]: m for m in dict_a["mcp_servers"]}
    mcp_b = {m["name"]: m for m in dict_b["mcp_servers"]}

    tui_a = dict_a["tui"]
    tui_b = dict_b["tui"]

    feat_a = dict(dict_a["features"])
    feat_b = dict(dict_b["features"])
    for scalar in (
        "model",
        "reasoning_effort",
        "approval_policy",
        "sandbox_mode",
        "web_search",
        "caveman_mode",
    ):
        if dict_a.get(scalar) is not None:
            feat_a[f"@{scalar}"] = dict_a[scalar]
        if dict_b.get(scalar) is not None:
            feat_b[f"@{scalar}"] = dict_b[scalar]

    changes: dict[str, dict[str, list[str]]] = {
        "instructions": _diff_keyed_maps(instr_a, instr_b),
        "skills": _diff_keyed_maps(skills_a, skills_b),
        "agents": _diff_keyed_maps(agents_a, agents_b),
        "rules": _diff_keyed_maps(rules_a, rules_b),
        "bash_guards": _diff_keyed_maps(guards_a, guards_b),
        "hooks": _diff_keyed_maps(hooks_a, hooks_b),
        "mcp_servers": _diff_keyed_maps(mcp_a, mcp_b),
        "tui": _diff_keyed_maps(tui_a, tui_b),
        "features": _diff_keyed_maps(feat_a, feat_b),
    }

    has_changes = any(
        bool(cat["added"] or cat["removed"] or cat["changed"])
        for cat in changes.values()
    )

    return {
        "path_a": str(path_a),
        "path_b": str(path_b),
        "digest_a": meta_a["computed_digest"],
        "digest_b": meta_b["computed_digest"],
        "digest_equal": meta_a["computed_digest"] == meta_b["computed_digest"],
        "has_changes": has_changes,
        "changes": changes,
    }


def format_diff_report(diff: dict[str, Any]) -> str:
    """Format a diff dictionary into a readable terminal summary."""
    lines: list[str] = [
        f"Snapshot A: {diff['path_a']} ({diff['digest_a'][:12]})",
        f"Snapshot B: {diff['path_b']} ({diff['digest_b'][:12]})",
        f"Identical:  {'yes' if diff['digest_equal'] else 'no'}",
    ]
    if not diff.get("has_changes"):
        lines.append("\nNo semantic differences detected.")
        return "\n".join(lines)

    for category, delta in diff["changes"].items():
        if not (delta["added"] or delta["removed"] or delta["changed"]):
            continue
        lines.append(f"\n[{category}]")
        for item in delta["added"]:
            lines.append(f"  + {item}")
        for item in delta["removed"]:
            lines.append(f"  - {item}")
        for item in delta["changed"]:
            lines.append(f"  ~ {item}")
    return "\n".join(lines)
