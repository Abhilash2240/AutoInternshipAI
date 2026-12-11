"""Shared base agent infrastructure."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

from autointernship.config import Settings, load_filters, load_master_facts, load_profile, load_sources
from autointernship.db import Database
from autointernship.llm import LLMClient


@dataclass
class AgentResult:
    agent: str
    ok: bool
    summary: str
    data: dict[str, Any] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "agent": self.agent,
            "ok": self.ok,
            "summary": self.summary,
            "data": self.data,
            "errors": self.errors,
        }


class BaseAgent:
    name: str = "base"

    def __init__(
        self,
        db: Database | None = None,
        settings: Settings | None = None,
        llm: LLMClient | None = None,
    ) -> None:
        self.settings = settings or Settings()
        self.db = db or Database(settings=self.settings)
        self.db.init_db()
        self.llm = llm or LLMClient(settings=self.settings)
        self.logger = logging.getLogger(f"autointernship.agents.{self.name}")

    def profile(self) -> dict[str, Any]:
        return load_profile(self.settings)

    def filters(self) -> dict[str, Any]:
        return load_filters(self.settings)

    def master_facts(self) -> dict[str, Any]:
        return load_master_facts(self.settings)

    def sources(self) -> dict[str, Any]:
        return load_sources(self.settings)
