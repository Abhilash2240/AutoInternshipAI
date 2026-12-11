"""Sanitized daily folder (`output/YYYY-MM-DD/`) & collision-safe filename utilities."""

from __future__ import annotations

import datetime as dt
import re
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from autointernship.config import Settings, load_output_config

IST_TZ = dt.timezone(dt.timedelta(hours=5, minutes=30), name="IST")
WIN_FORBIDDEN_RE = re.compile(r'[<>:"/\\|?*]')
LONGEST_SUFFIX = "_cover-letter_claims.md"


def ist_today_str(now: dt.datetime | None = None) -> str:
    """Return current date YYYY-MM-DD in India Standard Time (Asia/Kolkata)."""
    try:
        tz = ZoneInfo("Asia/Kolkata")
    except Exception:
        tz = IST_TZ
    ref = now or dt.datetime.now(dt.timezone.utc)
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=dt.timezone.utc)
    return ref.astimezone(tz).date().isoformat()


def _truncate_words(slug: str, max_len: int) -> str:
    """Truncate a hyphen-delimited slug at word boundaries without cutting words mid-word."""
    if max_len <= 0 or len(slug) <= max_len:
        return slug.strip("-")
    parts = [p for p in slug.split("-") if p]
    kept: list[str] = []
    cur_len = 0
    for p in parts:
        add_len = len(p) + (1 if kept else 0)
        if cur_len + add_len <= max_len:
            kept.append(p)
            cur_len += add_len
        else:
            break
    if kept:
        return "-".join(kept)
    return parts[0][:max_len].rstrip("-") if parts else ""


def sanitize_slug(text: str, max_len: int = 50, fallback: str = "item") -> str:
    """Lowercase, hyphens for spaces, strip Windows forbidden + non-ASCII chars, collapse repeated hyphens."""
    s = (text or "").replace("&", " ").replace("/", " ").replace("\\", " ")
    s = s.encode("ascii", "ignore").decode("ascii").lower()
    s = WIN_FORBIDDEN_RE.sub("", s)
    s = re.sub(r"[\s_.,;:()+]+", "-", s)
    s = re.sub(r"[^a-z0-9-]", "", s)
    s = re.sub(r"-+", "-", s).strip("-")
    if max_len > 0 and len(s) > max_len:
        s = _truncate_words(s, max_len)
    return s or fallback


def _drop_role_word(slug: str) -> str:
    """Drop one word cleanly when shrinking a role slug, preserving 'intern' and 'engineer' as long as possible."""
    parts = [p for p in slug.split("-") if p]
    if len(parts) <= 1:
        return slug[:-1].rstrip("-")
    protected = {"intern", "engineer"}
    for idx in range(len(parts) - 1, -1, -1):
        if parts[idx] not in protected:
            return "-".join(parts[:idx] + parts[idx + 1 :])
    return "-".join(parts[:-1])


def _fit_stem_to_budget(
    day_dir: Path,
    fmt: str,
    comp_raw: str,
    role_raw: str,
    date_str: str,
    prefix: str,
    extra_suffix: str,
    max_path_len: int = 199,
) -> tuple[str, str]:
    """Shrink company/role parts on whole-word boundaries until longest file path inside job_dir is < 200 chars."""
    fixed = len(str(day_dir)) + 1 + 1 + len(prefix) + len(extra_suffix) * 2 + len(LONGEST_SUFFIX)
    avail_total = max(32, max_path_len - fixed)
    per_stem_budget = max(20, avail_total // 2)

    comp = sanitize_slug(comp_raw, max_len=36, fallback="company")
    role = sanitize_slug(role_raw, max_len=84, fallback="role")

    def build_stem(c: str, r: str) -> str:
        raw_fmt = fmt.format(company=c, role=r, date=date_str)
        return WIN_FORBIDDEN_RE.sub("", raw_fmt.encode("ascii", "ignore").decode("ascii")).strip()

    stem = build_stem(comp, role)
    while len(stem) > per_stem_budget and ("-" in role or "-" in comp or len(role) > 8 or len(comp) > 6):
        if ("-" in role or len(role) > 8) and (len(role) >= len(comp) or "-" not in comp):
            nxt = _drop_role_word(role)
            if nxt == role:
                break
            role = nxt
        elif "-" in comp or len(comp) > 6:
            parts = [p for p in comp.split("-") if p]
            nxt = "-".join(parts[:-1]) if len(parts) > 1 else comp[:-1].rstrip("-")
            if nxt == comp:
                break
            comp = nxt
        else:
            break
        stem = build_stem(comp, role)

    if len(stem) > per_stem_budget:
        stem = stem[:per_stem_budget].rstrip("-_")
    return stem, f"{stem}{extra_suffix}"


def resolve_job_paths(
    settings: Settings,
    company: str,
    title: str,
    job_id: int | None = None,
    date_str: str | None = None,
    prefix_candidate_name: bool | None = None,
    force_collision_suffix: bool = False,
) -> dict[str, Any]:
    """Return IST daily folder, per-job subfolder, and typed file paths (<200 chars, collision-safe)."""
    d_str = date_str or ist_today_str()
    cfg = load_output_config(settings)
    fmt = cfg.get("filename_format", "{company}_{role}_{date}")
    use_prefix = bool(cfg.get("prefix_candidate_name", False)) if prefix_candidate_name is None else prefix_candidate_name
    cand_prefix = str(cfg.get("candidate_prefix", "Candidate_")) if use_prefix else ""

    day_dir = settings.output_dir / d_str
    base_stem, folder_name = _fit_stem_to_budget(day_dir, fmt, company, title, d_str, cand_prefix, extra_suffix="")
    job_dir = day_dir / folder_name

    # Check collision: if folder already exists for a DIFFERENT job_id (or caller requests), append _job<id>
    need_suffix = force_collision_suffix
    if not need_suffix and job_dir.exists() and job_id is not None:
        marker = job_dir / ".job_id"
        if marker.exists():
            owner = marker.read_text(encoding="utf-8").strip()
            if owner and owner != str(job_id):
                need_suffix = True
        elif any(job_dir.iterdir()):
            # Non-empty directory without matching marker — treat as collision, never overwrite
            need_suffix = True

    if need_suffix:
        suffix = f"_job{job_id if job_id is not None else '2'}"
        base_stem, folder_name = _fit_stem_to_budget(day_dir, fmt, company, title, d_str, cand_prefix, extra_suffix=suffix)
        stem = f"{base_stem}{suffix}"
        job_dir = day_dir / folder_name
    else:
        stem = base_stem

    file_stem = f"{cand_prefix}{stem}"
    return {
        "date_str": d_str,
        "day_dir": day_dir,
        "job_dir": job_dir,
        "folder_name": folder_name,
        "stem": stem,
        "file_stem": file_stem,
        "resume_pdf": job_dir / f"{file_stem}_resume.pdf",
        "resume_tex": job_dir / f"{file_stem}_resume.tex",
        "resume_claims": job_dir / f"{file_stem}_resume_claims.md",
        "cover_pdf": job_dir / f"{file_stem}_cover-letter.pdf",
        "cover_txt": job_dir / f"{file_stem}_cover-letter.txt",
        "cover_claims": job_dir / f"{file_stem}_cover-letter_claims.md",
        "answers_json": job_dir / "answers.json",
        "copy_paste_sheet": job_dir / "copy_paste_sheet.md",
        "interview_prep": job_dir / "interview_prep.md",
        "form_png": job_dir / f"{file_stem}_form.png",
        "self_assessed_qa": job_dir / f"{file_stem}_self_assessed_qa.md",
    }
