"""Vendor extractors for Claude Code and Antigravity (AGY / Gemini CLI)."""

from __future__ import annotations

from codex_harness.models import ExtractRequest, HarnessSpec


def extract_harness(req: ExtractRequest) -> HarnessSpec:
    """Dispatch extraction for ``req.vendor`` ('claude', 'agy', or 'both')."""
    if req.vendor == "claude":
        from codex_harness.extractors.claude import extract_claude

        return extract_claude(req).normalized()
    if req.vendor == "agy":
        from codex_harness.extractors.agy import extract_agy

        return extract_agy(req).normalized()
    if req.vendor == "both":
        from codex_harness.extractors.agy import extract_agy
        from codex_harness.extractors.claude import extract_claude

        claude_spec = extract_claude(req)
        agy_spec = extract_agy(req)
        return claude_spec.merge(agy_spec)
    raise ValueError(f"Unsupported vendor: {req.vendor!r}")


__all__ = ["extract_harness"]
