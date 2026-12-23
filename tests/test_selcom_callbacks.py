"""Button flows: customer picks Selcom, taps 'send screenshot'; admin approves / rejects."""
from types import SimpleNamespace

from tests.helpers import FakeBinance, make_db, make_settings, run, seed
from tests.test_selcom import SBot
import app.keyboards as _K
from app.handlers.admin import admin_callback
from app.handlers.customer import customer_callback
from app.handlers.states import get_await
from app.selcom import notify_admins_proof
from app.verifier import PaymentVerifier


# Where python-telegram-bot is not installed (conftest stubs) the keyboard classes are inert: give them just
# enough behaviour to read the buttons back. With the real library this block does nothing.
if not hasattr(_K.InlineKeyboardMarkup([]), "inline_keyboard"):

    class _Btn:
        def __init__(self, text=None, callback_data=None, **kw):
            self.text, self.callback_data = text, callback_data

    class _Markup:
        def __init__(self, rows):
            self.inline_keyboard = rows

    _K.InlineKeyboardButton, _K.InlineKeyboardMarkup = _Btn, _Markup
    import app.button_style as _BS

    _BS.InlineKeyboardButton = _Btn      # make_button() (featured product) builds buttons through this module


class Query:
    def __init__(self, data, chat_id=10, message_id=50):
        self.data = data
        self.message = SimpleNamespace(chat_id=chat_id, message_id=message_id, chat=SimpleNamespace(type="private"))
        self.answers, self.edits = [], []

    async def answer(self, text=None, show_alert=False, **kw):
        self.answers.append((text, show_alert))

    async def edit_message_text(self, text=None, **kw):
        self.edits.append({"text": text, **kw})

    async def edit_message_reply_markup(self, **kw):
        self.edits.append(kw)


def _ctx(db, settings, bot):
    v = PaymentVerifier(db=db, binance=FakeBinance(), settings=settings)
    return SimpleNamespace(
        user_data={}, bot=bot, application=SimpleNamespace(bot_data={"db": db, "settings": settings, "verifier": v})
    )


def _upd(user_id, query, name="Buyer"):
    return SimpleNamespace(
        callback_query=query,
        effective_user=SimpleNamespace(id=user_id, username="buyer", full_name=name),
        effective_chat=SimpleNamespace(id=user_id, type="private"),
    )


SETTINGS = dict(admin_ids=(1, 2), selcom_lipa_number="70001264")


def test_customer_picks_selcom_sees_lipa_number_and_buttons():
    async def go():
        db = make_db()
        pid = await seed(db, 3, price="10.00")
        bot = SBot()
        ctx = _ctx(db, make_settings(**SETTINGS), bot)
        q = Query(f"o:new:{pid}:SELCOM_LIPA")
        await customer_callback(_upd(10, q), ctx)
        order = (await db.get_user_orders(10))[0]
        assert order["payment_method"] == "SELCOM_LIPA" and order["expected_amount_tzs"] == 27000
        assert order["payment_message_id"] == 50
        text = q.edits[-1]["text"]
        assert "<code>70001264</code>" in text and "27,000" in text and "TZS" in text
        btn_texts = " ".join(b.text for row in q.edits[-1]["reply_markup"].inline_keyboard for b in row)
        for network in ("M-Pesa", "Mixx by Yas", "Airtel Money", "Halopesa"):
            assert network in btn_texts
        assert "TIPS" not in btn_texts
        buttons = [b.callback_data for row in q.edits[-1]["reply_markup"].inline_keyboard for b in row]
        assert f"o:prf:{order['id']}" not in buttons and f"o:can:{order['id']}" in buttons
        q_net = Query(f"o:net:{order['id']}:mpesa")
        await customer_callback(_upd(10, q_net), ctx)
        net_buttons = [b.callback_data for row in q_net.edits[-1]["reply_markup"].inline_keyboard for b in row]
        assert f"o:prf:{order['id']}" in net_buttons
        assert not any(b.startswith("o:chk:") for b in buttons)        # no Binance "verify" for a manual payment
        assert f"o:qr:{order['id']}" not in buttons                    # no QR uploaded by the admin yet
    run(go())


def test_qr_button_appears_after_admin_uploaded_it_and_sends_that_photo():
    async def go():
        db = make_db()
        pid = await seed(db, 3)
        await db.set_setting("selcom_qr_file_id", "QRFILE")
        bot = SBot()
        ctx = _ctx(db, make_settings(**SETTINGS), bot)
        q = Query(f"o:new:{pid}:SELCOM_LIPA")
        await customer_callback(_upd(10, q), ctx)
        order = (await db.get_user_orders(10))[0]
        buttons = [b.callback_data for row in q.edits[-1]["reply_markup"].inline_keyboard for b in row]
        assert f"o:qr:{order['id']}" in buttons
        await customer_callback(_upd(10, Query(f"o:qr:{order['id']}")), ctx)
        assert bot.photos[-1]["photo"] == "QRFILE" and "70001264" in bot.photos[-1]["caption"]
    run(go())


def test_proof_button_sets_state_and_respects_awaiting_limit():
    async def go():
        db = make_db()
        pid = await seed(db, 6)
        bot = SBot()
        settings = make_settings(**SETTINGS)
        ctx = _ctx(db, settings, bot)
        await db.upsert_user(10, "buyer", "Buyer")
        o = await db.create_order(10, 10, pid, "SELCOM_LIPA", 60)
        q = Query(f"o:prf:{o['id']}")
        await customer_callback(_upd(10, q), ctx)
        st = get_await(ctx)
        assert st and st["type"] == "payment_proof" and st["order_id"] == o["id"]
        assert bot.sent and "TZS" in bot.sent[-1]["text"]
        # two orders already waiting -> the button is refused with an alert
        for i in range(2):
            x = await db.create_order(10, 10, pid, "SELCOM_LIPA", 60, max_awaiting=99)
            await db.submit_payment_proof(x["id"], 10, f"p{i}", 2)
        o3 = await db.create_order(10, 10, pid, "SELCOM_LIPA", 60, max_awaiting=99)
        ctx2 = _ctx(db, settings, SBot())
        q2 = Query(f"o:prf:{o3['id']}")
        await customer_callback(_upd(10, q2), ctx2)
        assert q2.answers[-1][1] is True and get_await(ctx2) is None
    run(go())


def test_new_selcom_order_refused_while_two_wait_for_admin():
    async def go():
        db = make_db()
        pid = await seed(db, 6)
        settings = make_settings(**SETTINGS)
        await db.upsert_user(10, "buyer", "Buyer")
        for i in range(2):
            x = await db.create_order(10, 10, pid, "SELCOM_LIPA", 60, max_awaiting=99)
            await db.submit_payment_proof(x["id"], 10, f"p{i}", 2)
        q = Query(f"o:new:{pid}:SELCOM_LIPA")
        await customer_callback(_upd(10, q), _ctx(db, settings, SBot()))
        assert q.answers[-1][1] is True                     # alert shown, no new order
        assert len(await db.get_user_orders(10)) == 2
    run(go())


async def _setup_waiting(db, pid, bot, settings):
    o = await db.create_order(10, 10, pid, "SELCOM_LIPA", 60)
    await db.submit_payment_proof(o["id"], 10, "proof", 2)
    await notify_admins_proof(bot, db, settings, await db.get_order(o["id"]))
    return o


def test_admin_approve_button_delivers_once_and_closes_all_copies():
    async def go():
        db = make_db()
        pid = await seed(db, 3)
        bot = SBot()
        settings = make_settings(**SETTINGS)
        ctx = _ctx(db, settings, bot)
        o = await _setup_waiting(db, pid, bot, settings)
        admin = SimpleNamespace(id=1, username="boss", full_name="Boss")
        upd = SimpleNamespace(callback_query=Query(f"a:man:ok:{o['id']}", chat_id=1), effective_user=admin,
                              effective_chat=SimpleNamespace(id=1, type="private"))
        await admin_callback(upd, ctx)
        row = await db.get_order(o["id"])
        assert row["status"] == "PAID" and row["reviewed_by"] == 1 and row["delivered_at"]
        assert [p for p in bot.photos if p["chat_id"] == 10]            # eSIM delivered to the customer
        assert {c["chat_id"] for c in bot.captions} == {1, 2}
        assert "APPROVED" in bot.captions[0]["caption"] and "@boss" in bot.captions[0]["caption"]
        assert all(c["reply_markup"] is None for c in bot.captions)
        # admin 2 taps Approve on his own (old) copy: nothing is delivered twice
        stock_before = await db.count_available_stock(pid)
        sold_msgs = len([p for p in bot.photos if p["chat_id"] == 10])
        upd2 = SimpleNamespace(callback_query=Query(f"a:man:ok:{o['id']}", chat_id=2),
                               effective_user=SimpleNamespace(id=2, username="b2", full_name="B2"),
                               effective_chat=SimpleNamespace(id=2, type="private"))
        await admin_callback(upd2, ctx)
        assert await db.count_available_stock(pid) == stock_before
        assert len([p for p in bot.photos if p["chat_id"] == 10]) == sold_msgs
    run(go())


def test_admin_reject_button():
    async def go():
        db = make_db()
        pid = await seed(db, 3)
        bot = SBot()
        settings = make_settings(**SETTINGS)
        ctx = _ctx(db, settings, bot)
        o = await _setup_waiting(db, pid, bot, settings)
        upd_menu = SimpleNamespace(callback_query=Query(f"a:man:no:{o['id']}", chat_id=1),
                                   effective_user=SimpleNamespace(id=2, username="b2", full_name="B2"),
                                   effective_chat=SimpleNamespace(id=2, type="private"))
        await admin_callback(upd_menu, ctx)
        upd = SimpleNamespace(callback_query=Query(f"a:man:rj:{o['id']}:unpaid", chat_id=1),
                              effective_user=SimpleNamespace(id=2, username="b2", full_name="B2"),
                              effective_chat=SimpleNamespace(id=2, type="private"))
        await admin_callback(upd, ctx)
        assert (await db.get_order(o["id"]))["status"] == "REJECTED"
        assert any(m["chat_id"] == 10 for m in bot.sent)                # customer informed
        assert "REJECTED" in bot.captions[0]["caption"]
        assert await db.count_available_stock(pid) == 3                 # no eSIM taken
    run(go())


def test_non_admin_cannot_press_approve():
    async def go():
        db = make_db()
        pid = await seed(db, 3)
        bot = SBot()
        settings = make_settings(**SETTINGS)
        o = await _setup_waiting(db, pid, bot, settings)
        q = Query(f"a:man:ok:{o['id']}", chat_id=10)
        await admin_callback(_upd(10, q), _ctx(db, settings, bot))
        assert (await db.get_order(o["id"]))["status"] == "AWAITING_APPROVAL"
        assert q.answers[-1][1] is True
    run(go())


def test_queue_lists_manual_approvals_and_review_button_resends_proof():
    async def go():
        db = make_db()
        pid = await seed(db, 3)
        bot = SBot()
        settings = make_settings(**SETTINGS)
        ctx = _ctx(db, settings, bot)
        o = await _setup_waiting(db, pid, bot, settings)
        admin = SimpleNamespace(id=1, username="boss", full_name="Boss")
        q = Query("a:pend", chat_id=1)
        await admin_callback(SimpleNamespace(callback_query=q, effective_user=admin,
                                             effective_chat=SimpleNamespace(id=1, type="private")), ctx)
        text = q.edits[-1]["text"]
        assert "Manual Approvals" in text and o["order_code"] in text and "TZS" in text
        buttons = [b.callback_data for row in q.edits[-1]["reply_markup"].inline_keyboard for b in row]
        assert f"a:man:v:{o['id']}" in buttons
        before = len(bot.photos)
        await admin_callback(SimpleNamespace(callback_query=Query(f"a:man:v:{o['id']}", chat_id=1), effective_user=admin,
                                             effective_chat=SimpleNamespace(id=1, type="private")), ctx)
        assert len(bot.photos) == before + 1 and bot.photos[-1]["chat_id"] == 1
        assert "a:man:ok:" in str(bot.photos[-1]["reply_markup"].inline_keyboard[0][0].callback_data)
    run(go())


def test_shop_list_and_featured_toggle_buttons_work():
    async def go():
        db = make_db()
        pid = await seed(db, 3)
        bot = SBot()
        settings = make_settings(**SETTINGS)
        ctx = _ctx(db, settings, bot)
        # admin taps "Featured on/off"
        admin = SimpleNamespace(id=1, username="boss", full_name="Boss")
        q = Query(f"a:p:ft:{pid}", chat_id=1)
        await admin_callback(SimpleNamespace(callback_query=q, effective_user=admin,
                                             effective_chat=SimpleNamespace(id=1, type="private")), ctx)
        assert await db.get_featured_product_id() == pid and q.answers[-1][1] is True
        # customer opens the shop: the list renders (featured id is passed through)
        q2 = Query("m:shop")
        await customer_callback(_upd(10, q2), ctx)
        rows = q2.edits[-1]["reply_markup"].inline_keyboard
        assert any(b.callback_data == f"p:v:{pid}" for row in rows for b in row)
        # tapping it again removes the highlight
        await admin_callback(SimpleNamespace(callback_query=Query(f"a:p:ft:{pid}", chat_id=1), effective_user=admin,
                                             effective_chat=SimpleNamespace(id=1, type="private")), ctx)
        assert await db.get_featured_product_id() is None
    run(go())
