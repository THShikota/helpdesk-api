from enum import Enum, auto

from app.domain.enums import TicketStatus, UserRole
from app.domain.tickets import TicketError, TicketFailure, can_edit_as_staff


class Permission(Enum):
    STAFF = auto()
    ADMIN = auto()
    OWNER_OR_ADMIN = auto()
    UNASSIGNED_OWNER_OR_ADMIN = auto()
    OWNER_OR_STAFF = auto()


_MATRIX = {
    (TicketStatus.OPEN, TicketStatus.IN_PROGRESS): Permission.STAFF,
    (TicketStatus.OPEN, TicketStatus.CANCELED): Permission.UNASSIGNED_OWNER_OR_ADMIN,
    (TicketStatus.IN_PROGRESS, TicketStatus.WAITING_REQUESTER): Permission.STAFF,
    (TicketStatus.IN_PROGRESS, TicketStatus.RESOLVED): Permission.STAFF,
    (TicketStatus.IN_PROGRESS, TicketStatus.CANCELED): Permission.ADMIN,
    (TicketStatus.WAITING_REQUESTER, TicketStatus.IN_PROGRESS): Permission.STAFF,
    (TicketStatus.WAITING_REQUESTER, TicketStatus.CANCELED): Permission.ADMIN,
    (TicketStatus.RESOLVED, TicketStatus.IN_PROGRESS): Permission.OWNER_OR_STAFF,
    (TicketStatus.RESOLVED, TicketStatus.CLOSED): Permission.OWNER_OR_ADMIN,
}


def is_reopening(source: TicketStatus, target: TicketStatus) -> bool:
    return source == TicketStatus.RESOLVED and target == TicketStatus.IN_PROGRESS


def require_transition(
    source: TicketStatus,
    target: TicketStatus,
    *,
    role: UserRole,
    actor_id: int,
    requester_id: int,
    assignee_id: int | None,
) -> None:
    rule = _MATRIX.get((source, target))
    if rule is None:
        raise TicketError(TicketFailure.INVALID_TRANSITION)

    owner = actor_id == requester_id
    admin = role == UserRole.ADMIN
    staff = can_edit_as_staff(role, actor_id, assignee_id)
    allowed = {
        Permission.STAFF: staff,
        Permission.ADMIN: admin,
        Permission.OWNER_OR_ADMIN: owner or admin,
        Permission.UNASSIGNED_OWNER_OR_ADMIN: admin or (owner and assignee_id is None),
        Permission.OWNER_OR_STAFF: owner or staff,
    }
    if not allowed[rule]:
        raise TicketError(TicketFailure.FORBIDDEN)


class TransitionFieldsError(ValueError):
    """O payload contém uma combinação de campos incompatível com o estado atual."""
