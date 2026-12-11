"""Self-assessed skills store (profile/skills_self_assessed.json) and grounded interview Q&A."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from autointernship.config import Settings, load_json, save_json
from autointernship.utils.naming import ist_today_str

ALLOWED_LEVELS = {"familiar": "Familiar", "learning": "Learning"}


def skills_file_path(settings: Settings | None = None) -> Path:
    s = settings or Settings()
    return s.profile_dir / "skills_self_assessed.json"


def load_self_assessed(settings: Settings | None = None) -> list[dict[str, str]]:
    """Load confirmed self-assessed skills from profile/skills_self_assessed.json."""
    data = load_json(skills_file_path(settings), {"skills": []})
    raw = data.get("skills", []) if isinstance(data, dict) else []
    out: list[dict[str, str]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        sk = str(item.get("skill", "")).strip()
        lv = ALLOWED_LEVELS.get(str(item.get("level", "")).strip().lower(), "")
        ev = str(item.get("evidence", "")).strip()
        dt_added = str(item.get("date_added", "")).strip()
        if sk and lv and ev:
            out.append({"skill": sk, "level": lv, "evidence": ev, "date_added": dt_added})
    return out


def add_self_assessed(
    skill: str,
    level: str,
    evidence: str,
    settings: Settings | None = None,
    date_added: str | None = None,
) -> dict[str, Any]:
    """Add or update a self-assessed skill. Strictly rejects empty evidence."""
    sk = (skill or "").strip()
    if not sk:
        raise ValueError("Skill name cannot be empty.")
    lv = ALLOWED_LEVELS.get((level or "").strip().lower(), "")
    if not lv:
        raise ValueError("Level must be 'Familiar' or 'Learning'.")
    ev = (evidence or "").strip()
    if not ev:
        raise ValueError("Evidence cannot be empty — describe in one line where you used or practiced this skill.")

    dt_str = date_added or ist_today_str()
    entries = load_self_assessed(settings)
    updated = False
    for entry in entries:
        if entry["skill"].lower() == sk.lower():
            entry["skill"] = sk
            entry["level"] = lv
            entry["evidence"] = ev
            entry["date_added"] = dt_str
            updated = True
            break
    if not updated:
        entries.append({"skill": sk, "level": lv, "evidence": ev, "date_added": dt_str})

    path = skills_file_path(settings)
    save_json(path, {"skills": entries})
    return {"ok": True, "action": "updated" if updated else "added", "entry": {"skill": sk, "level": lv, "evidence": ev, "date_added": dt_str}, "path": str(path)}


def remove_self_assessed(skill: str, settings: Settings | None = None) -> dict[str, Any]:
    sk = (skill or "").strip()
    entries = load_self_assessed(settings)
    kept = [e for e in entries if e["skill"].lower() != sk.lower()]
    removed = len(entries) - len(kept)
    path = skills_file_path(settings)
    save_json(path, {"skills": kept})
    return {"ok": removed > 0, "removed": removed, "skill": sk, "remaining": len(kept), "path": str(path)}


def generate_self_assessed_questions(entries: list[dict[str, str]]) -> list[dict[str, Any]]:
    """Generate 5 basic interview questions with evidence-grounded answer outlines per self-assessed skill."""
    out: list[dict[str, Any]] = []
    for entry in entries:
        sk = entry["skill"]
        lv = entry["level"]
        ev = entry["evidence"]
        qa = [
            {
                "question": f"How much experience do you have with {sk}?",
                "answer_outline": f"I am {lv.lower()} with {sk}. Specifically: {ev}",
            },
            {
                "question": f"Walk me through where you applied {sk} based on your experience.",
                "answer_outline": f"Explain the concrete workflow and steps behind: {ev}",
            },
            {
                "question": f"What core concepts of {sk} did you need for that task?",
                "answer_outline": f"Focus only on the fundamentals you used when doing: {ev}",
            },
            {
                "question": f"What mistakes or gotchas did you run into while working with {sk}?",
                "answer_outline": f"Describe one debugging or setup lesson directly observed during: {ev}",
            },
            {
                "question": f"If assigned a starter ticket in {sk}, what would you verify first?",
                "answer_outline": f"State how you check docs/tests locally and build on your baseline ({ev}).",
            },
        ]
        out.append({"skill": sk, "level": lv, "evidence": ev, "questions": qa})
    return out
