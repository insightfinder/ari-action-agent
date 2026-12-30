"""This agent kind's own descriptive metadata — see common/agent_meta.py."""

from a2a.types import AgentSkill

from common.agent_meta import AgentMeta
from common.models.plan import Plan, Step

from .groups import related_groups
from .request import parse_request

_STEPS = ("triage", "clone_repo", "generate_change", "verify", "publish_pr")


def _fixed_plan(config: dict) -> Plan:
    steps = _STEPS
    if len(related_groups(parse_request(config))) > 1:
        steps += ("next_group", "conclude")
    return Plan(steps=[Step(capability=name) for name in steps], rationale="fixed CVE remediation plan")


META = AgentMeta(
    description=(
        "Fixes known vulnerabilities in a repository's dependencies: takes a scanner's findings for one branch, "
        "skips what is already fixed or covered by an open pull request, uses the version the other branches "
        "already have, and opens one pull request for each group of related packages."
    ),
    skill=AgentSkill(
        id="cve_remediation",
        name="CVE Remediation",
        description=(
            "Upgrade vulnerable dependencies (Maven, Go, npm, pip, Dockerfile) on one branch of a GitHub repository "
            "and open a pull request for each group of related packages. The findings travel as structured data in the request's `cve` block."
        ),
        tags=["cve", "security", "dependencies", "pull-request"],
        examples=["Remediate the CVE findings in this request"],
    ),
    planner_description="CVE remediation agent",
    planner_domain_guidance="",
    planner_fallback_steps=[{"capability": name} for name in _STEPS],
    respond_domain_note="",
    # `pending_action` first: callers resolve an approval against the first
    # artifact that carries an `id`, and only this one has one.
    artifacts={
        "pending_action": "publish_pr.pending_action",
        "pull_request": "publish_pr.pr",
        "approved_pull_request": "open_approved_pr.pr",
        "cve_report": "triage.report",
        "build": "verify.build",
        "fixes": "publish_pr.fixes",
    },
    confirm_capability="open_approved_pr",
    fixed_plan=_fixed_plan,
    planner_skills=False,
)
