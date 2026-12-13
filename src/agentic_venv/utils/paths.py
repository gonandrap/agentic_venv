"""Canonical paths, Git root/exclude helpers, slugs, UUIDv7/v4, and RO SQLite backup (ARCH-01 §4.1)."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import subprocess
import tempfile
import time
import urllib.parse
import uuid
from pathlib import Path

from agentic_venv.models import GitRoots, PortIds, VendorId


def canonical_path(path: str | Path) -> str:
    """Resolve all symlinks (e.g. macOS /tmp -> /private/tmp) via os.path.realpath."""
    return os.path.realpath(os.fspath(path))


canon_path = canonical_path


def _git_env() -> dict[str, str]:
    env = os.environ.copy()
    env["GIT_CONFIG_GLOBAL"] = "/dev/null"
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    return env


def resolve_git_roots(cwd: str) -> GitRoots:
    """Resolve worktree, main checkout, and common repo ID roots safely across submodules & bare repos."""
    real_cwd = canonical_path(cwd)
    if not os.path.isdir(real_cwd):
        return GitRoots(
            is_git=False,
            git_dir=None,
            common_dir=None,
            worktree_root=real_cwd,
            main_checkout_root=real_cwd,
            common_repo_id_path=real_cwd,
            case_kind="non_git",
        )

    proc = subprocess.run(
        ["git", "-C", real_cwd, "rev-parse", "--path-format=absolute", "--git-dir", "--git-common-dir", "--show-toplevel"],
        env=_git_env(),
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return GitRoots(
            is_git=False,
            git_dir=None,
            common_dir=None,
            worktree_root=real_cwd,
            main_checkout_root=real_cwd,
            common_repo_id_path=real_cwd,
            case_kind="non_git",
        )

    lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
    if len(lines) < 3:
        return GitRoots(
            is_git=False,
            git_dir=None,
            common_dir=None,
            worktree_root=real_cwd,
            main_checkout_root=real_cwd,
            common_repo_id_path=real_cwd,
            case_kind="non_git",
        )

    git_dir = canonical_path(lines[0])
    common_dir = canonical_path(lines[1])
    toplevel = canonical_path(lines[2])

    # Case 1: Standard checkout or linked worktree of non-bare repository
    if os.path.basename(common_dir) == ".git":
        main_checkout = canonical_path(os.path.dirname(common_dir))
        return GitRoots(
            is_git=True,
            git_dir=git_dir,
            common_dir=common_dir,
            worktree_root=toplevel,
            main_checkout_root=main_checkout,
            common_repo_id_path=main_checkout,
            case_kind="standard_or_linked",
        )

    # Case 2: Git submodule (git_dir == common_dir under <super>/.git/modules/<sub>)
    if git_dir == common_dir:
        return GitRoots(
            is_git=True,
            git_dir=git_dir,
            common_dir=common_dir,
            worktree_root=toplevel,
            main_checkout_root=toplevel,
            common_repo_id_path=toplevel,
            case_kind="submodule",
        )

    # Case 3: Linked worktree of a bare repository (or custom non-.git common_dir)
    main_checkout = toplevel
    wt_proc = subprocess.run(
        ["git", "-C", real_cwd, "worktree", "list", "--porcelain"],
        env=_git_env(),
        capture_output=True,
        text=True,
        check=False,
    )
    if wt_proc.returncode == 0:
        stanzas = [s for s in wt_proc.stdout.strip().split("\n\n") if s.strip()]
        if stanzas:
            # Stanza 0 is always the primary repository entry; if non-bare, use its realpath.
            primary_lines = [s.strip() for s in stanzas[0].splitlines() if s.strip()]
            wt_path: str | None = None
            is_bare = False
            for sl in primary_lines:
                if sl.startswith("worktree "):
                    wt_path = sl[len("worktree ") :]
                elif sl == "bare":
                    is_bare = True
            if wt_path and not is_bare:
                cand_wt = canonical_path(wt_path)
                if cand_wt != common_dir:
                    main_checkout = cand_wt
                else:
                    cw_proc = subprocess.run(
                        ["git", "-C", common_dir, "config", "--get", "core.worktree"],
                        env=_git_env(),
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    if cw_proc.returncode == 0 and cw_proc.stdout.strip():
                        raw_cw = cw_proc.stdout.strip()
                        resolved_cw = raw_cw if os.path.isabs(raw_cw) else os.path.join(common_dir, raw_cw)
                        main_checkout = canonical_path(resolved_cw)

    return GitRoots(
        is_git=True,
        git_dir=git_dir,
        common_dir=common_dir,
        worktree_root=toplevel,
        main_checkout_root=main_checkout,
        common_repo_id_path=common_dir,
        case_kind="bare_linked",
    )


def git_exclude_upsert(workdir: str, port_id: str, rel_paths: list[str]) -> str | None:
    """Upsert an idempotent per-port fence into $GIT_COMMON_DIR/info/exclude."""
    real_workdir = canonical_path(workdir)
    probe_dir = Path(real_workdir)
    while not probe_dir.is_dir() and probe_dir.parent != probe_dir:
        probe_dir = probe_dir.parent
    if not probe_dir.is_dir():
        return None

    roots = resolve_git_roots(str(probe_dir))
    if not roots.is_git:
        return None
    if real_workdir != roots.worktree_root and not real_workdir.startswith(roots.worktree_root + os.sep):
        return None

    proc = subprocess.run(
        ["git", "-C", str(probe_dir), "rev-parse", "--path-format=absolute", "--git-path", "info/exclude"],
        env=_git_env(),
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        return None

    raw_excl = Path(proc.stdout.strip())
    raw_excl.parent.mkdir(parents=True, exist_ok=True)
    excl_path = Path(canonical_path(raw_excl.parent)) / raw_excl.name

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

    begin_marker = f"# BEGIN PORT-SESSION-EXCLUDE:{port_id}"
    end_marker = f"# END PORT-SESSION-EXCLUDE:{port_id}"
    block_lines = [begin_marker, *normalized, end_marker]
    block_str = "\n".join(block_lines) + "\n"

    existing = excl_path.read_text(encoding="utf-8") if excl_path.exists() else ""
    fence_re = re.compile(
        r"(?m)^" + re.escape(begin_marker) + r"\r?\n[\s\S]*?^" + re.escape(end_marker) + r"\r?\n?"
    )
    if fence_re.search(existing):
        updated = fence_re.sub(block_str, existing, count=1)
    else:
        if existing and not existing.endswith("\n"):
            updated = existing + "\n" + block_str
        else:
            updated = existing + block_str

    excl_path.write_text(updated, encoding="utf-8")
    return str(excl_path)


def git_exclude_remove(exclude_path: str, port_id: str) -> None:
    """Strip ONLY # BEGIN/END PORT-SESSION-EXCLUDE:<port_id>, leaving prior content byte-clean."""
    p = Path(exclude_path)
    if not p.is_file():
        return
    existing = p.read_text(encoding="utf-8")
    begin_marker = f"# BEGIN PORT-SESSION-EXCLUDE:{port_id}"
    end_marker = f"# END PORT-SESSION-EXCLUDE:{port_id}"
    fence_re = re.compile(
        r"(?m)^" + re.escape(begin_marker) + r"\r?\n[\s\S]*?^" + re.escape(end_marker) + r"\r?\n?"
    )
    updated = fence_re.sub("", existing)
    if updated != existing:
        p.write_text(updated, encoding="utf-8")


def encode_claude_project_slug(real_cwd: str) -> str:
    """Encode a canonical CWD using Claude Code's non-alphanumeric '-' sanitization."""
    stripped = real_cwd.rstrip("/\\") or "/"
    return re.sub(r"[^a-zA-Z0-9]", "-", stripped)


def _cwd_matches(candidate: str, real_cwd: str) -> bool:
    if candidate == real_cwd:
        return True
    try:
        return canonical_path(candidate) == canonical_path(real_cwd)
    except OSError:
        return False


def _project_dir_matches_cwd(proj_dir: Path, real_cwd: str) -> bool:
    idx_file = proj_dir / "sessions-index.json"
    if idx_file.is_file():
        try:
            idx_data = json.loads(idx_file.read_text(encoding="utf-8"))
            if isinstance(idx_data, dict):
                proj_path = idx_data.get("projectPath")
                if isinstance(proj_path, str) and proj_path:
                    return _cwd_matches(proj_path, real_cwd)
        except (OSError, json.JSONDecodeError):
            pass

    for jsonl_file in sorted(proj_dir.glob("*.jsonl")):
        if jsonl_file.name.startswith("agent-"):
            continue
        try:
            lines = jsonl_file.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        fallback_cwd: str | None = None
        for line in reversed(lines):
            line_s = line.strip()
            if not line_s:
                continue
            try:
                rec = json.loads(line_s)
            except json.JSONDecodeError:
                continue
            if not isinstance(rec, dict):
                continue
            rec_cwd = rec.get("cwd")
            if isinstance(rec_cwd, str) and rec_cwd:
                if rec.get("type") == "user":
                    return _cwd_matches(rec_cwd, real_cwd)
                if fallback_cwd is None:
                    fallback_cwd = rec_cwd
        if fallback_cwd is not None:
            return _cwd_matches(fallback_cwd, real_cwd)

    return False


def find_claude_project_dirs(claude_dir: Path, real_cwd: str) -> list[Path]:
    """Locate Claude project directories for real_cwd (<=200 exact + >200 prefix scan w/ cwd verify)."""
    projects_dir = claude_dir / "projects"
    if not projects_dir.is_dir():
        return []

    slug = encode_claude_project_slug(real_cwd)
    if len(slug) <= 200:
        exact = projects_dir / slug
        return [exact] if exact.is_dir() else []

    prefix = slug[:200]
    matches: list[Path] = []
    for entry in sorted(projects_dir.iterdir(), key=lambda p: p.name):
        if entry.is_dir() and entry.name.startswith(prefix):
            if _project_dir_matches_cwd(entry, real_cwd):
                matches.append(entry)
    return matches


def generate_uuid7() -> str:
    """Generate lowercase RFC 9562 UUIDv7 (48b ms + 0x7 + 12b rand_a + 0b10 + 62b rand_b)."""
    ts_ms = time.time_ns() // 1_000_000
    rand_bytes = os.urandom(10)
    rand_a = int.from_bytes(rand_bytes[:2], "big") & 0x0FFF
    rand_b = int.from_bytes(rand_bytes[2:], "big") & ((1 << 62) - 1)
    uuid_int = (
        ((ts_ms & ((1 << 48) - 1)) << 80)
        | (0x7 << 76)
        | (rand_a << 64)
        | (0b10 << 62)
        | rand_b
    )
    return str(uuid.UUID(int=uuid_int))


def generate_uuid4() -> str:
    """Generate lowercase RFC 4122 UUIDv4 (mandatory for claude --session-id / --resume)."""
    return str(uuid.uuid4())


uuid7_str = generate_uuid7
uuid4_str = generate_uuid4


def _token_collides(
    hex_tok: str,
    roots: GitRoots,
    worktree_dir: str | None,
    codex_home: Path,
    agy_cfg_dir: Path,
) -> bool:
    ps, pv, pu = f"ps-{hex_tok}", f"pv-{hex_tok}", f"pu-{hex_tok}"
    wt_dirs = [Path(roots.worktree_root), Path(roots.main_checkout_root)]
    if worktree_dir:
        wt_dirs.append(Path(worktree_dir))

    for w in wt_dirs:
        if os.path.lexists(w / ".port_session" / ps):
            return True
        if os.path.lexists(w / ".agents" / "plugins" / ps):
            return True
        if os.path.lexists(w / ".agents" / "plugins" / pv):
            return True

    wt_root_p = Path(roots.worktree_root)
    if os.path.lexists(Path(roots.main_checkout_root) / ".worktrees" / f"port-{ps}"):
        return True
    if os.path.lexists(wt_root_p.parent / f"{wt_root_p.name}-{ps}"):
        return True
    if os.path.lexists(codex_home / f"{ps}.config.toml"):
        return True
    for plug in (ps, pv, pu):
        if os.path.lexists(agy_cfg_dir / "plugins" / plug):
            return True
    if os.path.lexists(Path.home() / ".port_session" / "by-id" / ps):
        return True
    return False


def derive_port_ids(
    roots: GitRoots,
    dst: VendorId,
    worktree_dir: str | None,
    codex_home: Path,
    agy_cfg_dir: Path,
) -> PortIds:
    """Derive PortIds with [20:24] -> [20:25] collision widening and vendor-appropriate target UUID."""
    port_uuid = generate_uuid7()
    compact = port_uuid.replace("-", "")
    hex_token = compact[20:24]
    if _token_collides(hex_token, roots, worktree_dir, codex_home, agy_cfg_dir):
        hex_token = compact[20:25]

    target_session_id = generate_uuid4() if dst == "claude" else generate_uuid7()
    return PortIds(
        port_uuid=port_uuid,
        hex_token=hex_token,
        port_id=f"ps-{hex_token}",
        agy_pv_id=f"pv-{hex_token}",
        agy_pu_id=f"pu-{hex_token}",
        target_session_id=target_session_id,
    )


def ensure_dir_0700(path: Path) -> Path:
    """Create directory (and parents) ensuring newly created parents & .port_session trees are 0700."""
    missing: list[Path] = []
    cur = path
    while not cur.exists() and cur.parent != cur:
        missing.append(cur)
        cur = cur.parent

    path.mkdir(parents=True, exist_ok=True)
    for d in reversed(missing):
        os.chmod(d, 0o700)

    anc = path
    while anc.parent != anc:
        if (
            ".port_session" in anc.parts
            or ".agentic-venv" in anc.parts
            or anc.name in ("archives", "archived-sources")
        ):
            try:
                os.chmod(anc, 0o700)
            except OSError:
                pass
        else:
            break
        anc = anc.parent

    os.chmod(path, 0o700)
    return path


def get_agentic_venv_home() -> Path:
    """Resolve `$AGENTIC_VENV_HOME` or `~/.agentic-venv` and ensure mode 0700."""
    env_home = os.environ.get("AGENTIC_VENV_HOME", "").strip()
    target = Path(env_home).expanduser() if env_home else (Path.home() / ".agentic-venv")
    return ensure_dir_0700(target)


def atomic_write_0600(path: Path, data: bytes | str) -> str:
    """Write data via 0600 temp file + fsync(fd) + os.replace + fsync(dir), returning hex sha256."""
    raw = data.encode("utf-8") if isinstance(data, str) else data
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name[:64]}.", suffix=".tmp", dir=str(path.parent))
    try:
        os.fchmod(fd, 0o600)
        view = memoryview(raw)
        written = 0
        while written < len(view):
            written += os.write(fd, view[written:])
        os.fsync(fd)
    except BaseException:
        os.close(fd)
        if os.path.lexists(tmp_name):
            os.unlink(tmp_name)
        raise
    else:
        os.close(fd)

    os.replace(tmp_name, path)
    os.chmod(path, 0o600)
    try:
        dir_fd = os.open(str(path.parent), os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except OSError:
        pass

    return hashlib.sha256(raw).hexdigest()


def sqlite_ro_backup(db_path: Path) -> sqlite3.Connection:
    """Snapshot a SQLite database into :memory: via mode=ro URI without locking live WAL writers."""
    abs_db = os.path.abspath(os.fspath(db_path))
    quoted = urllib.parse.quote(abs_db, safe="/:")
    uri = f"file:{quoted}?mode=ro"
    src_conn = sqlite3.connect(uri, uri=True, timeout=5.0)
    mem_conn = sqlite3.connect(":memory:")
    try:
        src_conn.backup(mem_conn)
    finally:
        src_conn.close()
    return mem_conn
