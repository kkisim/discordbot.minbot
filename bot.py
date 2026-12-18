import os
import sys
import threading
import re
import unicodedata
import shutil
import shlex
import math
import struct
from pathlib import Path
import importlib.util
import asyncio
import json
import time
import random
import logging
from collections import deque


def wait_for_dependencies(timeout=120):
    """Allow a concurrent hosting package install to finish before importing."""
    required = {"aiohttp": "aiohttp", "discord": "discord.py", "yt_dlp": "yt-dlp",
                "nacl": "PyNaCl", "davey": "davey"}
    deadline = time.monotonic() + timeout
    previous = None
    while True:
        importlib.invalidate_caches()
        missing = [pkg for mod, pkg in required.items() if importlib.util.find_spec(mod) is None]
        if not missing:
            return
        if time.monotonic() >= deadline:
            raise SystemExit("requirements.txt 설치 경로와 Python 환경을 확인해 주세요. 누락: " + ", ".join(missing))
        if missing != previous:
            print("패키지 설치 대기 중: " + ", ".join(missing), flush=True)
            previous = missing
        time.sleep(3)


if __name__ == "__main__":
    wait_for_dependencies()

import aiohttp
import discord
from discord.ext import commands
from discord import app_commands
import yt_dlp

def load_local_settings(path: Path):
    """Use the host environment directly when there is no local .env file."""
    if not path.is_file():
        return
    try:
        from dotenv import dotenv_values
    except ModuleNotFoundError as exc:
        if exc.name != "dotenv":
            raise
        if not os.getenv("DISCORD_TOKEN"):
            raise SystemExit(".env 사용 시 python-dotenv 설치가 필요합니다.") from exc
        logging.warning("python-dotenv 미설치로 .env를 건너뛰고 서버 환경변수를 사용합니다.")
        return
    settings = dotenv_values(path, interpolate=False)
    for key in ("DISCORD_TOKEN", "APPLICATION_ID", "ALLOWED_ROLE", "BOT_VOLUME_DB",
                "MINBOT_VERIFY_YOUTUBE", "MAX_QUEUE", "MAX_PER_USER", "CMD_COOLDOWN",
                "BOT_STATE_FILE", "DELETE_COMMANDS", "QUIET_NOTICE"):
        if settings.get(key):
            os.environ.setdefault(key, settings[key])


load_local_settings(Path(__file__).with_name(".env"))
APPLICATION_ID = int(os.getenv("APPLICATION_ID", "1583421239026786367"))

intents = discord.Intents.default()
intents.message_content = True

bot = commands.Bot(command_prefix="!", intents=intents, application_id=APPLICATION_ID,
                   allowed_mentions=discord.AllowedMentions.none())
tree = bot.tree
synced = False  # 앱 커맨드 동기화 여부
panel_task = None

# 환경 설정
MAX_QUEUE = int(os.getenv("MAX_QUEUE", "30"))  # 전체 대기열 제한
MAX_PER_USER = int(os.getenv("MAX_PER_USER", "10"))  # 사용자별 대기열 제한
ALLOWED_ROLE = os.getenv("ALLOWED_ROLE")  # 지정 시 해당 역할을 가진 유저만 제어
VOLUME_DB = float(os.getenv("BOT_VOLUME_DB", "-9"))
STATE_FILE = os.getenv("BOT_STATE_FILE", "bot_state.json")
CMD_COOLDOWN = float(os.getenv("CMD_COOLDOWN", "2.0"))  # 초 단위, 0이면 해제
DELETE_COMMANDS = os.getenv("DELETE_COMMANDS", "true").lower() in ("1", "true", "yes", "on")
QUIET_NOTICE = os.getenv("QUIET_NOTICE", "false").lower() in ("1", "true", "yes", "on")

# yt-dlp 설정 (고음질 우선, 검색 허용)
ytdl_opts = {
    "format": "bestaudio[ext=webm][abr>=192]/bestaudio[abr>=160]/bestaudio/best",
    "quiet": True,
    "socket_timeout": 8,
    "retries": 1,
    "extractor_retries": 1,
    "noplaylist": True,
    "default_search": "ytsearch",
    "js_runtimes": {"deno": {}, "node": {}},
}
verify_youtube = os.getenv("MINBOT_VERIFY_YOUTUBE") == "1"
ytdl = yt_dlp.YoutubeDL(
    dict(ytdl_opts, check_formats=True, format="bestaudio/best", retries=0)
    if verify_youtube else ytdl_opts
)
search_ytdl = yt_dlp.YoutubeDL({**ytdl_opts, "extract_flat": "in_playlist"})


class YouTubeLoginRequired(ValueError):
    """YouTube declined an unauthenticated playback request."""


class AudioError(ValueError):
    """A safe audio failure message for the requester."""


class StreamOpenError(AudioError):
    """FFmpeg could not read the first audio packet."""


class NoSongMatch(AudioError):
    """SoundCloud returned no matching title."""


def playback_error(exc: Exception) -> str:
    logger.warning("Playback failed (%s)", type(exc).__name__)
    if isinstance(exc, AudioError):
        return str(exc)
    if isinstance(exc, YouTubeLoginRequired):
        return "YouTube 로그인 확인이 필요하고 SoundCloud에서도 재생 가능한 곡을 찾지 못했어요. 가수와 곡명을 함께 입력해 주세요."
    return "재생에 실패했습니다."


# 길드별 재생 대기열과 검색 캐시
queues: dict[int, deque] = {}
search_cache: dict[int, list[dict]] = {}
current_track: dict[int, dict | None] = {}
panels: dict[int, discord.Message] = {}
repeat_mode: dict[int, str] = {}  # off|one|all
shuffle_mode: dict[int, bool] = {}
panel_locks: dict[int, asyncio.Lock] = {}
panel_state: dict[int, dict] = {}
last_command_at: dict[int, float] = {}

# 로깅 설정
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("musicbot")


def get_queue(guild_id: int) -> deque:
    if guild_id not in queues:
        queues[guild_id] = deque()
    return queues[guild_id]


def clear_search(guild_id: int):
    search_cache.pop(guild_id, None)


def enforce_voice_ctx(ctx, require_bot: bool):
    """Prefix 명령에서 호출: 봇이 연결돼 있으면 같은 채널인지 확인."""
    user_vc = ctx.author.voice
    bot_vc = ctx.voice_client
    if bot_vc:
        if user_vc is None or user_vc.channel != bot_vc.channel:
            return bot_vc, "현재 봇이 있는 음성 채널에 같이 있어야 합니다."
    else:
        if require_bot:
            return None, "봇이 음성 채널에 연결되어 있지 않습니다."
        if user_vc is None:
            return None, "음성 채널에 먼저 들어가 주세요."
    return bot_vc, None


def enforce_voice_interaction(interaction: discord.Interaction, require_bot: bool):
    """Slash 명령에서 호출: 봇이 연결돼 있으면 같은 채널인지 확인."""
    user_vc = interaction.user.voice
    bot_vc = interaction.guild.voice_client
    if bot_vc:
        if user_vc is None or user_vc.channel != bot_vc.channel:
            return bot_vc, "현재 봇이 있는 음성 채널에 같이 있어야 합니다."
    else:
        if require_bot:
            return None, "봇이 음성 채널에 연결되어 있지 않습니다."
        if user_vc is None:
            return None, "음성 채널에 먼저 들어가 주세요."
    return bot_vc, None


def check_role_ctx(ctx):
    if ALLOWED_ROLE and ALLOWED_ROLE not in [r.name for r in ctx.author.roles]:
        return f"이 명령은 `{ALLOWED_ROLE}` 역할만 사용할 수 있어요."
    return None


def check_role_interaction(interaction: discord.Interaction):
    if ALLOWED_ROLE and ALLOWED_ROLE not in [r.name for r in interaction.user.roles]:
        return f"이 명령은 `{ALLOWED_ROLE}` 역할만 사용할 수 있어요."
    return None


def format_duration(seconds: int | None) -> str:
    if seconds is None:
        return "알 수 없음"
    m, s = divmod(int(seconds), 60)
    h, m = divmod(m, 60)
    if h:
        return f"{h:d}:{m:02d}:{s:02d}"
    return f"{m:d}:{s:02d}"


def check_queue_limits(guild_id: int, user_id: int) -> str | None:
    queue = get_queue(guild_id)
    if len(queue) >= MAX_QUEUE:
        return f"대기열이 가득 찼어요. (최대 {MAX_QUEUE}곡)"
    user_count = sum(1 for item in queue if item.get("requester_id") == user_id)
    if user_count >= MAX_PER_USER:
        return f"한 사람이 추가할 수 있는 최대 곡 수는 {MAX_PER_USER}곡이에요."
    return None


def check_cooldown(user_id: int) -> str | None:
    if CMD_COOLDOWN <= 0:
        return None
    now = time.time()
    last = last_command_at.get(user_id, 0)
    if now - last < CMD_COOLDOWN:
        remaining = CMD_COOLDOWN - (now - last)
        return f"잠시 후 다시 시도해 주세요. ({remaining:.1f}초)"
    last_command_at[user_id] = now
    return None


async def maybe_delete_command(message: discord.Message):
    if not DELETE_COMMANDS:
        return
    try:
        await message.delete()
    except Exception:
        pass


def save_state():
    data = {
        "queues": {},
        "repeat_mode": repeat_mode,
        "shuffle_mode": shuffle_mode,
    }
    for gid, q in queues.items():
        serial = []
        for item in q:
            serial.append(
                {
                    "title": item.get("title"),
                    "url": item.get("url"),
                    "web_url": item.get("web_url"),
                    "duration": item.get("duration"),
                    "thumbnail": item.get("thumbnail"),
                    "requester": item.get("requester"),
                    "requester_id": item.get("requester_id"),
                    "channel_id": item.get("channel_id"),
                }
            )
        data["queues"][gid] = serial
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception as exc:
        logger.warning("Failed to save state: %s", exc)


def load_state():
    if not os.path.exists(STATE_FILE):
        return
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception as exc:
        logger.warning("Failed to load state: %s", exc)
        return
    repeat_mode.update(data.get("repeat_mode", {}))
    shuffle_mode.update(data.get("shuffle_mode", {}))
    for gid_str, items in (data.get("queues") or {}).items():
        try:
            gid = int(gid_str)
        except Exception:
            continue
        dq = deque()
        for item in items:
            dq.append(item)
        queues[gid] = dq


# 초기 상태 로드
load_state()


@bot.event
async def on_ready():
    """Register global commands and start a single panel watcher."""
    global synced, panel_task
    if not synced:
        try:
            registered = await tree.sync()
            synced = any(command.name == "soundtest" for command in registered)
            logger.info("Slash sync: %d commands, soundtest=%s", len(registered), synced)
        except Exception as exc:
            logger.error("Slash sync failed: %s status=%s code=%s",
                         type(exc).__name__, getattr(exc, "status", None),
                         getattr(exc, "code", None))
    if panel_task is None or panel_task.done():
        panel_task = asyncio.create_task(panel_watcher())
    print(f"Logged in as {bot.user} (ID: {bot.user.id})")


@bot.before_invoke
async def delete_prefix_command_message(ctx):
    """모든 프리픽스 명령 호출 메시지를 설정에 따라 삭제."""
    if ctx.interaction is None:
        bot.loop.create_task(maybe_delete_command(ctx.message))


@bot.command(name="helpme")
async def help_cmd(ctx):
    text = (
        "▶ 음악\n"
        f"- !p / !play <링크|검색어> (슬래시 /play도 가능). 대기열 {MAX_QUEUE}곡, 1인 {MAX_PER_USER}곡.\n"
        "- !search / !choose / !queue / !clear / !move / !remove\n"
        "- !panel / !skip / !stop / !pause / !resume\n"
        "- !join / !leave · !소리테스트 · SoundCloud 검색은 !p sc: 곡명"
    )
    await ctx.send(text)


def youtube_query(value: str) -> str:
    """Only send canonical video links or explicit searches to yt-dlp."""
    value = value.strip()
    match = re.fullmatch(
        r"https?://(?:(?:(?:www|m|music)\.)?youtube\.com/"
        r"(?:watch\?v=|shorts/|live/|embed/)|youtu\.be/)"
        r"([A-Za-z0-9_-]{11})(?:[?&#].*)?", value, re.ASCII | re.I,
    )
    if match:
        return "https://www.youtube.com/watch?v=" + match[1]
    if not value or "://" in value or value.startswith("//"):
        raise ValueError("Expected YouTube URL or search text")
    return "ytsearch1:" + value


def music_words(title: str) -> list[str]:
    """Normalize punctuation and remove common video labels."""
    title = unicodedata.normalize("NFKC", title).casefold()
    title = re.sub(r"\b(?:official|music video|video|audio|lyrics?|mv|m/v|hd|4k|가사)\b", " ", title)
    return re.findall(r"[^\W_]+", title)


def matches_song(query: str, item: dict) -> bool:
    """Require all search terms and avoid unsolicited alternate versions."""
    words = music_words(query)
    title = music_words(item.get("title") or "")
    versions = {"cover", "remix", "edit", "bootleg", "live", "instrumental", "karaoke", "slowed",
                "sped", "nightcore", "accelerating", "hour", "hours", "커버", "리믹스", "라이브", "반주"}
    if not words or not title or (set(title) & versions) - set(words):
        return False
    available = title + music_words(item.get("uploader") or "")
    compact = "".join(words)
    return (set(words) <= set(available) and bool(set(words) & set(title))) or (
        compact == "".join(title) or compact == "".join(available)
        or compact == "".join(available[len(title):] + title)
    )


async def video_title(url: str) -> str:
    """Read public metadata for a canonical YouTube link."""
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=5)) as session:
        async with session.get(
            "https://www.youtube.com/oembed", params={"url": url, "format": "json"},
            allow_redirects=False,
        ) as response:
            response.raise_for_status()
            return (await response.json())["title"]


def soundcloud_track(query: str) -> dict:
    """Resolve only public SoundCloud search results by numeric track ID."""
    words = music_words(query)
    if not words:
        raise NoSongMatch("SoundCloud에서 검색할 곡명을 입력해 주세요.")
    options = dict(ytdl_opts, socket_timeout=7, retries=1, extractor_retries=1,
                   format="bestaudio[protocol=https]/bestaudio/best")
    with yt_dlp.YoutubeDL(dict(options, extract_flat="in_playlist")) as search:
        results = search.extract_info("scsearch10:" + " ".join(words)[:160], download=False)
    candidates = [item for item in results.get("entries", []) if item and matches_song(query, item)]
    logger.info("Audio: SoundCloud results=%d matches=%d", len(results["entries"]), len(candidates))
    if not candidates:
        raise NoSongMatch("SoundCloud에서 일치하는 곡을 찾지 못했어요. 가수와 원제목으로 검색해 주세요.")
    candidates.sort(key=lambda item: len(music_words(item["title"])))
    with yt_dlp.YoutubeDL(options) as player:
        for item in candidates[:3]:
            track_id = str(item.get("id"))
            if not re.fullmatch(r"[0-9]+", track_id):
                continue
            try:
                info = player.extract_info(
                    f"https://api.soundcloud.com/tracks/{track_id}", download=False
                )
            except yt_dlp.utils.DownloadError:
                continue
            if not info or not matches_song(query, info):
                continue
            if not re.match(
                r"https://[a-zA-Z0-9.-]+\.(?:sndcdn\.com|media-streaming\.soundcloud\.cloud)/",
                info.get("url") or "",
            ):
                continue
            if "preview" in (info.get("format_id") or "").lower():
                continue
            return {
                "title": "[SoundCloud] " + info["title"][:180],
                "url": info["url"],
                "web_url": info.get("webpage_url"),
                "duration": info.get("duration"),
                "thumbnail": info.get("thumbnail"),
            }
    raise AudioError("SoundCloud에서 곡은 찾았지만 재생 가능한 전체 음원을 열 수 없어요.")


async def resolve_soundcloud(query: str):
    """Resolve a public track without running YouTube's JavaScript runtime."""
    try:
        result = await asyncio.wait_for(asyncio.to_thread(soundcloud_track, query), 35)
    except AudioError:
        raise
    except asyncio.TimeoutError as exc:
        raise AudioError("SoundCloud 검색 시간이 초과됐어요.") from exc
    except Exception as exc:
        logger.warning("Audio: SoundCloud lookup failed (%s)", type(exc).__name__)
        raise AudioError("SoundCloud에 음원 정보를 요청하는 중 오류가 발생했어요.") from exc
    logger.info("Audio: SoundCloud stream resolved")
    return result


async def extract_stream(url: str, *, title: str | None = None):
    if url.strip().lower().startswith("sc:"):
        return await resolve_soundcloud(url.strip()[3:].strip())
    url = youtube_query(url)
    logger.info("Audio: resolving YouTube")
    loop = asyncio.get_event_loop()
    try:
        info = await asyncio.wait_for(
            loop.run_in_executor(None, lambda: ytdl.extract_info(url, download=False)),
            75 if verify_youtube else 25,
        )
    except Exception as exc:
        login = "sign in to confirm" in str(exc).lower()
        blocked = any(msg in str(exc).lower() for msg in (
            "http error 403", "requested format is not available", "no video formats found"
        ))
        if login or blocked or isinstance(exc, asyncio.TimeoutError):
            logger.info("Audio: YouTube unavailable, trying SoundCloud")
            try:
                query = url.removeprefix("ytsearch1:") if url.startswith("ytsearch1:") else title
                if not query:
                    query = await video_title(url)
                try:
                    return await resolve_soundcloud(query)
                except NoSongMatch:
                    if not url.startswith("ytsearch1:"):
                        raise
                    # A localized query may differ from the original title.
                    try:
                        matches = await asyncio.wait_for(search_tracks(query, limit=1), 8)
                    except (ValueError, asyncio.TimeoutError):
                        matches = []
                    if not matches or music_words(matches[0]["title"]) == music_words(query):
                        raise
                    logger.info("Audio: retrying SoundCloud with YouTube title")
                    return await resolve_soundcloud(matches[0]["title"])
            except AudioError:
                raise
            except Exception as fallback_error:
                logger.warning("SoundCloud fallback failed (%s)", type(fallback_error).__name__)
                if isinstance(exc, asyncio.TimeoutError):
                    raise AudioError("YouTube 응답이 늦고 SoundCloud 대체 재생도 실패했어요.") from fallback_error
                if login:
                    raise YouTubeLoginRequired() from fallback_error
                raise AudioError("YouTube 음원 접근과 SoundCloud 대체 검색이 모두 실패했어요.") from fallback_error
        raise ValueError(f"영상 정보를 불러오지 못했습니다.") from exc

    try:
        if "entries" in info:
            entries = [e for e in (info.get("entries") or []) if e]
            if not entries:
                raise ValueError("재생할 항목을 찾지 못했습니다.")
            info = entries[0]
        stream_url = info.get("url")
        if not stream_url:
            raise ValueError("스트림 URL이 없습니다.")
        return {
            "title": info.get("title", "제목 없음"),
            "url": stream_url,
            "user_agent": (info.get("http_headers") or {}).get("User-Agent"),
            "fallback_query": url.removeprefix("ytsearch1:") if url.startswith("ytsearch1:") else title or info.get("title"),
            "web_url": info.get("webpage_url"),
            "duration": info.get("duration"),
            "thumbnail": info.get("thumbnail"),
        }
    except IndexError as exc:
        raise ValueError("재생할 항목을 찾지 못했습니다.") from exc
    except Exception as exc:
        raise ValueError(f"스트림 추출 중 오류.") from exc


async def search_tracks(query: str, limit: int = 7):
    loop = asyncio.get_event_loop()
    try:
        info = await loop.run_in_executor(None, lambda: search_ytdl.extract_info(f"ytsearch{limit}:{query}", download=False))
    except Exception as exc:
        raise ValueError(f"검색 실패.") from exc

    entries = [e for e in (info.get("entries") or []) if e]
    results = []
    for e in entries:
        title = e.get("title") or "제목 없음"
        video_id = e.get("id") or ""
        if re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
            url = f"https://www.youtube.com/watch?v={video_id}"
            results.append(
                {
                    "title": title,
                    "url": url,
                    "duration": e.get("duration"),
                    "thumbnail": e.get("thumbnail"),
                }
            )
    if not results:
        raise ValueError("검색 결과가 없습니다.")
    return results


def build_panel_embed(guild: discord.Guild) -> discord.Embed:
    voice = guild.voice_client
    track = current_track.get(guild.id)
    qlen = len(get_queue(guild.id))
    rep = repeat_mode.get(guild.id, "off")
    shuf = shuffle_mode.get(guild.id, False)

    if voice and voice.is_paused():
        status = "일시정지"
    elif voice and voice.is_playing():
        status = "재생 중"
    elif voice:
        status = "연결됨"
    else:
        status = "대기 중"

    queue = get_queue(guild.id)
    embed = discord.Embed(
        title=f"♫  {status}",
        color=0xE5A336 if status == "일시정지" else 0x5865F2,
    )
    if track:
        title = discord.utils.escape_markdown(track.get("title") or "제목 없음")
        url = track.get("web_url")
        link = f"[{title}]({url})" if url else title
        requester = discord.utils.escape_markdown(track.get("requester") or "알 수 없음")
        embed.description = f"**{link}**\n{format_duration(track.get('duration'))}  ·  요청자 {requester}"
        if track.get("thumbnail"):
            embed.set_thumbnail(url=track["thumbnail"])
    else:
        embed.description = "재생 중인 곡이 없습니다."
    if queue or (track and rep == "one"):
        if rep == "one" and track:
            upcoming = "현재 곡 다시 재생"
        elif shuf and qlen > 1:
            upcoming = "무작위로 선택"
        else:
            upcoming = discord.utils.escape_markdown(queue[0].get("title") or "제목 없음")[:200]
        embed.add_field(name=f"다음 곡  ·  대기 {qlen}곡", value=upcoming, inline=False)
    mode = {"off": "반복 끔", "one": "한 곡 반복", "all": "전체 반복"}.get(rep, "반복 끔")
    details = [mode, "셔플 켬" if shuf else "셔플 끔"]
    if voice and voice.channel:
        details.insert(0, voice.channel.name)
    embed.set_footer(text="  ·  ".join(details))
    return embed


class PlayerView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    async def _check_voice(self, interaction: discord.Interaction, require_bot=True):
        voice, err = enforce_voice_interaction(interaction, require_bot=require_bot)
        if err:
            await interaction.response.send_message(err, ephemeral=True)
            return None
        return voice

    @discord.ui.button(label="⏯ 재생/일시정지", style=discord.ButtonStyle.primary)
    async def toggle(self, interaction: discord.Interaction, button: discord.ui.Button):
        voice = await self._check_voice(interaction, require_bot=True)
        if not voice:
            return
        if voice.is_paused():
            voice.resume()
            msg = "다시 재생합니다."
        elif voice.is_playing():
            voice.pause()
            msg = "일시정지했습니다."
        else:
            msg = "재생 중이 아닙니다."
        await update_panel(interaction.guild)
        await interaction.response.send_message(msg, ephemeral=True)

    @discord.ui.button(label="⏭ 스킵", style=discord.ButtonStyle.secondary)
    async def skip(self, interaction: discord.Interaction, button: discord.ui.Button):
        voice = await self._check_voice(interaction, require_bot=True)
        if not voice:
            return
        if not voice.is_playing():
            return await interaction.response.send_message("스킵할 재생이 없어요.", ephemeral=True)
        voice.stop()
        await update_panel(interaction.guild)
        await interaction.response.send_message("다음 곡으로 넘어갑니다.", ephemeral=True)

    @discord.ui.button(label="⏹ 정지", style=discord.ButtonStyle.danger)
    async def stop(self, interaction: discord.Interaction, button: discord.ui.Button):
        voice = await self._check_voice(interaction, require_bot=True)
        if not voice:
            return
        get_queue(interaction.guild.id).clear()
        clear_search(interaction.guild.id)
        current_track[interaction.guild.id] = None
        voice.stop()
        await update_panel(interaction.guild)
        await interaction.response.send_message("정지했습니다.", ephemeral=True)

    @discord.ui.button(label="🔄 새로고침", style=discord.ButtonStyle.secondary)
    async def refresh(self, interaction: discord.Interaction, button: discord.ui.Button):
        await update_panel(interaction.guild)
        await interaction.response.send_message("패널을 새로고침했습니다.", ephemeral=True)

    @discord.ui.button(label="📜 대기열", style=discord.ButtonStyle.success)
    async def show_queue(self, interaction: discord.Interaction, button: discord.ui.Button):
        voice = await self._check_voice(interaction, require_bot=True)
        if not voice:
            return
        queue = get_queue(interaction.guild.id)
        if not queue:
            return await interaction.response.send_message("대기열이 비어 있어요.", ephemeral=True)
        lines = [f"{idx+1}. {item['title']}" for idx, item in enumerate(queue)]
        await interaction.response.send_message("대기열:\n" + "\n".join(lines), ephemeral=True)

    @discord.ui.button(label="🔁 반복", style=discord.ButtonStyle.secondary)
    async def toggle_repeat(self, interaction: discord.Interaction, button: discord.ui.Button):
        role_err = check_role_interaction(interaction)
        if role_err:
            return await interaction.response.send_message(role_err, ephemeral=True)
        guild_id = interaction.guild.id
        current = repeat_mode.get(guild_id, "off")
        next_mode = {"off": "one", "one": "all", "all": "off"}[current]
        repeat_mode[guild_id] = next_mode
        await update_panel(interaction.guild)
        save_state()
        await interaction.response.send_message(f"반복 모드: {next_mode}", ephemeral=True)

    @discord.ui.button(label="🔀 셔플", style=discord.ButtonStyle.secondary)
    async def toggle_shuffle(self, interaction: discord.Interaction, button: discord.ui.Button):
        role_err = check_role_interaction(interaction)
        if role_err:
            return await interaction.response.send_message(role_err, ephemeral=True)
        guild_id = interaction.guild.id
        shuffle_mode[guild_id] = not shuffle_mode.get(guild_id, False)
        await update_panel(interaction.guild)
        save_state()
        await interaction.response.send_message(f"셔플: {'On' if shuffle_mode[guild_id] else 'Off'}", ephemeral=True)


class SearchView(discord.ui.View):
    def __init__(self, guild_id: int, requester_id: int, is_ephemeral: bool):
        super().__init__(timeout=60)
        self.guild_id = guild_id
        self.requester_id = requester_id
        self.is_ephemeral = is_ephemeral
        results = search_cache.get(guild_id) or []
        for idx, item in enumerate(results[:5]):
            button = discord.ui.Button(label=f"{idx+1}", style=discord.ButtonStyle.primary, custom_id=f"pick_{idx}")
            button.callback = self._make_callback(idx)
            self.add_item(button)

    def _make_callback(self, index: int):
        async def callback(interaction: discord.Interaction):
            if interaction.user.id != self.requester_id:
                return await interaction.response.send_message("검색을 시작한 사람만 선택할 수 있습니다.", ephemeral=True)
            cd_err = check_cooldown(interaction.user.id)
            if cd_err:
                return await interaction.response.send_message(cd_err, ephemeral=True)
            role_err = check_role_interaction(interaction)
            if role_err:
                return await interaction.response.send_message(role_err, ephemeral=True)
            voice, err = enforce_voice_interaction(interaction, require_bot=False)
            if err:
                return await interaction.response.send_message(err, ephemeral=True)
            if voice is None:
                voice = await interaction.user.voice.channel.connect()

            results = search_cache.get(self.guild_id) or []
            if index >= len(results):
                return await interaction.response.send_message("검색 결과가 만료되었습니다. 다시 검색해 주세요.", ephemeral=True)

            limit_err = check_queue_limits(self.guild_id, interaction.user.id)
            if limit_err:
                return await interaction.response.send_message(limit_err, ephemeral=True)

            await interaction.response.defer(ephemeral=True, thinking=True)
            try:
                base = await extract_stream(results[index]["url"], title=results[index]["title"])
            except ValueError as exc:
                return await interaction.followup.send(playback_error(exc), ephemeral=True)
            track = {
                "title": base.get("title"),
                "url": base.get("url"),
                "web_url": base.get("web_url"),
                "user_agent": base.get("user_agent"),
                "duration": base.get("duration"),
                "thumbnail": base.get("thumbnail"),
                "channel": interaction.channel,
                "channel_id": interaction.channel.id,
                "requester": interaction.user.display_name,
                "requester_id": interaction.user.id,
            }
            queue = get_queue(self.guild_id)
            queue.append(track)

            if voice.is_playing() or voice.is_paused():
                await interaction.followup.send(f"대기열에 추가: {track['title']}", ephemeral=True)
            else:
                await start_playback(interaction.guild, voice)
                await interaction.delete_original_response()
            await update_panel(interaction.guild, channel=interaction.channel)
            save_state()
        return callback


async def update_panel(guild: discord.Guild, channel=None, *, move=False):
    """Keep one message per guild. Only /panel explicitly moves it."""
    gid = guild.id
    async with panel_locks.setdefault(gid, asyncio.Lock()):
        msg = panels.get(gid)
        track = current_track.get(gid)
        active = bool(track or get_queue(gid))
        if msg and (move or not active):
            try:
                await msg.delete()
            except discord.NotFound:
                pass
            except discord.HTTPException as exc:
                logger.warning("Panel delete failed: %s", exc.status)
                return msg
            panels.pop(gid, None)
            panel_state.pop(gid, None)
            msg = None
        if not active:
            return None

        embed = build_panel_embed(guild)
        state = embed.to_dict()
        if msg:
            if panel_state.get(gid) == state:
                return msg
            try:
                edited = await msg.edit(embed=embed)
            except discord.NotFound:
                channel = channel or msg.channel
                panels.pop(gid, None)
                panel_state.pop(gid, None)
            except discord.HTTPException as exc:
                logger.warning("Panel edit failed: %s", exc.status)
                return msg
            else:
                panels[gid] = edited
                panel_state[gid] = state
                return edited
        channel = channel or (track or {}).get("channel")
        if channel:
            try:
                panels[gid] = await channel.send(embed=embed, view=PlayerView())
                panel_state[gid] = state
                return panels[gid]
            except discord.HTTPException as exc:
                logger.warning("Panel send failed: %s", exc.status)
        return None


@bot.event
async def on_raw_message_delete(payload):
    """Forget a manually deleted panel so a later update can recreate it."""
    msg = panels.get(payload.guild_id)
    if msg and msg.id == payload.message_id:
        panels.pop(payload.guild_id, None)
        panel_state.pop(payload.guild_id, None)


class TestTone(discord.AudioSource):
    """Generate 100 stereo frames at 500 Hz without FFmpeg or network input."""

    def __init__(self):
        self.remaining = 100
        self.frame = b"".join(
            struct.pack("<hh", sample, sample)
            for i in range(960)
            for sample in [int(4100 * math.sin(math.tau * i / 96))]
        )

    def read(self):
        if self.remaining <= 0:
            return b""
        self.remaining -= 1
        return self.frame


class BufferedPCM(discord.FFmpegPCMAudio):
    """Leave Opus encoding to discord.py and measure the decoded signal."""

    first = None
    frames = 0
    peak = 0

    def read(self):
        if self.first is not None:
            packet, self.first = self.first, None
            return packet
        data = super().read()
        if data:
            self.frames += 1
            if self.frames <= 500:
                samples = memoryview(data).cast("h")
                self.peak = max(self.peak, max(samples), -min(samples))
                if self.frames in (50, 250, 500):
                    logger.info("Audio: PCM frames=%d peak=%d/32768", self.frames, self.peak)
        return data


def pcm_available():
    try:
        discord.opus.Encoder.get_opus_version()
        return True
    except discord.opus.OpusNotLoaded:
        return False


class BufferedOpus(discord.FFmpegOpusAudio):
    """Keep the first packet for Discord after checking the decoder."""

    first = None

    def read(self):
        if self.first is not None:
            packet, self.first = self.first, None
            return packet
        packet = super().read()
        while packet.startswith((b"OpusHead", b"OpusTags")):
            packet = super().read()
        return packet


async def play_audio(voice, stream_url=None, after=None, *, user_agent=None):
    """Check speaking permissions and FFmpeg output before reporting playback."""
    member = voice.guild.me
    state = member.voice
    if not voice.channel.permissions_for(member).speak or (state and (state.mute or state.suppress)):
        raise AudioError("봇의 말하기 권한, 서버 음소거, 스테이지 발언 권한을 확인해 주세요.")
    tone = stream_url is None
    pcm = pcm_available()
    initial_sequence = voice.sequence

    def finished(error):
        count = (voice.sequence - initial_sequence) % 65536
        logger.info("Audio: finished packet attempts=%s error=%s", count,
                    type(error).__name__ if error else "none")
        if after:
            after(error)

    if tone and pcm:
        logger.info("Audio: Python test tone (no FFmpeg)")
        voice.play(TestTone(), after=finished)
        return
    executable = shutil.which("ffmpeg")
    if not executable:
        try:
            from imageio_ffmpeg import get_ffmpeg_exe
            executable = get_ffmpeg_exe()
        except (ImportError, RuntimeError) as exc:
            raise AudioError("FFmpeg가 없어요. 최신 requirements.txt를 설치해 주세요.") from exc
    logger.info("Audio: opening FFmpeg (%s, %s, gain=%s dB)", "test" if tone else "music",
                "PCM" if pcm else "Opus", 0 if tone else VOLUME_DB)
    source = None
    try:
        decoder = BufferedPCM if pcm else BufferedOpus
        headers = ""
        if user_agent and re.fullmatch(r"[ -~]{1,512}", user_agent):
            headers = "-user_agent " + shlex.quote(user_agent) + " "
        source = decoder(
            "sine=frequency=523:duration=2" if tone else stream_url,
            executable=executable,
            before_options="-nostdin -f lavfi" if tone else (
                headers + "-nostdin -rw_timeout 10000000 -protocol_whitelist https,tls,tcp,crypto "
                "-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5"
            ),
            options="-vn -loglevel quiet" + ("" if tone else f" -filter:a volume={VOLUME_DB}dB"),
        )
        try:
            source.first = await asyncio.wait_for(asyncio.to_thread(source.read), 18)
            if not source.first:
                raise EOFError
        except Exception as exc:
            raise StreamOpenError("음원을 열 수 없어요. /soundtest로 음성 출력을 확인해 주세요.") from exc
        voice.play(source, after=finished)
        logger.info("Audio: first frame ready, Discord playback started")
    except BaseException as exc:
        if source is not None:
            source.cleanup()
        if isinstance(exc, AudioError) or not isinstance(exc, Exception):
            raise
        logger.warning("Audio: start failed (%s)", type(exc).__name__)
        raise AudioError("오디오 시작 실패. 음성 연결과 FFmpeg 설치를 확인해 주세요.") from exc


@bot.hybrid_command(name="soundtest", aliases=["소리테스트"],
                    description="외부 음원 없이 2초 동안 테스트 소리를 재생합니다.")
@commands.guild_only()
async def soundtest(ctx: commands.Context):
    """Test the voice path without contacting a music provider."""
    voice, err = enforce_voice_ctx(ctx, require_bot=False)
    err = err or check_role_ctx(ctx) or check_cooldown(ctx.author.id)
    if err:
        return await ctx.send(err, ephemeral=True)
    if voice and (voice.is_playing() or voice.is_paused()):
        return await ctx.send("먼저 /stop으로 재생을 멈춰 주세요.", ephemeral=True)
    if ctx.interaction:
        await ctx.defer(ephemeral=True)
    try:
        voice = voice or await ctx.author.voice.channel.connect()
        await play_audio(voice)
        await ctx.send("2초 테스트음을 시작했어요. 안 들리면 봇의 사용자 볼륨과 음소거를 확인해 주세요.", ephemeral=True)
    except Exception as exc:
        await ctx.send(playback_error(exc), ephemeral=True)


async def play_track(voice, track, after):
    """Retry once on SoundCloud if a YouTube URL fails at decoder startup."""
    try:
        await play_audio(voice, track["url"], after, user_agent=track.get("user_agent"))
    except StreamOpenError:
        if not re.match(r"https://[a-zA-Z0-9.-]+\.googlevideo\.com/", track["url"]):
            raise
        logger.info("Audio: YouTube stream failed to open, trying SoundCloud")
        alternate = await resolve_soundcloud(track.get("fallback_query") or track["title"])
        await play_audio(voice, alternate["url"], after)
        track.update(alternate)
        track.pop("user_agent", None)


async def start_playback(guild: discord.Guild, voice: discord.VoiceClient):
    queue = get_queue(guild.id)
    if not queue:
        return

    # 셔플 모드일 때 무작위로 꺼내기
    if shuffle_mode.get(guild.id) and len(queue) > 1:
        idx = random.randrange(len(queue))
        track = queue[idx]
        del queue[idx]
    else:
        track = queue.popleft()

    channel = track.get("channel")
    channel_id = track.get("channel_id")
    if channel is None and channel_id:
        channel = bot.get_channel(channel_id)
    if channel is None:
        channel = voice.channel or guild.system_channel
    def after_playback(error):
        bot.loop.call_soon_threadsafe(asyncio.create_task, handle_after(guild, error))

    await play_track(voice, track, after_playback)
    current_track[guild.id] = track
    # repeat_all이면 재생된 곡을 큐 끝으로 보냄
    if repeat_mode.get(guild.id) == "all":
        get_queue(guild.id).append(track)
    await update_panel(guild, channel=channel)
    save_state()


async def handle_after(guild: discord.Guild, error: Exception | None):
    voice = guild.voice_client
    # 청취자가 없으면 자동 종료
    if voice and voice.channel:
        humans = [m for m in voice.channel.members if not m.bot]
        if not humans:
            get_queue(guild.id).clear()
            clear_search(guild.id)
            current_track[guild.id] = None
            await voice.disconnect()
            await update_panel(guild)
            save_state()
            return

    if error and voice:
        try:
            # 마지막에 재생한 채널 정보를 알 수 없으므로 길드 기본 시스템 채널이 있으면 거기로 보냄
            channel = guild.system_channel
            if channel:
                await channel.send(f"재생 중 오류.")
        except Exception:
            pass
    if voice and not voice.is_playing() and not voice.is_paused():
        # repeat_one이면 현재 트랙 다시 재생
        if repeat_mode.get(guild.id) == "one" and current_track.get(guild.id):
            track = current_track[guild.id].copy()
            get_queue(guild.id).appendleft(track)
        await start_playback(guild, voice)

    # 다음 곡/반복 처리 후 상태 갱신
    if voice is None or (not voice.is_playing() and not get_queue(guild.id)):
        current_track[guild.id] = None
        await update_panel(guild)


@bot.command()
async def join(ctx):
    bot.loop.create_task(maybe_delete_command(ctx.message))
    if ctx.author.voice is None:
        return await ctx.send("먼저 음성 채널에 들어가 주세요.")
    await ctx.author.voice.channel.connect()
    await ctx.send(f"{ctx.author.voice.channel.name} 채널에 연결했어요.")


@bot.command()
async def leave(ctx):
    bot.loop.create_task(maybe_delete_command(ctx.message))
    role_err = check_role_ctx(ctx)
    if role_err:
        return await ctx.send(role_err)
    voice, err = enforce_voice_ctx(ctx, require_bot=True)
    if err:
        return await ctx.send(err)
    await voice.disconnect()
    get_queue(ctx.guild.id).clear()
    clear_search(ctx.guild.id)
    current_track[ctx.guild.id] = None
    await update_panel(ctx.guild)
    save_state()
    await ctx.send("음성 채널 연결을 끊었습니다.")


@bot.command(aliases=["p"])
async def play(ctx, *, url: str):
    try:
        bot.loop.create_task(maybe_delete_command(ctx.message))
        cd_err = check_cooldown(ctx.author.id)
        if cd_err:
            return await ctx.send(cd_err)
        role_err = check_role_ctx(ctx)
        if role_err:
            return await ctx.send(role_err)
        voice, err = enforce_voice_ctx(ctx, require_bot=False)
        if err:
            return await ctx.send(err)
        if voice is None:
            voice = await ctx.author.voice.channel.connect()

        limit_err = check_queue_limits(ctx.guild.id, ctx.author.id)
        if limit_err:
            return await ctx.send(limit_err)

        info = await extract_stream(url)
        queue = get_queue(ctx.guild.id)
        info.update(
            {
                "channel": ctx.channel,
                "channel_id": ctx.channel.id,
                "requester": ctx.author.display_name,
                "requester_id": ctx.author.id,
            }
        )
        queue.append(info)

        if voice.is_playing() or voice.is_paused():
            if not QUIET_NOTICE:
                await ctx.send(f"대기열에 추가: {info['title']}", delete_after=6)
        else:
            await start_playback(ctx.guild, voice)
        await update_panel(ctx.guild, channel=ctx.channel)
        clear_search(ctx.guild.id)
        save_state()
    except Exception as exc:
        return await ctx.send(playback_error(exc))


@bot.command()
async def stop(ctx):
    bot.loop.create_task(maybe_delete_command(ctx.message))
    role_err = check_role_ctx(ctx)
    if role_err:
        return await ctx.send(role_err)
    voice, err = enforce_voice_ctx(ctx, require_bot=True)
    if err:
        return await ctx.send(err)
    get_queue(ctx.guild.id).clear()
    clear_search(ctx.guild.id)
    current_track[ctx.guild.id] = None
    voice.stop()
    await update_panel(ctx.guild)
    save_state()
    await ctx.send("재생을 중지했어요.", delete_after=5)


@bot.command()
async def pause(ctx):
    bot.loop.create_task(maybe_delete_command(ctx.message))
    role_err = check_role_ctx(ctx)
    if role_err:
        return await ctx.send(role_err)
    voice, err = enforce_voice_ctx(ctx, require_bot=True)
    if err:
        return await ctx.send(err)
    if not voice.is_playing():
        return await ctx.send("재생 중이 아니에요.")
    if voice.is_paused():
        return await ctx.send("이미 일시정지 상태입니다.")
    voice.pause()
    await update_panel(ctx.guild)
    await ctx.send("일시정지했어요.", delete_after=5)


@bot.command()
async def resume(ctx):
    bot.loop.create_task(maybe_delete_command(ctx.message))
    role_err = check_role_ctx(ctx)
    if role_err:
        return await ctx.send(role_err)
    voice, err = enforce_voice_ctx(ctx, require_bot=True)
    if err:
        return await ctx.send(err)
    if not voice.is_paused():
        return await ctx.send("일시정지 상태가 아니에요.")
    voice.resume()
    await update_panel(ctx.guild)
    await ctx.send("다시 재생을 시작했어요.", delete_after=5)


@bot.command()
async def skip(ctx):
    bot.loop.create_task(maybe_delete_command(ctx.message))
    role_err = check_role_ctx(ctx)
    if role_err:
        return await ctx.send(role_err)
    voice, err = enforce_voice_ctx(ctx, require_bot=True)
    if err:
        return await ctx.send(err)
    if not voice.is_playing():
        return await ctx.send("스킵할 재생이 없어요.")
    voice.stop()
    await update_panel(ctx.guild)
    await ctx.send("다음 곡으로 넘어갔어요(대기열이 없으면 정지).", delete_after=5)


@bot.command(name="queue")
async def queue_list(ctx):
    bot.loop.create_task(maybe_delete_command(ctx.message))
    role_err = check_role_ctx(ctx)
    if role_err:
        return await ctx.send(role_err)
    voice, err = enforce_voice_ctx(ctx, require_bot=True)
    if err:
        return await ctx.send(err)
    queue = get_queue(ctx.guild.id)
    if not queue:
        return await ctx.send("대기열이 비어 있어요.")
    lines = [f"{idx+1}. {item['title']}" for idx, item in enumerate(queue)]
    await ctx.send("대기열:\n" + "\n".join(lines))


@bot.command(name="clear")
async def queue_clear(ctx):
    bot.loop.create_task(maybe_delete_command(ctx.message))
    role_err = check_role_ctx(ctx)
    if role_err:
        return await ctx.send(role_err)
    voice, err = enforce_voice_ctx(ctx, require_bot=True)
    if err:
        return await ctx.send(err)
    queue = get_queue(ctx.guild.id)
    queue.clear()
    await update_panel(ctx.guild)
    save_state()
    await ctx.send("대기열을 비웠습니다.", delete_after=5)


@bot.command(name="panel")
async def panel_cmd(ctx):
    bot.loop.create_task(maybe_delete_command(ctx.message))
    role_err = check_role_ctx(ctx)
    if role_err:
        return await ctx.send(role_err)
    voice, err = enforce_voice_ctx(ctx, require_bot=False)
    if err:
        return await ctx.send(err)
    if not await update_panel(ctx.guild, channel=ctx.channel, move=True):
        await ctx.send("표시할 음악 패널이 없어요.", delete_after=5)


@bot.command(name="move")
async def queue_move(ctx, src: int, dst: int):
    """대기열에서 src번째 트랙을 dst 위치로 이동 (1-based index)."""
    bot.loop.create_task(maybe_delete_command(ctx.message))
    role_err = check_role_ctx(ctx)
    if role_err:
        return await ctx.send(role_err)
    voice, err = enforce_voice_ctx(ctx, require_bot=True)
    if err:
        return await ctx.send(err)
    queue = get_queue(ctx.guild.id)
    if not queue:
        return await ctx.send("대기열이 비어 있어요.")
    src -= 1
    dst -= 1
    if src < 0 or src >= len(queue) or dst < 0 or dst >= len(queue):
        return await ctx.send("인덱스가 잘못되었습니다.")
    item = queue[src]
    del queue[src]
    queue.insert(dst, item)
    await update_panel(ctx.guild)
    save_state()
    await ctx.send("순서를 변경했습니다.")


@bot.command(name="remove")
async def queue_remove(ctx, index: int):
    """대기열에서 index번째 트랙을 제거 (1-based index)."""
    bot.loop.create_task(maybe_delete_command(ctx.message))
    role_err = check_role_ctx(ctx)
    if role_err:
        return await ctx.send(role_err)
    voice, err = enforce_voice_ctx(ctx, require_bot=True)
    if err:
        return await ctx.send(err)
    queue = get_queue(ctx.guild.id)
    if not queue:
        return await ctx.send("대기열이 비어 있어요.")
    index -= 1
    if index < 0 or index >= len(queue):
        return await ctx.send("인덱스가 잘못되었습니다.")
    removed = queue[index]["title"]
    del queue[index]
    await update_panel(ctx.guild)
    save_state()
    await ctx.send(f"대기열에서 제거했습니다: {removed}")


@bot.command(name="search")
async def search_cmd(ctx, *, query: str):
    bot.loop.create_task(maybe_delete_command(ctx.message))
    role_err = check_role_ctx(ctx)
    if role_err:
        return await ctx.send(role_err)
    voice, err = enforce_voice_ctx(ctx, require_bot=False)
    if err:
        return await ctx.send(err)
    try:
        results = await search_tracks(query, limit=5)
    except Exception as exc:
        return await ctx.send(f"검색 실패.")
    search_cache[ctx.guild.id] = results
    embed = discord.Embed(title="검색 결과", description=f"`{query}`", color=0x57F287)
    for idx, item in enumerate(results[:5]):
        dur = format_duration(item.get("duration"))
        embed.add_field(name=f"{idx+1}. {item.get('title','제목 없음')}", value=f"길이: {dur}", inline=False)
    view = SearchView(ctx.guild.id, ctx.author.id, is_ephemeral=False)
    await ctx.send(embed=embed, view=view, suppress_embeds=True)


@bot.command(name="choose")
async def choose_cmd(ctx, index: int):
    bot.loop.create_task(maybe_delete_command(ctx.message))
    results = search_cache.get(ctx.guild.id)
    if not results:
        return await ctx.send("먼저 !search 로 검색해 주세요.")
    index -= 1
    if index < 0 or index >= len(results):
        return await ctx.send("인덱스가 잘못되었습니다.")

    cd_err = check_cooldown(ctx.author.id)
    if cd_err:
        return await ctx.send(cd_err)
    role_err = check_role_ctx(ctx)
    if role_err:
        return await ctx.send(role_err)
    voice, err = enforce_voice_ctx(ctx, require_bot=False)
    if err:
        return await ctx.send(err)
    if voice is None:
        voice = await ctx.author.voice.channel.connect()

    limit_err = check_queue_limits(ctx.guild.id, ctx.author.id)
    if limit_err:
        return await ctx.send(limit_err)

    try:
        track = await extract_stream(results[index]["url"], title=results[index]["title"])
    except ValueError as exc:
        return await ctx.send(playback_error(exc))
    queue = get_queue(ctx.guild.id)
    track = {
        "title": track.get("title"),
        "url": track.get("url"),
        "web_url": track.get("web_url"),
        "user_agent": track.get("user_agent"),
        "duration": track.get("duration"),
        "thumbnail": track.get("thumbnail"),
        "channel": ctx.channel,
        "channel_id": ctx.channel.id,
        "requester": ctx.author.display_name,
        "requester_id": ctx.author.id,
    }
    queue.append(track)

    if voice.is_playing() or voice.is_paused():
        if not QUIET_NOTICE:
            await ctx.send(f"대기열에 추가: {track['title']}", delete_after=6)
    else:
        await start_playback(ctx.guild, voice)
    await update_panel(ctx.guild, channel=ctx.channel)
    save_state()


@tree.command(name="join", description="현재 음성 채널에 봇을 초대합니다.")
async def slash_join(interaction: discord.Interaction):
    if interaction.user.voice is None:
        return await interaction.response.send_message("먼저 음성 채널에 들어가 주세요.", ephemeral=True)
    await interaction.user.voice.channel.connect()
    await interaction.response.send_message(f"{interaction.user.voice.channel.name} 채널에 연결했어요.", ephemeral=True)


@tree.command(name="leave", description="봇을 음성 채널에서 내보냅니다.")
async def slash_leave(interaction: discord.Interaction):
    role_err = check_role_interaction(interaction)
    if role_err:
        return await interaction.response.send_message(role_err, ephemeral=True)
    if interaction.guild.voice_client is None:
        return await interaction.response.send_message("현재 연결된 음성 채널이 없어요.", ephemeral=True)
    await interaction.guild.voice_client.disconnect()
    get_queue(interaction.guild.id).clear()
    clear_search(interaction.guild.id)
    current_track[interaction.guild.id] = None
    await update_panel(interaction.guild)
    save_state()
    await interaction.response.send_message("음성 채널 연결을 끊었습니다.", ephemeral=True)


@tree.command(name="play", description="노래를 재생하거나 대기열에 추가합니다.")
@app_commands.describe(url="곡명, 유튜브 주소 또는 sc: 가수 곡명")
async def slash_play(interaction: discord.Interaction, url: str):
    if not interaction.response.is_done():
        await interaction.response.defer(thinking=True, ephemeral=True)

    try:
        cd_err = check_cooldown(interaction.user.id)
        if cd_err:
            return await interaction.followup.send(cd_err, ephemeral=True)
        role_err = check_role_interaction(interaction)
        if role_err:
            return await interaction.followup.send(role_err, ephemeral=True)
        voice, err = enforce_voice_interaction(interaction, require_bot=False)
        if err:
            return await interaction.followup.send(err, ephemeral=True)
        if voice is None:
            voice = await interaction.user.voice.channel.connect()

        limit_err = check_queue_limits(interaction.guild.id, interaction.user.id)
        if limit_err:
            return await interaction.followup.send(limit_err, ephemeral=True)

        info = await extract_stream(url)
        queue = get_queue(interaction.guild.id)
        info.update(
            {
                "channel": interaction.channel,
                "channel_id": interaction.channel.id,
                "requester": interaction.user.display_name,
                "requester_id": interaction.user.id,
            }
        )
        queue.append(info)

        if voice.is_playing() or voice.is_paused():
            await interaction.followup.send(f"대기열에 추가: {info['title']}", ephemeral=True)
        else:
            await start_playback(interaction.guild, voice)
            await interaction.delete_original_response()
        await update_panel(interaction.guild, channel=interaction.channel)
        clear_search(interaction.guild.id)
        save_state()
    except Exception as exc:
        try:
            await interaction.followup.send(playback_error(exc), ephemeral=True)
        except Exception:
            pass


@tree.command(name="stop", description="재생 중인 오디오를 중지합니다.")
async def slash_stop(interaction: discord.Interaction):
    role_err = check_role_interaction(interaction)
    if role_err:
        return await interaction.response.send_message(role_err, ephemeral=True)
    voice, err = enforce_voice_interaction(interaction, require_bot=True)
    if err:
        return await interaction.response.send_message(err, ephemeral=True)
    get_queue(interaction.guild.id).clear()
    clear_search(interaction.guild.id)
    current_track[interaction.guild.id] = None
    voice.stop()
    await update_panel(interaction.guild)
    save_state()
    await interaction.response.send_message("재생을 중지했어요.", ephemeral=True)


@tree.command(name="pause", description="재생을 일시정지합니다.")
async def slash_pause(interaction: discord.Interaction):
    role_err = check_role_interaction(interaction)
    if role_err:
        return await interaction.response.send_message(role_err, ephemeral=True)
    voice, err = enforce_voice_interaction(interaction, require_bot=True)
    if err:
        return await interaction.response.send_message(err, ephemeral=True)
    if not voice.is_playing():
        return await interaction.response.send_message("재생 중이 아니에요.", ephemeral=True)
    if voice.is_paused():
        return await interaction.response.send_message("이미 일시정지 상태입니다.", ephemeral=True)
    voice.pause()
    await update_panel(interaction.guild)
    await interaction.response.send_message("일시정지했어요.", ephemeral=True)


@tree.command(name="resume", description="일시정지된 재생을 다시 시작합니다.")
async def slash_resume(interaction: discord.Interaction):
    role_err = check_role_interaction(interaction)
    if role_err:
        return await interaction.response.send_message(role_err, ephemeral=True)
    voice, err = enforce_voice_interaction(interaction, require_bot=True)
    if err:
        return await interaction.response.send_message(err, ephemeral=True)
    if not voice.is_paused():
        return await interaction.response.send_message("일시정지 상태가 아니에요.", ephemeral=True)
    voice.resume()
    await update_panel(interaction.guild)
    await interaction.response.send_message("다시 재생을 시작했어요.", ephemeral=True)


@tree.command(name="skip", description="현재 재생을 건너뜁니다.")
async def slash_skip(interaction: discord.Interaction):
    role_err = check_role_interaction(interaction)
    if role_err:
        return await interaction.response.send_message(role_err, ephemeral=True)
    voice, err = enforce_voice_interaction(interaction, require_bot=True)
    if err:
        return await interaction.response.send_message(err, ephemeral=True)
    if not voice.is_playing():
        return await interaction.response.send_message("스킵할 재생이 없어요.", ephemeral=True)
    voice.stop()
    await update_panel(interaction.guild)
    await interaction.response.send_message("다음 곡으로 넘어갔어요(대기열이 없으면 정지).", ephemeral=True)


@tree.command(name="queue", description="대기열을 보여줍니다.")
async def slash_queue(interaction: discord.Interaction):
    role_err = check_role_interaction(interaction)
    if role_err:
        return await interaction.response.send_message(role_err, ephemeral=True)
    voice, err = enforce_voice_interaction(interaction, require_bot=True)
    if err:
        return await interaction.response.send_message(err, ephemeral=True)
    queue = get_queue(interaction.guild.id)
    if not queue:
        return await interaction.response.send_message("대기열이 비어 있어요.", ephemeral=True)
    lines = [f"{idx+1}. {item['title']}" for idx, item in enumerate(queue)]
    await interaction.response.send_message("대기열:\n" + "\n".join(lines), ephemeral=True)


@tree.command(name="clear", description="대기열을 비웁니다.")
async def slash_clear(interaction: discord.Interaction):
    role_err = check_role_interaction(interaction)
    if role_err:
        return await interaction.response.send_message(role_err, ephemeral=True)
    voice, err = enforce_voice_interaction(interaction, require_bot=True)
    if err:
        return await interaction.response.send_message(err, ephemeral=True)
    queue = get_queue(interaction.guild.id)
    queue.clear()
    clear_search(interaction.guild.id)
    await update_panel(interaction.guild)
    save_state()
    await interaction.response.send_message("대기열을 비웠습니다.", ephemeral=True)


@tree.command(name="panel", description="음악 패널을 표시합니다.")
async def slash_panel(interaction: discord.Interaction):
    role_err = check_role_interaction(interaction)
    if role_err:
        return await interaction.response.send_message(role_err, ephemeral=True)
    voice, err = enforce_voice_interaction(interaction, require_bot=False)
    if err:
        return await interaction.response.send_message(err, ephemeral=True)
    await interaction.response.defer(ephemeral=True)
    if await update_panel(interaction.guild, channel=interaction.channel, move=True):
        await interaction.delete_original_response()
    else:
        await interaction.followup.send("표시할 음악 패널이 없어요.", ephemeral=True)


@tree.command(name="move", description="대기열 트랙 순서를 변경합니다.")
@app_commands.describe(src="이동할 트랙 번호(1부터)", dst="옮길 위치(1부터)")
async def slash_move(interaction: discord.Interaction, src: int, dst: int):
    role_err = check_role_interaction(interaction)
    if role_err:
        return await interaction.response.send_message(role_err, ephemeral=True)
    voice, err = enforce_voice_interaction(interaction, require_bot=True)
    if err:
        return await interaction.response.send_message(err, ephemeral=True)
    queue = get_queue(interaction.guild.id)
    if not queue:
        return await interaction.response.send_message("대기열이 비어 있어요.", ephemeral=True)
    src -= 1
    dst -= 1
    if src < 0 or src >= len(queue) or dst < 0 or dst >= len(queue):
        return await interaction.response.send_message("인덱스가 잘못되었습니다.", ephemeral=True)
    item = queue[src]
    del queue[src]
    queue.insert(dst, item)
    await update_panel(interaction.guild)
    save_state()
    await interaction.response.send_message("순서를 변경했습니다.", ephemeral=True)


@tree.command(name="remove", description="대기열에서 특정 트랙을 제거합니다.")
@app_commands.describe(index="제거할 트랙 번호(1부터)")
async def slash_remove(interaction: discord.Interaction, index: int):
    role_err = check_role_interaction(interaction)
    if role_err:
        return await interaction.response.send_message(role_err, ephemeral=True)
    voice, err = enforce_voice_interaction(interaction, require_bot=True)
    if err:
        return await interaction.response.send_message(err, ephemeral=True)
    queue = get_queue(interaction.guild.id)
    if not queue:
        return await interaction.response.send_message("대기열이 비어 있어요.", ephemeral=True)
    index -= 1
    if index < 0 or index >= len(queue):
        return await interaction.response.send_message("인덱스가 잘못되었습니다.", ephemeral=True)
    removed = queue[index]["title"]
    del queue[index]
    await update_panel(interaction.guild)
    save_state()
    await interaction.response.send_message(f"대기열에서 제거했습니다: {removed}", ephemeral=True)


@tree.command(name="search", description="유튜브에서 검색합니다.")
@app_commands.describe(query="검색어")
async def slash_search(interaction: discord.Interaction, query: str):
    role_err = check_role_interaction(interaction)
    if role_err:
        return await interaction.response.send_message(role_err, ephemeral=True)
    voice, err = enforce_voice_interaction(interaction, require_bot=False)
    if err:
        return await interaction.response.send_message(err, ephemeral=True)
    if not interaction.response.is_done():
        await interaction.response.defer(thinking=True, ephemeral=True)
    try:
        results = await search_tracks(query, limit=5)
    except Exception as exc:
        return await interaction.followup.send(f"검색 실패.", ephemeral=True)
    search_cache[interaction.guild.id] = results
    embed = discord.Embed(title="검색 결과", description=f"`{query}`", color=0x57F287)
    for idx, item in enumerate(results[:5]):
        dur = format_duration(item.get("duration"))
        embed.add_field(name=f"{idx+1}. {item.get('title','제목 없음')}", value=f"길이: {dur}", inline=False)
    view = SearchView(interaction.guild.id, interaction.user.id, is_ephemeral=True)
    await interaction.followup.send(embed=embed, view=view, ephemeral=True)


@tree.command(name="choose", description="최근 검색 결과에서 선택해 대기열에 추가합니다.")
@app_commands.describe(index="선택할 번호(1부터)")
async def slash_choose(interaction: discord.Interaction, index: int):
    results = search_cache.get(interaction.guild.id)
    if not results:
        return await interaction.response.send_message("먼저 /search 로 검색해 주세요.", ephemeral=True)
    index -= 1
    if index < 0 or index >= len(results):
        return await interaction.response.send_message("인덱스가 잘못되었습니다.", ephemeral=True)

    cd_err = check_cooldown(interaction.user.id)
    if cd_err:
        return await interaction.response.send_message(cd_err, ephemeral=True)
    role_err = check_role_interaction(interaction)
    if role_err:
        return await interaction.response.send_message(role_err, ephemeral=True)
    voice, err = enforce_voice_interaction(interaction, require_bot=False)
    if err:
        return await interaction.response.send_message(err, ephemeral=True)
    if voice is None:
        voice = await interaction.user.voice.channel.connect()

    limit_err = check_queue_limits(interaction.guild.id, interaction.user.id)
    if limit_err:
        return await interaction.response.send_message(limit_err, ephemeral=True)

    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        track = await extract_stream(results[index]["url"], title=results[index]["title"])
    except ValueError as exc:
        return await interaction.followup.send(playback_error(exc), ephemeral=True)
    queue = get_queue(interaction.guild.id)
    track = {
        "title": track.get("title"),
        "url": track.get("url"),
        "web_url": track.get("web_url"),
        "user_agent": track.get("user_agent"),
        "duration": track.get("duration"),
        "thumbnail": track.get("thumbnail"),
        "channel": interaction.channel,
        "channel_id": interaction.channel.id,
        "requester": interaction.user.display_name,
        "requester_id": interaction.user.id,
    }
    queue.append(track)

    if voice.is_playing() or voice.is_paused():
        await interaction.followup.send(f"대기열에 추가: {track['title']}", ephemeral=True)
    else:
        await start_playback(interaction.guild, voice)
        await interaction.delete_original_response()
    await update_panel(interaction.guild, channel=interaction.channel)
    save_state()


@tree.error
async def on_app_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    try:
        if interaction.response.is_done():
            await interaction.followup.send(f"오류가 발생했어요.", ephemeral=True)
        else:
            await interaction.response.send_message(f"오류가 발생했어요.", ephemeral=True)
    except Exception:
        pass


async def panel_watcher():
    """주기적으로 패널 상태를 점검해 재생/큐가 없을 때 자동 제거."""
    await bot.wait_until_ready()
    while not bot.is_closed():
        for guild in bot.guilds:
            try:
                await update_panel(guild)
            except Exception:
                pass
        await asyncio.sleep(10)


if __name__ == "__main__":
    token = os.getenv("DISCORD_TOKEN")
    if not token:
        raise SystemExit("DISCORD_TOKEN 환경변수가 없습니다.")
    async def main():
        """Verify bot identity before connecting to the gateway."""
        async with bot:
            await bot.login(token.strip())
            if bot.user.id != APPLICATION_ID:
                raise SystemExit("Discord application ID mismatch")
            if os.getenv("MINBOT_LAUNCHER") == "1":
                loop = asyncio.get_running_loop()

                def watch_launcher():
                    if sys.stdin.readline().strip() in ("stop", "") and not loop.is_closed():
                        asyncio.run_coroutine_threadsafe(bot.close(), loop)

                threading.Thread(target=watch_launcher, daemon=True).start()
            await bot.connect()

    asyncio.run(main())
