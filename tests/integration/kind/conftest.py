"""Fixtures of the kind integration tests (a REAL API server; see support.py for which clusters are accepted).

Skipped unless `K8S_KIND_KUBECONFIG` names a kubeconfig of a local kind cluster; a kubeconfig that is not one is
refused (the test errors, nothing is connected to). The client is built from that file and its kind context alone
(`support.build_client`): never the default kubeconfig, never in-cluster credentials.
"""

import os
import sys
import uuid
from pathlib import Path

import pytest
import pytest_asyncio

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from tests.integration.kind import support  # noqa: E402


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "kind: integration test against a local kind cluster; runs only when K8S_KIND_KUBECONFIG names a kubeconfig "
        "whose only contexts are kind-* on this machine",
    )


@pytest.fixture(scope="session")
def kind_cluster():
    """`(Kube, its Configuration, context)` of the local kind cluster: for tests that need the raw configuration too
    (e.g. a second client with a limited ServiceAccount's token)."""
    path = os.environ.get(support.ENV)
    if not path:
        pytest.skip(f"{support.ENV} is not set: no local kind cluster to test against")
    pytest.importorskip("kubernetes")
    try:
        return support.build_client(path)
    except support.KindRefused as exc:
        pytest.fail(f"Refusing to run: {exc}", pytrace=False)


@pytest.fixture(scope="session")
def kind_kube(kind_cluster):
    return kind_cluster[0]


@pytest.fixture
def agent_kube(kind_kube, monkeypatch):
    """The agent's modules talking to the kind cluster, with waits short enough for a test."""
    from k8s_agent.actions import node
    from k8s_agent.tools import kube_read, read, rollout, typed_objects, views, write

    for module in (read, write, kube_read, typed_objects):
        monkeypatch.setattr(module, "get_client", lambda: kind_kube)
    monkeypatch.setattr(rollout, "POLL_SECONDS", 2)
    monkeypatch.setattr(typed_objects, "POLL_SECONDS", 1)
    monkeypatch.setattr(rollout, "STABILITY_SECONDS", 6)
    monkeypatch.setattr(node, "_EVICTION_RETRY_SECONDS", 2)
    # The key the agent fingerprints probe checks and rollback templates with (TEMPORAL_PAYLOAD_ENCRYPTION_KEY).
    monkeypatch.setattr(views, "_digest_key", lambda: b"k" * 32)
    return kind_kube


@pytest_asyncio.fixture
async def namespace(kind_kube):
    """A namespace of the test's own, deleted afterwards with everything in it."""
    name = f"ari-typed-{uuid.uuid4().hex[:6]}"
    await kind_kube.create("Namespace", None, {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": name}}, False)
    try:
        yield name
    finally:
        await kind_kube.delete_clean("Namespace", name, None, False)
