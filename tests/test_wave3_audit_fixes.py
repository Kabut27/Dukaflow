"""Regression tests for Audit Wave 3 (Config Cap, Atomic Backup, Deep-Link Shop, Vendor Type & Retention)."""
from __future__ import annotations

import asyncio
import os
import time
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

from app.backup_job import _rotate_local
from app.config import _env_bep20_fee_tolerance
from app.database import Database
from app.handlers.customer import start_cmd
from app.handlers.vendor import handle_vendor_input
from app.redeem import RedeemCrypto
from tests.helpers import FakeBinance, FakeBot, make_settings, seed


def test_bep20_tolerance_upper_cap_and_atomic_local_backup(tmp_path):
    with patch.dict(os.environ, {"BEP20_FEE_TOLERANCE_USDT": "5.00"}):
        assert _env_bep20_fee_tolerance() == Decimal("0.05")
    with patch.dict(os.environ, {"BEP20_FEE_TOLERANCE_USDT": "0.25"}):
        assert _env_bep20_fee_tolerance() == Decimal("0.25")

    snap = tmp_path / "snap.db"
    snap.write_bytes(b"SQLite-test-payload")
    st = make_settings(db_path=str(tmp_path / "esim_bot.db"), backup_passphrase="StrongPass#2026!")
    _rotate_local(str(snap), st, "20261126_210000")
    out_f = tmp_path / "backups" / "esim_bot_20261126_210000.db.enc"
    assert out_f.exists() and not (tmp_path / "backups" / "esim_bot_20261126_210000.db.enc.tmp").exists()


def test_start_shop_deeplink_vendor_strict_type_and_order_chat_purge(tmp_path):
    async def go():
        db = Database(str(tmp_path / "w3.db"), RedeemCrypto("w" * 48))
        pid = await seed(db, 3, price="5.00")
        settings = make_settings(admin_ids=(1,))
        bot = FakeBot()
        ctx = SimpleNamespace(
            user_data={}, args=["shop"], bot=bot,
            application=SimpleNamespace(bot_data={"db": db, "settings": settings, "verifier": None}),
        )
        msg = SimpleNamespace(text="/start shop", chat_id=10, delete=lambda: asyncio.sleep(0))
        upd = SimpleNamespace(
            effective_user=SimpleNamespace(id=10, username="u10", full_name="Buyer"),
            effective_message=msg,
            effective_chat=SimpleNamespace(id=10, type="private"),
        )
        await start_cmd(upd, ctx)
        assert any("Select a Plan" in m.get("text", "") for m in bot.sent)

        # Vendor typo in product_type is rejected instead of silently defaulting to CODE
        await db.upsert_user(50, "v1", "Vendor")
        v = await db.apply_vendor(50, "ShopZ", "Svc", "D", "M-Pesa", commission_pct=10)
        await db.set_vendor_status(v["id"], "ACTIVE", admin_id=1)
        replies = []
        v_msg = SimpleNamespace(text="Logo | 10.00 | HD | MANUL", reply_text=lambda t, **k: asyncio.sleep(0, result=replies.append(t)))
        v_ctx = SimpleNamespace(user_data={"await": {"type": "vnd_add_prod", "vendor_id": v["id"]}}, bot=bot, application=SimpleNamespace(bot_data={"db": db, "settings": settings}))
        await handle_vendor_input(SimpleNamespace(effective_user=SimpleNamespace(id=50), effective_message=v_msg), v_ctx, v_ctx.user_data["await"])
        assert any("haitambuliki" in r for r in replies)
        assert await db.list_vendor_products(v["id"]) == []

        # Paid gift item protected from regenerate_redeem_code
        await db.adjust_wallet(10, Decimal("20.00"), "ADMIN", "seed")
        wg = await db.purchase_with_wallet_atomic(10, 10, pid, is_gift=True)
        g_item_id = (await db.get_gift_order_items(wg["order"]["id"]))[0]["id"]
        assert await db.regenerate_redeem_code(g_item_id) is None

        # Closed order_chat_messages >180d purged by run_retention_purge
        vpid = await db.add_vendor_product(v["id"], "Logo", "Logo", "HD", "HD", "10.00", "ShopZ", "MANUAL")
        await db.approve_vendor_product(vpid, approve=True)
        o_m = await db.create_order(10, 10, vpid, "BINANCE_PAY", 15)
        await db.fulfill_order_atomic(o_m["id"], "PAY:OC1", "OC1", "BINANCE_PAY", "10.00")
        await db.credit_vendor_sale(o_m["id"])
        await db.add_order_chat_message(o_m["id"], "BUYER", 10, "Old message")
        await db.mark_vendor_order_delivered(o_m["id"], 50, "Done")
        await db.release_vendor_escrow_atomic(o_m["id"], buyer_user_id=10)
        old_ts = int(time.time()) - 200 * 86400
        db._conn.execute("UPDATE order_chat_messages SET created_at = ?", (old_ts,))
        db._conn.commit()
        pres = await db.run_retention_purge(retention_days=180)
        assert pres["order_chat_deleted"] == 1
        assert await db.list_order_chat_messages(o_m["id"]) == []

        # Sales report includes separate vendor commission & GMV metrics
        rep = await db.get_sales_report()
        assert rep["vendor_sales_count"] == 1
        assert rep["vendor_commission_usdt"] == Decimal("1.00")
        db.close()

    asyncio.run(go())
