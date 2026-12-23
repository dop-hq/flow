"""Secret redaction and length caps for text that leaves the PM service."""

from __future__ import annotations

import re

FIELD_LIMIT = 500
"""Maximum characters of one free-text field in a message."""

OUTPUT_LIMIT = 3000
"""Maximum characters of the command output quoted in a reply."""

_REDACTED = "[REDACTED]"
_ELLIPSIS = "…"

# Applied in order: PEM blocks come first, so no narrower pattern eats a `BEGIN` line.
_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # A block without an `END` line is redacted to the end of the text.
    (
        re.compile(r"-----BEGIN [A-Z0-9 ]*-----.*?(?:-----END [A-Z0-9 ]*-----|\Z)", re.DOTALL),
        _REDACTED,
    ),
    # Authorization and Proxy-Authorization headers; parameter lists run to the end of the line.
    (
        re.compile(
            r"(?i)authorization[\"']?\s*[:=]\s*[\"']?(?:"
            r"(?:digest|aws4-hmac-sha256)\b[^\r\n]*"
            r"|(?:[a-z][\w-]*[ \t]+)?[^\s\"',`]+)"
        ),
        _REDACTED,
    ),
    (re.compile(r"(?i)\bbearer[ \t]+[A-Za-z0-9._~+/=-]{16,}"), _REDACTED),
    # User info in a URL, up to the last `@` of the authority.
    (re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)[^\s/?#\"'`]*@"), rf"\1{_REDACTED}@"),
    (re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"), _REDACTED),
    (
        re.compile(
            r"(?i)(?:token|secret|password|api[_-]?key)(?:[_-]?(?:access[_-]?)?key)?"
            r"[\"']?\s*[:=]\s*(?:\"[^\"\n]*\"|'[^'\n]*'|\S+)"
        ),
        _REDACTED,
    ),
    (re.compile(r"xox[baprs]-[A-Za-z0-9-]+"), _REDACTED),
    (re.compile(r"xapp-[A-Za-z0-9-]+"), _REDACTED),
    (re.compile(r"(?:gh[pousr]|github_pat)_[A-Za-z0-9_]+(?:[.-][A-Za-z0-9_-]+)*"), _REDACTED),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{16,}"), _REDACTED),
)


def redact(text: str) -> str:
    """Return `text` with every recognised secret replaced; applying it twice changes nothing."""
    for pattern, replacement in _SECRET_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def redact_field(value: object, *, limit: int = FIELD_LIMIT, keep_tail: bool = False) -> str:
    """Redact one free-text field, then cap it at `limit` characters.

    Redaction runs on the whole value, so the cut cannot split a secret past its pattern.
    `keep_tail` keeps the end of the value, where command output reports its failure.
    """
    text = redact(str(value))
    if len(text) <= limit:
        return text
    if keep_tail:
        return _ELLIPSIS + text[1 - limit :]
    return text[: limit - 1] + _ELLIPSIS
