import random
from datetime import datetime, timedelta

from sqlalchemy import or_
from sqlalchemy.orm import Session, joinedload

from db.models import AcademicSemester, ClassMeeting, Course, TeachingRuleVersion
from utils.timeutil import campus_now, local_offset

# ---------------------------------------------------------------------------
# Timetable = the class_meetings table (single source of truth).
#
# calculate_schedule() simply reads that table and rebuilds the dict shape the
# rest of the app already expects: { meeting_key: {day,start,end,room} }.
# All ~20 call sites are unchanged.
#
# Classes are created only by the admin's teaching allocation (PUT /admin/semesters/{id}/teaching), which places each new
# class with pick_slot_for_new(). Nothing generates or reconciles meetings in bulk.
# ---------------------------------------------------------------------------

DAYS  = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday"]
WEEKDAYS = (*DAYS, "Saturday", "Sunday")
TIMES = [
    ("08:00", "10:00"), ("10:00", "12:00"), ("12:00", "14:00"),
    ("14:00", "16:00"), ("16:00", "18:00"), ("18:00", "20:00"),
    ("20:00", "22:00"),
]
ROOMS = ["Theatre 1", "Theatre 2", "Lab 1", "Lab 2", "Lab 3", "Seminar Room 1", "Seminar Room 2"]


def _hhmm_to_min(hhmm: str) -> int:
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)


# The teaching day, derived from TIMES so a manual edit cannot land outside the
# range the generator uses and the timetable grid draws.
DAY_START_MIN = _hhmm_to_min(TIMES[0][0])
DAY_END_MIN = _hhmm_to_min(TIMES[-1][1])


def meeting_key_for(role: str, course_id, assignment_id, class_group=None) -> str:
    """The lookup key callers build: "Lecture-<course_id>" for a course lecture,
    "<role>-<assignment_id>-<class_group>" for a Tutor/Practical staff assignment.

    A lecture is one meeting for the whole course, so it carries no group. Tutorials
    and practicals run once per group, so the group is part of their identity — without
    it two groups of the same assignment collide, which the unique meeting_key rejects
    on insert and, worse, silently overwrites in the schedule dict.
    """
    if role == "Lecture":
        return f"Lecture-{course_id}"
    return f"{role}-{assignment_id}-{class_group}"


def calculate_schedule(db: Session, *, course_id=None, for_session_creation=False, on_date=None,
                       meetings=None, versions=None) -> dict:
    """Return { meeting_key: {day,start,end,room,role,course_id,assignment_id,class_group} }
    read from class_meetings, for classes of operational semesters only (semester_running).

    This single read feeds scheduled-row creation, missed-class recovery, reminders, manual open, check-in windows and the
    staff/student timetables, so none of them sees a class of a semester that is not running.

    The key is DERIVED from the row's foreign keys, not read from the stored
    meeting_key column. The UUID migration left the seeded rows with pre-migration
    integer keys ("Lecture-8") while course_id/assignment_id were correctly
    converted, so every f"Lecture-{course.id}" lookup missed and the whole
    timetable came back empty. Deriving the key keeps this correct even if the
    stored column drifts again.

    The identifying fields ride along in each value so callers that need every group
    of one assignment can filter on them instead of parsing the key back apart.
    """
    rows = db.query(ClassMeeting).options(joinedload(ClassMeeting.course).joinedload(Course.semester))
    if course_id is not None:
        rows = rows.filter(ClassMeeting.course_id == course_id)
    if for_session_creation:
        # Keep the schedule read and the dated session insert atomic with a timetable edit.
        rows = rows.order_by(ClassMeeting.id).with_for_update(read=True, of=ClassMeeting)

    meetings = rows.all() if meetings is None else meetings
    versions = schedule_versions(db, meetings) if versions is None else versions
    day = on_date or campus_now().date()
    result = {}
    for r in meetings:
        if not semester_running(r.course):
            continue   # D-1 gate: a class runs only in a semester frozen operational
        version = active_slot(r, versions, day)
        if version is None:
            continue
        key = (meeting_key_for(r.role, r.course_id, r.assignment_id, r.class_group)
               if r.role == "Lecture" or r.assignment_id else r.meeting_key)
        result[key] = {
            **version,
            "role": r.role, "course_id": r.course_id,
            "assignment_id": r.assignment_id, "class_group": r.class_group,
            "meeting_id": r.id, "lecturer_id": r.lecturer_id,
            "semester": {"name": r.course.semester.name, "start_date": r.course.semester.start_date,
                         "end_date": r.course.semester.end_date} if r.course and r.course.semester_id else None,
        }
    return result


def semester_running(course) -> bool:
    """Whether this course's classes may run: it belongs to a semester whose readiness was frozen TRUE at its start (D-1).
    A course without a semester, an upcoming semester (NULL) and a semester frozen not ready (FALSE) never run."""
    return bool(course is not None and course.semester_id and course.semester is not None and course.semester.operational is True)


def schedule_versions(db, meetings):
    ids = [m.id for m in meetings]
    result = {}
    if ids:
        for version in db.query(TeachingRuleVersion).filter(TeachingRuleVersion.meeting_id.in_(ids)).order_by(
            TeachingRuleVersion.effective_date.desc(),
        ):
            result.setdefault(version.meeting_id, []).append(version)
    return result


def active_slot(meeting, versions, day):
    if meeting.retire_on and meeting.retire_on <= day:
        return None
    history = versions.get(meeting.id)
    if not history:
        return {"day": meeting.day, "start": meeting.start, "end": meeting.end, "room": meeting.room,
                "effective_from": meeting.effective_from}
    version = next((v for v in history if v.effective_date <= day), None)
    if version is None or version.slot is None:
        return None
    starts = datetime.combine(version.effective_date, datetime.min.time()) - local_offset()
    if meeting.effective_from and starts <= meeting.effective_from < starts + timedelta(days=1):
        starts = meeting.effective_from
    return {**version.slot, "effective_from": starts}


def lecture_meetings(db: Session, course_ids) -> dict:
    """{course_id: the course's Lecture meeting} for these courses, in one query.

    Four handlers built this same map to answer "when is this course's lecture?", which
    is also why the answer has to come from class_meetings rather than the course row.
    """
    if not course_ids:
        return {}
    meetings = db.query(ClassMeeting).filter(
        ClassMeeting.role == "Lecture", ClassMeeting.course_id.in_(list(course_ids))
    ).all()
    versions = schedule_versions(db, meetings)
    today = campus_now().date()
    return {m.course_id: active_slot(m, versions, today) for m in meetings}


def slots_for_assignment(schedule_map: dict, assignment_id) -> list:
    """Every group's slot for one Tutor/Practical assignment, group order stable.

    A tutorial assignment now has one meeting per group, so anything that used to
    look up a single key needs the whole set.
    """
    return sorted(
        (s for s in schedule_map.values() if s.get("assignment_id") == assignment_id),
        key=lambda s: (s.get("class_group") or ""),
    )


def get_course_group_slots(db: Session, course_id: str, class_group: str, on_date=None) -> list:
    """The timetabled slots a session for this course and group may run in.

    "All" means the whole course is invited, which is the lecture. Any other value names
    one group, whose slots are its own tutorial and practical — and ONLY its own. That
    filter is the fix: returning every group's tutorial let a student satisfy the time
    check using another group's slot, and left the window calculation taking whichever
    tutorial the database happened to list first.
    """
    slots = calculate_schedule(db, course_id=course_id, on_date=on_date).values()
    if class_group == "All":
        return [s for s in slots if s["course_id"] == course_id and s["role"] == "Lecture"]
    return [
        s for s in slots
        if s["course_id"] == course_id and s["class_group"] == class_group
    ]


def slot_on_day(slots: list, local_date) -> dict | None:
    """The slot that falls on this date's weekday, or None.

    A group can hold both a tutorial and a practical, so "which slot is this session?"
    is answered by the day it opened on — not by whichever row the database returned
    first, which is what the old slots[0] amounted to. Where two slots share a weekday
    the later-ending one wins, so the window covers the whole booking.
    """
    weekday = local_date.strftime("%A").lower()
    same_day = [s for s in slots if (s.get("day") or "").lower() == weekday]
    return max(same_day, key=lambda s: s["end"]) if same_day else None


def slot_bounds_local(slot: dict, local_date) -> tuple[datetime, datetime]:
    """Reject malformed or non-positive timetable windows."""
    start = datetime.combine(local_date, datetime.strptime(slot["start"], "%H:%M").time())
    end = datetime.combine(local_date, datetime.strptime(slot["end"], "%H:%M").time())
    if start.strftime("%H:%M") != slot["start"] or end.strftime("%H:%M") != slot["end"]:
        raise ValueError("Timetable time must use 24-hour HH:MM format")
    if end <= start:
        raise ValueError("Class end must be after start")
    return start, end


def session_window_utc(session, slots: list) -> tuple:
    """(start, end) of this class, as naive UTC.

    New lifecycle rows store their exact bounds, including replacements that may run
    outside the weekly timetable. Legacy rows fall back to their timetable slot; with
    no matching slot, their end remains two hours after opening.
    """
    scheduled_start = getattr(session, "scheduled_start", None)
    scheduled_end = getattr(session, "scheduled_end", None)
    if scheduled_start is not None and scheduled_end is not None:
        if scheduled_end <= scheduled_start:
            raise ValueError("Class end must be after start")
        return scheduled_start, scheduled_end

    offset = local_offset()
    opened_local = session.opened_at + offset
    slot = slot_on_day(slots, opened_local.date())
    if not slot:
        return None, session.opened_at + timedelta(hours=2)
    start, end = slot_bounds_local(slot, opened_local.date())
    return start - offset, end - offset


def session_end_utc(session, slots: list) -> datetime:
    """When this class finishes, as naive UTC."""
    return session_window_utc(session, slots)[1]


def session_checkin_state(session, slots: list, now_utc: datetime) -> str:
    """Return whether check-in is before, inside, or after the class window."""
    scheduled_start, scheduled_end = session_window_utc(session, slots)
    if scheduled_start is not None and now_utc < scheduled_start:
        return "before"
    if now_utc >= scheduled_end:
        return "ended"
    return "open"


def _all_slots():
    return [
        {"day": day, "start": t[0], "end": t[1], "room": room}
        for day in DAYS for t in TIMES for room in ROOMS
    ]


def conflicting_meetings(db, course):
    """Only semesters sharing calendar dates can compete for a weekly slot."""
    query = db.query(ClassMeeting).join(Course).outerjoin(AcademicSemester, Course.semester_id == AcademicSemester.id)
    term = course.semester
    overlaps = AcademicSemester.end_date >= (term.start_date if term else campus_now().date())
    if term:
        overlaps &= AcademicSemester.start_date <= term.end_date
    return query.filter(or_(Course.semester_id.is_(None), overlaps),
                        or_(ClassMeeting.retire_on.is_(None), ClassMeeting.retire_on > campus_now().date()))


def group_conflict(course, role, class_group, other) -> bool:
    """Whether `other` (a class_meetings row) shares students with a class of `course`/`role`/`class_group`: both in the same
    semester (or the same course) and either side is a Lecture, which every group attends, or both are the same group."""
    same = other.course_id == course.id or (course.semester_id is not None and other.course is not None
                                            and other.course.semester_id == course.semester_id)
    return same and (role == "Lecture" or other.role == "Lecture" or other.class_group == class_group)


def clashes(db, course, role, class_group, day, start, end, room, lecturer_id, meeting_id=None) -> list:
    """Every clash of one class placed at (day, start-end, room) with `lecturer_id`, as [(kind, message, other meeting id)],
    kind in room | teacher | group.

    The one clash rule (AC-08), used by auto-placement, manual timetable edits, teacher changes, semester date changes and
    readiness. Compared against the stored slot of every class whose semester shares dates with this one (conflicting_meetings):
    started semesters are locked, so their stored slot is the slot in force. Touching intervals do not clash."""
    found = []
    lo, hi = _hhmm_to_min(start), _hhmm_to_min(end)
    others = conflicting_meetings(db, course).filter(ClassMeeting.day == day)
    if meeting_id is not None:
        others = others.filter(ClassMeeting.id != meeting_id)
    for other in others.all():
        if not (lo < _hhmm_to_min(other.end) and _hhmm_to_min(other.start) < hi):
            continue
        when = f"{day} {other.start}-{other.end}"
        what = f"{other.course.course_code if other.course else ''} {other.role}{' ' + other.class_group if other.class_group else ''}".strip()
        if other.room == room:
            found.append(("room", f"Room {room} is already booked on {when} ({what}).", other.id))
        if lecturer_id and other.lecturer_id == lecturer_id:
            found.append(("teacher", f"This teacher already teaches {what} on {when}.", other.id))
        if group_conflict(course, role, class_group, other):
            found.append(("group", f"{class_group or 'All groups'} already {'have' if not class_group else 'has'} {what} on {when}.", other.id))
    return found


def meeting_clashes(db, meeting, lecturer_id=None, kinds=("room", "teacher", "group")) -> list:
    """clashes() for a stored class at its stored slot, optionally with another teacher."""
    teacher = meeting.lecturer_id if lecturer_id is None else lecturer_id
    return [c for c in clashes(db, meeting.course, meeting.role, meeting.class_group, meeting.day, meeting.start, meeting.end,
                               meeting.room, teacher, meeting.id) if c[0] in kinds]


def pick_slot_for_new(db: Session, course_id: str, lecturer_id, role: str, class_group=None) -> dict:
    """Pick one clash-free grid slot for a single new class: free room, free teacher, and none of the same students busy
    (group_conflict). Deterministic (seed 42). Raises ValueError if full."""
    course = db.get(Course, course_id)
    busy = set()
    for r in conflicting_meetings(db, course).all():
        # A manually edited lesson need not use a default grid interval.
        # Reserve each candidate interval it overlaps; touching remains allowed.
        students = group_conflict(course, role, class_group, r)
        for t in TIMES:
            if _hhmm_to_min(r.start) >= _hhmm_to_min(t[1]) or _hhmm_to_min(t[0]) >= _hhmm_to_min(r.end):
                continue
            busy.add((r.day, t, "room", r.room))
            if r.lecturer_id:
                busy.add((r.day, t, "teacher", r.lecturer_id))
            if students:
                busy.add((r.day, t, "group", None))
    slots = _all_slots()
    random.Random(42).shuffle(slots)
    for slot in slots:
        at = (slot["day"], (slot["start"], slot["end"]))
        if ((*at, "room", slot["room"]) in busy or (*at, "group", None) in busy
                or (lecturer_id and (*at, "teacher", lecturer_id) in busy)):
            continue
        return slot
    raise ValueError(f"Academic schedule slots are fully booked. No clash-free slot available for {role}"
                     f"{' ' + class_group if class_group else ''} ({course.course_code if course else course_id}).")
