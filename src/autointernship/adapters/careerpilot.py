"""Read-only adapter for CareerPilot AI (SQLite DB and/or FastAPI endpoint)."""

from __future__ import annotations

import logging
import sqlite3
from pathlib import Path
from typing import Any

import httpx

from autointernship.config import Settings

logger = logging.getLogger(__name__)


class CareerPilotAdapter:
    """Reads discovered jobs and analyses from CareerPilot AI without mutating anything."""

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or Settings()
        self.db_path = Path(self.settings.careerpilot_db_path) if self.settings.careerpilot_db_path else None
        self.api_url = self.settings.careerpilot_api_url.rstrip("/") if self.settings.careerpilot_api_url else ""

    def is_available(self) -> bool:
        return bool(self.db_path and self.db_path.is_file())

    def fetch_jobs_from_db(self, limit: int = 200) -> list[dict[str, Any]]:
        """Read jobs + job_analysis from CareerPilot SQLite DB in strict read-only mode."""
        if not self.is_available() or self.db_path is None:
            return []
        uri = f"file:{self.db_path.resolve().as_posix()}?mode=ro"
        jobs: list[dict[str, Any]] = []
        conn = sqlite3.connect(uri, uri=True)
        try:
            conn.row_factory = sqlite3.Row
            cur = conn.cursor()
            has_analysis = bool(
                cur.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='job_analysis'").fetchone()
            )
            if has_analysis:
                rows = cur.execute(
                    """
                    SELECT j.id, j.company, j.title, j.location, j.url, j.platform, j.description,
                           a.match_score, a.recommendation, a.missing_skills, a.reasons
                    FROM jobs j
                    LEFT JOIN job_analysis a ON a.job_id = j.id
                    LIMIT ?
                    """,
                    (limit,),
                ).fetchall()
            else:
                rows = cur.execute(
                    "SELECT id, company, title, location, url, platform, description FROM jobs LIMIT ?",
                    (limit,),
                ).fetchall()

            for r in rows:
                d = dict(r)
                jobs.append(
                    {
                        "external_id": f"careerpilot:{d.get('id')}",
                        "company": d.get("company") or "",
                        "title": d.get("title") or "",
                        "location": d.get("location") or "",
                        "apply_url": d.get("url") or "",
                        "source": f"careerpilot:{d.get('platform') or 'db'}",
                        "description": d.get("description") or "",
                        "careerpilot_analysis": {
                            "match_score": d.get("match_score"),
                            "recommendation": d.get("recommendation"),
                            "missing_skills": d.get("missing_skills"),
                            "reasons": d.get("reasons"),
                        },
                    }
                )
        except sqlite3.Error as exc:
            logger.warning("CareerPilot read-only DB query failed: %s", exc)
        finally:
            conn.close()
        return jobs

    def fetch_jobs_from_api(self, limit: int = 50, timeout: float = 3.0) -> list[dict[str, Any]]:
        """Optionally read jobs from a running CareerPilot FastAPI instance (GET only)."""
        if not self.api_url:
            return []
        try:
            with httpx.Client(timeout=timeout) as client:
                r = client.get(f"{self.api_url}/jobs/", params={"page": 1, "limit": limit})
                if r.status_code != 200:
                    return []
                payload = r.json()
                raw_jobs = payload.get("jobs", payload) if isinstance(payload, dict) else payload
                if not isinstance(raw_jobs, list):
                    return []
                out: list[dict[str, Any]] = []
                for j in raw_jobs:
                    if not isinstance(j, dict):
                        continue
                    out.append(
                        {
                            "external_id": f"careerpilot-api:{j.get('id', '')}",
                            "company": j.get("company") or "",
                            "title": j.get("title") or "",
                            "location": j.get("location") or "",
                            "apply_url": j.get("url") or "",
                            "source": f"careerpilot-api:{j.get('platform') or 'api'}",
                            "description": j.get("description") or "",
                        }
                    )
                return out
        except Exception:
            return []

    def fetch_jobs(self, limit: int = 200) -> list[dict[str, Any]]:
        """Read from CareerPilot API if reachable, else directly from read-only SQLite DB."""
        api_jobs = self.fetch_jobs_from_api(limit=min(limit, 100))
        if api_jobs:
            return api_jobs
        return self.fetch_jobs_from_db(limit=limit)
