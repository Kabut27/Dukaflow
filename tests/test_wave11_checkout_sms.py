"""Tests for Wave 11: 2.1 Lipa Namba TZ UI, 2.2 10-15m Nudge, 2.3 Auto-Selcom SMS."""
from __future__ import annotations

import asyncio
import time
import types
import unittest
from decimal import Decimal

from app.database import Database
from app.handlers.customer import _payment_text
from app.keyboards import order_payment_kb
from app.locales import method_label
from app.redeem import RedeemCrypto
from app.sms_webhook import parse_selcom_sms, process_incoming_selcom_sms
from app.verifier import PaymentVerifier

TEST_SECRET = "wave11-test-secret-key-0123456789abcdef"

SMS_MPESA = (
    "Selcom Pay\n"
    "EMMANUEL FAUSTIN KIHWELE\n"
    "Merchant# 70001264\n"
    "TZS 17,000.00\n"
    "TransID 503-DKM3Z3HZ1L\n"
    "Ref 1986585809\n"
    "Channel TanQR (M-Pesa)\n"
    "Payer NEHEMIA ZACHARIA (0752***2452)\n"
    "22/11/2026 1:03:02 PM"
)

SMS_OTHER_MERCHANT = (
    "Selcom Pay\n"
    "NORA FAUSTINE KIHWELE\n"
    "Merchant# 70045787\n"
    "TZS 50,000.00\n"
    "TransID 503-DIFIC2MZ6F\n"
    "Ref 1888694988\n"
    "Channel TanQR\n"
    "From 255754397463\n"
    "15/09/2026 1:31:58 PM"
)

SMS_LUKU = (
    "VAT 18% TZS 1,445.90\n"
    "EWURA 1% TZS 80.33\n"
    "REA 3% TZS 240.98\n"
    "TRANS FEE TZS 200.00\n"
    "TOTAL TZS 10,000"
)


class _FakeBot:
    def __init__(self) -> None:
        self.sent: list[dict] = []

    async def send_message(self, **kw):
        self.sent.append(kw)
        return types.SimpleNamespace(message_id=len(self.sent))

    async def send_photo(self, **kw):
        self.sent.append(kw)
        return types.SimpleNamespace(photo=[])

    async def edit_message_text(self, **kw):
        return None


class _FakeBinance:
    def fetch_binance_pay_incoming_usdt(self, *a, **kw): return []
    def fetch_onchain_usdt_deposits(self, *a, **kw): return []


def _settings(merchant: str = "70001264"):
    from tests.helpers import make_settings
    return make_settings(selcom_lipa_number=merchant)



async def _create_selcom_order(db: Database, user_id: int, pid: int, tzs: int, expire_minutes: int = 60) -> dict:
    import inspect
    fn = getattr(db.create_order, "__wrapped__", db.create_order)
    params = inspect.signature(fn).parameters
    kw = {"expire_minutes": expire_minutes}
    if "expected_amount_tzs" in params:
        kw["expected_amount_tzs"] = tzs
    elif "tzs_rate" in params:
        kw["tzs_rate"] = tzs
    elif "tzs_per_usdt" in params:
        kw["tzs_per_usdt"] = tzs
    order = await db.create_order(user_id, user_id, pid, "SELCOM_LIPA", **kw)
    if int(order.get("expected_amount_tzs") or 0) != tzs:
        await db._run_db(
            lambda: (
                db._conn.execute("UPDATE orders SET expected_amount_tzs = ? WHERE id = ?", (tzs, order["id"])),
                db._conn.commit(),
            )
        )
        order = await db.get_order(order["id"])
    return order


class TestWave11CheckoutAndSms(unittest.IsolatedAsyncioTestCase):
    def test_21_lipa_namba_tz_labels_and_network_buttons(self) -> None:
        self.assertIn("Tanzania Only", method_label("SELCOM_LIPA", "en"))
        self.assertIn("Tanzania Pekee", method_label("SELCOM_LIPA", "sw"))
        kb = order_payment_kb(42, "sw", method="SELCOM_LIPA", has_selcom_qr=False, selected_net="mpesa")
        cbs = [btn.callback_data for row in kb.inline_keyboard for btn in row]
        for net in ("mpesa", "mixx", "airtel", "halo"):
            self.assertIn(f"o:net:42:{net}", cbs)
        self.assertNotIn("o:net:42:bank", cbs)
        order = {
            "order_code": "ES-TEST1",
            "product_name_snapshot": "VodaTZ 10 Days",
            "expected_amount_tzs": 17000,
            "expires_at": int(time.time()) + 3600,
        }
        txt = _payment_text(order, "SELCOM_LIPA", _settings(), "sw", selected_net="mpesa")
        self.assertIn("*150*00#", txt)
        self.assertNotIn("*150*88#", txt)  # Only selected network shown

    async def test_22_nudge_window_10_to_15_minutes(self) -> None:
        db = Database(":memory:", RedeemCrypto(TEST_SECRET))
        try:
            await db.upsert_user(10, "u10", "User 10")
            await db.upsert_user(11, "u11", "User 11")
            await db.upsert_user(12, "u12", "User 12")
            pid = (await db.list_products(include_inactive=True))[0]["id"]
            await db.add_qr_texts_bulk(pid, ["LPA:1$SMDP$N1", "LPA:1$SMDP$N2", "LPA:1$SMDP$N3"], added_by=1)
            o_young = await db.create_order(10, 10, pid, "BEP20", expire_minutes=15)
            o_hit = await db.create_order(11, 11, pid, "BEP20", expire_minutes=15)
            o_old = await _create_selcom_order(db, 12, pid, 5000, expire_minutes=60)

            now = int(time.time())
            await db._run_db(lambda: (
                db._conn.execute("UPDATE orders SET created_at = ?, expires_at = ? WHERE id = ?", (now - 300, now + 600, o_young["id"])),
                db._conn.execute("UPDATE orders SET created_at = ?, expires_at = ? WHERE id = ?", (now - 660, now + 240, o_hit["id"])),
                db._conn.execute("UPDATE orders SET created_at = ?, expires_at = ? WHERE id = ?", (now - 1100, now + 2500, o_old["id"])),
                db._conn.commit(),
            ))
            cands = await db.get_abandoned_orders_to_nudge(min_age_seconds=600, min_remaining_seconds=60, max_age_seconds=900)
            self.assertEqual([c["id"] for c in cands], [o_hit["id"]])
        finally:
            db.close()

    def test_23_sms_parser_formats(self) -> None:
        p = parse_selcom_sms(SMS_MPESA)
        self.assertIsNotNone(p)
        self.assertEqual(p["merchant"], "70001264")
        self.assertEqual(p["amount_tzs"], 17000)
        self.assertEqual(p["trans_id"], "503-DKM3Z3HZ1L")
        self.assertEqual(p["ref_id"], "1986585809")
        self.assertIn("M-Pesa", p["channel"])
        self.assertIn("NEHEMIA", p["payer"])
        self.assertIsNone(parse_selcom_sms(SMS_LUKU))

    async def test_23_sms_auto_approve_dedup_merchant_and_ambiguity(self) -> None:
        db = Database(":memory:", RedeemCrypto(TEST_SECRET))
        try:
            await db.upsert_user(101, "buyer1", "Buyer One")
            await db.upsert_user(102, "buyer2", "Buyer Two")
            pid = (await db.list_products(include_inactive=True))[0]["id"]
            await db.add_qr_texts_bulk(pid, ["LPA:1$SMDP$S1", "LPA:1$SMDP$S2", "LPA:1$SMDP$S3"], added_by=1)

            st = _settings("70001264")
            bot = _FakeBot()
            ver = PaymentVerifier(db, _FakeBinance(), st)

            # 1) Wrong merchant ignored
            r_ign = await process_incoming_selcom_sms(bot, db, st, ver, SMS_OTHER_MERCHANT)
            self.assertEqual(r_ign["status"], "ignored_merchant")

            await db.set_setting("selcom_require_customer_sms", "0")
            # 2) Single matching PENDING order -> auto-approved & delivered
            o1 = await _create_selcom_order(db, 101, pid, 17000, expire_minutes=60)
            r_ok = await process_incoming_selcom_sms(bot, db, st, ver, SMS_MPESA)
            self.assertEqual(r_ok["status"], "matched_order")
            self.assertEqual((await db.get_order(o1["id"]))["status"], "PAID")

            # 3) Duplicate TransID rejected (never double-delivered)
            r_dup = await process_incoming_selcom_sms(bot, db, st, ver, SMS_MPESA)
            self.assertEqual(r_dup["status"], "duplicate")

            # 4) Two concurrent orders with same amount -> AMBIGUOUS (no guessing)
            o2 = await _create_selcom_order(db, 101, pid, 20000, expire_minutes=60)
            o3 = await _create_selcom_order(db, 102, pid, 20000, expire_minutes=60)
            sms_amb = SMS_MPESA.replace("17,000.00", "20,000.00").replace("503-DKM3Z3HZ1L", "506-AMB999888")
            r_amb = await process_incoming_selcom_sms(bot, db, st, ver, sms_amb)
            self.assertEqual(r_amb["status"], "ambiguous")
            self.assertEqual((await db.get_order(o2["id"]))["status"], "PENDING")
            self.assertEqual((await db.get_order(o3["id"]))["status"], "PENDING")
        finally:
            db.close()
