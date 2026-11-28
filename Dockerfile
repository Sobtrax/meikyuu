# --- pp calculator (calc/)
FROM mcr.microsoft.com/dotnet/sdk:10.0 AS calc
# Set by BuildKit; the classic builder leaves it empty, so fall back to the build machine's arch
ARG TARGETARCH
WORKDIR /src

COPY calc/PpCalc.csproj ./
RUN case "${TARGETARCH:-$(uname -m)}" in arm64|aarch64) echo arm64;; *) echo x64;; esac > /arch \
 && dotnet restore -a "$(cat /arch)"

COPY calc/Program.cs ./
RUN dotnet publish -c Release -a "$(cat /arch)" --self-contained false --no-restore -o /out

# --- .NET runtime, copied into the Python image below
FROM mcr.microsoft.com/dotnet/runtime:10.0 AS dotnet

# --- deno: yt-dlp needs a JavaScript runtime to solve YouTube's challenges
FROM denoland/deno:bin AS deno

# --- bot
FROM python:3.14-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends libstdc++6 ffmpeg \
 && rm -rf /var/lib/apt/lists/*

COPY --from=dotnet /usr/share/dotnet /usr/share/dotnet
RUN ln -s /usr/share/dotnet/dotnet /usr/local/bin/dotnet
COPY --from=deno /deno /usr/local/bin/deno

WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY --from=calc /out calc/out
COPY *.py ./

RUN useradd --create-home --uid 1000 bot && mkdir /data && chown bot:bot /data
USER bot

ENV PYTHONUNBUFFERED=1 \
    DOTNET_CLI_TELEMETRY_OPTOUT=1 \
    USERS_FILE=/data/users.json \
    BEATMAP_CACHE_DIR=/data/cache/beatmaps
VOLUME /data

CMD ["python", "bot.py"]
