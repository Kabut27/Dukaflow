"""End-to-end tests for Dalipay AutoPay integration (client, HMAC webhook, lossless DB migration, fulfillment)."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import sqlite3
from decimal import Decimal
from types import SimpleNamespace

from app.config import Settings, apply_db_overrides, encrypt_secret
from app.dalipay import (
    DalipayClient,
    detect_environment,
    make_external_id,
    normalize_base_url,
    normalize_provider,
    normalize_tz_phone,
    parse_webhook_payload,
    verify_webhook_signature,
)
from app.database import Database
from app.redeem import RedeemCrypto
from app.verifier import PaymentVerifier


class _DummyBinance:
    def update_credentials(self, *_a):
        pass

    def close(self):
        pass


class _DummyBot:
    def __init__(self):
        self.sent = []

    async def send_message(self, **kw):
        self.sent.append(kw)
        return SimpleNamespace(message_id=len(self.sent) + 10)

    async def send_photo(self, **kw):
        self.sent.append(kw)
        return SimpleNamespace(message_id=len(self.sent) + 10)

    async def send_document(self, **kw):
        self.sent.append(kw)
        return SimpleNamespace(message_id=len(self.sent) + 10)

    async def edit_message_text(self, **kw):
        return SimpleNamespace(message_id=1)


def _make_settings(**over) -> Settings:
    base = dict(
        bot_token="123:ABC",
        admin_ids=(1,),
        binance_api_key="",
        binance_api_secret="",
        binance_pay_id="",
        binance_pay_nickname="",
        usdt_bep20_address="",
        support_contact="Support",
        store_name="DukaBot",
        order_expire_minutes=30,
        late_payment_grace_minutes=120,
        check_interval_seconds=15,
        low_stock_threshold=3,
        db_path=":memory:",
        log_level="WARNING",
        redeem_secret="s" * 48,
        selcom_lipa_number="70001264",
        usdt_to_tzs_rate=2600,
    )
    base.update(over)
    return Settings(**base)


def test_dalipay_helpers_and_hmac_signature():
    assert normalize_tz_phone("0769308881") == "0769308881"
    assert normalize_tz_phone("+255 769-308-881") == "0769308881"
    assert normalize_tz_phone("769308881") == "0769308881"
    assert normalize_tz_phone("255655123456") == "0655123456"
    assert normalize_tz_phone("12345") is None

    assert normalize_provider("m-pesa") == "Mpesa"
    assert normalize_provider("Mixx") == "Tigo"
    assert normalize_provider("airtel money") == "Airtel"
    assert normalize_provider("halotel") == "Halopesa"
    assert normalize_provider("azam") == "Azampesa"
    assert normalize_provider("unknown") is None

    assert normalize_base_url("https://app.dalipay.co.tz/api/v1/") == "https://app.dalipay.co.tz"
    assert detect_environment("gw_pk_test_abc", "gw_sk_test_xyz") == "TEST"
    assert detect_environment("gw_pk_production_abc", "gw_sk_production_xyz") == "LIVE"
    assert len(make_external_id("ORD", "ES261130-ABCDEF1234567890")) <= 30

    raw = json.dumps({
        "event": "collection.success",
        "data": {
            "uuid": "col-uuid-123",
            "reference": "REF-999",
            "external_id": "ORD-ES1-1234",
            "status": "success",
            "amount": 20000,
            "currency": "TZS",
        },
    }).encode("utf-8")
    secret = "cb_secret_12345678"
    good_sig = hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    assert verify_webhook_signature(raw, good_sig, secret) is True
    assert verify_webhook_signature(raw, f"sha256={good_sig}", secret) is True
    assert verify_webhook_signature(raw, "0" * 64, secret) is False
    assert verify_webhook_signature(raw, good_sig, "") is False

    evt = parse_webhook_payload(raw)
    assert evt and evt["uuid"] == "col-uuid-123" and evt["status"] == "success" and evt["amount_tzs"] == 20000


def test_dalipay_replaces_selcom_via_telegram_setup_overrides():
    s = _make_settings()
    assert s.enabled_payment_methods() == ["SELCOM_LIPA"]

    enc_pk = "ENC:" + encrypt_secret("gw_pk_test_1234567890", s.redeem_secret)
    enc_sk = "ENC:" + encrypt_secret("gw_sk_test_1234567890", s.redeem_secret)
    enc_cb = "ENC:" + encrypt_secret("cb_secret_abcdef1234", s.redeem_secret)
    apply_db_overrides(
        s,
        {
            "cfg:dalipay_public_key": enc_pk,
            "cfg:dalipay_secret_key": enc_sk,
            "cfg:dalipay_callback_secret": enc_cb,
            "cfg:pay_on_dalipay": "1",
        },
        RedeemCrypto(s.redeem_secret),
    )
    assert s.has_dalipay is True
    assert s.enabled_payment_methods() == ["DALIPAY"]

    # Toggling Dalipay OFF cleanly falls back to Selcom if Lipa Namba is still set
    apply_db_overrides(s, {"cfg:pay_on_dalipay": "0"}, RedeemCrypto(s.redeem_secret))
    assert s.enabled_payment_methods() == ["SELCOM_LIPA"]


def test_dalipay_atomic_order_and_topup_fulfillment_and_legacy_migration(tmp_path):
    db_file = str(tmp_path / "legacy_dp.db")
    # 1) Create DB, then downgrade CHECK constraint to simulate pre-Dalipay production DB
    db1 = Database(db_file, RedeemCrypto("k" * 48))
    db1.close()

    conn = sqlite3.connect(db_file)
    conn.execute("PRAGMA foreign_keys=OFF")
    conn.execute("PRAGMA legacy_alter_table=ON")
    ord_sql = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='orders'").fetchone()[0]
    tp_sql = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='wallet_topups'").fetchone()[0]
    conn.execute("ALTER TABLE orders RENAME TO orders_old")
    conn.execute(ord_sql.replace("'WALLET', 'DALIPAY')", "'WALLET')"))
    conn.execute("DROP TABLE orders_old")
    conn.execute("ALTER TABLE wallet_topups RENAME TO wallet_topups_old")
    conn.execute(tp_sql.replace("'SELCOM_LIPA', 'DALIPAY')", "'SELCOM_LIPA')"))
    conn.execute("DROP TABLE wallet_topups_old")
    conn.commit()
    conn.close()

    # 2) Re-opening Database must migrate BOTH tables losslessly to accept DALIPAY
    async def _run():
        db = Database(db_file, RedeemCrypto("k" * 48))
        settings = _make_settings(
            dalipay_public_key="gw_pk_test_1234567890",
            dalipay_secret_key="gw_sk_test_1234567890",
            dalipay_callback_secret="cb_secret_1234567890",
        )
        dp = DalipayClient(
            settings.dalipay_base_url,
            settings.dalipay_public_key,
            settings.dalipay_secret_key,
            settings.dalipay_callback_secret,
        )
        bot = _DummyBot()
        verifier = PaymentVerifier(db=db, binance=_DummyBinance(), settings=settings, dalipay=dp)
        try:
            await db.upsert_user(555, "buyer", "Buyer One")
            pid = await db.add_product("TZ eSIM 27GB", "TZ eSIM 27GB", "desc", "desc", Decimal("8.00"))
            await db.toggle_product_local_price_only(pid)
            await db.set_setting(f"tzs_price:{pid}", "20000")
            await db.add_qr_texts_bulk(pid, ["LPA:1$SMDP$DALIPAY-OK"], added_by=1)

            order = await db.create_order(
                user_id=555,
                chat_id=555,
                product_id=pid,
                payment_method="DALIPAY",
                expire_minutes=60,
                lang="sw",
                default_tzs_rate=2600,
            )
            assert order is not None
            assert order["payment_method"] == "DALIPAY"
            assert order["currency"] == "TZS"
            assert int(order["expected_amount_tzs"]) == 20000

            await db.record_dalipay_order_push(
                order["id"],
                uuid="dp-ord-uuid-1",
                reference="DALIREF1",
                external_id=f"ORD-{order['order_code']}",
                provider="Mpesa",
                phone="0769308881",
                status="processing",
            )
            ev1 = await verifier.handle_dalipay_event(
                bot,
                {
                    "uuid": "dp-ord-uuid-1",
                    "reference": "DALIREF1",
                    "external_id": f"ORD-{order['order_code']}",
                    "status": "success",
                    "amount_tzs": 20000,
                },
            )
            assert ev1["action"] == "paid" and ev1["kind"] == "order"
            paid_o = await db.get_order(order["id"])
            assert paid_o["status"] == "PAID" and paid_o["tx_uid"] == "DALIPAY:dp-ord-uuid-1"

            # Duplicate webhook must be strictly idempotent
            ev_dup = await verifier.handle_dalipay_event(
                bot,
                {"uuid": "dp-ord-uuid-1", "status": "success", "amount_tzs": 20000},
            )
            assert ev_dup["action"] == "already_paid"

            # Wallet top-up via DALIPAY
            tp = await db.create_wallet_topup(
                user_id=555,
                chat_id=555,
                amount_usdt=Decimal("5.00"),
                payment_method="DALIPAY",
                expire_minutes=60,
                default_tzs_rate=2600,
            )
            assert tp["payment_method"] == "DALIPAY" and int(tp["expected_amount_tzs"]) == 13000
            await db.record_dalipay_topup_push(
                tp["id"],
                uuid="dp-tp-uuid-1",
                reference="DALITP1",
                external_id=f"TOP-{tp['topup_code']}",
                provider="Tigo",
                phone="0712345678",
                status="processing",
            )
            ev_tp = await verifier.handle_dalipay_event(
                bot,
                {"uuid": "dp-tp-uuid-1", "reference": "DALITP1", "status": "success", "amount_tzs": 13000},
            )
            assert ev_tp["action"] == "paid" and ev_tp["kind"] == "topup"
            bal = await db.get_wallet_balance_usdt(555)
            assert bal == Decimal("5.00")
        finally:
            db.close()

    asyncio.run(_run())
