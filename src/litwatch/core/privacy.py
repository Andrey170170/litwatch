"""Safe diagnostic text. Provider adapters first select the fields safe to disclose.

Never try to guess the end of a secret in a truncated error, a nested repr or a traceback.
Keep the context before the first private field, including retry and fallback markers.
"""

import re
from typing import Any

WITHHELD = "[private detail withheld]"
_FIELD = (
    r"(?:user|account|org|organi[sz]ation|project|workspace)[ _-]?id|"
    r"openai-(?:organization|project)|anthropic-workspace|"
    r"(?:proxy[ _-]?)?authorization|(?:x[ _-]?)?api[ _-]?key|"
    r"(?:access|refresh|auth|api|bearer|id)[ _-]?token|cookie|set-cookie"
)
# A bare "token:" occurs in paper prose. Match credentials in assignments, structured
# fields and query parameters without erasing a paper's discussion of tokens.
_PRIVATE = re.compile(
    rf"""(?ix)
    (?:\b|_)(?:{_FIELD})\b[\\'"\s]*(?:[:=]|,\s*[\\'"])
    | (?:^|["'{{,:;]|_)\s*(?:token|password|secret)\b[\\'"\s]*[:=]
    | \b(?:token|password|secret)\s*=
    | \b(?:user|account|org|organi[sz]ation|project|workspace)[_-]id\s+\S
    | \bbearer\s+\S
    | \bsk-[\w-]{{8,}}
    | \b[a-z][a-z0-9+.-]*://[^\s/]*@
    | [?&](?:x-amz-[\w-]+|x-goog-[\w-]+|signature|sig|token|key|awsaccesskeyid)=
    """
)


def diagnostic(text: str) -> str:
    if match := _PRIVATE.search(text):
        # An SDK body may repeat the private value in a message before its labelled field.
        prefix = text[: match.start()].partition("{")[0]
        return prefix + WITHHELD
    return text


def _private_key(key: Any) -> bool:
    return isinstance(key, str) and _PRIVATE.search(key + ":") is not None


def fields(value: Any) -> Any:
    """Project structured diagnostic fields without stringifying counts or flags."""
    if isinstance(value, str):
        return diagnostic(value)
    if isinstance(value, list | tuple):
        # Some header maps are stored as a list of name/value pairs.
        if len(value) == 2 and _private_key(value[0]) and not _PRIVATE.search(value[0]):
            return [WITHHELD, WITHHELD]
        return [fields(v) for v in value]
    if isinstance(value, dict):
        result = {}
        for key, v in value.items():
            if _private_key(key):
                continue
            result[key] = fields(v)
        return result
    return value
