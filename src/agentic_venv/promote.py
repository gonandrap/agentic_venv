"""Graduation of venv / `.avenv` customizations into project repos or user vendor configs (`promote` / `unpromote`)."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path, PurePosixPath
import re
import shlex
import shutil
import stat
import sys
import tempfile
from typing import Any, Literal

import tomlkit

from agentic_venv.archive import collect_embedded_files, read_avenv_archive
from agentic_venv.models import (
    AgenticVenvError,
    EnvironmentBundle,
    EnvWriteResult,
    ExitCode,
    HookItem,
    MCPServerItem,
    PortIds,
    PortOptions,
    PromotionJournal,
    SkillItem,
    SubagentItem,
    VendorId,
)
from agentic_venv.selectors import (
    HARNESS_PARTS,
    filter_environment_bundle,
    parse_part_tokens,
)
from agentic_venv.translators.hooks import (
    _compile_matcher,
    _map_hook_event,
    _render_http_hook_shim,
    _render_shim_a,
)
from agentic_venv.translators.mcp_permissions import (
    _compile_single_mcp_for_agy,
    _compile_single_mcp_for_claude,
    _compile_single_mcp_for_codex,
    _shorten_mcp_name,
    _try_parse_prefix_tokens,
)
from agentic_venv.translators.skills_plugins import (
    _AGY_FULL_TOOLS,
    _AGY_RESERVED_AGENTS,
    _ARG_PLACEHOLDER_RE,
    _CLAUDE_RESERVED_AGENTS,
    _DYN_SHELL_RE,
    _VENDOR_PRIVATE_SKILL_KEYS,
    _extract_fallback_description,
    _map_tool_to_agy,
    _map_tool_to_claude,
    _normalize_skill_slug,
)
from agentic_venv.utils.frontmatter import emit_frontmatter
from agentic_venv.utils.paths import (
    atomic_write_0600,
    canonical_path,
    ensure_dir_0700,
    generate_uuid7,
    get_agentic_venv_home,
)
from agentic_venv.venv_store import (
    VenvStore,
    _load_embedded_files,
    evaluate_target_compatibility,
)

# Exact 11 protected paths relative to ~/.gemini that promote/unpromote MUST NEVER touch.
PROTECTED_USER_GEMINI_PATHS: frozenset[str] = frozenset(
    {
        ".env",
        "settings.json",
        "config/config.json",
        "config/import_manifest.json",
        "antigravity-cli/settings.json",
        "antigravity-cli/jetski_state.pbtxt",
        "policies/main.toml",
        "trustedFolders.json",
        "trusted_hooks.json",
        "oauth_creds.json",
        "google_accounts.json",
    }
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _raw_agentic_venv_home() -> Path:
    """Resolve AGENTIC_VENV_HOME or ~/.agentic-venv WITHOUT creating directories (safe for dry_run)."""
    env_h = os.environ.get("AGENTIC_VENV_HOME", "").strip()
    return Path(env_h).expanduser() if env_h else (Path.home() / ".agentic-venv")


def _safe_abs_or_real(path: Path) -> Path:
    if path.exists() or os.path.islink(path):
        return Path(canonical_path(path))
    parent = path.parent
    missing_parts: list[str] = [path.name]
    while not parent.exists() and parent.parent != parent:
        missing_parts.append(parent.name)
        parent = parent.parent
    base = Path(canonical_path(parent)) if parent.exists() else Path(os.path.abspath(os.fspath(parent)))
    for part in reversed(missing_parts):
        base = base / part
    return base


def _assert_not_protected_gemini_path(path: Path, gemini_root: Path) -> None:
    resolved_target = _safe_abs_or_real(path)
    resolved_gemini = _safe_abs_or_real(gemini_root)
    if resolved_target == resolved_gemini or resolved_gemini in resolved_target.parents:
        rel_posix = resolved_target.relative_to(resolved_gemini).as_posix()
        if rel_posix in PROTECTED_USER_GEMINI_PATHS:
            raise AgenticVenvError(
                "ERR_PROTECTED_PATH",
                f"Refusing to touch protected ~/.gemini path '{rel_posix}'.",
                ExitCode.PREFLIGHT_BLOCKED,
            )


def _upsert_agentic_venv_fence(
    existing_text: str,
    promotion_id: str,
    body: str,
    before_heading: str | None = None,
) -> str:
    begin = f"# BEGIN agentic-venv {promotion_id}"
    end = f"# END agentic-venv {promotion_id}"
    block = f"{begin}\n{body.strip()}\n{end}"

    same_re = re.compile(
        r"(?m)^" + re.escape(begin) + r"\r?\n[\s\S]*?^" + re.escape(end) + r"(?:[ \t]*\r?\n)?"
    )
    if same_re.search(existing_text):
        return same_re.sub(lambda _: block + "\n", existing_text, count=1)

    if not existing_text.strip():
        return block + "\n"

    if before_heading:
        head_re = re.compile(r"(?m)^" + re.escape(before_heading) + r"(?:[ \t]*\r?\n|\Z)")
        m_head = head_re.search(existing_text)
        if m_head:
            prefix = existing_text[: m_head.start()].rstrip("\r\n")
            suffix = existing_text[m_head.start() :]
            if prefix:
                return f"{prefix}\n\n{block}\n\n{suffix}"
            return f"{block}\n\n{suffix}"

    return f"{existing_text.rstrip()}\n\n{block}\n"


def _strip_agentic_venv_fence(text: str, promotion_id: str) -> str:
    if not text:
        return ""
    begin = f"# BEGIN agentic-venv {promotion_id}"
    end = f"# END agentic-venv {promotion_id}"

    # 1. Exact inverse when inserted before a heading (`\n\n<block>\n\n<heading>`)
    mid_re = re.compile(
        r"\r?\n\r?\n" + re.escape(begin) + r"\r?\n[\s\S]*?\r?\n" + re.escape(end) + r"\r?\n\r?\n"
    )
    if mid_re.search(text):
        return mid_re.sub("\n\n", text, count=1)

    # 2. Exact inverse when appended at EOF (`\n\n<block>\n`)
    eof_re = re.compile(
        r"\r?\n\r?\n" + re.escape(begin) + r"\r?\n[\s\S]*?\r?\n" + re.escape(end) + r"\r?\n?"
    )
    if eof_re.search(text):
        out = eof_re.sub("\n", text, count=1)
        return out if text.endswith("\n") else out.rstrip("\n")

    # 3. Block at start of file
    sof_re = re.compile(
        r"\A" + re.escape(begin) + r"\r?\n[\s\S]*?\r?\n" + re.escape(end) + r"(?:\r?\n\r?\n|\r?\n)?"
    )
    if sof_re.search(text):
        return sof_re.sub("", text, count=1)

    gen_re = re.compile(
        r"(?m)^" + re.escape(begin) + r"\r?\n[\s\S]*?^" + re.escape(end) + r"\r?\n?"
    )
    return gen_re.sub("", text)


class _PromotionRecorder:
    """Plans or executes file/directory mutations with zero disk writes when `dry_run=True`."""

    def __init__(
        self,
        promotion_id: str,
        target_root: Path,
        gemini_root: Path,
        backups_dir: Path,
        dry_run: bool,
    ) -> None:
        self.promotion_id = promotion_id
        self.target_root = _safe_abs_or_real(target_root)
        self.gemini_root = _safe_abs_or_real(gemini_root)
        self.backups_dir = backups_dir
        self.dry_run = dry_run
        self.created_paths: list[str] = []
        self.backup_files: dict[str, str] = {}
        self.fence_targets: list[str] = []
        self._modes_backup: dict[str, int] = {}
        self._bak_counter = 0

    def _track_missing_parents(self, dst_file: Path) -> None:
        missing_dirs: list[Path] = []
        cur = dst_file.parent
        stop_at = self.target_root if self.target_root.exists() else None
        while not cur.exists() and cur != stop_at and cur.parent != cur:
            missing_dirs.append(cur)
            cur = cur.parent
        for d in reversed(missing_dirs):
            _assert_not_protected_gemini_path(d, self.gemini_root)
            d_str = str(d)
            if d_str not in self.created_paths:
                self.created_paths.append(d_str)
            if not self.dry_run:
                d.mkdir(parents=True, exist_ok=True)

    def _backup_if_existing(self, dst_file: Path) -> bool:
        existed = dst_file.exists() or os.path.islink(dst_file)
        dst_str = str(dst_file)
        if not existed:
            if dst_str not in self.created_paths:
                self.created_paths.append(dst_str)
            return False
        if dst_str not in self.backup_files:
            self._bak_counter += 1
            safe_n = re.sub(r"[^A-Za-z0-9._-]+", "_", dst_file.name) or "file"
            bak_p = self.backups_dir / f"{self._bak_counter:04d}_{safe_n}"
            self.backup_files[dst_str] = str(bak_p)
            if not self.dry_run:
                ensure_dir_0700(self.backups_dir)
                atomic_write_0600(bak_p, dst_file.read_bytes())
                self._modes_backup[dst_str] = stat.S_IMODE(dst_file.stat().st_mode)
                atomic_write_0600(self.backups_dir / "modes.json", json.dumps(self._modes_backup, indent=2) + "\n")
        return True

    def write_file(self, raw_path: Path, data: bytes | str, mode: int = 0o644) -> None:
        dst = _safe_abs_or_real(raw_path)
        _assert_not_protected_gemini_path(dst, self.gemini_root)
        self._track_missing_parents(dst)
        self._backup_if_existing(dst)
        if not self.dry_run:
            atomic_write_0600(dst, data)
            os.chmod(dst, mode)

    def write_fenced_markdown(
        self, raw_path: Path, body: str, before_heading: str | None = None, mode: int = 0o644
    ) -> None:
        if not body.strip():
            return
        dst = _safe_abs_or_real(raw_path)
        _assert_not_protected_gemini_path(dst, self.gemini_root)
        self._track_missing_parents(dst)
        existed = self._backup_if_existing(dst)
        dst_str = str(dst)
        if dst_str not in self.fence_targets:
            self.fence_targets.append(dst_str)
        existing_txt = dst.read_text(encoding="utf-8") if existed and dst.is_file() else ""
        merged = _upsert_agentic_venv_fence(existing_txt, self.promotion_id, body, before_heading=before_heading)
        if not self.dry_run:
            eff_mode = stat.S_IMODE(dst.stat().st_mode) if existed and dst.is_file() else mode
            atomic_write_0600(dst, merged)
            os.chmod(dst, eff_mode)


def _materialize_skill(
    rec: _PromotionRecorder,
    skill: SkillItem,
    src_vendor: VendorId,
    dst_vendor: VendorId,
    skills_base: Path,
    embedded: dict[str, bytes],
) -> None:
    slug = _normalize_skill_slug(skill.name)
    sk_dir = skills_base / slug

    prefix = f"skills/{skill.name}/"
    for emb_k, payload in sorted(embedded.items()):
        if not emb_k.startswith(prefix):
            continue
        rel_sub = emb_k[len(prefix) :].strip("/")
        if not rel_sub or rel_sub.upper() == "SKILL.MD" or ".." in PurePosixPath(rel_sub).parts:
            continue
        mode = 0o755 if (rel_sub.endswith((".sh", ".py")) or payload.startswith(b"#!")) else 0o644
        rec.write_file(sk_dir / rel_sub, payload, mode=mode)

    if skill.source_dir and os.path.isdir(skill.source_dir):
        src_d = Path(skill.source_dir)
        for cur_r, _, fnames in os.walk(src_d, followlinks=False):
            rel_r = Path(cur_r).relative_to(src_d)
            for fn in sorted(fnames):
                if rel_r == Path(".") and fn.upper() == "SKILL.MD":
                    continue
                sf = Path(cur_r) / fn
                if os.path.islink(sf) or not sf.is_file():
                    continue
                rel_posix = (rel_r / fn).as_posix()
                if f"{prefix}{rel_posix}" in embedded:
                    continue
                st_m = sf.stat().st_mode
                rec.write_file(sk_dir / rel_r / fn, sf.read_bytes(), mode=0o755 if (st_m & stat.S_IXUSR) else 0o644)

    clean_desc = (
        " ".join(skill.description.split())[:500]
        if skill.description.strip()
        else _extract_fallback_description(skill.body_markdown, slug)
    )
    meta: dict[str, Any] = {"name": slug, "description": clean_desc}
    if skill.disable_model_invocation or (skill.is_legacy_command and dst_vendor == "claude"):
        meta["disable-model-invocation"] = True
    if dst_vendor == "claude" and (skill.is_legacy_command or skill.disable_model_invocation or not skill.user_invocable):
        meta["user-invocable"] = True if skill.is_legacy_command else skill.user_invocable
    for k, v in skill.extra_frontmatter.items():
        if k in ("name", "description", "disable-model-invocation", "user-invocable"):
            continue
        if dst_vendor in ("agy", "codex") and k in _VENDOR_PRIVATE_SKILL_KEYS:
            continue
        meta[k] = v

    body = skill.body_markdown
    if src_vendor == "claude" and dst_vendor in ("agy", "codex"):
        body, _ = _DYN_SHELL_RE.subn(r"(run command `\1` first and use its output)", body)
        body, arg_n = _ARG_PLACEHOLDER_RE.subn("<user-provided arguments>", body)
        if arg_n > 0 or skill.is_legacy_command:
            body = "> Apply this workflow to the target arguments specified in the user's request.\n\n" + body

    rec.write_file(sk_dir / "SKILL.md", emit_frontmatter(meta, body.rstrip() + "\n"), mode=0o644)


def _materialize_subagent(
    rec: _PromotionRecorder,
    sub: SubagentItem,
    src_vendor: VendorId,
    dst_vendor: VendorId,
    agents_base: Path,
    codex_skills_base: Path,
) -> None:
    body = sub.body_markdown.rstrip() + "\n"
    if dst_vendor == "codex":
        sk_slug = _normalize_skill_slug(sub.name, prefix="agent")
        meta = {
            "name": sk_slug,
            "description": f"Specialized subagent workflow: {' '.join(sub.description.split())[:420] or sub.name}",
        }
        rec.write_file(codex_skills_base / sk_slug / "SKILL.md", emit_frontmatter(meta, body), mode=0o644)
        return

    if dst_vendor == "agy":
        mapped = f"{src_vendor}-{sub.name}" if sub.name.lower() in _AGY_RESERVED_AGENTS else sub.name
        mapped = re.sub(r"[^A-Za-z0-9_-]+", "-", mapped).strip("-") or "subagent"
        if sub.tools is None:
            agy_tools = list(_AGY_FULL_TOOLS)
        else:
            agy_tools = []
            for t in sub.tools:
                for mt in _map_tool_to_agy(t):
                    if mt not in agy_tools:
                        agy_tools.append(mt)
        blocked: set[str] = set()
        for dt in sub.disallowed_tools:
            blocked.update(_map_tool_to_agy(dt))
        agy_tools = [t for t in agy_tools if t not in blocked]
        ag_meta: dict[str, Any] = {
            "name": mapped,
            "description": " ".join(sub.description.split())[:480] or f"Promoted subagent {mapped}",
            "subagent": True,
            "mainAgent": bool(sub.was_main_agent),
            "model": "inherit",
            "tools": agy_tools,
        }
        rec.write_file(agents_base / f"{mapped}.md", emit_frontmatter(ag_meta, body), mode=0o644)
        return

    mapped = f"{src_vendor}-{sub.name}" if sub.name.lower() in _CLAUDE_RESERVED_AGENTS else sub.name
    mapped = re.sub(r"[^A-Za-z0-9_-]+", "-", mapped).strip("-") or "subagent"
    cl_meta: dict[str, Any] = {
        "name": mapped,
        "description": " ".join(sub.description.split())[:480] or f"Promoted subagent {mapped}",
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
    rec.write_file(agents_base / f"{mapped}.md", emit_frontmatter(cl_meta, body), mode=0o644)


def _compile_hooks_dict(
    rec: _PromotionRecorder,
    hooks: list[HookItem],
    src_vendor: VendorId,
    dst_vendor: VendorId,
    scripts_dir: Path,
    mcp_map: dict[str, tuple[str, str]],
) -> dict[str, list[dict[str, Any]]]:
    events_map: dict[str, list[dict[str, Any]]] = {}
    mcp_rev = {short_s: orig_s for orig_s, (_, short_s) in mcp_map.items()}
    for idx, hk in enumerate(hooks):
        mapped_ev, _, _ = _map_hook_event(hk.event, src_vendor, dst_vendor)
        eff_ev = mapped_ev or (hk.event if hk.event in ("Notification", "WorktreeCreate", "WorktreeRemove") and dst_vendor == "claude" else None)
        if eff_ev is None:
            continue
        matcher = _compile_matcher(hk.matcher, src_vendor, dst_vendor, mcp_map)

        if hk.handler_type == "http" and dst_vendor in ("codex", "agy"):
            shim_py = _render_http_hook_shim(hk, rec.promotion_id)
            sh_p = _safe_abs_or_real(scripts_dir / f"http-hook-{idx}.py")
            rec.write_file(sh_p, shim_py, mode=0o755)
            cmd_str = f"{shlex.quote(sys.executable)} {shlex.quote(str(sh_p))}"
            h_entry: dict[str, Any] = {"type": "command", "command": cmd_str, "timeout": hk.timeout_sec}
        elif dst_vendor == "agy" and src_vendor != "agy" and hk.handler_type == "command":
            shim_a = _render_shim_a(
                target_event=eff_ev,
                orig_event=hk.event,
                raw_cmd=hk.command,
                timeout_sec=hk.timeout_sec,
                on_failure=hk.on_failure,
                mcp_rev=mcp_rev,
                plugin_root_dir=hk.plugin_root_dir,
                port_id=rec.promotion_id,
            )
            sh_p = _safe_abs_or_real(scripts_dir / f"shim-a-{idx}.py")
            rec.write_file(sh_p, shim_a, mode=0o755)
            cmd_str = f"{shlex.quote(sys.executable)} {shlex.quote(str(sh_p))}"
            h_entry = {"type": "command", "command": cmd_str, "timeout": hk.timeout_sec}
        else:
            h_entry = {"type": hk.handler_type, "timeout": hk.timeout_sec}
            if hk.command:
                h_entry["command"] = hk.command
            if hk.prompt:
                h_entry["prompt"] = hk.prompt
            if hk.url:
                h_entry["url"] = hk.url

        grp: dict[str, Any] = {"hooks": [h_entry]}
        if matcher:
            grp["matcher"] = matcher
        events_map.setdefault(eff_ev, []).append(grp)
    return events_map


def _load_promotion_source(
    store: VenvStore,
    source_ref: str | Path,
    dry_run: bool,
) -> tuple[VendorId, EnvironmentBundle, dict[str, bytes], str]:
    prefer_managed = (
        isinstance(source_ref, str)
        and "/" not in source_ref
        and os.sep not in source_ref
        and not source_ref.endswith(".avenv")
        and (store.envs_dir / source_ref / "venv.json").is_file()
    )
    cand = Path(source_ref).expanduser()
    if not prefer_managed and cand.is_file():
        with tempfile.TemporaryDirectory(prefix="avenv-promo-") as tmp_s:
            ext_d = ensure_dir_0700(Path(tmp_s) / "ext")
            loaded = read_avenv_archive(cand, ext_d)
            src_v = loaded.manifest.source_vendor
            if loaded.harness_ir is not None:
                h_ir = loaded.harness_ir
            else:
                from agentic_venv.utils.paths import resolve_git_roots

                h_ir = EnvironmentBundle(
                    source_vendor=src_v,
                    source_session_id="00000000-0000-4000-8000-000000000000",
                    src_roots=resolve_git_roots(os.getcwd()),
                )
            return src_v, h_ir, dict(loaded.embedded_files), os.getcwd()

    venv_dir, meta = store.load_venv(source_ref)
    if dry_run:
        h_ir = EnvironmentBundle.model_validate_json((venv_dir / "ir" / "harness_ir.json").read_text(encoding="utf-8"))
    else:
        h_ir, _ = store.sync_from_live_venv(venv_dir)
    embedded = _load_embedded_files(venv_dir)
    for k_emb, v_emb in collect_embedded_files(h_ir).items():
        embedded.setdefault(k_emb, v_emb)
    return meta.vendor, h_ir, embedded, meta.workdir_realpath


def _merge_json_doc(existing_path: Path, patch: dict[str, Any]) -> str:
    doc: dict[str, Any] = {}
    if existing_path.is_file():
        try:
            loaded = json.loads(existing_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                doc = loaded
        except (OSError, json.JSONDecodeError):
            doc = {}
    for k, v in patch.items():
        if isinstance(v, dict) and isinstance(doc.get(k), dict):
            for sk, sv in v.items():
                if isinstance(sv, list) and isinstance(doc[k].get(sk), list):
                    doc[k][sk].extend(sv)
                else:
                    doc[k][sk] = sv
        else:
            doc[k] = v
    return json.dumps(doc, indent=2) + "\n"


def promote_source(
    store: VenvStore,
    source_ref: str | Path,
    to_vendor: VendorId | None = None,
    scope: Literal["user", "project"] = "user",
    target_dir: str | None = None,
    parts: set[str] | None = None,
    dry_run: bool = False,
) -> PromotionJournal:
    """Promote venv or `.avenv` customizations into `scope='user'` or `scope='project'` (`--target-dir`)."""
    if scope not in ("user", "project"):
        raise AgenticVenvError("ERR_INVALID_ARGUMENTS", f"Invalid promote scope '{scope}'.", ExitCode.PREFLIGHT_BLOCKED)

    src_vendor, raw_harness, embedded, default_wd = _load_promotion_source(store, source_ref, dry_run=dry_run)
    eff_vendor: VendorId = to_vendor or src_vendor
    if eff_vendor not in ("claude", "codex", "agy"):
        raise AgenticVenvError("ERR_INVALID_VENDOR", f"Invalid vendor '{eff_vendor}'.", ExitCode.PREFLIGHT_BLOCKED)

    eff_parts = parse_part_tokens(list(parts), default_mode="harness") if parts is not None else set(HARNESS_PARTS)
    filtered_h = filter_environment_bundle(raw_harness, eff_parts, scope="both", user_parts=eff_parts)
    active_bundle, _ = evaluate_target_compatibility(filtered_h, eff_vendor)

    gemini_user_dir = Path.home() / ".gemini"
    claude_user_dir = Path(os.environ.get("CLAUDE_CONFIG_DIR", "").strip() or (Path.home() / ".claude"))
    codex_user_dir = Path(os.environ.get("CODEX_HOME", "").strip() or (Path.home() / ".codex"))

    av_home_raw = _raw_agentic_venv_home()
    promo_uuid = generate_uuid7()
    compact = promo_uuid.replace("-", "")
    hex_tok = compact[20:24]
    if (
        (av_home_raw / "promotions" / f"av-{hex_tok}.json").exists()
        or (store.home / "promotions" / f"av-{hex_tok}.json").exists()
        or (gemini_user_dir / "config" / "plugins" / f"av-{hex_tok}").exists()
    ):
        hex_tok = compact[20:26]
    promotion_id = f"av-{hex_tok}"

    if scope == "project":
        target_root_raw = Path(target_dir).expanduser() if target_dir else Path(default_wd)
    else:
        target_root_raw = (
            claude_user_dir if eff_vendor == "claude" else (codex_user_dir if eff_vendor == "codex" else gemini_user_dir)
        )

    target_root = _safe_abs_or_real(target_root_raw)
    backups_dir = _safe_abs_or_real(av_home_raw / "promotions" / f"{promotion_id}.backups")
    rec = _PromotionRecorder(
        promotion_id=promotion_id,
        target_root=target_root,
        gemini_root=gemini_user_dir,
        backups_dir=backups_dir,
        dry_run=dry_run,
    )

    ids = PortIds(
        port_uuid=promo_uuid,
        hex_token=hex_tok,
        port_id=promotion_id,
        agy_pv_id=promotion_id,
        agy_pu_id=promotion_id,
        target_session_id=promo_uuid,
    )

    # 1. Rules & Memories -> fenced Markdown blocks + modular rules
    fenced_sections: list[str] = []
    for idx_r, rule in enumerate(active_bundle.rules):
        if rule.globs and eff_vendor in ("claude", "agy"):
            slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", PurePosixPath(rule.logical_name).stem).strip("-") or f"rule-{idx_r}"
            if eff_vendor == "claude":
                mod_base = (claude_user_dir / "rules") if scope == "user" else (target_root / ".claude" / "rules")
                doc = emit_frontmatter({"paths": list(rule.globs)}, rule.body_markdown.rstrip() + "\n", quote_list_keys=("paths",))
            else:
                mod_base = (gemini_user_dir / "config" / "rules") if scope == "user" else (target_root / ".agents" / "rules")
                doc = emit_frontmatter({"trigger": "glob", "globs": list(rule.globs)}, rule.body_markdown.rstrip() + "\n")
            rec.write_file(mod_base / f"{promotion_id}-{slug}.md", doc, mode=0o644)
        elif rule.body_markdown.strip():
            fenced_sections.append(rule.body_markdown.strip())

    for mem in active_bundle.memories:
        if mem.kind != "subagent" and mem.content.strip():
            fenced_sections.append(mem.content.strip())

    if fenced_sections:
        joined_md = "\n\n".join(fenced_sections)
        if eff_vendor == "claude":
            md_target = (claude_user_dir / "CLAUDE.md") if scope == "user" else (target_root / "CLAUDE.md")
            rec.write_fenced_markdown(md_target, joined_md)
        elif eff_vendor == "codex":
            md_target = (codex_user_dir / "AGENTS.md") if scope == "user" else (target_root / "AGENTS.md")
            rec.write_fenced_markdown(md_target, joined_md)
        else:
            md_target = (gemini_user_dir / "GEMINI.md") if scope == "user" else (target_root / "GEMINI.md")
            before_h = "## Gemini Added Memories" if scope == "user" else None
            rec.write_fenced_markdown(md_target, joined_md, before_heading=before_h)

    # 2. Skills (including plugin skills when plugins are promoted)
    all_skills = list(active_bundle.skills)
    for pl in active_bundle.plugins:
        all_skills.extend(pl.skills)
    if eff_vendor == "claude":
        skills_base = (claude_user_dir / "skills") if scope == "user" else (target_root / ".claude" / "skills")
    elif eff_vendor == "codex":
        skills_base = (codex_user_dir / "skills") if scope == "user" else (target_root / ".agents" / "skills")
    else:
        skills_base = (gemini_user_dir / "config" / "skills") if scope == "user" else (target_root / ".agents" / "skills")

    for sk in all_skills:
        _materialize_skill(rec, sk, active_bundle.source_vendor, eff_vendor, skills_base, embedded)

    # 3. Subagents
    if eff_vendor == "claude":
        agents_base = (claude_user_dir / "agents") if scope == "user" else (target_root / ".claude" / "agents")
    elif eff_vendor == "agy":
        agents_base = (gemini_user_dir / "config" / "agents") if scope == "user" else (target_root / ".agents" / "agents")
    else:
        agents_base = target_root
    for sub in active_bundle.subagents:
        _materialize_subagent(rec, sub, active_bundle.source_vendor, eff_vendor, agents_base, skills_base)

    # 4. MCP Servers, Hooks, Plugins, & Permissions
    all_mcps: list[MCPServerItem] = list(active_bundle.mcp_servers)
    all_hooks: list[HookItem] = list(active_bundle.hooks)
    for pl in active_bundle.plugins:
        all_mcps.extend(pl.mcp_servers)
        all_hooks.extend(pl.hooks)

    mcp_map: dict[str, tuple[str, str]] = {}
    for srv in all_mcps:
        short_n, _ = _shorten_mcp_name(srv.name)
        mcp_map[srv.name] = (promotion_id, short_n)

    if eff_vendor == "agy":
        plug_dir = (
            (gemini_user_dir / "config" / "plugins" / promotion_id)
            if scope == "user"
            else (target_root / ".agents" / "plugins" / promotion_id)
        )
        if all_mcps or all_hooks or active_bundle.plugins:
            pjson = {
                "name": promotion_id,
                "version": "0.1.0",
                "description": f"Promoted by agentic-venv ({promotion_id})",
            }
            rec.write_file(plug_dir / "plugin.json", json.dumps(pjson, indent=2) + "\n", mode=0o644)
        if all_mcps:
            dummy_res = EnvWriteResult()
            dummy_opts = PortOptions(cwd_realpath=str(target_root), mcp_http_bridge=True)
            mcp_doc: dict[str, dict[str, Any]] = {"mcpServers": {}}
            for srv in all_mcps:
                short_n = mcp_map[srv.name][1]
                _, entry = _compile_single_mcp_for_agy(
                    srv, "workspace", str(target_root), ids, dummy_opts, dummy_res, []
                )
                entry.pop("variables", None)
                mcp_doc["mcpServers"][short_n] = entry
            rec.write_file(plug_dir / "mcp_config.json", json.dumps(mcp_doc, indent=2) + "\n", mode=0o600 if scope == "user" else 0o644)
        if all_hooks:
            hooks_ev = _compile_hooks_dict(
                rec, all_hooks, active_bundle.source_vendor, "agy", plug_dir / "hooks", mcp_map
            )
            if hooks_ev:
                rec.write_file(plug_dir / "hooks" / "hooks.json", json.dumps({"hooks": hooks_ev}, indent=2) + "\n", mode=0o644)

    elif eff_vendor == "claude":
        if all_mcps:
            mcp_entries = {srv.name: _compile_single_mcp_for_claude(srv, "claude") for srv in all_mcps}
            if scope == "project":
                mcp_target = target_root / ".mcp.json"
            else:
                mcp_target = (
                    (claude_user_dir / ".claude.json")
                    if os.environ.get("CLAUDE_CONFIG_DIR", "").strip()
                    else (Path.home() / ".claude.json")
                )
            rec.write_file(mcp_target, _merge_json_doc(mcp_target, {"mcpServers": mcp_entries}), mode=0o600 if scope == "user" else 0o644)

        settings_patch: dict[str, Any] = {}
        if all_hooks:
            scripts_d = (claude_user_dir / "hooks" / promotion_id) if scope == "user" else (target_root / ".claude" / "hooks" / promotion_id)
            hooks_ev = _compile_hooks_dict(rec, all_hooks, active_bundle.source_vendor, "claude", scripts_d, mcp_map)
            if hooks_ev:
                settings_patch["hooks"] = hooks_ev
        if active_bundle.permissions.rules:
            perms_d: dict[str, list[str]] = {}
            for pr in active_bundle.permissions.rules:
                if pr.kind == "command":
                    perms_d.setdefault(pr.decision, []).append(f"Bash({pr.target_expr})")
            if perms_d:
                settings_patch["permissions"] = perms_d
        if settings_patch:
            s_target = (claude_user_dir / "settings.json") if scope == "user" else (target_root / ".claude" / "settings.json")
            rec.write_file(s_target, _merge_json_doc(s_target, settings_patch), mode=0o600 if scope == "user" else 0o644)

    else:  # eff_vendor == "codex"
        cx_cfg_base = codex_user_dir if scope == "user" else (target_root / ".codex")
        if all_mcps:
            cfg_toml = cx_cfg_base / "config.toml"
            doc_t = tomlkit.parse(cfg_toml.read_text(encoding="utf-8")) if cfg_toml.is_file() else tomlkit.document()
            if "mcp_servers" not in doc_t or not isinstance(doc_t["mcp_servers"], dict):
                doc_t["mcp_servers"] = tomlkit.table(is_super_table=True)
            dummy_res = EnvWriteResult()
            for srv in all_mcps:
                entry_c = _compile_single_mcp_for_codex(srv, dummy_res, [])
                tbl = tomlkit.table()
                for ek, ev in entry_c.items():
                    tbl[ek] = ev
                doc_t["mcp_servers"][srv.name] = tbl
            rec.write_file(cfg_toml, tomlkit.dumps(doc_t), mode=0o600 if scope == "user" else 0o644)

        dec_map = {"deny": "forbidden", "ask": "prompt", "allow": "allow"}
        starlark: list[str] = []
        for pr in active_bundle.permissions.rules:
            if pr.kind == "command":
                toks = _try_parse_prefix_tokens(pr.target_expr, pr.is_regex)
                if toks is not None:
                    starlark.append(f'prefix_rule(\n    pattern = {json.dumps(toks)},\n    decision = "{dec_map[pr.decision]}",\n)')
        if starlark:
            rec.write_file(cx_cfg_base / "rules" / f"{promotion_id}.rules", "\n".join(starlark) + "\n", mode=0o644)

        if all_hooks:
            scripts_d = cx_cfg_base / "hooks" / promotion_id
            hooks_ev = _compile_hooks_dict(rec, all_hooks, active_bundle.source_vendor, "codex", scripts_d, mcp_map)
            if hooks_ev:
                hk_target = cx_cfg_base / "hooks.json"
                rec.write_file(hk_target, _merge_json_doc(hk_target, {"hooks": hooks_ev}), mode=0o644)

    journal = PromotionJournal(
        promotion_id=promotion_id,
        created_at=_utc_now_iso(),
        target_vendor=eff_vendor,
        scope=scope,
        target_root=str(target_root),
        created_paths=rec.created_paths,
        backup_files=rec.backup_files,
        fence_targets=rec.fence_targets,
    )

    if not dry_run:
        primary_promos = ensure_dir_0700(get_agentic_venv_home() / "promotions")
        payload_j = journal.model_dump_json(indent=2) + "\n"
        atomic_write_0600(primary_promos / f"{promotion_id}.json", payload_j)
        if canonical_path(store.home) != canonical_path(get_agentic_venv_home()):
            store_promos = ensure_dir_0700(store.home / "promotions")
            atomic_write_0600(store_promos / f"{promotion_id}.json", payload_j)

    return journal


def unpromote(store: VenvStore, promotion_id: str) -> None:
    """Revert fenced blocks, backups, and created files/directories recorded in `PromotionJournal`."""
    clean_id = promotion_id.strip()
    if not clean_id or "/" in clean_id or ".." in clean_id:
        raise AgenticVenvError("ERR_PROMOTION_NOT_FOUND", f"Invalid promotion ID '{promotion_id}'.", ExitCode.PREFLIGHT_BLOCKED)

    av_home = _raw_agentic_venv_home()
    cand_files = [
        av_home / "promotions" / f"{clean_id}.json",
        store.home / "promotions" / f"{clean_id}.json",
    ]
    found_journals = [p for p in cand_files if p.is_file()]
    if not found_journals:
        raise AgenticVenvError(
            "ERR_PROMOTION_NOT_FOUND",
            f"Promotion journal '{clean_id}' not found.",
            ExitCode.PREFLIGHT_BLOCKED,
        )

    journal = PromotionJournal.model_validate_json(found_journals[0].read_text(encoding="utf-8"))
    gemini_root = Path.home() / ".gemini"

    modes_map: dict[str, int] = {}
    for bak_s in journal.backup_files.values():
        modes_f = Path(bak_s).parent / "modes.json"
        if modes_f.is_file():
            try:
                loaded_m = json.loads(modes_f.read_text(encoding="utf-8"))
                if isinstance(loaded_m, dict):
                    modes_map = {str(k): int(v) for k, v in loaded_m.items()}
            except (OSError, json.JSONDecodeError, ValueError):
                modes_map = {}
            break

    created_set = set(journal.created_paths)
    fence_set = set(journal.fence_targets)

    # 1. Strip `# BEGIN/END agentic-venv <promotion_id>` fences from fenced targets
    for ft_str in journal.fence_targets:
        ft = Path(ft_str)
        _assert_not_protected_gemini_path(ft, gemini_root)
        if not ft.is_file():
            continue
        cur_txt = ft.read_text(encoding="utf-8")
        stripped = _strip_agentic_venv_fence(cur_txt, journal.promotion_id)
        if not stripped.strip() and ft_str in created_set:
            ft.unlink(missing_ok=True)
        elif stripped != cur_txt:
            orig_m = modes_map.get(ft_str, stat.S_IMODE(ft.stat().st_mode))
            atomic_write_0600(ft, stripped)
            os.chmod(ft, orig_m)

    # 2. Restore non-fenced backed-up configuration files byte-for-byte
    for orig_str, bak_str in journal.backup_files.items():
        if orig_str in fence_set:
            continue
        orig_p = Path(orig_str)
        bak_p = Path(bak_str)
        _assert_not_protected_gemini_path(orig_p, gemini_root)
        if bak_p.is_file():
            orig_m = modes_map.get(orig_str, 0o600)
            orig_p.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_0600(orig_p, bak_p.read_bytes())
            os.chmod(orig_p, orig_m)

    # 3. Remove created files first, then created empty directories deepest-first
    file_paths: list[Path] = []
    dir_paths: list[Path] = []
    for cp_str in journal.created_paths:
        cp = Path(cp_str)
        _assert_not_protected_gemini_path(cp, gemini_root)
        if os.path.islink(cp) or cp.is_file():
            file_paths.append(cp)
        elif cp.is_dir():
            dir_paths.append(cp)

    for fp in reversed(file_paths):
        try:
            fp.unlink(missing_ok=True)
        except OSError:
            pass

    for dp in sorted(dir_paths, key=lambda p: (len(p.parts), str(p)), reverse=True):
        if dp.is_dir() and not os.path.islink(dp):
            try:
                dp.rmdir()
            except OSError:
                pass

    # 4. Clean up promotion journal & backup directory
    for jf in cand_files:
        jf.unlink(missing_ok=True)
        shutil.rmtree(jf.parent / f"{clean_id}.backups", ignore_errors=True)
