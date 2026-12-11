"""Comment-preserving tomlkit AST editor and Codex 4-layer config merger (SPEC-02 §2.2.D)."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import tomlkit
from tomlkit.container import Container
from tomlkit.items import Table

from port_session.utils.frontmatter import strip_markdown_fence, upsert_markdown_fence

_RESERVED_PATCH_KEYS = {
    "developer_instructions",
    "project_doc_max_bytes",
    "project_doc_fallback_filenames",
    "writable_roots",
    "network_access",
    "sandbox_workspace_write",
    "mcp_servers",
}


def _unique_ordered(seq: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in seq:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


def _toml_literal(val: Any) -> str:
    return tomlkit.item(val).as_string()


def _extract_sww_roots(mapping: Any) -> list[str] | None:
    if not isinstance(mapping, dict):
        return None
    sww = mapping.get("sandbox_workspace_write")
    if isinstance(sww, dict) and "writable_roots" in sww and sww["writable_roots"] is not None:
        return [str(x) for x in sww["writable_roots"]]
    if "writable_roots" in mapping and mapping["writable_roots"] is not None:
        return [str(x) for x in mapping["writable_roots"]]
    return None


def _extract_sww_net(mapping: Any) -> bool | None:
    if not isinstance(mapping, dict):
        return None
    sww = mapping.get("sandbox_workspace_write")
    if isinstance(sww, dict) and "network_access" in sww and sww["network_access"] is not None:
        return bool(sww["network_access"])
    if "network_access" in mapping and mapping["network_access"] is not None:
        return bool(mapping["network_access"])
    return None


def _clean_dev_separators(text: str) -> str:
    cleaned = re.sub(r"(?:\r?\n)*---(?:\r?\n)*---(?:\r?\n)*", "\n\n---\n\n", text)
    cleaned = re.sub(r"\A(?:\s*---\s*)+", "", cleaned)
    cleaned = re.sub(r"(?:\s*---\s*)+\Z", "", cleaned)
    return cleaned.strip()


def _strip_dev_fence(val: str | None, port_id: str) -> str | None:
    if not val:
        return None
    stripped = _clean_dev_separators(strip_markdown_fence(val, port_id))
    return stripped or None


def _ensure_subtable(doc: Any, key: str, super_table: bool = False) -> Any:
    if key not in doc or not isinstance(doc[key], dict):
        doc[key] = tomlkit.table(is_super_table=super_table)
    return doc[key]


def _apply_dict_into_table(target_tbl: Any, src_dict: dict[str, Any]) -> None:
    for k, v in src_dict.items():
        if v is None:
            continue
        if isinstance(v, dict):
            sub = _ensure_subtable(target_tbl, k)
            _apply_dict_into_table(sub, v)
        else:
            target_tbl[k] = v


def merge_codex_4layer_config(
    layer4_path: Path,
    layer2_path: Path,
    repo_patch: dict[str, Any],
    private_patch: dict[str, Any],
    port_id: str,
    trusted: bool,
) -> tuple[str | None, str, list[str]]:
    """Merge Codex Layer-4 (~/.codex/config.toml), Layer-2 (.codex/config.toml), repo, & private patches.

    Returns (layer2_toml_or_none, layer3_profile_toml, cli_c_argv_pairs).
    """
    l4_doc = tomlkit.parse(layer4_path.read_text(encoding="utf-8")) if layer4_path.is_file() else tomlkit.document()
    l2_existed = layer2_path.is_file()
    l2_doc = tomlkit.parse(layer2_path.read_text(encoding="utf-8")) if l2_existed else tomlkit.document()

    l4_dev = str(l4_doc["developer_instructions"]) if "developer_instructions" in l4_doc else None
    l2_dev_raw = str(l2_doc["developer_instructions"]) if "developer_instructions" in l2_doc else None
    l2_dev_clean = _strip_dev_fence(l2_dev_raw, port_id)

    repo_dev_raw = repo_patch.get("developer_instructions")
    priv_dev_raw = private_patch.get("developer_instructions")
    repo_dev_fenced = upsert_markdown_fence("", port_id, "", str(repo_dev_raw)).strip() if repo_dev_raw else None

    l4_max = int(l4_doc["project_doc_max_bytes"]) if "project_doc_max_bytes" in l4_doc else None
    l2_max = int(l2_doc["project_doc_max_bytes"]) if "project_doc_max_bytes" in l2_doc else None
    repo_max = repo_patch.get("project_doc_max_bytes")
    priv_max = private_patch.get("project_doc_max_bytes")

    l4_fb = [str(x) for x in l4_doc.get("project_doc_fallback_filenames", [])]
    l2_fb = [str(x) for x in l2_doc.get("project_doc_fallback_filenames", [])]
    repo_fb = [str(x) for x in repo_patch.get("project_doc_fallback_filenames", [])]
    priv_fb = [str(x) for x in private_patch.get("project_doc_fallback_filenames", [])]

    l4_roots = _extract_sww_roots(l4_doc)
    l2_roots = _extract_sww_roots(l2_doc)
    repo_roots = _extract_sww_roots(repo_patch)
    priv_roots = _extract_sww_roots(private_patch)

    l4_net = _extract_sww_net(l4_doc)
    l2_net = _extract_sww_net(l2_doc)
    repo_net = _extract_sww_net(repo_patch)
    priv_net = _extract_sww_net(private_patch)

    # Full 4-layer merged values (used in Layer 3 profile and Layer 1 -c shadow guard)
    full_dev = "\n\n---\n\n".join(
        p for p in (l4_dev, l2_dev_clean, str(repo_dev_raw) if repo_dev_raw else None, str(priv_dev_raw) if priv_dev_raw else None) if p
    )
    has_any_max = any(x is not None for x in (l4_max, l2_max, repo_max, priv_max))
    full_max = (
        max(x for x in (l4_max or 32768, l2_max or 32768, int(repo_max or 0), int(priv_max or 0)))
        if has_any_max
        else None
    )
    full_fb = _unique_ordered([*l4_fb, *l2_fb, *repo_fb, *priv_fb])
    has_any_roots = any(x is not None for x in (l4_roots, l2_roots, repo_roots, priv_roots))
    full_roots = (
        _unique_ordered([*(l4_roots or []), *(l2_roots or []), *(repo_roots or []), *(priv_roots or [])])
        if has_any_roots
        else None
    )
    net_candidates = [x for x in (l4_net, l2_net, repo_net, priv_net) if x is not None]
    full_net = all(net_candidates) if net_candidates else None

    # Build Layer 2 (.codex/config.toml) when trusted (ZERO private_patch values!)
    layer2_out: str | None = None
    if trusted:
        l2_mutated = False
        if repo_dev_fenced:
            l2_repo_dev = "\n\n---\n\n".join(p for p in (l4_dev, l2_dev_clean, repo_dev_fenced) if p)
            l2_doc["developer_instructions"] = l2_repo_dev
            l2_mutated = True
        if repo_max is not None:
            l2_doc["project_doc_max_bytes"] = max(l4_max or 32768, l2_max or 32768, int(repo_max))
            l2_mutated = True
        if repo_fb:
            l2_doc["project_doc_fallback_filenames"] = _unique_ordered([*l4_fb, *l2_fb, *repo_fb])
            l2_mutated = True
        if repo_roots is not None or repo_net is not None:
            sww_tbl = _ensure_subtable(l2_doc, "sandbox_workspace_write")
            if repo_roots is not None:
                sww_tbl["writable_roots"] = _unique_ordered([*(l4_roots or []), *(l2_roots or []), *repo_roots])
            if repo_net is not None:
                eff_repo_net = all(x for x in (l4_net, l2_net, repo_net) if x is not None)
                sww_tbl["network_access"] = eff_repo_net
            l2_mutated = True
        if isinstance(repo_patch.get("mcp_servers"), dict) and repo_patch["mcp_servers"]:
            mcp_tbl = _ensure_subtable(l2_doc, "mcp_servers", super_table=True)
            for srv_name, srv_cfg in repo_patch["mcp_servers"].items():
                srv_tbl = _ensure_subtable(mcp_tbl, srv_name)
                _apply_dict_into_table(srv_tbl, srv_cfg)
            l2_mutated = True
        for extra_k, extra_v in repo_patch.items():
            if extra_k not in _RESERVED_PATCH_KEYS and extra_v is not None:
                l2_doc[extra_k] = extra_v
                l2_mutated = True

        if l2_mutated or l2_existed:
            layer2_out = tomlkit.dumps(l2_doc)

    # Build Layer 3 ($CODEX_HOME/ps-<hex>.config.toml)
    l3_doc = tomlkit.document()
    if full_dev:
        l3_doc["developer_instructions"] = full_dev
    if full_max is not None and (priv_max is not None or not trusted):
        l3_doc["project_doc_max_bytes"] = full_max
    if full_fb and (priv_fb or not trusted):
        l3_doc["project_doc_fallback_filenames"] = full_fb
    if (full_roots is not None and (priv_roots is not None or not trusted)) or (
        full_net is not None and (priv_net is not None or not trusted)
    ):
        l3_sww = _ensure_subtable(l3_doc, "sandbox_workspace_write")
        if full_roots is not None:
            l3_sww["writable_roots"] = full_roots
        if full_net is not None:
            l3_sww["network_access"] = full_net

    l3_mcps: dict[str, Any] = {}
    if not trusted and isinstance(repo_patch.get("mcp_servers"), dict):
        l3_mcps.update(repo_patch["mcp_servers"])
    if isinstance(private_patch.get("mcp_servers"), dict):
        l3_mcps.update(private_patch["mcp_servers"])
    if l3_mcps:
        mcp_tbl3 = _ensure_subtable(l3_doc, "mcp_servers", super_table=True)
        for srv_name, srv_cfg in l3_mcps.items():
            srv_tbl3 = _ensure_subtable(mcp_tbl3, srv_name)
            _apply_dict_into_table(srv_tbl3, srv_cfg)

    extra_sources = [private_patch] if trusted else [repo_patch, private_patch]
    for patch_src in extra_sources:
        for extra_k, extra_v in patch_src.items():
            if extra_k not in _RESERVED_PATCH_KEYS and extra_v is not None:
                l3_doc[extra_k] = extra_v

    layer3_out = tomlkit.dumps(l3_doc)

    # Layer-1 CLI -c overrides when trusted Layer 2 (.codex/config.toml) shadows Layer 3
    cli_c: list[str] = []
    if trusted and (l2_existed or layer2_out is not None):
        eff_l2_dev = str(l2_doc["developer_instructions"]) if "developer_instructions" in l2_doc else None
        if eff_l2_dev is not None and full_dev and eff_l2_dev != full_dev:
            cli_c.extend(["-c", f"developer_instructions={_toml_literal(full_dev)}"])

        eff_l2_max = int(l2_doc["project_doc_max_bytes"]) if "project_doc_max_bytes" in l2_doc else None
        if eff_l2_max is not None and full_max is not None and eff_l2_max != full_max:
            cli_c.extend(["-c", f"project_doc_max_bytes={_toml_literal(full_max)}"])

        eff_l2_fb = (
            [str(x) for x in l2_doc["project_doc_fallback_filenames"]]
            if "project_doc_fallback_filenames" in l2_doc
            else None
        )
        if eff_l2_fb is not None and full_fb and eff_l2_fb != full_fb:
            cli_c.extend(["-c", f"project_doc_fallback_filenames={_toml_literal(full_fb)}"])

        eff_l2_roots = _extract_sww_roots(l2_doc)
        if eff_l2_roots is not None and full_roots is not None and eff_l2_roots != full_roots:
            cli_c.extend(["-c", f"sandbox_workspace_write.writable_roots={_toml_literal(full_roots)}"])

        eff_l2_net = _extract_sww_net(l2_doc)
        if eff_l2_net is not None and full_net is not None and eff_l2_net != full_net:
            cli_c.extend(["-c", f"sandbox_workspace_write.network_access={_toml_literal(full_net)}"])

    return layer2_out, layer3_out, cli_c


merge_codex_4layer = merge_codex_4layer_config


def upsert_codex_project_trust(cfg_path: Path, trusted_paths: list[str]) -> tuple[str, list[list[str]]]:
    """Comment-preserving upsert of [projects.\"<path>\"] trust_level = \"trusted\" using segment paths."""
    doc = tomlkit.parse(cfg_path.read_text(encoding="utf-8")) if cfg_path.is_file() else tomlkit.document()
    tracked_key_paths: list[list[str]] = []
    if not trusted_paths:
        return tomlkit.dumps(doc), tracked_key_paths

    projects_tbl = _ensure_subtable(doc, "projects", super_table=True)
    for path_key in trusted_paths:
        existing_entry = projects_tbl.get(path_key)
        if isinstance(existing_entry, dict) and existing_entry.get("trust_level") == "trusted":
            continue
        if isinstance(existing_entry, dict):
            existing_entry["trust_level"] = "trusted"
        else:
            proj_entry = tomlkit.table()
            proj_entry["trust_level"] = "trusted"
            projects_tbl[path_key] = proj_entry
        tracked_key_paths.append(["projects", path_key])

    return tomlkit.dumps(doc), tracked_key_paths


def _lookup_segments(doc: Any, segments: list[str]) -> tuple[bool, Any]:
    cur = doc
    for seg in segments:
        if not isinstance(cur, (dict, Container, Table)) or seg not in cur:
            return False, None
        cur = cur[seg]
    return True, cur


def _delete_and_prune_empty_ancestors(doc: Any, segments: list[str], bak_doc: Any | None) -> None:
    if not segments:
        return
    parents: list[tuple[Any, str]] = []
    cur = doc
    for seg in segments[:-1]:
        if not isinstance(cur, (dict, Container, Table)) or seg not in cur:
            return
        parents.append((cur, seg))
        cur = cur[seg]

    leaf = segments[-1]
    if isinstance(cur, (dict, Container, Table)) and leaf in cur:
        del cur[leaf]

    # Prune empty tables created solely by port-session (not present in backup)
    for depth in range(len(parents) - 1, -1, -1):
        parent_container, key_seg = parents[depth]
        child_obj = parent_container.get(key_seg)
        if isinstance(child_obj, (dict, Table)) and len(child_obj) == 0:
            existed_in_bak, _ = _lookup_segments(bak_doc, segments[: depth + 1]) if bak_doc is not None else (False, None)
            if not existed_in_bak:
                del parent_container[key_seg]
            else:
                break
        else:
            break


def remove_ported_toml_keys(
    toml_text: str,
    port_id: str,
    tracked_key_paths: list[list[str]],
    backup_toml_text: str | None = None,
) -> str:
    """Surgically remove ported TOML keys or restore overwritten pre-existing keys from backup."""
    if not toml_text.strip():
        return ""

    doc = tomlkit.parse(toml_text)
    bak_doc = tomlkit.parse(backup_toml_text) if backup_toml_text and backup_toml_text.strip() else None

    # Strip <!-- BEGIN/END PORT-SESSION:<port_id> --> fence inside developer_instructions if present
    if "developer_instructions" in doc and isinstance(doc["developer_instructions"], str):
        orig_dev = str(doc["developer_instructions"])
        if f"PORT-SESSION:{port_id}" in orig_dev:
            cleaned_dev = _strip_dev_fence(orig_dev, port_id)
            if cleaned_dev:
                doc["developer_instructions"] = cleaned_dev
            else:
                existed_dev, bak_dev = (
                    _lookup_segments(bak_doc, ["developer_instructions"]) if bak_doc is not None else (False, None)
                )
                if existed_dev:
                    doc["developer_instructions"] = bak_dev
                else:
                    del doc["developer_instructions"]

    for segs in tracked_key_paths:
        if not segs:
            continue
        if segs == ["developer_instructions"]:
            existed_dev, bak_dev = (
                _lookup_segments(bak_doc, ["developer_instructions"]) if bak_doc is not None else (False, None)
            )
            if "developer_instructions" in doc:
                cur_dev = str(doc["developer_instructions"])
                if f"PORT-SESSION:{port_id}" not in orig_dev if "orig_dev" in locals() else True:
                    if existed_dev:
                        doc["developer_instructions"] = bak_dev
                    else:
                        del doc["developer_instructions"]
            elif existed_dev:
                doc["developer_instructions"] = bak_dev
            continue

        existed_in_bak, bak_val = _lookup_segments(bak_doc, segs) if bak_doc is not None else (False, None)
        if existed_in_bak:
            cur = doc
            for seg in segs[:-1]:
                cur = _ensure_subtable(cur, seg)
            cur[segs[-1]] = bak_val
        else:
            _delete_and_prune_empty_ancestors(doc, segs, bak_doc)

    return tomlkit.dumps(doc)
