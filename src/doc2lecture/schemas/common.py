"""Common shared enums and audit contracts across all pipeline stages."""

from __future__ import annotations

from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, Field


class TaskStatus(StrEnum):
    PENDING = "PENDING"
    RUNNING = "RUNNING"
    SUCCESS = "SUCCESS"
    FAILED = "FAILED"
    NEEDS_REVIEW = "NEEDS_REVIEW"
    SKIPPED = "SKIPPED"


class Severity(StrEnum):
    CRITICAL = "critical"
    MAJOR = "major"
    MINOR = "minor"
    SUGGESTION = "suggestion"


class Importance(StrEnum):
    CORE = "core"
    IMPORTANT = "important"
    SUPPLEMENTARY = "supplementary"


class Difficulty(StrEnum):
    EASY = "easy"
    MEDIUM = "medium"
    HARD = "hard"


class StoryboardMode(StrEnum):
    FAST = "fast"
    PRO = "pro"


class AuditVerdict(StrEnum):
    PASS = "PASS"
    NEEDS_REVISION = "NEEDS_REVISION"
    CONDITIONAL_PASS = "CONDITIONAL_PASS"


class AuditIssue(BaseModel):
    issue_id: str
    severity: Severity
    issue_type: str
    description: str
    target_ids: list[str] = Field(default_factory=list)
    related_knowledge_ids: list[str] = Field(default_factory=list)
    evidence: str = ""
    recommended_action: str = ""
    status: Literal["open", "resolved", "accepted"] = "open"


class AuditReport(BaseModel):
    stage: str
    target_id: str
    round_index: int = 1
    verdict: AuditVerdict
    summary: str = ""
    issues: list[AuditIssue] = Field(default_factory=list)
    metrics: dict[str, float | int | bool | str] = Field(default_factory=dict)

    @property
    def blocking_issues(self) -> list[AuditIssue]:
        return [
            item
            for item in self.issues
            if item.status == "open" and item.severity in (Severity.CRITICAL, Severity.MAJOR)
        ]

    @property
    def is_passed(self) -> bool:
        return len(self.blocking_issues) == 0 and self.verdict == AuditVerdict.PASS
