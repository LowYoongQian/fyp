"""Course Notice publishing follows teaching assignments (owner decision G-08, 2026-12-02).

Why these matter: a course notice is pushed to students' inboxes. Who may publish, and to whom, must come from the
person's actual teaching assignments in that course (a Lecture covers every group, a Tutorial/Practical its own group),
never from the staff designation; a direct API call must not widen the audience; each student is notified once; and
students outside the audience must not see the notice in their list or notifications.

Cast (on top of test_finalized_business_rules' world; synthetic qa_migration_* database only):
  Course 0 groups: Bea G1, Ali G2, Cai G3.  Course 1: Ali G2.
  Academic Model V2 allows one class per course, type and group (one teacher each), so the cast shares no class:
  Lee  "Lecturer":  Lecture (course 0 and 1) + Practical G2 (course 1, overlapping its Lecture)  -> owner's Example A
  Bo   "Tutor":     Tutorial G3 + Practical G1 (course 0), no Lecture; Tutorial G2 (course 1)    -> Example B, two courses
  Cy   "Practical": Tutorial G2 + Practical G2 (course 0)                                       -> Example C (same group)
  Tan  "Tutor":     Tutorial G1.   Wong "Practical": Practical G3.
  Owen "Lecturer":  owns both courses, no class meeting (no teaching assignment).
"""
import json
from datetime import datetime, timedelta
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select

from test_finalized_business_rules import bearer, verify_standalone_database, world  # noqa: F401  (fixtures)
from db.database import SessionLocal
from db.models import Announcement, ClassMeeting, Course, Enrolment, Lecturer, Student, TeachingRuleVersion, User, UserNotification
from domain import announcements
from integrations import announcement_files
from routers import admin_config, attendance_features, lecturers, student_self
from utils.timeutil import utcnow

pytestmark = pytest.mark.filterwarnings('ignore::DeprecationWarning')


@pytest.fixture
def api():
    app = FastAPI()
    for module in (lecturers, student_self, attendance_features, admin_config):
        app.include_router(module.router)
    with TestClient(app, raise_server_exceptions=False) as test_client:
        yield test_client


def _meeting(db, w, course, who, role, group):
    meeting = ClassMeeting(course_id=w['courses'][course], meeting_key=f'cns-{uuid4().hex[:10]}', day='Monday', start='15:00',
                           end='16:00', room='CNS', lecturer_id=w['staff'][who][1], role=role, class_group=group)
    db.add(meeting)
    db.flush()
    # A mid-term assignment starts next teaching week (timetable versioning); like `world`, date it from today.
    db.query(TeachingRuleVersion).filter_by(meeting_id=meeting.id).update({'effective_date': w['today']})


def _unused_code(db, column, prefix, digits):
    """FAF-02: the first code no row uses yet, checked in the same transaction (a bare random draw could collide with the
    codes the shared `world` fixture draws)."""
    taken = set(db.scalars(select(column).where(column.like(prefix + '%'))))
    return next(code for code in (f'{prefix}{n:0{digits}d}' for n in range(1, 10 ** digits)) if code not in taken)


@pytest.fixture
def cast(world):
    w = world
    with SessionLocal.begin() as db:
        for name, designation in (('Bo', 'Tutor'), ('Cy', 'Practical')):
            account = User(email=f'cns-{name.lower()}-{uuid4().hex[:7]}@test.invalid', password_hash='unused', role='lecturer', status='Active')
            db.add(account)
            db.flush()
            teacher = Lecturer(user_id=account.id, name=f'CNS {name}', staff_id=_unused_code(db, Lecturer.staff_id, 'T', 6), role=designation)
            db.add(teacher)
            db.flush()
            w['staff'][name] = (account.id, teacher.id)
        for name, designation in (('Lee', 'Lecturer'), ('Tan', 'Tutor'), ('Wong', 'Practical'), ('Owen', 'Lecturer')):
            db.get(Lecturer, w['staff'][name][1]).role = designation
        account = User(email=f'cns-cai-{uuid4().hex[:7]}@test.invalid', password_hash='unused', role='student', status='Active')
        db.add(account)
        db.flush()
        cai = Student(user_id=account.id, name='CNS Cai', student_code=_unused_code(db, Student.student_code, 'ST', 7))
        db.add(cai)
        db.flush()
        w['students']['Cai'] = (account.id, cai.id)
        db.add(Enrolment(course_id=w['courses'][0], student_id=cai.id, class_group='G3'))
        # The world's Practical G2 (Wong) becomes Cy's: one class per course, type and group (DB-3).
        db.query(ClassMeeting).filter_by(course_id=w['courses'][0], role='Practical', class_group='G2').delete()
        for course, who, role, group in ((1, 'Lee', 'Practical', 'G2'),
                                         (0, 'Bo', 'Tutor', 'G3'), (0, 'Bo', 'Practical', 'G1'), (1, 'Bo', 'Tutor', 'G2'),
                                         (0, 'Cy', 'Tutor', 'G2'), (0, 'Cy', 'Practical', 'G2'), (0, 'Wong', 'Practical', 'G3')):
            _meeting(db, w, course, who, role, group)
    return w


def publish(api, w, who, group, course=0, title=None):
    body = {'course_id': w['courses'][course], 'target_group': group, 'title': title or f'Notice {uuid4().hex[:6]}',
            'content': 'Synthetic course notice.'}
    return api.post('/lecturers/me/course-announcements', data=body, headers=bearer(w['staff'][who][0]))


def notified(notice_id):
    """Student user ids that hold a delivery of this notice (one row per user is enforced by the dedupe key)."""
    with SessionLocal() as db:
        rows = db.query(UserNotification.user_id).filter(UserNotification.dedupe_key == f'announcement:{notice_id}').all()
    assert len(rows) == len({user_id for (user_id,) in rows})
    return {user_id for (user_id,) in rows}


def students(w, *names):
    return {w['students'][name][0] for name in names}


def sees(api, w, name, notice_id):
    reply = api.get('/students/me/announcements', headers=bearer(w['students'][name][0]))
    assert reply.status_code == 200, reply.text
    return notice_id in {row['id'] for row in reply.json()}


def options(api, w, who):
    reply = api.get('/lecturers/me/course-announcement-options', headers=bearer(w['staff'][who][0]))
    assert reply.status_code == 200, reply.text
    return {row['id']: (row['all_groups'], row['groups']) for row in reply.json()}


def created(reply):
    assert reply.status_code == 201, reply.text
    return reply.json()['id']


# 1 + 6 -------------------------------------------------------------------------------------------------------------
def test_lecture_assignment_reaches_every_group_once_example_a(cast, api):
    """Example A: a Lecture -> may notify the whole course; each student exactly once, also where a Lecture and a group class overlap."""
    w = cast
    assert options(api, w, 'Lee')[w['courses'][0]] == (True, ['G1', 'G2', 'G3'])
    notice = created(publish(api, w, 'Lee', 'all'))
    assert notified(notice) == students(w, 'Bea', 'Ali', 'Cai')
    assert all(sees(api, w, name, notice) for name in ('Bea', 'Ali', 'Cai'))
    group = created(publish(api, w, 'Lee', 'G2'))   # the Lecture also covers a single group
    assert notified(group) == students(w, 'Ali')
    assert options(api, w, 'Lee')[w['courses'][1]] == (True, ['G2'])
    overlap = created(publish(api, w, 'Lee', 'all', course=1))   # Lecture + Practical G2 both reach Ali: one delivery
    assert notified(overlap) == students(w, 'Ali')


# 2 + 3 -------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize('who, group, inside, outside', [('Tan', 'G1', 'Bea', ('Ali', 'Cai')),     # Tutorial, one group
                                                         ('Wong', 'G3', 'Cai', ('Bea', 'Ali'))])   # Practical, one group
def test_single_group_assignment_reaches_only_that_group(cast, api, who, group, inside, outside):
    w = cast
    assert options(api, w, who)[w['courses'][0]] == (False, [group])
    notice = created(publish(api, w, who, group))
    assert notified(notice) == students(w, inside)
    assert sees(api, w, inside, notice) and not any(sees(api, w, name, notice) for name in outside)


# 4 + 7 -------------------------------------------------------------------------------------------------------------
def test_tutorial_and_practical_in_different_groups_and_across_courses_example_b(cast, api):
    """Example B: G1 and G3 only (no Lecture, so never "all"); in the second course only that course's own group."""
    w = cast
    assert options(api, w, 'Bo') == {w['courses'][0]: (False, ['G1', 'G3']), w['courses'][1]: (False, ['G2'])}
    g1, g3 = created(publish(api, w, 'Bo', 'G1')), created(publish(api, w, 'Bo', 'G3'))
    assert notified(g1) | notified(g3) == students(w, 'Bea', 'Cai')
    assert not sees(api, w, 'Ali', g1) and not sees(api, w, 'Ali', g3)
    reply = publish(api, w, 'Bo', 'all')
    assert reply.status_code == 403 and 'Lecture' in reply.json()['detail']
    assert publish(api, w, 'Bo', 'G2').status_code == 403   # course 0 G2 belongs to others
    other = created(publish(api, w, 'Bo', 'G2', course=1))   # course 1: Bo's own G2 tutorial
    assert notified(other) == students(w, 'Ali')


# 5 + 10 ------------------------------------------------------------------------------------------------------------
def test_two_assignments_for_the_same_group_notify_each_student_once_example_c(cast, api):
    w = cast
    assert options(api, w, 'Cy')[w['courses'][0]] == (False, ['G2'])
    notice = created(publish(api, w, 'Cy', 'G2'))
    assert notified(notice) == students(w, 'Ali')
    # Reading the inbox (which back-fills deliveries) and re-saving the notice must not add a second delivery.
    student_headers = bearer(w['students']['Ali'][0])
    inbox = api.get('/notifications', headers=student_headers)
    assert inbox.status_code == 200
    delivery_id = next(item['id'] for item in inbox.json() if item['payload'].get('announcement_id') == notice)
    assert api.patch(f'/notifications/{delivery_id}/read', headers=student_headers).status_code == 200
    body = {'course_id': w['courses'][0], 'target_group': 'G2', 'title': 'Edited', 'content': 'Still synthetic.'}
    assert api.put(f'/lecturers/me/course-announcements/{notice}', data=body, headers=bearer(w['staff']['Cy'][0])).status_code == 200
    assert api.get('/notifications', headers=student_headers).status_code == 200
    with SessionLocal() as db:
        assert db.query(UserNotification).filter_by(user_id=w['students']['Ali'][0], dedupe_key=f'announcement:{notice}').count() == 1
        assert db.get(UserNotification, delivery_id).read_at is not None
    assert publish(api, w, 'Cy', 'all').status_code == 403


# 8 -----------------------------------------------------------------------------------------------------------------
def test_no_teaching_assignment_means_no_publishing_whatever_the_designation(cast, api):
    """Owen owns both courses and is designated "Lecturer" but teaches no class: no notice options, every attempt refused."""
    w = cast
    assert options(api, w, 'Owen') == {}
    for group in ('all', 'G1'):
        reply = publish(api, w, 'Owen', group)
        assert reply.status_code == 403 and reply.json()['detail'] == 'You have no teaching assignment in this course'
    assert options(api, w, 'Tan').keys() == {w['courses'][0]}   # nothing in course 1, where Tan teaches nothing
    assert publish(api, w, 'Tan', 'G2', course=1).status_code == 403
    with SessionLocal() as db:
        assert db.query(Announcement).filter(Announcement.creator_user_id.in_([w['staff']['Owen'][0], w['staff']['Tan'][0]])).count() == 0


# 9 -----------------------------------------------------------------------------------------------------------------
def test_direct_requests_cannot_widen_the_audience(cast, api):
    w = cast
    for group, status in (('all', 403), ('G2', 403), ('G3', 403), ('G9', 400), ('ALL', 403)):
        assert publish(api, w, 'Tan', group).status_code == status, group
    bad = api.post('/lecturers/me/course-announcements', headers=bearer(w['staff']['Tan'][0]),
                   data={'course_id': 'not-a-course', 'target_group': 'G1', 'title': 'x', 'content': 'y'})
    assert bad.status_code == 403
    own = created(publish(api, w, 'Tan', 'G1'))
    # Re-targeting one's own notice to another group or the whole course is refused and changes nothing.
    for group in ('G2', 'all'):
        body = {'course_id': w['courses'][0], 'target_group': group, 'title': 'Widened', 'content': 'No.'}
        assert api.put(f'/lecturers/me/course-announcements/{own}', data=body, headers=bearer(w['staff']['Tan'][0])).status_code == 403
    with SessionLocal() as db:
        row = db.get(Announcement, own)
        assert (row.target_group, row.title != 'Widened') == ('G1', True)
    assert notified(own) == students(w, 'Bea')
    # Someone else's notice cannot be edited or deleted (ownership unchanged).
    lees = created(publish(api, w, 'Lee', 'all'))
    body = {'course_id': w['courses'][0], 'target_group': 'G1', 'title': 'Hijack', 'content': 'No.'}
    assert api.put(f'/lecturers/me/course-announcements/{lees}', data=body, headers=bearer(w['staff']['Tan'][0])).status_code == 404
    assert api.delete(f'/lecturers/me/course-announcements/{lees}', headers=bearer(w['staff']['Tan'][0])).status_code == 404
    assert api.delete(f'/lecturers/me/course-announcements/{own}', headers=bearer(w['staff']['Tan'][0])).status_code == 200


# 11 ----------------------------------------------------------------------------------------------------------------
def test_students_outside_the_audience_cannot_reach_the_notice(cast, api):
    w = cast
    notice = created(publish(api, w, 'Tan', 'G1'))
    for name in ('Ali', 'Cai'):
        headers = bearer(w['students'][name][0])
        assert not sees(api, w, name, notice)
        inbox = api.get('/notifications', headers=headers).json()
        assert all(row['payload'].get('announcement_id') != notice for row in inbox)
        assert api.get(f'/students/me/announcements/{notice}/attachment', headers=headers).status_code == 404
    with SessionLocal() as db:
        bea_delivery = db.query(UserNotification.id).filter_by(user_id=w['students']['Bea'][0], dedupe_key=f'announcement:{notice}').scalar()
    assert bea_delivery
    # Another student's delivery is not found at all; the recipient reaches it (notices have no separate detail view).
    outsider = api.get(f'/notifications/{bea_delivery}/detail', headers=bearer(w['students']['Ali'][0]))
    assert (outsider.status_code, outsider.json()['detail']) == (404, 'Notification not found.')
    owner = api.get(f'/notifications/{bea_delivery}/detail', headers=bearer(w['students']['Bea'][0]))
    assert owner.json()['detail'] == 'This notification has no detail view.'


def test_scheduled_notice_cannot_deliver_after_assignment_removal(cast, api, monkeypatch):
    w = cast
    now = utcnow()
    course_id = w['courses'][0]
    headers = bearer(w['staff']['Lee'][0])
    monkeypatch.setattr(lecturers, 'upload_announcement_file', lambda *args: None)
    monkeypatch.setattr(announcement_files, 'download', lambda _: b'synthetic PDF')
    data = {'course_id': course_id, 'target_group': 'G2', 'title': 'Scheduled', 'content': 'Synthetic',
            'publish_start': (now + timedelta(hours=1)).isoformat()}
    pending = created(api.post('/lecturers/me/course-announcements', data=data, headers=headers,
                               files={'attachment': ('synthetic.pdf', b'synthetic PDF', 'application/pdf')}))
    data.pop('publish_start')
    delivered = created(api.post('/lecturers/me/course-announcements', data=data, headers=headers,
                                 files={'attachment': ('synthetic.pdf', b'synthetic PDF', 'application/pdf')}))
    assert notified(pending) == set()
    assert notified(delivered) == students(w, 'Ali')

    # Remove the qualifying teaching scope while retaining the earlier rule's course ownership and designation.
    lee = w['staff']['Lee'][1]
    with SessionLocal.begin() as db:
        db.get(Course, course_id).lecturer_id = lee
        db.query(ClassMeeting).filter_by(course_id=course_id, lecturer_id=lee).update({'lecturer_id': None})
        db.get(Announcement, pending).publish_start = now
    assert course_id not in options(api, w, 'Lee')

    for name in ('Bea', 'Cai', 'Ali'):
        student = bearer(w['students'][name][0])
        assert not sees(api, w, name, pending)
        for path in ('/notifications', '/notifications/inbox'):
            inbox = api.get(path, headers=student)
            assert inbox.status_code == 200, inbox.text
            items = inbox.json() if path == '/notifications' else inbox.json()['items']
            assert all(item['payload'].get('announcement_id') != pending for item in items)
        assert api.get(f'/students/me/announcements/{pending}/attachment', headers=student).status_code == 404
        assert sees(api, w, name, delivered) == (name == 'Ali')
        attachment = api.get(f'/students/me/announcements/{delivered}/attachment', headers=student)
        assert attachment.status_code == (200 if name == 'Ali' else 404)
        if name == 'Ali':
            assert attachment.content == b'synthetic PDF'
    assert notified(pending) == set()


def test_scheduled_notice_reaches_only_its_group_at_publication(cast, api, monkeypatch):
    w = cast
    publish_at = utcnow() + timedelta(hours=1)
    notice = created(api.post('/lecturers/me/course-announcements', headers=bearer(w['staff']['Cy'][0]),
                              data={'course_id': w['courses'][0], 'target_group': 'G2', 'title': 'Scheduled',
                                    'content': 'Synthetic', 'publish_start': publish_at.isoformat()}))
    assert notified(notice) == set()
    assert not sees(api, w, 'Ali', notice)
    monkeypatch.setattr(announcements, 'utcnow', lambda: publish_at)
    for name in ('Ali', 'Bea', 'Cai'):
        assert sees(api, w, name, notice) == (name == 'Ali')
        inbox = api.get('/notifications/inbox', headers=bearer(w['students'][name][0]))
        assert inbox.status_code == 200, inbox.text
        assert any(item['payload'].get('announcement_id') == notice for item in inbox.json()['items']) == (name == 'Ali')
    assert notified(notice) == students(w, 'Ali')


@pytest.mark.parametrize('creator,authorized', [('Owen', False), ('promoted', False), (None, False), ('Lee', True)])
def test_historical_notice_without_delivery_evidence_requires_current_scope(cast, api, monkeypatch, creator, authorized):
    """Option A uses current scope for an unverified row, including an unknown creator."""
    w = cast
    monkeypatch.setattr(announcement_files, 'download', lambda _: b'historical PDF')
    with SessionLocal.begin() as db:
        code = db.get(Course, w['courses'][0]).course_code
        if creator == 'promoted':
            creator = 'Owen'
            db.get(User, w['staff'][creator][0]).role = 'admin'
        old = Announcement(title='Earlier', content='Unverified publication.', faculty='Course', department='Academic',
                           publisher='Legacy staff', target_scope='course', target_role='students', target_course_code=code,
                           target_group='G2', creator_user_id=w['staff'][creator][0] if creator else None,
                           created_at=utcnow() - timedelta(days=10), attachment_path='legacy/original.pdf')
        db.add(old)
        db.flush()
        old = old.id
    for name in ('Bea', 'Ali', 'Cai'):
        allowed = authorized and name == 'Ali'
        headers = bearer(w['students'][name][0])
        assert sees(api, w, name, old) == allowed
        attachment = api.get(f'/students/me/announcements/{old}/attachment', headers=headers)
        assert attachment.status_code == (200 if allowed else 404)
        if allowed:
            assert attachment.content == b'historical PDF'
        inbox = api.get('/notifications/inbox', headers=headers)
        assert inbox.status_code == 200, inbox.text
        assert all(item['payload'].get('announcement_id') != old for item in inbox.json()['items'])
    assert notified(old) == set()
    with SessionLocal() as db:
        row = db.get(Announcement, old)
        assert (row.target_course_code, row.target_group, row.attachment_path) == (code, 'G2', 'legacy/original.pdf')


@pytest.mark.parametrize('creator_known', [True, False])
def test_existing_delivered_and_admin_notices_remain_visible(cast, api, monkeypatch, creator_known):
    w = cast
    monkeypatch.setattr(announcement_files, 'download', lambda _: b'original historical PDF')
    with SessionLocal.begin() as db:
        code = db.get(Course, w['courses'][0]).course_code
        old = Announcement(title='Earlier', content='Previously delivered.', faculty='Course', department='Academic',
                           publisher='FBR Owen', target_scope='course', target_role='students', target_course_code=code,
                           target_group='all', creator_user_id=w['staff']['Owen'][0] if creator_known else None,
                           attachment_path='legacy/original.pdf', attachment_mime_type='application/pdf')
        admin = Announcement(title='Admin', content='From the office.', faculty='Course', department='Academic',
                             publisher='ADMIN', target_scope='course', target_role='students', target_course_code=code,
                             target_group='G2', creator_user_id=w['admin'])
        db.add_all([old, admin])
        db.flush()
        old_id, admin_id = old.id, admin.id
        delivery = UserNotification(user_id=w['students']['Ali'][0], kind='course_announcement',
                                    title=old.title, body=old.content, dedupe_key=f'announcement:{old.id}',
                                    payload=json.dumps({'announcement_id': old.id}))
        db.add(delivery)
        db.flush()
        delivery_id = delivery.id
    for name in ('Bea', 'Ali', 'Cai'):
        allowed = name == 'Ali'
        headers = bearer(w['students'][name][0])
        assert sees(api, w, name, old_id) == allowed
        inbox = api.get('/notifications/inbox', headers=headers)
        assert inbox.status_code == 200, inbox.text
        assert any(item['id'] == delivery_id for item in inbox.json()['items']) == allowed
        attachment = api.get(f'/students/me/announcements/{old_id}/attachment', headers=headers)
        assert attachment.status_code == (200 if allowed else 404)
        if allowed:
            assert attachment.content == b'original historical PDF'
    assert notified(old_id) == students(w, 'Ali')
    assert sees(api, w, 'Ali', admin_id) and not sees(api, w, 'Bea', admin_id)
    assert api.get('/lecturers/me/course-announcement-options', headers=bearer(w['admin'])).status_code == 403


def test_admin_publication_keeps_verifiable_provenance(cast, api):
    w = cast
    with SessionLocal.begin() as db:
        teacher = db.get(Lecturer, w['staff']['Owen'][1])
        teacher.role = 'Admin'
        db.get(User, teacher.user_id).role = 'admin'
        code = db.get(Course, w['courses'][0]).course_code
    notice_id = created(api.post('/admin/announcements', headers=bearer(w['staff']['Owen'][0]),
                                 json={'title': 'Admin', 'content': 'Original G2 notice', 'faculty': 'Course',
                                       'department': 'Academic', 'target_scope': 'course', 'target_role': 'students',
                                       'target_course_code': code, 'target_group': 'G2'}))
    with SessionLocal.begin() as db:
        db.get(Announcement, notice_id).creator_user_id = None  # creator FK after deletion
    assert sees(api, w, 'Ali', notice_id)
    assert not sees(api, w, 'Bea', notice_id)
    assert not sees(api, w, 'Cai', notice_id)


@pytest.mark.parametrize('change,historical,delivery_kind', [
    pytest.param('transfer', False, 'course_announcement', id='current-transfer'),
    pytest.param('withdrawal', False, 'course_announcement', id='current-withdrawal'),
    pytest.param('transfer', True, 'course_announcement', id='historical-transfer'),
    pytest.param('withdrawal', True, 'course_announcement', id='historical-withdrawal'),
    pytest.param('transfer', False, 'general_announcement', id='general-kind-linked-to-course'),
])
def test_course_notice_audience_follows_current_enrolment(cast, api, monkeypatch, change, historical, delivery_kind):
    w = cast
    course_id = w['courses'][0]
    monkeypatch.setattr(lecturers, 'upload_announcement_file', lambda *args: None)
    monkeypatch.setattr(announcement_files, 'download', lambda _: b'authorized PDF')
    with SessionLocal.begin() as db:
        db.query(Enrolment).filter_by(student_id=w['students']['Bea'][1], course_id=course_id).one().class_group = 'G2'
    if historical:
        with SessionLocal.begin() as db:
            notice = Announcement(title='Private G2 notice', content='G2-only preview', faculty='Course', department='Academic',
                                  publisher='FBR Owen', creator_user_id=w['staff']['Owen'][0],
                                  target_scope='course', target_role='students', target_course_code=db.get(Course, course_id).course_code,
                                  target_group='G2', attachment_path='legacy/g2.pdf', created_at=utcnow() - timedelta(days=10))
            db.add(notice)
            db.flush()
            notice_id = notice.id
            for student in ('Ali', 'Bea'):
                db.add(UserNotification(user_id=w['students'][student][0], kind='course_announcement', title=notice.title,
                                        body=notice.content, dedupe_key=f'announcement:{notice_id}',
                                        payload=json.dumps({'announcement_id': notice_id})))
    else:
        notice_id = created(api.post('/lecturers/me/course-announcements', headers=bearer(w['staff']['Cy'][0]),
                                     data={'course_id': course_id, 'target_group': 'G2',
                                           'title': 'Private G2 notice', 'content': 'G2-only preview'},
                                     files={'attachment': ('g2.pdf', b'authorized PDF', 'application/pdf')}))

    with SessionLocal.begin() as db:
        delivered = db.query(UserNotification).filter_by(dedupe_key=f'announcement:{notice_id}').all()
        deliveries = {row.user_id: row.id for row in delivered}
        for row in delivered:
            row.kind = delivery_kind
        other = UserNotification(user_id=w['students']['Ali'][0], kind='general_announcement', title='General update',
                                 body='Keep this unrelated notification visible', dedupe_key='synthetic-general-update')
        db.add(other)
        db.flush()
        other_id = other.id
    ali = bearer(w['students']['Ali'][0])
    ali_delivery = deliveries[w['students']['Ali'][0]]
    if historical:
        assert api.patch(f'/notifications/{ali_delivery}/read', headers=ali).status_code == 200

    def check_access(name, allowed):
        headers = bearer(w['students'][name][0])
        delivered_id = deliveries.get(w['students'][name][0])
        legacy = api.get('/notifications', headers=headers)
        inbox = api.get('/notifications/inbox', headers=headers)
        assert legacy.status_code == inbox.status_code == 200
        for response, items in ((legacy, legacy.json()), (inbox, inbox.json()['items'])):
            assert any(row['payload'].get('announcement_id') == notice_id for row in items) == allowed
            if not allowed:
                assert 'Private G2 notice' not in response.text
                assert 'G2-only preview' not in response.text
        assert sees(api, w, name, notice_id) == allowed
        attachment = api.get(f'/students/me/announcements/{notice_id}/attachment', headers=headers)
        assert attachment.status_code == (200 if allowed else 404)
        if allowed:
            assert attachment.content == b'authorized PDF'
        if delivered_id:
            detail = api.get(f'/notifications/{delivered_id}/detail', headers=headers)
            assert detail.status_code == 404
            assert detail.json()['detail'] == ('This notification has no detail view.' if allowed else 'Notification not found.')
        return inbox.json()

    before = check_access('Ali', True)
    first_page = api.get('/notifications/inbox', params={'limit': 1}, headers=ali).json()
    cursor = first_page['next_cursor']
    assert cursor is not None
    second_page = api.get('/notifications/inbox', params={
        'limit': 1, 'before': cursor['before'], 'before_id': cursor['before_id'],
    }, headers=ali).json()
    assert first_page['total_count'] == second_page['total_count'] == before['total_count']
    with SessionLocal.begin() as db:
        delivery = db.get(UserNotification, ali_delivery)
        original = (delivery.title, delivery.body, delivery.read_at, delivery.created_at)
        link = db.query(Enrolment).filter_by(student_id=w['students']['Ali'][1], course_id=course_id).one()
        if change == 'transfer':
            link.class_group = 'G1'
        else:
            db.delete(link)
    after = check_access('Ali', False)
    assert after['total_count'] == before['total_count'] - 1
    assert after['unread_count'] == before['unread_count'] - (0 if historical else 1)
    assert sum(after['by_tab'].values()) == after['unread_count']
    assert other_id in {row['id'] for row in after['items']}
    after_cursor = api.get('/notifications/inbox', params={
        'limit': 1, 'before': cursor['before'], 'before_id': cursor['before_id'],
    }, headers=ali).json()
    assert after_cursor['total_count'] == after['total_count']
    assert 'Private G2 notice' not in json.dumps(after_cursor['items'])
    assert api.patch(f'/notifications/{ali_delivery}/read', headers=ali).status_code == 404
    assert api.patch('/notifications/read', headers=ali, json={'ids': [ali_delivery]}).json()['marked_count'] == 0
    assert check_access('Bea', True)['total_count'] >= 1
    check_access('Cai', False)
    with SessionLocal() as db:
        delivery = db.get(UserNotification, ali_delivery)
        assert (delivery.title, delivery.body, delivery.read_at, delivery.created_at) == original
        assert db.get(Announcement, notice_id).attachment_path
    assert notified(notice_id) == students(w, 'Ali', 'Bea')


# A4 (owner-approved 2026-12-06): K-02 / UAT-002 / CSQA-OBS-03 ------------------------------------------------------------
# A scheduled notice used to reach its students only when one of them read the inbox. The lifecycle loop now calls
# deliver_due_course_notices(); these tests call it with a controlled clock and never read the inbox before checking delivery.

def _device(w, name):
    """A synthetic Android device on a valid session for this student, so the user_notifications trigger queues pushes."""
    from db.models import AuthSession, PushDevice
    from domain.account_security import new_session
    with SessionLocal.begin() as db:
        user = db.get(User, w['students'][name][0])
        session = new_session(db, user, 'A4 phone')
        db.flush()
        db.add(PushDevice(user_id=user.id, session_id=session.id, token=f'a4-{name}-{uuid4().hex}-' + 'x' * 30, platform='android',
                          enabled=True, updated_at=utcnow()))


def _pushes(notice_id):
    from sqlalchemy import text
    with SessionLocal() as db:
        return db.execute(text('SELECT n.user_id, p.status, p.attempts, p.next_attempt_at FROM push_deliveries p '
                               'JOIN user_notifications n ON n.id = p.notification_id WHERE n.dedupe_key = :k'),
                          {'k': f'announcement:{notice_id}'}).all()


def _schedule(api, w, who, group, publish_at, course=0, **extra):
    return created(api.post('/lecturers/me/course-announcements', headers=bearer(w['staff'][who][0]),
                            data={'course_id': w['courses'][course], 'target_group': group, 'title': f'Scheduled {uuid4().hex[:6]}',
                                  'content': 'Synthetic scheduled notice', 'publish_start': publish_at.isoformat(), **extra}))


def test_a4_due_scheduled_notice_is_delivered_without_any_inbox_read_exactly_once(cast, api):
    w = cast
    _device(w, 'Ali'), _device(w, 'Bea')
    publish_at = utcnow() + timedelta(hours=1)
    notice = _schedule(api, w, 'Cy', 'G2', publish_at)                       # Cy: Tutorial + Practical G2 (Example C)
    deliver = attendance_features.deliver_due_course_notices
    # 1. Nothing before the publication time (one second early).
    deliver(now=publish_at - timedelta(seconds=1))   # (return values count every due notice in this shared DB, so check ours)
    assert notified(notice) == set() and _pushes(notice) == []
    # 2 + 3. At the publication time, with no inbox read: only G2 (Ali), one inbox row and one queued push for Ali's device.
    deliver(now=publish_at)
    assert notified(notice) == students(w, 'Ali')
    pushes = _pushes(notice)
    assert [(p.status, p.attempts) for p in pushes] == [('pending', 0)] and str(pushes[0].user_id) == w['students']['Ali'][0]
    # 5. Repeated worker runs (and a later inbox read) add nothing.
    for later in (publish_at, publish_at + timedelta(minutes=1), publish_at + timedelta(hours=2)):
        deliver(now=later)
    inbox = api.get('/notifications/inbox', headers=bearer(w['students']['Ali'][0]))
    assert inbox.status_code == 200
    assert [i['payload'].get('announcement_id') for i in inbox.json()['items']].count(notice) == 1
    assert notified(notice) == students(w, 'Ali') and len(_pushes(notice)) == 1
    # The delivery is the one the read path makes (CN-6 visibility unchanged): Ali sees it, Bea and Cai do not.
    with SessionLocal() as db:
        row = db.query(UserNotification).filter_by(dedupe_key=f'announcement:{notice}').one()
        assert (row.kind, json.loads(row.payload)['announcement_id']) == ('course_announcement', notice)


def test_a4_publisher_scope_and_recipient_eligibility_are_taken_at_publication(cast, api):
    """CN-7: an undelivered notice follows the publisher's current teaching scope; CN-2/CN-6: the audience is the group's
    enrolment when it is published (a student who left the group is not reached, one who joined is)."""
    w = cast
    publish_at = utcnow() + timedelta(hours=1)
    revoked = _schedule(api, w, 'Lee', 'G2', publish_at)                     # Lee: Lecture (every group)
    moving = _schedule(api, w, 'Cy', 'G2', publish_at)
    with SessionLocal.begin() as db:
        lee = w['staff']['Lee'][1]
        db.query(ClassMeeting).filter_by(course_id=w['courses'][0], lecturer_id=lee).update({'lecturer_id': None})
        db.query(Enrolment).filter_by(course_id=w['courses'][0], student_id=w['students']['Ali'][1]).update({'class_group': 'G1'})
        db.query(Enrolment).filter_by(course_id=w['courses'][0], student_id=w['students']['Bea'][1]).update({'class_group': 'G2'})
    attendance_features.deliver_due_course_notices(now=publish_at)
    assert notified(revoked) == set()                                        # publisher lost the qualifying assignment
    assert notified(moving) == students(w, 'Bea')                            # Ali moved out of G2, Bea moved in
    assert not sees(api, w, 'Ali', moving)


def test_a4_only_due_published_staff_course_notices_in_window_are_processed(cast, api, monkeypatch):
    w = cast
    now = utcnow()
    deliver = attendance_features.deliver_due_course_notices
    expired = _schedule(api, w, 'Cy', 'G2', now + timedelta(minutes=5), publish_end=(now + timedelta(minutes=10)).isoformat())
    deliver(now=now + timedelta(minutes=11))
    assert notified(expired) == set()       # its window has closed
    stale = _schedule(api, w, 'Cy', 'G2', now + timedelta(minutes=5))
    deliver(now=now + timedelta(days=2))
    assert notified(stale) == set()             # older than the lookback: read path only
    with SessionLocal.begin() as db:                                                           # an admin course notice is not touched
        admin_notice = Announcement(title='Admin', content='Admin', faculty='x', department='x', priority='Medium', publisher='Admin',
                                    target_scope='course', target_role='students', target_course_code=db.get(Course, w['courses'][0]).course_code,
                                    target_group='G2', target_audience=announcements.ADMIN_NOTICE, creator_user_id=w['admin'],
                                    publish_start=now - timedelta(minutes=1))
        db.add(admin_notice)
        db.flush()
        admin_id = admin_notice.id
    deliver(now=now)
    assert notified(admin_id) == set()
    # 6. Immediate publication is unchanged: delivered at once by the route, and the worker adds nothing.
    immediate = publish(api, w, 'Cy', 'G2')
    immediate_id = created(immediate)
    assert immediate.json()['recipient_count'] == 1 and notified(immediate_id) == students(w, 'Ali')
    deliver(now=utcnow())
    assert notified(immediate_id) == students(w, 'Ali')


def test_a4_queued_push_keeps_quiet_hours_and_retry(cast, api):
    """7. The worker only queues; the existing push worker still applies quiet hours and its retry back-off (synthetic sender,
    nothing leaves the machine)."""
    from datetime import timezone
    from zoneinfo import ZoneInfo
    from db.models import PushDelivery
    from integrations import mobile_push
    w = cast
    _device(w, 'Ali')
    publish_at = utcnow() - timedelta(seconds=5)
    with SessionLocal.begin() as db:                                         # Ali is in quiet hours right now (local time)
        user = db.get(User, w['students']['Ali'][0])
        local = datetime.now(timezone.utc).astimezone(ZoneInfo(user.push_timezone))
        minute = local.hour * 60 + local.minute
        user.push_quiet_enabled, user.push_quiet_start, user.push_quiet_end = True, (minute - 30) % 1440, (minute + 30) % 1440
    with SessionLocal.begin() as db:
        notice = Announcement(title='Q', content='Q', faculty='Course', department='Academic', priority='Medium', publisher='CNS Cy',
                              target_scope='course', target_role='students', target_audience=announcements.STAFF_COURSE_NOTICE,
                              target_course_code=db.get(Course, w['courses'][0]).course_code, target_group='G2',
                              creator_user_id=w['staff']['Cy'][0], publish_start=publish_at)
        db.add(notice)
        db.flush()
        notice_id = notice.id
    attendance_features.deliver_due_course_notices()
    assert notified(notice_id) == students(w, 'Ali')
    sent = []
    sender = lambda *args: sent.append(args) or 'retry'                      # noqa: E731
    with SessionLocal() as db:
        (delivery_id,) = [p.id for p in db.query(PushDelivery).join(UserNotification, UserNotification.id == PushDelivery.notification_id)
                          .filter(UserNotification.dedupe_key == f'announcement:{notice_id}')]
    def step():
        with SessionLocal() as db:   # the worker picks the earliest due row; make ours the only due one for this check
            db.query(PushDelivery).filter(PushDelivery.id != delivery_id, PushDelivery.status == 'pending').update(
                {'next_attempt_at': utcnow() + timedelta(days=30)})
            db.commit()
        mobile_push.deliver_one(sender=sender)
        with SessionLocal() as db:
            return db.get(PushDelivery, delivery_id)
    row = step()
    assert sent == [] and row.status == 'pending' and row.next_attempt_at > utcnow()   # postponed to the end of quiet hours
    with SessionLocal.begin() as db:
        db.get(User, w['students']['Ali'][0]).push_quiet_enabled = False
        db.get(PushDelivery, delivery_id).next_attempt_at = utcnow() - timedelta(seconds=1)
    row = step()
    assert len(sent) == 1 and row.status == 'pending' and row.attempts == 1 and row.next_attempt_at > utcnow()   # retry back-off

def test_fia02_case_variant_course_codes_cannot_be_created_so_the_notice_audience_stays_isolated(cast, api):
    """FIA-02 (CN-6): notices match course codes case-insensitively, so a second course "se301" next to "SE301" would put
    an unrelated course's students in SE301's audience (reproduced via a direct admin API call). Every supported course
    mutation path must store one canonical code (trimmed, upper case) and refuse a canonical duplicate, including against
    legacy rows written before the fix; editing a course without changing its identity still works."""
    from routers import admin_academic
    api.app.include_router(admin_academic.router)
    w, admin = cast, bearer(cast['admin'])
    with SessionLocal() as db:
        code, other = (db.get(Course, w['courses'][i]).course_code for i in (0, 1))
    body = lambda course_code, name='FIA-02 course': {'course_name': name, 'course_code': course_code, 'programme_id': w['programme']}
    for variant in (code.lower(), code.capitalize(), f'  {code}  ', f'	{code.lower()} '):
        reply = api.post('/admin/courses', json=body(variant), headers=admin)
        assert reply.status_code == 400 and reply.json()['detail'] == 'Course code already exists', (variant, reply.text)
    reply = api.put(f"/admin/courses/{w['courses'][1]}", json=body(code.lower(), 'FBR course 1'), headers=admin)
    assert reply.status_code == 400, reply.text
    assert api.post('/admin/courses', json=body('   '), headers=admin).status_code == 422
    # Same identity, different spelling: allowed, and the stored code stays canonical.
    reply = api.put(f"/admin/courses/{w['courses'][0]}", json=body(f' {code.lower()} ', 'FBR course 0 renamed'), headers=admin)
    assert reply.status_code == 200 and reply.json()['course_code'] == code, reply.text
    fresh = 'fia' + uuid4().hex[:6]
    reply = api.post('/admin/courses', json=body(f' {fresh} '), headers=admin)
    assert reply.status_code == 201 and reply.json()['course_code'] == fresh.upper(), reply.text
    # A legacy lower-case row (written before the fix, never renamed by it) still blocks its upper-case twin.
    legacy = 'lg' + uuid4().hex[:6]
    with SessionLocal.begin() as db:
        db.add(Course(course_code=legacy, course_name='Legacy', programme_id=w['programme']))
    assert api.post('/admin/courses', json=body(legacy.upper()), headers=admin).status_code == 400
    with SessionLocal() as db:
        assert db.query(Course).filter(Course.course_code == legacy).count() == 1
        assert {db.get(Course, w['courses'][i]).course_code for i in (0, 1)} == {code, other}
    # The reproduced leak: a student of another course only, outside course 0's audience, never sees its notice.
    with SessionLocal.begin() as db:
        account = User(email=f'cns-dan-{uuid4().hex[:7]}@test.invalid', password_hash='unused', role='student', status='Active')
        db.add(account)
        db.flush()
        dan = Student(user_id=account.id, name='CNS Dan', student_code=_unused_code(db, Student.student_code, 'ST', 7))
        db.add(dan)
        db.flush()
        w['students']['Dan'] = (account.id, dan.id)
        db.add(Enrolment(course_id=w['courses'][1], student_id=dan.id, class_group='G2'))
    notice = created(publish(api, w, 'Lee', 'All'))
    assert sees(api, w, 'Bea', notice) and not sees(api, w, 'Dan', notice)
    assert w['students']['Dan'][0] not in notified(notice)

