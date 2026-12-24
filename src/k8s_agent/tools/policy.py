"""Rules that must hold even when the model misbehaves.

Everything here is decided in code, never by the LLM: whether a request
explicitly asked for an autoscaler or resource change, and the risk tier shown to the approver. Logs, events and
annotations reach the model's context and can carry hostile text; none of them can argue with a regex or an
integer comparison.
"""

import re

from . import amounts, quantities, table_filters

# A target replica count above this is a critical risk, unless options.high_replica_threshold sets another.
DEFAULT_HIGH_REPLICA_THRESHOLD = 30
# A lowered memory request or limit below this many times the container's current usage is a `critical` risk (an
# OOM-killed service). Not configurable.
DECREASE_USAGE_MARGIN = 1.2

_AUTOSCALER_WORDS = re.compile(
    r"(?i)(keda|scaled\s*-?\s*object|\bhpa\b|horizontal\s*pod\s*autoscaler|autoscal\w*|自动扩缩|弹性伸缩)"
)
# Wording that asks for an in-place pod resize rather than a Deployment change. A pod name alone is not enough:
# on-call prompts quote pod names from health findings while asking for the Deployment's memory to change.
# "Without a restart" counts only when it is about the change itself: the phrase ends there, or names the pods or
# containers ("without restarting the pod"). "without restarting the job queue" or "no restart loop" is not it.
_NO_RESTART_TAIL = (
    r"(?:\s+(?:of\s+)?(?:it|them|the\s+pods?|pods?|the\s+containers?|containers?|the\s+deployment))?"
    r"(?=\s*(?:[.,;:!?)]|$|\band\b|\bplease\b))"
)
_IN_PLACE_WORDS = re.compile(
    r"(?i)(in[\s-]?place|\bresize\b[^.\n]{0,40}\bpod\b|\bpod\b[^.\n]{0,40}\bresize\b"
    rf"|without\s+(?:a\s+|any\s+)?(?:restart(?:ing)?|rollouts?|rolling|recreat\w*|redeploy\w*){_NO_RESTART_TAIL}"
    rf"|\bno\s+(?:rollouts?|restarts?|recreat\w*){_NO_RESTART_TAIL}|原地|不重建|不重启|不滚动)"
)
_SPACE = re.compile(r"\s+")


def _normalize(text: str) -> str:
    return _SPACE.sub(" ", text or "").strip().casefold()


# A number standing on its own (not part of a name such as "checkout-3"), in digits or as a word, and the word right
# after it. Words after a number that make it some other kind of amount are in `amounts`; anything else after it ("to 5
# and", "3 now", "cpu limit 2 for app") leaves it a bare number.
_AMOUNT = re.compile(rf"(?i)(?<![A-Za-z0-9_.-])({amounts.NUMBER})\s*([a-zA-Z]*)")


def _states(quote: str, value, resource: str | None) -> bool:
    """Whether some amount written in `quote` is `value`: a replica count as the same integer, a
    CPU/memory value as the same quantity however it is written ("2Gi", "2 GiB", "0.5 cores" for 500m). The
    value a change starts from ("from 5 to 3", "1Gi -> 2Gi") does not count, nor a number that is part of a
    name ("checkout-3"), nor an amount of something else ("2 replicas" is not 2 CPUs, "2Gi" not 2 replicas)."""
    for m in _AMOUNT.finditer(quote):
        number, word = m.group(1), m.group(2).lower()
        if amounts.FROM_BEFORE.search(quote[: m.start()]) or amounts.TO_AFTER.search(quote[m.end(1) :]):
            continue
        number = f"{float(amounts.number_of(number)):g}" if number.lower() in amounts.NUMBER_WORDS else number
        size = amounts.byte_unit(word) if word else None
        is_unit = size is not None or word in amounts.MILLICPU_WORDS or word in amounts.CPU_WORDS
        if resource is None:
            if is_unit or word in amounts.TIME_WORDS:
                continue  # "2Gi", "2 cores", "10 minutes" are not counts
            try:
                if float(number) == float(value):
                    return True
            except (TypeError, ValueError):
                return False
            continue
        if word in amounts.COUNT_WORDS or word in amounts.TIME_WORDS:
            continue
        if resource == "cpu" and word in amounts.MILLICPU_WORDS:
            spellings = [number + "m"]
        elif resource == "cpu" and (word in amounts.CPU_WORDS or not is_unit):
            spellings = [number]  # "2 cores", "2", "cpu limit 2 for app"
        elif not is_unit:
            continue  # memory needs a unit
        else:
            spellings = [number + (size or word)]
        for spelling in spellings:
            spelled = _k8s_case(spelling, resource)
            if spelled is None:
                continue
            try:
                if quantities.to_units(resource, spelled) == quantities.to_units(resource, value):
                    return True
            except (ValueError, TypeError):
                continue
    return False


def _k8s_case(spelling: str, resource: str) -> str | None:
    """A unit as people write it, as Kubernetes spells it (its suffixes are case-sensitive): `2gi` -> `2Gi`,
    `2g`/`2gb` -> `2G`, `1500kb` -> `1500k`; `500m` is millicores for CPU and megabytes for memory ("512M",
    "512MB": nobody asks for millibytes). None for an exponent-like `e` ("1e3" is not 1 exabyte)."""
    match = re.fullmatch(r"(\d+(?:\.\d+)?)([a-z]*)", spelling)
    if not match:
        return spelling
    number, unit = match.groups()
    if unit.startswith("e"):
        return None
    if unit == "":
        return number
    if unit == "m":
        return number + ("m" if resource == "cpu" else "M")
    if unit == "k":
        return number + "k"
    if unit.endswith("i"):
        return number + unit[0].upper() + "i"
    return number + unit.upper()


def quote_in_prompt(quote: str | None, prompt: str, value=None, resource: str | None = None) -> bool:
    """The model must back every number it extracted with a verbatim quote
    from the request: the quote must appear in it, and must state the very
    value extracted (`resource` None for a replica count, else `cpu` or
    `memory`), so "3 replicas" cannot back 2024 and "2Gi" cannot back 20Gi. An
    amount that may be relative ("by 2", "double") is read with `amounts.asked`."""
    if not quote or not amounts.HAS_NUMBER.search(quote):
        return False
    if _normalize(quote) not in _normalize(prompt):
        return False
    return value is None or _states(quote, value, resource)


# Between a field's label and its value: kubectl's "=" and ":", or a few words ("replicas 3", "port to 8080").
_LABEL_SEP = (
    r"(?:\s*[=:]\s*|\s+(?i:(?:is\s+set\s+to|is\s+set\s+as|set\s+to|set\s+as|should\s+be|equals?|equal\s+to|"
    r"with\s+(?:the\s+)?value|is|to|of|as|at|be)\s+)?)"
)


def labelled(prompt: str | None, labels, value, number_first: bool = False) -> bool:
    """Whether the request writes `value` beside one of `labels`, the field it lands on: `label=value` (kubectl's
    flags, key=value pairs), `label: value`, `label value`, `label is/to value`; with `number_first` also `value
    label` ("3 replicas"). A value written only beside another field does not count, so values a model swapped
    between fields are refused. Labels match without case and may follow "--" ("--replicas"), not another word
    ("db-password" is not "password"); the value must be written as it is, the label and the value each as they are or
    in one pair of quotes (`greeting="hello world"`, `'mode': 'fast'`)."""
    text, v = prompt or "", re.escape(str(value).strip()) if value is not None else ""
    if value is not None and not v:
        # An empty value is written as "key=" or "key=''" (kubectl label tier=, set env FOO=).
        return any(re.search(rf"(?<![\w.])(?<!\w-)(?i:{re.escape(str(label).strip())})=(?:\"\"|'')?(?=\s|$|[,;])", text) for label in labels)
    if not v:
        return False
    for label in labels:
        lab = re.escape(str(label).strip())
        if re.search(rf"(?<![\w.])(?<!\w-)(?i:{lab})[\"'`]?{_LABEL_SEP}(?:{v}(?![\w/@%-]|\.\w)|(?P<quote>[\"'`]){v}(?P=quote))", text):
            return True
        if number_first and re.search(rf"(?<![\w.@-]){v}\s+(?i:{lab})(?![\w-])", text):
            return True
    return False


# The words that name an autoscaler's bounds and its CPU target in a quote, for `quote_binds`.
BOUND_WORDS = {
    "min": ("min", "minimum", "minreplicas", "minreplicacount", "at least", "floor", "lowest"),
    "max": ("max", "maximum", "maxreplicas", "maxreplicacount", "at most", "up to", "ceiling", "highest"),
    "cpu": ("cpu", "%", "percent", "utilization", "utilisation"),
}


def _names_any(quote: str, words) -> bool:
    return any(re.search(rf"(?i)(?<![a-z]){re.escape(w)}(?![a-z])", quote) for w in words)


def quote_binds(quote: str | None, own, other, other_same: bool = False) -> bool:
    """Whether the quote backing a value binds it to its own field and not another: it must not name only the other
    field ("memory limit to 1536Mi" for a request, "max to 3" for a minimum). Naming both is ambiguous unless the
    other field is set to the same value from it (`other_same`: "request and limit to 500m"). A quote naming neither
    leaves the field to the request's wording around it, as before."""
    text = quote or ""
    if not _names_any(text, other):
        return True
    return _names_any(text, own) and other_same


def mentions_autoscaler(prompt: str, own_names: list[str] | None = None) -> bool:
    """Does the request itself name an autoscaler? The target's own names are
    removed first: a Deployment called `web-hpa` or `queue-keda-worker` must
    not turn "let web-hpa go up to 10" into an explicit autoscaler request
    (found on the test cluster, 2026-10-13)."""
    text = prompt or ""
    for name in sorted({n for n in own_names or [] if n}, key=len, reverse=True):
        text = re.sub(re.escape(name), " ", text, flags=re.IGNORECASE)
    return bool(_AUTOSCALER_WORDS.search(text))


# Before "in-place": "no in-place resize", "not with an in-place resize"; and what says after it that it is not to be had.
_NO_SUCH_RESIZE = re.compile(r"(?i)\b(?:no|(?<!why )not|never|without|avoid|skip|rather\s+than|instead\s+of)\s+(?:(?:an?|the|any|do|doing|with|by|via|using|for)\s+){0,3}$")
_NOT_TO_BE_HAD = re.compile(
    r"(?i)(?:\s+(?:pod\s+)?(?:resiz\w+|chang\w+|updat\w+))?\s+(?:(?:is|are|does|do|will|can)\s+not|cannot|(?:is|are|does|do|wo|ca)n['’]t)\s+(?:be\s+)?"
    r"(?:supported|possible|available|allowed|enabled|wanted|needed|used|work|an\s+option)\b"
)
# Right before "in place": the request rules out the resize ("don't resize it in place") or the words themselves ("not
# in place", "rather than in place"). Ruling out something else does not count ("avoid a restart by resizing in place").
_NOT_IN_PLACE = re.compile(
    r"(?i)(?:\b(?:(?<!why )not|never|avoid|instead\s+of|rather\s+than|cannot|dont|\w*n['’]t(?!\s+(?:you|we)\b))\s+(?:(?:please|ever|to|be|try|want|do|doing|have|you|it)\s+){0,4}"
    r"(?:(?:resiz|chang|set|rais|updat|patch|modify|modifi|adjust|edit|increas|lower|reduc|decreas|appl)\w*\b(?:(?!\b(?:and|but|so|then|just|by|while|when)\b|\s-\s)[^.\n,;:—–]){0,60}"
    r"|(?:it\s+|this\s+|that\s+)?)|\b(?:no|without\s+an?|not\s+an)\s+|(?:不要|不用|别|不能|不)\s*)$"
)


def asks_in_place(prompt: str) -> bool:
    """Does the request itself ask for an in-place pod resize (not just name a pod, nor rule it out)?"""
    text = prompt or ""
    for m in _IN_PLACE_WORDS.finditer(text):
        if re.match(r"(?i)in\s+place$", m.group(0)) and re.match(r"(?i)\s+of\b", text[m.end() :]):
            continue  # "1Gi in place of 512Mi"
        before, named = text[: m.start()], re.match(r"(?i)in[\s-]?place", m.group(0))
        if named and (_NO_SUCH_RESIZE.search(before) or _NOT_TO_BE_HAD.match(text, m.end())):
            continue
        if not _NOT_IN_PLACE.search(before):
            return True
    return False


# Requests for a change that takes no value (restart, delete). The model picks the action; these decide
# whether the request's own words ask for it. A verb right after a negation ("without a restart", "不重启",
# "don't delete") does not count, and neither do the words health findings and questions use: "restarted 5
# times", "restart count", "restart failed", "重启了很多次", "一直在重启", "why does it restart?".

# One character of a sentence: a "." inside a name ("ip-10-1-2-3.ec2.internal") or a version does not end it.
_IN = r"(?:[^.?!\n]|\.(?=\S))"


def _forms(base: str, participle: str, gerund: str) -> str:
    """A change verb in the forms a request asks with: the verb itself ("restart"), and its participle or gerund only
    under words that ask for it ("needs to be restarted", "I want checkout restarted", "try restarting"). On their own
    those two describe what happened ("was restarted 5 times", "after restarting")."""
    name = r"(?:(?!(?:to\s+know|know|why|how|that|when|whether|what|which|and|but)\b)[\w./:-]+\s+){1,6}?"
    return (
        rf"(?:{base}"
        rf"|\b(?:needs?|has|have|ought|wants?)\s+to\s+be\s+(?:{participle})\b|\b(?:should|must)\s+be\s+(?:{participle})\b(?!\s+(?:automatically|by)\b)"
        rf"|\b(?:want|would\s+like|'d\s+like|please\s+(?:get|have))\s+{name}(?:to\s+be\s+)?(?:{participle})\b"
        rf"|\bneeds?\s+(?:{gerund})\b|\b(?:try|mind|how\s+about|go\s+ahead\s+with|proceed\s+with)\s+(?:{gerund})\b"
        rf"|\b(?:fix|resolve|recover|unblock)\b{_IN}{{0,40}}\bby\s+(?:{gerund})\b)"
    )


_RESTART_EN = (
    r"(?<![\w-])restart(?![\w-])(?!\s*(?:count|policy|loop|times?|errors?)\b)"
    # "the restart failed" reports one; "restart failed deployment checkout" asks for it.
    r"(?!\s*fail(?:ed|ing|ures?)?\b(?!\s+(?:(?!(?:for|on|in|with|because|after|and|but)\b)[\w-]+\s+)?(?:deployments?|statefulsets?|daemonsets?|pods?)\b))"
)
_RESTART_ZH = (
    r"重启(?!\s*了?\s*(?:\d+|很多|好多|多|好几|几|数|若干|[一二两三四五六七八九十百千]+)\s*[次回遍]"
    r"|\s*次数|\s*策略|\s*失败|\s*不了)"
)
_RESTART_FORMS = _forms(
    rf"{_RESTART_EN}|\b(?:bounce|recycle|reboot|redeploy)\b(?!-)|\broll\b(?=\s+(?:all\s+)?(?:the\s+)?(?:[\w-]+\s+)?pods\b)",
    "restarted|bounced|recycled|rebooted|redeployed", "restarting|bouncing|recycling|rebooting|redeploying",
)
_RESTART_WORDS = (re.compile(rf"(?i)(?P<verb>{_RESTART_FORMS}|{_RESTART_ZH})"),)
# "restart pod X" counts: a pod is restarted by deleting it so its controller recreates it (kubectl has no other way).
_POD_VERB_FORMS = _forms(
    rf"\b(?:delete|kill|remove|terminate|bounce|recycle|recreate|get\s+rid\s+of)\b|{_RESTART_EN}",
    "deleted|killed|removed|terminated|bounced|recycled|recreated|restarted", "deleting|killing|removing|terminating|bouncing|recycling|recreating|restarting",
)
_POD_VERB = rf"(?P<verb>{_POD_VERB_FORMS})"
_POD_VERB_ZH = rf"(?P<verb>删除|删掉|杀掉|干掉|{_RESTART_ZH})"
# A name shaped like a pod's ("checkout-7d9f5c6b8-x2k4q", "db-0", "agent-x7k2p"), right after the verb: the word "pod"
# need not stand beside it. Which pod it is, and that the request writes its whole name, is checked against the cluster.
_POD_NAME = r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?-(?:\d+|[bcdfghjklmnpqrstvwxz2456789]{5})(?![\w-])"
# What else a request may be about: "Pod X is stuck. Delete it." is about the pod when that is named first.
_OBJECT_WORD = re.compile(
    r"(?i)(?<![\w-])(?:(?P<pod>pods?)|deployments?|statefulsets?|daemonsets?|replicasets?|cron\s*jobs?|jobs?|config\s*maps?|secrets?|services?|ingress(?:es)?"
    r"|pvcs?|volumes?|nodes?|namespaces?|helmreleases?)(?![\w-])"
)
# One pattern per word order, so the check below looks at the words right before the verb itself
# ("pod x 不要删掉": the negation sits between the pod and the verb).
_DELETE_POD_WORDS = (
    re.compile(rf"(?i){_POD_VERB}{_IN}{{0,300}}?\bpods?\b"),
    re.compile(rf"(?i)\bpods?\b{_IN}{{0,300}}?{_POD_VERB}"),
    re.compile(rf"(?i){_POD_VERB}\s+(?:(?:the|this|that|stuck|old|failing|broken|crashing)\s+){{0,3}}{_POD_NAME}"),
    re.compile(rf"(?i){_POD_VERB_ZH}[^。\n]{{0,30}}pod"),
    re.compile(rf"(?i)pod[^。\n]{{0,30}}{_POD_VERB_ZH}"),
)
_DELETE_IT = (re.compile(r"(?i)(?P<verb>\b(?:delete|kill|remove|terminate|restart|bounce|recycle|recreate|get\s+rid\s+of))\s+(?:it|them|that\s+one)\b"),)
# Where the negation is of a state it is not of the verb after it: "checkout is not ready restart it" asks; "we are not ready
# to restart it" and "do not live restart it" do not. "Do not forget to restart it" asks too.
_NOT_SO = re.compile(
    r"(?i)\b(?:do\s+not|don['’]?t|never)\s+(?:forget|hesitate)\s+to\b|(?:\b(?:is|are|was|were|if)\s+not|\b(?:is|are|was|were)n['’]?t|['’](?:s|re)\s+not|\bno\s+longer)\s+(?:(?:yet|even|really|fully)\s+)?"
    r"(?:ready|healthy|up|running|working|responding|responsive|available|reachable|serving|live|alive|stable|ok|okay|fine|well|good|started)\b(?!\s+(?:to|for|with|about)\b)"
)
# A negation right before the verb, or an attempt reported: "we tried to upgrade it", "it failed to restart".
_NEGATION = re.compile(
    r"(?i)(\b(no|not|without|never|don'?t|do\s+not|avoid|didn'?t|did\s+not|can'?t|cannot|couldn'?t|won'?t|wasn'?t|doesn'?t|shouldn'?t|mustn'?t"
    r"|(?:tried|failed|attempted|unable|trying|had)\s+to)\b(?:(?!\b(?:so|hence|therefore)\b)[^.\n,;:]){0,12}|(不要|不用|不必|无需|不需要|[不无没别勿])\s*)$"
)
# "We are not yet ready to restart it", "it isn't ready for a restart", "it would be unsafe to": the negation is of what
# leads to the verb, so words may stand between, but no other subject or wish ("not healthy, I want to restart it").
_NO = r"(?:\b(?:no|not|never|nobody|no\s+one|cannot)|\b\w+n['’]t)"
_NOT_TO = re.compile(
    rf"(?i)(?:(?:{_NO}|\b(?:unsafe|unwise|risky|dangerous|premature|reluctant|hesitant|too\s+(?:early|soon|late|risky|dangerous)|bad\s+idea))"
    r"(?:\s+(?!(?:i|we|you|he|she|they|it|please|needs?|wants?|have|has|must|should|like|try|time|forget|hesitate|wait|afraid|only|just|if|because|to)\b)[\w-]+){0,5}?"
    rf"|{_NO}\s+(?:(?:longer|really|yet|actually|currently)\s+)*(?:need|want|have|like))\s+(?:to|for)\s+(?:(?:an?|the|any|another|do|go|be|just|simply)\s+){{0,3}}$"
)
_NEW_CLAUSE = re.compile(r"[.?!。？！\n,;:—–]|\b(?:so|hence|therefore|and|but|then)\b", re.IGNORECASE)
_NEAR, _FAR = 24, 120
# Right before the verb: it describes what happens or asks about it ("keeps", "does it", "一直在", "为什么").
# A question word counts only when no "and", "then" or comma stands between it and the verb: "check why it
# fails and restart checkout" still asks for a restart.
_REPORTED = re.compile(
    r"(?i)((?:\bwhy\b|\bhow\s+(?:often|many|come)\b)(?:(?!\band\b|\bthen\b|,).)*$"
    r"|\b(?:does|did)\s+(?:it|they|the\s+[\w-]+|[\w.-]+)\s*$"
    r"|(?:为什么|为何|怎么)(?:(?!然后|并且|再|和|，|,).)*$"
    r"|(?:一直|不停地?|不断地?|反复|频繁|持续|总是|老是|经常|正在|(?<!现)在|又|会)\s*$"
    # The verb as a noun naming when something happened: "it recovered after restart", "fails on every restart".
    r"|\b(?:after|since|during|following|despite|before|until|upon|on|each|every|per)\s*$)"
)
# The verb as a noun: "the restart of web failed", "its last restart", "after a restart" tell what happened; "go ahead
# with the restart", "do the rollback", "it needs a restart" ask for it.
_ADJECTIVES = r"(?:(?:rolling|rollout|full|clean|quick|graceful|manual|immediate|controlled|kubectl|simple)\s+){0,3}"
_DEFINITE = re.compile(rf"(?i)(?<![\w-])(?:the|its|this|that|last|previous|recent|earlier)\s+(?:(?:last|previous|recent|earlier|latest|first|next)\s+)?{_ADJECTIVES}$")
_INDEFINITE = re.compile(rf"(?i)(?<![\w-])(?:an?|another)\s+{_ADJECTIVES}$")
_ASKS_FOR_NOUN = re.compile(
    r"(?i)(?:(?<![\w-])(?:go\s+ahead\s+with|proceed\s+with|continue\s+with|needs?|want|would\s+like|please)"
    r"|(?:^|[,;:]\s*|\b(?:please|you|to|and|then|just|now|also|us|should)\s+)"
    r"(?:do|perform|carry\s+out|start|trigger|initiate|kick\s+off|run|execute|schedule|request|force|issue|make))\s+$"
)
_TELLS_OF_NOUN = re.compile(
    r"(?i)(?<![\w-])(?:after|since|during|before|until|despite|following|had|has|saw|see|seen|was|is|were|caus(?:e[ds]?|ing)|triggered|detected|experienced|"
    r"from|like|than|of|by|did)\s+$"
)
_SENTENCE_END = re.compile(r"[.?!。？！\n]")
_SENTENCE_STOP = re.compile(r"[.?!](?=\s|$)|[。？！\n]")
# A sentence that asks for information, not for a change: "should I restart it?", "what happens if I restart it?". "Can
# you restart it?" asks for the restart, and so does what follows the question itself ("is it stuck? then restart it").
_QUESTION = re.compile(
    r"(?i)^\W*(?:(?:so|and|but|also|ok(?:ay)?|hi|hey|hello|then)\b[,\s]+)*(?:what|why|how|when|which|who|where|should|shall|does|do|did|is|are|was|were|has|have|had|will|would|could|can|may)\b"
)
_POLITE = re.compile(
    r"(?i)(?:\b(?:can|could|would|will)\s+(?:you|we|someone|somebody|the\s+agent)\b|\bplease\b|\bis\s+it\s+possible\s+to\b|\bdo\s+you\s+mind\b|\bhow\s+about\b"
    r"|(?:,|\bthen|\bif\s+so|\bif\s+not)\s*$)"
)


def _negated(before: str) -> bool:
    """Whether the words right before a verb say not to do it."""
    near, clause = _SENTENCE_END.split(before[-_NEAR:])[-1], _NEW_CLAUSE.split(before[-_FAR:])[-1]
    return _NEGATION.search(_NOT_SO.sub(".", near)) is not None or _NOT_TO.search(_NOT_SO.sub(".", clause)) is not None


def _tells(prompt: str, at: int) -> bool:
    """Whether the verb at prompt[at:] stands in a question about the change, or as a noun about one that happened."""
    first = max(0, at - 400)
    start = max((m.end() for m in _SENTENCE_STOP.finditer(prompt, first, at)), default=first)
    stop = _SENTENCE_STOP.search(prompt, at, at + 400)
    before = prompt[start:at]
    if stop and stop.group(0) in "?？" and _QUESTION.search(prompt[start : stop.start()]) and not _POLITE.search(before):
        # "how about restarting it?": the asking words belong to the verb's own match.
        if not re.match(r"(?i)(?:how\s+about|mind)\b", prompt[at:]):
            return True
    noun = _DEFINITE.search(before)
    if noun:
        lead = before[: noun.start()]
        asked = _ASKS_FOR_NOUN.search(lead)
        return asked is None or _negated(lead[: asked.start()])
    noun = _INDEFINITE.search(before)
    return bool(noun and _TELLS_OF_NOUN.search(before[: noun.start()]))


def _asks(patterns, prompt: str, reported: bool = False) -> bool:
    """Whether one of `patterns` matches where the words right before its verb (named group `verb`, else the
    match) are not a negation, nor (with `reported`, for a change) a report of or a question about it, nor the verb part
    of a name."""
    text = prompt or ""
    for pattern in patterns:
        for m in pattern.finditer(text):
            at, end = m.span("verb") if "verb" in pattern.groupindex else m.span()
            if reported and _within_name(text, at, end):
                continue
            before = _SENTENCE_END.split(text[max(0, at - _NEAR) : at])[-1]
            if _negated(text[max(0, at - _FAR) : at]) or (reported and (_REPORTED.search(before) or _tells(text, at))):
                continue
            return True
    return False


# A verb that is part of a name: in an image ("registry.k8s.io/pause:3.9"), a path, or a hyphenated name
# ("pause-controller"). "re-deploy" and "scale-up" are still the verb.
_NAME_BEFORE = re.compile(r"(?i)(?:[\w@/.:]/|@|_|(?<![\w-])(?!re-$)\w[\w./-]*-)$")
_NAME_AFTER = re.compile(r"(?i)-(?!(?:up|down|out|in|back|on|off)(?![\w-]))[a-z0-9]|:v?\d|:latest\b|@sha256:|/[\w.-]+[:/]")


def _within_name(text: str, at: int, end: int) -> bool:
    """Whether the verb at `text[at:end]` is part of the name of something rather than a word of the request."""
    return text[at : at + 1].isascii() and bool(_NAME_BEFORE.search(text[max(0, at - 64) : at]) or _NAME_AFTER.match(text, end))


_KUBECTL_TOP = re.compile(r"(?i)\bkubectl\s+top\b")
_TOP_WORDS = (
    re.compile(r"(?i)(?P<verb>\bkubectl\s+top\b|\btop\s+(?:\d+\s+)?(?:pods?|nodes?|containers?)\b)"),
    # "which nodes are using the most memory": a node's usage is the node's own figure, not a sum of a capped
    # container table.
    re.compile(
        r"(?i)(?P<verb>\bnodes?\b)(?=[^.?!\n]{0,40}\b(?:most|highest|heaviest|least|lowest)\s+(?:memory|cpu|ram)\b)"
        r"|(?P<v2>\b(?:busiest|heaviest)\s+nodes?\b)"
    ),
)


# "explain the field spec.replicas of a Deployment", "kubectl explain pod.spec", "what is the schema of HelmRelease":
# the schema this cluster's API server serves (its versions and custom resources), not the model's memory of it.
_EXPLAIN_WORDS = (
    re.compile(r"(?i)(?P<verb>\bkubectl\s+explain\b)"),
    re.compile(r"(?i)(?P<verb>\bexplain\b)(?=[^.?!\n]{0,40}(?:\bfields?\b|\bschema\b|\b[a-z]+\.[a-z][\w.]*\b))"),
    re.compile(r"(?i)(?P<verb>\b(?:schema|fields)\s+(?:of|for)\b)(?=[^.?!\n]{0,40}\b(?:kind|resource|crd|[A-Z][a-z]+[A-Z]?\w*)\b)"),
)


def asks_explain(prompt: str) -> bool:
    """Does the request ask for a kind's or a field's schema (kubectl's explain)?"""
    return _asks(_EXPLAIN_WORDS, prompt)


# "show the rollout status of deployment X", "kubectl rollout status deploy/X", "has the rollout of X finished": kubectl's
# rollout status (a bounded wait for the rollout), which a get or a describe of the object only approximates.
_ROLLOUT_STATUS_WORDS = (
    re.compile(
        r"(?i)(?P<verb>\brollout[\s_-]+status\b|\bstatus\s+of\s+(?:the\s+|its\s+)?rollout\b"
        r"|\b(?:has|is)\s+(?:the\s+|its\s+)?rollout\b(?=[^.?!\n]{0,40}\b(?:finished|complete|completed|done|progressing|stuck)\b))"
    ),
)


def asks_rollout_status(prompt: str) -> bool:
    """Does the request ask for kubectl's rollout status of a workload?"""
    return _asks(_ROLLOUT_STATUS_WORDS, prompt)


# What a ranking is by: "by restarts", "in terms of memory", "with the most restarts", "that restarted the most".
_RANKED_BY = re.compile(
    r"\b(?:by|in\s+terms\s+of|according\s+to|(?<!at\s)most(?!\s+of\b)|highest|heaviest|largest|biggest|least|lowest|fewest|longest)\s+(?:the\s+)?(?:most\s+|highest\s+)?"
    r"(?P<by>[a-z](?:(?!\b(?:and|or|in|with|on|for|from|per|then|that|which|not|vs|versus|against|compared|rather|instead)\b)[\w%\s-])*)"
    r"|\b(?P<did>(?:restart|crash|fail)\w*)\s+(?:the\s+)?most\b"
)
# "by container", "by namespace": how usage is split up, not what it is ranked by.
_SPLIT_BY = re.compile(r"(?:containers?|namespaces?|nodes?|pods?|workloads?|deployments?|default)\b")
_USAGE = re.compile(r"\b(?:cpu|cores?|mem|memory|ram|rss|working\s+set|usage|use|used|utili[sz]ation|consumption|load|resources?|millicores)\b")
_NOT_TOPS_USAGE = re.compile(r"\b(?:limits?|requests?|requested|allocatable|capacity|disk|storage|network)\b")


def _ranked_by_usage(prompt: str) -> bool:
    """Whether the request ranks by CPU or memory use, the only figures a `top` read has. True when it names nothing to rank
    by."""
    named = [by for m in _RANKED_BY.finditer(prompt) if not _SPLIT_BY.match(by := m.group("by") or m.group("did"))]
    return not named or any(_USAGE.search(by) and not _NOT_TOPS_USAGE.search(by) for by in named)


def asks_top(prompt: str) -> bool:
    """Does the request ask for kubectl's top (the pods or nodes that use the most CPU or memory, from metrics)?"""
    text = table_filters.numbers_in_digits(prompt)
    # Not `reported`: "show the top pods" is a request, though "the" stands before "top".
    return _asks(_TOP_WORDS, text) and (_KUBECTL_TOP.search(text) is not None or _ranked_by_usage(text))


def asks_top_nodes(prompt: str) -> bool:
    """Is what a top request ranks the nodes?"""
    text = table_filters.numbers_in_digits(prompt)
    return re.search(r"\btop\s+(?:\d+\s+)?no(?:des?)?\b", text) is not None or (_asks(_TOP_WORDS[1:], text) and not re.search(r"\b(?:pods?|containers?)\b", text))


def asks_ranked_table(prompt: str) -> bool:
    """Does the request rank pods, nodes or containers by something a `top` read does not have ("the top 5 pods by
    restarts")? A table has those columns."""
    text = table_filters.numbers_in_digits(prompt)
    return _asks(_TOP_WORDS, text) and not _KUBECTL_TOP.search(text) and not _ranked_by_usage(text)


def asks_restart(prompt: str) -> bool:
    """Does the request itself ask for a (rolling) restart?"""
    return _asks(_RESTART_WORDS, prompt, reported=True)


def asks_delete_pod(prompt: str) -> bool:
    """Does the request itself ask for a pod to be deleted?"""
    if _asks(_DELETE_POD_WORDS, prompt, reported=True):
        return True
    # "Pod X is stuck in CrashLoopBackOff. Please delete it.": the pod is what the request names first.
    first = _OBJECT_WORD.search(prompt or "")
    return bool(first and first.group("pod")) and _asks(_DELETE_IT, prompt[first.end() :], reported=True)


# A disk (PVC) size change: the request names a disk and asks for it to be larger (or smaller, which is refused).
_DISK_WORDS = re.compile(r"(?i)(\b(?:pvcs?|persistentvolumeclaims?|persistent\s+volume\s+claims?|disks?|volumes?|storage)\b|磁盘|硬盘|存储|卷)")
_SIZE_CHANGE_WORDS = re.compile(
    r"(?i)(\b(?:expand|grow|resize|increase|enlarge|extend|raise|bigger|larger|add|shrink|reduce|decrease|smaller)\b"
    r"|扩容|扩大|扩到|扩展|增大|加大|调大|增加|加|缩小|缩容|减小|调小)"
)


# A size next to a word that asks for that much ("give pvc X 10Gi more", "another 10Gi", "set it to 20Gi"), or a factor.
_SIZE = rf"{amounts.NUMBER}\s*(?:(?:more|extra|additional)\s+)?(?:[kmgtp]i?b?|(?:kilo|mega|giga|tera|mebi|gibi|tebi)bytes?|gigs?|megs?)(?![\w-])"
_SIZE_ASKED_WORDS = (
    re.compile(
        rf"(?i)(?P<verb>\b(?:needs?|give|set|change|bump|bring|make|take|upgrade|scale)\b(?={_IN}{{0,120}}(?<![\w.-]){_SIZE})"
        rf"|\b(?:another|additional|extra)\s+{_SIZE}|\b(?:double|triple|quadruple|halve)\b(?!\s*-?\s*check))"
    ),
)


# Words of a request about something else that also says disk/volume/storage: container resources, replicas,
# a node's disk pressure, ephemeral storage.
_NOT_A_DISK_SIZE = re.compile(
    r"(?i)(\b(?:cpu|memory|mem|replicas?|ephemeral[-\s]?storage|disk\s*pressure|diskpressure|limits?)\b|内存|副本)"
)


def names_disk(prompt: str) -> bool:
    """Does the request talk about a disk (PVC, volume, storage)?"""
    text = _NOT_A_DISK_SIZE.sub(" ", prompt or "")
    return bool(_DISK_WORDS.search(text))


def asks_disk_size_change(prompt: str, names: list[str] | None = None) -> bool:
    """Does the request itself ask for a disk's size to change, and nothing about CPU, memory or replicas?
    `names` (the PVC and workload names the request is about) are left out first: a PVC called
    `redis-data-redis-replicas-0` is not a request about replicas."""
    text = prompt or ""
    for name in sorted({n for n in names or [] if n}, key=len, reverse=True):
        text = re.sub(rf"(?i)(?<![\w-]){re.escape(name)}(?![\w-])", " ", text)
    if not names_disk(text) or _NOT_A_DISK_SIZE.search(text):
        return False
    return _asks((_SIZE_CHANGE_WORDS,), text) or _asks(_SIZE_ASKED_WORDS, text, reported=True)


# A storage size as people write it: 20Gi, 20 GiB, 500G, 1.5TB, "20 gigabytes", "10 more Gi". Units are required, so a PVC
# name's ordinal ("data-loki-0") or a count is never read as a size, and a size inside a name ("pg-50g") is not one either.
_STORAGE_SIZE = re.compile(
    r"(?i)(?<![\w.-])(?P<number>\d{1,18}(?:\.\d{1,18})?)(?P<inside>\s*(?:(?:more|extra|additional)\s+)?)"
    r"(?P<unit>kib|mib|gib|tib|pib|ki|mi|gi|ti|pi|kb|mb|gb|tb|pb|(?:kilo|mega|giga|tera|mebi|gibi|tebi)bytes?|gigs?|megs?|k|m|g|t|p)(?![\w])"
)
_STORAGE_UNIT = {"ki": "Ki", "mi": "Mi", "gi": "Gi", "ti": "Ti", "pi": "Pi", "k": "k", "m": "M", "g": "G", "t": "T", "p": "P"}
# Words right before a size that make it the size to reach.
_TARGET = re.compile(r"(?i)(\bto|\binto|到|至|为|成)\s*$")


def requested_storage(prompt: str, current: int | None = None) -> tuple[dict | None, str | None]:
    """`({"value": "20Gi", "quote": "20 GiB", "relative": False, "up": None, "factor": None}, None)`: the one size the
    request names, as a Kubernetes quantity (`G` is 10^9, `Gi` 2^30, as Kubernetes reads them), or `(None, why not)`.
    `relative` is True for a change from the size now: an amount to add ("add 10Gi", "another 10Gi", "10Gi more", "加
    10Gi", "by 10Gi") or, with `up` False, to take away, or a `factor` ("double", "by 50%") with no `value`. The caller works
    out the size to reach from the current capacity and shows the sum. Several sizes need exactly one that is the target
    or the amount, and the rest said as the size now ("from 10Gi to 20Gi", "it has 10Gi and needs 10Gi more"); a size to
    reach and an amount to add together are refused. `current`: the size now in bytes; that size written beside the one
    asked for ("pvc data (10Gi) is full, expand it to 20Gi") is not a second request."""
    text = prompt or ""
    sizes = []
    for m in _STORAGE_SIZE.finditer(text):
        before, after = text[: m.start()], text[m.end() :]
        how, up = amounts.meaning(text, m.start(), m.end("number"), m.end(), m.start("unit"))
        sizes.append(
            {
                "value": f"{m.group('number')}{_STORAGE_UNIT[amounts.byte_unit(m.group('unit'))]}",
                "quote": m.group(0),
                "relative": how == "step",
                "up": up is not False if how == "step" else None,
                "factor": None,
                "target": how != "step" and bool(_TARGET.search(before[-12:])),
                "now": how == "from" or bool(amounts.NOW_BEFORE.search(before[-24:]) or amounts.NOW_AFTER.match(after)),
                "unclear": how == "unclear",
            }
        )
    factors = [a for a in amounts.read(text) if a.how == "factor"]
    if factors and not any(s["target"] or s["relative"] for s in sizes):
        if len(factors) > 1:
            return None, "The request names several changes of size (" + ", ".join(a.words for a in factors) + "); name only the size the disk should have."
        sizes = [s for s in sizes if not s["now"]]
        if not sizes:
            return {"value": None, "quote": factors[0].words, "relative": True, "up": factors[0].number > 1, "factor": factors[0].number}, None
        return None, f"The request names both a size ({sizes[0]['quote']}) and a change from the size now ({factors[0].words}); name only the size the disk should have."
    if not sizes:
        return None, "The request names no size with a unit (for example 20Gi)."
    relative = [s for s in sizes if s["relative"]]
    targets = [s for s in sizes if s["target"]]
    if relative and targets:
        return None, (
            f"The request names both a size to reach ({targets[0]['quote']}) and an amount to add ({relative[0]['quote']}); "
            "name only one."
        )
    chosen = relative or targets or (sizes if len(sizes) == 1 else [])
    if len(chosen) == 1 and all(s["now"] or quantities.memory_bytes(s["value"]) == current for s in sizes if s is not chosen[0]):
        if chosen[0]["unclear"]:
            return None, (
                f"\"{chosen[0]['quote']}\" can be read as the size to reach or as an amount to add; say \"to {chosen[0]['quote']}\" "
                f"or \"by {chosen[0]['quote']}\"."
            )
        return {k: chosen[0][k] for k in ("value", "quote", "relative", "up", "factor")}, None
    return None, "The request names several sizes (" + ", ".join(s["quote"] for s in sizes) + "); name only the size the disk should have."


def high_replica_threshold(options: dict) -> int:
    raw = (options or {}).get("high_replica_threshold")
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_HIGH_REPLICA_THRESHOLD
    return value if value > 0 else DEFAULT_HIGH_REPLICA_THRESHOLD


def headroom_ratio(options: dict) -> float:
    raw = (options or {}).get("node_headroom_ratio")
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return 0.2
    return value if 0 <= value < 0.9 else 0.2


# A request about a container's startup probe, or about how long it may take to start.
_STARTUP_WORDS = re.compile(
    r"(?i)(startup\s*-?\s*probe|startupprobe|启动探针|启动探测"
    r"|\b(?:time|long(?:er)?|seconds?|minutes?|mins?|hours?)\b[^.\n]{0,40}\bto\s+(?:start|boot|come\s+up)"
    r"|\bstart(?:ing)?\s*-?\s*up\s+(?:time|timeout|takes|needs|for)\b"
    r"|启动(?:时间|超时|需要|要|慢|太慢)|(?:分钟|秒|小时)[^。\n]{0,10}启动)"
)
_DURATION = re.compile(r"(?i)(\d+(?:\.\d+)?)\s*(hours?|hrs?|h|小时|minutes?|mins?|m|分钟|分|seconds?|secs?|s|秒)(?![a-z])")
_SECONDS = {"h": 3600, "m": 60, "s": 1, "小": 3600, "分": 60, "秒": 1}


def asks_startup_change(prompt: str) -> bool:
    """Does the request itself ask about a startup probe, or about how long a container may take to start?"""
    return bool(_STARTUP_WORDS.search(prompt or ""))


def stated_duration(quote: str | None, prompt: str) -> int | None:
    """Seconds stated by `quote` ("10 minutes", "600s", "1.5 hours", "10分钟"), when the quote is verbatim in the
    request and states one duration with a unit, perhaps restated in another unit ("2 minutes (120 seconds)", as the
    ARI chat's coordinator writes it, found 2026-11-27); else None. Two different durations, or a bare number, are
    not one."""
    if not quote or _normalize(quote) not in _normalize(prompt):
        return None
    stated = {float(number) * _SECONDS[unit[0].lower()] for number, unit in _DURATION.findall(quote)}
    if len(stated) != 1:
        return None
    seconds = stated.pop()
    return int(seconds) if seconds >= 1 and seconds == int(seconds) else None


# Words right before a duration's number that make it an amount to add to the time a container has now ("add 5
# minutes", "another 5 minutes", "by 5 minutes", "再加 10 分钟"), or "more" right after the number ("10 more minutes",
# "10 minutes more"). "add a 10 minute startup probe" or "more time to start: 10 minutes" state the time itself.
_ADDED_BEFORE = re.compile(r"(?i)(?:\b(?:add(?:ing)?|additional|another|extra|by)|再加|再给|多给|多加|加|再)\s*$")
_ADDED_MORE = re.compile(r"(?i)\d\s*more\b")
_MORE_AFTER = re.compile(r"(?i)^\s*more\b")


def duration_is_added(quote: str | None, prompt: str) -> bool:
    """Whether the request states the time as an amount to add rather than the time the container may take."""
    if not quote:
        return False
    if _ADDED_MORE.search(quote):
        return True
    text = (prompt or "").casefold()
    at = text.find(quote.casefold())
    if at < 0:
        return False
    return bool(_ADDED_BEFORE.search(text[max(0, at - 16) : at]) or _MORE_AFTER.search(text[at + len(quote) :]))


_TIER_ORDER = ["low", "medium", "high", "critical"]


def raise_tier(current: str, at_least: str) -> str:
    return max(current, at_least, key=_TIER_ORDER.index)


# ---------------------------------------------------------------- typed action gates
#
# The gates of rollout_undo, set_image, rollout_pause/rollout_resume, the CronJob suspend/resume/run-now and
# cordon/uncordon/drain. They decide whether the request's own words ask for the
# change; what is allowed is the caller's guardrail. Chinese verbs are not counted where they describe a state
# rather than ask for a change: "被暂停" / "已暂停" / "暂停了" (it is paused), "恢复了" / "恢复正常" (it recovered).
_ZH_STATE_BEFORE = r"(?<![被已在])"
_ZH_STATE_AFTER = r"(?!了|中|着|的|状态|正常)"

# "Roll X back" with the name between the words; "roll out the fix and report back" is not it.
_ROLLBACK_WORDS = (
    re.compile(
        r"(?i)(?P<verb>"
        + _forms(r"\broll[\s-]?back\b", r"rolled[\s-]?back|reverted|undone", r"rolling[\s-]?back|reverting")
        + rf"|\broll(?:ing)?\b(?!\s*(?:out|-))(?=(?:(?!\b(?:and|then)\b|[,;]){_IN}){{0,160}}\sback\b)"
        rf"|\bundo\b(?={_IN}{{0,30}}\b(?:rollout|deploy\w*|release|change))"
        rf"|\brevert\b(?={_IN}{{0,160}}\b(?:previous|prior|last|earlier|old\w*|revision|version)\b)"
        rf"|\brevert\b(?=\s+(?!(?:it|this|that|them)\b)(?:(?:the|deployment)\s+){{0,2}}[\w./-]+\s*(?:$|[.,!]|\bdeployment\b|\bin\b))"
        rf"|\b(?:go|move|switch|put|bring|return|restore)\b(?={_IN}{{0,160}}\b(?:previous|prior|last|earlier|old)\s+(?:(?:working|good|stable)\s+)?(?:revision|version|release|rollout)\b)"
        rf"|\b(?:go|move|put|bring)\b(?={_IN}{{0,160}}\bback\s+(?:by\s+)?{amounts.NUMBER}\s+(?:revision|version|release)s?\b)"
        r"|回滚|回退)"
    ),
)
# An image reference with a tag or a digest ("registry.example/checkout:1.4", "nginx@sha256:...").
_IMAGE_REF = r"[\w.-]+(?:(?::\d+)?/[\w.-]+)*(?::[A-Za-z0-9_][\w.-]*|@sha256:[0-9a-f]+)"
_IMAGE_VERBS = r"set|change|replace|update|switch|move|pin|deploy|roll\s*out|point|upgrade|downgrade|bump"
# A change verb followed, in the same sentence, by the word image/tag/version, or by "to <reference>" (a word with a
# digit, ":" or "@") for the verbs that name a version change; a verb that can change anything ("set", "change") needs a
# whole reference there. Not a bare "upgrade" ("pods fail to pull x:1.3 after the upgrade") and not "the pods use image
# x:1.2": "use" counts where it opens the request.
_IMAGE_FORMS = _forms(rf"\b(?:{_IMAGE_VERBS})\b", "set|changed|updated|switched|upgraded|downgraded|bumped|pinned", "updating|upgrading|downgrading|changing|bumping")
_VERSION_FORMS = _forms(r"\b(?:upgrade|downgrade|bump|update|switch|move|roll\s*out|deploy)\b", "upgraded|downgraded|bumped|updated", "upgrading|downgrading|updating")
_SET_IMAGE_WORDS = (
    re.compile(
        rf"(?i)(?P<verb>{_IMAGE_FORMS})"
        rf"(?={_IN}{{0,160}}\b(?:image|tag|version)\b)"
    ),
    re.compile(
        rf"(?i)(?P<verb>{_VERSION_FORMS})"
        rf"(?={_IN}{{0,160}}\bto\s+[\w./@-]*[\d:@][\w./:@-]*)"
    ),
    re.compile(rf"(?i)(?P<verb>\b(?:set|change|point|pin)\b)(?={_IN}{{0,160}}\bto\s+{_IMAGE_REF}(?![\w:/]))"),
    re.compile(r"(?i)(?P<verb>\b(?:deploy|roll\s*out)\b)(?=\s+(?:(?:the|version|release)\s+)?v?\d[\w.-]*\s+(?:of|to|for|on)\b)"),
    re.compile(rf"(?i)(?:^|[.;,!?]\s+|\b(?:please|to|and|then)\s+)(?P<verb>use|run)\b(?={_IN}{{0,80}}(?:\bimage\b|\s{_IMAGE_REF}(?![\w:/])))"),
    re.compile(rf"(?i)\b(?:image|tag)\b{_IN}{{0,120}}?(?P<verb>{_IMAGE_FORMS})(?=\s+(?:back\s+)?to\s)"),
    re.compile(rf"(?:镜像|版本|tag|标签)[^。\n]{{0,20}}?{_ZH_STATE_BEFORE}(?P<verb>改|换|设|升级|降级|更新|切){_ZH_STATE_AFTER}"),
    re.compile(rf"{_ZH_STATE_BEFORE}(?P<verb>改|换|设|升级|降级|更新|切){_ZH_STATE_AFTER}(?=[^。\n]{{0,20}}(?:镜像|版本|tag|标签))"),
)
_PAUSE_FORMS = _forms(r"\bpause\b", "paused|halted|frozen", "pausing|halting")
_PAUSE_ROLLOUT_WORDS = (
    re.compile(
        rf"(?i)(?P<verb>{_PAUSE_FORMS}|\bfreeze\b(?={_IN}{{0,60}}\b(?:rollouts?|deploy\w*)\b)"
        rf"|\b(?:hold|halt|stop)\b(?={_IN}{{0,30}}\b(?:rollouts?|rolling\s+out)\b)"
        rf"|{_ZH_STATE_BEFORE}(?:暂停|冻结){_ZH_STATE_AFTER})"
    ),
)
_RESUME_FORMS = _forms(r"\bresume\b|\bun-?pause\b|\bunfreeze\b", "resumed|unpaused", "resuming|unpausing")
_RESUME_ROLLOUT_WORDS = (
    re.compile(
        rf"(?i)(?P<verb>{_RESUME_FORMS}|\bcontinue\b(?={_IN}{{0,60}}\b(?:rollouts?|rolling\s+out)\b)"
        rf"|取消暂停|解除暂停|{_ZH_STATE_BEFORE}恢复{_ZH_STATE_AFTER}|继续(?:发布|滚动|部署|rollout))"
    ),
)
_CRONJOB = r"cron\s*-?\s*jobs?"
_SUSPEND_FORMS = _forms(r"\bsuspend\b|\bpause\b|\bdisable\b|\bdeactivate\b", r"suspended|paused|disabled|stopped|turned\s+off", "suspending|pausing|disabling|stopping")
_SUSPEND_CRONJOB_WORDS = (
    re.compile(
        rf"(?i)(?P<verb>{_SUSPEND_FORMS}"
        # Stopping the runs already going is another change (their Jobs), not a suspend.
        rf"|\bstop\b(?!\s+(?:the\s+)?(?:current|running|active)\b)(?={_IN}{{0,80}}(?:\bschedul\w*|\brunning\b|\bruns?\b|\bit\b|\b{_CRONJOB}(?![\w-])))"
        rf"|\b(?:turn|switch)\b(?={_IN}{{0,80}}\boff\b)|\bput\b(?={_IN}{{0,80}}\bon\s+hold\b)"
        rf"|{_ZH_STATE_BEFORE}(?:暂停|挂起|停用|禁用|停掉){_ZH_STATE_AFTER})"
    ),
)
_REENABLE_FORMS = _forms(r"\bresume\b|\bun-?suspend\b|\bun-?pause\b|\bre-?enable\b|\benable\b|\bre-?activate\b", r"resumed|unsuspended|unpaused|(?:re-?)?enabled|turned\s+(?:back\s+)?on", "resuming|unsuspending|(?:re-?)?enabling")
_RESUME_CRONJOB_WORDS = (
    re.compile(
        rf"(?i)(?P<verb>{_REENABLE_FORMS}"
        rf"|\b(?:turn|switch)\b(?={_IN}{{0,80}}\b(?:back\s+)?on\b(?!\s+hold\b))|\bstart\b(?={_IN}{{0,80}}\b(?:schedul\w*|running|{_CRONJOB})\b{_IN}{{0,30}}\bagain\b)"
        rf"|取消暂停|解除暂停|{_ZH_STATE_BEFORE}(?:恢复|启用|重新启用){_ZH_STATE_AFTER})"
    ),
)
# Running a CronJob now (a Job from its jobTemplate, like kubectl create job --from=cronjob/...). "run" and its like
# count only where they are the verb asked for (the start of the request or a clause, or after please / can you / to /
# and / then) and the sentence says when ("now", "once", "manually", ...): "its last run failed now" is not a request,
# and "run the report cronjob every hour" asks for another schedule.
_TRIGGER_FORMS = _forms(r"\btrigger\b|\bkick\s*off\b", r"triggered|kicked\s+off", r"triggering|kicking\s+off")
_TRIGGER_CRONJOB_WORDS = (
    re.compile(
        rf"(?i)(?P<verb>{_TRIGGER_FORMS}|\bcreate\s+(?:a\s+)?(?:manual\s+)?job\s+from\b|--from=cronjob/)"
    ),
    re.compile(
        r"(?i)(?:^|[.;,!?]\s*|\b(?:please|can\s+you|could\s+you|to|and|then)\s+)(?P<verb>(?:re-?)?run|start|execute|launch|fire(?:\s+off)?)\b"
        rf"(?={_IN}{{0,160}}\b(?:now|immediately|right\s+away|once|manually|again|outside\s+(?:its|the)\s+schedule)\b)(?!{_IN}{{0,160}}\bevery\b)"
    ),
    # Without saying when: "run the report cronjob", but not with a schedule ("run cronjob report at 3am, daily").
    re.compile(
        rf"(?i)(?:^|[.;,!?]\s*|\b(?:please|can\s+you|could\s+you|to|and|then)\s+)(?P<verb>(?:re-?)?run|start|execute|launch)\b"
        rf"(?=\s+(?:the\s+)?(?:[\w./-]+\s+)?{_CRONJOB}(?![\w-])|{_IN}{{0,40}}\b(?:manual|one-off|extra|single)\s+run\b)"
        rf"(?!{_IN}{{0,160}}\b(?:every|hourly|daily|nightly|weekly|monthly|at\s+\d|schedule|minutes?|hours?)(?![\w-]))"
    ),
    re.compile(r"(?P<verb>立即执行|立刻执行|马上执行|手动执行|手动触发|触发|立即运行|手动运行|跑一次|执行一次)"),
)
# Nodes. "uncordon" is not "cordon" (no word boundary inside it); "unschedulable" is not "schedulable". The reach is
# wide because a node's name is long ("ip-10-1-2-3.us-west-2.compute.internal").
_NEW_PODS = r"(?:(?:any|all|new|more|other)\s+){0,2}(?:pods?|workloads?|anything(?:\s+new)?)"
_CORDON_FORMS = _forms(r"\bcordon\b", r"cordoned|marked\s+(?:as\s+)?unschedulable", "cordoning")
_CORDON_WORDS = (
    re.compile(
        rf"(?i)(?P<verb>{_CORDON_FORMS}|\b(?:mark|make|set)\b(?={_IN}{{0,120}}\bunschedulable\b)"
        rf"|\b(?:stop|disable|prevent|block|turn\s+off)\b(?={_IN}{{0,60}}\bschedul(?:ing|ed)\b{_IN}{{0,40}}\b(?:on(?:to)?|for)\b)"
        rf"|\b(?:don'?t|do\s+not)\s+(?:schedule|place|put)\s+{_NEW_PODS}\s+(?:on(?:to)?|there)\b|\bkeep\s+{_NEW_PODS}\s+(?:off|away\s+from)\b"
        rf"|{_ZH_STATE_BEFORE}(?:封锁|禁止调度|停止调度){_ZH_STATE_AFTER})"
    ),
)
_UNCORDON_FORMS = _forms(r"\bun-?cordon\b", r"uncordoned|marked\s+(?:as\s+)?schedulable", "uncordoning")
_UNCORDON_WORDS = (
    re.compile(
        rf"(?i)(?P<verb>{_UNCORDON_FORMS}|\b(?:mark|make|set)\b(?={_IN}{{0,120}}(?<!un)\bschedulable\b)"
        rf"|\b(?:allow|enable|re-?enable|resume|turn\s+on)\b(?={_IN}{{0,60}}\bschedul(?:ing|ed)\b)"
        rf"|\b(?:put|bring|return)\b(?={_IN}{{0,120}}\b(?:in|into|to)\s+(?:service|rotation)\b)"
        rf"|解除封锁|取消封锁|{_ZH_STATE_BEFORE}(?:恢复调度|允许调度){_ZH_STATE_AFTER})"
    ),
)
_DRAIN_FORMS = _forms(r"\bdrain\b|\bevacuate\b", "drained|evacuated", "draining|evacuating")
_DRAIN_WORDS = (
    re.compile(
        rf"(?i)(?P<verb>{_DRAIN_FORMS}|\bevict\b(?={_IN}{{0,30}}\b(?:all|every)\b{_IN}{{0,20}}\bpods?\b|\s+(?:the\s+)?pods\s+(?:from|on|off)\b)"
        rf"|\b(?:move|clear|get|take)\b(?=\s+(?:all|every|everything|the)\b(?:\s+(?:of\s+)?(?:the\s+)?(?:running\s+)?(?:pods?|workloads?))?\s+(?:off|away\s+from|out\s+of)\b)|\bempty\b(?=\s+(?:the\s+)?(?:node\b|[\w.-]+\s+node\b))"
        rf"|{_ZH_STATE_BEFORE}(?:排空|腾空){_ZH_STATE_AFTER}|驱逐(?=[^。\n]{{0,10}}(?:所有|全部)[^。\n]{{0,6}}pod))"
    ),
)
# Changes that state a value. They need no gate of their own (the value's quote is checked); these say whether a request
# asks for one beside another change. "checkout (3 replicas)" states a count, "to 3 replicas" asks for one.
_COUNT = rf"{amounts.NUMBER}"
_REPLICAS_WORDS = (
    re.compile(
        rf"(?i)(?P<verb>\bscal(?:e|ing)\b(?={_IN}{{0,160}}(?:\b(?:to|by)\s+{_COUNT}(?![\w.%])(?!\s*(?:[kmgt]i?b?|cores?|cpus?|m)\b)|--replicas[= ]\d|\b{_COUNT}\s+(?:(?:more|extra|additional|fewer)\s+)?(?:replicas?|pods?|instances?)\b))"
        rf"|\b(?:set|change|increase|reduce|decrease|raise|lower|bump|double|triple|halve)\b(?={_IN}{{0,120}}\breplicas?\b)(?!{_IN}{{0,120}}\breplica\s*sets?\b)"
        rf"|\b(?:add|remove)\b(?=\s+(?:{_COUNT}|an?|another)\s+(?:(?:more|extra|additional)\s+)?(?:replicas?|pods?|instances?)\b))"
    ),
    re.compile(r"(?P<verb>扩容|缩容|扩到|缩到|副本数)"),
)
_RESOURCE_WORDS = (
    re.compile(
        rf"(?i)(?P<verb>\b(?:set|change|increase|reduce|decrease|raise|lower|bump|update|cut|give)\b"
        rf"(?={_IN}{{0,120}}\b(?:cpu|memory|mem)\b{_IN}{{0,80}}(?:\b(?:to|by|of)\b|[=:])\s*\d+(?:\.\d+)?\s*(?:[kmgt]i?b?\b|cores?\b|cpus?\b|%|(?![\w.])))"
        rf"|\b(?:double|triple|halve)\b(?={_IN}{{0,60}}\b(?:cpu|memory|mem)\b))"
    ),
)


def asks_replicas(prompt: str) -> bool:
    """Does the request itself ask for a replica count to change?"""
    return _asks(_REPLICAS_WORDS, prompt, reported=True)


def asks_resources(prompt: str) -> bool:
    """Does the request itself ask for CPU or memory to change to, or by, a value?"""
    return _asks(_RESOURCE_WORDS, prompt, reported=True)


def asks_new_image(prompt: str) -> bool:
    """Does the request ask for an image change and write the image (or say image or tag)? `asks_set_image` alone also
    takes "update checkout to 2Gi", which only the model's choice of an image change rules out."""
    return asks_set_image(prompt) and re.search(rf"(?i)\b(?:image|tag)\b|(?<![\w:/.-]){_IMAGE_REF}(?![\w:/])", prompt or "") is not None


def asks_rollout_undo(prompt: str) -> bool:
    """Does the request itself ask to roll back to an earlier revision?"""
    return _asks(_ROLLBACK_WORDS, prompt, reported=True)


def asks_set_image(prompt: str) -> bool:
    """Does the request itself ask for an image change (not just quote an image from a finding)?"""
    return _asks(_SET_IMAGE_WORDS, prompt, reported=True)


def asks_rollout_pause(prompt: str) -> bool:
    return _asks(_PAUSE_ROLLOUT_WORDS, prompt, reported=True)


def asks_rollout_resume(prompt: str) -> bool:
    return _asks(_RESUME_ROLLOUT_WORDS, prompt, reported=True)


def asks_suspend_cronjob(prompt: str) -> bool:
    return _asks(_SUSPEND_CRONJOB_WORDS, prompt, reported=True)


def asks_resume_cronjob(prompt: str) -> bool:
    return _asks(_RESUME_CRONJOB_WORDS, prompt, reported=True)


def asks_create_job_from_cronjob(prompt: str) -> bool:
    return _asks(_TRIGGER_CRONJOB_WORDS, prompt, reported=True)


def asks_cordon(prompt: str) -> bool:
    return _asks(_CORDON_WORDS, prompt, reported=True)


def asks_uncordon(prompt: str) -> bool:
    return _asks(_UNCORDON_WORDS, prompt, reported=True)


def asks_drain(prompt: str) -> bool:
    return _asks(_DRAIN_WORDS, prompt, reported=True)


# Flux (actions/flux.py). "reconcile" is the verb, not "reconciled"; "reconciliation" counts after a verb that asks for one
# ("trigger a reconciliation"); "sync" is not "out of sync"; none of the words counts inside a hyphenated name ("sync-worker").
_FLUX_A_RECONCILIATION = r"(?:an?\s+|the\s+)?(?:(?:new|fresh|manual|immediate|full|flux)\s+){0,2}reconciliation\b"
_FLUX_RECONCILE_WORDS = (
    re.compile(
        r"(?i)(?P<verb>(?<![\w-])(?:reconcile|re-?sync)(?![\w-])|(?<!out of )(?<![\w-])sync(?![\w-])|重新同步|同步|调和"
        rf"|(?<![\w-])(?:trigger|force|request|run|do|perform|kick\s+off)\s+{_FLUX_A_RECONCILIATION}|(?<![\w-])start\s+(?=an?\s){_FLUX_A_RECONCILIATION}"
        # A forced Helm upgrade is a reconcile with --force (`_FLUX_FORCE`).
        r"|(?<![\w-])force\s+(?:an?\s+|the\s+)?(?:new\s+)?(?:helm\s+(?:upgrade|install|release)|(?:upgrade|install)\s+of\s+(?:the\s+)?(?:helm\s*release|hr)\b))"
    ),
)
_FLUX_SUSPEND_WORDS = (
    re.compile(
        r"(?i)(?P<verb>(?<![\w-])(?:suspend|pause|freeze)(?![\w-])|\bstop\b(?=[^.\n]{0,20}\breconcil\w*)"
        rf"|(?<![\w-])(?:disable|stop|halt|prevent|turn\s+off)(?![\w-])(?={_IN}{{0,80}}\breconcil(?:ing|iation)\b)"
        rf"|{_ZH_STATE_BEFORE}(?:暂停|挂起|冻结){_ZH_STATE_AFTER})"
    ),
)
_FLUX_RESUME_WORDS = (
    re.compile(
        rf"(?i)(?P<verb>(?<![\w-])(?:re-?enable|enable|turn\s+(?:back\s+)?on)(?![\w-])(?={_IN}{{0,80}}\breconcil(?:ing|iation)\b)"
        rf"|(?<![\w-])turn(?![\w-])(?={_IN}{{0,40}}\breconcil(?:ing|iation)\b{_IN}{{0,80}}\bback\s+on\b)"
        r"|(?<![\w-])(?:re-?)?enable\s+(?:the\s+)?(?:flux\s+)?(?:helm\s*releases?|hr|kustomizations?|ks|(?:git|oci|helm)\s*repositor(?:y|ies)|helm\s*charts?|buckets?)(?![\w-])"
        r"|(?<![\w-])restart\s+(?:the\s+)?reconcil(?:ing|iation)\b(?!\s+(?:controller|loop|worker|job|pod))"
        rf"|(?<![\w-])let\s+flux\s+reconcile(?={_IN}{{0,120}}\bagain\b)"
        rf"|(?<![\w-])start\s+reconcil(?:ing\b|iation\b(?={_IN}{{0,120}}\bagain\b)))"
    ),
    re.compile(rf"(?i)(?P<verb>(?<![\w-])(?:resume|un-?suspend|un-?pause|unfreeze)(?![\w-])|取消暂停|解除暂停|{_ZH_STATE_BEFORE}恢复{_ZH_STATE_AFTER})"),
)
# The flux CLI's flags of a reconcile, said as flags or in words. "force" alone is not --force: people say "force a
# reconcile" for a plain one; --force forces a Helm install or upgrade.
_FLUX_WITH_SOURCE = (
    re.compile(r"(?i)(?P<verb>--with-source\b|\bwith\s+(?:its\s+|the\s+)?source\b|\b(?:and|plus)\s+(?:its\s+|the\s+)?source\b|\bsource\s+first\b)"),
)
_FLUX_FORCE = (
    re.compile(r"(?i)(?P<verb>--force\b|\bforce[ds]?\s+(?:a\s+|an\s+|the\s+)?(?:helm\s+)?(?:upgrade|install|release)\b|\bforced\s+(?:helm\s+)?(?:upgrade|install|release)\b)"),
)
_FLUX_RESET = (
    re.compile(r"(?i)(?P<verb>--reset\b|\breset\b(?=[^.\n]{0,30}\b(?:failures?|failure\s+counts?|retries|retry\s+counts?|remediation|counters?)\b))"),
)


def asks_flux_reconcile(prompt: str) -> bool:
    return _asks(_FLUX_RECONCILE_WORDS, prompt, reported=True)


def asks_flux_suspend(prompt: str) -> bool:
    return _asks(_FLUX_SUSPEND_WORDS, prompt, reported=True)


def asks_flux_resume(prompt: str) -> bool:
    return _asks(_FLUX_RESUME_WORDS, prompt, reported=True)


def flux_reconcile_flags(prompt: str) -> dict:
    """Which of the flux CLI's reconcile flags the request asks for: `with_source`, `force`, `reset`."""
    return {
        "with_source": _asks(_FLUX_WITH_SOURCE, prompt),
        "force": _asks(_FLUX_FORCE, prompt),
        "reset": _asks(_FLUX_RESET, prompt),
    }


# An image reference as Kubernetes takes it: no whitespace, at most one digest, no empty path segment.
_IMAGE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._\-/:@+]{0,254}")
_TAG = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.\-]{0,127}")
_VERSION = re.compile(r"(?:v\d+|v?\d+(?:\.\d+)+)(?:[-_.][A-Za-z0-9_.-]+)?")
# A match must not continue into a longer reference: "app:1.2" is not stated by "app:1.2.3" or "evil.io/app:1.2".
# A sentence-final period is allowed ("... to nginx:1.25.").
_REF_BEFORE = r"(?<![\w./:@-])"
_REF_AFTER = r"(?![\w/:@-]|\.\w)"


def valid_image(image) -> bool:
    return (
        isinstance(image, str)
        and _IMAGE.fullmatch(image) is not None
        and "//" not in image
        and image.count("@") <= 1
        and not image.endswith((":", "/", "@"))
    )


def states_image(prompt: str, image: str) -> bool:
    """The request writes this exact image reference, not as part of a longer one."""
    return valid_image(image) and re.search(rf"{_REF_BEFORE}{re.escape(image)}{_REF_AFTER}", prompt or "") is not None


def states_tag(prompt: str, tag: str) -> bool:
    """The request writes this tag as a tag: right after "tag"/"version"/"版本", after `name:`, or, for one shaped like
    a version ("v1.4.3", "1.4"), as what an upgrade goes to ("upgrade checkout to v1.4.3", "deploy v1.4.3 to
    checkout"). A bare number elsewhere in the request ("3 replicas") is not a tag."""
    if not isinstance(tag, str) or _TAG.fullmatch(tag) is None:
        return False
    t = re.escape(tag)
    stated = [rf"(?i)(?:\btag\b|\bversion\b|\brelease\b|版本|标签)[^\n]{{0,15}}?(?<![\w.:-]){t}{_REF_AFTER}", rf"[\w-]:{t}{_REF_AFTER}"]
    if _VERSION.fullmatch(tag):
        stated.append(rf"(?i)\b(?:{_IMAGE_VERBS}|upgraded|downgraded|updated|bumped)\b{_IN}{{0,160}}?\bto\s+(?:the\s+)?{t}{_REF_AFTER}(?!\s*(?:[kmgt]i?b?|cores?|cpus?|%|replicas?|pods?)(?![\w-]))")
        stated.append(rf"(?i)\b(?:deploy|roll\s*out)\s+(?:the\s+)?{t}{_REF_AFTER}")
    return any(re.search(pattern, prompt or "") for pattern in stated)


def split_image(image: str) -> tuple[str, str | None]:
    """`(repository, tag or None)`. The tag is after the last ":" of the last path segment, so a registry port
    (`registry:5000/app`) is not taken for one; a digest (`@sha256:...`) is dropped from the repository."""
    name = image.split("@", 1)[0]
    head, _, last = name.rpartition("/")
    if ":" in last:
        last, tag = last.split(":", 1)
        return (f"{head}/{last}" if head else last), tag
    return name, None
