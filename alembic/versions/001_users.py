"""Create users."""

import sqlalchemy as sa

from alembic import op
from app.db.migration import require_downgrade_permission

revision = "f0b81b596b0e"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "users",
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column("email", sa.String(length=254, collation="C"), nullable=False),
        sa.Column("password_hash", sa.Text(), nullable=False),
        sa.Column(
            "role",
            sa.Enum("REQUESTER", "AGENT", "ADMIN", name="userrole", native_enum=False, length=20),
            nullable=False,
        ),
        sa.Column("is_active", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("token_version", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.Column("deactivated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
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
                "char_length(btrim(email, U&'\\0009\\000A\\000B\\000C\\000"
                "D\\0020\\0085\\00A0\\1680\\2000\\2001\\2002\\2003\\2004\\2005\\"
                "2006\\2007\\2008\\2009\\200A\\2028\\2029\\202F\\205F\\3000'))"
                " > 0"
            ),
            name=op.f("ck_users_email_present"),
        ),
        sa.CheckConstraint(
            (
                "char_length(btrim(password_hash, U&'\\0009\\000A\\000B\\"
                "000C\\000D\\0020\\0085\\00A0\\1680\\2000\\2001\\2002\\2003\\20"
                "04\\2005\\2006\\2007\\2008\\2009\\200A\\2028\\2029\\202F\\205F"
                "\\3000')) > 0"
            ),
            name=op.f("ck_users_password_hash_present"),
        ),
        sa.CheckConstraint(
            (
                "char_length(name) BETWEEN 2 AND 120 AND char_length("
                "btrim(name, U&'\\0009\\000A\\000B\\000C\\000D\\0020\\0085\\0"
                "0A0\\1680\\2000\\2001\\2002\\2003\\2004\\2005\\2006\\2007\\200"
                "8\\2009\\200A\\2028\\2029\\202F\\205F\\3000')) > 0"
            ),
            name=op.f("ck_users_name"),
        ),
        sa.CheckConstraint("role IN ('REQUESTER', 'AGENT', 'ADMIN')", name=op.f("ck_users_role")),
        sa.CheckConstraint("deactivated_at >= created_at", name=op.f("ck_users_deactivation_time")),
        sa.CheckConstraint(
            "is_active = (deactivated_at IS NULL)", name=op.f("ck_users_activation")
        ),
        sa.CheckConstraint("token_version > 0", name=op.f("ck_users_token_version")),
        sa.CheckConstraint("updated_at >= created_at", name=op.f("ck_users_timestamp_order")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_users")),
        sa.UniqueConstraint("email", name=op.f("uq_users_email")),
    )


def downgrade() -> None:
    require_downgrade_permission()
    op.drop_table("users")
