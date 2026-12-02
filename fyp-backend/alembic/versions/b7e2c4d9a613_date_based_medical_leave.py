"""Date-based medical leave: attendance_requests.course_id may be NULL (= every course the student is enrolled in)

Only a leave period may omit the course: a NULL course needs request_type 'leave', no class and both dates. Every
existing row keeps its course, so no earlier application widens. Downgrade never deletes or rewrites a date-based
application; it refuses while one exists (keep this revision and fix forward instead).

Revision ID: b7e2c4d9a613
Revises: f3a9c2d1e7b4
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision: str = "b7e2c4d9a613"
down_revision: Union[str, None] = "f3a9c2d1e7b4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

SCOPE = ("course_id IS NOT NULL OR (request_type = 'leave' AND session_id IS NULL "
         "AND start_date IS NOT NULL AND end_date IS NOT NULL)")


def upgrade() -> None:
    op.alter_column("attendance_requests", "course_id", existing_type=postgresql.UUID(as_uuid=False), nullable=True)
    op.create_check_constraint("ck_attendance_request_scope", "attendance_requests", SCOPE)


def downgrade() -> None:
    date_based = op.get_bind().execute(sa.text("SELECT count(*) FROM attendance_requests WHERE course_id IS NULL")).scalar()
    if date_based:
        raise RuntimeError(f"{date_based} date-based medical leave application(s) have no single course; refusing to downgrade. "
                           "Keep revision b7e2c4d9a613 and roll back application code only to a build that still reads them.")
    op.drop_constraint("ck_attendance_request_scope", "attendance_requests", type_="check")
    op.alter_column("attendance_requests", "course_id", existing_type=postgresql.UUID(as_uuid=False), nullable=False)
