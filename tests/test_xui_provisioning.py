"""Tests for 3x-ui Bearer API Token & Password auth, idempotent delivery retry, VMess TLS:443 & GB cooldown."""
from __future__ import annotations

import asyncio
import base64
import json
from decimal import Decimal
from types import SimpleNamespace

from app.database import Database
from app.handlers.customer import customer_callback
from app.handlers.setup import handle_setup_input
from app.product_types import fmt_gb_bytes
from app.redeem import RedeemCrypto
from app.verifier import PaymentVerifier
from app.xui_client import XuiClient, XuiError, build_proxy_uri
from tests.helpers import FakeBinance, FakeBot, make_settings


class _FakeXui:
    def __init__(self) -> None:
        self.configured = True
        self.calls: list[dict] = []
        self.fail_usage = False

    def add_client(self, **kw) -> dict:
        self.calls.append(kw)
        email = f"{kw['email_tag']}_abc123"
        cid = "11111111-2222-3333-4444-555555555555"
        uri = build_proxy_uri(
            protocol=kw.get("protocol", "vmess"),
            client_id=cid,
            email=email,
            host=kw.get("host", "g.rayoo.uk"),
            port=kw.get("port", 443),
            network="ws",
            security="none",
            path="/ws",
            remark=email,
        )
        return {"email": email, "client_id": cid, "protocol": "vmess", "uri": uri, "expiry_ms": 0, "total_bytes": int(kw.get("total_gb", 0) * (1024 ** 3))}

    def get_client_usage(self, email: str) -> dict:
        if self.fail_usage:
            raise XuiError("timeout")
        return {
            "email": email,
            "enable": True,
            "up_bytes": 512 * (1024 ** 2),
            "down_bytes": int(1.5 * (1024 ** 3)),
            "used_bytes": int(2.0 * (1024 ** 3)),
            "total_bytes": int(10.0 * (1024 ** 3)),
            "rem_bytes": int(8.0 * (1024 ** 3)),
            "expiry_ts": None,
        }


class _FlakyBot(FakeBot):
    def __init__(self) -> None:
        super().__init__()
        self.fail_once = True

    async def send_message(self, **kw):
        if self.fail_once and kw.get("chat_id") == 10:
            self.fail_once = False
            raise RuntimeError("transient telegram error")
        return await super().send_message(**kw)


def test_xui_bearer_token_idempotent_retry_payments_and_cooldown(tmp_path):
    async def go():
        sec_k = "x" * 48
        db = Database(str(tmp_path / "xui_tok.db"), RedeemCrypto(sec_k))
        await db.upsert_user(10, "u10", "Buyer")
        settings = make_settings(
            admin_ids=(1,), redeem_secret=sec_k, selcom_lipa_number="70001264",
            xui_url="https://g.rayoo.uk/panel", xui_host="g.rayoo.uk", xui_port=443,
            xui_inbound_id=101, xui_protocol="vmess",
        )
        bot = FakeBot()
        xui_real = XuiClient(base_url="https://g.rayoo.uk/panel")
        assert xui_real.configured is False

        # 1) Save API Token via Setup UI -> hot-reloads XuiClient in Bearer mode
        ctx_set = SimpleNamespace(
            user_data={"admin_state": {"action": "cfg_edit", "field": "xui_api_token"}},
            bot=bot,
            application=SimpleNamespace(bot_data={"db": db, "settings": settings, "binance": FakeBinance(), "xui": xui_real}),
        )
        msg_tok = SimpleNamespace(
            chat_id=1, text="Bearer my-secret-3xui-token-999",
            chat=SimpleNamespace(id=1, type="private"),
            delete=lambda: asyncio.sleep(0),
        )
        await handle_setup_input(
            SimpleNamespace(effective_user=SimpleNamespace(id=1, username="own", full_name="Owner"), effective_message=msg_tok),
            ctx_set,
            {"action": "cfg_edit", "field": "xui_api_token"},
        )
        assert xui_real.configured is True and xui_real.auth_mode == "token"
        assert xui_real.api_token == "my-secret-3xui-token-999"

        # 2) Short password (<16 chars) also works cleanly
        msg_pw = SimpleNamespace(
            chat_id=1, text="pass123",
            chat=SimpleNamespace(id=1, type="private"),
            delete=lambda: asyncio.sleep(0),
        )
        await handle_setup_input(
            SimpleNamespace(effective_user=SimpleNamespace(id=1, username="own", full_name="Owner"), effective_message=msg_pw),
            ctx_set,
            {"action": "cfg_edit", "field": "xui_pass"},
        )
        assert settings.xui_pass == "pass123" and xui_real.password == "pass123"

        # 3) VMess on port 443 behind reverse proxy auto-enables TLS
        vm_uri = build_proxy_uri(protocol="vmess", client_id="1111-2222", email="u10", host="g.rayoo.uk", port=443, network="ws", security="none", path="/vm")
        vm_cfg = json.loads(base64.b64decode(vm_uri[8:]).decode("utf-8"))
        assert vm_cfg["tls"] == "tls" and vm_cfg["sni"] == "g.rayoo.uk" and vm_cfg["host"] == "g.rayoo.uk"

        # 4) Idempotent retry: Telegram fails once -> config saved, delivered_at=None -> retry reuses config (1 add_client call only!)
        pid = await db.add_product("VPN 10GB", "VPN 10GB", "d", "d", "5.00", category="VPN", product_type="XUI")
        await db.update_xui_product_config(pid, inbound_id=101, gb_limit=10.0, protocol="vmess")
        await db.update_product_validity_days(pid, 30)

        fxui = _FakeXui()
        flaky_bot = _FlakyBot()
        ver = PaymentVerifier(db, FakeBinance(), settings, xui=fxui)

        await db.adjust_wallet(10, Decimal("20.00"), "ADMIN", "seed")
        wres = await db.purchase_with_wallet_atomic(10, 10, pid)
        oid_w = wres["order"]["id"]

        ok1 = await ver.deliver_and_mark(flaky_bot, wres["order"], [])
        assert ok1 is False
        o_mid = await db.get_order(oid_w)
        assert o_mid["xui_config_uri"] and o_mid["delivered_at"] is None
        assert len(fxui.calls) == 1

        sent_cnt = await ver.retry_undelivered(flaky_bot)
        assert sent_cnt == 1 and len(fxui.calls) == 1
        assert (await db.get_order(oid_w))["delivered_at"] is not None
        assert any("vmess://" in m.get("text", "") for m in flaky_bot.sent)

        # 5) Selcom SMS + Ledger integrity stays clean
        o_sel = await db.create_order(10, 10, pid, "SELCOM_LIPA", 60, default_tzs_rate=2700)
        rid = await db.record_selcom_sms({"trans_id": "503-XUISMS2", "ref_id": "R2", "merchant": "70001264", "amount_tzs": o_sel["expected_amount_tzs"], "channel": "M-Pesa", "payer": "P"}, "raw")
        s_res = await db.approve_selcom_sms_order_atomic(o_sel["id"], rid, "503-XUISMS2", admin_id=0)
        assert s_res is not None and s_res["out_of_stock"] is False and s_res["order"]["status"] == "PAID"
        recon = await db.get_ledger_integrity()
        assert recon["ok"] is True and recon["paid_missing_stock"] == 0

        # 6) o:xui: handles error gracefully & enforces 10s cooldown
        ctx_c = SimpleNamespace(user_data={}, bot=flaky_bot, application=SimpleNamespace(bot_data={"db": db, "settings": settings, "verifier": ver, "xui": fxui}))
        u10 = SimpleNamespace(id=10, username="u10", full_name="Buyer")
        chat10 = SimpleNamespace(id=10, type="private")
        fxui.fail_usage = True
        q1 = SimpleNamespace(data=f"o:xui:{oid_w}", message=SimpleNamespace(chat_id=10, message_id=1, chat=chat10), answer=lambda *a, **k: asyncio.sleep(0))
        await customer_callback(SimpleNamespace(callback_query=q1, effective_user=u10, effective_chat=chat10), ctx_c)
        assert any("hazikupatikana" in m.get("text", "") for m in flaky_bot.sent)

        answers2: list[tuple] = []
        q2 = SimpleNamespace(data=f"o:xui:{oid_w}", message=SimpleNamespace(chat_id=10, message_id=1, chat=chat10), answer=lambda t=None, show_alert=False: asyncio.sleep(0, result=answers2.append((t, show_alert))))
        await customer_callback(SimpleNamespace(callback_query=q2, effective_user=u10, effective_chat=chat10), ctx_c)
        assert answers2 and "sekunde 10" in (answers2[0][0] or "")
        assert fmt_gb_bytes(1024 ** 3) == "1.00 GB"
        db.close()

    asyncio.run(go())
