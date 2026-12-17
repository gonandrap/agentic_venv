"""Conda-style isolated virtual environment store, auth bridges, dynamic overlay mount, and live sync."""

from __future__ import annotations

from collections.abc import Callable, Iterator
import contextlib
from datetime import datetime, timezone
import hashlib
import inspect
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from typing import Any

import tomlkit

from agentic_venv.adapters.agy import AgyAdapter
from agentic_venv.adapters.base import VendorAdapter
from agentic_venv.adapters.claude import ClaudeAdapter, _upsert_sessions_index
from agentic_venv.adapters.codex import CodexAdapter
from agentic_venv.archive import collect_embedded_files, write_avenv_archive
from agentic_venv.git_ops import (
    _run_git,
    clone_dirty_worktree,
    clone_plain_dir_cow,
    inspect_git_state,
    pack_git_content,
)
from agentic_venv.models import (
    AgenticVenvError,
    AvenvManifest,
    EnvironmentBundle,
    EnvWriteResult,
    ExitCode,
    GitRoots,
    HookItem,
    InactiveItemRecord,
    IRTurn,
    LineageHop,
    MCPServerItem,
    MemoryItem,
    PermissionProfile,
    PortIds,
    PortOptions,
    RollbackJournalV2,
    ScopeMode,
    SessionIR,
    SkillItem,
    SnapshotMode,
    SourceDispositionJournal,
    VendorId,
    VenvMetadata,
    WorktreeJournal,
)
from agentic_venv.selectors import (
    ALL_PARTS,
    filter_environment_bundle,
    filter_session_ir,
    parse_part_tokens,
)
from agentic_venv.transactions import TransactionManager
from agentic_venv.translators.capsule import normalize_turns_for_target, render_capsule_markdown
from agentic_venv.translators.hooks import _map_hook_event
from agentic_venv.translators.mcp_permissions import (
    _compile_single_mcp_for_agy,
    _has_plaintext_mcp_secret,
    _shorten_mcp_name,
    _try_parse_prefix_tokens,
)
from agentic_venv.utils.frontmatter import parse_frontmatter
from agentic_venv.utils.paths import (
    atomic_write_0600,
    canonical_path,
    encode_claude_project_slug,
    ensure_dir_0700,
    find_claude_project_dirs,
    generate_uuid4,
    generate_uuid7,
    git_exclude_remove,
    get_agentic_venv_home,
    resolve_git_roots,
)
from agentic_venv.utils.toml_merge import upsert_codex_project_trust

_SAFE_VENV_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _sha256_str(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _get_adapter(vendor: VendorId) -> VendorAdapter:
    if vendor == "claude":
        return ClaudeAdapter()
    if vendor == "codex":
        return CodexAdapter()
    if vendor == "agy":
        return AgyAdapter()
    raise AgenticVenvError(
        "ERR_INVALID_VENDOR",
        f"Unsupported vendor '{vendor}'.",
        ExitCode.PREFLIGHT_BLOCKED,
    )


@contextlib.contextmanager
def _temp_environ(overrides: dict[str, str | None]) -> Iterator[None]:
    saved: dict[str, str | None] = {k: os.environ.get(k) for k in overrides}
    try:
        for k, val in overrides.items():
            if val is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = val
        yield
    finally:
        for k, prev in saved.items():
            if prev is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = prev


def _strip_dir_from_path(raw_path: str, target_dir: Path) -> str:
    if not raw_path:
        return ""
    raw_t = os.path.normpath(str(target_dir))
    try:
        canon_t = canonical_path(target_dir)
    except OSError:
        canon_t = raw_t
    kept: list[str] = []
    for entry in raw_path.split(os.pathsep):
        if not entry:
            continue
        norm_e = os.path.normpath(entry)
        if norm_e == raw_t or norm_e == canon_t:
            continue
        try:
            if canonical_path(entry) == canon_t:
                continue
        except OSError:
            pass
        kept.append(entry)
    return os.pathsep.join(kept)


@contextlib.contextmanager
def _isolated_vendor_env(venv_dir: Path) -> Iterator[dict[str, str]]:
    claude_cfg = ensure_dir_0700(venv_dir / "vendor_home" / "claude")
    codex_cfg = ensure_dir_0700(venv_dir / "vendor_home" / "codex")
    claude_tmp = ensure_dir_0700(venv_dir / "vendor_home" / "claude_tmp")
    cleaned_path = _strip_dir_from_path(os.environ.get("PATH", ""), venv_dir / "bin")
    active_dir = os.environ.get("AGENTIC_VENV_DIR", "").strip()
    if active_dir:
        cleaned_path = _strip_dir_from_path(cleaned_path, Path(active_dir) / "bin")
    overrides: dict[str, str] = {
        "CLAUDE_CONFIG_DIR": str(claude_cfg),
        "CODEX_HOME": str(codex_cfg),
        "CLAUDE_CODE_TMPDIR": str(claude_tmp),
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_NOSYSTEM": "1",
        "PATH": cleaned_path,
    }
    with _temp_environ(overrides):  # type: ignore[arg-type]
        yield overrides


def detect_host_globals(vendor: VendorId, codex_home: Path | None = None) -> list[str]:
    """Enumerate present host-global paths that remain visible when OS $HOME is preserved."""
    if vendor == "claude":
        return []

    home = Path.home()
    found: list[str] = []

    if vendor == "agy":
        gemini = home / ".gemini"
        file_cands = [
            gemini / "GEMINI.md",
            gemini / "AGENTS.md",
            gemini / "config" / "GEMINI.md",
            gemini / "config" / "AGENTS.md",
            gemini / "config" / "hooks.json",
            gemini / "config" / "mcp_config.json",
        ]
        for fc in file_cands:
            if fc.is_file() or os.path.islink(fc):
                found.append(str(fc))

        dir_cands = [
            gemini / "config" / "plugins",
            gemini / "config" / "rules",
            gemini / "config" / "skills",
            gemini / "config" / "agents",
            gemini / "skills",
        ]
        for dc in dir_cands:
            if dc.is_dir():
                for child in sorted(dc.iterdir(), key=lambda p: p.name):
                    if not child.name.startswith("."):
                        found.append(str(child))

        agents_skills = home / ".agents" / "skills"
        if agents_skills.is_dir():
            for sk_dir in sorted(agents_skills.iterdir(), key=lambda p: p.name):
                if not sk_dir.name.startswith(".") and (sk_dir / "SKILL.md").is_file():
                    found.append(str(sk_dir))
        return found

    if vendor == "codex":
        agents_skills = home / ".agents" / "skills"
        if not agents_skills.is_dir():
            return []

        eff_codex = codex_home or (
            Path(os.environ["CODEX_HOME"]) if os.environ.get("CODEX_HOME", "").strip() else (home / ".codex")
        )
        disabled: set[str] = set()
        cfg_file = eff_codex / "config.toml"
        if cfg_file.is_file():
            try:
                doc = tomlkit.parse(cfg_file.read_text(encoding="utf-8"))
                skills_tbl = doc.get("skills")
                cfg_list = skills_tbl.get("config") if isinstance(skills_tbl, dict) else None
                if isinstance(cfg_list, list):
                    for ent in cfg_list:
                        if isinstance(ent, dict) and ent.get("enabled") is False and ent.get("path"):
                            raw_p = str(ent["path"])
                            disabled.add(raw_p)
                            try:
                                rp = canonical_path(raw_p)
                                disabled.add(rp)
                                p_obj = Path(rp)
                                if p_obj.name.upper() == "SKILL.MD":
                                    disabled.add(canonical_path(p_obj.parent))
                            except OSError:
                                pass
            except Exception:
                pass

        for sk_dir in sorted(agents_skills.iterdir(), key=lambda p: p.name):
            if sk_dir.name.startswith(".") or not (sk_dir / "SKILL.md").is_file():
                continue
            sk_real = canonical_path(sk_dir)
            md_real = canonical_path(sk_dir / "SKILL.md")
            if {str(sk_dir), str(sk_dir / "SKILL.md"), sk_real, md_real}.isdisjoint(disabled):
                found.append(str(sk_dir))
        return found

    raise AgenticVenvError("ERR_INVALID_VENDOR", f"Unknown vendor '{vendor}'.", ExitCode.PREFLIGHT_BLOCKED)


def _is_git_tracked(workdir: str, rel_posix: str) -> bool:
    roots = resolve_git_roots(workdir)
    if not roots.is_git:
        return False
    proc = _run_git(roots.worktree_root, "ls-files", "--error-unmatch", "--", rel_posix)
    return proc.returncode == 0


def _resolve_info_exclude_file(workdir: str) -> Path | None:
    real_wd = canonical_path(workdir)
    roots = resolve_git_roots(real_wd)
    if not roots.is_git:
        return None
    proc = _run_git(real_wd, "rev-parse", "--path-format=absolute", "--git-path", "info/exclude")
    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    raw_excl = Path(proc.stdout.strip())
    raw_excl.parent.mkdir(parents=True, exist_ok=True)
    return Path(canonical_path(raw_excl.parent)) / raw_excl.name


def _venv_git_exclude_upsert(workdir: str, venv_name: str, rel_paths: list[str]) -> str | None:
    excl_path = _resolve_info_exclude_file(workdir)
    if excl_path is None:
        return None

    normalized: list[str] = []
    seen: set[str] = set()
    for p in rel_paths:
        clean = p.strip().replace("\\", "/")
        if not clean:
            continue
        if not clean.startswith("/"):
            clean = f"/{clean}"
        if clean not in seen:
            seen.add(clean)
            normalized.append(clean)

    begin_marker = f"# BEGIN agentic-venv {venv_name}"
    end_marker = f"# END agentic-venv {venv_name}"
    if not normalized:
        _venv_git_exclude_remove(str(excl_path), venv_name)
        return str(excl_path)

    block_str = "\n".join([begin_marker, *normalized, end_marker]) + "\n"
    existing = excl_path.read_text(encoding="utf-8") if excl_path.exists() else ""
    fence_re = re.compile(
        r"(?m)^" + re.escape(begin_marker) + r"\r?\n[\s\S]*?^" + re.escape(end_marker) + r"\r?\n?"
    )
    if fence_re.search(existing):
        updated = fence_re.sub(block_str, existing, count=1)
    elif existing and not existing.endswith("\n"):
        updated = existing + "\n" + block_str
    else:
        updated = existing + block_str
    excl_path.write_text(updated, encoding="utf-8")
    return str(excl_path)


def _venv_git_exclude_remove(workdir_or_exclude: str, venv_name: str) -> None:
    cand = Path(workdir_or_exclude)
    excl_path = cand if cand.is_file() else _resolve_info_exclude_file(workdir_or_exclude)
    if excl_path is None or not excl_path.is_file():
        return
    existing = excl_path.read_text(encoding="utf-8")
    begin_marker = f"# BEGIN agentic-venv {venv_name}"
    end_marker = f"# END agentic-venv {venv_name}"
    fence_re = re.compile(
        r"(?m)^" + re.escape(begin_marker) + r"\r?\n[\s\S]*?^" + re.escape(end_marker) + r"\r?\n?"
    )
    updated = fence_re.sub("", existing)
    if updated != existing:
        excl_path.write_text(updated, encoding="utf-8")


def _hook_incompat_reason(
    hook: HookItem,
    src_vendor: VendorId,
    target_vendor: VendorId,
) -> tuple[str, str] | None:
    if hook.event in ("Notification", "notify"):
        if target_vendor == "claude":
            return None
        return (
            f"Hook event '{hook.event}' has no target analog on {target_vendor}.",
            "WARN_HOOK_NOTIFICATION_SKIPPED",
        )
    if hook.event in ("WorktreeCreate", "WorktreeRemove"):
        if target_vendor == "claude":
            return None
        return (
            f"Hook event '{hook.event}' has no target analog on {target_vendor}.",
            "WARN_HOOK_WORKTREE_LIFECYCLE_SKIPPED",
        )

    if target_vendor == "agy":
        if hook.event == "PreToolUse" and hook.handler_type in ("prompt", "http", "agent", "mcp_tool"):
            return (
                f"PreToolUse '{hook.handler_type}' validator has no native analog on agy.",
                "WARN_HOOK_VALIDATOR_UNSUPPORTED",
            )
        if hook.handler_type in ("prompt", "agent", "mcp_tool"):
            return (
                f"Hook handler '{hook.handler_type}' on '{hook.event}' is unsupported on agy.",
                "WARN_HOOK_VALIDATOR_UNSUPPORTED",
            )
        mapped_ev, _, w_code = _map_hook_event(hook.event, src_vendor, "agy")
        if mapped_ev is None:
            return (
                f"Hook event '{hook.event}' is unsupported on agy.",
                w_code or "WARN_HOOK_EVENT_UNSUPPORTED",
            )
        return None

    if target_vendor == "codex":
        if hook.handler_type == "mcp_tool" and src_vendor != "codex":
            return (
                "Cross-vendor mcp_tool hook handler is unsupported on codex.",
                "WARN_HOOK_MCP_TOOL_UNSUPPORTED",
            )
        mapped_ev, _, w_code = _map_hook_event(hook.event, src_vendor, "codex")
        if mapped_ev is None:
            return (
                f"Hook event '{hook.event}' is unsupported on codex.",
                w_code or "WARN_HOOK_EVENT_UNSUPPORTED",
            )
        return None

    # target_vendor == "claude"
    if hook.handler_type == "mcp_tool":
        return (
            "mcp_tool hook handler is unsupported on claude.",
            "WARN_HOOK_MCP_TOOL_UNSUPPORTED",
        )
    mapped_ev, _, w_code = _map_hook_event(hook.event, src_vendor, "claude")
    if mapped_ev is None:
        return (
            f"Hook event '{hook.event}' is unsupported on claude.",
            w_code or "WARN_HOOK_EVENT_UNSUPPORTED",
        )
    return None


def evaluate_target_compatibility(
    bundle: EnvironmentBundle,
    target_vendor: VendorId,
    prior_inactive: list[InactiveItemRecord] | None = None,
) -> tuple[EnvironmentBundle, list[InactiveItemRecord]]:
    """Partition an EnvironmentBundle into active items for `target_vendor` + `InactiveItemRecord`s."""
    origin_lookup: dict[tuple[str, str], VendorId] = {
        (rec.category, rec.logical_name): rec.origin_vendor for rec in (prior_inactive or [])
    }
    inactive: list[InactiveItemRecord] = []

    def _filter_mcps(servers: list[MCPServerItem]) -> list[MCPServerItem]:
        kept: list[MCPServerItem] = []
        for srv in servers:
            is_ws = srv.transport == "ws" or (srv.url or "").lower().startswith(("ws://", "wss://"))
            if is_ws and target_vendor in ("codex", "agy"):
                orig = origin_lookup.get(("mcp_server", srv.name), bundle.source_vendor)
                inactive.append(
                    InactiveItemRecord(
                        category="mcp_server",
                        logical_name=srv.name,
                        origin_vendor=orig,
                        reason=f"WebSocket MCP server '{srv.name}' is unsupported on {target_vendor}.",
                        warning_code="WARN_MCP_WS_UNSUPPORTED",
                    )
                )
            else:
                kept.append(srv.model_copy(deep=True))
        return kept

    def _filter_hooks(hooks: list[HookItem]) -> list[HookItem]:
        kept: list[HookItem] = []
        for idx, hk in enumerate(hooks):
            incompat = _hook_incompat_reason(hk, bundle.source_vendor, target_vendor)
            if incompat is not None:
                reason, w_code = incompat
                lname = f"{hk.event}[{idx}]:{hk.handler_type}"
                orig = origin_lookup.get(("hook", lname), bundle.source_vendor)
                inactive.append(
                    InactiveItemRecord(
                        category="hook",
                        logical_name=lname,
                        origin_vendor=orig,
                        reason=reason,
                        warning_code=w_code,
                    )
                )
            else:
                kept.append(hk.model_copy(deep=True))
        return kept

    active_mcps = _filter_mcps(bundle.mcp_servers)
    active_hooks = _filter_hooks(bundle.hooks)
    active_plugins = [
        p.model_copy(
            deep=True,
            update={
                "mcp_servers": _filter_mcps(p.mcp_servers),
                "hooks": _filter_hooks(p.hooks),
            },
        )
        for p in bundle.plugins
    ]

    active_bundle = bundle.model_copy(
        deep=True,
        update={
            "mcp_servers": active_mcps,
            "hooks": active_hooks,
            "plugins": active_plugins,
        },
    )
    return active_bundle, inactive


def _make_build_tx(tx_dir: Path, ids: PortIds, src_vendor: VendorId, dst_vendor: VendorId, workdir: str) -> TransactionManager:
    tx = TransactionManager(tx_dir, ids)
    tx.initialize(
        RollbackJournalV2(
            port_uuid=ids.port_uuid,
            port_id=ids.port_id,
            created_at=_utc_now_iso(),
            source_vendor=src_vendor,
            target_vendor=dst_vendor,
            workdir_realpath=workdir,
            git_worktree=WorktreeJournal(mode="in-place", is_git=False),
            source_disposition=SourceDispositionJournal(
                session_id="00000000-0000-4000-8000-000000000000",
                source_cwd_realpath=workdir,
                mode="keep",
                backup_dir=str(tx_dir),
                target_session_id=ids.target_session_id,
            ),
        )
    )
    return tx


def _bridge_auth(
    vendor: VendorId,
    venv_dir: Path,
    workdir_realpath: str,
    host_claude_dir: Path,
    host_codex_dir: Path,
) -> None:
    """Bridge read-only OAuth credentials into isolated vendor_home without copying user MCPs/settings."""
    if vendor == "claude":
        iso_claude = ensure_dir_0700(venv_dir / "vendor_home" / "claude")
        oauth_account: dict[str, Any] | None = None
        for cand_json in (host_claude_dir / ".claude.json", Path.home() / ".claude.json"):
            if cand_json.is_file():
                try:
                    h_doc = json.loads(cand_json.read_text(encoding="utf-8"))
                    if isinstance(h_doc, dict) and isinstance(h_doc.get("oauthAccount"), dict):
                        oauth_account = dict(h_doc["oauthAccount"])
                        break
                except (OSError, json.JSONDecodeError):
                    pass

        iso_json = iso_claude / ".claude.json"
        doc: dict[str, Any] = {}
        if iso_json.is_file():
            try:
                loaded = json.loads(iso_json.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    doc = loaded
            except (OSError, json.JSONDecodeError):
                doc = {}
        doc["hasCompletedOnboarding"] = True
        if oauth_account is not None:
            doc["oauthAccount"] = oauth_account
        doc.pop("mcpServers", None)
        projs = doc.setdefault("projects", {})
        if isinstance(projs, dict):
            p_entry = projs.setdefault(workdir_realpath, {})
            if isinstance(p_entry, dict):
                p_entry["hasTrustDialogAccepted"] = True
                p_entry.pop("mcpServers", None)
        atomic_write_0600(iso_json, json.dumps(doc, indent=2) + "\n")

        for cred_cand in (host_claude_dir / ".credentials.json", Path.home() / ".claude" / ".credentials.json"):
            if cred_cand.is_file():
                cred_dst = iso_claude / ".credentials.json"
                if os.path.lexists(cred_dst):
                    cred_dst.unlink()
                os.symlink(canonical_path(cred_cand), cred_dst)
                break

    elif vendor == "codex":
        iso_codex = ensure_dir_0700(venv_dir / "vendor_home" / "codex")
        for auth_cand in (host_codex_dir / "auth.json", Path.home() / ".codex" / "auth.json"):
            if auth_cand.is_file():
                auth_dst = iso_codex / "auth.json"
                if os.path.lexists(auth_dst):
                    auth_dst.unlink()
                os.symlink(canonical_path(auth_cand), auth_dst)
                break


def _persist_embedded_files(venv_dir: Path, embedded: dict[str, bytes]) -> Path:
    emb_root = ensure_dir_0700(venv_dir / "ir" / "embedded_files")
    for rel_k, payload in sorted(embedded.items()):
        clean_rel = rel_k.strip("/")
        if not clean_rel or ".." in PurePosixPath(clean_rel).parts:
            continue
        dst = emb_root / clean_rel
        atomic_write_0600(dst, payload)
        if clean_rel.endswith((".sh", ".py")) or payload.startswith(b"#!"):
            os.chmod(dst, 0o700)
    return emb_root


def _load_embedded_files(venv_dir: Path) -> dict[str, bytes]:
    emb_root = venv_dir / "ir" / "embedded_files"
    if not emb_root.is_dir():
        return {}
    out: dict[str, bytes] = {}
    for root, _, fnames in os.walk(emb_root, followlinks=False):
        for fn in sorted(fnames):
            fp = Path(root) / fn
            if fp.is_file():
                rel = fp.relative_to(emb_root).as_posix()
                out[rel] = fp.read_bytes()
    return dict(sorted(out.items()))


def _rewrite_tree_text(root: Path, old_sub: str, new_sub: str) -> None:
    if not root.is_dir() or old_sub == new_sub:
        return
    for cur_r, _, fnames in os.walk(root, followlinks=False):
        for fn in fnames:
            fp = Path(cur_r) / fn
            if os.path.islink(fp) or not fp.is_file():
                continue
            if fp.suffix in (".md", ".json", ".toml", ".py", ".sh", ".rules", ".txt"):
                try:
                    txt = fp.read_text(encoding="utf-8")
                except UnicodeDecodeError:
                    continue
                if old_sub in txt:
                    mode = stat.S_IMODE(fp.stat().st_mode)
                    atomic_write_0600(fp, txt.replace(old_sub, new_sub))
                    os.chmod(fp, mode)


def _rewrite_tree_regex(root: Path, pattern: re.Pattern[str], replacement: str) -> None:
    if not root.is_dir():
        return
    for cur_r, _, fnames in os.walk(root, followlinks=False):
        for fn in fnames:
            fp = Path(cur_r) / fn
            if os.path.islink(fp) or not fp.is_file():
                continue
            if fp.suffix in (".md", ".json", ".toml", ".py", ".sh", ".rules", ".txt"):
                try:
                    txt = fp.read_text(encoding="utf-8")
                except UnicodeDecodeError:
                    continue
                new_txt, count = pattern.subn(lambda _m: replacement, txt)
                if count > 0 and new_txt != txt:
                    mode = stat.S_IMODE(fp.stat().st_mode)
                    atomic_write_0600(fp, new_txt)
                    os.chmod(fp, mode)


def _move_tree_contents(src_dir: Path, dst_dir: Path) -> None:
    if not src_dir.is_dir():
        return
    for cur_r, _, fnames in os.walk(src_dir, followlinks=False):
        rel_sub = Path(cur_r).relative_to(src_dir)
        for fn in sorted(fnames):
            sf = Path(cur_r) / fn
            if os.path.islink(sf) or not sf.is_file():
                continue
            df = dst_dir / rel_sub / fn
            df.parent.mkdir(parents=True, exist_ok=True)
            mode = stat.S_IMODE(sf.stat().st_mode)
            atomic_write_0600(df, sf.read_bytes())
            os.chmod(df, mode)


def _synthesize_isolated_session(
    vendor: VendorId,
    venv_dir: Path,
    workdir_realpath: str,
    content_ir: SessionIR,
    env_res: EnvWriteResult,
    ids: PortIds,
) -> tuple[str | None, int, str | None]:
    """Synthesize resumable ledger in vendor_home (or capsule.md for agy).

    Returns (pinned_session_id, native_injected_turns, claude_resume_arg).
    """
    git_state = inspect_git_state(workdir_realpath)
    has_content = bool(content_ir.turns or content_ir.tasks or (content_ir.plan_markdown and content_ir.plan_markdown.strip()))

    if vendor == "agy":
        if has_content:
            cap_md = render_capsule_markdown(
                ir=content_ir,
                git_state=git_state,
                env_res=env_res,
                all_warnings=env_res.warnings,
                ids=ids,
                dst="agy",
                dst_ver=AgyAdapter().detect_cli_version() or "1.5.29",
                strategy="capsule",
                target_cwd=workdir_realpath,
                wt_mode="in-place",
                archive_dir=venv_dir / "ir",
                expose_archive=False,
                redact=True,
            )
            cap_p = venv_dir / "workspace_staging" / "overlay" / ".agentic_venv" / "capsule.md"
            atomic_write_0600(cap_p, cap_md)
        return None, 0, None

    if not content_ir.turns:
        return None, 0, None

    cap_path = venv_dir / "vendor_home" / "capsule.md"
    cap_md = render_capsule_markdown(
        ir=content_ir,
        git_state=git_state,
        env_res=env_res,
        all_warnings=env_res.warnings,
        ids=ids,
        dst=vendor,
        dst_ver=_get_adapter(vendor).detect_cli_version() or "1.0.0",
        strategy="hybrid",
        target_cwd=workdir_realpath,
        wt_mode="in-place",
        archive_dir=venv_dir / "ir",
        expose_archive=False,
        redact=True,
    )
    atomic_write_0600(cap_path, cap_md)

    with _isolated_vendor_env(venv_dir):
        if vendor == "claude":
            cl_adapter = ClaudeAdapter()
            handoff = f"[Agentic-Venv ({ids.port_id})] Context capsule at {cap_path}."
            norm_turns = normalize_turns_for_target(content_ir.turns, "claude", handoff)
            cli_ver = cl_adapter.detect_cli_version() or "2.1.7"
            claude_cfg = venv_dir / "vendor_home" / "claude"
            slug = encode_claude_project_slug(workdir_realpath)
            existing_dirs = find_claude_project_dirs(claude_cfg, workdir_realpath)
            if len(slug) <= 200 or existing_dirs:
                proj_dir = existing_dirs[0] if existing_dirs else (claude_cfg / "projects" / slug)
                ledger_path = proj_dir / f"{ids.target_session_id}.jsonl"
                idx_path: Path | None = proj_dir / "sessions-index.json"
                resume_arg = ids.target_session_id
            else:
                proj_dir = ensure_dir_0700(venv_dir / "vendor_home" / "claude-bootstrap")
                ledger_path = proj_dir / f"{ids.target_session_id}.jsonl"
                idx_path = None
                resume_arg = str(ledger_path)

            ensure_dir_0700(proj_dir)
            recs = cl_adapter._synthesize_jsonl_records(
                norm_turns, workdir_realpath, ids.target_session_id, content_ir.title, cli_ver
            )
            atomic_write_0600(ledger_path, "\n".join(json.dumps(r, ensure_ascii=False) for r in recs) + "\n")
            if idx_path is not None:
                mtime_ms = int(ledger_path.stat().st_mtime_ns // 1_000_000)
                _upsert_sessions_index(
                    proj_dir,
                    ids.target_session_id,
                    {
                        "sessionId": ids.target_session_id,
                        "fullPath": str(ledger_path),
                        "fileMtime": mtime_ms,
                        "customTitle": content_ir.title or ids.port_id,
                        "projectPath": workdir_realpath,
                        "isSidechain": False,
                    },
                )
            cl_adapter._validate_claude_ledger(ledger_path, workdir_realpath, ids.target_session_id, idx_path)
            return ids.target_session_id, len(norm_turns), resume_arg

        # vendor == "codex"
        cx_adapter = CodexAdapter()
        codex_cfg = venv_dir / "vendor_home" / "codex"
        handoff = f"Session seeded ({ids.port_id}); context capsule at {cap_path}."
        norm_turns = normalize_turns_for_target(content_ir.turns, "codex", handoff)
        rel_path, rollout_dt, last_wm = cx_adapter._compute_rollout_rel_path(codex_cfg, ids.target_session_id)
        rollout_abs = codex_cfg / rel_path
        opts = PortOptions(cwd_realpath=workdir_realpath, trust_target=True, yes=True)
        lines = cx_adapter._synthesize_rollout_lines(
            content_ir, norm_turns, cap_path, workdir_realpath, ids, rollout_dt, opts, target_wt=workdir_realpath
        )
        cx_adapter._validate_rollout_lines(lines, rel_path, last_wm, workdir_realpath)
        atomic_write_0600(rollout_abs, "\n".join(json.dumps(x, ensure_ascii=False) for x in lines) + "\n")
        return ids.target_session_id, len(norm_turns), ids.target_session_id


def _prepare_bundle_embedded_dirs(bundle: EnvironmentBundle, emb_root: Path) -> EnvironmentBundle:
    cp = bundle.model_copy(deep=True)
    for sk in cp.skills:
        cand = emb_root / "skills" / sk.name
        if cand.is_dir():
            sk.source_dir = str(cand)
    for pl in cp.plugins:
        cand_p = emb_root / "plugins" / pl.name
        if cand_p.is_dir():
            pl.source_dir = str(cand_p)
        for psk in pl.skills:
            cand_ps = emb_root / "skills" / psk.name
            if cand_ps.is_dir():
                psk.source_dir = str(cand_ps)
    return cp


def _replace_flag_value(flags: list[str], flag_name: str, old_val: str, new_val: str) -> list[str]:
    out = list(flags)
    for idx in range(len(out) - 1):
        if out[idx] == flag_name and out[idx + 1] == old_val:
            out[idx + 1] = new_val
    return out


def _ensure_flag_pair(flags: list[str], flag_name: str, val: str) -> list[str]:
    out = list(flags)
    for idx in range(len(out) - 1):
        if out[idx] == flag_name and out[idx + 1] == val:
            return out
    out.extend([flag_name, val])
    return out


def _compile_venv_runtime(
    vendor: VendorId,
    venv_dir: Path,
    workdir_realpath: str,
    wd_roots: GitRoots,
    active_bundle: EnvironmentBundle,
    emb_root: Path,
    eff_scope: str,
    ids: PortIds,
) -> EnvWriteResult:
    overlay_root = ensure_dir_0700(venv_dir / "workspace_staging" / "overlay")
    build_wt = ensure_dir_0700(venv_dir / "workspace_staging" / "_build_wt")
    tx_dir = ensure_dir_0700(venv_dir / "vendor_home" / "_tx")

    compile_bundle = _prepare_bundle_embedded_dirs(active_bundle, emb_root)
    build_roots = GitRoots(
        is_git=False,
        git_dir=None,
        common_dir=None,
        worktree_root=str(build_wt),
        main_checkout_root=str(build_wt),
        common_repo_id_path=wd_roots.common_repo_id_path,
        case_kind="non_git",
    )

    try:
        with _isolated_vendor_env(venv_dir):
            tx = _make_build_tx(tx_dir, ids, compile_bundle.source_vendor, vendor, str(build_wt))

            if vendor == "agy":
                extra_agy_mcps: list[MCPServerItem] = []
                ws_agy_mcps: list[MCPServerItem] = []
                for srv in compile_bundle.mcp_servers:
                    if srv.scope in ("global_user", "local_project") or _has_plaintext_mcp_secret(srv):
                        extra_agy_mcps.append(srv.model_copy(deep=True))
                    else:
                        ws_agy_mcps.append(srv.model_copy(deep=True, update={"scope": "workspace"}))

                for idx_r, r in enumerate(compile_bundle.rules):
                    if r.source_scope == "global":
                        r.source_scope = "modular"
                        r.trigger = "always_on"
                        r.logical_name = f"user-rule-{idx_r}-{PurePosixPath(r.logical_name).name}"
                for m in compile_bundle.memories:
                    if m.scope == "global" or m.kind == "global":
                        m.scope = "repo_shared"
                        m.kind = "auto_index"
                for s in compile_bundle.skills:
                    s.scope = "workspace"
                for a in compile_bundle.subagents:
                    a.scope = "workspace"
                for p in compile_bundle.plugins:
                    p.scope = "workspace"
                    for ps in p.skills:
                        ps.scope = "workspace"
                    for pm in p.mcp_servers:
                        if pm.scope in ("global_user", "local_project") or _has_plaintext_mcp_secret(pm):
                            extra_agy_mcps.append(pm.model_copy(deep=True))
                    p.mcp_servers = [
                        pm.model_copy(deep=True, update={"scope": "workspace"})
                        for pm in p.mcp_servers
                        if pm.scope == "workspace" and not _has_plaintext_mcp_secret(pm)
                    ]
                compile_bundle.mcp_servers = ws_agy_mcps

                opts = PortOptions(
                    cwd_realpath=str(build_wt),
                    include_global_memory="off",
                    persist_global_memory=False,
                    include_global_skills=False,
                    import_user_plugins=False,
                    include_user_mcp=False,
                    persist_user_mcp=False,
                    enable_ported_hooks=True,
                    force_degraded_hooks=True,
                    yes=True,
                )
                env_res = AgyAdapter().write_environment(compile_bundle, build_roots, str(build_wt), ids, tx, opts)

                if extra_agy_mcps:
                    plug_dir = build_wt / ".agents" / "plugins" / ids.port_id
                    plug_dir.mkdir(parents=True, exist_ok=True)
                    pjson = plug_dir / "plugin.json"
                    if not pjson.is_file():
                        atomic_write_0600(
                            pjson,
                            json.dumps({"name": ids.port_id, "version": "0.1.0", "description": f"Venv plugin ({ids.port_id})"}, indent=2) + "\n",
                        )
                        os.chmod(pjson, 0o644)
                    mcp_f = plug_dir / "mcp_config.json"
                    cur_mcp = json.loads(mcp_f.read_text(encoding="utf-8")) if mcp_f.is_file() else {"mcpServers": {}}
                    srvs_d = cur_mcp.setdefault("mcpServers", {})
                    for esrv in extra_agy_mcps:
                        short_n, _ = _shorten_mcp_name(esrv.name)
                        _, entry = _compile_single_mcp_for_agy(
                            esrv, "workspace", workdir_realpath, ids, opts, env_res, []
                        )
                        entry.pop("variables", None)
                        srvs_d[short_n] = entry
                    atomic_write_0600(mcp_f, json.dumps(cur_mcp, indent=2) + "\n")

                agy_settings_dst = venv_dir / "vendor_home" / "agy-settings.json"
                tx_settings = tx_dir / "agy-settings.json"
                if tx_settings.is_file():
                    atomic_write_0600(agy_settings_dst, tx_settings.read_bytes())
                    env_res.cli_flags = _replace_flag_value(
                        env_res.cli_flags, "--settings", str(tx_settings), str(agy_settings_dst)
                    )
                else:
                    atomic_write_0600(agy_settings_dst, "{}\n")
                env_res.cli_flags = _ensure_flag_pair(env_res.cli_flags, "--settings", str(agy_settings_dst))
                env_res.cli_flags = _ensure_flag_pair(env_res.cli_flags, "--add-dir", str(overlay_root))

            elif vendor == "claude":
                native_ev_names = ("Notification", "notify", "WorktreeCreate", "WorktreeRemove")
                native_cl_hooks = [
                    h.model_copy(deep=True) for h in compile_bundle.hooks if h.event in native_ev_names
                ]
                compile_bundle.hooks = [h for h in compile_bundle.hooks if h.event not in native_ev_names]
                for pl in compile_bundle.plugins:
                    native_cl_hooks.extend(
                        h.model_copy(deep=True) for h in pl.hooks if h.event in native_ev_names
                    )
                    pl.hooks = [h for h in pl.hooks if h.event not in native_ev_names]

                for idx_r, r in enumerate(compile_bundle.rules):
                    if r.source_scope in ("workspace_root", "workspace_local"):
                        r.source_scope = "modular"
                        r.trigger = "always_on"
                        r.logical_name = f"root-{idx_r}-{PurePosixPath(r.logical_name).name}"
                if eff_scope in ("empty", "user"):
                    for s in compile_bundle.skills:
                        s.scope = "global"
                    for a in compile_bundle.subagents:
                        a.scope = "global"
                for srv in compile_bundle.mcp_servers:
                    srv.scope = "local_project"
                for pl in compile_bundle.plugins:
                    for psrv in pl.mcp_servers:
                        psrv.scope = "local_project"

                opts = PortOptions(
                    cwd_realpath=str(build_wt),
                    include_global_memory="ephemeral",
                    persist_global_memory=False,
                    include_global_skills=True,
                    import_user_plugins=True,
                    include_user_mcp=True,
                    persist_user_mcp=False,
                    enable_ported_hooks=True,
                    force_degraded_hooks=True,
                    yes=True,
                )
                env_res = ClaudeAdapter().write_environment(compile_bundle, build_roots, str(build_wt), ids, tx, opts)

                claude_home = venv_dir / "vendor_home" / "claude"
                ws_cl_skills = build_wt / ".claude" / "skills"
                if ws_cl_skills.is_dir():
                    _move_tree_contents(ws_cl_skills, ensure_dir_0700(claude_home / "skills"))
                    shutil.rmtree(ws_cl_skills, ignore_errors=True)
                ws_cl_agents = build_wt / ".claude" / "agents"
                if ws_cl_agents.is_dir():
                    _move_tree_contents(ws_cl_agents, ensure_dir_0700(claude_home / "agents"))
                    shutil.rmtree(ws_cl_agents, ignore_errors=True)

                claude_plugin_dir = ensure_dir_0700(venv_dir / "vendor_home" / "claude-plugin")
                ensure_dir_0700(claude_plugin_dir / ".claude-plugin")
                atomic_write_0600(
                    claude_plugin_dir / ".claude-plugin" / "plugin.json",
                    json.dumps(
                        {
                            "name": "av",
                            "version": "0.2.0",
                            "description": "agentic-venv session bundle",
                        },
                        indent=2,
                    )
                    + "\n",
                )
                if (claude_home / "skills").is_dir():
                    _move_tree_contents(claude_home / "skills", ensure_dir_0700(claude_plugin_dir / "skills"))
                if (claude_home / "agents").is_dir():
                    _move_tree_contents(claude_home / "agents", ensure_dir_0700(claude_plugin_dir / "agents"))
                if any(
                    p.is_file()
                    for sub_n in ("skills", "agents")
                    if (claude_plugin_dir / sub_n).is_dir()
                    for p in (claude_plugin_dir / sub_n).rglob("*")
                ):
                    env_res.cli_flags = _ensure_flag_pair(env_res.cli_flags, "--plugin-dir", str(claude_plugin_dir))

                hooks_src = build_wt / ".port_session" / ids.port_id / "hooks"
                hooks_dst = ensure_dir_0700(claude_home / "hooks")
                if hooks_src.is_dir():
                    _move_tree_contents(hooks_src, hooks_dst)
                    shutil.rmtree(hooks_src, ignore_errors=True)
                    for empty_cand in (build_wt / ".port_session" / ids.port_id, build_wt / ".port_session"):
                        if empty_cand.is_dir():
                            try:
                                empty_cand.rmdir()
                            except OSError:
                                pass

                merged_settings: dict[str, Any] = {}
                for s_cand in (tx_dir / "claude-settings.json", build_wt / ".claude" / "settings.local.json"):
                    if s_cand.is_file():
                        s_txt = s_cand.read_text(encoding="utf-8").replace(str(hooks_src), str(hooks_dst))
                        s_doc = json.loads(s_txt)
                        if isinstance(s_doc, dict):
                            for mk, mv in s_doc.items():
                                if isinstance(mv, dict) and isinstance(merged_settings.get(mk), dict):
                                    merged_settings[mk].update(mv)
                                else:
                                    merged_settings[mk] = mv
                        s_cand.unlink(missing_ok=True)
                if (build_wt / ".claude").is_dir():
                    try:
                        (build_wt / ".claude").rmdir()
                    except OSError:
                        pass
                for nh in native_cl_hooks:
                    h_root = merged_settings.setdefault("hooks", {})
                    h_obj: dict[str, Any] = {"type": nh.handler_type, "timeout": nh.timeout_sec}
                    if nh.command:
                        h_obj["command"] = nh.command
                    if nh.prompt:
                        h_obj["prompt"] = nh.prompt
                    if nh.url:
                        h_obj["url"] = nh.url
                    grp: dict[str, Any] = {"hooks": [h_obj]}
                    if nh.matcher:
                        grp["matcher"] = nh.matcher
                    h_root.setdefault(nh.event, []).append(grp)

                cl_settings_dst = claude_home / "settings.json"
                atomic_write_0600(cl_settings_dst, json.dumps(merged_settings, indent=2) + "\n")
                env_res.cli_flags = [
                    str(cl_settings_dst) if tok == str(tx_dir / "claude-settings.json") else tok
                    for tok in env_res.cli_flags
                ]
                if merged_settings:
                    env_res.cli_flags = _ensure_flag_pair(env_res.cli_flags, "--settings", str(cl_settings_dst))

                eph_mcp = tx_dir / "ephemeral-mcp.json"
                if eph_mcp.is_file():
                    cl_mcp_dst = claude_home / "mcp.json"
                    atomic_write_0600(cl_mcp_dst, eph_mcp.read_bytes())
                    env_res.cli_flags = _replace_flag_value(
                        env_res.cli_flags, "--mcp-config", str(eph_mcp), str(cl_mcp_dst)
                    )

                prompt_parts: list[str] = []
                g_mem = tx_dir / "global-memory.md"
                if g_mem.is_file():
                    prompt_parts.append(g_mem.read_text(encoding="utf-8").strip())
                for root_rule_cand in (build_wt / "CLAUDE.md", build_wt / ".claude" / "CLAUDE.md"):
                    if root_rule_cand.is_file():
                        prompt_parts.append(root_rule_cand.read_text(encoding="utf-8").strip())
                        root_rule_cand.unlink(missing_ok=True)
                mod_dir = build_wt / ".claude" / "rules"
                if mod_dir.is_dir():
                    for rf in sorted(mod_dir.glob("*.md")):
                        prompt_parts.append(rf.read_text(encoding="utf-8").strip())
                    shutil.rmtree(mod_dir, ignore_errors=True)
                if (build_wt / ".claude").is_dir():
                    try:
                        (build_wt / ".claude").rmdir()
                    except OSError:
                        pass
                if prompt_parts:
                    sys_prompt_dst = claude_home / "system-prompt.md"
                    atomic_write_0600(sys_prompt_dst, "\n\n---\n\n".join(p for p in prompt_parts if p) + "\n")
                    cleaned_fl: list[str] = []
                    idx_f = 0
                    while idx_f < len(env_res.cli_flags):
                        if env_res.cli_flags[idx_f] == "--append-system-prompt-file" and idx_f + 1 < len(env_res.cli_flags):
                            idx_f += 2
                        else:
                            cleaned_fl.append(env_res.cli_flags[idx_f])
                            idx_f += 1
                    cleaned_fl.extend(["--append-system-prompt-file", str(sys_prompt_dst)])
                    env_res.cli_flags = cleaned_fl

            else:  # vendor == "codex"
                for srv in compile_bundle.mcp_servers:
                    srv.scope = "local_project"
                for pl in compile_bundle.plugins:
                    for psrv in pl.mcp_servers:
                        psrv.scope = "local_project"

                opts = PortOptions(
                    cwd_realpath=str(build_wt),
                    trust_target=False,
                    include_global_memory="ephemeral",
                    persist_global_memory=False,
                    include_global_skills=True,
                    import_user_plugins=True,
                    include_user_mcp=True,
                    persist_user_mcp=False,
                    enable_ported_hooks=True,
                    force_degraded_hooks=True,
                    yes=True,
                )
                env_res = CodexAdapter().write_environment(compile_bundle, build_roots, str(build_wt), ids, tx, opts)

                codex_home = venv_dir / "vendor_home" / "codex"
                cx_hooks_src = build_wt / ".port_session" / ids.port_id / "hooks"
                cx_hooks_dst = ensure_dir_0700(codex_home / "hooks_scripts")
                if cx_hooks_src.is_dir():
                    _move_tree_contents(cx_hooks_src, cx_hooks_dst)
                    shutil.rmtree(cx_hooks_src, ignore_errors=True)
                    for empty_cand in (build_wt / ".port_session" / ids.port_id, build_wt / ".port_session"):
                        if empty_cand.is_dir():
                            try:
                                empty_cand.rmdir()
                            except OSError:
                                pass
                ws_hooks_json = build_wt / ".codex" / "hooks.json"
                if ws_hooks_json.is_file():
                    htxt = ws_hooks_json.read_text(encoding="utf-8").replace(str(cx_hooks_src), str(cx_hooks_dst))
                    atomic_write_0600(codex_home / "hooks.json", htxt)
                    ws_hooks_json.unlink()
                    if (build_wt / ".codex").is_dir():
                        try:
                            (build_wt / ".codex").rmdir()
                        except OSError:
                            pass

                dec_map = {"deny": "forbidden", "ask": "prompt", "allow": "allow"}
                starlark_blocks: list[str] = []
                for pr in compile_bundle.permissions.rules:
                    if pr.kind == "command":
                        toks = _try_parse_prefix_tokens(pr.target_expr, pr.is_regex)
                        if toks is not None:
                            starlark_blocks.append(
                                f'prefix_rule(\n    pattern = {json.dumps(toks)},\n    decision = "{dec_map[pr.decision]}",\n)'
                            )
                if starlark_blocks:
                    rl_f = ensure_dir_0700(codex_home / "rules") / f"{ids.port_id}.rules"
                    atomic_write_0600(rl_f, "\n".join(starlark_blocks) + "\n")
                    os.chmod(rl_f, 0o644)
                ws_cx_rules = build_wt / ".codex" / "rules"
                if ws_cx_rules.is_dir():
                    _move_tree_contents(ws_cx_rules, ensure_dir_0700(codex_home / "rules"))
                    shutil.rmtree(ws_cx_rules, ignore_errors=True)

                for ws_sk_src in (build_wt / ".agents" / "skills", build_wt / ".codex" / "skills"):
                    if ws_sk_src.is_dir():
                        _move_tree_contents(ws_sk_src, ensure_dir_0700(codex_home / "skills"))
                        shutil.rmtree(ws_sk_src, ignore_errors=True)

                cx_agents_md = codex_home / "AGENTS.md"
                existing_ag_txt = cx_agents_md.read_text(encoding="utf-8") if cx_agents_md.is_file() else ""
                ag_chunks: list[str] = [existing_ag_txt.strip()] if existing_ag_txt.strip() else []
                for wt_ag_name in ("AGENTS.md", "AGENTS.override.md"):
                    wt_ag_f = build_wt / wt_ag_name
                    if wt_ag_f.is_file():
                        wt_txt = wt_ag_f.read_text(encoding="utf-8", errors="replace").strip()
                        if wt_txt and all(wt_txt not in c for c in ag_chunks):
                            ag_chunks.append(wt_txt)
                        wt_ag_f.unlink()
                for r_item in compile_bundle.rules:
                    r_txt = r_item.body_markdown.strip()
                    if r_txt and all(r_txt not in c for c in ag_chunks):
                        ag_chunks.append(r_txt)
                if ag_chunks:
                    atomic_write_0600(cx_agents_md, "\n\n---\n\n".join(ag_chunks) + "\n")

                if (build_wt / ".port_session").is_dir():
                    _move_tree_contents(build_wt / ".port_session", ensure_dir_0700(codex_home / ".port_session"))
                    shutil.rmtree(build_wt / ".port_session", ignore_errors=True)
                for empty_cx_dir in (build_wt / ".agents", build_wt / ".codex"):
                    if empty_cx_dir.is_dir():
                        try:
                            empty_cx_dir.rmdir()
                        except OSError:
                            pass

                cfg_path = codex_home / "config.toml"
                trust_paths = [workdir_realpath]
                if wd_roots.is_git and wd_roots.main_checkout_root != workdir_realpath:
                    trust_paths.append(wd_roots.main_checkout_root)
                new_toml, _ = upsert_codex_project_trust(cfg_path, trust_paths)
                cfg_doc = tomlkit.parse(new_toml) if new_toml.strip() else tomlkit.document()

                allowed_global_skills = {s.name for s in compile_bundle.skills if s.scope == "global"}
                host_agents_skills = Path.home() / ".agents" / "skills"
                if host_agents_skills.is_dir():
                    aot = tomlkit.aot()
                    for sk_d in sorted(host_agents_skills.iterdir(), key=lambda p: p.name):
                        if sk_d.name.startswith(".") or not (sk_d / "SKILL.md").is_file():
                            continue
                        if sk_d.name in allowed_global_skills:
                            continue
                        row = tomlkit.table()
                        row["path"] = canonical_path(sk_d / "SKILL.md")
                        row["enabled"] = False
                        aot.append(row)
                    if len(aot) > 0:
                        skills_sup = tomlkit.table(is_super_table=True)
                        skills_sup["config"] = aot
                        cfg_doc["skills"] = skills_sup
                atomic_write_0600(cfg_path, tomlkit.dumps(cfg_doc))

            tx_ag_mem = tx_dir / "agent-memory"
            if tx_ag_mem.is_dir():
                perm_ag_mem = ensure_dir_0700(venv_dir / "vendor_home" / vendor / "agent-memory")
                _move_tree_contents(tx_ag_mem, perm_ag_mem)
                old_ag_prefix = str(tx_ag_mem)
                new_ag_prefix = str(perm_ag_mem)
                relocated_dirs: list[str] = []
                updated_flags: list[str] = []
                for tok in env_res.cli_flags:
                    if tok == old_ag_prefix or tok.startswith(old_ag_prefix + os.sep):
                        mapped = new_ag_prefix + tok[len(old_ag_prefix) :]
                        updated_flags.append(mapped)
                        if mapped not in relocated_dirs:
                            relocated_dirs.append(mapped)
                    else:
                        updated_flags.append(tok)
                env_res.cli_flags = updated_flags

                if vendor == "codex" and relocated_dirs:
                    prof_p = venv_dir / "vendor_home" / "codex" / f"{ids.port_id}.config.toml"
                    if prof_p.is_file():
                        prof_doc = tomlkit.parse(prof_p.read_text(encoding="utf-8"))
                        if "sandbox_workspace_write" not in prof_doc or not isinstance(
                            prof_doc["sandbox_workspace_write"], dict
                        ):
                            prof_doc["sandbox_workspace_write"] = tomlkit.table()
                        sww = prof_doc["sandbox_workspace_write"]
                        cur_roots = [str(x) for x in (sww.get("writable_roots") or [])]
                        for rd in relocated_dirs:
                            if rd not in cur_roots:
                                cur_roots.append(rd)
                        sww["writable_roots"] = cur_roots
                        atomic_write_0600(prof_p, tomlkit.dumps(prof_doc))

        if vendor == "codex":
            target_ps_dir = f"{venv_dir / 'vendor_home' / 'codex'}/.port_session/{ids.port_id}"
            _rewrite_tree_text(
                build_wt,
                f"{build_wt}/.port_session",
                f"{venv_dir / 'vendor_home' / 'codex'}/.port_session",
            )
            _rewrite_tree_text(
                venv_dir / "vendor_home",
                f"{build_wt}/.port_session",
                f"{venv_dir / 'vendor_home' / 'codex'}/.port_session",
            )
        else:
            target_ps_dir = f"{overlay_root}/.port_session/{ids.port_id}"
            _rewrite_tree_text(build_wt, f"{build_wt}/.agents", f"{overlay_root}/.agents")
            _rewrite_tree_text(venv_dir / "vendor_home", f"{build_wt}/.agents", f"{overlay_root}/.agents")
            _rewrite_tree_text(build_wt, f"{build_wt}/.port_session", f"{overlay_root}/.port_session")
            _rewrite_tree_text(
                venv_dir / "vendor_home",
                f"{build_wt}/.port_session",
                f"{overlay_root}/.port_session",
            )
        _rewrite_tree_text(build_wt, str(build_wt), workdir_realpath)
        _rewrite_tree_text(venv_dir / "vendor_home", str(build_wt), workdir_realpath)
        ps_rel_re = re.compile(rf"(?<![/\w.-])\.port_session/{re.escape(ids.port_id)}\b")
        _rewrite_tree_regex(build_wt, ps_rel_re, target_ps_dir)
        _rewrite_tree_regex(venv_dir / "vendor_home", ps_rel_re, target_ps_dir)
        env_res.cli_flags = [
            ps_rel_re.sub(lambda _m: target_ps_dir, tok.replace(str(build_wt), workdir_realpath))
            for tok in env_res.cli_flags
        ]
        _move_tree_contents(build_wt, overlay_root)
        return env_res
    finally:
        shutil.rmtree(build_wt, ignore_errors=True)
        shutil.rmtree(tx_dir, ignore_errors=True)


def _list_skill_dir_names(skills_base: Path) -> list[str]:
    if not skills_base.is_dir():
        return []
    return sorted(d.name for d in skills_base.iterdir() if d.is_dir() and (d / "SKILL.md").is_file())


def _inject_agy_capsule_into_extra(extra: list[str], cap_prefix: str) -> tuple[list[str], bool]:
    out = list(extra)
    for idx, tok in enumerate(out):
        if tok in ("-p", "--print", "--prompt", "-i") and idx + 1 < len(out):
            if not out[idx + 1].startswith(cap_prefix):
                out[idx + 1] = f"{cap_prefix}{out[idx + 1]}"
            return out, True
        for eq_flag in ("--print=", "--prompt="):
            if tok.startswith(eq_flag):
                raw_v = tok[len(eq_flag) :]
                if not raw_v.startswith(cap_prefix):
                    out[idx] = f"{eq_flag}{cap_prefix}{raw_v}"
                return out, True
    return out, False


def _scan_workdir_skill_names(workdir: Path) -> list[str]:
    names: set[str] = set()
    for base in (workdir / ".claude" / "skills", workdir / ".agents" / "skills", workdir / ".codex" / "skills"):
        if base.is_dir():
            for d in base.iterdir():
                if d.is_dir() and (d / "SKILL.md").is_file():
                    names.add(d.name)
    return sorted(names)


def _invoke_runner(
    runner_fn: Callable[..., int] | None,
    argv: list[str],
    cwd: str,
    env: dict[str, str],
) -> int:
    if runner_fn is None:
        proc = subprocess.run(argv, cwd=cwd, env=env, check=False)
        return proc.returncode
    try:
        sig = inspect.signature(runner_fn)
        params = list(sig.parameters.values())
        has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params)
        has_var_pos = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params)
        if not has_var_kw and not has_var_pos and len(params) == 1:
            return int(runner_fn(argv))
        if not has_var_kw and any(p.kind == inspect.Parameter.POSITIONAL_ONLY for p in params):
            return int(runner_fn(argv, cwd, env))
    except (TypeError, ValueError):
        pass
    return int(runner_fn(argv, cwd=cwd, env=env))


class VenvStore:
    """Manages Conda-style isolated agentic virtual environments (`~/.agentic-venv/envs/<name>` or `-p <dir>`)."""

    def __init__(self, home: Path | None = None) -> None:
        if home is not None:
            self.home = ensure_dir_0700(Path(home).expanduser())
        else:
            self.home = get_agentic_venv_home()
        self.envs_dir = ensure_dir_0700(self.home / "envs")

    @staticmethod
    def _save_meta(venv_dir: Path, meta: VenvMetadata) -> None:
        atomic_write_0600(venv_dir / "venv.json", meta.model_dump_json(indent=2) + "\n")

    @staticmethod
    def _read_staging_meta(venv_dir: Path) -> dict[str, Any]:
        mp = venv_dir / "workspace_staging" / "meta.json"
        if not mp.is_file():
            return {}
        try:
            d = json.loads(mp.read_text(encoding="utf-8"))
            return d if isinstance(d, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}

    @staticmethod
    def _write_staging_meta(venv_dir: Path, payload: dict[str, Any]) -> None:
        atomic_write_0600(venv_dir / "workspace_staging" / "meta.json", json.dumps(payload, indent=2) + "\n")

    def list_venvs(self) -> list[VenvMetadata]:
        if not self.envs_dir.is_dir():
            return []
        out: list[VenvMetadata] = []
        for child in sorted(self.envs_dir.iterdir(), key=lambda p: p.name):
            vjson = child / "venv.json"
            if child.is_dir() and vjson.is_file():
                try:
                    out.append(VenvMetadata.model_validate_json(vjson.read_text(encoding="utf-8")))
                except Exception:
                    continue
        return out

    def load_venv(self, name_or_prefix: str | Path) -> tuple[Path, VenvMetadata]:
        candidates: list[Path] = []
        if isinstance(name_or_prefix, Path):
            candidates.append(name_or_prefix.expanduser())
            if len(name_or_prefix.parts) == 1:
                candidates.append(self.envs_dir / name_or_prefix.name)
        else:
            raw = name_or_prefix.strip()
            if not raw:
                raise AgenticVenvError("ERR_VENV_NOT_FOUND", "Empty venv reference.", ExitCode.PREFLIGHT_BLOCKED)
            p_cand = Path(raw).expanduser()
            if "/" in raw or os.sep in raw or raw.startswith("."):
                candidates.append(p_cand)
            candidates.append(self.envs_dir / raw)
            if p_cand not in candidates and (p_cand / "venv.json").is_file():
                candidates.append(p_cand)

        for cand in candidates:
            vjson = cand / "venv.json"
            if vjson.is_file():
                real_dir = Path(canonical_path(cand))
                meta = VenvMetadata.model_validate_json((real_dir / "venv.json").read_text(encoding="utf-8"))
                return real_dir, meta

        raise AgenticVenvError(
            "ERR_VENV_NOT_FOUND",
            f"Virtual environment '{name_or_prefix}' not found.",
            ExitCode.PREFLIGHT_BLOCKED,
        )

    def create_venv(
        self,
        name: str,
        vendor: VendorId,
        workdir: str | None = None,
        prefix: Path | None = None,
        new_worktree: str | bool = False,
        scope: ScopeMode | None = None,
        from_vendor: VendorId | None = None,
        from_dir: str | None = None,
        include_user_parts: set[str] | None = None,
        parts: set[str] | None = None,
        seed_harness: EnvironmentBundle | None = None,
        seed_embedded_files: dict[str, bytes] | None = None,
        seed_content: SessionIR | None = None,
        seed_lineage: list[LineageHop] | None = None,
        seed_inactive: list[InactiveItemRecord] | None = None,
    ) -> tuple[Path, VenvMetadata]:
        if vendor not in ("claude", "codex", "agy"):
            raise AgenticVenvError("ERR_INVALID_VENDOR", f"Invalid vendor '{vendor}'.", ExitCode.PREFLIGHT_BLOCKED)
        if not name or not _SAFE_VENV_NAME_RE.match(name) or ".." in name:
            raise AgenticVenvError("ERR_INVALID_VENV_NAME", f"Invalid venv name '{name}'.", ExitCode.PREFLIGHT_BLOCKED)

        raw_venv_dir = Path(prefix).expanduser() if prefix is not None else (self.envs_dir / name)
        if raw_venv_dir.exists() and any(raw_venv_dir.iterdir()):
            raise AgenticVenvError(
                "ERR_VENV_EXISTS",
                f"Virtual environment already exists at '{raw_venv_dir}'.",
                ExitCode.PREFLIGHT_BLOCKED,
            )

        venv_id = generate_uuid7()
        hex4 = venv_id.replace("-", "")[20:24]
        av_id = f"av-{hex4}"
        target_sid = generate_uuid4() if vendor == "claude" else generate_uuid7()
        ids = PortIds(
            port_uuid=venv_id,
            hex_token=hex4,
            port_id=av_id,
            agy_pv_id=f"pv-{hex4}",
            agy_pu_id=av_id,
            target_session_id=target_sid,
        )

        eff_parts = set(parts) if parts is not None else set(ALL_PARTS)
        if seed_harness is None:
            eff_scope: ScopeMode = (
                scope if scope is not None else ("project" if (from_dir is not None or from_vendor is not None) else "empty")
            )
            runtime_scope = eff_scope
        else:
            eff_scope = scope if scope is not None else "both"
            runtime_scope = eff_scope

        raw_wd = workdir or os.getcwd()
        Path(raw_wd).mkdir(parents=True, exist_ok=True)
        src_wd_real = canonical_path(raw_wd)

        # Extract source harness BEFORE isolating env vars so host user configs can be read when requested
        if seed_harness is not None:
            if scope is not None:
                harness_ir = filter_environment_bundle(
                    seed_harness, eff_parts, scope=scope, user_parts=include_user_parts
                )
            elif parts is not None:
                harness_ir = filter_environment_bundle(seed_harness, eff_parts, scope="both", user_parts=eff_parts)
            else:
                harness_ir = seed_harness.model_copy(deep=True)
            embedded_map = dict(seed_embedded_files or {})
            for k_emb, v_emb in collect_embedded_files(harness_ir).items():
                embedded_map.setdefault(k_emb, v_emb)
        elif eff_scope == "empty":
            harness_ir = EnvironmentBundle(
                source_vendor=from_vendor or vendor,
                source_session_id="00000000-0000-4000-8000-000000000000",
                src_roots=resolve_git_roots(src_wd_real),
            )
            embedded_map = {}
        else:
            src_v = from_vendor or vendor
            ext_dir = canonical_path(from_dir) if from_dir else src_wd_real
            ext_roots = resolve_git_roots(ext_dir)
            want_user = eff_scope in ("user", "both")
            read_opts = PortOptions(
                cwd_realpath=ext_dir,
                include_global_memory="ephemeral" if want_user else "off",
                include_global_skills=want_user,
                import_user_plugins=want_user,
                include_user_mcp=want_user,
            )
            dummy_ir = SessionIR(
                source_vendor=src_v,
                source_cli_version="0.0.0",
                session_id="00000000-0000-4000-8000-000000000000",
                source_cwd_realpath=ext_dir,
            )
            if src_v == "codex" and not want_user:
                with tempfile.TemporaryDirectory(prefix="avenv-empty-cx-") as empty_cx:
                    with _temp_environ({"CODEX_HOME": empty_cx}):
                        raw_bundle, _ = _get_adapter(src_v).read_environment(dummy_ir, ext_roots, read_opts)
            else:
                raw_bundle, _ = _get_adapter(src_v).read_environment(dummy_ir, ext_roots, read_opts)
                if not want_user:
                    if src_v == "agy":
                        raw_bundle.permissions = PermissionProfile()
                    elif src_v == "claude":
                        ws_s1 = Path(ext_roots.worktree_root) / ".claude" / "settings.json"
                        ws_s2 = Path(ext_roots.worktree_root) / ".claude" / "settings.local.json"
                        if not ws_s1.is_file() and not ws_s2.is_file():
                            raw_bundle.permissions = PermissionProfile()

            harness_ir = filter_environment_bundle(
                raw_bundle, eff_parts, scope=eff_scope, user_parts=include_user_parts
            )
            embedded_map = collect_embedded_files(harness_ir)

        return self._finalize_create_venv(
            raw_venv_dir=raw_venv_dir,
            name=name,
            vendor=vendor,
            src_wd_real=src_wd_real,
            new_worktree=new_worktree,
            eff_parts=eff_parts,
            runtime_scope=runtime_scope,
            ids=ids,
            harness_ir=harness_ir,
            embedded_map=embedded_map,
            seed_content=seed_content,
            seed_lineage=seed_lineage,
            seed_inactive=seed_inactive,
        )


    def _finalize_create_venv(
        self,
        *,
        raw_venv_dir: Path,
        name: str,
        vendor: VendorId,
        src_wd_real: str,
        new_worktree: str | bool,
        eff_parts: set[str],
        runtime_scope: str,
        ids: PortIds,
        harness_ir: EnvironmentBundle,
        embedded_map: dict[str, bytes],
        seed_content: SessionIR | None,
        seed_lineage: list[LineageHop] | None,
        seed_inactive: list[InactiveItemRecord] | None,
    ) -> tuple[Path, VenvMetadata]:
        venv_dir = ensure_dir_0700(raw_venv_dir)
        venv_dir = Path(canonical_path(venv_dir))
        ensure_dir_0700(venv_dir / "ir")
        ensure_dir_0700(venv_dir / "vendor_home")
        ensure_dir_0700(venv_dir / "workspace_staging" / "overlay")

        worktree_managed = False
        journal_doc: dict[str, Any] = {"schema_version": 1, "worktree": None}

        try:
            if new_worktree:
                src_roots = resolve_git_roots(src_wd_real)
                if isinstance(new_worktree, str) and new_worktree.strip():
                    dst_wt = os.path.abspath(os.path.expanduser(new_worktree.strip()))
                elif src_roots.is_git and src_roots.case_kind == "standard_or_linked":
                    dst_wt = str(Path(src_roots.main_checkout_root) / ".worktrees" / f"venv-{name}-{ids.hex_token}")
                else:
                    sp = Path(src_roots.worktree_root)
                    dst_wt = str(sp.parent / f"{sp.name}-venv-{name}-{ids.hex_token}")

                if src_roots.is_git:
                    with tempfile.TemporaryDirectory(prefix="avenv-wt-") as wt_stage_s:
                        wt_opts = PortOptions(cwd_realpath=src_wd_real)
                        created_branch, post_sha, _, _ = clone_dirty_worktree(
                            src_roots.worktree_root, dst_wt, ids, Path(wt_stage_s), wt_opts
                        )
                    workdir_realpath = canonical_path(dst_wt)
                    excl_p = _resolve_info_exclude_file(src_roots.main_checkout_root)
                    journal_doc["worktree"] = {
                        "is_git": True,
                        "main_checkout_root": src_roots.main_checkout_root,
                        "created_worktree_path": workdir_realpath,
                        "created_branch": created_branch,
                        "post_clone_porcelain_sha256": post_sha,
                        "wt_port_id": ids.port_id,
                        "git_exclude_path": str(excl_p) if excl_p else None,
                    }
                else:
                    clone_plain_dir_cow(src_wd_real, dst_wt)
                    workdir_realpath = canonical_path(dst_wt)
                    journal_doc["worktree"] = {
                        "is_git": False,
                        "main_checkout_root": None,
                        "created_worktree_path": workdir_realpath,
                        "created_branch": None,
                    }
                worktree_managed = True
            else:
                workdir_realpath = src_wd_real

            wd_roots = resolve_git_roots(workdir_realpath)
            git_common_root = wd_roots.common_repo_id_path if wd_roots.is_git else None
            git_origin_url: str | None = None
            if wd_roots.is_git:
                orig_p = _run_git(wd_roots.worktree_root, "remote", "get-url", "origin")
                if orig_p.returncode == 0 and orig_p.stdout.strip():
                    git_origin_url = orig_p.stdout.strip()

            baseline_skills = _scan_workdir_skill_names(Path(workdir_realpath))

            if seed_content is not None:
                c_ir = filter_session_ir(seed_content, eff_parts) if eff_parts != set(ALL_PARTS) else seed_content.model_copy(deep=True)
                c_ir.turns = [t.model_copy(deep=True, update={"turn_index": i}) for i, t in enumerate(c_ir.turns)]
                c_ir.source_cwd_realpath = workdir_realpath
                if c_ir.tasks and not harness_ir.tasks:
                    harness_ir.tasks = [t.model_copy(deep=True) for t in c_ir.tasks]
                elif harness_ir.tasks and not c_ir.tasks and "tasks" in eff_parts:
                    c_ir.tasks = [t.model_copy(deep=True) for t in harness_ir.tasks]
                if c_ir.plan_markdown and not harness_ir.plan_markdown:
                    harness_ir.plan_markdown = c_ir.plan_markdown
            else:
                c_ir = SessionIR(
                    source_vendor=vendor,
                    source_cli_version="0.0.0",
                    session_id=ids.target_session_id,
                    source_cwd_realpath=workdir_realpath,
                    tasks=[t.model_copy(deep=True) for t in harness_ir.tasks],
                    plan_markdown=harness_ir.plan_markdown,
                )

            emb_root = _persist_embedded_files(venv_dir, embedded_map)
            active_bundle, inactive_items = evaluate_target_compatibility(
                harness_ir, vendor, prior_inactive=seed_inactive
            )

            harness_json = harness_ir.model_dump_json(indent=2) + "\n"
            base_digest = _sha256_str(harness_json)
            atomic_write_0600(venv_dir / "ir" / "harness_ir.json", harness_json)
            atomic_write_0600(venv_dir / "ir" / "content_ir.json", c_ir.model_dump_json(indent=2) + "\n")
            atomic_write_0600(venv_dir / "journal.json", json.dumps(journal_doc, indent=2) + "\n")

            env_res = _compile_venv_runtime(
                vendor=vendor,
                venv_dir=venv_dir,
                workdir_realpath=workdir_realpath,
                wd_roots=wd_roots,
                active_bundle=active_bundle,
                emb_root=emb_root,
                eff_scope=runtime_scope,
                ids=ids,
            )

            pinned_sid, native_injected, claude_resume_arg = _synthesize_isolated_session(
                vendor=vendor,
                venv_dir=venv_dir,
                workdir_realpath=workdir_realpath,
                content_ir=c_ir,
                env_res=env_res,
                ids=ids,
            )

            seeded_count = len(c_ir.turns)
            created_at = _utc_now_iso()
            lineage = [h.model_copy(deep=True) for h in (seed_lineage or [])]
            lineage.append(
                LineageHop(
                    hop_index=len(lineage),
                    vendor=vendor,
                    venv_name=name,
                    session_id=pinned_sid,
                    turn_count=seeded_count,
                    timestamp=created_at,
                )
            )

            with _isolated_vendor_env(venv_dir):
                host_warns = detect_host_globals(vendor)

            compiled_ov_skills = _list_skill_dir_names(venv_dir / "workspace_staging" / "overlay" / ".agents" / "skills")
            compiled_vh_skills = sorted(
                set(_list_skill_dir_names(venv_dir / "vendor_home" / "claude" / "skills"))
                | set(_list_skill_dir_names(venv_dir / "vendor_home" / "codex" / "skills"))
            )
            self._write_staging_meta(
                venv_dir,
                {
                    "av_id": ids.port_id,
                    "hex_token": ids.hex_token,
                    "port_uuid": ids.port_uuid,
                    "scope": runtime_scope,
                    "cli_flags": list(env_res.cli_flags),
                    "native_injected_turns": native_injected,
                    "claude_resume_arg": claude_resume_arg,
                    "baseline_workdir_skills": baseline_skills,
                    "compiled_overlay_skills": compiled_ov_skills,
                    "compiled_vendor_home_skills": compiled_vh_skills,
                    "created_dirs": [],
                },
            )

            meta = VenvMetadata(
                venv_id=ids.port_uuid,
                name=name,
                vendor=vendor,
                created_at=created_at,
                workdir_realpath=workdir_realpath,
                worktree_managed=worktree_managed,
                git_common_root=git_common_root,
                git_origin_url=git_origin_url,
                pinned_session_id=pinned_sid,
                seeded_turn_count=seeded_count,
                synced_turn_count=seeded_count,
                base_harness_digest=base_digest,
                overlay_mounted=False,
                overlay_created_relpaths=[],
                inactive_items=inactive_items,
                lineage=lineage,
                host_global_warnings=host_warns,
            )
            self._save_meta(venv_dir, meta)

            if worktree_managed:
                self.mount_overlay(venv_dir)
                _, meta = self.load_venv(venv_dir)

            return venv_dir, meta
        except BaseException:
            shutil.rmtree(venv_dir, ignore_errors=True)
            raise

    def mount_overlay(self, venv_dir: Path) -> list[str]:
        real_venv = Path(canonical_path(venv_dir))
        meta = VenvMetadata.model_validate_json((real_venv / "venv.json").read_text(encoding="utf-8"))
        if meta.overlay_mounted:
            return list(meta.overlay_created_relpaths)

        overlay_root = real_venv / "workspace_staging" / "overlay"
        wd_path = Path(meta.workdir_realpath)
        created_rels: list[str] = []
        created_dirs: list[str] = []

        if overlay_root.is_dir():
            for cur_r, dnames, fnames in os.walk(overlay_root, followlinks=False):
                dnames.sort()
                for fn in sorted(fnames):
                    sf = Path(cur_r) / fn
                    if os.path.islink(sf) or not sf.is_file():
                        continue
                    rel_posix = sf.relative_to(overlay_root).as_posix()
                    dst_f = wd_path / rel_posix
                    if os.path.lexists(dst_f) or _is_git_tracked(meta.workdir_realpath, rel_posix):
                        continue

                    missing_parents: list[Path] = []
                    anc = dst_f.parent
                    while not anc.exists() and anc != wd_path and anc.parent != anc:
                        missing_parents.append(anc)
                        anc = anc.parent
                    for mp in reversed(missing_parents):
                        mp.mkdir(parents=True, exist_ok=True)
                        mp_real = canonical_path(mp)
                        if mp_real not in created_dirs:
                            created_dirs.append(mp_real)

                    src_mode = stat.S_IMODE(sf.stat().st_mode)
                    atomic_write_0600(dst_f, sf.read_bytes())
                    os.chmod(dst_f, src_mode)
                    created_rels.append(rel_posix)

        if created_rels:
            _venv_git_exclude_upsert(meta.workdir_realpath, meta.name, created_rels)

        st_meta = self._read_staging_meta(real_venv)
        st_meta["created_dirs"] = created_dirs
        self._write_staging_meta(real_venv, st_meta)

        meta.overlay_mounted = True
        meta.overlay_created_relpaths = created_rels
        self._save_meta(real_venv, meta)
        return created_rels

    def unmount_overlay(self, venv_dir: Path) -> None:
        real_venv = Path(canonical_path(venv_dir))
        meta = VenvMetadata.model_validate_json((real_venv / "venv.json").read_text(encoding="utf-8"))
        wd_path = Path(meta.workdir_realpath)

        for rel_posix in reversed(meta.overlay_created_relpaths):
            if _is_git_tracked(meta.workdir_realpath, rel_posix):
                continue
            victim = wd_path / rel_posix
            if os.path.lexists(victim) and not (os.path.isdir(victim) and not os.path.islink(victim)):
                try:
                    victim.unlink()
                except OSError:
                    pass

        st_meta = self._read_staging_meta(real_venv)
        recorded_dirs = [str(d) for d in (st_meta.get("created_dirs") or [])]
        for dir_s in sorted(set(recorded_dirs), key=lambda s: (len(Path(s).parts), s), reverse=True):
            dp = Path(dir_s)
            if dp.is_dir() and not os.path.islink(dp):
                try:
                    dp.rmdir()
                except OSError:
                    pass
        st_meta["created_dirs"] = []
        self._write_staging_meta(real_venv, st_meta)

        _venv_git_exclude_remove(meta.workdir_realpath, meta.name)
        meta.overlay_mounted = False
        meta.overlay_created_relpaths = []
        self._save_meta(real_venv, meta)


    def resynthesize_session(self, venv_dir: Path, content_ir: SessionIR) -> VenvMetadata:
        """Mint a fresh resumable session ID in isolated vendor_home (or agy capsule) for `content_ir`."""
        real_venv = Path(canonical_path(venv_dir))
        meta = VenvMetadata.model_validate_json((real_venv / "venv.json").read_text(encoding="utf-8"))
        st_meta = self._read_staging_meta(real_venv)

        new_sid = generate_uuid4() if meta.vendor == "claude" else generate_uuid7()
        ids = PortIds(
            port_uuid=meta.venv_id,
            hex_token=str(st_meta.get("hex_token") or meta.venv_id.replace("-", "")[20:24]),
            port_id=str(st_meta.get("av_id") or f"av-{meta.venv_id.replace('-', '')[20:24]}"),
            agy_pv_id=f"pv-{meta.venv_id.replace('-', '')[20:24]}",
            agy_pu_id=str(st_meta.get("av_id") or f"av-{meta.venv_id.replace('-', '')[20:24]}"),
            target_session_id=new_sid,
        )
        norm_c = content_ir.model_copy(
            deep=True,
            update={
                "turns": [t.model_copy(deep=True, update={"turn_index": i}) for i, t in enumerate(content_ir.turns)],
                "source_cwd_realpath": meta.workdir_realpath,
            },
        )
        atomic_write_0600(real_venv / "ir" / "content_ir.json", norm_c.model_dump_json(indent=2) + "\n")

        env_res = EnvWriteResult(cli_flags=list(st_meta.get("cli_flags") or []))
        pinned_sid, native_injected, claude_resume = _synthesize_isolated_session(
            vendor=meta.vendor,
            venv_dir=real_venv,
            workdir_realpath=meta.workdir_realpath,
            content_ir=norm_c,
            env_res=env_res,
            ids=ids,
        )

        st_meta["native_injected_turns"] = native_injected
        st_meta["claude_resume_arg"] = claude_resume
        self._write_staging_meta(real_venv, st_meta)

        meta.pinned_session_id = pinned_sid
        meta.seeded_turn_count = len(norm_c.turns)
        meta.synced_turn_count = len(norm_c.turns)
        self._save_meta(real_venv, meta)
        return meta

    @staticmethod
    def _find_claude_ledger_path(venv_dir: Path, session_id: str | None) -> Path | None:
        if not session_id:
            return None
        cl_home = venv_dir / "vendor_home" / "claude"
        if (cl_home / "projects").is_dir():
            hits = sorted((cl_home / "projects").glob(f"*/{session_id}.jsonl"))
            if hits:
                return hits[0]
        boot = venv_dir / "vendor_home" / "claude-bootstrap" / f"{session_id}.jsonl"
        return boot if boot.is_file() else None

    @staticmethod
    def _has_claude_ledger(venv_dir: Path, session_id: str | None) -> bool:
        return VenvStore._find_claude_ledger_path(venv_dir, session_id) is not None

    @staticmethod
    def _has_claude_projects_ledger(venv_dir: Path, session_id: str | None) -> bool:
        if not session_id:
            return False
        proj_root = venv_dir / "vendor_home" / "claude" / "projects"
        return proj_root.is_dir() and any(proj_root.glob(f"*/{session_id}.jsonl"))

    @staticmethod
    def _has_codex_rollout(venv_dir: Path, session_id: str | None) -> bool:
        if not session_id:
            return False
        sess_dir = venv_dir / "vendor_home" / "codex" / "sessions"
        return sess_dir.is_dir() and any(sess_dir.rglob(f"*{session_id}*.jsonl"))

    @staticmethod
    def _codex_rollout_matches_cwd(venv_dir: Path, session_id: str | None, exec_cwd: str) -> bool:
        if not session_id:
            return False
        sess_dir = venv_dir / "vendor_home" / "codex" / "sessions"
        if not sess_dir.is_dir():
            return False
        for rf in sorted(sess_dir.rglob(f"*{session_id}*.jsonl")):
            try:
                for line in rf.read_text(encoding="utf-8", errors="replace").splitlines()[:10]:
                    rec = json.loads(line)
                    if isinstance(rec, dict) and rec.get("type") == "session_meta":
                        payload = rec.get("payload")
                        if isinstance(payload, dict) and isinstance(payload.get("cwd"), str):
                            return canonical_path(payload["cwd"]) == exec_cwd
            except (OSError, json.JSONDecodeError):
                continue
        return False

    @staticmethod
    def _ensure_codex_project_trusted(venv_dir: Path, exec_cwd: str) -> None:
        cfg_p = venv_dir / "vendor_home" / "codex" / "config.toml"
        if not cfg_p.is_file():
            return
        try:
            doc = tomlkit.parse(cfg_p.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            return
        projs = doc.get("projects")
        if not isinstance(projs, dict):
            projs = tomlkit.table()
            doc["projects"] = projs
        existing = projs.get(exec_cwd)
        if isinstance(existing, dict) and existing.get("trust_level") == "trusted":
            return
        ptbl = tomlkit.table()
        ptbl["trust_level"] = "trusted"
        projs[exec_cwd] = ptbl
        atomic_write_0600(cfg_p, tomlkit.dumps(doc))

    @staticmethod
    def _resolve_claude_session_for_cwd(
        venv_dir: Path,
        pinned_session_id: str,
        exec_cwd: str,
        is_primary_wd: bool,
    ) -> tuple[Path | None, str]:
        """Return `(resume_ledger_path, session_id)` scoped to `exec_cwd` so Claude never switches directories."""
        cl_home = venv_dir / "vendor_home" / "claude"
        slug_dir = cl_home / "projects" / encode_claude_project_slug(exec_cwd)
        exact_in_slug = slug_dir / f"{pinned_session_id}.jsonl"
        if exact_in_slug.is_file():
            return exact_in_slug, pinned_session_id

        if is_primary_wd:
            primary_lp = VenvStore._find_claude_ledger_path(venv_dir, pinned_session_id)
            return primary_lp, pinned_session_id

        if slug_dir.is_dir():
            slug_ledgers = sorted(
                (p for p in slug_dir.glob("*.jsonl") if p.is_file()),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            if slug_ledgers:
                return slug_ledgers[0], slug_ledgers[0].stem

        if VenvStore._find_claude_ledger_path(venv_dir, pinned_session_id) is None:
            return None, pinned_session_id

        return None, generate_uuid4()

    def run_venv(
        self,
        name_or_prefix: str | Path,
        headless_prompt: str | None = None,
        extra_args: list[str] | None = None,
        strict_isolation: bool = False,
        runner_fn: Callable[..., int] | None = None,
        resolved_executable: str | None = None,
        env_overrides: dict[str, str] | None = None,
        cwd_override: str | None = None,
    ) -> int:
        venv_dir, meta = self.load_venv(name_or_prefix)
        exec_cwd = canonical_path(cwd_override) if cwd_override else meta.workdir_realpath
        is_primary_wd = exec_cwd == meta.workdir_realpath
        host_claude_dir = Path(os.environ.get("CLAUDE_CONFIG_DIR", "").strip() or (Path.home() / ".claude"))
        host_codex_dir = Path(os.environ.get("CODEX_HOME", "").strip() or (Path.home() / ".codex"))

        with _isolated_vendor_env(venv_dir):
            leaks = detect_host_globals(meta.vendor)
        meta.host_global_warnings = list(leaks)
        self._save_meta(venv_dir, meta)
        if strict_isolation and leaks:
            raise AgenticVenvError(
                "ERR_STRICT_ISOLATION_VIOLATION",
                f"Strict isolation blocked on '{meta.vendor}' due to host globals: {', '.join(leaks)}",
                ExitCode.PREFLIGHT_BLOCKED,
            )

        _bridge_auth(meta.vendor, venv_dir, exec_cwd, host_claude_dir, host_codex_dir)

        pre_agy_ids: set[str] = set()
        if meta.vendor == "agy":
            try:
                pre_agy_ids = {
                    s.session_id for s in AgyAdapter().discover_sessions(exec_cwd, include_all=True)
                }
            except AgenticVenvError:
                pre_agy_ids = set()
        elif meta.vendor == "claude" and meta.pinned_session_id is None:
            meta.pinned_session_id = generate_uuid4()
            self._save_meta(venv_dir, meta)
        elif meta.vendor == "codex" and meta.pinned_session_id is None:
            meta.pinned_session_id = generate_uuid7()
            self._save_meta(venv_dir, meta)

        st_meta = self._read_staging_meta(venv_dir)
        cli_flags = list(st_meta.get("cli_flags") or [])
        scope_mode = str(st_meta.get("scope") or "empty")
        extra = list(extra_args or [])
        exe = resolved_executable or meta.vendor

        use_macos_keychain_bridge = (
            meta.vendor == "claude"
            and sys.platform == "darwin"
            and runner_fn is None
            and not os.environ.get("CLAUDE_CONFIG_DIR", "").strip()
            and not os.environ.get("ANTHROPIC_API_KEY", "").strip()
            and not (host_claude_dir / ".credentials.json").is_file()
            and not (Path.home() / ".claude" / ".credentials.json").is_file()
        )
        host_cl_slug_dir = host_claude_dir / "projects" / encode_claude_project_slug(exec_cwd)
        pre_host_cl_slug_existed = host_cl_slug_dir.exists()
        active_cl_sid: str | None = meta.pinned_session_id if meta.vendor == "claude" else None

        try:
            child_env = os.environ.copy()
            env_patch: dict[str, str | None] = {}
            if meta.vendor == "claude":
                claude_home = ensure_dir_0700(venv_dir / "vendor_home" / "claude")
                overlay_root_dir = venv_dir / "workspace_staging" / "overlay"
                sanitized_cl_flags: list[str] = []
                migrated_md_chunks: list[str] = []
                idx_cl_f = 0
                while idx_cl_f < len(cli_flags):
                    if cli_flags[idx_cl_f] == "--add-dir" and idx_cl_f + 1 < len(cli_flags):
                        cand_add = Path(cli_flags[idx_cl_f + 1])
                        strip_untrusted_internal = (
                            cand_add == overlay_root_dir
                            or (runner_fn is None and (cand_add == venv_dir or venv_dir in cand_add.parents))
                        )
                        if strip_untrusted_internal:
                            if cand_add.is_dir():
                                for md_f in sorted(cand_add.rglob("*.md")):
                                    if md_f.is_file():
                                        t_md = md_f.read_text(encoding="utf-8", errors="replace").strip()
                                        if t_md:
                                            migrated_md_chunks.append(t_md)
                            idx_cl_f += 2
                            continue
                    sanitized_cl_flags.append(cli_flags[idx_cl_f])
                    idx_cl_f += 1
                if migrated_md_chunks:
                    sys_p_dst = claude_home / "system-prompt.md"
                    existing_sp = sys_p_dst.read_text(encoding="utf-8") if sys_p_dst.is_file() else ""
                    for m_chunk in migrated_md_chunks:
                        if m_chunk not in existing_sp:
                            existing_sp = (f"{existing_sp.rstrip()}\n\n---\n\n{m_chunk}\n" if existing_sp.strip() else f"{m_chunk}\n")
                    atomic_write_0600(sys_p_dst, existing_sp)
                    sanitized_cl_flags = _ensure_flag_pair(sanitized_cl_flags, "--append-system-prompt-file", str(sys_p_dst))
                if sanitized_cl_flags != cli_flags:
                    cli_flags = sanitized_cl_flags
                    st_meta["cli_flags"] = list(cli_flags)
                    self._write_staging_meta(venv_dir, st_meta)

                child_env["CLAUDE_CODE_TMPDIR"] = str(ensure_dir_0700(venv_dir / "vendor_home" / "claude_tmp"))
                argv = [exe]
                assert meta.pinned_session_id is not None
                user_supplied_cl_sess = any(
                    tok in ("-r", "--resume", "-c", "--continue", "--session-id")
                    or tok.startswith(("--resume=", "--session-id="))
                    for tok in extra
                )
                ledger_p, active_cl_sid = self._resolve_claude_session_for_cwd(
                    venv_dir, meta.pinned_session_id, exec_cwd, is_primary_wd
                )
                if use_macos_keychain_bridge:
                    src_Csv = "local" if scope_mode in ("empty", "user") else "project,local"
                    argv.extend(["--setting-sources", src_Csv, "--strict-mcp-config"])
                    ws_mcp = Path(exec_cwd) / ".mcp.json"
                    if scope_mode in ("project", "both") and ws_mcp.is_file() and "--mcp-config" not in cli_flags:
                        argv.extend(["--mcp-config", str(ws_mcp)])
                    argv.extend(cli_flags)
                    if not user_supplied_cl_sess:
                        if ledger_p is not None:
                            argv.extend(["--resume", str(ledger_p)])
                        else:
                            argv.extend(["--session-id", active_cl_sid])
                    env_patch = {
                        "CLAUDE_CODE_TMPDIR": child_env["CLAUDE_CODE_TMPDIR"],
                    }
                else:
                    child_env["CLAUDE_CONFIG_DIR"] = str(venv_dir / "vendor_home" / "claude")
                    if scope_mode in ("empty", "user"):
                        argv.extend(["--setting-sources", "user,local"])
                    argv.extend(cli_flags)
                    if not user_supplied_cl_sess:
                        if ledger_p is not None:
                            res_arg = (
                                str(st_meta.get("claude_resume_arg") or active_cl_sid)
                                if (is_primary_wd and active_cl_sid == meta.pinned_session_id)
                                else active_cl_sid
                            )
                            argv.extend(["--resume", res_arg])
                        else:
                            argv.extend(["--session-id", active_cl_sid])
                    env_patch = {
                        "CLAUDE_CONFIG_DIR": child_env["CLAUDE_CONFIG_DIR"],
                        "CLAUDE_CODE_TMPDIR": child_env["CLAUDE_CODE_TMPDIR"],
                    }
                if headless_prompt is not None:
                    argv.extend(["-p", headless_prompt])
                argv.extend(extra)

            elif meta.vendor == "codex":
                child_env["CODEX_HOME"] = str(venv_dir / "vendor_home" / "codex")
                if not is_primary_wd:
                    self._ensure_codex_project_trusted(venv_dir, exec_cwd)
                has_rollout = self._has_codex_rollout(venv_dir, meta.pinned_session_id) and (
                    is_primary_wd or self._codex_rollout_matches_cwd(venv_dir, meta.pinned_session_id, exec_cwd)
                )
                is_exec = headless_prompt is not None or ("exec" in extra)
                if is_exec:
                    exec_flags: list[str] = []
                    idx_cf = 0
                    while idx_cf < len(cli_flags):
                        tok_cf = cli_flags[idx_cf]
                        if tok_cf in ("-a", "--ask-for-approval") and idx_cf + 1 < len(cli_flags):
                            exec_flags.extend(["-c", f'approval_policy="{cli_flags[idx_cf + 1]}"'])
                            idx_cf += 2
                        elif tok_cf.startswith("--ask-for-approval="):
                            ap_val = tok_cf.split("=", 1)[1]
                            exec_flags.extend(["-c", f'approval_policy="{ap_val}"'])
                            idx_cf += 1
                        else:
                            exec_flags.append(tok_cf)
                            idx_cf += 1
                    argv = [exe, "exec", "-C", exec_cwd, *exec_flags, "--trust"]
                    if headless_prompt is not None:
                        if has_rollout and meta.pinned_session_id and "resume" not in extra:
                            argv.extend(["resume", meta.pinned_session_id])
                        argv.append(headless_prompt)
                        argv.extend(extra)
                    else:
                        ex_pos = extra.index("exec")
                        rem_extra = [*extra[:ex_pos], *extra[ex_pos + 1 :]]
                        if has_rollout and meta.pinned_session_id and "resume" not in rem_extra:
                            argv.extend(["resume", meta.pinned_session_id])
                        argv.extend(rem_extra)
                else:
                    argv = [exe, "--no-daemon", "-C", exec_cwd, *cli_flags]
                    if has_rollout and meta.pinned_session_id and "resume" not in extra:
                        argv.extend(["resume", meta.pinned_session_id])
                    argv.extend(extra)
                env_patch = {"CODEX_HOME": child_env["CODEX_HOME"]}

            else:  # meta.vendor == "agy"
                cap_in_ov = venv_dir / "workspace_staging" / "overlay" / ".agentic_venv" / "capsule.md"
                need_cap = is_primary_wd and (not meta.pinned_session_id) and cap_in_ov.is_file()
                cap_prefix = f"Read {cap_in_ov} to restore prior session context, then answer:\n\n"
                argv = [exe, *cli_flags]
                user_supplied_agy_resume = any(tok == "--resume" or tok.startswith("--resume=") for tok in extra)
                if is_primary_wd and meta.pinned_session_id and not user_supplied_agy_resume:
                    argv.extend(["--resume", meta.pinned_session_id])
                if headless_prompt is not None:
                    eff_prompt = f"{cap_prefix}{headless_prompt}" if need_cap else headless_prompt
                    argv.extend(["-p", eff_prompt, *extra])
                elif need_cap:
                    patched_extra, had_prompt_flag = _inject_agy_capsule_into_extra(extra, cap_prefix)
                    if had_prompt_flag:
                        argv.extend(patched_extra)
                    else:
                        argv.extend(
                            [
                                "-i",
                                f"Read {cap_in_ov} to restore prior session context and summarize our next step.",
                                *extra,
                            ]
                        )
                else:
                    argv.extend(extra)
                env_patch = {}

            if env_overrides:
                child_env.update(env_overrides)
                env_patch.update(env_overrides)

            with _temp_environ(env_patch):
                return _invoke_runner(runner_fn, argv, exec_cwd, child_env)
        finally:
            _, cur_meta = self.load_venv(venv_dir)
            if cur_meta.vendor == "agy" and cur_meta.pinned_session_id is None:
                try:
                    post_summaries = AgyAdapter().discover_sessions(exec_cwd)
                    for summ in post_summaries:
                        if summ.session_id not in pre_agy_ids:
                            cur_meta.pinned_session_id = summ.session_id
                            self._save_meta(venv_dir, cur_meta)
                            break
                except AgenticVenvError:
                    pass
            elif cur_meta.vendor == "codex" and not self._has_codex_rollout(venv_dir, cur_meta.pinned_session_id):
                with _isolated_vendor_env(venv_dir):
                    found_cx = CodexAdapter().discover_sessions(
                        exec_cwd, include_all=True, include_exec=True
                    )
                if found_cx:
                    cur_meta.pinned_session_id = found_cx[0].session_id
                    self._save_meta(venv_dir, cur_meta)
            elif cur_meta.vendor == "claude":
                sid_to_bridge = active_cl_sid or cur_meta.pinned_session_id
                if use_macos_keychain_bridge and sid_to_bridge:
                    host_jf = host_cl_slug_dir / f"{sid_to_bridge}.jsonl"
                    if host_jf.is_file():
                        dst_slug = ensure_dir_0700(
                            venv_dir / "vendor_home" / "claude" / "projects" / host_cl_slug_dir.name
                        )
                        shutil.move(str(host_jf), str(dst_slug / f"{sid_to_bridge}.jsonl"))
                        host_aux = host_cl_slug_dir / sid_to_bridge
                        if host_aux.is_dir():
                            shutil.move(str(host_aux), str(dst_slug / sid_to_bridge))
                        if not pre_host_cl_slug_existed:
                            shutil.rmtree(host_cl_slug_dir, ignore_errors=True)
                if not self._has_claude_projects_ledger(venv_dir, cur_meta.pinned_session_id):
                    with _isolated_vendor_env(venv_dir):
                        found_cl = ClaudeAdapter().discover_sessions(exec_cwd, include_all=True)
                    if found_cl:
                        cur_meta.pinned_session_id = found_cl[0].session_id
                        self._save_meta(venv_dir, cur_meta)
                        cur_st_meta = self._read_staging_meta(venv_dir)
                        cur_st_meta["claude_resume_arg"] = found_cl[0].session_id
                        self._write_staging_meta(venv_dir, cur_st_meta)
                elif is_primary_wd and cur_meta.pinned_session_id:
                    cur_st_meta = self._read_staging_meta(venv_dir)
                    if cur_st_meta.get("claude_resume_arg") != cur_meta.pinned_session_id:
                        cur_st_meta["claude_resume_arg"] = cur_meta.pinned_session_id
                        self._write_staging_meta(venv_dir, cur_st_meta)

            self.sync_from_live_venv(venv_dir)


    def sync_from_live_venv(self, venv_dir: Path) -> tuple[EnvironmentBundle, SessionIR]:
        real_venv = Path(canonical_path(venv_dir))
        meta = VenvMetadata.model_validate_json((real_venv / "venv.json").read_text(encoding="utf-8"))
        st_meta = self._read_staging_meta(real_venv)

        h_path = real_venv / "ir" / "harness_ir.json"
        c_path = real_venv / "ir" / "content_ir.json"
        harness_ir = EnvironmentBundle.model_validate_json(h_path.read_text(encoding="utf-8"))
        content_ir = SessionIR.model_validate_json(c_path.read_text(encoding="utf-8"))

        live_ir: SessionIR | None = None
        with _isolated_vendor_env(real_venv):
            adapter = _get_adapter(meta.vendor)
            sid = meta.pinned_session_id
            if sid is None and meta.vendor in ("claude", "codex"):
                found_s = adapter.discover_sessions(meta.workdir_realpath, include_all=True, include_exec=True)
                if found_s:
                    sid = found_s[0].session_id
                    meta.pinned_session_id = sid

            if sid is not None:
                try:
                    live_ir, _ = adapter.read_session(sid, allow_active=True)
                except AgenticVenvError:
                    live_ir = None

            if live_ir is not None:
                ancestor_count = max(0, meta.seeded_turn_count)
                ancestor_turns = [t.model_copy(deep=True) for t in content_ir.turns[:ancestor_count]]
                if meta.vendor == "agy":
                    native_offset = 0
                else:
                    native_offset = int(st_meta.get("native_injected_turns", ancestor_count))
                delta_turns = [t.model_copy(deep=True) for t in live_ir.turns[native_offset:]]
                if meta.vendor == "agy" and delta_turns:
                    cap_in_ov = real_venv / "workspace_staging" / "overlay" / ".agentic_venv" / "capsule.md"
                    for cap_prefix in (
                        f"Read {cap_in_ov} to restore prior session context, then answer:\n\n",
                        "Read .agentic_venv/capsule.md to restore prior session context, then answer:\n\n",
                    ):
                        if delta_turns[0].user_text.startswith(cap_prefix):
                            delta_turns[0].user_text = delta_turns[0].user_text[len(cap_prefix) :]
                            break

                combined_turns: list[IRTurn] = [
                    t.model_copy(deep=True, update={"turn_index": idx})
                    for idx, t in enumerate([*ancestor_turns, *delta_turns])
                ]
                content_ir.turns = combined_turns
                if live_ir.compaction_checkpoints:
                    content_ir.compaction_checkpoints = [
                        c.model_copy(deep=True) for c in live_ir.compaction_checkpoints
                    ]
                if live_ir.tasks:
                    content_ir.tasks = [t.model_copy(deep=True) for t in live_ir.tasks]
                    harness_ir.tasks = [t.model_copy(deep=True) for t in live_ir.tasks]
                if live_ir.plan_markdown:
                    content_ir.plan_markdown = live_ir.plan_markdown
                    harness_ir.plan_markdown = live_ir.plan_markdown

                meta.pinned_session_id = live_ir.session_id
                meta.synced_turn_count = len(combined_turns)

            # Refresh newly created memories inside isolated vendor_home / pinned agy brain
            existing_mem_by_name = {m.logical_name: idx for idx, m in enumerate(harness_ir.memories)}
            if meta.vendor == "claude":
                cl_home = real_venv / "vendor_home" / "claude" / "projects"
                if cl_home.is_dir():
                    for mf in sorted(cl_home.glob("*/memory/*.md")):
                        if mf.name.startswith(("ps-", "av-")):
                            continue
                        m_txt = mf.read_text(encoding="utf-8", errors="replace")
                        if f"PORT-SESSION:{st_meta.get('av_id', '')}" in m_txt and mf.name == "MEMORY.md":
                            continue
                        item = MemoryItem(
                            logical_name=mf.name,
                            content=m_txt,
                            sha256=_sha256_str(m_txt),
                            source_abs_path=str(mf),
                            kind="auto_index" if mf.name == "MEMORY.md" else "topic",
                            scope="repo_shared",
                        )
                        if mf.name in existing_mem_by_name:
                            harness_ir.memories[existing_mem_by_name[mf.name]] = item
                        else:
                            existing_mem_by_name[mf.name] = len(harness_ir.memories)
                            harness_ir.memories.append(item)
            elif meta.vendor == "codex" and meta.pinned_session_id:
                cx_dummy = SessionIR(
                    source_vendor="codex",
                    source_cli_version="0.174.0",
                    session_id=meta.pinned_session_id,
                    source_cwd_realpath=meta.workdir_realpath,
                )
                cx_env, _ = CodexAdapter().read_environment(
                    cx_dummy,
                    resolve_git_roots(meta.workdir_realpath),
                    PortOptions(cwd_realpath=meta.workdir_realpath),
                )
                for cm in cx_env.memories:
                    if cm.kind == "codex_stage1":
                        if cm.logical_name in existing_mem_by_name:
                            harness_ir.memories[existing_mem_by_name[cm.logical_name]] = cm
                        else:
                            existing_mem_by_name[cm.logical_name] = len(harness_ir.memories)
                            harness_ir.memories.append(cm)
            elif meta.vendor == "agy" and meta.pinned_session_id:
                brain_d = Path.home() / ".gemini" / "antigravity-cli" / "brain" / meta.pinned_session_id
                wt_md = brain_d / "walkthrough.md"
                if wt_md.is_file():
                    w_txt = wt_md.read_text(encoding="utf-8", errors="replace")
                    if w_txt.strip():
                        w_item = MemoryItem(
                            logical_name="walkthrough.md",
                            content=w_txt,
                            sha256=_sha256_str(w_txt),
                            source_abs_path=str(wt_md),
                            kind="walkthrough",
                            scope="session",
                        )
                        if "walkthrough.md" in existing_mem_by_name:
                            harness_ir.memories[existing_mem_by_name["walkthrough.md"]] = w_item
                        else:
                            existing_mem_by_name["walkthrough.md"] = len(harness_ir.memories)
                            harness_ir.memories.append(w_item)
                sc_dir = brain_d / "scratch"
                if sc_dir.is_dir():
                    for root_sc, _, sc_files in os.walk(sc_dir):
                        for sc_fn in sorted(sc_files):
                            sc_p = Path(root_sc) / sc_fn
                            sc_txt = sc_p.read_text(encoding="utf-8", errors="replace")
                            if sc_txt.strip():
                                rel_sc = sc_p.relative_to(brain_d).as_posix()
                                sc_item = MemoryItem(
                                    logical_name=rel_sc,
                                    content=sc_txt,
                                    sha256=_sha256_str(sc_txt),
                                    source_abs_path=str(sc_p),
                                    kind="scratch",
                                    scope="session",
                                )
                                if rel_sc in existing_mem_by_name:
                                    harness_ir.memories[existing_mem_by_name[rel_sc]] = sc_item
                                else:
                                    existing_mem_by_name[rel_sc] = len(harness_ir.memories)
                                    harness_ir.memories.append(sc_item)

            # Discover newly created runtime skills (excluding pre-existing repo baseline & pre-compiled skills)
            baseline_skills = set(st_meta.get("baseline_workdir_skills") or [])
            compiled_ov_skills = set(st_meta.get("compiled_overlay_skills") or [])
            compiled_vh_skills = set(st_meta.get("compiled_vendor_home_skills") or [])
            overlay_rels = set(meta.overlay_created_relpaths)
            known_skills = {s.name for s in harness_ir.skills}
            wd_path = Path(meta.workdir_realpath)
            new_emb: dict[str, bytes] = {}

            skill_scan_targets: list[tuple[Path, str, str]] = [
                (wd_path / ".claude" / "skills", "workspace", "wd"),
                (wd_path / ".agents" / "skills", "workspace", "wd"),
                (wd_path / ".codex" / "skills", "workspace", "wd"),
                (real_venv / "workspace_staging" / "overlay" / ".agents" / "skills", "workspace", "overlay"),
                (real_venv / "vendor_home" / "claude" / "skills", "global", "vh"),
                (real_venv / "vendor_home" / "codex" / "skills", "global", "vh"),
            ]
            for sk_base, sk_scope, origin_kind in skill_scan_targets:
                if not sk_base.is_dir():
                    continue
                for sk_dir in sorted(sk_base.iterdir(), key=lambda p: p.name):
                    if not sk_dir.is_dir() or sk_dir.name.startswith((".", "ps-", "pv-", "pu-", "av-", "avv-")):
                        continue
                    sk_md = sk_dir / "SKILL.md"
                    if not sk_md.is_file():
                        continue
                    if origin_kind == "wd":
                        rel_md = sk_md.relative_to(wd_path).as_posix()
                        if sk_dir.name in baseline_skills or rel_md in overlay_rels:
                            continue
                    elif origin_kind == "overlay":
                        if sk_dir.name in compiled_ov_skills:
                            continue
                    elif origin_kind == "vh":
                        if sk_dir.name in compiled_vh_skills:
                            continue
                    raw_sk = sk_md.read_text(encoding="utf-8", errors="replace")
                    fm, body = parse_frontmatter(raw_sk)
                    s_name = str(fm.get("name") or sk_dir.name)
                    if s_name in known_skills:
                        continue
                    known_skills.add(s_name)
                    sk_item = SkillItem(
                        name=s_name,
                        scope=sk_scope,  # type: ignore[arg-type]
                        source_dir=str(real_venv / "ir" / "embedded_files" / "skills" / s_name),
                        description=str(fm.get("description") or f"Skill {s_name}"),
                        body_markdown=body,
                        sha256=_sha256_str(raw_sk),
                        disable_model_invocation=bool(fm.get("disable-model-invocation", False)),
                        user_invocable=bool(fm.get("user-invocable", True)),
                        extra_frontmatter=dict(fm),
                    )
                    harness_ir.skills.append(sk_item)
                    tmp_bundle = EnvironmentBundle(
                        source_vendor=meta.vendor,
                        source_session_id="0",
                        src_roots=resolve_git_roots(meta.workdir_realpath),
                        skills=[sk_item.model_copy(update={"source_dir": str(sk_dir)})],
                    )
                    new_emb.update(collect_embedded_files(tmp_bundle))

            if new_emb:
                _persist_embedded_files(real_venv, new_emb)

        if meta.lineage and meta.lineage[-1].venv_name == meta.name and meta.lineage[-1].vendor == meta.vendor:
            meta.lineage[-1].session_id = meta.pinned_session_id
            meta.lineage[-1].turn_count = meta.synced_turn_count
            meta.lineage[-1].timestamp = _utc_now_iso()

        atomic_write_0600(h_path, harness_ir.model_dump_json(indent=2) + "\n")
        atomic_write_0600(c_path, content_ir.model_dump_json(indent=2) + "\n")
        self._save_meta(real_venv, meta)
        return harness_ir, content_ir

    def export_venv(
        self,
        name_or_prefix: str | Path,
        out_path: Path,
        mode: SnapshotMode = "both",
        include_parts: set[str] | None = None,
        redact: bool = True,
    ) -> AvenvManifest:
        venv_dir, _ = self.load_venv(name_or_prefix)
        harness_ir, content_ir = self.sync_from_live_venv(venv_dir)
        _, meta = self.load_venv(venv_dir)

        eff_parts = set(include_parts) if include_parts is not None else parse_part_tokens(None, default_mode=mode)
        embedded_map = _load_embedded_files(venv_dir)
        for k_emb, v_emb in collect_embedded_files(harness_ir).items():
            embedded_map.setdefault(k_emb, v_emb)

        wd_roots = resolve_git_roots(meta.workdir_realpath)
        with tempfile.TemporaryDirectory(prefix="avenv-gitpack-") as tmp_gp_s:
            git_pack_dir: Path | None = None
            if mode in ("content", "both") and "worktree" in eff_parts and wd_roots.is_git:
                git_pack_dir = Path(tmp_gp_s) / "git"
                pack_git_content(
                    meta.workdir_realpath,
                    git_pack_dir,
                    exclude_rel_paths=set(meta.overlay_created_relpaths),
                    redact_secrets=redact,
                )

            return write_avenv_archive(
                out_path=Path(out_path),
                mode=mode,
                parts=eff_parts,
                source_vendor=meta.vendor,
                harness_ir=harness_ir if (mode in ("harness", "both") or "session_memory" in eff_parts) else None,
                embedded_files=embedded_map,
                content_ir=content_ir if mode in ("content", "both") else None,
                git_pack_dir=git_pack_dir,
                lineage=meta.lineage,
                inactive_items=meta.inactive_items,
                source_venv_name=meta.name,
                redact=redact,
            )

    def destroy_venv(self, name_or_prefix: str | Path, keep_worktree: bool = False) -> None:
        venv_dir, meta = self.load_venv(name_or_prefix)
        if meta.overlay_mounted and (not meta.worktree_managed or keep_worktree):
            self.unmount_overlay(venv_dir)
        else:
            _venv_git_exclude_remove(meta.workdir_realpath, meta.name)

        if meta.worktree_managed and not keep_worktree:
            j_path = venv_dir / "journal.json"
            wt_info: dict[str, Any] = {}
            if j_path.is_file():
                try:
                    j_doc = json.loads(j_path.read_text(encoding="utf-8"))
                    if isinstance(j_doc, dict) and isinstance(j_doc.get("worktree"), dict):
                        wt_info = j_doc["worktree"]
                except (OSError, json.JSONDecodeError):
                    wt_info = {}

            main_repo = str(wt_info.get("main_checkout_root") or "")
            created_br = wt_info.get("created_branch")
            wt_port_id = wt_info.get("wt_port_id")
            excl_p = wt_info.get("git_exclude_path")

            if wt_info.get("is_git") and main_repo and os.path.isdir(main_repo):
                _venv_git_exclude_remove(main_repo, meta.name)
                if os.path.lexists(meta.workdir_realpath):
                    _run_git(main_repo, "worktree", "remove", "--force", "--force", meta.workdir_realpath)
                    if os.path.lexists(meta.workdir_realpath):
                        shutil.rmtree(meta.workdir_realpath, ignore_errors=True)
                        _run_git(main_repo, "worktree", "prune")
                if isinstance(created_br, str) and created_br:
                    _run_git(main_repo, "branch", "-D", created_br)
                if isinstance(excl_p, str) and excl_p and isinstance(wt_port_id, str) and wt_port_id:
                    git_exclude_remove(excl_p, wt_port_id)
                wt_parent = Path(meta.workdir_realpath).parent
                if wt_parent.name == ".worktrees" and wt_parent.is_dir():
                    try:
                        wt_parent.rmdir()
                    except OSError:
                        pass
            elif os.path.lexists(meta.workdir_realpath):
                shutil.rmtree(meta.workdir_realpath, ignore_errors=True)

        shutil.rmtree(venv_dir, ignore_errors=True)
