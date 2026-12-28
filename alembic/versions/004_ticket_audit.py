"""Create ticket_interactions, ticket_history."""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op
from app.db.migration import require_downgrade_permission

revision = "f921a983b0a3"
down_revision = "55348a70296f"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "ticket_interactions",
        sa.Column("ticket_id", sa.BigInteger(), nullable=False),
        sa.Column("author_id", sa.BigInteger(), nullable=False),
        sa.Column(
            "interaction_type",
            sa.Enum(
                "PUBLIC_COMMENT",
                "INTERNAL_NOTE",
                name="interactiontype",
                native_enum=False,
                length=20,
            ),
            nullable=False,
        ),
        sa.Column(
            "origin",
            sa.Enum("MANUAL", "RESOLUTION", name="interactionorigin", native_enum=False),
            nullable=False,
        ),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            (
                "((origin = 'MANUAL' AND char_length(content) BETWEEN"
                " 1 AND 3000) OR (origin = 'RESOLUTION' AND interacti"
                "on_type = 'PUBLIC_COMMENT' AND char_length(content) "
                "BETWEEN 10 AND 5000)) AND char_length(btrim(content,"
                " U&'\\0009\\000A\\000B\\000C\\000D\\0020\\0085\\00A0\\1680\\20"
                "00\\2001\\2002\\2003\\2004\\2005\\2006\\2007\\2008\\2009\\200A"
                "\\2028\\2029\\202F\\205F\\3000')) > 0"
            ),
            name=op.f("ck_ticket_interactions_content_by_origin"),
        ),
        sa.CheckConstraint(
            "interaction_type IN ('PUBLIC_COMMENT', 'INTERNAL_NOTE')",
            name=op.f("ck_ticket_interactions_interaction_type"),
        ),
        sa.CheckConstraint(
            "origin IN ('MANUAL', 'RESOLUTION')", name=op.f("ck_ticket_interactions_origin")
        ),
        sa.ForeignKeyConstraint(
            ["author_id"],
            ["users.id"],
            name=op.f("fk_ticket_interactions_author_id_users"),
            onupdate="RESTRICT",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["ticket_id"],
            ["tickets.id"],
            name=op.f("fk_ticket_interactions_ticket_id_tickets"),
            onupdate="RESTRICT",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_ticket_interactions")),
    )
    op.create_index(
        "ix_ticket_interactions_ticket_created_id",
        "ticket_interactions",
        ["ticket_id", "created_at", "id"],
        unique=False,
    )
    op.create_table(
        "ticket_history",
        sa.Column("ticket_id", sa.BigInteger(), nullable=False),
        sa.Column("actor_id", sa.BigInteger(), nullable=False),
        sa.Column(
            "event_type",
            sa.Enum(
                "TICKET_CREATED",
                "TICKET_UPDATED",
                "TICKET_ASSIGNED",
                "TICKET_REASSIGNED",
                "PRIORITY_CHANGED",
                "STATUS_CHANGED",
                "PUBLIC_COMMENT_ADDED",
                "INTERNAL_NOTE_ADDED",
                "TICKET_RESOLVED",
                "TICKET_REOPENED",
                "TICKET_CLOSED",
                "TICKET_CANCELED",
                name="historyevent",
                native_enum=False,
                length=40,
            ),
            nullable=False,
        ),
        sa.Column(
            "visibility",
            sa.Enum("PUBLIC", "INTERNAL", name="historyvisibility", native_enum=False, length=10),
            nullable=False,
        ),
        sa.Column(
            "previous_values",
            postgresql.JSONB(none_as_null=True),
            nullable=True,
        ),
        sa.Column("new_values", postgresql.JSONB(none_as_null=True), nullable=True),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            (
                "event_type IN ('TICKET_CREATED', 'TICKET_UPDATED', '"
                "TICKET_ASSIGNED', 'TICKET_REASSIGNED', 'PRIORITY_CHA"
                "NGED', 'STATUS_CHANGED', 'PUBLIC_COMMENT_ADDED', 'IN"
                "TERNAL_NOTE_ADDED', 'TICKET_RESOLVED', 'TICKET_REOPE"
                "NED', 'TICKET_CLOSED', 'TICKET_CANCELED')"
            ),
            name=op.f("ck_ticket_history_event_type"),
        ),
        sa.CheckConstraint(
            "new_values IS NULL OR jsonb_typeof(new_values) = 'object'",
            name=op.f("ck_ticket_history_new_values_object"),
        ),
        sa.CheckConstraint(
            "previous_values IS NULL OR jsonb_typeof(previous_values) = 'object'",
            name=op.f("ck_ticket_history_previous_values_object"),
        ),
        sa.CheckConstraint(
            "visibility IN ('PUBLIC', 'INTERNAL')", name=op.f("ck_ticket_history_visibility")
        ),
        sa.ForeignKeyConstraint(
            ["actor_id"],
            ["users.id"],
            name=op.f("fk_ticket_history_actor_id_users"),
            onupdate="RESTRICT",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["ticket_id"],
            ["tickets.id"],
            name=op.f("fk_ticket_history_ticket_id_tickets"),
            onupdate="RESTRICT",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_ticket_history")),
    )
    op.create_index(
        "ix_ticket_history_ticket_created_id",
        "ticket_history",
        ["ticket_id", "created_at", "id"],
        unique=False,
    )


def downgrade() -> None:
    require_downgrade_permission()
    op.drop_table("ticket_history")
    op.drop_table("ticket_interactions")
