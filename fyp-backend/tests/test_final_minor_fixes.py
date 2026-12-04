"""Acceptance tests for the owner-approved final minor fixes (docs/FINAL_QA/FINAL_MINOR_FIX_REPORT.md, 2026-12-02).

Why these matter:
- Staff class list (web Attendance page, app class history): staff see exactly the classes they teach (scope from the
  person's own class meetings, never from a role name); student-level read scopes are unchanged.
- FQA-09: a student cancel racing an approval must not leave a "cancelled" request whose attendance credit was written.
- FQA-10: an admin email change must never create two accounts that log in with the same address, nor a 500.
- R-10: the misleading dashboard statistic is gone from the API.
Reuses the cast and fixtures of test_finalized_business_rules.py (Lee = Lecture, Tan = G1 Tutor, Wong = G2 Practical,
Owen = owner with no meeting, Amy = admin, Ali = G2 student). Synthetic fresh qa_migration_* database only.
"""
import threading
import time as clock
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, time, timedelta
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text

from test_finalized_business_rules import (  # noqa: F401  (fixtures and helpers)
    _user, admin_decide, as_staff, at, bearer, client, correction, leave, make_class, record, review,
    verify_standalone_database, week, world)
from db.database import SessionLocal
from db.models import AttendanceRequest, ClassMeeting, ClassSession, User
from routers import admin_attendance, admin_reports, attendance_features, auth, lecturers, medical_leave, sessions
from utils.timeutil import local_offset, utcnow


def _app():
    app = FastAPI()
    for module in (sessions, attendance_features, admin_attendance, admin_reports, medical_leave, auth, lecturers):
        app.include_router(module.router)
    return app


@pytest.fixture
def api():
    with TestClient(_app(), raise_server_exceptions=False) as test_client:
        yield test_client


def managed(api, w, name, course=0):
    """The staff class list (web Attendance page and the app's class history). The default request and the older
    `?managed=true` one must give the same, responsibility-scoped answer (G-07, owner decision 2026-12-02)."""
    path = f"/sessions/course/{w['courses'][course]}/sessions"
    plain, legacy = api.get(path, headers=as_staff(w, name)), api.get(path + '?managed=true', headers=as_staff(w, name))
    assert plain.status_code == legacy.status_code == 200, plain.text
    ids = {row['id'] for row in plain.json()}
    assert ids == {row['id'] for row in legacy.json()}
    return ids


def held_class(w, who, role, group, course=0, hours_ago=5):
    """One more timetable assignment for `who`, with one completed class."""
    with SessionLocal.begin() as db:
        meeting = ClassMeeting(course_id=w['courses'][course], meeting_key=f'fmf-{uuid4().hex[:8]}', day='Monday', start='15:00',
                               end='16:00', room='FMF', lecturer_id=w['staff'][who][1], role=role, class_group=group)
        db.add(meeting)
        db.flush()
        start = utcnow() - timedelta(hours=hours_ago)
        lesson = ClassSession(meeting_id=meeting.id, course_id=w['courses'][course], class_group=group, status='completed',
                              is_open=False, scheduled_start=start, scheduled_end=start + timedelta(hours=1), opened_at=start,
                              closed_at=start + timedelta(hours=1))
        db.add(lesson)
        db.flush()
        return lesson.id


# ---------------------------------------------------------------- staff class list: own classes only (2.2 + G-07)

def test_class_list_shows_only_classes_the_person_teaches(world, api):
    """Each person sees their own meeting's classes; course ownership without a meeting gives none."""
    lecture, tutorial, practical = (make_class(world, role) for role in ('Lecture', 'Tutor', 'Practical'))
    assert managed(api, world, 'Lee') == {lecture}
    assert managed(api, world, 'Tan') == {tutorial}
    assert managed(api, world, 'Wong') == {practical}
    assert managed(api, world, 'Owen') == set()
    # Admin access is unchanged: every held class of the course, with or without the parameter.
    for query in ('', '?managed=true'):
        admin = api.get(f"/sessions/course/{world['courses'][0]}/sessions{query}", headers=bearer(world['admin']))
        assert {lecture, tutorial, practical} <= {row['id'] for row in admin.json()}


def test_class_list_combines_several_assignments_owner_example(world, api):
    """Owner's example: Staff A = Lecture (all groups) + Tutorial G3 + Practical G1 sees exactly those three classes,
    not Staff B's Tutorial in another group, even though Staff A's Lecture covers every group's students."""
    lecture, tutorial_b, practical_wong = (make_class(world, role) for role in ('Lecture', 'Tutor', 'Practical'))
    tutorial_g3, practical_g1 = held_class(world, 'Lee', 'Tutor', 'G3'), held_class(world, 'Lee', 'Practical', 'G1')
    assert managed(api, world, 'Lee') == {lecture, tutorial_g3, practical_g1}
    assert managed(api, world, 'Tan') == {tutorial_b}
    assert managed(api, world, 'Wong') == {practical_wong}


def test_class_list_combines_assignments_and_skips_unheld_classes(world, api):
    """Tan also takes a G1 practical: both of Tan's classes appear; scheduled/cancelled ones never do (not editable)."""
    tutorial = make_class(world, 'Tutor')
    second = held_class(world, 'Tan', 'Practical', 'G1')
    make_class(world, 'Tutor', 'scheduled', start=utcnow() + timedelta(days=1))
    make_class(world, 'Tutor', 'cancelled')
    assert managed(api, world, 'Tan') == {tutorial, second}
    assert managed(api, world, 'Lee', course=1) == set()   # no class held yet in the second course


def test_class_list_includes_replacements_of_the_persons_own_classes(world, api, monkeypatch):
    """A replacement belongs to the original class's lecturer (existing responsibility rule)."""
    monkeypatch.setattr(sessions, '_notify_course_people', lambda *args: None)
    cancelled = make_class(world, 'Practical', 'cancelled', start=utcnow() - timedelta(days=1))
    start = datetime.combine(world['today'], time(15)) - local_offset()
    body = {'scheduled_start': start.isoformat(), 'scheduled_end': (start + timedelta(hours=1)).isoformat(), 'room': 'R2'}
    reply = api.post(f'/sessions/{cancelled}/replacement', json=body, headers=as_staff(world, 'Wong'))
    assert reply.status_code == 201, reply.text
    replacement = reply.json()['id']
    with SessionLocal.begin() as db:   # the replacement has since been held
        row = db.get(ClassSession, replacement)
        row.status, row.is_open, row.opened_at, row.closed_at = 'completed', False, row.scheduled_start, row.scheduled_end
    assert replacement in managed(api, world, 'Wong')
    assert replacement not in managed(api, world, 'Tan') | managed(api, world, 'Lee')


def test_student_level_reads_are_not_narrowed_and_edits_stay_guarded(world, api):
    """The class list is narrower than the student-level read scope, which must not change: Tan (G1 tutor) still
    reads the whole-course Lecture roster for G1 students only. Edits outside one's classes are refused with a reason."""
    lecture, practical = make_class(world, 'Lecture'), make_class(world, 'Practical')
    roster = api.get(f'/sessions/{lecture}/attendance', headers=as_staff(world, 'Tan'))
    assert roster.status_code == 200, roster.text
    assert [row['student_id'] for row in roster.json()['attendance_list']] == [world['students']['Bea'][1]]
    ali = world['students']['Ali'][1]
    reply = api.put(f'/sessions/attendance/{practical}/{ali}', json={'status': 'present'}, headers=as_staff(world, 'Tan'))
    assert reply.status_code == 403 and reply.json()['detail'] == 'You can only manage classes you teach'
    assert record(practical, ali) is None
    reply = api.put(f'/sessions/attendance/{practical}/{ali}', json={'status': 'present'}, headers=as_staff(world, 'Wong'))
    assert reply.status_code == 200 and record(practical, ali) == 'present'


# ---------------------------------------------------------------- R-10: statistic removed from the API

def test_dashboard_summary_no_longer_reports_the_unofficial_rate(world, api):
    reply = api.get('/lecturers/me/dashboard-summary', headers=as_staff(world, 'Lee'))
    assert reply.status_code == 200, reply.text
    body = reply.json()
    assert 'overall_attendance_rate' not in body
    assert {'profile', 'total_enrolled', 'active_sessions', 'my_courses', 'roster_classes'} <= set(body)


# ---------------------------------------------------------------- 3.1 FQA-09: cancel versus approval

def cancel(request_id, w, student='Ali'):
    headers = bearer(w['students'][student][0])
    with TestClient(_app(), raise_server_exceptions=False) as own:
        return own.patch(f'/students/me/attendance-requests/{request_id}/cancel', headers=headers)


def status(request_id):
    with SessionLocal() as db:
        return db.get(AttendanceRequest, request_id).status


def _request(kind, w, wk, session_id=None):
    """(request id, approver user id, the class it credits, the status it credits)."""
    lesson = session_id or wk['practical']
    if kind == 'leave':
        return leave(w, wk['day'], wk['day']), w['admin'], lesson, 'leave'
    return correction(w, lesson), w['staff']['Wong'][0], lesson, 'present'


def _approve(api, w, kind, request_id):
    if kind == 'leave':
        return admin_decide(api, w, request_id)
    return review(api, request_id, as_staff(w, 'Wong'))


def _lock_waiters():
    with SessionLocal() as db:
        return db.execute(text("SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
                               "AND wait_event_type = 'Lock'")).scalar()


@pytest.mark.parametrize('kind', ['leave', 'correction'])
def test_fqa09_cancel_first_then_approval_is_refused_and_writes_nothing(world, week, api, kind):
    """Scenario A: the cancel wins; the later approval gets 409 and attendance is untouched."""
    request_id, _, lesson, _ = _request(kind, world, week)
    assert cancel(request_id, world).status_code == 200
    assert _approve(api, world, kind, request_id).status_code == 409
    assert status(request_id) == 'cancelled' and record(lesson, week['ali']) is None


@pytest.mark.parametrize('kind', ['leave', 'correction'])
def test_fqa09_approval_first_then_cancel_is_refused_and_credit_stays(world, week, api, kind):
    """Scenario B: the approval wins; the later cancel gets 409; present records are never touched."""
    request_id, _, lesson, credited = _request(kind, world, week)
    assert _approve(api, world, kind, request_id).status_code == 200
    reply = cancel(request_id, world)
    assert reply.status_code == 409, reply.text
    assert status(request_id) == 'approved' and record(lesson, week['ali']) == credited
    assert record(week['lecture'], week['ali']) == 'present'


@pytest.mark.parametrize('kind', ['leave', 'correction'])
def test_fqa09_cancel_waiting_on_an_approval_in_progress_cannot_overwrite_it(world, week, kind):
    """The race itself, forced deterministically: the approval holds the request row (as both review endpoints do) and
    has written the credit; the student's cancel arrives in that window. When the approval commits, the cancel must see
    'approved' and be refused, not mark the request cancelled while the credit stays."""
    from domain.medical_leave import review_attendance_request
    request_id, approver, lesson, credited = _request(kind, world, week)
    db = SessionLocal()
    try:
        row = db.query(AttendanceRequest).filter_by(id=request_id).with_for_update().one()
        review_attendance_request(db, row, 'approved', approver, '')
        db.flush()
        with ThreadPoolExecutor(1) as pool:
            pending_cancel = pool.submit(cancel, request_id, world)
            deadline = clock.monotonic() + 15
            while not _lock_waiters() and not pending_cancel.done() and clock.monotonic() < deadline:
                clock.sleep(0.05)
            assert not pending_cancel.done(), 'the cancel must wait for the approval holding the row'
            db.commit()
            reply = pending_cancel.result(timeout=30)
    finally:
        db.close()
    assert reply.status_code == 409, reply.text
    assert status(request_id) == 'approved'
    assert record(lesson, week['ali']) == credited


@pytest.mark.parametrize('kind', ['leave', 'correction'])
def test_fqa09_simultaneous_cancel_and_approval_never_both_succeed(world, week, kind):
    """Free-running concurrency on PostgreSQL: each round starts both calls together. Exactly one wins, and the class
    is credited if and only if the request ended approved (a cancelled request keeps no credit)."""
    approver = as_staff(world, 'Wong') if kind == 'correction' else bearer(world['admin'])
    student = bearer(world['students']['Ali'][0])
    for round_no in range(8):
        lesson = make_class(world, 'Practical', start=at(week['day'], 8) + timedelta(minutes=round_no))
        request_id, _, _, credited = _request(kind, world, week, session_id=lesson)
        gate = threading.Barrier(2)

        def approve():
            with TestClient(_app(), raise_server_exceptions=False) as own:
                gate.wait()
                if kind == 'leave':
                    return own.put(f'/admin/reports/mc/{request_id}', headers=approver,
                                   json={'status': 'Approved', 'source': 'request', 'reviewer_note': ''}).status_code
                return own.patch(f'/lecturers/me/attendance-requests/{request_id}', headers=approver,
                                 json={'status': 'approved', 'note': ''}).status_code

        def withdraw():
            with TestClient(_app(), raise_server_exceptions=False) as own:
                gate.wait()
                return own.patch(f'/students/me/attendance-requests/{request_id}/cancel', headers=student).status_code
        with ThreadPoolExecutor(2) as pool:
            codes = [job.result(timeout=60) for job in (pool.submit(approve), pool.submit(withdraw))]
        assert sorted(codes) == [200, 409], (round_no, codes)
        final = status(request_id)
        assert final == ('approved' if codes[0] == 200 else 'cancelled'), (round_no, codes, final)
        assert record(lesson, week['ali']) == (credited if final == 'approved' else None), (round_no, final)


def test_fqa09_cancel_still_checks_ownership(world, week, api):
    request_id = leave(world, week['day'], week['day'])
    assert cancel(request_id, world, student='Bea').status_code == 404
    assert status(request_id) == 'pending'


# ---------------------------------------------------------------- 3.2 FQA-10: administrator email update

def admin_save(api, user_id, email, name='FBR Admin', code='ADM-1'):
    return api.put('/auth/me/admin-profile', json={'name': name, 'email': email, 'code': code}, headers=bearer(user_id))


def email_of(user_id):
    with SessionLocal() as db:
        return db.get(User, user_id).email


def test_fqa10_exact_and_case_variant_duplicates_get_409_not_500(world, api):
    """Login matches emails ignoring case, so a case variant of another account's email would create two accounts that
    answer to one login address."""
    amy = world['admin']
    before = email_of(amy)
    other = email_of(world['staff']['Lee'][0])
    for taken in (other, other.upper(), f'  {other.title()} '):
        reply = admin_save(api, amy, taken)
        assert reply.status_code == 409, (taken, reply.status_code, reply.text)
        assert 'already' in reply.json()['detail'].lower()
    assert email_of(amy) == before


def test_fqa10_own_email_saves_and_new_email_is_normalised_and_returned(world, api):
    amy = world['admin']
    mine = email_of(amy)
    for same in (mine, mine.upper()):
        reply = admin_save(api, amy, same, name='  Amy Admin ', code=' ADM-7 ')
        assert reply.status_code == 200, reply.text
        assert email_of(amy) == mine   # the stored address is never rewritten when it is unchanged
        assert reply.json()['name'] == 'Amy Admin' and reply.json()['code'] == 'ADM-7' and reply.json()['email'] == mine
    fresh = f'  FMF-New-{uuid4().hex[:6]}@Test.Invalid '
    reply = admin_save(api, amy, fresh)
    assert reply.status_code == 200, reply.text
    assert email_of(amy) == fresh.strip().lower() == reply.json()['email']
    profile = api.get('/auth/me', headers=bearer(amy)).json()
    assert (profile['email'], profile['name'], profile['code']) == (fresh.strip().lower(), 'FBR Admin', 'ADM-1')


def test_fqa10_blank_fields_are_refused(world, api):
    assert admin_save(api, world['admin'], '   ').status_code == 400
    assert admin_save(api, world['admin'], email_of(world['admin']), name=' ').status_code == 400


def test_fqa10_non_admin_still_refused(world, api):
    assert admin_save(api, world['staff']['Lee'][0], 'x@test.invalid').status_code == 403


def test_fqa10_two_admins_claiming_one_new_email_at_once(world):
    """Concurrency: both requests pass the duplicate check; the database's unique constraint stops the second, which
    must come back as 409, never 500, and exactly one account owns the address."""
    with SessionLocal.begin() as db:
        second = _user(db, 'admin', uuid4().hex[:7], 'Zed').id
    target = f'fmf-race-{uuid4().hex[:8]}@test.invalid'
    headers = [bearer(world['admin']), bearer(second)]
    for attempt in range(5):
        address = target.replace('@', f'-{attempt}@')
        gate = threading.Barrier(2)

        def claim(header):
            with TestClient(_app(), raise_server_exceptions=False) as own:
                gate.wait()
                return own.put('/auth/me/admin-profile', headers=header,
                               json={'name': 'Race', 'email': address.upper(), 'code': 'R'}).status_code
        with ThreadPoolExecutor(2) as pool:
            codes = sorted(pool.map(claim, headers))
        assert codes == [200, 409], (attempt, codes)
        with SessionLocal() as db:
            assert db.query(User).filter(User.email == address).count() == 1
