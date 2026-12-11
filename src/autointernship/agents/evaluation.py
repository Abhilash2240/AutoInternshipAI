"""Agent 2: Job Evaluation and Matching Agent (Hard filters BEFORE scoring, seniority/exp/batch/India-only)."""

from __future__ import annotations

import re
from typing import Any

from sqlalchemy import select

from autointernship.agents.base import AgentResult, BaseAgent
from autointernship.models import JobEvaluation, JobPosting, utcnow

# Matches "3+ years", "minimum 2 years", "at least 2 years", "5-8 years", "2+ yrs"
YEARS_EXP_RE = re.compile(
    r"(?:\b(?:minimum|min\.?|at least)\s+)?(\d+)\s*(?:\+|(?:-|to|–)\s*(\d+))?\s*(?:\+\s*)?(?:years?|yrs?)\b(?:\s+of\b)?",
    re.I,
)
EXP_RANGE_EXCEEDS_RE = re.compile(r"\b1\s*(?:-|to|–)\s*(?:[3-9]|1\d)\s*(?:\+\s*)?(?:years?|yrs?)\b", re.I)
PURSUING_DEGREE_RE = re.compile(
    r"\bpursuing\b[^.\n]{0,60}\b(?:b\.?e|b\.?tech|bachelor(?:'?s)?|master(?:'?s)?|degree|computer science|cse)\b",
    re.I,
)
FRESH_OPEN_RE = re.compile(
    r"\b(fresher|freshers|fresh graduate|new grad|0\s*-\s*\d+\s*years|entry[- ]level|intern|internship|2027|2026 or 2027|any batch)\b",
    re.I,
)
BATCH_ONLY_RE = re.compile(r"\b(202[0-9])\b")
BATCH_EVIDENCE_RE = re.compile(
    r"[^.\n]{0,80}\b(?:2027|2026\s*(?:/|or|,|-)\s*2027|freshers?|fresh\s+graduates?|new\s+grads?|any\s+batch|currently\s+pursuing\s+(?:a\s+)?bachelor|final[- ]year\s+(?:student|undergraduate)|class\s+of\s+2027)\b[^.\n]{0,80}",
    re.I,
)

# Seniority exclusions: Staff, Principal, Lead, Manager, Architect, Director, Head, VP, Senior, Sr., and level II/III/IV/2/3/4
SENIOR_TITLE_RE = re.compile(
    r"\b(senior|sr\.?|staff|principal|lead|manager|architect|director|head|vp|vice president)\b"
    r"|\b(?:sde|software\s+(?:development\s+)?engineer|engineer|developer|dev|test|qa|sdet|analyst|scientist|level|l)\s*[-–:/]?\s*(?:ii|iii|iv|2|3|4)\b"
    r"|\b(?:ii|iii|iv)\b",
    re.I,
)
ENTRY_ALLOWED_RE = re.compile(r"\b(intern|internship|fresher|new grad|entry[- ]level|associate|sde[- ]?1|sde[- ]?i|level[- ]?1|junior|jr\.?)\b", re.I)

DEFAULT_ALLOW_FAMILIES = [
    "software", "sde", "backend", "back-end", "python", "full stack", "fullstack", "full-stack",
    "ai", "ml", "machine learning", "generative ai", "genai", "llm", "agent", "agentic",
    "data engineer", "developer", "engineer", "rag",
]
DEFAULT_TECH_WORDS = DEFAULT_ALLOW_FAMILIES + ["engineering", "tech", "technology", "platform", "cloud", "devops", "frontend", "front-end", "data"]


def _token_in_text(token: str, text_low: str) -> bool:
    t = token.strip().lower()
    if not t:
        return False
    return bool(re.search(r"(?<![a-z0-9])" + re.escape(t) + r"(?![a-z0-9])", text_low))


TRACK_KEYWORDS: dict[str, list[str]] = {
    "ai_evaluation_content": [
        "content quality", "ai evaluation", "output validation", "rlhf", "data annotation",
        "annotation", "evaluation rubric", "prompt evaluation", "human evaluation", "fact verification",
    ],
    "fullstack": [
        "full stack", "fullstack", "full-stack", "frontend", "front-end", "front end",
        "ui", "user interface", "ui infrastructure", "react", "javascript", "typescript",
        "html", "css", "next.js", "vue", "angular", "react native",
    ],
    "backend": [
        "backend", "back-end", "rest api", "rest apis", "apis", "api", "fastapi", "django",
        "flask", "microservices", "distributed systems", "database", "databases", "sql",
        "postgresql", "mysql", "redis", "etl", "data pipeline", "data pipelines",
        "data extraction", "integrations", "concurrency", "sde",
    ],
    "genai": [
        "generative ai", "genai", "llm", "llms", "large language model", "agentic",
        "ai agent", "ai agents", "rag", "retrieval augmented", "langgraph", "langchain",
        "prompt engineering", "vector database", "browser-use", "ai engineer",
    ],
    "aiml": [
        "machine learning", "ml engineer", "ai/ml", "ai engineer", "deep learning",
        "nlp", "computer vision", "mlops", "mlflow", "drift", "pytorch", "tensorflow",
        "scikit-learn", "model evaluation", "embeddings",
    ],
    "python": [
        "python", "python developer", "python engineer", "pytest", "sqlalchemy",
        "alembic", "pydantic", "asyncio", "pandas", "numpy", "scripting",
    ],
    "swe": [
        "software engineer", "software development engineer", "sde", "dsa",
        "data structures", "algorithms", "object-oriented", "oop", "system design", "c++", "java",
    ],
}
_REQ_SEC_RE = re.compile(r"\b(required|must have|qualifications|what you['’]ll bring|responsibilities|what you['’]ll own|minimum|skills)\b", re.I)
_NICE_SEC_RE = re.compile(r"\b(nice to have|preferred|bonus|plus|optional|good to have|about company|about us)\b", re.I)


def _kw_count(kw: str, text_low: str) -> int:
    if not kw or kw not in text_low:
        return 0
    return len(re.findall(r"(?<![a-z0-9])" + re.escape(kw) + r"(?![a-z0-9])", text_low))


def score_tracks(title: str, description: str) -> tuple[str, dict[str, Any], str]:
    """Score every track: 3x title weight, section weights (1.5x required, 1.0x general, 0.5x nice-to-have), frequency count."""
    title_low = (title or "").lower()
    desc_sections: list[tuple[float, str]] = []
    cur_weight = 1.0
    for line in (description or "").splitlines():
        ln = line.strip().lower()
        if not ln:
            continue
        if _NICE_SEC_RE.search(ln[:70]):
            cur_weight = 0.5
        elif _REQ_SEC_RE.search(ln[:70]):
            cur_weight = 1.5
        desc_sections.append((cur_weight, ln))

    scores: dict[str, float] = {}
    top_hits: dict[str, list[str]] = {}
    for track_name, kws in TRACK_KEYWORDS.items():
        total = 0.0
        hits: list[tuple[float, str]] = []
        for kw in kws:
            t_cnt = _kw_count(kw, title_low)
            if t_cnt:
                pts = 3.0 * t_cnt
                total += pts
                hits.append((pts, f"title:{kw}x{t_cnt}"))
            d_pts = 0.0
            d_cnt = 0
            for w, sec_line in desc_sections:
                c = _kw_count(kw, sec_line)
                if c:
                    d_cnt += c
                    d_pts += w * c
            if d_pts:
                total += d_pts
                hits.append((d_pts, f"{kw}({d_cnt})"))
        scores[track_name] = round(total, 2)
        hits.sort(reverse=True)
        top_hits[track_name] = [h for _, h in hits[:4]]

    # Deterministic tie-break prefers specific engineering tracks over generic swe
    priority = ("fullstack", "backend", "genai", "aiml", "python", "ai_evaluation_content", "swe")
    ranked = sorted(scores.items(), key=lambda kv: (kv[1], -priority.index(kv[0])), reverse=True)
    best_track, best_score = ranked[0]
    if best_score <= 0.0:
        best_track = "swe"
    top_3 = [{"track": t, "score": sc, "matches": top_hits[t]} for t, sc in ranked[:3]]
    reason = f"Selected '{best_track}' (score={scores[best_track]}): {', '.join(top_hits[best_track]) or 'default engineering track'}"
    return best_track, {"top_3": top_3, "all": scores}, reason[:395]


def recommend_track(title: str, description: str) -> str:
    best, _, _ = score_tracks(title, description)
    return best


def extract_batch_evidence(title: str, description: str) -> tuple[str, bool]:
    """Return (exact_phrase_or_not_stated, explicit_2027_or_fresher_ok)."""
    combined = f"{title}\n{description}"
    m = BATCH_EVIDENCE_RE.search(combined)
    if m:
        phrase = re.sub(r"\s+", " ", m.group(0)).strip(" .,-:")
        return (phrase[:250], True)
    return ("not stated", False)


def check_india_eligibility(location: str, description: str, filters: dict[str, Any]) -> tuple[bool, list[str], list[str]]:
    """Mandatory India-only eligibility filter. Returns (eligible, reasons, exact_phrases)."""
    cfg = filters.get("india_only_eligibility", {})
    reject_phrases = cfg.get("reject_phrases", [])
    india_markers = cfg.get("india_or_worldwide_remote_markers", ["india", "worldwide", "global", "anywhere"])
    indian_cities = [c.lower() for c in filters.get("locations", {}).get("preferred_cities", [])]

    combined = f"{location}\n{description}".lower()
    exact_hits: list[str] = []
    for phrase in reject_phrases:
        p = phrase.lower()
        if p in combined and re.search(r"(?<![a-z0-9])" + re.escape(p) + r"(?![a-z0-9])", combined):
            exact_hits.append(phrase)

    if exact_hits:
        return (False, ["Non-India work authorization / location restriction"], exact_hits)

    loc_low = (location or "").lower()
    foreign_loc_re = re.compile(
        r"\b(united states|usa|u\.s\.|canada|united kingdom|uk|london|berlin|germany|france|paris|san francisco|"
        r"new york|seattle|austin|boston|chicago|california|texas|singapore|australia|sydney|tokyo|dublin|toronto|"
        r"vancouver|amsterdam|europe|emea|latam|us only|north america)\b",
        re.I,
    )
    has_india_city = any(c in loc_low for c in indian_cities) or "india" in loc_low
    is_remote = "remote" in loc_low
    has_worldwide = any(m in loc_low for m in india_markers) or any(
        m in description.lower()[:600] for m in ("remote - global", "remote (global)", "work from anywhere", "anywhere in india", "india remote")
    )

    if is_remote:
        if has_india_city or has_worldwide:
            return (True, [], [])
        if foreign_loc_re.search(loc_low):
            m = foreign_loc_re.search(loc_low)
            return (False, ["Remote role restricted to non-India region"], [m.group(0) if m else location])
        return (False, ["Remote role does not explicitly allow India or worldwide candidates"], [location or "Remote (region unspecified)"])

    if has_india_city:
        return (True, [], [])

    if foreign_loc_re.search(loc_low):
        m = foreign_loc_re.search(loc_low)
        return (False, ["Location is outside India"], [m.group(0) if m else location])

    if not loc_low.strip():
        return (False, ["Location missing and India eligibility not confirmed"], ["empty location"])

    return (False, ["Location is not in target Indian cities or India-eligible remote"], [location])


def evaluate_posting(job: JobPosting, profile: dict[str, Any], filters: dict[str, Any]) -> dict[str, Any]:
    """Run ALL hard filters BEFORE scoring; rejected jobs always receive match_score=0.0."""
    reject_reasons: list[str] = []
    exact_phrases: list[str] = []

    title_low = (job.title or "").lower()
    desc_low = (job.description or "").lower()
    combined = f"{job.title}\n{job.location}\n{job.description}".lower()

    # --- HARD FILTER 0: Active & non-suspicious ---
    if not job.is_active:
        reject_reasons.append("Posting is closed or inactive")
        exact_phrases.append("inactive")
    if job.suspicious_flags:
        reject_reasons.append("Suspicious listing flags detected")
        exact_phrases.extend(job.suspicious_flags)

    # --- HARD FILTER 1A: Role-family allowlist gate ---
    roles_cfg = filters.get("roles", {})
    allow_families = roles_cfg.get("allow_title_families", DEFAULT_ALLOW_FAMILIES)
    tech_words = roles_cfg.get("tech_words_for_intern_trainee", DEFAULT_TECH_WORDS)
    has_family = any(_token_in_text(fam, title_low) for fam in allow_families)
    is_intern_trainee = bool(re.search(r"\b(intern|internship|trainee|co-?op)\b", title_low))
    has_tech_word = any(_token_in_text(w, title_low) for w in tech_words)
    role_family_match = has_family or (is_intern_trainee and has_tech_word)
    if not role_family_match:
        reject_reasons.append("Title outside target technical role families")
        exact_phrases.append((job.title or "")[:120])

    # --- HARD FILTER 1B: Excluded non-engineering roles (second gate) ---
    for ex in roles_cfg.get("exclude_roles", []):
        if _token_in_text(ex, title_low):
            reject_reasons.append(f"Excluded non-engineering role ({ex.strip()})")
            exact_phrases.append(ex.strip())
            break

    # --- HARD FILTER 1C: Employment-type gate (only Internship, technical Trainee, and Full-time pass) ---
    emp_cfg = filters.get("employment_types", {})
    allowed_emp = {a.lower() for a in emp_cfg.get("allowed", ["internship", "trainee", "full_time"])}
    emp_exclude = emp_cfg.get("exclude_keywords", ["contract", "contractor", "freelance", "consultant", "temporary"])
    emp_rejected = False
    jtype_low = (job.job_type or "unknown").lower()
    if jtype_low not in (allowed_emp | {"unknown"}):
        reject_reasons.append(f"Excluded employment type ({jtype_low})")
        exact_phrases.append(jtype_low)
        emp_rejected = True
    if not emp_rejected:
        for kw in emp_exclude:
            if _token_in_text(kw, title_low):
                reject_reasons.append(f"Excluded employment type ({kw})")
                exact_phrases.append(kw)
                emp_rejected = True
                break
    if not emp_rejected:
        m_emp = re.search(
            r"\b(?:employment\s+type|job\s+type)\s*[:\-]\s*(contract|contractor|freelance|consultant|temporary)\b"
            r"|\b(?:\d+[- ]month\s+contract|fixed[- ]term\s+contract|contract\s+(?:position|role|engagement))\b",
            desc_low[:1200],
        )
        if m_emp:
            phrase = m_emp.group(0).strip()
            reject_reasons.append(f"Excluded contract/temporary engagement ({phrase})")
            exact_phrases.append(phrase)

    # --- HARD FILTER 2: Seniority / level markers II+ ---
    sm = SENIOR_TITLE_RE.search(title_low)
    if sm and not re.search(r"\b(intern|internship)\b", title_low):
        reject_reasons.append(f"Seniority / level II+ title excluded ({sm.group(0).strip()})")
        exact_phrases.append(sm.group(0).strip())

    # --- HARD FILTER 3: India-only eligibility (mandatory) ---
    india_ok, india_reasons, india_phrases = check_india_eligibility(job.location, job.description, filters)
    if not india_ok:
        reject_reasons.extend(india_reasons)
        exact_phrases.extend(india_phrases)

    # --- HARD FILTER 4: Batch eligibility (2027) ---
    batch_cfg = filters.get("batch_eligibility", {})
    target_year = str(batch_cfg.get("target_grad_year", 2027))
    batch_context = re.findall(r"[^.\n]*(?:batch|graduat|class of|passout|passing year)[^.\n]*", combined)
    for sent in batch_context:
        years = set(BATCH_ONLY_RE.findall(sent))
        if years and target_year not in years and not any(p in sent for p in ("any batch", "fresher", "freshers")):
            reject_reasons.append(f"Batch eligibility excludes {target_year}")
            exact_phrases.append(sent.strip()[:120])
            break

    # --- HARD FILTER 5: Experience >= max_required_experience_years ---
    max_exp = int(batch_cfg.get("max_required_experience_years", 2))
    exp_found = job.experience_required or ""
    if not re.search(r"\b(intern|internship)\b", title_low):
        for m in YEARS_EXP_RE.finditer(desc_low):
            min_yrs = int(m.group(1))
            if not exp_found:
                exp_found = m.group(0).strip()
            if min_yrs >= max_exp and not FRESH_OPEN_RE.search(combined):
                reject_reasons.append(f"Requires {min_yrs}+ years experience and not open to freshers/2027 grads")
                exact_phrases.append(m.group(0).strip())
                break

    # --- HARD FILTER 6: Compensation ---
    comp_cfg = filters.get("compensation", {})
    if comp_cfg.get("exclude_unpaid", True) and job.compensation_status == "unpaid":
        reject_reasons.append("Unpaid internship excluded")
        exact_phrases.append(job.compensation_raw or "unpaid")
    elif job.compensation_status == "low":
        reject_reasons.append(f"Compensation below preferred threshold ({job.compensation_inr_display})")
        exact_phrases.append(job.compensation_raw or job.compensation_inr_display)

    batch_evidence, batch_explicit = extract_batch_evidence(job.title or "", job.description or "")
    is_intern_role = (jtype_low == "internship") or bool(re.search(r"\b(intern|internship)\b", title_low))
    has_grad_year = bool(re.search(r"\b202[5-9]\b", combined))
    # Rule 4a (full-time ONLY): "freshers" without explicit graduation year -> VERIFY_MANUALLY ("start date and batch not stated")
    rule_4a = (not is_intern_role) and bool(re.search(r"\bfreshers?\b", combined)) and (not has_grad_year)
    # Rule 4b: min=1 year and max>=3 years range (e.g., "1-3 years") -> VERIFY_MANUALLY ("range exceeds fresher level")
    rule_4b = bool(EXP_RANGE_EXCEEDS_RE.search(desc_low))
    # Rule 4c: internships stating "pursuing B.E/B.Tech/degree" with no grad year -> APPLY eligible ("batch not stated")
    m_pursuing = PURSUING_DEGREE_RE.search(desc_low) if is_intern_role else None
    rule_4c = bool(is_intern_role and m_pursuing and (not has_grad_year))

    if rule_4a:
        batch_explicit = False
        batch_evidence = "freshers stated — start date and batch not stated"
    elif rule_4c and m_pursuing:
        batch_explicit = True
        batch_evidence = f"{re.sub(r'\\s+', ' ', m_pursuing.group(0)).strip()} (batch not stated)"

    best_track, track_scores, track_reason = score_tracks(job.title or "", job.description or "")
    pay_flagged_unknown = job.compensation_status == "unknown"
    eligible = len(reject_reasons) == 0

    # --- STOP BEFORE SCORING IF ANY HARD FILTER FAILED ---
    if not eligible:
        return {
            "eligible": False,
            "hard_reject_reasons": reject_reasons,
            "exact_reject_phrases": exact_phrases,
            "match_score": 0.0,
            "recommendation": "REJECT",
            "reasons": [f"Rejected by hard filter: {'; '.join(reject_reasons)}"],
            "missing_skills": [],
            "matched_keywords": [],
            "recommended_track": best_track,
            "track_scores": track_scores,
            "track_reason": track_reason,
            "pay_flagged_unknown": pay_flagged_unknown,
            "batch_evidence": batch_evidence,
            "verify_batch_manually": False,
            "role_family_match": role_family_match,
            "score_breakdown": {
                "role_fit": 0.0,
                "skills": 0.0,
                "experience": 0.0,
                "location": 0.0,
                "pay": 0.0,
                "batch": 0.0,
                "ai_startup": 0.0,
            },
        }

    # --- SCORING (ONLY FOR JOBS PASSING ALL HARD FILTERS) ---
    skills = [s.lower() for s in profile.get("skills", [])]
    matched_keywords: list[str] = []
    missing_skills: list[str] = []
    for sk in skills:
        if sk in combined and re.search(r"(?<![a-z0-9])" + re.escape(sk) + r"(?![a-z0-9])", combined):
            matched_keywords.append(sk)

    common_tech = [
        "python", "sql", "java", "javascript", "typescript", "fastapi", "django", "flask",
        "react", "node.js", "docker", "kubernetes", "aws", "azure", "gcp", "pytorch",
        "tensorflow", "langgraph", "langchain", "rag", "llm", "generative ai", "postgresql",
        "mongodb", "redis", "playwright", "pytest", "git", "rest api", "machine learning",
    ]
    for tech in common_tech:
        if tech in desc_low and re.search(r"(?<![a-z0-9])" + re.escape(tech) + r"(?![a-z0-9])", desc_low):
            if tech not in matched_keywords and tech not in skills:
                missing_skills.append(tech)

    reasons: list[str] = []
    breakdown = {"role_fit": 0.0, "skills": 0.0, "experience": 0.0, "location": 0.0, "pay": 0.0, "batch": 0.0, "ai_startup": 0.0}

    # 1. Role fit (up to 25)
    target_roles = [r.lower() for r in filters.get("roles", {}).get("target_roles", [])]
    if any(r in title_low for r in target_roles) or any(
        k in title_low for k in ("software", "sde", "backend", "python", "ai", "ml", "genai", "agent", "full stack", "data engineer")
    ):
        breakdown["role_fit"] = 25.0
        reasons.append(f"Target role match: {job.title}")
    elif "developer" in title_low or "engineer" in title_low:
        breakdown["role_fit"] = 15.0
        reasons.append(f"Adjacent engineering role: {job.title}")

    # 2. Skills overlap (up to 35)
    breakdown["skills"] = round(min(35.0, len(matched_keywords) * 4.5), 1)
    if matched_keywords:
        reasons.append(f"Matched skills ({len(matched_keywords)}): {', '.join(matched_keywords[:8])}")

    # 3. Experience & entry-level signal (up to 10)
    if ENTRY_ALLOWED_RE.search(title_low) or FRESH_OPEN_RE.search(combined):
        breakdown["experience"] = 10.0
        reasons.append("Entry-level / intern / fresher friendly")
    else:
        breakdown["experience"] = 5.0

    # 4. Location (up to 10)
    pref_cities = [c.lower() for c in filters.get("locations", {}).get("preferred_cities", [])]
    if any(c in (job.location or "").lower() for c in pref_cities):
        breakdown["location"] = 10.0
        reasons.append(f"Preferred India location: {job.location}")
    elif "remote" in (job.location or "").lower():
        breakdown["location"] = 8.0
        reasons.append(f"India-eligible remote: {job.location}")

    # 5. Pay (up to 5)
    if job.compensation_status == "ok":
        breakdown["pay"] = 5.0
        reasons.append(f"Compensation meets threshold: {job.compensation_inr_display}")
    elif pay_flagged_unknown:
        reasons.append("Pay not listed (flagged as unknown, not rejected)")

    # 6. Batch evidence (up to 5)
    verify_batch_manually = (not batch_explicit) or rule_4a
    if rule_4a:
        reasons.append("start date and batch not stated")
    elif rule_4c:
        breakdown["batch"] = 5.0
        reasons.append("batch not stated (internship open to pursuing degree)")
    elif batch_explicit:
        breakdown["batch"] = 5.0
        reasons.append(f"Batch eligibility confirmed: {batch_evidence}")
    else:
        reasons.append("Batch eligibility not stated — verify manually")

    if rule_4b:
        reasons.append("range exceeds fresher level")

    # 7. AI / Startup bonus (up to 10)
    ai_kws = filters.get("employer_mix", {}).get("ai_focus_keywords", [])
    is_ai = job.ai_focus or any(k in combined for k in ai_kws)
    if is_ai and job.company_tier == "startup":
        breakdown["ai_startup"] = 10.0
        reasons.append("AI startup priority")
    elif is_ai:
        breakdown["ai_startup"] = 7.0
        reasons.append("AI/GenAI engineering focus")
    elif job.company_tier == "startup":
        breakdown["ai_startup"] = 5.0
        reasons.append("Startup employer")

    score = round(min(100.0, sum(breakdown.values())), 1)
    min_apply = float(filters.get("scoring", {}).get("min_apply_score", 60.0))

    # Roles that do not state batch or fresher eligibility (or fail 4a / 4b) cannot receive top APPLY auto-rank
    if rule_4b:
        score = min(score, max(59.0, min_apply - 1.0))
        rec = "VERIFY_MANUALLY"
    elif verify_batch_manually:
        score = min(score, max(59.0, min_apply - 1.0))
        rec = "VERIFY_MANUALLY" if score >= 45.0 else "SKIP"
    elif score >= min_apply:
        rec = "APPLY"
    elif score >= 45.0:
        rec = "MAYBE"
    else:
        rec = "SKIP"

    return {
        "eligible": True,
        "hard_reject_reasons": [],
        "exact_reject_phrases": [],
        "match_score": score,
        "recommendation": rec,
        "reasons": reasons,
        "missing_skills": missing_skills[:12],
        "matched_keywords": matched_keywords[:15],
        "recommended_track": best_track,
        "track_scores": track_scores,
        "track_reason": track_reason,
        "pay_flagged_unknown": pay_flagged_unknown,
        "batch_evidence": batch_evidence,
        "verify_batch_manually": verify_batch_manually,
        "role_family_match": role_family_match,
        "calibration_flags": {"rule_4a": rule_4a, "rule_4b": rule_4b, "rule_4c": rule_4c},
        "score_breakdown": breakdown,
    }


def select_employer_mix(
    evals: list[tuple[JobPosting, JobEvaluation]],
    limit: int = 20,
    startup_ratio: float = 0.6,
) -> list[tuple[JobPosting, JobEvaluation]]:
    """Order qualifying jobs targeting ~60% startups / ~40% established without lowering quality/eligibility."""
    qualifying = [
        (j, e)
        for j, e in evals
        if e.eligible and e.recommendation in ("APPLY", "MAYBE", "VERIFY_MANUALLY")
    ]
    qualifying.sort(key=lambda x: (x[1].recommendation == "APPLY", x[1].match_score), reverse=True)
    if len(qualifying) <= limit:
        return qualifying

    startups = [x for x in qualifying if x[0].company_tier == "startup"]
    established = [x for x in qualifying if x[0].company_tier != "startup"]
    target_startups = round(limit * startup_ratio)
    target_est = limit - target_startups

    picked = startups[:target_startups] + established[:target_est]
    if len(picked) < limit:
        used_ids = {j.id for j, _ in picked}
        rest = [x for x in qualifying if x[0].id not in used_ids]
        picked.extend(rest[: limit - len(picked)])
    picked.sort(key=lambda x: (x[1].recommendation == "APPLY", x[1].match_score), reverse=True)
    return picked[:limit]


class JobEvaluationAgent(BaseAgent):
    name = "evaluation"

    def run(self, job_ids: list[int] | None = None, reevaluate: bool = False, use_llm: bool = False) -> AgentResult:
        profile = self.profile()
        filters = self.filters()
        evaluated_count = 0
        rejected_count = 0
        apply_count = 0
        maybe_count = 0
        verify_count = 0
        results_summary: list[dict[str, Any]] = []

        with self.db.session() as sess:
            stmt = select(JobPosting)
            if job_ids:
                stmt = stmt.where(JobPosting.id.in_(job_ids))
            jobs = sess.execute(stmt).scalars().all()

            for job in jobs:
                existing_eval = sess.execute(select(JobEvaluation).where(JobEvaluation.job_id == job.id)).scalar_one_or_none()
                if existing_eval and not reevaluate:
                    continue

                ev = evaluate_posting(job, profile, filters)
                if use_llm and ev["eligible"] and ev["match_score"] >= 50.0:
                    cand_name = profile.get("fullName") or "Candidate"
                    top_skills = ", ".join((profile.get("skills") or ["Python", "SQL"])[:6])
                    llm_resp = self.llm.generate(
                        f"Briefly list 2 concrete fit reasons for candidate {cand_name} ({top_skills}) "
                        f"applying to {job.title} at {job.company}. Return JSON: {{\"reasons\": [\"...\"]}}",
                        expect_json=True,
                    )
                    if llm_resp.ok and isinstance(llm_resp.data, dict) and llm_resp.data.get("reasons"):
                        ev["reasons"] = ev["reasons"] + [str(r) for r in llm_resp.data["reasons"][:2]]

                db_fields = {k: v for k, v in ev.items() if hasattr(JobEvaluation, k)}
                if existing_eval:
                    for k, v in db_fields.items():
                        setattr(existing_eval, k, v)
                    existing_eval.evaluated_at = utcnow()
                else:
                    sess.add(JobEvaluation(job_id=job.id, **db_fields))

                evaluated_count += 1
                if not ev["eligible"]:
                    rejected_count += 1
                elif ev["recommendation"] == "APPLY":
                    apply_count += 1
                elif ev["recommendation"] == "MAYBE":
                    maybe_count += 1
                elif ev["recommendation"] == "VERIFY_MANUALLY":
                    verify_count += 1

                results_summary.append(
                    {
                        "job_id": job.id,
                        "company": job.company,
                        "title": job.title,
                        "eligible": ev["eligible"],
                        "score": ev["match_score"],
                        "recommendation": ev["recommendation"],
                        "batch_evidence": ev["batch_evidence"],
                        "score_breakdown": ev["score_breakdown"],
                        "exact_reject_phrases": ev["exact_reject_phrases"],
                    }
                )

        return AgentResult(
            agent=self.name,
            ok=True,
            summary=(
                f"Evaluated {evaluated_count} jobs: {apply_count} APPLY, {maybe_count} MAYBE, "
                f"{verify_count} VERIFY_MANUALLY, {rejected_count} REJECT."
            ),
            data={
                "evaluated": evaluated_count,
                "apply": apply_count,
                "maybe": maybe_count,
                "verify_manually": verify_count,
                "rejected": rejected_count,
                "results": results_summary[:50],
            },
        )
