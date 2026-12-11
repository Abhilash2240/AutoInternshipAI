"""Phase 1 tests: schema validation, timeout, call logging, safety guarantees, and execution for all 16 tools."""

from __future__ import annotations

import datetime as dt
import http.server
import threading
import time
from pathlib import Path

import pytest
from pydantic import ValidationError

from autointernship.agents.outreach import OutreachManager
from autointernship.models import JobEvaluation, JobPosting
from autointernship.tools import FORBIDDEN_TOOL_NAMES, ToolRegistry

EXPECTED_16_TOOLS = {
    "fetch_jobs",
    "apply_hard_filters",
    "score_job",
    "get_job",
    "search_facts",
    "tailor_resume",
    "compile_resume_pdf",
    "check_pdf_parse",
    "keyword_coverage",
    "generate_cover_letter",
    "verify_claims",
    "list_tracker",
    "update_tracker",
    "fill_form_dry_run",
    "draft_outreach",
    "list_followups",
}


def _seed_two_jobs(db):
    with db.session() as sess:
        j_ok = JobPosting(
            title="Backend Developer Intern",
            company="Sarvam AI",
            location="Bengaluru, India",
            job_type="internship",
            description="Python, FastAPI, REST APIs, PostgreSQL, Docker. Stipend ₹40,000/month. 2027 batch.",
            compensation_raw="₹40,000/month",
            compensation_inr_display="₹40,000/month",
            compensation_status="ok",
            apply_url="https://jobs.ashbyhq.com/sarvam/1001",
            normalized_url="jobs.ashbyhq.com/sarvam/1001",
            source="ashby:sarvam",
            company_tier="startup",
            ai_focus=True,
            is_active=True,
        )
        j_bad = JobPosting(
            title="Senior Backend Engineer",
            company="USOnlyCo",
            location="Remote - US",
            job_type="full_time",
            description="US citizens only. Security clearance required. 5+ years Python.",
            apply_url="https://jobs.ashbyhq.com/usonly/1002",
            normalized_url="jobs.ashbyhq.com/usonly/1002",
            source="ashby:usonly",
            is_active=True,
        )
        sess.add_all([j_ok, j_bad])
        sess.flush()
        sess.add(JobEvaluation(job_id=j_ok.id, eligible=True, recommendation="APPLY", match_score=82.0, recommended_track="backend"))
        sess.add(JobEvaluation(job_id=j_bad.id, eligible=False, recommendation="REJECT", match_score=0.0, exact_reject_phrases=["us citizens only"]))
        return j_ok.id, j_bad.id


def test_tool_registry_schemas_safety_timeouts_and_redaction(tmp_env):
    _, settings, db = tmp_env
    reg = ToolRegistry(settings=settings, db=db)

    # All 16 tools registered with valid JSON schemas, and zero submit/send tools exist
    assert set(reg.tool_names()) == EXPECTED_16_TOOLS
    assert not (set(reg.tool_names()) & FORBIDDEN_TOOL_NAMES)
    for bad_name in ("submit_application", "click_submit", "send_email", "send_message", "tick_consent", "scrape_linkedin"):
        with pytest.raises(KeyError):
            reg.invoke(bad_name, {})

    schemas = reg.list_schemas()
    assert len(schemas) == 16
    for sc in schemas:
        assert sc["description"]
        assert sc["parameters"]["type"] == "object"
        assert sc["timeout_seconds"] > 0

    # Input validation fails cleanly on bad args
    with pytest.raises(ValidationError):
        reg.invoke("get_job", {"job_id": -5})
    with pytest.raises(ValidationError):
        reg.invoke("list_followups", {"min_days_elapsed": 2})

    # Secret redaction in call_log + timeout enforcement
    dummy_secret = "gsk_" + "secret1234567890_bad"
    sf_secret = reg.invoke("search_facts", {"query": dummy_secret})
    assert sf_secret["count"] == 0
    assert dummy_secret not in str(reg.call_log)
    assert "[REDACTED]" in str(reg.call_log[-1])

    res = reg.invoke("search_facts", {"query": "FastAPI"})
    assert res["count"] >= 1
    assert any(e["tool"] == "search_facts" and e["status"] == "ok" for e in reg.call_log)

    # Timeout guard triggers TimeoutError
    def _slow(args, s, d):
        time.sleep(0.4)
        return {}

    reg._tools["get_job"].func = _slow
    with pytest.raises(TimeoutError):
        reg.invoke("get_job", {"job_id": 1}, timeout_override=0.05)
    assert reg.call_log[-1]["status"] == "timeout"


def test_all_16_tools_end_to_end(tmp_env, monkeypatch):
    tmp_path, settings, db = tmp_env
    reg = ToolRegistry(settings=settings, db=db)
    ok_id, bad_id = _seed_two_jobs(db)

    # 1. fetch_jobs (with local mocked/empty remote to avoid network flakiness)
    from autointernship.agents.discovery import JobDiscoveryAgent
    monkeypatch.setattr(JobDiscoveryAgent, "run", lambda self, **kw: type("R", (), {"ok": True, "summary": "0", "data": {"raw_count": 0, "inserted": 0}})())
    fj = reg.invoke("fetch_jobs", {"max_companies": 0, "include_remote_apis": False, "include_careerpilot": False})
    assert fj["ok"] is True

    # 2. apply_hard_filters & 3. score_job & 4. get_job
    hf_bad = reg.invoke("apply_hard_filters", {"job_id": bad_id})
    assert hf_bad["eligible"] is False and hf_bad["recommendation"] == "REJECT"
    sc_bad = reg.invoke("score_job", {"job_id": bad_id})
    assert sc_bad["match_score"] == 0.0 and sc_bad["eligible"] is False
    sc_ok = reg.invoke("score_job", {"job_id": ok_id})
    assert sc_ok["eligible"] is True and sc_ok["match_score"] > 0
    gj = reg.invoke("get_job", {"job_id": ok_id})
    assert gj["company"] == "Sarvam AI"

    # 5. search_facts
    sf = reg.invoke("search_facts", {"query": "Atlas MLOps"})
    assert sf["count"] >= 1

    # 6. tailor_resume -> 7. compile_resume_pdf -> 8. check_pdf_parse -> 9. keyword_coverage
    tr = reg.invoke("tailor_resume", {"job_id": ok_id})
    assert Path(tr["pdf_path"]).is_file() and tr["pages"] == 1
    comp = reg.invoke("compile_resume_pdf", {"tex_path": tr["tex_path"]})
    assert comp["pages"] == 1
    parsed = reg.invoke("check_pdf_parse", {"pdf_path": tr["pdf_path"]})
    assert parsed["passed"] is True
    cov = reg.invoke("keyword_coverage", {"job_id": ok_id, "pdf_path": tr["pdf_path"]})
    assert cov["coverage_percent"] > 0

    # 10. generate_cover_letter & 11. verify_claims
    with pytest.raises(ValueError):
        reg.invoke("generate_cover_letter", {"job_id": bad_id})
    cl = reg.invoke("generate_cover_letter", {"job_id": ok_id})
    assert Path(cl["pdf_path"]).is_file() and 100 <= cl["word_count"] <= 150
    vc_ok = reg.invoke("verify_claims", {"text": "I built Atlas MLOps using Python and FastAPI.", "target_company": "Sarvam AI"})
    assert vc_ok["passed"] is True
    vc_bad = reg.invoke("verify_claims", {"text": "I deployed Kubernetes clusters in production."})
    assert vc_bad["passed"] is False

    # 12. list_tracker & 13. update_tracker (Applied requires human_confirmed=True)
    up = reg.invoke("update_tracker", {"job_id": ok_id, "status": "Ready for Review"})
    assert up["status"] == "Ready for Review" and Path(up["tracker_xlsx"]).is_file()
    with pytest.raises(PermissionError):
        reg.invoke("update_tracker", {"app_code": up["app_code"], "status": "Applied", "human_confirmed": False})
    lt = reg.invoke("list_tracker", {})
    assert lt["total"] == 1

    # 14. fill_form_dry_run (always headed on local test page, stops before submit)
    html_dir = tmp_path / "local_site"
    html_dir.mkdir()
    (html_dir / "form.html").write_text(
        "<form><label for='e'>Email</label><input id='e' type='email'><button type='submit'>Submit</button></form>",
        encoding="utf-8",
    )

    class _H(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *a, **kw):
            super().__init__(*a, directory=str(html_dir), **kw)
        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _H)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        with db.session() as sess:
            lj = JobPosting(
                title="Python Intern",
                company="LocalHeaded",
                location="Bengaluru",
                job_type="internship",
                apply_url=f"http://127.0.0.1:{port}/form.html",
                normalized_url=f"127.0.0.1:{port}/form.html",
                source="test",
            )
            sess.add(lj)
            sess.flush()
            lj_id = lj.id
        ff = reg.invoke("fill_form_dry_run", {"job_id": lj_id, "resume_pdf": tr["pdf_path"]})
        assert ff["stopped_before_submit"] is True and ff["submitted"] is False
    finally:
        srv.shutdown()

    # 15. draft_outreach & 16. list_followups
    om = OutreachManager(db=db, settings=settings)
    cid = om.add_contact(
        company="Sarvam AI",
        source_url="https://sarvam.ai/careers",
        email="careers@sarvam.example.com",
        purpose="candidate applications",
    )["contact_id"]
    dr = reg.invoke("draft_outreach", {"contact_id": cid, "job_id": ok_id, "channel": "email"})
    assert dr["sent"] is False and dr["status"] == "Drafted"
    om.mark_status(dr["record_id"], "Sent", now=dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=8))
    fu = reg.invoke("list_followups", {"min_days_elapsed": 7})
    assert fu["count"] == 1
