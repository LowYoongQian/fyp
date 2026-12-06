"""Read-only, deterministic answers for every AI Assistant plan (BR-01, BR-03, BR-05, BR-06).

Each handler reads only inside the caller's Scope: current-semester courses with an active teaching meeting,
students limited by teaching_group_filter and class sessions by teaching_session_filter, applied in SQL before any
count, aggregate, sort or limit. Text and tables are written here from database rows; no model is involved.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from itertools import islice
from typing import Any, Callable

from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from db.models import AttendanceRecord, ClassSession, Course, Enrolment, Lecturer, RiskScore, Student
from domain.ai_assistant import MAX_ROWS, RateRow, Used, enrolment_rates, match_course, passes, pooled_rate
from domain.attendance import CREDITED_STATUSES, attendance_status
from domain.risk_access import (responsible_for_class, risk_course_ids, teaching_assignments, teaching_group_filter,
                                teaching_session_filter)
from utils.timeutil import campus_now, local_offset, utcnow

NOT_FOUND_COURSE = "I could not find that course in your current courses."
NO_COURSES = "You have no courses in the current semester, so there is no attendance data to read."


@dataclass
class Scope:
    """Everything one request may read, taken once at the start of the request."""
    lecturer: Lecturer
    courses: list[Course]
    enrolment_filter: Any
    session_filter: Any
    lecture_courses: set[str]            # courses this lecturer Lectures: every group
    groups: dict[str, set[str]]          # other assignments: course id -> the groups taught

    @property
    def course_ids(self) -> list[str]:
        return [course.id for course in self.courses]

    def group_visible(self, course_id: str, group: str) -> bool:
        return course_id in self.lecture_courses or group in self.groups.get(course_id, set())

    def key_groups(self, course_id: str, group: str | None) -> set[str]:
        if group:
            return {group}
        return {"*"} if course_id in self.lecture_courses else set(self.groups.get(course_id, set()))


def build_scope(db: Session, lecturer: Lecturer) -> Scope:
    ids = risk_course_ids(db, lecturer.id)
    courses = db.query(Course).filter(Course.id.in_(ids)).order_by(Course.course_code).all() if ids else []
    lecture, groups = set(), {}
    for course_id, role, group in teaching_assignments(db, lecturer.id, ids):
        if role == "Lecture":
            lecture.add(course_id)
        elif group:
            groups.setdefault(course_id, set()).add(group)
    return Scope(lecturer, courses, teaching_group_filter(db, lecturer.id), teaching_session_filter(db, lecturer.id), lecture, groups)


@dataclass
class Answer:
    text: str
    table: dict | None = None
    row_count: int = 0
    used: Used = field(default_factory=Used)
    keys: dict[str, set[str]] = field(default_factory=dict)   # data scope read: course id -> {"*"} or groups
    students: set[tuple[str, str]] = field(default_factory=set)  # (student id, course id) shown

    def cover(self, scope: Scope, courses, group: str | None) -> None:
        for course in courses:
            self.keys.setdefault(course.id, set()).update(scope.key_groups(course.id, group))


@dataclass
class Ctx:
    db: Session
    scope: Scope
    student: Student | None
    note: Callable[[str], None]


class Refusal(Exception):
    def __init__(self, answer: Answer):
        super().__init__(answer.text)
        self.answer = answer


def _table(columns: list[tuple[str, str]], rows: list[list], total: int | None = None, sort: str | None = None) -> dict:
    total = len(rows) if total is None else total
    return {"columns": [{"key": key, "label": label} for key, label in columns], "rows": rows[:MAX_ROWS],
            "total": total, "truncated": total > len(rows[:MAX_ROWS]), "sort": sort}


def _plural(count: int, word: str, many: str | None = None) -> str:
    return f"{count} {word if count == 1 else (many or word + 's')}"


def _pct(rate: float | None) -> str:
    return "N/A" if rate is None else f"{rate:.1f}%"


def _numbered(lines: list[str], total: int | None = None) -> str:
    total = len(lines) if total is None else total
    more = f"\n\nShowing {min(len(lines), MAX_ROWS)} of {total} records." if total > min(len(lines), MAX_ROWS) else ""
    return "\n".join(f"{i}. {line}" for i, line in enumerate(lines[:MAX_ROWS], 1)) + more


def _local(moment: datetime | None) -> datetime | None:
    return moment + local_offset() if moment else None


def when(moment: datetime | None) -> str:
    """Stored UTC as campus time, e.g. 'Fri 21 Nov, 10:00 am'."""
    local = _local(moment)
    return f"{local:%a %d %b}, {local:%I:%M} {local:%p}".replace("AM", "am").replace("PM", "pm") if local else "time not set"


def _clock(moment: datetime | None) -> str:
    local = _local(moment)
    return f"{local:%I:%M} {local:%p}".replace("AM", "am").replace("PM", "pm") if local else ""


def window(scope: str | None) -> tuple[datetime, datetime, str]:
    """[start, end) in stored UTC for a campus-time day or Monday-based week, with the words that name it."""
    today = campus_now().replace(hour=0, minute=0, second=0, microsecond=0)
    monday = today - timedelta(days=today.weekday())
    start, days = {"yesterday": (today - timedelta(days=1), 1), "tomorrow": (today + timedelta(days=1), 1),
                   "this week": (monday, 7), "last week": (monday - timedelta(days=7), 7),
                   "next week": (monday + timedelta(days=7), 7)}.get(scope or "", (today, 1))
    name = scope if scope in {"yesterday", "tomorrow", "this week", "last week", "next week"} else "today"
    label = f"{name} ({start:%a %d %b})" if days == 1 else f"{name} ({start:%d %b}–{start + timedelta(days=6):%d %b})"
    return start - local_offset(), start - local_offset() + timedelta(days=days), label


def _held():
    return func.coalesce(ClassSession.scheduled_start, ClassSession.opened_at)


def _in_group(query, group: str | None):
    """A group's classes include the whole-course ("All") ones."""
    if not group:
        return query
    return query.filter(or_(func.lower(ClassSession.class_group) == group.casefold(), ClassSession.class_group == "All"))


_SESSION_STATE = {"scheduled": "Scheduled", "open": "Open now", "completed": "Finished", "cancelled": "Cancelled",
                  "needs_attention": "Needs attention"}


# --- shared resolution -----------------------------------------------------------------------------------------
def _course(ctx: Ctx, plan, used: Used) -> Course | None:
    hint = getattr(plan, "course", None)
    if not hint:
        return None
    course = match_course(ctx.scope.courses, hint)
    if not course:
        used.unresolved.add("course")
        raise Refusal(Answer(NOT_FOUND_COURSE, used=used))
    used.course = course
    return course


def _group(ctx: Ctx, course: Course | None, group: str | None, used: Used) -> str | None:
    if not group:
        return None
    if not any(ctx.scope.group_visible(c.id, group) for c in ([course] if course else ctx.scope.courses)):
        used.unresolved.add("group")
        raise Refusal(Answer(f"I could not find group {group} in your teaching scope" + (f" for {course.course_code}." if course else "."), used=used))
    used.group = group
    return group


def _where(course: Course | None, group: str | None) -> str:
    return (f" in {course.course_code}" if course else " across your courses") + (f" {group}" if group else "")


def _visible_enrolments(ctx: Ctx, courses, group: str | None):
    query = ctx.db.query(Enrolment).filter(Enrolment.course_id.in_([c.id for c in courses]), ctx.scope.enrolment_filter)
    if group:
        query = query.filter(func.lower(Enrolment.class_group) == group.casefold())
    return query


def _student(ctx: Ctx, used: Used) -> Student:
    used.student = ctx.student
    return ctx.student


def _rates(ctx: Ctx, courses, group: str | None, student_id: str | None = None) -> list[RateRow]:
    rows = enrolment_rates(ctx.db, [c.id for c in courses], enrolment_scope=ctx.scope.enrolment_filter, group=group, student_id=student_id)
    ctx.note(f"Calculated attendance for {_plural(len(rows), 'student course record')} with the dashboard's contact-hour rule")
    return rows


_BELOW_ADVICE = "Suggested next step: consider contacting these students; warning e-mails are sent manually from the At-Risk page."


# --- handlers --------------------------------------------------------------------------------------------------
def student_count(ctx: Ctx, plan) -> Answer:
    used = Used()
    course = _course(ctx, plan, used)
    group = _group(ctx, course, plan.group, used)
    courses = [course] if course else ctx.scope.courses
    visible = _visible_enrolments(ctx, courses, group)
    by_course = dict(visible.with_entities(Enrolment.course_id, func.count(func.distinct(Enrolment.student_id))).group_by(Enrolment.course_id).all())
    students = visible.with_entities(func.count(func.distinct(Enrolment.student_id))).scalar() or 0
    enrolments = visible.count()
    ctx.note(f"Counted {_plural(enrolments, 'enrolment')}")
    extra = f" ({_plural(enrolments, 'course enrolment')}, as some students take more than one course)" if enrolments != students else ""
    answer = Answer(f"There {'is' if students == 1 else 'are'} {_plural(students, 'student')}{_where(course, group)}{extra}.",
                    _table([("course", "Course"), ("students", "Students")], [[c.course_code, by_course.get(c.id, 0)] for c in courses]),
                    students, used)
    answer.cover(ctx.scope, courses, group)
    return answer


def student_info(ctx: Ctx, plan) -> Answer:
    used = Used()
    student = _student(ctx, used)
    course = _course(ctx, plan, used)
    courses = [course] if course else ctx.scope.courses
    rows = _visible_enrolments(ctx, courses, None).filter(Enrolment.student_id == student.id).join(Course, Course.id == Enrolment.course_id).with_entities(
        Course, Enrolment.class_group).order_by(Course.course_code).all()
    if not rows:
        return Answer(f"{student.name} is not enrolled in that course within your teaching scope.", used=used)
    status = student.user.status if student.user else "Unknown"
    answer = Answer(f"{student.name} ({student.student_code}) · account status {status} · enrolled in {_plural(len(rows), 'of your courses', 'of your courses')}:\n\n"
                    + _numbered([f"{c.course_code} — {c.course_name} ({group})" for c, group in rows]),
                    _table([("course", "Course"), ("name", "Course name"), ("group", "Group")], [[c.course_code, c.course_name, group] for c, group in rows]),
                    len(rows), used)
    for c, group in rows:
        answer.keys.setdefault(c.id, set()).add(group)
        answer.students.add((student.id, c.id))
    return answer


def my_courses(ctx: Ctx, plan) -> Answer:
    courses = ctx.scope.courses
    counts = dict(_visible_enrolments(ctx, courses, None).with_entities(Enrolment.course_id, func.count(func.distinct(Enrolment.student_id))).group_by(Enrolment.course_id).all())
    ctx.note(f"Counted students in {_plural(len(courses), 'course')}")
    taught = lambda c: "All groups" if c.id in ctx.scope.lecture_courses else ", ".join(sorted(ctx.scope.groups.get(c.id, set()))) or "—"
    answer = Answer(f"{_plural(len(courses), 'course')} you can ask about this semester:\n\n"
                    + _numbered([f"{c.course_code} — {c.course_name} · {_plural(counts.get(c.id, 0), 'student')} · {taught(c)}" for c in courses]),
                    _table([("course", "Course"), ("name", "Course name"), ("students", "Students"), ("groups", "Your groups")],
                           [[c.course_code, c.course_name, counts.get(c.id, 0), taught(c)] for c in courses]), len(courses))
    answer.cover(ctx.scope, courses, None)
    return answer


def enrolment_list(ctx: Ctx, plan) -> Answer:
    used = Used()
    course = _course(ctx, plan, used)
    group = _group(ctx, course, plan.group, used)
    courses = [course] if course else ctx.scope.courses
    query = _visible_enrolments(ctx, courses, group).join(Student, Student.id == Enrolment.student_id).join(Course, Course.id == Enrolment.course_id).with_entities(
        Student.id, Student.name, Student.student_code, Course.id, Course.course_code, Enrolment.class_group)
    total = query.count()
    students = query.with_entities(func.count(func.distinct(Student.id))).scalar() or 0
    order = [Student.name.desc(), Student.student_code.desc()] if plan.sort == "desc" else [Student.name, Student.student_code]
    rows = query.order_by(*order, Course.course_code).limit(plan.limit).all()
    ctx.note(f"Read {_plural(total, 'enrolment')}")
    answer = Answer("", used=used)
    answer.cover(ctx.scope, courses, group)
    if not rows:
        answer.text = f"No enrolled students were found{_where(course, group)}."
        return answer
    answer.text = (f"Found {_plural(students, 'enrolled student')} ({_plural(total, 'enrolment')}){_where(course, group)}:\n\n"
                   + _numbered([f"{r.name} ({r.student_code}) — {r.course_code} {r.class_group}" for r in rows], total))
    answer.table = _table([("name", "Student"), ("code", "Student ID"), ("course", "Course"), ("group", "Group")],
                          [[r.name, r.student_code, r.course_code, r.class_group] for r in rows], total, f"name {plan.sort}")
    answer.row_count = students
    answer.students = {(r[0], r[3]) for r in rows}
    return answer


def student_attendance(ctx: Ctx, plan) -> Answer:
    used = Used()
    student = _student(ctx, used)
    course = _course(ctx, plan, used)
    rows = _rates(ctx, [course] if course else ctx.scope.courses, None, student.id)
    if not rows:
        return Answer(f"{student.name} is not enrolled in that course within your teaching scope.", used=used)
    word = {"rate": "attendance", "missed": "missed classes", "attended": "classes attended"}[plan.metric]
    lines = []
    for r in rows:
        missed = r.held - r.attended
        detail = "no completed class yet" if r.rate is None else f"{r.attended} of {r.held} classes attended, {missed} missed"
        lines.append(f"{r.course.course_code} {r.group}: {_pct(r.rate)} ({detail})")
    text = f"{student.name} ({student.student_code}) {word}:\n\n" + "\n".join(lines)
    if any(r.rate is not None and r.rate < 80 for r in rows):
        text += "\n\nSuggested next step: this is below the 80% attendance requirement; consider contacting the student."
    answer = Answer(text, _table([("course", "Course"), ("group", "Group"), ("rate", "Attendance"), ("attended", "Attended"), ("missed", "Missed"), ("held", "Completed classes")],
                                 [[r.course.course_code, r.group, r.rate, r.attended, r.held - r.attended, r.held] for r in rows]), len(rows), used)
    for r in rows:
        answer.keys.setdefault(r.course.id, set()).add(r.group)
        answer.students.add((student.id, r.course.id))
    return answer


def student_attendance_records(ctx: Ctx, plan) -> Answer:
    used = Used()
    student = _student(ctx, used)
    course = _course(ctx, plan, used)
    courses = [course] if course else ctx.scope.courses
    groups = dict(_visible_enrolments(ctx, courses, None).filter(Enrolment.student_id == student.id).with_entities(Enrolment.course_id, Enrolment.class_group).all())
    if not groups:
        return Answer(f"{student.name} is not enrolled in that course within your teaching scope.", used=used)
    query = ctx.db.query(ClassSession, Course).join(Course, Course.id == ClassSession.course_id).filter(
        ClassSession.course_id.in_(list(groups)), ctx.scope.session_filter,
        or_(ClassSession.class_group == "All", *[(ClassSession.course_id == cid) & (ClassSession.class_group == g) for cid, g in groups.items()]))
    if plan.date_scope:
        start, end, label = window(plan.date_scope)
        query = query.filter(_held() >= start, _held() < end)
    else:
        label = "so far"
        query = query.filter(_held() <= utcnow())
    total = query.count()
    sessions = query.order_by(_held().desc(), ClassSession.id.desc()).limit(plan.limit).all()
    answer = Answer("", used=used)
    for cid, g in groups.items():
        answer.keys.setdefault(cid, set()).add(g)
        answer.students.add((student.id, cid))
    if not sessions:
        answer.text = f"No classes were found for {student.name} {label}."
        return answer
    marks = dict(ctx.db.query(AttendanceRecord.session_id, AttendanceRecord.status).filter(
        AttendanceRecord.student_id == student.id, AttendanceRecord.session_id.in_([s.id for s, _ in sessions])).all())

    def status(session):
        if session.id in marks:
            return attendance_status(marks[session.id]).replace("_", " ").title()
        return "Absent" if session.status == "completed" else _SESSION_STATE.get(session.status, session.status)

    rows = [[when(s.scheduled_start or s.opened_at), c.course_code, s.class_group, status(s)] for s, c in sessions]
    answer.text = f"{student.name} attendance records {label}:\n\n" + _numbered([f"{r[0]} · {r[1]} {r[2]} — {r[3]}" for r in rows], total)
    answer.table = _table([("when", "Class"), ("course", "Course"), ("group", "Group"), ("status", "Status")], rows, total, "newest first")
    answer.row_count = len(rows)
    return answer


def students_by_attendance(ctx: Ctx, plan) -> Answer:
    used = Used()
    course = _course(ctx, plan, used)
    group = _group(ctx, course, plan.group, used)
    courses = [course] if course else ctx.scope.courses
    rows = _rates(ctx, courses, group)
    no_data = sum(1 for r in rows if r.rate is None)
    ranked = [r for r in rows if r.rate is not None and (plan.threshold is None or passes(r.rate, plan.threshold, plan.op))]
    key = lambda r: (r.student.name.casefold(), r.student.student_code)
    ranked.sort(key=key)
    ranked.sort(key=lambda r: r.rate, reverse=plan.sort == "desc")
    shown = ranked[:plan.limit]
    answer = Answer("", used=used)
    answer.cover(ctx.scope, courses, group)
    answer.students = {(r.student.id, r.course.id) for r in shown}
    words = {"lt": "below", "lte": "at or below", "gt": "above", "gte": "at or above"}
    condition = f" {words[plan.op]} {plan.threshold:g}% attendance" if plan.threshold is not None else ""
    pending = f"\n\n{_plural(no_data, 'student course record has', 'student course records have')} no completed class yet (N/A) and {'is' if no_data == 1 else 'are'} not included." if no_data else ""
    if not ranked:
        answer.text = (f"No students are{condition}{_where(course, group)}." if condition else f"No attendance data is available{_where(course, group)} yet.") + pending
        return answer
    students = len({r.student.id for r in ranked})
    order = "lowest first" if plan.sort == "asc" else "highest first"
    head = (f"{_plural(students, 'student is', 'students are')}{condition}{_where(course, group)}, {order}:" if condition
            else f"Attendance{_where(course, group)}, {order}:")
    lines = [f"{r.student.name} ({r.student.student_code}) — {_pct(r.rate)} · {r.course.course_code} {r.group}" for r in shown]
    advice = f"\n\n{_BELOW_ADVICE}" if plan.threshold is not None and plan.op in {"lt", "lte"} else ""
    answer.text = f"{head}\n\n{_numbered(lines, len(ranked))}{pending}{advice}"
    answer.table = _table([("name", "Student"), ("code", "Student ID"), ("course", "Course"), ("group", "Group"), ("rate", "Attendance"), ("attended", "Attended"), ("held", "Completed classes")],
                          [[r.student.name, r.student.student_code, r.course.course_code, r.group, r.rate, r.attended, r.held] for r in shown], len(ranked), f"attendance {order}")
    answer.row_count = len(ranked)
    return answer


def _summary(rows: list[RateRow], threshold: float) -> dict:
    data = [r for r in rows if r.rate is not None]
    return {"students": len({r.student.id for r in rows}), "average": pooled_rate(data),
            "lowest": min((r.rate for r in data), default=None), "highest": max((r.rate for r in data), default=None),
            "below": sum(1 for r in data if r.rate < threshold), "no_data": len(rows) - len(data)}


def attendance_statistics(ctx: Ctx, plan) -> Answer:
    used = Used()
    course = _course(ctx, plan, used)
    group = _group(ctx, course, plan.group, used)
    courses = [course] if course else ctx.scope.courses
    rows = _rates(ctx, courses, group)
    answer = Answer("", used=used)
    answer.cover(ctx.scope, courses, group)
    s = _summary(rows, plan.threshold)
    if not rows:
        answer.text = f"No enrolled students were found{_where(course, group)}."
        return answer
    if s["average"] is None:
        answer.text = f"No class has been completed{_where(course, group)} yet, so there is no attendance to report (N/A)."
        return answer
    pending = f" {_plural(s['no_data'], 'student course record has', 'student course records have')} no completed class yet and {'is' if s['no_data'] == 1 else 'are'} not included." if s["no_data"] else ""
    answer.text = (f"Attendance{_where(course, group)}: average {_pct(s['average'])} (contact hours attended over contact hours held, as on the dashboard), "
                   f"lowest {_pct(s['lowest'])}, highest {_pct(s['highest'])}; {_plural(s['below'], 'student course record')} below {plan.threshold:g}%.{pending}")
    per_course = [[c.course_code, *(lambda x: [x["students"], x["average"], x["lowest"], x["highest"], x["below"], x["no_data"]])(_summary([r for r in rows if r.course.id == c.id], plan.threshold))] for c in courses]
    answer.table = _table([("course", "Course"), ("students", "Students"), ("average", "Average"), ("lowest", "Lowest"), ("highest", "Highest"),
                           ("below", f"Below {plan.threshold:g}%"), ("no_data", "No data yet")], per_course)
    answer.row_count = 1
    return answer


def attendance_comparison(ctx: Ctx, plan) -> Answer:
    used = Used()
    if plan.dimension == "course":
        picked = []
        for code in plan.items:
            match = match_course(ctx.scope.courses, code)
            if not match:  # one unauthorised or unknown item rejects the whole comparison (D7)
                used.unresolved.add("course")
                return Answer(f"I can only compare courses you teach this semester, and I could not find {code}. Nothing was compared.", used=used)
            picked.append(match)
        courses = picked or ctx.scope.courses
        items = [(c.course_code, [c], None) for c in courses]
    else:
        course = _course(ctx, plan, used)
        if course is None:
            if len(ctx.scope.courses) != 1:
                return Answer("Which course should I compare groups for? Please name the course code.", used=used)
            course = used.course = ctx.scope.courses[0]
        for g in plan.items:
            if not ctx.scope.group_visible(course.id, g):
                used.unresolved.add("group")
                return Answer(f"I can only compare groups you teach, and {g} is not one of them in {course.course_code}. Nothing was compared.", used=used)
        courses = [course]
        groups = plan.items or sorted({g for (g,) in _visible_enrolments(ctx, courses, None).with_entities(Enrolment.class_group).distinct()})
        items = [(g, courses, g) for g in groups]
    answer = Answer("", used=used)
    table_rows = []
    for label, item_courses, group in items:
        s = _summary(_rates(ctx, item_courses, group), plan.threshold)
        table_rows.append([label, s["students"], s["average"], s["below"], s["no_data"]])
        answer.cover(ctx.scope, item_courses, group)
    if not table_rows:
        answer.text = "There is nothing to compare yet."
        return answer
    lines = [f"{label}: average {_pct(avg)} · {_plural(n, 'student')} · {below} below {plan.threshold:g}%" + (f" · {nd} with no completed class" if nd else "")
             for label, n, avg, below, nd in table_rows]
    answer.text = f"Attendance by {plan.dimension}" + (f" in {used.course.course_code}" if used.course else "") + ":\n\n" + _numbered(lines)
    answer.table = _table([(plan.dimension, plan.dimension.title()), ("students", "Students"), ("average", "Average"),
                           ("below", f"Below {plan.threshold:g}%"), ("no_data", "No data yet")], table_rows)
    answer.row_count = len(table_rows)
    return answer


def day_attendance(ctx: Ctx, plan) -> Answer:
    """Who was absent (no present or approved-leave record) or present in the classes that finished in a campus-time window."""
    used = Used()
    course = _course(ctx, plan, used)
    group = _group(ctx, course, plan.group, used)
    courses = [course] if course else ctx.scope.courses
    present = plan.status == "present"
    start, end, label = window(plan.date_scope)
    rows = _in_group(ctx.db.query(ClassSession, Course).join(Course, Course.id == ClassSession.course_id).filter(
        ClassSession.course_id.in_([c.id for c in courses]), ctx.scope.session_filter, _held() >= start, _held() < end), group
    ).order_by(_held().asc(), ClassSession.id.asc()).all()
    finished = [(s, c) for s, c in rows if s.status == "completed"]
    running = sum(1 for s, _ in rows if s.status in {"open", "needs_attention"})
    ctx.note(f"Found {_plural(len(finished), 'finished class', 'finished classes')} {label}")
    answer = Answer("", used=used)
    answer.cover(ctx.scope, courses, group)
    later = f" {_plural(running, 'class is', 'classes are')} still in progress and not counted yet." if running else ""
    if not finished:
        answer.text = f"No classes finished {label}{_where(course, group)}, so there is no attendance to count yet.{later}"
        return answer
    enrolled = _visible_enrolments(ctx, [c for _, c in finished], group).join(Student, Student.id == Enrolment.student_id).with_entities(
        Enrolment.student_id, Enrolment.course_id, Enrolment.class_group, Student.name, Student.student_code).all()
    marks = {(r.student_id, r.session_id): r.status for r in ctx.db.query(AttendanceRecord.student_id, AttendanceRecord.session_id, AttendanceRecord.status).filter(
        AttendanceRecord.session_id.in_([s.id for s, _ in finished]))}
    table_rows, students, places = [], set(), 0
    for session, c in finished:
        expected = sorted((r for r in enrolled if r.course_id == c.id and session.class_group in {"All", r.class_group}), key=lambda r: (r.name.casefold(), r.student_code))
        places += len(expected)
        for r in expected:
            status = marks.get((r.student_id, session.id))
            if (status == "present") if present else (status not in CREDITED_STATUSES):
                students.add(r.student_id)
                answer.students.add((r.student_id, c.id))
                table_rows.append([r.name, r.student_code, c.course_code, session.class_group, when(session.scheduled_start or session.opened_at)])
    ctx.note(f"Checked {_plural(places, 'expected attendance')} against the attendance records")
    word = "present" if present else "absent"
    classes = _plural(len(finished), "finished class", "finished classes")
    if not table_rows:
        answer.text = f"No students were {word} {label}{_where(course, group)} across {classes}.{later}"
        return answer
    head = f"{_plural(len(students), 'student was', 'students were')} {word} {label}{_where(course, group)} across {classes}:"
    answer.text = f"{head}\n\n" + _numbered([f"{r[0]} ({r[1]}) — {r[2]} {r[3]} · {r[4]}" for r in table_rows]) + (f"\n\n{later.strip()}" if later else "")
    answer.table = _table([("name", "Student"), ("code", "Student ID"), ("course", "Course"), ("group", "Group"), ("when", "Class")], table_rows)
    answer.row_count = len(students)
    return answer


def class_schedule(ctx: Ctx, plan) -> Answer:
    """upcoming: the asked window's (or the next) classes, soonest first; recent: finished or cancelled classes, newest first."""
    used = Used()
    course = _course(ctx, plan, used)
    group = _group(ctx, course, plan.group, used)
    courses = [course] if course else ctx.scope.courses
    upcoming = plan.when == "upcoming"
    query = _in_group(ctx.db.query(ClassSession, Course).join(Course, Course.id == ClassSession.course_id).filter(
        ClassSession.course_id.in_([c.id for c in courses]), ctx.scope.session_filter), group)
    if plan.date_scope:
        start, end, label = window(plan.date_scope)
        query = query.filter(_held() >= start, _held() < end)
        if upcoming:
            query = query.filter(ClassSession.status != "cancelled")
    elif upcoming:
        label = "coming up"
        query = query.filter(ClassSession.status.in_(["scheduled", "open"]), or_(ClassSession.status == "open", _held() >= utcnow()))
    else:
        label = "most recent"
        query = query.filter(ClassSession.status.in_(["completed", "needs_attention", "cancelled"]), _held() < utcnow())
    query = query.order_by(_held().asc() if upcoming else _held().desc(), ClassSession.id.asc())
    limit = MAX_ROWS if plan.date_scope else 10
    if course is None and group is None:
        # Personal timetables use class responsibility. Named courses or groups retain D6 read access.
        responsible_rows = (row for row in query if responsible_for_class(ctx.db, ctx.scope.lecturer.id, row[0]))
        rows = list(islice(responsible_rows, limit))
    else:
        rows = query.limit(limit).all()
    ctx.note(f"Read {_plural(len(rows), 'class', 'classes')} ({label})")
    answer = Answer("", used=used)
    answer.cover(ctx.scope, courses, group)
    if not rows:
        answer.text = f"No classes are scheduled {label}{_where(course, group)}." if upcoming else f"No finished classes were found ({label}){_where(course, group)}."
        return answer
    table_rows = [[when(s.scheduled_start or s.opened_at), _clock(s.scheduled_end), c.course_code, s.class_group, s.room or "", _SESSION_STATE.get(s.status, s.status)] for s, c in rows]
    count = _plural(len(rows), "class", "classes")
    head = {"coming up": f"Your next {count}:", "most recent": f"Your {_plural(len(rows), 'most recent class', 'most recent classes')}:"}.get(label, f"{count} {label}:")
    answer.text = f"{head}\n\n" + _numbered([f"{r[2]} {r[3]} — {r[0]}" + (f"–{r[1]}" if r[1] else "") + (f" · {r[4]}" if r[4] else "") + f" · {r[5]}" for r in table_rows])
    answer.table = _table([("when", "Starts"), ("ends", "Ends"), ("course", "Course"), ("group", "Group"), ("room", "Room"), ("status", "Status")], table_rows)
    answer.row_count = len(rows)
    return answer


def session_attendance(ctx: Ctx, plan) -> Answer:
    """The register of the latest finished class the caller may see, listing only students in their groups."""
    used = Used()
    course = _course(ctx, plan, used)
    group = _group(ctx, course, plan.group, used)
    courses = [course] if course else ctx.scope.courses
    latest = _in_group(ctx.db.query(ClassSession, Course).join(Course, Course.id == ClassSession.course_id).filter(
        ClassSession.course_id.in_([c.id for c in courses]), ctx.scope.session_filter, ClassSession.status == "completed", _held() <= utcnow()), group
    ).order_by(_held().desc(), ClassSession.id.desc()).first()
    answer = Answer("", used=used)
    if not latest:
        answer.cover(ctx.scope, courses, group)
        answer.text = f"No finished class was found{_where(course, group)}."
        return answer
    session, c = latest
    members = _visible_enrolments(ctx, [c], None if session.class_group == "All" else session.class_group)
    if group:
        members = members.filter(func.lower(Enrolment.class_group) == group.casefold())
    members = members.join(Student, Student.id == Enrolment.student_id).with_entities(Student.id, Student.name, Student.student_code, Enrolment.class_group).order_by(
        Student.name, Student.student_code).all()
    marks = dict(ctx.db.query(AttendanceRecord.student_id, AttendanceRecord.status).filter(AttendanceRecord.session_id == session.id).all())
    answer.cover(ctx.scope, [c], group or (None if session.class_group == "All" else session.class_group))
    ctx.note(f"Read the register of {c.course_code} {session.class_group} on {when(session.scheduled_start or session.opened_at)}")
    if not members:
        answer.text = f"No students in your groups were expected at {c.course_code} {session.class_group} ({when(session.scheduled_start or session.opened_at)})."
        return answer
    rows = [[m.name, m.student_code, m.class_group, attendance_status(marks[m.id]).replace("_", " ").title() if m.id in marks else "Absent"] for m in members]
    answer.students = {(m.id, c.id) for m in members[:MAX_ROWS]}
    attended = sum(1 for m in members if marks.get(m.id) in CREDITED_STATUSES)
    answer.text = (f"{c.course_code} {session.class_group} on {when(session.scheduled_start or session.opened_at)}: {attended} of {_plural(len(members), 'expected student')} attended or had approved leave.\n\n"
                   + _numbered([f"{r[0]} ({r[1]}) — {r[3]}" for r in rows]))
    answer.table = _table([("name", "Student"), ("code", "Student ID"), ("group", "Group"), ("status", "Status")], rows)
    answer.row_count = len(rows)
    return answer


# Deterministic wording for every stored assessment state (domain/risk_decision.py); the score itself is never shown.
RISK_WORDING = {
    "Observing": "Too early to assess: attendance is still being observed",
    "No Attendance Data": "No assessment yet: no eligible class has been completed",
    "Plan Incomplete": "No assessment: the teaching plan is incomplete",
    "Guaranteed High": "High risk, determined from the remaining planned hours (not a model prediction)",
    "Guaranteed Low": "Low risk: the 80% requirement is already secured (not a model prediction)",
    "ML Prediction": "{label} risk level from the attendance model (a ranking, not a probability)",
    "Model Unavailable": "No prediction: the attendance model is unavailable",
    "Pending Teaching Completion": "Semester ended with planned teaching still outstanding",
    "Final Attendance Met": "Semester ended: the 80% attendance requirement was met",
    "Final Attendance Below Minimum": "Semester ended: attendance finished below the 80% requirement",
}
_HIGH_STATES = {"Guaranteed High", "Final Attendance Below Minimum"}


def risk_wording(score: RiskScore) -> str:
    text = RISK_WORDING.get(score.assessment_source, score.assessment_source or "No assessment")
    return text.format(label=(score.risk_label or "unknown").title())


def _stored_rate(value: float | None) -> float | None:
    return None if value is None else round(value * 100, 1)


def student_risk(ctx: Ctx, plan) -> Answer:
    used = Used()
    student = _student(ctx, used)
    course = _course(ctx, plan, used)
    courses = [course] if course else ctx.scope.courses
    visible = _visible_enrolments(ctx, courses, None).filter(Enrolment.student_id == student.id).with_entities(Enrolment.course_id, Enrolment.class_group).all()
    groups = dict(visible)
    answer = Answer("", used=used)
    for cid, g in groups.items():
        answer.keys.setdefault(cid, set()).add(g)
        answer.students.add((student.id, cid))
    if not groups:
        answer.text = f"{student.name} is not enrolled in that course within your teaching scope."
        return answer
    rows = ctx.db.query(RiskScore, Course).join(Course, Course.id == RiskScore.course_id).filter(
        RiskScore.student_id == student.id, RiskScore.course_id.in_(list(groups)), RiskScore.assessment_source.isnot(None)).order_by(Course.course_code).all()
    if not rows:
        answer.text = f"No current at-risk assessment is available for {student.name}."
        return answer
    lines = [f"{c.course_code}: {risk_wording(s)}" + (f" · stored attendance {_pct(_stored_rate(s.attendance_rate))}" if s.attendance_rate is not None else "")
             + (f" · {s.risk_factors}" if s.risk_factors else "") for s, c in rows]
    advice = "\n\nSuggested next step: review the student on the At-Risk page; warning e-mails are sent manually from there." if any(
        s.risk_label == "high" or s.assessment_source in _HIGH_STATES for s, _ in rows) else ""
    answer.text = f"{student.name} ({student.student_code}) at-risk assessment:\n\n" + "\n".join(lines) + advice
    answer.table = _table([("course", "Course"), ("assessment", "Assessment"), ("level", "Risk level"), ("attendance", "Stored attendance"), ("factors", "Factors")],
                          [[c.course_code, s.assessment_source, s.risk_label, _stored_rate(s.attendance_rate), s.risk_factors] for s, c in rows])
    answer.row_count = len(rows)
    return answer


def formal_risk_list(ctx: Ctx, plan) -> Answer:
    used = Used()
    course = _course(ctx, plan, used)
    group = _group(ctx, course, plan.group, used)
    courses = [course] if course else ctx.scope.courses
    pairs = _visible_enrolments(ctx, courses, group).with_entities(Enrolment.student_id, Enrolment.course_id, Enrolment.class_group).subquery()
    query = ctx.db.query(RiskScore, Student, Course, pairs.c.class_group).join(Student, Student.id == RiskScore.student_id).join(Course, Course.id == RiskScore.course_id).join(
        pairs, (pairs.c.student_id == RiskScore.student_id) & (pairs.c.course_id == RiskScore.course_id)).filter(
        RiskScore.assessment_source.isnot(None), RiskScore.risk_label.in_(("high", "medium")))
    total = query.count()
    rows = query.order_by(RiskScore.risk_score.desc().nullslast(), Student.name, Student.student_code).limit(plan.limit).all()
    answer = Answer("", used=used)
    answer.cover(ctx.scope, courses, group)
    if not rows:
        answer.text = f"No current medium- or high-risk assessments were found{_where(course, group)}."
        return answer
    answer.students = {(st.id, c.id) for _, st, c, _ in rows}
    answer.text = (f"{_plural(total, 'student course record')} with a medium or high at-risk assessment{_where(course, group)} (the formal At-Risk label, not a live attendance threshold):\n\n"
                   + _numbered([f"{st.name} ({st.student_code}) — {c.course_code} {g} · {risk_wording(s)}" for s, st, c, g in rows], total)
                   + "\n\nSuggested next step: review these students on the At-Risk page; warning e-mails are sent manually from there.")
    answer.table = _table([("name", "Student"), ("code", "Student ID"), ("course", "Course"), ("group", "Group"), ("level", "Risk level"), ("assessment", "Assessment")],
                          [[st.name, st.student_code, c.course_code, g, s.risk_label, s.assessment_source] for s, st, c, g in rows], total, "risk level")
    answer.row_count = total
    return answer


HELP = ("I read attendance data from the courses you teach this semester. Try: how many students are in a course, list "
        "students enrolled in a group, a student's attendance or records, students below 80%, the lowest attendance, average "
        "attendance, compare groups, who was absent yesterday, your timetable, the latest class register, or at-risk students.")
DOMAIN_REPLY = ("I'm designed for the Smart Attendance System. Ask me about attendance, students, courses, sessions, "
                "timetables, analytics, or at-risk students.")

HANDLERS: dict[str, Callable[[Ctx, Any], Answer]] = {
    "student_count": student_count, "student_info": student_info, "my_courses": my_courses, "enrolment_list": enrolment_list,
    "student_attendance": student_attendance, "student_attendance_records": student_attendance_records,
    "students_by_attendance": students_by_attendance, "attendance_statistics": attendance_statistics,
    "attendance_comparison": attendance_comparison, "day_attendance": day_attendance, "class_schedule": class_schedule,
    "session_attendance": session_attendance, "student_risk": student_risk, "formal_risk_list": formal_risk_list,
    "system_help": lambda ctx, plan: Answer(HELP), "unsupported": lambda ctx, plan: Answer(DOMAIN_REPLY),
}


def run(ctx: Ctx, plan) -> Answer:
    if not ctx.scope.courses and plan.intent not in {"system_help", "unsupported"}:
        return Answer(NO_COURSES)
    try:
        return HANDLERS[plan.intent](ctx, plan)
    except Refusal as refusal:
        return refusal.answer
