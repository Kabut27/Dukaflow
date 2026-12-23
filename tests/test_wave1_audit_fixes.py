"""Regression tests for Audit Wave 1 (Critical Financial, Security & Crash Fixes)."""
from __future__ import annotations

import asyncio
import os
import tarfile
import tempfile
import time
from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.binance_api import IncomingTx
from app.config import encrypt_secret
from app.database import CouponInvalidError, Database
from app.handlers.admin import _build_full_backup, admin_callback
from app.handlers.customer import customer_callback
from app.handlers.fraud import fraud_callback
from app.handlers.reseller import reseller_callback
from app.handlers.vendor import vendor_admin_callback
from app.redeem import RedeemCrypto, normalize_code
from app.totp import generate_totp_secret
from app.verifier import PaymentVerifier
from tests.helpers import FakeBinance, FakeBot, make_settings, seed


class _ImmQ:
    """Immutable-like CallbackQuery (raises if handler tries to mutate .data)."""
    __slots__ = ("_data", "message", "answers", "edits")

    def __init__(self, data: str, chat_id: int = 1):
        object.__setattr__(self, "_data", data)
        object.__setattr__(self, "message", SimpleNamespace(chat_id=chat_id, message_id=10, chat=SimpleNamespace(type="private")))
        object.__setattr__(self, "answers", [])
        object.__setattr__(self, "edits", [])

    @property
    def data(self):
        return self._data

    def __setattr__(self, k, v):
        raise AttributeError("CallbackQuery is immutable")

    async def answer(self, text=None, show_alert=False, **kw):
        self.answers.append((text, show_alert))

    async def edit_message_text(self, text=None, **kw):
        self.edits.append({"text": text, **kw})


def test_cli_backup_excludes_plaintext_db_snapshots():
    with tempfile.TemporaryDirectory() as td:
        db_p = os.path.join(td, "esim_bot.db")
        open(db_p, "wb").write(b"MAIN_DB")
        open(os.path.join(td, ".cli_snap.db"), "wb").write(b"LEAKED_SNAP")
        open(os.path.join(td, ".db_bak_123.db.enc"), "wb").write(b"TMP_ENC")
        out_p = os.path.join(td, "bundle.tar.gz")
        assert _build_full_backup(db_p, out_p, passphrase="StrongPass#2026!", include_data=True) is True
        with tarfile.open(out_p, "r:gz") as tf:
            names = set(tf.getnames())
            assert "data/esim_bot.db.enc" in names
            assert "data/.cli_snap.db" not in names
            assert "data/.db_bak_123.db.enc" not in names
            assert "data/esim_bot.db" not in names


def test_wallet_and_reseller_double_tap_blocked(tmp_path):
    async def go():
        db = Database(str(tmp_path / "dtap.db"), RedeemCrypto("d" * 48))
        pid = await seed(db, 5, price="4.00")
        await db.adjust_wallet(10, Decimal("50.00"), "ADMIN", "seed")
        settings = make_settings(admin_ids=(1,))
        bot = FakeBot()
        ver = PaymentVerifier(db, FakeBinance(), settings)
        ctx = SimpleNamespace(user_data={}, bot=bot, application=SimpleNamespace(bot_data={"db": db, "settings": settings, "verifier": ver}))
        u = SimpleNamespace(id=10, username="u10", full_name="Buyer")
        chat = SimpleNamespace(id=10, type="private")

        # 1) Wallet: confirm once, then double-tap o:walc: -> second tap MUST NOT charge!
        await customer_callback(SimpleNamespace(callback_query=_ImmQ(f"o:wal:{pid}", 10), effective_user=u, effective_chat=chat), ctx)
        assert "wal_confirm" in ctx.user_data
        await customer_callback(SimpleNamespace(callback_query=_ImmQ(f"o:walc:{pid}", 10), effective_user=u, effective_chat=chat), ctx)
        assert await db.get_wallet_balance_usdt(10) == Decimal("46.00")
        q2 = _ImmQ(f"o:walc:{pid}", 10)
        await customer_callback(SimpleNamespace(callback_query=q2, effective_user=u, effective_chat=chat), ctx)
        assert await db.get_wallet_balance_usdt(10) == Decimal("46.00")
        assert q2.answers and q2.answers[-1][1] is True

        # 2) Reseller: double-tap rsl:go: -> second tap MUST NOT charge!
        await db.set_user_reseller_discount(10, 20)
        await reseller_callback(SimpleNamespace(callback_query=_ImmQ(f"rsl:q:{pid}:2", 10), effective_user=u, effective_chat=chat), ctx)
        assert "rsl_confirm" in ctx.user_data
        await reseller_callback(SimpleNamespace(callback_query=_ImmQ(f"rsl:go:{pid}:2", 10), effective_user=u, effective_chat=chat), ctx)
        bal_after = await db.get_wallet_balance_usdt(10)
        q_r2 = _ImmQ(f"rsl:go:{pid}:2", 10)
        await reseller_callback(SimpleNamespace(callback_query=q_r2, effective_user=u, effective_chat=chat), ctx)
        assert await db.get_wallet_balance_usdt(10) == bal_after
        assert q_r2.answers and q_r2.answers[-1][1] is True
        db.close()

    asyncio.run(go())


def test_vendor_delete_immutable_query_escrow_guard_and_coupon_block(tmp_path):
    async def go():
        db = Database(str(tmp_path / "vnd_w1.db"), RedeemCrypto("v" * 48))
        await db.upsert_user(50, "v1", "Vendor")
        await db.upsert_user(60, "b1", "Buyer")
        await db.create_coupon("HALF50", "PERCENT", Decimal("50"))
        v = await db.apply_vendor(50, "VShop", "Svc", "Desc", "M-Pesa", commission_pct=10)
        await db.set_vendor_status(v["id"], "ACTIVE", admin_id=1)
        pid = await db.add_vendor_product(v["id"], "Logo", "Logo", "HD", "HD", "10.00", "VShop", "MANUAL")
        await db.approve_vendor_product(pid, approve=True)

        # Store coupon MUST be blocked on vendor products
        with pytest.raises(CouponInvalidError):
            await db.create_order(60, 60, pid, "BINANCE_PAY", 15, coupon_code="HALF50")
        await db.adjust_wallet(60, Decimal("20.00"), "ADMIN", "seed")
        w_bad = await db.purchase_with_wallet_atomic(60, 60, pid, coupon_code="HALF50")
        assert w_bad["ok"] is False and w_bad["error"] == "coupon_invalid"

        # Active escrow blocks permanent deletion
        o = await db.create_order(60, 60, pid, "BINANCE_PAY", 15)
        await db.fulfill_order_atomic(o["id"], "PAY:VE1", "VE1", "BINANCE_PAY", "10.00")
        await db.credit_vendor_sale(o["id"])
        with pytest.raises(ValueError):
            await db.delete_vendor_permanent(v["id"])

        # Clean vendor deletes via immutable CallbackQuery without AttributeError
        await db.upsert_user(51, "v2", "Vendor2")
        v2 = await db.apply_vendor(51, "EmptyShop", "Svc", "D", "M-Pesa", commission_pct=10)
        settings = make_settings(admin_ids=(1,))
        bot = FakeBot()
        ctx = SimpleNamespace(user_data={}, bot=bot, application=SimpleNamespace(bot_data={"db": db, "settings": settings}))
        q_del = _ImmQ(f"va:sh:delok:{v2['id']}", chat_id=1)
        await vendor_admin_callback(
            SimpleNamespace(callback_query=q_del, effective_user=SimpleNamespace(id=1, username="own", full_name="Owner")),
            ctx,
        )
        assert await db.get_vendor(v2["id"]) is None
        assert q_del.edits, "Shop list not rendered after delete"
        db.close()

    asyncio.run(go())


def test_gift_stuck_refund_bep20_underpaid_detach_selcom_case_and_2fa_gates(tmp_path):
    async def go():
        sec_k = "k" * 48
        db = Database(str(tmp_path / "w1_misc.db"), RedeemCrypto(sec_k))
        pid = await seed(db, 3, price="4.00")
        await db.upsert_user(11, "u11", "Buyer2")
        await db.adjust_wallet(10, Decimal("20.00"), "ADMIN", "seed")

        # 1) Gift order stuck refund frees stock & rotates old redeem code
        wg = await db.purchase_with_wallet_atomic(10, 10, pid, is_gift=True)
        old_code = (await db.get_gift_order_items(wg["order"]["id"]))[0]["plain_code"]
        ref_g = await db.refund_stuck_delivery_to_wallet_atomic(wg["order"]["id"])
        assert ref_g is not None and ref_g["freed_stock"] == 1
        assert await db.redeem_claim(db.redeem.hash_code(normalize_code(old_code)), 11, 11) is None

        # 2) Case-insensitive Selcom TransID replay blocked
        o_s1 = await db.create_order(10, 10, pid, "SELCOM_LIPA", 60, default_tzs_rate=2700)
        sms_lo = "Selcom Pay\nTEST\nMerchant# 70001264\nTZS 10,800.00\nTransID 503-abc999888\nRef 111\nChannel TanQR (M-Pesa)\nPayer P\n25/11/2026 11:00:00 PM"
        assert await db.save_order_customer_sms(o_s1["id"], 10, sms_lo) == "ok"
        assert await db.approve_manual_order_atomic(o_s1["id"], admin_id=1, allow_self=True) is not None
        rid = await db.record_selcom_sms({"trans_id": "503-ABC999888", "ref_id": "111", "merchant": "70001264", "amount_tzs": 10800, "channel": "M-Pesa", "payer": "P"}, "raw")
        o_s2 = await db.create_order(11, 11, pid, "SELCOM_LIPA", 60, default_tzs_rate=2700)
        assert await db.approve_selcom_sms_order_atomic(o_s2["id"], rid, "503-ABC999888", admin_id=1) is None

        # 3) BEP20 underpaid TxID is detached so real owner is not blocked
        txid = "0x" + "f" * 64
        o_att = await db.create_order(11, 11, pid, "BEP20", 15, quantity=2)  # $8.00
        assert await db.submit_tx_to_order(o_att["id"], 11, txid) == "ok"
        tx_small = IncomingTx(
            tx_uid=f"CHAIN:{txid}", raw_tx_id=txid, source="BEP20", amount=Decimal("4.00"),
            timestamp_ms=int(time.time() * 1000) + 1000, address="0x" + "a" * 40, status=1, canonical_id=txid,
        )
        settings = make_settings(admin_ids=(1,), redeem_secret=sec_k)
        ver = PaymentVerifier(db, FakeBinance(chain=[tx_small]), settings)
        await ver.process_pending_orders(FakeBot())
        assert (await db.get_order(o_att["id"]))["submitted_tx_id"] is None

        # 4) 2FA blocks fr:gift and a:p:ep: when locked
        totp_s = generate_totp_secret()
        await db.set_setting("cfg:owner_totp_secret", "ENC:" + encrypt_secret(totp_s, sec_k))
        ctx_lk = SimpleNamespace(user_data={}, bot=FakeBot(), application=SimpleNamespace(bot_data={"db": db, "settings": settings, "verifier": ver}))
        own = SimpleNamespace(id=1, username="own", full_name="Owner")
        q_fr = _ImmQ("fr:gift", 1)
        await fraud_callback(SimpleNamespace(callback_query=q_fr, effective_user=own), ctx_lk)
        assert (await db.get_setting("new_user_auto_redeem", "0")) == "0"
        assert q_fr.answers and "2FA" in (q_fr.answers[-1][0] or "")
        q_ep = _ImmQ(f"a:p:ep:{pid}", 1)
        await admin_callback(SimpleNamespace(callback_query=q_ep, effective_user=own, effective_chat=SimpleNamespace(id=1, type="private")), ctx_lk)
        assert "admin_state" not in ctx_lk.user_data
        assert q_ep.answers and "2FA" in (q_ep.answers[-1][0] or "")
        db.close()

    asyncio.run(go())
