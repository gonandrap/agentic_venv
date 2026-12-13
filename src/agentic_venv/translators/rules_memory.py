"""Cross-vendor rules (.md/@import/globs) and 13-tier memory/task/plan translator (SPEC-02 §§2-3, ARCH-01 §6)."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import tomlkit

from agentic_venv.models import (
    DiagnosticWarning,
    EnvironmentBundle,
    EnvWriteResult,
    GitRoots,
    ManifestEnvItem,
    MemoryItem,
    PortIds,
    PortOptions,
    RuleItem,
    TaskChecklistItem,
    VendorId,
)
from agentic_venv.transactions import TransactionManager
from agentic_venv.utils.frontmatter import (
    emit_frontmatter,
    expand_brace_globs,
    strip_markdown_fence,
)
from agentic_venv.utils.paths import (
    canonical_path,
    encode_claude_project_slug,
    ensure_dir_0700,
    find_claude_project_dirs,
    git_exclude_upsert,
    resolve_git_roots,
)
from agentic_venv.utils.redact import scrub_text
from agentic_venv.utils.toml_merge import (
    merge_codex_4layer_config,
    upsert_codex_project_trust,
)

_CODE_OR_IMPORT_RE = re.compile(
    r"(?P<fence>^[ \t]*(?:`{3,}|~{3,})[^\r\n]*\r?\n[\s\S]*?^[ \t]*(?:`{3,}|~{3,})[ \t]*(?:\r?\n|\Z))"
    r"|(?P<inline>`+[^`\r\n]+?`+)"
    r"|(?P<agy_imp>@\[(?P<label>[^\]\r\n]+)\]\((?P<agy_path>[^)\s\r\n]+)\))"
    r"|(?P<bare_imp>(?:(?<=\s)|(?<=^))@(?P<bare_path>(?:~/|\.\.?/|/|[A-Za-z0-9_.-]+/|[A-Za-z0-9_.-]+\.(?:md|mdc|txt|yaml|yml|json))[A-Za-z0-9_./~-]*))",
    re.MULTILINE,
)

_MD_LINK_RE = re.compile(r"(\[[^\]\r\n]+\]\()([^)\s\r\n]+)(\))")


def _slugify(raw: str, max_len: int = 48) -> str:
    stem = re.sub(r"\.(?:md|mdc|txt)$", "", raw, flags=re.IGNORECASE)
    slug = re.sub(r"[^a-z0-9]+", "-", stem.lower()).strip("-")
    if not slug:
        slug = "item"
    if len(slug) > max_len:
        slug = slug[:max_len].rstrip("-") or "item"
    return slug


def _modular_rule_slug(logical_name: str, seen: set[str]) -> str:
    cleaned = logical_name.strip()
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    cleaned = cleaned.lstrip("/")
    for pref in (".claude/rules/", ".agents/rules/", ".codex/rules/"):
        if cleaned.startswith(pref):
            cleaned = cleaned[len(pref) :]
            break
    base = _slugify(cleaned, 36)
    cand = base
    n = 2
    while cand in seen:
        cand = f"{base}-{n}"
        n += 1
    seen.add(cand)
    return cand
def _is_within(path_real: str, root_real: str) -> bool:
    return path_real == root_real or path_real.startswith(root_real + os.sep)


def _git_env() -> dict[str, str]:
    env = os.environ.copy()
    env["GIT_CONFIG_GLOBAL"] = "/dev/null"
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    return env


def _register_exclude_paths(
    wt_root: str,
    target_cwd: str,
    port_id: str,
    rel_paths: list[str],
    commit_env: bool,
    tx: TransactionManager,
    dry_run: bool = False,
) -> None:
    """Append newly created workspace paths into # BEGIN/END PORT-SESSION-EXCLUDE:<port_id>."""
    if dry_run:
        return
    real_wt = canonical_path(wt_root)
    roots = resolve_git_roots(real_wt)
    if not roots.is_git:
        return

    base_entries = ["/.port_session/"]
    real_cwd = canonical_path(target_cwd)
    if real_cwd != real_wt and real_cwd.startswith(real_wt + os.sep):
        rel_sub = os.path.relpath(real_cwd, real_wt).replace("\\", "/")
        base_entries.append(f"/{rel_sub}/.port_session/")

    candidate_entries = list(base_entries)
    if not commit_env:
        candidate_entries.extend(rel_paths)

    existing_fence_lines: list[str] = []
    proc = subprocess.run(
        ["git", "-C", real_wt, "rev-parse", "--path-format=absolute", "--git-path", "info/exclude"],
        env=_git_env(),
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode == 0 and proc.stdout.strip():
        excl_file = Path(proc.stdout.strip())
        if excl_file.is_file():
            begin_m = f"# BEGIN PORT-SESSION-EXCLUDE:{port_id}"
            end_m = f"# END PORT-SESSION-EXCLUDE:{port_id}"
            m = re.search(
                r"(?m)^" + re.escape(begin_m) + r"\r?\n([\s\S]*?)^" + re.escape(end_m) + r"(?:\r?\n|\Z)",
                excl_file.read_text(encoding="utf-8", errors="replace"),
            )
            if m:
                existing_fence_lines = [ln.strip() for ln in m.group(1).splitlines() if ln.strip()]

    excl_path = git_exclude_upsert(real_wt, port_id, [*existing_fence_lines, *candidate_entries])
    if excl_path and tx.journal is not None and tx.journal.git_exclude_path != excl_path:
        tx.journal.git_exclude_path = excl_path
        tx._flush()


def _ensure_agy_plugin_json(
    plugin_dir: Path,
    plugin_id: str,
    description: str,
    tx: TransactionManager,
    mode: int = 0o644,
    dry_run: bool = False,
) -> None:
    pjson = plugin_dir / "plugin.json"
    if pjson.is_file() or dry_run:
        return
    payload = {
        "name": plugin_id,
        "version": "0.1.0",
        "description": description,
    }
    tx.write_created_file(pjson, json.dumps(payload, indent=2) + "\n", mode=mode)


def _resolve_codex_trust(
    codex_home: Path,
    dst_roots: GitRoots,
    tx: TransactionManager,
    opts: PortOptions,
) -> bool:
    if opts.trust_target is False:
        return False
    cached = getattr(tx, "_codex_trust_decision", None)
    if isinstance(cached, bool):
        return cached

    cfg_path = codex_home / "config.toml"
    wt_real = canonical_path(dst_roots.worktree_root)
    main_real = canonical_path(dst_roots.main_checkout_root)
    existing_tl: str | None = None
    if cfg_path.is_file():
        doc = tomlkit.parse(cfg_path.read_text(encoding="utf-8"))
        proj = doc.get("projects")
        if isinstance(proj, dict) and isinstance(proj.get(wt_real), dict):
            raw_tl = proj[wt_real].get("trust_level")
            existing_tl = str(raw_tl) if raw_tl is not None else None
            if existing_tl == "untrusted" and opts.trust_target is None and not opts.yes and not opts.interactive_tty:
                setattr(tx, "_codex_trust_decision", False)
                return False

    if opts.trust_target is None and existing_tl != "trusted" and not opts.dry_run and opts.interactive_tty and not opts.yes:
        ans = input(f"Grant Codex project trust to '{wt_real}' in {cfg_path}? [Y/n]: ").strip().lower()
        if ans not in ("", "y", "yes"):
            setattr(tx, "_codex_trust_decision", False)
            return False

    paths_to_trust = [wt_real]
    if dst_roots.is_git and main_real != wt_real:
        paths_to_trust.append(main_real)

    if not opts.dry_run:
        new_toml, tracked_keys = upsert_codex_project_trust(cfg_path, paths_to_trust)
        if tracked_keys:
            tx.apply_toml_merge(cfg_path, tracked_keys, new_toml, mode=0o600)
    setattr(tx, "_codex_trust_decision", True)
    return True


def _apply_codex_4layer_patch(
    codex_home: Path,
    wt_root: Path,
    repo_patch: dict[str, Any],
    private_patch: dict[str, Any],
    l2_tracked_keys: list[list[str]],
    ids: PortIds,
    tx: TransactionManager,
    trusted: bool,
    dry_run: bool,
) -> list[str]:
    layer4_path = codex_home / "config.toml"
    layer2_path = wt_root / ".codex" / "config.toml"
    layer3_path = codex_home / f"{ids.port_id}.config.toml"

    had_prev_l3 = layer3_path.is_file()
    prev_l3 = tomlkit.parse(layer3_path.read_text(encoding="utf-8")) if had_prev_l3 else None
    l2_out, l3_out, cli_c = merge_codex_4layer_config(
        layer4_path,
        layer2_path,
        repo_patch,
        private_patch,
        ids.port_id,
        trusted,
    )

    if prev_l3 is not None:
        l3_doc = tomlkit.parse(l3_out)
        for scalar_k in ("developer_instructions", "project_doc_max_bytes", "project_doc_fallback_filenames"):
            if scalar_k not in repo_patch and scalar_k not in private_patch and scalar_k in prev_l3:
                l3_doc[scalar_k] = prev_l3[scalar_k]
        if (
            "sandbox_workspace_write" not in repo_patch
            and "sandbox_workspace_write" not in private_patch
            and "sandbox_workspace_write" in prev_l3
        ):
            l3_doc["sandbox_workspace_write"] = prev_l3["sandbox_workspace_write"]
        if "mcp_servers" in prev_l3 and isinstance(prev_l3["mcp_servers"], dict):
            if "mcp_servers" not in l3_doc or not isinstance(l3_doc["mcp_servers"], dict):
                l3_doc["mcp_servers"] = prev_l3["mcp_servers"]
            else:
                for k_srv, v_srv in prev_l3["mcp_servers"].items():
                    if k_srv not in l3_doc["mcp_servers"]:
                        l3_doc["mcp_servers"][k_srv] = v_srv
        l3_out = tomlkit.dumps(l3_doc)

    patched_top_keys = set(repo_patch.keys()) | set(private_patch.keys())
    filtered_cli_c: list[str] = []
    idx_c = 0
    while idx_c + 1 < len(cli_c):
        if cli_c[idx_c] == "-c":
            kv_expr = cli_c[idx_c + 1]
            top_k = kv_expr.split("=", 1)[0].split(".", 1)[0].strip()
            if top_k in patched_top_keys:
                filtered_cli_c.extend(["-c", kv_expr])
            idx_c += 2
        else:
            idx_c += 1

    if not dry_run:
        if trusted and l2_out is not None and l2_tracked_keys:
            tx.apply_toml_merge(layer2_path, l2_tracked_keys, l2_out, mode=0o644)
        tx.write_created_file(layer3_path, l3_out, mode=0o600)

    if had_prev_l3:
        return filtered_cli_c
    return ["-p", ids.port_id, *filtered_cli_c]


def _resolve_at_imports(
    md_text: str,
    current_file: Path,
    src_wt_real: str,
    dst_wt: Path,
    dst: VendorId,
    ids: PortIds,
    tx: TransactionManager,
    opts: PortOptions,
    warnings: list[DiagnosticWarning],
    exclude_rels: list[str],
    visited: set[str] | None = None,
    depth: int = 0,
) -> tuple[str, int]:
    """Resolve @path and @[label](path) up to 4 hops, breaking cycles and materializing external files."""
    if visited is None:
        visited = {canonical_path(current_file)} if current_file.exists() else set()

    expanded_extra_bytes = 0
    cur_dir = current_file.parent if current_file.parent != current_file else Path(src_wt_real)

    def _repl(m: re.Match[str]) -> str:
        nonlocal expanded_extra_bytes
        if m.group("fence") is not None or m.group("inline") is not None:
            return m.group(0)

        raw_ref = m.group("agy_path") if m.group("agy_imp") is not None else m.group("bare_path")
        assert raw_ref is not None

        if raw_ref.startswith("~/"):
            cand_path = Path(os.path.expanduser(raw_ref))
        elif os.path.isabs(raw_ref):
            cand_path = Path(raw_ref)
        else:
            cand_path = cur_dir / raw_ref

        is_explicit_ext = raw_ref.startswith(("~/", "../", "/"))
        if not cand_path.is_file():
            if is_explicit_ext:
                return f"`{raw_ref}`"
            return m.group(0)

        target_real = canonical_path(cand_path)
        if target_real in visited:
            if not any(w.code == "WARN_RULE_IMPORT_CYCLE_BROKEN" and w.item_ref == raw_ref for w in warnings):
                warnings.append(
                    DiagnosticWarning(
                        code="WARN_RULE_IMPORT_CYCLE_BROKEN",
                        severity="warning",
                        message=f"Circular @import broken at '{raw_ref}'.",
                        item_ref=raw_ref,
                    )
                )
            return f"<!-- cycle broken: @{raw_ref} -->"

        if depth >= 4:
            if not _is_within(target_real, src_wt_real):
                return f"`{Path(raw_ref).name}`"
            rel_in_wt = os.path.relpath(target_real, src_wt_real).replace("\\", "/")
            return f"[{rel_in_wt}]({rel_in_wt})" if dst == "codex" else f"@{rel_in_wt}"

        raw_imported = cand_path.read_text(encoding="utf-8", errors="replace")
        next_visited = {*visited, target_real}
        child_text, child_extra = _resolve_at_imports(
            raw_imported,
            Path(target_real),
            src_wt_real,
            dst_wt,
            dst,
            ids,
            tx,
            opts,
            warnings,
            exclude_rels,
            visited=next_visited,
            depth=depth + 1,
        )

        if not _is_within(target_real, src_wt_real):
            clean_ext = child_text if opts.no_redact else scrub_text(child_text)[0]
            digest_short = hashlib.sha256(target_real.encode("utf-8")).hexdigest()[:6]
            slug = f"{_slugify(cand_path.stem, 32)}-{digest_short}.md"
            rel_inlined = f".port_session/{ids.port_id}/inlined/{slug}"
            if not opts.dry_run:
                tx.write_created_file(dst_wt / rel_inlined, clean_ext, mode=0o600)
            warnings.append(
                DiagnosticWarning(
                    code="WARN_EXTERNAL_IMPORT_MATERIALIZED",
                    severity="warning",
                    message=f"External rule import '{raw_ref}' materialized into {rel_inlined}.",
                    item_ref=raw_ref,
                )
            )
            if dst == "codex":
                return f"<!-- INLINED @{raw_ref} -->\n{clean_ext.strip()}\n<!-- END INLINED -->"
            expanded_extra_bytes += len(clean_ext.encode("utf-8")) + child_extra
            return f"@{rel_inlined}"

        rel_in_repo = os.path.relpath(target_real, src_wt_real).replace("\\", "/")
        if dst == "codex":
            if len(child_text.encode("utf-8")) <= 16_384:
                return f"<!-- INLINED @{rel_in_repo} -->\n{child_text.strip()}\n<!-- END INLINED -->"
            return f"[{rel_in_repo}]({rel_in_repo})"

        expanded_extra_bytes += len(child_text.encode("utf-8")) + child_extra
        if dst == "claude" and m.group("agy_imp") is not None:
            return f"@{rel_in_repo}"
        return m.group(0)

    resolved = _CODE_OR_IMPORT_RE.sub(_repl, md_text)
    return resolved, expanded_extra_bytes


def _split_markdown_chunks(body: str, max_chunk_bytes: int) -> list[str]:
    """Split Markdown deterministically on ## headings (falling back to line boundaries)."""
    raw_sections = re.split(r"(?m)(?=^## )", body)
    chunks: list[str] = []
    cur = ""

    def _flush_lines(text_block: str) -> None:
        nonlocal cur
        for line in text_block.splitlines(keepends=True):
            cand = cur + line
            if cur and len(cand.encode("utf-8")) > max_chunk_bytes:
                chunks.append(cur.rstrip() + "\n")
                cur = line
            else:
                cur = cand

    for sec in raw_sections:
        if not sec:
            continue
        if len(sec.encode("utf-8")) > max_chunk_bytes:
            _flush_lines(sec)
        elif cur and len((cur + sec).encode("utf-8")) > max_chunk_bytes:
            chunks.append(cur.rstrip() + "\n")
            cur = sec
        else:
            cur += sec

    if cur.strip():
        chunks.append(cur.rstrip() + "\n")
    return chunks or [body]


def _split_top_level_commas(pattern: str) -> list[str]:
    parts: list[str] = []
    depth = 0
    cur: list[str] = []
    for ch in pattern:
        if ch == "{":
            depth += 1
            cur.append(ch)
        elif ch == "}" and depth > 0:
            depth -= 1
            cur.append(ch)
        elif ch == "," and depth == 0:
            parts.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    parts.append("".join(cur))
    return [p.strip() for p in parts if p.strip()]


def _compile_globs_to_agy(globs: list[str]) -> str:
    expanded: list[str] = []
    for g in globs:
        for sub_g in _split_top_level_commas(g):
            for br in expand_brace_globs(sub_g):
                norm = br.strip()
                if not norm:
                    continue
                if not norm.startswith(("**/", "/", "*")):
                    norm = f"**/{norm}"
                if norm not in expanded:
                    expanded.append(norm)
    return ", ".join(expanded)


def _compile_globs_to_claude(globs: list[str]) -> list[str]:
    out: list[str] = []
    for g in globs:
        for part in _split_top_level_commas(g):
            for br in expand_brace_globs(part):
                clean = br.strip()
                if not clean:
                    continue
                if clean.startswith("**/") and len(clean) > 3 and not clean[3:].startswith("*"):
                    clean = clean[3:]
                if clean not in out:
                    out.append(clean)
    return out


def _write_agy_rule(
    dst_wt: Path,
    slug: str,
    trigger: str,
    globs_str: str,
    description: str,
    body: str,
    extra_expanded_bytes: int,
    source_scope: str,
    source_sha: str,
    logical_name: str,
    ids: PortIds,
    tx: TransactionManager,
    opts: PortOptions,
    res: EnvWriteResult,
    exclude_rels: list[str],
    extra_warn_codes: list[str] | None = None,
) -> None:
    clean_desc = " ".join(description.split())[:240] or f"Ported rule {logical_name}"
    meta: dict[str, Any] = {"trigger": trigger}
    if globs_str:
        meta["globs"] = globs_str
    meta["description"] = clean_desc

    single_doc = emit_frontmatter(meta, body.rstrip() + "\n")
    total_eff_bytes = len(single_doc.encode("utf-8")) + extra_expanded_bytes

    if total_eff_bytes <= 23_500:
        rel_p = f".agents/rules/{ids.port_id}-{slug}.md"
        if not opts.dry_run:
            tx.write_created_file(dst_wt / rel_p, single_doc, mode=0o644)
        exclude_rels.append(f"/{rel_p}")
        res.manifest_items.append(
            ManifestEnvItem(
                category="rule",
                logical_name=logical_name,
                source_scope=source_scope,
                target_scope="workspace",
                source_digest_sha256=source_sha,
                target_rel_path=rel_p,
                status="ported",
                warning_codes=list(extra_warn_codes or []),
            )
        )
        return

    header_probe = emit_frontmatter({**meta, "description": f"{clean_desc} (part 99)"}, "")
    body_budget = max(4_000, 22_000 - len(header_probe.encode("utf-8")) - 64)
    parts = _split_markdown_chunks(body, body_budget)
    res.warnings.append(
        DiagnosticWarning(
            code="WARN_AGY_RULE_SPLIT_24KB",
            severity="warning",
            message=f"Rule '{logical_name}' exceeded 24 KB cap and was split into {len(parts)} parts.",
            item_ref=logical_name,
        )
    )
    w_codes = [*(extra_warn_codes or []), "WARN_AGY_RULE_SPLIT_24KB"]
    first_rel = ""
    for idx, chunk in enumerate(parts, start=1):
        part_meta = dict(meta)
        part_meta["description"] = f"{clean_desc} (part {idx}/{len(parts)})"
        part_doc = emit_frontmatter(part_meta, chunk)
        rel_p = f".agents/rules/{ids.port_id}-{slug}-part{idx:02d}.md"
        if not first_rel:
            first_rel = rel_p
        if not opts.dry_run:
            tx.write_created_file(dst_wt / rel_p, part_doc, mode=0o644)
        exclude_rels.append(f"/{rel_p}")

    res.manifest_items.append(
        ManifestEnvItem(
            category="rule",
            logical_name=logical_name,
            source_scope=source_scope,
            target_scope="workspace",
            source_digest_sha256=source_sha,
            target_rel_path=first_rel,
            status="split",
            warning_codes=w_codes,
        )
    )


def _rewrite_memory_links(md_text: str, base_prefix: str) -> str:
    def _link_repl(m: re.Match[str]) -> str:
        open_p, href, close_p = m.group(1), m.group(2), m.group(3)
        if href.startswith(("http://", "https://", "mailto:", "file://", "#", "/")):
            return m.group(0)
        clean_rel = href.lstrip("./")
        return f"{open_p}{base_prefix}/{clean_rel}{close_p}"

    return _MD_LINK_RE.sub(_link_repl, md_text)


def _paginate_agy_memory_rule(
    dst_wt: Path,
    rule_filename: str,
    description: str,
    rewritten_body: str,
    logical_name: str,
    source_sha: str,
    ids: PortIds,
    tx: TransactionManager,
    opts: PortOptions,
    res: EnvWriteResult,
    exclude_rels: list[str],
) -> None:
    meta = {"trigger": "always_on", "description": description}
    full_doc = emit_frontmatter(meta, rewritten_body.rstrip() + "\n")
    rel_rule = f".agents/rules/{rule_filename}"
    if len(full_doc.encode("utf-8")) <= 23_500:
        if not opts.dry_run:
            tx.write_created_file(dst_wt / rel_rule, full_doc, mode=0o644)
        exclude_rels.append(f"/{rel_rule}")
        res.manifest_items.append(
            ManifestEnvItem(
                category="memory",
                logical_name=logical_name,
                source_scope="project",
                target_scope="workspace",
                source_digest_sha256=source_sha,
                target_rel_path=rel_rule,
                status="ported",
            )
        )
        return

    wt_real = canonical_path(dst_wt)
    overflow_abs = Path(wt_real) / ".port_session" / ids.port_id / "memory" / "overflow-index.md"
    footer = f"\nAdditional memory index entries: {overflow_abs}\n"
    fm_prefix = emit_frontmatter(meta, "")
    budget = 22_000 - len(fm_prefix.encode("utf-8")) - len(footer.encode("utf-8"))

    kept_lines: list[str] = []
    overflow_lines: list[str] = []
    used = 0
    in_overflow = False
    for line in rewritten_body.splitlines(keepends=True):
        lb = len(line.encode("utf-8"))
        if not in_overflow and used + lb <= budget:
            kept_lines.append(line)
            used += lb
        else:
            in_overflow = True
            overflow_lines.append(line)

    head_doc = emit_frontmatter(meta, "".join(kept_lines).rstrip() + footer)
    if not opts.dry_run:
        tx.write_created_file(dst_wt / rel_rule, head_doc, mode=0o644)
        tx.write_created_file(overflow_abs, "".join(overflow_lines), mode=0o600)
    exclude_rels.append(f"/{rel_rule}")
    res.warnings.append(
        DiagnosticWarning(
            code="WARN_MEMORY_INDEX_PAGINATED",
            severity="warning",
            message=f"Memory '{logical_name}' exceeded 23.5 KB and was paginated at <= 22 KB into overflow-index.md.",
            item_ref=logical_name,
        )
    )
    res.manifest_items.append(
        ManifestEnvItem(
            category="memory",
            logical_name=logical_name,
            source_scope="project",
            target_scope="workspace",
            source_digest_sha256=source_sha,
            target_rel_path=rel_rule,
            status="split",
            warning_codes=["WARN_MEMORY_INDEX_PAGINATED"],
        )
    )


def _render_tasks_markdown(tasks: list[TaskChecklistItem]) -> str:
    box_map = {"pending": "[ ]", "in_progress": "[/]", "completed": "[x]"}
    lines = ["# Ported Task Checklist", ""]
    for t in tasks:
        box = box_map.get(t.status, "[ ]")
        dep_str = f" *(blockedBy: {', '.join(t.blocked_by)})*" if t.blocked_by else ""
        lines.append(f"- {box} {t.subject}{dep_str}")
        if t.description.strip():
            lines.append(f"  - {t.description.strip()}")
    return "\n".join(lines) + "\n"


def _write_claude_tasks_and_plan(
    tasks: list[TaskChecklistItem],
    plan_md: str | None,
    claude_dir: Path,
    dst_wt: Path,
    ids: PortIds,
    tx: TransactionManager,
    opts: PortOptions,
) -> None:
    if opts.dry_run:
        return
    if tasks:
        blocks_by_id: dict[str, list[str]] = {t.item_id: [] for t in tasks}
        for t in tasks:
            for dep in t.blocked_by:
                blocks_by_id.setdefault(dep, []).append(t.item_id)
        tasks_dir = claude_dir / "tasks" / ids.target_session_id
        for idx, t in enumerate(tasks, start=1):
            tid = t.item_id or str(idx)
            safe_id = re.sub(r"[^A-Za-z0-9_.-]+", "_", tid) or str(idx)
            payload = {
                "id": tid,
                "subject": t.subject,
                "description": t.description,
                "activeForm": t.subject,
                "status": t.status,
                "blocks": blocks_by_id.get(t.item_id, []),
                "blockedBy": list(t.blocked_by),
            }
            tx.write_created_file(tasks_dir / f"{safe_id}.json", json.dumps(payload, indent=2) + "\n", mode=0o600)

    if plan_md and plan_md.strip():
        plans_dir = claude_dir / "plans"
        for cfg_cand in (dst_wt / ".claude" / "settings.local.json", dst_wt / ".claude" / "settings.json"):
            if cfg_cand.is_file():
                try:
                    cfg_obj = json.loads(cfg_cand.read_text(encoding="utf-8"))
                    pdir_val = cfg_obj.get("plansDirectory") if isinstance(cfg_obj, dict) else None
                    if isinstance(pdir_val, str) and pdir_val.strip():
                        p_cand = Path(os.path.expanduser(pdir_val.strip()))
                        plans_dir = p_cand if p_cand.is_absolute() else (dst_wt / p_cand)
                        break
                except (OSError, json.JSONDecodeError):
                    pass
        tx.write_created_file(plans_dir / f"{ids.port_id}-plan.md", plan_md, mode=0o600)


def _materialize_claude_repo_memory(
    context_body: str,
    context_filename: str,
    overflow_rel_name: str,
    pointer_label: str,
    logical_name: str,
    source_sha: str,
    meta_kv: str,
    claude_dir: Path,
    dst_roots: GitRoots,
    dst_wt: Path,
    ids: PortIds,
    tx: TransactionManager,
    opts: PortOptions,
    res: EnvWriteResult,
    exclude_rels: list[str],
) -> None:
    proj_matches = find_claude_project_dirs(claude_dir, dst_roots.common_repo_id_path)
    full_slug = encode_claude_project_slug(dst_roots.common_repo_id_path)
    can_use_claude_mem_dir = bool(proj_matches) or len(full_slug) <= 200
    mem_dir = (proj_matches[0] / "memory") if proj_matches else (claude_dir / "projects" / full_slug[:200] / "memory")

    mem_md = mem_dir / "MEMORY.md"
    existing_raw = mem_md.read_text(encoding="utf-8") if (can_use_claude_mem_dir and mem_md.is_file()) else ""
    existing_clean = strip_markdown_fence(existing_raw, ids.port_id)
    if meta_kv:
        existing_clean = re.sub(
            r"\r?\n?<!-- BEGIN PORT-SESSION:([A-Za-z0-9_-]+) "
            + re.escape(meta_kv)
            + r" -->\r?\n[\s\S]*?<!-- END PORT-SESSION:\1 -->\r?\n?",
            "\n",
            existing_clean,
        )

    existing_lines = len(existing_clean.splitlines()) if existing_clean.strip() else 0
    existing_bytes = len(existing_clean.encode("utf-8"))
    pointer_line = f"- [{pointer_label}]({context_filename}) — Ported session context & findings"
    block_est_bytes = len(pointer_line.encode("utf-8")) + 128

    if (
        can_use_claude_mem_dir
        and existing_lines <= 187
        and existing_bytes <= 23_800
        and (existing_bytes + block_est_bytes) <= 24_000
    ):
        topic_doc = emit_frontmatter(
            {
                "name": f"{pointer_label} ({ids.port_id})",
                "description": "Ported architectural findings, walkthrough, and session notes",
                "type": "project",
            },
            context_body.rstrip() + "\n",
        )
        if not opts.dry_run:
            tx.write_created_file(mem_dir / context_filename, topic_doc, mode=0o600)
            tx.write_fenced_block(mem_md, ids.port_id, pointer_line, meta_kv=meta_kv)
        res.manifest_items.append(
            ManifestEnvItem(
                category="memory",
                logical_name=logical_name,
                source_scope="session",
                target_scope="repo_shared",
                source_digest_sha256=source_sha,
                target_rel_path=f"~/.claude/projects/.../memory/{context_filename}",
                status="ported",
            )
        )
        return

    # Overflow fallback: leave MEMORY.md untouched; write <=4 KB self-contained inline rule (zero @~/ or @../)
    full_rel = f".port_session/{ids.port_id}/memory/{overflow_rel_name}"
    ptr_rule_rel = f".claude/rules/{ids.port_id}-memory-pointer.md"
    header = (
        f"# Ported Session Memory Summary ({ids.port_id})\n\n"
        f"Read `{full_rel}` for the complete ported session notes.\n\n"
    )
    max_excerpt = max(256, 3_800 - len(header.encode("utf-8")))
    excerpt = context_body.encode("utf-8")[:max_excerpt].decode("utf-8", errors="ignore").rstrip()
    inline_rule = f"{header}{excerpt}\n"

    if not opts.dry_run:
        tx.write_created_file(dst_wt / full_rel, context_body, mode=0o600)
        tx.write_created_file(dst_wt / ptr_rule_rel, inline_rule, mode=0o644)
    exclude_rels.append(f"/{ptr_rule_rel}")
    res.warnings.append(
        DiagnosticWarning(
            code="WARN_CLAUDE_MEMORY_MD_AT_CAPACITY",
            severity="warning",
            message="Target MEMORY.md exceeded 187 lines / 23.8 KB; wrote inline summary to .claude/rules/.",
            item_ref=logical_name,
        )
    )
    res.manifest_items.append(
        ManifestEnvItem(
            category="memory",
            logical_name=logical_name,
            source_scope="session",
            target_scope="workspace",
            source_digest_sha256=source_sha,
            target_rel_path=ptr_rule_rel,
            status="demoted",
            warning_codes=["WARN_CLAUDE_MEMORY_MD_AT_CAPACITY"],
        )
    )


def _translate_global_scope(
    global_rules: list[RuleItem],
    global_memories: list[MemoryItem],
    src: VendorId,
    dst: VendorId,
    meta_kv: str,
    ids: PortIds,
    tx: TransactionManager,
    opts: PortOptions,
    codex_priv_dev: list[str],
    res: EnvWriteResult,
) -> None:
    if opts.include_global_memory == "off" or (not global_rules and not global_memories):
        return

    chunks: list[str] = []
    for gr in global_rules:
        txt = gr.body_markdown if opts.no_redact else scrub_text(gr.body_markdown)[0]
        if txt.strip():
            chunks.append(txt.strip())
    for gm in global_memories:
        txt = gm.content if opts.no_redact else scrub_text(gm.content)[0]
        if gm.kind == "subagent" and gm.agent_name:
            if not opts.dry_run:
                ag_dir = tx.archive_root / "agent-memory" / gm.agent_name
                tx.write_created_file(ag_dir / (gm.logical_name or "notes.md"), txt, mode=0o600)
                res.cli_flags.extend(["--add-dir", str(ag_dir)])
            continue
        if txt.strip():
            chunks.append(txt.strip())

    if not chunks:
        return
    combined = "\n\n---\n\n".join(chunks) + "\n"
    combined_sha = hashlib.sha256(combined.encode("utf-8")).hexdigest()

    if opts.include_global_memory == "fenced" and opts.persist_global_memory:
        if dst == "claude":
            g_target = Path(os.environ.get("CLAUDE_CONFIG_DIR") or (Path.home() / ".claude")) / "CLAUDE.md"
            before_h = None
        elif dst == "codex":
            g_target = Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex")) / "AGENTS.md"
            before_h = None
        else:
            g_target = Path.home() / ".gemini" / "GEMINI.md"
            before_h = "## Gemini Added Memories"

        if not opts.dry_run:
            tx.write_fenced_block(g_target, ids.port_id, combined.strip(), meta_kv=meta_kv, before_heading=before_h)
        res.manifest_items.append(
            ManifestEnvItem(
                category="memory",
                logical_name="global_memory",
                source_scope="global",
                target_scope="global_fenced",
                source_digest_sha256=combined_sha,
                target_rel_path=str(g_target.name),
                status="ported",
            )
        )
        return

    # Ephemeral outside-repo staging (NEVER writes inside <workdir>!)
    if dst == "claude":
        g_file = tx.archive_root / "global-memory.md"
        if not opts.dry_run:
            tx.write_created_file(g_file, combined, mode=0o600)
        res.cli_flags.extend(["--append-system-prompt-file", str(g_file)])
        res.ephemeral_paths.append(str(g_file))
    elif dst == "codex":
        codex_priv_dev.append(combined.strip())
    else:
        pu_dir = Path.home() / ".gemini" / "config" / "plugins" / ids.agy_pu_id
        if not opts.dry_run:
            tx.record_created_dir(pu_dir)
            ensure_dir_0700(pu_dir)
            _ensure_agy_plugin_json(pu_dir, ids.agy_pu_id, f"Ephemeral user plugin ({ids.agy_pu_id})", tx, mode=0o600)
            tx.write_created_file(pu_dir / "rules" / "AGENTS.md", combined, mode=0o600)
        if ids.agy_pu_id not in res.agy_plugin_ids:
            res.agy_plugin_ids.append(ids.agy_pu_id)
        if not opts.persist_user_mcp and str(pu_dir) not in res.ephemeral_paths:
            res.ephemeral_paths.append(str(pu_dir))

    res.manifest_items.append(
        ManifestEnvItem(
            category="memory",
            logical_name="global_memory",
            source_scope="global",
            target_scope="ephemeral_outside_repo",
            source_digest_sha256=combined_sha,
            target_rel_path=ids.agy_pu_id if dst == "agy" else "ephemeral-global-memory",
            status="ported",
        )
    )


def translate_rules_and_memories(
    bundle: EnvironmentBundle,
    dst: VendorId,
    dst_roots: GitRoots,
    target_cwd: str,
    ids: PortIds,
    tx: TransactionManager,
    opts: PortOptions,
) -> EnvWriteResult:
    """Translate rules, @imports, globs, 13-row memory firewall, tasks, and plans (SPEC-02 §§2-3)."""
    res = EnvWriteResult()
    if opts.no_env:
        return res

    src = bundle.source_vendor
    src_wt_real = canonical_path(bundle.src_roots.worktree_root)
    dst_wt = Path(canonical_path(dst_roots.worktree_root))
    real_target_cwd = Path(canonical_path(target_cwd))
    meta_kv = f"source={src} session={bundle.source_session_id}"
    exclude_rels: list[str] = []

    global_rules = [r for r in bundle.rules if r.source_scope == "global"]
    ws_rules = [r for r in bundle.rules if r.source_scope != "global"]
    global_memories = [m for m in bundle.memories if m.scope == "global" or m.kind == "global"]
    ws_memories = [m for m in bundle.memories if m.scope != "global" and m.kind != "global"]

    codex_repo_dev: list[str] = []
    codex_priv_dev: list[str] = []
    codex_fallbacks: list[str] = []
    codex_glob_lines: list[str] = []
    codex_needed_max: int | None = None

    _translate_global_scope(global_rules, global_memories, src, dst, meta_kv, ids, tx, opts, codex_priv_dev, res)

    # Pre-flight checks when targeting Codex (AGENTS.override.md mute/shadow + 32 KiB cap)
    muted_override = False
    shadowed_override = False
    if dst == "codex":
        chain_dirs: list[Path] = [dst_wt]
        if _is_within(str(real_target_cwd), str(dst_wt)) and real_target_cwd != dst_wt:
            rel_parts = real_target_cwd.relative_to(dst_wt).parts
            cur_d = dst_wt
            for p_seg in rel_parts:
                cur_d = cur_d / p_seg
                chain_dirs.append(cur_d)

        doc_bytes_sum = 0
        for d in chain_dirs:
            ov_f = d / "AGENTS.override.md"
            ag_f = d / "AGENTS.md"
            ov_bytes = 0
            if ov_f.is_file():
                ov_txt = ov_f.read_text(encoding="utf-8", errors="replace")
                ov_bytes = len(ov_txt.encode("utf-8"))
                if not ov_txt.strip():
                    muted_override = True
                    res.warnings.append(
                        DiagnosticWarning(
                            code="WARN_CODEX_EMPTY_OVERRIDE_MUTES_AGENTS_MD",
                            severity="warning",
                            message=f"Whitespace-only '{ov_f}' mutes AGENTS.md in Codex; routing via config.",
                            item_ref=str(ov_f),
                        )
                    )
                else:
                    shadowed_override = True
                    res.warnings.append(
                        DiagnosticWarning(
                            code="WARN_CODEX_OVERRIDE_SHADOWS_AGENTS_MD",
                            severity="warning",
                            message=f"Non-empty '{ov_f}' shadows AGENTS.md in Codex.",
                            item_ref=str(ov_f),
                        )
                    )
            ag_bytes = len(ag_f.read_bytes()) if ag_f.is_file() else 0
            fb_bytes = 0
            if not ov_f.is_file() and not ag_f.is_file():
                for fb_cand in ("CLAUDE.md", ".claude/CLAUDE.md", "GEMINI.md"):
                    fb_p = d / fb_cand
                    if fb_p.is_file():
                        fb_bytes = max(fb_bytes, len(fb_p.read_bytes()))
            doc_bytes_sum += max(ov_bytes, ag_bytes, fb_bytes)

        ported_root_bytes = sum(
            len(r.body_markdown.encode("utf-8"))
            for r in ws_rules
            if r.source_scope == "workspace_root" and not (dst_wt / Path(r.logical_name).name).is_file()
        )
        total_doc_bytes = doc_bytes_sum + ported_root_bytes
        if total_doc_bytes > 32_768:
            codex_needed_max = min(((total_doc_bytes + 4095) // 4096) * 4096, 131_072)
            res.warnings.append(
                DiagnosticWarning(
                    code="WARN_CODEX_DOC_CAP_RAISED",
                    severity="warning",
                    message=f"Combined Codex project docs ({total_doc_bytes} B) > 32 KiB; raised project_doc_max_bytes.",
                )
            )

    # Check codex -> claude override suppression
    has_nonempty_codex_override = src == "codex" and any(
        r.source_scope == "workspace_local" and r.body_markdown.strip() for r in ws_rules
    )
    claude_md_preexisted = (dst_wt / "CLAUDE.md").is_file() or (dst_wt / ".claude" / "CLAUDE.md").is_file()
    claude_fenced_root_parts: list[str] = []
    seen_modular_slugs: set[str] = set()

    for rule in ws_rules:
        if rule.logical_name.startswith("ps-"):
            continue
        src_file = Path(rule.source_abs_path) if rule.source_abs_path else (dst_wt / rule.logical_name)
        resolved_body, extra_bytes = _resolve_at_imports(
            rule.body_markdown,
            src_file,
            src_wt_real,
            dst_wt,
            dst,
            ids,
            tx,
            opts,
            res.warnings,
            exclude_rels,
        )

        if dst == "agy":
            if src == "codex":
                if rule.source_scope in ("workspace_root", "workspace_subdir") and Path(rule.logical_name).name == "AGENTS.md":
                    if (dst_wt / rule.rel_dir / "AGENTS.md").is_file():
                        res.manifest_items.append(
                            ManifestEnvItem(
                                category="rule",
                                logical_name=rule.logical_name,
                                source_scope=rule.source_scope,
                                target_scope="workspace_native",
                                source_digest_sha256=rule.sha256,
                                target_rel_path="AGENTS.md",
                                status="ported",
                            )
                        )
                        continue
                if rule.source_scope == "workspace_local" and resolved_body.strip():
                    extra_w: list[str] = []
                    if (dst_wt / "AGENTS.md").is_file() or any(Path(x.logical_name).name == "AGENTS.md" for x in ws_rules):
                        res.warnings.append(
                            DiagnosticWarning(
                                code="WARN_AGY_BOTH_AGENTS_AND_OVERRIDE_ACTIVE",
                                severity="warning",
                                message="Both AGENTS.md and AGENTS.override.md are active in Antigravity; injected precedence note.",
                                item_ref=rule.logical_name,
                            )
                        )
                        extra_w.append("WARN_AGY_BOTH_AGENTS_AND_OVERRIDE_ACTIVE")
                    prefixed = (
                        "> **Precedence Note:** These instructions originate from `AGENTS.override.md` and supersede conflicting defaults in `AGENTS.md`.\n\n"
                        + resolved_body
                    )
                    _write_agy_rule(
                        dst_wt, "codex-override", "always_on", "", "Ported Codex AGENTS.override.md",
                        prefixed, extra_bytes, rule.source_scope, rule.sha256, rule.logical_name,
                        ids, tx, opts, res, exclude_rels, extra_w,
                    )
                    continue
                _write_agy_rule(
                    dst_wt, f"codex-{_slugify(rule.logical_name, 28)}", "always_on", "",
                    rule.description or f"Ported Codex instructions ({rule.logical_name})",
                    resolved_body, extra_bytes, rule.source_scope, rule.sha256, rule.logical_name,
                    ids, tx, opts, res, exclude_rels,
                )
                continue

            # claude (or agy) -> agy
            if rule.source_scope == "workspace_root":
                slug = "claude-root" if "claude" in rule.logical_name.lower() else _slugify(rule.logical_name, 32)
                _write_agy_rule(
                    dst_wt, slug, "always_on", "", rule.description or f"Ported {rule.logical_name}",
                    resolved_body, extra_bytes, rule.source_scope, rule.sha256, rule.logical_name,
                    ids, tx, opts, res, exclude_rels,
                )
            elif rule.source_scope == "workspace_local":
                _write_agy_rule(
                    dst_wt, "claude-local", "always_on", "", "Ported local instructions (CLAUDE.local.md)",
                    resolved_body, extra_bytes, rule.source_scope, rule.sha256, rule.logical_name,
                    ids, tx, opts, res, exclude_rels,
                )
            elif rule.source_scope == "workspace_subdir":
                rel_d = rule.rel_dir.strip("/") or "sub"
                _write_agy_rule(
                    dst_wt, f"sub-{_slugify(rel_d, 28)}", "glob", f"**/{rel_d}/**",
                    f"Ported subdirectory rule ({rel_d})",
                    resolved_body, extra_bytes, rule.source_scope, rule.sha256, rule.logical_name,
                    ids, tx, opts, res, exclude_rels,
                )
            else:
                slug = _modular_rule_slug(rule.logical_name, seen_modular_slugs)
                if rule.globs or rule.trigger == "glob":
                    globs_s = _compile_globs_to_agy(rule.globs)
                    _write_agy_rule(
                        dst_wt, slug, "glob", globs_s,
                        rule.description or f"Ported path-scoped rule ({rule.logical_name})",
                        resolved_body, extra_bytes, rule.source_scope, rule.sha256, rule.logical_name,
                        ids, tx, opts, res, exclude_rels,
                    )
                else:
                    trig = rule.trigger if rule.trigger in ("always_on", "model_decision", "manual") else "always_on"
                    _write_agy_rule(
                        dst_wt, slug, trig, "",
                        rule.description or f"Ported unconditional rule from {rule.logical_name}",
                        resolved_body, extra_bytes, rule.source_scope, rule.sha256, rule.logical_name,
                        ids, tx, opts, res, exclude_rels,
                    )

        elif dst == "claude":
            if src == "codex":
                if rule.source_scope == "workspace_root" and has_nonempty_codex_override:
                    continue
                if rule.source_scope == "workspace_local" and resolved_body.strip():
                    if not opts.dry_run:
                        tx.write_fenced_block(dst_wt / "CLAUDE.local.md", ids.port_id, resolved_body.strip(), meta_kv=meta_kv)
                    exclude_rels.append("/CLAUDE.local.md")
                    res.warnings.append(
                        DiagnosticWarning(
                            code="WARN_CODEX_OVERRIDE_APPLIED",
                            severity="warning",
                            message="Ported AGENTS.override.md to CLAUDE.local.md while suppressing shadowed AGENTS.md.",
                            item_ref=rule.logical_name,
                        )
                    )
                    res.manifest_items.append(
                        ManifestEnvItem(
                            category="rule",
                            logical_name=rule.logical_name,
                            source_scope=rule.source_scope,
                            target_scope="workspace_local",
                            source_digest_sha256=rule.sha256,
                            target_rel_path="CLAUDE.local.md",
                            status="ported",
                            warning_codes=["WARN_CODEX_OVERRIDE_APPLIED"],
                        )
                    )
                    continue
                if rule.source_scope == "workspace_root":
                    rel_r = f".claude/rules/{ids.port_id}-codex-agents.md"
                    body_out = "@AGENTS.md\n" if (dst_wt / "AGENTS.md").is_file() and extra_bytes == 0 else resolved_body
                    if not opts.dry_run:
                        tx.write_created_file(dst_wt / rel_r, body_out, mode=0o644)
                    exclude_rels.append(f"/{rel_r}")
                    res.manifest_items.append(
                        ManifestEnvItem(
                            category="rule", logical_name=rule.logical_name, source_scope=rule.source_scope,
                            target_scope="workspace", source_digest_sha256=rule.sha256, target_rel_path=rel_r, status="ported",
                        )
                    )
                    continue

            if rule.source_scope == "workspace_root":
                bname = Path(rule.logical_name).name
                if not claude_md_preexisted:
                    ref_piece = f"@{bname}" if (dst_wt / bname).is_file() and extra_bytes == 0 else resolved_body.strip()
                    claude_fenced_root_parts.append(ref_piece)
                    res.manifest_items.append(
                        ManifestEnvItem(
                            category="rule", logical_name=rule.logical_name, source_scope=rule.source_scope,
                            target_scope="workspace_root", source_digest_sha256=rule.sha256,
                            target_rel_path="CLAUDE.md" if opts.commit_env else "CLAUDE.local.md", status="ported",
                        )
                    )
                else:
                    slug = "agy-gemini" if "gemini" in bname.lower() else _slugify(bname, 32)
                    rel_r = f".claude/rules/{ids.port_id}-{slug}.md"
                    if not opts.dry_run:
                        tx.write_created_file(dst_wt / rel_r, resolved_body, mode=0o644)
                    exclude_rels.append(f"/{rel_r}")
                    res.manifest_items.append(
                        ManifestEnvItem(
                            category="rule", logical_name=rule.logical_name, source_scope=rule.source_scope,
                            target_scope="workspace", source_digest_sha256=rule.sha256, target_rel_path=rel_r, status="ported",
                        )
                    )
            elif rule.source_scope == "workspace_subdir":
                rel_d = rule.rel_dir.strip("/") or "sub"
                rel_r = f".claude/rules/{ids.port_id}-sub-{_slugify(rel_d, 28)}.md"
                doc = emit_frontmatter({"paths": [f"{rel_d}/**"]}, resolved_body, quote_list_keys=("paths",))
                if not opts.dry_run:
                    tx.write_created_file(dst_wt / rel_r, doc, mode=0o644)
                exclude_rels.append(f"/{rel_r}")
                res.manifest_items.append(
                    ManifestEnvItem(
                        category="rule", logical_name=rule.logical_name, source_scope=rule.source_scope,
                        target_scope="workspace", source_digest_sha256=rule.sha256, target_rel_path=rel_r, status="ported",
                    )
                )
            elif rule.trigger in ("model_decision", "manual"):
                sk_slug = f"{ids.port_id}-{_slugify(rule.logical_name, 36)}"
                rel_sk = f".claude/skills/{sk_slug}/SKILL.md"
                sk_meta: dict[str, Any] = {
                    "name": sk_slug,
                    "description": rule.description or f"Ported {rule.trigger} rule {rule.logical_name}",
                }
                w_list: list[str] = []
                if rule.trigger == "manual":
                    sk_meta["disable-model-invocation"] = True
                    sk_meta["user-invocable"] = True
                else:
                    res.warnings.append(
                        DiagnosticWarning(
                            code="WARN_RULE_MODEL_DECISION_TO_SKILL",
                            severity="warning",
                            message=f"Converted model_decision rule '{rule.logical_name}' to Claude skill '{sk_slug}'.",
                            item_ref=rule.logical_name,
                        )
                    )
                    w_list.append("WARN_RULE_MODEL_DECISION_TO_SKILL")
                if not opts.dry_run:
                    tx.write_created_file(dst_wt / rel_sk, emit_frontmatter(sk_meta, resolved_body), mode=0o644)
                exclude_rels.append(f"/.claude/skills/{sk_slug}/")
                res.manifest_items.append(
                    ManifestEnvItem(
                        category="rule", logical_name=rule.logical_name, source_scope=rule.source_scope,
                        target_scope="workspace_skill", source_digest_sha256=rule.sha256, target_rel_path=rel_sk,
                        status="shimmed", warning_codes=w_list,
                    )
                )
            else:
                slug = _modular_rule_slug(rule.logical_name, seen_modular_slugs)
                rel_r = f".claude/rules/{ids.port_id}-{slug}.md"
                cl_globs = _compile_globs_to_claude(rule.globs) if (rule.globs or rule.trigger == "glob") else []
                doc = emit_frontmatter({"paths": cl_globs}, resolved_body, quote_list_keys=("paths",)) if cl_globs else resolved_body
                if not opts.dry_run:
                    tx.write_created_file(dst_wt / rel_r, doc, mode=0o644)
                exclude_rels.append(f"/{rel_r}")
                res.manifest_items.append(
                    ManifestEnvItem(
                        category="rule", logical_name=rule.logical_name, source_scope=rule.source_scope,
                        target_scope="workspace", source_digest_sha256=rule.sha256, target_rel_path=rel_r, status="ported",
                    )
                )

        else:  # dst == "codex"
            bname = Path(rule.logical_name).name
            if rule.source_scope == "workspace_local":
                codex_priv_dev.append(resolved_body.strip())
                res.manifest_items.append(
                    ManifestEnvItem(
                        category="rule", logical_name=rule.logical_name, source_scope=rule.source_scope,
                        target_scope="codex_profile", source_digest_sha256=rule.sha256,
                        target_rel_path=f"{ids.port_id}.config.toml", status="ported",
                    )
                )
            elif rule.source_scope == "workspace_subdir" or rule.globs or rule.trigger in ("glob", "model_decision", "manual"):
                slug = f"sub-{_slugify(rule.rel_dir, 28)}" if rule.source_scope == "workspace_subdir" else _modular_rule_slug(rule.logical_name, seen_modular_slugs)
                rel_mat = f".port_session/{ids.port_id}/rules/{slug}.md"
                if not opts.dry_run:
                    tx.write_created_file(dst_wt / rel_mat, resolved_body, mode=0o600)
                globs_disp = ", ".join(_compile_globs_to_claude(rule.globs)) if rule.globs else (f"{rule.rel_dir.strip('/')}/**" if rule.rel_dir else "*")
                codex_glob_lines.append(f"- `{globs_disp}` -> `{rel_mat}`")
                res.manifest_items.append(
                    ManifestEnvItem(
                        category="rule", logical_name=rule.logical_name, source_scope=rule.source_scope,
                        target_scope="codex_indexed", source_digest_sha256=rule.sha256, target_rel_path=rel_mat,
                        status="shimmed", warning_codes=["WARN_CODEX_GLOB_RULES_INDEXED"],
                    )
                )
            elif rule.source_scope == "workspace_root":
                if bname == "AGENTS.md" and (dst_wt / "AGENTS.md").is_file() and not muted_override and not shadowed_override:
                    res.manifest_items.append(
                        ManifestEnvItem(
                            category="rule", logical_name=rule.logical_name, source_scope=rule.source_scope,
                            target_scope="workspace_native", source_digest_sha256=rule.sha256, target_rel_path="AGENTS.md", status="ported",
                        )
                    )
                    continue
                can_fallback = (
                    not (dst_wt / "AGENTS.md").is_file()
                    and not any(Path(x.logical_name).name == "AGENTS.md" for x in ws_rules)
                    and not muted_override
                    and not shadowed_override
                    and resolved_body == rule.body_markdown
                    and (dst_wt / rule.logical_name).is_file()
                )
                if can_fallback:
                    codex_fallbacks.append(rule.logical_name)
                elif opts.commit_env and not muted_override:
                    t_doc = dst_wt / ("AGENTS.override.md" if shadowed_override else "AGENTS.md")
                    if not opts.dry_run:
                        tx.write_fenced_block(t_doc, ids.port_id, resolved_body.strip(), meta_kv=meta_kv)
                else:
                    codex_repo_dev.append(resolved_body.strip())
                res.manifest_items.append(
                    ManifestEnvItem(
                        category="rule", logical_name=rule.logical_name, source_scope=rule.source_scope,
                        target_scope="workspace", source_digest_sha256=rule.sha256, target_rel_path=".codex/config.toml", status="ported",
                    )
                )
            else:
                codex_repo_dev.append(resolved_body.strip())
                res.manifest_items.append(
                    ManifestEnvItem(
                        category="rule", logical_name=rule.logical_name, source_scope=rule.source_scope,
                        target_scope="workspace", source_digest_sha256=rule.sha256, target_rel_path=".codex/config.toml", status="ported",
                    )
                )

    if dst == "claude" and claude_fenced_root_parts:
        target_root_md = dst_wt / ("CLAUDE.md" if opts.commit_env else "CLAUDE.local.md")
        if not opts.dry_run:
            tx.write_fenced_block(target_root_md, ids.port_id, "\n".join(claude_fenced_root_parts), meta_kv=meta_kv)
        if not opts.commit_env:
            exclude_rels.append("/CLAUDE.local.md")

    if dst == "codex" and codex_glob_lines:
        routing_idx = (
            "When reading or editing files matching these globs, FIRST read the corresponding rule file:\n"
            + "\n".join(codex_glob_lines)
        )[:2_048]
        codex_repo_dev.append(routing_idx)
        res.warnings.append(
            DiagnosticWarning(
                code="WARN_CODEX_GLOB_RULES_INDEXED",
                severity="warning",
                message="Converted path-scoped rules into Codex Conditional Rule Routing Index.",
            )
        )

    # Materialize workspace/session/subagent memories, tasks, & plans
    for sub_m in [m for m in ws_memories if m.kind == "subagent" and m.agent_name]:
        rel_ag = f".port_session/{ids.port_id}/agent-memory/{sub_m.agent_name}/{Path(sub_m.logical_name).name or 'notes.md'}"
        if not opts.dry_run:
            tx.write_created_file(dst_wt / rel_ag, sub_m.content, mode=0o600)
        res.manifest_items.append(
            ManifestEnvItem(
                category="memory", logical_name=sub_m.logical_name, source_scope=sub_m.scope,
                target_scope="workspace_subagent", source_digest_sha256=sub_m.sha256, target_rel_path=rel_ag, status="ported",
            )
        )

    if dst == "agy":
        wt_real = canonical_path(dst_wt)
        for tm in [m for m in ws_memories if m.kind == "topic"]:
            t_fname = Path(tm.logical_name).name
            if not t_fname.endswith(".md"):
                t_fname += ".md"
            rel_t = f".port_session/{ids.port_id}/memory/{t_fname}"
            if not opts.dry_run:
                tx.write_created_file(dst_wt / rel_t, tm.content, mode=0o600)
        for im in [m for m in ws_memories if m.kind == "auto_index"]:
            rewritten = _rewrite_memory_links(im.content, f"{wt_real}/.port_session/{ids.port_id}/memory")
            _paginate_agy_memory_rule(
                dst_wt, f"{ids.port_id}-memory.md", "Ported Claude Auto Memory index",
                rewritten, im.logical_name, im.sha256, ids, tx, opts, res, exclude_rels,
            )
        for cm in [m for m in ws_memories if m.kind == "codex_stage1"]:
            _paginate_agy_memory_rule(
                dst_wt, f"{ids.port_id}-codex-memory.md", "Ported Codex Stage-1 thread memory",
                cm.content, cm.logical_name, cm.sha256, ids, tx, opts, res, exclude_rels,
            )
        for sm in [m for m in ws_memories if m.kind in ("walkthrough", "scratch")]:
            rel_a = f".port_session/{ids.port_id}/artifacts/{Path(sm.logical_name).name}"
            if not opts.dry_run:
                tx.write_created_file(dst_wt / rel_a, sm.content, mode=0o600)
        if bundle.tasks and not opts.dry_run:
            tx.write_created_file(dst_wt / f".port_session/{ids.port_id}/artifacts/task.md", _render_tasks_markdown(bundle.tasks), mode=0o600)
        if bundle.plan_markdown and bundle.plan_markdown.strip() and not opts.dry_run:
            tx.write_created_file(dst_wt / f".port_session/{ids.port_id}/artifacts/implementation_plan.md", bundle.plan_markdown, mode=0o600)

    elif dst == "claude":
        claude_dir = Path(os.environ.get("CLAUDE_CONFIG_DIR") or (Path.home() / ".claude"))
        durable = [m for m in ws_memories if m.kind in ("walkthrough", "scratch", "codex_stage1", "auto_index", "topic")]
        if durable:
            joined = "\n\n---\n\n".join(f"## {m.logical_name}\n\n{m.content.strip()}" for m in durable if m.content.strip())
            if joined:
                c_fname = f"{ids.port_id}-codex-thread.md" if src == "codex" else f"{ids.port_id}-agy-context.md"
                ov_name = "codex-thread.md" if src == "codex" else "agy-context.md"
                label = "Codex Thread Memory" if src == "codex" else "Antigravity Session Context"
                _materialize_claude_repo_memory(
                    joined, c_fname, ov_name, label, durable[0].logical_name,
                    hashlib.sha256(joined.encode("utf-8")).hexdigest(), meta_kv,
                    claude_dir, dst_roots, dst_wt, ids, tx, opts, res, exclude_rels,
                )
        _write_claude_tasks_and_plan(bundle.tasks, bundle.plan_markdown, claude_dir, dst_wt, ids, tx, opts)

    else:  # dst == "codex"
        for tm in [m for m in ws_memories if m.kind == "topic"]:
            t_fname = Path(tm.logical_name).name
            if not t_fname.endswith(".md"):
                t_fname += ".md"
            if not opts.dry_run:
                tx.write_created_file(dst_wt / f".port_session/{ids.port_id}/memory/{t_fname}", tm.content, mode=0o600)
        for im in [m for m in ws_memories if m.kind == "auto_index"]:
            rewritten = _rewrite_memory_links(im.content, f".port_session/{ids.port_id}/memory")
            raw_b = rewritten.encode("utf-8")
            if len(raw_b) > 12_288:
                ov_rel = f".port_session/{ids.port_id}/memory/overflow-index.md"
                if not opts.dry_run:
                    tx.write_created_file(dst_wt / ov_rel, rewritten, mode=0o600)
                rewritten = raw_b[:11_800].decode("utf-8", errors="ignore").rstrip() + f"\n\nFull index: `{ov_rel}`"
            codex_priv_dev.append(rewritten.strip())
            res.manifest_items.append(
                ManifestEnvItem(
                    category="memory", logical_name=im.logical_name, source_scope=im.scope,
                    target_scope="codex_profile", source_digest_sha256=im.sha256,
                    target_rel_path=f"{ids.port_id}.config.toml", status="ported",
                )
            )
        art_refs: list[str] = []
        for sm in [m for m in ws_memories if m.kind in ("walkthrough", "scratch", "codex_stage1")]:
            rel_a = f".port_session/{ids.port_id}/artifacts/{Path(sm.logical_name).name}"
            if not opts.dry_run:
                tx.write_created_file(dst_wt / rel_a, sm.content, mode=0o600)
            art_refs.append(rel_a)
            res.manifest_items.append(
                ManifestEnvItem(
                    category="memory", logical_name=sm.logical_name, source_scope=sm.scope,
                    target_scope="workspace_artifact", source_digest_sha256=sm.sha256, target_rel_path=rel_a, status="ported",
                )
            )
        if bundle.tasks:
            rel_t = f".port_session/{ids.port_id}/artifacts/task.md"
            if not opts.dry_run:
                tx.write_created_file(dst_wt / rel_t, _render_tasks_markdown(bundle.tasks), mode=0o600)
            art_refs.append(rel_t)
        if bundle.plan_markdown and bundle.plan_markdown.strip():
            rel_p = f".port_session/{ids.port_id}/artifacts/implementation_plan.md"
            if not opts.dry_run:
                tx.write_created_file(dst_wt / rel_p, bundle.plan_markdown, mode=0o600)
            art_refs.append(rel_p)
        if art_refs:
            codex_priv_dev.append(
                "Ported session artifacts available in workspace:\n" + "\n".join(f"- `{r}`" for r in art_refs)
            )

        repo_patch: dict[str, Any] = {}
        priv_patch: dict[str, Any] = {}
        l2_keys: list[list[str]] = []
        if codex_repo_dev:
            repo_patch["developer_instructions"] = "\n\n---\n\n".join(codex_repo_dev)
            l2_keys.append(["developer_instructions"])
        if codex_fallbacks:
            repo_patch["project_doc_fallback_filenames"] = codex_fallbacks
            l2_keys.append(["project_doc_fallback_filenames"])
        if codex_needed_max is not None:
            repo_patch["project_doc_max_bytes"] = codex_needed_max
            l2_keys.append(["project_doc_max_bytes"])
        if codex_priv_dev:
            priv_patch["developer_instructions"] = "\n\n---\n\n".join(codex_priv_dev)

        if repo_patch or priv_patch:
            codex_home = Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex"))
            trusted = _resolve_codex_trust(codex_home, dst_roots, tx, opts)
            c_flags = _apply_codex_4layer_patch(
                codex_home, dst_wt, repo_patch, priv_patch, l2_keys, ids, tx, trusted, opts.dry_run
            )
            res.cli_flags.extend(c_flags)
            if trusted and repo_patch:
                exclude_rels.append("/.codex/config.toml")

    if exclude_rels or dst_roots.is_git:
        _register_exclude_paths(str(dst_wt), target_cwd, ids.port_id, exclude_rels, opts.commit_env, tx, opts.dry_run)

    return res
