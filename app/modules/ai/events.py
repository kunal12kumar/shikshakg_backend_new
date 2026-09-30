"""Staging of "these questions changed, re-index them" outbox events.

Called inside the same transaction as the change (status move, edit), so the event exists if
and only if the change committed. The embedding sweep is the safety net for anything that
writes a question without calling this.
"""

import uuid
from collections.abc import Sequence

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.ids import uuid7
from app.platform.outbox import publish_event

EVENT_TYPE = "ai.questions_changed"
MAX_IDS_PER_EVENT = 200


async def request_reindex(session: AsyncSession, question_ids: Sequence[uuid.UUID]) -> None:
    ids = list(dict.fromkeys(question_ids))
    for start in range(0, len(ids), MAX_IDS_PER_EVENT):
        chunk = ids[start : start + MAX_IDS_PER_EVENT]
        await publish_event(
            session,
            event_type=EVENT_TYPE,
            aggregate_type="question",
            aggregate_id=chunk[0] if len(chunk) == 1 else uuid7(),
            payload={"question_ids": [str(i) for i in chunk]},
        )
