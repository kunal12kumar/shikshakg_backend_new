"""Imports every ORM model so `Base.metadata` is complete for Alembic autogenerate and
`alembic check`. Add each new module's models here in the phase that creates them."""

from app.db.base import Base
from app.platform.outbox.models import OutboxEvent, ProcessedMessage

__all__ = ["Base", "OutboxEvent", "ProcessedMessage"]
