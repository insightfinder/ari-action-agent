"""The API image's uvicorn flags (found by the full-stack suite, tests/integration/fullstack/test_lockout.py)."""

from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


def test_the_api_image_starts_uvicorn_without_proxy_headers():
    """uvicorn's default trusts X-Forwarded-For from 127.0.0.1: a loopback peer (kubectl port-forward, a sidecar
    proxy) would rotate its address past the failed-authentication lockout and into the audit log's client_ip.
    The client address is left to AGENT_TRUSTED_PROXY_CIDRS alone."""
    cmd = next(line for line in (REPO / "Dockerfile.api").read_text().splitlines() if line.startswith("CMD"))
    assert "--no-proxy-headers" in cmd


def test_the_e2e_manifest_starts_uvicorn_without_proxy_headers():
    lines = [line for line in (REPO / "deploy" / "k8s-agent-e2e" / "agent.yaml").read_text().splitlines() if '"uvicorn"' in line]
    assert lines and all("--no-proxy-headers" in line for line in lines)
