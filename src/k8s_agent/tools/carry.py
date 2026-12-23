"""What one result can carry.

A step's result travels as Temporal payloads, which are refused above 2 MB, and a run's final payload holds a published
result twice. The payload codec compresses a large one, so what counts is the size after that. Nothing is cut below this;
what is too large for it is shortened as little as needed, and says so.
"""

import json

from common.orchestration.payload_codec import compress

# Of the 2 MB, what a result (twice) may take after compression; the rest is room for what travels beside it.
MAX_PACKED_BYTES = 1_500_000
_TEXT_STEPS = (2_000_000, 1_000_000, 500_000, 250_000, 100_000, 50_000, 20_000, 5_000)


def packed(value, enough: int = MAX_PACKED_BYTES) -> int:
    """How many bytes `value`, held twice, takes in a payload; not compressed when it fits in `enough` as it is."""
    text = json.dumps(value, default=str).encode()
    return len(text) * 2 if len(text) * 2 <= enough else len(compress(text + text))


def shorten(text: str, chars: int, why: str = "larger than one result can carry") -> str:
    """The newest `chars` characters of a text, inside its fence when it has one, with a line that says what is left out."""
    if len(text) <= chars:
        return text
    lines = text.split("\n", 1)
    fenced = len(lines) == 2 and lines[0].startswith("<<<") and lines[0].endswith(">>>")
    head, body = (lines[0] + "\n", lines[1]) if fenced else ("", text)
    kept = body[-chars:]
    return f"{head}[{len(body) - len(kept)} earlier characters left out: {why}]\n{kept}"


def _shortened(value, chars: int):
    if isinstance(value, str):
        return shorten(value, chars)
    if isinstance(value, dict):
        return {key: _shortened(item, chars) for key, item in value.items()}
    if isinstance(value, list):
        return [_shortened(item, chars) for item in value]
    return value


def fit_texts(value) -> tuple:
    """`(value, cut)`: `value` with its longest texts shortened, no further than one result needs."""
    cut = False
    for chars in _TEXT_STEPS:
        if packed(value) <= MAX_PACKED_BYTES:
            break
        value, cut = _shortened(value, chars), True
    return value, cut
