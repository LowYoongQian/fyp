"""A semester's groups, members and carry-forward (Academic Model V2 #11-#15). Enrolments follow membership; there is no
per-course enrolment or group route any more."""
from uuid import UUID

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from db.database import get_db
from db.models import User
from domain import programme_groups as groups
from utils.security import require_admin

router = APIRouter(tags=["Programme Groups"])


class GroupPreview(BaseModel):
    source_semester_id: UUID
    target_semester_id: UUID


class GroupPlanRow(BaseModel):
    student_id: UUID
    class_group: str = Field(min_length=2, max_length=16)


class GroupPlan(BaseModel):
    source_semester_id: UUID
    fingerprint: str = Field(min_length=64, max_length=64)
    rows: list[GroupPlanRow] = Field(max_length=2000)


class GroupChange(BaseModel):
    class_group: str = Field(min_length=2, max_length=16)


@router.post("/admin/semesters/group-preview")
def preview_groups(body: GroupPreview, db: Session = Depends(get_db), current_user: User = Depends(require_admin)):
    """Read-only carry-forward plan with its fingerprint and the groups the target would gain."""
    return groups.build_group_preview(db, body.source_semester_id, body.target_semester_id)


@router.post("/admin/semesters/{semester_id}/groups")
def save_groups(semester_id: UUID, body: GroupPlan, db: Session = Depends(get_db), current_user: User = Depends(require_admin)):
    """Carry-forward confirm: the fingerprint and a subset of the preview's rows, all or nothing."""
    return groups.apply_group_plan(db, current_user, semester_id, body.source_semester_id, body.fingerprint,
                                   [row.model_dump() for row in body.rows])


@router.get("/admin/semesters/{semester_id}/groups")
def group_roster(semester_id: UUID, db: Session = Depends(get_db), current_user: User = Depends(require_admin)):
    return groups.roster(db, groups.semester_or_404(db, semester_id))


@router.put("/admin/semesters/{semester_id}/groups/{student_id}")
def place_in_group(semester_id: UUID, student_id: UUID, body: GroupChange, db: Session = Depends(get_db),
                   current_user: User = Depends(require_admin)):
    """Add or move a student: membership and every semester enrolment together."""
    return groups.place_student(db, current_user, semester_id, student_id, body.class_group)


@router.delete("/admin/semesters/{semester_id}/groups/{student_id}")
def remove_from_group(semester_id: UUID, student_id: UUID, db: Session = Depends(get_db), current_user: User = Depends(require_admin)):
    return groups.remove_student(db, current_user, semester_id, student_id)


@router.post("/admin/semesters/{semester_id}/class-groups", status_code=201)
def add_class_group(semester_id: UUID, db: Session = Depends(get_db), current_user: User = Depends(require_admin)):
    """Add the next group (G1, G2, ...)."""
    return groups.create_group(db, current_user, semester_id)


@router.delete("/admin/semesters/{semester_id}/class-groups/{class_group}")
def delete_class_group(semester_id: UUID, class_group: str, db: Session = Depends(get_db), current_user: User = Depends(require_admin)):
    return groups.delete_group(db, current_user, semester_id, class_group)
