"""Agent 4: Cover Letter and Application Answer Agent (fact-grounded, reusable answer bank, asks missing info)."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from reportlab.lib.pagesizes import letter
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import inch
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer
from sqlalchemy import select

from autointernship.agents.base import AgentResult, BaseAgent
from autointernship.agents.evaluation import recommend_track
from autointernship.agents.resume import TRACK_META, fact_check_text, format_claims_table_markdown, verify_claims
from autointernship.models import AnswerBankEntry, CoverLetterArtifact, JobPosting
from autointernship.utils.naming import resolve_job_paths


def _safe_name(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]+", "_", text).strip("_")[:60] or "role"


def _pick_relevant_project(job: JobPosting, master_facts: dict[str, Any]) -> dict[str, Any]:
    projects = master_facts.get("projects", [])
    if not projects:
        return {"name": "AI Job Search Agent", "bullets": ["Built job discovery pipelines integrating Greenhouse and Lever sources."]}
    title_low = (job.title or "").lower()
    jd = f"{job.title} {job.description}".lower()
    is_ui_frontend = any(k in title_low for k in ("ui", "frontend", "front-end", "front end", "react", "full stack", "fullstack"))

    def _proj_key(p: dict[str, Any]) -> tuple[int, int]:
        pid = p.get("id", "")
        stack_all = " ".join(list(p.get("stack", [])) + list(p.get("overleaf_stack", []))).lower()
        stack_hits = sum(1 for s in (list(p.get("stack", [])) + list(p.get("overleaf_stack", []))) if s.lower() in jd)
        if is_ui_frontend:
            # For UI/frontend roles, prioritize React / frontend / UI projects dynamically
            is_react_ui = any(k in stack_all for k in ("react", "typescript", "frontend", "next.js", "tailwind"))
            is_ui_tag = "fullstack" in [str(tg).lower() for tg in p.get("tags", [])]
            has_mlops_focus = any(k in stack_all for k in ("mlflow", "prometheus", "drift"))
            if is_react_ui and not has_mlops_focus:
                ui_boost = 200
            elif is_react_ui or is_ui_tag:
                ui_boost = 100
            else:
                ui_boost = 0
            return (ui_boost, stack_hits)
        return (0, stack_hits)

    ranked = sorted(projects, key=_proj_key, reverse=True)
    return ranked[0]


def _render_letter_pdf(header: dict[str, Any], company: str, text: str, out_path: Path) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    styles = getSampleStyleSheet()
    s_hdr = ParagraphStyle("Hdr", parent=styles["Normal"], fontName="Helvetica-Bold", fontSize=12, leading=15)
    s_sub = ParagraphStyle("Sub", parent=styles["Normal"], fontName="Helvetica", fontSize=9, leading=12, spaceAfter=10)
    s_body = ParagraphStyle("Body", parent=styles["Normal"], fontName="Helvetica", fontSize=10.5, leading=14.5, spaceAfter=8)

    doc = SimpleDocTemplate(
        str(out_path),
        pagesize=letter,
        leftMargin=0.85 * inch,
        rightMargin=0.85 * inch,
        topMargin=0.75 * inch,
        bottomMargin=0.75 * inch,
    )
    story: list[Any] = [
        Paragraph(header.get("name", "Your Name"), s_hdr),
        Paragraph(f"{header.get('location', '')} | {header.get('phone', '')} | {header.get('email', '')}", s_sub),
        Paragraph(f"<b>{company}</b>", s_body),
        Spacer(1, 4),
    ]
    for para in [p.strip() for p in text.split("\n\n") if p.strip()]:
        story.append(Paragraph(para.replace("\n", "<br/>"), s_body))
    doc.build(story)


class CoverLetterAgent(BaseAgent):
    name = "cover_letter"

    def seed_answer_bank(self) -> int:
        profile = self.profile()
        entries = list(profile.get("savedAnswers", []))
        edu_prof = (profile.get("education") or [{}])[0] if isinstance(profile.get("education"), list) else {}
        entries.extend(
            [
                {"match": "full name", "answer": profile.get("fullName", "Your Name")},
                {"match": "email", "answer": profile.get("email", "")},
                {"match": "phone", "answer": profile.get("phone", "")},
                {"match": "location", "answer": profile.get("location", "")},
                {"match": "github", "answer": profile.get("github", "")},
                {"match": "linkedin", "answer": profile.get("linkedin", "")},
                {"match": "leetcode", "answer": profile.get("leetcode", "")},
                {"match": "school", "answer": edu_prof.get("institution", "Your University")},
                {"match": "degree", "answer": edu_prof.get("degree", "B.Tech in Computer Science and Engineering")},
                {"match": "availability internship", "answer": profile.get("availability", {}).get("internship_start", "Available immediately for internships (2 to 6 months flexible).")},
                {"match": "availability full time", "answer": f"{profile.get('graduationYear', 2027)} graduate."},
            ]
        )
        added = 0
        with self.db.session() as sess:
            for item in entries:
                key = item.get("match", "").strip().lower()
                ans = item.get("answer", "").strip()
                if not key or not ans:
                    continue
                existing = sess.execute(select(AnswerBankEntry).where(AnswerBankEntry.question_key == key)).scalar_one_or_none()
                if existing is None:
                    sess.add(AnswerBankEntry(question_key=key, question_text=key, answer_text=ans, source="profile"))
                    added += 1
        return added

    def answer_question(self, question: str, job: JobPosting | None = None) -> tuple[str | None, str | None]:
        """Return (answer, missing_info_prompt). Never invents missing facts."""
        q = question.strip()
        ql = q.lower()
        profile = self.profile()

        # Explicit TODO fields must be asked instead of invented
        if any(k in ql for k in ("notice period", "current ctc", "expected ctc", "street address", "postal code", "zip code")):
            if "notice period" in ql and str(profile.get("noticePeriod", "TODO")).upper() == "TODO":
                return (None, f"Missing info for '{q}': notice period is marked TODO in profile.")
            if any(k in ql for k in ("postal", "zip")) and str(profile.get("postalCode", "TODO")).upper() == "TODO":
                return (None, f"Missing info for '{q}': postalCode is marked TODO in profile.")
            if "street" in ql and str(profile.get("street", "TODO")).upper() == "TODO":
                return (None, f"Missing info for '{q}': street address is marked TODO in profile.")

        with self.db.session() as sess:
            bank = sess.execute(select(AnswerBankEntry)).scalars().all()
            best = None
            best_len = 0
            for entry in bank:
                if entry.question_key in ql and len(entry.question_key) > best_len:
                    best = entry.answer_text
                    best_len = len(entry.question_key)
            if best:
                return (best, None)

        if any(k in ql for k in ("why", "interested", "project", "fit", "tell us about")):
            if job:
                proj = _pick_relevant_project(job, self.master_facts())
                bullet = proj["bullets"][0]
                return (
                    f"My work on {proj['name']} ({', '.join(proj.get('stack', []))}) aligns directly with {job.company}'s {job.title} role: {bullet}",
                    None,
                )
        return (None, f"Please provide an answer for: {q}")

    def generate_for_job(self, job: JobPosting, questions: list[str] | None = None, use_llm: bool = False) -> dict[str, Any]:
        # Rule: never generate cover letters for rejected jobs
        if job.evaluation is not None and (not job.evaluation.eligible or job.evaluation.recommendation == "REJECT"):
            raise ValueError(
                f"Refusing to generate cover letter for rejected job {job.id} ({job.company} - {job.title}): "
                f"{job.evaluation.hard_reject_reasons}"
            )

        self.seed_answer_bank()
        profile = self.profile()
        master_facts = self.master_facts()
        proj = _pick_relevant_project(job, master_facts)

        track = job.evaluation.recommended_track if (job.evaluation and job.evaluation.recommended_track) else recommend_track(job.title, job.description)
        focus_phrase = TRACK_META.get(track, TRACK_META["swe"])["focus"]

        edu_m = (master_facts.get("education") or [{}])[0]
        ed_school = edu_m.get("school", "Your University")
        ed_deg = edu_m.get("degree", "B.Tech in Computer Science and Engineering")
        ed_period = edu_m.get("period", "2023-2027")
        ed_cgpa = edu_m.get("cgpa", "N/A")
        grad_yr = profile.get("graduationYear", 2027)
        avail_line = (
            "I am available immediately for a 2 to 6 month internship."
            if job.job_type == "internship"
            else f"I am a {grad_yr} {ed_deg} graduate at {ed_school} (CGPA: {ed_cgpa})."
        )
        proj_short = proj["name"].split("–")[0].split("-")[0].strip()
        all_proj_names = ", ".join(p["name"].split("–")[0].split("-")[0].strip() for p in master_facts.get("projects", [])[:4]) or proj_short
        all_skills_top = ", ".join(
            [s for items in master_facts.get("skills", {}).values() for s in items[:3]][:8]
        ) or "Python, SQL, and Docker"
        ach_first = (master_facts.get("achievements") or [""])[0]
        ach_short = ach_first.split(":")[0].strip() if ach_first else ""
        ach_clause = f" I also earned {ach_short}." if ach_short else ""
        lc_note = master_facts.get("header", {}).get("leetcode_note", "")
        lc_clause = f" ({lc_note})" if lc_note else ""
        cand_name = profile.get("fullName", "Your Name")

        draft = (
            f"ADD A PERSONAL SENTENCE\n\n"
            f"Dear {job.company} Hiring Team,\n\n"
            f"I am applying for the {job.title} role at {job.company}, which fits my background in {focus_phrase}. "
            f"In {proj_short} ({', '.join(proj.get('stack', []))}), I {proj['bullets'][0][0].lower() + proj['bullets'][0][1:]}\n\n"
            f"Across engineering projects including {all_proj_names}, "
            f"I built software using {all_skills_top}{lc_clause}.{ach_clause}\n\n"
            f"{avail_line} I look forward to contributing to {job.company}'s engineering team.\n\n"
            f"Sincerely,\n{cand_name}"
        )

        # Keep deterministic draft strictly within 100-150 words
        wc = len(draft.split())
        if wc > 150:
            draft = (
                f"ADD A PERSONAL SENTENCE\n\n"
                f"Dear {job.company} Hiring Team,\n\n"
                f"I am applying for {job.title} at {job.company}, aligning with my work in {focus_phrase}. "
                f"In {proj_short} ({', '.join(proj.get('stack', [])[:4])}), I {proj['bullets'][0][0].lower() + proj['bullets'][0][1:]}\n\n"
                f"Across projects including {all_proj_names}, "
                f"I built applications using {all_skills_top}.{ach_clause}\n\n"
                f"{avail_line} I look forward to contributing to {job.company}.\n\n"
                f"Sincerely,\n{cand_name}"
            )

        llm_meta: dict[str, Any] = {}
        if use_llm:
            all_projs = "; ".join(
                f"{p['name'].split('–')[0].strip()} ({', '.join(p.get('stack', []))}): {p['bullets'][0]}"
                for p in master_facts.get("projects", [])
            )
            prompt = (
                f"Write a cover letter STRICTLY between 100 and 150 words for '{job.title}' at '{job.company}' ({job.location}), focusing on {focus_phrase}. "
                f"STRICT FACTUAL GUARD: Use ONLY verified facts, numbers, and skills from this list:\n"
                f"- Education: {ed_school}, {ed_deg}, {ed_period}, CGPA {ed_cgpa}\n"
                f"- Projects: {all_projs}\n"
                f"- Achievements: {'; '.join(master_facts.get('achievements', []))}\n"
                f"- Verified skills: {', '.join(s for items in master_facts.get('skills', {}).values() for s in items)} {lc_note}\n"
                f"- Certifications: {'; '.join(master_facts.get('certifications', []))}\n"
                f"- Availability: {avail_line}\n"
                f"EXACT TOKEN & WORD RULES:\n"
                f"1. Total word count MUST be between 100 and 150 words.\n"
                f"2. Write plain-text paragraphs ONLY (NO markdown bullets, NO ** bold formatting, use standard ASCII '-' only).\n"
                f"3. Preserve exact numbers and degree phrasing as given above.\n"
                f"4. Reference '{job.title}' verbatim; never invent claims about {job.company} not in the job title; cite exact certification names rather than 'cloud platforms'.\n"
                f"5. NEVER use overclaim words: 'hands-on experience', 'led', 'production', 'deployed', 'improved', 'spearheaded', 'architected', 'worked extensively', 'deep expertise', 'proven track record', 'seasoned', 'mastered'.\n"
                f"6. Start with 'Dear {job.company} Hiring Team,', end the final paragraph with '{avail_line} I look forward to contributing to {job.company}.', and sign off with 'Sincerely,\\n{cand_name}'.\n"
                f"Return ONLY the plain-text cover letter."
            )
            resp = self.llm.generate(prompt)
            llm_meta = {"llm_ok": resp.ok, "provider": resp.provider, "model": resp.model, "error": resp.error, "guard_passed": False}
            if resp.ok and resp.text:
                cand = resp.text.strip().replace("\u2011", "-")
                cand_wc = len(cand.split())
                company_tokens = {tok: tok for tok in re.findall(r"[A-Za-z0-9]+", job.company)}
                facts_with_company = {**master_facts, "_target_company": list(company_tokens.keys())}
                fc = fact_check_text(f"{profile.get('email', '')}\n{cand}", facts_with_company, profile)
                claims_llm = verify_claims(cand, master_facts, profile, llm=self.llm, target_company=job.company, target_title=job.title)
                wc_ok = 100 <= cand_wc <= 150
                llm_meta["guard_passed"] = fc["passed"] and claims_llm["passed"] and wc_ok
                llm_meta["word_count"] = cand_wc
                llm_meta["guard_details"] = fc
                llm_meta["claims_check"] = claims_llm
                if llm_meta["guard_passed"]:
                    draft = cand if cand.upper().startswith("ADD A PERSONAL SENTENCE") else f"ADD A PERSONAL SENTENCE\n\n{cand}"
                    if len(draft.split()) > 150:
                        draft = cand

        word_count = len(draft.split())
        if not (100 <= word_count <= 150):
            raise ValueError(f"Cover letter word count {word_count} outside required 100-150 word range.")

        final_claims = verify_claims(draft, master_facts, profile, llm=None, target_company=job.company, target_title=job.title)
        if not final_claims["passed"]:
            raise ValueError(f"Cover letter claim verification failed: {final_claims['flagged_sentences']}")

        answers: dict[str, str] = {}
        missing_questions: list[str] = []
        for q in questions or []:
            ans, miss = self.answer_question(q, job=job)
            if ans:
                answers[q] = ans
            if miss:
                missing_questions.append(miss)

        paths = resolve_job_paths(self.settings, job.company, job.title, job_id=job.id)
        out_dir = paths["job_dir"]
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / ".job_id").write_text(str(job.id), encoding="utf-8")

        version_name = f"{paths['file_stem']}_cover-letter"
        txt_path = paths["cover_txt"]
        pdf_path = paths["cover_pdf"]
        claims_path = paths["cover_claims"]
        answers_path = paths["answers_json"]

        txt_path.write_text(draft + "\n", encoding="utf-8")
        claims_path.write_text(format_claims_table_markdown(final_claims, title=f"Cover Letter Claims ({job.company})"), encoding="utf-8")
        import json
        answers_path.write_text(
            json.dumps({"answers": answers, "missing_info_questions": missing_questions}, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        _render_letter_pdf(master_facts.get("header", {}), job.company, draft, pdf_path)

        with self.db.session() as sess:
            art = CoverLetterArtifact(
                job_id=job.id,
                version_name=version_name,
                text_path=str(txt_path),
                pdf_path=str(pdf_path),
                content=draft,
                answers_json=answers,
                missing_info_questions=missing_questions,
            )
            sess.add(art)
            sess.flush()
            art_id = art.id

        return {
            "artifact_id": art_id,
            "version_name": version_name,
            "text_path": str(txt_path),
            "pdf_path": str(pdf_path),
            "claims_path": str(claims_path),
            "content": draft,
            "word_count": len(draft.split()),
            "answers": answers,
            "missing_info_questions": missing_questions,
            "claims_check": final_claims,
            "llm": llm_meta,
        }

    def run(self, job_id: int, questions: list[str] | None = None, use_llm: bool = False) -> AgentResult:
        with self.db.session() as sess:
            job = sess.get(JobPosting, job_id)
            if job is None:
                return AgentResult(agent=self.name, ok=False, summary=f"Job {job_id} not found.", errors=[f"Job {job_id} not found"])
            try:
                res = self.generate_for_job(job, questions=questions, use_llm=use_llm)
            except ValueError as exc:
                return AgentResult(agent=self.name, ok=False, summary=str(exc), errors=[str(exc)])
        return AgentResult(
            agent=self.name,
            ok=True,
            summary=f"Generated cover letter {res['version_name']} ({res['word_count']} words).",
            data=res,
        )
