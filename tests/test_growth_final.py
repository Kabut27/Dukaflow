"""Tests for Broadcast Buy-Now CTA, Vendor-Scoped Coupons & Channel Click/Sales Analytics."""
from __future__ import annotations

import asyncio
from decimal import Decimal
from types import SimpleNamespace

import app.channel_board as ch_mod
from app.channel_board import build_channel_board, channel_callback, channel_tag_for
from app.database import CouponInvalidError, Database
from app.handlers.broadcast import _run_broadcast_task, broadcast_callback, handle_broadcast_input
from app.handlers.customer import start_cmd
from app.handlers.vendor import handle_vendor_input
from app.redeem import RedeemCrypto
from tests.helpers import FakeBot, make_settings


class _GrowthBot(FakeBot):
    def __init__(self) -> None:
        super().__init__()
        self.copies: list[dict] = []
        self.username = "dukabot_test"

    async def send_message(self, **kw):
        self.sent.append(kw)
        return SimpleNamespace(
            message_id=200 + len(self.sent),
            edit_text=lambda *a, **k: asyncio.sleep(0),
            delete=lambda *a, **k: asyncio.sleep(0),
        )

    async def copy_message(self, **kw):
        self.copies.append(kw)
        return SimpleNamespace(message_id=500 + len(self.copies))

    async def edit_message_text(self, **kw):
        self.sent.append(kw)
        return SimpleNamespace(message_id=kw.get("message_id", 1))

    async def delete_message(self, **kw):
        return True


def test_broadcast_buy_now_cta_button(tmp_path):
    async def go():
        db = Database(str(tmp_path / "bc_cta.db"), RedeemCrypto("a" * 48))
        await db.upsert_user(1, "owner", "Owner")
        await db.upsert_user(10, "u10", "Buyer1")
        await db.upsert_user(11, "u11", "Buyer2")
        pid = await db.add_product("Vodacom 50GB", "Vodacom 50GB", "d", "d", "4.00", category="VPN", product_type="XUI")
        settings = make_settings(admin_ids=(1,))
        bot = _GrowthBot()

        replies: list[dict] = []
        msg = SimpleNamespace(
            chat_id=1, message_id=77, text="🔥 Ofa Mpya ya Vodacom!",
            chat=SimpleNamespace(id=1, type="private"),
            reply_text=lambda text="", **k: asyncio.sleep(0, result=replies.append({"text": text, **k})),
        )
        ctx = SimpleNamespace(
            user_data={"broadcast_state": {"step": "compose", "segment": "ALL"}},
            bot=bot,
            application=SimpleNamespace(bot_data={"db": db, "settings": settings}),
        )
        owner = SimpleNamespace(id=1, username="owner", full_name="Owner")
        await handle_broadcast_input(SimpleNamespace(effective_user=owner, effective_message=msg), ctx)
        assert ctx.user_data["broadcast_state"]["step"] == "confirm"
        assert any("bc:btn_pick" in str(b.callback_data) for row in replies[-1]["reply_markup"].inline_keyboard for b in row)

        edits: list[str] = []
        q_btn = SimpleNamespace(
            data=f"bc:btn:{pid}",
            message=SimpleNamespace(chat_id=1, message_id=88, chat=SimpleNamespace(id=1, type="private")),
            answer=lambda *a, **k: asyncio.sleep(0),
            edit_message_text=lambda text="", **k: asyncio.sleep(0, result=edits.append(text)),
        )
        await broadcast_callback(SimpleNamespace(callback_query=q_btn, effective_user=owner), ctx)
        assert ctx.user_data["broadcast_state"]["cta_target"] == str(pid)
        assert "Vodacom 50GB" in ctx.user_data["broadcast_state"]["cta_label"]

        bc_rt = {"running": True, "lock": asyncio.Lock()}
        await _run_broadcast_task(
            bot=bot, db=db, settings=settings, actor=owner, segment="ALL",
            from_chat_id=1, src_message_id=77, status_chat_id=1, status_message_id=88,
            bc_state=bc_rt,
            cta_target=str(pid),
            cta_label=ctx.user_data["broadcast_state"]["cta_label"],
        )
        assert len(bot.copies) >= 2
        for cp in bot.copies:
            kb = cp.get("reply_markup")
            assert kb is not None
            assert kb.inline_keyboard[0][0].callback_data == f"p:v:{pid}"
        db.close()

    asyncio.run(go())


def test_vendor_scoped_coupons_isolation_and_checkout(tmp_path):
    async def go():
        db = Database(str(tmp_path / "vnd_cp.db"), RedeemCrypto("b" * 48))
        await db.upsert_user(10, "buyer", "Buyer")
        await db.upsert_user(20, "vendA", "Vendor A")
        await db.upsert_user(30, "vendB", "Vendor B")
        settings = make_settings(admin_ids=(1,))
        bot = _GrowthBot()

        for uid_v, sname in ((20, "Shop A"), (30, "Shop B")):
            m_ap = SimpleNamespace(
                chat_id=uid_v, text=f"{sname} | VPN | Best VPN | M-Pesa 07550000{uid_v}",
                caption=None, document=None, photo=None,
                chat=SimpleNamespace(id=uid_v, type="private"),
                reply_text=lambda *a, **k: asyncio.sleep(0),
            )
            ctx_ap = SimpleNamespace(
                user_data={"await": {"type": "vnd_apply"}},
                bot=bot,
                application=SimpleNamespace(bot_data={"db": db, "settings": settings}),
            )
            await handle_vendor_input(
                SimpleNamespace(
                    effective_user=SimpleNamespace(id=uid_v, username=f"v{uid_v}", full_name=sname),
                    effective_message=m_ap,
                    effective_chat=SimpleNamespace(id=uid_v, type="private"),
                ),
                ctx_ap,
                {"type": "vnd_apply"},
            )

        va = await db.get_vendor_by_user(20)
        vb = await db.get_vendor_by_user(30)
        assert va is not None and vb is not None
        va_id, vb_id = int(va["id"]), int(vb["id"])
        db._conn.execute("UPDATE vendors SET status = 'ACTIVE' WHERE id IN (?, ?)", (va_id, vb_id))
        db._conn.commit()

        p_va = await db.add_product("Shop A Plan", "Shop A Plan", "d", "d", "10.00", category="VPN", product_type="CODE")
        p_vb = await db.add_product("Shop B Plan", "Shop B Plan", "d", "d", "10.00", category="VPN", product_type="CODE")
        db._conn.execute("UPDATE products SET vendor_id = ?, approval_status = 'APPROVED' WHERE id = ?", (va_id, p_va))
        db._conn.execute("UPDATE products SET vendor_id = ?, approval_status = 'APPROVED' WHERE id = ?", (vb_id, p_vb))
        db._conn.commit()
        await db.add_qr_texts_bulk(p_va, ["CODE-A1", "CODE-A2"], added_by=20)
        await db.add_qr_texts_bulk(p_vb, ["CODE-B1"], added_by=30)

        replies_v: list[str] = []
        ctx_v = SimpleNamespace(
            user_data={"await": {"type": "vnd_cp_add", "vendor_id": va_id}},
            bot=bot,
            application=SimpleNamespace(bot_data={"db": db, "settings": settings}),
        )
        msg_v = SimpleNamespace(
            chat_id=20, text="SHOPA20 | PERCENT | 20 | 10 | 7", caption=None, document=None, photo=None,
            chat=SimpleNamespace(id=20, type="private"),
            reply_text=lambda text="", **k: asyncio.sleep(0, result=replies_v.append(text)),
        )
        await handle_vendor_input(
            SimpleNamespace(
                effective_user=SimpleNamespace(id=20, username="vendA", full_name="Vendor A"),
                effective_message=msg_v,
                effective_chat=SimpleNamespace(id=20, type="private"),
            ),
            ctx_v,
            {"type": "vnd_cp_add", "vendor_id": va_id},
        )
        assert any("SHOPA20" in r for r in replies_v)
        assert await db.vendor_has_active_coupons(va_id) is True
        assert await db.vendor_has_active_coupons(vb_id) is False

        await db.create_coupon("MAIN10", "PERCENT", Decimal("10"))

        info_ok, st_ok = await db.validate_coupon("SHOPA20", "10.00", user_id=10, product_vendor_id=va_id)
        assert st_ok == "ok" and info_ok["final_price_usdt"] == "8.00"
        assert (await db.validate_coupon("SHOPA20", "10.00", user_id=10, product_vendor_id=None))[1] == "invalid"
        assert (await db.validate_coupon("SHOPA20", "10.00", user_id=10, product_vendor_id=vb_id))[1] == "invalid"
        assert (await db.validate_coupon("MAIN10", "10.00", user_id=10, product_vendor_id=va_id))[1] == "invalid"

        await db.adjust_wallet(10, Decimal("20.00"), "ADMIN", "seed")
        w_res = await db.purchase_with_wallet_atomic(10, 10, p_va, coupon_code="SHOPA20")
        assert w_res["ok"] is True and w_res["order"]["expected_amount"] == "8.00"

        try:
            await db.create_order(10, 10, p_vb, "SELCOM_LIPA", 60, coupon_code="SHOPA20")
            assert False, "Expected CouponInvalidError for cross-vendor coupon"
        except CouponInvalidError:
            pass
        db.close()

    asyncio.run(go())


def test_channel_analytics_clicks_attribution_and_stats_ui(tmp_path):
    async def go():
        db = Database(str(tmp_path / "ch_an.db"), RedeemCrypto("c" * 48))
        settings = make_settings(admin_ids=(1,))
        bot = _GrowthBot()
        pid = await db.add_product("TZ 30D", "TZ 30D", "d", "d", "5.00", product_type="XUI")

        ch1 = "@tz_vpn_channel"
        tag1 = channel_tag_for(ch1)
        if hasattr(ch_mod, "save_bound_channels"):
            await ch_mod.save_bound_channels(db, [{"chat_id": ch1, "msg_id": 0, "lang": "sw", "show_tzs": True, "scope": "ALL"}])

        _txt, kb = await build_channel_board(db, settings, "dukabot_test", ch_tag=tag1)
        urls = [b.url for row in kb.inline_keyboard for b in row if getattr(b, "url", None)]
        assert any(f"start=p_{pid}_c_{tag1}" in u for u in urls)
        assert any(f"start=shop_c_{tag1}" in u for u in urls)

        ctx_u = SimpleNamespace(
            args=[f"p_{pid}_c_{tag1}"], user_data={}, bot=bot,
            application=SimpleNamespace(bot_data={"db": db, "settings": settings, "verifier": None}),
        )
        msg_u = SimpleNamespace(
            chat_id=55, message_id=1, text=f"/start p_{pid}_c_{tag1}",
            chat=SimpleNamespace(id=55, type="private"),
            delete=lambda: asyncio.sleep(0),
        )
        await start_cmd(
            SimpleNamespace(
                effective_user=SimpleNamespace(id=55, username="newguy", full_name="New Guy"),
                effective_message=msg_u,
                effective_chat=SimpleNamespace(id=55, type="private"),
            ),
            ctx_u,
        )

        await db.adjust_wallet(55, Decimal("10.00"), "ADMIN", "seed")
        w_res = await db.purchase_with_wallet_atomic(55, 55, pid)
        assert w_res["ok"] is True

        stats = await db.get_channel_analytics(days=30)
        assert len(stats) == 1
        assert stats[0]["channel_tag"] == tag1
        assert stats[0]["clicks_total"] == 1 and stats[0]["new_users"] == 1
        assert stats[0]["paid_orders"] == 1 and stats[0]["rev_usdt"] == 5.0

        edits_s: list[str] = []
        q_st = SimpleNamespace(
            data="cb:stats",
            message=SimpleNamespace(chat_id=1, message_id=10, chat=SimpleNamespace(id=1, type="private")),
            answer=lambda *a, **k: asyncio.sleep(0),
            edit_message_text=lambda text="", **k: asyncio.sleep(0, result=edits_s.append(text)),
        )
        ctx_o = SimpleNamespace(user_data={}, bot=bot, application=SimpleNamespace(bot_data={"db": db, "settings": settings}))
        await channel_callback(
            SimpleNamespace(callback_query=q_st, effective_user=SimpleNamespace(id=1, username="own", full_name="Owner")),
            ctx_o,
        )
        assert edits_s and (ch1 in edits_s[-1] or tag1 in edits_s[-1]) and "$5.00" in edits_s[-1]
        db.close()

    asyncio.run(go())
