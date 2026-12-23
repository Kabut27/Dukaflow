"""Tests for suspending and permanently deleting a vendor."""
from __future__ import annotations

import asyncio

from app.database import Database
from app.redeem import RedeemCrypto


def test_vendor_suspend_deactivates_products_and_delete_cleans_shop(tmp_path):
    async def go():
        db = Database(str(tmp_path / "vnd_sd.db"), RedeemCrypto("s" * 48))
        await db.upsert_user(77, "vnd_u", "Vendor User")
        v = await db.apply_vendor(77, "Kibubu Shop", "VPN", "Fast", "M-Pesa 0755", commission_pct=10)
        await db.set_vendor_status(v["id"], "ACTIVE", admin_id=1)

        pid = await db.add_vendor_product(v["id"], "Plan A", "Plan A", "Desc", "Desc", "5.00", "Kibubu Shop", "CODE")
        await db.add_qr_texts_bulk(pid, ["CODE-1", "CODE-2"], added_by=77)
        await db.approve_vendor_product(pid, approve=True)
        assert (await db.get_product(pid))["is_active"] == 1

        st_v = await db.set_vendor_status(v["id"], "SUSPENDED", admin_id=1)
        assert isinstance(st_v, dict) and st_v["status"] == "SUSPENDED"
        assert (await db.get_vendor(v["id"]))["status"] == "SUSPENDED"
        assert (await db.get_product(pid))["is_active"] == 0

        removed = await db.delete_vendor_permanent(v["id"])
        assert removed is not None and removed["shop_name"] == "Kibubu Shop"
        assert await db.get_vendor(v["id"]) is None
        assert await db.get_product(pid) is None
        assert await db.get_vendor_by_user(77) is None
        db.close()

    asyncio.run(go())


def test_delete_vendor_with_orders_soft_deletes_products(tmp_path):
    async def go():
        db = Database(str(tmp_path / "vnd_del_ord.db"), RedeemCrypto("s" * 48))
        await db.upsert_user(77, "vu", "Vendor")
        await db.upsert_user(88, "buyer", "Buyer")
        v = await db.apply_vendor(77, "Shop", "VPN", "d", "M-Pesa", commission_pct=10)
        await db.set_vendor_status(v["id"], "ACTIVE", admin_id=1)
        pid = await db.add_vendor_product(v["id"], "A", "A", "d", "d", "5.00", "Shop", "CODE")
        await db.add_qr_texts_bulk(pid, ["C1", "C2"], added_by=77)
        await db.approve_vendor_product(pid, approve=True)
        await db.create_order(88, 88, pid, "BINANCE_PAY", 15)
        removed = await db.delete_vendor_permanent(v["id"])
        assert removed is not None
        assert await db.get_vendor(v["id"]) is None
        db.close()

    asyncio.run(go())
