"""Tests for domain capability registry, money math, CatalogService, CheckoutService,
ProvisioningService, and WebhookSecurityService."""
from __future__ import annotations

import asyncio
from decimal import Decimal

from app.domain import (
    can_bulk_resell_product_type,
    can_gift_product_type,
    format_usdt,
    from_units_floor,
    get_product_spec,
    has_unlimited_virtual_stock,
    to_units,
)
from app.services import (
    CatalogService,
    CheckoutService,
    ProvisioningService,
    summarize_webhook_auth_decision,
)
from tests.helpers import make_db, make_settings


class _DummyVerifier:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def _notify_buyer_manual_pending(self, bot, order, lang):
        self.calls.append("manual")

    async def renew_and_deliver_xui(self, bot, order, lang):
        self.calls.append("xui_renew")
        return True

    async def provision_and_deliver_xui(self, bot, order, lang):
        self.calls.append("xui_auto")
        return True

    async def provision_and_deliver_xui_file(self, bot, order, items, lang):
        self.calls.append("xui_file")
        return True

    async def deliver_ssh_file(self, bot, order, items, lang):
        self.calls.append("ssh_file")
        return True

    async def deliver_and_mark(self, bot, order, items):
        self.calls.append("stock")
        return True

    async def _reward_referrer(self, bot, order):
        self.calls.append("ref")

    async def _reward_loyalty(self, bot, order):
        self.calls.append("loy")

    async def _credit_vendor(self, bot, order):
        self.calls.append("vnd")


def test_domain_capabilities_and_money():
    assert get_product_spec("XUI").uses_xui_api is True
    assert get_product_spec("XUI").allows_auto_renew is True
    assert get_product_spec("XUI").allows_server_switch is True
    assert get_product_spec("MANUAL").is_manual_service is True
    assert can_gift_product_type("MANUAL") is False
    assert can_gift_product_type("ESIM") is True
    assert can_bulk_resell_product_type("XUI") is False
    assert can_bulk_resell_product_type("CODE") is True
    assert has_unlimited_virtual_stock("XUI") is True
    assert has_unlimited_virtual_stock("XUI_FILE") is False

    assert to_units("3.50") == 35000
    assert from_units_floor(35000) == Decimal("3.50")
    assert format_usdt(Decimal("2.5")) == "2.50"


def test_webhook_auth_query_blocked_by_default(monkeypatch):
    monkeypatch.delenv("ALLOW_LEGACY_QUERY_SECRET", raising=False)
    blocked = summarize_webhook_auth_decision("top-secret-123", {}, {"secret": ["top-secret-123"]})
    assert blocked["authorized"] is False
    assert blocked["via_legacy_query"] is False

    ok_hdr = summarize_webhook_auth_decision("top-secret-123", {"X-Webhook-Secret": "top-secret-123"}, {})
    assert ok_hdr["authorized"] is True
    assert ok_hdr["via_legacy_query"] is False

    monkeypatch.setenv("ALLOW_LEGACY_QUERY_SECRET", "1")
    ok_qry = summarize_webhook_auth_decision("top-secret-123", {}, {"secret": ["top-secret-123"]})
    assert ok_qry["authorized"] is True
    assert ok_qry["via_legacy_query"] is True


def test_catalog_checkout_and_provisioning_services():
    async def _run():
        db = make_db()
        settings = make_settings()
        try:
            pid = await db.add_product(
                "Test VPN Plan",
                "Kifurushi cha VPN",
                "Fast plan",
                "Kifurushi cha kasi",
                Decimal("4.00"),
                category="Global",
                product_type="XUI",
            )
            await db.upsert_user(55501, "buyer1", "Buyer One")
            await db.adjust_wallet(55501, Decimal("10.00"), "TOPUP", "seed")

            cat = CatalogService(db, settings)
            chk = CheckoutService(db, settings, cat)
            ver = _DummyVerifier()
            prov = ProvisioningService(ver)

            prod = await cat.get_product(pid)
            assert prod is not None
            quote = await cat.quote_product(prod, qty=1, user_id=55501)
            assert quote.final_usdt == Decimal("4.00")
            assert quote.final_units == 40000

            prep = await chk.prepare_wallet_confirmation(user_id=55501, product_id=pid, qty=1)
            assert prep["ok"] is True
            assert prep["expected_units"] == 40000

            res = await chk.execute_wallet_purchase(
                user_id=55501,
                chat_id=55501,
                product_id=pid,
                lang="sw",
                expected_units=prep["expected_units"],
            )
            assert res["ok"] is True
            assert res["order"]["status"] == "PAID"
            assert res["new_balance_usdt"] == Decimal("6.00")

            ok = await prov.deliver_order(None, res["order"], [], "sw", "XUI")
            await prov.run_post_settlement_rewards(None, res["order"])
            assert ok is True
            assert ver.calls == ["xui_auto", "ref", "loy", "vnd"]
        finally:
            db.close()

    asyncio.run(_run())


def test_storefront_gateway_snapshot_quote_and_wallet():
    from app.services import StorefrontGatewayService

    async def _run():
        db = make_db()
        settings = make_settings()
        try:
            pid = await db.add_product(
                "Global Roaming eSIM",
                "eSIM ya Kimataifa",
                "7 days global",
                "Siku 7 kimataifa",
                Decimal("5.00"),
                category="Global",
                product_type="ESIM",
            )
            await db.add_qr_texts_bulk(pid, ["LPA:1$SMDP.EXAMPLE.COM$CODE123"], added_by=1)
            await db.upsert_user(77701, "wa_user", "WhatsApp & Web Buyer")
            await db.adjust_wallet(77701, Decimal("12.50"), "TOPUP", "init")

            gw = StorefrontGatewayService(db, settings)
            snap = await gw.get_catalog_snapshot()
            assert any(item["id"] == pid and item["stock_count"] == 1 for item in snap)

            q = await gw.quote_checkout(user_id=77701, product_id=pid, qty=1)
            assert q["ok"] is True
            assert q["final_usdt"] == "5.00"
            assert q["wallet_can_pay"] is True

            w = await gw.get_user_wallet_summary(77701)
            assert w["balance_usdt"] == "12.50"
            assert len(w["recent_transactions"]) == 1
        finally:
            db.close()

    asyncio.run(_run())


def test_channel_adapters_and_ops_service():
    from app.services import OpsService, WebApiChannelAdapter, WhatsAppChannelAdapter

    async def _run():
        db = make_db()
        settings = make_settings()
        try:
            pid = await db.add_product(
                "MultiChannel eSIM",
                "eSIM ya Kila Sehemu",
                "Works everywhere",
                "Inafanya kazi kila mahali",
                Decimal("7.50"),
                category="Global",
                product_type="ESIM",
            )
            await db.add_qr_texts_bulk(pid, ["LPA:1$SMDP.TEST$TOKEN01"], added_by=1)
            await db.upsert_user(88801, "omni_buyer", "Omni Buyer")
            await db.adjust_wallet(88801, Decimal("20.00"), "TOPUP", "init")

            web = WebApiChannelAdapter(db, settings)
            wa = WhatsAppChannelAdapter(db, settings)
            ops = OpsService(db, settings)

            web_p = await web.build_storefront_payload()
            assert web_p["channel"] == "web"
            assert any(p["id"] == pid for p in web_p["products"])

            wa_p = await wa.build_menu_payload(user_id=88801, lang="sw")
            assert wa_p["channel"] == "whatsapp"
            assert wa_p["lang"] == "sw"
            assert wa_p["wallet_balance_usdt"] == "20.00"

            posture = await ops.get_system_posture()
            assert posture["store_locked"] is False
            assert posture["db_present"] is True
        finally:
            db.close()

    asyncio.run(_run())


def test_prune_expired_stamps():
    from app.domain import prune_expired_stamps

    m: dict[str, float] = {"old": 10.0, "fresh": 95.0}
    prune_expired_stamps(m, now_monotonic=100.0, max_age_s=30.0, max_entries=10)
    assert "old" not in m
    assert "fresh" in m


def test_remaining_hardening_and_service_contracts():
    from app.services import CheckoutService, ProvisioningService

    async def _run():
        db = make_db()
        settings = make_settings()
        try:
            pid = await db.add_product(
                "Final Audit Plan",
                "Mpango wa Mwisho",
                "Plan desc",
                "Maelezo",
                Decimal("2.50"),
                category="Global",
                product_type="ESIM",
            )
            await db.add_qr_texts_bulk(pid, ["LPA:1$SMDP.FINAL$ABC1"], added_by=1)
            await db.upsert_user(91901, "final_u", "Final User")
            await db.adjust_wallet(91901, Decimal("5.00"), "TOPUP", "seed")

            chk = CheckoutService(db, settings)
            res = await chk.execute_wallet_purchase(
                user_id=91901,
                chat_id=91901,
                product_id=pid,
                lang="en",
            )
            assert res["ok"] is True
            assert res["order"]["status"] == "PAID"

            route = ProvisioningService.resolve_fulfillment_route(res["order"], "ESIM")
            assert route == "STANDARD_STOCK"
        finally:
            db.close()

    asyncio.run(_run())


def test_channel_tzs_only_mode_and_local_price_only_cta():
    from app.channel_board import (
        _format_product_cta_label,
        _norm_channel_entry,
        _render_post_builder_targets,
        build_channel_board,
    )

    # 1) Normalization & backwards compatibility
    c_both = _norm_channel_entry({"chat_id": "@chan1", "show_tzs": True})
    assert c_both["price_mode"] == "both" and c_both["show_tzs"] is True
    c_usdt = _norm_channel_entry({"chat_id": "@chan2", "show_tzs": False})
    assert c_usdt["price_mode"] == "usdt_only" and c_usdt["show_tzs"] is False
    c_tzs = _norm_channel_entry({"chat_id": "@chan3", "price_mode": "tzs_only"})
    assert c_tzs["price_mode"] == "tzs_only" and c_tzs["show_tzs"] is True

    async def _run():
        db = make_db()
        settings = make_settings()
        try:
            pid_tz = await db.add_product(
                "Tanzania Saily eSIM 27",
                "Tanzania Saily eSIM 27",
                "27GB TZ",
                "27GB TZ",
                Decimal("8.00"),
                category="Tanzania",
                product_type="ESIM",
            )
            await db.toggle_product_local_price_only(pid_tz)
            await db.set_setting(f"tzs_price:{pid_tz}", "20000")
            await db.add_qr_texts_bulk(pid_tz, ["LPA:1$TZ$ONLY1"], added_by=1)

            pid_std = await db.add_product(
                "Global 5GB",
                "Global 5GB",
                "Global",
                "Global",
                Decimal("5.00"),
                category="Global",
                product_type="ESIM",
            )
            await db.add_qr_texts_bulk(pid_std, ["LPA:1$GL$STD1"], added_by=1)

            # 2) Even in usdt_only channel, local_price_only product MUST show TZS (20,000 TZS) and never $8.00
            txt_u, kb_u = await build_channel_board(db, settings, "dukabot", lang="sw", price_mode="usdt_only")
            assert "20,000 TZS" in txt_u
            assert "$8.00" not in txt_u
            assert "$5.00" in txt_u
            btn_texts_u = [b.text for row in kb_u.inline_keyboard for b in row]
            assert any("20,000 TZS" in t and "$8.00" not in t for t in btn_texts_u)

            # 3) In tzs_only channel, ALL products show TZS only and zero $
            txt_t, kb_t = await build_channel_board(db, settings, "dukabot", lang="sw", price_mode="tzs_only")
            assert "20,000 TZS" in txt_t
            assert "$" not in txt_t
            btn_texts_t = [b.text for row in kb_t.inline_keyboard for b in row]
            assert all("$" not in t for t in btn_texts_t)

            # 4) Post Builder target list & CTA helper respect local_price_only & channel tzs_only
            _, pb_kb = await _render_post_builder_targets(db, [c_both], selected_ch="@chan1", settings=settings)
            pb_btns = [b.text for row in pb_kb.inline_keyboard for b in row]
            assert any("20,000 TZS" in t and "$8.00" not in t for t in pb_btns)

            pr_tz = await db.get_product(pid_tz)
            lbl = _format_product_cta_label(pr_tz, lang="sw", price_mode="usdt_only", tzs_v=20000)
            assert "20,000 TZS" in lbl and "$" not in lbl
        finally:
            db.close()

    asyncio.run(_run())
