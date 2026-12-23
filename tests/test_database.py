import asyncio
import os
import sqlite3
import tempfile

from tests.helpers import SECRET, make_db, run, seed
from app.database import Database, OrderLimitReached
from app.redeem import RedeemCrypto, normalize_code


def test_order_uses_exact_price_and_limit():
    async def go():
        db = make_db()
        pid = await seed(db, 3)
        o = await db.create_order(10, 10, pid, "BEP20", 15)
        assert o["expected_amount"] == "4.00" and o["expected_amount_units"] == 40000
        op = await db.create_order(10, 10, pid, "BINANCE_PAY", 15, payer_binance_id="5555")
        assert op["expected_amount"] == "4.00" and op["expected_amount_units"] == 40000
        # M8: anti-spam triggers on EXPIRED/REJECTED orders, not user-switched CANCELLED orders
        for i in range(5):
            ox = await db.create_order(10, 10, pid, "BEP20", 15)
            db._conn.execute("UPDATE orders SET status = 'EXPIRED' WHERE id = ?", (ox["id"],))
            db._conn.commit()
        try:
            await db.create_order(10, 10, pid, "BEP20", 15)
            assert False, "limit not enforced"
        except OrderLimitReached:
            pass
    run(go())


def test_cancelled_orders_are_not_polled_and_new_order_supersedes_old():
    async def go():
        db = make_db()
        pid = await seed(db)
        a = await db.create_order(10, 10, pid, "BINANCE_PAY", 15, payer_binance_id="5555")
        b = await db.create_order(10, 10, pid, "BINANCE_PAY", 15, payer_binance_id="5555")
        assert [o["id"] for o in b["superseded"]] == [a["id"]]
        assert (await db.get_order(a["id"]))["status"] == "CANCELLED"
        pending = await db.get_pending_orders()
        assert [o["id"] for o in pending] == [b["id"]]
    run(go())


def test_reserved_esim_is_not_sellable_but_redeemable():
    async def go():
        db = make_db()
        pid = await seed(db, 1)
        item_id = 1
        code = await db.get_redeem_code_plain(item_id)
        assert code
        await db.set_reserve_for_redeem(item_id, True)
        assert await db.count_available_stock(pid) == 0
        assert await db.create_order(10, 10, pid, "BEP20", 15) is None
        res = await db.redeem_claim(db.redeem.hash_code(normalize_code(code)), 10, 10, "en")
        assert res and res["order"]["payment_method"] == "REDEEM" and res["order"]["status"] == "PAID"
    run(go())


def test_anti_double_claim_concurrent():
    async def go():
        db = make_db()
        await seed(db, 1)
        await db.upsert_user(11, "b", "B")
        h = db.redeem.hash_code(normalize_code(await db.get_redeem_code_plain(1)))
        results = await asyncio.gather(*[db.redeem_claim(h, 10 if i % 2 else 11, 1) for i in range(10)])
        assert sum(1 for r in results if r) == 1
        row = db._conn.execute("SELECT status, redeemed_by FROM qr_stock WHERE id=1").fetchone()
        assert row["status"] == "SOLD" and row["redeemed_by"] in (10, 11)
        assert db._conn.execute("SELECT COUNT(*) FROM orders WHERE payment_method='REDEEM'").fetchone()[0] == 1
    run(go())


def test_sold_disabled_expired_and_regenerated_codes_fail():
    async def go():
        db = make_db()
        pid = await seed(db, 3)
        h = lambda c: db.redeem.hash_code(normalize_code(c))
        c1 = await db.get_redeem_code_plain(1)
        c2 = await db.get_redeem_code_plain(2)
        c3 = await db.get_redeem_code_plain(3)
        await db.set_stock_disabled(1, True)
        assert await db.redeem_claim(h(c1), 10, 1) is None            # disabled
        db._conn.execute("UPDATE qr_stock SET redeem_expires_at = 1 WHERE id = 2"); db._conn.commit()
        assert await db.redeem_claim(h(c2), 10, 1) is None            # expired
        new = await db.regenerate_redeem_code(3)
        assert await db.redeem_claim(h(c3), 10, 1) is None            # old code dead
        assert await db.redeem_claim(h(new), 10, 1)                   # new code works
    run(go())


def test_sold_on_binance_invalidates_code():
    async def go():
        db = make_db()
        pid = await seed(db, 1)
        code = await db.get_redeem_code_plain(1)
        o = await db.create_order(10, 10, pid, "BEP20", 15)
        await db.fulfill_order_atomic(o["id"], "CHAIN:x", "x", "BEP20", "4.00")
        assert await db.redeem_claim(db.redeem.hash_code(normalize_code(code)), 10, 1) is None
    run(go())


def test_bruteforce_lock():
    async def go():
        db = make_db()
        await seed(db, 1)
        for i in range(4):
            assert not (await db.redeem_record_failure(10))["locked_now"]
        assert (await db.redeem_record_failure(10))["locked_now"]
        assert await db.redeem_lock_remaining(10) > 30 * 60
        assert await db.redeem_lock_remaining(99) == 0
    run(go())


def test_report_sums_in_sql_and_separates_redeem():
    async def go():
        db = make_db()
        pid = await seed(db, 4)
        o = await db.create_order(10, 10, pid, "BINANCE_PAY", 15, payer_binance_id="5555")
        await db.fulfill_order_atomic(o["id"], "PAY:a", "a", "BINANCE_PAY", "4.00")
        await db.redeem_claim(db.redeem.hash_code(normalize_code(await db.get_redeem_code_plain(2))), 10, 1)
        rep = await db.get_sales_report()
        assert str(rep["all_usdt"]) == "4" or float(rep["all_usdt"]) == 4.0
        assert rep["all_count"] == 1 and rep["redeem_count"] == 1
    run(go())


def test_migration_from_old_schema_keeps_data():
    d = tempfile.mkdtemp()
    path = os.path.join(d, "old.db")
    c = sqlite3.connect(path)
    c.executescript("""
    CREATE TABLE users (user_id INTEGER PRIMARY KEY, username TEXT, full_name TEXT, lang TEXT NOT NULL DEFAULT 'en', created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL);
    CREATE TABLE products (id INTEGER PRIMARY KEY AUTOINCREMENT, name_en TEXT NOT NULL, name_sw TEXT NOT NULL, desc_en TEXT NOT NULL DEFAULT '', desc_sw TEXT NOT NULL DEFAULT '', price_usdt TEXT NOT NULL, is_active INTEGER NOT NULL DEFAULT 1, is_deleted INTEGER NOT NULL DEFAULT 0, created_at INTEGER NOT NULL);
    CREATE TABLE qr_stock (id INTEGER PRIMARY KEY AUTOINCREMENT, product_id INTEGER NOT NULL REFERENCES products(id), item_type TEXT NOT NULL, photo_file_id TEXT, qr_text TEXT, caption TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'AVAILABLE', order_id INTEGER, added_by INTEGER, created_at INTEGER NOT NULL, sold_at INTEGER);
    CREATE TABLE orders (id INTEGER PRIMARY KEY AUTOINCREMENT, order_code TEXT NOT NULL UNIQUE, user_id INTEGER NOT NULL REFERENCES users(user_id), product_id INTEGER NOT NULL REFERENCES products(id), product_name_snapshot TEXT NOT NULL, base_price_usdt TEXT NOT NULL, expected_amount TEXT NOT NULL, payment_method TEXT NOT NULL CHECK(payment_method IN ('BINANCE_PAY','BEP20','TRC20')), status TEXT NOT NULL DEFAULT 'PENDING' CHECK(status IN ('PENDING','PAID','PAID_NO_STOCK','EXPIRED','CANCELLED')), tx_uid TEXT, tx_id TEXT, qr_stock_id INTEGER, chat_id INTEGER NOT NULL, payment_message_id INTEGER, created_at INTEGER NOT NULL, expires_at INTEGER NOT NULL, paid_at INTEGER);
    CREATE TABLE used_transactions (tx_uid TEXT PRIMARY KEY, raw_tx_id TEXT NOT NULL, order_id INTEGER NOT NULL REFERENCES orders(id), payment_method TEXT NOT NULL, amount TEXT NOT NULL, recorded_at INTEGER NOT NULL);
    INSERT INTO users VALUES (1,'u','U','en',1,1);
    INSERT INTO products VALUES (1,'P','P','','','4.00',1,0,1);
    INSERT INTO qr_stock (product_id,item_type,qr_text,status,created_at) VALUES (1,'TEXT','LPA:1','AVAILABLE',1),(1,'TEXT','LPA:2','SOLD',1);
    INSERT INTO orders VALUES (1,'ES1',1,1,'P','4.00','4.0723','BEP20','PAID','CHAIN:a','a',2,1,NULL,1,2,3);
    INSERT INTO used_transactions VALUES ('CHAIN:a','a',1,'BEP20','4.0723',3);
    """)
    c.commit(); c.close()
    db = Database(path, RedeemCrypto(SECRET))
    assert db._conn.execute("PRAGMA foreign_key_check").fetchall() == []
    row = db._conn.execute("SELECT expected_amount, expected_amount_units FROM orders").fetchone()
    assert row[0] == "4.0723" and row[1] == 40723
    assert db._conn.execute("SELECT redeem_code_hash IS NOT NULL FROM qr_stock WHERE id=1").fetchone()[0] == 1
    assert db._conn.execute("SELECT redeem_code_hash FROM qr_stock WHERE id=2").fetchone()[0] is None
    # REDEEM now allowed by the CHECK constraint
    run(db.upsert_user(5, "x", "X"))
    run(db.redeem_claim(db.redeem.hash_code(normalize_code(run(db.get_redeem_code_plain(1)))), 5, 5))
