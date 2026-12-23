"""Tests for Multi-Channel Hub (2-6 channels, per-channel lang/TZS/scope), Flash Auto-Expire & Customer Self-Service FAQ."""
from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

from app.channel_board import (
    announce_flash_sale_to_channel,
    channel_callback,
    expire_flash_sale_channel_posts,
    handle_channel_input,
    load_bound_channels,
    refresh_channel_board,
)
from app.database import Database
from app.handlers.customer import customer_callback
from app.keyboards import support_menu_kb
from app.redeem import RedeemCrypto
from app.verifier import PaymentVerifier
from tests.helpers import FakeBinance, make_settings, seed


class _MultiChBot:
    def __init__(self) -> None:
        self.username = "DukaMultiBot"
        self.sent: list[dict] = []
        self.edited: list[dict] = []
        self.copied: list[dict] = []
        self.pinned: list[tuple] = []

    async def send_message(self, **kw):
        self.sent.append(kw)
        return SimpleNamespace(message_id=900 + len(self.sent))

    async def edit_message_text(self, **kw):
        self.edited.append(kw)

    async def copy_message(self, **kw):
        self.copied.append(kw)
        return SimpleNamespace(message_id=1200 + len(self.copied))

    async def pin_chat_message(self, chat_id, message_id, **kw):
        self.pinned.append((chat_id, message_id))


class _Q:
    def __init__(self, data: str, chat_id: int = 1):
        self.data = data
        self.message = SimpleNamespace(chat_id=chat_id, message_id=40, chat=SimpleNamespace(type="private"))
        self.answers: list[tuple] = []
        self.edits: list[dict] = []

    async def answer(self, text=None, show_alert=False, **kw):
        self.answers.append((text, show_alert))

    async def edit_message_text(self, text=None, **kw):
        self.edits.append({"text": text, **kw})


def test_multichannel_boards_per_channel_settings_and_flash_auto_expire(tmp_path):
    async def go():
        db = Database(str(tmp_path / "mc.db"), RedeemCrypto("m" * 48))
        pid_g = await seed(db, 3, price="5.00")
        pid_v = await db.add_product("VPN Fast", "VPN Kasi", "d", "d", "3.00", category="VPN")
        await db.add_qr_texts_bulk(pid_v, ["CFG-1", "CFG-2"], added_by=1)
        settings = make_settings(admin_ids=(1,), selcom_lipa_number="70001264")
        bot = _MultiChBot()
        own = SimpleNamespace(id=1, username="own", full_name="Owner")
        ctx = SimpleNamespace(user_data={}, bot=bot, application=SimpleNamespace(bot_data={"db": db, "settings": settings}))
        replies: list[str] = []

        # 1) Bind 2 channels via Hub: @ChanTZ and @ChanGlobal
        for ch_name in ("@ChanTZ", "@ChanGlobal"):
            await channel_callback(SimpleNamespace(callback_query=_Q("cb:bind"), effective_user=own), ctx)
            m = SimpleNamespace(
                text=ch_name, chat_id=1, message_id=10,
                chat=SimpleNamespace(id=1, type="private"),
                reply_text=lambda t, **k: asyncio.sleep(0, result=replies.append(t)),
            )
            await handle_channel_input(SimpleNamespace(effective_user=own, effective_message=m), ctx)

        chs = await load_bound_channels(db)
        assert [c["chat_id"] for c in chs] == ["@ChanTZ", "@ChanGlobal"]
        assert len(bot.pinned) == 2

        # 2) Customize Channel 0 -> Swahili (SW), Channel 1 -> USDT Only (TZS OFF)
        await channel_callback(SimpleNamespace(callback_query=_Q("cb:chlg:0"), effective_user=own), ctx)
        await channel_callback(SimpleNamespace(callback_query=_Q("cb:chtz:1"), effective_user=own), ctx)
        chs2 = await load_bound_channels(db)
        assert chs2[0]["lang"] == "sw" and chs2[0]["show_tzs"] is True
        assert chs2[1]["lang"] == "en" and chs2[1]["show_tzs"] is False

        # Refresh both -> @ChanTZ has Swahili + TZS, @ChanGlobal has English + NO TZS
        bot.edited.clear()
        res = await refresh_channel_board(bot, db, settings, force_new=False)
        assert res["ok"] is True and res["updated"] == 2
        tz_edit = next(e for e in bot.edited if e["chat_id"] == "@ChanTZ")
        gl_edit = next(e for e in bot.edited if e["chat_id"] == "@ChanGlobal")
        assert "Stoo &amp; Bei za Sasa" in tz_edit["text"] and "TZS" in tz_edit["text"]
        assert "Live Stock &amp; Prices" in gl_edit["text"] and "TZS" not in gl_edit["text"]

        # 3) Post Builder to ALL channels copies to BOTH channels
        await channel_callback(SimpleNamespace(callback_query=_Q("cb:post"), effective_user=own), ctx)
        await channel_callback(SimpleNamespace(callback_query=_Q(f"cb:ptgt:{pid_g}"), effective_user=own), ctx)
        m_p = SimpleNamespace(
            text="Promo Post", chat_id=1, message_id=321,
            chat=SimpleNamespace(id=1, type="private"),
            reply_text=lambda t, **k: asyncio.sleep(0, result=replies.append(t)),
        )
        await handle_channel_input(SimpleNamespace(effective_user=own, effective_message=m_p), ctx)
        await channel_callback(SimpleNamespace(callback_query=_Q("cb:pgo"), effective_user=own), ctx)
        assert {c["chat_id"] for c in bot.copied} == {"@ChanTZ", "@ChanGlobal"}

        # 4) Flash Sale Announce -> posts to both channels -> once expired, auto-edits BOTH posts!
        now = int(time.time())
        await db.set_flash_sale({"active": True, "pct": 15, "start_ts": now - 60, "end_ts": now + 3600, "scope": "ALL", "title": "F15"})
        ann = await announce_flash_sale_to_channel(bot, db, settings)
        assert ann["ok"] is True and ann["sent"] == 2

        # Still active -> 0 expired
        assert await expire_flash_sale_channel_posts(bot, db, settings) == 0

        # End Flash Sale -> both channel announcements automatically edited to Ended!
        await db.set_flash_sale(None)
        bot.edited.clear()
        exp_n = await expire_flash_sale_channel_posts(bot, db, settings)
        assert exp_n == 2
        assert any("Ofa ya Flash Sale Imeisha" in e["text"] for e in bot.edited if e["chat_id"] == "@ChanTZ")
        assert any("Flash Sale Ended" in e["text"] for e in bot.edited if e["chat_id"] == "@ChanGlobal")
        assert await expire_flash_sale_channel_posts(bot, db, settings) == 0  # cleared after edit

        # 5) Remove 2nd channel via cb:chrm:1
        await channel_callback(SimpleNamespace(callback_query=_Q("cb:chrm:1"), effective_user=own), ctx)
        assert [c["chat_id"] for c in await load_bound_channels(db)] == ["@ChanTZ"]
        db.close()

    asyncio.run(go())


def test_customer_self_service_faq_bilingual(tmp_path):
    async def go():
        db = Database(str(tmp_path / "faq.db"), RedeemCrypto("f" * 48))
        await db.upsert_user(10, "u10", "Buyer")
        await db.set_user_lang(10, "sw")
        settings = make_settings(admin_ids=(1,))
        bot = _MultiChBot()
        ver = PaymentVerifier(db, FakeBinance(), settings)
        ctx = SimpleNamespace(user_data={}, bot=bot, application=SimpleNamespace(bot_data={"db": db, "settings": settings, "verifier": ver}))

        kb = support_menu_kb("sw")
        cbs = [b.callback_data for row in kb.inline_keyboard for b in row]
        for k in ("m:faq:esim_ios", "m:faq:esim_and", "m:faq:vpn_cfg", "m:faq:resend", "m:faq:pay", "m:sup:new"):
            assert k in cbs

        q_ios = _Q("m:faq:esim_ios", chat_id=10)
        await customer_callback(
            SimpleNamespace(callback_query=q_ios, effective_user=SimpleNamespace(id=10, username="u10", full_name="Buyer"), effective_chat=SimpleNamespace(id=10, type="private")),
            ctx,
        )
        assert q_ios.edits and "iPhone" in q_ios.edits[-1]["text"]

        q_pay = _Q("m:faq:pay", chat_id=10)
        await customer_callback(
            SimpleNamespace(callback_query=q_pay, effective_user=SimpleNamespace(id=10, username="u10", full_name="Buyer"), effective_chat=SimpleNamespace(id=10, type="private")),
            ctx,
        )
        assert q_pay.edits and "Lipa Namba" in q_pay.edits[-1]["text"]
        db.close()

    asyncio.run(go())
