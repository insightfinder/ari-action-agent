"""Documents the config DataPart this kind expects. Nothing validates against
these models at runtime; `request.parse_request` does the checking."""

from typing import Literal, Optional

from pydantic import BaseModel, Field

from common.models.trace_config import TraceConfig


class RepoConfig(BaseModel):
    url: str = Field(description="https://github.com/<owner>/<repository>")
    pat: str = Field(description="Reads the repository, pushes a branch and opens the pull request.")


class LLMConfig(BaseModel):
    provider: Literal["openai", "anthropic"]
    api_key: str
    model: str
    base_url: Optional[str] = None


class Finding(BaseModel):
    cve: str = Field(description="CVE or GHSA id")
    package: str = Field(description="As the scanner names it; group:artifact for Maven")
    fixed_version: str = Field("", description="One release, or several separated by commas. Empty: not released.")
    current_version: str = ""
    severity: str = "UNKNOWN"


class CveConfig(BaseModel):
    """The scan pipeline's event as it is stored; fields not listed are ignored."""

    branch: str
    manifest: str
    cves: list[Finding]
    kind: Optional[Literal["maven", "gomod", "npm", "pip", "dockerfile", "imagejar"]] = Field(
        None, description="Derived from the manifest's name when absent."
    )
    repo: Optional[str] = Field(None, description="When present, must be the same repository as repo.url.")


class CveOptions(BaseModel):
    require_approval: bool = Field(False, description="Pause for approval before the pull request is opened.")
    skip_pr: bool = False
    skip_tests: bool = Field(False, description="Skip the build check.")
    pipeline_budget_seconds: Optional[float] = None


class ConfirmPendingAction(BaseModel):
    id: str


class CveRequestConfig(BaseModel):
    repo: RepoConfig
    llm: LLMConfig
    cve: CveConfig
    options: CveOptions = CveOptions()
    confirm_pending_action: Optional[ConfirmPendingAction] = None
    trace: Optional[TraceConfig] = None
