"""Read-only GitHub REST calls: a file at a ref, and a branch's pull requests."""

from urllib.parse import quote

import httpx

from common.http_retry import request_with_retry

_API = "https://api.github.com"
_PAGE_SIZE = 100


def _headers(repo_config: dict, accept: str) -> dict:
    return {
        "Authorization": f"Bearer {repo_config['pat']}",
        "Accept": accept,
        "X-GitHub-Api-Version": "2022-11-28",
    }


async def get_file(repo_config: dict, slug: str, path: str, ref: str) -> str | None:
    """The file's text, or None when the file or the ref does not exist."""
    async with httpx.AsyncClient(timeout=30) as client:
        response = await request_with_retry(
            client, "GET", f"{_API}/repos/{slug}/contents/{quote(path)}",
            what=f"GitHub API read {path} of {slug}",
            headers=_headers(repo_config, "application/vnd.github.raw+json"),
            params={"ref": ref},
        )
    if response.status_code == 404:
        return None
    if response.status_code != 200:
        raise RuntimeError(f"GitHub API read {path} of {slug} at {ref} failed ({response.status_code})")
    return response.text


async def list_pulls(repo_config: dict, slug: str, base: str, state: str, pages: int = 1) -> list[dict]:
    """Newest first. Raises on any error: an empty list means "no pull
    request", and mistaking a failed call for that would open a duplicate."""
    found: list[dict] = []
    async with httpx.AsyncClient(timeout=30) as client:
        for page in range(1, pages + 1):
            response = await request_with_retry(
                client, "GET", f"{_API}/repos/{slug}/pulls",
                what=f"GitHub API list pull requests of {slug}",
                headers=_headers(repo_config, "application/vnd.github+json"),
                params={"base": base, "state": state, "sort": "created", "direction": "desc",
                        "per_page": _PAGE_SIZE, "page": page},
            )
            if response.status_code != 200:
                raise RuntimeError(f"GitHub API list pull requests of {slug} failed ({response.status_code})")
            batch = response.json()
            for pull in batch:
                head = pull.get("head") or {}
                found.append({
                    "number": pull["number"],
                    "url": pull["html_url"],
                    "title": pull.get("title") or "",
                    "body": pull.get("body") or "",
                    "merged": bool(pull.get("merged_at")),
                    "head_ref": head.get("ref") or "",
                    "head_sha": head.get("sha") or "",
                    "head_repo": (head.get("repo") or {}).get("full_name") or slug,
                })
            if len(batch) < _PAGE_SIZE:
                break
    return found
