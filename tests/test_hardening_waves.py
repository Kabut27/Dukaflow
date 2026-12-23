"""Regression tests for Security & Reliability Hardening Waves 1-5."""
from __future__ import annotations

import asyncio
import threading
import time
import types
import unittest
from decimal import Decimal

from app.binance_api import IncomingTx
from app.database import Database
from app.digest_job import build_digest_text
from app.handlers.admin import _staff_allowed_cb
from app.redeem import RedeemCrypto
from app.verifier import PaymentVerifier
from tests.helpers import FakeBinance, FakeBot, make_settings, seed

SECRET = "hardening-wave-test-secret-0123456789abcdef"


class TestHardeningWaves(unittest.IsolatedAsyncioTestCase):
    async def test_h1_sqlite_runs_off_event_loop_thread(self) -> None:
        db = Database(":memory:", RedeemCrypto(SECRET))
        try:
            main_tid = threading.get_ident()
            worker_info: list[tuple[int, str]] = []

            def _probe():
                worker_info.append((threading.get_ident(), threading.current_thread().name))
                return True

            await db._run_db(_probe)
            self.assertNotEqual(worker_info[0][0], main_tid)
            self.assertTrue(worker_info[0][1].startswith("dukabot-db"))
        finally:
            db.close()

    async def test_c1_binance_pay_hijack_blocked_and_note_works(self) -> None:
        db = Database(":memory:", RedeemCrypto(SECRET))
        try:
            pid = await seed(db, 2)
            await db.upsert_user(20, "victim", "Victim")
            # Attacker (10) tries to hijack victim's Binance ID "999888"
            o_att = await db.create_order(10, 10, pid, "BINANCE_PAY", 15, payer_binance_id="999888")
            o_vic = await db.create_order(20, 20, pid, "BINANCE_PAY", 15)

            # Victim pays without putting attacker's order_code in note
            tx = IncomingTx(
                tx_uid="PAY:VIC1",
                raw_tx_id="VIC1",
                source="BINANCE_PAY",
                amount=Decimal("4.00"),
                timestamp_ms=int(time.time() * 1000),
                payer_ids=("999888",),
                alt_ids=("VIC1",),
                note=o_vic["order_code"],
            )
            ver = PaymentVerifier(db, FakeBinance(pay=[tx]), make_settings())
            bot = FakeBot()
            res = await ver.process_pending_orders(bot)
            self.assertNotIn(o_att["id"], res["matched_ids"])
            self.assertIn(o_vic["id"], res["matched_ids"])
            self.assertEqual((await db.get_order(o_att["id"]))["status"], "PENDING")
            self.assertEqual((await db.get_order(o_vic["id"]))["status"], "PAID")
        finally:
            db.close()

    async def test_h2_h3_selcom_late_proof_grace_and_dhash(self) -> None:
        db = Database(":memory:", RedeemCrypto(SECRET))
        try:
            pid = await seed(db, 2)
            o1 = await db.create_order(10, 10, pid, "SELCOM_LIPA", 60)
            o2 = await db.create_order(10, 10, pid, "SELCOM_LIPA", 60)
            # Mark o2 expired 10 minutes ago (inside 120m grace)
            now = int(time.time())
            await db._run_db(
                lambda: (
                    db._conn.execute("UPDATE orders SET status='EXPIRED', expires_at=? WHERE id=?", (now - 600, o2["id"])),
                    db._conn.commit(),
                )
            )
            # Without grace -> closed; with grace=120 -> accepted!
            self.assertEqual(await db.submit_payment_proof(o2["id"], 10, "fid2", 2, unique_id="u2", grace_minutes=0), "closed")
            self.assertEqual(await db.submit_payment_proof(o2["id"], 10, "fid2", 2, unique_id="u2", grace_minutes=120), "ok")

            # H2 dHash duplicate visual screenshot detection across different file_unique_ids
            self.assertIsNone(await db.check_and_record_proof_dhash("0123456789abcdef", o2["id"], o2["order_code"]))
            dup = await db.check_and_record_proof_dhash("0123456789abcdef", o1["id"], o1["order_code"])
            self.assertIsNotNone(dup)
            self.assertEqual(dup["order_code"], o2["order_code"])
        finally:
            db.close()

    async def test_m1_concurrent_delivery_sends_only_once(self) -> None:
        db = Database(":memory:", RedeemCrypto(SECRET))
        try:
            pid = await seed(db, 2)
            o = await db.create_order(10, 10, pid, "BINANCE_PAY", 15)
            ful = await db.fulfill_order_atomic(o["id"], "PAY:D1", "D1", "BINANCE_PAY", "4.00")

            class SlowBot(FakeBot):
                async def send_photo(self, **kw):
                    await asyncio.sleep(0.05)
                    return await super().send_photo(**kw)

            bot = SlowBot()
            ver = PaymentVerifier(db, FakeBinance(), make_settings())
            r1, r2 = await asyncio.gather(
                ver.deliver_and_mark(bot, ful["order"], ful["qr_items"]),
                ver.deliver_and_mark(bot, ful["order"], ful["qr_items"]),
            )
            self.assertEqual([r1, r2].count(True), 1)
            self.assertEqual(len(bot.photos), 1)
        finally:
            db.close()

    async def test_m3_per_user_coupon_and_m10_staff_whitelist(self) -> None:
        self.assertTrue(_staff_allowed_cb("a:stock"))
        self.assertFalse(_staff_allowed_cb("a:stock_wipe"))
        self.assertFalse(_staff_allowed_cb("a:bak:full"))

        db = Database(":memory:", RedeemCrypto(SECRET))
        try:
            pid = await seed(db, 3)
            await db.upsert_user(11, "u11", "U11")
            await db.create_coupon("ONCE10", "PERCENT", Decimal("10"), max_uses=0, valid_days=30)
            await db.adjust_wallet(10, Decimal("20.00"), "TOPUP", "t")
            await db.adjust_wallet(11, Decimal("20.00"), "TOPUP", "t")

            r1 = await db.purchase_with_wallet_atomic(10, 10, pid, "en", coupon_code="ONCE10")
            self.assertEqual(r1["order"]["coupon_code"], "ONCE10")
            _, st_again = await db.validate_coupon("ONCE10", Decimal("4.00"), user_id=10)
            self.assertEqual(st_again, "already_used")
            _, st_other = await db.validate_coupon("ONCE10", Decimal("4.00"), user_id=11)
            self.assertEqual(st_other, "ok")
        finally:
            db.close()

    async def test_f2_waitlist_restock_and_f7_digest(self) -> None:
        db = Database(":memory:", RedeemCrypto(SECRET))
        try:
            pid = await seed(db, 1)
            await db.clear_available_stock(pid)
            self.assertTrue(await db.add_to_waitlist(10, pid))
            self.assertFalse(await db.add_to_waitlist(10, pid))
            self.assertEqual(await db.get_restocked_waitlist_product_ids(), [])

            await db.add_qr_texts_bulk(pid, ["LPA:1$smdp$RESTOCK1"], added_by=1)
            self.assertEqual(await db.get_restocked_waitlist_product_ids(), [pid])

            bot = FakeBot()
            ver = PaymentVerifier(db, FakeBinance(), make_settings())
            sent = await ver.notify_waitlist_for_product(bot, pid)
            self.assertEqual(sent, 1)
            self.assertEqual(await db.count_waitlist(pid), 0)

            txt = await build_digest_text(db, make_settings(), ver)
            self.assertIn("Muhtasari wa Duka", txt)
        finally:
            db.close()


    async def test_f4_refund_paid_no_stock_and_l7_unmatched_and_ban_cleanup(self) -> None:
        db = Database(":memory:", RedeemCrypto(SECRET))
        try:
            pid = await seed(db, 1)
            # 1) Create USDT order, then clear stock before fulfillment -> PAID_NO_STOCK
            o_usdt = await db.create_order(10, 10, pid, "BINANCE_PAY", 15)
            await db.clear_available_stock(pid)
            ful = await db.fulfill_order_atomic(o_usdt["id"], "PAY:NS1", "NS1", "BINANCE_PAY", "4.00")
            self.assertTrue(ful["out_of_stock"])

            r1 = await db.refund_paid_no_stock_to_wallet_atomic(o_usdt["id"])
            self.assertIsNotNone(r1)
            self.assertEqual(r1["refund_usdt"], Decimal("4.00"))
            self.assertEqual(await db.get_wallet_balance_usdt(10), Decimal("4.00"))
            # Double-tap safety
            self.assertIsNone(await db.refund_paid_no_stock_to_wallet_atomic(o_usdt["id"]))

            # 2) Selcom PAID_NO_STOCK with fixed TZS price converts to USDT at rate
            await db.add_qr_texts_bulk(pid, ["LPA:1$smdp$S1"], added_by=1)
            await db.set_setting("usdt_tzs_rate", "2500")
            await db.set_product_tzs_price(pid, 5000)
            o_tzs = await db.create_order(10, 10, pid, "SELCOM_LIPA", 60, default_tzs_rate=2500)
            self.assertEqual(o_tzs["expected_amount_tzs"], 5000)
            await db.submit_payment_proof(o_tzs["id"], 10, "fid", 2, unique_id="uq1")
            await db.clear_available_stock(pid)
            app_res = await db.approve_manual_order_atomic(o_tzs["id"], admin_id=1)
            self.assertTrue(app_res["out_of_stock"])
            r2 = await db.refund_paid_no_stock_to_wallet_atomic(o_tzs["id"], default_tzs_rate=2500)
            self.assertEqual(r2["refund_usdt"], Decimal("2.00"))
            self.assertEqual(await db.get_wallet_balance_usdt(10), Decimal("6.00"))

            # 3) L7 Unmatched deposits list & dismiss
            await db.record_and_claim_unmatched_alert("PAY:UM1", "UM1", "BINANCE_PAY", "9.00", "Sender", 0, 0)
            items = await db.list_unmatched_deposits()
            self.assertEqual(len(items), 1)
            gone = await db.dismiss_unmatched_deposit(items[0]["rid"])
            self.assertIsNotNone(gone)
            self.assertEqual(await db.list_unmatched_deposits(), [])

            # 4) Ban cancels PENDING orders & closes OPEN support thread
            await db.add_qr_texts_bulk(pid, ["LPA:1$smdp$S2"], added_by=1)
            o_pen = await db.create_order(10, 10, pid, "BINANCE_PAY", 15)
            await db.add_support_message(10, "CUSTOMER", "Help me")
            await db.ban_user(10, "spam")
            self.assertEqual((await db.get_order(o_pen["id"]))["status"], "CANCELLED")
            th = await db.get_support_thread(10)
            self.assertEqual(th["status"], "CLOSED")
        finally:
            db.close()

    async def test_m8_housekeeping_decoupled_and_m6_safe_persistence(self) -> None:
        from app.main import SafePicklePersistence
        import tempfile, pickle, os

        db = Database(":memory:", RedeemCrypto(SECRET))
        try:
            ver = PaymentVerifier(db, FakeBinance(), make_settings())
            bot = FakeBot()
            # Hold _housekeeping_lock; customer Verify must NOT block on it
            async with ver._housekeeping_lock:
                res = await asyncio.wait_for(ver.refresh_for_customer(bot), timeout=1.0)
                self.assertIn("matched_ids", res)
        finally:
            db.close()

        with tempfile.TemporaryDirectory() as td:
            pfile = os.path.join(td, "p.pickle")
            p = SafePicklePersistence(filepath=pfile)
            await p.update_user_data(1, {"admin_state": {"action": "upload_qr"}, "ban_await": True, "lang_pref": "sw"})
            await p.flush()
            p2 = SafePicklePersistence(filepath=pfile)
            loaded = await p2.get_user_data()
            self.assertNotIn("admin_state", loaded[1])
            self.assertNotIn("ban_await", loaded[1])
            self.assertEqual(loaded[1]["lang_pref"], "sw")


    async def test_f3_wallet_topup_binance_bep20_selcom_and_cross_table_antireuse(self) -> None:
        db = Database(":memory:", RedeemCrypto(SECRET))
        try:
            pid = await seed(db, 2)
            # 1) Binance Pay Top-Up via Note auto-verify
            tp_pay = await db.create_wallet_topup(10, 10, Decimal("10.00"), "BINANCE_PAY", 15)
            tx_pay = IncomingTx(
                tx_uid="PAY:TP_NOTE_1",
                raw_tx_id="TP_NOTE_1",
                source="BINANCE_PAY",
                amount=Decimal("10.00"),
                timestamp_ms=int(time.time() * 1000),
                note=f"Topup {tp_pay['topup_code']}",
            )
            ver = PaymentVerifier(db, FakeBinance(pay=[tx_pay]), make_settings())
            bot = FakeBot()
            await ver.process_pending_orders(bot)
            self.assertEqual((await db.get_topup(tp_pay["id"]))["status"], "PAID")
            self.assertEqual(await db.get_wallet_balance_usdt(10), Decimal("10.00"))

            # Cross-table anti-double-claim: same TX cannot pay an order!
            o1 = await db.create_order(10, 10, pid, "BINANCE_PAY", 15)
            self.assertIsNone(await db.fulfill_order_atomic(o1["id"], "PAY:TP_NOTE_1", "TP_NOTE_1", "BINANCE_PAY", "4.00"))
            self.assertTrue(await db.is_tx_used("PAY:TP_NOTE_1"))

            # 2) BEP20 Top-Up with exact price + minor fee tolerance
            tp_bep = await db.create_wallet_topup(10, 10, Decimal("5.00"), "BEP20", 15)
            self.assertEqual(tp_bep["expected_amount"], "5.00")
            h_bep = "0x" + "c" * 64
            self.assertEqual(await db.submit_tx_to_topup(tp_bep["id"], 10, h_bep), "ok")
            tx_bep = IncomingTx(
                tx_uid=f"CHAIN:{h_bep}",
                raw_tx_id=h_bep,
                source="BEP20",
                amount=Decimal("4.97"),
                timestamp_ms=int(time.time() * 1000),
                address=make_settings().usdt_bep20_address,
                status=1,
                canonical_id=h_bep,
            )
            ver2 = PaymentVerifier(db, FakeBinance(chain=[tx_bep]), make_settings())
            await ver2.process_pending_orders(bot)
            self.assertEqual((await db.get_topup(tp_bep["id"]))["status"], "PAID")
            self.assertEqual(await db.get_wallet_balance_usdt(10), Decimal("14.97"))

            # 3) Selcom Manual Top-Up approval + Staff blocked by whitelist
            self.assertFalse(_staff_allowed_cb("a:wt:ok:1"))
            tp_sel = await db.create_wallet_topup(10, 10, Decimal("2.00"), "SELCOM_LIPA", 60, default_tzs_rate=2500)
            self.assertEqual(tp_sel["expected_amount_tzs"], 5000)
            self.assertEqual(await db.submit_topup_proof(tp_sel["id"], 10, "fid_tp", 2, unique_id="u_tp1"), "ok")
            # Duplicate screenshot blocked on an order too!
            o_sel = await db.create_order(10, 10, pid, "SELCOM_LIPA", 60)
            self.assertIsNone(await db.check_and_record_proof_dhash("fedcba9876543210", -tp_sel["id"], tp_sel["topup_code"]))
            dup_cross = await db.check_and_record_proof_dhash("fedcba9876543210", o_sel["id"], o_sel["order_code"])
            self.assertIsNotNone(dup_cross)
            self.assertEqual(dup_cross["order_code"], tp_sel["topup_code"])

            app_tp = await db.approve_manual_topup_atomic(tp_sel["id"], admin_id=1)
            self.assertIsNotNone(app_tp)
            self.assertEqual(await db.get_wallet_balance_usdt(10), Decimal("16.97"))
            self.assertIsNone(await db.approve_manual_topup_atomic(tp_sel["id"], admin_id=1))  # double-tap safe
        finally:
            db.close()


    async def test_wave9_bundle_discounts_batches_feedback_and_renew(self) -> None:
        from app.pricing import parse_bundle_tiers, resolve_qty_pricing

        tiers = parse_bundle_tiers("3:5,5:10")
        self.assertEqual(tiers, [(3, 5), (5, 10)])
        p1 = resolve_qty_pricing("4.00", 3, vip_pct=0, bundle_tiers=tiers)
        self.assertEqual(p1.source, "BUNDLE")
        self.assertEqual(p1.subtotal_usdt, Decimal("11.40"))
        # Higher VIP wins over bundle (no double-stacking)
        p2 = resolve_qty_pricing("4.00", 3, vip_pct=15, bundle_tiers=tiers)
        self.assertEqual(p2.source, "VIP")
        self.assertEqual(p2.effective_pct, 15)

        db = Database(":memory:", RedeemCrypto(SECRET))
        try:
            pid = await seed(db, 6)
            await db.set_setting("bundle_tiers", "3:10")
            await db.adjust_wallet(10, Decimal("50.00"), "TOPUP", "t")
            wres = await db.purchase_with_wallet_atomic(10, 10, pid, "en", quantity=3)
            self.assertTrue(wres["ok"])
            self.assertEqual(wres["order"]["expected_amount"], "10.80")  # 3 * 4.00 * 0.90

            # Supplier Batch Tagging + 1-Tap Disable
            added, _, codes = await db.add_qr_texts_bulk(pid, ["LPA:1$s$BAT1", "LPA:1$s$BAT2"], added_by=1)
            self.assertEqual(added, 2)
            self.assertEqual(await db.set_stock_batch_tag([sid for sid, _ in codes], "SupX-Nov"), 2)
            batches = await db.list_stock_batches()
            self.assertEqual(batches[0]["batch_tag"], "SupX-Nov")
            self.assertEqual(batches[0]["avail"], 2)
            self.assertEqual(await db.disable_stock_batch("SupX-Nov"), 2)
            batches2 = await db.list_stock_batches()
            self.assertEqual(batches2[0]["avail"], 0)
            self.assertEqual(batches2[0]["dis"], 2)

            # Post-Purchase Feedback + Renew Reminder (F9)
            oid = wres["order"]["id"]
            now = int(time.time())
            await db.update_product_validity_days(pid, 7)
            # 3h after delivery -> too early for 24h feedback
            await db._run_db(
                lambda: (
                    db._conn.execute("UPDATE orders SET delivered_at = ? WHERE id = ?", (now - 10800, oid)),
                    db._conn.commit(),
                )
            )
            self.assertEqual(await db.get_feedback_candidates(), [])
            # 25h after delivery -> inside 24h-72h feedback window
            await db._run_db(
                lambda: (
                    db._conn.execute("UPDATE orders SET delivered_at = ? WHERE id = ?", (now - 90000, oid)),
                    db._conn.commit(),
                )
            )
            fb_cands = await db.get_feedback_candidates()
            self.assertEqual([c["id"] for c in fb_cands], [oid])
            self.assertTrue(await db.mark_feedback_sent(oid))
            self.assertIsNotNone(await db.record_order_feedback(oid, 10, 1))
            self.assertEqual((await db.get_feedback_stats())["good"], 1)

            # Simulate 6.5 days after delivery -> inside 7-day plan renewal window
            await db._run_db(
                lambda: (
                    db._conn.execute("UPDATE orders SET delivered_at = ? WHERE id = ?", (now - int(6.5 * 86400), oid)),
                    db._conn.commit(),
                )
            )
            rn_cands = await db.get_renew_candidates()
            self.assertEqual([c["id"] for c in rn_cands], [oid])
            self.assertTrue(await db.mark_renew_reminded(oid))
            self.assertEqual(await db.get_renew_candidates(), [])
        finally:
            db.close()


    async def test_wave10_reseller_bulk_fraud_monitor_and_totp_2fa(self) -> None:
        from app.totp import generate_totp_secret, otpauth_uri, totp_at, verify_totp

        # F6: RFC 6238 TOTP round-trip + clock drift window + bad code rejection
        sec = generate_totp_secret()
        self.assertGreaterEqual(len(sec), 26)
        now_t = 1_760_000_000
        code_now = totp_at(sec, ts=now_t)
        code_prev = totp_at(sec, ts=now_t - 30)
        code_old = totp_at(sec, ts=now_t - 120)
        self.assertTrue(verify_totp(sec, code_now, ts=now_t))
        self.assertTrue(verify_totp(sec, code_prev, ts=now_t))
        self.assertFalse(verify_totp(sec, code_old, ts=now_t))
        self.assertFalse(verify_totp(sec, "000000" if code_now != "000000" else "999999", ts=now_t))
        self.assertIn(f"secret={sec}", otpauth_uri(sec, "Owner", "DukaBot"))

        db = Database(":memory:", RedeemCrypto(SECRET))
        try:
            pid = await seed(db, 15)
            # Non-reseller cannot use bulk reseller endpoint
            r_no = await db.reseller_bulk_purchase_atomic(10, 10, pid, 12)
            self.assertEqual(r_no["error"], "not_reseller")

            # VIP reseller (-20%) buys 12x at once via Wallet
            await db.set_user_reseller_discount(10, 20)
            await db.adjust_wallet(10, Decimal("100.00"), "TOPUP", "vip")
            r_ok = await db.reseller_bulk_purchase_atomic(10, 10, pid, 12)
            self.assertTrue(r_ok["ok"])
            self.assertEqual(len(r_ok["qr_items"]), 12)
            self.assertEqual(r_ok["order"]["expected_amount"], "38.40")  # 12 * 4.00 * 0.80
            self.assertEqual(r_ok["remaining_stock"], 3)
            self.assertEqual(len(await db.get_reseller_orders_export(10)), 1)

            # F5: Fraud monitor metrics populate cleanly
            fm = await db.get_fraud_metrics()
            self.assertGreaterEqual(fm["new_users_24h"], 1)
            self.assertEqual(fm["banned_users"], 0)
            self.assertIn("dup_proof_hashes", fm)
        finally:
            db.close()


if __name__ == "__main__":
    unittest.main()
