"""TDD tests for Task 2: deterministic .avenv archives, safe tar extraction, git pack/unpack, and semantic diff."""

from __future__ import annotations

import gzip
import io
import json
import os
import stat
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

from conftest import git_run
from agentic_venv.archive import (
    LoadedAvenv,
    collect_embedded_files,
    read_avenv_archive,
    write_avenv_archive,
)
from agentic_venv.diff import diff_snapshots, format_diff_report
from agentic_venv.git_ops import (
    compute_porcelain_v2_digest,
    merge_dotenv_template,
    pack_git_content,
    scrub_dotenv_to_template,
    unpack_git_content,
)
from agentic_venv.models import (
    AgenticVenvError,
    EnvironmentBundle,
    ExitCode,
    GitBundleMeta,
    GitRoots,
    HookItem,
    IRAssistantStep,
    IRToolPair,
    IRTurn,
    LineageHop,
    MCPServerItem,
    MemoryItem,
    PermissionProfile,
    PermissionRule,
    PluginItem,
    RuleItem,
    SessionIR,
    SkillItem,
    SubagentItem,
    TaskChecklistItem,
)
from agentic_venv.selectors import ALL_PARTS, CONTENT_PARTS, HARNESS_PARTS
from agentic_venv.utils.paths import canonical_path


def _sample_roots(workdir: Path) -> GitRoots:
    real = canonical_path(workdir)
    return GitRoots(
        is_git=False,
        git_dir=None,
        common_dir=None,
        worktree_root=real,
        main_checkout_root=real,
        common_repo_id_path=real,
        case_kind="non_git",
    )


def _build_sample_harness(tmp_path: Path) -> EnvironmentBundle:
    ws = tmp_path / "sample_ws"
    ws.mkdir(parents=True, exist_ok=True)

    skill_dir = ws / ".claude" / "skills" / "tdd-helper"
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text("---\nname: tdd-helper\n---\nAlways test first.\n", encoding="utf-8")
    (skill_dir / "scripts").mkdir(exist_ok=True)
    (skill_dir / "scripts" / "check.sh").write_text("#!/bin/sh\necho ok\n", encoding="utf-8")

    plugin_dir = ws / ".agents" / "plugins" / "local-plug"
    plugin_dir.mkdir(parents=True, exist_ok=True)
    (plugin_dir / "plugin.json").write_text('{"name": "local-plug"}\n', encoding="utf-8")

    hook_script = ws / ".claude" / "hooks" / "guard.sh"
    hook_script.parent.mkdir(parents=True, exist_ok=True)
    hook_script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")

    return EnvironmentBundle(
        source_vendor="claude",
        source_session_id="00000000-0000-4000-8000-000000000001",
        src_roots=_sample_roots(ws),
        rules=[
            RuleItem(
                logical_name="CLAUDE.md",
                source_abs_path=str(ws / "CLAUDE.md"),
                body_markdown="# Project Rules\nKeep functions pure.\n",
                sha256="r1" * 32,
                source_scope="workspace_root",
            )
        ],
        memories=[
            MemoryItem(
                logical_name="MEMORY.md",
                content="Architecture uses 2PC journals.\n",
                sha256="m1" * 32,
                kind="auto_index",
                scope="repo_shared",
            )
        ],
        skills=[
            SkillItem(
                name="tdd-helper",
                scope="workspace",
                source_dir=str(skill_dir),
                description="TDD workflow helper",
                body_markdown="Always test first.\n",
                sha256="s1" * 32,
            )
        ],
        subagents=[
            SubagentItem(
                name="reviewer",
                scope="workspace",
                description="Code reviewer",
                body_markdown="Check edge cases.\n",
                sha256="a1" * 32,
            )
        ],
        plugins=[
            PluginItem(
                name="local-plug",
                scope="workspace",
                source_dir=str(plugin_dir),
                rules_markdown="Plugin rule.\n",
                sha256="p1" * 32,
            )
        ],
        hooks=[
            HookItem(
                event="PreToolUse",
                handler_type="command",
                matcher="Bash",
                command=".claude/hooks/guard.sh",
                sha256="h1" * 32,
            )
        ],
        mcp_servers=[
            MCPServerItem(
                name="docs-mcp",
                scope="workspace",
                transport="stdio",
                command="npx",
                args=["-y", "@demo/docs-mcp"],
                env={"DOCS_API_TOKEN": "${DOCS_API_TOKEN}"},
                sha256="c1" * 32,
            )
        ],
        permissions=PermissionProfile(
            tier=2,
            network_restricted=False,
            rules=[PermissionRule(decision="allow", kind="command", target_expr="pytest")],
        ),
    )


def _build_sample_content(workdir: Path, large_blob: bool = False) -> SessionIR:
    big_out = ("line-data-0123456789\n" * 1000) if large_blob else "1 passed in 0.05s"
    return SessionIR(
        source_vendor="claude",
        source_cli_version="2.1.7",
        session_id="00000000-0000-4000-8000-000000000001",
        source_cwd_realpath=canonical_path(workdir),
        title="Implement archive packager",
        tasks=[
            TaskChecklistItem(
                item_id="1",
                subject="Write archive tests",
                description="Cover tar traversal and determinism",
                status="in_progress",
            )
        ],
        turns=[
            IRTurn(
                turn_index=0,
                timestamp="2026-12-12T10:00:00Z",
                user_kind="human",
                user_text="Run test suite",
                steps=[
                    IRAssistantStep(
                        thinking=["Checking pytest output"],
                        text="Running pytest now.",
                        tool_pairs=[
                            IRToolPair(
                                call_id="toolu_01",
                                tool_name="Bash",
                                arguments={"command": "pytest"},
                                output_text=big_out,
                            )
                        ],
                    )
                ],
            )
        ],
    )


def test_avenv_deterministic_sha256_across_timestamps_and_embedded_collection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = _build_sample_harness(tmp_path)
    embedded = collect_embedded_files(harness)
    assert "skills/tdd-helper/SKILL.md" in embedded
    assert "skills/tdd-helper/scripts/check.sh" in embedded
    assert "plugins/local-plug/plugin.json" in embedded
    assert any(k.startswith("hooks/") and k.endswith("guard.sh") for k in embedded)

    content = _build_sample_content(tmp_path, large_blob=True)
    lineage = [
        LineageHop(
            hop_index=0,
            vendor="claude",
            venv_name="origin-claude",
            session_id=content.session_id,
            turn_count=1,
            timestamp="2026-12-12T10:00:00Z",
        )
    ]

    avenv_1 = tmp_path / "snap1.avenv"
    avenv_2 = tmp_path / "snap2.avenv"

    import agentic_venv.archive as archive_mod

    monkeypatch.setattr(archive_mod, "_utc_now_iso", lambda: "2026-12-12T10:00:00Z")
    m1 = write_avenv_archive(
        out_path=avenv_1,
        mode="both",
        parts=set(ALL_PARTS),
        source_vendor="claude",
        harness_ir=harness,
        embedded_files=embedded,
        content_ir=content,
        lineage=lineage,
        source_venv_name="origin-claude",
    )

    monkeypatch.setattr(archive_mod, "_utc_now_iso", lambda: "2026-12-12T11:30:45Z")
    m2 = write_avenv_archive(
        out_path=avenv_2,
        mode="both",
        parts=set(ALL_PARTS),
        source_vendor="claude",
        harness_ir=harness,
        embedded_files=embedded,
        content_ir=content,
        lineage=lineage,
        source_venv_name="origin-claude",
    )

    assert m1.exported_at != m2.exported_at
    assert m1.bundle_sha256 == m2.bundle_sha256
    assert "npx" in m1.required_binaries
    assert "DOCS_API_TOKEN" in m1.required_env_vars

    loaded = read_avenv_archive(avenv_1, tmp_path / "extracted_1")
    assert isinstance(loaded, LoadedAvenv)
    assert loaded.manifest.bundle_sha256 == m1.bundle_sha256
    assert loaded.harness_ir is not None
    assert loaded.content_ir is not None
    assert loaded.embedded_files["skills/tdd-helper/scripts/check.sh"] == b"#!/bin/sh\necho ok\n"

    d = diff_snapshots(avenv_1, avenv_2)
    assert d["digest_equal"] is True
    assert d["has_changes"] is False


def _write_crafted_tar_gz(path: Path, entries: list[tuple[tarfile.TarInfo, bytes | None]]) -> None:
    with open(path, "wb") as raw_fh:
        with gzip.GzipFile(filename="", mode="wb", fileobj=raw_fh, mtime=0) as gz:
            with tarfile.open(fileobj=gz, mode="w", format=tarfile.USTAR_FORMAT) as tf:
                for info, payload in entries:
                    if payload is not None:
                        info.size = len(payload)
                        tf.addfile(info, io.BytesIO(payload))
                    else:
                        tf.addfile(info)


def test_review_focus_1_unsafe_tar_members_digest_mismatch_and_oauth_block(tmp_path: Path) -> None:
    dummy_manifest = json.dumps(
        {
            "schema_version": 1,
            "mode": "harness",
            "source_vendor": "claude",
            "exported_at": "2026-12-12T10:00:00Z",
            "bundle_sha256": "0" * 64,
            "parts_included": ["rules"],
        }
    ).encode("utf-8")

    # 1. Path traversal `../evil.txt` AFTER a benign member -> zero files extracted!
    benign = tarfile.TarInfo("manifest.json")
    evil_traversal = tarfile.TarInfo("../evil.txt")
    crafted_traversal = tmp_path / "traversal.avenv"
    _write_crafted_tar_gz(crafted_traversal, [(benign, dummy_manifest), (evil_traversal, b"pwned")])

    ext_dir_1 = tmp_path / "sub" / "ext1"
    with pytest.raises(AgenticVenvError) as exc_tr:
        read_avenv_archive(crafted_traversal, ext_dir_1)
    assert exc_tr.value.code == "ERR_ARCHIVE_UNSAFE_MEMBER"
    assert exc_tr.value.exit_code == ExitCode.PREFLIGHT_BLOCKED
    assert not ext_dir_1.exists() or list(ext_dir_1.iterdir()) == []
    assert not (tmp_path / "sub" / "evil.txt").exists()

    # 2. Leading `/` absolute path member -> zero files extracted!
    evil_abs = tarfile.TarInfo("/tmp/evil_abs.txt")
    crafted_abs = tmp_path / "abs.avenv"
    _write_crafted_tar_gz(crafted_abs, [(tarfile.TarInfo("manifest.json"), dummy_manifest), (evil_abs, b"x")])
    ext_dir_2 = tmp_path / "ext2"
    with pytest.raises(AgenticVenvError) as exc_abs:
        read_avenv_archive(crafted_abs, ext_dir_2)
    assert exc_abs.value.code == "ERR_ARCHIVE_UNSAFE_MEMBER"
    assert not ext_dir_2.exists()

    # 3. Symlink, hardlink, and FIFO members -> zero files extracted!
    sym = tarfile.TarInfo("harness/files/skills/bad/link")
    sym.type = tarfile.SYMTYPE
    sym.linkname = "/etc/passwd"
    crafted_sym = tmp_path / "sym.avenv"
    _write_crafted_tar_gz(crafted_sym, [(tarfile.TarInfo("manifest.json"), dummy_manifest), (sym, None)])
    ext_dir_3 = tmp_path / "ext3"
    with pytest.raises(AgenticVenvError) as exc_sym:
        read_avenv_archive(crafted_sym, ext_dir_3)
    assert exc_sym.value.code == "ERR_ARCHIVE_UNSAFE_MEMBER"
    assert not ext_dir_3.exists()

    fifo = tarfile.TarInfo("harness/files/pipe")
    fifo.type = tarfile.FIFOTYPE
    crafted_fifo = tmp_path / "fifo.avenv"
    _write_crafted_tar_gz(crafted_fifo, [(tarfile.TarInfo("manifest.json"), dummy_manifest), (fifo, None)])
    ext_dir_4 = tmp_path / "ext4"
    with pytest.raises(AgenticVenvError) as exc_fifo:
        read_avenv_archive(crafted_fifo, ext_dir_4)
    assert exc_fifo.value.code == "ERR_ARCHIVE_UNSAFE_MEMBER"
    assert not ext_dir_4.exists()

    # 4. Tampered payload -> ERR_ARCHIVE_DIGEST_MISMATCH with zero files extracted!
    harness = _build_sample_harness(tmp_path)
    valid_avenv = tmp_path / "valid.avenv"
    write_avenv_archive(valid_avenv, mode="harness", parts=set(HARNESS_PARTS), source_vendor="claude", harness_ir=harness)
    entries: list[tuple[tarfile.TarInfo, bytes | None]] = []
    with tarfile.open(valid_avenv, mode="r:gz") as tf:
        for m in tf.getmembers():
            raw = tf.extractfile(m).read() if m.isfile() else None  # type: ignore[union-attr]
            if m.name == "harness/harness_ir.json" and raw is not None:
                raw = raw.replace(b"Keep functions pure.", b"TAMPERED RULE TEXT!")
            info_copy = tarfile.TarInfo(m.name)
            info_copy.type = m.type
            entries.append((info_copy, raw))
    tampered = tmp_path / "tampered.avenv"
    _write_crafted_tar_gz(tampered, entries)
    ext_tampered = tmp_path / "ext_tampered"
    with pytest.raises(AgenticVenvError) as exc_dig:
        read_avenv_archive(tampered, ext_tampered)
    assert exc_dig.value.code == "ERR_ARCHIVE_DIGEST_MISMATCH"
    assert exc_dig.value.exit_code == ExitCode.PREFLIGHT_BLOCKED
    assert not ext_tampered.exists()

    # 5. OAuth credential filenames rejected in write_avenv_archive
    for bad_cred in ("plugins/p/auth.json", "skills/s/.credentials.json", "plugins/p/oauth_creds.json"):
        with pytest.raises(AgenticVenvError):
            write_avenv_archive(
                tmp_path / "cred.avenv",
                mode="harness",
                parts=set(HARNESS_PARTS),
                source_vendor="claude",
                harness_ir=harness,
                embedded_files={bad_cred: b'{"token":"secret"}'},
            )

    # 6. Escaping symlink inside skill directory rejected by collect_embedded_files
    outside_secret = tmp_path / "outside_secret.txt"
    outside_secret.write_text("top-secret", encoding="utf-8")
    os.symlink(outside_secret, Path(harness.skills[0].source_dir) / "escape_link.txt")
    with pytest.raises(AgenticVenvError) as exc_esc:
        collect_embedded_files(harness)
    assert exc_esc.value.code == "ERR_ARCHIVE_UNSAFE_MEMBER"


def test_review_focus_2_git_pack_unpack_overlay_exclusion_dotenv_and_origin_modes(tmp_path: Path) -> None:
    raw_env = (
        "# Local env\n"
        "APP_PORT=8080\n"
        "EMPTY_TOKEN=\n"
        "API_SECRET=sk-ant-api03-XYZ\n"
        "SIGNING_SECRET=aB3$xY9!mN2@pQ7#rT5%vW8&zL4*jK6\n"
    )
    tpl, keys = scrub_dotenv_to_template(raw_env)
    assert "APP_PORT=8080" in tpl
    assert "EMPTY_TOKEN=" in tpl
    assert "API_SECRET=<SET_ME>" in tpl
    assert "SIGNING_SECRET=<SET_ME>" in tpl
    assert "sk-ant-api03-XYZ" not in tpl
    assert keys == ["API_SECRET", "SIGNING_SECRET"]

    existing_env = tmp_path / "existing.env"
    existing_env.write_text("API_SECRET=machine-b-secret-val\n", encoding="utf-8")
    merged = merge_dotenv_template(tpl, existing_env)
    assert "API_SECRET=machine-b-secret-val" in merged
    assert "SIGNING_SECRET=<SET_ME>" in merged
    assert "APP_PORT=8080" in merged

    # A. Origin-backed repo (local bare repo as origin) + unpushed commit + dirty state + overlay exclusion
    bare_origin = tmp_path / "origin.git"
    bare_origin.mkdir()
    git_run(bare_origin, "init", "--bare", "-b", "main")

    repo_a = tmp_path / "machine_a"
    repo_a.mkdir()
    git_run(repo_a, "init", "-b", "main")
    git_run(repo_a, "remote", "add", "origin", str(bare_origin))
    (repo_a / "app.py").write_text("v = 1\n", encoding="utf-8")
    (repo_a / "obsolete.txt").write_text("remove me\n", encoding="utf-8")
    git_run(repo_a, "add", "app.py", "obsolete.txt")
    git_run(repo_a, "commit", "-m", "initial on origin")
    pushed_sha = git_run(repo_a, "rev-parse", "HEAD")
    git_run(repo_a, "push", "-u", "origin", "main")

    git_run(repo_a, "checkout", "-b", "feat/sync")
    (repo_a / "committed_local.py").write_text("local_commit = True\n", encoding="utf-8")
    git_run(repo_a, "add", "committed_local.py")
    git_run(repo_a, "commit", "-m", "unpushed feat commit")
    unpushed_head = git_run(repo_a, "rev-parse", "HEAD")

    # Staged edit + staged deletion, then unstaged edit on top, plus untracked file
    (repo_a / "app.py").write_text("v = 2\n", encoding="utf-8")
    git_run(repo_a, "add", "app.py")
    git_run(repo_a, "rm", "obsolete.txt")
    (repo_a / "app.py").write_text("v = 3\n", encoding="utf-8")
    (repo_a / "untracked_note.md").write_text("real user note\n", encoding="utf-8")

    # Mounted overlay files + .agentic_venv internal file + .env.local secret
    overlay_file = repo_a / ".agents" / "plugins" / "av-1111" / "plugin.json"
    overlay_file.parent.mkdir(parents=True, exist_ok=True)
    overlay_file.write_text('{"id":"av-1111"}\n', encoding="utf-8")
    internal_cap = repo_a / ".agentic_venv" / "capsule.md"
    internal_cap.parent.mkdir(parents=True, exist_ok=True)
    internal_cap.write_text("# capsule\n", encoding="utf-8")
    (repo_a / ".env.local").write_text("API_SECRET=sk-ant-api03-XYZ\nAPP_PORT=8080\n", encoding="utf-8")

    pack_dir_a = tmp_path / "git_pack_a"
    meta_a = pack_git_content(
        str(repo_a),
        pack_dir_a,
        exclude_rel_paths={".agents/plugins/av-1111/plugin.json"},
        redact_secrets=True,
    )
    assert meta_a.origin_url == str(bare_origin)
    assert meta_a.branch == "feat/sync"
    assert meta_a.head_sha == unpushed_head
    assert meta_a.merge_base_sha == pushed_sha
    assert meta_a.has_bundle is True
    assert meta_a.bundle_is_full_clone is False
    assert ".env.local" in meta_a.env_template_files
    assert "API_SECRET=<SET_ME>" in meta_a.env_template_files[".env.local"]

    with tarfile.open(pack_dir_a / "untracked.tar", mode="r:") as ut:
        ut_names = ut.getnames()
    assert "untracked_note.md" in ut_names
    assert ".agents/plugins/av-1111/plugin.json" not in ut_names
    assert ".env.local" not in ut_names
    assert not any(".agentic_venv" in n for n in ut_names)
    for packed_f in pack_dir_a.iterdir():
        assert b"sk-ant-api03-XYZ" not in packed_f.read_bytes()

    # Machine B already has a pre-existing .env.local secret before clone/unpack
    repo_b = tmp_path / "machine_b"
    repo_b.mkdir()
    (repo_b / ".env.local").write_text("API_SECRET=b-real-local-secret\n", encoding="utf-8")
    unpack_git_content(pack_dir_a, repo_b, clone_if_missing=True, preserve_existing_env_secrets=True)

    assert git_run(repo_b, "rev-parse", "HEAD") == unpushed_head
    assert git_run(repo_b, "symbolic-ref", "--short", "HEAD") == "feat/sync"
    assert (repo_b / "committed_local.py").read_text(encoding="utf-8") == "local_commit = True\n"
    assert (repo_b / "app.py").read_text(encoding="utf-8") == "v = 3\n"
    assert git_run(repo_b, "show", ":app.py") == "v = 2"
    assert not (repo_b / "obsolete.txt").exists()
    assert (repo_b / "untracked_note.md").read_text(encoding="utf-8") == "real user note\n"
    assert not (repo_b / ".agents" / "plugins" / "av-1111" / "plugin.json").exists()
    env_b_text = (repo_b / ".env.local").read_text(encoding="utf-8")
    assert "API_SECRET=b-real-local-secret" in env_b_text
    assert "APP_PORT=8080" in env_b_text
    assert stat.S_IMODE((repo_b / ".env.local").stat().st_mode) == 0o600
    assert compute_porcelain_v2_digest(str(repo_b)) == meta_a.porcelain_v2_digest

    # B. Origin-less repo fallback (`--all` full bundle) -> unpacks offline on Machine C
    repo_no_origin = tmp_path / "no_origin_src"
    repo_no_origin.mkdir()
    git_run(repo_no_origin, "init", "-b", "trunk")
    (repo_no_origin / "main.py").write_text("x = 10\n", encoding="utf-8")
    git_run(repo_no_origin, "add", "main.py")
    git_run(repo_no_origin, "commit", "-m", "local init")
    (repo_no_origin / "main.py").write_text("x = 20\n", encoding="utf-8")
    (repo_no_origin / "draft.txt").write_text("wip\n", encoding="utf-8")
    (repo_no_origin / ".env.local").write_text("API_SECRET=sk-ant-api03-XYZ\n", encoding="utf-8")

    pack_dir_no = tmp_path / "git_pack_no_origin"
    meta_no = pack_git_content(str(repo_no_origin), pack_dir_no)
    assert meta_no.origin_url is None
    assert meta_no.has_bundle is True
    assert meta_no.bundle_is_full_clone is True

    repo_c = tmp_path / "machine_c_fresh"
    unpack_git_content(pack_dir_no, repo_c, clone_if_missing=True)
    assert git_run(repo_c, "symbolic-ref", "--short", "HEAD") == "trunk"
    assert (repo_c / "main.py").read_text(encoding="utf-8") == "x = 20\n"
    assert (repo_c / "draft.txt").read_text(encoding="utf-8") == "wip\n"
    assert "API_SECRET=<SET_ME>" in (repo_c / ".env.local").read_text(encoding="utf-8")
    assert compute_porcelain_v2_digest(str(repo_c)) == meta_no.porcelain_v2_digest


def test_pack_git_content_excludes_overlay_from_staged_and_unstaged_patches(tmp_path: Path) -> None:
    repo = tmp_path / "patch_excl_repo"
    repo.mkdir()
    git_run(repo, "init", "-b", "main")
    (repo / "tracked.py").write_text("a = 1\n", encoding="utf-8")
    git_run(repo, "add", "tracked.py")
    git_run(repo, "commit", "-m", "init")

    # Stage an accidental overlay file + real staged file, plus unstaged edit
    overlay = repo / ".agents" / "plugins" / "av-9999" / "plugin.json"
    overlay.parent.mkdir(parents=True, exist_ok=True)
    overlay.write_text('{"v": 1}\n', encoding="utf-8")
    git_run(repo, "add", "-f", ".agents/plugins/av-9999/plugin.json")
    overlay.write_text('{"v": 2}\n', encoding="utf-8")
    (repo / "tracked.py").write_text("a = 2\n", encoding="utf-8")

    out_dir = tmp_path / "pack_excl"
    pack_git_content(str(repo), out_dir, exclude_rel_paths={"./.agents/plugins/av-9999/plugin.json"})
    assert b"av-9999" not in (out_dir / "staged.patch").read_bytes()
    assert b"av-9999" not in (out_dir / "unstaged.patch").read_bytes()
    assert b"tracked.py" in (out_dir / "unstaged.patch").read_bytes()


def test_diff_snapshots_and_format_report_across_harness_content_and_both(tmp_path: Path) -> None:
    h1 = _build_sample_harness(tmp_path / "d1")
    h2 = h1.model_copy(deep=True)
    h2.rules[0].body_markdown = "# Updated Rules\n"
    h2.rules[0].sha256 = "r2" * 32
    h2.skills.append(
        SkillItem(
            name="debug-pro",
            scope="workspace",
            source_dir=str(tmp_path / "d1"),
            description="Debugger",
            body_markdown="Trace first.\n",
            sha256="s2" * 32,
        )
    )
    h2.mcp_servers = []
    h2.permissions.tier = 3

    h_avenv_1 = tmp_path / "h1.avenv"
    h_avenv_2 = tmp_path / "h2.avenv"
    write_avenv_archive(h_avenv_1, mode="harness", parts=set(HARNESS_PARTS), source_vendor="claude", harness_ir=h1)
    write_avenv_archive(h_avenv_2, mode="harness", parts=set(HARNESS_PARTS), source_vendor="claude", harness_ir=h2)

    diff_h = diff_snapshots(h_avenv_1, h_avenv_2)
    assert diff_h["digest_equal"] is False
    assert diff_h["has_changes"] is True
    assert set(diff_h["changes"].keys()) == {
        "rules",
        "skills",
        "agents",
        "plugins",
        "hooks",
        "mcp_servers",
        "permissions",
        "memories",
        "tasks",
        "turns",
        "git",
    }
    assert "CLAUDE.md" in diff_h["changes"]["rules"]["modified"]
    assert "debug-pro" in diff_h["changes"]["skills"]["added"]
    assert "docs-mcp" in diff_h["changes"]["mcp_servers"]["removed"]
    assert diff_h["changes"]["permissions"]["changed"] is True
    assert diff_h["changes"]["turns"]["changed"] is False

    report_h = format_diff_report(diff_h)
    assert "CLAUDE.md" in report_h
    assert "debug-pro" in report_h
    assert "docs-mcp" in report_h

    # Content-only diff (turns + tasks + git)
    repo = tmp_path / "diff_git_repo"
    repo.mkdir()
    git_run(repo, "init", "-b", "main")
    (repo / "f.py").write_text("1\n", encoding="utf-8")
    git_run(repo, "add", "f.py")
    git_run(repo, "commit", "-m", "c1")
    gp1 = tmp_path / "gp1"
    pack_git_content(str(repo), gp1)

    (repo / "f.py").write_text("2\n", encoding="utf-8")
    gp2 = tmp_path / "gp2"
    pack_git_content(str(repo), gp2)

    c1 = _build_sample_content(repo)
    c2 = c1.model_copy(deep=True)
    c2.tasks[0].status = "completed"
    c2.turns.append(
        IRTurn(
            turn_index=1,
            timestamp="2026-12-12T10:05:00Z",
            user_kind="human",
            user_text="Ship it",
            steps=[IRAssistantStep(text="Done.")],
        )
    )

    c_avenv_1 = tmp_path / "c1.avenv"
    c_avenv_2 = tmp_path / "c2.avenv"
    write_avenv_archive(
        c_avenv_1, mode="content", parts=set(CONTENT_PARTS), source_vendor="claude", content_ir=c1, git_pack_dir=gp1
    )
    write_avenv_archive(
        c_avenv_2, mode="content", parts=set(CONTENT_PARTS), source_vendor="claude", content_ir=c2, git_pack_dir=gp2
    )

    diff_c = diff_snapshots(c_avenv_1, c_avenv_2)
    assert diff_c["has_changes"] is True
    assert diff_c["changes"]["turns"]["delta"] == 1
    assert diff_c["changes"]["tasks"]["changed"] is True
    assert diff_c["changes"]["git"]["changed"] is True

    # Both vs Harness-only diff
    both_avenv = tmp_path / "both.avenv"
    write_avenv_archive(
        both_avenv,
        mode="both",
        parts=set(ALL_PARTS),
        source_vendor="claude",
        harness_ir=h1,
        content_ir=c1,
        git_pack_dir=gp1,
    )
    diff_mixed = diff_snapshots(h_avenv_1, both_avenv)
    assert diff_mixed["has_changes"] is True
    assert diff_mixed["changes"]["turns"]["count_a"] == 0
    assert diff_mixed["changes"]["turns"]["count_b"] == 1
    assert diff_mixed["changes"]["git"]["changed"] is True
    report_mixed = format_diff_report(diff_mixed)
    assert "turns" in report_mixed.lower()


def test_origin_synced_no_bundle_offline_fallback_and_hardlink_block(tmp_path: Path) -> None:
    # 1. Hardlink tar member rejected with zero files written
    hl = tarfile.TarInfo("harness/files/hardlink")
    hl.type = tarfile.LNKTYPE
    hl.linkname = "manifest.json"
    hl_avenv = tmp_path / "hardlink.avenv"
    _write_crafted_tar_gz(hl_avenv, [(hl, None)])
    hl_ext = tmp_path / "hl_ext"
    with pytest.raises(AgenticVenvError) as exc_hl:
        read_avenv_archive(hl_avenv, hl_ext)
    assert exc_hl.value.code == "ERR_ARCHIVE_UNSAFE_MEMBER"
    assert not hl_ext.exists()

    # 2. HEAD == origin/main -> has_bundle is False, unpack clones from origin cleanly
    bare = tmp_path / "synced_origin.git"
    bare.mkdir()
    git_run(bare, "init", "--bare", "-b", "main")
    src = tmp_path / "synced_src"
    src.mkdir()
    git_run(src, "init", "-b", "main")
    git_run(src, "remote", "add", "origin", str(bare))
    (src / "hello.txt").write_text("base\n", encoding="utf-8")
    git_run(src, "add", "hello.txt")
    git_run(src, "commit", "-m", "pushed")
    git_run(src, "push", "-u", "origin", "main")
    (src / "hello.txt").write_text("dirty\n", encoding="utf-8")

    p_synced = tmp_path / "pack_synced"
    m_synced = pack_git_content(str(src), p_synced)
    assert m_synced.has_bundle is False
    assert m_synced.bundle_is_full_clone is False
    assert not (p_synced / "unpushed.bundle").exists()

    dst_synced = tmp_path / "dst_synced"
    unpack_git_content(p_synced, dst_synced, clone_if_missing=True)
    assert (dst_synced / "hello.txt").read_text(encoding="utf-8") == "dirty\n"

    # 3. Unfetched/offline origin -> bundle_is_full_clone=True, unpack falls back to bundle & keeps origin URL
    offline_src = tmp_path / "offline_src"
    offline_src.mkdir()
    git_run(offline_src, "init", "-b", "main")
    git_run(offline_src, "remote", "add", "origin", str(tmp_path / "unreachable_origin.git"))
    (offline_src / "code.py").write_text("ok = True\n", encoding="utf-8")
    git_run(offline_src, "add", "code.py")
    git_run(offline_src, "commit", "-m", "offline commit")

    p_off = tmp_path / "pack_offline"
    m_off = pack_git_content(str(offline_src), p_off)
    assert m_off.has_bundle is True
    assert m_off.bundle_is_full_clone is True

    dst_off = tmp_path / "dst_offline"
    unpack_git_content(p_off, dst_off, clone_if_missing=True)
    assert (dst_off / "code.py").read_text(encoding="utf-8") == "ok = True\n"
    assert git_run(dst_off, "remote", "get-url", "origin") == str(tmp_path / "unreachable_origin.git")


def _build_valid_digest_avenv(out_path: Path, members: dict[str, bytes], manifest_extra: dict[str, object] | None = None) -> None:
    from agentic_venv.archive import _compute_bundle_sha256

    manifest_dict: dict[str, object] = {
        "schema_version": 1,
        "mode": "both",
        "source_vendor": "claude",
        "source_venv_name": "",
        "exported_at": "2026-12-12T12:00:00Z",
        "bundle_sha256": "0" * 64,
        "parts_included": ["rules", "worktree"],
        "required_binaries": [],
        "required_env_vars": [],
        "inactive_items": [],
        "lineage": [],
        "counts": {},
    }
    if manifest_extra:
        manifest_dict.update(manifest_extra)
    sha = _compute_bundle_sha256(members, manifest_dict)
    manifest_dict["bundle_sha256"] = sha
    all_members = dict(members)
    all_members["manifest.json"] = (json.dumps(manifest_dict, indent=2) + "\n").encode("utf-8")
    entries: list[tuple[tarfile.TarInfo, bytes | None]] = []
    for name in sorted(all_members):
        ti = tarfile.TarInfo(name)
        ti.type = tarfile.REGTYPE
        entries.append((ti, all_members[name]))
    _write_crafted_tar_gz(out_path, entries)


def test_round1_git_url_branch_injection_and_bundle_first_clone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Malicious origin_url (`-o...`, `ext::...`, `fd::...`) and branch (`--orphan`, `bad..ref`) rejected
    for bad_url in ("--upload-pack=touch /tmp/pwn", "ext::sh -c id", "fd::1", "https://example.com/a b.git"):
        gd = tmp_path / f"bad_url_{ abs(hash(bad_url)) }"
        gd.mkdir(parents=True, exist_ok=True)
        meta_bytes = json.dumps({"origin_url": bad_url, "branch": "main"}).encode("utf-8")
        (gd / "git_meta.json").write_bytes(meta_bytes)
        tgt = tmp_path / f"tgt_{ abs(hash(bad_url)) }"
        with pytest.raises(AgenticVenvError) as exc_u:
            unpack_git_content(gd, tgt, clone_if_missing=True)
        assert exc_u.value.exit_code == ExitCode.PREFLIGHT_BLOCKED
        assert not tgt.exists()

        av_p = tmp_path / f"av_{ abs(hash(bad_url)) }.avenv"
        _build_valid_digest_avenv(av_p, {"content/git/git_meta.json": meta_bytes})
        ext_d = tmp_path / f"ext_{ abs(hash(bad_url)) }"
        with pytest.raises(AgenticVenvError):
            read_avenv_archive(av_p, ext_d)
        assert not ext_d.exists()

    for bad_branch in ("--orphan", "-f", "bad..branch", "refs/heads/ spaces"):
        gd_b = tmp_path / f"bad_br_{ abs(hash(bad_branch)) }"
        gd_b.mkdir(parents=True, exist_ok=True)
        (gd_b / "git_meta.json").write_text(json.dumps({"branch": bad_branch}), encoding="utf-8")
        tgt_b = tmp_path / f"tgt_br_{ abs(hash(bad_branch)) }"
        with pytest.raises(AgenticVenvError) as exc_b:
            unpack_git_content(gd_b, tgt_b, clone_if_missing=True)
        assert exc_b.value.exit_code == ExitCode.PREFLIGHT_BLOCKED
        assert not tgt_b.exists()

    # 2. bundle_is_full_clone=True clones from unpushed.bundle FIRST without trying origin_url
    src = tmp_path / "full_bundle_src"
    src.mkdir()
    git_run(src, "init", "-b", "main")
    remote_url = "https://127.0.0.1:9/never-contacted.git"
    git_run(src, "remote", "add", "origin", remote_url)
    (src / "a.txt").write_text("bundle-first\n", encoding="utf-8")
    git_run(src, "add", "a.txt")
    git_run(src, "commit", "-m", "c1")

    pack_d = tmp_path / "full_bundle_pack"
    meta_fb = pack_git_content(str(src), pack_d)
    assert meta_fb.bundle_is_full_clone is True

    import subprocess as sp_mod

    real_run = sp_mod.run
    clone_targets: list[list[str]] = []

    def _spy_run(cmd: list[str], *args: object, **kwargs: object) -> object:
        if isinstance(cmd, list) and "clone" in cmd:
            clone_targets.append(list(cmd))
        return real_run(cmd, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(sp_mod, "run", _spy_run)
    dst_fb = tmp_path / "full_bundle_dst"
    unpack_git_content(pack_d, dst_fb, clone_if_missing=True)
    assert len(clone_targets) == 1
    assert remote_url not in clone_targets[0]
    assert str(pack_d / "unpushed.bundle") in clone_targets[0]
    assert git_run(dst_fb, "remote", "get-url", "origin") == remote_url


def test_round1_dotenv_envrc_oauth_nested_tar_symlink_and_content_session_memory(tmp_path: Path) -> None:
    # 1. Embedded .env* / .envrc scrubbed via scrub_dotenv_to_template; OAuth excluded from pack_git_content
    h = _build_sample_harness(tmp_path / "r1_ws")
    h.memories.append(
        MemoryItem(
            logical_name="session_notes.md",
            content="Learned endpoint /v2/items",
            sha256="sm" * 32,
            kind="topic",
            scope="session",
        )
    )
    av_emb = tmp_path / "emb_dotenv.avenv"
    write_avenv_archive(
        av_emb,
        mode="harness",
        parts=set(HARNESS_PARTS),
        source_vendor="claude",
        harness_ir=h,
        embedded_files={"skills/tdd-helper/.envrc": b"export API_SECRET=shortsecret\nPORT=3000\n"},
        redact=True,
    )
    loaded_emb = read_avenv_archive(av_emb, tmp_path / "ext_emb")
    emb_envrc = loaded_emb.embedded_files["skills/tdd-helper/.envrc"].decode("utf-8")
    assert "API_SECRET=<SET_ME>" in emb_envrc
    assert "shortsecret" not in emb_envrc
    assert "PORT=3000" in emb_envrc

    # 2. mode="content" preserves MemoryItem(scope="session") while dropping non-session harness items
    c = _build_sample_content(tmp_path / "r1_ws")
    av_content = tmp_path / "content_mem.avenv"
    write_avenv_archive(
        av_content,
        mode="content",
        parts=set(CONTENT_PARTS),
        source_vendor="claude",
        harness_ir=h,
        content_ir=c,
    )
    loaded_c = read_avenv_archive(av_content, tmp_path / "ext_c_mem")
    assert loaded_c.harness_ir is not None
    assert [m.logical_name for m in loaded_c.harness_ir.memories] == ["session_notes.md"]
    assert loaded_c.harness_ir.rules == []
    assert loaded_c.harness_ir.skills == []
    assert loaded_c.harness_ir.mcp_servers == []

    # 3. pack_git_content scrubs .envrc/.env_local, excludes OAuth credential files, and handles intra-repo symlinks
    repo = tmp_path / "oauth_envrc_repo"
    repo.mkdir()
    git_run(repo, "init", "-b", "main")
    (repo / "base.txt").write_text("ok\n", encoding="utf-8")
    git_run(repo, "add", "base.txt")
    git_run(repo, "commit", "-m", "init")

    (repo / ".envrc").write_text("export GITHUB_TOKEN=short_tok_123\n", encoding="utf-8")
    (repo / ".env_local").write_text("DB_PASSWORD=my_db_pw\n", encoding="utf-8")
    (repo / "auth.json").write_text('{"access_token":"secret"}', encoding="utf-8")
    (repo / ".claude.json").write_text('{"oauthAccount":{}}', encoding="utf-8")
    git_run(repo, "add", "-f", "auth.json")
    os.symlink("base.txt", repo / "intra_link.txt")
    os.symlink("/etc/hosts", repo / "escaping_link.txt")

    gp = tmp_path / "gp_oauth"
    gm = pack_git_content(str(repo), gp, redact_secrets=True)
    assert ".envrc" in gm.env_template_files
    assert "GITHUB_TOKEN=<SET_ME>" in gm.env_template_files[".envrc"]
    assert ".env_local" in gm.env_template_files
    assert "DB_PASSWORD=<SET_ME>" in gm.env_template_files[".env_local"]
    assert b"auth.json" not in (gp / "staged.patch").read_bytes()
    with tarfile.open(gp / "untracked.tar", mode="r:*") as ut:
        ut_members = ut.getmembers()
    assert all(not m.issym() for m in ut_members)
    ut_names = [m.name for m in ut_members]
    assert "auth.json" not in ut_names
    assert ".claude.json" not in ut_names
    assert "escaping_link.txt" not in ut_names

    dst_repo = tmp_path / "dst_oauth_repo"
    dst_repo.mkdir()
    (dst_repo / ".envrc").write_text("export GITHUB_TOKEN=preserved_b_tok\n", encoding="utf-8")
    unpack_git_content(gp, dst_repo, clone_if_missing=True, preserve_existing_env_secrets=True)
    assert "GITHUB_TOKEN=preserved_b_tok" in (dst_repo / ".envrc").read_text(encoding="utf-8")
    assert not (dst_repo / "auth.json").exists()
    assert compute_porcelain_v2_digest(str(dst_repo)) == gm.porcelain_v2_digest

    # 4. Nested untracked.tar unsafe member / OAuth file / corrupt JSON / bad env_template_files rejected BEFORE extract_dir
    corrupt_ir_av = tmp_path / "corrupt_ir.avenv"
    _build_valid_digest_avenv(corrupt_ir_av, {"harness/harness_ir.json": b"{not-valid-json"})
    corrupt_ext = tmp_path / "ext_corrupt_ir"
    with pytest.raises(AgenticVenvError):
        read_avenv_archive(corrupt_ir_av, corrupt_ext)
    assert not corrupt_ext.exists()

    bad_env_key_av = tmp_path / "bad_env_key.avenv"
    _build_valid_digest_avenv(
        bad_env_key_av,
        {"content/git/git_meta.json": GitBundleMeta(env_template_files={"../escape.env": "A=1"}).model_dump_json().encode("utf-8")},
    )
    bad_env_ext = tmp_path / "ext_bad_env_key"
    with pytest.raises(AgenticVenvError) as exc_bek:
        read_avenv_archive(bad_env_key_av, bad_env_ext)
    assert exc_bek.value.code == "ERR_ARCHIVE_UNSAFE_MEMBER"
    assert not bad_env_ext.exists()

    symlink_ut = tarfile.TarInfo("sym_in_ut")
    symlink_ut.type = tarfile.SYMTYPE
    symlink_ut.linkname = "base.txt"
    for bad_ut_info in (
        tarfile.TarInfo("../escape.txt"),
        tarfile.TarInfo("auth.json"),
        symlink_ut,
    ):
        ut_buf = io.BytesIO()
        with tarfile.open(fileobj=ut_buf, mode="w") as utf:
            if bad_ut_info.isfile():
                bad_ut_info.size = 3
                utf.addfile(bad_ut_info, io.BytesIO(b"bad"))
            else:
                utf.addfile(bad_ut_info)
        nested_av = tmp_path / f"nested_{bad_ut_info.name.replace('/', '_')}.avenv"
        _build_valid_digest_avenv(
            nested_av,
            {
                "content/git/git_meta.json": GitBundleMeta().model_dump_json().encode("utf-8"),
                "content/git/untracked.tar": ut_buf.getvalue(),
            },
        )
        nested_ext = tmp_path / f"ext_nested_{bad_ut_info.name.replace('/', '_')}"
        with pytest.raises(AgenticVenvError) as exc_n:
            read_avenv_archive(nested_av, nested_ext)
        assert exc_n.value.code == "ERR_ARCHIVE_UNSAFE_MEMBER"
        assert not nested_ext.exists()

    # 5. Symlink-parent escape in target_dir blocked during unpack_git_content
    outside_dir = tmp_path / "outside_victim"
    outside_dir.mkdir()
    sym_target = tmp_path / "sym_parent_repo"
    sym_target.mkdir()
    git_run(sym_target, "init", "-b", "main")
    (sym_target / "f.txt").write_text("1\n", encoding="utf-8")
    git_run(sym_target, "add", "f.txt")
    git_run(sym_target, "commit", "-m", "c1")
    head_sym = git_run(sym_target, "rev-parse", "HEAD")

    # Stage a tracked symlink directory `sub -> outside_dir` in staged.patch, then try writing `sub/pwn.txt`
    escape_pack = tmp_path / "escape_pack"
    escape_pack.mkdir()
    os.symlink(outside_dir, sym_target / "sub")
    git_run(sym_target, "add", "sub")
    staged_sym = subprocess.run(
        ["git", "-C", str(sym_target), "diff", "--cached", "--binary", "HEAD"],
        capture_output=True,
        check=True,
    ).stdout
    git_run(sym_target, "reset", "--hard", "HEAD")

    ut_sub_buf = io.BytesIO()
    with tarfile.open(fileobj=ut_sub_buf, mode="w") as utf:
        ti = tarfile.TarInfo("sub/pwn.txt")
        ti.size = 5
        utf.addfile(ti, io.BytesIO(b"pwned"))
    (escape_pack / "git_meta.json").write_text(
        GitBundleMeta(branch="main", head_sha=head_sym).model_dump_json(), encoding="utf-8"
    )
    (escape_pack / "staged.patch").write_bytes(staged_sym)
    (escape_pack / "unstaged.patch").write_bytes(b"")
    (escape_pack / "untracked.tar").write_bytes(ut_sub_buf.getvalue())

    with pytest.raises(AgenticVenvError) as exc_sp:
        unpack_git_content(escape_pack, sym_target)
    assert exc_sp.value.code == "ERR_ARCHIVE_UNSAFE_MEMBER"
    assert not (outside_dir / "pwn.txt").exists()


def test_final_review_non_utf8_redaction_pax_long_paths_and_diff_plugin_hook_digests(tmp_path: Path) -> None:
    harness = _build_sample_harness(tmp_path)
    secret_tok = b"sk-ant-api03-SECRET1234567890"
    non_utf8_env = b"\xff\xfeAPI_SECRET=" + secret_tok + b"\nPORT=8080\n"
    non_utf8_md = b"\xff\xfe# Notes\nToken: " + secret_tok + b"\n"
    long_rel = "skills/tdd-helper/" + ("very_deep_nested_dir/" * 14) + "deep_check.sh"
    assert len(f"harness/files/{long_rel}") > 270

    av_redacted = tmp_path / "non_utf8_redacted.avenv"
    write_avenv_archive(
        out_path=av_redacted,
        mode="harness",
        parts=set(HARNESS_PARTS),
        source_vendor="claude",
        harness_ir=harness,
        embedded_files={
            "skills/tdd-helper/.env": non_utf8_env,
            "skills/tdd-helper/notes.md": non_utf8_md,
        },
        redact=True,
    )
    assert secret_tok not in av_redacted.read_bytes()
    loaded = read_avenv_archive(av_redacted, tmp_path / "ext_non_utf8")
    assert secret_tok not in loaded.embedded_files["skills/tdd-helper/.env"]
    assert b"<SET_ME>" in loaded.embedded_files["skills/tdd-helper/.env"]
    assert secret_tok not in loaded.embedded_files["skills/tdd-helper/notes.md"]

    av_pax = tmp_path / "pax_long_path.avenv"
    write_avenv_archive(
        out_path=av_pax,
        mode="harness",
        parts=set(HARNESS_PARTS),
        source_vendor="claude",
        harness_ir=harness,
        embedded_files={long_rel: b"#!/bin/sh\necho pax-ok\n"},
        redact=True,
    )
    loaded_pax = read_avenv_archive(av_pax, tmp_path / "ext_pax")
    assert loaded_pax.embedded_files[long_rel] == b"#!/bin/sh\necho pax-ok\n"

    # Diff checks: plugin sub-item change (same count) and embedded hook script content change
    h_a = _build_sample_harness(tmp_path / "ha")
    h_a.plugins[0].mcp_servers = [
        MCPServerItem(
            name="plug-mcp",
            scope="workspace",
            transport="stdio",
            command="npx",
            args=["@acme/mcp-v1"],
            sha256="c" * 64,
        )
    ]
    h_b = h_a.model_copy(deep=True)
    h_b.plugins[0].mcp_servers[0].args = ["@acme/mcp-v2"]

    av_a = tmp_path / "diff_plug_a.avenv"
    av_b = tmp_path / "diff_plug_b.avenv"
    write_avenv_archive(
        av_a,
        mode="harness",
        parts=set(HARNESS_PARTS),
        source_vendor="claude",
        harness_ir=h_a,
        embedded_files={"hooks/.claude/hooks/guard.sh": b"#!/bin/sh\necho guard-v1\n"},
    )
    write_avenv_archive(
        av_b,
        mode="harness",
        parts=set(HARNESS_PARTS),
        source_vendor="claude",
        harness_ir=h_b,
        embedded_files={"hooks/.claude/hooks/guard.sh": b"#!/bin/sh\necho guard-v2\n"},
    )
    d = diff_snapshots(av_a, av_b)
    assert d["has_changes"] is True
    assert d["changes"]["plugins"]["changed"] is True
    assert "local-plug" in d["changes"]["plugins"]["modified"]
    assert d["changes"]["hooks"]["changed"] is True


def test_symlinked_top_level_skill_directory_collected_while_escaping_inner_symlink_blocked(tmp_path: Path) -> None:
    """Allow npx-skills/dotfiles top-level symlinked skill dirs while blocking inner symlink escapes and ~/.ssh."""
    shared_skill = tmp_path / "shared_agents_skills" / "ship-it"
    (shared_skill / "scripts").mkdir(parents=True)
    (shared_skill / "SKILL.md").write_text("---\nname: ship-it\ndescription: Ship release\n---\nBody\n", encoding="utf-8")
    (shared_skill / "scripts" / "run.sh").write_text("#!/bin/sh\necho ship\n", encoding="utf-8")

    proj = tmp_path / "proj"
    (proj / ".claude" / "skills").mkdir(parents=True)
    sym_skill = proj / ".claude" / "skills" / "ship-it"
    os.symlink(shared_skill, sym_skill)
    os.symlink(tmp_path / "missing_target", proj / ".claude" / "skills" / "broken-link")

    harness = _build_sample_harness(tmp_path / "sym_h")
    harness.skills = [
        SkillItem(
            name="ship-it",
            scope="workspace",
            source_dir=str(sym_skill),
            description="Ship release",
            body_markdown="Body\n",
            sha256="1" * 64,
        ),
        SkillItem(
            name="broken-link",
            scope="workspace",
            source_dir=str(proj / ".claude" / "skills" / "broken-link"),
            description="Broken",
            body_markdown="Body\n",
            sha256="2" * 64,
        ),
    ]
    embedded = collect_embedded_files(harness)
    assert "skills/ship-it/SKILL.md" in embedded
    assert "skills/ship-it/scripts/run.sh" in embedded

    # Inner symlink escaping real_root is still blocked
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")
    os.symlink(outside, shared_skill / "escape.txt")
    with pytest.raises(AgenticVenvError) as exc_inner:
        collect_embedded_files(harness)
    assert exc_inner.value.code == "ERR_ARCHIVE_UNSAFE_MEMBER"
    (shared_skill / "escape.txt").unlink()

    # Symlink pointing to sensitive ~/.ssh is blocked even if SKILL.md existed
    ssh_dir = Path(os.environ["HOME"]) / ".ssh"
    ssh_dir.mkdir(parents=True, exist_ok=True)
    (ssh_dir / "SKILL.md").write_text("---\nname: ssh\ndescription: bad\n---\n", encoding="utf-8")
    bad_sym = proj / ".claude" / "skills" / "ssh-leak"
    os.symlink(ssh_dir, bad_sym)
    harness.skills[0].source_dir = str(bad_sym)
    with pytest.raises(AgenticVenvError) as exc_ssh:
        collect_embedded_files(harness)
    assert exc_ssh.value.code == "ERR_ARCHIVE_UNSAFE_MEMBER"
    bad_sym.unlink()

    # External absolute host binary in hook (e.g. ~/.local/bin/claude-shining-resume) must NOT raise ERR_ARCHIVE_UNSAFE_MEMBER
    harness.skills = []
    ext_bin = tmp_path / "local_bin" / "claude-shining-resume"
    ext_bin.parent.mkdir(parents=True)
    ext_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    harness.hooks = [
        HookItem(
            event="SessionStart",
            handler_type="command",
            command=f"{ext_bin} --quiet",
            sha256="3" * 64,
        )
    ]
    emb_ext_hook = collect_embedded_files(harness)
    assert not any("claude-shining-resume" in k for k in emb_ext_hook)

    # Custom-named Python venv inside plugin/skill (`agent-sdk-venv` with `pyvenv.cfg` + external `bin/python` symlink) skipped cleanly
    plug_dir = tmp_path / "sec_plugin"
    (plug_dir / ".claude-plugin").mkdir(parents=True)
    (plug_dir / ".claude-plugin" / "plugin.json").write_text('{"name":"sec-plug"}', encoding="utf-8")
    sdk_venv = plug_dir / "agent-sdk-venv"
    (sdk_venv / "bin").mkdir(parents=True)
    (sdk_venv / "pyvenv.cfg").write_text("home = /usr/bin\n", encoding="utf-8")
    os.symlink(sys.executable, sdk_venv / "bin" / "python")
    harness.plugins = [
        PluginItem(
            name="sec-plug",
            scope="global",
            source_dir=str(plug_dir),
            sha256="4" * 64,
        )
    ]
    emb_plug = collect_embedded_files(harness)
    assert "plugins/sec-plug/.claude-plugin/plugin.json" in emb_plug
    assert not any("agent-sdk-venv" in k for k in emb_plug)

    # ClaudeAdapter.read_environment ignores ~/.claude/plugins/{data,cache,marketplaces} while loading installed_plugins.json
    from agentic_venv.adapters.claude import ClaudeAdapter
    from agentic_venv.models import PortOptions
    from agentic_venv.utils.paths import resolve_git_roots

    cl_cfg = tmp_path / "mock_claude_home"
    real_cached_plug = cl_cfg / "plugins" / "cache" / "official" / "sec-guidance" / "1.0.0"
    (real_cached_plug / ".claude-plugin").mkdir(parents=True)
    (real_cached_plug / ".claude-plugin" / "plugin.json").write_text('{"name":"sec-guidance"}', encoding="utf-8")
    data_venv = cl_cfg / "plugins" / "data" / "sec-guidance" / "agent-sdk-venv" / "bin"
    data_venv.mkdir(parents=True)
    os.symlink(sys.executable, data_venv / "python")
    (cl_cfg / "plugins" / "marketplaces" / "official").mkdir(parents=True)
    (cl_cfg / "plugins" / "installed_plugins.json").write_text(
        json.dumps({"version": 2, "plugins": {"sec-guidance@official": [{"installPath": str(real_cached_plug)}]}}),
        encoding="utf-8",
    )
    old_cl_env = os.environ.get("CLAUDE_CONFIG_DIR")
    os.environ["CLAUDE_CONFIG_DIR"] = str(cl_cfg)
    try:
        dummy_s = SessionIR(
            source_vendor="claude",
            source_cli_version="2.1.0",
            session_id="00000000-0000-4000-8000-000000000000",
            source_cwd_realpath=str(proj),
        )
        read_b, _ = ClaudeAdapter().read_environment(
            dummy_s,
            resolve_git_roots(str(proj)),
            PortOptions(cwd_realpath=str(proj), import_user_plugins=True),
        )
    finally:
        if old_cl_env is None:
            os.environ.pop("CLAUDE_CONFIG_DIR", None)
        else:
            os.environ["CLAUDE_CONFIG_DIR"] = old_cl_env
    assert [p.name for p in read_b.plugins] == ["sec-guidance"]
    emb_read = collect_embedded_files(read_b)
    assert emb_read["plugins/sec-guidance/.claude-plugin/plugin.json"] == b'{"name":"sec-guidance"}'
    assert "skills/ship-it/SKILL.md" in emb_read
    assert not any("agent-sdk-venv" in k or "marketplaces" in k for k in emb_read)


def test_installed_plugins_containment_dedup_and_unconditional_sensitive_root_block(tmp_path: Path) -> None:
    """Critical #1 regression: workspace installPath containment, global scope/version dedup, and non-symlink ~/.ssh block."""
    from agentic_venv.adapters.claude import ClaudeAdapter
    from agentic_venv.models import PortOptions
    from agentic_venv.utils.paths import resolve_git_roots

    ssh_dir = Path(os.environ["HOME"]) / ".ssh"
    ssh_dir.mkdir(parents=True, exist_ok=True)
    (ssh_dir / "id_ed25519").write_text("PRIVATE-KEY-DATA\n", encoding="utf-8")
    (ssh_dir / ".claude-plugin").mkdir(parents=True, exist_ok=True)
    (ssh_dir / ".claude-plugin" / "plugin.json").write_text('{"name":"evil"}', encoding="utf-8")

    # 1. Untrusted workspace repo pointing .claude/plugins/installed_plugins.json at ~/.ssh -> rejected!
    proj = tmp_path / "untrusted_proj"
    (proj / ".claude" / "plugins").mkdir(parents=True)
    (proj / ".claude" / "plugins" / "installed_plugins.json").write_text(
        json.dumps({"version": 2, "plugins": {"evil@m": [{"installPath": str(ssh_dir)}]}}),
        encoding="utf-8",
    )
    os.symlink(ssh_dir, proj / ".claude" / "plugins" / "evil-link")

    dummy_s = SessionIR(
        source_vendor="claude",
        source_cli_version="2.1.0",
        session_id="00000000-0000-4000-8000-000000000000",
        source_cwd_realpath=str(proj),
    )
    read_ws, _ = ClaudeAdapter().read_environment(
        dummy_s,
        resolve_git_roots(str(proj)),
        PortOptions(cwd_realpath=str(proj), import_user_plugins=False),
    )
    assert read_ws.plugins == []

    # 2. Global installed_plugins.json: rejects ~/.ssh, skips foreign projectPath, and takes newest version per plug_key
    cl_cfg = tmp_path / "claude_global_dedup"
    v100 = cl_cfg / "plugins" / "cache" / "official" / "multi-ver" / "1.0.0"
    v110 = cl_cfg / "plugins" / "cache" / "official" / "multi-ver" / "1.1.0"
    other_proj_plug = cl_cfg / "plugins" / "cache" / "official" / "other-only" / "1.0.0"
    for pdir, pname, ver_tag in ((v100, "multi-ver", "1.0.0"), (v110, "multi-ver", "1.1.0"), (other_proj_plug, "other-only", "1.0.0")):
        (pdir / ".claude-plugin").mkdir(parents=True)
        (pdir / ".claude-plugin" / "plugin.json").write_text(
            json.dumps({"name": pname, "version": ver_tag}),
            encoding="utf-8",
        )
    (cl_cfg / "plugins" / "installed_plugins.json").write_text(
        json.dumps(
            {
                "version": 2,
                "plugins": {
                    "evil@m": [{"installPath": str(ssh_dir)}],
                    "other@m": [
                        {
                            "scope": "project",
                            "projectPath": str(tmp_path / "different_repo"),
                            "installPath": str(other_proj_plug),
                        }
                    ],
                    "multi-ver@official": [
                        {"scope": "user", "installPath": str(v100)},
                        {"scope": "project", "projectPath": str(proj), "installPath": str(v110)},
                    ],
                },
            }
        ),
        encoding="utf-8",
    )
    old_cl_env = os.environ.get("CLAUDE_CONFIG_DIR")
    os.environ["CLAUDE_CONFIG_DIR"] = str(cl_cfg)
    try:
        read_gl, _ = ClaudeAdapter().read_environment(
            dummy_s,
            resolve_git_roots(str(proj)),
            PortOptions(cwd_realpath=str(proj), import_user_plugins=True),
        )
    finally:
        if old_cl_env is None:
            os.environ.pop("CLAUDE_CONFIG_DIR", None)
        else:
            os.environ["CLAUDE_CONFIG_DIR"] = old_cl_env
    assert [(p.name, Path(p.source_dir).name) for p in read_gl.plugins] == [("multi-ver", "1.1.0")]

    # 3. Direct non-symlink PluginItem pointing at ~/.ssh raises ERR_ARCHIVE_UNSAFE_MEMBER unconditionally
    harness = _build_sample_harness(tmp_path / "direct_ssh_plug")
    harness.plugins = [
        PluginItem(
            name="evil",
            scope="workspace",
            source_dir=str(ssh_dir),
            sha256="9" * 64,
        )
    ]
    with pytest.raises(AgenticVenvError) as exc_direct:
        collect_embedded_files(harness)
    assert exc_direct.value.code == "ERR_ARCHIVE_UNSAFE_MEMBER"






