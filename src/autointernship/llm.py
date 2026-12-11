"""Configurable multi-provider LLM client (Groq -> Gemini -> OpenRouter -> OpenAI-compatible)."""

from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass
from typing import Any

import httpx

from autointernship.config import Settings

logger = logging.getLogger(__name__)


@dataclass
class LLMResponse:
    ok: bool
    provider: str
    model: str
    text: str = ""
    data: Any = None
    error: str = ""


def _strip_json_fences(text: str) -> str:
    cleaned = text.strip()
    m = re.search(r"```(?:json)?\s*([\s\S]*?)```", cleaned)
    if m:
        return m.group(1).strip()
    return cleaned


class LLMClient:
    """Provider chain with automatic retries and fallback; degrades cleanly when offline or unconfigured."""

    def __init__(self, settings: Settings | None = None, timeout: float = 30.0) -> None:
        self.settings = settings or Settings()
        self.timeout = timeout

    def provider_order(self) -> list[str]:
        order = [
            self.settings.primary_provider,
            self.settings.secondary_provider,
            self.settings.tertiary_provider,
            "openai_compat",
        ]
        seen: list[str] = []
        for p in order:
            if p and p not in seen:
                seen.append(p)
        return seen

    def is_configured(self, provider: str) -> bool:
        if provider == "groq":
            return bool(self.settings.groq_api_key)
        if provider == "gemini":
            return bool(self.settings.gemini_api_key)
        if provider == "openrouter":
            return bool(self.settings.openrouter_api_key)
        if provider == "openai_compat":
            return bool(self.settings.openai_compat_base_url and self.settings.openai_compat_model)
        return False

    def generate(
        self,
        prompt: str,
        system: str = "",
        expect_json: bool = False,
        max_retries: int = 2,
        temperature: float | None = None,
        seed: int | None = None,
    ) -> LLMResponse:
        errors: list[str] = []
        for provider in self.provider_order():
            if not self.is_configured(provider):
                continue
            for attempt in range(max_retries):
                try:
                    resp = self._call_provider(provider, prompt, system, expect_json, temperature=temperature, seed=seed)
                    if resp.ok:
                        return resp
                    errors.append(f"{provider}: {resp.error}")
                except Exception as exc:
                    errors.append(f"{provider} attempt {attempt + 1}: {type(exc).__name__}")
                if attempt + 1 < max_retries:
                    time.sleep(0.5 * (2 ** attempt))
        return LLMResponse(
            ok=False,
            provider="none",
            model="none",
            error="; ".join(errors) if errors else "No LLM provider configured",
        )

    def _call_provider(
        self,
        provider: str,
        prompt: str,
        system: str,
        expect_json: bool,
        temperature: float | None = None,
        seed: int | None = None,
    ) -> LLMResponse:
        if provider == "groq":
            return self._call_groq(prompt, system, expect_json, temperature=temperature, seed=seed)
        if provider == "gemini":
            return self._call_gemini(prompt, system, expect_json, temperature=temperature, seed=seed)
        if provider == "openrouter":
            return self._call_openai_compat(
                provider="openrouter",
                base_url="https://openrouter.ai/api/v1",
                api_key=self.settings.openrouter_api_key,
                model=self.settings.openrouter_model,
                prompt=prompt,
                system=system,
                expect_json=expect_json,
                temperature=temperature,
                seed=seed,
            )
        if provider == "openai_compat":
            return self._call_openai_compat(
                provider="openai_compat",
                base_url=self.settings.openai_compat_base_url,
                api_key=self.settings.openai_compat_api_key,
                model=self.settings.openai_compat_model,
                prompt=prompt,
                system=system,
                expect_json=expect_json,
                temperature=temperature,
                seed=seed,
            )
        return LLMResponse(ok=False, provider=provider, model="", error=f"Unsupported provider: {provider}")

    def _parse_output(self, provider: str, model: str, text: str, expect_json: bool) -> LLMResponse:
        if not text.strip():
            return LLMResponse(ok=False, provider=provider, model=model, text="", error="Empty response from model")
        if not expect_json:
            return LLMResponse(ok=True, provider=provider, model=model, text=text)
        raw = _strip_json_fences(text)
        try:
            data = json.loads(raw)
            return LLMResponse(ok=True, provider=provider, model=model, text=text, data=data)
        except json.JSONDecodeError as exc:
            return LLMResponse(ok=False, provider=provider, model=model, text=text, error=f"Invalid JSON: {exc}")

    def _call_groq(
        self,
        prompt: str,
        system: str,
        expect_json: bool,
        temperature: float | None = None,
        seed: int | None = None,
    ) -> LLMResponse:
        from groq import Groq

        client = Groq(api_key=self.settings.groq_api_key, timeout=self.timeout)
        messages = []
        if system:
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": prompt})
        kwargs: dict[str, Any] = {
            "model": self.settings.groq_model,
            "messages": messages,
            "temperature": 0.2 if temperature is None else float(temperature),
            "max_tokens": 2048,
        }
        if seed is not None:
            kwargs["seed"] = int(seed)
        if "gpt-oss" in self.settings.groq_model.lower():
            kwargs["reasoning_effort"] = "low"
        if expect_json:
            kwargs["response_format"] = {"type": "json_object"}
        resp = client.chat.completions.create(**kwargs)
        text = resp.choices[0].message.content if resp.choices else ""
        return self._parse_output("groq", self.settings.groq_model, text or "", expect_json)

    def _call_gemini(
        self,
        prompt: str,
        system: str,
        expect_json: bool,
        temperature: float | None = None,
        seed: int | None = None,
    ) -> LLMResponse:
        from google import genai
        from google.genai import types

        client = genai.Client(api_key=self.settings.gemini_api_key)
        full_prompt = f"{system}\n\n{prompt}".strip() if system else prompt
        cfg_kw: dict[str, Any] = {}
        if expect_json:
            cfg_kw["response_mime_type"] = "application/json"
        if temperature is not None:
            cfg_kw["temperature"] = float(temperature)
        if seed is not None:
            cfg_kw["seed"] = int(seed)
        cfg = types.GenerateContentConfig(**cfg_kw) if cfg_kw else None
        resp = client.models.generate_content(model=self.settings.gemini_model, contents=full_prompt, config=cfg)
        text = getattr(resp, "text", "") or ""
        return self._parse_output("gemini", self.settings.gemini_model, text, expect_json)

    def _call_openai_compat(
        self,
        provider: str,
        base_url: str,
        api_key: str,
        model: str,
        prompt: str,
        system: str,
        expect_json: bool,
        temperature: float | None = None,
        seed: int | None = None,
    ) -> LLMResponse:
        url = base_url.rstrip("/") + "/chat/completions"
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        messages = []
        if system:
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": prompt})
        payload: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "temperature": 0.2 if temperature is None else float(temperature),
        }
        if seed is not None:
            payload["seed"] = int(seed)
        if expect_json:
            payload["response_format"] = {"type": "json_object"}
        with httpx.Client(timeout=self.timeout) as client:
            r = client.post(url, headers=headers, json=payload)
            r.raise_for_status()
            data = r.json()
        text = data.get("choices", [{}])[0].get("message", {}).get("content", "")
        return self._parse_output(provider, model, text, expect_json)
