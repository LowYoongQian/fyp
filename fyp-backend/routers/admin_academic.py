from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func
from sqlalchemy.orm import Session, joinedload
from typing import List, Optional
from uuid import UUID
from pydantic import BaseModel

from db.database import get_db
from domain import academic_setup, timetable_access
from domain.audit import log_admin_action
from domain.programme_groups import course_history, locked_semester, semester_or_404
from domain.scheduler import WEEKDAYS, DAY_END_MIN, DAY_START_MIN, TIMES, active_slot, schedule_versions, clashes, lecture_meetings
from db.models import User, Student, Course, Enrolment, Programme, AcademicSemester, CourseStaffAssignment, RiskScore, Alert, ClassMeeting
from domain.semesters import (lock_programme, require_setup_open, run_transaction, scheduling_lock,
                              semester_dict, upcoming)
from utils.security import require_admin
from utils.db_helpers import get_or_404, ensure_unique
from utils.timeutil import campus_now, utcnow
from schemas import (
    MessageResponse,
    ProgrammeCreate, ProgrammeResponse,
    CourseCreate, CourseResponse,
)

router = APIRouter(prefix="/admin", tags=["Admin Academic"])

# =====================================================================
# PROGRAMMES CRUD
# =====================================================================

@router.get("/programmes", response_model=List[dict])
def get_programmes(db: Session = Depends(get_db), current_user: User = Depends(require_admin)):
    programmes = db.query(Programme).all()
    return [{"id": p.id, "name": p.name, "code": p.code} for p in programmes]

@router.post("/programmes", response_model=ProgrammeResponse, status_code=201)
def create_programme(body: ProgrammeCreate, db: Session = Depends(get_db), current_user: User = Depends(require_admin)):
    ensure_unique(db, Programme, Programme.code, body.code, detail="Programme code already exists")
    programme = Programme(name=body.name, code=body.code)
    db.add(programme)
    db.commit()
    db.refresh(programme)

    log_admin_action(db, current_user, "CREATE_PROGRAMME",
                     f"Created programme {body.name} ({body.code})")

    return programme

@router.put("/programmes/{programme_id}", response_model=ProgrammeResponse)
def update_programme(programme_id: str, body: ProgrammeCreate, db: Session = Depends(get_db), current_user: User = Depends(require_admin)):
    programme = get_or_404(db, Programme, programme_id, "Programme")
    
    ensure_unique(db, Programme, Programme.code, body.code, exclude_id=programme_id, detail="Programme code already exists")
        
    changed = []
    if body.name != programme.name:
        changed.append(f"name {programme.name} -> {body.name}")
    if body.code != programme.code:
        changed.append(f"code {programme.code} -> {body.code}")

    programme.name = body.name
    programme.code = body.code
    db.commit()
    db.refresh(programme)

    log_admin_action(db, current_user, "UPDATE_PROGRAMME",
                     f"Updated programme {programme.code}: "
                     f"{', '.join(changed) if changed else 'no changes'}")

    return programme

@router.delete("/programmes/{programme_id}", response_model=MessageResponse)
def delete_programme(programme_id: str, db: Session = Depends(get_db), current_user: User = Depends(require_admin)):
    programme = get_or_404(db, Programme, programme_id, "Programme")
    lock_programme(db, programme.id)   # semester, course and student writers take this lock too, so the counts below stay true
    # D-4: a programme goes only when nothing hangs off it any more; semesters, courses and students are removed first.
    in_use = [(n, label) for n, label in (
        (db.query(AcademicSemester).filter(AcademicSemester.programme_id == programme.id).count(), "semester(s)"),
        (db.query(Course).filter(Course.programme_id == programme.id).count(), "course(s)"),
        (db.query(Student).filter(Student.programme_id == programme.id).count(), "student(s)"),
    ) if n]
    if in_use:
        raise HTTPException(409, f"{programme.code} still has " + ", ".join(f"{n} {label}" for n, label in in_use)
                                 + ". Remove them first, then delete the programme.")
    deleted_desc = f"{programme.name} ({programme.code})"
    db.delete(programme)
    db.commit()
    log_admin_action(db, current_user, "DELETE_PROGRAMME", f"Deleted programme {deleted_desc}")

    return {"message": "Programme deleted successfully"}


# =====================================================================
# COURSES CRUD
# =====================================================================

@router.get("/courses", response_model=List[dict])
def get_courses(programme_id: Optional[UUID] = Query(None), db: Session = Depends(get_db), current_user: User = Depends(require_admin)):
    """Every course, or with programme_id only that programme's courses (the timetable page picks a course from one programme)."""
    query = db.query(Course).options(
        joinedload(Course.lecturer),
        joinedload(Course.programme),
        joinedload(Course.semester)
    )
    if programme_id:
        query = query.filter(Course.programme_id == str(programme_id))
    courses = query.all()
    # Lecture times come from class_meetings (source of truth), not the dead
    # Course.schedule_* columns.
    lecture_by_course = lecture_meetings(db, [c.id for c in courses])
    result = []
    for c in courses:
        m = lecture_by_course.get(c.id)
        result.append({
            "id": c.id,
            "course_name": c.course_name,
            "course_code": c.course_code,
            "semester_id": c.semester_id,
            "semester": semester_dict(c.semester) if c.semester_id else None,
            "lecturer_id": c.lecturer_id,
            "lecturer_name": c.lecturer.name if c.lecturer else None,
            "programme_id": c.programme_id,
            "programme_name": c.programme.name if c.programme else None,
            **timetable_access.lecture_slot(c, m),
        })
    return result

# FIA-02: legacy rows may hold "se301" or " SE301"; the schema sends canonical codes, so compare canonically.
CANONICAL_CODE = func.upper(func.trim(Course.course_code))


@router.post("/courses", response_model=CourseResponse, status_code=201)
def create_course(body: CourseCreate, db: Session = Depends(get_db), current_user: User = Depends(require_admin)):
    """A draft course of one programme (#4). It has no class and no teacher until a semester's setup gives it some."""
    if not body.programme_id:
        raise HTTPException(400, "Choose the course's programme.")
    if body.lecturer_id is not None:
        raise HTTPException(400, "Teachers are assigned per class in semester setup, not on the course.")
    ensure_unique(db, Course, CANONICAL_CODE, body.course_code, detail="Course code already exists")  # FIA-02
    if not db.query(Programme).filter(Programme.id == str(body.programme_id)).first():
        raise HTTPException(status_code=400, detail="Selected programme does not exist")
    course = Course(course_name=body.course_name, course_code=body.course_code, programme_id=str(body.programme_id))
    db.add(course)
    log_admin_action(db, current_user, "CREATE_COURSE", f"Created course {body.course_name} ({body.course_code})", commit=False)
    db.commit()
    db.refresh(course)
    return course


@router.put("/courses/{course_id}", response_model=CourseResponse)
def update_course(course_id: str, body: CourseCreate, db: Session = Depends(get_db), current_user: User = Depends(require_admin)):
    """Name and code at any time; programme only while the course is a draft (#5). Teachers come from the course's classes, so
    a different lecturer_id is refused (409) instead of being silently ignored."""
    def work():
        course = get_or_404(db, Course, course_id, "Course")
        lock_programme(db, course.programme_id)
        course = db.query(Course).filter(Course.id == course.id).with_for_update().populate_existing().one()
        ensure_unique(db, Course, CANONICAL_CODE, body.course_code, exclude_id=course_id, detail="Course code already exists")  # FIA-02
        if "lecturer_id" in body.model_fields_set and str(body.lecturer_id or "") != str(course.lecturer_id or ""):
            raise HTTPException(409, "Teachers are assigned per class in semester setup, not on the course.")
        programme_id = str(body.programme_id) if body.programme_id else None
        if programme_id != (str(course.programme_id) if course.programme_id else None):
            if course.semester_id:
                raise HTTPException(409, "A semester course cannot be moved to another programme")
            if not programme_id:
                raise HTTPException(400, "Choose the course's programme.")
            if not db.query(Programme).filter(Programme.id == programme_id).first():
                raise HTTPException(status_code=400, detail="Selected programme does not exist")
        changed = [f"{field} {getattr(course, field)} -> {new}" for field, new in (
            ("course_name", body.course_name), ("course_code", body.course_code), ("programme_id", programme_id or course.programme_id))
            if str(getattr(course, field) or "") != str(new or "")]
        course.course_name, course.course_code = body.course_name, body.course_code
        if programme_id:
            course.programme_id = programme_id
        log_admin_action(db, current_user, "UPDATE_COURSE", f"Updated course {course.course_code}: {', '.join(changed) or 'no changes'}", commit=False)
        return course
    course = run_transaction(db, work)
    db.refresh(course)
    return course


@router.delete("/courses/{course_id}", response_model=MessageResponse)
def delete_course(course_id: str, db: Session = Depends(get_db), current_user: User = Depends(require_admin)):
    """A draft, or a course of an upcoming semester, with no history (#6, D-4). Its enrolments, classes and staff rows go with it."""
    def work():
        course = get_or_404(db, Course, course_id, "Course")
        lock_programme(db, course.programme_id)
        db.refresh(course)
        if course.semester_id:
            require_setup_open(course.semester)
        if course_history(db, [course.id]):
            raise HTTPException(409, f"{course.course_code} has classes or attendance history, so it is kept.")
        description = f"{course.course_name} ({course.course_code})"
        dropped = db.query(Enrolment).filter(Enrolment.course_id == course.id).delete(synchronize_session=False)
        db.query(RiskScore).filter(RiskScore.course_id == course.id).delete(synchronize_session=False)
        db.query(Alert).filter(Alert.course_id == course.id).delete(synchronize_session=False)
        db.delete(course)   # classes, staff rows, plans and versions cascade
        log_admin_action(db, current_user, "DELETE_COURSE", f"Deleted course {description} and {dropped} enrolment(s)", commit=False)
    run_transaction(db, work)
    return {"message": "Course deleted successfully"}


# =====================================================================
# COURSE STAFF ASSIGNMENTS CRUD
# =====================================================================

@router.get("/assignments", response_model=List[dict])
def get_assignments(db: Session = Depends(get_db), current_user: User = Depends(require_admin)):
    assignments = db.query(CourseStaffAssignment).options(
        joinedload(CourseStaffAssignment.course),
        joinedload(CourseStaffAssignment.lecturer)
    ).all()
    result = []
    for a in assignments:
        result.append({
            "id": a.id,
            "course_id": a.course_id,
            "course_code": a.course.course_code if a.course else "Unknown",
            "course_name": a.course.course_name if a.course else "Unknown",
            "lecturer_id": a.lecturer_id,
            "lecturer_name": a.lecturer.name if a.lecturer else "Unknown",
            "role": a.role
        })
    return result


@router.get("/timetable", response_model=List[dict])
def get_global_timetable(semester_id: UUID = Query(...), programme_id: UUID = Query(...), course_id: Optional[UUID] = Query(None),
                         db: Session = Depends(get_db), current_user: User = Depends(require_admin), on_date: date | None = None):
    # Read the class_meetings table (source of truth). meeting_id lets the admin UI edit a specific slot. One programme's courses in one
    # semester (or just one of them), and only the current semester: programme, course and semester must belong together, so no id can
    # widen the read beyond the chosen programme. Each course stays its own record; a course with no meetings simply has no rows here.
    programme, course = timetable_access.scope_timetable(db, current_user, programme_id, course_id)
    semester = timetable_access.require_viewable_semester(db, current_user, str(semester_id), course, programme)
    course_ids = [course.id] if course is not None else [
        cid for (cid,) in db.query(Course.id).filter(Course.programme_id == programme.id, Course.semester_id == semester.id)]
    meetings = db.query(ClassMeeting).filter(ClassMeeting.course_id.in_(course_ids)).options(
        joinedload(ClassMeeting.course), joinedload(ClassMeeting.lecturer)
    ).all() if course_ids else []
    versions = schedule_versions(db, meetings)
    result = []
    for m in meetings:
        c = m.course
        slot = active_slot(m, versions, on_date or campus_now().date())
        if slot is None:
            continue
        result.append({
            "meeting_id": m.id,
            "id": m.id,
            "course_id": m.course_id,
            "semester_id": semester.id,
            "course_code": c.course_code if c else "Unknown",
            "course_name": c.course_name if c else "Unknown",
            "schedule_day": slot["day"],
            "programme_id": c.programme_id if c else None,
            "programme_name": c.programme.name if c and c.programme else None,
            "schedule_start": slot["start"],
            "schedule_end": slot["end"],
            "schedule_room": slot["room"],
            "lecturer_name": m.lecturer.name if m.lecturer else "TBA",
            "role": m.role,
            # Required by the admin UI: tutorial/practical rows are group-specific.
            # Hiding this made G1 and G2 cards look identical and admins edited the
            # wrong group while the mobile app correctly filtered it back out.
            "class_group": m.class_group,
            "lecturer_id": m.lecturer_id,
            "editable": upcoming(semester),
        })
    return result


class TimetableSlotUpdate(BaseModel):
    day: str
    start: str
    end: str
    room: str


@router.put("/timetable/{meeting_id}", response_model=MessageResponse)
def update_timetable_slot(meeting_id: str, body: TimetableSlotUpdate,
                          db: Session = Depends(get_db), current_user: User = Depends(require_admin)):
    """Move one class of an UPCOMING semester (#23): Lock + scheduling lock, refused on any room, teacher or student-group clash
    with the classes of every semester sharing its dates. Started semesters are locked, so no class in use ever moves."""
    if body.day not in WEEKDAYS:
        raise HTTPException(400, "Invalid timetable weekday")

    def _to_min(hhmm: str) -> int:
        try:
            h, m = hhmm.split(":")
            v = int(h) * 60 + int(m)
        except (ValueError, AttributeError):
            raise HTTPException(status_code=400, detail=f"Invalid time '{hhmm}', expected HH:MM")
        if f"{int(h):02d}:{int(m):02d}" != hhmm:
            raise HTTPException(status_code=400, detail=f"Invalid time '{hhmm}', expected 24-hour HH:MM")
        if not (0 <= int(h) < 24 and 0 <= int(m) < 60):
            raise HTTPException(status_code=400, detail=f"Time '{hhmm}' out of range")
        return v

    new_start, new_end = _to_min(body.start), _to_min(body.end)
    if new_start >= new_end:
        raise HTTPException(status_code=400, detail="Start time must be before end time")
    # The teaching day the generator allocates in, and the only range the timetable grid can draw.
    if new_start < DAY_START_MIN or new_end > DAY_END_MIN:
        raise HTTPException(status_code=400,
            detail=f"Class times must fall within the {TIMES[0][0]}-{TIMES[-1][1]} teaching day")
    # Persist one unambiguous 24-hour representation (the browser time input sends HH:MM).
    start, end = f"{new_start // 60:02d}:{new_start % 60:02d}", f"{new_end // 60:02d}:{new_end % 60:02d}"
    room = body.room.strip()
    if not room:
        raise HTTPException(400, "Choose a room.")

    def work():
        scheduling_lock(db)
        probe = db.get(ClassMeeting, meeting_id)
        if probe is None:
            raise HTTPException(404, "Timetable slot not found")
        if probe.course is None or not probe.course.semester_id:
            raise HTTPException(409, "This class belongs to no semester; add its course to a semester first.")
        semester = locked_semester(db, probe.course.semester_id)
        require_setup_open(semester)
        meeting = db.query(ClassMeeting).filter_by(id=meeting_id).with_for_update().populate_existing().first()
        if meeting is None:
            raise HTTPException(404, "Timetable slot not found")
        if meeting.retire_on is not None:
            raise HTTPException(409, "This timetable slot is scheduled for removal")
        found = clashes(db, meeting.course, meeting.role, meeting.class_group, body.day, start, end, room, meeting.lecturer_id, meeting.id)
        if found:
            raise HTTPException(400, " ".join(dict.fromkeys(message for _, message, _ in found)))
        was = f"{meeting.day} {meeting.start}-{meeting.end} in {meeting.room}"
        if (meeting.day, meeting.start, meeting.end) != (body.day, start, end):
            meeting.effective_from = utcnow()
            meeting.day, meeting.start, meeting.end = body.day, start, end
        meeting.room = room
        from routers.attendance_features import notify_timetable_change
        notify_timetable_change(db, meeting, was)
        log_admin_action(db, current_user, "UPDATE_TIMETABLE",
                         f"Moved {meeting.role} for {meeting.course.course_code}{f' {meeting.class_group}' if meeting.class_group else ''}: "
                         f"{was} -> {body.day} {start}-{end} in {room}", commit=False)
    run_transaction(db, work)
    return {"message": "Timetable slot updated successfully"}


@router.delete("/timetable/{meeting_id}", response_model=MessageResponse)
def delete_timetable_slot(meeting_id: str, db: Session = Depends(get_db),
                          current_user: User = Depends(require_admin)):
    """The same as clearing the class's teaching cell (#24): only while its semester is upcoming, never a class with a session."""
    academic_setup.clear_class(db, current_user, meeting_id)
    return {"message": "Timetable slot removed."}


class TeachingCell(BaseModel):
    course_id: UUID
    role: str
    class_group: Optional[str] = None
    lecturer_id: Optional[UUID] = None


@router.put("/semesters/{semester_id}/teaching")
def set_teaching(semester_id: UUID, body: TeachingCell, db: Session = Depends(get_db), current_user: User = Depends(require_admin)):
    """One teaching cell -> a teacher or none (#22)."""
    return academic_setup.set_class_teacher(db, current_user, semester_id, body.course_id, body.role, body.class_group, body.lecturer_id)


@router.get("/semesters/{semester_id}/setup")
def semester_setup(semester_id: UUID, db: Session = Depends(get_db), current_user: User = Depends(require_admin)):
    """R2: the semester's courses with their classes, its groups, and readiness in one read."""
    return academic_setup.setup_view(db, semester_or_404(db, semester_id))


# =====================================================================
# ENROLMENTS CRUD
# =====================================================================

@router.get("/enrolments", response_model=List[dict])
def get_enrolments(db: Session = Depends(get_db), current_user: User = Depends(require_admin)):
    # Every enrolment in the system: administration only. Staff use the scoped /lecturers/me/enrolments.
    enrolments = db.query(Enrolment).options(
        joinedload(Enrolment.student),
        joinedload(Enrolment.course)
    ).all()
    result = []
    for e in enrolments:
        result.append({
            "id": e.id,
            "student_id": e.student_id,
            "student_name": e.student.name if e.student else "Unknown",
            "student_code": e.student.student_code if e.student else "Unknown",
            "course_id": e.course_id,
            "course_code": e.course.course_code if e.course else "Unknown",
            "course_name": e.course.course_name if e.course else "Unknown",
            "semester": e.semester,
            "class_group": e.class_group
        })
    return result
