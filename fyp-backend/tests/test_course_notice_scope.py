"""Course Notice publishing follows teaching assignments (owner decision G-08, 2026-12-02).

Why these matter: a course notice is pushed to students' inboxes. Who may publish, and to whom, must come from the
person's actual teaching assignments in that course (a Lecture covers every group, a Tutorial/Practical its own group),
never from the staff designation; a direct API call must not widen the audience; each student is notified once; and
students outside the audience must not see the notice in their list or notifications.

Cast (on top of test_finalized_business_rules' world; synthetic qa_migration_* database only):
  Course 0 groups: Bea G1, Ali G2, Cai G3.  Course 1: Ali G2.
  Lee  "Lecturer":  Lecture (course 0 and 1) + Tutorial G3 + Practical G1 (course 0)       -> owner's Example A
  Bo   "Tutor":     Tutorial G3 + Practical G1 (course 0), no Lecture; Tutorial G2 (course 1) -> Example B, two courses
  Cy   "Practical": Tutorial G2 + Practical G2 (course 0)                                    -> Example C (same group)
  Tan  "Tutor":     Tutorial G1.   Wong "Practical": Practical G2.
  Owen "Lecturer":  owns both courses, no class meeting (no teaching assignment).
"""
import json
from datetime import timedelta
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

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


@pytest.fixture
def cast(world):
    w = world
    with SessionLocal.begin() as db:
        for name, designation in (('Bo', 'Tutor'), ('Cy', 'Practical')):
            account = User(email=f'cns-{name.lower()}-{uuid4().hex[:7]}@test.invalid', password_hash='unused', role='lecturer', status='Active')
            db.add(account)
            db.flush()
            teacher = Lecturer(user_id=account.id, name=f'CNS {name}', staff_id=f'T{uuid4().int % 1000000:06d}', role=designation)
            db.add(teacher)
            db.flush()
            w['staff'][name] = (account.id, teacher.id)
        for name, designation in (('Lee', 'Lecturer'), ('Tan', 'Tutor'), ('Wong', 'Practical'), ('Owen', 'Lecturer')):
            db.get(Lecturer, w['staff'][name][1]).role = designation
        account = User(email=f'cns-cai-{uuid4().hex[:7]}@test.invalid', password_hash='unused', role='student', status='Active')
        db.add(account)
        db.flush()
        cai = Student(user_id=account.id, name='CNS Cai', student_code=f'ST{uuid4().int % 10000000:07d}')
        db.add(cai)
        db.flush()
        w['students']['Cai'] = (account.id, cai.id)
        db.add(Enrolment(course_id=w['courses'][0], student_id=cai.id, class_group='G3'))
        for course, who, role, group in ((0, 'Lee', 'Tutor', 'G3'), (0, 'Lee', 'Practical', 'G1'),
                                         (0, 'Bo', 'Tutor', 'G3'), (0, 'Bo', 'Practical', 'G1'), (1, 'Bo', 'Tutor', 'G2'),
                                         (0, 'Cy', 'Tutor', 'G2'), (0, 'Cy', 'Practical', 'G2')):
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
    """Example A: Lecture + Tutorial G3 + Practical G1 -> may notify the whole course; each student exactly once."""
    w = cast
    assert options(api, w, 'Lee')[w['courses'][0]] == (True, ['G1', 'G2', 'G3'])
    notice = created(publish(api, w, 'Lee', 'all'))
    assert notified(notice) == students(w, 'Bea', 'Ali', 'Cai')
    assert all(sees(api, w, name, notice) for name in ('Bea', 'Ali', 'Cai'))
    group = created(publish(api, w, 'Lee', 'G2'))   # the Lecture also covers a single group
    assert notified(group) == students(w, 'Ali')


# 2 + 3 -------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize('who, group, inside, outside', [('Tan', 'G1', 'Bea', ('Ali', 'Cai')),     # Tutorial, one group
                                                         ('Wong', 'G2', 'Ali', ('Bea', 'Cai'))])   # Practical, one group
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
