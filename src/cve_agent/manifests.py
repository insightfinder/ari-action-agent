"""Reads which version of a package a dependency manifest pins.

Everything the agent decides on its own — already fixed, covered by an open
pull request, which version the other branches use, whether the edit is right —
rests on these functions, so none of it depends on a model's account."""

import json
import posixpath
import re
import xml.etree.ElementTree as ET

import yaml

from .versions import compare, major, major_minor

KINDS = ("maven", "gomod", "npm", "pip", "dockerfile", "imagejar")
# Kinds whose fix is not "package X pinned at version Y", so nothing can be
# read back from the file.
UNPINNED_KINDS = ("dockerfile", "imagejar")

# Families that span several Maven groups, or whose members do not all carry the
# same version string (jackson-annotations). A family within one group needs no
# entry: triage finds its members by when Maven Central published them.
LOCKSTEP_FAMILIES = {
    "com.fasterxml.jackson": "jackson",
    "tools.jackson": "jackson 3",
    "io.netty": "netty",
    "io.grpc": "grpc",
    "org.eclipse.jetty": "jetty",
    "org.apache.logging.log4j": "log4j",
    "org.apache.tomcat": "tomcat",
}
# Properties of the Spring Boot parent that set a managed version, and the
# groups each one covers. Overriding one is how a pom without an entry for the
# package pins it.
_SPRING_BOOT_PROPERTIES = {
    "jackson-2-bom.version": "com.fasterxml.jackson",
    "jackson-bom.version": "tools.jackson",
    "netty.version": "io.netty",
    "jetty.version": "org.eclipse.jetty",
    "tomcat.version": "org.apache.tomcat.embed",
    "kafka.version": "org.apache.kafka",
    "log4j2.version": "org.apache.logging.log4j",
    "logback.version": "ch.qos.logback",
    "hibernate-validator.version": "org.hibernate.validator",
    "snakeyaml.version": "org.yaml",
}


def kind_for(path: str) -> str:
    base = posixpath.basename(path)
    if base == "pom.xml":
        return "maven"
    if base in ("go.mod", "go.sum"):
        return "gomod"
    if base in ("package.json", "pnpm-lock.yaml", "package-lock.json", "pnpm-workspace.yaml"):
        return "npm"
    if base.startswith("Dockerfile"):
        return "dockerfile"
    return "pip"


def normalize(path: str, kind: str) -> str:
    """The hand-written manifest behind a lock file a scanner may name."""
    primary = {"gomod": "go.mod", "npm": "package.json"}.get(kind)
    if primary and posixpath.basename(path) != primary:
        return posixpath.join(posixpath.dirname(path), primary)
    return path


def files_to_read(manifest: str, kind: str) -> list[str]:
    if kind == "npm":
        return [manifest, posixpath.join(posixpath.dirname(manifest), "pnpm-workspace.yaml")]
    return [manifest]


def allowed_files(manifest: str, kind: str) -> set[str]:
    folder = posixpath.dirname(manifest)
    names = {
        "gomod": ("go.mod", "go.sum"),
        "npm": ("package.json", "pnpm-workspace.yaml", "pnpm-lock.yaml", "package-lock.json"),
    }.get(kind, ())
    return {manifest, *(posixpath.join(folder, name) for name in names)}


def family_of(package: str) -> str | None:
    group = package.split(":", 1)[0]
    for prefix in LOCKSTEP_FAMILIES:
        if group == prefix or group.startswith(prefix + "."):
            return prefix
    return None


def label_for(package: str, kind: str) -> str:
    if kind == "maven":
        family = family_of(package)
        return LOCKSTEP_FAMILIES[family] if family else package.split(":")[-1]
    return package


def pinned_versions(texts: dict[str, str], kind: str, package: str) -> list[str]:
    """Every version the manifest pins `package` at; [] when it pins none
    (for example a purely transitive dependency)."""
    reader = {"maven": _maven_pins, "gomod": _go_pins, "npm": _npm_pins, "pip": _pip_pins}.get(kind)
    return reader(texts, package) if reader else []


def _left_behind(before: dict[str, str], package: str, current: str, target: str):
    """Whether a version is one the package is moving away from: the same
    release or, when it moves to a new major version, anywhere on the old
    major. `current` stands in when the manifest did not pin the package."""
    old = set(pinned_versions(before, "maven", package)) or ({current} if current else set())
    old |= {major_minor(version) for version in old}
    old_majors = {major(version) for version in old} - {major(target)}
    return lambda version: compare(version, target) < 0 and (version in old or major(version) in old_majors)


def family_candidates(before: dict[str, str], kind: str, package: str, current: str, target: str) -> list[str]:
    """Packages of the same Maven group that would be left behind if they
    belong to the package's family. Sharing a group does not prove that
    (commons-text and commons-csv do), so the caller has to check each one."""
    if kind != "maven" or family_of(package):
        return []
    group = package.split(":", 1)[0]
    left_behind = _left_behind(before, package, current, target)
    return sorted({
        name for name, version in _maven_entries(before)
        if name != package and name.split(":", 1)[0] == group and version and left_behind(version)
    })


def family_stragglers(
    before: dict[str, str], after: dict[str, str], kind: str, package: str, target: str,
    current: str = "", members: list[str] | tuple = (),
) -> list[str]:
    """Family members the change leaves behind. The family is a listed one or
    `members`, the candidates found to be released together with the package.
    Members that already versioned separately (netty-tcnative) are not
    reported, because they never shared a release with it."""
    if kind != "maven":
        return []
    family, group = family_of(package), package.split(":", 1)[0]
    left_behind = _left_behind(before, package, current, target)
    left = [
        f"property {name} {version}" for name, managed, version in _spring_boot_overrides(after)
        if (family_of(managed) == family if family else managed == group) and left_behind(version)
    ]
    for name, version in _maven_entries(after):
        if not version or not (family_of(name) == family if family else name in members):
            continue
        if name.endswith(":jackson-annotations") and version == major_minor(target):
            continue
        if left_behind(version):
            left.append(f"{name} {version}")
    return left


def _declared(texts: dict[str, str], kind: str) -> dict[str, list[str]]:
    """Everything the manifest itself sets a version for, by name."""
    found: dict[str, list[str]] = {}
    if kind == "maven":
        for name, version in _maven_entries(texts):
            found.setdefault(name, []).append(version)
        for prop, managed, version in _spring_boot_overrides(texts):
            found.setdefault(f"{managed}:{prop}", []).append(version)
    elif kind == "pip":
        for text in texts.values():
            for raw in text.splitlines():
                line = raw.split("#", 1)[0].strip()
                match = re.match(r"([A-Za-z0-9][\w.-]*)(.*)$", line)
                if match:
                    found.setdefault(_canonical(match.group(1)), []).append(re.sub(r"\s+", "", match.group(2)))
    elif kind == "npm":
        for path, text in texts.items():
            if path.endswith("package.json"):
                data = json.loads(text)
                blocks = [data.get(section) or {} for section in ("dependencies", "devDependencies", "optionalDependencies")]
                blocks += [data.get("overrides") or {}, (data.get("pnpm") or {}).get("overrides") or {}]
            else:
                blocks = [(yaml.safe_load(text) or {}).get("overrides") or {}]
            for block in blocks:
                for key, spec in block.items():
                    name = re.sub(r"(?<=.)@.*$", "", str(key).rsplit(">", 1)[-1] if "@" not in str(key) else str(key))
                    found.setdefault(name, []).append(json.dumps(spec, sort_keys=True))
    return {name: sorted(versions) for name, versions in found.items()}


def changed_elsewhere(before: dict[str, str], after: dict[str, str], kind: str, packages: list[dict]) -> list[str]:
    """Dependencies the edit added, removed or moved although they are neither
    in `packages` nor released together with one of them. Go is left out:
    `go mod tidy` raises other modules when the new version needs it."""
    old, new = _declared(before, kind), _declared(after, kind)

    def belongs(name: str) -> bool:
        for item in packages:
            package = item["package"]
            if name in (package, _canonical(package) if kind == "pip" else package) or name in item["family"]:
                return True
            if kind != "maven":
                continue
            if family_of(package) and family_of(name) == family_of(package):
                return True
            # The project's own BOM or property, newly set to the fixed release.
            if name.split(":")[0] == package.split(":")[0] and name not in old and set(new[name]) == {item["target_version"]}:
                return True
        return False

    return sorted(name for name in old.keys() | new.keys() if old.get(name) != new.get(name) and not belongs(name))


def excerpt(texts: dict[str, str], package: str, context: int = 9, limit: int = 140) -> str:
    """The lines around every mention of the package or its family, used to
    show the model how a lower branch wrote the same fix."""
    needles = {package.split(":")[-1].lower()}
    family = family_of(package)
    if family:
        needles.add(family)
    lines_out: list[str] = []
    for path, text in texts.items():
        lines = text.splitlines()
        keep: set[int] = set()
        for number, line in enumerate(lines):
            if any(needle in line.lower() for needle in needles):
                keep.update(range(max(0, number - context), min(len(lines), number + context + 1)))
        previous = None
        for number in sorted(keep):
            if previous is None or number != previous + 1:
                lines_out.append(f"--- {path} line {number + 1}")
            lines_out.append(lines[number])
            previous = number
    return "\n".join(lines_out[:limit])


def _local(tag) -> str:
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def _maven_dependencies(element):
    for child in element:
        name = _local(child.tag)
        if name in ("build", "reporting", "exclusions"):
            continue
        if name == "dependency":
            entry = {_local(field.tag): (field.text or "").strip() for field in child}
            entry["excluded"] = [
                ":".join(next(((part.text or "").strip() for part in item if _local(part.tag) == wanted), "")
                         for wanted in ("groupId", "artifactId"))
                for field in child if _local(field.tag) == "exclusions" for item in field if _local(item.tag) == "exclusion"
            ]
            yield entry
        else:
            yield from _maven_dependencies(child)


def _maven_parse(texts: dict[str, str]) -> list[dict]:
    found = []
    for text in texts.values():
        root = ET.fromstring(text)
        properties = {}
        for element in root.iter():
            if _local(element.tag) == "properties":
                for prop in element:
                    properties.setdefault(_local(prop.tag), (prop.text or "").strip())
        for dependency in _maven_dependencies(root):
            version = dependency.get("version", "")
            for _ in range(5):
                resolved = re.sub(r"\$\{([^}]+)\}", lambda m: properties.get(m.group(1), m.group(0)), version)
                if resolved == version:
                    break
                version = resolved
            found.append({
                "name": f"{dependency.get('groupId', '')}:{dependency.get('artifactId', '')}",
                "version": "" if "${" in version else version,
                "bom": dependency.get("scope") == "import",
                "excluded": dependency["excluded"],
            })
    return found


def carriers(texts: dict[str, str], package: str) -> dict[str, str]:
    """Declared packages of the same Maven group, with their versions, that may
    bring `package` along. A listed family is left out: its version comes from
    a BOM or a property."""
    if family_of(package):
        return {}
    group = package.split(":", 1)[0]
    return {
        entry["name"]: entry["version"] for entry in _maven_parse(texts)
        if entry["name"].startswith(f"{group}:") and entry["name"] != package and entry["version"] and not entry["bom"]
        and not {package, f"{group}:*", "*:*"} & set(entry["excluded"])
    }


def excluded_from(texts: dict[str, str], package: str) -> list[str]:
    """Declared packages that exclude `package`."""
    return sorted(entry["name"] for entry in _maven_parse(texts) if package in entry["excluded"])


def maven_parent(texts: dict[str, str]) -> tuple[str, str] | None:
    for text in texts.values():
        for child in ET.fromstring(text):
            if _local(child.tag) == "parent":
                fields = {_local(field.tag): (field.text or "").strip() for field in child}
                if fields.get("version") and "${" not in fields["version"]:
                    return f"{fields.get('groupId')}:{fields.get('artifactId')}", fields["version"]
    return None


def _maven_entries(texts: dict[str, str]) -> list[tuple[str, str]]:
    return [(entry["name"], entry["version"]) for entry in _maven_parse(texts)]


def _maven_pins(texts: dict[str, str], package: str) -> list[str]:
    entries = _maven_parse(texts)
    explicit = [e["version"] for e in entries if e["name"] == package and not e["bom"] and e["version"]]
    if explicit:
        return explicit
    group = package.split(":", 1)[0]
    family = family_of(package)
    imported = [
        e["version"] for e in entries
        if e["bom"] and e["version"]
        and (e["name"].split(":", 1)[0] == group or (family and family_of(e["name"]) == family))
    ]
    if imported:
        return imported
    return [
        version for _, managed, version in _spring_boot_overrides(texts)
        if group == managed or group.startswith(managed + ".")
    ]


def _spring_boot_overrides(texts: dict[str, str]) -> list[tuple[str, str, str]]:
    """(property, group it covers, version) for each managed version a pom
    whose parent is Spring Boot overrides."""
    found = []
    for text in texts.values():
        root = ET.fromstring(text)
        sections = {_local(child.tag): child for child in root}
        parent = {_local(field.tag): (field.text or "").strip() for field in sections.get("parent", ())}
        if parent.get("groupId") != "org.springframework.boot":
            continue
        for prop in sections.get("properties", ()):
            name, version = _local(prop.tag), (prop.text or "").strip()
            group = _SPRING_BOOT_PROPERTIES.get(name)
            # Before Spring Boot 4 there was one Jackson, and this was its property.
            if name == "jackson-bom.version" and re.match(r"[123]\.", parent.get("version", "")):
                group = "com.fasterxml.jackson"
            if group and version and "${" not in version:
                found.append((name, group, version))
    return found


def _go_pins(texts: dict[str, str], package: str) -> list[str]:
    name = re.escape(package)
    replaced, required = [], []
    for text in texts.values():
        for raw in text.splitlines():
            line = raw.split("//", 1)[0].strip()
            match = re.match(rf"(?:replace\s+)?{name}(?:\s+v\S+)?\s*=>\s*\S+\s+(v\S+)$", line)
            if match:
                replaced.append(match.group(1))
                continue
            match = re.match(rf"(?:require\s+)?{name}\s+(v\S+)$", line)
            if match:
                required.append(match.group(1))
    return replaced or required


def _npm_pins(texts: dict[str, str], package: str) -> list[str]:
    specs: list[str] = []
    overrides: list[dict] = []
    for path, text in texts.items():
        if path.endswith("package.json"):
            data = json.loads(text)
            for section in ("dependencies", "devDependencies", "optionalDependencies"):
                spec = (data.get(section) or {}).get(package)
                if spec:
                    specs.append(spec)
            overrides += [data.get("overrides") or {}, (data.get("pnpm") or {}).get("overrides") or {}]
        else:
            overrides.append((yaml.safe_load(text) or {}).get("overrides") or {})
    for block in overrides:
        for key, spec in block.items():
            target = str(key).rsplit(">", 1)[-1] if ">" in str(key) and "@" not in str(key) else str(key)
            if target == package or target.startswith(package + "@"):
                specs.append(spec)
    versions = []
    for spec in specs:
        match = re.fullmatch(r"\s*(?:[\^~=]|>=)?\s*v?(\d[\w.+-]*)\s*", str(spec))
        if match:
            versions.append(match.group(1))
    return versions


def _canonical(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _pip_pins(texts: dict[str, str], package: str) -> list[str]:
    versions = []
    for text in texts.values():
        for raw in text.splitlines():
            line = raw.split("#", 1)[0].split(";", 1)[0].strip()
            match = re.match(r"([A-Za-z0-9][\w.-]*)\s*(?:\[[^\]]*\])?\s*(.*)$", line)
            if not match or _canonical(match.group(1)) != _canonical(package):
                continue
            pin = re.search(r"(?:===?|>=|~=)\s*([\w.+!-]+)", match.group(2))
            if pin:
                versions.append(pin.group(1))
    return versions
