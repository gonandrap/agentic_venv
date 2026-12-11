"""Pre-serialization IR leaf secret scrubber and >16 KB / media blob externalizer (SPEC-03 §3)."""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import math
import re
from collections import Counter
from pathlib import Path
from typing import Any

from port_session.models import IRTurn, SessionIR
from port_session.utils.paths import atomic_write_0600, ensure_dir_0700

SEC_ENV_ASSIGN_RE: re.Pattern[str] = re.compile(
    r"(?im)^([ \t]*(?:export[ \t]+)?(?:[A-Z0-9_]*_)?(?:SECRET|TOKEN|PASSWORD|PASSWD|API_KEY|PRIVATE_KEY|ACCESS_KEY|CLIENT_SECRET)"
    r"(?:_[A-Z0-9]+)?(?<!_COUNT)(?<!_BUDGET)(?<!_LIMIT)(?<!_MAX)(?<!_MIN)(?<!_HEADER)(?<!_PATH)(?<!_FILE)(?<!_ENABLED)[ \t]*=[ \t]*)"
    r"(?![ \t]*(?:[\"\']?\$\{?[A-Za-z_]|\"\"[ \t]*(?:#|$)|\'\'[ \t]*(?:#|$)|(?:null|none|true|false|\d+)\b|<[^>]+>|(?:os\.(?:environ|getenv)|process\.env|std::env)|[#\r\n]|$))(\S[^\r\n#]*)"
)

SAFE_PREFIXES = (
    "toolu_",
    "call_",
    "msg_",
    "req_",
    "ps-",
    "pv-",
    "pu-",
    "sha1-",
    "sha256-",
    "sha384-",
    "sha512-",
    "sha256:",
    "http://",
    "https://",
    "file://",
    "${",
)

_SEC_PEM_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]+?-----END [A-Z0-9 ]*PRIVATE KEY-----"
)
_SEC_ANTHROPIC_RE = re.compile(r"\bsk-ant-[A-Za-z0-9_-]{20,}\b")
_SEC_OPENAI_RE = re.compile(r"\bsk-(?:proj|svcacct|None)-[A-Za-z0-9_-]{20,}\b|\bsk-[A-Za-z0-9]{32,}\b")
_SEC_GITHUB_RE = re.compile(
    r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{36,}\b|\bgithub_pat_[A-Za-z0-9_]{22,}\b"
)
_SEC_GOOGLE_RE = re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b|\bya29\.[0-9A-Za-z_-]{20,}\b")
_SEC_AWS_RE = re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")
_SEC_AUTH_HDR_RE = re.compile(r"""(?i)(Authorization\s*:\s*(?:Bearer|Basic)\s+)([^\s"'`\\,;)}\]>]+)""")
_SEC_AUTH_URL_RE = re.compile(r"""(https?://)([^/\s:@"'`\\<>\[\]{}(),;]+:[^/\s?#"'`\\<>\[\]{}(),;]+@)""")
_SEC_ENTROPY_KV_RE = re.compile(
    r'(?i)([A-Za-z0-9_.-]*(?:secret|token|password|passwd|api[-_]?key|private[-_]?key|access[-_]?key|signing[-_]?key|auth[-_]?key|credential)[A-Za-z0-9_.-]*(?:\\?["\'])?\s*[:=]\s*)'
    r'(?:\\"((?:[^"\\\s\r\n]|\\[^"])+)\\"|(?<!\\)"([^"\s\r\n]+)"|\'([^\'\s\r\n]+)\'|([^\s"\',;})\]#\\]+))'
)

_DATA_URI_RE = re.compile(
    r"^\s*data:(image/[A-Za-z0-9.+-]+|application/pdf|audio/[A-Za-z0-9.+-]+);base64,([A-Za-z0-9+/=\s]+)\s*$"
)
_MIME_EXT_MAP: dict[str, str] = {
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/jpg": "jpg",
    "image/webp": "webp",
    "image/gif": "gif",
    "application/pdf": "pdf",
    "audio/mpeg": "mp3",
    "audio/mp3": "mp3",
    "audio/wav": "wav",
    "audio/ogg": "ogg",
}
_BLOB_THRESHOLD_BYTES = 16_384
_STUB_MAX_BYTES = 2_048


def shannon_entropy(s: str) -> float:
    """Compute Shannon entropy in bits per character."""
    if not s:
        return 0.0
    length = len(s)
    counts = Counter(s)
    return -sum((cnt / length) * math.log2(cnt / length) for cnt in counts.values())


def is_high_entropy_secret_candidate(raw: str) -> bool:
    """Classify whether a single token looks like a high-entropy secret (SPEC-03 §3.1)."""
    val = raw.strip("\"'`")
    if "[REDACTED:" in val:
        return False
    if len(val) < 24 or any(c.isspace() for c in val) or val.startswith(SAFE_PREFIXES + ("/", "./", "../", "~/")):
        return False
    if re.fullmatch(r"[0-9a-fA-F-]{32,64}", val) or re.fullmatch(r"v?\d+\.\d+\.\d+[-+][0-9A-Za-z.-]+", val):
        return False  # UUIDv4/v7, 32..64-hex Git/SHA digests, semver / git-describe
    if not val.startswith("eyJ") and "." in val and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.]*", val):
        return False  # Dotted module/class names (keeps JWTs eyJ... eligible)
    if ("/" in val or "\\" in val) and re.search(r"\.[A-Za-z0-9]{1,6}$", val):
        return False  # Relative file paths (e.g., packages/auth/TokenValidator.tsx)
    classes = sum(bool(re.search(p, val)) for p in (r"[a-z]", r"[A-Z]", r"\d", r"[^A-Za-z0-9]"))
    return classes >= 3 and shannon_entropy(val) >= 4.3


def scrub_text(text: str) -> tuple[str, int]:
    """Scrub secret patterns from a leaf string without double-redacting [REDACTED:...] tokens."""
    if not text:
        return text, 0

    count = 0

    out, n = _SEC_PEM_RE.subn("[REDACTED:PRIVATE_KEY]", text)
    count += n

    out, n = _SEC_ANTHROPIC_RE.subn("[REDACTED:ANTHROPIC_KEY]", out)
    count += n

    out, n = _SEC_OPENAI_RE.subn("[REDACTED:OPENAI_KEY]", out)
    count += n

    out, n = _SEC_GITHUB_RE.subn("[REDACTED:GITHUB_TOKEN]", out)
    count += n

    out, n = _SEC_GOOGLE_RE.subn("[REDACTED:GOOGLE_CREDENTIAL]", out)
    count += n

    def _aws_repl(m: re.Match[str]) -> str:
        nonlocal count
        tok = m.group(0)
        if tok == "AKIAIOSFODNN7EXAMPLE":
            return tok
        count += 1
        return "[REDACTED:AWS_ACCESS_KEY]"

    out = _SEC_AWS_RE.sub(_aws_repl, out)

    def _auth_hdr_repl(m: re.Match[str]) -> str:
        nonlocal count
        prefix, val = m.group(1), m.group(2)
        if val.startswith("${") or "[REDACTED:" in val:
            return m.group(0)
        count += 1
        return f"{prefix}[REDACTED:AUTH_SECRET]"

    out = _SEC_AUTH_HDR_RE.sub(_auth_hdr_repl, out)

    def _auth_url_repl(m: re.Match[str]) -> str:
        nonlocal count
        scheme, creds = m.group(1), m.group(2)
        if "${" in creds or "[REDACTED:" in creds:
            return m.group(0)
        count += 1
        return f"{scheme}[REDACTED:AUTH_SECRET]"

    out = _SEC_AUTH_URL_RE.sub(_auth_url_repl, out)

    def _env_assign_repl(m: re.Match[str]) -> str:
        nonlocal count
        prefix, raw_val = m.group(1), m.group(2)
        if "[REDACTED:" in raw_val:
            return m.group(0)
        stripped = raw_val.rstrip()
        trailing_ws = raw_val[len(stripped) :]
        count += 1
        return f"{prefix}[REDACTED:ENV_SECRET]{trailing_ws}"

    out = SEC_ENV_ASSIGN_RE.sub(_env_assign_repl, out)

    def _entropy_repl(m: re.Match[str]) -> str:
        nonlocal count
        prefix = m.group(1)
        if m.group(2) is not None:
            quote, candidate = '\\"', m.group(2)
        elif m.group(3) is not None:
            quote, candidate = '"', m.group(3)
        elif m.group(4) is not None:
            quote, candidate = "'", m.group(4)
        else:
            quote, candidate = "", m.group(5)
        if "[REDACTED:" in candidate:
            return m.group(0)
        if is_high_entropy_secret_candidate(candidate):
            count += 1
            return f"{prefix}{quote}[REDACTED:HIGH_ENTROPY]{quote}"
        return m.group(0)

    out = _SEC_ENTROPY_KV_RE.sub(_entropy_repl, out)

    return out, count


def _truncate_utf8(text: str, max_bytes: int) -> str:
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    return encoded[:max_bytes].decode("utf-8", errors="ignore")


def _truncate_utf8_suffix(text: str, max_bytes: int) -> str:
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    if max_bytes <= 0:
        return ""
    sliced = encoded[-max_bytes:]
    # Advance past any leading UTF-8 continuation bytes (10xxxxxx)
    idx = 0
    while idx < len(sliced) and (sliced[idx] & 0xC0) == 0x80:
        idx += 1
    return sliced[idx:].decode("utf-8", errors="ignore")


def _detect_text_ext(text: str) -> str:
    s = text.lstrip()
    if s.startswith(("diff --git ", "--- a/")):
        return "diff"
    if s.startswith(("{", "[")):
        try:
            json.loads(s)
            return "json"
        except json.JSONDecodeError:
            pass
    return "txt"


def _build_text_stub(text: str, byte_len: int, sha: str, blob_path: Path) -> str:
    marker = f"\n... [Externalized {byte_len} B (sha256:{sha[:12]}) -> {blob_path}] ...\n"
    marker_bytes = len(marker.encode("utf-8"))
    budget = max(128, _STUB_MAX_BYTES - marker_bytes)

    lines = text.splitlines()
    head_lines = lines[:20]
    tail_lines = lines[max(20, len(lines) - 20) :] if len(lines) > 20 else []

    head_str = _truncate_utf8("\n".join(head_lines), budget // 2 if tail_lines else budget)
    rem_budget = max(0, budget - len(head_str.encode("utf-8")))
    tail_str = _truncate_utf8_suffix("\n".join(tail_lines), rem_budget) if tail_lines else ""
    return f"{head_str}{marker}{tail_str}"


def _externalize_turn_list(turns: list[IRTurn], blobs_dir: Path) -> int:
    blob_count = 0
    for turn in turns:
        for step in turn.steps:
            for pair in step.tool_pairs:
                if not pair.output_text or pair.blob_sha256 is not None:
                    continue
                m_media = _DATA_URI_RE.match(pair.output_text)
                if m_media:
                    mime = m_media.group(1).lower()
                    b64_payload = re.sub(r"\s+", "", m_media.group(2))
                    try:
                        raw_media = base64.b64decode(b64_payload, validate=False)
                    except binascii.Error:
                        raw_media = None
                    if raw_media is not None:
                        ext = _MIME_EXT_MAP.get(mime, mime.split("/")[-1][:8] or "bin")
                        sha = hashlib.sha256(raw_media).hexdigest()
                        ensure_dir_0700(blobs_dir)
                        blob_path = blobs_dir / f"{sha}.{ext}"
                        atomic_write_0600(blob_path, raw_media)
                        pair.blob_sha256 = sha
                        pair.blob_rel_path = f"blobs/{sha}.{ext}"
                        pair.blob_bytes = len(raw_media)
                        pair.output_text = (
                            f"[Externalized {mime} ({len(raw_media)} B, sha256:{sha[:12]}) -> {blob_path}]"
                        )
                        blob_count += 1
                        continue

                raw_utf8 = pair.output_text.encode("utf-8")
                if len(raw_utf8) > _BLOB_THRESHOLD_BYTES:
                    ext = _detect_text_ext(pair.output_text)
                    sha = hashlib.sha256(raw_utf8).hexdigest()
                    ensure_dir_0700(blobs_dir)
                    blob_path = blobs_dir / f"{sha}.{ext}"
                    atomic_write_0600(blob_path, raw_utf8)
                    pair.blob_sha256 = sha
                    pair.blob_rel_path = f"blobs/{sha}.{ext}"
                    pair.blob_bytes = len(raw_utf8)
                    pair.output_text = _build_text_stub(pair.output_text, len(raw_utf8), sha, blob_path)
                    blob_count += 1
    return blob_count


def externalize_blobs(ir: SessionIR, blobs_dir: Path) -> tuple[SessionIR, int]:
    """Clone SessionIR and externalize >16 KB tool outputs & base64 media into blobs_dir (0600)."""
    cloned = ir.model_copy(deep=True)
    c1 = _externalize_turn_list(cloned.turns, blobs_dir)
    c2 = _externalize_turn_list(cloned.archival_pre_compaction_turns, blobs_dir)
    return cloned, c1 + c2


def _scrub_nested_leaves(val: Any) -> tuple[Any, int]:
    if isinstance(val, str):
        return scrub_text(val)
    if isinstance(val, list):
        total = 0
        out_list = []
        for item in val:
            s_item, n = _scrub_nested_leaves(item)
            out_list.append(s_item)
            total += n
        return out_list, total
    if isinstance(val, dict):
        total = 0
        out_dict: dict[str, Any] = {}
        for k, v in val.items():
            s_val, n = _scrub_nested_leaves(v)
            out_dict[k] = s_val
            total += n
        return out_dict, total
    return val, 0


def _scrub_turn_list(turns: list[IRTurn]) -> int:
    redactions = 0
    for turn in turns:
        turn.user_text, n = scrub_text(turn.user_text)
        redactions += n
        for step in turn.steps:
            new_thinking: list[str] = []
            for th in step.thinking:
                s_th, n = scrub_text(th)
                new_thinking.append(s_th)
                redactions += n
            step.thinking = new_thinking

            step.text, n = scrub_text(step.text)
            redactions += n

            for pair in step.tool_pairs:
                pair.arguments, n = _scrub_nested_leaves(pair.arguments)
                redactions += n
                pair.output_text, n = scrub_text(pair.output_text)
                redactions += n
    return redactions


def scrub_ir_leaves(ir: SessionIR) -> tuple[SessionIR, int]:
    """Clone SessionIR and scrub only prose/argument/output string leaves, preserving protocol IDs."""
    cloned = ir.model_copy(deep=True)
    redactions = 0

    if cloned.title:
        cloned.title, n = scrub_text(cloned.title)
        redactions += n
    if cloned.plan_markdown is not None:
        cloned.plan_markdown, n = scrub_text(cloned.plan_markdown)
        redactions += n
    for cp in cloned.compaction_checkpoints:
        cp.summary_text, n = scrub_text(cp.summary_text)
        redactions += n
    for task in cloned.tasks:
        task.subject, n = scrub_text(task.subject)
        redactions += n
        if task.description:
            task.description, n = scrub_text(task.description)
            redactions += n

    redactions += _scrub_turn_list(cloned.turns)
    redactions += _scrub_turn_list(cloned.archival_pre_compaction_turns)
    return cloned, redactions


def externalize_and_scrub_ir(ir: SessionIR, blobs_dir: Path, redact: bool) -> tuple[SessionIR, int, int]:
    """Execute Stage 2 (>16 KB & media blob externalization) followed by Stage 3 (leaf scrubbing)."""
    ext_ir, blob_count = externalize_blobs(ir, blobs_dir)
    if not redact:
        return ext_ir, blob_count, 0
    scrubbed_ir, redaction_count = scrub_ir_leaves(ext_ir)
    return scrubbed_ir, blob_count, redaction_count
