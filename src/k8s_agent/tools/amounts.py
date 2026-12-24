"""Amounts as a request writes them: the size, count or factor a change asks for, read in code from the request's own
words.

An amount is the value to reach ("to 5 replicas", "memory limit 2Gi"), the value it starts from ("from 5"), or a step
from the value now: an amount to add or take away ("add 2 replicas", "by 512Mi", "2 fewer", "50% more") or a factor
("double", "halve", "2x"). A step is turned into the value to reach here, from the value the cluster has now: the
model that reads a request answers sometimes with the step and sometimes with the total, so its number only says which
of the request's amounts is meant. What can be read more than one way ("increase the limit 2Gi") is not guessed: the
caller refuses and asks for the final value.
"""

import math
import re
from dataclasses import dataclass
from fractions import Fraction

from . import quantities

# Number words that count as written numbers.
NUMBER_WORDS = {w: i for i, w in enumerate(("zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten"))}
NUMBER = r"(?:\d{1,18}(?:\.\d{1,18})?(?!\d)|(?:" + "|".join(NUMBER_WORDS) + r")(?![\w-]))"
HAS_NUMBER = re.compile(rf"(?i)(?<![\w.-]){NUMBER}|\d")

COUNT_WORDS = {"replica", "replicas", "pod", "pods", "instance", "instances", "copy", "copies", "node", "nodes"}
TIME_WORDS = {"s", "sec", "secs", "second", "seconds", "ms", "min", "mins", "minute", "minutes", "h", "hr", "hrs", "hour", "hours", "d", "day", "days"}
CPU_WORDS = {"core", "cores", "cpu", "cpus", "vcpu", "vcpus"}
MILLICPU_WORDS = {"millicore", "millicores", "millicpu", "millicpus"}
# Byte units people write out, as the suffix they stand for: the decimal ones, as Kubernetes reads "MB".
_BYTE_WORDS = {
    **dict.fromkeys(("kilobyte", "kilobytes"), "k"), **dict.fromkeys(("megabyte", "megabytes", "meg", "megs"), "m"),
    **dict.fromkeys(("gigabyte", "gigabytes", "gig", "gigs"), "g"), **dict.fromkeys(("terabyte", "terabytes"), "t"),
    **dict.fromkeys(("mebibyte", "mebibytes"), "mi"), **dict.fromkeys(("gibibyte", "gibibytes"), "gi"), **dict.fromkeys(("tebibyte", "tebibytes"), "ti"),
}
BYTE_UNIT = re.compile(r"(?i)^(?:[kmgtpe]i?b?|[kmgtpe]ib)$")
# Words after a number that make it no amount of its own ("3 times", "2x" is a factor, "2 of 3").
_NOT_AN_AMOUNT = {"times", "time", "x", "th", "st", "nd", "rd"}


def byte_unit(word: str) -> str | None:
    """A byte unit as Kubernetes writes it (in lower case), from any way people write one ("gb", "GiB", "megabytes")."""
    word = word.lower()
    if word in _BYTE_WORDS:
        return _BYTE_WORDS[word]
    if not BYTE_UNIT.match(word):
        return None
    return word[:-1] if word.endswith("b") else word


def number_of(text: str) -> Fraction:
    return Fraction(NUMBER_WORDS[text.lower()]) if text.lower() in NUMBER_WORDS else Fraction(text)


# ---------------------------------------------------------------- how an amount is meant

_MORE = r"(?:more|extra|additional|further|larger|bigger|higher)"
_FEWER = r"(?:fewer|less|lower|smaller)"
# Right before a number: an amount to add ("add 2", "by an extra 5Gi", "another 10Gi", "+2"), to take away ("remove 2"),
# or a step whose direction the verb gives ("by 2"). "add a 512Mi limit" states a limit, not an addition to one.
_STEP_BEFORE = re.compile(
    r"(?i)(?:(?P<up>(?<![\w-])(?:add(?:ing)?|plus)\s+(?:up\s+to\s+)?(?:(?:an?\s+|yet\s+)?(?:another|additional|extra|further)\s+)?|\+\s*"
    r"|(?<![\w-])(?:another|additional|extra|further)\s+|增加了?\s*|再?加\s*|多\s*|再\s*)"
    r"|(?P<down>(?<![\w-])(?:remov(?:e|ing)|subtract(?:ing)?|minus|drop(?:ping)?|cut(?:ting)?|take\s+away)\s+|减少了?\s*|减\s*)"
    r"|(?P<by>(?<![\w-])by\s+(?:(?:an?\s+)?(?:another|additional|extra|further)\s+|about\s+|around\s+)?))$"
)
# Right after a number and its unit: "2 more replicas", "10Gi more", "512Mi of extra memory", "2 fewer".
_STEP_AFTER = re.compile(
    rf"(?i)^\s*(?:(?:of\s+)?(?:(?:memory|ram|mem|cpu|disk|storage|space)\s+)?)(?:(?P<up>{_MORE})|(?P<down>{_FEWER}))(?![\w-])"
)
_TOTAL_AFTER = re.compile(r"(?i)^\s*(?:in\s+total|total|altogether|overall)(?![\w-])")
FROM_BEFORE = re.compile(r"(?i)(?:\bfrom|从|由)\s*$")
TO_AFTER = re.compile(rf"(?i)^\s*(?:[a-z]+\s*)??(?:\bto\b|->|→|=>|到|至)\s*{NUMBER}")
# Right before a number: the value to reach, or the field it is written beside ("to 5", "limit of 2Gi", "replicas=3",
# "max 5").
_TARGET_BEFORE = re.compile(
    r"(?i)(?:(?<![\w-])(?:to|into|at|of|is|are|be|have|has|having|with|run|running|exactly|only|just|total|an?)\s+"
    r"(?:(?:an?|the|exactly|only|just|total\s+of|about|(?:at\s+)?(?:least|most))\s+)*"
    r"|[=:>→]\s*|(?:到|至|为|成)\s*)$"
)
_FIELD_BEFORE = re.compile(
    r"(?i)(?<![\w-])(?:replicas?|count|min(?:imum)?|max(?:imum)?|(?:min|max)replica(?:s|count)|limits?|requests?|cpu|memory|mem|ram|size|capacity|revision|version|tag)\s*$"
)
# The value something has now, beside the amount a request asks for ("it has 10Gi and needs 10Gi more").
NOW_BEFORE = re.compile(r"(?i)(?<![\w-])(?:has|have|had|currently|now|is|at|of|uses?|used|using|only)\s+(?:(?:at|only|about|just|currently)\s+)*$")
NOW_AFTER = re.compile(r"(?i)^\s*(?:(?:is\s+|are\s+)?(?:now|today|currently|used|in\s+use|left|free|full)(?![\w-])|of\b)")

_UP_WORD = (
    r"(?:increas(?:e|ing)|rais(?:e|ing)|grow(?:ing)?|expand(?:ing)?|extend(?:ing)?|enlarg(?:e|ing)|bump(?:ing)?|boost(?:ing)?|up(?:scale|size)?|out"
    r"|add(?:ing)?|more|higher|larger|bigger|lift)"
)
_DOWN_WORD = r"(?:decreas(?:e|ing)|reduc(?:e|ing)|lower(?:ing)?|shrink(?:ing)?|cut(?:ting)?|down(?:scale|size)?|drop(?:ping)?|trim(?:ming)?|in|less|fewer|smaller|remov(?:e|ing))"
_DIRECTION = re.compile(
    rf"(?i)(?<![\w-])(?:(?P<up>{_UP_WORD})|(?P<down>{_DOWN_WORD}))(?![\w-])|(?P<up2>增加|增大|提高|扩容|扩大|加大|调大)|(?P<down2>减少|降低|缩容|缩小|减小|调小)"
)
_SENTENCE_BREAK = re.compile(r"[.?!](?=\s|$)|[。？！\n;]")
_CLAUSE_BREAK = re.compile(r"[,:;]|[.?!](?=\s|$)|[。？！，\n]|\band\b|\bthen\b")


# How far from an amount the words that say how it is meant are looked for.
_REACH = 400


def _sentence(text: str, start: int, end: int) -> tuple[int, int]:
    first, last = max(0, start - _REACH), min(len(text), end + _REACH)
    begin = max((m.end() for m in _SENTENCE_BREAK.finditer(text, first, start)), default=first)
    stop = _SENTENCE_BREAK.search(text, end, last)
    return begin, stop.start() if stop else last


# "in" and "out" are directions only as part of "scale in" and "scale out", with or without the name between the words.
_SCALE_LEAD = re.compile(r"(?i)\bscal(?:e|ing)\s+(?:[\w./'-]+\s+){0,10}$")
# After "in" when it stands apart from its verb: the end, or the amount. Anything else is the place ("scale web in shop").
_IN_ENDS = re.compile(r"(?i)\s*(?:$|[,;.!?]|(?:by|to|from)(?![\w-]))")
_IN_PLACE_OF_NAME = re.compile(
    r"(?i)\s+(?:(?:namespace|ns|[\w-]+\s+namespace)\b|the\b(?!\s+[\w./-]+\s+(?:deployment|stateful\s?set|workload|app|service)\b))"
)
# Right before a direction word: it tells how something is ("web, which is down", "it went up"), not what to do.
_IS_SO = re.compile(r"(?i)(?<![\w-])(?:is|are|was|were|went|goes|gone|currently|still)\s+$")


def _scales_in_or_out(before: str, word: re.Match) -> bool:
    lead = _SCALE_LEAD.search(before[: word.start()])
    if not lead:
        return False
    if word.group(0).lower() == "out":
        return True
    after = before[word.end() :]
    beside_verb = re.fullmatch(r"(?i)scal(?:e|ing)\s+", lead.group(0))
    return not _IN_PLACE_OF_NAME.match(after) if beside_verb else bool(_IN_ENDS.match(after))


def direction(before: str) -> bool | None:
    """Whether the last word of direction in before says up (True) or down (False); None without one. "in" says down
    only in "scale in web" and "scale web in": before a place ("scale up web in shop") it says nothing."""
    found = None
    for m in _DIRECTION.finditer(before):
        if m.group(0).lower() in ("in", "out") and not _scales_in_or_out(before, m):
            continue
        if _IS_SO.search(before[: m.start()]):
            continue
        found = bool(m.group("up") or m.group("up2"))
    return found


def meaning(text: str, start: int, number_end: int, end: int, tail: int) -> tuple[str, bool | None]:
    """How the amount at text[start:end] (its number ends at number_end, "more" between number and unit at tail) is
    meant: ("step", up), ("to", None), ("from", None), ("bare", None), or ("unclear", None)."""
    begin, stop = _sentence(text, start, end)
    before, after = text[begin:start], text[end:stop]
    step = _STEP_BEFORE.search(before)
    if step and step.group("by"):
        up = direction(before[: step.start()])
        if up is None:
            up = direction(after) if direction(after) is not None else None
        more = re.search(rf"(?i){_MORE}\s*$", step.group("by"))
        return ("step", True if more else up)
    if FROM_BEFORE.search(before):
        return "from", None
    if _TOTAL_AFTER.match(after):
        return "to", None
    inside = text[number_end:tail]
    if re.search(rf"(?i){_MORE}", inside):
        return "step", True
    if re.search(rf"(?i){_FEWER}", inside):
        return "step", False
    beside = _STEP_AFTER.match(after)
    if beside:
        return "step", bool(beside.group("up"))
    if step:
        return "step", bool(step.group("up"))
    if TO_AFTER.search(text[number_end:stop]):
        return "from", None
    if _TARGET_BEFORE.search(before):
        return "to", None
    clause = max((m.end() for m in _CLAUSE_BREAK.finditer(before)), default=0)
    if direction(before[clause:]) is not None and not re.search(rf"(?i)\bto\s+{NUMBER}", before[clause:]):
        return "unclear", None  # "increase the limit 2Gi", "scale it up 2 replicas": by or to
    return ("field" if _FIELD_BEFORE.search(before) else "bare"), None


# ---------------------------------------------------------------- reading a request


@dataclass(frozen=True)
class Amount:
    """One amount of a request, at text[start:end]. how: "to" (the value to reach), "step" (with up), "factor" (a
    multiple of the value now), "from", "bare" (a number with no word that says more) or "unclear"."""

    start: int
    end: int
    words: str
    number: Fraction
    unit: str
    how: str
    up: bool | None = None


_WRITTEN = re.compile(
    rf"(?i)(?<![A-Za-z0-9_.-])(?P<number>{NUMBER})(?P<inside>\s*(?:(?:{_MORE}|{_FEWER})(?=\s+[a-z])\s+)?)(?P<unit>%|[a-zA-Z]*)"
)
_PERCENT_WORDS = {"%", "percent", "pct"}
_OF_NOW = re.compile(r"(?i)^\s*of\s+(?:the\s+|its\s+|their\s+)?(?:current|present|existing|original|what\s+it)\b")
_FACTORS = (
    (re.compile(r"(?i)(?<![\w-])(?:doubl(?:e|ing)(?!\w|[\s-]?(?:check|click|quot|verif))|twice\s+(?:the|its|as)\b)"), Fraction(2)),
    (re.compile(r"(?i)(?<![\w-])(?:tripl|trebl)(?:e|ing)(?![\w-])"), Fraction(3)),
    (re.compile(r"(?i)(?<![\w-])quadrupl(?:e|ing)(?![\w-])"), Fraction(4)),
    (re.compile(r"(?i)(?<![\w-])(?:halv(?:e|ing)(?![\w-])|(?:in|to)\s+(?:a\s+|one\s+)?half(?![\w-])|half\s+(?:the|its|as|of)\b)"), Fraction(1, 2)),
)
_BY_HALF = re.compile(r"(?i)(?<![\w-])by\s+(?:a\s+|one\s+)?half(?![\w-])")
_MULTIPLE = re.compile(
    rf"(?i)(?:(?<![\w-])by\s+a\s+factor\s+of\s+(?P<a>{NUMBER})|(?<![\w.-])(?P<b>\d+(?:\.\d+)?)\s?[x×](?![\w-])|(?<![\w-])(?P<c>{NUMBER})\s+times\s+(?:the|its|as)\b)"
)
# One pod without a number: "add a replica", "another replica", "remove a pod".
_POD_WORD = r"(?:replica|pod|instance|copy)(?![\w-])(?!\s+(?:disruption|template|label|anti))"
_ONE = re.compile(
    rf"(?i)(?<![\w-])(?:(?P<up>add(?:ing)?\s+(?:an?|another)\s+(?:(?:extra|additional|more)\s+)?{_POD_WORD}|(?:another|an?\s+(?:extra|additional))\s+{_POD_WORD})"
    rf"|(?P<down>(?:remov(?:e|ing)|drop(?:ping)?|take\s+away)\s+an?\s+{_POD_WORD}))"
)
_JOINED = re.compile(r"^\s*(?:,|&|,?\s*\band\b)\s*$")


def read(text: str) -> list[Amount]:
    """Every amount text states, in order."""
    found: list[Amount] = []
    factors: list[Amount] = []
    for m in _MULTIPLE.finditer(text):
        number = number_of(m.group("a") or m.group("b") or m.group("c"))
        begin, _ = _sentence(text, m.start(), m.end())
        down = direction(text[begin : m.start()]) is False
        if number:
            factors.append(Amount(m.start(), m.end(), m.group(0), 1 / number if down else number, "", "factor"))
    for pattern, number in _FACTORS:
        factors += [Amount(m.start(), m.end(), m.group(0), number, "", "factor") for m in pattern.finditer(text)]
    for m in _BY_HALF.finditer(text):
        begin, _ = _sentence(text, m.start(), m.end())
        up = direction(text[begin : m.start()])
        factors.append(Amount(m.start(), m.end(), m.group(0), Fraction(3, 2) if up else Fraction(1, 2), "", "unclear" if up is None else "factor"))
    for m in _ONE.finditer(text):
        found.append(Amount(m.start(), m.end(), m.group(0), Fraction(1), "replica", "step", bool(m.group("up"))))
    taken = [(f.start, f.end) for f in [*factors, *found]]
    for m in _WRITTEN.finditer(text):
        if any(s <= m.start() < e for s, e in taken):
            continue
        unit = m.group("unit").lower()
        if unit in _NOT_AN_AMOUNT:
            continue
        number = number_of(m.group("number"))
        # A word that is no unit of anything stays outside the amount ("to 5 and").
        known = unit in COUNT_WORDS or unit in TIME_WORDS or unit in CPU_WORDS or unit in MILLICPU_WORDS or unit in _PERCENT_WORDS or byte_unit(unit)
        number_end, tail = m.end("number"), m.start("unit")
        end = m.end() if known else (tail if m.group("inside").strip() else number_end)
        how, up = meaning(text, m.start(), number_end, end, tail)
        before = text[_sentence(text, m.start(), end)[0] : m.start()]
        after = _STEP_AFTER.match(text[end:]) if how == "step" else None
        lead = _STEP_BEFORE.search(before) if how == "step" else None
        start, stop = (m.start() - len(lead.group(0)) if lead else m.start()), (end + after.end() if after else end)
        words = text[start:stop].strip()
        if unit in _PERCENT_WORDS:
            if how == "step" and up is not None:
                found.append(Amount(start, stop, words, 1 + number / 100 if up else 1 - number / 100, "", "factor"))
            elif how == "step" or (how == "to" and re.search(r"(?i)\bto\s+(?:about\s+)?$", before)):
                of_now = _OF_NOW.match(text[end:])
                found.append(Amount(start, stop, words, number / 100, "", "factor" if how == "to" and of_now else "unclear"))
            continue  # any other percentage ("at 80%", "90% full") is not an amount asked for
        found.append(Amount(start, stop, words, number, unit if known else "", how, up))
    found.sort(key=lambda a: a.start)
    return sorted([*_joined(text, found), *factors], key=lambda a: a.start)


def _joined(text: str, found: list[Amount]) -> list[Amount]:
    """The amounts with a list read as one: "add 1 CPU and 2Gi" adds both, "1 CPU and 2Gi more" too. An amount written
    only beside its field after a step ("cpu by 500m and memory 1Gi") says neither."""
    out = list(found)
    for i in range(1, len(out)):
        a, b = out[i - 1], out[i]
        if a.how == "step" and b.how in ("bare", "unclear") and _JOINED.match(text[a.end : b.start]):
            out[i] = Amount(b.start, b.end, b.words, b.number, b.unit, "step", a.up)
        elif a.how == "step" and b.how == "field" and re.fullmatch(r"(?i)\s*(?:,|,?\s*and)\s+(?:the\s+|its\s+)?(?:(?:cpu|memory|mem|limits?|requests?|min|max)\s*)+", text[a.end : b.start]):
            out[i] = Amount(b.start, b.end, b.words, b.number, b.unit, "unclear")
    for i in range(len(out) - 2, -1, -1):
        a, b = out[i], out[i + 1]
        if b.how == "step" and a.how in ("bare", "unclear") and _JOINED.match(text[a.end : b.start]):
            out[i] = Amount(a.start, a.end, a.words, a.number, a.unit, "step", b.up)
    return out


# ---------------------------------------------------------------- the value a change asks for

_SPACE = re.compile(r"\s+")

@dataclass(frozen=True)
class Asked:
    """The value to reach, in units (a count, millicores, or bytes). relative: worked out from the value now; words
    and computed then say what the request wrote and the sum. note: one sentence for the approver, or None."""

    units: int
    relative: bool = False
    words: str = ""
    computed: str | None = None
    note: str | None = None

    def same_as(self, other: "Asked | None") -> bool:
        """The same value, or the same step from each field's own value ("raise request and limit by 256Mi")."""
        return other is not None and (self.units == other.units or (self.relative and other.relative and self.words == other.words))


def _units(amount: Amount, resource: str | None) -> tuple[int, str] | None:
    """(units, quantity as Kubernetes writes it) of an amount of resource (None: a count), or None for an amount of
    something else."""
    number = amount.number
    text = str(int(number)) if number == int(number) else f"{float(number):g}"
    unit = amount.unit
    if resource is None:
        if (unit and unit not in COUNT_WORDS) or number != int(number):
            return None
        return int(number), text
    if unit in COUNT_WORDS or unit in TIME_WORDS:
        return None
    if resource == "cpu":
        if unit in MILLICPU_WORDS or unit == "m":
            spelled = text + "m"
        elif not unit or unit in CPU_WORDS:
            spelled = text
        else:
            return None
    else:
        suffix = byte_unit(unit) if unit else None
        if suffix is None or suffix.startswith("e"):
            return None
        spelled = text + (suffix[0].upper() + "i" if suffix.endswith("i") else "k" if suffix == "k" else suffix.upper())
    try:
        return quantities.to_units(resource, spelled), spelled
    except (ValueError, ArithmeticError):
        return None


def _hint(value, resource: str | None) -> int | None:
    """The model's value in units, or None when it gave none that can be read."""
    if value is None or isinstance(value, bool):
        return None
    try:
        if resource is None:
            number = float(value)
            return int(number) if number == int(number) else None
        return quantities.to_units(resource, str(value).strip().lstrip("+"))
    except (ValueError, TypeError, ArithmeticError):
        return None


def _other_base(value, spelled: str) -> bool:
    """Whether value and spelled are one number with a decimal and a binary unit (512Mi for "512 MB")."""
    a, b = re.fullmatch(r"\s*([\d.]+)\s*([KMGTP])(i?)\s*", str(value or "").replace("k", "K")), re.fullmatch(r"([\d.]+)([KMGTP])(i?)", spelled.replace("k", "K"))
    return bool(a and b) and Fraction(a.group(1)) == Fraction(b.group(1)) and a.group(2) == b.group(2) and a.group(3) != b.group(3)


def reached(amount: Amount, current: int | None, resource: str | None, what: str) -> tuple[Asked | None, str | None]:
    """(the value a step or factor reaches from current, None) or (None, why not)."""
    show = (lambda n: str(n)) if resource is None else (lambda n: quantities.format_units(resource, n))
    ask = f"State the final value for {what}."
    if amount.how == "unclear" or (amount.how == "step" and amount.up is None):
        return None, f"\"{amount.words}\" can be read as the value {what} should have or as a change from what it has now{f' ({show(current)})' if current is not None else ''}. {ask}"
    if current is None:
        return None, f"The request changes {what} from its current value (\"{amount.words}\"), and it has none set. {ask}"
    if amount.how == "factor":
        exact = current * amount.number
        total = math.ceil(exact)
        rounded = ""
        if resource is None and total != exact:
            return None, f"\"{amount.words}\" of {current} is {float(exact):g}, not a whole number. {ask}"
        if resource == "memory" and current % quantities.MI == 0 and total % quantities.MI:
            total = math.ceil(exact / quantities.MI) * quantities.MI
        if total != exact:
            rounded = ", rounded up"
        computed = f"{show(current)} x {float(amount.number):g} = {show(total)}{rounded}"
    else:
        step = _units(amount, resource)
        if step is None:
            return None, f"\"{amount.words}\" is not an amount of {what}. {ask}"
        total = current + step[0] if amount.up else current - step[0]
        computed = f"{show(current)} {'+' if amount.up else '-'} {step[1]} = {show(total)}"
        if total < 0:
            return None, f"\"{amount.words}\" is more than {what} has now ({show(current)}). {ask}"
    note = f"The request says \"{amount.words}\" for {what}: worked out from the value now, {computed}."
    return Asked(total, True, amount.words, computed, note), None


def asked(prompt: str, quote: str | None, value, current: int | None, resource: str | None, what: str) -> tuple[Asked | None, str | None]:
    """The value the request asks for where it says quote, which must be verbatim in it: (value, None), or (None, why
    not), the reason None when the quote states no such amount at all. value is the model's number: the value itself
    when the request states it, and for a step or a factor only what tells two quoted amounts apart. current is the
    value now, in units."""
    text, said = _SPACE.sub(" ", prompt or "").strip(), _SPACE.sub(" ", quote or "").strip()
    places = [m.span() for m in re.finditer(re.escape(said), text, re.IGNORECASE)] if said else []
    if not places:
        return None, None
    every = read(text)
    hint = _hint(value, resource)
    results: dict[int, tuple[Asked, bool]] = {}
    problem = None
    for start, end in places:
        for amount, pair in _quoted(text, start, end, every, resource):
            if amount.how in ("step", "factor", "unclear"):
                result, why = reached(amount, current, resource, what)
                if result is None:
                    problem = problem or why
                    continue
                if pair is not None and (_units(pair, resource) or (None,))[0] != result.units:
                    problem = problem or (
                        f"\"{text[amount.start : pair.end]}\" names a change and a value that do not agree ({result.computed}). State only the final value for {what}."
                    )
                    continue
                literal = _units(amount, resource) if amount.how == "step" else None
                results[result.units] = (result, hint in (result.units, literal[0] if literal else None))
            else:
                stated = _units(amount, resource)
                if stated is None or hint is None:
                    continue
                units, spelled = stated
                if units == hint:
                    results[units] = (Asked(units), True)
                elif resource == "memory" and _other_base(value, spelled):
                    results[units] = (
                        Asked(units, note=f"The request says \"{amount.words}\" for {what}, which Kubernetes reads as {spelled} (powers of 1000); {str(value).strip()} would be another size."),
                        True,
                    )
    if problem:
        return None, problem
    if len(results) > 1 and current in results and not results[current][0].relative:
        results.pop(current)  # what it has now, said beside what is asked for ("it has 2 replicas; add 2 replicas")
    chosen = [r for r, hinted in results.values() if hinted] if len(results) > 1 else [r for r, _ in results.values()]
    if len(chosen) == 1:
        return chosen[0], None
    if len(results) > 1:
        return None, f"The request states more than one amount where it says \"{quote}\". State the final value for {what}."
    return None, None


def _quoted(text: str, start: int, end: int, every: list[Amount], resource: str | None) -> list[tuple[Amount, Amount | None]]:
    """The amounts of resource the quote at text[start:end] holds, each with the value to reach written right after a
    step ("by 2 to 5"); without any, the factor or single pod of the sentence it stands in ("the memory limit" quoted
    from "double the memory limit")."""

    def fits(a: Amount) -> bool:
        return a.how != "from" and (a.how == "factor" or _units(a, resource) is not None or (a.how == "unclear" and not a.unit))

    inside = [a for a in every if a.start < end and a.end > start and fits(a)]
    if not inside and not any(a.start < end and a.end > start for a in every):
        begin, stop = _sentence(text, start, end)
        inside = [a for a in every if begin <= a.start and a.end <= stop and fits(a)]
        if len(inside) != 1 or (inside[0].how != "factor" and HAS_NUMBER.search(inside[0].words)):
            inside = []
    out = []
    for a in inside:
        pair = None
        if a.how in ("step", "factor"):
            following = next((b for b in every if b.start >= a.end), None)
            if following and following.how in ("to", "field", "bare") and re.fullmatch(r"(?i)\s*[,(]?\s*(?:up\s+|down\s+)?(?:(?:to|for|making|so)\s+(?:an?\s+total\s+of\s+|it\s+)?)?", text[a.end : following.start]) and _units(following, resource):
                pair = following
        out.append((a, pair))
    paired = {id(p) for _, p in out if p is not None}
    return [(a, p) for a, p in out if id(a) not in paired]


# ---------------------------------------------------------------- revisions

_REVISIONS = r"(?:(?:more|earlier|older|previous|prior)\s+)?(?:revisions?|versions?|releases?|rollouts?)(?![\w-])"
# "back 2 revisions", "by 2 revisions", "two versions ago", "undo the last 2 rollouts", "back by 2", "roll back checkout 2
# versions": a count that stands elsewhere ("we made 3 releases today, roll back") is not how far to go.
_BACK_STEPS = re.compile(
    rf"(?i)(?:\b(?:back|undo|revert|by)\s+(?:by\s+)?(?:(?:the\s+)?last\s+)?(?P<a>{NUMBER})\s+{_REVISIONS}"
    rf"|(?<![\w.-])(?P<b>{NUMBER})\s+{_REVISIONS}\s+(?:back|ago|earlier|before)\b"
    rf"|\bback\s+(?:by\s+)?(?P<c>{NUMBER})(?=\s*(?:$|[,.;!]|\bin\b|\bon\b|\bfor\b))"
    rf"|\broll\s*-?back\b(?:\s+[\w./-]+){{1,8}}?\s+(?P<d>{NUMBER})\s+{_REVISIONS}(?=\s*(?:$|[,.;!]|\bin\b)))"
)
_BACK_TO = re.compile(r"(?i)\bto\s+(?:the\s+)?(?:revision|rev)\s*(?:number\s*|no\.?\s*|#\s*)?(\d+)\b")


def revisions_back(prompt: str | None) -> int | None:
    """How many revisions back the request asks to go ("roll back 2 revisions", "two versions back"), or None."""
    for m in _BACK_STEPS.finditer(prompt or ""):
        number = number_of(next(g for g in m.groups() if g))
        if number == int(number) and number >= 1:
            return int(number)
    return None


def revision_named(prompt: str | None) -> int | None:
    """The one revision number the request says to go back to ("to revision 4"), or None."""
    named = {int(m.group(1)) for m in _BACK_TO.finditer(prompt or "")}
    return named.pop() if len(named) == 1 else None
