"""Builds this agent's real, wire-compliant Agent Card — the actual
`a2a.types.AgentCard` protobuf message the official `a2a-sdk` serializes at
`/.well-known/agent-card.json` (confirmed the exact path via
`a2a.utils.AGENT_CARD_WELL_KNOWN_PATH`) and serves to any genuine A2A
client. This replaces an earlier vendored `a2a/types.py`/`agent_card.py`
pair that only mimicked A2A's vocabulary (same field names, incompatible
wire format) — see docs/MEMORY.md for why that wasn't actually
interoperable and what changed.
"""

from a2a.types import (
    AgentCapabilities,
    AgentCard,
    AgentExtension,
    AgentInterface,
    APIKeySecurityScheme,
    HTTPAuthSecurityScheme,
    SecurityRequirement,
    SecurityScheme,
    StringList,
)
from a2a.utils import TransportProtocol
from google.protobuf.struct_pb2 import Struct

from common.agent_meta import get_agent_meta
from common.settings import Settings

_API_KEY_SCHEME_NAME = "apiKeyAuth"
_BEARER_SCHEME_NAME = "bearerAuth"


def _security(settings: Settings) -> tuple[dict[str, SecurityScheme], list[SecurityRequirement]]:
    """The schemes this deployment accepts (AGENT_AUTH_MODE), and only those: a caller reads the
    card to learn how to authenticate. Each requirement is an alternative, so with both schemes
    on, either one is enough."""
    schemes: dict[str, SecurityScheme] = {}
    if settings.api_keys_accepted or not settings.jwt_accepted:
        schemes[_API_KEY_SCHEME_NAME] = SecurityScheme(
            api_key_security_scheme=APIKeySecurityScheme(
                location="header",
                name="x-api-key",
                description="One of the keys configured in this agent's AGENT_API_KEYS.",
            )
        )
    if settings.jwt_accepted:
        schemes[_BEARER_SCHEME_NAME] = SecurityScheme(
            http_auth_security_scheme=HTTPAuthSecurityScheme(
                scheme="Bearer",
                bearer_format="JWT",
                description=(
                    f"A JWT signed with {' or '.join(sorted(settings.jwt_algorithm_set))} by a caller whose "
                    "public key this agent holds, one per request: "
                    f"aud {settings.jwt_audience}, exp at most "
                    f"{settings.agent_jwt_max_lifetime_seconds:g} s after iat, a unique jti, and iss and sub."
                ),
            )
        )
    return schemes, [SecurityRequirement(schemes={name: StringList(list=[])}) for name in schemes]


SIGNED_APPROVALS_EXTENSION_URI = "urn:insightfinder:ari:a2a:signed-approvals:v1"


def _extensions(settings: Settings) -> list[AgentExtension]:
    """Signed approvals are not an authentication scheme, so the card states them as an extension: a caller learns
    from the card, before its first confirmation, that every confirmation needs an approval_token."""
    if not settings.approvals_required:
        return []
    params = Struct()
    params.update(
        {
            "field": "confirm_pending_action.approval_token",
            "algorithms": ["EdDSA"],
            "max_lifetime_seconds": settings.agent_approval_max_lifetime_seconds,
            "audience": settings.jwt_audience,
            "digest": "sha256 over the canonical JSON of the pending_action artifact's data",
        }
    )
    return [
        AgentExtension(
            uri=SIGNED_APPROVALS_EXTENSION_URI,
            description=(
                "Every confirm_pending_action needs an approval_token: a JWS signed with an approval key this agent "
                "holds, naming the task, the pending action, its digest and the approver. A confirmation without "
                "one is refused and changes nothing."
            ),
            required=False,
            params=params,
        )
    ]


def build_agent_card(settings: Settings) -> AgentCard:
    meta = get_agent_meta(settings.agent_kind)
    security_schemes, security_requirements = _security(settings)
    return AgentCard(
        name=settings.agent_name,
        description=meta.description,
        version=meta.version,
        # Both JSON-RPC and REST are served from the same URL (FastAPI
        # dispatches by path/content-type — see main.py); gRPC is a
        # deliberately separate, later phase (needs its own server
        # process/port — see docs/design.md).
        supported_interfaces=[
            AgentInterface(
                url=settings.agent_public_url,
                protocol_binding=TransportProtocol.JSONRPC,
                protocol_version="1.0",
            ),
            AgentInterface(
                url=settings.agent_public_url,
                protocol_binding=TransportProtocol.HTTP_JSON,
                protocol_version="1.0",
            ),
        ],
        capabilities=AgentCapabilities(
            streaming=False,  # message/stream (SSE) not implemented — every request is a Task either way
            push_notifications=True,  # tasks/pushNotificationConfig/* — real, SDK-backed (see a2a_server/wiring.py)
            extensions=_extensions(settings),
        ),
        security_schemes=security_schemes,
        security_requirements=security_requirements,
        default_input_modes=["text/plain", "application/json"],
        default_output_modes=["text/plain", "application/json"],
        skills=[meta.skill],
    )
