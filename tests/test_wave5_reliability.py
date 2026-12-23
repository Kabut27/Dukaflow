"""Regression tests for Wave 5: RetryAfter(timedelta), Bulk/Coupon Lock inputs, SQLite chunking, Migration & Binance API."""
from __future__ import annotations

import asyncio
import sqlite3
import time
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from telegram.error import RetryAfter

from app.binance_api import BinanceAPIError, BinanceClient, IncomingTx
from app.database import Database
from app.guards import send_with_retry
from app.handlers.admin import admin_input_handler
from app.handlers.ban import ban_cmd
from app.keyboards import admin_pending_kb
from app.redeem import RedeemCrypto
from app.verifier import PaymentVerifier
from tests.helpers import FakeBinance, FakeBot, make_settings, seed


def test_retry_after_timedelta_and_bulk_coupon_country_lock_inputs(tmp_path):
    async def go():
        # 1) send_with_retry handles PTB 22.x RetryAfter(timedelta)
        calls = {"n": 0}
        class _TdRetryAfter(RetryAfter):
            @property
            def retry_after(self):
                return timedelta(milliseconds=10)

        async def _flaky():
            calls["n"] += 1
            if calls["n"] == 1:
                raise _TdRetryAfter(1)
            return "ok"
        assert await send_with_retry(_flaky, attempts=2) == "ok" and calls["n"] == 2

        # 2) Bulk & Promo Country Lock text inputs work inside admin_input_handler
        db = Database(str(tmp_path / "w5_geo.db"), RedeemCrypto("g" * 48))
        pid = await seed(db, 2)
        cid = await db.create_coupon("TZ10", "PERCENT", Decimal("10"))
        settings = make_settings(admin_ids=(1,))
        bot = FakeBot()
        ver = PaymentVerifier(db, FakeBinance(), settings)
        ctx = SimpleNamespace(
            user_data={"admin_state": {"action": "edit_all_country_lock", "target_id": 0}},
            bot=bot,
            application=SimpleNamespace(bot_data={"db": db, "settings": settings, "verifier": ver}),
        )
        replies: list[str] = []
        msg = SimpleNamespace(
            text="+255", photo=[], document=None, caption=None,
            reply_text=lambda t, **kw: asyncio.sleep(0, result=replies.append(t)),
        )
        upd = SimpleNamespace(
            effective_user=SimpleNamespace(id=1, username="own", full_name="Owner"),
            effective_message=msg,
            effective_chat=SimpleNamespace(id=1, type="private"),
        )
        await admin_input_handler(upd, ctx)
        assert (await db.get_product(pid))["allowed_country_prefixes"] == "+255"
        assert "admin_state" not in ctx.user_data

        ctx.user_data["admin_state"] = {"action": "edit_cp_country_block", "target_id": cid}
        msg.text = "+254"
        await admin_input_handler(upd, ctx)
        assert (await db.get_coupon_by_id(cid))["allowed_country_prefixes"] == "!+254"

        # 3) /ban --123 does not crash with ValueError
        ctx.args = ["--123"]
        msg.text = "/ban --123"
        await ban_cmd(upd, ctx)
        assert any("Tumia:" in r for r in replies)
        db.close()

    asyncio.run(go())


def test_old_migration_keeps_vendor_columns_and_ledger_clean(tmp_path):
    path = str(tmp_path / "legacy_v2.db")
    c = sqlite3.connect(path)
    c.executescript("""
        CREATE TABLE users (user_id INTEGER PRIMARY KEY, username TEXT, full_name TEXT, lang TEXT NOT NULL DEFAULT 'en', created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL);
        CREATE TABLE products (id INTEGER PRIMARY KEY AUTOINCREMENT, name_en TEXT NOT NULL, name_sw TEXT NOT NULL, desc_en TEXT NOT NULL DEFAULT '', desc_sw TEXT NOT NULL DEFAULT '', price_usdt TEXT NOT NULL, is_active INTEGER NOT NULL DEFAULT 1, is_deleted INTEGER NOT NULL DEFAULT 0, created_at INTEGER NOT NULL);
        CREATE TABLE qr_stock (id INTEGER PRIMARY KEY AUTOINCREMENT, product_id INTEGER NOT NULL, item_type TEXT NOT NULL, photo_file_id TEXT, qr_text TEXT, caption TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'AVAILABLE', order_id INTEGER, added_by INTEGER, created_at INTEGER NOT NULL, sold_at INTEGER);
        CREATE TABLE orders (id INTEGER PRIMARY KEY AUTOINCREMENT, order_code TEXT NOT NULL UNIQUE, user_id INTEGER NOT NULL, product_id INTEGER NOT NULL, product_name_snapshot TEXT NOT NULL, base_price_usdt TEXT NOT NULL, expected_amount TEXT NOT NULL, payment_method TEXT NOT NULL CHECK(payment_method IN ('BINANCE_PAY','BEP20')), status TEXT NOT NULL DEFAULT 'PENDING' CHECK(status IN ('PENDING','PAID','EXPIRED','CANCELLED')), tx_uid TEXT, tx_id TEXT, qr_stock_id INTEGER, chat_id INTEGER NOT NULL, payment_message_id INTEGER, created_at INTEGER NOT NULL, expires_at INTEGER NOT NULL, paid_at INTEGER);
        CREATE TABLE used_transactions (tx_uid TEXT PRIMARY KEY, raw_tx_id TEXT NOT NULL, order_id INTEGER NOT NULL, payment_method TEXT NOT NULL, amount TEXT NOT NULL, recorded_at INTEGER NOT NULL);
    """)
    c.commit(); c.close()

    async def go():
        db = Database(path, RedeemCrypto("m" * 48))
        # Must NOT fail with OperationalError: no such column: fulfillment_mode!
        recon = await db.get_ledger_integrity()
        assert recon["ok"] is True and recon["issues"] == 0
        db.close()

    asyncio.run(go())


def test_binance_string_error_zero_ts_grace_tx_and_keyboard_cap(tmp_path):
    # 1) Binance Pay string error code != "000000" raises BinanceAPIError
    class _FakeResp:
        status_code = 200
        headers = {}
        def json(self):
            return {"code": "400001", "message": "Invalid signature", "success": False}

    class _FakeSess:
        def get(self, *a, **kw):
            return _FakeResp()

    cli = BinanceClient("k", "s")
    cli._session = lambda **kw: _FakeSess()
    with pytest.raises(BinanceAPIError):
        cli._signed_get("/sapi/v1/pay/transactions")

    # 2) admin_pending_kb caps buttons safely below Telegram's 100-button limit even with 60 no-stock orders
    big_ns = [{"id": i, "order_code": f"ES{i}"} for i in range(60)]
    kb = admin_pending_kb(big_ns, [], [])
    total_btns = sum(len(row) for row in kb.inline_keyboard)
    assert total_btns < 50

    async def go():
        db = Database(str(tmp_path / "w5_tx.db"), RedeemCrypto("x" * 48))
        pid = await seed(db, 2)
        # 3) NaN rejected cleanly with ValueError in topup & vendor payout
        with pytest.raises(ValueError):
            await db.create_wallet_topup(10, 10, "NaN", "BEP20", 15)

        # 4) Old EXPIRED order past grace window refuses submit_tx_to_order
        o_old = await db.create_order(10, 10, pid, "BEP20", 15)
        db._conn.execute("UPDATE orders SET status='EXPIRED', expires_at=? WHERE id=?", (int(time.time()) - 90000, o_old["id"]))
        db._conn.commit()
        assert await db.submit_tx_to_order(o_old["id"], 10, "0x" + "a" * 64, grace_minutes=120) == "closed"

        # 5) Binance Pay tx with timestamp_ms=0 is rejected fail-closed
        o_bp = await db.create_order(10, 10, pid, "BINANCE_PAY", 15)
        tx0 = IncomingTx(
            tx_uid="PAY:Z0", raw_tx_id="Z0", source="BINANCE_PAY",
            amount=Decimal("4.00"), timestamp_ms=0, note=o_bp["order_code"],
        )
        ver = PaymentVerifier(db, FakeBinance(pay=[tx0]), make_settings())
        res = await ver.process_pending_orders(FakeBot())
        assert o_bp["id"] not in res["matched_ids"]
        db.close()

    asyncio.run(go())
