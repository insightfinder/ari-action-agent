"""Rules that must hold even when the model misbehaves.

Everything here is decided in code, never by the LLM: whether a request
explicitly asked for an autoscaler or resource change, and the risk tier shown to the approver. Logs, events and
annotations reach the model's context and can carry hostile text; none of them can argue with a regex or an
integer comparison.
"""

import re

from . import quantities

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
_DIGIT = re.compile(r"\d")
_SPACE = re.compile(r"\s+")


def _normalize(text: str) -> str:
    return _SPACE.sub(" ", text or "").strip().casefold()


# A number standing on its own (not part of a name such as "checkout-3"), and the word right after it.
_AMOUNT = re.compile(r"(?<![A-Za-z0-9_.-])(\d+(?:\.\d+)?)\s*([a-zA-Z]*)")
# The value a change starts from, not the one it asks for: "from 5", "从 5", "5 to 3", "2Gi -> 4Gi", "5 到 3".
_FROM_BEFORE = re.compile(r"(?i)(?:\bfrom|从|由)\s*$")
_TO_AFTER = re.compile(r"(?i)^\s*(?:[a-z]+\s*)??(?:\bto\b|->|→|=>|到|至)\s*\d")
# Words after a number that make it some other kind of amount. Anything else after it ("to 5 and", "3 now",
# "cpu limit 2 for app") leaves it a bare number.
_COUNT_WORDS = {"replica", "replicas", "pod", "pods", "instance", "instances", "copy", "copies", "node", "nodes"}
_TIME_WORDS = {"s", "sec", "secs", "second", "seconds", "ms", "min", "mins", "minute", "minutes", "h", "hr", "hrs", "hour", "hours", "d", "day", "days"}
_CPU_WORDS = {"core", "cores", "cpu", "cpus", "vcpu", "vcpus"}
_MILLICPU_WORDS = {"millicore", "millicores", "millicpu", "millicpus"}
_QUANTITY_UNIT = re.compile(r"(?i)^(?:[kmgtpe]i?b?|[kmgtpe]ib)$")


def _states(quote: str, value, resource: str | None) -> bool:
    """Whether some amount written in `quote` is `value`: a replica count as the same integer, a
    CPU/memory value as the same quantity however it is written ("2Gi", "2 GiB", "0.5 cores" for 500m). The
    value a change starts from ("from 5 to 3", "1Gi -> 2Gi") does not count, nor a number that is part of a
    name ("checkout-3"), nor an amount of something else ("2 replicas" is not 2 CPUs, "2Gi" not 2 replicas)."""
    for m in _AMOUNT.finditer(quote):
        number, word = m.group(1), m.group(2).lower()
        if _FROM_BEFORE.search(quote[: m.start()]) or _TO_AFTER.search(quote[m.end(1) :]):
            continue
        is_unit = bool(word) and (_QUANTITY_UNIT.match(word) is not None or word in _MILLICPU_WORDS or word in _CPU_WORDS)
        if resource is None:
            if is_unit or word in _TIME_WORDS:
                continue  # "2Gi", "2 cores", "10 minutes" are not counts
            try:
                if float(number) == float(value):
                    return True
            except (TypeError, ValueError):
                return False
            continue
        if word in _COUNT_WORDS or word in _TIME_WORDS:
            continue
        if resource == "cpu" and word in _MILLICPU_WORDS:
            spellings = [number + "m"]
        elif resource == "cpu" and (word in _CPU_WORDS or not is_unit):
            spellings = [number]  # "2 cores", "2", "cpu limit 2 for app"
        elif not is_unit:
            continue  # memory needs a unit
        else:
            spellings = [number + word[:-1] if word.endswith("ib") else number + word]
            if word.endswith("b") and not word.endswith("ib"):
                spellings.append(number + word[:-1])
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
    `memory`), so "3 replicas" cannot back 2024 and "2Gi" cannot back 20Gi."""
    if not quote or not _DIGIT.search(quote):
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
    ("db-password" is not "password"); the value must be written as it is."""
    text, v = prompt or "", re.escape(str(value).strip()) if value is not None else ""
    if value is not None and not v:
        # An empty value is written as "key=" (kubectl label tier=, set env FOO=).
        return any(re.search(rf"(?<![\w.])(?<!\w-)(?i:{re.escape(str(label).strip())})=(?=\s|$|[,;])", text) for label in labels)
    if not v:
        return False
    for label in labels:
        lab = re.escape(str(label).strip())
        if re.search(rf"(?<![\w.])(?<!\w-)(?i:{lab}){_LABEL_SEP}{v}(?![\w/@-]|\.\w)", text):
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


def asks_in_place(prompt: str) -> bool:
    """Does the request itself ask for an in-place pod resize (not just name a pod)?"""
    return bool(_IN_PLACE_WORDS.search(prompt or ""))


# Requests for a change that takes no value (restart, delete). The model picks the action; these decide
# whether the request's own words ask for it. A verb right after a negation ("without a restart", "不重启",
# "don't delete") does not count, and neither do the words health findings and questions use: "restarted 5
# times", "restart count", "restart failed", "重启了很多次", "一直在重启", "why does it restart?".
_RESTART_EN = r"\brestart\b(?!\s*(?:count|policy|loop|times?|fail(?:ed|ing|ures?)?|errors?)\b)"
_RESTART_ZH = (
    r"重启(?!\s*了?\s*(?:\d+|很多|好多|多|好几|几|数|若干|[一二两三四五六七八九十百千]+)\s*[次回遍]"
    r"|\s*次数|\s*策略|\s*失败|\s*不了)"
)
_RESTART_WORDS = (re.compile(rf"(?i)(?P<verb>{_RESTART_EN}|\bbounce\b|\brecycle\b|{_RESTART_ZH})"),)
# "restart pod X" counts: a pod is restarted by deleting it so its controller recreates it (kubectl has no other way).
_POD_VERB = rf"(?P<verb>\b(?:delete|kill|remove)\b|{_RESTART_EN})"
_POD_VERB_ZH = rf"(?P<verb>删除|删掉|杀掉|干掉|{_RESTART_ZH})"
# One pattern per word order, so the check below looks at the words right before the verb itself
# ("pod x 不要删掉": the negation sits between the pod and the verb).
_DELETE_POD_WORDS = (
    re.compile(rf"(?i){_POD_VERB}[^.\n]{{0,60}}\bpods?\b"),
    re.compile(rf"(?i)\bpods?\b[^.\n]{{0,60}}{_POD_VERB}"),
    re.compile(rf"(?i){_POD_VERB_ZH}[^。\n]{{0,30}}pod"),
    re.compile(rf"(?i)pod[^。\n]{{0,30}}{_POD_VERB_ZH}"),
)
# Also what reports an attempt rather than asks for one: "we tried to upgrade it", "it failed to restart".
_NEGATION = re.compile(
    r"(?i)(\b(no|not|without|never|don'?t|do\s+not|avoid|didn'?t|did\s+not|can'?t|cannot|couldn'?t|won'?t|wasn'?t"
    r"|(?:tried|failed|attempted|unable|trying)\s+to)\b[^.\n,;]{0,12}|(不要|不用|不必|无需|不需要|[不无没别勿])\s*)$"
)
# Right before the verb: it describes what happens or asks about it ("keeps", "does it", "一直在", "为什么").
# A question word counts only when no "and", "then" or comma stands between it and the verb: "check why it
# fails and restart checkout" still asks for a restart.
_REPORTED = re.compile(
    r"(?i)((?:\bwhy\b|\bhow\s+(?:often|many|come)\b)(?:(?!\band\b|\bthen\b|,).)*$"
    r"|\b(?:does|did)\s+(?:it|they|the\s+[\w-]+|[\w.-]+)\s*$"
    r"|(?:为什么|为何|怎么)(?:(?!然后|并且|再|和|，|,).)*$"
    r"|(?:一直|不停地?|不断地?|反复|频繁|持续|总是|老是|经常|正在|(?<!现)在|又|会)\s*$"
    # The verb as a noun about something that happened: "the restart of web failed", "its last restart".
    r"|\b(?:the|its|this|that|last|previous|recent|earlier)\s*$)"
)
_SENTENCE_END = re.compile(r"[.?!。？！\n]")


def _asks(patterns, prompt: str, reported: bool = False) -> bool:
    """Whether one of `patterns` matches where the words right before its verb (named group `verb`, else the
    match) are not a negation, nor (with `reported`) a report of or a question about it."""
    text = prompt or ""
    for pattern in patterns:
        for m in pattern.finditer(text):
            at = m.start("verb") if "verb" in pattern.groupindex else m.start()
            before = text[max(0, at - 24) : at]
            before = _SENTENCE_END.split(before)[-1]
            if _NEGATION.search(before) or (reported and _REPORTED.search(before)):
                continue
            return True
    return False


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


def asks_top(prompt: str) -> bool:
    """Does the request ask for kubectl's top (the pods or nodes that use the most CPU or memory, from metrics)?"""
    # Not `reported`: "show the top pods" is a request, though "the" stands before "top".
    return _asks(_TOP_WORDS, prompt)


def asks_restart(prompt: str) -> bool:
    """Does the request itself ask for a (rolling) restart?"""
    return _asks(_RESTART_WORDS, prompt, reported=True)


def asks_delete_pod(prompt: str) -> bool:
    """Does the request itself ask for a pod to be deleted?"""
    return _asks(_DELETE_POD_WORDS, prompt, reported=True)


# A disk (PVC) size change: the request names a disk and asks for it to be larger (or smaller, which is refused).
_DISK_WORDS = re.compile(r"(?i)(\b(?:pvcs?|persistentvolumeclaims?|persistent\s+volume\s+claims?|disks?|volumes?|storage)\b|磁盘|硬盘|存储|卷)")
_SIZE_CHANGE_WORDS = re.compile(
    r"(?i)(\b(?:expand|grow|resize|increase|enlarge|extend|raise|bigger|larger|add|shrink|reduce|decrease|smaller)\b"
    r"|扩容|扩大|扩到|扩展|增大|加大|调大|增加|加|缩小|缩容|减小|调小)"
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
    return names_disk(text) and not _NOT_A_DISK_SIZE.search(text) and _asks((_SIZE_CHANGE_WORDS,), text)


# A storage size as people write it: 20Gi, 20 GiB, 500G, 1.5TB. Units are required, so a PVC name's ordinal
# ("data-loki-0") or a count is never read as a size, and a size inside a name ("pg-50g") is not one either.
_STORAGE_SIZE = re.compile(r"(?i)(?<![\w.-])(\d+(?:\.\d+)?)\s*(kib|mib|gib|tib|pib|ki|mi|gi|ti|pi|kb|mb|gb|tb|pb|k|m|g|t|p)(?![\w])")
_STORAGE_UNIT = {
    "ki": "Ki", "kib": "Ki", "mi": "Mi", "mib": "Mi", "gi": "Gi", "gib": "Gi", "ti": "Ti", "tib": "Ti", "pi": "Pi", "pib": "Pi",
    "k": "k", "kb": "k", "m": "M", "mb": "M", "g": "G", "gb": "G", "t": "T", "tb": "T", "p": "P", "pb": "P",
}
# Words right before a size that make it an amount to add, not the size to reach.
_RELATIVE = re.compile(r"(?i)(\bby|\badd(?:ing)?|\bmore|\+|增加了?|加|多|再)\s*$")
# Words right before a size that make it the size to reach.
_TARGET = re.compile(r"(?i)(\bto|\binto|到|至|为|成)\s*$")
# Words right before a size that make it the size now ("from 10Gi to 20Gi").
_FROM = re.compile(r"(?i)(\bfrom|从|由)\s*$")


def requested_storage(prompt: str) -> tuple[dict | None, str | None]:
    """`({"value": "20Gi", "quote": "20 GiB", "relative": False}, None)`: the one size the request names, as a
    Kubernetes quantity (`G` is 10^9, `Gi` 2^30, as Kubernetes reads them), or `(None, why not)`. `relative` is True
    for an amount to add ("add 10Gi", "加 10Gi", "by 10Gi"): the caller adds it to the
    current capacity and shows the sum. Several sizes need exactly one that is the target or the amount, and the
    rest marked as the size now ("from 10Gi to 20Gi"); a size to reach and an amount to add together are refused."""
    text = prompt or ""
    sizes = []
    for m in _STORAGE_SIZE.finditer(text):
        before = text[max(0, m.start() - 12) : m.start()]
        sizes.append(
            {
                "value": f"{m.group(1)}{_STORAGE_UNIT[m.group(2).lower()]}",
                "quote": m.group(0),
                "relative": bool(_RELATIVE.search(before)),
                "target": bool(_TARGET.search(before)),
                "from": bool(_FROM.search(before)),
            }
        )
    if not sizes:
        return None, "The request names no size with a unit (for example 20Gi)."
    relative = [s for s in sizes if s["relative"]]
    targets = [s for s in sizes if s["target"] and not s["relative"]]
    if relative and targets:
        return None, (
            f"The request names both a size to reach ({targets[0]['quote']}) and an amount to add ({relative[0]['quote']}); "
            "name only one."
        )
    chosen = relative or targets or (sizes if len(sizes) == 1 else [])
    if len(chosen) == 1 and all(s["from"] for s in sizes if s is not chosen[0]):
        return {"value": chosen[0]["value"], "quote": chosen[0]["quote"], "relative": chosen[0]["relative"]}, None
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

_ROLLBACK_WORDS = (
    re.compile(
        r"(?i)(?P<verb>\broll[\s-]?back\b|\bundo\b(?=[^.\n]{0,30}\b(?:rollout|deploy\w*|release|change))"
        r"|\brevert\b(?=[^.\n]{0,40}\b(?:previous|prior|last|earlier|old\w*|revision|version)\b)|回滚|回退)"
    ),
)
# A change verb followed, in the same sentence, by the word image/tag/version, or by "to <reference>" (a word with a
# digit, ":" or "@") for the verbs that name a version change. Not a bare "upgrade" ("pods fail to pull x:1.3 after the
# upgrade") and not "use" ("the pods use image x:1.2").
_SET_IMAGE_WORDS = (
    re.compile(
        r"(?i)(?P<verb>\b(?:set|change|update|switch|move|pin|deploy|roll\s*out|point|upgrade|downgrade|bump)\b)"
        r"(?=[^.\n]{0,60}\b(?:image|tag|version)\b)"
    ),
    re.compile(r"(?i)(?P<verb>\b(?:upgrade|downgrade|bump|update|switch|move|roll\s*out|deploy)\b)(?=[^.\n]{0,60}\bto\s+[\w./@-]*[\d:@][\w./:@-]*)"),
    re.compile(rf"(?:镜像|版本|tag|标签)[^。\n]{{0,20}}?{_ZH_STATE_BEFORE}(?P<verb>改|换|设|升级|降级|更新|切){_ZH_STATE_AFTER}"),
    re.compile(rf"{_ZH_STATE_BEFORE}(?P<verb>改|换|设|升级|降级|更新|切){_ZH_STATE_AFTER}(?=[^。\n]{{0,20}}(?:镜像|版本|tag|标签))"),
)
_PAUSE_ROLLOUT_WORDS = (
    re.compile(
        r"(?i)(?P<verb>\bpause\b|\bfreeze\b(?=[^.\n]{0,30}\b(?:rollouts?|deploy\w*)\b)|\bhold\b(?=[^.\n]{0,20}\brollouts?\b)"
        rf"|{_ZH_STATE_BEFORE}(?:暂停|冻结){_ZH_STATE_AFTER})"
    ),
)
_RESUME_ROLLOUT_WORDS = (
    re.compile(
        r"(?i)(?P<verb>\bresume\b|\bun-?pause\b|\bcontinue\b(?=[^.\n]{0,30}\brollouts?\b)"
        rf"|取消暂停|解除暂停|{_ZH_STATE_BEFORE}恢复{_ZH_STATE_AFTER}|继续(?:发布|滚动|部署|rollout))"
    ),
)
_SUSPEND_CRONJOB_WORDS = (
    re.compile(
        r"(?i)(?P<verb>\bsuspend\b|\bpause\b|\bdisable\b|\bstop\b(?=[^.\n]{0,20}\b(?:schedul\w*|running|runs?|it)\b)"
        rf"|{_ZH_STATE_BEFORE}(?:暂停|挂起|停用|禁用|停掉){_ZH_STATE_AFTER})"
    ),
)
_RESUME_CRONJOB_WORDS = (
    re.compile(
        r"(?i)(?P<verb>\bresume\b|\bun-?suspend\b|\bun-?pause\b|\bre-?enable\b|\benable\b"
        rf"|取消暂停|解除暂停|{_ZH_STATE_BEFORE}(?:恢复|启用|重新启用){_ZH_STATE_AFTER})"
    ),
)
# Running a CronJob now (a Job from its jobTemplate, like kubectl create job --from=cronjob/...). "run" counts only
# where it is the verb asked for (the start of the request or a clause, or after please / can you / to / and / then)
# and the sentence says when ("now", "once", "manually", ...): "its last run failed now" is not a request.
_TRIGGER_CRONJOB_WORDS = (
    re.compile(r"(?i)(?P<verb>\btrigger\b|\bkick\s*off\b|\bcreate\s+(?:a\s+)?(?:manual\s+)?job\s+from\b|--from=cronjob/)"),
    re.compile(
        r"(?i)(?:^|[.;,!?]\s*|\b(?:please|can\s+you|could\s+you|to|and|then)\s+)(?P<verb>(?:re-?)?run)\b"
        r"(?=[^.\n]{0,100}\b(?:now|immediately|right\s+away|once|manually|again|outside\s+(?:its|the)\s+schedule)\b)"
    ),
    re.compile(r"(?P<verb>立即执行|立刻执行|马上执行|手动执行|手动触发|触发|立即运行|手动运行|跑一次|执行一次)"),
)
# Nodes. "uncordon" is not "cordon" (no word boundary inside it); "unschedulable" is not "schedulable".
_CORDON_WORDS = (
    re.compile(
        r"(?i)(?P<verb>\bcordon\b|\bmark\b(?=(?:[^.\n]|\.(?=\S)){0,80}\bunschedulable\b)|\bstop\b(?=[^.\n]{0,20}\bscheduling\b[^.\n]{0,20}\bon(?:to)?\b)"
        rf"|{_ZH_STATE_BEFORE}(?:封锁|禁止调度|停止调度){_ZH_STATE_AFTER})"
    ),
)
_UNCORDON_WORDS = (
    re.compile(
        r"(?i)(?P<verb>\bun-?cordon\b|\bmark\b(?=(?:[^.\n]|\.(?=\S)){0,80}(?<!un)\bschedulable\b)|\ballow\b(?=[^.\n]{0,20}\bscheduling\b)"
        rf"|解除封锁|取消封锁|{_ZH_STATE_BEFORE}(?:恢复调度|允许调度){_ZH_STATE_AFTER})"
    ),
)
_DRAIN_WORDS = (
    re.compile(
        r"(?i)(?P<verb>\bdrain\b|\bevacuate\b|\bevict\b(?=[^.\n]{0,30}\b(?:all|every)\b[^.\n]{0,20}\bpods?\b)"
        rf"|{_ZH_STATE_BEFORE}(?:排空|腾空){_ZH_STATE_AFTER}|驱逐(?=[^。\n]{{0,10}}(?:所有|全部)[^。\n]{{0,6}}pod))"
    ),
)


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


# Flux (actions/flux.py). "reconcile" is the verb, not "reconciliation" or "reconciled"; "sync" is not "out of sync";
# none of the words counts inside a hyphenated name ("sync-worker").
_FLUX_RECONCILE_WORDS = (
    re.compile(r"(?i)(?P<verb>(?<![\w-])(?:reconcile|re-?sync)(?![\w-])|(?<!out of )(?<![\w-])sync(?![\w-])|重新同步|同步|调和)"),
)
_FLUX_SUSPEND_WORDS = (
    re.compile(
        r"(?i)(?P<verb>(?<![\w-])(?:suspend|pause|freeze)(?![\w-])|\bstop\b(?=[^.\n]{0,20}\breconcil\w*)"
        rf"|{_ZH_STATE_BEFORE}(?:暂停|挂起|冻结){_ZH_STATE_AFTER})"
    ),
)
_FLUX_RESUME_WORDS = (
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
    """The request writes this tag as a tag: right after "tag"/"version"/"版本" or after `name:`. A bare number
    elsewhere in the request ("3 replicas") is not a tag."""
    if not isinstance(tag, str) or _TAG.fullmatch(tag) is None:
        return False
    t = re.escape(tag)
    labelled = rf"(?i)(?:\btag\b|\bversion\b|版本|标签)[^\n]{{0,15}}?(?<![\w.:-]){t}{_REF_AFTER}"
    attached = rf"[\w-]:{t}{_REF_AFTER}"
    return bool(re.search(labelled, prompt or "") or re.search(attached, prompt or ""))


def split_image(image: str) -> tuple[str, str | None]:
    """`(repository, tag or None)`. The tag is after the last ":" of the last path segment, so a registry port
    (`registry:5000/app`) is not taken for one; a digest (`@sha256:...`) is dropped from the repository."""
    name = image.split("@", 1)[0]
    head, _, last = name.rpartition("/")
    if ":" in last:
        last, tag = last.split(":", 1)
        return (f"{head}/{last}" if head else last), tag
    return name, None
