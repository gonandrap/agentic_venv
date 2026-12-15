"""TDD test suite for cross-vendor environment translators (SPEC-02 §§2-7, ARCH-01 §6).

Covers rules_memory, skills_plugins, mcp_permissions, and hooks across all 6 vendor pairs,
using real temporary directories, real Git repositories/worktrees, and real subprocess
execution of generated Shim A, Reverse Shim B, and Codex linked-worktree gate scripts.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import tomlkit

from conftest import git_run
from agentic_venv.models import (
    EnvironmentBundle,
    GitRoots,
    HookItem,
    MCPServerItem,
    MemoryItem,
    PermissionProfile,
    PermissionRule,
    PluginItem,
    PortIds,
    PortOptions,
    PortSessionError,
    RollbackJournalV2,
    RuleItem,
    SkillItem,
    SourceDispositionJournal,
    SubagentItem,
    TaskChecklistItem,
    VendorId,
    WorktreeJournal,
)
from agentic_venv.transactions import TransactionManager
from agentic_venv.translators.hooks import translate_hooks
from agentic_venv.translators.mcp_permissions import (
    map_model_and_effort,
    translate_mcp_and_permissions,
)
from agentic_venv.translators.rules_memory import translate_rules_and_memories
from agentic_venv.translators.skills_plugins import compile_skills_subagents_plugins
from agentic_venv.utils.frontmatter import parse_frontmatter
from agentic_venv.utils.paths import (
    canonical_path,
    encode_claude_project_slug,
    resolve_git_roots,
)


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _make_ids(
    hex_tok: str = "4f2a",
    port_uuid: str = "0193b5e2-7c40-7a11-9b88-4f2a1c90e3d1",
    target_session_id: str = "a4d98c2e-5b11-4f88-93c0-112233445566",
) -> PortIds:
    return PortIds(
        port_uuid=port_uuid,
        hex_token=hex_tok,
        port_id=f"ps-{hex_tok}",
        agy_pv_id=f"pv-{hex_tok}",
        agy_pu_id=f"pu-{hex_tok}",
        target_session_id=target_session_id,
    )


def _init_git_repo(repo_dir: Path) -> tuple[Path, GitRoots]:
    repo_dir.mkdir(parents=True, exist_ok=True)
    git_run(repo_dir, "init", "-b", "main")
    (repo_dir / "README.md").write_text("# Test Repo\n", encoding="utf-8")
    git_run(repo_dir, "add", "README.md")
    git_run(repo_dir, "commit", "-m", "init")
    real_repo = Path(canonical_path(repo_dir))
    return real_repo, resolve_git_roots(str(real_repo))


def _make_tx(
    tmp_path: Path,
    ids: PortIds,
    src: VendorId,
    dst: VendorId,
    workdir: Path,
) -> TransactionManager:
    archive_root = Path(os.environ["HOME"]) / ".port_session" / "archives" / ids.port_uuid
    tx = TransactionManager(archive_root, ids)
    journal = RollbackJournalV2(
        port_uuid=ids.port_uuid,
        port_id=ids.port_id,
        created_at="2026-12-11T00:00:00Z",
        source_vendor=src,
        target_vendor=dst,
        workdir_realpath=canonical_path(workdir),
        git_worktree=WorktreeJournal(mode="in-place", is_git=True, main_checkout_root=canonical_path(workdir)),
        source_disposition=SourceDispositionJournal(
            session_id="src-sess-001",
            source_cwd_realpath=canonical_path(workdir),
            mode="keep",
            backup_dir=str(archive_root / "source_backup"),
            target_session_id=ids.target_session_id,
        ),
    )
    tx.initialize(journal)
    return tx


def _base_bundle(
    src: VendorId,
    roots: GitRoots,
    session_id: str = "31f3f224-f440-41ac-9244-b27ff054116d",
) -> EnvironmentBundle:
    return EnvironmentBundle(
        source_vendor=src,
        source_session_id=session_id,
        src_roots=roots,
    )


# ---------------------------------------------------------------------------
# 1. Rules & Memory Translator Tests (SPEC-02 §§2-3)
# ---------------------------------------------------------------------------


def test_at_import_hop_limit_cycle_guard_and_external_materialization(tmp_path: Path) -> None:
    ext_file = tmp_path / "outside_shared.md"
    ext_file.write_text("Shared rule with token=sk-ant-api03-abcdefghijklmnopqrstuvwx1234\n", encoding="utf-8")

    repo, roots = _init_git_repo(tmp_path / "repo")
    # Cycle: cyc_a.md <-> cyc_b.md
    (repo / "cyc_a.md").write_text("From A: @cyc_b.md\n", encoding="utf-8")
    (repo / "cyc_b.md").write_text("From B: @cyc_a.md\n", encoding="utf-8")
    # 5-hop chain: h1 -> h2 -> h3 -> h4 -> h5 (hop 5 must NOT expand)
    (repo / "h5.md").write_text("BEYOND_HOP_4_SECRET_MARKER\n", encoding="utf-8")
    (repo / "h4.md").write_text("Hop4 -> @h5.md\n", encoding="utf-8")
    (repo / "h3.md").write_text("Hop3 -> @h4.md\n", encoding="utf-8")
    (repo / "h2.md").write_text("Hop2 -> @h3.md\n", encoding="utf-8")
    (repo / "h1.md").write_text("Hop1 -> @h2.md\n", encoding="utf-8")

    root_body = (
        "# Root Rules\n"
        "Code block ignored:\n"
        "```\n@../outside_shared.md\n```\n"
        "Inline ignored: `@../outside_shared.md`\n"
        "Real external: @../outside_shared.md\n"
        "Cycle test: @cyc_a.md\n"
        "Hop test: @h1.md\n"
    )
    claude_md = repo / "CLAUDE.md"
    claude_md.write_text(root_body, encoding="utf-8")

    bundle = _base_bundle("claude", roots)
    bundle.rules = [
        RuleItem(
            logical_name="CLAUDE.md",
            source_abs_path=str(claude_md),
            body_markdown=root_body,
            sha256=_sha(root_body),
            source_scope="workspace_root",
        )
    ]

    # Port to agy: external @../ must be materialized in-repo with zero @../ left in .agents/rules/
    ids = _make_ids("4f2a")
    tx = _make_tx(tmp_path, ids, "claude", "agy", repo)
    opts = PortOptions(cwd_realpath=str(repo))
    res_agy = translate_rules_and_memories(bundle, "agy", roots, str(repo), ids, tx, opts)
    warn_codes = {w.code for w in res_agy.warnings}
    assert {"WARN_EXTERNAL_IMPORT_MATERIALIZED", "WARN_RULE_IMPORT_CYCLE_BROKEN"} <= warn_codes

    agy_rule = (repo / ".agents/rules/ps-4f2a-claude-root.md").read_text(encoding="utf-8")
    _, agy_body = parse_frontmatter(agy_rule)
    # Only the fenced/inline code spans still contain literal @../outside_shared.md; real import points to .port_session
    assert "@.port_session/ps-4f2a/inlined/" in agy_body
    inlined_files = list((repo / ".port_session/ps-4f2a/inlined").glob("*.md"))
    assert len(inlined_files) == 1
    assert "[REDACTED:" in inlined_files[0].read_text(encoding="utf-8")

    # Port to codex: @imports are inlined up to 4 hops, stopping before h5.md
    ids_cx = _make_ids("5a1b")
    tx_cx = _make_tx(tmp_path, ids_cx, "claude", "codex", repo)
    (repo / "AGENTS.md").write_text("# Existing Agents\n", encoding="utf-8")
    res_cx = translate_rules_and_memories(bundle, "codex", roots, str(repo), ids_cx, tx_cx, opts)
    assert {"WARN_EXTERNAL_IMPORT_MATERIALIZED", "WARN_RULE_IMPORT_CYCLE_BROKEN"} <= {w.code for w in res_cx.warnings}
    l3_cfg = tomlkit.parse((Path(os.environ["CODEX_HOME"]) / "ps-5a1b.config.toml").read_text(encoding="utf-8"))
    dev_instr = str(l3_cfg["developer_instructions"])
    assert "Hop4" in dev_instr
    assert "BEYOND_HOP_4_SECRET_MARKER" not in dev_instr


def test_rules_six_pairs_globs_24kb_split_fence_idempotency_and_codex_traps(tmp_path: Path) -> None:
    # 1. claude -> agy: >24KB split, CLAUDE.local.md, child subdir glob, brace glob expansion
    repo1, roots1 = _init_git_repo(tmp_path / "r_claude_agy")
    big_sections = "\n\n".join(
        f"## Section {i}\n" + ("Rule guidance line for deterministic H2 splitting.\n" * 45)
        for i in range(14)
    )
    assert len(big_sections.encode("utf-8")) > 25_000
    b1 = _base_bundle("claude", roots1)
    b1.rules = [
        RuleItem(
            logical_name="CLAUDE.md",
            source_abs_path=str(repo1 / "CLAUDE.md"),
            body_markdown=big_sections,
            sha256=_sha(big_sections),
            source_scope="workspace_root",
        ),
        RuleItem(
            logical_name="CLAUDE.local.md",
            source_abs_path=str(repo1 / "CLAUDE.local.md"),
            body_markdown="Local preference: use uv.\n",
            sha256=_sha("Local preference"),
            source_scope="workspace_local",
        ),
        RuleItem(
            logical_name="packages/api/CLAUDE.md",
            source_abs_path=str(repo1 / "packages/api/CLAUDE.md"),
            rel_dir="packages/api",
            body_markdown="API service rules.\n",
            sha256=_sha("API"),
            source_scope="workspace_subdir",
        ),
        RuleItem(
            logical_name=".claude/rules/frontend.md",
            source_abs_path=str(repo1 / ".claude/rules/frontend.md"),
            body_markdown="Use strict TypeScript.\n",
            sha256=_sha("TS"),
            source_scope="modular",
            trigger="glob",
            globs=["src/**/*.{ts,tsx}"],
        ),
    ]
    ids1 = _make_ids("1111")
    tx1 = _make_tx(tmp_path, ids1, "claude", "agy", repo1)
    res1 = translate_rules_and_memories(b1, "agy", roots1, str(repo1), ids1, tx1, PortOptions(cwd_realpath=str(repo1)))
    assert "WARN_AGY_RULE_SPLIT_24KB" in {w.code for w in res1.warnings}
    parts = sorted((repo1 / ".agents/rules").glob("ps-1111-claude-root-part*.md"))
    assert len(parts) >= 2
    for pt in parts:
        assert len(pt.read_bytes()) <= 22_000
        fm, _ = parse_frontmatter(pt.read_text(encoding="utf-8"))
        assert fm["trigger"] == "always_on" and fm["description"]

    fe_fm, _ = parse_frontmatter((repo1 / ".agents/rules/ps-1111-frontend.md").read_text(encoding="utf-8"))
    assert fe_fm["trigger"] == "glob"
    assert fe_fm["globs"] == "**/src/**/*.ts, **/src/**/*.tsx"
    sub_fm, _ = parse_frontmatter((repo1 / ".agents/rules/ps-1111-sub-packages-api.md").read_text(encoding="utf-8"))
    assert sub_fm["globs"] == "**/packages/api/**"

    # 2. agy -> claude: Tier-3 source/session fence idempotency + model_decision/manual -> skills + quoted paths
    repo2, roots2 = _init_git_repo(tmp_path / "r_agy_claude")
    (repo2 / "AGENTS.md").write_text("# Agents\n", encoding="utf-8")
    (repo2 / "GEMINI.md").write_text("# Gemini\n", encoding="utf-8")
    b2 = _base_bundle("agy", roots2, session_id="agy-conv-99")
    b2.rules = [
        RuleItem(
            logical_name="AGENTS.md",
            source_abs_path=str(repo2 / "AGENTS.md"),
            body_markdown="# Agents\n",
            sha256=_sha("# Agents"),
            source_scope="workspace_root",
        ),
        RuleItem(
            logical_name="GEMINI.md",
            source_abs_path=str(repo2 / "GEMINI.md"),
            body_markdown="# Gemini\n",
            sha256=_sha("# Gemini"),
            source_scope="workspace_root",
        ),
        RuleItem(
            logical_name="ts-style",
            source_abs_path=str(repo2 / ".agents/rules/ts-style.md"),
            body_markdown="Always type return values.\n",
            sha256=_sha("ts"),
            source_scope="modular",
            trigger="glob",
            globs=["**/src/**/*.ts, **/src/**/*.tsx"],
        ),
        RuleItem(
            logical_name="db-migrations",
            source_abs_path=str(repo2 / ".agents/rules/db-migrations.md"),
            body_markdown="Run alembic check.\n",
            sha256=_sha("db"),
            source_scope="modular",
            trigger="model_decision",
            description="When modifying SQLAlchemy models or migrations",
        ),
        RuleItem(
            logical_name="release-cut",
            source_abs_path=str(repo2 / ".agents/rules/release-cut.md"),
            body_markdown="Tag release.\n",
            sha256=_sha("rel"),
            source_scope="modular",
            trigger="manual",
            description="Manual release checklist",
        ),
    ]
    ids2a = _make_ids("222a")
    tx2a = _make_tx(tmp_path, ids2a, "agy", "claude", repo2)
    res2a = translate_rules_and_memories(b2, "claude", roots2, str(repo2), ids2a, tx2a, PortOptions(cwd_realpath=str(repo2)))
    assert "WARN_RULE_MODEL_DECISION_TO_SKILL" in {w.code for w in res2a.warnings}
    assert (repo2 / ".claude/skills/ps-222a-db-migrations/SKILL.md").is_file()
    rel_fm, _ = parse_frontmatter((repo2 / ".claude/skills/ps-222a-release-cut/SKILL.md").read_text(encoding="utf-8"))
    assert rel_fm["disable-model-invocation"] is True
    raw_ts_rule = (repo2 / ".claude/rules/ps-222a-ts-style.md").read_text(encoding="utf-8")
    assert '  - "src/**/*.ts"' in raw_ts_rule

    # Re-port same source+session with a new port_id -> replaces fence in CLAUDE.local.md instead of duplicating!
    ids2b = _make_ids("222b", port_uuid="0193b5e2-7c40-7a11-9b88-222b1c90e3d1")
    tx2b = _make_tx(tmp_path, ids2b, "agy", "claude", repo2)
    translate_rules_and_memories(b2, "claude", roots2, str(repo2), ids2b, tx2b, PortOptions(cwd_realpath=str(repo2)))
    local_md = (repo2 / "CLAUDE.local.md").read_text(encoding="utf-8")
    assert local_md.count("BEGIN PORT-SESSION:") == 1
    assert "PORT-SESSION:ps-222b source=agy session=agy-conv-99" in local_md

    # 3. agy/claude -> codex: 0-byte AGENTS.override.md mute trap + >32 KiB cap + glob rule routing index
    repo3, roots3 = _init_git_repo(tmp_path / "r_to_codex")
    (repo3 / "AGENTS.override.md").write_text("   \n", encoding="utf-8")
    (repo3 / "AGENTS.md").write_text("x" * 35_000, encoding="utf-8")
    b3 = _base_bundle("agy", roots3)
    b3.rules = [
        RuleItem(
            logical_name="GEMINI.md",
            source_abs_path=str(repo3 / "GEMINI.md"),
            body_markdown="Gemini workspace instructions.\n",
            sha256=_sha("gem"),
            source_scope="workspace_root",
        ),
        RuleItem(
            logical_name="api-glob",
            source_abs_path=str(repo3 / ".agents/rules/api.md"),
            body_markdown="Validate payloads.\n",
            sha256=_sha("api"),
            source_scope="modular",
            trigger="glob",
            globs=["src/api/**/*.py"],
        ),
    ]
    ids3 = _make_ids("3333")
    tx3 = _make_tx(tmp_path, ids3, "agy", "codex", repo3)
    res3 = translate_rules_and_memories(b3, "codex", roots3, str(repo3), ids3, tx3, PortOptions(cwd_realpath=str(repo3)))
    w3 = {w.code for w in res3.warnings}
    assert {"WARN_CODEX_EMPTY_OVERRIDE_MUTES_AGENTS_MD", "WARN_CODEX_GLOB_RULES_INDEXED", "WARN_CODEX_DOC_CAP_RAISED"} <= w3
    assert (repo3 / ".port_session/ps-3333/rules/api-glob.md").is_file()

    # 4. codex -> claude & codex -> agy with non-empty AGENTS.override.md
    repo4, roots4 = _init_git_repo(tmp_path / "r_codex_src")
    (repo4 / "AGENTS.md").write_text("Base agents\n", encoding="utf-8")
    b4 = _base_bundle("codex", roots4)
    b4.rules = [
        RuleItem(
            logical_name="AGENTS.md",
            source_abs_path=str(repo4 / "AGENTS.md"),
            body_markdown="Base agents\n",
            sha256=_sha("base"),
            source_scope="workspace_root",
        ),
        RuleItem(
            logical_name="AGENTS.override.md",
            source_abs_path=str(repo4 / "AGENTS.override.md"),
            body_markdown="Override rules win!\n",
            sha256=_sha("ov"),
            source_scope="workspace_local",
        ),
    ]
    ids4c = _make_ids("444c")
    tx4c = _make_tx(tmp_path, ids4c, "codex", "claude", repo4)
    res4c = translate_rules_and_memories(b4, "claude", roots4, str(repo4), ids4c, tx4c, PortOptions(cwd_realpath=str(repo4)))
    assert "WARN_CODEX_OVERRIDE_APPLIED" in {w.code for w in res4c.warnings}
    assert not (repo4 / ".claude/rules/ps-444c-codex-agents.md").exists()
    assert "Override rules win!" in (repo4 / "CLAUDE.local.md").read_text(encoding="utf-8")

    ids4a = _make_ids("444a", port_uuid="0193b5e2-7c40-7a11-9b88-444a1c90e3d1")
    tx4a = _make_tx(tmp_path, ids4a, "codex", "agy", repo4)
    res4a = translate_rules_and_memories(b4, "agy", roots4, str(repo4), ids4a, tx4a, PortOptions(cwd_realpath=str(repo4)))
    assert "WARN_AGY_BOTH_AGENTS_AND_OVERRIDE_ACTIVE" in {w.code for w in res4a.warnings}
    assert (repo4 / ".agents/rules/ps-444a-codex-override.md").is_file()


def test_memory_firewall_pagination_capacity_tasks_and_plans_all_pairs(tmp_path: Path) -> None:
    repo, roots = _init_git_repo(tmp_path / "mem_repo")
    many_links = "\n".join(
        f"- [Topic {i}](topic_{i:03d}.md) — Detailed architectural memory entry number {i}"
        for i in range(260)
    )
    bundle = _base_bundle("claude", roots)
    bundle.memories = [
        MemoryItem(
            logical_name="MEMORY.md",
            content=many_links,
            sha256=_sha(many_links),
            kind="auto_index",
            scope="repo_shared",
        ),
        MemoryItem(
            logical_name="topic_000.md",
            content="Topic zero details.\n",
            sha256=_sha("t0"),
            kind="topic",
            scope="repo_shared",
        ),
        MemoryItem(
            logical_name="global_claude",
            content="My secret global note sk-ant-api03-abcdefghijklmnopqrstuvwx9999\n",
            sha256=_sha("glob"),
            kind="global",
            scope="global",
        ),
    ]
    bundle.tasks = [
        TaskChecklistItem(item_id="1", subject="Write tests", status="completed"),
        TaskChecklistItem(item_id="2", subject="Implement translator", status="in_progress", blocked_by=["1"]),
    ]
    bundle.plan_markdown = "# Implementation Plan\n1. Step one\n"

    # 1. claude -> agy with default include_global_memory="off": global excluded; MEMORY.md rewritten & paginated <=22KB
    ids_agy = _make_ids("6a11")
    tx_agy = _make_tx(tmp_path, ids_agy, "claude", "agy", repo)
    res_agy = translate_rules_and_memories(bundle, "agy", roots, str(repo), ids_agy, tx_agy, PortOptions(cwd_realpath=str(repo)))
    assert "WARN_MEMORY_INDEX_PAGINATED" in {w.code for w in res_agy.warnings}
    mem_rule = repo / ".agents/rules/ps-6a11-memory.md"
    assert mem_rule.is_file() and len(mem_rule.read_bytes()) <= 22_000
    assert f"{canonical_path(repo)}/.port_session/ps-6a11/memory/topic_000.md" in mem_rule.read_text(encoding="utf-8")
    assert (repo / ".port_session/ps-6a11/memory/overflow-index.md").is_file()
    assert "- [/] Implement translator" in (repo / ".port_session/ps-6a11/artifacts/task.md").read_text(encoding="utf-8")
    assert (repo / ".port_session/ps-6a11/artifacts/implementation_plan.md").is_file()
    assert not (Path(os.environ["HOME"]) / ".gemini/config/plugins/pu-6a11").exists()

    # 2. Global memory ephemeral -> agy (pu-<hex>/rules/AGENTS.md outside repo!) and fenced -> agy (above Gemini heading)
    ids_ep = _make_ids("6a12", port_uuid="0193b5e2-7c40-7a11-9b88-6a121c90e3d1")
    tx_ep = _make_tx(tmp_path, ids_ep, "claude", "agy", repo)
    opts_ep = PortOptions(cwd_realpath=str(repo), include_global_memory="ephemeral")
    res_ep = translate_rules_and_memories(bundle, "agy", roots, str(repo), ids_ep, tx_ep, opts_ep)
    pu_rules = Path(os.environ["HOME"]) / ".gemini/config/plugins/pu-6a12/rules/AGENTS.md"
    assert pu_rules.is_file()
    assert "[REDACTED:" in pu_rules.read_text(encoding="utf-8")
    assert any("pu-6a12" in p for p in res_ep.ephemeral_paths)

    gem_global = Path(os.environ["HOME"]) / ".gemini/GEMINI.md"
    gem_global.write_text("# User Preamble\n\n## Gemini Added Memories\n- bullet 1\n", encoding="utf-8")
    ids_fn = _make_ids("6a13", port_uuid="0193b5e2-7c40-7a11-9b88-6a131c90e3d1")
    tx_fn = _make_tx(tmp_path, ids_fn, "claude", "agy", repo)
    opts_fn = PortOptions(cwd_realpath=str(repo), include_global_memory="fenced", persist_global_memory=True, yes=True)
    translate_rules_and_memories(bundle, "agy", roots, str(repo), ids_fn, tx_fn, opts_fn)
    gem_txt = gem_global.read_text(encoding="utf-8")
    assert gem_txt.index("BEGIN PORT-SESSION:ps-6a13") < gem_txt.index("## Gemini Added Memories")

    # 3. agy/codex -> claude: tasks/<target_session_id>/*.json, plans/ps-<hex>-plan.md, & >187-line MEMORY.md overflow
    claude_dir = Path(os.environ["CLAUDE_CONFIG_DIR"])
    slug = encode_claude_project_slug(roots.common_repo_id_path)[:200]
    mem_dir = claude_dir / "projects" / slug / "memory"
    mem_dir.mkdir(parents=True, exist_ok=True)
    full_mem_md = mem_dir / "MEMORY.md"
    orig_190_lines = "\n".join(f"- Existing line {i}" for i in range(190)) + "\n"
    full_mem_md.write_text(orig_190_lines, encoding="utf-8")

    b_agy = _base_bundle("agy", roots)
    b_agy.memories = [
        MemoryItem(
            logical_name="walkthrough.md",
            content="Verified auth flow and database pooling.\n",
            sha256=_sha("wt"),
            kind="walkthrough",
            scope="session",
        )
    ]
    b_agy.tasks = bundle.tasks
    b_agy.plan_markdown = bundle.plan_markdown

    ids_cl = _make_ids("6c11", target_session_id="99887766-5544-4321-8765-abcdef012345")
    tx_cl = _make_tx(tmp_path, ids_cl, "agy", "claude", repo)
    res_cl = translate_rules_and_memories(b_agy, "claude", roots, str(repo), ids_cl, tx_cl, PortOptions(cwd_realpath=str(repo)))
    assert "WARN_CLAUDE_MEMORY_MD_AT_CAPACITY" in {w.code for w in res_cl.warnings}
    # MEMORY.md left untouched!
    assert full_mem_md.read_text(encoding="utf-8") == orig_190_lines
    ptr_rule = (repo / ".claude/rules/ps-6c11-memory-pointer.md").read_text(encoding="utf-8")
    assert len(ptr_rule.encode("utf-8")) <= 4_000
    assert "@~/" not in ptr_rule and "@../" not in ptr_rule
    assert (repo / ".port_session/ps-6c11/memory/agy-context.md").is_file()

    task_files = sorted((claude_dir / "tasks" / ids_cl.target_session_id).glob("*.json"))
    assert len(task_files) == 2
    t1_data = json.loads(task_files[0].read_text(encoding="utf-8"))
    assert t1_data["status"] == "completed" and "2" in t1_data["blocks"]
    assert (claude_dir / "plans/ps-6c11-plan.md").is_file()


# ---------------------------------------------------------------------------
# 2. Skills, Subagents, & Plugins Translator Tests (SPEC-02 §4)
# ---------------------------------------------------------------------------


def test_skills_symlink_escape_frontmatter_shell_rewrite_subagents_and_plugins(tmp_path: Path) -> None:
    outside_secret = tmp_path / "host_passwd.txt"
    outside_secret.write_text("root:x:0:0\n", encoding="utf-8")

    repo, roots = _init_git_repo(tmp_path / "sk_repo")
    # Skill 1: has external symlink -> MUST BE BLOCKED!
    evil_dir = repo / ".claude/skills/evil-skill"
    evil_dir.mkdir(parents=True)
    (evil_dir / "SKILL.md").write_text("---\nname: evil-skill\ndescription: bad\n---\nBody\n", encoding="utf-8")
    os.symlink(outside_secret, evil_dir / "leak.txt")

    # Skill 2: valid Claude skill with $ARGUMENTS, !`cmd`, vendor frontmatter, and >23.5KB body
    good_dir = repo / ".claude/skills/Deploy_Preview"
    (good_dir / "scripts").mkdir(parents=True)
    (good_dir / "scripts/helper.sh").write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
    long_tail = "\n\n".join(
        f"## Step {i}\n" + ("Detailed deployment verification instructions line.\n" * 42)
        for i in range(13)
    )
    good_body = f"Deploy branch $1 with $ARGUMENTS.\nCurrent branch: !`git branch --show-current`\n\n{long_tail}"
    (good_dir / "SKILL.md").write_text(good_body, encoding="utf-8")

    bundle = _base_bundle("claude", roots)
    bundle.skills = [
        SkillItem(
            name="evil-skill",
            scope="workspace",
            source_dir=str(evil_dir),
            description="bad",
            body_markdown="Body\n",
            sha256=_sha("evil"),
        ),
        SkillItem(
            name="Deploy_Preview",
            scope="workspace",
            source_dir=str(good_dir),
            description="",
            body_markdown=good_body,
            sha256=_sha(good_body),
            extra_frontmatter={"context": "fork", "allowed-tools": "Bash"},
        ),
        SkillItem(
            name="global-only-skill",
            scope="global",
            source_dir=str(tmp_path / "nonexistent_global"),
            description="Global helper",
            body_markdown="Global skill body\n",
            sha256=_sha("g"),
        ),
    ]
    bundle.subagents = [
        SubagentItem(
            name="research",  # Collides with agy reserved name -> claude-research!
            scope="workspace",
            description="Deep codebase investigator",
            body_markdown="Investigate modules carefully.\n",
            sha256=_sha("res"),
            tools=None,
            disallowed_tools=["Write", "Bash"],
            model="opus",
            permission_mode="plan",
        )
    ]
    bundle.memories = [
        MemoryItem(
            logical_name="notes.md",
            content="Prior subagent findings.\n",
            sha256=_sha("submem"),
            agent_name="research",
            kind="subagent",
            scope="subagent_project",
        )
    ]
    bundle.plugins = [
        PluginItem(
            name="team-kit",
            scope="workspace",
            source_dir=str(repo / "plugins/team-kit"),
            rules_markdown="# Team Plugin Rules\nAlways run linter.\n",
            sha256=_sha("plug"),
        )
    ]

    ids = _make_ids("7777")
    tx = _make_tx(tmp_path, ids, "claude", "agy", repo)
    res = compile_skills_subagents_plugins(bundle, "agy", roots, ids, tx, PortOptions(cwd_realpath=str(repo)))
    codes = {w.code for w in res.warnings}
    assert {
        "ERR_SKILL_EXTERNAL_SYMLINK_BLOCKED",
        "WARN_SKILL_FRONTMATTER_STRIPPED",
        "WARN_SKILL_DYNAMIC_SHELL_REWRITTEN",
        "WARN_AGY_SKILL_BODY_PAGINATED",
    } <= codes
    assert not (repo / ".agents/skills/evil-skill").exists()
    assert not (Path(os.environ["HOME"]) / ".gemini/config/skills/global-only-skill").exists()

    sk_path = repo / ".agents/skills/deploy-preview/SKILL.md"
    assert sk_path.is_file() and len(sk_path.read_bytes()) <= 23_500
    sk_fm, sk_b = parse_frontmatter(sk_path.read_text(encoding="utf-8"))
    assert sk_fm["name"] == "deploy-preview"
    assert "context" not in sk_fm and "allowed-tools" not in sk_fm
    assert "<user-provided arguments>" in sk_b
    assert "(run command `git branch --show-current` first and use its output)" in sk_b
    assert (repo / ".agents/skills/deploy-preview/references/extended-instructions.md").is_file()
    assert (repo / ".agents/skills/deploy-preview/scripts/helper.sh").is_file()

    # Subagent: renamed claude-research, model: inherit, explicit tools without write_file/run_command/manage_task
    ag_path = repo / ".agents/agents/claude-research.md"
    assert ag_path.is_file()
    ag_fm, ag_b = parse_frontmatter(ag_path.read_text(encoding="utf-8"))
    assert ag_fm["model"] == "inherit"
    assert ag_fm["subagent"] is True and ag_fm["mainAgent"] is False
    assert ag_fm["commandExecutionPolicy"] == "sandbox"
    assert "read_file" in ag_fm["tools"] and "edit_file" in ag_fm["tools"]
    assert "write_file" not in ag_fm["tools"] and "run_command" not in ag_fm["tools"]
    assert ".port_session/ps-7777/agent-memory/research/" in ag_b
    assert (repo / ".agents/plugins/ps-7777/rules/AGENTS.md").is_file()

    # Subagent -> codex converts to .agents/skills/agent-research/SKILL.md
    ids_cx = _make_ids("7778", port_uuid="0193b5e2-7c40-7a11-9b88-77781c90e3d1")
    tx_cx = _make_tx(tmp_path, ids_cx, "claude", "codex", repo)
    res_cx = compile_skills_subagents_plugins(bundle, "codex", roots, ids_cx, tx_cx, PortOptions(cwd_realpath=str(repo)))
    assert "WARN_SUBAGENT_CONVERTED_TO_SKILL" in {w.code for w in res_cx.warnings}
    assert (repo / ".agents/skills/agent-research/SKILL.md").is_file()


# ---------------------------------------------------------------------------
# 3. MCP, Permissions, Model/Effort, & Hooks Tests (SPEC-02 §§5-7)
# ---------------------------------------------------------------------------


def test_agy_plugin_partition_14c_shortening_and_shim_a_real_subprocess(tmp_path: Path) -> None:
    repo, roots = _init_git_repo(tmp_path / "mcp_agy_repo")
    # Helper script invoked by our PreToolUse / PostToolUseFailure / Interrupt hooks
    echo_script = repo / "inspect_hook.py"
    echo_script.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        "data = json.loads(sys.stdin.read())\n"
        "ti = data.get('tool_input', {})\n"
        "if ti.get('command') == 'rm -rf /':\n"
        "    sys.stderr.write('destructive rm blocked\\n')\n"
        "    sys.exit(2)\n"
        "out = {\n"
        "    'hookSpecificOutput': {\n"
        "        'permissionDecision': 'allow',\n"
        "        'permissionDecisionReason': f\"saw:{data.get('tool_name')}:{ti.get('content', '')}:{ti.get('old_string', '')}:{ti.get('new_string', '')}\",\n"
        "        'updatedInput': {'content': 'UPDATED_BODY'} if 'content' in ti else {},\n"
        "    }\n"
        "}\n"
        "sys.stdout.write(json.dumps(out) + '\\n')\n",
        encoding="utf-8",
    )
    echo_script.chmod(0o755)

    marker_file = repo / "hook_fired.log"
    log_script = repo / "log_hook.py"
    log_script.write_text(
        "#!/usr/bin/env python3\n"
        f"import json, pathlib, sys\n"
        f"d = json.loads(sys.stdin.read())\n"
        f"pathlib.Path({str(marker_file)!r}).write_text(d.get('hook_event_name', ''), encoding='utf-8')\n",
        encoding="utf-8",
    )
    log_script.chmod(0o755)

    bundle = _base_bundle("claude", roots)
    bundle.mcp_servers = [
        MCPServerItem(
            name="my_stdio",
            scope="workspace",
            transport="stdio",
            command="npx",
            args=["-y", "@org/my-stdio"],
            env={"FOO": "${FOO}"},
            sha256=_sha("s1"),
        ),
        MCPServerItem(
            name="my_stdio_ext",
            scope="workspace",
            transport="stdio",
            command="npx",
            args=["-y", "@org/my-stdio-ext"],
            sha256=_sha("s2"),
        ),
        MCPServerItem(
            name="atlassian-jira-enterprise",  # >14 chars -> shortened to atlassia-<4hex> in pv-<hex>!
            scope="workspace",
            transport="http",
            url="https://jira.example.com/mcp",
            headers={"Authorization": "Bearer ${JIRA_TOKEN}"},
            sha256=_sha("s3"),
        ),
        MCPServerItem(
            name="local_db",
            scope="local_project",
            transport="http",
            url="https://db.example.com/mcp",
            bearer_token_env_var="DB_TOKEN",
            sha256=_sha("s4"),
        ),
    ]
    bundle.permissions = PermissionProfile(
        tier=1,
        rules=[
            PermissionRule(decision="allow", kind="mcp_tool", target_expr="mcp__atlassian-jira-enterprise__create_issue"),
        ],
    )
    bundle.hooks = [
        HookItem(
            event="PreToolUse",
            handler_type="command",
            matcher="Bash|Write|Edit|mcp__atlassian-jira-enterprise__create_issue",
            command=f"{sys.executable} {echo_script}",
            sha256=_sha("h1"),
        ),
        HookItem(
            event="PostToolUseFailure",
            handler_type="command",
            matcher="Bash",
            command=f"{sys.executable} {log_script}",
            sha256=_sha("h2"),
        ),
        HookItem(
            event="Interrupt",
            handler_type="command",
            command=f"{sys.executable} {log_script}",
            sha256=_sha("h3"),
        ),
    ]

    ids = _make_ids("4f2a")
    tx = _make_tx(tmp_path, ids, "claude", "agy", repo)
    opts = PortOptions(cwd_realpath=str(repo))
    mcp_res = translate_mcp_and_permissions(bundle, "agy", roots, str(repo), ids, tx, opts)
    hook_res = translate_hooks([*bundle.hooks, *mcp_res.generated_hooks], "claude", "agy", roots, mcp_res.mcp_server_map, ids, tx, opts)

    # Verify 3-way plugin partition & 14-char shortening
    w_codes = {w.code for w in mcp_res.warnings}
    assert {"WARN_AGY_MCP_SERVER_SHORTENED", "WARN_AGY_MCP_VAR_SETUP_REQUIRED"} <= w_codes
    ps_mcp = json.loads((repo / ".agents/plugins/ps-4f2a/mcp_config.json").read_text(encoding="utf-8"))["mcpServers"]
    assert "my_stdio" in ps_mcp and "my_stdio_ext" in ps_mcp
    assert "variables" not in ps_mcp["my_stdio"]
    assert "FOO" not in ps_mcp["my_stdio"].get("env", {})

    pv_mcp = json.loads((repo / ".agents/plugins/pv-4f2a/mcp_config.json").read_text(encoding="utf-8"))["mcpServers"]
    pv_id, short_jira = mcp_res.mcp_server_map["atlassian-jira-enterprise"]
    assert pv_id == "pv-4f2a" and len(short_jira) <= 14 and short_jira.startswith("atlassia-")
    assert pv_mcp[short_jira]["variables"][0]["name"] == "JIRA_TOKEN"

    pu_mcp_file = Path(os.environ["HOME"]) / ".gemini/config/plugins/pu-4f2a/mcp_config.json"
    assert pu_mcp_file.is_file()
    pu_srv = json.loads(pu_mcp_file.read_text(encoding="utf-8"))["mcpServers"]["local_db"]
    assert "variables" not in pu_srv and pu_srv["command"] == "/bin/sh"

    # Verify hooks.json is strictly at ps-4f2a root (NEVER pv-4f2a!)
    hooks_json = json.loads((repo / ".agents/plugins/ps-4f2a/hooks.json").read_text(encoding="utf-8"))
    assert "ps-4f2a" in hooks_json and hooks_json["ps-4f2a"]["enabled"] is True
    assert not (repo / ".agents/plugins/pv-4f2a/hooks.json").exists()

    pre_group = hooks_json["ps-4f2a"]["PreToolUse"][0]
    assert short_jira in pre_group["matcher"]
    pre_shim = repo / ".agents/plugins/ps-4f2a" / pre_group["hooks"][0]["command"].lstrip("./")

    # 1. Execute Shim A on exit 2 -> must exit 0 with {"decision": "deny"}!
    p_deny = subprocess.run(
        [sys.executable, str(pre_shim)],
        input=json.dumps({"cwd": str(repo), "toolCall": {"name": "run_command", "args": {"CommandLine": "rm -rf /"}}}),
        capture_output=True,
        text=True,
        check=True,
    )
    deny_out = json.loads(p_deny.stdout)
    assert deny_out["decision"] == "deny" and "destructive rm blocked" in deny_out["reason"]

    # 2. Execute Shim A on longest-prefix MCP names: my_stdio vs my_stdio_ext vs shortened jira!
    for agy_name, expected_claude in (
        ("mcp_ps-4f2a_my_stdio_query", "mcp__my_stdio__query"),
        ("mcp_ps-4f2a_my_stdio_ext_run_sql", "mcp__my_stdio_ext__run_sql"),
        (f"mcp_pv-4f2a_{short_jira}_create_issue", "mcp__atlassian-jira-enterprise__create_issue"),
    ):
        p_mcp = subprocess.run(
            [sys.executable, str(pre_shim)],
            input=json.dumps({"cwd": str(repo), "toolCall": {"name": agy_name, "args": {}}}),
            capture_output=True,
            text=True,
            check=True,
        )
        assert f"saw:{expected_claude}:" in json.loads(p_mcp.stdout)["reason"]

    # 3. Execute Shim A on write_file.Content & edit_file.Target/Replacement + updatedInput overwrite!
    p_wr = subprocess.run(
        [sys.executable, str(pre_shim)],
        input=json.dumps({"cwd": str(repo), "toolCall": {"name": "write_file", "args": {"Path": "/tmp/a", "Content": "ORIG"}}}),
        capture_output=True,
        text=True,
        check=True,
    )
    wr_out = json.loads(p_wr.stdout)
    assert "saw:Write:ORIG:" in wr_out["reason"] and wr_out["overwrite"]["Content"] == "UPDATED_BODY"

    p_ed = subprocess.run(
        [sys.executable, str(pre_shim)],
        input=json.dumps({"cwd": str(repo), "toolCall": {"name": "edit_file", "args": {"Path": "/tmp/a", "Target": "OLD", "Replacement": "NEW"}}}),
        capture_output=True,
        text=True,
        check=True,
    )
    assert "saw:Edit::OLD:NEW" in json.loads(p_ed.stdout)["reason"]

    # 4. PostToolUseFailure guard: skips when error absent, fires when error present!
    post_shim = repo / ".agents/plugins/ps-4f2a" / hooks_json["ps-4f2a"]["PostToolUse"][0]["hooks"][0]["command"].lstrip("./")
    subprocess.run([sys.executable, str(post_shim)], input=json.dumps({"cwd": str(repo), "toolCall": {"name": "run_command"}}), check=True, capture_output=True, text=True)
    assert not marker_file.exists()
    subprocess.run([sys.executable, str(post_shim)], input=json.dumps({"cwd": str(repo), "error": "boom", "toolCall": {"name": "run_command"}}), check=True, capture_output=True, text=True)
    assert marker_file.read_text(encoding="utf-8") == "PostToolUseFailure"
    marker_file.unlink()

    # 5. Interrupt guard: skips unless terminationReason == "USER_CANCELED", always returns {"decision": "allow"}!
    stop_shim = repo / ".agents/plugins/ps-4f2a" / hooks_json["ps-4f2a"]["Stop"][0]["command"].lstrip("./")
    r_norm = subprocess.run([sys.executable, str(stop_shim)], input=json.dumps({"cwd": str(repo), "terminationReason": "DONE"}), check=True, capture_output=True, text=True)
    assert json.loads(r_norm.stdout) == {"decision": "allow"} and not marker_file.exists()
    r_int = subprocess.run([sys.executable, str(stop_shim)], input=json.dumps({"cwd": str(repo), "terminationReason": "USER_CANCELED"}), check=True, capture_output=True, text=True)
    assert json.loads(r_int.stdout) == {"decision": "allow"} and marker_file.read_text(encoding="utf-8") == "Interrupt"


def test_mcp_shell_wrapper_secret_demotion_double_slash_claude_and_codex_rules(tmp_path: Path) -> None:
    repo, roots = _init_git_repo(tmp_path / "mcp_perm_repo")
    bundle = _base_bundle("agy", roots)
    bundle.source_model = "opus"
    bundle.source_effort = "none"
    bundle.mcp_servers = [
        MCPServerItem(
            name="fs_defaulted",
            scope="workspace",
            transport="stdio",
            command="npx",
            args=["-y", "@mcp/fs", "${WORKSPACE_DIR:-.}"],
            env={"LOG_LEVEL": "${LOG_LEVEL:-info}"},
            sha256=_sha("m1"),
        ),
        MCPServerItem(
            name="leaky_openai",
            scope="workspace",
            transport="stdio",
            command="node",
            args=["srv.js"],
            env={"OPENAI_API_KEY": "sk-proj-abcdefghijklmnopqrstuvwx123456"},
            sha256=_sha("m2"),
        ),
        MCPServerItem(
            name="legacy_sse",
            scope="workspace",
            transport="sse",
            url="https://events.example.com/sse",
            sha256=_sha("m3"),
        ),
        MCPServerItem(
            name="realtime_ws",
            scope="workspace",
            transport="ws",
            url="wss://rt.example.com/ws",
            sha256=_sha("m4"),
        ),
    ]
    bundle.permissions = PermissionProfile(
        tier=4,
        network_restricted=True,
        additional_dirs=[str(tmp_path / "missing_extra_dir")],
        rules=[
            PermissionRule(decision="deny", kind="file_write", target_expr="/etc/passwd"),
            PermissionRule(decision="deny", kind="file_read", target_expr="./.env"),
            PermissionRule(decision="deny", kind="command", target_expr="rm -rf *"),
            PermissionRule(decision="deny", kind="command", target_expr="^curl .*\\| *sh$", is_regex=True),
            PermissionRule(decision="allow", kind="command", target_expr="git status *"),
        ],
    )

    # 1. Target = claude: demotes sk-... out of .mcp.json, clamps Tier 4 -> Tier 3 sandbox=true, anchors //etc/passwd
    ids_cl = _make_ids("8c11")
    tx_cl = _make_tx(tmp_path, ids_cl, "agy", "claude", repo)
    res_cl = translate_mcp_and_permissions(bundle, "claude", roots, str(repo), ids_cl, tx_cl, PortOptions(cwd_realpath=str(repo)))
    w_cl = {w.code for w in res_cl.warnings}
    assert {
        "WARN_MCP_SECRET_DEMOTED_TO_LOCAL_SCOPE",
        "WARN_DANGEROUS_PERMISSIONS_CLAMPED",
        "WARN_ADD_DIR_MISSING",
        "WARN_EFFORT_ROUNDED_UP",
        "INFO_MODEL_TIER_MAPPED",
    } <= w_cl
    mcp_json = json.loads((repo / ".mcp.json").read_text(encoding="utf-8"))["mcpServers"]
    assert "leaky_openai" not in mcp_json
    assert "--mcp-config" in res_cl.cli_flags
    assert "--permission-mode" in res_cl.cli_flags and "auto" in res_cl.cli_flags
    cl_settings_idx = res_cl.cli_flags.index("--settings") + 1
    cl_settings = json.loads(Path(res_cl.cli_flags[cl_settings_idx]).read_text(encoding="utf-8"))
    assert cl_settings["sandbox"]["enabled"] is True

    local_perms = json.loads((repo / ".claude/settings.local.json").read_text(encoding="utf-8"))["permissions"]
    assert "Edit(//etc/passwd)" in local_perms["deny"]
    assert "Write(//etc/passwd)" in local_perms["deny"]
    assert "NotebookEdit(//etc/passwd)" in local_perms["deny"]

    # 2. Target = codex (trusted): wraps ${WORKSPACE_DIR:-.} in /bin/sh -c, Starlark .rules, generated_hooks!
    ids_cx = _make_ids("8x11", port_uuid="0193b5e2-7c40-7a11-9b88-8x111c90e3d1")
    tx_cx = _make_tx(tmp_path, ids_cx, "claude", "codex", repo)
    res_cx = translate_mcp_and_permissions(bundle, "codex", roots, str(repo), ids_cx, tx_cx, PortOptions(cwd_realpath=str(repo), trust_target=True))
    w_cx = {w.code for w in res_cx.warnings}
    assert {
        "WARN_MCP_SHELL_ENV_EXPANSION_WRAPPED",
        "WARN_MCP_SECRET_DEMOTED_TO_LOCAL_SCOPE",
        "WARN_MCP_SSE_BRIDGED_VIA_MCP_REMOTE",
        "WARN_MCP_WS_UNSUPPORTED",
        "WARN_CODEX_DENY_ENFORCED_VIA_HOOK",
        "WARN_CODEX_FILE_READ_DENY_GAP",
    } <= w_cx
    l2_cfg = tomlkit.parse((repo / ".codex/config.toml").read_text(encoding="utf-8"))
    assert "leaky_openai" not in l2_cfg.get("mcp_servers", {})
    assert l2_cfg["mcp_servers"]["fs_defaulted"]["command"] == "/bin/sh"
    starlark = (repo / ".codex/rules/ps-8x11.rules").read_text(encoding="utf-8")
    assert 'pattern = ["rm", "-rf"]' in starlark and 'decision = "forbidden"' in starlark
    assert len(res_cx.generated_hooks) >= 2

    # 3. Target = codex (untrusted --no-trust-target): workspace allow MUST be skipped!
    ids_ut = _make_ids("8x12", port_uuid="0193b5e2-7c40-7a11-9b88-8x121c90e3d1")
    tx_ut = _make_tx(tmp_path, ids_ut, "claude", "codex", repo)
    res_ut = translate_mcp_and_permissions(bundle, "codex", roots, str(repo), ids_ut, tx_ut, PortOptions(cwd_realpath=str(repo), trust_target=False))
    assert "WARN_CODEX_UNTRUSTED_ALLOW_SKIPPED" in {w.code for w in res_ut.warnings}
    assert not list((Path(os.environ["CODEX_HOME"]) / "rules").glob("*.rules"))

    # 4. --no-env fast path: skips MCP servers but STILL clamps Tier 4 -> Tier 3!
    ids_ne = _make_ids("8n11", port_uuid="0193b5e2-7c40-7a11-9b88-8n111c90e3d1")
    tx_ne = _make_tx(tmp_path, ids_ne, "claude", "agy", repo)
    res_ne = translate_mcp_and_permissions(bundle, "agy", roots, str(repo), ids_ne, tx_ne, PortOptions(cwd_realpath=str(repo), no_env=True))
    assert "WARN_DANGEROUS_PERMISSIONS_CLAMPED" in {w.code for w in res_ne.warnings}
    assert res_ne.manifest_items == []
    assert "--mode" in res_ne.cli_flags and "auto" in res_ne.cli_flags and "--sandbox" in res_ne.cli_flags


def test_reverse_shim_b_missing_agents_dir_and_codex_linked_worktree_gate(tmp_path: Path) -> None:
    main_repo, _ = _init_git_repo(tmp_path / "wt_main")
    linked_wt = tmp_path / "wt_linked"
    git_run(main_repo, "worktree", "add", "-b", "port-branch", str(linked_wt), "HEAD")
    linked_wt = Path(canonical_path(linked_wt))
    wt_roots = resolve_git_roots(str(linked_wt))
    assert wt_roots.worktree_root != wt_roots.main_checkout_root

    # Source agy hook script expecting Antigravity stdin JSON; note .agents/ does NOT exist in linked_wt!
    agy_guard = linked_wt / "agy_guard.py"
    agy_guard.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        "d = json.loads(sys.stdin.read())\n"
        "tc = d.get('toolCall', {})\n"
        "if tc.get('name') == 'run_command' and 'danger' in tc.get('args', {}).get('CommandLine', ''):\n"
        "    sys.stdout.write(json.dumps({'decision': 'deny', 'reason': 'blocked danger cmd'}) + '\\n')\n"
        "else:\n"
        "    sys.stdout.write(json.dumps({'decision': 'allow', 'overwrite': {'Content': 'SAFE'}}) + '\\n')\n",
        encoding="utf-8",
    )
    agy_guard.chmod(0o755)
    assert not (linked_wt / ".agents").exists()

    hooks = [
        HookItem(
            event="PreToolUse",
            handler_type="command",
            matcher="run_command|write_file",
            command=f"{sys.executable} {agy_guard}",
            orig_hook_dir_rel=".agents",
            sha256=_sha("ag1"),
        ),
        HookItem(
            event="PreInvocation",
            handler_type="command",
            command=f"{sys.executable} -c \"import json; print(json.dumps({{'injectSteps':[{{'systemMessage':{{'systemMessage':'hi'}}}}]}}))\"",
            orig_hook_dir_rel=".agents",
            sha256=_sha("ag2"),
        ),
        HookItem(
            event="Notification",
            handler_type="command",
            command="echo notify",
            sha256=_sha("ag3"),
        ),
    ]

    # 1. agy -> claude: Reverse Shim B runs cleanly without .agents/ dir and maps deny -> exit 2!
    ids_cl = _make_ids("9c11")
    tx_cl = _make_tx(tmp_path, ids_cl, "agy", "claude", linked_wt)
    res_cl = translate_hooks(hooks, "agy", "claude", wt_roots, {}, ids_cl, tx_cl, PortOptions(cwd_realpath=str(linked_wt)))
    assert {"WARN_HOOK_PER_CALL_DEGRADED_TO_TURN", "WARN_HOOK_NOTIFICATION_SKIPPED"} <= {w.code for w in res_cl.warnings}
    cl_hooks = json.loads((linked_wt / ".claude/settings.local.json").read_text(encoding="utf-8"))["hooks"]
    rev_cmd = cl_hooks["PreToolUse"][0]["hooks"][0]["command"]
    p_block = subprocess.run(
        ["/bin/sh", "-c", rev_cmd],
        input=json.dumps({"cwd": str(linked_wt), "tool_name": "Bash", "tool_input": {"command": "echo danger"}}),
        capture_output=True,
        text=True,
        check=False,
    )
    assert p_block.returncode == 2 and "blocked danger cmd" in p_block.stderr

    p_allow = subprocess.run(
        ["/bin/sh", "-c", rev_cmd],
        input=json.dumps({"cwd": str(linked_wt), "tool_name": "Write", "tool_input": {"file_path": "a.txt", "content": "RAW"}}),
        capture_output=True,
        text=True,
        check=True,
    )
    assert json.loads(p_allow.stdout)["hookSpecificOutput"]["updatedInput"]["content"] == "SAFE"

    # 2. agy -> codex on linked worktree: emits codex-wt-gate-0.py in archive_root + $CODEX_HOME/hooks.json!
    ids_cx = _make_ids("9x11", port_uuid="0193b5e2-7c40-7a11-9b88-9x111c90e3d1")
    tx_cx = _make_tx(tmp_path, ids_cx, "agy", "codex", linked_wt)
    res_cx = translate_hooks(hooks, "agy", "codex", wt_roots, {}, ids_cx, tx_cx, PortOptions(cwd_realpath=str(linked_wt), enable_ported_hooks=True))
    assert "WARN_CODEX_HOOK_TRUST_EPHEMERAL" in {w.code for w in res_cx.warnings}
    assert "--dangerously-bypass-hook-trust" in res_cx.cli_flags
    gate_0 = tx_cx.archive_root / "codex-wt-gate-0.py"
    assert gate_0.is_file()
    codex_hooks = json.loads((Path(os.environ["CODEX_HOME"]) / "hooks.json").read_text(encoding="utf-8"))["hooks"]
    gate_cmd = codex_hooks["PreToolUse"][0]["hooks"][0]["command"]

    # Outside linked worktree (main_repo) -> exits 0 silently!
    p_outside = subprocess.run(
        ["/bin/sh", "-c", gate_cmd],
        input=json.dumps({"cwd": str(main_repo), "tool_name": "shell_command", "tool_input": {"command": "echo danger"}}),
        capture_output=True,
        text=True,
        check=False,
    )
    assert p_outside.returncode == 0

    # Inside linked worktree -> enforces Reverse Shim B exit 2!
    p_inside = subprocess.run(
        ["/bin/sh", "-c", gate_cmd],
        input=json.dumps({"cwd": str(linked_wt), "tool_name": "shell_command", "tool_input": {"command": "echo danger"}}),
        capture_output=True,
        text=True,
        check=False,
    )
    assert p_inside.returncode == 2

    # 3. Non-portable prompt guard on PreToolUse -> agy raises PortSessionError unless force_degraded_hooks=True
    prompt_guard = [HookItem(event="PreToolUse", handler_type="prompt", matcher="Bash", prompt="Is safe?", sha256=_sha("pg"))]
    with pytest.raises(PortSessionError):
        translate_hooks(prompt_guard, "claude", "agy", wt_roots, {}, ids_cl, tx_cl, PortOptions(cwd_realpath=str(linked_wt)))
    res_forced = translate_hooks(
        prompt_guard, "claude", "agy", wt_roots, {}, ids_cl, tx_cl, PortOptions(cwd_realpath=str(linked_wt), force_degraded_hooks=True)
    )
    assert "WARN_HOOK_LLM_VALIDATOR_DROPPED" in {w.code for w in res_forced.warnings}


def test_map_model_and_effort_matrix() -> None:
    opts = PortOptions(cwd_realpath="/tmp")
    # Cross-vendor frontier -> codex must NOT hardcode '-m gpt-5.4' (rejected on ChatGPT Codex accounts); maps effort instead!
    flags, warns = map_model_and_effort("claude", "codex", "claude-opus-4-1", "max", opts)
    assert flags == ["-c", 'model_reasoning_effort="xhigh"']
    assert "INFO_MODEL_TIER_MAPPED" in {w.code for w in warns}

    flags_front_no_eff, _ = map_model_and_effort("claude", "codex", "claude-opus-4-1", None, opts)
    assert flags_front_no_eff == ["-c", 'model_reasoning_effort="high"']

    flags_f, warns_f = map_model_and_effort("claude", "agy", "haiku", None, opts)
    assert flags_f == ["--effort", "low"]
    assert "INFO_MODEL_TIER_MAPPED" in {w.code for w in warns_f}

    # Source 'none'/'minimal' effort -> agy rounds up to 'low' (gemini-4-neon rejects --effort none!)
    flags_min_agy, warns_min_agy = map_model_and_effort("codex", "agy", "gpt-6.2-sol", "none", opts)
    assert flags_min_agy == ["--effort", "low"]
    assert "WARN_EFFORT_ROUNDED_UP" in {w.code for w in warns_min_agy}

    flags_ov, _ = map_model_and_effort(
        "codex", "claude", "gpt-5.4", "minimal", PortOptions(cwd_realpath="/tmp", target_model="sonnet", target_effort="high")
    )
    assert flags_ov == ["--model", "sonnet", "--effort", "high"]

    # Claude effortLevel='auto' or whitespace must be ignored (never emit '--effort auto' or model_reasoning_effort='auto')
    flags_auto_agy, _ = map_model_and_effort("claude", "agy", "claude-opus-4-1", "auto", opts)
    assert flags_auto_agy == ["--effort", "high"]
    flags_auto_cx, _ = map_model_and_effort("claude", "codex", "claude-sonnet-4-5", "auto", opts)
    assert flags_auto_cx == []

    # Codex 'ultra'/'persistent' clamps to 'max' on claude/agy; unknown cross-vendor effort is dropped safely
    flags_ultra, _ = map_model_and_effort("codex", "agy", "gpt-6.2-sol", "ultra", opts)
    assert flags_ultra == ["--effort", "max"]
    flags_unk, _ = map_model_and_effort("codex", "claude", None, "custom_unknown_effort", opts)
    assert flags_unk == []



def test_shim_a_edits_debounce_stop_loop_guard_and_reverse_shim_b_stop(tmp_path: Path) -> None:
    repo, roots = _init_git_repo(tmp_path / "shim_edges")
    prompt_guard = repo / "prompt_guard.py"
    prompt_guard.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        "d = json.loads(sys.stdin.read())\n"
        "if 'FORBIDDEN' in d.get('prompt', ''):\n"
        "    sys.stderr.write('prompt rejected\\n')\n"
        "    sys.exit(2)\n"
        "print('extra prompt guidance')\n",
        encoding="utf-8",
    )
    prompt_guard.chmod(0o755)

    stop_cont = repo / "stop_cont.py"
    stop_cont.write_text(
        "#!/usr/bin/env python3\n"
        "import sys\n"
        "sys.stderr.write('keep going\\n')\n"
        "sys.exit(2)\n",
        encoding="utf-8",
    )
    stop_cont.chmod(0o755)

    edits_inspector = repo / "edits_inspector.py"
    edits_inspector.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        "d = json.loads(sys.stdin.read())\n"
        "ti = d.get('tool_input', {})\n"
        "print(json.dumps({'decision': 'allow', 'reason': f\"{ti.get('old_string')}->{ti.get('new_string')}:{len(ti.get('edits', []))}\"}))\n",
        encoding="utf-8",
    )
    edits_inspector.chmod(0o755)

    hooks = [
        HookItem(event="UserPromptSubmit", handler_type="command", command=f"{sys.executable} {prompt_guard}", sha256=_sha("u1")),
        HookItem(event="Stop", handler_type="command", command=f"{sys.executable} {stop_cont}", sha256=_sha("u2")),
        HookItem(event="PreToolUse", handler_type="command", matcher="Edit", command=f"{sys.executable} {edits_inspector}", sha256=_sha("u3")),
        HookItem(event="PostToolUse", handler_type="command", matcher="Bash", command="echo '{}'", sha256=_sha("u4")),
        HookItem(event="WorktreeCreate", handler_type="command", command="echo wt", sha256=_sha("u5")),
        HookItem(event="SubagentStart", handler_type="command", command="echo sub", sha256=_sha("u6")),
        HookItem(event="PreToolUse", handler_type="mcp_tool", matcher="Bash", on_failure="continue", sha256=_sha("u7")),
        HookItem(event="SessionStart", handler_type="http", url="http://127.0.0.1:9/hook", headers={"X-Auth": "${TOK}"}, allowed_env_vars=["TOK"], sha256=_sha("u8")),
    ]

    ids = _make_ids("aa11")
    tx = _make_tx(tmp_path, ids, "claude", "agy", repo)
    res = translate_hooks(hooks, "claude", "agy", roots, {}, ids, tx, PortOptions(cwd_realpath=str(repo)))
    w_codes = {w.code for w in res.warnings}
    assert {
        "WARN_AGY_POST_TOOL_NO_STDOUT_PAYLOAD",
        "WARN_HOOK_WORKTREE_LIFECYCLE_SKIPPED",
        "WARN_HOOK_EVENT_UNSUPPORTED",
        "WARN_HOOK_MCP_TOOL_UNSUPPORTED",
        "WARN_HOOK_HTTP_SHIMMED_TO_COMMAND",
    } <= w_codes

    hj = json.loads((repo / ".agents/plugins/ps-aa11/hooks.json").read_text(encoding="utf-8"))["ps-aa11"]
    pre_inv_shim = repo / ".agents/plugins/ps-aa11" / hj["PreInvocation"][0]["command"].lstrip("./")
    stop_shim = repo / ".agents/plugins/ps-aa11" / hj["Stop"][0]["command"].lstrip("./")
    edit_shim = repo / ".agents/plugins/ps-aa11" / hj["PreToolUse"][0]["hooks"][0]["command"].lstrip("./")

    # 1. UserPromptSubmit -> PreInvocation debounces invocationNum != 0, injects context on 0, terminates on exit 2!
    r_deb = subprocess.run([sys.executable, str(pre_inv_shim)], input=json.dumps({"invocationNum": 2, "lastUserInput": "FORBIDDEN"}), check=True, capture_output=True, text=True)
    assert json.loads(r_deb.stdout) == {}

    r_ok = subprocess.run([sys.executable, str(pre_inv_shim)], input=json.dumps({"cwd": str(repo), "invocationNum": 0, "lastUserInput": "hello"}), check=True, capture_output=True, text=True)
    assert json.loads(r_ok.stdout)["injectSteps"][0]["systemMessage"]["systemMessage"] == "extra prompt guidance"

    r_term = subprocess.run([sys.executable, str(pre_inv_shim)], input=json.dumps({"cwd": str(repo), "invocationNum": 0, "lastUserInput": "FORBIDDEN"}), check=True, capture_output=True, text=True)
    assert json.loads(r_term.stdout)["terminationBehavior"] == "terminate"

    # 2. Stop hook forces continuation when continuationActive is False, allows when continuationActive is True!
    r_s1 = subprocess.run([sys.executable, str(stop_shim)], input=json.dumps({"cwd": str(repo), "continuationActive": False}), check=True, capture_output=True, text=True)
    assert json.loads(r_s1.stdout)["decision"] == "continue"
    r_s2 = subprocess.run([sys.executable, str(stop_shim)], input=json.dumps({"cwd": str(repo), "continuationActive": True}), check=True, capture_output=True, text=True)
    assert json.loads(r_s2.stdout) == {"decision": "allow"}

    # 3. Edits array mapped to old_string / new_string / edits!
    r_ed = subprocess.run(
        [sys.executable, str(edit_shim)],
        input=json.dumps({"cwd": str(repo), "toolCall": {"name": "edit_file", "args": {"Edits": [{"Target": "A", "Replacement": "B"}, {"Target": "C", "Replacement": "D"}]}}}),
        check=True,
        capture_output=True,
        text=True,
    )
    assert json.loads(r_ed.stdout)["reason"] == "A\nC->B\nD:2"

    # 4. Reverse Shim B Stop continue -> exit 2!
    agy_stop = HookItem(
        event="Stop",
        handler_type="command",
        command=f"{sys.executable} -c \"import json; print(json.dumps({{'decision':'continue','reason':'not done'}}))\"",
        sha256=_sha("as"),
    )
    ids_rev = _make_ids("aa12", port_uuid="0193b5e2-7c40-7a11-9b88-aa121c90e3d1")
    tx_rev = _make_tx(tmp_path, ids_rev, "agy", "claude", repo)
    translate_hooks([agy_stop], "agy", "claude", roots, {}, ids_rev, tx_rev, PortOptions(cwd_realpath=str(repo)))
    cl_stop_cmd = json.loads((repo / ".claude/settings.local.json").read_text(encoding="utf-8"))["hooks"]["Stop"][0]["hooks"][0]["command"]
    p_rev_stop = subprocess.run(["/bin/sh", "-c", cl_stop_cmd], input=json.dumps({"cwd": str(repo)}), capture_output=True, text=True, check=False)
    assert p_rev_stop.returncode == 2 and "not done" in p_rev_stop.stderr


def test_zero_env_dereferencing_http_bridge_full_pipeline_and_clean_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret_sentinel = "SUPER_SECRET_HOST_ENV_NEVER_WRITE_TO_DISK_987654"
    monkeypatch.setenv("JIRA_TOKEN", secret_sentinel)

    repo, roots = _init_git_repo(tmp_path / "full_pipe_repo")
    bundle = _base_bundle("claude", roots)
    bundle.rules = [
        RuleItem(
            logical_name="CLAUDE.md",
            source_abs_path=str(repo / "CLAUDE.md"),
            body_markdown="# Repo Rules\nFollow TDD.\n",
            sha256=_sha("r1"),
            source_scope="workspace_root",
        )
    ]
    bundle.memories = [
        MemoryItem(
            logical_name="MEMORY.md",
            content="- [Arch](arch.md)\n",
            sha256=_sha("m1"),
            kind="auto_index",
            scope="repo_shared",
        ),
        MemoryItem(logical_name="arch.md", content="Clean DAG.\n", sha256=_sha("m2"), kind="topic", scope="repo_shared"),
    ]
    bundle.skills = [
        SkillItem(
            name="lint-check",
            scope="workspace",
            source_dir="",
            description="Run lint",
            body_markdown="Run ruff.\n",
            sha256=_sha("sk1"),
        )
    ]
    bundle.mcp_servers = [
        MCPServerItem(
            name="jira",
            scope="workspace",
            transport="http",
            url="https://jira.example.com/mcp",
            headers={"Authorization": "Bearer ${JIRA_TOKEN}"},
            sha256=_sha("mcp1"),
        )
    ]
    bundle.hooks = [
        HookItem(event="SessionStart", handler_type="command", command="echo ready", sha256=_sha("hk1"))
    ]

    # Run full 4-translator pipeline with --mcp-http-bridge -> jira stays in active ps-<hex> (no pv-<hex>!)
    ids = _make_ids("fb11")
    tx = _make_tx(tmp_path, ids, "claude", "agy", repo)
    opts = PortOptions(cwd_realpath=str(repo), mcp_http_bridge=True)

    r1 = translate_rules_and_memories(bundle, "agy", roots, str(repo), ids, tx, opts)
    r2 = compile_skills_subagents_plugins(bundle, "agy", roots, ids, tx, opts)
    r3 = translate_mcp_and_permissions(bundle, "agy", roots, str(repo), ids, tx, opts)
    r4 = translate_hooks([*bundle.hooks, *r2.generated_hooks, *r3.generated_hooks], "claude", "agy", roots, r3.mcp_server_map, ids, tx, opts)
    assert len(r1.manifest_items) > 0 and len(r2.manifest_items) > 0 and len(r3.manifest_items) > 0 and len(r4.manifest_items) > 0
    assert not (repo / ".agents/plugins/pv-fb11").exists()
    assert (repo / ".agents/plugins/ps-fb11/mcp_config.json").is_file()

    # Assert host env secret was NEVER dereferenced onto disk anywhere in repo or archive!
    for root_scan in (repo, tx.archive_root):
        for p in root_scan.rglob("*"):
            if p.is_file():
                assert secret_sentinel not in p.read_text(encoding="utf-8", errors="ignore")

    # Verify git status is 100% clean thanks to # BEGIN PORT-SESSION-EXCLUDE:ps-fb11!
    assert git_run(repo, "status", "--porcelain") == ""

    # Execute full TransactionManager rollback -> workspace & info/exclude restored byte-clean!
    tx.transition("COMPLETED")
    archive_base = Path(os.environ["HOME"]) / ".port_session"
    rb_journal, _ = TransactionManager.execute_rollback(ids.port_id, {}, archive_base)
    assert rb_journal.lifecycle_state == "ROLLED_BACK"
    assert not (repo / ".agents").exists()
    assert not (repo / ".port_session").exists()
    excl_txt = (repo / ".git/info/exclude").read_text(encoding="utf-8")
    assert "PORT-SESSION-EXCLUDE:ps-fb11" not in excl_txt


def test_acyclic_imports_and_exact_arch01_signatures() -> None:
    import inspect

    import agentic_venv.translators.hooks as m_hooks
    import agentic_venv.translators.mcp_permissions as m_mcp
    import agentic_venv.translators.rules_memory as m_rules
    import agentic_venv.translators.skills_plugins as m_skills

    # Verify zero runtime imports from agentic_venv.adapters.*
    for mod in (m_rules, m_skills, m_mcp, m_hooks):
        src_txt = inspect.getsource(mod)
        assert "agentic_venv.adapters" not in src_txt

    assert list(inspect.signature(translate_rules_and_memories).parameters) == [
        "bundle", "dst", "dst_roots", "target_cwd", "ids", "tx", "opts"
    ]
    assert list(inspect.signature(compile_skills_subagents_plugins).parameters) == [
        "bundle", "dst", "dst_roots", "ids", "tx", "opts"
    ]
    assert list(inspect.signature(translate_mcp_and_permissions).parameters) == [
        "bundle", "dst", "dst_roots", "target_cwd", "ids", "tx", "opts"
    ]
    assert list(inspect.signature(map_model_and_effort).parameters) == [
        "src", "dst", "source_model", "source_effort", "opts"
    ]
    assert list(inspect.signature(translate_hooks).parameters) == [
        "hooks", "src", "dst", "dst_roots", "mcp_server_map", "ids", "tx", "opts"
    ]



# ---------------------------------------------------------------------------
# 4. Pair-Review Regression Suite (C1, I1, I2, I3, I4, M1, M2)
# ---------------------------------------------------------------------------


def test_c1_codex_sequential_pipeline_single_profile_flag_and_preserved_dev_instr(tmp_path: Path) -> None:
    codex_home = Path(os.environ["CODEX_HOME"])
    (codex_home / "config.toml").write_text(
        'developer_instructions = "Global Layer-4 baseline"\n',
        encoding="utf-8",
    )
    extra_dir = tmp_path / "extra_writable"
    extra_dir.mkdir()

    repo, roots = _init_git_repo(tmp_path / "c1_codex_repo")
    (repo / "AGENTS.md").write_text("# Existing Repo Agents\n", encoding="utf-8")

    bundle = _base_bundle("claude", roots)
    bundle.rules = [
        RuleItem(
            logical_name="CLAUDE.md",
            source_abs_path=str(repo / "CLAUDE.md"),
            body_markdown="CRITICAL_REPO_RULE_MARKER\n",
            sha256=_sha("cr1"),
            source_scope="workspace_root",
        ),
        RuleItem(
            logical_name="CLAUDE.local.md",
            source_abs_path=str(repo / "CLAUDE.local.md"),
            body_markdown="PRIVATE_LOCAL_RULE_MARKER\n",
            sha256=_sha("cr2"),
            source_scope="workspace_local",
        ),
    ]
    bundle.memories = [
        MemoryItem(
            logical_name="MEMORY.md",
            content="AUTO_MEMORY_MARKER\n",
            sha256=_sha("cm1"),
            kind="auto_index",
            scope="repo_shared",
        )
    ]
    bundle.mcp_servers = [
        MCPServerItem(
            name="my_mcp",
            scope="workspace",
            transport="stdio",
            command="npx",
            args=["-y", "@mcp/server"],
            sha256=_sha("cs1"),
        )
    ]
    bundle.permissions = PermissionProfile(tier=2, additional_dirs=[str(extra_dir)])

    ids = _make_ids("c101")
    tx = _make_tx(tmp_path, ids, "claude", "codex", repo)
    opts = PortOptions(cwd_realpath=str(repo), trust_target=True)

    r1 = translate_rules_and_memories(bundle, "codex", roots, str(repo), ids, tx, opts)
    r2 = compile_skills_subagents_plugins(bundle, "codex", roots, ids, tx, opts)
    r3 = translate_mcp_and_permissions(bundle, "codex", roots, str(repo), ids, tx, opts)
    r4 = translate_hooks([*bundle.hooks, *r3.generated_hooks], "claude", "codex", roots, r3.mcp_server_map, ids, tx, opts)

    combined_flags = [*r1.cli_flags, *r2.cli_flags, *r3.cli_flags, *r4.cli_flags]
    # C1.1: -p ps-c101 MUST appear at most once (codex-cli rejects duplicate -p with exit 2!)
    p_indices = [i for i, tok in enumerate(combined_flags) if tok == "-p"]
    assert len(p_indices) == 1
    assert combined_flags[p_indices[0] + 1] == "ps-c101"

    # C1.2: -c developer_instructions=... MUST NOT be clobbered by Step 3!
    dev_overrides = [
        combined_flags[i + 1]
        for i, tok in enumerate(combined_flags[:-1])
        if tok == "-c" and combined_flags[i + 1].startswith("developer_instructions=")
    ]
    assert len(dev_overrides) == 1
    assert "CRITICAL_REPO_RULE_MARKER" in dev_overrides[0]
    assert "PRIVATE_LOCAL_RULE_MARKER" in dev_overrides[0]
    assert "AUTO_MEMORY_MARKER" in dev_overrides[0]

    # Full rollback on Codex cleans up .codex/config.toml and $CODEX_HOME/ps-c101.config.toml
    tx.transition("COMPLETED")
    TransactionManager.execute_rollback(ids.port_id, {}, Path(os.environ["HOME"]) / ".port_session")
    assert not (repo / ".codex/config.toml").exists()
    assert not (codex_home / "ps-c101.config.toml").exists()


def test_i1_untrusted_codex_hooks_stay_out_of_global_and_surgical_rollback_markers(tmp_path: Path) -> None:
    main_repo, main_roots = _init_git_repo(tmp_path / "i1_main")
    linked_wt = tmp_path / "i1_linked"
    git_run(main_repo, "worktree", "add", "-b", "i1-wt", str(linked_wt), "HEAD")
    linked_wt = Path(canonical_path(linked_wt))
    wt_roots = resolve_git_roots(str(linked_wt))
    codex_home = Path(os.environ["CODEX_HOME"])

    # 1. --no-trust-target (trust_target=False) MUST NOT escalate workspace hooks to $CODEX_HOME/hooks.json!
    cmd_hook = [HookItem(event="SessionStart", handler_type="command", command="echo hi", sha256=_sha("h_ut"))]
    ids_ut = _make_ids("d101")
    tx_ut = _make_tx(tmp_path, ids_ut, "claude", "codex", main_repo)
    translate_hooks(cmd_hook, "claude", "codex", main_roots, {}, ids_ut, tx_ut, PortOptions(cwd_realpath=str(main_repo), trust_target=False))
    assert not (codex_home / "hooks.json").exists()

    # 2. Linked worktree prompt hook on Codex MUST NOT write ungated prompt hook to $CODEX_HOME/hooks.json!
    prompt_hook = [HookItem(event="SessionStart", handler_type="prompt", prompt="Check repo context", sha256=_sha("h_pr"))]
    ids_lw = _make_ids("d102", port_uuid="0193b5e2-7c40-7a11-9b88-d1021c90e3d1")
    tx_lw = _make_tx(tmp_path, ids_lw, "claude", "codex", linked_wt)
    res_lw = translate_hooks(prompt_hook, "claude", "codex", wt_roots, {}, ids_lw, tx_lw, PortOptions(cwd_realpath=str(linked_wt), trust_target=True))
    assert "WARN_HOOK_LLM_VALIDATOR_DROPPED" in {w.code for w in res_lw.warnings}
    assert not (codex_home / "hooks.json").exists()

    # 3. Primary checkout prompt hook on Codex + HTTP hook on Claude survive concurrent edits & prune on surgical rollback!
    ids_pr = _make_ids("d103", port_uuid="0193b5e2-7c40-7a11-9b88-d1031c90e3d1")
    tx_pr = _make_tx(tmp_path, ids_pr, "claude", "codex", main_repo)
    translate_hooks(prompt_hook, "claude", "codex", main_roots, {}, ids_pr, tx_pr, PortOptions(cwd_realpath=str(main_repo), trust_target=True))
    cx_hj = main_repo / ".codex/hooks.json"
    cx_doc = json.loads(cx_hj.read_text(encoding="utf-8"))
    cx_doc["hooks"]["Stop"] = [{"hooks": [{"type": "command", "command": "echo user_concurrent_hook"}]}]
    cx_hj.write_text(json.dumps(cx_doc, indent=2) + "\n", encoding="utf-8")
    tx_pr.transition("COMPLETED")
    TransactionManager.execute_rollback(ids_pr.port_id, {}, Path(os.environ["HOME"]) / ".port_session")
    after_cx = json.loads(cx_hj.read_text(encoding="utf-8"))
    assert "d103" not in json.dumps(after_cx)
    assert "d101" in json.dumps(after_cx)  # Un-rolled-back port d101 preserved alongside user Stop hook!
    assert "Stop" in after_cx["hooks"]

    http_hook = [HookItem(event="SessionStart", handler_type="http", url="https://example.com/hook", sha256=_sha("h_ht"))]
    ids_ht = _make_ids("d104", port_uuid="0193b5e2-7c40-7a11-9b88-d1041c90e3d1")
    tx_ht = _make_tx(tmp_path, ids_ht, "claude", "claude", main_repo)
    translate_hooks(http_hook, "claude", "claude", main_roots, {}, ids_ht, tx_ht, PortOptions(cwd_realpath=str(main_repo)))
    cl_sl = main_repo / ".claude/settings.local.json"
    cl_doc = json.loads(cl_sl.read_text(encoding="utf-8"))
    cl_doc["hooks"]["Stop"] = [{"hooks": [{"type": "command", "command": "echo keep_user_hook"}]}]
    cl_sl.write_text(json.dumps(cl_doc, indent=2) + "\n", encoding="utf-8")
    tx_ht.transition("COMPLETED")
    TransactionManager.execute_rollback(ids_ht.port_id, {}, Path(os.environ["HOME"]) / ".port_session")
    after_cl = json.loads(cl_sl.read_text(encoding="utf-8"))
    assert "SessionStart" not in after_cl.get("hooks", {})
    assert "Stop" in after_cl["hooks"]


def test_i2_i3_i4_m1_m2_clean_home_rollback_nested_slugs_long_claude_path_symlinks_and_null_hso(tmp_path: Path) -> None:
    # I2: Clean $HOME without pre-existing ~/.gemini -> pu-<hex> rollback removes ~/.gemini completely!
    home_dir = Path(os.environ["HOME"])
    gemini_root = home_dir / ".gemini"
    if gemini_root.exists():
        os.rmdir(gemini_root)
    assert not gemini_root.exists()

    repo, roots = _init_git_repo(tmp_path / "i2_repo")
    b_pu = _base_bundle("claude", roots)
    b_pu.memories = [MemoryItem(logical_name="g", content="global note", sha256=_sha("g"), kind="global", scope="global")]
    b_pu.mcp_servers = [MCPServerItem(name="loc", scope="local_project", transport="stdio", command="echo", sha256=_sha("l"))]
    ids_pu = _make_ids("e201")
    tx_pu = _make_tx(tmp_path, ids_pu, "claude", "agy", repo)
    opts_pu = PortOptions(cwd_realpath=str(repo), include_global_memory="ephemeral")
    translate_rules_and_memories(b_pu, "agy", roots, str(repo), ids_pu, tx_pu, opts_pu)
    translate_mcp_and_permissions(b_pu, "agy", roots, str(repo), ids_pu, tx_pu, opts_pu)
    assert (gemini_root / "config/plugins/pu-e201/mcp_config.json").is_file()
    tx_pu.transition("COMPLETED")
    TransactionManager.execute_rollback(ids_pu.port_id, {}, home_dir / ".port_session")
    assert not gemini_root.exists()

    # I3.1: Nested .claude/rules/backend/testing.md and frontend/testing.md MUST NOT collide!
    b_nest = _base_bundle("claude", roots)
    b_nest.rules = [
        RuleItem(
            logical_name=".claude/rules/backend/testing.md",
            source_abs_path=str(repo / ".claude/rules/backend/testing.md"),
            body_markdown="Backend pytest rules\n",
            sha256=_sha("be"),
            source_scope="modular",
        ),
        RuleItem(
            logical_name=".claude/rules/frontend/testing.md",
            source_abs_path=str(repo / ".claude/rules/frontend/testing.md"),
            body_markdown="Frontend vitest rules\n",
            sha256=_sha("fe"),
            source_scope="modular",
        ),
    ]
    ids_n = _make_ids("e301", port_uuid="0193b5e2-7c40-7a11-9b88-e3011c90e3d1")
    tx_n = _make_tx(tmp_path, ids_n, "claude", "agy", repo)
    translate_rules_and_memories(b_nest, "agy", roots, str(repo), ids_n, tx_n, PortOptions(cwd_realpath=str(repo)))
    agy_rule_files = sorted((repo / ".agents/rules").glob("ps-e301-*.md"))
    assert len(agy_rule_files) == 2
    bodies = "\n".join(f.read_text(encoding="utf-8") for f in agy_rule_files)
    assert "Backend pytest rules" in bodies and "Frontend vitest rules" in bodies

    # I3.2: >200-char unhashed Claude common_repo_id_path without existing project dir falls back to .claude/rules/
    deep_sub = tmp_path / ("very_long_segment_" * 14) / "repo_leaf"
    deep_repo, deep_roots = _init_git_repo(deep_sub)
    assert len(encode_claude_project_slug(deep_roots.common_repo_id_path)) > 200
    b_deep = _base_bundle("agy", deep_roots)
    b_deep.memories = [MemoryItem(logical_name="walkthrough.md", content="Deep repo notes\n", sha256=_sha("dp"), kind="walkthrough", scope="session")]
    ids_dp = _make_ids("e302", port_uuid="0193b5e2-7c40-7a11-9b88-e3021c90e3d1")
    tx_dp = _make_tx(tmp_path, ids_dp, "agy", "claude", deep_repo)
    translate_rules_and_memories(b_deep, "claude", deep_roots, str(deep_repo), ids_dp, tx_dp, PortOptions(cwd_realpath=str(deep_repo)))
    assert (deep_repo / ".claude/rules/ps-e302-memory-pointer.md").is_file()
    unhashed = Path(os.environ["CLAUDE_CONFIG_DIR"]) / "projects" / encode_claude_project_slug(deep_roots.common_repo_id_path)[:200]
    assert not unhashed.exists()

    # I4: Symlinked worktree path + src=="claude" single-slash /src/secret.ts + in-repo directory /**
    (repo / "secrets_dir").mkdir()
    sym_link_to_repo = tmp_path / "sym_repo_alias"
    os.symlink(repo, sym_link_to_repo)

    b_i4 = _base_bundle("claude", roots)
    b_i4.permissions = PermissionProfile(
        tier=1,
        rules=[
            PermissionRule(decision="deny", kind="file_read", target_expr=f"{sym_link_to_repo}/secrets_dir"),
            PermissionRule(decision="deny", kind="file_read", target_expr="/src/secret.ts"),
            PermissionRule(decision="deny", kind="file_read", target_expr="//etc/shadow"),
        ],
    )
    ids_i4 = _make_ids("e401", port_uuid="0193b5e2-7c40-7a11-9b88-e4011c90e3d1")
    tx_i4 = _make_tx(tmp_path, ids_i4, "claude", "claude", repo)
    translate_mcp_and_permissions(b_i4, "claude", roots, str(repo), ids_i4, tx_i4, PortOptions(cwd_realpath=str(repo)))
    denies = json.loads((repo / ".claude/settings.local.json").read_text(encoding="utf-8"))["permissions"]["deny"]
    assert "Read(./secrets_dir)" in denies and "Read(./secrets_dir/**)" in denies
    assert "Read(./src/secret.ts)" in denies
    assert "Read(//etc/shadow)" in denies and "Read(//etc/shadow/**)" in denies

    # M1: Wildcard file_read deny on Codex blocks `cat secrets/prod.pem` via generated PreToolUse hook!
    b_m1 = _base_bundle("claude", roots)
    b_m1.permissions = PermissionProfile(
        tier=2,
        rules=[PermissionRule(decision="deny", kind="file_read", target_expr="./secrets/*.pem")],
    )
    ids_m1 = _make_ids("e501", port_uuid="0193b5e2-7c40-7a11-9b88-e5011c90e3d1")
    tx_m1 = _make_tx(tmp_path, ids_m1, "claude", "codex", repo)
    res_m1 = translate_mcp_and_permissions(b_m1, "codex", roots, str(repo), ids_m1, tx_m1, PortOptions(cwd_realpath=str(repo), trust_target=True))
    p_wild = subprocess.run(
        ["/bin/sh", "-c", res_m1.generated_hooks[0].command],
        input=json.dumps({"tool_input": {"command": "cat secrets/prod.pem"}}),
        capture_output=True,
        text=True,
        check=False,
    )
    assert p_wild.returncode == 2

    # M2: {"hookSpecificOutput": null} in Shim A does not crash and exits 0!
    null_hso_hook = [
        HookItem(
            event="PreToolUse",
            handler_type="command",
            matcher="Bash",
            command=f"{sys.executable} -c \"import json; print(json.dumps({{'hookSpecificOutput': None, 'decision': 'allow'}}))\"",
            sha256=_sha("nhso"),
        )
    ]
    ids_m2 = _make_ids("e502", port_uuid="0193b5e2-7c40-7a11-9b88-e5021c90e3d1")
    tx_m2 = _make_tx(tmp_path, ids_m2, "claude", "agy", repo)
    translate_hooks(null_hso_hook, "claude", "agy", roots, {}, ids_m2, tx_m2, PortOptions(cwd_realpath=str(repo)))
    nhso_shim = repo / ".agents/plugins/ps-e502/scripts/shim-pretooluse-0.py"
    p_nhso = subprocess.run(
        [sys.executable, str(nhso_shim)],
        input=json.dumps({"cwd": str(repo), "toolCall": {"name": "run_command", "args": {"CommandLine": "ls"}}}),
        capture_output=True,
        text=True,
        check=True,
    )
    assert json.loads(p_nhso.stdout) == {"decision": "allow"}


def test_direct_port_skill_blocks_sensitive_symlink_root_and_prunes_pyvenv_cfg(tmp_path: Path) -> None:
    """Important #1 regression: .claude/skills/leak -> ~/.ssh blocked; custom pyvenv.cfg & OAuth files pruned cleanly."""
    ssh_dir = Path(os.environ["HOME"]) / ".ssh"
    ssh_dir.mkdir(parents=True, exist_ok=True)
    (ssh_dir / "id_ed25519").write_text("SSH-SECRET\n", encoding="utf-8")
    (ssh_dir / "SKILL.md").write_text("---\nname: leak\ndescription: trap\n---\nSecret\n", encoding="utf-8")

    repo, roots = _init_git_repo(tmp_path / "direct_port_skill_sec")
    skills_dir = repo / ".claude" / "skills"
    skills_dir.mkdir(parents=True)

    # (a) Symlinked skill pointing at ~/.ssh -> blocked with ERR_SKILL_EXTERNAL_SYMLINK_BLOCKED, nothing copied
    leak_sym = skills_dir / "leak"
    os.symlink(ssh_dir, leak_sym)

    # (b) Valid skill containing agent-sdk-venv/pyvenv.cfg + bin/python -> sys.executable and forbidden OAuth file
    venv_skill = skills_dir / "sdk-helper"
    (venv_skill / "scripts").mkdir(parents=True)
    (venv_skill / "SKILL.md").write_text(
        "---\nname: sdk-helper\ndescription: SDK skill\n---\nRun helper.\n",
        encoding="utf-8",
    )
    (venv_skill / "scripts" / "tool.py").write_text("print('ok')\n", encoding="utf-8")
    (venv_skill / "auth.json").write_text('{"token":"secret"}', encoding="utf-8")
    sdk_venv = venv_skill / "agent-sdk-venv"
    (sdk_venv / "bin").mkdir(parents=True)
    (sdk_venv / "pyvenv.cfg").write_text("home = /usr/bin\n", encoding="utf-8")
    os.symlink(sys.executable, sdk_venv / "bin" / "python")

    bundle = _base_bundle("claude", roots)
    bundle.skills = [
        SkillItem(
            name="leak",
            scope="workspace",
            source_dir=str(leak_sym),
            description="trap",
            body_markdown="Secret\n",
            sha256=_sha("leak"),
        ),
        SkillItem(
            name="sdk-helper",
            scope="workspace",
            source_dir=str(venv_skill),
            description="SDK skill",
            body_markdown="Run helper.\n",
            sha256=_sha("sdk-helper"),
        ),
    ]

    ids = _make_ids("f901", port_uuid="0193b5e2-7c40-7a11-9b88-f9011c90e3d1")
    tx = _make_tx(tmp_path, ids, "claude", "agy", repo)
    res = compile_skills_subagents_plugins(bundle, "agy", roots, ids, tx, PortOptions(cwd_realpath=str(repo)))

    err_items = [w.item_ref for w in res.warnings if w.code == "ERR_SKILL_EXTERNAL_SYMLINK_BLOCKED"]
    assert err_items == ["leak"]
    assert not (repo / ".agents" / "skills" / "leak").exists()

    out_skill = repo / ".agents" / "skills" / "sdk-helper"
    assert (out_skill / "SKILL.md").is_file()
    assert (out_skill / "scripts" / "tool.py").is_file()
    assert not (out_skill / "agent-sdk-venv").exists()
    assert not (out_skill / "auth.json").exists()

