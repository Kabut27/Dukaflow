"""Automated tests for Wave 5: Support Quick-Replies, F14 Resend Cap, F5 Stuck Refund, F6 Stock Expiry."""
from __future__ import annotations

import asyncio
import time
from decimal import Decimal

from app.database import Database
from app.handlers.support import SUPPORT_QUICK_REPLIES
from app.redeem import RedeemCrypto


def _make_db(tmp_path) -> Database:
    return Database(str(tmp_path / "wave5.db"), RedeemCrypto("w" * 48))


def test_support_quick_replies_bilingual():
    assert len(SUPPORT_QUICK_REPLIES) >= 6
    for key, (lbl, sw_txt, en_txt) in SUPPORT_QUICK_REPLIES.items():
        assert lbl.strip() and sw_txt.strip() and en_txt.strip(), f"Empty quick reply: {key}"


def test_resend_cap_allows_5_then_blocks(tmp_path):
    async def go():
        db = _make_db(tmp_path)
        await db.upsert_user(10, "u10", "User 10")
        pid = await db.add_product("Plan", "Mpango", "d", "d", "3.00")
        await db.add_qr_texts_bulk(pid, ["LPA:1$s$rs1"], added_by=1)
        await db.adjust_wallet(10, Decimal("10.00"), "ADMIN", "seed")
        res = await db.purchase_with_wallet_atomic(10, 10, pid)
        assert res["ok"] is True
        oid = res["order"]["id"]

        for expected in range(1, 6):
            ok, cnt = await db.increment_order_resend(oid, 10, max_resends=5)
            assert ok is True and cnt == expected
        ok6, cnt6 = await db.increment_order_resend(oid, 10, max_resends=5)
        assert ok6 is False and cnt6 == 5
        # Another user cannot resend someone else's order
        ok_other, _ = await db.increment_order_resend(oid, 99, max_resends=5)
        assert ok_other is False
        db.close()

    asyncio.run(go())


def test_stuck_delivery_refund_frees_stock_and_credits_wallet(tmp_path):
    async def go():
        db = _make_db(tmp_path)
        await db.upsert_user(10, "u10", "User 10")
        pid = await db.add_product("Plan", "Mpango", "d", "d", "4.00")
        await db.add_qr_texts_bulk(pid, ["LPA:1$s$stk1"], added_by=1)
        o = await db.create_order(10, 10, pid, "BINANCE_PAY", 15)
        ful = await db.fulfill_order_atomic(o["id"], "PAY:STUCK1", "STUCK1", "BINANCE_PAY", "4.00")
        assert ful is not None and ful["order"]["status"] == "PAID"
        assert await db.count_available_stock(pid) == 0

        # Simulate blocked user -> refund & free stock
        rres = await db.refund_stuck_delivery_to_wallet_atomic(o["id"])
        assert rres is not None
        assert rres["freed_stock"] == 1
        assert rres["refund_usdt"] == Decimal("4.00")
        assert await db.get_wallet_balance_usdt(10) == Decimal("4.00")
        assert await db.count_available_stock(pid) == 1
        assert (await db.get_order(o["id"]))["status"] == "CANCELLED"

        # Replay must return None
        assert await db.refund_stuck_delivery_to_wallet_atomic(o["id"]) is None

        # Already-delivered order MUST NOT be refundable via stuck-delivery path
        o2 = await db.create_order(10, 10, pid, "BINANCE_PAY", 15)
        ful2 = await db.fulfill_order_atomic(o2["id"], "PAY:DELIV1", "DELIV1", "BINANCE_PAY", "4.00")
        await db.mark_stock_item_delivered(ful2["qr_item"]["id"])
        await db.mark_order_delivered(o2["id"])
        assert await db.refund_stuck_delivery_to_wallet_atomic(o2["id"]) is None
        db.close()

    asyncio.run(go())


def test_stock_expiry_guard_auto_disables_and_warns(tmp_path):
    async def go():
        db = _make_db(tmp_path)
        pid = await db.add_product("VPN 7d", "VPN 7d", "d", "d", "2.00")
        _, _, added_exp = await db.add_qr_texts_bulk(pid, ["CFG-OLD-1", "CFG-OLD-2"], added_by=1)
        _, _, added_soon = await db.add_qr_texts_bulk(pid, ["CFG-SOON-1"], added_by=1)
        await db.set_stock_batch_tag([x[0] for x in added_exp], "BatchOld")
        await db.set_stock_batch_tag([x[0] for x in added_soon], "BatchSoon")

        now = int(time.time())
        assert await db.set_batch_expiry("BatchOld", now - 60) == 2
        assert await db.set_batch_expiry("BatchSoon", now + 2 * 86400) == 1

        # Auto-disable expired batch
        disabled = await db.disable_expired_stock()
        assert len(disabled) == 1 and disabled[0]["batch_tag"] == "BatchOld" and disabled[0]["count"] == 2
        assert await db.count_available_stock(pid) == 1  # Only BatchSoon remains sellable

        # 3-day warning fires once, then respects 24h cooldown
        soon1 = await db.get_expiring_soon_stock(within_seconds=3 * 86400, cooldown_s=24 * 3600)
        assert len(soon1) == 1 and soon1[0]["batch_tag"] == "BatchSoon"
        soon2 = await db.get_expiring_soon_stock(within_seconds=3 * 86400, cooldown_s=24 * 3600)
        assert soon2 == []
        db.close()

    asyncio.run(go())
