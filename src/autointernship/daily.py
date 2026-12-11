"""Standalone daily runner (python -m autointernship.daily) — runs without Antigravity open."""

from __future__ import annotations

import datetime as dt
import html
import os
import subprocess
import sys
import tempfile
import time
import traceback
from pathlib import Path
from typing import Any

from sqlalchemy import select

from autointernship.agents.outreach import build_find_people_links, college_network_checklist
from autointernship.agents.tracker import format_plain_apply_url
from autointernship.config import Settings, load_profile
from autointernship.db import Database
from autointernship.models import DiscoveryRun, JobEvaluation, JobPosting
from autointernship.orchestrator import PipelineOrchestrator
from autointernship.utils.logging_setup import setup_logging
from autointernship.utils.naming import ist_today_str


class RunLock:
    """OS-backed lock file preventing overlapping daily runs."""

    def __init__(self, lock_path: Path) -> None:
        self.lock_path = lock_path
        self._fd: int | None = None

    def acquire(self) -> bool:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        self._fd = os.open(str(self.lock_path), os.O_RDWR | os.O_CREAT, 0o666)
        try:
            if os.name == "nt":
                import msvcrt
                os.lseek(self._fd, 0, os.SEEK_SET)
                msvcrt.locking(self._fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self._fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            os.write(self._fd, f"pid={os.getpid()} started={dt.datetime.now().isoformat()}\n".encode("utf-8"))
            return True
        except OSError:
            os.close(self._fd)
            self._fd = None
            return False

    def release(self) -> None:
        if self._fd is None:
            return
        try:
            if os.name == "nt":
                import msvcrt
                os.lseek(self._fd, 0, os.SEEK_SET)
                msvcrt.locking(self._fd, msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
        os.close(self._fd)
        self._fd = None


def _format_job_md(m: dict[str, Any], is_verify_only: bool = False) -> list[str]:
    why = "; ".join(m.get("reasons", [])[:3])
    batch_tag = f"{m.get('batch_evidence', 'not stated')}" + (" [VERIFY MANUALLY]" if m.get("verify_batch_manually") else "")
    bd = m.get("score_breakdown") or {}
    bd_str = ", ".join(f"{k}={v}" for k, v in bd.items()) if bd else ""
    new_badge = "NEW" if m.get("is_new_today", True) else f"Already reported ({m.get('first_reported_date', '')})"
    plain_url = format_plain_apply_url(m.get("apply_url", ""))
    lines = [
        f"### {m['company']} — {m['title']} (Score: {m['match_score']}/100 | {m.get('recommendation', '')} | {new_badge})",
        f"- **Location:** {m['location']} | **Work Mode:** `{m.get('work_mode', 'unknown')}` | **Compensation:** {m['compensation']} | **Experience:** {m.get('experience_required', 'not stated')}",
        f"- **Internship Dates:** {m.get('internship_dates', 'not stated')} | **Deadline:** {m.get('deadline', 'not stated')}",
        f"- **Batch Evidence:** {batch_tag}",
        f"- **Score Breakdown:** {bd_str}",
        f"- **Link:** [Apply]({m['apply_url']}) | **Apply URL:** `{plain_url}`",
        f"- **Why it matches:** {why}",
    ]
    if not is_verify_only:
        cov_after = m.get("coverage_after") or {}
        cov_before = m.get("coverage_before") or {}
        cov_line = ""
        if cov_after:
            wf = " [WEAK FIT <60%]" if cov_after.get("weak_fit") else ""
            cov_line = (
                f"- **ATS Coverage{wf}:** before `{cov_before.get('coverage_percent', '-')}%` -> after `{cov_after.get('coverage_percent', '-')}%` | "
                f"**Strong matched:** {', '.join(cov_after.get('matched_strong', [])) or 'none'} | "
                f"**Self-assessed matched:** {', '.join(cov_after.get('matched_self_assessed', [])) or 'none'} | "
                f"**Missing:** {', '.join(cov_after.get('missing', [])) or 'none'}"
            )
        lines.extend(
            [
                f"- **App Code:** `{m.get('app_code', '')}` | **Status:** `{m.get('status', '')}`",
                f"- **Recommended Resume:** `{m.get('recommended_track', '')}` (`{m.get('resume_pdf', '')}`)",
                *([cov_line] if cov_line else []),
                f"- **Cover Letter:** `{m.get('cover_letter_pdf', '')}`",
            ]
        )
    lines.append("")
    return lines


def render_daily_reports(report_date: str, result: dict[str, Any], db: Database, reports_dir: Path) -> tuple[Path, Path]:
    reports_dir.mkdir(parents=True, exist_ok=True)
    md_path = reports_dir / f"daily_report_{report_date}.md"
    html_path = reports_dir / f"daily_report_{report_date}.html"

    disc = result.get("discovery", {}).get("data", {})
    ev = result.get("evaluation", {}).get("data", {})
    matches = result.get("top_matches", [])
    verify_matches = result.get("verify_manually_matches", [])
    min_apply = result.get("min_apply_score", 60.0)
    source_health = result.get("source_health") or disc.get("source_health", [])
    manual_sources = result.get("manual_sources", [])

    new_apply = [m for m in matches if m.get("is_new_today", True)]
    prev_apply = [m for m in matches if not m.get("is_new_today", True)]

    with db.session() as sess:
        total_jobs = sess.execute(select(JobPosting)).scalars().all()
        eligible_jobs = sess.execute(select(JobEvaluation).where(JobEvaluation.eligible.is_(True))).scalars().all()

    md_lines = [
        f"# AutoInternshipAI Daily Report — {report_date}",
        "",
        "## Summary",
        f"- **New verified opportunities discovered:** {disc.get('inserted', 0)} (raw scanned: {disc.get('raw_count', 0)}, duplicates skipped: {disc.get('deduped', 0)})",
        f"- **Evaluated this run:** {ev.get('evaluated', 0)} (APPLY: {ev.get('apply', 0)}, VERIFY_MANUALLY: {ev.get('verify_manually', 0)}, MAYBE: {ev.get('maybe', 0)}, REJECT: {ev.get('rejected', 0)})",
        f"- **Apply Now qualification bar:** Score >= {min_apply}, role-family allowlisted, batch confirmed (`never_pad=True`)",
        f"- **New today (Apply Now):** {len(new_apply)} | **Already reported:** {len(prev_apply)} | **Verify Manually:** {len(verify_matches)}",
        f"- **Total active DB postings:** {len(total_jobs)} | **India-eligible total:** {len(eligible_jobs)}",
        f"- **Tracker Excel:** `{result.get('tracker_xlsx', '')}`",
        "- **Safety:** Automated daily run NEVER opens application forms or submits applications.",
        "",
        f"## Apply Now — New Today (Score >= {min_apply})",
    ]
    if not new_apply:
        md_lines.append(f"- No new jobs met all Apply Now criteria (>= {min_apply}, role-family match, batch confirmed) today.")
    for m in new_apply:
        md_lines.extend(_format_job_md(m, is_verify_only=False))

    md_lines.extend(["", "## Apply Now — Previously Reported (Still Open)"])
    if not prev_apply:
        md_lines.append("- None.")
    for m in prev_apply:
        md_lines.extend(_format_job_md(m, is_verify_only=False))

    md_lines.extend(["", "## Verify Manually (Batch / Graduation Year Unconfirmed)"])
    if not verify_matches:
        md_lines.append("- No VERIFY_MANUALLY roles today.")
    for m in verify_matches:
        md_lines.extend(_format_job_md(m, is_verify_only=True))

    md_lines.extend(["", "## Source Health"])
    if not source_health:
        md_lines.append("- Source health telemetry not recorded for this run.")
    else:
        ok_cnt = sum(1 for s in source_health if s.get("status") == "ok")
        empty_cnt = sum(1 for s in source_health if s.get("status") == "empty")
        err_cnt = sum(1 for s in source_health if s.get("status") == "error")
        md_lines.extend(
            [
                f"- **Sources checked:** {len(source_health)} | **Active (>0 jobs):** {ok_cnt} | **Empty:** {empty_cnt} | **Errors:** {err_cnt}",
                "",
                "| Source | Platform | Jobs Fetched | Status | Error |",
                "|---|---|---:|---|---|",
            ]
        )
        for s in source_health[:60]:
            err_cell = (s.get("error") or "-").replace("|", "/")
            md_lines.append(f"| {s.get('source')} | {s.get('platform')} | {s.get('fetched', 0)} | {s.get('status')} | {err_cell} |")
        if len(source_health) > 60:
            md_lines.append(f"- *(Showing top 60 of {len(source_health)} checked sources sorted by jobs fetched; errors also shown in logs.)*")
        errored = [s for s in source_health[60:] if s.get("status") == "error"]
        for s in errored:
            md_lines.append(f"- **Error ({s.get('source')}):** {s.get('error')}")

    md_lines.extend(["", "## Portal Search Links (Robots.txt & Terms Respected — Never Scraped)"])
    for src in manual_sources:
        links = " | ".join(f"[Search Link {i+1}]({u})" for i, u in enumerate(src.get("search_links", [])))
        md_lines.append(f"- **{src.get('name')}** (`{src.get('robots_status', src.get('reason', ''))}`): {links}")

    md_lines.extend(["", "## Find People & College Network Checklist (Manual Search Links Only — Never Scraped)"])
    seen_cos: list[str] = []
    for m in matches:
        co = str(m.get("company", "")).strip()
        if co and co.lower() not in {x.lower() for x in seen_cos}:
            seen_cos.append(co)
    if not seen_cos:
        md_lines.append("- No Apply Now companies to list today.")
    find_people_html_parts: list[str] = []
    prof = load_profile(Settings())
    edu0 = (prof.get("education") or [{}])[0] if isinstance(prof.get("education"), list) else {}
    university = (edu0.get("institution") if isinstance(edu0, dict) else None) or "Your University"

    for co in seen_cos:
        fp = build_find_people_links(co, university=university)
        cn = college_network_checklist(co, university=university)
        md_lines.extend(
            [
                f"### {co}",
                f"- **LinkedIn (Open Yourself):** [{university} Alumni]({fp['linkedin_alumni']}) | [University Recruiting]({fp['linkedin_recruiting']}) | [Engineering Manager]({fp['linkedin_eng_mgr']})",
                f"- **Google Queries:** [Employee Referral Program]({fp['google_referral']}) | [Campus Hiring India 2027]({fp['google_campus_2027']})",
                f"- **College Network:** Ask {university} Placement Cell/TPO, seniors, and CSE department groups.",
                f"- **Copy-Paste Group Message:** `{cn['copy_paste_message']}`",
                "",
            ]
        )
        find_people_html_parts.append(
            f"<li><b>{html.escape(co)}</b>: "
            f"<a href=\"{html.escape(fp['linkedin_alumni'])}\">{html.escape(university)} Alumni</a> | "
            f"<a href=\"{html.escape(fp['linkedin_recruiting'])}\">University Recruiting</a> | "
            f"<a href=\"{html.escape(fp['linkedin_eng_mgr'])}\">Eng Manager</a> | "
            f"<a href=\"{html.escape(fp['google_referral'])}\">Google Referral</a> | "
            f"<a href=\"{html.escape(fp['google_campus_2027'])}\">Campus 2027</a>"
            f"<br><small>College network copy-paste: <code>{html.escape(cn['copy_paste_message'])}</code></small></li>"
        )

    if result.get("agentic"):
        ag = result["agentic"]
        md_lines.extend(
            [
                "",
                "## What the Agents Decided and Why",
                f"- **Execution Mode:** `{ag.get('mode', 'agentic')}` | **Degraded to classic:** `{ag.get('degraded_to_classic', False)}` | **LLM calls:** {ag.get('calls_used', 0)} (cache hits: {ag.get('cache_hits', 0)}) | **Est. tokens:** {ag.get('tokens_used', 0)}",
                f"- **Agent Trace Log:** `{ag.get('trace_path', '')}`",
            ]
        )
        for dr in ag.get("degraded_reasons", [])[:5]:
            md_lines.append(f"- **Fallback / Degradation Note:** {dr}")
        for d in ag.get("agent_decisions_summary", []):
            md_lines.append(
                f"- **{d['company']} — {d['title']}**: fit={d['fit_score']}, track=`{d['track']}`, ATS={d.get('ats_coverage', '-')}% ({d['mode_used']}) — {'; '.join(d.get('reasons', [])[:2]) or 'verified fit'}"
            )
        lr_items = ag.get("likely_reject_items", [])
        if lr_items:
            md_lines.extend(["", "## Probably Not For You (Agentic Fit Judge)"])
            for lr in lr_items:
                md_lines.append(
                    f"- **{lr['company']} — {lr['title']}** (job `{lr['job_id']}`, fit={lr['fit_score']}): "
                    f"Quote: `{lr['likely_reject_quote']}` | URL: `{lr.get('apply_url', '')}`"
                )
        gates = ag.get("human_gates", [])
        if gates:
            md_lines.extend(["", "## Decisions Needed From You (Human Gates)"])
            for g in gates:
                md_lines.append(f"- {g}")

    md_text = "\n".join(md_lines) + "\n"
    md_path.write_text(md_text, encoding="utf-8")

    # Clean standalone HTML report
    def _build_rows(items: list[dict[str, Any]], include_app: bool = True) -> str:
        out = ""
        for m in items:
            tag = "NEW" if m.get("is_new_today", True) else f"Prev ({m.get('first_reported_date', '')})"
            plain_url = format_plain_apply_url(str(m.get("apply_url", "")))
            cov_badge = ""
            if m.get("ats_keyword_coverage") is not None:
                cov_badge = f"<br><small>ATS cov: {m['ats_keyword_coverage']}%{' (WEAK FIT)' if m.get('weak_fit') else ''}</small>"
            out += (
                "<tr>"
                f"<td>{html.escape(tag)}</td>"
                f"<td><b>{html.escape(str(m['company']))}</b></td>"
                f"<td>{html.escape(str(m['title']))}{cov_badge}</td>"
                f"<td>{html.escape(str(m['location']))} ({html.escape(str(m.get('work_mode', 'unknown')))})</td>"
                f"<td>{html.escape(str(m['compensation']))}</td>"
                f"<td>{html.escape(str(m.get('internship_dates', 'not stated')))}</td>"
                f"<td>{m['match_score']}</td>"
                f"<td>{html.escape(str(m.get('batch_evidence', 'not stated')))}</td>"
                f"<td><a href=\"{html.escape(str(m['apply_url']))}\">Apply</a></td>"
                f"<td><code>{html.escape(plain_url)}</code></td>"
                f"<td>{html.escape(str(m.get('status', m.get('recommendation', ''))))}</td>"
                "</tr>"
            )
        return out or "<tr><td colspan='11'>None.</td></tr>"

    rows_html = _build_rows(new_apply + prev_apply, include_app=True)
    verify_rows_html = _build_rows(verify_matches, include_app=False)
    sh_rows_html = "".join(
        f"<tr><td>{html.escape(str(s.get('source')))}</td><td>{html.escape(str(s.get('platform')))}</td>"
        f"<td>{s.get('fetched', 0)}</td><td>{html.escape(str(s.get('status')))}</td><td>{html.escape(str(s.get('error') or '-'))}</td></tr>"
        for s in source_health[:40]
    ) or "<tr><td colspan='5'>No sources recorded.</td></tr>"

    agentic_html = ""
    if result.get("agentic"):
        ag = result["agentic"]
        dec_lis = "".join(
            f"<li><b>{html.escape(str(d['company']))} — {html.escape(str(d['title']))}</b>: "
            f"fit={d['fit_score']}, track=<code>{html.escape(str(d['track']))}</code>, "
            f"ATS={d.get('ats_coverage', '-')}% ({html.escape(str(d['mode_used']))})</li>"
            for d in ag.get("agent_decisions_summary", [])
        ) or "<li>No agentic items prepared.</li>"
        gate_lis = "".join(f"<li>{html.escape(str(g))}</li>" for g in ag.get("human_gates", [])) or "<li>None.</li>"
        lr_lis = "".join(
            f"<li><b>{html.escape(str(lr['company']))} — {html.escape(str(lr['title']))}</b> (job {lr['job_id']}, fit={lr['fit_score']}): "
            f"<code>{html.escape(str(lr['likely_reject_quote']))}</code></li>"
            for lr in ag.get("likely_reject_items", [])
        )
        lr_html = f"<h2>Probably Not For You (Agentic Fit Judge)</h2><ul>{lr_lis}</ul>" if lr_lis else ""
        agentic_html = (
            f"<h2>What the Agents Decided and Why</h2>"
            f"<p>Mode: <code>{html.escape(str(ag.get('mode', 'agentic')))}</code> | "
            f"Degraded: <code>{ag.get('degraded_to_classic', False)}</code> | "
            f"Calls: {ag.get('calls_used', 0)} (cache hits: {ag.get('cache_hits', 0)})</p>"
            f"<ul>{dec_lis}</ul>"
            f"{lr_html}"
            f"<h2>Decisions Needed From You (Human Gates)</h2><ul>{gate_lis}</ul>"
        )

    html_doc = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>AutoInternshipAI Daily Report — {report_date}</title>
<style>
body {{ font-family: system-ui, -apple-system, sans-serif; margin: 28px; color: #1a202c; background: #f8fafc; }}
h1, h2 {{ color: #0f172a; margin-top: 24px; }}
.cards {{ display: flex; gap: 14px; margin: 16px 0; flex-wrap: wrap; }}
.card {{ background: #fff; border: 1px solid #e2e8f0; border-radius: 8px; padding: 12px 16px; min-width: 150px; }}
table {{ border-collapse: collapse; width: 100%; background: #fff; border: 1px solid #e2e8f0; margin-bottom: 18px; }}
th, td {{ border: 1px solid #e2e8f0; padding: 8px 10px; text-align: left; font-size: 13px; vertical-align: top; }}
th {{ background: #17213a; color: #fff; }}
</style>
</head>
<body>
<h1>AutoInternshipAI Daily Report — {report_date}</h1>
<div class="cards">
  <div class="card"><b>New Discovered</b><br>{disc.get('inserted', 0)}</div>
  <div class="card"><b>New Apply Now</b><br>{len(new_apply)}</div>
  <div class="card"><b>Prev Apply Now</b><br>{len(prev_apply)}</div>
  <div class="card"><b>Verify Manually</b><br>{len(verify_matches)}</div>
  <div class="card"><b>Rejected</b><br>{ev.get('rejected', 0)}</div>
</div>
<p><i>Safety mode: daily automation pre-generates resumes and cover letters only; it never opens forms or submits applications.</i></p>
<h2>Apply Now (Score >= {min_apply}, Batch Confirmed)</h2>
<table>
<thead><tr><th>Freshness</th><th>Company</th><th>Role</th><th>Location & Mode</th><th>Pay</th><th>Dates</th><th>Score</th><th>Batch Evidence</th><th>Link</th><th>Apply URL</th><th>Status</th></tr></thead>
<tbody>{rows_html}</tbody>
</table>
<h2>Verify Manually (Batch Unconfirmed)</h2>
<table>
<thead><tr><th>Freshness</th><th>Company</th><th>Role</th><th>Location & Mode</th><th>Pay</th><th>Dates</th><th>Score</th><th>Batch Evidence</th><th>Link</th><th>Apply URL</th><th>Rec</th></tr></thead>
<tbody>{verify_rows_html}</tbody>
</table>
<h2>Source Health (Top 40 by Volume)</h2>
<table>
<thead><tr><th>Source</th><th>Platform</th><th>Fetched</th><th>Status</th><th>Error</th></tr></thead>
<tbody>{sh_rows_html}</tbody>
</table>
<h2>Find People &amp; College Network (Manual Links Only)</h2>
<ul>{''.join(find_people_html_parts) or '<li>No Apply Now companies today.</li>'}</ul>
{agentic_html}
</body>
</html>
"""
    html_path.write_text(html_doc, encoding="utf-8")
    return md_path, html_path


def _notify_desktop_failure(title: str, message: str) -> None:
    """Show a non-blocking Windows balloon tip when pythonw.exe fails with no console window."""
    if os.name != "nt":
        return
    try:
        safe_title = title.replace("'", " ")
        safe_msg = message[:220].replace("'", " ").replace("\n", " ")
        ps = (
            "Add-Type -AssemblyName System.Windows.Forms; "
            "$n = New-Object System.Windows.Forms.NotifyIcon; "
            "$n.Icon = [System.Drawing.SystemIcons]::Error; "
            "$n.Visible = $true; "
            f"$n.ShowBalloonTip(8000, '{safe_title}', '{safe_msg}', [System.Windows.Forms.ToolTipIcon]::Error); "
            "Start-Sleep -Seconds 2; $n.Dispose()"
        )
        subprocess.Popen(["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps])
    except Exception:
        pass


def run_daily(
    settings: Settings | None = None,
    max_companies: int | None = None,
    top_n: int = 10,
    verify_urls: bool = False,
    max_retries: int = 3,
    backoff_base: float = 2.0,
    notify_on_failure: bool = True,
    mode: str = "classic",
    llm: Any | None = None,
) -> dict[str, Any]:
    s = settings or Settings()
    logger = setup_logging(s.logs_dir, name="autointernship.daily")
    today = ist_today_str()
    day_output_dir = s.output_dir / today
    lock = RunLock(Path(tempfile.gettempdir()) / "autointernship_daily.lock")
    if not lock.acquire():
        msg = "Another daily run is already active (lock held); skipping overlapping run."
        logger.warning(msg)
        return {"ok": False, "skipped_locked": True, "message": msg}

    db = Database(settings=s)
    db.init_db()
    run_id = None
    with db.session() as sess:
        run_rec = DiscoveryRun(run_type=f"daily:{mode}", status="running")
        sess.add(run_rec)
        sess.flush()
        run_id = run_rec.id

    last_exc: Exception | None = None
    last_tb: str = ""
    try:
        for attempt in range(max_retries):
            try:
                orch = PipelineOrchestrator(db=db, settings=s)
                # Daily run NEVER opens forms or submits anything
                result = orch.run_pipeline(
                    top_n=top_n,
                    max_companies=max_companies,
                    verify_urls=verify_urls,
                    use_llm=False,
                    open_forms=False,
                )
                if mode == "agentic":
                    from autointernship.agentic.graph import AgenticPipelineRunner

                    ag_out = AgenticPipelineRunner(settings=s, db=db, llm=llm).run(
                        top_n=top_n,
                        max_companies=0,
                        include_remote_apis=False,
                        include_careerpilot=False,
                        generate_cover_letters=False,
                    )
                    result["agentic"] = ag_out
                    result["mode"] = ag_out.get("mode", "agentic")
                else:
                    result["mode"] = "classic"
                md_path, html_path = render_daily_reports(today, result, db, day_output_dir)
                result["report_md"] = str(md_path)
                result["report_html"] = str(html_path)
                sh = result.get("source_health", [])
                with db.session() as sess:
                    rec = sess.get(DiscoveryRun, run_id)
                    if rec:
                        rec.status = "success"
                        rec.finished_at = dt.datetime.now(dt.timezone.utc)
                        rec.stats = {
                            "inserted": result["discovery"]["data"].get("inserted", 0),
                            "top_matches": len(result["top_matches"]),
                            "verify_manually": len(result.get("verify_manually_matches", [])),
                            "sources_checked": len(sh),
                            "sources_ok": sum(1 for x in sh if x.get("status") == "ok"),
                            "sources_error": sum(1 for x in sh if x.get("status") == "error"),
                            "report_md": str(md_path),
                        }
                logger.info("Daily run succeeded: %s", md_path)
                return {"ok": True, **result}
            except Exception as exc:
                last_exc = exc
                last_tb = traceback.format_exc()
                logger.exception("Daily run attempt %d/%d failed: %s", attempt + 1, max_retries, exc)
                if attempt + 1 < max_retries:
                    time.sleep(backoff_base * (2 ** attempt))

        # All retries exhausted: write FAILED_<date>.txt in reports/ AND Desktop + desktop notification
        err_text = f"Daily run failed on {today} after {max_retries} attempts:\n{last_exc}\n\n{last_tb}"
        fail_file = s.reports_dir / f"FAILED_{today}.txt"
        fail_file.parent.mkdir(parents=True, exist_ok=True)
        fail_file.write_text(err_text, encoding="utf-8")
        if notify_on_failure:
            desktop_fail = Path.home() / "Desktop" / f"AutoInternshipAI_FAILED_{today}.txt"
            try:
                desktop_fail.write_text(err_text, encoding="utf-8")
            except OSError:
                pass
            _notify_desktop_failure(
                f"AutoInternshipAI Failed ({today})",
                f"{last_exc}. See {fail_file}",
            )
        with db.session() as sess:
            rec = sess.get(DiscoveryRun, run_id)
            if rec:
                rec.status = "failed"
                rec.finished_at = dt.datetime.now(dt.timezone.utc)
                rec.error_message = str(last_exc)
        return {"ok": False, "error": str(last_exc), "failed_file": str(fail_file)}
    finally:
        lock.release()


def main(argv: list[str] | None = None) -> int:
    import argparse

    ap = argparse.ArgumentParser(prog="autointernship.daily")
    ap.add_argument("--mode", default="classic", choices=["classic", "agentic"])
    ap.add_argument("--top", type=int, default=10)
    ap.add_argument("--max-companies", type=int, default=None)
    args = ap.parse_args(argv)
    res = run_daily(mode=args.mode, top_n=args.top, max_companies=args.max_companies)
    if sys.stdout is not None:
        print(f"Daily run mode={res.get('mode', args.mode)} ok={res.get('ok')} report={res.get('report_md', res.get('failed_file', ''))}")
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
