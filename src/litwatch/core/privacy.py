"""Safe diagnostic text. Provider adapters first select the fields safe to disclose.

Never try to guess the end of a secret in a truncated error, a nested repr or a traceback.
Withhold the affected string, preserving the call outcome used by retry and fallback.
"""

import re
from typing import Any

WITHHELD = "[private detail withheld]"
_FIELD = (
    r"(?:user|account|organization|organisation|project)[ _-]?id|"
    r"(?:proxy[ _-]?)?authorization|(?:x[ _-]?)?api[ _-]?key|"
    r"(?:access|refresh|auth|id)[ _-]?token|token|password|secret|cookie|set-cookie"
)
_PRIVATE = re.compile(
    rf"""(?ix)
    (?:\b|_)(?:{_FIELD})\b[\\'"\s]*[:=]
    | \b(?:user|account|organization|organisation|project)[_-]id\s+\S
    | \bbearer\s+\S
    | \bsk-[\w-]{{8,}}
    | \b[a-z][a-z0-9+.-]*://[^\s/]*@
    | \bhttps?://\S*\?
    | [?&](?:x-amz-\w+|x-goog-\w+|signature|sig)=
    """
)
_KIND = re.compile(r"^(account|provider|refused|invalid|timeout|truncated):")


def diagnostic(text: str) -> str:
    if not _PRIVATE.search(text):
        return text
    kind = _KIND.match(text)
    return f"{kind[0]} {WITHHELD}" if kind else WITHHELD


def fields(value: Any) -> Any:
    """Project structured diagnostic fields without stringifying counts or flags."""
    if isinstance(value, str):
        return diagnostic(value)
    if isinstance(value, list | tuple):
        return [fields(v) for v in value]
    if isinstance(value, dict):
        result = {}
        for key, v in value.items():
            if isinstance(key, str) and _PRIVATE.search(key + ":"):
                continue
            result[key] = fields(v)
        return result
    return value
