import pytest
from sqlalchemy import Column, Index, MetaData, String, Table, literal_column, text

from app.db.index_comparison import CATEGORY_INDEX, category_trim_characters, include_object

MODEL = r"""lower(btrim(normalize(name), U&'\0009\0020\00A0') COLLATE "und-x-icu")"""
REFLECTED = (
    """lower((btrim(NORMALIZE((name)::text, NFC), '\t \u00a0'::text) COLLATE "und-x-icu"))"""
)


def category_index(sql: str, *, unique: bool = True, conditional: bool = False) -> Index:
    table = Table("categories", MetaData(), Column("name", String))
    options = {"postgresql_where": text("name IS NOT NULL")} if conditional else {}
    index = Index(CATEGORY_INDEX, literal_column(sql), unique=unique, **options)
    table.append_constraint(index)
    return index


def test_icu_index_accepts_equivalent_postgresql_representation() -> None:
    assert category_trim_characters(MODEL) == category_trim_characters(REFLECTED) == "\t \u00a0"
    assert not include_object(
        category_index(REFLECTED), CATEGORY_INDEX, "index", True, category_index(MODEL)
    )


@pytest.mark.parametrize(
    ("sql", "unique", "conditional"),
    [
        (REFLECTED.replace("und-x-icu", "C"), True, False),
        (REFLECTED.replace("NFC", "NFKC"), True, False),
        (REFLECTED.replace("\u00a0", ""), True, False),
        (REFLECTED, False, False),
        (REFLECTED, True, True),
    ],
)
def test_icu_index_keeps_real_differences_visible(sql, unique, conditional) -> None:
    assert include_object(
        category_index(sql, unique=unique, conditional=conditional),
        CATEGORY_INDEX,
        "index",
        True,
        category_index(MODEL),
    )
