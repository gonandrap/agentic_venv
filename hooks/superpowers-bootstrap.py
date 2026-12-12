#!/usr/bin/env python3
"""Codex CLI SessionStart hook — injects concise using-superpowers discipline."""

import json
import sys

CONTEXT = """Superpowers skill discipline active (Codex native skills in .codex/skills/, ~/.codex/skills/, and ~/.agents/skills/):
- If there is even a 1% chance a skill applies to the user's request, load/invoke that skill BEFORE responding, asking clarifying questions, or exploring files.
- Process skills come first, then implementation/domain skills:
  - Building/designing new work -> invoke $superpowers:brainstorming first, then $superpowers:writing-plans / $superpowers:test-driven-development.
  - Investigating bugs/failures -> invoke $superpowers:systematic-debugging first.
  - Before claiming work is complete -> invoke $superpowers:verification-before-completion.
- Announce briefly which skill you are using and follow its checklist.
- User instructions in AGENTS.md and direct user requests always take precedence over skills.
- If dispatched as a subagent for a narrow task, skip this workflow unless instructed."""


def main() -> None:
    try:
        sys.stdin.read()
    except OSError:
        pass

    print(
        json.dumps(
            {
                "hookSpecificOutput": {
                    "hookEventName": "SessionStart",
                    "additionalContext": CONTEXT,
                }
            },
            ensure_ascii=False,
        )
    )


if __name__ == "__main__":
    main()
