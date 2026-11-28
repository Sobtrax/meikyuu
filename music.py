"""YouTube playback in voice channels: /play, /add, /queue, /skip, /clear, /stop, /disconnect.

Tracks are looked up with yt-dlp when queued. When one plays, yt-dlp streams its audio into
FFmpeg through a pipe (YouTube answers 403 to FFmpeg fetching the stream URL itself), reusing
that lookup so playback starts quickly; the next track is looked up while the current one
plays. Lookups are redone after INFO_TTL, since YouTube's stream URLs expire. Nothing is
saved to disk.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import time
from collections import deque
from dataclasses import dataclass, field
from urllib.parse import parse_qs, urlparse

import discord
import yt_dlp
from discord import app_commands
from discord.utils import escape_markdown

log = logging.getLogger("osubot")

MAX_QUEUE = 500
MAX_PLAYLIST = 100  # tracks taken from one playlist link
PLAYLIST_SCAN = 1000  # how far into a playlist to look for the video a watch?v=...&list=... link starts at
INFO_TTL = 30 * 60  # stream URLs last ~6 hours; refresh well before that
YOUTUBE_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be"}

_YDL_BASE = {
    "quiet": True,
    "no_warnings": True,
    "noplaylist": True,
    "source_address": "0.0.0.0",  # IPv6 often gets rate limited by YouTube
    "logger": logging.getLogger("osubot.yt-dlp"),
}
# Just titles and durations (YouTube lists 100 per request); videos are looked up when they're about to play
_YDL_PLAYLIST = {**_YDL_BASE, "noplaylist": False, "extract_flat": "in_playlist", "playlistend": PLAYLIST_SCAN}
UNAVAILABLE = {"[Private video]", "[Deleted video]", "[Unavailable video]"}

# FFmpeg otherwise reads up to 5 MB of the pipe to work out the format before playing anything
FFMPEG_BEFORE = "-probesize 32k -analyzeduration 0"


class MusicError(Exception):
    """An error whose message is safe to show to the user."""


class YtdlpAudio(discord.FFmpegOpusAudio):
    """A video's audio: yt-dlp downloads it to stdout, FFmpeg reads it from a pipe.

    Takes the info from an earlier lookup, so yt-dlp starts downloading without asking YouTube again.
    """

    def __init__(self, info: dict):
        with tempfile.NamedTemporaryFile("w", suffix=".info.json", delete=False) as f:
            json.dump(info, f)
        self._info_file = f.name
        self._ytdlp: subprocess.Popen | None = None
        try:
            self._ytdlp = subprocess.Popen(
                [sys.executable, "-m", "yt_dlp", "--quiet", "--no-warnings", "-4",
                 "-f", "bestaudio/best", "-o", "-", "--load-info-json", self._info_file],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
            )  # stderr goes to the bot's log, so a video that fails to load says why there
            super().__init__(self._ytdlp.stdout, pipe=True, before_options=FFMPEG_BEFORE, options="-vn")
        except Exception:
            self._stop_ytdlp()
            raise

    def cleanup(self) -> None:
        super().cleanup()
        self._stop_ytdlp()

    def _stop_ytdlp(self) -> None:
        if self._ytdlp:
            if self._ytdlp.poll() is None:
                self._ytdlp.kill()
            self._ytdlp.wait()
            self._ytdlp.stdout.close()  # type: ignore[union-attr]
        try:
            os.unlink(self._info_file)
        except FileNotFoundError:
            pass


@dataclass
class Track:
    url: str
    title: str
    duration: int | None
    requester: str
    info: dict | None = field(default=None, repr=False)  # full yt-dlp lookup, with stream URLs
    looked_up: float = 0.0  # time.monotonic() of that lookup

    def fresh_info(self) -> dict | None:
        if self.info and time.monotonic() - self.looked_up < INFO_TTL:
            return self.info
        return None


def _duration(seconds: int | None) -> str:
    if not seconds:
        return "live" if seconds is None else "?"
    m, s = divmod(int(seconds), 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02}:{s:02}" if h else f"{m}:{s:02}"


def _describe(track: Track) -> str:
    return f"[{escape_markdown(track.title)}](<{track.url}>) `{_duration(track.duration)}`"


def _is_url(query: str) -> bool:
    return query.startswith(("http://", "https://"))


def _extract(query: str, opts: dict) -> dict:
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            return ydl.sanitize_info(ydl.extract_info(query, download=False))  # JSON-safe, for --load-info-json
    except yt_dlp.utils.DownloadError as e:
        msg = str(e)
        if "Unable to download" in msg or "Unable to connect" in msg:
            raise MusicError("Couldn't reach YouTube. Try again in a moment.") from None
        # strip "ERROR: [youtube] <id>: "; what's left ("Video unavailable. This video is private") is readable
        msg = re.sub(r"^ERROR: (\[[^\]]+\] )?([\w-]+: )?", "", msg).split(";")[0]
        raise MusicError(f"YouTube: {msg}") from None


@dataclass
class Found:
    tracks: list[Track]
    playlist: str | None = None  # title, when the query was a playlist
    cut: bool = False  # the playlist had more than MAX_PLAYLIST tracks


def _playlist_link(url: str) -> tuple[str | None, str | None]:
    """(playlist ID, video ID) from a YouTube link, either of which may be missing."""
    parsed = urlparse(url)
    params = parse_qs(parsed.query)
    video = params.get("v", [None])[0]
    if (parsed.hostname or "").lower() == "youtu.be":
        video = parsed.path.strip("/") or None
    return params.get("list", [None])[0], video


async def resolve(query: str, requester: str) -> Found:
    """Turn a YouTube URL (video or playlist) or search terms into tracks."""
    query = query.strip()
    playlist_id = video_id = None
    if _is_url(query):
        if (urlparse(query).hostname or "").lower() not in YOUTUBE_HOSTS:
            raise MusicError("Only YouTube links are supported. Or type search terms instead.")
        playlist_id, video_id = _playlist_link(query)
    else:
        query = f"ytsearch1:{query}"

    # Single videos and search results get a full lookup, which playback reuses; playlists only list titles
    if playlist_id:
        # Without a starting video only the first MAX_PLAYLIST are needed, plus spares for unavailable ones
        opts = {**_YDL_PLAYLIST, "playlistend": PLAYLIST_SCAN if video_id else MAX_PLAYLIST + 50}
    else:
        opts = _YDL_BASE
    info = await asyncio.to_thread(_extract, query, opts)
    looked_up = time.monotonic()
    is_playlist = info.get("_type") == "playlist"
    entries = [e for e in (info.get("entries") or []) if e] if is_playlist else [info]

    if playlist_id and video_id:
        # watch?v=X&list=Y: start where the link points, like YouTube does
        start = next((i for i, e in enumerate(entries) if e.get("id") == video_id), 0)
        entries = entries[start:]
    entries = [e for e in entries if e.get("title") not in UNAVAILABLE]
    cut = len(entries) > MAX_PLAYLIST
    entries = entries[:MAX_PLAYLIST]

    tracks = []
    for entry in entries:
        url = entry.get("webpage_url") or entry.get("url")
        if not url:
            continue
        if not _is_url(url):  # flat playlist entries can be bare video IDs
            url = f"https://www.youtube.com/watch?v={url}"
        track = Track(url, entry.get("title") or url, entry.get("duration"), requester)
        if entry.get("formats"):
            track.info, track.looked_up = entry, looked_up
        tracks.append(track)
    if not tracks:
        raise MusicError("Nothing found on YouTube for that.")
    if not (playlist_id and is_playlist):
        return Found(tracks)
    return Found(tracks, info.get("title") or "playlist", cut)


class GuildPlayer:
    """Queue and playback state for one server."""

    def __init__(self, bot: discord.Client, guild: discord.Guild):
        self.bot = bot
        self.guild = guild
        self.queue: deque[Track] = deque()
        self.current: Track | None = None
        self.text_channel: discord.abc.Messageable | None = None  # where "Now playing" goes
        self._lock = asyncio.Lock()

    @property
    def voice(self) -> discord.VoiceClient | None:
        return self.guild.voice_client  # type: ignore[return-value]

    def busy(self) -> bool:
        vc = self.voice
        return bool(vc and (vc.is_playing() or vc.is_paused())) or self._lock.locked()

    async def play_next(self) -> None:
        """Start the next queued track, skipping ones that fail to load."""
        async with self._lock:
            vc = self.voice
            if not vc or not vc.is_connected() or vc.is_playing() or vc.is_paused():
                return
            while self.queue:
                track = self.queue.popleft()
                try:
                    source = YtdlpAudio(await self._look_up(track))
                except MusicError as e:
                    await self._say(f"Skipping **{escape_markdown(track.title)}**: {e}")
                    continue
                except Exception:
                    log.exception("couldn't start playback of %s", track.url)
                    await self._say(f"Skipping **{escape_markdown(track.title)}**: couldn't load it.")
                    continue
                self.current = track
                vc.play(source, after=lambda error, t=track: self._after(t, error))
                await self._say(f"Now playing {_describe(track)} (requested by {escape_markdown(track.requester)})")
                if self.queue:
                    self.bot.loop.create_task(self._prefetch(self.queue[0]))
                return
            self.current = None

    async def _look_up(self, track: Track) -> dict:
        info = track.fresh_info()
        if not info:
            info = await asyncio.to_thread(_extract, track.url, _YDL_BASE)
            track.info, track.looked_up = info, time.monotonic()
        return info

    async def _prefetch(self, track: Track) -> None:
        """Look up the next track while this one plays, so it starts right away."""
        try:
            await self._look_up(track)
        except Exception as e:  # play_next tries again and reports it
            log.info("prefetch of %s failed: %r", track.url, e)

    def _after(self, track: Track, error: Exception | None) -> None:
        # Runs on the voice thread when a track ends, is skipped or is stopped
        if error:
            log.warning("playback error in guild %s: %r", self.guild.id, error)
        self.bot.loop.call_soon_threadsafe(self._finished, track)

    def _finished(self, track: Track) -> None:
        if self.current is not track:  # stopped on purpose (stop() already cleared it)
            return
        self.current = None
        self.bot.loop.create_task(self.play_next())

    def skip(self) -> bool:
        vc = self.voice
        if not vc or not (vc.is_playing() or vc.is_paused()):
            return False
        vc.stop()  # _after starts the next track
        return True

    def stop(self) -> bool:
        """End the current track without starting the next one; the queue is kept."""
        vc = self.voice
        if not vc or not (vc.is_playing() or vc.is_paused()):
            return False
        self.current = None  # before vc.stop(), so _finished doesn't start the next track
        vc.stop()
        return True

    async def _say(self, text: str) -> None:
        if self.text_channel:
            try:
                await self.text_channel.send(text, suppress_embeds=True)
            except discord.HTTPException as e:
                log.warning("couldn't post in %s: %r", getattr(self.text_channel, "id", "?"), e)


class Music:
    """One GuildPlayer per server the bot plays in."""

    def __init__(self, bot: discord.Client):
        self.bot = bot
        self.players: dict[int, GuildPlayer] = {}

    def player(self, guild: discord.Guild) -> GuildPlayer:
        if guild.id not in self.players:
            self.players[guild.id] = GuildPlayer(self.bot, guild)
        return self.players[guild.id]

    async def disconnect(self, guild: discord.Guild) -> bool:
        player = self.players.pop(guild.id, None)
        if player:
            player.queue.clear()
            player.stop()
        vc = guild.voice_client
        if not vc:
            return False
        await vc.disconnect(force=True)
        return True

    async def on_voice_state_update(
        self, member: discord.Member, before: discord.VoiceState, after: discord.VoiceState
    ) -> None:
        if not self.bot.user or member.id != self.bot.user.id:
            return
        if before.channel and not after.channel:  # kicked, or the channel was deleted
            player = self.players.pop(member.guild.id, None)
            if player:
                player.queue.clear()
                player.stop()


# -------------------------------------------------------------- commands


def _music(interaction: discord.Interaction) -> Music:
    return interaction.client.music  # type: ignore[attr-defined]


def _guild(interaction: discord.Interaction) -> discord.Guild:
    # guild_only + guild installs only, but a server can still have the commands without the bot user
    if not interaction.guild or not isinstance(interaction.user, discord.Member):
        raise MusicError("Music only works in servers the bot has been added to.")
    return interaction.guild


async def _join(interaction: discord.Interaction, guild: discord.Guild) -> discord.VoiceClient:
    """The bot's voice connection, joining the caller's channel if it isn't in one."""
    if guild.voice_client:
        return guild.voice_client  # type: ignore[return-value]
    voice = interaction.user.voice  # type: ignore[union-attr]
    if not voice or not voice.channel:
        raise MusicError("Join a voice channel first.")
    perms = voice.channel.permissions_for(guild.me)
    if not (perms.connect and perms.speak):
        raise MusicError(f"I need the Connect and Speak permissions in {voice.channel.mention}.")
    try:
        return await voice.channel.connect(self_deaf=True)
    except (asyncio.TimeoutError, discord.ClientException) as e:
        log.warning("voice connect to %s failed: %r", voice.channel.id, e)
        raise MusicError(f"Couldn't join {voice.channel.mention}. Try again in a moment.") from None
    except RuntimeError as e:  # PyNaCl / davey missing
        log.error("voice support isn't installed: %s", e)
        raise MusicError("Voice support isn't installed on the bot (see README).") from None


def _require_same_channel(interaction: discord.Interaction, guild: discord.Guild) -> None:
    vc = guild.voice_client
    user_voice = interaction.user.voice  # type: ignore[union-attr]
    if vc and (not user_voice or user_voice.channel != vc.channel):
        raise MusicError(f"You need to be in {vc.channel.mention} to control playback.")


def _queued_message(found: Found, tracks: list[Track], dropped: int, position: int) -> str:
    if found.playlist:
        msg = f"Queued **{len(tracks)}** track{'s' if len(tracks) != 1 else ''} from **{escape_markdown(found.playlist)}**."
        if found.cut:
            msg += f" Left out the rest: playlists are capped at {MAX_PLAYLIST} tracks."
    else:
        msg = f"Queued {_describe(tracks[0])}" + (f" at position {position}." if position > 1 else ".")
    if dropped:
        msg += f" {dropped} didn't fit (the queue holds {MAX_QUEUE})."
    return msg


async def _enqueue(interaction: discord.Interaction, player: GuildPlayer, query: str) -> str:
    found = await resolve(query, interaction.user.display_name)
    room = MAX_QUEUE - len(player.queue)
    if room <= 0:
        raise MusicError(f"The queue is full ({MAX_QUEUE} tracks). Use `/clear` or wait a bit.")
    added = found.tracks[:room]
    player.queue.extend(added)
    return _queued_message(found, added, len(found.tracks) - len(added), len(player.queue))


def _guild_command(func):
    # Voice needs the bot user in the server, so these don't exist for user installs
    return app_commands.guild_only()(app_commands.allowed_installs(guilds=True, users=False)(func))


@app_commands.command(name="play", description="Play from YouTube, joining your voice channel if needed")
@app_commands.describe(query="YouTube link (video or playlist) or search terms. Leave empty to resume the queue")
@_guild_command
async def play(interaction: discord.Interaction, query: str | None = None):
    guild = _guild(interaction)
    music = _music(interaction)
    _require_same_channel(interaction, guild)
    await interaction.response.defer()

    await _join(interaction, guild)
    player = music.player(guild)
    player.text_channel = interaction.channel  # type: ignore[assignment]

    msg = await _enqueue(interaction, player, query) if query else None
    if player.busy():
        await interaction.followup.send(msg or "Already playing. Use `/add` to queue more.")
        return
    if not player.queue:
        await interaction.followup.send("The queue is empty. Use `/play query:` to add something.")
        return
    await interaction.followup.send(msg or f"Resuming the queue ({len(player.queue)} tracks).")
    await player.play_next()


@app_commands.command(name="add", description="Add a YouTube video, playlist or search result to the queue")
@app_commands.describe(query="YouTube link (video or playlist) or search terms")
@_guild_command
async def add(interaction: discord.Interaction, query: str):
    guild = _guild(interaction)
    _require_same_channel(interaction, guild)
    await interaction.response.defer()
    player = _music(interaction).player(guild)
    msg = await _enqueue(interaction, player, query)
    if not guild.voice_client:
        msg += " Use `/play` to start."
    elif not player.busy():
        msg += " Use `/play` to resume."
    await interaction.followup.send(msg)


@app_commands.command(name="queue", description="Show what's playing and what's queued")
@_guild_command
async def queue(interaction: discord.Interaction):
    guild = _guild(interaction)
    player = _music(interaction).players.get(guild.id)
    if not player or (not player.current and not player.queue):
        await interaction.response.send_message("Nothing is playing and the queue is empty.", ephemeral=True)
        return

    lines = []
    if player.current:
        lines.append(f"**Now playing:** {_describe(player.current)}")
    for i, track in enumerate(list(player.queue)[:10], 1):
        lines.append(f"`{i}.` {_describe(track)} · {escape_markdown(track.requester)}")
    if len(player.queue) > 10:
        lines.append(f"…and {len(player.queue) - 10} more")
    total = sum(t.duration or 0 for t in player.queue)
    embed = discord.Embed(title="Queue", description="\n".join(lines), color=0xFF66AA)
    embed.set_footer(text=f"{len(player.queue)} queued · {_duration(total) if total else '0:00'} total")
    await interaction.response.send_message(embed=embed)


@app_commands.command(name="skip", description="Skip the current track")
@_guild_command
async def skip(interaction: discord.Interaction):
    guild = _guild(interaction)
    _require_same_channel(interaction, guild)
    player = _music(interaction).players.get(guild.id)
    if not player or not player.skip():
        await interaction.response.send_message("Nothing is playing.", ephemeral=True)
        return
    await interaction.response.send_message("Skipped.")


@app_commands.command(name="clear", description="Remove everything from the queue")
@_guild_command
async def clear(interaction: discord.Interaction):
    guild = _guild(interaction)
    _require_same_channel(interaction, guild)
    player = _music(interaction).players.get(guild.id)
    count = len(player.queue) if player else 0
    if player:
        player.queue.clear()
    await interaction.response.send_message(f"Cleared {count} track{'s' if count != 1 else ''} from the queue.")


@app_commands.command(name="stop", description="Stop playback (the queue is kept; /play resumes it)")
@_guild_command
async def stop(interaction: discord.Interaction):
    guild = _guild(interaction)
    _require_same_channel(interaction, guild)
    player = _music(interaction).players.get(guild.id)
    if not player or not player.stop():
        await interaction.response.send_message("Nothing is playing.", ephemeral=True)
        return
    await interaction.response.send_message("Stopped.")


@app_commands.command(name="disconnect", description="Leave the voice channel and clear the queue")
@_guild_command
async def disconnect(interaction: discord.Interaction):
    guild = _guild(interaction)
    _require_same_channel(interaction, guild)
    if not await _music(interaction).disconnect(guild):
        await interaction.response.send_message("I'm not in a voice channel.", ephemeral=True)
        return
    await interaction.response.send_message("Disconnected.")


COMMANDS = (play, add, queue, skip, clear, stop, disconnect)
