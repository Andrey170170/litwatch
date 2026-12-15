"""Safe diagnostic text. Provider adapters first select the fields safe to disclose.

Never try to guess the end of a secret in a truncated error, a nested repr or a traceback.
Keep operational markers. An account error can repeat a secret before its labelled field.
"""

import re
from typing import Any

WITHHELD = "[private detail withheld]"
_ACCOUNT = (
    r"(?:user|account|org|organi[sz]ation|project|workspace)[ _-]?id|"
    r"openai-(?:organization|project)|anthropic-workspace"
)
_FIELD = (
    rf"{_ACCOUNT}|"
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
    | (?:\b[a-z][a-z0-9+.-]*:)?//[^\s/]*@
    | (?<=response[ ]failed:[ ])\{{
    | (?<=Error[ ]code:[ ][0-9]{{3}})[ ]-
    | \b(?:PermissionDenied|Authentication|NotFound|UnprocessableEntity
          |BadRequest|APIStatus|RateLimit|API|Conflict)Error:(?![ ]Error[ ]code:[ ][0-9]{{3}})
    | \b(?:(?:proj|org)[_-][a-z0-9_-]{{5,}}|acct[_-][a-z0-9_-]+)
    | https?%(?:25)*3a%(?:25)*2f
    | (?:[?&]|%(?:25)*(?:3f|26))(?:x-amz-[\w-]+|x-goog-[\w-]+
          |{_FIELD}|signature|sig|token|key|secret|password|awsaccesskeyid)(?:=|%(?:25)*3d)
    """
)


# A model note can quote a redirect or an authentication header. Remove just
# that span, preserving ordinary prose. Keep these in sync with 0065's safe_notes.
_LINK = re.compile(
    r"""(?ix)
    (?: https?(?:://|%(?:25)*3a%(?:25)*2f) | //
      | (?:(?<![^\s<>"'(])[^\s<>"(]*)?(?:[?&]|%(?:25)*(?:3f|26)) )
    [^\s<>"]+(?<![.,;!?)\]'])
    """
)


_CREDENTIAL = re.compile(
    r"(?i)\b(?:(?:proxy-)?authorization\s*:\s*(?:basic|bearer)\s+|"
    r"(?:x-|zotero-)?api[-_]key\s*[:=]\s*)[\w.+/~-]+=*(?<!\.)"
)


# Match cookie pairs, including quoted values and multiple cookies on one line.
_COOKIE_PAIR = r"""[^\s=;,:"]+[ \t]*=[ \t]*(?:"[^"\r\n]*"|[^\s;,"]*)(?<![.!?)])"""
_COOKIE = re.compile(rf"(?i)\b(?:set-)?cookie[ \t]*:[ \t]*{_COOKIE_PAIR}(?:;[ \t]*{_COOKIE_PAIR})*")


def model_note(text: str) -> str:
    """Keep public links and prose, including ordinary discussion of credentials."""
    # A link inside a cookie must not break the match for subsequent cookie pairs.
    text = _COOKIE.sub(WITHHELD, text)
    text = _LINK.sub(lambda m: WITHHELD if _PRIVATE.search(m[0]) else m[0], text)
    return _CREDENTIAL.sub(WITHHELD, text)


def deep_failure(text: str) -> str:
    """Deep forwards provider exceptions as plain text. Keep only known causes and limits."""
    subscription = "not running on the ChatGPT subscription"
    if text.partition(":")[0] == subscription:
        return subscription
    if text in {
        "cell budget exhausted",
        "cell budget exhausted without an answer",
        "cell budget exhausted without a submit",
        "the finder stopped without answering",
        "the model stopped without submitting",
        "the find gave no answer",
        "no valid card",
    } or re.fullmatch(r"wall clock of [0-9]+ minutes exceeded", text):
        return text
    if status := re.match(r"the deep service refused the find: [0-9]{3}\b", text):
        return status[0]
    if text.startswith("the deep service returned a find litwatch cannot read"):
        return "the deep service returned a find litwatch cannot read"
    if re.search("usage limit reached|quota exceeded", text, re.I):
        return "usage limit reached"
    return "Deep job failed"


def diagnostic(text: str) -> str:
    if text.startswith("FindError: "):
        return "FindError: " + deep_failure(text.removeprefix("FindError: "))
    if match := _PRIVATE.search(text):
        # A provider can repeat the identifier before the labelled field. Retain
        # only the outcome and status for these errors, even without a JSON body.
        if re.search(rf"(?:\b|_)(?:provider:|account:|(?:{_ACCOUNT})\b)", text, re.I):
            kind = re.match(
                r"^(?:(?:provider|account|refused|timeout|invalid|serve stopped while it ran):"
                r"|(?:classify|analyse|judge|check|area_check|field_grade|brief|writer)"
                r" refused [1-5][0-9]{2}\b)",
                text,
            )
            status = re.search(r"\b(?:HTTP |Error code: )([1-5][0-9]{2})\b", text[: match.start()])
            return (
                (kind[0] + " " if kind else "")
                + (f"HTTP {status[1]} " if status else "")
                + WITHHELD
            )
        return text[: match.start()].partition("{")[0] + WITHHELD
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
