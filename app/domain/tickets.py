from enum import StrEnum

from app.domain.enums import TicketStatus, UserRole

ACTIVE_TICKET_STATUSES = (
    TicketStatus.OPEN,
    TicketStatus.IN_PROGRESS,
    TicketStatus.WAITING_REQUESTER,
)


class TicketFailure(StrEnum):
    NOT_FOUND = "TICKET_NOT_FOUND"
    FORBIDDEN = "FORBIDDEN"
    NOT_EDITABLE = "TICKET_NOT_EDITABLE"


class TicketError(ValueError):
    def __init__(self, reason: TicketFailure) -> None:
        super().__init__(reason.value)
        self.reason = reason


def can_edit_as_staff(role: UserRole, actor_id: int, assignee_id: int | None) -> bool:
    return role == UserRole.ADMIN or (role == UserRole.AGENT and actor_id == assignee_id)


def require_edit_relation(
    role: UserRole, actor_id: int, owner_id: int, assignee_id: int | None
) -> None:
    if actor_id != owner_id and not can_edit_as_staff(role, actor_id, assignee_id):
        raise TicketError(TicketFailure.FORBIDDEN)
