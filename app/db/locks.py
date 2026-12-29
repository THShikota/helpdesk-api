from sqlalchemy import text
from sqlalchemy.orm import Session

ADVISORY_NAMESPACE = 0x484C5044
ADMINISTRATION_LOCK = 1
SLA_PUBLICATION_LOCK = 2


def lock_domain(session: Session, domain: int, *, shared: bool = False) -> None:
    statement = (
        "SELECT pg_advisory_xact_lock_shared(:namespace, :domain)"
        if shared
        else "SELECT pg_advisory_xact_lock(:namespace, :domain)"
    )
    session.execute(
        text(statement),
        {"namespace": ADVISORY_NAMESPACE, "domain": domain},
    )
