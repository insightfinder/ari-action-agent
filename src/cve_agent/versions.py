"""Version ordering across the ecosystems a CVE finding can come from.

Follows Maven's rules (alpha < beta < rc < release < sp < anything else),
which also order plain npm, Go and Python versions correctly."""

import re

_TOKEN = re.compile(r"\d+|[a-z]+")
_PRERELEASE = {
    "dev": 0, "snapshot": 0, "pre": 0, "preview": 0,
    "alpha": 1, "a": 1, "beta": 2, "b": 2, "milestone": 3, "m": 3, "rc": 4, "cr": 4, "c": 4,
}
_RELEASE = (5, 0, "")


def _token(raw: str) -> tuple[int, int, str]:
    if raw.isdigit():
        return (8, int(raw), "") if int(raw) else _RELEASE
    if raw in _PRERELEASE:
        return (_PRERELEASE[raw], 0, "")
    if raw in ("final", "ga", "release"):
        return _RELEASE
    if raw in ("sp", "post"):
        return (6, 0, "")
    return (7, 0, raw)


def _key(version: str) -> list[tuple[int, int, str]]:
    text = str(version).strip().lower().split("+", 1)[0]
    text = re.sub(r"^v(?=\d)", "", text)
    return [_token(raw) for raw in _TOKEN.findall(text)]


def compare(left: str, right: str) -> int:
    a, b = _key(left), _key(right)
    size = max(len(a), len(b))
    a += [_RELEASE] * (size - len(a))
    b += [_RELEASE] * (size - len(b))
    return (a > b) - (a < b)


def major_minor(version: str) -> str:
    numbers = re.findall(r"\d+", str(version))
    return ".".join(numbers[:2])


def major(version: str) -> str:
    return major_minor(version).split(".")[0]


def split_fixed(fixed: str) -> list[str]:
    """Scanners list one fixed release per maintained line: "2.21.6, 2.23.1"."""
    return [part.strip() for part in str(fixed or "").split(",") if part.strip()]


def remediates(version: str, fixed: str) -> bool:
    """Whether `version` carries the fix. With several maintained lines, being
    above the lowest fixed release is not enough: 2.22.0 is above 2.21.6 and
    still vulnerable when its own line was never patched."""
    releases = split_fixed(fixed)
    if not releases:
        return False
    same_line = [r for r in releases if major_minor(r) == major_minor(version)]
    if same_line:
        return any(compare(version, r) >= 0 for r in same_line)
    return all(compare(version, r) >= 0 for r in releases)


def highest(versions: list[str]) -> str:
    best = versions[0]
    for version in versions[1:]:
        if compare(version, best) > 0:
            best = version
    return best


def choose_fixed(current: str, fixed: str) -> str:
    """The least disruptive fixed release: same line, then same major, then any."""
    releases = split_fixed(fixed)
    newer = [r for r in releases if not current or compare(r, current) > 0] or releases
    for same in (
        [r for r in newer if major_minor(r) == major_minor(current)],
        [r for r in newer if major(r) == major(current)],
        newer,
    ):
        if same:
            lowest = same[0]
            for release in same[1:]:
                if compare(release, lowest) < 0:
                    lowest = release
            return lowest
    return ""
