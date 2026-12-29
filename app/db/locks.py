from sqlalchemy import text
from sqlalchemy.orm import Session

ADVISORY_NAMESPACE = 0x484C5044
ADMINISTRATION_LOCK = 1
SLA_PUBLICATION_LOCK = 2


def lock_domain(session: Session, domain: int) -> None:
    session.execute(
        text("SELECT pg_advisory_xact_lock(:namespace, :domain)"),
        {"namespace": ADVISORY_NAMESPACE, "domain": domain},
    )
