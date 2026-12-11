"""Pydantic v2 structured output schemas and budget configuration for Phase 2 & 3 agents."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator


class BudgetConfig(BaseModel):
    max_llm_calls_per_run: int = Field(default=30, ge=1, le=500)
    max_tokens_per_run: int = Field(default=60000, ge=500, le=1000000)
    max_parallel_agents: int = Field(default=3, ge=1, le=8)
    per_agent_step_limit: int = Field(default=4, ge=1, le=20)
    daily_llm_call_cap: int = Field(default=120, ge=1, le=2000)
    per_call_timeout_seconds: float = Field(default=25.0, ge=1.0, le=120.0)


class FitVerdict(BaseModel):
    fit_score: float = Field(..., ge=0.0, le=100.0)
    reasons: list[str] = Field(default_factory=list, max_length=6)
    red_flags: list[str] = Field(default_factory=list, max_length=6)
    batch_evidence_quote: str = Field(default="not stated", max_length=400)
    experience_requirement_quote: str = Field(default="not stated", max_length=400)
    flag_verify_manually: bool = Field(default=False)
    likely_reject: bool = Field(default=False)
    likely_reject_reason_type: Literal["", "experience_above_limit", "unrelated_role_family", "seniority_term"] = ""
    likely_reject_quote: str = Field(default="", max_length=400)


class ResumeStrategy(BaseModel):
    variant: Literal["swe", "backend", "python", "aiml", "genai", "fullstack", "ai_evaluation_content"]
    project_ids: list[str] = Field(..., min_length=1, max_length=6)
    bullet_focus_keywords: list[str] = Field(default_factory=list, max_length=12)
    skills_priority: list[str] = Field(default_factory=list, max_length=12)
    reasons: dict[str, str] = Field(default_factory=dict)


class VerifierSentence(BaseModel):
    sentence: str
    supported: bool
    supporting_fact: str = ""

    @model_validator(mode="before")
    @classmethod
    def _normalize_sentence(cls, data: Any) -> Any:
        if isinstance(data, (list, tuple)):
            return {
                "sentence": str(data[0]) if len(data) > 0 else "",
                "supported": bool(data[1]) if len(data) > 1 else False,
                "supporting_fact": str(data[2]) if len(data) > 2 else "",
            }
        return data


class VerifierReport(BaseModel):
    passed: bool
    sentences: list[VerifierSentence] = Field(default_factory=list)
    flagged: list[str] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def _normalize_report(cls, data: Any) -> Any:
        if isinstance(data, list):
            norm_sents = [VerifierSentence.model_validate(x).model_dump() for x in data]
            return {
                "passed": all(s["supported"] for s in norm_sents),
                "sentences": norm_sents,
                "flagged": [s["sentence"] for s in norm_sents if not s["supported"]],
            }
        if isinstance(data, dict):
            raw_sents = data.get("sentences")
            if raw_sents is None:
                raw_sents = data.get("claims") or data.get("results") or []
            norm_sents = [VerifierSentence.model_validate(x).model_dump() for x in raw_sents] if isinstance(raw_sents, list) else []
            out = dict(data)
            out["sentences"] = norm_sents
            if "passed" not in out:
                out["passed"] = all(s["supported"] for s in norm_sents)
            if "flagged" not in out or out["flagged"] is None:
                out["flagged"] = [s["sentence"] for s in norm_sents if not s["supported"]]
            return out
        return data


class FormFieldProposal(BaseModel):
    safe_mappings: dict[str, str] = Field(default_factory=dict)
    left_blank: list[str] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)


class OutreachPlanItem(BaseModel):
    contact_id: int
    channel: Literal["email", "linkedin_connect", "linkedin_followup", "referral_request"] = "email"
    priority_rank: int = Field(default=1, ge=1)
    reason: str = ""


class OutreachPlan(BaseModel):
    ranked_contacts: list[OutreachPlanItem] = Field(default_factory=list)
    skipped_reasons: list[str] = Field(default_factory=list)


class InterviewTurn(BaseModel):
    question: str
    topic: str
    grounded_evidence: str
    expected_points: list[str] = Field(default_factory=list)


class InterviewCoachPlan(BaseModel):
    company: str
    role: str
    turns: list[InterviewTurn] = Field(default_factory=list)
