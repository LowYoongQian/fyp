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
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from test_finalized_business_rules import bearer, world  # noqa: F401  (fixture)
from db.database import SessionLocal
from db.models import Announcement, ClassMeeting, Enrolment, Lecturer, Student, TeachingRuleVersion, User, UserNotification
from routers import attendance_features, lecturers, student_self

pytestmark = pytest.mark.filterwarnings('ignore::DeprecationWarning')


@pytest.fixture
def api():
    app = FastAPI()
    for module in (lecturers, student_self, attendance_features):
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
    assert api.get('/notifications', headers=bearer(w['students']['Ali'][0])).status_code == 200
    body = {'course_id': w['courses'][0], 'target_group': 'G2', 'title': 'Edited', 'content': 'Still synthetic.'}
    assert api.put(f'/lecturers/me/course-announcements/{notice}', data=body, headers=bearer(w['staff']['Cy'][0])).status_code == 200
    assert api.get('/notifications', headers=bearer(w['students']['Ali'][0])).status_code == 200
    with SessionLocal() as db:
        assert db.query(UserNotification).filter_by(user_id=w['students']['Ali'][0], dedupe_key=f'announcement:{notice}').count() == 1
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


def test_existing_notices_and_admin_permissions_are_unchanged(cast, api):
    """No retroactive change: a notice published under the earlier rule (designation "Lecturer" + assigned course) and an
    administrator's course notice still reach their audience; admins still cannot use the staff publishing endpoints."""
    w = cast
    with SessionLocal.begin() as db:
        code = db.execute(__import__('sqlalchemy').text('SELECT course_code FROM courses WHERE id = :id'),
                          {'id': w['courses'][0]}).scalar()
        old = Announcement(title='Earlier', content='Published before G-08.', faculty='Course', department='Academic',
                           publisher='FBR Owen', target_scope='course', target_role='students', target_course_code=code,
                           target_group='all', creator_user_id=w['staff']['Owen'][0])
        admins = Announcement(title='Admin', content='From the office.', faculty='Course', department='Academic',
                              publisher='ADMIN', target_scope='course', target_role='students', target_course_code=code,
                              target_group='G2', creator_user_id=w['admin'])
        db.add_all([old, admins])
        db.flush()
        old, admins = old.id, admins.id
    assert all(sees(api, w, name, old) for name in ('Bea', 'Ali', 'Cai'))
    assert sees(api, w, 'Ali', admins) and not sees(api, w, 'Bea', admins)
    assert api.get('/lecturers/me/course-announcement-options', headers=bearer(w['admin'])).status_code == 403
