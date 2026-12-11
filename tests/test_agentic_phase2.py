"""Phase 2 tests: LangGraph supervisor + 6 specialists with deterministic mock LLM."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest

from autointernship import cli
from autointernship.agentic.control import AgenticController
from autointernship.agentic.graph import AgenticPipelineRunner
from autointernship.agentic.schemas import BudgetConfig
from autointernship.agentic.specialists import (
    conservative_merge_verdicts,
    run_fit_judge,
    run_form_agent,
    run_interview_coach,
    run_outreach_planner,
    run_verified_document_with_retries,
)
from autointernship.agents.evaluation import evaluate_posting
from autointernship.agents.outreach import OutreachManager
from autointernship.config import load_filters, load_profile
from autointernship.llm import LLMResponse
from autointernship.models import Application, JobEvaluation, JobPosting, OutreachContact, OutreachRecord
from autointernship.self_assessed import add_self_assessed
from autointernship.tools import ToolRegistry


class FakeMockLLM:
    """Deterministic fake LLM keyed by prompt/system role for reproducible testing."""

    def __init__(self, handler) -> None:
        self.handler = handler
        self.calls: list[dict[str, str]] = []

    def generate(self, prompt: str, system: str = "", expect_json: bool = False, max_retries: int = 2) -> LLMResponse:
        self.calls.append({"system": system, "prompt": prompt})
        res = self.handler(prompt, system, len(self.calls))
        if isinstance(res, LLMResponse):
            return res
        return LLMResponse(ok=True, provider="fake", model="mock-v1", text=json.dumps(res), data=res)


def _seed_jobs(db):
    with db.session() as sess:
        j1 = JobPosting(
            title="Software Engineer Intern",
            company="Sarvam AI",
            location="Bengaluru, India",
            job_type="internship",
            description="Work on Python, FastAPI, LangGraph, RAG, Docker. Stipend ₹45,000/month. Open to 2027 batch students. Requires 0-1 years.",
            compensation_raw="₹45,000/month",
            compensation_inr_display="₹45,000/month",
            compensation_status="ok",
            apply_url="https://jobs.ashbyhq.com/sarvam/2001",
            normalized_url="jobs.ashbyhq.com/sarvam/2001",
            source="ashby:sarvam",
            company_tier="startup",
            ai_focus=True,
            is_active=True,
        )
        j_rej = JobPosting(
            title="Senior Staff Engineer",
            company="USOnly",
            location="San Francisco, US",
            job_type="full_time",
            description="US citizens only. Security clearance required. 8+ years experience.",
            apply_url="https://jobs.ashbyhq.com/usonly/2002",
            normalized_url="jobs.ashbyhq.com/usonly/2002",
            source="ashby:usonly",
            is_active=True,
        )
        sess.add_all([j1, j_rej])
        sess.flush()
        sess.add(JobEvaluation(job_id=j1.id, eligible=True, recommendation="APPLY", match_score=80.0, recommended_track="genai"))
        sess.add(JobEvaluation(job_id=j_rej.id, eligible=False, recommendation="REJECT", match_score=0.0, exact_reject_phrases=["us citizens only"]))
        return j1.id, j_rej.id


def test_fit_judge_cannot_revive_rejected_and_rejects_bad_quotes(tmp_env):
    _, settings, db = tmp_env
    j1_id, j_rej_id = _seed_jobs(db)
    reg = ToolRegistry(settings=settings, db=db)

    # Bad quote LLM returns a non-substring quote -> verdict MUST be rejected and fall back to classic
    bad_llm = FakeMockLLM(
        lambda p, s, n: {
            "fit_score": 99.0,
            "reasons": ["Great fit"],
            "red_flags": [],
            "batch_evidence_quote": "Must graduate in 2027 from MIT",  # fabricated!
            "experience_requirement_quote": "not stated",
            "flag_verify_manually": False,
        }
    )
    ctrl_bad = AgenticController(settings=settings, llm=bad_llm)
    v_bad = run_fit_judge(j1_id, reg, ctrl_bad)
    assert v_bad["mode_used"] == "classic_fallback"
    assert v_bad["final_score"] == 87.5

    # Even if Fit Judge ran on rejected job, hard filter stops BEFORE LLM and never revives it
    v_rej = run_fit_judge(j_rej_id, reg, ctrl_bad)
    assert v_rej["eligible"] is False and v_rej["recommendation"] == "REJECT" and v_rej["final_score"] == 0.0

    # Valid verbatim substring quote can ONLY lower score or flag VERIFY_MANUALLY
    good_llm = FakeMockLLM(
        lambda p, s, n: {
            "fit_score": 95.0,  # tries to raise 87.5 -> 95, code caps at min(87.5, 95) = 87.5; flag caps at 59!
            "reasons": ["Matches Python and LangGraph"],
            "red_flags": ["Short internship notice"],
            "batch_evidence_quote": "Open to 2027 batch students",
            "experience_requirement_quote": "Requires 0-1 years",
            "flag_verify_manually": True,
        }
    )
    ctrl_good = AgenticController(settings=settings, llm=good_llm)
    v_good = run_fit_judge(j1_id, reg, ctrl_good)
    assert v_good["mode_used"] == "agentic"
    assert v_good["final_score"] <= 59.0 and v_good["recommendation"] == "VERIFY_MANUALLY"


def test_verifier_retries_invented_skill_then_falls_back(tmp_env):
    _, settings, db = tmp_env
    j1_id, _ = _seed_jobs(db)
    reg = ToolRegistry(settings=settings, db=db)

    critic_llm = FakeMockLLM(
        lambda p, s, n: {
            "passed": "kubernetes" not in p.lower(),
            "sentences": [{"sentence": "Audit", "supported": "kubernetes" not in p.lower(), "supporting_fact": "Atlas MLOps", "reason": ""}],
            "flagged": ["Invented Kubernetes"] if "kubernetes" in p.lower() else [],
        }
    )
    ctrl = AgenticController(settings=settings, llm=critic_llm)

    draft_calls = []

    def bad_draft(attempt, feedback):
        draft_calls.append((attempt, feedback))
        return {"text": "I deployed Kubernetes clusters for 10000 users.", "artifact": {"kind": "bad"}}

    def safe_fallback():
        return {"text": "I built Atlas MLOps using Python, FastAPI, React, MLflow, Prometheus, and Docker.", "artifact": {"kind": "deterministic"}}

    out = run_verified_document_with_retries(
        doc_type="cover_letter",
        job_id=j1_id,
        target_company="Sarvam AI",
        target_title="Software Engineer Intern",
        draft_fn=bad_draft,
        deterministic_fallback_fn=safe_fallback,
        registry=reg,
        ctrl=ctrl,
        max_retries=2,
    )
    assert out["ok"] is True
    assert out["used_fallback"] is True
    assert len(draft_calls) == 3  # initial + 2 retries before deterministic fallback
    assert out["artifact"]["kind"] == "deterministic"


def test_supervisor_parallel_and_specialists_end_to_end(tmp_env, monkeypatch):
    _, settings, db = tmp_env
    j1_id, j_rej_id = _seed_jobs(db)
    add_self_assessed("Docker Compose", "familiar", "Orchestrated local containers in Atlas MLOps.", settings=settings)

    def _mock_router(prompt: str, system: str, call_idx: int):
        sl = system.lower()
        if "fit judge" in sl:
            return {
                "fit_score": 76.0,
                "reasons": ["Strong Python, FastAPI, and LangGraph match"],
                "red_flags": [],
                "batch_evidence_quote": "Open to 2027 batch students",
                "experience_requirement_quote": "Requires 0-1 years",
                "flag_verify_manually": False,
            }
        if "resume strategist" in sl:
            return {
                "variant": "genai",
                "project_ids": ["semantic_matcher", "beacon_agents", "atlas_mlops"],
                "bullet_focus_keywords": ["LangGraph", "FastAPI"],
                "skills_priority": ["LangGraph", "Python", "FastAPI"],
                "reasons": {"variant": "GenAI/LangGraph matches posting"},
            }
        if "adversarial fact auditor" in sl:
            return {"passed": True, "sentences": [], "flagged": []}
        return {}

    mock_llm = FakeMockLLM(_mock_router)
    from autointernship.agents.discovery import JobDiscoveryAgent
    monkeypatch.setattr(JobDiscoveryAgent, "run", lambda self, **kw: type("R", (), {"ok": True, "summary": "0", "data": {"raw_count": 0, "inserted": 0}})())

    runner = AgenticPipelineRunner(
        settings=settings,
        db=db,
        llm=mock_llm,
        budget=BudgetConfig(max_llm_calls_per_run=25, max_parallel_agents=2),
    )
    res = runner.run(top_n=5, max_companies=0, job_ids=[j1_id, j_rej_id], include_remote_apis=False, include_careerpilot=False)
    assert res["ok"] is True and res["mode"] == "agentic"
    assert len(res["fit_verdicts"]) == 2
    assert len(res["prepared_items"]) == 1
    assert res["prepared_items"][0]["verdict"]["final_score"] == 76.0
    assert res["prepared_items"][0]["resume"]["artifact"]["pages"] == 1
    assert res["human_gates"]

    # Verify Form Agent, Outreach Planner, and Interview Coach directly
    reg = runner.registry
    fa = run_form_agent(j1_id, ["Full Name", "Email", "Current company", "Expected CTC", "Consent Agree"], reg, runner.ctrl, execute_browser=False)
    assert fa["submitted"] is False
    assert "Full Name" in fa["proposal"]["safe_mappings"]
    assert "Expected CTC" in fa["proposal"]["left_blank"] and "Consent Agree" in fa["proposal"]["left_blank"]

    om = OutreachManager(db=db, settings=settings)
    om.add_contact(company="Sarvam AI", source_url="https://sarvam.ai/careers", email="hr-accom@sarvam.ai", purpose="accommodation only")
    om.add_contact(company="Sarvam AI", source_url="https://sarvam.ai/careers", email="careers@sarvam.ai", purpose="internship applications")
    op = run_outreach_planner(j1_id, reg, runner.ctrl, create_drafts=True)
    assert op["sent"] is False
    assert len(op["drafts"]) == 1 and op["drafts"][0]["status"] == "Drafted"
    assert any("accommodation" in s.lower() for s in op["plan"]["skipped_reasons"])

    ic = run_interview_coach(j1_id, reg, runner.ctrl)
    assert any("Atlas MLOps" in t["grounded_evidence"] for t in ic["turns"])


def test_quote_relevance_hevo_truefoundry_and_likely_reject_and_verifier_normalization(tmp_env):
    from autointernship.agentic.specialists import run_verifier_critic
    from autointernship.daily import render_daily_reports

    tmp_path, settings, db = tmp_env
    # Seed realistic Hevo (173, 174), TrueFoundry (15778), and FinOps/1-3 yrs jobs
    with db.session() as sess:
        j_hevo173 = JobPosting(
            title="Associate SDE",
            company="Hevo Data",
            location="Bangalore, India (onsite)",
            job_type="full_time",
            description=(
                "Implement SaaS connectors for assigned applications, learning application specific nuances like basic auth and data extraction.\n"
                "Freshers with experience in software development, ideally with internships in integrations or data tools."
            ),
            apply_url="https://jobs.lever.co/hevodata/173",
            normalized_url="jobs.lever.co/hevodata/173",
            source="lever",
            is_active=True,
        )
        j_hevo174 = JobPosting(
            title="Associate SDE- Pune",
            company="Hevo Data",
            location="Pune, Maharashtra (onsite)",
            job_type="full_time",
            description=(
                "Location: Pune, India. This role is based out of our Baner office.\n"
                "B Tech in Computer Science or equivalent from a reputed college."
            ),
            apply_url="https://jobs.lever.co/hevodata/174",
            normalized_url="jobs.lever.co/hevodata/174",
            source="lever",
            is_active=True,
        )
        j_tf = JobPosting(
            title="Frontend Intern",
            company="Truefoundry",
            location="Bengaluru",
            job_type="internship",
            description=(
                "Pursuing B.E/B.Tech in Computer Science\n"
                "Languages/Frameworks: JavaScript, TypeScript, React.js, Next.js"
            ),
            apply_url="https://jobs.ashbyhq.com/truefoundry/15778",
            normalized_url="jobs.ashbyhq.com/truefoundry/15778",
            source="ashby",
            is_active=True,
        )
        j_sec = JobPosting(
            title="Security and Automation Engineer",
            company="Mindtickle",
            location="Pune, Maharashtra (hybrid)",
            job_type="full_time",
            description="1-3 years in security engineering, automation/DevOps, or software engineering.",
            apply_url="https://jobs.lever.co/mindtickle/213",
            normalized_url="jobs.lever.co/mindtickle/213",
            source="lever",
            is_active=True,
        )
        sess.add_all([j_hevo173, j_hevo174, j_tf, j_sec])
        sess.flush()
        id_173, id_174, id_tf, id_sec = j_hevo173.id, j_hevo174.id, j_tf.id, j_sec.id

    reg = ToolRegistry(settings=settings, db=db)

    # Fix 1: Hevo 173 irrelevant batch quote -> 'not stated'; valid experience quote kept
    llm_173 = FakeMockLLM(
        lambda p, s, n: {
            "fit_score": 68.5,
            "reasons": ["Matches Python"],
            "red_flags": [],
            "batch_evidence_quote": "Implement SaaS connectors for assigned applications, learning application specific nuances like basic auth and data extraction.",
            "experience_requirement_quote": "Freshers with experience in software development, ideally with internships in integrations or data tools.",
            "flag_verify_manually": False,
        }
    )
    r_173 = run_fit_judge(id_173, reg, AgenticController(settings=settings, llm=llm_173), use_cache=False)
    assert r_173["mode_used"] == "agentic"
    assert r_173["verdict"]["batch_evidence_quote"] == "not stated"
    assert "Freshers with experience" in r_173["verdict"]["experience_requirement_quote"]

    # Fix 1: Hevo 174 both irrelevant substrings -> 'not stated'
    llm_174 = FakeMockLLM(
        lambda p, s, n: {
            "fit_score": 68.5,
            "reasons": ["B.Tech CS"],
            "red_flags": [],
            "batch_evidence_quote": "Location: Pune, India. This role is based out of our Baner office.",
            "experience_requirement_quote": "B Tech in Computer Science or equivalent from a reputed college.",
            "flag_verify_manually": False,
        }
    )
    r_174 = run_fit_judge(id_174, reg, AgenticController(settings=settings, llm=llm_174), use_cache=False)
    assert r_174["verdict"]["batch_evidence_quote"] == "not stated"
    assert r_174["verdict"]["experience_requirement_quote"] == "not stated"

    # Fix 1: TrueFoundry 15778 irrelevant tech quote stripped from batch & pursuing-only stripped from experience
    llm_tf_bad = FakeMockLLM(
        lambda p, s, n: {
            "fit_score": 57.0,
            "reasons": ["React"],
            "red_flags": [],
            "batch_evidence_quote": "Languages/Frameworks: JavaScript, TypeScript, React.js, Next.js",
            "experience_requirement_quote": "Pursuing B.E/B.Tech in Computer Science",
            "flag_verify_manually": False,
        }
    )
    r_tf_bad = run_fit_judge(id_tf, reg, AgenticController(settings=settings, llm=llm_tf_bad), use_cache=False)
    assert r_tf_bad["verdict"]["batch_evidence_quote"] == "not stated"
    assert r_tf_bad["verdict"]["experience_requirement_quote"] == "not stated"

    # Fix 1: TrueFoundry 15778 'Pursuing B.E/B.Tech in Computer Science' IS kept when placed in batch_evidence_quote
    llm_tf_ok = FakeMockLLM(
        lambda p, s, n: {
            "fit_score": 57.0,
            "reasons": ["React"],
            "red_flags": [],
            "batch_evidence_quote": "Pursuing B.E/B.Tech in Computer Science",
            "experience_requirement_quote": "not stated",
            "flag_verify_manually": False,
        }
    )
    r_tf_ok = run_fit_judge(id_tf, reg, AgenticController(settings=settings, llm=llm_tf_ok), use_cache=False)
    assert r_tf_ok["verdict"]["batch_evidence_quote"] == "Pursuing B.E/B.Tech in Computer Science"

    # Fix 3: LIKELY_REJECT accepted when substring AND relevant, ignored when quote has no failing signal, and rendered in report
    llm_lr_bad = FakeMockLLM(
        lambda p, s, n: {
            "fit_score": 30.0,
            "reasons": [],
            "red_flags": [],
            "batch_evidence_quote": "not stated",
            "experience_requirement_quote": "1-3 years in security engineering, automation/DevOps, or software engineering.",
            "likely_reject": True,
            "likely_reject_reason_type": "experience_above_limit",
            "likely_reject_quote": "Pune, Maharashtra (hybrid)",  # lacks failing signal!
        }
    )
    r_lr_bad = run_fit_judge(id_sec, reg, AgenticController(settings=settings, llm=llm_lr_bad), use_cache=False)
    assert r_lr_bad["recommendation"] != "LIKELY_REJECT"

    llm_lr_ok = FakeMockLLM(
        lambda p, s, n: {
            "fit_score": 25.0,
            "reasons": [],
            "red_flags": ["1-3 years required"],
            "batch_evidence_quote": "not stated",
            "experience_requirement_quote": "1-3 years in security engineering, automation/DevOps, or software engineering.",
            "likely_reject": True,
            "likely_reject_reason_type": "experience_above_limit",
            "likely_reject_quote": "1-3 years in security engineering, automation/DevOps, or software engineering.",
        }
    )
    r_lr_ok = run_fit_judge(id_sec, reg, AgenticController(settings=settings, llm=llm_lr_ok), use_cache=False)
    assert r_lr_ok["recommendation"] == "LIKELY_REJECT"
    assert r_lr_ok["final_score"] <= 39.0
    assert "1-3 years in security engineering" in r_lr_ok["likely_reject_quote"]

    md_p, html_p = render_daily_reports(
        "2026-12-10",
        {
            "discovery": {"data": {"inserted": 0}, "source_health": [], "manual_sources": []},
            "evaluation": {"data": {"rejected": 0}},
            "top_matches": [],
            "verify_manually_matches": [],
            "agentic": {
                "mode": "agentic",
                "degraded_to_classic": False,
                "calls_used": 1,
                "cache_hits": 0,
                "tokens_used": 100,
                "trace_path": "",
                "agent_decisions_summary": [],
                "likely_reject_items": [
                    {
                        "job_id": id_sec,
                        "company": "Mindtickle",
                        "title": "Security and Automation Engineer",
                        "apply_url": "https://jobs.lever.co/mindtickle/213",
                        "fit_score": 25.0,
                        "likely_reject_quote": r_lr_ok["likely_reject_quote"],
                    }
                ],
                "human_gates": [],
            },
        },
        db,
        tmp_path / "rep_lr",
    )
    assert "## Probably Not For You (Agentic Fit Judge)" in md_p.read_text(encoding="utf-8")
    assert "Probably Not For You (Agentic Fit Judge)" in html_p.read_text(encoding="utf-8")

    # Fix 2: Nested-list verifier normalization + code guard veto (never lets rejected doc pass)
    nested_critic_llm = FakeMockLLM(
        lambda p, s, n: {
            "passed": True,
            "sentences": [
                ["I built Atlas MLOps using Python, FastAPI, React, MLflow, Prometheus, and Docker.", True, "projects[atlas_mlops]", ""],
            ],
            "flagged": [],
        }
    )
    ctrl_nested = AgenticController(settings=settings, llm=nested_critic_llm)
    vr_ok = run_verifier_critic(
        "resume_summary",
        "I built Atlas MLOps using Python, FastAPI, React, MLflow, Prometheus, and Docker.",
        id_173,
        reg,
        ctrl_nested,
        "Hevo Data",
        "Associate SDE",
    )
    assert vr_ok["passed"] is True and vr_ok["source"] == "critic_llm+code"

    vr_veto = run_verifier_critic(
        "resume_summary",
        "I deployed Kubernetes clusters in production at Google.",
        id_173,
        reg,
        ctrl_nested,
        "Hevo Data",
        "Associate SDE",
    )
    assert vr_veto["passed"] is False and vr_veto["source"] == "code_claim_guard"


def test_calibration_rules_4a_4b_4c():
    profile = load_profile()
    filters = load_filters()

    # 4a applies to FULL-TIME only: freshers without graduation year -> VERIFY_MANUALLY
    ft_fresher = JobPosting(
        title="Backend Software Engineer",
        company="StartupA",
        location="Bengaluru, India",
        job_type="full_time",
        description="Hiring freshers in Python, FastAPI, SQL, Docker, Git, REST APIs. Location Bengaluru, India.",
        compensation_status="unknown",
        apply_url="https://example.com/1",
        normalized_url="example.com/1",
        is_active=True,
    )
    ev_4a = evaluate_posting(ft_fresher, profile, filters)
    assert ev_4a["eligible"] is True
    assert ev_4a["calibration_flags"]["rule_4a"] is True
    assert ev_4a["recommendation"] == "VERIFY_MANUALLY"
    assert any("start date and batch not stated" in r.lower() for r in ev_4a["reasons"])

    # 4a exempts internships
    intern_fresher = JobPosting(
        title="Backend Software Engineer Intern",
        company="StartupA",
        location="Bengaluru, India",
        job_type="internship",
        description="Hiring freshers for Paid Internship (₹30,000/month) in Python, FastAPI, SQL, Docker.",
        compensation_raw="₹30,000/month",
        compensation_status="ok",
        apply_url="https://example.com/2",
        normalized_url="example.com/2",
        is_active=True,
    )
    ev_intern = evaluate_posting(intern_fresher, profile, filters)
    assert ev_intern["eligible"] is True
    assert ev_intern["calibration_flags"]["rule_4a"] is False

    # 4b: 1-3 years experience range -> VERIFY_MANUALLY ("range exceeds fresher level")
    range_job = JobPosting(
        title="Software Engineer - Backend",
        company="StartupB",
        location="Bengaluru, India",
        job_type="full_time",
        description="Open to 2027 graduates. Requires 1-3 years experience with Python, FastAPI, SQL, Docker.",
        compensation_status="unknown",
        apply_url="https://example.com/3",
        normalized_url="example.com/3",
        is_active=True,
    )
    ev_4b = evaluate_posting(range_job, profile, filters)
    assert ev_4b["eligible"] is True
    assert ev_4b["calibration_flags"]["rule_4b"] is True
    assert ev_4b["recommendation"] == "VERIFY_MANUALLY"
    assert any("range exceeds fresher level" in r.lower() for r in ev_4b["reasons"])

    # 4c: internship "pursuing B.E/B.Tech" without graduation year -> APPLY without 59 cap
    intern_pursuing = JobPosting(
        title="Software Engineer Intern",
        company="StartupC",
        location="Bengaluru, India",
        job_type="internship",
        description=(
            "Stipend ₹35,000/month. Currently pursuing B.E/B.Tech in Computer Science. "
            "Skills: Python, FastAPI, SQL, Docker, Git, REST APIs, Generative AI."
        ),
        compensation_raw="₹35,000/month",
        compensation_status="ok",
        apply_url="https://example.com/4",
        normalized_url="example.com/4",
        is_active=True,
    )
    ev_4c = evaluate_posting(intern_pursuing, profile, filters)
    assert ev_4c["eligible"] is True
    assert ev_4c["calibration_flags"]["rule_4c"] is True
    assert ev_4c["recommendation"] == "APPLY"
    assert ev_4c["match_score"] >= 60.0


def test_gitlab_5310_reporting_line_not_flagged_likely_reject_and_self_seniority_flagged(tmp_env):
    _, settings, db = tmp_env
    with db.session() as sess:
        gitlab = JobPosting(
            title="Enterprise Applications Developer, Enterprise AI",
            company="GitLab",
            location="Remote - India",
            job_type="full_time",
            description=(
                "You'll join Enterprise Application Development within Enterprise AI, "
                "reporting to Senior Manager, Enterprise Application Development Engineering. "
                "Write it down, get it reviewed by senior engineers. "
                "Requires Python, FastAPI, SQL, Git."
            ),
            apply_url="https://job-boards.greenhouse.io/gitlab/jobs/5310",
            normalized_url="job-boards.greenhouse.io/gitlab/jobs/5310",
            source="greenhouse:gitlab",
            is_active=True,
        )
        role_senior = JobPosting(
            title="Software Engineer",
            company="SeniorRoleCo",
            location="Bengaluru, India",
            job_type="full_time",
            description="We are seeking a Senior Engineer with Python and SQL in Bengaluru, India.",
            apply_url="https://example.com/senior-role",
            normalized_url="example.com/senior-role",
            source="ashby:seniorrole",
            is_active=True,
        )
        sess.add_all([gitlab, role_senior])
        sess.flush()
        sess.add(JobEvaluation(job_id=gitlab.id, eligible=True, recommendation="VERIFY_MANUALLY", match_score=65.0))
        sess.add(JobEvaluation(job_id=role_senior.id, eligible=True, recommendation="VERIFY_MANUALLY", match_score=62.0))
        gl_id, sr_id = gitlab.id, role_senior.id

    reg = ToolRegistry(settings=settings, db=db)
    llm_gl = FakeMockLLM(
        lambda p, s, n: {
            "fit_score": 45.0,
            "reasons": ["Reporting line mentions Senior Manager"],
            "red_flags": [],
            "batch_evidence_quote": "not stated",
            "experience_requirement_quote": "not stated",
            "flag_verify_manually": False,
            "likely_reject": True,
            "likely_reject_reason_type": "seniority_term",
            "likely_reject_quote": "reporting to Senior Manager, Enterprise Application Development Engineering",
        }
    )
    ctrl_gl = AgenticController(settings=settings, llm=llm_gl)
    res_gl = run_fit_judge(gl_id, reg, ctrl_gl, use_cache=False)
    assert res_gl["verdict"]["likely_reject"] is False
    assert res_gl["likely_reject_quote"] == ""
    assert res_gl["recommendation"] != "LIKELY_REJECT"

    llm_sr = FakeMockLLM(
        lambda p, s, n: {
            "fit_score": 30.0,
            "reasons": ["Role itself seeks a senior engineer"],
            "red_flags": ["seniority"],
            "batch_evidence_quote": "not stated",
            "experience_requirement_quote": "not stated",
            "flag_verify_manually": False,
            "likely_reject": True,
            "likely_reject_reason_type": "seniority_term",
            "likely_reject_quote": "We are seeking a Senior Engineer",
        }
    )
    ctrl_sr = AgenticController(settings=settings, llm=llm_sr)
    res_sr = run_fit_judge(sr_id, reg, ctrl_sr, use_cache=False)
    assert res_sr["verdict"]["likely_reject"] is True
    assert res_sr["recommendation"] == "LIKELY_REJECT"


def test_fit_judge_temperature_seed_and_conservative_merge(tmp_env):
    _, settings, db = tmp_env
    j1_id, _ = _seed_jobs(db)
    reg = ToolRegistry(settings=settings, db=db)

    seen_kwargs: list[dict[str, Any]] = []

    class CapturingMockLLM(FakeMockLLM):
        def generate(
            self,
            prompt: str,
            system: str = "",
            expect_json: bool = False,
            max_retries: int = 2,
            **kwargs: Any,
        ) -> LLMResponse:
            seen_kwargs.append(dict(kwargs))
            return super().generate(prompt, system=system, expect_json=expect_json, max_retries=max_retries)

    cap_llm = CapturingMockLLM(
        lambda p, s, n: {
            "fit_score": 82.0,
            "reasons": ["Matches 2027 batch and Python"],
            "red_flags": [],
            "batch_evidence_quote": "Open to 2027 batch students.",
            "experience_requirement_quote": "Requires 0-1 years.",
            "flag_verify_manually": False,
        }
    )
    ctrl = AgenticController(settings=settings, llm=cap_llm)
    run_fit_judge(j1_id, reg, ctrl, use_cache=False)
    assert seen_kwargs and seen_kwargs[0].get("temperature") == 0.0
    assert seen_kwargs[0].get("seed") == 42

    merged = conservative_merge_verdicts(
        [
            {"recommendation": "APPLY", "final_score": 82.0, "reasons": ["ok"]},
            {"recommendation": "VERIFY_MANUALLY", "final_score": 55.0, "reasons": ["verify"]},
        ]
    )
    assert merged["flipped_across_runs"] is True
    assert merged["recommendation"] == "VERIFY_MANUALLY"
    assert merged["final_score"] == 55.0


def test_cli_confirm_guard_blocks_state_changes_without_flag(tmp_env, monkeypatch):
    _, settings, db = tmp_env
    monkeypatch.setenv("AUTOINTERN_HOME", str(settings.project_root))
    monkeypatch.setenv("DATABASE_URL", settings.database_url)

    with db.session() as sess:
        job = JobPosting(
            title="Software Engineer Intern",
            company="TestCo",
            location="Bengaluru, India",
            job_type="internship",
            apply_url="https://example.com/jobs/1",
            normalized_url="example.com/jobs/1",
            source="test",
            is_active=True,
        )
        sess.add(job)
        sess.flush()
        sess.add(
            Application(
                app_code="APP-1",
                job_id=job.id,
                company="TestCo",
                title="Software Engineer Intern",
                url="https://example.com/jobs/1",
                status="Ready for Review",
            )
        )
        contact = OutreachContact(
            company="TestCo",
            name="Recruiter",
            email="careers@testco.example",
            purpose="general careers",
            source_url="https://example.com/careers",
        )
        sess.add(contact)
        sess.flush()
        rec = OutreachRecord(
            contact_id=contact.id,
            job_id=job.id,
            company="TestCo",
            channel="email",
            status="Drafted",
            subject="Application",
            draft_body="Hello",
        )
        sess.add(rec)
        sess.flush()
        c_id, j_id, r_id = contact.id, job.id, rec.id

    # Tracker Applied without --confirm -> rejected
    assert cli.main(["tracker", "--update", "APP-1", "--status", "Applied", "--no-export"]) == 1
    with db.session() as sess:
        assert sess.query(Application).filter(Application.app_code == "APP-1").first().status == "Ready for Review"

    # Tracker Applied WITH --confirm -> allowed
    assert cli.main(["tracker", "--update", "APP-1", "--status", "Applied", "--confirm", "--no-export"]) == 0
    with db.session() as sess:
        assert sess.query(Application).filter(Application.app_code == "APP-1").first().status == "Applied"

    # Outreach sent without --confirm -> rejected
    assert cli.main(["outreach", "sent", "--id", str(r_id)]) == 1
    with db.session() as sess:
        assert sess.get(OutreachRecord, r_id).status == "Drafted"

    # Outreach sent WITH --confirm -> allowed
    assert cli.main(["outreach", "sent", "--id", str(r_id), "--confirm"]) == 0
    with db.session() as sess:
        assert sess.get(OutreachRecord, r_id).status == "Sent"

    # Outreach email draft without --confirm -> rejected
    assert cli.main(["outreach", "draft", "--contact-id", str(c_id), "--job-id", str(j_id), "--channel", "email"]) == 1


def test_plugin_agent_instruction_files_safety_scan():
    agents_dir = Path(__file__).resolve().parents[1] / "agents"
    assert agents_dir.exists()

    files = sorted(agents_dir.glob("*.md"))
    assert len(files) == 7

    forbidden_mechanisms = [
        "submit_application",
        "click_submit",
        "gmail.send",
        "send_email",
        "send_message",
        "tick_consent",
        "sign_form",
        "linkedin.com",
        "scrape_linkedin",
        "chrome-devtools",
        "search_web",
        "write_file",
        "edit_file",
        "playwright",
        "type=\"submit\"",
    ]
    for fpath in files:
        txt = fpath.read_text(encoding="utf-8")
        low = txt.lower()
        assert "subagent: true" in txt, f"{fpath.name} missing subagent: true"
        assert "mainAgent: false" in txt, f"{fpath.name} missing mainAgent: false"
        assert "tools: [read_file, run_command]" in txt, f"{fpath.name} missing tool allowlist"
        assert "--confirm" in txt and re.search(r"never pass `--confirm`|never pass --confirm", low), (
            f"{fpath.name} missing --confirm prohibition"
        )
        for bad in forbidden_mechanisms:
            assert bad not in low, f"{fpath.name} mentions forbidden mechanism {bad!r}"

