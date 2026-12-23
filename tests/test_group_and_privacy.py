"""Tests for /chatid, Forward-to-Bind, Group /shop cooldown, Admin Guide & Support Contact privacy."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

from app.channel_board import (
    channel_callback,
    chatid_cmd,
    group_shop_cmd,
    handle_channel_input,
    load_bound_channels,
)
from app.config import apply_db_overrides, encrypt_secret
from app.database import Database
from app.redeem import RedeemCrypto
from app.totp import generate_totp_secret
from tests.helpers import make_settings, seed


class _Bot:
    def __init__(self) -> None:
        self.username = "DukaGrpBot"
        self.sent: list[dict] = []
        self.pinned: list[tuple] = []

    async def send_message(self, **kw):
        self.sent.append(kw)
        return SimpleNamespace(message_id=100 + len(self.sent))

    async def pin_chat_message(self, chat_id, message_id, **kw):
        self.pinned.append((chat_id, message_id))


class _Q:
    def __init__(self, data: str, chat_id: int = 1):
        self.data = data
        self.message = SimpleNamespace(chat_id=chat_id, message_id=55, chat=SimpleNamespace(type="private"))
        self.answers: list[tuple] = []
        self.edits: list[dict] = []

    async def answer(self, text=None, show_alert=False, **kw):
        self.answers.append((text, show_alert))

    async def edit_message_text(self, text=None, **kw):
        self.edits.append({"text": text, **kw})


def test_chatid_forward_bind_group_shop_and_admin_guide(tmp_path):
    async def go():
        sec_k = "g" * 48
        db = Database(str(tmp_path / "grp.db"), RedeemCrypto(sec_k))
        pid = await seed(db, 3, price="5.00")
        settings = make_settings(admin_ids=(1,), selcom_lipa_number="70001264", redeem_secret=sec_k)
        bot = _Bot()
        own = SimpleNamespace(id=1, username="own", full_name="Owner")
        buyer = SimpleNamespace(id=10, username="u10", full_name="Buyer")
        ctx = SimpleNamespace(user_data={}, bot=bot, application=SimpleNamespace(bot_data={"db": db, "settings": settings}))

        # 1) /chatid in Supergroup: non-owner ignored, Owner gets exact -100 ID
        grp_chat = SimpleNamespace(id=-10099887766, type="supergroup", title="Duka VIP Group", username=None, is_forum=False)
        rep_b: list[str] = []
        m_b = SimpleNamespace(text="/chatid", message_thread_id=None, reply_to_message=None, reply_text=lambda t, **k: asyncio.sleep(0, result=rep_b.append(t)))
        await chatid_cmd(SimpleNamespace(effective_user=buyer, effective_message=m_b, effective_chat=grp_chat), ctx)
        assert rep_b == []

        rep_o: list[str] = []
        m_o = SimpleNamespace(text="/chatid", message_thread_id=None, reply_to_message=None, reply_text=lambda t, **k: asyncio.sleep(0, result=rep_o.append(t)))
        await chatid_cmd(SimpleNamespace(effective_user=own, effective_message=m_o, effective_chat=grp_chat), ctx)
        assert rep_o and "-10099887766" in rep_o[0]

        # 2) Forwarded post from private channel auto-binds via cb:bind
        await channel_callback(SimpleNamespace(callback_query=_Q("cb:bind"), effective_user=own), ctx)
        m_fwd = SimpleNamespace(
            text="Some channel post",
            chat_id=1,
            message_id=99,
            forward_origin=SimpleNamespace(chat=SimpleNamespace(id=-10055443322, username=None)),
            chat=SimpleNamespace(id=1, type="private"),
            reply_text=lambda t, **k: asyncio.sleep(0, result=rep_o.append(t)),
        )
        await handle_channel_input(SimpleNamespace(effective_user=own, effective_message=m_fwd), ctx)
        chs = await load_bound_channels(db)
        assert [c["chat_id"] for c in chs] == ["-10055443322"]

        # 3) Group /shop posts catalog with DM Buy Now buttons & respects 20s cooldown
        shop_replies: list[dict] = []
        m_sh = SimpleNamespace(text="/shop", reply_text=lambda t, **k: asyncio.sleep(0, result=shop_replies.append({"text": t, **k})))
        await group_shop_cmd(SimpleNamespace(effective_user=buyer, effective_message=m_sh, effective_chat=grp_chat), ctx)
        assert len(shop_replies) == 1
        urls = [b.url for row in shop_replies[0]["reply_markup"].inline_keyboard for b in row if getattr(b, "url", None)]
        assert f"https://t.me/DukaGrpBot?start=p_{pid}" in urls
        # Immediate repeat by non-admin suppressed by 20s group cooldown
        await group_shop_cmd(SimpleNamespace(effective_user=buyer, effective_message=m_sh, effective_chat=grp_chat), ctx)
        assert len(shop_replies) == 1

        # 4) cb:guide works cleanly even when 2FA is enabled & locked (read-only)
        await db.set_setting("cfg:owner_totp_secret", "ENC:" + encrypt_secret(generate_totp_secret(), sec_k))
        q_g = _Q("cb:guide", chat_id=1)
        await channel_callback(SimpleNamespace(callback_query=q_g, effective_user=own), ctx)
        assert q_g.edits and "Mwongozo Mweupe" in q_g.edits[-1]["text"]

        # 5) Clearing cfg:support_contact falls back to bot-only Live Support (never empty)
        apply_db_overrides(settings, {"cfg:support_contact": ""})
        assert settings.support_contact == "Live Support (ndani ya Bot)"
        db.close()

    asyncio.run(go())
