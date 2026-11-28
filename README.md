# osu! Discord bot

Slash-command bot using the osu! API v2.

| Command | What it does |
|---|---|
| `/link username` | Links your Discord account to an osu! account (stores user ID + username) |
| `/unlink` | Removes your link |
| `/recent [username] [member] [mode] [index] [include_fails]` | Most recent play (last 24 h): grade, score, acc, pp / max pp, combo, hits, if-FC pp, mod-adjusted map info (length, BPM, CS/AR/OD/HP, ★), try count, personal best / global top placement |
| `/compare [beatmap] [username] [member] [mode]` | Your top 5 scores on a map with pp / max pp and if-FC pp. Without `beatmap`, uses the last map shown in the channel |
| Right-click a message → **Apps → Compare** | Your scores on the map in that message, from any bot (owo, Bathbot, …) or a player's link. Works as a user app too, where `/compare` can't read the channel |
| `/top [username] [member] [mode] [sort] [reverse] [mods] [index]` | Top 100 plays, 5 per page with page buttons: mod-adjusted ★, pp / max pp, if-FC pp, combo, acc, hits. `sort` by pp, date, acc, combo, score or misses; `mods` filters (`HDDT` includes, `HDDT!` exactly, `NM` nomod); `index` shows one play in full |

With no `username`/`member`, commands use your linked account.

### Music (YouTube)

Only in servers the bot has been added to (not as a user app), since it has to join voice.

| Command | What it does |
|---|---|
| `/play [query]` | Joins your voice channel if the bot isn't in one, queues `query` and starts playing. Without `query`, resumes the queue after `/stop` |
| `/add query` | Adds to the queue without starting playback |
| `/queue` | What's playing and the next 10 tracks |
| `/skip` | Skips the current track |
| `/clear` | Empties the queue (the current track keeps playing) |
| `/stop` | Stops the current track. The queue is kept, `/play` continues it |
| `/disconnect` | Leaves the voice channel and empties the queue |

`query` is a YouTube video or playlist link, or search terms (the first result is used). Any link with
`list=` queues the playlist, up to 100 tracks: a playlist page from the top, a video opened from a
playlist (`watch?v=…&list=…`, `youtu.be/…?list=…`) from that video on, like YouTube plays it. Mixes work
too. Private and deleted videos are skipped. Other sites aren't accepted.
When the bot is in a voice channel, you have to be in that channel to control it.

## Setup

1. Create an osu! OAuth app at <https://osu.ppy.sh/home/account/edit#oauth> (any callback URL).
2. Create a Discord application + bot at <https://discord.com/developers/applications>.
   Under **Installation**, tick both **User Install** and **Guild Install**. Give User Install the
   `applications.commands` scope, and Guild Install `applications.commands` + `bot` with the
   *Send Messages*, *Embed Links*, *Read Message History*, *Connect* and *Speak* permissions.
   Under **Bot → Privileged Gateway Intents**, turn on **Message Content Intent** (the bot won't start
   without it). It lets `/compare` see maps in other bots' and players' messages.

3. Install and run. Music needs [FFmpeg](https://ffmpeg.org) and [Deno](https://deno.com)
   (yt-dlp uses it to get past YouTube's JavaScript challenges) on your `PATH`; the Docker image has both.

   ```bash
   python -m venv .venv && source .venv/bin/activate
   pip install -r requirements.txt
   cp env.example .env   # fill in the values
   python bot.py
   ```

4. Optional but recommended: build the pp calculator (needs the [.NET 10 SDK](https://dotnet.microsoft.com/download)):

   ```bash
   dotnet publish calc -c Release -o calc/out
   ```

### Docker

The image builds the pp calculator and runs the bot (amd64 and arm64):

```bash
cp env.example .env    # fill in the values
mkdir -p data           # account links + .osu cache live here
cp users.json data/     # if you already have links from running it locally
docker compose up -d --build
docker compose logs -f
```

Inside the container `USERS_FILE` and `BEATMAP_CACHE_DIR` always point into `/data` (`./data` on the host),
whatever `.env` says. Create `./data` yourself before the first start: if Docker creates it, it's owned by root
and the bot (uid 1000) can't write to it. To pick up a new osu! pp update, bump `OsuVersion` in
`calc/PpCalc.csproj` and run `docker compose up -d --build`.

### Installing

- **As a user app** (works everywhere, no bot in the server needed):
  `https://discord.com/oauth2/authorize?client_id=<APP_ID>&integration_type=1&scope=applications.commands`
- **In a server**:
  `https://discord.com/oauth2/authorize?client_id=<APP_ID>&integration_type=0&scope=applications.commands+bot&permissions=3230720`

Either way, the commands work in servers, DMs and group DMs. Some differences when used as a user app
in a server the bot isn't in:

- The server can block external apps, in which case Discord shows the reply only to you.
- `/compare` without `beatmap:` only knows maps the bot has shown in that channel since it started.
  It can't read the channel's message history, so after a restart pass `beatmap:` explicitly.
- Custom grade emojis must be **application emojis** (Developer Portal → your app → Emojis).
  Server emojis don't render outside their server.

Commands are always registered globally, because user-installed commands can't be per-server.
`DISCORD_GUILD_ID` is only used to remove the per-server copies older versions created, which would
otherwise show every command twice in that server. You can unset it after one run.

## pp calculator

`calc/` is a small .NET program that runs osu!'s own difficulty and performance code
(the `ppy.osu.Game.Rulesets.*` NuGet packages), so star rating and pp match the website exactly.
The bot starts it automatically (`PP_CALCULATOR`, default `dotnet calc/out/PpCalc.dll`) and talks
to it over stdin/stdout, one JSON line per request.

It gives: mod-adjusted star rating and max combo, pp for fails (rated on the part of the map played)
and unranked/loved maps, if-FC pp and accuracy, and SS pp. Without it the bot still works, using the
API's star rating and only the pp the API reports.

**When osu! ships a new SR/pp update**, bump `OsuVersion` in `calc/PpCalc.csproj` to the latest
[ppy.osu.Game.Rulesets.Osu](https://www.nuget.org/packages/ppy.osu.Game.Rulesets.Osu) version and rebuild.
The build is ~650 MB, mostly osu!'s native libraries.

## Music

For each track, yt-dlp downloads the audio and pipes it into FFmpeg; nothing is saved to disk.
(FFmpeg can't fetch YouTube's stream URLs itself any more: YouTube answers 403.) If a track ends
right away, the reason yt-dlp gave is in the log. To start quickly, playback reuses the lookup done when
the track was queued, and the next track is looked up while the current one plays. Queues live in memory, so they're
lost on restart. When YouTube stops working ("Sign in to confirm you're not a bot", missing formats),
it's almost always fixed by updating yt-dlp: `pip install -U yt-dlp`, or `docker compose build --no-cache`.

## User config

Links are saved in `users.json` (path set by `USERS_FILE`). You can also edit the file by hand:

```json
{
  "123456789012345678": { "user_id": 2, "username": "peppy" }
}
```

The key is the Discord user ID. The stored username updates automatically when the player renames.

## Notes

- Star rating and pp come from the pp calculator. For ranked passes, the embed shows the pp the API reports (they should agree). Without the calculator, star rating comes from `POST /beatmaps/{id}/attributes`, and failed/unranked plays show `—pp`.
- `.osu` files for the calculator are downloaded once and cached in `BEATMAP_CACHE_DIR`, and re-downloaded when a map is updated.
- Placement ("Personal Best #N", "Global Top #N") checks the player's top 100 and the map's top 50, for passes on maps with a leaderboard.
- Grades show as text by default. To use rank icons like Bathbot/owo, upload emojis and set `GRADE_EMOJIS=XH=<:rankXH:id>,X=<:rankX:id>,...`.
- `/compare` without `beatmap:` uses the newest map in the channel's last 50 messages, from anyone: this bot, owo, Bathbot or other osu! bots' embeds, or a link a player posted. It understands `osu.ppy.sh/b/…`, `/beatmaps/…`, `/beatmapsets/…#osu/…`, `old.ppy.sh` links and mapset-only links (`/s/…`, `/beatmapsets/…`), which use the set's hardest difficulty. It also reads Components V2 messages and forwarded messages. Where it can't read history (as a user app in a server it isn't in), Discord doesn't let it see other messages there, so it uses the last map it showed in that channel itself (saved in `channel_maps.json` next to `users.json`, so it survives restarts). For maps other bots or players posted there, use **Apps → Compare** on the message, or add the bot to the server. If it finds nothing, the log says how many messages it scanned and whether history was readable.
- The other direction works too: every score embed links its map in the embed title (`osu.ppy.sh/b/<id>`), the standard place osu! bots read it from, so other bots' compare commands should pick up maps from this bot.
