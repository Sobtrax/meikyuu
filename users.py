"""Discord user -> osu! account links, persisted to a JSON file.

File format:
{
  "123456789012345678": {"user_id": 2, "username": "peppy"}
}
"""

from __future__ import annotations

import asyncio
import json
import os
from dataclasses import asdict, dataclass
from pathlib import Path


@dataclass
class LinkedUser:
    user_id: int
    username: str


class UserStore:
    def __init__(self, path: str | os.PathLike):
        self.path = Path(path)
        self._lock = asyncio.Lock()
        self._users: dict[int, LinkedUser] = {}
        self._load()

    def _load(self) -> None:
        if not self.path.exists():
            return
        raw = json.loads(self.path.read_text(encoding="utf-8") or "{}")
        for discord_id, entry in raw.items():
            self._users[int(discord_id)] = LinkedUser(
                user_id=int(entry["user_id"]), username=str(entry["username"])
            )

    def get(self, discord_id: int) -> LinkedUser | None:
        return self._users.get(discord_id)

    async def set(self, discord_id: int, user: LinkedUser) -> None:
        async with self._lock:
            self._users[discord_id] = user
            self._save()

    async def remove(self, discord_id: int) -> bool:
        async with self._lock:
            removed = self._users.pop(discord_id, None) is not None
            if removed:
                self._save()
            return removed

    def _save(self) -> None:
        data = {str(k): asdict(v) for k, v in self._users.items()}
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        os.replace(tmp, self.path)  # atomic, so a crash mid-write can't corrupt the file
