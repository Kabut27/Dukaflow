"""Regression tests for Wave 2: Selcom SMS Anti-Double-Claim, Queue SMS Review, & Webhook Security."""
from __future__ import annotations

import asyncio
import time
from decimal import Decimal
from types import SimpleNamespace

from app.database import Database
from app.handlers.admin import admin_callback
from app.handlers.topup import handle_admin_topup_callback, process_topup_sms_proof
from app.redeem import RedeemCrypto
from app.selcom import close_review_messages, notify_admins_proof
from app.sms_webhook import (
    SmsWebhookServer,
    process_incoming_selcom_sms,
    sms_admin_callback,
    try_match_order_with_customer_sms,
)
from app.verifier import PaymentVerifier
from tests.helpers import FakeBinance, make_settings, seed


class _StrictBot:
    def __init__(self) -> None:
        self.sent: list[dict] = []
        self.photos: list[dict] = []
        self.text_edits: list[dict] = []
        self.cap_edits: list[dict] = []
        self._text_mids: set[tuple[int, int]] = set()
        self._mid = 0

    async def send_message(self, **kw):
        self._mid += 1
        self.sent.append({"message_id": self._mid, **kw})
        self._text_mids.add((kw["chat_id"], self._mid))
        return SimpleNamespace(message_id=self._mid)

    async def send_photo(self, **kw):
        self._mid += 1
        self.photos.append({"message_id": self._mid, **kw})
        return SimpleNamespace(message_id=self._mid, photo=[])

    async def edit_message_text(self, **kw):
        self.text_edits.append(kw)

    async def edit_message_caption(self, **kw):
        from telegram.error import BadRequest
        if (kw["chat_id"], kw["message_id"]) in self._text_mids:
            raise BadRequest("There is no caption in the message to edit")
        self.cap_edits.append(kw)


class _Q:
    def __init__(self, data: str, chat_id: int = 1, is_text: bool = True):
        self.data = data
        self.is_text = is_text
        self.message = SimpleNamespace(chat_id=chat_id, message_id=77, chat=SimpleNamespace(type="private"))
        self.answers: list[tuple] = []
        self.text_edits: list[dict] = []
        self.cap_edits: list[dict] = []

    async def answer(self, text=None, show_alert=False, **kw):
        self.answers.append((text, show_alert))

    async def edit_message_text(self, text=None, **kw):
        self.text_edits.append({"text": text, **kw})

    async def edit_message_caption(self, caption=None, **kw):
        from telegram.error import BadRequest
        if self.is_text:
            raise BadRequest("There is no caption in the message to edit")
        self.cap_edits.append({"caption": caption, **kw})

    async def edit_message_reply_markup(self, **kw):
        pass


SAMPLE_SMS = (
    "Selcom Pay\nTEST MERCHANT\nMerchant# 70001264\n"
    "TZS 10,800.00\nTransID 503-W2TEST9988\nRef 1991548570\n"
    "Channel TanQR (M-Pesa)\nPayer TEST BUYER (0754***1111)\n25/11/2026 11:45:19 PM"
)


def test_manual_approve_locks_sms_against_double_claim_and_sms_review_works(tmp_path):
    async def go():
        db = Database(str(tmp_path / "w2_dc.db"), RedeemCrypto("s" * 48))
        pid = await seed(db, 4, price="4.00")
        await db.upsert_user(11, "u11", "Buyer Two")
        settings = make_settings(admin_ids=(1, 2), selcom_lipa_number="70001264")
        bot = _StrictBot()
        ver = PaymentVerifier(db, FakeBinance(), settings)
        ctx = SimpleNamespace(
            user_data={}, bot=bot,
            application=SimpleNamespace(bot_data={"db": db, "settings": settings, "verifier": ver}),
        )

        rid = await db.record_selcom_sms(
            {"trans_id": "503-W2TEST9988", "ref_id": "R1", "merchant": "70001264", "amount_tzs": 10800, "channel": "M-Pesa", "payer": "P"},
            SAMPLE_SMS,
        )
        await db.update_selcom_sms_receipt(rid, "LOGGED_AUTO_OFF")

        o1 = await db.create_order(10, 10, pid, "SELCOM_LIPA", 60, default_tzs_rate=2700)
        assert await db.save_order_customer_sms(o1["id"], 10, SAMPLE_SMS) == "ok"
        await notify_admins_proof(bot, db, settings, await db.get_order(o1["id"]))

        q_view = _Q(f"a:man:v:{o1['id']}", chat_id=1)
        upd1 = SimpleNamespace(
            callback_query=q_view,
            effective_user=SimpleNamespace(id=1, username="own", full_name="Owner"),
            effective_chat=SimpleNamespace(id=1, type="private"),
        )
        before_sent = len(bot.sent)
        await admin_callback(upd1, ctx)
        assert len(bot.sent) == before_sent + 1, "a:man:v: failed to show SMS-only order!"

        res1 = await ver.approve_manual(bot, o1["id"], admin_id=1, allow_self=True)
        assert res1 is not None and res1["order"]["status"] == "PAID"
        assert res1["order"]["tx_uid"] == "SELCOM_SMS:503-W2TEST9988"

        await close_review_messages(bot, db, res1["order"], "✅ APPROVED")
        assert len(bot.text_edits) >= 2

        rcpt_after = await db.get_selcom_sms_receipt(rid)
        assert rcpt_after["status"] == "MATCHED" and rcpt_after["matched_order_id"] == o1["id"]

        o2 = await db.create_order(11, 11, pid, "SELCOM_LIPA", 60, default_tzs_rate=2700)
        assert await db.approve_selcom_sms_order_atomic(o2["id"], rid, "503-W2TEST9988", admin_id=1) is None
        assert (await db.get_order(o2["id"]))["status"] == "PENDING"

        q_ign = _Q(f"sms:ign:{rid}", chat_id=2)
        await sms_admin_callback(
            SimpleNamespace(callback_query=q_ign, effective_user=SimpleNamespace(id=2, username="o2", full_name="O2")),
            ctx,
        )
        assert (await db.get_selcom_sms_receipt(rid))["status"] == "MATCHED"
        db.close()

    asyncio.run(go())


def test_topup_sms_offline_no_owner_ids_crash_and_review_close_works(tmp_path):
    async def go():
        db = Database(str(tmp_path / "w2_tp.db"), RedeemCrypto("t" * 48))
        await db.upsert_user(10, "u10", "Buyer")
        settings = make_settings(admin_ids=(1,), selcom_lipa_number="70001264")
        bot = _StrictBot()
        ver = PaymentVerifier(db, FakeBinance(), settings)
        ctx = SimpleNamespace(
            user_data={}, bot=bot,
            application=SimpleNamespace(bot_data={"db": db, "settings": settings, "verifier": ver}),
        )

        tp = await db.create_wallet_topup(10, 10, Decimal("4.00"), "SELCOM_LIPA", 60, default_tzs_rate=2700)
        msg = SimpleNamespace(text=SAMPLE_SMS, chat_id=10)
        upd = SimpleNamespace(
            effective_user=SimpleNamespace(id=10, username="u10", full_name="Buyer"),
            effective_message=msg,
            effective_chat=SimpleNamespace(id=10, type="private"),
        )
        await process_topup_sms_proof(upd, ctx, {"type": "topup_proof", "topup_id": tp["id"]})
        assert any(m["chat_id"] == 1 and tp["topup_code"] in m["text"] for m in bot.sent)

        assert await db.approve_manual_topup_atomic(tp["id"], admin_id=10, allow_self=False) is None

        owner = SimpleNamespace(id=1, username="own", full_name="Owner")
        q_v = _Q(f"a:wt:v:{tp['id']}", chat_id=1, is_text=True)
        before = len(bot.sent)
        await handle_admin_topup_callback(q_v, owner, ctx)
        assert len(bot.sent) == before + 1

        q_ok = _Q(f"a:wt:ok:{tp['id']}", chat_id=1, is_text=True)
        await handle_admin_topup_callback(q_ok, owner, ctx)
        assert (await db.get_topup(tp["id"]))["status"] == "PAID"
        assert len(q_ok.text_edits) == 1
        db.close()

    asyncio.run(go())


def test_expired_vs_pending_ambiguity_auto_cap_and_xff_last_ip(tmp_path):
    async def go():
        db = Database(str(tmp_path / "w2_amb.db"), RedeemCrypto("a" * 48))
        pid = await seed(db, 4, price="4.00")
        await db.upsert_user(11, "u11", "Attacker")
        settings = make_settings(admin_ids=(1,), selcom_lipa_number="70001264", staff_ids=(20,))
        bot = _StrictBot()
        ver = PaymentVerifier(db, FakeBinance(), settings)

        await db.set_setting("selcom_require_customer_sms", "0")
        o_vic = await db.create_order(10, 10, pid, "SELCOM_LIPA", 60, default_tzs_rate=2700)
        db._conn.execute("UPDATE orders SET status='EXPIRED', expires_at=? WHERE id=?", (int(time.time()) - 300, o_vic["id"]))
        db._conn.commit()
        o_att = await db.create_order(11, 11, pid, "SELCOM_LIPA", 60, default_tzs_rate=2700)

        res = await process_incoming_selcom_sms(bot, db, settings, ver, SAMPLE_SMS)
        assert res["status"] == "ambiguous"
        assert (await db.get_order(o_att["id"]))["status"] == "PENDING"

        await db.set_setting("selcom_auto_max_tzs", "5000")
        assert await try_match_order_with_customer_sms(bot, db, settings, ver, o_att, SAMPLE_SMS) is None

        rid_small = await db.record_selcom_sms(
            {"trans_id": "503-SMALL100", "ref_id": "R2", "merchant": "70001264", "amount_tzs": 1000, "channel": "M-Pesa", "payer": "P"},
            "small",
        )
        assert await db.approve_selcom_sms_order_atomic(o_att["id"], rid_small, "503-SMALL100", admin_id=1) is None

        srv = SmsWebhookServer(bot, db, settings, ver)
        dummy_w = SimpleNamespace(get_extra_info=lambda k: ("127.0.0.1", 1234))
        assert srv._client_key({"x-forwarded-for": "1.2.3.4, 203.0.113.9"}, dummy_w) == "203.0.113.9"
        assert srv._client_key({"x-real-ip": "198.51.100.7", "x-forwarded-for": "1.2.3.4"}, dummy_w) == "1.2.3.4"
        assert srv._client_key({"x-real-ip": "198.51.100.7"}, dummy_w) == "198.51.100.7"
        public_w = SimpleNamespace(get_extra_info=lambda k: ("198.51.100.55", 9999))
        assert srv._client_key({"x-real-ip": "1.1.1.1", "x-forwarded-for": "2.2.2.2"}, public_w) == "198.51.100.55"
        db.close()

    asyncio.run(go())
