from domain.medical_leave import review_attendance_request
from domain.notification_detail import notification_detail
from domain.notification_inbox import TAB_KINDS, DEFAULT_TABS, inbox_counts, public_notification, recipient_notifications, tab_expression, enqueue_notification
from domain.record_pages import RecordFilters
import json
import math
from datetime import datetime, timedelta
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import func, or_, and_
from sqlalchemy.orm import Session

from db.database import get_db
from db.models import (
    Announcement, AttendanceRecord, AttendanceRequest, ClassMeeting, ClassSession, Course,
    Enrolment, Lecturer, Student, User, UserNotification,
)
from domain.attendance import CREDITED_STATUSES, attendance_status, session_hours, require_session_enrolment
from domain.scheduler import get_course_group_slots, session_checkin_state
from domain import semesters, timetable_access
from domain.announcements import student_visible_announcements, visible_announcements
from domain.timetable_access import NOT_CURRENT, teaching_course_ids
from domain.risk_access import class_lecturer_id, responsible_for_class
from utils.db_helpers import my_course_ids, require_own_profile
from utils.security import get_current_user, require_lecturer, require_student
from utils.timeutil import campus_now, iso_utc, local_offset, utcnow

router = APIRouter(tags=["Attendance experience"])
TARGET_RATE = 80.0


class AttendanceRequestCreate(BaseModel):
    course_id: str
    session_id: str | None = None
    request_type: str
    reason: str = Field(min_length=10, max_length=1000)


class AttendanceRequestReview(BaseModel):
    status: str
    note: str = Field(default="", max_length=1000)


def add_notification(db: Session, user_id: str, kind: str, title: str, body: str,
                     dedupe_key: str, payload: dict | None = None) -> None:
    enqueue_notification(db, user_id, kind, title, body, dedupe_key, payload)


def ensure_course_announcement_notifications(db: Session, user: User, student: Student) -> None:
    for row in student_visible_announcements(db, student):
        if not row.creator_user_id or not _new_announcement_event(user, row):
            continue
        _announcement_notification(db, user.id, row)


def _announcement_notification(db: Session, user_id: str, row: Announcement) -> None:
    add_notification(db, user_id, "course_announcement" if row.target_scope == "course" else "general_announcement", row.title,
        f"{row.target_course_code}: {row.content[:180]}" if row.target_course_code else row.content[:180], f"announcement:{row.id}",
        {"announcement_id": row.id, "course_code": row.target_course_code})


SCHEDULED_NOTICE_LOOKBACK = timedelta(days=1)


def deliver_due_course_notices(db: Session | None = None, now: datetime | None = None) -> int:
    """K-02 / UAT-002: deliver a scheduled staff Course Notice once its publish time has passed, with nobody opening the Inbox.

    The same delivery the Inbox read path makes (same rules, kind, text and dedupe key): the notice's course and group audience
    (CN-2/CN-6), only while its publisher may still publish to that audience (CN-7, current teaching scope at publication), only to
    accounts that existed when it was published, and at most once per student (the dedupe key; push rows are queued by the
    user_notifications trigger, so quiet hours, retries and device/session checks stay with the push worker). Runs from the
    lifecycle loop; repeated runs add nothing. A notice older than the lookback is left to the read path. Returns rows added."""
    from domain.announcements import STAFF_COURSE_NOTICE, _revoked_course_notices
    if db is None:
        from db.database import SessionLocal
        with SessionLocal() as session:
            return deliver_due_course_notices(session, now)
    now = now or utcnow()
    due = db.query(Announcement).filter(
        Announcement.target_scope == "course", Announcement.target_audience == STAFF_COURSE_NOTICE,
        Announcement.is_draft == False, Announcement.creator_user_id.isnot(None),  # noqa: E712
        func.coalesce(Announcement.target_role, "all") != "staff",
        Announcement.publish_start.isnot(None), Announcement.publish_start <= now,
        Announcement.publish_start > now - SCHEDULED_NOTICE_LOOKBACK,
        or_(Announcement.publish_end.is_(None), Announcement.publish_end > now),
    ).all()
    revoked = _revoked_course_notices(db, due)
    added = 0
    for row in due:
        if row.id in revoked:
            continue
        key = f"announcement:{row.id}"
        group = (row.target_group or "all").upper()
        candidates = db.query(User).join(Student, Student.user_id == User.id).join(Enrolment, Enrolment.student_id == Student.id) \
            .join(Course, Course.id == Enrolment.course_id).filter(
                func.upper(Course.course_code) == func.upper(row.target_course_code),
                or_(group == "ALL", func.upper(Enrolment.class_group) == group),
                ~db.query(UserNotification.id).filter(UserNotification.user_id == User.id,
                                                      UserNotification.dedupe_key == key).exists(),
            ).distinct().all()
        for user in candidates:
            if _new_announcement_event(user, row):
                _announcement_notification(db, user.id, row)
                added += 1
    db.commit()
    return added


def ensure_staff_announcement_notifications(db, user):
    lecturer = db.query(Lecturer).filter_by(user_id=user.id).first()
    if not lecturer:
        return
    courses = db.query(Course).filter(Course.id.in_(my_course_ids(db, lecturer.id))).all()
    for row in visible_announcements(db, "staff",
        {course.programme.code for course in courses if course.programme},
        {course.course_code for course in courses}):
        if not _new_announcement_event(user, row):
            continue
        add_notification(db, user.id, "general_announcement", row.title, row.content[:180],
            f"announcement:{row.id}", {"announcement_id": row.id})


def _new_announcement_event(user, announcement):
    # Retained announcements remain visible on their page. A future publication
    # is still a new event even if its draft was created before the recipient.
    occurred_at = max(announcement.created_at or datetime.min, announcement.publish_start or datetime.min)
    return user.created_at is None or occurred_at >= user.created_at


def notify_timetable_change(db: Session, meeting: ClassMeeting, old_slot: str, effective_date=None) -> None:
    course = meeting.course or db.get(Course, meeting.course_id)
    if course is None or course.semester is None or semesters.upcoming(course.semester):
        return   # no timetable-change notices while a semester is still being set up (or for a course without one)
    new_slot = f"{meeting.day} {meeting.start}-{meeting.end}, {meeting.room}"
    effective = f" (effective {effective_date.isoformat()}, Malaysia time)" if effective_date else ""
    if meeting.lecturer_id:
        lecturer = db.get(Lecturer, meeting.lecturer_id)
        if lecturer and lecturer.user_id:
            add_notification(
                db, lecturer.user_id, "timetable_change", "Timetable updated",
                f"{course.course_code}: {old_slot} → {new_slot}{effective}",
                f"meeting:{meeting.id}:{new_slot}:{effective_date}",
                {"meeting_id": meeting.id, "course_id": meeting.course_id},
            )
    enrolments = db.query(Enrolment).filter(Enrolment.course_id == meeting.course_id).all()
    for enrolment in enrolments:
        if meeting.class_group and enrolment.class_group != meeting.class_group:
            continue
        student = db.get(Student, enrolment.student_id)
        if student and student.user_id:
            add_notification(
                db, student.user_id, "timetable_change", "Timetable updated",
                f"{course.course_code}: {old_slot} → {new_slot}{effective}",
                f"meeting:{meeting.id}:{new_slot}:{effective_date}",
                {"meeting_id": meeting.id, "course_id": meeting.course_id},
            )


def _request_dict(row: AttendanceRequest, course: Course, student: Student | None = None) -> dict:
    return {
        "id": row.id,
        "student_id": row.student_id,
        "student_name": student.name if student else None,
        "student_code": student.student_code if student else None,
        "course_id": row.course_id,
        "course_code": course.course_code,
        "course_name": course.course_name,
        "session_id": row.session_id,
        "request_type": row.request_type,
        "reason": row.reason,
        "status": row.status,
        "reviewer_note": row.reviewer_note,
        "created_at": iso_utc(row.created_at),
        "reviewed_at": iso_utc(row.reviewed_at),
        "start_date": row.start_date.isoformat() if row.start_date else None,
        "end_date": row.end_date.isoformat() if row.end_date else None,
        "proof_file_name": row.proof_file_name,
        "has_proof": bool(row.proof_path),
    }


def _next_meeting(db: Session, student: Student, current_only: bool = False):
    """The student's next class. With current_only, only courses of a semester running today, and only classes that start by its end date."""
    enrolments = db.query(Enrolment).filter(Enrolment.student_id == student.id).all()
    groups = {e.course_id: e.class_group for e in enrolments}
    meetings = db.query(ClassMeeting, Course).join(Course, Course.id == ClassMeeting.course_id).filter(
        ClassMeeting.course_id.in_(list(groups))
    ).all() if groups else []
    now = campus_now()
    candidates = []
    for meeting, course in meetings:
        if meeting.class_group and meeting.class_group != groups.get(meeting.course_id):
            continue
        try:
            weekday = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"].index(meeting.day)
            days = (weekday - now.weekday()) % 7
            starts = datetime.combine((now + timedelta(days=days)).date(), datetime.strptime(meeting.start, "%H:%M").time())
            ends = datetime.combine(starts.date(), datetime.strptime(meeting.end, "%H:%M").time())
            if ends < now:
                starts += timedelta(days=7)
                ends += timedelta(days=7)
            if current_only and (not course.semester_id or course.semester is None or not course.semester.start_date <= starts.date() <= course.semester.end_date
                                 or timetable_access.view_state(course.semester) != "current"):
                continue
            candidates.append((starts, ends, meeting, course))
        except (ValueError, TypeError):
            continue
    return min(candidates, key=lambda item: item[0]) if candidates else None


def _ensure_reminder(db: Session, current_user: User, student: Student) -> None:
    item = _next_meeting(db, student)
    if not item:
        return
    starts, _, meeting, course = item
    minutes = int((starts - campus_now()).total_seconds() // 60)
    if 0 <= minutes <= 60:
        date_key = starts.strftime("%Y-%m-%d")
        add_notification(
            db, current_user.id, "class_reminder", "Class starts soon",
            f"{course.course_code} starts at {meeting.start} in {meeting.room}.",
            f"reminder:{meeting.id}:{date_key}",
            {"meeting_id": meeting.id, "course_id": course.id, "starts_in_minutes": minutes},
        )


@router.get("/students/me/attendance-overview")
def student_attendance_overview(db: Session = Depends(get_db), current_user: User = Depends(require_student)):
    student = require_own_profile(db, Student, current_user.id, "Student")
    enrolments = db.query(Enrolment, Course).join(Course, Course.id == Enrolment.course_id).filter(
        Enrolment.student_id == student.id
    ).all()
    course_ids = [course.id for _, course in enrolments]
    sessions = db.query(ClassSession).filter(
        ClassSession.course_id.in_(course_ids), ClassSession.status == "completed"
    ).all() if course_ids else []
    records = db.query(AttendanceRecord).filter(
        AttendanceRecord.student_id == student.id,
        AttendanceRecord.session_id.in_([s.id for s in sessions]),
    ).all() if sessions else []
    record_by_session = {r.session_id: r for r in records}

    targets = []
    for enrolment, course in enrolments:
        held = [s for s in sessions if s.course_id == course.id and s.class_group in ("All", enrolment.class_group)]
        total = sum(session_hours(s.opened_at, s.closed_at,
                                  scheduled_start=s.scheduled_start, scheduled_end=s.scheduled_end) for s in held)
        earned = sum(
            session_hours(s.opened_at, s.closed_at,
                          scheduled_start=s.scheduled_start, scheduled_end=s.scheduled_end) for s in held
            if record_by_session.get(s.id) and record_by_session[s.id].status in CREDITED_STATUSES
        )
        rate = round((earned / total * 100) if total else 100.0, 1)
        average = (total / len(held)) if held else 2.0
        needed = 0 if rate >= TARGET_RATE else math.ceil(
            max(0.0, (TARGET_RATE / 100 * total - earned) / ((1 - TARGET_RATE / 100) * average))
        )
        targets.append({
            "course_id": course.id, "course_code": course.course_code, "course_name": course.course_name,
            "current_rate": rate, "target_rate": TARGET_RATE, "sessions_needed": needed,
            "risk": "safe" if rate >= TARGET_RATE else ("warning" if rate >= 70 else "high"),
            "message": "Target met" if needed == 0 else f"Attend the next {needed} class{'es' if needed != 1 else ''} to reach 80%.",
        })

    upcoming = _next_meeting(db, student)
    open_sessions = db.query(ClassSession).filter(
        ClassSession.course_id.in_(course_ids), ClassSession.is_open == True  # noqa: E712
    ).all() if course_ids else []
    group_by_course = {enrolment.course_id: enrolment.class_group for enrolment, _ in enrolments}
    active = next((session for session in open_sessions if session.class_group in (
        "All", group_by_course.get(session.course_id)
    )), None)
    readiness = {"state": "no_class", "title": "No upcoming class", "next_class": None, "checks": []}
    if upcoming:
        starts, ends, meeting, course = upcoming
        minutes = max(0, int((starts - campus_now()).total_seconds() // 60))
        readiness = {
            "state": "ready" if student.is_face_registered else "action_needed",
            "title": "Ready for check-in" if student.is_face_registered else "Set up face recognition",
            "next_class": {
                "course_code": course.course_code, "course_name": course.course_name,
                "role": meeting.role, "room": meeting.room, "day": meeting.day,
                "start": meeting.start, "end": meeting.end, "starts_in_minutes": minutes,
            },
            "checks": [
                {"label": "Timetable", "ready": True, "detail": f"{meeting.day}, {meeting.start}"},
                {"label": "Face profile", "ready": bool(student.is_face_registered), "detail": "Ready" if student.is_face_registered else "Set up required"},
                {"label": "Session window", "ready": active is not None, "detail": "Open now" if active else "Opens near class time"},
            ],
        }
    _ensure_reminder(db, current_user, student)
    db.commit()
    return {"readiness": readiness, "targets": targets}


@router.get("/students/me/attendance-requests")
def student_requests(db: Session = Depends(get_db), current_user: User = Depends(require_student)):
    student = require_own_profile(db, Student, current_user.id, "Student")
    rows = db.query(AttendanceRequest, Course).join(Course, Course.id == AttendanceRequest.course_id).filter(
        AttendanceRequest.student_id == student.id
    ).order_by(AttendanceRequest.created_at.desc()).all()
    return [_request_dict(row, course) for row, course in rows]


@router.get("/students/me/attendance-sessions")
def student_attendance_sessions(scope: Literal["all", "current"] = Query("all"), db: Session = Depends(get_db), current_user: User = Depends(require_student)):
    """Closed assigned sessions, including absences that have no AttendanceRecord.

    scope=all (the default) is the full retained history. scope=current is the dashboard's view: only courses of a semester running today and only
    classes held inside it. Nothing is deleted either way."""
    student = require_own_profile(db, Student, current_user.id, "Student")
    enrolments = db.query(Enrolment).filter(Enrolment.student_id == student.id).all()
    semester_of = {}
    if scope == "current":
        semester_of = {course.id: timetable_access.current_semester(course) for course in db.query(Course).filter(Course.id.in_([row.course_id for row in enrolments])).all()}
        enrolments = [row for row in enrolments if semester_of.get(row.course_id) is not None]
    groups = {row.course_id: row.class_group for row in enrolments}
    if not groups:
        return []
    sessions = db.query(ClassSession, Course).join(Course, Course.id == ClassSession.course_id).filter(
        ClassSession.course_id.in_(list(groups)), ClassSession.status == "completed"
    ).order_by(ClassSession.scheduled_start.asc().nullslast()).all()
    assigned_sessions = [
        (session, course) for session, course in sessions
        if session.class_group in ("All", groups[session.course_id])
        and (scope != "current" or timetable_access.held_in_semester(semester_of[session.course_id], session.scheduled_start or session.opened_at))
    ]
    # Oldest first by each class's own time: older rows have no scheduled_start, and SQL's "nulls last" put them after newer classes.
    assigned_sessions.sort(key=lambda pair: pair[0].scheduled_start or pair[0].opened_at or datetime.min)
    first_day = {}
    for session, course in assigned_sessions:
        when = session.scheduled_start or session.opened_at
        if when is not None:
            first_day.setdefault(course.id, semesters.campus_date(when))

    def week_number(session: ClassSession, course: Course) -> int | None:
        """Teaching week in the course's own semester (week 1 is the week its start date falls in; a course without a semester counts
        from its first class). A class held before the semester began has no week in it: None, never a negative week."""
        when = session.scheduled_start or session.opened_at
        start = course.semester.start_date if course.semester is not None else first_day.get(course.id)
        if when is None or start is None or semesters.campus_date(when) < start:
            return None
        return (semesters.campus_date(when) - (start - timedelta(days=start.weekday()))).days // 7 + 1
    session_ids = [session.id for session, _ in assigned_sessions]
    records = {
        row.session_id: row for row in db.query(AttendanceRecord).filter(
            AttendanceRecord.student_id == student.id,
            AttendanceRecord.session_id.in_(session_ids),
        ).all()
    }
    meetings = db.query(ClassMeeting).filter(
        ClassMeeting.course_id.in_(list(groups))
    ).all()
    meetings_by_id = {meeting.id: meeting for meeting in meetings}
    lecturer_ids = {meeting.lecturer_id for meeting in meetings if meeting.lecturer_id}
    lecturer_by_id = {
        row.id: row for row in db.query(Lecturer).filter(Lecturer.id.in_(lecturer_ids)).all()
    } if lecturer_ids else {}
    approved_requests = {
        row.session_id: row for row in db.query(AttendanceRequest).filter(
            AttendanceRequest.student_id == student.id,
            AttendanceRequest.session_id.in_(session_ids),
            AttendanceRequest.status == "approved",
        ).order_by(AttendanceRequest.reviewed_at.asc()).all()
    } if session_ids else {}
    actor_ids = {
        request.reviewer_user_id for request in approved_requests.values()
        if request.reviewer_user_id
    }
    for record in records.values():
        method = record.method or ""
        if ":" in method and method.split(":", 1)[0] in ("admin_override", "staff_override"):
            actor_ids.add(method.split(":", 1)[1])
    actor_by_id = {
        row.id: row for row in db.query(User).filter(User.id.in_(actor_ids)).all()
    } if actor_ids else {}

    def actor_name(user_id: str | None, fallback: str) -> str:
        user = actor_by_id.get(user_id) if user_id else None
        return (user.profile_name or user.email) if user else fallback

    def matching_meeting(session: ClassSession) -> ClassMeeting | None:
        if session.meeting_id in meetings_by_id:
            return meetings_by_id[session.meeting_id]
        when = session.scheduled_start or session.opened_at
        if when is None:
            return None
        local_start = when + local_offset()
        day = local_start.strftime("%A")
        start = local_start.strftime("%H:%M")
        candidates = [
            meeting for meeting in meetings
            if meeting.course_id == session.course_id
            and meeting.day == day
            and meeting.start == start
        ]
        if session.class_group == "All":
            return next((meeting for meeting in candidates if not meeting.class_group), None)
        return next(
            (meeting for meeting in candidates if meeting.class_group == session.class_group),
            None,
        )

    def session_dict(session: ClassSession, course: Course) -> dict:
        meeting = matching_meeting(session)
        record = records.get(session.id)
        request = approved_requests.get(session.id)
        class_type = meeting.role if meeting else (
            "Lecture" if session.class_group == "All" else "Class"
        )
        lecturer = lecturer_by_id.get(meeting.lecturer_id) if meeting else course.lecturer
        method = record.method if record else ""
        if method and ":" in method and method.split(":", 1)[0] in ("admin_override", "staff_override"):
            taken_by = actor_name(method.split(":", 1)[1], "Staff")
        elif request and request.reviewer_user_id:
            taken_by = actor_name(request.reviewer_user_id, "Staff")
        elif record and record.source_ip == "Staff Override":
            taken_by = "Staff"
        elif record and record.status == "absent":
            taken_by = "System"
        elif record:
            taken_by = "Student (You)"
        else:
            taken_by = "System"
        return {
            "session_id": session.id, "course_id": course.id,
            "course_code": course.course_code, "course_name": course.course_name,
            "class_group": session.class_group,
            "enrolled_group": groups[session.course_id],
            "class_type": class_type,
            "room": session.room or (meeting.room if meeting else None),
            "staff_name": lecturer.name if lecturer else "Not assigned",
            "staff_role": class_type,
            "status": attendance_status(record.status) if record else "absent",
            "taken_by": taken_by,
            "taken_at": iso_utc(request.reviewed_at) if request and request.reviewed_at else iso_utc(record.marked_at) if record else None,
            "network_ip": record.source_ip if record else None,
            "device_ip": record.local_ip if record else None,
            "device_id": record.device_id if record else None,
            "opened_at": iso_utc(session.opened_at),
            "closed_at": iso_utc(session.closed_at),
            "scheduled_start": iso_utc(session.scheduled_start),
            "contact_hours": session_hours(
                session.opened_at, session.closed_at,
                scheduled_start=session.scheduled_start, scheduled_end=session.scheduled_end,
            ),
            "week_number": week_number(session, course),
        }

    return [session_dict(session, course) for session, course in reversed(assigned_sessions)]


class OfflineRecovery(BaseModel):
    client_request_id: UUID
    captured_at: datetime


@router.post("/students/me/offline-checkins/{session_id}/reconcile")
def reconcile_offline_checkin(session_id: str, body: OfflineRecovery,
                             db: Session = Depends(get_db), current_user: User = Depends(require_student)):
    """Reconcile by authenticated student + class; never trust a device timestamp as attendance."""
    student = require_own_profile(db, Student, current_user.id, "Student")
    session = db.query(ClassSession).filter(ClassSession.id == session_id).with_for_update().first()
    if not session:
        raise HTTPException(404, "Class session not found")
    require_session_enrolment(db, session, student.id, status_code=403)
    record = db.query(AttendanceRecord).filter(
        AttendanceRecord.student_id == student.id, AttendanceRecord.session_id == session_id,
    ).first()
    if record and record.status in CREDITED_STATUSES:
        return {"status": "synced" if record.status == "present" else "excused"}
    # Reuse any correction for this student/class, including a previous rejection.
    # Serializing on the class also prevents concurrent retries creating two requests.
    prior = db.query(AttendanceRequest).filter(
        AttendanceRequest.student_id == student.id, AttendanceRequest.session_id == session_id,
        AttendanceRequest.request_type == "correction",
    ).order_by(AttendanceRequest.created_at.desc()).first()
    if prior:
        return {"status": "needs_review" if prior.status == "pending" else prior.status,
                "request_id": prior.id, "message": prior.reviewer_note or ""}
    if session.status in ("cancelled", "scheduled"):
        raise HTTPException(409, "This class is not eligible for offline recovery")
    if session.is_open:
        try:
            state = session_checkin_state(session, get_course_group_slots(db, session.course_id, session.class_group), utcnow())
        except (ValueError, TypeError, KeyError, AttributeError) as exc:
            raise HTTPException(409, "Invalid class time; contact your lecturer") from exc
        if state == "before":
            raise HTTPException(409, "Class has not started")
        if state != "ended":
            return {"status": "retry_checkin"}
    if not session.is_open and session.status != "completed":
        raise HTTPException(409, "Class was not completed; contact your lecturer")
    reason = (f"Offline attendance recovery. Client request: {body.client_request_id}. "
              f"Device-reported capture time (unverified): {body.captured_at.isoformat()}. "
              "The app could not confirm submission before check-in closed. "
              "Please verify attendance independently; this is not proof of presence.")
    result = create_student_request(AttendanceRequestCreate(
        course_id=session.course_id, session_id=session.id, request_type="correction", reason=reason,
    ), db, current_user)
    return {"status": "needs_review", "request_id": result["id"]}


@router.post("/students/me/attendance-requests", status_code=201)
def create_student_request(body: AttendanceRequestCreate, db: Session = Depends(get_db), current_user: User = Depends(require_student)):
    student = require_own_profile(db, Student, current_user.id, "Student")
    kind = body.request_type.strip().lower()
    if kind == "leave":
        raise HTTPException(400, "Use Medical Leave to apply for leave")
    if kind != "correction":
        raise HTTPException(400, "Request type must be correction")
    enrolment = db.query(Enrolment).filter(Enrolment.student_id == student.id, Enrolment.course_id == body.course_id).first()
    course = db.get(Course, body.course_id)
    if not enrolment or not course:
        raise HTTPException(404, "Enrolled course not found")
    session = db.query(ClassSession).filter(ClassSession.id == body.session_id).with_for_update().first() if body.session_id else None
    if not session:
        raise HTTPException(400, "Select the class session for this request")
    if session and (session.course_id != course.id or session.class_group not in ("All", enrolment.class_group)):
        raise HTTPException(403, "This class session is not assigned to you")
    duplicate = db.query(AttendanceRequest.id).filter(
        AttendanceRequest.student_id == student.id,
        AttendanceRequest.course_id == course.id,
        AttendanceRequest.session_id == body.session_id,
        AttendanceRequest.request_type == kind,
        AttendanceRequest.status == "pending",
    ).first()
    if duplicate:
        raise HTTPException(409, "A matching request is already pending")
    row = AttendanceRequest(student_id=student.id, course_id=course.id, session_id=body.session_id,
                            request_type=kind, reason=body.reason.strip())
    db.add(row)
    db.flush()
    # Only the lecturer responsible for this class decides a correction, so only they are told (no course staff, no admins).
    teacher_id = class_lecturer_id(db, session)
    teacher = db.get(Lecturer, teacher_id) if teacher_id else None
    if teacher and teacher.user_id:
        add_notification(db, teacher.user_id, "attendance_request", "New attendance request",
                         f"{student.name} sent a {kind} request for {course.course_code}.",
                         f"request:{row.id}:submitted", {"request_id": row.id})
    db.commit()
    db.refresh(row)
    return _request_dict(row, course)


@router.patch("/students/me/attendance-requests/{request_id}/cancel")
def cancel_student_request(request_id: str, db: Session = Depends(get_db), current_user: User = Depends(require_student)):
    student = require_own_profile(db, Student, current_user.id, "Student")
    # Lock like both review routes do, so a cancel and an approval are serialised and the loser sees the winner's status
    # (FQA-09: an unlocked cancel could overwrite an approval whose attendance credit had just been written).
    row = db.query(AttendanceRequest).filter(AttendanceRequest.id == request_id,
                                             AttendanceRequest.student_id == student.id).with_for_update().first()
    if not row:
        raise HTTPException(404, "Request not found")
    if row.status != "pending":
        raise HTTPException(409, "Only pending requests can be cancelled")
    row.status = "cancelled"
    db.commit()
    return {"message": "Request cancelled"}


@router.get("/lecturers/me/attendance-requests")
def lecturer_requests(status: str = "pending", db: Session = Depends(get_db), current_user: User = Depends(require_lecturer)):
    # Corrections only, and only for classes the caller teaches. Medical leave is decided by administrators on the MC page;
    # administrators have no correction review here.
    if current_user.role == "admin":
        return []
    lecturer = require_own_profile(db, Lecturer, current_user.id, "Lecturer")
    query = db.query(AttendanceRequest, Course, Student, ClassSession).join(Course, Course.id == AttendanceRequest.course_id).join(
        Student, Student.id == AttendanceRequest.student_id).join(ClassSession, ClassSession.id == AttendanceRequest.session_id).filter(
        AttendanceRequest.course_id.in_(teaching_course_ids(db, lecturer.id)), AttendanceRequest.request_type == "correction")
    if status != "all":
        query = query.filter(AttendanceRequest.status == status)
    return [_request_dict(row, course, student) for row, course, student, lesson in query.order_by(AttendanceRequest.created_at.desc()).all()
            if responsible_for_class(db, lecturer.id, lesson)]


@router.patch("/lecturers/me/attendance-requests/{request_id}")
def review_request(request_id: str, body: AttendanceRequestReview, db: Session = Depends(get_db), current_user: User = Depends(require_lecturer)):
    decision = body.status.strip().lower()
    if decision not in ("approved", "rejected"):
        raise HTTPException(400, "Status must be approved or rejected")
    if current_user.role == "admin":
        raise HTTPException(403, "Correction requests are reviewed by the class's own lecturer")
    row = db.query(AttendanceRequest).filter(AttendanceRequest.id == request_id).with_for_update().first()
    if not row:
        raise HTTPException(404, "Request not found")
    if row.status != "pending":
        raise HTTPException(409, "This request has already been reviewed")
    if current_user.role != "admin":
        lecturer = require_own_profile(db, Lecturer, current_user.id, "Lecturer")
        if row.course_id not in my_course_ids(db, lecturer.id):
            raise HTTPException(403, "This request is outside your courses")
        if row.course_id not in teaching_course_ids(db, lecturer.id):
            raise HTTPException(403, NOT_CURRENT)
        if row.request_type != "correction":
            raise HTTPException(403, "Medical leave is reviewed by an administrator")
        lesson = db.get(ClassSession, row.session_id) if row.session_id else None
        if lesson is None or not responsible_for_class(db, lecturer.id, lesson):
            raise HTTPException(403, "Only the lecturer of this class can review this request")
    review_attendance_request(db, row, decision, current_user.id, body.note)
    student = db.get(Student, row.student_id)
    course = db.get(Course, row.course_id)
    db.commit()
    return _request_dict(row, course, student)


class InboxRead(BaseModel):
    ids: list[UUID] | None = Field(default=None, min_length=1, max_length=50)
    tab: str | None = Field(default=None, max_length=64)
    through: datetime | None = None

    @model_validator(mode="after")
    def single_scope(self):
        if (self.ids is not None and (self.tab is not None or self.through is not None)) or (
            self.ids is None and (self.tab is None or self.through is None)
        ):
            raise ValueError("Choose notification IDs or a tab and its snapshot timestamp.")
        return self


@router.get("/notifications/inbox")
def notification_inbox(limit: int = Query(30, ge=1, le=50), before: datetime | None = Query(None),
                       before_id: UUID | None = Query(None), db: Session = Depends(get_db),
                       current_user: User = Depends(get_current_user)):
    if current_user.role not in DEFAULT_TABS:
        raise HTTPException(403, "This account role cannot access the notification inbox.")
    if (before is None) != (before_id is None):
        raise HTTPException(422, "An older-notice cursor needs both timestamp and ID.")
    cursor = RecordFilters.utc(before)
    if current_user.role == "student":
        student = require_own_profile(db, Student, current_user.id, "Student")
        _ensure_reminder(db, current_user, student)
        ensure_course_announcement_notifications(db, current_user, student)
        db.commit()
    elif current_user.role == "lecturer":
        ensure_staff_announcement_notifications(db, current_user)
        db.commit()
    now = utcnow()
    if not current_user.notifications_enabled or not current_user.in_app_notifications:
        return {"items": [], "total_count": 0, "unread_count": 0, "by_tab": {}, "snapshot_at": iso_utc(now), "next_cursor": None}
    target = tab_expression(current_user.role)
    query = recipient_notifications(db, current_user).add_columns(target).populate_existing()
    if cursor:
        query = query.filter(or_(UserNotification.created_at < cursor,
            and_(UserNotification.created_at == cursor, UserNotification.id < str(before_id))))
    rows = query.order_by(UserNotification.created_at.desc(), UserNotification.id.desc()).limit(limit + 1).all()
    shown = rows[:limit]
    last = shown[-1][0] if len(rows) > limit else None
    return {"items": [public_notification(row, tab) for row, tab in shown], **inbox_counts(db, current_user),
        "snapshot_at": iso_utc(now), "next_cursor": {"before": iso_utc(last.created_at), "before_id": last.id} if last else None}


@router.patch("/notifications/read")
def read_inbox(body: InboxRead, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    if current_user.role not in DEFAULT_TABS:
        raise HTTPException(403, "This account role cannot access the notification inbox.")
    query = recipient_notifications(db, current_user).filter(UserNotification.read_at.is_(None))
    if body.ids is not None:
        query = query.filter(UserNotification.id.in_([str(value) for value in body.ids]))
    else:
        allowed = set(TAB_KINDS[current_user.role].values()) | {DEFAULT_TABS[current_user.role]}
        if body.tab not in allowed:
            raise HTTPException(422, "This notification destination is not available to your role.")
        through = RecordFilters.utc(body.through)
        if through > utcnow():
            raise HTTPException(422, "Use the inbox snapshot timestamp, not a future timestamp.")
        query = query.filter(tab_expression(current_user.role) == body.tab, UserNotification.created_at <= through)
    changed = query.update({"read_at": utcnow()}, synchronize_session=False)
    db.commit()
    return {"marked_count": changed}


@router.get("/notifications")
def notifications(db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    if current_user.role == "student":
        student = require_own_profile(db, Student, current_user.id, "Student")
        _ensure_reminder(db, current_user, student)
        ensure_course_announcement_notifications(db, current_user, student)
        db.commit()
    rows = recipient_notifications(db, current_user).order_by(UserNotification.created_at.desc()).limit(50).all()
    return [{
        "id": row.id, "kind": row.kind, "title": row.title, "body": row.body,
        "payload": json.loads(row.payload or "{}"), "is_read": row.read_at is not None,
        "created_at": iso_utc(row.created_at),
    } for row in rows]


@router.get("/notifications/{notification_id}/detail")
def notification_target_detail(notification_id: UUID, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    if current_user.role not in DEFAULT_TABS:
        raise HTTPException(403, "This account role cannot access the notification inbox.")
    return notification_detail(db, current_user, str(notification_id))


@router.patch("/notifications/{notification_id}/read")
def read_notification(notification_id: str, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    row = recipient_notifications(db, current_user).filter(UserNotification.id == notification_id).first()
    if not row:
        raise HTTPException(404, "Notification not found")
    row.read_at = row.read_at or utcnow()
    db.commit()
    return {"message": "Notification marked as read"}
