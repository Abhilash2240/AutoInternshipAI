"""System health & readiness diagnostics (`python -m autointernship doctor`)."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from sqlalchemy import select

from autointernship.config import Settings, load_filters, load_master_facts, load_profile, load_sources
from autointernship.db import Database
from autointernship.latex_renderer import compile_latex_to_pdf, get_pdflatex_version, resolve_pdflatex
from autointernship.models import DiscoveryRun, JobPosting, OutreachContact, SuppressionEntry

TASK_NAME = "AutoInternshipAI_Daily_7PM_IST"


def _find_todos(obj: Any, prefix: str = "") -> list[str]:
    todos: list[str] = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            path = f"{prefix}.{k}" if prefix else str(k)
            todos.extend(_find_todos(v, path))
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            todos.extend(_find_todos(v, f"{prefix}[{i}]"))
    elif isinstance(obj, str) and obj.strip().upper() == "TODO":
        todos.append(prefix)
    elif obj is None and prefix:
        todos.append(f"{prefix} (null)")
    return todos


def _query_scheduler(task_name: str = TASK_NAME) -> dict[str, Any]:
    if os.name != "nt":
        return {"status": "WARN", "detail": "Not on Windows; Windows Task Scheduler check skipped."}
    ps = (
        f"$t = Get-ScheduledTask -TaskName '{task_name}' -ErrorAction SilentlyContinue; "
        f"if (-not $t) {{ @{{found=$false}} | ConvertTo-Json; exit }}; "
        f"$i = Get-ScheduledTaskInfo -TaskName '{task_name}'; "
        f"@{{found=$true; state=$t.State.ToString(); nextRun=$i.NextRunTime.ToString('o'); "
        f"lastRun=$i.LastRunTime.ToString('o'); lastResult=$i.LastTaskResult}} | ConvertTo-Json"
    )
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, text=True, timeout=10)
        if r.returncode != 0 or not r.stdout.strip():
            return {"status": "WARN", "detail": f"Unable to inspect scheduler task: {r.stderr.strip() or 'no output'}"}
        info = json.loads(r.stdout.strip())
        if not info.get("found"):
            return {"status": "WARN", "detail": f"Scheduled task '{task_name}' not found."}
        state = info.get("state", "Unknown")
        last_res = info.get("lastResult")
        st = "PASS" if state in ("Ready", "Running") and last_res in (0, None, 267009) else "WARN"
        return {
            "status": st,
            "state": state,
            "next_run": info.get("nextRun"),
            "last_run": info.get("lastRun"),
            "last_task_result": last_res,
            "detail": f"Task={task_name}, State={state}, NextRun={info.get('nextRun')}, LastResult={last_res}",
        }
    except Exception as exc:
        return {"status": "WARN", "detail": f"Scheduler check error: {exc}"}


def run_doctor(settings: Settings | None = None, db: Database | None = None, check_scheduler: bool = True) -> dict[str, Any]:
    """Run readiness checks without printing or exposing any API keys."""
    s = settings or Settings()
    database = db or Database(settings=s)
    database.init_db()
    checks: list[dict[str, Any]] = []

    # 1. API keys (never include key contents or prefixes)
    groq_ok = bool(s.groq_api_key.strip())
    gemini_ok = bool(s.gemini_api_key.strip())
    or_ok = bool(s.openrouter_api_key.strip())
    if groq_ok and gemini_ok:
        api_status = "PASS"
    elif groq_ok or gemini_ok or or_ok:
        api_status = "WARN"
    else:
        api_status = "FAIL"
    checks.append(
        {
            "check": "llm_api_keys",
            "status": api_status,
            "groq_configured": groq_ok,
            "groq_model": s.groq_model,
            "gemini_configured": gemini_ok,
            "gemini_model": s.gemini_model,
            "openrouter_configured": or_ok,
            "detail": f"groq={'configured' if groq_ok else 'missing'}, gemini={'configured' if gemini_ok else 'missing'}, openrouter={'configured' if or_ok else 'blank'}",
        }
    )

    # 2. Scheduler status
    sched = _query_scheduler() if check_scheduler else {"status": "WARN", "detail": "Scheduler check skipped"}
    checks.append({"check": "scheduler", **sched})

    # 3. Profile & Master Facts & TODO fields
    try:
        profile = load_profile(s)
        facts = load_master_facts(s)
        _ = load_filters(s)
        todos = _find_todos(profile)
        raw_sot = str(facts.get("source_of_truth", "")).strip()
        master_pdf = Path(raw_sot) if raw_sot else (s.profile_dir / "master_resume_facts.json")
        if not master_pdf.is_absolute():
            master_pdf = s.project_root / master_pdf
        pdf_ok = master_pdf.exists()
        prof_status = "PASS" if (pdf_ok and not todos) else ("WARN" if pdf_ok else "FAIL")
        checks.append(
            {
                "check": "profile_and_todos",
                "status": prof_status,
                "master_resume_exists": pdf_ok,
                "todo_fields": todos,
                "detail": f"Master PDF exists={pdf_ok}; TODO fields ({len(todos)}): {', '.join(todos) if todos else 'none'}",
            }
        )
    except Exception as exc:
        checks.append({"check": "profile_and_todos", "status": "FAIL", "detail": str(exc)})

    # 4. Sources configuration & DB jobs count
    try:
        sources = load_sources(s)
        companies = sources.get("companies", [])
        plat_counts: dict[str, int] = {}
        for c in companies:
            p = c.get("platform", "unknown")
            plat_counts[p] = plat_counts.get(p, 0) + 1
        src_status = "PASS" if len(companies) >= 150 else "WARN"
        checks.append(
            {
                "check": "sources_config",
                "status": src_status,
                "company_count": len(companies),
                "platforms": plat_counts,
                "manual_portals": len(sources.get("manual_sources", [])),
                "detail": f"{len(companies)} configured companies ({plat_counts}), {len(sources.get('manual_sources', []))} manual portals",
            }
        )
    except Exception as exc:
        checks.append({"check": "sources_config", "status": "FAIL", "detail": str(exc)})

    # 5. Last successful run, source health, and last failure
    try:
        with database.session() as sess:
            total_jobs = len(sess.execute(select(JobPosting.id)).scalars().all())
            last_ok = (
                sess.execute(select(DiscoveryRun).where(DiscoveryRun.status == "success").order_by(DiscoveryRun.id.desc()))
                .scalars()
                .first()
            )
            last_fail = (
                sess.execute(select(DiscoveryRun).where(DiscoveryRun.status == "failed").order_by(DiscoveryRun.id.desc()))
                .scalars()
                .first()
            )

        if last_ok:
            stats = last_ok.stats or {}
            checks.append(
                {
                    "check": "last_successful_run",
                    "status": "PASS",
                    "finished_at": str(last_ok.finished_at),
                    "stats": stats,
                    "db_jobs": total_jobs,
                    "detail": f"Last success at {last_ok.finished_at}; DB postings={total_jobs}; sources_ok={stats.get('sources_ok', 'n/a')}, sources_error={stats.get('sources_error', 'n/a')}",
                }
            )
        else:
            checks.append({"check": "last_successful_run", "status": "WARN", "db_jobs": total_jobs, "detail": "No completed DiscoveryRun in DB yet."})

        failed_files = sorted(s.reports_dir.glob("FAILED_*.txt"))
        if last_fail or failed_files:
            checks.append(
                {
                    "check": "last_failure",
                    "status": "WARN",
                    "db_last_failure": str(last_fail.finished_at) if last_fail else None,
                    "error_message": last_fail.error_message if last_fail else None,
                    "failed_files": [str(p) for p in failed_files[-3:]],
                    "detail": f"Last failure={last_fail.error_message if last_fail else 'none'}; FAILED files={len(failed_files)}",
                }
            )
        else:
            checks.append({"check": "last_failure", "status": "PASS", "detail": "No failures recorded in DB or reports/."})
    except Exception as exc:
        checks.append({"check": "database_runs", "status": "FAIL", "detail": str(exc)})

    # 6. LaTeX engine (pdflatex test compile)
    try:
        exe = resolve_pdflatex(s)
        ver = get_pdflatex_version(exe)
        with tempfile.TemporaryDirectory(prefix="autointernship_doc_tex_") as tmp_dir:
            test_pdf = Path(tmp_dir) / "smoke.pdf"
            compile_latex_to_pdf(
                r"\documentclass[a4paper,10pt]{article}\begin{document}AutoInternshipAI OK\end{document}",
                test_pdf,
                pdflatex_exe=exe,
                timeout_seconds=30,
            )
            ok_pdf = test_pdf.is_file() and test_pdf.stat().st_size > 500
        checks.append(
            {
                "check": "latex_engine",
                "status": "PASS" if ok_pdf else "FAIL",
                "pdflatex_path": exe,
                "version": ver,
                "detail": f"pdflatex={exe} ({ver}); test compile OK",
            }
        )
    except Exception as exc:
        checks.append({"check": "latex_engine", "status": "FAIL", "detail": str(exc)})

    # 7. Outreach readiness & honest deliverability guidance (never sends automatically)
    try:
        with database.session() as sess:
            c_cnt = len(sess.execute(select(OutreachContact.id)).scalars().all())
            s_cnt = len(sess.execute(select(SuppressionEntry.id)).scalars().all())
        tok_ok = (s.profile_dir / "gmail_token.json").is_file()
        checks.append(
            {
                "check": "outreach_readiness",
                "status": "PASS" if tok_ok else "WARN",
                "contacts_count": c_cnt,
                "suppression_count": s_cnt,
                "gmail_oauth_compose": tok_ok,
                "deliverability_note": (
                    "No tool can guarantee inbox placement; keep volume low (3-5/day week 1), "
                    "personal, plain-text, relevant, and test one draft to a second account of yours."
                ),
                "detail": (
                    f"contacts={c_cnt}, suppressed={s_cnt}, gmail_compose_oauth={'ready' if tok_ok else 'not configured (.eml/mailto fallback active)'}. "
                    "Note: inbox placement is never guaranteed; send low-volume personal plain-text notes and test one draft to your second account."
                ),
            }
        )
    except Exception as exc:
        checks.append({"check": "outreach_readiness", "status": "WARN", "detail": str(exc)})

    has_fail = any(c["status"] == "FAIL" for c in checks)
    has_warn = any(c["status"] == "WARN" for c in checks)
    overall = "FAIL" if has_fail else ("WARN" if has_warn else "PASS")
    return {"ok": not has_fail, "overall_status": overall, "checks": checks}


def format_doctor_text(report: dict[str, Any]) -> str:
    lines = [f"AutoInternshipAI Doctor — Overall: {report['overall_status']}", "=" * 54]
    todos: list[str] = []
    for c in report["checks"]:
        lines.append(f"[{c['status']}] {c['check']}: {c['detail']}")
        if c["check"] == "profile_and_todos" and c.get("todo_fields"):
            todos = c["todo_fields"]
    if todos:
        lines.append("")
        lines.append("Profile TODO checklist (fill these exact JSON keys in profile/profile.json):")
        for key in todos:
            lines.append(f"  - [ ] {key}")
    return "\n".join(lines)
