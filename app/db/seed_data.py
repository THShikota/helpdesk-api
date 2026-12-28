from dataclasses import dataclass, field
from datetime import timedelta

from pwdlib import PasswordHash
from pwdlib.hashers.argon2 import Argon2Hasher
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app.db.base import normalized_category
from app.domain.enums import TicketPriority, UserRole
from app.domain.identity import canonical_email
from app.models import Category, SLAPolicy, Ticket, User

INITIAL_CATEGORIES = (
    "Hardware",
    "Software",
    "Redes e conectividade",
    "Acessos e permissões",
    "Banco de dados",
    "Sistemas corporativos",
    "Outros",
)
INITIAL_SLA = {
    TicketPriority.LOW: (480, 4320),
    TicketPriority.MEDIUM: (240, 2880),
    TicketPriority.HIGH: (120, 1440),
    TicketPriority.CRITICAL: (30, 240),
}
ADVISORY_NAMESPACE = 0x484C5044
ADMINISTRATION_LOCK = 1
SLA_PUBLICATION_LOCK = 2
PASSWORD_HASH = PasswordHash((Argon2Hasher(memory_cost=65_536, time_cost=3, parallelism=4),))


class SeedError(RuntimeError):
    """A inicialização requer intervenção do operador."""


@dataclass(frozen=True)
class AdminCredentials:
    name: str
    email: str
    password: str = field(repr=False)

    def __post_init__(self) -> None:
        if not 2 <= len(self.name.strip()) <= 120:
            raise SeedError("O nome deve ter de 2 a 120 caracteres.")
        if not 15 <= len(self.password) <= 128 or self.password.isspace():
            raise SeedError("A senha deve ter de 15 a 128 caracteres e conteúdo não vazio.")
        object.__setattr__(self, "name", self.name.strip())
        try:
            email = canonical_email(self.email)
        except ValueError as exc:
            raise SeedError(str(exc)) from None
        object.__setattr__(self, "email", email)


@dataclass(frozen=True)
class SeedSummary:
    admin_created: bool
    categories_created: int
    policies_created: int


def active_admin_id(session: Session, *, lock: bool = False) -> int | None:
    command = select(User.id).where(User.role == UserRole.ADMIN, User.is_active).order_by(User.id)
    if lock:
        command = command.with_for_update()
    return session.scalar(command.limit(1))


def _lock_domain(session: Session, domain: int) -> None:
    session.execute(
        text("SELECT pg_advisory_xact_lock(:namespace, :domain)"),
        {"namespace": ADVISORY_NAMESPACE, "domain": domain},
    )


def _ensure_admin(session: Session, credentials: AdminCredentials | None) -> tuple[int, bool]:
    admin_id = active_admin_id(session, lock=True)
    if admin_id is not None:
        return admin_id, False
    if credentials is None:
        raise SeedError("Forneça os dados do primeiro administrador de forma interativa.")
    if session.scalar(select(User.id).where(User.email == credentials.email)) is not None:
        raise SeedError("O e-mail já está cadastrado. A criação exige intervenção manual.")
    admin = User(
        name=credentials.name,
        email=credentials.email,
        password_hash=PASSWORD_HASH.hash(credentials.password),
        role=UserRole.ADMIN,
    )
    session.add(admin)
    session.flush()
    return admin.id, True


def _category_exists(session: Session, name: str) -> bool:
    command = select(Category.id).where(
        normalized_category(Category.name) == normalized_category(name)
    )
    return session.scalar(command) is not None


def _seed_categories(session: Session) -> int:
    missing = [name for name in INITIAL_CATEGORIES if not _category_exists(session, name)]
    session.add_all(Category(name=name) for name in missing)
    return len(missing)


def _existing_policy_priorities(session: Session) -> set[TicketPriority]:
    rows = session.execute(select(SLAPolicy.priority, SLAPolicy.is_active)).all()
    seen = {row.priority for row in rows}
    active = {row.priority for row in rows if row.is_active}
    if seen - active:
        raise SeedError("Há prioridade com histórico de políticas e sem versão ativa.")
    return seen


def _seed_policies(session: Session, admin_id: int) -> int:
    present = _existing_policy_priorities(session)
    missing = [priority for priority in INITIAL_SLA if priority not in present]
    if not missing:
        return 0
    effective_at = session.execute(
        select(
            func.greatest(
                func.clock_timestamp(),
                select(func.max(Ticket.created_at)).scalar_subquery() + timedelta(microseconds=1),
                select(func.max(SLAPolicy.created_at)).scalar_subquery()
                + timedelta(microseconds=1),
            )
        )
    ).scalar_one()
    session.add_all(
        SLAPolicy(
            priority=priority,
            version=1,
            first_response_minutes=INITIAL_SLA[priority][0],
            resolution_minutes=INITIAL_SLA[priority][1],
            created_by=admin_id,
            created_at=effective_at,
        )
        for priority in missing
    )
    return len(missing)


def verify_initial_data(session: Session) -> None:
    if active_admin_id(session) is None:
        raise SeedError("A verificação exige um administrador ativo.")
    if not all(_category_exists(session, name) for name in INITIAL_CATEGORIES):
        raise SeedError("A verificação encontrou categorias iniciais ausentes.")
    if _existing_policy_priorities(session) != set(INITIAL_SLA):
        raise SeedError("A verificação encontrou prioridades sem política ativa.")


def initialize_data(session: Session, credentials: AdminCredentials | None) -> SeedSummary:
    """Inicializa e verifica os dados dentro da transação controlada pelo chamador."""
    _lock_domain(session, ADMINISTRATION_LOCK)
    _lock_domain(session, SLA_PUBLICATION_LOCK)
    admin_id, created = _ensure_admin(session, credentials)
    categories = _seed_categories(session)
    policies = _seed_policies(session, admin_id)
    session.flush()
    verify_initial_data(session)
    return SeedSummary(created, categories, policies)
