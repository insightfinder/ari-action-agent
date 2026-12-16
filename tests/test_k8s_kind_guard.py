"""The kind integration tests refuse any kubeconfig that is not a local kind cluster's (tests/integration/kind/support.py).
No cluster is needed: these only read kubeconfig files written here."""

import sys
from pathlib import Path

import pytest

pytest.importorskip("kubernetes")

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from tests.integration.kind import support  # noqa: E402


def _kubeconfig(tmp_path, contexts, server="https://127.0.0.1:6443"):
    entries = "".join(f"- name: {c}\n  context: {{cluster: {c}, user: {c}}}\n" for c in contexts)
    clusters = "".join(f"- name: {c}\n  cluster: {{server: '{server}', insecure-skip-tls-verify: true}}\n" for c in contexts)
    users = "".join(f"- name: {c}\n  user: {{token: not-a-real-token}}\n" for c in contexts)
    path = tmp_path / "kubeconfig"
    path.write_text(f"apiVersion: v1\nkind: Config\ncurrent-context: {contexts[0] if contexts else ''}\ncontexts:\n{entries or '[]'}clusters:\n{clusters or '[]'}users:\n{users or '[]'}")
    return str(path)


def test_a_kubeconfig_of_kind_clusters_on_loopback_is_accepted(tmp_path):
    kube, config, context = support.build_client(_kubeconfig(tmp_path, ["kind-qr", "kind-other"]))
    assert context == "kind-qr" and config.host == "https://127.0.0.1:6443" and kube is not None


@pytest.mark.parametrize("contexts", [["prod"], ["kind-qr", "prod"], ["gke_proj_zone_cluster"], ["kind"], ["my-kind-qr"], []])
def test_any_context_that_is_not_kind_is_refused(tmp_path, contexts):
    with pytest.raises(support.KindRefused):
        support.build_client(_kubeconfig(tmp_path, contexts))


def test_a_kind_named_context_pointing_at_a_remote_server_is_refused(tmp_path):
    with pytest.raises(support.KindRefused, match="loopback"):
        support.build_client(_kubeconfig(tmp_path, ["kind-qr"], server="https://api.prod.example.com:443"))


@pytest.mark.parametrize("path", [None, "", "/nonexistent/kubeconfig"])
def test_a_missing_kubeconfig_is_refused(path):
    with pytest.raises(support.KindRefused):
        support.build_client(path)


def test_an_unreadable_kubeconfig_is_refused(tmp_path):
    bad = tmp_path / "bad"
    bad.write_text("{{{ not yaml")
    with pytest.raises(support.KindRefused):
        support.build_client(str(bad))


def test_the_default_kubeconfig_and_the_environment_are_never_consulted(tmp_path, monkeypatch):
    monkeypatch.setenv("KUBECONFIG", str(tmp_path / "elsewhere"))
    monkeypatch.setenv("HOME", str(tmp_path))
    with pytest.raises(support.KindRefused):
        support.build_client(None)
