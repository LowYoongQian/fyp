from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import and_, or_

from db.models import ClassMeeting, ClassSession, Enrolment, Lecturer, TeachingRuleVersion
from domain.timetable_access import teaching_course_ids
from utils.db_helpers import require_own_profile
from utils.timeutil import campus_now


def _active_meeting(db):
    today = campus_now().date()
    versions = db.query(TeachingRuleVersion.slot).filter(
        TeachingRuleVersion.meeting_id == ClassMeeting.id,
    ).correlate(ClassMeeting)
    current = versions.filter(TeachingRuleVersion.effective_date <= today).order_by(
        TeachingRuleVersion.effective_date.desc(),
    ).limit(1).scalar_subquery()
    return and_(or_(ClassMeeting.retire_on.is_(None), ClassMeeting.retire_on > today),
                or_(~versions.exists(), current.isnot(None)))


def risk_course_ids(db, lecturer_id):
    return [course_id for (course_id,) in db.query(ClassMeeting.course_id).filter(
        ClassMeeting.lecturer_id == lecturer_id,
        _active_meeting(db),
        ClassMeeting.course_id.in_(teaching_course_ids(db)),
    ).distinct()]


def teaching_group_filter(db, lecturer_id):
    return db.query(ClassMeeting.id).filter(
        ClassMeeting.lecturer_id == lecturer_id,
        ClassMeeting.course_id == Enrolment.course_id,
        _active_meeting(db),
        or_(ClassMeeting.role == "Lecture", ClassMeeting.class_group == Enrolment.class_group),
    ).correlate(Enrolment).exists()


def teaching_session_filter(db, lecturer_id):
    """Which class sessions a lecturer may see: every session of a course they Lecture, and in other courses only
    their own groups' sessions and the whole-course ("All") ones. Who attended an "All" session is still limited by
    teaching_group_filter."""
    return db.query(ClassMeeting.id).filter(
        ClassMeeting.lecturer_id == lecturer_id,
        ClassMeeting.course_id == ClassSession.course_id,
        _active_meeting(db),
        or_(ClassMeeting.role == "Lecture", ClassMeeting.class_group == ClassSession.class_group,
            ClassSession.class_group == "All"),
    ).correlate(ClassSession).exists()


def teaching_assignments(db, lecturer_id, course_ids):
    """(course_id, role, class_group) of the lecturer's active meetings in these courses."""
    if not course_ids:
        return []
    return db.query(ClassMeeting.course_id, ClassMeeting.role, ClassMeeting.class_group).filter(
        ClassMeeting.lecturer_id == lecturer_id, ClassMeeting.course_id.in_(list(course_ids)), _active_meeting(db)).all()


def teaches_group(db, lecturer_id, course_id, group):
    """The same rule as teaching_group_filter for one named group: a Lecture covers every group of the course."""
    return db.query(ClassMeeting.id).filter(
        ClassMeeting.lecturer_id == lecturer_id,
        ClassMeeting.course_id == course_id,
        _active_meeting(db),
        or_(ClassMeeting.role == "Lecture", ClassMeeting.class_group == group),
    ).first() is not None


def notice_audience(db, lecturer_id, course_id):
    """Who a staff member may send a course notice to in one current-semester course, from their active teaching
    assignments (never the staff designation): (every group?, the groups they teach). A Lecture covers every group."""
    if str(course_id) not in {str(value) for value in risk_course_ids(db, lecturer_id)}:
        return False, set()
    rows = teaching_assignments(db, lecturer_id, [course_id])
    return any(role == "Lecture" for _, role, _ in rows), {group for _, role, group in rows if role != "Lecture" and group}


def may_notify(db, lecturer_id, course_id, target_group):
    every, groups = notice_audience(db, lecturer_id, course_id)
    return every if (target_group or "all").lower() == "all" else every or target_group in groups


def class_lecturer_id(db, session):
    """The lecturer of the timetable meeting behind a class (a replacement inherits its original's); None if nobody is assigned."""
    from domain.session_sync import source_meeting_id
    meeting_id = source_meeting_id(db, session)
    meeting = db.get(ClassMeeting, meeting_id) if meeting_id else None
    return meeting.lecturer_id if meeting else None


def responsible_for_class(db, lecturer_id, session):
    """Who may act on one class (open, cancel, held, replacement, attendance edits, correction review): only the lecturer of
    its own meeting, in a current-semester course. Narrower than the read scope above: a Lecture does not cover a tutorial or
    practical. Staff are not replaced mid-semester, so the meeting's lecturer stands for every past class of it."""
    return (lecturer_id is not None and class_lecturer_id(db, session) == lecturer_id
            and session.course_id in teaching_course_ids(db, lecturer_id))


def scoped_enrolments(db, user):
    query = db.query(Enrolment)
    if user.role == "admin":
        return query
    lecturer = require_own_profile(db, Lecturer, user.id, "Lecturer")
    return query.filter(Enrolment.course_id.in_(teaching_course_ids(db)),
                        teaching_group_filter(db, lecturer.id))


def require_risk_access(db, user, course_id, student_id):
    try:
        UUID(course_id)
        UUID(student_id)
    except ValueError as error:
        raise HTTPException(422, "Invalid course or student identifier") from error
    if not scoped_enrolments(db, user).filter_by(course_id=course_id, student_id=student_id).first():
        raise HTTPException(403, "The student is outside your teaching scope")
