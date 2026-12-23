"""Permanent regression tests covering Security & Reliability Fixes #1 through #7."""
from __future__ import annotations

import os
import tarfile
import tempfile
import time
import types
import unittest
from decimal import Decimal
from unittest.mock import patch

from telegram.error import BadRequest, Forbidden

from app.binance_api import BinanceAPIError, BinanceClient, IncomingTx
from app.config import apply_db_overrides, encrypt_secret
from app.database import Database
from app.envcrypt import decrypt_bytes
from app.handlers.admin import (
    _ENV_KEYS,
    _build_full_backup,
    _render_item,
    _render_product_card,
    clear_all_admin_states,
)
from app.handlers.broadcast import _bc_state, _run_broadcast_task
from app.handlers.ops import _render_health
from app.handlers.support import support_group_reply_handler
from app.redeem import RedeemCrypto, normalize_code
from app.verifier import PaymentVerifier

TEST_SECRET = "test-secret-0123456789abcdefghijklmnopqrstuvwxyz"


class TestSecurityAndFixes(unittest.IsolatedAsyncioTestCase):
    # ---- Fix #1: Encrypted Backups, ADMIN_ID fallback, No Double DB, No backups/ ----
    def test_fix1_backup_encryption_and_exclusions(self) -> None:
        self.assertNotIn("BACKUP_PASSPHRASE", _ENV_KEYS)
        env_patch = {
            "BOT_TOKEN": "123456789:TEST_TOKEN_SECRET_VALUE_00000000000000",
            "ADMIN_IDS": "",
            "ADMIN_ID": "777888999",
            "BACKUP_PASSPHRASE": "TopSecretPass#2026!",
        }
        with patch.dict(os.environ, env_patch, clear=False), tempfile.TemporaryDirectory() as td:
            fake_db = os.path.join(td, "esim_bot.db")
            with open(fake_db, "wb") as f:
                f.write(b"SQLite-dummy")
            with open(os.path.join(td, ".esim_backup_dup.db"), "wb") as f:
                f.write(b"DUP")
            with open(os.path.join(td, ".redeem_secret"), "wb") as f:
                f.write(b"redeem-secret-raw-bytes-1234567890")

            out_enc = os.path.join(td, "with_pass.tar.gz")
            has_enc = _build_full_backup(fake_db, out_enc, passphrase="TopSecretPass#2026!", include_data=True)
            self.assertTrue(has_enc)
            with tarfile.open(out_enc, "r:gz") as tf:
                names = set(tf.getnames())
                self.assertNotIn(".env", names)
                self.assertNotIn("data/.redeem_secret", names)
                self.assertNotIn("data/.esim_backup_dup.db", names)
                self.assertFalse(any(n == "backups" or n.startswith("backups/") for n in names))
                self.assertIn("env.enc", names)
                self.assertIn("data/.redeem_secret.enc", names)
                self.assertIn("data/esim_bot.db.enc", names)
                self.assertNotIn("data/esim_bot.db", names)

                env_plain = decrypt_bytes(tf.extractfile("env.enc").read(), "TopSecretPass#2026!").decode("utf-8")
                self.assertIn("BOT_TOKEN=", env_plain)
                self.assertIn("ADMIN_IDS=777888999", env_plain)
                self.assertNotIn("BACKUP_PASSPHRASE=", env_plain)
                sec_plain = decrypt_bytes(tf.extractfile("data/.redeem_secret.enc").read(), "TopSecretPass#2026!")
                self.assertEqual(sec_plain, b"redeem-secret-raw-bytes-1234567890")
                db_plain = decrypt_bytes(tf.extractfile("data/esim_bot.db.enc").read(), "TopSecretPass#2026!")
                self.assertEqual(db_plain, b"SQLite-dummy")

            out_no = os.path.join(td, "no_pass.tar.gz")
            has_enc2 = _build_full_backup(fake_db, out_no, passphrase="", include_data=True)
            self.assertFalse(has_enc2)
            with tarfile.open(out_no, "r:gz") as tf:
                names2 = set(tf.getnames())
                self.assertNotIn(".env", names2)
                self.assertNotIn("env.enc", names2)
                self.assertNotIn("data/.redeem_secret", names2)
                self.assertNotIn("data/.redeem_secret.enc", names2)
                self.assertIn("data/esim_bot.db", names2)

    # ---- Fix #2: Staff Stock Masking & Support Group Operator Guard ----
    async def test_fix2_staff_masking_and_support_auth(self) -> None:
        db = Database(":memory:", RedeemCrypto(TEST_SECRET))
        try:
            pid = (await db.list_products(include_inactive=True))[0]["id"]
            await db.add_qr_texts_bulk(pid, ["LPA:1$SMDP.TEST$SECRET-CODE-999"], added_by=1)
            iid = (await db.list_stock_items(pid, "a"))[0][0]["id"]

            txt_owner, _ = await _render_item(db, iid, "a:stock", is_owner=True)
            txt_staff, _ = await _render_item(db, iid, "a:stock", is_owner=False)
            self.assertIn("SECRET-CODE-999", txt_owner)
            self.assertNotIn("SECRET-CODE-999", txt_staff)

            called = []
            fake_settings = types.SimpleNamespace(is_operator=lambda uid: uid == 999)
            fake_bot = types.SimpleNamespace(send_message=lambda **kw: called.append(kw))
            fake_ctx = types.SimpleNamespace(
                application=types.SimpleNamespace(bot_data={"db": db, "settings": fake_settings}),
                bot=fake_bot,
            )
            fake_update = types.SimpleNamespace(
                effective_message=types.SimpleNamespace(message_thread_id=10, text="Scam reply"),
                effective_chat=types.SimpleNamespace(id=-100123456),
                effective_user=types.SimpleNamespace(id=55555, is_bot=False),
            )
            await support_group_reply_handler(fake_update, fake_ctx)
            self.assertEqual(called, [])
        finally:
            db.close()

    # ---- Fix #3: BEP20 Unique Decimals Anti-Theft/Anti-DoS & Exclusive Binance ID ----
    async def test_fix3_bep20_antitheft_and_binance_id_lock(self) -> None:
        db = Database(":memory:", RedeemCrypto(TEST_SECRET))
        try:
            await db.upsert_user(101, "victim", "Victim")
            await db.upsert_user(202, "attacker", "Attacker")
            self.assertTrue(await db.set_user_binance_id(101, "555123456"))
            self.assertFalse(await db.set_user_binance_id(202, "555123456"))

            pid = (await db.list_products(include_inactive=True))[0]["id"]
            await db.add_qr_texts_bulk(pid, ["LPA:1$SMDP$B1", "LPA:1$SMDP$B2"], added_by=1)

            ord_vic = await db.create_order(101, 101, pid, "BEP20", expire_minutes=15)
            amt_vic = Decimal(ord_vic["expected_amount"])
            self.assertEqual(amt_vic, Decimal("1.00"))

            class FakeBin:
                def __init__(self, txs): self.txs = txs
                def fetch_binance_pay_incoming_usdt(self, *a, **kw): return []
                def fetch_onchain_usdt_deposits(self, *a, **kw): return self.txs

            class FakeBot:
                async def send_message(self, **kw): return types.SimpleNamespace(message_id=1)
                async def send_photo(self, **kw): return types.SimpleNamespace(photo=[])
                async def edit_message_text(self, **kw): return None

            st = types.SimpleNamespace(
                admin_ids=(1,),
                usdt_bep20_address="0x1111111111111111111111111111111111111111",
                late_payment_grace_minutes=120,
                order_expire_minutes=15,
                selcom_order_expire_minutes=60,
                low_stock_threshold=5,
                support_contact="@Support",
                display_timezone="Africa/Dar_es_Salaam",
                has_binance=False,
            )

            tx_short = IncomingTx(
                tx_uid="CHAIN:0x" + "9" * 64,
                raw_tx_id="0x" + "9" * 64,
                source="BEP20",
                amount=Decimal("0.80"),
                timestamp_ms=ord_vic["created_at"] * 1000 + 2000,
                address="0x1111111111111111111111111111111111111111",
                status=1,
                canonical_id="0x" + "9" * 64,
            )
            ver_bad = PaymentVerifier(db, FakeBin([tx_short]), st)
            bot = FakeBot()
            self.assertEqual(await db.submit_tx_to_order(ord_vic["id"], 101, tx_short.canonical_id), "ok")
            r_bad = await ver_bad.process_pending_orders(bot)
            self.assertNotIn(ord_vic["id"], r_bad["matched_ids"])

            txid = "0x" + "b" * 64
            tx_fee = IncomingTx(
                tx_uid=f"CHAIN:{txid}",
                raw_tx_id=txid,
                source="BEP20",
                amount=Decimal("0.97"),
                timestamp_ms=ord_vic["created_at"] * 1000 + 5000,
                address="0x1111111111111111111111111111111111111111",
                status=1,
                canonical_id=txid,
            )
            ver = PaymentVerifier(db, FakeBin([tx_fee]), st)
            self.assertEqual(await db.submit_tx_to_order(ord_vic["id"], 101, txid), "ok")
            r2 = await ver.process_pending_orders(bot)
            self.assertIn(ord_vic["id"], r2["matched_ids"])
        finally:
            db.close()

    # ---- Fix #4: Atomic Overpay, Per-Item Delivery Retry, API Fail Alerts, Unmatched Alerts ----
    async def test_fix4_delivery_overpay_and_alerts(self) -> None:
        db = Database(":memory:", RedeemCrypto(TEST_SECRET))
        try:
            await db.upsert_user(101, "buyer1", "Buyer One")
            await db.set_user_binance_id(101, "987654321")
            pid = (await db.list_products(include_inactive=True))[0]["id"]
            await db.add_qr_texts_bulk(pid, ["LPA:1$SMDP$C1", "LPA:1$SMDP$C2", "LPA:1$SMDP$C3"], added_by=1)

            o1 = await db.create_order(101, 101, pid, "BINANCE_PAY", expire_minutes=15, quantity=2, payer_binance_id="987654321")
            res = await db.fulfill_order_atomic(o1["id"], "PAY:OP1", "OP1", "BINANCE_PAY", "3.50")
            self.assertEqual(res["overpay_credited"], Decimal("1.50"))
            self.assertEqual(await db.get_wallet_balance_usdt(101), Decimal("1.50"))

            sent_caps = []
            fail_once = {"flag": True}

            class FlakyBot:
                def __init__(self): self.alerts = []
                async def send_photo(self, **kw):
                    if len(sent_caps) == 1 and fail_once["flag"]:
                        fail_once["flag"] = False
                        raise RuntimeError("boom")
                    sent_caps.append(kw.get("caption", ""))
                    return types.SimpleNamespace(photo=[])
                async def send_message(self, **kw):
                    self.alerts.append(kw.get("text", ""))
                    return types.SimpleNamespace(message_id=1)
                async def edit_message_text(self, **kw): return None

            class FailBin:
                def fetch_binance_pay_incoming_usdt(self, *a, **kw): raise BinanceAPIError("key error", code=-2015)
                def fetch_onchain_usdt_deposits(self, *a, **kw): return []

            st = types.SimpleNamespace(
                admin_ids=(1,),
                usdt_bep20_address="0x1111111111111111111111111111111111111111",
                late_payment_grace_minutes=120,
                order_expire_minutes=15,
                selcom_order_expire_minutes=60,
                low_stock_threshold=5,
                support_contact="@Support",
                display_timezone="Africa/Dar_es_Salaam",
                has_binance=False,
            )
            bot = FlakyBot()
            ver = PaymentVerifier(db, FailBin(), st)

            self.assertFalse(await ver.deliver_and_mark(bot, res["order"], res["qr_items"]))
            self.assertEqual(len(sent_caps), 1)
            self.assertEqual(await ver.retry_undelivered(bot), 1)
            self.assertEqual(len(sent_caps), 2)
            self.assertIn("2/2", sent_caps[1])

            o2 = await db.create_order(101, 101, pid, "BINANCE_PAY", expire_minutes=15, payer_binance_id="987654321")
            bot.alerts.clear()
            for _ in range(3):
                await ver.process_pending_orders(bot)
            self.assertTrue(any("Binance API Failing (3x" in a for a in bot.alerts))

            now_ms = int(time.time() * 1000)
            ver._boot_ts_ms = now_ms - 600_000
            unmatched = IncomingTx("PAY:U9", "U9", "BINANCE_PAY", Decimal("5.00"), now_ms - 300_000, "B1", payer_ids=("987654321",))
            await db.cancel_order(o2["id"], 101)
            st.has_binance = True
            st.enabled_payment_methods = lambda: ["BINANCE_PAY"]
            ver._last_unmatched_sweep = 0.0
            ver.binance = types.SimpleNamespace(
                fetch_binance_pay_incoming_usdt=lambda *a, **kw: [unmatched],
                fetch_onchain_usdt_deposits=lambda *a, **kw: [],
            )
            bot.alerts.clear()
            await ver.process_pending_orders(bot)
            self.assertTrue(any("Binance API Recovered" in a for a in bot.alerts))
            self.assertTrue(any("Unmatched BINANCE_PAY Deposit" in a for a in bot.alerts))
        finally:
            db.close()

    # ---- Fix #5: synchronous=FULL, M3 no silent wipe, M8 anti-spam, WALLET referral, Welcome ownership ----
    async def test_fix5_db_safety_and_business_rules(self) -> None:
        s = types.SimpleNamespace(
            redeem_secret=TEST_SECRET,
            binance_api_key="ORIG_KEY",
            binance_api_secret="ORIG_SEC",
        )
        bad_enc = "ENC:" + encrypt_secret("NEW", "other-wrong-secret-0123456789abcdefghijk")
        apply_db_overrides(s, {"cfg:binance_api_key": bad_enc, "cfg:binance_api_secret": ""})
        self.assertEqual(s.binance_api_key, "ORIG_KEY")
        self.assertEqual(s.binance_api_secret, "")

        rc = RedeemCrypto(TEST_SECRET)
        db = Database(":memory:", rc)
        try:
            self.assertEqual(db._conn.execute("PRAGMA synchronous").fetchone()[0], 2)
            await db.upsert_user(10, "ref", "Ref")
            await db.upsert_user(20, "buy", "Buy")
            await db.upsert_user(30, "oth", "Oth")
            self.assertTrue(await db.set_referrer_if_new(20, 10))

            pid = (await db.list_products(include_inactive=True))[0]["id"]
            await db.add_qr_texts_bulk(pid, ["LPA:1$SMDP$D1", "LPA:1$SMDP$D2"], added_by=1)

            for _ in range(6):
                self.assertIsNotNone(await db.create_order(20, 20, pid, "BINANCE_PAY", 15, max_unpaid=5))

            await db.adjust_wallet(20, Decimal("5.00"), "TOPUP", "T")
            wres = await db.purchase_with_wallet_atomic(20, 20, pid)
            self.assertTrue(wres["ok"])
            self.assertIsNone(await db.credit_referral_commission(wres["order"]["id"]))

            iid = (await db.list_stock_items(pid, "a"))[0][0]["id"]
            await db.set_reserve_for_redeem(iid, True)
            code = await db.claim_new_user_redeem_code(20)
            h = rc.hash_code(normalize_code(code))
            self.assertIsNone(await db.redeem_claim(h, 30, 30))
            self.assertIsNotNone(await db.redeem_claim(h, 20, 20))
        finally:
            db.close()

    # ---- Fix #6: BinanceClient Session close, _render_product_card, clear_all_admin_states ----
    async def test_fix6_binance_client_and_admin_ux(self) -> None:
        client = BinanceClient("k1", "s1")
        s1 = client._session()
        closed = {"flag": False}
        orig_close = s1.close
        s1.close = lambda: (closed.__setitem__("flag", True), orig_close())
        client.update_credentials("k2", "s2")
        s2 = client._session()
        self.assertTrue(closed["flag"])
        self.assertEqual(s2.headers["X-MBX-APIKEY"], "k2")

        db = Database(":memory:", RedeemCrypto(TEST_SECRET))
        try:
            pid = (await db.list_products(include_inactive=True))[0]["id"]
            await db.set_product_tzs_price(pid, 15000)
            prod = await db.get_product(pid)
            st = types.SimpleNamespace(enabled_payment_methods=lambda: ["SELCOM_LIPA"], usdt_to_tzs_rate=2700)
            card = await _render_product_card(db, st, prod)
            self.assertIn("15,000 TZS (fixed)", card)
        finally:
            db.close()

        ctx = types.SimpleNamespace(user_data={"admin_state": {}, "broadcast_state": {}, "ban_await": True, "keep": 1})
        clear_all_admin_states(ctx)
        self.assertEqual(list(ctx.user_data.keys()), ["keep"])

    # ---- Fix #7: Off-loop bulk upload, Broadcast smart-skip & abort, /health scan line ----
    async def test_fix7_bulk_broadcast_and_health(self) -> None:
        db = Database(":memory:", RedeemCrypto(TEST_SECRET))
        try:
            pid = (await db.list_products(include_inactive=True))[0]["id"]
            added, skipped, _ = await db.add_qr_texts_bulk(
                pid, [f"LPA:1$SMDP$E{i}" for i in range(60)] + ["LPA:1$SMDP$E0"], added_by=1
            )
            self.assertEqual((added, skipped), (60, 1))

            await db.upsert_user(1001, "u1", "U1")
            await db.upsert_user(1002, "u2", "U2")

            class FakeBot:
                def __init__(self, del_src=False):
                    self.sent, self.edits, self.del_src = [], [], del_src
                async def copy_message(self, chat_id, from_chat_id, message_id):
                    if self.del_src:
                        raise BadRequest("Message to copy not found")
                    if chat_id == 1002:
                        raise Forbidden("bot was blocked by the user")
                    self.sent.append(chat_id)
                async def edit_message_text(self, **kw): self.edits.append(kw.get("text", ""))
                async def send_message(self, **kw): self.edits.append(kw.get("text", ""))

            st = types.SimpleNamespace(
                is_owner=lambda u: True, is_staff=lambda u: False,
                store_name="Store", db_path=":memory:", display_timezone="Africa/Dar_es_Salaam", has_binance=True,
            )
            actor = types.SimpleNamespace(id=1, username="own", full_name="Owner")
            bc_rt = _bc_state({})
            b1 = FakeBot()
            await _run_broadcast_task(b1, db, st, actor, "ALL", 1, 10, 1, 11, bc_rt)
            self.assertEqual(b1.sent, [1001])
            self.assertEqual(await db.get_broadcast_recipients("ALL"), [1001])
            await db.upsert_user(1002, "u2", "U2")
            self.assertEqual(await db.get_broadcast_recipients("ALL"), [1001, 1002])

            b2 = FakeBot(del_src=True)
            await _run_broadcast_task(b2, db, st, actor, "ALL", 1, 10, 1, 11, bc_rt)
            self.assertTrue(any("Imesimamishwa" in e for e in b2.edits))

            fake_ver = types.SimpleNamespace(
                get_binance_status=lambda: {"last_success_ts": int(time.time()), "last_error": None, "fail_streak": 1}
            )
            htxt = await _render_health(db, None, st, job_queue=None, verifier=fake_ver)
            self.assertIn("Last Scan OK:", htxt)
            self.assertIn("streak=1", htxt)
        finally:
            db.close()


if __name__ == "__main__":
    unittest.main()
