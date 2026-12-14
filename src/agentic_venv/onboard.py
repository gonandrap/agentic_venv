"""Interactive/non-interactive `.avenv` onboarding (`import`/`switch`) and return-to-origin `apply`/`rollback`."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timezone
import getpass
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import stat
import subprocess
import sys
import tempfile
from typing import Any, Literal

from agentic_venv.archive import LoadedAvenv, read_avenv_archive
from agentic_venv.git_ops import (
    _ENV_LINE_RE,
    _HARD_DENYLIST_DIRS,
    _git_env,
    _is_dotenv_filename,
    _run_git,
    _split_dotenv_rhs,
    pack_git_content,
    scrub_dotenv_to_template,
    unpack_git_content,
)
from agentic_venv.models import (
    AgenticVenvError,
    EnvironmentBundle,
    ExitCode,
    InactiveItemRecord,
    LineageHop,
    MemoryItem,
    PortIds,
    SessionIR,
    SnapshotMode,
    VendorId,
    VenvMetadata,
)
from agentic_venv.selectors import (
    ALL_PARTS,
    CONTENT_PARTS,
    HARNESS_PARTS,
    filter_environment_bundle,
    filter_session_ir,
    parse_part_tokens,
)
from agentic_venv.utils.paths import (
    atomic_write_0600,
    canonical_path,
    ensure_dir_0700,
    generate_uuid4,
    generate_uuid7,
    resolve_git_roots,
)
from agentic_venv.venv_store import (
    VenvStore,
    _SAFE_VENV_NAME_RE,
    _compile_venv_runtime,
    _isolated_vendor_env,
    _list_skill_dir_names,
    _load_embedded_files,
    _persist_embedded_files,
    _synthesize_isolated_session,
    detect_host_globals,
    evaluate_target_compatibility,
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _sha256_str(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _find_first_missing_ancestor(target: Path) -> Path | None:
    """Return the highest non-existent directory path that creating `target` will materialize."""
    abs_p = Path(os.path.abspath(os.fspath(target)))
    missing: Path | None = None
    cur = abs_p
    while not cur.exists() and cur.parent != cur:
        missing = cur
        cur = cur.parent
    return missing


def _filter_embedded_by_parts(embedded: dict[str, bytes], parts: set[str]) -> dict[str, bytes]:
    out: dict[str, bytes] = {}
    for rel_k, payload in sorted(embedded.items()):
        top = rel_k.split("/", 1)[0]
        if (
            (top == "skills" and "skills" in parts)
            or (top == "plugins" and "plugins" in parts)
            or (top == "hooks" and "hooks" in parts)
            or top not in ("skills", "plugins", "hooks")
        ):
            out[rel_k] = payload
    return out


def _copy_archive_blobs(loaded: LoadedAvenv, venv_dir: Path) -> None:
    blobs_src = loaded.extract_dir / "content" / "blobs"
    if not blobs_src.is_dir():
        return
    blobs_dst = ensure_dir_0700(venv_dir / "ir" / "blobs")
    for bf in sorted(blobs_src.iterdir(), key=lambda p: p.name):
        if bf.is_file() and not os.path.islink(bf):
            atomic_write_0600(blobs_dst / bf.name, bf.read_bytes())


def _iter_workdir_dotenv_relpaths(workdir: Path) -> list[str]:
    if not workdir.is_dir():
        return []
    real_root = Path(canonical_path(workdir))
    rels: list[str] = []
    for cur_r, dnames, fnames in os.walk(real_root, followlinks=False):
        dnames[:] = sorted(d for d in dnames if d not in _HARD_DENYLIST_DIRS)
        for fn in sorted(fnames):
            if not _is_dotenv_filename(fn):
                continue
            fp = Path(cur_r) / fn
            if os.path.islink(fp) or not fp.is_file():
                continue
            rels.append(fp.relative_to(real_root).as_posix())
    return sorted(rels)


def _prompt_missing_binaries(
    loaded: LoadedAvenv,
    install_missing: Literal["ask", "auto", "skip"],
    prompt_fn: Callable[[str], str] | None,
) -> None:
    """Check required host binaries via shutil.which (never auto-executes npm/pip/brew/shell installers)."""
    if install_missing != "ask":
        return
    missing_bins = [b for b in loaded.manifest.required_binaries if shutil.which(b) is None]
    if not missing_bins:
        return
    if prompt_fn is None and not sys.stdin.isatty():
        return
    ask = prompt_fn or input
    ans = ask(
        f"Missing required host binaries on PATH ({', '.join(missing_bins)}). "
        "Install them manually; [c]ontinue / [a]bort: "
    ).strip().lower()
    if ans in ("a", "abort"):
        raise AgenticVenvError(
            "ERR_MISSING_PREREQUISITE",
            f"Aborted import due to missing prerequisite binaries: {', '.join(missing_bins)}",
            ExitCode.PREFLIGHT_BLOCKED,
        )


def _prompt_dotenv_set_me(
    loaded: LoadedAvenv,
    workdir: Path,
    install_missing: Literal["ask", "auto", "skip"],
    getpass_fn: Callable[[str], str] | None,
) -> None:
    """Prompt interactively via getpass_fn for `<SET_ME>` keys in materialized `.env*` files (`0600`)."""
    if install_missing != "ask" or not workdir.is_dir():
        return
    if getpass_fn is None and not sys.stdin.isatty():
        return
    gp = getpass_fn or getpass.getpass

    cand_rels: set[str] = set(_iter_workdir_dotenv_relpaths(workdir))
    if loaded.git_meta is not None:
        cand_rels.update(loaded.git_meta.env_template_files.keys())

    real_wd = Path(canonical_path(workdir))
    for rel_env in sorted(cand_rels):
        clean_rel = rel_env.strip("/")
        if not clean_rel or ".." in PurePosixPath(clean_rel).parts:
            continue
        env_file = (real_wd / clean_rel).resolve()
        if env_file != real_wd and real_wd not in env_file.parents:
            continue
        if not env_file.is_file() or os.path.islink(env_file):
            continue

        raw_txt = env_file.read_text(encoding="utf-8", errors="replace")
        changed = False
        new_lines: list[str] = []
        for line in raw_txt.splitlines(keepends=True):
            nl = "\r\n" if line.endswith("\r\n") else ("\n" if line.endswith("\n") else "")
            stripped_nl = line[: len(line) - len(nl)] if nl else line
            m = _ENV_LINE_RE.match(stripped_nl)
            if not m:
                new_lines.append(line)
                continue
            prefix, key, eq, rhs = m.group(1), m.group(2), m.group(3), m.group(4)
            _, unquoted, trailing = _split_dotenv_rhs(rhs)
            if unquoted == "<SET_ME>":
                entered = gp(f"Enter value for {clean_rel}:{key} (leave blank to keep <SET_ME>): ").rstrip("\r\n")
                if entered:
                    new_lines.append(f"{prefix}{key}{eq}{entered}{trailing}{nl}")
                    changed = True
                else:
                    new_lines.append(line)
            else:
                new_lines.append(line)

        if changed:
            atomic_write_0600(env_file, "".join(new_lines))
        else:
            os.chmod(env_file, 0o600)


def _resolve_unmapped_capabilities(
    bundle: EnvironmentBundle,
    to_vendor: VendorId,
    prior_inactive: list[InactiveItemRecord],
    on_unmapped: Literal["ask", "skip", "fail"],
    prompt_fn: Callable[[str], str] | None,
) -> None:
    _, candidate_inactive = evaluate_target_compatibility(bundle, to_vendor, prior_inactive=prior_inactive)
    if not candidate_inactive:
        return

    if on_unmapped == "fail":
        summary = ", ".join(f"{i.category}:{i.logical_name}" for i in candidate_inactive)
        raise AgenticVenvError(
            "ERR_UNMAPPED_CAPABILITY",
            f"Target vendor '{to_vendor}' cannot materialize {len(candidate_inactive)} item(s): {summary}",
            ExitCode.PREFLIGHT_BLOCKED,
        )

    if on_unmapped == "ask":
        if prompt_fn is None and not sys.stdin.isatty():
            return
        ask = prompt_fn or input
        for item in candidate_inactive:
            ans = ask(
                f"Unmappable {item.category} '{item.logical_name}' on '{to_vendor}' "
                f"({item.reason}). [s]kip / [f]allback / [a]bort: "
            ).strip().lower()
            if ans in ("a", "abort"):
                raise AgenticVenvError(
                    "ERR_UNMAPPED_CAPABILITY",
                    f"Aborted import due to unmappable {item.category} '{item.logical_name}' on '{to_vendor}'.",
                    ExitCode.PREFLIGHT_BLOCKED,
                )


def import_avenv(
    store: VenvStore,
    avenv_path: Path,
    name: str,
    to_vendor: VendorId,
    workdir: str | None = None,
    clone_into: str | None = None,
    new_worktree: str | bool = False,
    prefix: Path | None = None,
    mode: Literal["auto", "both", "harness", "content"] = "auto",
    include_parts: set[str] | None = None,
    on_unmapped: Literal["ask", "skip", "fail"] = "skip",
    install_missing: Literal["ask", "auto", "skip"] = "skip",
    prompt_fn: Callable[[str], str] | None = None,
    getpass_fn: Callable[[str], str] | None = None,
    skip_git_unpack: bool = False,
) -> tuple[Path, VenvMetadata]:
    """Import a `.avenv` archive into a new isolated `agentic-venv` with git provisioning and onboarding."""
    if to_vendor not in ("claude", "codex", "agy"):
        raise AgenticVenvError("ERR_INVALID_VENDOR", f"Invalid vendor '{to_vendor}'.", ExitCode.PREFLIGHT_BLOCKED)
    if mode not in ("auto", "both", "harness", "content"):
        raise AgenticVenvError("ERR_INVALID_PART", f"Invalid import mode '{mode}'.", ExitCode.PREFLIGHT_BLOCKED)
    if on_unmapped not in ("ask", "skip", "fail"):
        raise AgenticVenvError("ERR_INVALID_ARGUMENTS", f"Invalid on_unmapped '{on_unmapped}'.", ExitCode.PREFLIGHT_BLOCKED)
    if install_missing not in ("ask", "auto", "skip"):
        raise AgenticVenvError("ERR_INVALID_ARGUMENTS", f"Invalid install_missing '{install_missing}'.", ExitCode.PREFLIGHT_BLOCKED)
    if not name or not _SAFE_VENV_NAME_RE.match(name) or ".." in name:
        raise AgenticVenvError("ERR_INVALID_VENV_NAME", f"Invalid venv name '{name}'.", ExitCode.PREFLIGHT_BLOCKED)

    raw_venv_dir = Path(prefix).expanduser() if prefix is not None else (store.envs_dir / name)
    if raw_venv_dir.exists() and any(raw_venv_dir.iterdir()):
        raise AgenticVenvError(
            "ERR_VENV_EXISTS",
            f"Virtual environment already exists at '{raw_venv_dir}'.",
            ExitCode.PREFLIGHT_BLOCKED,
        )

    with tempfile.TemporaryDirectory(prefix="avenv-import-") as tmp_ext_s:
        ext_dir = ensure_dir_0700(Path(tmp_ext_s) / "extracted")
        loaded = read_avenv_archive(Path(avenv_path).expanduser(), ext_dir)

        eff_mode: SnapshotMode = loaded.manifest.mode if mode == "auto" else mode
        if include_parts is None:
            eff_parts = parse_part_tokens(None, default_mode=eff_mode)
        else:
            eff_parts = parse_part_tokens(list(include_parts), default_mode=eff_mode)
            if mode == "harness":
                eff_parts &= set(HARNESS_PARTS)
            elif mode == "content":
                eff_parts &= set(CONTENT_PARTS)

        if loaded.harness_ir is not None:
            if eff_parts == set(ALL_PARTS) and eff_mode == "both":
                seed_harness = loaded.harness_ir.model_copy(deep=True)
            else:
                seed_harness = filter_environment_bundle(
                    loaded.harness_ir, eff_parts, scope="both", user_parts=eff_parts
                )
        else:
            seed_harness = EnvironmentBundle(
                source_vendor=loaded.manifest.source_vendor,
                source_session_id="00000000-0000-4000-8000-000000000000",
                src_roots=resolve_git_roots(os.getcwd()),
            )

        seed_embedded = _filter_embedded_by_parts(loaded.embedded_files, eff_parts)
        if loaded.content_ir is not None and bool(eff_parts & set(CONTENT_PARTS)):
            seed_content: SessionIR | None = filter_session_ir(loaded.content_ir, eff_parts)
        else:
            seed_content = None

        raw_target_wd = clone_into if clone_into is not None else (workdir or os.getcwd())
        target_path = Path(raw_target_wd).expanduser()
        cleanup_created_root = _find_first_missing_ancestor(target_path)

        # Run preflight binary and capability checks BEFORE any git clone/unpack/reset or directory creation!
        _prompt_missing_binaries(loaded, install_missing, prompt_fn)
        _resolve_unmapped_capabilities(
            seed_harness, to_vendor, loaded.manifest.inactive_items, on_unmapped, prompt_fn
        )

        try:
            if not new_worktree:
                should_skip_git = bool(skip_git_unpack and clone_into is None)
                if "worktree" in eff_parts and loaded.git_dir is not None and not should_skip_git:
                    _unpack_git_for_target(
                        loaded.git_dir,
                        loaded.git_meta,
                        target_path,
                        ext_dir,
                        clone_if_missing=bool(clone_into is not None or not target_path.exists()),
                        preserve_existing_env_secrets=True,
                    )
                elif not target_path.exists():
                    target_path.mkdir(parents=True, exist_ok=True)

                if not should_skip_git:
                    _prompt_dotenv_set_me(loaded, target_path, install_missing, getpass_fn)

                venv_dir, meta = store.create_venv(
                    name=name,
                    vendor=to_vendor,
                    workdir=str(target_path),
                    prefix=prefix,
                    new_worktree=False,
                    seed_harness=seed_harness,
                    seed_embedded_files=seed_embedded,
                    seed_content=seed_content,
                    seed_lineage=loaded.manifest.lineage,
                    seed_inactive=loaded.manifest.inactive_items,
                )
                _copy_archive_blobs(loaded, venv_dir)
                return venv_dir, meta

            # new_worktree is True or custom worktree path
            if not target_path.exists() and "worktree" in eff_parts and loaded.git_dir is not None:
                _unpack_git_for_target(
                    loaded.git_dir,
                    loaded.git_meta,
                    target_path,
                    ext_dir,
                    clone_if_missing=True,
                    preserve_existing_env_secrets=True,
                )
            else:
                target_path.mkdir(parents=True, exist_ok=True)

            venv_dir, meta = store.create_venv(
                name=name,
                vendor=to_vendor,
                workdir=str(target_path),
                prefix=prefix,
                new_worktree=new_worktree,
                seed_harness=seed_harness,
                seed_embedded_files=seed_embedded,
                seed_content=seed_content,
                seed_lineage=loaded.manifest.lineage,
                seed_inactive=loaded.manifest.inactive_items,
            )
            try:
                wt_dir = Path(meta.workdir_realpath)
                if "worktree" in eff_parts and loaded.git_dir is not None:
                    was_mounted = meta.overlay_mounted
                    if was_mounted:
                        store.unmount_overlay(venv_dir)
                    _unpack_git_for_target(
                        loaded.git_dir,
                        loaded.git_meta,
                        wt_dir,
                        ext_dir,
                        clone_if_missing=True,
                        preserve_existing_env_secrets=True,
                    )
                    _prompt_dotenv_set_me(loaded, wt_dir, install_missing, getpass_fn)
                    if meta.vendor == "agy" and seed_content is not None:
                        store.resynthesize_session(venv_dir, seed_content)
                    if was_mounted:
                        store.mount_overlay(venv_dir)
                    _, meta = store.load_venv(venv_dir)
                else:
                    _prompt_dotenv_set_me(loaded, wt_dir, install_missing, getpass_fn)
                _copy_archive_blobs(loaded, venv_dir)
                return venv_dir, meta
            except BaseException:
                store.destroy_venv(venv_dir, keep_worktree=False)
                raise
        except BaseException:
            if cleanup_created_root is not None and cleanup_created_root.exists():
                shutil.rmtree(cleanup_created_root, ignore_errors=True)
            raise


def switch_venv(
    store: VenvStore,
    source_ref: str | Path,
    to_vendor: VendorId,
    target_name: str,
    new_worktree: str | bool = True,
    copy_env_secrets: bool = True,
    on_unmapped: Literal["ask", "skip", "fail"] = "skip",
) -> tuple[Path, VenvMetadata]:
    """Sync source venv, export a temporary `.avenv`, and import into `target_name` (`to_vendor`)."""
    src_venv_dir, src_meta = store.load_venv(source_ref)
    with tempfile.TemporaryDirectory(prefix="avenv-switch-") as tmp_sw_s:
        tmp_avenv = ensure_dir_0700(Path(tmp_sw_s)) / "switch.avenv"
        store.export_venv(src_venv_dir, tmp_avenv, mode="both", redact=True)

        dst_venv_dir, dst_meta = import_avenv(
            store=store,
            avenv_path=tmp_avenv,
            name=target_name,
            to_vendor=to_vendor,
            workdir=src_meta.workdir_realpath,
            new_worktree=new_worktree,
            on_unmapped=on_unmapped,
            install_missing="skip",
            skip_git_unpack=not bool(new_worktree),
        )

        src_wd = Path(src_meta.workdir_realpath)
        dst_wd = Path(dst_meta.workdir_realpath)
        same_wd = canonical_path(src_wd) == canonical_path(dst_wd)

        if copy_env_secrets and not same_wd and src_wd.is_dir() and dst_wd.is_dir():
            for rel_env in _iter_workdir_dotenv_relpaths(src_wd):
                src_env_f = src_wd / rel_env
                dst_env_f = dst_wd / rel_env
                if src_env_f.is_file() and not os.path.islink(src_env_f):
                    atomic_write_0600(dst_env_f, src_env_f.read_bytes())
        elif not copy_env_secrets and not same_wd and dst_wd.is_dir():
            for rel_env in _iter_workdir_dotenv_relpaths(dst_wd):
                dst_env_f = dst_wd / rel_env
                if dst_env_f.is_file() and not os.path.islink(dst_env_f):
                    raw_txt = dst_env_f.read_text(encoding="utf-8", errors="replace")
                    tpl_txt, _ = scrub_dotenv_to_template(raw_txt)
                    atomic_write_0600(dst_env_f, tpl_txt)

        return dst_venv_dir, dst_meta


def _is_branch_locked_by_other_worktree(target_wd: Path, branch: str | None) -> bool:
    if not branch:
        return False
    wt_list = _run_git(str(target_wd), "worktree", "list", "--porcelain")
    if wt_list.returncode != 0:
        return False
    target_real = canonical_path(target_wd)
    cur_wt_path: str | None = None
    want_ref = f"refs/heads/{branch}"
    for line in wt_list.stdout.splitlines():
        if line.startswith("worktree "):
            cur_wt_path = canonical_path(line[len("worktree ") :].strip())
        elif line.startswith("branch ") and cur_wt_path is not None:
            ref = line[len("branch ") :].strip()
            if ref == want_ref and cur_wt_path != target_real:
                return True
    return False


def _unpack_git_for_target(
    git_dir: Path,
    git_meta: Any,
    target_wd: Path,
    scratch_dir: Path,
    *,
    clone_if_missing: bool,
    preserve_existing_env_secrets: bool,
) -> None:
    eff_git_src = git_dir
    if target_wd.is_dir() and git_meta is not None:
        wt_roots = resolve_git_roots(str(target_wd))
        if wt_roots.is_git and (
            wt_roots.git_dir != wt_roots.common_dir
            or _is_branch_locked_by_other_worktree(target_wd, getattr(git_meta, "branch", None))
        ):
            br_p = _run_git(str(target_wd), "symbolic-ref", "--quiet", "--short", "HEAD")
            cur_wt_br = br_p.stdout.strip() if br_p.returncode == 0 and br_p.stdout.strip() else None
            eff_git_src = ensure_dir_0700(scratch_dir / "_wt_git")
            for gf in sorted(git_dir.iterdir(), key=lambda p: p.name):
                if gf.is_file():
                    atomic_write_0600(eff_git_src / gf.name, gf.read_bytes())
            adj_meta = git_meta.model_copy(update={"branch": cur_wt_br})
            atomic_write_0600(eff_git_src / "git_meta.json", adj_meta.model_dump_json(indent=2) + "\n")
    unpack_git_content(
        eff_git_src,
        target_wd,
        clone_if_missing=clone_if_missing,
        preserve_existing_env_secrets=preserve_existing_env_secrets,
    )


def _replace_tree_exact(src_dir: Path, dst_dir: Path) -> None:
    if os.path.lexists(dst_dir):
        if dst_dir.is_dir() and not os.path.islink(dst_dir):
            shutil.rmtree(dst_dir)
        else:
            dst_dir.unlink()
    if src_dir.is_dir():
        shutil.copytree(src_dir, dst_dir, symlinks=True)


def _check_apply_divergence(
    meta: VenvMetadata,
    cur_content: SessionIR,
    loaded: LoadedAvenv,
    eff_parts: set[str],
) -> None:
    matching_hops = [
        h for h in loaded.manifest.lineage if h.vendor == meta.vendor and h.venv_name == meta.name
    ]
    if matching_hops:
        last_hop = matching_hops[-1]
        if meta.synced_turn_count > last_hop.turn_count:
            raise AgenticVenvError(
                "ERR_VENV_DIVERGED",
                f"Target venv '{meta.name}' has {meta.synced_turn_count} turns (> handoff {last_hop.turn_count}); pass --force to overwrite.",
                ExitCode.PREFLIGHT_BLOCKED,
            )
        if last_hop.session_id and meta.pinned_session_id and meta.pinned_session_id != last_hop.session_id:
            raise AgenticVenvError(
                "ERR_VENV_DIVERGED",
                f"Target venv '{meta.name}' session '{meta.pinned_session_id}' diverged from '{last_hop.session_id}'.",
                ExitCode.PREFLIGHT_BLOCKED,
            )
    else:
        if "transcript" in eff_parts and loaded.content_ir is not None:
            if meta.synced_turn_count > len(loaded.content_ir.turns):
                raise AgenticVenvError(
                    "ERR_VENV_DIVERGED",
                    f"Target venv '{meta.name}' has more turns ({meta.synced_turn_count}) than incoming ({len(loaded.content_ir.turns)}).",
                    ExitCode.PREFLIGHT_BLOCKED,
                )
            local_txts = [t.user_text for t in cur_content.turns]
            inc_prefix = [t.user_text for t in loaded.content_ir.turns[: len(local_txts)]]
            if local_txts and local_txts != inc_prefix:
                raise AgenticVenvError(
                    "ERR_VENV_DIVERGED",
                    f"Target venv '{meta.name}' transcript diverged from incoming snapshot.",
                    ExitCode.PREFLIGHT_BLOCKED,
                )
        elif meta.synced_turn_count > meta.seeded_turn_count:
            raise AgenticVenvError(
                "ERR_VENV_DIVERGED",
                f"Target venv '{meta.name}' has unsynced local turns beyond seeded state.",
                ExitCode.PREFLIGHT_BLOCKED,
            )

    if "worktree" in eff_parts and loaded.git_meta is not None and loaded.git_dir is not None:
        wd_roots = resolve_git_roots(meta.workdir_realpath)
        if wd_roots.is_git and wd_roots.common_dir:
            hp = _run_git(wd_roots.worktree_root, "rev-parse", "--verify", "--quiet", "HEAD^{commit}")
            local_head = hp.stdout.strip() if hp.returncode == 0 and hp.stdout.strip() else None
            inc_head = loaded.git_meta.head_sha
            if local_head and inc_head is None:
                raise AgenticVenvError(
                    "ERR_VENV_DIVERGED",
                    f"Target worktree has commit {local_head[:12]} while incoming git state is unborn.",
                    ExitCode.PREFLIGHT_BLOCKED,
                )
            if local_head and inc_head and local_head != inc_head:
                tmp_chk = loaded.extract_dir / "_git_div_check"
                _run_git(loaded.extract_dir, "init", "--bare", str(tmp_chk), check=True)
                alt_file = tmp_chk / "objects" / "info" / "alternates"
                alt_file.parent.mkdir(parents=True, exist_ok=True)
                alt_file.write_text(f"{canonical_path(wd_roots.common_dir)}/objects\n", encoding="utf-8")
                bundle_p = loaded.git_dir / "unpushed.bundle"
                if _run_git(tmp_chk, "cat-file", "-e", f"{inc_head}^{{commit}}").returncode != 0:
                    if loaded.git_meta.has_bundle and bundle_p.is_file():
                        proto = ["-c", "protocol.file.allow=always", "-c", "protocol.ext.allow=never"]
                        for refspec in ("HEAD", "+refs/*:refs/bundle/*"):
                            subprocess.run(
                                ["git", "-C", str(tmp_chk), *proto, "fetch", "--", str(bundle_p), refspec],
                                env=_git_env(),
                                capture_output=True,
                                text=True,
                                check=False,
                            )
                anc = _run_git(tmp_chk, "merge-base", "--is-ancestor", local_head, inc_head)
                shutil.rmtree(tmp_chk, ignore_errors=True)
                if anc.returncode != 0:
                    raise AgenticVenvError(
                        "ERR_VENV_DIVERGED",
                        f"Target worktree HEAD {local_head[:12]} is not an ancestor of incoming {inc_head[:12]}; pass --force to overwrite.",
                        ExitCode.PREFLIGHT_BLOCKED,
                    )


def _merge_harness_on_apply(
    cur_harness: EnvironmentBundle,
    cur_embedded: dict[str, bytes],
    loaded: LoadedAvenv,
    eff_parts: set[str],
) -> tuple[EnvironmentBundle, dict[str, bytes]]:
    updated = cur_harness.model_copy(deep=True)
    emb = dict(cur_embedded)
    inc_h = loaded.harness_ir
    req_h = eff_parts & set(HARNESS_PARTS)

    if inc_h is not None and req_h:
        if "rules" in req_h:
            updated.rules = [r.model_copy(deep=True) for r in inc_h.rules]
        if "skills" in req_h:
            updated.skills = [s.model_copy(deep=True) for s in inc_h.skills]
            emb = {k: v for k, v in emb.items() if not k.startswith("skills/")}
            emb.update({k: v for k, v in loaded.embedded_files.items() if k.startswith("skills/")})
        if "agents" in req_h:
            updated.subagents = [a.model_copy(deep=True) for a in inc_h.subagents]
        if "plugins" in req_h:
            updated.plugins = [p.model_copy(deep=True) for p in inc_h.plugins]
            emb = {k: v for k, v in emb.items() if not k.startswith("plugins/")}
            emb.update({k: v for k, v in loaded.embedded_files.items() if k.startswith("plugins/")})
        if "hooks" in req_h:
            updated.hooks = [h.model_copy(deep=True) for h in inc_h.hooks]
            emb = {k: v for k, v in emb.items() if not k.startswith("hooks/")}
            emb.update({k: v for k, v in loaded.embedded_files.items() if k.startswith("hooks/")})
        if "mcp" in req_h:
            updated.mcp_servers = [m.model_copy(deep=True) for m in inc_h.mcp_servers]
        if "permissions" in req_h:
            updated.permissions = inc_h.permissions.model_copy(deep=True)
        if "project_memory" in req_h:
            kept_sess = [m.model_copy(deep=True) for m in updated.memories if m.scope == "session"]
            inc_proj = [m.model_copy(deep=True) for m in inc_h.memories if m.scope != "session"]
            updated.memories = [*inc_proj, *kept_sess]

    if "session_memory" in eff_parts and inc_h is not None:
        sess_idx_by_name = {
            m.logical_name: idx for idx, m in enumerate(updated.memories) if m.scope == "session"
        }
        for sm in inc_h.memories:
            if sm.scope != "session":
                continue
            cp_sm = sm.model_copy(deep=True)
            if cp_sm.logical_name in sess_idx_by_name:
                updated.memories[sess_idx_by_name[cp_sm.logical_name]] = cp_sm
            else:
                sess_idx_by_name[cp_sm.logical_name] = len(updated.memories)
                updated.memories.append(cp_sm)

    return updated, dict(sorted(emb.items()))


def apply_avenv_into_venv(
    store: VenvStore,
    avenv_path: Path,
    target_ref: str | Path,
    include_parts: set[str] | None = None,
    force: bool = False,
) -> VenvMetadata:
    """Layer a `.avenv` delta into an existing venv with divergence protection and reversible snapshot."""
    venv_dir, _ = store.load_venv(target_ref)
    eff_parts = (
        set(CONTENT_PARTS)
        if include_parts is None
        else parse_part_tokens(list(include_parts), default_mode="content")
    )

    with tempfile.TemporaryDirectory(prefix="avenv-apply-") as tmp_ext_s:
        pre_sync_dir = ensure_dir_0700(Path(tmp_ext_s) / "pre_sync")
        atomic_write_0600(pre_sync_dir / "venv.json", (venv_dir / "venv.json").read_bytes())
        _replace_tree_exact(venv_dir / "ir", pre_sync_dir / "ir")
        _replace_tree_exact(venv_dir / "vendor_home", pre_sync_dir / "vendor_home")
        _replace_tree_exact(venv_dir / "workspace_staging", pre_sync_dir / "workspace_staging")

        pre_meta = VenvMetadata.model_validate_json((pre_sync_dir / "venv.json").read_text(encoding="utf-8"))
        cur_harness, cur_content = store.sync_from_live_venv(venv_dir)
        _, meta = store.load_venv(venv_dir)

        ext_dir = ensure_dir_0700(Path(tmp_ext_s) / "extracted")
        loaded = read_avenv_archive(Path(avenv_path).expanduser(), ext_dir)

        if not force:
            try:
                _check_apply_divergence(meta, cur_content, loaded, eff_parts)
            except BaseException:
                if meta.synced_turn_count == pre_meta.synced_turn_count:
                    atomic_write_0600(venv_dir / "venv.json", (pre_sync_dir / "venv.json").read_bytes())
                raise

        apply_dir = venv_dir / "apply_journal"
        shutil.rmtree(apply_dir, ignore_errors=True)
        ensure_dir_0700(apply_dir)

        atomic_write_0600(apply_dir / "venv.json", (pre_sync_dir / "venv.json").read_bytes())
        _replace_tree_exact(pre_sync_dir / "ir", apply_dir / "ir")
        _replace_tree_exact(pre_sync_dir / "vendor_home", apply_dir / "vendor_home")
        _replace_tree_exact(pre_sync_dir / "workspace_staging", apply_dir / "workspace_staging")

        was_mounted = meta.overlay_mounted
        if was_mounted:
            store.unmount_overlay(venv_dir)

        wd = Path(meta.workdir_realpath)
        dotenv_modes: dict[str, int] = {}
        if wd.is_dir():
            for rel_env in _iter_workdir_dotenv_relpaths(wd):
                src_env = wd / rel_env
                bak_env = apply_dir / "dotenv_backup" / rel_env
                atomic_write_0600(bak_env, src_env.read_bytes())
                dotenv_modes[rel_env] = stat.S_IMODE(src_env.stat().st_mode)

        wd_roots = resolve_git_roots(meta.workdir_realpath)
        has_git_backup = False
        has_dot_git_backup = False
        if wd_roots.is_git:
            pack_git_content(
                meta.workdir_realpath,
                apply_dir / "git_backup",
                exclude_rel_paths=set(),
                redact_secrets=False,
            )
            has_git_backup = True
            dot_git = wd / ".git"
            if dot_git.is_dir() and not os.path.islink(dot_git):
                shutil.copytree(dot_git, apply_dir / "dot_git_backup", symlinks=True)
                has_dot_git_backup = True

        j_path = venv_dir / "journal.json"
        j_doc: dict[str, Any] = {}
        if j_path.is_file():
            try:
                parsed_j = json.loads(j_path.read_text(encoding="utf-8"))
                if isinstance(parsed_j, dict):
                    j_doc = parsed_j
            except (OSError, json.JSONDecodeError):
                j_doc = {}
        j_doc["apply_snapshot"] = {
            "applied_at": _utc_now_iso(),
            "avenv_path": str(avenv_path),
            "was_overlay_mounted": was_mounted,
            "workdir_realpath": meta.workdir_realpath,
            "has_git_backup": has_git_backup,
            "has_dot_git_backup": has_dot_git_backup,
            "dotenv_modes": dotenv_modes,
        }
        atomic_write_0600(j_path, json.dumps(j_doc, indent=2) + "\n")

        try:
            if "worktree" in eff_parts and loaded.git_dir is not None:
                _unpack_git_for_target(
                    loaded.git_dir,
                    loaded.git_meta,
                    wd,
                    ext_dir,
                    clone_if_missing=False,
                    preserve_existing_env_secrets=True,
                )

            cur_embedded = _load_embedded_files(venv_dir)
            updated_harness, updated_embedded = _merge_harness_on_apply(
                cur_harness, cur_embedded, loaded, eff_parts
            )

            updated_content = cur_content.model_copy(deep=True)
            if "transcript" in eff_parts and loaded.content_ir is not None:
                updated_content.turns = [
                    t.model_copy(deep=True, update={"turn_index": idx})
                    for idx, t in enumerate(loaded.content_ir.turns)
                ]
                updated_content.archival_pre_compaction_turns = [
                    t.model_copy(deep=True) for t in loaded.content_ir.archival_pre_compaction_turns
                ]
                updated_content.compaction_checkpoints = [
                    c.model_copy(deep=True) for c in loaded.content_ir.compaction_checkpoints
                ]
                if loaded.content_ir.title:
                    updated_content.title = loaded.content_ir.title

            if "tasks" in eff_parts:
                inc_tasks = (
                    loaded.content_ir.tasks
                    if (loaded.content_ir is not None and loaded.content_ir.tasks)
                    else (loaded.harness_ir.tasks if loaded.harness_ir is not None else None)
                )
                if inc_tasks is not None:
                    updated_content.tasks = [t.model_copy(deep=True) for t in inc_tasks]
                    updated_harness.tasks = [t.model_copy(deep=True) for t in inc_tasks]
                inc_plan = (loaded.content_ir.plan_markdown if loaded.content_ir is not None else None) or (
                    loaded.harness_ir.plan_markdown if loaded.harness_ir is not None else None
                )
                if inc_plan is not None:
                    updated_content.plan_markdown = inc_plan
                    updated_harness.plan_markdown = inc_plan

            updated_content.source_cwd_realpath = meta.workdir_realpath

            shutil.rmtree(venv_dir / "ir" / "embedded_files", ignore_errors=True)
            emb_root = _persist_embedded_files(venv_dir, updated_embedded)
            _copy_archive_blobs(loaded, venv_dir)

            active_bundle, inactive_items = evaluate_target_compatibility(
                updated_harness,
                meta.vendor,
                prior_inactive=[*meta.inactive_items, *loaded.manifest.inactive_items],
            )
            harness_json = updated_harness.model_dump_json(indent=2) + "\n"
            base_digest = _sha256_str(harness_json)
            atomic_write_0600(venv_dir / "ir" / "harness_ir.json", harness_json)
            atomic_write_0600(venv_dir / "ir" / "content_ir.json", updated_content.model_dump_json(indent=2) + "\n")

            st_meta = store._read_staging_meta(venv_dir)
            hex_tok = str(st_meta.get("hex_token") or meta.venv_id.replace("-", "")[20:24])
            av_id = str(st_meta.get("av_id") or f"av-{hex_tok}")
            runtime_scope = str(st_meta.get("scope") or "both")
            new_sid = generate_uuid4() if meta.vendor == "claude" else generate_uuid7()
            ids = PortIds(
                port_uuid=meta.venv_id,
                hex_token=hex_tok,
                port_id=av_id,
                agy_pv_id=f"pv-{hex_tok}",
                agy_pu_id=av_id,
                target_session_id=new_sid,
            )

            shutil.rmtree(venv_dir / "workspace_staging" / "overlay", ignore_errors=True)
            ensure_dir_0700(venv_dir / "workspace_staging" / "overlay")
            post_wd_roots = resolve_git_roots(meta.workdir_realpath)
            env_res = _compile_venv_runtime(
                vendor=meta.vendor,
                venv_dir=venv_dir,
                workdir_realpath=meta.workdir_realpath,
                wd_roots=post_wd_roots,
                active_bundle=active_bundle,
                emb_root=emb_root,
                eff_scope=runtime_scope,
                ids=ids,
            )

            pinned_sid, native_injected, claude_resume = _synthesize_isolated_session(
                vendor=meta.vendor,
                venv_dir=venv_dir,
                workdir_realpath=meta.workdir_realpath,
                content_ir=updated_content,
                env_res=env_res,
                ids=ids,
            )
            if pinned_sid is None and meta.vendor in ("claude", "codex"):
                pinned_sid = new_sid

            st_meta["cli_flags"] = list(env_res.cli_flags)
            st_meta["native_injected_turns"] = native_injected
            st_meta["claude_resume_arg"] = claude_resume
            st_meta["compiled_overlay_skills"] = _list_skill_dir_names(
                venv_dir / "workspace_staging" / "overlay" / ".agents" / "skills"
            )
            st_meta["compiled_vendor_home_skills"] = sorted(
                set(_list_skill_dir_names(venv_dir / "vendor_home" / "claude" / "skills"))
                | set(_list_skill_dir_names(venv_dir / "vendor_home" / "codex" / "skills"))
            )
            st_meta["created_dirs"] = []
            store._write_staging_meta(venv_dir, st_meta)

            base_lineage = (
                [h.model_copy(deep=True) for h in loaded.manifest.lineage]
                if loaded.manifest.lineage
                else [h.model_copy(deep=True) for h in meta.lineage]
            )
            base_lineage.append(
                LineageHop(
                    hop_index=len(base_lineage),
                    vendor=meta.vendor,
                    venv_name=meta.name,
                    session_id=pinned_sid,
                    turn_count=len(updated_content.turns),
                    timestamp=_utc_now_iso(),
                )
            )
            with _isolated_vendor_env(venv_dir):
                host_warns = detect_host_globals(meta.vendor)

            meta.pinned_session_id = pinned_sid
            meta.seeded_turn_count = len(updated_content.turns)
            meta.synced_turn_count = len(updated_content.turns)
            meta.base_harness_digest = base_digest
            meta.inactive_items = inactive_items
            meta.lineage = base_lineage
            meta.host_global_warnings = host_warns
            meta.overlay_mounted = False
            meta.overlay_created_relpaths = []
            store._save_meta(venv_dir, meta)

            if was_mounted or meta.worktree_managed:
                store.mount_overlay(venv_dir)
                _, meta = store.load_venv(venv_dir)

            return meta
        except BaseException:
            rollback_venv_apply(store, venv_dir)
            raise


def rollback_venv_apply(store: VenvStore, target_ref: str | Path) -> VenvMetadata:
    """Restore `<venv_dir>` and its worktree git/dirty/.env* state byte-for-byte from `apply_journal`."""
    venv_dir, cur_meta = store.load_venv(target_ref)
    j_path = venv_dir / "journal.json"
    apply_dir = venv_dir / "apply_journal"

    j_doc: dict[str, Any] = {}
    if j_path.is_file():
        try:
            parsed = json.loads(j_path.read_text(encoding="utf-8"))
            if isinstance(parsed, dict):
                j_doc = parsed
        except (OSError, json.JSONDecodeError):
            j_doc = {}

    snap = j_doc.get("apply_snapshot")
    if not isinstance(snap, dict) or not (apply_dir / "venv.json").is_file():
        raise AgenticVenvError(
            "ERR_NO_APPLY_SNAPSHOT",
            f"No reversible apply snapshot found for virtual environment '{cur_meta.name}'.",
            ExitCode.PREFLIGHT_BLOCKED,
        )

    if cur_meta.overlay_mounted:
        store.unmount_overlay(venv_dir)

    wd = Path(str(snap.get("workdir_realpath") or cur_meta.workdir_realpath))
    if snap.get("has_git_backup") and (apply_dir / "git_backup" / "git_meta.json").is_file():
        unpack_git_content(
            apply_dir / "git_backup",
            wd,
            clone_if_missing=False,
            preserve_existing_env_secrets=False,
        )

    dotenv_modes_raw = snap.get("dotenv_modes")
    dotenv_modes = dotenv_modes_raw if isinstance(dotenv_modes_raw, dict) else {}
    if wd.is_dir():
        for cur_rel_env in _iter_workdir_dotenv_relpaths(wd):
            if cur_rel_env not in dotenv_modes:
                (wd / cur_rel_env).unlink(missing_ok=True)
        for rel_env, orig_mode in sorted(dotenv_modes.items()):
            bak_env = apply_dir / "dotenv_backup" / str(rel_env)
            if bak_env.is_file():
                dst_env = wd / str(rel_env)
                atomic_write_0600(dst_env, bak_env.read_bytes())
                os.chmod(dst_env, int(orig_mode))

    if snap.get("has_dot_git_backup") and (apply_dir / "dot_git_backup").is_dir():
        _replace_tree_exact(apply_dir / "dot_git_backup", wd / ".git")

    _replace_tree_exact(apply_dir / "ir", venv_dir / "ir")
    _replace_tree_exact(apply_dir / "vendor_home", venv_dir / "vendor_home")
    _replace_tree_exact(apply_dir / "workspace_staging", venv_dir / "workspace_staging")

    restored_meta = VenvMetadata.model_validate_json((apply_dir / "venv.json").read_text(encoding="utf-8"))
    if snap.get("was_overlay_mounted"):
        temp_meta = restored_meta.model_copy(update={"overlay_mounted": False, "overlay_created_relpaths": []})
        store._save_meta(venv_dir, temp_meta)
        store.mount_overlay(venv_dir)
    atomic_write_0600(venv_dir / "venv.json", (apply_dir / "venv.json").read_bytes())

    j_doc.pop("apply_snapshot", None)
    atomic_write_0600(j_path, json.dumps(j_doc, indent=2) + "\n")
    shutil.rmtree(apply_dir, ignore_errors=True)

    return store.load_venv(venv_dir)[1]
