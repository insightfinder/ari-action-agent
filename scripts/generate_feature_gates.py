#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["PyYAML>=6.0"]
# ///
"""Builds configs/k8s/feature_gates.json: the stage of every Kubernetes feature gate in each minor release.

The table is the fallback and the explanation behind the k8s agent's runtime feature detection
(src/k8s_agent/tools/features.py): the running cluster is asked first (API discovery, the
`kubernetes_feature_enabled` metric of the API server and of each kubelet), and this table answers only when
that cannot be read, and says what a gate's stage means for a version.

Source: the front matter of every file in
https://github.com/kubernetes/website/tree/main/content/en/docs/reference/command-line-tools-reference/feature-gates
(the data behind kubernetes.io/docs/reference/command-line-tools-reference/feature-gates/). Each file lists the
gate's stages with `stage` (alpha, beta, stable, deprecated), `defaultValue`, `fromVersion` and an optional
`toVersion`. The commit it was read at and its date are recorded in the output.

Per minor the file holds `[stage, enabled_by_default]`, with stage one of alpha, beta, ga, deprecated, removed.
A minor before the gate's first stage has no entry. After the last row of a gate that has a `toVersion` the gate is
removed: the feature is then unconditionally on when the last stage was stable (ga) and gone otherwise.

Refresh (a Kubernetes release changes the data; run this and review the diff):

    scripts/generate_feature_gates.py                       # website main, 1.30 up to the newest minor it lists
    scripts/generate_feature_gates.py --ref <commit>        # a pinned commit
    scripts/generate_feature_gates.py --source <dir>        # a local checkout's feature-gates directory

The only network use is GET requests to api.github.com (one listing and one commit lookup) and
raw.githubusercontent.com (one file per gate).
"""

import argparse
import json
import re
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path

import yaml

REPO = "kubernetes/website"
GATES_PATH = "content/en/docs/reference/command-line-tools-reference/feature-gates"
OUTPUT = Path(__file__).resolve().parents[1] / "configs" / "k8s" / "feature_gates.json"
_STAGES = {"alpha": "alpha", "beta": "beta", "stable": "ga", "ga": "ga", "deprecated": "deprecated"}
_VERSION = re.compile(r"^(\d+)\.(\d+)(?:\.(\d+))?$")


def _get(url: str) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": "feature-gates-generator", "Accept": "application/vnd.github+json"})
    for attempt in range(4):
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                return response.read()
        except (urllib.error.URLError, TimeoutError):
            if attempt == 3:
                raise
            time.sleep(2 * (attempt + 1))
    raise AssertionError("unreachable")


def version(value) -> tuple[int, int, int]:
    match = _VERSION.match(str(value).strip())
    if not match:
        raise ValueError(f"unreadable version {value!r}")
    return int(match.group(1)), int(match.group(2)), int(match.group(3) or 0)


def front_matter(text: str) -> dict:
    parts = text.split("---", 2)
    if len(parts) < 3 or parts[0].strip():
        raise ValueError("no front matter")
    return yaml.safe_load(parts[1]) or {}


def rows(doc: dict) -> list[dict]:
    """The gate's stage rows, ordered, each with its stage name, default, and from/to versions."""
    out = []
    for row in doc.get("stages") or []:
        stage = _STAGES.get(str(row.get("stage")).strip().lower())
        if stage is None:
            raise ValueError(f"unknown stage {row.get('stage')!r}")
        out.append({
            "stage": stage,
            "default": bool(row.get("defaultValue")),
            "from": version(row["fromVersion"]) if row.get("fromVersion") else None,
            "to": version(row["toVersion"]) if row.get("toVersion") else None,
        })
    # A row without fromVersion starts where the row before it ended (the data has such rows).
    for i, row in enumerate(out):
        if row["from"] is None and i > 0 and out[i - 1]["to"]:
            major, minor, patch = out[i - 1]["to"]
            row["from"] = (major, minor, patch + 1)
    missing = [r for r in out if r["from"] is None]
    if missing:
        raise ValueError("a stage row has no fromVersion and no row before it to continue from")
    return sorted(out, key=lambda r: r["from"])


def stage_in(stages: list[dict], minor: tuple[int, int]):
    """`[stage, enabled_by_default]` of a gate in a minor, or None when the gate does not exist yet. When a minor
    holds several rows (a patch release changed the stage), the last one is the minor's final state."""
    started = [r for r in stages if r["from"][:2] <= minor]
    if not started:
        return None
    row = started[-1]
    later = len(started) < len(stages)
    if row["to"] and minor > row["to"][:2] and not later:
        return ["removed", row["stage"] == "ga"]
    return [row["stage"], row["default"]]


def read_source(directory: Path | None, ref: str) -> tuple[dict[str, str], dict]:
    """`{gate name: file text}` and the source record."""
    if directory:
        files = {p.stem: p.read_text(encoding="utf-8") for p in sorted(directory.glob("*.md")) if p.name != "_index.md"}
        return files, {"repository": REPO, "path": GATES_PATH, "local_checkout": True}
    commit = json.loads(_get(f"https://api.github.com/repos/{REPO}/commits/{ref}"))
    sha = commit["sha"]
    listing = json.loads(_get(f"https://api.github.com/repos/{REPO}/contents/{GATES_PATH}?ref={sha}"))
    names = [e["name"] for e in listing if e["name"].endswith(".md") and e["name"] != "_index.md"]

    def fetch(name: str) -> tuple[str, str]:
        return name[:-3], _get(f"https://raw.githubusercontent.com/{REPO}/{sha}/{GATES_PATH}/{name}").decode("utf-8")

    with ThreadPoolExecutor(max_workers=8) as pool:
        files = dict(pool.map(fetch, names))
    return files, {"repository": REPO, "path": GATES_PATH, "commit": sha, "commit_date": commit["commit"]["committer"]["date"]}


def build(files: dict[str, str], first: tuple[int, int], last: tuple[int, int] | None) -> dict:
    parsed = {}
    for name, text in files.items():
        try:
            parsed[name] = rows(front_matter(text))
        except (ValueError, KeyError, yaml.YAMLError) as exc:
            print(f"skipped {name}: {exc}", file=sys.stderr)
    # The newest minor is the newest any gate starts in, unless the caller says so.
    last = last or max(r["from"][:2] for stages in parsed.values() for r in stages)
    minors = [(first[0], m) for m in range(first[1], last[1] + 1)]
    gates = {}
    for name in sorted(parsed):
        entry = {f"{a}.{b}": s for (a, b) in minors if (s := stage_in(parsed[name], (a, b))) is not None}
        # A gate that ended before the first minor is of no use to a running cluster.
        if entry and any(v[0] != "removed" for v in entry.values()):
            gates[name] = entry
    return {"minors": [f"{a}.{b}" for a, b in minors], "gates": gates}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--ref", default="main", help="website branch, tag or commit (default main)")
    ap.add_argument("--source", type=Path, help="a local checkout's feature-gates directory instead of GitHub")
    ap.add_argument("--first", default="1.30", help="oldest minor to record")
    ap.add_argument("--last", help="newest minor to record (default: the newest the data starts a stage in)")
    ap.add_argument("--output", type=Path, default=OUTPUT)
    args = ap.parse_args()
    first = version(args.first)[:2]
    last = version(args.last)[:2] if args.last else None
    files, source = read_source(args.source, args.ref)
    if not files:
        print("no feature gate files found", file=sys.stderr)
        return 1
    table = build(files, first, last)
    document = {
        "source": {**source, "generated": date.today().isoformat(), "generator": "scripts/generate_feature_gates.py"},
        "format": "gates[name][minor] = [stage, enabled_by_default]; stage is alpha, beta, ga, deprecated or removed; no entry before the gate exists",
        **table,
    }
    lines = [json.dumps(k) + ": " + json.dumps(v) for k, v in document["gates"].items()]
    head = [f' "{k}": {json.dumps(v, indent=1).replace(chr(10), chr(10) + " ") if k == "source" else json.dumps(v)}' for k, v in document.items() if k != "gates"]
    args.output.write_text("{\n" + ",\n".join(head) + ',\n "gates": {\n  ' + ",\n  ".join(lines) + "\n }\n}\n", encoding="utf-8")
    print(f"{len(document['gates'])} gates, minors {table['minors'][0]}..{table['minors'][-1]} -> {args.output}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
