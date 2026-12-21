"""Only a pair of author-selected versions. Never grant access to a catalog."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.domain.knowbots.managed_capabilities_generated import ProgramSelection

PROPOSAL_PATH = "element:procedure/implementation"


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ReviewScope(Strict):
    id: UUID
    grant_id: UUID
    deadline: datetime
    request_version: int
    workdraft_id: UUID
    revision: int
    original: ProgramSelection
    candidate: ProgramSelection
    closed_at: datetime | None = None


class ReviewChoice(Strict):
    grant_id: UUID
    deadline: datetime
    request_version: int = Field(strict=True, ge=1)
    revision: int = Field(strict=True, ge=0)
    previous: UUID | None
    candidate: ProgramSelection | None


class SuggestProgram(Strict):
    review_id: UUID
    assignment: UUID
    revision: int = Field(strict=True, ge=0)
    reason: str = Field(min_length=1, max_length=1000, pattern=r"\S")


class ProgramDecision(Strict):
    review_id: UUID
    proposal_id: UUID
    revision: int = Field(strict=True, ge=0)
    action: Literal["reject"]
