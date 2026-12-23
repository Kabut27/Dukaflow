"""Regression tests for Wave 6: Pickle Hygiene, Config Validation, CSV Safety, Retention Scrub & Gift Cap."""
from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

from app.config import apply_db_overrides
from app.database import Database
from app.handlers.ops import _csv_safe
from app.main import SafePicklePersistence, _scrub_secret_text
from app.redeem import RedeemCrypto


def test_pickle_strips_ephemeral_keys_and_scrub_covers_bearer_apikey(tmp_path):
    async def go():
        pfile = str(tmp_path / "pers.pickle")
        p = SafePicklePersistence(filepath=pfile)
        await p.update_user_data(
            1,
            {
                "admin_state": {"action": "x"},
                "tfa_await": {"mode": "unlock"},
                "_cooldowns": {"start": 123.4},
                "_last_act_ts": 999999.0,
                "flood": [1.0, 2.0],
                "sms_fail_42": 2,
                "active_coupon": "SAVE10",
            },
        )
        await p.flush()
        p2 = SafePicklePersistence(filepath=pfile)
        loaded = await p2.get_user_data()
        assert loaded[1] == {"active_coupon": "SAVE10"}

    asyncio.run(go())

    raw = "Authorization: Bearer super_secret_token_999 api_key=my_key_12345"
    scrubbed = _scrub_secret_text(raw)
    assert "super_secret_token_999" not in scrubbed
    assert "my_key_12345" not in scrubbed

    assert _csv_safe(" =HYPERLINK(\"http://x\")").startswith("'")
    assert _csv_safe("+CMD()").startswith("'")
    assert _csv_safe("Normal Name") == "Normal Name"


def test_apply_db_overrides_rejects_invalid_bep20_and_ids():
    s = SimpleNamespace(
        redeem_secret="s" * 48,
        store_name="Shop",
        support_contact="@sup",
        binance_pay_id="123456",
        binance_pay_nickname="Nick",
        usdt_bep20_address="0x" + "a" * 40,
        selcom_lipa_number="70001264",
    )
    apply_db_overrides(
        s,
        {
            "cfg:usdt_bep20_address": "NOT_A_VALID_ADDR",
            "cfg:binance_pay_id": "abc123",
            "cfg:selcom_lipa_number": "7000-bad",
            "cfg:store_name": "Updated Shop",
        },
    )
    assert s.usdt_bep20_address == "0x" + "a" * 40
    assert s.binance_pay_id == "123456"
    assert s.selcom_lipa_number == "70001264"
    assert s.store_name == "Updated Shop"


def test_db_welcome_cap_ban_topup_cancel_and_sms_pii_retention(tmp_path):
    async def go():
        db = Database(str(tmp_path / "w6.db"), RedeemCrypto("h" * 48))
        await db.upsert_user(10, "u10", "U10")
        await db.upsert_user(11, "u11", "U11")
        await db.upsert_user(12, "u12", "U12")
        pid = await db.add_product("Plan", "Mpango", "d", "d", "4.00")
        _, _, items = await db.add_qr_texts_bulk(pid, ["LPA:1$s$W1", "LPA:1$s$W2", "LPA:1$s$W3"], added_by=1)
        for sid, _ in items:
            await db.set_reserve_for_redeem(sid, True)

        # DB-backed hourly_cap=2 blocks 3rd gift cleanly
        assert await db.claim_new_user_redeem_code(10, hourly_cap=2) is not None
        assert await db.claim_new_user_redeem_code(11, hourly_cap=2) is not None
        assert await db.claim_new_user_redeem_code(12, hourly_cap=2) is None
        assert await db.count_recent_welcome_gifts(3600) == 2

        # Gifted stock item cannot be deleted while gift is active
        assert await db.delete_stock_item(items[0][0]) is False

        # Banning user also cancels PENDING wallet_topups
        tp = await db.create_wallet_topup(10, 10, "5.00", "SELCOM_LIPA", 60)
        await db.ban_user(10, "abuse")
        assert (await db.get_topup(tp["id"]))["status"] == "CANCELLED"

        # Retention purge scrubs old customer_sms_text on closed orders
        old_ts = int(time.time()) - 200 * 86400
        await db.add_qr_texts_bulk(pid, ["LPA:1$s$PII1"], added_by=1)
        o = await db.create_order(11, 11, pid, "SELCOM_LIPA", 60)
        db._conn.execute(
            "UPDATE orders SET status='CANCELLED', customer_sms_text='Secret Phone 0754123456', created_at=? WHERE id=?",
            (old_ts, o["id"]),
        )
        db._conn.commit()
        res = await db.run_retention_purge(retention_days=180)
        assert res["sms_scrubbed"] >= 1
        assert (await db.get_order(o["id"]))["customer_sms_text"] is None
        db.close()

    asyncio.run(go())
