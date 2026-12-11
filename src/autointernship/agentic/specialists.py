"""Six specialist agents enforcing strict code-level safety, substring verification, critic retries, and classic fallbacks."""

from __future__ import annotations

import json
import re
from typing import Any

from autointernship.agentic.control import AgenticController, BudgetExhaustedError
from autointernship.agentic.schemas import (
    FitVerdict,
    FormFieldProposal,
    InterviewCoachPlan,
    InterviewTurn,
    OutreachPlan,
    OutreachPlanItem,
    ResumeStrategy,
    VerifierReport,
    VerifierSentence,
)
from autointernship.agents.automation import CONSENT_RE, EEO_SALARY_RE, SENSITIVE_RE, match_profile_field
from autointernship.agents.outreach import OutreachManager
from autointernship.agents.resume import TRACK_META, _select_content, content_to_plain_text
from autointernship.config import load_master_facts, load_profile
from autointernship.self_assessed import generate_self_assessed_questions, load_self_assessed
from autointernship.tools import ToolRegistry

# Distinct, independent prompt specifically for Verifier Critic (never shared with writer agents)
CRITIC_SYSTEM_PROMPT = (
    "You are an independent adversarial fact auditor. You did NOT write the candidate document. "
    "Audit every single sentence strictly against the provided verified facts and confirmed self-assessed skills. "
    "Fail any sentence containing an unverified skill, employer, number, degree, 'production', 'deployed', 'led', 'improved', or exaggeration. "
    "Return JSON only: {\"passed\": bool, \"sentences\": [{\"sentence\": str, \"supported\": bool, \"supporting_fact\": str}], \"flagged\": [str]}."
)

FIT_JUDGE_SYSTEM_PROMPT = (
    "You are a conservative internship Fit Judge. Evaluate eligible postings only (2027 B.Tech CSE candidate, fresher/intern). "
    "Return valid JSON for FitVerdict. Every quote in batch_evidence_quote, experience_requirement_quote, and likely_reject_quote "
    "MUST be copied VERBATIM as an exact substring of the posting description/title, or 'not stated' (empty for likely_reject_quote). "
    "batch_evidence_quote MUST actually mention graduation year/batch/pursuing/fresher/new grad/degree timing; otherwise use 'not stated'. "
    "experience_requirement_quote MUST actually mention years of experience or fresher/experience terms; otherwise use 'not stated'. "
    "Set likely_reject=true and provide a VERBATIM likely_reject_quote ONLY if the posting explicitly requires years >= 2 (or 1-3+ range), a seniority level, or an unrelated non-target role family."
)

STRATEGIST_SYSTEM_PROMPT = (
    "You are a Resume Strategist. Pick ONLY from existing variant names, project IDs, and skills in the verified fact store. "
    "Never invent any skill, project, or claim."
)

INTERVIEW_COACH_SYSTEM_PROMPT = (
    "You are a technical Interview Coach. Generate grounded company/role questions strictly tied to the candidate's "
    "existing projects and confirmed self-assessed skill evidence lines."
)


_BATCH_SIGNAL_RE = re.compile(
    r"\b(?:202[4-9]|batch|graduat\w*|pursuing|final[- ]year|fresher\w*|fresh\s+grad\w*|new\s+grad\w*|"
    r"class\s+of|any\s+batch|passout|passing\s+year|undergrad\w*|semester)\b|2026\s*/\s*2027",
    re.I,
)
_EXP_SIGNAL_RE = re.compile(
    r"\b(?:\d+(?:\s*[-–to]+\s*\d+|\s*\+)?\s*[-]?\s*(?:years?|yrs?|year)|experience\w*|fresher\w*|entry[- ]level|years of)\b",
    re.I,
)
_LIKELY_REJECT_EXP_RE = re.compile(
    r"\b(?:[2-9]|1\d)\s*(?:\+|-|to|–)?\s*\d*\s*[-]?\s*(?:years?|yrs?|year)\b|\b1\s*(?:-|to|–)\s*[3-9]\s*[-]?\s*(?:years?|yrs?|year)\b",
    re.I,
)
_LIKELY_REJECT_SENIORITY_RE = re.compile(
    r"\b(?:senior|sr\.?|staff|principal|lead|manager|director|head|architect|vp|iii|iv|level\s*(?:ii|iii|iv|[2-9]))\b",
    re.I,
)
_REPORTING_CONTEXT_RE = re.compile(
    r"\b(?:reports?\s+to|reporting\s+(?:directly\s+)?to|managed\s+by|reviewed\s+by|"
    r"working\s+(?:closely\s+)?with|work\s+(?:closely\s+)?with|collaborate\s+with|partner\s+with|hiring\s+manager|mentor(?:ed|ing)?\s+by)\b"
    r"|\bsenior\s+(?:manager|director)\s*,",
    re.I,
)
_ROLE_SELF_SENIORITY_RE = re.compile(
    r"\b(?:we are seeking|seeking|we are looking for|looking for|you are|this role is|role is|this is|as a|hiring a|must be a)\s+"
    r"(?:an?\s+)?(?:senior|sr\.?|staff|principal|lead|manager|director|head|architect|vp)\b"
    r"|\b(?:senior|staff|principal|lead)[-\s]+(?:level|role|position|engineer|developer)\b",
    re.I,
)
_LIKELY_REJECT_FAMILY_RE = re.compile(
    r"\b(?:finops|financial governance|escalation|customer support|technical support|sales|marketing|"
    r"recruiter|recruitment|compliance|audit|accounting|benchmarking|salesforce|sap|oracle|servicenow|"
    r"security engineering|golang|go developer|identity protocols|solutions architect|system admin|it ops)\b",
    re.I,
)


def _quote_is_substring(quote: str, source_text: str) -> bool:
    q = re.sub(r"\s+", " ", (quote or "")).strip()
    if not q or q.lower() == "not stated":
        return True
    norm_src = re.sub(r"\s+", " ", source_text or "").lower()
    return q.lower() in norm_src


def _batch_quote_is_relevant(quote: str, source_text: str) -> bool:
    q = re.sub(r"\s+", " ", (quote or "")).strip()
    if not q or q.lower() == "not stated":
        return True
    return _quote_is_substring(q, source_text) and bool(_BATCH_SIGNAL_RE.search(q))


def _exp_quote_is_relevant(quote: str, source_text: str) -> bool:
    q = re.sub(r"\s+", " ", (quote or "")).strip()
    if not q or q.lower() == "not stated":
        return True
    return _quote_is_substring(q, source_text) and bool(_EXP_SIGNAL_RE.search(q))


def _likely_reject_quote_is_relevant(
    quote: str,
    reason_type: str = "",
    source_text: str = "",
    title: str = "",
) -> bool:
    q = re.sub(r"\s+", " ", (quote or "")).strip()
    if not q or q.lower() == "not stated" or len(q) < 4:
        return False

    # Reject reporting-line / team collaboration quotes unless an explicit years-of-experience or domain mismatch exists
    norm_src = re.sub(r"\s+", " ", source_text or "")
    prefix_ctx = ""
    if norm_src and q.lower() in norm_src.lower():
        idx = norm_src.lower().find(q.lower())
        prefix_ctx = norm_src[max(0, idx - 80) : min(len(norm_src), idx + len(q) + 40)]

    is_reporting_ctx = bool(_REPORTING_CONTEXT_RE.search(q) or _REPORTING_CONTEXT_RE.search(prefix_ctx))

    if _LIKELY_REJECT_EXP_RE.search(q) or _LIKELY_REJECT_FAMILY_RE.search(q):
        return True

    if _LIKELY_REJECT_SENIORITY_RE.search(q):
        if is_reporting_ctx:
            return False
        # Seniority must describe the role itself (in title OR role/candidate-subject phrasing)
        if title and _LIKELY_REJECT_SENIORITY_RE.search(title) and _LIKELY_REJECT_SENIORITY_RE.search(q):
            return True
        if _ROLE_SELF_SENIORITY_RE.search(q) or _ROLE_SELF_SENIORITY_RE.search(prefix_ctx):
            return True
        return False

    if reason_type in ("experience_above_limit", "unrelated_role_family"):
        return bool(re.search(r"\b(?:\d+\+?\s*[-]?\s*(?:years?|yrs?|year)|deep experience|strong hands-on|unrelated|non-engineering)\b", q, re.I))
    return False


def conservative_merge_verdicts(verdicts: list[dict[str, Any]]) -> dict[str, Any]:
    """Consolidate repeated verdicts conservatively: lowest score and strictest recommendation win."""
    if not verdicts:
        return {}
    rank_strictness = {"REJECT": 4, "LIKELY_REJECT": 3, "VERIFY_MANUALLY": 2, "SKIP": 1, "MAYBE": 1, "APPLY": 0}
    recs = [str(v.get("recommendation", "VERIFY_MANUALLY")) for v in verdicts]
    strictest = max(verdicts, key=lambda v: (rank_strictness.get(str(v.get("recommendation", "")), 1), -float(v.get("final_score", 0.0))))
    merged = dict(strictest)
    merged["final_score"] = min(float(v.get("final_score", 0.0)) for v in verdicts)
    merged["flipped_across_runs"] = len(set(recs)) > 1
    if merged["flipped_across_runs"]:
        merged["flipped_verdicts"] = recs
    return merged


def _sanitize_relevant_quote(quote: str, source_text: str, kind: str) -> tuple[bool, str, bool]:
    """Return (is_valid_substring, normalized_quote, was_stripped_as_irrelevant)."""
    q = re.sub(r"\s+", " ", (quote or "")).strip()
    if not q or q.lower() == "not stated":
        return (True, "not stated", False)
    if not _quote_is_substring(q, source_text):
        return (False, q, False)
    relevant = _batch_quote_is_relevant(q, source_text) if kind == "batch" else _exp_quote_is_relevant(q, source_text)
    if not relevant:
        return (True, "not stated", True)
    return (True, q, False)


def run_fit_judge(
    job_id: int,
    registry: ToolRegistry,
    ctrl: AgenticController,
    use_cache: bool = True,
) -> dict[str, Any]:
    """Evaluate an eligible job; NEVER revives rejected jobs, rejects non-substring quotes, only lowers rank or flags VERIFY_MANUALLY."""
    hard = registry.invoke("apply_hard_filters", {"job_id": job_id})
    classic = registry.invoke("score_job", {"job_id": job_id})
    if not hard["eligible"]:
        res = {
            "job_id": job_id,
            "mode_used": "classic_hard_gate",
            "eligible": False,
            "final_score": 0.0,
            "recommendation": "REJECT",
            "verdict": None,
            "fallback_reason": "Rejected by mandatory hard filters (Fit Judge cannot override).",
        }
        ctrl.trace("fit_judge", "hard_filter_reject", {"job_id": job_id, "phrases": hard["exact_reject_phrases"]})
        return res

    job = registry.invoke("get_job", {"job_id": job_id})
    full_src = f"{job['title']}\n{job['location']}\n{job['description']}"
    classic_score = float(classic["match_score"])
    classic_rec = str(classic["recommendation"])
    cal_flags = (classic.get("calibration_flags") or {}) if isinstance(classic, dict) else {}

    profile = load_profile(registry.settings)
    edu0 = (profile.get("education") or [{}])[0] if isinstance(profile.get("education"), list) else {}
    cand_grad = profile.get("graduationYear", 2027)
    cand_deg = edu0.get("degree", "B.Tech CSE")
    cand_skills = ", ".join((profile.get("skills") or ["Python", "FastAPI", "SQL", "Docker"])[:8])
    prompt = (
        f"Candidate: {cand_grad} {cand_deg}, skills: {cand_skills}.\n"
        f"Job: {job['company']} — {job['title']} ({job['location']})\n"
        f"Description:\n{job['description'][:3500]}\n\n"
        "Calibration rules: (1) Full-time roles saying 'freshers' without a graduation year -> flag_verify_manually=true (internships exempt). "
        "(2) Experience range min=1, max>=3 (e.g. '1-3 years') -> flag_verify_manually=true or likely_reject=true with quote. "
        "(3) Internships saying 'pursuing B.E/B.Tech/degree' without graduation year -> do NOT set flag_verify_manually solely for missing graduation year. "
        "(4) For likely_reject seniority quotes, ignore reporting-line/team phrases like 'reports to Senior Manager' or 'reviewed by senior engineers'.\n"
        "Return JSON matching FitVerdict: fit_score (0..100), reasons, red_flags, "
        "batch_evidence_quote (VERBATIM substring with batch/graduation/pursuing/fresher timing, or 'not stated'), "
        "experience_requirement_quote (VERBATIM substring with years or experience term, or 'not stated'), "
        "flag_verify_manually, likely_reject (bool), "
        "likely_reject_reason_type (''|'experience_above_limit'|'unrelated_role_family'|'seniority_term'), "
        "likely_reject_quote (VERBATIM substring proving explicit experience>limit, role-describing seniority, or unrelated role family, else '')."
    )

    try:
        verdict, meta = ctrl.call_structured(
            "fit_judge",
            job_id,
            FIT_JUDGE_SYSTEM_PROMPT,
            prompt,
            FitVerdict,
            use_cache=use_cache,
            temperature=0.0,
            seed=42,
        )
    except BudgetExhaustedError as exc:
        verdict, meta = None, {"error": str(exc)}

    if verdict is None:
        return {
            "job_id": job_id,
            "mode_used": "classic_fallback",
            "eligible": True,
            "final_score": classic_score,
            "recommendation": classic_rec,
            "verdict": None,
            "fallback_reason": meta.get("error", "LLM unavailable"),
        }

    # Fix 1: Verify BOTH exact substring AND semantic relevance (irrelevant substrings -> 'not stated')
    b_sub, b_clean, b_stripped = _sanitize_relevant_quote(verdict.batch_evidence_quote, full_src, "batch")
    e_sub, e_clean, e_stripped = _sanitize_relevant_quote(verdict.experience_requirement_quote, full_src, "experience")
    if not b_sub or not e_sub:
        ctrl.invalidate_cache("fit_judge", job_id, FIT_JUDGE_SYSTEM_PROMPT, prompt)
        ctrl.degraded_reasons.append(f"fit_judge(job={job_id}): rejected non-substring quote")
        ctrl.trace("fit_judge", "quote_rejected", {"job_id": job_id, "batch_q": verdict.batch_evidence_quote, "exp_q": verdict.experience_requirement_quote})
        return {
            "job_id": job_id,
            "mode_used": "classic_fallback",
            "eligible": True,
            "final_score": classic_score,
            "recommendation": classic_rec,
            "verdict": None,
            "fallback_reason": "Verdict rejected: quote was not an exact substring of posting description.",
        }

    verdict.batch_evidence_quote = b_clean
    verdict.experience_requirement_quote = e_clean
    if b_stripped or e_stripped:
        ctrl.trace("fit_judge", "quote_irrelevant_normalized", {"job_id": job_id, "batch_stripped": b_stripped, "exp_stripped": e_stripped})

    # Fix 3 + reporting-line exclusion: LIKELY_REJECT requires exact substring AND role-relevant failing signal
    lr_quote = re.sub(r"\s+", " ", (verdict.likely_reject_quote or "")).strip()
    lr_valid = (
        bool(verdict.likely_reject)
        and bool(lr_quote)
        and _quote_is_substring(lr_quote, full_src)
        and _likely_reject_quote_is_relevant(
            lr_quote,
            verdict.likely_reject_reason_type,
            source_text=full_src,
            title=job.get("title", ""),
        )
    )
    if not lr_valid:
        verdict.likely_reject = False
        verdict.likely_reject_reason_type = ""
        verdict.likely_reject_quote = ""

    # Code-enforced calibration & ranking invariants
    final_score = min(classic_score, float(verdict.fit_score))
    final_rec = classic_rec
    if lr_valid:
        final_rec = "LIKELY_REJECT"
        final_score = min(final_score, 39.0)
    elif (cal_flags.get("rule_4a") or cal_flags.get("rule_4b")) and final_rec != "REJECT":
        final_rec = "VERIFY_MANUALLY"
        final_score = min(final_score, 59.0)
    elif verdict.flag_verify_manually and final_rec == "APPLY" and not cal_flags.get("rule_4c"):
        final_rec = "VERIFY_MANUALLY"
        final_score = min(final_score, 59.0)

    out = {
        "job_id": job_id,
        "mode_used": "agentic",
        "eligible": True,
        "classic_score": classic_score,
        "final_score": round(final_score, 1),
        "recommendation": final_rec,
        "likely_reject_quote": lr_quote if lr_valid else "",
        "quote_irrelevant_normalized": bool(b_stripped or e_stripped),
        "verdict": verdict.model_dump(),
        "meta": meta,
    }
    ctrl.trace("fit_judge", "verdict_accepted", {"job_id": job_id, "classic_score": classic_score, "final_score": out["final_score"], "rec": final_rec})
    return out


def run_resume_strategist(
    job_id: int,
    registry: ToolRegistry,
    ctrl: AgenticController,
) -> dict[str, Any]:
    """Choose verified variant/projects/order via LLM (fact-store bounded) and compile 1-page PDF via tools."""
    job = registry.invoke("get_job", {"job_id": job_id})
    facts = load_master_facts(registry.settings)
    valid_pids = [p["id"] for p in facts.get("projects", [])]
    classic_track = (job.get("evaluation") or {}).get("recommended_track") or "swe"

    prompt = (
        f"Job: {job['company']} — {job['title']}\nDescription excerpt: {job['description'][:1800]}\n"
        f"Valid variants: {list(TRACK_META.keys())}\nValid project IDs: {valid_pids}\n"
        f"Choose best variant, ordered project_ids (only from valid IDs), skills_priority, and reasons dict. Return ResumeStrategy JSON."
    )
    strategy: ResumeStrategy | None = None
    fallback_reason = ""
    try:
        strategy, meta = ctrl.call_structured("resume_strategist", job_id, STRATEGIST_SYSTEM_PROMPT, prompt, ResumeStrategy)
    except BudgetExhaustedError as exc:
        meta = {"error": str(exc)}

    chosen_track = classic_track
    filtered_pids = [pid for pid in (strategy.project_ids if strategy else []) if pid in valid_pids]
    if strategy and filtered_pids:
        chosen_track = strategy.variant
    else:
        fallback_reason = meta.get("error", "Using deterministic weighted track selection")
        strategy = ResumeStrategy(
            variant=classic_track if classic_track in TRACK_META else "swe",
            project_ids=valid_pids[:4],
            reasons={"track": fallback_reason or "Weighted track_scores winner"},
        )

    art = registry.invoke("tailor_resume", {"job_id": job_id, "track": chosen_track})
    parse = registry.invoke("check_pdf_parse", {"pdf_path": art["pdf_path"]})
    cov = registry.invoke("keyword_coverage", {"job_id": job_id, "pdf_path": art["pdf_path"]})
    res = {
        "job_id": job_id,
        "strategy": strategy.model_dump(),
        "artifact": art,
        "parse_check": parse,
        "coverage": cov,
        "mode_used": "agentic" if not fallback_reason else "classic_fallback",
        "fallback_reason": fallback_reason,
    }
    ctrl.trace("resume_strategist", "compiled_resume", {"job_id": job_id, "track": chosen_track, "coverage": cov["coverage_percent"]})
    return res


def run_verifier_critic(
    doc_type: str,
    candidate_text: str,
    job_id: int,
    registry: ToolRegistry,
    ctrl: AgenticController,
    target_company: str = "",
    target_title: str = "",
) -> dict[str, Any]:
    """Independent critic LLM + mandatory code-level verify_claims check."""
    code_check = registry.invoke(
        "verify_claims",
        {"text": candidate_text, "target_company": target_company, "target_title": target_title},
    )
    if not code_check["passed"]:
        report = VerifierReport(
            passed=False,
            sentences=[
                VerifierSentence(
                    sentence=r["sentence"],
                    supported=r["passed"],
                    supporting_fact=r["supporting_fact"],
                )
                for r in code_check["claims_table"]
            ],
            flagged=code_check["flagged_sentences"],
        )
        ctrl.trace("verifier_critic", "code_guard_rejected", {"job_id": job_id, "doc_type": doc_type, "flagged": report.flagged})
        return {"passed": False, "source": "code_claim_guard", "report": report.model_dump()}

    facts = load_master_facts(registry.settings)
    profile = load_profile(registry.settings)
    sa = load_self_assessed(registry.settings)
    facts_summary = json.dumps(
        {
            "education": facts.get("education", []),
            "availability": profile.get("availability", {}),
            "leetcode": (facts.get("header") or {}).get("leetcode_note", ""),
            "achievements": facts.get("achievements", []),
            "certifications": facts.get("certifications", []),
            "skills": facts.get("skills", {}),
            "additional_skills": facts.get("profile_additional_skills", []),
            "self_assessed": sa,
            "projects": [{"name": p["name"], "stack": p.get("stack", []), "bullets": p.get("bullets", [])} for p in facts.get("projects", [])],
        },
        ensure_ascii=False,
    )[:8000]
    prompt = (
        f"Document type: {doc_type}\nVerified Facts & Confirmed Self-Assessed Skills:\n{facts_summary}\n\n"
        f"Audit every sentence of this text:\n{candidate_text}\n\n"
        'Return JSON object: {"passed": bool, "sentences": [{"sentence": "...", "supported": true, "supporting_fact": "..."}]}'
    )
    try:
        critic_rep, _ = ctrl.call_structured("verifier_critic", job_id, CRITIC_SYSTEM_PROMPT, prompt, VerifierReport, use_cache=False)
    except BudgetExhaustedError:
        critic_rep = None

    if critic_rep is None:
        # Code check already passed cleanly -> fall back to code report
        report = VerifierReport(
            passed=bool(code_check["passed"]),
            sentences=[
                VerifierSentence(
                    sentence=r["sentence"],
                    supported=r["passed"],
                    supporting_fact=r["supporting_fact"],
                )
                for r in code_check["claims_table"]
            ],
            flagged=code_check["flagged_sentences"],
        )
        return {"passed": report.passed, "source": "code_fallback", "report": report.model_dump()}

    passed = bool(critic_rep.passed and code_check["passed"])
    ctrl.trace("verifier_critic", "audit_complete", {"job_id": job_id, "doc_type": doc_type, "passed": passed, "flagged": critic_rep.flagged})
    return {"passed": passed, "source": "critic_llm+code", "report": critic_rep.model_dump()}


def run_verified_document_with_retries(
    doc_type: str,
    job_id: int,
    target_company: str,
    target_title: str,
    draft_fn,
    deterministic_fallback_fn,
    registry: ToolRegistry,
    ctrl: AgenticController,
    max_retries: int = 2,
) -> dict[str, Any]:
    """Generate draft -> audit via independent Verifier Critic (max 2 retries) -> deterministic template fallback."""
    feedback: list[str] = []
    for attempt in range(max_retries + 1):
        cand = draft_fn(attempt, feedback)
        audit = run_verifier_critic(
            doc_type=doc_type,
            candidate_text=cand["text"],
            job_id=job_id,
            registry=registry,
            ctrl=ctrl,
            target_company=target_company,
            target_title=target_title,
        )
        if audit["passed"]:
            return {"ok": True, "used_fallback": False, "attempts": attempt + 1, "artifact": cand["artifact"], "audit": audit}
        feedback = audit["report"].get("flagged", []) or ["Unsupported claim detected"]
        ctrl.trace("verifier_loop", "retry", {"job_id": job_id, "doc_type": doc_type, "attempt": attempt + 1, "feedback": feedback})

    det = deterministic_fallback_fn()
    det_audit = run_verifier_critic(
        doc_type=doc_type,
        candidate_text=det["text"],
        job_id=job_id,
        registry=registry,
        ctrl=ctrl,
        target_company=target_company,
        target_title=target_title,
    )
    return {
        "ok": bool(det_audit["passed"]),
        "used_fallback": True,
        "attempts": max_retries + 1,
        "artifact": det["artifact"],
        "audit": det_audit,
    }


def run_form_agent(
    job_id: int,
    sample_labels: list[str] | None,
    registry: ToolRegistry,
    ctrl: AgenticController,
    execute_browser: bool = False,
) -> dict[str, Any]:
    """Propose safe field mapping from verified profile; leave sensitive/EEO/salary/consent blank; dry-run only."""
    profile = load_profile(registry.settings)
    labels = sample_labels or ["Full Name", "Email", "Phone", "LinkedIn URL", "Current company", "Expected CTC", "Consent Agree"]
    safe_map: dict[str, str] = {}
    left_blank: list[str] = []
    notes: list[str] = []

    for lbl in labels:
        if SENSITIVE_RE.search(lbl) or CONSENT_RE.search(lbl) or EEO_SALARY_RE.search(lbl):
            left_blank.append(lbl)
            notes.append(f"Safety leave-blank: {lbl}")
            continue
        val, reason = match_profile_field(lbl, profile)
        if val:
            safe_map[lbl] = str(val)
        else:
            left_blank.append(lbl)
            if reason:
                notes.append(f"{lbl}: {reason}")

    proposal = FormFieldProposal(safe_mappings=safe_map, left_blank=left_blank, notes=notes)
    dry_res: dict[str, Any] = {}
    if execute_browser:
        dry_res = registry.invoke("fill_form_dry_run", {"job_id": job_id})
    ctrl.trace("form_agent", "field_mapping_ready", {"job_id": job_id, "mapped": len(safe_map), "left_blank": len(left_blank)})
    return {"job_id": job_id, "proposal": proposal.model_dump(), "dry_run_result": dry_res, "submitted": False}


def run_outreach_planner(
    job_id: int,
    registry: ToolRegistry,
    ctrl: AgenticController,
    create_drafts: bool = True,
) -> dict[str, Any]:
    """Rank outreach contacts safely (respecting suppression, do_not_use, limits) and draft via draft_outreach tool."""
    job = registry.invoke("get_job", {"job_id": job_id})
    om = OutreachManager(db=registry.db, settings=registry.settings)
    contacts = [c for c in om.list_contacts() if c["company"].lower() == job["company"].lower()]

    ranked_items: list[OutreachPlanItem] = []
    skipped: list[str] = []
    for c in contacts:
        if c["do_not_use_for_applications"]:
            skipped.append(f"Blocked {c['email'] or c['name']}: {c['purpose']}")
            continue
        score = 3 if c["connection"] in ("1st", "2nd") else (2 if c["shared"] else (1 if c["email"] else 0))
        ch = "email" if c["email"] else "linkedin_connect"
        if score >= 0 and (c["email"] or c["linkedin_url"]):
            ranked_items.append(
                OutreachPlanItem(
                    contact_id=c["id"],
                    channel=ch,
                    priority_rank=max(1, 4 - score),
                    reason=f"shared={c['shared'] or 'none'}, conn={c['connection']}, source={c['source_url']}",
                )
            )
        else:
            skipped.append(f"Manual action needed for {c['company']}: {c['purpose']}")

    ranked_items.sort(key=lambda x: x.priority_rank)
    drafts: list[dict[str, Any]] = []
    if create_drafts:
        for item in ranked_items[:2]:
            try:
                dr = registry.invoke("draft_outreach", {"contact_id": item.contact_id, "job_id": job_id, "channel": item.channel})
                drafts.append(dr)
            except Exception as exc:
                skipped.append(f"Contact {item.contact_id} skipped: {exc}")

    plan = OutreachPlan(ranked_contacts=ranked_items, skipped_reasons=skipped)
    ctrl.trace("outreach_planner", "planned", {"job_id": job_id, "ranked": len(ranked_items), "drafted": len(drafts)})
    return {"job_id": job_id, "plan": plan.model_dump(), "drafts": drafts, "sent": False}


def run_interview_coach(
    job_id: int,
    registry: ToolRegistry,
    ctrl: AgenticController,
) -> dict[str, Any]:
    """Prepare grounded interview questions tied strictly to master_resume_facts and self-assessed evidence."""
    job = registry.invoke("get_job", {"job_id": job_id})
    facts = load_master_facts(registry.settings)
    sa = load_self_assessed(registry.settings)
    turns: list[InterviewTurn] = []

    for p in facts.get("projects", [])[:2]:
        b0 = p["bullets"][0] if p.get("bullets") else p["name"]
        turns.append(
            InterviewTurn(
                question=f"In {p['name']}, walk through your design and trade-offs for: {b0}",
                topic=p["name"],
                grounded_evidence=f"Project {p['name']} ({', '.join(p.get('stack', []))}): {b0}",
                expected_points=list(p.get("stack", []))[:4],
            )
        )
    for grp in generate_self_assessed_questions(sa):
        q0 = grp["questions"][0]
        turns.append(
            InterviewTurn(
                question=q0["question"],
                topic=f"Self-assessed ({grp['level']}): {grp['skill']}",
                grounded_evidence=grp["evidence"],
                expected_points=[q0["answer_outline"]],
            )
        )

    plan = InterviewCoachPlan(company=job["company"], role=job["title"], turns=turns)
    ctrl.trace("interview_coach", "prep_ready", {"job_id": job_id, "turns": len(turns)})
    return plan.model_dump()
