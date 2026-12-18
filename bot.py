import os
import sys
import threading
import re
import unicodedata
import shutil
import shlex
import math
import struct
import sqlite3
from contextlib import closing
from urllib.parse import urlsplit
from pathlib import Path
import importlib.util
import asyncio
import json
from datetime import datetime, timedelta
import time
import random
import logging
from typing import Dict, List, Any
from collections import deque
from urllib.parse import quote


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
from src.utils.auction import AuctionBridge, AuctionError, listing_embed, owner_allowed

def load_local_settings(path: Path):
    """Use the host environment directly when there is no local .env file."""
    if not path.is_file():
        return
    try:
        from dotenv import load_dotenv
    except ModuleNotFoundError as exc:
        if exc.name != "dotenv":
            raise
        if not os.getenv("DISCORD_TOKEN"):
            raise SystemExit(".env 사용 시 python-dotenv 설치가 필요합니다.") from exc
        logging.warning("python-dotenv 미설치로 .env를 건너뛰고 서버 환경변수를 사용합니다.")
        return
    load_dotenv(path, interpolate=False)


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
NEXON_API_KEY = os.getenv("NEXON_API_KEY")
FIFA_API_KEY = os.getenv("FIFA_API_KEY")
RIOT_API_KEY = os.getenv("RIOT_API_KEY")
LOL_DEFAULT_REGION = os.getenv("LOL_DEFAULT_REGION", "kr").lower()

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
fc_spid_cache: list[dict] = []
fc_season_cache: dict[int, str] = {}
fc_position_cache: dict[int, str] = {}
fc_spid_map: dict[int, dict] = {}
fc_meta_loaded = False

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


async def nexon_get(endpoint: str, params: dict) -> dict:
    if not NEXON_API_KEY:
        raise ValueError("NEXON_API_KEY가 설정되지 않았습니다.")
    headers = {"x-nxopen-api-key": NEXON_API_KEY}
    url = f"https://open.api.nexon.com{endpoint}"
    async with aiohttp.ClientSession(headers=headers) as session:
        async with session.get(url, params=params, timeout=10, allow_redirects=False) as resp:
            if resp.status != 200:
                text = await resp.text()
                raise ValueError(f"API 오류 {resp.status}: {text}")
            return await resp.json()


async def get_ocid(character_name: str) -> str:
    data = await nexon_get("/maplestory/v1/id", {"character_name": character_name})
    ocid = data.get("ocid")
    if not ocid:
        raise ValueError("캐릭터를 찾지 못했습니다.")
    return ocid


WORLDS = "스카니아 베라 루나 제니스 크로아 유니온 엘리시움 이노시스 레드 오로라 아케인 노바 에오스 핼리오스".split()
WORLD_OPTIONS = [app_commands.Choice(name=w, value=w) for w in WORLDS]
auction_bridge = AuctionBridge()
PRICE_DB = Path(STATE_FILE).with_name("maple_prices.sqlite3")
PRICE_API = os.getenv("MAPLE_PRICE_API_URL", "").strip()


def item_key(name: str) -> str:
    return "".join(unicodedata.normalize("NFKC", name).casefold().split())


def parse_auction(text: str, world: str = "") -> tuple[str, str]:
    parts = text.strip().split(maxsplit=1)
    if not world and parts and parts[0] in WORLDS:
        world, text = parts[0], parts[1] if len(parts) > 1 else ""
    name = " ".join(text.strip().strip("<>").split())
    if not name or len(name) > 80 or (world and world not in WORLDS):
        raise ValueError("월드와 아이템을 확인해 주세요. 예) !경매 루나 몽환의 벨트")
    return name, world


def guild_prices(gid: int, name: str, world: str, price=None):
    """Keep one latest quote per Discord guild, Maple world and item."""
    key = item_key(name)
    with closing(sqlite3.connect(PRICE_DB, timeout=3)) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS prices (
            guild INTEGER, item TEXT, world TEXT, price INTEGER, updated INTEGER,
            PRIMARY KEY(guild,item,world))""")
        if price is not None:
            if price == 0:
                db.execute("DELETE FROM prices WHERE guild=? AND item=? AND world=?", (gid,key,world))
            else:
                db.execute("INSERT OR REPLACE INTO prices VALUES (?,?,?,?,?)",
                           (gid,key,world,price,int(time.time())))
        return db.execute(
            "SELECT world,price,updated FROM prices WHERE guild=? AND item=? AND (?='' OR world=?) ORDER BY price",
            (gid,key,world,world),
        ).fetchall()


async def external_prices(name: str, world: str):
    """Read the configured provider's JSON, never forward Nexon credentials."""
    endpoint = urlsplit(PRICE_API)
    if endpoint.scheme != "https" or not endpoint.hostname or endpoint.username:
        raise ValueError("Invalid price endpoint")
    params = {"item_name": name}
    if world:
        params["world_name"] = world
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=7)) as session:
        async with session.get(PRICE_API, params=params, allow_redirects=False) as response:
            if response.status != 200:
                raise ValueError("Price service unavailable")
            data = await response.json()
    rows = {}
    for entry in data["items"]:
        server, price, stamp = entry["world_name"], entry["unit_price"], entry["updated_at"]
        if server not in WORLDS or (world and server != world) or item_key(entry["item_name"]) != item_key(name):
            continue
        if type(price) is not int or not 0 < price <= 10**15:
            continue
        if type(stamp) is not int or not 0 < stamp <= time.time() + 60:
            continue
        if server not in rows or price < rows[server][0]:
            rows[server] = (price, stamp)
    return sorted(((w, *values) for w, values in rows.items()), key=lambda r: r[1])


async def auction_card(gid: int, name: str, world: str):
    """Separate administrator quotes from configured API results."""
    embed = discord.Embed(title=f"{world or '전체 월드'} · {discord.utils.escape_markdown(name)}", color=0x56C596)
    local = await asyncio.to_thread(guild_prices, gid, name, world)
    def add_prices(label, rows):
        lines = [f"**{w}**  {price:,} 메소  ·  <t:{stamp}:R>" for w, price, stamp in rows]
        embed.add_field(name=label, value="\n".join(lines) or "등록된 시세가 없습니다.", inline=False)
    if PRICE_API:
        try:
            add_prices("외부 API · 조회 결과 최저 단가", await external_prices(name, world))
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, KeyError, TypeError, AttributeError):
            embed.add_field(name="외부 API", value="가격 정보를 불러오지 못했어요.", inline=False)
    if local or not PRICE_API:
        add_prices("이 서버 관리자가 기록한 참고 단가", local)
    embed.set_footer(text="실시간 매물은 메이플 옥션에서 직접 확인하세요.")
    view = discord.ui.View()
    view.add_item(discord.ui.Button(label="메이플 옥션 열기", url="https://auction.maplestory.nexon.com/"))
    return dict(embed=embed, view=view)


async def fc_get(endpoint: str, params: dict) -> dict:
    if not FIFA_API_KEY:
        raise ValueError("FIFA_API_KEY가 설정되지 않았습니다.")
    headers = {"x-nxopen-api-key": FIFA_API_KEY}
    url = f"https://open.api.nexon.com{endpoint}"
    async with aiohttp.ClientSession(headers=headers) as session:
        async with session.get(url, params=params, timeout=10, allow_redirects=False) as resp:
            if resp.status != 200:
                text = await resp.text()
                raise ValueError(f"API 오류 {resp.status}: {text}")
            return await resp.json()


async def fc_get_ouid(nickname: str) -> str:
    data = await fc_get("/fconline/v1/id", {"nickname": nickname})
    ouid = data.get("ouid")
    if not ouid:
        raise ValueError("계정을 찾지 못했습니다.")
    return ouid


async def ensure_fc_meta():
    global fc_meta_loaded, fc_spid_cache, fc_season_cache, fc_position_cache
    if fc_meta_loaded and fc_spid_cache and fc_season_cache and fc_position_cache:
        return
    # spid, season 메타
    spid = await fc_get("/static/fconline/meta/spid.json", {})
    season = await fc_get("/static/fconline/meta/seasonid.json", {})
    position = await fc_get("/static/fconline/meta/spposition.json", {})
    fc_spid_cache = spid if isinstance(spid, list) else []
    fc_spid_map = {p.get("id"): p for p in fc_spid_cache if p.get("id") is not None}
    fc_season_cache = {s.get("seasonId"): s.get("className") for s in (season or [])}
    fc_position_cache = {p.get("spposition"): p.get("desc") for p in (position or [])}
    fc_meta_loaded = True


def find_players_by_name(keyword: str, limit: int = 5) -> list[dict]:
    kw = keyword.lower()
    results = []
    for p in fc_spid_cache:
        name = p.get("name", "")
        if kw in name.lower():
            results.append(p)
        if len(results) >= limit:
            break
    return results


def fc_player_image(spid: int) -> str:
    return f"https://fo4.dn.nexoncdn.co.kr/live/externalAssets/common/playersAction/p{spid}.png"


def fc_pretty_player(p: dict) -> str:
    pname = p.get("name") or "이름없음"
    spid = p.get("id")
    # spid 규칙: seasonId * 1,000,000 + pid
    season_id = p.get("season") or p.get("seasonId")
    if season_id is None and isinstance(spid, int):
        season_id = spid // 1_000_000
    season_name = fc_season_cache.get(season_id, str(season_id) if season_id is not None else "-")
    pos_code = p.get("spposition")
    if pos_code is None:
        pos_code = p.get("position")
    if pos_code is None:
        pos_name = "포지션 정보 없음"
    else:
        pos_name = fc_position_cache.get(pos_code, str(pos_code))
    return f"{pname} ({season_name}) | 포지션: {pos_name}"


def fc_pretty_player_by_id(spid: int) -> str:
    info = fc_spid_map.get(spid)
    if not info:
        return f"spid {spid}"
    return fc_pretty_player(info)


# -------- LoL (Riot API) helpers --------
RIOT_ROUTE_BY_PLATFORM = {
    "br1": "americas",
    "la1": "americas",
    "la2": "americas",
    "na1": "americas",
    "oc1": "americas",
    "kr": "asia",
    "jp1": "asia",
    "ph2": "asia",
    "sg2": "asia",
    "th2": "asia",
    "tw2": "asia",
    "vn2": "asia",
    "eun1": "europe",
    "euw1": "europe",
    "tr1": "europe",
    "ru": "europe",
}

QUEUE_NAME = {
    420: "랭크 솔로",
    440: "랭크 자유",
    430: "일반 (선택)",
    400: "일반 (드래프트)",
    450: "칼바람",
    490: "빠른 대전",
    700: "격전",
}


def resolve_riot_hosts(region: str | None) -> tuple[str, str]:
    platform = (region or LOL_DEFAULT_REGION or "kr").lower()
    if platform not in RIOT_ROUTE_BY_PLATFORM:
        raise ValueError("Unsupported Riot region")
    routing = RIOT_ROUTE_BY_PLATFORM[platform]
    return platform, routing


async def riot_get(path: str, region: str | None, *, use_routing: bool, params: dict | None = None) -> dict:
    if not RIOT_API_KEY:
        raise ValueError("RIOT_API_KEY가 설정되지 않았습니다.")
    platform, routing = resolve_riot_hosts(region)
    host = routing if use_routing else platform
    url = f"https://{host}.api.riotgames.com{path}"
    headers = {"X-Riot-Token": RIOT_API_KEY}
    async with aiohttp.ClientSession(headers=headers) as session:
        async with session.get(url, params=params, timeout=10, allow_redirects=False) as resp:
            if resp.status != 200:
                text = await resp.text()
                raise ValueError(f"API 오류 {resp.status}: {text}")
            return await resp.json()


def kda_text(kills: int, deaths: int, assists: int) -> str:
    if deaths == 0:
        return "Perfect"
    return f"{(kills + assists) / max(deaths, 1):.2f}"


def format_match_line(match: dict) -> str:
    win = match.get("win")
    result = "승" if win else "패"
    queue_name = match.get("queue_name") or str(match.get("queue_id", ""))
    champ = match.get("champion", "챔피언")
    k = match.get("kills", 0)
    d = match.get("deaths", 0)
    a = match.get("assists", 0)
    kda = match.get("kda", "?")
    duration = match.get("duration_text", "")
    return f"{result} | {queue_name} | {champ} | {k}/{d}/{a} ({kda} KDA) | {duration}"


def parse_match_detail(detail: dict, puuid: str) -> dict | None:
    info = detail.get("info") or {}
    meta = detail.get("metadata") or {}
    participants = info.get("participants") or []
    me = next((p for p in participants if p.get("puuid") == puuid), None)
    if not me:
        return None
    queue_id = info.get("queueId")
    duration_s = info.get("gameDuration") or 0
    mins, secs = divmod(int(duration_s), 60)
    duration_text = f"{mins}분 {secs:02d}초"
    return {
        "match_id": meta.get("matchId"),
        "queue_id": queue_id,
        "queue_name": QUEUE_NAME.get(queue_id, str(queue_id) if queue_id else "알 수 없음"),
        "champion": me.get("championName") or "챔피언",
        "kills": me.get("kills", 0),
        "deaths": me.get("deaths", 0),
        "assists": me.get("assists", 0),
        "kda": kda_text(me.get("kills", 0), me.get("deaths", 0), me.get("assists", 0)),
        "win": bool(me.get("win")),
        "duration_text": duration_text,
    }


async def fetch_lol_recent(summoner_name: str, region: str | None = None) -> dict:
    platform, routing = resolve_riot_hosts(region)
    game_name = summoner_name
    tag_line = None
    if "#" in summoner_name:
        game_name, tag_line = [part.strip() for part in summoner_name.split("#", 1)]

    if tag_line:
        # Riot ID 기반 조회 (전 지역 유니크)
        acct = await riot_get(
            f"/riot/account/v1/accounts/by-riot-id/{quote(game_name)}/{quote(tag_line)}",
            routing,
            use_routing=True,
        )
        puuid = acct.get("puuid")
        if not puuid:
            raise ValueError("소환사 정보를 찾지 못했습니다.")
        summoner = await riot_get(f"/lol/summoner/v4/summoners/by-puuid/{puuid}", platform, use_routing=False)
    else:
        encoded = quote(summoner_name)
        summoner = await riot_get(f"/lol/summoner/v4/summoners/by-name/{encoded}", platform, use_routing=False)
        puuid = summoner.get("puuid")
        if not puuid:
            raise ValueError("소환사 정보를 찾지 못했습니다.")

    summoner_id = summoner.get("id")
    ranks = await riot_get(f"/lol/league/v4/entries/by-summoner/{summoner_id}", platform, use_routing=False)
    rank_solo = next((r for r in (ranks or []) if r.get("queueType") == "RANKED_SOLO_5x5"), None)
    rank_flex = next((r for r in (ranks or []) if r.get("queueType") == "RANKED_FLEX_SR"), None)

    match_ids = await riot_get(f"/lol/match/v5/matches/by-puuid/{puuid}/ids", routing, use_routing=True, params={"start": 0, "count": 5})
    summaries = []
    for mid in (match_ids or [])[:5]:
        try:
            detail = await riot_get(f"/lol/match/v5/matches/{mid}", routing, use_routing=True)
            parsed = parse_match_detail(detail, puuid)
            if parsed:
                summaries.append(parsed)
        except Exception as exc:
            summaries.append({"match_id": mid, "win": False, "queue_name": "조회 실패", "champion": "?", "kills": 0, "deaths": 0, "assists": 0, "kda": "?", "duration_text": "-"})

    return {
        "platform": platform,
        "summoner": summoner,
        "rank_solo": rank_solo,
        "rank_flex": rank_flex,
        "riot_id": {"name": game_name, "tag": tag_line} if tag_line else None,
        "matches": summaries,
    }


def format_rank_line(entry: dict | None, label: str) -> str:
    if not entry:
        return f"{label}: 기록 없음"
    tier = entry.get("tier", "-")
    div = entry.get("rank", "")
    lp = entry.get("leaguePoints", 0)
    wins = entry.get("wins", 0)
    losses = entry.get("losses", 0)
    total = wins + losses
    wr = f"{(wins/total)*100:.1f}%" if total else "-"
    return f"{label}: {tier} {div} {lp}LP | {wins}승 {losses}패 ({wr})"


def build_lol_embed(summary: dict) -> discord.Embed:
    summoner = summary.get("summoner", {})
    riot_id = summary.get("riot_id")
    matches = summary.get("matches", [])
    name = summoner.get("name") or (riot_id.get("name") if riot_id else "소환사")
    tag = riot_id.get("tag") if riot_id else None
    level = summoner.get("summonerLevel")
    platform = summary.get("platform", LOL_DEFAULT_REGION)
    rank_solo = summary.get("rank_solo")
    rank_flex = summary.get("rank_flex")
    if tag:
        opgg_link = f"https://www.op.gg/summoners/{platform}/{quote(name)}-{quote(tag)}"
        display_name = f"{name}#{tag}"
    else:
        opgg_link = f"https://www.op.gg/summoners/{platform}/{quote(name)}"
        display_name = name

    # 최근 경기 요약 통계
    win_cnt = sum(1 for m in matches if m.get("win"))
    lose_cnt = sum(1 for m in matches if m.get("win") is False)
    k_sum = sum(m.get("kills", 0) for m in matches)
    d_sum = sum(m.get("deaths", 0) for m in matches)
    a_sum = sum(m.get("assists", 0) for m in matches)
    games = len(matches)
    if games:
        avg_kda = "Perfect" if d_sum == 0 else f"{(k_sum + a_sum) / max(d_sum, 1):.2f}"
        recent_summary = f"{games}경기 {win_cnt}승 {lose_cnt}패 | K/D/A {k_sum}/{d_sum}/{a_sum} | 평균 KDA {avg_kda}"
    else:
        recent_summary = "최근 경기 기록 없음"

    embed = discord.Embed(
        title=f"{display_name} 전적 요약 ({platform.upper()})",
        description=f"소환사 레벨: {level}\n[OP.GG 바로가기]({opgg_link})",
        color=0x5865F2,
    )
    embed.add_field(name="최근 5경기 요약", value=recent_summary, inline=False)
    embed.add_field(name="랭크", value=f"{format_rank_line(rank_solo, '솔로 랭크')}\n{format_rank_line(rank_flex, '자유 랭크')}", inline=False)

    if matches:
        lines = [f"{idx+1}) {format_match_line(m)}" for idx, m in enumerate(matches[:5])]
        embed.add_field(name="최근 5경기", value="\n".join(lines), inline=False)
    else:
        embed.add_field(name="최근 5경기", value="경기 기록을 찾지 못했습니다.", inline=False)
    return embed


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
    if os.getenv("MINBOT_OPEN_AUCTION") == "1" and not auction_bridge.active():
        try:
            await auction_bridge.open()
            logger.info("Auction: browser open")
        except AuctionError:
            logger.warning("Auction: browser unavailable")



@bot.before_invoke
async def delete_prefix_command_message(ctx):
    """모든 프리픽스 명령 호출 메시지를 설정에 따라 삭제."""
    if ctx.interaction is None:
        bot.loop.create_task(maybe_delete_command(ctx.message))


@bot.command()
async def ping(ctx):
    await ctx.send("pong!")


@bot.command(name="helpme")
async def help_cmd(ctx):
    text = (
        "▶ 음악\n"
        f"- !p / !play <링크|검색어> (슬래시 /play도 가능). 대기열 {MAX_QUEUE}곡, 1인 {MAX_PER_USER}곡.\n"
        "- !search → 버튼 선택, !queue / !clear / !move / !remove / !skip / !stop / !pause / !resume / !panel\n"
        "- 같은 음성 채널에서만 제어. 안내 숨김은 QUIET_NOTICE, 명령 삭제는 DELETE_COMMANDS, 음량은 BOT_VOLUME_DB(기본 {VOLUME_DB}dB)\n"
        "\n▶ 메이플 (NEXON_API_KEY 필요, 슬래시도 동일 이름)\n"
        "- 기본: !ms / !msbasic(메이플기본), !msstat(능력치), !mspop(인기도)\n"
        "- 장비/스킬: !msequip(장비), !msskill(스킬), !mslink(링크스킬), !mspet(펫), !msandroid(안드로이드), !msbeauty(헤어성형)\n"
        "- 매트릭스: !msvmatrix(브이매트릭스), !mshexa(헥사), !mshexastat(헥사스탯)\n"
        "- 기타: !msdojo(무릉), !msotherstat(기타스탯), !경매 [월드] 아이템명 (서버 참고 시세, 넥슨 키 불필요)\n"
        "\n▶ FC온라인 (FIFA_API_KEY 필요, 슬래시도 동일 이름)\n"
        "- !fc / !fcbasic(피파기본) <닉네임>\n"
        "- !fcmax(피파등급), !fcmatch(피파경기) [matchtype 기본 50], !fctrade(피파거래)\n"
        "- !fcmatchdetail(피파전적): 최근 5경기 스코어/상대\n"
        "- !fcmeta(피파메타) [matchtype|season|division]\n"
        "- !fcplayer(선수검색) <이름>: 선수 목록(시즌/포지션/이미지)\n"
        "\n▶ 설정/실행\n"
        "- 필수: DISCORD_TOKEN, (선택) NEXON_API_KEY, FIFA_API_KEY\n"
        "- 자주 쓰는 옵션: BOT_VOLUME_DB, DELETE_COMMANDS, QUIET_NOTICE, MAX_QUEUE, MAX_PER_USER\n"
        "- 상태 저장: bot_state.json(STATE_FILE), 컨테이너/서버에서는 볼륨 마운트 권장\n"
        "\n기타: !미개, !매국"
    )
    await ctx.send(text)


@bot.command(name="미개")
async def mi_gae(ctx):
    bot.loop.create_task(maybe_delete_command(ctx.message))
    await ctx.send("저는 미개한 김규민입니다")


@bot.command(name="매국")
async def mae_guk(ctx):
    bot.loop.create_task(maybe_delete_command(ctx.message))
    await ctx.send("저는 매국 김규민 입니다")


@bot.command(name="msbasic", aliases=["ms", "메이플기본"])
async def ms_basic(ctx, *, character_name: str):
    """메이플 캐릭터 기본 정보 조회."""
    bot.loop.create_task(maybe_delete_command(ctx.message))
    cd_err = check_cooldown(ctx.author.id)
    if cd_err:
        return await ctx.send(cd_err)
    if not NEXON_API_KEY:
        return await ctx.send("NEXON_API_KEY가 설정되지 않았습니다.")

    try:
        # 1) ocid 조회
        ocid_data = await nexon_get("/maplestory/v1/id", {"character_name": character_name})
        ocid = ocid_data.get("ocid")
        if not ocid:
            return await ctx.send("캐릭터를 찾지 못했습니다.")

        # 2) 기본 정보 조회
        basic = await nexon_get("/maplestory/v1/character/basic", {"ocid": ocid})
        name = basic.get("character_name", character_name)
        world = basic.get("world_name", "?")
        level = basic.get("character_level", "?")
        job = basic.get("character_class", "?")
        gender = basic.get("character_gender", "?")
        guild = basic.get("character_guild_name") or "-"
        create = basic.get("character_date_create") or "-"

        desc = (
            f"월드: {world}\n"
            f"레벨: {level}\n"
            f"직업: {job}\n"
            f"성별: {gender}\n"
            f"길드: {guild}\n"
            f"생성일: {create}"
        )
        embed = discord.Embed(title=f"{name} 기본 정보", description=desc, color=0x57F287)
        await ctx.send(embed=embed)
    except Exception as exc:
        await ctx.send(f"조회 실패.")


@bot.command(name="msstat", aliases=["능력치"])
async def ms_stat(ctx, *, character_name: str):
    bot.loop.create_task(maybe_delete_command(ctx.message))
    cd_err = check_cooldown(ctx.author.id)
    if cd_err:
        return await ctx.send(cd_err)
    try:
        ocid = await get_ocid(character_name)
        stat = await nexon_get("/maplestory/v1/character/stat", {"ocid": ocid})
        latest = (stat.get("stat") or [])[:8]
        lines = [f"{s.get('stat_name')}: {s.get('stat_value')}" for s in latest]
        embed = discord.Embed(title=f"{character_name} 종합 능력치", description="\n".join(lines) or "데이터 없음", color=0x57F287)
        await ctx.send(embed=embed)
    except Exception as exc:
        await ctx.send(f"조회 실패.")


@bot.command(name="mspop", aliases=["인기도"])
async def ms_pop(ctx, *, character_name: str):
    bot.loop.create_task(maybe_delete_command(ctx.message))
    cd_err = check_cooldown(ctx.author.id)
    if cd_err:
        return await ctx.send(cd_err)
    try:
        ocid = await get_ocid(character_name)
        pop = await nexon_get("/maplestory/v1/character/popularity", {"ocid": ocid})
        value = pop.get("popularity") or "?"
        embed = discord.Embed(title=f"{character_name} 인기도", description=f"인기도: {value}", color=0x57F287)
        await ctx.send(embed=embed)
    except Exception as exc:
        await ctx.send(f"조회 실패.")


@bot.command(name="msequip", aliases=["장비"])
async def ms_equip(ctx, *, character_name: str):
    bot.loop.create_task(maybe_delete_command(ctx.message))
    cd_err = check_cooldown(ctx.author.id)
    if cd_err:
        return await ctx.send(cd_err)
    try:
        ocid = await get_ocid(character_name)
        eq = await nexon_get("/maplestory/v1/character/item-equipment", {"ocid": ocid})
        items = (eq.get("item_equipment") or [])[:10]
        lines = []
        for it in items:
            name = it.get("item_name") or "이름없음"
            star = it.get("starforce") or 0
            main = it.get("item_option", [])
            first_opt = main[0]["option_value"] if main else ""
            lines.append(f"{name} ★{star} {first_opt}")
        embed = discord.Embed(title=f"{character_name} 장착 장비 (상위 10)", description="\n".join(lines) or "데이터 없음", color=0x57F287)
        await ctx.send(embed=embed)
    except Exception as exc:
        await ctx.send(f"조회 실패.")


@bot.command(name="msskill", aliases=["스킬"])
async def ms_skill(ctx, *, character_name: str):
    bot.loop.create_task(maybe_delete_command(ctx.message))
    cd_err = check_cooldown(ctx.author.id)
    if cd_err:
        return await ctx.send(cd_err)
    try:
        ocid = await get_ocid(character_name)
        skills = await nexon_get("/maplestory/v1/character/skill", {"ocid": ocid})
        list_skill = (skills.get("character_skill") or [])[:10]
        lines = [f"{s.get('skill_name')} Lv.{s.get('skill_level')}" for s in list_skill]
        embed = discord.Embed(title=f"{character_name} 스킬 (상위 10)", description="\n".join(lines) or "데이터 없음", color=0x57F287)
        await ctx.send(embed=embed)
    except Exception as exc:
        await ctx.send(f"조회 실패.")


@bot.command(name="msauc", aliases=["경매", "시세"])
@commands.guild_only()
async def ms_auction(ctx, *, item_name: str):
    """Search one Maple world or compare all tracked worlds."""
    if err := check_cooldown(ctx.author.id):
        return await ctx.send(err, delete_after=5)
    try:
        name, world = parse_auction(item_name)
        await ctx.send(**await auction_card(ctx.guild.id, name, world))
    except ValueError as exc:
        await ctx.send(str(exc), delete_after=8)


@bot.command(name="msbeauty", aliases=["헤어성형"])
async def ms_beauty(ctx, *, character_name: str):
    bot.loop.create_task(maybe_delete_command(ctx.message))
    cd_err = check_cooldown(ctx.author.id)
    if cd_err:
        return await ctx.send(cd_err)
    try:
        ocid = await get_ocid(character_name)
        data = await nexon_get("/maplestory/v1/character/beauty-equipment", {"ocid": ocid})
        hair = data.get("character_hair") or "-"
        face = data.get("character_face") or "-"
        skin = data.get("character_skin_name") or "-"
        embed = discord.Embed(title=f"{character_name} 헤어/성형/피부", color=0x57F287)
        embed.add_field(name="헤어", value=hair, inline=False)
        embed.add_field(name="성형", value=face, inline=False)
        embed.add_field(name="피부", value=skin, inline=False)
        await ctx.send(embed=embed)
    except Exception as exc:
        await ctx.send(f"조회 실패.")


@bot.command(name="msandroid", aliases=["안드로이드"])
async def ms_android(ctx, *, character_name: str):
    bot.loop.create_task(maybe_delete_command(ctx.message))
    cd_err = check_cooldown(ctx.author.id)
    if cd_err:
        return await ctx.send(cd_err)
    try:
        ocid = await get_ocid(character_name)
        data = await nexon_get("/maplestory/v1/character/android-equipment", {"ocid": ocid})
        android = data.get("android_name") or "-"
        hair = data.get("android_hair") or "-"
        face = data.get("android_face") or "-"
        embed = discord.Embed(title=f"{character_name} 안드로이드", color=0x57F287)
        embed.add_field(name="이름", value=android, inline=False)
        embed.add_field(name="헤어", value=hair, inline=True)
        embed.add_field(name="성형", value=face, inline=True)
        await ctx.send(embed=embed)
    except Exception as exc:
        await ctx.send(f"조회 실패.")


@bot.command(name="mspet", aliases=["펫"])
async def ms_pet(ctx, *, character_name: str):
    bot.loop.create_task(maybe_delete_command(ctx.message))
    cd_err = check_cooldown(ctx.author.id)
    if cd_err:
        return await ctx.send(cd_err)
    try:
        ocid = await get_ocid(character_name)
        data = await nexon_get("/maplestory/v1/character/pet-equipment", {"ocid": ocid})
        pets = data.get("pet_equipment") or []
        lines = []
        for p in pets[:3]:
            lines.append(f"{p.get('pet_name')} | 장비: {p.get('pet_equipment_item_name') or '-'}")
        embed = discord.Embed(title=f"{character_name} 펫 정보", description="\n".join(lines) or "펫 없음", color=0x57F287)
        await ctx.send(embed=embed)
    except Exception as exc:
        await ctx.send(f"조회 실패.")


@bot.command(name="mslink", aliases=["링크스킬"])
async def ms_link(ctx, *, character_name: str):
    bot.loop.create_task(maybe_delete_command(ctx.message))
    cd_err = check_cooldown(ctx.author.id)
    if cd_err:
        return await ctx.send(cd_err)
    try:
        ocid = await get_ocid(character_name)
        data = await nexon_get("/maplestory/v1/character/link-skill", {"ocid": ocid})
        skills = (data.get("character_link_skill") or [])[:5]
        lines = [f"{s.get('skill_name')} Lv.{s.get('skill_level')}" for s in skills]
        embed = discord.Embed(title=f"{character_name} 링크 스킬", description="\n".join(lines) or "데이터 없음", color=0x57F287)
        await ctx.send(embed=embed)
    except Exception as exc:
        await ctx.send(f"조회 실패.")


@bot.command(name="msvmatrix", aliases=["브이매트릭스"])
async def ms_vmatrix(ctx, *, character_name: str):
    bot.loop.create_task(maybe_delete_command(ctx.message))
    cd_err = check_cooldown(ctx.author.id)
    if cd_err:
        return await ctx.send(cd_err)
    try:
        ocid = await get_ocid(character_name)
        data = await nexon_get("/maplestory/v1/character/vmatrix", {"ocid": ocid})
        cores = (data.get("character_v_core_equipment") or [])[:6]
        lines = [f"{c.get('v_core_name')} Lv.{c.get('v_core_level')}" for c in cores]
        embed = discord.Embed(title=f"{character_name} V매트릭스", description="\n".join(lines) or "데이터 없음", color=0x57F287)
        await ctx.send(embed=embed)
    except Exception as exc:
        await ctx.send(f"조회 실패.")


@bot.command(name="mshexa", aliases=["헥사"])
async def ms_hexa(ctx, *, character_name: str):
    bot.loop.create_task(maybe_delete_command(ctx.message))
    cd_err = check_cooldown(ctx.author.id)
    if cd_err:
        return await ctx.send(cd_err)
    try:
        ocid = await get_ocid(character_name)
        data = await nexon_get("/maplestory/v1/character/hexamatrix", {"ocid": ocid})
        skills = (data.get("character_hexacore_equipment") or [])[:6]
        lines = [f"{h.get('hexa_core_name')} Lv.{h.get('hexa_core_level')}" for h in skills]
        embed = discord.Embed(title=f"{character_name} HEXA 코어", description="\n".join(lines) or "데이터 없음", color=0x57F287)
        await ctx.send(embed=embed)
    except Exception as exc:
        await ctx.send(f"조회 실패.")


@bot.command(name="mshexastat", aliases=["헥사스탯"])
async def ms_hexastat(ctx, *, character_name: str):
    bot.loop.create_task(maybe_delete_command(ctx.message))
    cd_err = check_cooldown(ctx.author.id)
    if cd_err:
        return await ctx.send(cd_err)
    try:
        ocid = await get_ocid(character_name)
        data = await nexon_get("/maplestory/v1/character/hexamatrix-stat", {"ocid": ocid})
        stats = data.get("character_hexamatrix_stat_core") or []
        lines = []
        for s in stats[:5]:
            lines.append(f"{s.get('stat_core_name')} Lv.{s.get('stat_core_level')}")
        embed = discord.Embed(title=f"{character_name} HEXA 스탯", description="\n".join(lines) or "데이터 없음", color=0x57F287)
        await ctx.send(embed=embed)
    except Exception as exc:
        await ctx.send(f"조회 실패.")


@bot.command(name="msdojo", aliases=["무릉"])
async def ms_dojo(ctx, *, character_name: str):
    bot.loop.create_task(maybe_delete_command(ctx.message))
    cd_err = check_cooldown(ctx.author.id)
    if cd_err:
        return await ctx.send(cd_err)
    try:
        ocid = await get_ocid(character_name)
        data = await nexon_get("/maplestory/v1/character/dojang", {"ocid": ocid})
        floor = data.get("dojang_best_floor") or "?"
        rank = data.get("dojang_best_time_rank") or "?"
        time_val = data.get("dojang_best_time") or "?"
        embed = discord.Embed(title=f"{character_name} 무릉도장", color=0x57F287)
        embed.add_field(name="최고 층", value=floor, inline=True)
        embed.add_field(name="랭크", value=rank, inline=True)
        embed.add_field(name="기록", value=f"{time_val}초", inline=True)
        await ctx.send(embed=embed)
    except Exception as exc:
        await ctx.send(f"조회 실패.")


@bot.command(name="msotherstat", aliases=["기타스탯"])
async def ms_otherstat(ctx, *, character_name: str):
    bot.loop.create_task(maybe_delete_command(ctx.message))
    cd_err = check_cooldown(ctx.author.id)
    if cd_err:
        return await ctx.send(cd_err)
    try:
        ocid = await get_ocid(character_name)
        data = await nexon_get("/maplestory/v1/character/other-stat", {"ocid": ocid})
        stats = data.get("character_additional_information") or []
        lines = [f"{s.get('stat_name')}: {s.get('stat_value')}" for s in stats[:8]]
        embed = discord.Embed(title=f"{character_name} 기타 능력치", description="\n".join(lines) or "데이터 없음", color=0x57F287)
        await ctx.send(embed=embed)
    except Exception as exc:
        await ctx.send(f"조회 실패.")


# FC Online
@bot.command(name="fcbasic", aliases=["fc", "피파기본"])
async def fc_basic(ctx, *, nickname: str):
    bot.loop.create_task(maybe_delete_command(ctx.message))
    cd_err = check_cooldown(ctx.author.id)
    if cd_err:
        return await ctx.send(cd_err)
    try:
        ouid = await fc_get_ouid(nickname)
        data = await fc_get("/fconline/v1/user/basic", {"ouid": ouid})
        level = data.get("level", "?")
        nickname = data.get("nickname", nickname)
        access = data.get("access_id", "-")
        desc = f"레벨: {level}\n닉네임: {nickname}\nAccess ID: {access}"
        embed = discord.Embed(title=f"{nickname} 기본 정보", description=desc, color=0x3498DB)
        await ctx.send(embed=embed)
    except Exception as exc:
        await ctx.send(f"조회 실패.")


@bot.command(name="fcmax", aliases=["피파등급"])
async def fc_max(ctx, *, nickname: str):
    bot.loop.create_task(maybe_delete_command(ctx.message))
    cd_err = check_cooldown(ctx.author.id)
    if cd_err:
        return await ctx.send(cd_err)
    try:
        ouid = await fc_get_ouid(nickname)
        data = await fc_get("/fconline/v1/user/maxdivision", {"ouid": ouid})
        latest = data.get("maxdivision") or []
        lines = []
        for d in latest[:5]:
            lines.append(f"시즌:{d.get('seasonId')} | 등급:{d.get('division')} | 타입:{d.get('matchType')}")
        embed = discord.Embed(title=f"{nickname} 역대 최고 등급", description="\n".join(lines) or "데이터 없음", color=0x3498DB)
        await ctx.send(embed=embed)
    except Exception as exc:
        await ctx.send(f"조회 실패.")


@bot.command(name="fcmatch", aliases=["피파경기", "최근경기"])
async def fc_match(ctx, nickname: str, matchtype: str = "50"):
    bot.loop.create_task(maybe_delete_command(ctx.message))
    cd_err = check_cooldown(ctx.author.id)
    if cd_err:
        return await ctx.send(cd_err)
    try:
        ouid = await fc_get_ouid(nickname)
        params = {"ouid": ouid, "offset": 0, "limit": 5, "matchtype": matchtype}
        matches = await fc_get("/fconline/v1/user/match", params)
        ids = matches if isinstance(matches, list) else []
        lines = []
        for mid in ids[:5]:
            try:
                detail = await fc_get("/fconline/v1/match-detail", {"matchid": mid})
                infos = detail.get("matchInfo") or []
                if len(infos) < 2:
                    lines.append(f"{mid}: 상세 없음")
                    continue
                p1, p2 = infos[0], infos[1]
                mine = p1 if p1.get("ouid") == ouid else p2
                opp = p2 if mine is p1 else p1
                my_score = mine.get("shoot", {}).get("goalTotal") if mine else "?"
                opp_score = opp.get("shoot", {}).get("goalTotal") if opp else "?"
                opp_name = opp.get("nickname") if opp else "?"
                result = "무" if my_score == opp_score else ("승" if my_score > opp_score else "패")
                lines.append(f"{result} {my_score}:{opp_score} vs {opp_name}")
            except Exception as inner:
                lines.append(f"{mid}: 상세 실패 ({inner})")
        embed = discord.Embed(title=f"{nickname} 최근 경기 (최대 5)", description="\n".join(lines) or "데이터 없음", color=0x3498DB)
        await ctx.send(embed=embed)
    except Exception as exc:
        await ctx.send(f"조회 실패.")


@bot.command(name="fctrade", aliases=["피파거래"])
async def fc_trade(ctx, nickname: str, tradetype: str = "sell"):
    """tradetype: sell(판매) / buy(구매). 기본 sell."""
    bot.loop.create_task(maybe_delete_command(ctx.message))
    cd_err = check_cooldown(ctx.author.id)
    if cd_err:
        return await ctx.send(cd_err)
    try:
        nickname = nickname.strip()
        tmap = {"sell": "sell", "buy": "buy", "판매": "sell", "구매": "buy"}
        tval = tmap.get(tradetype.lower())
        if not tval:
            return await ctx.send("tradetype은 sell(판매)/buy(구매) 중 하나를 입력하세요.")
        ouid = await fc_get_ouid(nickname)
        params = {"ouid": ouid, "tradetype": tval, "offset": 0, "limit": 5}
        try:
            data = await fc_get("/fconline/v1/user/trade", params)
        except ValueError as exc:
            if "OPENAPI00004" in str(exc):
                # tradetype 없이 재시도
                data = await fc_get("/fconline/v1/user/trade", {"ouid": ouid, "offset": 0, "limit": 5})
            else:
                raise
        rows = data.get("trades") if isinstance(data, dict) else data
        rows = rows or []
        lines = []
        for r in rows[:5]:
            item = r.get("spid") or "-"
            price = r.get("value") or "-"
            trade_type = r.get("tradeType") or tval
            lines.append(f"{trade_type} | 아이템:{item} | 가격:{price}")
        embed = discord.Embed(
            title=f"{nickname} 거래 기록(최근 5, {tval})",
            description="\n".join(lines) or "데이터 없음",
            color=0x3498DB,
        )
        await ctx.send(embed=embed)
    except Exception as exc:
        msg = str(exc)
        if "OPENAPI00004" in msg:
            await ctx.send("조회 실패: 닉네임을 확인하거나 거래 내역이 없는 경우일 수 있습니다. tradetype은 sell/buy만 지원하며, 없으면 자동 재시도합니다.")
        else:
            await ctx.send(f"조회 실패.")


@bot.command(name="fcmatchdetail", aliases=["피파전적"])
async def fc_matchdetail(ctx, nickname: str, matchtype: str = "50"):
    """최근 5경기 상대 닉네임과 스코어 요약"""
    bot.loop.create_task(maybe_delete_command(ctx.message))
    cd_err = check_cooldown(ctx.author.id)
    if cd_err:
        return await ctx.send(cd_err)
    try:
        ouid = await fc_get_ouid(nickname)
        params = {"ouid": ouid, "offset": 0, "limit": 5, "matchtype": matchtype}
        match_ids = await fc_get("/fconline/v1/user/match", params)
        match_ids = match_ids if isinstance(match_ids, list) else []
        lines = []
        for mid in match_ids[:5]:
            try:
                detail = await fc_get("/fconline/v1/match-detail", {"matchid": mid})
                infos = detail.get("matchInfo") or []
                if len(infos) < 2:
                    lines.append(f"{mid}: 상세 없음")
                    continue
                p1, p2 = infos[0], infos[1]
                # 내 팀 판단
                mine = p1 if p1.get("ouid") == ouid else p2
                opp = p2 if mine is p1 else p1
                my_score = mine.get("shoot", {}).get("goalTotal") if mine else "?"
                opp_score = opp.get("shoot", {}).get("goalTotal") if opp else "?"
                opp_name = opp.get("nickname") if opp else "?"
                result = "무" if my_score == opp_score else ("승" if my_score > opp_score else "패")
                lines.append(f"{result} {my_score}:{opp_score} vs {opp_name}")
            except Exception as inner:
                lines.append(f"{mid}: 상세 실패 ({inner})")
        embed = discord.Embed(
            title=f"{nickname} 최근 경기 요약",
            description="\n".join(lines) or "데이터 없음",
            color=0x3498DB,
        )
        await ctx.send(embed=embed)
    except Exception as exc:
        await ctx.send(f"조회 실패.")


@bot.command(name="fcplayer", aliases=["선수검색"])
async def fc_player(ctx, *, name: str):
    """선수 이름으로 검색 후 시즌/포지션/이미지 표시(최대 5개)"""
    bot.loop.create_task(maybe_delete_command(ctx.message))
    cd_err = check_cooldown(ctx.author.id)
    if cd_err:
        return await ctx.send(cd_err)
    try:
        await ensure_fc_meta()
        matches = find_players_by_name(name, limit=5)
        if not matches:
            return await ctx.send("검색 결과가 없습니다.")
        lines = [fc_pretty_player(p) for p in matches]
        embed = discord.Embed(title=f"선수 검색: {name}", description="\n".join(lines), color=0x3498DB)
        first_spid = matches[0].get("id")
        if first_spid:
            embed.set_thumbnail(url=fc_player_image(first_spid))
        await ctx.send(embed=embed)
    except Exception as exc:
        await ctx.send(f"조회 실패.")


@bot.command(name="fcmeta", aliases=["피파메타"])
async def fc_meta(ctx, meta_type: str = "matchtype"):
    """FC Online 메타데이터(매치타입/시즌/등급) 요약."""
    bot.loop.create_task(maybe_delete_command(ctx.message))
    cd_err = check_cooldown(ctx.author.id)
    if cd_err:
        return await ctx.send(cd_err)
    meta_type = meta_type.lower()
    endpoint_map = {
        "matchtype": "/static/fconline/meta/matchtype.json",
        "season": "/static/fconline/meta/seasonid.json",
        "division": "/static/fconline/meta/division.json",
    }
    endpoint = endpoint_map.get(meta_type)
    if not endpoint:
        return await ctx.send("사용법: !fcmeta [matchtype|season|division]")
    try:
        data = await fc_get(endpoint, {})
        if isinstance(data, list):
            items = data[:10]
            if meta_type == "matchtype":
                lines = [f"{d.get('matchtype')}: {d.get('desc')}" for d in items]
            elif meta_type == "season":
                lines = [f"{d.get('seasonId')}: {d.get('className')}" for d in items]
            else:
                lines = [f"{d.get('divisionId')}: {d.get('divisionName')}" for d in items]
        else:
            lines = ["데이터 없음"]
        embed = discord.Embed(title=f"FC 메타 ({meta_type})", description="\n".join(lines) or "데이터 없음", color=0x3498DB)
        await ctx.send(embed=embed)
    except Exception as exc:
        await ctx.send(f"조회 실패.")


# LoL recent matches (Riot API)
@bot.command(name="lol", aliases=["전적", "롤전적"])
async def lol_recent(ctx, *, summoner_name: str):
    """롤 소환사 최근 5경기 요약을 조회합니다."""
    bot.loop.create_task(maybe_delete_command(ctx.message))
    cd_err = check_cooldown(ctx.author.id)
    if cd_err:
        return await ctx.send(cd_err)
    if not RIOT_API_KEY:
        return await ctx.send("RIOT_API_KEY가 설정되지 않았습니다.")
    try:
        summary = await fetch_lol_recent(summoner_name, LOL_DEFAULT_REGION)
        embed = build_lol_embed(summary)
        await ctx.send(embed=embed)
    except Exception as exc:
        await ctx.send(f"조회 실패.")


@bot.command(name="수민")
async def su_min(ctx):
    """고정된 소환사 '신 수 민#kr1' 전적을 바로 보여줍니다."""
    bot.loop.create_task(maybe_delete_command(ctx.message))
    cd_err = check_cooldown(ctx.author.id)
    if cd_err:
        return await ctx.send(cd_err)
    if not RIOT_API_KEY:
        return await ctx.send("RIOT_API_KEY가 설정되지 않았습니다.")
    target = "신 수 민#kr1"
    try:
        summary = await fetch_lol_recent(target, LOL_DEFAULT_REGION)
        embed = build_lol_embed(summary)
        await ctx.send(embed=embed)
    except Exception as exc:
        await ctx.send(f"조회 실패.")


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


# ---------- MapleStory Slash ----------


@tree.command(name="msbasic", description="메이플 기본 정보 조회")
@app_commands.describe(character_name="캐릭터 이름")
async def slash_msbasic(interaction: discord.Interaction, character_name: str):
    if not NEXON_API_KEY:
        return await interaction.response.send_message("NEXON_API_KEY가 설정되지 않았습니다.", ephemeral=True)
    await interaction.response.defer(ephemeral=True)
    try:
        ocid = await get_ocid(character_name)
        basic = await nexon_get("/maplestory/v1/character/basic", {"ocid": ocid})
        name = basic.get("character_name", character_name)
        world = basic.get("world_name", "?")
        level = basic.get("character_level", "?")
        job = basic.get("character_class", "?")
        gender = basic.get("character_gender", "?")
        guild = basic.get("character_guild_name") or "-"
        create = basic.get("character_date_create") or "-"
        desc = f"월드: {world}\n레벨: {level}\n직업: {job}\n성별: {gender}\n길드: {guild}\n생성일: {create}"
        embed = discord.Embed(title=f"{name} 기본 정보", description=desc, color=0x57F287)
        await interaction.followup.send(embed=embed, ephemeral=True)
    except Exception as exc:
        await interaction.followup.send(f"조회 실패.", ephemeral=True)


@tree.command(name="msstat", description="메이플 종합 능력치 조회")
@app_commands.describe(character_name="캐릭터 이름")
async def slash_msstat(interaction: discord.Interaction, character_name: str):
    await interaction.response.defer(ephemeral=True)
    try:
        ocid = await get_ocid(character_name)
        stat = await nexon_get("/maplestory/v1/character/stat", {"ocid": ocid})
        latest = (stat.get("stat") or [])[:8]
        lines = [f"{s.get('stat_name')}: {s.get('stat_value')}" for s in latest]
        embed = discord.Embed(title=f"{character_name} 종합 능력치", description="\n".join(lines) or "데이터 없음", color=0x57F287)
        await interaction.followup.send(embed=embed, ephemeral=True)
    except Exception as exc:
        await interaction.followup.send(f"조회 실패.", ephemeral=True)


@tree.command(name="mspop", description="메이플 인기도 조회")
@app_commands.describe(character_name="캐릭터 이름")
async def slash_mspop(interaction: discord.Interaction, character_name: str):
    await interaction.response.defer(ephemeral=True)
    try:
        ocid = await get_ocid(character_name)
        pop = await nexon_get("/maplestory/v1/character/popularity", {"ocid": ocid})
        value = pop.get("popularity") or "?"
        embed = discord.Embed(title=f"{character_name} 인기도", description=f"인기도: {value}", color=0x57F287)
        await interaction.followup.send(embed=embed, ephemeral=True)
    except Exception as exc:
        await interaction.followup.send(f"조회 실패.", ephemeral=True)


@tree.command(name="msequip", description="메이플 장착 장비 조회")
@app_commands.describe(character_name="캐릭터 이름")
async def slash_msequip(interaction: discord.Interaction, character_name: str):
    await interaction.response.defer(ephemeral=True)
    try:
        ocid = await get_ocid(character_name)
        eq = await nexon_get("/maplestory/v1/character/item-equipment", {"ocid": ocid})
        items = (eq.get("item_equipment") or [])[:10]
        lines = []
        for it in items:
            name = it.get("item_name") or "이름없음"
            star = it.get("starforce") or 0
            main = it.get("item_option", [])
            first_opt = main[0]["option_value"] if main else ""
            lines.append(f"{name} ★{star} {first_opt}")
        embed = discord.Embed(title=f"{character_name} 장착 장비 (상위 10)", description="\n".join(lines) or "데이터 없음", color=0x57F287)
        await interaction.followup.send(embed=embed, ephemeral=True)
    except Exception as exc:
        await interaction.followup.send(f"조회 실패.", ephemeral=True)


@tree.command(name="msskill", description="메이플 스킬 조회")
@app_commands.describe(character_name="캐릭터 이름")
async def slash_msskill(interaction: discord.Interaction, character_name: str):
    await interaction.response.defer(ephemeral=True)
    try:
        ocid = await get_ocid(character_name)
        skills = await nexon_get("/maplestory/v1/character/skill", {"ocid": ocid})
        list_skill = (skills.get("character_skill") or [])[:10]
        lines = [f"{s.get('skill_name')} Lv.{s.get('skill_level')}" for s in list_skill]
        embed = discord.Embed(title=f"{character_name} 스킬 (상위 10)", description="\n".join(lines) or "데이터 없음", color=0x57F287)
        await interaction.followup.send(embed=embed, ephemeral=True)
    except Exception as exc:
        await interaction.followup.send(f"조회 실패.", ephemeral=True)


@tree.command(name="mslink", description="메이플 링크 스킬 조회")
@app_commands.describe(character_name="캐릭터 이름")
async def slash_mslink(interaction: discord.Interaction, character_name: str):
    await interaction.response.defer(ephemeral=True)
    try:
        ocid = await get_ocid(character_name)
        data = await nexon_get("/maplestory/v1/character/link-skill", {"ocid": ocid})
        skills = (data.get("character_link_skill") or [])[:5]
        lines = [f"{s.get('skill_name')} Lv.{s.get('skill_level')}" for s in skills]
        embed = discord.Embed(title=f"{character_name} 링크 스킬", description="\n".join(lines) or "데이터 없음", color=0x57F287)
        await interaction.followup.send(embed=embed, ephemeral=True)
    except Exception as exc:
        await interaction.followup.send(f"조회 실패.", ephemeral=True)


@tree.command(name="mspet", description="메이플 펫 정보 조회")
@app_commands.describe(character_name="캐릭터 이름")
async def slash_mspet(interaction: discord.Interaction, character_name: str):
    await interaction.response.defer(ephemeral=True)
    try:
        ocid = await get_ocid(character_name)
        data = await nexon_get("/maplestory/v1/character/pet-equipment", {"ocid": ocid})
        pets = data.get("pet_equipment") or []
        lines = []
        for p in pets[:3]:
            lines.append(f"{p.get('pet_name')} | 장비: {p.get('pet_equipment_item_name') or '-'}")
        embed = discord.Embed(title=f"{character_name} 펫 정보", description="\n".join(lines) or "펫 없음", color=0x57F287)
        await interaction.followup.send(embed=embed, ephemeral=True)
    except Exception as exc:
        await interaction.followup.send(f"조회 실패.", ephemeral=True)


@tree.command(name="msandroid", description="메이플 안드로이드 정보 조회")
@app_commands.describe(character_name="캐릭터 이름")
async def slash_msandroid(interaction: discord.Interaction, character_name: str):
    await interaction.response.defer(ephemeral=True)
    try:
        ocid = await get_ocid(character_name)
        data = await nexon_get("/maplestory/v1/character/android-equipment", {"ocid": ocid})
        android = data.get("android_name") or "-"
        hair = data.get("android_hair") or "-"
        face = data.get("android_face") or "-"
        embed = discord.Embed(title=f"{character_name} 안드로이드", color=0x57F287)
        embed.add_field(name="이름", value=android, inline=False)
        embed.add_field(name="헤어", value=hair, inline=True)
        embed.add_field(name="성형", value=face, inline=True)
        await interaction.followup.send(embed=embed, ephemeral=True)
    except Exception as exc:
        await interaction.followup.send(f"조회 실패.", ephemeral=True)


@tree.command(name="msbeauty", description="메이플 헤어/성형/피부 조회")
@app_commands.describe(character_name="캐릭터 이름")
async def slash_msbeauty(interaction: discord.Interaction, character_name: str):
    await interaction.response.defer(ephemeral=True)
    try:
        ocid = await get_ocid(character_name)
        data = await nexon_get("/maplestory/v1/character/beauty-equipment", {"ocid": ocid})
        hair = data.get("character_hair") or "-"
        face = data.get("character_face") or "-"
        skin = data.get("character_skin_name") or "-"
        embed = discord.Embed(title=f"{character_name} 헤어/성형/피부", color=0x57F287)
        embed.add_field(name="헤어", value=hair, inline=False)
        embed.add_field(name="성형", value=face, inline=False)
        embed.add_field(name="피부", value=skin, inline=False)
        await interaction.followup.send(embed=embed, ephemeral=True)
    except Exception as exc:
        await interaction.followup.send(f"조회 실패.", ephemeral=True)


@tree.command(name="msvmatrix", description="메이플 V매트릭스 조회")
@app_commands.describe(character_name="캐릭터 이름")
async def slash_msvmatrix(interaction: discord.Interaction, character_name: str):
    await interaction.response.defer(ephemeral=True)
    try:
        ocid = await get_ocid(character_name)
        data = await nexon_get("/maplestory/v1/character/vmatrix", {"ocid": ocid})
        cores = (data.get("character_v_core_equipment") or [])[:6]
        lines = [f"{c.get('v_core_name')} Lv.{c.get('v_core_level')}" for c in cores]
        embed = discord.Embed(title=f"{character_name} V매트릭스", description="\n".join(lines) or "데이터 없음", color=0x57F287)
        await interaction.followup.send(embed=embed, ephemeral=True)
    except Exception as exc:
        await interaction.followup.send(f"조회 실패.", ephemeral=True)


@tree.command(name="mshexa", description="메이플 HEXA 코어 조회")
@app_commands.describe(character_name="캐릭터 이름")
async def slash_mshexa(interaction: discord.Interaction, character_name: str):
    await interaction.response.defer(ephemeral=True)
    try:
        ocid = await get_ocid(character_name)
        data = await nexon_get("/maplestory/v1/character/hexamatrix", {"ocid": ocid})
        skills = (data.get("character_hexacore_equipment") or [])[:6]
        lines = [f"{h.get('hexa_core_name')} Lv.{h.get('hexa_core_level')}" for h in skills]
        embed = discord.Embed(title=f"{character_name} HEXA 코어", description="\n".join(lines) or "데이터 없음", color=0x57F287)
        await interaction.followup.send(embed=embed, ephemeral=True)
    except Exception as exc:
        await interaction.followup.send(f"조회 실패.", ephemeral=True)


@tree.command(name="mshexastat", description="메이플 HEXA 스탯 조회")
@app_commands.describe(character_name="캐릭터 이름")
async def slash_mshexastat(interaction: discord.Interaction, character_name: str):
    await interaction.response.defer(ephemeral=True)
    try:
        ocid = await get_ocid(character_name)
        data = await nexon_get("/maplestory/v1/character/hexamatrix-stat", {"ocid": ocid})
        stats = data.get("character_hexamatrix_stat_core") or []
        lines = [f"{s.get('stat_core_name')} Lv.{s.get('stat_core_level')}" for s in stats[:5]]
        embed = discord.Embed(title=f"{character_name} HEXA 스탯", description="\n".join(lines) or "데이터 없음", color=0x57F287)
        await interaction.followup.send(embed=embed, ephemeral=True)
    except Exception as exc:
        await interaction.followup.send(f"조회 실패.", ephemeral=True)


@tree.command(name="msdojo", description="메이플 무릉도장 기록 조회")
@app_commands.describe(character_name="캐릭터 이름")
async def slash_msdojo(interaction: discord.Interaction, character_name: str):
    await interaction.response.defer(ephemeral=True)
    try:
        ocid = await get_ocid(character_name)
        data = await nexon_get("/maplestory/v1/character/dojang", {"ocid": ocid})
        floor = data.get("dojang_best_floor") or "?"
        rank = data.get("dojang_best_time_rank") or "?"
        time_val = data.get("dojang_best_time") or "?"
        embed = discord.Embed(title=f"{character_name} 무릉도장", color=0x57F287)
        embed.add_field(name="최고 층", value=floor, inline=True)
        embed.add_field(name="랭크", value=rank, inline=True)
        embed.add_field(name="기록", value=f"{time_val}초", inline=True)
        await interaction.followup.send(embed=embed, ephemeral=True)
    except Exception as exc:
        await interaction.followup.send(f"조회 실패.", ephemeral=True)


@tree.command(name="msotherstat", description="메이플 기타 능력치 조회")
@app_commands.describe(character_name="캐릭터 이름")
async def slash_msotherstat(interaction: discord.Interaction, character_name: str):
    await interaction.response.defer(ephemeral=True)
    try:
        ocid = await get_ocid(character_name)
        data = await nexon_get("/maplestory/v1/character/other-stat", {"ocid": ocid})
        stats = data.get("character_additional_information") or []
        lines = [f"{s.get('stat_name')}: {s.get('stat_value')}" for s in stats[:8]]
        embed = discord.Embed(title=f"{character_name} 기타 능력치", description="\n".join(lines) or "데이터 없음", color=0x57F287)
        await interaction.followup.send(embed=embed, ephemeral=True)
    except Exception as exc:
        await interaction.followup.send(f"조회 실패.", ephemeral=True)


@tree.command(name="옥션연결", description="봇 소유자 전용 · 민봇 PC에서 메이플 웹 옥션 로그인 창을 엽니다.")
@app_commands.guild_only()
async def open_auction(interaction: discord.Interaction):
    """Bring the private auction browser to the foreground."""
    if not owner_allowed(bot.application, interaction.user.id):
        return await interaction.response.send_message("봇 소유자 전용 명령입니다.", ephemeral=True)
    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        await auction_bridge.open()
    except AuctionError as exc:
        return await interaction.followup.send(str(exc), ephemeral=True)
    await interaction.followup.send(
        "민봇 PC에 열린 크롬에서 로그인하고 캐릭터를 선택해 주세요. 창을 열어 둔 채 /실매물을 사용하세요.",
        ephemeral=True,
    )


@tree.command(name="실매물", description="봇 소유자 전용 · 웹 옥션에서 월드별 판매 매물과 장비 옵션을 검색합니다.")
@app_commands.guild_only()
@app_commands.choices(world=WORLD_OPTIONS)
@app_commands.describe(world="200레벨 이상 캐릭터가 있는 월드", item_name="정확한 아이템 이름")
async def live_auction(interaction: discord.Interaction, world: str, item_name: str):
    """Query the owner's paired local browser. Never post a public result."""
    if not owner_allowed(bot.application, interaction.user.id):
        return await interaction.response.send_message("봇 소유자 전용 명령입니다.", ephemeral=True)
    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        name, world = parse_auction(item_name, world)
        rows = await auction_bridge.search(world, name)
    except (ValueError, AuctionError) as exc:
        return await interaction.followup.send(str(exc), ephemeral=True)
    await interaction.followup.send(embed=listing_embed(world, name, rows), ephemeral=True)


@tree.command(name="msauc", description="메이플 월드별 참고 시세 비교")
@app_commands.guild_only()
@app_commands.choices(world=WORLD_OPTIONS)
@app_commands.describe(item_name="아이템 이름", world="생략하면 전체 월드 비교")
async def slash_msauc(interaction: discord.Interaction, item_name: str, world: str = ""):
    """Show quotes privately."""
    if err := check_cooldown(interaction.user.id):
        return await interaction.response.send_message(err, ephemeral=True)
    try:
        name, world = parse_auction(item_name, world)
    except ValueError as exc:
        return await interaction.response.send_message(str(exc), ephemeral=True)
    await interaction.response.defer(ephemeral=True)
    await interaction.followup.send(**await auction_card(interaction.guild_id, name, world), ephemeral=True)


@tree.command(name="시세등록", description="서버 관리자가 월드별 참고 단가를 등록하거나 삭제합니다.")
@app_commands.guild_only()
@app_commands.default_permissions(manage_guild=True)
@app_commands.checks.has_permissions(manage_guild=True)
@app_commands.choices(world=WORLD_OPTIONS)
@app_commands.describe(item_name="아이템 이름", world="메이플 월드", price="1개당 메소 가격, 0은 삭제")
async def register_price(interaction: discord.Interaction, world: str, item_name: str,
                         price: app_commands.Range[int, 0, 1000000000000000]):
    """Store a guild-specific reference price."""
    try:
        name, world = parse_auction(item_name, world)
    except ValueError as exc:
        return await interaction.response.send_message(str(exc), ephemeral=True)
    await interaction.response.defer(ephemeral=True)
    await asyncio.to_thread(guild_prices, interaction.guild_id, name, world, price)
    result = f"{price:,} 메소로 저장했어요." if price else "기록을 삭제했어요."
    await interaction.followup.send(f"{world} · {name} · {result}", ephemeral=True)


# ---------- FC Online Slash ----------


@tree.command(name="fcbasic", description="FC 온라인 기본 정보")
@app_commands.describe(nickname="닉네임")
async def slash_fcbasic(interaction: discord.Interaction, nickname: str):
    if not FIFA_API_KEY:
        return await interaction.response.send_message("FIFA_API_KEY가 설정되지 않았습니다.", ephemeral=True)
    await interaction.response.defer(ephemeral=True)
    try:
        ouid = await fc_get_ouid(nickname)
        data = await fc_get("/fconline/v1/user/basic", {"ouid": ouid})
        level = data.get("level", "?")
        nickname = data.get("nickname", nickname)
        access = data.get("access_id", "-")
        desc = f"레벨: {level}\n닉네임: {nickname}\nAccess ID: {access}"
        embed = discord.Embed(title=f"{nickname} 기본 정보", description=desc, color=0x3498DB)
        await interaction.followup.send(embed=embed, ephemeral=True)
    except Exception as exc:
        await interaction.followup.send(f"조회 실패.", ephemeral=True)


@tree.command(name="fcmax", description="FC 역대 최고 등급")
@app_commands.describe(nickname="닉네임")
async def slash_fcmax(interaction: discord.Interaction, nickname: str):
    await interaction.response.defer(ephemeral=True)
    try:
        ouid = await fc_get_ouid(nickname)
        data = await fc_get("/fconline/v1/user/maxdivision", {"ouid": ouid})
        latest = data.get("maxdivision") or []
        lines = [f"시즌:{d.get('seasonId')} | 등급:{d.get('division')} | 타입:{d.get('matchType')}" for d in latest[:5]]
        embed = discord.Embed(title=f"{nickname} 역대 최고 등급", description="\n".join(lines) or "데이터 없음", color=0x3498DB)
        await interaction.followup.send(embed=embed, ephemeral=True)
    except Exception as exc:
        await interaction.followup.send(f"조회 실패.", ephemeral=True)


@tree.command(name="fcmatch", description="FC 최근 경기 ID 조회")
@app_commands.describe(nickname="닉네임", matchtype="매치타입 (기본 50)")
async def slash_fcmatch(interaction: discord.Interaction, nickname: str, matchtype: str = "50"):
    await interaction.response.defer(ephemeral=True)
    try:
        ouid = await fc_get_ouid(nickname)
        params = {"ouid": ouid, "offset": 0, "limit": 5, "matchtype": matchtype}
        matches = await fc_get("/fconline/v1/user/match", params)
        ids = matches if isinstance(matches, list) else []
        lines = []
        for mid in ids[:5]:
            try:
                detail = await fc_get("/fconline/v1/match-detail", {"matchid": mid})
                infos = detail.get("matchInfo") or []
                if len(infos) < 2:
                    lines.append(f"{mid}: 상세 없음")
                    continue
                p1, p2 = infos[0], infos[1]
                mine = p1 if p1.get("ouid") == ouid else p2
                opp = p2 if mine is p1 else p1
                my_score = mine.get("shoot", {}).get("goalTotal") if mine else "?"
                opp_score = opp.get("shoot", {}).get("goalTotal") if opp else "?"
                opp_name = opp.get("nickname") if opp else "?"
                result = "무" if my_score == opp_score else ("승" if my_score > opp_score else "패")
                lines.append(f"{result} {my_score}:{opp_score} vs {opp_name} (matchId {mid})")
            except Exception as inner:
                lines.append(f"{mid}: 상세 실패 ({inner})")
        embed = discord.Embed(title=f"{nickname} 최근 경기 (최대 5)", description="\n".join(lines) or "데이터 없음", color=0x3498DB)
        await interaction.followup.send(embed=embed, ephemeral=True)
    except Exception as exc:
        await interaction.followup.send(f"조회 실패.", ephemeral=True)


@tree.command(name="fctrade", description="FC 최근 거래 조회")
@app_commands.describe(nickname="닉네임", tradetype="sell(판매)/buy(구매), 기본 sell")
async def slash_fctrade(interaction: discord.Interaction, nickname: str, tradetype: str = "sell"):
    await interaction.response.defer(ephemeral=True)
    try:
        nickname = nickname.strip()
        tmap = {"sell": "sell", "buy": "buy", "판매": "sell", "구매": "buy"}
        tval = tmap.get(tradetype.lower())
        if not tval:
            return await interaction.followup.send("tradetype은 sell(판매)/buy(구매) 중 하나", ephemeral=True)
        ouid = await fc_get_ouid(nickname)
        params = {"ouid": ouid, "tradetype": tval, "offset": 0, "limit": 5}
        try:
            data = await fc_get("/fconline/v1/user/trade", params)
        except ValueError as exc:
            if "OPENAPI00004" in str(exc):
                data = await fc_get("/fconline/v1/user/trade", {"ouid": ouid, "offset": 0, "limit": 5})
            else:
                raise
        rows = data.get("trades") if isinstance(data, dict) else data
        rows = rows or []
        lines = []
        for r in rows[:5]:
            item = fc_pretty_player_by_id(r.get("spid")) if r.get("spid") else "-"
            price = r.get("value") or "-"
            trade_type = r.get("tradeType") or tval
            date = r.get("tradeDate") or ""
            grade = r.get("grade") or "-"
            lines.append(f"{date} | {trade_type} | {item} | 강화:{grade} | 가격:{price}")
        embed = discord.Embed(
            title=f"{nickname} 거래 기록(최근 5, {tval})",
            description="\n".join(lines) or "데이터 없음",
            color=0x3498DB,
        )
        await interaction.followup.send(embed=embed, ephemeral=True)
    except Exception as exc:
        msg = str(exc)
        if "OPENAPI00004" in msg:
            await interaction.followup.send("조회 실패: 닉네임을 확인하거나 거래 내역이 없는 경우일 수 있습니다. tradetype은 sell/buy만 지원하며, 없으면 자동 재시도합니다.", ephemeral=True)
        else:
            await interaction.followup.send(f"조회 실패.", ephemeral=True)


@tree.command(name="fcmeta", description="FC 메타데이터 요약")
@app_commands.describe(meta_type="matchtype/season/division 중 하나")
async def slash_fcmeta(interaction: discord.Interaction, meta_type: str = "matchtype"):
    await interaction.response.defer(ephemeral=True)
    meta_type = meta_type.lower()
    endpoint_map = {
        "matchtype": "/static/fconline/meta/matchtype.json",
        "season": "/static/fconline/meta/seasonid.json",
        "division": "/static/fconline/meta/division.json",
    }
    endpoint = endpoint_map.get(meta_type)
    if not endpoint:
        return await interaction.followup.send("사용법: meta_type은 matchtype/season/division 중 하나", ephemeral=True)
    try:
        data = await fc_get(endpoint, {})
        if isinstance(data, list):
            items = data[:10]
            if meta_type == "matchtype":
                lines = [f"{d.get('matchtype')}: {d.get('desc')}" for d in items]
            elif meta_type == "season":
                lines = [f"{d.get('seasonId')}: {d.get('className')}" for d in items]
            else:
                lines = [f"{d.get('divisionId')}: {d.get('divisionName')}" for d in items]
        else:
            lines = ["데이터 없음"]
        embed = discord.Embed(title=f"FC 메타 ({meta_type})", description="\n".join(lines) or "데이터 없음", color=0x3498DB)
        await interaction.followup.send(embed=embed, ephemeral=True)
    except Exception as exc:
        await interaction.followup.send(f"조회 실패.", ephemeral=True)


@tree.command(name="fcmatchdetail", description="FC 최근 경기 결과 요약")
@app_commands.describe(nickname="닉네임", matchtype="매치타입 (기본 50)")
async def slash_fcmatchdetail(interaction: discord.Interaction, nickname: str, matchtype: str = "50"):
    await interaction.response.defer(ephemeral=True)
    try:
        ouid = await fc_get_ouid(nickname)
        params = {"ouid": ouid, "offset": 0, "limit": 5, "matchtype": matchtype}
        match_ids = await fc_get("/fconline/v1/user/match", params)
        match_ids = match_ids if isinstance(match_ids, list) else []
        lines = []
        for mid in match_ids[:5]:
            try:
                detail = await fc_get("/fconline/v1/match-detail", {"matchid": mid})
                infos = detail.get("matchInfo") or []
                if len(infos) < 2:
                    lines.append(f"{mid}: 상세 없음")
                    continue
                p1, p2 = infos[0], infos[1]
                mine = p1 if p1.get("ouid") == ouid else p2
                opp = p2 if mine is p1 else p1
                my_score = mine.get("shoot", {}).get("goalTotal") if mine else "?"
                opp_score = opp.get("shoot", {}).get("goalTotal") if opp else "?"
                opp_name = opp.get("nickname") if opp else "?"
                result = "무" if my_score == opp_score else ("승" if my_score > opp_score else "패")
                lines.append(f"{result} {my_score}:{opp_score} vs {opp_name} (matchId {mid})")
            except Exception as inner:
                lines.append(f"{mid}: 상세 실패 ({inner})")
        embed = discord.Embed(
            title=f"{nickname} 최근 경기 요약",
            description="\n".join(lines) or "데이터 없음",
            color=0x3498DB,
        )
        await interaction.followup.send(embed=embed, ephemeral=True)
    except Exception as exc:
        await interaction.followup.send(f"조회 실패.", ephemeral=True)


@tree.command(name="fcplayer", description="FC 선수 이름으로 검색")
@app_commands.describe(name="선수 이름")
async def slash_fcplayer(interaction: discord.Interaction, name: str):
    await interaction.response.defer(ephemeral=True)
    try:
        await ensure_fc_meta()
        matches = find_players_by_name(name, limit=5)
        if not matches:
            return await interaction.followup.send("검색 결과가 없습니다.", ephemeral=True)
        lines = [fc_pretty_player(p) for p in matches]
        embed = discord.Embed(title=f"선수 검색: {name}", description="\n".join(lines), color=0x3498DB)
        first_spid = matches[0].get("id")
        if first_spid:
            embed.set_thumbnail(url=fc_player_image(first_spid))
        await interaction.followup.send(embed=embed, ephemeral=True)
    except Exception as exc:
        await interaction.followup.send(f"조회 실패.", ephemeral=True)


@tree.command(name="lol", description="롤 소환사 최근 5경기 요약을 보여줍니다.")
@app_commands.describe(summoner_name="소환사명", region="플랫폼(region) 코드, 미입력 시 기본값(LOL_DEFAULT_REGION)")
async def slash_lol(interaction: discord.Interaction, summoner_name: str, region: str | None = None):
    await interaction.response.defer(ephemeral=True)
    if not RIOT_API_KEY:
        return await interaction.followup.send("RIOT_API_KEY가 설정되지 않았습니다.", ephemeral=True)
    try:
        summary = await fetch_lol_recent(summoner_name, region or LOL_DEFAULT_REGION)
        embed = build_lol_embed(summary)
        await interaction.followup.send(embed=embed, ephemeral=True)
    except Exception as exc:
        await interaction.followup.send(f"조회 실패.", ephemeral=True)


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
            try:
                await bot.connect()
            finally:
                await auction_bridge.stop()

    asyncio.run(main())
