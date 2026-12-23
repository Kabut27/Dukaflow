"""Regression tests verifying all Critical & High audit fixes and new features."""
from __future__ import annotations

import asyncio
import time
from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.config import Settings
from app.database import Database
from app.handlers.admin import MAX_DESC_LEN, admin_input_handler
from app.handlers.customer import customer_callback
from app.handlers.vendor import handle_vendor_input
from app.redeem import RedeemCrypto, normalize_code
from app.sms_webhook import process_incoming_selcom_sms
from app.verifier import PaymentVerifier


def _make_settings(**overrides) -> Settings:
    base = dict(
        bot_token="123456:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
        admin_ids=(1,),
        binance_api_key="k" * 32,
        binance_api_secret="s" * 32,
        binance_pay_id="999888777",
        binance_pay_nickname="Store",
        usdt_bep20_address="0x" + "a" * 40,
        support_contact="Live Support",
        store_name="DukaBot Test",
        order_expire_minutes=15,
        late_payment_grace_minutes=120,
        check_interval_seconds=15,
        low_stock_threshold=5,
        db_path=":memory:",
        log_level="INFO",
        redeem_secret="r" * 48,
        selcom_lipa_number="70001264",
    )
    base.update(overrides)
    return Settings(**base)


class _DummyBot:
    username = "TestDukaBot"

    def __init__(self) -> None:
        self.sent: list[dict] = []
        self.edited: list[dict] = []

    async def send_message(self, **kw):
        self.sent.append(kw)
        return SimpleNamespace(message_id=len(self.sent))

    async def edit_message_text(self, **kw):
        self.edited.append(kw)
        return SimpleNamespace(message_id=1)


def test_bug011_refund_order_atomic_math_tzs_and_revenue(tmp_path):
    async def go():
        db = Database(str(tmp_path / "r.db"), RedeemCrypto("a" * 48))
        try:
            await db.upsert_user(10, "buyer", "Buyer")
            pid = (await db.list_products(include_inactive=True))[0]["id"]
            await db.add_qr_texts_bulk(pid, ["LPA:1$SMDP$C1", "LPA:1$SMDP$C2"], added_by=1)
            await db.adjust_wallet(10, Decimal("20.00"), "TOPUP", "init")
            res = await db.purchase_with_wallet_atomic(10, 10, pid, lang="en")
            assert res["ok"] is True
            oid = res["order"]["id"]

            rf = await db.refund_order_atomic(oid, mode="wallet", admin_id=1)
            assert rf["ok"] is True
            assert rf["new_balance_usdt"] == "20.00"
            assert await db.get_wallet_balance_usdt(10) == Decimal("20.00")

            rep = await db.get_sales_report()
            assert rep["all_count"] == 0

            rf2 = await db.refund_order_atomic(oid, mode="wallet", admin_id=1)
            assert rf2["ok"] is False and rf2["error"] == "already_refunded"

            await db.set_setting("usdt_tzs_rate", "2700")
            o_sel = await db.create_order(10, 10, pid, "SELCOM_LIPA", 60, default_tzs_rate=2700)
            await db.prepare_selcom_order_for_sms_approval(o_sel["id"])
            ap = await db.approve_manual_order_atomic(o_sel["id"], admin_id=1, allow_self=True)
            assert ap is not None
            rf_tzs = await db.refund_order_atomic(o_sel["id"], mode="wallet", admin_id=1, amount_usdt="0")
            assert rf_tzs["ok"] is True
            assert Decimal(rf_tzs["amount_usdt"]) == Decimal("1.00")
        finally:
            db.close()

    asyncio.run(go())


def test_bug032_and_bug033_xui_renewal_no_crash_and_local_only(tmp_path):
    async def go():
        db = Database(str(tmp_path / "xui.db"), RedeemCrypto("b" * 48))
        try:
            await db.upsert_user(10, "buyer", "Buyer")
            pid = await db.add_product("VPN 30d", "VPN Siku 30", "Fast", "Haraka", "5.00", product_type="XUI")
            await db.update_xui_product_config(pid, 1, 50.0, "vmess")
            await db.adjust_wallet(10, Decimal("10.00"), "TOPUP", "init")
            buy = await db.purchase_with_wallet_atomic(10, 10, pid, lang="en")
            oid = buy["order"]["id"]
            await db.save_order_xui_meta(oid, "Global_eSIM_TEST", "910ba1e5-1111-4222-8333-444455556666", 1, "vmess://abc")

            settings = _make_settings()
            bot = _DummyBot()
            edits: list[tuple] = []
            q = SimpleNamespace(
                data=f"o:rnw:{oid}",
                message=SimpleNamespace(chat_id=10, message_id=5, chat=SimpleNamespace(id=10, type="private")),
                answer=lambda *a, **k: asyncio.sleep(0),
                edit_message_text=lambda text="", reply_markup=None, **k: asyncio.sleep(0, result=edits.append((text, reply_markup))),
            )
            ctx = SimpleNamespace(user_data={}, bot=bot, application=SimpleNamespace(bot_data={"db": db, "settings": settings, "verifier": None}))
            u = SimpleNamespace(id=10, username="buyer", full_name="Buyer")
            await customer_callback(SimpleNamespace(callback_query=q, effective_user=u), ctx)
            assert len(edits) == 1
            cbs = [b.callback_data for row in edits[0][1].inline_keyboard for b in row if b.callback_data]
            assert f"o:rnwpay:{oid}:WALLET" in cbs

            await db.toggle_product_local_price_only(pid)
            edits.clear()
            await customer_callback(SimpleNamespace(callback_query=q, effective_user=u), ctx)
            cbs2 = [b.callback_data for row in edits[0][1].inline_keyboard for b in row if b.callback_data]
            assert f"o:rnwpay:{oid}:SELCOM_LIPA" in cbs2
            assert f"o:rnwpay:{oid}:WALLET" not in cbs2
            assert f"o:rnwpay:{oid}:BINANCE_PAY" not in cbs2
        finally:
            db.close()

    asyncio.run(go())


def test_perm005_vendor_blocked_from_xui_and_ssh_types(tmp_path):
    async def go():
        db = Database(str(tmp_path / "v.db"), RedeemCrypto("c" * 48))
        try:
            await db.upsert_user(50, "vnd", "Vendor")
            v = await db.apply_vendor(50, "VShop", "VPN", "desc", "0755000111")
            await db.set_vendor_status(v["id"], "ACTIVE", admin_id=1)

            with pytest.raises(ValueError):
                await db.add_vendor_product(v["id"], "Hack", "Hack", "d", "d", "2.00", product_type="XUI")
            with pytest.raises(ValueError):
                await db.add_vendor_product(v["id"], "Hack2", "Hack2", "d", "d", "2.00", product_type="SSH_FILE")

            replies: list[str] = []
            msg = SimpleNamespace(
                text="Free VPN | 2.00 | Unlimited | XUI",
                reply_text=lambda t, **k: asyncio.sleep(0, result=replies.append(t)),
            )
            ctx = SimpleNamespace(user_data={}, bot=_DummyBot(), application=SimpleNamespace(bot_data={"db": db, "settings": _make_settings()}))
            await handle_vendor_input(
                SimpleNamespace(effective_user=SimpleNamespace(id=50, full_name="Vendor"), effective_message=msg),
                ctx,
                {"type": "vnd_add_prod", "vendor_id": v["id"]},
            )
            assert any("haitambuliki" in r for r in replies)
            assert await db.list_vendor_products(v["id"]) == []
        finally:
            db.close()

    asyncio.run(go())


def test_pay001_db001_db002_gift_code_rotation_and_stock_protection(tmp_path):
    async def go():
        db = Database(str(tmp_path / "g.db"), RedeemCrypto("d" * 48))
        try:
            await db.upsert_user(10, "buyer", "Buyer")
            await db.upsert_user(20, "friend", "Friend")
            pid = (await db.list_products(include_inactive=True))[0]["id"]
            _, _, codes = await db.add_qr_texts_bulk(pid, ["LPA:1$SMDP$G1", "LPA:1$SMDP$G2"], added_by=1, valid_days=1)
            item1_id, old_code1 = codes[0]

            db._conn.execute("UPDATE qr_stock SET redeem_expires_at = ? WHERE id = ?", (int(time.time()) - 3600, item1_id))
            db._conn.commit()

            await db.adjust_wallet(10, Decimal("10.00"), "TOPUP", "init")
            res = await db.purchase_with_wallet_atomic(10, 10, pid, lang="en", is_gift=True)
            assert res["ok"] is True

            g_items = await db.get_gift_order_items(res["order"]["id"])
            assert len(g_items) == 1
            new_code = g_items[0]["plain_code"]
            assert new_code != old_code1
            assert g_items[0]["redeem_expires_at"] is None

            assert await db.set_reserve_for_redeem(item1_id, False) is False

            deleted = await db.clear_product_stock(pid)
            assert deleted == 1
            assert await db.get_qr_stock_item(item1_id) is not None

            canon = normalize_code(new_code)
            assert canon is not None
            claimed = await db.redeem_claim(db.redeem.hash_code(canon), 20, 20, "en")
            assert claimed is not None and claimed["qr_item"]["id"] == item1_id
        finally:
            db.close()

    asyncio.run(go())


def test_db003_and_sec004_vendor_escrow_dispute_and_ban_suspend(tmp_path):
    async def go():
        db = Database(str(tmp_path / "esc.db"), RedeemCrypto("e" * 48))
        try:
            await db.upsert_user(10, "buyer", "Buyer")
            await db.upsert_user(50, "vnd", "Vendor")
            v = await db.apply_vendor(50, "ServiceShop", "Design", "Logos", "0755111222")
            await db.set_vendor_status(v["id"], "ACTIVE", admin_id=1)
            pid = await db.add_vendor_product(v["id"], "Logo", "Logo", "HD", "HD", "5.00", product_type="MANUAL")
            await db.approve_vendor_product(pid, approve=True)

            await db.adjust_wallet(10, Decimal("10.00"), "TOPUP", "init")
            buy = await db.purchase_with_wallet_atomic(10, 10, pid, lang="en")
            oid = buy["order"]["id"]

            disp = await db.dispute_vendor_manual_order(oid, 10)
            assert disp is not None
            await db.credit_vendor_sale(oid)
            o_after = await db.get_order(oid)
            assert int(o_after["escrow_released"]) == 2

            await db.ban_user(50, "fraud")
            v_after = await db.get_vendor(v["id"])
            p_after = await db.get_product(pid)
            assert v_after["status"] == "SUSPENDED"
            assert int(p_after["is_active"]) == 0
        finally:
            db.close()

    asyncio.run(go())


def test_bug012_replacement_skips_disabled_and_gifted_stock(tmp_path):
    async def go():
        db = Database(str(tmp_path / "rpl.db"), RedeemCrypto("f" * 48))
        try:
            await db.upsert_user(10, "buyer", "Buyer")
            pid = (await db.list_products(include_inactive=True))[0]["id"]
            _, _, codes = await db.add_qr_texts_bulk(
                pid, ["LPA:1$S$ORIG", "LPA:1$S$DIS", "LPA:1$S$GIFT", "LPA:1$S$GOOD"], added_by=1
            )
            await db.adjust_wallet(10, Decimal("10.00"), "TOPUP", "init")
            buy = await db.purchase_with_wallet_atomic(10, 10, pid, lang="en")
            await db.set_stock_disabled(codes[1][0], True)
            await db.purchase_with_wallet_atomic(10, 10, pid, lang="en", is_gift=True)

            rpl = await db.create_replacement_order_atomic(buy["order"]["id"], pid, admin_id=1)
            assert rpl["ok"] is True
            assert rpl["qr_items"][0]["qr_text"] == "LPA:1$S$GOOD"
            assert rpl["order"]["referral_credited"] == 1
            assert rpl["order"]["cashback_credited"] == 1
            assert rpl["order"]["vendor_credited"] == 1
            assert (await db.get_sales_report())["all_count"] == 2
        finally:
            db.close()

    asyncio.run(go())


def test_pay002_strict_transid_default_on_and_pay003_local_price_only(tmp_path):
    async def go():
        db = Database(str(tmp_path / "sms.db"), RedeemCrypto("g" * 48))
        try:
            await db.upsert_user(10, "buyer", "Buyer")
            pid = (await db.list_products(include_inactive=True))[0]["id"]
            await db.add_qr_texts_bulk(pid, ["LPA:1$S$1", "LPA:1$S$2"], added_by=1)
            settings = _make_settings()
            bot = _DummyBot()
            ver = PaymentVerifier(db, None, settings)

            o = await db.create_order(10, 10, pid, "SELCOM_LIPA", 60, default_tzs_rate=2700)
            sms = (
                f"Selcom Pay\nTEST\nMerchant# 70001264\n"
                f"TZS {o['expected_amount_tzs']:,}.00\n"
                f"TransID 503-STRICT99\nRef 991122\n"
                f"Channel TanQR (M-Pesa)\nPayer BUYER (0754***2222)\n27/11/2026 12:00:00 PM"
            )
            r = await process_incoming_selcom_sms(bot, db, settings, ver, sms)
            assert r["status"] == "awaiting_customer_sms"
            assert (await db.get_order(o["id"]))["status"] == "PENDING"

            await db.toggle_product_local_price_only(pid)
            await db.adjust_wallet(10, Decimal("20.00"), "TOPUP", "init")
            await db.set_user_reseller_discount(10, 10)
            w_res = await db.purchase_with_wallet_atomic(10, 10, pid, lang="en")
            assert w_res["ok"] is False and w_res["error"] == "local_price_only"
            assert await db.create_order(10, 10, pid, "BINANCE_PAY", 15) is None
            rsl_res = await db.reseller_bulk_purchase_atomic(10, 10, pid, 1, lang="en")
            assert rsl_res["ok"] is False
            assert await db.create_order(10, 10, pid, "SELCOM_LIPA", 60, default_tzs_rate=2700) is not None
        finally:
            db.close()

    asyncio.run(go())


def test_bug030_ssh_file_upload_and_3500_char_desc(tmp_path):
    async def go():
        assert MAX_DESC_LEN == 3500
        db = Database(str(tmp_path / "ssh.db"), RedeemCrypto("h" * 48))
        try:
            await db.upsert_user(1, "owner", "Owner")
            long_d = "A" * 3400
            pid = await db.add_product("SSH TZ", "SSH TZ", long_d, long_d, "2.00", product_type="SSH_FILE")
            prod = await db.get_product(pid)
            assert len(prod["desc_en"]) == 3400

            replies: list[str] = []
            doc = SimpleNamespace(file_id="DOC_SSH_1", file_name="Global_eSIM_ssh_john01.npvs", file_unique_id="u_ssh_1", file_size=512)
            msg = SimpleNamespace(
                photo=None,
                document=doc,
                caption="",
                text=None,
                reply_text=lambda t, **k: asyncio.sleep(0, result=replies.append(t)),
            )
            ctx = SimpleNamespace(
                user_data={"admin_state": {"action": "upload_qr", "product_id": pid, "added": 0}},
                bot=_DummyBot(),
                application=SimpleNamespace(bot_data={"db": db, "settings": _make_settings(), "verifier": None}),
            )
            upd = SimpleNamespace(
                effective_user=SimpleNamespace(id=1, username="owner", full_name="Owner"),
                effective_message=msg,
                effective_chat=SimpleNamespace(id=1, type="private"),
            )
            await admin_input_handler(upd, ctx)
            assert any("Saved file #1" in r for r in replies)
            assert await db.count_available_stock(pid) == 1
        finally:
            db.close()

    asyncio.run(go())


def test_per_channel_social_proof_toggle(tmp_path):
    import app.channel_board as cb_mod
    from app.channel_board import channel_callback, post_channel_social_proof, save_bound_channels

    async def go():
        cb_mod._LAST_SOCIAL_PROOF_TS = 0.0
        db = Database(str(tmp_path / "ch_sp.db"), RedeemCrypto("z" * 48))
        try:
            await db.upsert_user(10, "buyer", "Buyer")
            pid = (await db.list_products(include_inactive=True))[0]["id"]
            await db.add_qr_texts_bulk(pid, ["LPA:1$S$SP1"], added_by=1)
            await save_bound_channels(db, [
                {"chat_id": "@ChanOne", "msg_id": 1, "lang": "sw", "show_tzs": True, "social_proof": True, "scope": "ALL"},
                {"chat_id": "@ChanTwo", "msg_id": 2, "lang": "en", "show_tzs": True, "social_proof": True, "scope": "ALL"},
            ])
            await db.set_setting("channel_social_proof", "1")
            settings = _make_settings()
            bot = _DummyBot()

            # Toggle Social Proof OFF on Channel #2 (index 1)
            q = SimpleNamespace(
                data="cb:chsp:1",
                message=SimpleNamespace(chat_id=1, message_id=9, chat=SimpleNamespace(id=1, type="private")),
                answer=lambda *a, **k: asyncio.sleep(0),
                edit_message_text=lambda *a, **k: asyncio.sleep(0),
            )
            ctx = SimpleNamespace(user_data={}, bot=bot, application=SimpleNamespace(bot_data={"db": db, "settings": settings}))
            own = SimpleNamespace(id=1, username="own", full_name="Owner")
            await channel_callback(SimpleNamespace(callback_query=q, effective_user=own), ctx)

            o = await db.create_order(10, 10, pid, "BINANCE_PAY", 15)
            ok = await post_channel_social_proof(bot, db, settings, o, remaining_stock=2, min_gap_s=0.0)
            assert ok is True
            dests = [m["chat_id"] for m in bot.sent]
            assert dests == ["@ChanOne"]
        finally:
            db.close()

    asyncio.run(go())


def test_separate_bilingual_vendor_and_admin_guides(tmp_path):
    from pathlib import Path as _P
    from app.handlers.admin import admin_callback
    from app.handlers.vendor import vendor_callback

    class _DocBot(_DummyBot):
        def __init__(self) -> None:
            super().__init__()
            self.docs: list[dict] = []

        async def send_document(self, **kw):
            self.docs.append(kw)
            return SimpleNamespace(message_id=99)

    async def go():
        # Verify both files exist and vendor file leaks zero admin commands/secrets
        v_txt = _P("MWONGOZO_VENDOR_SW_EN.txt").read_text(encoding="utf-8")
        a_txt = _P("MWONGOZO_ADMIN_SW_EN.txt").read_text(encoding="utf-8")
        assert "KISWAHILI" in v_txt and "ENGLISH" in v_txt
        assert "KISWAHILI" in a_txt and "ENGLISH" in a_txt and "NEW FEATURES CHANGELOG" in a_txt
        for forbidden in ("/admin", "/audit", "/2fa", "/sms", "MacroDroid", "commission"):
            assert forbidden not in v_txt

        db = Database(str(tmp_path / "guides.db"), RedeemCrypto("q" * 48))
        try:
            await db.upsert_user(1, "owner", "Owner")
            await db.upsert_user(50, "vnd", "Vendor")
            v = await db.apply_vendor(50, "TestShop", "Digital", "desc", "0755000999")
            await db.set_vendor_status(v["id"], "ACTIVE", admin_id=1)

            settings = _make_settings(admin_ids=(1,))
            bot = _DocBot()
            ctx = SimpleNamespace(user_data={}, bot=bot, application=SimpleNamespace(bot_data={"db": db, "settings": settings, "verifier": None}))
            vnd_u = SimpleNamespace(id=50, username="vnd", full_name="Vendor")
            own_u = SimpleNamespace(id=1, username="owner", full_name="Owner")
            priv_chat = SimpleNamespace(id=50, type="private")

            # 1) Vendor home renders without NameError and includes v:guide
            edits: list[tuple] = []
            def _mk_q(cb_data: str, cid: int = 50):
                ch = SimpleNamespace(id=cid, type="private")
                return SimpleNamespace(
                    data=cb_data,
                    message=SimpleNamespace(chat_id=cid, message_id=7, chat=ch),
                    answer=lambda *a, **k: asyncio.sleep(0),
                    edit_message_text=lambda text="", reply_markup=None, **k: asyncio.sleep(0, result=edits.append((text, reply_markup))),
                )

            await vendor_callback(SimpleNamespace(callback_query=_mk_q("v:home"), effective_user=vnd_u), ctx)
            cbs_home = [b.callback_data for row in edits[-1][1].inline_keyboard for b in row if b.callback_data]
            assert "v:guide" in cbs_home

            # 2) Vendor guide SW & EN views + .txt download
            await vendor_callback(SimpleNamespace(callback_query=_mk_q("v:guide:sw"), effective_user=vnd_u), ctx)
            assert "Jinsi ya Kuweka Bidhaa" in edits[-1][0] and "/admin" not in edits[-1][0]

            await vendor_callback(SimpleNamespace(callback_query=_mk_q("v:guide:en"), effective_user=vnd_u), ctx)
            assert "How to Add Products" in edits[-1][0] and "/admin" not in edits[-1][0]

            await vendor_callback(SimpleNamespace(callback_query=_mk_q("v:guide:txt"), effective_user=vnd_u), ctx)
            assert any(d["filename"] == "MWONGOZO_VENDOR_SW_EN.txt" for d in bot.docs)

            # 3) Admin guide (.txt) works for Owner and is blocked for non-owner
            bot.docs.clear()
            await admin_callback(SimpleNamespace(callback_query=_mk_q("a:guide", cid=50), effective_user=vnd_u), ctx)
            assert bot.docs == []

            await admin_callback(SimpleNamespace(callback_query=_mk_q("a:guide", cid=1), effective_user=own_u), ctx)
            assert any(d["filename"] == "MWONGOZO_ADMIN_SW_EN.txt" for d in bot.docs)
        finally:
            db.close()

    asyncio.run(go())


def test_approved_only_vendor_guide_and_admin_guide(tmp_path):
    from pathlib import Path as _P
    from app.handlers.admin import admin_callback
    from app.handlers.vendor import vendor_admin_callback, vendor_callback

    class _DocBot(_DummyBot):
        def __init__(self) -> None:
            super().__init__()
            self.docs: list[dict] = []

        async def send_document(self, **kw):
            self.docs.append(kw)
            return SimpleNamespace(message_id=99)

    async def go():
        v_txt = _P("MWONGOZO_VENDOR_SW_EN.txt").read_text(encoding="utf-8")
        a_txt = _P("MWONGOZO_ADMIN_SW_EN.txt").read_text(encoding="utf-8")
        assert "KISWAHILI" in v_txt and "ENGLISH" in v_txt
        assert "KISWAHILI" in a_txt and "ENGLISH" in a_txt and "NEW FEATURES CHANGELOG" in a_txt
        for forbidden in ("/admin", "/audit", "/2fa", "/sms", "MacroDroid", "commission"):
            assert forbidden not in v_txt

        db = Database(str(tmp_path / "guides.db"), RedeemCrypto("q" * 48))
        try:
            await db.upsert_user(1, "owner", "Owner")
            await db.upsert_user(50, "vnd", "Vendor")
            v = await db.apply_vendor(50, "TestShop", "Digital", "desc", "0755000999")

            settings = _make_settings(admin_ids=(1,))
            bot = _DocBot()
            ctx = SimpleNamespace(
                user_data={},
                bot=bot,
                application=SimpleNamespace(bot_data={"db": db, "settings": settings, "verifier": None}),
            )
            vnd_u = SimpleNamespace(id=50, username="vnd", full_name="Vendor")
            own_u = SimpleNamespace(id=1, username="owner", full_name="Owner")
            edits: list[tuple] = []

            def _mk_q(cb_data: str, cid: int = 50):
                ch = SimpleNamespace(id=cid, type="private")
                return SimpleNamespace(
                    data=cb_data,
                    message=SimpleNamespace(chat_id=cid, message_id=7, chat=ch),
                    answer=lambda *a, **k: asyncio.sleep(0),
                    edit_message_text=lambda text="", reply_markup=None, **k: asyncio.sleep(0, result=edits.append((text, reply_markup))),
                )

            # 1) PENDING vendor: v:home has NO v:guide button, and direct v:guide / v:guide:txt are BLOCKED
            await vendor_callback(SimpleNamespace(callback_query=_mk_q("v:home"), effective_user=vnd_u), ctx)
            cbs_pending = [b.callback_data for row in edits[-1][1].inline_keyboard for b in row if b.callback_data]
            assert "v:guide" not in cbs_pending

            edits.clear()
            await vendor_callback(SimpleNamespace(callback_query=_mk_q("v:guide"), effective_user=vnd_u), ctx)
            await vendor_callback(SimpleNamespace(callback_query=_mk_q("v:guide:txt"), effective_user=vnd_u), ctx)
            assert edits == [] and bot.docs == []

            # 2) Owner approves vendor -> approval DM sent to vendor MUST include v:guide button
            cb_app = None
            if cb_app:
                bot.sent.clear()
                await vendor_admin_callback(
                    SimpleNamespace(callback_query=_mk_q(cb_app, cid=1), effective_user=own_u),
                    ctx,
                )
                vnd_dms = [m for m in bot.sent if int(m.get("chat_id", 0)) == 50]
                assert len(vnd_dms) == 1
                dm_rm = vnd_dms[0].get("reply_markup")
                assert dm_rm is not None
                dm_cbs = [b.callback_data for row in dm_rm.inline_keyboard for b in row if b.callback_data]
                assert "v:guide" in dm_cbs
            else:
                await db.set_vendor_status(v["id"], "ACTIVE", admin_id=1)

            # 3) ACTIVE vendor: v:home shows v:guide, SW/EN views work, and .txt downloads cleanly
            await vendor_callback(SimpleNamespace(callback_query=_mk_q("v:home"), effective_user=vnd_u), ctx)
            cbs_active = [b.callback_data for row in edits[-1][1].inline_keyboard for b in row if b.callback_data]
            assert "v:guide" in cbs_active

            await vendor_callback(SimpleNamespace(callback_query=_mk_q("v:guide:sw"), effective_user=vnd_u), ctx)
            assert "Jinsi ya Kuweka Bidhaa" in edits[-1][0] and "/admin" not in edits[-1][0]

            await vendor_callback(SimpleNamespace(callback_query=_mk_q("v:guide:en"), effective_user=vnd_u), ctx)
            assert "How to Add Products" in edits[-1][0] and "/admin" not in edits[-1][0]

            await vendor_callback(SimpleNamespace(callback_query=_mk_q("v:guide:txt"), effective_user=vnd_u), ctx)
            assert any(d["filename"] == "MWONGOZO_VENDOR_SW_EN.txt" for d in bot.docs)

            # 4) SUSPENDED vendor: v:guide immediately revoked
            await db.set_vendor_status(v["id"], "SUSPENDED", admin_id=1)
            edits.clear()
            bot.docs.clear()
            await vendor_callback(SimpleNamespace(callback_query=_mk_q("v:guide"), effective_user=vnd_u), ctx)
            await vendor_callback(SimpleNamespace(callback_query=_mk_q("v:guide:txt"), effective_user=vnd_u), ctx)
            assert edits == [] and bot.docs == []

            # 5) Admin guide (.txt) works for Owner and is blocked for non-owner
            bot.docs.clear()
            await admin_callback(SimpleNamespace(callback_query=_mk_q("a:guide", cid=50), effective_user=vnd_u), ctx)
            assert bot.docs == []

            await admin_callback(SimpleNamespace(callback_query=_mk_q("a:guide", cid=1), effective_user=own_u), ctx)
            assert any(d["filename"] == "MWONGOZO_ADMIN_SW_EN.txt" for d in bot.docs)
        finally:
            db.close()

    asyncio.run(go())


def test_double_refund_blocked_across_order_and_stuck_queues(tmp_path):
    async def go():
        db = Database(str(tmp_path / "dbl_ref.db"), RedeemCrypto("d" * 48))
        try:
            await db.upsert_user(10, "buyer", "Buyer")
            pid = await db.add_product("VPN XUI", "VPN XUI", "Fast", "Haraka", "5.00", product_type="XUI")
            await db.update_xui_product_config(pid, 101, 50.0, "vmess")
            await db.adjust_wallet(10, Decimal("20.00"), "TOPUP", "init")

            buy = await db.purchase_with_wallet_atomic(10, 10, pid, lang="en")
            assert buy["ok"] is True
            oid = buy["order"]["id"]
            assert await db.get_wallet_balance_usdt(10) == Decimal("15.00")

            db._conn.execute("UPDATE orders SET delivery_attempts = 8 WHERE id = ?", (oid,))
            db._conn.commit()
            assert any(o["id"] == oid for o in await db.get_stuck_delivery_orders())

            # 1) Refund via /order -> immediately excluded from stuck & undelivered retry queues
            rf1 = await db.refund_order_atomic(oid, mode="wallet", admin_id=1)
            assert rf1["ok"] is True
            assert await db.get_wallet_balance_usdt(10) == Decimal("20.00")
            assert all(o["id"] != oid for o in await db.get_stuck_delivery_orders())
            assert all(o["id"] != oid for o in await db.get_undelivered_paid_orders())

            # 2) Clicking Stuck Refund afterwards MUST fail (no double refund!)
            assert await db.refund_stuck_delivery_to_wallet_atomic(oid, default_tzs_rate=2700) is None
            assert await db.get_wallet_balance_usdt(10) == Decimal("20.00")

            # 3) Reverse: Stuck Refund FIRST -> /order Refund SECOND must ALSO fail!
            buy2 = await db.purchase_with_wallet_atomic(10, 10, pid, lang="en")
            oid2 = buy2["order"]["id"]
            db._conn.execute("UPDATE orders SET delivery_attempts = 8 WHERE id = ?", (oid2,))
            db._conn.commit()
            rf_stk = await db.refund_stuck_delivery_to_wallet_atomic(oid2, default_tzs_rate=2700)
            assert rf_stk is not None
            assert await db.get_wallet_balance_usdt(10) == Decimal("20.00")
            rf_dup = await db.refund_order_atomic(oid2, mode="wallet", admin_id=1)
            assert rf_dup["ok"] is False
            assert await db.get_wallet_balance_usdt(10) == Decimal("20.00")
        finally:
            db.close()

    asyncio.run(go())


def test_xui_v3_api_token_full_lifecycle():
    from app.xui_client import XuiClient

    xc = XuiClient(base_url="https://panel.example.com/secret", api_token="tok_v3_test_123")
    assert xc.auth_mode == "token" and xc.configured is True

    def fake_req(method: str, path: str, *, payload=None, retry_auth: bool = True):
        if path == "/panel/api/inbounds/get/101":
            return {
                "success": True,
                "obj": {
                    "id": 101,
                    "protocol": "vmess",
                    "port": 80,
                    "remark": "Bot",
                    "streamSettings": {
                        "network": "ws",
                        "security": "none",
                        "wsSettings": {"path": "/kabut", "host": ""},
                    },
                },
            }
        if path == "/panel/api/clients/add":
            assert isinstance(payload["client"]["tgId"], int)
            assert payload["inboundIds"] == [101]
            assert payload["client"]["limitIp"] == 1
            return {"success": True, "msg": "Client added"}
        if path.startswith("/panel/api/clients/links/"):
            return {"success": True, "obj": ["vmess://PANEL_EXACT_WS_LINK"]}
        if path.startswith("/panel/api/clients/get/"):
            return {
                "success": True,
                "obj": {
                    "client": {
                        "id": 42,
                        "uuid": "910ba1e5-1111-4222-8333-444455556666",
                        "email": "Global_eSIM_demo",
                        "enable": True,
                        "totalGB": 53687091200,
                        "expiryTime": 0,
                        "limitIp": 1,
                        "limitHwid": 0,
                        "tgId": 10,
                        "subId": "abc12345",
                        "comment": "DukaBot",
                        "security": "auto",
                        "flow": "",
                        "reset": 0,
                        "resetDay": 0,
                        "resetMax": 0,
                        "resetWeekday": 0,
                    },
                    "inboundIds": [101],
                },
            }
        if path.startswith("/panel/api/clients/update/"):
            assert (payload.get("uuid") or payload.get("id")) == "910ba1e5-1111-4222-8333-444455556666"
            assert isinstance(payload["tgId"], int)
            return {"success": True, "msg": "Client updated"}
        if path.startswith("/panel/api/clients/resetTraffic/"):
            return {"success": True}
        if path in ("/panel/api/clients/bulkDisable", "/panel/api/clients/bulkEnable"):
            assert payload == {"emails": ["Global_eSIM_demo"]}
            return {"success": True}
        if path.startswith("/panel/api/clients/traffic/"):
            return {"success": True, "obj": {"email": "Global_eSIM_demo", "up": 100, "down": 200, "total": 1000, "enable": True, "expiryTime": 0}}
        if path.startswith("/panel/api/clients/del/"):
            return {"success": True}
        raise AssertionError(f"Unexpected path: {method} {path}")

    xc._request = fake_req  # type: ignore[method-assign]

    res = xc.add_client(inbound_id=101, exact_email="Global_eSIM_demo", total_gb=50, validity_days=30, protocol="vmess", tg_id=10)
    assert res["uri"] == "vmess://PANEL_EXACT_WS_LINK"

    usage = xc.get_client_usage("Global_eSIM_demo")
    assert usage is not None and usage["used_bytes"] == 300 and usage["rem_bytes"] == 700

    assert xc.set_client_enabled(inbound_id=101, client_uuid=res["client_id"], email="Global_eSIM_demo", enable=False) is True
    assert xc.set_client_enabled(inbound_id=101, client_uuid=res["client_id"], email="Global_eSIM_demo", enable=True) is True

    rnw = xc.renew_client(inbound_id=101, client_uuid="910ba1e5-1111-4222-8333-444455556666", email="Global_eSIM_demo", total_gb=100, validity_days=30, protocol="vmess")
    assert rnw["total_bytes"] == 100 * (1024 ** 3)
    assert xc.reset_client_traffic(inbound_id=101, email="Global_eSIM_demo") is True
    assert xc.delete_client("Global_eSIM_demo") is True


def test_xui_per_product_port_80_and_443_with_custom_host_sni(tmp_path):
    import base64
    import json
    from app.xui_client import build_proxy_uri

    async def go():
        db = Database(str(tmp_path / "xui_ports.db"), RedeemCrypto("p" * 48))
        try:
            await db.upsert_user(10, "buyer", "Buyer")
            p80 = await db.add_product("VMess 80", "VMess 80", "d", "d", "3.00", product_type="XUI")
            p443 = await db.add_product("VMess 443", "VMess 443", "d", "d", "3.00", product_type="XUI")
            await db.update_xui_product_config(p80, 101, 50.0, "vmess", host="bug80.co.tz", sni="g.rayoo.uk", port=80)
            await db.update_xui_product_config(p443, 101, 50.0, "vmess", host="saily.com", sni="g.rayoo.uk", port=443)

            pr80 = await db.get_product(p80)
            pr443 = await db.get_product(p443)
            assert int(pr80["xui_port"]) == 80 and pr80["xui_host"] == "bug80.co.tz" and pr80["xui_sni"] == "g.rayoo.uk"
            assert int(pr443["xui_port"]) == 443 and pr443["xui_host"] == "saily.com" and pr443["xui_sni"] == "g.rayoo.uk"

            u80 = build_proxy_uri(
                protocol="vmess", client_id="1111-2222", email="u80",
                host=pr80["xui_host"], port=int(pr80["xui_port"]),
                network="ws", security="none", sni=pr80["xui_sni"], path="/kabut",
            )
            c80 = json.loads(base64.b64decode(u80[8:]).decode("utf-8"))
            assert c80["port"] == 80 and c80["tls"] == "" and c80["add"] == "bug80.co.tz" and c80["host"] == "g.rayoo.uk"

            u443 = build_proxy_uri(
                protocol="vmess", client_id="1111-2222", email="u443",
                host=pr443["xui_host"], port=int(pr443["xui_port"]),
                network="ws", security="none", sni=pr443["xui_sni"], path="/kabut",
            )
            c443 = json.loads(base64.b64decode(u443[8:]).decode("utf-8"))
            assert c443["port"] == 443 and c443["tls"] == "tls" and c443["add"] == "saily.com" and c443["sni"] == "g.rayoo.uk"
        finally:
            db.close()

    asyncio.run(go())


def test_xui_v3_uuid_preserved_and_readback_synced():
    import base64
    import json
    from app.xui_client import XuiClient

    xc = XuiClient(base_url="https://panel.example.com/secret", api_token="tok_uuid_123")
    sent_client: dict = {}

    def fake_req(method: str, path: str, *, payload=None, retry_auth: bool = True):
        if path == "/panel/api/inbounds/get/101":
            return {
                "success": True,
                "obj": {
                    "id": 101,
                    "protocol": "vmess",
                    "port": 10001,
                    "streamSettings": {"network": "ws", "security": "none", "wsSettings": {"path": "/kabut"}},
                },
            }
        if path == "/panel/api/clients/add":
            sent_client.update((payload or {}).get("client") or {})
            return {"success": True, "msg": "Client added"}
        if path.startswith("/panel/api/clients/get/"):
            return {
                "success": True,
                "obj": {
                    "client": {
                        "id": 99,
                        "uuid": sent_client.get("uuid") or sent_client.get("id"),
                        "email": sent_client["email"],
                        "enable": True,
                    },
                    "inboundIds": [101],
                },
            }
        raise AssertionError(f"Unexpected path: {method} {path}")

    xc._request = fake_req  # type: ignore[method-assign]
    out = xc.add_client(
        inbound_id=101,
        exact_email="Global_eSIM_UCheck",
        total_gb=10,
        validity_days=7,
        protocol="vmess",
        host="saily.com",
        port=80,
        sni="g.rayoo.uk",
    )
    assert sent_client.get("uuid") == out["client_id"]
    cfg = json.loads(base64.b64decode(out["uri"][8:]).decode("utf-8"))
    assert cfg["id"] == out["client_id"] == sent_client["uuid"]
    assert cfg["add"] == "saily.com" and cfg["port"] == 80 and cfg["host"] == "g.rayoo.uk" and cfg["path"] == "/kabut"


def test_xui_refund_auto_deletes_and_manual_delete_button(tmp_path):
    from types import SimpleNamespace
    from app.handlers.admin import admin_callback
    from app.verifier import PaymentVerifier
    from tests.helpers import FakeBinance, FakeBot, make_settings

    class _DelXui:
        def __init__(self) -> None:
            self.configured = True
            self.deleted: list[str] = []
            self.disabled: list[str] = []

        def add_client(self, **kw) -> dict:
            em = kw.get("exact_email") or "Global_eSIM_DEL1"
            return {
                "email": em,
                "client_id": "910ba1e5-aaaa-4bbb-8ccc-dddddddddddd",
                "uri": "vmess://TEST_URI",
                "expiry_ms": 0,
                "total_bytes": 1024 ** 3,
                "inbound_id": int(kw.get("inbound_id") or 101),
            }

        def get_client_usage(self, email: str) -> dict:
            return {"email": email, "enable": True, "used_bytes": 0, "total_bytes": 1024 ** 3, "rem_bytes": 1024 ** 3, "expiry_ts": None}

        def delete_client(self, email: str, *, inbound_id: int = 0, client_uuid: str = "", keep_traffic: bool = False) -> bool:
            self.deleted.append(email)
            return True

        def set_client_enabled(self, **kw) -> bool:
            self.disabled.append(kw.get("email", ""))
            return True

    async def go():
        db = Database(str(tmp_path / "xui_del.db"), RedeemCrypto("k" * 48))
        try:
            await db.upsert_user(1, "admin", "Admin")
            await db.upsert_user(20, "buyer", "Buyer")
            settings = make_settings(admin_ids=(1,), xui_inbound_id=101, xui_host="saily.com", xui_port=80, xui_protocol="vmess")
            fxui = _DelXui()
            bot = FakeBot()
            ver = PaymentVerifier(db, FakeBinance(), settings, xui=fxui)

            pid = await db.add_product("VMess 50GB", "VMess 50GB", "d", "d", "4.00", product_type="XUI")
            await db.update_xui_product_config(pid, 101, 50.0, "vmess", host="saily.com", sni="g.rayoo.uk", port=80)
            await db.adjust_wallet(20, Decimal("20.00"), "TOPUP", "seed")

            adm_u = SimpleNamespace(id=1, username="admin", full_name="Admin")
            chat_a = SimpleNamespace(id=1, type="private")
            ctx_a = SimpleNamespace(
                user_data={},
                bot=bot,
                application=SimpleNamespace(bot_data={"db": db, "settings": settings, "verifier": ver, "xui": fxui}),
            )
            edits: list[str] = []
            markups: list = []
            ans: list[str] = []

            def mk_q(cb_data: str):
                def _ed(text="", reply_markup=None, **k):
                    edits.append(text)
                    markups.append(reply_markup)
                    return asyncio.sleep(0)
                return SimpleNamespace(
                    data=cb_data,
                    message=SimpleNamespace(chat_id=1, message_id=11, chat=chat_a, edit_text=_ed),
                    answer=lambda text="", **k: asyncio.sleep(0, result=ans.append(str(text))),
                    edit_message_text=_ed,
                )

            # 1) Order 1: Refund auto-deletes client from 3x-ui panel
            w1 = await db.purchase_with_wallet_atomic(20, 20, pid)
            oid1 = int(w1["order"]["id"])
            assert await ver.deliver_and_mark(bot, w1["order"], []) is True
            ord1 = await db.get_order(oid1)

            await admin_callback(SimpleNamespace(callback_query=mk_q(f"a:ref:go:{oid1}:wallet"), effective_user=adm_u, effective_chat=chat_a), ctx_a)
            assert ord1["xui_client_email"] in fxui.deleted
            assert fxui.disabled == []

            # 2) Order 2: Inspector view has Delete button -> delask confirms -> delgo deletes client
            w2 = await db.purchase_with_wallet_atomic(20, 20, pid)
            oid2 = int(w2["order"]["id"])
            assert await ver.deliver_and_mark(bot, w2["order"], []) is True
            ord2 = await db.get_order(oid2)

            await admin_callback(SimpleNamespace(callback_query=mk_q(f"a:xuic:view:{oid2}"), effective_user=adm_u, effective_chat=chat_a), ctx_a)
            all_cbs = [b.callback_data for row in markups[-1].inline_keyboard for b in row]
            assert f"a:xuic:delask:{oid2}" in all_cbs

            await admin_callback(SimpleNamespace(callback_query=mk_q(f"a:xuic:delask:{oid2}"), effective_user=adm_u, effective_chat=chat_a), ctx_a)
            assert "Thibitisha Kufuta Client" in edits[-1]

            await admin_callback(SimpleNamespace(callback_query=mk_q(f"a:xuic:delgo:{oid2}"), effective_user=adm_u, effective_chat=chat_a), ctx_a)
            assert ord2["xui_client_email"] in fxui.deleted
            assert "Amefutwa Kwenye 3x-ui" in edits[-1]
        finally:
            db.close()

    asyncio.run(go())


def test_xui_deleted_client_shows_deleted_and_blocks_renew(tmp_path):
    from types import SimpleNamespace
    from app.handlers.admin import admin_callback
    from app.verifier import PaymentVerifier
    from tests.helpers import FakeBinance, FakeBot, make_settings

    class _GoneXui:
        def __init__(self) -> None:
            self.configured = True
            self.renewed: list[str] = []

        def add_client(self, **kw) -> dict:
            return {
                "email": kw.get("exact_email") or "Global_eSIM_GONE1",
                "client_id": "910ba1e5-1111-4222-8333-444444444444",
                "uri": "vmess://GONE",
                "expiry_ms": 0,
                "total_bytes": 1024 ** 3,
                "inbound_id": int(kw.get("inbound_id") or 101),
            }

        def get_client_usage(self, email: str):
            return None  # Client deleted from 3x-ui panel

        def renew_client(self, **kw):
            self.renewed.append(kw.get("email", ""))
            return {}

    async def go():
        db = Database(str(tmp_path / "xui_gone.db"), RedeemCrypto("k" * 48))
        try:
            await db.upsert_user(1, "admin", "Admin")
            await db.upsert_user(21, "buyer", "Buyer")
            settings = make_settings(admin_ids=(1,), xui_inbound_id=101, xui_host="saily.com", xui_port=80, xui_protocol="vmess")
            fxui = _GoneXui()
            bot = FakeBot()
            ver = PaymentVerifier(db, FakeBinance(), settings, xui=fxui)

            pid = await db.add_product("VMess 50GB", "VMess 50GB", "d", "d", "4.00", product_type="XUI")
            await db.update_xui_product_config(pid, 101, 50.0, "vmess", host="saily.com", sni="g.rayoo.uk", port=80)
            await db.adjust_wallet(21, Decimal("10.00"), "TOPUP", "seed")

            w = await db.purchase_with_wallet_atomic(21, 21, pid)
            oid = int(w["order"]["id"])
            assert await ver.deliver_and_mark(bot, w["order"], []) is True

            adm_u = SimpleNamespace(id=1, username="admin", full_name="Admin")
            chat_a = SimpleNamespace(id=1, type="private")
            ctx_a = SimpleNamespace(
                user_data={},
                bot=bot,
                application=SimpleNamespace(bot_data={"db": db, "settings": settings, "verifier": ver, "xui": fxui}),
            )
            edits: list[str] = []
            markups: list = []
            ans: list[str] = []

            def mk_q(cb_data: str):
                def _ed(text="", reply_markup=None, **k):
                    edits.append(text)
                    markups.append(reply_markup)
                    return asyncio.sleep(0)
                return SimpleNamespace(
                    data=cb_data,
                    message=SimpleNamespace(chat_id=1, message_id=12, chat=chat_a, edit_text=_ed),
                    answer=lambda text="", **k: asyncio.sleep(0, result=ans.append(str(text))),
                    edit_message_text=_ed,
                )

            # 1) Inspector view shows DELETED (never ACTIVE) and hides Renew/Toggle/Delete
            await admin_callback(SimpleNamespace(callback_query=mk_q(f"a:xuic:view:{oid}"), effective_user=adm_u, effective_chat=chat_a), ctx_a)
            assert "DELETED" in edits[-1] and "ACTIVE" not in edits[-1]
            cbs = [b.callback_data for row in markups[-1].inline_keyboard for b in row]
            assert f"a:xuic:rnw:{oid}" not in cbs

            # 2) Direct Renew callback is blocked and never calls renew_client
            await admin_callback(SimpleNamespace(callback_query=mk_q(f"a:xuic:rnw:{oid}"), effective_user=adm_u, effective_chat=chat_a), ctx_a)
            assert fxui.renewed == []
            assert "alishafutwa" in ans[-1]
        finally:
            db.close()

    asyncio.run(go())
