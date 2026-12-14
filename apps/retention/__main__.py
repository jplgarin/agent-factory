"""Runs the database's retention sweep once a day (docs/RETENTION.md).

All this process can do is call `retention_sweep()`: its role has no other right in the
database, and the 30 days are fixed inside that function. It reads no row and logs only
how many rows of each kind were cleared.
"""

import asyncio
import os
import sys
from collections.abc import Awaitable, Callable

import structlog
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from apps.shared.logging import configure_logging
from db.engine import create_engine

log = structlog.get_logger(__name__)

URL_VARIABLE = "AF_RETENTION_DATABASE_URL"
EVERY_S = 24 * 60 * 60
# After a sweep that failed, the next one is not a day away.
AGAIN_AFTER_FAILURE_S = 10 * 60

Sleep = Callable[[float], Awaitable[None]]


async def sweep(engine: AsyncEngine) -> dict[str, int]:
    """One sweep. The answer is how many rows of each kind were cleared."""
    async with engine.begin() as conn:
        rows = await conn.execute(text("SELECT item, cleared FROM public.retention_sweep()"))
        return {row.item: row.cleared for row in rows}


async def keep_sweeping(
    engine: AsyncEngine, *, sleep: Sleep = asyncio.sleep, rounds: int | None = None
) -> None:
    """Sweep now and then once a day, for `rounds` sweeps or for good. A sweep that fails
    is logged and tried again soon: this job stops for nothing but being stopped."""
    done = 0
    while rounds is None or done < rounds:
        try:
            counts = await sweep(engine)
        except Exception:
            # The error's text holds no value of a row: the engine hides parameters, and
            # the statement has none.
            log.exception("retention_failed")
            wait = AGAIN_AFTER_FAILURE_S
        else:
            log.info("retention_swept", cleared=counts)
            wait = EVERY_S
        done += 1
        if rounds is None or done < rounds:
            await sleep(wait)


def main() -> int:
    configure_logging(os.environ.get("AF_LOG_LEVEL", "INFO"), service="retention")
    url = os.environ.get(URL_VARIABLE)
    if not url:
        log.error("retention_not_configured", missing=URL_VARIABLE)
        return 2
    asyncio.run(keep_sweeping(create_engine(url, pool_size=1, max_overflow=0)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
