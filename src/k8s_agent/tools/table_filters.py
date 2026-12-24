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

from . import amounts, catalog, quantities, table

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


_UNITS = {word: n for n, word in enumerate(("one", "two", "three", "four", "five", "six", "seven", "eight", "nine"), 1)}
_TEENS = {word: n for n, word in enumerate(
    ("ten", "eleven", "twelve", "thirteen", "fourteen", "fifteen", "sixteen", "seventeen", "eighteen", "nineteen"), 10)}
_TENS = {word: n for n, word in zip(range(20, 100, 10), ("twenty", "thirty", "forty", "fifty", "sixty", "seventy", "eighty", "ninety"))}
_ANY_UNIT, _ANY_TEEN = "|".join(_UNITS), "|".join(_TEENS)
_BELOW_100 = rf"(?:(?:{'|'.join(_TENS)})(?:[\s-](?:{_ANY_UNIT}))?|{_ANY_TEEN}|{_ANY_UNIT})"
_HUNDREDS = rf"(?:(?:{_ANY_UNIT}|an?)\s+)?hundred(?:\s+(?:and\s+)?{_BELOW_100})?"
_NUMBER_WORDS = re.compile(
    rf"(?<![\w-])(?:(?:(?:{_BELOW_100}|an?)\s+)?thousand(?:\s+(?:and\s+)?(?:{_HUNDREDS}|{_BELOW_100}))?|{_HUNDREDS}"
    rf"|(?:(?:{_ANY_UNIT}|an?)\s+)?dozen|{_BELOW_100})(?![\w-])"
)
# "the latest event", "just one pod": how a request says 1.
_ONE = re.compile(
    r"\b(?:one|single|last|latest|newest|oldest|first|most\s+recent|biggest|largest|highest|busiest)\s+(?:[a-z-]+\s+){0,2}?"
    r"(?:pod|container|node|event|line|revision|job|deployment|workload|object|entry|row|result)\b"
)


def _in_digits(words: str) -> str:
    """"twenty-five" as "25", "two hundred and ten" as "210". A lone "one" stays: it is as often a pronoun as a count."""
    if words == "one":
        return words
    total, part = 0, 0
    for word in re.split(r"[\s-]+", words):
        if word in ("hundred", "dozen"):
            part = (part or 1) * (100 if word == "hundred" else 12)
        elif word == "thousand":
            total, part = (part or 1) * 1000, 0
        else:  # "a", "an" and "and" add nothing
            part += _UNITS.get(word) or _TEENS.get(word) or _TENS.get(word) or 0
    return str(total + part)


def numbers_in_digits(text: str) -> str:
    """`text` in lower case with its counts in plain digits: "1,000", "ten" and "a hundred" as "1000", "10" and "100"."""
    return _NUMBER_WORDS.sub(lambda m: _in_digits(m.group(0)), plain_numbers((text or "").lower()))


def _said(request: str) -> str:
    return re.sub(r"\s+", " ", numbers_in_digits(request)).strip()


# What stands before a count that says how much to return, not how many there are ("are 3 pods down?").
ASKS_FOR = (
    r"(?:\b(?:show|list|get|give|give\s+me|show\s+me|print|display|fetch|read|return|describe|only|just|at\s+most|up\s+to|last|latest|newest|recent|first|top"
    r"|(?<!\d\s)(?<!\bout\s)of)\s+|\bthe\s+(?=\d+\s+(?:last|latest|newest|most\s+recent|youngest|oldest)\b))"
)
# Short names that are words of their own, or a unit of time ("the last 3 hr").
_NOT_A_KIND_NAME = frozenset({"no", "so", "limits", "keda", "hr"})
_UNIT_OF_TIME = r"(?:seconds?|secs?|minutes?|mins?|hours?|hrs?|days?|weeks?|months?)"


def kind_words(kind: str) -> str | None:
    """A pattern of how people write a kind (or another counted word, "lines"), singular or plural: its name, plural and
    short names, with or without a space ("config maps", "policies", "pvcs"). None for no name at all."""
    word = (kind or "").strip().lower().split(".")[0]
    names = {re.sub(r"[^a-z]", "", word)}
    known = catalog.resolve(word)
    if known in catalog.KINDS:
        names |= {known.lower(), *catalog.get(known).aliases}
    stems = set()
    for name in names - _NOT_A_KIND_NAME:
        if len(name) < 2:
            continue
        if re.search(r"(?:ies|[^aeiou]y)$", name):
            name = re.sub(r"(?:ies|y)$", "", name)
        elif len(name) > 3:
            name = re.sub(r"(?<=[^s])s$", "", re.sub(r"(?<=ss)es$", "", name))
        stems.add(r"\s?".join(name) if len(name) > 5 else name)
    return rf"(?:{'|'.join(sorted(stems, key=lambda s: (-len(s), s)))})(?:s|es|y|ies)?\b" if stems else None


# ---- a number that says how many there are, not how many to return

_CLAUSE_END = re.compile(r"[.;:!?](?=\s|$)|,(?=\s)")
_SHOW = r"(?:show|list|get|give|print|display|fetch|read|return|describe|include|send|see|want|need|check)"
_ASKED_IN = re.compile(rf"(?:^|\b(?:please|and|then|also|now|just|only|you|to|me|kubectl)\s+){_SHOW}\b|\b(?:i|we)\s+(?:want|need)\b")
_FEW = r"(?:only|just|exactly|about|around|over|at\s+(?:most|least)|up\s+to|(?:more|less|fewer)\s+than|the|first|last|latest|top)"
# "show me only 3 ...": the verb asks for that many.
_ASKED_FOR = re.compile(rf"(?:{_ASKED_IN.pattern})(?:\s+(?:me|us|{_FEW}))*\s+$")
_ALL_OF = re.compile(r"\b(?:all|every|each|both)(?:\s+one)?(?:\s+of)?(?:\s+(?:the|these|those|my|our))?\s+$")
# "the last 5 jobs", "the 5 newest pods": a selection, so a request for that many even where the sentence goes on about them.
_SELECTED = re.compile(r"\b(?:first|last|latest|newest|recent|oldest|youngest|top|worst|biggest|largest|highest|busiest|heaviest)\s+(?:the\s+)?$")
_SELECTED_AFTER = re.compile(r"\s+(?:last|latest|newest|(?:most\s+)?recent|oldest|youngest|worst|biggest|largest|highest|busiest|heaviest)\b")
# "there are only 2 nodes ready", "we get 3 pods crashing", "you listed only 5 problems".
_THERE_ARE = re.compile(
    rf"(?:\bthere(?:\s+(?:is|are|was|were)|'s|'re)|\b(?:has|had|having|got|gets|gave|sees|saw|runs|listed|returned|showed|shows|printed|reports|reported|says|said)"
    rf"|\b(?:we|i|they|it|that|logs?|dashboard)\s+(?:only\s+|just\s+)?(?:have|see|get|show|list|run|return|print|report))(?:\s+(?:me|us|{_FEW}))*\s+$"
)
# "we expect 2", "there should be 2 pods", "web is supposed to have 2 pods": how many there ought to be.
_THERE_OUGHT = re.compile(
    rf"(?:\bexpect(?:s|ed|ing)?(?:\s+(?:count|number|total))?(?:\s+(?:is|are|was|of|to\s+(?:be|have|see|find|get)))?|\bsupposed\s+to\s+(?:be|have|run|see|get)"
    rf"|\b(?:should|must|ought\s+to|needs?\s+to|has\s+to|have\s+to|will|would|might|may)\s+(?:be|have|run)|\b(?:needs|requires?))(?:\s+{_FEW})*\s+$"
)
# "the list should have 5 pods": the answer ought to.
_THE_ANSWER = re.compile(r"\b(?:table|list|report|output|answer|results?|reply|response|summary|overview)\s+(?:should|must|needs?|has|have|ought|is|will|would|may)\b[^.;!?]*$")
# "can we see 5 pods", "make it show 5 pods", "a table that shows 5 pods": wanted, not there.
_TO_BE = re.compile(
    r"\b(?:(?:can|could|may|should|must|would|will|let|make|have|so)\s+(?:sure\s+)?(?:that\s+)?(?:we|i|it|they|that)|(?:a|an|one)\s+(?:[a-z]+\s+)?(?:table|list|report|output|summary|overview)\s+(?:that|which))"
    r"\s+(?:only\s+|just\s+)?(?:have|has|see|get|shows?|lists?|returns?|prints?|reports?)\b[^.;!?]*$"
)
# "not only 5", "rather than 5 lines"; "why not list 5 pods" asks for them.
_NOT_THAT = re.compile(
    r"(?:(?<!\bwhy )\bnot|n't|\binstead\s+of|\brather\s+than)(?:\s+(?:show|list|give|return|print|limit|me|it|to|only|just|the|first|last|latest|top))*\s+$")
_WHICH = re.compile(r"\b(?:which|what)\s+$")
# The words of the thing counted, up to a verb about it; what starts another phrase ends them ("5 pods that are ...").
_COUNTED_WORDS = (
    r"(?:\s+(?!(?:that|which|who|whose|where|when|if|and|or|but|the|an?|this|it|its|they|you|we|i|in|on|of|for|from|with|by|at|since|as|to)\b)[a-z-]+)"
)
# Which ones are counted, between the counted thing and the verb: "2 pods [of web] are running", "2 [of the web pods] are up".
_COUNTED_OF = (
    r"(?:\s+(?:of|in|on|from|for|at|with|under|by)(?:\s+(?!(?:that|which|who|whose|where|when|if|and|or|but)\b)[\w./-]+){1,4}?)"
)
# "2 pods will do", "the last 20 lines are enough", "10 pods are all I need": that many are what is asked for.
SUFFICES = (
    r"(?:suffices?|(?:will|would|should|can|must)\s+(?:do|suffice)|(?:is|are|will\s+be|would\s+be|should\s+be|must\s+be)\s+(?:(?:more\s+than|quite|just|perfectly|totally|good)\s+)*"
    r"(?:enough|sufficient|plenty|fine|ok|okay|good|perfect|needed|wanted|required|relevant|interesting|important|useful|of\s+interest|listed|shown|returned|displayed|printed|included|(?:what|all)\s+(?:that\s+)?(?:i|we)))\b"
)
_ENOUGH = re.compile(rf"^[^.;:!?,]*?\s{SUFFICES}")
_IS_SO = re.compile(
    rf"^{_COUNTED_WORDS}{{0,3}}?\s+(?:(?:is|are|was|were|has|have|had|do|does|did)(?:n't)?|can't|cannot|should|must|ought|expected|supposed|required|remain(?:s|ed)?|exist(?:s|ed)?"
    r"|appear(?:s|ed)?|seem(?:s|ed)?|look(?:s|ed)?|came|went|disappeared|vanished)\b"
)
_OF_THEM_ARE = re.compile(rf"^{_COUNTED_WORDS}{{0,3}}?{_COUNTED_OF}{{1,2}}?\s+(?:is|are|was|were|has|have|had)(?:n't)?\b")
_HAPPENED = re.compile(rf"^(?:{_COUNTED_WORDS}{{1,3}}?|{_COUNTED_WORDS}{{0,3}}?{_COUNTED_OF}{{1,2}}?)\s+(?:failed|crashed|died|broke|succeeded|stopped|restarted|ran|fail|crash|run|restart)\b")
# In a clause with one of these, "list everything" is what the request does not want.
_UNWANTED = re.compile(
    r"\b(?:not|no|never|nobody|none|nothing|without|avoid|skip|unnecessary|needless|pointless|useless|cannot|dont|too)\b|n't\b|\b(?:instead\s+of|rather\s+than)\b")


def _asks_for_all(text: str, noun: str | None) -> bool:
    """Whether the request asks for all of `noun`: "list all pods", "show the whole log", "print everything". Not where it
    says not to ("no need to list everything"), nor for all that is of some sort ("list all lines with an error")."""
    every = rf"(?:all|every)\s+(?:(?:of\s+)?(?:the|my|our|them|these|those)\s+)?(?:[a-z-]+\s+){{0,2}}?{noun}|" if noun else ""
    pattern = (
        rf"\b{_SHOW}\b[^.;!?]{{0,40}}?(?<!\bof )(?<!\bin )(?<!\bfor )(?<!\bfrom )(?<!\bacross )\b(?:{every}everything\b"
        r"|all\s+of\s+(?:them|it)\b|(?:whole|entire|full|complete)\s+(?:list|logs?|output|report|table|history|thing)\b)"
        r"(?!\s+(?:about|else|that|which|who|whose|with|where|containing|matching|(?:is|are|was|would\s+be)(?:n't)?)\b)"
    )
    for m in re.finditer(pattern, text):
        clause = max((c.end() for c in re.finditer(r"[.;:!?,](?=\s)|\bbut\b", text[: m.end()])), default=0)
        if not _UNWANTED.search(text, min(clause, m.start()), m.end()):
            return True
    return False


_AROUND = 400  # characters


def describes(text: str, start: int, end: int, noun: str | None = None) -> bool:
    """Whether the number at `text[start:end]` (`text` from `numbers_in_digits`, single spaces) says how many there are or how
    long ago, not how many to return: "only 2 pods are running", "all 3 pods", "the last 10 minutes". `noun` is a pattern
    of what it counts: "list all jobs" after "the last 2 jobs failed" asks for more than the 2. A number that could be
    either is taken as how many to return."""
    # What stands around the number is enough to tell: a long request would be read again for each of its numbers.
    text, start, end = text[max(0, start - _AROUND) : end + _AROUND], min(start, _AROUND), min(start, _AROUND) + end - start
    begins = max((m.end() for m in _CLAUSE_END.finditer(text, 0, start)), default=0)
    ends = _CLAUSE_END.search(text, end)
    before, after, rest = text[begins:start].lstrip(), text[end : ends.start() if ends else len(text)], text[end:]
    if re.match(rf"\s*{_UNIT_OF_TIME}\b", after) or _NOT_THAT.search(before):
        return True
    selected = _SELECTED.search(before) is not None or _SELECTED_AFTER.match(after) is not None
    if _ALL_OF.search(before) and not selected:
        return True
    if _ASKED_FOR.search(before) or _ENOUGH.search(after):
        return False
    asked = _ASKED_IN.search(before) is not None
    told = (_THERE_ARE.search(before) is not None and not _TO_BE.search(before)) or ((_IS_SO.search(after) or _OF_THEM_ARE.search(after)) is not None and not _WHICH.search(before))
    told = told or (_THERE_OUGHT.search(before) is not None and not _THE_ANSWER.search(before))
    happened = not asked and _HAPPENED.search(after) is not None
    if selected:
        return (told or happened) and _asks_for_all(rest, noun)
    return told or (happened and any(_ASKED_IN.search(clause.strip()) for clause in _CLAUSE_END.split(rest)[1:]))


def stated_count(request: str, kind: str, lead: str = ASKS_FOR) -> int | None:
    """How many of `kind` ("configmaps", "Pod", "lines") the request asks for: "3 configmaps", "the last ten events".
    None when it states no such count, or two different ones."""
    noun = kind_words(kind)
    if noun is None:
        return None
    said = _said(request)
    found = re.finditer(rf"{lead}(\d{{1,6}})\s+(?:(?!(?:{_UNIT_OF_TIME}|of|in|on|with|for|from|by|the|a|each|every)\b)[a-z-]+\s+){{0,2}}?{noun}", said)
    counts = {int(m.group(1)) for m in found if not describes(said, *m.span(1), noun)} - {0}
    return counts.pop() if len(counts) == 1 else None


def number_stated(number, request: str) -> bool:
    """Whether the request states this count, in digits or in words. A limit nobody asked for would cut an answer."""
    if isinstance(number, bool) or not isinstance(number, (int, float, str)):
        return False
    said = _said(request)
    wanted = _count_text(number)
    return word_in(wanted, request) or word_in(wanted, said) or (wanted == "1" and _ONE.search(said) is not None)


def _count_text(number) -> str:
    return str(int(number)) if isinstance(number, float) and number == int(number) else str(number).strip()


def limit_stated(number, request: str, kind: str = "") -> bool:
    """Whether the request states this number as how many of `kind` to return: stated, and not only as how many there are
    ("list all pods, there should be 3")."""
    if not number_stated(number, request):
        return False
    said, noun = _said(request), kind_words(kind)
    places = [m.span() for m in re.finditer(rf"(?<![\w.-]){re.escape(_count_text(number))}(?![\w-]|\.\d)", said)]
    return not places or not all(describes(said, *place, noun) for place in places)


_NEWEST = r"(?:last|latest|newest|(?:most\s+)?recent(?:ly\s+(?:created|added|started))?|youngest)"


# What happens to an object after it was made: "the last 3 pods that restarted" are not the 3 newest pods.
_LATER = r"(?:restart(?:ed)?|updated?|changed?|modified|modify|rolled|scaled|touched|edited)"


def time_order(request: str, kind: str, count: int) -> str | None:
    """"newest" or "oldest" when the `count` objects of `kind` the request asks for are the newest or the oldest ones ("the
    last 3 jobs", "the 5 newest pods", "the latest deployment"); None when it says neither."""
    noun = kind_words(kind)
    if noun is None:
        return None
    said, number = _said(request), rf"{_count_text(count)}\s+"
    for order, words in (("newest", _NEWEST), ("oldest", r"oldest")):
        placed = rf"(?:{words}\s+{number}|{number}{words}\s+" + (rf"|{words}\s+(?!\d))" if _count_text(count) == "1" else ")")
        if re.search(rf"\b{placed}(?:(?!(?:{_UNIT_OF_TIME}|of|in|on|with|{_LATER})\b)[a-z-]+\s+){{0,2}}?{noun}(?!\s+(?:(?:that|which|to|to\s+be|were|was|have|has|had|got|been)\s+)*{_LATER}\b)", said):
            return order
    return None


# ---- the columns to show

# "the columns name and status", "the name and status columns". Not a column to sort by, to add or to leave out.
_COLUMNS = re.compile(r"(?<![\w-])(?:columns?|fields?)(?![\w-])")
_NOT_TO_SHOW = re.compile(
    r"\b(?:by|all|every|any|each|other|more|include|including|add|adding|also|plus|without|hide|hiding|omit|omitting|skip|drop|except|excluding|not|no|don't)"
    r"(?:\s+(?!(?:with|only|just|show|showing|namespaces?)\b)[^\s.,;:!?]+){0,5}\s+$")
_NOTHING_ELSE = re.compile(r"\b(?:nothing\s+(?:else|more)|no\s+(?:other|further|more)\s+(?:columns?|fields?|details?|information|info))\b")
# Words of a column that people write in another way.
_COLUMN_SAID = {"pct": r"percent(?:age)?s?|%|pct", "created": r"created|creation|age", "restarts": r"restarts?|restart\s+counts?", "name": r"names?"}


def columns_stated(columns: list[str], request: str, kind: str = "") -> bool:
    """Whether the request asks to see only some columns ("only the name and status", "the columns name and node", "names
    only"), `columns` being the ones the model read in it. Mentioning one ("with their memory usage") is not that, nor is
    "only" said of the objects ("only running pods"). When in doubt no: a table with every column holds the answer too."""
    text = re.sub(r"\s+", " ", request or "").lower()
    if _NOTHING_ELSE.search(text):
        return True
    if any(not _NOT_TO_SHOW.search(text[max(0, m.start() - _AROUND) : m.start()]) for m in _COLUMNS.finditer(text)):
        return True
    words = {w for c in columns for w in re.split(r"[^a-z0-9]+", c.lower()) if len(w) > 1} - {"of", "at"}
    if not words:
        return False
    said = "|".join(sorted((_COLUMN_SAID.get(w) or re.escape(w) + "s?" for w in words), key=lambda s: (-len(s), s)))
    column = rf"(?:{said})(?![\w-])"
    noun = kind_words(kind) or r"(?:objects?)\b"
    # "only [show me] [the] [pod's] name and status", "just the name"; "just show ..." is only a way to ask.
    lead = rf"(?<![\w-])(?:only(?:\s+(?:with|{_SHOW}|me|us|to))*|just(?:\s+with)?)\s+(?:(?:the|their|its|each)\s+)*(?:{noun}(?:'s?)?\s+(?:the\s+)?)?"
    for m in re.finditer(rf"{lead}{column}(?:[\s,&/]+(?:and\s+|the\s+|their\s+)*{column})*", text):
        if not re.match(rf"[\s,]+(?:and\s+)?{noun}", text[m.end() :]):  # "only ready pods": which pods, not which columns
            return True
    return re.search(rf"(?<![\w-]){column}\s+only(?=\s*(?:[.,;:!?)]|$))", text) is not None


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
