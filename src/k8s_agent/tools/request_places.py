"""Which namespaces a request names for the object it is about, read from its words alone.

A request may mention several: where the object is ("restart checkout in staging"), where another thing is ("it can't
reach the api in staging"), one to leave alone ("keep the one in staging"). `read_places` looks at every namespace the
request mentions as a place, with or without the word namespace, and says of each whether it is attached to the object, set
aside (left alone, or where something else is) or unclear. What is not recognized is unclear, never attached and never set
aside: a change is not made in a namespace that was only guessed (`find_workload`, `actions/planned.py`)."""

import re
from typing import NamedTuple


def namespace_mentions(prompt: str, name: str) -> set[int]:
    """Where the prompt calls `name` a namespace ("the cert-manager namespace", "namespace cert-manager",
    "Namespace: cert-manager", "-n cert-manager"): the offsets of those mentions of the name."""
    n = re.escape(name.lower())
    word = r"(?:(?<![\w-])(?:namespace|ns)\b|命名空间)"
    patterns = (
        rf"(?<![\w-])(?P<name>{n})(?![\w-])\s*{word}",
        rf"{word}\s*[:=]?\s*(?P<name>{n})(?![\w-])",
        rf"(?<![\w-])-n\s+(?P<name>{n})(?![\w-])",
    )
    text = prompt.lower()
    return {m.start("name") for p in patterns for m in re.finditer(p, text)}


def names_namespace(prompt: str, name: str) -> bool:
    """Whether the prompt calls `name` a namespace, so a Deployment of the same name is not necessarily what it is
    about."""
    return bool(namespace_mentions(prompt, name))


# Words that stand next to "namespace" without being one: "in the namespace", "namespace is", "every namespace".
NOT_A_NAMESPACE = frozenset(
    "the a an this that these those same its their each every all any which whole entire your my our given other "
    "is are was of for to in on and or with from by k8s kubernetes".split()
)
_NAMESPACE_NAME = r"([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)"
_NAME = _NAMESPACE_NAME[1:-1]
_NS_WORD = r"(?:namespace|ns)\b"


def stated_namespaces(prompt: str, known: set[str] | frozenset = frozenset()) -> set[str]:
    """The namespaces the request names as namespaces: "-n prod", "namespace: prod", "in namespace staging", "in the
    staging namespace", "命名空间 prod"; or "namespace X" without a preposition when X is a namespace the cluster has
    (`known`), so "in its namespace restart checkout" does not read "restart" as one."""
    text = prompt.lower()
    found = set()
    strong = (
        rf"(?<![\w-])-n\s+{_NAMESPACE_NAME}(?![\w-])",
        rf"(?<![\w-]){_NS_WORD}\s*[:=]\s*{_NAMESPACE_NAME}(?![\w-])",
        rf"\b(?:in|from|of|on|to)\s+(?:the\s+)?{_NS_WORD}\s+{_NAMESPACE_NAME}(?![\w-])",
        rf"\b(?:in|from|of|on|to)\s+(?:the\s+)?{_NAMESPACE_NAME}\s+(?:namespace\b|命名空间)",
        rf"命名空间\s*[:：]?\s*{_NAMESPACE_NAME}(?![\w-])",
    )
    for pattern in strong:
        found.update(m.group(1) for m in re.finditer(pattern, text))
    for m in re.finditer(rf"(?<![\w-]){_NS_WORD}\s+{_NAMESPACE_NAME}(?![\w-])", text):
        if m.group(1) in known:
            found.add(m.group(1))
    return found - NOT_A_NAMESPACE


# ---------------------------------------------------------------- the words around a name


NAMED_KIND = {
    "Deployment": r"deployments?",
    "StatefulSet": r"stateful\s?sets?|sts",
    "DaemonSet": r"daemon\s?sets?|ds",
    "CronJob": r"cron\s?jobs?|cj",
}
# Words for objects, which may stand between a name and its place.
_OBJECT = (
    rf"(?:{'|'.join(NAMED_KIND.values())}|replica\s?sets?|jobs?|pods?|po|services?|svc|config\s?maps?|cm|secrets?|ingress(?:es)?|roles?|role\s?bindings?|quotas?|"
    r"service\s?accounts?|sa|pvcs?|pdbs?|volumes?|apps?|applications?|workloads?|instances?|replicas?|containers?|objects?|resources?)"
)
NOT_A_PLACE = NOT_A_NAMESPACE | frozenset(
    "it them there here one place total turn order both either cluster namespace namespaces ns yaml json toml background foreground parallel addition "
    "advance general case detail full line sync".split()
)
_REACH = 400  # how far around a word its clause is looked for
_CLAUSE_ENDS = re.compile(r"[.!?;](?=\s|$)|\n|[—–()]|\s-\s|[,:](?=\s|$)|(?<![\w-])(?:but|while|whereas|although|though)(?![\w-])")
_SENTENCE_ENDS = re.compile(r"[.!?;](?=\s|$)|\n|[—–]")
_ASKED_POLITELY = re.compile(r"(?<![\w-])(?:(?:can|could|would|won|will|do|why\s+do)n?['’]t\s+(?:you|we)|why\s+not)(?![\w-])")
# The clause leaves alone, or only compares with, what follows these words: nothing else may stand between.
_LEAVES = re.compile(
    r"(?<![\w-])(?:(?:do\s+)?(?<!is )(?<!are )(?<!was )(?<!were )(?<!does )(?<!did )(?<!can )(?<!could )(?<!will )(?<!would )(?<!has )(?<!have )(?<!had )not|don['’]?t|"
    r"(?:must|should)n['’]t|never|keep(?:ing)?|leav(?:e|ing)|skip(?:ping)?|spar(?:e|ing)|ignor(?:e|ing)|hands\s+off|except(?:ing)?|exclud(?:e|ing)|without|besides|apart\s+from|"
    r"instead\s+of|rather\s+than|unlike|(?<!would )(?<!['’]d )like|than|as)"
    rf"(?:\s+(?:the|an?|one|ones|it|them|that|any|we|did|is|was|also|for|to|of|in|do(?:ing)?|put(?:ting)?|copy|copies|version|touch\w*|restart\w*|chang\w*|delet\w*|remov\w*|creat\w*|"
    rf"scal\w*|{_OBJECT}|%s))*\s*$"
)
# Before a name in its clause: the clause tells of something rather than asking for the change.
_TELLS = re.compile(
    r"(?<![\w-])(?:since|after|because|when|while|before|until|if|unless|it|its|they|their|which|that|who|this|not|never|cannot|\w+n['’]t|than|instead|rather|unlike|"
    r"(?:we|i)(?!\s+(?:\w+\s+)?(?:want|need|would|have\s+to|must|should)(?![\w-])|['’]d))(?![\w-])"
)
_ASKS_ABOUT = re.compile(r"(?<![\w-])(?:is|are|was|were|does|do|did|has|have|can|could|will|why|how|what|which|whether|check)(?![\w-])")
_ENVIRONMENT = r"(?:\s+(?:cluster|environment|env|namespace)s?(?![\w-]))?"
_TOLD_OF = re.compile(
    rf"['’`\"]?(?:s(?![\w-]))?(?:\s+{_OBJECT}(?![\w-]))?(?:\s+in\s+(?:the\s+)?[\w-]+{_ENVIRONMENT})?\s+(?:(?:also|now|just|still|already|always|often|currently|again)\s+)?"
    r"(?:is|are|was|were|has|had|have|does|did|keeps?|kept|can|could|will|would|should|must|needs?|fail(?:s|ed)|crash(?:es|ed)|shows?|calls?|reads?|uses?|runs|ran|went|goes|"
    r"got|gets|gives|gave|looks?|seems?|reports?|depends|expects?|stays?|works|worked|stopped|serves|returns|returned|hangs|hung|died|dies|says?|said)(?![\w-])"
)
ASKED, TOLD, ASIDE = 1, 2, 3


# Kana, Chinese characters and Hangul.
_CJK = r"ぁ-ヿ㐀-鿿가-힣"
_CJK_BESIDE = re.compile(rf"(?<=[{_CJK}])(?=[a-z0-9])|(?<=[a-z0-9])(?=[{_CJK}])", re.IGNORECASE)


def spaced(prompt: str | None) -> str:
    """The request with a space between a name and the CJK characters written against it, which are word characters too."""
    return _CJK_BESIDE.sub(" ", prompt or "")


def _clause_before(text: str, at: int, ends: re.Pattern = _CLAUSE_ENDS) -> str:
    before = text[max(0, at - _REACH) : at]
    last = None
    for last in ends.finditer(before):
        pass
    return before[last.end() :] if last else before


# "Keep checkout in staging at 5 replicas" asks for something.
_KEPT_AT = re.compile(r"(?:\s+in\s+(?:the\s+)?[\w-]+(?:\s+namespace)?)?\s+(?:at|on|up|running|alive|scaled)(?![\w-])")


def _left_alone(clause: str, names, after: str) -> bool:
    called = "|".join(re.escape(n) for n in sorted(names, key=len, reverse=True)[:20]) or "(?!)"
    left = re.search(_LEAVES.pattern % called, _ASKED_POLITELY.sub(" ", clause))
    return left is not None and not (left.group(0).startswith("keep") and _KEPT_AT.match(after))


def named_at(text: str, name: str, names=()) -> list[tuple[int, int, int]]:
    """Where the lower-case text names the object, as `(how, start, end)`: `ASKED` (what the change or the question is about),
    `TOLD` (only told of: "web in shop is failing. Restart it") or `ASIDE` (left alone, or compared with)."""
    found = []
    for m in re.finditer(rf"(?<![\w-]){re.escape(name.lower())}(?![\w-]|[:@/]\w|\.\w)", text):
        clause = _clause_before(text, m.start())
        if _left_alone(clause, {name.lower(), *names}, text[m.end() : m.end() + 90]):
            how = ASIDE
        elif _TELLS.search(_ASKED_POLITELY.sub(" ", clause)) or (_TOLD_OF.match(text, m.end()) and not _ASKS_ABOUT.search(clause)):
            how = TOLD
        else:
            how = ASKED
        found.append((how, m.start(), m.end()))
    return found


def name_clauses_meet(prompt: str, name: str, other: str) -> bool:
    """Whether the request says both names in one clause ("container app in deployment checkout")."""
    text = _plain(prompt)
    if name == other:
        return True
    spots = [(s, e) for _, s, e in named_at(text, name)], [(s, e) for _, s, e in named_at(text, other)]
    return any(not _CLAUSE_ENDS.search(text, min(a[1], b[1]), max(a[0], b[0])) for a in spots[0][:20] for b in spots[1][:20])


# ---------------------------------------------------------------- a place in Chinese


_CJK_CLAUSE_ENDS = re.compile(r"[，。；：！？（）;!?\n]|[,.:](?=\s|$)")
_BESIDE_CJK = re.compile(rf"[{_CJK}，。；：！？（）、]")
_CJK_LEAD = r"(?:在\s*)?(?:(?:命名空间|环境|集群)\s*)?"
_CJK_TAIL = r"\s*(?:命名空间|环境|集群)?\s*(?:里面?|[中内]|[上下]面?)?"
_CJK_AND = r"\s*(?:以及|还有|[和与及跟、])\s*"
_CJK_KIND = rf"(?:所有|全部)?\s*(?:(?:{_OBJECT}|部署|服务|应用|配置|工作负载|定时任务)\s*)?"
_CJK_OPENS = r"\s*(?:(?:请你?|麻烦|帮我|然后|再|并|它|这个|服务|应用|只|仅|就|是|位于|运行|部署|跑)\s*)*"
# "Do not touch", "except", "keep" (and, right before "in", "not") with nothing but the change and the object after them.
_CJK_LEAVES = (
    r"(?:(?:不要|不用|不必|勿|(?<![分特级个区类识])别|除了|(?<!是)不是|保留|跳过|忽略|排除)\s*(?:再|去)?\s*"
    r"(?:触碰|动|碰|修改|更改|改|影响|处理|操作|重启|删除?|扩容?|缩容?)?\s*(?:%s)?\s*|(?<!是)不(?=\s*$))$"
)
_CJK_NEGATES = re.compile(r"不要|不用|勿|(?<![分特级个区类识])别|除了|保留|跳过|忽略|排除|不在|不是")
_CJK_SETTLED = r"\s*的?\s*(?:%s|那个)?\s*(?:也|都|就)?\s*(?:保持|不要动|不用动|不动|别动|留着|没问题|正常)"


def _place_in_chinese(text: str, m: "_Mention", anchors, names, places) -> "int | str":
    """How the object is spoken of for a namespace written beside Chinese text, by the words around it in its clause:
    attached to the object ("staging 的 checkout", "checkout 在 staging", "在 staging 环境" on its own), set aside, else unclear."""
    either = lambda words: "|".join(re.escape(w) for w in sorted(words, key=len, reverse=True)) or "(?!)"  # noqa: E731
    end = m.at + len(m.name)
    clause, stop = _clause_before(text, m.at, _CJK_CLAUSE_ENDS), _CJK_CLAUSE_ENDS.search(text, end, end + _REACH)
    rest = text[end : stop.start() if stop else end + _REACH]
    # The place with the others listed beside it: "在 shop 和 staging 环境".
    listed = rf"(?:{either(places)}){_CJK_TAIL}"
    lead = re.search(rf"(?:{_CJK_LEAD}{listed}{_CJK_AND})*{_CJK_LEAD}$", clause)
    tail = re.match(rf"{_CJK_TAIL}(?:{_CJK_AND}{_CJK_LEAD}{listed})*", rest)
    said, after = clause[: lead.start()], rest[tail.end() :]
    placed = re.search(r"[在里中内上下]|命名空间|环境|集群", lead.group(0) + tail.group(0)) is not None
    called = rf"(?:{either(anchors)})(?![\w-])"
    left = re.search(_CJK_LEAVES % either(anchors), said)
    if (left and (left.group(0).strip() != "不" or "在" in lead.group(0))) or re.match(_CJK_SETTLED % either(anchors), after):
        return ASIDE
    if _CJK_NEGATES.search(said):
        return "unclear"
    if re.match(rf"\s*的{'?' if placed else ''}\s*{_CJK_KIND}{called}", after):
        return ASKED
    if re.match(rf"\s*的\s*{_CJK_KIND}(?:{either(names - anchors)})(?![\w-])", after):
        return ASIDE
    opens, ended = re.fullmatch(_CJK_OPENS, said) is not None, not after.strip(" 了吧")
    if placed and not after.lstrip().startswith("的") and re.search(rf"(?<![\w-])(?:{either(anchors)})\s*{_CJK_KIND}(?:(?:现在|目前|也|都|正|是|只|运行|部署|跑|位于)\s*)*$", said):
        return ASKED
    if opens and ended and (placed or (stop and stop.group(0) in ":：")):
        return ASKED
    if opens and placed and re.match(rf"(?:(?![的连访调])[{_CJK}\s]){{0,10}}{_CJK_KIND}{called}", after):
        return ASKED
    return "unclear"


# ---------------------------------------------------------------- the places


class Places(NamedTuple):
    """The namespaces a request mentions, by what they are to the object it is about."""

    attached: frozenset = frozenset()
    unclear: frozenset = frozenset()
    aside: frozenset = frozenset()

    def without(self, names) -> "Places":
        return Places(*(group - set(names) for group in self))


class _Mention(NamedTuple):
    name: str
    start: int  # of the preposition or article before the name, or of the name
    at: int  # of the name
    end: int  # of the name, or of "namespace" or "cluster" after it
    prep: str
    the: bool
    worded: bool  # called a namespace (or a cluster, an environment)


_IN = ("in", "inside", "within", "across", "throughout")
_LEAD = re.compile(
    r"(?:(?<![\w-])(?P<prep>in|inside|within|across|throughout|from|into|on|for|at|to|of|under)\s+)?(?:both\s+|either\s+)?(?P<the>(?:the|our|my|your)\s+)?"
    r"(?:(?P<word>(?:(?<![\w-])(?:namespaces?|ns)|命名空间)\s*[:=：]?\s*|(?<!\S)-n\s+)|(?<![\w-])(?:cluster|environment|env)\s+)?$"
)
_TAIL = re.compile(r"\s*命名空间|\s+(?:namespaces?|ns|clusters?|environments?|env)(?![\w-])")
# What may follow a place in its clause. Another word makes it part of something else ("in the monitoring stack").
_PLACE_ENDS = re.compile(
    r"\s*(?:$|[^\w\s])|\s+(?:with|and|or|but|then|that|which|where|using|from|for|to|as|if|when|so|please|having|holding|containing|because|since|until|while|after|"
    r"before|by|at|on|up|down|out|now|again|today|tonight|tomorrow|asap|first|also|too|only|once|twice|right|is|are|via|per|running|set|called|named|instead|rather|without|"
    r"plus|keeps?|has|\d[\w.%]*|\w+ly)(?![\w-])|\s+[\w./-]+=\S"
)
_PLACE_GOES_ON = re.compile(r"\s+(?:settings?|mode|format|order|config\w*|maps?|values?|state|stage|files?|dashboards?|stack|tier|team)(?![\w=:-])")
_JOINS = re.compile(r"\s*(?:(?:,|/|&|\+|(?<!\w)(?:and|or|plus|then|also|later|as\s+well\s+as))\s*)+(?:(?:in|into|from)\s+)?(?:the\s+)?(?:namespaces?\s+)?")
# Words between a name and a place after which the place is not surely where that object is.
_LEADS_AWAY = frozenset(
    "it its they them their this these those there here we us our you your he she which who whose where what why how that because since as after before during until while when "
    "whenever if unless so due despite following given amid against like unlike than but not never no except without is are was were be been has have had does do did will would "
    "can could should may might must one ones everything anything something nothing everyone".split()
)
_AMOUNT = frozenset("zero two three four five six seven eight nine ten half double latest".split())
_PART = frozenset(
    "image tag key value label labels annotation command args port memory cpu limit limits request requests replica replicas schedule type username password user token url data env name".split()
)
_IS_THERE = re.compile(r"[\s,](?:that|which)\s+(?:is|are|runs?|lives?|sits?)(?:\s+(?:running|deployed|living|located))?\s*$")
# A name after which "ns/name" is an image or a path, not an object.
_IMAGE_LEAD = re.compile(r"(?:(?<![\w-])(?:to|image|images|use|using|with|deploy)|=)\s*$")
_FINE = r"(?:fine|ok|okay|well|good|healthy|normal(?:ly)?|unaffected|not\s+affected|done|untouched)"
# After another instance, or after a place: it is not the one to change ("the one in staging is fine", "stays").
_SETTLED = re.compile(
    rf"(?:\s+(?:one|ones|copy|version|instance))?\s*,?\s+(?:(?:it|that|this|everything)\s+)?(?:(?:already|still)\s+)?(?:(?:is|was|works?|worked|runs|ran)\s+(?:already\s+)?(?:{_FINE}|restarted|deleted)|works?|worked|stays?|remains?|already\s+exists|"
    r"(?:has|have)\s+(?:it|its\s+own|[\w.-]+=\S+))(?![\w-])"
)
_WAS_FINE = re.compile(rf"(?<![\w-])(?:is|was|works?|worked|runs|ran)\s+{_FINE}\s*$")
# Something in the place that uses the object: the object is not there because of it.
_USES_IT = r"\s+(?:(?:still|also|only|no\s+longer|do(?:es)?\s+not|don['’]t|doesn['’]t)\s+)*(?:reads?|uses?|scrapes?|needs?|mounts?|references?|watch(?:es)?|consumes?|calls?|depends?\s+on)\s+(?:it|them|this|that|%s)(?![\w-])"
_IT_IS = re.compile(
    rf"\s*(?:(?:and|so|please|then)\s+)?(?:it|this|that|which|the\s+{_OBJECT})(?:\s+one)?(?:['’]s|\s+(?:is|are|runs?|lives?|sits?|belongs|goes|should\s+(?:be|go)|must\s+(?:be|go)))(?:\s+(?:running|deployed|living|located))?\s+$"
)
_DO_IT = re.compile(r"\s*(?:(?:and|so|please|then)\s+)*(?!see|saw|found|find|had|got|have)[a-z]+\s+(?:it|this|that|them)\s+$")
_STATE = re.compile(
    rf"(?:\s+{_OBJECT})?(?:\s+(?:is|are|keeps?|seems?|looks?|has\s+been)(?:n['’]t|\s+not)?(?:\s+(?:now|still|currently|again|always))?)?\s+(?!{_FINE})(?:\w+ing|\w+ed|crashes|fails|hangs|runs|broken|down|slow|stuck|unhealthy|unready|dead|degraded)\s+$"
)
_SINCE_WHEN = re.compile(r"(?<![\w-])since\s+(?:(?:this|last|yesterday|today|noon|midnight|\d)[\w:.-]*)(?:\s+(?:morning|night|week|evening|afternoon|month))?(?![\w-])")
_LOOSE_NOT = re.compile(
    r"(?<![\w-])(?:because|due|despite|since|after|before|when|while|if|until|unless|as|like|it|its|they|their|which|that|not|never|\w+n['’]t|to\s+(?!\d)[a-z]\w*|"
    r"(?:the|an?|our|some|any)\s+(?:[\w-]+\s+){1,2}$)"
)


def _plain(prompt: str | None) -> str:
    """The request in lower case: a quoted text of several words is data, a quoted word is that word."""
    text = re.sub(r"(?<![\w-])(?:--namespace[=\s]|-n=)", lambda m: "-n".ljust(len(m.group(0))), (prompt or "").lower())
    text = spaced(re.sub(r"[“”「」]", " ", text))
    text = re.sub(r"(?<!\w)([\"'`])(?=[^\"'`\n]*\s)[^\"'`\n]*\1", lambda m: " " * len(m.group(0)), text)
    return re.sub(r"(?<!\w)([\"'`])([\w./-]+)\1", r" \2 ", text)


def _mentions(text: str, known) -> list[_Mention]:
    """Every place the text writes one of the `known` namespaces where a namespace could stand."""
    found = []
    for name in known:
        for m in re.finditer(rf"(?<![a-z0-9_.@-]){re.escape(name.lower())}(?![a-z0-9_-]|[.:@=]\w)", text):
            before = text[max(0, m.start() - 60) : m.start()]
            lead, tail = _LEAD.search(before), _TAIL.match(text, m.end())
            worded = bool(lead.group("word") or tail)
            if before[-1:] in ("=", ":") and not lead.group("word"):
                continue  # a value: "env=staging"
            if name.lower() in NOT_A_PLACE and not lead.group("word"):
                continue  # an ordinary word, unless it is called a namespace
            if before[-1:] == "/" and not any(re.search(rf"(?<![\w./-]){re.escape(k.lower())}/$", before) for k in known):
                continue  # part of a path
            found.append(_Mention(name.lower(), m.start() - (len(before) - lead.start()), m.start(), tail.end() if tail else m.end(), lead.group("prep") or "", bool(lead.group("the")), worded))
    return sorted(found, key=lambda x: (x.at, -x.end))


def _an_amount(word: str) -> bool:
    return any(c.isdigit() for c in word) or "=" in word or word in _AMOUNT


def _leads_to_place(between: str, names) -> bool:
    """Whether the words between an object's name and "in X" leave X the place of that object: what it is set to, a kind,
    an adverb, another of the `names` ("web and api in shop"); not another thing or another statement ("to reach the api")."""
    between = re.sub(r"(?:,\s*)?(?<![\w-])please(?![\w-])(?:\s*,(?=\s*$))?", " ", between)
    between = _IS_THERE.sub("", re.sub(r"^(?:['’]s(?![\w-]))|\([^()]*\)", "", between))
    between = re.sub(r"(?<![\w-])without\s+(?:any\s+)?(?:downtime|outages?|interruptions?|disruptions?)(?![\w-])", " ", between)
    words = between.split()
    if len(words) > 14:
        return False
    bare = [w.strip(",:\"'`[]") for w in words]
    joined = [i for i, w in enumerate(words) if w.endswith((",", ":"))] + ([-1] if between.startswith((",", ":")) else [])
    after = lambda i, n=1: bare[i + n] if i + n < len(bare) else ""  # noqa: E731
    fits = lambda w: _an_amount(w) or w in names  # noqa: E731
    if any(not (fits(after(i)) or (after(i) in ("and", "or", "") and fits(after(i, 2)))) for i in joined):
        return False
    if any(m.group(0).strip() not in (",", ":") for m in _CLAUSE_ENDS.finditer(between)):
        return False
    for i, word in enumerate(bare):
        if not word or _an_amount(word):
            continue
        following = after(i)
        if word == "one" and (re.match(r"(?:replica|pod|instance)", following) or (i and bare[i - 1] in ("to", "by", "with"))):
            continue
        if word in names:
            if i and bare[i - 1] not in ("and", "or", "") and i - 1 not in joined and bare[i - 1] not in names and not re.fullmatch(_OBJECT, bare[i - 1]):
                return False
        elif word in _LEADS_AWAY or (word.endswith("ing") and word not in ("running", "using", "rolling")):
            return False
        elif word in ("the", "a", "an"):
            if not (_an_amount(following) or (following in _PART and after(i, 2)) or _an_amount(after(i, 2))):
                return False
        elif word in ("to", "for", "from", "and", "or"):
            told = word == "to" and i and bare[i - 1] in ("set", "equal", "changed")
            last = word in ("to", "for") and i + 2 == len(bare)
            if not (told or last or fits(following) or following in _PART or (following in ("one", "a", "the"))):
                return False
    return True


def _ends(text: str, m: _Mention) -> bool:
    return _PLACE_ENDS.match(text, m.end) is not None


def _attached_as(text: str, m: _Mention, spots: list[tuple[int, int, int]], names, places) -> int | None:
    """How the object whose mentions are `spots` is spoken of where the place is attached to it (`ASKED`, `TOLD`, `ASIDE`)."""
    kind, is_in = rf"(?:{_OBJECT}[\s/]+)?", m.prep in _IN or m.worded
    for how, start, end in spots:
        if start >= m.end:
            between = text[m.end : start]
            if re.fullmatch(rf"/{kind}", between) and not _IMAGE_LEAD.search(text[max(0, m.at - 20) : m.at]):
                return how  # staging/checkout
            if m.name != "default" and re.fullmatch(rf"['’]s\s+{kind}|\s+{kind}", between) and (m.the or m.worded or between[0] in "'’"):
                return how  # the staging checkout, staging's checkout
            if is_in and re.fullmatch(rf"\s+(?:(?:the|an?)\s+)?(?:new\s+)?{kind}(?:(?:called|named|of|for|with)\s+)?{kind}", between):
                return how  # in staging the checkout deployment
            if (is_in or (m.worded and not m.prep)) and _OPENS.fullmatch(_clause_before(text, m.start, _SENTENCE_ENDS)):
                listed = "|".join(re.escape(p) for p in sorted(places, key=len, reverse=True)) or "(?!)"
                rest = re.sub(rf"^(?:{_JOINS.pattern}(?:{listed})(?![\w-])(?:\s+namespaces?)?)*\s*[,:]", "", between)
                if len(rest) < 160 and not _CLAUSE_ENDS.search(rest) and not any(w in _LEADS_AWAY for w in re.findall(r"[\w-]+", rest)):
                    return how  # in staging, restart checkout
            continue
        if end > m.start or m.start - end > _REACH:
            continue
        between = text[end : m.start]
        opened = re.fullmatch(r"([^()]*)\(\s*(?:i\s+mean\s+)?", between)
        if opened and re.match(r"\s*\)", text[m.end : m.end + 9]):
            if _leads_to_place(opened.group(1), names):
                return how  # checkout (in staging), checkout (staging)
            continue
        if not (is_in or m.prep == "from"):
            continue
        ends = _ends(text, m)
        if re.fullmatch(rf"(?:\s+{_OBJECT})?\s+", between):
            if ends or not (m.the or _PLACE_GOES_ON.match(text, m.end)):
                return how  # checkout in staging
            continue
        if m.prep == "from" and not m.worded:
            continue
        alone = re.match(r"\s*(?:$|[.;!?)]|,?\s*please(?![\w-]))", text[m.end : m.end + 20])
        if re.fullmatch(rf"\s*[,(]\s*(?:i\s+mean\s+)?(?:the\s+one|(?:the|an?)\s+{_OBJECT})\s+", between) and (alone or re.match(r"\s*,", text[m.end : m.end + 9])):
            return how  # checkout, the one in staging
        if not ends:
            continue
        if _STATE.fullmatch(between):
            return how  # checkout keeps crashing in staging
        if how != TOLD:
            listed = between.rstrip().endswith(",")
            if _leads_to_place(between.rstrip()[:-1] if listed else between, names) and (alone or not listed):
                return how  # scale checkout to 5 in staging; scale checkout to 5, in staging
        if m.worded and not _CLAUSE_ENDS.search(between) and not _LOOSE_NOT.search(_SINCE_WHEN.sub(" ", between)) and not any(w in names for w in re.findall(r"[\w.-]+", between)):
            return how  # checkout has 500s since this morning in namespace staging
    return None


_HEADS = re.compile(r"\s*(?::(?=\s)|[–—]|\s-\s)")


def _said_again(text: str, m: _Mention, spots) -> int | None:
    """The same where the place stands in a clause of its own: "It runs in staging.", "Put it in staging.", "Namespace: staging"."""
    clause = _clause_before(text, m.start)
    if m.prep in ("", *_IN) and not clause.strip() and _HEADS.match(text, m.end):
        return ASKED  # staging: restart checkout
    if not _ends(text, m):
        return None
    if m.worded and not clause.strip() and re.match(r"\s*(?:$|[^\w\s])", text[m.end : m.end + 9]):
        return ASKED
    if re.search(r"(?<!\S)-n\s+$", text[max(0, m.at - 9) : m.at]):
        return ASKED
    before = [how for how, _, end in spots if end <= m.start]
    if before and before[-1] != ASIDE and (m.prep in _IN or m.worded) and (_IT_IS.fullmatch(clause) or _DO_IT.fullmatch(clause)):
        return ASKED
    return None


def _elsewhere(text: str, m: _Mention, anchors, names) -> bool:
    """Whether the words say that the place is where another thing is, or that nothing is to be done there."""
    clause, after = _clause_before(text, m.start), text[m.end : m.end + 80]
    if _SETTLED.match(after) or _WAS_FINE.search(clause):
        return True
    if re.match(_USES_IT % "|".join(map(re.escape, anchors)), after):
        return True
    # Beside the name of another object: "it can't reach the api in staging".
    other = re.search(rf"(?<![\w-])([a-z0-9][a-z0-9-]*)(?:\s+{_OBJECT})?\s+$", clause)
    return bool(other and other.group(1) in names and other.group(1) not in anchors)


def _a_place(text: str, m: _Mention, spots) -> bool:
    """Whether a mention that is not attached stands where a place would; "staging" in "it is called staging" does not."""
    if _PLACE_GOES_ON.match(text, m.end) and not m.worded:
        return False
    if m.worded or m.prep in _IN or m.prep in ("from", "into"):
        return True
    if m.prep in ("on", "for", "at"):
        return _ends(text, m)
    if m.prep == "to" and re.search(r"(?<![\w-])(?:moved?|migrated?|relocated?|copied)(?![\w-])", _clause_before(text, m.start)):
        return True
    if re.search(r"[,:]\s*$", text[max(0, m.start - 3) : m.start]) and re.match(r"\s*(?:$|[.;!?])", text[m.end : m.end + 9]):
        return True  # restart checkout, staging
    if re.match(r"\s+(?:one|ones|copy|version|instance)(?![\w-])", text[m.end : m.end + 20]):
        return True
    return any(re.fullmatch(rf"\s+(?:{_OBJECT}\s+)?", text[a:b]) for _, s, e in spots for a, b in ((m.end, s), (e, m.start)) if a < b)


def read_places(prompt: str | None, anchors, known, names=(), moves: bool = False) -> Places:
    """The namespaces the request mentions, for the object it calls by one of the `anchors` (a name, or a kind where all of
    it is meant). `known`: the cluster's namespaces; one the request calls a namespace counts without being one. `names`:
    the names of objects, which are no places in a list; `moves`: "to" leads to a place too ("add app-config to staging")."""
    text = _plain(prompt)
    anchors = {a.lower() for a in anchors if a}
    names = {n.lower() for n in names} | anchors
    words = {k for k in {n.lower() for n in known} | stated_namespaces(text) if k in text}
    spots = sorted((spot for a in anchors for spot in named_at(text, a, names)), key=lambda s: s[1])
    taken = {start for _, start, _ in spots}
    how_at: dict[str, set] = {}
    last: tuple[_Mention, object] | None = None
    for m in _mentions(text, words):
        if m.at in taken and not m.worded and m.prep not in _IN:
            continue  # the object itself
        others = [s for s in spots if s[1] != m.at]
        if moves and m.prep in ("to", "into") and _ends(text, m):
            m = m._replace(prep="in")
        clause = _clause_before(text, m.start)
        if not m.prep and (_BESIDE_CJK.search(text[max(0, m.at - 9) : m.at].rstrip()[-1:]) or _BESIDE_CJK.match(text[m.at + len(m.name) :][:9].lstrip())):
            how = _place_in_chinese(text, m, anchors, names, words)
            if how == "unclear" and not others and m.worded:
                how = ASKED
        elif last and _JOINS.fullmatch(text[last[0].end : m.at]) and m.name not in anchors and not _elsewhere(text, m, anchors, names):
            how = last[1] if _ends(text, m) else None
        elif _left_alone(clause, names, text[m.end : m.end + 90]):
            how = ASIDE
        else:
            how = _attached_as(text, m, others, names, words) or _said_again(text, m, others)
            if how is None and not others and m.worded:
                how = ASKED  # the object is not called by its name
            if how is None and _elsewhere(text, m, anchors, names):
                how = ASIDE
        if how is None:
            how = "unclear" if _a_place(text, m, others) else None
        last = (m, how)
        if how is not None:
            how_at.setdefault(m.name, set()).add(how)
    asked = {n for n, how in how_at.items() if ASKED in how}
    told = {n for n, how in how_at.items() if TOLD in how} - asked
    unclear = {n for n, how in how_at.items() if "unclear" in how} - asked - told
    if told and not asked:
        # "checkout in staging is down, restart it" says where; beside "Restart checkout." it may only tell of another.
        if any(how == ASKED for how, _, _ in spots):
            unclear, told = unclear | told, set()
        asked, told = told, set()
    return Places(frozenset(asked), frozenset(unclear), frozenset(set(how_at) - asked - unclear))


_MAY_BE_A_PLACE = re.compile(
    rf"(?<![\w-])(?:in|inside|within|across|throughout|from|into|on|for|at)\s+(?:both\s+)?(?:(?:the|our|my|your)\s+)?(?:(?:cluster|namespaces?|ns)\s+)?(?P<a>{_NAME})(?![\w-]|\.\w)"
    rf"|(?<![\w./-])(?P<b>{_NAME})(?:/(?=[a-z])|['’]s\s|\s+(?:cluster|environment|env|namespace|ns|one|copy|version)(?![\w-]))"
    rf"|(?:(?<![\w-])(?:namespaces?|ns)\s*[:=]?\s*|(?<!\S)-n\s+|命名空间\s*[:：]?\s*)(?P<e>{_NAME})(?![\w-])"
    rf"|[{_CJK}，。；：！？（、]\s*(?P<f>{_NAME})(?![\w-])|(?<![\w./-])(?P<g>{_NAME})\s*(?=[{_CJK}，。；：！？）、]|:\s|[–—]|\s-\s)"
    rf"|(?:,|:|/|&|(?<![\w-])(?:and|then|plus))\s*(?:in\s+)?(?:the\s+)?(?P<c>{_NAME})(?![\w-]|\.\w)|\(\s*(?P<d>{_NAME})\s*\)"
)


_OPENS = re.compile(r"\s*(?:(?:please|then|and|so|now|also|ok|hi|hello|kubectl|(?:can|could|would)\s+you)[,\s]+)*")


def place_words(prompt: str | None, anchors, moves: bool = False) -> set[str]:
    """The words of the request that `read_places` would read as places, were they namespaces of the cluster."""
    text = _plain(prompt)
    found = {w for m in _MAY_BE_A_PLACE.finditer(text) for w in m.groups() if w}
    lead = r"(?:(?:to|into)\s+)?" if moves else ""
    for anchor in anchors:
        name = re.escape((anchor or "").lower())
        # The first word of a clause is what to do, not where.
        found |= {m.group(1) for m in re.finditer(rf"(?<![\w./-])({_NAME})\s+(?:{_OBJECT}[\s/]+)?{name}(?![\w-])", text) if not _OPENS.fullmatch(_clause_before(text, m.start()))}
        beside = re.finditer(rf"(?<![\w-]){name}\s+(?:{_OBJECT}\s+)?{lead}({_NAME})(?![\w-])", text)
        found |= {m.group(1) for m in beside if not _PLACE_ENDS.match(" " + m.group(1))}
    skip = {(a or "").lower() for a in anchors}
    return {w for w in found if w not in NOT_A_PLACE and w not in skip and not w.isdigit() and not re.fullmatch(_OBJECT, w)}
