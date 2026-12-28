from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from clearflow.models.enums import CopilotReportType


class CopilotReport(BaseModel):
    """Strict structured output contract for every Copilot provider."""

    model_config = ConfigDict(extra="forbid")

    report_type: CopilotReportType
    subject_id: int = Field(gt=0)
    risk_level: Literal["LOW", "MEDIUM", "HIGH", "CRITICAL"]
    executive_summary: str = Field(min_length=20, max_length=4000)
    trigger_reasons: list[str] = Field(min_length=1, max_length=20)
    recommended_actions: list[str] = Field(min_length=1, max_length=20)
    sar_draft: str | None = Field(default=None, max_length=8000)
    root_cause_analysis: str | None = Field(default=None, max_length=8000)
    source_references: list[str] = Field(min_length=1, max_length=50)

    @field_validator("trigger_reasons", "recommended_actions", "source_references")
    @classmethod
    def non_blank_items(cls, values: list[str]) -> list[str]:
        cleaned = [value.strip() for value in values]
        if any(not value for value in cleaned):
            raise ValueError("list entries must not be blank")
        return cleaned

    @model_validator(mode="after")
    def validate_type_specific_sections(self) -> CopilotReport:
        if self.report_type is CopilotReportType.AML_CASE and not (self.sar_draft and self.sar_draft.strip()):
            raise ValueError("sar_draft is required for an AML case report")
        if self.report_type is CopilotReportType.RECONCILIATION_RUN and not (
            self.root_cause_analysis and self.root_cause_analysis.strip()
        ):
            raise ValueError("root_cause_analysis is required for a reconciliation report")
        return self


class CopilotInvestigationResponse(BaseModel):
    id: int
    report: CopilotReport
    provider: str
    model: str
    prompt_summary: str
    prompt_sha256: str
    audit_log_id: int | None
    created_by: int | None
    created_at: datetime


class CopilotInvestigationSummary(BaseModel):
    id: int
    report_type: str
    subject_id: int
    provider: str
    model: str
    risk_level: str
    audit_log_id: int | None
    created_by: int | None
    created_at: datetime
