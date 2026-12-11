"""Tests for Outreach, Referral Routes, Find-People Links, Strict Linter, Discipline Limits, and Gmail Compose-Only Scope."""

from __future__ import annotations

import datetime as dt
from pathlib import Path

import pytest

from autointernship.agents.outreach import (
    GMAIL_SCOPES,
    OutreachManager,
    assert_url_fetch_permitted,
    build_find_people_links,
    check_outreach_eligibility,
    fetch_permitted_page_contacts,
    lint_outreach_draft,
)
from autointernship.config import load_master_facts, load_profile
from autointernship.models import JobEvaluation, JobPosting


def _seed_jobs(db):
    with db.session() as sess:
        j_ok = JobPosting(
            title="Associate Software Development Engineer (SDE) Intern",
            company="DemoData Co",
            location="Bangalore, India (onsite)",
            job_type="internship",
            description="REST APIs, Python, Java, data pipelines. Freshers with experience in software development, B Tech in Computer Science.",
            apply_url="https://jobs.lever.co/demodata/11111111-1111-1111-1111-111111111111",
            normalized_url="jobs.lever.co/demodata/11111111-1111-1111-1111-111111111111",
            source="lever:demodata",
            is_active=True,
        )
        j_unverified = JobPosting(
            title="Backend Interns",
            company="DemoCloud AI",
            location="India",
            job_type="unknown",
            description="Build gRPC, REST API servers in Python. Open to engineering undergraduates.",
            apply_url="https://boards.greenhouse.io/democloud/jobs/2001",
            normalized_url="boards.greenhouse.io/democloud/jobs/2001",
            source="greenhouse:democloud",
            is_active=True,
        )
        sess.add_all([j_ok, j_unverified])
        sess.flush()
        sess.add(JobEvaluation(job_id=j_ok.id, eligible=True, recommendation="APPLY", match_score=68.5, batch_evidence="Freshers with experience in software development"))
        sess.add(JobEvaluation(job_id=j_unverified.id, eligible=True, recommendation="VERIFY_MANUALLY", match_score=59.0, batch_evidence="not stated", verify_batch_manually=True))
        return j_ok.id, j_unverified.id


def test_contact_validation_blocks_guessed_missing_source_and_accommodation(tmp_env):
    _, settings, db = tmp_env
    om = OutreachManager(db=db, settings=settings)
    om.seed_verified_defaults(
        seeds=[
            {
                "company": "DemoData Co",
                "name": "DemoData Careers",
                "title": "Published Careers Inbox",
                "email": "careers@demodata.invalid",
                "purpose": "general hiring inquiries",
                "source_url": "https://demodata.invalid/careers",
                "contact_type": "published_email",
                "do_not_use_for_applications": False,
                "referral_route": "careers contact / ask an employee",
            },
            {
                "company": "DemoSecurity",
                "name": "DemoSecurity Accommodation",
                "title": "Accommodation Inbox Only",
                "email": "accommodation@demosecurity.invalid",
                "purpose": "accommodation requests only",
                "source_url": "https://demosecurity.invalid/careers",
                "contact_type": "published_email",
                "do_not_use_for_applications": True,
                "referral_route": "referral route only",
            },
        ]
    )

    # 1. Guessed/pattern-built email rejected
    with pytest.raises(ValueError, match="guessed"):
        om.add_contact(company="Acme", source_url="https://acme.invalid/careers", email="john@acme.invalid", guessed=True)

    # 2. Missing source_url rejected
    with pytest.raises(ValueError, match="source_url"):
        om.add_contact(company="Acme", source_url="", email="careers@acme.invalid")

    # 3. Accommodation-only addresses blocked for application outreach
    job_id, _ = _seed_jobs(db)
    contacts = om.list_contacts()
    accom_c = next(c for c in contacts if c["email"] == "accommodation@demosecurity.invalid")
    assert accom_c["do_not_use_for_applications"] is True
    with pytest.raises(PermissionError, match="do_not_use_for_applications"):
        om.draft_message(contact_id=accom_c["id"], job_id=job_id, channel="email")

    # Also block any newly added accommodation/legal/press contact automatically
    press = om.add_contact(
        company="DemoData Co",
        source_url="https://demodata.invalid/press",
        email="press@demodata.invalid",
        purpose="press and media inquiries only",
    )
    assert press["do_not_use_for_applications"] is True
    with pytest.raises(PermissionError, match="do_not_use_for_applications"):
        om.draft_message(contact_id=press["contact_id"], job_id=job_id, channel="email")


def test_no_forbidden_domain_fetch_and_find_people_links_only(monkeypatch):
    import httpx

    def _boom(*args, **kwargs):
        raise AssertionError("HTTP request should never be made for LinkedIn/Wellfound or find_people links!")

    monkeypatch.setattr(httpx, "get", _boom)

    # Link builder builds URLs without any HTTP call
    links = build_find_people_links("DemoData Co", university="Example University")
    assert "linkedin.com/search/results/people" in links["linkedin_alumni"]
    assert "Example%20University" in links["linkedin_alumni"]
    assert "employee%20referral%20program" in links["google_referral"]

    # Fetch guard raises PermissionError on LinkedIn and Wellfound before touching httpx
    for bad_url in (
        "https://www.linkedin.com/in/someone/",
        "https://wellfound.com/company/demo-data",
        "https://internshala.com/internships",
    ):
        with pytest.raises(PermissionError):
            assert_url_fetch_permitted(bad_url)
        with pytest.raises(PermissionError):
            fetch_permitted_page_contacts(bad_url)


def test_outreach_linter_grounding_and_gmail_compose_scope(tmp_env):
    _, settings, db = tmp_env
    profile = load_profile(settings)
    master = load_master_facts(settings)

    # Overclaim, urgency/spam, !, HTML, >2 links, unverified skill must ALL fail
    bad = (
        "Hi Team! Check my extensively proven expert passion. Act fast! "
        "I built Kubernetes pipelines at https://a.com https://b.com https://c.com <br/>"
    )
    res_bad = lint_outreach_draft(bad, "email", master, profile, company="DemoData Co", job_title="Backend Intern")
    assert res_bad["passed"] is False
    joined = " | ".join(res_bad["errors"]).lower()
    assert "overclaim" in joined
    assert "spam" in joined
    assert "exclamation" in joined
    assert "html" in joined
    assert "links" in joined

    # End-to-end draft creation: verify headers stay out of body, draft stays grounded, compose-only scope, sent=False
    job_id, unverified_id = _seed_jobs(db)
    om = OutreachManager(db=db, settings=settings)
    demo_cid = om.add_contact(
        company="DemoData Co",
        source_url="https://demodata.invalid/careers",
        email="careers@demodata.invalid",
        purpose="general hiring",
    )["contact_id"]

    draft = om.draft_message(contact_id=demo_cid, job_id=job_id, channel="email")
    assert draft["ok"] is True
    assert draft["sent"] is False
    assert draft["scopes"] == ["https://www.googleapis.com/auth/gmail.compose"]
    assert GMAIL_SCOPES == ["https://www.googleapis.com/auth/gmail.compose"]
    assert Path(draft["draft_path"]).is_file()
    assert Path(draft["eml_path"]).is_file()
    txt = Path(draft["draft_path"]).read_text(encoding="utf-8")
    assert txt.startswith("REVIEW BEFORE SENDING\nADD A PERSONAL SENTENCE")
    assert draft["lint"]["passed"] is True and 80 <= draft["lint"]["word_count"] <= 120

    # Verify batch-unconfirmed job (VERIFY_MANUALLY) blocks outreach unless allow_unverified=True
    with pytest.raises(ValueError, match="VERIFY_MANUALLY"):
        om.draft_message(contact_id=demo_cid, job_id=unverified_id, channel="linkedin_connect")


def test_outreach_limits_suppression_referrals_and_followup_timing(tmp_env):
    _, settings, db = tmp_env
    om = OutreachManager(db=db, settings=settings)
    job_id, _ = _seed_jobs(db)
    now = dt.datetime(2026, 12, 10, 10, 0, tzinfo=dt.timezone.utc)

    p1 = om.add_contact(
        company="DemoData Co",
        source_url="https://demodata.invalid/careers",
        name="Alex Demo",
        title="Engineering Manager",
        linkedin_url="https://www.linkedin.com/in/alex-demo-invalid",
        connection="3rd",
    )["contact_id"]
    p2 = om.add_contact(
        company="DemoData Co",
        source_url="https://demodata.invalid/careers",
        name="Sam Demo",
        title="University Recruiter",
        linkedin_url="https://www.linkedin.com/in/sam-demo-invalid",
        connection="2nd",
        shared="Example University alumni",
    )["contact_id"]
    p3 = om.add_contact(
        company="DemoData Co",
        source_url="https://demodata.invalid/careers",
        name="Third Person",
        title="Engineer",
        linkedin_url="https://www.linkedin.com/in/third-demo-invalid",
    )["contact_id"]

    # Cold referral request blocked on 3rd-degree without reply; warm 2nd-degree allowed
    with pytest.raises(PermissionError, match="warm"):
        om.draft_message(contact_id=p1, job_id=job_id, channel="referral_request", now=now)
    r_warm = om.draft_message(contact_id=p2, job_id=job_id, channel="referral_request", now=now)
    assert r_warm["ok"] is True and 80 <= r_warm["lint"]["word_count"] <= 120

    # First LinkedIn connect on p1 -> mark Sent -> follow-up blocked before 7 days, allowed at +7 days, 2nd follow-up blocked
    d1 = om.draft_message(contact_id=p1, job_id=job_id, channel="linkedin_connect", now=now)
    assert d1["lint"]["char_count"] <= 280
    om.mark_status(d1["record_id"], "Sent", now=now)
    assert om.followup_due(now=now + dt.timedelta(days=3)) == []
    with pytest.raises(PermissionError, match="7 days"):
        om.draft_message(contact_id=p1, job_id=job_id, channel="linkedin_followup", now=now + dt.timedelta(days=5))

    due = om.followup_due(now=now + dt.timedelta(days=8))
    assert len(due) == 1 and due[0]["record_id"] == d1["record_id"]
    fup = om.draft_message(contact_id=p1, job_id=job_id, channel="linkedin_followup", now=now + dt.timedelta(days=8))
    assert 60 <= fup["lint"]["word_count"] <= 100
    om.mark_status(d1["record_id"], "Followed up", now=now + dt.timedelta(days=8))
    with pytest.raises(PermissionError, match="only one follow-up"):
        om.draft_message(contact_id=p1, job_id=job_id, channel="linkedin_followup", now=now + dt.timedelta(days=16))

    # Max 2 contacts per company per job -> 3rd contact blocked
    with pytest.raises(PermissionError, match="at most 2 contacts"):
        om.draft_message(contact_id=p3, job_id=job_id, channel="linkedin_connect", now=now)

    # Declined adds to suppression list and blocks future drafting
    om.mark_status(d1["record_id"], "Declined", now=now)
    with pytest.raises(PermissionError, match="suppression_list"):
        om.draft_message(contact_id=p1, job_id=job_id, channel="linkedin_connect", now=now)

    # Active referral at a company blocks cold outreach unless override_referred=True
    om.add_referral(company="DemoData Co", route="ask an employee", job_id=job_id, status="Referred")
    with pytest.raises(PermissionError, match="referral"):
        om.draft_message(contact_id=p2, job_id=job_id, channel="linkedin_connect", now=now)


def test_outreach_daily_limits_and_doctor_warning(tmp_env):
    from autointernship.doctor import format_doctor_text, run_doctor

    _, settings, db = tmp_env
    om = OutreachManager(db=db, settings=settings)
    now = dt.datetime(2026, 12, 10, 10, 0, tzinfo=dt.timezone.utc)
    job_id, _ = _seed_jobs(db)

    # Create 6 distinct jobs & contacts to verify week-1 daily cap = 5 without hitting per-company cap
    for idx in range(6):
        with db.session() as sess:
            j = JobPosting(
                title="Backend Intern",
                company=f"Co{idx}",
                location="Bengaluru, India",
                job_type="internship",
                description="Python REST APIs, freshers 2027 batch.",
                apply_url=f"https://co{idx}.example.com/jobs/{idx}",
                normalized_url=f"co{idx}.example.com/jobs/{idx}",
                source="test",
                is_active=True,
            )
            sess.add(j)
            sess.flush()
            sess.add(JobEvaluation(job_id=j.id, eligible=True, recommendation="APPLY", match_score=70.0, batch_evidence="2027 batch"))
            jid = j.id
        cid = om.add_contact(
            company=f"Co{idx}",
            source_url=f"https://co{idx}.example.com/careers",
            email=f"careers{idx}@co{idx}.example.com",
            purpose="general hiring",
        )["contact_id"]
        if idx < 5:
            d = om.draft_message(contact_id=cid, job_id=jid, channel="email", now=now)
            om.mark_status(d["record_id"], "Sent", now=now)
        else:
            with pytest.raises(PermissionError, match="daily outreach limit"):
                om.draft_message(contact_id=cid, job_id=jid, channel="email", now=now)

    # Doctor must warn honestly that inbox placement is never guaranteed
    doc = run_doctor(settings=settings, db=db, check_scheduler=False)
    txt = format_doctor_text(doc)
    assert "outreach_readiness" in txt
    assert "guarantee" in txt.lower()

