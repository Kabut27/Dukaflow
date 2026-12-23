"""Tests for Clear Product Stock, Order/SSH Search, Cross-Product Replacement (confirm-first) & Refunds."""
from __future__ import annotations

import asyncio
from decimal import Decimal
from types import SimpleNamespace

from app.database import Database
from app.handlers.admin import admin_callback, order_cmd
from app.redeem import RedeemCrypto
from app.verifier import PaymentVerifier
from tests.helpers import FakeBinance, FakeBot, make_settings


class _OpsXui:
    def __init__(self) -> None:
        self.configured = True
        self.disabled: list[str] = []

    def add_client(self, **kw) -> dict:
        return {
            "email": kw.get("exact_email") or "Global_eSIM_RPL",
            "client_id": kw.get("client_uuid") or "910ba1e5-1111-4111-8111-111111111111",
            "uri": "vless://910ba1e5-1111-4111-8111-111111111111@g.rayoo.uk:443#Global_eSIM_RPL",
            "expiry_ms": 0,
            "total_bytes": 0,
            "inbound_id": int(kw.get("inbound_id") or 10),
        }

    def set_client_enabled(self, *, inbound_id: int, client_uuid: str, email: str, enable: bool) -> bool:
        if not enable:
            self.disabled.append(email)
        return True


class _OpsBot(FakeBot):
    def __init__(self) -> None:
        super().__init__()
        self.docs: list[dict] = []

    async def send_document(self, **kw):
        self.docs.append(kw)
        return SimpleNamespace(message_id=700 + len(self.docs))


def test_clear_stock_search_cross_replace_and_refund(tmp_path):
    async def go():
        db = Database(str(tmp_path / "ops.db"), RedeemCrypto("e" * 48))
        await db.upsert_user(1, "admin", "Admin")
        await db.upsert_user(50, "juma", "Juma")
        settings = make_settings(admin_ids=(1,))
        bot = _OpsBot()
        fxui = _OpsXui()
        ver = PaymentVerifier(db, FakeBinance(), settings, xui=fxui)
        await db.adjust_wallet(50, Decimal("30.00"), "ADMIN", "seed")

        # 1) Create SSH_FILE product with 3 files + XUI product
        p_ssh = await db.add_product("SSH WS TZ", "SSH WS TZ", "d", "d", "5.00", category="SSH", product_type="SSH_FILE")
        p_xui = await db.add_product("V2Ray 50GB", "V2Ray 50GB", "d", "d", "6.00", category="VPN", product_type="XUI")
        await db.update_xui_product_config(p_xui, inbound_id=10, gb_limit=50.0, protocol="vless", host="g.rayoo.uk")

        await db.add_qr_file(p_ssh, "F1", "Global_eSIM_ssh_juma01.npvs", "", added_by=1, unique_id="u1")
        await db.add_qr_file(p_ssh, "F2", "Global_eSIM_ssh_juma02.npvs", "", added_by=1, unique_id="u2")
        await db.add_qr_file(p_ssh, "F3", "Global_eSIM_ssh_juma03.npvs", "", added_by=1, unique_id="u3")

        # Juma buys 1 SSH file -> 1 SOLD, 2 AVAILABLE
        w1 = await db.purchase_with_wallet_atomic(50, 50, p_ssh)
        oid1 = int(w1["order"]["id"])
        assert await ver.deliver_and_mark(bot, w1["order"], w1["qr_items"]) is True
        assert (await db.get_product(p_ssh))["stock_count"] == 2

        adm_u = SimpleNamespace(id=1, username="admin", full_name="Admin")
        chat_a = SimpleNamespace(id=1, type="private")
        ctx_a = SimpleNamespace(
            args=["juma01"],
            user_data={},
            bot=bot,
            application=SimpleNamespace(bot_data={"db": db, "settings": settings, "verifier": ver, "xui": fxui}),
        )

        # 2) Clear All Stock confirmation -> execution preserves SOLD item
        edits: list[str] = []
        ans: list[str] = []
        def mk_q(cb_data: str):
            return SimpleNamespace(
                data=cb_data,
                message=SimpleNamespace(chat_id=1, message_id=10, chat=chat_a, edit_text=lambda text="", **k: asyncio.sleep(0, result=edits.append(text))),
                answer=lambda text="", **k: asyncio.sleep(0, result=ans.append(str(text))),
                edit_message_text=lambda text="", **k: asyncio.sleep(0, result=edits.append(text)),
            )

        await admin_callback(SimpleNamespace(callback_query=mk_q(f"a:p:clr:{p_ssh}"), effective_user=adm_u, effective_chat=chat_a), ctx_a)
        assert "Futa Faili / Stoo Zote" in edits[-1] and "2" in edits[-1]
        await admin_callback(SimpleNamespace(callback_query=mk_q(f"a:p:clrc:{p_ssh}"), effective_user=adm_u, effective_chat=chat_a), ctx_a)
        assert (await db.get_product(p_ssh))["stock_count"] == 0
        # Sold item for oid1 is still intact!
        assert len(await db.get_order_qr_items(oid1)) == 1

        # 3) /order juma01 finds the SSH order
        replies_cmd: list[str] = []
        msg_cmd = SimpleNamespace(
            chat_id=1, text="/order juma01", chat=chat_a,
            reply_text=lambda text="", **k: asyncio.sleep(0, result=replies_cmd.append(text)),
        )
        await order_cmd(SimpleNamespace(effective_user=adm_u, effective_message=msg_cmd, effective_chat=chat_a), ctx_a)
        assert replies_cmd and w1["order"]["order_code"] in replies_cmd[-1] and "juma01" in replies_cmd[-1]

        # 4) Cross-product Replacement: SSH order -> V2Ray 50GB (asks confirmation first!)
        await admin_callback(SimpleNamespace(callback_query=mk_q(f"a:rpl:ask:{oid1}:{p_xui}"), effective_user=adm_u, effective_chat=chat_a), ctx_a)
        assert "Thibitisha Replace" in edits[-1] and "V2Ray 50GB" in edits[-1]

        await admin_callback(SimpleNamespace(callback_query=mk_q(f"a:rpl:go:{oid1}:{p_xui}"), effective_user=adm_u, effective_chat=chat_a), ctx_a)
        orig_after = await db.get_order(oid1)
        assert orig_after["replaced_by_order_id"] is not None
        rpl_ord = await db.get_order(int(orig_after["replaced_by_order_id"]))
        assert rpl_ord is not None and int(rpl_ord["product_id"]) == p_xui and rpl_ord["delivered_at"] is not None

        # 5) Refund flow on a paid 3x-ui order -> asks first, credits wallet, disables 3x-ui client, blocks double refund
        w2 = await db.purchase_with_wallet_atomic(50, 50, p_xui)
        oid2 = int(w2["order"]["id"])
        assert await ver.deliver_and_mark(bot, w2["order"], []) is True
        bal_before = Decimal(str(await db.get_wallet_balance_usdt(50)))

        await admin_callback(SimpleNamespace(callback_query=mk_q(f"a:ref:ask:{oid2}"), effective_user=adm_u, effective_chat=chat_a), ctx_a)
        assert "Thibitisha Refund" in edits[-1] and "$6.00" in edits[-1]

        await admin_callback(SimpleNamespace(callback_query=mk_q(f"a:ref:go:{oid2}:wallet"), effective_user=adm_u, effective_chat=chat_a), ctx_a)
        bal_after = Decimal(str(await db.get_wallet_balance_usdt(50)))
        assert bal_after == bal_before + Decimal("6.00")
        assert len(fxui.disabled) == 1

        # Second refund attempt must be rejected
        dup_res = await db.refund_order_atomic(oid2, mode="wallet", admin_id=1)
        assert dup_res["ok"] is False and dup_res["error"] == "already_refunded"
        db.close()

    asyncio.run(go())
