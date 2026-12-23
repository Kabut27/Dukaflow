"""Tests for XUI_FILE (.npvt with Global eSIM UUID), Per-Product Multi-Network Hosts (Vodacom/Safaricom), Live Rebuild & 1-Click Renewal."""
from __future__ import annotations

import asyncio
import base64
import json
from decimal import Decimal
from types import SimpleNamespace

from app.database import Database
from app.handlers.customer import customer_callback
from app.product_types import extract_uuid_from_filename, generate_global_esim_uuid
from app.redeem import RedeemCrypto
from app.verifier import PaymentVerifier
from app.xui_client import build_proxy_uri
from tests.helpers import FakeBinance, FakeBot, make_settings


class _FakeXuiMulti:
    def __init__(self) -> None:
        self.configured = True
        self.added: list[dict] = []
        self.renewed: list[dict] = []

    def add_client(self, **kw) -> dict:
        self.added.append(kw)
        cid = kw.get("client_uuid") or generate_global_esim_uuid()
        em = kw.get("exact_email") or kw.get("email_tag") or "Global_eSIM"
        uri = build_proxy_uri(
            protocol=kw.get("protocol", "vmess"),
            client_id=cid,
            email=em,
            host=kw.get("host", "g.rayoo.uk"),
            port=kw.get("port", 443),
            network="ws",
            security="none",
            sni=kw.get("sni", ""),
            ws_host=kw.get("sni", ""),
            path="/ws",
            remark=kw.get("remark") or em,
        )
        return {
            "email": em,
            "client_id": cid,
            "protocol": kw.get("protocol", "vmess"),
            "uri": uri,
            "expiry_ms": 0,
            "total_bytes": int(kw.get("total_gb", 0) * (1024 ** 3)),
        }

    def rebuild_client_uri(self, **kw) -> str:
        return build_proxy_uri(
            protocol=kw.get("protocol", "vmess"),
            client_id=kw["client_id"],
            email=kw["email"],
            host=kw["host"],
            port=kw.get("port", 443),
            network="ws",
            security="none",
            sni=kw.get("sni", ""),
            ws_host=kw.get("sni", ""),
            path="/ws",
            remark=kw.get("remark") or kw["email"],
        )

    def renew_client(self, **kw) -> dict:
        self.renewed.append(kw)
        return {
            "email": kw["email"],
            "client_id": kw["client_uuid"],
            "expiry_ms": 9999999999000,
            "total_bytes": int(kw.get("total_gb", 0) * (1024 ** 3)),
        }


class _DocBot(FakeBot):
    def __init__(self) -> None:
        super().__init__()
        self.docs: list[dict] = []

    async def send_document(self, **kw):
        self.docs.append(kw)
        return SimpleNamespace(message_id=300 + len(self.docs))


def test_multi_network_hosts_live_rebuild_xuifile_and_zero_stock_renewal(tmp_path):
    async def go():
        u1 = generate_global_esim_uuid()
        assert u1.startswith("910ba1e5-") and len(u1) == 36
        assert extract_uuid_from_filename(f"Global_eSIM_{u1}.npvt") == u1
        assert extract_uuid_from_filename("plain.npvt") is None

        db = Database(str(tmp_path / "xuimulti.db"), RedeemCrypto("z" * 48))
        await db.upsert_user(10, "u10", "Buyer")
        await db.set_user_lang(10, "sw")
        settings = make_settings(admin_ids=(1,), selcom_lipa_number="70001264", xui_inbound_id=101, xui_host="g.rayoo.uk", xui_port=443, xui_protocol="vmess")
        fxui = _FakeXuiMulti()
        bot = _DocBot()
        ver = PaymentVerifier(db, FakeBinance(), settings, xui=fxui)
        await db.adjust_wallet(10, Decimal("50.00"), "ADMIN", "seed")

        # 1) Multi-Network products sharing SAME Inbound #101 with DIFFERENT Hosts/SNIs
        p_voda = await db.add_product("Vodacom Tanzania", "Vodacom Tanzania", "d", "d", "3.00", category="VPN", product_type="XUI")
        await db.update_xui_product_config(p_voda, inbound_id=101, gb_limit=50.0, protocol="vmess", host="voda-bug.co.tz", sni="g.rayoo.uk")
        p_safa = await db.add_product("Safaricom Kenya", "Safaricom Kenya", "d", "d", "3.00", category="VPN", product_type="XUI")
        await db.update_xui_product_config(p_safa, inbound_id=101, gb_limit=50.0, protocol="vmess", host="safa-bug.co.ke", sni="g.rayoo.uk")

        w_voda = await db.purchase_with_wallet_atomic(10, 10, p_voda)
        assert await ver.deliver_and_mark(bot, w_voda["order"], []) is True
        o_voda = await db.get_order(w_voda["order"]["id"])
        cfg_v1 = json.loads(base64.b64decode(o_voda["xui_config_uri"][8:]).decode("utf-8"))
        assert cfg_v1["add"] == "voda-bug.co.tz" and cfg_v1["sni"] == "g.rayoo.uk"

        w_safa = await db.purchase_with_wallet_atomic(10, 10, p_safa)
        assert await ver.deliver_and_mark(bot, w_safa["order"], []) is True
        o_safa = await db.get_order(w_safa["order"]["id"])
        cfg_s1 = json.loads(base64.b64decode(o_safa["xui_config_uri"][8:]).decode("utf-8"))
        assert cfg_s1["add"] == "safa-bug.co.ke" and cfg_s1["sni"] == "g.rayoo.uk"

        # 2) Admin updates Vodacom Host -> customer taps o:res: and receives UPDATED host on SAME UUID
        await db.update_xui_product_config(p_voda, inbound_id=101, gb_limit=50.0, protocol="vmess", host="voda-new2.co.tz", sni="g.rayoo.uk")
        ctx = SimpleNamespace(user_data={}, bot=bot, application=SimpleNamespace(bot_data={"db": db, "settings": settings, "verifier": ver, "xui": fxui}))
        u10 = SimpleNamespace(id=10, username="u10", full_name="Buyer")
        chat10 = SimpleNamespace(id=10, type="private")
        q_res = SimpleNamespace(data=f"o:res:{o_voda['id']}", message=SimpleNamespace(chat_id=10, message_id=2, chat=chat10), answer=lambda *a, **k: asyncio.sleep(0))
        await customer_callback(SimpleNamespace(callback_query=q_res, effective_user=u10, effective_chat=chat10), ctx)
        last_txt = bot.sent[-1]["text"]
        b64_part = last_txt.split("vmess://", 1)[1].split("</code>", 1)[0]
        cfg_v2 = json.loads(base64.b64decode(b64_part).decode("utf-8"))
        assert cfg_v2["add"] == "voda-new2.co.tz" and cfg_v2["id"] == cfg_v1["id"]

        # 3) Locked .npvt file product (XUI_FILE): duplicate UUID blocked, purchase activates exact UUID, 0-stock Renewal works
        p_npv = await db.add_product("Vodacom NPV Locked", "Vodacom NPV Locked", "d", "d", "5.00", category="VPN", product_type="XUI_FILE")
        await db.update_xui_product_config(p_npv, inbound_id=101, gb_limit=50.0, protocol="vmess")
        await db.update_product_validity_days(p_npv, 30)
        assert await db.add_qr_file(p_npv, "DOC_NPV_1", f"Global_eSIM_{u1}.npvt", "", added_by=1, unique_id="u1", xui_uuid=u1) is not None
        assert await db.add_qr_file(p_npv, "DOC_NPV_2", f"Global_eSIM_{u1}.npvt", "", added_by=1, unique_id="u2", xui_uuid=u1) is None

        w_npv = await db.purchase_with_wallet_atomic(10, 10, p_npv)
        parent_ord = w_npv["order"]
        assert await ver.deliver_and_mark(bot, parent_ord, w_npv["qr_items"]) is True
        assert fxui.added[-1]["client_uuid"] == u1
        assert fxui.added[-1]["exact_email"] == f"Global_eSIM_{parent_ord['order_code']}"
        assert len(bot.docs) == 1 and (await db.get_product(p_npv))["stock_count"] == 0

        # 2-Step Wallet Renewal with 0 .npvt stock (PAY-018: confirm screen + double-tap block)
        q_rnw = SimpleNamespace(
            data=f"o:rnwpay:{parent_ord['id']}:WALLET",
            message=SimpleNamespace(chat_id=10, message_id=9, chat=chat10),
            answer=lambda *a, **k: asyncio.sleep(0),
            edit_message_text=lambda *a, **k: asyncio.sleep(0),
        )
        await customer_callback(SimpleNamespace(callback_query=q_rnw, effective_user=u10, effective_chat=chat10), ctx)
        assert len(fxui.renewed) == 0 and "rnw_wal_confirm" in ctx.user_data
        q_rnwc = SimpleNamespace(
            data=f"o:rnwpayc:{parent_ord['id']}:WALLET",
            message=SimpleNamespace(chat_id=10, message_id=9, chat=chat10),
            answer=lambda *a, **k: asyncio.sleep(0),
            edit_message_text=lambda *a, **k: asyncio.sleep(0),
        )
        await customer_callback(SimpleNamespace(callback_query=q_rnwc, effective_user=u10, effective_chat=chat10), ctx)
        assert len(fxui.renewed) == 1 and fxui.renewed[0]["client_uuid"] == u1
        # Second tap on confirm MUST be blocked (no double charge)
        await customer_callback(SimpleNamespace(callback_query=q_rnwc, effective_user=u10, effective_chat=chat10), ctx)
        assert len(fxui.renewed) == 1

        # Selcom SMS Renewal with 0 .npvt stock + clean Ledger Integrity
        o_sel = await db.create_order(10, 10, p_npv, "SELCOM_LIPA", 60, default_tzs_rate=2700, renew_target_order_id=parent_ord["id"])
        rid = await db.record_selcom_sms({"trans_id": "503-RNW200", "ref_id": "R1", "merchant": "70001264", "amount_tzs": o_sel["expected_amount_tzs"], "channel": "M-Pesa", "payer": "P"}, "raw")
        s_res = await db.approve_selcom_sms_order_atomic(o_sel["id"], rid, "503-RNW200", admin_id=0)
        assert s_res is not None and s_res["out_of_stock"] is False
        assert await ver.deliver_and_mark(bot, s_res["order"], []) is True
        assert len(fxui.renewed) == 2
        recon = await db.get_ledger_integrity()
        assert recon["ok"] is True and recon["paid_missing_stock"] == 0
        db.close()

    asyncio.run(go())
