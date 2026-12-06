"""Academic Model V2 (Minimal Academic Fix): explicit semester groups, one class per course + type + group, one enrolment per
student + course.

DB-1 semester_groups: a group exists before and without members, carries teaching, and is deleted only when empty.
DB-2 members reference their group, so the database refuses a member in a missing group and deleting a non-empty group.
DB-3 at most one active Lecture per course and one Tutorial/Practical per course + group.
DB-4 one enrolment per student and course (the enrolment sync relies on it).
DB-5 academic_semesters.operational: readiness frozen at the start date (D-1). NULL = not started or not yet evaluated (fails closed).
DB-6 a class session can only be inserted for a course whose semester is operational, so no code path (lifecycle loop, manual
     open, replacement, scripts) can create a class, and therefore an absence, in a semester that is not running.

The upgrade runs in one transaction (env.py), so a failed upgrade leaves the schema untouched. It refuses, with a readable
count, a database that already holds duplicate enrolments or duplicate active classes instead of failing on an opaque index error.

Revision ID: a3d5f7b9c1e2
Revises: b7e2c4d9a613
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision: str = "a3d5f7b9c1e2"
down_revision: Union[str, None] = "b7e2c4d9a613"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _count(sql: str) -> int:
    return op.get_bind().execute(sa.text(sql)).scalar() or 0


def upgrade() -> None:
    duplicates = _count("SELECT count(*) FROM (SELECT 1 FROM enrolments WHERE student_id IS NOT NULL AND course_id IS NOT NULL "
                        "GROUP BY student_id, course_id HAVING count(*) > 1) d")
    classes = _count("SELECT count(*) FROM (SELECT 1 FROM class_meetings WHERE retire_on IS NULL "
                     "GROUP BY course_id, role, COALESCE(class_group, '') HAVING count(*) > 1) d")
    if duplicates or classes:
        raise RuntimeError(f"Academic Model V2 needs one enrolment per student and course and one active class per course, type and group; "
                           f"found {duplicates} duplicated enrolment pair(s) and {classes} duplicated class(es). Resolve them, then upgrade again.")

    # DB-1
    op.create_table(
        "semester_groups",
        sa.Column("id", postgresql.UUID(as_uuid=False), primary_key=True),
        sa.Column("semester_id", postgresql.UUID(as_uuid=False), sa.ForeignKey("academic_semesters.id", ondelete="CASCADE"), nullable=False),
        sa.Column("class_group", sa.String(16), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("semester_id", "class_group", name="uq_semester_groups_name"),
    )
    # Backfill (dev/QA databases only; production is reset first): every group a semester already uses.
    op.execute("""
        INSERT INTO semester_groups (id, semester_id, class_group)
        SELECT gen_random_uuid(), semester_id, class_group FROM (
            SELECT semester_id, class_group FROM semester_group_members
            UNION SELECT c.semester_id, e.class_group FROM enrolments e JOIN courses c ON c.id = e.course_id
                WHERE c.semester_id IS NOT NULL AND e.class_group IS NOT NULL AND length(e.class_group) <= 16
            UNION SELECT c.semester_id, m.class_group FROM class_meetings m JOIN courses c ON c.id = m.course_id
                WHERE c.semester_id IS NOT NULL AND m.class_group IS NOT NULL AND length(m.class_group) <= 16
        ) used
    """)
    # DB-2: NO ACTION, so deleting a semester (which cascades to both tables in one statement) still works.
    op.create_foreign_key("fk_semester_group_members_group", "semester_group_members", "semester_groups",
                          ["semester_id", "class_group"], ["semester_id", "class_group"])
    # DB-3
    op.execute("CREATE UNIQUE INDEX uq_class_meetings_class ON class_meetings (course_id, role, COALESCE(class_group, '')) "
               "WHERE retire_on IS NULL")
    # DB-4
    op.create_unique_constraint("uq_enrolment_student_course", "enrolments", ["student_id", "course_id"])
    # DB-5: semesters already started keep running (dev/QA data only); upcoming ones are frozen at their start.
    op.add_column("academic_semesters", sa.Column("operational", sa.Boolean(), nullable=True))
    op.execute("UPDATE academic_semesters SET operational = TRUE WHERE start_date <= (now() AT TIME ZONE 'Asia/Kuala_Lumpur')::date")
    # DB-6
    op.execute("""
        CREATE FUNCTION require_operational_semester() RETURNS trigger LANGUAGE plpgsql SET search_path = pg_catalog, public AS $$
        BEGIN
            IF NOT EXISTS (SELECT 1 FROM courses c JOIN academic_semesters s ON s.id = c.semester_id
                           WHERE c.id = NEW.course_id AND s.operational IS TRUE) THEN
                RAISE EXCEPTION USING ERRCODE = 'check_violation',
                    MESSAGE = 'A class session needs a course in a running semester (setup completed by its start date).';
            END IF;
            RETURN NEW;
        END $$;
        CREATE TRIGGER class_session_operational BEFORE INSERT ON class_sessions
            FOR EACH ROW EXECUTE FUNCTION require_operational_semester();
    """)


def downgrade() -> None:
    op.execute("DROP TRIGGER class_session_operational ON class_sessions")
    op.execute("DROP FUNCTION require_operational_semester()")
    op.drop_column("academic_semesters", "operational")
    op.drop_constraint("uq_enrolment_student_course", "enrolments", type_="unique")
    op.execute("DROP INDEX uq_class_meetings_class")
    op.drop_constraint("fk_semester_group_members_group", "semester_group_members", type_="foreignkey")
    op.drop_table("semester_groups")
