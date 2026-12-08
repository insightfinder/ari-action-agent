import re

from common.capabilities_base import StepContext
from common.redaction import redact_secrets

_VERDICT = re.compile(r"RESULT\s*:\s*\**\s*(PASS|FAIL)\b", re.IGNORECASE)

# How many changed paths are spelled out in the instruction. A change that
# touches more than this is unusual for this agent; the rest are summarised
# by count and stay visible to `git diff --name-only`.
_MAX_LISTED_FILES = 30
MAX_TEST_CLASSES = 10
MAX_BUILD_COMMANDS = 3


def _changed_files_block(changed_files: list[str]) -> str:
    if not changed_files:
        return "Find the changed files with `git status` and `git diff --name-only`.\n\n"
    listed = changed_files[:_MAX_LISTED_FILES]
    lines = "".join(f"- {path}\n" for path in listed)
    more = len(changed_files) - len(listed)
    if more > 0:
        lines += f"- ... and {more} more (see `git diff --name-only`)\n"
    return f"The files changed for this request are:\n{lines}\n"


def default_instruction(changed_files: list[str]) -> str:
    """The scoped verification asked of `ari-verify` when the planner gave no
    instruction of its own.

    Scoped rather than the whole suite: on InfrastructureCore the full
    build and test run took longer than the step's deadline in 10 of 26
    runs (stg, 2026-12-01 to 12-08), so those changes reached the reviewer
    with nothing verified at all. Building the whole project still catches
    every caller broken by a changed signature, and the target
    repository's own pull request CI runs the full suite."""
    return (
        "Verify the change that was just made in this repository.\n\n"
        + _changed_files_block(changed_files)
        + "Do not run the project's whole test suite. The repository's own CI runs it "
        "on the pull request, and on a large project it takes longer than this step "
        "is allowed. Instead:\n"
        "1. Build the whole project, test sources included, so that every caller of "
        "the changed code is compiled too (discover the build tool from the repo — "
        "pom.xml, build.gradle, go.mod, package.json, pyproject.toml, Makefile, etc.). "
        "For Maven: `mvn -o -q test-compile`; use offline mode first and drop `-o` "
        "only if an artifact is missing from the local cache. For Go: "
        "`go build ./... && go vet ./...`. For npm: the project's build or typecheck "
        "script.\n"
        "2. Find the tests that cover the changed files: the test classes or test "
        "files named after them, plus the tests of the classes that directly use "
        "them (search the test sources for the changed class or module names). "
        f"Run only those, at most {MAX_TEST_CLASSES} test classes, in a single command. "
        "For Maven: `mvn -o -q test -Dtest=FooTest,BarTest "
        "-Dsurefire.failIfNoSpecifiedTests=false`. For Go: `go test` on the changed "
        "packages. For other tools: the equivalent way to run named tests only.\n"
        "3. If no such tests exist, the build in step 1 is the verification.\n\n"
        f"Run at most {MAX_BUILD_COMMANDS} build or test commands in total, not "
        "counting a dependency install. "
        "If the build fails because of an unresolvable dependency, check whether a "
        "matching artifact is vendored in the repo itself (e.g. a .jar in the repo "
        "root or a lib/ directory whose name/version matches the missing "
        "dependency) — this is a common pattern for internal packages that were "
        "never published to a public registry, only ever installed by hand into a "
        "developer's local package cache. If you find one, install it into the "
        "local cache yourself (e.g. `mvn install:install-file` for Maven, the "
        "npm/pip equivalent otherwise) and retry the build before concluding "
        "failure.\n\n"
        "End your response with a line reading exactly 'RESULT: PASS' if the build "
        "and the tests you ran succeeded, or 'RESULT: FAIL' otherwise, followed by "
        "the failure output. Name the commands you ran."
    )


async def run(ctx: StepContext) -> dict:
    if ctx.config.get("options", {}).get("skip_tests"):
        return {"status": "skipped"}

    # Fails fast and clearly if the planner's step list omitted clone_repo
    # — see StepContext.require_cloned_repo's own docstring.
    ctx.require_cloned_repo()

    opencode = ctx.tool("opencode")
    changed_files = ctx.results.get("generate_change", {}).get("changed_files") or []
    instruction = ctx.params.get("instruction") or default_instruction(changed_files)
    result = await opencode(ctx, instruction)
    # The build output this quotes as its failure goes into Temporal's
    # history, the `respond` prompt and the pull request body; a test run can
    # print a credentialed remote URL or a key.
    text = redact_secrets(result["text"])
    verdicts = _VERDICT.findall(text)
    if not verdicts:
        return {"status": "inconclusive", "failure": text, "trace": result["trace"]}
    if verdicts[-1].upper() == "PASS":
        return {"status": "passed", "trace": result["trace"]}
    return {"status": "failed", "failure": text, "trace": result["trace"]}
