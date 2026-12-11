"""Control plane: budgets, (job_id, prompt_hash) LLM cache, schema retry-once, rate-limit backoff, and JSONL traces."""

from __future__ import annotations

import hashlib
import json
import re
import threading
import time
from pathlib import Path
from typing import Any, TypeVar

from pydantic import BaseModel, ValidationError

from autointernship.agentic.schemas import BudgetConfig
from autointernship.config import Settings, load_json, save_json
from autointernship.llm import LLMClient, LLMResponse
from autointernship.utils.naming import ist_today_str

TModel = TypeVar("TModel", bound=BaseModel)
_KEY_RE = re.compile(r"(?:gsk_[A-Za-z0-9_-]{8,}|AIza[A-Za-z0-9_-]{10,}|sk-or-[A-Za-z0-9_-]{8,})")


def redact_secrets(text: str) -> str:
    return _KEY_RE.sub("[REDACTED]", text or "")


class BudgetExhaustedError(RuntimeError):
    pass


class AgenticController:
    """Thread-safe budget tracker, (job_id, prompt_hash) cache, validated LLM runner, and trace logger."""

    def __init__(
        self,
        settings: Settings | None = None,
        llm: LLMClient | None = None,
        budget: BudgetConfig | None = None,
    ) -> None:
        self.settings = settings or Settings()
        self.llm = llm or LLMClient(settings=self.settings)
        self.budget = budget or self._load_budget_from_config()
        self._lock = threading.RLock()
        self.calls_used = 0
        self.tokens_used = 0
        self.cache_hits = 0
        self.degraded_reasons: list[str] = []
        self.date_str = ist_today_str()
        self.cache_path = self.settings.data_dir / "agent_llm_cache.json"
        self.daily_counter_path = self.settings.data_dir / "agent_daily_usage.json"
        self.trace_path = self.settings.logs_dir / "agent_traces" / f"{self.date_str}.jsonl"
        self._cache: dict[str, Any] = load_json(self.cache_path, {})

    def _load_budget_from_config(self) -> BudgetConfig:
        raw = load_json(self.settings.config_dir / "agentic.json", {})
        if isinstance(raw, dict) and raw:
            try:
                return BudgetConfig.model_validate(raw)
            except ValidationError:
                pass
        return BudgetConfig()

    def _daily_used(self) -> int:
        usage = load_json(self.daily_counter_path, {})
        if isinstance(usage, dict) and usage.get("date") == self.date_str:
            return int(usage.get("calls", 0))
        return 0

    def _increment_daily(self) -> int:
        usage = load_json(self.daily_counter_path, {})
        cur = int(usage.get("calls", 0)) if (isinstance(usage, dict) and usage.get("date") == self.date_str) else 0
        cur += 1
        save_json(self.daily_counter_path, {"date": self.date_str, "calls": cur})
        return cur

    def trace(self, agent: str, event: str, payload: dict[str, Any] | None = None) -> None:
        rec = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "agent": agent,
            "event": event,
            "payload": json.loads(redact_secrets(json.dumps(payload or {}, default=str))),
        }
        with self._lock:
            self.trace_path.parent.mkdir(parents=True, exist_ok=True)
            with self.trace_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")

    @staticmethod
    def _prompt_hash(agent: str, system: str, prompt: str) -> str:
        h = hashlib.sha256(f"{agent}\n{system}\n{prompt}".encode("utf-8")).hexdigest()
        return h[:20]

    def invalidate_cache(self, agent: str, job_id: int | str, system: str, prompt: str) -> None:
        cache_key = f"{job_id}:{self._prompt_hash(agent, system, prompt)}"
        with self._lock:
            if cache_key in self._cache:
                del self._cache[cache_key]
                save_json(self.cache_path, self._cache)

    def _est_tokens(self, text: str) -> int:
        return max(1, len(text) // 4)

    def call_structured(
        self,
        agent: str,
        job_id: int | str,
        system: str,
        prompt: str,
        schema: type[TModel],
        use_cache: bool = True,
        temperature: float | None = None,
        seed: int | None = None,
    ) -> tuple[TModel | None, dict[str, Any]]:
        """Invoke LLM with cache, rate-limit/daily/run budgets, Pydantic check, retry-once on malformed JSON."""
        ph = self._prompt_hash(agent, system, prompt)
        cache_key = f"{job_id}:{ph}"

        if use_cache:
            hit_data = None
            with self._lock:
                cached = self._cache.get(cache_key)
                if cached is not None:
                    hit_data = cached
            if hit_data is not None:
                try:
                    parsed = schema.model_validate(hit_data["data"])
                    with self._lock:
                        self.cache_hits += 1
                    meta = {"cached": True, "provider": hit_data.get("provider", "cache"), "model": hit_data.get("model", "")}
                    self.trace(agent, "cache_hit", {"job_id": job_id, "hash": ph})
                    return parsed, meta
                except ValidationError:
                    pass

        # Malformed structured output gets at most 1 retry (total 2 attempts)
        last_err = ""
        cur_prompt = prompt
        for parse_attempt in range(2):
            with self._lock:
                if self.calls_used >= self.budget.max_llm_calls_per_run:
                    last_err = f"Run LLM call budget exhausted ({self.calls_used}/{self.budget.max_llm_calls_per_run})"
                    self.degraded_reasons.append(last_err)
                    raise BudgetExhaustedError(last_err)
                if self.tokens_used >= self.budget.max_tokens_per_run:
                    last_err = f"Run token budget exhausted ({self.tokens_used}/{self.budget.max_tokens_per_run})"
                    self.degraded_reasons.append(last_err)
                    raise BudgetExhaustedError(last_err)
                daily = self._daily_used()
                if daily >= self.budget.daily_llm_call_cap:
                    last_err = f"Daily free-tier LLM cap exhausted ({daily}/{self.budget.daily_llm_call_cap})"
                    self.degraded_reasons.append(last_err)
                    raise BudgetExhaustedError(last_err)

                self.calls_used += 1
                self.tokens_used += self._est_tokens(system + cur_prompt)
                self._increment_daily()

            gen_kw: dict[str, Any] = {"system": system, "expect_json": True, "max_retries": 2}
            if temperature is not None:
                gen_kw["temperature"] = temperature
            if seed is not None:
                gen_kw["seed"] = seed
            try:
                resp: LLMResponse = self.llm.generate(cur_prompt, **gen_kw)
            except TypeError:
                # Backward compatible for minimal test mock LLMs implementing generate(prompt, system=..., expect_json=..., max_retries=...)
                resp = self.llm.generate(cur_prompt, system=system, expect_json=True, max_retries=2)
            with self._lock:
                self.tokens_used += self._est_tokens(resp.text or "")

            if not resp.ok:
                last_err = resp.error or "LLM call failed"
                self.trace(agent, "llm_error", {"job_id": job_id, "attempt": parse_attempt + 1, "error": redact_secrets(last_err)})
                break

            try:
                raw_data = resp.data if isinstance(resp.data, (dict, list)) else json.loads(resp.text)
                validated = schema.model_validate(raw_data)
                with self._lock:
                    self._cache[cache_key] = {
                        "data": validated.model_dump(),
                        "provider": resp.provider,
                        "model": resp.model,
                    }
                    save_json(self.cache_path, self._cache)
                meta = {"cached": False, "provider": resp.provider, "model": resp.model, "attempts": parse_attempt + 1}
                self.trace(agent, "llm_success", {"job_id": job_id, **meta})
                return validated, meta
            except (ValidationError, json.JSONDecodeError, TypeError) as exc:
                last_err = f"Malformed structured output: {exc}"
                self.trace(agent, "malformed_retry", {"job_id": job_id, "attempt": parse_attempt + 1, "error": str(exc)[:200]})
                cur_prompt = (
                    f"{prompt}\n\nPREVIOUS OUTPUT WAS INVALID JSON/SCHEMA ({str(exc)[:180]}). "
                    f"Return ONLY valid JSON matching schema {schema.__name__}."
                )

        if last_err:
            with self._lock:
                self.degraded_reasons.append(f"{agent}(job={job_id}): {last_err}")
        return None, {"cached": False, "error": last_err}
