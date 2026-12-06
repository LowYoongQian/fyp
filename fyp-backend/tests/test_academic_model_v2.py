"""Academic Model V2 (IMPLEMENTATION_PLAN.md rev. 3, section 11.1): T1-T19 on a fresh migrated synthetic database.

Run only through docs/FINAL_QA/scripts/run_backend_suite.py, which creates a new marked qa_migration_* database on the local
56422 QA stack and upgrades it to head (so the DB-1..DB-6 constraints and the class_sessions trigger are real). Data is committed:
the start-date freeze, the lifecycle sync and the concurrency tests use their own sessions. Every test builds its own programme,
so tests share no rows. Semesters are configured through the API while upcoming, then started by moving their dates in the
database and running freeze_started_semesters(). Scenarios end with invariant I-1: every semester enrolment has a member row
with the same group, and every member has every course of the semester.
"""
import itertools
import os
import random
import re
import threading
from datetime import datetime, time, timedelta
from urllib.parse import urlsplit
from uuid import uuid4

import pytest

_url = urlsplit(os.environ.get('FYP_QA_MIGRATED_URL', ''))
if not (_url.hostname == '127.0.0.1' and _url.port == 56422 and re.fullmatch(r'/qa_migration_[0-9a-f]{12}', _url.path or '')):
    pytest.skip('Academic Model V2 tests need a fresh migrated synthetic database (run_backend_suite.py)', allow_module_level=True)
assert os.environ.get('DATABASE_URL', '').rsplit('/', 1)[-1] == _url.path.lstrip('/'), 'DATABASE_URL must be the same fresh database'

from fastapi import FastAPI, HTTPException  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import text  # noqa: E402
from sqlalchemy.exc import IntegrityError  # noqa: E402

from db.database import SessionLocal  # noqa: E402
from db.models import (AcademicSemester, AttendanceRecord, AttendanceRequest, AuditLog, ClassMeeting, ClassSession, Course,  # noqa: E402
                       CourseStaffAssignment, Enrolment, Lecturer, Programme, SemesterGroup, SemesterGroupMember, Student, User)
from domain.academic_setup import freeze_started_semesters, set_class_teacher  # noqa: E402
from domain.account_security import new_session  # noqa: E402
from domain import programme_groups  # noqa: E402
from utils.security import create_access_token  # noqa: E402
from utils.timeutil import campus_now  # noqa: E402

_codes = itertools.count(random.randint(1_000_000, 8_000_000))
DAYS = ['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday']


def today():
    return campus_now().date()


@pytest.fixture(scope='module')
def client():
    from routers import (academic_calendar, admin_academic, admin_lookup, admin_staff, admin_students, analytics,
                         attendance_features, lecturers, programme_groups as groups_router, sessions, student_self, students)
    app = FastAPI()
    for module in (academic_calendar, admin_academic, admin_lookup, admin_staff, admin_students, analytics, attendance_features,
                   lecturers, groups_router, sessions, student_self, students):
        app.include_router(module.router)
    with TestClient(app) as test_client:
        yield test_client


def _headers(db, user):
    session = new_session(db, user, 'V2 QA')
    db.commit()
    return {'Authorization': 'Bearer ' + create_access_token({'user_id': str(user.id), 'sid': str(session.id)})}


class World:
    """One programme, its admin, and helpers that go through the real API."""

    def __init__(self, client, tag=None):
        self.c = client
        self.tag = tag or uuid4().hex[:8]
        with SessionLocal() as db:
            admin = User(email=f'v2-admin-{self.tag}@test.invalid', password_hash='unused', role='admin', status='Active', profile_name='V2 Admin')
            db.add(admin)
            db.flush()
            self.admin_id = admin.id
            self.admin = _headers(db, admin)
        self.programme = self.api('POST', '/admin/programmes', {'code': f'V2{self.tag.upper()}', 'name': f'V2 {self.tag}'}, 201)['id']

    def api(self, method, path, body=None, expected=200, headers=None):
        response = self.c.request(method, path, json=body, headers=headers or self.admin)
        assert response.status_code == expected, f'{method} {path} -> {response.status_code} {response.text}'
        return response.json() if response.content else None

    def students(self, n, programme=True, users=False):
        ids = []
        with SessionLocal() as db:
            for _ in range(n):
                user = None
                if users:
                    user = User(email=f'v2-st-{uuid4().hex[:10]}@test.invalid', password_hash='unused', role='student', status='Active')
                    db.add(user)
                    db.flush()
                row = Student(name=f'V2 Student {self.tag}', student_code=f'ST{next(_codes):07d}', user_id=user.id if user else None,
                              programme_id=self.programme if programme else None)
                db.add(row)
                db.flush()
                ids.append(row.id)
            db.commit()
        return ids

    def student_headers(self, student_id):
        with SessionLocal() as db:
            return _headers(db, db.get(User, db.get(Student, student_id).user_id))

    def staff(self, name='Teacher'):
        with SessionLocal() as db:
            user = User(email=f'v2-staff-{uuid4().hex[:10]}@test.invalid', password_hash='unused', role='lecturer', status='Active')
            db.add(user)
            db.flush()
            row = Lecturer(user_id=user.id, name=f'V2 {name} {self.tag}', staff_id=f'T{next(_codes) % 1_000_000:06d}', role='Lecturer')
            db.add(row)
            db.flush()
            headers = _headers(db, user)
            return row.id, headers

    def course(self, code):
        return self.api('POST', '/admin/courses', {'course_code': f'{code}{self.tag.upper()}', 'course_name': f'V2 {code}',
                                                   'programme_id': self.programme}, 201)['id']

    def semester(self, course_ids=(), offset=1, kind='long', name=None, expected=201):
        body = {'programme_id': self.programme, 'name': name or f'V2 term {uuid4().hex[:6]}',
                'start_date': str(today() + timedelta(days=offset)), 'semester_type': kind, 'course_ids': list(course_ids)}
        return self.api('POST', '/admin/semesters', body, expected)

    def edit(self, semester, expected=200, **changes):
        body = {'programme_id': self.programme, 'name': semester['name'], 'start_date': semester['start_date'],
                'semester_type': semester['semester_type'] or 'long', 'course_ids': semester.get('course_ids', []), **changes}
        return self.api('PUT', f"/admin/semesters/{semester['id']}", body, expected)

    def group(self, semester_id, expected=201):
        return self.api('POST', f'/admin/semesters/{semester_id}/class-groups', None, expected)

    def place(self, semester_id, student_id, group, expected=200):
        return self.api('PUT', f'/admin/semesters/{semester_id}/groups/{student_id}', {'class_group': group}, expected)

    def teach(self, semester_id, course_id, role, group, lecturer_id, expected=200):
        return self.api('PUT', f'/admin/semesters/{semester_id}/teaching',
                        {'course_id': course_id, 'role': role, 'class_group': group, 'lecturer_id': lecturer_id}, expected)

    def setup(self, semester_id):
        return self.api('GET', f'/admin/semesters/{semester_id}/setup')


@pytest.fixture
def w(client):
    return World(client)


def start(semester_id, days_ago=0, ended=False):
    """Make a configured semester start (or have ended) by moving its dates, then run the start-date freeze."""
    with SessionLocal() as db:
        row = db.get(AcademicSemester, semester_id)
        length = row.end_date - row.start_date
        row.start_date = today() - length - timedelta(days=10) if ended else today() - timedelta(days=days_ago)
        row.end_date = row.start_date + length
        db.commit()
    freeze_started_semesters()
    with SessionLocal() as db:
        return db.get(AcademicSemester, semester_id).operational


def count(model, *criteria):
    with SessionLocal() as db:
        return db.query(model).filter(*criteria).count()


def enrolments_of(student_id):
    with SessionLocal() as db:
        return {(e.course_id, e.class_group) for e in db.query(Enrolment).filter(Enrolment.student_id == student_id)}


def invariant(semester_id):
    """I-1."""
    with SessionLocal() as db:
        courses = [c for (c,) in db.query(Course.id).filter(Course.semester_id == semester_id)]
        members = dict(db.query(SemesterGroupMember.student_id, SemesterGroupMember.class_group).filter_by(semester_id=semester_id))
        enrolled = {(e.student_id, e.course_id): e.class_group
                    for e in db.query(Enrolment).filter(Enrolment.course_id.in_(courses))} if courses else {}
    for (student_id, _), group in enrolled.items():
        assert student_id in members and members[student_id] == group
    for student_id, group in members.items():
        for course_id in courses:
            assert (student_id, course_id) in enrolled and enrolled[(student_id, course_id)] == group


def snapshot(semester_id):
    """Row counts of everything academic setup can write for one semester."""
    with SessionLocal() as db:
        courses = [c for (c,) in db.query(Course.id).filter(Course.semester_id == semester_id)]
        return (db.query(AcademicSemester).filter_by(id=semester_id).count(), len(courses),
                db.query(SemesterGroup).filter_by(semester_id=semester_id).count(),
                db.query(SemesterGroupMember).filter_by(semester_id=semester_id).count(),
                db.query(Enrolment).filter(Enrolment.course_id.in_(courses)).count() if courses else 0,
                db.query(ClassMeeting).filter(ClassMeeting.course_id.in_(courses)).count() if courses else 0,
                db.query(CourseStaffAssignment).filter(CourseStaffAssignment.course_id.in_(courses)).count() if courses else 0,
                str(db.get(AcademicSemester, semester_id).start_date))


def seed_session(course_id, group='G1', status='completed', record_for=None):
    """History seeded directly: a class session (the semester is made operational for the insert only, as DB-6 demands)."""
    with SessionLocal() as db:
        semester = db.get(Course, course_id).semester
        was = semester.operational
        semester.operational = True
        db.flush()
        start_at = datetime.combine(today() - timedelta(days=1), time(1))
        lesson = ClassSession(course_id=course_id, class_group=group, status=status, is_open=False, scheduled_start=start_at,
                              scheduled_end=start_at + timedelta(hours=2), opened_at=start_at, closed_at=start_at + timedelta(hours=2))
        db.add(lesson)
        db.flush()
        if record_for:
            db.add(AttendanceRecord(session_id=lesson.id, student_id=record_for, status='present'))
        semester.operational = was
        db.commit()
        return lesson.id


def meeting(course_id, role='Lecture', group=None):
    with SessionLocal() as db:
        query = db.query(ClassMeeting).filter(ClassMeeting.course_id == course_id, ClassMeeting.role == role)
        query = query.filter(ClassMeeting.class_group.is_(None) if group is None else ClassMeeting.class_group == group)
        row = query.one()
        db.expunge(row)
        return row


def staff_rows(course_id):
    with SessionLocal() as db:
        return {(a.lecturer_id, a.role) for a in db.query(CourseStaffAssignment).filter_by(course_id=course_id)}


# ---------------------------------------------------------------- B1: groups and enrolment

def test_t1_placing_enrols_every_course_idempotently_and_the_26th_is_refused(w):
    a, b = w.course('A'), w.course('B')
    sem = w.semester([a, b])
    assert w.group(sem['id'])['class_group'] == 'G1'
    people = w.students(26)
    first = w.place(sem['id'], people[0], 'G1')
    assert first['saved'] is True
    assert enrolments_of(people[0]) == {(a, 'G1'), (b, 'G1')}
    assert w.place(sem['id'], people[0], 'G1')['saved'] is False      # idempotent: nothing new written
    assert count(Enrolment, Enrolment.student_id == people[0]) == 2
    for student_id in people[1:25]:
        w.place(sem['id'], student_id, 'G1')
    before = snapshot(sem['id'])
    w.place(sem['id'], people[25], 'G1', expected=409)
    assert snapshot(sem['id']) == before
    assert enrolments_of(people[25]) == set()
    assert count(SemesterGroupMember, SemesterGroupMember.student_id == people[25]) == 0
    invariant(sem['id'])


def test_t2_group_move_changes_membership_and_every_enrolment_or_nothing(w):
    a, b = w.course('A'), w.course('B')
    sem = w.semester([a, b])
    w.group(sem['id']), w.group(sem['id'])
    student = w.students(1)[0]
    w.place(sem['id'], student, 'G1')
    moved = w.place(sem['id'], student, 'G2')
    assert (moved['from'], moved['to'], moved['saved']) == ('G1', 'G2', True)
    assert enrolments_of(student) == {(a, 'G2'), (b, 'G2')}
    invariant(sem['id'])
    seed_session(a, group='G2', record_for=student)                    # an enrolment with attendance history
    before = snapshot(sem['id'])
    w.place(sem['id'], student, 'G1', expected=409)
    assert snapshot(sem['id']) == before
    assert enrolments_of(student) == {(a, 'G2'), (b, 'G2')}
    with SessionLocal() as db:
        assert db.query(SemesterGroupMember.class_group).filter_by(semester_id=sem['id'], student_id=student).scalar() == 'G2'
    invariant(sem['id'])


def test_t3_attach_enrols_members_and_detach_or_delete_removes_enrolments_classes_and_staff_rows(w):
    a, b, c = w.course('A'), w.course('B'), w.course('C')
    sem = w.semester([a, b])
    w.group(sem['id'])
    people = w.students(2)
    for student_id in people:
        w.place(sem['id'], student_id, 'G1')
    teacher, _ = w.staff()
    w.teach(sem['id'], b, 'Lecture', None, teacher)
    w.teach(sem['id'], c, 'Lecture', None, teacher, expected=404)      # c is not in the semester yet
    assert staff_rows(b) == {(teacher, 'Lecturer')}
    sem = w.edit(sem, course_ids=[a, b, c])                            # attach c
    for student_id in people:
        assert enrolments_of(student_id) == {(a, 'G1'), (b, 'G1'), (c, 'G1')}
    invariant(sem['id'])
    w.teach(sem['id'], c, 'Lecture', None, teacher)
    sem = w.edit(sem, course_ids=[a, c])                               # detach b
    assert count(Enrolment, Enrolment.course_id == b) == 0
    assert count(ClassMeeting, ClassMeeting.course_id == b) == 0
    assert staff_rows(b) == set()
    with SessionLocal() as db:
        detached = db.get(Course, b)
        assert detached.semester_id is None and detached.lecturer_id is None
    invariant(sem['id'])
    w.api('DELETE', f'/admin/courses/{c}')                              # delete before the start
    assert count(Course, Course.id == c) == 0
    assert count(Enrolment, Enrolment.course_id == c) == 0
    assert count(ClassMeeting, ClassMeeting.course_id == c) == 0
    assert count(CourseStaffAssignment, CourseStaffAssignment.course_id == c) == 0
    for student_id in people:
        assert enrolments_of(student_id) == {(a, 'G1')}
    invariant(sem['id'])


def test_t4_removing_a_member_removes_their_semester_enrolments(w):
    a, b = w.course('A'), w.course('B')
    sem = w.semester([a, b])
    w.group(sem['id'])
    stay, leave = w.students(2)
    w.place(sem['id'], stay, 'G1'), w.place(sem['id'], leave, 'G1')
    w.api('DELETE', f"/admin/semesters/{sem['id']}/groups/{leave}")
    assert enrolments_of(leave) == set()
    assert enrolments_of(stay) == {(a, 'G1'), (b, 'G1')}
    w.api('DELETE', f"/admin/semesters/{sem['id']}/groups/{leave}", expected=404)
    invariant(sem['id'])


def test_t5_group_delete_needs_no_members_and_no_classes_and_the_fk_refuses_a_missing_group(w):
    a = w.course('A')
    sem = w.semester([a])
    w.group(sem['id']), w.group(sem['id'])
    student = w.students(1)[0]
    w.place(sem['id'], student, 'G1')
    w.api('DELETE', f"/admin/semesters/{sem['id']}/class-groups/G1", expected=409)
    w.api('DELETE', f"/admin/semesters/{sem['id']}/class-groups/G2")
    assert w.group(sem['id'])['class_group'] == 'G2'
    teacher, _ = w.staff()
    w.teach(sem['id'], a, 'Tutor', 'G2', teacher)
    w.api('DELETE', f"/admin/semesters/{sem['id']}/class-groups/G2", expected=409)
    w.teach(sem['id'], a, 'Tutor', 'G2', None)                         # clear the cell
    w.api('DELETE', f"/admin/semesters/{sem['id']}/class-groups/G2")
    w.place(sem['id'], student, 'G9', expected=400)                    # the API refuses a group that does not exist
    with SessionLocal() as db, pytest.raises(IntegrityError):         # and so does the database (DB-2)
        db.add(SemesterGroupMember(semester_id=sem['id'], student_id=w.students(1)[0], class_group='G9'))
        db.commit()
    with SessionLocal() as db, pytest.raises(IntegrityError):         # deleting a group that has members (DB-2)
        db.query(SemesterGroup).filter_by(semester_id=sem['id'], class_group='G1').delete()
        db.commit()
    invariant(sem['id'])


def _carry_world(w):
    a = w.course('A')
    source = w.semester([a], offset=1, kind='short')
    target_course = w.course('T')
    target = w.semester([target_course], offset=100)
    w.group(source['id']), w.group(source['id'])
    s1, s2, s3, newcomer = w.students(4)
    w.place(source['id'], s1, 'G1'), w.place(source['id'], s2, 'G1'), w.place(source['id'], s3, 'G2')
    start(source['id'], ended=True)                                    # carry forward needs a completed source (QA-04)
    return source, target, target_course, (s1, s2, s3, newcomer)


def source_course(source):
    with SessionLocal() as db:
        return db.query(Course.id).filter(Course.semester_id == source['id']).scalar()


def _preview(w, source, target):
    return w.api('POST', '/admin/semesters/group-preview', {'source_semester_id': source['id'], 'target_semester_id': target['id']})


def test_t11_carry_forward_preview_writes_nothing_and_never_places_new_students(w):
    source, target, _, (s1, s2, s3, newcomer) = _carry_world(w)
    with SessionLocal() as db:
        before = (db.query(SemesterGroup).count(), db.query(SemesterGroupMember).count(), db.query(Enrolment).count(), db.query(AuditLog).count())
    preview = _preview(w, source, target)
    with SessionLocal() as db:
        assert (db.query(SemesterGroup).count(), db.query(SemesterGroupMember).count(), db.query(Enrolment).count(),
                db.query(AuditLog).count()) == before
    assert not preview['blocking']
    assert {(p['student_id'], p['class_group']) for p in preview['proposals']} == {(s1, 'G1'), (s2, 'G1'), (s3, 'G2')}
    assert newcomer not in {p['student_id'] for p in preview['proposals']}
    assert preview['groups_to_create'] == ['G1', 'G2'] and len(preview['fingerprint']) == 64
    # A partial confirm creates only the groups its rows need: no unlisted (or unneeded) group appears.
    w.api('POST', f"/admin/semesters/{target['id']}/groups", {'source_semester_id': source['id'], 'fingerprint': preview['fingerprint'],
                                                               'rows': [{'student_id': s3, 'class_group': 'G2'}]})
    with SessionLocal() as db:
        assert [g for (g,) in db.query(SemesterGroup.class_group).filter_by(semester_id=target['id'])] == ['G2']
    with SessionLocal() as db:
        assert newcomer not in {sid for (sid,) in db.query(SemesterGroupMember.student_id).filter_by(semester_id=target['id'])}
    reversed_preview = w.api('POST', '/admin/semesters/group-preview', {'source_semester_id': target['id'], 'target_semester_id': source['id']})
    assert reversed_preview['blocking'] and reversed_preview['fingerprint'] is None
    invariant(target['id'])


def test_t17_carry_forward_confirm_is_all_or_nothing(w):
    source, target, target_course, (s1, s2, s3, newcomer) = _carry_world(w)
    stale = _preview(w, source, target)
    w.group(target['id'])                                              # the target changes after the preview (the ended source cannot)
    w.place(target['id'], newcomer, 'G1')
    rows = [{'student_id': p['student_id'], 'class_group': p['class_group']} for p in stale['proposals']]
    before = snapshot(target['id'])
    w.api('POST', f"/admin/semesters/{target['id']}/groups", {'source_semester_id': source['id'], 'fingerprint': stale['fingerprint'], 'rows': rows}, 409)
    assert snapshot(target['id']) == before
    w.api('DELETE', f"/admin/semesters/{target['id']}/groups/{newcomer}")
    w.api('DELETE', f"/admin/semesters/{target['id']}/class-groups/G1")
    before = snapshot(target['id'])
    fresh = _preview(w, source, target)
    outsider = w.students(1)[0]
    for bad in ([{'student_id': s1, 'class_group': 'G2'}],                     # offered, but in another group
                [{'student_id': outsider, 'class_group': 'G1'}]):              # never offered
        w.api('POST', f"/admin/semesters/{target['id']}/groups", {'source_semester_id': source['id'], 'fingerprint': fresh['fingerprint'], 'rows': bad}, 409)
        assert snapshot(target['id']) == before
    # Capacity: a full target group is never offered, and forcing its students in is refused.
    w.group(target['id'])
    fillers = w.students(25)
    for student_id in fillers:
        w.place(target['id'], student_id, 'G1')
    full = _preview(w, source, target)
    assert {p['student_id'] for p in full['proposals']} == {s3}
    assert {r['student_id'] for r in full['review']} >= {s1, s2}
    before = snapshot(target['id'])
    w.api('POST', f"/admin/semesters/{target['id']}/groups", {'source_semester_id': source['id'], 'fingerprint': full['fingerprint'],
                                                               'rows': [{'student_id': s1, 'class_group': 'G1'}]}, 409)
    assert snapshot(target['id']) == before
    for student_id in fillers:                                          # make room again
        w.api('DELETE', f"/admin/semesters/{target['id']}/groups/{student_id}")
    w.api('DELETE', f"/admin/semesters/{target['id']}/class-groups/G1")
    good = _preview(w, source, target)
    rows = [{'student_id': p['student_id'], 'class_group': p['class_group']} for p in good['proposals']]
    result = w.api('POST', f"/admin/semesters/{target['id']}/groups", {'source_semester_id': source['id'], 'fingerprint': good['fingerprint'], 'rows': rows})
    assert result == {'saved': 3, 'groups_created': good['groups_to_create']} and good['groups_to_create'] == ['G1', 'G2']
    with SessionLocal() as db:
        assert sorted(g for (g,) in db.query(SemesterGroup.class_group).filter_by(semester_id=target['id'])) == ['G1', 'G2']
        assert {(m.student_id, m.class_group, m.source) for m in db.query(SemesterGroupMember).filter_by(semester_id=target['id'])} == {
            (s1, 'G1', 'rollover'), (s2, 'G1', 'rollover'), (s3, 'G2', 'rollover')}
    assert count(ClassMeeting, ClassMeeting.course_id == target_course) == 0   # teaching and timetable start empty
    assert enrolments_of(s3) >= {(target_course, 'G2')}
    assert (source_course(source), 'G2') in enrolments_of(s3)           # the source enrolment survives the copy
    invariant(target['id'])


def test_t12_dates_start_tomorrow_end_derived_and_locked_after_start(w):
    w.semester(offset=0, expected=400)
    long_term = w.semester(offset=1, kind='long')
    assert long_term['end_date'] == str(today() + timedelta(days=1 + 97)) and long_term['semester_type'] == 'long'
    other = World(w.c)
    short_term = other.semester(offset=1, kind='short')
    assert short_term['end_date'] == str(today() + timedelta(days=1 + 48)) and short_term['semester_type'] == 'short'
    w.edit(long_term, start_date=str(today()), expected=400)
    postponed = w.edit(long_term, start_date=str(today() + timedelta(days=8)))
    assert postponed['end_date'] == str(today() + timedelta(days=8 + 97))
    as_short = w.edit(postponed, semester_type='short')
    assert as_short['end_date'] == str(today() + timedelta(days=8 + 48))
    course = w.course('A')
    with_course = w.edit(as_short, course_ids=[course])
    w.api('DELETE', f"/admin/semesters/{with_course['id']}", expected=409)
    start(with_course['id'])
    before = snapshot(with_course['id'])
    w.edit(with_course, name='Renamed', expected=409)
    w.api('DELETE', f"/admin/semesters/{with_course['id']}", expected=409)
    assert snapshot(with_course['id']) == before
    empty = other.semester(offset=200)
    other.group(empty['id'])
    member = other.students(1)[0]
    other.place(empty['id'], member, 'G1')
    other.api('DELETE', f"/admin/semesters/{empty['id']}")              # no courses: allowed, groups and members go with it
    assert count(SemesterGroup, SemesterGroup.semester_id == empty['id']) == 0
    assert count(SemesterGroupMember, SemesterGroupMember.student_id == member) == 0


# ---------------------------------------------------------------- B2: teaching, scheduling, readiness

def test_t6_one_class_per_course_type_and_group_drives_every_teaching_scope(w):
    from domain.risk_access import notice_audience, scoped_enrolments, teaches_group
    from utils.db_helpers import my_course_ids
    x = w.course('X')
    sem = w.semester([x])
    w.group(sem['id']), w.group(sem['id'])
    s1, s2 = w.students(2)
    w.place(sem['id'], s1, 'G1'), w.place(sem['id'], s2, 'G2')
    lecturer, _ = w.staff('Lecturer')
    tutor_a, _ = w.staff('A')
    tutor_b, _ = w.staff('B')
    w.teach(sem['id'], x, 'Lecture', None, lecturer)
    w.teach(sem['id'], x, 'Tutor', 'G1', tutor_a)
    w.teach(sem['id'], x, 'Tutor', 'G2', tutor_b)
    with SessionLocal() as db:
        rows = {(m.role, m.class_group, m.lecturer_id) for m in db.query(ClassMeeting).filter_by(course_id=x)}
        assert db.get(Course, x).lecturer_id == lecturer
    assert rows == {('Lecture', None, lecturer), ('Tutor', 'G1', tutor_a), ('Tutor', 'G2', tutor_b)}
    assert staff_rows(x) == {(lecturer, 'Lecturer'), (tutor_a, 'Tutor'), (tutor_b, 'Tutor')}
    assert start(sem['id']) is True
    with SessionLocal() as db:
        assert x in my_course_ids(db, tutor_a) and x in my_course_ids(db, tutor_b) and x in my_course_ids(db, lecturer)
        assert teaches_group(db, tutor_a, x, 'G1') and not teaches_group(db, tutor_a, x, 'G2')
        assert teaches_group(db, lecturer, x, 'G2')
        assert notice_audience(db, tutor_a, x) == (False, {'G1'})
        assert notice_audience(db, lecturer, x) == (True, set())
        user_a = db.query(User).join(Lecturer, Lecturer.user_id == User.id).filter(Lecturer.id == tutor_a).one()
        user_l = db.query(User).join(Lecturer, Lecturer.user_id == User.id).filter(Lecturer.id == lecturer).one()
        assert {e.student_id for e in scoped_enrolments(db, user_a).filter(Enrolment.course_id == x)} == {s1}
        assert {e.student_id for e in scoped_enrolments(db, user_l).filter(Enrolment.course_id == x)} == {s1, s2}
    with SessionLocal() as db, pytest.raises(IntegrityError):         # DB-3
        db.add(ClassMeeting(meeting_key=f'dup-{uuid4()}', course_id=x, role='Tutor', class_group='G1', day='Monday',
                            start='08:00', end='10:00', room='Dup', lecturer_id=tutor_b))
        db.commit()
    invariant(sem['id'])


def test_t7_reteaching_keeps_the_class_id_and_a_busy_teacher_is_refused(w):
    from utils.db_helpers import my_course_ids
    x = w.course('X')
    sem = w.semester([x])
    w.group(sem['id'])
    teacher_a, _ = w.staff('A')
    teacher_b, _ = w.staff('B')
    teacher_c, _ = w.staff('C')
    w.teach(sem['id'], x, 'Tutor', 'G1', teacher_a)
    original = meeting(x, 'Tutor', 'G1')
    w.teach(sem['id'], x, 'Tutor', 'G1', teacher_b)
    after = meeting(x, 'Tutor', 'G1')
    assert after.id == original.id and after.lecturer_id == teacher_b
    with SessionLocal() as db:
        assert x not in my_course_ids(db, teacher_a)                   # it was A's only class
        assert x in my_course_ids(db, teacher_b)
    assert staff_rows(x) == {(teacher_b, 'Tutor')}
    # Teacher C is busy at that time in another programme's overlapping semester.
    other = World(w.c)
    y = other.course('Y')
    other_sem = other.semester([y], offset=3)
    other.teach(other_sem['id'], y, 'Lecture', None, teacher_c)
    busy = meeting(y)
    other.api('PUT', f'/admin/timetable/{busy.id}', {'day': after.day, 'start': after.start, 'end': after.end, 'room': f'Elsewhere {other.tag}'})
    before = snapshot(sem['id'])
    w.teach(sem['id'], x, 'Tutor', 'G1', teacher_c, expected=409)
    assert snapshot(sem['id']) == before and meeting(x, 'Tutor', 'G1').lecturer_id == teacher_b
    assert staff_rows(x) == {(teacher_b, 'Tutor')}


def _overlap(m1, m2):
    lo = lambda hhmm: int(hhmm[:2]) * 60 + int(hhmm[3:])  # noqa: E731
    return m1.day == m2.day and lo(m1.start) < lo(m2.end) and lo(m2.start) < lo(m1.end)


def test_t8_auto_placement_and_manual_edits_respect_group_teacher_and_room_clashes(w):
    x, y = w.course('X'), w.course('Y')
    sem = w.semester([x, y])
    w.group(sem['id']), w.group(sem['id'])
    lx, ly, shared, ty, px = (w.staff(f'T{i}')[0] for i in range(5))
    plan = [(x, 'Lecture', None, lx), (y, 'Lecture', None, ly), (x, 'Tutor', 'G1', shared), (y, 'Tutor', 'G1', ty),
            (x, 'Practical', 'G2', px), (y, 'Practical', 'G2', shared)]
    for course_id, role, group, teacher in plan:
        w.teach(sem['id'], course_id, role, group, teacher)
    with SessionLocal() as db:
        rows = db.query(ClassMeeting).filter(ClassMeeting.course_id.in_([x, y])).all()
        for one, two in itertools.combinations(rows, 2):
            shares_students = 'Lecture' in (one.role, two.role) or one.class_group == two.class_group
            assert not (_overlap(one, two) and (shares_students or one.lecturer_id == two.lecturer_id or one.room == two.room)), \
                (one.role, one.class_group, two.role, two.class_group)
    lecture_y, tut_x_g1, prac_x_g2, prac_y_g2 = meeting(y), meeting(x, 'Tutor', 'G1'), meeting(x, 'Practical', 'G2'), meeting(y, 'Practical', 'G2')

    def move(row, day, start_at, end_at, room, world=w):
        return world.c.put(f'/admin/timetable/{row.id}', json={'day': day, 'start': start_at, 'end': end_at, 'room': room}, headers=world.admin)

    response = move(tut_x_g1, lecture_y.day, lecture_y.start, lecture_y.end, f'Free {w.tag}')          # G1 is at Y's lecture
    assert response.status_code == 400 and 'G1' in response.json()['detail'], response.text
    response = move(prac_y_g2, tut_x_g1.day, tut_x_g1.start, tut_x_g1.end, f'Free {w.tag}')            # shared teacher, G2 vs G1
    assert response.status_code == 400 and 'teacher' in response.json()['detail'], response.text
    # Another programme's overlapping semester: its room and its teacher are protected too.
    other = World(w.c)
    z = other.course('Z')
    other_sem = other.semester([z], offset=5)
    other.teach(other_sem['id'], z, 'Lecture', None, shared)
    lecture_z = meeting(z)
    response = move(prac_x_g2, lecture_z.day, lecture_z.start, lecture_z.end, lecture_z.room)
    assert response.status_code == 400 and 'Room' in response.json()['detail'], response.text
    response = move(tut_x_g1, lecture_z.day, lecture_z.start, lecture_z.end, f'Free {w.tag}')
    assert response.status_code == 400 and 'teacher' in response.json()['detail'], response.text
    unchanged = meeting(x, 'Tutor', 'G1')
    assert (unchanged.day, unchanged.start, unchanged.end, unchanged.room) == (tut_x_g1.day, tut_x_g1.start, tut_x_g1.end, tut_x_g1.room)
    # A disjoint semester may reuse the very same slot, room and teacher.
    later = World(w.c)
    v = later.course('V')
    later_sem = later.semester([v], offset=150)
    later.teach(later_sem['id'], v, 'Lecture', None, lx)
    lecture_x = meeting(x)
    assert move(meeting(v), lecture_x.day, lecture_x.start, lecture_x.end, lecture_x.room, later).status_code == 200
    moved = meeting(v)
    assert (moved.day, moved.start, moved.room, moved.lecturer_id) == (lecture_x.day, lecture_x.start, lecture_x.room, lecture_x.lecturer_id)


def _codes_of(result):
    return {issue['code'] for issue in result['issues']}


def test_t9_readiness_rules(w):
    sem = w.semester([])
    assert _codes_of(w.setup(sem['id'])['readiness']) == {'R1', 'R2'}
    x = w.course('X')
    sem = w.edit(sem, course_ids=[x])
    w.group(sem['id']), w.group(sem['id'])
    student = w.students(1)[0]
    w.place(sem['id'], student, 'G1')
    assert _codes_of(w.setup(sem['id'])['readiness']) == {'R3'}
    lecturer, tutor = w.staff('L')[0], w.staff('T')[0]
    w.teach(sem['id'], x, 'Lecture', None, lecturer)
    ready = w.setup(sem['id'])['readiness']
    assert ready['ready'] is True                                      # Lecture only covers every group
    assert any(i['code'] == 'I1' and 'G2' in i['message'] for i in ready['info'])   # an empty group alone never fails
    w.teach(sem['id'], x, 'Tutor', 'G1', tutor)
    assert _codes_of(w.setup(sem['id'])['readiness']) == {'R4'}       # partial Tutorial coverage (G2 is empty but configured)
    w.teach(sem['id'], x, 'Tutor', 'G2', tutor)
    assert w.setup(sem['id'])['readiness']['ready'] is True
    assert w.setup(sem['id'])['setup'] == {'state': 'ready', 'to_finish': 0}
    lecture = meeting(x)
    with SessionLocal() as db:                                         # R5 (defensive): a class without a teacher
        db.execute(text('UPDATE class_meetings SET lecturer_id = NULL WHERE id = :id'), {'id': lecture.id}); db.commit()
    assert 'R5' in _codes_of(w.setup(sem['id'])['readiness'])
    with SessionLocal() as db:
        db.execute(text('UPDATE class_meetings SET lecturer_id = :l WHERE id = :id'), {'l': lecturer, 'id': lecture.id})
        db.execute(text("UPDATE enrolments SET class_group = 'G2' WHERE student_id = :s"), {'s': student}); db.commit()
    assert _codes_of(w.setup(sem['id'])['readiness']) == {'R6'}       # R6 (defensive): enrolment out of step
    with SessionLocal() as db:
        db.execute(text("UPDATE enrolments SET class_group = 'G1' WHERE student_id = :s"), {'s': student}); db.commit()
    extra = w.students(25)
    with SessionLocal() as db:                                         # R7 (defensive): over capacity, written directly
        for student_id in extra:
            db.add(SemesterGroupMember(semester_id=sem['id'], student_id=student_id, class_group='G1'))
        db.commit()
    assert 'R7' in _codes_of(w.setup(sem['id'])['readiness'])
    with SessionLocal() as db:
        db.query(SemesterGroupMember).filter(SemesterGroupMember.student_id.in_(extra)).delete(synchronize_session=False); db.commit()
    tut_g1 = meeting(x, 'Tutor', 'G1')
    with SessionLocal() as db:                                         # R8 (defensive): a clash written past the API
        db.execute(text('UPDATE class_meetings SET day = :d, start = :s, "end" = :e WHERE id = :id'),
                   {'d': lecture.day, 's': lecture.start, 'e': lecture.end, 'id': tut_g1.id}); db.commit()
    assert _codes_of(w.setup(sem['id'])['readiness']) == {'R8'}
    with SessionLocal() as db:
        db.execute(text('UPDATE class_meetings SET day = :d, start = :s, "end" = :e WHERE id = :id'),
                   {'d': tut_g1.day, 's': tut_g1.start, 'e': tut_g1.end, 'id': tut_g1.id}); db.commit()
    assert w.setup(sem['id'])['readiness']['ready'] is True
    invariant(sem['id'])


def _place_classes(course_ids, semester_start, day):
    """Put the courses' classes on `day`'s weekday 08:00-10:00, existing since the semester start (no queued versions), so the
    lifecycle loop owes them."""
    weekday = DAYS[day.weekday()]
    since = datetime.combine(semester_start - timedelta(days=1), time(0))
    with SessionLocal() as db:
        ids = [m for (m,) in db.query(ClassMeeting.id).filter(ClassMeeting.course_id.in_(course_ids))]
        db.execute(text('UPDATE class_meetings SET day = :d, start = \'08:00\', "end" = \'10:00\', effective_from = :f WHERE id = ANY(:ids)'),
                   {'d': weekday, 'f': since, 'ids': ids})
        db.execute(text('DELETE FROM teaching_rule_versions WHERE meeting_id = ANY(:ids)'), {'ids': ids})
        db.commit()


def _incomplete_and_complete(w):
    """S_bad: a Tutorial for G1 only while G1 and G2 exist (R4). S_ok (another programme): a Lecture. Both started 8 days ago."""
    x = w.course('X')
    bad = w.semester([x])
    w.group(bad['id']), w.group(bad['id'])
    s_bad = w.students(1, users=True)[0]
    w.place(bad['id'], s_bad, 'G1')
    tutor, tutor_headers = w.staff('A')
    w.teach(bad['id'], x, 'Tutor', 'G1', tutor)
    other = World(w.c)
    y = other.course('Y')
    ok = other.semester([y])
    other.group(ok['id'])
    s_ok = other.students(1, users=True)[0]
    other.place(ok['id'], s_ok, 'G1')
    lecturer, lecturer_headers = other.staff('B')
    other.teach(ok['id'], y, 'Lecture', None, lecturer)
    assert start(bad['id'], days_ago=8) is False
    assert start(ok['id'], days_ago=8) is True
    return dict(x=x, y=y, bad=bad, ok=ok, s_bad=s_bad, s_ok=s_ok, tutor=tutor, tutor_headers=tutor_headers,
                lecturer=lecturer, lecturer_headers=lecturer_headers, other=other)


def test_t14_an_incomplete_semester_is_frozen_not_running_and_creates_no_class_while_a_complete_one_runs(w):
    from domain.scheduler import get_course_group_slots
    from domain.session_sync import _sync_class_sessions_now
    d = _incomplete_and_complete(w)
    with SessionLocal() as db:
        bad, ok = db.get(AcademicSemester, d['bad']['id']), db.get(AcademicSemester, d['ok']['id'])
        bad_start, ok_start = bad.start_date, ok.start_date
        assert (bad.operational, ok.operational) == (False, True)
        freeze_log = db.query(AuditLog.details).filter(AuditLog.action == 'FREEZE_SEMESTER', AuditLog.details.like(f"{bad.name}%")).scalar()
        assert 'not running' in freeze_log and 'R4' in freeze_log
    assert freeze_started_semesters() == 0                              # frozen once; never re-evaluated
    _place_classes([d['x']], bad_start, today() - timedelta(days=1))
    _place_classes([d['y']], ok_start, today() - timedelta(days=1))
    with SessionLocal() as db:
        assert get_course_group_slots(db, d['x'], 'G1') == []          # the gate: no slot for a non-operational semester
        assert len(get_course_group_slots(db, d['y'], 'All')) == 1     # positive control
        _sync_class_sessions_now(db)                                    # the lifecycle loop
    assert count(ClassSession, ClassSession.course_id == d['x']) == 0  # no scheduled or needs-attention rows
    assert count(ClassSession, ClassSession.course_id == d['y'], ClassSession.status == 'needs_attention') >= 1   # runs as before
    with SessionLocal() as db:
        _sync_class_sessions_now(db)                                    # a second pass (end-of-day absences) still writes nothing
        records = db.query(AttendanceRecord).join(ClassSession, ClassSession.id == AttendanceRecord.session_id).filter(
            ClassSession.course_id == d['x']).count()
    assert records == 0
    # Manual open is refused (there is no class to open), the staff Today list shows none and does not fail.
    _place_classes([d['x']], bad_start, today())
    response = w.c.post('/sessions/open', json={'course_id': d['x'], 'class_group': 'G1'}, headers=d['tutor_headers'])
    # A3 (2026-12-06): still refused with no class row, now with the reason (was 'No matching class is scheduled today').
    assert response.status_code == 400 and 'not running' in response.json()['detail'], response.text
    today_list = w.c.get('/sessions/today', headers=d['tutor_headers'])
    assert today_list.status_code == 200 and not [row for row in today_list.json() if row['course_id'] == d['x']], today_list.text
    assert count(ClassSession, ClassSession.course_id == d['x']) == 0
    # DB-6: a direct insert is refused for a non-operational semester and for a course without semester, accepted for a running one.
    draft = w.course('D')
    for course_id in (d['x'], draft):
        with SessionLocal() as db, pytest.raises(IntegrityError, match='running semester'):
            db.add(ClassSession(course_id=course_id, class_group='G1', status='scheduled', is_open=False,
                                scheduled_start=datetime.utcnow(), scheduled_end=datetime.utcnow() + timedelta(hours=1)))
            db.commit()
    with SessionLocal() as db:
        db.add(ClassSession(course_id=d['y'], class_group='All', status='cancelled', is_open=False,
                            scheduled_start=datetime.utcnow() + timedelta(days=30), scheduled_end=datetime.utcnow() + timedelta(days=30, hours=1)))
        db.commit()
    # Staff and students get the "not running" 403; the running semester opens for its people.
    for headers in (d['tutor_headers'], w.student_headers(d['s_bad'])):
        response = w.c.get(f"/timetable/semesters/{d['bad']['id']}", headers=headers)
        assert response.status_code == 403 and 'not running' in response.json()['detail'], response.text
        listed = w.c.get('/timetable/semesters', headers=headers).json()
        assert next(r for r in listed if r['id'] == d['bad']['id'])['can_view'] is False
    assert w.c.get(f"/timetable/semesters/{d['ok']['id']}", headers=d['lecturer_headers']).status_code == 200
    assert w.c.get(f"/timetable/semesters/{d['ok']['id']}", headers=w.student_headers(d['s_ok'])).status_code == 200
    courses = w.c.get('/students/me/courses', headers=w.student_headers(d['s_bad']))
    assert courses.status_code == 200 and d['x'] not in {c.get('course_id', c.get('id')) for c in courses.json()}, courses.text
    # The admin may still read it (read-only).
    rows = w.api('GET', f"/admin/timetable?semester_id={d['bad']['id']}&programme_id={w.programme}")
    assert rows and all(r['editable'] is False for r in rows)
    m = meeting(d['x'], 'Tutor', 'G1')
    w.api('PUT', f'/admin/timetable/{m.id}', {'day': 'Monday', 'start': '08:00', 'end': '10:00', 'room': 'R'}, expected=409)
    # Notices still work.
    notice = w.c.post('/lecturers/me/course-announcements', data={'course_id': d['x'], 'target_group': 'G1', 'title': 'V2 notice',
                                                                  'content': 'Still delivered'}, headers=d['tutor_headers'])
    assert notice.status_code == 201, notice.text
    assert notice.json()['recipient_count'] >= 1


def test_t14b_a_not_running_semester_without_history_may_be_rescheduled_never_one_that_ran(w):
    d = _incomplete_and_complete(w)
    bad = w.api('GET', '/admin/semesters')
    bad = next(s for s in bad if s['id'] == d['bad']['id'])
    assert bad['setup']['state'] == 'not_running'

    def body(semester, start_offset, **extra):
        return {'programme_id': semester['programme_id'], 'name': semester['name'], 'start_date': str(today() + timedelta(days=start_offset)),
                'semester_type': 'long', 'course_ids': semester['course_ids'], **extra}

    def refused(semester, payload, status=409):
        before = snapshot(semester['id'])
        with SessionLocal() as db:
            was = db.get(AcademicSemester, semester['id']).operational
        w.api('PUT', f"/admin/semesters/{semester['id']}", payload, status)
        assert snapshot(semester['id']) == before
        with SessionLocal() as db:
            assert db.get(AcademicSemester, semester['id']).operational is was

    ok = next(s for s in d['other'].api('GET', '/admin/semesters') if s['id'] == d['ok']['id'])
    refused(ok, body(ok, 1))                                            # operational TRUE never qualifies
    refused(bad, body(bad, 0))                                          # start today
    refused(bad, body(bad, 1, name='Renamed'))                          # only dates and type may change
    earlier = w.semester([], offset=100)                                # disjoint today; overlaps a move to day 99
    refused(bad, body(bad, 99))
    w.api('DELETE', f"/admin/semesters/{earlier['id']}")
    # A teacher/room clash with another programme's semester that the new dates would overlap.
    third = World(w.c)
    z = third.course('Z')
    z_sem = third.semester([z], offset=100)
    third.teach(z_sem['id'], z, 'Lecture', None, d['tutor'])
    tut = meeting(d['x'], 'Tutor', 'G1')
    third.api('PUT', f'/admin/timetable/{meeting(z).id}', {'day': tut.day, 'start': tut.start, 'end': tut.end, 'room': tut.room})
    refused(bad, body(bad, 95))
    third.api('DELETE', f'/admin/timetable/{meeting(z).id}')
    # History blocks it: a request, then a session.
    with SessionLocal() as db:
        request = AttendanceRequest(student_id=d['s_bad'], course_id=d['x'], request_type='leave', reason='V2', start_date=today(), end_date=today())
        db.add(request); db.commit(); request_id = request.id
    refused(bad, body(bad, 1))
    with SessionLocal() as db:
        db.query(AttendanceRequest).filter_by(id=request_id).delete(); db.commit()
    # QA-01: a date-based request (NULL course, what the MC form writes) of a member, inside the original dates, is history too.
    # Controls that stay in place through the success below: the same student outside the dates, an unrelated student inside them.
    with SessionLocal() as db:
        bad_start = db.get(AcademicSemester, bad['id']).start_date
        db.add_all([AttendanceRequest(student_id=d['s_bad'], course_id=None, request_type='leave', reason='V2 outside',
                                      start_date=bad_start - timedelta(days=20), end_date=bad_start - timedelta(days=1)),
                    AttendanceRequest(student_id=d['s_ok'], course_id=None, request_type='leave', reason='V2 unrelated',
                                      start_date=today(), end_date=today())])
        inside = AttendanceRequest(student_id=d['s_bad'], course_id=None, request_type='leave', reason='V2 inside',
                                   start_date=bad_start - timedelta(days=2), end_date=bad_start)
        db.add(inside); db.commit(); request_id = inside.id
    refused(bad, body(bad, 1))
    refused(bad, body(bad, 3))                                          # moving away from the leave does not help
    with SessionLocal() as db:
        db.query(AttendanceRequest).filter_by(id=request_id).delete(); db.commit()
    lesson = seed_session(d['x'])
    refused(bad, body(bad, 1))
    with SessionLocal() as db:
        db.query(ClassSession).filter_by(id=lesson).delete(); db.commit()
    # Success: upcoming again, operational NULL, setup reopens; frozen again only at its new start.
    moved = w.api('PUT', f"/admin/semesters/{bad['id']}", body(bad, 1))
    assert (moved['status'], moved['operational'], moved['start_date']) == ('upcoming', None, str(today() + timedelta(days=1)))
    with SessionLocal() as db:
        assert db.query(AuditLog).filter(AuditLog.action == 'RESCHEDULE_SEMESTER', AuditLog.details.like(f"%{bad['id']}%")).count() == 1
    w.teach(bad['id'], d['x'], 'Tutor', 'G2', d['tutor'])
    assert w.setup(bad['id'])['readiness']['ready'] is True
    freeze_started_semesters()                                          # not due before its new start
    with SessionLocal() as db:
        assert db.get(AcademicSemester, bad['id']).operational is None
    # A semester that ran is refused even after it ended.
    start(ok['id'], ended=True)
    ok = next(s for s in d['other'].api('GET', '/admin/semesters') if s['id'] == d['ok']['id'])
    assert ok['status'] == 'ended'
    refused(ok, body(ok, 1))
    invariant(bad['id'])


def test_t15_moving_semester_dates_into_a_teacher_or_room_clash_is_refused(w):
    x = w.course('X')
    first = w.semester([x], offset=1)
    teacher, _ = w.staff('T')
    w.teach(first['id'], x, 'Lecture', None, teacher)
    lecture_x = meeting(x)
    other = World(w.c)
    y = other.course('Y')
    second = other.semester([y], offset=200)                            # disjoint: may share slot, room and teacher
    other.teach(second['id'], y, 'Lecture', None, teacher)
    other.api('PUT', f'/admin/timetable/{meeting(y).id}', {'day': lecture_x.day, 'start': lecture_x.start, 'end': lecture_x.end, 'room': lecture_x.room})
    before = snapshot(second['id'])
    response = w.c.put(f"/admin/semesters/{second['id']}", json={'programme_id': other.programme, 'name': second['name'],
                       'start_date': str(today() + timedelta(days=5)), 'semester_type': 'long', 'course_ids': [y]}, headers=other.admin)
    assert response.status_code == 409, response.text
    detail = response.json()['detail']
    assert 'Room' in detail and 'teacher' in detail
    assert snapshot(second['id']) == before
    with SessionLocal() as db:
        assert str(db.get(AcademicSemester, second['id']).start_date) == second['start_date']


def _admin_user(db, world):
    return db.get(User, world.admin_id)


def test_t16_concurrent_writes_serialise(w):
    # 25th and 26th placements at the same moment leave exactly 25 members.
    x = w.course('X')
    sem = w.semester([x])
    w.group(sem['id'])
    people = w.students(26)
    for student_id in people[:24]:
        w.place(sem['id'], student_id, 'G1')
    barrier, outcomes = threading.Barrier(2), []

    def place(student_id):
        with SessionLocal() as db:
            barrier.wait()
            try:
                programme_groups.place_student(db, _admin_user(db, w), sem['id'], student_id, 'G1')
                outcomes.append(200)
            except HTTPException as error:
                outcomes.append(error.status_code)

    threads = [threading.Thread(target=place, args=(s,)) for s in people[24:]]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert sorted(outcomes) == [200, 409]
    assert count(SemesterGroupMember, SemesterGroupMember.semester_id == sem['id']) == 25
    invariant(sem['id'])
    # Two programmes placing a class for the same teacher at once: no double booking.
    teacher, _ = w.staff('Shared')
    other = World(w.c)
    y = other.course('Y')
    other_sem = other.semester([y], offset=2)
    barrier, outcomes = threading.Barrier(2), []

    def teach(world, semester_id, course_id):
        with SessionLocal() as db:
            barrier.wait()
            try:
                set_class_teacher(db, _admin_user(db, world), semester_id, course_id, 'Lecture', None, teacher)
                outcomes.append(200)
            except HTTPException as error:
                outcomes.append(error.status_code)

    threads = [threading.Thread(target=teach, args=args) for args in ((w, sem['id'], x), (other, other_sem['id'], y))]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert sorted(outcomes) == [200, 200]
    assert not _overlap(meeting(x), meeting(y))                         # the same teacher is never booked twice
    # A group delete racing a teaching write never leaves a class in a deleted group.
    for _ in range(4):
        group = w.group(sem['id'])['class_group']
        tutor, _ = w.staff('Racer')
        barrier = threading.Barrier(2)

        def delete():
            with SessionLocal() as db:
                barrier.wait()
                try:
                    programme_groups.delete_group(db, _admin_user(db, w), sem['id'], group)
                except HTTPException:
                    pass

        def assign():
            with SessionLocal() as db:
                barrier.wait()
                try:
                    set_class_teacher(db, _admin_user(db, w), sem['id'], x, 'Tutor', group, tutor)
                except HTTPException:
                    pass

        threads = [threading.Thread(target=delete), threading.Thread(target=assign)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        with SessionLocal() as db:
            exists = db.query(SemesterGroup).filter_by(semester_id=sem['id'], class_group=group).count() == 1
            classes = db.query(ClassMeeting).filter_by(course_id=x, class_group=group).count()
        assert exists or classes == 0, f'{group} was deleted but still has {classes} class(es)'
        if classes:
            w.teach(sem['id'], x, 'Tutor', group, None)
        if exists:
            w.api('DELETE', f"/admin/semesters/{sem['id']}/class-groups/{group}")


# ---------------------------------------------------------------- B3: closed paths, guards, history

LOCK_WRITES = [
    ('PUT', '/admin/semesters/{s}', 'edit'),
    ('DELETE', '/admin/semesters/{s}', None),
    ('POST', '/admin/semesters/{s}/class-groups', None),
    ('DELETE', '/admin/semesters/{s}/class-groups/G1', None),
    ('PUT', '/admin/semesters/{s}/groups/{student}', {'class_group': 'G1'}),
    ('DELETE', '/admin/semesters/{s}/groups/{member}', None),
    ('POST', '/admin/semesters/{s}/groups', 'carry'),
    ('PUT', '/admin/semesters/{s}/teaching', 'teach'),
    ('PUT', '/admin/timetable/{meeting}', {'day': 'Friday', 'start': '20:00', 'end': '22:00', 'room': 'Lock room'}),
    ('DELETE', '/admin/timetable/{meeting}', None),
    ('DELETE', '/admin/courses/{course}', None),
]

REMOVED = [
    ('POST', '/admin/enrolments'), ('DELETE', '/admin/enrolments/{x}'), ('POST', '/admin/student-allocations'),
    ('PUT', '/enrolments/{x}/group'), ('POST', '/lecturers/me/enrolments'), ('POST', '/admin/assignments'),
    ('POST', '/admin/assignments/batch'), ('PUT', '/admin/assignments/roles'), ('DELETE', '/admin/assignments/{x}'),
    ('GET', '/admin/assignments/impact'), ('POST', '/admin/semesters/rollover-preview'), ('GET', '/admin/lookup/allocation'),
]


@pytest.mark.parametrize('ended', [False, True], ids=['active', 'ended'])
def test_t10_every_lock_path_refuses_a_started_semester_and_removed_paths_are_gone(w, ended):
    x = w.course('X')
    sem = w.semester([x])
    w.group(sem['id'])
    member, outsider = w.students(2)
    w.place(sem['id'], member, 'G1')
    teacher, staff_headers = w.staff()
    w.teach(sem['id'], x, 'Lecture', None, teacher)
    source = World(w.c)
    assert start(sem['id'], ended=ended) is True
    m = meeting(x)
    with SessionLocal() as db:
        db.execute(text('INSERT INTO semester_groups (id, semester_id, class_group) VALUES (:i, :s, \'G7\')'), {'i': str(uuid4()), 's': sem['id']})
        db.commit()
    sem = next(s for s in w.api('GET', '/admin/semesters') if s['id'] == sem['id'])
    before = snapshot(sem['id'])
    for method, path, body in LOCK_WRITES:
        url = path.format(s=sem['id'], student=outsider, member=member, meeting=m.id, course=x)
        if body == 'edit':
            body = {'programme_id': w.programme, 'name': sem['name'] + ' x', 'start_date': str(today() + timedelta(days=400)),
                    'semester_type': 'long', 'course_ids': sem['course_ids']}
        elif body == 'carry':
            body = {'source_semester_id': source.semester()['id'], 'fingerprint': '0' * 64, 'rows': [{'student_id': outsider, 'class_group': 'G1'}]}
        elif body == 'teach':
            body = {'course_id': x, 'role': 'Lecture', 'lecturer_id': None}
        response = w.c.request(method, url, json=body, headers=w.admin)
        assert response.status_code == 409, f'{method} {url}: {response.status_code} {response.text}'
        assert snapshot(sem['id']) == before, f'{method} {url} changed rows'
    w.api('DELETE', f"/admin/semesters/{sem['id']}/class-groups/G7", expected=409)
    for method, path in REMOVED:
        for headers in (w.admin, staff_headers):
            response = w.c.request(method, path.format(x=uuid4()), json={}, headers=headers)
            assert response.status_code in (404, 405), f'{method} {path}: {response.status_code}'
    invariant(sem['id'])


def test_t13_programme_change_is_refused_while_the_student_has_an_upcoming_or_running_group(w):
    x = w.course('X')
    sem = w.semester([x])
    w.group(sem['id'])
    student = w.students(1)[0]
    other_programme = w.api('POST', '/admin/programmes', {'code': f'O{w.tag.upper()}', 'name': 'Other'}, 201)['id']
    w.place(sem['id'], student, 'G1')
    w.api('PUT', f'/admin/students/{student}/programme', {'programme_id': other_programme}, expected=409)
    start(sem['id'])
    w.api('PUT', f'/admin/students/{student}/programme', {'programme_id': other_programme}, expected=409)
    with SessionLocal() as db:
        assert db.get(Student, student).programme_id == w.programme
    start(sem['id'], ended=True)                                        # an ended semester is history only
    w.api('PUT', f'/admin/students/{student}/programme', {'programme_id': other_programme})
    loose = w.students(1, programme=False)[0]
    fresh = w.semester([], offset=300)
    w.group(fresh['id'])
    w.place(fresh['id'], loose, 'G1')                                   # placing a student without programme sets it
    with SessionLocal() as db:
        assert db.get(Student, loose).programme_id == w.programme


def test_t18_route_inventory_of_academic_writes_equals_the_allowlist():
    import main
    pattern = re.compile(r'^/(admin/(programmes|courses|semesters|assignments|enrolments|timetable|student-allocations|lookup)'
                         r'|enrolments|lecturers/me/enrolments)|/programme$|/groups?(/|$)|/class-groups|/teaching|/timetable')
    found = {(method, route.path) for route in main.app.routes for method in getattr(route, 'methods', set()) or set()
             if method in {'POST', 'PUT', 'PATCH', 'DELETE'} and pattern.search(route.path)}
    expected = {
        ('POST', '/admin/programmes'), ('PUT', '/admin/programmes/{programme_id}'), ('DELETE', '/admin/programmes/{programme_id}'),
        ('POST', '/admin/courses'), ('PUT', '/admin/courses/{course_id}'), ('DELETE', '/admin/courses/{course_id}'),
        ('POST', '/admin/semesters'), ('PUT', '/admin/semesters/{semester_id}'), ('DELETE', '/admin/semesters/{semester_id}'),
        ('POST', '/admin/semesters/group-preview'), ('POST', '/admin/semesters/{semester_id}/groups'),
        ('PUT', '/admin/semesters/{semester_id}/groups/{student_id}'), ('DELETE', '/admin/semesters/{semester_id}/groups/{student_id}'),
        ('POST', '/admin/semesters/{semester_id}/class-groups'), ('DELETE', '/admin/semesters/{semester_id}/class-groups/{class_group}'),
        ('PUT', '/admin/semesters/{semester_id}/teaching'),
        ('PUT', '/admin/timetable/{meeting_id}'), ('DELETE', '/admin/timetable/{meeting_id}'),
        ('PUT', '/admin/students/{student_id}/programme'),
    }
    print('academic write routes:', sorted(found))
    assert found == expected


def test_t19_history_is_protected(w):
    x = w.course('X')
    sem = w.semester([x])
    w.group(sem['id'])
    taught, opener, idle = w.staff('Taught')[0], w.staff('Opener')[0], w.staff('Idle')[0]
    w.teach(sem['id'], x, 'Lecture', None, taught)
    with_record, with_request, with_running_group, plain = w.students(4)
    for student_id in (with_record, with_request, with_running_group, plain):
        w.place(sem['id'], student_id, 'G1')
    # Staff with a class (and so a course they own) is refused; the course survives untouched.
    w.api('DELETE', f'/admin/staff/{taught}', expected=409)
    with SessionLocal() as db:
        assert db.get(Course, x).lecturer_id == taught and db.get(Lecturer, taught) is not None
    # Staff who only opened a class (session history) is refused too.
    lesson = seed_session(x, group='All')
    with SessionLocal() as db:
        user_id = db.get(Lecturer, opener).user_id
        db.get(ClassSession, lesson).opened_by_user_id = user_id
        db.commit()
    w.api('DELETE', f'/admin/staff/{opener}', expected=409)
    assert count(Lecturer, Lecturer.id == opener) == 1
    w.api('DELETE', f'/admin/staff/{idle}')
    assert count(Course, Course.id == x) == 1
    # Students: an attendance record or a request is history.
    with SessionLocal() as db:
        db.add(AttendanceRecord(session_id=lesson, student_id=with_record, status='present'))
        db.add(AttendanceRequest(student_id=with_request, course_id=x, request_type='leave', reason='V2', start_date=today(), end_date=today()))
        db.commit()
    w.api('DELETE', f'/admin/students/{with_record}', expected=409)
    w.api('DELETE', f'/admin/students/{with_request}', expected=409)
    # A student without history and only an upcoming group may be deleted; membership and enrolments go with them.
    w.api('DELETE', f'/admin/students/{plain}')
    assert count(SemesterGroupMember, SemesterGroupMember.student_id == plain) == 0
    assert count(Enrolment, Enrolment.student_id == plain) == 0
    # A course or semester with sessions is refused (the course is in an upcoming semester, so only its history stops it).
    w.api('DELETE', f'/admin/courses/{x}', expected=409)
    w.api('DELETE', f"/admin/semesters/{sem['id']}", expected=409)
    assert count(ClassSession, ClassSession.id == lesson) == 1
    # A group in a started semester protects the student even without attendance.
    with SessionLocal() as db:
        db.query(ClassSession).filter_by(id=lesson).delete()
        db.query(AttendanceRecord).filter_by(student_id=with_record).delete()
        db.commit()
    start(sem['id'])
    w.api('DELETE', f'/admin/students/{with_running_group}', expected=409)
    assert count(Student, Student.id == with_running_group) == 1
    invariant(sem['id'])


def test_programme_edit_and_guarded_delete(w):
    """UAT-001 (Programme Edit) and #3: a programme with a semester, course or student is not deleted."""
    edited = w.api('PUT', f'/admin/programmes/{w.programme}', {'code': f'E{w.tag.upper()}', 'name': 'Edited'})
    assert edited['name'] == 'Edited'
    course = w.course('X')
    w.api('DELETE', f'/admin/programmes/{w.programme}', expected=409)
    w.api('DELETE', f'/admin/courses/{course}')
    sem = w.semester([])
    w.api('DELETE', f'/admin/programmes/{w.programme}', expected=409)
    w.api('DELETE', f"/admin/semesters/{sem['id']}")
    student = w.students(1)[0]
    w.api('DELETE', f'/admin/programmes/{w.programme}', expected=409)
    w.api('DELETE', f'/admin/students/{student}')
    w.api('DELETE', f'/admin/programmes/{w.programme}')
    assert count(Programme, Programme.id == w.programme) == 0


def test_courses_are_drafts_without_teacher_and_programme_moves_only_while_draft(w):
    other_programme = w.api('POST', '/admin/programmes', {'code': f'Q{w.tag.upper()}', 'name': 'Other'}, 201)['id']
    w.api('POST', '/admin/courses', {'course_code': f'N{w.tag}', 'course_name': 'No programme'}, 400)
    teacher, _ = w.staff()
    w.api('POST', '/admin/courses', {'course_code': f'L{w.tag}', 'course_name': 'Lecturer', 'programme_id': w.programme, 'lecturer_id': teacher}, 400)
    x = w.course('X')
    assert count(ClassMeeting, ClassMeeting.course_id == x) == 0       # no auto Lecture any more
    body = {'course_code': f'X{w.tag.upper()}', 'course_name': 'Renamed', 'programme_id': other_programme}
    assert w.api('PUT', f'/admin/courses/{x}', body)['programme_id'] == other_programme   # a draft may move
    body['programme_id'] = w.programme
    w.api('PUT', f'/admin/courses/{x}', body)
    sem = w.semester([x])
    w.api('PUT', f'/admin/courses/{x}', {**body, 'course_name': 'Renamed again'})          # name/code any time
    w.api('PUT', f'/admin/courses/{x}', {**body, 'programme_id': other_programme}, 409)
    w.teach(sem['id'], x, 'Lecture', None, teacher)
    w.api('PUT', f'/admin/courses/{x}', {**body, 'lecturer_id': str(uuid4())}, 409)
    w.api('PUT', f'/admin/courses/{x}', {**body, 'lecturer_id': teacher})                  # unchanged lecturer is accepted
    start(sem['id'])
    w.api('PUT', f'/admin/courses/{x}', {**body, 'course_name': 'Still editable'})


# ---------------------------------------------------------------- Independent QA findings (QA-02 to QA-05)

def test_qa02_recovery_refuses_a_member_who_moved_to_another_programme_and_keeps_the_history(w):
    """A never-run semester that ended may not be rescheduled while one of its members now belongs to another programme: the move
    (legitimate after the end) and the old membership both stay. Once the student is back in the programme, recovery works."""
    course = w.course('M')
    term = w.semester([course], kind='short')
    w.group(term['id'])
    student = w.students(1)[0]
    w.place(term['id'], student, 'G1')
    assert start(term['id'], ended=True) is False
    other = World(w.c)
    w.api('PUT', f'/admin/students/{student}/programme', {'programme_id': other.programme})      # allowed: the semester ended
    before = snapshot(term['id'])
    response = w.c.put(f"/admin/semesters/{term['id']}", headers=w.admin, json={
        'programme_id': w.programme, 'name': term['name'], 'start_date': str(today() + timedelta(days=2)),
        'semester_type': 'short', 'course_ids': [course]})
    assert response.status_code == 409 and 'no longer in this programme' in response.json()['detail'], response.text
    assert snapshot(term['id']) == before
    with SessionLocal() as db:
        row = db.get(AcademicSemester, term['id'])
        assert row.operational is False and row.end_date < today()
        assert db.get(Student, student).programme_id == other.programme
        assert db.query(SemesterGroupMember).filter_by(semester_id=term['id'], student_id=student).count() == 1
    assert (course, 'G1') in enrolments_of(student)
    w.api('PUT', f'/admin/students/{student}/programme', {'programme_id': w.programme})
    moved = w.edit(term, start_date=str(today() + timedelta(days=2)), semester_type='short', course_ids=[course])
    assert (moved['status'], moved['operational']) == ('upcoming', None)
    invariant(term['id'])


@pytest.mark.parametrize('phase', ['upcoming', 'running', 'ended_today', 'ended'])
def test_qa04_carry_forward_needs_a_completed_source(w, phase):
    course = w.course('S')
    source = w.semester([course], kind='short')
    w.group(source['id'])
    student = w.students(1)[0]
    w.place(source['id'], student, 'G1')
    w.teach(source['id'], course, 'Lecture', None, w.staff()[0])
    own_room(w, course)
    if phase == 'ended':
        assert start(source['id'], ended=True) is True
    elif phase in ('running', 'ended_today'):
        assert start(source['id']) is True
        if phase == 'ended_today':                                      # inclusive Malaysia end date: still running today
            with SessionLocal() as db:
                row = db.get(AcademicSemester, source['id'])
                row.start_date, row.end_date = today() - timedelta(days=47), today()
                db.commit()
    target_course = w.course('U')
    target = w.semester([target_course], offset=110)
    preview = _preview(w, source, target)
    before = snapshot(target['id'])
    rows = [{'student_id': student, 'class_group': 'G1'}]
    if phase != 'ended':
        assert preview['blocking'] == ['The source semester has not ended yet; carry forward only from a completed semester.']
        assert preview['fingerprint'] is None and not preview['proposals']
        w.api('POST', f"/admin/semesters/{target['id']}/groups", {'source_semester_id': source['id'], 'fingerprint': 'x' * 64, 'rows': rows}, 409)
        assert snapshot(target['id']) == before and enrolments_of(student) == {(course, 'G1')}
        return
    assert not preview['blocking']
    w.api('POST', f"/admin/semesters/{target['id']}/groups", {'source_semester_id': source['id'], 'fingerprint': preview['fingerprint'], 'rows': rows})
    assert enrolments_of(student) == {(course, 'G1'), (target_course, 'G1')}
    invariant(target['id'])


def test_qa05_an_enrolment_without_membership_fails_r6_and_freezes_not_running(w):
    course = w.course('R')
    term = w.semester([course], kind='short')
    w.group(term['id'])
    w.place(term['id'], w.students(1)[0], 'G1')
    w.teach(term['id'], course, 'Lecture', None, w.staff()[0])
    own_room(w, course)
    assert w.setup(term['id'])['readiness']['ready'] is True             # control
    outsider = w.students(1)[0]
    with SessionLocal() as db:                                          # schema-valid: no DB rule ties an enrolment to a member
        # Raw SQL: the ORM column default would turn class_group=None into 'G1'.
        db.execute(text('INSERT INTO enrolments(id, student_id, course_id, semester, class_group) '
                        'VALUES (gen_random_uuid(), :s, :c, :term, NULL)'), {'s': outsider, 'c': course, 'term': term['name']})
        db.commit()
    with SessionLocal() as db:
        assert db.query(Enrolment.class_group).filter_by(student_id=outsider, course_id=course).scalar() is None
    readiness = w.setup(term['id'])['readiness']
    assert readiness['ready'] is False and 'R6' in _codes_of(readiness), readiness
    with pytest.raises(AssertionError):
        invariant(term['id'])
    assert start(term['id']) is False


# ---------------------------------------------------------------- QA-03: At-Risk plan for every valid class type

def _single_type_course(w, role, groups=1):
    course = w.course('K')
    term = w.semester([course], kind='short')
    students = w.students(groups)
    for index, student in enumerate(students, 1):
        w.group(term['id'])
        w.place(term['id'], student, f'G{index}')
    teacher = w.staff()[0]
    if role == 'Lecture':
        w.teach(term['id'], course, role, None, teacher)
        own_room(w, course)
    for index in range(1, groups + 1):
        if role != 'Lecture':
            w.teach(term['id'], course, role, f'G{index}', teacher)
            own_room(w, course, role, f'G{index}')
    assert w.setup(term['id'])['readiness']['ready'] is True
    assert start(term['id']) is True
    return course, students


def own_room(w, course_id, role='Lecture', group=None):
    """Give a class a room no other test uses: start() moves dates in SQL, past the clash checks, so shared rooms could clash (R8)."""
    slot = meeting(course_id, role, group)
    w.api('PUT', f'/admin/timetable/{slot.id}', {'day': slot.day, 'start': slot.start, 'end': slot.end, 'room': f'QA-{uuid4().hex[:8]}'})


def _expected_days(term, weekday):
    first = term.start_date + timedelta(days=(DAYS.index(weekday) - term.start_date.weekday()) % 7)
    return [first + timedelta(weeks=n) for n in range((term.end_date - first).days // 7 + 1)]


@pytest.mark.parametrize('role', ['Lecture', 'Tutor', 'Practical'])
def test_qa03_every_single_type_offering_has_a_complete_risk_plan(w, role):
    """D-2 makes every class type optional, so a Tutorial-only or Practical-only offering must get the same plan and assessment as a
    Lecture-only one: every dated weekly obligation from the start to the inclusive end, once each, and no 'Plan Incomplete'."""
    from domain.risk_service import assess_course, get_plan
    course, (student,) = _single_type_course(w, role)
    slot = meeting(course, role, None if role == 'Lecture' else 'G1')
    with SessionLocal() as db:
        offering = db.get(Course, course)
        rows, issue = get_plan(db, offering, publish=False)
        assert issue is None
        days = _expected_days(offering.semester, slot.day)
        assert len(days) == 7                                           # a short semester: 48 days inclusive, one class a week
        group = 'All' if role == 'Lecture' else 'G1'
        assert [(r.meeting_id, r.day, r.class_group, r.start, r.end) for r in rows] == [
            (slot.id, day, group, slot.start, slot.end) for day in days]
        enrolments = db.query(Enrolment).filter_by(course_id=course).all()
        [(enrolment, assessment)] = list(assess_course(db, offering, enrolments, semester_ended=False))
        assert enrolment.student_id == student
        assert (assessment['assessment_source'], assessment['risk_factors']) == ('No Attendance Data', 'No eligible classes have completed')


@pytest.mark.parametrize('role', ['Lecture', 'Tutor'])
def test_qa03_timetable_history_that_starts_late_is_still_plan_incomplete(w, role):
    """The historical-coverage check stays: a Lecture whose history begins after the start (as before V2), or, without a Lecture,
    any group whose class history begins after the start (G2 here while G1 is covered), leaves the plan incomplete."""
    from domain.risk_service import get_plan
    from db.models import TeachingRuleVersion
    course, _ = _single_type_course(w, role, groups=2)
    late = meeting(course, role, None if role == 'Lecture' else 'G2')
    with SessionLocal() as db:
        term = db.get(Course, course).semester
        db.query(TeachingRuleVersion).filter_by(meeting_id=late.id).update({'effective_date': term.start_date + timedelta(days=8)})
        db.commit()
        rows, issue = get_plan(db, db.get(Course, course), publish=False)
        assert issue == 'Timetable history does not establish a plan from the start of the semester'


# ---------------------------------------------------------------- Final approved fixes (2026-12-06): A1 and A3

def test_a1_dashboard_enrolment_count_follows_the_read_scope(w):
    """CSQA-01: "Total Enrolled" counts the unique students a teacher may read (CM-7 Option A), as Analytics and At-Risk do:
    a Lecture covers every group, a Tutorial/Practical only its own group, several assignments are a union, and a student in two
    of the teacher's courses counts once."""
    c1, c2 = w.course('P'), w.course('Q')
    sem = w.semester([c1, c2])
    w.group(sem['id']), w.group(sem['id'])
    s1, s2, s3, s4 = w.students(4)
    for student, group in ((s1, 'G1'), (s2, 'G1'), (s3, 'G2'), (s4, 'G2')):
        w.place(sem['id'], student, group)                            # every student is in both courses (AC-02..05)
    (lecturer, h_lecturer), (tutor_a, h_a), (tutor_b, h_b), (mixed, h_mixed) = (w.staff(n) for n in ('L', 'A', 'B', 'M'))
    w.teach(sem['id'], c1, 'Lecture', None, lecturer)
    w.teach(sem['id'], c1, 'Tutor', 'G1', tutor_a)
    w.teach(sem['id'], c1, 'Tutor', 'G2', tutor_b)
    w.teach(sem['id'], c2, 'Practical', 'G1', tutor_a)                # A: two courses, the same two G1 students
    w.teach(sem['id'], c2, 'Practical', 'G2', mixed)
    # M also gives the Lecture of a course in another programme's semester (3 students in two groups).
    other = World(w.c)
    d1 = other.course('R')
    other_sem = other.semester([d1], offset=2)
    other.group(other_sem['id']), other.group(other_sem['id'])
    o1, o2, o3 = other.students(3)
    for student, group in ((o1, 'G1'), (o2, 'G1'), (o3, 'G2')):
        other.place(other_sem['id'], student, group)
    other.teach(other_sem['id'], d1, 'Lecture', None, mixed)
    for world, course, role, group in ((w, c1, 'Lecture', None), (w, c1, 'Tutor', 'G1'), (w, c1, 'Tutor', 'G2'),
                                       (w, c2, 'Practical', 'G1'), (w, c2, 'Practical', 'G2'), (other, d1, 'Lecture', None)):
        own_room(world, course, role, group)
    assert start(sem['id']) is True and start(other_sem['id']) is True

    def summary(headers):
        response = w.c.get('/lecturers/me/dashboard-summary', headers=headers)
        assert response.status_code == 200, response.text
        return response.json()

    assert summary(h_lecturer)['total_enrolled'] == 4                 # Lecture: every group
    assert summary(h_a)['total_enrolled'] == 2                        # G1 only, counted once across C1 and C2
    assert summary(h_b)['total_enrolled'] == 2                        # G2 only
    assert summary(h_mixed)['total_enrolled'] == 5                    # union: G2 of C2 (2) + all of D1 (3)
    # The same numbers the student-read scope gives (Analytics/At-Risk), and the rest of the response is unchanged.
    a = summary(h_a)
    assert (a['my_courses'], a['roster_classes']) == (2, 2)
    with SessionLocal() as db:
        from domain.risk_access import scoped_enrolments
        user_a = db.query(User).join(Lecturer, Lecturer.user_id == User.id).filter(Lecturer.id == tutor_a).one()
        assert {e.student_id for e in scoped_enrolments(db, user_a)} == {s1, s2}
    # After the semester ends the teacher's current scope is empty (P1: no new historical access).
    start(sem['id'], ended=True)
    assert summary(h_a)['total_enrolled'] == 0


def _class_now(course_id, role, group):
    """Put one class on today's weekday around the current campus time (live since before the semester), so it is openable now."""
    now = campus_now()
    if now.hour == 23 and now.minute >= 30:
        pytest.skip('Too close to midnight to place an openable class today (reported as skipped, not passed)')
    begin, end = now - timedelta(minutes=10), min(now + timedelta(minutes=30), now.replace(hour=23, minute=59))
    slot = meeting(course_id, role, group)
    with SessionLocal() as db:
        since = datetime.combine(db.get(Course, course_id).semester.start_date - timedelta(days=1), time(0))
        db.execute(text('UPDATE class_meetings SET day = :d, start = :s, "end" = :e, effective_from = :f WHERE id = :id'),
                   {'d': DAYS[now.weekday()], 's': begin.strftime('%H:%M'), 'e': end.strftime('%H:%M'), 'f': since, 'id': slot.id})
        db.execute(text('DELETE FROM teaching_rule_versions WHERE meeting_id = :id'), {'id': slot.id})
        db.commit()
    return slot


def test_a3_opening_a_class_of_a_not_running_semester_says_why(w):
    """CSQA-03: the refusal stays (400, no class row), but an authorised teacher is told the semester is not running; someone
    outside the course still gets only the 403; a running semester opens as before; an unknown group keeps the old message."""
    from domain.timetable_access import NOT_RUNNING
    d = _incomplete_and_complete(w)
    _class_now(d['x'], 'Tutor', 'G1')
    for body in ({'course_id': d['x'], 'class_group': 'G1'},
                 {'course_id': d['x'], 'class_group': 'G1', 'meeting_id': meeting(d['x'], 'Tutor', 'G1').id}):
        response = w.c.post('/sessions/open', json=body, headers=d['tutor_headers'])
        assert response.status_code == 400 and response.json()['detail'] == NOT_RUNNING, response.text
    assert count(ClassSession, ClassSession.course_id == d['x']) == 0
    # Unauthorised: a teacher of the other (running) programme learns nothing about this semester.
    response = w.c.post('/sessions/open', json={'course_id': d['x'], 'class_group': 'G1'}, headers=d['lecturer_headers'])
    assert response.status_code == 403 and 'not running' not in response.text and 'setup' not in response.text, response.text
    # Positive control: the running semester's class opens (201); an unknown group keeps "No matching class".
    _class_now(d['y'], 'Lecture', None)
    response = w.c.post('/sessions/open', json={'course_id': d['y'], 'class_group': 'G9'}, headers=d['lecturer_headers'])
    assert response.status_code == 400 and response.json()['detail'] == 'No matching class is scheduled today', response.text
    response = w.c.post('/sessions/open', json={'course_id': d['y'], 'class_group': 'All'}, headers=d['lecturer_headers'])
    assert response.status_code == 201 and response.json()['is_open'] is True, response.text


# FAF-01 (2026-12-06, D-1/P5): an ended semester that never became operational creates no outstanding teaching, even with some
# classes configured; a semester that did run keeps reporting genuinely outstanding teaching (negative controls).
def _faf01_ended(w, offers, extra_courses=0):
    """offers: [(course_tag, role, group)]. Groups G1/G2 with two students each. FIXTURE: the configured semester is moved into
    the past together with its rule effective dates and plan binding; the real freeze and the real background close-out run."""
    from domain.risk_service import process_risk_updates
    courses = {tag: w.course(tag) for tag in sorted({tag for tag, _, _ in offers})}
    for n in range(extra_courses):
        courses[f'EMPTY{n}'] = w.course(f'E{n}')
    term = w.semester(list(courses.values()), kind='short')
    w.group(term['id']), w.group(term['id'])
    for group in ('G1', 'G2'):
        for s in w.students(2, users=True):
            w.place(term['id'], s, group)
    teacher = w.staff('T')[0]
    for tag, role, group in offers:
        w.teach(term['id'], courses[tag], role, group, teacher)
        own_room(w, courses[tag], role, group)
    w.setup(term['id'])
    with SessionLocal() as db:
        row = db.get(AcademicSemester, term['id'])
        length = row.end_date - row.start_date
        start = today() - length - timedelta(days=3)
        row.start_date, row.end_date = start, start + length
        ids = list(courses.values())
        db.execute(text('UPDATE teaching_rule_versions SET effective_date = :d WHERE course_id = ANY(:ids)'), {'d': start, 'ids': ids})
        db.execute(text('UPDATE courses SET plan_recorded_from = :d WHERE id = ANY(:ids)'), {'d': start, 'ids': ids})
        db.commit()
    freeze_started_semesters()
    process_risk_updates(limit=1000)
    with SessionLocal() as db:
        operational = db.get(AcademicSemester, term['id']).operational
    pending = w.c.get('/analytics/pending-teaching', headers=w.admin)
    assert pending.status_code == 200, pending.text
    listed = [p for p in pending.json() if p['course_id'] in courses.values()]
    rows = []
    for course_id in courses.values():
        response = w.c.get('/analytics/risk-scores', params={'course_id': course_id}, headers=w.admin)
        assert response.status_code == 200, response.text
        rows += response.json()
    return operational, listed, rows


@pytest.mark.parametrize('offers,extra', [([('TUT', 'Tutor', 'G1')], 0), ([('LEC', 'Lecture', None)], 1), ([], 1)],
                         ids=['partial_tutorial_G1', 'lecture_plus_course_without_classes', 'control_no_classes'])
def test_faf01_never_operational_semester_has_no_outstanding_teaching(client, offers, extra):
    operational, listed, rows = _faf01_ended(World(client), offers, extra)
    assert operational is False
    assert listed == [], listed
    assert len(rows) == 4 * (len({tag for tag, _, _ in offers}) + extra)
    for row in rows:   # the existing non-operational state: Plan Incomplete, no score, no attendance result
        assert row['assessment_source'] == 'Plan Incomplete', row
        assert row['risk_score'] is None and row['risk_label'] is None and row['attendance_rate'] is None, row


def test_faf01_operational_semester_still_reports_outstanding_teaching(client):
    """Negative control: a semester that became operational but whose classes never took place is genuinely outstanding."""
    operational, listed, rows = _faf01_ended(World(client), [('LEC', 'Lecture', None)])
    assert operational is True
    assert sorted(p['class_group'] for p in listed) == ['G1', 'G2'], listed
    assert all(p['reason'].startswith('not generated') and p['outstanding_minutes'] == p['planned_minutes'] > 0 for p in listed)
    assert len(rows) == 4 and all(r['assessment_source'] == 'Pending Teaching Completion' and r['risk_score'] is None for r in rows)


def test_faf01_stored_closeout_of_a_never_operational_semester_is_not_listed(client):
    """A close-out snapshot stored before the fix (or by any other path) for a never-operational semester is not shown."""
    from db.models import TeachingPlan
    w = World(client)
    operational, listed, _ = _faf01_ended(w, [('LEC', 'Lecture', None)])
    assert operational is True and listed
    course_id = listed[0]['course_id']
    with SessionLocal() as db:   # FIXTURE: the same stored exceptions, but the semester recorded as never operational
        db.get(Course, course_id).semester.operational = False
        db.commit()
    response = w.c.get('/analytics/pending-teaching', headers=w.admin)
    assert response.status_code == 200 and not [p for p in response.json() if p['course_id'] == course_id], response.text
    with SessionLocal() as db:
        assert db.query(TeachingPlan).filter_by(course_id=course_id).count() >= 1   # history kept, only the read is filtered
