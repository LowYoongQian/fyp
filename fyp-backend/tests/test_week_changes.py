"""Read-only timetable exceptions against the isolated PostgreSQL route fixture."""
from datetime import datetime, time, timedelta
from uuid import uuid4

import pytest

from db.models import AcademicSemester, ClassMeeting, ClassSession, Course, CourseStaffAssignment, Enrolment, Lecturer, Programme, Student, User
from domain.account_security import new_session
from test_postgres_routes import pg, qa_engine
from utils.security import create_access_token
from utils.timeutil import campus_now, iso_utc, local_offset


@pytest.fixture
def timetable(pg):
    db, client, headers = pg
    now = campus_now().date()
    monday = now - timedelta(days=now.weekday())
    programme = Programme(code="WEEK", name="Timetable QA")
    other = Programme(code="OTHER", name="Unrelated programme")
    db.add_all([programme, other])
    db.flush()
    term = AcademicSemester(programme_id=programme.id, name="Current", operational=True,
                            start_date=monday - timedelta(days=5), end_date=monday + timedelta(days=10))
    blocked = AcademicSemester(programme_id=programme.id, name="Upcoming", operational=None,
                               start_date=monday + timedelta(days=14), end_date=monday + timedelta(days=62))
    foreign = AcademicSemester(programme_id=other.id, name="Other term", operational=True,
                               start_date=term.start_date, end_date=term.end_date)
    db.add_all([term, blocked, foreign])
    db.flush()

    def account(role, key):
        user = User(email=f"{key}@test.invalid", role=role, password_hash="unused")
        db.add(user)
        db.flush()
        auth = new_session(db, user, "Synthetic timetable")
        headers[key] = {"Authorization": "Bearer " + create_access_token({"user_id": user.id, "sid": auth.id})}
        return user.id

    tutor = Lecturer(user_id=account("lecturer", "tutor"), name="Tutor", staff_id="T100001", role="Tutor")
    practical = Lecturer(user_id=account("lecturer", "practical"), name="Practical", staff_id="T100002", role="Practical")
    g1 = Student(user_id=account("student", "g1"), name="G1", student_code="ST1000001", programme_id=programme.id)
    g2 = Student(user_id=account("student", "g2"), name="G2", student_code="ST1000002", programme_id=programme.id)
    db.add_all([tutor, practical, g1, g2])
    db.flush()
    course = Course(course_code="WEEK101", course_name="Example course", programme_id=programme.id, semester_id=term.id, lecturer_id=practical.id)
    unrelated = Course(course_code="WEEK102", course_name="Unrelated course", programme_id=programme.id, semester_id=term.id)
    db.add_all([course, unrelated])
    db.flush()
    db.add_all([
        Enrolment(course_id=course.id, student_id=g1.id, class_group="G1"),
        Enrolment(course_id=course.id, student_id=g2.id, class_group="G2"),
        CourseStaffAssignment(course_id=course.id, lecturer_id=tutor.id, role="Tutor"),
    ])

    def slot(course_id, lecturer_id, role, group):
        row = ClassMeeting(course_id=course_id, lecturer_id=lecturer_id, role=role, class_group=group,
                           meeting_key=uuid4().hex, day="Monday", start="10:00", end="11:00", room="Original room")
        db.add(row)
        db.flush()
        return row

    tutorial = slot(course.id, tutor.id, "Tutor", "G1")
    lab = slot(course.id, practical.id, "Practical", "G1")
    lecture = slot(course.id, practical.id, "Lecture", None)
    unrelated_slot = slot(unrelated.id, tutor.id, "Tutor", "G1")

    def session(day, hour, minute=0, *, meeting=None, parent=None, status="cancelled", group="G1", room="Original room"):
        start = datetime.combine(day, time(hour, minute)) - local_offset()
        row = ClassSession(course_id=meeting.course_id if meeting else parent.course_id,
                           meeting_id=meeting.id if meeting else None, replacement_for_session_id=parent.id if parent else None,
                           class_group=group, status=status, is_open=False, scheduled_start=start,
                           scheduled_end=start + timedelta(hours=1), room=room)
        db.add(row)
        db.flush()
        return row

    original = session(monday, 10, meeting=tutorial)
    all_groups = session(monday, 12, meeting=lecture, group="All")
    lab_cancelled = session(monday, 15, meeting=lab)
    session(monday, 10, meeting=unrelated_slot)
    session(monday + timedelta(days=1), 10, meeting=tutorial, status="scheduled")
    cancelled_replacement = session(monday + timedelta(days=2), 14, parent=original, room="Withdrawn room")
    after_midnight = session(monday + timedelta(days=6), 23, 30, parent=cancelled_replacement,
                             status="scheduled", room="Overnight room")
    next_monday = session(monday + timedelta(days=7), 0, parent=lab_cancelled, status="scheduled", room="Next Monday")
    before_term = session(term.start_date - timedelta(days=1), 23, 59, meeting=tutorial)
    on_first_day = session(term.start_date, 0, meeting=tutorial)
    on_last_day = session(term.end_date, 23, meeting=tutorial)
    after_term = session(term.end_date + timedelta(days=1), 0, meeting=tutorial)
    db.commit()

    def fetch(role, week=monday, semester=term.id):
        params = {"week_start": str(week)}
        if semester is not None:
            params["semester_id"] = semester
        return client.get("/timetable/week-changes", params=params, headers=headers.get(role, {}))

    return fetch, monday, {
        "original": original, "all": all_groups, "lab": lab_cancelled, "cancelled_replacement": cancelled_replacement,
        "overnight": after_midnight, "next_monday": next_monday, "blocked": blocked.id, "foreign": foreign.id,
        "term": term.id, "term_edges": (before_term, on_first_day, on_last_day, after_term),
    }


def test_student_scope_and_replacement_chain(timetable):
    fetch, _, data = timetable
    response = fetch("g1")
    assert response.status_code == 200, response.text
    rows = response.json()
    assert [row["session_id"] for row in rows] == [
        data[key].id for key in ("original", "all", "lab", "cancelled_replacement", "overnight")
    ]
    original, _, _, withdrawn, replacement = rows
    assert original["status"] == "cancelled" and original["start"] == iso_utc(data["original"].scheduled_start)
    assert original["replaces_session_id"] is None
    assert withdrawn["status"] == "cancelled" and withdrawn["replaces_session_id"] == original["session_id"]
    assert replacement["status"] == "scheduled" and replacement["replaces_session_id"] == withdrawn["session_id"]
    assert replacement["room"] == "Overnight room" and replacement["role"] == "Tutor"
    assert original["meeting_id"] == withdrawn["meeting_id"] == replacement["meeting_id"]
    assert replacement["semester"]["id"] == data["term"]
    assert fetch("g1", semester=None).json() == rows
    assert [row["session_id"] for row in fetch("g2").json()] == [data["all"].id]


def test_staff_ownership_follows_the_meeting_not_the_course_or_group(timetable):
    fetch, _, data = timetable
    # The practical teacher also owns the course and teaches the same group.
    assert [row["session_id"] for row in fetch("practical").json()] == [data["all"].id, data["lab"].id]
    assert [row["session_id"] for row in fetch("tutor").json()] == [
        data[key].id for key in ("original", "cancelled_replacement", "overnight")
    ]


def test_malaysia_week_and_partial_semester_boundaries(timetable):
    fetch, monday, data = timetable
    last = fetch("g1").json()[-1]
    assert last["start"] == f"{monday + timedelta(days=6)}T15:30:00Z"
    assert last["end"] == f"{monday + timedelta(days=6)}T16:30:00Z"
    following = fetch("g1", week=monday + timedelta(days=7)).json()
    _, first_day, last_day, _ = data["term_edges"]
    assert [row["session_id"] for row in following] == [data["next_monday"].id, last_day.id]
    assert following[0]["start"] == f"{monday + timedelta(days=6)}T16:00:00Z"
    assert [row["session_id"] for row in fetch("g1", week=monday - timedelta(days=7)).json()] == [first_day.id]
    assert fetch("g1", week=monday + timedelta(days=21)).json() == []


def test_refuses_invalid_dates_and_unauthorized_scopes(timetable):
    fetch, monday, data = timetable
    assert fetch("anonymous").status_code == 401
    assert fetch("admin").status_code == 403
    assert fetch("tutor", semester=None).status_code == 422
    assert fetch("g1", semester=data["foreign"]).status_code == 404
    assert fetch("g1", semester=data["blocked"]).status_code == 403
    for invalid in (monday + timedelta(days=1), "not-a-date", "0001-01-01", "9999-12-27"):
        assert fetch("g1", week=invalid).status_code == 422


def test_repeated_reads_do_not_write_and_are_not_cached(timetable, pg):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from sqlalchemy import event
    from db.database import get_db
    from main import ETagMiddleware
    from routers import academic_calendar

    db, _, headers = pg
    _, monday, _ = timetable
    app = FastAPI()
    app.include_router(academic_calendar.router)
    app.dependency_overrides[get_db] = lambda: db
    app.add_middleware(ETagMiddleware)
    client = TestClient(app)
    url = f"/timetable/week-changes?week_start={monday}"
    writes = []

    def record_write(conn, cursor, statement, parameters, context, executemany):
        if statement.lstrip().split()[0].upper() not in {"SELECT", "SAVEPOINT", "RELEASE"}:
            writes.append(statement)

    with db.no_autoflush:
        connection = db.connection()
        event.listen(connection, "before_cursor_execute", record_write)
        try:
            first = client.get(url, headers=headers["g1"])
            assert first.status_code == 200
            assert first.headers["Cache-Control"] == "no-store"
            assert client.get(url, headers=headers["g1"]).json() == first.json()
        finally:
            event.remove(connection, "before_cursor_execute", record_write)
    assert writes == []
