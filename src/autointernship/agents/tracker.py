"""Agent 6: Internship and Job Tracker Agent (SQLite primary + Excel tracker.xlsx export)."""

from __future__ import annotations

import datetime as dt
import hashlib
import os
import tempfile
import time
from pathlib import Path
from typing import Any

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.worksheet.datavalidation import DataValidation
from sqlalchemy import select

from autointernship.agents.base import AgentResult, BaseAgent
from autointernship.models import APPLICATION_STATUSES, Application, JobPosting
from autointernship.utils.dedupe import is_near_duplicate, normalize_url

EXCEL_COLUMNS = [
    ("app_code", "ID", 10),
    ("company", "Company", 22),
    ("title", "Role", 34),
    ("url", "URL", 16),
    ("apply_url_plain", "Apply URL", 52),
    ("location", "Location", 22),
    ("job_type", "Type", 14),
    ("compensation", "Stipend/Salary", 22),
    ("match_score", "Match Score", 12),
    ("deadline", "Deadline", 14),
    ("resume_version", "Resume Version", 30),
    ("cover_letter_version", "Cover Letter Version", 30),
    ("status", "Status", 18),
    ("applied_date", "Applied Date", 14),
    ("follow_up_date", "Follow-up Date", 14),
    ("notes", "Notes", 36),
    ("interview_status", "Interview Status", 20),
]


def format_plain_apply_url(url: str) -> str:
    """Return full plain Apply URL, plus explicit /apply form URL for Lever links."""
    u = str(url or "").strip()
    if not u:
        return ""
    if "jobs.lever.co/" in u.lower() and not u.rstrip("/").endswith("/apply"):
        return f"{u} (Apply form: {u.rstrip('/')}/apply)"
    return u

STATUS_COLORS = {
    "Discovered": "F2F4F8",
    "Shortlisted": "FFF4CC",
    "Resume Prepared": "E6F0FF",
    "Ready for Review": "FCE8D5",
    "Applied": "DCE9FB",
    "Assessment": "E8DDF7",
    "Interview": "D5F0E1",
    "Offer": "B9E6C9",
    "Rejected": "EDEDED",
    "Withdrawn": "EDEDED",
}


class TrackerAgent(BaseAgent):
    name = "tracker"

    def _next_app_code(self, existing_codes: list[str]) -> str:
        nums = []
        for c in existing_codes:
            if c.startswith("APP") and c[3:].isdigit():
                nums.append(int(c[3:]))
        return f"APP{(max(nums) + 1) if nums else 1:04d}"

    def upsert_application(
        self,
        job_id: int,
        status: str = "Discovered",
        resume_version: str = "",
        cover_letter_version: str = "",
        notes: str = "",
        applied_date: str = "",
        follow_up_date: str = "",
        interview_status: str = "",
    ) -> dict[str, Any]:
        if status not in APPLICATION_STATUSES:
            raise ValueError(f"Invalid status '{status}'. Allowed: {APPLICATION_STATUSES}")

        with self.db.session() as sess:
            job = sess.get(JobPosting, job_id)
            if job is None:
                raise ValueError(f"JobPosting {job_id} not found")

            existing = sess.execute(select(Application)).scalars().all()
            # Duplicate detection on company, role, and URL
            dup = next(
                (
                    a
                    for a in existing
                    if a.job_id == job.id
                    or normalize_url(a.url) == job.normalized_url
                    or is_near_duplicate(a.company, a.title, a.url, job.company, job.title, job.apply_url)
                ),
                None,
            )
            score = job.evaluation.match_score if job.evaluation else 0.0
            if dup:
                if resume_version:
                    dup.resume_version = resume_version
                if cover_letter_version:
                    dup.cover_letter_version = cover_letter_version
                if notes:
                    dup.notes = notes
                if applied_date:
                    dup.applied_date = applied_date
                if follow_up_date:
                    dup.follow_up_date = follow_up_date
                if interview_status:
                    dup.interview_status = interview_status
                dup.status = status
                dup.match_score = score
                sess.flush()
                return {"created": False, "duplicate_detected": True, "app_code": dup.app_code, "status": dup.status}

            app_code = self._next_app_code([a.app_code for a in existing])
            app = Application(
                app_code=app_code,
                job_id=job.id,
                company=job.company,
                title=job.title,
                url=job.apply_url,
                location=job.location,
                job_type=job.job_type,
                compensation=job.compensation_inr_display,
                match_score=score,
                deadline=job.deadline,
                resume_version=resume_version,
                cover_letter_version=cover_letter_version,
                status=status,
                applied_date=applied_date,
                follow_up_date=follow_up_date,
                notes=notes,
                interview_status=interview_status,
            )
            sess.add(app)
            sess.flush()
            return {"created": True, "duplicate_detected": False, "app_code": app.app_code, "status": app.status}

    def update_status(self, app_code: str, status: str, **fields: str) -> dict[str, Any]:
        if status not in APPLICATION_STATUSES:
            raise ValueError(f"Invalid status '{status}'. Allowed: {APPLICATION_STATUSES}")
        with self.db.session() as sess:
            app = sess.execute(select(Application).where(Application.app_code == app_code)).scalar_one_or_none()
            if app is None:
                raise ValueError(f"Application {app_code} not found")
            old = app.status
            app.status = status
            if status == "Applied" and not app.applied_date:
                app.applied_date = dt.date.today().isoformat()
            for k, v in fields.items():
                if hasattr(app, k) and v is not None:
                    setattr(app, k, v)
            return {"app_code": app.app_code, "old_status": old, "new_status": app.status}

    def export_excel(self, out_path: Path | None = None) -> Path:
        target = out_path or self.settings.tracker_xlsx_path
        target.parent.mkdir(parents=True, exist_ok=True)
        key = hashlib.sha1(str(target.resolve()).encode("utf-8")).hexdigest()[:12]
        lock_file = Path(tempfile.gettempdir()) / f"autointernship-xlsx-{key}.lock"

        fd = os.open(str(lock_file), os.O_RDWR | os.O_CREAT, 0o666)
        try:
            deadline = time.monotonic() + 15.0
            while True:
                try:
                    if os.name == "nt":
                        import msvcrt
                        os.lseek(fd, 0, os.SEEK_SET)
                        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if time.monotonic() > deadline:
                        raise TimeoutError("Timed out waiting for tracker.xlsx lock")
                    time.sleep(0.1)

            wb = Workbook()
            ws = wb.active
            ws.title = "Applications"
            for idx, (_, header, width) in enumerate(EXCEL_COLUMNS, start=1):
                cell = ws.cell(row=1, column=idx, value=header)
                cell.font = Font(bold=True, color="FFFFFF")
                cell.fill = PatternFill("solid", fgColor="17213A")
                cell.alignment = Alignment(vertical="center")
                ws.column_dimensions[cell.column_letter].width = width
            ws.freeze_panes = "C2"

            status_col_idx = [k for k, _, _ in EXCEL_COLUMNS].index("status") + 1
            status_col_letter = ws.cell(row=1, column=status_col_idx).column_letter
            dv = DataValidation(type="list", formula1='"' + ",".join(APPLICATION_STATUSES) + '"', allow_blank=True)
            ws.add_data_validation(dv)
            dv.add(f"{status_col_letter}2:{status_col_letter}2000")

            with self.db.session() as sess:
                apps = sess.execute(select(Application).order_by(Application.match_score.desc(), Application.id.asc())).scalars().all()
                self._flag_company_duplicates_in_session(apps)
                for r_idx, app in enumerate(apps, start=2):
                    fill = PatternFill("solid", fgColor=STATUS_COLORS.get(app.status, "FFFFFF"))
                    for c_idx, (field_name, _, _) in enumerate(EXCEL_COLUMNS, start=1):
                        val = format_plain_apply_url(app.url) if field_name == "apply_url_plain" else getattr(app, field_name, "")
                        cell = ws.cell(row=r_idx, column=c_idx, value=val if val != "" else None)
                        cell.fill = fill
                        cell.alignment = Alignment(vertical="top", wrap_text=field_name in ("notes", "title", "apply_url_plain"))
                        if field_name == "url" and val:
                            cell.hyperlink = str(val)
                            cell.value = "Open Posting"
                            cell.style = "Hyperlink"

            wb.save(str(target))
        finally:
            try:
                if os.name == "nt":
                    import msvcrt
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
            os.close(fd)
        return target

    def _flag_company_duplicates_in_session(self, apps: list[Application]) -> int:
        """Flag companies with 2+ active applications ('apply to one: prefer the internship role')."""
        by_company: dict[str, list[Application]] = {}
        for a in apps:
            if a.status in ("Withdrawn", "Rejected"):
                continue
            by_company.setdefault((a.company or "").strip().lower(), []).append(a)
        flagged = 0
        note_tag = "apply to one: prefer the internship role"
        for group in by_company.values():
            if len(group) < 2:
                continue
            for a in group:
                cur = (a.notes or "").strip()
                if "apply to one" not in cur.lower():
                    a.notes = f"{cur}; {note_tag}".strip("; ") if cur else note_tag
                    flagged += 1
        return flagged

    def summary(self) -> dict[str, Any]:
        with self.db.session() as sess:
            apps = sess.execute(select(Application)).scalars().all()
            by_status = {s: 0 for s in APPLICATION_STATUSES}
            rows = []
            for a in apps:
                by_status[a.status] = by_status.get(a.status, 0) + 1
                rows.append(
                    {
                        "app_code": a.app_code,
                        "company": a.company,
                        "title": a.title,
                        "status": a.status,
                        "match_score": a.match_score,
                        "compensation": a.compensation,
                        "resume_version": a.resume_version,
                        "url": a.url,
                        "apply_url": format_plain_apply_url(a.url),
                        "notes": a.notes,
                    }
                )
            return {"total": len(apps), "by_status": {k: v for k, v in by_status.items() if v}, "applications": rows}

    def run(self, export: bool = True) -> AgentResult:
        xlsx = self.export_excel() if export else None
        sum_data = self.summary()
        if xlsx:
            sum_data["tracker_xlsx"] = str(xlsx)
        return AgentResult(
            agent=self.name,
            ok=True,
            summary=f"Tracker has {sum_data['total']} applications" + (f"; exported to {xlsx}." if xlsx else "."),
            data=sum_data,
        )
