"""Semester setup (Academic Model V2): teaching cells, readiness, the start-date freeze and the setup view.

class_meetings IS the teaching allocation: one row per course + class type + group (a Lecture is the whole course), and a row
exists only with a teacher. course_staff_assignments and courses.lecturer_id are re-derived from those rows, because they drive
my_course_ids. Readiness is computed live while a semester is upcoming and frozen at its start date into
academic_semesters.operational (D-1): TRUE runs, FALSE never runs, NULL fails closed.
"""
import logging
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import update
from sqlalchemy.orm import Session, joinedload

from db.models import (AcademicSemester, ClassMeeting, ClassSession, Course, CourseStaffAssignment, Enrolment, Lecturer, Student)
from domain.audit import log_admin_action, log_audit_event
from domain.programme_groups import (CAPACITY, group_order, locked_semester, memberships, semester_courses, semester_groups,
                                     valid_group)
from domain.scheduler import meeting_clashes, meeting_key_for, pick_slot_for_new
from domain.semesters import require_setup_open, run_transaction, scheduling_lock, semester_dict, upcoming
from utils.timeutil import campus_now

logger = logging.getLogger(__name__)

ROLES = ("Lecture", "Tutor", "Practical")
STAFF_ROLE = {"Lecture": "Lecturer", "Tutor": "Tutor", "Practical": "Practical"}
LABEL = {"Lecture": "Lecture", "Tutor": "Tutorial", "Practical": "Practical"}


def active_classes(db: Session, course_ids) -> list:
    ids = list(course_ids)
    if not ids:
        return []
    return (db.query(ClassMeeting).options(joinedload(ClassMeeting.course), joinedload(ClassMeeting.lecturer))
            .filter(ClassMeeting.course_id.in_(ids), ClassMeeting.retire_on.is_(None)).all())


def rederive_staff(db: Session, course) -> None:
    """Staff rows and courses.lecturer_id follow the course's classes. A staff row still referenced by any class (an old
    retired one included) is kept, because deleting it would cascade into that class."""
    classes = [m for m in active_classes(db, [course.id]) if m.lecturer_id]
    wanted = {(m.lecturer_id, STAFF_ROLE[m.role]) for m in classes}
    rows = {(a.lecturer_id, a.role): a for a in db.query(CourseStaffAssignment).filter_by(course_id=course.id).all()}
    for lecturer_id, role in wanted - rows.keys():
        row = CourseStaffAssignment(course_id=course.id, lecturer_id=lecturer_id, role=role)
        db.add(row)
        rows[(lecturer_id, role)] = row
    db.flush()
    for meeting in classes:
        if meeting.role == "Lecture":
            assignment_id = None
        else:
            assignment_id = rows[(meeting.lecturer_id, meeting.role)].id
        key = meeting_key_for(meeting.role, course.id, assignment_id, meeting.class_group)
        if (meeting.assignment_id, meeting.meeting_key) != (assignment_id, key):
            meeting.assignment_id, meeting.meeting_key = assignment_id, key
    db.flush()
    referenced = {a for (a,) in db.query(ClassMeeting.assignment_id).filter(ClassMeeting.course_id == course.id,
                                                                             ClassMeeting.assignment_id.isnot(None))}
    for key, row in rows.items():
        if key not in wanted and row.id not in referenced:
            db.delete(row)
    lecture = next((m for m in classes if m.role == "Lecture"), None)
    course.lecturer_id = lecture.lecturer_id if lecture else None
    db.flush()


def cell(meeting) -> dict | None:
    if meeting is None:
        return None
    return {"meeting_id": meeting.id, "course_id": meeting.course_id, "role": meeting.role, "class_group": meeting.class_group,
            "lecturer_id": meeting.lecturer_id, "lecturer_name": meeting.lecturer.name if meeting.lecturer else None,
            "day": meeting.day, "start": meeting.start, "end": meeting.end, "room": meeting.room}


def _class_for(db: Session, course_id, role, group):
    query = db.query(ClassMeeting).filter(ClassMeeting.course_id == course_id, ClassMeeting.role == role,
                                          ClassMeeting.retire_on.is_(None))
    query = query.filter(ClassMeeting.class_group.is_(None) if group is None else ClassMeeting.class_group == group)
    return query.with_for_update().first()


def _delete_class(db: Session, meeting) -> None:
    if db.query(ClassSession.id).filter(ClassSession.meeting_id == meeting.id).first():
        raise HTTPException(409, "This class already has a session, so it is kept.")
    db.delete(meeting)
    db.flush()


def set_class_teacher(db: Session, user, semester_id, course_id, role, class_group, lecturer_id) -> dict:
    """One teaching cell -> a teacher or none (AC-08/09). A new class is auto-placed in a clash-free slot; a changed teacher keeps
    the class (and its id) at its slot only if the new teacher is free then; clearing deletes the class. Lock + scheduling lock."""
    if role not in ROLES:
        raise HTTPException(400, "Class type must be Lecture, Tutor or Practical.")
    if role == "Lecture":
        if class_group:
            raise HTTPException(400, "A Lecture is for the whole course, so it has no group.")
        group = None
    else:
        group = valid_group(class_group)

    def work():
        scheduling_lock(db)
        semester = locked_semester(db, semester_id)
        require_setup_open(semester)
        course = db.query(Course).filter(Course.id == str(course_id)).with_for_update().populate_existing().first()
        if course is None or course.semester_id != semester.id:
            raise HTTPException(404, f"That course is not in {semester.name}.")
        if group is not None and group not in semester_groups(db, semester):
            raise HTTPException(400, f"{semester.name} has no group {group}.")
        teacher = db.get(Lecturer, str(lecturer_id)) if lecturer_id else None
        if lecturer_id and teacher is None:
            raise HTTPException(400, "Selected staff member does not exist.")
        meeting = _class_for(db, course.id, role, group)
        what = f"{course.course_code} {LABEL[role]}{' ' + group if group else ''}"
        if teacher is None:
            if meeting is None:
                return {"class": None, "changed": False}
            _delete_class(db, meeting)
            meeting, detail = None, f"Cleared {what}"
        elif meeting is not None:
            if meeting.lecturer_id == teacher.id:
                return {"class": cell(meeting), "changed": False}
            busy = meeting_clashes(db, meeting, teacher.id, kinds=("teacher",))
            if busy:
                raise HTTPException(409, f"{teacher.name} is not free at {meeting.day} {meeting.start}-{meeting.end}: {busy[0][1]}")
            meeting.lecturer_id = teacher.id
            detail = f"{what} -> {teacher.name}"
        else:
            try:
                slot = pick_slot_for_new(db, course.id, teacher.id, role, group)
            except ValueError as error:
                raise HTTPException(409, str(error)) from error
            meeting = ClassMeeting(meeting_key=f"new-{uuid4()}", course_id=course.id, role=role, class_group=group,
                                   lecturer_id=teacher.id, **slot)
            db.add(meeting)
            detail = f"{what} -> {teacher.name}, {slot['day']} {slot['start']}-{slot['end']} in {slot['room']}"
        db.flush()
        rederive_staff(db, course)
        if meeting is not None:
            db.refresh(meeting)
        log_admin_action(db, user, "SET_CLASS_TEACHER", f"{semester.name}: {detail}", commit=False)
        return {"class": cell(meeting), "changed": True}
    return run_transaction(db, work)


def clear_class(db: Session, user, meeting_id) -> dict:
    """DELETE /admin/timetable/{meeting}: the same as clearing the class's teaching cell."""
    meeting = db.get(ClassMeeting, str(meeting_id))
    if meeting is None:
        raise HTTPException(404, "Timetable slot not found")
    course = meeting.course
    if course is None or not course.semester_id:
        def work():
            row = db.query(ClassMeeting).filter_by(id=meeting.id).with_for_update().first()
            _delete_class(db, row)
            if course is not None:
                rederive_staff(db, course)
            log_admin_action(db, user, "DELETE_TIMETABLE", f"Removed {row.role} of a course without semester", commit=False)
            return {"class": None, "changed": True}
        return run_transaction(db, work)
    return set_class_teacher(db, user, course.semester_id, course.id, meeting.role, meeting.class_group, None)


def _issue(code, message):
    return {"code": code, "message": message}


def readiness(db: Session, semester) -> dict:
    """R1-R8 fail readiness; I1/I2 are information only (D-2). Lecture, Tutorial and Practical are each optional; a Lecture covers
    every group; a Tutorial or Practical must cover every configured group, empty ones included."""
    courses = semester_courses(db, semester)
    groups = semester_groups(db, semester)
    members = memberships(db, semester)
    classes = active_classes(db, [c.id for c in courses])
    issues, info = [], []
    if not courses:
        issues.append(_issue("R1", "The semester has no course."))
    if not groups:
        issues.append(_issue("R2", "The semester has no group."))
    for course in courses:
        own = [m for m in classes if m.course_id == course.id]
        if not own:
            issues.append(_issue("R3", f"{course.course_code} has no class."))
        for role in ("Tutor", "Practical"):
            covered = {m.class_group for m in own if m.role == role}
            missing = [g for g in groups if g not in covered]
            if covered and missing:
                issues.append(_issue("R4", f"{course.course_code} has a {LABEL[role]} but not for {', '.join(missing)}."))
    for meeting in classes:
        if not meeting.lecturer_id:
            issues.append(_issue("R5", f"{meeting.course.course_code} {LABEL[meeting.role]}{' ' + meeting.class_group if meeting.class_group else ''} has no teacher."))
    # ponytail: "enrolment group = member group" has no DB rule; sync_enrolments keeps it and R6 (plus invariant I-1 in tests) checks it.
    enrolled = {(e.student_id, e.course_id): e.class_group for e in db.query(Enrolment).filter(
        Enrolment.course_id.in_([c.id for c in courses])).all()} if courses else {}
    # Existence first, then group: a missing row must not compare equal to a NULL group.
    wrong = sum(1 for sid, group in members.items() for c in courses if (sid, c.id) not in enrolled or enrolled[(sid, c.id)] != group)
    wrong += sum(1 for (sid, _), group in enrolled.items() if sid not in members or members[sid] != group)
    if wrong:
        issues.append(_issue("R6", f"{wrong} enrolment(s) are out of step with group membership."))
    counts = {g: sum(1 for v in members.values() if v == g) for g in groups}
    for group, count in counts.items():
        if count > CAPACITY:
            issues.append(_issue("R7", f"{group} has {count} students (more than {CAPACITY})."))
    seen = set()
    for meeting in classes:
        for kind, message, other_id in meeting_clashes(db, meeting):
            pair = (frozenset((meeting.id, other_id)), kind)
            if pair not in seen:
                seen.add(pair)
                issues.append(_issue("R8", f"{meeting.course.course_code} {LABEL[meeting.role]}{' ' + meeting.class_group if meeting.class_group else ''}: {message}"))
    for group in groups:
        if not counts.get(group):
            info.append(_issue("I1", f"{group} has no students."))
    unplaced = db.query(Student.id).filter(Student.programme_id == semester.programme_id,
                                           Student.id.notin_(list(members)) if members else Student.id.isnot(None)).count()
    if unplaced:
        info.append(_issue("I2", f"{unplaced} student(s) of this programme have no group."))
    return {"ready": not issues, "issues": issues, "info": info}


def semester_clashes(db: Session, semester) -> list:
    """Teacher and room clashes of every class of the semester at its stored slot, against every semester overlapping its
    (possibly just changed) dates. Group clashes stay inside the semester, so a date change cannot create one (§5.4)."""
    courses = semester_courses(db, semester)
    found = []
    for meeting in active_classes(db, [c.id for c in courses]):
        for _, message, _ in meeting_clashes(db, meeting, kinds=("room", "teacher")):
            found.append(f"{meeting.course.course_code} {LABEL[meeting.role]}{' ' + meeting.class_group if meeting.class_group else ''}: {message}")
    return found


def setup_state(db: Session, semester) -> dict:
    """The badge on a semester card: ready / incomplete (n to finish) while upcoming; running / not_running once started."""
    if upcoming(semester):
        result = readiness(db, semester)
        return {"state": "ready" if result["ready"] else "incomplete", "to_finish": len(result["issues"])}
    return {"state": "running" if semester.operational is True else "not_running", "to_finish": None}


def setup_view(db: Session, semester) -> dict:
    """R2: courses with their classes, groups with counts, and readiness in one read."""
    courses = semester_courses(db, semester)
    classes = active_classes(db, [c.id for c in courses])
    members = memberships(db, semester)
    groups = semester_groups(db, semester)
    order = {"Lecture": 0, "Tutor": 1, "Practical": 2}
    return {**semester_dict(semester), "read_only": not upcoming(semester),
            "groups": [{"group": g, "count": sum(1 for v in members.values() if v == g)} for g in groups],
            "courses": [{"id": c.id, "course_code": c.course_code, "course_name": c.course_name,
                         "classes": [cell(m) for m in sorted((m for m in classes if m.course_id == c.id),
                                                             key=lambda m: (order[m.role], group_order(m.class_group or "")))]}
                        for c in courses],
            "readiness": readiness(db, semester), "setup": setup_state(db, semester)}


def freeze_started_semesters(db: Session | None = None) -> int:
    """D-1: store readiness into `operational` for every semester whose start date has come and that is not frozen yet.
    Each semester in its own transaction, under its programme lock, and only WHERE operational IS NULL, so a value is written
    once and never changed (TRUE is never reset by any path). Config is locked from the start date, so it cannot go stale."""
    if db is None:
        from db.database import SessionLocal
        with SessionLocal() as own:
            return freeze_started_semesters(own)
    today = campus_now().date()
    due = [sid for (sid,) in db.query(AcademicSemester.id).filter(AcademicSemester.start_date <= today,
                                                                  AcademicSemester.operational.is_(None)).all()]
    frozen = 0
    for semester_id in due:
        try:
            semester = locked_semester(db, semester_id)
            if semester.operational is not None or semester.start_date > today:
                db.rollback()
                continue
            result = readiness(db, semester)
            written = db.execute(update(AcademicSemester).where(AcademicSemester.id == semester.id, AcademicSemester.operational.is_(None))
                                 .values(operational=result["ready"])).rowcount
            if written:
                log_audit_event(db, user_name="System", user_role="system", category="admin", action="FREEZE_SEMESTER",
                                details=f"{semester.name}: {'running' if result['ready'] else 'not running; ' + '; '.join(i['code'] + ' ' + i['message'] for i in result['issues'])}",
                                commit=False)
            db.commit()
            db.expire_all()
            frozen += written
        except Exception:
            db.rollback()
            logger.exception("Could not freeze semester %s; it stays closed until the next run", semester_id)
    return frozen
