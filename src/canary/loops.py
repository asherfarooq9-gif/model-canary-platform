import asyncio
import logging
from collections.abc import Awaitable, Callable

from canary.store import DATABASE_ERRORS

log = logging.getLogger("loops")


async def repeat(action: Callable[[], Awaitable[None]], every_s: float, stop: asyncio.Event) -> None:
    """Run `action` until `stop` is set, surviving database outages.

    It is stopped by an event and never cancelled: cancelling a database driver halfway through a call can
    leave its connection open and hang the shutdown.
    """
    while not stop.is_set():
        try:
            await action()
        except DATABASE_ERRORS as error:
            fields = {"action": action.__name__, "error": type(error).__name__}
            log.warning("database unavailable, will retry", extra={"fields": fields})
        try:
            await asyncio.wait_for(stop.wait(), timeout=every_s)
        except TimeoutError:
            continue
