"""Last beatmap the bot showed in each channel, persisted to a JSON file.

/compare uses this when it can't read a channel's history (as a user app in a server
or DM the bot isn't part of), so it has to survive restarts.

File format: {"<channel id>": <beatmap id>, ...}, oldest first.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path

log = logging.getLogger("osubot")


class ChannelMaps:
    def __init__(self, path: str | os.PathLike, limit: int = 5000):
        self.path = Path(path)
        self.limit = limit
        self._maps: dict[int, int] = {}
        if self.path.exists():
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8") or "{}")
                self._maps = {int(k): int(v) for k, v in raw.items()}
            except (ValueError, AttributeError) as e:  # a broken file only loses this cache
                log.warning("ignoring unreadable %s: %s", self.path, e)

    def get(self, channel_id: int) -> int | None:
        return self._maps.get(channel_id)

    def set(self, channel_id: int, beatmap_id: int) -> None:
        if self._maps.get(channel_id) == beatmap_id:
            return
        self._maps.pop(channel_id, None)  # re-insert so the dict stays ordered oldest -> newest
        self._maps[channel_id] = beatmap_id
        while len(self._maps) > self.limit:
            del self._maps[next(iter(self._maps))]
        self._save()

    def _save(self) -> None:
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps({str(k): v for k, v in self._maps.items()}), encoding="utf-8")
        os.replace(tmp, self.path)
