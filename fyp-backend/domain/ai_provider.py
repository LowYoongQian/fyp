"""The one external planner call the assistant may make (BR-09), behind a small replaceable interface.

Business logic only calls `Planner.complete(system, user)`. Nothing here retries, sleeps, falls back to another
model or calls embeddings: one question costs at most one provider request. A failure raises PlannerError with a
trace category and never carries provider text back to the caller. Another provider (or a LangChain wrapper) only
has to implement the same method.
"""
import asyncio
from dataclasses import dataclass
from typing import Protocol

import httpx


@dataclass(frozen=True)
class Completion:
    text: str
    tokens_in: int | None = None
    tokens_out: int | None = None
    # What OpenRouter reports it actually used and billed (for evaluation records; business logic ignores them).
    provider: str | None = None
    model: str | None = None
    cost: float | None = None
    finish_reason: str | None = None
    reasoning_tokens: int | None = None


class PlannerError(Exception):
    """category is one of the trace error categories: provider_unconfigured, provider_timeout, provider_rate_limited,
    provider_error, output_invalid."""

    def __init__(self, category: str, status: int | None = None):
        super().__init__(category)
        self.category, self.status = category, status


class Planner(Protocol):
    model: str

    async def complete(self, system: str, user: str) -> Completion: ...


class OpenRouterPlanner:
    url = "https://openrouter.ai/api/v1/chat/completions"

    def __init__(self, api_key: str, model: str, timeout_seconds: float, max_tokens: int = 600, reasoning: dict | None = None):
        self.api_key, self.model, self.timeout = api_key, model, timeout_seconds
        self.max_tokens, self.reasoning = max_tokens, reasoning
        self._client = httpx.AsyncClient(timeout=httpx.Timeout(timeout_seconds, connect=min(8.0, timeout_seconds)))

    async def complete(self, system: str, user: str) -> Completion:
        if not self.api_key:
            raise PlannerError("provider_unconfigured")
        # provider.allow_fallbacks=false: OpenRouter otherwise retries the request on other providers of the model when
        # one errors or is rate limited (its default is true). Sending only `model`, never `models`, keeps it to one model.
        # data_collection=deny: route only to providers that do not store or train on prompts (owner decision).
        payload = {"model": self.model, "temperature": 0, "max_tokens": self.max_tokens,
                   "provider": {"allow_fallbacks": False, "data_collection": "deny"},
                   "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}
        # 600 output tokens (owner-approved experiment, 2026-11-30): the model's default reasoning used up to ~220 tokens
        # and a 250 cap once left an empty plan. Reasoning stays at the model default; `reasoning` is for experiments only.
        if self.reasoning is not None:
            payload["reasoning"] = self.reasoning
        if not self.model.endswith(":free"):  # free models reject response_format
            payload["response_format"] = {"type": "json_object"}
        headers = {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"}
        try:
            # One total deadline: httpx timeouts are per read, so a trickling response could otherwise run on.
            async with asyncio.timeout(self.timeout):
                response = await self._client.post(self.url, headers=headers, json=payload)
        except (TimeoutError, httpx.TimeoutException) as exc:
            raise PlannerError("provider_timeout") from exc
        except httpx.HTTPError as exc:
            raise PlannerError("provider_error") from exc
        if response.status_code == 429:
            raise PlannerError("provider_rate_limited", 429)
        if response.status_code >= 400:
            raise PlannerError("provider_error", response.status_code)
        try:
            data = response.json()
            choice = data["choices"][0]
            text = choice["message"]["content"] or ""
            usage = data.get("usage") or {}
            details = usage.get("completion_tokens_details") or {}
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise PlannerError("output_invalid", response.status_code) from exc
        return Completion(text, usage.get("prompt_tokens"), usage.get("completion_tokens"),
                          data.get("provider"), data.get("model"), usage.get("cost"),
                          choice.get("finish_reason"), details.get("reasoning_tokens"))
