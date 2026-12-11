"""CLI entry point for AutoInternshipAI agents, orchestrator, and scheduler management."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys

from autointernship.agents.automation import ApplicationAutomationAgent
from autointernship.agents.cover_letter import CoverLetterAgent
from autointernship.agents.discovery import JobDiscoveryAgent
from autointernship.agents.evaluation import JobEvaluationAgent
from autointernship.agents.interview_prep import InterviewPrepAgent
from autointernship.agents.outreach import OutreachManager
from autointernship.agents.resume import ResumeTailoringAgent
from autointernship.agents.tracker import TrackerAgent
from autointernship.cleanup import format_cleanup_text, run_cleanup
from autointernship.daily import run_daily
from autointernship.doctor import format_doctor_text, run_doctor
from autointernship.orchestrator import PipelineOrchestrator
from autointernship.self_assessed import add_self_assessed, load_self_assessed, remove_self_assessed

TASK_NAME = "AutoInternshipAI_Daily_7PM_IST"


def _run_ps(cmd: str) -> tuple[int, str]:
    r = subprocess.run(["powershell", "-NoProfile", "-Command", cmd], capture_output=True, text=True)
    return r.returncode, (r.stdout + r.stderr).strip()


def scheduler_action(action: str) -> dict:
    if action == "status":
        code, out = _run_ps(
            f"Get-ScheduledTask -TaskName '{TASK_NAME}' -ErrorAction Stop | "
            f"Select-Object TaskName, State | ConvertTo-Json; "
            f"Get-ScheduledTaskInfo -TaskName '{TASK_NAME}' -ErrorAction Stop | "
            f"Select-Object LastRunTime, NextRunTime, LastTaskResult | ConvertTo-Json"
        )
        return {"ok": code == 0, "action": action, "output": out}
    if action == "run_now":
        code, out = _run_ps(f"Start-ScheduledTask -TaskName '{TASK_NAME}'")
        return {"ok": code == 0, "action": action, "output": out or "Started"}
    if action == "pause":
        code, out = _run_ps(f"Disable-ScheduledTask -TaskName '{TASK_NAME}' | Out-Null; 'Paused'")
        return {"ok": code == 0, "action": action, "output": out}
    if action == "resume":
        code, out = _run_ps(f"Enable-ScheduledTask -TaskName '{TASK_NAME}' | Out-Null; 'Resumed'")
        return {"ok": code == 0, "action": action, "output": out}
    if action == "uninstall":
        code, out = _run_ps(f"Unregister-ScheduledTask -TaskName '{TASK_NAME}' -Confirm:$false; 'Uninstalled'")
        return {"ok": code == 0, "action": action, "output": out}
    return {"ok": False, "error": f"Unknown scheduler action: {action}"}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="autointernship", description="AutoInternshipAI CLI")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_disc = sub.add_parser("discover", help="Run Job Discovery Agent")
    p_disc.add_argument("--max-companies", type=int, default=None)
    p_disc.add_argument("--verify", action="store_true")

    p_eval = sub.add_parser("evaluate", help="Run Job Evaluation Agent")
    p_eval.add_argument("--reevaluate", action="store_true")
    p_eval.add_argument("--llm", action="store_true")

    p_res = sub.add_parser("resume", help="Run Resume Tailoring Agent")
    p_res.add_argument("--job-id", type=int, default=None)
    p_res.add_argument("--track", default=None)
    p_res.add_argument("--all-tracks", action="store_true")
    p_res.add_argument("--llm", action="store_true")

    p_cl = sub.add_parser("cover-letter", aliases=["cover"], help="Run Cover Letter Agent")
    p_cl.add_argument("--job-id", type=int, required=True)
    p_cl.add_argument("--question", action="append", default=[])
    p_cl.add_argument("--llm", action="store_true")

    p_auto = sub.add_parser("fill", help="Run Application Automation Agent (Playwright, stops before submit)")
    p_auto.add_argument("--job-id", type=int, required=True)
    p_auto.add_argument("--resume", default="")
    p_auto.add_argument("--cover-letter", default="")
    p_auto.add_argument("--headless", action="store_true")
    p_auto.add_argument("--no-wait", action="store_true", help="Do not wait for 'done' in terminal")

    p_trk = sub.add_parser("tracker", help="Run Tracker Agent")
    p_trk.add_argument("--update", default=None, help="app_code to update")
    p_trk.add_argument("--status", default=None)
    p_trk.add_argument("--confirm", action="store_true", help="Required for state-changing status='Applied' update")
    p_trk.add_argument("--no-export", action="store_true")

    p_int = sub.add_parser("interview-prep", help="Run Interview Prep Agent")
    p_int.add_argument("--app-code", required=True)
    p_int.add_argument("--llm", action="store_true")

    p_orch = sub.add_parser("orchestrate", help="Run full pipeline orchestrator")
    p_orch.add_argument("--top", type=int, default=10)
    p_orch.add_argument("--max-companies", type=int, default=None)
    p_orch.add_argument("--verify", action="store_true")
    p_orch.add_argument("--llm", action="store_true")
    p_orch.add_argument("--cover-letters", action="store_true", help="Also generate cover letters (off by default)")

    p_daily = sub.add_parser("daily", help="Run daily standalone pipeline")
    p_daily.add_argument("--top", type=int, default=10)
    p_daily.add_argument("--max-companies", type=int, default=None)
    p_daily.add_argument("--mode", default="classic", choices=["classic", "agentic"], help="Execution mode (classic is default & fallback)")

    p_sched = sub.add_parser("scheduler", help="Manage Windows Task Scheduler job")
    p_sched.add_argument("action", choices=["status", "run_now", "pause", "resume", "uninstall"])

    p_doc = sub.add_parser("doctor", help="Check system readiness, keys, scheduler, TODOs, sources, and runs")
    p_doc.add_argument("--json", action="store_true", help="Output machine-readable JSON")

    p_clean = sub.add_parser("cleanup", help="Clean generated daily output folders (dry run by default)")
    p_clean.add_argument("--date", default=None, help="Delete one day folder YYYY-MM-DD")
    p_clean.add_argument("--older-than", type=int, default=None, help="Delete day folders older than N days")
    p_clean.add_argument("--all-generated", action="store_true", help="Delete all generated daily output folders")
    p_clean.add_argument("--confirm", action="store_true", help="Actually delete (default is dry run)")
    p_clean.add_argument("--include-applied", action="store_true", help="Override protection for Applied/Assessment/Interview/Offer")
    p_clean.add_argument("--json", action="store_true", help="Output JSON")

    p_skills = sub.add_parser("skills", help="Manage self-assessed skills (profile/skills_self_assessed.json)")
    skills_sub = p_skills.add_subparsers(dest="skills_action", required=True)
    p_sk_add = skills_sub.add_parser("add", help="Add or update a self-assessed skill (requires non-empty evidence)")
    p_sk_add.add_argument("skill")
    p_sk_add.add_argument("--level", required=True, choices=["familiar", "learning", "Familiar", "Learning"])
    p_sk_add.add_argument("--evidence", required=True)
    skills_sub.add_parser("list", help="List confirmed self-assessed skills")
    p_sk_rm = skills_sub.add_parser("remove", help="Remove a self-assessed skill")
    p_sk_rm.add_argument("skill")

    p_out = sub.add_parser("outreach", help="Manage published contacts, suppression list, and outreach drafts (NEVER auto-sends)")
    out_sub = p_out.add_subparsers(dest="outreach_action", required=True)
    p_oa = out_sub.add_parser("add", help="Add manually found contact or verified published address")
    p_oa.add_argument("--company", required=True)
    p_oa.add_argument("--name", default="")
    p_oa.add_argument("--title", default="")
    p_oa.add_argument("--linkedin-url", default="")
    p_oa.add_argument("--connection", default="none", choices=["1st", "2nd", "3rd", "none"])
    p_oa.add_argument("--shared", default="")
    p_oa.add_argument("--email", default="")
    p_oa.add_argument("--purpose", default="")
    p_oa.add_argument("--source", required=True)
    p_oa.add_argument("--do-not-use", action="store_true")

    out_sub.add_parser("list", help="List contacts and outreach records")
    out_sub.add_parser("check-contacts", help="Seed verified published contacts and referral routes")

    p_od = out_sub.add_parser("draft", help="Create a linted, fact-grounded email/LinkedIn/referral draft")
    p_od.add_argument("--contact-id", type=int, required=True)
    p_od.add_argument("--job-id", type=int, required=True)
    p_od.add_argument("--channel", default="email", choices=["email", "linkedin_connect", "linkedin_followup", "referral_request"])
    p_od.add_argument("--allow-unverified", action="store_true")
    p_od.add_argument("--override-referred", action="store_true")
    p_od.add_argument("--confirm", action="store_true", help="Required when creating Gmail drafts (--channel email)")

    p_old = out_sub.add_parser("linkedin-draft", help="Create LinkedIn connection note (max 280 chars)")
    p_old.add_argument("--contact-id", type=int, required=True)
    p_old.add_argument("--job-id", type=int, required=True)
    p_old.add_argument("--allow-unverified", action="store_true")

    p_os = out_sub.add_parser("sent", help="Mark an outreach draft as Sent (requires --confirm)")
    p_os.add_argument("--id", type=int, required=True)
    p_os.add_argument("--confirm", action="store_true", help="Explicit confirmation required to mark outreach Sent")
    p_or = out_sub.add_parser("replied", help="Mark outreach record Accepted/Replied/Declined/Bounced")
    p_or.add_argument("--id", type=int, required=True)
    p_or.add_argument("--status", default="Replied", choices=["Accepted", "Replied", "Declined", "Bounced", "No reply", "Followed up"])
    out_sub.add_parser("followup-due", help="List outreach sent >= 7 days ago with no reply")
    p_of = out_sub.add_parser("forget", help="Add identifier (email/linkedin URL) to permanent suppression list")
    p_of.add_argument("--identifier", required=True)
    p_of.add_argument("--company", default="")

    p_ref = sub.add_parser("referral", help="Track referral routes and referral request drafts")
    ref_sub = p_ref.add_subparsers(dest="referral_action", required=True)
    p_ra = ref_sub.add_parser("add", help="Add or record a company referral route/person")
    p_ra.add_argument("--company", required=True)
    p_ra.add_argument("--route", default="ask an employee")
    p_ra.add_argument("--source", default="")
    p_ra.add_argument("--job-id", type=int, default=None)
    p_ra.add_argument("--person", default="")
    p_ra.add_argument("--notes", default="")
    ref_sub.add_parser("list", help="List tracked referral routes")
    p_ru = ref_sub.add_parser("update", help="Update referral status")
    p_ru.add_argument("--id", type=int, required=True)
    p_ru.add_argument("--status", required=True, choices=["Planned", "Requested", "Accepted", "Referred", "Declined", "No reply"])
    p_ru.add_argument("--notes", default="")
    p_rd = ref_sub.add_parser("draft", help="Draft a warm/post-reply referral request (80-120 words)")
    p_rd.add_argument("--contact-id", type=int, required=True)
    p_rd.add_argument("--job-id", type=int, required=True)
    p_rd.add_argument("--allow-unverified", action="store_true")

    args = ap.parse_args(argv)
    if args.cmd == "discover":
        out = JobDiscoveryAgent().run(max_companies=args.max_companies, verify_urls=args.verify).to_dict()
    elif args.cmd == "evaluate":
        out = JobEvaluationAgent().run(reevaluate=args.reevaluate, use_llm=args.llm).to_dict()
    elif args.cmd == "resume":
        out = ResumeTailoringAgent().run(job_id=args.job_id, track=args.track, build_all_tracks=args.all_tracks, use_llm=args.llm).to_dict()
    elif args.cmd in ("cover-letter", "cover"):
        out = CoverLetterAgent().run(job_id=args.job_id, questions=args.question, use_llm=args.llm).to_dict()
    elif args.cmd == "cleanup":
        out = run_cleanup(
            date=args.date,
            older_than=args.older_than,
            all_generated=args.all_generated,
            confirm=args.confirm,
            include_applied=args.include_applied,
        )
        if not args.json:
            if sys.stdout is not None:
                print(format_cleanup_text(out))
            return 0 if out.get("ok", True) else 1
    elif args.cmd == "fill":
        out = ApplicationAutomationAgent().run(
            job_id=args.job_id,
            resume_pdf=args.resume,
            cover_letter_pdf=args.cover_letter,
            headless=args.headless,
            wait_for_user=(not args.headless and not args.no_wait),
        ).to_dict()
    elif args.cmd == "skills":
        if args.skills_action == "add":
            try:
                out = add_self_assessed(args.skill, args.level, args.evidence)
            except ValueError as exc:
                out = {"ok": False, "error": str(exc)}
        elif args.skills_action == "list":
            entries = load_self_assessed()
            out = {"ok": True, "count": len(entries), "skills": entries}
        elif args.skills_action == "remove":
            out = remove_self_assessed(args.skill)
        else:
            out = {"ok": False, "error": "Unknown skills action"}
    elif args.cmd == "outreach":
        om = OutreachManager()
        try:
            if args.outreach_action == "check-contacts":
                out = om.seed_verified_defaults()
            elif args.outreach_action == "add":
                out = om.add_contact(
                    company=args.company,
                    source_url=args.source,
                    name=args.name,
                    title=args.title,
                    email=args.email,
                    purpose=args.purpose,
                    linkedin_url=args.linkedin_url,
                    connection=args.connection,
                    shared=args.shared,
                    do_not_use_for_applications=args.do_not_use,
                )
            elif args.outreach_action == "list":
                out = {"ok": True, "contacts": om.list_contacts(), "outreach": om.list_outreach()}
            elif args.outreach_action == "draft":
                if args.channel == "email" and not args.confirm:
                    raise PermissionError("Refusing to create Gmail draft without explicit --confirm flag.")
                out = om.draft_message(
                    contact_id=args.contact_id,
                    job_id=args.job_id,
                    channel=args.channel,
                    allow_unverified=args.allow_unverified,
                    override_referred=args.override_referred,
                )
            elif args.outreach_action == "linkedin-draft":
                out = om.draft_message(
                    contact_id=args.contact_id,
                    job_id=args.job_id,
                    channel="linkedin_connect",
                    allow_unverified=args.allow_unverified,
                )
            elif args.outreach_action == "sent":
                if not args.confirm:
                    raise PermissionError("Refusing to mark outreach as Sent without explicit --confirm flag.")
                out = om.mark_status(args.id, "Sent")
            elif args.outreach_action == "replied":
                out = om.mark_status(args.id, args.status)
            elif args.outreach_action == "followup-due":
                due = om.followup_due()
                out = {"ok": True, "due": due}
            elif args.outreach_action == "forget":
                out = om.forget(args.identifier, company=args.company)
            else:
                out = {"ok": False, "error": "Unknown outreach action"}
        except (ValueError, PermissionError) as exc:
            out = {"ok": False, "error": str(exc)}
    elif args.cmd == "referral":
        om = OutreachManager()
        try:
            if args.referral_action == "add":
                out = om.add_referral(
                    company=args.company,
                    route=args.route,
                    source_url=args.source,
                    job_id=args.job_id,
                    person_name=args.person,
                    notes=args.notes,
                )
            elif args.referral_action == "list":
                out = {"ok": True, "referrals": om.list_referrals()}
            elif args.referral_action == "update":
                out = om.update_referral(args.id, args.status, notes=args.notes)
            elif args.referral_action == "draft":
                out = om.draft_message(
                    contact_id=args.contact_id,
                    job_id=args.job_id,
                    channel="referral_request",
                    allow_unverified=args.allow_unverified,
                )
            else:
                out = {"ok": False, "error": "Unknown referral action"}
        except (ValueError, PermissionError) as exc:
            out = {"ok": False, "error": str(exc)}
    elif args.cmd == "tracker":
        ta = TrackerAgent()
        if args.update and args.status:
            if args.status == "Applied" and not args.confirm:
                out = {"ok": False, "error": "Refusing to mark tracker status='Applied' without explicit --confirm flag."}
            else:
                upd = ta.update_status(args.update, args.status)
                res = ta.run(export=not args.no_export).to_dict()
                out = {"update": upd, **res}
        else:
            out = ta.run(export=not args.no_export).to_dict()
    elif args.cmd == "interview-prep":
        out = InterviewPrepAgent().run(app_code=args.app_code, use_llm=args.llm).to_dict()
    elif args.cmd == "orchestrate":
        out = PipelineOrchestrator().run_pipeline(
            top_n=args.top,
            max_companies=args.max_companies,
            verify_urls=args.verify,
            use_llm=args.llm,
            generate_cover_letters=args.cover_letters,
        )
    elif args.cmd == "daily":
        out = run_daily(max_companies=args.max_companies, top_n=args.top, mode=args.mode)
    elif args.cmd == "scheduler":
        out = scheduler_action(args.action)
    elif args.cmd == "doctor":
        out = run_doctor()
        if not args.json:
            if sys.stdout is not None:
                print(format_doctor_text(out))
            return 0 if out.get("ok", True) else 1
    else:
        out = {"ok": False}

    if sys.stdout is not None:
        print(json.dumps(out, indent=2, default=str))
    return 0 if out.get("ok", True) else 1


if __name__ == "__main__":
    sys.exit(main())
