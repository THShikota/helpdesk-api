"""Registra todos os mapeamentos usados pelo Alembic."""

from app.models.interactions import TicketHistory, TicketInteraction
from app.models.login import LoginAttempt
from app.models.sla import SLAPolicy, TicketSLA
from app.models.tickets import Category, Ticket
from app.models.users import User

__all__ = [
    "Category",
    "LoginAttempt",
    "SLAPolicy",
    "Ticket",
    "TicketHistory",
    "TicketInteraction",
    "TicketSLA",
    "User",
]
