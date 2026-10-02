"""Readiness for one student and exam: compute, store a daily snapshot, serve it, prove it.

The snapshot holds the inputs, the parameters and the result. `verify` re-runs the pure model on
the stored inputs and parameters and reports whether it reproduces the stored result, which is
the phase's exit criterion made checkable.
"""

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.errors import NotFoundError
from app.core.logging import get_logger
from app.core.time import utcnow
from app.modules.ai.quota import IST
from app.modules.analytics.mastery import MasteryParams
from app.modules.assessments.service import exam_by_slug
from app.modules.identity.models import User
from app.modules.readiness import components, inputs
from app.modules.readiness.components import DISCLAIMER
from app.modules.readiness.models import ReadinessSnapshot

log = get_logger(__name__)
MAX_HISTORY = 90


class ComponentOut(BaseModel):
    code: str
    label: str
    score: Decimal | None
    available: bool
    weight: Decimal
    evidence: dict[str, Any]


class ReadinessOut(BaseModel):
    exam_slug: str
    snapshot_id: uuid.UUID
    snapshot_date: date
    as_of: datetime
    algorithm_version: int
    overall: Decimal | None
    band: str | None
    data_completeness_pct: Decimal
    components: list[ComponentOut]
    inputs: dict[str, Any]
    disclaimer: str = DISCLAIMER


class HistoryItem(BaseModel):
    snapshot_id: uuid.UUID
    snapshot_date: date
    overall: Decimal | None
    band: str | None
    data_completeness_pct: Decimal
    scores: dict[str, Decimal | None]


class VerifyOut(BaseModel):
    snapshot_id: uuid.UUID
    reproducible: bool
    algorithm_version: int
    stored_overall: Decimal | None
    recomputed_overall: Decimal | None
    differences: list[str]


def _component_out(raw: dict[str, Any]) -> ComponentOut:
    return ComponentOut(
        code=raw["code"],
        label=raw["label"],
        score=None if raw["score"] is None else Decimal(raw["score"]),
        available=raw["score"] is not None,
        weight=Decimal(raw["weight"]),
        evidence=raw["evidence"],
    )


class ReadinessService:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        mastery_params: MasteryParams,
        params: components.ReadinessParams | None = None,
    ) -> None:
        self._sessions = session_factory
        self._mastery = mastery_params
        self._params = params or components.ReadinessParams()

    async def current(self, user: User, exam_slug: str) -> ReadinessOut:
        now = utcnow()
        async with self._sessions() as session, session.begin():
            exam = await exam_by_slug(session, exam_slug)
            collected = await inputs.collect(session, user.id, exam.id, now, self._mastery)
            result = components.compute(collected, self._params)
            snapshot = await self._store(session, user.id, exam.id, now, collected, result)
        log.info(
            "readiness.computed",
            user_id=str(user.id),
            exam=exam_slug,
            overall=None if result.overall is None else str(result.overall),
            completeness=str(result.data_completeness_pct),
        )
        return self._out(exam_slug, snapshot)

    async def history(self, user: User, exam_slug: str, limit: int) -> list[HistoryItem]:
        async with self._sessions() as session:
            exam = await exam_by_slug(session, exam_slug)
            rows = (
                await session.scalars(
                    select(ReadinessSnapshot)
                    .where(
                        ReadinessSnapshot.user_id == user.id, ReadinessSnapshot.exam_id == exam.id
                    )
                    .order_by(ReadinessSnapshot.snapshot_date.desc())
                    .limit(min(limit, MAX_HISTORY))
                )
            ).all()
        return [
            HistoryItem(
                snapshot_id=r.id,
                snapshot_date=r.snapshot_date,
                overall=r.overall,
                band=r.band,
                data_completeness_pct=r.data_completeness_pct,
                scores={
                    c["code"]: None if c["score"] is None else Decimal(c["score"])
                    for c in r.result["components"]
                },
            )
            for r in rows
        ]

    async def verify(self, user: User, snapshot_id: uuid.UUID) -> VerifyOut:
        """Recompute from the stored inputs and parameters and compare with the stored result."""
        async with self._sessions() as session:
            snapshot = await session.get(ReadinessSnapshot, snapshot_id)
        if snapshot is None or snapshot.user_id != user.id:
            raise NotFoundError("Snapshot not found.", code="snapshot_not_found")
        recomputed = components.compute(
            components.ReadinessInputs.from_json(snapshot.inputs),
            components.ReadinessParams.from_json(snapshot.params),
        ).to_json()
        stored = snapshot.result
        differences = [
            f"{a['code']}: stored {a['score']}, recomputed {b['score']}"
            for a, b in zip(stored["components"], recomputed["components"], strict=True)
            if a != b
        ]
        if stored["overall"] != recomputed["overall"]:
            differences.append(
                f"overall: stored {stored['overall']}, recomputed {recomputed['overall']}"
            )
        return VerifyOut(
            snapshot_id=snapshot.id,
            reproducible=not differences and stored == recomputed,
            algorithm_version=snapshot.algorithm_version,
            stored_overall=snapshot.overall,
            recomputed_overall=None
            if recomputed["overall"] is None
            else Decimal(recomputed["overall"]),
            differences=differences,
        )

    # ── internals ────────────────────────────────────────────────────────────────────────────

    async def _store(
        self,
        session: AsyncSession,
        user_id: uuid.UUID,
        exam_id: uuid.UUID,
        now: datetime,
        collected: components.ReadinessInputs,
        result: components.ReadinessResult,
    ) -> ReadinessSnapshot:
        """One snapshot per student, exam and IST day: later computations that day replace it."""
        values = {
            "user_id": user_id,
            "exam_id": exam_id,
            "snapshot_date": now.astimezone(IST).date(),
            "algorithm_version": components.ALGORITHM_VERSION,
            "params": self._params.to_json(),
            "inputs": collected.to_json(),
            "result": result.to_json(),
            "overall": result.overall,
            "band": result.band,
            "data_completeness_pct": result.data_completeness_pct,
            "computed_at": now,
        }
        stmt = (
            pg_insert(ReadinessSnapshot)
            .values(id=uuid.uuid4(), **values)
            .on_conflict_do_update(
                index_elements=["user_id", "exam_id", "snapshot_date"],
                set_={
                    k: v
                    for k, v in values.items()
                    if k not in ("user_id", "exam_id", "snapshot_date")
                },
            )
            .returning(ReadinessSnapshot)
        )
        row = (await session.execute(stmt)).scalar_one()
        await session.refresh(row)
        return row

    @staticmethod
    def _out(exam_slug: str, snapshot: ReadinessSnapshot) -> ReadinessOut:
        return ReadinessOut(
            exam_slug=exam_slug,
            snapshot_id=snapshot.id,
            snapshot_date=snapshot.snapshot_date,
            as_of=datetime.fromisoformat(snapshot.inputs["as_of"]),
            algorithm_version=snapshot.algorithm_version,
            overall=snapshot.overall,
            band=snapshot.band,
            data_completeness_pct=snapshot.data_completeness_pct,
            components=[_component_out(c) for c in snapshot.result["components"]],
            inputs=snapshot.inputs,
        )
