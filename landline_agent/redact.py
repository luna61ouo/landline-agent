"""Keep credentials out of everything a requester can read.

Transcripts, call results and events go back to whoever asked for the call,
usually an AI.  An exception's repr can carry the request headers (aiohttp's
ClientResponseError holds the request info, Authorization included), so
errors are described by type and a scrubbed message, never by repr().

Every secret the daemon reads through Config.secret() is remembered here and
replaced wherever it shows up, on top of the generic patterns below.
"""
from __future__ import annotations

import re

_known: set[str] = set()

_PATTERNS = (
    re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]{6,}"),
    re.compile(r"(?i)((?:authorization|x-goog-api-key|x-api-key)['\"]?\s*[:=,]\s*['\"]?)"
               r"[^'\"\s,)>]{6,}"),
    re.compile(r"(?i)([?&](?:key|token|access_token)=)[^&\s'\"]+"),
    re.compile(r"()AIza[0-9A-Za-z_-]{30,}"),
)


def remember(secret: str) -> str:
    """Register a secret value so scrub() removes it; returns it unchanged."""
    if secret and len(secret) >= 8:
        _known.add(secret)
    return secret


def scrub(text: str) -> str:
    text = str(text)
    for s in _known:
        if s in text:
            text = text.replace(s, "[redacted]")
    for p in _PATTERNS:
        text = p.sub(lambda m: m.group(1) + "[redacted]", text)
    return text


def describe(exc: BaseException, limit: int = 200) -> str:
    """Type, HTTP status if any, and str() of the error, scrubbed.  str() of an
    aiohttp error has no headers (repr() does); scrub() is the second net."""
    name = type(exc).__name__
    msg = scrub(str(exc)).strip()[:limit]
    status = getattr(exc, "status", None)
    if isinstance(status, int) and not msg.startswith(str(status)):
        msg = f"HTTP {status} {msg}".strip()
    return f"{name}: {msg}" if msg else name
