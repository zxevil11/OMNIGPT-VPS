"""
Concurrent multi-tab browser worker pool & request traffic manager.

Allows OmniGPT VPS to process multiple API requests simultaneously inside a
single persistent logged-in Chromium context:
  - Worker 0 starts ready with the primary logged-in page.
  - When concurrent requests arrive, the pool lazily opens additional browser
    tabs (up to `Config.OMNIGPT_WORKERS`, default 3) sharing the exact same
    authenticated cookies/session — so 3 requests execute in parallel instead
    of blocking behind one global lock!
  - Excess traffic enters a bounded FIFO queue (`Config.OMNIGPT_MAX_QUEUE`,
    `Config.OMNIGPT_QUEUE_TIMEOUT`) with proper 429 / 503 backpressure.
  - Each worker tracks its own isolated conversation thread history for
    sticky multi-turn speed without cross-talking between users.
"""

from __future__ import annotations

import asyncio
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Optional

from src.browser.manager import BrowserManager
from src.chatgpt.client import ChatGPTClient
from src.claude.client import ClaudeClient
from src.config import Config
from src.log import setup_logging

log = setup_logging("worker_pool")


class PoolQueueFullError(RuntimeError):
    """Raised when incoming traffic exceeds OMNIGPT_MAX_QUEUE."""


class PoolTimeoutError(RuntimeError):
    """Raised when a queued request exceeds OMNIGPT_QUEUE_TIMEOUT."""


@dataclass
class BrowserWorker:
    """One isolated browser tab + AI client slot inside the shared context."""

    worker_id: str
    client: Any  # ChatGPTClient | ClaudeClient
    busy: bool = False
    created_at: float = field(default_factory=time.time)
    last_used_at: float = field(default_factory=time.time)
    requests_served: int = 0
    errors: int = 0
    thread_message_count: int = 0
    thread_history: list[tuple[str, str]] = field(default_factory=list)

    def reset_thread_state(self) -> None:
        self.thread_message_count = 0
        self.thread_history = []


class BrowserWorkerPool:
    """
    Real multi-tab worker pool with lazy scale-up, sticky thread matching,
    bounded FIFO backpressure queue, and per-tab crash self-healing.
    """

    def __init__(
        self,
        browser: BrowserManager,
        primary_client: Any,
        max_workers: Optional[int] = None,
        max_queue: Optional[int] = None,
        queue_timeout: Optional[float] = None,
    ) -> None:
        self.browser = browser
        self.max_workers = max(1, min(8, int(max_workers or Config.OMNIGPT_WORKERS)))
        self.max_queue = max(1, int(max_queue or Config.OMNIGPT_MAX_QUEUE))
        self.queue_timeout = max(5.0, float(queue_timeout or Config.OMNIGPT_QUEUE_TIMEOUT))

        self._workers: list[BrowserWorker] = [
            BrowserWorker(worker_id="worker-1", client=primary_client)
        ]
        self._cond = asyncio.Condition()
        self._spawn_lock = asyncio.Lock()
        self._spawning: int = 0

        # Live traffic counters
        self._queue_depth: int = 0
        self._requests_inflight: int = 0
        self._requests_completed: int = 0
        self._requests_failed: int = 0
        self._requests_rejected: int = 0

        log.info(
            f"BrowserWorkerPool initialized: max_workers={self.max_workers}, "
            f"max_queue={self.max_queue}, queue_timeout={self.queue_timeout}s"
        )

    @property
    def primary_client(self) -> Any:
        return self._workers[0].client

    def _pick_idle_worker(self, prior_history: Optional[list[tuple[str, str]]] = None) -> Optional[BrowserWorker]:
        idle = [w for w in self._workers if not w.busy]
        if not idle:
            return None
        # Prefer a worker whose open tab already holds the exact prior conversation turns
        if prior_history:
            for w in idle:
                if w.thread_history and w.thread_history == prior_history:
                    return w
        # Otherwise prefer a fresh/empty tab or least-recently-used tab to avoid clobbering active chats
        idle.sort(key=lambda w: (len(w.thread_history) > 0, w.last_used_at))
        return idle[0]

    async def _spawn_worker_tab(self) -> Optional[BrowserWorker]:
        """Open a new authenticated tab inside the shared Chromium context."""
        async with self._spawn_lock:
            if len(self._workers) >= self.max_workers:
                return None

            idx = len(self._workers) + 1
            worker_id = f"worker-{idx}"
            target_url = Config.provider_url()
            log.info(f"Scaling up worker pool: spawning {worker_id} -> {target_url}")

            try:
                page = await self.browser.context.new_page()
                await page.goto(target_url, wait_until="domcontentloaded", timeout=30000)
                if Config.PROVIDER == "claude":
                    client: Any = ClaudeClient(page)
                else:
                    client = ChatGPTClient(page)
                    await client._wait_for_chat_input()

                worker = BrowserWorker(worker_id=worker_id, client=client, busy=True)
                self._workers.append(worker)
                log.info(f"Worker {worker_id} ready ({len(self._workers)}/{self.max_workers} tabs active)")
                return worker
            except Exception as e:
                log.error(f"Failed to spawn {worker_id}: {e}", exc_info=True)
                return None

    async def heal_worker(self, worker: BrowserWorker) -> bool:
        """Recover a crashed/errored worker tab without disturbing other workers."""
        target_url = Config.provider_url()
        log.warning(f"Healing {worker.worker_id}...")
        try:
            page = getattr(worker.client, "page", None)
            if page is None or page.is_closed():
                page = await self.browser.context.new_page()
            await page.goto(target_url, wait_until="domcontentloaded", timeout=30000)
            if Config.PROVIDER == "claude":
                worker.client = ClaudeClient(page)
            else:
                worker.client = ChatGPTClient(page)
                await worker.client._wait_for_chat_input()
            worker.reset_thread_state()
            log.info(f"Healed {worker.worker_id} cleanly")
            return True
        except Exception as e:
            log.error(f"Failed to heal {worker.worker_id}: {e}")
            return False

    @asynccontextmanager
    async def acquire(
        self,
        prior_history: Optional[list[tuple[str, str]]] = None,
    ) -> AsyncIterator[BrowserWorker]:
        """
        Lease an idle browser worker tab (scaling up lazily up to `max_workers`).
        Enforces bounded FIFO queue backpressure and updates live metrics.
        """
        worker: Optional[BrowserWorker] = None
        entered_queue = False
        deadline = time.monotonic() + self.queue_timeout

        async with self._cond:
            worker = self._pick_idle_worker(prior_history)
            if worker is not None:
                worker.busy = True
            else:
                # Check if we can scale up a brand-new tab immediately
                can_spawn = (len(self._workers) + self._spawning) < self.max_workers
                if can_spawn:
                    self._spawning += 1
                else:
                    if self._queue_depth >= self.max_queue:
                        self._requests_rejected += 1
                        raise PoolQueueFullError(
                            f"Gateway queue full ({self._queue_depth}/{self.max_queue} waiting). Please retry shortly."
                        )
                    self._queue_depth += 1
                    entered_queue = True

        # If selected to spawn a new worker tab, do the slow page open outside _cond
        if worker is None and not entered_queue:
            try:
                spawned = await self._spawn_worker_tab()
            finally:
                async with self._cond:
                    self._spawning -= 1
                    if spawned is not None:
                        worker = spawned
                    else:
                        # Spawn failed — join queue to reuse an existing worker
                        if self._queue_depth >= self.max_queue:
                            self._requests_rejected += 1
                            self._cond.notify_all()
                            raise PoolQueueFullError("Gateway busy and could not open extra worker tab.")
                        self._queue_depth += 1
                        entered_queue = True
                    self._cond.notify_all()

        # Wait in bounded FIFO queue until any worker becomes free
        if worker is None and entered_queue:
            try:
                async with self._cond:
                    while True:
                        candidate = self._pick_idle_worker(prior_history)
                        if candidate is not None:
                            candidate.busy = True
                            worker = candidate
                            break
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            self._requests_rejected += 1
                            raise PoolTimeoutError(
                                f"Timed out waiting for an available AI worker after {int(self.queue_timeout)}s."
                            )
                        try:
                            await asyncio.wait_for(self._cond.wait(), timeout=min(remaining, 1.0))
                        except asyncio.TimeoutError:
                            pass
            finally:
                async with self._cond:
                    self._queue_depth = max(0, self._queue_depth - 1)

        assert worker is not None
        self._requests_inflight += 1
        worker.last_used_at = time.time()
        ok = False
        try:
            yield worker
            ok = True
        finally:
            self._requests_inflight = max(0, self._requests_inflight - 1)
            worker.last_used_at = time.time()
            if ok:
                worker.requests_served += 1
                self._requests_completed += 1
            else:
                worker.errors += 1
                self._requests_failed += 1

            async with self._cond:
                worker.busy = False
                self._cond.notify(1)

    def stats(self) -> dict[str, Any]:
        """Return live concurrency & traffic metrics for /healthz, /dashboard, and /metrics."""
        busy = sum(1 for w in self._workers if w.busy)
        active = len(self._workers)
        return {
            "workers_max": self.max_workers,
            "workers_active": active,
            "workers_busy": busy,
            "workers_idle": max(0, active - busy),
            "workers_spawning": self._spawning,
            "queue_depth": self._queue_depth,
            "max_queue": self.max_queue,
            "requests_inflight": self._requests_inflight,
            "requests_completed": self._requests_completed,
            "requests_failed": self._requests_failed,
            "requests_rejected": self._requests_rejected,
            "workers": [
                {
                    "id": w.worker_id,
                    "busy": w.busy,
                    "requests_served": w.requests_served,
                    "errors": w.errors,
                    "thread_turns": w.thread_message_count,
                }
                for w in self._workers
            ],
        }
