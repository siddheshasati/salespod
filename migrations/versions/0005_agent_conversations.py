"""Add persistent agent conversation sessions and turns.

Revision ID: 0005_agent_conversations
Revises: 0004_signal_events
Create Date: 2026-12-26
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy import inspect

revision: str = "0005_agent_conversations"
down_revision: str | Sequence[str] | None = "0004_signal_events"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    inspector = inspect(op.get_bind())
    if not inspector.has_table("agent_sessions"):
        op.create_table(
            "agent_sessions",
            sa.Column("id", sa.String(length=120), nullable=False),
            sa.Column("actor", sa.String(length=120), nullable=False),
            sa.Column("active_company_id", sa.String(length=36), nullable=True),
            sa.Column("active_deal_id", sa.String(length=36), nullable=True),
            sa.Column("active_lead_id", sa.String(length=36), nullable=True),
            sa.Column("pending_action_json", sa.JSON(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.PrimaryKeyConstraint("id"),
        )
    session_indexes = {
        index["name"] for index in inspect(op.get_bind()).get_indexes("agent_sessions")
    }
    if "ix_agent_sessions_updated_at" not in session_indexes:
        op.create_index(
            "ix_agent_sessions_updated_at", "agent_sessions", ["updated_at"], unique=False
        )

    if not inspector.has_table("agent_turns"):
        op.create_table(
            "agent_turns",
            sa.Column("id", sa.String(length=36), nullable=False),
            sa.Column("session_id", sa.String(length=120), nullable=False),
            sa.Column("role", sa.String(length=20), nullable=False),
            sa.Column("content", sa.Text(), nullable=False),
            sa.Column("intent", sa.String(length=80), nullable=True),
            sa.Column("tool_name", sa.String(length=80), nullable=True),
            sa.Column("guardrail_json", sa.JSON(), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.ForeignKeyConstraint(["session_id"], ["agent_sessions.id"]),
            sa.PrimaryKeyConstraint("id"),
        )
    turn_indexes = {index["name"] for index in inspect(op.get_bind()).get_indexes("agent_turns")}
    for index_name, column_name in (
        ("ix_agent_turns_session_id", "session_id"),
        ("ix_agent_turns_created_at", "created_at"),
    ):
        if index_name not in turn_indexes:
            op.create_index(index_name, "agent_turns", [column_name], unique=False)


def downgrade() -> None:
    op.drop_index("ix_agent_turns_created_at", table_name="agent_turns")
    op.drop_index("ix_agent_turns_session_id", table_name="agent_turns")
    op.drop_table("agent_turns")
    op.drop_index("ix_agent_sessions_updated_at", table_name="agent_sessions")
    op.drop_table("agent_sessions")
