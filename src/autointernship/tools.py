"""Phase 1: Typed, schema-validated, timeout-bounded, non-destructive tool registry for agentic execution."""

from __future__ import annotations

import concurrent.futures
import json
import logging
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

from pydantic import BaseModel, Field

from autointernship.agents.automation import ApplicationAutomationAgent
from autointernship.agents.cover_letter import CoverLetterAgent
from autointernship.agents.discovery import JobDiscoveryAgent
from autointernship.agents.evaluation import evaluate_posting, score_tracks
from autointernship.agents.outreach import OutreachManager
from autointernship.agents.resume import (
    TRACKS,
    ResumeTailoringAgent,
    fact_check_text,
    verify_claims as code_verify_claims,
)
from autointernship.agents.tracker import TrackerAgent, format_plain_apply_url
from autointernship.config import Settings, load_filters, load_master_facts, load_profile
from autointernship.db import Database
from autointernship.jd_tailoring import classify_jd_keywords, compute_ats_coverage
from autointernship.latex_renderer import (
    check_pdf_parse as code_check_pdf_parse,
    compile_latex_to_pdf,
    extract_pdf_text_pymupdf,
    measure_pdf_layout,
    resolve_pdflatex,
)
from autointernship.models import APPLICATION_STATUSES, JobPosting, ResumeArtifact
from autointernship.self_assessed import load_self_assessed

logger = logging.getLogger(__name__)

# Actions that MUST NEVER exist in TOOL_REGISTRY
FORBIDDEN_TOOL_NAMES = frozenset(
    {
        "submit_application",
        "click_submit",
        "apply_now",
        "send_email",
        "send_message",
        "send_outreach",
        "tick_consent",
        "sign_form",
        "bypass_captcha",
        "scrape_linkedin",
        "guess_email",
        "login_account",
    }
)

_SECRET_PAT = re.compile(r"(?:gsk_[A-Za-z0-9_-]{8,}|AIza[A-Za-z0-9_-]{10,}|sk-or-[A-Za-z0-9_-]{8,})")


def _redact(text: str) -> str:
    return _SECRET_PAT.sub("[REDACTED]", text)


# ---------- Pydantic Input Schemas (strict validation + JSON schema generation) ----------

class FetchJobsInput(BaseModel):
    max_companies: Optional[int] = Field(default=10, ge=0, le=300, description="Max company sources to query (0 uses only local feeds/stubs).")
    verify_urls: bool = Field(default=False, description="Verify posting URLs remain active.")
    include_remote_apis: bool = Field(default=False, description="Include enabled public remote JSON feeds.")
    include_careerpilot: bool = Field(default=True, description="Include read-only CareerPilot local DB adapter.")


class JobIdInput(BaseModel):
    job_id: int = Field(..., ge=1, description="Database JobPosting ID.")


class SearchFactsInput(BaseModel):
    query: str = Field(..., min_length=1, max_length=200, description="Keyword or topic to search across verified facts and confirmed self-assessed skills.")


class TailorResumeInput(BaseModel):
    job_id: int = Field(..., ge=1, description="Target JobPosting ID.")
    track: Optional[str] = Field(default=None, description="Optional variant track; auto-selected if omitted.")


class CompileResumePdfInput(BaseModel):
    tex_path: str = Field(..., min_length=1, description="Path to an existing .tex file inside project output/resumes directories.")
    pdf_path: Optional[str] = Field(default=None, description="Optional target PDF path (defaults beside tex_path).")


class PdfPathInput(BaseModel):
    pdf_path: str = Field(..., min_length=1, description="Path to a compiled PDF file.")


class KeywordCoverageInput(BaseModel):
    job_id: int = Field(..., ge=1, description="JobPosting ID to extract weighted JD keywords from.")
    pdf_path: Optional[str] = Field(default=None, description="Compiled resume PDF path; if omitted uses latest saved PDF for job.")
    resume_text: Optional[str] = Field(default=None, description="Optional plain text override when testing before compilation.")


class GenerateCoverLetterInput(BaseModel):
    job_id: int = Field(..., ge=1, description="JobPosting ID (rejected jobs are automatically refused).")
    questions: list[str] = Field(default_factory=list, description="Optional screening questions to answer from verified facts.")


class VerifyClaimsInput(BaseModel):
    text: str = Field(..., min_length=1, description="Text of resume summary, cover letter, or outreach draft to audit.")
    target_company: str = Field(default="", description="Target company name.")
    target_title: str = Field(default="", description="Target role title.")
    allow_user_verbatim_summary: bool = Field(default=False, description="Only true for exact Overleaf content-quality summary.")


class ListTrackerInput(BaseModel):
    status: Optional[str] = Field(default=None, description="Optional status filter.")


class UpdateTrackerInput(BaseModel):
    app_code: Optional[str] = Field(default=None, description="Existing APP code (e.g. APP0010) to update.")
    job_id: Optional[int] = Field(default=None, ge=1, description="JobPosting ID when upserting a new tracker row.")
    status: str = Field(default="Shortlisted", description="Target application status.")
    notes: str = Field(default="", description="Optional note.")
    human_confirmed: bool = Field(default=False, description="Must be True before marking status='Applied'.")


class FillFormDryRunInput(BaseModel):
    job_id: int = Field(..., ge=1, description="JobPosting ID to autofill in a headed Chromium window (NEVER clicks Submit).")
    resume_pdf: str = Field(default="", description="Optional resume PDF override.")
    cover_letter_pdf: str = Field(default="", description="Optional cover letter PDF override.")


class DraftOutreachInput(BaseModel):
    contact_id: int = Field(..., ge=1, description="OutreachContact ID.")
    job_id: int = Field(..., ge=1, description="JobPosting ID.")
    channel: str = Field(default="email", description="One of: email, linkedin_connect, linkedin_followup, referral_request.")
    allow_unverified: bool = Field(default=False, description="Allow drafting on VERIFY_MANUALLY jobs only with user confirmation.")
    override_referred: bool = Field(default=False, description="Bypass active-referral company lock if user explicitly overrides.")


class ListFollowupsInput(BaseModel):
    min_days_elapsed: int = Field(default=7, ge=7, le=60, description="Minimum days since Sent (enforced >= 7 days).")


@dataclass
class TypedTool:
    name: str
    description: str
    args_schema: type[BaseModel]
    func: Callable[[BaseModel, Settings, Database], dict[str, Any]]
    timeout_seconds: float = 45.0

    def json_schema(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "parameters": self.args_schema.model_json_schema(),
            "timeout_seconds": self.timeout_seconds,
        }


class ToolExecutionError(RuntimeError):
    pass


class ToolRegistry:
    """Validated, logged, timeout-enforced registry of non-destructive AutoInternshipAI tools."""

    def __init__(self, settings: Settings | None = None, db: Database | None = None) -> None:
        self.settings = settings or Settings()
        self.db = db or Database(settings=self.settings)
        self.db.init_db()
        self.call_log: list[dict[str, Any]] = []
        self._tools: dict[str, TypedTool] = self._build_tools()
        self.assert_no_unsafe_tools()

    def _build_tools(self) -> dict[str, TypedTool]:
        tools = [
            TypedTool(
                name="fetch_jobs",
                description="Run JobDiscoveryAgent on configured permitted APIs/feeds (respects robots.txt; never scrapes LinkedIn).",
                args_schema=FetchJobsInput,
                func=self._fetch_jobs,
                timeout_seconds=120.0,
            ),
            TypedTool(
                name="apply_hard_filters",
                description="Run mandatory code-level hard filters (India-only, batch, experience, seniority, employment type, role family). Cannot be overridden.",
                args_schema=JobIdInput,
                func=self._apply_hard_filters,
                timeout_seconds=15.0,
            ),
            TypedTool(
                name="score_job",
                description="Compute deterministic match score (0-100), track scores, and breakdown AFTER hard filters.",
                args_schema=JobIdInput,
                func=self._score_job,
                timeout_seconds=15.0,
            ),
            TypedTool(
                name="get_job",
                description="Fetch full job posting fields and latest evaluation from SQLite by job_id.",
                args_schema=JobIdInput,
                func=self._get_job,
                timeout_seconds=10.0,
            ),
            TypedTool(
                name="search_facts",
                description="Search master_resume_facts.json, profile skills, and confirmed skills_self_assessed.json by keyword.",
                args_schema=SearchFactsInput,
                func=self._search_facts,
                timeout_seconds=10.0,
            ),
            TypedTool(
                name="tailor_resume",
                description="Select verified projects/skills for job_id, run JD-aware tailoring and LaTeX 1-page compilation, and compute ATS coverage.",
                args_schema=TailorResumeInput,
                func=self._tailor_resume,
                timeout_seconds=90.0,
            ),
            TypedTool(
                name="compile_resume_pdf",
                description="Compile a LaTeX .tex resume to 1-page PDF using MiKTeX pdflatex and return PyMuPDF layout metrics.",
                args_schema=CompileResumePdfInput,
                func=self._compile_resume_pdf,
                timeout_seconds=70.0,
            ),
            TypedTool(
                name="check_pdf_parse",
                description="Verify compiled PDF reading order, absence of broken characters, and preserved hyperlinks via PyMuPDF.",
                args_schema=PdfPathInput,
                func=self._check_pdf_parse,
                timeout_seconds=15.0,
            ),
            TypedTool(
                name="keyword_coverage",
                description="Compute weighted ATS keyword coverage (before/after, matched strong/self-assessed, missing, weak_fit) on compiled PDF text.",
                args_schema=KeywordCoverageInput,
                func=self._keyword_coverage,
                timeout_seconds=20.0,
            ),
            TypedTool(
                name="generate_cover_letter",
                description="Generate a 100-150 word fact-grounded cover letter draft (blocks REJECT jobs; never sends).",
                args_schema=GenerateCoverLetterInput,
                func=self._generate_cover_letter,
                timeout_seconds=30.0,
            ),
            TypedTool(
                name="verify_claims",
                description="Audit text sentence-by-sentence against master_resume_facts.json and confirmed self-assessed skills.",
                args_schema=VerifyClaimsInput,
                func=self._verify_claims,
                timeout_seconds=15.0,
            ),
            TypedTool(
                name="list_tracker",
                description="List tracked applications from SQLite with Apply URL and status.",
                args_schema=ListTrackerInput,
                func=self._list_tracker,
                timeout_seconds=15.0,
            ),
            TypedTool(
                name="update_tracker",
                description="Update or insert tracker application row and export tracker.xlsx (requires human_confirmed=True for status='Applied').",
                args_schema=UpdateTrackerInput,
                func=self._update_tracker,
                timeout_seconds=20.0,
            ),
            TypedTool(
                name="fill_form_dry_run",
                description="Open headed Chromium Playwright session, autofill verified profile fields only, capture screenshot, and STOP BEFORE SUBMIT.",
                args_schema=FillFormDryRunInput,
                func=self._fill_form_dry_run,
                timeout_seconds=60.0,
            ),
            TypedTool(
                name="draft_outreach",
                description="Create a strictly linted outreach draft (.txt/.eml/mailto/compose-draft only; NEVER sends any message).",
                args_schema=DraftOutreachInput,
                func=self._draft_outreach,
                timeout_seconds=25.0,
            ),
            TypedTool(
                name="list_followups",
                description="List Sent outreach records eligible for a single follow-up (>= 7 days elapsed, no reply).",
                args_schema=ListFollowupsInput,
                func=self._list_followups,
                timeout_seconds=10.0,
            ),
        ]
        return {t.name: t for t in tools}

    def assert_no_unsafe_tools(self) -> None:
        bad = set(self._tools.keys()) & FORBIDDEN_TOOL_NAMES
        if bad:
            raise AssertionError(f"Unsafe tools found in registry: {sorted(bad)}")

    def list_schemas(self) -> list[dict[str, Any]]:
        return [t.json_schema() for t in self._tools.values()]

    def tool_names(self) -> list[str]:
        return list(self._tools.keys())

    def invoke(self, name: str, raw_args: dict[str, Any] | BaseModel | None = None, timeout_override: float | None = None) -> dict[str, Any]:
        if name in FORBIDDEN_TOOL_NAMES or name not in self._tools:
            raise KeyError(f"Tool '{name}' is unavailable or prohibited.")
        tool = self._tools[name]
        args_dict = raw_args.model_dump() if isinstance(raw_args, BaseModel) else (raw_args or {})
        validated = tool.args_schema.model_validate(args_dict)
        timeout = timeout_override if timeout_override is not None else tool.timeout_seconds

        t0 = time.monotonic()
        status = "ok"
        err_msg = ""
        try:
            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                fut = pool.submit(tool.func, validated, self.settings, self.db)
                result = fut.result(timeout=timeout)
            return result
        except concurrent.futures.TimeoutError:
            status = "timeout"
            err_msg = f"Tool '{name}' exceeded timeout ({timeout}s)"
            raise TimeoutError(err_msg)
        except Exception as exc:
            status = "error"
            err_msg = _redact(f"{type(exc).__name__}: {exc}")
            raise
        finally:
            dur_ms = round((time.monotonic() - t0) * 1000.0, 2)
            entry = {
                "tool": name,
                "status": status,
                "duration_ms": dur_ms,
                "args": _redact(json.dumps(validated.model_dump(), default=str))[:400],
                "error": err_msg,
            }
            self.call_log.append(entry)
            logger.info("Tool call %s -> %s (%sms)", name, status, dur_ms)

    # ---------- Concrete Tool Implementations (delegating cleanly to existing modules) ----------

    @staticmethod
    def _fetch_jobs(args: FetchJobsInput, settings: Settings, db: Database) -> dict[str, Any]:
        res = JobDiscoveryAgent(db=db, settings=settings).run(
            max_companies=args.max_companies,
            verify_urls=args.verify_urls,
            include_remote_apis=args.include_remote_apis,
            include_careerpilot=args.include_careerpilot,
        )
        return {"ok": res.ok, "summary": res.summary, **res.data}

    @staticmethod
    def _apply_hard_filters(args: JobIdInput, settings: Settings, db: Database) -> dict[str, Any]:
        profile = load_profile(settings)
        filters = load_filters(settings)
        with db.session() as sess:
            job = sess.get(JobPosting, args.job_id)
            if job is None:
                raise ValueError(f"Job {args.job_id} not found.")
            ev = evaluate_posting(job, profile, filters)
        return {
            "job_id": args.job_id,
            "eligible": ev["eligible"],
            "recommendation": "REJECT" if not ev["eligible"] else ev["recommendation"],
            "hard_reject_reasons": ev["hard_reject_reasons"],
            "exact_reject_phrases": ev["exact_reject_phrases"],
            "batch_evidence": ev["batch_evidence"],
            "verify_batch_manually": ev["verify_batch_manually"],
        }

    @staticmethod
    def _score_job(args: JobIdInput, settings: Settings, db: Database) -> dict[str, Any]:
        profile = load_profile(settings)
        filters = load_filters(settings)
        with db.session() as sess:
            job = sess.get(JobPosting, args.job_id)
            if job is None:
                raise ValueError(f"Job {args.job_id} not found.")
            ev = evaluate_posting(job, profile, filters)
            best_track, track_scores, track_reason = score_tracks(job.title or "", job.description or "")
        return {
            "job_id": args.job_id,
            "eligible": ev["eligible"],
            "match_score": ev["match_score"],
            "recommendation": ev["recommendation"],
            "score_breakdown": ev["score_breakdown"],
            "reasons": ev["reasons"],
            "recommended_track": best_track,
            "track_scores": track_scores,
            "track_reason": track_reason,
            "exact_reject_phrases": ev["exact_reject_phrases"],
        }

    @staticmethod
    def _get_job(args: JobIdInput, settings: Settings, db: Database) -> dict[str, Any]:
        with db.session() as sess:
            job = sess.get(JobPosting, args.job_id)
            if job is None:
                raise ValueError(f"Job {args.job_id} not found.")
            ev = job.evaluation
            return {
                "job_id": job.id,
                "company": job.company,
                "title": job.title,
                "location": job.location,
                "work_mode": job.work_mode,
                "job_type": job.job_type,
                "compensation": job.compensation_inr_display,
                "internship_dates": job.internship_dates,
                "apply_url": job.apply_url,
                "plain_apply_url": format_plain_apply_url(job.apply_url),
                "description": job.description,
                "evaluation": (
                    {
                        "eligible": ev.eligible,
                        "match_score": ev.match_score,
                        "recommendation": ev.recommendation,
                        "recommended_track": ev.recommended_track,
                        "batch_evidence": ev.batch_evidence,
                        "exact_reject_phrases": ev.exact_reject_phrases,
                        "score_breakdown": ev.score_breakdown,
                    }
                    if ev
                    else None
                ),
            }

    @staticmethod
    def _search_facts(args: SearchFactsInput, settings: Settings, db: Database) -> dict[str, Any]:
        q = args.query.strip().lower()
        facts = load_master_facts(settings)
        profile = load_profile(settings)
        sa = load_self_assessed(settings)
        matches: list[dict[str, Any]] = []

        for p in facts.get("projects", []):
            blob = f"{p.get('name', '')} {' '.join(p.get('stack', []))} {' '.join(p.get('bullets', []))}".lower()
            if q in blob:
                matches.append({"kind": "project", "source": p.get("source", "master_resume_facts"), "name": p["name"], "stack": p.get("stack", []), "bullets": p.get("bullets", [])})
        for cat, items in facts.get("skills", {}).items():
            hits = [it for it in items if q in it.lower() or q in cat.lower()]
            if hits:
                matches.append({"kind": "verified_skill", "source": "master_resume_facts", "category": cat, "skills": hits})
        prof_hits = [s for s in profile.get("skills", []) if q in s.lower()]
        if prof_hits:
            matches.append({"kind": "profile_skill", "source": "profile.json", "skills": prof_hits})
        for ach in facts.get("achievements", []):
            if q in ach.lower():
                matches.append({"kind": "achievement", "source": "master_resume_facts", "text": ach})
        for cert in facts.get("certifications", []):
            if q in cert.lower():
                matches.append({"kind": "certification", "source": "master_resume_facts", "text": cert})
        for entry in sa:
            if q in entry["skill"].lower() or q in entry["evidence"].lower():
                matches.append({"kind": "self_assessed", "source": "skills_self_assessed.json", **entry})

        return {"query": args.query, "count": len(matches), "matches": matches}

    @staticmethod
    def _tailor_resume(args: TailorResumeInput, settings: Settings, db: Database) -> dict[str, Any]:
        if args.track and args.track not in TRACKS:
            raise ValueError(f"Unknown resume track '{args.track}'. Allowed: {TRACKS}")
        res = ResumeTailoringAgent(db=db, settings=settings).run(job_id=args.job_id, track=args.track)
        if not res.ok:
            raise ValueError(res.summary)
        return res.data["artifacts"][0]

    @staticmethod
    def _compile_resume_pdf(args: CompileResumePdfInput, settings: Settings, db: Database) -> dict[str, Any]:
        tex_p = Path(args.tex_path).resolve()
        if not tex_p.is_file():
            raise FileNotFoundError(f"TeX file not found: {tex_p}")
        allowed_roots = [settings.output_dir.resolve(), settings.resumes_dir.resolve(), settings.project_root.resolve()]
        if not any(r == tex_p or r in tex_p.parents for r in allowed_roots):
            raise PermissionError("Refusing to compile TeX file outside AutoInternshipAI workspace.")
        pdf_p = Path(args.pdf_path).resolve() if args.pdf_path else tex_p.with_suffix(".pdf")
        exe = resolve_pdflatex(settings)
        compile_latex_to_pdf(tex_p.read_text(encoding="utf-8"), pdf_p, tex_out=None, pdflatex_exe=exe, timeout_seconds=60)
        layout = measure_pdf_layout(pdf_p)
        return {"pdf_path": str(pdf_p), "tex_path": str(tex_p), **layout}

    @staticmethod
    def _check_pdf_parse(args: PdfPathInput, settings: Settings, db: Database) -> dict[str, Any]:
        pdf_p = Path(args.pdf_path)
        if not pdf_p.is_file():
            raise FileNotFoundError(f"PDF not found: {pdf_p}")
        return code_check_pdf_parse(pdf_p)

    @staticmethod
    def _keyword_coverage(args: KeywordCoverageInput, settings: Settings, db: Database) -> dict[str, Any]:
        profile = load_profile(settings)
        master = load_master_facts(settings)
        sa = load_self_assessed(settings)
        pdf_path = args.pdf_path
        with db.session() as sess:
            job = sess.get(JobPosting, args.job_id)
            if job is None:
                raise ValueError(f"Job {args.job_id} not found.")
            if not pdf_path and not args.resume_text:
                ra = sess.query(ResumeArtifact).filter_by(job_id=args.job_id).order_by(ResumeArtifact.id.desc()).first()
                if ra and ra.pdf_path != "deleted" and Path(ra.pdf_path).is_file():
                    pdf_path = ra.pdf_path
            classified = classify_jd_keywords(job.title or "", job.description or "", master, profile, sa)

        if args.resume_text:
            text = args.resume_text
        elif pdf_path and Path(pdf_path).is_file():
            text = extract_pdf_text_pymupdf(Path(pdf_path))
        else:
            raise ValueError("Provide pdf_path or resume_text, or tailor a resume for this job first.")

        cov = compute_ats_coverage(text, classified)
        return {"job_id": args.job_id, "pdf_path": pdf_path or "", "classified": classified, **cov}

    @staticmethod
    def _generate_cover_letter(args: GenerateCoverLetterInput, settings: Settings, db: Database) -> dict[str, Any]:
        res = CoverLetterAgent(db=db, settings=settings).run(job_id=args.job_id, questions=args.questions)
        if not res.ok:
            raise ValueError(res.summary)
        return res.data

    @staticmethod
    def _verify_claims(args: VerifyClaimsInput, settings: Settings, db: Database) -> dict[str, Any]:
        profile = load_profile(settings)
        master = load_master_facts(settings)
        sa = load_self_assessed(settings)
        claims = code_verify_claims(
            args.text,
            master,
            profile,
            llm=None,
            target_company=args.target_company,
            target_title=args.target_title,
            allow_user_verbatim_summary=args.allow_user_verbatim_summary,
        )
        target_tokens = re.findall(r"[A-Za-z0-9]+", f"{args.target_company} {args.target_title}")
        facts_for_fc = {**master, **({"_target_context": target_tokens} if target_tokens else {})}
        fc = fact_check_text(f"{profile.get('email', '')} {args.text}", facts_for_fc, profile, self_assessed=sa)
        return {
            "passed": bool(claims["passed"] and fc["passed"]),
            "claims_table": claims["claims_table"],
            "flagged_sentences": claims["flagged_sentences"],
            "fact_check": fc,
        }

    @staticmethod
    def _list_tracker(args: ListTrackerInput, settings: Settings, db: Database) -> dict[str, Any]:
        data = TrackerAgent(db=db, settings=settings).summary()
        if args.status:
            data["applications"] = [a for a in data["applications"] if a["status"].lower() == args.status.lower()]
            data["filtered_count"] = len(data["applications"])
        return data

    @staticmethod
    def _update_tracker(args: UpdateTrackerInput, settings: Settings, db: Database) -> dict[str, Any]:
        if args.status not in APPLICATION_STATUSES:
            raise ValueError(f"Invalid status '{args.status}'. Allowed: {APPLICATION_STATUSES}")
        if args.status == "Applied" and not args.human_confirmed:
            raise PermissionError("Refusing to mark status='Applied' automatically without human_confirmed=True.")
        ta = TrackerAgent(db=db, settings=settings)
        if args.app_code:
            res = ta.update_status(args.app_code, args.status, notes=args.notes or None)
        elif args.job_id is not None:
            res = ta.upsert_application(job_id=args.job_id, status=args.status, notes=args.notes)
        else:
            raise ValueError("Either app_code or job_id is required.")
        xlsx = ta.export_excel()
        return {**res, "tracker_xlsx": str(xlsx)}

    @staticmethod
    def _fill_form_dry_run(args: FillFormDryRunInput, settings: Settings, db: Database) -> dict[str, Any]:
        # Strictly headed dry run: NEVER clicks Submit/Apply/Send, leaves consent/EEO/salary blank
        res = ApplicationAutomationAgent(db=db, settings=settings).run(
            job_id=args.job_id,
            resume_pdf=args.resume_pdf,
            cover_letter_pdf=args.cover_letter_pdf,
            headless=False,
            wait_for_user=False,
        )
        data = dict(res.data or {})
        data["submitted"] = False
        data["stopped_before_submit"] = True
        return data

    @staticmethod
    def _draft_outreach(args: DraftOutreachInput, settings: Settings, db: Database) -> dict[str, Any]:
        om = OutreachManager(db=db, settings=settings)
        res = om.draft_message(
            contact_id=args.contact_id,
            job_id=args.job_id,
            channel=args.channel,
            allow_unverified=args.allow_unverified,
            override_referred=args.override_referred,
        )
        res["sent"] = False
        return res

    @staticmethod
    def _list_followups(args: ListFollowupsInput, settings: Settings, db: Database) -> dict[str, Any]:
        om = OutreachManager(db=db, settings=settings)
        due = [d for d in om.followup_due() if d.get("days_elapsed", 0) >= args.min_days_elapsed]
        return {"min_days_elapsed": args.min_days_elapsed, "count": len(due), "due": due}
