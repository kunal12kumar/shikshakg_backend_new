"""What a student controls: their devices and what they opted into. Sending is in `dispatch`."""

import re
import uuid
from datetime import datetime
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.errors import NotFoundError
from app.core.time import utcnow
from app.modules.identity.models import User
from app.modules.notifications.models import (
    Category,
    NotificationPreference,
    Platform,
    PushDevice,
)
from app.modules.notifications.policy import zone_for

# FCM registration tokens are URL-safe text; refusing anything else stops junk from becoming a
# permanently failing "device".
_TOKEN = re.compile(r"^[A-Za-z0-9_\-:.=%]{16,4096}$")

Token = Annotated[str, StringConstraints(strip_whitespace=True, min_length=16, max_length=4096)]


class DeviceIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    token: Token
    platform: Platform
    app_version: str | None = Field(default=None, max_length=40)


class DeviceOut(BaseModel):
    id: uuid.UUID
    platform: Platform
    app_version: str | None
    registered_at: datetime
    last_seen_at: datetime


class PreferenceIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool


class PreferenceOut(BaseModel):
    category: Category
    enabled: bool


class PreferencesOut(BaseModel):
    categories: list[PreferenceOut]  # every category, off unless the student turned it on
    quiet_hours_start: int
    quiet_hours_end: int
    timezone: str
    daily_limit: int
    has_active_device: bool


class InvalidTokenFormatError(ValueError):
    pass


class NotificationService:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        quiet_start: int,
        quiet_end: int,
        daily_cap: int,
        max_devices: int,
    ) -> None:
        self._sessions = session_factory
        self._quiet = (quiet_start, quiet_end)
        self._cap = daily_cap
        self._max_devices = max_devices

    # ── devices ──────────────────────────────────────────────────────────────────────────────

    async def register_device(self, user_id: uuid.UUID, data: DeviceIn) -> DeviceOut | None:
        """Register or refresh a device token. A token belongs to one student at a time: if it was
        registered under another account (a shared phone), it moves to this one. Returns None when
        the token has an unusable format."""
        if not _TOKEN.match(data.token):
            return None
        now = utcnow()
        async with self._sessions() as session, session.begin():
            stmt = (
                pg_insert(PushDevice)
                .values(
                    id=uuid.uuid4(),
                    user_id=user_id,
                    platform=data.platform.value,
                    token=data.token,
                    app_version=data.app_version,
                    registered_at=now,
                    last_seen_at=now,
                )
                .on_conflict_do_update(
                    index_elements=["token"],
                    set_={
                        "user_id": user_id,
                        "platform": data.platform.value,
                        "app_version": data.app_version,
                        "last_seen_at": now,
                        "disabled_at": None,
                        "disabled_reason": None,
                    },
                )
                .returning(PushDevice.id)
            )
            device_id = (await session.execute(stmt)).scalar_one()
            await self._enforce_limit(session, user_id, keep=device_id, now=now)
            device = await session.get(PushDevice, device_id, populate_existing=True)
            assert device is not None  # noqa: S101 - just written
            return _device_out(device)

    async def _enforce_limit(
        self, session: AsyncSession, user_id: uuid.UUID, *, keep: uuid.UUID, now: datetime
    ) -> None:
        """Keep at most `max_devices` active devices: disable the least recently seen extras."""
        active = (
            await session.scalars(
                select(PushDevice.id)
                .where(PushDevice.user_id == user_id, PushDevice.disabled_at.is_(None))
                .order_by(PushDevice.last_seen_at.desc(), PushDevice.id)
            )
        ).all()
        extra = [i for i in active[self._max_devices :] if i != keep]
        if extra:
            for device in await session.scalars(select(PushDevice).where(PushDevice.id.in_(extra))):
                device.disabled_at = now
                device.disabled_reason = "limit"

    async def unregister_device(self, user_id: uuid.UUID, device_id: uuid.UUID) -> None:
        async with self._sessions() as session, session.begin():
            deleted = await session.execute(
                delete(PushDevice)
                .where(PushDevice.id == device_id, PushDevice.user_id == user_id)
                .returning(PushDevice.id)
            )
            if deleted.scalar_one_or_none() is None:
                raise NotFoundError("Device not found.", code="device_not_found")

    async def devices(self, user_id: uuid.UUID) -> list[DeviceOut]:
        async with self._sessions() as session:
            rows = (
                await session.scalars(
                    select(PushDevice)
                    .where(PushDevice.user_id == user_id, PushDevice.disabled_at.is_(None))
                    .order_by(PushDevice.last_seen_at.desc())
                )
            ).all()
            return [_device_out(d) for d in rows]

    # ── preferences ──────────────────────────────────────────────────────────────────────────

    async def preferences(self, user: User) -> PreferencesOut:
        async with self._sessions() as session:
            stored = dict(
                (
                    await session.execute(
                        select(
                            NotificationPreference.category, NotificationPreference.enabled
                        ).where(NotificationPreference.user_id == user.id)
                    )
                ).all()
            )
            active = await session.scalar(
                select(func.count())
                .select_from(PushDevice)
                .where(PushDevice.user_id == user.id, PushDevice.disabled_at.is_(None))
            )
        return PreferencesOut(
            categories=[
                PreferenceOut(category=c, enabled=bool(stored.get(c.value, False)))
                for c in Category
            ],
            quiet_hours_start=self._quiet[0],
            quiet_hours_end=self._quiet[1],
            timezone=getattr(zone_for(user.timezone), "key", user.timezone),
            daily_limit=self._cap,
            has_active_device=bool(active),
        )

    async def set_preference(self, user: User, category: Category, enabled: bool) -> PreferencesOut:
        async with self._sessions() as session, session.begin():
            await session.execute(
                pg_insert(NotificationPreference)
                .values(user_id=user.id, category=category.value, enabled=enabled)
                .on_conflict_do_update(
                    index_elements=["user_id", "category"],
                    set_={"enabled": enabled, "updated_at": utcnow()},
                )
            )
        return await self.preferences(user)


def _device_out(d: PushDevice) -> DeviceOut:
    return DeviceOut(
        id=d.id,
        platform=Platform(d.platform),
        app_version=d.app_version,
        registered_at=d.registered_at,
        last_seen_at=d.last_seen_at,
    )
