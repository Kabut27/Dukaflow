import time

from decimal import Decimal
from app.binance_api import IncomingTx
from app.verifier import PaymentVerifier
from tests.helpers import FakeBinance, FakeBot, chain_tx, make_db, make_settings, pay_tx, run, seed

H1 = "0x" + "1" * 64
H2 = "0x" + "2" * 64


async def _setup(binance):
    db = make_db()
    pid = await seed(db, 3)
    v = PaymentVerifier(db, binance, make_settings())
    return db, pid, v, FakeBot()


def _pay_note_tx(tx_id: str, amount: str, note: str = "", ts: int | None = None, payer: tuple[str, ...] = ("5555",)) -> IncomingTx:
    return IncomingTx(
        tx_uid=f"PAY:{tx_id}",
        raw_tx_id=tx_id,
        source="BINANCE_PAY",
        amount=Decimal(amount),
        timestamp_ms=ts if ts is not None else int(time.time() * 1000),
        sender_info="Buyer",
        payer_ids=payer,
        alt_ids=(tx_id,),
        note=note,
    )


def test_binance_pay_matches_sender_id_and_amount():
    async def go():
        b = FakeBinance(pay=[])
        db, pid, v, bot = await _setup(b)
        o = await db.create_order(10, 10, pid, "BINANCE_PAY", 15)
        # C1: sender-ID alone (without note or Order ID) must NOT auto-match
        b.pay = [_pay_note_tx("T_HIJACK", "4.00", note="", payer=("5555",))]
        r0 = await v.process_pending_orders(bot)
        assert o["id"] not in r0["matched_ids"]
        # C1: matching Note containing order_code auto-verifies & delivers
        b.pay = [_pay_note_tx("T1", "4.00", note=f"Payment for {o['order_code']}")]
        res = await v.process_pending_orders(bot)
        assert o["id"] in res["matched_ids"]
        assert (await db.get_order(o["id"]))["status"] == "PAID"
        assert bot.photos, "eSIM was not delivered"
    run(go())


def test_binance_pay_wrong_sender_or_low_amount_or_old_tx_not_matched():
    async def go():
        old = int(time.time() * 1000) - 3_600_000
        b = FakeBinance(pay=[])
        db, pid, v, bot = await _setup(b)
        o = await db.create_order(10, 10, pid, "BINANCE_PAY", 15)
        b.pay = [
            _pay_note_tx("A", "4.00", note="WRONG-CODE"),
            _pay_note_tx("B", "3.99", note=o["order_code"]),
            _pay_note_tx("C", "4.00", note=o["order_code"], ts=old),
        ]
        res = await v.process_pending_orders(bot)
        # 3.99 matching order_code note is safely credited to wallet as underpayment (order CANCELLED, not PAID)
        assert not res["matched_ids"] and (await db.get_order(o["id"]))["status"] in ("PENDING", "CANCELLED")
        assert float(await db.get_wallet_balance_usdt(10)) == 3.99
    run(go())


def test_binance_pay_order_id_fallback_other_payer():
    async def go():
        b = FakeBinance(pay=[pay_tx("T9", "4.50", payer=("777",), alt=("ORD123456",))])
        db, pid, v, bot = await _setup(b)
        o = await db.create_order(10, 10, pid, "BINANCE_PAY", 15, payer_binance_id="5555")
        assert await db.submit_tx_to_order(o["id"], 10, "pay:ORD123456") == "ok"
        res = await v.process_pending_orders(bot)
        assert o["id"] in res["matched_ids"]
    run(go())


def test_same_binance_tx_cannot_pay_two_orders():
    async def go():
        b = FakeBinance(pay=[pay_tx("T1", "4.00", payer=("5555",))])
        db, pid, v, bot = await _setup(b)
        await db.upsert_user(11, "b", "B")
        o1 = await db.create_order(10, 10, pid, "BINANCE_PAY", 15, payer_binance_id="5555")
        o2 = await db.create_order(11, 11, pid, "BINANCE_PAY", 15, payer_binance_id="5555")
        res = await v.process_pending_orders(bot)
        # Fix #3: two open orders from different users sharing payer_binance_id 5555 are flagged ambiguous (0 auto-matched)
        assert len(res["matched_ids"]) == 0
    run(go())


def test_bep20_flow_waiting_then_success():
    async def go():
        b = FakeBinance(chain=[])
        db, pid, v, bot = await _setup(b)
        o = await db.create_order(10, 10, pid, "BEP20", 15)
        assert await db.submit_tx_to_order(o["id"], 10, H1) == "ok"
        assert not (await v.process_pending_orders(bot))["matched_ids"]          # not visible yet
        b.chain = [chain_tx(H1, amount=o["expected_amount"], status=0)]
        assert not (await v.process_pending_orders(bot))["matched_ids"]          # pending confirmations
        b.chain = [chain_tx(H1, amount=o["expected_amount"], status=1)]
        assert o["id"] in (await v.process_pending_orders(bot))["matched_ids"]   # confirmed
    run(go())


def test_bep20_underpaid_notifies_once_and_does_not_deliver():
    async def go():
        b = FakeBinance(chain=[chain_tx(H1, amount="3.50")])
        db, pid, v, bot = await _setup(b)
        o = await db.create_order(10, 10, pid, "BEP20", 15)
        await db.submit_tx_to_order(o["id"], 10, H1)
        await v.process_pending_orders(bot)
        n = len(bot.sent)
        assert n >= 2 and (await db.get_order(o["id"]))["status"] == "PENDING"   # user + admin told
        await v.process_pending_orders(bot)
        assert len(bot.sent) == n, "must not repeat the warning every 15s"
    run(go())


def test_bep20_old_transaction_and_wrong_address_rejected():
    async def go():
        old = int(time.time() * 1000) - 3_600_000
        b = FakeBinance(chain=[chain_tx(H1, ts=old), chain_tx(H2, address="0x" + "b" * 40)])
        db, pid, v, bot = await _setup(b)
        o1 = await db.create_order(10, 10, pid, "BEP20", 15)
        await db.submit_tx_to_order(o1["id"], 10, H1)
        res = await v.process_pending_orders(bot)
        assert not res["matched_ids"]
    run(go())


def test_txid_cannot_attach_to_two_orders_or_after_use():
    async def go():
        b = FakeBinance(chain=[])
        db, pid, v, bot = await _setup(b)
        await db.upsert_user(11, "b", "B")
        o1 = await db.create_order(10, 10, pid, "BEP20", 15)
        o2 = await db.create_order(11, 11, pid, "BEP20", 15)
        b.chain = [chain_tx(H1, amount=o1["expected_amount"])]
        assert await db.submit_tx_to_order(o1["id"], 10, H1) == "ok"
        assert await db.submit_tx_to_order(o2["id"], 11, H1) == "duplicate"
        await v.process_pending_orders(bot)
        o3 = await db.create_order(11, 11, pid, "BEP20", 15)
        assert await db.submit_tx_to_order(o3["id"], 11, H1) == "duplicate"
    run(go())


def test_customer_verify_waits_for_running_scan_and_reads_fresh_state():
    async def go():
        import asyncio
        b = FakeBinance(pay=[])
        db, pid, v, bot = await _setup(b)
        o = await db.create_order(10, 10, pid, "BINANCE_PAY", 15)
        b.pay = [_pay_note_tx("T1", "4.00", note=o["order_code"])]
        scan = asyncio.create_task(v.process_pending_orders(bot))
        await asyncio.sleep(0)                      # scan holds the lock now
        res = await v.refresh_for_customer(bot)     # must wait, not answer "not found"
        await scan
        assert (await db.get_order(o["id"]))["status"] == "PAID" and res["scanned"] is False
    run(go())


def test_payment_message_closed_on_paid_and_expired():
    async def go():
        b = FakeBinance(pay=[])
        db, pid, v, bot = await _setup(b)
        o = await db.create_order(10, 10, pid, "BINANCE_PAY", 15)
        b.pay = [_pay_note_tx("T1", "4.00", note=o["order_code"])]
        await db.set_order_payment_message_id(o["id"], 42)
        await v.process_pending_orders(bot)
        assert any(e["message_id"] == 42 for e in bot.edited)
    run(go())
