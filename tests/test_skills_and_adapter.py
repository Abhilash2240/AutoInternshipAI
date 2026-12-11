"""Tests for Antigravity plugin packaging, skills, agents, and CareerPilot read-only adapter."""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path

from autointernship.adapters.careerpilot import CareerPilotAdapter
from autointernship.config import Settings

REAL_ROOT = Path(__file__).resolve().parents[1]
EXPECTED_SKILLS = [
    "autointernship-orchestrator",
    "internship-discovery",
    "job-evaluation",
    "resume-tailoring",
    "application-prep",
    "internship-tracker",
    "interview-prep",
]


def test_skills_discovery_and_loading():
    for skill in EXPECTED_SKILLS:
        sdir = REAL_ROOT / "skills" / skill
        skill_md = sdir / "SKILL.md"
        assert skill_md.is_file(), f"Missing SKILL.md at {skill_md}"
        text = skill_md.read_text(encoding="utf-8")
        assert f"name: {skill}" in text
        assert "description:" in text
        assert (sdir / "scripts" / "run.ps1").is_file()
        assert list((sdir / "references").glob("*.md"))
        assert (sdir / "resources" / "defaults.json").is_file()

    plugin_manifest = json.loads((REAL_ROOT / "plugin.json").read_text(encoding="utf-8"))
    assert plugin_manifest["name"] == "autointernship-ai"
    assert plugin_manifest["version"]
    assert (REAL_ROOT / "assets" / "logo.svg").is_file()


def test_careerpilot_readonly_adapter(tmp_path: Path):
    fake_cp_db = tmp_path / "careerpilot_ro.db"
    conn = sqlite3.connect(str(fake_cp_db))
    conn.execute("CREATE TABLE jobs (id INTEGER PRIMARY KEY, company TEXT, title TEXT, location TEXT, url TEXT, platform TEXT, description TEXT)")
    conn.execute("CREATE TABLE job_analysis (id INTEGER PRIMARY KEY, job_id INTEGER, match_score INTEGER, recommendation TEXT, missing_skills TEXT, reasons TEXT)")
    conn.execute(
        "INSERT INTO jobs VALUES (1, 'DemoAI Labs', 'GenAI Intern', 'Bengaluru, India', 'https://jobs.ashbyhq.com/demoai/1', 'Ashby', 'Python FastAPI LLM RAG')"
    )
    conn.execute("INSERT INTO job_analysis VALUES (1, 1, 88, 'APPLY', '[]', 'Strong Python and LLM fit')")
    conn.commit()
    conn.close()

    settings = Settings(project_root=tmp_path)
    settings.careerpilot_db_path = str(fake_cp_db)
    settings.careerpilot_api_url = ""
    adapter = CareerPilotAdapter(settings=settings)
    assert adapter.is_available()
    jobs = adapter.fetch_jobs()
    assert len(jobs) == 1
    assert jobs[0]["company"] == "DemoAI Labs"
    assert jobs[0]["careerpilot_analysis"]["match_score"] == 88


def test_careerpilot_optional_env_db_if_present():
    env_cp = os.getenv("CAREERPILOT_TEST_DB", "").strip()
    if not env_cp or not Path(env_cp).is_file():
        return
    settings = Settings(project_root=REAL_ROOT)
    settings.careerpilot_db_path = env_cp
    settings.careerpilot_api_url = ""
    adapter = CareerPilotAdapter(settings=settings)
    jobs = adapter.fetch_jobs(limit=10)
    assert isinstance(jobs, list)
    assert len(jobs) >= 1
