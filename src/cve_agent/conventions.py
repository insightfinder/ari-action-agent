"""How each ecosystem's security fixes are written. These rules used to travel
in the scan pipeline's prompt, where they were cut at 8,000 characters or
summarized away by a planner. They live here so every fix gets all of them."""

_COMMENT = (
    "Add a comment immediately above the change naming the CVE or GHSA ids it fixes, where the vulnerable "
    "version came from, and why this version was chosen. Name only ids listed in this request, each with the package it is listed for."
)

CONVENTIONS = {
    "maven": (
        "1. If the package is already declared, change its version in place (the property, when the version is one). "
        "If a property overrides the version a parent pom manages (such as jackson-bom.version under Spring Boot), "
        "raise that property instead of adding a dependency.\n"
        "2. If it only arrives transitively, add an <exclusion> on the dependency that drags it in and an explicit "
        "top-level <dependency> pinned to the target version.\n"
        "3. Keep an artifact family on one release. When the package belongs to a family that ships a BOM or has "
        "other members pinned in this file (jackson, netty, jetty, grpc, log4j, tomcat), move the BOM import "
        "and every member's explicit <version> to the same release, even when only one member is listed. The same "
        "goes for every package listed above as released together.\n"
        "4. jackson-annotations is versioned without a patch number: 2.23 goes with 2.23.1.\n"
        f"5. {_COMMENT} When a comment already explains that pin, extend it instead of adding a second one."
    ),
    "gomod": (
        "1. If the module is a direct requirement, raise its version in the require block.\n"
        "2. If it is indirect, raise or add an explicit require entry at the target version.\n"
        "3. If the module is replaced, update the replace target instead.\n"
        f"4. {_COMMENT}\n"
        "Do not edit go.sum: `go mod tidy` runs after your edit."
    ),
    "npm": (
        "1. If the package is under dependencies or devDependencies, raise its version in place and keep the range "
        "prefix, so a caret entry stays a caret entry.\n"
        "2. If it only arrives transitively, pin it where this project keeps its overrides: the overrides key of "
        "pnpm-workspace.yaml for a pnpm project (pnpm 10 ignores a pnpm field in package.json), otherwise the "
        "overrides key of package.json.\n"
        "3. Keep the existing key order.\n"
        "Do not edit the lock file: it is regenerated after your edit."
    ),
    "pip": (
        "1. If the package is listed, raise its version in place and keep its operator: == stays ==, >= stays >=. "
        "If it is listed with no version, add a >= bound.\n"
        "2. If it only arrives indirectly, add a top-level entry using the operator this file uses for its "
        "security pins.\n"
        "3. Keep the file's order and formatting.\n"
        f"4. {_COMMENT}"
    ),
    "dockerfile": (
        "These are operating system packages of the image.\n"
        "1. Add an upgrade line right after the FROM line that introduces them, with the package manager that base "
        "image has: `apt-get update && apt-get upgrade -y` on Debian or Ubuntu, `apk upgrade --no-cache` on Alpine "
        "or Wolfi.\n"
        "2. If that stage already upgrades its packages, change nothing: the image only needs a rebuild.\n"
        "3. Never pin a single OS package to a version.\n"
        f"4. {_COMMENT}"
    ),
    "imagejar": (
        "These jars are installed by the Dockerfile, not by the application build.\n"
        "1. Raise the ENV or ARG that pins the component (JETTY_VERSION covers every jetty artifact).\n"
        "2. If the component is downloaded without a pinned version, change nothing: the image only needs a rebuild.\n"
        "3. Never add a <dependency> to a pom.xml for them.\n"
        f"4. {_COMMENT}"
    ),
}

BUILD_CHECKS = {
    "maven": "compile the main and test classes without running tests (for example `mvn -q -B test-compile`)",
    "gomod": "run `go build ./...` and `go vet ./...`",
    "npm": "install from the lock file and run the project's type check or build script",
    "pip": "check that the requirements resolve together (for example `python3 -m pip install --dry-run -r <file>`)",
}
