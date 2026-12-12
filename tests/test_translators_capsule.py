"""TDD test suite for Strategy C Context Capsule, Archive Transcript Renderer, & Turn Normalizer."""

from __future__ import annotations

import base64
import hashlib
import inspect
import math
import typing
from pathlib import Path

from agentic_venv.models import (
    CompactionCheckpoint,
    DiagnosticWarning,
    EnvWriteResult,
    GitRoots,
    GitWorktreeState,
    IRAssistantStep,
    IRToolPair,
    IRTurn,
    ManifestEnvItem,
    PortIds,
    SessionIR,
    TaskChecklistItem,
)
from agentic_venv.translators.capsule import (
    normalize_turns_for_target,
    render_archive_transcript,
    render_archival_transcript,
    render_capsule_markdown,
    slice_tail_window,
)
from agentic_venv.utils.paths import atomic_write_0600, ensure_dir_0700
from agentic_venv.utils.redact import externalize_and_scrub_ir


def _est_tokens(text: str) -> int:
    if not text:
        return 0
    return max(math.ceil(len(text.encode("utf-8")) / 3.6), len(text.split()))


def _sample_ids() -> PortIds:
    return PortIds(
        port_uuid="0193b5e2-7c40-7a11-9b88-4f2a1c90e3d1",
        hex_token="4f2a",
        port_id="ps-4f2a",
        agy_pv_id="pv-4f2a",
        agy_pu_id="pu-4f2a",
        target_session_id="44b8f190-55d2-4e11-8a32-9c0d1e2f3a4b",
    )


def _sample_git_state(workdir: str) -> GitWorktreeState:
    return GitWorktreeState(
        roots=GitRoots(
            is_git=True,
            git_dir=f"{workdir}/.git",
            common_dir=f"{workdir}/.git",
            worktree_root=workdir,
            main_checkout_root=workdir,
            common_repo_id_path=f"{workdir}/.git",
            case_kind="standard_or_linked",
        ),
        head_sha="a1b2c3d4e5f60718293a4b5c6d7e8f9012345678",
        branch="port/ps-4f2a/feat/auth",
        staged_files=["src/parser.py", "src/ir.py"],
        unstaged_files=["src/cli.py", "src/models.py", "README.md"],
        untracked_files=["tests/test_ir.py"],
        copied_ignored_files=[".env.local"],
        submodule_statuses={"vendor/libfoo": "+99887766 (dirty)"},
    )


def test_normalize_coalesces_consecutive_empty_step_user_and_system_turns() -> None:
    raw_turns = [
        IRTurn(
            turn_index=0,
            timestamp="2026-12-11T19:00:00Z",
            user_kind="human",
            user_text="Run full integration test suite.",
            steps=[],
            transcript_line_span=(10, 14),
        ),
        IRTurn(
            turn_index=1,
            timestamp="2026-12-11T19:01:00Z",
            user_kind="system_notification",
            user_text="[Message] Subagent scanner completed.",
            steps=[],
            transcript_line_span=(15, 20),
        ),
        IRTurn(
            turn_index=2,
            timestamp="2026-12-11T19:02:00Z",
            user_kind="system_notification",
            user_text="[Message] Background task-4 exited 0.",
            steps=[IRAssistantStep(text="All background checks succeeded.")],
            transcript_line_span=(21, 30),
        ),
    ]

    norm = normalize_turns_for_target(raw_turns, dst="claude", handoff_note="Confirm readiness.")

    assert len(norm) == 1
    assert norm[0].turn_index == 0
    assert norm[0].user_kind == "human"
    assert norm[0].user_text.startswith("Run full integration test suite.")
    assert "\n\n### [System Notification @ 2026-12-11T19:01:00Z]\n[Message] Subagent scanner completed." in norm[0].user_text
    assert "\n\n### [System Notification @ 2026-12-11T19:02:00Z]\n[Message] Background task-4 exited 0." in norm[0].user_text
    assert norm[0].transcript_line_span == (10, 30)
    assert len(norm[0].steps) == 1
    assert norm[0].steps[0].text == "All background checks succeeded."


def test_normalize_inserts_claude_bridge_step_after_trailing_tool_pairs() -> None:
    raw_turns = [
        IRTurn(
            turn_index=0,
            timestamp="2026-12-11T19:05:00Z",
            user_kind="human",
            user_text="Inspect repository layout.",
            steps=[
                IRAssistantStep(
                    thinking=["Let me run ls first."],
                    text="Checking workspace files.",
                    tool_pairs=[
                        IRToolPair(
                            call_id="toolu_01abcDEF999",
                            tool_name="Bash",
                            arguments={"command": "ls -la"},
                            output_text="README.md\nsrc/\n",
                            status="ok",
                        )
                    ],
                )
            ],
        ),
        IRTurn(
            turn_index=1,
            timestamp="2026-12-11T19:06:00Z",
            user_kind="human",
            user_text="Now check tests.",
            steps=[
                IRAssistantStep(
                    thinking=["Running pytest."],
                    text="",
                    tool_pairs=[
                        IRToolPair(
                            call_id="toolu_02xyzUVW888",
                            tool_name="Bash",
                            arguments={"command": "pytest -q"},
                            output_text="12 passed\n",
                            status="ok",
                        )
                    ],
                )
            ],
        ),
    ]

    norm_claude = normalize_turns_for_target(raw_turns, dst="claude", handoff_note="Confirm readiness.")
    assert len(norm_claude) == 2
    for turn in norm_claude:
        assert len(turn.steps) == 2
        assert turn.steps[0].thinking == []  # Foreign/unsigned thinking omitted on -> claude
        assert turn.steps[-1].tool_pairs == []
        assert turn.steps[-1].text == "[Ported session: tool step completed prior to next input]"

    # On -> codex, foreign thinking stays on IRAssistantStep (for event_msg.agent_reasoning) and no Claude bridge is needed
    norm_codex = normalize_turns_for_target(raw_turns, dst="codex", handoff_note="Confirm readiness.")
    assert len(norm_codex) == 2
    assert norm_codex[0].steps[0].thinking == ["Let me run ls first."]
    assert len(norm_codex[0].steps) == 1


def test_normalize_folds_handoff_into_trailing_unanswered_user_turn() -> None:
    raw_turns = [
        IRTurn(
            turn_index=0,
            timestamp="2026-12-11T19:10:00Z",
            user_kind="human",
            user_text="Fix the race condition in worker.py",
            steps=[IRAssistantStep(text="Investigating worker.py lock handling.")],
        ),
        IRTurn(
            turn_index=1,
            timestamp="2026-12-11T19:12:00Z",
            user_kind="human",
            user_text="Also add a regression test before committing",
            steps=[],  # Interrupted by Ctrl-C before assistant responded
        ),
    ]

    norm = normalize_turns_for_target(
        raw_turns,
        dst="claude",
        handoff_note="Session ported (ps-4f2a). Review capsule and continue.",
    )
    # Input turns must not be mutated
    assert raw_turns[1].steps == []

    assert len(norm) == 2
    assert all(len(t.steps) >= 1 for t in norm)
    assert "Also add a regression test before committing" in norm[-1].user_text
    assert "Session ported (ps-4f2a). Review capsule and continue." in norm[-1].user_text
    assert norm[-1].steps[-1].tool_pairs == []
    assert norm[-1].steps[-1].text != ""


def test_normalize_codex_keeps_real_turn1_prompt_first_for_threads_preview() -> None:
    # Case 1: Turn 0 is a system_notification (steps=[]) ahead of Turn 1 human prompt
    turns_with_leading_sys = [
        IRTurn(
            turn_index=0,
            timestamp="2026-12-11T18:59:00Z",
            user_kind="system_notification",
            user_text="[Ported Session Context Capsule]\nBoilerplate header that would pollute preview",
            steps=[],
        ),
        IRTurn(
            turn_index=1,
            timestamp="2026-12-11T19:00:00Z",
            user_kind="human",
            user_text="Implement OAuth2 PKCE token refresh in auth_client.py",
            steps=[IRAssistantStep(text="Starting PKCE implementation.")],
        ),
    ]
    norm1 = normalize_turns_for_target(turns_with_leading_sys, dst="codex", handoff_note="Ready.")
    assert norm1[0].user_text.startswith("Implement OAuth2 PKCE token refresh in auth_client.py")
    assert "[Ported Session Context Capsule]" in norm1[0].user_text

    # Case 2: Turn 0 is a compaction_summary turn (steps != []) followed by Turn 1 human prompt
    turns_with_compaction_first = [
        IRTurn(
            turn_index=0,
            timestamp="2026-12-11T18:50:00Z",
            user_kind="compaction_summary",
            user_text="[Ported Session Context Capsule] Summary of compacted work",
            steps=[IRAssistantStep(text="Acknowledged summary.")],
        ),
        IRTurn(
            turn_index=1,
            timestamp="2026-12-11T19:00:00Z",
            user_kind="human",
            user_text="Add SQLite WAL retry backoff to storage.py",
            steps=[IRAssistantStep(text="Updating storage.py.")],
        ),
    ]
    norm2 = normalize_turns_for_target(turns_with_compaction_first, dst="codex", handoff_note="Ready.")
    assert norm2[0].user_text.startswith("Add SQLite WAL retry backoff to storage.py")

    # Case 3: Single unanswered Turn 0 human prompt with handoff folded in
    single_unanswered = [
        IRTurn(
            turn_index=0,
            timestamp="2026-12-11T19:00:00Z",
            user_kind="human",
            user_text="Migrate billing webhook handler to v2",
            steps=[],
        )
    ]
    norm3 = normalize_turns_for_target(
        single_unanswered,
        dst="codex",
        handoff_note="[Ported Session Context Capsule] Read .port_session/ps-4f2a/capsule.md",
    )
    assert norm3[0].user_text.startswith("Migrate billing webhook handler to v2")


def test_normalize_preserves_multi_iteration_assistant_steps() -> None:
    multi_step_turn = IRTurn(
        turn_index=0,
        timestamp="2026-12-11T19:00:00Z",
        user_kind="human",
        user_text="Read config, edit port, and run unit tests.",
        steps=[
            IRAssistantStep(
                thinking=["Step 1: read config."],
                text="Reading config.",
                tool_pairs=[
                    IRToolPair(call_id="c1", tool_name="read_file", arguments={"path": "cfg.toml"}, output_text="port = 8080"),
                    IRToolPair(call_id="c2", tool_name="read_file", arguments={"path": "app.py"}, output_text="run(8080)"),
                ],
            ),
            IRAssistantStep(
                thinking=["Step 2: patch port."],
                text="Applying patch.",
                tool_pairs=[
                    IRToolPair(
                        call_id="c3",
                        call_kind="custom",
                        tool_name="apply_patch",
                        arguments={"_custom_raw_input": "*** Begin Patch\n..."},
                        output_text="Success",
                    )
                ],
            ),
            IRAssistantStep(
                thinking=["Step 3: summarize."],
                text="Updated port to 9090 and verified.",
                tool_pairs=[],
            ),
        ],
    )

    norm = normalize_turns_for_target([multi_step_turn], dst="codex", handoff_note="")
    assert len(norm) == 1
    assert len(norm[0].steps) == 3
    assert [len(s.tool_pairs) for s in norm[0].steps] == [2, 1, 0]
    assert norm[0].steps[1].tool_pairs[0].call_kind == "custom"
    assert norm[0].steps[2].text == "Updated port to 9090 and verified."


def test_normalize_repairs_dangling_running_and_cleared_tool_calls_1to1() -> None:
    turn = IRTurn(
        turn_index=0,
        timestamp="2026-12-11T19:10:00Z",
        user_kind="human",
        user_text="Run suite and background watcher",
        steps=[
            IRAssistantStep(
                text="Launching tools.",
                tool_pairs=[
                    IRToolPair(
                        call_id="call_dangling_1",
                        tool_name="Bash",
                        arguments={"command": "pytest"},
                        output_text="",
                        status="interrupted_repaired",
                    ),
                    IRToolPair(
                        call_id="task-42",
                        tool_name="run_command",
                        arguments={"command": "npm run watch"},
                        output_text="",
                        status="running_detached",
                    ),
                    IRToolPair(
                        call_id="",  # Missing call_id should also be deterministically populated
                        tool_name="read_file",
                        arguments={"path": "big.log"},
                        output_text="",
                        status="cleared",
                    ),
                ],
            )
        ],
    )

    norm = normalize_turns_for_target([turn], dst="claude", handoff_note="Confirm.")
    pairs = norm[0].steps[0].tool_pairs
    assert len(pairs) == 3
    assert pairs[0].output_text == "[Ported session: tool execution was interrupted/in-progress at port time]"
    assert pairs[1].output_text == "[Ported session: background task task-42 spawned; status=RUNNING at step time]"
    assert pairs[2].call_id != ""
    assert pairs[2].output_text == "[Ported session: historical tool output cleared by source harness]"
    # Plus Claude trailing tool-pair bridge step
    assert norm[0].steps[-1].tool_pairs == []


def test_normalize_handles_builtin_self_contained_tool_calls_as_1to1_pair() -> None:
    turn = IRTurn(
        turn_index=0,
        timestamp="2026-12-11T19:11:00Z",
        user_kind="human",
        user_text="Search Python 3.12 release notes",
        steps=[
            IRAssistantStep(
                text="Searching web.",
                tool_pairs=[
                    IRToolPair(
                        call_id="",
                        call_kind="builtin_self_contained",
                        tool_name="web_search_call",
                        arguments={"query": "Python 3.12 PEP 695"},
                        output_text="",
                        status="ok",
                    )
                ],
            ),
            IRAssistantStep(text="Found PEP 695 type parameter syntax details."),
        ],
    )

    norm = normalize_turns_for_target([turn], dst="claude", handoff_note="")
    pair = norm[0].steps[0].tool_pairs[0]
    assert pair.call_id != ""
    assert pair.call_kind == "builtin_self_contained"
    assert "web_search_call" in pair.output_text
    assert pair.output_text.strip() != ""


def test_slice_tail_window_enforces_token_and_byte_budgets_atomically() -> None:
    turns = [
        IRTurn(
            turn_index=i,
            timestamp=f"2026-12-11T19:{i:02d}:00Z",
            user_kind="human",
            user_text=f"Turn {i} request: " + ("alpha beta gamma delta " * 40),
            steps=[
                IRAssistantStep(
                    text=f"Turn {i} step 1",
                    tool_pairs=[
                        IRToolPair(
                            call_id=f"call_{i:04d}",
                            tool_name="Bash",
                            arguments={"cmd": f"echo {i}"},
                            output_text=f"output {i}: " + ("word " * 80),
                            status="ok",
                        )
                    ],
                ),
                IRAssistantStep(text=f"Turn {i} completed cleanly."),
            ],
        )
        for i in range(20)
    ]

    # Byte-constrained tail slice
    tail_by_bytes = slice_tail_window(turns, max_tokens=64_000, max_bytes=6_000)
    assert 1 <= len(tail_by_bytes) < len(turns)
    assert [t.turn_index for t in tail_by_bytes] == list(range(20 - len(tail_by_bytes), 20))
    total_json_bytes = sum(len(t.model_dump_json().encode("utf-8")) for t in tail_by_bytes)
    assert total_json_bytes <= 6_000
    # Verify pair atomicity: every kept turn still has both steps and its intact 1:1 tool_pair
    for t in tail_by_bytes:
        assert len(t.steps) == 2
        assert len(t.steps[0].tool_pairs) == 1
        assert t.steps[0].tool_pairs[0].output_text.startswith("output ")

    # Token-constrained tail slice
    tail_by_tokens = slice_tail_window(turns, max_tokens=900, max_bytes=262_144)
    assert 1 <= len(tail_by_tokens) < len(turns)
    assert [t.turn_index for t in tail_by_tokens] == list(range(20 - len(tail_by_tokens), 20))


def test_slice_tail_window_never_skips_middle_turns_and_handles_oversized_last_turn() -> None:
    small_turn_0 = IRTurn(
        turn_index=0,
        timestamp="2026-12-11T19:00:00Z",
        user_kind="human",
        user_text="tiny early turn",
        steps=[IRAssistantStep(text="ok")],
    )
    huge_middle_turn_1 = IRTurn(
        turn_index=1,
        timestamp="2026-12-11T19:01:00Z",
        user_kind="human",
        user_text="huge turn " + ("x" * 12_000),
        steps=[IRAssistantStep(text="y" * 12_000)],
    )
    small_turn_2 = IRTurn(
        turn_index=2,
        timestamp="2026-12-11T19:02:00Z",
        user_kind="human",
        user_text="tiny final turn",
        steps=[IRAssistantStep(text="done")],
    )

    sliced = slice_tail_window([small_turn_0, huge_middle_turn_1, small_turn_2], max_tokens=64_000, max_bytes=5_000)
    # Must ONLY include [small_turn_2] and NOT skip huge_middle_turn_1 to include small_turn_0!
    assert [t.turn_index for t in sliced] == [2]

    # When even the final turn alone exceeds the budget, returns [] rather than splitting inside the turn
    oversized_only = slice_tail_window([huge_middle_turn_1], max_tokens=50, max_bytes=500)
    assert oversized_only == []


def test_render_capsule_markdown_contains_all_7_spec03_sections_in_exact_order(tmp_path: Path) -> None:
    ids = _sample_ids()
    archive_dir = tmp_path / "archives" / ids.port_uuid
    ir = SessionIR(
        source_vendor="claude",
        source_cli_version="2.1.7",
        session_id="7b401ce9-10e1-4ea0-baa2-678179370b4b",
        source_cwd_realpath=str(tmp_path),
        title="Auth refactor & Strategy C validator",
        source_model="claude-sonnet-4-20250514",
        source_effort="high",
        plan_markdown="1. Parse DAG\n2. Validate read-back",
        compaction_checkpoints=[
            CompactionCheckpoint(
                summary_text="Foreign thinking mapped exclusively to Codex event_msg.agent_reasoning.",
                timestamp="2026-12-11T18:30:00Z",
            )
        ],
        tasks=[
            TaskChecklistItem(item_id="1", subject="Index full UUID DAG", status="completed"),
            TaskChecklistItem(item_id="2", subject="Wire Strategy C read-back validator", status="in_progress"),
            TaskChecklistItem(item_id="3", subject="Add rollback SHA-256 drift tests", status="pending", blocked_by=["2"]),
        ],
        turns=[
            IRTurn(
                turn_index=0,
                timestamp="2026-12-11T19:15:00Z",
                user_kind="human",
                user_text="Verify built-in web search and rollout watermark.",
                steps=[
                    IRAssistantStep(
                        text="Checked search and watermark.",
                        tool_pairs=[
                            IRToolPair(
                                call_id="call_ws_1",
                                call_kind="builtin_self_contained",
                                tool_name="web_search_call",
                                arguments={"query": "sqlite wal mode"},
                                output_text="[Ported session: self-contained web_search_call completed (status=ok)]",
                                status="ok",
                            ),
                            IRToolPair(
                                call_id="call_big_1",
                                tool_name="Bash",
                                arguments={"command": "cat big.log"},
                                output_text="head...\n... [Externalized 48120 B] ...\ntail",
                                blob_sha256="9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08",
                                blob_rel_path="blobs/9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08.txt",
                                blob_bytes=48_120,
                                status="ok",
                            ),
                        ],
                    )
                ],
            )
        ],
    )
    env_res = EnvWriteResult(
        manifest_items=[
            ManifestEnvItem(
                category="mcp_server",
                logical_name="github",
                source_scope="workspace",
                target_scope="workspace_config",
                source_digest_sha256="a1b2c3",
                target_rel_path=".codex/config.toml",
                status="ported",
            )
        ],
        agy_plugin_ids=["ps-4f2a", "pv-4f2a"],
    )
    warnings = [
        DiagnosticWarning(
            code="WARN_DANGLING_TOOL_REPAIRED",
            severity="warning",
            message="Repaired 1 interrupted tool call.",
        )
    ]

    capsule = render_capsule_markdown(
        ir,
        _sample_git_state(str(tmp_path)),
        env_res,
        warnings,
        ids,
        "codex",
        "0.174.0",
        "hybrid",
        str(tmp_path),
        "new",
        archive_dir,
        False,
    )

    expected_headers = [
        "## 1. Session Lineage",
        "## 2. Git, Worktree & Dirty-State Summary",
        "## 3. Active Tasks & Plan Checklist",
        "## 4. Key Decisions & Compaction Context",
        "## 5. Pair-Atomic Recent Turn Window",
        "## 6. Ported Environment & Degradations",
        "## 7. Archive & Externalized Blob Pointers",
    ]
    positions = [capsule.index(h) for h in expected_headers]
    assert positions == sorted(positions)

    assert "ps-4f2a" in capsule
    assert ids.port_uuid in capsule
    assert "claude->codex" in capsule or ("claude@2.1.7" in capsule and "codex@0.174.0" in capsule)
    assert "Do NOT revert" in capsule
    assert "src/parser.py" in capsule
    assert "- [x] Index full UUID DAG" in capsule
    assert "- [-] Wire Strategy C read-back validator" in capsule
    assert "- [ ] Add rollback SHA-256 drift tests" in capsule
    assert "Foreign thinking mapped exclusively to Codex event_msg.agent_reasoning." in capsule
    assert "web_search_call" in capsule
    assert "WARN_DANGLING_TOOL_REPAIRED" in capsule
    assert ".codex/config.toml" in capsule
    assert "blobs/9f86d081884c" in capsule
    assert "48,120 B" in capsule or "48120 B" in capsule


def test_render_capsule_markdown_enforces_8000_token_and_32kb_ceiling_by_trimming_sec5_then_sec4(
    tmp_path: Path,
) -> None:
    ids = _sample_ids()
    archive_dir = tmp_path / "archives" / ids.port_uuid
    turns = [
        IRTurn(
            turn_index=i,
            timestamp=f"2026-12-11T18:{i % 60:02d}:00Z",
            user_kind="human",
            user_text=f"Turn {i + 1} detailed engineering prompt: " + ("refactor module check invariant " * 35),
            steps=[
                IRAssistantStep(
                    text=f"Turn {i + 1} executing verification.",
                    tool_pairs=[
                        IRToolPair(
                            call_id=f"toolu_{i:024d}",
                            tool_name="Bash",
                            arguments={"command": f"pytest tests/test_mod_{i}.py"},
                            output_text=f"PASS mod_{i}: " + ("assertion verified green " * 45),
                            status="ok",
                        )
                    ],
                ),
                IRAssistantStep(text=f"Turn {i + 1} summary complete."),
            ],
        )
        for i in range(35)
    ]
    ir = SessionIR(
        source_vendor="agy",
        source_cli_version="1.5.29",
        session_id="7b401ce9-10e1-4ea0-baa2-678179370b4b",
        source_cwd_realpath=str(tmp_path),
        compaction_checkpoints=[
            CompactionCheckpoint(
                summary_text="Compaction checkpoint notes: " + ("architectural constraint verified " * 250),
                timestamp="2026-12-11T17:00:00Z",
            )
        ],
        tasks=[
            TaskChecklistItem(item_id=str(i), subject=f"Task item {i}: verify subsystem {i}", status="pending")
            for i in range(40)
        ],
        turns=turns,
    )
    _, spanned_turns = render_archival_transcript(ir)
    ir.turns = spanned_turns

    capsule = render_capsule_markdown(
        ir,
        _sample_git_state(str(tmp_path)),
        EnvWriteResult(),
        [],
        ids,
        "claude",
        "2.1.7",
        "hybrid",
        str(tmp_path),
        "new",
        archive_dir,
        False,
    )

    assert len(capsule.encode("utf-8")) <= 32_768
    assert _est_tokens(capsule) <= 8_000
    # Elided earlier turns must cite exact transcript.md#L<start>-L<end>
    assert f"{archive_dir / 'transcript.md'}#L" in capsule
    # Latest turn (Turn 35) must be kept intact with both its tool pair and final step
    assert "Turn 35" in capsule
    assert "PASS mod_34" in capsule
    # Sections 1-7 must all still exist
    for idx in range(1, 8):
        assert f"## {idx}. " in capsule


def test_render_capsule_markdown_scrubs_secrets_via_redact_and_preserves_ids(tmp_path: Path) -> None:
    ids = _sample_ids()
    archive_dir = tmp_path / "archives" / ids.port_uuid
    anthropic_secret = "sk-ant-api03-ABCDEFGHIJKLMNOPQRSTUVWXYZ012345"
    github_secret = "ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789ab"

    ir = SessionIR(
        source_vendor="claude",
        source_cli_version="2.1.7",
        session_id="7b401ce9-10e1-4ea0-baa2-678179370b4b",
        source_cwd_realpath=str(tmp_path),
        compaction_checkpoints=[
            CompactionCheckpoint(summary_text=f"Used key {anthropic_secret} during debug.")
        ],
        tasks=[
            TaskChecklistItem(item_id="1", subject=f"Rotate token {github_secret}", status="in_progress")
        ],
        turns=[
            IRTurn(
                turn_index=0,
                timestamp="2026-12-11T19:20:00Z",
                user_kind="human",
                user_text=f"export API_KEY={anthropic_secret}",
                steps=[
                    IRAssistantStep(
                        text=f"Scrubbing {github_secret}",
                        tool_pairs=[
                            IRToolPair(
                                call_id="toolu_01PRESERVE_THIS_ID_9999",
                                tool_name="Bash",
                                arguments={"env": f"Authorization: Bearer {github_secret}"},
                                output_text=f"CLIENT_SECRET=super_secret_val_{anthropic_secret}",
                                status="ok",
                            )
                        ],
                    )
                ],
            )
        ],
    )

    capsule = render_capsule_markdown(
        ir,
        _sample_git_state(str(tmp_path)),
        EnvWriteResult(),
        [],
        ids,
        "codex",
        "0.174.0",
        "hybrid",
        str(tmp_path),
        "new",
        archive_dir,
        False,
    )

    assert anthropic_secret not in capsule
    assert github_secret not in capsule
    assert "[REDACTED:" in capsule
    assert ids.port_id in capsule
    assert ids.port_uuid in capsule
    assert ids.target_session_id in capsule


def test_render_capsule_markdown_rerenders_cleanly_on_hybrid_to_capsule_fallback(tmp_path: Path) -> None:
    ids = _sample_ids()
    archive_dir = tmp_path / "archives" / ids.port_uuid
    ir = SessionIR(
        source_vendor="claude",
        source_cli_version="2.1.7",
        session_id="7b401ce9-10e1-4ea0-baa2-678179370b4b",
        source_cwd_realpath=str(tmp_path),
        turns=[
            IRTurn(
                turn_index=0,
                timestamp="2026-12-11T19:25:00Z",
                user_kind="human",
                user_text="Continue refactoring.",
                steps=[IRAssistantStep(text="Ready.")],
            )
        ],
    )
    git_state = _sample_git_state(str(tmp_path))
    env_res = EnvWriteResult()

    initial_capsule = render_capsule_markdown(
        ir, git_state, env_res, [], ids, "codex", "0.174.0", "hybrid", str(tmp_path), "new", archive_dir, False
    )
    assert "`hybrid`" in initial_capsule

    fallback_warnings = [
        DiagnosticWarning(
            code="WARN_HYBRID_FALLBACK_TO_CAPSULE",
            severity="warning",
            message="Read-back validator detected rollout schema mismatch; fell back to capsule.",
        )
    ]
    rerendered_capsule = render_capsule_markdown(
        ir,
        git_state,
        env_res,
        fallback_warnings,
        ids,
        "codex",
        "0.174.0",
        "capsule",
        str(tmp_path),
        "new",
        archive_dir,
        False,
        fallback_reason="Read-back validator rollout schema mismatch",
    )
    assert "`capsule`" in rerendered_capsule
    assert "WARN_HYBRID_FALLBACK_TO_CAPSULE" in rerendered_capsule
    assert "Read-back validator rollout schema mismatch" in rerendered_capsule


def test_render_capsule_markdown_sandbox_expose_archive_notice(tmp_path: Path) -> None:
    ids = _sample_ids()
    archive_dir = tmp_path / "archives" / ids.port_uuid
    ir = SessionIR(
        source_vendor="agy",
        source_cli_version="1.5.29",
        session_id="7b401ce9-10e1-4ea0-baa2-678179370b4b",
        source_cwd_realpath=str(tmp_path),
    )
    git_state = _sample_git_state(str(tmp_path))

    isolated = render_capsule_markdown(
        ir, git_state, EnvWriteResult(), [], ids, "codex", "0.174.0", "capsule", str(tmp_path), "new", archive_dir, False
    )
    assert "host-isolated" in isolated
    assert "--expose-archive" in isolated

    exposed = render_capsule_markdown(
        ir, git_state, EnvWriteResult(), [], ids, "codex", "0.174.0", "capsule", str(tmp_path), "new", archive_dir, True
    )
    assert "host-isolated" not in exposed
    assert "--expose-archive" in exposed


def test_render_archival_transcript_line_numbered_untruncated_and_exact_turn_spans(
    hermetic_env: dict[str, Path],
) -> None:
    ids = _sample_ids()
    archive_dir = ensure_dir_0700(hermetic_env["port_home"] / "archives" / ids.port_uuid)
    blobs_dir = ensure_dir_0700(archive_dir / "blobs")

    # >16 KB multi-line text output + inline base64 PNG media payload
    large_lines = [f"log-entry-{idx:04d}: " + ("detailed_diagnostic_payload_" * 3) for idx in range(300)]
    large_text = "\n".join(large_lines)
    assert len(large_text.encode("utf-8")) > 16_384
    expected_text_sha = hashlib.sha256(large_text.encode("utf-8")).hexdigest()

    raw_png = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDRfake_png_bytes"
    expected_png_sha = hashlib.sha256(raw_png).hexdigest()
    data_uri = "data:image/png;base64," + base64.b64encode(raw_png).decode("ascii")

    ir = SessionIR(
        source_vendor="claude",
        source_cli_version="2.1.7",
        session_id="7b401ce9-10e1-4ea0-baa2-678179370b4b",
        source_cwd_realpath=str(hermetic_env["home"]),
        title="Full archival test",
        archival_pre_compaction_turns=[
            IRTurn(
                turn_index=0,
                timestamp="2026-12-11T17:00:00Z",
                user_kind="human",
                user_text="Early pre-compaction prompt",
                steps=[IRAssistantStep(text="Early pre-compaction answer")],
            )
        ],
        compaction_checkpoints=[
            CompactionCheckpoint(summary_text="Compacted early context.", timestamp="2026-12-11T18:00:00Z")
        ],
        turns=[
            IRTurn(
                turn_index=0,
                timestamp="2026-12-11T19:00:00Z",
                user_kind="human",
                user_text="Dump full diagnostic log",
                steps=[
                    IRAssistantStep(
                        thinking=["Will dump log and capture screenshot."],
                        text="Running log dump.",
                        tool_pairs=[
                            IRToolPair(
                                call_id="toolu_big_log",
                                tool_name="Bash",
                                arguments={"command": "cat diag.log"},
                                output_text=large_text,
                                status="ok",
                            ),
                            IRToolPair(
                                call_id="toolu_screen",
                                tool_name="screenshot",
                                arguments={},
                                output_text=data_uri,
                                status="ok",
                            ),
                        ],
                    )
                ],
            ),
            IRTurn(
                turn_index=1,
                timestamp="2026-12-11T19:05:00Z",
                user_kind="human",
                user_text="Summarize final status",
                steps=[IRAssistantStep(text="All diagnostics clean.")],
            ),
        ],
    )

    # Alias compatibility check
    assert render_archive_transcript is render_archival_transcript

    transcript_md, spanned_turns = render_archival_transcript(ir)
    transcript_path = archive_dir / "transcript.md"
    atomic_write_0600(transcript_path, transcript_md)

    # Stage 2 & 3 externalization writes matching blobs/<sha256>.<ext> files
    externalize_and_scrub_ir(ir, blobs_dir, redact=True)
    assert (blobs_dir / f"{expected_text_sha}.txt").is_file()
    assert (blobs_dir / f"{expected_png_sha}.png").is_file()

    physical_lines = transcript_path.read_text(encoding="utf-8").splitlines()
    assert len(physical_lines) > 310

    # Every physical line must carry its exact 1-based line number prefix
    for idx, line in enumerate(physical_lines, start=1):
        assert line.startswith(f"L{idx:04d}: ")

    # >16 KB text must be UNTRUNCATED in transcript.md AND reference blobs/<sha256>.txt
    assert "log-entry-0000:" in transcript_md
    assert "log-entry-0150:" in transcript_md
    assert "log-entry-0299:" in transcript_md
    assert f"blobs/{expected_text_sha}.txt" in transcript_md

    # Base64 media must NOT dump raw base64 data URI, and must link to blobs/<sha256>.png
    assert data_uri not in transcript_md
    assert f"blobs/{expected_png_sha}.png" in transcript_md

    # Pre-compaction turn and checkpoint are preserved
    assert "Early pre-compaction prompt" in transcript_md
    assert "Compacted early context." in transcript_md

    # Returned turn spans must point to exact 1-based physical line ranges in transcript.md
    assert len(spanned_turns) == 2
    s0_start, s0_end = spanned_turns[0].transcript_line_span
    s1_start, s1_end = spanned_turns[1].transcript_line_span
    assert 1 <= s0_start < s0_end < s1_start <= s1_end <= len(physical_lines)
    turn0_slice = "\n".join(physical_lines[s0_start - 1 : s0_end])
    turn1_slice = "\n".join(physical_lines[s1_start - 1 : s1_end])
    assert "Dump full diagnostic log" in turn0_slice
    assert "log-entry-0299:" in turn0_slice
    assert "Summarize final status" not in turn0_slice
    assert "Summarize final status" in turn1_slice
    assert "All diagnostics clean." in turn1_slice


def test_sec2_dirty_state_guardrail_preserved_under_long_paths_truncation(tmp_path: Path) -> None:
    ids = _sample_ids()
    archive_dir = tmp_path / "archives" / ids.port_uuid
    long_prefix = "packages/deeply/nested/enterprise/monorepo/service_subsystem_alpha_beta_gamma_delta/src/components/"
    git_state = _sample_git_state(str(tmp_path))
    git_state.staged_files = [f"{long_prefix}StagedComponentFileNumber_{i:03d}.tsx" for i in range(30)]
    git_state.unstaged_files = [f"{long_prefix}UnstagedModuleHandlerNumber_{i:03d}.tsx" for i in range(30)]
    git_state.untracked_files = [f"{long_prefix}UntrackedFixturePayloadNumber_{i:03d}.json" for i in range(30)]
    git_state.copied_ignored_files = [f"{long_prefix}.env.development.local.{i:03d}" for i in range(30)]
    git_state.submodule_statuses = {
        f"{long_prefix}submod_{i:02d}": "+abcdef0123456789abcdef0123456789 (modified content)"
        for i in range(10)
    }

    ir = SessionIR(
        source_vendor="claude",
        source_cli_version="2.1.7",
        session_id="7b401ce9-10e1-4ea0-baa2-678179370b4b",
        source_cwd_realpath=str(tmp_path),
    )
    capsule = render_capsule_markdown(
        ir, git_state, EnvWriteResult(), [], ids, "claude", "2.1.7", "hybrid", str(tmp_path), "new", archive_dir, False
    )

    sec2_start = capsule.index("## 2. Git, Worktree & Dirty-State Summary")
    sec3_start = capsule.index("## 3. Active Tasks & Plan Checklist")
    sec2_body = capsule[sec2_start:sec3_start]
    assert _est_tokens(sec2_body) <= 600
    assert sec2_body.count("`") % 2 == 0
    assert "Do NOT revert or `git checkout` pre-existing dirty worktree changes." in sec2_body


def test_12_arg_rerender_surfaces_fallback_warning_in_lineage_and_supports_no_redact(tmp_path: Path) -> None:
    ids = _sample_ids()
    archive_dir = tmp_path / "archives" / ids.port_uuid
    raw_secret = "sk-ant-api03-ABCDEFGHIJKLMNOPQRSTUVWXYZ012345"
    ir = SessionIR(
        source_vendor="claude",
        source_cli_version="2.1.7",
        session_id="7b401ce9-10e1-4ea0-baa2-678179370b4b",
        source_cwd_realpath=str(tmp_path),
        turns=[
            IRTurn(
                turn_index=0,
                timestamp="2026-12-11T19:30:00Z",
                user_kind="human",
                user_text=f"Keep literal {raw_secret} only under redact=False",
                steps=[IRAssistantStep(text="Noted.")],
            )
        ],
    )
    warnings = [
        DiagnosticWarning(
            code="WARN_HYBRID_FALLBACK_TO_CAPSULE",
            severity="warning",
            message="Target ledger validation failed on line 4; downgraded hybrid -> capsule.",
        )
    ]

    # Exact 12-argument positional call from ARCH-01 §6
    cap_12 = render_capsule_markdown(
        ir,
        _sample_git_state(str(tmp_path)),
        EnvWriteResult(),
        warnings,
        ids,
        "claude",
        "2.1.7",
        "capsule",
        str(tmp_path),
        "new",
        archive_dir,
        False,
    )
    sec1_body = cap_12[cap_12.index("## 1. Session Lineage") : cap_12.index("## 2. Git, Worktree & Dirty-State Summary")]
    assert "Fallback" in sec1_body
    assert "downgraded hybrid -> capsule" in sec1_body

    # Explicit redact=False (--no-redact opt-out)
    cap_unredacted = render_capsule_markdown(
        ir,
        _sample_git_state(str(tmp_path)),
        EnvWriteResult(),
        [],
        ids,
        "claude",
        "2.1.7",
        "capsule",
        str(tmp_path),
        "new",
        archive_dir,
        False,
        redact=False,
    )
    assert raw_secret in cap_unredacted


def test_arch01_exact_type_hints_and_parameter_signatures() -> None:
    for fn in (
        render_archival_transcript,
        normalize_turns_for_target,
        slice_tail_window,
        render_capsule_markdown,
    ):
        hints = typing.get_type_hints(fn)
        assert "return" in hints

    assert list(inspect.signature(render_archival_transcript).parameters) == ["ir"]
    assert list(inspect.signature(normalize_turns_for_target).parameters) == ["turns", "dst", "handoff_note"]
    assert list(inspect.signature(slice_tail_window).parameters) == ["turns", "max_tokens", "max_bytes"]
    assert list(inspect.signature(render_capsule_markdown).parameters)[:12] == [
        "ir",
        "git_state",
        "env_res",
        "all_warnings",
        "ids",
        "dst",
        "dst_ver",
        "strategy",
        "target_cwd",
        "wt_mode",
        "archive_dir",
        "expose_archive",
    ]


def test_normalize_coalesces_adjacent_prose_only_steps_and_handles_codex_thinking_only_turn() -> None:
    # IMP-1 Part 1: Consecutive prose-only steps (tool_pairs == []) must coalesce so Claude never emits assistant->assistant
    turn_prose_neighbors = IRTurn(
        turn_index=0,
        timestamp="2026-12-11T20:00:00Z",
        user_kind="human",
        user_text="Explain the bug and patch it.",
        steps=[
            IRAssistantStep(thinking=["  ", "Thought A"], text="First commentary paragraph.", tool_pairs=[]),
            IRAssistantStep(thinking=["Thought B"], text="Second commentary paragraph before tool.", tool_pairs=[
                IRToolPair(call_id="c_patch", tool_name="Bash", arguments={"cmd": "pytest"}, output_text="1 passed")
            ]),
            IRAssistantStep(thinking=[""], text="Post-tool note 1.", tool_pairs=[]),
            IRAssistantStep(thinking=["Final check"], text="Post-tool note 2 (final).", tool_pairs=[]),
        ],
    )

    norm_claude = normalize_turns_for_target([turn_prose_neighbors], dst="claude", handoff_note="")
    assert len(norm_claude) == 1
    # Step 0+1 merged into one tool-bearing step; Step 2+3 merged into one final prose step
    assert len(norm_claude[0].steps) == 2
    assert len(norm_claude[0].steps[0].tool_pairs) == 1
    assert "First commentary paragraph.\n\nSecond commentary paragraph before tool." == norm_claude[0].steps[0].text
    assert norm_claude[0].steps[1].tool_pairs == []
    assert "Post-tool note 1.\n\nPost-tool note 2 (final)." == norm_claude[0].steps[1].text
    # Every non-final step must carry >= 1 tool_pair
    assert all(len(s.tool_pairs) >= 1 for s in norm_claude[0].steps[:-1])

    # IMP-1 Part 2: Thinking-only turn on -> codex filters blank thinking AND ensures non-empty assistant text
    thinking_only_turn = IRTurn(
        turn_index=0,
        timestamp="2026-12-11T20:05:00Z",
        user_kind="human",
        user_text="Analyze lock contention.",
        steps=[
            IRAssistantStep(thinking=["   ", "Inspecting mutex order."], text="", tool_pairs=[]),
            IRAssistantStep(thinking=["No deadlock found."], text="   ", tool_pairs=[]),
        ],
    )
    norm_codex = normalize_turns_for_target([thinking_only_turn], dst="codex", handoff_note="")
    assert len(norm_codex) == 1
    assert len(norm_codex[0].steps) == 1
    assert norm_codex[0].steps[0].thinking == ["Inspecting mutex order.", "No deadlock found."]
    assert norm_codex[0].steps[0].text.strip() != ""


def test_render_capsule_markdown_stage2_blob_sha_precedes_stage3_redaction_on_raw_ir(tmp_path: Path) -> None:
    # IMP-2: Raw >16 KB output ~16,395 bytes where redacting a 45-char secret shrinks text below 16,384 bytes
    ids = _sample_ids()
    archive_dir = tmp_path / "archives" / ids.port_uuid
    secret_key = "sk-ant-api03-ABCDEFGHIJKLMNOPQRSTUVWXYZ012345"  # 45 chars -> [REDACTED:ANTHROPIC_KEY] (24 chars)
    padding = "log_line_ok_0123456789abcdef\n" * 563  # 29 * 563 + 59 = 16,386 bytes
    raw_large_output = f"API_KEY_LEAK={secret_key}\n{padding}"
    raw_bytes = raw_large_output.encode("utf-8")
    assert 16_385 <= len(raw_bytes) <= 16_403  # Shrinks below 16,384 if scrubbed BEFORE Stage-2 check!
    expected_raw_sha = hashlib.sha256(raw_bytes).hexdigest()

    # Valid 40-char base64 payload starting with AIza + 36 'B's (matches _SEC_GOOGLE_RE if scrubbed before Stage-2!)
    tricky_b64 = "AIza" + ("B" * 36)
    tricky_raw_media = base64.b64decode(tricky_b64)
    expected_media_sha = hashlib.sha256(tricky_raw_media).hexdigest()

    env_res = EnvWriteResult(cli_flags=["--model", "gpt-5", f"--header=Bearer {secret_key}"])
    ir = SessionIR(
        source_vendor="claude",
        source_cli_version="2.1.7",
        session_id="7b401ce9-10e1-4ea0-baa2-678179370b4b",
        source_cwd_realpath=str(tmp_path) + "\ninjected_newline_cwd",
        turns=[
            IRTurn(
                turn_index=0,
                timestamp="2026-12-11T20:10:00Z",
                user_kind="human",
                user_text="Check service logs",
                steps=[
                    IRAssistantStep(
                        text="Captured service logs.",
                        tool_pairs=[
                            IRToolPair(
                                call_id="call_raw_16k",
                                tool_name="Bash\ninjected",
                                arguments={"cmd": "cat app.log"},
                                output_text=raw_large_output,
                                status="ok",
                            ),
                            IRToolPair(
                                call_id="call_tricky_media",
                                tool_name="screenshot",
                                arguments={},
                                output_text=f"data:image/png;base64,{tricky_b64}",
                                status="ok",
                            ),
                        ],
                    )
                ],
            )
        ],
    )

    # MIN-1 check: pathological newlines in source_cwd_realpath / tool_name must never break physical line numbering
    transcript_md, _ = render_archival_transcript(ir)
    for idx, line in enumerate(transcript_md.splitlines(), start=1):
        assert line.startswith(f"L{idx:04d}: ")

    capsule = render_capsule_markdown(
        ir,
        _sample_git_state(str(tmp_path)),
        env_res,
        [],
        ids,
        "codex",
        "0.174.0",
        "hybrid",
        str(tmp_path),
        "new",
        archive_dir,
        False,
        redact=True,
    )

    # Secret must be scrubbed everywhere (including env_res.cli_flags!)
    assert secret_key not in capsule
    # Stage-2 blob SHA-256 and raw byte count must match UNREDACTED Stage-2 payload (both >16KB text and base64 media)
    assert f"blobs/{expected_raw_sha}.txt" in capsule
    assert f"{len(raw_bytes):,} B" in capsule
    assert f"blobs/{expected_media_sha}.png" in capsule


def test_normalize_empty_turns_and_whitespace_user_text() -> None:
    # IMP-3 Part 1: Empty turns list with empty vs non-empty handoff_note
    assert normalize_turns_for_target([], dst="claude", handoff_note="   ") == []
    synthesized = normalize_turns_for_target([], dst="codex", handoff_note="Confirm capsule readiness.")
    assert len(synthesized) == 1
    assert synthesized[0].user_text == "Confirm capsule readiness."
    assert len(synthesized[0].steps) == 1
    assert synthesized[0].steps[0].text.strip() != ""

    # IMP-3 Part 2: Whitespace-only user_text with empty handoff_note gets non-empty placeholder
    blank_user_turn = IRTurn(
        turn_index=0,
        timestamp="2026-12-11T20:15:00Z",
        user_kind="human",
        user_text="   \n\t  ",
        steps=[],
    )
    norm_blank = normalize_turns_for_target([blank_user_turn], dst="claude", handoff_note="")
    assert len(norm_blank) == 1
    assert norm_blank[0].user_text.strip() != ""
    assert len(norm_blank[0].steps) == 1

    # IMP-3 Part 3: Bounded Codex Turn-0 preview prefix when Turn 0 has whitespace/non-human text and Turn 1 is huge
    huge_human_prompt = "Refactor authentication middleware pipeline\n" + ("detailed spec line " * 400)
    codex_turns = [
        IRTurn(
            turn_index=0,
            timestamp="2026-12-11T20:16:00Z",
            user_kind="human",
            user_text="   ",  # Empty attachment-only turn 0
            steps=[IRAssistantStep(text="Received attachment.")],
        ),
        IRTurn(
            turn_index=1,
            timestamp="2026-12-11T20:17:00Z",
            user_kind="human",
            user_text=huge_human_prompt,
            steps=[IRAssistantStep(text="Working on middleware.")],
        ),
    ]
    norm_codex = normalize_turns_for_target(codex_turns, dst="codex", handoff_note="")
    assert norm_codex[0].user_text.startswith("Refactor authentication middleware pipeline")
    # Must NOT duplicate all ~7.6 KB of huge_human_prompt into Turn 0
    assert len(norm_codex[0].user_text.encode("utf-8")) < 600


def test_render_capsule_markdown_handles_single_oversized_turn_within_budget(tmp_path: Path) -> None:
    # IMP-3 & MIN-2: Single massive turn exceeding _SEC5_BUDGET (kept_indices == [])
    ids = _sample_ids()
    archive_dir = tmp_path / "archives" / ids.port_uuid
    many_pairs = [
        IRToolPair(
            call_id=f"call_heavy_{i:03d}",
            tool_name="read_file",
            arguments={"path": f"src/module_{i:03d}.py"},
            output_text="def handler(): return " + ("value_check " * 40),
            status="ok",
        )
        for i in range(60)
    ]
    ir = SessionIR(
        source_vendor="codex",
        source_cli_version="0.174.0",
        session_id="7b401ce9-10e1-4ea0-baa2-678179370b4b",
        source_cwd_realpath=str(tmp_path),
        turns=[
            IRTurn(
                turn_index=0,
                timestamp="2026-12-11T20:20:00Z",
                user_kind="human",
                user_text="Audit all 60 modules in a single batch.",
                steps=[IRAssistantStep(text="Completed 60-file batch.", tool_pairs=many_pairs)],
                transcript_line_span=(7, 420),
            )
        ],
    )

    capsule = render_capsule_markdown(
        ir,
        _sample_git_state(str(tmp_path)),
        EnvWriteResult(),
        [],
        ids,
        "claude",
        "2.1.7",
        "hybrid",
        str(tmp_path),
        "new",
        archive_dir,
        False,
    )

    assert len(capsule.encode("utf-8")) <= 32_768
    assert _est_tokens(capsule) <= 8_000
    sec5 = capsule[
        capsule.index("## 5. Pair-Atomic Recent Turn Window") : capsule.index("## 6. Ported Environment & Degradations")
    ]
    expected_ref = f"{archive_dir / 'transcript.md'}#L7-L420"
    assert expected_ref in sec5
    # MIN-2: Should cite the full span once cleanly rather than duplicating two identical #L7-L420 lines
    assert sec5.count("#L7-L420") == 1

    # MIN-2 singular "Turn 1 archived at" when exactly 1 earlier turn is elided
    two_turn_ir = ir.model_copy(deep=True)
    two_turn_ir.turns.append(
        IRTurn(
            turn_index=1,
            timestamp="2026-12-11T20:25:00Z",
            user_kind="human",
            user_text="Short follow-up turn.",
            steps=[IRAssistantStep(text="Short reply.")],
            transcript_line_span=(421, 428),
        )
    )
    cap_two = render_capsule_markdown(
        two_turn_ir,
        _sample_git_state(str(tmp_path)),
        EnvWriteResult(),
        [],
        ids,
        "claude",
        "2.1.7",
        "hybrid",
        str(tmp_path),
        "new",
        archive_dir,
        False,
    )
    assert f"*(Turn 1 archived at `{archive_dir / 'transcript.md'}#L7-L420`)*" in cap_two



