"""Tests for Playwright form-filling safety (stops before submit, leaves consent/signatures) and daily scheduler."""

from __future__ import annotations

import datetime as dt
import http.server
import threading
from pathlib import Path

from autointernship.agents.automation import ApplicationAutomationAgent
from autointernship.agents.resume import ResumeTailoringAgent
from autointernship.daily import RunLock, run_daily
from autointernship.models import JobPosting


def test_playwright_fills_local_safe_page_and_stops_before_submit(tmp_env):
    tmp_path, settings, db = tmp_env
    res_art = ResumeTailoringAgent(db=db, settings=settings).build_track_version("genai")

    html_dir = tmp_path / "site"
    html_dir.mkdir()
    (html_dir / "apply.html").write_text(
        """<!doctype html>
<html>
<body>
  <form id="appForm" onsubmit="document.body.setAttribute('data-submitted', 'YES'); return false;">
    <label for="fname">First Name</label><input id="fname" name="firstName" type="text" /><br/>
    <label for="lname">Last Name</label><input id="lname" name="lastName" type="text" /><br/>
    <label for="email">Email</label><input id="email" name="email" type="email" /><br/>
    <label for="phone">Phone</label><input id="phone" name="phone" type="tel" /><br/>
    <label for="gh">GitHub</label><input id="gh" name="github" type="url" /><br/>
    <label for="curco">Current company</label><input id="curco" name="currentCompany" type="text" /><br/>
    <label for="gender">Gender Diversity EEO</label><input id="gender" name="gender" type="text" /><br/>
    <label for="sal">Expected Salary</label><input id="sal" name="expectedSalary" type="text" /><br/>
    <label for="resume">Resume Upload</label><input id="resume" name="resume" type="file" /><br/>
    <label for="consent">I agree to the terms and certify all statements are true</label>
    <input id="consent" type="checkbox" /><br/>
    <label for="sig">Electronic Signature</label><input id="sig" name="signature" type="text" /><br/>
    <button id="submitBtn" type="submit">Submit Application</button>
  </form>
</body>
</html>""",
        encoding="utf-8",
    )

    class QuietHandler(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, directory=str(html_dir), **kwargs)
        def log_message(self, *args):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), QuietHandler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        with db.session() as sess:
            job = JobPosting(
                title="AI Engineer Intern",
                company="LocalSafeTest",
                location="Hyderabad, India",
                job_type="internship",
                description="Python FastAPI",
                apply_url=f"http://127.0.0.1:{port}/apply.html",
                normalized_url=f"127.0.0.1:{port}/apply.html",
                source="test",
            )
            sess.add(job)
            sess.flush()

            auto = ApplicationAutomationAgent(db=db, settings=settings)
            report = auto.fill_application(
                job=job,
                resume_pdf=res_art["pdf_path"],
                headless=True,
                wait_for_user=True,
                done_reader=lambda: "done",
            )

        assert report["ok"] is True
        assert report["stopped_before_submit"] is True
        assert report["submitted"] is False
        assert report["kept_open_until"] == "user_typed_done"
        assert report["screenshot_path"] and Path(report["screenshot_path"]).is_file()
        filled_fields = {x["field"]: x["value"] for x in report["filled"]}
        assert filled_fields["First Name"] == "Your"
        assert filled_fields["Email"] == "you@example.invalid"
        assert "Current company" not in filled_fields
        assert "Resume Upload" in filled_fields
        assert any("agree" in c.lower() for c in report["consent_and_signatures_left_untouched"])
        assert any("signature" in c.lower() for c in report["consent_and_signatures_left_untouched"])
        assert any("gender" in e.lower() or "salary" in e.lower() for e in report["eeo_and_salary_left_untouched"])
        assert "Submit Application" in report["submit_buttons_detected_not_clicked"]
    finally:
        srv.shutdown()


def test_playwright_unsupported_site_generates_copy_paste_sheet(tmp_env):
    _, settings, db = tmp_env
    with db.session() as sess:
        job = JobPosting(
            title="Software Engineer Intern",
            company="ManualSite",
            location="Bengaluru, India",
            job_type="internship",
            description="Python",
            apply_url="https://www.linkedin.com/jobs/view/123456",
            normalized_url="linkedin.com/jobs/view/123456",
            source="manual",
        )
        sess.add(job)
        sess.flush()
        job_id = job.id
    res = ApplicationAutomationAgent(db=db, settings=settings).run(job_id=job_id, headless=True)
    assert res.ok
    assert res.data["mode"] == "copy_paste_sheet"
    assert Path(res.data["copy_paste_sheet"]).is_file()


def test_daily_lock_and_retry_failure_report(tmp_env, monkeypatch):
    _, settings, _ = tmp_env
    # 1. Lock prevents overlapping run
    lock_path = Path(settings.project_root) / "test.lock"
    l1 = RunLock(lock_path)
    l2 = RunLock(lock_path)
    assert l1.acquire() is True
    assert l2.acquire() is False
    l1.release()
    assert l2.acquire() is True
    l2.release()

    # 2. Retry + FAILED_<date>.txt on failure
    def boom(self, **kw):
        raise RuntimeError("Simulated upstream outage")

    monkeypatch.setattr("autointernship.daily.PipelineOrchestrator.run_pipeline", boom)
    res = run_daily(settings=settings, max_retries=2, backoff_base=0.01, notify_on_failure=False)
    assert res["ok"] is False
    fail_file = Path(res["failed_file"])
    assert fail_file.is_file()
    assert f"FAILED_{dt.date.today().isoformat()}.txt" == fail_file.name
    assert "Simulated upstream outage" in fail_file.read_text(encoding="utf-8")
