"""Private live listings using a dedicated local Chrome window."""
import asyncio
import os
import secrets
import time
import unicodedata
from pathlib import Path
from urllib.parse import urlsplit

import discord


AUCTION = "https://auction.maplestory.nexon.com"
SEARCH_FILE = Path(__file__).with_name("auction_search.js")


class AuctionError(Exception):
    """Safe explanation for the owner."""


def profile_directory() -> Path:
    """Keep the bot's Chrome profile outside the project and ordinary Chrome."""
    root = os.getenv("LOCALAPPDATA") or Path.home() / ".local" / "share"
    return Path(root) / "Minbot" / "MapleAuction" / "ChromeProfile"


class AuctionBridge:
    """Reuse only the dedicated profile. Chrome manages its own login state."""

    def __init__(self):
        self.driver = None
        self.context = None
        self.page = None
        self.lock = asyncio.Lock()
        self.last = -10
        self.device = secrets.token_hex(16)

    def active(self):
        return self.page is not None and not self.page.is_closed()

    async def open(self):
        """Open the official auction, leaving authentication to the user."""
        if os.getenv("MINBOT_LOCAL_AUCTION") != "1":
            raise AuctionError("로컬 실행 설정에서 MINBOT_LOCAL_AUCTION=1을 켜 주세요.")
        async with self.lock:
            try:
                if self.active():
                    await self.page.bring_to_front()
                    if urlsplit(self.page.url).hostname in {
                        "auction.maplestory.nexon.com", "nxlogin.nexon.com"
                    }:
                        return
                else:
                    from playwright.async_api import async_playwright
                    await self.stop()
                    self.driver = await async_playwright().start()
                    allowed = {"PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "USERPROFILE",
                               "APPDATA", "LOCALAPPDATA", "PROGRAMFILES", "PROGRAMFILES(X86)",
                               "HOME", "DISPLAY", "LANG", "COMSPEC"}
                    env = {k: v for k, v in os.environ.items() if k.upper() in allowed}
                    profile = profile_directory()
                    profile.mkdir(mode=0o700, parents=True, exist_ok=True)
                    self.context = await self.driver.chromium.launch_persistent_context(
                        user_data_dir=profile, channel="chrome", headless=False,
                        env=env, chromium_sandbox=True, no_viewport=True,
                        accept_downloads=False,
                    )
                    self.page = next(iter(self.context.pages), None) or await self.context.new_page()
                await self.page.goto(AUCTION + "/", wait_until="domcontentloaded", timeout=20000)
            except Exception as exc:
                await self.stop()
                raise AuctionError("전용 창을 열 수 없어요. 민봇이 중복 실행 중인지, Chrome과 Playwright가 설치되어 있는지 확인해 주세요.") from exc

    async def stop(self):
        """Close this bot's browser only."""
        context, driver = self.context, self.driver
        self.page = self.context = self.driver = None
        try:
            if context:
                await context.close()
        finally:
            if driver:
                await driver.stop()

    async def search(self, world, name):
        """Only run the fixed search on the official auction origin."""
        if self.lock.locked() or time.monotonic() - self.last < 5:
            raise AuctionError("검색 중이거나 직전 검색 후 5초가 지나지 않았어요.")
        async with self.lock:
            if not self.active():
                raise AuctionError("/옥션연결로 전용 크롬 창을 열고 로그인해 주세요.")
            url = urlsplit(self.page.url)
            if url.scheme != "https" or url.netloc != "auction.maplestory.nexon.com":
                raise AuctionError("전용 창에서 넥슨 로그인 후 웹 옥션 캐릭터까지 선택해 주세요.")
            self.last = time.monotonic()
            try:
                data = await asyncio.wait_for(self.page.evaluate(
                    SEARCH_FILE.read_text(encoding="utf8"),
                    {"world": world, "name": name, "device": self.device},
                ), timeout=35)
            except Exception as exc:
                raise AuctionError("전용 창에서 웹 옥션 접속 상태를 확인해 주세요.") from exc
        if not isinstance(data.get("items"), list):
            errors = {
                "login": "웹 옥션에 로그인한 뒤 캐릭터를 선택하고 다시 시도해 주세요.",
                "character": "선택한 월드에서 200레벨 이상 캐릭터를 찾지 못했어요.",
                "limit": "옥션 요청이 제한됐어요. 웹 옥션 검색 한도를 확인해 주세요.",
            }
            raise AuctionError(errors.get(data.get("error"), "웹 옥션 조회 실패. 공식 페이지에서 이용 상태를 확인해 주세요."))
        return data["items"]


def owner_allowed(app, user_id):
    """A team member or guild admin must not inherit the owner's permission."""
    if not app:
        return False
    return user_id == (app.team.owner_id if app.team else app.owner.id)


def listing_embed(world, name, rows):
    def normalize(value):
        return "".join(unicodedata.normalize("NFKC", value).casefold().split())

    valid = [row for row in rows if isinstance(row, dict)
             and isinstance(row.get("name"), str) and normalize(row["name"]) == normalize(name)
             and type(row.get("price")) is int and 0 < row["price"] <= 10**15]
    valid.sort(key=lambda row: row["price"])
    embed = discord.Embed(title=f"{world} · {discord.utils.escape_markdown(name)}",
                          color=0x56C596, timestamp=discord.utils.utcnow())
    if not valid:
        embed.description = "정확히 일치하는 판매 매물이 없어요."
        return embed
    embed.description = f"조회한 매물 최저 단가 **{valid[0]['price']:,} 메소**"
    for rank, row in enumerate(valid[:5], 1):
        fields = []
        if type(row.get("stars")) is int:
            fields.append(f"스타포스 {row['stars']}성")
        for key, label in [("potential", "잠재"), ("additional", "에디셔널"), ("extra", "추가 옵션")]:
            if isinstance(row.get(key), str) and row[key]:
                fields.append(f"{label} · " + discord.utils.escape_markdown(row[key])[:250])
        count = row.get("quantity")
        amount = f" × {count:,}개" if type(count) is int and count > 1 else ""
        embed.add_field(name=f"{rank}. {row['price']:,} 메소{amount}",
                        value="\n".join(fields) or "표시할 장비 옵션 없음", inline=False)
    embed.set_footer(text="웹 옥션 · 판매 중 단가 순 최대 5건 · 구매 전 게임에서 재확인")
    return embed
