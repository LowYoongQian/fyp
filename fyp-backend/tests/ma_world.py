"""Multi-Assignment QA (2026-12-02): synthetic teaching world shared by the API suite and the browser seed.

Synthetic identities only (@test.invalid); runs only on a fresh qa_migration_* database on the local 56422 QA stack.

Course ST "Software Testing" (G1-G4)            Course SM "Software Maintenance" (G1-G4)     Course XC (G1)
  Lecture All   Yong                              Lecture All   Eve                            Lecture All  Eve
  Tutorial G1   Bee     Practical G1  Yong        Tutorial G1   Fay     Practical G1  Gus
  Tutorial G2   Bee     Practical G2  Cee         Tutorial G2   Yong    Practical G2  Cee
  Tutorial G3   Yong    Practical G3  Cee         Tutorial G3   Hal     Practical G3  Cee
  Tutorial G4   Dee     Practical G4  Dee         Tutorial G4   Hal     Practical G4  Yong
Owen owns ST/SM/XC (no meeting).  Kai: SM course assignment (Tutor) but no meeting.  Nia: staff with nothing.
Students  ST: A1 A2 G1, B1 B2 G2, C1 C2 G3, D1 D2 G4.   SM: A1 G2, B1 G4, C1 G1, D1 G3, M1 G1, M2 G2, M3 G3, M4 G4.
          XC: A2 G1, M2 G1.
"""
import os
import re
from datetime import datetime, time, timedelta
from urllib.parse import urlsplit
from uuid import uuid4

_url = urlsplit(os.environ.get('DATABASE_URL', ''))
_standalone = _url.port == 55432 and _url.path == '/fyp_qa'
if _url.hostname != '127.0.0.1' or not (
    _standalone or (_url.port == 56422 and re.fullmatch(r'/qa_migration_[0-9a-f]{12}', _url.path))
):
    raise RuntimeError('Multi-Assignment QA requires a fresh synthetic database on loopback')
os.environ['PYTHON_DOTENV_DISABLED'] = '1'
for _key in ('OPENROUTER_API_KEY', 'RESEND_API_KEY', 'FCM_CREDENTIALS_JSON'):
    os.environ[_key] = ''

from sqlalchemy import text  # noqa: E402

from db.database import SessionLocal  # noqa: E402
from db.models import (AcademicSemester, AttendanceRecord, ClassMeeting, ClassSession, Course, CourseStaffAssignment,  # noqa: E402
                       Enrolment, Lecturer, Programme, RiskScore, Student, TeachingRuleVersion, User)
from utils.timeutil import campus_now, local_offset  # noqa: E402

DAYS = ['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday']
STAFF = {'Yong': 'Lecturer', 'Bee': 'Tutor', 'Cee': 'Practical', 'Dee': 'Tutor', 'Eve': 'Lecturer', 'Fay': 'Tutor',
         'Gus': 'Practical', 'Hal': 'Lecturer', 'Owen': 'Lecturer', 'Kai': 'Tutor', 'Nia': 'Tutor'}
ROLE = {'L': 'Lecture', 'T': 'Tutor', 'P': 'Practical'}
# (course, key, who, start, end)  key = role letter + group ("L" = Lecture All)
MEETINGS = [
    ('ST', 'L', 'Yong', '08:00', '10:00'), ('ST', 'T1', 'Bee', '10:00', '11:00'), ('ST', 'T2', 'Bee', '11:00', '12:00'),
    ('ST', 'T3', 'Yong', '12:00', '13:00'), ('ST', 'T4', 'Dee', '13:00', '14:00'), ('ST', 'P1', 'Yong', '14:00', '16:00'),
    ('ST', 'P2', 'Cee', '16:00', '18:00'), ('ST', 'P3', 'Cee', '18:00', '20:00'), ('ST', 'P4', 'Dee', '14:00', '16:00'),
    ('SM', 'L', 'Eve', '09:00', '11:00'), ('SM', 'T1', 'Fay', '11:00', '12:00'), ('SM', 'T2', 'Yong', '13:00', '14:00'),
    ('SM', 'T3', 'Hal', '15:00', '16:00'), ('SM', 'T4', 'Hal', '16:00', '17:00'), ('SM', 'P1', 'Gus', '17:00', '19:00'),
    ('SM', 'P2', 'Cee', '08:00', '10:00'), ('SM', 'P3', 'Cee', '10:00', '12:00'), ('SM', 'P4', 'Yong', '19:00', '21:00'),
    ('XC', 'L', 'Eve', '08:00', '09:00'),
]
ENROL = {'ST': {'A1': 'G1', 'A2': 'G1', 'B1': 'G2', 'B2': 'G2', 'C1': 'G3', 'C2': 'G3', 'D1': 'G4', 'D2': 'G4'},
         'SM': {'A1': 'G2', 'B1': 'G4', 'C1': 'G1', 'D1': 'G3', 'M1': 'G1', 'M2': 'G2', 'M3': 'G3', 'M4': 'G4'},
         'XC': {'A2': 'G1', 'M2': 'G1'}}
NAMES = {'ST': 'Software Testing', 'SM': 'Software Maintenance', 'XC': 'Extra Course'}
STUDENTS = ['A1', 'A2', 'B1', 'B2', 'C1', 'C2', 'D1', 'D2', 'M1', 'M2', 'M3', 'M4']


def local_utc(day, hhmm):
    return datetime.combine(day, time.fromisoformat(hhmm)) - local_offset()


def group_of(key):
    return 'All' if key == 'L' else 'G' + key[1]


def build_world(password_hash='unused', email_domain='test.invalid', marker=None):
    """Create the cast, timetable, two completed weeks of classes and attendance; return ids. Deterministic pattern."""
    marker = marker or uuid4().hex[:6]
    today = campus_now().date()
    monday = today - timedelta(days=today.weekday())
    weekday = DAYS[today.weekday()]
    w = dict(marker=marker, today=today, staff={}, students={}, courses={}, meetings={}, sessions={}, admin=None)
    with SessionLocal.begin() as db:
        if _standalone:
            marker_value = db.scalar(text("SELECT shobj_description(oid, 'pg_database') FROM pg_database WHERE datname=current_database()"))
            assert marker_value == 'FYP R1-R4 DEVELOPER REGRESSION ONLY'
        programme = Programme(name=f'MAQA {marker}', code=f'MA{marker.upper()}')
        db.add(programme)
        db.flush()
        term = AcademicSemester(operational=True, programme_id=programme.id, name=f'MAQA term {marker}', start_date=monday - timedelta(days=7),
                                end_date=monday + timedelta(days=27))
        db.add(term)
        db.flush()
        w['term_start'] = term.start_date

        def account(role, name):
            user = User(email=f'ma-{name.lower()}-{marker}@{email_domain}', password_hash=password_hash, role=role, status='Active')
            db.add(user)
            db.flush()
            return user

        for name, designation in STAFF.items():
            user = account('lecturer', name)
            teacher = Lecturer(user_id=user.id, name=f'MA {name}', staff_id=f'T{uuid4().int % 1000000:06d}', role=designation)
            db.add(teacher)
            db.flush()
            w['staff'][name] = (user.id, teacher.id)
        w['admin'] = account('admin', 'Amy').id
        for name in STUDENTS:
            user = account('student', name)
            student = Student(user_id=user.id, name=f'MA Student {name}', student_code=f'ST{uuid4().int % 10000000:07d}',
                              programme_id=programme.id)
            db.add(student)
            db.flush()
            w['students'][name] = (user.id, student.id)
        for code in ('ST', 'SM', 'XC'):
            course = Course(course_code=f'{code}X{marker.upper()}', course_name=f'{NAMES[code]} {marker}', programme_id=programme.id,
                            lecturer_id=w['staff']['Owen'][1], semester_id=term.id)
            db.add(course)
            db.flush()
            w['courses'][code] = course.id
            w.setdefault('codes', {})[code] = course.course_code
        assignments = {(c, who, ROLE[k[0]]) for c, k, who, _, _ in MEETINGS} | {('SM', 'Kai', 'Tutor')}
        for course, who, role in sorted(assignments):
            db.add(CourseStaffAssignment(course_id=w['courses'][course], lecturer_id=w['staff'][who][1], role=role))
        for course, key, who, start, end in MEETINGS:
            meeting = ClassMeeting(course_id=w['courses'][course], meeting_key=f'ma-{marker}-{course}-{key}', day=weekday, start=start,
                                   end=end, room=f'R-{course}-{key}', lecturer_id=w['staff'][who][1], role=ROLE[key[0]],
                                   class_group=None if key == 'L' else group_of(key))
            db.add(meeting)
            db.flush()
            w['meetings'][(course, key)] = meeting.id
        for code, course_id in w['courses'].items():
            db.query(TeachingRuleVersion).filter_by(course_id=course_id).update({'effective_date': term.start_date})
            db.execute(text('UPDATE courses SET plan_recorded_from = :day WHERE id = :id'), {'day': term.start_date, 'id': course_id})
        for code, groups in ENROL.items():
            for name, group in groups.items():
                db.add(Enrolment(course_id=w['courses'][code], student_id=w['students'][name][1], class_group=group))
        db.flush()
        # Two finished teaching days: D1 = a week ago (same weekday), D2 = yesterday (or term start).
        d1, d2 = today - timedelta(days=7), max(term.start_date, today - timedelta(days=1))
        w['d1'], w['d2'] = d1, d2
        j = 0
        index = {name: i for i, name in enumerate(STUDENTS)}
        for day_tag, day in (('d1', d1), ('d2', d2)):
            for course, key, who, start, end in MEETINGS:
                s, e = local_utc(day, start), local_utc(day, end)
                row = ClassSession(course_id=w['courses'][course], meeting_id=w['meetings'][(course, key)], class_group=group_of(key),
                                   status='completed', is_open=False, scheduled_start=s, scheduled_end=e, opened_at=s, closed_at=e,
                                   room=f'R-{course}-{key}', semester=term.name)
                db.add(row)
                db.flush()
                w['sessions'][(course, key, day_tag)] = row.id
                for name, group in ENROL[course].items():
                    if key != 'L' and group != group_of(key):
                        continue
                    pattern = (index[name] + j) % 4
                    if pattern == 1:
                        continue                       # no record = absent
                    db.add(AttendanceRecord(session_id=row.id, student_id=w['students'][name][1],
                                            status='absent' if pattern == 0 else 'present', method='face+wifi', marked_at=e))
                j += 1
        # A cancelled ST lecture (must be excluded everywhere) and Bee's cancelled G1 tutorial with a held replacement.
        cancelled = ClassSession(course_id=w['courses']['ST'], meeting_id=w['meetings'][('ST', 'L')], class_group='All', status='cancelled',
                                 is_open=False, scheduled_start=local_utc(d2, '06:00'), scheduled_end=local_utc(d2, '08:00'),
                                 cancel_reason='Synthetic', semester=term.name)
        bee_cancel = ClassSession(course_id=w['courses']['ST'], meeting_id=w['meetings'][('ST', 'T1')], class_group='G1', status='cancelled',
                                  is_open=False, scheduled_start=local_utc(d1, '20:00'), scheduled_end=local_utc(d1, '21:00'),
                                  cancel_reason='Synthetic', semester=term.name)
        db.add_all([cancelled, bee_cancel])
        db.flush()
        rs, re_ = local_utc(d2, '20:00'), local_utc(d2, '21:00')
        replacement = ClassSession(course_id=w['courses']['ST'], class_group='G1', status='completed', is_open=False, scheduled_start=rs,
                                   scheduled_end=re_, opened_at=rs, closed_at=re_, room='R-REPL', semester=term.name,
                                   replacement_for_session_id=bee_cancel.id)
        db.add(replacement)
        db.flush()
        for name in ('A1', 'A2'):
            db.add(AttendanceRecord(session_id=replacement.id, student_id=w['students'][name][1], status='present', method='face+wifi',
                                    marked_at=re_))
        w['sessions'][('ST', 'L', 'cancelled')] = cancelled.id
        w['sessions'][('ST', 'T1', 'cancelled')] = bee_cancel.id
        w['sessions'][('ST', 'T1', 'replacement')] = replacement.id
        # Formal At-Risk rows for every enrolment (label alternates so lists are non-empty).
        for code, groups in ENROL.items():
            for name in groups:
                label = 'high' if index[name] % 2 == 0 else 'low'
                db.add(RiskScore(student_id=w['students'][name][1], course_id=w['courses'][code], risk_score=0.9 if label == 'high' else 0.1,
                                 risk_label=label, attendance_rate=50.0, assessment_source='ml_v2', risk_factors='synthetic'))
    return w
