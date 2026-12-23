"""Automated tests for Wave 9B: Manual Vendor Delivery (all 4 payment flows), 24h Escrow, Dispute & Ledger."""
from __future__ import annotations

import asyncio
import time
from decimal import Decimal

from app.database import Database
from app.redeem import RedeemCrypto


def _make_db(tmp_path) -> Database:
    return Database(str(tmp_path / "wave9b_man.db"), RedeemCrypto("m" * 48))


def test_manual_delivery_all_payment_flows_escrow_dispute_and_ledger(tmp_path):
    async def go():
        db = _make_db(tmp_path)
        await db.upsert_user(70, "vnd_man", "Service Vendor")
        await db.upsert_user(80, "buyer_man", "Service Buyer")

        v = await db.apply_vendor(70, "Design Studio", "Design", "Custom work", "M-Pesa 0755999888", commission_pct=10)
        await db.set_vendor_status(v["id"], "ACTIVE", admin_id=1)
        pid = await db.add_vendor_product(v["id"], "Logo Pack", "Logo Pack", "2 logos", "2 logos", "10.00", "Design Studio", "MANUAL")
        await db.approve_vendor_product(pid, approve=True)

        # Product shows as sellable without pre-loaded qr_stock
        prod = await db.get_product(pid)
        assert prod is not None and int(prod["stock_count"]) == 999

        # 1) Binance Pay -> PAID + MANUAL -> 90% ($9.00) in pending_units -> buyer confirms -> balance_units
        o1 = await db.create_order(80, 80, pid, "BINANCE_PAY", 15)
        f1 = await db.fulfill_order_atomic(o1["id"], "PAY:MAN1", "MAN1", "BINANCE_PAY", "10.00")
        assert f1 is not None and f1["out_of_stock"] is False and f1["order"]["status"] == "PAID"
        assert f1["order"]["fulfillment_mode"] == "MANUAL"
        sp1 = await db.credit_vendor_sale(o1["id"])
        assert sp1 is not None and sp1["fulfillment_mode"] == "MANUAL"
        assert sp1["new_pending_usdt"] == Decimal("9.00") and sp1["new_balance_usdt"] == Decimal("0.00")

        assert await db.mark_vendor_order_delivered(o1["id"], 70, "Hii hapa logo yako ya HD") is not None
        rel1 = await db.release_vendor_escrow_atomic(o1["id"], buyer_user_id=80)
        assert rel1 is not None and rel1["released_usdt"] == Decimal("9.00")
        v1 = await db.get_vendor(v["id"])
        assert v1["pending_units"] == 0 and v1["balance_units"] == 90000
        assert await db.release_vendor_escrow_atomic(o1["id"], buyer_user_id=80) is None  # idempotent

        # 2) Selcom Manual -> PAID + MANUAL -> 24h timeout auto-releases escrow
        o2 = await db.create_order(80, 80, pid, "SELCOM_LIPA", 60, default_tzs_rate=2700)
        assert await db.submit_payment_proof(o2["id"], 80, "pf_man", unique_id="pu_man") == "ok"
        a2 = await db.approve_manual_order_atomic(o2["id"], admin_id=1, allow_self=True)
        assert a2 is not None and a2["out_of_stock"] is False and a2["order"]["status"] == "PAID"
        assert a2["order"]["fulfillment_mode"] == "MANUAL"
        await db.credit_vendor_sale(o2["id"])
        await db.mark_vendor_order_delivered(o2["id"], 70, "Delivered earlier")
        db._conn.execute("UPDATE orders SET vendor_delivered_at = ? WHERE id = ?", (int(time.time()) - 90000, o2["id"]))
        db._conn.commit()
        due = await db.get_expired_manual_escrow_orders(age_seconds=86400)
        assert any(int(x["id"]) == int(o2["id"]) for x in due)
        rel2 = await db.release_vendor_escrow_atomic(o2["id"], buyer_user_id=None)
        assert rel2 is not None and rel2["released_usdt"] == Decimal("9.00")

        # 3) Wallet purchase -> PAID + MANUAL -> Buyer disputes -> 24h auto-release paused -> Owner refunds buyer Wallet
        await db.adjust_wallet(80, Decimal("15.00"), "ADMIN", "seed")
        w3 = await db.purchase_with_wallet_atomic(80, 80, pid)
        assert w3["ok"] is True and w3["order"]["status"] == "PAID" and w3["order"]["fulfillment_mode"] == "MANUAL"
        o3_id = w3["order"]["id"]
        await db.credit_vendor_sale(o3_id)
        await db.mark_vendor_order_delivered(o3_id, 70, "Wrong file")
        assert await db.dispute_vendor_manual_order(o3_id, 80) is not None
        # Push delivery time >24h -> must NOT be auto-released while disputed
        db._conn.execute("UPDATE orders SET vendor_delivered_at = ? WHERE id = ?", (int(time.time()) - 90000, o3_id))
        db._conn.commit()
        assert all(int(x["id"]) != int(o3_id) for x in await db.get_expired_manual_escrow_orders(age_seconds=86400))

        # Owner refunds disputed order to buyer Wallet
        ref3 = await db.refund_disputed_vendor_order_atomic(o3_id)
        assert ref3 is not None and ref3["refund_usdt"] == Decimal("10.00")
        assert await db.get_wallet_balance_usdt(80) == Decimal("15.00")
        v3 = await db.get_vendor(v["id"])
        assert v3["pending_units"] == 0 and v3["balance_units"] == 180000

        # 4) F2 Ledger Integrity stays 100% clean (0 issues)
        recon = await db.get_ledger_integrity()
        assert recon["ok"] is True and recon["issues"] == 0
        db.close()

    asyncio.run(go())
