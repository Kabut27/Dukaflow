"""Regression tests for Wave 1: Owner 2FA Hardening & BEP20 Arbitrage Prevention."""
from __future__ import annotations

import asyncio
import time
from decimal import Decimal
from types import SimpleNamespace

from app.binance_api import IncomingTx
from app.config import encrypt_secret
from app.database import Database
from app.handlers.admin import admin_callback
from app.handlers.ban import ban_cmd
from app.handlers.inputs import input_router
from app.handlers.ops import csv_cmd
from app.handlers.support import bind_support_cmd
from app.handlers.totp_admin import (
    _render_tfa_home,
    _verify_totp_no_replay,
    handle_tfa_input,
    tfa_callback,
)
from app.redeem import RedeemCrypto
from app.totp import generate_totp_secret, totp_at
from app.verifier import PaymentVerifier
from tests.helpers import FakeBinance, FakeBot, make_settings, seed


class _Q:
    def __init__(self, data: str, chat_id: int = 1):
        self.data = data
        self.message = SimpleNamespace(chat_id=chat_id, message_id=10, chat=SimpleNamespace(type="private"))
        self.answers: list[tuple] = []
        self.edits: list[dict] = []

    async def answer(self, text=None, show_alert=False, **kw):
        self.answers.append((text, show_alert))

    async def edit_message_text(self, text=None, **kw):
        self.edits.append({"text": text, **kw})


class _Msg:
    def __init__(self, text: str = "", chat_id: int = 1, chat_type: str = "private"):
        self.text = text
        self.chat_id = chat_id
        self.chat = SimpleNamespace(id=chat_id, type=chat_type, is_forum=(chat_type == "supergroup"))
        self.photo = []
        self.document = None
        self.caption = None
        self.contact = None
        self.replies: list[str] = []
        self.deleted = False

    async def reply_text(self, text: str, **kw):
        self.replies.append(text)

    async def delete(self):
        self.deleted = True


def _ctx(db: Database, settings, bot, user_data=None):
    v = PaymentVerifier(db=db, binance=FakeBinance(), settings=settings)
    return SimpleNamespace(
        user_data={} if user_data is None else user_data,
        args=[],
        bot=bot,
        application=SimpleNamespace(
            bot_data={"db": db, "settings": settings, "verifier": v, "binance": FakeBinance()}
        ),
    )


def _upd_cb(uid: int, q: _Q):
    return SimpleNamespace(
        callback_query=q,
        effective_user=SimpleNamespace(id=uid, username="owner", full_name="Owner"),
        effective_chat=SimpleNamespace(id=uid, type="private"),
    )


def _upd_msg(uid: int, msg: _Msg):
    return SimpleNamespace(
        effective_user=SimpleNamespace(id=uid, username="owner", full_name="Owner"),
        effective_message=msg,
        effective_chat=msg.chat,
    )


def test_2fa_setup_blocked_when_enabled_or_corrupt_and_no_dm_leak(tmp_path):
    async def go():
        secret_key = "w" * 48
        db = Database(str(tmp_path / "w1_2fa.db"), RedeemCrypto(secret_key))
        await db.upsert_user(10, "u10", "User Ten")
        settings = make_settings(admin_ids=(1,), redeem_secret=secret_key, backup_passphrase="StrongPass#2026")
        bot = FakeBot()

        totp_sec = generate_totp_secret()
        orig_enc = "ENC:" + encrypt_secret(totp_sec, secret_key)
        await db.set_setting("cfg:owner_totp_secret", orig_enc)

        ctx = _ctx(db, settings, bot)
        q_setup = _Q("tfa:setup")
        await tfa_callback(_upd_cb(1, q_setup), ctx)
        assert q_setup.answers and q_setup.answers[-1][1] is True
        assert "tfa_await" not in ctx.user_data

        fake_sec = generate_totp_secret()
        ctx.user_data["tfa_await"] = {"mode": "setup", "secret": fake_sec}
        m_fake = _Msg(totp_at(fake_sec))
        await handle_tfa_input(_upd_msg(1, m_fake), ctx)
        assert any("already configured" in r for r in m_fake.replies)
        assert (await db.get_setting("cfg:owner_totp_secret")) == orig_enc

        ctx2 = _ctx(db, settings, bot, {"support_reply_uid": 999, "tfa_await": {"mode": "unlock"}})
        code_now = totp_at(totp_sec)
        await input_router(_upd_msg(1, _Msg(code_now)), ctx2)
        assert not any(s.get("chat_id") == 999 for s in bot.sent), "2FA code leaked to customer!"
        assert any("2FA Verified" in s.get("text", "") for s in bot.sent if s.get("chat_id") == 1)

        bd_rep: dict = {}
        now_s = int(time.time())
        c_now = totp_at(totp_sec, ts=now_s)
        c_prev = totp_at(totp_sec, ts=now_s - 30)
        assert _verify_totp_no_replay(bd_rep, 1, totp_sec, c_now) is True
        assert _verify_totp_no_replay(bd_rep, 1, totp_sec, c_now) is False
        assert _verify_totp_no_replay(bd_rep, 1, totp_sec, c_prev) is False

        ctx_locked = _ctx(db, settings, bot)
        ctx_locked.args = ["555"]
        m_ban = _Msg("/ban 555")
        await ban_cmd(_upd_msg(1, m_ban), ctx_locked)
        assert not db.is_user_banned_fast(555)
        assert any("2FA" in r for r in m_ban.replies)

        m_csv = _Msg("/csv")
        await csv_cmd(_upd_msg(1, m_csv), ctx_locked)
        assert any("2FA" in r for r in m_csv.replies)

        m_bind = _Msg("/bind_support", chat_id=-10012345, chat_type="supergroup")
        await bind_support_cmd(_upd_msg(1, m_bind), ctx_locked)
        assert await db.get_setting("support_group_id", "") == ""
        assert any("2FA" in r for r in m_bind.replies)

        q_bak = _Q("a:bak")
        await admin_callback(_upd_cb(1, q_bak), ctx_locked)
        assert q_bak.answers and "2FA" in (q_bak.answers[-1][0] or "")

        tp = await db.create_wallet_topup(10, 10, Decimal("10.00"), "SELCOM_LIPA", 60)
        await db.submit_topup_proof(tp["id"], 10, "pf1", unique_id="u_w1")
        q_wt = _Q(f"a:wt:ok:{tp['id']}")
        await admin_callback(_upd_cb(1, q_wt), ctx_locked)
        assert (await db.get_topup(tp["id"]))["status"] == "AWAITING_APPROVAL"

        await db.set_setting("cfg:owner_totp_secret", "ENC:broken_ciphertext")
        txt_c, kb_c = await _render_tfa_home(db, settings, {}, 1)
        assert "FAIL-CLOSED" in txt_c
        assert all(b.callback_data != "tfa:setup" for row in kb_c.inline_keyboard for b in row)
        q_setup2 = _Q("tfa:setup")
        await tfa_callback(_upd_cb(1, q_setup2), _ctx(db, settings, bot))
        assert q_setup2.answers and q_setup2.answers[-1][1] is True

        db.close()

    asyncio.run(go())


def test_bep20_topup_no_arbitrage_and_internal_transfer_zero_tolerance(tmp_path):
    async def go():
        db = Database(str(tmp_path / "w1_bep.db"), RedeemCrypto("b" * 48))
        await seed(db, 2)
        settings = make_settings(admin_ids=(1,))
        bot = FakeBot()

        tp_int = await db.create_wallet_topup(10, 10, Decimal("1.00"), "BEP20", 15)
        h_int = "offchain:1234567890"
        assert await db.submit_tx_to_topup(tp_int["id"], 10, h_int) == "ok"
        tx_int = IncomingTx(
            tx_uid=f"CHAIN:{h_int}",
            raw_tx_id="Off-chain transfer 1234567890",
            source="BEP20",
            amount=Decimal("0.95"),
            timestamp_ms=int(time.time() * 1000) + 1000,
            address="",
            status=1,
            transfer_type=1,
            canonical_id=h_int,
        )
        ver1 = PaymentVerifier(db, FakeBinance(chain=[tx_int]), settings)
        await ver1.process_pending_orders(bot)
        assert (await db.get_topup(tp_int["id"]))["status"] == "PENDING"
        assert await db.get_wallet_balance_usdt(10) == Decimal("0.00")

        tp_ext = await db.create_wallet_topup(10, 10, Decimal("5.00"), "BEP20", 15)
        h_ext = "0x" + "e" * 64
        assert await db.submit_tx_to_topup(tp_ext["id"], 10, h_ext) == "ok"
        tx_ext = IncomingTx(
            tx_uid=f"CHAIN:{h_ext}",
            raw_tx_id=h_ext,
            source="BEP20",
            amount=Decimal("4.97"),
            timestamp_ms=int(time.time() * 1000) + 1000,
            address=settings.usdt_bep20_address,
            status=1,
            transfer_type=0,
            canonical_id=h_ext,
        )
        ver2 = PaymentVerifier(db, FakeBinance(chain=[tx_ext]), settings)
        await ver2.process_pending_orders(bot)
        assert (await db.get_topup(tp_ext["id"]))["status"] == "PAID"
        assert await db.get_wallet_balance_usdt(10) == Decimal("4.97")
        db.close()

    asyncio.run(go())
