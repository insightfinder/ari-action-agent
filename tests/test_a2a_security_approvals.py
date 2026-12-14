"""Confirmations: signed approvals, the writes switch and the task-phase audit event, each off
(today's behaviour) and on. Driven through the real app and SDK, with Temporal scripted."""

import json
import os
from unittest.mock import MagicMock

import pytest
import structlog
from a2a.types import Task
from google.protobuf import json_format

from tests.a2a_security_fakes import (  # noqa: I001 - sets sys.path
    API_KEY,
    ISSUER,
    LLM_KEY,
    PENDING,
    PROMPT,
    FakeTemporal,
    KeyPair,
    approval_claims,
    headers,
    logged,
    make_client,
    pending_artifact,
    propose,
    request_claims,
    reset_caches,
    send,
    status_text,
)

import common.a2a_server.approval_token as approval_token_module
import common.a2a_server.executor as executor_module
from common.a2a_server.approval_token import canonical_json, content_digest, normalize
from common.a2a_server.jws import KeyConfigError
from common.a2a_server.switch import WritesSwitch

FAILED = "TASK_STATE_FAILED"
COMPLETED = "TASK_STATE_COMPLETED"
PAUSED = "TASK_STATE_INPUT_REQUIRED"
PENDING_2 = {"id": "pa2", "action": "trigger_build", "job": "deploy/checkout", "parameters": {"replicas": 6}}
SECOND_PROPOSAL = {"status": "needs_approval", "message": "one more", "pending_action": PENDING_2}


@pytest.fixture(autouse=True)
def _fresh_settings():
    yield
    reset_caches()  # after monkeypatch has put the environment back


@pytest.fixture
def approver():
    return KeyPair()


@pytest.fixture
def temporal():
    return FakeTemporal()


def approving_client(monkeypatch, temporal, approver, **env):
    env.setdefault("AGENT_APPROVAL_PUBLIC_KEYS", approver.public_pem)
    return make_client(monkeypatch, temporal, **env)


def digest_of(task: dict, action_id: str = "pa1") -> str:
    """What the approving service does: hash the artifact's data as it received it."""
    (part,) = pending_artifact(task, action_id)["parts"]
    return content_digest(part["data"])


def confirm(client, task: dict, token: str | None, action_id: str = "pa1", **extra) -> dict:
    request = {"id": action_id, **({"approval_token": token} if token is not None else {})}
    response = send(client, {"confirm_pending_action": request, **extra}, task)
    assert response.status_code == 200, response.text
    return response.json()["task"]


def good_token(signer, task: dict, action_id: str = "pa1", **overrides) -> str:
    return signer.sign(approval_claims(task["id"], action_id, digest_of(task, action_id), **overrides))


# --- the digest ---------------------------------------------------------------------------------

# The worked example of docs/K8S_AGENT_INTERFACE.md section 3.5: change one, change the other.
EXAMPLE = {
    "id": "b2c1",
    "action": "scale",
    "target": {"kind": "Deployment", "namespace": "shop", "name": "checkout"},
    "after": {"replicas": 5.0},
    "ratio": 0.5,
    "note": "café",
}
EXAMPLE_CANONICAL = (
    '{"action":"scale","after":{"replicas":5},"id":"b2c1","note":"café","ratio":0.5,'
    '"target":{"kind":"Deployment","name":"checkout","namespace":"shop"}}'
)
EXAMPLE_DIGEST = "sha256:a05f3e247ec7c24081af2d5bbd55cad22c98689263e50475b140e71c0fb7ea70"


def test_the_documented_digest_example_holds():
    assert canonical_json(EXAMPLE) == EXAMPLE_CANONICAL
    assert content_digest(EXAMPLE) == EXAMPLE_DIGEST


def test_the_digest_does_not_depend_on_key_order_or_on_how_a_whole_number_arrived():
    reordered = json.loads(json.dumps(dict(reversed(list(EXAMPLE.items())))))
    as_integers = {**EXAMPLE, "after": {"replicas": 5}}

    assert content_digest(reordered) == content_digest(as_integers) == EXAMPLE_DIGEST
    assert content_digest({**EXAMPLE, "after": {"replicas": 6}}) != EXAMPLE_DIGEST
    assert content_digest({**EXAMPLE, "ratio": 0.25}) != EXAMPLE_DIGEST


def test_normalising_keeps_everything_that_is_not_a_whole_number():
    assert normalize({"a": [1.0, 1.5, True, None, "1.0", -0.0, 2.0**60]}) == {"a": [1, 1.5, True, None, "1.0", 0, 2.0**60]}
    with pytest.raises(ValueError):
        content_digest({"a": float("nan")})


# --- off: today's behaviour -------------------------------------------------------------------------


def test_without_approval_keys_a_confirmation_needs_no_token(monkeypatch, temporal):
    client = make_client(monkeypatch, temporal)
    task = propose(client)

    done = confirm(client, task, None)

    assert done["status"]["state"] == COMPLETED
    (confirmation,) = temporal.confirmations
    assert confirmation["confirmed_action"]["id"] == "pa1"
    assert set(confirmation) == {"prompt", "history", "config", "confirmed_action"}  # the workflow input is unchanged
    # No digest without signed approvals; the confirmation itself is on record as used (so it is not run twice).
    assert "metadata" not in pending_artifact(task) and list(done["metadata"]) == ["approval_consumed:pa1"]


def test_a_caller_cannot_plant_a_verified_approval(monkeypatch, temporal, approver):
    planted = {"approver": "ceo@example.com"}

    client = make_client(monkeypatch, temporal)
    confirm(client, propose(client), None, verified_approval=planted)
    assert "verified_approval" not in temporal.confirmations[0]["config"]

    temporal = FakeTemporal()
    client = approving_client(monkeypatch, temporal, approver)
    task = propose(client)
    send(client, {"verified_approval": planted})  # on a request that confirms nothing, too
    confirm(client, task, good_token(approver, task), verified_approval=planted)
    assert "verified_approval" not in temporal.started[1]["config"]
    assert temporal.confirmations[0]["config"]["verified_approval"]["approver"] == "alice@example.com"


# --- on ---------------------------------------------------------------------------------------------


def test_a_signed_approval_is_applied_and_names_the_approver_to_the_run(monkeypatch, temporal, approver):
    client = approving_client(monkeypatch, temporal, approver)
    task = propose(client)
    claims = approval_claims(task["id"], "pa1", digest_of(task))

    done = confirm(client, task, approver.sign(claims))

    assert done["status"]["state"] == COMPLETED
    (confirmation,) = temporal.confirmations
    expected = {"approver": "alice@example.com", "pending_action_id": "pa1", "digest": digest_of(task), "approval_id": claims["jti"]}
    assert expected.items() <= confirmation["config"]["verified_approval"].items()
    # The run gets the approval in its config only.
    assert set(confirmation) == {"prompt", "history", "config", "confirmed_action"}
    # The token itself goes no further than the executor.
    assert "confirm_pending_action" not in confirmation["config"]
    # Recorded on the task: who approved what, and that this approval is spent.
    assert expected.items() <= done["metadata"]["approval_consumed:pa1"].items()


def test_the_agent_publishes_the_digest_it_will_compare_against(monkeypatch, temporal, approver):
    client = approving_client(monkeypatch, temporal, approver)

    task = propose(client)

    artifact = pending_artifact(task)
    assert artifact["metadata"]["digest"] == digest_of(task) == content_digest(PENDING)


def test_reads_and_proposals_need_no_approval(monkeypatch, temporal, approver):
    client = approving_client(monkeypatch, temporal, approver)

    task = propose(client)

    assert client.get(f"/tasks/{task['id']}", headers=headers(**{"x-api-key": API_KEY})).status_code == 200


def still_paused(result: dict, action_id: str = "pa1", before: dict | None = None) -> bool:
    """The task is as it was before a refused confirmation: waiting, its proposal published, nothing more consumed."""
    return (
        result["status"]["state"] == PAUSED
        and pending_artifact(result, action_id)["parts"][0]["data"]["id"] == action_id
        and result.get("metadata", {}) == (before or {}).get("metadata", {})
    )


def refused(client, temporal, task, token, action_id="pa1") -> str:
    """Asserts the confirmation was refused without running anything and without ending the task: a request that is
    not a valid confirmation must not cost the paused task its proposal. Returns the message."""
    before = len(temporal.started)
    result = confirm(client, task, token, action_id)
    assert still_paused(result, action_id, task), result
    assert len(temporal.started) == before
    assert "nothing was changed" in status_text(result) and "still waiting" in status_text(result)
    return status_text(result)


def test_a_confirmation_without_a_token_is_refused(monkeypatch, temporal, approver):
    client = approving_client(monkeypatch, temporal, approver)

    assert "carries no approval_token" in refused(client, temporal, propose(client), None)


@pytest.mark.parametrize("token", ["", 7, {"jws": "x"}, "not-a-token", "a.b.c"])
def test_a_token_that_is_not_a_token_is_refused(monkeypatch, temporal, approver, token):
    client = approving_client(monkeypatch, temporal, approver)

    refused(client, temporal, propose(client), token)


@pytest.mark.parametrize("request_value", ["pa1", ["pa1"], 7, {"id": 7}, {"id": ["pa1"]}, {"approval_token": "x"}])
def test_a_malformed_confirmation_is_refused_instead_of_crashing_and_the_task_stays_paused(monkeypatch, temporal, approver, request_value):
    client = approving_client(monkeypatch, temporal, approver)
    task = propose(client)

    response = send(client, {"confirm_pending_action": request_value}, task)

    assert response.status_code == 200
    assert still_paused(response.json()["task"])
    assert temporal.confirmations == []


def test_an_approval_of_different_content_is_refused(monkeypatch, temporal, approver):
    client = approving_client(monkeypatch, temporal, approver)
    task = propose(client)
    other = content_digest({**PENDING, "parameters": {"replicas": 500}})

    message = refused(client, temporal, task, approver.sign(approval_claims(task["id"], "pa1", other)))

    assert "does not match the content of the proposal" in message


def test_the_digest_is_recomputed_from_the_stored_proposal_not_taken_from_the_caller(monkeypatch, temporal, approver):
    client = approving_client(monkeypatch, temporal, approver)
    task = propose(client)
    other = content_digest({**PENDING, "parameters": {"replicas": 500}})
    token = approver.sign(approval_claims(task["id"], "pa1", other))

    # The caller sends the digest and the altered content along; neither is read.
    result = confirm(client, task, token, digest=other, pending_action={**PENDING, "parameters": {"replicas": 500}})

    assert still_paused(result) and temporal.confirmations == []


def test_an_approval_for_another_task_is_refused(monkeypatch, temporal, approver):
    client = approving_client(monkeypatch, temporal, approver)
    first, second = propose(client), propose(client)
    assert digest_of(first) == digest_of(second)  # same content, so only the task id tells them apart

    message = refused(client, temporal, second, good_token(approver, first))

    assert "different task" in message


def test_an_approval_for_another_pending_action_is_refused(monkeypatch, temporal, approver):
    client = approving_client(monkeypatch, temporal, approver)
    task = propose(client)
    token = approver.sign(approval_claims(task["id"], "pa2", digest_of(task)))

    assert "different pending action" in refused(client, temporal, task, token)


@pytest.mark.parametrize(
    "overrides, said",
    [
        ({"iat": 1_700_000_000, "exp": 1_700_000_060}, "expired"),
        ({"exp": 4_000_000_000}, "valid for longer"),
        ({"iat": 3_999_999_990, "exp": 4_000_000_000}, "dated in the future"),
        ({"exp": None}, "not valid"),
        ({"iat": None}, "not valid"),
        ({"jti": None}, "not valid"),
        ({"approver": None}, "not valid"),
        ({"approver": ""}, "not valid"),
        ({"aud": "https://some-other-agent.test"}, "not valid"),
    ],
)
def test_an_approval_with_a_bad_claim_is_refused(monkeypatch, temporal, approver, overrides, said):
    client = approving_client(monkeypatch, temporal, approver)
    task = propose(client)

    assert said in refused(client, temporal, task, good_token(approver, task, **overrides))


def test_an_approval_naming_this_agent_as_its_audience_is_accepted(monkeypatch, temporal, approver):
    client = approving_client(monkeypatch, temporal, approver)
    task = propose(client)

    assert confirm(client, task, good_token(approver, task, aud="https://agent.test"))["status"]["state"] == COMPLETED


def test_an_approval_signed_by_an_unknown_key_is_refused(monkeypatch, temporal, approver):
    client = approving_client(monkeypatch, temporal, approver)
    task = propose(client)

    refused(client, temporal, task, good_token(KeyPair(), task))


def test_an_approval_signed_with_the_request_key_is_refused(monkeypatch, temporal, approver):
    requester = KeyPair()
    client = approving_client(
        monkeypatch,
        temporal,
        approver,
        AGENT_AUTH_MODE="api_key_or_jwt",
        AGENT_JWT_PUBLIC_KEYS=requester.public_pem,
        AGENT_JWT_ISSUERS=ISSUER,
    )
    bearer = headers(Authorization=f"Bearer {requester.sign(request_claims())}")
    task = propose(client, auth=bearer)

    # Whoever holds the request key can call the agent, and still cannot approve.
    message = refused(client, temporal, task, good_token(requester, task))

    assert "request-signing key" in message


def test_one_key_for_requests_and_approvals_stops_the_app_from_starting(monkeypatch, temporal):
    shared = KeyPair()

    with pytest.raises(KeyConfigError, match="must be a different key"):
        make_client(
            monkeypatch,
            temporal,
            AGENT_AUTH_MODE="jwt",
            AGENT_JWT_PUBLIC_KEYS=shared.public_pem,
            AGENT_JWT_ISSUERS=ISSUER,
            AGENT_APPROVAL_PUBLIC_KEYS=shared.public_pem,
        )


def test_a_key_that_later_appears_in_both_files_no_longer_approves(monkeypatch, temporal, approver, tmp_path):
    requester = KeyPair()
    request_keys = tmp_path / "request.pem"
    request_keys.write_text(requester.public_pem)
    client = approving_client(
        monkeypatch, temporal, approver, AGENT_AUTH_MODE="api_key_or_jwt", AGENT_JWT_PUBLIC_KEYS_FILE=str(request_keys), AGENT_JWT_ISSUERS=ISSUER
    )
    task = propose(client)

    request_keys.write_text(requester.public_pem + approver.public_pem)  # a mistake made while the agent runs

    refused(client, temporal, task, good_token(approver, task))


@pytest.mark.parametrize(
    "env, message",
    [
        ({"AGENT_APPROVAL_PUBLIC_KEYS": "not a key"}, "no PEM public key"),
        ({"AGENT_APPROVAL_PUBLIC_KEYS": '{"keys": []}'}, "holds no public key"),
        ({"AGENT_APPROVAL_PUBLIC_KEYS": "", "AGENT_APPROVAL_PUBLIC_KEYS_FILE": "EMPTY_JWKS_FILE"}, "holds no public key"),
        ({"AGENT_APPROVAL_PUBLIC_KEYS_FILE": "/no/such/file"}, "cannot be read"),
        ({"AGENT_APPROVAL_PUBLIC_KEYS": KeyPair("ES256").public_pem}, "EdDSA only"),
        ({"AGENT_APPROVAL_MAX_LIFETIME_SECONDS": "0"}, "AGENT_APPROVAL_MAX_LIFETIME_SECONDS"),
    ],
)
def test_half_configured_approvals_stop_the_app_from_starting(monkeypatch, temporal, approver, env, message, tmp_path):
    if env.get("AGENT_APPROVAL_PUBLIC_KEYS_FILE") == "EMPTY_JWKS_FILE":
        (tmp_path / "jwks.json").write_text('{"keys": []}')
        env = {**env, "AGENT_APPROVAL_PUBLIC_KEYS_FILE": str(tmp_path / "jwks.json")}
    with pytest.raises(KeyConfigError, match=message):
        approving_client(monkeypatch, temporal, approver, **env)


def test_approval_keys_from_a_file_rotate_without_a_restart(monkeypatch, temporal, tmp_path):
    old, new = KeyPair(), KeyPair()
    path = tmp_path / "approval.pem"
    path.write_text(old.public_pem)
    client = make_client(monkeypatch, temporal, AGENT_APPROVAL_PUBLIC_KEYS_FILE=str(path))

    task = propose(client)
    path.write_text(old.public_pem + new.public_pem)  # both active while the signer switches
    assert confirm(client, task, good_token(new, task))["status"]["state"] == COMPLETED

    task = propose(client)
    path.write_text(new.public_pem + "\n")  # the old key retired
    refused(client, temporal, task, good_token(old, task))


# --- single use -------------------------------------------------------------------------------------


def test_a_pending_action_is_confirmed_once(monkeypatch, approver):
    temporal = FakeTemporal(confirmed_results=[SECOND_PROPOSAL])
    client = approving_client(monkeypatch, temporal, approver)
    task = propose(client)

    paused_again = confirm(client, task, good_token(approver, task))
    assert paused_again["status"]["state"] == PAUSED  # the task takes messages again, pa1 is still among its artifacts

    message = refused(client, temporal, paused_again, good_token(approver, task))  # a fresh, valid token
    assert "already been confirmed" in message


def test_an_approval_token_is_used_once(monkeypatch, approver):
    temporal = FakeTemporal(confirmed_results=[SECOND_PROPOSAL])
    client = approving_client(monkeypatch, temporal, approver)
    task = propose(client)
    token_id = "the-one-approval"
    paused_again = confirm(client, task, good_token(approver, task, jti=token_id))

    # A valid approval of the second proposal in every respect but its reused id.
    reused = good_token(approver, paused_again, "pa2", jti=token_id)

    assert "already been used" in refused(client, temporal, paused_again, reused, "pa2")


def test_the_second_proposal_of_a_task_is_approved_with_its_own_token(monkeypatch, approver):
    temporal = FakeTemporal(confirmed_results=[SECOND_PROPOSAL])
    client = approving_client(monkeypatch, temporal, approver)
    task = propose(client)
    paused_again = confirm(client, task, good_token(approver, task))

    done = confirm(client, paused_again, good_token(approver, paused_again, "pa2"), "pa2")

    assert done["status"]["state"] == COMPLETED
    assert [c["config"]["verified_approval"]["pending_action_id"] for c in temporal.confirmations] == ["pa1", "pa2"]
    assert {"approval_consumed:pa1", "approval_consumed:pa2"} <= set(done["metadata"])


@pytest.mark.parametrize("what", ["the pending action", "the token"])
def test_single_use_survives_an_api_restart(monkeypatch, approver, tmp_path, what):
    store = tmp_path / "tasks"
    temporal = FakeTemporal(confirmed_results=[SECOND_PROPOSAL])
    client = approving_client(monkeypatch, temporal, approver, TASK_STORE_ROOT=str(store))
    task = propose(client)
    token_id = "spent-before-the-restart"
    paused_again = confirm(client, task, good_token(approver, task, jti=token_id))

    # A new process: nothing in memory, the same task store on disk.
    restarted = approving_client(monkeypatch, temporal, approver, TASK_STORE_ROOT=str(store))
    assert restarted.get(f"/tasks/{task['id']}", headers=headers(**{"x-api-key": API_KEY})).json()["status"]["state"] == PAUSED

    if what == "the pending action":
        message = refused(restarted, temporal, paused_again, good_token(approver, task))
        assert "already been confirmed" in message
    else:
        message = refused(restarted, temporal, paused_again, good_token(approver, paused_again, "pa2", jti=token_id), "pa2")
        assert "already been used" in message


def test_a_refused_confirmation_leaves_the_task_open_for_a_valid_one(monkeypatch, temporal, approver):
    # This test used to assert the opposite (a refusal closed the task). That let any caller with a credential end
    # somebody's pending approval with one bad request; a refusal now changes nothing, and an approval still needs
    # a valid token, so being able to try again gives nothing away.
    client = approving_client(monkeypatch, temporal, approver)
    task = propose(client)
    assert still_paused(confirm(client, task, None)) and temporal.confirmations == []

    retry = send(client, {"confirm_pending_action": {"id": "pa1", "approval_token": good_token(approver, task)}}, task)

    assert retry.status_code == 200 and retry.json()["task"]["status"]["state"] == COMPLETED and len(temporal.confirmations) == 1


class _RecordingTemporal(FakeTemporal):
    """Notes what the task store holds on disk at the moment a confirmed workflow would start."""

    def __init__(self, store, **kwargs):
        super().__init__(**kwargs)
        self._store = store
        self.stored_metadata: dict | None = None

    async def start_workflow(self, _run, workflow_input, id, task_queue):  # noqa: A002
        if workflow_input.get("confirmed_action"):
            for path in self._store.rglob("*.pb"):
                stored = Task.FromString(path.read_bytes())
                if stored.id == id:
                    self.stored_metadata = json_format.MessageToDict(stored.metadata)
        return await super().start_workflow(_run, workflow_input, id, task_queue)


def test_the_approval_is_on_disk_as_spent_before_the_change_starts(monkeypatch, approver, tmp_path):
    store = tmp_path / "tasks"
    temporal = _RecordingTemporal(store)
    client = approving_client(monkeypatch, temporal, approver, TASK_STORE_ROOT=str(store))
    task = propose(client)

    confirm(client, task, good_token(approver, task, jti="recorded-first"))

    assert temporal.stored_metadata["approval_consumed:pa1"]["approval_id"] == "recorded-first"


def test_an_approval_that_cannot_be_recorded_is_refused(monkeypatch, temporal, approver):
    client = approving_client(monkeypatch, temporal, approver)
    task = propose(client)

    async def never(self, context, marker):
        return False

    monkeypatch.setattr(executor_module.AriAgentExecutor, "_approval_recorded", never)

    # A valid approval that could not be put on record: unlike a request that is no valid confirmation, this one ends
    # the task (the record may or may not have been written, so the proposal is not left open to a second use).
    result = confirm(client, task, good_token(approver, task))
    assert result["status"]["state"] == FAILED and "could not be recorded as used" in status_text(result) and temporal.confirmations == []


@pytest.mark.asyncio
async def test_waiting_for_the_record_reads_the_task_store(monkeypatch):
    monkeypatch.setattr(executor_module, "_MARKER_WAIT_STEPS", 3)
    monkeypatch.setattr(executor_module, "_MARKER_WAIT_SECONDS", 0)
    marker = {"approval_consumed:pa1": {"approval_id": "x"}}
    with_marker = Task(id="t1")
    with_marker.metadata.update(marker)
    reads = []

    class Store:
        def __init__(self, results):
            self._results = results

        async def get(self, task_id, context):
            reads.append(task_id)
            return self._results.pop(0) if self._results else None

    context = MagicMock(task_id="t1")
    late = executor_module.AriAgentExecutor(task_store=Store([None, Task(id="t1"), with_marker]))
    assert await late._approval_recorded(context, marker) is True and reads == ["t1"] * 3
    assert await executor_module.AriAgentExecutor(task_store=Store([Task(id="t1")] * 5))._approval_recorded(context, marker) is False
    assert await executor_module.AriAgentExecutor()._approval_recorded(context, marker) is True  # no store to wait on


def test_neither_the_approval_token_nor_the_llm_key_is_kept_with_the_task(monkeypatch, temporal, approver, tmp_path):
    store = tmp_path / "tasks"
    client = approving_client(monkeypatch, temporal, approver, TASK_STORE_ROOT=str(store))
    task = propose(client)
    token = good_token(approver, task)
    refused_task = propose(client)
    bad_token = good_token(KeyPair(), refused_task)

    confirm(client, task, token)
    confirm(client, refused_task, bad_token)

    on_disk = b"".join(path.read_bytes() for path in store.rglob("*.pb"))
    for shown in (task, refused_task):
        body = client.get(f"/tasks/{shown['id']}", headers=headers(**{"x-api-key": API_KEY})).text
        for secret in (token, bad_token, LLM_KEY):
            assert secret not in body and secret.encode() not in on_disk


def test_an_approval_key_file_swapped_the_way_a_secret_mount_is_takes_effect(monkeypatch, temporal, tmp_path):
    # The kubelet replaces a mounted Secret by renaming a symlink; the path stays, the size too.
    old, new = KeyPair(), KeyPair()
    (tmp_path / "v1").write_text(old.public_pem)
    (tmp_path / "v2").write_text(new.public_pem)
    assert len(old.public_pem) == len(new.public_pem)
    mounted = tmp_path / "approval.pem"
    mounted.symlink_to(tmp_path / "v1")
    client = make_client(monkeypatch, temporal, AGENT_APPROVAL_PUBLIC_KEYS_FILE=str(mounted))
    task = propose(client)
    assert confirm(client, task, good_token(old, task))["status"]["state"] == COMPLETED

    (tmp_path / "next").symlink_to(tmp_path / "v2")
    os.replace(tmp_path / "next", mounted)

    task = propose(client)
    assert confirm(client, task, good_token(new, task))["status"]["state"] == COMPLETED
    task = propose(client)
    refused(client, temporal, task, good_token(old, task))


# --- the writes switch ------------------------------------------------------------------------------


def test_with_writes_off_every_confirmation_is_refused_and_proposals_still_work(monkeypatch, temporal):
    client = make_client(monkeypatch, temporal, AGENT_WRITES_ENABLED="false")
    task = propose(client)  # reading and proposing are untouched

    result = confirm(client, task, None)

    # Refused, and the proposal keeps waiting: it can be confirmed once changes are enabled again.
    assert still_paused(result)
    assert "disabled on this agent by its operator" in status_text(result)
    assert temporal.confirmations == []


def test_the_switch_file_is_read_on_every_confirmation(monkeypatch, temporal, tmp_path):
    switch = tmp_path / "writes-enabled"
    switch.write_text("true\n")
    client = make_client(monkeypatch, temporal, AGENT_WRITES_SWITCH_FILE=str(switch))

    assert confirm(client, propose(client), None)["status"]["state"] == COMPLETED

    switch.write_text("false\n")  # flipped while running: no restart
    refused_task = confirm(client, propose(client), None)
    assert still_paused(refused_task)
    assert "disabled on this agent by its operator" in status_text(refused_task)
    assert len(temporal.confirmations) == 1

    switch.write_text("true\n")
    # The proposal that was refused while changes were off is confirmed once they are on again.
    assert confirm(client, refused_task, None)["status"]["state"] == COMPLETED


def test_the_switch_comes_before_the_approval_check(monkeypatch, temporal, approver):
    client = approving_client(monkeypatch, temporal, approver, AGENT_WRITES_ENABLED="false")
    task = propose(client)

    result = confirm(client, task, good_token(approver, task))

    assert "disabled on this agent by its operator" in status_text(result) and temporal.confirmations == []


def test_a_switch_file_that_cannot_be_trusted_counts_as_off(tmp_path):
    path = tmp_path / "writes-enabled"

    assert WritesSwitch(True, "").state() == (True, "")
    assert WritesSwitch(False, "").state() == (False, "disabled_by_setting")
    assert WritesSwitch(True, str(path)).state() == (False, "switch_file_unreadable")
    for text, expected in [
        ("true", (True, "")),
        (" ON \n", (True, "")),
        ("1", (True, "")),
        ("false", (False, "disabled_by_switch_file")),
        ("off", (False, "disabled_by_switch_file")),
        ("", (False, "switch_file_invalid")),
        ("maybe", (False, "switch_file_invalid")),
    ]:
        path.write_text(text)
        assert WritesSwitch(True, str(path)).state() == expected
    path.write_text("true")
    assert WritesSwitch(False, str(path)).state() == (False, "disabled_by_setting")  # both must allow


# --- audit log, task phase ----------------------------------------------------------------------------


def _task_events(logs: list[dict]) -> list[dict]:
    return [entry for entry in logs if entry["event"] == "a2a_audit" and entry["phase"] == "task"]


def test_a_confirmation_is_audited_with_its_approver_and_digest_and_no_secret(monkeypatch, temporal, approver):
    client = approving_client(
        monkeypatch, temporal, approver, AGENT_AUDIT_LOG="true", AGENT_API_KEY_IDS="true", AGENT_API_KEYS=f"mcp:{API_KEY}"
    )

    with structlog.testing.capture_logs() as logs:
        task = propose(client)
        token = good_token(approver, task)
        confirm(client, task, token)
        refused_task = propose(client)
        bad_token = good_token(KeyPair(), refused_task)
        confirm(client, refused_task, bad_token)
        declined = propose(client)
        client.post(f"/tasks/{declined['id']}:cancel", headers=headers(**{"x-api-key": API_KEY}))

    events = _task_events(logs)
    summary = [(e["a2a_method"], e["outcome"], e.get("confirmation"), e.get("pending_action_id")) for e in events]
    assert summary == [
        ("message/send", "accepted", False, None),
        ("message/send", "accepted", True, "pa1"),
        ("message/send", "accepted", False, None),
        ("message/send", "approval_invalid", True, "pa1"),
        ("message/send", "accepted", False, None),
    ]
    approved, invalid = events[1], events[3]
    assert approved["task_id"] == task["id"] and approved["approver"] == "alice@example.com"
    assert approved["digest"] == digest_of(task)
    assert invalid["reason"] == "bad_signature" and "approver" not in invalid
    assert all(e["caller"] == "mcp" and e["auth_method"] == "api_key" and e["client_ip"] == "203.0.113.9" for e in events)
    # Every HTTP request also got its request-phase event. Declining a paused proposal never reaches the
    # executor (the SDK cancels a task with no run in progress itself), so that event is its record.
    requests = [e for e in logs if e["event"] == "a2a_audit" and e["phase"] == "request"]
    assert len(requests) == 6
    assert (requests[-1]["http_method"], requests[-1]["path"]) == ("POST", f"/tasks/{declined['id']}:cancel")

    everything = logged(logs)
    # The pending action's note, as written and as `logged` escapes it; a shorter needle such as "caf" also matches
    # the hex of a random task id.
    note = PENDING["parameters"]["note"]
    for secret in (API_KEY, LLM_KEY, PROMPT, token, bad_token, token.split(".")[2], note, json.dumps(note)[1:-1]):
        assert secret not in everything


def test_refusals_by_the_switch_and_for_an_unknown_id_are_audited(monkeypatch, temporal, tmp_path):
    switch = tmp_path / "writes-enabled"
    switch.write_text("true")
    client = make_client(monkeypatch, temporal, AGENT_AUDIT_LOG="true", AGENT_WRITES_SWITCH_FILE=str(switch))

    with structlog.testing.capture_logs() as logs:
        send(client, {"confirm_pending_action": {"id": "no-such-id"}}, propose(client))
        switch.write_text("false")
        confirm(client, propose(client), None)

    outcomes = [(e["outcome"], e.get("reason")) for e in _task_events(logs) if e["confirmation"]]
    assert outcomes == [("pending_action_not_found", None), ("writes_disabled", "disabled_by_switch_file")]


def test_without_the_audit_setting_the_executor_logs_no_audit_event(monkeypatch, temporal):
    client = make_client(monkeypatch, temporal)

    with structlog.testing.capture_logs() as logs:
        confirm(client, propose(client), None)

    assert [entry for entry in logs if entry["event"] == "a2a_audit"] == []


# --- a request that is not a valid confirmation does not end the task ---------------------------------


def test_a_wrong_id_leaves_the_task_paused_and_approvable(monkeypatch, temporal):
    client = make_client(monkeypatch, temporal)
    task = propose(client)

    result = confirm(client, task, None, action_id="not-the-id")

    assert result["status"]["state"] == PAUSED and "Could not find a pending action" in status_text(result)
    assert pending_artifact(result)["parts"][0]["data"] == pending_artifact(task)["parts"][0]["data"]
    assert temporal.confirmations == []
    stored = client.get(f"/tasks/{task['id']}", headers=headers(**{"x-api-key": API_KEY})).json()
    assert stored["status"]["state"] == PAUSED and not stored.get("metadata")
    assert confirm(client, task, None)["status"]["state"] == COMPLETED and len(temporal.confirmations) == 1


def test_an_invalid_token_leaves_the_task_paused_and_approvable(monkeypatch, temporal, approver):
    client = approving_client(monkeypatch, temporal, approver)
    task = propose(client)
    stranger = KeyPair()

    for bad in ("not-a-token", stranger.sign(approval_claims(task["id"], "pa1", digest_of(task))), None):
        assert still_paused(confirm(client, task, bad))
    assert temporal.confirmations == []
    done = confirm(client, task, good_token(approver, task))
    assert done["status"]["state"] == COMPLETED and len(temporal.confirmations) == 1


def test_a_confirmation_of_a_task_that_never_paused_still_fails_it(monkeypatch, temporal):
    """With no proposal to keep, there is nothing to leave waiting: the request ends as a failed task, as before."""
    client = make_client(monkeypatch, temporal)

    response = send(client, {"confirm_pending_action": {"id": "pa1"}})

    assert response.json()["task"]["status"]["state"] == FAILED and temporal.started == []


# --- one confirmation, one run ------------------------------------------------------------------------


class _LostMidRun(FakeTemporal):
    """The API process is lost while the confirmed change runs: the workflow was started, its result never collected."""

    async def start_workflow(self, _run, workflow_input, id, task_queue):  # noqa: A002
        handle = await super().start_workflow(_run, workflow_input, id, task_queue)
        if workflow_input.get("confirmed_action"):
            import asyncio

            raise asyncio.CancelledError()
        return handle


def _lose_the_api_mid_run(monkeypatch, tmp_path, approver=None):
    """A task whose confirmed change was started by an API process that is gone, as the next process finds it in the
    task store (nothing reconciled it): (task as the wire shows it, env of the next process)."""
    env = {"TASK_STORE_ROOT": str(tmp_path / "tasks")}
    if approver is not None:
        env["AGENT_APPROVAL_PUBLIC_KEYS"] = approver.public_pem
    lost = _LostMidRun()
    client = make_client(monkeypatch, lost, **env)
    task = propose(client)
    send(client, {"confirm_pending_action": {"id": "pa1", **({"approval_token": good_token(approver, task)} if approver else {})}}, task)
    assert len(lost.confirmations) == 1
    return task, env


@pytest.mark.parametrize("signed", [False, True])
def test_a_second_confirmation_after_a_restart_does_not_run_the_change_again(monkeypatch, tmp_path, approver, signed):
    task, env = _lose_the_api_mid_run(monkeypatch, tmp_path, approver if signed else None)
    temporal = FakeTemporal()
    client = make_client(monkeypatch, temporal, **env)  # the next process: same store, nothing in memory
    stored = client.get(f"/tasks/{task['id']}", headers=headers(**{"x-api-key": API_KEY})).json()
    # The first confirmation is on record as used, with or without signed approvals.
    assert stored["status"]["state"] == "TASK_STATE_WORKING" and "approval_consumed:pa1" in stored["metadata"]

    again = confirm(client, task, good_token(approver, task) if signed else None)

    # Not run again, and not failed either: the first run's result can still be published on this task.
    assert temporal.started == []
    assert again["status"]["state"] == "TASK_STATE_WORKING" and "approval_consumed:pa1" in again["metadata"]
    assert pending_artifact(again)["parts"][0]["data"]["id"] == "pa1"


def test_a_bare_confirmation_is_on_record_before_the_change_starts(monkeypatch, temporal):
    client = make_client(monkeypatch, temporal)
    task = propose(client)

    done = confirm(client, task, None)

    marker = done["metadata"]["approval_consumed:pa1"]
    assert marker["pending_action_id"] == "pa1" and marker["consumed_at"] and "approver" not in marker


@pytest.mark.parametrize("signed", [False, True])
def test_a_stale_confirmation_does_not_cost_the_next_proposal(monkeypatch, approver, signed):
    """The confirmed run ended in another proposal on the same task. A repeat of the first confirmation is not a
    confirmation of the second, and must not end the task the second is waiting on."""
    temporal = FakeTemporal(confirmed_results=[SECOND_PROPOSAL])
    client = approving_client(monkeypatch, temporal, approver) if signed else make_client(monkeypatch, temporal)
    task = propose(client)
    first = good_token(approver, task) if signed else None
    waiting = confirm(client, task, first)
    assert waiting["status"]["state"] == PAUSED and pending_artifact(waiting, "pa2")

    repeated = confirm(client, waiting, first)

    assert repeated["status"]["state"] == PAUSED and len(temporal.confirmations) == 1
    second = good_token(approver, waiting, "pa2") if signed else None
    assert confirm(client, waiting, second, action_id="pa2")["status"]["state"] == COMPLETED


# --- a request the agent cannot read ------------------------------------------------------------------


def test_a_message_without_a_data_part_is_a_client_error(monkeypatch, temporal):
    client = make_client(monkeypatch, temporal)
    task = propose(client)
    message = {"role": "ROLE_USER", "messageId": "m-no-data", "parts": [{"text": "hello"}]}

    fresh = client.post("/message:send", json={"message": message}, headers=headers(**{"x-api-key": API_KEY}))
    on_task = client.post("/message:send", json={"message": {**message, "messageId": "m2", "taskId": task["id"], "contextId": task["contextId"]}},
                          headers=headers(**{"x-api-key": API_KEY}))
    rpc = client.post("/", json={"jsonrpc": "2.0", "id": 1, "method": "SendMessage", "params": {"message": message}}, headers=headers(**{"x-api-key": API_KEY}))

    for response in (fresh, on_task):
        assert response.status_code == 400, response.text
        assert "data part" in response.text
    assert rpc.status_code == 200 and rpc.json()["error"]["code"] == -32602 and "data part" in rpc.json()["error"]["message"]
    # Nothing was started, and the paused task was not touched.
    assert len(temporal.started) == 1
    assert client.get(f"/tasks/{task['id']}", headers=headers(**{"x-api-key": API_KEY})).json()["status"]["state"] == PAUSED



# --- start-up checks of the approval settings -----------------------------------------------------


@pytest.mark.parametrize("skew", ["-1", "301", "86400", "nan"])
def test_approvals_refuse_to_start_with_a_clock_skew_out_of_range_in_api_key_mode(monkeypatch, temporal, approver, skew):
    with pytest.raises(KeyConfigError, match="AGENT_TOKEN_CLOCK_SKEW_SECONDS"):
        approving_client(monkeypatch, temporal, approver, AGENT_TOKEN_CLOCK_SKEW_SECONDS=skew)


@pytest.mark.parametrize("skew", ["0", "300"])
def test_approvals_start_with_a_clock_skew_in_range(monkeypatch, temporal, approver, skew):
    assert approving_client(monkeypatch, temporal, approver, AGENT_TOKEN_CLOCK_SKEW_SECONDS=skew).get("/healthz").status_code == 200


# --- a confirmation recorded as used whose run was never started ---------------------------------


class _LostBeforeStart(FakeTemporal):
    """The API process stops after the confirmation is recorded as used and before its workflow is started."""

    async def start_workflow(self, _run, workflow_input, id, task_queue):  # noqa: A002 - Temporal's own name
        if workflow_input.get("confirmed_action"):
            import asyncio

            raise asyncio.CancelledError()
        return await super().start_workflow(_run, workflow_input, id, task_queue)


class _LatestRun:
    def __init__(self, status, result: dict):
        self._status, self._result = status, result

    async def describe(self):
        return MagicMock(status=self._status)

    async def result(self) -> dict:
        return self._result


class _TemporalWithLatestRun(FakeTemporal):
    """Answers for the latest run of every workflow id with the given status and result."""

    def __init__(self, status, result: dict):
        super().__init__()
        self.latest = _LatestRun(status, result)

    def get_workflow_handle(self, workflow_id):
        return self.latest


THE_PROPOSAL_RUN = {"status": "needs_approval", "message": "please approve", "pending_action": dict(PENDING)}


def _lose_the_api_before_the_run(monkeypatch, tmp_path, approver=None):
    env = {"TASK_STORE_ROOT": str(tmp_path / "tasks")}
    if approver is not None:
        env["AGENT_APPROVAL_PUBLIC_KEYS"] = approver.public_pem
    client = make_client(monkeypatch, _LostBeforeStart(), **env)
    task = propose(client)
    send(client, {"confirm_pending_action": {"id": "pa1", **({"approval_token": good_token(approver, task)} if approver else {})}}, task)
    return task, env


def _stored(client, task: dict) -> dict:
    return client.get(f"/tasks/{task['id']}", headers=headers(**{"x-api-key": API_KEY})).json()


@pytest.mark.parametrize("signed", [False, True])
def test_a_repeat_fails_a_confirmation_whose_run_was_never_started(monkeypatch, tmp_path, approver, signed):
    task, env = _lose_the_api_before_the_run(monkeypatch, tmp_path, approver if signed else None)
    monkeypatch.setattr(executor_module, "_LOST_RUN_AFTER_SECONDS", 0)
    from temporalio.client import WorkflowExecutionStatus

    temporal = _TemporalWithLatestRun(WorkflowExecutionStatus.COMPLETED, THE_PROPOSAL_RUN)
    client = make_client(monkeypatch, temporal, **env)
    assert _stored(client, task)["status"]["state"] == "TASK_STATE_WORKING"

    again = confirm(client, task, good_token(approver, task) if signed else None)

    assert temporal.started == []
    assert again["status"]["state"] == FAILED and status_text(again) == approval_token_module.NOT_STARTED
    assert _stored(client, task)["status"]["state"] == FAILED


@pytest.mark.parametrize("latest", ["running", "the confirmed run", "too recent"])
def test_a_repeat_while_the_confirmed_run_exists_is_still_a_duplicate(monkeypatch, tmp_path, latest):
    from temporalio.client import WorkflowExecutionStatus

    task, env = _lose_the_api_before_the_run(monkeypatch, tmp_path)
    if latest != "too recent":
        monkeypatch.setattr(executor_module, "_LOST_RUN_AFTER_SECONDS", 0)
    status = WorkflowExecutionStatus.RUNNING if latest == "running" else WorkflowExecutionStatus.COMPLETED
    result = THE_PROPOSAL_RUN if latest != "the confirmed run" else {"status": "completed", "message": "applied"}
    client = make_client(monkeypatch, _TemporalWithLatestRun(status, result), **env)

    again = confirm(client, task, None)

    assert again["status"]["state"] == "TASK_STATE_WORKING"


@pytest.mark.asyncio
async def test_the_reconciler_fails_a_confirmation_whose_run_was_never_started(monkeypatch, tmp_path):
    import common.a2a_server.reconciler as reconciler_module
    from common.a2a_server.task_store import build_task_store

    task, env = _lose_the_api_before_the_run(monkeypatch, tmp_path)
    temporal = _TemporalWithLatestRun(None, THE_PROPOSAL_RUN)

    async def client():
        return temporal

    monkeypatch.setattr(reconciler_module, "get_temporal_client", client)
    await reconciler_module.reconcile_unfinished_tasks(build_task_store(env["TASK_STORE_ROOT"]))

    stored = _stored(make_client(monkeypatch, FakeTemporal(), **env), task)
    assert stored["status"]["state"] == FAILED and status_text(stored) == approval_token_module.NOT_STARTED
    assert "approval_consumed:pa1" in stored["metadata"]


@pytest.mark.asyncio
async def test_the_reconciler_publishes_a_confirmed_run_that_did_start(monkeypatch, tmp_path):
    import common.a2a_server.reconciler as reconciler_module
    from common.a2a_server.task_store import build_task_store

    task, env = _lose_the_api_before_the_run(monkeypatch, tmp_path)
    temporal = _TemporalWithLatestRun(None, SECOND_PROPOSAL)  # the confirmed run ran and proposed pa2

    async def client():
        return temporal

    monkeypatch.setattr(reconciler_module, "get_temporal_client", client)
    await reconciler_module.reconcile_unfinished_tasks(build_task_store(env["TASK_STORE_ROOT"]))

    stored = _stored(make_client(monkeypatch, FakeTemporal(), **env), task)
    assert stored["status"]["state"] == PAUSED and pending_artifact(stored, "pa2")
