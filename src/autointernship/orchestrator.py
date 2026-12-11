"""Pipeline Orchestrator coordinating all 7 AutoInternshipAI agents through SQLite."""

from __future__ import annotations

import datetime as dt
from pathlib import Path
from typing import Any

from sqlalchemy import select

from autointernship.agents.automation import ApplicationAutomationAgent
from autointernship.agents.base import AgentResult
from autointernship.agents.cover_letter import CoverLetterAgent
from autointernship.agents.discovery import JobDiscoveryAgent
from autointernship.agents.evaluation import JobEvaluationAgent, select_employer_mix
from autointernship.agents.interview_prep import InterviewPrepAgent
from autointernship.agents.resume import ResumeTailoringAgent
from autointernship.agents.tracker import TrackerAgent
from autointernship.config import Settings, load_filters
from autointernship.db import Database
from autointernship.llm import LLMClient
from autointernship.models import Application, CoverLetterArtifact, InterviewPrep, JobEvaluation, JobPosting, ResumeArtifact


class PipelineOrchestrator:
    """Runs the end-to-end pipeline while skipping work already completed in DB."""

    def __init__(self, db: Database | None = None, settings: Settings | None = None, llm: LLMClient | None = None) -> None:
        self.settings = settings or Settings()
        self.db = db or Database(settings=self.settings)
        self.db.init_db()
        self.llm = llm or LLMClient(settings=self.settings)

        self.discovery = JobDiscoveryAgent(db=self.db, settings=self.settings, llm=self.llm)
        self.evaluation = JobEvaluationAgent(db=self.db, settings=self.settings, llm=self.llm)
        self.resume = ResumeTailoringAgent(db=self.db, settings=self.settings, llm=self.llm)
        self.cover_letter = CoverLetterAgent(db=self.db, settings=self.settings, llm=self.llm)
        self.automation = ApplicationAutomationAgent(db=self.db, settings=self.settings, llm=self.llm)
        self.tracker = TrackerAgent(db=self.db, settings=self.settings, llm=self.llm)
        self.interview_prep = InterviewPrepAgent(db=self.db, settings=self.settings, llm=self.llm)

    def run_pipeline(
        self,
        top_n: int = 10,
        max_companies: int | None = None,
        verify_urls: bool = False,
        use_llm: bool = False,
        open_forms: bool = False,
        generate_cover_letters: bool = False,
    ) -> dict[str, Any]:
        """Execute discover -> verify -> filter -> score -> rank -> tailor -> (optional cover letters) -> tracker -> interview prep."""
        disc_res: AgentResult = self.discovery.run(max_companies=max_companies, verify_urls=verify_urls)
        eval_res: AgentResult = self.evaluation.run(use_llm=use_llm)

        filters = load_filters(self.settings)
        scoring_cfg = filters.get("scoring", {})
        min_apply = float(scoring_cfg.get("min_apply_score", 60.0))
        max_top = int(scoring_cfg.get("max_top_list", top_n))
        limit = min(top_n, max_top) if top_n else max_top
        startup_ratio = float(filters.get("employer_mix", {}).get("target_startup_ratio", 0.6))
        today = dt.date.today().isoformat()

        with self.db.session() as sess:
            rows = sess.execute(
                select(JobPosting, JobEvaluation)
                .join(JobEvaluation, JobEvaluation.job_id == JobPosting.id)
                .where(JobEvaluation.eligible.is_(True))
            ).all()

            apply_rows = [
                (j, e)
                for j, e in rows
                if e.recommendation == "APPLY" and e.role_family_match and e.match_score >= min_apply
            ]
            ranked = select_employer_mix(apply_rows, limit=limit, startup_ratio=startup_ratio)

            verify_rows = [
                (j, e)
                for j, e in rows
                if e.recommendation == "VERIFY_MANUALLY" and e.role_family_match
            ]
            verify_rows.sort(key=lambda x: x[1].match_score, reverse=True)
            verify_top = verify_rows[:15]

            # Persist first_reported_date on first appearance; preserve earlier date on repeat runs
            for _, e in ranked + verify_top:
                if not e.first_reported_date:
                    e.first_reported_date = today

            def _pack(j: JobPosting, e: JobEvaluation) -> tuple[Any, ...]:
                comp_disp = j.compensation_inr_display
                if j.compensation_raw and comp_disp != "unknown" and j.compensation_raw not in comp_disp:
                    comp_disp = f"{comp_disp} (raw: {j.compensation_raw})"
                return (
                    j.id,
                    j.company,
                    j.title,
                    j.location,
                    j.work_mode or "unknown",
                    j.internship_dates or "not stated",
                    j.deadline or "not stated",
                    comp_disp,
                    j.experience_required or "not stated",
                    e.match_score,
                    e.recommendation,
                    e.batch_evidence,
                    e.verify_batch_manually,
                    e.score_breakdown,
                    e.recommended_track,
                    e.reasons,
                    j.apply_url,
                    e.first_reported_date or today,
                    (e.first_reported_date or today) == today,
                )

            top_ids = [_pack(j, e) for j, e in ranked]
            verify_items = [
                {
                    "job_id": item[0],
                    "company": item[1],
                    "title": item[2],
                    "location": item[3],
                    "work_mode": item[4],
                    "internship_dates": item[5],
                    "deadline": item[6],
                    "compensation": item[7],
                    "experience_required": item[8],
                    "match_score": item[9],
                    "recommendation": item[10],
                    "batch_evidence": item[11],
                    "verify_batch_manually": item[12],
                    "score_breakdown": item[13],
                    "recommended_track": item[14],
                    "reasons": item[15],
                    "apply_url": item[16],
                    "first_reported_date": item[17],
                    "is_new_today": item[18],
                }
                for item in (_pack(j, e) for j, e in verify_top)
            ]

        prepared: list[dict[str, Any]] = []
        for (
            job_id, company, title, loc, work_mode, intern_dates, deadline, comp,
            exp_req, score, rec, batch_ev, verify_batch, breakdown, track, reasons,
            url, first_rep, is_new_today,
        ) in top_ids:
            with self.db.session() as sess:
                job = sess.get(JobPosting, job_id)
                existing_res = (
                    sess.execute(
                        select(ResumeArtifact).where(ResumeArtifact.job_id == job_id).order_by(ResumeArtifact.id.desc())
                    )
                    .scalars()
                    .first()
                )
                existing_cl = (
                    sess.execute(
                        select(CoverLetterArtifact).where(CoverLetterArtifact.job_id == job_id).order_by(CoverLetterArtifact.id.desc())
                    )
                    .scalars()
                    .first()
                )

            if (
                existing_res
                and existing_res.track == track
                and existing_res.pdf_path not in ("", "deleted")
                and Path(existing_res.pdf_path).is_file()
            ):
                notes_json = existing_res.fact_check_notes or {}
                res_info = {
                    "version_name": existing_res.version_name,
                    "pdf_path": existing_res.pdf_path,
                    "coverage_before": notes_json.get("coverage_before"),
                    "coverage_after": notes_json.get("coverage_after"),
                    "ats_keyword_coverage": (notes_json.get("coverage_after") or {}).get("coverage_percent"),
                    "weak_fit": bool((notes_json.get("coverage_after") or {}).get("weak_fit", False)),
                    "skipped": True,
                }
            else:
                res_info = self.resume.build_track_version(track, job=job)

            if (
                existing_cl
                and existing_cl.pdf_path not in ("", "deleted")
                and Path(existing_cl.pdf_path).is_file()
            ):
                cl_info = {"version_name": existing_cl.version_name, "pdf_path": existing_cl.pdf_path, "text_path": existing_cl.text_path, "skipped": True}
            elif generate_cover_letters:
                with self.db.session() as sess:
                    job_obj = sess.get(JobPosting, job_id)
                    cl_info = self.cover_letter.generate_for_job(job_obj, use_llm=use_llm)
            else:
                cl_info = {"version_name": "", "pdf_path": "", "text_path": "", "skipped_optional": True}

            status = "Resume Prepared"
            if open_forms:
                auto_res = self.automation.run(
                    job_id=job_id,
                    resume_pdf=res_info["pdf_path"],
                    cover_letter_pdf=cl_info.get("pdf_path", ""),
                )
                if auto_res.ok:
                    status = "Ready for Review"

            track_info = self.tracker.upsert_application(
                job_id=job_id,
                status=status,
                resume_version=res_info["version_name"],
                cover_letter_version=cl_info["version_name"],
            )
            prepared.append(
                {
                    "job_id": job_id,
                    "app_code": track_info["app_code"],
                    "company": company,
                    "title": title,
                    "location": loc,
                    "work_mode": work_mode,
                    "internship_dates": intern_dates,
                    "deadline": deadline,
                    "compensation": comp,
                    "experience_required": exp_req,
                    "match_score": score,
                    "recommendation": rec,
                    "batch_evidence": batch_ev,
                    "verify_batch_manually": verify_batch,
                    "score_breakdown": breakdown,
                    "recommended_track": track,
                    "reasons": reasons,
                    "apply_url": url,
                    "first_reported_date": first_rep,
                    "is_new_today": is_new_today,
                    "resume_pdf": res_info["pdf_path"],
                    "cover_letter_pdf": cl_info.get("pdf_path", ""),
                    "ats_keyword_coverage": res_info.get("ats_keyword_coverage"),
                    "coverage_before": res_info.get("coverage_before"),
                    "coverage_after": res_info.get("coverage_after"),
                    "weak_fit": res_info.get("weak_fit", False),
                    "status": track_info["status"],
                }
            )

        # Prepare interview material for any applications that progressed to Assessment or Interview
        interview_preps: list[dict[str, Any]] = []
        with self.db.session() as sess:
            progressed = sess.execute(
                select(Application).where(Application.status.in_(["Assessment", "Interview"]))
            ).scalars().all()
            progressed_codes = [
                a.app_code
                for a in progressed
                if sess.execute(select(InterviewPrep).where(InterviewPrep.application_id == a.id)).scalar_one_or_none() is None
            ]
        for code in progressed_codes:
            interview_preps.append(self.interview_prep.generate_for_application(code, use_llm=use_llm))

        xlsx_path = self.tracker.export_excel()
        return {
            "discovery": disc_res.to_dict(),
            "evaluation": eval_res.to_dict(),
            "top_matches": prepared,
            "verify_manually_matches": verify_items,
            "min_apply_score": min_apply,
            "interview_preps_created": interview_preps,
            "tracker_xlsx": str(xlsx_path),
            "source_health": disc_res.data.get("source_health", []),
            "manual_sources": disc_res.data.get("manual_sources", []),
        }
