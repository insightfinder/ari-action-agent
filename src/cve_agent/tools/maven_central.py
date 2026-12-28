"""When a release was published on Maven Central."""

from email.utils import parsedate_to_datetime
from urllib.parse import quote

import httpx

from common.http_retry import request_with_retry

_CENTRAL = "https://repo1.maven.org/maven2"


async def release_time(package: str, version: str) -> float | None:
    """Seconds since the epoch, or None when Maven Central has no such release."""
    group, _, artifact = package.partition(":")
    path = "/".join([*group.split("."), artifact, version, f"{artifact}-{version}.pom"])
    async with httpx.AsyncClient(timeout=30) as client:
        response = await request_with_retry(
            client, "HEAD", f"{_CENTRAL}/{quote(path)}", what=f"Maven Central read {package} {version}",
        )
    if response.status_code == 404:
        return None
    published = response.headers.get("Last-Modified")
    if response.status_code != 200 or not published:
        raise RuntimeError(f"Maven Central read {package} {version} failed ({response.status_code})")
    return parsedate_to_datetime(published).timestamp()
