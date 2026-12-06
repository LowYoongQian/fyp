"""Real FastAPI backend for the AI Assistant end-to-end test (ai_assistant_e2e.cjs).

A fresh database is created on the synthetic QA stack (port 56422) and built with the real `alembic upgrade head`;
synthetic staff, students and attendance are seeded; then the unmodified application (`main.app`) serves on
127.0.0.1:58010. The only stand-in is the external planner: a scripted object that answers by question, records
exactly what it received and never opens a network connection. No production URL, key or database is reachable:
qa/common.safe_env strips every secret and database URL from the environment first.

Run (QA stack started with `python qa/run.py start`):  fyp-backend/.venv/Scripts/python fyp-backend/tests/ai_assistant_e2e_server.py
"""
import json
import logging
import os
import sys
from datetime import timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "qa"))
from common import BACKEND, RUNTIME, guard_database, new_database, safe_env  # noqa: E402

PORT, WEB = 58010, "http://127.0.0.1:5183"
env = safe_env()
env.update(APP_ENV="development", AI_DEBUG="1", ALLOWED_ORIGINS=WEB)
name = new_database(env)          # fresh qa_migration_* database, real migrations
os.environ.update(env)
sys.path.insert(0, str(BACKEND))
guard_database(name)

from db.database import SessionLocal  # noqa: E402
from db.models import (AcademicSemester, AttendanceRecord, ClassMeeting, ClassSession, Course, Enrolment,  # noqa: E402
                       Lecturer, Programme, Student, TeachingRuleVersion, User)
from domain.ai_assistant import SYSTEM_PROMPT  # noqa: E402
from domain.ai_provider import Completion, PlannerError  # noqa: E402
from utils.security import hash_password  # noqa: E402
from utils.timeutil import campus_now, local_offset  # noqa: E402

PASSWORD = "Synthetic-AI-E2E!2026"
RUNTIME.mkdir(parents=True, exist_ok=True)
CALLS, TRACE, FIXTURE = RUNTIME / "ai_e2e_planner_calls.jsonl", RUNTIME / "ai_e2e_trace.jsonl", RUNTIME / "ai_e2e_fixture.json"
for stale in (CALLS, TRACE):
    stale.unlink(missing_ok=True)


def at(days, hour=10):
    return campus_now().replace(hour=hour, minute=0, second=0, microsecond=0) - timedelta(days=days) - local_offset()


with SessionLocal() as db:
    if db.query(User).count():
        raise RuntimeError("The E2E fixture needs a new empty synthetic database")
    today = campus_now().date()
    programme = Programme(code="AIE2E", name="AI E2E"); db.add(programme); db.flush()
    term = AcademicSemester(operational=True, programme_id=programme.id, name="E2E Term", start_date=today - timedelta(days=30), end_date=today + timedelta(days=60))
    db.add(term); db.flush()
    cs101 = Course(course_code="CS101", course_name="Data Structures", semester_id=term.id); db.add(cs101); db.flush()
    staff = {}
    for key, staff_id in (("lecturer", "T900201"), ("tutor", "T900202")):
        user = User(email=f"qa-ai-{key}@staff.school.edu", password_hash=hash_password(PASSWORD), role="lecturer", recovery_prompt_dismissed=True)
        db.add(user); db.flush()
        staff[key] = Lecturer(user_id=user.id, name=f"Synthetic {key.title()}", staff_id=staff_id, role="Lecturer"); db.add(staff[key]); db.flush()
    for lecturer, role, group in ((staff["lecturer"], "Lecture", None), (staff["tutor"], "Tutor", "G1")):
        meeting = ClassMeeting(meeting_key=f"AIE2E-{role}", course_id=cs101.id, role=role, class_group=group, day="Monday",
                               start="09:00", end="10:00", room="QA", lecturer_id=lecturer.id)
        db.add(meeting); db.flush()
        db.merge(TeachingRuleVersion(meeting_id=meeting.id, course_id=cs101.id, effective_date=term.start_date,
                                     slot={"day": "Monday", "start": "09:00", "end": "10:00", "room": "QA", "role": role, "class_group": group}))
    people = {n: Student(name=n, student_code=c) for c, n in (("ST2000001", "Ali Hassan"), ("ST2000002", "Ben Lim"),
                                                               ("ST2000003", "Chen Wei"), ("ST2000004", "Dana Raj"))}
    db.add_all(people.values()); db.flush()
    for n, group in (("Ali Hassan", "G1"), ("Ben Lim", "G1"), ("Chen Wei", "G2"), ("Dana Raj", "G2")):
        db.add(Enrolment(student_id=people[n].id, course_id=cs101.id, class_group=group))
    sessions = {}
    for key, group, days, hours in (("s1", "All", 10, 2), ("s2", "G1", 1, 1), ("s3", "G2", 9, 2)):
        start = at(days)
        sessions[key] = ClassSession(course_id=cs101.id, class_group=group, status="completed", is_open=False,
                                     scheduled_start=start, scheduled_end=start + timedelta(hours=hours))
        db.add(sessions[key])
    db.flush()
    for n, key, status in (("Ali Hassan", "s1", "present"), ("Ali Hassan", "s2", "absent"), ("Ben Lim", "s1", "present"),
                           ("Ben Lim", "s2", "present"), ("Chen Wei", "s1", "mc_approved"), ("Chen Wei", "s3", "absent"),
                           ("Dana Raj", "s1", "present"), ("Dana Raj", "s3", "present")):
        db.add(AttendanceRecord(student_id=people[n].id, session_id=sessions[key].id, status=status))
    db.commit()

FIXTURE.write_text(json.dumps({"synthetic_only": True, "database": name, "api": f"http://127.0.0.1:{PORT}", "password": PASSWORD,
                               "lecturer": "T900201", "tutor": "T900202", "calls": str(CALLS), "trace": str(TRACE)}), encoding="utf-8")

# The one stand-in. Plans are keyed by phrases of the (already masked) question; "trending" simulates an outage.
SCRIPT = (("struggling", {"intent": "students_by_attendance", "course": "CS101", "threshold": 80, "op": "lt"}),
          ("doing ok", {"intent": "student_attendance", "student": "STUDENT_1"}),
          ("for g2", {"intent": "attendance_statistics", "course": "CS101", "group": "G2"}),  # a group the tutor does not teach
          ("trending", None))


class ScriptedPlanner:
    model = "qa/e2e-scripted-planner"

    async def complete(self, system, user):
        question = user.split("<question>\n", 1)[1].rsplit("\n</question>", 1)[0].casefold()
        with CALLS.open("a", encoding="utf-8") as calls:
            calls.write(json.dumps({"app_system_prompt": system == SYSTEM_PROMPT, "user": user}) + "\n")
        for phrase, plan in SCRIPT:
            if phrase in question:
                if plan is None:
                    raise PlannerError("provider_error", 503)
                return Completion(json.dumps(plan), 120, 24)
        return Completion(json.dumps({"intent": "unsupported"}), 120, 6)


from main import app  # noqa: E402
from routers import llm  # noqa: E402

llm.planner = ScriptedPlanner()
trace_file = logging.FileHandler(TRACE, encoding="utf-8")
trace_file.setFormatter(logging.Formatter("%(message)s"))
logging.getLogger("ai_trace").addHandler(trace_file)
logging.getLogger("ai_trace").setLevel(logging.INFO)


@app.get("/qa/environment")
def qa_environment():
    return {"database": name, "synthetic_only": True, "fixture": "ai_assistant_e2e"}


if __name__ == "__main__":
    import uvicorn
    print(f"AI E2E backend on {PORT} using {name}", flush=True)
    uvicorn.run(app, host="127.0.0.1", port=PORT, log_level="warning")
