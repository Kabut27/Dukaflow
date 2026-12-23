"""Regression tests for Audit Wave 2 (High-Priority Reliability, Pagination, Profit, 2FA & Webhook Fixes)."""
from __future__ import annotations

import asyncio
import time
from decimal import Decimal
from types import SimpleNamespace

from telegram.error import BadRequest

from app.config import encrypt_secret
from app.database import Database
from app.handlers.setup import handle_setup_input
from app.handlers.totp_admin import handle_tfa_input
from app.handlers.vendor import handle_vendor_input
from app.keyboards import admin_stock_list_kb, categories_kb, category_key
from app.redeem import RedeemCrypto
from app.totp import generate_totp_secret
from tests.helpers import FakeBinance, FakeBot, make_settings, seed


def test_deleted_msg_2fa_fallback_and_corrupt_totp_message(tmp_path):
    async def go():
        sec_k = "s" * 48
        db = Database(str(tmp_path / "w2_tfa.db"), RedeemCrypto(sec_k))
        totp_s = generate_totp_secret()
        await db.set_setting("cfg:owner_totp_secret", "ENC:" + encrypt_secret(totp_s, sec_k))
        settings = make_settings(admin_ids=(1,), redeem_secret=sec_k)
        bot = FakeBot()
        ctx = SimpleNamespace(
            user_data={"admin_state": {"action": "cfg_edit", "field": "binance_api_key"}},
            bot=bot,
            application=SimpleNamespace(bot_data={"db": db, "settings": settings, "binance": FakeBinance()}),
        )

        class _DelMsg:
            chat_id = 1
            text = "my_very_secret_binance_key_12345"
            chat = SimpleNamespace(id=1, type="private")
            deleted = False
            async def delete(self):
                self.deleted = True
            async def reply_text(self, *a, **k):
                if self.deleted:
                    raise BadRequest("Message to be replied not found")

        m = _DelMsg()
        await handle_setup_input(
            SimpleNamespace(effective_user=SimpleNamespace(id=1), effective_message=m),
            ctx,
            {"action": "cfg_edit", "field": "binance_api_key"},
        )
        assert m.deleted is True
        assert any("2FA" in s.get("text", "") for s in bot.sent)

        # Corrupt TOTP shows fail-closed message instead of "not enabled"
        await db.set_setting("cfg:owner_totp_secret", "ENC:broken_cipher")
        replies = []
        m2 = SimpleNamespace(text="123456", reply_text=lambda t, **k: asyncio.sleep(0, result=replies.append(t)))
        ctx.user_data["tfa_await"] = {"mode": "unlock"}
        await handle_tfa_input(SimpleNamespace(effective_user=SimpleNamespace(id=1), effective_message=m2), ctx)
        assert any("fail-closed" in r for r in replies)
        db.close()

    asyncio.run(go())


def test_pagination_caps_categories_and_admin_stock_below_telegram_limit():
    cats = [(f"Shop {i}", i) for i in range(120)]
    kb_c = categories_kb(cats, "en", page=0)
    btns_c = [b for row in kb_c.inline_keyboard for b in row]
    assert len(btns_c) < 30
    assert any(b.callback_data == f"m:cat:{category_key('Shop 0')}" for b in btns_c)
    assert any(b.callback_data == "m:catp:1" for b in btns_c)

    prods = [{"id": i, "name_en": f"Prod {i}", "stock_count": 5} for i in range(1, 130)]
    kb_s = admin_stock_list_kb(prods, page=0)
    btns_s = [b for row in kb_s.inline_keyboard for b in row]
    assert len(btns_s) < 30
    assert any(b.callback_data == "a:stock:p:1" for b in btns_s)


def test_suspended_vendor_cannot_deliver_and_reseller_gets_flash_and_profit_counts_commission(tmp_path):
    async def go():
        db = Database(str(tmp_path / "w2_mkt.db"), RedeemCrypto("m" * 48))
        await db.upsert_user(50, "v1", "Vendor")
        await db.upsert_user(60, "b1", "Buyer")
        v = await db.apply_vendor(50, "ShopY", "Svc", "D", "M-Pesa", commission_pct=10)
        await db.set_vendor_status(v["id"], "ACTIVE", admin_id=1)
        vpid = await db.add_vendor_product(v["id"], "Svc", "Svc", "D", "D", "20.00", "ShopY", "MANUAL")
        await db.approve_vendor_product(vpid, approve=True)

        o = await db.create_order(60, 60, vpid, "BINANCE_PAY", 15)
        await db.fulfill_order_atomic(o["id"], "PAY:M2", "M2", "BINANCE_PAY", "20.00")
        await db.credit_vendor_sale(o["id"])

        # Profit report includes vendor 10% commission ($2.00) in profit_usdt
        rep = await db.get_profit_report()
        assert rep["today"]["profit_usdt"] == Decimal("2.00")

        # Suspend vendor -> vnd_deliver MUST refuse without sending to buyer!
        await db.set_vendor_status(v["id"], "SUSPENDED", admin_id=1)
        bot = FakeBot()
        settings = make_settings(admin_ids=(1,))
        ctx = SimpleNamespace(
            user_data={"await": {"type": "vnd_deliver", "order_id": o["id"], "vendor_id": v["id"]}},
            bot=bot,
            application=SimpleNamespace(bot_data={"db": db, "settings": settings}),
        )
        msg = SimpleNamespace(text="Fake delivery", caption=None, photo=[], document=None, video=None, voice=None)
        await handle_vendor_input(SimpleNamespace(effective_user=SimpleNamespace(id=50), effective_message=msg), ctx, ctx.user_data["await"])
        assert bot.sent == []
        assert (await db.get_order(o["id"]))["vendor_delivered_at"] is None

        # Reseller gets better of Flash Sale (-30%) vs VIP (-15%)
        pid = await seed(db, 5, price="10.00")
        now = int(time.time())
        await db.set_flash_sale({"active": True, "pct": 30, "start_ts": now - 60, "end_ts": now + 3600, "scope": "ALL", "title": "F30"})
        await db.set_user_reseller_discount(10, 15)
        await db.adjust_wallet(10, Decimal("50.00"), "ADMIN", "seed")
        rres = await db.reseller_bulk_purchase_atomic(10, 10, pid, 2)
        assert rres["ok"] is True and rres["order"]["expected_amount"] == "14.00"  # 2 * 10 * 0.70

        # request_new_proof clears old customer_sms_text & LIKE wildcard underscore does not collide
        o_s1 = await db.create_order(10, 10, pid, "SELCOM_LIPA", 60, default_tzs_rate=2700)
        assert await db.save_order_customer_sms(o_s1["id"], 10, "Selcom Pay TransID 503XAAA111 Ref 1") == "ok"
        assert await db.is_selcom_trans_id_used("503_AAA111") is False  # '_' in query is literal, not wildcard
        assert await db.is_selcom_trans_id_used("503XAAA111") is True
        await db.request_new_proof(o_s1["id"], admin_id=1)
        assert (await db.get_order(o_s1["id"]))["customer_sms_text"] is None

        # Underpaid credit clears unmatched_deposits
        o_u = await db.create_order(10, 10, pid, "BINANCE_PAY", 15)
        await db.record_and_claim_unmatched_alert("PAY:UP1", "UP1", "BINANCE_PAY", "2.00", "S", 0, 0)
        assert len(await db.list_unmatched_deposits()) == 1
        assert await db.credit_wallet_from_underpaid_tx(o_u["id"], "PAY:UP1", "UP1", "BINANCE_PAY", Decimal("2.00")) is not None
        assert await db.list_unmatched_deposits() == []
        db.close()

    asyncio.run(go())
