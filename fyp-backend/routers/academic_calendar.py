"""Admin calendar settings and role-scoped read-only timetable metadata."""
from datetime import date
from uuid import UUID

from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field, model_validator
from sqlalchemy.orm import Session, joinedload

from db.database import get_db
from db.models import (AcademicSemester, AttendanceRequest, Course, Enrolment, Lecturer, Programme, SemesterGroupMember, Student,
                       User)
from domain import academic_setup, programme_groups, timetable_access
from domain.audit import log_audit_event
from domain.semesters import (lock_programme, require_setup_open, require_start_from_tomorrow, run_transaction, scheduling_lock,
                              semester_dict, semester_end, upcoming)
from utils.db_helpers import my_course_ids, require_own_profile
from utils.security import get_current_user, require_admin
from utils.timeutil import iso_utc, utcnow

router = APIRouter(tags=["Academic Calendar"])


class SemesterWrite(BaseModel):
    """Create or edit a semester. The end date is always derived from the type (long 14 weeks, short 7 weeks)."""
    programme_id: UUID
    name: str = Field(min_length=1, max_length=255)
    start_date: date
    semester_type: Literal["long", "short"]
    course_ids: list[UUID] = Field(default_factory=list, max_length=500)

    @model_validator(mode="after")
    def valid_name(self):
        self.name = self.name.strip()
        if not self.name:
            raise ValueError("Provide a semester name")
        return self

    @property
    def end_date(self):
        return semester_end(self.start_date, self.semester_type)


@router.get("/academic-calendar")
def read_calendar(db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    query = db.query(Course)
    if current_user.role == "student":
        student = require_own_profile(db, Student, current_user.id, "Student")
        query = query.join(Enrolment).filter(Enrolment.student_id == student.id)
    elif current_user.role == "lecturer":
        lecturer = require_own_profile(db, Lecturer, current_user.id, "Lecturer")
        query = query.filter(Course.id.in_(my_course_ids(db, lecturer.id)))
    elif current_user.role != "admin":
        raise HTTPException(403, "Not authorized to view academic calendar")
    return {"server_time": iso_utc(utcnow()), "timezone": "Asia/Kuala_Lumpur", "courses": [
        {"course_id": c.id, "course_code": c.course_code, "semester": semester_dict(c.semester) if c.semester_id else None,
         "programme": {"code": c.programme.code, "name": c.programme.name} if c.programme else None}
        for c in query.options(joinedload(Course.semester), joinedload(Course.programme)).all()]}


@router.get("/timetable/semesters")
def list_timetable_semesters(programme_id: Optional[UUID] = Query(None), course_id: Optional[UUID] = Query(None),
                             db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    """The caller's own upcoming, current and previous semesters, each with whether its timetable may be opened and why not.

    An admin chooses a programme first and gets its semesters; with one of its courses as well, only that course's semester. Students and
    staff send no filter."""
    programme, course = timetable_access.scope_timetable(db, current_user, programme_id, course_id)
    return timetable_access.list_semesters(db, current_user, course, programme)


@router.get("/timetable/semesters/{semester_id}")
def open_timetable_semester(semester_id: UUID, programme_id: Optional[UUID] = Query(None), course_id: Optional[UUID] = Query(None),
                            db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    """Re-validates one semester: 404 outside the caller's scope (or, for an admin, not the chosen course's), 403 with the reason unless it is current."""
    programme, course = timetable_access.scope_timetable(db, current_user, programme_id, course_id)
    semester = timetable_access.require_viewable_semester(db, current_user, str(semester_id), course, programme)
    return timetable_access.semester_summary(db, current_user, semester, course, programme)


@router.get("/timetable/meetings/{meeting_id}/semester")
def semester_of_meeting(meeting_id: UUID, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    """Which semester a class belongs to (for notices), only for classes in the caller's own scope; its state says whether it may be opened."""
    row = timetable_access.meeting_semester(db, current_user, str(meeting_id))
    if row is None:
        raise HTTPException(404, "That class is not available to you.")
    return row


@router.get("/timetable/week-changes")
def timetable_week_changes(week_start: date, semester_id: UUID | None = None,
                           db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    """Dated exceptions starting in one Malaysia calendar week."""
    return timetable_access.week_changes(db, current_user, week_start, str(semester_id) if semester_id else None)


@router.get("/admin/semesters")
def list_semesters(db: Session = Depends(get_db), current_user: User = Depends(require_admin)):
    courses = db.query(Course.id, Course.semester_id).filter(Course.semester_id.isnot(None)).all()
    return [{**semester_dict(s), "course_ids": [cid for cid, sid in courses if sid == s.id], "setup": academic_setup.setup_state(db, s)}
            for s in db.query(AcademicSemester).order_by(AcademicSemester.start_date.desc()).all()]


def _require_no_overlap(db, programme_id, semester_id, start, end):
    if db.query(AcademicSemester.id).filter(AcademicSemester.programme_id == programme_id, AcademicSemester.id != semester_id,
                                            AcademicSemester.start_date <= end, AcademicSemester.end_date >= start).first():
        raise HTTPException(409, "Semester dates cannot overlap another semester in this programme")


def _require_no_clash(db, row):
    found = academic_setup.semester_clashes(db, row)
    if found:
        raise HTTPException(409, "Nothing was saved: with these dates " + ("these classes would clash: " if len(found) > 1 else "this class would clash: ")
                            + " | ".join(found[:10]) + (f" (and {len(found) - 10} more)" if len(found) > 10 else ""))


def _audit(db, user, action, details):
    log_audit_event(db, user_id=user.id, user_name=user.profile_name or user.email, user_role="admin", category="admin",
                    action=action, details=details, commit=False)


def _reschedule(db, user, row, body):
    """O-1: a semester frozen as not running (operational FALSE) that never had a class or attendance may move to new dates
    (start >= tomorrow), which reopens its setup. Only the dates and the long/short type may change in this call."""
    if row.operational is not False:
        raise HTTPException(409, f"{row.name} started on {row.start_date.isoformat()}, so its setup is locked."
                            + (" A semester that has run can never be rescheduled." if row.operational else ""))
    current = {c for (c,) in db.query(Course.id).filter(Course.semester_id == row.id)}
    if body.name != row.name or {str(v) for v in body.course_ids} != current:
        raise HTTPException(409, "Only the dates and the semester type can change when rescheduling a semester that did not run.")
    if programme_groups.course_history(db, current):
        raise HTTPException(409, f"{row.name} has classes or attendance history, so it cannot be rescheduled.")
    # Read under the programme lock save_semester holds; a programme transfer takes the same lock.
    members = db.query(SemesterGroupMember.student_id).filter(SemesterGroupMember.semester_id == row.id)
    students = members.union(db.query(Enrolment.student_id).filter(Enrolment.course_id.in_(current)))
    # A date-based request (NULL course) covers every course on its dates, so one inside the original dates is this semester's history.
    if db.query(AttendanceRequest.id).filter(AttendanceRequest.course_id.is_(None), AttendanceRequest.student_id.in_(students),
                                             AttendanceRequest.start_date <= row.end_date,
                                             AttendanceRequest.end_date >= row.start_date).first():
        raise HTTPException(409, f"A student of {row.name} has a request dated within {row.start_date.isoformat()} – "
                                 f"{row.end_date.isoformat()}, so it cannot be rescheduled.")
    moved = [code for (code,) in db.query(Student.student_code).filter(
        Student.id.in_(members), Student.programme_id.is_distinct_from(row.programme_id)).order_by(Student.student_code)]
    if moved:
        raise HTTPException(409, f"{', '.join(moved[:10])} {'is' if len(moved) == 1 else 'are'} no longer in this programme but "
                                 f"still in a group of {row.name}, so it cannot be rescheduled.")
    try:
        require_start_from_tomorrow(body.start_date)
    except HTTPException as error:   # T14b lists a start of today among the reschedule refusals (409)
        raise HTTPException(409, error.detail) from error
    _require_no_overlap(db, row.programme_id, row.id, body.start_date, body.end_date)
    before = semester_dict(row)
    row.start_date, row.end_date, row.operational = body.start_date, body.end_date, None
    db.flush()
    _require_no_clash(db, row)
    _audit(db, user, "RESCHEDULE_SEMESTER", f"before={before}; after={semester_dict(row)}")
    return {**semester_dict(row), "course_ids": sorted(current)}


def save_semester(db, user, body, semester_id=None):
    """Create or edit a semester (#7, #8). Edits are locked from the start date, except the O-1 reschedule. Scheduling lock first
    (a date change can create teacher and room clashes with other programmes), then the programme lock, then the row."""
    def work():
        scheduling_lock(db)
        programme = db.get(Programme, str(body.programme_id))
        if not programme:
            raise HTTPException(400, "Selected programme does not exist")
        lock_programme(db, programme.id)
        if semester_id:
            row = db.get(AcademicSemester, semester_id)
            if row is None:
                raise HTTPException(404, "Semester not found")
            db.refresh(row)
            if row.programme_id != programme.id:
                raise HTTPException(400, "A saved semester cannot be moved to another programme")
            if not upcoming(row):
                return _reschedule(db, user, row, body)
        else:
            row = AcademicSemester(programme_id=programme.id)
        require_start_from_tomorrow(body.start_date)
        if db.query(AcademicSemester).filter(AcademicSemester.programme_id == programme.id,
                                             AcademicSemester.name == body.name, AcademicSemester.id != row.id).first():
            raise HTTPException(409, "This programme already has a semester with this name")
        _require_no_overlap(db, programme.id, row.id, body.start_date, body.end_date)
        ids = {str(value) for value in body.course_ids}
        courses = db.query(Course).filter(Course.id.in_(ids)).with_for_update().all() if ids else []
        if len(courses) != len(ids) or any(c.programme_id != programme.id for c in courses):
            raise HTTPException(400, "Select existing courses from this programme only")
        if any(c.semester_id and c.semester_id != row.id for c in courses):
            raise HTTPException(409, "A course already belongs to another semester; keep its history and create a separate course offering instead")
        assigned = db.query(Course).filter(Course.semester_id == row.id).with_for_update().all() if row.id else []
        before = semester_dict(row) if row.id else None
        renamed = bool(row.id) and row.name != body.name
        row.name, row.start_date, row.end_date = body.name, body.start_date, body.end_date
        db.add(row)
        db.flush()
        for course in assigned:
            if course.id not in ids:
                programme_groups.detach_course(db, course)
        attached = [c for c in courses if c.semester_id != row.id]
        for course in attached:
            course.semester_id = row.id
            db.flush()
            programme_groups.sync_course(db, course, row)
        if renamed:
            db.query(Enrolment).filter(Enrolment.course_id.in_(list(ids))).update({Enrolment.semester: row.name}, synchronize_session=False)
        _require_no_clash(db, row)
        _audit(db, user, "UPDATE_SEMESTER" if before else "CREATE_SEMESTER",
               f"before={before}; after={semester_dict(row)}; courses={sorted(ids)}")
        return {**semester_dict(row), "course_ids": sorted(ids)}
    return run_transaction(db, work)


@router.post("/admin/semesters", status_code=201)
def create_semester(body: SemesterWrite, db: Session = Depends(get_db), current_user: User = Depends(require_admin)):
    return save_semester(db, current_user, body)


@router.put("/admin/semesters/{semester_id}")
def update_semester(semester_id: UUID, body: SemesterWrite, db: Session = Depends(get_db), current_user: User = Depends(require_admin)):
    return save_semester(db, current_user, body, str(semester_id))


@router.delete("/admin/semesters/{semester_id}")
def delete_semester(semester_id: UUID, db: Session = Depends(get_db), current_user: User = Depends(require_admin)):
    """An upcoming semester without courses only; its groups and members go with it (#9)."""
    def work():
        row = programme_groups.locked_semester(db, semester_id)
        require_setup_open(row)
        if db.query(Course.id).filter(Course.semester_id == row.id).first():
            raise HTTPException(409, f"{row.name} still has courses; detach them first.")
        before = semester_dict(row)
        db.delete(row)
        _audit(db, current_user, "DELETE_SEMESTER", f"semester={before}")
        return {"message": f"{before['name']} was deleted"}
    return run_transaction(db, work)
