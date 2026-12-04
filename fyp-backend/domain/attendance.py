"""Single source of truth for attendance-rate computation.

Both the student's "my attendance" view (routers/student_self.py) and the
lecturer/admin risk model (routers/analytics.py) MUST report the same number
for the same (student, course). To guarantee that, they share the two pure
helpers below instead of each rolling their own loop.

Policy (must stay in sync across both consumers):
  - Only CLOSED sessions count (is_open == False) — a session still open today
    is not yet "held".
  - A session counts toward the student if it is the whole-class "All" group or
    the student's own class_group.
  - "present" (face check-in) AND "leave" (approved medical leave) both count as
    attended. Only "absent" (or no record) counts against the student.
  - The rate is HOURS-WEIGHTED: each session's weight is its contact hours
    (closed_at - opened_at, clamped), not a flat 1 per session.
"""
from fastapi import HTTPException

from ml.features import compute_features

APPROVED_LEAVE_STATUSES = ("leave", "mc_approved")
CREDITED_STATUSES = ("present", *APPROVED_LEAVE_STATUSES)


def attendance_status(status):
    return "leave" if status == "mc_approved" else status


def require_editable_class(session):
    """Manual attendance changes (staff and admin) only for a class that is open or has been held."""
    if session.status not in ("open", "completed"):
        raise HTTPException(409, "Attendance can only be changed for an open or completed class")


def preserve_approved_leave(record):
    if record and record.status in APPROVED_LEAVE_STATUSES:
        raise HTTPException(409, "This attendance record is covered by approved medical leave")
from db.models import AttendanceRecord, ClassSession, Enrolment


def lock_attendance_class(db, session_id):
    """Lock the class before reading attendance, including when a student has no record yet."""
    # FOR NO KEY UPDATE serializes writers while allowing foreign-key checks.
    return db.query(ClassSession).filter_by(id=session_id).populate_existing().with_for_update(key_share=True).first()


def require_no_attendance_history(db, enrol, course_code):
    completed = db.query(ClassSession.id).filter(
        ClassSession.course_id == enrol.course_id, ClassSession.status == "completed",
        ClassSession.class_group.in_(["All", enrol.class_group])).first()
    recorded = db.query(AttendanceRecord.id).join(ClassSession).filter(
        ClassSession.course_id == enrol.course_id, AttendanceRecord.student_id == enrol.student_id).first()
    if completed or recorded:
        raise HTTPException(409, f"{course_code}: this student has a completed class or an attendance record. Their enrolment and group must be kept.")


def require_session_enrolment(db, session, student_id, status_code: int = 400):
    """Return the student's enrolment for this session's course, or raise.

    A session belongs to a course and (unless it is the whole-class "All" group) to one
    class group, so anyone appearing in its register must be enrolled on that course and
    in that group. Both override endpoints and the student's own check-in go through
    here: a mistyped student_id would otherwise fabricate a record for someone who never
    took the class, and that record feeds attendance rates and the risk model.

    status_code exists because the same rule is a 403 when you are the student being
    refused, and a 400 when you are staff supplying a bad id.
    """
    enrolment = db.query(Enrolment).filter(
        Enrolment.student_id == student_id,
        Enrolment.course_id == session.course_id,
    ).with_for_update(read=True).first()
    if not enrolment:
        raise HTTPException(status_code=status_code,
                            detail="That student is not enrolled in this course")
    if session.class_group != "All" and session.class_group != enrolment.class_group:
        raise HTTPException(
            status_code=status_code,
            detail=f"That student is in group '{enrolment.class_group}', "
                   f"not this session's group '{session.class_group}'",
        )
    return enrolment


def class_counts_toward_attendance(session) -> bool:
    """Only a class that was actually held belongs in the denominator."""
    return getattr(session, "status", "completed") == "completed"


def session_hours(opened_at, closed_at, *, scheduled_start=None, scheduled_end=None) -> float:
    """Contact hours for one closed session, clamped to a sane range.
    Falls back to 2.0h when either timestamp is missing."""
    start = scheduled_start or opened_at
    end = scheduled_end or closed_at
    if start and end:
        return max(0.5, min(6.0, (end - start).total_seconds() / 3600.0))
    return 2.0


def effective_planned_hours(planned_hours, classes):
    """Remove cancelled contact hours; add them back only via a held replacement."""
    if planned_hours is None:
        return None
    total = float(planned_hours)
    for item in classes:
        hours = session_hours(
            None, None,
            scheduled_start=getattr(item, "scheduled_start", None),
            scheduled_end=getattr(item, "scheduled_end", None),
        )
        if item.status == "cancelled" and not item.replacement_for_session_id:
            total -= hours
        elif item.status == "completed" and item.replacement_for_session_id:
            total += hours
    return max(0.0, total)


def build_attendance_sequence(course_sessions, present_set, student_id, class_group):
    """Turn a course's closed sessions into a chronological (sequence, hours)
    pair for one student.

    course_sessions: list of (session_id, group, hours) ordered oldest-first.
    present_set:     set of (student_id, session_id) counted as attended.
    Returns (sequence, hours) where sequence[i] is 1 (attended) or 0 (absent).
    """
    sequence, hours = [], []
    for sess_id, group, hrs in course_sessions:
        if group == "All" or group == class_group:
            sequence.append(1 if (student_id, sess_id) in present_set else 0)
            hours.append(hrs)
    return sequence, hours


def completed_class_count(course_sessions, present_set, student_id, class_group) -> int:
    """How many held classes the rate below is made of. 0 means no class has been held, where the rate is the placeholder 100.0 and clients show "no data"."""
    return len(build_attendance_sequence(course_sessions, present_set, student_id, class_group)[0])


def attendance_rate_percent(course_sessions, present_set, student_id, class_group) -> float:
    """Hours-weighted attendance rate as a 0-100 percentage, using the exact
    same code path as the risk model. Returns 100.0 when nothing is held yet."""
    sequence, hours = build_attendance_sequence(course_sessions, present_set, student_id, class_group)
    if not sequence:
        return 100.0
    return round(compute_features(sequence, hours)["attendance_rate"] * 100.0, 1)
