"""Module entrypoint for `python -m agentic_venv` (ARCH-01 §2)."""

from __future__ import annotations

import sys

from agentic_venv.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
