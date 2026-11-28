"""osu! Discord bot: /link, /unlink, /recent, /compare (osu! API v2), plus YouTube music (music.py)."""

from __future__ import annotations

import asyncio
import json
import math
import logging
import os
from collections import OrderedDict
from pathlib import Path
from typing import Literal, Optional

import aiohttp
import discord
from discord import app_commands
from discord.utils import escape_markdown
from dotenv import load_dotenv

import formatting as fmt
import music
import pp
from channel_maps import ChannelMaps
from osu_api import OsuAPI, OsuAPIError
from users import LinkedUser, UserStore

log = logging.getLogger("osubot")

Mode = Literal["osu", "taiko", "fruits", "mania"]


class UserFacingError(Exception):
    """An error whose message is safe to show to the user."""


class OsuBot(discord.Client):
    def __init__(
        self,
        api: OsuAPI,
        store: UserStore,
        guild_id: int | None,
        cache_dir: str,
        calculator: pp.Calculator,
        channel_maps: ChannelMaps,
    ):
        intents = discord.Intents.default()
        # Lets /compare read beatmaps from other bots' embeds (owo, Bathbot, ...) and players' links.
        # Privileged: has to be switched on in the Developer Portal too.
        intents.message_content = True
        super().__init__(intents=intents)
        # Installable on servers and on user accounts, usable in servers, DMs and group DMs
        self.tree = app_commands.CommandTree(
            self,
            allowed_installs=app_commands.AppInstallationType(guild=True, user=True),
            allowed_contexts=app_commands.AppCommandContext(guild=True, dm_channel=True, private_channel=True),
        )
        self.api = api
        self.store = store
        self.guild_id = guild_id
        self.channel_maps = channel_maps  # last map shown per channel, for when history can't be read
        self._diff_cache: OrderedDict[str, dict] = OrderedDict()
        self.beatmap_files = pp.BeatmapFiles(api, cache_dir)
        self.calculator = calculator
        self.music = music.Music(self)

    async def setup_hook(self) -> None:
        await self.api.start()
        for cmd in (link, unlink, recent, compare, compare_message, top, *music.COMMANDS):
            self.tree.add_command(cmd)
        self.tree.on_error = on_app_command_error

        # User-installed commands only exist globally, so always sync globally
        await self.tree.sync()
        if self.guild_id:
            # Older versions synced a per-guild copy for development; remove it so commands don't show twice
            await self.tree.sync(guild=discord.Object(id=self.guild_id))

    async def close(self) -> None:
        for guild in [g for g in self.guilds if g.voice_client]:
            await self.music.disconnect(guild)
        await self.calculator.close()
        await self.api.close()
        await super().close()

    async def on_ready(self) -> None:
        log.info("Logged in as %s (%s)", self.user, getattr(self.user, "id", "?"))
        if not self.calculator.available():
            log.warning("pp calculator isn't built (see README): no pp for fails/unranked maps, if-FC or SS pp")

    async def on_voice_state_update(
        self, member: discord.Member, before: discord.VoiceState, after: discord.VoiceState
    ) -> None:
        await self.music.on_voice_state_update(member, before, after)

    # ------------------------------------------------------------ helpers

    async def resolve_user(
        self,
        interaction: discord.Interaction,
        username: str | None,
        member: discord.User | None,
        mode: str | None,
    ) -> dict:
        """Work out which osu! user a command is about and fetch their profile."""
        if username:
            user = await self.api.get_user(username, mode)
            if not user:
                raise UserFacingError(f"No osu! user named **{escape_markdown(username)}**.")
            return user

        target = member or interaction.user
        linked = self.store.get(target.id)
        if not linked:
            if target.id == interaction.user.id:
                raise UserFacingError(
                    "You haven't linked an osu! account yet. Use `/link username:<name>`, "
                    "or pass `username:` to this command."
                )
            raise UserFacingError(f"{target.mention} hasn't linked an osu! account.")

        user = await self.api.get_user(linked.user_id, mode)
        if not user:
            raise UserFacingError(f"osu! user {linked.user_id} no longer exists (restricted?).")
        if user["username"] != linked.username:  # keep the stored name current after renames
            await self.store.set(target.id, LinkedUser(user["id"], user["username"]))
        return user

    async def difficulty(self, beatmap: dict, score: dict) -> dict | None:
        """Mod-adjusted star rating / max combo from the API (osu!'s live values), cached."""
        mods = score.get("mods", [])
        ruleset = fmt.ruleset_name(score)
        key = f"{beatmap['id']}:{ruleset}:{json.dumps(mods, sort_keys=True)}"
        if key in self._diff_cache:
            self._diff_cache.move_to_end(key)
            return self._diff_cache[key]

        try:
            attrs = await self.api.get_difficulty(beatmap["id"], mods, ruleset)
        except (OsuAPIError, aiohttp.ClientError, asyncio.TimeoutError) as e:
            log.warning("difficulty attributes failed for %s: %r", beatmap["id"], e)
            return None
        if not attrs:
            return None

        self._diff_cache[key] = attrs
        if len(self._diff_cache) > 512:
            self._diff_cache.popitem(last=False)
        return attrs

    async def local_calc(self, beatmap: dict, score: dict) -> dict | None:
        """Stars and pp as played / if FC / if SS from osu!'s own calculators (the sidecar)."""
        if not self.calculator.available():
            return None
        try:
            path = await self.beatmap_files.get(beatmap)
            if path:
                return await self.calculator.calculate(path, score)
        except Exception:
            log.exception("pp calculation failed for beatmap %s", beatmap.get("id"))
        return None

    async def calc(self, beatmap: dict, score: dict) -> dict:
        """Stars, max combo and pp figures for a score.

        The sidecar runs the same code as osu! itself; without it, stars and max combo
        come from the API and there are no extra pp figures.
        """
        result = await self.local_calc(beatmap, score)
        if result:
            return result
        attrs = await self.difficulty(beatmap, score) or {}
        return {
            "star_rating": attrs.get("star_rating", beatmap.get("difficulty_rating")),
            "max_combo": attrs.get("max_combo", beatmap.get("max_combo")),
        }

    async def placement(self, score: dict, beatmap: dict) -> str:
        """"Personal Best #N and Global Top #M!" for a fresh pass, or ""."""
        if not score.get("passed") or not score.get("id"):
            return ""
        status = beatmap.get("status")
        ruleset = fmt.ruleset_name(score)

        async def position(coro) -> int | None:
            try:
                scores = await coro
            except (OsuAPIError, aiohttp.ClientError, asyncio.TimeoutError) as e:
                log.warning("placement lookup failed: %r", e)
                return None
            return next((i for i, s in enumerate(scores, 1) if s.get("id") == score["id"]), None)

        async def none() -> None:
            return None

        pb, top = await asyncio.gather(
            position(self.api.get_user_best(score["user_id"], ruleset))
            if status in ("ranked", "approved") else none(),
            position(self.api.get_beatmap_scores(beatmap["id"], ruleset))
            if status in ("ranked", "approved", "loved", "qualified") else none(),
        )
        return fmt.placement_str(pb, top)

    async def find_channel_beatmap(self, interaction: discord.Interaction) -> tuple[str, int] | None:
        """The newest beatmap posted in the channel, by anyone: us, other bots (owo, Bathbot...) or players.

        Reads message history when Discord lets it, so a map another bot posted after ours wins.
        As a user app the bot usually isn't in the server/DM and can't read history, so it falls
        back to the last map it showed there itself.
        """
        channel = interaction.channel
        if channel is None:
            return None
        scanned = 0
        if hasattr(channel, "history"):
            try:
                async for msg in channel.history(limit=50):
                    scanned += 1
                    for text in fmt.message_texts(msg):
                        ref = fmt.find_beatmap_in_text(text)
                        if ref:
                            return ref
            except discord.HTTPException as e:  # Forbidden: not in the server, or no Read Message History
                log.info("can't read history in channel %s: %s", channel.id, e)
        remembered = self.channel_maps.get(channel.id)
        if remembered:
            return "map", remembered
        log.info(
            "no beatmap in channel %s: scanned %d messages (message content intent: %s)",
            channel.id, scanned, self.intents.message_content,
        )
        return None

    async def resolve_beatmap(self, ref: tuple[str, int], mode: str | None) -> dict | None:
        """("map", id) -> that beatmap; ("set", id) -> the set's hardest difficulty (in `mode` if given)."""
        kind, ref_id = ref
        if kind == "map":
            return await self.api.get_beatmap(ref_id)
        beatmapset = await self.api.get_beatmapset(ref_id)
        diffs = (beatmapset or {}).get("beatmaps") or []
        if mode:
            diffs = [d for d in diffs if d.get("mode") == mode] or diffs
        if not diffs:
            return None
        hardest = max(diffs, key=lambda d: d.get("difficulty_rating") or 0)
        return await self.api.get_beatmap(hardest["id"])


# ---------------------------------------------------------------- embeds


def _author(embed: discord.Embed, user: dict) -> None:
    stats = user.get("statistics") or {}
    name = user["username"]
    if stats.get("pp") is not None:
        ranks = []
        if stats.get("global_rank"):
            ranks.append(f"#{stats['global_rank']:,}")
        if stats.get("country_rank"):
            ranks.append(f"{fmt.flag(user.get('country_code'))}#{stats['country_rank']:,}")
        name += f": {stats['pp']:,.2f}pp" + (f" ({' '.join(ranks)})" if ranks else "")
    embed.set_author(
        name=name,
        url=f"https://osu.ppy.sh/users/{user['id']}",
        icon_url=user.get("avatar_url"),
    )


def _thumbnail(embed: discord.Embed, beatmapset: dict | None) -> None:
    covers = (beatmapset or {}).get("covers") or {}
    if covers.get("list@2x"):
        embed.set_thumbnail(url=covers["list@2x"])


def _footer(embed: discord.Embed, beatmapset: dict | None, *extra: str) -> None:
    bs = beatmapset or {}
    parts = [f"{str(bs.get('status', '?')).capitalize()} mapset by {bs.get('creator', '?')}", *extra]
    icon = f"https://a.ppy.sh/{bs['user_id']}" if bs.get("user_id") else None
    embed.set_footer(text=" • ".join(p for p in parts if p), icon_url=icon)


def _grade_text(score: dict, beatmap: dict) -> str:
    g = fmt.grade(score)
    text = f"{fmt.grade_str(g)} {fmt.mods_str(score)}"
    if g == "F":
        pct = fmt.completion(score, beatmap)
        if pct is not None:
            text += f" @{pct:.1f}%"
    return text


def _stats_line(score: dict, calc: dict) -> str:
    """score ▸ combo ▸ acc {hits}"""
    return (
        f"{fmt.display_score(score):,} ▸ {fmt.combo_str(score, calc.get('max_combo'))} ▸ "
        f"{score.get('accuracy', 0) * 100:.2f}% {fmt.hit_counts(score)}"
    )


def recent_embed(
    score, user, beatmap, beatmapset, calc, *, index: int, tries: int | None, placement: str
) -> discord.Embed:
    g = fmt.grade(score)
    lines = [placement] if placement else []
    lines += [
        f"▸ {_grade_text(score, beatmap)}",
        f"▸ {fmt.pp_full(score, calc)}",
        f"▸ {fmt.display_score(score):,} ▸ {fmt.combo_str(score, calc.get('max_combo'))}",
        f"▸ {score.get('accuracy', 0) * 100:.2f}% {fmt.hit_counts(score)}",
        f"▸ {fmt.map_info(beatmap, score)}",
    ]

    embed = discord.Embed(
        title=escape_markdown(fmt.map_title(beatmap, beatmapset, calc.get("star_rating"))),
        url=f"https://osu.ppy.sh/b/{beatmap['id']}",
        description="\n".join(lines),
        color=fmt.GRADE_COLORS.get(g, 0x555555),
        timestamp=fmt.played_at(score),
    )
    _author(embed, user)
    _thumbnail(embed, beatmapset)
    which = f"Recent #{index}" if index > 1 else ""
    client = "lazer" if fmt.is_lazer(score) else "stable"
    _footer(embed, beatmapset, f"Try #{tries}" if tries else "", which, f"{fmt.ruleset_label(score)} {client}")
    return embed


def compare_embed(user, beatmap, beatmapset, scores, calcs, total: int) -> discord.Embed:
    blocks = []
    for i, (score, calc) in enumerate(zip(scores, calcs), start=1):
        sr = calc.get("star_rating")
        when = fmt.played_at(score)
        head = [f"**{i}.** {_grade_text(score, beatmap)}"]
        if sr is not None:
            head.append(f"{sr:.2f}★")
        if when:
            head.append(f"<t:{int(when.timestamp())}:R>")
        blocks.append(
            f"{' ▸ '.join(head)}\n▸ {fmt.pp_full(score, calc)}\n▸ {_stats_line(score, calc)}"
        )

    nomod = {"ruleset_id": scores[0].get("ruleset_id", 0), "mods": []}
    best = fmt.grade(scores[0])
    embed = discord.Embed(
        title=escape_markdown(fmt.map_title(beatmap, beatmapset, beatmap.get("difficulty_rating"))),
        url=f"https://osu.ppy.sh/b/{beatmap['id']}",
        description="\n\n".join(blocks) + f"\n\n**Map:** {fmt.map_info(beatmap, nomod)}",
        color=fmt.GRADE_COLORS.get(best, 0x555555),
    )
    _author(embed, user)
    _thumbnail(embed, beatmapset)
    shown = f"Top {len(scores)} of {total} scores" if total > len(scores) else f"{total} score(s)"
    _footer(embed, beatmapset, shown)
    return embed


TOP_SORTS = {
    "pp": "pp",
    "date": "date",
    "acc": "accuracy",
    "combo": "combo",
    "score": "score",
    "misses": "fewest misses",
}


def top_embed(user, entries, calcs, *, page: int, pages: int, ruleset: str, sort: str) -> discord.Embed:
    """entries: (position in the player's top 100, score) pairs for this page."""
    blocks = []
    for (rank, score), calc in zip(entries, calcs):
        beatmap, beatmapset = score.get("beatmap") or {}, score.get("beatmapset") or {}
        sr = calc.get("star_rating")
        name = escape_markdown(f"{beatmapset.get('title', '?')} [{beatmap.get('version', '?')}]")
        head = f"**{rank}.** [{name}](https://osu.ppy.sh/b/{beatmap.get('id')}) **{fmt.mods_str(score)}**"
        if sr is not None:
            head += f" [{sr:.2f}★]"
        when = fmt.played_at(score)
        stats = _stats_line(score, calc) + (f" ▸ <t:{int(when.timestamp())}:R>" if when else "")
        blocks.append(
            f"{head}\n▸ {fmt.grade_str(fmt.grade(score))} ▸ {fmt.pp_full(score, calc)}\n▸ {stats}"
        )

    embed = discord.Embed(description="\n\n".join(blocks), color=0xFF66AA)
    _author(embed, user)
    if user.get("avatar_url"):
        embed.set_thumbnail(url=user["avatar_url"])
    label = fmt.RULESET_LABELS[fmt.RULESETS.index(ruleset)] if ruleset in fmt.RULESETS else ruleset
    embed.set_footer(text=f"Page {page + 1}/{pages} • {label} • sorted by {TOP_SORTS.get(sort, sort)}")
    return embed


class TopView(discord.ui.View):
    """Page buttons for /top. Only the person who ran the command can flip pages."""

    PER_PAGE = 5

    def __init__(self, bot: "OsuBot", interaction: discord.Interaction, user: dict, entries, *, ruleset, sort):
        super().__init__(timeout=180)
        self.bot = bot
        self.interaction = interaction
        self.user = user
        self.entries = entries
        self.ruleset = ruleset
        self.sort = sort
        self.page = 0
        self.pages = max(1, math.ceil(len(entries) / self.PER_PAGE))
        self._calcs: dict = {}  # score id -> calc, so flipping back is instant

    async def _calc(self, score: dict) -> dict:
        key = score.get("id") or id(score)
        if key not in self._calcs:
            self._calcs[key] = await self.bot.calc(score["beatmap"], score)
        return self._calcs[key]

    async def render(self) -> discord.Embed:
        chunk = self.entries[self.page * self.PER_PAGE:(self.page + 1) * self.PER_PAGE]
        calcs = await asyncio.gather(*(self._calc(s) for _, s in chunk))
        self.first.disabled = self.prev.disabled = self.page == 0
        self.next.disabled = self.last.disabled = self.page >= self.pages - 1
        return top_embed(
            self.user, chunk, calcs, page=self.page, pages=self.pages, ruleset=self.ruleset, sort=self.sort
        )

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.interaction.user.id:
            return True
        await interaction.response.send_message("Only the person who ran the command can do that.", ephemeral=True)
        return False

    async def _go(self, interaction: discord.Interaction, page: int) -> None:
        self.page = max(0, min(page, self.pages - 1))
        await interaction.response.defer()  # working out a new page can take a few seconds
        await interaction.edit_original_response(embed=await self.render(), view=self)

    @discord.ui.button(emoji="⏮", style=discord.ButtonStyle.secondary)
    async def first(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._go(interaction, 0)

    @discord.ui.button(emoji="◀", style=discord.ButtonStyle.secondary)
    async def prev(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._go(interaction, self.page - 1)

    @discord.ui.button(emoji="▶", style=discord.ButtonStyle.secondary)
    async def next(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._go(interaction, self.page + 1)

    @discord.ui.button(emoji="⏭", style=discord.ButtonStyle.secondary)
    async def last(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._go(interaction, self.pages - 1)

    async def on_timeout(self) -> None:
        try:
            await self.interaction.edit_original_response(view=None)
        except discord.HTTPException:
            pass


# -------------------------------------------------------------- commands


@app_commands.command(name="link", description="Link your Discord account to an osu! account")
@app_commands.describe(username="Your osu! username")
async def link(interaction: discord.Interaction, username: str):
    bot: OsuBot = interaction.client  # type: ignore[assignment]
    await interaction.response.defer(ephemeral=True)
    user = await bot.api.get_user(username)
    if not user:
        raise UserFacingError(f"No osu! user named **{escape_markdown(username)}**.")
    await bot.store.set(interaction.user.id, LinkedUser(user["id"], user["username"]))
    await interaction.followup.send(
        f"Linked to **{escape_markdown(user['username'])}** (id `{user['id']}`).", ephemeral=True
    )


@app_commands.command(name="unlink", description="Remove your linked osu! account")
async def unlink(interaction: discord.Interaction):
    bot: OsuBot = interaction.client  # type: ignore[assignment]
    removed = await bot.store.remove(interaction.user.id)
    await interaction.response.send_message(
        "Unlinked your osu! account." if removed else "You don't have a linked osu! account.",
        ephemeral=True,
    )


@app_commands.command(name="recent", description="Show a player's most recent osu! play")
@app_commands.describe(
    username="osu! username (defaults to your linked account)",
    member="Use this Discord member's linked account",
    mode="Game mode (defaults to the player's main mode)",
    index="Which recent play to show (1 = newest)",
    include_fails="Include failed plays (default: yes)",
)
async def recent(
    interaction: discord.Interaction,
    username: Optional[str] = None,
    member: Optional[discord.User] = None,
    mode: Optional[Mode] = None,
    index: app_commands.Range[int, 1, 100] = 1,
    include_fails: bool = True,
):
    bot: OsuBot = interaction.client  # type: ignore[assignment]
    await interaction.response.defer()

    user = await bot.resolve_user(interaction, username, member, mode)
    # Fetch the whole list (not just one play) so retries of the same map can be counted
    scores = await bot.api.get_recent_scores(
        user["id"], mode=mode, limit=100, include_fails=include_fails
    )
    if len(scores) < index:
        what = "plays" if index == 1 else f"a #{index} recent play"
        raise UserFacingError(
            f"**{escape_markdown(user['username'])}** has no recent {what} in the last 24 hours."
        )

    score = scores[index - 1]
    beatmap = score.get("beatmap") or await bot.api.get_beatmap(score["beatmap_id"])
    if not beatmap:
        raise UserFacingError("Couldn't load the beatmap for that score.")
    beatmapset = score.get("beatmapset") or beatmap.get("beatmapset")
    calc, placement = await asyncio.gather(bot.calc(beatmap, score), bot.placement(score, beatmap))
    # Without fails in the list the count would only cover passes, which isn't a "try"
    tries = fmt.try_count(scores, index - 1) if include_fails else None

    if interaction.channel_id:
        bot.channel_maps.set(interaction.channel_id, beatmap["id"])
    await interaction.followup.send(
        embed=recent_embed(
            score, user, beatmap, beatmapset, calc, index=index, tries=tries, placement=placement
        )
    )


@app_commands.command(
    name="compare",
    description="Show a player's scores on a beatmap (defaults to the last map in this channel)",
)
@app_commands.describe(
    beatmap="Beatmap ID or link (defaults to the last map shown in this channel)",
    username="osu! username (defaults to your linked account)",
    member="Use this Discord member's linked account",
    mode="Game mode (for converts)",
)
async def compare(
    interaction: discord.Interaction,
    beatmap: Optional[str] = None,
    username: Optional[str] = None,
    member: Optional[discord.User] = None,
    mode: Optional[Mode] = None,
):
    bot: OsuBot = interaction.client  # type: ignore[assignment]
    await interaction.response.defer()

    if beatmap:
        ref = fmt.parse_beatmap_arg(beatmap)
        if ref is None:
            raise UserFacingError(
                "Couldn't read a beatmap from that. Use an ID or a link like "
                "`https://osu.ppy.sh/beatmapsets/39804#osu/129891`."
            )
    else:
        ref = await bot.find_channel_beatmap(interaction)
        if ref is None:
            raise UserFacingError(
                "No beatmap found in this channel. Pass one with `beatmap:`, or right-click a message "
                "with a map and pick **Apps → Compare**."
            )
    await send_compare(interaction, ref, username, member, mode)


@app_commands.context_menu(name="Compare")
async def compare_message(interaction: discord.Interaction, message: discord.Message):
    """Right-click a score/map message (from any bot or player) -> your scores on that map."""
    ref = next(filter(None, map(fmt.find_beatmap_in_text, fmt.message_texts(message))), None)
    if ref is None:
        raise UserFacingError("There's no beatmap link in that message.")
    await interaction.response.defer()
    await send_compare(interaction, ref, None, None, None)


async def send_compare(
    interaction: discord.Interaction,
    ref: tuple[str, int],
    username: str | None,
    member: discord.User | None,
    mode: str | None,
) -> None:
    bot: OsuBot = interaction.client  # type: ignore[assignment]
    user = await bot.resolve_user(interaction, username, member, mode)
    bmap = await bot.resolve_beatmap(ref, mode)
    if not bmap:
        what = "Beatmap" if ref[0] == "map" else "Mapset"
        raise UserFacingError(f"{what} `{ref[1]}` not found.")
    beatmap_id = bmap["id"]

    scores = await bot.api.get_user_beatmap_scores(beatmap_id, user["id"], mode)
    if not scores:
        raise UserFacingError(
            f"**{escape_markdown(user['username'])}** has no scores on "
            f"**{escape_markdown(fmt.map_title(bmap, bmap.get('beatmapset')))}**."
        )

    scores.sort(key=lambda s: (s.get("pp") or 0, s.get("total_score") or 0), reverse=True)
    shown = scores[:5]
    calcs = [await bot.calc(bmap, s) for s in shown]  # sequential: first call caches the .osu

    if interaction.channel_id:
        bot.channel_maps.set(interaction.channel_id, beatmap_id)
    await interaction.followup.send(
        embed=compare_embed(user, bmap, bmap.get("beatmapset"), shown, calcs, len(scores))
    )


def _sort_top(entries: list, sort: str, reverse: bool) -> list:
    keys = {
        "pp": lambda s: s.get("pp") or 0,
        "date": lambda s: s.get("ended_at") or s.get("created_at") or "",  # ISO 8601 sorts as text
        "acc": lambda s: s.get("accuracy") or 0,
        "combo": lambda s: s.get("max_combo") or 0,
        "score": fmt.display_score,
        "misses": lambda s: -(s.get("statistics") or {}).get("miss", 0),  # fewest first
    }
    key = keys[sort]
    return sorted(entries, key=lambda e: key(e[1]), reverse=not reverse)


@app_commands.command(name="top", description="Show a player's top plays")
@app_commands.describe(
    username="osu! username (defaults to your linked account)",
    member="Use this Discord member's linked account",
    mode="Game mode (defaults to the player's main mode)",
    sort="How to order the plays (default: pp)",
    reverse="Reverse the order",
    mods="Only plays with these mods: HDDT (includes), HDDT! (exactly), NM (no mods)",
    index="Show one play in detail (its position in the list)",
)
async def top(
    interaction: discord.Interaction,
    username: Optional[str] = None,
    member: Optional[discord.User] = None,
    mode: Optional[Mode] = None,
    sort: Literal["pp", "date", "acc", "combo", "score", "misses"] = "pp",
    reverse: bool = False,
    mods: Optional[str] = None,
    index: Optional[app_commands.Range[int, 1, 100]] = None,
):
    bot: OsuBot = interaction.client  # type: ignore[assignment]

    mods_filter = None
    if mods:
        mods_filter = fmt.parse_mods_filter(mods)
        if mods_filter is None:
            raise UserFacingError("Couldn't read those mods. Use something like `HDDT`, `HDDT!` or `NM`.")
    await interaction.response.defer()

    user = await bot.resolve_user(interaction, username, member, mode)
    ruleset = mode or user.get("playmode") or "osu"
    scores = await bot.api.get_user_best(user["id"], ruleset, 100)
    entries = list(enumerate(scores, start=1))  # keep each play's top-100 position through filtering
    if mods_filter is not None:
        entries = [e for e in entries if fmt.mods_match(e[1], *mods_filter)]
    if not entries:
        what = f" with `{mods.upper()}`" if mods else ""
        raise UserFacingError(f"**{escape_markdown(user['username'])}** has no top plays{what}.")
    entries = _sort_top(entries, sort, reverse)

    if index is not None:
        if index > len(entries):
            raise UserFacingError(f"There are only {len(entries)} plays in that list.")
        rank, score = entries[index - 1]
        beatmap = score.get("beatmap") or await bot.api.get_beatmap(score["beatmap_id"])
        if not beatmap:
            raise UserFacingError("Couldn't load the beatmap for that score.")
        calc = await bot.calc(beatmap, score)
        if interaction.channel_id:
            bot.channel_maps.set(interaction.channel_id, beatmap["id"])
        await interaction.followup.send(
            embed=recent_embed(
                score, user, beatmap, score.get("beatmapset") or beatmap.get("beatmapset"), calc,
                index=1, tries=None, placement=f"__**Personal Best #{rank}**__",
            )
        )
        return

    view = TopView(bot, interaction, user, entries, ruleset=ruleset, sort=sort)
    embed = await view.render()
    if view.pages > 1:
        await interaction.followup.send(embed=embed, view=view)
    else:
        await interaction.followup.send(embed=embed)


# ---------------------------------------------------------------- errors


async def on_app_command_error(
    interaction: discord.Interaction, error: app_commands.AppCommandError
) -> None:
    original = getattr(error, "original", error)
    if isinstance(original, (UserFacingError, music.MusicError)):
        msg = str(original)
    elif isinstance(original, OsuAPIError):
        log.warning("osu! API error: %s", original)
        msg = "The osu! API returned an error. Try again in a moment."
    elif isinstance(original, (aiohttp.ClientError, asyncio.TimeoutError)):
        log.warning("network error: %r", original)
        msg = "Couldn't reach the osu! API. Try again in a moment."
    else:
        log.exception("Unhandled error in /%s", getattr(interaction.command, "name", "?"), exc_info=original)
        msg = "Something went wrong."

    try:
        if interaction.response.is_done():
            await interaction.followup.send(msg, ephemeral=True)
        else:
            await interaction.response.send_message(msg, ephemeral=True)
    except discord.HTTPException:
        pass


# ------------------------------------------------------------------ main


def main() -> None:
    load_dotenv()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    required = ("DISCORD_TOKEN", "OSU_CLIENT_ID", "OSU_CLIENT_SECRET")
    missing = [k for k in required if not os.getenv(k)]
    if missing:
        raise SystemExit(f"Missing environment variables: {', '.join(missing)} (see env.example)")

    fmt.load_grade_emojis(os.getenv("GRADE_EMOJIS", ""))
    guild_id = os.getenv("DISCORD_GUILD_ID")
    api = OsuAPI(int(os.environ["OSU_CLIENT_ID"]), os.environ["OSU_CLIENT_SECRET"])
    users_file = os.getenv("USERS_FILE") or "users.json"
    store = UserStore(users_file)
    # kept next to users.json by default, so it lands in /data in Docker too
    channel_maps = ChannelMaps(os.getenv("CHANNEL_MAPS_FILE") or Path(users_file).with_name("channel_maps.json"))
    cache_dir = os.getenv("BEATMAP_CACHE_DIR", "cache/beatmaps")
    calculator = pp.Calculator(os.getenv("PP_CALCULATOR", pp.DEFAULT_COMMAND))
    bot = OsuBot(api, store, int(guild_id) if guild_id else None, cache_dir, calculator, channel_maps)
    try:
        bot.run(os.environ["DISCORD_TOKEN"], log_handler=None)
    except discord.PrivilegedIntentsRequired:
        raise SystemExit(
            "Discord refused the Message Content intent. Turn it on in the Developer Portal: "
            "your app -> Bot -> Privileged Gateway Intents -> Message Content Intent."
        ) from None


if __name__ == "__main__":
    main()
