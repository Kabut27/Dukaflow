"""Regression tests for Wave 3: Checkout Integrity, Refunds/Clawbacks, Reseller Safety & DB Country Lock."""
from __future__ import annotations

import asyncio
import time
from decimal import Decimal
from types import SimpleNamespace

import pytest
from telegram.error import TelegramError

from app.database import CouponInvalidError, Database
from app.handlers.reseller import reseller_callback
from app.redeem import RedeemCrypto, normalize_code
from app.verifier import PaymentVerifier
from tests.helpers import FakeBinance, FakeBot, make_settings, seed


def test_wallet_and_order_refuse_invalid_or_price_changed_coupon(tmp_path):
    async def go():
        db = Database(str(tmp_path / "w3_cp.db"), RedeemCrypto("c" * 48))
        pid = await seed(db, 4, price="10.00")
        await db.adjust_wallet(10, Decimal("50.00"), "ADMIN", "seed")
        cid = await db.create_coupon("HALF50", "PERCENT", Decimal("50"))

        # Disable coupon right before checkout -> MUST NOT silently charge full $10!
        await db.toggle_coupon(cid)
        r_bad = await db.purchase_with_wallet_atomic(10, 10, pid, coupon_code="HALF50")
        assert r_bad["ok"] is False and r_bad["error"] == "coupon_invalid"
        assert await db.get_wallet_balance_usdt(10) == Decimal("50.00")

        with pytest.raises(CouponInvalidError):
            await db.create_order(10, 10, pid, "BINANCE_PAY", 15, coupon_code="HALF50")

        # Re-enable coupon; confirm expected_units mismatch rejects price change cleanly
        await db.toggle_coupon(cid)
        r_pc = await db.purchase_with_wallet_atomic(10, 10, pid, expected_units=50000)  # expected $5, real $10
        assert r_pc["ok"] is False and r_pc["error"] == "price_changed"
        assert await db.get_wallet_balance_usdt(10) == Decimal("50.00")

        # Duplicate per-user coupon blocked while another order is AWAITING_APPROVAL
        o_sel = await db.create_order(10, 10, pid, "SELCOM_LIPA", 60, coupon_code="HALF50")
        assert await db.submit_payment_proof(o_sel["id"], 10, "pf1", unique_id="u_cp1") == "ok"
        r_dup = await db.purchase_with_wallet_atomic(10, 10, pid, coupon_code="HALF50")
        assert r_dup["ok"] is False and r_dup["error"] == "coupon_invalid"
        db.close()

    asyncio.run(go())


def test_refund_clawbacks_referral_and_loyalty_and_caps_selcom_refund(tmp_path):
    async def go():
        db = Database(str(tmp_path / "w3_ref.db"), RedeemCrypto("r" * 48))
        await db.upsert_user(1, "ref", "Referrer")
        pid = await seed(db, 3, price="10.00")
        assert await db.set_referrer_if_new(10, 1) is True
        await db.set_setting("referral_pct", "10")
        await db.set_loyalty_tiers("5:5")

        # 1) PAID_NO_STOCK must NOT earn referral or loyalty cashback
        o_ns = await db.create_order(10, 10, pid, "BINANCE_PAY", 15)
        await db.clear_available_stock(pid)
        ful_ns = await db.fulfill_order_atomic(o_ns["id"], "PAY:NS_W3", "NS_W3", "BINANCE_PAY", "10.00")
        assert ful_ns["out_of_stock"] is True
        assert await db.credit_referral_commission(o_ns["id"]) is None
        assert await db.credit_loyalty_cashback(o_ns["id"]) is None

        # 2) PAID order gets referral (+$1.00 to user 1) & cashback (+$0.50 to user 10), then stuck-refund claws BOTH back!
        await db.add_qr_texts_bulk(pid, ["LPA:1$s$CLAW1"], added_by=1)
        o_p = await db.create_order(10, 10, pid, "BINANCE_PAY", 15)
        ful_p = await db.fulfill_order_atomic(o_p["id"], "PAY:CLAW1", "CLAW1", "BINANCE_PAY", "10.00")
        assert ful_p["order"]["status"] == "PAID"
        assert await db.credit_referral_commission(o_p["id"]) is not None
        assert await db.credit_loyalty_cashback(o_p["id"]) is not None
        assert await db.get_wallet_balance_usdt(1) == Decimal("1.00")
        assert await db.get_wallet_balance_usdt(10) == Decimal("0.50")

        r_stk = await db.refund_stuck_delivery_to_wallet_atomic(o_p["id"])
        assert r_stk is not None
        assert await db.get_wallet_balance_usdt(1) == Decimal("0.00"), "Referral commission not clawed back!"
        assert await db.get_wallet_balance_usdt(10) == Decimal("10.00"), "Cashback not clawed back (buyer got > $10)!"

        # 3) Selcom refund capped at order's expected_amount USDT even if TZS rate drops drastically
        o_sel = await db.create_order(10, 10, pid, "SELCOM_LIPA", 60, default_tzs_rate=2700)
        assert o_sel["expected_amount"] == "10.00" and o_sel["expected_amount_tzs"] == 27000
        await db.submit_payment_proof(o_sel["id"], 10, "pf_s", unique_id="u_sel_cap")
        await db.clear_available_stock(pid)
        await db.approve_manual_order_atomic(o_sel["id"], admin_id=1, allow_self=True)
        await db.set_setting("usdt_tzs_rate", "1000")  # rate crashed: 27000/1000 = $27, MUST cap at $10!
        r_sel = await db.refund_paid_no_stock_to_wallet_atomic(o_sel["id"], default_tzs_rate=1000)
        assert r_sel is not None and r_sel["refund_usdt"] == Decimal("10.00")
        db.close()

    asyncio.run(go())


def test_reseller_failed_txt_delivery_not_marked_delivered(tmp_path):
    async def go():
        db = Database(str(tmp_path / "w3_rsl.db"), RedeemCrypto("v" * 48))
        await db.upsert_user(10, "rsl", "Reseller")
        pid = await db.add_product("Plan", "Mpango", "d", "d", "4.00")
        await db.add_qr_texts_bulk(pid, ["LPA:1$s$R1", "LPA:1$s$R2"], added_by=1)
        await db.set_user_reseller_discount(10, 20)
        await db.adjust_wallet(10, Decimal("50.00"), "ADMIN", "seed")

        class _FailDocBot(FakeBot):
            async def send_document(self, **kw):
                raise TelegramError("network timeout")

        bot = _FailDocBot()
        settings = make_settings(admin_ids=(1,))
        ver = PaymentVerifier(db, FakeBinance(), settings)
        ctx = SimpleNamespace(
            user_data={"rsl_confirm": {"product_id": pid, "qty": 2, "expected_units": 64000, "ts": time.time()}},
            bot=bot,
            application=SimpleNamespace(bot_data={"db": db, "settings": settings, "verifier": ver}),
        )
        q = SimpleNamespace(
            data=f"rsl:go:{pid}:2",
            message=SimpleNamespace(chat_id=10, message_id=1, chat=SimpleNamespace(type="private")),
            answer=lambda *a, **kw: asyncio.sleep(0),
            edit_message_text=lambda *a, **kw: asyncio.sleep(0),
        )
        upd = SimpleNamespace(
            callback_query=q,
            effective_user=SimpleNamespace(id=10, username="rsl", full_name="Reseller"),
            effective_chat=SimpleNamespace(id=10, type="private"),
        )
        await reseller_callback(upd, ctx)
        ords = await db.get_user_orders(10)
        assert len(ords) == 1 and ords[0]["status"] == "PAID"
        assert ords[0]["delivered_at"] is None, "Failed .txt delivery was wrongly marked delivered!"
        assert ords[0]["delivery_attempts"] >= 1
        db.close()

    asyncio.run(go())


def test_redeem_claim_enforces_db_country_lock_and_expired_stock_unsellable(tmp_path):
    async def go():
        db = Database(str(tmp_path / "w3_geo.db"), RedeemCrypto("g" * 48))
        await db.upsert_user(10, "u10", "User")
        pid = await db.add_product("TZ Plan", "TZ", "d", "d", "3.00")
        _, _, codes = await db.add_qr_texts_bulk(pid, ["LPA:1$s$G1", "LPA:1$s$G2"], added_by=1)
        await db.set_product_country_lock(pid, "+255")

        # 1) Direct DB redeem_claim blocked without verified +255 phone
        h1 = db.redeem.hash_code(normalize_code(codes[0][1]))
        assert await db.redeem_claim(h1, 10, 10) is None
        await db.set_user_verified_phone(10, "+254712345678")
        assert await db.redeem_claim(h1, 10, 10) is None
        await db.set_user_verified_phone(10, "+255754123456")
        assert await db.redeem_claim(h1, 10, 10) is not None

        # 2) Expired stock (expires_at in the past) cannot be counted, ordered, or redeemed even before cron runs
        await db.set_stock_batch_tag([codes[1][0]], "ExpBatch")
        await db.set_batch_expiry("ExpBatch", int(time.time()) - 10)
        assert await db.count_available_stock(pid) == 0
        assert await db.create_order(10, 10, pid, "BINANCE_PAY", 15) is None
        h2 = db.redeem.hash_code(normalize_code(codes[1][1]))
        assert await db.redeem_claim(h2, 10, 10) is None
        db.close()

    asyncio.run(go())
