"""Apply approved leave without replacing actual attendance or unrelated classes."""
import json
from datetime import datetime, time, timedelta

from fastapi import HTTPException
from sqlalchemy import and_, func, or_

from db.models import (
    AttendanceRecord,
    AttendanceRequest,
    ClassSession,
    Course,
    Enrolment,
    Student,
    UserNotification,
)
from domain.attendance import lock_attendance_class, preserve_approved_leave, require_editable_class
from utils.timeutil import local_offset, utcnow


def _credit_leave(db, request, session):
    enrolment = db.query(Enrolment).filter(
        Enrolment.student_id == request.student_id,
        Enrolment.course_id == session.course_id,
    ).first()
    if not enrolment or session.class_group not in ("All", enrolment.class_group):
        return
    record = db.query(AttendanceRecord).filter(
        AttendanceRecord.student_id == request.student_id,
        AttendanceRecord.session_id == session.id,
    ).populate_existing().first()
    if record and record.status not in ("absent", "mc_pending", "mc_rejected"):
        return
    if not record:
        record = AttendanceRecord(student_id=request.student_id, session_id=session.id)
        db.add(record)
    record.status = "leave"
    record.method = f"staff_override:{request.reviewer_user_id}"
    record.marked_at = request.reviewed_at or utcnow()
    db.flush()


def apply_approved_medical_leave(db, session):
    """Credit a completed class while the caller holds its class lock."""
    start = session.scheduled_start or session.opened_at
    if session.status != "completed" or not start:
        return
    class_date = (start + local_offset()).date()
    enrolled = db.query(Enrolment.student_id).filter(Enrolment.course_id == session.course_id)
    requests = db.query(AttendanceRequest).filter(
        # A course-specific (legacy) application covers only its course; a date-based one (NULL course) covers every course.
        or_(AttendanceRequest.course_id == session.course_id,
            and_(AttendanceRequest.course_id.is_(None), AttendanceRequest.student_id.in_(enrolled))),
        AttendanceRequest.request_type == "leave",
        AttendanceRequest.status == "approved",
        AttendanceRequest.session_id.is_(None),
        AttendanceRequest.start_date <= class_date,
        AttendanceRequest.end_date >= class_date,
    ).order_by(AttendanceRequest.reviewed_at.asc()).all()
    for request in requests:
        _credit_leave(db, request, session)


def review_attendance_request(db, row, decision, reviewer_id, note):
    if decision not in ("approved", "rejected"):
        raise HTTPException(400, "Status must be approved or rejected")
    if row.status != "pending":
        raise HTTPException(409, "This request has already been reviewed")
    row.status, row.reviewer_user_id = decision, reviewer_id
    row.reviewer_note, row.reviewed_at = note.strip() or None, utcnow()
    db.flush()
    if decision == "approved":
        if row.session_id:
            session = lock_attendance_class(db, row.session_id)
            if session is None:
                raise HTTPException(409, "The class for this request no longer exists")
            if row.request_type == "leave":
                _credit_leave(db, row, session)
            else:
                require_editable_class(session)
                record = db.query(AttendanceRecord).filter(
                    AttendanceRecord.student_id == row.student_id,
                    AttendanceRecord.session_id == row.session_id,
                ).populate_existing().first()
                preserve_approved_leave(record)
                if not record:
                    record = AttendanceRecord(student_id=row.student_id, session_id=row.session_id)
                    db.add(record)
                record.status, record.method = "present", f"staff_override:{reviewer_id}"
        elif row.start_date and row.end_date:
            sessions = db.query(ClassSession).filter(ClassSession.status == "completed")
            if row.course_id:   # legacy course-specific application: never wider than its course
                sessions = sessions.filter(ClassSession.course_id == row.course_id)
            else:   # date-based: completed classes of every enrolled course near the period (exact campus date checked per class)
                sessions = sessions.filter(
                    ClassSession.course_id.in_(db.query(Enrolment.course_id).filter(Enrolment.student_id == row.student_id)),
                    func.coalesce(ClassSession.scheduled_start, ClassSession.opened_at).between(
                        datetime.combine(row.start_date, time.min) - timedelta(days=1),
                        datetime.combine(row.end_date, time.max) + timedelta(days=1)))
            # Same lock order as the background sync (class id), so the two never deadlock; one commit by the caller.
            for session in sessions.order_by(ClassSession.id).with_for_update().all():
                apply_approved_medical_leave(db, session)
    student = db.get(Student, row.student_id)
    course = db.get(Course, row.course_id) if row.course_id else None
    scope = course.course_code if course else f"{row.start_date:%d %b %Y} to {row.end_date:%d %b %Y}"
    if student.user_id:
        db.add(UserNotification(
            user_id=student.user_id, kind="request_decision", title=f"Request {decision}",
            body=f"Your {row.request_type} request for {scope} was {decision}.",
            dedupe_key=f"request:{row.id}:{decision}",
            payload=json.dumps({"request_id": row.id}),
        ))
