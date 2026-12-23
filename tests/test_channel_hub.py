"""Tests for Admin Channel Hub (cb:*), Post Builder, Flash/Restock Announce, Social Proof & Instant Board Refresh."""
from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import app.channel_board as cb_mod
from app.channel_board import (
    announce_flash_sale_to_channel,
    announce_restock_to_channel,
    channel_callback,
    handle_channel_input,
    maybe_notify_channel_on_sale,
)
from app.database import Database
from app.redeem import RedeemCrypto
from tests.helpers import make_settings, seed


class _HubBot:
    def __init__(self) -> None:
        self.username = "DukaHubBot"
        self.sent: list[dict] = []
        self.edited: list[dict] = []
        self.copied: list[dict] = []
        self.pinned: list[tuple] = []

    async def send_message(self, **kw):
        self.sent.append(kw)
        return SimpleNamespace(message_id=700 + len(self.sent))

    async def edit_message_text(self, **kw):
        self.edited.append(kw)

    async def copy_message(self, **kw):
        self.copied.append(kw)
        return SimpleNamespace(message_id=800 + len(self.copied))

    async def pin_chat_message(self, chat_id, message_id, **kw):
        self.pinned.append((chat_id, message_id))


class _Q:
    def __init__(self, data: str, chat_id: int = 1):
        self.data = data
        self.message = SimpleNamespace(chat_id=chat_id, message_id=20, chat=SimpleNamespace(type="private"))
        self.answers: list[tuple] = []
        self.edits: list[dict] = []

    async def answer(self, text=None, show_alert=False, **kw):
        self.answers.append((text, show_alert))

    async def edit_message_text(self, text=None, **kw):
        self.edits.append({"text": text, **kw})


def test_channel_hub_bind_post_builder_announcements_and_social_proof(tmp_path):
    async def go():
        cb_mod._LAST_INSTANT_BOARD_REFRESH = 0.0
        cb_mod._LAST_SOCIAL_PROOF_TS = 0.0
        db = Database(str(tmp_path / "ch_hub.db"), RedeemCrypto("c" * 48))
        pid = await seed(db, 4, price="5.00")
        settings = make_settings(admin_ids=(1,), selcom_lipa_number="70001264")
        bot = _HubBot()
        own = SimpleNamespace(id=1, username="own", full_name="Owner")
        ctx = SimpleNamespace(user_data={}, bot=bot, application=SimpleNamespace(bot_data={"db": db, "settings": settings}))

        # 1) Bind channel via button flow (cb:bind -> send @DukaLive)
        await channel_callback(SimpleNamespace(callback_query=_Q("cb:bind"), effective_user=own), ctx)
        assert ctx.user_data["channel_state"]["action"] == "bind_board"
        replies: list[str] = []
        m_bind = SimpleNamespace(
            text="@DukaLive", chat_id=1, message_id=101,
            chat=SimpleNamespace(id=1, type="private"),
            reply_text=lambda t, **k: asyncio.sleep(0, result=replies.append(t)),
        )
        await handle_channel_input(SimpleNamespace(effective_user=own, effective_message=m_bind), ctx)
        assert await db.get_setting("channel_board_chat_id") == "@DukaLive"
        assert len(bot.pinned) == 1

        # 2) Post Builder: cb:ptgt:<pid> -> compose -> cb:pgo copies post with Buy Now URL button
        await channel_callback(SimpleNamespace(callback_query=_Q(f"cb:ptgt:{pid}"), effective_user=own), ctx)
        m_post = SimpleNamespace(
            text="🔥 Ofa Maalum Leo!", chat_id=1, message_id=555,
            chat=SimpleNamespace(id=1, type="private"),
            reply_text=lambda t, **k: asyncio.sleep(0, result=replies.append(t)),
        )
        await handle_channel_input(SimpleNamespace(effective_user=own, effective_message=m_post), ctx)
        assert ctx.user_data["channel_state"]["action"] == "post_confirm"
        await channel_callback(SimpleNamespace(callback_query=_Q("cb:pgo"), effective_user=own), ctx)
        assert len(bot.copied) == 1
        assert bot.copied[0]["chat_id"] == "@DukaLive" and bot.copied[0]["message_id"] == 555
        btn_url = bot.copied[0]["reply_markup"].inline_keyboard[0][0].url
        assert btn_url.startswith(f"https://t.me/DukaHubBot?start=p_{pid}_c_")

        # 3) 1-Tap Flash Sale & Restock Announcements
        now = int(time.time())
        await db.set_flash_sale({"active": True, "pct": 20, "start_ts": now - 60, "end_ts": now + 7200, "scope": "ALL", "title": "F20"})
        r_fl = await announce_flash_sale_to_channel(bot, db, settings)
        assert r_fl["ok"] is True and any("FLASH SALE LIVE" in m["text"] for m in bot.sent)

        r_rs = await announce_restock_to_channel(bot, db, settings, pid, added_count=5)
        assert r_rs["ok"] is True and any(("FRESH STOCK ARRIVED" in m["text"] or "STOO MPYA IMEINGIA" in m["text"]) for m in bot.sent)

        # 4) Toggle Social Proof ON -> Sale triggers anonymous proof (no buyer PII) + instant board edit!
        await channel_callback(SimpleNamespace(callback_query=_Q("cb:sp"), effective_user=own), ctx)
        assert await db.get_setting("channel_social_proof") == "1"
        o = await db.create_order(10, 10, pid, "BINANCE_PAY", 15)
        edits_before = len(bot.edited)
        cb_mod._LAST_INSTANT_BOARD_REFRESH = 0.0
        await maybe_notify_channel_on_sale(bot, db, settings, o, remaining_stock=3)
        assert len(bot.edited) == edits_before + 1
        proof_msgs = [m for m in bot.sent if "Verified Delivery" in m.get("text", "")]
        assert len(proof_msgs) == 1
        assert "User Ten" not in proof_msgs[0]["text"] and "u10" not in proof_msgs[0]["text"]
        db.close()

    asyncio.run(go())
