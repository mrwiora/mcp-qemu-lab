"""Minimal asyncio QMP client over a UNIX socket (commands, events, jobs)."""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import json
import logging
from collections.abc import Callable
from pathlib import Path

log = logging.getLogger(__name__)


class QMPError(Exception):
    def __init__(self, cls: str, desc: str):
        super().__init__(f"{cls}: {desc}")
        self.cls = cls
        self.desc = desc


class QMPClosed(ConnectionError):
    pass


class QMPClient:
    def __init__(self, path: Path, on_event: Callable[[dict], None] | None = None):
        self.path = path
        self.on_event = on_event
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._pending: dict[str, asyncio.Future] = {}
        self._ids = itertools.count(1)
        self._task: asyncio.Task | None = None
        self._event_waiters: list[tuple[Callable[[dict], bool], asyncio.Future]] = []
        self.closed = asyncio.Event()

    async def connect(self, timeout: float = 10.0) -> None:
        self._reader, self._writer = await asyncio.wait_for(
            asyncio.open_unix_connection(str(self.path), limit=16 * 1024 * 1024), timeout)
        greeting = json.loads(await asyncio.wait_for(self._reader.readline(), timeout))
        if "QMP" not in greeting:
            raise QMPClosed(f"unexpected QMP greeting: {greeting}")
        self._task = asyncio.create_task(self._read_loop())
        await self.execute("qmp_capabilities")

    async def _read_loop(self) -> None:
        assert self._reader
        try:
            while line := await self._reader.readline():
                msg = json.loads(line)
                if "event" in msg:
                    self._dispatch_event(msg)
                elif (fut := self._pending.pop(str(msg.get("id")), None)) and not fut.done():
                    fut.set_result(msg)
        except (ConnectionError, OSError, ValueError) as e:
            log.debug("qmp %s read loop ended: %s", self.path, e)
        finally:
            for fut in self._pending.values():
                if not fut.done():
                    fut.set_exception(QMPClosed("QMP connection closed"))
            self._pending.clear()
            for _, fut in self._event_waiters:
                if not fut.done():
                    fut.set_exception(QMPClosed("QMP connection closed"))
            self.closed.set()

    def _dispatch_event(self, msg: dict) -> None:
        if self.on_event:
            try:
                self.on_event(msg)
            except Exception:
                log.exception("QMP event handler failed")
        for pred, fut in list(self._event_waiters):
            if not fut.done() and pred(msg):
                fut.set_result(msg)

    async def execute(self, command: str, timeout: float = 60.0, **arguments) -> dict | list | None:
        if not self._writer or self.closed.is_set():
            raise QMPClosed("QMP not connected")
        qid = str(next(self._ids))
        fut = asyncio.get_running_loop().create_future()
        self._pending[qid] = fut
        msg = {"execute": command, "id": qid}
        if arguments:
            msg["arguments"] = arguments
        self._writer.write(json.dumps(msg).encode() + b"\n")
        await self._writer.drain()
        try:
            resp = await asyncio.wait_for(fut, timeout)
        finally:
            self._pending.pop(qid, None)
        if "error" in resp:
            raise QMPError(resp["error"].get("class", "Error"), resp["error"].get("desc", ""))
        return resp.get("return")

    def event_waiter(self, pred: Callable[[dict], bool]) -> asyncio.Future:
        """Register *before* triggering the action; await the returned future."""
        fut = asyncio.get_running_loop().create_future()
        self._event_waiters.append((pred, fut))
        fut.add_done_callback(lambda f: self._event_waiters.remove((pred, fut)))
        return fut

    async def run_job(self, command: str, job_id: str, timeout: float = 600.0, **arguments) -> None:
        """Start a job command (e.g. snapshot-save) and wait until it concludes; raise on job error."""
        done = self.event_waiter(lambda e: e["event"] == "JOB_STATUS_CHANGE"
                                 and e["data"].get("id") == job_id
                                 and e["data"].get("status") == "concluded")
        try:
            await self.execute(command, **{"job-id": job_id}, **arguments)
            await asyncio.wait_for(done, timeout)
        finally:
            done.cancel()
        jobs = await self.execute("query-jobs")
        error = next((j.get("error") for j in jobs or [] if j.get("id") == job_id), None)
        with contextlib.suppress(QMPError):
            await self.execute("job-dismiss", id=job_id)
        if error:
            raise QMPError("JobFailed", error)

    async def close(self) -> None:
        if self._writer:
            self._writer.close()
            with contextlib.suppress(Exception):
                await self._writer.wait_closed()
        if self._task:
            self._task.cancel()
            with contextlib.suppress(BaseException):
                await self._task
