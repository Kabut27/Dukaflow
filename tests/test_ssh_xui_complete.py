"""Tests for limitIp=1 enforcement, .npvt/.npv4/.npvs extensions, SSH_FILE alerts & lookup."""
from __future__ import annotations

import asyncio
import json as _json
from decimal import Decimal
from types import SimpleNamespace

from app.database import Database
from app.handlers.admin import admin_callback
from app.product_types import extract_ssh_user_from_filename, generate_global_esim_uuid, is_valid_npv_filename
from app.redeem import RedeemCrypto
from app.verifier import PaymentVerifier
from app.xui_client import XuiClient, XuiError
from tests.helpers import FakeBinance, FakeBot, make_settings


class _FakeXuiInsp:
    def __init__(self) -> None:
        self.configured = True
        self.enabled = True
        self.reset_called = 0
        self.renew_called = 0

    def get_client_usage(self, email: str) -> dict:
        return {
            "email": email,
            "enable": self.enabled,
            "up_bytes": 1024 ** 3,
            "down_bytes": 2 * (1024 ** 3),
            "used_bytes": 3 * (1024 ** 3),
            "total_bytes": 50 * (1024 ** 3),
            "rem_bytes": 47 * (1024 ** 3),
            "expiry_ts": 4102444800,
        }

    def set_client_enabled(self, *, inbound_id: int, client_uuid: str, email: str, enable: bool) -> bool:
        self.enabled = bool(enable)
        return True

    def reset_client_traffic(self, *, inbound_id: int, email: str) -> bool:
        self.reset_called += 1
        return True

    def renew_client(self, **kw) -> dict:
        self.renew_called += 1
        return {"email": kw["email"], "client_id": kw["client_uuid"], "expiry_ms": 4102444800000, "total_bytes": 0}


class _SshBot(FakeBot):
    def __init__(self) -> None:
        super().__init__()
        self.docs: list[dict] = []

    async def send_document(self, **kw):
        self.docs.append(kw)
        return SimpleNamespace(message_id=400 + len(self.docs))

    async def edit_message_text(self, *a, **kw):
        txt = kw.get("text", a[0] if a else "")
        self.sent.append({"text": txt, **kw})
        return SimpleNamespace(message_id=kw.get("message_id", 55))


def test_limit_ip_one_npvs_extension_ssh_alert_and_lookup(tmp_path):
    async def go():
        xc = XuiClient("https://example.com", api_token="tok")
        captured: list[dict] = []

        def fake_req(method: str, path: str, *, payload=None, retry_auth: bool = True):
            if path.startswith("/panel/api/clients/"):
                raise XuiError("legacy v2 mock", status_code=404)
            if method == "GET" and path.endswith("/list"):
                return {
                    "success": True,
                    "obj": [
                        {
                            "id": 10,
                            "protocol": "vmess",
                            "port": 443,
                            "streamSettings": '{"network":"ws","security":"none","wsSettings":{"path":"/ws"}}',
                            "settings": '{"clients":[]}',
                        }
                    ],
                }
            if path.endswith("/addClient"):
                captured.append(payload)
                return {"success": True}
            return {"success": True, "obj": None}

        xc._request = fake_req  # type: ignore[method-assign]
        u_id = generate_global_esim_uuid()
        xc.add_client(
            inbound_id=10,
            client_uuid=u_id,
            exact_email="Global_eSIM_ORD1",
            total_gb=10,
            validity_days=7,
            protocol="vmess",
            host="g.rayoo.uk",
        )
        assert _json.loads(captured[-1]["settings"])["clients"][0]["limitIp"] == 1

        assert is_valid_npv_filename("a.npvt") and is_valid_npv_filename("b.npv4") and is_valid_npv_filename("c.npvs")
        assert not is_valid_npv_filename("bad.zip")
        assert extract_ssh_user_from_filename("Global_eSIM_ssh_john01.npvs") == "john01"

        db = Database(str(tmp_path / "ssh_xui.db"), RedeemCrypto("d" * 48))
        await db.upsert_user(1, "admin", "Admin")
        await db.upsert_user(77, "mwita_tz", "Mwita")
        settings = make_settings(admin_ids=(1,))
        bot = _SshBot()
        fxui = _FakeXuiInsp()
        ver = PaymentVerifier(db, FakeBinance(), settings, xui=fxui)
        await db.adjust_wallet(77, Decimal("20.00"), "ADMIN", "seed")

        # SSH_FILE delivers file + alerts admin with buyer + ssh_user (no password)
        p_ssh = await db.add_product("SSH WS TZ", "SSH WS TZ", "d", "d", "4.00", category="SSH", product_type="SSH_FILE")
        assert await db.add_qr_file(p_ssh, "DOC_SSH_1", "Global_eSIM_ssh_mwita01.npvs", "", added_by=1, unique_id="ssh1") is not None
        w_ssh = await db.purchase_with_wallet_atomic(77, 77, p_ssh)
        assert await ver.deliver_and_mark(bot, w_ssh["order"], w_ssh["qr_items"]) is True
        assert any("mwita01" in m["text"] and "@mwita_tz" in m["text"] and "Password" not in m["text"] for m in bot.sent)

        # Lookup by ssh_username or order_code returns the order
        hits_u = await db.lookup_order_or_ssh("mwita01")
        hits_o = await db.lookup_order_or_ssh(w_ssh["order"]["order_code"])
        assert len(hits_u) == 1 and int(hits_u[0]["id"]) == int(w_ssh["order"]["id"])
        assert len(hits_o) == 1 and hits_o[0]["ssh_username"] == "mwita01"

        # Admin 3x-ui inspector shows state, time left, usage, and toggles/resets/renews
        p_xui = await db.add_product("XUI Plan", "XUI Plan", "d", "d", "4.00", category="VPN", product_type="XUI")
        await db.update_xui_product_config(p_xui, inbound_id=10, gb_limit=50.0, protocol="vmess", host="g.rayoo.uk")
        w_xui = await db.purchase_with_wallet_atomic(77, 77, p_xui)
        oid_x = int(w_xui["order"]["id"])
        await db.save_order_xui_meta(oid_x, "Global_eSIM_TEST", u_id, 10, "vmess://x")

        edits_a: list[str] = []
        answers_a: list[str] = []

        def _rec_edit(*a, **k):
            edits_a.append(k.get("text", a[0] if a else ""))
            return asyncio.sleep(0)

        def _rec_ans(*a, **k):
            answers_a.append(str(k.get("text", a[0] if a else "")))
            return asyncio.sleep(0)

        ctx_a = SimpleNamespace(
            user_data={},
            bot=bot,
            application=SimpleNamespace(bot_data={"db": db, "settings": settings, "verifier": ver, "xui": fxui}),
        )
        adm_u = SimpleNamespace(id=1, username="admin", full_name="Admin")
        chat_a = SimpleNamespace(id=1, type="private")

        for act in ("view", "tog", "rst", "rnw"):
            q_x = SimpleNamespace(
                data=f"a:xuic:{act}:{oid_x}",
                message=SimpleNamespace(chat_id=1, message_id=55, chat=chat_a, edit_text=_rec_edit),
                answer=_rec_ans,
                edit_message_text=_rec_edit,
            )
            await admin_callback(SimpleNamespace(callback_query=q_x, effective_user=adm_u, effective_chat=chat_a), ctx_a)

        assert not any("⚠️" in a for a in answers_a), f"Unexpected admin error answers: {answers_a}"
        assert edits_a and "3.00 GB" in edits_a[0] and "47.00 GB" in edits_a[0], f"edits={edits_a}, answers={answers_a}"
        assert fxui.enabled is False and fxui.reset_called == 1 and fxui.renew_called == 1
        db.close()

    asyncio.run(go())
