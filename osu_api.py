"""Minimal async client for the osu! API v2 (client credentials flow)."""

from __future__ import annotations

import asyncio
import time
from typing import Any
from urllib.parse import quote

import aiohttp

API_BASE = "https://osu.ppy.sh/api/v2"
OSU_FILE_URL = "https://osu.ppy.sh/osu/{}"
TOKEN_URL = "https://osu.ppy.sh/oauth/token"

# 20220705+ returns the new (lazer-style) score format: mods as objects,
# statistics as great/ok/meh/miss, total_score + legacy_total_score, ended_at, ...
API_VERSION = "20220705"


class OsuAPIError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(f"osu! API error {status}: {message}")
        self.status = status


class OsuAPI:
    def __init__(self, client_id: int, client_secret: str):
        self.client_id = client_id
        self.client_secret = client_secret
        self._session: aiohttp.ClientSession | None = None
        self._token: str | None = None
        self._token_expires = 0.0
        self._token_lock = asyncio.Lock()

    async def start(self) -> None:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                headers={"Accept": "application/json", "x-api-version": API_VERSION},
                timeout=aiohttp.ClientTimeout(total=15),
            )

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()

    # ---------------------------------------------------------------- auth

    async def _get_token(self) -> str:
        async with self._token_lock:
            if self._token and time.monotonic() < self._token_expires - 60:
                return self._token

            data = {
                "client_id": str(self.client_id),
                "client_secret": self.client_secret,
                "grant_type": "client_credentials",
                "scope": "public",
            }
            assert self._session is not None, "call start() first"
            async with self._session.post(TOKEN_URL, data=data) as resp:
                if resp.status != 200:
                    raise OsuAPIError(resp.status, (await resp.text())[:200])
                payload = await resp.json()

            self._token = payload["access_token"]
            self._token_expires = time.monotonic() + payload.get("expires_in", 86400)
            return self._token

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json: Any = None,
    ) -> Any:
        assert self._session is not None, "call start() first"
        # aiohttp rejects None/bool query values, so drop/convert them
        if params:
            params = {
                k: (int(v) if isinstance(v, bool) else v)
                for k, v in params.items()
                if v is not None
            }

        for attempt in range(2):
            token = await self._get_token()
            headers = {"Authorization": f"Bearer {token}"}
            async with self._session.request(
                method, API_BASE + path, params=params, json=json, headers=headers
            ) as resp:
                status = resp.status
                body = await resp.json() if status < 400 else await resp.text()

            if status == 401 and attempt == 0:
                self._token = None  # token revoked/expired early, fetch a new one
                continue
            if status == 404:
                return None
            if status >= 400:
                raise OsuAPIError(status, str(body)[:200])
            return body
        raise OsuAPIError(401, "unauthorized")

    # ----------------------------------------------------------- endpoints

    async def get_user(self, user: int | str, mode: str | None = None) -> dict | None:
        """Look up a user by ID (int) or username (str)."""
        ident = str(user) if isinstance(user, int) else "@" + quote(user.strip(), safe="")
        path = f"/users/{ident}" + (f"/{mode}" if mode else "")
        return await self._request("GET", path)

    async def get_recent_scores(
        self,
        user_id: int,
        *,
        mode: str | None = None,
        limit: int = 1,
        offset: int = 0,
        include_fails: bool = True,
    ) -> list[dict]:
        params = {"include_fails": include_fails, "mode": mode, "limit": limit, "offset": offset}
        return await self._request("GET", f"/users/{user_id}/scores/recent", params=params) or []

    async def get_user_best(self, user_id: int, mode: str | None = None, limit: int = 100) -> list[dict]:
        params = {"mode": mode, "limit": limit}
        return await self._request("GET", f"/users/{user_id}/scores/best", params=params) or []

    async def get_beatmap_scores(self, beatmap_id: int, mode: str | None = None) -> list[dict]:
        """The map's global leaderboard (top 50)."""
        data = await self._request("GET", f"/beatmaps/{beatmap_id}/scores", params={"mode": mode})
        return (data or {}).get("scores", [])

    async def get_osu_file(self, beatmap_id: int) -> bytes | None:
        """The raw .osu file (public, no token needed)."""
        assert self._session is not None, "call start() first"
        async with self._session.get(OSU_FILE_URL.format(int(beatmap_id))) as resp:
            if resp.status == 404:
                return None
            if resp.status >= 400:
                raise OsuAPIError(resp.status, (await resp.text())[:200])
            return await resp.read() or None

    async def get_beatmapset(self, beatmapset_id: int) -> dict | None:
        return await self._request("GET", f"/beatmapsets/{beatmapset_id}")

    async def get_beatmap(self, beatmap_id: int) -> dict | None:
        return await self._request("GET", f"/beatmaps/{beatmap_id}")

    async def get_user_beatmap_scores(
        self, beatmap_id: int, user_id: int, mode: str | None = None
    ) -> list[dict]:
        # "mode" is the documented name, newer docs call it "ruleset"; send both.
        params = {"mode": mode, "ruleset": mode}
        data = await self._request(
            "GET", f"/beatmaps/{beatmap_id}/scores/users/{user_id}/all", params=params
        )
        return (data or {}).get("scores", [])

    async def get_difficulty(
        self, beatmap_id: int, mods: list[dict] | list[str], ruleset: str
    ) -> dict | None:
        """Mod-adjusted difficulty attributes (star_rating, max_combo, ...)."""
        data = await self._request(
            "POST",
            f"/beatmaps/{beatmap_id}/attributes",
            json={"mods": mods, "ruleset": ruleset},
        )
        return (data or {}).get("attributes")
