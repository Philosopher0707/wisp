"""Secret hygiene: detection + redaction (M2 authority layer, pure).

Redaction happens at record construction (audit entries, trace spans), not
at export — a misconfigured sink cannot leak. Provider keys and keychain
handles must never reach sessions, traces, or audit logs.
"""
from __future__ import annotations
import re
from typing import Any

# A dotted bare value that starts with a common receiver (`process.env.X`,
# `config.secret`, `self.token`) is a code reference, not a secret.
CODE_REF_PREFIX = (
    r"(?!(?:process|import|os|sys|self|this|cls|config|settings|options|opts|args|"
    r"kwargs|params|ctx|context|req|request|res|response|env|window|document|globalThis|"
    r"module|exports|props|state|data|user|users|db|client|app|server)\.)"
)

# (pattern name, compiled regex). Order matters: specific before generic.
SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("aws-access-key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("github-token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b")),
    ("slack-token", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}\b")),
    ("bearer-token", re.compile(r"(?i)\bBearer\s+[A-Za-z0-9\-._~+/]{8,}={0,2}\b")),
    ("private-key-block", re.compile(
        r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----")),
    # Vendor-prefixed key assignments have no \b boundary before the key
    # name (OPENAI_API_KEY), so the generic assignment below misses them.
    # The value is a quoted string or a bare token that ends at a delimiter: an expression
    # (`crypto.randomBytes(...)`, `read_token()`) is code, not a secret. Dotted bare values
    # (dotted passwords) are allowed unless they start like a code reference.
    ("provider-key-assignment", re.compile(
        r"(?i)\b(openai[_-]?api[_-]?key|anthropic[_-]?api[_-]?key)\b\s*[:=]\s*"
        r"(?:['\"]([^'\"\s]{6,})['\"]|" + CODE_REF_PREFIX
        + r"([A-Za-z0-9_+/=~@!#%&*^?:,.-]{6,}))(?=$|[\s,;)\]}#])")),
    ("sk-token", re.compile(r"\bsk-(ant|proj-)?[A-Za-z0-9\-_]{8,}\b")),
    ("secret-assignment", re.compile(
        r"(?i)\b(api[_-]?key|secret|token|password|passwd|pwd)\b\s*[:=]\s*"
        r"(?:['\"]([^'\"\s]{6,})['\"]|" + CODE_REF_PREFIX
        + r"([A-Za-z0-9_+/=~@!#%&*^?:,.-]{6,}))(?=$|[\s,;)\]}#])")),
)

REDACTED = "[REDACTED:{name}]"


def scan_for_secrets(text: str) -> list[str]:
    """Return the names of secret patterns found in text (empty = clean)."""
    if not isinstance(text, str):
        return []
    return [name for name, rx in SECRET_PATTERNS if rx.search(text)]


def redact(text: str) -> str:
    """Replace secret material with labeled placeholders.

    PEM blocks keep their header/footer labels (useful for audit) with the
    base64 body removed; all other matches are replaced wholesale.
    """
    if not isinstance(text, str):
        return text
    out = text
    for name, rx in SECRET_PATTERNS:
        if name == "private-key-block":
            out = rx.sub(
                lambda m: m.group(0).splitlines()[0]
                + "\n" + REDACTED.format(name=name) + "\n"
                + m.group(0).splitlines()[-1],
                out,
            )
        elif name in ("secret-assignment", "provider-key-assignment"):
            out = rx.sub(
                lambda m: m.group(0).replace(m.group(m.lastindex), REDACTED.format(name=name)),
                out,
            )
        else:
            out = rx.sub(REDACTED.format(name=name), out)
    return out


def redact_record(obj: Any) -> Any:
    """Recursively redact strings in dicts/lists/tuples (audit payloads)."""
    if isinstance(obj, str):
        return redact(obj)
    if isinstance(obj, dict):
        return {k: redact_record(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [redact_record(v) for v in obj]
    return obj
