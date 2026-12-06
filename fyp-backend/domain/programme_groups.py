"""A semester's groups and members, and the course enrolments derived from them (Academic Model V2, AC-02..AC-05, AC-11, AC-12).

A student's group in a semester is their semester_group_members row; nothing else decides it. Their enrolments are derived, never
edited directly: sync_enrolments() makes them equal to every course of the semester x their group, inside the caller's
transaction, so membership and every enrolment change together or not at all. Every write takes the programme lock first (after
the scheduling lock where one is needed), so two placements into the last seat of a group serialise and the 26th is refused.
Setup is locked from the semester's start date (require_setup_open).
"""
import hashlib
import json
import re
from collections import Counter

from fastapi import HTTPException
from sqlalchemy import or_
from sqlalchemy.orm import Session

from db.models import (AcademicSemester, AttendanceRecord, AttendanceRequest, ClassMeeting, ClassSession, Course, Enrolment, Programme,
                       SemesterGroup, SemesterGroupMember, Student, User)
from domain.attendance import require_no_attendance_history
from domain.audit import log_admin_action
from domain.semesters import lock_programme, require_setup_open, run_transaction, semester_dict, upcoming
from utils.timeutil import campus_now

CAPACITY = 25
_GROUP = re.compile(r"G([1-9][0-9]{0,2})")


def group_order(name):
    match = _GROUP.fullmatch(name or "")
    return (0, int(match[1]), "") if match else (1, 0, name or "")


def valid_group(name) -> str:
    name = (name or "").strip().upper()
    if not _GROUP.fullmatch(name):
        raise HTTPException(400, "A group is named G followed by a number, like G1.")
    return name


def semester_or_404(db: Session, semester_id, label="The") -> AcademicSemester:
    row = db.get(AcademicSemester, str(semester_id))
    if row is None:
        raise HTTPException(404, f"{label} semester was not found.")
    return row


def locked_semester(db: Session, semester_id, label="The") -> AcademicSemester:
    """Take the programme lock, then re-read the semester, so the Lock check below sees the state the write will commit against."""
    semester = semester_or_404(db, semester_id, label)
    lock_programme(db, semester.programme_id)
    db.refresh(semester)
    return semester


def memberships(db: Session, semester) -> dict:
    """{student_id: group} for one semester: recorded members only."""
    return dict(db.query(SemesterGroupMember.student_id, SemesterGroupMember.class_group)
                .filter(SemesterGroupMember.semester_id == semester.id).all())


def semester_groups(db: Session, semester) -> list:
    return sorted((g for (g,) in db.query(SemesterGroup.class_group).filter(SemesterGroup.semester_id == semester.id)), key=group_order)


def semester_courses(db: Session, semester) -> list:
    return db.query(Course).filter(Course.semester_id == semester.id).order_by(Course.course_code).all()


def sync_enrolments(db: Session, semester, student_id, group) -> None:
    """Make the student's enrolments in this semester = every semester course x `group`; None removes them. Never commits.
    An enrolment with attendance history is never regrouped or removed (409), so a failure rolls the whole change back."""
    courses = semester_courses(db, semester)
    existing = {e.course_id: e for e in db.query(Enrolment).filter(
        Enrolment.student_id == str(student_id), Enrolment.course_id.in_([c.id for c in courses])).with_for_update().all()} if courses else {}
    for course in courses:
        enrolment = existing.get(course.id)
        if group is None:
            if enrolment is not None:
                require_no_attendance_history(db, enrolment, course.course_code)
                db.delete(enrolment)
        elif enrolment is None:
            db.add(Enrolment(student_id=str(student_id), course_id=course.id, semester=semester.name, class_group=group))
        elif enrolment.class_group != group or enrolment.semester != semester.name:
            if enrolment.class_group != group:
                require_no_attendance_history(db, enrolment, course.course_code)
            enrolment.class_group, enrolment.semester = group, semester.name
    db.flush()


def sync_course(db: Session, course, semester) -> None:
    """A course attached to a semester: every member is enrolled with their group (an existing enrolment is regrouped)."""
    existing = {e.student_id: e for e in db.query(Enrolment).filter(Enrolment.course_id == course.id).with_for_update().all()}
    for student_id, group in memberships(db, semester).items():
        enrolment = existing.get(student_id)
        if enrolment is None:
            db.add(Enrolment(student_id=student_id, course_id=course.id, semester=semester.name, class_group=group))
        elif enrolment.class_group != group or enrolment.semester != semester.name:
            if enrolment.class_group != group:
                require_no_attendance_history(db, enrolment, course.course_code)
            enrolment.class_group, enrolment.semester = group, semester.name
    db.flush()


def course_history(db: Session, course_ids) -> bool:
    """Any class session, attendance record or attendance request linked to these courses."""
    ids = list(course_ids)
    if not ids:
        return False
    return bool(db.query(ClassSession.id).filter(ClassSession.course_id.in_(ids)).first()
                or db.query(AttendanceRecord.id).join(ClassSession, ClassSession.id == AttendanceRecord.session_id)
                .filter(ClassSession.course_id.in_(ids)).first()
                or db.query(AttendanceRequest.id).filter(AttendanceRequest.course_id.in_(ids)).first())


def detach_course(db: Session, course) -> None:
    """A course leaves its upcoming semester: its enrolments, classes and staff rows go; the course itself stays as a draft."""
    if course_history(db, [course.id]):
        raise HTTPException(409, f"{course.course_code} has classes or attendance history, so it stays in its semester.")
    from domain.academic_setup import rederive_staff
    db.query(Enrolment).filter(Enrolment.course_id == course.id).delete(synchronize_session=False)
    db.query(ClassMeeting).filter(ClassMeeting.course_id == course.id).delete(synchronize_session=False)
    course.semester_id = None
    db.flush()
    rederive_staff(db, course)


def _brief(db: Session, semester) -> dict:
    programme = db.get(Programme, semester.programme_id)
    return {**semester_dict(semester), "programme": {"code": programme.code, "name": programme.name} if programme else None}


def _person(student) -> dict:
    return {"student_id": student.id, "student_code": student.student_code, "name": student.name}


def _fingerprint(source_members: dict, target_members: dict, target_groups: list) -> str:
    """Hash of everything the preview looked at, so a confirm made from an outdated preview is refused."""
    data = json.dumps([sorted(source_members.items()), sorted(target_members.items()), sorted(target_groups)])
    return hashlib.sha256(data.encode()).hexdigest()


def build_group_preview(db: Session, source_id, target_id) -> dict:
    """Read-only carry-forward plan: continuing students into their source group, who needs review, which groups the target lacks.
    Writes nothing. New students are never placed automatically."""
    source, target = semester_or_404(db, source_id, "The source"), semester_or_404(db, target_id, "The target")
    blocking = []
    if source.id == target.id:
        blocking.append("Choose a different target semester.")
    if source.programme_id != target.programme_id:
        blocking.append("The source and target semesters belong to different programmes.")
    elif source.id != target.id and campus_now().date() <= source.end_date:
        blocking.append("The source semester has not ended yet; carry forward only from a completed semester.")
    if not upcoming(target):
        blocking.append("The target semester has already started, so its setup is locked.")
    result = {"source": _brief(db, source), "target": _brief(db, target), "blocking": blocking, "capacity": CAPACITY,
              "groups": [], "proposals": [], "review": [], "groups_to_create": [], "fingerprint": None}
    if blocking:
        return result

    source_members, target_members = memberships(db, source), memberships(db, target)
    target_groups = semester_groups(db, target)
    people = {s.id: (s, status) for s, status in db.query(Student, User.status).outerjoin(User, User.id == Student.user_id)
              .filter(Student.id.in_(list(source_members))).all()} if source_members else {}
    occupancy = Counter(target_members.values())
    review, returning = [], {}
    for sid, group in source_members.items():
        if sid in target_members or sid not in people:
            continue
        student, status = people[sid]
        if student.programme_id != target.programme_id:
            review.append({**_person(student), "reason": "No longer in this programme."})
        elif (status or "Active") != "Active":
            review.append({**_person(student), "reason": "The account is not active."})
        else:
            returning.setdefault(group, []).append(student)
    proposals = []
    for group in sorted(returning, key=group_order):
        members = sorted(returning[group], key=lambda s: s.student_code)
        free = CAPACITY - occupancy[group]
        if len(members) > free:
            for student in members:
                review.append({**_person(student), "reason": f"Group {group} has {len(members)} continuing students but only "
                                                             f"{max(free, 0)} seat{'s' if free != 1 else ''} left; place them by hand."})
            continue
        proposals.extend({**_person(student), "class_group": group} for student in members)
        occupancy[group] += len(members)
    already = Counter(target_members.values())
    for group in sorted(set(occupancy) | set(target_groups), key=group_order):
        result["groups"].append({"group": group, "exists": group in target_groups, "already": already[group],
                                 "continuing": occupancy[group] - already[group], "total": occupancy[group]})
    result.update(proposals=proposals, review=sorted(review, key=lambda r: r["student_code"]),
                  groups_to_create=sorted({p["class_group"] for p in proposals} - set(target_groups), key=group_order),
                  fingerprint=_fingerprint(source_members, target_members, target_groups))
    return result


def apply_group_plan(db: Session, user, target_id, source_id, fingerprint, rows) -> dict:
    """Carry-forward confirm: all or nothing. The preview is recomputed under the programme lock; a different fingerprint, a row the
    preview did not offer (or offered in another group) or a capacity breach is refused (409) and nothing is written."""
    chosen = {}
    for row in rows:
        chosen[str(row["student_id"])] = valid_group(row["class_group"])
    if not chosen:
        raise HTTPException(400, "Choose at least one student to carry forward.")

    def work():
        target = locked_semester(db, target_id, "The target")
        require_setup_open(target)
        preview = build_group_preview(db, source_id, target.id)
        if preview["blocking"]:
            raise HTTPException(409, preview["blocking"][0])
        if preview["fingerprint"] != fingerprint:
            raise HTTPException(409, "The groups changed since this preview was made. Nothing was saved; open the preview again.")
        offered = {p["student_id"]: p["class_group"] for p in preview["proposals"]}
        if any(offered.get(sid) != group for sid, group in chosen.items()):
            raise HTTPException(409, "A chosen student was not offered in this preview. Nothing was saved; open the preview again.")
        counts = Counter(memberships(db, target).values()) + Counter(chosen.values())
        full = sorted((g for g, n in counts.items() if n > CAPACITY), key=group_order)
        if full:
            raise HTTPException(409, f"{', '.join(full)} would have more than {CAPACITY} students. Nothing was saved.")
        created = [g for g in preview["groups_to_create"] if g in set(chosen.values())]
        for group in created:
            db.add(SemesterGroup(semester_id=target.id, class_group=group))
        db.flush()
        for sid, group in chosen.items():
            db.add(SemesterGroupMember(semester_id=target.id, student_id=sid, class_group=group, source="rollover"))
            db.flush()
            sync_enrolments(db, target, sid, group)
        log_admin_action(db, user, "CARRY_GROUPS", f"Carried {len(chosen)} students into {target.name}"
                         f"{'; created ' + ', '.join(created) if created else ''}", commit=False)
        return {"saved": len(chosen), "groups_created": created}
    return run_transaction(db, work)


def roster(db: Session, semester) -> dict:
    """The semester's groups (empty ones included) with their members, and the students who could still be placed: the programme's
    students without a group here, and students with no programme yet (placing one sets their programme)."""
    placed = memberships(db, semester)
    people = {s.id: s for s in db.query(Student).filter(Student.id.in_(list(placed))).all()} if placed else {}
    members = {g: [] for g in semester_groups(db, semester)}
    for sid, group in placed.items():
        if sid in people:
            members.setdefault(group, []).append(_person(people[sid]))
    candidates = db.query(Student).filter(or_(Student.programme_id == semester.programme_id, Student.programme_id.is_(None)))
    if placed:
        candidates = candidates.filter(Student.id.notin_(list(placed)))
    # shortcut: lists the first 200 unplaced students only; page it if a programme ever has more waiting.
    unplaced = candidates.order_by(Student.student_code).limit(200).all()
    return {"semester": _brief(db, semester), "capacity": CAPACITY, "read_only": not upcoming(semester),
            "groups": [{"group": g, "count": len(members[g]), "members": sorted(members[g], key=lambda p: p["student_code"])}
                       for g in sorted(members, key=group_order)],
            "unplaced": [{**_person(s), "has_programme": s.programme_id is not None} for s in unplaced]}


def place_student(db: Session, user, semester_id, student_id, group) -> dict:
    """Add or move a student into an existing group: membership and every semester enrolment change together.
    A student with no programme is given the semester's programme."""
    group = valid_group(group)

    def work():
        semester = locked_semester(db, semester_id)
        require_setup_open(semester)
        if group not in semester_groups(db, semester):
            raise HTTPException(400, f"{semester.name} has no group {group}; add the group first.")
        student = db.query(Student).filter(Student.id == str(student_id)).with_for_update().populate_existing().first()
        if student is None:
            raise HTTPException(404, "Student not found")
        if student.programme_id is None:
            student.programme_id = semester.programme_id
            log_admin_action(db, user, "ASSIGN_STUDENT_PROGRAMME", f"Programme for {student.student_code} set by group placement", commit=False)
        elif student.programme_id != semester.programme_id:
            raise HTTPException(400, "This student is in another programme.")
        placed = memberships(db, semester)
        old = placed.get(student.id)
        if old == group:
            return {"student": _person(student), "from": old, "to": group, "saved": False}
        if sum(1 for g in placed.values() if g == group) >= CAPACITY:
            raise HTTPException(409, f"Group {group} is full ({CAPACITY} students).")
        row = db.query(SemesterGroupMember).filter_by(semester_id=semester.id, student_id=student.id).first()
        if row is None:
            db.add(SemesterGroupMember(semester_id=semester.id, student_id=student.id, class_group=group, source="manual"))
        else:
            row.class_group, row.source = group, "manual"
        db.flush()
        sync_enrolments(db, semester, student.id, group)
        log_admin_action(db, user, "MOVE_PROGRAMME_GROUP", f"{student.student_code} in {semester.name}: {old or 'no group'} -> {group}", commit=False)
        return {"student": _person(student), "from": old, "to": group, "saved": True}
    return run_transaction(db, work)


def remove_student(db: Session, user, semester_id, student_id) -> dict:
    """Take a student out of the semester: their membership and their semester enrolments go together."""
    def work():
        semester = locked_semester(db, semester_id)
        require_setup_open(semester)
        row = db.query(SemesterGroupMember).filter_by(semester_id=semester.id, student_id=str(student_id)).first()
        if row is None:
            raise HTTPException(404, "This student has no group in this semester.")
        student = db.get(Student, row.student_id)
        group = row.class_group
        sync_enrolments(db, semester, row.student_id, None)
        db.delete(row)
        log_admin_action(db, user, "REMOVE_PROGRAMME_GROUP", f"{student.student_code if student else row.student_id} left {group} in {semester.name}", commit=False)
        return {"removed": True, "class_group": group}
    return run_transaction(db, work)


def create_group(db: Session, user, semester_id) -> dict:
    """Add the next group (G1, G2, ...) to an upcoming semester."""
    def work():
        semester = locked_semester(db, semester_id)
        require_setup_open(semester)
        numbers = [group_order(g)[1] for g in semester_groups(db, semester) if group_order(g)[0] == 0]
        group = f"G{max(numbers, default=0) + 1}"
        db.add(SemesterGroup(semester_id=semester.id, class_group=group))
        log_admin_action(db, user, "CREATE_SEMESTER_GROUP", f"Added {group} to {semester.name}", commit=False)
        return {"class_group": group}
    return run_transaction(db, work)


def delete_group(db: Session, user, semester_id, group) -> dict:
    """Delete a group only while it has no members and no classes (the DB refuses a group with members, too)."""
    group = valid_group(group)

    def work():
        semester = locked_semester(db, semester_id)
        require_setup_open(semester)
        row = db.query(SemesterGroup).filter_by(semester_id=semester.id, class_group=group).first()
        if row is None:
            raise HTTPException(404, f"{semester.name} has no group {group}.")
        if db.query(SemesterGroupMember.id).filter_by(semester_id=semester.id, class_group=group).first():
            raise HTTPException(409, f"{group} still has students; move or remove them first.")
        if db.query(ClassMeeting.id).join(Course, Course.id == ClassMeeting.course_id).filter(
                Course.semester_id == semester.id, ClassMeeting.class_group == group).first():
            raise HTTPException(409, f"{group} still has classes; clear its teaching first.")
        db.delete(row)
        log_admin_action(db, user, "DELETE_SEMESTER_GROUP", f"Deleted {group} from {semester.name}", commit=False)
        return {"deleted": True, "class_group": group}
    return run_transaction(db, work)
