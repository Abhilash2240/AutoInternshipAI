"""Tests for Resume Tailoring, Cover Letter, Tracker, Excel Export, Interview Prep, and Orchestrator."""

from __future__ import annotations

import os
from pathlib import Path

from openpyxl import load_workbook
from pypdf import PdfReader

from autointernship.agents.cover_letter import CoverLetterAgent
from autointernship.agents.interview_prep import InterviewPrepAgent
from autointernship.agents.resume import TRACKS, ResumeTailoringAgent, fact_check_text, verify_claims
from autointernship.agents.tracker import TrackerAgent
from autointernship.config import load_master_facts, load_profile
from autointernship.daily import render_daily_reports
from autointernship.doctor import format_doctor_text, run_doctor
from autointernship.models import Application, JobEvaluation, JobPosting
from autointernship.orchestrator import PipelineOrchestrator


def _seed_job(db) -> int:
    with db.session() as sess:
        j = JobPosting(
            title="Generative AI Intern",
            company="Sarvam AI",
            location="Bengaluru, India",
            job_type="internship",
            description="Build LLM agents with Python, FastAPI, RAG, LangGraph, SQLAlchemy, Docker. Stipend ₹45,000/month. 2027 batch.",
            compensation_raw="₹45,000/month",
            compensation_inr_display="₹45,000/month",
            compensation_status="ok",
            apply_url="https://jobs.ashbyhq.com/sarvam/999",
            normalized_url="jobs.ashbyhq.com/sarvam/999",
            source="ashby:sarvam",
            company_tier="startup",
            ai_focus=True,
            is_active=True,
        )
        sess.add(j)
        sess.flush()
        sess.add(
            JobEvaluation(
                job_id=j.id,
                eligible=True,
                match_score=92.0,
                recommendation="APPLY",
                reasons=["Strong AI/GenAI fit"],
                recommended_track="genai",
            )
        )
        return j.id


def test_resume_tailoring_all_tracks_and_fact_guard(tmp_env):
    _, settings, db = tmp_env
    agent = ResumeTailoringAgent(db=db, settings=settings)
    res = agent.run(build_all_tracks=True)
    assert res.ok
    assert len(res.data["artifacts"]) == 7 == len(TRACKS)
    for art in res.data["artifacts"]:
        pdf = Path(art["pdf_path"])
        tex = Path(art["tex_path"])
        assert pdf.is_file() and tex.is_file()
        assert len(PdfReader(str(pdf)).pages) == 1
        assert art["fill_ratio"] >= 0.90, f"Low fill ratio for {art['track']}: {art['fill_ratio']}"
        assert art["fact_check"]["passed"] is True
        from autointernship.latex_renderer import extract_pdf_text_pymupdf
        pdf_txt = extract_pdf_text_pymupdf(pdf)
        if art["track"] == "ai_evaluation_content":
            assert "content quality" in pdf_txt.lower()
            assert "Google Workspace" in pdf_txt and "Microsoft Office" in pdf_txt
        else:
            assert "content quality" not in pdf_txt.lower()
            assert "Google Workspace" not in pdf_txt and "Microsoft Office" not in pdf_txt

    # Verify escaping of &, %, $, #, _, Unicode, and stripping of dangerous raw LaTeX commands
    from autointernship.latex_renderer import escape_latex
    sanitized = escape_latex(r"R&D 100% Python_3 $50k #1 ~^ \write18{calc} ₹25,000 – 2027’s")
    assert r"\&" in sanitized and r"\%" in sanitized and r"\$" in sanitized and r"\#" in sanitized and r"\_" in sanitized
    assert "write18" not in sanitized and "calc" in sanitized

    # Job tailoring with special characters in title saves .tex + .pdf in both resumes/ and applications/
    with db.session() as sess:
        special_job = JobPosting(
            title="AI & ML Developer (100% Remote) – 2027’s",
            company="Acme & Co.",
            location="Bengaluru, India",
            job_type="internship",
            description=r"Work on Python, FastAPI, LangGraph, RAG. \input{secret} \write18{evil}",
            apply_url="https://jobs.ashbyhq.com/acme/special",
            normalized_url="jobs.ashbyhq.com/acme/special",
            source="ashby:acme",
        )
        sess.add(special_job)
        sess.flush()
        sj_id = special_job.id
    tailored = agent.run(job_id=sj_id, track="genai")
    assert tailored.ok
    tart = tailored.data["artifacts"][0]
    assert Path(tart["pdf_path"]).is_file() and Path(tart["tex_path"]).is_file()
    assert Path(tart["job_dir"]) in Path(tart["pdf_path"]).parents
    assert tart["pages"] == 1 and tart["fill_ratio"] >= 0.90
    assert tart["bottom_edge_gap_in"] >= 0.35 and tart["right_edge_gap_in"] >= 0.25
    assert tart["parse_check"]["passed"] is True

    # Negative test: verify fact_check_text catches fabricated skill/metric not in merged facts
    profile = load_profile(settings)
    master = load_master_facts(settings)
    fake_resume = "Your Name you@example.invalid Built Kubernetes Rust Kafka pipeline serving 999999 users."
    bad = fact_check_text(fake_resume, master, profile)
    assert bad["passed"] is False
    assert "999999" in bad["new_numbers"]
    assert "kubernetes" in [t.lower() for t in bad["new_terms"]]


def test_jd_aware_tailoring_coverage_and_self_assessed_skills(tmp_env):
    import pytest
    from pypdf import PdfReader
    from autointernship.models import JobEvaluation
    from autointernship.self_assessed import add_self_assessed, load_self_assessed

    _, settings, db = tmp_env
    # Reject empty evidence
    with pytest.raises(ValueError):
        add_self_assessed("Kubernetes", "learning", "   ", settings=settings)

    # Confirm Kubernetes as Learning with explicit evidence
    add_self_assessed("Kubernetes", "learning", "Deployed a local single-node Minikube demo pod.", settings=settings)
    assert len(load_self_assessed(settings)) == 1

    with db.session() as sess:
        j = JobPosting(
            title="Backend & GenAI Intern",
            company="TestAI",
            location="Bengaluru, India",
            job_type="internship",
            description=(
                "Required: Python, FastAPI, RESTful APIs, Postgres, LangGraph, Playwright, Docker, Kubernetes.\n"
                "Nice to have: Terraform, Kafka, GraphQL."
            ),
            apply_url="https://jobs.lever.co/testai/abc123",
            normalized_url="jobs.lever.co/testai/abc123",
            source="test",
            is_active=True,
        )
        sess.add(j)
        sess.flush()
        sess.add(JobEvaluation(job_id=j.id, eligible=True, recommendation="APPLY", recommended_track="backend", match_score=72.0))
        jid = j.id

    agent = ResumeTailoringAgent(db=db, settings=settings)
    res = agent.run(job_id=jid)
    assert res.ok
    art = res.data["artifacts"][0]
    assert art["pages"] == 1
    assert art["parse_check"]["passed"] is True
    assert art["self_assessed_qa_count"] == 5 and Path(art["self_assessed_qa_path"]).is_file()

    # Check compiled PDF text directly
    compiled_txt = "\n".join(page.extract_text() or "" for page in PdfReader(art["pdf_path"]).pages)
    assert "Currently learning: Kubernetes" in compiled_txt
    assert "LangGraph" in compiled_txt and "Playwright" in compiled_txt
    # Unconfirmed missing skills (Terraform, Kafka, GraphQL) NEVER appear in the PDF
    for missing_sk in ("Terraform", "Kafka", "GraphQL"):
        assert missing_sk.lower() not in compiled_txt.lower()
        assert missing_sk in art["coverage_after"]["missing"]
    assert art["coverage_after"]["coverage_percent"] >= art["coverage_before"]["coverage_percent"]

    # Match score inside DB must remain untouched by tailoring
    with db.session() as sess:
        ev = sess.query(JobEvaluation).filter_by(job_id=jid).one()
        assert ev.match_score == 72.0


def test_cover_letter_and_missing_info_questions(tmp_env):
    _, settings, db = tmp_env
    job_id = _seed_job(db)
    cl = CoverLetterAgent(db=db, settings=settings)
    res = cl.run(job_id=job_id, questions=["What is your GitHub URL?", "What is your notice period?"])
    assert res.ok
    assert 100 <= res.data["word_count"] <= 150
    assert Path(res.data["pdf_path"]).is_file()
    assert Path(res.data["text_path"]).is_file()
    assert "What is your GitHub URL?" in res.data["answers"]
    assert any("notice period" in q.lower() for q in res.data["missing_info_questions"])

    # Rejected jobs must never get a cover letter
    with db.session() as sess:
        rej = JobPosting(
            title="Account Executive",
            company="Acme Corp",
            location="Bengaluru, India",
            job_type="full_time",
            description="Enterprise B2B sales role.",
            apply_url="https://example.com/sales-999",
            normalized_url="example.com/sales-999",
            source="test",
            is_active=True,
        )
        sess.add(rej)
        sess.flush()
        sess.add(JobEvaluation(job_id=rej.id, eligible=False, recommendation="REJECT", match_score=0.0))
        rej_id = rej.id
    rej_res = cl.run(job_id=rej_id)
    assert not rej_res.ok
    assert any("rejected" in e.lower() for e in rej_res.errors)

    # Grounded role statement: UI/fullstack job must reflect UI/React focus, not applied ML
    with db.session() as sess:
        ui_job = JobPosting(
            title="Software Engineer (UI) - Winter Intern",
            company="Rubrik",
            location="Bengaluru, India",
            job_type="internship",
            description="Build modern web UI with React, TypeScript, JavaScript, HTML, CSS.",
            apply_url="https://example.com/rubrik-ui-test",
            normalized_url="example.com/rubrik-ui-test",
            source="test",
            is_active=True,
        )
        sess.add(ui_job)
        sess.flush()
        sess.add(JobEvaluation(
            job_id=ui_job.id,
            eligible=True,
            recommendation="APPLY",
            recommended_track="fullstack",
            match_score=80.0,
        ))
        ui_id = ui_job.id
    ui_res = cl.run(job_id=ui_id)
    assert ui_res.ok
    assert 100 <= ui_res.data["word_count"] <= 150
    ui_text = Path(ui_res.data["text_path"]).read_text(encoding="utf-8")
    assert ui_text.startswith("ADD A PERSONAL SENTENCE")
    ui_text_lower = ui_text.lower()
    assert "react" in ui_text_lower
    assert "applied machine learning" not in ui_text_lower
    assert ui_text_lower.index("pulseflow") < ui_text_lower.index("atlas")

    # Banned overclaim phrases must fail claim verifier
    profile = load_profile(settings)
    master = load_master_facts(settings)
    claims_report = verify_claims(
        "I have worked extensively and have deep expertise in Python.",
        master,
        profile,
    )
    assert claims_report["passed"] is False


def test_tracker_duplicate_detection_excel_export_and_interview_prep(tmp_env):
    _, settings, db = tmp_env
    job_id = _seed_job(db)
    ta = TrackerAgent(db=db, settings=settings)
    first = ta.upsert_application(job_id=job_id, status="Shortlisted", resume_version="v1")
    second = ta.upsert_application(job_id=job_id, status="Resume Prepared", resume_version="v1")
    assert first["created"] is True
    assert second["created"] is False and second["duplicate_detected"] is True

    upd = ta.update_status(first["app_code"], "Interview", interview_status="Technical Round 1")
    assert upd["new_status"] == "Interview"

    xlsx_path = ta.export_excel()
    assert xlsx_path.is_file()
    wb = load_workbook(str(xlsx_path))
    ws = wb["Applications"]
    headers = [ws.cell(row=1, column=c).value for c in range(1, ws.max_column + 1)]
    assert "Apply URL" in headers
    assert ws.cell(row=2, column=2).value == "Sarvam AI"
    assert ws.cell(row=2, column=headers.index("Status") + 1).value == "Interview"
    assert "jobs.ashbyhq.com/sarvam/999" in str(ws.cell(row=2, column=headers.index("Apply URL") + 1).value)

    ip = InterviewPrepAgent(db=db, settings=settings).run(app_code=first["app_code"])
    assert ip.ok
    notes_file = Path(ip.data["notes_path"])
    assert notes_file.is_file()
    notes_text = notes_file.read_text(encoding="utf-8")
    assert "Atlas MLOps" in notes_text and "Beacon" in notes_text
    assert "Sarvam AI" in notes_text


def test_orchestrator_skips_completed_work(tmp_env, monkeypatch):
    _, settings, db = tmp_env
    _seed_job(db)
    orch = PipelineOrchestrator(db=db, settings=settings)
    # Stub discovery so test doesn't hit live network
    real_run = orch.discovery.run
    monkeypatch.setattr(orch.discovery, "run", lambda **kw: real_run(max_companies=0, include_remote_apis=False, include_careerpilot=False))
    out1 = orch.run_pipeline(top_n=5, max_companies=0)
    assert len(out1["top_matches"]) == 1
    assert out1["top_matches"][0]["is_new_today"] is True
    assert out1["top_matches"][0]["cover_letter_pdf"] == ""
    out2 = orch.run_pipeline(top_n=5, max_companies=0, generate_cover_letters=True)
    assert len(out2["top_matches"]) == 1
    assert Path(out2["top_matches"][0]["cover_letter_pdf"]).is_file()

    # Verify daily report renders New Today, Verify Manually, Source Health, Portal Search Links, and never leaks keys
    md_path, html_path = render_daily_reports("2026-12-08", out1, db, settings.reports_dir)
    assert md_path.is_file() and html_path.is_file()
    md_txt = md_path.read_text(encoding="utf-8")
    html_txt = html_path.read_text(encoding="utf-8")
    assert "## Apply Now — New Today" in md_txt
    assert "## Verify Manually" in md_txt
    assert "## Source Health" in md_txt
    assert "## Portal Search Links" in md_txt
    assert "Apply URL" in md_txt and "Apply URL" in html_txt


def test_claim_level_verifier_and_doctor(tmp_env, monkeypatch):
    _, settings, db = tmp_env
    profile = load_profile(settings)
    master = load_master_facts(settings)

    # Bad sentences containing unsupported claims/words must fail
    bad_text = (
        "Dear Acme Hiring Team,\n\n"
        "I have hands-on experience in Kubernetes and led a production team.\n"
        "I deployed microservices and improved latency by 40%.\n\n"
        "Sincerely,\nYour Name"
    )
    bad_claims = verify_claims(bad_text, master, profile, target_company="Acme")
    assert bad_claims["passed"] is False
    assert len(bad_claims["flagged_sentences"]) >= 2

    # Clean fact-grounded sentences pass
    good_text = (
        "Dear DemoCorp Hiring Team,\n\n"
        "I am a 2027 B.Tech Computer Science and Engineering student at Example University (CGPA: 8.9/10).\n"
        "I built Atlas MLOps using Python, FastAPI, React, MLflow, Prometheus, and Docker, and solved 250+ problems on LeetCode.\n\n"
        "Sincerely,\nYour Name"
    )
    good_claims = verify_claims(good_text, master, profile, target_company="DemoCorp")
    assert good_claims["passed"] is True, f"Expected pass, got {good_claims['claims_table']}"

    # Doctor checks do not leak key values and detect TODO fields
    from autointernship.config import save_json
    prof_copy = load_profile(settings)
    prof_copy["street"] = "TODO"
    save_json(settings.profile_dir / "profile.json", prof_copy)
    dummy_key = "gsk_" + "super_secret_should_never_appear"
    monkeypatch.setenv("GROQ_API_KEY", dummy_key)
    monkeypatch.setenv("GEMINI_API_KEY", "")
    from autointernship.config import Settings
    doc = run_doctor(settings=Settings(project_root=settings.project_root), db=db, check_scheduler=False)
    rendered = format_doctor_text(doc)
    assert dummy_key not in rendered
    assert "profile_and_todos" in rendered
    assert "Profile TODO checklist" in rendered
    assert "street" in rendered


def test_naming_sanitizer_daily_folders_and_cleanup(tmp_env, monkeypatch):
    _, settings, db = tmp_env
    from autointernship.cleanup import run_cleanup
    from autointernship.models import CoverLetterArtifact, ResumeArtifact
    from autointernship.utils.naming import resolve_job_paths, sanitize_slug

    # 1. Naming sanitizer: lowercase, hyphens, strip Windows forbidden + non-ASCII, '&' and '/' handling, length < 200, collision
    assert sanitize_slug("AI & ML / GenAI – Developer <Test>?:*|₹") == "ai-ml-genai-developer-test"
    long_title = "Very Long Senior Staff Principal Software & AI Infrastructure Developer Engineer Intern Role " * 3
    p1 = resolve_job_paths(settings, "Extremely Long Company Name Pvt Ltd & Co", long_title, job_id=101, date_str="2026-12-09")
    assert len(str(p1["cover_claims"])) < 200
    assert p1["resume_pdf"].name.endswith("_resume.pdf")
    assert p1["resume_tex"].name.endswith("_resume.tex")
    assert p1["cover_pdf"].name.endswith("_cover-letter.pdf")
    assert p1["cover_txt"].name.endswith("_cover-letter.txt")

    # Collision with different job_id must add _job<id> and never overwrite
    p1["job_dir"].mkdir(parents=True, exist_ok=True)
    (p1["job_dir"] / ".job_id").write_text("101", encoding="utf-8")
    p2 = resolve_job_paths(settings, "Extremely Long Company Name Pvt Ltd & Co", long_title, job_id=102, date_str="2026-12-09")
    assert "_job102" in p2["folder_name"] and p2["job_dir"] != p1["job_dir"]

    # Optional prefix_candidate_name adds Your_Name_
    pref = resolve_job_paths(settings, "Acme", "Software Engineer (UI)", job_id=4066, date_str="2026-12-09", prefix_candidate_name=True)
    assert pref["resume_pdf"].name.startswith("Your_Name_acme_")

    # Word-boundary trimming never cuts mid-word and keeps "engineer" / "intern" when possible
    allowed_words = {"associate", "software", "development", "engineer", "sde", "intern"}
    wb = resolve_job_paths(
        settings,
        "DemoData",
        "Associate Software Development Engineer (SDE) Intern",
        job_id=175,
        date_str="2026-12-09",
        prefix_candidate_name=True,
    )
    assert wb["resume_pdf"].name.startswith("Your_Name_")
    role_tokens = wb["folder_name"].split("_")[1].split("-")
    assert "engine" not in role_tokens
    assert all(tok in allowed_words for tok in role_tokens)
    assert len(str(wb["cover_claims"])) < 200

    # With a realistic root output path length, trimming keeps both "engineer" and "intern" cleanly at word boundaries
    from autointernship.config import Settings

    short_root = Path("C:/__nonexistent_test__") if os.name == "nt" else Path("/__nonexistent_test__")
    monkeypatch.setenv("AUTOINTERN_HOME", str(short_root))
    short_settings = Settings(project_root=short_root)
    wb_real = resolve_job_paths(
        short_settings,
        "DemoData",
        "Associate Software Development Engineer (SDE) Intern",
        job_id=175,
        date_str="2026-12-09",
    )
    wb_tokens = wb_real["folder_name"].split("_")[1].split("-")
    assert "engine" not in wb_tokens
    assert all(tok in allowed_words for tok in wb_tokens)
    assert "engineer" in wb_tokens and "intern" in wb_tokens

    # 2. Cleanup dry run vs confirm + Applied status protection + preserves resumes/tracks/
    tracks_dir = settings.resumes_dir / "tracks"
    tracks_dir.mkdir(parents=True, exist_ok=True)
    track_keep = tracks_dir / "Your_Name_Resume_swe.pdf"
    track_keep.write_text("keep", encoding="utf-8")

    with db.session() as sess:
        j_open = JobPosting(title="Backend Developer", company="CoOpen", location="Bengaluru", apply_url="https://ex.com/open", normalized_url="ex.com/open")
        j_app = JobPosting(title="ML Engineer", company="CoApplied", location="Bengaluru", apply_url="https://ex.com/app", normalized_url="ex.com/app")
        sess.add_all([j_open, j_app])
        sess.flush()
        id_open, id_app = j_open.id, j_app.id

    po = resolve_job_paths(settings, "CoOpen", "Backend Developer", job_id=id_open, date_str="2026-12-09")
    pa = resolve_job_paths(settings, "CoApplied", "ML Engineer", job_id=id_app, date_str="2026-12-09")
    for p, jid in ((po, id_open), (pa, id_app)):
        p["job_dir"].mkdir(parents=True, exist_ok=True)
        (p["job_dir"] / ".job_id").write_text(str(jid), encoding="utf-8")
        p["resume_pdf"].write_text("pdf", encoding="utf-8")
        p["resume_tex"].write_text("tex", encoding="utf-8")
        p["cover_pdf"].write_text("cpdf", encoding="utf-8")
        p["cover_txt"].write_text("ctxt", encoding="utf-8")

    with db.session() as sess:
        sess.add(ResumeArtifact(job_id=id_open, version_name="v1", track="backend", pdf_path=str(po["resume_pdf"]), tex_path=str(po["resume_tex"])))
        sess.add(ResumeArtifact(job_id=id_app, version_name="v2", track="aiml", pdf_path=str(pa["resume_pdf"]), tex_path=str(pa["resume_tex"])))
        sess.add(CoverLetterArtifact(job_id=id_open, version_name="c1", pdf_path=str(po["cover_pdf"]), text_path=str(po["cover_txt"])))
        sess.add(Application(app_code="APP9001", job_id=id_app, company="CoApplied", title="ML Engineer", url="https://ex.com/app", status="Applied"))

    from autointernship.models import Application as _App  # already imported above cleanly
    dry = run_cleanup(settings=settings, db=db, date="2026-12-09", confirm=False)
    assert dry["dry_run"] is True and dry["total_bytes"] > 0
    assert po["resume_pdf"].is_file() and pa["resume_pdf"].is_file()
    assert len(dry["skipped_protected"]) == 1 and dry["skipped_protected"][0]["status"] == "Applied"

    real = run_cleanup(settings=settings, db=db, date="2026-12-09", confirm=True)
    assert real["deleted"] is True
    assert not po["job_dir"].exists()
    assert pa["job_dir"].exists() and pa["resume_pdf"].is_file()
    assert track_keep.is_file()

    with db.session() as sess:
        ra_open = sess.query(ResumeArtifact).filter_by(job_id=id_open).first()
        assert ra_open.pdf_path == "deleted" and ra_open.tex_path == "deleted"
        ra_app = sess.query(ResumeArtifact).filter_by(job_id=id_app).first()
        assert ra_app.pdf_path == str(pa["resume_pdf"])
