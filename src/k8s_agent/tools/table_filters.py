"""A table query's filters, checked against the request and turned into comparisons the column can answer.

The model writes a filter's value as the request words it ("1GB", "10 minutes", "desired"); the columns hold
Kubernetes quantities, ages, times and counts. `prepare` turns the one into the other. A filter that cannot be
compared is not applied and says why (`NotApplied`, reported in the table's `ignored`): applied anyway it would match
nothing, and "none" would be read as an answer.

A value that names something (an object, a status, a number) must be stated in the request. Null, true, false and
"any at all" (more than 0) name nothing, and a value that is another column is a comparison within the row: those are
taken from the model, and the result shows the filter as applied.
"""

import re
from datetime import datetime, timedelta, timezone
from fractions import Fraction

from . import amounts, quantities, table

_ORDER = (">", ">=", "<", "<=")
_NULLS = frozenset({"null", "none", "unset", "not set", "nil", "<none>"})
_TRUE, _FALSE = frozenset({"true", "yes", "on"}), frozenset({"false", "no", "off"})


class NotApplied(ValueError):
    """Why a filter is not applied."""


# ---------------------------------------------------------------- what the request states


def word_in(word, request: str) -> bool:
    """Whether `word` stands in the request on its own: "in" is not stated by "running", nor 5 by "top 50"."""
    text = re.sub(r"\s+", " ", str(word or "")).strip().lower()
    said = re.sub(r"\s+", " ", request or "").lower()
    pattern = rf"(?<![\w.-]){re.escape(text)}(?![\w-]|\.\d)"
    return bool(text) and any(re.search(pattern, form) is not None for form in (said, plain_numbers(said)))


_UNITS = ("two", "three", "four", "five", "six", "seven", "eight", "nine")
_NUMBER_WORDS = {
    **{word: n for n, word in enumerate(_UNITS, 2)}, "ten": 10, "eleven": 11, "twelve": 12, "dozen": 12, "fifteen": 15, "twenty": 20, "thirty": 30,
    "forty": 40, "fifty": 50, "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90,
}
_HUNDREDS = re.compile(rf"(?<![\w-])(?:(?:(?P<n>{'|'.join(_UNITS)})|an?|one)\s+)?(?P<unit>hundred|thousand)(?![\w-])")
_NUMBER_WORD = re.compile(rf"(?<![\w-])(?:an?\s+(?=dozen))?({'|'.join(_NUMBER_WORDS)})(?![\w-])")
# "the latest event", "just one pod": how a request says 1.
_ONE = re.compile(
    r"\b(?:one|single|last|latest|newest|oldest|first|most\s+recent|biggest|largest|highest|busiest)\s+(?:[a-z-]+\s+){0,2}?"
    r"(?:pod|container|node|event|line|revision|job|deployment|workload|object|entry|row|result)\b"
)


def numbers_in_digits(text: str) -> str:
    """`text` in lower case with its counts in plain digits: "1,000", "ten" and "a hundred" as "1000", "10" and "100"."""
    out = plain_numbers((text or "").lower())
    out = _HUNDREDS.sub(lambda m: str(_NUMBER_WORDS.get(m.group("n"), 1) * (100 if m.group("unit") == "hundred" else 1000)), out)
    return _NUMBER_WORD.sub(lambda m: str(_NUMBER_WORDS[m.group(1)]), out)


# What stands before a count that says how much to return, not how many there are ("are 3 pods down?").
_ASKS_FOR = r"\b(?:show|list|get|give|give\s+me|show\s+me|print|display|fetch|read|return|describe|only|just|at\s+most|up\s+to|last|latest|newest|recent|first|top|(?<!\d\s)of)\s+"


def stated_count(request: str, kind: str, lead: str = _ASKS_FOR) -> int | None:
    """How many of `kind` ("configmaps", "Pod", "lines") the request asks for: "3 configmaps", "the last ten events".
    None when it states no such count, or two different ones."""
    word = re.sub(r"[^a-z]", "", (kind or "").lower().split(".")[0])
    if len(word) < 2:
        return None
    # The kind as people write it: "config maps", "policies" and "policy".
    stem = re.sub(r"(?:ies|y)$", "", word) if re.search(r"(?:ies|[^aeiou]y)$", word) else re.sub(r"(?<=[^s])s$", "", re.sub(r"(?<=ss)es$", "", word))
    spelled = r"\s?".join(stem)
    found = re.findall(rf"{lead}(\d{{1,6}})\s+(?:(?!(?:seconds?|minutes?|hours?|days?|of|in|on|with)\b)[a-z-]+\s+){{0,2}}?{spelled}(?:s|es|y|ies)?\b", re.sub(r"\s+", " ", numbers_in_digits(request)))
    counts = {int(n) for n in found} - {0}
    return counts.pop() if len(counts) == 1 else None


def number_stated(number, request: str) -> bool:
    """Whether the request states this count, in digits or in words. A limit nobody asked for would cut an answer."""
    if isinstance(number, bool) or not isinstance(number, (int, float, str)):
        return False
    said = re.sub(r"\s+", " ", numbers_in_digits(request))
    wanted = str(int(number)) if isinstance(number, float) and number == int(number) else str(number).strip()
    return word_in(wanted, request) or word_in(wanted, said) or (wanted == "1" and _ONE.search(said) is not None)


def plain_numbers(text: str) -> str:
    """`text` with its numbers written without separators: "1,000" as "1000"."""
    return re.sub(r"(?<![\w.,])\d{1,3}(?:,\d{3})+(?![\d,]|\.\d)", lambda m: m.group(0).replace(",", ""), text or "")


# How a request says a status that Kubernetes spells in its own way.
_SAID = {
    "completed": r"complet(?:e|ed)|succeeded|successful|finished",
    "complete": r"complet(?:e|ed)|succeeded|successful|finished",
    "succeeded": r"complet(?:e|ed)|succeeded|successful|finished",
    "crashloopbackoff": r"crash[\s-]?loop(?:s|ed|ing)?|crashing",
    "oomkilled": r"oom[\s-]?kill(?:s|ed)?|out[\s-]of[\s-]memory",
    "schedulingdisabled": r"cordoned|unschedulable",
    "suspended": r"suspended|paused",
}
_CAMEL = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+")
# Columns whose values are names: a name is stated as it is spelled.
_NAMES = frozenset({"namespace", "name", "pod", "container", "owner", "node", "object", "target", "claim", "volume", "service"})


def _states(value, column: str, request: str) -> bool:
    if word_in(value, request):
        return True
    text = str(value).strip()
    if column in _NAMES or not re.fullmatch(r"[A-Za-z][A-Za-z _-]*", text):
        return False
    words = r"[\s_-]*".join(_CAMEL.findall(text))
    said = _SAID.get(re.sub(r"[\s_-]", "", text).lower())
    return re.search(rf"(?i)(?<![\w.-])(?:{words}s?{'|' + said if said else ''})(?![\w-])", request or "") is not None


# ---------------------------------------------------------------- numbers and quantities

_AMOUNT = re.compile(rf"(?i)(?<![\w.-])({amounts.NUMBER})(?:\s*(%|[a-z]+))?(?![\w-]|\.\d)")


def _amounts(text) -> list[tuple]:
    """Every `(number, unit in lower case or "")` written in `text`."""
    return [(amounts.number_of(m.group(1)), (m.group(2) or "").lower()) for m in _AMOUNT.finditer(str(text or ""))]


def _one_amount(value) -> tuple | None:
    m = _AMOUNT.fullmatch(str(value).strip())
    return (amounts.number_of(m.group(1)), (m.group(2) or "").lower()) if m else None


def _plain(number: Fraction):
    return int(number) if number.denominator == 1 else float(number)


def _quantity(number: Fraction, unit: str, resource: str) -> str | None:
    """The amount as a Kubernetes quantity, or None when `unit` is not one of `resource`'s. "GB" is a power of 1000, as
    Kubernetes reads "G"; "m" is milli for CPU and mega for memory, where milli-bytes mean nothing."""
    text = str(_plain(number))
    if resource == "cpu":
        if unit == "m" or unit in amounts.MILLICPU_WORDS:
            return text + "m"
        return text if not unit or unit in amounts.CPU_WORDS else None
    if unit in ("b", "byte", "bytes"):
        return text
    suffix = amounts.byte_unit(unit) if unit else None
    if suffix is None:
        # A number of bytes is written out in full; a small one has lost its unit.
        return text if not unit and number >= 1_000_000 else None
    return text + (suffix[0].upper() + "i" if suffix.endswith("i") else "k" if suffix == "k" else suffix.upper())


def _stated_quantity(value, resource: str, request: str) -> str:
    """The quantity the request states for the model's `value`: in the request's own unit, since a model turns "1GB" into
    "1Gi" and drops the unit of "1 GB"."""
    wanted = _one_amount(value)
    if wanted is None:
        raise NotApplied(f"{value!r} is not an amount of {resource}")
    own = _quantity(*wanted, resource)
    best = None
    for number, unit in _amounts(request):
        stated = _quantity(number, unit, resource)
        if stated is None:
            continue
        if stated == own:
            return stated
        close = own is not None and abs(quantities.to_units(resource, stated) - quantities.to_units(resource, own)) <= 0.1 * quantities.to_units(resource, own)
        if best is None and (close or (not wanted[1] and number == wanted[0])):
            best = stated
    if best is not None:
        return best
    if any(number == wanted[0] for number, _ in _amounts(request)):
        raise NotApplied(f"the request gives {_plain(wanted[0])} no unit of {resource}" if not wanted[1] else f"{value!r} is not an amount of {resource}")
    raise NotApplied("the value is not stated in the request")


def _stated_number(op: str, value, request: str):
    wanted = _one_amount(value)
    if wanted is None:
        raise NotApplied(f"{value!r} is not a number")
    number = wanted[0]
    any_at_all = number == 0 or (number == 1 and op in (">=", "<"))
    if not any_at_all and not any(n == number for n, _ in _amounts(request)):
        raise NotApplied("the value is not stated in the request")
    return _plain(number)


# ---------------------------------------------------------------- ages and times

_SECONDS = {
    **dict.fromkeys(("s", "sec", "secs", "second", "seconds"), 1), **dict.fromkeys(("m", "min", "mins", "minute", "minutes"), 60),
    **dict.fromkeys(("h", "hr", "hrs", "hour", "hours"), 3600), **dict.fromkeys(("d", "day", "days"), 86400),
    **dict.fromkeys(("w", "wk", "wks", "week", "weeks"), 7 * 86400), **dict.fromkeys(("month", "months"), 30 * 86400), **dict.fromkeys(("y", "yr", "year", "years"), 365 * 86400),
}
_TIME_UNIT = "|".join(sorted(_SECONDS, key=len, reverse=True))
_DURATION = re.compile(
    rf"(?i)(?<![\w.-])(?:(?P<number>{amounts.NUMBER}|an?|(?<=last )|(?<=past ))[\s-]*(?P<unit>{_TIME_UNIT})|(?P<short>(?:\d+[ydhms]){{2,}}))(?![\w-])"
)
# The word that says which side of a duration is meant, before it ("older than 2h", "in the last hour") or after it.
_OLDER = r"older|longer|more|over|exceed(?:s|ed|ing)?|beyond|before|at\s+least|earlier"
_NEWER = r"newer|younger|less|fewer|under|below|within|last|past|during|since|at\s+most|recent(?:ly)?|up\s+to"
# "not created within the last hour" turns it round; "not ready longer than 2h" does not.
_NOT = r"(?:not?|never|(?:is|are|was|were|has|have|did)n'?t)\s+(?:been\s+)?(?:(?!(?:ready|running|healthy|available)\b)[a-z]+\s+)?"
_SIDE = re.compile(rf"(?i)(?<![\w-])(?P<no>{_NOT})?(?:(?P<newer>(?:(?:with)?in|over|during|for)\s+the\s+(?:last|past)|{_NEWER})|(?P<older>{_OLDER}))(?![\w-])")
_SIDE_AFTER = re.compile(r"(?i)\s*(?:(?:old|ago)\s+)?(?:or|and)\s+(?:(?P<older>older|more|longer|over|earlier)|(?P<newer>newer|less|younger|under|fewer))(?![\w-])")
_SIDE_REACH = 40


def _duration_seconds(m: re.Match) -> int:
    if m.group("short"):
        return int(table._age_seconds(m.group("short").lower()))
    number = m.group("number").lower()
    return int((Fraction(1) if number in ("", "a", "an") else amounts.number_of(number)) * _SECONDS[m.group("unit").lower()])


def _age_text(seconds: int) -> str:
    out = ""
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60), ("s", 1)):
        if seconds >= size:
            out, seconds = f"{out}{seconds // size}{unit}", seconds % size
    return out or "0s"


def _older(request: str, m: re.Match) -> bool | None:
    """Whether the request asks for what is older than the duration at `m` (True) or newer (False); None when it does not say."""
    after = _SIDE_AFTER.match(request, m.end())
    if after:
        return bool(after.group("older"))
    before = re.split(r"[,;:.!?\n]|\b(?:and|but)\b", request[max(0, m.start() - _SIDE_REACH) : m.start()])[-1]
    said = None
    for said in _SIDE.finditer(before):
        pass
    if said is None:
        return None
    return bool(said.group("older")) != bool(said.group("no"))


def _time_filter(column: str, op: str, value, type_: str, request: str, now: datetime) -> tuple[dict, str | None]:
    moment = table._epoch(value) if type_ == "timestamp" else None
    if moment is not None:
        day = re.fullmatch(r"(\d{4}-\d{2}-\d{2})(?:T00:00(?::00)?(?:\.0+)?(?:Z|\+00:00)?)?", str(value).strip())
        if not word_in(value, request) and not (day and word_in(day.group(1), request)):
            raise NotApplied("the value is not stated in the request")
        return {"column": column, "op": op, "value": value}, None
    asked = _DURATION.fullmatch(str(value).strip().lower().removesuffix(" ago"))
    if asked is None:
        raise NotApplied(f"{value!r} is neither a duration (10 minutes, 2h) nor a date")
    seconds = _duration_seconds(asked)
    places = [m for m in _DURATION.finditer(request or "") if _duration_seconds(m) == seconds]
    if not places:
        raise NotApplied("the value is not stated in the request")
    sides = {_older(request, m) for m in places} - {None}
    if len(sides) == 1:
        older = sides.pop()
    elif not sides and type_ == "age" and op in _ORDER:
        older = op.startswith(">")
    else:
        raise NotApplied("the request does not say whether older or newer than that is meant")
    same = "=" if op in (">=", "<=") else ""
    if type_ == "age":
        return {"column": column, "op": (">" if older else "<") + same, "value": _age_text(seconds)}, None
    at = (now - timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {"column": column, "op": ("<" if older else ">") + same, "value": at}, f"{column} {'before' if older else 'after'} {at}: {_age_text(seconds)} before this read"


# ---------------------------------------------------------------- one filter


def _truth(value) -> bool | None:
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    return True if text in _TRUE else False if text in _FALSE else None


def _side_by_side(a: str, b: str) -> bool:
    """Whether two columns' values can be compared with each other."""
    counts = {"integer", "number", "fraction", "integer_or_string"}
    return a == b or (a in counts and b in counts) or {a, b} <= {"memory", "storage"}


def _held(type_: str, cells: list) -> str:
    """What a column's cells hold, where its declared type only says text: `fraction` (ready pods, "1/3"), `flag` (a
    condition's True, False or Unknown)."""
    present = [c for c in cells if c not in (None, "")]
    if type_ not in ("string", "cluster_text") or not present:
        return type_
    if all(table.fraction(c) or re.fullmatch(r"\d+/None", str(c)) for c in present):
        return "fraction"
    if all(str(c).lower() in ("true", "false", "unknown") for c in present):
        return "flag"
    return type_


def prepare(kind: str, raw: dict, find_column, types: dict, rows: list[dict], request: str, now: datetime | None = None) -> tuple[dict, str | None]:
    """`(filter for table.apply, note or None)` for the model's filter `raw`, or `NotApplied`. `find_column` gives the column a
    name stands for, or None; `types` and `rows` are the table's as read; `request` is what the caller wrote."""
    column, op, value = find_column(raw.get("column")), raw.get("op"), raw.get("value")
    if column is None or op not in table.OPS:
        raise NotApplied("unknown column or operator")
    if isinstance(value, (list, dict)):
        raise NotApplied("a filter takes one value")
    held = _held(types.get(column) or "string", [r.get(column) for r in rows])
    if value is None or str(value).strip().lower() in _NULLS | {""}:
        if op not in ("=", "!="):
            raise NotApplied(f"{op} cannot be compared with an empty value")
        return {"column": column, "op": op, "value": None}, None
    if op in ("contains", "not_contains"):
        if not _states(value, column, request):
            raise NotApplied("the value is not stated in the request")
        return {"column": column, "op": op, "value": value}, None

    if kind == "Pod" and column == "status" and op in ("=", "!="):
        # A pod's status is why a container waits or ended; these two questions are about other columns.
        asked = re.sub(r"[\s_-]", "", str(value)).lower()
        if asked in ("ready", "notready"):
            column, held, value, op = "ready", "fraction", (asked == "ready") == (op == "="), "="
        elif asked in ("pending", "failed", "succeeded"):
            column, value = "phase", asked.capitalize()

    other = find_column(value) if isinstance(value, str) else None
    if other is not None and other != column and (op in _ORDER or held not in ("string", "cluster_text", "flag")):
        if not _side_by_side(held, _held(types.get(other) or "string", [r.get(other) for r in rows])):
            raise NotApplied(f"{column} cannot be compared with {other}")
        return {"column": column, "op": op, "value": other, "value_is_column": True}, None
    if held == "fraction" and isinstance(value, str) and re.fullmatch(r"(?i)desired|replicas|total|expected|all|completions", value.strip()):
        # "fewer ready than desired": both numbers stand in the cell.
        if op in ("<", "!=", "=", ">="):
            return {"column": column, "op": "=", "value": op in ("=", ">=")}, None
        raise NotApplied(f"{column} {op} {value} holds for no row or for every one")

    if held in ("boolean", "flag", "fraction"):
        truth = _truth(value) if op in ("=", "!=") else None
        if truth is not None:
            if held == "boolean":
                return {"column": column, "op": op, "value": truth}, None
            return {"column": column, "op": "=", "value": truth == (op == "=")}, None
        if held == "boolean":
            raise NotApplied(f"{column} is true or false")
        if held == "flag" and op in _ORDER:
            raise NotApplied(f"{column} holds text, which has no order")
        if held == "fraction" and table.fraction(value) is None:
            return {"column": column, "op": op, "value": _stated_number(op, value, request)}, None
    if held in ("cpu", "memory", "storage"):
        return {"column": column, "op": op, "value": _stated_quantity(value, "cpu" if held == "cpu" else "memory", request)}, None
    if held in ("age", "timestamp"):
        return _time_filter(column, op, value, held, request, now or datetime.now(timezone.utc))
    if held in ("integer", "number", "percent"):
        return {"column": column, "op": op, "value": _stated_number(op, value, request)}, None
    if op in _ORDER and held != "fraction":
        present = [c for c in (r.get(column) for r in rows) if c not in (None, "")]
        if present and not any(table._number(c) is not None for c in present):
            raise NotApplied(f"{column} holds text, which has no order")
        if _one_amount(value) is None:
            raise NotApplied(f"{value!r} is not a number")
        return {"column": column, "op": op, "value": _stated_number(op, value, request)}, None
    if isinstance(value, float) and value == int(value):
        value = int(value)
    if not _states(value, column, request):
        raise NotApplied("the value is not stated in the request")
    return {"column": column, "op": op, "value": value}, None
