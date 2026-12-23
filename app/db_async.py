"""Dedicated off-loop execution decorator for synchronous SQLite Database methods."""
from __future__ import annotations

import functools
from typing import Any, Callable


def offload_db(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Run a synchronous Database/RedeemMixin method on the dedicated single-worker DB thread,
    so SQLite queries and disk fsync never block the asyncio event loop."""

    @functools.wraps(fn)
    async def wrapper(self: Any, *args: Any, **kwargs: Any) -> Any:
        return await self._run_db(fn, self, *args, **kwargs)

    return wrapper
