import re

from sqlalchemy import Index
from sqlalchemy.sql import ClauseElement
from sqlalchemy.sql.schema import SchemaItem

CATEGORY_INDEX = "uq_categories_normalized_name"
_TEXT_LITERAL = re.compile(r"U&'((?:\\[0-9a-f]{4})+)'|'([^']*)'", re.IGNORECASE)
_CATEGORY_EXPRESSION = re.compile(
    r"lower\(\(*btrim\(normalize\((?:name|\(name\))(?:,@nfc)?\),@trim\)"
    r"\)*collateund-x-icu\)*\)"
)


def category_trim_characters(sql: str) -> str | None:
    """Lê a forma emitida pelo modelo e a forma canônica refletida pelo PostgreSQL."""
    literals: list[str] = []

    def replace_literal(match: re.Match[str]) -> str:
        encoded, decoded = match.groups()
        value = (
            "".join(chr(int(code, 16)) for code in encoded.split("\\")[1:])
            if encoded is not None
            else decoded
        )
        literals.append(value)
        return f"@{len(literals) - 1}"

    formula = _TEXT_LITERAL.sub(replace_literal, sql).lower()
    formula = re.sub(
        r'\s+|"|::text\b|\b(?:public\.categories|categories|pg_catalog)\.', "", formula
    )
    if len(literals) == 1:
        formula = formula.replace("@0", "@trim").replace(",nfc)", ",@nfc)")
    elif len(literals) == 2 and literals[0] == "NFC":
        formula = formula.replace("@0", "@nfc").replace("@1", "@trim")
    else:
        return None
    return literals[-1] if _CATEGORY_EXPRESSION.fullmatch(formula) else None


def _trim_signature(index: Index) -> str | None:
    if (
        index.table is None
        or index.table.name != "categories"
        or not index.unique
        or len(index.expressions) != 1
    ):
        return None
    options = index.dialect_options["postgresql"]
    if options["using"] not in (False, None, "btree") or any(
        isinstance(value, ClauseElement) or bool(value)
        for key, value in options.items()
        if key != "using"
    ):
        return None
    expression = index.expressions[0]
    if isinstance(expression, str):
        return None
    return category_trim_characters(
        str(expression.compile(compile_kwargs={"literal_binds": True, "include_table": False}))
    )


def include_object(
    item: SchemaItem,
    name: str | None,
    type_: str,
    reflected: bool,
    compare_to: SchemaItem | None,
) -> bool:
    # Só substitui a comparação do Alembic para expressões já verificadas como equivalentes.
    if (
        type_ == "index"
        and name == CATEGORY_INDEX
        and isinstance(item, Index)
        and isinstance(compare_to, Index)
    ):
        signature = _trim_signature(item)
        return signature is None or signature != _trim_signature(compare_to)
    return True
