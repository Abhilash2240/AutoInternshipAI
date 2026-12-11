"""Configuration and file loaders for AutoInternshipAI."""

from __future__ import annotations

import json
import os
import os
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from dotenv import load_dotenv


def resolve_project_root() -> Path:
    env_home = os.getenv("AUTOINTERN_HOME")
    if env_home:
        return Path(env_home).expanduser().resolve()
    return Path(__file__).resolve().parents[2]


PROJECT_ROOT = resolve_project_root()
load_dotenv(PROJECT_ROOT / ".env", override=False)


@dataclass
class Settings:
    project_root: Path = PROJECT_ROOT
    database_url: str = ""
    primary_provider: str = "groq"
    secondary_provider: str = "gemini"
    tertiary_provider: str = "openrouter"
    groq_api_key: str = ""
    groq_model: str = "openai/gpt-oss-120b"
    gemini_api_key: str = ""
    gemini_model: str = "gemini-2.5-flash"
    openrouter_api_key: str = ""
    openrouter_model: str = "meta-llama/llama-3.3-70b-instruct:free"
    openai_compat_base_url: str = ""
    openai_compat_api_key: str = ""
    openai_compat_model: str = ""
    careerpilot_db_path: str = ""
    careerpilot_api_url: str = "http://127.0.0.1:8000"
    pdflatex_path: str = ""

    def __post_init__(self) -> None:
        self.project_root = Path(os.getenv("AUTOINTERN_HOME", str(self.project_root))).resolve()
        default_db = f"sqlite:///{(self.project_root / 'data' / 'autointernship.db').as_posix()}"
        raw_db = os.getenv("DATABASE_URL", default_db)
        if raw_db.startswith("sqlite:///") and not raw_db.startswith("sqlite:////"):
            rel = raw_db[len("sqlite:///"):]
            if not Path(rel).is_absolute():
                raw_db = f"sqlite:///{(self.project_root / rel).as_posix()}"
        self.database_url = raw_db
        self.primary_provider = os.getenv("PRIMARY_PROVIDER", "groq").lower()
        self.secondary_provider = os.getenv("SECONDARY_PROVIDER", "gemini").lower()
        self.tertiary_provider = os.getenv("TERTIARY_PROVIDER", "openrouter").lower()
        self.groq_api_key = os.getenv("GROQ_API_KEY", "")
        self.groq_model = os.getenv("GROQ_MODEL", "openai/gpt-oss-120b")
        self.gemini_api_key = os.getenv("GEMINI_API_KEY", "")
        self.gemini_model = os.getenv("GEMINI_MODEL", "gemini-2.5-flash")
        self.openrouter_api_key = os.getenv("OPENROUTER_API_KEY", "")
        self.openrouter_model = os.getenv("OPENROUTER_MODEL", "meta-llama/llama-3.3-70b-instruct:free")
        self.openai_compat_base_url = os.getenv("OPENAI_COMPAT_BASE_URL", "")
        self.openai_compat_api_key = os.getenv("OPENAI_COMPAT_API_KEY", "")
        self.openai_compat_model = os.getenv("OPENAI_COMPAT_MODEL", "")
        self.careerpilot_db_path = os.getenv("CAREERPILOT_DB_PATH", "")
        self.careerpilot_api_url = os.getenv("CAREERPILOT_API_URL", "http://127.0.0.1:8000")
        self.pdflatex_path = os.getenv("PDFLATEX_PATH", "")

    @property
    def profile_dir(self) -> Path:
        return self.project_root / "profile"

    @property
    def templates_dir(self) -> Path:
        return self.profile_dir / "templates"

    @property
    def config_dir(self) -> Path:
        return self.project_root / "config"

    @property
    def data_dir(self) -> Path:
        return self.project_root / "data"

    @property
    def resumes_dir(self) -> Path:
        return self.project_root / "resumes"

    @property
    def applications_dir(self) -> Path:
        return self.project_root / "applications"

    @property
    def output_dir(self) -> Path:
        return self.project_root / "output"

    @property
    def logs_dir(self) -> Path:
        return self.project_root / "logs"

    @property
    def reports_dir(self) -> Path:
        return self.project_root / "reports"

    @property
    def browser_profile_dir(self) -> Path:
        return self.project_root / "browser_profile"

    @property
    def tracker_xlsx_path(self) -> Path:
        return self.project_root / "tracker.xlsx"


def load_json(path: Path, default: Any = None) -> Any:
    if not path.exists():
        return {} if default is None else default
    return json.loads(path.read_text(encoding="utf-8"))


def save_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def load_profile(settings: Settings | None = None) -> dict[str, Any]:
    s = settings or Settings()
    p = s.profile_dir / "profile.json"
    if not p.exists():
        p = s.profile_dir / "profile.example.json"
    return load_json(p, {})


def load_filters(settings: Settings | None = None) -> dict[str, Any]:
    s = settings or Settings()
    p = s.profile_dir / "filters.json"
    if not p.exists():
        p = s.profile_dir / "filters.example.json"
    return load_json(p, {})


def load_master_facts(settings: Settings | None = None) -> dict[str, Any]:
    s = settings or Settings()
    p = s.profile_dir / "master_resume_facts.json"
    if not p.exists():
        p = s.profile_dir / "master_resume_facts.example.json"
    return load_json(p, {})


def load_sources(settings: Settings | None = None) -> dict[str, Any]:
    s = settings or Settings()
    p = s.config_dir / "sources.json"
    if not p.exists():
        p = s.config_dir / "sources.example.json"
    return load_json(p, {})


def load_output_config(settings: Settings | None = None) -> dict[str, Any]:
    s = settings or Settings()
    p = s.config_dir / "output.json"
    if not p.exists():
        p = s.config_dir / "output.example.json"
    cfg = load_json(
        p,
        {
            "filename_format": "{company}_{role}_{date}",
            "prefix_candidate_name": False,
            "candidate_prefix": "Candidate_",
        },
    )
    if os.getenv("FILENAME_FORMAT"):
        cfg["filename_format"] = os.getenv("FILENAME_FORMAT")
    if os.getenv("PREFIX_CANDIDATE_NAME"):
        cfg["prefix_candidate_name"] = os.getenv("PREFIX_CANDIDATE_NAME", "").lower() in ("1", "true", "yes")
    return cfg
