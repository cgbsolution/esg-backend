"""Save a write before its answer goes out.

FastAPI closes a request-scoped ``get_db`` only after the response has been sent, so the commit
can land after the browser has its "done" and has already asked for the next page. A page that
reads straight after a write (a sign-in, an autosave, a new campaign) could then miss it.
"""
from __future__ import annotations

import functools
from collections.abc import Awaitable, Callable
from typing import Any, TypeVar

T = TypeVar("T")


def committed(fn: Callable[..., Awaitable[T]]) -> Callable[..., Awaitable[T]]:
    """Commit the route's ``db`` session once the route has returned. Errors still roll back as before."""
    @functools.wraps(fn)
    async def run(*args: Any, **kwargs: Any) -> T:
        out = await fn(*args, **kwargs)
        await kwargs["db"].commit()
        return out
    return run
