from __future__ import annotations

import asyncio
from types import SimpleNamespace

from app.database import Database
from app.handlers.customer import customer_callback, trial_cmd
from app.handlers.setup import setup_callback, handle_setup_input as setup_text_input
from app.redeem import RedeemCrypto
from app.xui_client import XuiError
from tests.helpers import FakeBinance, FakeBot, make_settings


class _TrialBot(FakeBot):
    def __init__(self) -> None:
        super().__init__()
        self.captured: list[dict] = []

    async def send_message(self, *args, **kw):
        self.captured.append(dict(kw))
        return SimpleNamespace(message_id=900 + len(self.captured))


class _TrialXui:
    def __init__(self, *, fail_once: bool = False) -> None:
        self.configured = True
        self.fail_once = fail_once
        self.calls: list[dict] = []

    def add_client(self, **kw) -> dict:
        if self.fail_once:
            self.fail_once = False
            raise XuiError("temporary panel timeout")
        self.calls.append(dict(kw))
        return {
            "email": kw.get("exact_email") or "Trial_TG_0",
            "client_id": "910ba1e5-0000-4000-8000-000000000001",
            "inbound_id": int(kw.get("inbound_id") or 103),
            "protocol": str(kw.get("protocol") or "vmess"),
            "uri": "vmess://TRIAL_TEST_URI_123",
            "expiry_ms": 1893456000000,
            "total_bytes": int(float(kw.get("total_gb") or 0.5) * (1024 ** 3)),
        }


def test_trial_atomic_race_condition_allows_only_one(tmp_path):
    async def go():
        db = Database(str(tmp_path / "race.db"), RedeemCrypto("k" * 48))
        try:
            await db.upsert_user(777, "racer", "Racer")
            results = await asyncio.gather(
                *[db.reserve_xui_trial_atomic(777) for _ in range(12)]
            )
            ok_cnt = sum(1 for r in results if r.get("ok"))
            assert ok_cnt == 1
            assert all(r.get("error") == "in_progress" for r in results if not r.get("ok"))
        finally:
            db.close()

    asyncio.run(go())


def test_trial_end_to_end_lock_rollback_and_abuse_guards(tmp_path):
    async def go():
        db = Database(str(tmp_path / "trial_e2e.db"), RedeemCrypto("k" * 48))
        try:
            await db.upsert_user(1, "owner", "Owner")
            await db.upsert_user(55, "alice", "Alice")
            await db.upsert_user(66, "banned_u", "Banned")
            await db.ban_user(66, "abuse")
            db._load_banned_cache()

            settings = make_settings(
                admin_ids=(1,),
                xui_url="https://g.rayoo.uk/panel",
                xui_api_token="tok_valid_123",
                xui_inbound_id=103,
                xui_host="saily.com",
                xui_port=443,
                xui_protocol="vmess",
            )
            fxui = _TrialXui(fail_once=True)
            bot = _TrialBot()
            binance = FakeBinance()

            ctx = SimpleNamespace(
                user_data={},
                bot=bot,
                application=SimpleNamespace(
                    bot_data={"db": db, "settings": settings, "binance": binance, "xui": fxui, "verifier": None}
                ),
            )
            edits: list[str] = []
            markups: list = []
            answers: list[str] = []

            def mk_q(cb: str, uid: int = 55):
                chat = SimpleNamespace(id=uid, type="private")
                def _ed(text="", reply_markup=None, **k):
                    edits.append(text)
                    markups.append(reply_markup)
                    return asyncio.sleep(0)
                return SimpleNamespace(
                    data=cb,
                    message=SimpleNamespace(chat_id=uid, message_id=99, chat=chat, edit_text=_ed),
                    answer=lambda text="", **k: asyncio.sleep(0, result=answers.append(str(text))),
                    edit_message_text=_ed,
                )

            alice = SimpleNamespace(id=55, username="alice", full_name="Alice")
            owner = SimpleNamespace(id=1, username="owner", full_name="Owner")
            banned = SimpleNamespace(id=66, username="banned_u", full_name="Banned")

            # 1) Disabled by default: forged direct m:trial:go is rejected
            ctx.user_data.clear()
            await customer_callback(
                SimpleNamespace(callback_query=mk_q("m:trial:go", 55), effective_user=alice, effective_chat=SimpleNamespace(id=55, type="private")),
                ctx,
            )
            assert fxui.calls == []
            assert await db.has_claimed_xui_trial(55) is False

            # 2) Admin configures trial via Setup text input & toggles ON
            ctx_adm = SimpleNamespace(
                user_data={"admin_state": {"action": "cfg_edit", "field": "xui_trial_cfg"}},
                bot=bot,
                application=ctx.application,
            )
            adm_msg = SimpleNamespace(
                text="103 | 0.5 | 12 | vmess | saily.com | g.rayoo.uk | 443",
                chat_id=1,
                delete=lambda: asyncio.sleep(0),
                reply_text=lambda *a, **k: asyncio.sleep(0),
            )
            await setup_text_input(
                SimpleNamespace(
                    effective_user=owner,
                    effective_chat=SimpleNamespace(id=1, type="private"),
                    effective_message=adm_msg,
                    message=adm_msg,
                ),
                ctx_adm,
                ctx_adm.user_data["admin_state"],
            )
            assert settings.xui_trial_inbound_id == 103
            assert settings.xui_trial_gb == 0.5
            assert settings.xui_trial_hours == 12
            assert settings.xui_trial_sni == "g.rayoo.uk"

            # Toggle Free Trial ON & Selcom toggle (confirms old cfg:tg bug is gone)
            await setup_callback(
                SimpleNamespace(callback_query=mk_q("cfg:tg:xui_trial", 1), effective_user=owner, effective_chat=SimpleNamespace(id=1, type="private")),
                ctx_adm,
            )
            assert settings.xui_trial_enabled is True
            await setup_callback(
                SimpleNamespace(callback_query=mk_q("cfg:tg:selcom", 1), effective_user=owner, effective_chat=SimpleNamespace(id=1, type="private")),
                ctx_adm,
            )

            # 3) Banned user cannot claim even via direct m:trial:go
            ctx.user_data.clear()
            await customer_callback(
                SimpleNamespace(callback_query=mk_q("m:trial:go", 66), effective_user=banned, effective_chat=SimpleNamespace(id=66, type="private")),
                ctx,
            )
            assert fxui.calls == []

            # 4) Locked store blocks non-admin from claiming
            await db.set_setting("locked", "1")
            ctx.user_data.clear()
            await customer_callback(
                SimpleNamespace(callback_query=mk_q("m:trial:go", 55), effective_user=alice, effective_chat=SimpleNamespace(id=55, type="private")),
                ctx,
            )
            assert fxui.calls == []
            assert fxui.fail_once is True
            await db.set_setting("locked", "0")

            # 5) First claim hits temporary 3x-ui error -> PENDING lock released cleanly
            ctx.user_data.clear()
            await customer_callback(
                SimpleNamespace(callback_query=mk_q("m:trial:go", 55), effective_user=alice, effective_chat=SimpleNamespace(id=55, type="private")),
                ctx,
            )
            assert await db.has_claimed_xui_trial(55) is False

            # 6) Second attempt succeeds -> tg_id=55, exact_email=Trial_TG_55, 12h, 0.5GB, limit_ip=1
            ctx.user_data.clear()
            await customer_callback(
                SimpleNamespace(callback_query=mk_q("m:trial:go", 55), effective_user=alice, effective_chat=SimpleNamespace(id=55, type="private")),
                ctx,
            )
            assert len(fxui.calls) == 1
            c0 = fxui.calls[0]
            assert c0["tg_id"] == 55
            assert c0["exact_email"] == "Trial_TG_55"
            assert c0["total_gb"] == 0.5
            assert c0["validity_hours"] == 12
            assert c0["limit_ip"] == 1
            assert "vmess://TRIAL_TEST_URI_123" in edits[-1]
            assert await db.count_xui_trial_claims() == 1

            # 7) Forged repeat m:trial:go is permanently blocked
            ctx.user_data.clear()
            await customer_callback(
                SimpleNamespace(callback_query=mk_q("m:trial:go", 55), effective_user=alice, effective_chat=SimpleNamespace(id=55, type="private")),
                ctx,
            )
            assert len(fxui.calls) == 1
            assert "already claimed" in answers[-1].lower() or "umeshawahi" in answers[-1].lower()

            # 8) /trial shows already-claimed config without re-provisioning
            before_msgs = len(bot.captured)
            await trial_cmd(
                SimpleNamespace(effective_user=alice, effective_chat=SimpleNamespace(id=55, type="private")),
                ctx,
            )
            assert len(bot.captured) == before_msgs + 1
            assert len(fxui.calls) == 1
        finally:
            db.close()

    asyncio.run(go())


class _PerProductXui:
    def __init__(self, *, fail_delete: bool = False) -> None:
        self.configured = True
        self.fail_delete = fail_delete
        self.added: list[dict] = []
        self.deleted: list[dict] = []

    def add_client(self, **kw) -> dict:
        self.added.append(dict(kw))
        idx = len(self.added)
        return {
            "email": kw.get("exact_email") or f"Trial_{idx}",
            "client_id": f"910ba1e5-0000-4000-8000-00000000000{idx}",
            "inbound_id": int(kw.get("inbound_id") or 101),
            "protocol": str(kw.get("protocol") or "vmess"),
            "uri": f"vmess://TRIAL_URI_{idx}",
            "expiry_ms": 4102444800000,  # far future (year 2100) so it's active
            "total_bytes": int(float(kw.get("total_gb") or 0.5) * (1024 ** 3)),
        }

    def delete_client(self, email: str, *, inbound_id: int = 0, client_uuid: str = "", keep_traffic: bool = False) -> bool:
        if self.fail_delete:
            raise XuiError("502 bad gateway during revoke")
        self.deleted.append({"email": email, "inbound_id": inbound_id, "client_uuid": client_uuid})
        return True


def test_per_product_trial_auto_revoke_and_max_cap(tmp_path):
    async def go():
        db = Database(str(tmp_path / "pp_trial.db"), RedeemCrypto("k" * 48))
        try:
            await db.upsert_user(1, "owner", "Owner")
            await db.upsert_user(88, "bob", "Bob")

            # Seed 3 XUI products (2 enabled for trial, 1 disabled) + 1 more enabled to test max_per_user=2
            p1 = await db.add_product("Server A (WS)", "Server A (WS)", "d", "d", "5.00", product_type="XUI")
            p2 = await db.add_product("Server B (TLS)", "Server B (TLS)", "d", "d", "6.00", product_type="XUI")
            p3 = await db.add_product("Server C (gRPC)", "Server C (gRPC)", "d", "d", "7.00", product_type="XUI")
            p4_off = await db.add_product("VIP No-Trial", "VIP No-Trial", "d", "d", "20.00", product_type="XUI")

            await db.update_xui_product_config(p1, 101, 50, "vmess", host="a.example.com", sni="sni-a.uk", port=80)
            await db.update_xui_product_config(p2, 102, 50, "vless", host="b.example.com", sni="sni-b.uk", port=443)
            await db.update_xui_product_config(p3, 103, 50, "trojan", host="c.example.com", sni="sni-c.uk", port=443)
            await db.update_xui_product_config(p4_off, 104, 100, "vless", host="vip.example.com", sni="vip.uk", port=443)

            await db.set_product_xui_trial(p1, True)
            await db.set_product_xui_trial(p2, True)
            await db.set_product_xui_trial(p3, True)
            # p4_off stays False

            settings = make_settings(
                admin_ids=(1,),
                xui_url="https://g.rayoo.uk/panel",
                xui_api_token="tok_valid_123",
                xui_trial_enabled=True,
                xui_trial_gb=0.3,
                xui_trial_hours=6,
                xui_trial_max_per_user=2,
            )
            fxui = _PerProductXui()
            bot = _TrialBot()
            ctx = SimpleNamespace(
                user_data={},
                bot=bot,
                application=SimpleNamespace(
                    bot_data={"db": db, "settings": settings, "binance": FakeBinance(), "xui": fxui, "verifier": None}
                ),
            )
            edits: list[str] = []
            answers: list[str] = []

            def mk_q(cb: str, uid: int = 88):
                chat = SimpleNamespace(id=uid, type="private")
                def _ed(text="", reply_markup=None, **k):
                    edits.append(text)
                    return asyncio.sleep(0)
                return SimpleNamespace(
                    data=cb,
                    message=SimpleNamespace(chat_id=uid, message_id=10, chat=chat, edit_text=_ed),
                    answer=lambda text="", **k: asyncio.sleep(0, result=answers.append(str(text))),
                    edit_message_text=_ed,
                )

            bob = SimpleNamespace(id=88, username="bob", full_name="Bob")

            # 1) Forged callback targeting disabled product p4_off is rejected
            ctx.user_data.clear()
            await customer_callback(
                SimpleNamespace(callback_query=mk_q(f"m:trial:go:{p4_off}", 88), effective_user=bob, effective_chat=SimpleNamespace(id=88, type="private")),
                ctx,
            )
            assert fxui.added == []

            # 2) Claim Product 1 -> succeeds with Trial_P{p1}_TG_88, inbound 101, port 80
            ctx.user_data.clear()
            await customer_callback(
                SimpleNamespace(callback_query=mk_q(f"m:trial:go:{p1}", 88), effective_user=bob, effective_chat=SimpleNamespace(id=88, type="private")),
                ctx,
            )
            assert len(fxui.added) == 1
            assert fxui.added[0]["exact_email"] == f"Trial_P{p1}_TG_88"
            assert fxui.added[0]["inbound_id"] == 101
            assert fxui.added[0]["port"] == 80
            assert fxui.deleted == []

            # 3) Repeat claim on Product 1 is permanently blocked
            ctx.user_data.clear()
            await customer_callback(
                SimpleNamespace(callback_query=mk_q(f"m:trial:go:{p1}", 88), effective_user=bob, effective_chat=SimpleNamespace(id=88, type="private")),
                ctx,
            )
            assert len(fxui.added) == 1

            # 4) If Auto-Revoke fails on 3x-ui, Product 2 is NOT provisioned (fail-closed: never 2 active)
            fxui.fail_delete = True
            ctx.user_data.clear()
            await customer_callback(
                SimpleNamespace(callback_query=mk_q(f"m:trial:go:{p2}", 88), effective_user=bob, effective_chat=SimpleNamespace(id=88, type="private")),
                ctx,
            )
            assert len(fxui.added) == 1
            assert await db.has_claimed_xui_trial(88, p2) is False
            fxui.fail_delete = False

            # 5) Claim Product 2 -> Auto-Revokes Product 1 on 3x-ui first, then provisions Product 2
            ctx.user_data.clear()
            await customer_callback(
                SimpleNamespace(callback_query=mk_q(f"m:trial:go:{p2}", 88), effective_user=bob, effective_chat=SimpleNamespace(id=88, type="private")),
                ctx,
            )
            assert len(fxui.deleted) == 1
            assert fxui.deleted[0]["email"] == f"Trial_P{p1}_TG_88"
            assert len(fxui.added) == 2
            assert fxui.added[1]["exact_email"] == f"Trial_P{p2}_TG_88"
            assert fxui.added[1]["inbound_id"] == 102
            c1 = await db.get_xui_trial_claim(88, p1)
            assert c1 is not None and c1["status"] == "CLAIMED" and int(c1["revoked_at"]) > 0

            # 6) Product 3 blocked because max_per_user=2 has been reached
            ctx.user_data.clear()
            await customer_callback(
                SimpleNamespace(callback_query=mk_q(f"m:trial:go:{p3}", 88), effective_user=bob, effective_chat=SimpleNamespace(id=88, type="private")),
                ctx,
            )
            assert len(fxui.added) == 2
            assert "maximum" in answers[-1].lower() or "kikomo" in answers[-1].lower()

            # 7) Cross-product atomic race test on a fresh user (uid=99)
            await db.upsert_user(99, "racer2", "Racer2")
            r_cross = await asyncio.gather(
                db.reserve_xui_trial_atomic(99, p1, max_trials=3),
                db.reserve_xui_trial_atomic(99, p2, max_trials=3),
                db.reserve_xui_trial_atomic(99, p3, max_trials=3),
            )
            assert sum(1 for r in r_cross if r.get("ok")) == 1
        finally:
            db.close()

    asyncio.run(go())

def test_admin_per_product_trial_toggle_and_limits(tmp_path):
    async def go():
        from app.handlers.admin import admin_callback, admin_input_handler

        db = Database(str(tmp_path / "adm_pp_trial.db"), RedeemCrypto("k" * 48))
        try:
            await db.upsert_user(1, "owner", "Owner")
            pid = await db.add_product("Server Pro", "Server Pro", "d", "d", "9.00", product_type="XUI")
            await db.update_xui_product_config(pid, 105, 50, "vless", host="pro.example.com", sni="sni.uk", port=443)

            settings = make_settings(admin_ids=(1,), xui_url="https://g.rayoo.uk/panel", xui_api_token="tok_valid_123")
            bot = _TrialBot()
            ctx = SimpleNamespace(
                user_data={},
                bot=bot,
                application=SimpleNamespace(
                    bot_data={"db": db, "settings": settings, "binance": FakeBinance(), "xui": _PerProductXui(), "verifier": None}
                ),
            )
            edits: list[str] = []

            def mk_q(cb: str):
                def _ed(text="", reply_markup=None, **k):
                    edits.append(text)
                    return asyncio.sleep(0)
                return SimpleNamespace(
                    data=cb,
                    message=SimpleNamespace(chat_id=1, message_id=20, chat=SimpleNamespace(id=1, type="private"), edit_text=_ed),
                    answer=lambda text="", **k: asyncio.sleep(0),
                    edit_message_text=_ed,
                )

            owner = SimpleNamespace(id=1, username="owner", full_name="Owner")

            # 1) Toggle ON on product page (must NOT raise TypeError on _render_product_card)
            await admin_callback(
                SimpleNamespace(callback_query=mk_q(f"a:p:tr:{pid}"), effective_user=owner, effective_chat=SimpleNamespace(id=1, type="private")),
                ctx,
            )
            p_after_on = await db.get_product(pid)
            assert p_after_on is not None and int(p_after_on["xui_trial_enabled"]) == 1

            # 2) Set custom 0.25 GB | 4h on product via a:p:trl:<pid> + admin_input_handler
            await admin_callback(
                SimpleNamespace(callback_query=mk_q(f"a:p:trl:{pid}"), effective_user=owner, effective_chat=SimpleNamespace(id=1, type="private")),
                ctx,
            )
            assert ctx.user_data.get("admin_state", {}).get("action") == "set_xui_trial_prod"
            msg_lim = SimpleNamespace(
                text="0.25 | 4",
                chat_id=1,
                delete=lambda: asyncio.sleep(0),
                reply_text=lambda *a, **k: asyncio.sleep(0),
            )
            await admin_input_handler(
                SimpleNamespace(
                    effective_user=owner,
                    effective_chat=SimpleNamespace(id=1, type="private"),
                    effective_message=msg_lim,
                    message=msg_lim,
                ),
                ctx,
            )
            p_after_lim = await db.get_product(pid)
            assert p_after_lim is not None
            assert float(p_after_lim["xui_trial_gb"]) == 0.25
            assert int(p_after_lim["xui_trial_hours"]) == 4
        finally:
            db.close()

    asyncio.run(go())

def test_xui_status_command_and_refresh(tmp_path):
    async def go():
        from app.handlers.customer import status_cmd

        db = Database(str(tmp_path / "xui_status_cmd.db"), RedeemCrypto("k" * 48))
        try:
            await db.upsert_user(55, "alice", "Alice")
            pid = await db.add_product("TZ Fast XUI", "TZ Fast XUI", "d", "d", "5.00", product_type="XUI")
            await db.update_xui_product_config(pid, 101, 50, "vless", host="tz.example.com", sni="sni.uk", port=443)

            created = await db.create_order(
                user_id=55,
                chat_id=55,
                product_id=pid,
                payment_method="BINANCE_PAY",
                expire_minutes=15,
                lang="en",
            )
            assert created is not None and created.get("id")
            oid = int(created["id"])
            db._conn.execute("UPDATE orders SET status = 'PAID' WHERE id = ?", (oid,))
            db._conn.commit()
            await db.save_order_xui_meta(oid, "Global_eSIM_ORD1", "11111111-1111-4111-8111-111111111111", 101, "vless://test")

            class _FakeUsageXui:
                configured = True

                def get_client_usage(self, email: str):
                    if email == "Global_eSIM_ORD1":
                        return {
                            "email": email,
                            "enable": True,
                            "up_bytes": 1024 ** 3,
                            "down_bytes": 4 * (1024 ** 3),
                            "used_bytes": 5 * (1024 ** 3),
                            "total_bytes": 50 * (1024 ** 3),
                            "rem_bytes": 45 * (1024 ** 3),
                            "expiry_ts": int(__import__("time").time()) + 10 * 86400,
                        }
                    return None

            bot = _TrialBot()
            settings = make_settings(admin_ids=(1,), xui_url="https://g.rayoo.uk/panel", xui_api_token="tok_valid_123")
            ctx = SimpleNamespace(
                user_data={},
                bot=bot,
                application=SimpleNamespace(
                    bot_data={"db": db, "settings": settings, "binance": FakeBinance(), "xui": _FakeUsageXui(), "verifier": None}
                ),
            )
            alice = SimpleNamespace(id=55, username="alice", full_name="Alice")
            chat55 = SimpleNamespace(id=55, type="private")
            await status_cmd(SimpleNamespace(effective_user=alice, effective_chat=chat55), ctx)
            assert any("Global_eSIM_ORD1" in (m.get("text") or "") and "45" in (m.get("text") or "") and "GB" in (m.get("text") or "") for m in bot.captured)

            edits = []

            def _ed(text="", reply_markup=None, **k):
                edits.append(text)
                return asyncio.sleep(0)

            q_ref = SimpleNamespace(
                data="m:xusage_me",
                message=SimpleNamespace(chat_id=55, message_id=12, chat=chat55, edit_text=_ed),
                answer=lambda text="", **k: asyncio.sleep(0),
                edit_message_text=_ed,
            )
            await customer_callback(SimpleNamespace(callback_query=q_ref, effective_user=alice, effective_chat=chat55), ctx)
            assert len(edits) == 1 and "Global_eSIM_ORD1" in edits[0] and "45" in edits[0] and "GB" in edits[0]
        finally:
            db.close()

    asyncio.run(go())


def test_active_services_dashboard_and_xui_endpoint_cache(tmp_path):
    async def go():
        import time as _t
        from app.handlers.customer import services_cmd
        from app.xui_client import XuiClient, XuiError

        # 1. Verify XuiClient caches legacy endpoint after a single 404
        xc = XuiClient.__new__(XuiClient)
        calls = []

        def _fake_req(method, path, **kw):
            calls.append(path)
            if "/panel/api/clients/traffic/" in path:
                raise XuiError("Not Found", status_code=404)
            return {
                "obj": {
                    "email": "u1@x",
                    "enable": True,
                    "up": 1024 ** 3,
                    "down": 2 * (1024 ** 3),
                    "total": 10 * (1024 ** 3),
                    "expiryTime": (int(_t.time()) + 86400) * 1000,
                }
            }

        xc._request = _fake_req
        u1 = xc.get_client_usage("u1@x")
        u2 = xc.get_client_usage("u1@x")
        assert u1 is not None and u2 is not None
        assert len(calls) == 3  # 1st call: v3 (404) + legacy; 2nd call: legacy directly
        assert getattr(xc, "_traffic_ep_mode", None) == "legacy"

        # 2. Verify Active Services dashboard (dedup renewals, active eSIM, hide expired/refunded, cooldown)
        db = Database(str(tmp_path / "active_services.db"), RedeemCrypto("k" * 48))
        try:
            now_i = int(_t.time())
            await db.upsert_user(88, "bob", "Bob")

            # XUI product with 2 orders sharing same client email (parent + renewal -> should dedup to 1)
            p_xui = await db.add_product("TZ Ultra VPN", "TZ Ultra VPN", "d", "d", "5.00", product_type="XUI")
            await db.update_xui_product_config(p_xui, 101, 50, "vless", host="tz.example.com", sni="sni.uk", port=443)
            o_parent = await db.create_order(user_id=88, chat_id=88, product_id=p_xui, payment_method="BINANCE_PAY", expire_minutes=15, lang="en")
            db._conn.execute("UPDATE orders SET status = 'PAID', paid_at = ?, delivered_at = ? WHERE id = ?", (now_i, now_i, int(o_parent["id"])))
            db._conn.commit()
            await db.save_order_xui_meta(int(o_parent["id"]), "Global_eSIM_BOB", "22222222-2222-4222-8222-222222222222", 101, "vless://bob")

            o_renew = await db.create_order(user_id=88, chat_id=88, product_id=p_xui, payment_method="BINANCE_PAY", expire_minutes=15, lang="en")
            db._conn.execute("UPDATE orders SET status = 'PAID', paid_at = ?, delivered_at = ? WHERE id = ?", (now_i, now_i, int(o_renew["id"])))
            db._conn.commit()
            await db.save_order_xui_meta(int(o_renew["id"]), "Global_eSIM_BOB", "22222222-2222-4222-8222-222222222222", 101, "vless://bob")

            # Active eSIM (7 days valid, delivered now) + Expired eSIM (delivered 30 days ago)
            p_esim = await db.add_product("Global eSIM 7D", "Global eSIM 7D", "d", "d", "8.00", product_type="ESIM")
            db._conn.execute("UPDATE products SET validity_days = 7 WHERE id = ?", (p_esim,))
            db._conn.commit()

            o_esim_act = await db.create_order(user_id=88, chat_id=88, product_id=p_xui, payment_method="BINANCE_PAY", expire_minutes=15, lang="en")
            db._conn.execute(
                "UPDATE orders SET product_id = ?, product_name_snapshot = ?, status = 'PAID', paid_at = ?, delivered_at = ?, xui_client_email = NULL WHERE id = ?",
                (p_esim, "Global eSIM 7D", now_i, now_i, int(o_esim_act["id"])),
            )
            db._conn.commit()

            o_esim_exp = await db.create_order(user_id=88, chat_id=88, product_id=p_xui, payment_method="BINANCE_PAY", expire_minutes=15, lang="en")
            db._conn.execute(
                "UPDATE orders SET product_id = ?, product_name_snapshot = ?, status = 'PAID', paid_at = ?, delivered_at = ?, xui_client_email = NULL WHERE id = ?",
                (p_esim, "Global eSIM 7D", now_i - 30 * 86400, now_i - 30 * 86400, int(o_esim_exp["id"])),
            )
            db._conn.commit()

            class _FakeXuiDash:
                configured = True

                def get_client_usage(self, email: str):
                    if email == "Global_eSIM_BOB":
                        return {
                            "email": email,
                            "enable": True,
                            "up_bytes": 5 * (1024 ** 3),
                            "down_bytes": 10 * (1024 ** 3),
                            "used_bytes": 15 * (1024 ** 3),
                            "total_bytes": 50 * (1024 ** 3),
                            "rem_bytes": 35 * (1024 ** 3),
                            "expiry_ts": now_i + 12 * 86400,
                        }
                    return None

            bot = _TrialBot()
            settings = make_settings(admin_ids=(1,), xui_url="https://g.rayoo.uk/panel", xui_api_token="tok_valid_123")
            ctx = SimpleNamespace(
                user_data={},
                bot=bot,
                application=SimpleNamespace(
                    bot_data={"db": db, "settings": settings, "binance": FakeBinance(), "xui": _FakeXuiDash(), "verifier": None}
                ),
            )
            bob = SimpleNamespace(id=88, username="bob", full_name="Bob")
            chat88 = SimpleNamespace(id=88, type="private")

            await services_cmd(SimpleNamespace(effective_user=bob, effective_chat=chat88), ctx)
            assert len(bot.captured) == 1
            msg = bot.captured[0]["text"]
            assert msg.count("Global_eSIM_BOB") == 1  # renewal deduplicated
            assert "30%" in msg and "35.00 GB" in msg
            assert o_esim_act["order_code"] in msg
            assert o_esim_exp["order_code"] not in msg  # expired eSIM hidden

            # Second immediate /services hits cooldown
            await services_cmd(SimpleNamespace(effective_user=bob, effective_chat=chat88), ctx)
            assert len(bot.captured) == 2
            assert "wait 10 seconds" in bot.captured[1]["text"].lower()
        finally:
            db.close()

    asyncio.run(go())


def test_verifier_partial_multi_uuid_and_forbidden_and_all_services(tmp_path):
    async def go():
        import time as _t
        from telegram.error import Forbidden
        from app.verifier import PaymentVerifier
        from app.handlers.customer import _build_active_services_view

        db = Database(str(tmp_path / "p1_all_services.db"), RedeemCrypto("k" * 48))
        try:
            now_i = int(_t.time())
            await db.upsert_user(77, "carol", "Carol")
            p_xui = await db.add_product("Multi XUI", "Multi XUI", "d", "d", "10.00", product_type="XUI")
            await db.update_xui_product_config(p_xui, 101, 50, "vless", host="tz.example.com", sni="sni.uk", port=443)
            db._conn.execute("UPDATE products SET validity_days = 30 WHERE id = ?", (p_xui,))
            db._conn.commit()

            parent = await db.create_order(user_id=77, chat_id=77, product_id=p_xui, payment_method="BINANCE_PAY", expire_minutes=15, lang="en")
            pid_ord = int(parent["id"])
            db._conn.execute("UPDATE orders SET status = 'PAID', paid_at = ?, delivered_at = ? WHERE id = ?", (now_i, now_i, pid_ord))
            db._conn.commit()
            await db.save_order_xui_meta(pid_ord, "e1,e2", "u1,u2", 101, "vless://1\nvless://2")

            rnw = await db.create_order(user_id=77, chat_id=77, product_id=p_xui, payment_method="BINANCE_PAY", expire_minutes=15, lang="en")
            rid = int(rnw["id"])
            db._conn.execute("UPDATE orders SET status = 'PAID', paid_at = ?, renew_target_order_id = ? WHERE id = ?", (now_i, pid_ord, rid))
            db._conn.commit()

            renew_calls = []

            class _FlakyMultiXui:
                configured = True
                fail_u2_once = True

                def renew_client(self, **kw):
                    renew_calls.append(kw["client_uuid"])
                    if kw["client_uuid"] == "u2" and self.fail_u2_once:
                        self.fail_u2_once = False
                        raise RuntimeError("transient timeout on u2")
                    return True

            class _BlockingBot(_TrialBot):
                async def send_message(self, *args, **kw):
                    if kw.get("chat_id") == 77:
                        raise Forbidden("bot was blocked by the user")
                    return await super().send_message(*args, **kw)

            settings = make_settings(admin_ids=(1,), xui_url="https://g.rayoo.uk/panel", xui_api_token="tok_valid_123")
            v = PaymentVerifier(db=db, binance=FakeBinance(), settings=settings, xui=_FlakyMultiXui())
            bot = _BlockingBot()

            # First attempt: u1 succeeds, u2 times out -> returns False, persists u1
            ok1 = await v.renew_and_deliver_xui(bot, await db.get_order(rid), "en")
            assert ok1 is False
            assert renew_calls == ["u1", "u2"]

            # Second attempt: skips u1 (NO double-renew!), renews u2, handles Forbidden and marks delivered!
            ok2 = await v.renew_and_deliver_xui(bot, await db.get_order(rid), "en")
            assert ok2 is True
            assert renew_calls == ["u1", "u2", "u2"]
            done_ord = await db.get_order(rid)
            assert done_ord["delivered_at"] is not None

            # Verify Active Services displays MANUAL escrow, SSH_FILE, and CODE orders
            p_man = await db.add_product("Manual Setup", "Manual Setup", "d", "d", "4.00", product_type="MANUAL")
            p_ssh = await db.add_product("TZ SSH File", "TZ SSH File", "d", "d", "3.00", product_type="SSH_FILE")
            p_code = await db.add_product("Netflix 1M", "Netflix 1M", "d", "d", "6.00", product_type="CODE")
            db._conn.execute("UPDATE products SET validity_days = 30 WHERE id = ?", (p_code,))
            db._conn.commit()

            o_man = await db.create_order(user_id=77, chat_id=77, product_id=p_xui, payment_method="BINANCE_PAY", expire_minutes=15, lang="en")
            db._conn.execute(
                "UPDATE orders SET product_id = ?, product_name_snapshot = 'Manual Setup', status = 'PAID', paid_at = ?, delivered_at = ?, fulfillment_mode = 'MANUAL', escrow_released = 0, xui_client_email = NULL WHERE id = ?",
                (p_man, now_i, now_i, int(o_man["id"])),
            )
            db._conn.commit()
            o_ssh = await db.create_order(user_id=77, chat_id=77, product_id=p_xui, payment_method="BINANCE_PAY", expire_minutes=15, lang="en")
            db._conn.execute(
                "UPDATE orders SET product_id = ?, product_name_snapshot = 'TZ SSH File', status = 'PAID', paid_at = ?, delivered_at = ?, xui_client_email = NULL WHERE id = ?",
                (p_ssh, now_i, now_i, int(o_ssh["id"])),
            )
            db._conn.commit()
            o_code = await db.create_order(user_id=77, chat_id=77, product_id=p_xui, payment_method="BINANCE_PAY", expire_minutes=15, lang="en")
            db._conn.execute(
                "UPDATE orders SET product_id = ?, product_name_snapshot = 'Netflix 1M', status = 'PAID', paid_at = ?, delivered_at = ?, xui_client_email = NULL WHERE id = ?",
                (p_code, now_i, now_i, int(o_code["id"])),
            )
            db._conn.commit()

            txt, kb = await _build_active_services_view(db, None, 77, "en")
            assert "Manual Setup" in txt and "TZ SSH File" in txt and "Netflix 1M" in txt
            cbs = [btn.callback_data for row in kb.inline_keyboard for btn in row]
            assert f"och:open:{o_man['id']}" in cbs
        finally:
            db.close()

    asyncio.run(go())


def test_wallet_auto_renew_all_services_and_server_switcher(tmp_path):
    async def go():
        import time as _t
        from app.lifecycle_jobs import run_wallet_auto_renew_sweep
        from app.verifier import PaymentVerifier

        db = Database(str(tmp_path / "p23_autorenew_switch.db"), RedeemCrypto("k" * 48))
        try:
            now_i = int(_t.time())
            await db.upsert_user(91, "dave", "Dave")
            # Fund Dave's wallet with 15.00 USDT
            await db.adjust_wallet(91, "15.00", "test_topup")

            # 1) Create XUI plan ($5, 50GB, 30d), cheaper alt XUI server ($5, 50GB, 30d), and pricier VIP XUI ($20, 100GB, 30d)
            p_xui_a = await db.add_product("TZ Voda Fast", "TZ Voda Fast", "d", "d", "5.00", product_type="XUI")
            await db.update_xui_product_config(p_xui_a, 101, 50, "vless", host="voda.tz.example", sni="voda.sni", port=443)
            await db.update_product_validity_days(p_xui_a, 30)

            p_xui_b = await db.add_product("TZ Yas Fast", "TZ Yas Fast", "d", "d", "5.00", product_type="XUI")
            await db.update_xui_product_config(p_xui_b, 202, 50, "vless", host="yas.tz.example", sni="yas.sni", port=443)
            await db.update_product_validity_days(p_xui_b, 30)

            p_xui_vip = await db.add_product("VIP Global 100GB", "VIP Global 100GB", "d", "d", "20.00", product_type="XUI")
            await db.update_xui_product_config(p_xui_vip, 303, 100, "vless", host="vip.example", sni="vip.sni", port=443)
            await db.update_product_validity_days(p_xui_vip, 30)

            # 2) Create ESIM product ($6, 7d) with 1 stock item for auto-renew delivery
            p_esim = await db.add_product("Global eSIM 7D", "Global eSIM 7D", "d", "d", "6.00", product_type="ESIM")
            await db.update_product_validity_days(p_esim, 7)
            db._conn.execute(
                "INSERT INTO qr_stock (product_id, item_type, qr_text, status, created_at) VALUES (?, 'TEXT', 'LPA:1$SMDP$CODE123', 'AVAILABLE', ?)",
                (p_esim, now_i),
            )
            db._conn.commit()

            # Create XUI order delivered 29d 22h ago (2h before expiry -> inside 6h auto-renew window)
            o_xui = await db.create_order(user_id=91, chat_id=91, product_id=p_xui_a, payment_method="BINANCE_PAY", expire_minutes=15, lang="en")
            oid_x = int(o_xui["id"])
            db._conn.execute(
                "UPDATE orders SET status = 'PAID', paid_at = ?, delivered_at = ? WHERE id = ?",
                (now_i - 30 * 86400 + 7200, now_i - 30 * 86400 + 7200, oid_x),
            )
            db._conn.commit()
            await db.save_order_xui_meta(oid_x, "Global_eSIM_DAVE", "33333333-3333-4333-8333-333333333333", 101, "vless://old-voda")

            # Create ESIM order delivered 6d 22h ago (2h before expiry)
            o_esim = await db.create_order(user_id=91, chat_id=91, product_id=p_xui_a, payment_method="BINANCE_PAY", expire_minutes=15, lang="en")
            oid_e = int(o_esim["id"])
            db._conn.execute(
                "UPDATE orders SET product_id = ?, product_name_snapshot = 'Global eSIM 7D', status = 'PAID', paid_at = ?, delivered_at = ?, xui_client_email = NULL WHERE id = ?",
                (p_esim, now_i - 7 * 86400 + 7200, now_i - 7 * 86400 + 7200, oid_e),
            )
            db._conn.commit()

            # Enable Auto-Renew on BOTH orders via DB toggle
            t1 = await db.toggle_order_auto_renew(oid_x, 91)
            t2 = await db.toggle_order_auto_renew(oid_e, 91)
            assert t1["ok"] and t1["auto_renew"] is True
            assert t2["ok"] and t2["auto_renew"] is True

            xui_events = {"renew": [], "add": [], "del": []}

            class _FakeFullXui:
                configured = True

                def get_client_usage(self, email: str):
                    if email == "Global_eSIM_DAVE":
                        return {
                            "email": email,
                            "enable": True,
                            "up_bytes": 10 * (1024 ** 3),
                            "down_bytes": 10 * (1024 ** 3),
                            "used_bytes": 20 * (1024 ** 3),
                            "total_bytes": 50 * (1024 ** 3),
                            "rem_bytes": 30 * (1024 ** 3),
                            "expiry_ts": now_i + 7200,  # 2h left -> eligible for auto-renew & switch
                        }
                    return None

                def renew_client(self, **kw):
                    xui_events["renew"].append(kw["client_uuid"])
                    return True

                def add_client(self, **kw):
                    xui_events["add"].append(kw)
                    return {
                        "email": kw["exact_email"],
                        "client_id": "44444444-4444-4444-8444-444444444444",
                        "protocol": kw["protocol"],
                        "uri": f"vless://new-{kw['host']}",
                        "expiry_ms": 0,
                        "total_bytes": 0,
                    }

                def delete_client(self, email: str, **kw):
                    xui_events["del"].append((email, kw.get("inbound_id")))
                    return True

            bot = _TrialBot()
            settings = make_settings(admin_ids=(1,), xui_url="https://g.rayoo.uk/panel", xui_api_token="tok_valid_123")
            xui_fake = _FakeFullXui()
            verifier = PaymentVerifier(db=db, binance=FakeBinance(), settings=settings, xui=xui_fake)
            ctx = SimpleNamespace(
                user_data={},
                bot=bot,
                application=SimpleNamespace(
                    bot_data={"db": db, "settings": settings, "binance": FakeBinance(), "xui": xui_fake, "verifier": verifier}
                ),
            )

            # Run Wallet Auto-Renew Sweep -> should renew BOTH XUI ($5) and ESIM ($6), leaving $4.00
            st_ar = await run_wallet_auto_renew_sweep(ctx)
            assert st_ar["renewed"] == 2
            assert xui_events["renew"] == ["33333333-3333-4333-8333-333333333333"]
            bal_after = await db.get_wallet_balance_usdt(91)
            assert f"{bal_after:.2f}" == "4.00"

            # Verify Server Switcher: blocks VIP upgrade ($20 > $5), allows switching to TZ Yas Fast ($5), carries over 30 GB, enforces 24h cooldown
            dave = SimpleNamespace(id=91, username="dave", full_name="Dave")
            chat91 = SimpleNamespace(id=91, type="private")
            edits = []
            answers = []

            def _ed(text="", reply_markup=None, **k):
                edits.append((text, reply_markup))
                return asyncio.sleep(0)

            def _ans(text="", **k):
                answers.append(text)
                return asyncio.sleep(0)

            # Open switcher list -> should offer TZ Yas Fast, NOT VIP Global 100GB
            q_sw = SimpleNamespace(
                data=f"o:sw:{oid_x}",
                message=SimpleNamespace(chat_id=91, message_id=20, chat=chat91, edit_text=_ed),
                answer=_ans,
                edit_message_text=_ed,
            )
            await customer_callback(SimpleNamespace(callback_query=q_sw, effective_user=dave, effective_chat=chat91), ctx)
            assert len(edits) == 1
            sw_cbs = [btn.callback_data for row in edits[0][1].inline_keyboard for btn in row]
            assert f"o:swgo:{oid_x}:{p_xui_b}" in sw_cbs
            assert f"o:swgo:{oid_x}:{p_xui_vip}" not in sw_cbs  # no free upgrade!

            # Execute switch to TZ Yas Fast
            q_go = SimpleNamespace(
                data=f"o:swgo:{oid_x}:{p_xui_b}",
                message=SimpleNamespace(chat_id=91, message_id=20, chat=chat91, edit_text=_ed),
                answer=_ans,
                edit_message_text=_ed,
            )
            await customer_callback(SimpleNamespace(callback_query=q_go, effective_user=dave, effective_chat=chat91), ctx)
            assert len(xui_events["add"]) == 1
            assert xui_events["add"][0]["inbound_id"] == 202
            assert 29.9 <= xui_events["add"][0]["total_gb"] <= 30.1  # 30 GB carried over!
            assert xui_events["del"] == [("Global_eSIM_DAVE", 101)]  # old client cleaned up
            assert "vless://new-yas.tz.example" in edits[-1][0]

            updated_o = await db.get_order(oid_x)
            assert updated_o["xui_inbound_id"] == 202
            assert updated_o["xui_config_uri"] == "vless://new-yas.tz.example"

            # Immediate second switch attempt -> blocked by 24h cooldown
            answers.clear()
            await customer_callback(SimpleNamespace(callback_query=q_sw, effective_user=dave, effective_chat=chat91), ctx)
            assert any("24" in a for a in answers)
        finally:
            db.close()

    asyncio.run(go())


def test_customer_first_menu_layout():
    from app.keyboards import main_menu_kb
    from app.menu import reply_menu_kb

    kb = main_menu_kb("sw", is_admin=False, is_vendor=False, show_trial=False)
    top_cbs = [b.callback_data for b in kb.inline_keyboard[0]]
    assert top_cbs == ["m:shop"]
    all_cbs = [b.callback_data for row in kb.inline_keyboard for b in row]
    assert "m:services" in all_cbs and "m:wal" in all_cbs and "v:home" in all_cbs
    assert all_cbs.index("m:shop") < all_cbs.index("m:services") < all_cbs.index("v:home")

    rkb = reply_menu_kb("sw", is_admin=False)
    assert rkb.one_time_keyboard is not True


def test_ui_kit_capabilities_and_card():
    from app.ui_kit import format_section_card, get_service_capability

    xui_cap = get_service_capability("XUI")
    assert xui_cap.supports_usage is True
    assert xui_cap.supports_renew is True
    assert xui_cap.supports_switch is True

    unknown_cap = get_service_capability("NEW_FUTURE_SERVICE")
    assert unknown_cap.kind == "NEW_FUTURE_SERVICE"
    assert unknown_cap.supports_switch is False

    card = format_section_card("DukaBot", ["Line 1", "Line 2"], footer="Ready")
    assert "<b>DukaBot</b>" in card and "Line 1" in card and "Ready" in card


def test_uikit_syncs_with_product_types():
    from app.product_types import TYPES
    from app.ui_kit import get_service_capability

    for ptype, info in TYPES.items():
        cap = get_service_capability(ptype)
        assert cap.kind == ptype
        assert cap.label == info["label"]


def test_classify_order_bucket():
    from app.ui_kit import classify_order_bucket

    assert classify_order_bucket({"status": "PAID", "refunded_at": 123}) == "ignored"
    assert classify_order_bucket({"status": "PENDING"}) == "ignored"
    assert classify_order_bucket({"status": "PAID_NO_STOCK"}) == "waiting_stock"
    assert classify_order_bucket({"status": "PAID", "xui_client_email": "u@example.com"}) == "xui_active"
    assert classify_order_bucket({"status": "PAID", "fulfillment_mode": "MANUAL", "escrow_released": 0}) == "manual_active"
    assert classify_order_bucket({"status": "PAID", "fulfillment_mode": "MANUAL", "escrow_released": 1}) == "other_paid"
    assert classify_order_bucket({"status": "PAID"}) == "other_paid"


def test_format_supported_product_types():
    from app.ui_kit import format_supported_product_types

    rows = format_supported_product_types()
    by_type = {r["type"]: r for r in rows}
    assert "ESIM" in by_type and "XUI" in by_type and "SSH_FILE" in by_type
    assert by_type["XUI"]["renew"] is True
    assert by_type["MANUAL"]["resend"] is False


def test_summarize_order_counts():
    from app.ui_kit import summarize_order_counts

    sample = [
        {"status": "PAID"},
        {"status": "PAID", "refunded_at": 100},
        {"status": "PENDING"},
        {"status": "PAID_NO_STOCK"},
    ]
    res = summarize_order_counts(sample)
    assert res == {"total": 4, "paid": 1, "pending": 2}
    assert summarize_order_counts([]) == {"total": 0, "paid": 0, "pending": 0}


def test_account_text_includes_pending_count():
    import asyncio
    from types import SimpleNamespace
    from app.handlers.customer import _account_text

    class FakeDB:
        async def get_user_orders(self, uid, limit=200):
            return [
                {"status": "PAID", "order_code": "DK100"},
                {"status": "PENDING", "order_code": "DK101"},
            ]

        async def get_referral_stats(self, uid):
            return {"wallet_usdt": 12.5, "invited_count": 2, "earned_usdt": 1.5}

        async def get_user_reseller_discount(self, uid):
            return 0

        async def get_user_loyalty_status(self, uid):
            return {"enabled": False}

    u = SimpleNamespace(id=777, full_name="Amina")
    txt_sw = asyncio.run(_account_text(FakeDB(), u, "sw"))
    txt_en = asyncio.run(_account_text(FakeDB(), u, "en"))
    assert "Zinazosubiri" in txt_sw and "1" in txt_sw
    assert "Pending" in txt_en and "1" in txt_en


def test_format_order_button_label():
    from app.ui_kit import format_order_button_label

    lbl = format_order_button_label("✅", "DK900", "Global eSIM 10GB", "5.00 USDT")
    assert lbl.startswith("✅ #DK900 • Global eSIM 10GB")
    assert len(lbl) <= 60

    long_lbl = format_order_button_label("⏳", "DK901", "Very Long VPN Plan Name That Exceeds Limit", "15,000 TZS")
    assert len(long_lbl) == 60


def test_orders_list_kb_uses_uikit_label():
    from app.keyboards import orders_list_kb

    orders = [
        {
            "id": 42,
            "order_code": "DK420",
            "status": "PAID",
            "payment_method": "SELCOM_LIPA",
            "expected_amount": "3.00 USDT",
            "expected_amount_tzs": 7500,
            "product_name_snapshot": "VPN Unlimited Plan",
        }
    ]
    kb = orders_list_kb(orders, "sw")
    btn = kb.inline_keyboard[0][0]
    assert btn.callback_data == "o:v:42"
    assert "#DK420" in btn.text and "7,500 TZS" in btn.text
    assert len(btn.text) <= 60


def test_format_orders_header():
    from app.ui_kit import format_orders_header

    orders = [{"status": "PAID"}, {"status": "PENDING"}, {"status": "PENDING"}]
    out_sw = format_orders_header("<b>Oda</b>", orders, "sw")
    out_en = format_orders_header("<b>Orders</b>", orders, "en")
    assert "Zilizolipwa: 1" in out_sw and "Zinazosubiri: 2" in out_sw
    assert "Paid: 1" in out_en and "Pending: 2" in out_en


def test_format_product_types_line():
    from app.ui_kit import format_product_types_line

    line = format_product_types_line(" · ")
    assert "ESIM" in line and "XUI" in line and " · " in line


def test_support_screen_includes_services():
    from app.handlers.customer import _format_support_screen_text

    out_sw = _format_support_screen_text("<b>Msaada</b>", "sw")
    out_en = _format_support_screen_text("<b>Support</b>", "en")
    assert "Huduma:" in out_sw and "ESIM" in out_sw
    assert "Services:" in out_en and "XUI" in out_en


def test_account_text_uses_section_card():
    import asyncio
    from types import SimpleNamespace
    from app.handlers.customer import _account_text

    class FakeDB:
        async def get_user_orders(self, uid, limit=200):
            return [{"status": "PAID", "order_code": "DK500"}]

        async def get_referral_stats(self, uid):
            return {"wallet_usdt": 5.0, "invited_count": 1, "earned_usdt": 0.5}

        async def get_user_reseller_discount(self, uid):
            return 0

        async def get_user_loyalty_status(self, uid):
            return {"enabled": False}

    u = SimpleNamespace(id=888, full_name="Juma")
    out = asyncio.run(_account_text(FakeDB(), u, "sw"))
    assert "<b>👤 Akaunti Yangu</b>" in out and "<blockquote>" in out
