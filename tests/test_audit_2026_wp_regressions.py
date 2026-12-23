"""Regression tests for 2026 Full 85-File Audit Fixes (WP-1 through WP-5)."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

from app.config import encrypt_secret
from app.database import Database
from app.handlers.broadcast import _nudge_kb
from app.handlers.customer import _list_xui_switch_targets
from app.handlers.inputs import _PROBLEM_PREFIXES
from app.handlers.ops import _build_sales_csv
from app.handlers.support import support_admin_callback
from app.handlers.topup import _topup_payment_text
from app.handlers.totp_admin import get_owner_totp_state
from app.keyboards import admin_pending_kb, order_detail_kb
from app.main import SafePicklePersistence
from app.qr_utils import parse_lpa
from app.redeem import RedeemCrypto
from app.services import CatalogService, CheckoutService
from app.timefmt import fmt_full
from app.totp import generate_totp_secret, otpauth_uri
from app.txid import extract_pay_order_id, extract_txid
from app.ui_kit import format_order_button_label, get_service_capability, summarize_order_counts
from tests.helpers import FakeBot, make_settings


def test_wp1_dalipay_topup_text_csv_reports_nudge_and_services(tmp_path):
    settings = make_settings(
        dalipay_public_key="gw_pk_test_123456",
        dalipay_secret_key="gw_sk_test_123456",
        selcom_lipa_number="70001264",
        usdt_to_tzs_rate=2700,
    )
    tp = {
        "topup_code": "TP261220-AAA111",
        "amount_usdt": "5.00",
        "expected_amount": "5.00",
        "expected_amount_tzs": 13500,
        "payment_method": "DALIPAY",
        "expires_at": 1800000000,
        "dalipay_uuid": "",
        "dalipay_status": "",
    }
    txt = _topup_payment_text(tp, settings, "sw")
    assert "AutoPay" in txt and "13,500" in txt and "BEP20" not in txt

    csv_bytes = _build_sales_csv(
        [
            {
                "id": 1,
                "order_code": "ES-DP1",
                "created_at": 1700000000,
                "paid_at": 1700000100,
                "status": "PAID",
                "payment_method": "DALIPAY",
                "currency": "TZS",
                "expected_amount": "5.00",
                "expected_amount_tzs": 13500,
                "quantity": 1,
                "product_name_snapshot": "TZ Plan",
                "user_id": 10,
            },
            {
                "id": 2,
                "order_code": "ES-RF1",
                "created_at": 1700000000,
                "paid_at": 1700000100,
                "status": "PAID",
                "refunded_at": 1700000200,
                "payment_method": "BINANCE_PAY",
                "currency": "USDT",
                "expected_amount": "5.00",
                "quantity": 1,
                "product_name_snapshot": "Global Plan",
                "user_id": 10,
            },
        ],
        "Africa/Dar_es_Salaam",
    ).decode("utf-8-sig")
    assert ",DALIPAY,TZS,,13500," in csv_bytes
    assert ",REFUNDED,BINANCE_PAY," in csv_bytes

    kb_n = _nudge_kb({"id": 7, "payment_method": "DALIPAY", "dalipay_uuid": ""}, "sw")
    cbs_n = [b.callback_data for row in kb_n.inline_keyboard for b in row]
    assert "o:dpretry:7" in cbs_n

    async def go():
        db = Database(str(tmp_path / "wp1.db"), RedeemCrypto("d" * 48))
        try:
            await db.upsert_user(10, "u10", "Buyer")
            pid = await db.add_product("TZ eSIM", "TZ eSIM", "d", "d", "5.00")
            await db.add_qr_texts_bulk(pid, ["LPA:1$SMDP$DP1"], added_by=1)
            o = await db.create_order(10, 10, pid, "DALIPAY", 60, default_tzs_rate=2700)
            await db.record_dalipay_order_push(o["id"], uuid="dp-u1", provider="Mpesa", phone="0712345678", status="processing")
            assert await db.cancel_order(o["id"], 10) is False

            await db.approve_dalipay_order_atomic(o["id"], "dp-u1", amount_tzs=13500)
            rep = await db.get_sales_report()
            assert rep["tzs_all_count"] == 1 and rep["tzs_all"] == 13500 and rep["all_count"] == 0

            await db.toggle_product_local_price_only(pid)
            prod = await db.get_product(pid)
            cat = CatalogService(db, settings)
            chk = CheckoutService(db, settings, cat)
            assert chk.enabled_methods_for_product(prod) == ["DALIPAY"]
            q = await cat.quote_product(prod, qty=1, user_id=10)
            assert q.tzs_amount == 13500
        finally:
            db.close()

    asyncio.run(go())


def test_wp2_wp3_wp4_security_rbac_2fa_and_utils(tmp_path):
    assert "OVERPAID" in _PROBLEM_PREFIXES

    kb_rf = order_detail_kb(
        {"id": 9, "status": "PAID", "payment_method": "WALLET", "refunded_at": 1700000100, "qr_stock_id": 1, "xui_client_email": "e@x", "xui_client_uuid": "u1"},
        "en",
    )
    cbs_rf = [b.callback_data for row in kb_rf.inline_keyboard for b in row]
    assert not any(c.startswith(("o:res:", "o:xui:", "o:rnw:")) for c in cbs_rf)

    kb_st = admin_pending_kb([{"id": 1, "order_code": "ES1"}], [{"id": 2, "order_code": "ES2"}], [], is_owner=False)
    cbs_st = [b.callback_data for row in kb_st.inline_keyboard for b in row]
    assert not any(c.startswith(("a:rfw:", "a:stkrf:")) for c in cbs_st)

    assert get_service_capability("XUI_FILE").supports_switch is False
    assert summarize_order_counts([{"status": "AWAITING_APPROVAL"}])["pending"] == 1
    lbl = format_order_button_label("✅", "ES123", "A" * 60, "20,000 TZS", max_len=45)
    assert lbl.endswith("(20,000 TZS)") and len(lbl) <= 45
    assert extract_txid("a" * 64) == "0x" + "a" * 64
    assert extract_pay_order_id("Order ID: 294817263549") == "294817263549"
    assert parse_lpa("LPA:1$ smdp.test $ CODE123 ")[0] == "LPA:1$smdp.test$CODE123"
    uri = otpauth_uri("JBSWY3DPEHPK3PXP", "Owner:1", "Duka:Bot")
    assert "%3A" not in uri and uri.count(":") == 2
    ts_str, _ = fmt_full(1700000000000, "UTC")
    assert ts_str.startswith("2023-11-14")

    async def go():
        sec_k = "s" * 48
        db = Database(str(tmp_path / "wp34.db"), RedeemCrypto(sec_k))
        try:
            await db.upsert_user(10, "u10", "Buyer")
            settings = make_settings(admin_ids=(1, 2), staff_ids=(3,), redeem_secret=sec_k)

            s1 = generate_totp_secret()
            await db.set_setting("cfg:owner_totp_secret:1", "ENC:" + encrypt_secret(s1, sec_k))
            st1, _ = await get_owner_totp_state(db, settings, user_id=1)
            st2, _ = await get_owner_totp_state(db, settings, user_id=2)
            assert st1 == "enabled" and st2 == "disabled"

            await db.add_support_message(10, "CUSTOMER", "Need help")
            answers: list[tuple] = []
            q_del = SimpleNamespace(
                data="s:tdelok:10",
                message=SimpleNamespace(chat_id=3, message_id=1, chat=SimpleNamespace(type="private")),
                answer=lambda text="", show_alert=False: asyncio.sleep(0, result=answers.append((text, show_alert))),
            )
            ctx_st = SimpleNamespace(user_data={}, bot=FakeBot(), application=SimpleNamespace(bot_data={"db": db, "settings": settings}))
            await support_admin_callback(SimpleNamespace(callback_query=q_del, effective_user=SimpleNamespace(id=3)), ctx_st)
            assert await db.get_support_thread(10) is not None and answers[-1][1] is True

            p_cur = await db.add_product("Global VPN", "Global VPN", "d", "d", "5.00", product_type="XUI")
            await db.update_xui_product_config(p_cur, 10, 50, "vless", host="gl.example.com")
            p_tz = await db.add_product("TZ VPN", "TZ VPN", "d", "d", "5.00", product_type="XUI")
            await db.update_xui_product_config(p_tz, 11, 50, "vless", host="tz.example.com")
            await db.set_product_country_lock(p_tz, "+255")
            cur_p = await db.get_product(p_cur)
            assert await _list_xui_switch_targets(db, {"user_id": 10, "xui_inbound_id": 10}, cur_p) == []
            await db.set_user_verified_phone(10, "+255712345678")
            targs = await _list_xui_switch_targets(db, {"user_id": 10, "xui_inbound_id": 10}, cur_p)
            assert [p["id"] for p in targs] == [p_tz]

            pfile = str(tmp_path / "p_wp3.pickle")
            pers = SafePicklePersistence(filepath=pfile)
            await pers.update_user_data(10, {"await": {"type": "redeem"}, "active_coupon": "OK"})
            await pers.flush()
            loaded = await SafePicklePersistence(filepath=pfile).get_user_data()
            assert loaded[10] == {"active_coupon": "OK"}
        finally:
            db.close()

    asyncio.run(go())


def test_selcom_webhook_secret_and_domain_editable_in_bot(tmp_path):
    from app.handlers.setup import _render_dalipay, _render_selcom, handle_setup_input, setup_callback
    from app.services.webhook_security_service import verify_webhook_secret

    async def go():
        sec_k = "w" * 48
        db = Database(str(tmp_path / "wh_ui.db"), RedeemCrypto(sec_k))
        try:
            settings = make_settings(admin_ids=(1,), redeem_secret=sec_k, selcom_lipa_number="70001264")
            bot = FakeBot()
            ctx = SimpleNamespace(
                user_data={},
                bot=bot,
                application=SimpleNamespace(
                    bot_data={"db": db, "settings": settings, "binance": None, "xui": None, "dalipay": None}
                ),
            )
            owner = SimpleNamespace(id=1, username="own", full_name="Owner")

            # 1) Edit Webhook Domain (URL normalized to clean hostname)
            m_dom = SimpleNamespace(chat_id=1, text="https://pay.mydomain.co.tz/extra", chat=SimpleNamespace(type="private"), delete=lambda: asyncio.sleep(0))
            await handle_setup_input(
                SimpleNamespace(effective_user=owner, effective_message=m_dom),
                ctx,
                {"action": "cfg_edit", "field": "webhook_domain", "back_sec": "selcom"},
            )
            assert settings.webhook_domain == "pay.mydomain.co.tz"
            sel_txt, _ = _render_selcom(settings)
            dp_txt, _ = _render_dalipay(settings)
            assert "https://pay.mydomain.co.tz/webhook/selcom-sms" in sel_txt
            assert "https://pay.mydomain.co.tz/webhook/dalipay" in dp_txt

            # 2) Edit Selcom SMS Webhook Secret (auto-deleted, encrypted in DB, hot-reloaded)
            deleted_flag = {"v": False}
            async def _del():
                deleted_flag["v"] = True
            m_sec = SimpleNamespace(chat_id=1, text="MySuperStrongSecret2026", chat=SimpleNamespace(type="private"), delete=_del)
            await handle_setup_input(
                SimpleNamespace(effective_user=owner, effective_message=m_sec),
                ctx,
                {"action": "cfg_edit", "field": "selcom_sms_webhook_secret", "back_sec": "selcom"},
            )
            assert deleted_flag["v"] is True
            raw_db = await db.get_setting("cfg:selcom_sms_webhook_secret")
            assert raw_db.startswith("ENC:") and "MySuperStrongSecret2026" not in raw_db
            assert settings.selcom_sms_webhook_secret == "MySuperStrongSecret2026"
            assert verify_webhook_secret(settings.selcom_sms_webhook_secret, "MySuperStrongSecret2026") is True

            # 3) 1-Tap Generate SMS Secret button
            q_gen = SimpleNamespace(
                data="cfg:gen:selcom_secret",
                message=SimpleNamespace(chat_id=1, message_id=5, chat=SimpleNamespace(type="private")),
                answer=lambda *a, **k: asyncio.sleep(0),
                edit_message_text=lambda *a, **k: asyncio.sleep(0),
            )
            await setup_callback(SimpleNamespace(callback_query=q_gen, effective_user=owner), ctx)
            assert len(settings.selcom_sms_webhook_secret) >= 24
            assert settings.selcom_sms_webhook_secret != "MySuperStrongSecret2026"
        finally:
            db.close()

    asyncio.run(go())

def test_force_approve_pending_expired_and_clear_sales_stats(tmp_path):
    import time as _t
    from decimal import Decimal
    from app.verifier import PaymentVerifier
    from tests.helpers import FakeBinance

    async def go():
        db = Database(str(tmp_path / "fapp_sclr.db"), RedeemCrypto("f" * 48))
        try:
            await db.upsert_user(10, "u10", "Buyer")
            pid = await db.add_product("TZ eSIM", "TZ eSIM", "d", "d", "5.00")
            await db.add_qr_texts_bulk(pid, ["LPA:1$SMDP$F1", "LPA:1$SMDP$F2", "LPA:1$SMDP$F3"], added_by=1)

            settings = make_settings(admin_ids=(1,), selcom_lipa_number="70001264", usdt_to_tzs_rate=2700)
            bot = FakeBot()
            ver = PaymentVerifier(db=db, binance=FakeBinance(), settings=settings)

            o_pen = await db.create_order(10, 10, pid, "SELCOM_LIPA", 60, default_tzs_rate=2700)
            r1 = await ver.force_approve_order(bot, o_pen["id"], admin_id=1)
            assert r1 is not None and r1["order"]["status"] == "PAID" and r1["delivered"] is True
            assert await ver.force_approve_order(bot, o_pen["id"], admin_id=1) is None

            o_exp = await db.create_order(10, 10, pid, "SELCOM_LIPA", 60, default_tzs_rate=2700)
            now_i = int(_t.time())
            db._conn.execute("UPDATE orders SET status = 'EXPIRED', expires_at = ? WHERE id = ?", (now_i - 1200, o_exp["id"]))
            db._conn.commit()
            exp_list = await db.get_recent_expired_orders(hours=24)
            assert any(x["id"] == o_exp["id"] for x in exp_list)
            r2 = await ver.force_approve_order(bot, o_exp["id"], admin_id=1)
            assert r2 is not None and r2["order"]["status"] == "PAID" and r2["delivered"] is True

            o_old = await db.create_order(10, 10, pid, "BINANCE_PAY", 15)
            await db.fulfill_order_atomic(o_old["id"], "PAY:OLD20", "OLD20", "BINANCE_PAY", "5.00")
            db._conn.execute("UPDATE orders SET created_at = ?, paid_at = ? WHERE id = ?", (now_i - 20 * 86400, now_i - 20 * 86400, o_old["id"]))
            db._conn.commit()

            rep0 = await db.get_sales_report()
            assert rep0["tzs_all_count"] == 2 and rep0["all_count"] == 1

            n_wk = await db.clear_sales_stats("week")
            assert n_wk == 2
            rep_wk = await db.get_sales_report()
            assert rep_wk["tzs_today_count"] == 0 and rep_wk["tzs_all_count"] == 0 and rep_wk["all_count"] == 1
            ch7 = await db.get_daily_sales_series(days=7, default_tzs_rate=2700)
            assert ch7["total_orders"] == 0 and ch7["total_tzs"] == 0

            n_all = await db.clear_sales_stats("all")
            assert n_all == 1
            rep_all = await db.get_sales_report()
            assert rep_all["all_count"] == 0 and rep_all["tzs_all_count"] == 0 and rep_all["top_products"] == []
            ch30 = await db.get_daily_sales_series(days=30, default_tzs_rate=2700)
            assert ch30["total_orders"] == 0 and ch30["total_rev_usdt"] == Decimal("0.00")
            prof_all = await db.get_profit_report(default_tzs_rate=2700)
            assert prof_all["all"]["paid_orders"] == 0
            assert await db.get_sales_rows_for_export("all") == []
            assert len(await db.get_user_orders(10)) == 3

            assert await db.count_cleared_sales_stats() == 3
            assert await db.clear_sales_stats("restore") == 3
            rep_back = await db.get_sales_report()
            assert rep_back["tzs_all_count"] == 2 and rep_back["all_count"] == 1
        finally:
            db.close()

    asyncio.run(go())

def test_vendor_shops_and_earnings_dashboard(tmp_path):
    from decimal import Decimal
    from app.handlers.vendor_earnings import (
        render_vendor_earnings_detail,
        render_vendors_earnings_list,
        vendor_earnings_callback,
        vendors_earnings_cmd,
    )

    async def go():
        db = Database(str(tmp_path / "ve_dash.db"), RedeemCrypto("v" * 48))
        try:
            await db.upsert_user(1, "owner", "Owner")
            await db.upsert_user(50, "juma_v", "Juma Vendor")
            await db.upsert_user(51, "asha_v", "Asha Vendor")
            await db.upsert_user(60, "buyer", "Buyer One")

            v1 = await db.apply_vendor(50, "Juma VPN", "VPN", "Fast", "M-Pesa 0755111222", commission_pct=10)
            await db.set_vendor_status(v1["id"], "ACTIVE", admin_id=1)
            v2 = await db.apply_vendor(51, "Asha Design", "Design", "Logos", "Tigo 0712333444", commission_pct=20)
            await db.set_vendor_status(v2["id"], "ACTIVE", admin_id=1)

            p1 = await db.add_vendor_product(v1["id"], "VPN 30d", "VPN 30d", "d", "d", "10.00", "Juma VPN", "CODE")
            await db.add_qr_texts_bulk(p1, ["CODE-1", "CODE-2"], added_by=50)
            await db.approve_vendor_product(p1, approve=True)

            p2 = await db.add_vendor_product(v2["id"], "Logo Pro", "Logo Pro", "d", "d", "20.00", "Asha Design", "MANUAL")
            await db.approve_vendor_product(p2, approve=True)

            o1 = await db.create_order(60, 60, p1, "BINANCE_PAY", 15)
            await db.fulfill_order_atomic(o1["id"], "PAY:VE1", "VE1", "BINANCE_PAY", "10.00")
            await db.credit_vendor_sale(o1["id"])
            po1 = await db.request_vendor_payout(v1["id"], Decimal("5.00"))
            await db.resolve_vendor_payout(po1["id"], approve=True, admin_id=1)

            o2 = await db.create_order(60, 60, p2, "SELCOM_LIPA", 60, default_tzs_rate=2700)
            await db.submit_payment_proof(o2["id"], 60, "pf_ve2", unique_id="u_ve2")
            await db.approve_manual_order_atomic(o2["id"], admin_id=1, allow_self=True)
            await db.credit_vendor_sale(o2["id"], default_tzs_rate=2700)

            rep = await db.get_vendors_earnings_report(default_tzs_rate=2700)
            assert rep["totals"]["shops_total"] == 2 and rep["totals"]["shops_active"] == 2
            assert rep["totals"]["sales_count"] == 2
            assert rep["totals"]["gross_usdt"] == Decimal("30.00")
            assert rep["totals"]["net_usdt"] == Decimal("25.00")
            assert rep["totals"]["commission_usdt"] == Decimal("5.00")
            assert rep["totals"]["balance_usdt"] == Decimal("4.00")
            assert rep["totals"]["pending_escrow_usdt"] == Decimal("16.00")
            assert rep["totals"]["paid_out_usdt"] == Decimal("5.00")

            settings = make_settings(admin_ids=(1,), usdt_to_tzs_rate=2700)
            txt, kb = await render_vendors_earnings_list(db, settings)
            assert "Juma VPN" in txt and "Asha Design" in txt and "$30.00" in txt and "$5.00" in txt
            cbs = [b.callback_data for row in kb.inline_keyboard for b in row]
            assert f"vrev:v:{v1['id']}:ALL:0" in cbs

            d_res = await render_vendor_earnings_detail(db, settings, v1["id"])
            assert d_res is not None and "Juma VPN" in d_res[0] and "$9.00" in d_res[0]

            replies_no: list[str] = []
            m_no = SimpleNamespace(text="/vendors", reply_text=lambda t, **k: asyncio.sleep(0, result=replies_no.append(t)))
            ctx = SimpleNamespace(user_data={}, bot=FakeBot(), application=SimpleNamespace(bot_data={"db": db, "settings": settings}))
            await vendors_earnings_cmd(
                SimpleNamespace(effective_user=SimpleNamespace(id=50), effective_message=m_no, effective_chat=SimpleNamespace(id=50, type="private")),
                ctx,
            )
            assert any("Owner only" in r for r in replies_no)

            edits: list[str] = []
            q = SimpleNamespace(
                data=f"vrev:v:{v2['id']}:ALL:0",
                message=SimpleNamespace(chat_id=1, message_id=9, chat=SimpleNamespace(type="private")),
                answer=lambda *a, **k: asyncio.sleep(0),
                edit_message_text=lambda text="", **k: asyncio.sleep(0, result=edits.append(text)),
            )
            await vendor_earnings_callback(SimpleNamespace(callback_query=q, effective_user=SimpleNamespace(id=1)), ctx)
            assert edits and "Asha Design" in edits[-1] and "$16.00" in edits[-1]
        finally:
            db.close()

    asyncio.run(go())


def test_admin_panel_has_vendors_earnings_button():
    import inspect
    import app.keyboards as kb_mod
    import app.handlers.admin as adm_mod
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup

    patched_mod = next(
        (m for m in (kb_mod, adm_mod) if hasattr(m, "_inject_admin_vendors_btn")),
        None,
    )
    assert patched_mod is not None

    inj = getattr(patched_mod, "_inject_admin_vendors_btn")
    sample_kb = InlineKeyboardMarkup([
        [InlineKeyboardButton(text="Sales", callback_data="a:rep")],
        [InlineKeyboardButton(text="Home", callback_data="m:home")],
    ])
    own_kb = inj(sample_kb, is_owner=True)
    own_cbs = [b.callback_data for r in own_kb.inline_keyboard for b in r if getattr(b, "callback_data", None)]
    assert "vrev:list:ALL:0" in own_cbs

    stf_kb = inj(sample_kb, is_owner=False)
    stf_cbs = [b.callback_data for r in stf_kb.inline_keyboard for b in r if getattr(b, "callback_data", None)]
    assert "vrev:list:ALL:0" not in stf_cbs

    fn = next(
        (
            getattr(patched_mod, name)
            for name in ("admin_menu_kb", "admin_hub_kb", "admin_panel_kb", "admin_home_kb", "_admin_home_kb")
            if hasattr(patched_mod, name)
        ),
        None,
    )
    assert fn is not None
    assert "_inject_admin_vendors_btn" in inspect.getsource(fn)

    sig = inspect.signature(fn)
    req_other = [
        name for name, prm in sig.parameters.items()
        if name != "is_owner"
        and prm.default is inspect.Parameter.empty
        and prm.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
    ]
    if not req_other:
        kb_own = fn(is_owner=True) if "is_owner" in sig.parameters else fn()
        cbs_own = [b.callback_data for row in kb_own.inline_keyboard for b in row if getattr(b, "callback_data", None)]
        assert "vrev:list:ALL:0" in cbs_own
        if "is_owner" in sig.parameters:
            kb_stf = fn(is_owner=False)
            cbs_stf = [b.callback_data for row in kb_stf.inline_keyboard for b in row if getattr(b, "callback_data", None)]
            assert "vrev:list:ALL:0" not in cbs_stf

def test_vendor_escrow_offline_clear_and_release(tmp_path):
    from decimal import Decimal
    from app.handlers.vendor_earnings import render_vendor_earnings_detail, vendor_earnings_callback

    async def go():
        db = Database(str(tmp_path / "ve_esc_off.db"), RedeemCrypto("e" * 48))
        try:
            await db.upsert_user(1, "owner", "Owner")
            await db.upsert_user(70, "v_clear", "Vendor Clear")
            await db.upsert_user(71, "v_rel", "Vendor Release")
            await db.upsert_user(80, "buyer", "Buyer")

            v1 = await db.apply_vendor(70, "Shop Clear", "Cat", "Desc", "0755000001", commission_pct=10)
            await db.set_vendor_status(v1["id"], "ACTIVE", admin_id=1)
            p1 = await db.add_vendor_product(v1["id"], "Srv 1", "Srv 1", "d", "d", "10.00", "Shop Clear", "MANUAL")
            await db.approve_vendor_product(p1, approve=True)

            v2 = await db.apply_vendor(71, "Shop Release", "Cat", "Desc", "0755000002", commission_pct=20)
            await db.set_vendor_status(v2["id"], "ACTIVE", admin_id=1)
            p2 = await db.add_vendor_product(v2["id"], "Srv 2", "Srv 2", "d", "d", "20.00", "Shop Release", "MANUAL")
            await db.approve_vendor_product(p2, approve=True)

            o1 = await db.create_order(80, 80, p1, "BINANCE_PAY", 15)
            await db.fulfill_order_atomic(o1["id"], "PAY:EC1", "EC1", "BINANCE_PAY", "10.00")
            await db.credit_vendor_sale(o1["id"])

            o2 = await db.create_order(80, 80, p2, "BINANCE_PAY", 15)
            await db.fulfill_order_atomic(o2["id"], "PAY:EC2", "EC2", "BINANCE_PAY", "20.00")
            await db.credit_vendor_sale(o2["id"])

            settings = make_settings(admin_ids=(1,), usdt_to_tzs_rate=2700)
            d1 = await render_vendor_earnings_detail(db, settings, v1["id"])
            assert d1 is not None
            cbs1 = [b.callback_data for r in d1[1].inline_keyboard for b in r]
            assert f"vrev:esc:ask:clear:{v1['id']}:ALL:0" in cbs1
            assert f"vrev:esc:ask:release:{v1['id']}:ALL:0" in cbs1

            bot = FakeBot()
            ctx = SimpleNamespace(user_data={}, bot=bot, application=SimpleNamespace(bot_data={"db": db, "settings": settings}))
            edits: list[str] = []
            q1 = SimpleNamespace(
                data=f"vrev:esc:go:clear:{v1['id']}:ALL:0",
                message=SimpleNamespace(chat_id=1, message_id=10, chat=SimpleNamespace(type="private")),
                answer=lambda *a, **k: asyncio.sleep(0),
                edit_message_text=lambda text="", **k: asyncio.sleep(0, result=edits.append(text)),
            )
            await vendor_earnings_callback(SimpleNamespace(callback_query=q1, effective_user=SimpleNamespace(id=1, username="owner", full_name="Owner")), ctx)
            det1_after = await db.get_vendor_earnings_detail(v1["id"], default_tzs_rate=2700)
            assert det1_after["vendor"]["pending_escrow_usdt"] == Decimal("0.00")
            assert det1_after["vendor"]["balance_usdt"] == Decimal("0.00")
            o1_row = db._conn.execute("SELECT status, escrow_released FROM orders WHERE id = ?", (o1["id"],)).fetchone()
            assert o1_row["status"] == "PAID" and int(o1_row["escrow_released"]) == 1

            q2 = SimpleNamespace(
                data=f"vrev:esc:go:release:{v2['id']}:ALL:0",
                message=SimpleNamespace(chat_id=1, message_id=11, chat=SimpleNamespace(type="private")),
                answer=lambda *a, **k: asyncio.sleep(0),
                edit_message_text=lambda text="", **k: asyncio.sleep(0, result=edits.append(text)),
            )
            await vendor_earnings_callback(SimpleNamespace(callback_query=q2, effective_user=SimpleNamespace(id=1, username="owner", full_name="Owner")), ctx)
            det2_after = await db.get_vendor_earnings_detail(v2["id"], default_tzs_rate=2700)
            assert det2_after["vendor"]["pending_escrow_usdt"] == Decimal("0.00")
            assert det2_after["vendor"]["balance_usdt"] == Decimal("16.00")
            o2_row = db._conn.execute("SELECT status, escrow_released FROM orders WHERE id = ?", (o2["id"],)).fetchone()
            assert o2_row["status"] == "PAID" and int(o2_row["escrow_released"]) == 1
        finally:
            db.close()

    asyncio.run(go())

def test_custom_welcome_message_setup_and_render(tmp_path):
    from app.handlers.setup import _render_store, handle_setup_input

    async def go():
        sec_k = "m" * 48
        db = Database(str(tmp_path / "wm_test.db"), RedeemCrypto(sec_k))
        try:
            settings = make_settings(admin_ids=(1,), redeem_secret=sec_k)
            txt0, kb0 = _render_store(settings)
            cbs0 = [b.callback_data for r in kb0.inline_keyboard for b in r]
            assert "cfg:ed:welcome_message" in cbs0
            assert "Default" in txt0

            bot = FakeBot()
            ctx = SimpleNamespace(
                user_data={},
                bot=bot,
                application=SimpleNamespace(bot_data={"db": db, "settings": settings, "binance": None, "xui": None, "dalipay": None}),
            )
            owner = SimpleNamespace(id=1, username="own", full_name="Owner")
            custom_msg = "⚡ Karibu DukaFlow!\n\nChagua huduma hapa chini:"
            msg = SimpleNamespace(chat_id=1, text=custom_msg, chat=SimpleNamespace(type="private"), delete=lambda: asyncio.sleep(0))
            await handle_setup_input(
                SimpleNamespace(effective_user=owner, effective_message=msg),
                ctx,
                {"action": "cfg_edit", "field": "welcome_message", "back_sec": "store"},
            )
            assert settings.welcome_message == custom_msg
            txt1, _ = _render_store(settings)
            assert "Custom" in txt1

            msg_clr = SimpleNamespace(chat_id=1, text="CLEAR", chat=SimpleNamespace(type="private"), delete=lambda: asyncio.sleep(0))
            await handle_setup_input(
                SimpleNamespace(effective_user=owner, effective_message=msg_clr),
                ctx,
                {"action": "cfg_edit", "field": "welcome_message", "back_sec": "store"},
            )
            assert settings.welcome_message == ""
        finally:
            db.close()

    asyncio.run(go())

def test_miniapp_full_bot_parity(tmp_path):
    import hashlib
    import hmac
    import json
    import time as _t
    from urllib.parse import urlencode
    from app.verifier import PaymentVerifier
    from app.webapp_api import handle_webapp_api
    from tests.helpers import FakeBinance

    def make_init_data(user_id: int, token: str, username: str = "u", first_name: str = "User") -> str:
        pairs = {
            "auth_date": str(int(_t.time())),
            "user": json.dumps({"id": user_id, "username": username, "first_name": first_name}),
        }
        dcs = "\n".join(f"{k}={pairs[k]}" for k in sorted(pairs))
        sk = hmac.new(b"WebAppData", token.encode("utf-8"), hashlib.sha256).digest()
        pairs["hash"] = hmac.new(sk, dcs.encode("utf-8"), hashlib.sha256).hexdigest()
        return urlencode(pairs)

    async def go():
        db = Database(str(tmp_path / "miniapp_parity.db"), RedeemCrypto("w" * 48))
        try:
            await db.upsert_user(1, "owner", "Owner")
            await db.upsert_user(20, "buyer", "Buyer")
            await db.upsert_user(30, "vnd", "Vendor")
            pid = await db.add_product("Global eSIM", "Global eSIM", "d", "d", "5.00")
            await db.add_qr_texts_bulk(pid, ["LPA:1$SMDP$M1", "LPA:1$SMDP$M2"], added_by=1)

            settings = make_settings(admin_ids=(1,), bot_token="123456:TESTTOKEN", selcom_lipa_number="70001264", usdt_to_tzs_rate=2700)
            bot = FakeBot()
            ver = PaymentVerifier(db=db, binance=FakeBinance(), settings=settings)

            h_own = {"x-telegram-init-data": make_init_data(1, settings.bot_token, "owner", "Owner")}
            h_buy = {"x-telegram-init-data": make_init_data(20, settings.bot_token, "buyer", "Buyer")}

            st, _, res = await handle_webapp_api(
                method="POST", path="/api/shop/admin/store-identity", qparams={}, headers=h_own,
                body_bytes=json.dumps({"store_name": "DukaFlow", "welcome_message": "Karibu DukaFlow!"}).encode(),
                bot=bot, db=db, settings=settings, verifier=ver,
            )
            assert st == 200 and res["store_name"] == "DukaFlow" and settings.welcome_message == "Karibu DukaFlow!"

            st, _, cat = await handle_webapp_api(
                method="GET", path="/api/shop/catalog", qparams={}, headers=h_buy,
                body_bytes=None, bot=bot, db=db, settings=settings, verifier=ver,
            )
            assert st == 200 and cat["welcome_message"] == "Karibu DukaFlow!" and cat["store_name"] == "DukaFlow"

            await db.set_setting("usdt_tzs_rate", "2850")
            st, _, acc = await handle_webapp_api(
                method="GET", path="/api/shop/account", qparams={}, headers=h_buy,
                body_bytes=None, bot=bot, db=db, settings=settings, verifier=ver,
            )
            assert st == 200 and acc["tzs_rate"] == 2850

            if "BINANCE_PAY" in settings.enabled_payment_methods():
                st, _, bp = await handle_webapp_api(
                    method="POST", path="/api/shop/checkout", qparams={}, headers=h_buy,
                    body_bytes=json.dumps({"mode": "binance_pay_single", "product_id": pid, "qty": 1}).encode(),
                    bot=bot, db=db, settings=settings, verifier=ver,
                )
                assert st == 200 and bp["payment_method"] == "BINANCE_PAY"
                oid = bp["order_id"]
            else:
                o_s = await db.create_order(20, 20, pid, "SELCOM_LIPA", 60, default_tzs_rate=2850)
                oid = o_s["id"]

            st, _, _ = await handle_webapp_api(
                method="POST", path="/api/shop/admin/force-approve", qparams={}, headers=h_buy,
                body_bytes=json.dumps({"order_id": oid}).encode(),
                bot=bot, db=db, settings=settings, verifier=ver,
            )
            assert st == 403

            st, _, fa = await handle_webapp_api(
                method="POST", path="/api/shop/admin/force-approve", qparams={}, headers=h_own,
                body_bytes=json.dumps({"order_id": oid}).encode(),
                bot=bot, db=db, settings=settings, verifier=ver,
            )
            assert st == 200 and fa["status"] == "PAID" and fa["delivered"] is True

            st, _, cl = await handle_webapp_api(
                method="POST", path="/api/shop/admin/clear-sales", qparams={}, headers=h_own,
                body_bytes=json.dumps({"scope": "week"}).encode(),
                bot=bot, db=db, settings=settings, verifier=ver,
            )
            assert st == 200 and cl["affected"] == 1
            st, _, rs = await handle_webapp_api(
                method="POST", path="/api/shop/admin/clear-sales", qparams={}, headers=h_own,
                body_bytes=json.dumps({"scope": "restore"}).encode(),
                bot=bot, db=db, settings=settings, verifier=ver,
            )
            assert st == 200 and rs["affected"] == 1

            v1 = await db.apply_vendor(30, "VShop", "Cat", "Desc", "0755111000", commission_pct=10)
            await db.set_vendor_status(v1["id"], "ACTIVE", admin_id=1)
            vp = await db.add_vendor_product(v1["id"], "VSrv", "VSrv", "d", "d", "10.00", "VShop", "MANUAL")
            await db.approve_vendor_product(vp, approve=True)
            vo = await db.create_order(20, 20, vp, "BINANCE_PAY", 15)
            await db.fulfill_order_atomic(vo["id"], "PAY:VMA1", "VMA1", "BINANCE_PAY", "10.00")
            await db.credit_vendor_sale(vo["id"])

            st, _, vlist = await handle_webapp_api(
                method="GET", path="/api/shop/admin/vendors", qparams={"status": ["ALL"]}, headers=h_own,
                body_bytes=None, bot=bot, db=db, settings=settings, verifier=ver,
            )
            assert st == 200 and vlist["totals"]["shops_total"] == 1 and vlist["totals"]["pending_escrow_usdt"] == "9.00"

            st, _, esc_r = await handle_webapp_api(
                method="POST", path="/api/shop/admin/vendor-escrow", qparams={}, headers=h_own,
                body_bytes=json.dumps({"vendor_id": v1["id"], "mode": "clear"}).encode(),
                bot=bot, db=db, settings=settings, verifier=ver,
            )
            assert st == 200 and esc_r["new_pending_usdt"] == "0.00"
        finally:
            db.close()

    asyncio.run(go())

def test_miniapp_full_admin_crud(tmp_path):
    import hashlib
    import hmac
    import json
    import time as _t
    from decimal import Decimal
    from urllib.parse import urlencode
    from app.verifier import PaymentVerifier
    from app.webapp_api import handle_webapp_api
    from tests.helpers import FakeBinance

    def make_init_data(user_id: int, token: str, username: str = "u", first_name: str = "User") -> str:
        pairs = {
            "auth_date": str(int(_t.time())),
            "user": json.dumps({"id": user_id, "username": username, "first_name": first_name}),
        }
        dcs = "\n".join(f"{k}={pairs[k]}" for k in sorted(pairs))
        sk = hmac.new(b"WebAppData", token.encode("utf-8"), hashlib.sha256).digest()
        pairs["hash"] = hmac.new(sk, dcs.encode("utf-8"), hashlib.sha256).hexdigest()
        return urlencode(pairs)

    async def go():
        db = Database(str(tmp_path / "miniapp_crud.db"), RedeemCrypto("c" * 48))
        try:
            await db.upsert_user(1, "owner", "Owner")
            await db.upsert_user(20, "buyer", "Buyer")
            await db.upsert_user(30, "vnd", "Vendor")
            settings = make_settings(admin_ids=(1,), bot_token="123456:CRUDTOKEN", selcom_lipa_number="70001264", usdt_to_tzs_rate=2700)
            bot = FakeBot()
            ver = PaymentVerifier(db=db, binance=FakeBinance(), settings=settings)

            h_own = {"x-telegram-init-data": make_init_data(1, settings.bot_token, "owner", "Owner")}
            h_buy = {"x-telegram-init-data": make_init_data(20, settings.bot_token, "buyer", "Buyer")}

            st, _, cr = await handle_webapp_api(
                method="POST", path="/api/shop/admin/product-save", qparams={}, headers=h_own,
                body_bytes=json.dumps({
                    "name_sw": "TZ eSIM 10GB", "name_en": "TZ eSIM 10GB",
                    "desc_sw": "Kasi kubwa", "price_usdt": "8.50",
                    "price_tzs_override": "22000", "category": "Tanzania", "type": "ESIM",
                    "delivery_note": "Scan QR fasta",
                }).encode(),
                bot=bot, db=db, settings=settings, verifier=ver,
            )
            assert st == 200 and cr["created"] is True
            pid = cr["product_id"]

            st, _, sa = await handle_webapp_api(
                method="POST", path="/api/shop/admin/stock-add", qparams={}, headers=h_own,
                body_bytes=json.dumps({"product_id": pid, "items_text": "LPA:1$SMDP$C1\nLPA:1$SMDP$C2"}).encode(),
                bot=bot, db=db, settings=settings, verifier=ver,
            )
            assert st == 200 and sa["added"] == 2

            st, _, pd = await handle_webapp_api(
                method="GET", path="/api/shop/admin/product-detail", qparams={"id": [str(pid)]}, headers=h_own,
                body_bytes=None, bot=bot, db=db, settings=settings, verifier=ver,
            )
            assert st == 200 and pd["product"]["stock_available"] == 2

            st, _, _ = await handle_webapp_api(
                method="POST", path="/api/shop/admin/product-delete", qparams={}, headers=h_buy,
                body_bytes=json.dumps({"product_id": pid}).encode(),
                bot=bot, db=db, settings=settings, verifier=ver,
            )
            assert st == 403

            st, _, cp = await handle_webapp_api(
                method="POST", path="/api/shop/admin/coupon-create", qparams={}, headers=h_own,
                body_bytes=json.dumps({"code": "FLOW15", "discount_type": "PCT", "value": "15", "max_uses": 50, "valid_days": 14}).encode(),
                bot=bot, db=db, settings=settings, verifier=ver,
            )
            assert st == 200 and cp["code"] == "FLOW15"

            st, _, fl = await handle_webapp_api(
                method="POST", path="/api/shop/admin/flash-set", qparams={}, headers=h_own,
                body_bytes=json.dumps({"title": "Weekend Blitz", "pct": 20, "hours": 12}).encode(),
                bot=bot, db=db, settings=settings, verifier=ver,
            )
            assert st == 200 and fl["flash_sale"]["pct"] == 20

            await db.add_support_message(20, "USER", text="Naomba msaada")
            st, _, ths = await handle_webapp_api(
                method="GET", path="/api/shop/admin/support-threads", qparams={"status": ["OPEN"]}, headers=h_own,
                body_bytes=None, bot=bot, db=db, settings=settings, verifier=ver,
            )
            assert st == 200 and any(t["user_id"] == 20 for t in ths["threads"])

            st, _, rep = await handle_webapp_api(
                method="POST", path="/api/shop/admin/support-reply", qparams={}, headers=h_own,
                body_bytes=json.dumps({"user_id": 20, "text": "Karibu, tunakusaidia sasa!"}).encode(),
                bot=bot, db=db, settings=settings, verifier=ver,
            )
            assert st == 200 and rep["ok"] is True

            st, _, stc = await handle_webapp_api(
                method="POST", path="/api/shop/admin/support-status", qparams={}, headers=h_own,
                body_bytes=json.dumps({"user_id": 20, "status": "CLOSED"}).encode(),
                bot=bot, db=db, settings=settings, verifier=ver,
            )
            assert st == 200 and stc["status"] == "CLOSED"

            st, _, wa = await handle_webapp_api(
                method="POST", path="/api/shop/admin/wallet-adjust", qparams={}, headers=h_own,
                body_bytes=json.dumps({"user_id": 20, "delta_usdt": "12.50", "note": "Bonus"}).encode(),
                bot=bot, db=db, settings=settings, verifier=ver,
            )
            assert st == 200 and wa["new_balance_usdt"] == "12.50"

            o1 = await db.create_order(20, 20, pid, "BINANCE_PAY", 15)
            await db.fulfill_order_atomic(o1["id"], "PAY:CR1", "CR1", "BINANCE_PAY", "8.50")
            st, _, od = await handle_webapp_api(
                method="GET", path="/api/shop/admin/order-detail", qparams={"id": [str(o1["id"])]}, headers=h_own,
                body_bytes=None, bot=bot, db=db, settings=settings, verifier=ver,
            )
            assert st == 200 and od["order"]["status"] == "PAID"

            st, _, rf = await handle_webapp_api(
                method="POST", path="/api/shop/admin/order-action", qparams={}, headers=h_own,
                body_bytes=json.dumps({"order_id": o1["id"], "action": "refund_wallet"}).encode(),
                bot=bot, db=db, settings=settings, verifier=ver,
            )
            assert st == 200 and Decimal(rf["refunded_usdt"]) > Decimal("0")

            v1 = await db.apply_vendor(30, "Duka Pro", "VPN", "Fast", "0755000999", commission_pct=15)
            st, _, vm = await handle_webapp_api(
                method="POST", path="/api/shop/admin/vendor-manage", qparams={}, headers=h_own,
                body_bytes=json.dumps({"vendor_id": v1["id"], "status": "ACTIVE", "commission_pct": 12}).encode(),
                bot=bot, db=db, settings=settings, verifier=ver,
            )
            assert st == 200
            v_after = await db.get_vendor(v1["id"])
            assert v_after["status"] == "ACTIVE" and int(v_after["commission_pct"]) == 12

            st, _, su = await handle_webapp_api(
                method="POST", path="/api/shop/admin/setup", qparams={}, headers=h_own,
                body_bytes=json.dumps({
                    "store_name": "DukaFlow",
                    "support_contact": "@DukaFlowSupport",
                    "order_expire_minutes": 20,
                    "low_stock_threshold": 8,
                    "tzs_rate": 2750,
                }).encode(),
                bot=bot, db=db, settings=settings, verifier=ver,
            )
            assert st == 200 and settings.order_expire_minutes == 20 and settings.low_stock_threshold == 8
            assert await db.get_tzs_rate(2700) == 2750
        finally:
            db.close()

    asyncio.run(go())

def test_miniapp_vendor_portal(tmp_path):
    import hashlib
    import hmac
    import json
    import time as _t
    from urllib.parse import urlencode
    from app.verifier import PaymentVerifier
    from app.webapp_api import handle_webapp_api
    from tests.helpers import FakeBinance

    def make_init_data(user_id: int, token: str, username: str = "u", first_name: str = "User") -> str:
        pairs = {
            "auth_date": str(int(_t.time())),
            "user": json.dumps({"id": user_id, "username": username, "first_name": first_name}),
        }
        dcs = "\n".join(f"{k}={pairs[k]}" for k in sorted(pairs))
        sk = hmac.new(b"WebAppData", token.encode("utf-8"), hashlib.sha256).digest()
        pairs["hash"] = hmac.new(sk, dcs.encode("utf-8"), hashlib.sha256).hexdigest()
        return urlencode(pairs)

    async def go():
        db = Database(str(tmp_path / "miniapp_vendor.db"), RedeemCrypto("v" * 48))
        try:
            await db.upsert_user(1, "owner", "Owner")
            await db.upsert_user(40, "juma", "Juma Shop")
            await db.upsert_user(41, "buyer", "Buyer")
            settings = make_settings(admin_ids=(1,), bot_token="123456:VNDTOKEN", selcom_lipa_number="70001264", usdt_to_tzs_rate=2700)
            bot = FakeBot()
            ver = PaymentVerifier(db=db, binance=FakeBinance(), settings=settings)

            h_vnd = {"x-telegram-init-data": make_init_data(40, settings.bot_token, "juma", "Juma Shop")}
            h_buy = {"x-telegram-init-data": make_init_data(41, settings.bot_token, "buyer", "Buyer")}

            st, _, cat0 = await handle_webapp_api(
                method="GET", path="/api/shop/catalog", qparams={}, headers=h_vnd,
                body_bytes=None, bot=bot, db=db, settings=settings, verifier=ver,
            )
            assert st == 200 and cat0["is_vendor"] is False

            st, _, _ = await handle_webapp_api(
                method="GET", path="/api/shop/vendor/dashboard", qparams={}, headers=h_vnd,
                body_bytes=None, bot=bot, db=db, settings=settings, verifier=ver,
            )
            assert st == 403

            st, _, ap = await handle_webapp_api(
                method="POST", path="/api/shop/vendor/apply", qparams={}, headers=h_vnd,
                body_bytes=json.dumps({"shop_name": "Juma Hub", "category": "VPN", "description": "Fast VPN", "payout_info": "M-Pesa 0755111222"}).encode(),
                bot=bot, db=db, settings=settings, verifier=ver,
            )
            assert st == 200 and ap["status"] == "PENDING"
            await db.set_vendor_status(ap["vendor_id"], "ACTIVE", admin_id=1)

            st, _, cat1 = await handle_webapp_api(
                method="GET", path="/api/shop/catalog", qparams={}, headers=h_vnd,
                body_bytes=None, bot=bot, db=db, settings=settings, verifier=ver,
            )
            assert st == 200 and cat1["is_vendor"] is True and cat1["vendor_status"] == "ACTIVE"

            st, _, pr = await handle_webapp_api(
                method="POST", path="/api/shop/vendor/product-save", qparams={}, headers=h_vnd,
                body_bytes=json.dumps({"name": "VPN VIP", "price_usdt": "10.00", "desc": "30 days", "type": "CODE"}).encode(),
                bot=bot, db=db, settings=settings, verifier=ver,
            )
            assert st == 200 and pr["created"] is True
            vpid = pr["product_id"]
            await db.approve_vendor_product(vpid, approve=True)

            st, _, stk = await handle_webapp_api(
                method="POST", path="/api/shop/vendor/stock-add", qparams={}, headers=h_vnd,
                body_bytes=json.dumps({"product_id": vpid, "items_text": "KEY-1\nKEY-2"}).encode(),
                bot=bot, db=db, settings=settings, verifier=ver,
            )
            assert st == 200 and stk["added"] == 2

            o1 = await db.create_order(41, 41, vpid, "BINANCE_PAY", 15)
            await db.fulfill_order_atomic(o1["id"], "PAY:VP1", "VP1", "BINANCE_PAY", "10.00")
            await db.credit_vendor_sale(o1["id"])

            st, _, dash = await handle_webapp_api(
                method="GET", path="/api/shop/vendor/dashboard", qparams={}, headers=h_vnd,
                body_bytes=None, bot=bot, db=db, settings=settings, verifier=ver,
            )
            assert st == 200 and dash["vendor"]["shop_name"] == "Juma Hub" and dash["vendor"]["balance_usdt"] == "9.00"
            assert len(dash["products"]) == 1 and dash["products"][0]["stock"] == 1

            st, _, po = await handle_webapp_api(
                method="POST", path="/api/shop/vendor/payout", qparams={}, headers=h_vnd,
                body_bytes=json.dumps({"amount_usdt": "5.00", "payout_info": "M-Pesa 0755111222"}).encode(),
                bot=bot, db=db, settings=settings, verifier=ver,
            )
            assert st == 200 and po["ok"] is True

            st, _, _ = await handle_webapp_api(
                method="GET", path="/api/shop/vendor/dashboard", qparams={}, headers=h_buy,
                body_bytes=None, bot=bot, db=db, settings=settings, verifier=ver,
            )
            assert st == 403
        finally:
            db.close()

    asyncio.run(go())

def test_all_4_priorities_security_customer_analytics_sla(tmp_path):
    import hashlib
    import hmac
    import json
    import time as _t
    from urllib.parse import urlencode
    from app.vendor_sla import run_vendor_sla_check
    from app.verifier import PaymentVerifier
    from app.webapp_api import handle_webapp_api
    from app.webapp_features import check_rate_limit, reset_rate_limiter
    from tests.helpers import FakeBinance

    def make_init_data(user_id: int, token: str, username: str = "u", first_name: str = "User") -> str:
        pairs = {
            "auth_date": str(int(_t.time())),
            "user": json.dumps({"id": user_id, "username": username, "first_name": first_name}),
        }
        dcs = "\n".join(f"{k}={pairs[k]}" for k in sorted(pairs))
        sk = hmac.new(b"WebAppData", token.encode("utf-8"), hashlib.sha256).digest()
        pairs["hash"] = hmac.new(sk, dcs.encode("utf-8"), hashlib.sha256).hexdigest()
        return urlencode(pairs)

    async def go():
        reset_rate_limiter()
        db = Database(str(tmp_path / "all4_test.db"), RedeemCrypto("z" * 48))
        try:
            await db.upsert_user(1, "owner", "Owner")
            await db.upsert_user(20, "buyer", "Buyer")
            await db.upsert_user(30, "vnd", "Vendor")
            pid = await db.add_product("TZ eSIM", "TZ eSIM", "d", "d", "5.00")
            settings = make_settings(admin_ids=(1,), bot_token="123456:ALL4TOKEN", selcom_lipa_number="70001264", usdt_to_tzs_rate=2700)
            bot = FakeBot()
            ver = PaymentVerifier(db=db, binance=FakeBinance(), settings=settings)

            h_own = {"x-telegram-init-data": make_init_data(1, settings.bot_token, "owner", "Owner")}
            h_buy = {"x-telegram-init-data": make_init_data(20, settings.bot_token, "buyer", "Buyer")}

            reset_rate_limiter()
            for _ in range(18):
                ok_rl, _ = check_rate_limit(999, "/api/shop/checkout", "POST", is_operator=False)
                assert ok_rl is True
            ok_rl_over, retry_s = check_rate_limit(999, "/api/shop/checkout", "POST", is_operator=False)
            assert ok_rl_over is False and retry_s >= 1
            reset_rate_limiter()

            st, _, wl = await handle_webapp_api(
                method="POST", path="/api/shop/waitlist", qparams={}, headers=h_buy,
                body_bytes=json.dumps({"product_id": pid}).encode(),
                bot=bot, db=db, settings=settings, verifier=ver,
            )
            assert st == 200 and wl["waitlist_count"] >= 1

            st, _, sp_post = await handle_webapp_api(
                method="POST", path="/api/shop/support", qparams={}, headers=h_buy,
                body_bytes=json.dumps({"text": "Habari, naomba msaada wa eSIM"}).encode(),
                bot=bot, db=db, settings=settings, verifier=ver,
            )
            assert st == 200 and sp_post["ok"] is True

            st, _, sp_get = await handle_webapp_api(
                method="GET", path="/api/shop/support", qparams={}, headers=h_buy,
                body_bytes=None, bot=bot, db=db, settings=settings, verifier=ver,
            )
            assert st == 200 and any("msaada wa eSIM" in m["text"] for m in sp_get["messages"])

            await db.add_qr_texts_bulk(pid, ["LPA:1$SMDP$A1"], added_by=1)
            o1 = await db.create_order(20, 20, pid, "BINANCE_PAY", 15, is_gift=True)
            await db.fulfill_order_atomic(o1["id"], "PAY:A41", "A41", "BINANCE_PAY", "5.00")

            st, _, rv = await handle_webapp_api(
                method="POST", path="/api/shop/order-review", qparams={}, headers=h_buy,
                body_bytes=json.dumps({"order_id": o1["id"], "rating": 5, "comment": "Safi sana!"}).encode(),
                bot=bot, db=db, settings=settings, verifier=ver,
            )
            assert st == 200 and rv["rating"] == 5

            st, _, ar = await handle_webapp_api(
                method="POST", path="/api/shop/auto-renew", qparams={}, headers=h_buy,
                body_bytes=json.dumps({"order_id": o1["id"]}).encode(),
                bot=bot, db=db, settings=settings, verifier=ver,
            )
            assert st == 200 and ar["auto_renew"] is True

            st, _, an = await handle_webapp_api(
                method="GET", path="/api/shop/admin/analytics", qparams={}, headers=h_own,
                body_bytes=None, bot=bot, db=db, settings=settings, verifier=ver,
            )
            assert st == 200 and len(an["daily_7d"]) == 7

            st, _, ex = await handle_webapp_api(
                method="POST", path="/api/shop/admin/export-csv", qparams={}, headers=h_own,
                body_bytes=json.dumps({"days": 30}).encode(),
                bot=bot, db=db, settings=settings, verifier=ver,
            )
            assert st == 200 and ex["rows"] >= 1

            v1 = await db.apply_vendor(30, "SLA Shop", "Srv", "Desc", "0755111333", commission_pct=10)
            await db.set_vendor_status(v1["id"], "ACTIVE", admin_id=1)
            vp = await db.add_vendor_product(v1["id"], "Manual Srv", "Manual Srv", "d", "d", "10.00", "SLA Shop", "MANUAL")
            await db.approve_vendor_product(vp, approve=True)
            vo = await db.create_order(20, 20, vp, "BINANCE_PAY", 15)
            await db.fulfill_order_atomic(vo["id"], "PAY:SLA1", "SLA1", "BINANCE_PAY", "10.00")
            await db.credit_vendor_sale(vo["id"])

            old_ts = int(_t.time()) - 13 * 3600
            db._conn.execute("UPDATE orders SET paid_at = ?, created_at = ? WHERE id = ?", (old_ts, old_ts, vo["id"]))
            db._conn.commit()
            sla_res = await run_vendor_sla_check(bot, db, settings, force=True)
            assert sla_res["reminded"] == 1 and sla_res["escalated"] == 1
        finally:
            reset_rate_limiter()
            db.close()

    asyncio.run(go())

def test_web_email_auth_guest_mode_and_onscreen_delivery(tmp_path):
    import json
    from app.verifier import PaymentVerifier
    from app.webapp_api import handle_webapp_api
    from app.webapp_features import reset_rate_limiter
    from tests.helpers import FakeBinance

    async def go():
        reset_rate_limiter()
        db = Database(str(tmp_path / "web_auth_test.db"), RedeemCrypto("a" * 48))
        try:
            await db.upsert_user(1, "owner", "Owner")
            pid = await db.add_product("Web eSIM 5GB", "Web eSIM 5GB", "d", "d", "4.00")
            await db.add_qr_texts_bulk(pid, ["LPA:1$SMDP$WEB123", "LPA:1$SMDP$WEB456"], added_by=1)
            settings = make_settings(admin_ids=(1,), bot_token="123456:WEBTOKEN", selcom_lipa_number="70001264", usdt_to_tzs_rate=2700)
            bot = FakeBot()
            ver = PaymentVerifier(db=db, binance=FakeBinance(), settings=settings)

            st, _, g_cat = await handle_webapp_api(
                method="GET", path="/api/shop/catalog", qparams={}, headers={},
                body_bytes=None, bot=bot, db=db, settings=settings, verifier=ver,
            )
            assert st == 200 and g_cat["is_guest"] is True and len(g_cat["products"]) >= 1

            st, _, _ = await handle_webapp_api(
                method="POST", path="/api/shop/auth/register", qparams={}, headers={},
                body_bytes=json.dumps({"email": "juma@example.com", "password": "weak"}).encode(),
                bot=bot, db=db, settings=settings, verifier=ver,
            )
            assert st == 400

            st, _, reg = await handle_webapp_api(
                method="POST", path="/api/shop/auth/register", qparams={}, headers={},
                body_bytes=json.dumps({"email": "juma@example.com", "password": "DukaFlow2026", "full_name": "Juma Web"}).encode(),
                bot=bot, db=db, settings=settings, verifier=ver,
            )
            assert st == 200 and reg["user"]["id"] <= -1000001 and len(reg["token"]) >= 20
            web_uid = reg["user"]["id"]
            h_web = {"authorization": f"Bearer {reg['token']}"}

            st, _, _ = await handle_webapp_api(
                method="GET", path="/api/shop/admin/overview", qparams={}, headers=h_web,
                body_bytes=None, bot=bot, db=db, settings=settings, verifier=ver,
            )
            assert st == 403

            st, _, w_cat = await handle_webapp_api(
                method="GET", path="/api/shop/catalog", qparams={}, headers=h_web,
                body_bytes=None, bot=bot, db=db, settings=settings, verifier=ver,
            )
            assert st == 200 and w_cat["is_guest"] is False and w_cat["auth_kind"] == "web"

            o1 = await db.create_order(web_uid, web_uid, pid, "SELCOM_LIPA", 60, default_tzs_rate=2700)
            ful = await db.fulfill_order_atomic(o1["id"], "SEL:WEB1", "WEB1", "SELCOM_LIPA", "4.00")
            assert ful is not None
            await ver.deliver_and_mark(bot, ful["order"], ful.get("qr_items") or [])

            st, _, items_res = await handle_webapp_api(
                method="GET", path="/api/shop/order-items", qparams={"id": [str(o1["id"])]}, headers=h_web,
                body_bytes=None, bot=bot, db=db, settings=settings, verifier=ver,
            )
            assert st == 200 and any("LPA:1$SMDP$WEB" in it["content"] for it in items_res["items"])

            for _ in range(5):
                st_f, _, _ = await handle_webapp_api(
                    method="POST", path="/api/shop/auth/login", qparams={}, headers={},
                    body_bytes=json.dumps({"email": "juma@example.com", "password": "WrongPassword99"}).encode(),
                    bot=bot, db=db, settings=settings, verifier=ver,
                )
            assert st_f == 429

            st, _, _ = await handle_webapp_api(
                method="POST", path="/api/shop/auth/logout", qparams={}, headers=h_web,
                body_bytes=json.dumps({"all_devices": True}).encode(),
                bot=bot, db=db, settings=settings, verifier=ver,
            )
            assert st == 200
            st, _, _ = await handle_webapp_api(
                method="GET", path="/api/shop/orders", qparams={}, headers=h_web,
                body_bytes=None, bot=bot, db=db, settings=settings, verifier=ver,
            )
            assert st == 401
        finally:
            reset_rate_limiter()
            db.close()

    asyncio.run(go())

def test_bot_setup_cloudflare_turnstile_keys(tmp_path):
    from app.handlers.setup import _render_store, handle_setup_input

    async def go():
        sec_k = "t" * 48
        db = Database(str(tmp_path / "cf_setup_test.db"), RedeemCrypto(sec_k))
        try:
            settings = make_settings(admin_ids=(1,), redeem_secret=sec_k)
            txt0, kb0 = _render_store(settings)
            cbs0 = [b.callback_data for r in kb0.inline_keyboard for b in r]
            assert "cfg:ed:turnstile_site_key" in cbs0
            assert "cfg:ed:turnstile_secret_key" in cbs0
            assert "Off" in txt0

            bot = FakeBot()
            ctx = SimpleNamespace(
                user_data={},
                bot=bot,
                application=SimpleNamespace(bot_data={"db": db, "settings": settings, "binance": None, "xui": None, "dalipay": None}),
            )
            owner = SimpleNamespace(id=1, username="own", full_name="Owner")

            msg1 = SimpleNamespace(chat_id=1, text="0x4AAAAAAATestSiteKey123", chat=SimpleNamespace(type="private"), delete=lambda: asyncio.sleep(0))
            await handle_setup_input(
                SimpleNamespace(effective_user=owner, effective_message=msg1),
                ctx,
                {"action": "cfg_edit", "field": "turnstile_site_key", "back_sec": "store"},
            )
            assert settings.turnstile_site_key == "0x4AAAAAAATestSiteKey123"
            txt1, _ = _render_store(settings)
            assert "Incomplete" in txt1

            msg2 = SimpleNamespace(chat_id=1, text="0x4AAAAAAATestSecretKey999", chat=SimpleNamespace(type="private"), delete=lambda: asyncio.sleep(0))
            await handle_setup_input(
                SimpleNamespace(effective_user=owner, effective_message=msg2),
                ctx,
                {"action": "cfg_edit", "field": "turnstile_secret_key", "back_sec": "store"},
            )
            assert settings.turnstile_secret_key == "0x4AAAAAAATestSecretKey999"
            txt2, _ = _render_store(settings)
            assert "Active" in txt2

            msg_clr = SimpleNamespace(chat_id=1, text="CLEAR", chat=SimpleNamespace(type="private"), delete=lambda: asyncio.sleep(0))
            await handle_setup_input(
                SimpleNamespace(effective_user=owner, effective_message=msg_clr),
                ctx,
                {"action": "cfg_edit", "field": "turnstile_secret_key", "back_sec": "store"},
            )
            assert settings.turnstile_secret_key == ""
        finally:
            db.close()

    asyncio.run(go())

def test_web_security_hardening_all_fixes(tmp_path):
    import json
    import time as _t
    from app.verifier import PaymentVerifier
    from app.web_auth import get_client_ip, reset_web_auth_limiters
    from app.webapp_api import handle_webapp_api
    from app.webapp_features import reset_rate_limiter
    from tests.helpers import FakeBinance

    async def go():
        reset_rate_limiter()
        reset_web_auth_limiters()
        db = Database(str(tmp_path / "web_harden_test.db"), RedeemCrypto("h" * 48))
        try:
            ip_v = get_client_ip({"cf-connecting-ip": "9.9.9.9", "x-forwarded-for": "1.1.1.1, 203.0.113.42"})
            assert ip_v == "203.0.113.42"

            await db.upsert_user(1, "owner", "Owner")
            await db.upsert_user(55, "tguser", "TG User")
            pid = await db.add_product("Hardened eSIM", "Hardened eSIM", "d", "d", "3.00")
            await db.add_qr_texts_bulk(pid, ["LPA:1$SMDP$HARDEN1"], added_by=1)
            settings = make_settings(admin_ids=(1,), bot_token="123456:HARDENTOK", selcom_lipa_number="70001264", usdt_to_tzs_rate=2700)
            bot = FakeBot()
            ver = PaymentVerifier(db=db, binance=FakeBinance(), settings=settings)

            st, _, reg = await handle_webapp_api(
                method="POST", path="/api/shop/auth/register", qparams={}, headers={},
                body_bytes=json.dumps({"email": "safe@example.com", "password": "OldPassword1", "full_name": "Safe"}).encode(),
                bot=bot, db=db, settings=settings, verifier=ver,
            )
            assert st == 200 and reg["recovery_code"].startswith("DF-")
            web_uid = reg["user"]["id"]
            old_tok = reg["token"]
            rec_code = reg["recovery_code"]
            assert web_uid <= -1000001

            recips = await db.get_broadcast_recipients("all")
            assert all(int(r) > 0 for r in recips), f"Negative web UID leaked into broadcast: {recips}"
            assert 55 in recips and web_uid not in recips

            for _ in range(5):
                st_l, _, _ = await handle_webapp_api(
                    method="POST", path="/api/shop/auth/login", qparams={}, headers={},
                    body_bytes=json.dumps({"email": "safe@example.com", "password": "WrongPass1"}).encode(),
                    bot=bot, db=db, settings=settings, verifier=ver,
                )
            assert st_l == 429

            db._conn.execute("UPDATE web_accounts SET locked_until = ? WHERE email = ?", (int(_t.time()) - 60, "safe@example.com"))
            db._conn.commit()

            st_after, _, _ = await handle_webapp_api(
                method="POST", path="/api/shop/auth/login", qparams={}, headers={},
                body_bytes=json.dumps({"email": "safe@example.com", "password": "WrongPass2"}).encode(),
                bot=bot, db=db, settings=settings, verifier=ver,
            )
            assert st_after == 401
            row_f = db._conn.execute("SELECT failed_attempts, locked_until FROM web_accounts WHERE email = ?", ("safe@example.com",)).fetchone()
            assert int(row_f["failed_attempts"]) == 1 and int(row_f["locked_until"]) == 0

            st_rp, _, rp = await handle_webapp_api(
                method="POST", path="/api/shop/auth/reset-password", qparams={}, headers={},
                body_bytes=json.dumps({"email": "safe@example.com", "recovery_code": rec_code, "new_password": "NewPassword9"}).encode(),
                bot=bot, db=db, settings=settings, verifier=ver,
            )
            assert st_rp == 200 and rp["recovery_code"] != rec_code
            new_tok = rp["token"]

            st_old, _, _ = await handle_webapp_api(
                method="GET", path="/api/shop/orders", qparams={}, headers={"authorization": f"Bearer {old_tok}"},
                body_bytes=None, bot=bot, db=db, settings=settings, verifier=ver,
            )
            assert st_old == 401

            o1 = await db.create_order(web_uid, web_uid, pid, "SELCOM_LIPA", 60, default_tzs_rate=2700)
            ful = await db.fulfill_order_atomic(o1["id"], "SEL:H1", "H1", "SELCOM_LIPA", "3.00")
            assert ful is not None
            delivered = await ver.deliver_and_mark(bot, ful["order"], ful.get("qr_items") or [])
            assert delivered is True
            assert not any(int(m.get("chat_id", 0)) < 0 for m in getattr(bot, "sent_messages", []))

            st_oi, _, oi = await handle_webapp_api(
                method="GET", path="/api/shop/order-items", qparams={"id": [str(o1["id"])]},
                headers={"authorization": f"Bearer {new_tok}"},
                body_bytes=None, bot=bot, db=db, settings=settings, verifier=ver,
            )
            assert st_oi == 200 and len(oi["items"]) >= 1
        finally:
            reset_rate_limiter()
            reset_web_auth_limiters()
            db.close()

    asyncio.run(go())

def test_account_center_profile_change_password_and_sessions(tmp_path):
    import json
    from app.verifier import PaymentVerifier
    from app.web_auth import reset_web_auth_limiters
    from app.webapp_api import handle_webapp_api
    from app.webapp_features import reset_rate_limiter
    from tests.helpers import FakeBinance

    async def go():
        reset_rate_limiter()
        reset_web_auth_limiters()
        db = Database(str(tmp_path / "account_center.db"), RedeemCrypto("p" * 48))
        try:
            settings = make_settings(admin_ids=(1,), bot_token="123456:ACCTOK", selcom_lipa_number="70001264", usdt_to_tzs_rate=2700)
            bot = FakeBot()
            ver = PaymentVerifier(db=db, binance=FakeBinance(), settings=settings)

            st, _, reg = await handle_webapp_api(
                method="POST", path="/api/shop/auth/register", qparams={}, headers={"user-agent": "Chrome/120 Android"},
                body_bytes=json.dumps({"email": "amina@example.com", "password": "AminaPass1", "full_name": "Amina"}).encode(),
                bot=bot, db=db, settings=settings, verifier=ver,
            )
            assert st == 200
            tok1 = reg["token"]
            h1 = {"authorization": f"Bearer {tok1}"}

            st, _, log2 = await handle_webapp_api(
                method="POST", path="/api/shop/auth/login", qparams={}, headers={"user-agent": "Safari/17 iPhone"},
                body_bytes=json.dumps({"email": "amina@example.com", "password": "AminaPass1"}).encode(),
                bot=bot, db=db, settings=settings, verifier=ver,
            )
            assert st == 200
            tok2 = log2["token"]
            h2 = {"authorization": f"Bearer {tok2}"}

            st, _, me = await handle_webapp_api(
                method="GET", path="/api/shop/account/me", qparams={}, headers=h1,
                body_bytes=None, bot=bot, db=db, settings=settings, verifier=ver,
            )
            assert st == 200
            prof = me["profile"]
            assert prof["email"] == "amina@example.com"
            assert prof["full_name"] == "Amina"
            assert prof["auth_kind"] == "web"
            assert len(prof["sessions"]) == 2
            assert any(s["is_current"] for s in prof["sessions"])

            st, _, upd = await handle_webapp_api(
                method="POST", path="/api/shop/account/profile", qparams={}, headers=h1,
                body_bytes=json.dumps({"full_name": "Amina Juma"}).encode(),
                bot=bot, db=db, settings=settings, verifier=ver,
            )
            assert st == 200 and upd["full_name"] == "Amina Juma"

            st, _, _ = await handle_webapp_api(
                method="POST", path="/api/shop/account/change-password", qparams={}, headers=h1,
                body_bytes=json.dumps({"current_password": "WrongOld1", "new_password": "NewStrong9"}).encode(),
                bot=bot, db=db, settings=settings, verifier=ver,
            )
            assert st == 401

            st, _, cp = await handle_webapp_api(
                method="POST", path="/api/shop/account/change-password", qparams={}, headers=h1,
                body_bytes=json.dumps({"current_password": "AminaPass1", "new_password": "NewStrong9", "revoke_others": True}).encode(),
                bot=bot, db=db, settings=settings, verifier=ver,
            )
            assert st == 200 and cp["changed"] is True and cp["revoked_other_sessions"] == 1

            st2, _, _ = await handle_webapp_api(
                method="GET", path="/api/shop/account/me", qparams={}, headers=h2,
                body_bytes=None, bot=bot, db=db, settings=settings, verifier=ver,
            )
            assert st2 == 401
            st1, _, me2 = await handle_webapp_api(
                method="GET", path="/api/shop/account/me", qparams={}, headers=h1,
                body_bytes=None, bot=bot, db=db, settings=settings, verifier=ver,
            )
            assert st1 == 200 and me2["profile"]["full_name"] == "Amina Juma" and len(me2["profile"]["sessions"]) == 1

            st, _, rr = await handle_webapp_api(
                method="POST", path="/api/shop/account/rotate-recovery", qparams={}, headers=h1,
                body_bytes=json.dumps({"current_password": "NewStrong9"}).encode(),
                bot=bot, db=db, settings=settings, verifier=ver,
            )
            assert st == 200 and rr["recovery_code"].startswith("DF-")
        finally:
            reset_rate_limiter()
            reset_web_auth_limiters()
            db.close()

    asyncio.run(go())

def test_webapp_topup_supports_all_payment_methods(tmp_path):
    import json
    from app.verifier import PaymentVerifier
    from app.web_auth import reset_web_auth_limiters
    from app.webapp_api import handle_webapp_api
    from app.webapp_features import reset_rate_limiter
    from tests.helpers import FakeBinance

    async def go():
        reset_rate_limiter()
        reset_web_auth_limiters()
        db = Database(str(tmp_path / "topup_all_pm.db"), RedeemCrypto("u" * 48))
        try:
            settings = make_settings(
                admin_ids=(1,),
                bot_token="123456:TOPUPALL",
                binance_api_key="k" * 24,
                binance_api_secret="s" * 24,
                binance_pay_id="112233445",
                binance_pay_nickname="DukaPay",
                usdt_bep20_address="0x" + ("ab" * 20),
                selcom_lipa_number="70001264",
                usdt_to_tzs_rate=2700,
            )
            bot = FakeBot()
            ver = PaymentVerifier(db=db, binance=FakeBinance(), settings=settings)

            st, _, reg = await handle_webapp_api(
                method="POST", path="/api/shop/auth/register", qparams={}, headers={},
                body_bytes=json.dumps({"email": "topup@example.com", "password": "TopupPass1", "full_name": "Topup User"}).encode(),
                bot=bot, db=db, settings=settings, verifier=ver,
            )
            assert st == 200
            hdr = {"authorization": f"Bearer {reg['token']}"}

            st, _, acc = await handle_webapp_api(
                method="GET", path="/api/shop/account", qparams={}, headers=hdr,
                body_bytes=None, bot=bot, db=db, settings=settings, verifier=ver,
            )
            assert st == 200
            assert acc["binance_pay_enabled"] is True and acc["binance_pay_id"] == "112233445"
            assert acc["bep20_enabled"] is True and acc["usdt_bep20_address"].startswith("0x")
            assert acc["selcom_enabled"] is True

            st, _, bp = await handle_webapp_api(
                method="POST", path="/api/shop/topup", qparams={}, headers=hdr,
                body_bytes=json.dumps({"mode": "binance_pay", "amount_usdt": "10"}).encode(),
                bot=bot, db=db, settings=settings, verifier=ver,
            )
            assert st == 200 and bp["mode"] == "binance_pay" and bp["binance_pay_id"] == "112233445" and bp["topup_id"] > 0

            st, _, sub_bp = await handle_webapp_api(
                method="POST", path="/api/shop/topup-submit-tx", qparams={}, headers=hdr,
                body_bytes=json.dumps({"topup_id": bp["topup_id"], "tx_id": "31245678901234"}).encode(),
                bot=bot, db=db, settings=settings, verifier=ver,
            )
            assert st == 200 and sub_bp["submitted"] is True

            st, _, bep = await handle_webapp_api(
                method="POST", path="/api/shop/topup", qparams={}, headers=hdr,
                body_bytes=json.dumps({"mode": "bep20", "amount_usdt": "15"}).encode(),
                bot=bot, db=db, settings=settings, verifier=ver,
            )
            assert st == 200 and bep["mode"] == "bep20" and bep["usdt_bep20_address"].startswith("0x")

            tx_hex = "0x" + ("12" * 32)
            st, _, sub_bep = await handle_webapp_api(
                method="POST", path="/api/shop/topup-submit-tx", qparams={}, headers=hdr,
                body_bytes=json.dumps({"topup_id": bep["topup_id"], "tx_id": tx_hex}).encode(),
                bot=bot, db=db, settings=settings, verifier=ver,
            )
            assert st == 200 and sub_bep["submitted"] is True
            tp_row = await db.get_topup(bep["topup_id"])
            assert tp_row and tp_row.get("submitted_tx_id")
        finally:
            reset_rate_limiter()
            reset_web_auth_limiters()
            db.close()

    asyncio.run(go())

def test_admin_wallet_adjust_by_email_and_web_order_alert(tmp_path):
    import hashlib
    import hmac
    import json
    import time as _t
    from urllib.parse import urlencode
    from app.verifier import PaymentVerifier
    from app.web_auth import reset_web_auth_limiters
    from app.webapp_api import handle_webapp_api
    from app.webapp_features import reset_rate_limiter
    from tests.helpers import FakeBinance

    def make_init_data(user_id: int, token: str) -> str:
        pairs = {
            "auth_date": str(int(_t.time())),
            "user": json.dumps({"id": user_id, "username": "owner", "first_name": "Owner"}),
        }
        dcs = "\n".join(f"{k}={pairs[k]}" for k in sorted(pairs))
        sk = hmac.new(b"WebAppData", token.encode("utf-8"), hashlib.sha256).digest()
        pairs["hash"] = hmac.new(sk, dcs.encode("utf-8"), hashlib.sha256).hexdigest()
        return urlencode(pairs)

    async def go():
        reset_rate_limiter()
        reset_web_auth_limiters()
        db = Database(str(tmp_path / "wta_test.db"), RedeemCrypto("w" * 48))
        try:
            await db.upsert_user(1, "owner", "Owner")
            pid = await db.add_product("Voda eSIM", "Voda eSIM", "d", "d", "2.00")
            await db.add_qr_texts_bulk(pid, ["LPA:1$SMDP$ALERT1"], added_by=1)
            settings = make_settings(admin_ids=(1,), bot_token="123456:WTATOKEN", selcom_lipa_number="70001264", usdt_to_tzs_rate=2700)
            bot = FakeBot()
            recorded_msgs: list[dict] = []
            _orig_send = bot.send_message

            async def _cap_send(*args, **kwargs):
                cid = kwargs.get("chat_id", args[0] if args else 0)
                txt = kwargs.get("text", args[1] if len(args) > 1 else "")
                recorded_msgs.append({"chat_id": int(cid), "text": str(txt)})
                return await _orig_send(*args, **kwargs)

            bot.send_message = _cap_send
            ver = PaymentVerifier(db=db, binance=FakeBinance(), settings=settings)

            st, _, reg = await handle_webapp_api(
                method="POST", path="/api/shop/auth/register", qparams={}, headers={},
                body_bytes=json.dumps({"email": "haruna@gmail.com", "password": "HarunaPass1", "full_name": "Haruna"}).encode(),
                bot=bot, db=db, settings=settings, verifier=ver,
            )
            assert st == 200
            web_uid = reg["user"]["id"]
            assert web_uid <= -1000001

            h_own = {"x-telegram-init-data": make_init_data(1, settings.bot_token)}
            st1, _, w1 = await handle_webapp_api(
                method="POST", path="/api/shop/admin/wallet-adjust", qparams={}, headers=h_own,
                body_bytes=json.dumps({"user_id": "haruna@gmail.com", "delta_usdt": "3.00", "note": "Topup"}).encode(),
                bot=bot, db=db, settings=settings, verifier=ver,
            )
            assert st1 == 200 and w1["user_id"] == web_uid and w1["new_balance_usdt"] == "3.00"

            st2, _, w2 = await handle_webapp_api(
                method="POST", path="/api/shop/admin/wallet-adjust", qparams={}, headers=h_own,
                body_bytes=json.dumps({"user_id": str(web_uid), "delta_usdt": "1.00", "note": "Bonus"}).encode(),
                bot=bot, db=db, settings=settings, verifier=ver,
            )
            assert st2 == 200 and w2["new_balance_usdt"] == "4.00"
            assert not any(m["chat_id"] < 0 for m in recorded_msgs)

            recorded_msgs.clear()
            o1 = await db.create_order(web_uid, web_uid, pid, "WALLET", 30, default_tzs_rate=2700)
            ful = await db.fulfill_order_atomic(o1["id"], "WAL:WTA1", "WTA1", "WALLET", "2.00")
            assert ful is not None
            ok_d = await ver.deliver_and_mark(bot, ful["order"], ful.get("qr_items") or [])
            assert ok_d is True
            admin_msgs = [m for m in recorded_msgs if m["chat_id"] == 1]
            assert len(admin_msgs) == 1 and "WEB BROWSER" in admin_msgs[0]["text"]
        finally:
            reset_rate_limiter()
            reset_web_auth_limiters()
            db.close()

    asyncio.run(go())

def test_live_support_notifications_and_media_upload_download(tmp_path):
    import base64
    import json
    from app.verifier import PaymentVerifier
    from app.web_auth import reset_web_auth_limiters
    from app.webapp_api import handle_webapp_api
    from app.webapp_features import reset_rate_limiter
    from tests.helpers import FakeBinance

    async def go():
        reset_rate_limiter()
        reset_web_auth_limiters()
        db = Database(str(tmp_path / "live_sup.db"), RedeemCrypto("m" * 48))
        try:
            await db.upsert_user(1, "owner", "Owner")
            settings = make_settings(admin_ids=(1,), bot_token="123456:LIVSUP", selcom_lipa_number="70001264", usdt_to_tzs_rate=2700)
            bot = FakeBot()
            ver = PaymentVerifier(db=db, binance=FakeBinance(), settings=settings)

            st, _, reg = await handle_webapp_api(
                method="POST", path="/api/shop/auth/register", qparams={}, headers={},
                body_bytes=json.dumps({"email": "chat@example.com", "password": "ChatPass1", "full_name": "Neema"}).encode(),
                bot=bot, db=db, settings=settings, verifier=ver,
            )
            assert st == 200
            web_uid = reg["user"]["id"]
            hdr = {"authorization": f"Bearer {reg['token']}"}

            png_bytes = b"\x89PNG\r\n\x1a\n" + (b"\x00" * 24)
            st_m, _, res_m = await handle_webapp_api(
                method="POST", path="/api/shop/support-media", qparams={}, headers=hdr,
                body_bytes=json.dumps({
                    "text": "Hii ni screenshot ya malipo",
                    "file_name": "receipt.png",
                    "mime_type": "image/png",
                    "file_b64": base64.b64encode(png_bytes).decode("ascii"),
                }).encode(),
                bot=bot, db=db, settings=settings, verifier=ver,
            )
            assert st_m == 200 and res_m["media_kind"] == "PHOTO" and res_m["msg_id"] > 0

            st_f, _, res_f = await handle_webapp_api(
                method="GET", path="/api/shop/support-file", qparams={"id": [str(res_m["msg_id"])]}, headers=hdr,
                body_bytes=None, bot=bot, db=db, settings=settings, verifier=ver,
            )
            assert st_f == 200 and base64.b64decode(res_f["file_b64"]) == png_bytes

            await db.add_support_message(web_uid, "ADMIN", text="Asante Neema, tumepokea!", msg_type="TEXT", admin_id=1)
            st_p, _, poll = await handle_webapp_api(
                method="GET", path="/api/shop/support", qparams={"poll": ["1"], "since_id": ["0"]}, headers=hdr,
                body_bytes=None, bot=bot, db=db, settings=settings, verifier=ver,
            )
            assert st_p == 200
            assert poll["unread_admin_count"] == 1
            assert poll["latest_admin_id"] > 0
            assert "Neema" in poll["latest_admin_preview"]
            assert any(m["sender"] == "USER" and m["has_media"] is True for m in poll["messages"])
            assert any(m["sender"] == "ADMIN" for m in poll["messages"])

            st_p2, _, poll2 = await handle_webapp_api(
                method="GET", path="/api/shop/support", qparams={"poll": ["1"], "since_id": [str(poll["latest_admin_id"])]}, headers=hdr,
                body_bytes=None, bot=bot, db=db, settings=settings, verifier=ver,
            )
            assert st_p2 == 200 and poll2["unread_admin_count"] == 0
        finally:
            reset_rate_limiter()
            reset_web_auth_limiters()
            db.close()

    asyncio.run(go())
