"""A scripted stand-in for the LLM: an OpenAI Responses API endpoint that answers from per-scenario scripts.

The agent's worker calls whatever llm.base_url a request names, so each test gets its own scenario path
(http://<host>/s/<scenario>/v1) and no real model or key is needed. Which step is asking is read from the prompt's
own sentinel (RESOLUTION_JSON:, CHANGE_JSON:, ...) or the system prompt's role, never from extra words added to the
request: those words would reach the code that matches names and quotes in the request.

Every call is recorded (scenario, step, system prompt, prompt, whether a bearer key came with it), so the tests can
check what reached the model, for instance that no Secret value ever did. A call no script answers is recorded as
unscripted and answered with an empty object; the tests fail on it, because an unanswered planner would otherwise
fall back to a default plan and pass for the wrong reason.
"""

import json
import threading
import time
import uuid
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# The step each sentinel belongs to (the capability prompts end with one of these).
SENTINELS = {
    "RESOLUTION_JSON:": "resolve",     # find_workload
    "CHANGE_JSON:": "change",          # propose_change, typed actions
    "OPERATIONS_JSON:": "operations",  # propose_change, generic operations (kube_operations)
    "READS_JSON:": "reads",            # read_resources
    "QUERY_JSON:": "query",            # query_resources
}
STEP_SENTINEL = {step: sentinel for sentinel, step in SENTINELS.items()}


def step_of(instructions: str, prompt: str) -> str:
    for sentinel, step in SENTINELS.items():
        if sentinel in prompt:
            return step
    if "planning stage" in instructions:
        return "plan"
    if "response-writing stage" in instructions:
        return "respond"
    return "unknown"


@dataclass
class Call:
    scenario: str
    step: str
    instructions: str
    prompt: str
    bearer: str
    at: float = field(default_factory=time.time)


class FakeLLM:
    def __init__(self, host_from_pod: str):
        self.host_from_pod = host_from_pod
        self.scripts: dict[str, dict] = {}
        self.calls: list[Call] = []
        self.unscripted: list[tuple[str, str]] = []
        self._lock = threading.Lock()
        self._server: ThreadingHTTPServer | None = None

    # ---------------------------------------------------------------- scripting

    def script(self, scenario: str, **steps) -> None:
        """Answers for one scenario, by step: plan, resolve, change, operations, reads, query, respond. A value is a
        dict (sent after the step's sentinel), a str (sent as it is), a list (one answer per call, the last one
        repeated) or a callable taking the prompt."""
        steps.setdefault("respond", "The agent finished this request; see the artifacts for the details.")
        with self._lock:
            self.scripts[scenario] = steps

    def config(self, scenario: str, api_key: str) -> dict:
        """The request's llm block for a scenario."""
        return {"provider": "openai", "api_key": api_key, "model": "fullstack-fake", "base_url": f"{self.base_url}/s/{scenario}/v1"}

    @property
    def base_url(self) -> str:
        return f"http://{self.host_from_pod}:{self.port}"

    def calls_for(self, scenario: str) -> list[Call]:
        with self._lock:
            return [c for c in self.calls if c.scenario == scenario]

    def answer(self, scenario: str, step: str, prompt: str) -> str:
        with self._lock:
            steps = self.scripts.get(scenario)
            value = None if steps is None else steps.get(step)
            if isinstance(value, list):
                used = sum(1 for c in self.calls if c.scenario == scenario and c.step == step) - 1
                value = value[min(used, len(value) - 1)] if value else None
            if value is None:
                self.unscripted.append((scenario, step))
        if callable(value):
            value = value(prompt)
        if value is None:
            return "{}"
        if isinstance(value, (dict, list)):
            sentinel = STEP_SENTINEL.get(step)
            text = json.dumps(value)
            return f"{sentinel}\n{text}" if sentinel else text
        return str(value)

    # ---------------------------------------------------------------- server

    def start(self) -> "FakeLLM":
        llm = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):  # quiet: the test output is not the place for request lines
                pass

            def do_POST(self):
                parts = self.path.strip("/").split("/")
                length = int(self.headers.get("content-length") or 0)
                try:
                    body = json.loads(self.rfile.read(length) or b"{}")
                except ValueError:
                    body = {}
                if len(parts) < 4 or parts[0] != "s" or parts[-1] != "responses":
                    self.send_error(404)
                    return
                scenario = parts[1]
                instructions = str(body.get("instructions") or "")
                prompt = body.get("input")
                prompt = prompt if isinstance(prompt, str) else json.dumps(prompt)
                step = step_of(instructions, prompt)
                auth = self.headers.get("authorization") or ""
                with llm._lock:
                    llm.calls.append(Call(scenario, step, instructions, prompt, auth.partition(" ")[2]))
                text = llm.answer(scenario, step, prompt)
                payload = json.dumps(_response(body.get("model") or "fullstack-fake", text)).encode()
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        # Loopback only: the worker pod reaches it through host.docker.internal.
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        threading.Thread(target=self._server.serve_forever, name="fake-llm", daemon=True).start()
        return self

    @property
    def port(self) -> int:
        return self._server.server_address[1]

    def stop(self) -> None:
        if self._server:
            self._server.shutdown()
            self._server.server_close()


def _response(model: str, text: str) -> dict:
    """A Responses API object with what the openai SDK reads (output_text, usage)."""
    return {
        "id": f"resp_{uuid.uuid4().hex}",
        "object": "response",
        "created_at": int(time.time()),
        "status": "completed",
        "model": model,
        "output": [{
            "type": "message", "id": f"msg_{uuid.uuid4().hex}", "status": "completed", "role": "assistant",
            "content": [{"type": "output_text", "text": text, "annotations": []}],
        }],
        "usage": {
            "input_tokens": 10, "output_tokens": 10, "total_tokens": 20,
            "input_tokens_details": {"cached_tokens": 0}, "output_tokens_details": {"reasoning_tokens": 0},
        },
        "parallel_tool_calls": True, "tool_choice": "auto", "tools": [], "error": None, "incomplete_details": None,
        "instructions": None, "metadata": {}, "temperature": 1.0, "top_p": 1.0, "text": {"format": {"type": "text"}},
    }
