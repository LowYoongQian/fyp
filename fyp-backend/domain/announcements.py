"""Who may see which announcement, and how one is serialised.

The student view and the staff view ran two near-identical 60-line copies of this,
differing only in which role they exclude and how a programme is matched. Two copies of
a visibility rule is two chances for one of them to drift and leak a notice to the wrong
audience.

Targeting is scope x role. Scope decides the audience set (everyone / one programme /
one course); role decides whether students, staff, or both are addressed. "all" on
either axis means unrestricted on that axis.
"""
from datetime import datetime

from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from db.models import Announcement, Course, Lecturer, UserNotification
from domain.risk_access import may_notify
from utils.db_helpers import my_course_ids
from utils.timeutil import iso_utc, utcnow

# High first. Anything unrecognised sorts as Medium so a typo cannot bury a notice.
_PRIORITY_WEIGHT = {"High": 3, "Medium": 2, "Low": 1}
_DEFAULT_PRIORITY_WEIGHT = 2


def visible_announcements(db: Session, role: str, prog_codes, course_codes,
                          course_groups: dict[str, set[str]] | None = None, recipient_user_id: str | None = None) -> list:
    """Published, in-window announcements addressed to this viewer, best first.

    role: "students" or "staff" — the audience the caller belongs to. An announcement
    aimed at the other audience is excluded; "all" reaches both.
    prog_codes / course_codes: the viewer's programme and course codes, compared
    case-insensitively. A student has one programme; a lecturer can have several.
    recipient_user_id: the student reading; a course notice whose lecturer has since lost that course still shows to a student who already received it.
    """
    now = utcnow()
    other_audience = "staff" if role == "students" else "students"

    # Draft and publication window are filtered in SQL — they are row predicates, and
    # loading every announcement to drop most of them in Python got slower with every
    # notice ever written.
    rows = db.query(Announcement).filter(
        Announcement.is_draft == False,  # noqa: E712
        or_(Announcement.publish_start == None, Announcement.publish_start <= now),  # noqa: E711
        or_(Announcement.publish_end == None, Announcement.publish_end > now),  # noqa: E711
    ).all()

    progs = {p.upper() for p in prog_codes if p}
    courses = {c.upper() for c in course_codes if c}

    def addressed(a) -> bool:
        if (a.target_role or "all") == other_audience:
            return False
        scope = a.target_scope or "all"
        if scope == "all":
            return True
        if scope == "programme":
            return bool(a.target_programme_code) and a.target_programme_code.upper() in progs
        if scope == "course":
            code = (a.target_course_code or "").upper()
            if not code or code not in courses:
                return False
            group = (getattr(a, "target_group", None) or "all").upper()
            if role == "students" and group != "ALL":
                groups = (course_groups or {}).get(code, set())
                return group in {str(value).upper() for value in groups}
            return True
        return False

    shown = [a for a in rows if addressed(a)]
    if role == "students":
        revoked = _revoked_course_notices(db, shown)
        if revoked and recipient_user_id:
            delivered = {key for (key,) in db.query(UserNotification.dedupe_key).filter(
                UserNotification.user_id == recipient_user_id,
                UserNotification.dedupe_key.in_([f"announcement:{notice_id}" for notice_id in revoked]))}
            revoked = {notice_id for notice_id in revoked if f"announcement:{notice_id}" not in delivered}
        shown = [a for a in shown if a.id not in revoked]
    return sorted(
        shown,
        key=lambda a: (_PRIORITY_WEIGHT.get(a.priority, _DEFAULT_PRIORITY_WEIGHT),
                       a.created_at or datetime.min),
        reverse=True,
    )


def _revoked_course_notices(db: Session, rows) -> set:
    """Ids of course notices whose publisher may no longer address that course and group.

    Checked whenever a notice is delivered, so a scheduled notice does not go out after its publisher loses the course.
    A notice stays deliverable while its publisher still holds a teaching assignment covering its audience (a Lecture
    covers "all", otherwise that group), or still meets the earlier rule (designation "lecturer" and assigned to the
    course), so notices published before 2026-12-02 keep exactly the audience they had. Notices by someone without a
    staff profile (an administrator) are not checked here."""
    allowed: dict = {}
    revoked = set()
    for a in rows:
        if a.target_scope != "course" or not a.creator_user_id:
            continue
        key = (a.creator_user_id, (a.target_course_code or "").upper(), a.target_group or "all")
        if key not in allowed:
            allowed[key] = _may_still_publish(db, *key)
        if allowed[key] is False:
            revoked.add(a.id)
    return revoked


def _may_still_publish(db: Session, creator_user_id, course_code: str, target_group: str):
    lecturer = db.query(Lecturer).filter(Lecturer.user_id == creator_user_id).first()
    if lecturer is None:
        return None
    course = db.query(Course).filter(func.upper(Course.course_code) == course_code).first() if course_code else None
    if course is None:
        return False
    earlier_rule = (lecturer.role or "").strip().lower() == "lecturer" and course.id in my_course_ids(db, lecturer.id)
    return earlier_rule or may_notify(db, lecturer.id, course.id, target_group)


def announcement_dict(a) -> dict:
    """The wire shape both client apps read. Defined once so a new field cannot appear
    on one screen and be missing on the other."""
    return {
        "id": a.id,
        "title": a.title,
        "content": a.content,
        "faculty": a.faculty,
        "department": a.department,
        "created_at": iso_utc(a.created_at),
        "priority": a.priority,
        "publisher": a.publisher,
        "image_base64": a.image_base64,
        "publish_start": iso_utc(a.publish_start),
        "publish_end": iso_utc(a.publish_end),
        "target_scope": a.target_scope,
        "target_role": a.target_role,
        "target_programme_code": a.target_programme_code,
        "target_course_code": a.target_course_code,
        "target_group": getattr(a, "target_group", None),
        "attachment_name": getattr(a, "attachment_name", None),
        "attachment_mime_type": getattr(a, "attachment_mime_type", None),
        "attachment_size": getattr(a, "attachment_size", None),
        "external_link": getattr(a, "external_link", None),
        "creator_user_id": getattr(a, "creator_user_id", None),
    }
