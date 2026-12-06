import logging
from datetime import datetime, timedelta
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from db.database import get_db
from db.models import (
    AttendanceRecord,
    CampusNetwork,
    ClassMeeting,
    ClassSession,
    Course,
    Enrolment,
    FaceEmbedding,
    Lecturer,
    Student,
    User,
)
from domain.attendance import attendance_status, lock_attendance_class, preserve_approved_leave, require_editable_class, require_session_enrolment
from domain import timetable_access
from domain.semesters import campus_date, course_semester, require_semester_date, within_semester
from domain.checkin_challenge import consume_challenge, issue_challenge
from domain.audit import log_audit_event
from domain.risk_access import class_lecturer_id, require_risk_access, responsible_for_class, scoped_enrolments
from domain.attendance_audit import attendance_snapshot, audit_attendance_edit
from domain.class_lifecycle import (
    barred_list_readiness,
    class_can_open,
    mark_class_held,
    needs_admin_escalation,
)
from domain.medical_leave import apply_approved_medical_leave
from domain.scheduler import (
    active_slot,
    semester_running,
    schedule_versions,
    get_course_group_slots,
    lecture_meetings,
    session_checkin_state,
    session_end_utc,
    slot_bounds_local,
)
from domain.security_settings import get_settings, truthy
from domain.session_sync import source_meeting_id, sync_class_sessions
from integrations.face import (
    _FACE_MATCH_THRESHOLD,
    _cosine_distance,
    _embedding_to_floats,
    _extract_face_embedding,
)
from integrations.network_verify import get_client_ip, hosted_deployment, verify_network
from integrations.live_face import extract_live_embedding
from routers.attendance_features import add_notification
from schemas import (
    AttendanceResponse,
    AttendanceSubmit,
    ClassCancellation,
    ReplacementClassCreate,
    SessionAttendanceResponse,
    SessionCreate,
    SessionResponse,
    StudentAttendanceStatus,
)
from utils.db_helpers import get_or_404, my_course_ids, require_own_profile
from utils.security import require_lecturer, require_student
from utils.timeutil import campus_now, iso_utc, local_offset, utcnow

router = APIRouter(prefix="/sessions", tags=["Attendance"])


def require_course_access(db: Session, current_user: User, course_id: str, action: str) -> Course:
    """Return the course, or 403 unless the caller owns/is assigned to it.

    Admins pass through. Every lecturer-facing endpoint that touches one course
    routes through here so the rule is stated once — open, close, roster read
    and attendance override all enforce the SAME ownership check. Without it any
    authenticated lecturer could open, close, or edit any other lecturer's class.
    """
    course = get_or_404(db, Course, course_id, "Course")
    if current_user.role == "admin":
        return course
    lecturer = require_own_profile(db, Lecturer, current_user.id, "Lecturer")
    if course.id not in my_course_ids(db, lecturer.id):
        raise HTTPException(status_code=403, detail=f"Not authorized to {action} for this course")
    # Still assigned after the semester ends, but its classes and attendance are no longer open to staff.
    if course.id not in timetable_access.teaching_course_ids(db, lecturer.id):
        raise HTTPException(status_code=403, detail=timetable_access.NOT_CURRENT)
    return course


def require_class_responsibility(db: Session, current_user: User, lesson: ClassSession) -> None:
    """Class actions and attendance edits: admins, or the lecturer of this class's own timetable meeting."""
    if current_user.role == "admin":
        return
    lecturer = require_own_profile(db, Lecturer, current_user.id, "Lecturer")
    if not responsible_for_class(db, lecturer.id, lesson):
        raise HTTPException(status_code=403, detail="You can only manage classes you teach")


def openable_slots(db: Session, course_id: str, class_group: str, now: datetime,
                   meeting_id: str | None = None) -> list:
    """Every timetable slot of this course group (or one meeting) that may be opened at `now` (campus time): from one hour
    before its start until its end. [] when the group has no slot at all; 400 when it has slots but none is openable now."""
    slots = get_course_group_slots(db, course_id, class_group, now.date())
    if meeting_id:
        slots = [slot for slot in slots if str(slot.get("meeting_id")) == str(meeting_id)]
    if not slots:
        return []
    openable, slot_descriptions = [], []
    current_day = now.strftime("%A")
    for slot in slots:
        slot_descriptions.append(f"{slot['day']} {slot['start']}-{slot['end']} in {slot['room']}")
        if slot["day"].lower() != current_day.lower():
            continue
        try:
            start_dt, end_dt = slot_bounds_local(slot, now.date())
        except (ValueError, TypeError, KeyError) as exc:
            logging.getLogger(__name__).warning("Invalid timetable for course %s, group %s", course_id, class_group)
            raise HTTPException(400, "Class time configuration is invalid. Please contact an administrator.") from exc
        if slot.get("effective_from") and start_dt - local_offset() < slot["effective_from"]:
            continue
        if start_dt - timedelta(hours=1) <= now < end_dt:
            openable.append(slot)
    if not openable:
        raise HTTPException(
            status_code=400,
            detail=f"Cannot open session. Class is scheduled for {' or '.join(slot_descriptions)}. You can only open the session starting 1 hour before class."
        )
    return openable


def validate_session_opening(db: Session, course_id: str, class_group: str, now: datetime,
                             meeting_id: str | None = None):
    """The first openable slot, or None when the group has no slot (kept for its existing callers and tests)."""
    slots = openable_slots(db, course_id, class_group, now, meeting_id)
    return slots[0] if slots else None


def _resolve_timetable_slot(db: Session, current_user: User, body: SessionCreate, now_local: datetime) -> dict:
    """The one class a timetable open request means. With meeting_id it is that meeting. A legacy request (course + group
    only, from installed apps) is resolved among the caller's own openable classes (an admin's: everyone's): the only one,
    else the only one already running. Anything still ambiguous is refused (409) so a guess never opens the wrong class."""
    candidates = openable_slots(db, body.course_id, body.class_group, now_local, body.meeting_id)
    if not candidates:
        raise HTTPException(status_code=400, detail="No matching class is scheduled today")
    if current_user.role != "admin":
        lecturer = require_own_profile(db, Lecturer, current_user.id, "Lecturer")
        candidates = [slot for slot in candidates if str(slot.get("lecturer_id")) == str(lecturer.id)]
        if not candidates:
            raise HTTPException(status_code=403, detail="You can only manage classes you teach")
    if len(candidates) > 1:
        running = [slot for slot in candidates
                   if slot_bounds_local(slot, now_local.date())[0] <= now_local < slot_bounds_local(slot, now_local.date())[1]]
        if len(running) != 1:
            raise HTTPException(status_code=409, detail="More than one class matches this group now. Open the class from Today's classes.")
        candidates = running
    return candidates[0]


def _timetable_class_row(db: Session, slot: dict, local_date) -> ClassSession:
    """The dated class row for this slot, created as 'scheduled' if missing (race-safe: the (meeting, start) unique
    constraint keeps one row), returned locked."""
    start, end = _scheduled_bounds(slot, local_date)
    find = lambda: db.query(ClassSession).filter(  # noqa: E731
        ClassSession.meeting_id == slot["meeting_id"], ClassSession.scheduled_start == start,
    ).populate_existing().with_for_update().first()
    lesson = find()
    if lesson is None:
        try:
            with db.begin_nested():
                db.add(ClassSession(course_id=slot["course_id"], meeting_id=slot["meeting_id"],
                                    scheduled_start=start, scheduled_end=end, status="scheduled", is_open=False,
                                    class_group="All" if slot["role"] == "Lecture" else slot["class_group"],
                                    room=slot.get("room"), semester=_semester_for(db, slot["course_id"])))
        except IntegrityError:
            pass   # created by a concurrent request a moment earlier
        lesson = find()
    return lesson


_NOT_OPENABLE = {"cancelled": "This class was cancelled and cannot be opened", "open": "This class is already open",
                 "completed": "This class has already finished"}


def open_class(db: Session, current_user: User, lesson: ClassSession, now: datetime) -> ClassSession:
    """The one opening rule for every entry point (a Today row, a timetable request, a replacement): responsibility for this
    exact class, its semester, its status, and its own window (one hour before start until end). Each class opens on its
    own: another open class of the same group does not block it. `lesson` must be locked by the caller; `now` is UTC."""
    require_course_access(db, current_user, lesson.course_id, "open this class")
    require_class_responsibility(db, current_user, lesson)
    require_semester_date(db, lesson.course_id, campus_date(now))
    if lesson.scheduled_start:
        require_semester_date(db, lesson.course_id, campus_date(lesson.scheduled_start))
    if lesson.status not in ("scheduled", "needs_attention"):
        raise HTTPException(status_code=400, detail=_NOT_OPENABLE.get(lesson.status, f"A {lesson.status} class cannot be opened"))
    if not lesson.scheduled_start or not lesson.scheduled_end:
        raise HTTPException(status_code=400, detail="This class has no scheduled time")
    if not class_can_open(lesson, now):
        raise HTTPException(status_code=400, detail="Class can only be opened from one hour before start until it ends")
    lesson.opened_at = now
    lesson.opened_by_user_id = current_user.id
    lesson.status = "open"
    lesson.is_open = True
    db.commit()
    db.refresh(lesson)
    return lesson


def with_class_type(db: Session, lessons):
    """Give each class its type for SessionResponse.role: its own meeting's role (a replacement takes its original's),
    None when no meeting can be found (never guessed). One query for the meetings."""
    meeting_of = {lesson.id: lesson.meeting_id or source_meeting_id(db, lesson) for lesson in lessons}
    ids = {meeting_id for meeting_id in meeting_of.values() if meeting_id}
    roles = dict(db.query(ClassMeeting.id, ClassMeeting.role).filter(ClassMeeting.id.in_(ids)).all()) if ids else {}
    for lesson in lessons:
        lesson.role = roles.get(meeting_of[lesson.id])
    return lessons


def _scheduled_bounds(slot: dict, local_date) -> tuple[datetime, datetime]:
    offset = local_offset()
    start, end = slot_bounds_local(slot, local_date)
    return start - offset, end - offset


def _class_group(meeting: ClassMeeting) -> str:
    return "All" if meeting.role == "Lecture" else meeting.class_group


def _semester_for(db: Session, course_id: str) -> str | None:
    semester = course_semester(db, course_id)
    if semester:
        return semester.name
    row = db.query(Enrolment.semester).filter(Enrolment.course_id == course_id).first()
    return row[0] if row else None


def _notify_course_people(db: Session, lesson: ClassSession, kind: str, title: str, body: str) -> None:
    students = db.query(Student).join(Enrolment).filter(Enrolment.course_id == lesson.course_id)
    if lesson.class_group != "All":
        students = students.filter(Enrolment.class_group == lesson.class_group)
    user_ids = {student.user_id for student in students.all() if student.user_id}
    user_ids.update(user_id for (user_id,) in db.query(User.id).filter(User.role == "admin").all())
    lecturer_id = class_lecturer_id(db, lesson)
    lecturer = db.get(Lecturer, lecturer_id) if lecturer_id else None
    if lecturer and lecturer.user_id:   # the class's own lecturer only, not every course teacher
        user_ids.add(lecturer.user_id)
    for user_id in user_ids:
        add_notification(
            db, user_id, kind, title, body,
            f"{kind}:{lesson.id}:{user_id}",
            {"class_id": str(lesson.id), "course_id": str(lesson.course_id)},
        )


# Must not contain the phrases the installed app maps to "Already Checked In" or face errors
# (fyp_flutter/lib/services/student_errors.dart), so the student sees this text as-is.
MARKED_ABSENT = "Staff have already marked you absent for this class. Contact your lecturer to correct it."


def reject_existing_record(record) -> None:
    if record is None:
        return
    if record.status == "absent":
        raise HTTPException(status_code=400, detail=MARKED_ABSENT)
    raise HTTPException(status_code=400, detail="You have already registered attendance for this session")


def _audit_class_action(db: Session, user: User, action: str, lesson: ClassSession, details: str) -> None:
    log_audit_event(
        db, user_id=str(user.id), user_name=user.profile_name or user.email,
        user_role=user.role, category="staff" if user.role != "admin" else "admin",
        action=action, details=f"class={lesson.id}; course={lesson.course_id}; {details}",
    )


def validate_student_checkin(db: Session, course_id: str, class_group: str, now: datetime):
    slots = get_course_group_slots(db, course_id, class_group, now.date())
    if not slots:
        return
        
    valid = False
    is_early = False
    slot_descriptions = []
    current_day = now.strftime("%A")
    
    for slot in slots:
        day = slot["day"]
        start_s = slot["start"]
        end_s = slot["end"]
        room = slot["room"]
        slot_descriptions.append(f"{day} {start_s}-{end_s}")
        
        if day.lower() == current_day.lower():
            try:
                start_dt, end_dt = slot_bounds_local(slot, now.date())
                
                if start_dt <= now < end_dt:
                    valid = True
                    break
                elif now < start_dt:
                    if start_dt - timedelta(hours=1) <= now:
                        is_early = True
            except (ValueError, TypeError, KeyError) as exc:
                logging.getLogger(__name__).warning("Invalid timetable for course %s, group %s", course_id, class_group)
                raise HTTPException(403, "Class time configuration is invalid. Please contact an administrator.") from exc
                
    if not valid:
        if is_early:
            raise HTTPException(
                status_code=403,
                detail="Class has not started yet. Please wait until the scheduled time to check in."
            )
        else:
            slots_str = " or ".join(slot_descriptions)
            raise HTTPException(
                status_code=403,
                detail=f"Attendance check-in is outside of the scheduled class time ({slots_str})."
            )


# 1. Open Session (Lecturer/Admin only)
@router.post("/open", response_model=SessionResponse, status_code=201)
def open_session(body: SessionCreate, db: Session = Depends(get_db), current_user: User = Depends(require_lecturer)):
    # Verify the course exists AND that this lecturer teaches it
    course = require_course_access(db, current_user, body.course_id, "open a session")

    # Enforce session open window. Campus local time, not datetime.now(): the validator
    # compares against timetable strings ("14:00") that are campus local, and the host
    # clock is UTC on Railway — so this rejected every on-time open by 8 hours.
    now_local = campus_now()
    require_semester_date(db, course.id, now_local.date())
    # D-1: a current semester that never became operational has no classes to open; say why (the caller already passed
    # require_course_access, so the reason is not disclosed to anyone outside the course).
    if course.semester is not None and course.semester.operational is not True:
        raise HTTPException(status_code=400, detail=timetable_access.NOT_RUNNING)
    # Serialize opening against timetable edits and other opens for this course.
    db.query(ClassMeeting.id).filter(ClassMeeting.course_id == course.id).order_by(ClassMeeting.id).with_for_update().all()
    # Resolve the exact class, then open it under the same rule as a Today row. Opening one class never opens or blocks
    # another: each group's Lecture, Tutorial and Practical is its own class ("All" is the course-wide lecture).
    slot = _resolve_timetable_slot(db, current_user, body, now_local)
    lesson = _timetable_class_row(db, slot, now_local.date())
    return with_class_type(db, [open_class(db, current_user, lesson, now_local - local_offset())])[0]


@router.get("/today")
def get_todays_classes(db: Session = Depends(get_db), current_user: User = Depends(require_lecturer)):
    """Return today's owned timetable rows, materialized without opening attendance."""
    today = campus_now().date()
    day = today.strftime("%A")
    query = db.query(ClassMeeting)
    if current_user.role != "admin":
        lecturer = require_own_profile(db, Lecturer, current_user.id, "Lecturer")
        query = query.filter(ClassMeeting.lecturer_id == lecturer.id)
    meetings = query.order_by(ClassMeeting.id).with_for_update().all()
    versions = schedule_versions(db, meetings)
    slots = [(m, active_slot(m, versions, today)) for m in meetings]
    slots = [(m, slot) for m, slot in slots if slot and slot["day"] == day]
    meetings = [m for m, _ in slots]
    # The staff app refreshes this every 10 s with an 8 s limit: read courses and today's rows once, not per meeting.
    day_start, day_end = _scheduled_bounds({"start": "00:00", "end": "23:59"}, today)
    courses = {c.id: c for c in db.query(Course).filter(Course.id.in_({m.course_id for m in meetings}))} if meetings else {}
    todays_rows = {(str(row.meeting_id), row.scheduled_start): row for row in db.query(ClassSession).filter(
        ClassSession.meeting_id.in_([m.id for m in meetings]),
        ClassSession.scheduled_start >= day_start, ClassSession.scheduled_start <= day_end,
    )} if meetings else {}
    result = []
    for meeting, slot in slots:
        course = courses.get(meeting.course_id)
        if not semester_running(course) or not within_semester(course.semester, today):
            continue   # D-1: only classes of an operational semester (this list reads class_meetings directly, not calculate_schedule)
        start, end = _scheduled_bounds(slot, today)
        if slot.get("effective_from") and start < slot["effective_from"]:
            continue
        lesson = todays_rows.get((str(meeting.id), start))
        if not lesson:
            lesson = ClassSession(
                course_id=meeting.course_id, meeting_id=meeting.id,
                scheduled_start=start, scheduled_end=end, status="scheduled", is_open=False,
                class_group=_class_group(meeting), room=slot["room"],
                semester=_semester_for(db, meeting.course_id), opened_at=None,
            )
            db.add(lesson)
            db.flush()
        result.append({
            "id": lesson.id, "course_id": lesson.course_id,
            "course_code": course.course_code if course else "", "course_name": course.course_name if course else "",
            "class_group": lesson.class_group, "role": meeting.role, "room": lesson.room,
            "scheduled_start": iso_utc(lesson.scheduled_start), "scheduled_end": iso_utc(lesson.scheduled_end),
            "status": lesson.status, "cancel_reason": lesson.cancel_reason,
            "replacement_for_session_id": lesson.replacement_for_session_id,
        })

    replacements = db.query(ClassSession).filter(
        ClassSession.replacement_for_session_id.isnot(None),
        ClassSession.scheduled_start >= day_start,
        ClassSession.scheduled_start <= day_end,
    )
    if current_user.role != "admin":
        replacements = replacements.filter(ClassSession.course_id.in_(timetable_access.teaching_course_ids(db, lecturer.id)))
    existing_ids = {str(item["id"]) for item in result}
    replacements = [lesson for lesson in replacements.all() if str(lesson.id) not in existing_ids
                    and (current_user.role == "admin" or class_lecturer_id(db, lesson) == lecturer.id)]
    missing = {lesson.course_id for lesson in replacements} - set(courses)
    if missing:
        courses.update({c.id: c for c in db.query(Course).filter(Course.id.in_(missing))})
    for lesson in replacements:
        course = courses.get(lesson.course_id)
        result.append({
            "id": lesson.id, "course_id": lesson.course_id,
            "course_code": course.course_code if course else "", "course_name": course.course_name if course else "",
            "class_group": lesson.class_group, "role": "Replacement", "room": lesson.room,
            "scheduled_start": iso_utc(lesson.scheduled_start), "scheduled_end": iso_utc(lesson.scheduled_end),
            "status": lesson.status, "cancel_reason": lesson.cancel_reason,
            "replacement_for_session_id": lesson.replacement_for_session_id,
        })
    result.sort(key=lambda item: item["scheduled_start"] or "")
    db.commit()
    return result


@router.get("/needs-attention")
def get_classes_needing_attention(db: Session = Depends(get_db),
                                  current_user: User = Depends(require_lecturer)):
    """Return every unresolved class the lecturer can act on, not only today's."""
    query = db.query(ClassSession).filter(ClassSession.status == "needs_attention")
    lecturer = None
    if current_user.role != "admin":
        lecturer = require_own_profile(db, Lecturer, current_user.id, "Lecturer")
        query = query.filter(ClassSession.course_id.in_(timetable_access.teaching_course_ids(db, lecturer.id)))

    result = []
    now = utcnow()
    lessons = query.order_by(ClassSession.scheduled_start.desc()).all()
    # One query each for the courses and meetings behind every row (it used to be two or three per row, refreshed every 10 s).
    # shortcut: a replacement still walks back to the class it replaces row by row; they are few, batch them if that changes.
    meeting_of = {lesson.id: lesson.meeting_id or source_meeting_id(db, lesson) for lesson in lessons}
    meeting_ids = {meeting_id for meeting_id in meeting_of.values() if meeting_id}
    meetings = {m.id: m for m in db.query(ClassMeeting).filter(ClassMeeting.id.in_(meeting_ids))} if meeting_ids else {}
    if lecturer is not None:   # only classes this lecturer may act on (their own meetings)
        lessons = [lesson for lesson in lessons
                   if meetings.get(meeting_of[lesson.id]) and meetings[meeting_of[lesson.id]].lecturer_id == lecturer.id]
    course_ids = {lesson.course_id for lesson in lessons}
    courses = {c.id: c for c in db.query(Course).filter(Course.id.in_(course_ids))} if course_ids else {}
    for lesson in lessons:
        course = courses.get(lesson.course_id)
        meeting = meetings.get(meeting_of[lesson.id])
        result.append({
            "id": lesson.id, "course_id": lesson.course_id,
            "course_code": course.course_code if course else "",
            "course_name": course.course_name if course else "",
            "class_group": lesson.class_group,
            "role": meeting.role if meeting else "Replacement",
            "room": lesson.room,
            "scheduled_start": iso_utc(lesson.scheduled_start),
            "scheduled_end": iso_utc(lesson.scheduled_end),
            "status": lesson.status,
            "cancel_reason": lesson.cancel_reason,
            "replacement_for_session_id": lesson.replacement_for_session_id,
            "escalated": needs_admin_escalation(lesson, now),
        })
    return result


@router.post("/{id}/open", response_model=SessionResponse)
def open_scheduled_class(id: str, db: Session = Depends(get_db), current_user: User = Depends(require_lecturer)):
    lesson = _lock_class_session(db, id)
    return with_class_type(db, [open_class(db, current_user, lesson, utcnow())])[0]


@router.post("/{id}/held", response_model=SessionResponse)
def mark_missed_class_as_held(id: str, db: Session = Depends(get_db),
                              current_user: User = Depends(require_lecturer)):
    lesson = _lock_class_session(db, id)
    require_course_access(db, current_user, lesson.course_id, "resolve this class")
    require_class_responsibility(db, current_user, lesson)
    try:
        mark_class_held(lesson, current_user.id)
        apply_approved_medical_leave(db, lesson)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    db.commit()
    db.refresh(lesson)
    _audit_class_action(
        db, current_user, "Confirm class held", lesson,
        "Attendance was not opened; class confirmed after review",
    )
    return with_class_type(db, [lesson])[0]


@router.post("/{id}/cancel", response_model=SessionResponse)
def cancel_class(id: str, body: ClassCancellation, db: Session = Depends(get_db),
                 current_user: User = Depends(require_lecturer)):
    lesson = _lock_class_session(db, id)
    course = require_course_access(db, current_user, lesson.course_id, "cancel this class")
    require_class_responsibility(db, current_user, lesson)
    if lesson.status not in ("scheduled", "needs_attention"):
        raise HTTPException(status_code=400, detail=f"A {lesson.status} class cannot be cancelled")
    lesson.status = "cancelled"
    lesson.is_open = False
    lesson.cancel_reason = body.reason
    lesson.cancelled_at = utcnow()
    lesson.cancelled_by_user_id = current_user.id
    _notify_course_people(db, lesson, "class_cancelled", f"{course.course_code} class cancelled",
                          f"The class was cancelled. Reason: {body.reason}")
    db.commit()
    db.refresh(lesson)
    _audit_class_action(db, current_user, "Cancel class", lesson, f"reason={body.reason}")
    return with_class_type(db, [lesson])[0]


def _lock_class_session(db: Session, id: str):
    lesson = db.query(ClassSession).filter_by(id=id).populate_existing().with_for_update().first()
    if lesson is None:
        raise HTTPException(404, "Class not found")
    return lesson


@router.post("/{id}/replacement", response_model=SessionResponse, status_code=201)
def arrange_replacement_class(id: str, body: ReplacementClassCreate,
                              db: Session = Depends(get_db), current_user: User = Depends(require_lecturer)):
    cancelled = get_or_404(db, ClassSession, id, "Cancelled class")
    course = require_course_access(db, current_user, cancelled.course_id, "arrange a replacement class")
    require_class_responsibility(db, current_user, cancelled)
    require_semester_date(db, course.id, campus_now().date())
    require_semester_date(db, course.id, campus_date(body.scheduled_start))
    require_semester_date(db, course.id, campus_date(body.scheduled_end))
    if cancelled.status != "cancelled":
        raise HTTPException(status_code=400, detail="A replacement can only be arranged for a cancelled class")
    from domain.replacements import replacement_descendants, replacement_root, scheduled_minutes
    root = replacement_root(cancelled, lambda key: db.get(ClassSession, key))
    if root is None:
        raise HTTPException(409, "The original class could not be verified")
    # Every branch locks the same original row before inspecting its descendants.
    root = db.query(ClassSession).filter_by(id=root.id).populate_existing().with_for_update().one()
    original = scheduled_minutes(root)
    requested = (body.scheduled_end - body.scheduled_start).total_seconds()
    if original is None or requested != original * 60:
        raise HTTPException(400, "The replacement must match the original class duration")
    db.refresh(cancelled)
    if cancelled.status != "cancelled" or root.status != "cancelled":
        raise HTTPException(409, "The original and selected classes must be cancelled")
    descendants = replacement_descendants(db, root.id)
    if any(row.status != "cancelled" for row in descendants):
        raise HTTPException(status_code=400, detail="A replacement class has already been arranged")
    by_id = {row.id: row for row in [root, *descendants]}
    if any(scheduled_minutes(row) != original or replacement_root(row, by_id.get) is not root for row in descendants):
        raise HTTPException(409, "Existing replacement history requires review")
    replacement = ClassSession(
        course_id=cancelled.course_id, class_group=cancelled.class_group,
        scheduled_start=body.scheduled_start, scheduled_end=body.scheduled_end,
        status="scheduled", is_open=False, opened_at=None, room=body.room,
        semester=cancelled.semester, replacement_for_session_id=cancelled.id,
    )
    db.add(replacement)
    db.flush()
    # FCL-07: stored times are naive UTC; the message shows campus (Malaysia) time, with the end date when it crosses midnight.
    start, end = body.scheduled_start + local_offset(), body.scheduled_end + local_offset()
    until = f"{end:%H:%M}" if end.date() == start.date() else f"{end:%a %d %b %Y, %H:%M}"
    _notify_course_people(db, replacement, "replacement_class", f"{course.course_code} replacement class",
                          f"Replacement class arranged in {body.room} on {start:%a %d %b %Y, %H:%M} to {until} (Malaysia time).")
    db.commit()
    db.refresh(replacement)
    _audit_class_action(db, current_user, "Arrange replacement class", replacement,
                        f"replaces={cancelled.id}; room={body.room}")
    return with_class_type(db, [replacement])[0]


@router.get("/barred-list-readiness")
def get_barred_list_readiness(course_id: str | None = None, db: Session = Depends(get_db),
                              current_user: User = Depends(require_lecturer)):
    query = db.query(ClassSession).filter(ClassSession.status == "needs_attention")
    if course_id:
        require_course_access(db, current_user, course_id, "check barred-list readiness")
        query = query.filter(ClassSession.course_id == course_id)
    elif current_user.role != "admin":
        lecturer = require_own_profile(db, Lecturer, current_user.id, "Lecturer")
        query = query.filter(ClassSession.course_id.in_(timetable_access.teaching_course_ids(db, lecturer.id)))
    return barred_list_readiness(query.all())

# A GET /sessions/open used to sit here answering "which of my classes can I check into
# right now?" — the same question /students/me/active-sessions answers, in a different
# response shape. Both clients call that one; this had no callers. One endpoint per
# question, so the two shapes cannot drift apart.

# 4. Student Check-in (Student only — face liveness + network location verification)
def require_open_checkin(db: Session, id: str):
    session = get_or_404(db, ClassSession, id, "Session")
    require_semester_date(db, session.course_id, campus_now().date())
        
    if session.is_open:
        now_utc = utcnow()
        slots = get_course_group_slots(db, session.course_id, session.class_group)
        try:
            checkin_state = session_checkin_state(session, slots, now_utc)
        except (ValueError, TypeError, KeyError, AttributeError) as exc:
            logging.getLogger(__name__).warning("Invalid check-in time for session %s", id)
            raise HTTPException(403, "Class time configuration is invalid. Please contact an administrator.") from exc

        if checkin_state == "ended":
            scheduled_end = session_end_utc(session, slots)
            session.is_open = False
            session.closed_at = scheduled_end
            session.status = "completed"
            db.commit()
        elif checkin_state == "before":
            raise HTTPException(
                status_code=403,
                detail="Class has not started yet. Please wait until the scheduled time to check in.",
            )
            
    if not session.is_open:
        raise HTTPException(status_code=400, detail="Attendance check-in has closed for this session")
    return session


@router.post("/{id}/checkin-challenge")
def create_checkin_challenge(id: str, db: Session = Depends(get_db), current_user: User = Depends(require_student)):
    if current_user.status.lower() != "active":
        raise HTTPException(403, "This student account is not active")
    session = require_open_checkin(db, id)
    student = require_own_profile(db, Student, current_user.id, "Student")
    require_session_enrolment(db, session, student.id, status_code=403)
    reject_existing_record(db.query(AttendanceRecord).filter(AttendanceRecord.student_id == student.id, AttendanceRecord.session_id == id).first())
    if session.scheduled_start is None or session.scheduled_end is None:
        validate_student_checkin(db, session.course_id, session.class_group, campus_now())
    return issue_challenge(db, student.id, id)


@router.post("/{id}/attend", response_model=AttendanceResponse)
def student_check_in(id: str, body: AttendanceSubmit, request: Request, db: Session = Depends(get_db), current_user: User = Depends(require_student)):
    if current_user.status.lower() != "active":
        raise HTTPException(403, "This student account is not active")
    session = require_open_checkin(db, id)

    # Get student profile
    student = require_own_profile(db, Student, current_user.id, "Student")

    # Enrolled on this course, and in this session's group unless it is for everyone.
    enrolment = require_session_enrolment(db, session, student.id, status_code=403)

    # Check if student already checked in for this session
    existing_record = db.query(AttendanceRecord).filter(
        AttendanceRecord.student_id == student.id,
        AttendanceRecord.session_id == id
    ).first()
    reject_existing_record(existing_record)

    cfg = get_settings(db)
    # Legacy rows have no stored bounds, so retain their weekly timetable validator.
    if session.scheduled_start is None or session.scheduled_end is None:
        validate_student_checkin(db, session.course_id, session.class_group, campus_now())

    # 1. Liveness & Face Verification
    if not body.liveness_passed:
        raise HTTPException(status_code=400, detail="Face liveness check failed. Please perform the gesture challenge correctly.")
    # Require an actual captured image (no mock/placeholder accepted).
    if not (body.image_base64 or "").strip():
        raise HTTPException(status_code=400, detail="A captured face image is required to check in.")

    # 1b. Identity verification via face embedding cosine distance.
    # ArcFace identity matching is MANDATORY — it is the core anti-proxy mechanism
    # (report §2.2.2). If deepface is unavailable, _extract_face_embedding raises 503;
    # there is no mock/dev fallback that would let an unverified check-in through.
    stored_emb = db.query(FaceEmbedding).filter(
        FaceEmbedding.student_id == student.id,
        FaceEmbedding.is_active == True,
    ).first()
    if not stored_emb:
        raise HTTPException(
            status_code=400,
            detail="No registered face found. Please register your face before checking in."
        )
    registered_face_updated_at = stored_emb.updated_at
    challenge_ms = consume_challenge(db, body.challenge_token, student.id, id)
    try:
        live_bytes  = extract_live_embedding(body.image_base64)
        live_vec    = _embedding_to_floats(live_bytes)
        stored_vec  = _embedding_to_floats(stored_emb.embedding)
        distance    = _cosine_distance(live_vec, stored_vec)
        confidence_score = round(1.0 - distance, 4)
        if distance > _FACE_MATCH_THRESHOLD:
            # FR-04: the numbers stay in the server log. Keep "identity could not be verified": the installed app maps it.
            logging.getLogger(__name__).info("Check-in face mismatch: session %s, student %s, distance %.3f > threshold %s",
                                             id, student.id, distance, _FACE_MATCH_THRESHOLD)
            raise HTTPException(
                status_code=403,
                detail="Face identity could not be verified. Ensure good lighting and look directly at the camera."
            )
    except HTTPException:
        raise
    except Exception as exc:
        # FR-10: no exception text to the client. "unavailable" makes the installed app show this sentence as written.
        logging.getLogger(__name__).error("Check-in face matching failed: session %s, student %s (%s)",
                                          id, student.id, type(exc).__name__, exc_info=True)
        raise HTTPException(status_code=500,
                            detail="Face verification is unavailable because of a server error. Please try again later.") from exc

    # Behavioral biometrics: flag abnormally fast completions as suspicious.
    # Legitimate users need at least ~800 ms per challenge (2 challenges → ~1600 ms minimum).
    # Values below 800 ms indicate automation, replay, or a spoofed gesture event.
    # Issued/claimed timestamps are server-owned; supplied client durations cannot hide fast attempts.
    liveness_suspicious = challenge_ms < 800

    # 2. Network-based location verification
    source_ip = get_client_ip(request, trust_proxy_header=truthy(cfg["trust_proxy_header"]))

    # Demo mode: override the observed IP with a simulated campus IP so the
    # full flow can be exercised on localhost. Documented as demo-only.
    if truthy(cfg["demo_simulate_network"]) and cfg["demo_simulated_ip"]:
        source_ip = cfg["demo_simulated_ip"].strip()

    network_verified = False
    verify_detail = "network check disabled"

    if truthy(cfg["network_check_enabled"]):
        active_networks = db.query(CampusNetwork).filter(CampusNetwork.is_active == True).all()
        network_verified, verify_detail = verify_network(
            source_ip=source_ip,
            reported_gateway_ip=body.gateway_ip,
            reported_local_ip=body.local_ip,
            reported_ssid=body.wifi_ssid,
            reported_bssid=body.bssid,
            networks=active_networks,
            public_only=hosted_deployment(),
        )

        # Fail-closed: reject the check-in if the network can't be verified
        if not network_verified and truthy(cfg["fail_closed"]):
            # The address the server saw is the student's own; showing it lets them and the admin see which network to whitelist.
            raise HTTPException(status_code=403, detail=f"{verify_detail} (IP seen by the server: {source_ip or 'unknown'})")
    else:
        network_verified = True  # check disabled -> don't block

    # Recheck the authoritative window after inference/network work, which can take seconds.
    if lock_attendance_class(db, id) is None:
        raise HTTPException(404, "Session not found")
    # Serialise with face registration/reset: a scan validated before a reset
    # must not create attendance after that reset commits.
    db.query(Student).filter(Student.id == student.id).with_for_update().first()
    require_open_checkin(db, id)
    reject_existing_record(db.query(AttendanceRecord).filter_by(student_id=student.id, session_id=id).populate_existing().first())
    db.refresh(stored_emb)
    if (not stored_emb.is_active or stored_emb.updated_at != registered_face_updated_at
            or _cosine_distance(live_vec, _embedding_to_floats(stored_emb.embedding)) > _FACE_MATCH_THRESHOLD):
        raise HTTPException(409, "Your registered face changed during this scan. Please scan again.")
    # Both liveness and elapsed challenge time now come from the server.
    record = AttendanceRecord(
        student_id=student.id,
        session_id=id,
        status="present",
        confidence_score=confidence_score,
        liveness_passed=True,
        marked_at=utcnow(),
        source_ip=source_ip,
        local_ip=body.local_ip,
        gateway_ip=body.gateway_ip,
        reported_ssid=body.wifi_ssid,
        reported_bssid=body.bssid,
        reported_gateway_ip=body.gateway_ip,
        network_verified=network_verified,
        verify_detail=verify_detail,
        liveness_challenge_ms=challenge_ms,
        liveness_suspicious=liveness_suspicious,
        device_id=body.device_id,
    )
    db.add(record)
    try:
        db.commit()
    except IntegrityError:
        # Concurrent double-submit (e.g. a double-tap or retry) raced past the
        # "already checked in" guard above. The DB unique constraint on
        # (student_id, session_id) is the authoritative backstop — one record
        # per student per session. Roll back and report it as an idempotent 400.
        db.rollback()
        raise HTTPException(status_code=400, detail="You have already registered attendance for this session")
    db.refresh(record)
    return record

# 5. Live Lecturer Attendance List (Lecturer/Admin only)
@router.get("/{id}/attendance", response_model=SessionAttendanceResponse)
def get_session_attendance(id: str, db: Session = Depends(get_db), current_user: User = Depends(require_lecturer)):
    session = get_or_404(db, ClassSession, id, "Session")

    # A lecturer may only view the roster for a course they own or are assigned
    # to; admins may view any. Otherwise any lecturer could read another class's
    # attendance.
    course = require_course_access(db, current_user, session.course_id, "view attendance")

    # Fetch all students enrolled in this course group
    visible = scoped_enrolments(db, current_user).filter(Enrolment.course_id == session.course_id)
    if session.class_group != "All":
        visible = visible.filter(Enrolment.class_group == session.class_group)
    enrolled_students = db.query(Student).filter(Student.id.in_(visible.with_entities(Enrolment.student_id))).all()

    # Fetch attendance records for this session
    records = db.query(AttendanceRecord).filter(AttendanceRecord.session_id == id).all()
    record_map = {r.student_id: r for r in records}

    # Build student attendance status list
    attendance_list = []
    for s in enrolled_students:
        rec = record_map.get(s.id)
        if rec:
            status = StudentAttendanceStatus(
                student_id=s.id,
                student_name=s.name,
                student_code=s.student_code,
                status=attendance_status(rec.status),
                marked_at=rec.marked_at,
                confidence_score=rec.confidence_score,
                network_verified=rec.network_verified,
                source_ip=rec.source_ip,
                verify_detail=rec.verify_detail
            )
        else:
            status = StudentAttendanceStatus(
                student_id=s.id,
                student_name=s.name,
                student_code=s.student_code,
                status="absent",
                marked_at=None,
                confidence_score=None
            )
        attendance_list.append(status)

    return SessionAttendanceResponse(
        session_id=session.id,
        course_name=course.course_name,
        course_code=course.course_code,
        class_group=session.class_group,
        is_open=session.is_open,
        attendance_list=attendance_list
    )


# 6. List active sessions created by/for the lecturer (Lecturer/Admin only)
@router.get("/active", response_model=List[SessionResponse])
def get_active_lecturer_sessions(db: Session = Depends(get_db), current_user: User = Depends(require_lecturer)):
    sync_class_sessions()
    lecturer = db.query(Lecturer).filter(Lecturer.user_id == current_user.id).first()
    if not lecturer:
        if current_user.role != "admin":
            raise HTTPException(status_code=404, detail="Lecturer profile not found")
        sessions = db.query(ClassSession).filter(ClassSession.is_open == True).all()
    else:
        sessions = db.query(ClassSession).filter(
            ClassSession.course_id.in_(timetable_access.teaching_course_ids(db, lecturer.id)),
            ClassSession.is_open == True
        ).all()
        # Staff: an operational class list of only the classes this person is responsible for (CM-6, D-03), as in the
        # class history; admins keep their earlier list. Reading a roster keeps the read scope (GET /sessions/{id}/attendance).
        if current_user.role != "admin":
            sessions = [lesson for lesson in sessions if responsible_for_class(db, lecturer.id, lesson)]

    now_utc = utcnow()

    # Read-only: decide in-memory which sessions are still within their window.
    # A session past its end is simply excluded from the response; persisting the
    # closed state is left to sync_class_sessions (and the check-in guard), so
    # this GET stays idempotent.
    return with_class_type(db, [
        s for s in sessions
        if now_utc <= session_end_utc(s, get_course_group_slots(db, s.course_id, s.class_group))
    ])


# 7. List courses taught by the lecturer (Lecturer/Admin only)
# Lets the mobile staff dashboard load its course list via API instead of a
# direct DB query. Admins get every course.
@router.get("/my-courses", response_model=List[dict])
def get_my_taught_courses(db: Session = Depends(get_db), current_user: User = Depends(require_lecturer)):
    if current_user.role == "admin":
        courses = db.query(Course).all()
    else:
        # Owned OR assigned — the same rule every other lecturer screen uses. This one
        # checked ownership only, so a tutor saw an empty list here and their classes
        # everywhere else. Only current-semester courses: this list feeds attendance work.
        lecturer = require_own_profile(db, Lecturer, current_user.id, "Lecturer")
        courses = db.query(Course).filter(
            Course.id.in_(timetable_access.teaching_course_ids(db, lecturer.id))
        ).all()

    # Lecture times come from class_meetings (source of truth), not Course.schedule_*.
    lecture_by_course = lecture_meetings(db, [c.id for c in courses])
    result = []
    for c in courses:
        m = lecture_by_course.get(c.id)
        result.append({
            "id": c.id,
            "course_name": c.course_name,
            "course_code": c.course_code,
            **timetable_access.lecture_slot(c, m),
        })
    return result


class LecturerAttendanceUpdate(BaseModel):
    status: str


# 8. List all sessions for a specific course (Lecturer/Admin only)
@router.get("/course/{course_id}/sessions", response_model=List[SessionResponse])
def get_course_sessions(course_id: str, db: Session = Depends(get_db), current_user: User = Depends(require_lecturer)):
    require_course_access(db, current_user, course_id, "view sessions")

    # Fetch all sessions for this course, ordered by opened_at desc
    sessions = db.query(ClassSession).filter(
        ClassSession.course_id == course_id,
        ClassSession.status.in_(["open", "completed"]),
    ).order_by(ClassSession.scheduled_start.desc().nullslast()).all()
    # Staff see only the classes they are responsible for (own meeting; a replacement inherits its original's), on the
    # web Attendance page and in the app's class history alike. Admins keep every class.
    if current_user.role != "admin":
        lecturer = require_own_profile(db, Lecturer, current_user.id, "Lecturer")
        sessions = [lesson for lesson in sessions if responsible_for_class(db, lecturer.id, lesson)]
    return with_class_type(db, sessions)


# 9. Override/Update student attendance record (Lecturer/Admin only)
@router.put("/attendance/{session_id}/{student_id}")
def update_lecturer_attendance(
    session_id: str,
    student_id: str,
    body: LecturerAttendanceUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_lecturer)
):
    session = lock_attendance_class(db, session_id)
    if session is None:
        raise HTTPException(404, "Session not found")
    require_course_access(db, current_user, session.course_id, "edit attendance")
    require_class_responsibility(db, current_user, session)
    require_editable_class(session)

    if body.status not in ["present", "absent"]:
        raise HTTPException(status_code=400, detail="Invalid status. Must be 'present' or 'absent'")

    require_session_enrolment(db, session, student_id)
    if current_user.role == "lecturer":
        require_risk_access(db, current_user, session.course_id, student_id)

    student = db.query(Student).filter(Student.id == student_id).with_for_update().one()

    record = db.query(AttendanceRecord).filter(
        AttendanceRecord.session_id == session_id,
        AttendanceRecord.student_id == student_id
    ).populate_existing().first()
    
    before = attendance_snapshot(record)
    preserve_approved_leave(record)
    if record:
        record.status = body.status
        record.marked_at = utcnow()
        record.method = f"staff_override:{current_user.id}"
        if body.status == "present":
            record.confidence_score = 1.0
            record.source_ip = "Staff Override"
        else:
            record.confidence_score = None
            record.source_ip = None
    else:
        record = AttendanceRecord(
            session_id=session_id,
            student_id=student_id,
            status=body.status,
            confidence_score=1.0 if body.status == "present" else None,
            network_verified=True if body.status == "present" else False,
            liveness_passed=True if body.status == "present" else False,
            marked_at=utcnow(),
            method=f"staff_override:{current_user.id}",
            source_ip="Staff Override" if body.status == "present" else None
        )
        db.add(record)
        
    audit_attendance_edit(db, current_user, session, student, before, record)
    db.commit()
    return {"status": "success", "message": "Attendance record updated successfully"}


# ASSUMPTION: Server and student client devices share the same local network subnet without NAT in between,
# unless reverse proxy headers (X-Forwarded-For) are explicitly trusted via the Security Settings policy.

@router.post("/verify-network")
def verify_attendance_network(
    request: Request,
    body: Optional[dict] = None,
    db: Session = Depends(get_db)
):
    """
    Standalone API endpoint to verify real incoming request IP network location
    against active whitelisted campus subnets stored in database.
    """
    cfg = get_settings(db)
    source_ip = get_client_ip(request, trust_proxy_header=truthy(cfg["trust_proxy_header"]))

    if truthy(cfg["demo_simulate_network"]) and cfg["demo_simulated_ip"]:
        source_ip = cfg["demo_simulated_ip"].strip()

    active_networks = db.query(CampusNetwork).filter(CampusNetwork.is_active == True).all()

    reported_ssid = (body or {}).get("wifi_ssid")
    reported_bssid = (body or {}).get("bssid")
    reported_gateway = (body or {}).get("gateway_ip")
    reported_local = (body or {}).get("local_ip")

    network_verified, verify_detail = verify_network(
        source_ip=source_ip,
        reported_gateway_ip=reported_gateway,
        reported_local_ip=reported_local,
        reported_ssid=reported_ssid,
        reported_bssid=reported_bssid,
        networks=active_networks,
        public_only=hosted_deployment(),
    )

    reason = ("passed" if network_verified else "network_unverified" if not source_ip
              else "configuration_required" if not any(n.cidr or n.subnet_range for n in active_networks) else "subnet_mismatch")

    return {
        "verified": network_verified,
        "source_ip": source_ip,
        "reason": reason,
        "detail": verify_detail,
        "whitelisted_networks_count": len(active_networks)
    }

