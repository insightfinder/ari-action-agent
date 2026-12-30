import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from cve_agent.tools import maven_central  # noqa: E402

PATH = "/maven2/org/apache/kafka/kafka-streams/4.2.2/kafka-streams-4.2.2.pom"


def _answer(monkeypatch, response):
    async def request(client, method, url, *, what, **kwargs):
        assert (method, httpx.URL(url).path) == ("HEAD", PATH)
        return response
    monkeypatch.setattr(maven_central, "request_with_retry", request)


@pytest.mark.asyncio
async def test_release_time(monkeypatch):
    _answer(monkeypatch, httpx.Response(200, headers={"Last-Modified": "Tue, 22 Sep 2026 15:28:45 GMT"}))
    assert await maven_central.release_time("org.apache.kafka:kafka-streams", "4.2.2") == 1790090925.0
    _answer(monkeypatch, httpx.Response(404))
    assert await maven_central.release_time("org.apache.kafka:kafka-streams", "4.2.2") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("response", [httpx.Response(403), httpx.Response(200)])
async def test_an_unusable_answer_raises(monkeypatch, response):
    _answer(monkeypatch, response)
    with pytest.raises(RuntimeError):
        await maven_central.release_time("org.apache.kafka:kafka-streams", "4.2.2")
