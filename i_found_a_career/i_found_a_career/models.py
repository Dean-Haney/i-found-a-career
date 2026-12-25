from typing import Literal

from pydantic import BaseModel, Field


class MatchAnalysis(BaseModel):
    score: int = Field(ge=0, le=100)
    recommendation: Literal["APPLY_FIRST", "APPLY", "SAVE", "PASS"]
    strengths: list[str]
    gaps: list[str]
    risks: list[str]
    rationale: str


class ResumeBullet(BaseModel):
    text: str
    source_fact_ids: list[str] = Field(min_length=1)


class RoleEmphasis(BaseModel):
    experience_id: str
    bullets: list[ResumeBullet]


class TargetedResumePlan(BaseModel):
    headline: str
    summary: str
    competencies: list[str]
    roles: list[RoleEmphasis]


class PreparationResult(BaseModel):
    match: MatchAnalysis
    resume: TargetedResumePlan
    interview_opening: str
    interview_points: list[str]
    interview_questions: list[str]
    follow_up_script: str
    cover_letter: str


class DiscoveredJob(BaseModel):
    title: str
    company: str
    location: str = ""
    compensation: str = ""
    requisition: str = ""
    source_url: str
    description: str
    match_reason: str
    source_verified: bool = True


class JobDiscoveryResult(BaseModel):
    jobs: list[DiscoveredJob]
