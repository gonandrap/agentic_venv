"""Git state inspection, worktree conflict matrix, and lossless Steps 0-7 dirty worktree cloner (ARCH-01 §4.2, SPEC-01 §§3-4)."""

from __future__ import annotations

import fnmatch
import hashlib
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path, PurePosixPath
from typing import Any, Literal

from agentic_venv.models import (
    DiagnosticWarning,
    ExitCode,
    GitWorktreeState,
    LivenessReport,
    PortIds,
    PortOptions,
    PortSessionError,
    RollbackJournalV2,
)
from agentic_venv.utils.paths import (
    atomic_write_0600,
    canonical_path,
    ensure_dir_0700,
    git_exclude_remove,
    git_exclude_upsert,
    resolve_git_roots,
)

EMPTY_TREE_SHA = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"

_SEQUENCER_PROBES: tuple[tuple[str, str], ...] = (
    ("MERGE_HEAD", "merge"),
    ("rebase-merge", "rebase"),
    ("rebase-apply", "rebase"),
    ("CHERRY_PICK_HEAD", "cherry-pick"),
    ("REVERT_HEAD", "revert"),
    ("BISECT_LOG", "bisect"),
)

_HARD_DENYLIST_DIRS: frozenset[str] = frozenset(
    {
        "node_modules",
        ".venv",
        "venv",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        "target",
        "dist",
        "build",
        ".next",
        ".turbo",
        ".gradle",
        "vendor",
        ".worktrees",
        ".port_session",
        ".git",
    }
)

_SHALLOW_SKIP_DIRS: frozenset[str] = frozenset(
    {
        "node_modules",
        ".venv",
        "venv",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        "target",
        "dist",
        "build",
        ".next",
        ".turbo",
    }
)

_DEFAULT_IGNORED_BASENAMES: frozenset[str] = frozenset(
    {
        "CLAUDE.local.md",
        "AGENTS.override.md",
        ".npmrc",
        ".pypirc",
        ".tool-versions",
        ".mise.local.toml",
        "docker-compose.override.yml",
    }
)

_DEFAULT_IGNORED_SUFFIXES: tuple[str, ...] = (
    ".claude/settings.local.json",
    ".codex/config.toml",
)


def _git_env() -> dict[str, str]:
    env = os.environ.copy()
    env["GIT_CONFIG_GLOBAL"] = "/dev/null"
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env.setdefault("GIT_AUTHOR_NAME", "ps")
    env.setdefault("GIT_AUTHOR_EMAIL", "ps@local")
    env.setdefault("GIT_COMMITTER_NAME", "ps")
    env.setdefault("GIT_COMMITTER_EMAIL", "ps@local")
    return env


def _run_git(
    cwd: str | Path,
    *args: str,
    check: bool = False,
    text: bool = True,
) -> subprocess.CompletedProcess[Any]:
    return subprocess.run(
        ["git", "-C", os.fspath(cwd), *args],
        env=_git_env(),
        capture_output=True,
        text=text,
        check=check,
    )


def _is_agy_ephemeral_path(real_path: str) -> bool:
    norm = real_path.replace("\\", "/")
    home_agy_wt = canonical_path(Path.home() / ".gemini" / "antigravity-cli" / "worktrees").replace("\\", "/")
    if norm == home_agy_wt or norm.startswith(home_agy_wt + "/"):
        return True
    if "/.gemini/antigravity-cli/worktrees/" in norm or norm.endswith("/.gemini/antigravity-cli/worktrees"):
        return True
    parts = [p for p in norm.split("/") if p]
    for idx, seg in enumerate(parts):
        if seg == "brain" and idx + 3 < len(parts):
            if parts[idx + 2] == ".system_generated" and parts[idx + 3] == "worktrees":
                return True
    return False


def _is_internal_port_relpath(rel: str) -> bool:
    clean = rel.strip("/").replace("\\", "/")
    if not clean:
        return False
    parts = clean.split("/")
    return ".worktrees" in parts or ".port_session" in parts


def _parse_submodule_statuses(wt_root: str) -> dict[str, str]:
    gitmodules = Path(wt_root) / ".gitmodules"
    if not gitmodules.is_file():
        return {}
    proc = _run_git(wt_root, "submodule", "status")
    if proc.returncode != 0:
        return {}
    statuses: dict[str, str] = {}
    for line in proc.stdout.splitlines():
        if len(line) < 3:
            continue
        prefix = line[0]
        rest = line[1:].strip()
        if not rest:
            continue
        parts = rest.split(" ", 1)
        if len(parts) < 2:
            continue
        rem = parts[1].strip()
        # Strip optional trailing " (describe)" suffix if path exists without it
        sm_path = rem
        if " (" in rem and rem.endswith(")"):
            cand = rem.rsplit(" (", 1)[0]
            if (Path(wt_root) / cand).exists() or not (Path(wt_root) / rem).exists():
                sm_path = cand
        statuses[sm_path] = prefix
    return statuses


def detect_active_sequencer(wt_root: str) -> str | None:
    """Return active Git sequencer/unmerged state name if present, else None (SPEC-01 §4.1 Case 1)."""
    real_wt = canonical_path(wt_root)
    if not os.path.isdir(real_wt):
        return None

    git_path_args: list[str] = ["rev-parse", "--path-format=absolute"]
    for probe_name, _ in _SEQUENCER_PROBES:
        git_path_args.extend(["--git-path", probe_name])

    proc = _run_git(real_wt, *git_path_args)
    if proc.returncode != 0:
        return None

    resolved_lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
    for idx, (_, op_label) in enumerate(_SEQUENCER_PROBES):
        if idx < len(resolved_lines) and os.path.exists(resolved_lines[idx]):
            return op_label

    unmerged_proc = _run_git(real_wt, "ls-files", "-u")
    if unmerged_proc.returncode == 0 and unmerged_proc.stdout.strip():
        return "unmerged-index"

    for sm_status in _parse_submodule_statuses(real_wt).values():
        if sm_status == "U":
            return "submodule-conflict"

    return None


def _iter_porcelain_v2_records(raw_bytes: bytes) -> list[tuple[bytes, list[str]]]:
    """Parse `git status --porcelain=v2 -z` output preserving NUL-paired rename records."""
    tokens = raw_bytes.split(b"\0")
    out: list[tuple[bytes, list[str]]] = []
    idx = 0
    n = len(tokens)
    while idx < n:
        tok = tokens[idx]
        if not tok:
            idx += 1
            continue
        if tok.startswith(b"2 "):
            # Format: 2 <XY> <sub> <mH> <mI> <mW> <hH> <hI> <X><score> <path>\0<origPath>\0
            new_path_b = tok.split(b" ", 9)[9] if tok.count(b" ") >= 9 else b""
            orig_path_b = tokens[idx + 1] if idx + 1 < n else b""
            full_rec = tok + b"\0" + orig_path_b + b"\0"
            paths = [
                p.decode("utf-8", "surrogateescape")
                for p in (new_path_b, orig_path_b)
                if p
            ]
            out.append((full_rec, paths))
            idx += 2
            continue

        if tok.startswith(b"1 "):
            path_b = tok.split(b" ", 8)[8] if tok.count(b" ") >= 8 else b""
            paths = [path_b.decode("utf-8", "surrogateescape")] if path_b else []
            out.append((tok + b"\0", paths))
        elif tok.startswith(b"u "):
            path_b = tok.split(b" ", 10)[10] if tok.count(b" ") >= 10 else b""
            paths = [path_b.decode("utf-8", "surrogateescape")] if path_b else []
            out.append((tok + b"\0", paths))
        elif tok.startswith(b"? ") or tok.startswith(b"! "):
            path_b = tok[2:]
            paths = [path_b.decode("utf-8", "surrogateescape")] if path_b else []
            out.append((tok + b"\0", paths))
        else:
            out.append((tok + b"\0", []))
        idx += 1
    return out


def inspect_git_state(cwd: str) -> GitWorktreeState:
    """Inspect repository roots, HEAD/branch/orphan state, sequencer, and dirty files."""
    real_cwd = canonical_path(cwd)
    roots = resolve_git_roots(real_cwd)
    is_ephemeral = _is_agy_ephemeral_path(real_cwd) or _is_agy_ephemeral_path(roots.worktree_root)

    if not roots.is_git:
        return GitWorktreeState(
            roots=roots,
            is_agy_ephemeral_worktree=is_ephemeral,
        )

    wt = roots.worktree_root
    head_proc = _run_git(wt, "rev-parse", "--verify", "--quiet", "HEAD^{commit}")
    head_sha = head_proc.stdout.strip() if head_proc.returncode == 0 and head_proc.stdout.strip() else None
    is_unborn = head_sha is None

    br_proc = _run_git(wt, "symbolic-ref", "--quiet", "--short", "HEAD")
    branch = br_proc.stdout.strip() if br_proc.returncode == 0 and br_proc.stdout.strip() else None

    active_seq = detect_active_sequencer(wt)

    staged: list[str] = []
    unstaged: list[str] = []
    untracked: list[str] = []

    st_proc = _run_git(wt, "status", "--porcelain=v2", "-z", text=False)
    if st_proc.returncode == 0:
        for raw_rec, rec_paths in _iter_porcelain_v2_records(st_proc.stdout):
            if not rec_paths or any(_is_internal_port_relpath(p) for p in rec_paths):
                continue
            primary_path = rec_paths[0]
            if raw_rec.startswith((b"1 ", b"2 ")):
                xy = raw_rec[2:4].decode("ascii", errors="replace")
                if len(xy) == 2:
                    if xy[0] != ".":
                        staged.append(primary_path)
                    if xy[1] != ".":
                        unstaged.append(primary_path)
            elif raw_rec.startswith(b"u "):
                staged.append(primary_path)
                unstaged.append(primary_path)
            elif raw_rec.startswith(b"? "):
                untracked.append(primary_path)

    submodules = _parse_submodule_statuses(wt)

    return GitWorktreeState(
        roots=roots,
        head_sha=head_sha,
        branch=branch,
        is_unborn=is_unborn,
        active_sequencer=active_seq,
        is_agy_ephemeral_worktree=is_ephemeral,
        staged_files=staged,
        unstaged_files=unstaged,
        untracked_files=untracked,
        submodule_statuses=submodules,
    )


def resolve_worktree_plan(
    opts: PortOptions,
    git_state: GitWorktreeState,
    liveness: LivenessReport,
    ids: PortIds,
) -> tuple[Literal["in-place", "new"], str, str, list[DiagnosticWarning]]:
    """Resolve worktree mode, target worktree root, subdirectory-preserved target CWD, and warnings."""
    warnings: list[DiagnosticWarning] = []
    is_active = liveness.status != "IDLE"

    # 1. Active session & --allow-active hard clamps (SPEC-01 §1.3)
    if (is_active or opts.allow_active) and opts.on_source in ("archive", "delete"):
        raise PortSessionError(
            "ERR_ACTIVE_DISPOSITION_FORBIDDEN",
            f"Cannot combine active session / --allow-active with --on-source {opts.on_source}; only --on-source keep is safe.",
            ExitCode.PREFLIGHT_BLOCKED,
        )
    if (is_active or opts.allow_active) and opts.worktree_mode == "in-place":
        raise PortSessionError(
            "ERR_ACTIVE_INPLACE_FORBIDDEN",
            "Cannot run --worktree in-place while source session is active or --allow-active is set.",
            ExitCode.PREFLIGHT_BLOCKED,
        )
    if is_active and not opts.allow_active:
        sig_detail = ", ".join(liveness.signals) if liveness.signals else liveness.status
        raise PortSessionError(
            "ERR_SOURCE_SESSION_ACTIVE",
            f"Source session is active ({sig_detail}). Exit or finish the session, or pass --allow-active to snapshot into an isolated worktree.",
            ExitCode.PREFLIGHT_BLOCKED,
        )

    # 2. Ephemeral Antigravity source worktree hazard (SPEC-01 §3.1)
    if git_state.is_agy_ephemeral_worktree and opts.on_source in ("archive", "delete"):
        if opts.worktree_mode == "in-place":
            raise PortSessionError(
                "ERR_EPHEMERAL_SOURCE_WORKTREE_DELETED",
                "Cannot use --worktree in-place inside an ephemeral Antigravity worktree when --on-source archive/delete will delete it.",
                ExitCode.PREFLIGHT_BLOCKED,
            )
        mode: Literal["in-place", "new"] = "new"
    elif opts.worktree_mode == "new":
        mode = "new"
    elif opts.worktree_mode == "in-place":
        if opts.on_source == "keep":
            if not opts.force_inplace_with_keep:
                raise PortSessionError(
                    "ERR_SHARED_WORKTREE_CONFIRM_REQUIRED",
                    "Using --worktree in-place with --on-source keep risks clobbering edits; pass --force-inplace-with-keep to confirm.",
                    ExitCode.PREFLIGHT_BLOCKED,
                )
            warnings.append(
                DiagnosticWarning(
                    code="WARN_SHARED_WORKTREE_CONFLICT_RISK",
                    severity="warning",
                    message="Source session kept while sharing the same working tree (--worktree in-place).",
                )
            )
        mode = "in-place"
    else:
        # opts.worktree_mode == "auto"
        if is_active or opts.allow_active or opts.on_source == "keep" or opts.evacuate_vendor_worktree:
            mode = "new"
        else:
            mode = "in-place"

    # 3. Git sequencer block on `new` worktree (SPEC-01 §4.1 Case 1)
    if mode == "new" and git_state.roots.is_git:
        active_seq = git_state.active_sequencer or detect_active_sequencer(git_state.roots.worktree_root)
        if active_seq:
            raise PortSessionError(
                "ERR_GIT_SEQUENCER_IN_PROGRESS",
                f"Cannot clone into a new worktree while Git '{active_seq}' is in progress. Complete/abort it or use --worktree in-place --on-source archive.",
                ExitCode.PREFLIGHT_BLOCKED,
            )

    real_source_cwd = canonical_path(opts.cwd_realpath)
    source_wt_root = git_state.roots.worktree_root

    if mode == "in-place":
        if not git_state.roots.is_git:
            warnings.append(
                DiagnosticWarning(
                    code="WARN_NON_GIT_UNTRACKED_ARTIFACTS",
                    severity="warning",
                    message="In-place port in a non-git directory cannot exclude .port_session/ via info/exclude.",
                )
            )
        return "in-place", source_wt_root, real_source_cwd, warnings

    # Compute target_wt for mode == "new"
    if opts.worktree_dir:
        target_wt = canonical_path(opts.worktree_dir)
    elif (
        git_state.roots.is_git
        and git_state.roots.case_kind == "standard_or_linked"
        and not git_state.is_agy_ephemeral_worktree
    ):
        target_wt = canonical_path(Path(git_state.roots.main_checkout_root) / ".worktrees" / f"port-{ids.port_id}")
    else:
        src_p = Path(source_wt_root)
        target_wt = canonical_path(src_p.parent / f"{src_p.name}-{ids.port_id}")

    if real_source_cwd == source_wt_root:
        target_cwd = target_wt
    elif real_source_cwd.startswith(source_wt_root + os.sep):
        rel_sub = os.path.relpath(real_source_cwd, source_wt_root)
        target_cwd = canonical_path(os.path.join(target_wt, rel_sub))
    else:
        target_cwd = target_wt

    return "new", target_wt, target_cwd, warnings


def _copy_entry_preserve_symlinks(src_p: Path, dst_p: Path) -> None:
    dst_p.parent.mkdir(parents=True, exist_ok=True)
    if os.path.lexists(dst_p):
        if os.path.isdir(dst_p) and not os.path.islink(dst_p):
            shutil.rmtree(dst_p)
        else:
            os.unlink(dst_p)

    if os.path.islink(src_p):
        os.symlink(os.readlink(src_p), dst_p)
    elif os.path.isdir(src_p):
        shutil.copytree(src_p, dst_p, symlinks=True)
    elif os.path.isfile(src_p):
        shutil.copy2(src_p, dst_p, follow_symlinks=False)


def _load_worktreeinclude_patterns(src_wt: Path) -> list[str]:
    wti = src_wt / ".worktreeinclude"
    if not wti.is_file():
        return []
    patterns: list[str] = []
    try:
        for raw_line in wti.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            patterns.append(line.lstrip("/"))
    except OSError:
        return []
    return patterns


def _is_hard_denylisted(rel_posix: str) -> bool:
    parts = [p for p in rel_posix.split("/") if p]
    if any(seg in _HARD_DENYLIST_DIRS for seg in parts[:-1]) or (parts and parts[0] in _HARD_DENYLIST_DIRS):
        return True
    if rel_posix.startswith(".claude/worktrees/") or "/.claude/worktrees/" in rel_posix:
        return True
    return False


def _matches_worktreeinclude(rel_posix: str, patterns: list[str]) -> bool:
    basename = rel_posix.rsplit("/", 1)[-1]
    rel_path_obj = PurePosixPath(rel_posix)
    for pat in patterns:
        norm_pat = pat.rstrip("/")
        if not norm_pat:
            continue
        if pat.endswith("/"):
            if rel_posix.startswith(norm_pat + "/"):
                return True
        if pat.endswith("/**"):
            prefix = pat[:-3].rstrip("/")
            if not prefix or rel_posix == prefix or rel_posix.startswith(prefix + "/"):
                return True
        if fnmatch.fnmatchcase(rel_posix, norm_pat):
            return True
        if "/" not in norm_pat and fnmatch.fnmatchcase(basename, norm_pat):
            return True
        try:
            if rel_path_obj.match(norm_pat):
                return True
        except ValueError:
            pass
    return False


def _is_allowlisted_ignored_file(
    rel_posix: str,
    opts: PortOptions,
    extra_patterns: list[str],
) -> bool:
    if _is_hard_denylisted(rel_posix):
        return False

    basename = rel_posix.rsplit("/", 1)[-1]
    is_env_file = basename == ".env" or basename.startswith(".env.")
    if is_env_file and opts.skip_env_files:
        return False
    if is_env_file:
        return True
    if basename in _DEFAULT_IGNORED_BASENAMES:
        return True
    for suffix in _DEFAULT_IGNORED_SUFFIXES:
        if rel_posix == suffix or rel_posix.endswith("/" + suffix):
            return True
    if extra_patterns and _matches_worktreeinclude(rel_posix, extra_patterns):
        return True
    return False


def _replay_dirty_state_steps_2_to_6(
    src_wt: str,
    dst_wt: str,
    diff_base: str,
    stage_dir: Path,
    opts: PortOptions,
    warnings: list[DiagnosticWarning],
    copied_ignored_out: list[str],
    rel_prefix: str = "",
    skip_rel_dir: str | None = None,
) -> None:
    """Execute Steps 2-6 of SPEC-01 §3.2 (reusable recursively for initialized submodules)."""
    ensure_dir_0700(stage_dir)

    # Step 2: Staged index state (INDEX != DIFF_BASE) with --no-renames + D unlink + checkout-index -a -f
    staged_proc = _run_git(
        src_wt,
        "diff",
        "--cached",
        "--no-renames",
        "--binary",
        "--no-ext-diff",
        "--no-textconv",
        "--full-index",
        diff_base,
        text=False,
    )
    if staged_proc.returncode != 0:
        raise PortSessionError(
            "ERR_WORKTREE_CLONE_MISMATCH",
            f"Failed reading staged diff from {src_wt}: {staged_proc.stderr.decode('utf-8', 'replace')}",
            ExitCode.AUTO_ROLLED_BACK,
        )

    staged_patch = stage_dir / "staged.patch"
    atomic_write_0600(staged_patch, staged_proc.stdout)
    if staged_proc.stdout:
        ap_staged = _run_git(
            dst_wt,
            "apply",
            "--cached",
            "--binary",
            "--whitespace=nowarn",
            str(staged_patch),
            text=False,
        )
        if ap_staged.returncode != 0:
            raise PortSessionError(
                "ERR_WORKTREE_CLONE_MISMATCH",
                f"Failed applying staged patch in {dst_wt}: {ap_staged.stderr.decode('utf-8', 'replace')}",
                ExitCode.AUTO_ROLLED_BACK,
            )
        # Unlink deleted / renamed-from paths BEFORE checkout-index so case-only renames on APFS never collide
        dst_wt_path = Path(dst_wt)
        del_proc = _run_git(
            src_wt,
            "diff",
            "--cached",
            "--no-renames",
            "--name-only",
            "--diff-filter=D",
            "-z",
            diff_base,
            text=False,
        )
        for rel_b in del_proc.stdout.split(b"\0"):
            if rel_b:
                rel_s = rel_b.decode("utf-8", "surrogateescape")
                victim = dst_wt_path / rel_s
                if os.path.lexists(victim):
                    os.unlink(victim)
                    cur_parent = victim.parent
                    while cur_parent != dst_wt_path and cur_parent.is_dir():
                        try:
                            cur_parent.rmdir()
                        except OSError:
                            break
                        cur_parent = cur_parent.parent
        co_idx = _run_git(dst_wt, "checkout-index", "-a", "-f")
        if co_idx.returncode != 0:
            raise PortSessionError(
                "ERR_WORKTREE_CLONE_MISMATCH",
                f"Failed checkout-index in {dst_wt}: {co_idx.stderr}",
                ExitCode.AUTO_ROLLED_BACK,
            )

    # Step 3: Unstaged tracked diffs (WT != INDEX, ignoring submodules handled in Step 6) + 1 .A intent-to-add
    unstaged_proc = _run_git(
        src_wt,
        "diff",
        "--ignore-submodules=all",
        "--no-renames",
        "--binary",
        "--no-ext-diff",
        "--no-textconv",
        "--full-index",
        text=False,
    )
    if unstaged_proc.returncode != 0:
        raise PortSessionError(
            "ERR_WORKTREE_CLONE_MISMATCH",
            f"Failed reading unstaged diff from {src_wt}: {unstaged_proc.stderr.decode('utf-8', 'replace')}",
            ExitCode.AUTO_ROLLED_BACK,
        )

    unstaged_patch = stage_dir / "unstaged.patch"
    atomic_write_0600(unstaged_patch, unstaged_proc.stdout)
    if unstaged_proc.stdout:
        ap_unstaged = _run_git(
            dst_wt,
            "apply",
            "--binary",
            "--whitespace=nowarn",
            str(unstaged_patch),
            text=False,
        )
        if ap_unstaged.returncode != 0:
            raise PortSessionError(
                "ERR_WORKTREE_CLONE_MISMATCH",
                f"Failed applying unstaged patch in {dst_wt}: {ap_unstaged.stderr.decode('utf-8', 'replace')}",
                ExitCode.AUTO_ROLLED_BACK,
            )

    st_proc = _run_git(src_wt, "status", "--porcelain=v2", "-z", text=False)
    for raw_rec, rec_paths in _iter_porcelain_v2_records(st_proc.stdout):
        if raw_rec.startswith(b"1 .A ") and rec_paths:
            ita_rel = rec_paths[0]
            ita_src = Path(src_wt) / ita_rel
            ita_dst = Path(dst_wt) / ita_rel
            # Ensure 0-byte intent-to-add files exist on disk before `git add -N`
            if os.path.lexists(ita_src) and not os.path.lexists(ita_dst):
                _copy_entry_preserve_symlinks(ita_src, ita_dst)
            _run_git(dst_wt, "add", "-N", "--", ita_rel, check=True)

    # Step 4: Untracked non-ignored files (NUL-safe, symlink-preserving, self-copy filtered)
    others_proc = _run_git(src_wt, "ls-files", "--others", "--exclude-standard", "-z", text=False)
    for rel_b in others_proc.stdout.split(b"\0"):
        if not rel_b:
            continue
        rel_s = rel_b.decode("utf-8", "surrogateescape").rstrip("/")
        rel_posix = rel_s.replace("\\", "/")
        if not rel_s or _is_internal_port_relpath(rel_posix):
            continue
        if skip_rel_dir and (rel_posix == skip_rel_dir or rel_posix.startswith(skip_rel_dir + "/")):
            continue
        src_item = Path(src_wt) / rel_s
        dst_item = Path(dst_wt) / rel_s
        if os.path.lexists(src_item):
            _copy_entry_preserve_symlinks(src_item, dst_item)

    # Step 5: Allowlisted gitignored local configuration files
    if not opts.no_copy_ignored_local:
        extra_pats = _load_worktreeinclude_patterns(Path(src_wt))
        max_bytes = opts.max_ignored_file_mb * 1024 * 1024
        ign_proc = _run_git(src_wt, "ls-files", "--others", "--ignored", "--exclude-standard", "-z", text=False)
        for rel_b in ign_proc.stdout.split(b"\0"):
            if not rel_b:
                continue
            rel_s = rel_b.decode("utf-8", "surrogateescape")
            rel_posix = rel_s.replace("\\", "/")
            if not _is_allowlisted_ignored_file(rel_posix, opts, extra_pats):
                continue
            src_ign = Path(src_wt) / rel_s
            if not os.path.lexists(src_ign):
                continue
            try:
                lst = src_ign.lstat()
            except OSError:
                continue
            if not stat.S_ISLNK(lst.st_mode) and lst.st_size > max_bytes:
                warnings.append(
                    DiagnosticWarning(
                        code="WARN_IGNORED_LARGE_FILE_SKIPPED",
                        severity="warning",
                        message=f"Skipped gitignored file '{rel_prefix}{rel_posix}' ({lst.st_size} B > {opts.max_ignored_file_mb} MiB cap).",
                        item_ref=f"{rel_prefix}{rel_posix}",
                    )
                )
                continue
            _copy_entry_preserve_symlinks(src_ign, Path(dst_wt) / rel_s)
            copied_ignored_out.append(f"{rel_prefix}{rel_posix}")

    # Step 6: Submodule initialization & dirty replay (SPEC-01 §4.1 Case 4b)
    sm_statuses = _parse_submodule_statuses(src_wt)
    for idx_sm, (sm_rel, sm_prefix) in enumerate(sm_statuses.items()):
        if sm_prefix == "U":
            raise PortSessionError(
                "ERR_GIT_SEQUENCER_IN_PROGRESS",
                f"Submodule '{sm_rel}' has unmerged conflict ('U'); resolve before --worktree new.",
                ExitCode.PREFLIGHT_BLOCKED,
            )
        if sm_prefix == "-":
            warnings.append(
                DiagnosticWarning(
                    code="INFO_SUBMODULE_UNINITIALIZED_PRESERVED",
                    severity="info",
                    message=f"Preserved uninitialized submodule '{rel_prefix}{sm_rel}'.",
                    item_ref=f"{rel_prefix}{sm_rel}",
                )
            )
            continue

        src_sm = Path(src_wt) / sm_rel
        dst_sm = Path(dst_wt) / sm_rel
        if not src_sm.is_dir():
            continue

        upd_proc = subprocess.run(
            [
                "git",
                "-C",
                dst_wt,
                "-c",
                "protocol.file.allow=always",
                "submodule",
                "update",
                "--init",
                "--checkout",
                "--reference",
                str(src_sm),
                "--",
                sm_rel,
            ],
            env=_git_env(),
            capture_output=True,
            text=True,
            check=False,
        )
        if upd_proc.returncode != 0:
            raise PortSessionError(
                "ERR_WORKTREE_CLONE_MISMATCH",
                f"Failed initializing submodule '{sm_rel}': {upd_proc.stderr}",
                ExitCode.AUTO_ROLLED_BACK,
            )

        sm_head_proc = _run_git(src_sm, "rev-parse", "--verify", "--quiet", "HEAD^{commit}")
        sm_head = sm_head_proc.stdout.strip() if sm_head_proc.returncode == 0 else ""
        sm_br_proc = _run_git(src_sm, "symbolic-ref", "--quiet", "--short", "HEAD")
        sm_branch = sm_br_proc.stdout.strip() if sm_br_proc.returncode == 0 else ""

        if sm_head:
            # Ensure local-only submodule commits in src_sm exist in dst_sm before checkout
            has_commit = _run_git(dst_sm, "cat-file", "-e", f"{sm_head}^{{commit}}")
            if has_commit.returncode != 0:
                subprocess.run(
                    ["git", "-C", str(dst_sm), "-c", "protocol.file.allow=always", "fetch", str(src_sm), sm_head],
                    env=_git_env(),
                    capture_output=True,
                    check=False,
                )
            if sm_branch:
                _run_git(dst_sm, "checkout", "-f", "-B", sm_branch, sm_head, check=True)
            else:
                _run_git(dst_sm, "checkout", "-f", "--detach", sm_head, check=True)
            sm_diff_base = "HEAD"
        else:
            sm_diff_base = EMPTY_TREE_SHA

        sub_stage = stage_dir / f"sub_{idx_sm}"
        _replay_dirty_state_steps_2_to_6(
            str(src_sm),
            str(dst_sm),
            sm_diff_base,
            sub_stage,
            opts,
            warnings,
            copied_ignored_out,
            rel_prefix=f"{rel_prefix}{sm_rel}/",
        )
        warnings.append(
            DiagnosticWarning(
                code="WARN_SUBMODULE_SYNCED",
                severity="warning",
                message=f"Synchronized initialized submodule '{rel_prefix}{sm_rel}' into target worktree.",
                item_ref=f"{rel_prefix}{sm_rel}",
            )
        )


def _append_porcelain_canonical_bytes(wt_root: str, hasher: Any, prefix: str = "") -> None:
    st_proc = _run_git(wt_root, "status", "--porcelain=v2", "-z", text=False)
    if st_proc.returncode != 0:
        raise PortSessionError(
            "ERR_WORKTREE_CLONE_MISMATCH",
            f"git status --porcelain=v2 failed in {wt_root}: {st_proc.stderr.decode('utf-8', 'replace')}",
            ExitCode.AUTO_ROLLED_BACK,
        )

    hasher.update(f"WT:{prefix}\0".encode("utf-8"))
    for raw_rec, rec_paths in _iter_porcelain_v2_records(st_proc.stdout):
        if rec_paths and any(_is_internal_port_relpath(p) for p in rec_paths):
            continue
        hasher.update(raw_rec)

    sm_statuses = _parse_submodule_statuses(wt_root)
    for sm_rel in sorted(sm_statuses):
        sm_prefix = sm_statuses[sm_rel]
        hasher.update(f"SM_STATUS:{prefix}{sm_rel}={sm_prefix}\0".encode("utf-8"))
        if sm_prefix in (" ", "+"):
            sm_dir = Path(wt_root) / sm_rel
            if sm_dir.is_dir():
                sm_head_p = _run_git(sm_dir, "rev-parse", "--verify", "--quiet", "HEAD^{commit}")
                sm_sha = sm_head_p.stdout.strip() if sm_head_p.returncode == 0 else "UNBORN"
                hasher.update(f"SM_HEAD:{prefix}{sm_rel}={sm_sha}\0".encode("utf-8"))
                _append_porcelain_canonical_bytes(str(sm_dir), hasher, prefix=f"{prefix}{sm_rel}/")


def compute_porcelain_v2_digest(wt_root: str) -> str:
    """Compute SHA-256 of filtered `git status --porcelain=v2 -z` (including initialized submodules)."""
    real_wt = canonical_path(wt_root)
    hasher = hashlib.sha256()
    _append_porcelain_canonical_bytes(real_wt, hasher)
    return hasher.hexdigest()


def _cleanup_failed_worktree(src_wt: str, dst_wt: str, created_branch: str | None) -> None:
    if os.path.lexists(dst_wt):
        _run_git(src_wt, "worktree", "remove", "--force", "--force", dst_wt)
        if os.path.lexists(dst_wt):
            shutil.rmtree(dst_wt, ignore_errors=True)
            _run_git(src_wt, "worktree", "prune")
    if created_branch:
        _run_git(src_wt, "branch", "-D", created_branch)


def _select_target_branch(src_wt: str, port_id: str, src_branch: str) -> str:
    # Avoid D/F ref collision if a flat branch literally named `refs/heads/port` exists
    flat_port = _run_git(src_wt, "show-ref", "--verify", "--quiet", "refs/heads/port")
    if flat_port.returncode == 0:
        return f"port-{port_id}/{src_branch}"
    return f"port/{port_id}/{src_branch}"


def clone_dirty_worktree(
    src_wt: str,
    dst_wt: str,
    ids: PortIds,
    stage_dir: Path,
    opts: PortOptions,
) -> tuple[str | None, str, list[str], list[DiagnosticWarning]]:
    """Execute lossless Steps 0-7 dirty-worktree clone (SPEC-01 §3.2)."""
    real_src = canonical_path(src_wt)
    if os.path.lexists(dst_wt):
        raise PortSessionError(
            "ERR_TARGET_DIR_EXISTS",
            f"Target directory already exists: {dst_wt}",
            ExitCode.PREFLIGHT_BLOCKED,
        )

    seq = detect_active_sequencer(real_src)
    if seq:
        raise PortSessionError(
            "ERR_GIT_SEQUENCER_IN_PROGRESS",
            f"Cannot clone worktree while Git '{seq}' is in progress.",
            ExitCode.PREFLIGHT_BLOCKED,
        )

    warnings: list[DiagnosticWarning] = []
    copied_ignored: list[str] = []

    # Step 0: Upsert fenced exclude for /.worktrees/, /.port_session/, and any in-repo custom dst_wt BEFORE worktree add
    real_dst_pre = canonical_path(dst_wt)
    exclude_entries = ["/.worktrees/", "/.port_session/"]
    real_cwd = canonical_path(opts.cwd_realpath)
    if real_cwd != real_src and real_cwd.startswith(real_src + os.sep):
        rel_sub = os.path.relpath(real_cwd, real_src).replace("\\", "/")
        exclude_entries.append(f"/{rel_sub}/.port_session/")

    skip_rel_dir: str | None = None
    if real_dst_pre != real_src and real_dst_pre.startswith(real_src + os.sep):
        skip_rel_dir = os.path.relpath(real_dst_pre, real_src).replace("\\", "/")
        exclude_entries.append(f"/{skip_rel_dir}/")

    src_roots = resolve_git_roots(real_src)
    if (
        src_roots.main_checkout_root != real_src
        and real_dst_pre != src_roots.main_checkout_root
        and real_dst_pre.startswith(src_roots.main_checkout_root + os.sep)
    ):
        rel_in_main = os.path.relpath(real_dst_pre, src_roots.main_checkout_root).replace("\\", "/")
        exclude_entries.append(f"/{rel_in_main}/")

    excl_path = git_exclude_upsert(real_src, ids.port_id, exclude_entries)

    # Step 1: Create target worktree at exact HEAD (normal, detached, or unborn/orphan branch)
    Path(dst_wt).parent.mkdir(parents=True, exist_ok=True)
    real_dst = canonical_path(dst_wt)

    br_proc = _run_git(real_src, "symbolic-ref", "--quiet", "--short", "HEAD")
    src_branch = br_proc.stdout.strip() if br_proc.returncode == 0 and br_proc.stdout.strip() else ""

    head_proc = _run_git(real_src, "rev-parse", "--verify", "--quiet", "HEAD^{commit}")
    src_head = head_proc.stdout.strip() if head_proc.returncode == 0 and head_proc.stdout.strip() else ""

    created_branch: str | None = None
    try:
        if src_head:
            diff_base = "HEAD"
            if opts.target_branch:
                created_branch = opts.target_branch
            elif src_branch:
                created_branch = _select_target_branch(real_src, ids.port_id, src_branch)

            if created_branch is not None:
                wt_add = _run_git(real_src, "worktree", "add", "--no-checkout", "-b", created_branch, real_dst, src_head)
                if wt_add.returncode != 0:
                    raise PortSessionError(
                        "ERR_WORKTREE_CLONE_MISMATCH",
                        f"git worktree add failed: {wt_add.stderr}",
                        ExitCode.AUTO_ROLLED_BACK,
                    )
                _run_git(real_dst, "checkout", "-f", check=True)
            else:
                wt_add = _run_git(real_src, "worktree", "add", "--detach", real_dst, src_head)
                if wt_add.returncode != 0:
                    raise PortSessionError(
                        "ERR_WORKTREE_CLONE_MISMATCH",
                        f"git worktree add --detach failed: {wt_add.stderr}",
                        ExitCode.AUTO_ROLLED_BACK,
                    )
                warnings.append(
                    DiagnosticWarning(
                        code="INFO_DETACHED_HEAD_PORTED",
                        severity="info",
                        message=f"Cloned detached HEAD ({src_head[:12]}) into new worktree.",
                    )
                )
        else:
            # Unborn / Orphan branch (0 commits)
            diff_base = EMPTY_TREE_SHA
            created_branch = opts.target_branch or _select_target_branch(real_src, ids.port_id, src_branch or "main")
            help_proc = _run_git(real_src, "worktree", "add", "-h")
            help_txt = (help_proc.stdout or "") + (help_proc.stderr or "")
            if "--orphan" in help_txt:
                wt_add = _run_git(real_src, "worktree", "add", "--orphan", "-b", created_branch, real_dst)
                if wt_add.returncode != 0:
                    raise PortSessionError(
                        "ERR_WORKTREE_CLONE_MISMATCH",
                        f"git worktree add --orphan failed: {wt_add.stderr}",
                        ExitCode.AUTO_ROLLED_BACK,
                    )
            else:
                seed_proc = _run_git(real_src, "commit-tree", EMPTY_TREE_SHA, "-m", "port-session-orphan-seed")
                if seed_proc.returncode != 0:
                    raise PortSessionError(
                        "ERR_WORKTREE_CLONE_MISMATCH",
                        f"git commit-tree failed on orphan repo: {seed_proc.stderr}",
                        ExitCode.AUTO_ROLLED_BACK,
                    )
                seed_sha = seed_proc.stdout.strip()
                _run_git(real_src, "worktree", "add", "--detach", real_dst, seed_sha, check=True)
                _run_git(real_dst, "symbolic-ref", "HEAD", f"refs/heads/{created_branch}", check=True)
                _run_git(real_dst, "read-tree", "--empty", check=True)

            warnings.append(
                DiagnosticWarning(
                    code="INFO_ORPHAN_BRANCH_CLONED",
                    severity="info",
                    message=f"Cloned unborn/orphan branch into '{created_branch}'.",
                )
            )

        real_dst = canonical_path(real_dst)

        # Steps 2-6: Staged, Unstaged + Intent-to-add, Untracked, Allowlisted Ignored, & Submodules
        _replay_dirty_state_steps_2_to_6(
            real_src,
            real_dst,
            diff_base,
            stage_dir,
            opts,
            warnings,
            copied_ignored,
            skip_rel_dir=skip_rel_dir,
        )

        # Step 7: Post-clone porcelain=v2 equivalence verification
        src_digest = compute_porcelain_v2_digest(real_src)
        dst_digest = compute_porcelain_v2_digest(real_dst)
        if src_digest != dst_digest:
            raise PortSessionError(
                "ERR_WORKTREE_CLONE_MISMATCH",
                f"Post-clone git status --porcelain=v2 mismatch between {real_src} ({src_digest[:12]}) and {real_dst} ({dst_digest[:12]}).",
                ExitCode.AUTO_ROLLED_BACK,
            )
    except BaseException:
        _cleanup_failed_worktree(real_src, real_dst, created_branch)
        if excl_path:
            git_exclude_remove(excl_path, ids.port_id)
        parent_wt = Path(dst_wt).parent
        if parent_wt.name == ".worktrees" and parent_wt.is_dir():
            try:
                parent_wt.rmdir()
            except OSError:
                pass
        raise

    return created_branch, dst_digest, copied_ignored, warnings


def _fallback_copy_item(src_item: Path, dst_item: Path) -> None:
    if os.path.islink(src_item):
        os.symlink(os.readlink(src_item), dst_item)
    elif src_item.is_dir():
        shutil.copytree(src_item, dst_item, symlinks=True)
    else:
        shutil.copy2(src_item, dst_item, follow_symlinks=False)


def clone_plain_dir_cow(src_dir: str, dst_dir: str, shallow: bool = False) -> DiagnosticWarning:
    """Clone a non-git plain directory via APFS/reflink CoW with automatic Python fallback (SPEC-01 §4.1 Case 6)."""
    real_src = Path(canonical_path(src_dir))
    dst_p = Path(dst_dir)
    if os.path.lexists(dst_p):
        raise PortSessionError(
            "ERR_TARGET_DIR_EXISTS",
            f"Target directory already exists: {dst_p}",
            ExitCode.PREFLIGHT_BLOCKED,
        )

    dst_p.mkdir(parents=True, exist_ok=False)

    for item in sorted(real_src.iterdir(), key=lambda p: p.name):
        if item.name in (".port_session", ".worktrees"):
            continue
        if shallow and item.name in _SHALLOW_SKIP_DIRS:
            continue

        dst_item = dst_p / item.name
        if os.path.islink(item):
            os.symlink(os.readlink(item), dst_item)
            continue

        cow_ok = False
        if sys.platform == "darwin":
            proc = subprocess.run(
                ["cp", "-cpRP", str(item), str(dst_item)],
                capture_output=True,
                check=False,
            )
            cow_ok = proc.returncode == 0
        elif sys.platform.startswith("linux"):
            proc = subprocess.run(
                ["cp", "--reflink=auto", "-a", str(item), str(dst_item)],
                capture_output=True,
                check=False,
            )
            cow_ok = proc.returncode == 0

        if not cow_ok:
            if os.path.lexists(dst_item):
                if os.path.isdir(dst_item) and not os.path.islink(dst_item):
                    shutil.rmtree(dst_item, ignore_errors=True)
                else:
                    os.unlink(dst_item)
            _fallback_copy_item(item, dst_item)

    return DiagnosticWarning(
        code="INFO_PLAIN_DIR_COW_CLONED",
        severity="info",
        message=f"Cloned non-git workspace into {canonical_path(dst_p)}.",
    )


def teardown_worktree_on_rollback(journal: RollbackJournalV2, force: bool = False) -> None:
    """Verify untouched porcelain=v2 digest (unless force) and tear down created worktree & branch."""
    wt_info = journal.git_worktree
    if wt_info.mode != "new" or not wt_info.created_worktree_path:
        return

    wt_path = Path(wt_info.created_worktree_path)
    if os.path.lexists(wt_path):
        if wt_info.is_git:
            if not force and wt_info.post_clone_porcelain_sha256:
                cur_digest = compute_porcelain_v2_digest(str(wt_path))
                if cur_digest != wt_info.post_clone_porcelain_sha256:
                    raise PortSessionError(
                        "ERR_ROLLBACK_WORKTREE_DIRTY",
                        f"Worktree '{wt_path}' has uncommitted modifications since port; pass --force to discard and remove.",
                        ExitCode.PREFLIGHT_BLOCKED,
                    )

            main_repo = wt_info.main_checkout_root
            if main_repo and os.path.isdir(main_repo):
                _run_git(main_repo, "worktree", "remove", "--force", "--force", str(wt_path))
                if os.path.lexists(wt_path):
                    shutil.rmtree(wt_path, ignore_errors=True)
                    _run_git(main_repo, "worktree", "prune")
            else:
                shutil.rmtree(wt_path, ignore_errors=True)
        else:
            shutil.rmtree(wt_path, ignore_errors=True)

        # Clean empty `.worktrees` directory if we created it inside main_checkout_root
        parent_dir = wt_path.parent
        if parent_dir.name == ".worktrees" and parent_dir.is_dir():
            try:
                parent_dir.rmdir()
            except OSError:
                pass

    if wt_info.is_git and wt_info.created_branch and wt_info.main_checkout_root:
        if os.path.isdir(wt_info.main_checkout_root):
            _run_git(wt_info.main_checkout_root, "branch", "-D", wt_info.created_branch)
