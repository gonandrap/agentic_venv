"""SKILL.md compiler, symlink confinement guard, legacy commands, subagents, & plugin assets (SPEC-02 §4, ARCH-01 §6)."""

from __future__ import annotations

import os
import re
import stat
import subprocess
from pathlib import Path
from typing import Any

from agentic_venv.models import (
    DiagnosticWarning,
    EnvironmentBundle,
    EnvWriteResult,
    GitRoots,
    ManifestEnvItem,
    PortIds,
    PortOptions,
    SkillItem,
    SubagentItem,
    VendorId,
)
from agentic_venv.transactions import TransactionManager
from agentic_venv.translators.rules_memory import (
    _ensure_agy_plugin_json,
    _is_within,
    _register_exclude_paths,
    _slugify,
)
from agentic_venv.utils.frontmatter import emit_frontmatter
from agentic_venv.utils.paths import canonical_path

_VENDOR_PRIVATE_SKILL_KEYS = {"context", "agent", "allowed-tools", "argument-hint", "model", "hooks"}
_SENSITIVE_SKILL_ROOT_NAMES: frozenset[str] = frozenset({".ssh", ".gnupg", ".aws", ".kube"})
_SKIP_SKILL_WALK_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        "node_modules",
        ".venv",
        "venv",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".tox",
    }
)
_FORBIDDEN_OAUTH_BASENAMES: frozenset[str] = frozenset(
    {
        "auth.json",
        ".credentials.json",
        ".claude.json",
        "oauth_creds.json",
        "google_accounts.json",
    }
)
_DYN_SHELL_RE = re.compile(r"!\`([^`\r\n]+)\`")
_ARG_PLACEHOLDER_RE = re.compile(r"\$ARGUMENTS(?:\[\d+\])?|\$[0-9]\b")

_AGY_RESERVED_AGENTS = {"self", "browser", "research", "deepagent", "review-agent"}
_CLAUDE_RESERVED_AGENTS = {"general-purpose", "explore", "plan"}
_AGY_FULL_TOOLS = [
    "read_file",
    "edit_file",
    "write_file",
    "run_command",
    "manage_task",
    "search_web",
    "send_message",
]


def _normalize_skill_slug(raw: str, prefix: str = "") -> str:
    base = re.sub(r"[^a-z0-9]+", "-", raw.lower()).strip("-") or "skill"
    full = f"{prefix}-{base}" if prefix else base
    full = re.sub(r"-{2,}", "-", full).strip("-")
    if len(full) > 50:
        full = full[:50].rstrip("-") or "skill"
    return full


def _extract_fallback_description(body: str, fallback_name: str) -> str:
    for para in re.split(r"\r?\n\s*\r?\n", body):
        lines = [
            ln.strip()
            for ln in para.splitlines()
            if ln.strip() and not ln.lstrip().startswith(("#", "```", "~~~", ">"))
        ]
        if lines:
            joined = " ".join(lines)
            return joined[:500]
    return f"Ported skill {fallback_name}"


def _is_unsafe_sensitive_root(real_path: str) -> bool:
    real_p = Path(canonical_path(real_path))
    home_real = Path(canonical_path(Path.home()))
    if real_p == Path("/") or real_p == home_real:
        return True
    for sens in _SENSITIVE_SKILL_ROOT_NAMES:
        for sens_p in (home_real / sens, Path(canonical_path(home_real / sens))):
            if real_p == sens_p or sens_p in real_p.parents:
                return True
    return False


def _should_prune_skill_walk_dir(root: str | Path, d: str) -> bool:
    if d in _SKIP_SKILL_WALK_DIRS:
        return True
    d_path = Path(root) / d
    return not os.path.islink(d_path) and (d_path / "pyvenv.cfg").is_file()


def _has_external_symlink(skill_dir: Path, allowed_roots: list[str]) -> str | None:
    """Return offending symlink path if any symlink inside skill_dir resolves outside allowed_roots."""
    if not os.path.lexists(skill_dir):
        return None
    real_top = canonical_path(skill_dir)
    if _is_unsafe_sensitive_root(real_top):
        return str(skill_dir)
    if os.path.islink(skill_dir):
        if not any(_is_within(real_top, r) for r in allowed_roots):
            return str(skill_dir)

    walk_top = real_top if os.path.islink(skill_dir) else str(skill_dir)
    for root, dirs, files in os.walk(walk_top, followlinks=False):
        dirs[:] = [d for d in dirs if not _should_prune_skill_walk_dir(root, d)]
        eff_files = [f for f in files if f not in _FORBIDDEN_OAUTH_BASENAMES]
        for name in [*dirs, *eff_files]:
            cand = os.path.join(root, name)
            if os.path.islink(cand):
                real_t = os.path.realpath(cand)
                if not any(_is_within(real_t, r) for r in allowed_roots):
                    return cand
    return None


def _copy_skill_aux_files(
    src_dir: Path,
    dst_dir: Path,
    tx: TransactionManager,
    dry_run: bool,
) -> None:
    real_src_dir = Path(os.path.realpath(src_dir))
    if dry_run or not real_src_dir.is_dir():
        return
    for root, dirs, files in os.walk(real_src_dir, followlinks=False):
        dirs[:] = [d for d in dirs if not _should_prune_skill_walk_dir(root, d)]
        rel_root = Path(root).relative_to(real_src_dir)
        for fname in sorted(files):
            if fname in _FORBIDDEN_OAUTH_BASENAMES:
                continue
            if rel_root == Path(".") and fname.upper() == "SKILL.MD":
                continue
            src_f = Path(root) / fname
            real_src_f = Path(os.path.realpath(src_f))
            if not real_src_f.is_file():
                continue
            st_mode = real_src_f.stat().st_mode
            mode = 0o755 if (st_mode & stat.S_IXUSR) else 0o644
            tx.write_created_file(dst_dir / rel_root / fname, real_src_f.read_bytes(), mode=mode)


def _map_tool_to_agy(tool_name: str) -> list[str]:
    t = tool_name.strip()
    mapping: dict[str, list[str]] = {
        "Read": ["read_file"],
        "Glob": ["read_file"],
        "Grep": ["read_file"],
        "read_file": ["read_file"],
        "view_file": ["read_file"],
        "grep_search": ["read_file"],
        "find_by_name": ["read_file"],
        "Edit": ["edit_file"],
        "MultiEdit": ["edit_file"],
        "NotebookEdit": ["edit_file"],
        "apply_patch": ["edit_file"],
        "edit_file": ["edit_file"],
        "Write": ["write_file"],
        "write_file": ["write_file"],
        "Bash": ["run_command", "manage_task"],
        "shell_command": ["run_command", "manage_task"],
        "exec_command": ["run_command", "manage_task"],
        "local_shell": ["run_command", "manage_task"],
        "run_command": ["run_command"],
        "manage_task": ["manage_task"],
        "WebSearch": ["search_web"],
        "WebFetch": ["search_web"],
        "web_search": ["search_web"],
        "search_web": ["search_web"],
        "Task": ["send_message"],
        "Agent": ["send_message"],
        "send_message": ["send_message"],
    }
    if t in mapping:
        return mapping[t]
    return [t] if t in _AGY_FULL_TOOLS else []


def _map_tool_to_claude(tool_name: str) -> list[str]:
    t = tool_name.strip()
    mapping: dict[str, list[str]] = {
        "read_file": ["Read", "Glob", "Grep"],
        "view_file": ["Read"],
        "grep_search": ["Grep"],
        "find_by_name": ["Glob"],
        "edit_file": ["Edit"],
        "apply_patch": ["Edit"],
        "write_file": ["Write"],
        "run_command": ["Bash"],
        "shell_command": ["Bash"],
        "exec_command": ["Bash"],
        "search_web": ["WebSearch", "WebFetch"],
        "web_search": ["WebSearch"],
        "send_message": ["Task"],
    }
    return mapping.get(t, [t])


def _compile_single_skill(
    skill: SkillItem,
    src: VendorId,
    dst: VendorId,
    src_wt_real: str,
    dst_wt: Path,
    ids: PortIds,
    tx: TransactionManager,
    opts: PortOptions,
    res: EnvWriteResult,
    exclude_rels: list[str],
) -> None:
    if skill.scope == "global" and not opts.include_global_skills:
        return

    src_dir = Path(skill.source_dir) if skill.source_dir else Path()
    allowed_roots = [src_wt_real]
    if skill.source_dir and src_dir.is_dir():
        real_sd = canonical_path(src_dir)
        if not _is_unsafe_sensitive_root(real_sd):
            if not os.path.islink(src_dir) or (Path(real_sd) / "SKILL.md").is_file():
                if skill.scope == "global" or _is_within(real_sd, src_wt_real) or (Path(real_sd) / "SKILL.md").is_file():
                    allowed_roots.append(real_sd)

    bad_link = _has_external_symlink(src_dir, allowed_roots) if skill.source_dir else None
    if bad_link is not None:
        res.warnings.append(
            DiagnosticWarning(
                code="ERR_SKILL_EXTERNAL_SYMLINK_BLOCKED",
                severity="error",
                message=f"Blocked external symlink '{bad_link}' inside skill '{skill.name}'.",
                item_ref=skill.name,
            )
        )
        res.manifest_items.append(
            ManifestEnvItem(
                category="skill",
                logical_name=skill.name,
                source_scope=skill.scope,
                target_scope=skill.scope,
                source_digest_sha256=skill.sha256,
                target_rel_path="",
                status="skipped",
                warning_codes=["ERR_SKILL_EXTERNAL_SYMLINK_BLOCKED"],
            )
        )
        return

    use_ps_prefix = skill.is_legacy_command and dst in ("agy", "codex") and not opts.commit_env
    target_slug = _normalize_skill_slug(skill.name, prefix=ids.port_id if use_ps_prefix else "")

    if skill.scope == "workspace":
        skills_base = (dst_wt / ".claude" / "skills") if dst == "claude" else (dst_wt / ".agents" / "skills")
        rel_dir_str = f".claude/skills/{target_slug}" if dst == "claude" else f".agents/skills/{target_slug}"
        exclude_rels.append(f"/{rel_dir_str}/")
    else:
        if dst == "claude":
            skills_base = Path(os.environ.get("CLAUDE_CONFIG_DIR") or (Path.home() / ".claude")) / "skills"
        elif dst == "codex":
            skills_base = Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex")) / "skills"
        else:
            skills_base = Path.home() / ".gemini" / "config" / "skills"
        rel_dir_str = f"~/skills/{target_slug}"

    target_skill_dir = skills_base / target_slug
    if skill.source_dir and src_dir.is_dir():
        _copy_skill_aux_files(src_dir, target_skill_dir, tx, opts.dry_run)

    w_codes: list[str] = []
    clean_desc = " ".join(skill.description.split())[:500] if skill.description.strip() else _extract_fallback_description(skill.body_markdown, target_slug)
    meta: dict[str, Any] = {"name": target_slug, "description": clean_desc}
    if skill.disable_model_invocation or (skill.is_legacy_command and dst == "claude"):
        meta["disable-model-invocation"] = True
    if dst == "claude" and (skill.is_legacy_command or skill.disable_model_invocation or not skill.user_invocable):
        meta["user-invocable"] = True if skill.is_legacy_command else skill.user_invocable

    stripped_any = False
    for k, v in skill.extra_frontmatter.items():
        if k in ("name", "description", "disable-model-invocation", "user-invocable"):
            continue
        if dst in ("agy", "codex") and k in _VENDOR_PRIVATE_SKILL_KEYS:
            stripped_any = True
            continue
        meta[k] = v

    if stripped_any:
        res.warnings.append(
            DiagnosticWarning(
                code="WARN_SKILL_FRONTMATTER_STRIPPED",
                severity="warning",
                message=f"Stripped vendor-private frontmatter keys from skill '{skill.name}'.",
                item_ref=skill.name,
            )
        )
        w_codes.append("WARN_SKILL_FRONTMATTER_STRIPPED")

    body = skill.body_markdown
    if src == "claude" and dst in ("agy", "codex"):
        body, shell_n = _DYN_SHELL_RE.subn(r"(run command `\1` first and use its output)", body)
        if shell_n > 0:
            res.warnings.append(
                DiagnosticWarning(
                    code="WARN_SKILL_DYNAMIC_SHELL_REWRITTEN",
                    severity="warning",
                    message=f"Rewrote {shell_n} dynamic !`cmd` directive(s) in skill '{skill.name}'.",
                    item_ref=skill.name,
                )
            )
            w_codes.append("WARN_SKILL_DYNAMIC_SHELL_REWRITTEN")

        body, arg_n = _ARG_PLACEHOLDER_RE.subn("<user-provided arguments>", body)
        if arg_n > 0 or skill.is_legacy_command:
            body = "> Apply this workflow to the target arguments specified in the user's request.\n\n" + body

    full_doc = emit_frontmatter(meta, body.rstrip() + "\n")
    if dst == "agy" and len(full_doc.encode("utf-8")) > 23_500:
        real_sk_dir = Path(os.path.realpath(target_skill_dir.parent)) / target_skill_dir.name if target_skill_dir.parent.exists() else target_skill_dir
        ext_ref_abs = real_sk_dir / "references" / "extended-instructions.md"
        footer = f"\n\nRead {ext_ref_abs} for the remaining steps.\n"

        # Locate first ## heading after byte 16_000 (falling back to line boundary near byte 16_000)
        encoded_body = body.encode("utf-8")
        split_char_idx: int | None = None
        for m_h2 in re.finditer(r"(?m)^## ", body):
            b_pos = len(body[: m_h2.start()].encode("utf-8"))
            if 16_000 <= b_pos <= 21_000:
                split_char_idx = m_h2.start()
                break
        if split_char_idx is None:
            prefix_txt = encoded_body[:16_000].decode("utf-8", errors="ignore")
            nl_pos = prefix_txt.rfind("\n")
            split_char_idx = nl_pos + 1 if nl_pos > 0 else len(prefix_txt)

        head_body = body[:split_char_idx].rstrip() + footer
        tail_body = body[split_char_idx:].lstrip()
        full_doc = emit_frontmatter(meta, head_body)
        if not opts.dry_run:
            tx.write_created_file(target_skill_dir / "references" / "extended-instructions.md", tail_body, mode=0o644)
        res.warnings.append(
            DiagnosticWarning(
                code="WARN_AGY_SKILL_BODY_PAGINATED",
                severity="warning",
                message=f"Skill '{skill.name}' exceeded 23.5 KB and was split into references/extended-instructions.md.",
                item_ref=skill.name,
            )
        )
        w_codes.append("WARN_AGY_SKILL_BODY_PAGINATED")

    if not opts.dry_run:
        tx.write_created_file(target_skill_dir / "SKILL.md", full_doc, mode=0o644)

    res.manifest_items.append(
        ManifestEnvItem(
            category="skill",
            logical_name=skill.name,
            source_scope=skill.scope,
            target_scope=skill.scope,
            source_digest_sha256=skill.sha256,
            target_rel_path=f"{rel_dir_str}/SKILL.md",
            status="split" if "WARN_AGY_SKILL_BODY_PAGINATED" in w_codes else ("shimmed" if w_codes else "ported"),
            warning_codes=w_codes,
        )
    )


def _compile_single_subagent(
    sub: SubagentItem,
    bundle: EnvironmentBundle,
    dst: VendorId,
    dst_wt: Path,
    ids: PortIds,
    tx: TransactionManager,
    opts: PortOptions,
    res: EnvWriteResult,
    exclude_rels: list[str],
) -> None:
    if sub.scope == "global" and not opts.include_global_skills:
        return

    src = bundle.source_vendor
    wt_real = os.path.realpath(dst_wt)
    matching_sub_mems = [
        m
        for m in bundle.memories
        if m.kind == "subagent"
        and m.agent_name == sub.name
        and (m.scope != "global" or opts.include_global_memory != "off")
    ]
    body = sub.body_markdown.rstrip() + "\n"
    if matching_sub_mems:
        mem_dir_abs = f"{wt_real}/.port_session/{ids.port_id}/agent-memory/{sub.name}/"
        for sm in matching_sub_mems:
            if sm.scope != "global":
                cand_f = dst_wt / f".port_session/{ids.port_id}/agent-memory/{sub.name}/{Path(sm.logical_name).name or 'notes.md'}"
                if not opts.dry_run and not cand_f.is_file():
                    tx.write_created_file(cand_f, sm.content, mode=0o600)
        body += f"\nBefore starting, read persistent agent notes in {mem_dir_abs}.\n"

    if dst == "codex":
        sk_slug = _normalize_skill_slug(sub.name, prefix="agent")
        if sub.scope == "workspace":
            sk_dir = dst_wt / ".agents" / "skills" / sk_slug
            rel_p = f".agents/skills/{sk_slug}/SKILL.md"
            exclude_rels.append(f"/.agents/skills/{sk_slug}/")
        else:
            sk_dir = Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex")) / "skills" / sk_slug
            rel_p = f"~/skills/{sk_slug}/SKILL.md"

        meta = {
            "name": sk_slug,
            "description": f"Specialized subagent workflow: {' '.join(sub.description.split())[:420] or sub.name}",
        }
        if not opts.dry_run:
            tx.write_created_file(sk_dir / "SKILL.md", emit_frontmatter(meta, body), mode=0o644)
        res.warnings.append(
            DiagnosticWarning(
                code="WARN_SUBAGENT_CONVERTED_TO_SKILL",
                severity="warning",
                message=f"Converted subagent '{sub.name}' into Codex skill '{sk_slug}'.",
                item_ref=sub.name,
            )
        )
        res.manifest_items.append(
            ManifestEnvItem(
                category="subagent",
                logical_name=sub.name,
                source_scope=sub.scope,
                target_scope="skill",
                source_digest_sha256=sub.sha256,
                target_rel_path=rel_p,
                status="shimmed",
                warning_codes=["WARN_SUBAGENT_CONVERTED_TO_SKILL"],
            )
        )
        return

    if dst == "agy":
        mapped_name = f"{src}-{sub.name}" if sub.name.lower() in _AGY_RESERVED_AGENTS else sub.name
        mapped_name = re.sub(r"[^A-Za-z0-9_-]+", "-", mapped_name).strip("-") or "subagent"
        if sub.tools is None:
            agy_tools = list(_AGY_FULL_TOOLS)
        else:
            agy_tools = []
            for t in sub.tools:
                for mt in _map_tool_to_agy(t):
                    if mt not in agy_tools:
                        agy_tools.append(mt)

        blocked_set: set[str] = set()
        for dt in sub.disallowed_tools:
            blocked_set.update(_map_tool_to_agy(dt))
        agy_tools = [t for t in agy_tools if t not in blocked_set]

        ag_meta: dict[str, Any] = {
            "name": mapped_name,
            "description": " ".join(sub.description.split())[:480] or f"Ported subagent {mapped_name}",
            "subagent": True,
            "mainAgent": bool(sub.was_main_agent),
            "model": "inherit",
            "tools": agy_tools,
        }
        if sub.permission_mode and sub.permission_mode.lower() in ("plan", "read-only", "default", "sandbox"):
            ag_meta["commandExecutionPolicy"] = "sandbox"

        if sub.scope == "workspace":
            ag_dir = dst_wt / ".agents" / "agents"
            rel_p = f".agents/agents/{mapped_name}.md"
            exclude_rels.append(f"/{rel_p}")
        else:
            ag_dir = Path.home() / ".gemini" / "config" / "agents"
            rel_p = f"~/.gemini/config/agents/{mapped_name}.md"

        if not opts.dry_run:
            tx.write_created_file(ag_dir / f"{mapped_name}.md", emit_frontmatter(ag_meta, body), mode=0o644)
        res.manifest_items.append(
            ManifestEnvItem(
                category="subagent",
                logical_name=sub.name,
                source_scope=sub.scope,
                target_scope=sub.scope,
                source_digest_sha256=sub.sha256,
                target_rel_path=rel_p,
                status="ported",
            )
        )
        return

    # dst == "claude"
    mapped_name = f"{src}-{sub.name}" if sub.name.lower() in _CLAUDE_RESERVED_AGENTS else sub.name
    mapped_name = re.sub(r"[^A-Za-z0-9_-]+", "-", mapped_name).strip("-") or "subagent"
    cl_meta: dict[str, Any] = {
        "name": mapped_name,
        "description": " ".join(sub.description.split())[:480] or f"Ported subagent {mapped_name}",
        "model": "inherit",
    }
    if sub.tools is not None:
        cl_tools: list[str] = []
        for t in sub.tools:
            for mt in _map_tool_to_claude(t):
                if mt not in cl_tools:
                    cl_tools.append(mt)
        cl_meta["tools"] = cl_tools
    if sub.disallowed_tools:
        cl_dis: list[str] = []
        for dt in sub.disallowed_tools:
            for mdt in _map_tool_to_claude(dt):
                if mdt not in cl_dis:
                    cl_dis.append(mdt)
        cl_meta["disallowedTools"] = cl_dis
    if sub.permission_mode and sub.permission_mode in ("default", "acceptEdits", "plan"):
        cl_meta["permissionMode"] = sub.permission_mode

    if sub.scope == "workspace":
        cl_dir = dst_wt / ".claude" / "agents"
        rel_p = f".claude/agents/{mapped_name}.md"
        exclude_rels.append(f"/{rel_p}")
    else:
        cl_dir = Path(os.environ.get("CLAUDE_CONFIG_DIR") or (Path.home() / ".claude")) / "agents"
        rel_p = f"~/.claude/agents/{mapped_name}.md"

    if not opts.dry_run:
        tx.write_created_file(cl_dir / f"{mapped_name}.md", emit_frontmatter(cl_meta, body), mode=0o644)
    res.manifest_items.append(
        ManifestEnvItem(
            category="subagent",
            logical_name=sub.name,
            source_scope=sub.scope,
            target_scope=sub.scope,
            source_digest_sha256=sub.sha256,
            target_rel_path=rel_p,
            status="ported",
        )
    )


def compile_skills_subagents_plugins(
    bundle: EnvironmentBundle,
    dst: VendorId,
    dst_roots: GitRoots,
    ids: PortIds,
    tx: TransactionManager,
    opts: PortOptions,
) -> EnvWriteResult:
    """Compile SKILL.md folders, legacy commands, custom subagents, and plugin bundles (SPEC-02 §4)."""
    res = EnvWriteResult()
    if opts.no_env:
        return res

    src = bundle.source_vendor
    src_wt_real = os.path.realpath(bundle.src_roots.worktree_root)
    dst_wt = Path(os.path.realpath(dst_roots.worktree_root))
    exclude_rels: list[str] = []

    for skill in bundle.skills:
        _compile_single_skill(skill, src, dst, src_wt_real, dst_wt, ids, tx, opts, res, exclude_rels)

    for sub in bundle.subagents:
        _compile_single_subagent(sub, bundle, dst, dst_wt, ids, tx, opts, res, exclude_rels)

    existing_hook_shas = {h.sha256 for h in bundle.hooks}
    agy_plugin_rules_chunks: list[str] = []

    for plugin in bundle.plugins:
        if plugin.scope == "global":
            if not opts.import_user_plugins:
                continue
            if src == "claude" and dst == "agy":
                if not opts.dry_run:
                    subprocess.run(
                        ["agy", "plugin", "import", "claude"],
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                res.manifest_items.append(
                    ManifestEnvItem(
                        category="plugin",
                        logical_name=plugin.name,
                        source_scope="global",
                        target_scope="global",
                        source_digest_sha256=plugin.sha256,
                        target_rel_path="~/.gemini/config/plugins/",
                        status="ported",
                    )
                )
                continue

        for p_skill in plugin.skills:
            _compile_single_skill(p_skill, src, dst, src_wt_real, dst_wt, ids, tx, opts, res, exclude_rels)

        for p_hook in plugin.hooks:
            if p_hook.sha256 not in existing_hook_shas:
                hook_copy = p_hook.model_copy(
                    update={"plugin_root_dir": p_hook.plugin_root_dir or plugin.source_dir}
                )
                res.generated_hooks.append(hook_copy)
                existing_hook_shas.add(p_hook.sha256)

        target_rel = ""
        if plugin.rules_markdown.strip():
            if dst == "agy":
                agy_plugin_rules_chunks.append(plugin.rules_markdown.strip())
                target_rel = f".agents/plugins/{ids.port_id}/rules/AGENTS.md"
            elif dst == "claude":
                target_rel = f".claude/rules/{ids.port_id}-plugin-{_slugify(plugin.name, 28)}.md"
                if not opts.dry_run:
                    tx.write_created_file(dst_wt / target_rel, plugin.rules_markdown.rstrip() + "\n", mode=0o644)
                exclude_rels.append(f"/{target_rel}")
            else:
                target_rel = f".port_session/{ids.port_id}/rules/plugin-{_slugify(plugin.name, 28)}.md"
                if not opts.dry_run:
                    tx.write_created_file(dst_wt / target_rel, plugin.rules_markdown.rstrip() + "\n", mode=0o600)

        res.manifest_items.append(
            ManifestEnvItem(
                category="plugin",
                logical_name=plugin.name,
                source_scope=plugin.scope,
                target_scope="workspace",
                source_digest_sha256=plugin.sha256,
                target_rel_path=target_rel or f".agents/plugins/{ids.port_id}",
                status="ported",
            )
        )

    if dst == "agy" and agy_plugin_rules_chunks:
        ps_dir = dst_wt / ".agents" / "plugins" / ids.port_id
        joined_rules = "\n\n---\n\n".join(agy_plugin_rules_chunks) + "\n"
        if not opts.dry_run:
            _ensure_agy_plugin_json(ps_dir, ids.port_id, f"Ported workspace plugin ({ids.port_id})", tx, mode=0o644)
            tx.write_created_file(ps_dir / "rules" / "AGENTS.md", joined_rules, mode=0o644)
        exclude_rels.append(f"/.agents/plugins/{ids.port_id}/")
        if ids.port_id not in res.agy_plugin_ids:
            res.agy_plugin_ids.append(ids.port_id)

    if exclude_rels:
        eff_target_cwd = (
            tx.journal.workdir_realpath
            if (tx.journal is not None and tx.journal.workdir_realpath)
            else str(dst_wt)
        )
        _register_exclude_paths(str(dst_wt), eff_target_cwd, ids.port_id, exclude_rels, opts.commit_env, tx, opts.dry_run)

    return res
