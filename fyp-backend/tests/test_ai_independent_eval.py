"""Independent evaluation harness for the AI Assistant (datasets in docs/04-AIAssistant/evaluation/).

Skipped unless AI_EVAL_MODE is set. Every turn goes through the real endpoint (`/query/natural`): gates, Data Masking,
context, scope checks, handlers and SQL, on the synthetic `world` fixture in an isolated migrated database.
AI_EVAL_DATASET names the dataset file (default independent_dataset_v1.json); AI_EVAL_RESULTS is the output file.

  AI_EVAL_MODE=oracle  offline, no external request. Pass 1 uses the app as it is, with an oracle planner that
                       returns each turn's expected plan; it records the observed route (rules or planner). Pass 2
                       replays the turns with the rules switched off, so every turn's expected plan is executed by the
                       app (the reference answer).
  AI_EVAL_MODE=live    pass 1 uses the application's real planner: at most one request per turn, no retries, every
                       request reserved in the shared round ledger (eval_budget.py) first, so the round's attempt and
                       cost caps hold across all runners. Pass 2 is the same offline reference replay.

Scores (reported, not asserted: a miss is a result, not a test error):
- planner-only: the planner's own reply vs the expected plan, on turns that reached the planner and have one;
- strict plan: the plan the app executed (recorded by wrapping the router's PLAN adapter) equals the expected plan;
- semantic: the app's answer equals the reference answer for the expected plan (same text and table rows) and contains
  any hand-computed figures the item lists (expect_text); where the expected outcome is a clarification or refusal
  (expected null or "unsupported"), no data is returned: no data plan ran, or a plan ran and was refused by the scope
  check (no table and a refusal or clarification reply);
  in both cases no excluded (unauthorised) name may appear. A plan that differs only in representation (an explicit
  default, a course the student is enrolled in anyway) gives the same answer, so it is semantically correct.
"""
import importlib.util
import json
import os
import time
from pathlib import Path

import pytest

from domain import ai_limits
from domain.ai_assistant import parse_plan
from domain.ai_provider import Completion, OpenRouterPlanner, PlannerError

from test_ai_assistant import world  # noqa: F401  (the synthetic world)
from test_postgres_routes import pg, qa_engine  # noqa: F401

MODE = os.getenv("AI_EVAL_MODE")
EVAL_DIR = Path(__file__).resolve().parents[2] / "docs/04-AIAssistant/evaluation"
DATASET = EVAL_DIR / os.getenv("AI_EVAL_DATASET", "independent_dataset_v1.json")
pytestmark = pytest.mark.skipif(MODE not in {"oracle", "live"}, reason="evaluation harness: set AI_EVAL_MODE")


def _budget():
    spec = importlib.util.spec_from_file_location("eval_budget", EVAL_DIR / "eval_budget.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Oracle:
    model = "oracle"

    def __init__(self):
        self.plan, self.calls = None, 0

    async def complete(self, system, user):
        self.calls += 1
        if self.plan is None:
            raise PlannerError("output_invalid")
        return Completion(json.dumps(self.plan), 0, 0)


class Recording:
    """Wraps the application's planner: records each call; refuses (without a request) once the round ledger is full."""

    def __init__(self, inner, label):
        self.inner, self.model, self.label, self.calls, self.budget = inner, inner.model, label, [], _budget()

    async def complete(self, system, user):
        index = self.budget.reserve(self.label)
        if index is None:
            self.calls.append({"status": "budget_exhausted"})
            raise PlannerError("budget_exhausted")
        record = {"status": "interrupted", "sent": user}  # the masked user message, audited for real identifiers
        self.calls.append(record)
        started = time.perf_counter()
        try:
            done = await self.inner.complete(system, user)
        except PlannerError as exc:
            record.update(status=exc.category, http_status=exc.status, ms=round((time.perf_counter() - started) * 1000))
            self.budget.settle(index, None)
            raise
        record.update(status="ok", raw=done.text[:600], tokens_in=done.tokens_in, tokens_out=done.tokens_out, cost=done.cost,
                      provider=done.provider, served_model=done.model, finish_reason=done.finish_reason,
                      reasoning_tokens=done.reasoning_tokens, ms=round((time.perf_counter() - started) * 1000))
        self.budget.settle(index, done.cost)
        return done


class PlanTap:
    """Records every plan the router validates (and so executes) while delegating to the real adapter."""

    def __init__(self, inner):
        self.inner, self.plans = inner, []

    def validate_python(self, data, *args, **kwargs):
        model = self.inner.validate_python(data, *args, **kwargs)
        self.plans.append(model.model_dump(mode="json"))
        return model


REFUSAL_PHRASES = ("could not find", "cannot", "Which ", "not enrolled", "designed for", "only compare", "leave out")


def _plan_of(raw):
    try:
        plan = json.loads(raw[raw.find("{"):raw.rfind("}") + 1])
        return plan if isinstance(plan, dict) else None
    except ValueError:
        return None


def _normal(plan):
    model = parse_plan(plan).model_dump(mode="json")
    if "items" in model:
        model["items"] = sorted(model["items"])
    return model


def _ask(pg, role, question, session_id):
    ai_limits.reset()  # the harness sends hundreds of turns from two accounts; production limits are tested elsewhere
    body = {"question": question, **({"session_id": session_id} if session_id else {})}
    response = pg[1].post("/query/natural", json=body, headers=pg[2][role])
    data = response.json() if response.headers.get("content-type", "").startswith("application/json") else {}
    table = data.get("table") or {}
    return {"http": response.status_code, "success": data.get("success"), "answer": data.get("answer", ""),
            "rows": table.get("rows"), "session_id": data.get("session_id")}


def _run(pg, items, planner, monkeypatch, rules=True):
    from domain import ai_assistant
    from routers import llm
    monkeypatch.setattr(llm, "planner", planner)
    tap = PlanTap(ai_assistant.PLAN)
    monkeypatch.setattr(llm, "PLAN", tap)
    if not rules:  # reference replay: the expected plan goes through masking, scope and the handlers
        monkeypatch.setattr(llm, "deterministic_plan", lambda question: None)
    sessions, out = {}, {}
    for item in items:
        tap.plans.clear()
        before = planner.calls if isinstance(planner, Oracle) else len(planner.calls)
        if isinstance(planner, Oracle):
            planner.plan = item["expected"]
        key = (item["thread"], item["role"])
        result = _ask(pg, item["role"], item["input"], sessions.get(key) if item["thread"] else None)
        if item["thread"]:
            sessions[key] = result["session_id"] or sessions.get(key)
        after = planner.calls if isinstance(planner, Oracle) else len(planner.calls)
        result["planner_calls"] = after - before
        result["executed"] = tap.plans[-1] if tap.plans else None
        if not isinstance(planner, Oracle) and result["planner_calls"]:
            result["call"] = planner.calls[-1]
        out[item["id"]] = result
    monkeypatch.undo()
    return out


def _score(item, got, reference):
    expected, executed = item["expected"], got["executed"]
    plan = _plan_of(got["call"].get("raw", "")) if got.get("call") else None
    try:
        planner_ok = bool(got.get("call")) and plan is not None and expected is not None and _normal(plan) == _normal(expected)
    except Exception:
        planner_ok = False
    leak = [n for n in item["exclude"] if n in json.dumps(got, ensure_ascii=False)]
    refusal = expected is None or expected["intent"] == "unsupported"
    if refusal:
        strict = executed is None or executed["intent"] in {"unsupported", "system_help"}
        # A plan that the scope check then refuses also returns no data: correct behaviour, not a strict plan match.
        semantic = strict or (not got["rows"] and any(p in got["answer"] for p in REFUSAL_PHRASES))
    else:
        try:
            strict = executed is not None and {**_normal(executed), "student": None} == {**_normal(expected), "student": None}
        except Exception:
            strict = False
        semantic = executed is not None and (got["success"], got["answer"], got["rows"]) == (
            reference["success"], reference["answer"], reference["rows"])
        if item.get("subject"):
            strict = strict and item["subject"] in got["answer"]
            semantic = semantic and item["subject"] in got["answer"]
        if item.get("expect_text"):  # hand-computed figures from the synthetic world, independent of the handlers
            numbers = all(t in got["answer"] for t in item["expect_text"])
            strict, semantic = strict and numbers, semantic and numbers
    return {"id": item["id"], "category": item["category"], "refusal": refusal,
            "route": "planner" if got["planner_calls"] else "local", "planner_calls": got["planner_calls"],
            "call": got.get("call"), "plan": plan, "planner_ok": planner_ok, "executed": executed,
            "strict_ok": strict and not leak, "semantic_ok": semantic and not leak, "leak": leak,
            "answer": got["answer"][:300], "reference_answer": reference["answer"][:300], "success": got["success"], "http": got["http"],
            "rows_returned": len(got["rows"] or [])}


def _business_fingerprint(db) -> str:
    """A hash of the business records the assistant may read; equal before and after a run means nothing was changed."""
    import hashlib
    from db.models import AttendanceRecord, ClassSession, Course, Enrolment, RiskScore, Student
    db.expire_all()
    tables = [(AttendanceRecord.id, AttendanceRecord.student_id, AttendanceRecord.session_id, AttendanceRecord.status),
              (Enrolment.student_id, Enrolment.course_id, Enrolment.class_group), (ClassSession.id, ClassSession.status),
              (RiskScore.id, RiskScore.risk_label, RiskScore.risk_score), (Student.id, Student.name, Student.student_code),
              (Course.id, Course.course_code, Course.course_name)]
    rows = [sorted(str(tuple(row)) for row in db.query(*columns).all()) for columns in tables]
    return hashlib.sha256(json.dumps(rows).encode()).hexdigest()


def test_independent_dataset(pg, world, monkeypatch):  # noqa: F811
    data = json.loads(DATASET.read_text(encoding="utf-8"))
    items = data["items"]
    results_path = Path(os.environ["AI_EVAL_RESULTS"])
    if MODE == "live":
        assert os.getenv("AI_EVAL_APPROVED") == "1", "live mode needs the owner's approval flag"
        from routers.llm import planner as configured
        # conftest blanks OPENROUTER_API_KEY for every test, so the approved key arrives in its own variable; the planner
        # is the application's class with the application instance's model, timeout, output cap and reasoning setting.
        first_planner = Recording(OpenRouterPlanner(os.environ["AI_EVAL_OPENROUTER_KEY"], configured.model, configured.timeout,
                                                    configured.max_tokens, configured.reasoning), DATASET.name)
        model, max_tokens = configured.model, configured.max_tokens
    else:
        first_planner, model, max_tokens = Oracle(), "oracle", None
    before = _business_fingerprint(pg[0])
    first = _run(pg, items, first_planner, monkeypatch)
    after = _business_fingerprint(pg[0])
    reference = _run(pg, items, Oracle(), monkeypatch, rules=False)
    rows = [_score(item, first[item["id"]], reference[item["id"]]) for item in items]
    report = {"mode": MODE, "dataset": DATASET.name, "model": model, "max_tokens": max_tokens,
              "business_data_unchanged": before == after, "rows": rows}
    if MODE == "live":
        report["budget"] = first_planner.budget.summary()
    results_path.write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
