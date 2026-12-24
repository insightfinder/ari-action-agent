"""Turns the request into a concrete workload — a Deployment, StatefulSet,
DaemonSet or CronJob — (or a namespace/cluster scope for a health check).

The answer must exist in the cluster: a workload the model names that is
not in the live list is discarded, never passed on. When a single
workload name appears verbatim in the request, it is used without asking
the model at all. When the match is genuinely ambiguous, candidates are
returned instead of a guess — a wrong target becomes a wrong proposal.

A Deployment resolves to `{"scope": "deployment", namespace, name}`, as it
always has; a StatefulSet, DaemonSet or CronJob to `{"scope": "workload",
"kind", namespace, name}`. A node named verbatim (its full name or
the part before the first dot, e.g. `ip-10-1-21-112`) resolves to
`{"scope": "node", "kind": "Node", "name"}` only when the usual resolution
finds no workload (or only the whole cluster): on-call prompts quote node names
from findings while asking about a workload. A node is looked at (check_health) and
changed by the node actions (cordon, uncordon, drain) or a generic operation.

A request to resize a disk (`policy.asks_disk_size_change`) that names a PVC verbatim resolves to
`{"scope": "pvc", "kind": "PersistentVolumeClaim", namespace, name}` before anything else (2026-11-26): a chart
often names its Deployment and its PVC alike. Only then; a health question about the same name stays with the
workload.

A request to reconcile, suspend or resume a Flux object (`policy.asks_flux_reconcile` and its siblings) that names
it verbatim with the word for its kind next to the name ("helmrelease podinfo", "ks/apps", "the fleet git
repository"), or with the word "flux", resolves to `{"scope": "flux", "kind", namespace, name}` next, by code
alone: a chart's HelmRelease and Deployment are often named alike. Several matching objects come back as
candidates. Any other request that names the same name resolves to the workload.
"""

import asyncio
import dataclasses
import json
import re

from common.capabilities_base import StepContext
from common.llm_json import extract

from ..stepkit import finish, options, request_only, request_text, scrubbed_errors, whole_text
from ..tools import policy
from ..tools.request_places import ASIDE, NAMED_KIND, Places, name_clauses_meet, named_at, names_namespace, namespace_mentions, place_words, read_places, spaced, stated_namespaces

_SENTINEL = "RESOLUTION_JSON:"
_MAX_CANDIDATES = 300
_SYSTEM = (
    "You map a request about a Kubernetes cluster onto the workloads (Deployments, StatefulSets, DaemonSets, "
    "CronJobs) "
    "that actually exist. You never invent a namespace or workload name: every value you return must appear in "
    "the list you are given. If more than one workload plausibly matches, say so instead of choosing."
)


def _mentioned(prompt: str, deployments: list[dict]) -> list[dict]:
    text = prompt.lower()
    hits = []
    for d in deployments:
        name = (d.get("name") or "").lower()
        if name and re.search(rf"(?<![\w-]){re.escape(name)}(?![\w-])", text):
            hits.append(d)
    return hits


# Kubernetes' safe-encoding alphabet: a Deployment's pods are `<deployment>-<pod-template-hash>-<suffix>`.
_GENERATED = "[bcdfghjklmnpqrstvwxz2456789]"


# A pod's name after its workload's: `<deployment>-<pod-template-hash>-<suffix>`, `<statefulset>-<ordinal>`,
# `<daemonset>-<suffix>`, `<cronjob>-<scheduled minute>-<suffix>` (a scheduled run's pod).
_POD_SUFFIX = {
    "Deployment": rf"-{_GENERATED}{{6,10}}-{_GENERATED}{{5}}",
    "StatefulSet": r"-\d+",
    "DaemonSet": rf"-{_GENERATED}{{5}}",
    "CronJob": rf"-\d{{8,}}-{_GENERATED}{{5}}",
}


def _pods_mentioned(prompt: str, workloads: list[dict]) -> list[dict]:
    """Workloads one of whose pods the request names verbatim ("resize pod checkout-7d9f5c6b8-x2k4q")."""
    text = prompt.lower()
    hits = []
    for d in workloads:
        name = (d.get("name") or "").lower()
        pattern = rf"(?<![\w-]){re.escape(name)}{_POD_SUFFIX[d.get('kind') or 'Deployment']}(?![\w-])"
        if name and re.search(pattern, text):
            hits.append(d)
    return hits


# Words a request uses around a workload's name that are not part of it ("the web deployment").
_FILLER = frozenset(
    "the a an this that my our your its their deployment deployments deploy statefulset statefulsets sts daemonset "
    "daemonsets ds cronjob cronjobs job workload workloads app apps application service pod pods in of for on to "
    "namespace ns".split()
)


def quote_fits(quote, prompt: str, workloads: list[dict], ignore: set | frozenset = frozenset()) -> list[dict] | None:
    """The workloads the words the model quoted from the request fit: every word of the quote, filler aside, is part
    of the workload's name or namespace. None when the quote is not in the request or has no word of its own."""
    if not isinstance(quote, str) or not quote.strip() or quote.strip().lower() not in prompt.lower():
        return None
    words = [w for w in re.findall(r"[a-z0-9][a-z0-9-]*", quote.lower()) if w not in _FILLER and w not in ignore]
    if not words:
        return None
    # A word that is a workload's whole name names that workload ("e2e-slowstart", not also "e2e-slowstart-liveness").
    exact = [w for w in workloads if (w.get("name") or "").lower() in words]
    if exact:
        return exact
    return [
        w for w in workloads
        if all(x in (w.get("name") or "").lower() or x in (w.get("namespace") or "").lower() for x in words)
    ]


def _fitting(quote, name, prompt: str, workloads: list[dict], namespaces: set, default_ns: str | None) -> list[dict]:
    """The workloads a name the model gave, which the cluster does not have, could stand for: those the words it quoted
    (else that name, when the request says it) fit, in the namespace the request names, if any."""
    # A namespace the request names as such is where to look, not part of the workload's name.
    stated = stated_namespaces(prompt, namespaces)
    places = stated | {n for n in namespaces if _only_as_place(prompt, n, namespaces)}
    fitting = quote_fits(quote, prompt, workloads, places)
    if fitting is None:
        fitting = quote_fits(name, prompt, workloads, places)
    if not fitting:
        return []
    return _prefer_namespace([w for w in fitting if not stated or w["namespace"] in stated], prompt, default_ns)


_KIND_WORD = r"(?:deployment|statefulset|daemonset|cronjob)s?"
_BESIDE_KIND = re.compile(rf"(?i)\b([a-z0-9][a-z0-9-]*)\s+{_KIND_WORD}\b|\b{_KIND_WORD}\s+([a-z0-9][a-z0-9-]*)\b")


def _kind_word_fits(prompt: str, workloads: list[dict], namespaces: set, default_ns: str | None) -> list[dict]:
    """The workloads a word written beside a workload kind ("the web deployment", "deployment web") fits, when no
    workload has that word as its whole name."""
    hits: list[dict] = []
    for m in _BESIDE_KIND.finditer(prompt):
        word = (m.group(1) or m.group(2) or "").lower()
        if not word or word in _FILLER or any(w["name"].lower() == word for w in workloads):
            continue
        hits += [w for w in _fitting(word, None, prompt, workloads, namespaces, default_ns) if w not in hits]
    return hits


def _only_as_namespace(prompt: str, name: str, namespaces: set) -> bool:
    """Whether `name` is a namespace that the request says only as a namespace ("in namespace shop", and again in
    the coordinator's context section as "Namespace: shop")."""
    said = {m.start() for m in re.finditer(rf"(?<![\w-]){re.escape(name.lower())}(?![\w-])", prompt.lower())}
    return name in namespaces and bool(said) and said == namespace_mentions(prompt, name)


def _place_mentions(prompt: str, name: str) -> set[int]:
    """Where the prompt says `name` as a place ("in shop", "across the whole shop", "the shop cluster", as a caller that
    takes the namespace for the cluster writes it): the offsets of the name."""
    n = re.escape(name.lower())
    patterns = (
        rf"(?<![\w-])(?:in|from|across|throughout)\s+(?:the\s+)?(?:(?:entire|whole)\s+)?(?P<name>{n})(?![\w-])",
        rf"(?<![\w-])(?P<name>{n})\s+cluster(?![\w-])",
        rf"(?<![\w-])cluster\s+(?P<name>{n})(?![\w-])",
    )
    text = prompt.lower()
    return {m.start("name") for p in patterns for m in re.finditer(p, text)}


def _only_as_place(prompt: str, name: str, namespaces: set) -> bool:
    """Whether `name` is a namespace that the request says only as a place, with or without the word namespace
    ("everything in shop", "restart checkout in shop"): perhaps the namespace, perhaps a workload named like it."""
    said = {m.start() for m in re.finditer(rf"(?<![\w-]){re.escape(name.lower())}(?![\w-])", prompt.lower())}
    return name in namespaces and bool(said) and said <= namespace_mentions(prompt, name) | _place_mentions(prompt, name)


def _only_where_another_is(prompt: str, w: dict, others: list[dict], namespaces: set) -> bool:
    """Whether the request says `w`'s name only as the place of another workload it names: "restart checkout in shop"
    beside a Deployment shop in namespace shop is about checkout."""
    name = w["name"]
    return any(o is not w and o["namespace"] == name for o in others) and _only_as_place(prompt, name, namespaces)


def _label(w: dict) -> str:
    """How a workload is shown to the model: `namespace/name` for a Deployment, plus the kind for
    the others."""
    text = f"{w['namespace']}/{w['name']}"
    return text if (w.get("kind") or "Deployment") == "Deployment" else f"{text} ({w['kind']})"


def _resolution(w: dict) -> dict:
    if (w.get("kind") or "Deployment") == "Deployment":
        return {"scope": "deployment", "namespace": w["namespace"], "name": w["name"]}
    return {"scope": "workload", "kind": w["kind"], "namespace": w["namespace"], "name": w["name"]}


def _prefer_namespace(hits: list[dict], prompt: str, default_ns: str | None, cluster: set[str] | frozenset = frozenset(), names=()) -> list[dict]:
    """The hits in the namespace the request names, else in the caller's default. A place attached to a name chooses among
    the hits of that name only, and the default does not stand in for it. `cluster`: its namespaces; `names`: the objects'."""
    if len(hits) <= 1:
        return hits
    cluster = {*cluster, *(h["namespace"] for h in hits if h.get("namespace"))}
    attached = {h["name"]: _places_of(prompt, h, cluster, names).attached for h in hits}
    # "container app in deployment checkout in namespace shop": one hit there, of the names said together.
    named = [
        h for h in hits
        if h.get("namespace") in attached[h["name"]]
        and (names_namespace(prompt, h["namespace"]) or re.search(rf"(?<![\w-]){re.escape(h['namespace'].lower())}/{re.escape(h['name'].lower())}(?![\w-])", prompt.lower()))
    ]
    if len(named) == 1 and all(name_clauses_meet(prompt, named[0]["name"], h["name"]) for h in hits):
        return named
    narrowed = [
        h for h in hits
        if h["namespace"] in attached[h["name"]] or not any(o["name"] == h["name"] and o["namespace"] in attached[h["name"]] for o in hits)
    ]
    if len(narrowed) == 1:
        return narrowed
    if default_ns:
        in_default = [h for h in hits if h.get("namespace") == default_ns]
        if len(in_default) == 1 and attached[in_default[0]["name"]] <= {default_ns}:
            return in_default
    return narrowed


def _called(prompt: str, w: dict) -> set[str]:
    """The words by which the request names the workload: its name, else its pods' names."""
    if _mentioned(prompt, [w]):
        return {w["name"].lower()}
    pattern = rf"(?<![\w-]){re.escape(w['name'].lower())}{_POD_SUFFIX.get(w.get('kind') or 'Deployment', '(?!)')}(?![\w-])"
    return set(re.findall(pattern, prompt.lower()))


def _places_of(prompt: str, w: dict, cluster: set[str] | frozenset, names=(), said: str | None = None) -> Places:
    """What the request says of the namespace of `w`, called `said` when not by its name. A workload whose name is said only
    as a place is that workload ("the memory limit of container app in shop"), not a namespace."""
    places = read_places(prompt, {said} if said else _called(prompt, w), cluster, names)
    own = w["name"].lower()
    return places.without({own}) if own in places.attached and _only_as_place(prompt, own, {own}) and not names_namespace(prompt, own) else places


async def _cluster_namespaces(ctx: StepContext, namespaces: set[str], words: set[str]) -> set[str]:
    """`namespaces`, and the cluster's other ones when one of the `words` the request writes as a place may be one of them."""
    if words <= namespaces:
        return namespaces
    try:
        return namespaces | set(await ctx.tool("namespace_names")() or [])
    except Exception:  # noqa: BLE001 — without the list, only the namespaces that have workloads are known
        return namespaces


def _where(w: dict) -> str:
    return f"{w.get('kind') or 'Deployment'} {w['name']} is in namespace {w['namespace']}"


def _elsewhere(prompt: str, found: list[dict], cluster: set[str] | frozenset = frozenset(), names=(), said: str | None = None) -> dict | None:
    """No resolution when the request names a namespace and what it matches (`found`, `{kind, namespace, name}` each)
    lives in others: a request about `checkout` in namespace staging is not about the `checkout` in shop. `not_there`
    says so to a change. The others as in `_places_of`."""
    if not found or any(not w.get("namespace") for w in found):
        return None
    stated = [_places_of(prompt, w, cluster, names, said).attached if w.get("name") else frozenset() for w in found]
    if any(not places or w["namespace"] in places for w, places in zip(found, stated)):
        return None
    named = sorted(frozenset().union(*stated))
    reasoning = f"the request names namespace {', '.join(named)}, but {'; '.join(_where(w) for w in found[:20])}"
    return finish(
        {
            "resolution": None,
            "candidates": [],
            "reasoning": reasoning,
            "not_there": {
                "reason": reasoning[0].upper() + reasoning[1:] + ".",
                "namespace": named[0] if len(named) == 1 and named[0] in cluster else None,
                "workloads": [{"kind": w.get("kind") or "Deployment", "namespace": w["namespace"], "name": w["name"]} for w in found],
            },
        }
    )


def _unclear_namespace(prompt: str, chosen: dict, workloads: list[dict], cluster: set[str] | frozenset, names, said: str | None = None) -> dict:
    """What a change is told when several namespaces have the workload and the request mentions one without saying clearly
    that it is this one's (`unclear_namespace` of the result). A read goes on with the workload that was found."""
    same = [w for w in workloads if w["name"] == chosen["name"]]
    places = _places_of(prompt, chosen, cluster, names, said)
    if len({w["namespace"] for w in same}) < 2 or places.attached == {chosen["namespace"]} or places.unclear | places.attached <= {chosen["namespace"]}:
        return {}
    spoken = ", ".join(sorted(places.unclear | places.attached))
    return {
        "unclear_namespace": {
            "reason": f"The request also speaks of {spoken}, and which namespace's {chosen['name']} it is about is not clear; say it as \"{chosen['name']} in namespace <name>\".",
            "namespace": None,
            "workloads": [{"kind": w.get("kind") or "Deployment", "namespace": w["namespace"], "name": w["name"]} for w in same],
        }
    }


# Before the word deployment: it is an event ("since the last deployment redis is crashing").
_AN_EVENT = re.compile(r"(?<![\w-])(?:last|latest|recent|previous|earlier|failed|after|since|during|before|until|\w+['’]s)\s+(?:(?:the|a|last|latest|recent)\s+)*$")
_EVENT_ENDS = re.compile(r"\s+(?:failed|finished|succeeded|completed|broke|went|happened|started|ran|took|last|yesterday)(?![\w-])")


def _stated_kinds(prompt: str, name: str, names) -> set[str]:
    """The workload kinds the request calls `name` where it asks about it: the word right before it ("statefulset redis",
    "sts/redis"), else right after it ("the redis statefulset"), unless that word belongs to the next of the workloads'
    `names` ("redis, statefulset db"). "deploy" is a verb too: a kind only in "deploy/checkout"."""
    text = prompt.lower()
    spots = named_at(text, name, names)
    best = min((how for how, _, _ in spots), default=ASIDE)
    before, after = set(), set()
    for start, end in ((s, e) for how, s, e in spots if how == best != ASIDE):
        lead = text[max(0, start - 80) : start]
        for kind, words in NAMED_KIND.items():
            slashed = f"{words}|deploy" if kind == "Deployment" else words
            if re.search(rf"(?<![\w-])(?:{slashed})(?:\.apps)?\s*[/:]\s*[\"'`]?$", lead):
                before.add(kind)
            m = re.search(rf"(?<![\w-])(?:{words})(?:\.apps)?\s+(?:(?:called|named)\s+)?[\"'`]?$", lead)
            if m and not (kind == "Deployment" and _AN_EVENT.search(lead[: m.start()])):
                before.add(kind)
            m = re.compile(rf"[\"'`]?\s+(?P<word>{words})(?![\w-])").match(text, end)
            # A plural stands for several names of any kind ("the checkout and db deployments").
            if not m or re.search(r"(?:set|deployment|job)s$", m.group("word")) or (kind == "Deployment" and _EVENT_ENDS.match(text, m.end())):
                continue
            following = re.compile(r"\s*[/:]?\s*[\"'`]?([a-z0-9][a-z0-9-]*)").match(text, m.end())
            if not (following and following.group(1) in names):
                after.add(kind)
    return before or after


def _other_kind(stated: set[str], w: dict) -> dict | None:
    """What a change is told when the request calls the workload a kind it is not (`other_kind` of the result)."""
    kind = w.get("kind") or "Deployment"
    if not stated or kind in stated:
        return None
    named = " or ".join(sorted(stated))
    return {
        "reason": f"The request names a {named}, but {w['namespace']}/{w['name']} is a {kind}.",
        "namespace": w["namespace"],
        "workloads": [{"kind": kind, "namespace": w["namespace"], "name": w["name"]}],
    }


def _shortlist(prompt: str, deployments: list[dict], default_ns: str | None) -> list[dict]:
    words = {w for w in re.findall(r"[a-z0-9][a-z0-9-]{2,}", prompt.lower())}
    scored = []
    for d in deployments:
        name = (d.get("name") or "").lower()
        score = sum(1 for w in words if w in name)
        if d.get("namespace") == default_ns:
            score += 0.5
        if score:
            scored.append((score, d))
    scored.sort(key=lambda s: -s[0])
    shortlist = [d for _, d in scored[:_MAX_CANDIDATES]]
    if not shortlist and default_ns:
        shortlist = [d for d in deployments if d.get("namespace") == default_ns][:_MAX_CANDIDATES]
    return shortlist


def _nodes_mentioned(prompt: str, nodes: list[dict]) -> list[dict]:
    text = prompt.lower()
    hits = []
    for n in nodes:
        name = (n.get("name") or "").lower()
        short = name.split(".", 1)[0]
        if name and any(re.search(rf"(?<![\w.-]){re.escape(form)}(?![\w-]|\.\w)", text) for form in {name, short}):
            hits.append(n)
    return hits


def _node_resolution(node: dict, reasoning: str) -> dict:
    return finish(
        {"resolution": {"scope": "node", "kind": "Node", "namespace": None, "name": node["name"]}, "candidates": [], "reasoning": reasoning}
    )


# How far from the PVC's name the disk word may stand: "the disk of X", "pvc X", "X 这个 pvc".
_DISK_WORD_REACH = 12


def _pvcs_mentioned(prompt: str, pvcs: list[dict]) -> list[dict]:
    """PVCs named verbatim next to a disk word ("pvc X", "the disk of X", "X 的磁盘"): a chart's Deployment and
    PVC often share a name, and only the disk word says which one is meant."""
    text = prompt.lower()
    hits = []
    for p in pvcs:
        name = (p.get("name") or "").lower()
        for m in re.finditer(rf"(?<![\w-]){re.escape(name)}(?![\w-])", text) if name else ():
            if policy.names_disk(text[max(0, m.start() - _DISK_WORD_REACH) : m.end() + _DISK_WORD_REACH].replace(name, " ")):
                hits.append(p)
                break
    return hits


async def _pvc_resolution(ctx: StepContext, default_ns: str | None) -> dict | None:
    """A request to resize a disk that names a PVC verbatim is about that PVC, even when a Deployment has the
    same name (a chart's `prometheus-server` Deployment and PVC)."""
    if not policy.names_disk(ctx.prompt):
        return None
    try:
        pvcs = await ctx.tool("list_pvcs")(None)
    except Exception:  # noqa: BLE001 — only decides whether a PVC is meant; workloads are resolved without it
        return None
    named = _pvcs_mentioned(ctx.prompt, pvcs)
    cluster = await _cluster_namespaces(ctx, {p["namespace"] for p in pvcs}, place_words(ctx.prompt, {p["name"] for p in named}) if named else set())
    hits = _prefer_namespace(named, ctx.prompt, default_ns, cluster)
    # Judged without the PVC names and namespaces: `redis-data-redis-replicas-0` or namespace `memory-db` does not
    # make it a request about replicas or memory.
    if not hits or not policy.asks_disk_size_change(ctx.prompt, [n for h in hits for n in (h["name"], h["namespace"])]):
        return None
    elsewhere = _elsewhere(ctx.prompt, [{**h, "kind": "PersistentVolumeClaim"} for h in hits], cluster)
    if elsewhere:
        return elsewhere
    if len(hits) == 1:
        return finish(
            {
                "resolution": {"scope": "pvc", "kind": "PersistentVolumeClaim", "namespace": hits[0]["namespace"], "name": hits[0]["name"]},
                "candidates": [],
                "reasoning": "a request to resize a disk names this PVC verbatim",
            }
        )
    if hits:
        return finish(
            {
                "resolution": None,
                "candidates": [f"{h['namespace']}/{h['name']} (PersistentVolumeClaim)" for h in hits],
                "reasoning": "several PVCs of this name; name the namespace",
            }
        )
    return None


# Words that name each Flux kind, as people and the flux CLI write them ("helmrelease", "hr/podinfo", "source git").
_FLUX_KIND_WORDS = {
    "HelmRelease": r"helm\s*releases?",
    "Kustomization": r"kustomizations?",
    "GitRepository": r"git\s*repositor(?:y|ies)|gitrepos?|source\s+git",
    "HelmRepository": r"helm\s*repositor(?:y|ies)|helmrepos?|source\s+helm",
    "HelmChart": r"helm\s*charts?|source\s+chart",
    "OCIRepository": r"oci\s*repositor(?:y|ies)|ocirepos?|source\s+oci",
    "Bucket": r"buckets?|source\s+bucket",
}
_FLUX_WORDS = {kind: re.compile(rf"(?i)(?<![\w-])(?:{words})(?![\w-])") for kind, words in _FLUX_KIND_WORDS.items()}
# The flux CLI's short names count only right before the name ("hr podinfo", "ks/apps"): "for 1 hr" is a duration.
_FLUX_SHORT = {"HelmRelease": re.compile(r"(?i)(?<![\w-])hr(?:\s+|/)$"), "Kustomization": re.compile(r"(?i)(?<![\w-])ks(?:\s+|/)$")}
# A workload kind right before the name says the name is that workload's ("deployment podinfo", "cronjob/report").
_WORKLOAD_BEFORE = re.compile(
    r"(?i)(?<![\w-])(?:deployments?|deploy|statefulsets?|sts|daemonsets?|ds|cronjobs?|cj|jobs?|pods?|po|nodes?)(?:\s+|/)$"
)
_FLUX_WORD = re.compile(r"(?i)(?<![\w-])flux(?![\w-])")
# How far from the object's name the kind word may stand: "helmrelease podinfo", "the podinfo kustomization".
_FLUX_KIND_REACH = 30


def _flux_kind_at(text: str, start: int, end: int) -> str | None:
    """The Flux kind named nearest to the name at text[start:end], before it or after it, within the reach; None
    when a workload kind stands right before the name."""
    before, after = text[max(0, start - _FLUX_KIND_REACH) : start], text[end : end + _FLUX_KIND_REACH]
    if _WORKLOAD_BEFORE.search(before):
        return None
    for kind, pattern in _FLUX_SHORT.items():
        if pattern.search(before):
            return kind
    best: tuple[int, str] | None = None
    for kind, pattern in _FLUX_WORDS.items():
        for m in pattern.finditer(before):
            if best is None or len(before) - m.end() < best[0]:
                best = (len(before) - m.end(), kind)
        m = pattern.search(after)
        # A tie goes to the word before the name ("hr podinfo ks apps": podinfo is the HelmRelease).
        if m and (best is None or m.start() < best[0]):
            best = (m.start(), kind)
    return best[1] if best else None


def _flux_mentioned(prompt: str, objects: list[dict]) -> tuple[list[dict], bool]:
    """Flux objects named verbatim with the word for their kind next to the name, and False; with no such match and
    the word "flux" in the request, every Flux object named verbatim (not right after a workload kind), and True."""
    text = prompt.lower()
    by_kind, named = [], []
    for o in objects:
        name = (o.get("name") or "").lower()
        found = [m for m in re.finditer(rf"(?<![\w-]){re.escape(name)}(?![\w-])", text)] if name else []
        if any(not _WORKLOAD_BEFORE.search(text[max(0, m.start() - _FLUX_KIND_REACH) : m.start()]) for m in found):
            named.append(o)
        if any(_flux_kind_at(text, m.start(), m.end()) == o["kind"] for m in found):
            by_kind.append(o)
    if by_kind:
        return by_kind, False
    return (named, True) if _FLUX_WORD.search(text) else ([], False)


async def _flux_resolution(ctx: StepContext, default_ns: str | None) -> dict | None:
    """A request to reconcile, suspend or resume a Flux object that names it (with its kind, or with the word
    "flux") is about that object, even when a workload has the same name (a chart's HelmRelease and Deployment)."""
    short_word = re.search(r"(?i)(?<![\w-])(?:hr|ks)(?:\s+|/)", ctx.prompt)
    if not (_FLUX_WORD.search(ctx.prompt) or short_word or any(p.search(ctx.prompt) for p in _FLUX_WORDS.values())):
        return None
    try:
        objects = await ctx.tool("list_flux_objects")(None)
    except Exception:  # noqa: BLE001 — only decides whether a Flux object is meant; workloads are resolved the usual way
        return None
    found, by_flux_word = _flux_mentioned(ctx.prompt, objects)
    hits = _prefer_namespace(found, ctx.prompt, default_ns)
    # Judged without the names: a HelmRelease called "sync-worker" does not make the request a reconcile.
    bare = ctx.prompt
    for h in hits:
        bare = re.sub(rf"(?i)(?<![\w-]){re.escape(h['name'])}(?![\w-])", " ", bare)
    if not hits or not (policy.asks_flux_reconcile(bare) or policy.asks_flux_suspend(bare) or policy.asks_flux_resume(bare)):
        return None
    if by_flux_word:
        # Named without its kind: a workload of the same name may be what is meant.
        names = {h["name"] for h in hits}
        try:
            workloads = [w for w in await ctx.tool("list_workloads")(None) if w["name"] in names]
        except Exception:  # noqa: BLE001 — without the workloads, the name is not taken for a Flux object alone
            return None
        if workloads:
            return finish(
                {
                    "resolution": None,
                    "candidates": ([f"{h['namespace']}/{h['name']} ({h['kind']})" for h in hits] + [_label(w) for w in workloads]),
                    "reasoning": "the name is a Flux object's and a workload's; name the kind",
                }
            )
    if len(hits) == 1:
        hit = hits[0]
        elsewhere = _elsewhere(ctx.prompt, [hit])
        if elsewhere:
            return elsewhere
        return finish(
            {
                "resolution": {"scope": "flux", "kind": hit["kind"], "namespace": hit["namespace"], "name": hit["name"]},
                "candidates": [],
                "reasoning": "a request for a Flux action names this Flux object verbatim",
            }
        )
    return finish(
        {
            "resolution": None,
            "candidates": [f"{h['namespace']}/{h['name']} ({h['kind']})" for h in hits],
            "reasoning": "several Flux objects match; name the kind and the namespace",
        }
    )


def _question(ctx: StepContext, shortlist: list[dict], namespaces: set, default_ns: str | None) -> str:
    """What the model is asked: which of the workloads the request is about."""
    return (
        f"{request_text(ctx)}"
        f"Default namespace (if the request names none): {default_ns or 'none'}\n"
        f"Namespaces that have workloads: {json.dumps(sorted(namespaces))}\n"
        "Candidate workloads (namespace/name; a StatefulSet, DaemonSet or CronJob has its kind in parentheses): "
        f"{json.dumps([_label(w) for w in shortlist])}\n\n"
        "Decide what the request is about: one workload, a whole namespace, or the whole cluster. "
        f"End your response with a line reading exactly '{_SENTINEL}' followed by ONLY a JSON object:\n"
        '{"scope": "deployment" | "workload" | "namespace" | "cluster", '
        '"kind": "Deployment" | "StatefulSet" | "DaemonSet" | "CronJob" | null, "namespace": "<namespace or null>", '
        '"name": "<workload name or null>", "quote": "<the words of the request that name that workload, copied exactly, or null>", "confident": true|false, '
        '"candidates": ["<candidate exactly as listed>", ...], "reasoning": "<one line>"}\n'
        'Use scope "deployment" for a Deployment and "workload" (with its kind) for a StatefulSet, DaemonSet or '
        'CronJob. When a name after "in" or "from" is both a namespace and a workload, it is the namespace if the '
        'request is about something else there or about everything there ("the pods in shop", "is web in shop '
        'healthy", "service web in shop"); it is the workload if nothing else is named ("the memory limit of container '
        'app in shop"). "The shop cluster" is namespace shop when shop is a namespace. When the request names a workload that is not listed, give that name, never another one.'
    )


async def _read_by_the_model(ctx: StepContext, hit: dict, workloads: list[dict], places: Places, namespaces: set, default_ns: str | None) -> dict | None:
    """The workload of `hit`'s name in the one namespace the request mentions without saying clearly that it is this one's
    ("An incident in staging: restart checkout"), when the model, asked which of that name is meant, names it too."""
    same = [w for w in workloads if w["name"] == hit["name"]]
    there = [w for w in same if w["namespace"] in places.unclear]
    if places.attached or len(places.unclear) != 1 or len(there) != 1:
        return None
    try:
        parsed = extract(await ctx.tool("llm_complete")(ctx.config["llm"], _SYSTEM, _question(ctx, same, namespaces, default_ns)), _SENTINEL)
    except Exception:  # noqa: BLE001 — without the model's reading the namespace stays unclear
        return None
    agrees = parsed.get("scope") in ("deployment", "workload") and parsed.get("confident") is True
    return there[0] if agrees and (parsed.get("namespace"), parsed.get("name")) == (there[0]["namespace"], there[0]["name"]) else None


@scrubbed_errors
async def run(ctx: StepContext) -> dict:
    ctx = request_only(ctx)
    ctx = dataclasses.replace(ctx, prompt=spaced(ctx.prompt))
    default_ns = ctx.params.get("namespace") or options(ctx).get("namespace")
    pvc = await _pvc_resolution(ctx, default_ns)
    if pvc is not None:
        return pvc
    flux = await _flux_resolution(ctx, default_ns)
    if flux is not None:
        return flux
    workloads = await ctx.tool("list_workloads")(None)
    by_label = {_label(w): w for w in workloads}
    namespaces = {w["namespace"] for w in workloads}
    names = {w["name"].lower() for w in workloads}

    named = _mentioned(ctx.prompt, workloads)
    pods = _pods_mentioned(ctx.prompt, workloads)
    said_so = set().union(*(_called(ctx.prompt, h) for h in named or pods))
    cluster = await _cluster_namespaces(ctx, namespaces, place_words(ctx.prompt, said_so) - names if said_so else set())
    # "delete pod e2e-plain-<hash>-<id> in namespace ari-k8s-e2e" names a pod; a Deployment that happens to share
    # the namespace's name is mentioned only as that namespace.
    if pods and all(h["name"] in namespaces and names_namespace(ctx.prompt, h["name"]) for h in named):
        named = []
    # The same without the word namespace: "move e2e-plain in ari-k8s-e2e to ...", "resize pod e2e-plain-<hash>-<id> in
    # ari-k8s-e2e".
    named = [h for h in named if not _only_where_another_is(ctx.prompt, h, named + pods, namespaces)]
    # A workload named like a namespace the request names as a namespace, its name said only as that namespace
    # ("deployment e2e-plain in namespace ari-k8s-e2e" beside a Deployment ari-k8s-e2e, and again "Namespace:
    # ari-k8s-e2e" in a context section), is not one of the workloads it names.
    if len(named) > 1:
        named = [h for h in named if not _only_as_namespace(ctx.prompt, h["name"], namespaces)] or named
    # Of the workloads that share a name, those of the kind the request calls it.
    kinds = {h["name"]: _stated_kinds(ctx.prompt, h["name"], names) for h in named}
    of_kind = {h["name"] for h in named if (h.get("kind") or "Deployment") in kinds[h["name"]]}
    named = [h for h in named if h["name"] not in of_kind or (h.get("kind") or "Deployment") in kinds[h["name"]]]
    hits = _prefer_namespace(named or pods, ctx.prompt, default_ns, cluster, names)
    if hits and not any(_only_as_place(ctx.prompt, h["name"], namespaces) for h in hits):
        elsewhere = _elsewhere(ctx.prompt, hits, cluster, names)
        if elsewhere:
            return elsewhere
    if len(hits) > 1 and not stated_namespaces(ctx.prompt, namespaces) and not any(_places_of(ctx.prompt, h, cluster, names).attached for h in hits):
        # The request gives the name and no namespace, and several namespaces have it: the one namespace the
        # background names is where a read looks. A change is refused with the candidates (`propose_change`): the
        # request itself does not single one out.
        around = stated_namespaces(getattr(ctx, "background", ""), namespaces)
        there = [h for h in hits if h["namespace"] in around]
        if len(around & namespaces) == 1 and len(there) == 1:
            return finish(
                {
                    "resolution": _resolution(there[0]),
                    "candidates": [_label(h) for h in hits],
                    "reasoning": "several workloads have the name in the request; the background sent with it names this one's namespace",
                    "named_by": "model",
                    "quote_fits": [_label(h) for h in hits],
                    "unique_in_request": False,
                    "namespace_named": False,
                }
            )
    # One workload named verbatim settles it without the model, unless the prompt uses that name for a
    # namespace: "the pods in the cert-manager namespace" is not about the cert-manager Deployment alone, nor has
    # "everything in cert-manager" to be. A pod's name is never a place.
    place = bool(hits) and hits[0] in named and _only_as_place(ctx.prompt, hits[0]["name"], namespaces)
    if len(hits) == 1 and not place and not (hits[0]["name"] in namespaces and names_namespace(ctx.prompt, hits[0]["name"])):
        elsewhere = _elsewhere(ctx.prompt, hits, cluster, names)
        if elsewhere:
            return elsewhere
        unclear = _unclear_namespace(ctx.prompt, hits[0], workloads, cluster, names)
        meant = await _read_by_the_model(ctx, hits[0], workloads, _places_of(ctx.prompt, hits[0], cluster, names), namespaces, default_ns) if unclear else None
        if meant:
            hits, unclear = [meant], {}
        other_kind = _other_kind(_stated_kinds(ctx.prompt, hits[0]["name"], names), hits[0])
        return finish(
            {
                "resolution": _resolution(hits[0]),
                "candidates": [],
                "reasoning": "the workload name, or one of its pods' names, appears verbatim in the request",
                "named_by": "request",
                **({"other_kind": other_kind} if other_kind else {}),
                **unclear,
            }
        )

    # Nodes are read only when no single workload settles it, while the model decides; a failed read only loses the
    # node match.
    nodes_read = asyncio.ensure_future(ctx.tool("list_nodes")())

    # A workload whose name the request says only as a namespace is not all the model chooses from: "the plain deployment
    # in namespace shop" beside a Deployment shop is about e2e-plain, which the model has to be shown.
    shortlist = [h for h in hits if not _only_as_place(ctx.prompt, h["name"], namespaces)]
    if not shortlist:
        # Every workload of the namespace such a name is, whatever the request calls them, then those its words fit.
        there = [w for w in workloads if w["namespace"] in {h["name"] for h in hits} and w not in hits]
        fitting = [w for w in _shortlist(whole_text(ctx), workloads, default_ns) if w not in hits and w not in there]
        shortlist = (hits + there + fitting)[:_MAX_CANDIDATES]
    user_prompt = _question(ctx, shortlist, namespaces, default_ns)
    try:
        raw = await ctx.tool("llm_complete")(ctx.config["llm"], _SYSTEM, user_prompt)
    finally:
        try:
            nodes = _nodes_mentioned(ctx.prompt, await nodes_read)
        except Exception:  # noqa: BLE001
            nodes = []
    node = nodes[0] if len(nodes) == 1 else None
    try:
        parsed = extract(raw, _SENTINEL)
    except RuntimeError:
        parsed = {}

    scope = parsed.get("scope") if parsed.get("scope") in ("deployment", "workload", "namespace", "cluster") else None
    namespace, name = parsed.get("namespace"), parsed.get("name")
    kind = parsed.get("kind") if parsed.get("kind") in ("StatefulSet", "DaemonSet", "CronJob") and scope == "workload" else "Deployment"
    chosen = by_label.get(_label({"kind": kind, "namespace": namespace, "name": name})) if namespace and name else None
    candidates = [c for c in parsed.get("candidates") or [] if isinstance(c, str) and c in by_label]
    quote = parsed.get("quote")
    if scope in ("deployment", "workload") and chosen is None and isinstance(name, str) and name.strip():
        # The model named a workload the cluster does not have ("web" beside e2e-web and e2e-web-gateway): the
        # workloads the request's words fit are what it could mean. One is the match; several are candidates.
        guess = _fitting(quote, name, ctx.prompt, workloads, namespaces, default_ns)
        if len(guess) == 1:
            chosen = guess[0]
            if quote_fits(quote, ctx.prompt, workloads) is None:
                quote = name
        elif guess and not candidates:
            candidates = [_label(w) for w in guess]

    resolution = None
    if scope in ("deployment", "workload") and chosen and parsed.get("confident", True):
        resolution = _resolution(chosen)
    elif scope == "namespace" and namespace in namespaces:
        resolution = {"scope": "namespace", "namespace": namespace, "name": None}
    elif scope == "cluster":
        resolution = {"scope": "cluster", "namespace": None, "name": None}
    elif scope in ("deployment", "workload") and chosen:
        candidates = candidates or [_label(chosen)]
    # A workload named like the namespace the request names only as a namespace is not what it could mean ("the web
    # deployment in namespace shop" beside a Deployment shop): the workloads the request's words fit are.
    if candidates and any(_only_as_namespace(ctx.prompt, by_label[c]["name"], namespaces) for c in candidates):
        candidates = [c for c in candidates if not _only_as_namespace(ctx.prompt, by_label[c]["name"], namespaces)] or [
            _label(w) for w in _fitting(quote, None, ctx.prompt, workloads, namespaces, default_ns)
        ]
    # The model settled on no workload, but the request names one by a word that fits several ("the web deployment"
    # beside e2e-web and e2e-web-gateway): those are the candidates, so a change is not guessed.
    if not candidates and (resolution is None or resolution.get("scope") in ("namespace", "cluster")):
        guess = _kind_word_fits(ctx.prompt, workloads, namespaces, default_ns)
        if len(guess) > 1:
            candidates = [_label(w) for w in guess]
    if node and ((resolution is None and not candidates) or (resolution or {}).get("scope") == "cluster"):
        # No workload found: the node the request names is what it is about ("check node ip-10-1-21-112").
        return _node_resolution(node, "no workload matched; the node's name appears verbatim in the request")
    # What the request calls the model's choice: its name, or the word of the quote that is part of it ("the api deployment").
    said = resolution.get("name") if resolution else None
    if said and chosen not in named:
        in_quote = quote.lower() if isinstance(quote, str) and quote.strip().lower() in ctx.prompt.lower() else ""
        words = [w for w in re.findall(r"[a-z0-9][a-z0-9-]*", in_quote) if w not in _FILLER and w in said.lower()]
        said = words[0] if words else said
        cluster = await _cluster_namespaces(ctx, cluster, place_words(ctx.prompt, {said}) - names)
    if resolution and resolution.get("namespace"):
        elsewhere = _elsewhere(ctx.prompt, [resolution], cluster, names, said if chosen not in named + pods else None)
        if elsewhere:
            return elsewhere

    # Whether the request itself singles the model's choice out: the words the model quoted must be in the request
    # and fit that workload alone (a change is proposed only then; a read may go on with the model's match).
    fits = None
    # The model picked a workload named like a namespace the request names as such ("pod x in namespace shop" and a
    # Deployment shop): the request is about that namespace, not about that workload.
    namespace_named = bool(resolution and chosen and _only_as_namespace(ctx.prompt, chosen["name"], namespaces))
    if namespace_named and not candidates:
        candidates = [_label(w) for w in _fitting(quote, None, ctx.prompt, workloads, namespaces, default_ns) if w is not chosen]
    if resolution and resolution.get("name") and not namespace_named:
        # A namespace quoted with the name ("the plain deployment in namespace shop") is not a workload named like it.
        seen = _places_of(ctx.prompt, resolution, cluster, names, said if chosen not in named + pods else None)
        # One namespace mentioned and not clearly this one's: the model's choice of it settles that.
        stated = seen.attached or (seen.unclear if seen.unclear == {resolution["namespace"]} else frozenset())
        places = {n for n in namespaces if n != resolution["name"] and _only_as_place(ctx.prompt, n, namespaces)}
        places |= {n for n in stated if _only_as_namespace(ctx.prompt, n, namespaces)}
        fitting = quote_fits(quote, ctx.prompt, workloads, places)
        if fitting is not None:
            fitting = [w for w in fitting if not stated or w["namespace"] in stated]
            fits = [_label(w) for w in _prefer_namespace(fitting, ctx.prompt, default_ns, cluster, names)]
    other_kind = _other_kind(_stated_kinds(ctx.prompt, said, names), chosen) if said and chosen and not namespace_named else None
    # The model's own reasoning is not passed on: it is free text this agent did not write.
    return finish(
        {
            "resolution": resolution,
            "candidates": candidates,
            "reasoning": "matched by the model among the cluster's workloads" if resolution else "no confident match",
            "named_by": "model",
            "quote_fits": fits or [],
            "unique_in_request": bool(resolution and chosen and fits == [_label(chosen)]),
            "namespace_named": namespace_named,
            **({"other_kind": other_kind} if other_kind else {}),
            **(_unclear_namespace(ctx.prompt, chosen, workloads, cluster, names, said if chosen not in named + pods else None) if resolution and chosen and not namespace_named else {}),
        }
    )
