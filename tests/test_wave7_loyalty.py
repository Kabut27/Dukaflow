"""Automated tests for Wave 7: Loyalty Tiers & Auto-Cashback (F10)."""
from __future__ import annotations

import asyncio
import time
from decimal import Decimal

from app.database import Database
from app.pricing import parse_loyalty_tiers, resolve_loyalty_tier
from app.redeem import RedeemCrypto


def _make_db(tmp_path) -> Database:
    return Database(str(tmp_path / "wave7_loyalty.db"), RedeemCrypto("l" * 48))


def test_loyalty_tier_parsing_and_progression():
    tiers = parse_loyalty_tiers("15:2, 50:4, 100:6, 999:99")  # 99% exceeds 15% cap -> ignored
    assert tiers == [(Decimal("15.00"), 2), (Decimal("50.00"), 4), (Decimal("100.00"), 6)]

    r0 = resolve_loyalty_tier(Decimal("10.00"), tiers)
    assert r0["tier_name"] == "Member" and r0["cashback_pct"] == 0 and r0["remaining_usdt"] == Decimal("5.00")

    r1 = resolve_loyalty_tier(Decimal("20.00"), tiers)
    assert r1["tier_name"] == "Bronze" and r1["cashback_pct"] == 2 and r1["remaining_usdt"] == Decimal("30.00")

    r2 = resolve_loyalty_tier(Decimal("55.00"), tiers)
    assert r2["tier_name"] == "Silver" and r2["cashback_pct"] == 4 and r2["remaining_usdt"] == Decimal("45.00")

    r3 = resolve_loyalty_tier(Decimal("120.00"), tiers)
    assert r3["tier_name"] == "Gold" and r3["cashback_pct"] == 6 and r3["next_spend"] is None


def test_loyalty_cashback_credit_idempotent_and_excludes_wallet_and_old_orders(tmp_path):
    async def go():
        db = _make_db(tmp_path)
        await db.upsert_user(10, "u10", "Loyal Buyer")
        pid = await db.add_product("Global 30d", "Global 30d", "d", "d", "20.00")
        await db.add_qr_texts_bulk(pid, ["LPA:1$s$l1", "LPA:1$s$l2", "LPA:1$s$l3"], added_by=1)

        # 1) Historical order paid BEFORE Loyalty was enabled -> not picked up by retroactive sweep
        o_old = await db.create_order(10, 10, pid, "BINANCE_PAY", 15)
        await db.fulfill_order_atomic(o_old["id"], "PAY:OLD1", "OLD1", "BINANCE_PAY", "20.00")
        # Push old order's paid_at back 1 hour
        db._conn.execute("UPDATE orders SET paid_at = ? WHERE id = ?", (int(time.time()) - 3600, o_old["id"]))
        db._conn.commit()

        # Enable Loyalty now ($15->2%, $50->4%, $100->6%)
        saved = await db.set_loyalty_tiers("15:2,50:4,100:6")
        assert len(saved) == 3
        assert await db.get_uncredited_cashback_orders() == []

        # 2) New Binance Pay $20 order -> lifetime spend is $40 (Bronze 2% -> +$0.40 cashback)
        o_new = await db.create_order(10, 10, pid, "BINANCE_PAY", 15)
        await db.fulfill_order_atomic(o_new["id"], "PAY:NEW1", "NEW1", "BINANCE_PAY", "20.00")
        cb1 = await db.credit_loyalty_cashback(o_new["id"])
        assert cb1 is not None
        assert cb1["tier_name"] == "Bronze" and cb1["pct"] == 2
        assert cb1["cashback_usdt"] == Decimal("0.40")
        assert await db.get_wallet_balance_usdt(10) == Decimal("0.40")

        # Double-call must be idempotent (None)
        assert await db.credit_loyalty_cashback(o_new["id"]) is None

        # 3) Wallet order must NOT earn cashback (anti-loop)
        await db.adjust_wallet(10, Decimal("25.00"), "ADMIN", "seed")
        wres = await db.purchase_with_wallet_atomic(10, 10, pid)
        assert wres["ok"] is True
        assert await db.credit_loyalty_cashback(wres["order"]["id"]) is None

        # Check summary & customer status (spend now $60 -> Silver 4%)
        st = await db.get_user_loyalty_status(10)
        assert st["enabled"] is True and st["tier_name"] == "Silver" and st["cashback_pct"] == 4
        lsum = await db.get_loyalty_summary()
        assert lsum["enabled"] is True and lsum["total_cashback_usdt"] == Decimal("0.40")
        db.close()

    asyncio.run(go())
