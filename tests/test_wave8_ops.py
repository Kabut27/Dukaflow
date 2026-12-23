"""Automated tests for Wave 8: Data Retention Purge (L14) & MacroDroid open-Selcom check."""
from __future__ import annotations

import asyncio
import time
from decimal import Decimal

from app.database import Database
from app.redeem import RedeemCrypto


def _make_db(tmp_path) -> Database:
    return Database(str(tmp_path / "wave8_ops.db"), RedeemCrypto("r" * 48))


def test_retention_purge_cleans_old_logs_and_scrubs_sms_pii_without_breaking_replay(tmp_path):
    async def go():
        db = _make_db(tmp_path)
        await db.upsert_user(10, "u10", "ClosedUser")
        await db.upsert_user(11, "u11", "OpenUser")
        pid = await db.add_product("Plan", "Mpango", "d", "d", "4.00")
        await db.add_qr_texts_bulk(pid, ["LPA:1$s$w8"], added_by=1)

        old_ts = int(time.time()) - 200 * 86400  # 200 days ago

        # Audit logs: 1 old, 1 recent
        await db.log_audit(1, "OWNER", "OLD_ACT", "t1")
        await db.log_audit(1, "OWNER", "NEW_ACT", "t2")
        db._conn.execute("UPDATE audit_logs SET created_at = ? WHERE action = 'OLD_ACT'", (old_ts,))

        # Support messages: closed thread old msg (should purge) vs open thread old msg (must stay)
        await db.add_support_message(10, "CUSTOMER", "old closed msg")
        await db.set_support_thread_status(10, "CLOSED")
        await db.add_support_message(11, "CUSTOMER", "old open msg")
        db._conn.execute("UPDATE support_messages SET created_at = ?", (old_ts,))

        # Unmatched deposits: 1 old
        db._conn.execute(
            "INSERT INTO unmatched_deposits (tx_uid, raw_tx_id, source, amount, first_seen_at) "
            "VALUES ('PAY:OLD', 'OLD', 'BINANCE_PAY', '5.00', ?)",
            (old_ts,),
        )

        # Selcom SMS receipts: 1 old MATCHED (keep row + trans_id, scrub PII), 1 old IGNORED (delete)
        rid_m = await db.record_selcom_sms(
            {"trans_id": "KEEP_MATCHED_TX", "ref_id": "R1", "merchant": "70001264", "amount_tzs": 10800, "channel": "M-Pesa", "payer": "255712345678"},
            "Selcom Pay full raw PII text",
        )
        rid_i = await db.record_selcom_sms(
            {"trans_id": "DROP_IGNORED_TX", "ref_id": "R2", "merchant": "70001264", "amount_tzs": 5000, "channel": "M-Pesa", "payer": "255700000000"},
            "Old ignored raw text",
        )
        await db.update_selcom_sms_receipt(rid_m, "MATCHED", matched_order_id=999)
        await db.update_selcom_sms_receipt(rid_i, "IGNORED")
        db._conn.execute("UPDATE selcom_sms_receipts SET received_at = ?", (old_ts,))
        db._conn.commit()

        # Financial order (old): MUST remain intact
        o = await db.create_order(10, 10, pid, "BINANCE_PAY", 15)
        await db.fulfill_order_atomic(o["id"], "PAY:KEEPFIN", "KEEPFIN", "BINANCE_PAY", "4.00")
        db._conn.execute("UPDATE orders SET created_at = ?, paid_at = ? WHERE id = ?", (old_ts, old_ts, o["id"]))
        db._conn.commit()

        res = await db.run_retention_purge(retention_days=180)
        assert res["audit_logs"] == 1
        assert res["support_messages"] == 1
        assert res["unmatched_deposits"] == 1
        assert res["sms_deleted"] == 1
        assert res["sms_scrubbed"] >= 1

        # Verify recent audit & open support survived
        logs, total_logs = await db.list_audit_logs(limit=10)
        assert total_logs == 1 and logs[0]["action"] == "NEW_ACT"
        assert len(await db.get_support_messages(10)) == 0
        assert len(await db.get_support_messages(11)) == 1

        # Verify MATCHED SMS receipt still blocks replay while PII is wiped
        kept = await db.get_selcom_sms_receipt(rid_m)
        assert kept is not None and kept["trans_id"] == "KEEP_MATCHED_TX"
        assert kept["raw_text"] == "" and kept["payer"] == ""
        assert await db.is_selcom_trans_id_used("KEEP_MATCHED_TX") is True
        assert await db.get_selcom_sms_receipt(rid_i) is None

        # Verify financial order untouched
        assert (await db.get_order(o["id"]))["status"] == "PAID"
        db.close()

    asyncio.run(go())


def test_count_open_selcom_items(tmp_path):
    async def go():
        db = _make_db(tmp_path)
        await db.upsert_user(10, "u10", "Buyer")
        pid = await db.add_product("Plan", "Mpango", "d", "d", "4.00")
        await db.add_qr_texts_bulk(pid, ["LPA:1$s$sc1"], added_by=1)

        assert await db.count_open_selcom_items() == 0
        o = await db.create_order(10, 10, pid, "SELCOM_LIPA", 60)
        assert await db.count_open_selcom_items() == 1
        tp = await db.create_wallet_topup(10, 10, "5.00", "SELCOM_LIPA", 60)
        assert await db.count_open_selcom_items() == 2

        await db.cancel_order(o["id"], 10)
        await db.cancel_topup(tp["id"], 10)
        assert await db.count_open_selcom_items() == 0
        db.close()

    asyncio.run(go())
