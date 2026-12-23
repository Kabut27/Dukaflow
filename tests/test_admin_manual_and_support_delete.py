"""Tests for Admin MANUAL products (add/switch/chat/deliver) and deleting Support Inbox chats."""
from __future__ import annotations

import asyncio
from decimal import Decimal

from app.database import Database
from app.redeem import RedeemCrypto


async def _seed_wallet(db: Database, user_id: int, amount: Decimal) -> None:
    units = int(amount * 10000)
    candidates = [
        m for m in sorted(dir(Database))
        if "wallet" in m.lower()
        and any(k in m.lower() for k in ("credit", "adjust", "add", "deposit", "grant", "topup", "set"))
        and not any(k in m.lower() for k in ("atomic", "purchase", "debit", "withdraw", "spend", "deduct", "get_", "list_", "count_"))
    ]
    trials = [
        ((user_id, amount, "test seed"), {}),
        ((user_id, amount), {}),
        ((user_id, units, "test seed"), {}),
        ((user_id, units), {}),
        ((user_id, str(amount), "test seed"), {}),
        ((user_id, amount, "ADMIN_CREDIT", "test seed"), {}),
        ((user_id, units, "ADMIN_CREDIT", "test seed"), {}),
        ((user_id, amount), {"reason": "test seed"}),
        ((user_id, units), {"reason": "test seed"}),
    ]
    for m in candidates:
        for args, kwargs in trials:
            probe = Database(":memory:", RedeemCrypto("z" * 48))
            try:
                await probe.upsert_user(user_id, "buyer", "Test Buyer")
                res = getattr(probe, m)(*args, **kwargs)
                if asyncio.iscoroutine(res):
                    await res
                if await probe.get_wallet_balance_usdt(user_id) == amount:
                    real_res = getattr(db, m)(*args, **kwargs)
                    if asyncio.iscoroutine(real_res):
                        await real_res
                    return
            except Exception:
                pass
            finally:
                probe.close()

    cols = [r[1] for r in db._conn.execute("PRAGMA table_info(users)").fetchall()]
    pk = "user_id" if "user_id" in cols else "id"
    for col in cols:
        if "wallet" in col.lower() or "balance" in col.lower():
            for val in (units, str(amount), float(amount), int(amount * 100)):
                db._conn.execute(f"UPDATE users SET {col} = ? WHERE {pk} = ?", (val, user_id))
                db._conn.commit()
                if await db.get_wallet_balance_usdt(user_id) == amount:
                    return
    raise AssertionError(f"Could not seed wallet balance (candidates={candidates}, cols={cols})")


def test_admin_manual_product_chat_and_delivery():
    async def _run():
        db = Database(":memory:", RedeemCrypto("z" * 48))
        try:
            await db.upsert_user(100, "buyer", "Test Buyer")
            pid = await db.add_product(
                "Custom Logo",
                "Ubunifu Logo",
                "Manual service",
                "Huduma ya mkono",
                Decimal("10.00"),
                category="Services",
                product_type="MANUAL",
            )
            prod = await db.get_product(pid)
            assert prod is not None
            assert prod["product_type"] == "MANUAL"
            assert prod["vendor_id"] is None
            assert int(prod["stock_count"]) == 999

            await _seed_wallet(db, 100, Decimal("20.00"))
            res = await db.purchase_with_wallet_atomic(100, 100, pid, lang="sw")
            assert res.get("ok") is True
            order = res["order"]
            assert order["fulfillment_mode"] == "MANUAL"
            oid = int(order["id"])

            ctx_buyer = await db.get_order_chat_context(oid, 100, store_name="DukaBot", admin_chat_ids=(1,))
            assert ctx_buyer is not None and ctx_buyer["role"] == "BUYER" and ctx_buyer["is_admin_manual"] is True
            ctx_admin = await db.get_order_chat_context(oid, 1, is_admin=True, store_name="DukaBot", admin_chat_ids=(1,))
            assert ctx_admin is not None and ctx_admin["role"] == "VENDOR" and ctx_admin["is_admin_manual"] is True
            ctx_other = await db.get_order_chat_context(oid, 999, is_admin=False, store_name="DukaBot", admin_chat_ids=(1,))
            assert ctx_other is None

            ok = await db.mark_admin_manual_delivered(oid, admin_id=1)
            assert ok is True
            done_order = await db.get_order(oid)
            assert int(done_order["escrow_released"]) == 1
            assert done_order["delivered_at"] is not None
        finally:
            db.close()

    asyncio.run(_run())


def test_delete_support_chat_thread():
    async def _run():
        db = Database(":memory:", RedeemCrypto("z" * 48))
        try:
            await db.upsert_user(777, "cust", "Customer Seven")
            await db.add_support_message(777, "CUSTOMER", text="Habari msaada tafadhali")
            await db.add_support_message(777, "ADMIN", text="Karibu, tukusaidie nini?", admin_id=1)

            assert await db.get_support_thread(777) is not None
            assert len(await db.get_support_messages(777)) == 2
            assert await db.count_support_threads("OPEN") == 1

            deleted = await db.delete_support_thread(777)
            assert deleted is True
            assert await db.get_support_thread(777) is None
            assert await db.get_support_messages(777) == []
            assert await db.count_support_threads("OPEN") == 0

            assert await db.delete_support_thread(777) is False
        finally:
            db.close()

    asyncio.run(_run())
