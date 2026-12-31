"""Bounded FIFO for one stdio session, with exactly one blocking writer."""

import asyncio
from collections import deque
from dataclasses import dataclass
import json
import queue
import threading
import time

from .platforms import finish_stdio_worker, write_stdio_frame
from .results import CatalogResult, FRAME_LIMIT, catalog_bytes
from .security import BridgeError

ORDINARY_REQUESTS = 8
CONTROL_REQUESTS = 4
MAX_FRAMES = ORDINARY_REQUESTS + CONTROL_REQUESTS
MAX_BYTES = 2 * FRAME_LIMIT
# The input router cannot wait behind the writer to reject a request. Leave
# independent space for its protocol errors, including the original JSON-RPC id.
ERROR_FRAMES = 256
ERROR_BYTES = 2 * 1024 * 1024
REPLY_BYTES = MAX_BYTES - ERROR_BYTES
WRITE_IDLE_TIMEOUT = 5.0
DRAIN_TIMEOUT = 1.0


def _encode(message):
    if isinstance(message.get("result"), CatalogResult):
        frame = catalog_bytes(message) + b"\n"
    else:
        frame = (json.dumps(message, ensure_ascii=False) + "\n").encode("utf-8")
    if len(frame) > FRAME_LIMIT:
        raise BridgeError("MCP response exceeds the transport frame limit", code="result_too_large")
    return frame


@dataclass(slots=True)
class _Frame:
    data: bytes
    sent: asyncio.Future
    immediate: bool
    droppable: bool


class StdioOutput:
    """Only the event loop owns reservations, FIFO order, and completions.

    A submitted frame stays charged until the worker confirms the entire
    write and flush. Cancelling its caller cannot release the bytes early or
    hand the stream to another writer midway through a line.
    """

    def __init__(self, stream):
        self.stream = stream
        self.loop = asyncio.get_running_loop()
        self.disconnected = self.loop.create_future()
        self._pending = deque()
        self._lock = asyncio.Lock()
        self._space = asyncio.Event()
        self._drained = asyncio.Event()
        self._drained.set()
        self._stopping = threading.Event()
        self._work = queue.Queue(maxsize=2)  # One current frame and a shutdown sentinel.
        self._thread = self._timer = None
        self.queued_bytes = self.peak_bytes = self.peak_frames = 0
        self._error_bytes = self._error_frames = 0

    @property
    def queued_frames(self):
        return len(self._pending)

    @property
    def full(self):
        # Reserve a whole possible frame *before* serializing it. The only
        # waiters here are the fixed number of admitted request handlers.
        return (self.queued_frames - self._error_frames >= MAX_FRAMES
                or self.queued_bytes > MAX_BYTES - FRAME_LIMIT)

    def reject(self, message):
        frame = _encode(message)
        if self._error_frames >= ERROR_FRAMES or self._error_bytes + len(frame) > ERROR_BYTES:
            # There is no reliable way to answer further requests. Do not
            # dispatch them or queue an unbounded number of rejections.
            self.abort()
            return
        self._post(frame, immediate=True)

    async def enqueue(self, message):
        async with self._lock:
            required = 0
            while not self.disconnected.done():
                available = REPLY_BYTES - (self.queued_bytes - self._error_bytes)
                if not self.full and required <= available:
                    frame = _encode(message)
                    required = len(frame)
                    if required <= available:
                        return self._post(frame, droppable="method" in message)
                    # Only a near-limit frame can reach the rejection reserve.
                    # Release its encoding before waiting for the next flush.
                    del frame
                self._space.clear()
                await self._space.wait()
            raise asyncio.CancelledError

    async def send(self, message):
        sent = await self.enqueue(message)
        try:
            await sent
        except asyncio.CancelledError:
            # Expired prompts and progress notices must not start after their
            # request is gone. A frame already handed to the writer must finish.
            if "method" in message:
                for index, frame in enumerate(self._pending):
                    if index and frame.sent is sent:
                        del self._pending[index]
                        self._release(frame)
                        break
            raise

    def _post(self, frame, *, immediate=False, droppable=False):
        sent = self.loop.create_future()
        self._pending.append(_Frame(frame, sent, immediate, droppable))
        self.queued_bytes += len(frame)
        if immediate:
            self._error_bytes += len(frame)
            self._error_frames += 1
        self.peak_bytes = max(self.peak_bytes, self.queued_bytes)
        self.peak_frames = max(self.peak_frames, self.queued_frames)
        self._drained.clear()
        if self.queued_frames == 1:
            if self._thread is None:
                self._thread = threading.Thread(target=self._worker, name="mcp-stdout", daemon=True)
                self._thread.start()
            self._start_frame()
        return sent

    def _progress(self):
        self._last_progress = time.monotonic()

    def _start_frame(self):
        self._progress()
        self._timer = self.loop.call_later(WRITE_IDLE_TIMEOUT, self._watchdog)
        self._work.put_nowait(self._pending[0].data)

    def _watchdog(self):
        remaining = WRITE_IDLE_TIMEOUT - (time.monotonic() - self._last_progress)
        if remaining > 0:
            self._timer = self.loop.call_later(remaining, self._watchdog)
        else:
            self.abort()

    def _worker(self):
        while (frame := self._work.get()) is not None:
            try:
                write_stdio_frame(self.stream, frame, self._stopping, self._progress)
            except Exception:
                if not self._stopping.is_set():
                    self.loop.call_soon_threadsafe(self.abort)
                return
            finally:
                frame = None
            if not self._stopping.is_set():
                self.loop.call_soon_threadsafe(self._complete)

    def _release(self, frame):
        self.queued_bytes -= len(frame.data)
        if frame.immediate:
            self._error_bytes -= len(frame.data)
            self._error_frames -= 1
        self._space.set()

    def _complete(self):
        if self._stopping.is_set():
            return
        self._timer.cancel()
        frame = self._pending.popleft()
        self._release(frame)
        if not frame.sent.done():
            frame.sent.set_result(None)
        # Task.cancel() cancels the receipt before send() gets another turn
        # to withdraw the queued prompt. Recheck at the actual handoff.
        while self._pending and self._pending[0].droppable and self._pending[0].sent.cancelled():
            self._release(self._pending.popleft())
        if self._pending:
            self._start_frame()
        else:
            self._drained.set()

    def abort(self):
        if not self.disconnected.done():
            self.disconnected.set_result(None)
            self._stopping.set()
            self._space.set()
            self._drained.set()
            for frame in self._pending:
                frame.sent.cancel()

    async def close(self):
        try:
            async with asyncio.timeout(DRAIN_TIMEOUT):
                await self._drained.wait()
        except TimeoutError:
            self.abort()
        finally:
            self._stopping.set()
            if self._timer is not None:
                self._timer.cancel()
            if self._thread is not None:
                self._work.put_nowait(None)
                await finish_stdio_worker(self._thread)
            self._pending.clear()
            self.queued_bytes = self._error_bytes = self._error_frames = 0
