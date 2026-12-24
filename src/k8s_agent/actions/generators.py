"""The `kubectl create <subcommand>` generators: code builds the object from the values the request states, as
kubectl builds it from its flags.

`create_secret` (generic, tls, docker-registry), `create_configmap`, `create_namespace`, `create_serviceaccount`,
`create_role`, `create_clusterrole`, `create_rolebinding`, `create_clusterrolebinding`, `create_quota`,
`create_priorityclass`, `create_poddisruptionbudget`, `create_deployment`, `create_service` (clusterip, nodeport,
loadbalancer, externalname), `create_ingress`, `create_cronjob`, `create_job` and `create_token`.

- Each is proposed only when the request's own words ask to create that kind (`accepts`), and every name and value
  in the object is checked against those words; the model only copies them out.
- An object of the same name that exists already is refused, as `kubectl create` refuses it, unless the request
  asks to replace it: then the object is replaced whole (an update bound to the existing object's uid; `high`,
  not reversible).
- What a request states and a generator has no field for (a container's env or limits, a label or annotation, a Secret's
  type, session affinity) is not dropped: the request goes the generic way, which can write it. So does one that states
  a value of the object the model did not read (replicas, a port, a selector, TLS, an RBAC verb or resource, a quota's
  limit, a token's lifetime), or says it in words a generator does not turn into the value ("every day at 2am").
- The namespace is the one the request names, whether or not the model read it; "in every namespace" goes the generic way.
- The exact object travels sealed (`request_level.RequestAction`); people see it through
  `operations.display`: a Secret's values as `[SET len<..]`, a `$secretRef` as the reference, read only when the
  approved change runs. A mask marker in a value is refused.
- Risks: an RBAC role that grants a wildcard or the escalate, bind or impersonate verbs, a binding to cluster-admin,
  to such a role, or for everyone (`system:anonymous`, `system:authenticated`, `system:unauthenticated`) is
  `critical`; a Secret or a token touches secrets; a LoadBalancer, NodePort or Ingress exposes workloads.
- `create_token` asks for a TokenRequest. It is never dry-run (a dry run of one issues a real token), and the
  token is masked in every output.
"""

import base64
import json
import re

from ..tools import amounts, operations, policy
from .base import artifact_int
from .expose import unread_ports
from .planned import NotCovered, Refuse, asked_text, every_namespace, request_namespace, stated, stated_word, writes_kind, written_beside
from .request_level import RequestAction, _texts, asks_replace, stated_number, strings

_RBAC_GROUP = "rbac.authorization.k8s.io"
_RBAC_VERBS = ("get", "list", "watch", "create", "update", "patch", "delete", "deletecollection", "escalate", "bind",
               "impersonate", "use", "approve", "sign", "attest", "proxy", "*")
_ARTICLES = r"(?:\s+(?:a|an|the|new|another))*"


def _gate(words: str, not_after: str | None = None, skip: str | None = None, next_not: str | None = None):
    """The request's words that ask to create `words`. `not_after`: a pattern that must not follow within the
    sentence; `skip`: a word that must not stand between the verb and `words` ("cluster" in "create a cluster role" is
    another kind); `next_not`: a pattern that must not follow `words` at once ("role" in "role binding")."""
    tail = rf"(?![^.\n]{{0,60}}{not_after})" if not_after else ""
    tail += rf"(?!{next_not})" if next_not else ""
    between = rf"(?!(?:{skip})\b)" if skip else ""
    return (re.compile(rf"(?i)(?P<verb>\b(?:create|generate)\b){_ARTICLES}\s+(?:{between}[\w.:/-]+\s+){{0,2}}?(?:{words})\b{tail}"),)


def _replace_gate(words: str):
    """The request's words that ask to replace an object of `words` as a whole ("replace the ConfigMap app-config with
    ..."): the kind right after the verb, so "replace the image of deployment x" is not one."""
    return (re.compile(rf"(?i)(?P<verb>\b(?:replace|recreate|overwrite)\b){_ARTICLES}\s+(?:{words})\b"),)


# What a pod template can state and neither `run` nor the workload generators have a field for: the generic path writes the
# object. Not inside a hyphenated name ("memory-cache").
POD_FIELDS = (
    r"limits?|requests?|cpu|memory|mem|volumes?|persistent\s*volumes?(?:\s*claims?)?|pvcs?|mount(?:s|ed|ing)?|(?:liveness|readiness|startup|health)\s+(?:probes?|checks?)|probes?|"
    r"annotations?|annotated|service\s*accounts?|tolerat(?:es?|ions?)|node\s*selectors?|node\s*name|on\s+(?:the\s+)?node|affinity|topology\s*spread\w*|"
    r"(?:image\s*)?pull\s*(?:policy|secrets?)|always\s+pull(?:s|ing)?|priority\s*class(?:\s*name)?|host\s*(?:network|pid|ipc|path|port|aliases)|hostname|"
    r"working\s*dir(?:ectory)?|termination\s*grace\w*|grace\s+period|dns\s*(?:policy|config)|runtime\s*class|life\s*cycle|pre-?stop|post-?start|"
    r"privileged|non-?root|read-?only\s+(?:root|file)\w*|security\s*context|capabilities|seccomp|sidecars?|init\s*containers?|run\s+as"
)
_POD_FIELDS = POD_FIELDS + (
    r"|env|environment\s+var(?:iable)?s?|labels?|labell?ed|secrets?|config\s*maps?|args|arguments|strategy|rolling\s*update|max\s*(?:surge|unavailable)|"
    r"revision\s*history|progress\s*deadline|min\s*ready"
)
# What every object can state and the generators have no field for.
_METADATA = r"labels?|labell?ed|annotations?|annotated|finalizers?|owner\s*references?"


def _beyond(words: str) -> re.Pattern:
    return re.compile(rf"(?i)(?<![\w./-])(?:{words})(?![\w/-])")


# Fields a request states by their word alone: "mounting", "privileged", "never restart", "port 80".
_SETS_ITSELF = re.compile(
    r"(?i)mount(?:s|ed|ing)|tolerates?|annotated|labell?ed|always\s+pull\w*|host\s*(?:network|pid|ipc)|privileged|non-?root|read-?only.*|sidecars?|init\s*containers?|run\s+as|"
    r"immutable|auto\s*-?mount\w*|aggregat\w*|bound\s+to|publish.*|described\s+as|.*pre-?empt.*|.*\brestart.*|.*\d.*"
)
_SETTING = (
    r"(?<![\w-])(?:with|having|has|have|sets?|setting|use|uses|using|add|adding|give|giving|includ(?:e|es|ing)|attach(?:ing)?|needs?|requires?|enabl(?:e|es|ing)|under|as|via|"
    r"carry(?:ing)?|define|specify|mount|limit|cap)(?![\w-])"
)
_SET_BEFORE = re.compile(rf"(?i){_SETTING}(?:[\s,]+[\w./:=@'\"-]+){{0,6}}[\s,]*$|(?<![\w.])\d[\w.]*\s+(?:of\s+|cpu\s+|memory\s+)?$")
_NOT_WANTED = re.compile(r"(?i)(?:\bno|\bnot|\bwithout(?:\s+any)?|\bneeds?\s+no|(?:\bnot|n['’]t)\s+(?:need|want|add|set)(?:\s+any)?)\s+$")
# What makes the field's word speak of something else: "the memory usage", "the service account permissions".
_SPOKEN_OF = (
    r"(?:usage|use|used|consumption|permissions?|rights|tools?|issues?|problems?|leaks?|errors?|metrics?|teams?|pressure|tests?|graphs?|dashboards?|alerts?|(?:is|are)\s+(?:not|fine|ok)|"
    r"needed|required|please|too|there|here)(?![\w=:-])"
)
_VALUE_AFTER = re.compile(
    rf"(?i)\s*[=:]\s*\S|\s+(?!{_SPOKEN_OF})(?:(?:limits?|requests?|limited|capped|set|name|called|named|value|key|selector|class|policy|account|volume|claim|it|its|to|of|is|at|as|should\s+be|the)\s+){{0,5}}"
    rf"[\"'`]?(?!{_SPOKEN_OF})(?:\d|[\w./-]*\w=|[\w.-]*[-/\d]\w|(?:high|low|never|always|ifnotpresent|none)\b|[a-z][\w.]*(?=[\"'`]?\s*(?:$|[.,;)]|\s(?:in|with|and|on|for|from)\b)))"
)


def states_beyond(prompt: str, words: re.Pattern, params: dict) -> str | None:
    """The field of `words` the request states for the object outside what the model read from it (`params`), or None: with
    a value ("memory 128Mi") or after a word that sets it ("with a readiness probe"). A ConfigMap with a key called
    "label", a pod whose command says "memory", one that is "to check the memory usage of the node" or that needs "no
    labels" states no field."""
    text = asked_text(prompt)
    for value in sorted({t.strip() for t in _texts(params) if t.strip()}, key=len, reverse=True):
        text = re.sub(rf"(?<![\w.@-]){re.escape(value)}(?![\w/@%-]|\.\w)", " ", text)
    for found in words.finditer(text):
        before, after = text[max(0, found.start() - 100) : found.start()], text[found.end() : found.end() + 100]
        before = re.split(r"[.;!?](?=\s)|\n", before)[-1]
        if _NOT_WANTED.search(before):
            continue
        if (_SETS_ITSELF.fullmatch(found.group(0)) or _VALUE_AFTER.match(after)
                or (_SET_BEFORE.search(before) and not re.match(rf"(?i)\s+{_SPOKEN_OF}", after))):
            return found.group(0)
    return None


def _as_written(prompt: str, value) -> str | None:
    """The number `value` as the request writes it: in digits or as a word ("two"); None when it does neither."""
    if stated(prompt, str(value)):
        return str(value)
    word = next((w for w, n in amounts.NUMBER_WORDS.items() if str(n) == str(value)), None)
    found = re.search(rf"(?i)(?<![\w-]){word}(?![\w-])", prompt) if word else None
    return found.group(0) if found else None


def _unread_key(prompt: str, values: dict) -> str | None:
    """A key the request gives a value for ("size=9") that is not among the `values` read; the values themselves, which may
    hold a "=", are looked past."""
    text = prompt
    for value in sorted((v for v in values.values() if isinstance(v, str) and v), key=len, reverse=True):
        text = text.replace(value, " ")
    return next((m.group(1) for m in re.finditer(r"(?<![\w./$-])(\w[\w.-]*)=", text) if m.group(1) not in values), None)


# A key and its value said in words: "username bob", "mode set to fast", "the key a with the value b", "a: b".
_WORD = r"[\"'`]?(?P<key>[A-Za-z_][\w.-]*?)[\"'`]?"
_IS = r"(?:(?P<equals>\s*=\s*)|\s*:\s+|\s+(?:is\s+set\s+to|set\s+to|is|to|(?:and\s+|with\s+)?(?:the\s+|a\s+)?value(?:\s+(?:of|is))?)\s+|\s+)"
_VALUE = r"(?P<value>\"[^\"\n]*\"|'[^'\n]*'|`[^`\n]*`|[^\s,;\"'`]+?)(?=[.!?]?(?:\s*$|\s*[,;)\n]|\s+(?:and|in|into|to|for|on|under|then|so|please)\b|\s+(?=\w+\s+namespace\b)))"
_PAIR = re.compile(rf"(?i)(?:the\s+|a\s+)?(?:keys?\s+)?{_WORD}{_IS}{_VALUE}")
_PAIRS_START = re.compile(r"(?i)\b(?:with|containing|holding|having|storing|holds?|contains?)\s+|[,:(]\s*(?=[\w.-]+(?:\s*=|\s*:\s|\s+(?:is|set)\s))")
_KEY_SET = re.compile(rf"(?i)\bkey\s+{_WORD}\s*,?(?:\s*=\s*|\s*:\s+|\s+(?:is\s+set\s+to|set\s+to|is|to|(?:and\s+|with\s+)?(?:the\s+|a\s+)?value(?:\s+(?:of|is))?)\s+){_VALUE}"
                      rf"|(?<![\w./-])[\"'`]?(?P<key2>[A-Za-z_][\w.-]*)[\"'`]?\s+(?:is\s+)?set\s+to\s+\S")
# Words that stand where a key or a value would and are none.
_NOT_A_KEY = frozenset(
    "key keys value values namespace ns name named type data literal literals label labels annotation annotations it its them this that these those the a an and or no "
    "not default same one two three each every all everything nothing something which use make add set create replace delete remove restart scale apply update deploy "
    "entry entries pair pairs run label annotate mount expose patch put let tell check verify keep leave please then is are be should must will can".split()
)
_NOT_A_VALUE = frozenset("and or in on to for from of with it them this that the a an is are as be set value values key keys".split())


def _unread_pair(prompt: str, read: dict) -> str | None:
    """A key the request gives a value in words that is not among those `read`: one of a list of pairs ("with username bob and
    password x"), "key a with the value b" or "a set to b" ("a=b" is `_unread_key`'s). The text of a value that was read states no
    pair. Only the key is returned, never the value."""
    for value in sorted((v for v in read.values() if isinstance(v, str) and re.search(r"[^\w-]", v)), key=len, reverse=True):
        prompt = prompt.replace(value, "VALUE")
    prompt = asked_text(re.sub(r"\s+", lambda m: "\n" if "\n" in m.group(0) else " ", prompt))

    def key_of(found, group="key"):
        key = found.group(group)
        return key if key and (key in read or key.lower() not in (_NOT_A_KEY | _NOT_A_VALUE | amounts.NUMBER_WORDS.keys())) else None

    for start in _PAIRS_START.finditer(prompt):
        at, keys = start.end(), []
        while (pair := _PAIR.match(prompt, at)) and key_of(pair) and pair.group("value").lower() not in _NOT_A_VALUE:
            keys.append((key_of(pair), pair.group("equals")))
            joined = re.compile(r"\s*(?:,\s*(?:and\s+)?|;\s*|\s+and\s+)(?:with\s+)?").match(prompt, pair.end())
            if not joined:
                break
            at = joined.end()
        if len(keys) > 1 and (left := [k for k, equals in keys if k not in read and not equals]):
            return left[0]
    for m in _KEY_SET.finditer(prompt):
        key = key_of(m, "key" if m.group("key") else "key2")
        if key and key not in read:
            return key
    return None


def _listed_with(prompt: str, read: list[str]) -> list[str]:
    """The words the request lists with one of `read` ("pods, services and secrets", "--verb=get,list"), `read` left out."""
    known = {r.lower() for r in read}
    out = []
    for m in re.finditer(r"(?<![\w./-])[\w./*-]+(?:(?:\s*,\s*(?:and\s+|or\s+)?|\s+(?:and|or)\s+)[\w./*-]+)+", prompt):
        items = [i.strip(".").lower() for i in re.split(r"\s*,\s*(?:(?:and|or)\s+)?|\s+(?:and|or)\s+", m.group(0))]
        if known & set(items):
            out += [i for i in items if i and i not in known]
    return out


def _account_in_words(prompt: str, account: str, namespace: str | None) -> bool:
    """A ServiceAccount subject `namespace:name` said in words: "service account ci in namespace shop", or "service
    account ci" when it is in the namespace of the binding."""
    sa_ns, sep, sa_name = account.partition(":")
    if not sep or not sa_ns or not sa_name:
        return False
    named = rf"(?i)\b(?:service\s*accounts?|serviceaccounts?|sa)\s+{re.escape(sa_name)}(?![\w-])"
    stated_ns = [m.group(1) or m.group(2) for m in re.finditer(
        rf"{named}\s+(?:in|of|from)\s+(?:the\s+)?(?:namespace\s+([a-z0-9](?:[-a-z0-9]*[a-z0-9])?)|([a-z0-9](?:[-a-z0-9]*[a-z0-9])?)\s+namespace)", prompt)]
    if stated_ns:
        # The namespace written for that account is the one; another namespace elsewhere does not count.
        return all(ns == sa_ns for ns in stated_ns)
    return sa_ns == namespace and re.search(named, prompt) is not None


def _ports_in_words(prompt: str, port: str, target: str) -> bool:
    """A Service port written in words: "port 80 targeting port 8080", "port 80 to container port 8080", "on port 80"
    (no target: the same port)."""
    link = r"(?:target(?:ing|s)?|to|forward(?:ing|s|ed)?\s+to|mapped\s+to|routing\s+to|->)"
    if not target or target == port:
        # The port alone, not followed by a link to another port it forwards to.
        return any(
            not re.match(rf"(?i)[^.;\n]{{0,40}}?\b{link}\s+(?:the\s+)?(?:target\s+|container\s+|pod\s+)?(?:ports?\s+)?(?!{port}(?!\d))\d+", prompt[m.end():])
            for m in re.finditer(rf"(?i)\bports?\s+{port}(?!\d)", prompt)
        )
    return re.search(rf"(?i)\bports?\s+{port}(?!\d)[^.;\n]{{0,40}}?\b{link}\s+(?:the\s+)?(?:target\s+|container\s+|pod\s+)?(?:ports?\s+)?{target}(?!\d)", prompt) is not None


def _unstated(values, prompt: str) -> list[str]:
    return [str(v) for v in values if not stated(prompt, v)]


def _literal_unstated(values, prompt: str) -> list[str]:
    """Values (a Secret's or ConfigMap's) that are not written in the request as they are; never echoed back."""
    return [v for v in values if not isinstance(v, str) or not stated(prompt, v)]


def _labels(selector: str) -> dict | None:
    """`k=v,k2=v2` as a label map, or None for anything else (kubectl's generators take equality selectors only)."""
    out = {}
    for part in [s.strip() for s in selector.split(",") if s.strip()]:
        key, sep, value = part.partition("=")
        if not sep or not key or "!" in key or "=" in value:
            return None
        out[key.strip()] = value.strip()
    return out or None


def _container_name(image: str) -> str:
    """The container name kubectl gives an image: its last path segment without tag or digest."""
    name = image.split("@", 1)[0].rsplit("/", 1)[-1].split(":", 1)[0]
    return re.sub(r"[^a-z0-9-]", "-", name.lower()).strip("-") or "app"


class Generator(RequestAction):
    request_family = "create"
    reversible = True
    verbs = ("create", "update")
    # A created object does not say who created it: an attempt that failed before sending is not retried.
    retry_before_write = False
    kind = ""
    api_version = "v1"
    namespaced = True
    kind_words = ""
    # Words that must not stand before, or follow at once, the kind's words in a request that asks for it (`_gate`).
    gate_skip: str | None = None
    gate_next_not: str | None = None
    # Words for what this object can state and the generator has no field for, looked for outside the values the model read
    # (`states_beyond`); `beyond` is the same looked for anywhere in the request.
    unheld: re.Pattern | None = _beyond(_METADATA)
    # A Secret's values or a credential: the proposal's `touches_secrets`.
    touches_secrets = False
    # kubectl's own label on what it creates (`app=<name>`), for the kinds it sets it on.
    labelled = False
    common_fields = '"name": "<the object name as written>", "namespace": "<as written, or null>", '

    def accepts(self, prompt):
        return policy._asks(_gate(self.kind_words, skip=self.gate_skip, next_not=self.gate_next_not) + _replace_gate(self.kind_words), prompt, reported=True)

    @property
    def extract_fields(self):
        return self.common_fields + self.fields

    fields = ""

    async def build(self, ctx, p: dict, prompt: str, name: str, namespace: str | None) -> dict:
        """The object, built from the request's values; `Refuse` when they do not make one."""
        raise NotImplementedError

    async def analyse(self, ctx, body: dict, namespace: str | None) -> dict:
        """`{"risks", "notes"}` this object adds to the generic rating."""
        return {"risks": [], "notes": []}

    def other_namespaces(self, p: dict) -> list[str]:
        """Namespaces the model read as another object's, not the created one's."""
        return []

    def title(self, name: str, namespace: str | None, replace: bool) -> str:
        return f"{'Replace' if replace else 'Create'} {self.kind} {namespace + '/' if namespace else ''}{name}"

    def _manifest(self, name: str, namespace: str | None, **rest) -> dict:
        meta = {"name": name, **({"namespace": namespace} if namespace else {}), **({"labels": {"app": name}} if self.labelled else {})}
        return {"apiVersion": self.api_version, "kind": self.kind, "metadata": meta, **rest}

    async def plan_request(self, ctx, target, params):
        p, prompt = params, ctx.prompt or ""
        name = str(p.get("name") or "").strip()
        if not name or not stated(prompt, name):
            raise Refuse(f"The name of the {self.kind} to create is not written in the request, so nothing was proposed. Name it, e.g. \"kubectl create {self.example}\".")
        namespace = None
        if self.namespaced:
            command = [" ".join(strings(p.get("command")))]
            if every_namespace(prompt, command):
                raise NotCovered("an object in every namespace")
            namespace = await request_namespace(ctx, p.get("namespace"), names=[name], others=self.other_namespaces(p), without=command)
            if not namespace:
                raise Refuse(f"A {self.kind} lives in a namespace and the request names none (and none is set by default).")
        field = states_beyond(prompt, self.unheld, p) if self.unheld else None
        if field:
            raise NotCovered(f"{field}, which {self.name} has no field for")
        body = await self.build(ctx, p, prompt, name, namespace)
        found = await ctx.tool("inspect_objects")({"kind": self.kind, "apiVersion": self.api_version, "namespace": namespace, "names": [name], "facts": False})
        where = f" in namespace {namespace}" if namespace else ""
        exists = bool(found.get("objects"))
        op, replace = self.operation(body, name, namespace, exists)
        if op is None:
            raise Refuse(replace)
        if replace and not asks_replace(prompt, self.kind, name, p):
            raise Refuse(f"{self.kind} {name} already exists{where}, and create does not change an existing object (as kubectl create refuses it). "
                         "Nothing was proposed. Ask to replace it to have it replaced whole.")
        extra = await self.analyse(ctx, body, namespace)
        risks, notes = list(extra["risks"]), list(extra["notes"])
        if replace:
            risks.append({"level": "high", "message": f"{self.kind} {name}{where} exists and is replaced whole: whatever it holds that this object does not is dropped, and what it held is not kept here to put back."})
        return {
            "operations": [op],
            "fields": {"replace": replace},
            "action_name": self.title(name, namespace, replace),
            "before": {"exists": exists},
            # The object as people are shown it, from the dry run.
            "after": lambda checked: {"object": checked["operations_display"][0].get("body")},
            "risks": risks,
            "notes": notes,
            "reversible": not replace,
            "touches_secrets": self.touches_secrets,
            "gitops": {"nothing_to_persist": "Nothing to persist from here: an object created by hand is not in Git; add it there if Git should keep it."},
        }

    def operation(self, body: dict, name: str, namespace: str | None, exists: bool) -> tuple[dict | None, object]:
        """`(operation, replaces an existing object)`, or `(None, why not)`."""
        op = {"verb": "update" if exists else "create", "apiVersion": self.api_version, "kind": self.kind, "name": name, "body": body}
        if namespace:
            op["namespace"] = namespace
        return op, exists

    def in_place(self, ops, observed):
        # A create leaves an object behind; a replace leaves nothing that tells this agent's write from another's.
        return all(op["verb"] == "create" and now.get("exists") for op, now in zip(ops, observed))


# ---------------------------------------------------------------- one per kind


class CreateSecret(Generator):
    name = "create_secret"
    kind = "Secret"
    touches_secrets = True
    kind_words = r"secrets?"
    example = "secret generic db-creds --from-literal=password=... -n shop"
    prompt_line = "create a Secret (kubectl create secret generic / tls / docker-registry) from values or other Secrets' keys."
    fields = (
        '"secret_type": "generic" | "tls" | "docker-registry", '
        '"data": [{"key": "<key as written; tls.crt and tls.key for tls>", "value": "<the value exactly as written, or null>", '
        '"from_secret": {"namespace": "<as written or null>", "name": "<as written>", "key": "<as written>"} or null}], '
        '"docker_server": "<as written or null>", "docker_username": "<as written or null>", "docker_password": "<as written or null>", '
        '"docker_email": "<as written or null>"'
    )
    unheld = _beyond(_METADATA + r"|immutable")
    _TYPES = {"generic": "Opaque", "tls": "kubernetes.io/tls", "docker-registry": "kubernetes.io/dockerconfigjson"}
    # A type the request writes: Kubernetes' own names anywhere, any other word after "type".
    _TYPE_WRITTEN = re.compile(r"(?i)(?<![\w.-])((?:bootstrap\.)?kubernetes\.io/(?:tls|dockerconfigjson|dockercfg|basic-auth|ssh-auth|service-account-token|token))(?![\w-])"
                               r"|(?:--type[=\s]+|\bof\s+type\s+|\btype\s*[=:]\s*)[\"'`]?([\w.-]+(?:/[\w.-]+)?)|\b((?:basic|ssh)[\s-]auth(?:entication)?)\s+secret\b")

    def other_namespaces(self, p):
        return [str(e["from_secret"].get("namespace") or "") for e in p.get("data") or [] if isinstance(e, dict) and isinstance(e.get("from_secret"), dict)]

    def _check_type(self, kind: str, prompt: str, keys: set[str]) -> None:
        for m in self._TYPE_WRITTEN.finditer(prompt):
            written = next(g for g in m.groups() if g).rstrip(".")
            if written.lower() not in (kind, self._TYPES[kind].lower(), self._TYPES[kind].rpartition("/")[2]) and not ("type" in keys and re.match(r"(?i)type\s*[=:]", m.group(0))):
                raise NotCovered(f"the Secret type {written}")

    def _value(self, entry: dict, prompt: str, namespace: str) -> tuple[object, str | None]:
        ref = entry.get("from_secret")
        if isinstance(ref, dict) and ref.get("name"):
            source_ns = str(ref.get("namespace") or namespace)
            if _unstated([ref.get("name"), ref.get("key")] + ([ref["namespace"]] if ref.get("namespace") else []), prompt):
                return None, f"the Secret key {entry.get('key')} is read from is not named in the request as it is"
            return {"$secretRef": {"namespace": source_ns, "name": str(ref["name"]), "key": str(ref.get("key"))}}, None
        value = entry.get("value")
        if _literal_unstated([value], prompt):
            return None, f"the value of key {entry.get('key')} is not written in the request as it is"
        if not any(written_beside(prompt, label, value) for label in self._labels(str(entry.get("key")))):
            # Never echoed: the value is a credential.
            return None, f"the value of key {entry.get('key')} is not written beside its key in the request (key=value)"
        return value, None

    @staticmethod
    def _labels(key: str) -> tuple[str, ...]:
        """Where a key's value is written: the key itself, or kubectl secret tls's --cert / --key for a tls Secret."""
        return {"tls.crt": ("tls.crt", "cert", "certificate"), "tls.key": ("tls.key", "key")}.get(key, (key,))

    async def build(self, ctx, p, prompt, name, namespace):
        kind = str(p.get("secret_type") or "generic").lower()
        if kind not in self._TYPES or (kind != "generic" and not re.search(rf"(?i)\b{re.escape(kind)}\b", prompt)):
            raise Refuse(f"The Secret type {kind!r} is not one of generic, tls, docker-registry as the request states it. Nothing was proposed.")
        self._check_type(kind, prompt, {str(e.get("key")).lower() for e in p.get("data") or [] if isinstance(e, dict)})
        values: dict = {}
        if kind == "docker-registry":
            server, user, email = (str(p.get(k) or "") for k in ("docker_server", "docker_username", "docker_email"))
            password = p.get("docker_password")
            entries = [e for e in p.get("data") or [] if isinstance(e, dict) and e.get("key") == ".dockerconfigjson"]
            if entries:
                value, why = self._value(entries[0], prompt, namespace)
                if why:
                    raise Refuse(f"Nothing was proposed: {why}.")
                values[".dockerconfigjson"] = value
            else:
                beside = (policy.labelled(prompt, ("docker-server", "server", "registry"), server) and policy.labelled(prompt, ("docker-username", "username", "user"), user)
                          and policy.labelled(prompt, ("docker-password", "password"), password) and (not email or policy.labelled(prompt, ("docker-email", "email"), email)))
                if not server or not user or not beside or _unstated([server, user] + ([email] if email else []), prompt) or _literal_unstated([password], prompt):
                    raise Refuse("A docker-registry Secret needs the registry server, username and password written in the request (or a "
                                         "whole .dockerconfigjson read from another Secret by reference). Nothing was proposed.")
                auth = base64.b64encode(f"{user}:{password}".encode("utf-8")).decode("ascii")
                entry = {"username": user, "password": password, "auth": auth, **({"email": email} if email else {})}
                values[".dockerconfigjson"] = json.dumps({"auths": {server: entry}}, sort_keys=True)
        else:
            for entry in p.get("data") or []:
                if not isinstance(entry, dict) or not entry.get("key"):
                    continue
                key = str(entry["key"])
                if kind == "generic" and not stated(prompt, key):
                    raise Refuse(f"Key {key} is not written in the request. Nothing was proposed.")
                value, why = self._value(entry, prompt, namespace)
                if why:
                    raise Refuse(f"Nothing was proposed: {why}.")
                values[key] = value
            unread = (_unread_key(prompt, values) or _unread_pair(prompt, values)) if kind == "generic" else None
            if unread:
                raise NotCovered(f"key {unread}, which was not read")
            if kind == "tls" and set(values) != {"tls.crt", "tls.key"}:
                raise Refuse("A tls Secret needs a certificate (tls.crt) and a key (tls.key), written in the request or read from another Secret. Nothing was proposed.")
        return self._manifest(name, namespace, type=self._TYPES[kind], stringData=values)

    async def analyse(self, ctx, body, namespace):
        notes = ["Values are shown as [SET len<..]: never their content. A value read from another Secret ($secretRef) is read only when the approved change runs."]
        return {"risks": [], "notes": notes}


class CreateConfigMap(Generator):
    name = "create_configmap"
    kind = "ConfigMap"
    kind_words = r"configmaps?|config\s*maps?|cm"
    example = "configmap app-config --from-literal=mode=fast -n shop"
    prompt_line = (
        "create a ConfigMap (kubectl create configmap) from key/value pairs written in the request; also when the "
        "request asks to replace an existing ConfigMap of that name with them (one change, not two)."
    )
    fields = '"data": [{"key": "<key as written>", "value": "<value exactly as written>"}]'
    unheld = _beyond(_METADATA + r"|immutable|binary\s*data")

    async def build(self, ctx, p, prompt, name, namespace):
        data = {}
        for entry in p.get("data") or []:
            if not isinstance(entry, dict) or not entry.get("key"):
                continue
            if not stated(prompt, entry["key"]) or _literal_unstated([entry.get("value")], prompt):
                raise Refuse(f"Key {entry['key']} or its value is not written in the request as it is. Nothing was proposed.")
            if not written_beside(prompt, str(entry["key"]), entry.get("value")):
                raise Refuse(f"The value of key {entry['key']} is not written beside its key in the request (key=value). Nothing was proposed.")
            data[str(entry["key"])] = entry["value"]
        unread = _unread_key(prompt, data) or _unread_pair(prompt, data)
        if unread:
            raise NotCovered(f"key {unread}, which was not read")
        return self._manifest(name, namespace, data=data)


class CreateNamespace(Generator):
    name = "create_namespace"
    kind = "Namespace"
    namespaced = False
    kind_words = r"namespaces?|ns"
    example = "namespace team-a"
    prompt_line = "create a Namespace (kubectl create namespace)."
    common_fields = '"name": "<the namespace name as written>"'

    async def build(self, ctx, p, prompt, name, namespace):
        return self._manifest(name, None)


class CreateServiceAccount(Generator):
    name = "create_serviceaccount"
    kind = "ServiceAccount"
    kind_words = r"serviceaccounts?|service\s+accounts?|sa"
    example = "serviceaccount builder -n shop"
    prompt_line = "create a ServiceAccount (kubectl create serviceaccount)."
    unheld = _beyond(_METADATA + r"|(?:image\s*)?pull\s*secrets?|auto\s*-?mount\w*|iam\s+role")

    async def build(self, ctx, p, prompt, name, namespace):
        return self._manifest(name, namespace)


class CreateRole(Generator):
    name = "create_role"
    kind = "Role"
    api_version = f"{_RBAC_GROUP}/v1"
    kind_words = r"roles?"
    gate_skip = "cluster"
    gate_next_not = r"\s+bindings?\b"
    example = "role pod-reader --verb=get,list --resource=pods -n shop"
    prompt_line = "create a Role (kubectl create role) with the verbs, resources and resource names written in the request."
    fields = ('"verbs": ["<each verb as written>"], "resources": ["<each resource as written, e.g. pods, deployments.apps, pods/log>"], '
              '"resource_names": ["<as written>"]')
    cluster_fields = False
    unheld = _beyond(_METADATA + r"|aggregat(?:e[sd]?|ion|ing)(?:\s+rules?)?")

    async def build(self, ctx, p, prompt, name, namespace):
        verbs, resources, names = strings(p.get("verbs")), strings(p.get("resources")), strings(p.get("resource_names"))
        urls = strings(p.get("non_resource_urls")) if self.cluster_fields else []
        unstated = _unstated(verbs + resources + names + urls, prompt)
        bad = [v for v in verbs if v.lower() not in _RBAC_VERBS]
        if unstated or bad or not verbs or not (resources or urls):
            raise Refuse("A role needs verbs and resources written in the request" + (f" (not written as they are: {', '.join(unstated)})" if unstated else "")
                                 + (f" (not RBAC verbs: {', '.join(bad)})" if bad else "") + ". Nothing was proposed.")
        # Each resource's API group, as kubectl finds it: from discovery.
        groups: dict[str, list[str]] = {}
        for resource in resources:
            if resource == "*":
                groups.setdefault("*", []).append("*")
                continue
            base, _, sub = resource.partition("/")
            kind = (await ctx.tool("inspect_objects")({"kind": base, "facts": False})).get("kind")
            if not kind:
                raise Refuse(f"The API server serves no resource {base!r}. Nothing was proposed.")
            groups.setdefault(kind["group"], []).append(kind["plural"] + (f"/{sub}" if sub else ""))
        verbs = [v.lower() for v in verbs]
        await self._check_all_read(ctx, prompt, verbs, resources, [name, *names, *urls])
        rules = [{"apiGroups": [group], "resources": sorted(set(res)), "verbs": verbs, **({"resourceNames": names} if names else {})}
                 for group, res in groups.items()]
        if urls:
            rules.append({"nonResourceURLs": urls, "verbs": verbs})
        return self._manifest(name, namespace, rules=rules)

    @staticmethod
    async def _check_all_read(ctx, prompt: str, verbs: list[str], resources: list[str], other: list[str]) -> None:
        """A verb or a resource the request lists with those that were read is granted too: `NotCovered` when it was not read."""
        flags = {f: [w.lower() for m in re.finditer(rf"--{f}[=\s]+([\w./,*-]+)", prompt) for w in m.group(1).split(",") if w] for f in ("verb", "resource")}
        unread = [v for v in (*_listed_with(asked_text(prompt), verbs), *flags["verb"]) if v in _RBAC_VERBS and v not in verbs]
        known = {r.lower() for r in (*resources, *other)}
        for item in dict.fromkeys((*_listed_with(asked_text(prompt), resources), *flags["resource"])):
            if item in known or item in _RBAC_VERBS or unread:
                continue
            kind = (await ctx.tool("inspect_objects")({"kind": item.partition("/")[0], "facts": False})).get("kind")
            if kind and not any(kind["plural"] == r.partition("/")[0].partition(".")[0].lower() for r in resources):
                unread.append(item)
        if unread:
            raise NotCovered(f"{', '.join(unread)}, which was not read")


class CreateClusterRole(CreateRole):
    name = "create_clusterrole"
    kind = "ClusterRole"
    namespaced = False
    kind_words = r"clusterroles?|cluster\s+roles?"
    example = "clusterrole pod-reader --verb=get,list --resource=pods"
    prompt_line = "create a ClusterRole (kubectl create clusterrole) with the verbs, resources, resource names and non-resource URLs written in the request."
    common_fields = '"name": "<the object name as written>", '
    fields = CreateRole.fields + ', "non_resource_urls": ["<as written>"]'
    cluster_fields = True


class CreateRoleBinding(Generator):
    name = "create_rolebinding"
    kind = "RoleBinding"
    api_version = f"{_RBAC_GROUP}/v1"
    kind_words = r"rolebindings?|role\s+bindings?"
    gate_skip = "cluster"
    example = "rolebinding read-pods --role=pod-reader --user=jane -n shop"
    prompt_line = "create a RoleBinding (kubectl create rolebinding) of a Role or ClusterRole to users, groups and ServiceAccounts."
    fields = ('"role": "<Role name as written, or null>", "clusterrole": "<ClusterRole name as written, or null>", '
              '"users": ["<as written>"], "groups": ["<as written>"], "serviceaccounts": ["<namespace:name as written>"]')

    async def build(self, ctx, p, prompt, name, namespace):
        # "Cluster role view" is one label: its "role" is not the Role's.
        prompt = re.sub(r"(?i)\bcluster[\s-]+role(?![\w])", "clusterrole", prompt)
        role, clusterrole = str(p.get("role") or "").strip() if self.kind == "RoleBinding" else "", str(p.get("clusterrole") or "").strip()
        users, groups, accounts = strings(p.get("users")), strings(p.get("groups")), strings(p.get("serviceaccounts"))
        in_words = [a for a in accounts if _account_in_words(prompt, a, namespace)]
        unstated = _unstated([v for v in (role, clusterrole) if v] + users + groups + [a for a in accounts if a not in in_words], prompt)
        if unstated or bool(role) == bool(clusterrole) or not (users or groups or accounts):
            raise Refuse("A binding needs one role (or cluster role) and at least one user, group or ServiceAccount written in the request"
                                 + (f" (not written as they are: {', '.join(unstated)})" if unstated else "") + ". Nothing was proposed.")
        # A name the request writes beside another field (--user=jane given as a group, --role=x as a cluster role) is refused.
        labels = {"role": ("role",), "clusterrole": ("clusterrole", "cluster-role", "cluster role"), "users": ("user", "users"),
                  "groups": ("group", "groups"), "serviceaccounts": ("serviceaccount", "serviceaccounts", "service-account", "service account", "sa")}
        given = {"role": [role] if role else [], "clusterrole": [clusterrole] if clusterrole else [], "users": users, "groups": groups, "serviceaccounts": accounts}
        for field, values in given.items():
            for value in values:
                elsewhere = [f for f in labels if f != field and policy.labelled(prompt, labels[f], value)]
                if elsewhere and not policy.labelled(prompt, labels[field], value):
                    raise Refuse(f"{value} is written beside {labels[elsewhere[0]][0]} in the request, not {labels[field][0]}. Nothing was proposed.")
        subjects = [{"kind": "User", "apiGroup": _RBAC_GROUP, "name": u} for u in users] + [{"kind": "Group", "apiGroup": _RBAC_GROUP, "name": g} for g in groups]
        for account in accounts:
            sa_ns, sep, sa_name = account.partition(":")
            if not sep or not sa_ns or not sa_name:
                raise Refuse(f"ServiceAccount {account!r} is not written as namespace:name. Nothing was proposed.")
            subjects.append({"kind": "ServiceAccount", "namespace": sa_ns, "name": sa_name})
        ref = {"apiGroup": _RBAC_GROUP, "kind": "Role" if role else "ClusterRole", "name": role or clusterrole}
        return self._manifest(name, namespace, roleRef=ref, subjects=subjects)

    def other_namespaces(self, p):
        return [a.partition(":")[0] for a in strings(p.get("serviceaccounts"))]

    async def analyse(self, ctx, body, namespace):
        ref = body["roleRef"]
        # Binding cluster-admin or everyone is rated by the generic layer from the object it writes; the role it binds
        # is read here.
        risks, notes = [], []
        found = await ctx.tool("inspect_objects")({"kind": ref["kind"], "apiVersion": f"{_RBAC_GROUP}/v1", "namespace": namespace if ref["kind"] == "Role" else None,
                                                   "names": [ref["name"]]})
        if found.get("objects"):
            risks += operations.rbac_rule_risks((found["objects"][0].get("facts") or {}).get("rules"), f"{ref['kind']} {ref['name']}, which it binds,")
        else:
            notes.append(f"{ref['kind']} {ref['name']} does not exist: the binding grants nothing until it does, and then whatever it grants.")
        return {"risks": risks, "notes": notes}


class CreateClusterRoleBinding(CreateRoleBinding):
    name = "create_clusterrolebinding"
    kind = "ClusterRoleBinding"
    namespaced = False
    kind_words = r"clusterrolebindings?|cluster\s+role\s+bindings?"
    example = "clusterrolebinding read-nodes --clusterrole=node-reader --group=ops"
    prompt_line = "create a ClusterRoleBinding (kubectl create clusterrolebinding) of a ClusterRole to users, groups and ServiceAccounts."
    common_fields = '"name": "<the object name as written>", '
    fields = ('"clusterrole": "<ClusterRole name as written>", "users": ["<as written>"], "groups": ["<as written>"], '
              '"serviceaccounts": ["<namespace:name as written>"]')


class CreateQuota(Generator):
    name = "create_quota"
    kind = "ResourceQuota"
    kind_words = r"quotas?|resourcequotas?|resource\s+quotas?"
    example = "quota team-a --hard=pods=10,requests.cpu=4 -n team-a"
    prompt_line = "create a ResourceQuota (kubectl create quota) with the hard limits written in the request."
    fields = '"hard": [{"resource": "<the quota\'s resource name, e.g. pods, cpu, requests.cpu (\\"cpu requests\\"), limits.memory (\\"memory limits\\")>", "value": "<as written>"}]'
    unheld = _beyond(_METADATA + r"|scopes?|scope\s*selector")

    @staticmethod
    def _names(resource: str) -> tuple[str, ...]:
        """How a request may write a quota's resource: its name, its singular or plural, and "cpu requests" for
        requests.cpu. A bare "cpu" is the resource cpu only."""
        part, dot, what = resource.partition(".")
        if dot and part in ("requests", "limits"):
            return (resource, f"{what} {part}", f"{what} {part[:-1]}", f"{part} {what}", f"{part[:-1]} {what}")
        return (resource, resource[:-1] if resource.endswith("s") else f"{resource}s", *(("pvc", "pvcs") if resource == "persistentvolumeclaims" else ()),
                *(("load balancer", "load balancers") if resource == "services.loadbalancers" else ()))

    def _beside(self, prompt: str, resource: str, value: str) -> bool:
        if resource in ("cpu", "memory") and re.search(rf"(?i)(?<![\w.]){re.escape(value)}\s+{resource}\s+(?:limits?|requests?)\b", prompt):
            return False  # "4 cpu limits" is limits.cpu
        return policy.labelled(prompt, self._names(resource), value, number_first=True)

    def _times(self, prompt: str, resource: str, value: str) -> int:
        """How often the request writes this limit ("1 load balancer services.loadbalancers=1"); at least once."""
        names = "|".join(sorted(map(re.escape, self._names(resource)), key=len, reverse=True))
        v = re.escape(value)
        found = re.findall(rf"(?i)(?<![\w.])(?:{names})(?:\s*[=:]\s*|\s+(?:to\s+|of\s+)?){v}(?![\w-])|(?<![\w.=-]){v}\s+(?:{names})(?![\w-])", prompt)
        return max(1, len(found))

    async def build(self, ctx, p, prompt, name, namespace):
        hard = {}
        for entry in p.get("hard") or []:
            if not isinstance(entry, dict):
                continue
            resource, value = str(entry.get("resource") or ""), str(entry.get("value") or "")
            if not resource or _unstated([value], prompt) or not any(stated_word(prompt, word) for word in self._names(resource)):
                raise Refuse(f"The limit {resource}={value} is not written in the request as it is. Nothing was proposed.")
            # "configmaps=500", "configmaps: 500", or in words "500 configmaps", "4 CPUs", "cpu requests to 4".
            if not self._beside(prompt, resource, value):
                raise Refuse(f"The value {value} is not written beside {resource} in the request ({resource}={value}). Nothing was proposed.")
            hard[resource] = value
        if not hard:
            raise Refuse("A quota needs at least one hard limit written in the request. Nothing was proposed.")
        # Each limit is one number: one more than was read is a limit that would be lost.
        rest = asked_text(prompt)
        for text in (name, namespace):
            rest = re.sub(rf"(?<![\w-]){re.escape(text)}(?![\w-])", " ", rest)
        if len(re.findall(r"(?<![\w./@-])\d+(?:\.\d+)?[A-Za-z]{0,2}(?![\w-])", rest)) > sum(self._times(rest, resource, value) for resource, value in hard.items()):
            raise NotCovered("a limit that was not read")
        return self._manifest(name, namespace, spec={"hard": hard})

    async def analyse(self, ctx, body, namespace):
        return {"risks": [{"level": "medium", "message": f"From now on a create or update in namespace {namespace} that would go past these limits is refused, workloads' new pods included."}], "notes": []}


# A class whose pods preempt others is the default; only the other policy is one the request must state.
_NO_PREEMPTION = re.compile(r"(?i)(?<!\w)(?:non-?\s?pre-?empt\w*|(?:never|not|\w+n['’]t|no|without)\s+(?:\w+\s+)?pre-?empt\w*|--preemption-policy\S*|pre-?emption\s*policy)(?!\w)")


class CreatePriorityClass(Generator):
    name = "create_priorityclass"
    kind = "PriorityClass"
    api_version = "scheduling.k8s.io/v1"
    namespaced = False
    kind_words = r"priorityclass(?:es)?|priority\s+class(?:es)?"
    example = "priorityclass high --value=1000 --description=..."
    prompt_line = "create a PriorityClass (kubectl create priorityclass) with the value, global default, description and preemption policy written in the request."
    common_fields = '"name": "<the object name as written>", '
    fields = ('"value": <int>, "global_default": <true only when the request asks for it>, "description": "<as written or null>", '
              '"preemption_policy": "Never" | "PreemptLowerPriority" | null')
    _GLOBAL_DEFAULT = re.compile(r"(?i)\bglobal[\s_-]*default\b")
    _NOT_GLOBAL = re.compile(r"(?i)\b(?:not|never|without|no|isn'?t|don'?t)\b[^.;,\n]{0,30}\bglobal[\s_-]*default\b|\bglobal[\s_-]*default\s*(?:[=:]|is|to|set\s+to)?\s*(?:false|no|off)\b")

    async def build(self, ctx, p, prompt, name, namespace):
        value = stated_number(prompt, p.get("value"))
        if value is None:
            raise Refuse("A PriorityClass needs its value written in the request. Nothing was proposed.")
        body = self._manifest(name, None, value=value)
        if self._GLOBAL_DEFAULT.search(prompt) and not self._NOT_GLOBAL.search(prompt):
            if p.get("global_default") is not True:
                raise NotCovered("a global default that was not read")
            body["globalDefault"] = True
        description = str(p.get("description") or "")
        if description:
            if description not in prompt:
                raise Refuse("The description is not written in the request as it is. Nothing was proposed.")
            body["description"] = description
        elif states_beyond(prompt, _beyond(r"description|described\s+as"), p):
            raise NotCovered("a description that was not read")
        preemption = str(p.get("preemption_policy") or "")
        if not preemption and states_beyond(prompt, _NO_PREEMPTION, p):
            raise NotCovered("a preemption policy that was not read")
        if preemption:
            if preemption not in ("Never", "PreemptLowerPriority") or not re.search(re.escape(preemption), prompt, re.I):
                raise Refuse("The preemption policy is not written in the request as Never or PreemptLowerPriority. Nothing was proposed.")
            body["preemptionPolicy"] = preemption
        return body

    async def analyse(self, ctx, body, namespace):
        risks = []
        if body.get("globalDefault"):
            risks.append({"level": "high", "message": "It is the global default: every new pod that names no priority class gets its value."})
        if body.get("preemptionPolicy") != "Never":
            risks.append({"level": "medium", "message": f"Pods with it may preempt (evict) pods of lower priority to be scheduled (value {body['value']})."})
        return {"risks": risks, "notes": []}


_MIN_AVAILABLE = ("min-available", "minAvailable", "min available", "minimum available", "at least")
_MAX_UNAVAILABLE = ("max-unavailable", "maxUnavailable", "max unavailable", "maximum unavailable", "at most")


class CreatePodDisruptionBudget(Generator):
    name = "create_poddisruptionbudget"
    kind = "PodDisruptionBudget"
    api_version = "policy/v1"
    kind_words = r"pdbs?|poddisruptionbudgets?|pod\s+disruption\s+budgets?"
    example = "poddisruptionbudget web --selector=app=web --min-available=1 -n shop"
    prompt_line = "create a PodDisruptionBudget (kubectl create poddisruptionbudget) for the pods of a label selector."
    # Labels are how it says which pods it is for.
    unheld = _beyond(r"annotations?|annotated|finalizers?|unhealthy\s*pod\w*(?:\s+eviction\s+policy)?")
    fields = '"selector": "<label selector as written, e.g. app=web>", "min_available": "<as written or null>", "max_unavailable": "<as written or null>"'

    async def build(self, ctx, p, prompt, name, namespace):
        selector = str(p.get("selector") or "").strip()
        labels = _labels(selector) if selector else None
        if not selector or (labels and selector not in prompt and not all(written_beside(prompt, k, v, "label") for k, v in labels.items())):
            # "For the checkout deployment": the generic way reads the workload's labels.
            raise NotCovered("which pods the budget is for")
        bounds = {k: _as_written(prompt, p.get(k)) for k in ("min_available", "max_unavailable") if p.get(k) not in (None, "")}
        if not labels or len(bounds) != 1 or None in bounds.values():
            raise Refuse("A PodDisruptionBudget needs an equality label selector (k=v) and exactly one of min available or max unavailable, "
                                 "written in the request. Nothing was proposed.")
        key, value = next(iter(bounds.items()))
        own, other = (_MIN_AVAILABLE, _MAX_UNAVAILABLE) if key == "min_available" else (_MAX_UNAVAILABLE, _MIN_AVAILABLE)
        if policy.labelled(prompt, other, value, number_first=True) and not policy.labelled(prompt, own, value, number_first=True):
            raise Refuse(f"{value} is written beside the other bound ({other[0]}) in the request, not {own[0]}. Nothing was proposed.")
        value = str(p[key])
        number = int(value) if value.isdigit() else value
        field = "minAvailable" if key == "min_available" else "maxUnavailable"
        return self._manifest(name, namespace, spec={"selector": {"matchLabels": labels}, field: number})

    async def analyse(self, ctx, body, namespace):
        return {"risks": [{"level": "medium", "message": "Evictions (drains, node upgrades, Cluster Autoscaler scale-down) that would break this budget are refused until it allows them."}], "notes": []}


def _image_and_command(p: dict, prompt: str) -> tuple[list[str], list[str], str | None]:
    images, command = strings(p.get("image")), strings(p.get("command"))
    if not images or _unstated(images, prompt) or not all(policy.valid_image(i) for i in images):
        return [], [], "the image is not written in the request as a full image reference"
    if _literal_unstated(command, prompt):
        return [], [], "the command is not written in the request word for word"
    return images, command, None


_REPLICA_WORDS = ("replicas", "replica", "instances", "instance", "copies", "copy", "pods", "pod")


class CreateDeployment(Generator):
    name = "create_deployment"
    kind = "Deployment"
    api_version = "apps/v1"
    kind_words = r"deployments?|deploy"
    unheld = None
    example = "deployment web --image=nginx:1.27 --replicas=2 -n shop"
    labelled = True
    beyond = _beyond(_POD_FIELDS)
    prompt_line = "create a Deployment (kubectl create deployment) from images, replicas, a port and a command written in the request."
    fields = '"image": ["<full image reference as written>"], "replicas": <int or null>, "port": <int or null>, "command": ["<each word as written>"]'

    async def build(self, ctx, p, prompt, name, namespace):
        images, command, why = _image_and_command(p, prompt)
        if why:
            raise Refuse(f"Nothing was proposed: {why}.")
        replicas, written = 1, None
        if p.get("replicas") is not None:
            replicas = artifact_int(p["replicas"])
            written = _as_written(prompt, replicas) if isinstance(replicas, int) and not isinstance(replicas, bool) else None
        port = stated_number(prompt, p.get("port")) if p.get("port") is not None else None
        # Each number beside its own field: "--replicas=2 --port=8080" never gives 8080 replicas.
        if p.get("replicas") is not None and (written is None or not policy.labelled(prompt, _REPLICA_WORDS, written, number_first=True)):
            replicas = None
        if port is not None and not policy.labelled(prompt, ("port", "ports", "container-port"), port, number_first=True):
            port = None
        if replicas is None or (p.get("port") is not None and port is None):
            raise Refuse("The replicas or the port is not written in the request. Nothing was proposed.")
        asked = asked_text(prompt)
        if p.get("replicas") is None and re.search(rf"(?i)(?<![\w.-]){amounts.NUMBER}\s+(?:{'|'.join(_REPLICA_WORDS)})\b|\breplicas?\s*(?:[=:]|\bto\b|\bof\b)?\s*{amounts.NUMBER}", asked):
            raise NotCovered("a replica count that was not read")
        if p.get("port") is None and re.search(r"(?i)\bports?\s*(?:[=:]|\bto\b)?\s*\d", asked):
            raise NotCovered("a port that was not read")
        if port is not None and unread_ports(re.sub(r"\s--\s.*", "", prompt, flags=re.S), [port]):
            raise NotCovered("a second port")
        containers = [{"name": _container_name(image), "image": image} for image in images]
        if command:
            containers[0]["command"] = command
        if port:
            containers[0]["ports"] = [{"containerPort": port}]
        labels = {"app": name}
        return self._manifest(name, namespace, spec={"replicas": replicas, "selector": {"matchLabels": labels},
                                                    "template": {"metadata": {"labels": labels}, "spec": {"containers": containers}}})


class CreateService(Generator):
    name = "create_service"
    kind = "Service"
    kind_words = r"services?|svc"
    gate_next_not = r"\s+accounts?\b"
    # Labels are how it says which pods it selects.
    unheld = _beyond(r"finalizers?|publish\s*not\s*ready\w*")
    example = "service clusterip web --tcp=80:8080 -n shop"
    prompt_line = "create a Service (kubectl create service clusterip / nodeport / loadbalancer / externalname) selecting pods labelled app=<name>, or by the labels the request gives."
    labelled = True
    beyond = re.compile(
        r"(?i)\bsession\s*affinity\b|\bsticky\b|\b(?:external|internal)\s*traffic\s*policy\b|\bsource\s*ranges?\b|\bexternal\s*ips?\b|\bannotat(?:ed|ions?)\b"
        r"|(?<![\w-])(?:udp|sctp)(?![\w-])|\bload\s*balancer\s*ip\b"
    )
    fields = ('"selector": "<the labels of the pods it selects as k=v[,k2=v2], only when the request gives them, or null>", '
              '"service_type": "clusterip" | "nodeport" | "loadbalancer" | "externalname", "tcp": ["<port:targetPort as written>"], '
              '"node_port": <int or null>, "external_name": "<as written or null>", "headless": <true only when the request asks for clusterip None>')
    _TYPES = {"clusterip": "ClusterIP", "nodeport": "NodePort", "loadbalancer": "LoadBalancer", "externalname": "ExternalName"}

    async def build(self, ctx, p, prompt, name, namespace):
        kind = str(p.get("service_type") or "clusterip").lower()
        written = [t for t, word in self._TYPES.items() if writes_kind(prompt, word)]
        # ClusterIP is what Kubernetes makes of a Service whose type is not stated; any other type must be written.
        if kind not in self._TYPES or (kind not in written and (written or kind != "clusterip")):
            raise Refuse("The Service type is not written in the request as clusterip, nodeport, loadbalancer or externalname. Nothing was proposed.")
        spec: dict = {"type": self._TYPES[kind]}
        if kind == "externalname":
            external = str(p.get("external_name") or "")
            if not external or not stated(prompt, external):
                raise Refuse("An externalname Service needs the external name written in the request. Nothing was proposed.")
            spec["externalName"] = external
        ports = []
        for mapping in strings(p.get("tcp")):
            port, _, target = mapping.partition(":")
            if not port.isdigit() or (target and not target.isdigit()) or not (stated(prompt, mapping) or _ports_in_words(prompt, port, target)):
                raise Refuse(f"The port {mapping!r} is not written in the request as port[:targetPort]. Nothing was proposed.")
            ports.append({"name": f"{port}-{target or port}", "port": int(port), "targetPort": int(target or port), "protocol": "TCP"})
        headless = p.get("headless") is True and kind == "clusterip" and re.search(r"(?i)\bheadless\b|clusterip[= ]+[\"']?none", prompt) is not None
        # kubectl takes no ports for a headless Service.
        if kind != "externalname" and not ports and not headless:
            raise Refuse("A Service needs its ports (port:targetPort) written in the request. Nothing was proposed.")
        node_port = stated_number(prompt, p.get("node_port")) if p.get("node_port") is not None else None
        if p.get("node_port") is not None and (node_port is None or kind != "nodeport" or len(ports) != 1):
            raise Refuse("The node port is not written in the request for a single-port nodeport Service. Nothing was proposed.")
        if node_port is not None and not policy.labelled(prompt, ("node-port", "nodeport", "node port"), node_port, number_first=True):
            raise Refuse(f"The node port {node_port} is not written beside the node port in the request (--node-port={node_port}). Nothing was proposed.")
        if node_port:
            ports[0]["nodePort"] = node_port
        elif re.search(r"(?i)\bnode[\s-]?port\s*(?:[=:]|\bis\b|\bof\b|\bto\b)?\s*\d", prompt):
            raise NotCovered("a node port that was not read")
        if not headless and re.search(r"(?i)(?<![\w-])headless(?![\w-])", prompt):
            raise NotCovered("a headless Service that was not read as one")
        if ports and unread_ports(prompt, [n for e in ports for n in (e["port"], e["targetPort"], e.get("nodePort"))]):
            raise NotCovered("a port that was not read")
        if ports:
            spec["ports"] = ports
        if kind != "externalname":
            spec["selector"] = self._selector(str(p.get("selector") or "").strip(), prompt, name)
        if headless:
            spec["clusterIP"] = "None"
        return self._manifest(name, namespace, spec=spec)

    @staticmethod
    def _selector(asked: str, prompt: str, name: str) -> dict:
        """The labels the request gives, each value written beside its key; `app=<name>`, as kubectl writes it, when it gives
        none. A request that says which pods or which workload in a way that was not read goes the generic way."""
        if not asked:
            if re.search(r"(?i)\bselect(?:s|or|ors|ing)?\b|(?<![\w-])labell?(?:s|ed)?(?![\w-])"
                         r"|(?<![\w-])(?:deployments?|deploy|statefulsets?|daemonsets?|replicasets?|pods?)(?![\w-])", prompt):
                raise NotCovered("which pods the Service selects")
            return {"app": name}
        labels = _labels(asked)
        if not labels or not all(written_beside(prompt, k, v, "label") for k, v in labels.items()):
            raise Refuse(f"The selector {asked} is not written in the request as labels (key=value). Nothing was proposed.")
        return labels

    async def analyse(self, ctx, body, namespace):
        kind, risks = body["spec"]["type"], []
        chosen = ",".join(f"{k}={v}" for k, v in (body["spec"].get("selector") or {}).items())
        if kind == "LoadBalancer":
            risks.append({"level": "high", "message": f"A LoadBalancer gets an address reachable from outside the cluster (often the internet) for the pods labelled {chosen}."})
        elif kind == "NodePort":
            risks.append({"level": "high", "message": f"A NodePort opens the port on every node of the cluster for the pods labelled {chosen}."})
        by_name = chosen == f"app={body['metadata']['name']}"
        notes = [] if kind == "ExternalName" else [f"It selects the pods labelled {chosen}" + (", as kubectl create service does." if by_name else ".")]
        return {"risks": risks, "notes": notes}


_TLS_WORDS = re.compile(r"(?i)(?<![\w-])(?:tls|https|ssl|certificates?|certs?)(?![\w-])")


class CreateIngress(Generator):
    name = "create_ingress"
    kind = "Ingress"
    api_version = "networking.k8s.io/v1"
    kind_words = r"ingress(?:es)?|ing"
    example = "ingress web --class=nginx --rule=\"shop.example.com/*=web:80\" -n shop"
    prompt_line = "create an Ingress (kubectl create ingress) from rules host/path=service:port[,tls[=secret]] written in the request."
    fields = ('"ingress_class": "<as written or null>", "rules": ["<each rule exactly as written in kubectl form host/path=service:port, '
              'only when the request writes it so>"], "routes": [{"host": "<as written or null>", "path": "<as written, or null for every '
              'path>", "service": "<service name as written>", "port": "<port number or name as written>"}] (a rule the request says in '
              'words), "default_backend": "<service:port as written or null>", "tls_secret": "<the Secret with the TLS certificate for its hosts, as written, or null>"')
    beyond = re.compile(r"(?i)\bannotat(?:ed|ions?)\b|\bcert-?\s?manager\b|\b(?:cluster[\s-]?)?issuer\b|\brewrit(?:e|ing)\b|\bredirect(?:s|ed|ing)?\b")

    @staticmethod
    def _backend(text: str) -> dict | None:
        service, sep, port = text.partition(":")
        if not sep or not service or not port:
            return None
        return {"service": {"name": service, "port": {"number": int(port)} if port.isdigit() else {"name": port}}}

    @staticmethod
    def _route(route, prompt: str) -> dict:
        """A rule the request says in words ("send every path of host shop.example.com to service web on port 80"): each
        part written in the request; no path, or "every/all paths", is the Prefix /; a path is a Prefix unless the
        request calls it exact."""
        if not isinstance(route, dict):
            raise Refuse("An ingress rule was not understood. Nothing was proposed.")
        host, path = str(route.get("host") or ""), str(route.get("path") or "")
        service, port = str(route.get("service") or ""), str(route.get("port") or "")
        # The parts of one rule are written together, in one sentence, each beside its own word ("host x", "service y",
        # "port 80", the path as written): parts taken from different places are not one rule.
        clauses = [c for c in re.split(r"[.;\n]+(?:\s|$)", prompt) if c.strip()]

        def together(clause: str) -> bool:
            return (
                bool(service) and bool(port) and policy.labelled(clause, ("service",), service) and policy.labelled(clause, ("port",), port)
                and (policy.labelled(clause, ("host",), host) if host else not re.search(r"(?i)\bhost\s+[\w.-]+\.\w", clause))
                and (not path or (path.startswith("/") and re.search(rf"(?<![\w/]){re.escape(path)}(?![\w/-])", clause) is not None))
            )

        clause = next((c for c in clauses if together(c)), None)
        if clause is None:
            raise Refuse("The ingress rule's host, path, service and port are not written together in the request, each beside its own word. Nothing was proposed.")
        exact = bool(path) and re.search(rf"(?i)\bexact(?:ly)?\s+(?:the\s+)?(?:path\s+)?{re.escape(path)}(?![\w/-])|{re.escape(path)}\s+exactly\b", clause) is not None
        backend = {"service": {"name": service, "port": {"number": int(port)} if port.isdigit() else {"name": port}}}
        http_path = {"path": path.rstrip("*") or "/", "pathType": "Exact" if exact else "Prefix", "backend": backend}
        return {"http": {"paths": [http_path]}, **({"host": host} if host else {})}

    @staticmethod
    def _kubectl_form_as_route(text: str) -> dict | None:
        """host/path=service:port as a route in words (None for anything else, a tls rule included); the path "/" or
        "/*" is every path."""
        where, sep, target = text.partition("=")
        service, colon, port = target.partition(":")
        if not sep or not colon or not service or not port or "," in text:
            return None
        host, _, path = where.partition("/")
        path = path.rstrip("*")
        return {"host": host or None, "path": f"/{path}" if path else None, "service": service, "port": port}

    async def build(self, ctx, p, prompt, name, namespace):
        rules, tls = [], {}
        for text in strings(p.get("rules")):
            if text not in prompt:
                # The model sometimes writes a rule the request says in words in kubectl's form: it is then checked
                # as a rule in words (each part beside its own word, in one sentence), with what words mean.
                route = self._kubectl_form_as_route(text)
                if route is None:
                    raise Refuse(f"The rule {text!r} is not written in the request as it is. Nothing was proposed.")
                rules.append(self._route(route, prompt))
                continue
            route, _, extra = text.partition(",")
            where, sep, target = route.partition("=")
            host, slash, path = where.partition("/")
            backend = self._backend(target) if sep else None
            if backend is None:
                raise Refuse(f"The rule {text!r} is not host/path=service:port. Nothing was proposed.")
            # As kubectl reads it: a trailing * makes a Prefix path, anything else an Exact one, the path as written.
            prefix = path.endswith("*")
            http_path = {"path": "/" + path.rstrip("*") if slash else "/", "pathType": "Prefix" if prefix or not slash else "Exact", "backend": backend}
            rule = {"http": {"paths": [http_path]}, **({"host": host} if host else {})}
            rules.append(rule)
            if extra.startswith("tls"):
                tls.setdefault(extra.partition("=")[2] or None, []).append(host)
        for route in p.get("routes") or []:
            rules.append(self._route(route, prompt))
        spec: dict = {}
        default = str(p.get("default_backend") or "")
        if default:
            backend = self._backend(default) if default in prompt else None
            if backend is None:
                raise Refuse("The default backend is not written in the request as service:port. Nothing was proposed.")
            spec["defaultBackend"] = backend
        if not rules and not default:
            raise Refuse("An Ingress needs a rule (host/path=service:port, or host, path, service and port in words) or a default backend written in the request. Nothing was proposed.")
        ingress_class = str(p.get("ingress_class") or "")
        if ingress_class:
            if not stated(prompt, ingress_class):
                raise Refuse("The ingress class is not written in the request as it is. Nothing was proposed.")
            spec["ingressClassName"] = ingress_class
        if rules:
            spec["rules"] = rules
        secret = str(p.get("tls_secret") or "").strip()
        if secret:
            if not stated(prompt, secret) or not _TLS_WORDS.search(prompt):
                raise Refuse("The TLS Secret is not written in the request as it is. Nothing was proposed.")
            covered = {h for hosts in tls.values() for h in hosts}
            hosts = list(dict.fromkeys(r["host"] for r in rules if r.get("host") and r["host"] not in covered))
            if hosts or secret not in tls:
                tls.setdefault(secret, []).extend(hosts)
        elif not tls and _TLS_WORDS.search(prompt):
            raise NotCovered("TLS that was not read")
        if tls:
            spec["tls"] = [{"hosts": [h for h in hosts if h], **({"secretName": secret} if secret else {})} for secret, hosts in tls.items()]
        return self._manifest(name, namespace, spec=spec)

    async def analyse(self, ctx, body, namespace):
        routes = [f"{r.get('host') or '*'}{p['path']} -> {p['backend']['service']['name']}" for r in body["spec"].get("rules") or [] for p in r["http"]["paths"]]
        return {"risks": [{"level": "high", "message": "It exposes services through the ingress controller, often to the internet: " + (", ".join(routes) or "the default backend") + "."}], "notes": []}


# A cron schedule as Kubernetes reads it, and the words of one that is not written so.
_CRON = re.compile(r"(?<!\S)[\"'`]?(?:[\d*/,-]+\s+){4}[\w*/,-]+|@(?:hourly|daily|midnight|weekly|monthly|yearly|annually|every)\b")
_SCHEDULE_WORDS = re.compile(r"(?i)\b(?:every|each|hourly|daily|nightly|weekly|monthly|yearly|weekdays?|midnight|noon)\b|\bat\s+\d")


# A restart policy, not a restart of something else ("it should not restart checkout") or a name ("restart-check").
_RESTART_POLICY = re.compile(
    r"(?i)(?<![\w-])(?:restart\s*policy\s+\w+|restart\s*[=:]\s*\w+|(?:never|don['’]?t|do\s+not|not|without|no)\s+restart(?:s|ed|ing)?(?=\s*(?:$|[.,;)]|(?:it|them|on|the\s+(?:pods?|jobs?|containers?))\b))|"
    r"restart(?:s|ed|ing)?\s+(?:it\s+|them\s+|the\s+\w+\s+)?(?:on\s+failure|onfailure|never|always|only))(?![\w-])"
)


class CreateCronJob(Generator):
    name = "create_cronjob"
    kind = "CronJob"
    api_version = "batch/v1"
    kind_words = r"cronjobs?|cron\s*jobs?|cj"
    unheld = None
    example = "cronjob report --image=busybox:1.36 --schedule=\"0 2 * * *\" -n shop -- date"
    beyond = _beyond(_POD_FIELDS + r"|time\s*zone|concurren(?:cy|t)|suspend(?:ed)?|history|deadline|back\s*off|parallelism|completions|ttl")
    prompt_line = "create a CronJob (kubectl create cronjob) from an image, a schedule and a command written in the request."
    fields = '"image": ["<full image reference as written>"], "schedule": "<cron schedule exactly as written>", "command": ["<each word as written>"], "restart": "OnFailure" | "Never" | null'

    async def build(self, ctx, p, prompt, name, namespace):
        images, command, why = _image_and_command(p, prompt)
        schedule, restart = str(p.get("schedule") or ""), str(p.get("restart") or "OnFailure")
        if (not schedule or schedule not in prompt) and not _CRON.search(prompt) and _SCHEDULE_WORDS.search(prompt):
            raise NotCovered("a schedule in words")
        if (restart != "OnFailure" and not stated_word(prompt, restart)) or (not p.get("restart") and states_beyond(prompt, _RESTART_POLICY, {"name": name})):
            raise NotCovered("a restart policy that was not read as the request states it")
        if why or len(images) != 1 or not schedule or schedule not in prompt or restart not in ("OnFailure", "Never"):
            raise Refuse("A CronJob needs one image and its schedule written in the request" + (f" ({why})" if why else "") + ". Nothing was proposed.")
        container = {"name": name, "image": images[0], **({"command": command} if command else {})}
        template = {"spec": {"restartPolicy": restart, "containers": [container]}}
        return self._manifest(name, namespace, spec={"schedule": schedule, "jobTemplate": {"metadata": {"name": name}, "spec": {"template": template}}})

    async def analyse(self, ctx, body, namespace):
        return {"risks": [{"level": "medium", "message": f"It runs on schedule {body['spec']['schedule']} from now on."}], "notes": []}


class CreateJob(Generator):
    name = "create_job"
    kind = "Job"
    api_version = "batch/v1"
    kind_words = r"jobs?"
    unheld = None
    gate_skip = r"cron"
    # A created Job runs its command at once; deleting the Job does not undo what it did.
    reversible = False
    example = "job once --image=busybox:1.36 -n shop -- date"
    beyond = _beyond(_POD_FIELDS + r"|deadline|back\s*off|parallelism|completions|ttl|suspend(?:ed)?")
    prompt_line = "create a Job (kubectl create job) from an image and a command written in the request (not a run of a CronJob)."
    fields = '"image": ["<full image reference as written>"], "command": ["<each word as written>"]'

    def accepts(self, prompt):
        # `create job --from=cronjob/...` is a CronJob's run: `create_job_from_cronjob`.
        return policy._asks(_gate(self.kind_words, r"(?:--from\b|\bfrom\s+(?:the\s+)?cron\s*job)", skip=self.gate_skip), prompt, reported=True)

    async def build(self, ctx, p, prompt, name, namespace):
        images, command, why = _image_and_command(p, prompt)
        if why or len(images) != 1:
            raise Refuse("A Job needs one image written in the request" + (f" ({why})" if why else "") + ". Nothing was proposed.")
        container = {"name": name, "image": images[0], **({"command": command} if command else {})}
        return self._manifest(name, namespace, spec={"template": {"spec": {"restartPolicy": "Never", "containers": [container]}}})

    async def analyse(self, ctx, body, namespace):
        return {"risks": [{"level": "medium", "message": "It runs as soon as it is created; what it did is not undone by deleting it."}], "notes": []}


_UNITS = r"s|sec|secs|seconds?|m|min|mins|minutes?|h|hr|hrs|hours?|d|days?|w|weeks?"
_DURATION = re.compile(rf"^(\d+)\s*({_UNITS})?$", re.I)
# A duration in the request: "24h", "24 hours", "a 24-hour token", "one day", "an hour".
_DURATION_WRITTEN = re.compile(rf"(?i)(?<![\w.-])({amounts.NUMBER}|an?)[\s-]*({_UNITS})(?![\w-]|\.\w)")
# A duration said of the token: "valid for 24 hours", "for an hour", "that expires in 2 days", "a 1 hour token".
_LIFETIME = re.compile(
    rf"(?i)\b(?:for|valid|duration|last(?:s|ing)?|expir(?:es?|ing|y|ation)|ttl|lifetime|living|lives?)\b[\s:=]*(?:(?:for|in|after|of|is|to|about|within|the\s+next)\s+)*(?:{amounts.NUMBER}|an?)[\s-]*(?:{_UNITS})(?![\w-]|\.\w)"
    rf"|(?<![\w.-])(?:{amounts.NUMBER}|an?)[\s-]*(?:{_UNITS})[\s-]+(?:(?:long|lived|\w+)[\s-]+)?(?:tokens?|lifetime|validity|ttl)\b"
)
_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}
# The shortest lifetime the API server gives a token.
MIN_TOKEN_SECONDS = 600


class CreateToken(Generator):
    name = "create_token"
    kind = "ServiceAccount"
    kind_words = r"tokens?"
    example = "token builder --duration=1h -n shop"
    prompt_line = "issue a token for a ServiceAccount (kubectl create token): a TokenRequest; the token is never shown."
    common_fields = '"name": "<the ServiceAccount name as written>", "namespace": "<as written, or null>", '
    fields = '"duration": "<as written, e.g. 1h, 600s, or null>", "audiences": ["<as written>"]'
    verbs = ("create",)
    reversible = False
    touches_secrets = True
    unheld = _beyond(r"bound\s+to|bound\s*object\w*")

    def accepts(self, prompt):
        words = (re.compile(r"(?i)(?P<verb>\b(?:create|issue|mint|generate|request)\b)(?:\s+(?:a|an|the|new|another))*\s+(?:[\w.:/-]+\s+){0,2}?tokens?\b"),)
        return policy._asks(words, prompt, reported=True)

    async def build(self, ctx, p, prompt, name, namespace):
        spec: dict = {}
        duration = str(p.get("duration") or "").strip()
        written = {int((1 if m.group(1).lower() in ("a", "an") else amounts.number_of(m.group(1))) * _SECONDS[m.group(2)[0].lower()]) for m in _DURATION_WRITTEN.finditer(prompt)}
        if not duration and _LIFETIME.search(asked_text(prompt)):
            raise NotCovered("a duration that was not read")
        if duration:
            match = _DURATION.match(duration)
            if not match and written and stated(prompt, duration):
                raise NotCovered(f"the duration {duration}")
            # The model may write "24 hours" as 24h: the same time counts as written.
            if not match or (not stated(prompt, duration) and int(match.group(1)) * _SECONDS[(match.group(2) or "s")[0].lower()] not in written):
                raise Refuse("The token's duration is not written in the request as a number of seconds, minutes, hours or days. Nothing was proposed.")
            seconds = int(match.group(1)) * _SECONDS[(match.group(2) or "s")[0].lower()]
            if seconds < MIN_TOKEN_SECONDS:
                raise Refuse(f"The API server issues no token that lives less than {MIN_TOKEN_SECONDS} seconds (10 minutes); the request asks for {seconds}. Nothing was proposed.")
            spec["expirationSeconds"] = seconds
        audiences = strings(p.get("audiences"))
        if _unstated(audiences, prompt):
            raise Refuse("An audience is not written in the request as it is. Nothing was proposed.")
        if audiences:
            spec["audiences"] = audiences
        return {"apiVersion": "authentication.k8s.io/v1", "kind": "TokenRequest", "spec": spec}

    def operation(self, body, name, namespace, exists):
        if not exists:
            return None, f"ServiceAccount {name} does not exist in namespace {namespace}, so no token can be issued for it. Nothing was proposed."
        return {"verb": "create", "apiVersion": "v1", "kind": "ServiceAccount", "namespace": namespace, "name": name, "subresource": "token", "body": body}, False

    async def analyse(self, ctx, body, namespace):
        seconds = body["spec"].get("expirationSeconds")
        return {
            "risks": [{"level": "high", "message": "It issues a working credential for the ServiceAccount, valid "
                       + (f"for {seconds} seconds" if seconds else "for the API server's default lifetime (often an hour)")
                       + ". The token is masked in every output here, but it exists and works until it expires."}],
            "notes": ["Not dry-run: a dry run of a token request issues a real token, so none is sent before approval."],
        }

    def title(self, name, namespace, replace):
        return f"Issue a token for ServiceAccount {namespace}/{name}"

    def in_place(self, ops, observed):
        # A token request leaves nothing in the cluster to read back: whether one was issued cannot be told.
        return None

    async def check(self, ctx, sealed, verification, deadline):
        return {"status": "applied_unverified", "detail": "A token request leaves nothing in the cluster to read back. The token is not shown."}


GENERATORS = (
    CreateSecret, CreateConfigMap, CreateNamespace, CreateServiceAccount, CreateRole, CreateClusterRole, CreateRoleBinding,
    CreateClusterRoleBinding, CreateQuota, CreatePriorityClass, CreatePodDisruptionBudget, CreateDeployment, CreateService,
    CreateIngress, CreateCronJob, CreateJob, CreateToken,
)
