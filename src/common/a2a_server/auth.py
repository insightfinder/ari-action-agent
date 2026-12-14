"""Request authentication, enforced twice.

`ApiKeyMiddleware` answers first, before any route runs, and is what gives
a wrong or missing key its 401. It has to sit in front of the routes: the
SDK wraps every REST handler in `rest_error_handler`, which turns any
exception that is not an `A2AError` — a Starlette `HTTPException`
included — into `500 unknown exception`. So a check inside the request
path could only ever produce a 401 on JSON-RPC, which has no such wrapper
(found 2026-10-16: `POST /message:send` with a bad key answered 500 while
`POST /` answered 401).

`ApiKeyCallContextBuilder`, the SDK's own extension point (`a2a.server.
routes.common`), keeps the same check inside the request path, so a route
the middleware was not told about still refuses to run without a key —
with a 500 on REST, which is wrong but not open.

What counts as a valid credential is `Authenticator`'s decision, and by default it is what it
always was: one of `AGENT_API_KEYS` on `x-api-key`. Settings add to that, each off until set
(docs/DEVELOPER_GUIDE.md §11): keys from a mounted file, key ids, signed request tokens
(`AGENT_AUTH_MODE`, request_token.py), a lockout for a client address that keeps failing, and an
audit event per request (audit.py). The middleware authenticates once and leaves the result on
the ASGI scope; the context builder reads it from there, so a single-use token is not spent
twice on one request.
"""

import hashlib
import hmac
import ipaddress
import json
import math
import threading
import time
from collections import OrderedDict, deque
from dataclasses import dataclass

import structlog
from fastapi import HTTPException
from starlette.datastructures import Headers
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import BaseRoute, Match, Mount
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from a2a.server.context import ServerCallContext
from a2a.server.routes.common import DefaultServerCallContextBuilder, ServerCallContextBuilder

from common.a2a_server.audit import AuditLog
from common.a2a_server.jws import KeyConfigError, TokenError, WatchedFile
from common.a2a_server.request_token import RequestTokenVerifier
from common.settings import DEFAULT_DEV_API_KEY, Settings, get_settings

logger = structlog.get_logger()

# `DefaultServerCallContextBuilder` isn't just boilerplate to skip: it
# populates `state['headers']`, which the SDK's own version-validation
# decorator reads (`context.state.get('headers', {})` in
# `a2a.utils.version_validator`) to check the `A2A-Version` request
# header. Building a bare `ServerCallContext()` here (as an earlier
# version of this file did) silently broke every request with
# "A2A version '0.3' is not supported" — found by actually calling the
# endpoint, not by reading the SDK source. Delegating to the default
# builder for everything except the actual key check avoids losing this
# again if the SDK's context ever grows another such field.
_default_builder = DefaultServerCallContextBuilder()


_UNAUTHORIZED = "Invalid or missing x-api-key"
_UNAUTHORIZED_ANY = "Invalid or missing credentials"
_LOCKED_OUT = "Too many failed authentication attempts; try again later"
# Where the middleware leaves its verdict for the context builder, and where the context builder
# leaves the caller for the executor (`ServerCallContext.state`).
SCOPE_KEY = "ari.caller"
STATE_KEY = "caller"
# A JSON-RPC body larger than this is not read for its method name (audit only).
_MAX_PEEK_BYTES = 1024 * 1024


@dataclass(frozen=True)
class Caller:
    identity: str  # an API key's id, or a request token's `sub`; never the credential
    method: str  # "api_key" | "jwt"
    client_ip: str

    def as_state(self) -> dict:
        return {"identity": self.identity, "auth_method": self.method, "client_ip": self.client_ip}


class AuthFailure(Exception):
    """`reason` is a fixed code for the audit log; the caller is told only `detail`."""

    def __init__(self, reason: str, status_code: int, detail: str, headers: dict[str, str] | None = None, method: str = "none"):
        super().__init__(reason)
        self.reason = reason
        self.status_code = status_code
        self.detail = detail
        self.headers = headers or None
        self.method = method


def _key_digest(key: str) -> bytes:
    return hashlib.sha256(key.encode("utf-8")).digest()


class ApiKeys:
    """The accepted API keys, held as SHA-256 digests with the id each is logged under.

    A presented key is compared with every accepted key, each time in constant time and with no
    early exit, so how long a wrong key takes to be refused says nothing about how close it was
    or which key it resembled. Comparing digests also keeps the keys' lengths out of the timing."""

    def __init__(self, settings: Settings):
        self._with_ids = settings.agent_api_key_ids
        self._file = WatchedFile(settings.agent_api_keys_file) if settings.agent_api_keys_file else None
        inline = [entry.strip() for entry in settings.agent_api_keys.split(",") if entry.strip()]
        # The development default is for a process nobody configured. A deployment that mounts
        # its keys must not also answer to a key printed in this repository.
        if self._file is not None:
            inline = [entry for entry in inline if entry != DEFAULT_DEV_API_KEY]
        self._inline = inline
        self._lock = threading.Lock()
        self._file_text: str | None = None
        self._entries: list[tuple[str, bytes]] = self._build(None)
        self._warned_unreadable = False

    def _build(self, file_text: str | None) -> list[tuple[str, bytes]]:
        raw = list(self._inline)
        for line in (file_text or "").splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                raw.extend(entry.strip() for entry in line.split(",") if entry.strip())
        entries: list[tuple[str, bytes]] = []
        for position, entry in enumerate(raw, start=1):
            key_id, key = f"api-key-{position}", entry
            if self._with_ids and ":" in entry:
                named, key = entry.split(":", 1)
                key_id = named.strip() or key_id
                key = key.strip()
            if key:
                entries.append((key_id, _key_digest(key)))
        return entries

    def _current(self) -> list[tuple[str, bytes]]:
        if self._file is None:
            return self._entries
        text = self._file.read()
        with self._lock:
            if text is None and not self._warned_unreadable:
                # Unreadable: the file's keys stop being accepted until it is back.
                logger.warning("api_keys_file_unreadable")
            self._warned_unreadable = text is None
            if text != self._file_text:
                self._file_text = text
                self._entries = self._build(text)
                logger.info("api_keys_reloaded", keys=len(self._entries))
            return self._entries

    @property
    def accepts_dev_key(self) -> bool:
        return self.match(DEFAULT_DEV_API_KEY) is not None

    @property
    def empty(self) -> bool:
        return not self._current()

    def match(self, presented: str | None) -> str | None:
        """The id of the accepted key equal to `presented`, else None."""
        entries = self._current()
        digest = _key_digest(presented or "")
        found = None
        for key_id, accepted in entries:
            if hmac.compare_digest(digest, accepted) and found is None:
                found = key_id
        return found if presented else None


class FailureLimiter:
    """Locks a client address out after too many failed authentications in a window.

    While locked out, nothing from that address is evaluated, a valid credential included:
    otherwise the lockout would not slow a guesser at all. That makes the address it counts by
    matter: behind an ingress every caller arrives from the proxy's address unless
    `AGENT_TRUSTED_PROXY_CIDRS` names the proxy, and without it one bad client locks everyone out.
    In memory, so each API replica counts on its own. `max_failures` 0 turns it off."""

    def __init__(self, max_failures: int, window_seconds: float, lockout_seconds: float, max_clients: int = 50_000):
        if max_failures > 0 and not all(
            math.isfinite(value) and value > 0 for value in (window_seconds, lockout_seconds)
        ):
            raise KeyConfigError(
                "AGENT_AUTH_FAILURE_WINDOW_SECONDS and AGENT_AUTH_LOCKOUT_SECONDS must be positive numbers when "
                "AGENT_AUTH_MAX_FAILURES is set"
            )
        self.max_failures = max_failures
        self.window = window_seconds
        self.lockout = lockout_seconds
        self._max_clients = max_clients
        # Both in the order their entries run out, oldest first, so dropping what has expired and
        # evicting past the cap are pops from the front and never a scan. `_locked` is in
        # insertion order, which is expiry order because every lockout lasts the same;
        # `_failures` is kept in order of each address's latest failure.
        self._failures: OrderedDict[str, deque[float]] = OrderedDict()
        self._locked: OrderedDict[str, float] = OrderedDict()
        self._lock = threading.Lock()

    def retry_after(self, client_ip: str, now: float) -> int:
        """Whole seconds until this address may try again; 0 when it is not locked out."""
        if self.max_failures <= 0:
            return 0
        with self._lock:
            until = self._locked.get(client_ip)
            if until is None:
                return 0
            if until <= now:
                del self._locked[client_ip]
                return 0
            return max(1, int(until - now + 0.999))

    def record_failure(self, client_ip: str, now: float) -> bool:
        """Counts one failure; true when it is the one that starts a lockout."""
        if self.max_failures <= 0:
            return False
        with self._lock:
            recent = self._failures.setdefault(client_ip, deque())
            recent.append(now)
            self._failures.move_to_end(client_ip)
            while recent and recent[0] <= now - self.window:
                recent.popleft()
            locked = len(recent) >= self.max_failures
            if locked:
                del self._failures[client_ip]
                self._locked[client_ip] = now + self.lockout
                self._locked.move_to_end(client_ip)
            self._trim(now)
            return locked

    def _trim(self, now: float) -> None:
        """Drops what has run out and, past the cap, the oldest entries. Both tables stay at or
        under `max_clients` however many addresses fail, real or spoofed, and each call costs
        only what it removes. An evicted lockout ends early and an evicted count starts over;
        that is the price of the bound, paid only under a flood of more than `max_clients`
        addresses."""
        for table, expired in (
            (self._locked, lambda until: until <= now),
            (self._failures, lambda times: not times or times[-1] <= now - self.window),
        ):
            while table:
                address, oldest = next(iter(table.items()))
                if not expired(oldest) and len(table) <= self._max_clients:
                    break
                del table[address]


def _parse_address(text: str):
    text = text.strip()
    if text.startswith("["):  # [v6]:port
        text = text[1:].split("]", 1)[0]
    elif text.count(":") == 1:  # v4:port
        text = text.split(":", 1)[0]
    try:
        address = ipaddress.ip_address(text)
    except ValueError:
        return None
    return getattr(address, "ipv4_mapped", None) or address


class ClientAddress:
    """The address a request is counted and logged under.

    The TCP peer, unless the peer is one of the configured proxies; then the right-most
    `X-Forwarded-For` entry that is not itself one of them, which is the last address a trusted
    hop saw. Anything further left was written by the client and is never believed, and with no
    proxies configured the header is ignored altogether."""

    def __init__(self, trusted_cidrs: list[str]):
        self._trusted = [ipaddress.ip_network(cidr, strict=False) for cidr in trusted_cidrs]

    def _is_trusted(self, address) -> bool:
        return any(address.version == network.version and address in network for network in self._trusted)

    def of(self, scope: Scope, headers: Headers) -> str:
        client = scope.get("client")
        peer_text = client[0] if client and client[0] else "unknown"
        peer = _parse_address(peer_text)
        if peer is None:
            return peer_text
        if not self._trusted or not self._is_trusted(peer):
            return str(peer)
        nearest = peer
        hops = [hop for value in headers.getlist("x-forwarded-for") for hop in value.split(",") if hop.strip()]
        for hop in reversed(hops):
            address = _parse_address(hop)
            if address is None:
                break
            nearest = address
            if not self._is_trusted(address):
                break
        return str(nearest)


def _bearer(headers: Headers) -> str | None:
    scheme, _, token = (headers.get("authorization") or "").partition(" ")
    return token.strip() if scheme.lower() == "bearer" and token.strip() else None


class Authenticator:
    """Decides whether a request may proceed and who is asking. Built once per app (`create_app`):
    it owns the state that has to outlive a request, which is the used-token cache, the failure
    counts and the re-read key files."""

    def __init__(self, settings: Settings | None = None, audit: AuditLog | None = None):
        settings = settings or get_settings()
        if settings.auth_mode not in ("api_key", "jwt", "api_key_or_jwt"):
            raise ValueError("AGENT_AUTH_MODE must be api_key, jwt or api_key_or_jwt")
        self.mode = settings.auth_mode
        self.audit = audit or AuditLog(False)
        self.api_keys = ApiKeys(settings) if settings.api_keys_accepted else None
        # The development key is printed in this repository. It is tolerated only on a process
        # nobody has configured; once any entry-security setting is on, a deployment that still
        # answers to it (AGENT_API_KEYS left unset or naming it) is refused rather than run with
        # a public credential beside its signed tokens.
        if self.api_keys is not None and self.api_keys.accepts_dev_key and settings.entry_security_configured:
            raise KeyConfigError(
                "the built-in development API key is still accepted while entry-security settings are on: "
                "set AGENT_API_KEYS (or AGENT_API_KEYS_FILE) to real keys, or use AGENT_AUTH_MODE=jwt"
            )
        # The k8s kind can change anything in its cluster, so it has no unconfigured mode: it does not start
        # answering to the key printed in this repository, or (where API keys are accepted) to none at all.
        if settings.agent_kind == "k8s" and self.api_keys is not None:
            if self.api_keys.accepts_dev_key:
                raise KeyConfigError(
                    "AGENT_KIND=k8s does not start with the built-in development API key: set AGENT_API_KEYS (or "
                    "AGENT_API_KEYS_FILE) to real keys, or use AGENT_AUTH_MODE=jwt"
                )
            if self.api_keys.empty:
                raise KeyConfigError(
                    "AGENT_KIND=k8s does not start without an API key: set AGENT_API_KEYS (or AGENT_API_KEYS_FILE), or "
                    "use AGENT_AUTH_MODE=jwt"
                )
        self.tokens = RequestTokenVerifier(settings) if settings.jwt_accepted else None
        self.limiter = FailureLimiter(
            settings.agent_auth_max_failures,
            settings.agent_auth_failure_window_seconds,
            settings.agent_auth_lockout_seconds,
        )
        self.addresses = ClientAddress(settings.trusted_proxy_cidrs)
        self._detail = _UNAUTHORIZED if self.mode == "api_key" else _UNAUTHORIZED_ANY

    def authenticate(self, scope: Scope, headers: Headers, now: float | None = None) -> Caller:
        """Raises AuthFailure."""
        now = time.time() if now is None else now
        client_ip = self.addresses.of(scope, headers)
        retry_after = self.limiter.retry_after(client_ip, now)
        if retry_after:
            raise AuthFailure("rate_limited", 429, _LOCKED_OUT, {"Retry-After": str(retry_after)})

        reason, method = "missing_credentials", "none"
        token = _bearer(headers) if self.tokens is not None else None
        if token is not None:
            method = "jwt"
            try:
                verified = self.tokens.verify(token, now)
                return Caller(verified.subject, "jwt", client_ip)
            except TokenError as exc:
                reason = f"jwt_{exc.reason}"
        api_key = headers.get("x-api-key") if self.api_keys is not None else None
        if api_key:
            key_id = self.api_keys.match(api_key)
            if key_id is not None:
                return Caller(key_id, "api_key", client_ip)
            if token is None:
                reason, method = "invalid_api_key", "api_key"

        if self.limiter.record_failure(client_ip, now):
            logger.warning("auth_lockout_started", client_ip=client_ip, seconds=self.limiter.lockout)
        challenge = {"WWW-Authenticate": "Bearer"} if self.tokens is not None else None
        raise AuthFailure(reason, 401, self._detail, challenge, method)

    def client_ip(self, scope: Scope, headers: Headers) -> str:
        return self.addresses.of(scope, headers)


class ApiKeyCallContextBuilder(ServerCallContextBuilder):
    def __init__(self, authenticator: Authenticator | None = None):
        self._authenticator = authenticator

    @property
    def authenticator(self) -> Authenticator:
        if self._authenticator is None:
            self._authenticator = Authenticator()
        return self._authenticator

    def build(self, request: Request) -> ServerCallContext:
        caller = request.scope.get(SCOPE_KEY)
        if not isinstance(caller, Caller):
            # A route the middleware was not told about.
            try:
                caller = self.authenticator.authenticate(request.scope, request.headers)
            except AuthFailure as failure:
                raise HTTPException(failure.status_code, failure.detail, failure.headers) from None
        context = _default_builder.build(request)
        # Identity for the audit trail only. Not `context.user`: the task store files tasks under
        # the user's name, so setting it would hide every task stored before, and in
        # api_key_or_jwt mode would separate the task a key proposed from the JWT confirming it.
        context.state[STATE_KEY] = caller.as_state()
        return context


def _matches(routes: list[BaseRoute], scope: Scope) -> bool:
    """Whether a request reaches one of `routes`. A `Mount` matches on its prefix alone, and the SDK
    mounts its REST routes again under `/{tenant}` — a prefix that `/.well-known/agent-card.json`
    also has — so a mount counts only when one of its own routes matches what is left of the path."""
    for route in routes:
        match, child = route.matches(scope)
        if match is Match.NONE:
            continue
        if not isinstance(route, Mount):
            return True
        if _matches(route.routes, {**scope, **child}):
            return True
    return False


async def _peek_jsonrpc_method(headers: Headers, receive: Receive) -> tuple[str | None, Receive]:
    """A JSON-RPC request's `method`, for the audit event, and a `receive` that replays the body
    to the app. Only the method name is kept; a body that is large, of unknown length or not a
    JSON object is passed through unread or unparsed."""
    try:
        length = int(headers.get("content-length", ""))
    except ValueError:
        return None, receive
    if not (0 < length <= _MAX_PEEK_BYTES):
        return None, receive
    chunks: list[Message] = []
    body = b""
    while True:
        message = await receive()
        chunks.append(message)
        if message["type"] != "http.request":
            break
        body += message.get("body", b"")
        if not message.get("more_body", False) or len(body) > _MAX_PEEK_BYTES:
            break

    async def replay() -> Message:
        if chunks:
            return chunks.pop(0)
        return await receive()

    try:
        parsed = json.loads(body)
        method = parsed.get("method") if isinstance(parsed, dict) else None
    except (ValueError, RecursionError):
        method = None
    return (method if isinstance(method, str) else None), replay


class ApiKeyMiddleware:
    """Refuses a request for any of `protected` without a valid credential, with a 401 (a 429 while
    its address is locked out). Only those routes: the agent card, `/healthz` and FastAPI's own
    pages stay as open as they were. A pure ASGI middleware rather than `BaseHTTPMiddleware`, which
    buffers through a task group and is not something to put in front of `message:stream`'s
    server-sent events."""

    def __init__(
        self,
        app: ASGIApp,
        protected: list[BaseRoute],
        authenticator: Authenticator | None = None,
        jsonrpc: list[BaseRoute] | None = None,
    ):
        self.app = app
        self.protected = list(protected)
        self.jsonrpc = list(jsonrpc or [])
        self._authenticator = authenticator

    @property
    def authenticator(self) -> Authenticator:
        if self._authenticator is None:
            self._authenticator = Authenticator()
        return self._authenticator

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not _matches(self.protected, scope):
            await self.app(scope, receive, send)
            return
        authenticator = self.authenticator
        audit = authenticator.audit
        headers = Headers(scope=scope)
        try:
            caller = authenticator.authenticate(scope, headers)
        except AuthFailure as failure:
            audit.emit(
                "request",
                "rate_limited" if failure.status_code == 429 else "auth_failed",
                caller="anonymous",
                auth_method=failure.method,
                client_ip=authenticator.client_ip(scope, headers),
                http_method=scope.get("method"),
                path=scope.get("path"),
                reason=failure.reason,
            )
            response = JSONResponse({"detail": failure.detail}, status_code=failure.status_code, headers=failure.headers)
            await response(scope, receive, send)
            return
        scope[SCOPE_KEY] = caller
        if audit.enabled:
            a2a_method = None
            if scope.get("method") == "POST" and _matches(self.jsonrpc, scope):
                a2a_method, receive = await _peek_jsonrpc_method(headers, receive)
            audit.emit(
                "request",
                "accepted",
                caller=caller.identity,
                auth_method=caller.method,
                client_ip=caller.client_ip,
                http_method=scope.get("method"),
                path=scope.get("path"),
                a2a_method=a2a_method,
            )
        await self.app(scope, receive, send)
