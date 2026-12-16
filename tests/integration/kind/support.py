"""Safe access to a local kind cluster for the integration tests in this directory.

These tests change a real API server, so they run only against a kind cluster created for them. The kubeconfig is
named by `K8S_KIND_KUBECONFIG` and nothing else: the default kubeconfig, `KUBECONFIG` and the in-cluster
configuration are never read. Every context in that file must be named `kind-*` and its API server must be on the
loopback interface; anything else is refused before a request is sent.
"""

import os
from urllib.parse import urlsplit

ENV = "K8S_KIND_KUBECONFIG"
_LOOPBACK = ("127.0.0.1", "localhost", "::1")


class KindRefused(RuntimeError):
    """The kubeconfig is not one of a local kind cluster; nothing was connected to."""


def kind_context(path: str | None) -> str:
    """The `kind-*` context of the kubeconfig at `path`, or `KindRefused` saying why it is not one."""
    from kubernetes import config as k8s_config  # imported here: the `kubernetes` package is optional, and conftest imports this

    if not path or not os.path.isfile(path):
        raise KindRefused(f"{ENV} must name a kubeconfig file ({path!r} is not one)")
    try:
        contexts, active = k8s_config.list_kube_config_contexts(config_file=path)
    except Exception as exc:  # noqa: BLE001 — any unreadable file is a refusal
        raise KindRefused(f"{path} is not a readable kubeconfig: {type(exc).__name__}") from None
    names = [c.get("name") for c in contexts or []]
    if not names:
        raise KindRefused(f"{path} has no contexts")
    others = [n for n in names if not str(n).startswith("kind-")]
    if others:
        raise KindRefused(f"{path} has contexts that are not kind-* ({', '.join(map(str, others))}): only a kubeconfig of kind clusters is accepted")
    return str((active or {}).get("name") or names[0])


def build_client(path: str | None) -> tuple:
    """`(Kube, its Configuration, context)` for the kind cluster at `path`. The configuration is the client's own, so
    no process-wide default is touched."""
    from kubernetes import client as k8s
    from kubernetes import config as k8s_config

    from k8s_agent.tools import client

    context = kind_context(path)
    config = k8s.Configuration()
    k8s_config.load_kube_config(config_file=path, context=context, client_configuration=config)
    host = urlsplit(config.host or "").hostname
    if host not in _LOOPBACK:
        raise KindRefused(f"the API server of {context} is {host!r}, not a loopback address: a kind cluster is local")
    return client.Kube(k8s.ApiClient(config)), config, context
