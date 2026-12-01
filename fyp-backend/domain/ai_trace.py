"""One structured JSON record per AI Assistant request (logger "ai_trace"), keyed by a correlation id.

Only allowlisted, non-sensitive fields are written: never the question, names, student codes, aliases, prompts,
model output, rows, SQL parameters or credentials. AI_DEBUG adds the masked question and validation messages, and is
honoured only on a local synthetic development run (APP_ENV=development, not hosted, loopback database).
"""
import json
import logging
import os
import time
import uuid
from contextlib import contextmanager

from sqlalchemy.engine import make_url

logger = logging.getLogger("ai_trace")
# Nothing else configures this logger in production (uvicorn only sets up its own), so INFO records were dropped and
# a failed request left no trace in the container log. Only the allowlisted JSON line below is ever written here.
if not logger.handlers:
    _handler = logging.StreamHandler()
    _handler.setFormatter(logging.Formatter("%(message)s"))
    logger.addHandler(_handler)
logger.setLevel(logging.INFO)

ALLOWED = frozenset({
    "request_id", "route", "model", "intent", "validation", "mask_outcome", "context_outcome", "auth_outcome",
    "db_outcome", "format_outcome", "budget_outcome", "external_calls", "http_status", "error_category",
    "tokens_in", "tokens_out", "row_count", "persisted", "temporary",
    "provider_exception",  # the class name only (e.g. ConnectError) of what made a planner call fail; never its text
})
DEBUG_ONLY = frozenset({"debug_masked_question", "debug_validation_errors", "debug_error"})
ERROR_CATEGORIES = frozenset({
    "intent_misclassified", "param_invalid", "output_invalid", "entity_unresolved", "context_conflict", "auth_denied",
    "db_error", "calc_error", "format_error", "provider_timeout", "provider_rate_limited", "provider_error",
    "provider_unconfigured", "budget_exhausted", "rate_limited", "in_flight",
})


def debug_enabled() -> bool:
    if os.getenv("AI_DEBUG", "").strip().lower() not in {"1", "true", "yes"}:
        return False
    if os.getenv("APP_ENV", "production").strip().lower() != "development":
        return False
    from integrations.network_verify import hosted_deployment
    if hosted_deployment():
        return False
    try:
        host = make_url(os.getenv("DATABASE_URL", "")).host
    except Exception:
        return False
    return host in {"127.0.0.1", "localhost", "::1"}


def request_id(header: str | None = None) -> str:
    """A caller-supplied X-Request-ID is reused only when it is a UUID, so a log line can never carry arbitrary text."""
    try:
        return str(uuid.UUID(header)) if header else str(uuid.uuid4())
    except ValueError:
        return str(uuid.uuid4())


class Trace:
    def __init__(self, rid: str, **fields):
        self.debug = debug_enabled()
        self.fields = {"request_id": rid, "external_calls": 0}
        self.stage_ms: dict[str, float] = {}
        self._started = time.perf_counter()
        self.set(**fields)

    @property
    def request_id(self) -> str:
        return self.fields["request_id"]

    def set(self, **fields) -> None:
        for key, value in fields.items():
            if key in DEBUG_ONLY:
                if self.debug:
                    self.fields[key] = value
            elif key not in ALLOWED:
                raise KeyError(f"{key} is not an allowed trace field")
            elif key == "error_category" and value not in ERROR_CATEGORIES:
                raise ValueError(f"unknown error category {value}")
            else:
                self.fields[key] = value

    @contextmanager
    def stage(self, name: str):
        started = time.perf_counter()
        try:
            yield
        finally:
            self.stage_ms[name] = round(self.stage_ms.get(name, 0) + (time.perf_counter() - started) * 1000, 1)

    def record(self) -> dict:
        return {**self.fields, "stage_ms": dict(self.stage_ms), "total_ms": round((time.perf_counter() - self._started) * 1000, 1)}

    def emit(self) -> dict:
        record = self.record()
        logger.info(json.dumps(record, separators=(",", ":"), default=str))
        return record
