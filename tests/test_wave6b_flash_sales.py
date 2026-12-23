"""Automated tests for Wave 6B: Scheduled Flash Sales (F9)."""
from __future__ import annotations

import asyncio
import time
from decimal import Decimal

from app.database import Database
from app.pricing import active_flash_pct, resolve_qty_pricing
from app.redeem import RedeemCrypto


def _make_db(tmp_path) -> Database:
    return Database(str(tmp_path / "wave6b_flash.db"), RedeemCrypto("f" * 48))


def test_pricing_best_of_vip_flash_bundle():
    # Flash 20% beats bundle 10% and VIP 15%
    r1 = resolve_qty_pricing("10.00", 5, vip_pct=15, bundle_tiers=[(3, 5), (5, 10)], flash_pct=20)
    assert r1.source == "FLASH" and r1.effective_pct == 20 and r1.unit_usdt == Decimal("8.00")

    # VIP 30% beats Flash 20%
    r2 = resolve_qty_pricing("10.00", 1, vip_pct=30, bundle_tiers=[(3, 5)], flash_pct=20)
    assert r2.source == "VIP" and r2.effective_pct == 30 and r2.unit_usdt == Decimal("7.00")

    # Bundle 25% beats Flash 15%
    r3 = resolve_qty_pricing("10.00", 5, vip_pct=0, bundle_tiers=[(5, 25)], flash_pct=15)
    assert r3.source == "BUNDLE" and r3.effective_pct == 25 and r3.unit_usdt == Decimal("7.50")


def test_flash_sale_schedule_windows_and_scopes():
    now = 1_800_000_000
    cfg_all = {"active": True, "pct": 20, "start_ts": now - 60, "end_ts": now + 3600, "scope": "ALL"}
    assert active_flash_pct(cfg_all, product_id=1, category="Global", now_ts=now) == 20
    # Future scheduled -> 0
    assert active_flash_pct(cfg_all, product_id=1, category="Global", now_ts=now - 120) == 0
    # Expired -> 0
    assert active_flash_pct(cfg_all, product_id=1, category="Global", now_ts=now + 3600) == 0

    cfg_cat = {"active": True, "pct": 15, "start_ts": now - 60, "end_ts": now + 3600, "scope": "CAT:VPN"}
    assert active_flash_pct(cfg_cat, product_id=1, category="vpn", now_ts=now) == 15
    assert active_flash_pct(cfg_cat, product_id=1, category="Global", now_ts=now) == 0

    cfg_prod = {"active": True, "pct": 25, "start_ts": now - 60, "end_ts": now + 3600, "scope": "PROD:42"}
    assert active_flash_pct(cfg_prod, product_id=42, category="Global", now_ts=now) == 25
    assert active_flash_pct(cfg_prod, product_id=7, category="Global", now_ts=now) == 0


def test_flash_sale_end_to_end_order_wallet_and_auto_revert(tmp_path):
    async def go():
        db = _make_db(tmp_path)
        await db.upsert_user(10, "u10", "Buyer")
        pid = await db.add_product("Global 30d", "Global 30d", "d", "d", "10.00", category="Global")
        await db.add_qr_texts_bulk(pid, ["LPA:1$s$f1", "LPA:1$s$f2", "LPA:1$s$f3"], added_by=1)

        now = int(time.time())
        await db.set_flash_sale({
            "active": True, "pct": 20, "start_ts": now - 60, "end_ts": now + 3600, "scope": "ALL", "title": "Flash -20%"
        })

        # 1) Binance Pay order gets -20% ($8.00)
        o_bp = await db.create_order(10, 10, pid, "BINANCE_PAY", 15)
        assert o_bp["expected_amount"] == "8.00"

        # 2) Selcom TZS order also gets -20% (8.00 * 2700 = 21,600 TZS)
        o_sel = await db.create_order(10, 10, pid, "SELCOM_LIPA", 60, default_tzs_rate=2700)
        assert o_sel["expected_amount_tzs"] == 21600

        # 3) Wallet purchase gets -20% ($8.00)
        await db.adjust_wallet(10, Decimal("20.00"), "ADMIN", "seed")
        wres = await db.purchase_with_wallet_atomic(10, 10, pid)
        assert wres["ok"] is True and wres["order"]["expected_amount"] == "8.00"
        assert await db.get_wallet_balance_usdt(10) == Decimal("12.00")

        # 4) Once expired, prices automatically revert to $10.00
        await db.set_flash_sale({
            "active": True, "pct": 20, "start_ts": now - 7200, "end_ts": now - 60, "scope": "ALL", "title": "Old"
        })
        o_after = await db.create_order(10, 10, pid, "BINANCE_PAY", 15)
        assert o_after["expected_amount"] == "10.00"
        db.close()

    asyncio.run(go())
