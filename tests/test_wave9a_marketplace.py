"""Automated tests for Wave 9A: Multi-Vendor Marketplace (10% commission, approvals, payouts, kill-switch)."""
from __future__ import annotations

import asyncio
from decimal import Decimal

from app.database import Database
from app.redeem import RedeemCrypto


def _make_db(tmp_path) -> Database:
    return Database(str(tmp_path / "wave9a_mkt.db"), RedeemCrypto("v" * 48))


def test_marketplace_full_lifecycle_approval_10pct_commission_payout_and_killswitch(tmp_path):
    async def go():
        db = _make_db(tmp_path)
        await db.upsert_user(50, "vendor1", "Vendor One")
        await db.upsert_user(60, "buyer1", "Buyer One")

        # 1) Vendor applies -> PENDING
        v = await db.apply_vendor(50, "Juma Digital", "Accounts", "Quality accounts", "M-Pesa 0755111222", commission_pct=10)
        assert v is not None and v["status"] == "PENDING" and v["commission_pct"] == 10
        # Duplicate apply while pending blocked
        assert await db.apply_vendor(50, "Other", "X", "Y", "Z") is None

        # 2) Owner approves shop -> ACTIVE
        v_ok = await db.set_vendor_status(v["id"], "ACTIVE", admin_id=1)
        assert v_ok is not None and v_ok["status"] == "ACTIVE"

        # 3) Vendor adds product -> PENDING (hidden from customer shop until Owner approves)
        pid = await db.add_vendor_product(v["id"], "Netflix 30d", "Netflix 30d", "HD", "HD", "10.00", "Juma Digital", "CODE")
        await db.add_qr_texts_bulk(pid, ["ACC:user1:pass1", "ACC:user2:pass2"], added_by=50)
        public_ids_before = [p["id"] for p in await db.list_products(include_inactive=False)]
        assert pid not in public_ids_before

        # 4) Owner approves product -> visible in customer shop
        ap = await db.approve_vendor_product(pid, approve=True)
        assert ap is not None and ap["approval_status"] == "APPROVED" and ap["is_active"] == 1
        public_ids_after = [p["id"] for p in await db.list_products(include_inactive=False)]
        assert pid in public_ids_after

        # 5) Buyer purchases product ($10.00) -> 10% Owner commission ($1.00), 90% Vendor net ($9.00)
        o = await db.create_order(60, 60, pid, "BINANCE_PAY", 15)
        ful = await db.fulfill_order_atomic(o["id"], "PAY:VND1", "VND1", "BINANCE_PAY", "10.00")
        assert ful is not None and ful["order"]["status"] == "PAID"

        split = await db.credit_vendor_sale(o["id"])
        assert split is not None
        assert split["commission_pct"] == 10
        assert split["commission_usdt"] == Decimal("1.00")
        assert split["net_usdt"] == Decimal("9.00")
        assert split["new_balance_usdt"] == Decimal("9.00")
        # Idempotent: cannot credit twice
        assert await db.credit_vendor_sale(o["id"]) is None

        # 6) Vendor requests $5.00 payout -> balance drops to $4.00; if rejected -> refunds back to $9.00
        po1 = await db.request_vendor_payout(v["id"], Decimal("5.00"))
        assert po1 is not None and po1["status"] == "PENDING"
        assert (await db.get_vendor(v["id"]))["balance_units"] == 40000

        rej = await db.resolve_vendor_payout(po1["id"], approve=False, admin_id=1)
        assert rej is not None and rej["status"] == "REJECTED"
        assert (await db.get_vendor(v["id"]))["balance_units"] == 90000

        # Request $6.00 & Owner marks PAID -> balance stays $3.00
        po2 = await db.request_vendor_payout(v["id"], Decimal("6.00"))
        paid = await db.resolve_vendor_payout(po2["id"], approve=True, admin_id=1)
        assert paid is not None and paid["status"] == "PAID"
        assert (await db.get_vendor(v["id"]))["balance_units"] == 30000

        # 7) Kill-Switch: suspending vendor immediately hides their products from shop
        await db.set_vendor_status(v["id"], "SUSPENDED", admin_id=1)
        public_ids_sus = [p["id"] for p in await db.list_products(include_inactive=False)]
        assert pid not in public_ids_sus
        db.close()

    asyncio.run(go())
