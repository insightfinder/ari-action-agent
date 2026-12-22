"""ARI CVE Agent — sample A2A client.

Sibling to `sample_client.py` (see it for the protocol's other response
patterns); this one shows the `cve` config `DataPart` (docs/DEVELOPER_GUIDE.md
§11):

    python cve_sample_client.py agent-card
    python cve_sample_client.py fix findings.json              # stops before the pull request
    python cve_sample_client.py fix findings.json --open-pr    # opens a real pull request

`findings.json` holds the `cve` block: repo, branch, manifest and cves[].

Environment:
    GITHUB_PAT         token for the repository named in findings.json
    LLM_PROVIDER       default "anthropic"
    LLM_API_KEY, LLM_MODEL
    ARI_BASE_URL       default http://localhost:8000
    ARI_API_KEY        default dev-local-e2e-key
"""

import argparse
import json
import os
import time
import uuid

import httpx

_BASE_URL = os.environ.get("ARI_BASE_URL", "http://localhost:8000")
_HEADERS = {
    "x-api-key": os.environ.get("ARI_API_KEY", "dev-local-e2e-key"),
    "A2A-Version": "1.0",
    "Content-Type": "application/json",
}


def _env(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise SystemExit(f"set {name}")
    return value


def fix(path: str, open_pr: bool) -> None:
    with open(path, encoding="utf-8") as handle:
        findings = json.load(handle)
    config = {
        "repo": {"url": findings["repo"], "pat": _env("GITHUB_PAT")},
        "llm": {
            "provider": os.environ.get("LLM_PROVIDER", "anthropic"),
            "api_key": _env("LLM_API_KEY"),
            "model": _env("LLM_MODEL"),
        },
        "cve": findings,
        "options": {"skip_pr": not open_pr},
    }
    message = {
        "message_id": str(uuid.uuid4()),
        "role": "ROLE_USER",
        "parts": [{"text": "Remediate the CVE findings in this request."}, {"data": config}],
    }
    response = httpx.post(
        f"{_BASE_URL}/message:send", headers=_HEADERS, timeout=30,
        json={"message": message, "configuration": {"return_immediately": True}},
    )
    response.raise_for_status()
    task_id = response.json()["task"]["id"]
    print(f"submitted task {task_id}, polling...")
    while True:
        response = httpx.get(f"{_BASE_URL}/tasks/{task_id}", headers=_HEADERS, timeout=10)
        response.raise_for_status()
        task = response.json()
        state = task["status"]["state"]
        print(f"  {state}")
        if state not in ("TASK_STATE_SUBMITTED", "TASK_STATE_WORKING"):
            break
        time.sleep(10)
    print(task["status"]["message"]["parts"][0]["text"])
    for artifact in task.get("artifacts", []):
        print(f"\n{artifact['name']}:")
        print(json.dumps(artifact["parts"][0]["data"], indent=2))


def main() -> None:
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("agent-card")
    run = commands.add_parser("fix")
    run.add_argument("findings")
    run.add_argument("--open-pr", action="store_true")
    args = parser.parse_args()

    if args.command == "agent-card":
        response = httpx.get(f"{_BASE_URL}/.well-known/agent-card.json", timeout=10)
        response.raise_for_status()
        print(json.dumps(response.json(), indent=2))
    else:
        fix(args.findings, args.open_pr)


if __name__ == "__main__":
    main()
