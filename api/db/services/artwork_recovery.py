"""Resume only free work. Retention and link repair survive a read-only rollback."""

import asyncio
import logging

from api.db.services.artwork_deletion import retry_cleanup
from api.db.services.artwork_links import repair_pending
from api.db.services.artwork_renders import render_due

_log = logging.getLogger(__name__)


async def recover_artworks() -> None:
    while True:
        for step in (repair_pending, retry_cleanup, render_due):
            try:
                await step()
            except Exception as exc:
                _log.error("Image artwork recovery step=%s error=%s", step.__name__, type(exc).__name__)
        await asyncio.sleep(3)
