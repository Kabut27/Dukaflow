"""Routing tests: customer Selcom payment SMS (no screenshots) vs. admin QR uploads."""
from types import SimpleNamespace

from tests.helpers import FakeBinance, make_db, make_settings, run, seed
from tests.test_selcom import SBot
from app.handlers.inputs import input_router
from app.handlers.states import get_await, set_await
from app.verifier import PaymentVerifier


class Msg:
    def __init__(self, photo=False, text=None):
        self.photo = [SimpleNamespace(file_id="PHOTO_ID", file_unique_id="UNIQ")] if photo else []
        self.text, self.caption, self.document = text, None, None
        self.replies = []

    async def reply_text(self, text, **kw):
        self.replies.append(text)

    async def delete(self):
        pass


def _ctx(db, settings, bot, user_data=None):
    v = PaymentVerifier(db=db, binance=FakeBinance(), settings=settings)
    return SimpleNamespace(
        user_data=user_data if user_data is not None else {},
        bot=bot,
        application=SimpleNamespace(bot_data={"db": db, "settings": settings, "verifier": v}),
    )


def _update(user_id, msg):
    return SimpleNamespace(
        effective_user=SimpleNamespace(id=user_id, username="cust", full_name="Cust Omer"),
        effective_message=msg,
        effective_chat=SimpleNamespace(id=user_id, type="private"),
    )


def test_customer_payment_sms_goes_to_customer_flow_and_reaches_all_admins():
    async def go():
        db = make_db()
        pid = await seed(db, 3)
        settings = make_settings(admin_ids=(1, 2), selcom_lipa_number="70001264")
        o = await db.create_order(10, 10, pid, "SELCOM_LIPA", 60)
        bot = SBot()
        ctx = _ctx(db, settings, bot)
        set_await(ctx, "payment_proof", order_id=o["id"])

        sms_text = (
            "Selcom Pay\n"
            "EMMANUEL FAUSTIN KIHWELE\n"
            "Merchant# 70001264\n"
            "TZS 10,800.00\n"
            "TransID 503-DKPEQ3L624\n"
            "Ref 1991381817\n"
            "Channel TanQR (M-Pesa)\n"
            "Payer CHARLES KIHWELE (0763***0211)\n"
            "25/11/2026 8:58:26 PM"
        )
        await input_router(_update(10, Msg(text=sms_text)), ctx)

        row = await db.get_order(o["id"])
        assert row["status"] == "AWAITING_APPROVAL"
        assert "503-DKPEQ3L624" in (row["customer_sms_text"] or "")
        assert get_await(ctx) is None                                   # state cleared
        admin_msgs = [m for m in bot.sent if m["chat_id"] in (1, 2)]
        assert {m["chat_id"] for m in admin_msgs} == {1, 2}             # both admins got the SMS proof
        assert "#" + o["order_code"] in admin_msgs[0]["text"] and "10,800" in admin_msgs[0]["text"]
        assert any(m["chat_id"] == 10 for m in bot.sent)                # customer was told it was received

        # a second message after state is cleared is ignored
        before = len(bot.sent)
        await input_router(_update(10, Msg(text=sms_text)), ctx)
        assert len(bot.sent) == before
    run(go())


def test_photo_or_junk_text_while_waiting_for_payment_sms_is_rejected():
    async def go():
        db = make_db()
        pid = await seed(db)
        o = await db.create_order(10, 10, pid, "SELCOM_LIPA", 60)
        bot = SBot()
        ctx = _ctx(db, make_settings(selcom_lipa_number="70001264"), bot)
        set_await(ctx, "payment_proof", order_id=o["id"])

        # Screenshot/photo must be rejected and state kept waiting
        await input_router(_update(10, Msg(photo=True)), ctx)
        assert get_await(ctx) is not None
        assert (await db.get_order(o["id"]))["status"] == "PENDING"
        last_reply = bot.sent[-1]["text"].lower()
        assert "sms" in last_reply or "meseji" in last_reply

        # Short non-payment text ("nimelipa") must also be rejected
        await input_router(_update(10, Msg(text="nimelipa")), ctx)
        assert get_await(ctx) is not None
        assert (await db.get_order(o["id"]))["status"] == "PENDING"
    run(go())


def test_admin_stock_upload_photo_is_not_taken_as_a_receipt():
    async def go():
        db = make_db()
        pid = await seed(db, 1)
        settings = make_settings(admin_ids=(1,), selcom_lipa_number="70001264")
        bot = SBot()
        ctx = _ctx(db, settings, bot, {"admin_state": {"action": "upload_qr", "product_id": pid}})
        before = await db.count_available_stock(pid)
        msg = Msg(photo=True)
        await input_router(_update(1, msg), ctx)
        assert await db.count_available_stock(pid) == before + 1        # stock upload still works
        assert not bot.photos
    run(go())


def test_admin_can_upload_selcom_qr_and_customer_sees_setting():
    async def go():
        db = make_db()
        settings = make_settings(admin_ids=(1,), selcom_lipa_number="70001264")
        ctx = _ctx(db, settings, SBot(), {"admin_state": {"action": "upload_selcom_qr"}})
        await input_router(_update(1, Msg(photo=True)), ctx)
        assert await db.get_setting("selcom_qr_file_id") == "PHOTO_ID"
        assert "admin_state" not in ctx.user_data
        ctx.user_data["admin_state"] = {"action": "upload_selcom_qr"}
        await input_router(_update(1, Msg(text="-")), ctx)
        assert await db.get_setting("selcom_qr_file_id") == ""
    run(go())


def test_admin_rate_and_product_tzs_price_inputs():
    async def go():
        db = make_db()
        pid = await seed(db)
        settings = make_settings(admin_ids=(1,), selcom_lipa_number="70001264")
        ctx = _ctx(db, settings, SBot(), {"admin_state": {"action": "edit_rate"}})
        await input_router(_update(1, Msg(text="2,650")), ctx)
        assert await db.get_tzs_rate(2700) == 2650
        ctx.user_data["admin_state"] = {"action": "edit_rate"}
        m = Msg(text="abc")
        await input_router(_update(1, m), ctx)
        assert await db.get_tzs_rate(2700) == 2650 and "admin_state" in ctx.user_data   # rejected, still waiting
        ctx.user_data["admin_state"] = {"action": "edit_tzs_price", "product_id": pid}
        await input_router(_update(1, Msg(text="9000")), ctx)
        assert await db.get_product_tzs_price(pid) == 9000
    run(go())
