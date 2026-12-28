"""Create categories."""

import sqlalchemy as sa

from alembic import op
from app.db.migration import require_downgrade_permission

revision = "adce2059aebd"
down_revision = "f0b81b596b0e"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "categories",
        sa.Column("name", sa.String(length=80), nullable=False),
        sa.Column("description", sa.String(length=500), nullable=True),
        sa.Column("is_active", sa.Boolean(), server_default=sa.text("true"), nullable=False),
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
                "char_length(name) BETWEEN 2 AND 80 AND char_length(b"
                "trim(name, U&'\\0009\\000A\\000B\\000C\\000D\\0020\\0085\\00"
                "A0\\1680\\2000\\2001\\2002\\2003\\2004\\2005\\2006\\2007\\2008"
                "\\2009\\200A\\2028\\2029\\202F\\205F\\3000')) > 0"
            ),
            name=op.f("ck_categories_name"),
        ),
        sa.CheckConstraint(
            "deactivated_at >= created_at", name=op.f("ck_categories_deactivation_time")
        ),
        sa.CheckConstraint(
            "is_active = (deactivated_at IS NULL)", name=op.f("ck_categories_activation")
        ),
        sa.CheckConstraint("updated_at >= created_at", name=op.f("ck_categories_timestamp_order")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_categories")),
    )
    op.create_index(
        "uq_categories_normalized_name",
        "categories",
        [
            sa.literal_column(
                "lower(btrim(normalize(name), U&'\\0009\\000A\\000B\\000C"
                "\\000D\\0020\\0085\\00A0\\1680\\2000\\2001\\2002\\2003\\2004\\2"
                "005\\2006\\2007\\2008\\2009\\200A\\2028\\2029\\202F\\205F\\300"
                '0\') COLLATE "und-x-icu")'
            )
        ],
        unique=True,
    )


def downgrade() -> None:
    require_downgrade_permission()
    op.drop_table("categories")
