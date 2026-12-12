"""Module entrypoint for `python -m port_session` (ARCH-01 §2)."""

from __future__ import annotations

import sys

from port_session.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
