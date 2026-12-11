"""Outreach & Referral Manager (drafts-only, strict compliance, zero email guessing, zero forbidden scraping)."""

from __future__ import annotations

import base64
import datetime as dt
import re
import urllib.robotparser
from email.message import EmailMessage
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlparse

import httpx
from sqlalchemy import func, select

from autointernship.agents.evaluation import extract_batch_evidence
from autointernship.agents.resume import fact_check_text, verify_claims
from autointernship.config import Settings, load_json, load_master_facts, load_profile
from autointernship.db import Database
from autointernship.models import (
    Application,
    JobEvaluation,
    JobPosting,
    OUTREACH_STATUSES,
    OutreachContact,
    OutreachRecord,
    REFERRAL_STATUSES,
    ReferralRecord,
    ResumeArtifact,
    SuppressionEntry,
    utcnow,
)
from autointernship.utils.naming import ist_today_str, resolve_job_paths

# Compose-only OAuth scope (NEVER gmail.send or read scopes)
GMAIL_SCOPES = ["https://www.googleapis.com/auth/gmail.compose"]

FORBIDDEN_FETCH_DOMAINS = (
    "linkedin.com",
    "wellfound.com",
    "naukri.com",
    "internshala.com",
    "cutshort.io",
    "instahyre.com",
)

PLACEHOLDER_EMAILS = {
    "name@company.com",
    "jane.doe@acme.com",
    "john.doe@example.com",
    "user@example.com",
    "email@example.com",
}

NON_APP_PURPOSE_RE = re.compile(
    r"\b(?:accommodat\w*|accessib\w*|disabilit\w*|press|media|legal|privacy|security|gdpr|dmca|investor|abuse)\b",
    re.I,
)

LINT_OVERCLAIM_RE = re.compile(
    r"\b(extensively|expert|passionate|seasoned|proven|hands[- ]on\s+experience|led|production|deployed|improved|spearheaded|architected|mastered|pioneered)\b",
    re.I,
)
LINT_SPAM_RE = re.compile(
    r"\b(urgent|act\s+fast|last\s+chance|kindly\s+revert|please\s+do\s+the\s+needful|guarantee|guaranteed|quick\s+call\s+right\s+now|following\s+up\s+again|just\s+bumping|circle\s+back\s+asap)\b",
    re.I,
)
HTML_TAG_RE = re.compile(r"<\s*(?:a|img|div|span|p|br|table|html|body)\b|</\s*[a-z]+>", re.I)
TRACKING_RE = re.compile(r"(?:\butm_[a-z_]+=|pixel\.gif|open_track|track_id=)", re.I)
URL_RE = re.compile(r"https?://\S+", re.I)


def assert_url_fetch_permitted(url: str) -> None:
    """Block any HTTP fetch attempt to LinkedIn, Wellfound, or other forbidden domains."""
    host = (urlparse(url).netloc or "").lower()
    for dom in FORBIDDEN_FETCH_DOMAINS:
        if dom in host:
            raise PermissionError(f"Blocked fetch to forbidden domain '{dom}': {url}")


def build_find_people_links(company: str, university: str = "Your University") -> dict[str, str]:
    """Build manual browser search URLs ONLY (never fetches them)."""
    c = (company or "").strip()
    u = (university or "Your University").strip()
    return {
        "linkedin_alumni": f"https://www.linkedin.com/search/results/people/?keywords={quote(c + ' \"' + u + '\"')}",
        "linkedin_recruiting": f"https://www.linkedin.com/search/results/people/?keywords={quote(c + ' \"university recruiting\"')}",
        "linkedin_eng_mgr": f"https://www.linkedin.com/search/results/people/?keywords={quote(c + ' \"engineering manager\"')}",
        "google_referral": f"https://www.google.com/search?q={quote(c + ' employee referral program')}",
        "google_campus_2027": f"https://www.google.com/search?q={quote(c + ' campus hiring India 2027')}",
    }


def college_network_checklist(company: str, university: str = "Your University") -> dict[str, Any]:
    u = (university or "Your University").strip()
    return {
        "company": company,
        "steps": [
            f"Ask {u} Placement Cell / TPO for alumni or recruiter connections at {company}.",
            f"Ask senior batches and department groups for contacts at {company}.",
        ],
        "copy_paste_message": f"Does anyone know someone at {company}? Looking for internship guidance, 2027 CSE batch",
    }


def fetch_permitted_page_contacts(url: str) -> dict[str, Any]:
    """Politely check robots.txt and extract ONLY non-placeholder emails explicitly visible on permitted pages."""
    assert_url_fetch_permitted(url)
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"Invalid source_url: {url}")
    robots_url = f"{parsed.scheme}://{parsed.netloc}/robots.txt"
    rp = urllib.robotparser.RobotFileParser()
    r_rob = httpx.get(robots_url, timeout=10, follow_redirects=True, headers={"User-Agent": "AutoInternshipAI/1.0"})
    if r_rob.status_code == 200:
        rp.parse(r_rob.text.splitlines())
        if not rp.can_fetch("*", url):
            return {"ok": False, "robots_allowed": False, "emails": [], "reason": f"robots.txt disallows {url}"}

    r = httpx.get(url, timeout=12, follow_redirects=True, headers={"User-Agent": "AutoInternshipAI/1.0"})
    if r.status_code != 200:
        return {"ok": False, "robots_allowed": True, "status_code": r.status_code, "emails": [], "reason": f"HTTP {r.status_code}"}

    txt = re.sub(r"<[^>]+>", " ", r.text)
    txt = re.sub(r"\s+", " ", txt)
    raw_emails = sorted(set(re.findall(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", txt)))
    found = []
    for em in raw_emails:
        low = em.lower()
        if low in PLACEHOLDER_EMAILS or low.endswith((".png", ".jpg", ".svg", ".webp")) or "@example." in low:
            continue
        idx = txt.lower().find(low)
        ctx = txt[max(0, idx - 120) : idx + 150] if idx >= 0 else ""
        blocked = bool(NON_APP_PURPOSE_RE.search(ctx)) or low.startswith(("accommodation@", "accessibility@", "press@", "legal@"))
        found.append({"email": em, "context": ctx.strip(), "do_not_use_for_applications": blocked})
    return {"ok": True, "robots_allowed": True, "url": url, "emails": found}


def scan_job_for_named_contacts(job: JobPosting) -> list[dict[str, str]]:
    """Find any public hiring-contact name+title explicitly named on a job posting (never guesses emails)."""
    text = job.description or ""
    pat = re.compile(
        r"\b(?:Talent Acquisition(?: Lead)?|Recruiter|Hiring Manager|Engineering Manager|Campus Recruiter)\s*[:\-]\s*([A-Z][a-z]+(?:\s+[A-Z][a-z]+){1,2})",
    )
    out: list[dict[str, str]] = []
    for m in pat.finditer(text):
        out.append(
            {
                "name": m.group(1).strip(),
                "title": m.group(0).split(":")[0].split("-")[0].strip(),
                "source_url": job.apply_url,
                "notes": "named on public job post",
            }
        )
    return out


def check_outreach_eligibility(job: JobPosting, profile: dict[str, Any]) -> dict[str, Any]:
    """Verify graduation batch eligibility, location, role type, and criteria before drafting outreach."""
    desc = job.description or ""
    desc_low = desc.lower()
    batch_ev, batch_ok = extract_batch_evidence(job.title or "", desc)
    flags: list[str] = []
    grad_year = profile.get("graduationYear", 2027)
    edu0 = (profile.get("education") or [{}])[0] if isinstance(profile.get("education"), list) else {}
    school = (edu0.get("institution") if isinstance(edu0, dict) else None) or "Your University"

    if not batch_ok:
        flags.append(f"Graduation year ({grad_year}) is NOT confirmed in posting — marked VERIFY_MANUALLY; do not draft outreach until confirmed.")
    m_iit = re.search(r"[^.\n]*iitians[^.\n]*", desc, re.I)
    if m_iit:
        flags.append(f"Education preference phrase: \"{m_iit.group(0).strip()}\" ({school} check).")
    if "outbound funnels" in desc_low:
        flags.append("Posting text appears mixed/noisy (contains outbound sales wording).")

    # Enforce hard filter: if batch is NOT confirmed, block automated outreach
    eligible_for_outreach = bool(batch_ok)
    if job.evaluation and job.evaluation.recommendation == "REJECT":
        eligible_for_outreach = False
        flags.append("Job is REJECTED by evaluation filters.")

    exact_phrase = batch_ev if batch_ok else "not stated (batch eligibility unconfirmed)"
    return {
        "job_id": job.id,
        "company": job.company,
        "title": job.title,
        "batch_confirmed_2027": bool(batch_ok),
        "exact_phrase": exact_phrase,
        "eligible_for_outreach": eligible_for_outreach,
        "recommended_status": "APPLY" if eligible_for_outreach else "VERIFY_MANUALLY",
        "flags": flags,
    }


def lint_outreach_draft(
    body: str,
    channel: str,
    master_facts: dict[str, Any],
    profile: dict[str, Any],
    company: str = "",
    job_title: str = "",
    has_shared_context: bool = False,
) -> dict[str, Any]:
    """Strictly validate length, tone, zero spam/overclaim, links <= 2, no HTML/!, and fact grounding."""
    errors: list[str] = []
    words = len(body.split())
    chars = len(body)

    if channel in ("email", "referral_request"):
        if not (80 <= words <= 120):
            errors.append(f"Word count {words} outside required 80-120 range for {channel}.")
    elif channel == "linkedin_connect":
        if chars > 280 or chars < 20:
            errors.append(f"Character count {chars} outside <= 280 limit for linkedin_connect.")
    elif channel == "linkedin_followup":
        if not (60 <= words <= 100):
            errors.append(f"Word count {words} outside required 60-100 range for linkedin_followup.")

    if "REVIEW BEFORE SENDING" in body.upper() or "ADD A PERSONAL SENTENCE" in body.upper():
        errors.append("Draft header markers must not appear inside the message body.")
    if "!" in body:
        errors.append("Exclamation marks are not allowed.")
    if HTML_TAG_RE.search(body):
        errors.append("HTML formatting is not allowed; drafts must be plain text.")
    if TRACKING_RE.search(body):
        errors.append("Tracking parameters/pixels are forbidden.")

    links = URL_RE.findall(body)
    if len(links) > 2:
        errors.append(f"Too many links ({len(links)} > max 2).")

    m_ov = LINT_OVERCLAIM_RE.search(body)
    if m_ov:
        errors.append(f"Forbidden overclaim word: '{m_ov.group(0)}'.")
    m_sp = LINT_SPAM_RE.search(body)
    if m_sp:
        errors.append(f"Forbidden urgency/spam phrase: '{m_sp.group(0)}'.")

    edu_prof = (profile.get("education") or [{}])[0] if isinstance(profile.get("education"), list) else {}
    school_low = str((edu_prof.get("institution") if isinstance(edu_prof, dict) else None) or "").strip().lower()
    unverified_shared_phrases = ["alumni", "same city connection", "fellow"]
    if school_low:
        unverified_shared_phrases.append(f"{school_low} peer")
    if not has_shared_context and any(p in body.lower() for p in unverified_shared_phrases):
        errors.append("Claimed unverified shared connection.")

    # Verify numbers, skills, and claims strictly against master_facts + profile (masking URLs & resume filename)
    masked_body = URL_RE.sub("", body)
    masked_body = re.sub(r"\b[A-Za-z0-9_-]+_resume\.pdf\b", "tailored resume", masked_body)
    safe_check_text = re.sub(re.escape(job_title), "target role", masked_body, flags=re.I) if job_title else masked_body
    test_blob = f"{profile.get('email', '')} {safe_check_text}"
    fc = fact_check_text(test_blob, master_facts, profile)
    if fc["new_numbers"]:
        errors.append(f"Unsupported numbers: {', '.join(fc['new_numbers'])}")
    if fc["new_terms"]:
        cand_name = profile.get("fullName", "Your Name")
        allowed_extra = set(re.findall(r"[A-Za-z0-9]+", f"{company} {job_title} {cand_name}"))
        bad_terms = [t for t in fc["new_terms"] if t not in allowed_extra]
        if bad_terms:
            errors.append(f"Unsupported terms: {', '.join(bad_terms)}")

    claims = verify_claims(masked_body, master_facts, profile, llm=None, target_company=company, target_title=job_title)
    if not claims["passed"]:
        real_fails = [
            r for r in claims["claims_table"]
            if not r["passed"]
            and not (
                r["reason"] == "no matching supporting fact in master_resume_facts.json"
                and (
                    re.match(r"^(?:Hi |Hello |Thank|Best,|Best regards|Sincerely,|Please feel free|Completely understand|If you feel comfortable)", r["sentence"], re.I)
                    or company.lower() in r["sentence"].lower()
                )
            )
        ]
        if real_fails:
            errors.extend(f"Claim check failed: {r['sentence']} ({r['reason']})" for r in real_fails)

    return {"passed": len(errors) == 0, "word_count": words, "char_count": chars, "links": len(links), "errors": errors}


def create_gmail_draft_or_fallback(
    settings: Settings,
    to_email: str,
    subject: str,
    body: str,
    sender_email: str,
    eml_path: Path,
) -> dict[str, Any]:
    """Save RFC822 .eml + mailto link; create Gmail Draft ONLY with gmail.compose scope if OAuth is configured."""
    eml_path.parent.mkdir(parents=True, exist_ok=True)
    msg = EmailMessage()
    if sender_email:
        msg["From"] = sender_email
    if to_email:
        msg["To"] = to_email
    msg["Subject"] = subject
    msg.set_content(body)
    eml_path.write_bytes(msg.as_bytes())

    mailto = f"mailto:{quote(to_email)}?subject={quote(subject)}&body={quote(body)}" if to_email else ""

    token_path = settings.profile_dir / "gmail_token.json"
    if token_path.is_file():
        try:
            from google.oauth2.credentials import Credentials
            from googleapiclient.discovery import build

            creds = Credentials.from_authorized_user_file(str(token_path), scopes=GMAIL_SCOPES)
            if creds and creds.valid:
                svc = build("gmail", "v1", credentials=creds)
                raw = base64.urlsafe_b64encode(msg.as_bytes()).decode("ascii")
                # Strictly drafts().create() — NEVER messages().send()
                created = svc.users().drafts().create(userId="me", body={"message": {"raw": raw}}).execute()
                return {
                    "mode": "gmail_compose_draft",
                    "gmail_draft_id": created.get("id", ""),
                    "eml_path": str(eml_path),
                    "mailto_link": mailto,
                    "scopes": GMAIL_SCOPES,
                }
        except Exception as exc:
            return {
                "mode": "eml_mailto_fallback",
                "gmail_draft_id": "",
                "eml_path": str(eml_path),
                "mailto_link": mailto,
                "scopes": GMAIL_SCOPES,
                "oauth_note": f"OAuth compose fallback: {exc}",
            }

    return {
        "mode": "eml_mailto_fallback",
        "gmail_draft_id": "",
        "eml_path": str(eml_path),
        "mailto_link": mailto,
        "scopes": GMAIL_SCOPES,
        "oauth_note": "OAuth token not configured (compose-only fallback to .txt/.eml + mailto).",
    }


class OutreachManager:
    """Manages contacts, referral routes, suppression list, limits, drafts, and lifecycle tracking."""

    def __init__(self, db: Database | None = None, settings: Settings | None = None) -> None:
        self.settings = settings or Settings()
        self.db = db or Database(settings=self.settings)
        self.db.init_db()

    def seed_verified_defaults(self, seeds: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        """Seed user-supplied verified contacts from profile/outreach_seeds.json or caller list (idempotent)."""
        today = ist_today_str()
        if seeds is not None:
            defaults = seeds
        else:
            raw = load_json(self.settings.profile_dir / "outreach_seeds.json", [])
            defaults = raw if isinstance(raw, list) else raw.get("items", [])
        added_contacts = 0
        with self.db.session() as sess:
            for item in defaults:
                item = {**item, "date_found": item.get("date_found") or today}
                q = select(OutreachContact).where(func.lower(OutreachContact.company) == item["company"].lower())
                if item["email"]:
                    q = q.where(func.lower(OutreachContact.email) == item["email"].lower())
                else:
                    q = q.where(OutreachContact.contact_type == item["contact_type"])
                existing = sess.execute(q).scalar_one_or_none()
                if existing is None:
                    sess.add(
                        OutreachContact(
                            company=item["company"],
                            name=item["name"],
                            title=item["title"],
                            email=item["email"],
                            purpose=item["purpose"],
                            source_url=item["source_url"],
                            date_found=item["date_found"],
                            contact_type=item["contact_type"],
                            do_not_use_for_applications=item["do_not_use_for_applications"],
                        )
                    )
                    added_contacts += 1

                ref = sess.execute(
                    select(ReferralRecord).where(
                        func.lower(ReferralRecord.company) == item["company"].lower(),
                        ReferralRecord.route == item["referral_route"],
                    )
                ).scalar_one_or_none()
                if ref is None:
                    sess.add(
                        ReferralRecord(
                            company=item["company"],
                            route=item["referral_route"],
                            source_url=item["source_url"],
                            status="Planned",
                            notes="Verified from public careers/posting details",
                        )
                    )
        return {"ok": True, "seeded_contacts": added_contacts}

    def add_contact(
        self,
        company: str,
        source_url: str,
        name: str = "",
        title: str = "",
        email: str = "",
        purpose: str = "",
        linkedin_url: str = "",
        connection: str = "none",
        shared: str = "",
        do_not_use_for_applications: bool = False,
        guessed: bool = False,
        user_confirmed_email: bool = True,
    ) -> dict[str, Any]:
        """Store a manually found or published contact; strictly rejects guessed emails or missing source_url."""
        if guessed:
            raise ValueError("Refusing to store guessed or pattern-generated email address.")
        src = (source_url or "").strip()
        if not src or not re.match(r"^https?://", src, re.I):
            raise ValueError("source_url (http:// or https://) is required for every outreach contact.")

        em = (email or "").strip()
        if em:
            if not user_confirmed_email:
                raise ValueError("Refusing unverified email: user must type address copied directly from source.")
            if not re.match(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$", em) or em.lower() in PLACEHOLDER_EMAILS:
                raise ValueError(f"Invalid or placeholder email rejected: {em}")
            if not purpose:
                purpose = "user-copied directly from source page"

        li = (linkedin_url or "").strip()
        if connection not in ("1st", "2nd", "3rd", "none"):
            raise ValueError("connection must be 1st, 2nd, 3rd, or none")

        auto_block = do_not_use_for_applications or bool(NON_APP_PURPOSE_RE.search(purpose)) or em.lower().startswith(("accommodation@", "accessibility@"))
        with self.db.session() as sess:
            for ident in (em.lower(), li.lower()):
                if ident:
                    sup = sess.execute(select(SuppressionEntry).where(SuppressionEntry.identifier == ident)).scalar_one_or_none()
                    if sup:
                        raise ValueError(f"Contact '{ident}' is on suppression list ({sup.reason}).")

            c = OutreachContact(
                company=company.strip(),
                name=name.strip(),
                title=title.strip(),
                email=em,
                purpose=purpose.strip(),
                source_url=src,
                date_found=ist_today_str(),
                linkedin_url=li,
                connection_degree=connection,
                shared_context=shared.strip(),
                contact_type="published_email" if (em and not name) else "manual_person",
                do_not_use_for_applications=auto_block,
            )
            sess.add(c)
            sess.flush()
            cid = c.id
        return {"ok": True, "contact_id": cid, "company": company, "email": em, "do_not_use_for_applications": auto_block}

    def list_contacts(self) -> list[dict[str, Any]]:
        with self.db.session() as sess:
            rows = sess.execute(select(OutreachContact).order_by(OutreachContact.id.asc())).scalars().all()
            return [
                {
                    "id": c.id,
                    "company": c.company,
                    "name": c.name,
                    "title": c.title,
                    "email": c.email,
                    "purpose": c.purpose,
                    "source_url": c.source_url,
                    "date_found": c.date_found,
                    "linkedin_url": c.linkedin_url,
                    "connection": c.connection_degree,
                    "shared": c.shared_context,
                    "do_not_use_for_applications": c.do_not_use_for_applications,
                }
                for c in rows
            ]

    def _daily_limit_for_today(self, sess, now: dt.datetime) -> tuple[int, int]:
        first_sent = sess.execute(
            select(func.min(OutreachRecord.sent_at)).where(OutreachRecord.sent_at.is_not(None))
        ).scalar_one_or_none()
        if first_sent is None:
            limit = 5
        else:
            fs = first_sent.replace(tzinfo=dt.timezone.utc) if first_sent.tzinfo is None else first_sent
            days_active = (now - fs).days
            limit = 5 if days_active < 7 else 10

        today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        count_today = sess.execute(
            select(func.count(OutreachRecord.id)).where(
                OutreachRecord.created_at >= today_start,
                OutreachRecord.status.in_(["Drafted", "Sent", "Accepted", "Replied", "Referred", "Followed up"]),
            )
        ).scalar_one()
        return int(count_today), limit

    def _build_grounded_body(
        self,
        channel: str,
        contact: OutreachContact,
        job: JobPosting,
        profile: dict[str, Any],
        master_facts: dict[str, Any],
        resume_filename: str,
    ) -> tuple[str, str]:
        proj_list = master_facts.get("projects", [])
        title_low = (job.title or "").lower()
        jd_low = f"{job.title} {job.description}".lower()
        is_ui = any(k in title_low for k in ("ui", "frontend", "front-end", "react", "full stack"))
        if is_ui:
            ranked = sorted(
                proj_list,
                key=lambda p: (
                    200
                    if any(k in " ".join(p.get("stack", [])).lower() for k in ("react", "typescript", "frontend"))
                    and "mlflow" not in " ".join(p.get("stack", [])).lower()
                    else 100
                ),
                reverse=True,
            )
        else:
            ranked = sorted(proj_list, key=lambda p: sum(1 for s in p.get("stack", []) if s.lower() in jd_low), reverse=True)
        p1 = ranked[0] if ranked else {"name": "Sample Project", "stack": ["Python", "FastAPI"]}
        p1_short = p1["name"].split("–")[0].split("-")[0].strip()
        p1_stack = ", ".join(p1.get("stack", [])[:4])
        p2 = ranked[1] if len(ranked) > 1 else None
        p2_part = f" and {p2['name'].split('–')[0].split('-')[0].strip()} ({', '.join(p2.get('stack', [])[:3])})" if p2 else ""

        recipient = contact.name.split()[0] if (contact.name and contact.contact_type == "manual_person") else f"{job.company} Team"
        cand_name = profile.get("fullName", "Your Name")
        edu_m = (master_facts.get("education") or [{}])[0]
        school = edu_m.get("school", "Your University")
        deg = edu_m.get("degree", "B.Tech in Computer Science and Engineering")
        cgpa = edu_m.get("cgpa", "N/A")
        grad_yr = profile.get("graduationYear", 2027)
        avail = (
            f"I am a {grad_yr} {deg} undergraduate at {school} (CGPA: {cgpa}), available immediately for a 2 to 6 month internship."
            if job.job_type == "internship"
            else f"I am a {grad_yr} {deg} graduate at {school} (CGPA: {cgpa})."
        )
        top_stack = ", ".join(
            [s for items in master_facts.get("skills", {}).values() for s in items[:2]][:5]
        ) or "Python, SQL, and Docker"
        shared_line = f"Given our shared {contact.shared_context}, I wanted to reach out briefly. " if contact.shared_context else ""
        subject = f"Application: {job.title} – {cand_name} ({school}, {grad_yr})"

        if channel == "email":
            body = (
                f"Hello {recipient},\n\n"
                f"{shared_line}I applied for the {job.title} role at {job.company} ({job.apply_url}) because of its focus on software engineering and modern systems. "
                f"I recently built {p1_short} ({p1_stack}){p2_part}, with work across {top_stack}, and attached {resume_filename or 'my tailored resume'}.\n\n"
                f"{avail} Please feel free to disregard or point me elsewhere if another contact handles early-career applications.\n\n"
                f"Best regards,\n{cand_name}"
            )
        elif channel == "linkedin_connect":
            body = (
                f"Hi {recipient}, {shared_line}I applied for {job.title} at {job.company} "
                f"after building {p1_short} ({p1_stack}). Available immediately ({grad_yr}, {school}). No pressure at all."
            )
            if len(body) > 280:
                body = f"Hi {recipient}, I applied for {job.title} at {job.company} after building {p1_short} ({p1_stack}). {grad_yr} student, happy to connect."
        elif channel == "linkedin_followup":
            body = (
                f"Hello {recipient},\n\n"
                f"Thank you for connecting earlier regarding the {job.title} role at {job.company}. "
                f"Since applying ({job.apply_url}), I wanted to share my tailored resume {resume_filename or 'tailored_resume.pdf'} highlighting {p1_short} ({p1_stack}). "
                f"{avail} Completely understand if schedules are busy or the role has moved forward, so no obligation to reply.\n\n"
                f"Best regards,\n{cand_name}"
            )
        elif channel == "referral_request":
            body = (
                f"Hello {recipient},\n\n"
                f"Thank you for your reply. {shared_line}I am interested in the {job.title} role at {job.company} ({job.apply_url}) "
                f"and built {p1_short} ({p1_stack}){p2_part}, matching the technical stack listed in the posting. "
                f"My resume is {resume_filename or 'tailored_resume.pdf'} and {avail.lower()} "
                f"If you feel comfortable referring my profile after reviewing my work, I would appreciate it; please feel completely free to decline if you prefer.\n\n"
                f"Best regards,\n{cand_name}"
            )
        else:
            raise ValueError(f"Unsupported outreach channel: {channel}")
        return subject, body

    def draft_message(
        self,
        contact_id: int,
        job_id: int,
        channel: str = "email",
        allow_unverified: bool = False,
        override_referred: bool = False,
        now: dt.datetime | None = None,
    ) -> dict[str, Any]:
        """Generate a strict-linted, fact-checked draft (NEVER sends anything)."""
        cur_now = now or utcnow()
        profile = load_profile(self.settings)
        master_facts = load_master_facts(self.settings)

        with self.db.session() as sess:
            contact = sess.get(OutreachContact, contact_id)
            if contact is None:
                raise ValueError(f"Contact {contact_id} not found.")
            job = sess.get(JobPosting, job_id)
            if job is None:
                raise ValueError(f"Job {job_id} not found.")

            # 1. Block do_not_use_for_applications (e.g. accommodation-only addresses)
            if contact.do_not_use_for_applications:
                raise PermissionError(
                    f"Blocked: contact '{contact.email or contact.name}' is marked do_not_use_for_applications ({contact.purpose})."
                )
            if channel in ("email",) and not contact.email:
                raise ValueError(
                    f"No email stored for {contact.company} ({contact.purpose}). Paste visible address via `outreach add --email ... --source ...` first."
                )

            # 2. Suppression list check
            for ident in (contact.email.lower(), contact.linkedin_url.lower(), f"{contact.company.lower()}::{contact.name.lower()}"):
                if ident:
                    sup = sess.execute(select(SuppressionEntry).where(SuppressionEntry.identifier == ident)).scalar_one_or_none()
                    if sup:
                        raise PermissionError(f"Blocked: '{ident}' is in suppression_list ({sup.reason}).")

            # 3. Eligibility check before drafting
            elig = check_outreach_eligibility(job, profile)
            if not elig["eligible_for_outreach"] and not allow_unverified:
                if job.evaluation:
                    job.evaluation.recommendation = "VERIFY_MANUALLY"
                raise ValueError(
                    f"Outreach blocked for job {job.id} ({job.company} - {job.title}): "
                    f"batch eligibility unconfirmed ({'; '.join(elig['flags'])})."
                )

            # 4. Already referred guard
            if not override_referred and channel != "referral_request":
                active_ref = sess.execute(
                    select(ReferralRecord).where(
                        func.lower(ReferralRecord.company) == job.company.lower(),
                        ReferralRecord.status.in_(["Requested", "Accepted", "Referred"]),
                    )
                ).scalar_one_or_none()
                if active_ref:
                    raise PermissionError(
                        f"Blocked: already pursuing/received referral at {job.company} (status={active_ref.status}). Use --override-referred to bypass."
                    )

            # 5. Referral request warm/replied guard (NEVER in first cold message)
            if channel == "referral_request":
                replied = sess.execute(
                    select(OutreachRecord).where(
                        OutreachRecord.contact_id == contact.id,
                        OutreachRecord.status.in_(["Accepted", "Replied"]),
                    )
                ).scalar_one_or_none()
                is_warm = contact.connection_degree in ("1st", "2nd") or bool(contact.shared_context)
                if not replied and not is_warm:
                    raise PermissionError("Blocked: referral request allowed only after a reply or with a warm/1st/2nd connection.")

            # 6. Follow-up timing guard: ONLY 1 follow-up allowed, >= 7 days after sent_at with no reply
            if channel == "linkedin_followup":
                prev = sess.execute(
                    select(OutreachRecord)
                    .where(
                        OutreachRecord.contact_id == contact.id,
                        OutreachRecord.job_id == job.id,
                        OutreachRecord.status.in_(["Sent", "No reply", "Followed up"]),
                    )
                    .order_by(OutreachRecord.id.desc())
                ).scalar_one_or_none()
                if prev is None or prev.sent_at is None:
                    raise PermissionError("Blocked: follow-up requires a prior Sent outreach record.")
                if prev.followup_sent_at is not None or prev.status == "Followed up":
                    raise PermissionError("Blocked: only one follow-up is permitted per contact/job.")
                prev_sent = prev.sent_at.replace(tzinfo=dt.timezone.utc) if prev.sent_at.tzinfo is None else prev.sent_at
                if (cur_now - prev_sent) < dt.timedelta(days=7):
                    raise PermissionError("Blocked: follow-up allowed only after 7 days with no reply.")

            # 7. Max 2 people per company per job & daily limits
            distinct_contacts = set(
                sess.execute(
                    select(OutreachRecord.contact_id).where(
                        func.lower(OutreachRecord.company) == job.company.lower(),
                        OutreachRecord.job_id == job.id,
                    )
                ).scalars().all()
            )
            if contact.id not in distinct_contacts and len(distinct_contacts) >= 2:
                raise PermissionError(f"Blocked: limit of at most 2 contacts per company per job reached for {job.company} job {job.id}.")

            used_today, daily_limit = self._daily_limit_for_today(sess, cur_now)
            if used_today >= daily_limit:
                raise PermissionError(f"Blocked: daily outreach limit reached ({used_today}/{daily_limit}).")

            ra = sess.execute(
                select(ResumeArtifact).where(ResumeArtifact.job_id == job.id, ResumeArtifact.pdf_path != "deleted").order_by(ResumeArtifact.id.desc())
            ).scalars().first()
            resume_filename = Path(ra.pdf_path).name if (ra and ra.pdf_path) else f"Candidate_{job.company.lower().replace(' ', '-')}_resume.pdf"

            subject, body = self._build_grounded_body(channel, contact, job, profile, master_facts, resume_filename)
            lint = lint_outreach_draft(
                body=body,
                channel=channel,
                master_facts=master_facts,
                profile=profile,
                company=job.company,
                job_title=job.title,
                has_shared_context=bool(contact.shared_context),
            )
            if not lint["passed"]:
                raise ValueError(f"Outreach draft failed strict linter: {lint['errors']}")

            paths = resolve_job_paths(self.settings, job.company, job.title, job_id=job.id)
            out_dir = paths["job_dir"]
            out_dir.mkdir(parents=True, exist_ok=True)
            txt_path = out_dir / f"{paths['file_stem']}_outreach_{channel}_{contact.id}.txt"
            eml_path = out_dir / f"{paths['file_stem']}_outreach_{channel}_{contact.id}.eml"

            file_content = (
                "REVIEW BEFORE SENDING\n"
                "ADD A PERSONAL SENTENCE\n"
                f"To: {contact.email or contact.linkedin_url or contact.name}\n"
                f"Subject: {subject if channel == 'email' else channel}\n"
                f"Purpose: {contact.purpose or contact.contact_type}\n"
                f"Source: {contact.source_url}\n"
                "---\n\n"
                f"{body}\n"
            )
            txt_path.write_text(file_content, encoding="utf-8")

            gmail_info: dict[str, Any] = {"mode": "linkedin_note_only", "gmail_draft_id": "", "eml_path": "", "mailto_link": ""}
            if channel == "email":
                gmail_info = create_gmail_draft_or_fallback(
                    settings=self.settings,
                    to_email=contact.email,
                    subject=subject,
                    body=body,
                    sender_email=str(profile.get("email", "")),
                    eml_path=eml_path,
                )

            rec = OutreachRecord(
                contact_id=contact.id,
                job_id=job.id,
                company=job.company,
                channel=channel,
                status="Drafted",
                subject=subject if channel == "email" else channel,
                draft_body=body,
                draft_path=str(txt_path),
                eml_path=gmail_info.get("eml_path", ""),
                mailto_link=gmail_info.get("mailto_link", ""),
                gmail_draft_id=gmail_info.get("gmail_draft_id", ""),
                created_at=cur_now,
            )
            sess.add(rec)
            sess.flush()
            rec_id = rec.id

        return {
            "ok": True,
            "record_id": rec_id,
            "company": job.company,
            "job_id": job.id,
            "channel": channel,
            "status": "Drafted",
            "lint": lint,
            "draft_path": str(txt_path),
            "eml_path": gmail_info.get("eml_path", ""),
            "mailto_link": gmail_info.get("mailto_link", ""),
            "gmail_mode": gmail_info.get("mode", ""),
            "gmail_draft_id": gmail_info.get("gmail_draft_id", ""),
            "scopes": GMAIL_SCOPES,
            "sent": False,
        }

    def mark_status(self, record_id: int, status: str, now: dt.datetime | None = None) -> dict[str, Any]:
        if status not in OUTREACH_STATUSES:
            raise ValueError(f"Invalid outreach status '{status}'. Allowed: {OUTREACH_STATUSES}")
        cur_now = now or utcnow()
        with self.db.session() as sess:
            rec = sess.get(OutreachRecord, record_id)
            if rec is None:
                raise ValueError(f"Outreach record {record_id} not found.")
            rec.status = status
            if status == "Sent" and rec.sent_at is None:
                rec.sent_at = cur_now
            elif status in ("Accepted", "Replied"):
                rec.replied_at = cur_now
            elif status == "Followed up":
                rec.followup_sent_at = cur_now
            elif status in ("Declined", "Bounced"):
                contact = sess.get(OutreachContact, rec.contact_id)
                if contact:
                    for ident in (contact.email.lower(), contact.linkedin_url.lower(), f"{contact.company.lower()}::{contact.name.lower()}"):
                        if ident:
                            ex = sess.execute(select(SuppressionEntry).where(SuppressionEntry.identifier == ident)).scalar_one_or_none()
                            if ex is None:
                                sess.add(SuppressionEntry(identifier=ident, company=contact.company, reason=status.lower()))
            return {"ok": True, "record_id": rec.id, "status": rec.status, "sent_at": str(rec.sent_at or "")}

    def forget(self, identifier: str, company: str = "") -> dict[str, Any]:
        """Add email / LinkedIn URL / company::name to permanent suppression list."""
        ident = identifier.strip().lower()
        if not ident:
            raise ValueError("Identifier cannot be empty.")
        with self.db.session() as sess:
            ex = sess.execute(select(SuppressionEntry).where(SuppressionEntry.identifier == ident)).scalar_one_or_none()
            if ex is None:
                sess.add(SuppressionEntry(identifier=ident, company=company.strip(), reason="forgotten"))
        return {"ok": True, "suppressed": ident}

    def followup_due(self, now: dt.datetime | None = None) -> list[dict[str, Any]]:
        """List Sent outreach records >= 7 days old with no reply and no prior follow-up."""
        cur_now = now or utcnow()
        cutoff = cur_now - dt.timedelta(days=7)
        with self.db.session() as sess:
            rows = sess.execute(
                select(OutreachRecord).where(
                    OutreachRecord.status.in_(["Sent", "No reply"]),
                    OutreachRecord.sent_at.is_not(None),
                    OutreachRecord.followup_sent_at.is_(None),
                )
            ).scalars().all()
            due: list[dict[str, Any]] = []
            for r in rows:
                sa = r.sent_at.replace(tzinfo=dt.timezone.utc) if r.sent_at.tzinfo is None else r.sent_at
                if sa <= cutoff:
                    due.append(
                        {
                            "record_id": r.id,
                            "contact_id": r.contact_id,
                            "job_id": r.job_id,
                            "company": r.company,
                            "sent_at": sa.isoformat(),
                            "days_elapsed": (cur_now - sa).days,
                        }
                    )
            return due

    def list_outreach(self) -> list[dict[str, Any]]:
        with self.db.session() as sess:
            rows = sess.execute(select(OutreachRecord).order_by(OutreachRecord.id.asc())).scalars().all()
            return [
                {
                    "id": r.id,
                    "contact_id": r.contact_id,
                    "job_id": r.job_id,
                    "company": r.company,
                    "channel": r.channel,
                    "status": r.status,
                    "draft_path": r.draft_path,
                    "eml_path": r.eml_path,
                    "gmail_draft_id": r.gmail_draft_id,
                    "sent_at": str(r.sent_at or ""),
                }
                for r in rows
            ]

    def add_referral(
        self,
        company: str,
        route: str = "ask an employee",
        source_url: str = "",
        job_id: int | None = None,
        person_name: str = "",
        contact_id: int | None = None,
        status: str = "Planned",
        notes: str = "",
    ) -> dict[str, Any]:
        if status not in REFERRAL_STATUSES:
            raise ValueError(f"Invalid referral status '{status}'. Allowed: {REFERRAL_STATUSES}")
        with self.db.session() as sess:
            r = ReferralRecord(
                company=company.strip(),
                job_id=job_id,
                route=route.strip() or "unknown",
                source_url=source_url.strip(),
                contact_id=contact_id,
                person_name=person_name.strip(),
                status=status,
                notes=notes.strip(),
            )
            sess.add(r)
            sess.flush()
            rid = r.id
        return {"ok": True, "referral_id": rid, "company": company, "route": route, "status": status}

    def update_referral(self, referral_id: int, status: str, notes: str = "") -> dict[str, Any]:
        if status not in REFERRAL_STATUSES:
            raise ValueError(f"Invalid referral status '{status}'. Allowed: {REFERRAL_STATUSES}")
        with self.db.session() as sess:
            r = sess.get(ReferralRecord, referral_id)
            if r is None:
                raise ValueError(f"Referral {referral_id} not found.")
            r.status = status
            if notes:
                r.notes = notes
            return {"ok": True, "referral_id": r.id, "company": r.company, "status": r.status}

    def list_referrals(self) -> list[dict[str, Any]]:
        with self.db.session() as sess:
            rows = sess.execute(select(ReferralRecord).order_by(ReferralRecord.id.asc())).scalars().all()
            return [
                {
                    "id": r.id,
                    "company": r.company,
                    "job_id": r.job_id,
                    "route": r.route,
                    "person_name": r.person_name,
                    "status": r.status,
                    "source_url": r.source_url,
                    "notes": r.notes,
                }
                for r in rows
            ]
