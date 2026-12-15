"""Deterministic `.avenv` tar.gz packager, fail-closed safe reader, and embedded file collector."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import gzip
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import shlex
import tarfile
import tempfile
from typing import Any

from agentic_venv.models import (
    AgenticVenvError,
    AvenvManifest,
    EnvironmentBundle,
    ExitCode,
    GitBundleMeta,
    HookItem,
    InactiveItemRecord,
    LineageHop,
    MCPServerItem,
    SessionIR,
    SnapshotMode,
    VendorId,
)
from agentic_venv.selectors import (
    CONTENT_PARTS,
    HARNESS_PARTS,
    filter_environment_bundle,
    filter_session_ir,
)
from agentic_venv.utils.paths import atomic_write_0600, canonical_path, ensure_dir_0700
from agentic_venv.utils.redact import externalize_blobs, is_high_entropy_secret_candidate, scrub_ir_leaves, scrub_text

_FORBIDDEN_OAUTH_BASENAMES: frozenset[str] = frozenset(
    {
        "auth.json",
        ".credentials.json",
        "oauth_creds.json",
        ".claude.json",
        "google_accounts.json",
    }
)

_SKIP_EMBED_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        "node_modules",
        ".venv",
        "venv",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".worktrees",
        ".port_session",
        ".agentic_venv",
        ".superpowers",
    }
)

_SHELL_BUILTINS_AND_WRAPPERS: frozenset[str] = frozenset(
    {
        "sh",
        "bash",
        "zsh",
        "/bin/sh",
        "/bin/bash",
        "/bin/zsh",
        "/usr/bin/env",
        "env",
        "exec",
        "echo",
        "printf",
        "true",
        "false",
        "exit",
        "cd",
        "export",
        "test",
        "[",
    }
)

_ENV_VAR_REF_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-[^}]*)?\}")
_INTERNAL_ENV_VARS: frozenset[str] = frozenset(
    {"CLAUDE_PLUGIN_ROOT", "PLUGIN_ROOT", "CLAUDE_PROJECT_DIR", "HOME", "PATH", "PWD", "USER", "TMPDIR"}
)
_SECRET_KEY_RE = re.compile(
    r"(?i)(?:SECRET|TOKEN|PASSWORD|PASSWD|API_?KEY|PRIVATE_?KEY|ACCESS_?KEY|AUTH_?KEY|SIGNING_?KEY|CREDENTIAL)"
)


@dataclass
class LoadedAvenv:
    manifest: AvenvManifest
    extract_dir: Path
    harness_ir: EnvironmentBundle | None
    embedded_files: dict[str, bytes]
    content_ir: SessionIR | None
    git_meta: GitBundleMeta | None
    git_dir: Path | None


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _normalize_archive_path(raw: str) -> str:
    if not raw or raw.startswith(("/", "\\")):
        raise AgenticVenvError(
            "ERR_ARCHIVE_UNSAFE_MEMBER",
            f"Unsafe archive member path '{raw}'.",
            ExitCode.PREFLIGHT_BLOCKED,
        )
    parts_native = Path(raw).parts
    posix_obj = PurePosixPath(raw.replace("\\", "/"))
    if ".." in parts_native or ".." in posix_obj.parts or "\\" in raw:
        raise AgenticVenvError(
            "ERR_ARCHIVE_UNSAFE_MEMBER",
            f"Path traversal in archive member '{raw}'.",
            ExitCode.PREFLIGHT_BLOCKED,
        )
    if posix_obj.parts and ":" in posix_obj.parts[0]:
        raise AgenticVenvError(
            "ERR_ARCHIVE_UNSAFE_MEMBER",
            f"Drive-prefixed archive member '{raw}' is forbidden.",
            ExitCode.PREFLIGHT_BLOCKED,
        )
    clean = raw
    while clean.startswith("./"):
        clean = clean[2:]
    clean = clean.strip("/")
    if not clean or clean == ".":
        return ""
    return clean


def _assert_inside_root(entry: Path, real_root: Path) -> Path:
    try:
        resolved = Path(canonical_path(entry))
    except OSError as exc:
        raise AgenticVenvError(
            "ERR_ARCHIVE_UNSAFE_MEMBER",
            f"Unresolvable path '{entry}': {exc}",
            ExitCode.PREFLIGHT_BLOCKED,
        ) from exc
    if resolved != real_root and real_root not in resolved.parents:
        raise AgenticVenvError(
            "ERR_ARCHIVE_UNSAFE_MEMBER",
            f"Symlink '{entry}' escapes root '{real_root}' -> '{resolved}'.",
            ExitCode.PREFLIGHT_BLOCKED,
        )
    return resolved


_SENSITIVE_SYMLINK_ROOT_NAMES = frozenset({".ssh", ".gnupg", ".aws", ".kube"})


def _validate_source_root(src_dir: Path, real_root: Path, key_prefix: str, *, is_symlink: bool) -> None:
    """Block raw credential/root dirs unconditionally while allowing standard symlinked skill/plugin folders."""
    home_real = Path(canonical_path(Path.home()))
    if real_root == Path("/") or real_root == home_real:
        raise AgenticVenvError(
            "ERR_ARCHIVE_UNSAFE_MEMBER",
            f"Source directory '{src_dir}' points to unsafe root '{real_root}'.",
            ExitCode.PREFLIGHT_BLOCKED,
        )
    for sens in _SENSITIVE_SYMLINK_ROOT_NAMES:
        for sens_p in (home_real / sens, Path(canonical_path(home_real / sens))):
            if real_root == sens_p or sens_p in real_root.parents:
                raise AgenticVenvError(
                    "ERR_ARCHIVE_UNSAFE_MEMBER",
                    f"Source directory '{src_dir}' points inside sensitive directory '{sens_p}'.",
                    ExitCode.PREFLIGHT_BLOCKED,
                )
    if is_symlink and key_prefix.startswith("skills/") and not (real_root / "SKILL.md").is_file():
        raise AgenticVenvError(
            "ERR_ARCHIVE_UNSAFE_MEMBER",
            f"Symlinked skill directory '{src_dir}' -> '{real_root}' does not contain SKILL.md.",
            ExitCode.PREFLIGHT_BLOCKED,
        )


def _walk_folder_into_map(src_dir: Path, key_prefix: str, out: dict[str, bytes]) -> None:
    if not os.path.lexists(src_dir):
        return
    if not src_dir.exists() or not src_dir.is_dir():
        return
    real_root = Path(canonical_path(src_dir))
    _validate_source_root(src_dir, real_root, key_prefix, is_symlink=os.path.islink(src_dir))
    visited_dirs: set[str] = {str(real_root)}

    def _recurse(cur_dir: Path, rel_prefix: str) -> None:
        for child in sorted(cur_dir.iterdir(), key=lambda p: p.name):
            if child.name in _SKIP_EMBED_DIRS or child.name in _FORBIDDEN_OAUTH_BASENAMES:
                continue
            rel_child = f"{rel_prefix}/{child.name}" if rel_prefix else child.name
            if os.path.islink(child):
                target = _assert_inside_root(child, real_root)
                if not target.exists():
                    raise AgenticVenvError(
                        "ERR_ARCHIVE_UNSAFE_MEMBER",
                        f"Broken symlink '{child}' inside '{src_dir}'.",
                        ExitCode.PREFLIGHT_BLOCKED,
                    )
                if target.is_dir():
                    if (target / "pyvenv.cfg").is_file():
                        continue
                    t_key = str(target)
                    if t_key not in visited_dirs:
                        visited_dirs.add(t_key)
                        _recurse(target, rel_child)
                elif target.is_file():
                    out[f"{key_prefix}/{rel_child}"] = target.read_bytes()
                continue
            if child.is_dir():
                if (child / "pyvenv.cfg").is_file():
                    continue
                c_key = canonical_path(child)
                if c_key not in visited_dirs:
                    visited_dirs.add(c_key)
                    _recurse(child, rel_child)
            elif child.is_file():
                out[f"{key_prefix}/{rel_child}"] = child.read_bytes()

    _recurse(real_root, "")


def _collect_hook_scripts(hooks: list[HookItem], wt_root: str, out: dict[str, bytes]) -> None:
    if not wt_root or not os.path.isdir(wt_root):
        return
    real_wt = Path(canonical_path(wt_root))
    for hook in hooks:
        if hook.handler_type != "command" or not hook.command.strip():
            continue
        try:
            tokens = shlex.split(hook.command)
        except ValueError:
            tokens = hook.command.split()
        base_dirs = [real_wt]
        if hook.orig_hook_dir_rel:
            cand_sub = (real_wt / hook.orig_hook_dir_rel).resolve()
            if cand_sub == real_wt or real_wt in cand_sub.parents:
                base_dirs.insert(0, cand_sub)
        for tok in tokens:
            expanded = tok.replace("${CLAUDE_PROJECT_DIR}", str(real_wt)).replace("$CLAUDE_PROJECT_DIR", str(real_wt))
            if expanded in _SHELL_BUILTINS_AND_WRAPPERS or expanded.startswith("-"):
                continue
            candidates: list[Path] = []
            if os.path.isabs(expanded):
                abs_p = Path(os.path.abspath(expanded))
                if abs_p == real_wt or real_wt in abs_p.parents:
                    candidates.append(abs_p)
            elif "/" in expanded or expanded.endswith((".sh", ".py", ".js", ".ts", ".mjs")):
                for bd in base_dirs:
                    cand_rel = Path(os.path.abspath(os.fspath(bd / expanded)))
                    if cand_rel == real_wt or real_wt in cand_rel.parents:
                        candidates.append(bd / expanded)
            for cand in candidates:
                if not os.path.lexists(cand):
                    continue
                resolved = Path(canonical_path(cand))
                if resolved != real_wt and real_wt not in resolved.parents:
                    # External host script/symlink target: do not embed outside files into archive, and do not crash.
                    continue
                if resolved.is_file():
                    rel_in_wt = resolved.relative_to(real_wt).as_posix()
                    if PurePosixPath(rel_in_wt).name not in _FORBIDDEN_OAUTH_BASENAMES:
                        out[f"hooks/{rel_in_wt}"] = resolved.read_bytes()
                    break


def collect_embedded_files(bundle: EnvironmentBundle) -> dict[str, bytes]:
    """Walk skill folders, plugin folders, and referenced local hook scripts into relative keys."""
    embedded: dict[str, bytes] = {}
    for skill in bundle.skills:
        if skill.source_dir:
            _walk_folder_into_map(Path(skill.source_dir), f"skills/{skill.name}", embedded)
    for plugin in bundle.plugins:
        if plugin.source_dir:
            _walk_folder_into_map(Path(plugin.source_dir), f"plugins/{plugin.name}", embedded)
        _collect_hook_scripts(plugin.hooks, bundle.src_roots.worktree_root, embedded)
    _collect_hook_scripts(bundle.hooks, bundle.src_roots.worktree_root, embedded)
    return dict(sorted(embedded.items()))


def _scrub_mcp_item(srv: MCPServerItem) -> MCPServerItem:
    cp = srv.model_copy(deep=True)
    if cp.url:
        cp.url = scrub_text(cp.url)[0]
    cp.args = [scrub_text(a)[0] for a in cp.args]
    new_env: dict[str, str] = {}
    for k, v in cp.env.items():
        val = v.strip()
        if not val or "${" in val or val.startswith("$") or val == "<SET_ME>":
            new_env[k] = v
        elif scrub_text(val)[1] > 0 or is_high_entropy_secret_candidate(val) or _SECRET_KEY_RE.search(k):
            new_env[k] = "<SET_ME>"
        else:
            new_env[k] = v
    cp.env = new_env
    new_headers: dict[str, str] = {}
    for hk, hv in cp.headers.items():
        if "${" in hv or hv.strip().startswith("$"):
            new_headers[hk] = hv
        else:
            new_headers[hk] = scrub_text(hv)[0]
    cp.headers = new_headers
    return cp


def _scrub_hook_item(hook: HookItem) -> HookItem:
    cp = hook.model_copy(deep=True)
    cp.command = scrub_text(cp.command)[0]
    cp.prompt = scrub_text(cp.prompt)[0]
    if cp.url:
        cp.url = scrub_text(cp.url)[0]
    cp.headers = {k: (v if "${" in v else scrub_text(v)[0]) for k, v in cp.headers.items()}
    return cp


def _scrub_harness_bundle(bundle: EnvironmentBundle) -> EnvironmentBundle:
    cp = bundle.model_copy(deep=True)
    if cp.plan_markdown is not None:
        cp.plan_markdown = scrub_text(cp.plan_markdown)[0]
    for t in cp.tasks:
        t.subject = scrub_text(t.subject)[0]
        t.description = scrub_text(t.description)[0]
    for r in cp.rules:
        r.body_markdown = scrub_text(r.body_markdown)[0]
    for m in cp.memories:
        m.content = scrub_text(m.content)[0]
    for s in cp.skills:
        s.description = scrub_text(s.description)[0]
        s.body_markdown = scrub_text(s.body_markdown)[0]
    for a in cp.subagents:
        a.description = scrub_text(a.description)[0]
        a.body_markdown = scrub_text(a.body_markdown)[0]
    cp.hooks = [_scrub_hook_item(h) for h in cp.hooks]
    cp.mcp_servers = [_scrub_mcp_item(m) for m in cp.mcp_servers]
    for p in cp.plugins:
        p.rules_markdown = scrub_text(p.rules_markdown)[0]
        for ps in p.skills:
            ps.description = scrub_text(ps.description)[0]
            ps.body_markdown = scrub_text(ps.body_markdown)[0]
        p.hooks = [_scrub_hook_item(h) for h in p.hooks]
        p.mcp_servers = [_scrub_mcp_item(m) for m in p.mcp_servers]
    return cp


def _extract_requirements(
    harness_ir: EnvironmentBundle | None,
    git_meta: GitBundleMeta | None,
) -> tuple[list[str], list[str]]:
    bins: set[str] = set()
    envs: set[str] = set()

    def _scan_str_for_env(s: str) -> None:
        for var_name in _ENV_VAR_REF_RE.findall(s):
            if var_name not in _INTERNAL_ENV_VARS:
                envs.add(var_name)

    def _scan_mcp(srv: MCPServerItem) -> None:
        if srv.command and srv.command not in _SHELL_BUILTINS_AND_WRAPPERS:
            if not srv.command.startswith((".", "/", "$")):
                bins.add(PurePosixPath(srv.command).name)
        if srv.url:
            _scan_str_for_env(srv.url)
        for a in srv.args:
            _scan_str_for_env(a)
        for k, v in srv.env.items():
            _scan_str_for_env(v)
            if v.strip() == "<SET_ME>" and k not in _INTERNAL_ENV_VARS:
                envs.add(k)
        for hv in srv.headers.values():
            _scan_str_for_env(hv)
        for pt in srv.env_vars_passthrough:
            if pt and pt not in _INTERNAL_ENV_VARS:
                envs.add(pt)
        if srv.bearer_token_env_var and srv.bearer_token_env_var not in _INTERNAL_ENV_VARS:
            envs.add(srv.bearer_token_env_var)

    def _scan_hook(hook: HookItem) -> None:
        if hook.handler_type == "command" and hook.command.strip():
            try:
                toks = shlex.split(hook.command)
            except ValueError:
                toks = hook.command.split()
            if toks:
                first = toks[0]
                if first not in _SHELL_BUILTINS_AND_WRAPPERS and not first.startswith((".", "/", "$", "-")):
                    if "=" not in first:
                        bins.add(first)
        for v in hook.allowed_env_vars:
            if v and v not in _INTERNAL_ENV_VARS:
                envs.add(v)
        for hv in hook.headers.values():
            _scan_str_for_env(hv)

    if harness_ir is not None:
        for srv in harness_ir.mcp_servers:
            _scan_mcp(srv)
        for h in harness_ir.hooks:
            _scan_hook(h)
        for p in harness_ir.plugins:
            for srv in p.mcp_servers:
                _scan_mcp(srv)
            for h in p.hooks:
                _scan_hook(h)

    if git_meta is not None:
        from agentic_venv.git_ops import scrub_dotenv_to_template

        for tpl_text in git_meta.env_template_files.values():
            _, keys = scrub_dotenv_to_template(tpl_text)
            for k in keys:
                if k not in _INTERNAL_ENV_VARS:
                    envs.add(k)

    return sorted(bins), sorted(envs)


def _compute_bundle_sha256(member_bytes: dict[str, bytes], manifest_dict: dict[str, Any]) -> str:
    manifest_for_hash = {
        k: v for k, v in manifest_dict.items() if k not in ("exported_at", "bundle_sha256")
    }
    canon_manifest = json.dumps(manifest_for_hash, sort_keys=True, separators=(",", ":")).encode("utf-8")

    digests: dict[str, str] = {"manifest.json": hashlib.sha256(canon_manifest).hexdigest()}
    for name, payload in member_bytes.items():
        if name == "manifest.json":
            continue
        digests[name] = hashlib.sha256(payload).hexdigest()

    hasher = hashlib.sha256()
    for name in sorted(digests):
        hasher.update(f"{name}\0{digests[name]}\n".encode("utf-8"))
    return hasher.hexdigest()


def write_avenv_archive(
    out_path: Path,
    mode: SnapshotMode,
    parts: set[str],
    source_vendor: VendorId,
    harness_ir: EnvironmentBundle | None = None,
    embedded_files: dict[str, bytes] | None = None,
    content_ir: SessionIR | None = None,
    git_pack_dir: Path | None = None,
    lineage: list[LineageHop] | None = None,
    inactive_items: list[InactiveItemRecord] | None = None,
    source_venv_name: str = "",
    redact: bool = True,
) -> AvenvManifest:
    """Write deterministic `.avenv` gzipped POSIX tar archive with SHA-256 content verification."""
    if mode not in ("harness", "content", "both"):
        raise AgenticVenvError("ERR_INVALID_PART", f"Invalid snapshot mode '{mode}'.", ExitCode.PREFLIGHT_BLOCKED)

    if mode == "harness":
        eff_parts = set(parts) & set(HARNESS_PARTS)
    elif mode == "content":
        eff_parts = set(parts) & set(CONTENT_PARTS)
    else:
        eff_parts = set(parts)

    clean_embedded: dict[str, bytes] = {}
    if embedded_files:
        for raw_k, raw_v in embedded_files.items():
            norm_k = _normalize_archive_path(raw_k)
            if not norm_k:
                continue
            bname = PurePosixPath(norm_k).name
            if bname in _FORBIDDEN_OAUTH_BASENAMES:
                raise AgenticVenvError(
                    "ERR_FORBIDDEN_CREDENTIAL_FILE",
                    f"Refusing to include credential file '{raw_k}' in .avenv archive.",
                    ExitCode.PREFLIGHT_BLOCKED,
                )
            if redact:
                from agentic_venv.git_ops import _is_dotenv_filename, scrub_dotenv_to_template

                if _is_dotenv_filename(bname):
                    txt = raw_v.decode("utf-8", errors="replace")
                    raw_v = scrub_text(scrub_dotenv_to_template(txt)[0])[0].encode("utf-8")
                elif norm_k.endswith((".md", ".txt", ".json", ".toml", ".yaml", ".yml", ".sh", ".py")):
                    txt = raw_v.decode("utf-8", errors="replace")
                    raw_v = scrub_text(txt)[0].encode("utf-8")
            clean_embedded[norm_k] = raw_v

    member_bytes: dict[str, bytes] = {}
    final_h_ir: EnvironmentBundle | None = None
    final_c_ir: SessionIR | None = None
    loaded_git_meta: GitBundleMeta | None = None

    if mode in ("harness", "both") and harness_ir is not None:
        filtered_h = filter_environment_bundle(harness_ir, parts=eff_parts, scope="both", user_parts=eff_parts)
        final_h_ir = _scrub_harness_bundle(filtered_h) if redact else filtered_h
        member_bytes["harness/harness_ir.json"] = (final_h_ir.model_dump_json(indent=2) + "\n").encode("utf-8")
        for rel_k, payload in sorted(clean_embedded.items()):
            top_seg = rel_k.split("/", 1)[0]
            if (
                (top_seg == "skills" and "skills" in eff_parts)
                or (top_seg == "plugins" and "plugins" in eff_parts)
                or (top_seg == "hooks" and "hooks" in eff_parts)
                or top_seg not in ("skills", "plugins", "hooks")
            ):
                member_bytes[f"harness/files/{rel_k}"] = payload
    elif mode == "content" and harness_ir is not None and "session_memory" in eff_parts:
        sess_mems = [m.model_copy(deep=True) for m in harness_ir.memories if m.scope == "session"]
        session_only_h = EnvironmentBundle(
            source_vendor=harness_ir.source_vendor,
            source_session_id=harness_ir.source_session_id,
            src_roots=harness_ir.src_roots.model_copy(deep=True),
            memories=sess_mems,
        )
        final_h_ir = _scrub_harness_bundle(session_only_h) if redact else session_only_h
        member_bytes["harness/harness_ir.json"] = (final_h_ir.model_dump_json(indent=2) + "\n").encode("utf-8")

    if mode in ("content", "both"):
        if content_ir is not None:
            filtered_c = filter_session_ir(content_ir, eff_parts)
            with tempfile.TemporaryDirectory(prefix="avenv-blobs-") as tmp_b_s:
                blobs_dir = Path(tmp_b_s) / "blobs"
                ext_c, _ = externalize_blobs(filtered_c, blobs_dir)
                # Normalize temporary blob directory path in stubs so content_ir.json is deterministic!
                tmp_prefix = str(blobs_dir)
                for turn_list in (ext_c.turns, ext_c.archival_pre_compaction_turns):
                    for turn in turn_list:
                        for step in turn.steps:
                            for pair in step.tool_pairs:
                                if pair.blob_sha256 and tmp_prefix in pair.output_text:
                                    pair.output_text = pair.output_text.replace(tmp_prefix, "content/blobs")
                final_c_ir = scrub_ir_leaves(ext_c)[0] if redact else ext_c
                if blobs_dir.is_dir():
                    for bf in sorted(blobs_dir.iterdir(), key=lambda p: p.name):
                        if bf.is_file():
                            b_raw = bf.read_bytes()
                            if redact and bf.suffix in (".txt", ".json", ".diff"):
                                b_raw = scrub_text(b_raw.decode("utf-8", errors="replace"))[0].encode("utf-8")
                            member_bytes[f"content/blobs/{bf.name}"] = b_raw
            member_bytes["content/content_ir.json"] = (final_c_ir.model_dump_json(indent=2) + "\n").encode("utf-8")

        if "worktree" in eff_parts and git_pack_dir is not None and git_pack_dir.is_dir():
            gm_path = git_pack_dir / "git_meta.json"
            if gm_path.is_file():
                loaded_git_meta = GitBundleMeta.model_validate_json(gm_path.read_text(encoding="utf-8"))
            for gf in sorted(git_pack_dir.iterdir(), key=lambda p: p.name):
                if gf.is_file():
                    member_bytes[f"content/git/{gf.name}"] = gf.read_bytes()

    req_bins, req_envs = _extract_requirements(final_h_ir, loaded_git_meta)
    counts = {
        "rules": len(final_h_ir.rules) if final_h_ir else 0,
        "skills": len(final_h_ir.skills) if final_h_ir else 0,
        "agents": len(final_h_ir.subagents) if final_h_ir else 0,
        "plugins": len(final_h_ir.plugins) if final_h_ir else 0,
        "hooks": len(final_h_ir.hooks) if final_h_ir else 0,
        "mcp_servers": len(final_h_ir.mcp_servers) if final_h_ir else 0,
        "memories": len(final_h_ir.memories) if final_h_ir else 0,
        "turns": len(final_c_ir.turns) if final_c_ir else 0,
        "tasks": len(final_c_ir.tasks) if final_c_ir else (len(final_h_ir.tasks) if final_h_ir else 0),
        "embedded_files": sum(1 for k in member_bytes if k.startswith("harness/files/")),
    }

    provisional = AvenvManifest(
        schema_version=1,
        mode=mode,
        source_vendor=source_vendor,
        source_venv_name=source_venv_name,
        exported_at=_utc_now_iso(),
        bundle_sha256="0" * 64,
        parts_included=sorted(eff_parts),
        required_binaries=req_bins,
        required_env_vars=req_envs,
        inactive_items=[i.model_copy(deep=True) for i in (inactive_items or [])],
        lineage=[h.model_copy(deep=True) for h in (lineage or [])],
        counts=counts,
    )
    prov_dict = provisional.model_dump(mode="json")
    bundle_sha = _compute_bundle_sha256(member_bytes, prov_dict)
    manifest = provisional.model_copy(update={"bundle_sha256": bundle_sha})
    member_bytes["manifest.json"] = (manifest.model_dump_json(indent=2) + "\n").encode("utf-8")

    raw_buf = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", fileobj=raw_buf, mtime=0) as gz:
        with tarfile.open(fileobj=gz, mode="w", format=tarfile.PAX_FORMAT) as tf:
            for m_name in sorted(member_bytes):
                data = member_bytes[m_name]
                info = tarfile.TarInfo(name=m_name)
                info.type = tarfile.REGTYPE
                info.size = len(data)
                info.mtime = 0
                info.uid = 0
                info.gid = 0
                info.uname = ""
                info.gname = ""
                info.mode = 0o644
                tf.addfile(info, io.BytesIO(data))

    atomic_write_0600(out_path, raw_buf.getvalue())
    return manifest


def read_avenv_archive(avenv_path: Path, extract_dir: Path) -> LoadedAvenv:
    """Validate and extract `.avenv` archive safely (fail-closed before writing any file on disk)."""
    if not avenv_path.is_file():
        raise AgenticVenvError(
            "ERR_ARCHIVE_NOT_FOUND",
            f"Archive not found: {avenv_path}",
            ExitCode.PREFLIGHT_BLOCKED,
        )

    member_bytes: dict[str, bytes] = {}
    try:
        with tarfile.open(avenv_path, mode="r:gz") as tf:
            members = tf.getmembers()
            for member in members:
                if (
                    member.name.startswith(("/", "\\"))
                    or ".." in Path(member.name).parts
                    or ".." in PurePosixPath(member.name.replace("\\", "/")).parts
                    or not (member.isfile() or member.isdir())
                ):
                    raise AgenticVenvError(
                        "ERR_ARCHIVE_UNSAFE_MEMBER",
                        f"Unsafe tar member '{member.name}' in '{avenv_path}'.",
                        ExitCode.PREFLIGHT_BLOCKED,
                    )
                norm_name = _normalize_archive_path(member.name)
                if not norm_name or member.isdir():
                    continue
                if PurePosixPath(norm_name).name in _FORBIDDEN_OAUTH_BASENAMES:
                    raise AgenticVenvError(
                        "ERR_FORBIDDEN_CREDENTIAL_FILE",
                        f"Refusing to extract credential file '{norm_name}'.",
                        ExitCode.PREFLIGHT_BLOCKED,
                    )
                fh = tf.extractfile(member)
                member_bytes[norm_name] = fh.read() if fh is not None else b""
    except AgenticVenvError:
        raise
    except (tarfile.TarError, EOFError, OSError) as exc:
        raise AgenticVenvError(
            "ERR_ARCHIVE_CORRUPT",
            f"Failed reading archive '{avenv_path}': {exc}",
            ExitCode.PREFLIGHT_BLOCKED,
        ) from exc

    if "manifest.json" not in member_bytes:
        raise AgenticVenvError(
            "ERR_ARCHIVE_CORRUPT",
            f"Archive '{avenv_path}' is missing manifest.json.",
            ExitCode.PREFLIGHT_BLOCKED,
        )

    try:
        manifest_dict = json.loads(member_bytes["manifest.json"].decode("utf-8"))
        manifest = AvenvManifest.model_validate(manifest_dict)
    except Exception as exc:
        raise AgenticVenvError(
            "ERR_ARCHIVE_CORRUPT",
            f"Invalid manifest.json in '{avenv_path}': {exc}",
            ExitCode.PREFLIGHT_BLOCKED,
        ) from exc

    actual_sha = _compute_bundle_sha256(member_bytes, manifest_dict)
    if actual_sha != manifest.bundle_sha256:
        raise AgenticVenvError(
            "ERR_ARCHIVE_DIGEST_MISMATCH",
            f"Archive digest mismatch in '{avenv_path}': expected {manifest.bundle_sha256}, got {actual_sha}.",
            ExitCode.PREFLIGHT_BLOCKED,
        )

    # Validate JSON schemas, git metadata safety, and nested untracked.tar in memory BEFORE touching extract_dir!
    from agentic_venv.git_ops import validate_git_bundle_meta_safety, validate_untracked_tar_bytes

    harness_ir: EnvironmentBundle | None = None
    if "harness/harness_ir.json" in member_bytes:
        try:
            harness_ir = EnvironmentBundle.model_validate_json(member_bytes["harness/harness_ir.json"].decode("utf-8"))
        except Exception as exc:
            raise AgenticVenvError(
                "ERR_ARCHIVE_CORRUPT",
                f"Invalid harness_ir.json in '{avenv_path}': {exc}",
                ExitCode.PREFLIGHT_BLOCKED,
            ) from exc

    content_ir: SessionIR | None = None
    if "content/content_ir.json" in member_bytes:
        try:
            content_ir = SessionIR.model_validate_json(member_bytes["content/content_ir.json"].decode("utf-8"))
        except Exception as exc:
            raise AgenticVenvError(
                "ERR_ARCHIVE_CORRUPT",
                f"Invalid content_ir.json in '{avenv_path}': {exc}",
                ExitCode.PREFLIGHT_BLOCKED,
            ) from exc

    git_meta: GitBundleMeta | None = None
    if "content/git/git_meta.json" in member_bytes:
        try:
            git_meta = GitBundleMeta.model_validate_json(member_bytes["content/git/git_meta.json"].decode("utf-8"))
        except Exception as exc:
            raise AgenticVenvError(
                "ERR_ARCHIVE_CORRUPT",
                f"Invalid git_meta.json in '{avenv_path}': {exc}",
                ExitCode.PREFLIGHT_BLOCKED,
            ) from exc
        validate_git_bundle_meta_safety(git_meta)

    if "content/git/untracked.tar" in member_bytes:
        validate_untracked_tar_bytes(member_bytes["content/git/untracked.tar"])

    # All security, schema, and digest checks passed — safe to materialize into extract_dir.
    ensure_dir_0700(extract_dir)
    real_ext = Path(canonical_path(extract_dir))
    for norm_name, payload in sorted(member_bytes.items()):
        dst = (real_ext / norm_name).resolve()
        if real_ext not in dst.parents:
            raise AgenticVenvError(
                "ERR_ARCHIVE_UNSAFE_MEMBER",
                f"Resolved path '{dst}' escapes extract_dir '{real_ext}'.",
                ExitCode.PREFLIGHT_BLOCKED,
            )
        atomic_write_0600(dst, payload)

    embedded_files: dict[str, bytes] = {}
    for norm_name, payload in sorted(member_bytes.items()):
        if norm_name.startswith("harness/files/"):
            rel_key = norm_name[len("harness/files/") :]
            if rel_key:
                embedded_files[rel_key] = payload

    git_dir: Path | None = (real_ext / "content" / "git") if git_meta is not None else None

    return LoadedAvenv(
        manifest=manifest,
        extract_dir=real_ext,
        harness_ir=harness_ir,
        embedded_files=embedded_files,
        content_ir=content_ir,
        git_meta=git_meta,
        git_dir=git_dir,
    )
