"""Regression tests for DukaBot full code review fixes (2026-12-23)."""
from __future__ import annotations

import asyncio
import inspect
import json
import time
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config import encrypt_secret
from app.dalipay import _parse_int_amount, parse_webhook_payload
from app.database import Database
from app.handlers.customer import create_and_show_order
from app.handlers.ops import _csv_safe
from app.main import _scrub_secret_text
from app.redeem import RedeemCrypto
from app.sms_webhook import _is_bank_channel
from app.totp import generate_totp_secret, totp_at
from app.webapp_admin_api import handle_webapp_admin_api
from app.webapp_admin_ext import handle_webapp_admin_ext
from app.webapp_api import handle_webapp_api
from app.webapp_features import (
    _TFA_FAILS,
    _TFA_LAST_STEP,
    _TFA_LOCKS,
    _TFA_SESSIONS,
    verify_totp_code,
)

SECRET = "s" * 40


def _make_settings(owner_id: int = 1001, staff_id: int = 2002) -> SimpleNamespace:
    return SimpleNamespace(
        bot_token="123456:ABC-DEF1234ghIkl-zyx57W2v1u123ew11",
        admin_ids=(owner_id,),
        staff_ids=(staff_id,),
        redeem_secret=SECRET,
        usdt_to_tzs_rate=2700,
        store_name="DukaTest",
        welcome_message="",
        support_contact="@support",
        order_expire_minutes=15,
        low_stock_threshold=5,
        selcom_lipa_number="70001264",
        is_owner=lambda uid: int(uid) == owner_id,
        is_operator=lambda uid: int(uid) in (owner_id, staff_id),
    )


def _new_db(tmp_path: Path) -> Database:
    return Database(str(tmp_path / "test_review.db"), RedeemCrypto(SECRET))


def test_c1_renew_target_bound_to_product_and_xui_type(tmp_path: Path) -> None:
    async def run() -> None:
        db = _new_db(tmp_path)
        await db.upsert_user(10, "alice", "Alice")
        await db.adjust_wallet(10, Decimal("50.00"), "ADMIN_ADJ", reference="seed")
        xui_pid = await db.add_product("XUI 10GB", "XUI 10GB", "d", "d", "10.00", product_type="XUI")
        cheap_pid = await db.add_product("Cheap Code", "Cheap Code", "d", "d", "1.00", product_type="CODE")
        await db.add_qr_texts_bulk(cheap_pid, ["CODE-1", "CODE-2"], added_by=1)

        # Create a legitimate paid XUI parent order
        r_parent = await db.purchase_with_wallet_atomic(10, 10, xui_pid, lang="en")
        assert r_parent["ok"] is True
        parent_oid = int(r_parent["order"]["id"])
        await db.save_order_xui_meta(parent_oid, "em_1", "uuid-1234", 1)

        # Attempt to renew using a cheaper non-XUI product_id -> must be blocked
        r_bad = await db.purchase_with_wallet_atomic(
            10, 10, cheap_pid, lang="en", renew_target_order_id=parent_oid
        )
        assert r_bad["ok"] is False
        assert r_bad["error"] == "invalid_renew_target"

        o_bad = await db.create_order(10, 10, cheap_pid, "BINANCE_PAY", 15, renew_target_order_id=parent_oid)
        assert o_bad is None

        # Valid same-product XUI renewal still succeeds
        r_ok = await db.purchase_with_wallet_atomic(
            10, 10, xui_pid, lang="en", renew_target_order_id=parent_oid
        )
        assert r_ok["ok"] is True
        db.close()

    asyncio.run(run())


def test_c3_refund_order_atomic_blocks_vendor_double_payout(tmp_path: Path) -> None:
    async def run() -> None:
        db = _new_db(tmp_path)
        await db.upsert_user(10, "buyer", "Buyer")
        await db.upsert_user(20, "seller", "Seller")
        v_created = await db.apply_vendor(20, "Shop A", "Manual", "desc", "0712345678")
        assert v_created is not None
        vid = int(v_created["id"])
        await db.set_vendor_status(vid, "ACTIVE", admin_id=1)
        pid = await db.add_vendor_product(vid, "VPN Manual", "VPN Manual", "d", "d", "10.00", product_type="MANUAL")
        await db.approve_vendor_product(pid, approve=True)
        await db.adjust_wallet(10, Decimal("20.00"), "ADMIN_ADJ", reference="seed")

        pr = await db.purchase_with_wallet_atomic(10, 10, pid, lang="en")
        assert pr["ok"] is True
        oid = int(pr["order"]["id"])

        credited = await db.credit_vendor_sale(oid)
        assert credited is not None
        v_before = await db.get_vendor(vid)
        assert int(v_before["pending_units"]) > 0

        # Refund buyer -> vendor pending_units clawed back & escrow frozen (=3)
        ref = await db.refund_order_atomic(oid, mode="wallet", admin_id=1)
        assert ref["ok"] is True
        assert int(ref["order"]["escrow_released"]) == 3

        v_after = await db.get_vendor(vid)
        assert int(v_after["pending_units"]) == 0
        assert int(v_after["balance_units"]) == 0
        assert await db.release_vendor_escrow_atomic(oid, allow_disputed=True) is None
        assert await db.credit_vendor_sale(oid) is None
        assert await db.get_expired_manual_escrow_orders(age_seconds=60) == []
        db.close()

    asyncio.run(run())


def test_c4_miniapp_2fa_decryption_lockout_and_replay(tmp_path: Path) -> None:
    async def run() -> None:
        _TFA_SESSIONS.clear()
        _TFA_FAILS.clear()
        _TFA_LOCKS.clear()
        _TFA_LAST_STEP.clear()
        db = _new_db(tmp_path)
        settings = _make_settings(owner_id=1001)
        sec = generate_totp_secret()
        await db.set_setting("cfg:owner_totp_secret:1001", "ENC:" + encrypt_secret(sec, SECRET))
        code = totp_at(sec)

        # Works using encrypted secret (previously crashed on db.redeem.secret)
        assert await verify_totp_code(db, 1001, code, settings=settings) is True
        # Replay in same 30s step rejected
        assert await verify_totp_code(db, 1001, code, settings=settings) is False

        # Corrupt ENC: fails closed (never falls back to pyotp on ENC: token)
        await db.set_setting("cfg:owner_totp_secret:1001", "ENC:not-valid-cipher")
        assert await verify_totp_code(db, 1001, "123456", settings=settings) is False

        # 5 bad codes trigger lockout
        await db.set_setting("cfg:owner_totp_secret:1001", "ENC:" + encrypt_secret(sec, SECRET))
        for _ in range(5):
            await verify_totp_code(db, 1001, "000000", settings=settings)
        assert await verify_totp_code(db, 1001, totp_at(sec), settings=settings) is False
        db.close()

    asyncio.run(run())


def test_c5_c6_admin_ext_and_staff_gates(tmp_path: Path) -> None:
    async def run() -> None:
        db = _new_db(tmp_path)
        settings = _make_settings(owner_id=1001, staff_id=2002)
        await db.upsert_user(10, "buyer", "Buyer")
        pid = await db.add_product("Prod", "Prod", "d", "d", "5.00", product_type="CODE")
        await db.add_qr_texts_bulk(pid, ["C1"], added_by=1)
        await db.adjust_wallet(10, Decimal("1.00"), "ADMIN_ADJ", reference="seed")

        # C5: wallet-adjust returning None must NOT return 200
        code, _, body = await handle_webapp_admin_ext(
            method="POST",
            path="/api/shop/admin/wallet-adjust",
            qparams={},
            body_bytes=json.dumps({"user_id": 10, "delta_usdt": "-50.00"}).encode(),
            uid=1001, is_owner=True, role="OWNER", bot=None, db=db, settings=settings, verifier=None,
        )
        assert code == 400 and body["ok"] is False

        # C5: refund_order_atomic returning {"ok": False} on REDEEM order must return 409
        o_redeem = await db.create_order(10, 10, pid, "BINANCE_PAY", 15)
        conn = db._conn
        conn.execute("UPDATE orders SET status='PAID', payment_method='REDEEM' WHERE id=?", (int(o_redeem["id"]),))
        conn.commit()
        code, _, body = await handle_webapp_admin_ext(
            method="POST",
            path="/api/shop/admin/order-action",
            qparams={},
            body_bytes=json.dumps({"order_id": int(o_redeem["id"]), "action": "refund_wallet"}).encode(),
            uid=1001, is_owner=True, role="OWNER", bot=None, db=db, settings=settings, verifier=None,
        )
        assert code == 409 and body["ok"] is False

        # C6: Staff blocked from Owner-only endpoints and top-up approval
        staff_au = {"id": 2002, "first_name": "Staff"}
        for gpath in ("/api/shop/admin/products", "/api/shop/admin/promos", "/api/shop/admin/users", "/api/shop/admin/search", "/api/shop/admin/analytics"):
            sc, _, _ = await handle_webapp_admin_api(
                method="GET", path=gpath, qparams={"q": ["x"]}, body_bytes=None,
                uid=2002, auth_user=staff_au, bot=None, db=db, settings=settings, verifier=None,
            )
            assert sc == 403, f"Expected 403 for staff on {gpath}, got {sc}"

        sc_tp, _, _ = await handle_webapp_admin_api(
            method="POST", path="/api/shop/admin/review", qparams={},
            body_bytes=json.dumps({"kind": "topup", "action": "approve", "id": 1}).encode(),
            uid=2002, auth_user=staff_au, bot=None, db=db, settings=settings, verifier=None,
        )
        assert sc_tp == 403

        sc_ov, _, ov = await handle_webapp_admin_api(
            method="GET", path="/api/shop/admin/overview", qparams={}, body_bytes=None,
            uid=2002, auth_user=staff_au, bot=None, db=db, settings=settings, verifier=None,
        )
        assert sc_ov == 200 and ov["sales"] == {} and "tzs_rate" not in ov
        db.close()

    asyncio.run(run())


def test_h3_h4_h5_force_approve_dalipay_and_support_msg_id(tmp_path: Path) -> None:
    async def run() -> None:
        db = _new_db(tmp_path)
        await db.upsert_user(10, "alice", "Alice")
        pid = await db.add_product("Esim", "Esim", "d", "d", "5.00", product_type="MANUAL")

        # H5: add_support_message returns real support_messages.id
        m1 = await db.add_support_message(10, "USER", text="hello")
        assert int(m1["msg_id"]) > 0 and int(m1["id"]) == int(m1["msg_id"])

        # H4: Active Dalipay push ('pending' or 'processing') is NOT cancelled on new order
        dp = await db.create_order(10, 10, pid, "DALIPAY", 15)
        await db.record_dalipay_order_push(int(dp["id"]), uuid="dp-uuid-1", external_id="ext-1", phone="255712345678", provider="mpesa", status="pending")
        assert await db.cancel_order(int(dp["id"]), 10) is False
        dp2 = await db.create_order(10, 10, pid, "BINANCE_PAY", 15)
        assert (await db.get_order(int(dp["id"])))["status"] == "PENDING"
        assert dp2 is not None

        # H3: force_approve_order_atomic writes used_transactions and fails closed on dup TransID
        o1 = await db.create_order(10, 10, pid, "SELCOM_LIPA", 60)
        await db.save_order_customer_sms(int(o1["id"]), 10, "TransID ABC123456 confirmed 5000 TZS")
        f1 = await db.force_approve_order_atomic(int(o1["id"]), admin_id=1)
        assert f1 is not None
        assert "SELCOM_SMS:ABC123456" in await db.get_used_tx_uids(["SELCOM_SMS:ABC123456"])

        o2 = await db.create_order(10, 10, pid, "SELCOM_LIPA", 60)
        db._conn.execute(
            "UPDATE orders SET customer_sms_text = ? WHERE id = ?",
            ("TransID ABC123456 confirmed 5000 TZS", int(o2["id"])),
        )
        db._conn.commit()
        assert await db.force_approve_order_atomic(int(o2["id"]), admin_id=1) is None
        db.close()

    asyncio.run(run())


def test_h2_m10_m11_m17_misc_fixes() -> None:
    # H2: create_and_show_order accepts coupon_code and qty kwargs
    sig = inspect.signature(create_and_show_order)
    assert "coupon_code" in sig.parameters and "qty" in sig.parameters

    # M10: _is_bank_channel catches bank names even when mobile token appears
    assert _is_bank_channel("CRDB via Mpesa") is True
    assert _is_bank_channel("M-Pesa", "2557***1234") is False

    # M11: Dalipay _parse_int_amount rejects Infinity/NaN & parse_webhook_payload catches refund event
    assert _parse_int_amount("Infinity") == 0
    assert _parse_int_amount("NaN") == 0
    ev = parse_webhook_payload(json.dumps({
        "event": "collection.refunded",
        "data": {"uuid": "u1", "status": "success", "amount": 5000},
    }).encode())
    assert ev is not None and ev["status"] == "refunded"

    # M17: _scrub_secret_text redacts JSON-quoted secrets & URL userinfo
    scrubbed = _scrub_secret_text('{"secret": "mytopsecret123", "password": "pw1"} https://admin:s3cr3t@panel.local')
    assert "mytopsecret123" not in scrubbed
    assert "pw1" not in scrubbed
    assert "s3cr3t" not in scrubbed
    assert _csv_safe("=CMD|' /C calc'!A0").startswith("'")
