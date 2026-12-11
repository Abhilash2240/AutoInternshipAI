"""SQLAlchemy ORM models for AutoInternshipAI (SQLite primary, PostgreSQL-compatible)."""

from __future__ import annotations

import datetime as dt
from typing import Optional

from sqlalchemy import (
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    JSON,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def utcnow() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


APPLICATION_STATUSES = [
    "Discovered",
    "Shortlisted",
    "Resume Prepared",
    "Ready for Review",
    "Applied",
    "Assessment",
    "Interview",
    "Rejected",
    "Offer",
    "Withdrawn",
]


class Base(DeclarativeBase):
    pass


class JobPosting(Base):
    __tablename__ = "job_postings"
    __table_args__ = (UniqueConstraint("normalized_url", name="uq_job_normalized_url"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    external_id: Mapped[str] = mapped_column(String(128), default="", index=True)
    title: Mapped[str] = mapped_column(String(300), index=True)
    company: Mapped[str] = mapped_column(String(200), index=True)
    location: Mapped[str] = mapped_column(String(300), default="")
    job_type: Mapped[str] = mapped_column(String(64), default="unknown")  # internship | full_time | unknown
    description: Mapped[str] = mapped_column(Text, default="")
    experience_required: Mapped[str] = mapped_column(String(200), default="")
    batch_eligibility: Mapped[str] = mapped_column(String(200), default="")
    compensation_raw: Mapped[str] = mapped_column(String(200), default="")
    compensation_inr_display: Mapped[str] = mapped_column(String(200), default="unknown")
    compensation_status: Mapped[str] = mapped_column(String(32), default="unknown")  # ok | low | unpaid | unknown
    apply_url: Mapped[str] = mapped_column(String(1000))
    normalized_url: Mapped[str] = mapped_column(String(1000), index=True)
    source: Mapped[str] = mapped_column(String(100), default="unknown")
    company_tier: Mapped[str] = mapped_column(String(32), default="unknown")  # startup | established | unknown
    ai_focus: Mapped[bool] = mapped_column(Boolean, default=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    suspicious_flags: Mapped[list] = mapped_column(JSON, default=list)
    deadline: Mapped[str] = mapped_column(String(64), default="")
    internship_dates: Mapped[str] = mapped_column(String(200), default="")
    work_mode: Mapped[str] = mapped_column(String(32), default="unknown")  # onsite | remote | hybrid | unknown
    posted_at: Mapped[str] = mapped_column(String(64), default="")
    discovered_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    verified_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    evaluation: Mapped[Optional["JobEvaluation"]] = relationship(back_populates="job", uselist=False, cascade="all, delete-orphan")
    applications: Mapped[list["Application"]] = relationship(back_populates="job", cascade="all, delete-orphan")


class JobEvaluation(Base):
    __tablename__ = "job_evaluations"
    __table_args__ = (UniqueConstraint("job_id", name="uq_eval_job_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    job_id: Mapped[int] = mapped_column(ForeignKey("job_postings.id", ondelete="CASCADE"), index=True)
    eligible: Mapped[bool] = mapped_column(Boolean, default=True, index=True)
    hard_reject_reasons: Mapped[list] = mapped_column(JSON, default=list)
    exact_reject_phrases: Mapped[list] = mapped_column(JSON, default=list)
    match_score: Mapped[float] = mapped_column(Float, default=0.0, index=True)
    recommendation: Mapped[str] = mapped_column(String(32), default="SKIP")  # APPLY | MAYBE | SKIP | REJECT
    reasons: Mapped[list] = mapped_column(JSON, default=list)
    missing_skills: Mapped[list] = mapped_column(JSON, default=list)
    matched_keywords: Mapped[list] = mapped_column(JSON, default=list)
    recommended_track: Mapped[str] = mapped_column(String(64), default="swe")
    track_scores: Mapped[dict] = mapped_column(JSON, default=dict)
    track_reason: Mapped[str] = mapped_column(String(400), default="")
    pay_flagged_unknown: Mapped[bool] = mapped_column(Boolean, default=False)
    batch_evidence: Mapped[str] = mapped_column(String(300), default="not stated")
    verify_batch_manually: Mapped[bool] = mapped_column(Boolean, default=False)
    role_family_match: Mapped[bool] = mapped_column(Boolean, default=True)
    first_reported_date: Mapped[str] = mapped_column(String(32), default="")
    score_breakdown: Mapped[dict] = mapped_column(JSON, default=dict)
    evaluated_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    job: Mapped["JobPosting"] = relationship(back_populates="evaluation")


class ResumeArtifact(Base):
    __tablename__ = "resume_artifacts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    job_id: Mapped[Optional[int]] = mapped_column(ForeignKey("job_postings.id", ondelete="SET NULL"), nullable=True, index=True)
    version_name: Mapped[str] = mapped_column(String(200), index=True)
    track: Mapped[str] = mapped_column(String(64), default="swe")  # swe | backend | python | aiml | genai | fullstack | ai_evaluation_content
    pdf_path: Mapped[str] = mapped_column(String(1000))
    tex_path: Mapped[str] = mapped_column(String(1000), default="")
    docx_path: Mapped[str] = mapped_column(String(1000), default="")
    fact_check_passed: Mapped[bool] = mapped_column(Boolean, default=True)
    fact_check_notes: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class CoverLetterArtifact(Base):
    __tablename__ = "cover_letters"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    job_id: Mapped[int] = mapped_column(ForeignKey("job_postings.id", ondelete="CASCADE"), index=True)
    version_name: Mapped[str] = mapped_column(String(200))
    text_path: Mapped[str] = mapped_column(String(1000))
    pdf_path: Mapped[str] = mapped_column(String(1000), default="")
    content: Mapped[str] = mapped_column(Text, default="")
    answers_json: Mapped[dict] = mapped_column(JSON, default=dict)
    missing_info_questions: Mapped[list] = mapped_column(JSON, default=list)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Application(Base):
    __tablename__ = "applications"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    app_code: Mapped[str] = mapped_column(String(32), unique=True, index=True)
    job_id: Mapped[int] = mapped_column(ForeignKey("job_postings.id", ondelete="CASCADE"), index=True)
    company: Mapped[str] = mapped_column(String(200), index=True)
    title: Mapped[str] = mapped_column(String(300), index=True)
    url: Mapped[str] = mapped_column(String(1000))
    location: Mapped[str] = mapped_column(String(300), default="")
    job_type: Mapped[str] = mapped_column(String(64), default="")
    compensation: Mapped[str] = mapped_column(String(200), default="unknown")
    match_score: Mapped[float] = mapped_column(Float, default=0.0)
    deadline: Mapped[str] = mapped_column(String(64), default="")
    resume_version: Mapped[str] = mapped_column(String(200), default="")
    cover_letter_version: Mapped[str] = mapped_column(String(200), default="")
    status: Mapped[str] = mapped_column(String(64), default="Discovered", index=True)
    applied_date: Mapped[str] = mapped_column(String(32), default="")
    follow_up_date: Mapped[str] = mapped_column(String(32), default="")
    notes: Mapped[str] = mapped_column(Text, default="")
    interview_status: Mapped[str] = mapped_column(String(128), default="")
    automation_report: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)

    job: Mapped["JobPosting"] = relationship(back_populates="applications")
    interview_preps: Mapped[list["InterviewPrep"]] = relationship(back_populates="application", cascade="all, delete-orphan")


class AnswerBankEntry(Base):
    __tablename__ = "answer_bank"
    __table_args__ = (UniqueConstraint("question_key", name="uq_answer_question_key"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    question_key: Mapped[str] = mapped_column(String(300), index=True)
    question_text: Mapped[str] = mapped_column(Text)
    answer_text: Mapped[str] = mapped_column(Text)
    source: Mapped[str] = mapped_column(String(64), default="profile")
    updated_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class InterviewPrep(Base):
    __tablename__ = "interview_preps"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    application_id: Mapped[int] = mapped_column(ForeignKey("applications.id", ondelete="CASCADE"), index=True)
    notes_path: Mapped[str] = mapped_column(String(1000))
    prep_json: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    application: Mapped["Application"] = relationship(back_populates="interview_preps")


class DiscoveryRun(Base):
    __tablename__ = "discovery_runs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_type: Mapped[str] = mapped_column(String(64), default="manual")
    started_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    finished_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    status: Mapped[str] = mapped_column(String(32), default="running")
    stats: Mapped[dict] = mapped_column(JSON, default=dict)
    error_message: Mapped[str] = mapped_column(Text, default="")


OUTREACH_STATUSES = (
    "Drafted",
    "Sent",
    "Accepted",
    "Replied",
    "Referred",
    "Followed up",
    "No reply",
    "Declined",
    "Bounced",
)

REFERRAL_STATUSES = ("Planned", "Requested", "Accepted", "Referred", "Declined", "No reply")


class OutreachContact(Base):
    __tablename__ = "outreach_contacts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    company: Mapped[str] = mapped_column(String(200), index=True)
    name: Mapped[str] = mapped_column(String(200), default="")
    title: Mapped[str] = mapped_column(String(200), default="")
    email: Mapped[str] = mapped_column(String(320), default="", index=True)
    purpose: Mapped[str] = mapped_column(String(400), default="")
    source_url: Mapped[str] = mapped_column(String(1000))
    date_found: Mapped[str] = mapped_column(String(32), default="")
    linkedin_url: Mapped[str] = mapped_column(String(1000), default="")
    connection_degree: Mapped[str] = mapped_column(String(16), default="none")  # 1st | 2nd | 3rd | none
    shared_context: Mapped[str] = mapped_column(String(300), default="")
    contact_type: Mapped[str] = mapped_column(String(64), default="published_email")
    do_not_use_for_applications: Mapped[bool] = mapped_column(Boolean, default=False)
    notes: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class OutreachRecord(Base):
    __tablename__ = "outreach_records"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    contact_id: Mapped[int] = mapped_column(ForeignKey("outreach_contacts.id", ondelete="CASCADE"), index=True)
    job_id: Mapped[Optional[int]] = mapped_column(ForeignKey("job_postings.id", ondelete="SET NULL"), nullable=True, index=True)
    company: Mapped[str] = mapped_column(String(200), index=True)
    channel: Mapped[str] = mapped_column(String(32))  # email | linkedin_connect | linkedin_followup | referral_request
    status: Mapped[str] = mapped_column(String(32), default="Drafted", index=True)
    subject: Mapped[str] = mapped_column(String(300), default="")
    draft_body: Mapped[str] = mapped_column(Text, default="")
    draft_path: Mapped[str] = mapped_column(String(1000), default="")
    eml_path: Mapped[str] = mapped_column(String(1000), default="")
    mailto_link: Mapped[str] = mapped_column(String(1500), default="")
    gmail_draft_id: Mapped[str] = mapped_column(String(200), default="")
    sent_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    replied_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    followup_sent_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class SuppressionEntry(Base):
    __tablename__ = "suppression_list"
    __table_args__ = (UniqueConstraint("identifier", name="uq_suppression_identifier"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    identifier: Mapped[str] = mapped_column(String(320), index=True)
    company: Mapped[str] = mapped_column(String(200), default="")
    reason: Mapped[str] = mapped_column(String(120), default="do_not_contact")
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ReferralRecord(Base):
    __tablename__ = "referrals"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    company: Mapped[str] = mapped_column(String(200), index=True)
    job_id: Mapped[Optional[int]] = mapped_column(ForeignKey("job_postings.id", ondelete="SET NULL"), nullable=True, index=True)
    route: Mapped[str] = mapped_column(String(200), default="unknown")
    source_url: Mapped[str] = mapped_column(String(1000), default="")
    contact_id: Mapped[Optional[int]] = mapped_column(ForeignKey("outreach_contacts.id", ondelete="SET NULL"), nullable=True)
    person_name: Mapped[str] = mapped_column(String(200), default="")
    status: Mapped[str] = mapped_column(String(32), default="Planned")
    notes: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)
