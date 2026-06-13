import asyncio
import logging

from .config import settings
from .database import AsyncSessionLocal
from .services import callbacks, chat_service, events, proactive, world

logger = logging.getLogger("app.scheduler")


async def _loop(name: str, interval: int, body) -> None:
    logger.info("%s loop started (interval=%ss)", name, interval)
    while True:
        try:
            await asyncio.sleep(interval)
            await body()
        except asyncio.CancelledError:
            logger.info("%s loop stopping", name)
            raise
        except Exception:  # noqa: BLE001
            logger.exception("%s loop iteration failed", name)


async def _proactive_body() -> None:
    # Let the character's life unfold first, so a fresh event can motivate the
    # proactive reach-out evaluated right after.
    if settings.life_events_enabled:
        async with AsyncSessionLocal() as db:
            await events.events_sweep(db)
    async with AsyncSessionLocal() as db:
        await proactive.run_sweep(db)
    async with AsyncSessionLocal() as db:
        await callbacks.run_sweep(db)


async def _world_body() -> None:
    # Deliver any due deferred replies, then advance characters' days.
    await chat_service.dispatch_due_replies()
    if settings.world_state_enabled:
        async with AsyncSessionLocal() as db:
            await world.world_sweep(db)


def start() -> list[asyncio.Task]:
    tasks = [
        asyncio.create_task(
            _loop("proactive", settings.proactive_check_interval_seconds, _proactive_body)
        ),
        asyncio.create_task(
            _loop("world", settings.dispatch_interval_seconds, _world_body)
        ),
    ]
    return tasks
