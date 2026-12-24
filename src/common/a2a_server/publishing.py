"""Publishing the results of finished runs, whoever does it: the executor or, after a restart, the reconciler."""

import asyncio
from collections.abc import Iterator
from contextlib import AbstractAsyncContextManager, contextmanager, nullcontext

# From this size on a result is published alone. Counted as its characters plus a fixed part for every value in it, which is
# close to its length as JSON.
_LARGE_RESULT = 1_000_000
_SIZE_OF_A_VALUE = 20


def _is_large(result: dict) -> bool:
    """Whether `result` reaches `_LARGE_RESULT`. Stops counting there."""
    size, waiting = 0, [result]
    while waiting:
        value = waiting.pop()
        size += _SIZE_OF_A_VALUE
        if isinstance(value, str):
            size += len(value)
        elif isinstance(value, dict | list):
            size += _SIZE_OF_A_VALUE * len(value)
            if size < _LARGE_RESULT:
                waiting.extend(value.values() if isinstance(value, dict) else value)
        if size >= _LARGE_RESULT:
            return True
    return False


class Publishing:
    def __init__(self) -> None:
        self._large = asyncio.Lock()
        self._followed: dict[str, asyncio.Event] = {}

    def turn(self, result: dict) -> AbstractAsyncContextManager:
        """Held while `result` is published. A result needs many times its size in memory until it is stored, so several
        large ones at once could use up the process's: those wait for each other. A small one waits for nothing."""
        return self._large if _is_large(result) else nullcontext()

    @contextmanager
    def following(self, task_id: str) -> Iterator[None]:
        """Around everything from a run that was started, or found, to its result on the task."""
        published = self._followed[task_id] = asyncio.Event()
        try:
            yield
        finally:
            published.set()
            if self._followed.get(task_id) is published:
                del self._followed[task_id]

    async def finished(self, task_id: str) -> None:
        """Waits until the result of a run this process follows is on its task. Returns at once when it follows none."""
        if (published := self._followed.get(task_id)) is not None:
            await published.wait()
