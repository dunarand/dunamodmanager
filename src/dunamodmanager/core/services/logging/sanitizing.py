"""Best-effort secret redaction and terminal-safe diagnostic presentation."""

import logging
import re
import traceback
from typing import Any

_COMPOUND_SECRET_NAME = (
    r"(?:api[_-]?key|access[_-]?token|refresh[_-]?token|code[_-]?verifier|"
    r"oauth[_-]?code|oauth[_-]?state|token|password|passwd|secret|"
    r"authorization|proxy-authorization|cookie|set-cookie)"
)
_EXACT_SECRET_NAME = r"(?:code|state|key)"
_SECRET_NAME = rf"(?:(?:[a-z0-9_-]*[_-])?{_COMPOUND_SECRET_NAME}|{_EXACT_SECRET_NAME})"
_HEADER = re.compile(
    r"(?im)(\b(?:authorization|proxy-authorization|cookie|set-cookie)\s*[:=]\s*)[^\r\n]+"
)
_ASSIGNMENT = re.compile(
    rf"""(?i)(["']?(?<![A-Za-z0-9_-]){_SECRET_NAME}["']?\s*[:=]\s*)(?:"[^"]*"|'[^']*'|[^\s,;\}}]+)"""
)
_BEARER = re.compile(r"""(?i)(?<![A-Za-z0-9_])(bearer\s+)(?!\[REDACTED\])[^\s,;"'\]\}]+""")
_GITHUB_PAT = re.compile(r"(?<![A-Za-z0-9_])(?:gh[pousr]_[A-Za-z0-9_]+|github_pat_[A-Za-z0-9_]+)")
_JWT = re.compile(
    r"(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]+\.eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+(?![A-Za-z0-9_-])"
)
_URL = re.compile(r"(?i)\b(?:https?|nxm|ror2mm)://[^\s<>\"']+")
_RELATIVE_URL = re.compile(r"(?<![\w/])/(?!/)[^\s<>\"'?]*\?[^\s<>\"']+")
_SECRET_KEY = re.compile(rf"(?i)^{_SECRET_NAME}$")
_HAS_CONTROL = re.compile(
    r"[\x00-\x08\x0b-\x1f\x7f-\x9f\xad\u0600-\u0605\u061c\u06dd\u070f\u0890\u0891\u08e2\u180e\u200b-\u200f\u202a-\u202e\u2060-\u2064\u2066-\u206f\ufeff\ufff9-\ufffb\U000110bd\U000110cd\U00013430-\U0001343f\U0001bca0-\U0001bca3\U0001d173-\U0001d17a\U000e0001\U000e0020-\U000e007f]"
)


def sanitize_text(value: str) -> str:
    if ":" in value or "=" in value or "?" in value:

        def url(match: re.Match[str]) -> str:
            base = match.group().split("?", 1)[0].split("#", 1)[0]
            base = re.sub(r"(://)[^/@]+@", r"\1[REDACTED]@", base)
            return base + ("?[REDACTED]" if "?" in match.group() or "#" in match.group() else "")

        value = _URL.sub(url, value)
        value = _RELATIVE_URL.sub(url, value)
        value = _HEADER.sub(r"\1[REDACTED]", value)
        value = _ASSIGNMENT.sub(r"\1[REDACTED]", value)

    if "_" in value:
        value = _GITHUB_PAT.sub("[REDACTED]", value)
    if "eyJ" in value:
        value = _JWT.sub("[REDACTED]", value)
    if "bearer" in value.lower():
        value = _BEARER.sub(r"\1[REDACTED]", value)

    if _HAS_CONTROL.search(value):
        value = _HAS_CONTROL.sub(lambda m: f"\\u{ord(m.group()):04x}", value)
    return value


def sanitize(value: Any) -> Any:
    if isinstance(value, str):
        return sanitize_text(value)
    if isinstance(value, dict):
        return {
            sanitize_text(str(k)): "[REDACTED]" if _SECRET_KEY.fullmatch(str(k)) else sanitize(v)
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [sanitize(v) for v in value]
    return value


class DiagnosticLogFilter(logging.Filter):
    """Redact exception text as well as log messages at diagnostic boundaries."""

    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = sanitize_text(record.getMessage())
        record.args = ()
        if record.exc_info:
            record.exc_text = sanitize_text("".join(traceback.format_exception(*record.exc_info)))
            record.exc_info = None
        elif record.exc_text:
            record.exc_text = sanitize_text(record.exc_text)
        if record.stack_info:
            record.stack_info = sanitize_text(record.stack_info)
        return True
