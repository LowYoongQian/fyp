import os
import uuid
import hashlib
from datetime import date, datetime, timezone
from typing import List, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from pydantic import BaseModel, Field
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from db.database import get_db
from db.models import (
    Alert,
    Announcement,
    ClassMeeting,
    ClassSession,
    Course,
    CourseStaffAssignment,
    Enrolment,
    Lecturer,
    RiskScore,
    Student,
    User,
)
from domain import timetable_access
from domain.announcements import STAFF_COURSE_NOTICE, announcement_dict, visible_announcements
from domain.scheduler import (
    calculate_schedule,
    lecture_meetings,
    meeting_key_for,
    session_end_utc,
    slots_for_assignment,
)
from domain import personal_email, risk_decision
from domain.risk_access import notice_audience, require_risk_access, risk_course_ids, scoped_enrolments
from domain.risk_service import lock_assessment, recompute_course
from integrations import resend_mail
from integrations.announcement_files import ALLOWED_TYPES
from integrations.announcement_files import attachment_response
from integrations.announcement_files import upload as upload_announcement_file
from routers.attendance_features import add_notification
from utils.db_helpers import get_or_404, my_course_ids, require_own_profile
from utils.security import require_lecturer
from utils.timeutil import iso_utc, utcnow

router = APIRouter(prefix="/lecturers", tags=["Lecturers"])


def _naive_utc(value: Optional[datetime]) -> Optional[datetime]:
    if value is None or value.tzinfo is None:
        return value
    return value.astimezone(timezone.utc).replace(tzinfo=None)

class AlertCreate(BaseModel):
    student_id: str
    course_id: str
    # Chosen by the client once per warning and reused on retries/double clicks: it is the logical warning identifier
    # and the base of the email provider's idempotency key.
    alert_id: str | None = None
    email_body: str | None = Field(default=None, max_length=5000)
    assessment_token: str | None = None

@router.get("/me/courses")
def get_lecturer_courses(db: Session = Depends(get_db), current_user: User = Depends(require_lecturer)):
    from domain.semesters import semester_dict
    # Find the lecturer profile
    lecturer = require_own_profile(db, Lecturer, current_user.id, "Lecturer")
        
    # Assigned courses in the current semester only: an ended or upcoming one is not current teaching work.
    courses = db.query(Course).filter(Course.id.in_(timetable_access.teaching_course_ids(db, lecturer.id))).all()

    # Batch enrolled counts — single GROUP BY instead of one COUNT per course
    course_ids = [c.id for c in courses]
    enrol_counts = dict(
        db.query(Enrolment.course_id, func.count(Enrolment.id))
        .filter(Enrolment.course_id.in_(course_ids))
        .group_by(Enrolment.course_id)
        .all()
    )

    # Lecture times come from class_meetings (source of truth).
    lecture_by_course = lecture_meetings(db, course_ids)

    result = []
    for c in courses:
        m = lecture_by_course.get(c.id)
        result.append({
            "id": c.id,
            "course_code": c.course_code,
            "course_name": c.course_name,
            "semester": semester_dict(c.semester) if c.semester_id else None,
            **timetable_access.lecture_slot(c, m),
            "enrolled_students_count": enrol_counts.get(c.id, 0),
            "lecturer_id": c.lecturer_id,
            "lecturer_name": lecturer.name
        })
    return result

@router.get("/me/alerts")
def get_lecturer_alerts(db: Session = Depends(get_db), current_user: User = Depends(require_lecturer)):
    visible = scoped_enrolments(db, current_user).filter(
        Enrolment.student_id == Alert.student_id, Enrolment.course_id == Alert.course_id,
    ).correlate(Alert).exists()
    alerts = db.query(Alert).filter(visible).order_by(Alert.triggered_at.desc()).all()

    # Pre-load all referenced students and courses in two queries instead of 2×N
    alert_student_ids = list({a.student_id for a in alerts})
    alert_course_ids  = list({a.course_id  for a in alerts})
    students_map = {s.id: s for s in db.query(Student).filter(Student.id.in_(alert_student_ids)).all()}
    courses_map  = {c.id: c for c in db.query(Course).filter(Course.id.in_(alert_course_ids)).all()}

    result = []
    for a in alerts:
        student = students_map.get(a.student_id)
        course  = courses_map.get(a.course_id)
        result.append({
            "id": a.id,
            "student_id": a.student_id,
            "student_name": student.name if student else "Unknown Student",
            "student_code": student.student_code if student else "N/A",
            "course_id": a.course_id,
            "course_code": course.course_code if course else "N/A",
            "course_name": course.course_name if course else "N/A",
            "alert_type": a.alert_type,
            "email_body": a.email_body,
            "triggered_by": a.triggered_by,
            "triggered_at": iso_utc(a.triggered_at),
            # Rows from before real sending carry a sent_at that never meant "emailed"; only provider acceptance counts now.
            "sent_at": iso_utc(a.sent_at) if a.delivery_status == "accepted" else None,
            "delivery_status": a.delivery_status,
            "failure_code": a.failure_code,
        })
    return result

_ALERT_FAILURES = {
    "not_configured": "The email service is not configured.",
    "timeout": "The email service did not answer in time. Nothing is confirmed; you can retry safely.",
    "network": "The email service could not be reached. You can retry safely.",
    "rate_limited": "The email service is busy. Please wait a moment and retry.",
    "provider_error": "The email service had an error. You can retry safely.",
    "rejected": "The email service rejected this message. Check the sender configuration or the recipient address.",
    "no_acknowledgement": "The email service did not confirm the message. You can retry safely.",
}


def _warning_text(student: Student, course: Course, score: RiskScore) -> str:
    rate = score.attendance_rate
    rate_text = f" Your recorded attendance is {min(rate, .7999) if rate < .8 else rate:.2%}." if rate is not None else ""
    return (
        f"Dear {student.name},\n\n"
        f"I am writing about your attendance in {course.course_name} ({course.course_code}).{rate_text} "
        "The course requires at least 80% attendance by contact hours. Please review your attendance record "
        "and contact your lecturer if you have questions or need support.\n\n"
        f"Regards,\nLecturer / Academic Office"
    )


def _alert_result(alert: Alert) -> dict:
    return {"status": alert.delivery_status, "alert_id": alert.id, "delivery_status": alert.delivery_status,
            "sent_at": iso_utc(alert.sent_at) if alert.delivery_status == "accepted" else None}


def _warning_assessment(db, current_user, body):
    lock_assessment(db, body.course_id)
    require_risk_access(db, current_user, body.course_id, body.student_id)
    recompute_course(db, body.course_id, allowed={body.student_id})
    db.flush()
    score = db.query(RiskScore).filter_by(student_id=body.student_id, course_id=body.course_id).populate_existing().one()
    shown = (score.attendance_rate, score.risk_score, score.risk_label, score.assessment_source, score.risk_factors)
    if score.assessment_source == "ML Prediction":   # a model switch voids old previews even if the numbers match
        shown += (risk_decision.MODEL_VERSION,)
    token = hashlib.sha256(repr(shown).encode()).hexdigest()
    return score, token


@router.post("/me/alerts/preview")
def warning_preview(body: AlertCreate, db: Session = Depends(get_db), current_user: User = Depends(require_lecturer)):
    score, token = _warning_assessment(db, current_user, body)
    student, course = db.get(Student, body.student_id), db.get(Course, body.course_id)
    from routers.analytics import risk_result
    result = {**risk_result(score), "assessment_token": token, "email_body": _warning_text(student, course, score)}
    db.commit()
    return result


@router.post("/me/alerts")
def trigger_manual_alert(body: AlertCreate, db: Session = Depends(get_db), current_user: User = Depends(require_lecturer)):
    require_risk_access(db, current_user, body.course_id, body.student_id)
    student = get_or_404(db, Student, body.student_id, "Student")
    course = get_or_404(db, Course, body.course_id, "Course")
    account = db.get(User, student.user_id) if student.user_id else None
    address = personal_email.deliverable_address(account)   # verified personal email only: never a school alias, never the login address
    if not address:
        raise HTTPException(422, "This student has no verified recovery email, so no warning was sent. Ask them to verify one in their profile.")
    if not resend_mail.configured():
        raise HTTPException(503, _ALERT_FAILURES["not_configured"])
    try:
        alert_id = str(uuid.UUID(body.alert_id)) if body.alert_id else str(uuid.uuid4())
    except ValueError:
        raise HTTPException(422, "Invalid warning identifier.")
    lock_assessment(db, body.course_id)
    alert = db.query(Alert).filter(Alert.id == alert_id).with_for_update().first()
    if alert is not None and alert.student_id == student.id and alert.course_id == course.id and alert.triggered_by == "lecturer" and alert.delivery_status == "accepted":
        return _alert_result(alert)
    score, token = _warning_assessment(db, current_user, body)
    if (alert is None or alert.attempted_at is None) and body.assessment_token is not None and body.assessment_token != token:
        raise HTTPException(409, "Attendance changed. Reopen the warning preview to review the latest assessment.")
    text = (body.email_body or "").strip() or _warning_text(student, course, score)
    if alert is None:
        alert = Alert(id=alert_id, student_id=student.id, course_id=course.id, alert_type="manual_warning", email_body=text,
                      triggered_by="lecturer", triggered_at=utcnow(), delivery_status="pending")
        db.add(alert)
        try:
            db.flush()
        except IntegrityError:  # a concurrent double click created it first
            db.rollback()
            alert = db.query(Alert).filter(Alert.id == alert_id).with_for_update().first()
    if alert is None or alert.student_id != student.id or alert.course_id != course.id or alert.triggered_by != "lecturer":
        raise HTTPException(409, "This warning identifier belongs to a different warning.")
    if alert.delivery_status == "accepted":
        db.rollback()
        return _alert_result(alert)
    attempted = alert.attempted_at
    if alert.delivery_status == "pending" and attempted and (utcnow() - attempted).total_seconds() < 30:
        db.rollback()
        raise HTTPException(409, "This warning is already being sent. Wait a moment before retrying.")
    alert.delivery_status, alert.attempted_at, alert.failure_code = "pending", utcnow(), None
    db.commit()  # the network call below runs without any database lock

    try:
        message_id = resend_mail.send(address, f"Attendance warning: {course.course_code}", alert.email_body,
                                      f"attendance-warning-{alert.id}")
    except resend_mail.EmailError as error:
        alert.delivery_status, alert.failure_code = "failed", error.code
        db.commit()
        raise HTTPException(error.status, _ALERT_FAILURES.get(error.code, "The warning could not be sent."))
    alert.delivery_status, alert.provider_message_id, alert.failure_code, alert.sent_at = "accepted", message_id, None, utcnow()
    db.commit()
    return _alert_result(alert)


@router.get("/me/timetable")
def get_lecturer_timetable(semester_id: Optional[UUID] = Query(None), db: Session = Depends(get_db),
                          current_user: User = Depends(require_lecturer), on_date: date | None = None):
    # Find the lecturer profile
    lecturer = require_own_profile(db, Lecturer, current_user.id, "Lecturer")
        
    # Get all courses where this lecturer is primary OR has staff assignments
    assigned_assignments = db.query(CourseStaffAssignment).filter(CourseStaffAssignment.lecturer_id == lecturer.id).all()
    course_query = db.query(Course).filter(Course.id.in_(my_course_ids(db, lecturer.id)))
    if semester_id:
        # The web timetable asks for one semester: it must be in this lecturer's scope and current, or nothing is returned.
        course_query = course_query.filter(Course.semester_id == timetable_access.require_viewable_semester(db, current_user, str(semester_id)).id)
    # With no semester requested (the mobile app) only current-semester schedules come back; an upcoming or ended one never does.
    courses = [c for c in course_query.all() if timetable_access.schedule_viewable(c)]

    # Batch enrolled counts — single GROUP BY instead of one COUNT per course
    timetable_course_ids = [c.id for c in courses]
    timetable_enrol_counts = dict(
        db.query(Enrolment.course_id, func.count(Enrolment.id))
        .filter(Enrolment.course_id.in_(timetable_course_ids))
        .group_by(Enrolment.course_id)
        .all()
    )

    # Calculate deterministic clash-free schedules
    schedule_map = calculate_schedule(db, on_date=on_date)
    
    result = []
    for c in courses:
        enrolled_count = timetable_enrol_counts.get(c.id, 0)
        
        # 1. Lecture Slot
        is_primary = (c.lecturer_id == lecturer.id)
        assigned_as_lecturer = any(a.course_id == c.id and a.role == 'Lecturer' for a in assigned_assignments)
        
        if is_primary or assigned_as_lecturer:
            lect_slot = schedule_map.get(f"Lecture-{c.id}")
            if lect_slot:
                # "id" is the meeting_key, matching schedule_map. See the same
                # note in routers/students.py — course ids are UUID strings, so
                # arithmetic on them is either a TypeError or a junk string.
                result.append({
                    "id": f"Lecture-{c.id}",
                    "course_id": c.id,
                    "course_code": c.course_code,
                    "course_name": c.course_name,
                    "schedule_day": lect_slot["day"],
                    "meeting_id": lect_slot.get("meeting_id"),
                    "schedule_start": lect_slot["start"],
                    "schedule_end": lect_slot["end"],
                    "schedule_room": lect_slot["room"],
                    "enrolled_students_count": enrolled_count,
                    "lecturer_id": c.lecturer_id,
                    "lecturer_name": lecturer.name,
                    "role": "Lecture"
                })
            
        # 2 & 3. Tutor / Practical assignments — one row PER GROUP. Each group meets at
        # its own time, so a staff member teaching two groups has two entries here.
        for role in ("Tutor", "Practical"):
            assign = next((a for a in assigned_assignments
                           if a.course_id == c.id and a.role == role), None)
            if not assign:
                continue
            for slot in slots_for_assignment(schedule_map, assign.id):
                result.append({
                    "id": meeting_key_for(role, c.id, assign.id, slot["class_group"]),
                    "course_id": c.id,
                    "course_code": c.course_code,
                    "course_name": c.course_name,
                    "class_group": slot["class_group"],
                    "schedule_day": slot["day"],
                    "meeting_id": slot.get("meeting_id"),
                    "schedule_start": slot["start"],
                    "schedule_end": slot["end"],
                    "schedule_room": slot["room"],
                    "enrolled_students_count": enrolled_count,
                    "lecturer_id": c.lecturer_id,
                    "lecturer_name": lecturer.name,
                    "role": role
                })


    from domain.semesters import semester_dict
    terms = {str(c.id): semester_dict(c.semester) if c.semester_id else None for c in courses}
    for entry in result:
        entry["semester"] = terms.get(str(entry.get("course_id")))
    return result


@router.get("/me/announcements", response_model=List[dict])
def get_my_announcements(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_lecturer),
):
    """Return published and targeted announcements for the authenticated staff member,
    ordered by priority (High -> Medium -> Low) and date.
    """
    return [announcement_dict(a) for a in _staff_visible_announcements(db, current_user)]


def _staff_visible_announcements(db: Session, current_user: User) -> list:
    """The notices this staff member may read: one rule for the list and for opening a notice's file."""
    lecturer = require_own_profile(db, Lecturer, current_user.id, "Lecturer")
    my_courses = db.query(Course).filter(
        Course.id.in_(my_course_ids(db, lecturer.id))
    ).all()
    return visible_announcements(
        db, "staff",
        {c.programme.code for c in my_courses
         if getattr(c, "programme", None) and c.programme.code},
        {c.course_code for c in my_courses if c.course_code},
    )


@router.get("/me/announcements/{announcement_id}/attachment")
def staff_announcement_attachment(announcement_id: str, db: Session = Depends(get_db), current_user: User = Depends(require_lecturer)):
    """The file of a notice this staff member can see (a notice they did not write too); anything they cannot see is a 404."""
    row = {str(a.id): a for a in _staff_visible_announcements(db, current_user)}.get(str(announcement_id))
    if not row:
        raise HTTPException(404, "Attachment not found")
    return attachment_response(row)


def _owned_announcement(db: Session, announcement_id: str, user_id: str) -> Announcement:
    row = db.query(Announcement).filter(Announcement.id == announcement_id,
        Announcement.creator_user_id == user_id).first()
    if not row:
        raise HTTPException(404, "Course notice not found")
    return row


def require_course_notice_publisher(
    db: Session = Depends(get_db), current_user: User = Depends(require_lecturer),
) -> Lecturer:
    # Any teaching staff account; what it may publish, and to whom, comes from its teaching assignments per course.
    if current_user.role != "lecturer":
        raise HTTPException(403, "Only teaching staff can manage course notices")
    return require_own_profile(db, Lecturer, current_user.id, "Staff")


def _enrolled_groups(db: Session, course_id: str) -> set:
    return {value for (value,) in db.query(Enrolment.class_group).filter(Enrolment.course_id == course_id).distinct().all() if value}


def _notice_course(db: Session, lecturer: Lecturer, course_id: str, target_group: str) -> Course:
    """The course, if this person may send a notice there to target_group: "all" needs a Lecture assignment in the course,
    a group needs a Lecture or an assignment for that group (current semester, active timetable only)."""
    every, taught = notice_audience(db, lecturer.id, course_id)
    if not every and not taught:
        raise HTTPException(403, "You have no teaching assignment in this course")
    course = db.get(Course, course_id)
    if not course:
        raise HTTPException(404, "Course not found")
    if target_group.lower() == "all":
        if not every:
            raise HTTPException(403, "Only a Lecture assignment covers every group; choose a group you teach")
    elif target_group not in _enrolled_groups(db, course.id):
        raise HTTPException(400, "Class group not found")
    elif not every and target_group not in taught:
        raise HTTPException(403, "You can only notify the groups you teach")
    return course


def _notify_course(db: Session, row: Announcement, course: Course) -> int:
    if row.publish_start and row.publish_start > utcnow():
        return 0
    query = db.query(Enrolment, Student).join(Student, Student.id == Enrolment.student_id).filter(Enrolment.course_id == course.id)
    if row.target_group and row.target_group.lower() != "all":
        query = query.filter(Enrolment.class_group == row.target_group)
    recipient_ids = {student.user_id for _enrolment, student in query.all() if student.user_id}
    for user_id in recipient_ids:
        add_notification(db, user_id, "course_announcement", row.title,
            f"{course.course_code}: {row.content[:180]}", f"announcement:{row.id}",
            {"announcement_id": row.id, "course_id": course.id, "course_code": course.course_code})
    return len(recipient_ids)


@router.get("/me/course-announcements")
def list_course_announcements(db: Session = Depends(get_db), current_user: User = Depends(require_lecturer)):
    return [announcement_dict(row) for row in db.query(Announcement).filter(
        Announcement.creator_user_id == current_user.id).order_by(Announcement.created_at.desc()).all()]


@router.get("/me/course-announcement-options")
def course_announcement_options(db: Session = Depends(get_db), lecturer: Lecturer = Depends(require_course_notice_publisher)):
    ids = risk_course_ids(db, lecturer.id)
    courses = db.query(Course).filter(Course.id.in_(ids)).order_by(Course.course_code).all() if ids else []
    result = []
    for course in courses:
        every, taught = notice_audience(db, lecturer.id, course.id)
        groups = sorted(group for group in _enrolled_groups(db, course.id) if every or group in taught)
        if every or groups:
            result.append({"id": course.id, "course_code": course.course_code, "course_name": course.course_name,
                           "groups": groups, "all_groups": every})
    return result


@router.get("/me/enrolments")
def get_lecturer_enrolments(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_lecturer),
):
    """Return only enrolments in the current lecturer's teaching groups (a Lecture covers every group) in the current semester."""
    require_own_profile(db, Lecturer, current_user.id, "Lecturer")
    rows = (
        scoped_enrolments(db, current_user).with_entities(Enrolment, Student, Course)
        .join(Student, Student.id == Enrolment.student_id)
        .join(Course, Course.id == Enrolment.course_id)
        .all()
    )
    return [
        {
            "id": enrolment.id,
            "student_id": enrolment.student_id,
            "student_name": student.name,
            "student_code": student.student_code,
            "course_id": enrolment.course_id,
            "course_code": course.course_code,
            "course_name": course.course_name,
            "semester": enrolment.semester,
            "class_group": enrolment.class_group,
        }
        for enrolment, student, course in rows
    ]


@router.get("/me/dashboard-summary")
def get_lecturer_dashboard_summary(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_lecturer),
):
    """Database-backed profile and counters for the authenticated lecturer dashboard."""
    lecturer = require_own_profile(db, Lecturer, current_user.id, "Lecturer")
    course_ids = timetable_access.teaching_course_ids(db, lecturer.id)

    # Unique students in this lecturer's read scope (CM-7 Option A), the same scope Analytics and At-Risk use.
    total_enrolled = (
        scoped_enrolments(db, current_user)
        .filter(Enrolment.course_id.in_(course_ids))
        .with_entities(func.count(func.distinct(Enrolment.student_id)))
        .scalar()
        or 0
    )
    open_sessions = (
        db.query(ClassSession)
        .filter(
            ClassSession.course_id.in_(course_ids),
            ClassSession.is_open.is_(True),
        )
        .all()
    )
    now_utc = utcnow()
    timetable_slots = list(calculate_schedule(db).values()) if open_sessions else []
    active_sessions = sum(
        1
        for session in open_sessions
        if now_utc <= session_end_utc(
            session,
            [
                slot for slot in timetable_slots
                if slot["course_id"] == session.course_id
                and (
                    (session.class_group == "All" and slot["role"] == "Lecture")
                    or (
                        session.class_group != "All"
                        and slot["class_group"] == session.class_group
                    )
                )
            ],
        )
    )

    assignment_ids = [
        assignment_id
        for assignment_id, in db.query(CourseStaffAssignment.id)
        .filter(CourseStaffAssignment.lecturer_id == lecturer.id)
        .all()
    ]
    primary_course_ids = [
        course_id
        for course_id, in db.query(Course.id)
        .filter(Course.lecturer_id == lecturer.id)
        .all()
    ]
    roster_classes = (
        db.query(func.count(func.distinct(ClassMeeting.id)))
        .filter(
            ClassMeeting.course_id.in_(course_ids),
            (ClassMeeting.lecturer_id == lecturer.id)
            | (ClassMeeting.assignment_id.in_(assignment_ids))
            | (
                (ClassMeeting.role == "Lecture")
                & (ClassMeeting.course_id.in_(primary_course_ids))
            )
        )
        .scalar()
        or 0
    )

    return {
        "profile": {
            "name": lecturer.name,
            "staff_id": lecturer.staff_id,
            "email": current_user.email,
            "role": lecturer.role or "Staff",
            "avatar_url": current_user.avatar_url,
            "joined_at": iso_utc(current_user.created_at),
        },
        "total_enrolled": int(total_enrolled),
        "active_sessions": int(active_sessions),
        "my_courses": len(course_ids),
        "roster_classes": int(roster_classes),
    }


@router.post("/me/course-announcements", status_code=201)
def create_course_announcement(
    course_id: str = Form(...), target_group: str = Form("all"), title: str = Form(...),
    content: str = Form(...), priority: str = Form("Medium"), publish_start: Optional[datetime] = Form(None),
    publish_end: Optional[datetime] = Form(None), external_link: Optional[str] = Form(None),
    attachment: Optional[UploadFile] = File(None), db: Session = Depends(get_db),
    current_user: User = Depends(require_lecturer),
    lecturer: Lecturer = Depends(require_course_notice_publisher),
):
    publish_start, publish_end = _naive_utc(publish_start), _naive_utc(publish_end)
    course = _notice_course(db, lecturer, course_id, target_group)
    clean_title, clean_content = title.strip(), content.strip()
    if not clean_title or not clean_content:
        raise HTTPException(400, "Title and message are required")
    if publish_start and publish_end and publish_end <= publish_start:
        raise HTTPException(400, "Expiry must be after publish time")
    row = Announcement(title=clean_title, content=clean_content, faculty="Course", department="Academic",
        priority=priority if priority in {"High", "Medium", "Low"} else "Medium",
        publisher=lecturer.name, publish_start=publish_start, publish_end=publish_end,
        target_scope="course", target_role="students", target_course_code=course.course_code,
        target_audience=STAFF_COURSE_NOTICE,
        target_group=target_group, creator_user_id=current_user.id, external_link=(external_link or "").strip() or None)
    if attachment:
        mime_type = (attachment.content_type or "").lower()
        if mime_type not in ALLOWED_TYPES:
            raise HTTPException(415, "Use PDF, PNG, JPG, DOC, or DOCX")
        data = attachment.file.read(5 * 1024 * 1024 + 1)
        if not data or len(data) > 5 * 1024 * 1024:
            raise HTTPException(413, "File must be under 5 MB")
        path = f"{current_user.id}/{uuid.uuid4().hex}/{os.path.basename(attachment.filename or 'attachment')}"
        try:
            upload_announcement_file(path, data, mime_type)
        except Exception as exc:
            raise HTTPException(503, "File upload failed") from exc
        row.attachment_path, row.attachment_name = path, os.path.basename(attachment.filename or "attachment")
        row.attachment_mime_type, row.attachment_size = mime_type, len(data)
    db.add(row)
    db.flush()
    recipient_count = _notify_course(db, row, course)
    db.commit()
    db.refresh(row)
    result = announcement_dict(row)
    result["recipient_count"] = recipient_count
    return result


@router.delete("/me/course-announcements/{announcement_id}")
def delete_course_announcement(announcement_id: str, db: Session = Depends(get_db), current_user: User = Depends(require_lecturer), publisher: Lecturer = Depends(require_course_notice_publisher)):
    row = _owned_announcement(db, announcement_id, current_user.id)
    db.delete(row)
    db.commit()
    return {"message": "Course notice deleted"}


@router.put("/me/course-announcements/{announcement_id}")
def update_course_announcement(
    announcement_id: str, course_id: str = Form(...), target_group: str = Form("all"),
    title: str = Form(...), content: str = Form(...), priority: str = Form("Medium"),
    publish_start: Optional[datetime] = Form(None), publish_end: Optional[datetime] = Form(None),
    external_link: Optional[str] = Form(None), attachment: Optional[UploadFile] = File(None),
    db: Session = Depends(get_db), current_user: User = Depends(require_lecturer),
    lecturer: Lecturer = Depends(require_course_notice_publisher),
):
    publish_start, publish_end = _naive_utc(publish_start), _naive_utc(publish_end)
    row = _owned_announcement(db, announcement_id, current_user.id)
    course = _notice_course(db, lecturer, course_id, target_group)
    original_group = row.target_group or "all"
    if (course.course_code.upper() != (row.target_course_code or "").upper()
            or (target_group != original_group and not (target_group.lower() == original_group.lower() == "all"))):
        raise HTTPException(403, "The original course and audience cannot be changed")
    if not title.strip() or not content.strip():
        raise HTTPException(400, "Title and message are required")
    if publish_start and publish_end and publish_end <= publish_start:
        raise HTTPException(400, "Expiry must be after publish time")
    row.title, row.content = title.strip(), content.strip()
    row.priority = priority if priority in {"High", "Medium", "Low"} else "Medium"
    row.publish_start, row.publish_end = publish_start, publish_end
    row.external_link = (external_link or "").strip() or None
    if attachment:
        mime_type = (attachment.content_type or "").lower()
        if mime_type not in ALLOWED_TYPES:
            raise HTTPException(415, "Use PDF, PNG, JPG, DOC, or DOCX")
        data = attachment.file.read(5 * 1024 * 1024 + 1)
        if not data or len(data) > 5 * 1024 * 1024:
            raise HTTPException(413, "File must be under 5 MB")
        path = f"{current_user.id}/{uuid.uuid4().hex}/{os.path.basename(attachment.filename or 'attachment')}"
        try:
            upload_announcement_file(path, data, mime_type)
        except Exception as exc:
            raise HTTPException(503, "File upload failed") from exc
        row.attachment_path, row.attachment_name = path, os.path.basename(attachment.filename or "attachment")
        row.attachment_mime_type, row.attachment_size = mime_type, len(data)
    # Existing inbox deliveries are evidence for CN-7. Keep their original rows and read state.
    recipient_count = _notify_course(db, row, course)
    db.commit()
    db.refresh(row)
    result = announcement_dict(row)
    result["recipient_count"] = recipient_count
    return result


@router.get("/me/course-announcements/{announcement_id}/attachment")
def lecturer_announcement_attachment(announcement_id: str, db: Session = Depends(get_db), current_user: User = Depends(require_lecturer)):
    return attachment_response(_owned_announcement(db, announcement_id, current_user.id))
