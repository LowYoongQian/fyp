"""Acceptance tests for the owner-approved finalized business rules (docs/FINAL_QA/FINALIZED_BUSINESS_RULES.md, 2026-12-02).

Why these matter: medical leave carries health data and rewrites attendance across courses; correction approval and
class actions change attendance records and the rate denominator. Each test states the rule it protects (rule IDs in
the docstrings), so a failure means a business rule broke, not that an implementation detail moved.
Cast: Lee = Lecture, Tan = G1 Tutor, Wong = G2 Practical, Owen = course owner with no meeting, Amy = admin;
Bea = G1 student, Ali = G2 student (also in a second course). Synthetic data only, fresh qa_migration_* database only.

Run (repository root, synthetic QA stack started with `python qa/run.py start`; a new migrated qa_migration_* DB each run):
  fyp-backend/.venv/Scripts/python.exe -c "import sys,subprocess; sys.path.insert(0,'qa'); from common import BACKEND,new_database,safe_env; e=safe_env(); new_database(e); e['FYP_QA_MIGRATED_URL']=e['DATABASE_URL']; sys.exit(subprocess.run([sys.executable,'-m','pytest','tests/test_finalized_business_rules.py','-q'],cwd=BACKEND,env=e).returncode)"
"""
import os
import re
import struct
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, time, timedelta
from queue import Queue
from threading import Event
from time import monotonic, sleep
from urllib.parse import urlsplit
from uuid import uuid4

_url = urlsplit(os.environ.get('DATABASE_URL', ''))
_standalone = _url.port == 55432 and _url.path == '/fyp_qa'
if _url.hostname != '127.0.0.1' or not (
    _standalone or (_url.port == 56422 and re.fullmatch(r'/qa_migration_[0-9a-f]{12}', _url.path))
):
    raise RuntimeError('Run only on a fresh synthetic database (see the module docstring)')

import pytest  # noqa: E402
from fastapi import FastAPI, Request  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import text  # noqa: E402

from db.database import SessionLocal, get_db  # noqa: E402
from db.models import (AcademicSemester, AttendanceRecord, AttendanceRequest, ClassMeeting, ClassSession, Course,  # noqa: E402
                       CourseStaffAssignment, Enrolment, FaceEmbedding, Lecturer, Programme, Student, TeachingRuleVersion, User,
                       UserNotification)
from routers import admin_attendance, admin_reports, attendance_features, medical_leave, sessions, students  # noqa: E402
from utils.timeutil import campus_now, local_offset, utcnow  # noqa: E402

DAYS = ['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday']


@pytest.fixture(scope='session')
def verify_standalone_database():
    if _standalone:
        with SessionLocal() as db:
            marker = db.scalar(text("SELECT shobj_description(oid, 'pg_database') FROM pg_database WHERE datname=current_database()"))
            assert marker == 'FYP R1-R4 DEVELOPER REGRESSION ONLY'


def _user(db, role, marker, name):
    account = User(email=f'fbr-{name.lower()}-{marker}@test.invalid', password_hash='unused', role=role, status='Active')
    db.add(account)
    db.flush()
    return account


@pytest.fixture
def world(verify_standalone_database):
    marker = uuid4().hex[:7]
    with SessionLocal.begin() as db:
        programme = Programme(name=f'FBR {marker}', code=f'F{marker}')
        db.add(programme)
        db.flush()
        today = campus_now().date()
        monday = today - timedelta(days=today.weekday())
        term = AcademicSemester(operational=True, programme_id=programme.id, name=f'FBR term {marker}', start_date=monday - timedelta(days=7),
                                end_date=monday + timedelta(days=27))
        db.add(term)
        db.flush()
        staff = {}
        for name in ('Lee', 'Tan', 'Wong', 'Owen'):
            account = _user(db, 'lecturer', marker, name)
            teacher = Lecturer(user_id=account.id, name=f'FBR {name}', staff_id=f'T{uuid4().int % 1000000:06d}')
            db.add(teacher)
            db.flush()
            staff[name] = (account.id, teacher.id)
        admin = _user(db, 'admin', marker, 'Amy').id
        students = {}
        for name in ('Bea', 'Ali'):
            account = _user(db, 'student', marker, name)
            student = Student(user_id=account.id, name=f'FBR {name}', student_code=f'ST{uuid4().int % 10000000:07d}')
            db.add(student)
            db.flush()
            students[name] = (account.id, student.id)
        courses, meetings = [], {}
        weekday = DAYS[today.weekday()]
        for index in range(2):
            course = Course(course_code=f'FB{index}{marker.upper()}', course_name=f'FBR course {index}',
                            programme_id=programme.id, lecturer_id=staff['Owen'][1], semester_id=term.id)
            db.add(course)
            db.flush()
            courses.append(course.id)
            plan = [('Lecture', None, 'Lee')] if index else [('Lecture', None, 'Lee'), ('Tutor', 'G1', 'Tan'), ('Practical', 'G2', 'Wong')]
            for role, group, who in plan:
                db.add(CourseStaffAssignment(course_id=course.id, lecturer_id=staff[who][1], role=role))
                meeting = ClassMeeting(course_id=course.id, meeting_key=f'{marker}-{index}-{role}', day=weekday, start='09:00',
                                       end='10:00', room='FBR', lecturer_id=staff[who][1], role=role, class_group=group)
                db.add(meeting)
                db.flush()
                meetings[(index, role)] = meeting.id
            db.query(TeachingRuleVersion).filter_by(course_id=course.id).update({'effective_date': term.start_date})
            db.execute(text('UPDATE courses SET plan_recorded_from = :day WHERE id = :id'), {'day': term.start_date, 'id': course.id})
        db.add(Enrolment(course_id=courses[0], student_id=students['Bea'][1], class_group='G1'))
        db.add(Enrolment(course_id=courses[0], student_id=students['Ali'][1], class_group='G2'))
        db.add(Enrolment(course_id=courses[1], student_id=students['Ali'][1], class_group='G2'))
        programme_id = programme.id
    return dict(programme=programme_id, courses=courses, meetings=meetings, staff=staff, admin=admin, students=students,
                today=today)


@pytest.fixture
def client():
    app = FastAPI()
    for module in (sessions, attendance_features, admin_attendance, admin_reports, medical_leave, students):
        app.include_router(module.router)
    with TestClient(app) as test_client:
        yield test_client


def bearer(user_id):
    from domain.account_security import new_session
    from utils.security import create_access_token
    with SessionLocal.begin() as db:
        user = db.get(User, user_id)
        return {'Authorization': 'Bearer ' + create_access_token({'user_id': user.id, 'sid': new_session(db, user, 'FBR').id})}


def as_staff(w, name):
    return bearer(w['staff'][name][0])


def make_class(w, role, status='completed', course=0, start=None, group=None):
    """A class of one meeting. start defaults to three hours ago (already finished)."""
    with SessionLocal.begin() as db:
        start = start or utcnow() - timedelta(hours=3)
        group = group or {'Lecture': 'All', 'Tutor': 'G1', 'Practical': 'G2'}[role]
        row = ClassSession(meeting_id=w['meetings'][(course, role)], course_id=w['courses'][course], class_group=group,
                           status=status, is_open=status == 'open', scheduled_start=start, scheduled_end=start + timedelta(hours=1),
                           opened_at=start if status in ('open', 'completed') else None,
                           closed_at=start + timedelta(hours=1) if status == 'completed' else None)
        db.add(row)
        db.flush()
        return row.id


def status_of(session_id):
    with SessionLocal() as db:
        return db.get(ClassSession, session_id).status


def record(session_id, student_id):
    with SessionLocal() as db:
        row = db.query(AttendanceRecord).filter_by(session_id=session_id, student_id=student_id).first()
        return row.status if row else None


@pytest.mark.parametrize('writer', ['staff', 'admin', 'correction'])
@pytest.mark.parametrize('first', ['leave', 'present'])
@pytest.mark.parametrize('initial', ['absent', None])
def test_r1_leave_and_present_serialize(world, client, writer, first, initial):
    _race_leave_and_present(world, client, writer, first, initial, legacy=False)


@pytest.mark.parametrize('first', ['leave', 'present'])
def test_r1_legacy_leave_and_staff_edit_serialize(world, client, first):
    _race_leave_and_present(world, client, 'staff', first, 'absent', legacy=True)


def _race_leave_and_present(world, client, writer, first, initial, *, legacy):
    """The first transaction wins according to ML-6 / AM-3, including the first attendance row."""
    start = datetime.combine(world['today'], time(9)) - local_offset()
    target = make_class(world, 'Practical', start=start)
    other = make_class(world, 'Lecture', course=1, start=start)
    student_id = world['students']['Ali'][1]
    with SessionLocal.begin() as db:
        if initial:
            db.add(AttendanceRecord(session_id=target, student_id=student_id, status=initial))
        leave = AttendanceRequest(student_id=student_id, request_type='leave', status='pending',
                                  course_id=world['courses'][0] if legacy else None,
                                  start_date=world['today'], end_date=world['today'], reason='Synthetic leave',
                                  proof_path='synthetic.pdf')
        db.add(leave)
        if writer == 'correction':
            correction = AttendanceRequest(student_id=student_id, course_id=world['courses'][0], session_id=target,
                                           request_type='correction', status='pending', reason='Synthetic correction')
            db.add(correction)
        db.flush()
        leave_id = leave.id
        correction_id = correction.id if writer == 'correction' else None

    admin = bearer(world['admin'])
    staff = as_staff(world, 'Wong')
    committed = Event()
    ready = Event()
    waiting_pid = Queue()

    def controlled_db(request: Request):
        with SessionLocal() as db:
            db.execute(text("SET LOCAL statement_timeout = '12s'"))
            if request.headers.get('x-race-order') == 'first':
                commit = db.commit

                def pause_commit():
                    db.flush()
                    ready.set()
                    assert committed.wait(10), 'Timed out waiting to release the first commit'
                    db.commit = commit
                    commit()

                db.commit = pause_commit
            else:
                waiting_pid.put(db.scalar(text('SELECT pg_backend_pid()')))
            yield db

    def send(action, order):
        if action == 'leave':
            return client.put(f'/admin/reports/mc/{leave_id}', json={'source': 'request', 'status': 'Approved'},
                              headers={**admin, 'x-race-order': order})
        if writer == 'correction':
            return client.patch(f'/lecturers/me/attendance-requests/{correction_id}', json={'status': 'approved'},
                                headers={**staff, 'x-race-order': order})
        if writer == 'admin':
            return client.put(f'/admin/attendance/{target}/{student_id}',
                              params={'programme_id': world['programme'], 'course_id': world['courses'][0]},
                              json={'status': 'present'}, headers={**admin, 'x-race-order': order})
        return client.put(f'/sessions/attendance/{target}/{student_id}', json={'status': 'present'},
                          headers={**staff, 'x-race-order': order})

    client.app.dependency_overrides[get_db] = controlled_db
    second = 'present' if first == 'leave' else 'leave'
    with ThreadPoolExecutor(max_workers=2) as pool:
        try:
            winner = pool.submit(send, first, 'first')
            assert ready.wait(8), winner.result().text
            contender = pool.submit(send, second, 'second')
            pid = waiting_pid.get(timeout=5)
            with SessionLocal() as observer:
                deadline = monotonic() + 5
                while not observer.scalar(text('SELECT pg_blocking_pids(:pid)'), {'pid': pid}):
                    assert monotonic() < deadline, 'Second writer never blocked on the first transaction'
                    sleep(0.01)
        finally:
            committed.set()
        first_response, second_response = winner.result(), contender.result()

    assert first_response.status_code == 200, first_response.text
    expected = 'leave' if first == 'leave' else 'present'
    assert record(target, student_id) == expected
    assert second_response.status_code == (409 if first == 'leave' else 200), second_response.text
    assert record(other, student_id) == (None if legacy else 'leave')
    with SessionLocal() as db:
        assert db.query(AttendanceRecord).filter_by(session_id=target, student_id=student_id).count() == 1
        assert db.get(AttendanceRequest, leave_id).status == 'approved'
        if correction_id:
            assert db.get(AttendanceRequest, correction_id).status == ('pending' if first == 'leave' else 'approved')


# ---------------------------------------------------------------- B1: class management (CM) and direct edits (AM)

def test_cm1_only_the_class_lecturer_cancels_opens_and_marks_held(world, client, monkeypatch):
    """CM-1: a G1 tutor must not cancel, open or resolve the G2 practical; its own lecturer can."""
    monkeypatch.setattr(sessions, '_notify_course_people', lambda *args: None)
    future = make_class(world, 'Practical', 'scheduled', start=utcnow() + timedelta(days=1))
    due = make_class(world, 'Practical', 'scheduled', start=utcnow() - timedelta(minutes=10))
    missed = make_class(world, 'Practical', 'needs_attention')
    tan, wong = as_staff(world, 'Tan'), as_staff(world, 'Wong')
    assert client.post(f'/sessions/{future}/cancel', json={'reason': 'Probe'}, headers=tan).status_code == 403
    assert client.post(f'/sessions/{due}/open', headers=tan).status_code == 403
    assert client.post(f'/sessions/{missed}/held', headers=tan).status_code == 403
    assert (status_of(future), status_of(due), status_of(missed)) == ('scheduled', 'scheduled', 'needs_attention')
    assert client.post(f'/sessions/{future}/cancel', json={'reason': 'Ill'}, headers=wong).status_code == 200
    assert client.post(f'/sessions/{due}/open', headers=wong).status_code == 200
    assert client.post(f'/sessions/{missed}/held', headers=wong).status_code == 200


def test_cm2_a_lecture_assignment_does_not_cover_tutorials_and_vice_versa(world, client, monkeypatch):
    """CM-1/CR-2: class type matters: the Lecture lecturer cannot cancel the tutorial, the tutor cannot cancel the Lecture."""
    monkeypatch.setattr(sessions, '_notify_course_people', lambda *args: None)
    lecture = make_class(world, 'Lecture', 'scheduled', start=utcnow() + timedelta(days=1))
    tutorial = make_class(world, 'Tutor', 'scheduled', start=utcnow() + timedelta(days=1))
    assert client.post(f'/sessions/{lecture}/cancel', json={'reason': 'Probe'}, headers=as_staff(world, 'Tan')).status_code == 403
    assert client.post(f'/sessions/{tutorial}/cancel', json={'reason': 'Probe'}, headers=as_staff(world, 'Lee')).status_code == 403
    assert client.post(f'/sessions/{lecture}/cancel', json={'reason': 'Trip'}, headers=as_staff(world, 'Lee')).status_code == 200


def test_cm3_staff_with_several_assignments_act_on_all_of_them(world, client, monkeypatch):
    """CM-2: Lee teaches the Lecture in both courses and keeps both."""
    monkeypatch.setattr(sessions, '_notify_course_people', lambda *args: None)
    first = make_class(world, 'Lecture', 'scheduled', start=utcnow() + timedelta(days=1))
    second = make_class(world, 'Lecture', 'scheduled', course=1, start=utcnow() + timedelta(days=1))
    lee = as_staff(world, 'Lee')
    assert client.post(f'/sessions/{first}/cancel', json={'reason': 'Trip'}, headers=lee).status_code == 200
    assert client.post(f'/sessions/{second}/cancel', json={'reason': 'Trip'}, headers=lee).status_code == 200


def test_cm4_owner_without_a_meeting_has_no_class_actions(world, client):
    """CM-1 + D6: course ownership alone is not a teaching assignment."""
    missed = make_class(world, 'Practical', 'needs_attention')
    owen = as_staff(world, 'Owen')
    assert client.post(f'/sessions/{missed}/held', headers=owen).status_code == 403
    assert client.get('/sessions/needs-attention', headers=owen).json() == []


def test_cm5_lists_offer_only_own_classes_and_replacements_follow_the_original(world, client, monkeypatch):
    """CM-5 + CM-1: To review / Today show only classes the person may act on; a replacement belongs to the original's lecturer."""
    monkeypatch.setattr(sessions, '_notify_course_people', lambda *args: None)
    missed = make_class(world, 'Practical', 'needs_attention')
    assert missed in {row['id'] for row in client.get('/sessions/needs-attention', headers=as_staff(world, 'Wong')).json()}
    assert missed not in {row['id'] for row in client.get('/sessions/needs-attention', headers=as_staff(world, 'Tan')).json()}
    assert missed not in {row['id'] for row in client.get('/sessions/needs-attention', headers=as_staff(world, 'Lee')).json()}
    cancelled = make_class(world, 'Practical', 'cancelled', start=utcnow() - timedelta(days=1))
    start = datetime.combine(world['today'], time(15)) - local_offset()
    body = {'scheduled_start': start.isoformat(), 'scheduled_end': (start + timedelta(hours=1)).isoformat(), 'room': 'R2'}
    assert client.post(f'/sessions/{cancelled}/replacement', json=body, headers=as_staff(world, 'Tan')).status_code == 403
    reply = client.post(f'/sessions/{cancelled}/replacement', json=body, headers=as_staff(world, 'Wong'))
    assert reply.status_code == 201, reply.text
    replacement = reply.json()['id']
    assert replacement in {row['id'] for row in client.get('/sessions/today', headers=as_staff(world, 'Wong')).json()}
    assert replacement not in {row['id'] for row in client.get('/sessions/today', headers=as_staff(world, 'Tan')).json()}


def test_cm6_admin_class_management_is_unchanged(world, client, monkeypatch):
    """CM-4."""
    monkeypatch.setattr(sessions, '_notify_course_people', lambda *args: None)
    monkeypatch.setattr(sessions, '_audit_class_action', lambda *args: None)
    future = make_class(world, 'Practical', 'scheduled', start=utcnow() + timedelta(days=1))
    missed = make_class(world, 'Tutor', 'needs_attention')
    amy = bearer(world['admin'])
    assert client.post(f'/sessions/{future}/cancel', json={'reason': 'Closure'}, headers=amy).status_code == 200
    assert client.post(f'/sessions/{missed}/held', headers=amy).status_code == 200


def test_cm1_opening_by_timetable_needs_the_meeting(world, client, monkeypatch):
    """CM-1 on POST /sessions/open (the timetable path): Tan may not open Wong's practical slot."""
    now_local = datetime.combine(world['today'], time(9, 30))
    monkeypatch.setattr(sessions, 'campus_now', lambda: now_local)
    body = {'course_id': world['courses'][0], 'class_group': 'G2', 'meeting_id': world['meetings'][(0, 'Practical')]}
    assert client.post('/sessions/open', json=body, headers=as_staff(world, 'Tan')).status_code == 403
    reply = client.post('/sessions/open', json=body, headers=as_staff(world, 'Wong'))
    assert reply.status_code == 201, reply.text


def test_am1_only_the_class_lecturer_edits_its_attendance(world, client):
    """AM-1: Lee may read the tutorial roster (read scope unchanged) but not edit it; the tutor can."""
    tutorial = make_class(world, 'Tutor')
    bea = world['students']['Bea'][1]
    lee, tan = as_staff(world, 'Lee'), as_staff(world, 'Tan')
    roster = client.get(f'/sessions/{tutorial}/attendance', headers=lee).json()['attendance_list']
    assert bea in {row['student_id'] for row in roster}
    assert client.put(f'/sessions/attendance/{tutorial}/{bea}', json={'status': 'present'}, headers=lee).status_code == 403
    assert record(tutorial, bea) is None
    assert client.put(f'/sessions/attendance/{tutorial}/{bea}', json={'status': 'present'}, headers=tan).status_code == 200
    assert record(tutorial, bea) == 'present'


@pytest.mark.parametrize('state', ['scheduled', 'needs_attention', 'cancelled'])
def test_am2_no_manual_edit_unless_open_or_completed(world, client, state):
    """AM-2 (FQA-07): staff and admin edits are refused before a class is held; nothing is written."""
    lesson = make_class(world, 'Tutor', state)
    bea = world['students']['Bea'][1]
    assert client.put(f'/sessions/attendance/{lesson}/{bea}', json={'status': 'absent'}, headers=as_staff(world, 'Tan')).status_code == 409
    params = {'programme_id': world['programme'], 'course_id': world['courses'][0]}
    reply = client.put(f'/admin/attendance/{lesson}/{bea}', params=params, json={'status': 'absent'}, headers=bearer(world['admin']))
    assert reply.status_code == 409, reply.text
    assert record(lesson, bea) is None


@pytest.mark.parametrize('state', ['open', 'completed'])
def test_am3_edit_allowed_on_open_and_completed_classes_for_staff_and_admin(world, client, state):
    """AM-2 positive path and admin direct attendance management preserved."""
    lesson = make_class(world, 'Tutor', state, start=utcnow() - timedelta(minutes=20) if state == 'open' else None)
    bea = world['students']['Bea'][1]
    assert client.put(f'/sessions/attendance/{lesson}/{bea}', json={'status': 'absent'}, headers=as_staff(world, 'Tan')).status_code == 200
    params = {'programme_id': world['programme'], 'course_id': world['courses'][0]}
    reply = client.put(f'/admin/attendance/{lesson}/{bea}', params=params, json={'status': 'present'}, headers=bearer(world['admin']))
    assert reply.status_code == 200, reply.text
    assert record(lesson, bea) == 'present'


# ---------------------------------------------------------------- B2: correction requests (CR) and their notices

def correction(w, session_id, student='Ali', course=0):
    with SessionLocal.begin() as db:
        row = AttendanceRequest(student_id=w['students'][student][1], course_id=w['courses'][course], session_id=session_id,
                                request_type='correction', reason='Synthetic offline recovery')
        db.add(row)
        db.flush()
        return row.id


def review(client, request_id, headers, decision='approved'):
    return client.patch(f'/lecturers/me/attendance-requests/{request_id}', json={'status': decision, 'note': ''}, headers=headers)


def listed(client, headers):
    return {row['id'] for row in client.get('/lecturers/me/attendance-requests?status=all', headers=headers).json()}


def test_cr1_only_the_practical_lecturer_sees_and_decides_its_correction(world, client):
    """CR-1/CR-2: Wong (G2 Practical) decides; Tan (other group) and Lee (Lecture covers students, not this class) cannot."""
    practical = make_class(world, 'Practical')
    request_id = correction(world, practical)
    for name in ('Tan', 'Lee', 'Owen'):
        assert request_id not in listed(client, as_staff(world, name))
        assert review(client, request_id, as_staff(world, name)).status_code == 403
    assert record(practical, world['students']['Ali'][1]) is None
    assert request_id in listed(client, as_staff(world, 'Wong'))
    assert review(client, request_id, as_staff(world, 'Wong')).status_code == 200
    assert record(practical, world['students']['Ali'][1]) == 'present'


def test_cr2_lecture_correction_belongs_to_the_lecture_lecturer(world, client):
    lecture = make_class(world, 'Lecture')
    request_id = correction(world, lecture, student='Bea')
    for name in ('Tan', 'Wong'):
        assert review(client, request_id, as_staff(world, name)).status_code == 403
    assert review(client, request_id, as_staff(world, 'Lee'), 'rejected').status_code == 200


def test_cr3_admin_cannot_review_corrections_by_any_route(world, client):
    """CR-3 (interpretation a): no admin correction review, including through the admin medical-leave endpoint."""
    practical = make_class(world, 'Practical')
    request_id = correction(world, practical)
    amy = bearer(world['admin'])
    assert client.get('/lecturers/me/attendance-requests?status=all', headers=amy).json() == []
    assert review(client, request_id, amy).status_code == 403
    for source in ('request', 'attendance'):
        reply = client.put(f'/admin/reports/mc/{request_id}', json={'status': 'Approved', 'source': source, 'reviewer_note': ''}, headers=amy)
        assert reply.status_code == 404, (source, reply.text)
    with SessionLocal() as db:
        assert db.get(AttendanceRequest, request_id).status == 'pending'
    assert record(practical, world['students']['Ali'][1]) is None


def test_cr4_offline_recovery_unchanged_and_notifies_only_the_class_lecturer(world, client):
    """CR-4 + §5: the offline path still creates one correction; only the responsible lecturer is told (no admins, no course staff)."""
    practical = make_class(world, 'Practical')
    ali = bearer(world['students']['Ali'][0])
    body = {'client_request_id': str(uuid4()), 'captured_at': utcnow().isoformat()}
    first = client.post(f'/students/me/offline-checkins/{practical}/reconcile', json=body, headers=ali).json()
    again = client.post(f'/students/me/offline-checkins/{practical}/reconcile', json=body, headers=ali).json()
    assert first['status'] == again['status'] == 'needs_review' and first['request_id'] == again['request_id']
    with SessionLocal() as db:
        told = {row.user_id for row in db.query(UserNotification).filter(
            UserNotification.dedupe_key == f"request:{first['request_id']}:submitted")}
    assert told == {world['staff']['Wong'][0]}


def test_cr5_approval_writes_only_on_open_or_completed_classes(world, client):
    """CR-5: approving a correction is a manual attendance change, so a cancelled class is refused and nothing is written."""
    cancelled = make_class(world, 'Practical', 'cancelled')
    request_id = correction(world, cancelled)
    assert review(client, request_id, as_staff(world, 'Wong')).status_code == 409
    with SessionLocal() as db:
        assert db.get(AttendanceRequest, request_id).status == 'pending'
    assert record(cancelled, world['students']['Ali'][1]) is None


def test_cr6_replacement_class_inherits_the_original_lecturer(world, client):
    original = make_class(world, 'Practical', 'cancelled', start=utcnow() - timedelta(days=2))
    with SessionLocal.begin() as db:
        start = utcnow() - timedelta(hours=5)
        replacement = ClassSession(course_id=world['courses'][0], class_group='G2', status='completed', is_open=False,
                                   scheduled_start=start, scheduled_end=start + timedelta(hours=1), opened_at=start,
                                   closed_at=start + timedelta(hours=1), replacement_for_session_id=original)
        db.add(replacement)
        db.flush()
        replacement_id = replacement.id
    request_id = correction(world, replacement_id)
    assert review(client, request_id, as_staff(world, 'Tan')).status_code == 403
    assert review(client, request_id, as_staff(world, 'Wong')).status_code == 200


def test_ml10_session_level_leave_requests_are_no_longer_accepted(world, client):
    """ML-10: leave goes through the medical leave form (admin-reviewed), never the staff correction route."""
    practical = make_class(world, 'Practical')
    reply = client.post('/students/me/attendance-requests', json={
        'course_id': world['courses'][0], 'session_id': practical, 'request_type': 'leave', 'reason': 'Synthetic sick day'},
        headers=bearer(world['students']['Ali'][0]))
    assert reply.status_code == 400


def notice(user_id, request_id, kind='attendance_request'):
    with SessionLocal.begin() as db:
        row = UserNotification(user_id=user_id, kind=kind, title='New attendance request', body='Synthetic',
                               dedupe_key=f'request:{request_id}:submitted', payload=f'{{"request_id": "{request_id}"}}')
        db.add(row)
        db.flush()
        return row.id


def inbox(client, headers):
    body = client.get('/notifications/inbox', headers=headers).json()
    return {item['id'] for item in body['items']}, body['unread_count']


def test_delivered_out_of_scope_notices_are_hidden_from_lists_counts_and_detail(world, client):
    """§5 / ML-2: old deliveries follow today's rule: a tutor's notice of another class's correction, a lecturer's medical-leave
    notice and an admin's correction notice disappear from the inbox, the unread count and the detail view (rows are kept)."""
    practical = make_class(world, 'Practical')
    request_id = correction(world, practical)
    with SessionLocal.begin() as db:
        leave = AttendanceRequest(student_id=world['students']['Ali'][1], course_id=world['courses'][0], request_type='leave',
                                  reason='Synthetic fever', start_date=world['today'], end_date=world['today'],
                                  proof_path=f'synthetic/{uuid4().hex}.pdf', proof_mime_type='application/pdf', proof_size=10)
        db.add(leave)
        db.flush()
        leave_id = leave.id
    hidden = {'Tan': notice(world['staff']['Tan'][0], request_id), 'Lee': notice(world['staff']['Lee'][0], leave_id),
              'Amy': notice(world['admin'], request_id)}
    kept = notice(world['staff']['Wong'][0], request_id)
    for name, notice_id in hidden.items():
        headers = bearer(world['admin']) if name == 'Amy' else as_staff(world, name)
        items, unread = inbox(client, headers)
        assert notice_id not in items and unread == 0, name
        assert client.get(f'/notifications/{notice_id}/detail', headers=headers).status_code in (403, 404), name
    items, unread = inbox(client, as_staff(world, 'Wong'))
    assert kept in items and unread == 1
    detail = client.get(f'/notifications/{kept}/detail', headers=as_staff(world, 'Wong'))
    assert detail.status_code == 200 and detail.json()['item']['id'] == request_id
    with SessionLocal() as db:
        assert db.query(UserNotification).filter(UserNotification.id.in_(list(hidden.values()))).count() == 3


# ---------------------------------------------------------------- B3: date-based medical leave (ML)

def at(day, hour=9):
    return datetime.combine(day, time(hour)) - local_offset()


def leave(w, day_from, day_to, course=None, status='pending', student='Ali'):
    """course=None: a date-based application (every course); an index: a legacy course-specific one."""
    with SessionLocal.begin() as db:
        row = AttendanceRequest(student_id=w['students'][student][1], course_id=None if course is None else w['courses'][course],
                                request_type='leave', reason='Synthetic medical reason (fever)', start_date=day_from,
                                end_date=day_to, proof_path=f'synthetic/{uuid4().hex}.pdf', proof_mime_type='application/pdf',
                                proof_size=10, status=status, reviewer_user_id=w['admin'] if status != 'pending' else None,
                                reviewed_at=utcnow() if status != 'pending' else None)
        db.add(row)
        db.flush()
        return row.id


def mark(session_id, student_id, status, method='face+wifi'):
    with SessionLocal.begin() as db:
        db.add(AttendanceRecord(session_id=session_id, student_id=student_id, status=status, method=method, marked_at=utcnow()))


def admin_decide(client, w, request_id, decision='Approved'):
    return client.put(f'/admin/reports/mc/{request_id}', json={'status': decision, 'source': 'request', 'reviewer_note': ''},
                      headers=bearer(w['admin']))


def apply_leave(session_id):
    from domain.medical_leave import apply_approved_medical_leave
    with SessionLocal.begin() as db:
        apply_approved_medical_leave(db, db.get(ClassSession, session_id))


@pytest.fixture
def week(world):
    """Ali's classes on 'day' (yesterday, campus date) in both courses, plus one outside the period."""
    day = world['today'] - timedelta(days=1)
    ali, bea = world['students']['Ali'][1], world['students']['Bea'][1]
    c = dict(day=day, ali=ali, bea=bea,
             practical=make_class(world, 'Practical', start=at(day, 9)),
             lecture=make_class(world, 'Lecture', start=at(day, 11)),
             tutorial=make_class(world, 'Tutor', start=at(day, 13)),
             other_lecture=make_class(world, 'Lecture', course=1, start=at(day, 9)),
             marked_absent=make_class(world, 'Lecture', course=1, start=at(day, 14)),
             cancelled=make_class(world, 'Lecture', 'cancelled', course=1, start=at(day, 16)),
             review=make_class(world, 'Lecture', 'needs_attention', course=1, start=at(day, 18)),
             outside=make_class(world, 'Practical', start=at(day - timedelta(days=3), 9)))
    mark(c['lecture'], ali, 'present')
    mark(c['marked_absent'], ali, 'absent', method=f"staff_override:{world['staff']['Lee'][0]}")
    return c


def test_ml1_date_based_approval_covers_every_course_and_preserves_present(world, client, week):
    """ML-4/5/6 (+ interpretation b): one approval credits every eligible class in both courses; present stays present;
    a staff-marked absent becomes leave; other groups' classes, cancelled, needs-review and out-of-period classes are untouched."""
    ali = week['ali']
    request_id = leave(world, week['day'], week['day'])
    assert admin_decide(client, world, request_id).status_code == 200
    assert record(week['practical'], ali) == 'leave'
    assert record(week['other_lecture'], ali) == 'leave'
    assert record(week['marked_absent'], ali) == 'leave'
    assert record(week['lecture'], ali) == 'present'
    for untouched in ('tutorial', 'cancelled', 'review', 'outside'):
        assert record(week[untouched], ali) is None, untouched
    assert record(week['practical'], week['bea']) is None


def test_ml2_classes_completing_later_get_the_approved_leave(world, client, week):
    """ML-5: the needs-review class in the period becomes leave when its own lecturer marks it held."""
    monkeypatch_free = leave(world, week['day'], week['day'], status='approved')
    assert monkeypatch_free
    assert client.post(f"/sessions/{week['review']}/held", headers=as_staff(world, 'Lee')).status_code == 200
    assert record(week['review'], week['ali']) == 'leave'


def test_ml2_background_sync_applies_date_based_leave_before_end_of_day_absences(world, week, monkeypatch):
    """ML-5: auto-close + 23:59 absence marking still credit approved leave first, now for date-based applications too."""
    from domain import session_sync
    leave(world, week['day'], week['day'], status='approved')
    with SessionLocal.begin() as db:
        lesson = db.get(ClassSession, week['review'])
        lesson.status, lesson.is_open, lesson.opened_at = 'open', True, lesson.scheduled_start
    monkeypatch.setattr(session_sync, 'calculate_schedule', lambda *args, **kwargs: {})
    with SessionLocal() as db:
        session_sync._sync_class_sessions_now(db)
    assert status_of(week['review']) == 'completed'
    assert record(week['review'], week['ali']) == 'leave'


def test_ml3_legacy_approved_course_leave_never_expands(world, week):
    """ML-9: an old course-specific approval keeps crediting only its own course."""
    leave(world, week['day'], week['day'], course=0, status='approved')
    for session_id in (week['practical'], week['other_lecture'], week['marked_absent']):
        apply_leave(session_id)
    assert record(week['practical'], week['ali']) == 'leave'
    assert record(week['other_lecture'], week['ali']) is None
    assert record(week['marked_absent'], week['ali']) == 'absent'


def test_ml4_legacy_pending_course_leave_approved_later_stays_course_specific(world, client, week):
    request_id = leave(world, week['day'], week['day'], course=0)
    assert admin_decide(client, world, request_id).status_code == 200
    assert record(week['practical'], week['ali']) == 'leave'
    assert record(week['other_lecture'], week['ali']) is None
    assert record(week['marked_absent'], week['ali']) == 'absent'


def test_ml5_pending_and_rejected_applications_never_change_attendance(world, client, week):
    pending = leave(world, week['day'], week['day'])
    rejected = leave(world, week['day'], week['day'])
    assert admin_decide(client, world, rejected, 'Rejected').status_code == 200
    for session_id in (week['practical'], week['other_lecture']):
        apply_leave(session_id)
        assert record(session_id, week['ali']) is None
    assert record(week['marked_absent'], week['ali']) == 'absent'
    with SessionLocal() as db:
        assert db.get(AttendanceRequest, pending).status == 'pending'


def test_ml6_second_decision_is_refused_and_overlaps_write_one_record(world, client, week):
    """Duplicate prevention: a decided application cannot be decided again; overlapping legacy + date-based approvals
    still leave exactly one record per class."""
    legacy = leave(world, week['day'], week['day'], course=0)
    dated = leave(world, week['day'], week['day'])
    assert admin_decide(client, world, legacy).status_code == 200
    assert admin_decide(client, world, dated).status_code == 200
    assert admin_decide(client, world, dated, 'Rejected').status_code == 409
    with SessionLocal() as db:
        assert db.query(AttendanceRecord).filter_by(session_id=week['practical'], student_id=week['ali']).count() == 1


def test_ml7_partial_failure_rolls_back_the_whole_approval(world, week, monkeypatch):
    """Atomicity: if crediting fails midway, the application stays pending and no class was changed."""
    from domain import medical_leave as ml
    request_id = leave(world, week['day'], week['day'])
    real, calls = ml._credit_leave, []

    def flaky(db, request, session):
        calls.append(session.id)
        if len(calls) == 2:
            raise RuntimeError('synthetic failure')
        return real(db, request, session)
    monkeypatch.setattr(ml, '_credit_leave', flaky)
    app = FastAPI()
    app.include_router(admin_reports.router)
    with TestClient(app, raise_server_exceptions=False) as failing:
        assert admin_decide(failing, world, request_id).status_code == 500
    assert len(calls) >= 2
    with SessionLocal() as db:
        assert db.get(AttendanceRequest, request_id).status == 'pending'
        assert db.query(AttendanceRecord).filter_by(student_id=week['ali'], status='leave').count() == 0
    monkeypatch.setattr(ml, '_credit_leave', real)
    with TestClient(app) as retry:
        assert admin_decide(retry, world, request_id).status_code == 200   # a retry after the failure is safe
    assert record(week['practical'], week['ali']) == 'leave'


def test_ml8_concurrent_decisions_and_background_sync_are_serialised(world, week):
    """Concurrency: two admins deciding the same application, plus a second overlapping approval and the background sync,
    run together: exactly one decision wins, nothing deadlocks, and each class keeps one record."""
    from concurrent.futures import ThreadPoolExecutor
    from domain import session_sync
    from domain.medical_leave import review_attendance_request
    first = leave(world, week['day'], week['day'])
    second = leave(world, week['day'], week['day'])

    def decide(request_id, decision):
        with SessionLocal() as db:
            try:
                row = db.query(AttendanceRequest).filter_by(id=request_id).with_for_update().one()
                review_attendance_request(db, row, decision, world['admin'], '')
                db.commit()
                return decision
            except Exception as error:   # noqa: BLE001 - the loser's HTTP error is the point of the test
                db.rollback()
                return getattr(error, 'status_code', repr(error))

    def sync():
        with SessionLocal() as db:
            session_sync._sync_class_sessions_now(db)
        return 'synced'
    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(lambda job: job(), [lambda: decide(first, 'approved'), lambda: decide(first, 'rejected'),
                                                    lambda: decide(second, 'approved'), sync]))
    assert sorted(map(str, results[:2])) in (['409', 'approved'], ['409', 'rejected']), results
    assert results[2:] == ['approved', 'synced'], results
    with SessionLocal() as db:
        for session_id in (week['practical'], week['other_lecture']):
            rows = db.query(AttendanceRecord).filter_by(session_id=session_id, student_id=week['ali']).all()
            assert [row.status for row in rows] == ['leave']


def test_ml8b_staff_cannot_see_or_decide_any_medical_leave(world, client, week):
    """ML-1/ML-2: not even the Lecture lecturer sees date-based or legacy leave, or can decide it through the staff route."""
    dated, legacy = leave(world, week['day'], week['day']), leave(world, week['day'], week['day'], course=0)
    for name in ('Lee', 'Wong', 'Tan', 'Owen'):
        assert not {dated, legacy} & listed(client, as_staff(world, name))
        for request_id in (dated, legacy):
            assert review(client, request_id, as_staff(world, name)).status_code in (403, 404)
    with SessionLocal() as db:
        assert {db.get(AttendanceRequest, i).status for i in (dated, legacy)} == {'pending'}


def test_ml11_lists_show_date_based_and_legacy_applications(world, client, week):
    dated, legacy = leave(world, week['day'], week['day']), leave(world, week['day'], week['day'], course=0)
    ali = bearer(world['students']['Ali'][0])
    own = {row['id']: row for row in client.get('/students/me/medical-leave', headers=ali).json()}
    assert own[dated]['course_name'] == 'All courses' and own[dated]['course_code'] is None
    assert own[legacy]['course_id'] == world['courses'][0]
    page = {row['id'] for row in client.get('/students/me/medical-leave/page', headers=ali).json()['items']}
    assert {dated, legacy} <= page
    admin_page = {row['id']: row for row in client.get('/admin/reports/mc/page', headers=bearer(world['admin'])).json()['items']}
    assert admin_page[dated]['course_name'] == 'All courses' and admin_page[legacy]['course_code']
    legacy_list = {row['id']: row for row in client.get('/admin/reports/mc', headers=bearer(world['admin'])).json()}
    assert legacy_list[dated]['course_name'] == 'All courses'


def test_ml9_decision_notice_goes_only_to_the_student_without_medical_detail(world, client, week):
    request_id = leave(world, week['day'], week['day'])
    assert admin_decide(client, world, request_id).status_code == 200
    with SessionLocal() as db:
        rows = db.query(UserNotification).filter(UserNotification.dedupe_key == f'request:{request_id}:approved').all()
    assert [row.user_id for row in rows] == [world['students']['Ali'][0]]
    assert 'fever' not in rows[0].body and 'approved' in rows[0].body


def test_ml13_leave_is_credited_like_present_in_the_rate(world, client, week):
    """ML-7: the existing hours-weighted formula; before approval Ali's practical is missing, after it counts."""
    ali = bearer(world['students']['Ali'][0])

    def rate(course):
        targets = client.get('/students/me/attendance-overview', headers=ali).json()['targets']
        return next(t['current_rate'] for t in targets if t['course_id'] == world['courses'][course])
    # Course 0: lecture present (1 h) of practical + lecture + an earlier practical; course 1: two lectures missed.
    assert (rate(0), rate(1)) == (33.3, 0.0)
    assert admin_decide(client, world, leave(world, week['day'], week['day'])).status_code == 200
    assert (rate(0), rate(1)) == (66.7, 100.0)   # the practical in the period now counts; the earlier one does not


# ---------------------------------------------------------------- B3b: date-based submission

def submit(client, w, monkeypatch, **extra):
    uploaded = []
    monkeypatch.setattr(medical_leave, 'upload_private_document', lambda path, data, mime: uploaded.append(path))
    form = {'start_date': str(w['today']), 'end_date': str(w['today'] + timedelta(days=1)), 'reason': 'Synthetic fever', **extra}
    reply = client.post('/students/me/medical-leave', data=form, headers=bearer(w['students']['Ali'][0]),
                        files={'proof': ('mc.pdf', b'%PDF-1.4 synthetic', 'application/pdf')})
    return reply, uploaded


def test_ml3_new_application_is_date_based_and_only_admins_are_told(world, client, monkeypatch):
    """ML-3 + §5: no course is chosen; admins (not staff) get a notice without the medical reason."""
    reply, uploaded = submit(client, world, monkeypatch)
    assert reply.status_code == 201, reply.text
    assert reply.json()['course_id'] is None and reply.json()['course_name'] == 'All courses' and uploaded
    with SessionLocal() as db:
        row = db.get(AttendanceRequest, reply.json()['id'])
        assert (row.course_id, row.status, row.session_id) == (None, 'pending', None)
        told = db.query(UserNotification).filter(UserNotification.dedupe_key.like(f"%{row.id}%")).all()
        roles = {db.get(User, n.user_id).role for n in told}
    assert world['admin'] in {n.user_id for n in told} and roles == {'admin'}   # every active admin, nobody else
    assert all('fever' not in n.body.lower() for n in told)


def test_ml10_old_one_course_form_gets_a_refresh_message_and_nothing_is_stored(world, client, monkeypatch):
    """ML-3 transition safeguard: a course chosen in the old form is never read as consent to an all-courses application."""
    with SessionLocal() as db:
        before = db.query(AttendanceRequest).filter_by(student_id=world['students']['Ali'][1]).count()
    reply, uploaded = submit(client, world, monkeypatch, course_id=world['courses'][0])
    assert reply.status_code == 400 and 'Refresh the page' in reply.json()['detail']
    assert uploaded == []
    with SessionLocal() as db:
        assert db.query(AttendanceRequest).filter_by(student_id=world['students']['Ali'][1]).count() == before


# ---------------------------------------------------------------- B4: class-change notices (§5, AT-N-1)

def test_n1_class_changes_notify_its_students_admins_and_its_own_lecturer_only(world, client, monkeypatch):
    """§5: cancelling the G2 practical tells G2 students, admins and the practical's lecturer, not the course's other staff."""
    monkeypatch.setattr(sessions, '_audit_class_action', lambda *args: None)
    future = make_class(world, 'Practical', 'scheduled', start=utcnow() + timedelta(days=1))
    assert client.post(f'/sessions/{future}/cancel', json={'reason': 'Ill'}, headers=as_staff(world, 'Wong')).status_code == 200
    with SessionLocal() as db:
        told = {user_id for (user_id,) in db.query(UserNotification.user_id).filter(
            UserNotification.kind == 'class_cancelled', UserNotification.dedupe_key.like(f'class_cancelled:{future}:%'))}
    staff = {name: world['staff'][name][0] for name in ('Lee', 'Tan', 'Wong', 'Owen')}
    assert {staff['Wong'], world['students']['Ali'][0], world['admin']} <= told
    assert not told & {staff['Lee'], staff['Tan'], staff['Owen'], world['students']['Bea'][0]}


# ---------------------------------------------------------------- B6: check-in after a staff Absent (AM-4)

def test_am4_check_in_after_staff_absent_explains_and_keeps_the_record(world, client, monkeypatch):
    """AM-4: student check-in never overwrites a staff Absent; the reply says why, without the phrases the installed app
    reads as 'Already Checked In' or as a face problem (fyp_flutter/lib/services/student_errors.dart)."""
    lecture = make_class(world, 'Lecture', 'open', start=utcnow() - timedelta(minutes=10))
    bea_user, bea = world['students']['Bea']
    assert client.put(f'/sessions/attendance/{lecture}/{bea}', json={'status': 'absent'}, headers=as_staff(world, 'Lee')).status_code == 200
    student = bearer(bea_user)
    monkeypatch.setattr(students, 'sync_class_sessions', lambda: None)
    active = client.get('/students/me/active-sessions', headers=student)
    assert active.status_code == 200, active.text
    selected = next(row for row in active.json() if row['id'] == lecture)
    assert selected['checkin_state'] == 'marked_absent'
    assert selected['already_checked_in'] is True  # older clients still use this as a duplicate guard
    challenge = client.post(f'/sessions/{lecture}/checkin-challenge', headers=student)
    attend = client.post(f'/sessions/{lecture}/attend', headers=student,
                         json={'wifi_ssid': 'x', 'image_base64': 'x', 'challenge_token': 'x' * 40})
    for reply in (challenge, attend):
        detail = reply.json()['detail']
        assert reply.status_code == 400 and detail == sessions.MARKED_ABSENT
        assert not any(phrase in detail.lower() for phrase in ('already registered', 'already checked in', 'liveness', 'blink',
                                                               'nod', 'suspicious', 'not registered', 'register face'))
    assert record(lecture, bea) == 'absent'


@pytest.mark.parametrize('protected_status', ['leave', 'mc_approved'])
def test_r1_legacy_mc_review_cannot_overwrite_approved_leave(world, client, protected_status):
    lesson = make_class(world, 'Practical')
    with SessionLocal.begin() as db:
        row = AttendanceRecord(session_id=lesson, student_id=world['students']['Ali'][1], status=protected_status)
        db.add(row)
        db.flush()
        record_id = row.id
    response = client.put(f'/admin/reports/mc/{record_id}', json={'source': 'attendance', 'status': 'Rejected'},
                          headers=bearer(world['admin']))
    assert response.status_code == 409, response.text
    assert record(lesson, world['students']['Ali'][1]) == protected_status


def test_r3_replacement_check_in_uses_exact_class_and_preserves_verification(world, client, monkeypatch):
    now = datetime.combine(world['today'], time(13)) - local_offset()
    monkeypatch.setattr(students, 'sync_class_sessions', lambda: None)
    monkeypatch.setattr(students, 'utcnow', lambda: now)
    monkeypatch.setattr(sessions, 'utcnow', lambda: now)
    cancelled = make_class(world, 'Practical', 'cancelled', start=now - timedelta(days=1))
    weekly = make_class(world, 'Practical', 'open', start=now + timedelta(minutes=30))
    user_id, student_id = world['students']['Ali']
    embedding = struct.pack('512f', *([1.0] * 512))
    with SessionLocal.begin() as db:
        replacement = ClassSession(course_id=world['courses'][0], class_group='G2', room='Replacement lab',
                                   replacement_for_session_id=cancelled, status='open', is_open=True,
                                   opened_at=now - timedelta(minutes=30), scheduled_start=now - timedelta(minutes=15),
                                   scheduled_end=now + timedelta(minutes=45))
        db.add_all([replacement, FaceEmbedding(student_id=student_id, embedding=embedding, is_active=True)])
        db.flush()
        replacement_id = replacement.id
    headers = bearer(user_id)
    active = client.get('/students/me/active-sessions', headers=headers)
    assert active.status_code == 200, active.text
    rows = {row['id']: row for row in active.json()}
    assert rows[weekly]['checkin_state'] == 'waiting'
    assert rows[replacement_id]['checkin_state'] == 'eligible'
    assert rows[replacement_id]['room'] == 'Replacement lab'
    assert rows[replacement_id]['is_replacement'] is True
    assert client.post(f'/sessions/{weekly}/checkin-challenge', headers=headers).status_code == 403

    def attend():
        challenge = client.post(f'/sessions/{replacement_id}/checkin-challenge', headers=headers)
        assert challenge.status_code == 200, challenge.text
        return client.post(f'/sessions/{replacement_id}/attend', headers=headers,
                           json={'wifi_ssid': 'Synthetic', 'image_base64': 'synthetic',
                                 'challenge_token': challenge.json()['challenge_token']})

    monkeypatch.setattr(sessions, 'extract_live_embedding', lambda _: struct.pack('512f', *([-1.0] * 512)))
    monkeypatch.setattr(sessions, 'verify_network', lambda **_: (True, 'Synthetic campus network'))
    wrong_face = attend()
    assert wrong_face.status_code == 403 and 'identity could not be verified' in wrong_face.json()['detail']
    monkeypatch.setattr(sessions, 'extract_live_embedding', lambda _: embedding)
    monkeypatch.setattr(sessions, 'verify_network', lambda **_: (False, 'Synthetic off-campus network'))
    wrong_network = attend()
    assert wrong_network.status_code == 403 and 'off-campus' in wrong_network.json()['detail']
    assert record(replacement_id, student_id) is None
    monkeypatch.setattr(sessions, 'verify_network', lambda **_: (True, 'Synthetic campus network'))
    success = attend()
    assert success.status_code == 200, success.text
    assert record(replacement_id, student_id) == 'present'
    assert record(weekly, student_id) is None
    assert client.post(f'/sessions/{replacement_id}/checkin-challenge', headers=headers).status_code == 400


def test_fia01_analytics_counts_only_app_check_ins_as_verified(world, client):
    """FIA-01: the Analytics "Check-in verification" chart must not present staff- or admin-recorded attendance as a
    biometric check-in (staff overrides set the flags on the rows they create; admins choose them). Only the student's own
    app check-in (method face+wifi, as in student history) is evidence; attendance credit and the rate are unchanged."""
    from routers import analytics
    client.app.include_router(analytics.router)
    lecture, second = make_class(world, 'Lecture'), make_class(world, 'Lecture', start=utcnow() - timedelta(hours=6))
    bea, ali = world['students']['Bea'][1], world['students']['Ali'][1]
    with SessionLocal.begin() as db:
        for session_id, student_id, wifi in ((lecture, bea, True), (second, bea, True), (second, ali, False)):
            db.add(AttendanceRecord(session_id=session_id, student_id=student_id, status='present', method='face+wifi',
                                    network_verified=wifi, liveness_passed=True, confidence_score=0.93, liveness_challenge_ms=1800))
    # Staff creates a present for a student with no record (the reproduced FIA-01 case) ...
    assert client.put(f'/sessions/attendance/{lecture}/{ali}', json={'status': 'present'}, headers=as_staff(world, 'Lee')).status_code == 200
    # ... and an admin re-records a genuine check-in, keeping the default "verified" flags.
    assert client.put(f'/admin/attendance/{second}/{bea}', params={'programme_id': world['programme'], 'course_id': world['courses'][0]},
                      json={'status': 'present'}, headers=bearer(world['admin'])).status_code == 200
    with SessionLocal() as db:
        staff_row = db.query(AttendanceRecord).filter_by(session_id=lecture, student_id=ali).one()
        assert staff_row.network_verified and staff_row.liveness_passed  # stored flags unchanged: no historical rewrite
    reply = client.get('/analytics/overview', params={'course_id': world['courses'][0]}, headers=bearer(world['admin']))
    assert reply.status_code == 200, reply.text
    body = reply.json()
    assert {row['name']: row['count'] for row in body['verification']} == {'WiFi + Liveness': 1, 'WiFi verified': 0, 'Manual / other': 3}
    assert body['summary']['average_attendance'] == 100.0 and body['summary']['completed_classes'] == 2
