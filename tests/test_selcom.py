"""Selcom Lipa Namba: manual TZS payment (screenshot + admin approval)."""
import os
import sqlite3
import tempfile
import time

from tests.helpers import FakeBinance, SECRET, make_db, make_settings, run, seed
from app.database import Database, ManualApprovalLimit, OrderLimitReached
from app.redeem import RedeemCrypto
from app.selcom import close_review_messages, compute_tzs_amount, fmt_tzs, notify_admins_proof, order_amount_text
from app.verifier import PaymentVerifier


class SBot:
    """FakeBot with the extra calls the manual flow uses."""

    def __init__(self, fail_photo_for=()):
        self.sent, self.photos, self.captions, self.markups = [], [], [], []
        self.fail_photo_for = set(fail_photo_for)
        self._n = 100

    async def send_message(self, **kw):
        self.sent.append(kw)
        return type("M", (), {"message_id": len(self.sent)})()

    async def edit_message_text(self, **kw):
        pass

    async def edit_message_reply_markup(self, **kw):
        self.markups.append(kw)

    async def send_photo(self, **kw):
        from telegram.error import TelegramError
        if kw.get("chat_id") in self.fail_photo_for:
            raise TelegramError("blocked")
        self.photos.append(kw)
        self._n += 1
        return type("M", (), {"message_id": self._n, "photo": []})()

    async def send_document(self, **kw):
        from telegram.error import TelegramError
        if kw.get("chat_id") in self.fail_photo_for:
            raise TelegramError("blocked")
        self.photos.append(kw)
        self._n += 1
        return type("M", (), {"message_id": self._n})()

    async def edit_message_caption(self, **kw):
        self.captions.append(kw)


def _verifier(db, **over):
    return PaymentVerifier(db=db, binance=FakeBinance(), settings=make_settings(selcom_lipa_number="70001264", **over))


async def _awaiting_order(db, pid, user=10, file_id="proof1"):
    o = await db.create_order(user, user, pid, "SELCOM_LIPA", 60)
    assert await db.submit_payment_proof(o["id"], user, file_id, 2) == "ok"
    return o


def test_tzs_amount_rounding_and_override():
    assert compute_tzs_amount("10.00", 2700) == 27000
    assert compute_tzs_amount("4.00", 2700) == 10800
    assert compute_tzs_amount("3.33", 2700) == 9000          # 8991 -> nearest 100
    assert compute_tzs_amount("0.01", 2700) == 100           # never below 100
    assert compute_tzs_amount("10.00", 2700, override=25000) == 25000
    assert fmt_tzs(27000) == "27,000"


def test_selcom_method_appears_only_when_number_set():
    assert "SELCOM_LIPA" not in make_settings().enabled_payment_methods()
    assert "SELCOM_LIPA" in make_settings(selcom_lipa_number="70001264").enabled_payment_methods()


def test_selcom_order_is_priced_in_tzs_and_has_no_usdt_units():
    async def go():
        db = make_db()
        pid = await seed(db, 3, price="10.00")
        o = await db.create_order(10, 10, pid, "SELCOM_LIPA", 60, default_tzs_rate=2700)
        assert o["payment_method"] == "SELCOM_LIPA" and o["status"] == "PENDING"
        assert o["currency"] == "TZS" and o["expected_amount_tzs"] == 27000
        assert o["expected_amount_units"] == 0
        assert order_amount_text(o) == "27,000 TZS"
        # admin changes the rate -> next order uses it; a per-product fixed price wins over the rate
        await db.set_setting("usdt_tzs_rate", "2600")
        o2 = await db.create_order(10, 10, pid, "SELCOM_LIPA", 60, default_tzs_rate=2700)
        assert o2["expected_amount_tzs"] == 26000
        await db.set_product_tzs_price(pid, 25500)
        o3 = await db.create_order(10, 10, pid, "SELCOM_LIPA", 60)
        assert o3["expected_amount_tzs"] == 25500
        await db.set_product_tzs_price(pid, None)
        assert await db.get_product_tzs_price(pid) is None
    run(go())


def test_binance_orders_are_unchanged():
    async def go():
        db = make_db()
        pid = await seed(db)
        o = await db.create_order(10, 10, pid, "BINANCE_PAY", 15, payer_binance_id="5555")
        assert o["currency"] == "USDT" and o["expected_amount_tzs"] is None and o["expected_amount_units"] == 40000
        assert order_amount_text(o) == "4.00 USDT"
    run(go())


def test_proof_moves_order_to_awaiting_and_blocks_second_proof():
    async def go():
        db = make_db()
        pid = await seed(db)
        o = await db.create_order(10, 10, pid, "SELCOM_LIPA", 60)
        assert await db.submit_payment_proof(o["id"], 10, "p1", 2) == "ok"
        row = await db.get_order(o["id"])
        assert row["status"] == "AWAITING_APPROVAL" and row["proof_file_id"] == "p1" and row["proof_submitted_at"]
        # a second screenshot for the same order is refused
        assert await db.submit_payment_proof(o["id"], 10, "p2", 2) == "closed"
        assert (await db.get_order(o["id"]))["proof_file_id"] == "p1"
        # someone else's order / a Binance order can never take a proof
        assert await db.submit_payment_proof(o["id"], 99, "x", 2) == "closed"
        b = await db.create_order(10, 10, pid, "BEP20", 15)
        assert await db.submit_payment_proof(b["id"], 10, "x", 2) == "closed"
    run(go())


def test_max_two_awaiting_orders_per_user():
    async def go():
        db = make_db()
        pid = await seed(db, 5)
        await db.upsert_user(10, "u", "U")
        for i in range(2):
            o = await db.create_order(10, 10, pid, "SELCOM_LIPA", 60)
            assert await db.submit_payment_proof(o["id"], 10, f"p{i}", 2) == "ok"
        # new Selcom order is refused while 2 are waiting ...
        try:
            await db.create_order(10, 10, pid, "SELCOM_LIPA", 60, max_awaiting=2)
            assert False, "limit not enforced on create"
        except ManualApprovalLimit:
            pass
        # ... and a third proof is refused too (order created through another path)
        o3 = await db.create_order(10, 10, pid, "SELCOM_LIPA", 60, max_awaiting=99)
        assert await db.submit_payment_proof(o3["id"], 10, "p3", 2) == "limit"
        assert await db.count_user_awaiting(10) == 2
        # Binance orders are not affected by the manual limit
        assert await db.create_order(10, 10, pid, "BEP20", 15, max_awaiting=2)
    run(go())


def test_expiry_only_touches_pending_never_awaiting_approval():
    async def go():
        db = make_db()
        pid = await seed(db, 4)
        waiting = await _awaiting_order(db, pid)
        pending = await db.create_order(10, 10, pid, "SELCOM_LIPA", 60)
        db._conn.execute("UPDATE orders SET expires_at = ?", (int(time.time()) - 10,))
        db._conn.commit()
        expired = await db.expire_overdue_orders()
        assert [e["id"] for e in expired] == [pending["id"]]
        assert (await db.get_order(waiting["id"]))["status"] == "AWAITING_APPROVAL"
        assert (await db.get_order(pending["id"]))["status"] == "EXPIRED"
    run(go())


def test_approve_is_atomic_fifo_and_double_tap_safe():
    async def go():
        db = make_db()
        pid = await seed(db, 3)
        o = await _awaiting_order(db, pid)
        res = await db.approve_manual_order_atomic(o["id"], 777)
        assert res and not res["out_of_stock"] and res["remaining_stock"] == 2
        assert res["qr_item"]["photo_file_id"] == "f0"            # FIFO: oldest eSIM first
        order = res["order"]
        assert order["status"] == "PAID" and order["reviewed_by"] == 777 and order["paid_at"] and order["qr_stock_id"]
        # second tap / second admin: nothing happens, no second eSIM is taken
        assert await db.approve_manual_order_atomic(o["id"], 888) is None
        assert await db.count_available_stock(pid) == 2
        assert await db.reject_manual_order(o["id"], 888) is None
    run(go())


def test_approve_without_stock_gives_paid_no_stock_and_later_delivery():
    async def go():
        db = make_db()
        pid = await seed(db, 1)
        first = await _awaiting_order(db, pid)
        second = await _awaiting_order(db, pid, file_id="proof2")
        assert (await db.approve_manual_order_atomic(first["id"], 1))["out_of_stock"] is False
        res = await db.approve_manual_order_atomic(second["id"], 1)
        assert res["out_of_stock"] is True and res["order"]["status"] == "PAID_NO_STOCK"
        await db.add_qr_photo(pid, "fresh", "", 1, unique_id="uX")
        done = await db.fulfill_pending_no_stock_order(second["id"])  # the existing restock path still works
        assert done and done["order"]["status"] == "PAID"
    run(go())


def test_reject_sets_status_and_reviewer():
    async def go():
        db = make_db()
        pid = await seed(db)
        o = await _awaiting_order(db, pid)
        r = await db.reject_manual_order(o["id"], 555)
        assert r["status"] == "REJECTED" and r["reviewed_by"] == 555 and r["reviewed_at"]
        assert await db.approve_manual_order_atomic(o["id"], 1) is None   # a rejected order can't be approved
        assert await db.count_available_stock(pid) == 3
    run(go())


def test_usdt_and_tzs_revenue_are_never_mixed():
    async def go():
        db = make_db()
        pid = await seed(db, 5, price="10.00")
        o = await _awaiting_order(db, pid)
        await db.approve_manual_order_atomic(o["id"], 1)
        b = await db.create_order(10, 10, pid, "BINANCE_PAY", 15, payer_binance_id="5555")
        await db.fulfill_order_atomic(b["id"], "PAY:T", "T", "BINANCE_PAY", "10.00")
        rep = await db.get_sales_report()
        assert rep["all_count"] == 1 and (str(rep["all_usdt"]) == "10" or float(rep["all_usdt"]) == 10.0)
        assert rep["tzs_all_count"] == 1 and rep["tzs_all"] == 27000 and rep["tzs_today"] == 27000
        assert "SELCOM_LIPA" not in rep["by_method"]
    run(go())


def test_restart_does_not_turn_tzs_orders_into_usdt_units():
    d = tempfile.mkdtemp()
    path = os.path.join(d, "t.db")

    async def go():
        db = Database(path, RedeemCrypto(SECRET))
        pid = await seed(db, 3, price="10.00")
        o = await _awaiting_order(db, pid)
        await db.approve_manual_order_atomic(o["id"], 1)
        db.close()
        db2 = Database(path, RedeemCrypto(SECRET))        # startup runs the migration again
        row = await db2.get_order(o["id"])
        assert row["expected_amount_units"] == 0
        assert float((await db2.get_sales_report())["all_usdt"]) == 0.0
    run(go())


def test_old_v3_orders_table_is_rebuilt_without_losing_rows():
    d = tempfile.mkdtemp()
    path = os.path.join(d, "old.db")
    # an orders table exactly like the previous version (old CHECK constraints, no Selcom columns)
    con = sqlite3.connect(path)
    con.executescript(
        """
        CREATE TABLE users (user_id INTEGER PRIMARY KEY, username TEXT, full_name TEXT, lang TEXT NOT NULL DEFAULT 'en',
            created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL);
        CREATE TABLE orders (
            id INTEGER PRIMARY KEY AUTOINCREMENT, order_code TEXT NOT NULL UNIQUE, user_id INTEGER NOT NULL,
            product_id INTEGER NOT NULL, product_name_snapshot TEXT NOT NULL, base_price_usdt TEXT NOT NULL,
            expected_amount TEXT NOT NULL, expected_amount_units INTEGER NOT NULL DEFAULT 0,
            payment_method TEXT NOT NULL CHECK(payment_method IN ('BINANCE_PAY', 'BEP20', 'TRC20', 'REDEEM')),
            status TEXT NOT NULL DEFAULT 'PENDING'
                CHECK(status IN ('PENDING', 'PAID', 'PAID_NO_STOCK', 'EXPIRED', 'CANCELLED')),
            tx_uid TEXT, tx_id TEXT, qr_stock_id INTEGER, chat_id INTEGER NOT NULL, payment_message_id INTEGER,
            created_at INTEGER NOT NULL, expires_at INTEGER NOT NULL, paid_at INTEGER, delivered_at INTEGER,
            delivery_attempts INTEGER NOT NULL DEFAULT 0, payer_binance_id TEXT, submitted_tx_id TEXT, submit_flag TEXT);
        INSERT INTO users VALUES (10,'u','U','sw',1,1);
        INSERT INTO orders (order_code,user_id,product_id,product_name_snapshot,base_price_usdt,expected_amount,
            expected_amount_units,payment_method,status,tx_uid,tx_id,chat_id,created_at,expires_at,paid_at,delivered_at)
            VALUES ('ES1',10,1,'P','4.00','4.00',40000,'BINANCE_PAY','PAID','PAY:A','A',10,1,2,3,3);
        """
    )
    con.commit()
    con.close()

    async def go():
        db = Database(path, RedeemCrypto(SECRET))
        rows = await db.get_user_orders(10)
        assert len(rows) == 1 and rows[0]["order_code"] == "ES1" and rows[0]["status"] == "PAID"
        assert rows[0]["expected_amount_units"] == 40000 and rows[0]["tx_id"] == "A" and rows[0]["currency"] == "USDT"
        sql = db._conn.execute("SELECT sql FROM sqlite_master WHERE name = 'orders'").fetchone()[0]
        assert "SELCOM_LIPA" in sql and "AWAITING_APPROVAL" in sql and "REJECTED" in sql
        pid = await seed(db, 2)
        o = await _awaiting_order(db, pid)       # the new statuses are accepted by the rebuilt table
        assert (await db.get_order(o["id"]))["status"] == "AWAITING_APPROVAL"
    run(go())


def test_binance_scan_ignores_selcom_orders():
    async def go():
        db = make_db()
        pid = await seed(db, 4)
        await db.create_order(10, 10, pid, "SELCOM_LIPA", 60)            # PENDING selcom
        await _awaiting_order(db, pid)                                   # AWAITING selcom

        class Spy(FakeBinance):
            calls = 0

            def fetch_binance_pay_incoming_usdt(self, *a, **k):
                Spy.calls += 1
                return []

            def fetch_onchain_usdt_deposits(self, *a, **k):
                Spy.calls += 1
                return []

        v = PaymentVerifier(db=db, binance=Spy(), settings=make_settings(selcom_lipa_number="70001264"))
        res = await v.process_pending_orders(SBot())
        assert Spy.calls == 0 and not res["matched_ids"]
    run(go())


def test_expired_selcom_order_gets_selcom_wording():
    async def go():
        db = make_db()
        pid = await seed(db)
        o = await db.create_order(10, 10, pid, "SELCOM_LIPA", 60)
        db._conn.execute("UPDATE orders SET expires_at = ? WHERE id = ?", (int(time.time()) - 5, o["id"]))
        db._conn.commit()
        bot = SBot()
        await _verifier(db).process_pending_orders(bot)
        assert (await db.get_order(o["id"]))["status"] == "EXPIRED"
        assert bot.sent and "grace" not in bot.sent[0]["text"].lower() and "USDT" not in bot.sent[0]["text"]
    run(go())


def test_verifier_approve_delivers_receipt_in_tzs_and_closes_admin_copies():
    async def go():
        db = make_db()
        pid = await seed(db, 3, price="10.00")
        o = await _awaiting_order(db, pid)
        v = _verifier(db, admin_ids=(1, 2))
        bot = SBot()
        await notify_admins_proof(bot, db, v.settings, await db.get_order(o["id"]))
        assert {p["chat_id"] for p in bot.photos} == {1, 2}
        kb = bot.photos[0]["reply_markup"]
        assert "a:man:ok:" in str(kb) or kb is not None
        res = await v.approve_manual(bot, o["id"], 1)
        assert res and res["delivered"] is True
        receipt = [p for p in bot.photos if p["chat_id"] == 10][0]            # the eSIM went to the customer
        assert "27,000" in receipt["caption"] and "TZS" in receipt["caption"] and "USDT" not in receipt["caption"]
        await close_review_messages(bot, db, res["order"], "✅ APPROVED")
        assert {c["chat_id"] for c in bot.captions} == {1, 2}                 # both admins' copies edited
        assert all(c["reply_markup"] is None for c in bot.captions)
        assert await v.approve_manual(bot, o["id"], 2) is None                # second admin: refused
    run(go())


def test_verifier_reject_tells_customer():
    async def go():
        db = make_db()
        pid = await seed(db)
        o = await _awaiting_order(db, pid)
        v = _verifier(db)
        bot = SBot()
        order = await v.reject_manual(bot, o["id"], 1)
        assert order["status"] == "REJECTED"
        assert bot.sent[-1]["chat_id"] == 10 and "@sup" in bot.sent[-1]["text"]
        assert await v.reject_manual(bot, o["id"], 1) is None
    run(go())


def test_proof_reaches_remaining_admins_when_one_blocked_the_bot():
    async def go():
        db = make_db()
        pid = await seed(db)
        o = await _awaiting_order(db, pid)
        bot = SBot(fail_photo_for={1})
        sent = await notify_admins_proof(bot, db, make_settings(admin_ids=(1, 2)), await db.get_order(o["id"]))
        assert sent == 1 and bot.photos[0]["chat_id"] == 2
    run(go())


def test_featured_product_toggle_is_exclusive():
    async def go():
        db = make_db()
        a = await seed(db, 1)
        b = await db.add_product("B", "B", "d", "d", "2.00")
        assert await db.get_featured_product_id() is None
        assert await db.toggle_featured_product(a) is True and await db.get_featured_product_id() == a
        assert await db.toggle_featured_product(b) is True and await db.get_featured_product_id() == b   # only one
        assert await db.toggle_featured_product(b) is False and await db.get_featured_product_id() is None
    run(go())
