"""Typed actions planned as exact operations.

The kubectl convenience commands (label, annotate, taint, set env, set serviceaccount, set selector, set subject,
autoscale, expose, run, debug, and scale for a kind with a `scale` subresource that is not a Deployment or
StatefulSet) are typed actions: code decides from the request's own words whether one is asked for (`accepts`),
checks every value the model extracted against the request (`stated`), reads the object, refuses what cannot be
done, was not stated or would change nothing, rates what it would do (`risks`), and computes the exact operations.

The request-level actions planned from the request alone (`delete`, the `create_*` generators, `certificate_approve`
/ `certificate_deny`, through `request_level.RequestAction`) are planned the same way.

From there they share the generic layer's machinery, which does the rest for any operation: the operations go
through `dry_run_operations` (checked against API discovery, a mask marker or an unshowable credential refused,
dry-run, each target's uid and generation recorded, the guardrail facts and `operations_display` built), and the
proposal carries them sealed (`tools/sealing.py`): operations, snapshot, targets, `created_at` and what the action's
own check reads. An approval runs through `kube_operations.apply`, the one apply path of every proposal of sealed
operations: the seal opened and compared with what was shown, the drift check, uid-bound writes, a check of each
target afterwards, rollouts watched, then the action's own check of the result (`check`).
"""

import asyncio
import re
import time

from common.capabilities_base import StepContext

from ..stepkit import cluster_message, finish, options, refusal
from ..tools import operations, persistence, policy, rollout, sealing
from ..tools.client import clean_value
from ..tools.redact import bounded
from ..tools.request_places import Places, place_words, read_places
from . import kube_operations
from .base import ActionSpec


class Refuse(Exception):
    """Raised while planning: nothing is proposed, and the message says why ("Nothing was proposed." is added unless
    it says so already)."""


class NotCovered(Exception):
    """Raised while planning a request-level action: the request states something the action has no field for, so it goes
    the generic way, which can write it. The message says what, for the log of a test or a debugger."""


def default_namespace(ctx: StepContext) -> str | None:
    """The namespace a request that names none is about: the planner's `namespace` param, else the caller's default."""
    return ctx.params.get("namespace") or options(ctx).get("namespace")


def stated(prompt: str | None, text) -> bool:
    """Whether the request writes `text` verbatim, not as part of a longer word or name."""
    if not isinstance(text, (str, int)) or isinstance(text, bool) or not str(text).strip():
        return False
    # kubectl forms count: "pod/web-1", "--name=web", "--serviceaccount=shop:reader".
    return re.search(rf"(?<![\w.@-]){re.escape(str(text).strip())}(?![\w/@%-]|\.\w)", prompt or "") is not None


def extraction_fields(fragments: list[str], known: str = "") -> str:
    """The `extract_fields` fragments of the offered actions as one fragment, each field once: a field already in
    `known` (the extraction's own fields) or in an earlier fragment is left out."""
    seen = set(re.findall(r'"(\w+)":', known))
    out = []
    for fragment in fragments:
        depth, quoted, start = 0, False, 0
        for i, char in enumerate(fragment + ","):
            if char == '"' and fragment[i - 1 : i] != "\\":
                quoted = not quoted
            elif not quoted and char in "[{(":
                depth += 1
            elif not quoted and char in "]})":
                depth -= 1
            elif not quoted and char == "," and depth == 0:
                piece = fragment[start:i].strip()
                start = i + 1
                name = re.match(r'"(\w+)":', piece)
                if piece and (not name or name.group(1) not in seen):
                    out.append(piece)
                    if name:
                        seen.add(name.group(1))
    return "".join(f"{piece}, " for piece in out)


def stated_word(prompt: str | None, text) -> bool:
    """`stated`, ignoring case: for words such as an effect or a type (NoSchedule, LoadBalancer)."""
    if not isinstance(text, str) or not text.strip():
        return False
    return re.search(rf"(?i)(?<![\w-]){re.escape(text.strip())}(?![\w-])", prompt or "") is not None


def written_beside(prompt: str | None, key: str, value, noun: str = "") -> bool:
    """Whether the request writes `value` as the value of `key`: `policy.labelled` ("key=value", "key to value"), also
    with the word for what the key is after it ("the owner annotation to alice"; `noun`, a pattern), or "key team and
    value payments". A value written beside another key is not this one's."""
    text, k = prompt or "", re.escape(str(key))
    if noun:
        text = re.sub(rf"(?i)(?<![\w./-])({k})\s+(?:{noun})\b", r"\1", text)
    if policy.labelled(text, (key,), value):
        return True
    if value is None or not str(value).strip():
        return False
    v = re.escape(str(value).strip())
    return re.search(rf"(?i)(?<![\w./-]){k}[\"'`]?\s*,?\s+(?:and\s+)?(?:with\s+)?(?:the\s+|a\s+|its\s+)?value\s+(?:of\s+|to\s+|is\s+)?"
                     rf"(?:(?-i:{v})(?![\w/@%-]|\.\w)|(?P<quote>[\"'`])(?-i:{v})(?P=quote))", text) is not None


# ---------------------------------------------------------------- the namespace a request is about


_EVERY_NAMESPACE = re.compile(
    r"(?i:\b(?:all|every|each|any)\s+(?:of\s+)?(?:(?:the|our|my|other)\s+)?namespaces?\b|\bcluster[\s-]?wide\b"
    r"|\b(?:across|throughout|over)\s+(?:the|our|this)\s+cluster\b|\b(?:whole|entire)\s+cluster\b|(?<!\S)--all-namespaces\b)|(?<!\S)-A(?!\S|\s+\d)"
    r"|(?:所有|每个|全部)(?:的)?命名空间|整个集群"
)
# Words that stand where a namespace's name would and are none.
_NO_NAME = frozenset("current target same new right correct specified given relevant own".split())


def _said(prompt: str | None, without=()) -> str:
    """The request less the command it gives (what follows " -- ", and the texts of `without`), whose own flags name no
    namespace of the request; a quoted word is that word."""
    text = re.split(r"\s--\s", prompt or "", maxsplit=1)[0]
    for given in without:
        if given:
            text = re.sub(rf"(?<!\S){re.escape(given)}(?![\w-])", " ", text)
    return re.sub(r"([\"'`])([\w.-]+)\1", r"\2", text)


def every_namespace(prompt: str | None, without=()) -> bool:
    """Whether the request is about more than one namespace without naming them: "in every namespace", "cluster-wide",
    "--all-namespaces"."""
    return _EVERY_NAMESPACE.search(_said(prompt, without)) is not None


async def said_namespaces(ctx: StepContext, given: str = "", names=(), others=(), without=()) -> Places:
    """What the request says of the namespace of the objects `names` (`tools/request_places.py`). The cluster's namespaces are
    listed only for a place that is neither `given` nor the default; without the list, no other place counts. The parameters
    are `request_namespace`'s."""
    text = _said(ctx.prompt, without)
    known = {n for n in (given, default_namespace(ctx)) if n}
    if place_words(text, names, moves=True) - known - set(others) - _NO_NAME:
        try:
            known |= set(await ctx.tool("namespace_names")() or [])
        except Exception:  # noqa: BLE001 — without the list, a place is not known to be a namespace
            pass
    return read_places(text, names, known, moves=True).without({*others, *_NO_NAME})


async def request_namespace(ctx: StepContext, given, resolved: str | None = None, names=(), others=(), without=(), said: Places | None = None) -> str | None:
    """The namespace of a change planned from the request: the one the request attaches to its object, else the one the
    model read (`given`, as written), else the `resolved` object's, else the default. A change is never made in a namespace that
    was only guessed: with several attached, one the model read differently, or one mentioned that may or may not be meant,
    it is a `Refuse`. `names`: the objects, or their kind where all of it is meant; `others`: namespaces the model read as
    something else's (a Secret copied from); `without`: the command the request gives; `said`: what `said_namespaces` answered."""
    given = str(given or "").strip()
    if given and not stated(ctx.prompt or "", given):
        raise Refuse(f"Namespace {given} is not written in the request.")
    places = said if said is not None else await said_namespaces(ctx, given, names, others, without)
    default = default_namespace(ctx) or resolved
    if len(places.attached) > 1:
        raise Refuse(f"The request names more than one namespace ({', '.join(sorted(places.attached))}) and which of them this change is for is not clear.")
    if places.attached:
        named = next(iter(places.attached))
        if given and given != named:
            raise Refuse(f"The request names namespace {named}, not {given}, for this change.")
        return named
    if places.unclear - {default}:
        # The model's reading counts when the default says the same, or when there is neither a default nor another namespace.
        if given and (given == default or (not default and places.unclear == {given})):
            return given
        raise Refuse(f"The request speaks of {', '.join(sorted(places.unclear))}, and whether this change is for that namespace is not clear. "
                     "Nothing was proposed. Say it beside the object, as \"in namespace <name>\".")
    if given and given not in places.aside:
        return given
    # What is unclear is the default itself, or nothing.
    return resolved or default_namespace(ctx)


# ---------------------------------------------------------------- names a request leaves out

_DECIDES = r"(?:delete|remove|destroy|purge|drop|wipe|touch|change|modify|approve|deny|reject|include)"
_DECIDING = r"(?:deleting|removing|destroying|purging|dropping|touching|changing|modifying|approving|denying|rejecting|including)"
# What the words that leave out are: each is an instruction only where _is_instruction says so.
_LEAVES_OUT = re.compile(
    rf"(?i)(?<![\w-])(?:(?P<never>(?:do\s+not|don['’]?t|never|(?:must|should|shall)\s+not|mustn['’]?t|shouldn['’]?t)\s+(?:(?:want\s+(?:you\s+)?to|under\s+any\s+circumstances|you\s+dare(?:\s+to)?|ever|also|just)\s+)?{_DECIDES})"
    rf"|(?P<without>without\s+{_DECIDING}|keeping|leaving|skipping|sparing)"
    r"|(?P<except>except(?:ing)?|excluding|exclude|(?:with\s+the\s+)?exception\s+of|other\s+than|apart\s+from|aside\s+from|besides)"
    r"|(?P<keep>keep|leave|skip|spare|retain|preserve)|(?P<not>not|never)|(?P<but>but))(?![\w-])"
    r"|(?P<chinese>除了|保留|不要(?:删除|删|动)|别(?:删除|删|动))"
)
# Where an instruction starts: a sentence, a clause, or after a word that joins one or asks for it.
_INSTRUCTS = re.compile(r"(?i)(?:^|[.;:,!?()\n–—]|\s-|(?<![\w-])(?:and|but|please|then|also|so|however|must|should|shall|always|just|otherwise|"
                        r"(?:other\s+than|apart\s+from|aside\s+from|besides|beyond|except(?:\s+for)?)\s+(?:that|this|those|these|it|them)))\s*$")
_WANTS = re.compile(r"(?i)(?<![\w-])(?:want|need|have|sure|like|remember|careful)\s+(?:you\s+)?to\s*$|\brather\s*$")
_NEGATED = re.compile(r"(?i)(?:\bnot|n['’]t|\bdont|\bnever|\bno)\s+(?:\w+\s+){0,4}$")
# "Nobody should keep x", "no reason x should stay": said of nobody, up to a word that starts an instruction of its own.
_OF_NOBODY = re.compile(
    r"(?i)(?:\b(?:nobody|no\s?one|none|nothing|neither|no)|(?:\bnot|n['’]t)\s+(?:think|believe|see\s+why|know\s+why))(?![\w-])(?:(?!\b(?:and|but|so|please|then|just)\b)[^.;,:\n])*$"
)
# "Nothing but x", "do not delete anything other than x": x is what is meant.
_NOTHING_ELSE = re.compile(rf"(?i)\b(?:nothing|none)\b|(?:\bnot|n['’]t|\bdont|\bnever)\s+(?:want\s+(?:you\s+)?to\s+)?{_DECIDES}\b")
_ASKS_DECISION = re.compile(rf"(?i)(?<![\w-])(?:{_DECIDES}|clean\s+up|clear|get\s+rid)(?![\w-])")
# "The job deleted everything except x" tells what happened.
_TOLD = re.compile(r"(?i)\b(?:deleted|removed|cleaned(?:\s+up)?|purged|dropped|wiped|approved|denied|rejected)\s+(?:all|every\w*|the|most|any\w*|some|its|our|my)\b")
_NO_JOINER = re.compile(r"(?i)(?:(?<![\w-])(?:is|are|was|were|be|been|am|do|does|did|can|could|will|would|may|might|has|have|had|if|why|whether)|\w['’]s)\s*$")


def _is_instruction(m: re.Match, before: str, after: str) -> bool:
    """Whether the words found (`m` of `_LEAVES_OUT`) tell the agent to leave alone what follows them. `before`: the text
    before them; `after`: the text behind the names that follow them."""
    sentence = re.split(r"[.;!?](?=\s)|\n", before)[-1]
    clause = re.split(r"[,:](?=\s)", sentence)[-1]
    if m.group("never") or m.group("keep"):
        if m.group("never") and re.search(r"(?i)\bwant\b|^(?:must|should|shall)", m.group(0)):
            return True
        if m.group("keep") and (_OF_NOBODY.search(clause) or re.match(r"(?i)\s+(?:out\s+of|from|away)\b", after)):
            return False
        return bool(_INSTRUCTS.search(before) or (_WANTS.search(clause) and not _NEGATED.search(clause)))
    if m.group("chinese"):
        return not re.search(r"(?:不要|不用|不必|无需|不需要|没必要)\s*$", clause)
    if m.group("without"):
        return _ASKS_DECISION.search(sentence) is not None
    if m.group("not"):
        return not _NO_JOINER.search(clause)
    if m.group("but"):
        whole = re.search(r"(?i)\b(?:all|every\w*|each|any\w*)\b[^.;,:\n]*$", clause)
        # "Every pod is fine but configmap x is stale": another statement begins.
        told = _TOLD.search(sentence) and not _ASKS_DECISION.search(sentence)
        return bool(whole) and not told and not _NOTHING_ELSE.search(clause) and not re.match(
            r"(?i)(?:\s+(?:in|from)\s+(?:the\s+)?[\w-]+(?:\s+namespace)?)?\s+(?:is|are|was|were|still|has|have|exists?|needs?|should|must|can|failed)\b", after)
    if _NOTHING_ELSE.search(clause) or (not sentence.strip() and re.match(r"(?i)[^.;\n]{0,40}\b(?:nothing|no\s+other)\b", after)):
        return False
    return not (_TOLD.search(sentence) and not _ASKS_DECISION.search(sentence))


def left_out(prompt: str | None, names: list[str], kind: str, elsewhere=()) -> tuple[list[str], list[str]]:
    """`(left, unclear)` of `names`: those the request tells the agent to leave alone ("all except x", "x but not y",
    "keep y", "do not delete y", "y must stay"), and those it names outside such words too, so that what it wants is
    not clear. What somebody else did or did not do ("the job did not delete x") and a double negative ("no need to
    keep x", "nothing but x") leave nothing out. `elsewhere`: other namespaces, whose object of that name is another
    one ("x must stay in team-a")."""
    text = prompt or ""
    if not names:
        return [], []
    word = operations.kind_name(kind).lower()
    letters = r"[\s-]?".join(re.escape(c) for c in (re.sub(r"(?:ies|y|e?s)$", "", word) if len(word) > 3 else word))
    any_name = "|".join(re.escape(n) for n in sorted(names, key=len, reverse=True))
    end = r"(?![\w/-]|\.\w)"
    # Between the words that leave out and the name stand only articles, the kind and other names.
    item = re.compile(rf"[\s,:(]*[\"'`]?(?:(?P<name>{any_name})|(?i:the|an?|ones?|only|for|to|any|called|named|objects?|requests?|and|or|nor|{letters}(?:y|ies|e?s)?)){end}[\"'`]?")
    place = re.compile(rf"(?i)\s+(?:in|from)\s+(?:the\s+)?(?:namespace\s+)?(?:{'|'.join(map(re.escape, sorted(elsewhere)))}){end}") if elsewhere else None
    excluded: dict[str, set[int]] = {}
    for m in _LEAVES_OUT.finditer(text):
        at, found = m.end(), []
        while i := item.match(text, at):
            if i.group("name"):
                found.append((i.group("name"), i.start("name")))
            at = i.end()
            if i.group("name") and not re.match(r"\s*(?:,|and\b|or\b|nor\b|&)", text[at : at + 40]):
                break
        if not found or (place and place.match(text, at)):
            continue
        if _is_instruction(m, text[max(0, m.start() - 300) : m.start()], text[at : at + 120]):
            for name, start in found:
                excluded.setdefault(name, set()).add(start)
    stays = re.compile(
        rf"(?<![\w./-])(?P<name>{any_name}){end}[\"'`]?\s+(?i:(?:should|must|has\s+to|needs\s+to|is\s+to)\s+(?:stay|remain|be\s+(?:kept|left|spared)|"
        rf"not\s+be\s+(?:deleted|removed|touched|changed|approved|denied|rejected))|stays|(?:is|are)\s+(?:excluded|excepted))\b")
    for m in stays.finditer(text):
        if not (place and place.match(text, m.end())) and not _OF_NOBODY.search(text[max(0, m.start() - 300) : m.start()]):
            excluded.setdefault(m.group("name"), set()).add(m.start("name"))
    left = [n for n in names if n in excluded]
    said = {n: sum(1 for m in re.finditer(rf"(?<![\w.-])(?<!\w/){re.escape(n)}{end}", text)) for n in left}
    return left, [n for n in left if said[n] > len(excluded[n])]


# ---------------------------------------------------------------- what a request says besides what it asks for

_ASIDE = re.compile(
    r"(?i)(?:\b(?:in\s+order\s+)?to\s+(?:check|test|see|look|find|debug|inspect|verify|measure|reach|curl|ping|call|connect|talk|troubleshoot|investigate|watch|monitor|reproduce|"
    r"validate|query|access|probe|diagnose|compare|read|try|figure|understand|confirm|examine|explore|benchmark|resolve|help|make\s+sure|avoid|prevent)\b"
    r"|\bso\s+(?:that\s+)?(?:i|we|you|they|it|its|he|she|the|our|my|your|all|each|any|clients?|users?|people|nothing)\b"
    r"|\b(?:because|since|instead\s+of|rather\s+than|in\s+case)\b)"
    r"(?:(?!,\s|\s(?:with|and\s+(?:set|give|add|mount|use|limit|label|annotate))\b)(?:[^.;\n]|\.(?=\S)))*"
)
_PAST = re.compile(
    r"(?i)\b(?:was|were|had|did|didn['’]t|used\s+to|previously|formerly|yesterday|ago|already|last\s+(?:time|night|week|month)|expired|crashed|failed|died)\b"
    r"|\b(?:the|our|my|that|this)\s+(?!quota|pod|container|deployment|cronjob|job|service|object)\w+\s+(?:has|have|runs?|uses?)\s"
)
_ASKS_CHANGE = re.compile(r"(?i)(?<![\w-])(?:create|run|start|launch|spin|expose|make|add|set|give|issue|generate|mint|deploy|label|annotate|use|limit|mount)(?![\w-])")


def asked_text(prompt: str | None) -> str:
    """The request less what it says besides what it asks for: why ("to check the memory usage", "so that ...",
    "because ..."), and what was or is so already ("the old one expired 2 days ago")."""
    text = _ASIDE.sub(" ", prompt or "")
    parts = re.split(r"((?:[.;!?](?=\s|$)|,(?=\s)|[\n()])\s*)", text)
    return "".join(" " if i % 2 == 0 and _PAST.search(part) and not _ASKS_CHANGE.search(part) else part for i, part in enumerate(parts))


# Words that may stand between a change verb and what it changes ("add the team=a label", "set the owner annotation"): up
# to three, none of which starts another part of the sentence ("delete the pods with label app=x" is not about a label).
NAMED = (
    r"(?:(?!(?:with|by|whose|having|that|which|where|matching|for|in|from|of|on|to|and|or|me|us)\b)[\w./:=@-]+\s+){0,3}?"
)


_DNS_LABEL = re.compile(r"[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?")
_DNS_SUBDOMAIN = re.compile(r"(?=.{1,253}$)[a-z0-9]([-a-z0-9]*[a-z0-9])?(\.[a-z0-9]([-a-z0-9]*[a-z0-9])?)*")
_QUALIFIED_NAME = re.compile(r"[A-Za-z0-9]([-A-Za-z0-9_.]{0,61}[A-Za-z0-9])?")
_LABEL_VALUE = re.compile(r"([A-Za-z0-9]([-A-Za-z0-9_.]{0,61}[A-Za-z0-9])?)?")


def dns_label(name) -> bool:
    return isinstance(name, str) and _DNS_LABEL.fullmatch(name) is not None


def dns_subdomain(name) -> bool:
    return isinstance(name, str) and _DNS_SUBDOMAIN.fullmatch(name) is not None


def qualified_key(key) -> bool:
    """A label, annotation or taint key: an optional DNS-subdomain prefix and "/", then a name of up to 63 characters."""
    if not isinstance(key, str) or not key:
        return False
    prefix, _, name = key.rpartition("/")
    return (not prefix or dns_subdomain(prefix)) and _QUALIFIED_NAME.fullmatch(name) is not None


def label_value(value) -> bool:
    return isinstance(value, str) and _LABEL_VALUE.fullmatch(value) is not None


def shown(value, key: str = "value") -> str:
    """A value the request supplied, as people are shown it: through the client's scrubbing, under its key (a value
    under a key such as `api-token` is never shown)."""
    return str(clean_value({key: value}).get(key))


def ref(kind: str, namespace: str | None, name: str | None) -> str:
    return f"{kind} {namespace}/{name}" if namespace else f"{kind} {name}"


# ---------------------------------------------------------------- reads (sanitized, through kube_read)


async def read(ctx: StepContext, kind: str, namespace: str | None, name: str, api_version: str | None = None, subresource: str | None = None) -> dict | None:
    """One object, sanitized; None when it does not exist. Any other answer the API gives is a `Refuse`."""
    request = {"verb": "get", "kind": kind, "namespace": namespace, "name": name}
    if api_version:
        request["apiVersion"] = api_version
    if subresource:
        request["subresource"] = subresource
    answer = await ctx.tool("kube_read")(request)
    if "error" in answer:
        if "HTTP 404" in str(answer["error"]):
            return None
        raise Refuse(f"{ref(kind, namespace, name)} could not be read: {answer['error']}")
    return answer.get("object") or {}


async def listing(ctx: StepContext, kind: str, namespace: str | None = None, field_selector: str | None = None, quiet: bool = False,
                  label_selector: str | None = None) -> list[dict]:
    """Every object of one kind, sanitized (`list_objects`, paged). More than one listing holds is a `Refuse`: what a
    change does to them is never judged from part of them. `quiet`: a kind the cluster does not serve or the agent
    may not list is an empty list (an optional kind such as a KEDA ScaledObject)."""
    request = {"kind": kind, "namespace": namespace}
    if field_selector:
        request["fieldSelector"] = field_selector
    if label_selector:
        request["labelSelector"] = label_selector
    answer = await ctx.tool("list_objects")(request)
    if "error" in answer:
        if quiet:
            return []
        raise Refuse(f"the {kind} objects could not be listed: {answer['error']}")
    if answer.get("incomplete"):
        where = f" in namespace {namespace}" if namespace else ""
        raise Refuse(f"More than {len(answer.get('items') or [])} {kind} objects match{where}, more than this change can be checked against.")
    return list(answer.get("items") or [])


# The object fields of an extraction, for an action whose object the request names.
OBJECT_FIELDS = (
    '"kind": "<kind of the object the request names, as written, or null>", "api_version": "<only when the request gives one>", '
    '"namespace": "<namespace as written in the request, or null>", "name": "<object name exactly as written in the request, or null>", '
)


# kubectl's short names of the kinds these actions take, beside each kind's own name and plural.
_SHORT_NAMES = {"Deployment": ("deploy",), "StatefulSet": ("sts",), "DaemonSet": ("ds",), "ReplicaSet": ("rs",), "ConfigMap": ("cm",),
                "Service": ("svc",), "Namespace": ("ns",), "PersistentVolumeClaim": ("pvc",),
                "ServiceAccount": ("sa",), "CronJob": ("cj",), "HorizontalPodAutoscaler": ("hpa",), "Ingress": ("ing",)}


def _written_kinds(text: str | None, kind: str | None, plural_only: bool = False) -> set[str]:
    """How `text` writes the kind `kind`, as it is or as its plural (`plural_only`: as its plural), in any case, as
    one word or as several: "config map", "config-map" and "ConfigMaps" all write ConfigMap, whichever of them the model
    copied out."""
    word = operations.kind_name(kind or "")
    if not word:
        return set()
    if len(word) > 3 and re.search(r"(?i)[^s]s$", word):
        # A kind given as its plural ("pods", "networkpolicies") is that kind; "sts" and "ns" are short names.
        word = re.sub(r"(?i)ie$", "y", word[:-1])
    stem, plural = (word[:-1], "ies" if plural_only else "(?:y|ies)") if word.lower().endswith("y") else (word, "e?s" if plural_only else "(?:e?s)?")
    letters = r"[\s-]?".join(re.escape(c) for c in stem)
    # "cluster role x" names a ClusterRole, not a Role.
    not_after = r"(?<!cluster[\s-])" if re.match(r"(?i)role|issuer", word) else ""
    return {m.group(0) for m in re.finditer(rf"(?i)(?<![\w.-]){not_after}{letters}{plural}(?![\w-])", text or "")}


def writes_kind(text: str | None, kind: str | None, plural_only: bool = False) -> bool:
    """Whether `text` writes the kind `kind`, as `_written_kinds` finds it."""
    return bool(_written_kinds(text, kind, plural_only))


def kind_phrases(text: str | None, kind: str | None) -> set[str]:
    """The words by which `text` writes the kind, in lower case."""
    return {w.lower() for w in _written_kinds(text, kind)}


def kind_words(kind: str | None) -> tuple[str, ...]:
    """How a request may write a kind: its name, its plural, kubectl's short name."""
    if not kind:
        return ()
    return (kind, kind.lower() + ("es" if kind.lower().endswith("s") else "s"), *_SHORT_NAMES.get(kind, ()))


async def named_object(ctx: StepContext, target: dict, params: dict, default_kind: str | None = None) -> tuple[dict, dict]:
    """`(object, where)` of the object the change is about: the resolved one (`target` with a kind and name), or the
    one the request names (`params`: kind, namespace, name, each as written in the request). A kind the model gives
    must be written in the request, unless the object it names is the resolved one. `where` holds kind (as the API
    server names it), apiVersion, namespace and name."""
    prompt = ctx.prompt
    resolved = bool(target.get("kind") and target.get("name"))
    kind = params.get("kind") or (target.get("kind") if resolved else None) or default_kind
    if (default_kind and kind != default_kind and not any(writes_kind(prompt, w) for w in kind_words(kind))
            and any(writes_kind(prompt, w) for w in kind_words(default_kind))):
        # "set the selector of service web-svc": the request writes the one kind this action takes and not the kind the
        # model wrote or the workload it was resolved to (Deployment web). The resolved workload is then not the object, so
        # its name is not taken without the request writing it.
        kind = default_kind
        resolved = resolved and target.get("kind") == kind
    name = params.get("name") or (target.get("name") if resolved else None)
    if resolved and name == target.get("name") and params.get("namespace") in (None, "", target.get("namespace")):
        namespace = target.get("namespace") or default_namespace(ctx)
    else:
        if every_namespace(prompt):
            raise NotCovered("an object in every namespace")
        asked = params.get("namespace")
        of = [name] if isinstance(name, str) and name else ()
        if asked and asked == target.get("namespace") and not stated(prompt, asked):
            # The model repeated the resolved workload's namespace, which the request does not write.
            said = await said_namespaces(ctx, asked, of)
            if said.attached and asked not in said.attached:
                raise Refuse(f"The request names namespace {', '.join(sorted(said.attached))}, not {asked}, for this change.")
            namespace = await request_namespace(ctx, None, asked, said=said) if said.unclear else asked
        else:
            namespace = await request_namespace(ctx, asked, target.get("namespace"), names=of)
    if not isinstance(kind, str) or not kind.strip():
        raise Refuse("The request does not say what kind of object to change.")
    if not isinstance(name, str) or not name.strip():
        raise Refuse(f"The request does not name the {kind} to change.")
    if not (resolved and name == target.get("name")) and not stated(prompt, name):
        raise Refuse(f"The request does not name the {kind} {name!r} as written.")
    if params.get("namespace") and params["namespace"] != target.get("namespace") and not stated(prompt, params["namespace"]):
        raise Refuse(f"The request does not name the namespace {params['namespace']!r} as written.")
    api_version = params.get("api_version") if isinstance(params.get("api_version"), str) and stated(prompt, params["api_version"]) else None
    request = {"verb": "get", "kind": kind, "namespace": namespace, "name": name, **({"apiVersion": api_version} if api_version else {})}
    answer = await ctx.tool("kube_read")(request)
    joined = operations.kind_name(kind)
    if "error" in answer and "HTTP" not in str(answer["error"]) and joined != kind.strip():
        # A kind written as separate words ("config map"), as the API server names it.
        answer = await ctx.tool("kube_read")({**request, "kind": joined})
    if "error" in answer:
        error = str(answer["error"])
        if "HTTP 404" in error:
            raise Refuse(f"{ref(kind, namespace, name)} does not exist.")
        if "and namespace" in error:
            raise Refuse(f"The request does not say which namespace the {kind} {name} is in.")
        raise Refuse(f"{kind} {name} could not be read: {error}")
    obj = answer.get("object") or {}
    asked = params.get("kind")
    if (isinstance(asked, str) and asked.strip() and not writes_kind(prompt, asked) and not any(writes_kind(prompt, w) for w in kind_words(obj.get("kind")))
            and not (resolved and (obj.get("kind") or asked) == target.get("kind"))):
        # A kind the model wrote that the request does not: only the resolved object itself may be named so.
        raise Refuse(f"The request does not name a {asked}: it does not write that kind, and {ref(obj.get('kind') or asked, namespace, name)} is not the object it was resolved to.")
    where = {
        "kind": obj.get("kind") or kind,
        "apiVersion": obj.get("apiVersion") or api_version,
        "namespace": meta(obj).get("namespace"),
        "name": meta(obj).get("name") or name,
    }
    return obj, where


def operation(where: dict, verb: str, body, patch_type: str | None = None, subresource: str | None = None) -> dict:
    """A generic operation on the object `where` names."""
    op = {"verb": verb, "kind": where["kind"], "name": where["name"], "body": body}
    if where.get("apiVersion"):
        op["apiVersion"] = where["apiVersion"]
    if where.get("namespace"):
        op["namespace"] = where["namespace"]
    if patch_type:
        op["patch_type"] = patch_type
    if subresource:
        op["subresource"] = subresource
    return op


def meta(obj: dict) -> dict:
    return obj.get("metadata") or {}


def controller_of(obj: dict) -> dict | None:
    return next((o for o in meta(obj).get("ownerReferences") or [] if o.get("controller")), None)


def selects(selector: dict | None, labels: dict) -> bool:
    """Whether a label selector (`matchLabels` and `matchExpressions`, or a Service's plain map) selects `labels`.
    An empty selector selects nothing here: no object this module looks at uses one to mean everything."""
    if not selector:
        return False
    if "matchLabels" not in selector and "matchExpressions" not in selector:
        return all(labels.get(k) == v for k, v in selector.items())
    if not selector.get("matchLabels") and not selector.get("matchExpressions"):
        return False
    if any(labels.get(k) != v for k, v in (selector.get("matchLabels") or {}).items()):
        return False
    for expr in selector.get("matchExpressions") or []:
        key, op, values = expr.get("key"), expr.get("operator"), expr.get("values") or []
        if op == "In" and labels.get(key) not in values:
            return False
        if op == "NotIn" and key in labels and labels[key] in values:
            return False
        if op == "Exists" and key not in labels:
            return False
        if op == "DoesNotExist" and key in labels:
            return False
    return True


def pod_spec_path(kind: str) -> tuple[str, ...]:
    """Where a kind keeps the pod spec its pods are made from."""
    if kind == "CronJob":
        return ("spec", "jobTemplate", "spec", "template", "spec")
    if kind == "Pod":
        return ("spec",)
    return ("spec", "template", "spec")


def nested(obj: dict, path: tuple[str, ...]) -> dict:
    for key in path:
        obj = (obj or {}).get(key) or {}
    return obj


def wrap(path: tuple[str, ...], value: dict) -> dict:
    for key in reversed(path):
        value = {key: value}
    return value


# ---------------------------------------------------------------- the spec


class PlannedAction(ActionSpec):
    """A typed action planned as exact operations. A subclass writes `plan_request(ctx, target, params)` (raise
    `Refuse`, or return the plan, see `propose`) and, as it needs:

    - `verbs`: every API verb its operations use (a proposal or a sealed copy with another one is refused);
    - `check(ctx, sealed, verification, deadline)`: its own check of the result after each target was re-read, from
      the sealed copy (`sealed["check"]` holds what the plan put under `check`): an HPA that can scale, a pod that
      runs, a Service with endpoints, the objects a delete removed gone;
    - `in_place(ops, observed)`: whether the cluster shows its operations applied (True), not applied (False) or
      cannot tell (None, the default). A retried attempt that finds them applied verifies instead of reporting that an
      earlier attempt may have applied part of it, and a first operation that broke off on a target found exactly as
      proposed and not applied is refused (nothing changed) instead of reported unknown;
    - `in_place_is_own`: True when `in_place` reads a mark only this proposal's own write leaves (a CSR condition with
      its reason and time). Otherwise a retried attempt that finds the result in place reports `partially_applied` (an
      earlier attempt or someone else may have done it), and `retry_before_write` should be False, so an attempt that failed before sending is not retried into
      that doubt;
    - `sealed_drift(ops, snapshot, observed)`: what else about the targets refuses an approval, beside the uid,
      generation, content and selector matches `kube_operations` compares (a CSR's conditions);
    - `approval_drift(ctx, sealed, observed)` (async): the same for what must be read from the cluster again when the
      approval is applied (an autoscaler that now scales the target).
    """

    # Offered on a resolved workload or node through the typed branch of propose_change; request-level otherwise.
    workload_kinds: tuple[str, ...] = ()
    target_kinds: tuple[str, ...] = ()
    # The longest `check` may wait, inside what is left of the step; None: `kube_operations.MAX_CHECK_SECONDS`.
    max_check_seconds: float | None = None
    in_place_is_own: bool = False
    # Its operations write only fields an unrelated spec change leaves alone (labels, annotations, a scale's replica
    # count): on a first attempt another generation is not drift, and the fields it writes are compared instead, as
    # they were when proposed (the plan's `objects`) and as they are now. `touched_words` names them in a refusal.
    generation_free: bool = False
    touched_words: str = "fields"

    def planned_for(self, kind: str) -> bool:
        return True

    async def plan_request(self, ctx: StepContext, target: dict, params: dict) -> dict:
        raise NotImplementedError

    async def propose_request(self, ctx: StepContext, target: dict, change: dict) -> dict | None:
        return await propose(ctx, self, target, change.get("params") or {})

    async def check(self, ctx: StepContext, sealed: dict, verification: dict, deadline: float) -> dict | None:
        return None

    def in_place(self, ops: list[dict], observed: list[dict]) -> bool | None:
        return None

    async def approval_drift(self, ctx: StepContext, sealed: dict, observed: list[dict]) -> list[str]:
        """What else, read from the cluster when the approval is applied, refuses it like drift (an autoscaler that now
        scales the target): one line per finding, none by default. `sealed` is the opened seal, `observed` each
        target as it is now."""
        return []

    def sealed_drift(self, ops: list[dict], snapshot: dict, observed: list[dict]) -> list[str]:
        then = snapshot.get("touched")
        if not then:
            return []
        changes = []
        for op, was, now in zip(ops, then, observed):
            if was and now.get("exists") and touched(op, now.get("object") or {}) != was:
                changes.append(f"the {self.touched_words} this change sets on {ref(op['kind'], op.get('namespace'), op.get('name'))} changed since the proposal")
        return changes


def _at(obj, path: tuple[str, ...]):
    for key in path:
        if not isinstance(obj, dict):
            return None
        obj = obj.get(key)
    return obj


def touched(op: dict, obj: dict) -> str:
    """A keyed fingerprint (never the values: the snapshot is shown to people) of the fields `op` writes, as `obj`
    holds them."""
    paths = operations.written_paths(op, obj) or []
    return operations.fingerprint({"touched": {"/".join(p): _at(obj, p) for p in paths}})


def _target_ref(op: dict) -> dict:
    # A delete-collection's target has no name: its selector stands in for it.
    name = op.get("name") or ((op.get("options") or {}).get("labelSelector")) or "all"
    return {"kind": op["kind"], "namespace": op.get("namespace"), "name": name}


async def propose(ctx: StepContext, spec, target: dict, params: dict) -> dict | None:
    """Plan, dry-run and seal one planned action. The plan is a dict:

    - `operations`: the generic operations (`tools/operations.py` shape), computed in code;
    - `action_name`, `before`, `after`: what people read (no value that is never shown); `after` may be a function of
      the dry-run result (a create shows the object as the dry run returned it);
    - `risks` (`{level, message}`), `notes`, `risk_tier` (the action's own floor), `reversible`,
      `touches_secrets`, `touches_agent_itself`: added to what the generic layer finds;
    - `check`: what the action's own check of the result reads (sealed, and shown with the proposal);
    - `target`: the object the change is about, when it is not the first operation's;
    - `fields`: the action's own fields of the proposal (a delete's propagation, a create's `replace`);
    - `snapshot`: facts sealed beside the generic snapshot, for the action's `sealed_drift`;
    - `objects`: the object each operation writes, as read while planning (a `generation_free` action's fields are
      fingerprinted from it);
    - `gitops`: `{labels, annotations, nothing_to_persist}` of the object, for its GitOps owner. An owned object
      adds a medium risk that the next reconcile undoes the change, and the proposal carries `ownership`,
      `drift_notice` and `persistence`.

    A plan of `{"result": ...}` is a finished proposal or refusal from elsewhere (a workload's pod goes to
    `delete_pod`), returned as it is; None, there or for a plan that raises `NotCovered`, sends the request the generic
    way."""
    try:
        plan = await spec.plan_request(ctx, target or {}, params or {})
    except Refuse as exc:
        text = str(exc)
        return refusal(text if "othing was proposed" in text else f"{text} Nothing was proposed.", asked_for=spec.name)
    except NotCovered:
        return None
    if "result" in plan:
        return plan["result"]
    foreign = sorted({op["verb"] for op in plan["operations"]} - set(spec.verbs))
    if foreign:
        raise ValueError(f"{spec.name} planned {', '.join(foreign)}, which its verbs do not declare")
    if not sealing.available():
        return kube_operations.sealing_missing()
    checked, refused = await kube_operations.dry_run(ctx, plan["operations"], asked_for=spec.name)
    if refused:
        return refused
    check = plan.get("check") or {}
    facts = dict(plan.get("snapshot") or {})
    if spec.generation_free and plan.get("objects"):
        facts["touched"] = [touched(op, obj) for op, obj in zip(checked["operations"], plan["objects"])]
    seal, refused = kube_operations.sealed_fields(checked, facts, check)
    if refused:
        return refused
    exact = checked["operations"]
    risks = [*(plan.get("risks") or []), *checked["risks"]]
    tier = operations.raise_tier(checked["risk_tier"], plan.get("risk_tier") or "low")
    notes = [*(plan.get("notes") or []), *kube_operations.dry_run_notes(checked, "the API does not declare a dry run for it, or it cannot be one")]
    owner = {}
    gitops = plan.get("gitops")
    if gitops is not None:
        chain = await ctx.tool("get_flux_chain")(gitops.get("labels") or {}, gitops.get("annotations") or {})
        ownership = chain.get("ownership") or {}
        notice = spec.lifetime_notice(ownership, chain)
        if ownership.get("class") not in (None, "unowned"):
            risks.append({"level": "medium", "message": notice})
        owner = {"ownership": chain.get("ownership"), "drift_notice": notice,
                 "persistence": persistence.build_hint(chain, [], nothing_to_persist=gitops.get("nothing_to_persist") or "Nothing to persist.")}
    for risk in risks:
        tier = operations.raise_tier(tier, risk.get("level") or "low")
    about = plan.get("target") or _target_ref(exact[0])
    pending_action = {
        **(plan.get("fields") or {}),
        "id": seal["id"],
        "action": spec.name,
        "kubernetes_change": True,
        "action_name": plan["action_name"],
        "namespace": about.get("namespace"),
        "deployment": about.get("name") if about.get("kind") == "Deployment" else None,
        "target": about,
        "targets": checked["targets"],
        "verbs": sorted({op["verb"] for op in exact}),
        "categories": checked["categories"],
        "risk_tier": tier,
        "reversible": bool(checked["reversible"] and spec.reversible and plan.get("reversible", True)),
        "touches_agent_itself": bool(checked["touches_agent_itself"] or plan.get("touches_agent_itself")),
        "touches_secrets": bool(checked["touches_secrets"] or plan.get("touches_secrets")),
        "before": plan.get("before"),
        "after": plan["after"](checked) if callable(plan.get("after")) else plan.get("after"),
        "risks": risks,
        "notes": notes,
        "operations_display": checked["operations_display"],
        "dry_run": checked["dry_run"],
        "check": check,
        **owner,
        "created_at": seal["created_at"],
        "snapshot": seal["snapshot"],
        "sealed_operations": seal["sealed_operations"],
        "operations_digest": seal["operations_digest"],
    }
    return finish({"pending_action": pending_action, "requires_approval": True})


# ---------------------------------------------------------------- checks of the result


async def check_endpoints(ctx: StepContext, namespace: str, service: str, pods: int, deadline: float) -> dict:
    """Whether a Service has a ready endpoint (its EndpointSlices), waited for until `deadline`. `pods`: how many pods
    its selector matched when it was proposed (none: nothing to wait for)."""
    if not pods:
        return {"status": "succeeded", "ready_endpoints": 0, "detail": "No pod matched the selector when this was proposed, as the proposal said."}

    async def probe():
        slices = await listing(ctx, "EndpointSlice", namespace, quiet=True, label_selector=f"kubernetes.io/service-name={service}")
        ready = sum(1 for s in slices for e in s.get("endpoints") or [] if (e.get("conditions") or {}).get("ready") is not False)
        return ready > 0, ready

    ok, ready = await wait_for(deadline, probe)
    if ok:
        return {"status": "succeeded", "ready_endpoints": ready}
    return {"status": "applied_unverified", "ready_endpoints": ready,
            "detail": f"Service {service} had no ready endpoint when the check ended, though {pods} pod(s) matched its selector."}


# A container waiting for one of these reasons does not get further without a change.
FAILING_REASONS = ("ImagePullBackOff", "ErrImagePull", "InvalidImageName", "CrashLoopBackOff", "CreateContainerConfigError", "CreateContainerError", "RunContainerError")


async def check_pod(ctx: StepContext, namespace: str, name: str, deadline: float, ephemeral: str | None = None) -> dict:
    """Whether a pod (or one of its ephemeral containers) runs, waited for until `deadline`: `succeeded` once it runs
    (or a pod has completed, or an ephemeral container exited 0), `new_pods_failing` with the reason when it waits for
    one of `FAILING_REASONS`, failed, or an ephemeral container exited non-zero, `in_progress` when it is still
    starting."""

    async def probe():
        pod = await read(ctx, "Pod", namespace, name)
        if pod is None:
            return True, {"status": "applied_unverified", "detail": f"Pod {namespace}/{name} was not found after the change."}
        status = pod.get("status") or {}
        statuses = status.get("ephemeralContainerStatuses" if ephemeral else "containerStatuses") or []
        if ephemeral:
            statuses = [s for s in statuses if s.get("name") == ephemeral]
        waiting = [(s.get("name"), (s.get("state") or {}).get("waiting", {}).get("reason")) for s in statuses if (s.get("state") or {}).get("waiting")]
        failing = [(n, r) for n, r in waiting if r in FAILING_REASONS]
        if failing:
            return True, {"status": "new_pods_failing", "phase": status.get("phase"), "failing": [{"container": n, "reason": r} for n, r in failing]}
        if ephemeral:
            if any((s.get("state") or {}).get("running") for s in statuses):
                return True, {"status": "succeeded", "container": ephemeral}
            ended = next(((s.get("state") or {})["terminated"] for s in statuses if (s.get("state") or {}).get("terminated")), None)
            if ended is not None:
                return True, _ended(ephemeral, ended)
            return False, {"status": "in_progress", "detail": f"Ephemeral container {ephemeral} was not running yet when the check ended."}
        phase = status.get("phase")
        if phase in ("Running", "Succeeded"):
            return True, {"status": "succeeded", "phase": phase}
        if phase == "Failed":
            return True, {"status": "new_pods_failing", "phase": phase, "reason": status.get("reason")}
        return False, {"status": "in_progress", "phase": phase, "detail": f"Pod {namespace}/{name} was {phase or 'not scheduled'} when the check ended."}

    _done, outcome = await wait_for(deadline, probe)
    return outcome


def _ended(container: str, terminated: dict) -> dict:
    """The outcome of an ephemeral container that already ran and exited (a short command, or one that failed to
    start): `succeeded` with exit code 0, else `new_pods_failing` with its reason and the kubelet's message."""
    code, reason = terminated.get("exitCode"), terminated.get("reason")
    # The container's own text: fenced as untrusted, and kept out of the detail.
    message = cluster_message(bounded(str(clean_value(terminated.get("message"))), 500)) if terminated.get("message") else None
    detail = f"Ephemeral container {container} ran and exited ({reason or 'no reason given'}, exit code {code})."
    if code == 0:
        return {"status": "succeeded", "container": container, "exit_code": code, "reason": reason, "detail": detail}
    return {"status": "new_pods_failing", "failing": [{"container": container, "reason": reason, "exit_code": code, **({"message": message} if message else {})}],
            "detail": detail}


async def wait_for(deadline: float, probe):
    """Call `probe()` (async; `(done, value)`) until it is done or the deadline passes: `(done, value)` of the last call."""
    while True:
        done, value = await probe()
        if done or time.monotonic() >= deadline:
            return done, value
        await asyncio.sleep(max(0.0, min(rollout.POLL_SECONDS, deadline - time.monotonic())))
