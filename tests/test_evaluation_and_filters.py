"""Tests for India-only eligibility, batch 2027 filtering, compensation parsing, scoring, and dedupe."""

from __future__ import annotations

from autointernship.agents.discovery import JobDiscoveryAgent, extract_internship_dates, extract_work_mode, parse_compensation
from autointernship.agents.evaluation import JobEvaluationAgent, evaluate_posting, recommend_track, score_tracks, select_employer_mix
from autointernship.config import load_filters, load_profile
from autointernship.models import JobEvaluation, JobPosting
from autointernship.utils.dedupe import is_near_duplicate, normalize_url


def _make_job(**kw) -> JobPosting:
    defaults = {
        "title": "AI/ML Engineering Intern",
        "company": "Sarvam AI",
        "location": "Bengaluru, India",
        "job_type": "internship",
        "description": "Work on Python, FastAPI, LLM, RAG, LangGraph, SQL. Open to 2027 batch.",
        "compensation_raw": "₹40,000/month",
        "compensation_inr_display": "₹40,000/month",
        "compensation_status": "ok",
        "apply_url": "https://jobs.ashbyhq.com/sarvam/123",
        "normalized_url": "jobs.ashbyhq.com/sarvam/123",
        "source": "ashby:sarvam",
        "company_tier": "startup",
        "ai_focus": True,
        "is_active": True,
        "suspicious_flags": [],
    }
    defaults.update(kw)
    return JobPosting(**defaults)


def test_india_only_eligibility_rejects_and_logs_exact_phrase(tmp_env):
    _, settings, _ = tmp_env
    profile = load_profile(settings)
    filters = load_filters(settings)

    cases = [
        ("US citizens only. Must be located in San Francisco.", "San Francisco, CA", "us citizens only"),
        ("Applicants must be authorized to work in the US without sponsorship.", "Remote", "must be authorized to work in the us"),
        ("Active security clearance required for this role.", "Hyderabad, India", "security clearance"),
        ("Limited to US-based students enrolled in an accredited US university.", "Remote - US", "limited to us-based students"),
    ]
    for desc, loc, expected_phrase in cases:
        ev = evaluate_posting(_make_job(description=desc, location=loc), profile, filters)
        assert ev["eligible"] is False
        assert ev["recommendation"] == "REJECT"
        assert any(expected_phrase in p.lower() for p in ev["exact_reject_phrases"])

    # Valid India and India-eligible remote cases
    for loc, desc in [
        ("Bengaluru, India", "Python, FastAPI, Generative AI, 2027 batch"),
        ("Hyderabad", "Backend Developer Intern with SQL and Docker"),
        ("Remote (Worldwide)", "Global remote internship open to India candidates, Python and LLMs"),
    ]:
        ev = evaluate_posting(_make_job(location=loc, description=desc), profile, filters)
        assert ev["eligible"] is True, f"Expected eligible for {loc}, got {ev['hard_reject_reasons']}"


def test_batch_and_experience_filtering(tmp_env):
    _, settings, _ = tmp_env
    profile = load_profile(settings)
    filters = load_filters(settings)

    # Reject wrong batch
    ev_2025 = evaluate_posting(
        _make_job(description="Only 2025 batch graduates may apply. Python and FastAPI."),
        profile,
        filters,
    )
    assert ev_2025["eligible"] is False

    # Accept 2026 or 2027 / freshers
    ev_2027 = evaluate_posting(
        _make_job(description="Open to 2026 or 2027 batch and freshers. Python and FastAPI."),
        profile,
        filters,
    )
    assert ev_2027["eligible"] is True

    # Reject 3+ years, minimum 2 years, and 5-8 years mandatory experience unless welcoming freshers/2027
    for exp_phrase in (
        "Requires 3+ years of software experience in Python and SQL.",
        "Minimum 2 years experience in backend development with FastAPI.",
        "5-8 years of relevant software engineering experience required.",
    ):
        ev_exp = evaluate_posting(
            _make_job(title="Backend Engineer", job_type="full_time", description=exp_phrase),
            profile,
            filters,
        )
        assert ev_exp["eligible"] is False
        assert ev_exp["match_score"] == 0.0

    # Reject senior/lead/staff/II+ titles (hard filter before scoring -> score must be 0.0)
    for senior_title in (
        "Senior Data Engineer",
        "Engineering Lead - DBA",
        "Software Development Engineer 2, API",
        "SDE-III",
        "SDE-2",
        "Engineer III",
        "Staff FullStack Engineer",
        "Agent Developer Test III",
    ):
        ev_sr = evaluate_posting(_make_job(title=senior_title, job_type="full_time"), profile, filters)
        assert ev_sr["eligible"] is False, f"Expected reject for {senior_title}"
        assert ev_sr["match_score"] == 0.0
        assert ev_sr["recommendation"] == "REJECT"

    # Valid entry-level roles must still pass
    for entry_title in (
        "SDE-1",
        "SDE I",
        "Associate Software Development Engineer",
        "Software Engineer (UI) - Winter Intern",
    ):
        ev_ok = evaluate_posting(
            _make_job(title=entry_title, job_type="internship" if "Intern" in entry_title else "full_time"),
            profile,
            filters,
        )
        assert ev_ok["eligible"] is True, f"Expected entry role {entry_title} to pass: {ev_ok['hard_reject_reasons']}"
        assert ev_ok["match_score"] > 0.0


def test_batch_evidence_and_verify_manually_flag(tmp_env):
    _, settings, _ = tmp_env
    profile = load_profile(settings)
    filters = load_filters(settings)

    ev_stated = evaluate_posting(
        _make_job(description="Python FastAPI RAG. 2027 graduates of Circuital branches only."),
        profile,
        filters,
    )
    assert ev_stated["verify_batch_manually"] is False
    assert "2027" in ev_stated["batch_evidence"]

    ev_unstated = evaluate_posting(
        _make_job(title="Python Developer", job_type="full_time", description="Build FastAPI REST APIs with SQL and Docker."),
        profile,
        filters,
    )
    assert ev_unstated["eligible"] is True
    assert ev_unstated["batch_evidence"] == "not stated"
    assert ev_unstated["verify_batch_manually"] is True
    assert ev_unstated["recommendation"] in ("VERIFY_MANUALLY", "SKIP")
    assert ev_unstated["match_score"] <= 64.0


def test_compensation_inr_usd_eur_and_unknown_pay(tmp_env):
    _, settings, _ = tmp_env
    profile = load_profile(settings)
    filters = load_filters(settings)

    _, disp_usd, st_usd = parse_compensation("$1000/month", "internship", filters)
    assert st_usd == "ok" and "₹85,000" in disp_usd

    _, disp_eur, st_eur = parse_compensation("€500/month", "internship", filters)
    assert st_eur == "ok" and "₹46,000" in disp_eur

    _, disp_stipend, st_stip = parse_compensation("Stipend: INR 35,000 per month", "internship", filters)
    assert st_stip == "ok" and "₹35,000" in disp_stipend

    raw_25k, disp_25k, st_25k = parse_compensation("₹25,000 per month", "internship", filters)
    assert raw_25k == "₹25,000 per month" and disp_25k == "₹25,000/month" and st_25k == "ok"

    raw_10k_mo, disp_10k_mo, st_10k_mo = parse_compensation("$10K per month", "internship", filters)
    assert raw_10k_mo == "$10K per month" and st_10k_mo == "ok" and "₹850,000/month" in disp_10k_mo

    raw_10k_unk, disp_10k_unk, st_10k_unk = parse_compensation("$10K", "internship", filters)
    assert raw_10k_unk == "$10K" and disp_10k_unk == "$10K (pay period unknown)" and st_10k_unk == "unknown"

    raw_6lpa, disp_6lpa, st_6lpa = parse_compensation("6 LPA", "full_time", filters)
    assert raw_6lpa == "6 LPA" and disp_6lpa == "₹6.0 LPA" and st_6lpa == "low"

    raw_25m, disp_25m, st_25m = parse_compensation("We raised $25M funding", "full_time", filters)
    assert (raw_25m, disp_25m, st_25m) == ("", "unknown", "unknown")

    _, disp_lpa, st_lpa = parse_compensation("CTC 12-15 LPA", "full_time", filters)
    assert st_lpa == "ok" and "LPA" in disp_lpa

    _, _, st_unpaid = parse_compensation("Unpaid internship", "internship", filters)
    assert st_unpaid == "unpaid"

    assert extract_work_mode("Bengaluru, India", "Available from Jan 2027 to May 2027 onsite (No remote options)") == "onsite"
    assert "Jan 2027 to May 2027" in extract_internship_dates("Available from Jan 2027 to May 2027 in Bangalore")

    # Missing pay is flagged as unknown, NOT rejected
    ev_unknown = evaluate_posting(
        _make_job(compensation_raw="", compensation_inr_display="unknown", compensation_status="unknown"),
        profile,
        filters,
    )
    assert ev_unknown["eligible"] is True
    assert ev_unknown["pay_flagged_unknown"] is True


def test_role_family_allowlist_employment_type_and_exclude_second_gate(tmp_env):
    _, settings, _ = tmp_env
    profile = load_profile(settings)
    filters = load_filters(settings)

    # Non-engineering roles rejected via allowlist/second gate even with "Trainee" or "Associate"
    for bad_title in (
        "Trainee - Recruitment Coordinator",
        "CST - Associate - Email CST",
        "Marketing Intern",
        "Business Development Trainee",
        "Account Executive",
        "area collections manager hyderabad -flows",
    ):
        ev_bad = evaluate_posting(
            _make_job(title=bad_title, description="Bengaluru, India. Open to 2027 batch freshers."),
            profile,
            filters,
        )
        assert ev_bad["eligible"] is False, f"Expected reject for {bad_title}"
        assert ev_bad["recommendation"] == "REJECT"
        assert ev_bad["match_score"] == 0.0

    # Contract / Contractor / Freelance / Consultant / Temporary roles must be rejected
    for contract_title in (
        "Gen AI Contractor",
        "Backend Software Engineer (Contract)",
        "Freelance Python Developer",
        "Technical Consultant - AI",
        "Temporary Software Engineer",
    ):
        ev_ctr = evaluate_posting(
            _make_job(title=contract_title, job_type="contract", description="Bengaluru, India. Python. 2027 batch."),
            profile,
            filters,
        )
        assert ev_ctr["eligible"] is False, f"Expected reject for {contract_title}"
        assert ev_ctr["recommendation"] == "REJECT"
        assert ev_ctr["match_score"] == 0.0

    # Valid technical roles must pass Gate 1 + Gate 2 + Employment Gate
    for ok_title in (
        "Software Engineer Intern",
        "Backend Developer",
        "AI Engineer Intern",
    ):
        ev_ok = evaluate_posting(
            _make_job(
                title=ok_title,
                job_type="internship" if "Intern" in ok_title else "full_time",
                description="Python, FastAPI, SQL, Docker, LLM. 2027 graduates.",
            ),
            profile,
            filters,
        )
        assert ev_ok["eligible"] is True, f"Expected pass for {ok_title}: {ev_ok['hard_reject_reasons']}"
        assert ev_ok["role_family_match"] is True


def test_employer_mix_and_dedupe(tmp_env):
    _, settings, db = tmp_env
    assert normalize_url("https://boards.greenhouse.io/acme/jobs/123?gh_src=abc&utm_source=x") == "boards.greenhouse.io/acme/jobs/123"
    assert is_near_duplicate("Acme AI", "Software Engineer Intern", "https://a.com/1", "Acme AI", "Software Engineer Internship", "https://b.com/2")

    # Employer mix 60/40 check when enough jobs exist
    pairs = []
    for i in range(10):
        tier = "startup" if i < 6 else "established"
        j = _make_job(id=i + 1, company=f"Co{i}", company_tier=tier, apply_url=f"https://ex.com/{i}", normalized_url=f"ex.com/{i}")
        e = JobEvaluation(job_id=i + 1, eligible=True, match_score=90 - i, recommendation="APPLY")
        pairs.append((j, e))
    picked = select_employer_mix(pairs, limit=5, startup_ratio=0.6)
    assert len(picked) == 5
    assert sum(1 for j, _ in picked if j.company_tier == "startup") == 3
    assert sum(1 for j, _ in picked if j.company_tier == "established") == 2

    # Run evaluation agent end-to-end in DB
    with db.session() as sess:
        sess.add(_make_job())
    res = JobEvaluationAgent(db=db, settings=settings).run()
    assert res.ok and res.data["evaluated"] == 1 and res.data["apply"] == 1


def test_weighted_track_selection_and_top3_storage(tmp_env):
    _, settings, db = tmp_env

    # 1. UI Winter Intern: UI in title + React/JS in JD must pick fullstack even when generative ai is mentioned
    ui_desc = (
        "About Company\nSecurity Cloud combining cyber resilience with generative AI.\n"
        "Required Qualifications\nBuild UI Infrastructure using React, JavaScript, TypeScript, HTML, CSS."
    )
    t_ui, scores_r, reason_r = score_tracks("Software Engineer (UI) - Winter Intern", ui_desc)
    assert t_ui == "fullstack" and len(scores_r["top_3"]) == 3 and reason_r

    # 2. Associate SDE with Python / REST APIs must choose backend
    be_desc = (
        "Responsibilities\nImplement REST APIs and data pipelines with Python, SQL, and REST APIs integrations."
    )
    assert recommend_track("Associate SDE", be_desc) == "backend"

    # 3. AI Engineer Intern must choose aiml or genai
    assert recommend_track("AI Engineer Intern", "Build LLMs, RAG, and machine learning models with Python.") in ("aiml", "genai")

    # 4. Full Stack Developer must choose fullstack
    assert recommend_track("Full Stack Developer", "Work on Python FastAPI backend and React frontend.") == "fullstack"

    # Verify top 3 scores & reason are saved in JobEvaluation
    with db.session() as sess:
        j = _make_job(title="Software Engineer (UI) - Winter Intern", description=ui_desc + " Open to 2027 batch.", apply_url="https://ex.com/demo-ui", normalized_url="ex.com/demo-ui")
        sess.add(j)
        sess.flush()
        jid = j.id
    JobEvaluationAgent(db=db, settings=settings).run(job_ids=[jid], reevaluate=True)
    with db.session() as sess:
        ev = sess.query(JobEvaluation).filter_by(job_id=jid).first()
        assert ev.recommended_track == "fullstack"
        assert len(ev.track_scores.get("top_3", [])) == 3
        assert "fullstack" in ev.track_reason
