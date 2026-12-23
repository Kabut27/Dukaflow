"""Tests for Feature Pack 4: Visual 7/14/30-Day Sales & Profit PNG Chart (Pillow, off-loop)."""
from __future__ import annotations

import asyncio
import io
from decimal import Decimal
from types import SimpleNamespace

from PIL import Image

from app.database import Database
from app.redeem import RedeemCrypto
from app.sales_chart import chart_callback, chart_cmd, render_sales_chart_png
from tests.helpers import FakeBot, make_settings, seed


def test_daily_sales_series_and_pillow_png_chart(tmp_path):
    async def go():
        db = Database(str(tmp_path / "p4_chart.db"), RedeemCrypto("c" * 48))
        pid = await seed(db, 4, price="10.00")
        await db.upsert_user(50, "v1", "Vendor")

        # Set COGS = $4.00 per item on our own product
        item_ids = [r[0] for r in db._conn.execute("SELECT id FROM qr_stock WHERE product_id = ?", (pid,)).fetchall()]
        await db.set_stock_batch_tag(item_ids, "B4")
        await db.set_batch_cost("B4", Decimal("4.00"))

        # 1) Own Binance Pay sale ($10 rev, $4 cost -> $6 profit)
        o1 = await db.create_order(10, 10, pid, "BINANCE_PAY", 15)
        await db.fulfill_order_atomic(o1["id"], "PAY:C1", "C1", "BINANCE_PAY", "10.00")

        # 2) Own Selcom sale (TZS 27,000 @ 2700 = $10 rev, $4 cost -> $6 profit)
        o2 = await db.create_order(10, 10, pid, "SELCOM_LIPA", 60, default_tzs_rate=2700)
        await db.submit_payment_proof(o2["id"], 10, "pf_c2", unique_id="u_c2")
        await db.approve_manual_order_atomic(o2["id"], admin_id=1, allow_self=True)

        # 3) Vendor sale ($20 gross, 10% commission -> platform counts ONLY $2.00 rev & $0 cost!)
        v = await db.apply_vendor(50, "VShop", "Cat", "Desc", "M-Pesa", commission_pct=10)
        await db.set_vendor_status(v["id"], "ACTIVE", admin_id=1)
        vpid = await db.add_vendor_product(v["id"], "Svc", "Svc", "D", "D", "20.00", "VShop", "MANUAL")
        await db.approve_vendor_product(vpid, approve=True)
        o3 = await db.create_order(10, 10, vpid, "BINANCE_PAY", 15)
        await db.fulfill_order_atomic(o3["id"], "PAY:CV3", "CV3", "BINANCE_PAY", "20.00")
        await db.credit_vendor_sale(o3["id"])

        rep = await db.get_daily_sales_series(days=7, default_tzs_rate=2700, tz_name="Africa/Dar_es_Salaam")
        assert len(rep["series"]) == 7
        assert rep["total_orders"] == 3
        assert rep["total_rev_usdt"] == Decimal("22.00")
        assert rep["total_cost_usdt"] == Decimal("8.00")
        assert rep["total_profit_usdt"] == Decimal("14.00")
        assert rep["total_tzs"] == 27000

        # Render PNG for 7d and 30d and verify valid PNG dimensions
        for d_cnt in (7, 30):
            r_d = await db.get_daily_sales_series(days=d_cnt, default_tzs_rate=2700)
            png = render_sales_chart_png(r_d, "Global eSIM Store", "Africa/Dar_es_Salaam")
            assert png[:8] == b"\x89PNG\r\n\x1a\n"
            with Image.open(io.BytesIO(png)) as im:
                assert im.size == (960, 540)

        # Handler checks: non-owner blocked, owner gets PNG photo, callback ch:14 edits media
        settings = make_settings(admin_ids=(1,))
        bot = FakeBot()
        ctx = SimpleNamespace(
            user_data={}, args=["7"], bot=bot,
            application=SimpleNamespace(bot_data={"db": db, "settings": settings}),
        )
        replies: list[str] = []
        msg = SimpleNamespace(text="/chart 7", reply_text=lambda t, **k: asyncio.sleep(0, result=replies.append(t)))

        await chart_cmd(
            SimpleNamespace(
                effective_user=SimpleNamespace(id=99),
                effective_message=msg,
                effective_chat=SimpleNamespace(id=99, type="private"),
            ),
            ctx,
        )
        assert any("Owner only" in r for r in replies) and not bot.photos

        await chart_cmd(
            SimpleNamespace(
                effective_user=SimpleNamespace(id=1),
                effective_message=msg,
                effective_chat=SimpleNamespace(id=1, type="private"),
            ),
            ctx,
        )
        assert len(bot.photos) == 1 and "22.00" in bot.photos[0]["caption"]

        edited_media: list[dict] = []
        q = SimpleNamespace(
            data="ch:14",
            message=SimpleNamespace(chat_id=1, message_id=10, photo=[object()], chat=SimpleNamespace(type="private")),
            answer=lambda *a, **k: asyncio.sleep(0),
            edit_message_media=lambda **k: asyncio.sleep(0, result=edited_media.append(k)),
        )
        await chart_callback(
            SimpleNamespace(callback_query=q, effective_user=SimpleNamespace(id=1)),
            ctx,
        )
        assert len(edited_media) == 1 and "14-Day Visual Report" in edited_media[0]["media"].caption
        db.close()

    asyncio.run(go())
