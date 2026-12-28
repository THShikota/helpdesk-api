"""Create sla_policies, ticket_slas."""

import sqlalchemy as sa

from alembic import op
from app.db.migration import require_downgrade_permission

revision = "5bbec18b994f"
down_revision = "f921a983b0a3"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "sla_policies",
        sa.Column(
            "priority",
            sa.Enum(
                "LOW",
                "MEDIUM",
                "HIGH",
                "CRITICAL",
                name="ticketpriority",
                native_enum=False,
                length=10,
            ),
            nullable=False,
        ),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("first_response_minutes", sa.Integer(), nullable=False),
        sa.Column("resolution_minutes", sa.Integer(), nullable=False),
        sa.Column("is_active", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("created_by", sa.BigInteger(), nullable=False),
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "priority IN ('LOW', 'MEDIUM', 'HIGH', 'CRITICAL')",
            name=op.f("ck_sla_policies_priority"),
        ),
        sa.CheckConstraint(
            "first_response_minutes > 0 AND resolution_minutes >= first_response_minutes",
            name=op.f("ck_sla_policies_deadlines"),
        ),
        sa.CheckConstraint("version > 0", name=op.f("ck_sla_policies_version")),
        sa.ForeignKeyConstraint(
            ["created_by"],
            ["users.id"],
            name=op.f("fk_sla_policies_created_by_users"),
            onupdate="RESTRICT",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_sla_policies")),
        sa.UniqueConstraint("priority", "version", name="uq_sla_policies_priority_version"),
    )
    op.create_index(
        "uq_sla_policies_active_priority",
        "sla_policies",
        ["priority"],
        unique=True,
        postgresql_where=sa.text("is_active = true"),
    )
    op.create_table(
        "ticket_slas",
        sa.Column("ticket_id", sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column("response_policy_id", sa.BigInteger(), nullable=False),
        sa.Column("resolution_policy_id", sa.BigInteger(), nullable=False),
        sa.Column("first_response_due_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("resolution_due_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("first_response_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("first_response_met", sa.Boolean(), nullable=True),
        sa.Column("resolution_met", sa.Boolean(), nullable=True),
        sa.Column("evaluation_stopped_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            (
                "(first_response_at IS NULL AND first_response_met IS"
                " NULL) OR (first_response_at IS NOT NULL AND first_r"
                "esponse_met IS NOT NULL AND first_response_met = (fi"
                "rst_response_at <= first_response_due_at))"
            ),
            name=op.f("ck_ticket_slas_response_result"),
        ),
        sa.CheckConstraint(
            (
                "updated_at >= created_at AND first_response_due_at >"
                "= created_at AND resolution_due_at >= created_at AND"
                " (first_response_at IS NULL OR first_response_at >= "
                "created_at) AND (evaluation_stopped_at IS NULL OR ev"
                "aluation_stopped_at >= created_at) AND (evaluation_s"
                "topped_at IS NULL OR first_response_at IS NULL OR fi"
                "rst_response_at <= evaluation_stopped_at)"
            ),
            name=op.f("ck_ticket_slas_timestamp_order"),
        ),
        sa.ForeignKeyConstraint(
            ["resolution_policy_id"],
            ["sla_policies.id"],
            name=op.f("fk_ticket_slas_resolution_policy_id_sla_policies"),
            onupdate="RESTRICT",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["response_policy_id"],
            ["sla_policies.id"],
            name=op.f("fk_ticket_slas_response_policy_id_sla_policies"),
            onupdate="RESTRICT",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["ticket_id"],
            ["tickets.id"],
            name=op.f("fk_ticket_slas_ticket_id_tickets"),
            onupdate="RESTRICT",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("ticket_id", name=op.f("pk_ticket_slas")),
    )
    op.create_index(
        "ix_ticket_slas_pending_resolution",
        "ticket_slas",
        ["resolution_due_at"],
        unique=False,
        postgresql_where=sa.text("resolution_met IS NULL AND evaluation_stopped_at IS NULL"),
    )
    op.create_index(
        "ix_ticket_slas_pending_response",
        "ticket_slas",
        ["first_response_due_at"],
        unique=False,
        postgresql_where=sa.text("first_response_at IS NULL AND evaluation_stopped_at IS NULL"),
    )


def downgrade() -> None:
    require_downgrade_permission()
    op.drop_table("ticket_slas")
    op.drop_table("sla_policies")
