"""Regression tests for hardening Waves 1A, 2, 3, and 4A."""
from __future__ import annotations

import asyncio
import io
from decimal import Decimal

import pytest
from PIL import Image

from app.config import Settings, set_runtime_staff_ids
from app.country_lock import phone_matches_prefixes
from app.database import Database, ManualApprovalLimit
from app.handlers.totp_admin import _verify_totp_no_replay, get_owner_totp_state
from app.main import _scrub_secret_text
from app.qr_utils import compute_safe_dhash
from app.redeem import RedeemCrypto
import base64, hashlib, hmac, struct, time as _time
from app.totp import generate_totp_secret


def _make_totp(secret: str) -> str:
    pad = "=" * ((8 - len(secret) % 8) % 8)
    key = base64.b32decode(secret.upper() + pad)
    counter = int(_time.time()) // 30
    digest = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    off = digest[-1] & 0x0F
    val = (struct.unpack(">I", digest[off : off + 4])[0] & 0x7FFFFFFF) % 1_000_000
    return f"{val:06d}"


def _make_db(tmp_path) -> Database:
    return Database(str(tmp_path / "hardening.db"), RedeemCrypto("s" * 48))


def _dummy_settings(tmp_path) -> Settings:
    return Settings(
        bot_token="123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi",
        admin_ids=(1,),
        binance_api_key="",
        binance_api_secret="",
        binance_pay_id="",
        binance_pay_nickname="Store",
        usdt_bep20_address="",
        support_contact="@Support",
        store_name="TestStore",
        order_expire_minutes=15,
        late_payment_grace_minutes=120,
        check_interval_seconds=15,
        low_stock_threshold=5,
        db_path=str(tmp_path / "hardening.db"),
        log_level="INFO",
        redeem_secret="s" * 48,
        selcom_lipa_number="70001264",
    )


def test_cross_table_proof_and_sms_replay_blocked(tmp_path):
    async def go():
        db = _make_db(tmp_path)
        await db.upsert_user(10, "u10", "User 10")
        pid = await db.add_product("Plan", "Mpango", "d", "d", "4.00")
        await db.add_qr_texts_bulk(pid, ["LPA:1$s$a", "LPA:1$s$b"], added_by=1)

        tp = await db.create_wallet_topup(10, 10, "5.00", "SELCOM_LIPA", 60, max_awaiting=2)
        assert await db.submit_topup_proof(tp["id"], 10, "f1", max_awaiting=2, unique_id="UID_SHARED") == "ok"

        o = await db.create_order(10, 10, pid, "SELCOM_LIPA", 60, max_awaiting=2)
        assert await db.submit_payment_proof(o["id"], 10, "f2", max_awaiting=2, unique_id="UID_SHARED") == "duplicate"

        sms_txt = "Selcom Pay Merchant# 70001264 TZS 10800 TransID TX998877 Ref R123"
        tp2 = await db.create_wallet_topup(10, 10, "4.00", "SELCOM_LIPA", 60, max_awaiting=3)
        assert await db.save_topup_customer_sms(tp2["id"], 10, sms_txt, max_awaiting=3) == "ok"
        assert await db.save_order_customer_sms(o["id"], 10, sms_txt, max_awaiting=3) == "duplicate"

        # Cross-table max_awaiting enforced in create_order
        with pytest.raises(ManualApprovalLimit):
            await db.create_order(10, 10, pid, "SELCOM_LIPA", 60, max_awaiting=2)
        db.close()

    asyncio.run(go())


def test_atomic_selcom_sms_order_prevents_double_claim(tmp_path):
    async def go():
        db = _make_db(tmp_path)
        await db.upsert_user(10, "u10", "User 10")
        await db.upsert_user(11, "u11", "User 11")
        pid = await db.add_product("Plan", "Mpango", "d", "d", "4.00")
        await db.add_qr_texts_bulk(pid, ["LPA:1$s$1", "LPA:1$s$2"], added_by=1)

        o1 = await db.create_order(10, 10, pid, "SELCOM_LIPA", 60)
        o2 = await db.create_order(11, 11, pid, "SELCOM_LIPA", 60)
        rid = await db.record_selcom_sms(
            {"trans_id": "SELCOMTX12345", "ref_id": "R1", "merchant": "70001264", "amount_tzs": o1["expected_amount_tzs"], "channel": "M-Pesa", "payer": "255700"},
            "raw sms",
        )
        assert rid is not None

        res1 = await db.approve_selcom_sms_order_atomic(o1["id"], rid, "SELCOMTX12345", admin_id=1)
        assert res1 is not None and res1["order"]["status"] == "PAID"
        assert res1["order"]["tx_uid"] == "SELCOM_SMS:SELCOMTX12345"

        # Second claim on same receipt or same trans_id MUST fail atomically
        res2 = await db.approve_selcom_sms_order_atomic(o2["id"], rid, "SELCOMTX12345", admin_id=1)
        assert res2 is None
        assert (await db.get_order(o2["id"]))["status"] == "PENDING"
        assert await db.count_available_stock(pid) == 1
        db.close()

    asyncio.run(go())


def test_country_lock_longest_prefix_and_db_enforcement(tmp_path):
    assert phone_matches_prefixes("+12025550123", "+1") is True
    assert phone_matches_prefixes("+18765550123", "+1") is False  # Jamaica != USA/Canada
    assert phone_matches_prefixes("+18765550123", "+1876") is True
    assert phone_matches_prefixes("+18765550123", "!+1") is True

    async def go():
        db = _make_db(tmp_path)
        await db.upsert_user(10, "u10", "User 10")
        pid = await db.add_product("TZ Only", "TZ Tu", "d", "d", "2.00")
        await db.add_qr_texts_bulk(pid, ["LPA:1$s$tz1"], added_by=1)
        await db.set_product_country_lock(pid, "+255")

        # Blocked without verified phone
        assert await db.create_order(10, 10, pid, "BINANCE_PAY", 15) is None
        await db.set_user_verified_phone(10, "+254712345678")
        assert await db.create_order(10, 10, pid, "BINANCE_PAY", 15) is None
        await db.set_user_verified_phone(10, "+255712345678")
        assert await db.create_order(10, 10, pid, "BINANCE_PAY", 15) is not None
        db.close()

    asyncio.run(go())


def test_2fa_fail_closed_and_anti_replay(tmp_path):
    async def go():
        db = _make_db(tmp_path)
        s = _dummy_settings(tmp_path)
        await db.set_setting("cfg:owner_totp_secret", "ENC:corrupted_garbage_token")
        state, sec = await get_owner_totp_state(db, s)
        assert state == "corrupt" and sec is None

        good_sec = generate_totp_secret()
        code = _make_totp(good_sec)
        bd: dict = {}
        assert _verify_totp_no_replay(bd, 1, good_sec, code) is True
        assert _verify_totp_no_replay(bd, 1, good_sec, code) is False  # Replay blocked
        db.close()

    asyncio.run(go())


def test_safe_dhash_valid_and_scrub_secrets():
    bio = io.BytesIO()
    Image.new("RGB", (64, 64), color=(120, 80, 40)).save(bio, format="PNG")
    dh = compute_safe_dhash(bio.getvalue())
    assert len(dh) == 16

    with pytest.raises(ValueError):
        compute_safe_dhash(b"x" * 5_000_001)

    leaked = "https://api.telegram.org/bot123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi/getMe?signature=abcdef123"
    scrubbed = _scrub_secret_text(leaked)
    assert "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi" not in scrubbed
    assert "abcdef123" not in scrubbed


def test_cancelled_binance_pay_order_auto_recovers_to_wallet(tmp_path):
    async def go():
        db = _make_db(tmp_path)
        await db.upsert_user(10, "u10", "User 10")
        pid = await db.add_product("Plan", "Mpango", "d", "d", "4.00")
        await db.add_qr_texts_bulk(pid, ["LPA:1$s$r1"], added_by=1)

        o1 = await db.create_order(10, 10, pid, "BINANCE_PAY", 15)
        # Creating a second order supersedes (cancels) o1
        _o2 = await db.create_order(10, 10, pid, "BINANCE_PAY", 15)
        assert (await db.get_order(o1["id"]))["status"] == "CANCELLED"

        rec = await db.credit_wallet_from_cancelled_order_tx(
            tx_uid="PAY:999111",
            raw_tx_id="999111",
            payment_method="BINANCE_PAY",
            received_usdt=Decimal("4.00"),
            note=f"Payment for {o1['order_code']}",
        )
        assert rec is not None
        assert rec["credited_usdt"] == Decimal("4.00")
        assert await db.get_wallet_balance_usdt(10) == Decimal("4.00")
        # Replay must return None
        assert await db.credit_wallet_from_cancelled_order_tx(
            tx_uid="PAY:999111",
            raw_tx_id="999111",
            payment_method="BINANCE_PAY",
            received_usdt=Decimal("4.00"),
            note=f"Payment for {o1['order_code']}",
        ) is None
        db.close()

    asyncio.run(go())


def test_staff_ids_immutable_frozenset(tmp_path):
    s = _dummy_settings(tmp_path)
    set_runtime_staff_ids([200, 300])
    assert s.is_staff(200) and s.is_staff(300)
    set_runtime_staff_ids([])
    assert not s.is_staff(200)


def test_bep20_frontrunning_hijack_blocked_and_victim_unblocked(tmp_path):
    """C1: Attacker ($1 order) pasting victim's $10 BEP20 TxID must be rejected AND TxID detached for victim."""
    import time as _t
    import types
    from app.binance_api import IncomingTx
    from app.verifier import PaymentVerifier

    async def go():
        db = _make_db(tmp_path)
        await db.upsert_user(101, "victim", "Victim")
        await db.upsert_user(202, "attacker", "Attacker")
        pid_small = await db.add_product("Small", "Ndogo", "d", "d", "1.00")
        pid_big = await db.add_product("Big", "Kubwa", "d", "d", "10.00")
        await db.add_qr_texts_bulk(pid_small, ["LPA:1$s$small1"], added_by=1)
        await db.add_qr_texts_bulk(pid_big, ["LPA:1$s$big1"], added_by=1)

        o_att = await db.create_order(202, 202, pid_small, "BEP20", 15)
        o_vic = await db.create_order(101, 101, pid_big, "BEP20", 15)

        txid = "0x" + "c" * 64
        tx_10 = IncomingTx(
            tx_uid=f"CHAIN:{txid}",
            raw_tx_id=txid,
            source="BEP20",
            amount=Decimal("10.00"),
            timestamp_ms=int(_t.time() * 1000) + 1000,
            address="0x1111111111111111111111111111111111111111",
            status=1,
            canonical_id=txid,
        )

        class FakeBin:
            def fetch_binance_pay_incoming_usdt(self, *a, **kw): return []
            def fetch_onchain_usdt_deposits(self, *a, **kw): return [tx_10]

        class FakeBot:
            async def send_message(self, **kw): return types.SimpleNamespace(message_id=1)
            async def send_photo(self, **kw): return types.SimpleNamespace(photo=[])
            async def edit_message_text(self, **kw): return None

        st = _dummy_settings(tmp_path)
        st.usdt_bep20_address = "0x1111111111111111111111111111111111111111"
        v = PaymentVerifier(db, FakeBin(), st)
        bot = FakeBot()

        assert await db.submit_tx_to_order(o_att["id"], 202, txid) == "ok"
        res1 = await v.process_pending_orders(bot)
        assert o_att["id"] not in res1["matched_ids"]
        assert (await db.get_order(o_att["id"]))["status"] == "PENDING"
        assert (await db.get_order(o_att["id"]))["submitted_tx_id"] is None

        assert await db.submit_tx_to_order(o_vic["id"], 101, txid) == "ok"
        res2 = await v.process_pending_orders(bot)
        assert o_vic["id"] in res2["matched_ids"]
        assert (await db.get_order(o_vic["id"]))["status"] == "PAID"
        db.close()

    asyncio.run(go())


def test_bep20_zero_timestamp_and_topup_overpay_rejected(tmp_path):
    """L3 & M6: BEP20 tx with timestamp=0 rejected; BEP20 top-up with large excess rejected & detached."""
    import time as _t
    import types
    from app.binance_api import IncomingTx
    from app.verifier import PaymentVerifier

    async def go():
        db = _make_db(tmp_path)
        await db.upsert_user(10, "u10", "User 10")
        pid = await db.add_product("Plan", "Mpango", "d", "d", "4.00")
        await db.add_qr_texts_bulk(pid, ["LPA:1$s$z1"], added_by=1)
        o = await db.create_order(10, 10, pid, "BEP20", 15)
        tp = await db.create_wallet_topup(10, 10, "5.00", "BEP20", 15)

        h_zero = "0x" + "d" * 64
        h_over = "0x" + "e" * 64
        txs = [
            IncomingTx(
                tx_uid=f"CHAIN:{h_zero}", raw_tx_id=h_zero, source="BEP20",
                amount=Decimal("4.00"), timestamp_ms=0,
                address="0x1111111111111111111111111111111111111111", status=1, canonical_id=h_zero,
            ),
            IncomingTx(
                tx_uid=f"CHAIN:{h_over}", raw_tx_id=h_over, source="BEP20",
                amount=Decimal("12.00"), timestamp_ms=int(_t.time() * 1000) + 1000,
                address="0x1111111111111111111111111111111111111111", status=1, canonical_id=h_over,
            ),
        ]

        class FakeBin:
            def fetch_binance_pay_incoming_usdt(self, *a, **kw): return []
            def fetch_onchain_usdt_deposits(self, *a, **kw): return txs

        class FakeBot:
            async def send_message(self, **kw): return types.SimpleNamespace(message_id=1)
            async def send_photo(self, **kw): return types.SimpleNamespace(photo=[])
            async def edit_message_text(self, **kw): return None

        st = _dummy_settings(tmp_path)
        st.usdt_bep20_address = "0x1111111111111111111111111111111111111111"
        v = PaymentVerifier(db, FakeBin(), st)
        bot = FakeBot()

        assert await db.submit_tx_to_order(o["id"], 10, h_zero) == "ok"
        assert await db.submit_tx_to_topup(tp["id"], 10, h_over) == "ok"
        res = await v.process_pending_orders(bot)
        assert o["id"] not in res["matched_ids"]
        assert (await db.get_topup(tp["id"]))["status"] == "PENDING"
        assert (await db.get_topup(tp["id"]))["submitted_tx_id"] is None
        assert await db.get_wallet_balance_usdt(10) == Decimal("0.00")
        db.close()

    asyncio.run(go())


def test_ledger_integrity_audit_clean(tmp_path):
    async def go():
        db = _make_db(tmp_path)
        recon = await db.get_ledger_integrity()
        assert recon["ok"] is True and recon["issues"] == 0
        db.close()

    asyncio.run(go())
