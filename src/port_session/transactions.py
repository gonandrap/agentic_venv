"""Two-Phase Commit (2PC) transaction ledger and deterministic rollback engine (ARCH-01 §4.2, SPEC-01 §2.2, SPEC-02 §§1.2, 1.4)."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import shutil
import stat
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

import tomlkit

from port_session.git_ops import teardown_worktree_on_rollback
from port_session.models import (
    DiagnosticWarning,
    ExitCode,
    LifecycleState,
    MutationRecord,
    PortIds,
    PortSessionError,
    RollbackJournalV2,
    VendorId,
)
from port_session.utils.frontmatter import strip_markdown_fence, upsert_markdown_fence
from port_session.utils.paths import (
    atomic_write_0600,
    canonical_path,
    ensure_dir_0700,
    git_exclude_remove,
)
from port_session.utils.toml_merge import remove_ported_toml_keys

if TYPE_CHECKING:
    from port_session.adapters.base import VendorAdapter


_ALL_PORT_FENCES_RE = re.compile(
    r"<!-- BEGIN PORT-SESSION:([A-Za-z0-9_-]+)(?: [^>]*)? -->\r?\n[\s\S]*?<!-- END PORT-SESSION:\1 -->"
)


def _safe_filename(name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", name)
    return cleaned or "file"


def _backup_was_only_port_fences(bak_bytes: bytes | None) -> bool:
    if not bak_bytes or not bak_bytes.strip():
        return False
    bak_txt = bak_bytes.decode("utf-8", errors="replace")
    return not _ALL_PORT_FENCES_RE.sub("", bak_txt).strip()


def _atomic_write_with_mode(path: Path, data: bytes | str, mode: int) -> str:
    sha = atomic_write_0600(path, data)
    os.chmod(path, mode)
    return sha


def _json_lookup_segments(doc: Any, segments: list[str]) -> tuple[bool, Any]:
    if doc is None:
        return False, None
    cur = doc
    for seg in segments:
        if not isinstance(cur, dict) or seg not in cur:
            return False, None
        cur = cur[seg]
    return True, cur


def _json_delete_and_prune_ancestors(doc: dict[str, Any], segments: list[str], bak_doc: dict[str, Any] | None) -> None:
    if not segments:
        return
    parents: list[tuple[dict[str, Any], str]] = []
    cur: Any = doc
    for seg in segments[:-1]:
        if not isinstance(cur, dict) or seg not in cur:
            return
        parents.append((cur, seg))
        cur = cur[seg]

    leaf = segments[-1]
    if isinstance(cur, dict) and leaf in cur:
        del cur[leaf]

    for depth in range(len(parents) - 1, -1, -1):
        parent_dict, key_seg = parents[depth]
        child_val = parent_dict.get(key_seg)
        if isinstance(child_val, dict) and len(child_val) == 0:
            existed_in_bak, _ = _json_lookup_segments(bak_doc, segments[: depth + 1])
            if not existed_in_bak:
                del parent_dict[key_seg]
            else:
                break
        else:
            break


def _elem_existed_in_bak_list(bak_node: Any, elem: Any) -> bool:
    if not isinstance(bak_node, list):
        return False
    return any(b_item == elem for b_item in bak_node)


def _prune_json_array_substr(node: Any, substr: str, bak_node: Any) -> tuple[Any, bool]:
    """Bottom-up prune JSON list elements matching `substr` (plus empty hook groups created by port)."""
    if isinstance(node, dict):
        changed_any = False
        new_dict: dict[str, Any] = {}
        for k, v in node.items():
            bak_child = bak_node.get(k) if isinstance(bak_node, dict) else None
            pruned_v, child_pruned = _prune_json_array_substr(v, substr, bak_child)
            if child_pruned:
                changed_any = True
                # Drop empty list/dict containers that did not exist in backup
                if isinstance(pruned_v, (list, dict)) and len(pruned_v) == 0:
                    if not (isinstance(bak_node, dict) and k in bak_node):
                        continue
            new_dict[k] = pruned_v
        return new_dict, changed_any

    if isinstance(node, list):
        changed_any = False
        new_list: list[Any] = []
        for item in node:
            if _elem_existed_in_bak_list(bak_node, item):
                new_list.append(item)
                continue

            if isinstance(item, dict):
                pruned_item, item_changed = _prune_json_array_substr(item, substr, None)
                if item_changed:
                    changed_any = True
                    # If this was a hook matcher group whose inner `hooks` list became empty, drop the group
                    if "hooks" in item and not pruned_item.get("hooks"):
                        continue
                    if len(pruned_item) == 0:
                        continue
                if substr in json.dumps(pruned_item, sort_keys=True):
                    changed_any = True
                    continue
                new_list.append(pruned_item)
            elif isinstance(item, list):
                pruned_sub, sub_changed = _prune_json_array_substr(item, substr, None)
                if sub_changed:
                    changed_any = True
                    if len(pruned_sub) == 0:
                        continue
                if substr in json.dumps(pruned_sub, sort_keys=True):
                    changed_any = True
                    continue
                new_list.append(pruned_sub)
            else:
                if substr in json.dumps(item, sort_keys=True):
                    changed_any = True
                    continue
                new_list.append(item)
        return new_list, changed_any

    return node, False


class TransactionManager:
    """Manages Phase 1A-2 `rollback.json` state transitions, pre-edit backups, and surgical rollback."""

    def __init__(self, archive_root: Path, ids: PortIds) -> None:
        self.ids = ids
        ensure_dir_0700(archive_root)
        self.archive_root = Path(canonical_path(archive_root))
        ensure_dir_0700(self.archive_root)
        if self.archive_root.parent.name == "archives":
            os.chmod(self.archive_root.parent, 0o700)
            os.chmod(self.archive_root.parent.parent, 0o700)
        self.backups_dir = ensure_dir_0700(self.archive_root / "backups")
        self.rollback_path = self.archive_root / "rollback.json"
        self.journal: RollbackJournalV2 | None = None

    def _require_journal(self) -> RollbackJournalV2:
        if self.journal is None:
            raise RuntimeError("TransactionManager.initialize(journal) must be called before recording mutations.")
        return self.journal

    def _flush(self) -> None:
        journal = self._require_journal()
        atomic_write_0600(self.rollback_path, journal.model_dump_json(indent=2) + "\n")

    def initialize(self, journal: RollbackJournalV2) -> None:
        self.journal = journal
        self._flush()

    def create_by_id_symlink(self) -> Path | None:
        """Atomically create ~/.port_session/by-id/<port-id> -> ../archives/<port-uuid> symlink."""
        if self.archive_root.parent.name != "archives":
            return None
        archive_base = self.archive_root.parent.parent
        by_id_dir = ensure_dir_0700(archive_base / "by-id")
        link_path = by_id_dir / self.ids.port_id
        rel_target = os.path.join("..", "archives", self.archive_root.name)

        fd, tmp_path = tempfile.mkstemp(prefix=f".{self.ids.port_id}.", dir=str(by_id_dir))
        os.close(fd)
        os.unlink(tmp_path)
        os.symlink(rel_target, tmp_path)
        os.replace(tmp_path, link_path)
        return link_path

    def transition(self, state: LifecycleState) -> None:
        journal = self._require_journal()
        journal.lifecycle_state = state
        self._flush()
        if state in ("SOURCE_DISPOSED", "COMPLETED"):
            self.create_by_id_symlink()

    def _ensure_parent_dirs_tracked(self, target_dir: Path) -> None:
        journal = self._require_journal()
        real_target = Path(canonical_path(target_dir))
        missing: list[Path] = []
        cur = real_target
        while not cur.exists() and cur.parent != cur:
            missing.append(cur)
            cur = cur.parent

        changed = False
        for d in reversed(missing):
            d.mkdir(parents=True, exist_ok=True)
            if ".port_session" in d.parts:
                os.chmod(d, 0o700)
            d_str = canonical_path(d)
            if d_str not in journal.created_dirs:
                journal.created_dirs.append(d_str)
                changed = True

        anc = real_target
        while anc.parent != anc and ".port_session" in anc.parts:
            try:
                os.chmod(anc, 0o700)
            except OSError:
                pass
            anc = anc.parent

        if changed:
            self._flush()

    def record_created_dir(self, path: Path) -> None:
        journal = self._require_journal()
        if not path.exists():
            self._ensure_parent_dirs_tracked(path)
            return
        real_dir = canonical_path(path)
        if real_dir not in journal.created_dirs:
            journal.created_dirs.append(real_dir)
            self._flush()

    def _backup_existing_file(self, path: Path) -> tuple[bool, str | None, int | None, str | None]:
        """If `path` exists, write cryptographic pre-edit backup BEFORE mutating target."""
        journal = self._require_journal()
        if not path.exists() and not os.path.islink(path):
            return False, None, None, None

        pre_bytes = path.read_bytes()
        pre_sha = hashlib.sha256(pre_bytes).hexdigest()
        pre_mode = stat.S_IMODE(path.lstat().st_mode)
        seq = len(journal.mutations) + 1
        rel_bak = f"backups/{seq:03d}_{_safe_filename(path.name)}.bak"
        bak_abs = self.archive_root / rel_bak
        ensure_dir_0700(bak_abs.parent)
        atomic_write_0600(bak_abs, pre_bytes)
        return True, pre_sha, pre_mode, rel_bak

    def write_created_file(self, path: Path, content: bytes | str, mode: int = 0o600) -> MutationRecord:
        journal = self._require_journal()
        self._ensure_parent_dirs_tracked(path.parent)
        real_p = Path(canonical_path(path.parent)) / path.name

        existed_before, pre_sha, pre_mode, bak_rel = self._backup_existing_file(real_p)
        raw = content.encode("utf-8") if isinstance(content, str) else content
        post_sha = hashlib.sha256(raw).hexdigest()

        rec = MutationRecord(
            abs_path=str(real_p),
            existed_before=existed_before,
            action="created",
            pre_sha256=pre_sha,
            post_sha256=post_sha,
            pre_mode=pre_mode,
            backup_rel_path=bak_rel,
        )
        journal.mutations.append(rec)
        self._flush()

        _atomic_write_with_mode(real_p, raw, mode)
        return rec

    write_file_tracked = write_created_file

    def apply_fenced_edit(self, path: Path, fence_id: str, new_text: str) -> MutationRecord:
        journal = self._require_journal()
        self._ensure_parent_dirs_tracked(path.parent)
        real_p = Path(canonical_path(path.parent)) / path.name

        existed_before, pre_sha, pre_mode, bak_rel = self._backup_existing_file(real_p)
        if f"PORT-SESSION:{fence_id}" in new_text or f"PORT-SESSION-EXCLUDE:{fence_id}" in new_text:
            final_text = new_text
        else:
            existing_txt = real_p.read_text(encoding="utf-8") if existed_before else ""
            final_text = upsert_markdown_fence(existing_txt, fence_id, "", new_text)

        raw = final_text.encode("utf-8")
        post_sha = hashlib.sha256(raw).hexdigest()
        eff_mode = pre_mode if (existed_before and pre_mode is not None) else 0o644

        rec = MutationRecord(
            abs_path=str(real_p),
            existed_before=existed_before,
            action="fenced_edit",
            fence_id=fence_id,
            pre_sha256=pre_sha,
            post_sha256=post_sha,
            pre_mode=pre_mode,
            backup_rel_path=bak_rel,
        )
        journal.mutations.append(rec)
        self._flush()

        _atomic_write_with_mode(real_p, raw, eff_mode)
        return rec

    def write_fenced_block(
        self,
        path: Path,
        port_id: str,
        body: str,
        meta_kv: str = "",
        before_heading: str | None = None,
    ) -> MutationRecord:
        real_parent = Path(canonical_path(path.parent)) if path.parent.exists() else path.parent
        cand = real_parent / path.name
        existing = cand.read_text(encoding="utf-8") if cand.is_file() else ""
        merged = upsert_markdown_fence(existing, port_id, meta_kv, body, before_heading=before_heading)
        return self.apply_fenced_edit(path, port_id, merged)

    def apply_json_merge(
        self,
        path: Path,
        tracked_key_paths: list[list[str]],
        mutator: Callable[[dict[str, Any]], dict[str, Any]],
        array_match_substr: str | None = None,
        mode: int | None = None,
    ) -> MutationRecord:
        journal = self._require_journal()
        self._ensure_parent_dirs_tracked(path.parent)
        real_p = Path(canonical_path(path.parent)) / path.name

        existed_before, pre_sha, pre_mode, bak_rel = self._backup_existing_file(real_p)
        if existed_before:
            raw_txt = real_p.read_text(encoding="utf-8").strip()
            base_doc: dict[str, Any] = json.loads(raw_txt) if raw_txt else {}
        else:
            base_doc = {}

        working = copy.deepcopy(base_doc)
        mut_res = mutator(working)
        if mut_res is not None:
            working = mut_res

        out_bytes = (json.dumps(working, indent=2) + "\n").encode("utf-8")
        post_sha = hashlib.sha256(out_bytes).hexdigest()
        eff_mode = mode if mode is not None else (pre_mode if (existed_before and pre_mode is not None) else 0o600)

        rec = MutationRecord(
            abs_path=str(real_p),
            existed_before=existed_before,
            action="json_merge",
            tracked_key_paths=[list(segs) for segs in tracked_key_paths],
            array_match_substr=array_match_substr,
            pre_sha256=pre_sha,
            post_sha256=post_sha,
            pre_mode=pre_mode,
            backup_rel_path=bak_rel,
        )
        journal.mutations.append(rec)
        self._flush()

        _atomic_write_with_mode(real_p, out_bytes, eff_mode)
        return rec

    def apply_toml_merge(
        self,
        path: Path,
        tracked_key_paths: list[list[str]],
        new_toml: str,
        mode: int | None = None,
    ) -> MutationRecord:
        journal = self._require_journal()
        self._ensure_parent_dirs_tracked(path.parent)
        real_p = Path(canonical_path(path.parent)) / path.name

        existed_before, pre_sha, pre_mode, bak_rel = self._backup_existing_file(real_p)
        out_bytes = new_toml.encode("utf-8")
        post_sha = hashlib.sha256(out_bytes).hexdigest()
        eff_mode = mode if mode is not None else (pre_mode if (existed_before and pre_mode is not None) else 0o600)

        rec = MutationRecord(
            abs_path=str(real_p),
            existed_before=existed_before,
            action="toml_merge",
            tracked_key_paths=[list(segs) for segs in tracked_key_paths],
            pre_sha256=pre_sha,
            post_sha256=post_sha,
            pre_mode=pre_mode,
            backup_rel_path=bak_rel,
        )
        journal.mutations.append(rec)
        self._flush()

        _atomic_write_with_mode(real_p, out_bytes, eff_mode)
        return rec

    @staticmethod
    def _resolve_archive_dir(port_ref: str, archive_base: Path) -> Path:
        by_id_cand = archive_base / "by-id" / port_ref
        if (by_id_cand / "rollback.json").is_file():
            return Path(canonical_path(by_id_cand))

        uuid_cand = archive_base / "archives" / port_ref
        if (uuid_cand / "rollback.json").is_file():
            return Path(canonical_path(uuid_cand))

        direct_cand = archive_base / "rollback.json"
        if direct_cand.is_file():
            try:
                data = json.loads(direct_cand.read_text(encoding="utf-8"))
                if data.get("port_id") == port_ref or data.get("port_uuid") == port_ref:
                    return Path(canonical_path(archive_base))
            except (OSError, json.JSONDecodeError):
                pass

        archives_dir = archive_base / "archives"
        if archives_dir.is_dir():
            for rb_file in sorted(archives_dir.glob("*/rollback.json"), reverse=True):
                try:
                    data = json.loads(rb_file.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    continue
                if data.get("port_id") == port_ref or data.get("port_uuid") == port_ref:
                    return Path(canonical_path(rb_file.parent))

        raise PortSessionError(
            "ERR_PORT_NOT_FOUND",
            f"No rollback journal found for '{port_ref}' in {archive_base}.",
            ExitCode.PREFLIGHT_BLOCKED,
        )

    @staticmethod
    def _revert_single_mutation(
        rec: MutationRecord,
        journal: RollbackJournalV2,
        archive_dir: Path,
        restore_snapshot: bool,
        force: bool = False,
    ) -> None:
        p = Path(rec.abs_path)
        bak_bytes: bytes | None = None
        if rec.backup_rel_path:
            bak_path = archive_dir / rec.backup_rel_path
            if bak_path.is_file():
                bak_bytes = bak_path.read_bytes()

        if not p.exists() and not os.path.islink(p):
            if rec.existed_before and bak_bytes is not None and (rec.action == "created" or restore_snapshot):
                _atomic_write_with_mode(p, bak_bytes, rec.pre_mode or 0o600)
            return

        cur_bytes = p.read_bytes()
        cur_sha = hashlib.sha256(cur_bytes).hexdigest()

        if rec.action == "created":
            if not force and not restore_snapshot and cur_sha != rec.post_sha256:
                raise PortSessionError(
                    "ERR_ROLLBACK_MODIFIED_BY_USER",
                    f"Created file '{rec.abs_path}' was modified after port; pass --force to overwrite/delete.",
                    ExitCode.PREFLIGHT_BLOCKED,
                )
            if rec.existed_before and bak_bytes is not None:
                _atomic_write_with_mode(p, bak_bytes, rec.pre_mode or 0o600)
            else:
                p.unlink()
            return

        # Fast exact reversal when --restore-snapshot is requested OR zero concurrent edits occurred since this record
        if restore_snapshot or cur_sha == rec.post_sha256:
            if rec.existed_before and bak_bytes is not None:
                _atomic_write_with_mode(p, bak_bytes, rec.pre_mode or 0o600)
            else:
                p.unlink()
            return

        # Concurrent edits occurred outside ported blocks/keys -> perform surgical Tier 3 / Tier 4 reversal
        if rec.action == "fenced_edit":
            fid = rec.fence_id or journal.port_id
            cur_text = cur_bytes.decode("utf-8", errors="replace")
            if f"# BEGIN PORT-SESSION-EXCLUDE:{fid}" in cur_text:
                git_exclude_remove(str(p), fid)
                if not rec.existed_before and p.is_file() and not p.read_text(encoding="utf-8").strip():
                    p.unlink()
            else:
                stripped = strip_markdown_fence(cur_text, fid)
                should_unlink_empty = (
                    not stripped.strip()
                    and (
                        not rec.existed_before
                        or _backup_was_only_port_fences(bak_bytes)
                        or (p.name == "AGENTS.override.md" and bool(bak_bytes and bak_bytes.strip()))
                    )
                )
                if should_unlink_empty:
                    p.unlink()
                else:
                    _atomic_write_with_mode(p, stripped, rec.pre_mode or 0o644)
            return

        if rec.action == "json_merge":
            cur_doc = json.loads(cur_bytes.decode("utf-8"))
            bak_doc = json.loads(bak_bytes.decode("utf-8")) if bak_bytes else None

            for segs in rec.tracked_key_paths:
                if not segs:
                    continue
                existed_in_bak, bak_val = _json_lookup_segments(bak_doc, segs)
                if existed_in_bak:
                    cur_tbl: Any = cur_doc
                    for seg in segs[:-1]:
                        if seg not in cur_tbl or not isinstance(cur_tbl[seg], dict):
                            cur_tbl[seg] = {}
                        cur_tbl = cur_tbl[seg]
                    cur_tbl[segs[-1]] = copy.deepcopy(bak_val)
                else:
                    _json_delete_and_prune_ancestors(cur_doc, segs, bak_doc)

            if rec.array_match_substr:
                cur_doc, _ = _prune_json_array_substr(cur_doc, rec.array_match_substr, bak_doc)

            if not cur_doc and not rec.existed_before:
                p.unlink()
            else:
                _atomic_write_with_mode(p, json.dumps(cur_doc, indent=2) + "\n", rec.pre_mode or 0o600)
            return

        if rec.action == "toml_merge":
            cur_toml = cur_bytes.decode("utf-8")
            bak_toml = bak_bytes.decode("utf-8") if bak_bytes else None
            cleaned_toml = remove_ported_toml_keys(
                cur_toml,
                journal.port_id,
                rec.tracked_key_paths,
                backup_toml_text=bak_toml,
            )
            is_empty_toml = not cleaned_toml.strip() or len(tomlkit.parse(cleaned_toml)) == 0
            if is_empty_toml and not rec.existed_before:
                p.unlink()
            else:
                _atomic_write_with_mode(p, cleaned_toml, rec.pre_mode or 0o600)

    @classmethod
    def execute_rollback(
        cls,
        port_ref: str,
        adapters: dict[VendorId, VendorAdapter],
        archive_base: Path,
        force: bool = False,
        restore_snapshot: bool = False,
        restore_source: bool = True,
        strict_db_restore: bool = False,
    ) -> tuple[RollbackJournalV2, list[DiagnosticWarning]]:
        """Execute full deterministic target reversal + worktree teardown + source restoration."""
        archive_dir = cls._resolve_archive_dir(port_ref, archive_base)
        rb_path = archive_dir / "rollback.json"
        journal = RollbackJournalV2.model_validate_json(rb_path.read_text(encoding="utf-8"))

        if journal.lifecycle_state == "ROLLED_BACK" and not force:
            return journal, []

        # 1. Capture pre-rollback memory snapshot of mutated targets so if user-edit check
        # (`ERR_ROLLBACK_MODIFIED_BY_USER`) or worktree dirty check (`ERR_ROLLBACK_WORKTREE_DIRTY`)
        # blocks with Exit 2, disk state is restored with zero destructive changes.
        mem_snapshot: list[tuple[Path, bytes | None, int | None]] = []
        seen_paths: set[str] = set()
        for rec in journal.mutations:
            if rec.abs_path not in seen_paths:
                seen_paths.add(rec.abs_path)
                mp = Path(rec.abs_path)
                try:
                    if mp.is_file():
                        mem_snapshot.append((mp, mp.read_bytes(), stat.S_IMODE(mp.lstat().st_mode)))
                    else:
                        mem_snapshot.append((mp, None, None))
                except OSError:
                    mem_snapshot.append((mp, None, None))

        # 2. Revert file mutations in reverse order & verify/remove `new` worktree atomically
        try:
            for rec in reversed(journal.mutations):
                cls._revert_single_mutation(rec, journal, archive_dir, restore_snapshot, force=force)
            teardown_worktree_on_rollback(journal, force=force)
        except PortSessionError:
            for mp, raw_b, raw_m in mem_snapshot:
                try:
                    if raw_b is not None:
                        mp.parent.mkdir(parents=True, exist_ok=True)
                        _atomic_write_with_mode(mp, raw_b, raw_m or 0o600)
                    elif os.path.lexists(mp):
                        mp.unlink()
                except OSError:
                    pass
            raise

        # 3. Clean residual ephemeral Antigravity `pu-<hex>` plugins & Codex `ps-<hex>.config.toml` (if accessible)
        pu_candidates: set[str] = {pid for pid in journal.agy_plugin_ids if pid.startswith("pu-")}
        if journal.port_id.startswith("ps-"):
            pu_candidates.add(f"pu-{journal.port_id[3:]}")

        try:
            agy_cfg_root = Path.home() / ".gemini" / "config"
            for pu_id in pu_candidates:
                try:
                    pu_dir = agy_cfg_root / "plugins" / pu_id
                    if os.path.lexists(pu_dir):
                        shutil.rmtree(pu_dir, ignore_errors=True)
                except OSError:
                    pass

            agy_cfg_json = agy_cfg_root / "config.json"
            if pu_candidates and agy_cfg_json.is_file():
                try:
                    cfg_data = json.loads(agy_cfg_json.read_text(encoding="utf-8"))
                    if isinstance(cfg_data, dict):
                        cfg_changed = False
                        for pu_id in pu_candidates:
                            if pu_id in cfg_data:
                                del cfg_data[pu_id]
                                cfg_changed = True
                            plugins_map = cfg_data.get("plugins")
                            if isinstance(plugins_map, dict) and pu_id in plugins_map:
                                del plugins_map[pu_id]
                                cfg_changed = True
                        if cfg_changed:
                            atomic_write_0600(agy_cfg_json, json.dumps(cfg_data, indent=2) + "\n")
                except (OSError, json.JSONDecodeError):
                    pass
        except OSError:
            pass

        try:
            codex_home = Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex"))
            codex_profile = codex_home / f"{journal.port_id}.config.toml"
            if codex_profile.is_file():
                codex_profile.unlink()
        except OSError:
            pass

        # 4. Clean `# BEGIN/END PORT-SESSION-EXCLUDE:<port-id>` in info/exclude
        if journal.git_exclude_path:
            try:
                git_exclude_remove(journal.git_exclude_path, journal.port_id)
            except OSError:
                pass

        # 5. Prune empty directories created by port-session in reverse depth order
        for dir_str in sorted(set(journal.created_dirs), key=lambda d: (len(Path(d).parts), d), reverse=True):
            try:
                dp = Path(dir_str)
                if dp.is_dir() and not os.path.islink(dp):
                    dp.rmdir()
            except OSError:
                pass

        # 6. Invoke target adapter cleanup & source adapter restoration
        warnings: list[DiagnosticWarning] = []
        dst_adapter = adapters.get(journal.target_vendor)
        if dst_adapter is not None:
            warnings.extend(dst_adapter.cleanup_target_session(journal, force=force))

        if restore_source:
            src_adapter = adapters.get(journal.source_vendor)
            if src_adapter is not None:
                warnings.extend(
                    src_adapter.restore_source(
                        journal.source_disposition,
                        strict_db_restore=strict_db_restore,
                    )
                )

        # 7. Persist ROLLED_BACK terminal state in rollback.json & manifest.json
        journal.lifecycle_state = "ROLLED_BACK"
        atomic_write_0600(rb_path, journal.model_dump_json(indent=2) + "\n")

        for manifest_cand in (
            archive_dir / "manifest.json",
            Path(journal.workdir_realpath) / ".port_session" / journal.port_id / "manifest.json",
        ):
            try:
                if manifest_cand.is_file():
                    m_data = json.loads(manifest_cand.read_text(encoding="utf-8"))
                    if isinstance(m_data, dict):
                        m_data["rolled_back"] = True
                        atomic_write_0600(manifest_cand, json.dumps(m_data, indent=2) + "\n")
            except (OSError, json.JSONDecodeError):
                pass

        return journal, warnings
