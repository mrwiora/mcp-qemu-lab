"""QEMU guest agent client (virtio-serial channel exposed as a UNIX socket)."""

from __future__ import annotations

import asyncio
import base64
import json
import random
import time
from pathlib import Path


CHUNK = 1024 * 1024  # raw bytes per guest-file-read/write request (QGA messages stay a few MB)


class GuestAgentError(Exception):
    pass


class GuestAgent:
    """Connect-per-use client; callers serialize access with a lock (one client at a time)."""

    def __init__(self, path: Path):
        self.path = path

    async def _session(self, timeout: float):
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_unix_connection(str(self.path), limit=64 * 1024 * 1024), timeout)
        except (OSError, TimeoutError) as e:
            raise GuestAgentError(f"guest agent socket unavailable: {e}") from e
        sync_id = random.randint(1, 2**31)
        writer.write(b"\xff" + json.dumps({"execute": "guest-sync-delimited",
                                           "arguments": {"id": sync_id}}).encode() + b"\n")
        await writer.drain()
        deadline = time.monotonic() + timeout
        while True:  # skip stale output until our sync reply
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                writer.close()
                raise GuestAgentError("guest agent not responding (is qemu-guest-agent running in the guest?)")
            try:
                line = await asyncio.wait_for(reader.readline(), remaining)
            except TimeoutError:
                continue
            if not line:
                writer.close()
                raise GuestAgentError("guest agent channel closed")
            try:
                if json.loads(line.lstrip(b"\xff")).get("return") == sync_id:
                    return reader, writer
            except ValueError:
                continue

    async def _call(self, reader, writer, command: str, timeout: float, **args):
        msg = {"execute": command}
        if args:
            msg["arguments"] = args
        writer.write(json.dumps(msg).encode() + b"\n")
        await writer.drain()
        try:
            line = await asyncio.wait_for(reader.readline(), timeout)
        except TimeoutError:
            raise GuestAgentError(f"guest agent did not answer {command} within {timeout:.0f}s") from None
        if not line:
            raise GuestAgentError("guest agent channel closed")
        resp = json.loads(line)
        if "error" in resp:
            raise GuestAgentError(resp["error"].get("desc", str(resp["error"])))
        return resp.get("return")

    async def ping(self, timeout: float = 5.0) -> dict:
        reader, writer = await self._session(timeout)
        try:
            await self._call(reader, writer, "guest-ping", timeout)
            info = await self._call(reader, writer, "guest-info", timeout)
            return {"ok": True, "version": info.get("version")}
        finally:
            writer.close()

    async def exec(self, command: str, timeout: float, stdin: str | None = None) -> dict:
        """Run a shell command line (`/bin/sh -c`)."""
        return await self.run(["/bin/sh", "-c", command], timeout, stdin)

    async def run(self, argv: list[str], timeout: float, stdin: str | None = None) -> dict:
        """Run a program with arguments (no shell); returns exit code and decoded output."""
        reader, writer = await self._session(min(timeout, 10.0))
        try:
            args = {"path": argv[0], "arg": argv[1:], "capture-output": True}
            if stdin is not None:
                args["input-data"] = base64.b64encode(stdin.encode()).decode()
            pid = (await self._call(reader, writer, "guest-exec", 10.0, **args))["pid"]
            deadline = time.monotonic() + timeout
            while True:
                st = await self._call(reader, writer, "guest-exec-status", 10.0, pid=pid)
                if st.get("exited"):
                    break
                if time.monotonic() > deadline:
                    return {"exited": False, "pid": pid,
                            "error": f"command still running after {timeout}s (pid {pid} left running)"}
                await asyncio.sleep(0.2)

            def dec(key: str) -> str:
                return base64.b64decode(st.get(key, "")).decode("utf-8", errors="replace")

            out = {"exited": True, "exit_code": st.get("exitcode"), "stdout": dec("out-data"),
                   "stderr": dec("err-data")}
            if st.get("signal") is not None:
                out["signal"] = st["signal"]
            if st.get("out-truncated") or st.get("err-truncated"):
                out["truncated"] = True
            return out
        finally:
            writer.close()

    # ---- tracked commands: output goes to files so it survives a timeout -------------------
    async def spawn(self, argv: list[str], stdin: str | None = None) -> int:
        """Start a program without waiting (no output capture); returns its guest PID."""
        reader, writer = await self._session(10.0)
        try:
            args: dict = {"path": argv[0], "arg": argv[1:]}
            if stdin is not None:
                args["input-data"] = base64.b64encode(stdin.encode()).decode()
            return (await self._call(reader, writer, "guest-exec", 10.0, **args))["pid"]
        finally:
            writer.close()

    async def exec_status(self, pid: int) -> dict:
        reader, writer = await self._session(10.0)
        try:
            return await self._call(reader, writer, "guest-exec-status", 10.0, pid=pid)
        finally:
            writer.close()

    async def read_text(self, path: str, max_bytes: int) -> tuple[str, bool]:
        """Decoded file content ('' if missing) and whether it was truncated."""
        try:
            data, truncated = await self.read_file(path, max_bytes)
        except GuestAgentError:
            return "", False
        return data.decode("utf-8", errors="replace"), truncated

    async def write_file(self, path: str, data: bytes, mode: str = "w", timeout: float = 60.0,
                         chunk: int = CHUNK) -> int:
        reader, writer = await self._session(10.0)
        try:
            h = await self._call(reader, writer, "guest-file-open", timeout, path=path, mode=mode)
            try:
                written = 0
                for i in range(0, len(data), chunk):
                    b64 = base64.b64encode(data[i:i + chunk]).decode()
                    r = await self._call(reader, writer, "guest-file-write", timeout, handle=h, **{"buf-b64": b64})
                    written += r["count"]
                return written
            finally:
                await self._call(reader, writer, "guest-file-close", timeout, handle=h)
        finally:
            writer.close()

    async def read_file(self, path: str, max_bytes: int, timeout: float = 60.0) -> tuple[bytes, bool]:
        reader, writer = await self._session(10.0)
        try:
            h = await self._call(reader, writer, "guest-file-open", timeout, path=path, mode="r")
            try:
                buf = b""
                while len(buf) < max_bytes:
                    r = await self._call(reader, writer, "guest-file-read", timeout, handle=h,
                                         count=min(CHUNK, max_bytes - len(buf)))
                    buf += base64.b64decode(r.get("buf-b64", ""))
                    if r.get("eof"):
                        return buf, False
                return buf, True
            finally:
                await self._call(reader, writer, "guest-file-close", timeout, handle=h)
        finally:
            writer.close()
