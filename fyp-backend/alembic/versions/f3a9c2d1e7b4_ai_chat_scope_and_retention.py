"""AI chat scope revalidation, semester retention and structured answers

Adds nullable columns only; existing chats keep their rows. Chats saved before this revision have no scope keys,
so the assistant hides them (fail closed) instead of guessing their scope. Existing embedding data is untouched.

Revision ID: f3a9c2d1e7b4
Revises: e65f4d09a321
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision: str = "f3a9c2d1e7b4"
down_revision: Union[str, None] = "e65f4d09a321"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("ai_chat_sessions", sa.Column("scope_keys", postgresql.JSONB(astext_type=sa.Text()), nullable=True))
    op.add_column("ai_chat_sessions", sa.Column("expires_on", sa.Date(), nullable=True))
    op.create_index("ix_ai_chat_sessions_expires_on", "ai_chat_sessions", ["expires_on"])
    op.add_column("ai_chat_messages", sa.Column("payload", postgresql.JSONB(astext_type=sa.Text()), nullable=True))


def downgrade() -> None:
    op.drop_column("ai_chat_messages", "payload")
    op.drop_index("ix_ai_chat_sessions_expires_on", table_name="ai_chat_sessions")
    op.drop_column("ai_chat_sessions", "expires_on")
    op.drop_column("ai_chat_sessions", "scope_keys")
