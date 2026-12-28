from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import BigInteger, CheckConstraint, DateTime, ForeignKey, Identity, MetaData
from sqlalchemy import Enum as SQLEnum
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from sqlalchemy.sql import ColumnElement
from sqlalchemy.sql.expression import func, literal_column

# White_Space em Unicode, usado tanto para rejeitar texto vazio quanto para categorias.
WHITE_SPACE: ColumnElement[str] = literal_column(
    r"""U&'\0009\000A\000B\000C\000D\0020\0085\00A0\1680\2000\2001\2002"""
    r"""\2003\2004\2005\2006\2007\2008\2009\200A\2028\2029\202F\205F\3000'"""
)


class Base(DeclarativeBase):
    metadata = MetaData(
        naming_convention={
            "pk": "pk_%(table_name)s",
            "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
            "uq": "uq_%(table_name)s_%(column_0_name)s",
            "ck": "ck_%(table_name)s_%(constraint_name)s",
            "ix": "ix_%(table_name)s_%(column_0_name)s",
        }
    )


class IdentityMixin:
    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)


class CreatedAtMixin:
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class TimestampsMixin(CreatedAtMixin):
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


def reference(table: str) -> ForeignKey:
    return ForeignKey(f"{table}.id", ondelete="RESTRICT", onupdate="RESTRICT")


def varchar_enum(values: type[StrEnum], length: int) -> SQLEnum:
    return SQLEnum(
        values, native_enum=False, create_constraint=False, validate_strings=True, length=length
    )


def enum_check(column: str, values: type[StrEnum]) -> CheckConstraint:
    options = ", ".join(f"'{value}'" for value in values)
    return CheckConstraint(f"{column} IN ({options})", name=column)


def nonblank(column: str) -> str:
    return f"char_length(btrim({column}, {WHITE_SPACE})) > 0"


def normalized_category(value: Any) -> ColumnElement[str]:
    # O mesmo cálculo no PostgreSQL atende a busca de seeds e o índice funcional.
    return func.lower(func.btrim(func.normalize(value), WHITE_SPACE).collate("und-x-icu"))
