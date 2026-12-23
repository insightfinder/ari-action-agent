import asyncio
from contextlib import asynccontextmanager

import httpx
import structlog
from fastapi import FastAPI

from a2a.server.routes.agent_card_routes import create_agent_card_routes
from a2a.server.routes.fastapi_routes import add_a2a_routes_to_fastapi
from a2a.server.routes.jsonrpc_routes import create_jsonrpc_routes
from a2a.server.routes.rest_routes import create_rest_routes
from a2a.server.tasks import (
    BasePushNotificationSender,
    InMemoryPushNotificationConfigStore,
)

from common import tracing
from common.a2a_server.agent_card import build_agent_card
from common.a2a_server.audit import AuditLog
from common.a2a_server.auth import ApiKeyCallContextBuilder, ApiKeyMiddleware, Authenticator
from common.a2a_server.switch import WritesSwitch
from common.a2a_server.executor import AriAgentExecutor, ConfigRequiredContextBuilder
from common.a2a_server.publishing import Publishing
from common.a2a_server.reconciler import reconcile_unfinished_tasks
from common.a2a_server.request_handler import AriRequestHandler
from common.a2a_server.task_store import build_task_store
from common.orchestration.temporal_client import data_converter_from_settings
from common.settings import get_settings


# How long the SDK keeps a task that waits for a person in memory, its artifacts included. After that a confirmation is
# answered from the task store.
_PAUSED_TASK_IN_MEMORY_SECONDS = 600


def create_app() -> FastAPI:
    settings = get_settings()
    structlog.configure(wrapper_class=structlog.make_filtering_bound_logger(settings.log_level.upper()))

    agent_card = build_agent_card(settings)

    # In-memory by design, not an oversight: this agent stores no request
    # state of its own (see docs/design.md) — the TaskStore only gives
    # `tasks/get` polling and best-effort per-task history something to
    # read within this process's lifetime, and the push-notification
    # config store only needs to survive for that same lifetime (a
    # restart means callers re-register, same as they'd re-submit a lost
    # request against any stateless service).
    task_store = build_task_store(settings.task_store_root)
    push_config_store = InMemoryPushNotificationConfigStore()
    push_sender = BasePushNotificationSender(
        # The A2A SDK owns the send loop here, so `common.http_retry`
        # can't wrap the call — but the transport can still absorb the
        # failure mode that matters for a webhook to a caller's endpoint:
        # a connection reset or refused connect while that caller is
        # rolling its pods. `retries` covers connection establishment
        # only, not a 5xx, which is the most this layer can do without
        # re-implementing the SDK's sender.
        httpx_client=httpx.AsyncClient(timeout=30, transport=httpx.AsyncHTTPTransport(retries=3)),
        config_store=push_config_store,
    )

    # Entry security (docs/DEVELOPER_GUIDE.md §11). With none of its settings set this is the
    # x-api-key check alone. Built here, before anything is served, so a control that cannot work
    # (the k8s kind with no real API key, a lockout without a window) stops the process from
    # starting instead of failing open or failing every request.
    audit = AuditLog(settings.agent_audit_log)
    authenticator = Authenticator(settings, audit)
    writes = WritesSwitch(settings.agent_writes_enabled, settings.agent_writes_switch_file)

    publishing = Publishing()
    request_handler = AriRequestHandler(
        agent_executor=AriAgentExecutor(writes=writes, audit=audit, task_store=task_store, publishing=publishing),
        task_store=task_store,
        agent_card=agent_card,
        push_config_store=push_config_store,
        push_sender=push_sender,
        request_context_builder=ConfigRequiredContextBuilder(),
        interrupted_task_timeout=_PAUSED_TASK_IN_MEMORY_SECONDS,
    )

    context_builder = ApiKeyCallContextBuilder(authenticator)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        # Refuse to start without a payload encryption key (unless the
        # local-dev opt-out is set) rather than on the first request, when
        # the Temporal client is first built.
        data_converter_from_settings(settings)
        tracing.init_tracing(settings.agent_name, settings.trace_server_url, settings.environment)
        reconcile = asyncio.create_task(reconcile_unfinished_tasks(task_store, publishing))
        try:
            yield
        finally:
            reconcile.cancel()
            tracing.shutdown_tracing()

    app = FastAPI(
        title=settings.agent_name,
        description=agent_card.description,
        version=agent_card.version,
        lifespan=lifespan,
    )

    # JSON-RPC and REST both mounted, per the scope decided in
    # docs/design.md: full A2A spec compliance for these two transports.
    # gRPC needs its own server process/port and protobuf codegen
    # dependencies — a deliberate, separate follow-up phase, not bundled
    # in here (see docs/design.md's transport section).
    jsonrpc_routes = create_jsonrpc_routes(request_handler, rpc_url="/", context_builder=context_builder)
    rest_routes = create_rest_routes(request_handler, context_builder=context_builder)
    add_a2a_routes_to_fastapi(
        app,
        agent_card_routes=create_agent_card_routes(agent_card),
        jsonrpc_routes=jsonrpc_routes,
        rest_routes=rest_routes,
    )
    # Every A2A operation needs a credential; the agent card and /healthz do not. See auth.py for
    # why this is a middleware and not only the context builder.
    app.add_middleware(
        ApiKeyMiddleware,
        protected=[*jsonrpc_routes, *rest_routes],
        authenticator=authenticator,
        jsonrpc=jsonrpc_routes,
    )

    @app.get("/healthz")
    async def healthz():
        return {"status": "ok"}

    return app
