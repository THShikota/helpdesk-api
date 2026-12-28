from unicodedata import normalize

from email_validator import EmailNotValidError, validate_email


def canonical_email(email: str) -> str:
    candidate = normalize("NFC", email.strip().lower())
    try:
        validated = validate_email(candidate, check_deliverability=False)
    except EmailNotValidError:
        raise ValueError("E-mail inválido.") from None
    result = normalize("NFC", validated.normalized.lower())
    if len(result) > 254:
        raise ValueError("E-mail excede o limite de 254 caracteres.")
    return result
