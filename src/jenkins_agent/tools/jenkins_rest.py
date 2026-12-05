"""Direct REST fallback for the one mutating operation the Jenkins MCP
plugin's own documented tool list (https://plugins.jenkins.io/mcp-server/)
doesn't clearly include: stopping a running build (the plugin lists
`triggerBuild`/`rebuildBuild`/`replayBuild`/`updateBuild`, no obvious
stop/cancel tool). `execute_action.py` uses this for a "stop" action and
opencode+MCP for a "trigger" action.

Not yet verified against a real Jenkins instance — in particular:
- Whether the MCP plugin actually does expose a stop tool under a name
  this module's author didn't find in the plugin's own docs page, which
  would make this fallback unnecessary.
- The exact folder-path URL convention for nested/multibranch jobs
  (assumed here to be repeated "/job/<segment>" per path segment, Jenkins'
  own long-documented convention, but not exercised against a real
  multibranch job).
- Whether the target instance's CSRF crumb issuer is enabled/required —
  fetched and attached when available; harmless if the instance ignores it.
"""

import asyncio
import base64
import json
import re
import ssl

import httpx

from common.http_retry import request_with_retry

# One level per request, and `jobs[name]` on each child only to learn whether
# it is a container (folder, multibranch project, organization folder): the
# MCP plugin's getJobs also lists one level at a time, and walking that from
# the model is what missed CI_Pipelines/Kservectl on 2026-12-03.
_LEVEL_TREE = "jobs[name,fullName,_class,jobs[name],lastCompletedBuild[number,result,timestamp]]"
MAX_INDEXED_JOBS = 20000
_INDEX_CONCURRENCY = 8


def _auth_header(auth: dict) -> str:
    auth_type = auth.get("type", "api_token")
    if auth_type in ("api_token", "basic"):
        raw = f"{auth['user']}:{auth['token']}".encode()
        return f"Basic {base64.b64encode(raw).decode()}"
    if auth_type == "bearer":
        return f"Bearer {auth['token']}"
    raise ValueError(f"unsupported jenkins auth.type: {auth_type!r}")


def job_url(base_url: str, job_full_name: str) -> str:
    """"folder/subfolder/job-name" -> Jenkins' own nested-job URL
    convention, one "/job/<segment>" per path segment."""
    segments = "/job/".join(part for part in job_full_name.split("/") if part)
    return f"{base_url.rstrip('/')}/job/{segments}"


def _verify(jenkins: dict) -> bool | ssl.SSLContext:
    if jenkins.get("ca_bundle"):
        return ssl.create_default_context(cadata=jenkins["ca_bundle"])
    return jenkins.get("verify_tls", True)


async def list_all_jobs(jenkins: dict, max_jobs: int = MAX_INDEXED_JOBS) -> list[dict]:
    """Every item the configured account can see, folders included, as
    [{"full_name", "name", "kind", "container"}], breadth first. Stops at
    `max_jobs` rather than paging through an unbounded instance."""
    base_url = jenkins["base_url"].rstrip("/")
    headers = {"Authorization": _auth_header(jenkins["auth"])}
    found: list[dict] = []
    gate = asyncio.Semaphore(_INDEX_CONCURRENCY)

    async with httpx.AsyncClient(verify=_verify(jenkins), timeout=30) as client:

        async def children(folder: str) -> list[dict]:
            url = f"{job_url(base_url, folder)}/api/json" if folder else f"{base_url}/api/json"
            async with gate:
                resp = await request_with_retry(
                    client,
                    "GET",
                    url,
                    what=f"Jenkins API job list of {folder or 'the top level'}",
                    headers=headers,
                    params={"tree": _LEVEL_TREE},
                )
            resp.raise_for_status()
            return resp.json().get("jobs") or []

        level = [""]
        while level and len(found) < max_jobs:
            batches = await asyncio.gather(*(children(folder) for folder in level))
            level = []
            for items in batches:
                for item in items:
                    if len(found) >= max_jobs:
                        break
                    full_name = item.get("fullName") or item.get("name", "")
                    container = isinstance(item.get("jobs"), list)
                    last = item.get("lastCompletedBuild") or {}
                    found.append(
                        {
                            "full_name": full_name,
                            "name": item.get("name", full_name.rsplit("/", 1)[-1]),
                            "kind": (item.get("_class") or "").rsplit(".", 1)[-1],
                            "container": container,
                            "last_number": last.get("number"),
                            "last_result": last.get("result"),
                            "last_time": last.get("timestamp"),
                        }
                    )
                    if container:
                        level.append(full_name)
    return found


def _name_pattern(name: str) -> re.Pattern | None:
    words = re.findall(r"[a-z0-9]+", name.lower())
    if not words:
        return None
    return re.compile(r"(?<![a-z0-9])" + r"[^a-z0-9]*".join(map(re.escape, words)) + r"(?![a-z0-9])")


def jobs_named_in(index: list[dict], text: str, min_length: int = 4) -> list[dict]:
    """Index entries whose name appears in `text` as whole words, ignoring
    case and whether the words are joined by spaces, hyphens or underscores
    ("test" does not match inside "Testing"); longest names first, so
    "deploy-prod" outranks "deploy" when both are mentioned."""
    haystack = text.lower()
    hits = []
    for job in index:
        pattern = _name_pattern(job["name"])
        if pattern and len(re.sub(r"[^a-z0-9]", "", job["name"].lower())) >= min_length and pattern.search(haystack):
            hits.append(job)
    return sorted(hits, key=lambda j: (-len(j["name"]), j["full_name"]))


def _mcp_message(resp: httpx.Response) -> dict:
    """The plugin answers tools/list as one SSE `data:` event, not plain JSON."""
    if "text/event-stream" in resp.headers.get("content-type", ""):
        for line in resp.text.splitlines():
            if line.startswith("data:"):
                return json.loads(line[len("data:") :].strip())
        raise RuntimeError("Jenkins MCP server sent an event stream with no data event")
    return resp.json()


async def list_mcp_tools(jenkins: dict) -> list[dict]:
    """The tools the target Jenkins's MCP plugin offers right now, each with
    its `annotations` (readOnlyHint/destructiveHint)."""
    url = f"{jenkins['base_url'].rstrip('/')}/mcp-server/mcp"
    headers = {
        "Authorization": _auth_header(jenkins["auth"]),
        "Accept": "application/json, text/event-stream",
    }
    tools: list[dict] = []
    async with httpx.AsyncClient(verify=_verify(jenkins), timeout=15) as client:
        init = await request_with_retry(
            client,
            "POST",
            url,
            what="Jenkins MCP initialize",
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "ari-jenkins-agent", "version": "1"},
                },
            },
        )
        init.raise_for_status()
        if init.headers.get("mcp-session-id"):
            headers["Mcp-Session-Id"] = init.headers["mcp-session-id"]
        notified = await request_with_retry(
            client,
            "POST",
            url,
            what="Jenkins MCP initialized notification",
            headers=headers,
            json={"jsonrpc": "2.0", "method": "notifications/initialized"},
        )
        notified.raise_for_status()

        cursor = None
        for page in range(50):
            params = {"cursor": cursor} if cursor else {}
            resp = await request_with_retry(
                client,
                "POST",
                url,
                what="Jenkins MCP tools/list",
                headers=headers,
                json={"jsonrpc": "2.0", "id": 2 + page, "method": "tools/list", "params": params},
            )
            resp.raise_for_status()
            result = _mcp_message(resp).get("result") or {}
            if not isinstance(result.get("tools"), list):
                raise RuntimeError(f"Jenkins MCP tools/list returned no tool list: {result!r:.500}")
            tools.extend(result["tools"])
            cursor = result.get("nextCursor")
            if not cursor:
                break
    return tools


async def build_state(jenkins: dict, job_full_name: str, build_number: int) -> dict:
    """{"building": bool, "result": "SUCCESS" | "ABORTED" | ... | None}."""
    headers = {"Authorization": _auth_header(jenkins["auth"])}
    async with httpx.AsyncClient(verify=_verify(jenkins), timeout=30) as client:
        resp = await request_with_retry(
            client,
            "GET",
            f"{job_url(jenkins['base_url'], job_full_name)}/{build_number}/api/json",
            what=f"Jenkins API state of build {job_full_name}#{build_number}",
            headers=headers,
            params={"tree": "building,result"},
        )
        resp.raise_for_status()
        data = resp.json()
    return {"building": bool(data.get("building")), "result": data.get("result")}


_EXECUTOR_TREE = (
    "computer[displayName,"
    "executors[currentExecutable[url,number,timestamp]],"
    "oneOffExecutors[currentExecutable[url,number,timestamp]]]"
)
_QUEUE_TREE = "items[id,blocked,buildable,stuck,why,inQueueSince,task[name,url],actions[parameters[name,value]]]"


def job_name_from_url(base_url: str, url: str) -> str:
    """".../job/a/job/b/42/" -> "a/b" (URL-decoded)."""
    from urllib.parse import unquote, urlparse

    path = urlparse(url).path
    base_path = urlparse(base_url).path.rstrip("/")
    if base_path and path.startswith(base_path):
        path = path[len(base_path) :]
    parts = [unquote(p) for p in path.strip("/").split("/")]
    names = [parts[i + 1] for i in range(len(parts) - 1) if parts[i] == "job"]
    return "/".join(names)


async def _get_json(client: httpx.AsyncClient, url: str, what: str, headers: dict, tree: str) -> dict:
    resp = await request_with_retry(client, "GET", url, what=what, headers=headers, params={"tree": tree})
    resp.raise_for_status()
    return resp.json()


async def current_activity(jenkins: dict) -> dict:
    """What is running on any executor (including the flyweight ones a
    Pipeline's outer part runs on) and what is in the queue, straight from
    the REST API: {"running": [{"job", "number", "node", "started"}],
    "queue": [{"job", "why", "blocked", "buildable", "stuck", "since"}]}."""
    base_url = jenkins["base_url"].rstrip("/")
    headers = {"Authorization": _auth_header(jenkins["auth"])}
    async with httpx.AsyncClient(verify=_verify(jenkins), timeout=30) as client:
        computers = await _get_json(client, f"{base_url}/computer/api/json", "Jenkins API executors", headers, _EXECUTOR_TREE)
        queue = await _get_json(client, f"{base_url}/queue/api/json", "Jenkins API queue", headers, _QUEUE_TREE)

    running: dict[str, dict] = {}
    for computer in computers.get("computer") or []:
        for executor in (computer.get("oneOffExecutors") or []) + (computer.get("executors") or []):
            build = (executor or {}).get("currentExecutable") or {}
            if not build.get("url") or build["url"] in running:
                continue
            running[build["url"]] = {
                "job": job_name_from_url(base_url, build["url"]),
                "number": build.get("number"),
                "node": computer.get("displayName"),
                "started": build.get("timestamp"),
            }
    items = [
        {
            "job": job_name_from_url(base_url, (item.get("task") or {}).get("url", "")) or (item.get("task") or {}).get("name"),
            "why": item.get("why"),
            "blocked": item.get("blocked"),
            "buildable": item.get("buildable"),
            "stuck": item.get("stuck"),
            "since": item.get("inQueueSince"),
        }
        for item in queue.get("items") or []
    ]
    return {"running": list(running.values()), "queue": items}


def _parameters(actions: list | None) -> dict:
    found: dict = {}
    for action in actions or []:
        for parameter in (action or {}).get("parameters") or []:
            if "name" in parameter:
                found[parameter["name"]] = parameter.get("value")
    return found


def _same_value(a, b) -> bool:
    return str(a).strip().lower() == str(b).strip().lower()


async def matching_builds(jenkins: dict, job_full_name: str, parameters: dict) -> list[dict]:
    """Running builds and queue items of `job_full_name` whose parameters
    equal every one in `parameters`: [{"where": "running" | "queued",
    "number" | "queue_id", "parameters"}]."""
    base_url = jenkins["base_url"].rstrip("/")
    headers = {"Authorization": _auth_header(jenkins["auth"])}
    target = job_url(base_url, job_full_name)
    async with httpx.AsyncClient(verify=_verify(jenkins), timeout=30) as client:
        job = await _get_json(
            client,
            f"{target}/api/json",
            f"Jenkins API builds of {job_full_name}",
            headers,
            "builds[number,building,actions[parameters[name,value]]]{0,30}",
        )
        queue = await _get_json(client, f"{base_url}/queue/api/json", "Jenkins API queue", headers, _QUEUE_TREE)

    def matches(found: dict) -> bool:
        return all(name in found and _same_value(found[name], value) for name, value in parameters.items())

    hits = []
    for build in job.get("builds") or []:
        found = _parameters(build.get("actions"))
        if build.get("building") and matches(found):
            hits.append({"where": "running", "number": build.get("number"), "parameters": found})
    for item in queue.get("items") or []:
        if job_name_from_url(base_url, (item.get("task") or {}).get("url", "")) != job_full_name.strip("/"):
            continue
        found = _parameters(item.get("actions"))
        if matches(found):
            hits.append({"where": "queued", "queue_id": item.get("id"), "parameters": found})
    return hits


_JOB_DETAIL_TREE = (
    "fullName,description,buildable,inQueue,color,"
    "healthReport[description,score],"
    "property[parameterDefinitions[name,type,description,choices,defaultParameterValue[value]]],"
    "builds[number,building,result,timestamp,duration,actions[parameters[name,value]]]{0,%d}"
)


async def job_detail(jenkins: dict, job_full_name: str, builds: int = 15) -> dict:
    """What a read step needs to know about one job, in one REST call:
    {"job", "description", "buildable", "in_queue", "health", "parameters":
    [{"name", "type", "default", "choices", "description"}], "builds":
    [{"number", "building", "result", "timestamp", "duration", "parameters"}]}.
    Raises ValueError when the job does not exist."""
    base_url = jenkins["base_url"].rstrip("/")
    headers = {"Authorization": _auth_header(jenkins["auth"])}
    async with httpx.AsyncClient(verify=_verify(jenkins), timeout=30) as client:
        resp = await request_with_retry(
            client,
            "GET",
            f"{job_url(base_url, job_full_name)}/api/json",
            what=f"Jenkins API detail of {job_full_name}",
            headers=headers,
            params={"tree": _JOB_DETAIL_TREE % builds},
        )
    if resp.status_code == 404:
        raise ValueError(f"Jenkins job {job_full_name!r} does not exist")
    resp.raise_for_status()
    data = resp.json()
    definitions = [
        {
            "name": d.get("name"),
            "type": (d.get("type") or "").replace("ParameterDefinition", "") or None,
            "default": (d.get("defaultParameterValue") or {}).get("value"),
            "choices": d.get("choices"),
            "description": d.get("description") or None,
        }
        for prop in data.get("property") or []
        for d in (prop or {}).get("parameterDefinitions") or []
    ]
    return {
        "job": data.get("fullName") or job_full_name,
        "description": data.get("description") or None,
        "buildable": data.get("buildable"),
        "in_queue": data.get("inQueue"),
        "health": [h.get("description") for h in data.get("healthReport") or []],
        "parameters": definitions,
        "builds": [
            {
                "number": b.get("number"),
                "building": b.get("building"),
                "result": b.get("result"),
                "timestamp": b.get("timestamp"),
                "duration": b.get("duration"),
                "parameters": _parameters(b.get("actions")),
            }
            for b in data.get("builds") or []
        ],
    }


_LOG_TAIL_BYTES = 40000
_MAX_FAILED_CASES = 20


async def build_detail(jenkins: dict, job_full_name: str, build: int | str, log_tail_bytes: int = _LOG_TAIL_BYTES) -> dict:
    """One build, with the end of its console log and its failed tests:
    {"number", "building", "result", "timestamp", "duration", "parameters",
    "causes", "log_size", "log_tail", "tests": {"fail", "pass", "skip",
    "failed_cases": [...]} | None}. `build` is a number or a Jenkins alias
    such as "lastBuild" or "lastFailedBuild". Only the last `log_tail_bytes`
    of the log are read: a full log can be hundreds of megabytes."""
    base_url = jenkins["base_url"].rstrip("/")
    headers = {"Authorization": _auth_header(jenkins["auth"])}
    url = f"{job_url(base_url, job_full_name)}/{build}"
    async with httpx.AsyncClient(verify=_verify(jenkins), timeout=60) as client:
        info = await request_with_retry(
            client,
            "GET",
            f"{url}/api/json",
            what=f"Jenkins API build {job_full_name}#{build}",
            headers=headers,
            params={"tree": "number,building,result,timestamp,duration,actions[parameters[name,value],causes[shortDescription]]"},
        )
        if info.status_code == 404:
            raise ValueError(f"Jenkins job {job_full_name!r} has no build {build}")
        info.raise_for_status()
        data = info.json()
        url = f"{job_url(base_url, job_full_name)}/{data.get('number', build)}"

        probe = await request_with_retry(
            client, "GET", f"{url}/logText/progressiveText", what=f"Jenkins API log size of {job_full_name}#{build}",
            headers=headers, params={"start": str(10**15)},
        )
        size = int(probe.headers.get("x-text-size") or 0) if probe.status_code == 200 else 0
        tail = ""
        if size:
            start = max(0, size - log_tail_bytes)
            log = await request_with_retry(
                client, "GET", f"{url}/logText/progressiveText", what=f"Jenkins API log of {job_full_name}#{build}",
                headers=headers, params={"start": str(start)},
            )
            if log.status_code == 200:
                tail = log.text
                if start:
                    tail = tail.split("\n", 1)[-1]

        tests = None
        report = await request_with_retry(
            client, "GET", f"{url}/testReport/api/json", what=f"Jenkins API test report of {job_full_name}#{build}",
            headers=headers,
            params={"tree": "failCount,passCount,skipCount,suites[cases[className,name,status,errorDetails]]"},
        )
        if report.status_code == 200:
            r = report.json()
            failed = [
                {
                    "case": f"{c.get('className')}.{c.get('name')}",
                    "error": (c.get("errorDetails") or "")[:500],
                }
                for s in r.get("suites") or []
                for c in s.get("cases") or []
                if c.get("status") in ("FAILED", "REGRESSION")
            ]
            tests = {
                "fail": r.get("failCount"),
                "pass": r.get("passCount"),
                "skip": r.get("skipCount"),
                "failed_cases": failed[:_MAX_FAILED_CASES],
            }

    return {
        "number": data.get("number"),
        "building": data.get("building"),
        "result": data.get("result"),
        "timestamp": data.get("timestamp"),
        "duration": data.get("duration"),
        "parameters": _parameters(data.get("actions")),
        "causes": [
            c.get("shortDescription")
            for a in data.get("actions") or []
            for c in (a or {}).get("causes") or []
            if c.get("shortDescription")
        ],
        "log_size": size,
        "log_tail": tail,
        "tests": tests,
    }


def _parameter_text(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


async def trigger_build(jenkins: dict, job_full_name: str, parameters: dict, wait_seconds: float = 30.0) -> dict:
    """Starts one build of `job_full_name` with exactly `parameters`, over
    REST: {"queue_id", "build_number" (None if it has not left the queue
    within `wait_seconds`), "queue_url"}.

    Raises ValueError, before sending anything, when the job does not exist,
    is not buildable, or a parameter name is not one the job defines. The
    POST itself is sent once and never retried: a lost response may still
    have queued a build, and a second one would start a duplicate."""
    base_url = jenkins["base_url"].rstrip("/")
    headers = {"Authorization": _auth_header(jenkins["auth"])}
    target = job_url(base_url, job_full_name)
    async with httpx.AsyncClient(verify=_verify(jenkins), timeout=30) as client:
        job = await request_with_retry(
            client,
            "GET",
            f"{target}/api/json",
            what=f"Jenkins API definition of {job_full_name}",
            headers=headers,
            params={"tree": "buildable,property[parameterDefinitions[name]]"},
        )
        if job.status_code == 404:
            raise ValueError(f"Jenkins job {job_full_name!r} does not exist")
        job.raise_for_status()
        info = job.json()
        if info.get("buildable") is False:
            raise ValueError(f"Jenkins job {job_full_name!r} is disabled or not buildable")
        defined = {
            d.get("name")
            for prop in info.get("property") or []
            for d in (prop or {}).get("parameterDefinitions") or []
        }
        unknown = sorted(set(parameters) - defined)
        if unknown:
            raise ValueError(
                f"Jenkins job {job_full_name!r} has no parameter(s) {', '.join(unknown)}; "
                f"it defines: {', '.join(sorted(n for n in defined if n)) or 'none'}"
            )

        crumb = await request_with_retry(
            client, "GET", f"{base_url}/crumbIssuer/api/json", what=f"Jenkins API crumb issuer at {base_url}", headers=headers
        )
        if crumb.status_code == 200:
            data = crumb.json()
            headers[data["crumbRequestField"]] = data["crumb"]

        endpoint = "buildWithParameters" if defined else "build"
        resp = await request_with_retry(
            client,
            "POST",
            f"{target}/{endpoint}",
            what=f"Jenkins API trigger {job_full_name}",
            max_attempts=1,
            headers=headers,
            data={k: _parameter_text(v) for k, v in parameters.items()},
        )
        if resp.status_code >= 400:
            resp.raise_for_status()
        queue_url = resp.headers.get("location", "")
        match = re.search(r"/queue/item/(\d+)", queue_url)
        queue_id = int(match.group(1)) if match else None

        build_number = None
        if queue_id is not None:
            deadline = asyncio.get_running_loop().time() + wait_seconds
            while asyncio.get_running_loop().time() < deadline:
                item = await request_with_retry(
                    client,
                    "GET",
                    f"{base_url}/queue/item/{queue_id}/api/json",
                    what=f"Jenkins API queue item {queue_id}",
                    headers={"Authorization": headers["Authorization"]},
                )
                if item.status_code == 200:
                    build_number = ((item.json().get("executable") or {}).get("number"))
                    if build_number is not None or item.json().get("cancelled"):
                        break
                await asyncio.sleep(2)
    return {"queue_id": queue_id, "build_number": build_number, "queue_url": queue_url}


async def stop_build(jenkins: dict, job_full_name: str, build_number: int) -> None:
    base_url = jenkins["base_url"]
    headers = {"Authorization": _auth_header(jenkins["auth"])}
    verify = jenkins.get("verify_tls", True)
    if jenkins.get("ca_bundle"):
        verify = jenkins["ca_bundle"]  # httpx accepts a CA bundle path/content for `verify`

    async with httpx.AsyncClient(verify=verify, timeout=30) as client:
        crumb_resp = await request_with_retry(
            client,
            "GET",
            f"{base_url.rstrip('/')}/crumbIssuer/api/json",
            what=f"Jenkins API crumb issuer at {base_url}",
            headers=headers,
        )
        if crumb_resp.status_code == 200:
            crumb = crumb_resp.json()
            headers[crumb["crumbRequestField"]] = crumb["crumb"]

        # Safe to retry despite being a POST: stopping a build that has
        # already stopped is a no-op on Jenkins' side, so a duplicate
        # delivery costs nothing. That is not true of `triggerBuild`,
        # which is why this module only carries "stop".
        resp = await request_with_retry(
            client,
            "POST",
            f"{job_url(base_url, job_full_name)}/{build_number}/stop",
            what=f"Jenkins API stop build {job_full_name}#{build_number}",
            headers=headers,
        )
        if resp.status_code >= 400:
            resp.raise_for_status()
