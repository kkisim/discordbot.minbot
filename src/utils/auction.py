"""Owner-only live listings through the paired, local Chrome profile."""
import asyncio
import hashlib
import hmac
import json
import re
import secrets
import time
import unicodedata
from pathlib import Path

import discord
from aiohttp import web, WSMsgType


class AuctionError(Exception):
    """Safe explanation for the owner."""


class AuctionBridge:
    """Allow one authenticated browser and one outstanding search."""

    def __init__(self):
        self.socket = None
        self.pending = {}
        self.last = 0
        self.runner = None

    async def start(self, path: Path, port=29234):
        if not path.is_file():
            return
        match = re.fullmatch(r'const PAIR_KEY = "([a-f0-9]{64})";', path.read_text().strip())
        if not match:
            raise ValueError("Invalid auction pairing file")
        self.key = match[1].encode()
        app = web.Application()
        app.router.add_get("/auction", self.connect)
        self.runner = web.AppRunner(app, access_log=None)
        await self.runner.setup()
        await web.TCPSite(self.runner, "127.0.0.1", port).start()

    async def stop(self):
        if self.socket is not None:
            await self.socket.close()
        if self.runner:
            await self.runner.cleanup()

    def proof(self, text):
        return hmac.new(self.key, text.encode(), hashlib.sha256).hexdigest()

    async def connect(self, request):
        if not re.fullmatch(r"chrome-extension://[a-p]{32}", request.headers.get("Origin", "")):
            raise web.HTTPForbidden()
        ws = web.WebSocketResponse(max_msg_size=131072, heartbeat=18)
        await ws.prepare(request)
        try:
            nonce = await ws.receive_str(timeout=5)
            if not re.fullmatch(r"[a-f0-9]{32}", nonce):
                return ws
            salt = secrets.token_hex(16)
            await ws.send_json({"salt": salt, "proof": self.proof("bot:" + nonce + salt)})
            reply = await ws.receive_str(timeout=5)
            if not hmac.compare_digest(reply.encode(), self.proof("ext:" + nonce + salt).encode()):
                return ws
            if self.socket is not None and not self.socket.closed:
                return ws
            self.socket = ws
            while not ws.closed:
                try:
                    msg = await ws.receive(timeout=15)
                except asyncio.TimeoutError:
                    await ws.send_str("ping")
                    continue
                if msg.type != WSMsgType.TEXT:
                    break
                data = json.loads(msg.data)
                if isinstance(data, dict):
                    future = self.pending.get(data.get("id"))
                    if future and not future.done():
                        future.set_result(data)
        except (ValueError, TypeError, ConnectionError, asyncio.TimeoutError):
            pass
        finally:
            if self.socket is ws:
                self.socket = None
                for future in self.pending.values():
                    if not future.done():
                        future.set_exception(AuctionError("크롬 연결이 끊겼어요."))
            await ws.close()
        return ws

    async def search(self, world, name):
        if self.socket is None or self.socket.closed:
            raise AuctionError("이 PC의 크롬에서 민봇 옥션 확장 아이콘을 누르고 웹 옥션에 로그인해 주세요.")
        if self.pending or time.monotonic() - self.last < 5:
            raise AuctionError("검색 중이거나 직전 검색 후 5초가 지나지 않았어요.")
        key = secrets.token_hex(16)
        future = self.pending[key] = asyncio.get_running_loop().create_future()
        self.last = time.monotonic()
        try:
            await self.socket.send_json({"id": key, "world": world, "name": name})
            data = await asyncio.wait_for(future, 35)
        except (asyncio.TimeoutError, ConnectionError, RuntimeError) as exc:
            raise AuctionError("웹 옥션이 응답하지 않아요. 크롬에서 로그인 상태를 확인해 주세요.") from exc
        finally:
            self.pending.pop(key, None)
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
