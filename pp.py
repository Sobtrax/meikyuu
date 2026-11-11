"""pp / star rating from osu!'s own calculators, via the .NET sidecar in calc/.

The sidecar is optional. Without it the bot falls back to the API's star rating and
only shows the pp the API gives it (none for fails, unranked maps, if-FC or SS).
"""

from __future__ import annotations

import asyncio
import hashlib
import itertools
import json
import logging
import os
import shlex
from pathlib import Path

log = logging.getLogger("osubot.pp")

DEFAULT_COMMAND = "dotnet calc/out/PpCalc.dll"


class BeatmapFiles:
    """.osu files cached on disk, re-downloaded when the map's checksum changes."""

    def __init__(self, api, directory: str | os.PathLike):
        self.api = api
        self.dir = Path(directory)

    async def get(self, beatmap: dict) -> Path | None:
        path = self.dir / f"{int(beatmap['id'])}.osu"
        checksum = beatmap.get("checksum")
        if path.exists():
            if not checksum or hashlib.md5(path.read_bytes()).hexdigest() == checksum:
                return path

        data = await self.api.get_osu_file(beatmap["id"])
        if not data:
            return None
        self.dir.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_bytes(data)
        os.replace(tmp, path)
        return path


class CalculatorError(Exception):
    pass


class Calculator:
    """Client for the sidecar: one JSON request per line on its stdin, replies on stdout."""

    def __init__(self, command: str = DEFAULT_COMMAND, timeout: float = 30):
        self.command = shlex.split(command)
        self.timeout = timeout
        self._proc: asyncio.subprocess.Process | None = None
        self._reader: asyncio.Task | None = None
        self._pending: dict[int, asyncio.Future] = {}
        self._ids = itertools.count(1)
        self._start_lock = asyncio.Lock()

    def available(self) -> bool:
        """Whether the sidecar looks built (the .dll the command points at exists)."""
        dll = next((a for a in self.command if a.endswith(".dll")), None)
        return dll is None or Path(dll).exists()

    async def _ensure_started(self) -> asyncio.subprocess.Process:
        async with self._start_lock:
            if self._proc is None or self._proc.returncode is not None:
                self._proc = await asyncio.create_subprocess_exec(
                    *self.command, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE
                )
                self._reader = asyncio.create_task(self._read_replies(self._proc))
                log.info("started pp calculator (pid %s)", self._proc.pid)
            return self._proc

    async def _read_replies(self, proc: asyncio.subprocess.Process) -> None:
        assert proc.stdout is not None
        while line := await proc.stdout.readline():
            try:
                reply = json.loads(line)
            except json.JSONDecodeError:
                log.warning("pp calculator printed non-JSON: %r", line[:200])
                continue
            fut = self._pending.pop(reply.get("id"), None)
            if fut and not fut.done():
                fut.set_result(reply)

        code = await proc.wait()
        (log.info if code == 0 else log.warning)("pp calculator exited (code %s)", code)
        for fut in self._pending.values():
            if not fut.done():
                fut.set_exception(CalculatorError("pp calculator exited"))
        self._pending.clear()

    async def calculate(self, beatmap_path: Path, score: dict) -> dict:
        """Stars, max combo, and pp as played / if FC / if SS."""
        proc = await self._ensure_started()
        assert proc.stdin is not None
        req_id = next(self._ids)
        fut = asyncio.get_running_loop().create_future()
        self._pending[req_id] = fut

        line = json.dumps({"id": req_id, "beatmap": str(beatmap_path.resolve()), "score": score})
        try:
            proc.stdin.write(line.encode() + b"\n")
            await proc.stdin.drain()
            reply = await asyncio.wait_for(fut, self.timeout)
        finally:
            self._pending.pop(req_id, None)

        if "error" in reply:
            raise CalculatorError(reply["error"])
        return reply

    async def close(self) -> None:
        if self._proc and self._proc.returncode is None:
            assert self._proc.stdin is not None
            self._proc.stdin.close()  # the sidecar exits once stdin closes
            try:
                await asyncio.wait_for(self._proc.wait(), 5)
            except asyncio.TimeoutError:
                self._proc.kill()
        if self._reader:
            self._reader.cancel()
