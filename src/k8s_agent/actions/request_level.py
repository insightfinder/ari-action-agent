"""The request-level router, and the base of the typed actions planned from the request alone.

`propose_change` sends a request here wherever it would otherwise go the generic way (`kube_operations`): no
workload or node a typed action is offered for was resolved, or the model answered "other" for the one that was.

The contract, for every spec that wants to be reached this way (`ActionSpec` holds the defaults):

- `request_family`: a family name ("delete", "create", "certificate", ...); None keeps the spec off this route.
- `request_accepts(prompt)` (by default `accepts(prompt)`): the code gate. True only when the request's own words
  ask for this action, judged with the negation and reported-speech rules of `policy._asks` ("don't delete it", "why
  did they delete it?" do not count).
- `prompt_line`: one line saying what the action is. `extract_fields`: a JSON fragment naming the fields of the
  extraction's `params` object this action reads (a trailing ", " is allowed).
- `async propose_request(ctx, target, change)`: plans the change. `change` is `{"action", "params"}` as the model
  answered it, `target` is `find_workload`'s resolution (often empty). It returns a `finish()`-ed proposal, a
  `refusal()`, or None to send the request the generic way. Checking every value against the request's own words
  is the spec's job: the model only copies them out.

`offered` lists the specs whose gate passes; `propose` offers those (less any the caller excludes) in one
extraction call. With none, it returns None without a model call and the generic path runs. "other", "none", an
unknown name or an unreadable answer also return None.

`RequestAction` is the base of this repository's own request-level actions (`delete`, the `create_*` generators,
`certificate_approve` / `certificate_deny`). It is a `planned.PlannedAction`: the plan is a list of generic
operations built in code from the request's values, dry-run, sealed and applied as every planned action's are.
"""

import re

from common.llm_json import extract

from ..stepkit import request_text
from ..tools import policy
from .base import artifact_int
from .planned import PlannedAction, default_namespace, kind_words, stated

_SENTINEL = "CHANGE_JSON:"
_SYSTEM = (
    "You read a request to change something in a Kubernetes cluster and report exactly what it asks for. You copy "
    "every name and value exactly as the request writes it; you never invent, complete or round one. If the request "
    "does not ask for a concrete change, say so."
)


def offered(prompt: str) -> list:
    """The request-level specs whose gate passes for `prompt`, in registry order."""
    from . import REGISTRY

    return [spec for spec in REGISTRY.values() if spec.request_family and spec.request_accepts(prompt)]


async def propose(ctx, target: dict, specs: list) -> dict | None:
    """The proposal (or refusal) of the request-level action the request asks for among `specs` (those `offered`
    names, less any the caller excludes), or None for the generic path."""
    if not specs:
        return None
    change = await _extract(ctx, target, specs)
    spec = next((s for s in specs if s.name == change.get("action")), None)
    if spec is None:
        return None
    if spec.beyond is not None and spec.beyond.search(ctx.prompt or ""):
        # The request states something the action has no field for: it goes the generic way, which can write it.
        return None
    params = change.get("params") if isinstance(change.get("params"), dict) else {}
    return await spec.propose_request(ctx, target, {"action": spec.name, "params": params})


async def _extract(ctx, target: dict, specs: list) -> dict:
    known = []
    default_ns = default_namespace(ctx)
    if default_ns:
        known.append(f"Default namespace when the request names none: {default_ns}.")
    if target.get("name"):
        where = f"{target['namespace']}/" if target.get("namespace") else ""
        known.append(f"The request was resolved to {target.get('kind') or 'Deployment'} {where}{target['name']} (it may not be the object meant).")
    lines = "".join(
        f"- {spec.name}: {spec.prompt_line} params: {{{spec.extract_fields.strip().rstrip(',')}}}\n" for spec in specs
    )
    user = (
        request_text(ctx) + ("\n".join(known) + "\n\n" if known else "")
        + "Which one change does the request ask for?\n" + lines
        + "- other: a change none of the above is, or more than one change at once.\n"
        "- none: no concrete change is requested.\n"
        "Copy every name and value exactly as the request writes it; leave out (null) what it does not state.\n"
        f"End your response with a line reading exactly '{_SENTINEL}' followed by ONLY a JSON object:\n"
        '{"action": ' + " | ".join(f'"{s.name}"' for s in specs) + ' | "other" | "none", "params": {...}, "reasoning": "<one line>"}'
    )
    raw = await ctx.tool("llm_complete")(ctx.config["llm"], _SYSTEM, user)
    try:
        parsed = extract(raw, _SENTINEL)
    except RuntimeError:
        return {"action": "none"}
    return parsed if isinstance(parsed, dict) else {"action": "none"}


# ---------------------------------------------------------------- what a request-level spec checks with


def stated_number(prompt: str, value) -> int | None:
    """`value` as a whole number, when that number is written in the request; else None."""
    number = artifact_int(value)
    if isinstance(number, bool) or not isinstance(number, int):
        return None
    return number if stated(prompt, str(number)) else None


def strings(value) -> list[str]:
    """The model's list of strings (a single string counts as one)."""
    if isinstance(value, str):
        return [value] if value.strip() else []
    return [str(v) for v in value or [] if isinstance(v, (str, int, float)) and not isinstance(v, bool) and str(v).strip()]


_REPLACE = r"(?:replac(?:e|ing)|overwrit(?:e|ing)|recreat(?:e|ing))"
_THE = r"(?:\s+(?:a|an|the|any|my|our|existing|current|old|previous|whole|entire))*"
_REPLACE_VERB = re.compile(rf"(?i)\b{_REPLACE}\b|替换|覆盖")
_QUOTED = re.compile(r"\"[^\"\n]*\"|'[^'\n]*'|`[^`\n]*`")


def _texts(value) -> list[str]:
    """Every string in an extraction's params, and each list of strings as the words of one command."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [t for v in value.values() for t in _texts(v)]
    if isinstance(value, list):
        return ([" ".join(value)] if value and all(isinstance(v, str) for v in value) else []) + [t for v in value for t in _texts(v)]
    return []


def asks_replace(prompt: str, kind: str, name: str, params: dict | None = None) -> bool:
    """Whether the request asks to replace the object `kind` `name` that already exists (`kubectl create` refuses one):
    the verb has the object as what it replaces ("replace the ConfigMap app-config", "overwrite it", "recreate the
    existing one"). A value or a command's argument (`params`, a quoted text, what follows " -- ") is never the verb."""
    text = re.split(r"\s--(?:\s|$)", prompt or "", maxsplit=1)[0]
    text = _QUOTED.sub(lambda m: " " if _REPLACE_VERB.search(m.group()) else m.group(), text)
    for value in sorted({t.strip() for t in _texts(params or {})}, key=len, reverse=True):
        if _REPLACE_VERB.search(value) and value != name:
            text = text.replace(value, " ")
    words = "|".join(sorted((rf"{re.escape(w)}" for w in kind_words(kind)), key=len, reverse=True))
    spaced = r"\s*".join(re.findall(r"[A-Z][a-z]+|[a-z]+", kind)) or re.escape(kind)
    what = rf"(?:it|them|one|{words}|{spaced}s?|[\"'`]?{re.escape(name)})(?![\w-])"
    return policy._asks((
        re.compile(rf"(?i)(?P<verb>(?<![\w=:/-]){_REPLACE}\b){_THE}\s+{what}"),
        # "overwrite if it exists"
        re.compile(rf"(?i)(?P<verb>(?<![\w=:/-]){_REPLACE}\b)\s+(?:if|when|in\s+case)\s+(?:it|one)\b"),
        re.compile(r"(?i)(?P<verb>\bkubectl\s+replace\b)"),
        re.compile(rf"(?P<verb>替换|覆盖)(?:掉)?(?:已有的?|现有的?|原有的?|旧的?)?\s*(?:它|{re.escape(kind)}|{re.escape(name)})?"),
    ), text, reported=True)


# ---------------------------------------------------------------- base of this repository's request-level actions


class RequestAction(PlannedAction):
    """A typed action planned from the request alone, as a list of generic operations (`planned.PlannedAction`): no
    workload or node is resolved for it, and it may land on any kind discovery serves."""

    reversible = False

    def lifetime_notice(self, ownership: dict, chain: dict) -> str:
        if ownership.get("class") in (None, "unowned"):
            return "Nothing keeps this object in Git: the change lasts until someone changes it again."
        return f"This object is reconciled from Git ({ownership.get('class')}): the next reconcile puts back what Git holds, undoing this change."
