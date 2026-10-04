"""Keeping secrets out of the action log. The log is read by staff in a browser, so a value whose
name says it is a password, token or key must never be stored in it or shown from it. Applied when
a row is written and again when it is read, so a row written before this rule existed is still safe
to show."""

import re
from typing import Any

HIDDEN = "[hidden]"
# "token" only as a whole word (access_token, token_hash): the AI policy has settings such as
# `max_job_output_tokens` that count model tokens and are not secrets.
_SECRET_NAME = re.compile(
    r"password|passwd|secret|authorization|api[_-]?key|private[_-]?key|credential|(^|_)token($|_)",
    re.IGNORECASE,
)


def redact(value: Any) -> Any:
    """A copy of `value` with the contents of every secret-named key replaced, however deep."""
    if isinstance(value, dict):
        return {
            key: HIDDEN if _SECRET_NAME.search(str(key)) else redact(inner)
            for key, inner in value.items()
        }
    if isinstance(value, list):
        return [redact(item) for item in value]
    return value
