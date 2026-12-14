"""Signed approvals: a confirmation counts only with a token from the service a person approved in.

Without this, `confirm_pending_action {id}` is accepted from anyone who can call the agent and
knows a pending action's id, and the caller that asked for a change is the one that knows it: a
leaked API key could propose a change and approve it itself. With `AGENT_APPROVAL_PUBLIC_KEYS`
set, a confirmation must carry `approval_token`, a compact JWS (EdDSA) signed by the approving
service with a key that is not the request-token key, saying which task, which pending action and
exactly which content was approved, and by whom.

`digest` is what ties the signature to the content. The agent recomputes it from the
pending_action artifact it stored when it made the proposal, never from anything the confirming
request carries, so an approval of one change cannot be moved to another and a proposal cannot be
swapped after the person read it.

An approval is used once: the token's `jti` and the pending action are recorded as consumed in
the task's metadata (the task store, so it outlives this process when the store is a
`FileTaskStore`) and in memory (for two confirmations racing inside one process).

The caller contract, with a worked digest, is in docs/DEVELOPER_GUIDE.md §11.
"""

import hashlib
import hmac
import json
import math
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timezone

from google.protobuf import json_format

from common.a2a_server.jws import (
    EDDSA,
    KeyConfigError,
    KeySet,
    ReplayCache,
    TokenError,
    check_lifetime,
    string_claim,
    verify_compact,
)
from common.a2a_server.request_token import audience_matches
from common.settings import Settings

# The config key a verified approval travels in, into the workflow and to every capability
# (`ctx.config`). Reserved: the executor removes whatever a caller put there.
VERIFIED_APPROVAL_KEY = "verified_approval"
# Task metadata keys that record a consumed approval start with this.
CONSUMED_PREFIX = "approval_consumed:"

_MAX_SAFE_INTEGER = 2**53


def normalize(value):
    """The one change made before serialising: a whole-valued number becomes an integer.

    Every number in an A2A data part is a double. Depending on the JSON library (and, for
    protobuf's own, its version) 5 replicas arrive as `5` or `5.0`; without this the same
    artifact would hash differently for two callers."""
    if isinstance(value, bool):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("NaN and Infinity cannot be part of a digest")
        return int(value) if value.is_integer() and abs(value) < _MAX_SAFE_INTEGER else value
    if isinstance(value, dict):
        return {str(key): normalize(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [normalize(item) for item in value]
    return value


def canonical_json(value) -> str:
    return json.dumps(normalize(value), sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def content_digest(value) -> str:
    """`sha256:<hex>` over the canonical JSON (UTF-8) of an artifact's data."""
    return "sha256:" + hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class Approval:
    approver: str
    pending_action_id: str
    digest: str
    token_id: str
    approved_at: str  # the token's `iat`, ISO 8601 UTC

    def as_config(self) -> dict:
        """What a capability reads at `ctx.config["verified_approval"]`."""
        return {
            "approver": self.approver,
            "pending_action_id": self.pending_action_id,
            "digest": self.digest,
            "approval_id": self.token_id,
            "approved_at": self.approved_at,
        }

    def marker(self) -> dict:
        return {CONSUMED_PREFIX + self.pending_action_id: {**self.as_config(), "consumed_at": _iso(time.time())}}


def _iso(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat(timespec="seconds")


def consumed_markers(task_metadata: dict | None) -> list[dict]:
    return [
        value
        for key, value in (task_metadata or {}).items()
        if key.startswith(CONSUMED_PREFIX) and isinstance(value, dict)
    ]


class ApprovalVerifier:
    """`required` is false, and nothing here runs, unless approval keys are configured."""

    def __init__(self, settings: Settings, request_keys: KeySet | None = None):
        self.required = settings.approvals_required
        self.audience = settings.jwt_audience
        self.max_lifetime = settings.agent_approval_max_lifetime_seconds
        self.skew = settings.agent_token_clock_skew_seconds
        self._request_keys = request_keys
        self._replays = ReplayCache()
        self._confirmed: OrderedDict[tuple[str, str], None] = OrderedDict()
        self._lock = threading.Lock()
        self.keys: KeySet | None = None
        if not self.required:
            # Without approval keys a confirmation is a bare id from any caller with a credential: whoever asked
            # for a change can approve it. The k8s kind runs that way only when its operator said so.
            if settings.agent_kind == "k8s" and not settings.agent_allow_unsigned_approvals:
                raise KeyConfigError(
                    "AGENT_KIND=k8s does not start without signed approvals: set AGENT_APPROVAL_PUBLIC_KEYS (or "
                    "AGENT_APPROVAL_PUBLIC_KEYS_FILE) so a change is applied only with an approval signed by the "
                    "approving service, or set AGENT_ALLOW_UNSIGNED_APPROVALS=true to accept a bare confirmation "
                    "from any caller with a credential"
                )
            return
        self.keys = KeySet(
            "AGENT_APPROVAL_PUBLIC_KEYS", settings.agent_approval_public_keys, settings.agent_approval_public_keys_file
        )
        # On but unable to verify anything (an empty JWKS, say) would refuse every confirmation
        # at run time; say so at start-up instead, as the request-token verifier does.
        if not self.keys.keys():
            raise KeyConfigError("AGENT_APPROVAL_PUBLIC_KEYS[_FILE] is set but holds no public key")
        if any(key.algorithm != EDDSA for key in self.keys.keys()):
            raise KeyConfigError("AGENT_APPROVAL_PUBLIC_KEYS: approval tokens are EdDSA only; configure Ed25519 keys")
        if not (0 < self.max_lifetime <= 3600):
            raise KeyConfigError("AGENT_APPROVAL_MAX_LIFETIME_SECONDS must be in (0, 3600]")
        if not (0 <= self.skew <= 300):
            raise KeyConfigError("AGENT_TOKEN_CLOCK_SKEW_SECONDS must be in [0, 300]")
        # One key for both would give back what this control takes away: whoever can sign a
        # request could sign its approval.
        if self._shared_with_request_keys():
            raise KeyConfigError(
                "AGENT_APPROVAL_PUBLIC_KEYS and AGENT_JWT_PUBLIC_KEYS share a key; the approval key must be a different key"
            )

    def _shared_with_request_keys(self) -> set[str]:
        if self._request_keys is None or self.keys is None:
            return set()
        return self.keys.thumbprints() & self._request_keys.thumbprints()

    def verify(
        self,
        token,
        task_id: str,
        pending_action_id: str,
        pending_action: dict,
        task_metadata: dict | None,
        now: float | None = None,
    ) -> Approval:
        """Raises TokenError with the reason. Nothing is recorded as used unless every check passed."""
        now = time.time() if now is None else now
        if not isinstance(token, str) or not token:
            raise TokenError("approval_token_missing")
        # Key files are re-read while running, so the two sets are compared again here: a key
        # that has since appeared in both is not an approval key.
        shared = self._shared_with_request_keys()
        keys = [key for key in self.keys.keys() if key.thumbprint not in shared]
        try:
            claims, _ = verify_compact(token, keys, {EDDSA})
        except TokenError as exc:
            if exc.reason == "bad_signature" and self._signed_by_request_key(token):
                raise TokenError("signed_with_request_key") from exc
            raise
        if not _same(claims.get("task_id"), task_id):
            raise TokenError("wrong_task")
        if not _same(claims.get("pending_action_id"), pending_action_id):
            raise TokenError("wrong_pending_action")
        digest = content_digest(pending_action)
        if not _same(claims.get("digest"), digest):
            raise TokenError("wrong_digest")
        if "aud" in claims and not audience_matches(claims, self.audience):
            raise TokenError("wrong_audience")
        approver = string_claim(claims, "approver")
        token_id = string_claim(claims, "jti")
        issued_at, expires_at = check_lifetime(claims, now, self.max_lifetime, self.skew)

        for marker in consumed_markers(task_metadata):
            if marker.get("pending_action_id") == pending_action_id:
                raise TokenError("already_confirmed")
            if marker.get("approval_id") == token_id:
                raise TokenError("replayed")
        with self._lock:
            if (task_id, pending_action_id) in self._confirmed:
                raise TokenError("already_confirmed")
            self._replays.use(token_id, expires_at + self.skew, now)
            self._confirmed[(task_id, pending_action_id)] = None
            while len(self._confirmed) > 10_000:
                self._confirmed.popitem(last=False)
        return Approval(
            approver=approver,
            pending_action_id=pending_action_id,
            digest=digest,
            token_id=token_id,
            approved_at=_iso(issued_at),
        )

    def _signed_by_request_key(self, token: str) -> bool:
        if self._request_keys is None:
            return False
        try:
            verify_compact(token, self._request_keys.keys(), {key.algorithm for key in self._request_keys.keys()})
        except TokenError:
            return False
        return True


def _same(claim, expected: str) -> bool:
    return isinstance(claim, str) and hmac.compare_digest(claim.encode("utf-8"), expected.encode("utf-8"))


# What the person confirming is told for each reason. Deliberately not the token's content.
REFUSALS = {
    "approval_token_missing": "it carries no approval_token",
    "wrong_task": "its approval token was issued for a different task",
    "wrong_pending_action": "its approval token was issued for a different pending action",
    "wrong_digest": "its approval token does not match the content of the proposal this agent published",
    "expired": "its approval token has expired",
    "lifetime_too_long": "its approval token is valid for longer than this agent accepts",
    "issued_in_future": "its approval token is dated in the future",
    "already_confirmed": "this pending action has already been confirmed once",
    "replayed": "its approval token has already been used",
    "signed_with_request_key": "its approval token is signed with the request-signing key, not the approval key",
}


def refusal_text(reason: str) -> str:
    detail = REFUSALS.get(reason, "its approval token is not valid")
    return (
        f"This confirmation was refused and nothing was changed: {detail}. This agent applies a change only "
        "with an approval signed by the approving service."
    )


def bare_marker(pending_action_id: str) -> dict:
    """What records a confirmation as used when signed approvals are off: the pending action and when, under the
    same key a signed approval's marker has, so one check finds either."""
    return {CONSUMED_PREFIX + pending_action_id: {"pending_action_id": pending_action_id, "consumed_at": _iso(time.time())}}


# The fixed text of a task whose confirmation was recorded as used but whose workflow run was never started.
NOT_STARTED = (
    "This confirmation was recorded as used, but the change it confirmed was never started, so nothing was changed. "
    "Ask again and a fresh proposal is made."
)


def last_confirmed_action_id(task) -> str | None:
    """The id of the latest pending action of `task` (an a2a Task) that is recorded as used: the last artifact, in
    publication order, whose data id has a consumed marker. None when no confirmation is on record."""
    metadata = json_format.MessageToDict(task.metadata)
    found = None
    for artifact in task.artifacts:
        for part in artifact.parts:
            if part.HasField("data"):
                action_id = json_format.MessageToDict(part.data).get("id")
                if isinstance(action_id, str) and CONSUMED_PREFIX + action_id in metadata:
                    found = action_id
    return found


def consumed_at(task, pending_action_id: str) -> float | None:
    """When the marker of `pending_action_id` was written, as a POSIX timestamp; None when it has no readable time."""
    marker = json_format.MessageToDict(task.metadata).get(CONSUMED_PREFIX + pending_action_id)
    try:
        return datetime.fromisoformat(marker["consumed_at"]).timestamp()
    except (TypeError, KeyError, ValueError):
        return None


def confirmation_never_started(task, latest_result) -> bool:
    """Whether the latest confirmation recorded on `task` never got its workflow run: the latest run of the task's
    workflow is still the one that proposed the confirmed action (its result pauses on a proposal with that id)."""
    action_id = last_confirmed_action_id(task)
    if action_id is None or not isinstance(latest_result, dict) or latest_result.get("status") != "needs_approval":
        return False
    return any(isinstance(value, dict) and value.get("id") == action_id for value in latest_result.values())
