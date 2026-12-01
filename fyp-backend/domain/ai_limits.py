"""Request limits for the AI Assistant: a per-user question rate, one request in flight per user, and the
LLM budget (per user and shared by the whole OpenRouter account, per minute and per UTC day).

Only questions that would call the planner consume LLM budget, so rule-answered questions keep working when it is
spent. ponytail: in-process counters, correct only for the current single worker on a single instance. A restart
clears them (so it re-grants up to one day's LLM budget) and two workers would each count separately; move them to
the database or Redis before scaling out.
"""
import time
from collections import defaultdict, deque
from datetime import datetime, timezone

from fastapi import HTTPException

from config import (AI_LLM_ACCOUNT_PER_DAY, AI_LLM_ACCOUNT_PER_MINUTE, AI_LLM_USER_PER_DAY, AI_LLM_USER_PER_MINUTE,
                    AI_QUESTIONS_PER_MINUTE)

_ACCOUNT = "__account__"


class _Window:
    """At most `limit` events per key in any `seconds`-long window."""

    def __init__(self, limit: int, seconds: float = 60.0):
        self.limit, self.seconds, self.events = limit, seconds, defaultdict(deque)

    def retry_after(self, key: str, now: float) -> int | None:
        events = self.events[key]
        while events and now - events[0] >= self.seconds:
            events.popleft()
        return int(self.seconds - (now - events[0])) + 1 if len(events) >= self.limit else None

    def add(self, key: str, now: float) -> None:
        self.events[key].append(now)


class _Daily:
    """At most `limit` events per key per UTC day (the day the provider's free quota resets on)."""

    def __init__(self, limit: int):
        self.limit, self.day, self.counts = limit, None, defaultdict(int)

    def full(self, key: str, day) -> bool:
        if day != self.day:
            self.day, self.counts = day, defaultdict(int)
        return self.counts[key] >= self.limit

    def add(self, key: str, day) -> None:
        self.counts[key] += 1


_questions = _Window(AI_QUESTIONS_PER_MINUTE)
_user_minute, _user_day = _Window(AI_LLM_USER_PER_MINUTE), _Daily(AI_LLM_USER_PER_DAY)
_account_minute, _account_day = _Window(AI_LLM_ACCOUNT_PER_MINUTE), _Daily(AI_LLM_ACCOUNT_PER_DAY)
_in_flight: set[str] = set()


def enforce_question_rate(user_id: str) -> None:
    now = time.monotonic()
    retry = _questions.retry_after(user_id, now)
    if retry is not None:
        raise HTTPException(429, f"Too many questions. Please wait {retry}s before asking again.", headers={"Retry-After": str(retry)})
    _questions.add(user_id, now)


def reserve_llm_call(user_id: str) -> str | None:
    """Count one planner call against every budget, or return which budget is spent (nothing is counted then)."""
    now, day = time.monotonic(), datetime.now(timezone.utc).date()
    if _account_minute.retry_after(_ACCOUNT, now) is not None:
        return "account_minute"
    if _account_day.full(_ACCOUNT, day):
        return "account_daily"
    if _user_minute.retry_after(user_id, now) is not None:
        return "user_minute"
    if _user_day.full(user_id, day):
        return "user_daily"
    _account_minute.add(_ACCOUNT, now)
    _user_minute.add(user_id, now)
    _account_day.add(_ACCOUNT, day)
    _user_day.add(user_id, day)
    return None


def acquire(user_id: str) -> None:
    """One assistant request per user at a time; a second one is refused rather than queued."""
    if user_id in _in_flight:
        raise HTTPException(409, "Your previous question is still being answered. Please wait for it to finish.")
    _in_flight.add(user_id)


def release(user_id: str) -> None:
    _in_flight.discard(user_id)


def reset() -> None:
    """Tests only: forget every counter."""
    for window in (_questions, _user_minute, _account_minute):
        window.events.clear()
    for daily in (_user_day, _account_day):
        daily.day, daily.counts = None, defaultdict(int)
    _in_flight.clear()
