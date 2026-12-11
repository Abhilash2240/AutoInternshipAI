"""Pytest fixtures for isolated AutoInternshipAI tests (100% synthetic example data)."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from autointernship.config import Settings
from autointernship.db import Database

REAL_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture()
def tmp_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Create an isolated project root with copies of example config/profile/templates and a temp SQLite DB."""
    shutil.copytree(REAL_ROOT / "config", tmp_path / "config")
    src_ex = tmp_path / "config" / "sources.example.json"
    if src_ex.exists() and not (tmp_path / "config" / "sources.json").exists():
        shutil.copy2(src_ex, tmp_path / "config" / "sources.json")
    out_ex = tmp_path / "config" / "output.example.json"
    if out_ex.exists() and not (tmp_path / "config" / "output.json").exists():
        shutil.copy2(out_ex, tmp_path / "config" / "output.json")

    prof_dir = tmp_path / "profile"
    prof_dir.mkdir(parents=True, exist_ok=True)
    for ex_name, target_name in (
        ("profile.example.json", "profile.json"),
        ("filters.example.json", "filters.json"),
        ("master_resume_facts.example.json", "master_resume_facts.json"),
        ("skills_self_assessed.example.json", "skills_self_assessed.json"),
    ):
        src_p = REAL_ROOT / "profile" / ex_name
        if src_p.exists():
            shutil.copy2(src_p, prof_dir / target_name)

    if (REAL_ROOT / "templates").is_dir():
        shutil.copytree(REAL_ROOT / "templates", tmp_path / "templates")
        shutil.copytree(REAL_ROOT / "templates", prof_dir / "templates")

    (tmp_path / ".env").write_text("PRIMARY_PROVIDER=groq\n", encoding="utf-8")
    monkeypatch.setenv("AUTOINTERN_HOME", str(tmp_path))
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{(tmp_path / 'data' / 'test.db').as_posix()}")
    monkeypatch.setenv("CAREERPILOT_DB_PATH", "")
    settings = Settings(project_root=tmp_path)
    db = Database(settings=settings)
    db.init_db()
    return tmp_path, settings, db
