"""Cleanup & migration helpers for `output/YYYY-MM-DD/` generated files."""

from __future__ import annotations

import datetime as dt
import json
import logging
import shutil
from pathlib import Path
from typing import Any

from sqlalchemy import select

from autointernship.config import Settings
from autointernship.db import Database
from autointernship.models import Application, CoverLetterArtifact, DiscoveryRun, InterviewPrep, JobPosting, ResumeArtifact
from autointernship.utils.logging_setup import setup_logging
from autointernship.utils.naming import IST_TZ, ist_today_str, resolve_job_paths

PROTECTED_STATUSES = {"Applied", "Assessment", "Interview", "Offer"}


def _dir_or_file_size(p: Path) -> int:
    if not p.exists():
        return 0
    if p.is_file():
        return p.stat().st_size
    return sum(f.stat().st_size for f in p.rglob("*") if f.is_file())


def _is_under_or_equal(path_str: str, targets: list[Path]) -> bool:
    if not path_str or path_str == "deleted":
        return False
    p = Path(path_str).resolve()
    for t in targets:
        tr = t.resolve()
        if p == tr or tr in p.parents:
            return True
    return False


def _job_id_for_folder(folder: Path, sess: Any) -> int | None:
    marker = folder / ".job_id"
    if marker.is_file():
        raw = marker.read_text(encoding="utf-8", errors="ignore").strip()
        if raw.isdigit():
            return int(raw)
    f_resolved = folder.resolve()
    for ra in sess.execute(select(ResumeArtifact).where(ResumeArtifact.job_id.is_not(None))).scalars().all():
        if ra.pdf_path and ra.pdf_path != "deleted":
            p = Path(ra.pdf_path).resolve()
            if p.parent == f_resolved or f_resolved in p.parents:
                return ra.job_id
    for ca in sess.execute(select(CoverLetterArtifact)).scalars().all():
        if ca.pdf_path and ca.pdf_path != "deleted":
            p = Path(ca.pdf_path).resolve()
            if p.parent == f_resolved or f_resolved in p.parents:
                return ca.job_id
    return None


def run_cleanup(
    settings: Settings | None = None,
    db: Database | None = None,
    date: str | None = None,
    older_than: int | None = None,
    all_generated: bool = False,
    confirm: bool = False,
    include_applied: bool = False,
) -> dict[str, Any]:
    """Dry-run by default. Deletes `output/YYYY-MM-DD/` safely while protecting Applied/Assessment/Interview/Offer."""
    s = settings or Settings()
    database = db or Database(settings=s)
    database.init_db()
    logger = setup_logging(s.logs_dir, name="autointernship.cleanup")

    if not any([date, older_than is not None, all_generated]):
        return {"ok": False, "error": "Specify one of --date YYYY-MM-DD, --older-than N, or --all-generated."}

    today_dt = dt.date.fromisoformat(ist_today_str())
    day_dirs: list[Path] = []
    if s.output_dir.exists():
        for d in sorted(s.output_dir.iterdir()):
            if not d.is_dir() or not (len(d.name) == 10 and d.name[4] == "-" and d.name[7] == "-"):
                continue
            if date and d.name == date:
                day_dirs.append(d)
            elif older_than is not None:
                try:
                    age_days = (today_dt - dt.date.fromisoformat(d.name)).days
                    if age_days > older_than:
                        day_dirs.append(d)
                except ValueError:
                    continue
            elif all_generated:
                day_dirs.append(d)

    delete_targets: list[Path] = []
    skipped_protected: list[dict[str, Any]] = []

    with database.session() as sess:
        apps = sess.execute(select(Application)).scalars().all()
        protected_by_job = {a.job_id: a for a in apps if a.status in PROTECTED_STATUSES}

        for day_dir in day_dirs:
            protected_in_day: list[Path] = []
            unprotected_children: list[Path] = []
            for child in sorted(day_dir.iterdir()):
                if child.is_dir():
                    jid = _job_id_for_folder(child, sess)
                    app = protected_by_job.get(jid) if jid is not None else None
                    if app is not None and not include_applied:
                        protected_in_day.append(child)
                        skipped_protected.append(
                            {"path": str(child), "job_id": jid, "app_code": app.app_code, "status": app.status}
                        )
                    else:
                        unprotected_children.append(child)
                else:
                    unprotected_children.append(child)

            if protected_in_day:
                delete_targets.extend(unprotected_children)
            else:
                delete_targets.append(day_dir)

        if all_generated:
            # Also include legacy generated dirs if still present (never resumes/tracks/ or profile/!)
            for legacy in [s.resumes_dir / "tailored", s.applications_dir]:
                if legacy.exists() and any(legacy.iterdir()):
                    for child in sorted(legacy.iterdir()):
                        jid = _job_id_for_folder(child, sess) if child.is_dir() else None
                        app = protected_by_job.get(jid) if jid is not None else None
                        if app is not None and not include_applied:
                            skipped_protected.append(
                                {"path": str(child), "job_id": jid, "app_code": app.app_code, "status": app.status}
                            )
                        else:
                            delete_targets.append(child)

    total_bytes = sum(_dir_or_file_size(p) for p in delete_targets)

    if not confirm:
        return {
            "ok": True,
            "dry_run": True,
            "deleted": False,
            "targets": [str(p) for p in delete_targets],
            "target_count": len(delete_targets),
            "total_bytes": total_bytes,
            "total_mb": round(total_bytes / (1024 * 1024), 3),
            "skipped_protected": skipped_protected,
            "tracks_preserved": str(s.resumes_dir / "tracks"),
            "message": "Dry run only — pass --confirm to delete.",
        }

    # Confirmed deletion: prefer send2trash (Recycle Bin), else permanent deletion
    try:
        from send2trash import send2trash
        use_trash = True
        method = "Recycle Bin (send2trash)"
    except ImportError:
        use_trash = False
        method = "permanent deletion (send2trash unavailable)"

    removed: list[str] = []
    for target in delete_targets:
        if not target.exists():
            continue
        if use_trash:
            send2trash(str(target))
        elif target.is_dir():
            shutil.rmtree(target)
        else:
            target.unlink()
        removed.append(str(target))
        logger.info("Cleanup removed (%s): %s", method, target)

    # Set orphaned DB path fields to "deleted"
    db_updated = 0
    if delete_targets:
        with database.session() as sess:
            for ra in sess.execute(select(ResumeArtifact)).scalars().all():
                changed = False
                if _is_under_or_equal(ra.pdf_path, delete_targets):
                    ra.pdf_path = "deleted"
                    changed = True
                if _is_under_or_equal(ra.tex_path, delete_targets):
                    ra.tex_path = "deleted"
                    changed = True
                if changed:
                    db_updated += 1
            for ca in sess.execute(select(CoverLetterArtifact)).scalars().all():
                changed = False
                if _is_under_or_equal(ca.pdf_path, delete_targets):
                    ca.pdf_path = "deleted"
                    changed = True
                if _is_under_or_equal(ca.text_path, delete_targets):
                    ca.text_path = "deleted"
                    changed = True
                if changed:
                    db_updated += 1
            for ip in sess.execute(select(InterviewPrep)).scalars().all():
                if _is_under_or_equal(ip.notes_path, delete_targets):
                    ip.notes_path = "deleted"
                    db_updated += 1

    return {
        "ok": True,
        "dry_run": False,
        "deleted": True,
        "deletion_method": method,
        "removed": removed,
        "removed_count": len(removed),
        "total_bytes": total_bytes,
        "total_mb": round(total_bytes / (1024 * 1024), 3),
        "db_records_marked_deleted": db_updated,
        "skipped_protected": skipped_protected,
        "tracks_preserved": str(s.resumes_dir / "tracks"),
    }


def format_cleanup_text(res: dict[str, Any]) -> str:
    if not res.get("ok"):
        return f"Cleanup error: {res.get('error')}"
    mode = "DRY RUN" if res.get("dry_run") else f"DELETED via {res.get('deletion_method')}"
    lines = [
        f"AutoInternshipAI Cleanup [{mode}]",
        f"Role-track resumes preserved at: {res.get('tracks_preserved')}",
    ]
    if res.get("skipped_protected"):
        lines.append(f"Skipped protected tracker jobs ({len(res['skipped_protected'])}):")
        for sk in res["skipped_protected"]:
            lines.append(f"  - SKIPPED [{sk['status']}] {sk['app_code']} -> {sk['path']}")
    items = res.get("targets") if res.get("dry_run") else res.get("removed", [])
    lines.append(f"Targets ({len(items)}, {res.get('total_bytes', 0)} bytes / {res.get('total_mb', 0)} MB):")
    for it in items:
        lines.append(f"  - {it}")
    if res.get("dry_run"):
        lines.append("Dry run only — pass --confirm to delete.")
    else:
        lines.append(f"DB records updated to 'deleted': {res.get('db_records_marked_deleted', 0)}")
    return "\n".join(lines)


def migrate_existing_generated_files(settings: Settings | None = None, db: Database | None = None) -> dict[str, Any]:
    """Move legacy per-job files (`resumes/tailored/`, `applications/job_*`, `reports/daily_report_*`) into `output/YYYY-MM-DD/` with undo log."""
    s = settings or Settings()
    database = db or Database(settings=s)
    database.init_db()
    undo_moves: list[dict[str, str]] = []
    db_updates = 0

    def _to_ist_date(d: dt.datetime | None) -> str:
        if d is None:
            return ist_today_str()
        if d.tzinfo is None:
            d = d.replace(tzinfo=dt.timezone.utc)
        return d.astimezone(IST_TZ).date().isoformat()

    def _move_if_exists(src: Path, dst: Path) -> bool:
        if not src.exists() or src.resolve() == dst.resolve():
            return False
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src), str(dst))
        undo_moves.append({"src": str(src), "dst": str(dst)})
        return True

    with database.session() as sess:
        jobs_by_id = {j.id: j for j in sess.execute(select(JobPosting)).scalars().all()}

        # 1. Migrate ResumeArtifact rows (ONLY job-tailored ones; NEVER resumes/tracks/)
        for ra in sess.execute(select(ResumeArtifact).where(ResumeArtifact.job_id.is_not(None))).scalars().all():
            job = jobs_by_id.get(ra.job_id)
            if not job:
                continue
            d_str = _to_ist_date(ra.created_at)
            paths = resolve_job_paths(s, job.company, job.title, job_id=job.id, date_str=d_str)
            paths["job_dir"].mkdir(parents=True, exist_ok=True)
            (paths["job_dir"] / ".job_id").write_text(str(job.id), encoding="utf-8")

            if ra.pdf_path and ra.pdf_path != "deleted":
                old_pdf = Path(ra.pdf_path)
                if old_pdf.exists() and old_pdf.resolve() != paths["resume_pdf"].resolve():
                    _move_if_exists(old_pdf, paths["resume_pdf"])
                if paths["resume_pdf"].exists():
                    ra.pdf_path = str(paths["resume_pdf"])
                    db_updates += 1
            if ra.tex_path and ra.tex_path != "deleted":
                old_tex = Path(ra.tex_path)
                if old_tex.exists() and old_tex.resolve() != paths["resume_tex"].resolve():
                    _move_if_exists(old_tex, paths["resume_tex"])
                if paths["resume_tex"].exists():
                    ra.tex_path = str(paths["resume_tex"])
            # Also move claims markdown from resumes/tailored if present
            if ra.version_name:
                old_claims = s.resumes_dir / "tailored" / f"{ra.version_name}_claims.md"
                if old_claims.exists():
                    _move_if_exists(old_claims, paths["resume_claims"])
            ra.version_name = f"{paths['file_stem']}_resume"

        # 2. Migrate CoverLetterArtifact rows
        for ca in sess.execute(select(CoverLetterArtifact)).scalars().all():
            job = jobs_by_id.get(ca.job_id)
            if not job:
                continue
            d_str = _to_ist_date(ca.created_at)
            paths = resolve_job_paths(s, job.company, job.title, job_id=job.id, date_str=d_str)
            paths["job_dir"].mkdir(parents=True, exist_ok=True)
            (paths["job_dir"] / ".job_id").write_text(str(job.id), encoding="utf-8")

            if ca.pdf_path and ca.pdf_path != "deleted":
                old_pdf = Path(ca.pdf_path)
                if old_pdf.exists() and old_pdf.resolve() != paths["cover_pdf"].resolve():
                    _move_if_exists(old_pdf, paths["cover_pdf"])
                if paths["cover_pdf"].exists():
                    ca.pdf_path = str(paths["cover_pdf"])
                    db_updates += 1
            if ca.text_path and ca.text_path != "deleted":
                old_txt = Path(ca.text_path)
                if old_txt.exists() and old_txt.resolve() != paths["cover_txt"].resolve():
                    _move_if_exists(old_txt, paths["cover_txt"])
                if paths["cover_txt"].exists():
                    ca.text_path = str(paths["cover_txt"])
                old_claims = old_txt.parent / "cover_letter_claims.md"
                if old_claims.exists():
                    _move_if_exists(old_claims, paths["cover_claims"])
            if ca.answers_json or ca.missing_info_questions:
                paths["answers_json"].write_text(
                    json.dumps({"answers": ca.answers_json, "missing_info_questions": ca.missing_info_questions}, indent=2, ensure_ascii=False) + "\n",
                    encoding="utf-8",
                )
            ca.version_name = f"{paths['file_stem']}_cover-letter"

        # 3. Migrate InterviewPrep rows
        apps_by_id = {a.id: a for a in sess.execute(select(Application)).scalars().all()}
        for ip in sess.execute(select(InterviewPrep)).scalars().all():
            app = apps_by_id.get(ip.application_id)
            job = jobs_by_id.get(app.job_id) if app else None
            if not job:
                continue
            d_str = _to_ist_date(ip.created_at)
            paths = resolve_job_paths(s, job.company, job.title, job_id=job.id, date_str=d_str)
            if ip.notes_path and ip.notes_path != "deleted":
                old_notes = Path(ip.notes_path)
                if old_notes.exists() and old_notes.resolve() != paths["interview_prep"].resolve():
                    _move_if_exists(old_notes, paths["interview_prep"])
                if paths["interview_prep"].exists():
                    ip.notes_path = str(paths["interview_prep"])
                    db_updates += 1

        # 4. Sweep any remaining legacy folders under applications/job_<id>_* and daily reports
        if s.applications_dir.exists():
            for d in sorted(s.applications_dir.iterdir()):
                if not d.is_dir():
                    continue
                if d.name.startswith("job_"):
                    parts = d.name.split("_", 2)
                    jid = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else None
                    job = jobs_by_id.get(jid) if jid is not None else None
                    if job:
                        paths = resolve_job_paths(s, job.company, job.title, job_id=job.id)
                        paths["job_dir"].mkdir(parents=True, exist_ok=True)
                        (paths["job_dir"] / ".job_id").write_text(str(job.id), encoding="utf-8")
                        for f in list(d.iterdir()):
                            if not f.is_file():
                                continue
                            if f.name.endswith("_resume.pdf") or ("_Resume_" in f.name and f.suffix == ".pdf"):
                                _move_if_exists(f, paths["resume_pdf"])
                            elif f.name.endswith("_resume.tex") or ("_Resume_" in f.name and f.suffix == ".tex"):
                                _move_if_exists(f, paths["resume_tex"])
                            elif f.name.endswith("_cover-letter.pdf") or ("_Cover_Letter_" in f.name and f.suffix == ".pdf"):
                                _move_if_exists(f, paths["cover_pdf"])
                            elif f.name == "cover_letter.txt":
                                _move_if_exists(f, paths["cover_txt"])
                            elif f.name == "cover_letter_claims.md":
                                _move_if_exists(f, paths["cover_claims"])
                            elif f.name == "copy_paste_sheet.md":
                                _move_if_exists(f, paths["copy_paste_sheet"])
                            elif f.name == "interview_prep.md":
                                _move_if_exists(f, paths["interview_prep"])
                    if d.exists() and not any(d.iterdir()):
                        d.rmdir()

        # Move legacy daily_report_YYYY-MM-DD.md/.html from reports/ to output/YYYY-MM-DD/
        if s.reports_dir.exists():
            for f in list(s.reports_dir.glob("daily_report_*")):
                date_part = f.stem.replace("daily_report_", "")
                if len(date_part) == 10:
                    dst = s.output_dir / date_part / f.name
                    _move_if_exists(f, dst)

    s.output_dir.mkdir(parents=True, exist_ok=True)
    undo_path = s.output_dir / f"migration_undo_{dt.datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
    undo_path.write_text(json.dumps({"moves": undo_moves}, indent=2) + "\n", encoding="utf-8")
    return {"ok": True, "moved_files": len(undo_moves), "db_updates": db_updates, "undo_manifest": str(undo_path)}
