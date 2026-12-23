"""`delete`: delete objects of any kind the API server serves, by name or by label selector, namespaced or
cluster-scoped, as `kubectl delete` does, with what each deletion takes with it said as risks.

- Proposed only when the request itself asks for a delete (`accepts`) and states the kind and the objects (names,
  a label selector, or every object of the kind), each checked against the words of the clause that asks for the
  delete (another change in the same request does not lend it a name). A request that narrows which objects it means
  in any other way ("all failed pods", "all except x", "older than a day", a field selector) goes the generic way, which
  can write a field selector or the names; it is never read as every object of the kind. An object the request says to
  leave ("x but not y") is never deleted, whatever the model read. A namespace the request names is the one used, and a
  request about every namespace goes the generic way: neither becomes the default namespace. Taking a part out of a named object ("remove
  container sidecar from deployment checkout") changes that object and is not a delete. The kind is resolved through
  API discovery, custom resources included.
- A pod a Deployment, StatefulSet or DaemonSet owns goes to `delete_pod`, which verifies the replacement; any other
  pod is deleted here (`high`: its controller recreates it, or nothing does).
- Up to `operations.MAX_OPERATIONS` objects are deleted one by one, each with its uid as a precondition in the
  DeleteOptions body; more objects under a selector are one delete-collection, whose matched set is re-checked
  at approval. The propagation policy and grace period come from the request. Dry-run first (in the body).
- Risks by kind: a Namespace lists what is deleted with it, by kind and count; a PVC or PV says its volume's
  reclaim policy (with Delete the data goes too: `critical`); a CRD counts its custom resources (`critical`); a
  node, RBAC objects, admission webhooks and policies, an APIService, a StorageClass and a PriorityClass are
  `critical` with what they reach; a StatefulSet that deletes its claims with it (whenDeleted: Delete) is `critical`.
  Finalizers already on an object are named.
- Verified by waiting until every target is gone; one held back is reported with its finalizers, and a namespace
  with the conditions that say what keeps it Terminating.
"""

import re
import time

from ..stepkit import name_list
from ..tools import governance, operations, policy
from ..tools.typed_objects import ADMISSION_KINDS
from .planned import Refuse, default_namespace, every_namespace, kind_phrases, kind_words, left_out, request_namespace, said_namespaces, stated, writes_kind
from .request_level import RequestAction, stated_number, strings

# Not a removal of something inside an object (a label, an annotation, a taint, an env var, a finalizer, a key, a
# binding's subject): those change the object, they do not delete it.
_PART_OF_AN_OBJECT = (
    r"(?!\s+(?:the\s+|a\s+|an\s+|all\s+|its\s+)?(?:labels?|annotations?|taints?|env(?:ironment)?(?:\s+var(?:iable)?s?)?|"
    r"finalizers?|keys?|fields?|entr(?:y|ies)|volumes?\s+mounts?|containers?\s+port)\b)"
    r"(?![^.\n]{0,60}\bfrom\s+(?:the\s+)?(?:cluster)?role\s*bindings?\b)"
    # "remove the dedicated taint from node x": a named label, annotation or taint taken off an object.
    r"(?![^.\n]{0,60}\b(?:labels?|annotations?|taints?)\s+(?:from|off|on)\b)"
    # "remove container sidecar from deployment checkout": a part taken out of a named object, which is changed, not
    # deleted. "from namespace shop", "from the cluster" and "from node x" still say where the object to delete is.
    # "Apart from that" and "aside from x" take nothing out.
    r"(?![^.\n]{0,60}(?<!\bapart\s)(?<!\baside\s)\bfrom\s+(?!(?:the\s+)?(?:namespace|ns|cluster|node)\b)(?:the\s+)?(?!the\b)[a-z][\w.-]*\s+(?!(?:namespace|ns|cluster)\b)[\w.-]+)"
)
_DELETE_WORDS = (re.compile(rf"(?i)(?P<verb>\b(?:delete|remove|destroy|purge)\b{_PART_OF_AN_OBJECT}|删除|删掉)"),)
_ALL_WORDS = re.compile(r"(?i)(--all\b|\ball\b|\bevery\b|所有|全部)")
# Where one change of a request ends and the next begins: a sentence end, or "and" / "then" before another change verb.
_CHANGE_VERBS = (
    r"restart|rollout|roll|scale|create|patch|label|annotate|set|apply|update|edit|undo|drain|cordon|uncordon|taint|expose|run|"
    r"approve|deny|add|increase|decrease|raise|lower|change|resize|expand|suspend|resume|reconcile|pause|bump|upgrade|downgrade|"
    r"move|replace|recreate|trigger|evict|delete|remove|destroy|purge|kill"
)
# A line that goes on with the one before it: an item of a list or a "key: value" line, unless it asks for a change itself.
_CONTINUES = rf"\s*(?:(?:[-*•]|\d+[.)])\s+(?!(?:{_CHANGE_VERBS})(?![\w-]))|(?!(?:{_CHANGE_VERBS})\s)[\w./-]+(?:\s[\w./-]+)?\s*:\s)"
_CLAUSE_BREAK = re.compile(
    rf"(?i)(?:(?<!\n\d)[.!?](?=\s|$)|[;。；！？]|\n(?!{_CONTINUES}))+|,?\s+(?:and\s+then|and|then)\s+(?=(?:{_CHANGE_VERBS})(?![\w-]))|，?(?:然后|并且|再)"
)
# "Please delete it": the object is named elsewhere in the request.
_DELETES_WHAT_WAS_NAMED = re.compile(r"(?i)\b(?:delete|remove|destroy|purge)\s+(?:it|them|this|that|these|those|both)(?![\w-])(?!\s+[\w.-]+\s+(?:in|from)\b)")
_OTHER_CHANGE = re.compile(rf"(?i)(?<![\w-])(?!(?:delete|remove|destroy|purge)\b)(?:{_CHANGE_VERBS})(?![\w-])")
# Words that leave some of the objects out, or choose among them, wherever the request writes them.
_NARROWS = re.compile(
    r"(?i)(?<![\w-])(?:except|excluding|exclude|but|only|unless|other\s+than|apart\s+from|aside\s+from|besides|keep|skip|leave|older|newer|younger|"
    r"spare)(?![\w-])|除了|除外|只|保留"
)
# What a request for every object of a kind, or for those of a label selector, is written with besides the kind, the
# selector and the namespace. Any other word in it may say which of them are meant.
_PLAIN = frozenset(
    "please can could would will you we i want need to now kindly kubectl delete deletes remove destroy purge all every each single of the any "
    "a an in inside within from on at namespace ns cluster whole entire this that there with which have having carrying has whose where are is "
    "label labels labelled labeled selector selectors matching match matches selected by objects object resources resource and".split()
)
# kubectl flags that do not choose among the objects. One with a value is here without it: a value the model read is taken
# out of the request before, so one that is left was not read, and the flag then counts as a choice.
_HARMLESS_FLAGS = re.compile(r"(?<!\S)(?:--(?:all|wait|now|force|timeout|ignore-not-found)(?:=\S*)?|--(?:namespace|selector|cascade|grace-period)=?|-[nl]=?)(?=\s|$)")
_DRY_RUN = re.compile(r"(?i)(?<!\S)--dry-run(?!=(?:none|false)\b)")
# "Every pod in the cluster": all namespaces, unless the request names one.
_IN_THE_CLUSTER = re.compile(r"(?i)\b(?:in|on|of|from|across)\s+(?:the|this|our|my)\s+(?:\w+\s+)?cluster\b|集群")
_PROPAGATION = {"foreground": "Foreground", "background": "Background", "orphan": "Orphan"}
_SYSTEM_NAMESPACES = ("kube-system", "kube-public", "kube-node-lease", "default")
_WORKLOAD_POD_OWNERS = ("ReplicaSet", "StatefulSet", "DaemonSet")


def _ref(kind: str, obj: dict) -> str:
    return f"{kind} {obj['namespace']}/{obj['name']}" if obj.get("namespace") else f"{kind} {obj['name']}"


def _count_text(entries: list[dict]) -> str:
    return ", ".join(f"{e['count']}{'+' if e.get('more') else ''} {e['kind']}" for e in entries)


def kind_risks(kind: str, obj: dict, propagation: str | None = None) -> list[dict]:
    """What deleting `obj` takes with it, from the facts `inspect_objects` read. `propagation`: the delete's policy, when
    it states one (Orphan leaves what the object owns)."""
    f, ref = obj.get("facts") or {}, _ref(kind, obj)
    if kind == "StatefulSet" and f.get("claims_deleted") and propagation != "Orphan":
        claims = name_list(f"{c}-{obj['name']}-<n>" for c in f["claims_deleted"])
        return [{"level": "critical", "message": f"{ref} has persistentVolumeClaimRetentionPolicy whenDeleted: Delete: its PersistentVolumeClaims ({claims}) "
                 "are deleted with it, and the data of each whose volume has reclaimPolicy Delete."}]
    if kind == "Namespace":
        risks = [{"level": "critical", "message": f"Everything in namespace {obj['name']} is deleted with it: "
                  + (_count_text(f.get("contents") or []) or "no objects were found in it") + "."}]
        if f.get("unreadable"):
            risks.append({"level": "high", "message": "These kinds in it could not be counted, and are deleted too: "
                          + ", ".join(sorted({u["kind"] for u in f["unreadable"]})) + "."})
        if obj["name"] in _SYSTEM_NAMESPACES:
            risks.append({"level": "critical", "message": f"{obj['name']} is a namespace Kubernetes itself uses."})
        return risks
    if kind == "PersistentVolumeClaim":
        policy_, volume = f.get("reclaim_policy"), f.get("volume")
        if not volume:
            risks = [{"level": "high", "message": f"{ref} is not bound to a volume ({f.get('phase')}); nothing it asked for is kept."}]
        elif policy_ == "Delete":
            risks = [{"level": "critical", "message": f"{ref} is bound to PersistentVolume {volume}, whose reclaimPolicy is Delete: the volume and all data on it are deleted."}]
        elif policy_ == "Retain":
            risks = [{"level": "high", "message": f"{ref} is bound to PersistentVolume {volume}, whose reclaimPolicy is Retain: the volume and its data are kept (Released), but no claim binds it again on its own."}]
        else:
            risks = [{"level": "critical", "message": f"{ref} is bound to PersistentVolume {volume}, whose reclaimPolicy could not be read ({policy_ or f.get('reclaim_policy_error')}): its data may be deleted."}]
        if f.get("used_by") or f.get("used_by_more"):
            mounted = name_list(f.get("used_by", [])) + (" and maybe more: not every pod could be read" if f.get("used_by_more") else "")
            risks.append({"level": "high", "message": f"Pods mount it ({mounted}): it stays Terminating (kubernetes.io/pvc-protection) until they are gone, and they cannot start again while it is."})
        return risks
    if kind == "PersistentVolume":
        risks = []
        if f.get("claim"):
            risks.append({"level": "critical", "message": f"{ref} is bound to claim {f['claim']}, which loses its volume."})
        if f.get("reclaim_policy") == "Delete":
            risks.append({"level": "critical", "message": f"{ref} has reclaimPolicy Delete: the storage behind it and all data on it are deleted."})
        else:
            risks.append({"level": "high", "message": f"{ref} has reclaimPolicy {f.get('reclaim_policy')}: the storage behind it is kept, but Kubernetes no longer knows it."})
        return risks
    if kind == "CustomResourceDefinition":
        count = f"{f.get('resources')}{'+' if f.get('more') else ''}" if "resources" in f else "an unknown number of"
        return [{"level": "critical", "message": f"Every {f.get('kind') or 'custom resource'} ({count}, in {f.get('namespaces', 0)} namespace(s)) is deleted with "
                 f"it, and the {f.get('plural')}.{f.get('group')} API is no longer served."}]
    if kind == "Node":
        return [{"level": "critical", "message": f"Node {obj['name']} leaves the cluster: its {f.get('pods', 0)}{'+' if f.get('more') else ''} pod(s) "
                 "lose their node and are deleted; its kubelet registers the node again if it still runs."}]
    if kind in ("Role", "ClusterRole"):
        bound = f.get("bound_by") or []
        more = " (not every binding could be read: there may be more)" if f.get("bound_by_more") else ""
        return [{"level": "critical", "message": f"Everyone {ref} is bound to loses its permissions: "
                 + (name_list(bound) if bound else "no binding refers to it now") + more + "."}]
    if kind in ("RoleBinding", "ClusterRoleBinding"):
        role, subjects = f.get("role_ref") or {}, f.get("subjects") or []
        who = name_list(f"{s.get('kind')} {s.get('namespace') + '/' if s.get('namespace') else ''}{s.get('name')}" for s in subjects) or "no subject"
        return [{"level": "critical", "message": f"{who} lose(s) {role.get('kind')} {role.get('name')} granted by {ref}."}]
    if kind in ADMISSION_KINDS:
        hooks = ", ".join(h["name"] for h in f.get("webhooks") or [] if h.get("name"))
        return [{"level": "critical", "message": f"Requests to the cluster are no longer checked or changed by {ref}" + (f" (webhooks: {hooks})" if hooks else "") + "."}]
    if kind == "APIService":
        return [{"level": "critical", "message": f"{f.get('group')}/{f.get('version')} is no longer served (it is served by {f.get('service')}): every client of that API fails."}]
    if kind == "StorageClass":
        return [{"level": "critical", "message": f"{f.get('claims', 0)}{'+' if f.get('claims_more') else ''} PVC(s) use {ref}: their volumes keep working, but no new claim for it is provisioned"
                 + (", and it is the default class: a claim that names none gets no volume" if f.get("default") else "") + "."}]
    if kind == "PriorityClass":
        return [{"level": "critical", "message": f"{f.get('pods', 0)}{'+' if f.get('pods_more') else ''} pod(s) use {ref}; a new pod that names it is refused"
                 + (", and it is the global default" if f.get("global_default") else "") + "."}]
    if kind in ("Kustomization", "HelmRelease") and "inventory" in f:
        return _flux_risks(kind, obj, ref)
    if kind == "Pod":
        controller = obj.get("controller")
        if controller:
            return [{"level": "high", "message": f"{controller['kind']} {controller['name']} controls {ref} and recreates it."}]
        return [{"level": "high", "message": f"No controller owns {ref}: nothing recreates it, it is gone for good."}]
    return []


def _flux_deletes(kind: str, facts: dict) -> bool:
    """Whether deleting this Flux object makes its controller delete what it manages: a Kustomization as its
    deletionPolicy says (MirrorPrune, the default, follows prune), a HelmRelease always (its release is uninstalled).
    A suspended one never: its controller only takes its finalizer off and leaves everything in place."""
    if facts.get("suspend"):
        return False
    if kind == "HelmRelease":
        return True
    policy = facts.get("deletion_policy") or "MirrorPrune"
    return policy in ("Delete", "WaitForTermination") or (policy == "MirrorPrune" and bool(facts.get("prune")))


def manages_agent(kind: str, obj: dict) -> str | None:
    """Why deleting this Kustomization or HelmRelease deletes the agent itself (its inventory holds the agent's
    objects or namespace), or None."""
    f = obj.get("facts") or {}
    if kind not in ("Kustomization", "HelmRelease") or "inventory" not in f or not _flux_deletes(kind, f):
        return None
    from .flux import _self_entries

    own, why = _self_entries({"kind": kind, "namespace": obj.get("namespace"), "inventory": f.get("inventory"), "target_namespace": f.get("target_namespace")})
    return why if own else None


def _flux_risks(kind: str, obj: dict, ref: str) -> list[dict]:
    f = obj.get("facts") or {}
    inventory = f.get("inventory")
    managed = f"the {inventory['count']} object(s) in its inventory" if inventory else "the objects it applied (its status lists no inventory, so how many is not known)"
    if f.get("suspend"):
        return [{"level": "medium", "message": f"{ref} is suspended, so {managed} stay when it is deleted: Flux uninstalls or prunes nothing for a suspended object, "
                 "and nothing manages them from then on."}]
    if not _flux_deletes(kind, f):
        return [{"level": "medium", "message": f"{managed[0].upper()}{managed[1:]} stay (deletionPolicy {f.get('deletion_policy')}, prune {str(f.get('prune')).lower()}), "
                 "but Flux no longer applies or corrects them."}]
    how = "uninstall its Helm release, deleting" if kind == "HelmRelease" else f"garbage-collect (deletionPolicy {f.get('deletion_policy')}, prune {str(f.get('prune')).lower()})"
    message = f"Deleting {ref} makes Flux {how} {managed} with it."
    why = manages_agent(kind, obj)
    if why:
        message += f" That includes the agent itself: {why}."
    return [{"level": "critical", "message": message}]


def _cascades(op: dict) -> bool:
    """Whether the operation deletes objects whose own controller deletes more with them: a Kustomization or HelmRelease,
    or a StatefulSet (its claims)."""
    group = str((op.get("resource") or {}).get("group") or "")
    return op["verb"] in ("delete", "deletecollection") and not op.get("subresource") and (
        (op["kind"] in ("Kustomization", "HelmRelease") and group.endswith("toolkit.fluxcd.io")) or (op["kind"] == "StatefulSet" and group == "apps"))


async def cascade_delete_risks(ctx, ops: list[dict]) -> tuple[list[dict], bool]:
    """`(risks, touches the agent itself)` of the Kustomizations, HelmReleases and StatefulSets a list of generic
    operations deletes: what their controllers delete with each, as the typed delete says it. For the generic layer,
    whose own facts come from the verb and kind alone."""
    risks, own = [], False
    for op in ops:
        if not _cascades(op):
            continue
        which = {"names": [op["name"]]} if op["verb"] == "delete" and op.get("name") else (
            {"labelSelector": (op.get("options") or {}).get("labelSelector")} if (op.get("options") or {}).get("labelSelector") else {"all": True})
        found = await ctx.tool("inspect_objects")({"kind": op["kind"], "apiVersion": op.get("apiVersion"), "namespace": op.get("namespace"), **which})
        for obj in found.get("objects") or []:
            risks += kind_risks(op["kind"], obj, (op.get("options") or {}).get("propagationPolicy"))
            own = own or bool(manages_agent(op["kind"], obj))
    return risks, own


class DeleteResource(RequestAction):
    name = "delete"
    request_family = "delete"
    verbs = ("delete", "deletecollection")
    # A gone object does not say who deleted it: an attempt that failed before sending is not retried.
    retry_before_write = False
    # A namespace with many objects takes minutes to go: the wait gets the step's whole verification window.
    max_check_seconds = 660
    prompt_line = (
        "delete objects of any kind (kubectl delete): a namespace, a PVC, a CRD, a role, a custom resource, ... named, "
        "chosen by a label selector, or every object of the kind."
    )
    extract_fields = (
        '"kind": "<the kind exactly as written, e.g. namespace, pvc, deployment, widgets.example.io>", '
        '"apiVersion": "<only when written>", "names": ["<each object name exactly as written>"], '
        '"namespace": "<as written, or null>", "label_selector": "<as written, or null>", '
        '"all": <true only when every object of the kind is asked for>, '
        '"propagation": "Foreground" | "Background" | "Orphan" | null, "propagation_quote": "<verbatim words, or null>", '
        '"grace_period_seconds": <int or null>, "grace_period_quote": "<verbatim words, or null>"'
    )

    def accepts(self, prompt):
        return policy._asks(_DELETE_WORDS, prompt, reported=True)

    def _clause(self, prompt: str) -> str:
        """The part of the request that asks for the delete: each clause (a sentence, or a part joined to another
        change by "and" / "then") whose own words pass the gate. The kind and the objects are read from it alone,
        so a name the request gives for another change is never the one deleted. Where the clause says "delete it" and
        the request asks for no other change, they are read from the whole request."""
        clause = "\n".join(part for part in _CLAUSE_BREAK.split(prompt or "") if part and self.accepts(part))
        return prompt if _DELETES_WHAT_WAS_NAMED.search(clause) and not _OTHER_CHANGE.search(prompt) else clause

    @staticmethod
    def _narrowed(prompt: str, clause: str, kind: str, p: dict, namespace: str | None) -> bool:
        """Whether the request chooses among the objects of the kind by anything but a label selector and a namespace: a
        word that leaves some out, or any word that such a request does not need."""
        if _NARROWS.search(prompt):
            return True
        rest = clause
        for text in (p.get("propagation_quote"), p.get("grace_period_quote"), p.get("label_selector"), p.get("apiVersion")):
            if isinstance(text, str) and text.strip():
                rest = rest.replace(text.strip(), " ")
        if namespace:
            rest = re.sub(rf"(?<![\w-]){re.escape(namespace)}(?![\w-])", " ", rest)
        rest = re.sub(r"删除|删掉|所有|全部|命名空间|[的里下中]", " ", _HARMLESS_FLAGS.sub(" ", rest))
        kinds = {k for word in (kind, *kind_words(kind)) for k in (word.lower(), operations.kind_name(word).lower())}
        words = [w.strip("'\"`()[]").lower() for w in re.split(r"[\s,.:;!?，。：；！？]+", rest)]
        words = [w for w in words if w and w not in _PLAIN]
        # What is left must write the kind and nothing else, as one word or several ("config maps").
        left = "".join(words).replace("-", "")
        return bool(left) and not any(re.fullmatch(rf"{re.escape(k)}(?:e?s)?|{re.escape(k[:-1])}ies", left) for k in kinds if k)

    @staticmethod
    async def _other_namespaces(ctx, namespace: str) -> set[str]:
        try:
            return set(await ctx.tool("namespace_names")() or []) - {namespace}
        except Exception:  # noqa: BLE001 — without the list, the name is taken as the one of this namespace
            return set()

    async def plan_request(self, ctx, target, params):
        p, prompt = params, ctx.prompt or ""
        clause = self._clause(prompt)
        kind_word = str(p.get("kind") or "").strip()
        if not kind_word or not writes_kind(prompt, kind_word):
            raise Refuse("Which kind of object to delete is not stated in the request, so nothing was proposed. Name the kind and the objects, e.g. \"delete configmap app-config in namespace shop\".")
        names, selector = strings(p.get("names")), str(p.get("label_selector") or "").strip()
        if _DRY_RUN.search(clause):
            raise Refuse("The request asks for a dry run (--dry-run), which deletes nothing, so nothing was proposed. Every proposal is dry-run before it is shown; ask for the delete without the flag to have one.")
        given = str(p.get("namespace") or "").strip()
        kept, unclear = left_out(prompt, names, kind_word)
        if kept and given:
            # "Delete x in shop; x must stay in team-a": the one of another namespace is left alone.
            kept, unclear = left_out(prompt, names, kind_word, elsewhere=await self._other_namespaces(ctx, given))
        if kept:
            # Named only to be left alone: the others are deleted, or all but these the generic way.
            if p.get("all") is True or _ALL_WORDS.search(clause):
                return {"result": None}
            if unclear:
                raise Refuse(f"The request names {', '.join(unclear)} to be deleted and also says to leave it alone, so nothing was proposed. "
                             "Say which objects to delete, naming only those.")
            names = [n for n in names if n not in kept]
            if not names:
                return {"result": None}
        # The objects, or the kind where all of them are meant ("all configmaps from team-a").
        said = await said_namespaces(ctx, given, names=names or kind_phrases(prompt, kind_word))
        named = said.attached
        if names and len(named) > 1:
            return {"result": None}  # one delete here has one namespace
        unsure = None
        try:
            namespace = await request_namespace(ctx, given, said=said)
        except Refuse as refused:
            if not said.unclear or named:
                raise
            # Only a namespaced kind has to have it: judged once the kind is known.
            namespace, unsure = given or default_namespace(ctx), refused
        # "All ConfigMaps labelled app=x" is those of the selector.
        every = p.get("all") is True and bool(_ALL_WORDS.search(clause)) and not selector
        several = p.get("all") is True or selector or _ALL_WORDS.search(clause) or writes_kind(clause, kind_word, plural_only=True)
        if not names and several and writes_kind(clause, kind_word) and self._narrowed(prompt, clause, kind_word, p, namespace):
            return {"result": None}
        unstated = [n for n in names if not stated(prompt, n)] + ([selector] if selector and selector not in prompt else [])
        if unstated:
            raise Refuse(f"These are not written in the request as they are: {', '.join(unstated)}. Nothing was proposed; name the objects exactly.")
        elsewhere = ([kind_word] if not writes_kind(clause, kind_word) else []) + [n for n in names if not stated(clause, n)]
        elsewhere += [selector] if selector and selector not in clause else []
        if elsewhere:
            raise Refuse(f"{', '.join(elsewhere)} is not written in the part of the request that asks for the delete, so nothing was proposed. "
                         "Ask for the delete on its own, naming the kind and the objects.")
        if sum(map(bool, (names, selector, every))) != 1:
            raise Refuse(f"Which {kind_word} objects to delete is not clear: name them, give a label selector, or ask for all of them. Nothing was proposed.")
        options = self._options(p, prompt)

        # An API version only as the request writes it: the model's guess could pick another group's kind of that name.
        api_version = p.get("apiVersion") if isinstance(p.get("apiVersion"), str) and stated(prompt, p["apiVersion"]) else None
        found = await ctx.tool("inspect_objects")({"kind": kind_word, "apiVersion": api_version, "namespace": namespace,
                                                   "names": names or None, "labelSelector": selector or None, "all": every})
        kind = found.get("kind") or {}
        if found.get("error") and not kind:
            raise Refuse(f"Nothing was proposed: {found['error']}.")
        if kind.get("namespaced") and (every_namespace(prompt) or (not names and not named and not p.get("namespace") and _IN_THE_CLUSTER.search(clause))):
            return {"result": None}
        if unsure and kind.get("namespaced"):
            raise unsure
        if "delete" not in kind.get("verbs", ["delete"]):
            raise Refuse(f"The API server does not serve delete for {kind['name']}. Nothing was proposed.")
        if found.get("error"):
            raise Refuse(f"{kind['name']} is namespaced and the request names no namespace (and none is set by default). Nothing was proposed.")
        where = f" in namespace {namespace}" if kind["namespaced"] else ""
        if found["missing"]:
            raise Refuse(f"{kind['name']} {', '.join(found['missing'])} does not exist{where}, so there is nothing to delete. Nothing was proposed.")
        objects = found["objects"]
        if not objects:
            raise Refuse(f"No {kind['name']}{where} matches {('selector ' + selector) if selector else 'the request'}, so there is nothing to delete. Nothing was proposed.")
        if found["incomplete"]:
            raise Refuse(f"More than {operations.MAX_COLLECTION} {kind['name']} objects match, more than one approval can be checked against. Narrow the selector. Nothing was proposed.")
        deleting = [o for o in objects if o["deleting"]]
        if deleting:
            held = "; ".join(_ref(kind["name"], o) + (f" (held by finalizer(s) {', '.join(o['finalizers'])})" if o["finalizers"] else "") for o in deleting)
            raise Refuse(f"Already being deleted, so another delete changes nothing: {held}. A finalizer goes once the controller that added it finishes its cleanup. Nothing was proposed.")
        if names and len(objects) > operations.MAX_OPERATIONS:
            raise Refuse(f"One proposal deletes at most {operations.MAX_OPERATIONS} named objects; name fewer, or choose them by a label selector. Nothing was proposed.")
        if kind["name"] == "Pod" and not kind["group"] and len(objects) == 1:
            routed = await self._workload_pod(ctx, objects[0])
            if routed is not None:
                return {"result": routed}

        return {
            "operations": self._operations(kind, objects, selector, every, options, namespace),
            "fields": {k: options.get(k) for k in ("propagation", "grace_period_seconds") if options.get(k) is not None},
            **self._facts(kind, objects, options, selector, every, where),
        }

    def _options(self, p: dict, prompt: str) -> dict:
        options = {}
        wanted = str(p.get("propagation") or "").strip()
        if wanted:
            quote = str(p.get("propagation_quote") or "")
            policy_ = _PROPAGATION.get(wanted.lower())
            if not policy_ or not quote or quote.lower() not in prompt.lower() or wanted.lower() not in quote.lower():
                raise Refuse(f"The propagation policy {wanted!r} is not stated in the request as Foreground, Background or Orphan. Nothing was proposed.")
            options["propagation"] = policy_
        if p.get("grace_period_seconds") is not None:
            quote = str(p.get("grace_period_quote") or "")
            seconds = stated_number(quote, p.get("grace_period_seconds"))
            if seconds is None or not quote or quote not in prompt:
                raise Refuse("The grace period is not stated in the request as a number of seconds. Nothing was proposed.")
            options["grace_period_seconds"] = seconds
        return options

    async def _workload_pod(self, ctx, obj: dict) -> dict | None:
        """`delete_pod`'s proposal for a pod a Deployment, StatefulSet or DaemonSet owns, else None."""
        if (obj.get("controller") or {}).get("kind") not in _WORKLOAD_POD_OWNERS:
            return None
        pod = await ctx.tool("get_pod")(obj["namespace"], obj["name"])
        owner = governance.workload_of(pod) if pod else None
        if not owner:
            return None
        if owner[0] == "Deployment" and not (await governance.confirmed_deployment_of(ctx, pod))[0]:
            return None
        from ..capabilities import propose_change

        return await propose_change.propose_pod_delete(ctx, obj["namespace"], obj["name"])

    def _operations(self, kind: dict, objects: list[dict], selector: str, every: bool, options: dict, namespace: str | None) -> list[dict]:
        base = {"apiVersion": kind["apiVersion"], "kind": kind["name"]}
        delete_options = {k: v for k, v in (("propagationPolicy", options.get("propagation")), ("gracePeriodSeconds", options.get("grace_period_seconds"))) if v is not None}
        # A collection only for a selector or "all", whose matched set is re-checked at approval; named objects one by one.
        if len(objects) <= operations.MAX_OPERATIONS or not (selector or every):
            return [
                {**base, "verb": "delete", "name": o["name"], **({"namespace": o["namespace"]} if o.get("namespace") else {}),
                 "options": {**delete_options, "preconditions": {"uid": o["uid"]}}}
                for o in objects
            ]
        collection = {**base, "verb": "deletecollection", "options": {**delete_options, **({"labelSelector": selector} if selector else {})}}
        return [{**collection, "namespace": namespace} if kind["namespaced"] else collection]

    def _facts(self, kind: dict, objects: list[dict], options: dict, selector: str, every: bool, where: str) -> dict:
        name = kind["name"]
        risks = [r for o in objects for r in kind_risks(name, o, options.get("propagation"))]
        notes = []
        held = [f"{_ref(name, o)}: {', '.join(o['finalizers'])}" for o in objects if o["finalizers"]]
        if held:
            notes.append("Finalizers keep these until the controllers that added them finish their cleanup: " + name_list(held, separator="; ") + ".")
        if options.get("propagation") == "Orphan":
            notes.append("Propagation Orphan: what these objects own (a Deployment's ReplicaSets and pods, a Job's pods) is left running, with no owner.")
        elif options.get("propagation") == "Foreground":
            notes.append("Propagation Foreground: each object stays (Terminating) until everything it owns is deleted.")
        if len(objects) > operations.MAX_OPERATIONS:
            notes.append(f"{len(objects)} objects match, so they are deleted as one collection; the approval holds only if the same objects match then.")
        listed = name_list(o["name"] for o in objects)
        what = f"{name} {listed}{where}" if not (selector or every) else f"{len(objects)} {name}{where} ({('selector ' + selector) if selector else 'all'}: {listed})"
        single = objects[0] if len(objects) == 1 else {}
        return {
            "action_name": f"Delete {what}",
            "before": {"objects": [{"name": o["name"], "namespace": o.get("namespace"), "uid": o["uid"]} for o in objects]},
            "after": {"objects": "deleted"},
            "risks": risks,
            "notes": notes,
            "touches_secrets": name == "Secret" and not kind["group"],
            "touches_agent_itself": any(manages_agent(name, o) for o in objects),
            "gitops": {"labels": single.get("labels") or {}, "annotations": single.get("annotations") or {},
                       "nothing_to_persist": "Nothing to persist in Git from here: if Git keeps these objects, remove them there too, or the next reconcile creates them again."},
        }

    def in_place(self, ops, observed):
        # A delete leaves no field owner to read: gone, terminating or made again under a new uid counts as in place.
        return all(
            (now.get("count") == 0) if "count" in now else (not now.get("exists") or now.get("deleting") or now.get("uid") != _approved_uid(op))
            for op, now in zip(ops, observed)
        )

    async def check(self, ctx, sealed, verification, deadline):
        return await ctx.tool("wait_deleted")(sealed["operations"], max(0.0, deadline - time.monotonic()), sealed.get("snapshot"))


def _approved_uid(op: dict) -> str | None:
    return ((op.get("options") or {}).get("preconditions") or {}).get("uid")
