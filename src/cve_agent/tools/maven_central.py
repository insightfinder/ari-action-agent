"""What Maven Central says about a release: when it was published and which
versions it brings along."""

import re
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime
from urllib.parse import quote

import httpx

from common.capabilities_base import StepRefused
from common.http_retry import request_with_retry

_CENTRAL = "https://repo1.maven.org/maven2"
# Far more poms than one project publishes in a release; only a stop.
_MAX_POMS = 60
# A released pom never changes, so it is read once per worker.
_KEPT_POMS = 500
_kept: dict = {}


async def _request(client: httpx.AsyncClient, method: str, package: str, version: str) -> httpx.Response:
    group, _, artifact = package.partition(":")
    path = "/".join([*group.split("."), artifact, version, f"{artifact}-{version}.pom"])
    response = await request_with_retry(
        client, method, f"{_CENTRAL}/{quote(path)}", what=f"Maven Central read {package} {version}",
    )
    # A client that is blocked for a day gets this instead of a 429. Taken for
    # "no such release", it would silently drop packages from the fix.
    if response.status_code == 404 and response.headers.get("Retry-After"):
        raise StepRefused(f"Maven Central refuses requests from this address for another "
                          f"{response.headers['Retry-After']} s; send the request again after that")
    return response


async def release_time(package: str, version: str) -> float | None:
    """Seconds since the epoch, or None when Maven Central has no such release."""
    async with httpx.AsyncClient(timeout=30) as client:
        response = await _request(client, "HEAD", package, version)
    if response.status_code == 404:
        return None
    published = response.headers.get("Last-Modified")
    if response.status_code != 200 or not published:
        raise RuntimeError(f"Maven Central read {package} {version} failed ({response.status_code})")
    return parsedate_to_datetime(published).timestamp()


def _fields(element) -> dict[str, str]:
    return {child.tag.rsplit("}", 1)[-1]: (child.text or "").strip() for child in element if isinstance(child.tag, str)}


def _section(root, *names: str) -> list:
    """The children of a nested element, [] when any level is missing."""
    for name in names:
        root = next((c for c in root if isinstance(c.tag, str) and c.tag.rsplit("}", 1)[-1] == name), ())
    return list(root)


class _Poms:
    """The poms one question needs, each fetched once."""

    def __init__(self, client: httpx.AsyncClient):
        self._client = client
        self._read: dict = {}

    async def _pom(self, package: str, version: str):
        key = (package, version)
        if key in _kept:
            return _kept[key]
        if key not in self._read:
            if len(self._read) >= _MAX_POMS:
                raise RuntimeError(f"Maven Central: more than {_MAX_POMS} poms to read for {package} {version}")
            response = await _request(self._client, "GET", package, version)
            if response.status_code not in (200, 404):
                raise RuntimeError(f"Maven Central read {package} {version} failed ({response.status_code})")
            self._read[key] = ET.fromstring(response.content) if response.status_code == 200 else None
            if self._read[key] is not None:
                while len(_kept) >= _KEPT_POMS:
                    _kept.pop(next(iter(_kept)))
                _kept[key] = self._read[key]
        return self._read[key]

    async def _lineage(self, package: str, version: str) -> tuple[list, dict[str, str]]:
        """A pom followed by its ancestors, and the properties they set."""
        poms, properties = [], {"project.version": version, "project.groupId": package.split(":")[0]}
        while (pom := await self._pom(package, version)) is not None:
            poms.append(pom)
            for name, value in _fields(_section(pom, "properties")).items():
                properties.setdefault(name, value)
            parent = _fields(_section(pom, "parent"))
            if not parent.get("version") or "${" in parent["version"]:
                break
            properties.setdefault("project.parent.version", parent["version"])
            package, version = f"{parent.get('groupId')}:{parent.get('artifactId')}", parent["version"]
        return poms, properties

    @staticmethod
    def _entries(poms: list, properties: dict[str, str], *section: str) -> list[dict[str, str]]:
        def resolve(value: str) -> str:
            for _ in range(5):
                value = re.sub(r"\$\{([^}]+)\}", lambda m: properties.get(m.group(1), m.group(0)), value)
            return value

        found = [{name: resolve(value) for name, value in _fields(entry).items()}
                 for pom in poms for entry in _section(pom, *section)]
        return [{**entry, "name": f"{entry.get('groupId')}:{entry.get('artifactId')}"} for entry in found]

    async def brought(self, carrier: str, version: str, package: str) -> str | None:
        group, queue, seen = package.split(":")[0], [(carrier, version)], set()
        while queue:
            node = queue.pop(0)
            if node in seen:
                continue
            seen.add(node)
            poms, properties = await self._lineage(*node)
            managed = self._entries(poms, properties, "dependencyManagement", "dependencies")
            for entry in self._entries(poms, properties, "dependencies"):
                if (entry.get("scope") or "compile") not in ("compile", "runtime") or entry.get("optional") == "true":
                    continue
                wanted = entry.get("version") or next(
                    (other.get("version") for other in managed if other["name"] == entry["name"]), None)
                if not wanted or not entry["name"].startswith(f"{group}:"):
                    continue
                if entry["name"] == package:
                    return wanted
                queue.append((entry["name"], wanted))
        return None

    async def manages(self, bom: str, version: str, package: str) -> bool:
        poms, properties = await self._lineage(bom, version)
        group = package.split(":")[0]
        for entry in self._entries(poms, properties, "dependencyManagement", "dependencies"):
            if entry["name"] == package:
                return True
            # Only a BOM of the package's own project can name it.
            if entry.get("scope") == "import" and entry.get("version") and (
                    f"{group}.".startswith(f"{entry.get('groupId')}.")):
                if await self.manages(entry["name"], entry["version"], package):
                    return True
        return False


async def brought_version(carrier: str, version: str, package: str) -> str | None:
    """The version of `package` that depending on `carrier` at `version` brings
    along, looking only through packages of the same Maven group. None when it
    brings none that way."""
    async with httpx.AsyncClient(timeout=30) as client:
        return await _Poms(client).brought(carrier, version, package)


async def parent_manages(parent: str, version: str, package: str) -> bool:
    """Whether a parent pom sets the version of `package`. If it does, that
    version wins over the one any dependency brings."""
    async with httpx.AsyncClient(timeout=30) as client:
        return await _Poms(client).manages(parent, version, package)
