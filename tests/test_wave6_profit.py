"""Automated tests for Wave 6A: Supplier Batch Cost Price, COGS & Profit Margin Report (F7)."""
from __future__ import annotations

import asyncio
from decimal import Decimal

import pytest

from app.database import Database
from app.redeem import RedeemCrypto


def _make_db(tmp_path) -> Database:
    return Database(str(tmp_path / "wave6_profit.db"), RedeemCrypto("p" * 48))


def test_batch_cost_and_profit_margin_multi_qty_selcom_and_redeem(tmp_path):
    async def go():
        db = _make_db(tmp_path)
        await db.upsert_user(10, "u10", "Buyer")
        await db.upsert_user(11, "u11", "GiftUser")
        pid = await db.add_product("eSIM 7d", "eSIM 7d", "d", "d", "5.00")
        _, _, items = await db.add_qr_texts_bulk(
            pid,
            ["LPA:1$s$p1", "LPA:1$s$p2", "LPA:1$s$p3", "LPA:1$s$p4", "LPA:1$s$p5"],
            added_by=1,
        )
        await db.set_stock_batch_tag([x[0] for x in items], "SupA-Nov")
        # Set unit cost = $2.00 across all 5 items ($10.00 total stock capital)
        assert await db.set_batch_cost("SupA-Nov", "2.00") == 5

        # 1) Multi-qty Wallet order (qty=2 -> $10.00 revenue, $4.00 COGS -> $6.00 profit)
        await db.adjust_wallet(10, Decimal("20.00"), "ADMIN", "seed")
        wres = await db.purchase_with_wallet_atomic(10, 10, pid, quantity=2)
        assert wres["ok"] is True

        # 2) Selcom order (qty=1 -> 13,500 TZS @ rate 2700 = $5.00 revenue, $2.00 COGS -> $3.00 profit)
        o_sel = await db.create_order(10, 10, pid, "SELCOM_LIPA", 60, default_tzs_rate=2700)
        assert await db.submit_payment_proof(o_sel["id"], 10, "pf1", unique_id="pu1") == "ok"
        assert await db.approve_manual_order_atomic(o_sel["id"], admin_id=1, allow_self=True) is not None

        # 3) Free Redeem claim (1 item -> $0 revenue, $2.00 Gift COGS)
        code_plain = await db.get_redeem_code_plain(items[3][0])
        assert code_plain is not None
        from app.redeem import normalize_code
        h = db.redeem.hash_code(normalize_code(code_plain))
        assert await db.redeem_claim(h, 11, 11) is not None

        # 1 unsold item remains -> $2.00 inventory capital
        rep = await db.get_profit_report(default_tzs_rate=2700)
        td = rep["today"]
        assert td["paid_orders"] == 2
        assert td["costed_orders"] == 2
        assert td["rev_usdt"] == Decimal("15.00")
        assert td["cogs_usdt"] == Decimal("6.00")
        assert td["profit_usdt"] == Decimal("9.00")
        assert td["margin_pct"] == Decimal("60.0")
        assert td["gift_cogs_usdt"] == Decimal("2.00")
        assert rep["inventory_cost_usdt"] == Decimal("2.00")

        # Invalid negative cost rejected
        with pytest.raises(ValueError):
            await db.set_batch_cost("SupA-Nov", "-1.00")
        db.close()

    asyncio.run(go())
