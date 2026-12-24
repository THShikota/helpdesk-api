import asyncio
from collections.abc import Callable
from time import monotonic


class Readiness:
    def __init__(self, probe: Callable[[float], bool], timeout: float) -> None:
        self.probe = probe
        self.timeout = timeout
        self._active: asyncio.Task[bool] | None = None

    async def check(self) -> bool:
        if self._active is None or self._active.done():
            deadline = monotonic() + self.timeout
            self._active = asyncio.create_task(asyncio.to_thread(self._run_probe, deadline))
        try:
            return await asyncio.wait_for(asyncio.shield(self._active), self.timeout)
        except TimeoutError:
            # A resposta expira sem cancelar a thread síncrona.
            return False

    def _run_probe(self, deadline: float) -> bool:
        try:
            return self.probe(deadline) and monotonic() <= deadline
        except Exception:
            return False
