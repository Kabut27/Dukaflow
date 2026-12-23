"""Regression tests for Wave 4: Marketplace Escrow, 10% Commission, Selcom SMS MANUAL & Approval Guards."""
from __future__ import annotations

import asyncio
from decimal import Decimal
from types import SimpleNamespace

from telegram.error import TelegramError

from app.database import Database
from app.handlers.vendor import handle_vendor_input
from app.keyboards import order_detail_kb
from app.redeem import RedeemCrypto
from tests.helpers import FakeBot, make_settings


def test_selcom_sms_manual_vendor_0pct_commission_and_approval_guards(tmp_path):
    async def go():
        db = Database(str(tmp_path / "w4_mkt.db"), RedeemCrypto("m" * 48))
        await db.upsert_user(50, "v1", "Vendor")
        await db.upsert_user(60, "b1", "Buyer")
        await db.upsert_user(70, "ref1", "Referrer")
        await db.set_referrer_if_new(60, 70)
        await db.set_setting("referral_pct", "10")
        await db.set_loyalty_tiers("5:5")

        v = await db.apply_vendor(50, "Studio", "Design", "Custom", "M-Pesa 0755", commission_pct=0)
        await db.set_vendor_status(v["id"], "ACTIVE", admin_id=1)

        pid = await db.add_vendor_product(v["id"], "Logo", "Logo", "HD", "HD", "10.00", "Studio", "MANUAL")
        db._conn.execute("UPDATE products SET is_active = 1 WHERE id = ?", (pid,))
        db._conn.commit()
        assert await db.create_order(60, 60, pid, "BINANCE_PAY", 15) is None
        await db.adjust_wallet(60, Decimal("20.00"), "ADMIN", "seed")
        w_blk = await db.purchase_with_wallet_atomic(60, 60, pid)
        assert w_blk["ok"] is False

        await db.approve_vendor_product(pid, approve=True)
        o_sms = await db.create_order(60, 60, pid, "SELCOM_LIPA", 60, default_tzs_rate=2700)
        assert o_sms is not None and o_sms["expected_amount_tzs"] == 27000
        rid = await db.record_selcom_sms(
            {"trans_id": "503-MANSMS01", "ref_id": "R1", "merchant": "70001264", "amount_tzs": 27000, "channel": "M-Pesa", "payer": "P"},
            "raw",
        )
        res = await db.approve_selcom_sms_order_atomic(o_sms["id"], rid, "503-MANSMS01", admin_id=0)
        assert res is not None and res["out_of_stock"] is False
        assert res["order"]["status"] == "PAID" and res["order"]["fulfillment_mode"] == "MANUAL"
        assert res["remaining_stock"] == 999

        await db.mark_vendor_order_delivered(o_sms["id"], 50, "Done")
        assert await db.release_vendor_escrow_atomic(o_sms["id"], buyer_user_id=60) is None

        sp = await db.credit_vendor_sale(o_sms["id"], default_tzs_rate=2700)
        assert sp is not None and sp["commission_pct"] == 0 and sp["net_usdt"] == Decimal("10.00")

        assert await db.credit_referral_commission(o_sms["id"]) is None
        assert await db.credit_loyalty_cashback(o_sms["id"]) is None

        kb = order_detail_kb(await db.get_order(o_sms["id"]), "sw")
        cbs = [b.callback_data for row in kb.inline_keyboard for b in row]
        assert f"vc:bad:{o_sms['id']}" in cbs and f"vc:ok:{o_sms['id']}" in cbs

        assert await db.dispute_vendor_manual_order(o_sms["id"], 60) is not None
        assert await db.mark_vendor_order_delivered(o_sms["id"], 50, "Tampered evidence") is None
        ref = await db.refund_disputed_vendor_order_atomic(o_sms["id"], default_tzs_rate=2700)
        assert ref is not None
        v_after = await db.get_vendor(v["id"])
        assert v_after["pending_units"] == 0 and v_after["total_sales_count"] == 0

        await db.set_vendor_status(v["id"], "SUSPENDED", admin_id=1)
        assert await db.create_order(60, 60, pid, "BINANCE_PAY", 15) is None
        db.close()

    asyncio.run(go())


def test_vendor_manual_delivery_failure_does_not_start_24h_escrow_and_profit_uses_commission(tmp_path):
    async def go():
        db = Database(str(tmp_path / "w4_dlv.db"), RedeemCrypto("d" * 48))
        await db.upsert_user(50, "v1", "Vendor")
        await db.upsert_user(60, "b1", "Buyer")
        v = await db.apply_vendor(50, "ShopX", "Services", "Desc", "M-Pesa 0755", commission_pct=10)
        await db.set_vendor_status(v["id"], "ACTIVE", admin_id=1)
        pid = await db.add_vendor_product(v["id"], "Svc", "Svc", "Desc", "Desc", "10.00", "ShopX", "MANUAL")
        await db.approve_vendor_product(pid, approve=True)

        o = await db.create_order(60, 60, pid, "BINANCE_PAY", 15)
        await db.fulfill_order_atomic(o["id"], "PAY:V4", "V4", "BINANCE_PAY", "10.00")
        await db.credit_vendor_sale(o["id"])

        rep = await db.get_profit_report()
        assert rep["today"]["rev_usdt"] == Decimal("1.00")

        class _FailBot(FakeBot):
            async def send_message(self, **kw):
                raise TelegramError("Forbidden: bot was blocked")

        settings = make_settings(admin_ids=(1,))
        ctx = SimpleNamespace(
            user_data={"await": {"type": "vnd_deliver", "order_id": o["id"], "vendor_id": v["id"]}},
            bot=_FailBot(),
            application=SimpleNamespace(bot_data={"db": db, "settings": settings}),
        )
        replies: list[str] = []
        msg = SimpleNamespace(
            text="Here is your service", caption=None, photo=[], document=None, video=None, voice=None,
            reply_text=lambda t, **kw: asyncio.sleep(0, result=replies.append(t)),
        )
        upd = SimpleNamespace(effective_user=SimpleNamespace(id=50), effective_message=msg)
        await handle_vendor_input(upd, ctx, {"type": "vnd_deliver", "order_id": o["id"], "vendor_id": v["id"]})
        o_after = await db.get_order(o["id"])
        assert o_after["vendor_delivered_at"] is None, "Escrow timer started despite failed delivery!"
        db.close()

    asyncio.run(go())
