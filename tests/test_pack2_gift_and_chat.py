"""Tests for Feature Pack 2: Buy-as-Gift Redeem Code & Anonymous Buyer <-> Vendor Order Chat."""
from __future__ import annotations

import asyncio
from decimal import Decimal
from types import SimpleNamespace

from app.database import Database
from app.handlers.order_chat import handle_order_chat_input
from app.redeem import RedeemCrypto, normalize_code
from app.verifier import PaymentVerifier
from tests.helpers import FakeBinance, FakeBot, make_settings, seed


def test_buy_as_gift_delivers_redeem_code_and_recipient_claims_it(tmp_path):
    async def go():
        db = Database(str(tmp_path / "p2_gift.db"), RedeemCrypto("g" * 48))
        pid = await seed(db, 2, price="4.00")
        await db.upsert_user(20, "friend", "Friend")
        await db.upsert_user(30, "stranger", "Stranger")
        await db.adjust_wallet(10, Decimal("20.00"), "ADMIN", "seed")

        # 1) Buyer (10) buys 1x as Gift via Wallet
        wres = await db.purchase_with_wallet_atomic(10, 10, pid, "en", is_gift=True)
        assert wres["ok"] is True
        order = wres["order"]
        assert order["status"] == "PAID" and order["is_gift"] == 1
        assert await db.count_available_stock(pid) == 1  # locked from other buyers!

        # Welcome gift pool MUST NOT steal paid gift stock!
        assert await db.claim_new_user_redeem_code(30) is None

        # Ledger integrity stays 100% clean
        recon = await db.get_ledger_integrity()
        assert recon["ok"] is True and recon["issues"] == 0

        # 2) Verifier delivers Gift Redeem Code to Buyer (10)
        bot = FakeBot()
        ver = PaymentVerifier(db, FakeBinance(), make_settings())
        ok = await ver.deliver_and_mark(bot, order, wres["qr_items"])
        assert ok is True
        g_items = await db.get_gift_order_items(order["id"])
        assert len(g_items) == 1 and g_items[0]["plain_code"]
        code = g_items[0]["plain_code"]
        assert any(code in m["text"] and m["chat_id"] == 10 for m in bot.sent)

        # 3) Recipient (20) redeems the Gift Code cleanly!
        h = db.redeem.hash_code(normalize_code(code))
        claimed = await db.redeem_claim(h, 20, 20, "en")
        assert claimed is not None and claimed["order"]["status"] == "PAID"
        assert await db.redeem_claim(h, 30, 30, "en") is None  # cannot double-redeem
        db.close()

    asyncio.run(go())


def test_anonymous_buyer_vendor_order_chat_relay_and_close_after_escrow(tmp_path):
    async def go():
        db = Database(str(tmp_path / "p2_chat.db"), RedeemCrypto("c" * 48))
        await db.upsert_user(50, "vnd_secret", "Vendor Real Name")
        await db.upsert_user(60, "buyer_secret", "Buyer Real Name")
        await db.upsert_user(99, "intruder", "Intruder")

        v = await db.apply_vendor(50, "DesignPro", "Design", "Custom", "M-Pesa 0755", commission_pct=10)
        await db.set_vendor_status(v["id"], "ACTIVE", admin_id=1)
        pid = await db.add_vendor_product(v["id"], "Banner", "Banner", "HD", "HD", "8.00", "DesignPro", "MANUAL")
        await db.approve_vendor_product(pid, approve=True)

        o = await db.create_order(60, 60, pid, "BINANCE_PAY", 15)
        await db.fulfill_order_atomic(o["id"], "PAY:CH1", "CH1", "BINANCE_PAY", "8.00")
        await db.credit_vendor_sale(o["id"])

        # Stranger (99) has NO access to order chat
        assert await db.get_order_chat_context(o["id"], 99) is None

        bot = FakeBot()
        settings = make_settings(admin_ids=(1,))
        ctx = SimpleNamespace(user_data={}, bot=bot, application=SimpleNamespace(bot_data={"db": db, "settings": settings}))
        replies: list[str] = []
        msg_b = SimpleNamespace(
            text="Please use blue color", caption=None, photo=[], document=None, video=None, voice=None,
            reply_text=lambda t, **kw: asyncio.sleep(0, result=replies.append(t)),
        )
        # Buyer sends message -> Vendor receives it anonymously (no buyer username/name leaked!)
        await handle_order_chat_input(
            SimpleNamespace(effective_user=SimpleNamespace(id=60), effective_message=msg_b),
            ctx, {"type": "order_chat", "order_id": o["id"]},
        )
        v_msgs = [m for m in bot.sent if m["chat_id"] == 50]
        assert len(v_msgs) == 1 and "Please use blue color" in v_msgs[0]["text"]
        assert "buyer_secret" not in v_msgs[0]["text"] and "Buyer Real Name" not in v_msgs[0]["text"]

        # Once escrow is released, chat automatically closes (no further relays)
        await db.mark_vendor_order_delivered(o["id"], 50, "Delivered")
        await db.release_vendor_escrow_atomic(o["id"], buyer_user_id=60)
        info_closed = await db.get_order_chat_context(o["id"], 60)
        assert info_closed is not None and info_closed["is_open"] is False
        db.close()

    asyncio.run(go())
