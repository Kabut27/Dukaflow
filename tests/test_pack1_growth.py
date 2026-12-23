"""Tests for Feature Pack 1: Deep-Links, Public Ratings, Quick Search & Vendor Self-Service Pro."""
from __future__ import annotations

import asyncio
from decimal import Decimal
from types import SimpleNamespace

from app.database import Database
from app.handlers.customer import render_product_view, start_cmd
from app.handlers.inputs import input_router
from app.handlers.states import set_await
from app.redeem import RedeemCrypto
from app.verifier import PaymentVerifier
from tests.helpers import FakeBinance, FakeBot, make_settings, seed


class _Msg:
    def __init__(self, text: str, chat_id: int = 10):
        self.text = text
        self.chat_id = chat_id
        self.chat = SimpleNamespace(id=chat_id, type="private")
        self.photo = []
        self.document = None
        self.caption = None
        self.contact = None
    async def delete(self): pass


def test_deeplinks_ratings_search_and_vendor_pro(tmp_path):
    async def go():
        db = Database(str(tmp_path / "p1.db"), RedeemCrypto("g" * 48))
        await db.upsert_user(50, "v1", "Vendor")
        await db.upsert_user(77, "ref", "Referrer")
        pid = await seed(db, 3, price="5.00")

        # 1) Create Vendor shop + approved product with 2 stock items
        v = await db.apply_vendor(50, "Juma VPN", "VPN", "Fast configs", "M-Pesa 0755", commission_pct=10)
        await db.set_vendor_status(v["id"], "ACTIVE", admin_id=1)
        vpid = await db.add_vendor_product(v["id"], "Voda Config 7d", "Voda Config 7d", "Fast", "Fast", "3.00", "Juma VPN", "CODE")
        await db.add_qr_texts_bulk(vpid, ["CFG-1", "CFG-2"], added_by=50)
        await db.approve_vendor_product(vpid, approve=True)

        # 2) Quick search finds vendor product by keyword & shop name
        found = await db.search_public_products("Voda")
        assert [p["id"] for p in found] == [vpid]

        # 3) Vendor sale + positive feedback -> Trust stats & Vendor low-stock alert (<3) & Sales history
        o = await db.create_order(10, 10, vpid, "BINANCE_PAY", 15)
        await db.fulfill_order_atomic(o["id"], "PAY:P1", "P1", "BINANCE_PAY", "3.00")
        await db.record_order_feedback(o["id"], 10, 1)
        bot = FakeBot()
        settings = make_settings(admin_ids=(1,))
        ver = PaymentVerifier(db, FakeBinance(), settings)
        await ver._credit_vendor(bot, await db.get_order(o["id"]))
        assert any(m["chat_id"] == 50 and "Stoo Inakaribia Kuisha" in m["text"] for m in bot.sent)
        hist = await db.list_vendor_sales_history(v["id"])
        assert len(hist) == 1 and hist[0]["net_usdt"] == Decimal("2.70")

        # 4) Product card displays Public Rating + Vendor Shop badge
        prod_v = await db.get_product(vpid)
        card_txt, _ = await render_product_view(db, settings, prod_v, "en", user_id=10)
        assert "Juma VPN" in card_txt and "100% Positive" in card_txt

        # 5) Deep link /start p_<vpid>_r_77 binds referrer 77 AND jumps directly to product card!
        bot2 = FakeBot()
        ctx = SimpleNamespace(
            user_data={}, args=[f"p_{vpid}_r_77"], bot=bot2,
            application=SimpleNamespace(bot_data={"db": db, "settings": settings, "verifier": ver}),
        )
        upd = SimpleNamespace(
            effective_user=SimpleNamespace(id=88, username="newb", full_name="New Buyer"),
            effective_message=_Msg(f"/start p_{vpid}_r_77", chat_id=88),
            effective_chat=SimpleNamespace(id=88, type="private"),
        )
        await start_cmd(upd, ctx)
        assert (await db.get_user(88))["referred_by"] == 77
        assert any("Voda Config 7d" in m.get("text", "") for m in bot2.sent)

        # 6) Deep link /start shop_<vid> jumps directly to vendor shop catalog
        bot3 = FakeBot()
        ctx3 = SimpleNamespace(
            user_data={}, args=[f"shop_{v['id']}"], bot=bot3,
            application=SimpleNamespace(bot_data={"db": db, "settings": settings, "verifier": ver}),
        )
        upd3 = SimpleNamespace(
            effective_user=SimpleNamespace(id=89, username="u89", full_name="Buyer 89"),
            effective_message=_Msg(f"/start shop_{v['id']}", chat_id=89),
            effective_chat=SimpleNamespace(id=89, type="private"),
        )
        await start_cmd(upd3, ctx3)
        assert any("Juma VPN" in m.get("text", "") for m in bot3.sent)

        # 7) Input router shop_search returns results cleanly
        bot4 = FakeBot()
        ctx4 = SimpleNamespace(
            user_data={}, bot=bot4,
            application=SimpleNamespace(bot_data={"db": db, "settings": settings, "verifier": ver}),
        )
        set_await(ctx4, "shop_search")
        await input_router(
            SimpleNamespace(
                effective_user=SimpleNamespace(id=10, username="u10", full_name="U10"),
                effective_message=_Msg("Voda", chat_id=10),
                effective_chat=SimpleNamespace(id=10, type="private"),
            ),
            ctx4,
        )
        assert any("Search Results" in m.get("text", "") for m in bot4.sent)

        # 8) Vendor toggles approved product hide -> hidden from public shop, toggle back -> live
        assert await db.toggle_vendor_product_active(v["id"], vpid) is False
        assert await db.list_public_vendor_products(v["id"]) == []
        assert await db.toggle_vendor_product_active(v["id"], vpid) is True
        assert len(await db.list_public_vendor_products(v["id"])) == 1
        db.close()

    asyncio.run(go())
