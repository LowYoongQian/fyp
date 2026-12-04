"""Multi-Assignment authorization & cross-module QA (2026-12-02) against HEAD 2ef6fb4, synthetic data only.

Why: one staff account can hold several teaching assignments (Lecture/Tutorial/Practical, several groups, several courses).
The finalized rules (FINALIZED_BUSINESS_RULES.md) give two scopes: a student-level READ scope (union of assignments, a Lecture
covers every group, per course) and a class-level OPERATIONAL scope (only the classes of the person's own timetable meetings;
replacements inherit). Each test asserts those rules with returned IDs and database state, so a failure is a finding.
Investigation probes (marked PROBE) record actual behaviour to evidence/ instead of asserting an unsettled rule.
"""
import json
import os
import sys
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).parent))
import ma_world  # noqa: E402  (guards the database URL before any backend import)
from ma_world import ENROL, MEETINGS, STUDENTS, build_world, group_of, local_utc  # noqa: E402

import pytest  # noqa: E402
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from db.database import SessionLocal  # noqa: E402
from db.models import (Announcement, AttendanceRecord, AttendanceRequest, ClassMeeting, ClassSession, TeachingRuleVersion,  # noqa: E402
                       UserNotification)
from domain.attendance import CREDITED_STATUSES  # noqa: E402
from utils.timeutil import campus_now, local_offset, utcnow  # noqa: E402

pytestmark = pytest.mark.filterwarnings('ignore::DeprecationWarning')
EVIDENCE = Path(os.environ['FYP_MA_EVIDENCE_DIR']) if os.getenv('FYP_MA_EVIDENCE_DIR') else (
    Path(__file__).resolve().parents[2] / 'docs' / 'FINAL_QA' / 'MULTI_ASSIGNMENT_QA' / 'evidence'
)
EVIDENCE.mkdir(parents=True, exist_ok=True)


def record(name, payload):
    (EVIDENCE / f'{name}.json').write_text(json.dumps(payload, indent=2, default=str), encoding='utf-8')


@pytest.fixture(scope='module')
def w():
    return build_world()


@pytest.fixture(scope='module')
def api():
    from routers import admin_reports, analytics, attendance_features, lecturers, llm, sessions, student_self
    app = FastAPI()
    for module in (sessions, attendance_features, lecturers, analytics, student_self, admin_reports, llm):
        app.include_router(module.router)
    with TestClient(app, raise_server_exceptions=False) as client:
        yield client


_tokens = {}


def bearer(user_id):
    if user_id not in _tokens:
        from db.models import User
        from domain.account_security import new_session
        from utils.security import create_access_token
        with SessionLocal.begin() as db:
            user = db.get(User, user_id)
            _tokens[user_id] = {'Authorization': 'Bearer ' + create_access_token({'user_id': user.id, 'sid': new_session(db, user, 'MAQA').id})}
    return _tokens[user_id]


def staff(w, name):
    return bearer(w['admin'] if name == 'Amy' else w['staff'][name][0])


def pupil(w, name):
    return bearer(w['students'][name][0])


def sid(w, name):
    return w['students'][name][1]


def name_of(w, student_id):
    return {v[1]: k for k, v in w['students'].items()}[student_id]


def meeting_key(w, meeting_id):
    return {v: k for k, v in w['meetings'].items()}[meeting_id]


def owner_of(w, session):
    """The responsible lecturer name of a session row (dict from the API or ORM), walking replacements."""
    with SessionLocal() as db:
        row = db.get(ClassSession, session['id'] if isinstance(session, dict) else session)
        while row.meeting_id is None and row.replacement_for_session_id:
            row = db.get(ClassSession, row.replacement_for_session_id)
        lecturer_id = db.get(ClassMeeting, row.meeting_id).lecturer_id
    return {v[1]: k for k, v in w['staff'].items()}[lecturer_id]


def snapshot():
    with SessionLocal() as db:
        return {(r.session_id, r.student_id): r.status for r in db.query(AttendanceRecord).all()}


def new_class(w, course, key, status='scheduled', start=None, minutes=60):
    start = start or utcnow() + timedelta(days=1, minutes=uuid4().int % 600)
    with SessionLocal.begin() as db:
        row = ClassSession(course_id=w['courses'][course], meeting_id=w['meetings'][(course, key)], class_group=group_of(key),
                           status=status, is_open=status == 'open', scheduled_start=start, scheduled_end=start + timedelta(minutes=minutes),
                           opened_at=start if status in ('open', 'completed') else None, room='R-NEW')
        db.add(row)
        db.flush()
        return row.id


# Expected class responsibility per (staff, course): the meeting keys they teach.
def own_keys(who, course):
    return {key for c, key, person, _, _ in MEETINGS if c == course and person == who}


def read_groups(who, course):
    keys = own_keys(who, course)
    return {'G1', 'G2', 'G3', 'G4'} if 'L' in keys else {group_of(k) for k in keys}


def read_students(who, course):
    return {name for name, group in ENROL[course].items() if group in read_groups(who, course)}


# ---------------------------------------------------------------------------------------------------- 1. class lists (G-07, CM-6)
@pytest.mark.parametrize('who,course', [('Yong', 'ST'), ('Yong', 'SM'), ('Bee', 'ST'), ('Cee', 'ST'), ('Cee', 'SM'), ('Dee', 'ST'),
                                        ('Eve', 'SM'), ('Eve', 'XC'), ('Fay', 'SM'), ('Gus', 'SM'), ('Hal', 'SM')])
def test_class_list_is_exactly_the_union_of_own_classes(w, api, who, course):
    reply = api.get(f"/sessions/course/{w['courses'][course]}/sessions", headers=staff(w, who))
    assert reply.status_code == 200, reply.text
    rows = reply.json()
    ids = [row['id'] for row in rows]
    assert len(ids) == len(set(ids)), 'duplicate class rows'
    assert {owner_of(w, row) for row in rows} == {who}, 'another staff member\'s class is listed'
    keys = {meeting_key(w, row['meeting_id'])[1] for row in rows if row['meeting_id']}
    assert keys == own_keys(who, course), f'missing or extra class types: {keys}'
    replacement = w['sessions'][('ST', 'T1', 'replacement')]
    assert (replacement in ids) == (who == 'Bee' and course == 'ST'), 'replacement must follow the original lecturer only'


def test_class_list_other_cases(w, api):
    st = w['courses']['ST']
    assert api.get(f'/sessions/course/{st}/sessions', headers=staff(w, 'Owen')).json() == []          # owner, no meeting
    assert api.get(f"/sessions/course/{w['courses']['SM']}/sessions", headers=staff(w, 'Kai')).json() == []  # assignment, no meeting
    assert api.get(f'/sessions/course/{st}/sessions', headers=staff(w, 'Fay')).status_code == 403    # SM-only staff on ST
    assert api.get(f'/sessions/course/{st}/sessions', headers=staff(w, 'Nia')).status_code == 403
    admin = api.get(f'/sessions/course/{st}/sessions', headers=staff(w, 'Amy')).json()
    assert len(admin) == 9 * 2 + 1                                                                    # 18 classes + replacement
    assert api.get(f'/sessions/course/{st}/sessions?managed=true', headers=staff(w, 'Yong')).json() == \
        api.get(f'/sessions/course/{st}/sessions', headers=staff(w, 'Yong')).json()


# ---------------------------------------------------------------------------------------------------- 2. today / to-review (CM-5)
def test_today_list_is_own_meetings_across_courses(w, api):
    rows = api.get('/sessions/today', headers=staff(w, 'Yong')).json()
    mine = [r for r in rows if r['course_id'] in w['courses'].values()]
    assert {(r['course_id'], r['role'], r['class_group']) for r in mine} == {
        (w['courses']['ST'], 'Lecture', 'All'), (w['courses']['ST'], 'Tutor', 'G3'), (w['courses']['ST'], 'Practical', 'G1'),
        (w['courses']['SM'], 'Tutor', 'G2'), (w['courses']['SM'], 'Practical', 'G4')}
    assert len({r['id'] for r in mine}) == 5
    dee = [r for r in api.get('/sessions/today', headers=staff(w, 'Dee')).json() if r['course_id'] in w['courses'].values()]
    assert sorted((r['role'], r['class_group']) for r in dee) == [('Practical', 'G4'), ('Tutor', 'G4')]
    assert len({r['id'] for r in dee}) == 2


def test_to_review_list_only_own(w, api):
    mine = new_class(w, 'ST', 'P1', 'needs_attention', start=local_utc(w['d1'], '22:00'))
    other = new_class(w, 'ST', 'T1', 'needs_attention', start=local_utc(w['d1'], '22:30'))
    sm = new_class(w, 'SM', 'T2', 'needs_attention', start=local_utc(w['d1'], '23:00'))
    ids = {r['id'] for r in api.get('/sessions/needs-attention', headers=staff(w, 'Yong')).json()}
    assert mine in ids and sm in ids and other not in ids
    assert other in {r['id'] for r in api.get('/sessions/needs-attention', headers=staff(w, 'Bee')).json()}


# ---------------------------------------------------------------------------------------------------- 3. class actions (CM-1..CM-4)
@pytest.mark.parametrize('who,course,key,allowed', [
    ('Yong', 'ST', 'L', True), ('Yong', 'ST', 'T3', True), ('Yong', 'ST', 'P1', True), ('Yong', 'SM', 'T2', True), ('Yong', 'SM', 'P4', True),
    ('Yong', 'ST', 'T1', False), ('Yong', 'ST', 'P2', False), ('Yong', 'ST', 'P4', False), ('Yong', 'SM', 'L', False),
    ('Yong', 'SM', 'T1', False), ('Yong', 'SM', 'P2', False), ('Bee', 'ST', 'P1', False), ('Dee', 'ST', 'T4', True),
    ('Dee', 'ST', 'P4', True), ('Owen', 'ST', 'L', False), ('Kai', 'SM', 'T1', False), ('Amy', 'SM', 'T1', True)])
def test_cancel_follows_class_responsibility(w, api, who, course, key, allowed):
    lesson = new_class(w, course, key)
    reply = api.post(f'/sessions/{lesson}/cancel', json={'reason': 'Synthetic cancel'}, headers=staff(w, who))
    assert reply.status_code == (200 if allowed else 403), reply.text
    with SessionLocal() as db:
        assert db.get(ClassSession, lesson).status == ('cancelled' if allowed else 'scheduled')


def test_cancel_notifies_students_responsible_staff_and_admins_only(w, api):
    lesson = new_class(w, 'ST', 'P1')
    assert api.post(f'/sessions/{lesson}/cancel', json={'reason': 'Synthetic cancel'}, headers=staff(w, 'Yong')).status_code == 200
    with SessionLocal() as db:
        users = [u for (u,) in db.query(UserNotification.user_id).filter(UserNotification.dedupe_key.like(f'class_cancelled:{lesson}:%'))]
    assert len(users) == len(set(users))
    expected = {w['students'][n][0] for n in ('A1', 'A2')} | {w['staff']['Yong'][0]}
    assert expected <= set(users)
    assert not {w['staff'][n][0] for n in ('Bee', 'Owen', 'Cee', 'Dee')} & set(users)       # Bee teaches G1 too: not notified
    assert not {w['students'][n][0] for n in STUDENTS if n not in ('A1', 'A2')} & set(users)


def test_mark_held_and_open_follow_responsibility(w, api):
    for who, key, ok in (('Yong', 'P1', True), ('Yong', 'T1', False), ('Bee', 'T1', True), ('Bee', 'P1', False)):
        lesson = new_class(w, 'ST', key, 'needs_attention', start=utcnow() - timedelta(hours=30, minutes=uuid4().int % 300))
        assert api.post(f'/sessions/{lesson}/held', headers=staff(w, who)).status_code == (200 if ok else 403)
        with SessionLocal() as db:
            assert db.get(ClassSession, lesson).status == ('completed' if ok else 'needs_attention')
    for who, key, ok in (('Yong', 'T3', True), ('Yong', 'T4', False), ('Dee', 'T4', True), ('Yong', 'L', True)):
        lesson = new_class(w, 'ST', key, start=utcnow() + timedelta(minutes=20 + uuid4().int % 20))
        reply = api.post(f'/sessions/{lesson}/open', headers=staff(w, who))
        assert reply.status_code == (200 if ok else 403), reply.text
        with SessionLocal() as db:
            row = db.get(ClassSession, lesson)
            assert (row.status, row.is_open) == (('open', True) if ok else ('scheduled', False))
            row.status, row.is_open = 'completed', False   # tidy: do not leave open classes for later probes
            db.commit()


def test_replacement_inherits_original_responsibility(w, api):
    original = new_class(w, 'ST', 'P1')
    assert api.post(f'/sessions/{original}/cancel', json={'reason': 'Synthetic cancel'}, headers=staff(w, 'Yong')).status_code == 200
    start = utcnow() + timedelta(days=2)
    body = {'scheduled_start': start.isoformat(), 'scheduled_end': (start + timedelta(hours=1)).isoformat(), 'room': 'R-REP'}
    assert api.post(f'/sessions/{original}/replacement', json=body, headers=staff(w, 'Bee')).status_code == 403   # Bee teaches G1 tutorial
    reply = api.post(f'/sessions/{original}/replacement', json=body, headers=staff(w, 'Yong'))
    assert reply.status_code == 201, reply.text
    replacement = reply.json()['id']
    assert owner_of(w, replacement) == 'Yong'
    assert api.post(f'/sessions/{replacement}/cancel', json={'reason': 'Synthetic'}, headers=staff(w, 'Bee')).status_code == 403
    assert api.post(f'/sessions/{replacement}/cancel', json={'reason': 'Synthetic'}, headers=staff(w, 'Yong')).status_code == 200


# PROBE: open-by-timetable (POST /sessions/open, used by the web "Start Active Session" form and Flutter), which sends course +
# group and no meeting_id, when two staff teach the SAME group in one course on the same day (Bee G1 Tutorial, Yong G1 Practical).
@pytest.mark.parametrize('first', ['Bee', 'Yong'])
def test_probe_open_by_timetable_with_shared_group(w, api, first):
    from db.models import Course, CourseStaffAssignment
    now = campus_now()
    if now.hour < 1 or now.hour >= 22:
        pytest.skip('needs a campus time window inside one day')
    fmt = lambda t: t.strftime('%H:%M')  # noqa: E731
    slots = {'Bee': (now - timedelta(minutes=30), now + timedelta(minutes=30)), 'Yong': (now + timedelta(minutes=30), now + timedelta(minutes=90))}
    with SessionLocal.begin() as db:
        st = db.get(Course, w['courses']['ST'])
        course = Course(course_code=f'Z{first[0]}{uuid4().hex[:6].upper()}', course_name='Shared group probe', programme_id=st.programme_id,
                        lecturer_id=st.lecturer_id, semester_id=st.semester_id)
        db.add(course)
        db.flush()
        order = ['Bee', 'Yong'] if first == 'Bee' else ['Yong', 'Bee']
        for who in order:
            role = 'Tutor' if who == 'Bee' else 'Practical'
            db.add(CourseStaffAssignment(course_id=course.id, lecturer_id=w['staff'][who][1], role=role))
            db.add(ClassMeeting(course_id=course.id, meeting_key=f'z-{uuid4().hex[:8]}', day=ma_world.DAYS[now.weekday()],
                                start=fmt(slots[who][0]), end=fmt(slots[who][1]), room='Z', lecturer_id=w['staff'][who][1], role=role,
                                class_group='G1'))
            db.flush()
        db.query(TeachingRuleVersion).filter_by(course_id=course.id).update({'effective_date': w['term_start']})
        course_id = course.id
    results = {}
    for who in ('Yong', 'Bee'):
        reply = api.post('/sessions/open', json={'course_id': course_id, 'class_group': 'G1'}, headers=staff(w, who))
        results[who] = {'status': reply.status_code, 'body': reply.json()}
        if reply.status_code == 201:
            results[who]['opened_meeting_owner'] = owner_of(w, reply.json()['id'])
    record(f'probe_open_shared_group_{first}_first', {'campus_now': now.isoformat(), 'slots': {k: [fmt(a), fmt(b)] for k, (a, b) in slots.items()},
                                                       'insert_order': order, 'results': results})
    with SessionLocal.begin() as db:   # close whatever opened
        db.query(ClassSession).filter(ClassSession.course_id == course_id).update({'status': 'completed', 'is_open': False})
    # Expected rule (CM-1/CM-2): each may open their own class. Observed result decides the finding.
    assert results['Yong']['status'] == 201 and results['Yong'].get('opened_meeting_owner') == 'Yong', results
    assert results['Bee']['status'] == 201 and results['Bee'].get('opened_meeting_owner') == 'Bee', results


# ---------------------------------------------------------------------------------------------------- 4. attendance edits (AM-1/2)
@pytest.mark.parametrize('who,course,key,student,code', [
    ('Yong', 'ST', 'L', 'D1', 200), ('Yong', 'ST', 'T3', 'C1', 200), ('Yong', 'ST', 'P1', 'A1', 200), ('Yong', 'SM', 'T2', 'M2', 200),
    ('Yong', 'SM', 'P4', 'M4', 200), ('Yong', 'ST', 'T1', 'A1', 403), ('Yong', 'ST', 'P2', 'B1', 403), ('Yong', 'ST', 'T4', 'D1', 403),
    ('Yong', 'SM', 'L', 'M2', 403), ('Yong', 'SM', 'T1', 'C1', 403), ('Yong', 'ST', 'P1', 'C1', 400), ('Yong', 'SM', 'T2', 'C1', 400),
    ('Bee', 'ST', 'L', 'A1', 403), ('Dee', 'ST', 'T4', 'D2', 200), ('Dee', 'ST', 'P4', 'D2', 200), ('Owen', 'ST', 'L', 'A1', 403),
    ('Eve', 'SM', 'L', 'C1', 200)])
def test_attendance_edit_only_on_own_classes(w, api, who, course, key, student, code):
    lesson = w['sessions'][(course, key, 'd2')]
    before = snapshot()
    current = before.get((lesson, sid(w, student)))
    target = 'absent' if current == 'present' else 'present'
    reply = api.put(f'/sessions/attendance/{lesson}/{sid(w, student)}', json={'status': target}, headers=staff(w, who))
    assert reply.status_code == code, reply.text
    after = snapshot()
    changed = {k for k in set(before) | set(after) if before.get(k) != after.get(k)}
    assert changed == ({(lesson, sid(w, student))} if code == 200 else set()), 'write outside the requested record'
    if code == 200:   # restore so later calculations use the generated pattern
        with SessionLocal.begin() as db:
            row = db.query(AttendanceRecord).filter_by(session_id=lesson, student_id=sid(w, student)).one()
            if current is None:
                db.delete(row)
            else:
                row.status = current


def test_attendance_edit_refused_on_scheduled_class(w, api):
    lesson = new_class(w, 'ST', 'P1')
    assert api.put(f"/sessions/attendance/{lesson}/{sid(w, 'A1')}", json={'status': 'present'}, headers=staff(w, 'Yong')).status_code == 409


# ---------------------------------------------------------------------------------------------------- 5. session rosters (read scope)
@pytest.mark.parametrize('who,course,key', [('Yong', 'ST', 'L'), ('Yong', 'ST', 'T1'), ('Yong', 'SM', 'L'), ('Yong', 'SM', 'T1'),
                                            ('Dee', 'ST', 'L'), ('Bee', 'ST', 'P1'), ('Owen', 'ST', 'L'), ('Cee', 'SM', 'L')])
def test_session_roster_is_read_scope_without_duplicates(w, api, who, course, key):
    reply = api.get(f"/sessions/{w['sessions'][(course, key, 'd1')]}/attendance", headers=staff(w, who))
    assert reply.status_code == 200, reply.text
    listed = [name_of(w, row['student_id']) for row in reply.json()['attendance_list']]
    assert len(listed) == len(set(listed))
    invited = set(ENROL[course]) if key == 'L' else {n for n, g in ENROL[course].items() if g == group_of(key)}
    assert set(listed) == invited & read_students(who, course)


# ---------------------------------------------------------------------------------------------------- 6. corrections (CR-1..CR-5)
def correction(api, w, student, course, key, day='d1'):
    lesson = w['sessions'][(course, key, day)]
    with SessionLocal.begin() as db:
        db.query(AttendanceRecord).filter_by(session_id=lesson, student_id=sid(w, student)).delete()
    reply = api.post('/students/me/attendance-requests', json={'course_id': w['courses'][course], 'session_id': lesson,
                     'request_type': 'correction', 'reason': 'Synthetic: was present'}, headers=pupil(w, student))
    assert reply.status_code == 201, reply.text
    return reply.json()['id'], lesson


def listed_requests(api, w, who):
    reply = api.get('/lecturers/me/attendance-requests?status=all', headers=staff(w, who))
    assert reply.status_code == 200
    return {row['id'] for row in reply.json()}


@pytest.mark.parametrize('student,course,key,owner,others', [
    ('A1', 'ST', 'P1', 'Yong', ['Bee', 'Owen', 'Cee', 'Amy']),      # Yong's practical; Bee teaches the same group's tutorial
    ('A2', 'ST', 'T1', 'Bee', ['Yong', 'Owen', 'Amy']),             # Yong's Lecture reads G1 but must not decide Bee's class
    ('M2', 'SM', 'T2', 'Yong', ['Eve', 'Cee', 'Kai', 'Amy']),
    ('M2', 'SM', 'P2', 'Cee', ['Yong', 'Eve', 'Amy'])])
def test_correction_reaches_and_is_decided_by_responsible_staff_only(w, api, student, course, key, owner, others):
    request_id, lesson = correction(api, w, student, course, key)
    with SessionLocal() as db:
        told = {u for (u,) in db.query(UserNotification.user_id).filter(UserNotification.dedupe_key == f'request:{request_id}:submitted')}
    assert told == {w['staff'][owner][0]}
    assert request_id in listed_requests(api, w, owner)
    before = snapshot()
    for who in others:
        assert request_id not in (listed_requests(api, w, who) if who != 'Amy' else set())
        assert api.patch(f'/lecturers/me/attendance-requests/{request_id}', json={'status': 'approved'}, headers=staff(w, who)).status_code == 403
    assert snapshot() == before
    decision = 'approved' if student != 'A2' else 'rejected'
    assert api.patch(f'/lecturers/me/attendance-requests/{request_id}', json={'status': decision}, headers=staff(w, owner)).status_code == 200
    after = snapshot()
    changed = {k for k in set(before) | set(after) if before.get(k) != after.get(k)}
    if decision == 'approved':
        assert changed == {(lesson, sid(w, student))} and after[(lesson, sid(w, student))] == 'present'
    else:
        assert changed == set()


def test_correction_on_replacement_goes_to_original_lecturer(w, api):
    lesson = w['sessions'][('ST', 'T1', 'replacement')]
    with SessionLocal.begin() as db:
        db.query(AttendanceRecord).filter_by(session_id=lesson, student_id=sid(w, 'A2')).delete()
    reply = api.post('/students/me/attendance-requests', json={'course_id': w['courses']['ST'], 'session_id': lesson,
                     'request_type': 'correction', 'reason': 'Synthetic: was present'}, headers=pupil(w, 'A2'))
    assert reply.status_code == 201, reply.text
    request_id = reply.json()['id']
    assert request_id in listed_requests(api, w, 'Bee') and request_id not in listed_requests(api, w, 'Yong')


# ---------------------------------------------------------------------------------------------------- 7. date-based medical leave (ML)
def test_medical_leave_credits_every_eligible_class_across_courses(w, api):
    """A1: ST G1 + SM G2. Approved leave for D1 turns non-present records into leave in both courses, nothing else."""
    a1 = sid(w, 'A1')
    with SessionLocal.begin() as db:
        row = AttendanceRequest(student_id=a1, course_id=None, request_type='leave', reason='Synthetic medical reason',
                                start_date=w['d1'], end_date=w['d1'], proof_path=f'synthetic/{uuid4().hex}.pdf',
                                proof_mime_type='application/pdf', proof_size=10, status='pending')
        db.add(row)
        db.flush()
        request_id = row.id
    before = snapshot()
    reply = api.put(f'/admin/reports/mc/{request_id}', json={'status': 'Approved', 'source': 'request', 'reviewer_note': ''},
                    headers=staff(w, 'Amy'))
    assert reply.status_code == 200, reply.text
    after = snapshot()
    eligible = {w['sessions'][(c, k, 'd1')] for c, k, *_ in MEETINGS if 'A1' in ENROL[c] and (k == 'L' or group_of(k) == ENROL[c]['A1'])}
    assert len(eligible) == 6
    changed = {k for k in set(before) | set(after) if before.get(k) != after.get(k)}
    assert all(student == a1 and lesson in eligible for lesson, student in changed)
    for lesson in eligible:
        assert after[(lesson, a1)] == ('present' if before.get((lesson, a1)) == 'present' else 'leave')
    record('medical_leave_A1', {'eligible_classes': len(eligible), 'changed': len(changed),
                                'statuses': {'-'.join(meeting): after.get((w['sessions'][(meeting[0], meeting[1], 'd1')], a1)) for meeting in
                                             [(c, k) for c, k, *_ in MEETINGS if w['sessions'][(c, k, 'd1')] in eligible]}})
    with SessionLocal() as db:
        staff_users = {v[0] for v in w['staff'].values()}
        assert not db.query(UserNotification).filter(UserNotification.user_id.in_(staff_users),
                                                     UserNotification.dedupe_key.like(f'%{request_id}%')).count()


# ---------------------------------------------------------------------------------------------------- 8. analytics / At-Risk / AI
def expected_rate(w, who, course, students=None):
    """Canonical contact-hour rate computed independently from raw rows: credited hours / eligible hours over completed
    classes the person may read, students limited to their read scope (and optionally a subset)."""
    names = read_students(who, course) if students is None else students
    groups = read_groups(who, course) | {'All'}
    with SessionLocal() as db:
        lessons = db.query(ClassSession).filter(ClassSession.course_id == w['courses'][course], ClassSession.status == 'completed').all()
        records = {(r.session_id, r.student_id): r.status for r in db.query(AttendanceRecord).filter(
            AttendanceRecord.session_id.in_([lesson.id for lesson in lessons]))}
    attended = eligible = 0.0
    for lesson in lessons:
        if lesson.class_group not in groups or lesson.scheduled_start < local_utc(w['term_start'], '00:00'):
            continue
        hours = (lesson.scheduled_end - lesson.scheduled_start).total_seconds() / 3600
        for name in names:
            if lesson.class_group == 'All' or ENROL[course][name] == lesson.class_group:
                eligible += hours
                attended += hours if records.get((lesson.id, sid(w, name))) in CREDITED_STATUSES else 0
    return round(attended * 100 / eligible, 1) if eligible else None


@pytest.mark.parametrize('who,course', [('Yong', 'ST'), ('Yong', 'SM'), ('Dee', 'ST'), ('Bee', 'ST'), ('Cee', 'ST'), ('Cee', 'SM'),
                                        ('Eve', 'SM'), ('Hal', 'SM')])
def test_analytics_overview_population_and_rate(w, api, who, course):
    reply = api.get(f"/analytics/overview?course_id={w['courses'][course]}", headers=staff(w, who))
    assert reply.status_code == 200, reply.text
    body = reply.json()
    assert body['summary']['enrolled_students'] == len(read_students(who, course))
    assert body['summary']['average_attendance'] == expected_rate(w, who, course)
    record(f'analytics_{who}_{course}', body['summary'] | {'groups': body['groups'], 'independent_rate': expected_rate(w, who, course)})


def test_analytics_refuses_course_without_assignment(w, api):
    assert api.get(f"/analytics/overview?course_id={w['courses']['XC']}", headers=staff(w, 'Yong')).status_code == 403
    assert api.get(f"/analytics/overview?course_id={w['courses']['ST']}", headers=staff(w, 'Kai')).status_code in (200, 403)
    body = api.get('/analytics/overview', headers=staff(w, 'Owen')).json()
    assert body['courses'] == []


@pytest.mark.parametrize('who,course', [('Yong', 'ST'), ('Yong', 'SM'), ('Dee', 'ST'), ('Bee', 'ST'), ('Hal', 'SM')])
def test_at_risk_scores_are_read_scope_once_each(w, api, who, course):
    rows = api.get(f"/analytics/risk-scores?course_id={w['courses'][course]}", headers=staff(w, who)).json()
    names = [name_of(w, row['student_id']) for row in rows]
    assert len(names) == len(set(names))
    assert set(names) == read_students(who, course)


def test_at_risk_direct_requests_cannot_cross_scope(w, api):
    sm = w['courses']['SM']
    for outside in ('C1', 'M1', 'D1', 'M3'):        # SM G1/G3: outside Yong's SM scope (C1/D1 are inside his ST scope)
        assert api.get(f'/analytics/risk-scores?course_id={sm}&student_id={sid(w, outside)}', headers=staff(w, 'Yong')).json() == []
    every = api.get('/analytics/risk-scores', headers=staff(w, 'Yong')).json()
    pairs = [(name_of(w, r['student_id']), r['course_id']) for r in every if r['course_id'] in w['courses'].values()]
    assert len(pairs) == len(set(pairs))
    assert set(pairs) == {(n, w['courses']['ST']) for n in read_students('Yong', 'ST')} | {(n, w['courses']['SM']) for n in read_students('Yong', 'SM')}
    assert api.get(f"/analytics/risk-scores?course_id={w['courses']['XC']}", headers=staff(w, 'Yong')).status_code == 403
    alerts = api.get('/lecturers/me/alerts', headers=staff(w, 'Yong'))
    record('yong_alerts', {'status': alerts.status_code, 'body': alerts.json()})


def test_staff_enrolment_list_is_union_without_duplicates(w, api):
    for who, expected in (('Yong', {('ST', n) for n in read_students('Yong', 'ST')} | {('SM', n) for n in read_students('Yong', 'SM')}),
                          ('Dee', {('ST', 'D1'), ('ST', 'D2')}), ('Bee', {('ST', n) for n in ('A1', 'A2', 'B1', 'B2')}),
                          ('Owen', set()), ('Kai', set())):
        rows = api.get('/lecturers/me/enrolments', headers=staff(w, who)).json()
        code = {v: k for k, v in w['courses'].items()}
        got = [(code.get(r.get('course_id')), name_of(w, r.get('student_id'))) for r in rows if r.get('course_id') in code]
        assert len(got) == len(set(got)), who
        assert set(got) == expected, who


# AI Assistant through the real /query/natural endpoint; the planner is a deterministic stand-in (no network, no paid call).
class Planner:
    model = 'qa/deterministic-planner'

    def __init__(self):
        self.plan, self.calls = None, 0

    async def complete(self, system, user):
        from domain.ai_provider import Completion
        self.calls += 1
        assert self.plan is not None, 'unscripted planner call: ' + user
        plan, self.plan = self.plan, None
        return Completion(json.dumps(plan), 1, 1)


@pytest.fixture
def planner(monkeypatch):
    from domain import ai_limits
    from routers import llm
    fake = Planner()
    monkeypatch.setattr(llm, 'planner', fake)
    ai_limits.reset()
    yield fake
    ai_limits.reset()


def ask(api, w, planner, question, plan):
    from domain import ai_limits
    ai_limits.reset()   # the per-user planner budget is a separate feature; reset so each question is answered
    planner.plan = plan
    reply = api.post('/query/natural', json={'question': question}, headers=staff(w, 'Yong'))
    assert reply.status_code == 200, reply.text
    body = reply.json()
    names = set()
    for row in (body.get('table') or {}).get('rows', []):
        for cell in row:
            if isinstance(cell, str) and cell.startswith('MA Student '):
                names.add(cell.removeprefix('MA Student '))
    return body, names


def test_ai_scope_is_per_course_union(w, api, planner):
    st, sm = w['codes']['ST'], w['codes']['SM']
    log = {}

    def q(tag, question, plan):
        body, names = ask(api, w, planner, question, plan)
        log[tag] = {'question': question, 'answer': body['answer'], 'names': sorted(names), 'planner_calls': planner.calls}
        record('ai_yong', log)
        return body, names

    for group in ('G1', 'G3'):
        _, names = q(f'ST {group}', f'Show the attendance of {group} students in {st}', {'intent': 'enrolment_list', 'course': st, 'group': group})
        assert names == {n for n, g in ENROL['ST'].items() if g == group}
    _, names = q('ST risk G4', f'Which students are at risk in G4 of {st}?', {'intent': 'formal_risk_list', 'course': st, 'group': 'G4'})
    assert names == {n for n, g in ENROL['ST'].items() if g == 'G4' and STUDENTS.index(n) % 2 == 0}
    body, _ = q('ST overall', f'What is the overall attendance rate in {st}?', {'intent': 'attendance_statistics', 'course': st})
    assert f"{expected_rate(w, 'Yong', 'ST'):.1f}%" in body['answer']
    body, _ = q('ST compare', f'Compare the attendance rates of G1 and G3 in {st}',
                {'intent': 'attendance_comparison', 'dimension': 'group', 'course': st, 'items': ['G1', 'G3']})
    for group in ('G1', 'G3'):
        rate = expected_rate(w, 'Yong', 'ST', {n for n, g in ENROL['ST'].items() if g == group})
        assert f'{rate:.1f}%' in body['answer'] or f'{rate:.1f}' in json.dumps(body.get('table')), (group, rate)
    _, names = q('ST below 80', f'Show students below 80% attendance in {st}',
                 {'intent': 'students_by_attendance', 'course': st, 'threshold': 80, 'op': 'lt'})
    assert names <= set(ENROL['ST'])
    for group in ('G2', 'G4'):
        _, names = q(f'SM {group}', f'Show students from {group} in {sm}', {'intent': 'enrolment_list', 'course': sm, 'group': group})
        assert names == {n for n, g in ENROL['SM'].items() if g == group}
    for group in ('G1', 'G3'):
        body, names = q(f'SM {group}', f'Show students from {group} in {sm}', {'intent': 'enrolment_list', 'course': sm, 'group': group})
        assert names == set(), body['answer']
    body, _ = q('SM overall', f'Show the overall attendance rate of my authorized students in {sm}', {'intent': 'attendance_statistics', 'course': sm})
    assert f"{expected_rate(w, 'Yong', 'SM'):.1f}%" in body['answer']
    _, names = q('SM risk', f'Show students at risk across my assigned groups in {sm}', {'intent': 'formal_risk_list', 'course': sm})
    assert names == {n for n in read_students('Yong', 'SM') if STUDENTS.index(n) % 2 == 0}
    _, names = q('no course G1', 'Show students from G1', {'intent': 'enrolment_list', 'group': 'G1'})
    assert not names & {'C1', 'M1'} or names >= {'A1', 'A2'}   # recorded; SM G1 students must not come from SM
    body, names = q('no course list', 'Show all my students', {'intent': 'enrolment_list'})
    record('ai_yong', log)
    assert 'M1' not in names and 'M3' not in names and 'C1' not in log['SM G2']['names']


# ---------------------------------------------------------------------------------------------------- 9. course notices (CN-1..CN-8)
def publish(api, w, who, course, group, title=None):
    return api.post('/lecturers/me/course-announcements', data={'course_id': w['courses'][course], 'target_group': group,
                    'title': title or f'MA notice {uuid4().hex[:6]}', 'content': 'Synthetic'}, headers=staff(w, who))


def delivered(notice_id):
    with SessionLocal() as db:
        users = [u for (u,) in db.query(UserNotification.user_id).filter(UserNotification.dedupe_key == f'announcement:{notice_id}')]
    assert len(users) == len(set(users))
    return set(users)


def users(w, course, groups):
    return {w['students'][n][0] for n, g in ENROL[course].items() if g in groups}


@pytest.mark.parametrize('who,course,group,code', [
    ('Yong', 'ST', 'all', 201), ('Yong', 'ST', 'G2', 201), ('Yong', 'SM', 'all', 403), ('Yong', 'SM', 'G1', 403), ('Yong', 'SM', 'G3', 403),
    ('Yong', 'SM', 'G2', 201), ('Yong', 'SM', 'G4', 201), ('Yong', 'XC', 'G1', 403), ('Bee', 'ST', 'G1', 201), ('Bee', 'ST', 'G2', 201),
    ('Bee', 'ST', 'G3', 403), ('Bee', 'ST', 'all', 403), ('Dee', 'ST', 'G4', 201), ('Dee', 'ST', 'all', 403), ('Cee', 'ST', 'G2', 201),
    ('Cee', 'SM', 'G3', 201), ('Cee', 'SM', 'G1', 403), ('Owen', 'ST', 'all', 403), ('Owen', 'ST', 'G1', 403), ('Kai', 'SM', 'G1', 403),
    ('Hal', 'SM', 'all', 403), ('Hal', 'SM', 'G3', 201), ('Eve', 'SM', 'all', 201), ('Nia', 'ST', 'G1', 403)])
def test_notice_audience_follows_assignments_per_course(w, api, who, course, group, code):
    reply = publish(api, w, who, course, group)
    assert reply.status_code == code, reply.text
    if code == 201:
        notice = reply.json()['id']
        expected = users(w, course, {'G1', 'G2', 'G3', 'G4'} if group == 'all' else {group})
        assert delivered(notice) == expected
        assert reply.json()['recipient_count'] == len(expected)


def test_notice_options_per_course(w, api):
    def options(who):
        return {r['id']: (r['all_groups'], r['groups']) for r in api.get('/lecturers/me/course-announcement-options', headers=staff(w, who)).json()}
    assert options('Yong') == {w['courses']['ST']: (True, ['G1', 'G2', 'G3', 'G4']), w['courses']['SM']: (False, ['G2', 'G4'])}
    assert options('Dee') == {w['courses']['ST']: (False, ['G4'])}
    assert options('Bee') == {w['courses']['ST']: (False, ['G1', 'G2'])}
    assert options('Owen') == {} and options('Kai') == {} and options('Nia') == {}


def test_notice_visibility_edit_delete_and_attachment(w, api):
    notice = publish(api, w, 'Yong', 'SM', 'G2').json()['id']

    def sees(name):
        return notice in {r['id'] for r in api.get('/students/me/announcements', headers=pupil(w, name)).json()}
    assert {n for n in STUDENTS if sees(n)} == {'A1', 'M2'}        # A1 is ST G1 (Yong's Lecture) but SM G2: sees it via SM only
    # Re-target to a group Yong does not teach in SM -> refused, audience unchanged.
    body = {'course_id': w['courses']['SM'], 'target_group': 'G1', 'title': 'x', 'content': 'y'}
    assert api.put(f'/lecturers/me/course-announcements/{notice}', data=body, headers=staff(w, 'Yong')).status_code == 403
    body['target_group'] = 'G4'                                  # Yong teaches G4 too; CN-4 still fixes the original audience
    assert api.put(f'/lecturers/me/course-announcements/{notice}', data=body, headers=staff(w, 'Yong')).status_code == 403
    body['course_id'] = w['courses']['ST']                         # ST all is valid for a new notice, but not for retargeting
    body['target_group'] = 'all'
    assert api.put(f'/lecturers/me/course-announcements/{notice}', data=body, headers=staff(w, 'Yong')).status_code == 403
    body.update(course_id=w['courses']['SM'], target_group='G2')
    assert api.put(f'/lecturers/me/course-announcements/{notice}', data=body, headers=staff(w, 'Yong')).status_code == 200
    assert delivered(notice) == users(w, 'SM', {'G2'})
    assert {n for n in STUDENTS if sees(n)} == {'A1', 'M2'}
    assert api.delete(f'/lecturers/me/course-announcements/{notice}', headers=staff(w, 'Bee')).status_code == 404
    assert api.put(f'/lecturers/me/course-announcements/{notice}', data=body, headers=staff(w, 'Bee')).status_code == 404
    assert api.get(f'/students/me/announcements/{notice}/attachment', headers=pupil(w, 'M4')).status_code == 404
    assert api.delete(f'/lecturers/me/course-announcements/{notice}', headers=staff(w, 'Yong')).status_code == 200


def test_legacy_rule_keeps_old_notices_but_cannot_widen_new_ones(w, api):
    """CN-7: a pre-rule notice stays visible to the audience it was delivered to; Owen cannot republish or retarget it."""
    with SessionLocal.begin() as db:
        legacy = Announcement(title='Legacy notice', content='Synthetic', faculty='Course', department='Academic', priority='Medium',
                              publisher='MA Owen', target_scope='course', target_role='students',
                              target_course_code=w['codes']['SM'], target_group='all', creator_user_id=w['staff']['Owen'][0],
                              created_at=utcnow() - timedelta(days=10))
        db.add(legacy)
        db.flush()
        legacy_id = legacy.id
        db.add_all(UserNotification(user_id=user_id, kind='course_announcement', title=legacy.title, body=legacy.content,
                                    dedupe_key=f'announcement:{legacy_id}')
                   for user_id in users(w, 'SM', set(ENROL['SM'].values())))
    seen = {n for n in ENROL['SM'] if legacy_id in {r['id'] for r in api.get('/students/me/announcements', headers=pupil(w, n)).json()}}
    assert seen == set(ENROL['SM'])
    body = {'course_id': w['courses']['SM'], 'target_group': 'all', 'title': 'x', 'content': 'y'}
    assert api.put(f'/lecturers/me/course-announcements/{legacy_id}', data=body, headers=staff(w, 'Owen')).status_code == 403
    assert publish(api, w, 'Hal', 'SM', 'all').status_code == 403 and publish(api, w, 'Hal', 'SM', 'G1').status_code == 403
    # A Hal G3 notice is not visible to SM students outside G3 (the earlier rule keeps delivery, never widens the target).
    notice = publish(api, w, 'Hal', 'SM', 'G3').json()['id']
    assert {n for n in ENROL['SM'] if notice in {r['id'] for r in api.get('/students/me/announcements', headers=pupil(w, n)).json()}} == {'D1', 'M3'}


def test_notice_inbox_counts_match_visible_items(w, api):
    for name in ('A1', 'M2', 'C1'):
        body = api.get('/notifications/inbox?limit=50', headers=pupil(w, name)).json()
        unread = [i for i in body['items'] if not i.get('read_at') and not i.get('is_read')]
        record(f'inbox_{name}', {'unread_count': body['unread_count'], 'unread_items_listed': len(unread), 'items': len(body['items'])})
        assert body['unread_count'] == len(unread) or len(body['items']) == 50


# ---------------------------------------------------------------------------------------------------- 10. PROBE /sessions/active
def test_probe_active_sessions_with_simultaneous_classes(w, api):
    start = utcnow() - timedelta(minutes=10)
    opened = {}
    for course, key in (('ST', 'T3'), ('ST', 'T1'), ('ST', 'P4'), ('SM', 'P2'), ('SM', 'T1'), ('XC', 'L')):
        opened[(course, key)] = new_class(w, course, key, 'open', start=start + timedelta(seconds=uuid4().int % 500), minutes=90)
    seen = {}
    for who in ('Yong', 'Bee', 'Dee', 'Owen', 'Kai', 'Eve', 'Amy', 'Nia'):
        reply = api.get('/sessions/active', headers=staff(w, who))
        ids = {row['id'] for row in reply.json()} if reply.status_code == 200 else set()
        seen[who] = {'status': reply.status_code, 'listed': sorted(f'{c}-{k}' for (c, k), i in opened.items() if i in ids),
                     'fields': sorted(reply.json()[0]) if reply.status_code == 200 and reply.json() else []}
    actions = {}
    for (course, key), lesson in opened.items():
        if owner_of(w, lesson) == 'Yong':
            continue
        roster = api.get(f'/sessions/{lesson}/attendance', headers=staff(w, 'Yong'))
        student = next(iter(n for n, g in ENROL[course].items() if key == 'L' or g == group_of(key)))
        before = snapshot()
        edit = api.put(f'/sessions/attendance/{lesson}/{sid(w, student)}', json={'status': 'present'}, headers=staff(w, 'Yong'))
        cancel = api.post(f'/sessions/{lesson}/cancel', json={'reason': 'Synthetic'}, headers=staff(w, 'Yong'))
        actions[f'{course}-{key} ({owner_of(w, lesson)})'] = {
            'roster_status': roster.status_code,
            'roster_students': sorted(name_of(w, r['student_id']) for r in roster.json().get('attendance_list', [])) if roster.status_code == 200 else None,
            'edit': edit.status_code, 'cancel': cancel.status_code,
            'diff_other_classes_by_background_sync': sum(1 for after in [snapshot()] for k in set(before) | set(after) if before.get(k) != after.get(k) and k[0] != lesson)}
        after = snapshot()
        actions[f'{course}-{key} ({owner_of(w, lesson)})']['db_unchanged'] = all(before.get(k) == after.get(k) for k in set(before) | set(after) if k[0] == lesson)
    record('probe_sessions_active', {'opened': {f'{c}-{k}': owner_of(w, i) for (c, k), i in opened.items()}, 'listed_by': seen,
                                     'yong_actions_on_others_open_classes': actions})
    with SessionLocal.begin() as db:
        db.query(ClassSession).filter(ClassSession.id.in_(list(opened.values()))).update({'status': 'completed', 'is_open': False},
                                                                                       synchronize_session=False)
    assert all(a['edit'] == 403 and a['cancel'] == 403 and a['db_unchanged'] for a in actions.values())
    # D-03 (2026-12-03): staff see only the open classes they are responsible for; admins see every open class.
    for who, result in seen.items():
        expected = sorted(f'{c}-{k}' for (c, k), i in opened.items() if who == 'Amy' or owner_of(w, i) == who)
        assert result['status'] == 200 and result['listed'] == expected, (who, result)


# ---------------------------------------------------------------------------------------------------- 13. session decisions D-01…D-07
# 2026-12-03. Classes are opened by their exact identity, open independently of other classes of their group, and students
# find the exact class to check in to. Probe courses get meetings around the real campus time (today's weekday).
import struct  # noqa: E402
from concurrent.futures import ThreadPoolExecutor  # noqa: E402


def probe_course(w, meetings, students):
    """A new current-semester course with today's meetings {label: (who, role, group, start_min, end_min)} (minutes from
    now) and enrolments {student: group}. Returns (course_id, {label: meeting_id})."""
    from db.models import Course, CourseStaffAssignment, Enrolment
    from sqlalchemy import text
    now = campus_now()
    if now.hour < 2 or (now + timedelta(minutes=170)).date() != now.date():
        pytest.skip('needs a campus time window inside one day')
    at = lambda minutes: (now + timedelta(minutes=minutes)).strftime('%H:%M')  # noqa: E731
    ids = {}
    with SessionLocal.begin() as db:
        st = db.get(Course, w['courses']['ST'])
        course = Course(course_code=f'Z{uuid4().hex[:7].upper()}', course_name='Session decision probe', programme_id=st.programme_id,
                        lecturer_id=st.lecturer_id, semester_id=st.semester_id)
        db.add(course)
        db.flush()
        for who, role in sorted({(who, role) for who, role, *_ in meetings.values()}):
            db.add(CourseStaffAssignment(course_id=course.id, lecturer_id=w['staff'][who][1], role=role))
        for label, (who, role, group, start, end) in meetings.items():
            meeting = ClassMeeting(course_id=course.id, meeting_key=f'z-{uuid4().hex[:10]}', day=ma_world.DAYS[now.weekday()],
                                   start=at(start), end=at(end), room=f'Z-{label}', lecturer_id=w['staff'][who][1], role=role,
                                   class_group=None if role == 'Lecture' else group)
            db.add(meeting)
            db.flush()
            ids[label] = meeting.id
        db.query(TeachingRuleVersion).filter_by(course_id=course.id).update({'effective_date': w['term_start']})
        db.execute(text('UPDATE courses SET plan_recorded_from = :day WHERE id = :id'), {'day': w['term_start'], 'id': course.id})
        for name, group in students.items():
            db.add(Enrolment(course_id=course.id, student_id=sid(w, name), class_group=group))
        return course.id, ids


def class_of(meeting_id):
    """Today's class rows of one meeting."""
    with SessionLocal() as db:
        return [(row.id, row.status) for row in db.query(ClassSession).filter(ClassSession.meeting_id == meeting_id).all()]


def legacy_flutter_pick(active, slot_course, slot_group):
    """The INSTALLED student app (student_dashboard_screen.dart @ 2ef6fb4, lines 1757-1764), ported verbatim: the first open
    class in list order with the slot's course and ("All" or the slot's group). It then scans into that class."""
    return next((s for s in active if s['course_code'] == slot_course and s['class_group'] in ('All', slot_group)), None)


@pytest.fixture
def quiet_sync(monkeypatch):
    """No background sync thread during these tests (it would materialise or close rows of the real clock concurrently)."""
    from routers import sessions, students
    monkeypatch.setattr(sessions, 'sync_class_sessions', lambda *a, **k: None)
    monkeypatch.setattr(students, 'sync_class_sessions', lambda *a, **k: None)


@pytest.fixture(scope='module')
def student_api():
    from routers import sessions, students
    app = FastAPI()
    for module in (sessions, students):
        app.include_router(module.router)
    with TestClient(app, raise_server_exceptions=False) as client:
        yield client


def test_d01_same_staff_overlapping_classes_open_the_running_one(w, api, quiet_sync):
    """Case B: Dee teaches Tutorial G4 (running) and Practical G4 (in its pre-open hour). A legacy course + group request
    opens the running Tutorial, never the Practical; the Practical then opens by its meeting."""
    course, m = probe_course(w, {'T': ('Dee', 'Tutor', 'G4', -30, 30), 'P': ('Dee', 'Practical', 'G4', 30, 90)}, {'D1': 'G4'})
    first = api.post('/sessions/open', json={'course_id': course, 'class_group': 'G4'}, headers=staff(w, 'Dee'))
    assert first.status_code == 201, first.text
    assert first.json()['meeting_id'] == m['T'] and first.json()['role'] == 'Tutor'
    assert class_of(m['P']) == []
    second = api.post('/sessions/open', json={'course_id': course, 'class_group': 'G4', 'meeting_id': m['P']}, headers=staff(w, 'Dee'))
    assert second.status_code == 201, second.text   # D-02: the open Tutorial of the same group does not block it
    assert second.json()['meeting_id'] == m['P'] and second.json()['status'] == 'open'
    assert [s for _, s in class_of(m['T'])] == ['open'] and [s for _, s in class_of(m['P'])] == ['open']


def test_d01_ambiguous_legacy_request_is_refused_without_writing(w, api, quiet_sync):
    """Two own classes of one group both in their pre-open hour and neither running: a course + group request cannot tell
    which is meant, so it is refused (409) and nothing is created or opened."""
    course, m = probe_course(w, {'T': ('Dee', 'Tutor', 'G4', 10, 40), 'P': ('Dee', 'Practical', 'G4', 40, 100)}, {'D1': 'G4'})
    reply = api.post('/sessions/open', json={'course_id': course, 'class_group': 'G4'}, headers=staff(w, 'Dee'))
    assert reply.status_code == 409, reply.text
    assert class_of(m['T']) == [] and class_of(m['P']) == []
    exact = api.post('/sessions/open', json={'course_id': course, 'class_group': 'G4', 'meeting_id': m['P']}, headers=staff(w, 'Dee'))
    assert exact.status_code == 201 and exact.json()['meeting_id'] == m['P']


def test_d01_exact_meeting_is_still_class_responsibility(w, api, quiet_sync):
    """A meeting_id of someone else's class is refused, also for a course member with read scope (Lecture holder)."""
    course, m = probe_course(w, {'L': ('Yong', 'Lecture', None, 60, 120), 'T': ('Bee', 'Tutor', 'G1', -20, 40)}, {'A1': 'G1'})
    for who in ('Yong', 'Owen', 'Nia'):
        reply = api.post('/sessions/open', json={'course_id': course, 'class_group': 'G1', 'meeting_id': m['T']}, headers=staff(w, who))
        assert reply.status_code == 403, (who, reply.text)
    assert class_of(m['T']) == []
    admin = api.post('/sessions/open', json={'course_id': course, 'class_group': 'G1'}, headers=staff(w, 'Amy'))
    assert admin.status_code == 201 and admin.json()['meeting_id'] == m['T']   # CM-4: an admin's legacy request, one candidate


def test_d01_d02_concurrent_opens_create_one_class(w, quiet_sync):
    """The timetable route and the Today-row route race on the same class, and two timetable requests race: exactly one
    request opens it, one row exists."""
    from routers import sessions
    course, m = probe_course(w, {'T': ('Bee', 'Tutor', 'G1', -10, 50), 'P': ('Bee', 'Practical', 'G2', -10, 50)}, {'A1': 'G1', 'B1': 'G2'})
    app = FastAPI()
    app.include_router(sessions.router)
    with TestClient(app, raise_server_exceptions=False) as one, TestClient(app, raise_server_exceptions=False) as two:
        rows = one.get('/sessions/today', headers=staff(w, 'Bee')).json()
        tutorial_row = next(row for row in rows if str(row['course_id']) == str(course) and row['class_group'] == 'G1')
        body = {'course_id': course, 'class_group': 'G1', 'meeting_id': m['T']}
        with ThreadPoolExecutor(2) as pool:
            replies = list(pool.map(lambda call: call(), [
                lambda: one.post('/sessions/open', json=body, headers=staff(w, 'Bee')),
                lambda: two.post(f"/sessions/{tutorial_row['id']}/open", headers=staff(w, 'Bee'))]))
        assert sorted(r.status_code for r in replies) in ([200, 400], [201, 400]), [r.text for r in replies]
        assert [s for _, s in class_of(m['T'])] == ['open']
        body = {'course_id': course, 'class_group': 'G2', 'meeting_id': m['P']}
        with ThreadPoolExecutor(2) as pool:
            replies = list(pool.map(lambda c: c.post('/sessions/open', json=body, headers=staff(w, 'Bee')), [one, two]))
        assert sorted(r.status_code for r in replies) == [201, 400], [r.text for r in replies]
        assert [s for _, s in class_of(m['P'])] == ['open']


def checkin(api, w, monkeypatch, student, session_id):
    from db.models import FaceEmbedding
    from routers import sessions
    vector = struct.pack('512f', *([1.0] * 512))
    with SessionLocal.begin() as db:
        if not db.query(FaceEmbedding).filter_by(student_id=sid(w, student)).first():
            db.add(FaceEmbedding(student_id=sid(w, student), embedding=vector, is_active=True))
    monkeypatch.setattr(sessions, 'extract_live_embedding', lambda image: vector)
    monkeypatch.setattr(sessions, 'verify_network', lambda **kwargs: (True, 'Synthetic campus evidence'))
    challenge = api.post(f'/sessions/{session_id}/checkin-challenge', headers=pupil(w, student))
    if challenge.status_code != 200:
        return challenge
    return api.post(f'/sessions/{session_id}/attend', json={'wifi_ssid': 'QA Campus', 'image_base64': 'synthetic',
                                                             'challenge_token': challenge.json()['challenge_token']}, headers=pupil(w, student))


def records_of(student_id, session_id):
    with SessionLocal() as db:
        return [r.status for r in db.query(AttendanceRecord).filter_by(student_id=student_id, session_id=session_id)]


def test_d02_independent_gates_and_exact_student_checkin(w, api, student_api, quiet_sync, monkeypatch):
    """Different staff, same group: Bee's Tutorial G1 is running, Yong's Practical G1 (next) is opened early. Both are open.
    The student list puts the running class first and states each class; the installed app's first-match picks the running
    class; check-in reaches only the running class, the early one refuses until its start, a second check-in is refused."""
    from routers import sessions, students
    course, m = probe_course(w, {'T': ('Bee', 'Tutor', 'G1', -30, 30), 'P': ('Yong', 'Practical', 'G1', 30, 90)}, {'A1': 'G1', 'A2': 'G1'})
    # Open the later class FIRST, so the database order would put it in front without the server ordering.
    practical = api.post('/sessions/open', json={'course_id': course, 'class_group': 'G1', 'meeting_id': m['P']}, headers=staff(w, 'Yong'))
    tutorial = api.post('/sessions/open', json={'course_id': course, 'class_group': 'G1'}, headers=staff(w, 'Bee'))
    assert practical.status_code == 201 and tutorial.status_code == 201, (practical.text, tutorial.text)
    tut_id, prac_id = tutorial.json()['id'], practical.json()['id']
    assert tutorial.json()['meeting_id'] == m['T']

    listed = [row for row in student_api.get('/students/me/active-sessions', headers=pupil(w, 'A1')).json() if str(row['course_id']) == str(course)]
    assert [(row['id'], row['checkin_state'], row['meeting_id']) for row in listed] == [(tut_id, 'eligible', m['T']), (prac_id, 'waiting', m['P'])]
    code = listed[0]['course_code']
    assert legacy_flutter_pick(listed, code, 'G1')['id'] == tut_id            # installed app: the running class
    assert legacy_flutter_pick(list(reversed(listed)), code, 'G1')['id'] == prac_id   # why the server order matters

    assert checkin(student_api, w, monkeypatch, 'A1', prac_id).status_code == 403     # waiting: not started yet
    assert records_of(sid(w, 'A1'), prac_id) == []
    first = checkin(student_api, w, monkeypatch, 'A1', tut_id)
    assert first.status_code == 200, first.text
    assert records_of(sid(w, 'A1'), tut_id) == ['present'] and records_of(sid(w, 'A1'), prac_id) == []
    assert checkin(student_api, w, monkeypatch, 'A1', tut_id).status_code == 400      # duplicate
    after = [row for row in student_api.get('/students/me/active-sessions', headers=pupil(w, 'A1')).json() if str(row['course_id']) == str(course)]
    assert [(row['id'], row['checkin_state']) for row in after] == [(tut_id, 'checked_in'), (prac_id, 'waiting')]
    action = student_api.get('/students/me/next-action', headers=pupil(w, 'A1')).json()
    assert action['session'] is None or action['session'].get('checkin_state') in ('eligible', 'waiting')

    # Later: the Practical has started, the Tutorial has ended.
    later = utcnow() + timedelta(minutes=35)
    monkeypatch.setattr(sessions, 'utcnow', lambda: later)
    monkeypatch.setattr(sessions, 'campus_now', lambda: later + local_offset())
    monkeypatch.setattr(students, 'utcnow', lambda: later)
    listed = [row for row in student_api.get('/students/me/active-sessions', headers=pupil(w, 'A1')).json() if str(row['course_id']) == str(course)]
    assert [(row['id'], row['checkin_state']) for row in listed] == [(prac_id, 'eligible')]
    assert checkin(student_api, w, monkeypatch, 'A1', prac_id).status_code == 200
    assert records_of(sid(w, 'A1'), prac_id) == ['present'] and records_of(sid(w, 'A1'), tut_id) == ['present']
    record('d02_independent_gates', {'tutorial': tut_id, 'practical': prac_id, 'listed_before': [(r['id'], r['checkin_state']) for r in after]})


def test_d02_lecture_and_tutorial_and_closing_and_absences(w, api, student_api, quiet_sync, monkeypatch):
    """Lecture (Yong, running) + Tutorial G1 (Bee, opened early): the Lecture is first for a G1 student; each class closes at
    its own end; absences are written per class for invited students without a record, after the day ends."""
    from domain import session_sync
    course, m = probe_course(w, {'L': ('Yong', 'Lecture', None, -30, 30), 'T': ('Bee', 'Tutor', 'G1', 30, 60)}, {'A1': 'G1', 'B1': 'G2'})
    lecture = api.post('/sessions/open', json={'course_id': course, 'class_group': 'All'}, headers=staff(w, 'Yong')).json()
    tutorial = api.post('/sessions/open', json={'course_id': course, 'class_group': 'G1', 'meeting_id': m['T']}, headers=staff(w, 'Bee')).json()
    listed = [row for row in student_api.get('/students/me/active-sessions', headers=pupil(w, 'A1')).json() if str(row['course_id']) == str(course)]
    assert [(row['id'], row['checkin_state']) for row in listed] == [(lecture['id'], 'eligible'), (tutorial['id'], 'waiting')]
    assert legacy_flutter_pick(listed, listed[0]['course_code'], 'G1')['id'] == lecture['id']
    b1 = [row['id'] for row in student_api.get('/students/me/active-sessions', headers=pupil(w, 'B1')).json() if str(row['course_id']) == str(course)]
    assert b1 == [lecture['id']]                     # a G2 student never sees the G1 tutorial
    assert checkin(student_api, w, monkeypatch, 'A1', lecture['id']).status_code == 200

    def sync_at(moment):
        monkeypatch.setattr(session_sync, 'utcnow', lambda: moment)
        with SessionLocal() as db:
            session_sync._sync_class_sessions_now(db)
    def state(session_id):
        with SessionLocal() as db:
            row = db.get(ClassSession, session_id)
            return row.status, row.is_open, row.closed_at == row.scheduled_end
    sync_at(utcnow() + timedelta(minutes=45))        # the Lecture has ended, the Tutorial runs
    assert state(lecture['id']) == ('completed', False, True) and state(tutorial['id'])[0] == 'open'
    end_of_day = ma_world.local_utc(campus_now().date(), '23:59') + timedelta(minutes=1)
    sync_at(end_of_day)
    assert state(tutorial['id']) == ('completed', False, True)
    assert records_of(sid(w, 'A1'), lecture['id']) == ['present'] and records_of(sid(w, 'B1'), lecture['id']) == ['absent']
    assert records_of(sid(w, 'A1'), tutorial['id']) == ['absent'] and records_of(sid(w, 'B1'), tutorial['id']) == []


def test_d02_replacement_class_opens_by_id_and_takes_checkins(w, api, student_api, quiet_sync, monkeypatch):
    """A replacement has no weekly slot: the timetable route cannot open it, the class row can (original lecturer only);
    students see it as a replacement with no meeting and can check in while it runs."""
    from routers import sessions
    monkeypatch.setattr(sessions, '_notify_course_people', lambda *a: None)
    monkeypatch.setattr(sessions, '_audit_class_action', lambda *a: None)
    course, m = probe_course(w, {'T': ('Bee', 'Tutor', 'G1', 120, 150)}, {'A2': 'G1'})
    start = utcnow() + timedelta(minutes=120)
    with SessionLocal.begin() as db:
        original = ClassSession(course_id=course, meeting_id=m['T'], class_group='G1', status='cancelled', is_open=False,
                                scheduled_start=start, scheduled_end=start + timedelta(minutes=30), room='Z-T')
        db.add(original)
        db.flush()
        original_id = original.id
    begin = utcnow() - timedelta(minutes=5)
    replacement = api.post(f'/sessions/{original_id}/replacement', headers=staff(w, 'Bee'), json={
        'scheduled_start': begin.isoformat() + 'Z', 'scheduled_end': (begin + timedelta(minutes=30)).isoformat() + 'Z', 'room': 'Z-R'})
    assert replacement.status_code == 201, replacement.text
    rep_id = replacement.json()['id']
    assert replacement.json()['role'] == 'Tutor'      # D-05: the original's type
    assert api.post('/sessions/open', json={'course_id': course, 'class_group': 'G1'}, headers=staff(w, 'Bee')).status_code == 400
    assert api.post(f'/sessions/{rep_id}/open', headers=staff(w, 'Yong')).status_code == 403
    opened = api.post(f'/sessions/{rep_id}/open', headers=staff(w, 'Bee'))
    assert opened.status_code == 200 and opened.json()['status'] == 'open', opened.text
    listed = [row for row in student_api.get('/students/me/active-sessions', headers=pupil(w, 'A2')).json() if str(row['course_id']) == str(course)]
    assert [(row['id'], row['is_replacement'], row['meeting_id'], row['checkin_state']) for row in listed] == [(rep_id, True, None, 'eligible')]
    assert checkin(student_api, w, monkeypatch, 'A2', rep_id).status_code == 200
    assert records_of(sid(w, 'A2'), rep_id) == ['present']


def test_d05_class_type_on_class_lists(w, api):
    """Each class reports its own type; a replacement its original's; a class with no meeting reports none (not guessed)."""
    yong = {row['id']: row['role'] for row in api.get(f"/sessions/course/{w['courses']['ST']}/sessions", headers=staff(w, 'Yong')).json()}
    with SessionLocal() as db:
        meeting_role = {row.id: db.get(ClassMeeting, row.meeting_id).role for row in db.query(ClassSession).filter(ClassSession.id.in_(list(yong)))}
    assert yong and yong == meeting_role and {'Lecture', 'Tutor', 'Practical'} <= set(yong.values())
    bee = api.get(f"/sessions/course/{w['courses']['ST']}/sessions", headers=staff(w, 'Bee')).json()
    replacements = [row for row in bee if row['replacement_for_session_id']]
    assert replacements and all(row['role'] == 'Tutor' for row in replacements)
    start = utcnow() - timedelta(days=2)
    with SessionLocal.begin() as db:
        legacy = ClassSession(course_id=w['courses']['ST'], meeting_id=None, class_group='G1', status='completed', is_open=False,
                              opened_at=start, scheduled_start=start, scheduled_end=start + timedelta(hours=1))
        db.add(legacy)
        db.flush()
        legacy_id = legacy.id
    admin = {row['id']: row['role'] for row in api.get(f"/sessions/course/{w['courses']['ST']}/sessions", headers=staff(w, 'Amy')).json()}
    assert admin[legacy_id] is None
    with SessionLocal.begin() as db:
        db.query(ClassSession).filter_by(id=legacy_id).delete()


def test_d07_staff_app_edit_path_and_rules(w, api):
    """The installed staff app's path does not exist; the corrected path with a UUID student ID saves the change and keeps the
    existing rules (approved medical leave protected, colleague's class refused)."""
    lesson = new_class(w, 'ST', 'P1', 'completed', start=utcnow() - timedelta(days=3))
    a1, a2 = sid(w, 'A1'), sid(w, 'A2')
    assert api.put(f'/sessions/{lesson}/attendance/{a1}', json={'status': 'present'}, headers=staff(w, 'Yong')).status_code in (404, 405)
    assert records_of(a1, lesson) == []
    assert api.put(f'/sessions/attendance/{lesson}/{a1}', json={'status': 'present'}, headers=staff(w, 'Yong')).status_code == 200
    assert records_of(a1, lesson) == ['present']
    roster = {row['student_id']: row['status'] for row in api.get(f'/sessions/{lesson}/attendance', headers=staff(w, 'Yong')).json()['attendance_list']}
    assert roster[a1] == 'present'                    # what Web and the app read back
    with SessionLocal.begin() as db:
        db.add(AttendanceRecord(student_id=a2, session_id=lesson, status='mc_approved'))
    assert api.put(f'/sessions/attendance/{lesson}/{a2}', json={'status': 'present'}, headers=staff(w, 'Yong')).status_code == 409
    assert records_of(a2, lesson) == ['mc_approved']
    assert api.put(f'/sessions/attendance/{lesson}/{a1}', json={'status': 'absent'}, headers=staff(w, 'Bee')).status_code == 403
    assert records_of(a1, lesson) == ['present']
