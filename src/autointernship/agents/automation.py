"""Agent 5: Application Automation Agent (Playwright persistent profile, NEVER auto-submits, NEVER ticks consent/signs)."""

from __future__ import annotations

import queue
import re
import sys
import threading
from pathlib import Path
from typing import Any, Callable

from sqlalchemy import select

from autointernship.agents.base import AgentResult, BaseAgent
from autointernship.models import Application, CoverLetterArtifact, JobPosting, ResumeArtifact
from autointernship.utils.naming import resolve_job_paths

SENSITIVE_RE = re.compile(r"\b(password|passcode|otp|ssn|aadhaar|pan|passport|bank|routing|credit card|cvv|dob|birth)\b", re.I)
CONSENT_RE = re.compile(r"\b(agree|consent|certify|acknowledge|attest|declaration|terms|privacy|signature|sign here)\b", re.I)
EEO_SALARY_RE = re.compile(
    r"\b(eeo|equal employment|diversity|gender|sex|ethnicity|race|hispanic|latino|veteran|disability|disabled|"
    r"pronoun|sexual orientation|expected salary|desired salary|salary expectation|expected ctc|current ctc|compensation expectation)\b",
    re.I,
)
SUBMIT_RE = re.compile(r"\b(submit|send application|apply now|finish|confirm)\b", re.I)

UNSUPPORTED_DOMAINS = ("linkedin.com", "naukri.com", "internshala.com", "wellfound.com", "cutshort.io", "instahyre.com")


def _suggest_fact_answer(question: str, profile: dict[str, Any], master_facts: dict[str, Any]) -> str:
    """Return a fact-only suggested answer for a screening question, or empty string if unverified."""
    ql = (question or "").lower()
    if not ql or SENSITIVE_RE.search(ql) or CONSENT_RE.search(ql) or EEO_SALARY_RE.search(ql):
        return ""
    if "current company" in ql:
        return "Leave blank if optional; enter 'N/A' or 'Student' only if the form requires it."
    for ans in profile.get("savedAnswers", []):
        m = str(ans.get("match", "")).lower().strip()
        if m and m in ql:
            return str(ans.get("answer", ""))
    edu_list = profile.get("education") or master_facts.get("education") or [{}]
    edu0 = edu_list[0] if isinstance(edu_list, list) and edu_list else {}
    school = edu0.get("institution") or edu0.get("school") or "Your University"
    degree = edu0.get("degree") or "B.Tech in Computer Science and Engineering"
    cgpa = edu0.get("cgpa") or ""
    grad_year = profile.get("graduationYear") or edu0.get("graduationYear") or 2027
    if any(k in ql for k in ("graduat", "2027", "batch", "passout", "passing year")):
        cgpa_part = f", CGPA: {cgpa}" if cgpa else ""
        return f"{grad_year} (Final-year {degree} at {school}{cgpa_part})"
    if any(k in ql for k in ("city", "location", "relocat", "bengaluru", "bangalore", "pune", "hyderabad", "onsite", "on-site", "hybrid")):
        return f"Currently in {profile.get('location', 'India')}; willing to relocate (Yes)."
    if any(k in ql for k in ("sponsor", "visa", "work auth", "citizen")):
        return str(profile.get("workAuthDetails", "Citizen, no sponsorship needed"))
    if any(k in ql for k in ("start", "join", "availab", "duration", "month")):
        avail = profile.get("availability", {})
        return f"{avail.get('internship_start', 'Available immediately')} ({avail.get('internship_duration', '2 to 6 months (flexible)')})"
    if any(k in ql for k in ("gpa", "cgpa", "grade", "percent")):
        return f"{cgpa} ({school}, {degree})" if cgpa else school
    if any(k in ql for k in ("python", "sql", "fastapi", "react", "project", "experience", "backend", "ai", "ml", "tech", "skill")):
        projs = master_facts.get("projects", [])
        if projs:
            p0 = projs[0]
            return f"Built {p0['name']} ({', '.join(p0.get('stack', []))}): {p0['bullets'][0]}"
    return ""


def match_profile_field(label: str, profile: dict[str, Any]) -> tuple[str | None, str | None]:
    """Map a form label to a verified profile value, or return (None, reason_to_ask)."""
    l = label.lower().strip()
    if not l:
        return (None, "Unlabeled field")
    if SENSITIVE_RE.search(l):
        return (None, "Sensitive field left for user")
    if CONSENT_RE.search(l):
        return (None, "Consent/declaration/signature left strictly for user")
    if EEO_SALARY_RE.search(l):
        return (None, "EEO/diversity/salary-expectation field left strictly for user")
    if "current company" in l:
        return (None, "Leave blank — enter 'N/A' or 'Student' only if the form accepts it")

    if "first name" in l or "given name" in l:
        return (profile.get("firstName"), None)
    if "last name" in l or "surname" in l or "family name" in l:
        return (profile.get("lastName"), None)
    if re.search(r"\bfull name\b|^name$", l):
        return (profile.get("fullName"), None)
    if "email" in l:
        return (profile.get("email"), None)
    if "phone" in l or "mobile" in l:
        return (profile.get("phone"), None)
    if "linkedin" in l:
        return (profile.get("linkedin"), None)
    if "github" in l:
        return (profile.get("github"), None)
    if "leetcode" in l:
        return (profile.get("leetcode"), None)
    if "postal" in l or "zip" in l:
        val = str(profile.get("postalCode", "TODO"))
        return (None, "postalCode is TODO in profile") if val.upper() == "TODO" else (val, None)
    if "street" in l or "address" in l:
        val = str(profile.get("street", "TODO"))
        return (None, "street is TODO in profile") if val.upper() == "TODO" else (val, None)
    if "returning" in l and "school" in l:
        val = str(profile.get("returningToSchool", "TODO"))
        return (None, "returningToSchool is TODO in profile") if val.upper() == "TODO" else (val, None)
    if "city" in l:
        return (profile.get("city"), None)
    if "state" in l or "province" in l:
        return (profile.get("state"), None)
    if "country" in l:
        return (profile.get("country"), None)
    if "location" in l:
        return (profile.get("location"), None)
    edu_list = profile.get("education") or [{}]
    edu0 = edu_list[0] if isinstance(edu_list, list) and edu_list else {}
    school = edu0.get("institution") or edu0.get("school") or "Your University"
    degree = edu0.get("degree") or "B.Tech in Computer Science and Engineering"
    cgpa = edu0.get("cgpa") or ""
    if "school" in l or "university" in l or "college" in l:
        return (school, None)
    if "degree" in l:
        return (degree, None)
    if "cgpa" in l or "gpa" in l:
        return (cgpa or None, None if cgpa else "CGPA missing in profile")
    if "graduation" in l or "batch" in l:
        return (str(profile.get("graduationYear", 2027)), None)
    if "sponsor" in l:
        return ("No", None)
    if "authori" in l:
        return (profile.get("workAuthDetails"), None)
    if "relocat" in l:
        return ("Yes", None)
    if "notice period" in l:
        val = str(profile.get("noticePeriod", "TODO"))
        return (None, "Notice period is TODO in profile") if val.upper() == "TODO" else (val, None)
    if "start date" in l or "earliest" in l or "available" in l:
        return (profile.get("availableFrom"), None)
    return (None, f"No verified profile value for '{label}'")


def write_copy_paste_sheet(
    job: JobPosting,
    profile: dict[str, Any],
    resume_pdf: str,
    cover_letter_text: str,
    out_dir: Path,
) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    sheet = out_dir / "copy_paste_sheet.md"
    lines = [
        f"# Copy-Paste Application Sheet: {job.title} at {job.company}",
        "",
        f"- **Apply URL:** {job.apply_url}",
        f"- **Resume PDF:** {resume_pdf or 'Not yet generated'}",
        "",
        "## Profile Details",
        f"- **Full Name:** {profile.get('fullName', '')}",
        f"- **Email:** {profile.get('email', '')}",
        f"- **Phone:** {profile.get('phone', '')}",
        f"- **Location:** {profile.get('location', '')}",
        f"- **Education:** {(profile.get('education') or [{}])[0].get('institution', '')} | {(profile.get('education') or [{}])[0].get('degree', '')} | Batch {profile.get('graduationYear', '')}",
        f"- **GitHub:** {profile.get('github', '')}",
        f"- **LinkedIn:** {profile.get('linkedin', '')}",
        f"- **LeetCode:** {profile.get('leetcode', '')}",
        f"- **Work Authorization:** {profile.get('workAuthDetails', '')}",
        f"- **Availability:** {profile.get('availableFrom', '')} ({profile.get('availableUntil', '')})",
        "",
        "## Cover Letter",
        cover_letter_text or "(None generated yet)",
    ]
    sheet.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return sheet


class ApplicationAutomationAgent(BaseAgent):
    name = "automation"

    def _wait_until_done_or_closed(
        self,
        page: Any,
        done_reader: Callable[[], str] | None = None,
    ) -> str:
        """Keep the visible browser open until the user types 'done' or closes the window."""
        q: queue.Queue[str] = queue.Queue()

        def _read_loop() -> None:
            while True:
                try:
                    line = done_reader() if done_reader is not None else sys.stdin.readline()
                except Exception:
                    return
                if not line:
                    return
                q.put(line.strip().lower())
                if line.strip().lower() in ("done", "exit", "quit"):
                    return

        t = threading.Thread(target=_read_loop, daemon=True)
        t.start()
        while True:
            try:
                if page.is_closed():
                    return "window_closed"
            except Exception:
                return "window_closed"
            try:
                msg = q.get_nowait()
                if msg in ("done", "exit", "quit"):
                    return "user_typed_done"
            except queue.Empty:
                pass
            try:
                page.wait_for_timeout(250)
            except Exception:
                return "window_closed"

    def fill_application(
        self,
        job: JobPosting,
        resume_pdf: str = "",
        cover_letter_text: str = "",
        cover_letter_pdf: str = "",
        headless: bool = False,
        hold_open_ms: int = 0,
        wait_for_user: bool = False,
        done_reader: Callable[[], str] | None = None,
    ) -> dict[str, Any]:
        """Autofill supported application form with Playwright, capture screenshot, and ALWAYS STOP BEFORE SUBMIT."""
        profile = self.profile()
        master_facts = self.master_facts()
        url = job.apply_url

        # 1. Duplicate submission guard
        with self.db.session() as sess:
            already_applied = sess.execute(
                select(Application).where(
                    Application.company == job.company,
                    Application.title == job.title,
                    Application.status == "Applied",
                )
            ).scalar_one_or_none()
            if already_applied:
                return {
                    "ok": False,
                    "blocked_reason": "duplicate_application",
                    "message": f"Already Applied to {job.title} at {job.company} (app {already_applied.app_code}).",
                }

        paths = resolve_job_paths(self.settings, job.company, job.title, job_id=job.id)
        app_dir = paths["job_dir"]

        # 2. Check if site prohibits automation
        if any(dom in url.lower() for dom in UNSUPPORTED_DOMAINS):
            app_dir.mkdir(parents=True, exist_ok=True)
            (app_dir / ".job_id").write_text(str(job.id), encoding="utf-8")
            sheet = write_copy_paste_sheet(job, profile, resume_pdf, cover_letter_text, app_dir)
            return {
                "ok": True,
                "mode": "copy_paste_sheet",
                "url": url,
                "stopped_before_submit": True,
                "submitted": False,
                "copy_paste_sheet": str(sheet),
                "message": "Site does not allow automation; generated copy-paste sheet instead.",
            }

        from playwright.sync_api import sync_playwright

        target_url = url
        if "jobs.lever.co/" in url.lower() and not url.rstrip("/").endswith("/apply"):
            target_url = url.rstrip("/") + "/apply"

        filled: list[dict[str, str]] = []
        left_for_user: list[dict[str, str]] = []
        consent_left: list[str] = []
        eeo_salary_left: list[str] = []
        security_detected: list[str] = []
        seen_left: set[str] = set()
        screenshot_path = ""
        close_reason = "auto_closed"

        self.settings.browser_profile_dir.mkdir(parents=True, exist_ok=True)
        with sync_playwright() as p:
            ctx = p.chromium.launch_persistent_context(
                user_data_dir=str(self.settings.browser_profile_dir),
                headless=headless,
            )
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            if not headless:
                try:
                    page.bring_to_front()
                except Exception:
                    pass
            page.goto(target_url, wait_until="domcontentloaded", timeout=30000)

            body_text = (page.locator("body").inner_text() if page.locator("body").count() else "").lower()
            page_title = (page.title() or "").lower()
            frame_urls = " ".join((f.url or "").lower() for f in page.frames)
            access_denied = "access denied" in page_title or "you don't have permission to access" in body_text
            if access_denied:
                security_detected.append("Anti-bot / Access Denied block detected — stopped immediately (no retry/bypass)")
            if any(k in body_text or k in frame_urls for k in ("captcha", "verify you are human", "hcaptcha", "recaptcha", "turnstile")):
                security_detected.append("CAPTCHA / anti-bot gate detected — left open for manual handling")
            if page.locator("input[type='password']").count() > 0:
                security_detected.append("Login / password prompt detected — user must log in manually")

            # If blocked by Akamai Access Denied (e.g. Rubrik), do not retry/bypass; return copy-paste sheet only
            if not access_denied:
                inputs = page.locator("input, textarea, select")
                count = inputs.count()
                for i in range(count):
                    el = inputs.nth(i)
                    try:
                        if not el.is_visible():
                            continue
                    except Exception:
                        continue

                    tag = el.evaluate("e => e.tagName.toLowerCase()")
                    itype = (el.get_attribute("type") or "text").lower()
                    if itype in ("hidden", "submit", "button", "image", "reset"):
                        continue

                    label = el.evaluate(
                        """e => {
                            if (e.labels && e.labels.length) {
                                const t = e.labels[0].innerText.trim();
                                if (t && !['yes','no'].includes(t.toLowerCase())) return t;
                            }
                            const q = e.closest('.application-question, .question, li, fieldset');
                            if (q) {
                                const qt = q.querySelector('.text, .application-label, legend, label');
                                if (qt && qt.innerText.trim()) return qt.innerText.trim();
                            }
                            return (e.getAttribute('aria-label') || e.getAttribute('placeholder') || e.getAttribute('name') || e.id || '').trim();
                        }"""
                    )

                    if CONSENT_RE.search(label):
                        consent_left.append(label or "Consent/declaration")
                        continue
                    if EEO_SALARY_RE.search(label):
                        eeo_salary_left.append(label or "EEO/diversity/salary")
                        continue
                    if itype == "checkbox":
                        left_for_user.append({"field": label or "Checkbox", "reason": "Checkbox left for user review", "suggested_answer": ""})
                        continue

                    if itype == "file":
                        low_lbl = label.lower()
                        if "cover" in low_lbl and cover_letter_pdf and Path(cover_letter_pdf).is_file():
                            el.set_input_files(cover_letter_pdf)
                            filled.append({"field": label or "Cover Letter", "value": Path(cover_letter_pdf).name})
                        elif resume_pdf and Path(resume_pdf).is_file():
                            el.set_input_files(resume_pdf)
                            filled.append({"field": label or "Resume", "value": Path(resume_pdf).name})
                        else:
                            left_for_user.append({"field": label or "File Upload", "reason": "File not available", "suggested_answer": ""})
                        continue

                    if tag == "textarea" and "cover" in label.lower() and cover_letter_text:
                        el.fill(cover_letter_text)
                        filled.append({"field": label or "Cover Letter", "value": f"({len(cover_letter_text)} chars)"})
                        continue

                    val, reason = match_profile_field(label, profile)
                    if val:
                        if tag == "select":
                            try:
                                el.select_option(label=val)
                                filled.append({"field": label, "value": val})
                            except Exception:
                                left_for_user.append({"field": label, "reason": f"Could not select '{val}'", "suggested_answer": val})
                        else:
                            el.fill(str(val))
                            filled.append({"field": label, "value": str(val)})
                    else:
                        key = label or f"field_{i}"
                        if key not in seen_left:
                            seen_left.add(key)
                            left_for_user.append(
                                {
                                    "field": key,
                                    "reason": reason or "Custom screening question — left blank for user",
                                    "suggested_answer": _suggest_fact_answer(key, profile, master_facts),
                                }
                            )

                # Verify submit button exists, NEVER click it
                submit_buttons = page.locator("button[type='submit'], input[type='submit'], button:has-text('Submit')")
                submit_labels = []
                for j in range(min(submit_buttons.count(), 5)):
                    try:
                        txt = submit_buttons.nth(j).inner_text().strip() or submit_buttons.nth(j).get_attribute("value") or "Submit"
                        submit_labels.append(txt)
                    except Exception:
                        pass

                app_dir.mkdir(parents=True, exist_ok=True)
                (app_dir / ".job_id").write_text(str(job.id), encoding="utf-8")
                png_target = paths["form_png"]
                try:
                    page.screenshot(path=str(png_target), full_page=True)
                    screenshot_path = str(png_target)
                except Exception:
                    screenshot_path = ""
            else:
                submit_labels = []

            should_wait = (wait_for_user or bool(left_for_user) or bool(security_detected)) and not access_denied and (not headless or done_reader is not None)
            if should_wait and wait_for_user:
                if sys.stdout is not None:
                    print(f"\n[AutoInternshipAI] Form filled for {job.company} — {job.title}", flush=True)
                    print(f"Apply URL: {target_url}", flush=True)
                    if screenshot_path:
                        print(f"Screenshot: {screenshot_path}", flush=True)
                    print("Type 'done' and press Enter (or close the Chromium window) when finished...", flush=True)
                close_reason = self._wait_until_done_or_closed(page, done_reader=done_reader)
            elif hold_open_ms > 0:
                page.wait_for_timeout(hold_open_ms)
            try:
                ctx.close()
            except Exception:
                pass

        copy_paste_path = ""
        if security_detected or len(filled) == 0 or access_denied:
            app_dir.mkdir(parents=True, exist_ok=True)
            (app_dir / ".job_id").write_text(str(job.id), encoding="utf-8")
            copy_paste_path = str(write_copy_paste_sheet(job, profile, resume_pdf, cover_letter_text, app_dir))

        return {
            "ok": True,
            "mode": "copy_paste_sheet" if access_denied else "playwright_autofill",
            "url": target_url,
            "plain_apply_url": url,
            "filled_count": len(filled),
            "filled": filled,
            "left_for_user": left_for_user,
            "consent_and_signatures_left_untouched": consent_left,
            "eeo_and_salary_left_untouched": eeo_salary_left,
            "security_gates_detected": security_detected,
            "submit_buttons_detected_not_clicked": submit_labels,
            "screenshot_path": screenshot_path,
            "copy_paste_sheet": copy_paste_path,
            "kept_open_until": close_reason,
            "stopped_before_submit": True,
            "submitted": False,
        }

    def run(
        self,
        job_id: int,
        resume_pdf: str = "",
        cover_letter_text: str = "",
        cover_letter_pdf: str = "",
        headless: bool = False,
        wait_for_user: bool | None = None,
    ) -> AgentResult:
        with self.db.session() as sess:
            job = sess.get(JobPosting, job_id)
            if job is None:
                return AgentResult(agent=self.name, ok=False, summary=f"Job {job_id} not found.", errors=[f"Job {job_id} not found"])
            if not resume_pdf:
                ra = (
                    sess.execute(
                        select(ResumeArtifact)
                        .where(ResumeArtifact.job_id == job.id, ResumeArtifact.pdf_path != "deleted")
                        .order_by(ResumeArtifact.id.desc())
                    )
                    .scalars()
                    .first()
                )
                if ra and ra.pdf_path and Path(ra.pdf_path).is_file():
                    resume_pdf = ra.pdf_path
            if not cover_letter_pdf or not cover_letter_text:
                ca = (
                    sess.execute(
                        select(CoverLetterArtifact)
                        .where(CoverLetterArtifact.job_id == job.id)
                        .order_by(CoverLetterArtifact.id.desc())
                    )
                    .scalars()
                    .first()
                )
                if ca:
                    if not cover_letter_pdf and ca.pdf_path and ca.pdf_path != "deleted" and Path(ca.pdf_path).is_file():
                        cover_letter_pdf = ca.pdf_path
                    if not cover_letter_text and ca.content:
                        cover_letter_text = ca.content
            actual_wait = (not headless) if wait_for_user is None else wait_for_user
            report = self.fill_application(
                job=job,
                resume_pdf=resume_pdf,
                cover_letter_text=cover_letter_text,
                cover_letter_pdf=cover_letter_pdf,
                headless=headless,
                wait_for_user=actual_wait,
            )
            app = sess.execute(select(Application).where(Application.job_id == job.id)).scalar_one_or_none()
            if app:
                app.automation_report = report
                if report.get("ok") and app.status in ("Discovered", "Shortlisted", "Resume Prepared"):
                    app.status = "Ready for Review"
        return AgentResult(
            agent=self.name,
            ok=bool(report.get("ok")),
            summary=f"Prepared application form for {job.company} - {job.title} (stopped before submit).",
            data=report,
        )
