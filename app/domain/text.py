UNICODE_WHITE_SPACE = (
    "\t\n\v\f\r \u0085\u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005"
    "\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000"
)


def database_text(value: str) -> str:
    if "\x00" in value:
        raise ValueError("Texto inválido.")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError("Texto inválido.") from None
    return value


def nonblank_text(value: str) -> str:
    if not value.strip(UNICODE_WHITE_SPACE):
        raise ValueError("Informe um texto que não seja vazio.")
    return database_text(value)
