"""Tests for Feature Pack 3: Live Channel Stock & Price Board + Optional Welcome Gift Channel Gate."""
from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

from app.channel_board import check_welcome_channel_gate, refresh_channel_board
from app.database import Database
from app.redeem import RedeemCrypto
from tests.helpers import make_settings, seed


class _ChannelBot:
    def __init__(self, member_status: str = "left") -> None:
        self.username = "DukaTestBot"
        self.member_status = member_status
        self.sent: list[dict] = []
        self.edited: list[dict] = []
        self.pinned: list[tuple] = []

    async def send_message(self, **kw):
        self.sent.append(kw)
        return SimpleNamespace(message_id=500 + len(self.sent))

    async def edit_message_text(self, **kw):
        self.edited.append(kw)

    async def pin_chat_message(self, chat_id, message_id, **kw):
        self.pinned.append((chat_id, message_id))

    async def get_chat_member(self, chat_id, user_id):
        return SimpleNamespace(status=self.member_status, is_member=(self.member_status == "member"))


def test_live_channel_board_posts_pins_edits_and_shows_flash_sale(tmp_path):
    async def go():
        db = Database(str(tmp_path / "p3_board.db"), RedeemCrypto("b" * 48))
        pid = await seed(db, 4, price="5.00")
        settings = make_settings(admin_ids=(1,), selcom_lipa_number="70001264")
        bot = _ChannelBot()

        await db.set_setting("channel_board_chat_id", "@MyStoreChan")
        now = int(time.time())
        await db.set_flash_sale({
            "active": True, "pct": 20, "start_ts": now - 60, "end_ts": now + 3600, "scope": "ALL", "title": "Flash"
        })

        # 1) First run posts + pins live board with deep-link URL button and Flash Sale banner
        r1 = await refresh_channel_board(bot, db, settings, force_new=True)
        assert r1["ok"] is True and r1["action"] == "posted"
        assert len(bot.pinned) == 1
        posted = bot.sent[-1]
        assert "FLASH SALE LIVE: -20%" in posted["text"]
        assert "$4.00" in posted["text"]
        urls = [b.url for row in posted["reply_markup"].inline_keyboard for b in row if getattr(b, "url", None)]
        assert any(u.startswith(f"https://t.me/DukaTestBot?start=p_{pid}_c_") for u in urls)

        # 2) Subsequent refresh edits existing board message in-place (no spam)
        r2 = await refresh_channel_board(bot, db, settings, force_new=False)
        assert r2["ok"] is True and r2["action"] == "edited" and len(bot.edited) == 1
        db.close()

    asyncio.run(go())


def test_optional_welcome_channel_join_gate(tmp_path):
    async def go():
        db = Database(str(tmp_path / "p3_gate.db"), RedeemCrypto("c" * 48))
        bot = _ChannelBot(member_status="left")

        # Disabled by default -> allowed
        ok0, _, _ = await check_welcome_channel_gate(bot, db, 10)
        assert ok0 is True

        # Enabled -> blocks non-member ("left") with join URL
        await db.set_setting("welcome_channel_id", "@DukaUpdates")
        await db.set_setting("welcome_require_channel", "1")
        ok1, url1, lbl1 = await check_welcome_channel_gate(bot, db, 10)
        assert ok1 is False and url1 == "https://t.me/DukaUpdates" and lbl1 == "@DukaUpdates"

        # Once user joins ("member") -> allowed immediately!
        bot.member_status = "member"
        ok2, _, _ = await check_welcome_channel_gate(bot, db, 10)
        assert ok2 is True
        db.close()

    asyncio.run(go())
