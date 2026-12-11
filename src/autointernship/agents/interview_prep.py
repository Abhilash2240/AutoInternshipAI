"""Agent 7: Interview Preparation Agent (company & JD-specific technical + real project + HR + mock interview prep)."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from sqlalchemy import select

from autointernship.agents.base import AgentResult, BaseAgent
from autointernship.models import Application, InterviewPrep, JobPosting
from autointernship.utils.naming import resolve_job_paths


def _safe_name(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]+", "_", text).strip("_")[:60] or "role"


class InterviewPrepAgent(BaseAgent):
    name = "interview_prep"

    def generate_for_application(self, app_code: str, use_llm: bool = False) -> dict[str, Any]:
        master_facts = self.master_facts()
        profile = self.profile()

        with self.db.session() as sess:
            app = sess.execute(select(Application).where(Application.app_code == app_code)).scalar_one_or_none()
            if app is None:
                raise ValueError(f"Application {app_code} not found")
            job = sess.get(JobPosting, app.job_id)
            if job is None:
                raise ValueError(f"JobPosting {app.job_id} not found")

            jd = f"{job.title}\n{job.description}".lower()
            topics: list[str] = []
            if any(k in jd for k in ("dsa", "algorithm", "data structure", "software", "sde", "coding")):
                topics.append("DSA: Arrays, HashMaps, Trees/Graphs, Sliding Window, DP (align with your 250+ LeetCode practice in Python/Java).")
            if "python" in jd or True:
                topics.append("Python: decorators, async/await, generators, typing, pytest fixtures, memory/GIL basics.")
            if any(k in jd for k in ("sql", "postgres", "sqlite", "database", "data engineer")):
                topics.append("SQL & Databases: joins, window functions, indexing, query optimization, and relational schema design.")
            if any(k in jd for k in ("backend", "api", "fastapi", "rest", "docker")):
                topics.append("Backend & Systems: FastAPI dependency injection, REST status codes, SQLAlchemy ORM transactions, Docker Compose.")
            if any(k in jd for k in ("ai", "ml", "machine learning", "drift", "mlops")):
                topics.append("AI/ML: train/eval leakage, statistical drift monitoring, experiment tracking, and semantic embeddings.")
            if any(k in jd for k in ("genai", "llm", "agent", "rag", "langgraph", "vector")):
                topics.append("GenAI & Agentic AI: RAG chunking/retrieval, bounded LLM tool loops, fail-closed sandboxing, human-in-the-loop approval gates.")

            projects = master_facts.get("projects", [])
            project_qs = []
            for p in projects:
                project_qs.append(
                    {
                        "project": p["name"],
                        "questions": [
                            f"Walk through the architecture of {p['name']} ({', '.join(p.get('stack', []))}).",
                            f"What trade-off did you make in: '{p['bullets'][0]}'?",
                            "How did you test and validate reliability or edge cases?",
                        ],
                    }
                )

            cand_name = profile.get("fullName", "Your Name")
            edu_list = master_facts.get("education") or profile.get("education") or [{}]
            edu0 = edu_list[0] if isinstance(edu_list, list) and edu_list else {}
            school = edu0.get("school") or edu0.get("institution") or "Your University"
            deg = edu0.get("degree") or "Computer Science"
            cgpa = edu0.get("cgpa") or "N/A"
            grad_yr = profile.get("graduationYear", 2027)
            proj_names = [p["name"].split("–")[0].split("-")[0].strip() for p in projects[:4]]
            proj_summary = ", ".join(proj_names) if proj_names else "your engineering projects"
            lead_proj = proj_names[0] if proj_names else "your top project"

            hr_answers = {
                "Tell me about yourself": (
                    f"I am {cand_name}, a {grad_yr} {deg} student at {school} (CGPA: {cgpa}). "
                    f"I focus on Python backend systems and applied AI across projects including {proj_summary}."
                ),
                "Why this role and company?": (
                    f"{job.company}'s {job.title} role matches my core engineering work in Python, backend APIs, and applied AI."
                ),
                "Availability & Work Authorization": (
                    f"{profile.get('workAuthDetails', 'No sponsorship needed')}. "
                    f"{profile.get('availableFrom', 'Available immediately')} ({profile.get('availableUntil', '2-6 months')}); graduating in {grad_yr}."
                ),
            }

            mock_prompts = [
                f"1. [Technical] Design a rate-limited FastAPI service for {job.company}'s core workflow.",
                "2. [Coding] Solve a medium graph/BFS or sliding-window problem in Python with O(n) complexity.",
                f"3. [Project Deep Dive] Walk through the failure modes, testing strategy, and data model in {lead_proj}.",
                "4. [Behavioral] Describe a bug or technical bottleneck you resolved and how you verified the fix.",
            ]

            if use_llm and self.llm.is_configured(self.llm.provider_order()[0]):
                resp = self.llm.generate(
                    f"Suggest 3 sharp technical interview questions tailored to {job.title} at {job.company} "
                    f"for a candidate who built {proj_summary}. "
                    f"Return JSON: {{\"questions\": [\"...\"]}}",
                    expect_json=True,
                )
                if resp.ok and isinstance(resp.data, dict) and resp.data.get("questions"):
                    mock_prompts.extend([f"5+ [AI Tailored] {q}" for q in resp.data["questions"][:3]])

            md_lines = [
                f"# Interview Prep: {job.title} at {job.company} ({app.app_code})",
                "",
                f"- **Candidate:** {cand_name} | {school} ({grad_yr}, CGPA {cgpa})",
                f"- **Resume Version Sent:** {app.resume_version or 'Not recorded'}",
                f"- **Posting URL:** {job.apply_url}",
                "",
                "## Technical Topics to Review",
                *[f"- {t}" for t in topics],
                "",
                "## Project-Based Questions (Strictly From Your Real Projects)",
            ]
            for pq in project_qs:
                md_lines.append(f"### {pq['project']}")
                for q in pq["questions"]:
                    md_lines.append(f"- {q}")
            md_lines.extend(["", "## HR & Logistics Answers"])
            for k, v in hr_answers.items():
                md_lines.append(f"- **{k}:** {v}")
            md_lines.extend(["", "## Mock Interview Practice Prompts", *[f"- {m}" for m in mock_prompts]])

            paths = resolve_job_paths(self.settings, job.company, job.title, job_id=job.id)
            out_dir = paths["job_dir"]
            out_dir.mkdir(parents=True, exist_ok=True)
            (out_dir / ".job_id").write_text(str(job.id), encoding="utf-8")
            notes_path = paths["interview_prep"]
            notes_path.write_text("\n".join(md_lines) + "\n", encoding="utf-8")

            prep_payload = {
                "topics": topics,
                "project_questions": project_qs,
                "hr_answers": hr_answers,
                "mock_interview": mock_prompts,
            }
            rec = InterviewPrep(application_id=app.id, notes_path=str(notes_path), prep_json=prep_payload)
            sess.add(rec)
            sess.flush()
            return {"app_code": app.app_code, "notes_path": str(notes_path), **prep_payload}

    def run(self, app_code: str, use_llm: bool = False) -> AgentResult:
        data = self.generate_for_application(app_code=app_code, use_llm=use_llm)
        return AgentResult(
            agent=self.name,
            ok=True,
            summary=f"Generated interview prep for {app_code} at {data['notes_path']}.",
            data=data,
        )
