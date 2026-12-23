from types import SimpleNamespace
from app.country_lock import (
    COUNTRY_NAMES, format_country_lock_label, normalize_phone, normalize_prefixes,
    parse_country_lock, phone_matches_prefixes, short_country_lock_badge, toggle_country_code,
)
from app.handlers.customer import customer_callback
from app.handlers.inputs import input_router
from app.handlers.states import get_await
from app.verifier import PaymentVerifier
from tests.helpers import FakeBinance, make_db, make_settings, run, seed
from tests.test_selcom import SBot
from tests.test_selcom_callbacks import Query, _upd

class ContactMsg:
    def __init__(self, text=None, contact=None):
        self.text, self.caption, self.photo, self.document, self.contact, self.replies = text, None, [], None, contact, []
    async def reply_text(self, text, **kw): self.replies.append(text)
    async def delete(self): pass

def _ctx(db, settings, bot):
    v = PaymentVerifier(db=db, binance=FakeBinance(), settings=settings)
    return SimpleNamespace(user_data={}, bot=bot, application=SimpleNamespace(bot_data={"db": db, "settings": settings, "verifier": v}))

def _mupd(uid, msg):
    return SimpleNamespace(effective_user=SimpleNamespace(id=uid, username="u", full_name="U"), effective_message=msg, effective_chat=SimpleNamespace(id=uid, type="private"))

def test_all_countries_aliases_toggle_and_rules():
    assert len(COUNTRY_NAMES) >= 180
    assert normalize_phone("255754123456") == "+255754123456"
    assert normalize_prefixes("Germany, UAE, South Africa") == "+49,+971,+27"
    assert normalize_prefixes("except India, Nigeria") == "!+91,+234"
    assert normalize_prefixes("bila tz, ke") == "!+255,+254"
    assert parse_country_lock("!+255,+254") == ("block", ["+255", "+254"])
    # Toggle multi-country add/remove
    r = toggle_country_code("", "+255", "a")
    r = toggle_country_code(r, "+49", "a")
    assert r == "+255,+49"
    assert toggle_country_code(r, "+255", "a") == "+49"
    assert toggle_country_code("", "+255", "b") == "!+255"
    assert toggle_country_code("!+255", "+255", "b") == ""
    assert phone_matches_prefixes("+255712000111", "+255") and not phone_matches_prefixes("+254712000111", "+255")
    assert not phone_matches_prefixes("+255712000111", "!+255") and phone_matches_prefixes("+254712000111", "!+255")
    assert "Except" in format_country_lock_label("!+255", "en") and "Except" in short_country_lock_badge("!+255")

def test_allow_tz_and_except_tz_checkout_flows():
    async def go():
        db = make_db()
        p_tz = await seed(db, 3, price="5.00")
        await db.set_product_country_lock(p_tz, "+255")
        settings = make_settings(admin_ids=(1,), selcom_lipa_number="70001264")
        bot = SBot(); ctx = _ctx(db, settings, bot)
        await customer_callback(_upd(10, Query(f"o:new:{p_tz}:SELCOM_LIPA")), ctx)
        assert get_await(ctx)["type"] == "verify_phone" and len(await db.get_user_orders(10)) == 0
        await input_router(_mupd(10, ContactMsg(contact=SimpleNamespace(phone_number="+255712999999", user_id=999))), ctx)
        assert await db.get_user_verified_phone(10) == ""
        await input_router(_mupd(10, ContactMsg(contact=SimpleNamespace(phone_number="255754111222", user_id=10))), ctx)
        assert await db.get_user_verified_phone(10) == "+255754111222" and len(await db.get_user_orders(10)) == 1
        # Second product on a clean DB -> Except Tanzania (!+255) blocks +255, allows +254
        db2 = make_db()
        p_no_tz = await seed(db2, 3, price="5.00")
        await db2.set_product_country_lock(p_no_tz, "!+255")
        await db2.upsert_user(10, "tz", "TZ User")
        await db2.set_user_verified_phone(10, "+255754111222")
        ctx_tz2 = _ctx(db2, settings, SBot())
        q_blk = Query(f"o:new:{p_no_tz}:SELCOM_LIPA")
        await customer_callback(_upd(10, q_blk), ctx_tz2)
        assert q_blk.answers and q_blk.answers[-1][1] is True
        assert len(await db2.get_user_orders(10)) == 0
        ctx_ke = _ctx(db2, settings, SBot())
        await customer_callback(_upd(20, Query(f"o:new:{p_no_tz}:SELCOM_LIPA")), ctx_ke)
        await input_router(_mupd(20, ContactMsg(contact=SimpleNamespace(phone_number="+254712345678", user_id=20))), ctx_ke)
        assert await db2.get_user_verified_phone(20) == "+254712345678"
        assert len(await db2.get_user_orders(20)) == 1
    run(go())


def test_redeem_code_enforces_product_country_lock_without_burning_code():
    from app.handlers.redeem_customer import process_redeem

    async def go():
        db = make_db()
        pid = await seed(db, 2, price="5.00")
        await db.set_product_country_lock(pid, "+255")
        row = db._conn.execute("SELECT id FROM qr_stock WHERE product_id = ? LIMIT 1", (pid,)).fetchone()
        assert row is not None
        code = await db.get_redeem_code_plain(row["id"]) or await db.regenerate_redeem_code(row["id"])
        assert code
        settings = make_settings(admin_ids=(1,), selcom_lipa_number="70001264")

        # 1) Unverified user tries to redeem -> prompted for contact, code NOT burned
        bot = SBot(); ctx = _ctx(db, settings, bot)
        await process_redeem(_mupd(70, ContactMsg(text=code)), ctx, code)
        assert get_await(ctx)["type"] == "verify_phone" and get_await(ctx)["pending_action"] == "redeem"
        assert len(await db.get_user_orders(70)) == 0
        # 2) User shares Kenyan number (+254) -> blocked, code STILL unburned
        await input_router(_mupd(70, ContactMsg(contact=SimpleNamespace(phone_number="+254712000111", user_id=70))), ctx)
        assert len(await db.get_user_orders(70)) == 0

        # 3) Tanzanian user (+255) tries SAME code -> verifies & receives eSIM automatically!
        bot2 = SBot(); ctx2 = _ctx(db, settings, bot2)
        await process_redeem(_mupd(71, ContactMsg(text=code)), ctx2, code)
        assert get_await(ctx2)["type"] == "verify_phone"
        await input_router(_mupd(71, ContactMsg(contact=SimpleNamespace(phone_number="+255754999888", user_id=71))), ctx2)
        assert len(await db.get_user_orders(71)) == 1
        assert (await db.get_user_orders(71))[0]["status"] == "PAID"

    run(go())


def test_promo_code_and_bulk_product_country_lock():
    from decimal import Decimal
    from app.handlers.states import set_await

    async def go():
        db = make_db()
        pid = await seed(db, 3, price="10.00")
        cid = await db.create_coupon("TZONLY20", "PERCENT", Decimal("20"))
        await db.set_coupon_country_lock(cid, "+255")
        settings = make_settings(admin_ids=(1,), selcom_lipa_number="70001264")

        # 1) Unverified user enters TZONLY20 -> prompted for contact
        bot = SBot(); ctx = _ctx(db, settings, bot)
        set_await(ctx, "coupon", product_id=pid)
        await input_router(_mupd(80, ContactMsg(text="TZONLY20")), ctx)
        assert get_await(ctx)["type"] == "verify_phone" and get_await(ctx)["pending_action"] == "coupon"
        assert "active_coupon" not in ctx.user_data

        # 2) User shares +255 -> coupon automatically validated & applied
        await input_router(_mupd(80, ContactMsg(contact=SimpleNamespace(phone_number="+255712111222", user_id=80))), ctx)
        assert ctx.user_data.get("active_coupon") == "TZONLY20"

        # 3) Kenyan user (+254) blocked from TZONLY20
        await db.upsert_user(81, "ke", "KE")
        await db.set_user_verified_phone(81, "+254700111222")
        cp_info, status = await db.validate_coupon("TZONLY20", Decimal("10.00"), user_id=81)
        assert cp_info is None and status == "country_blocked"

        # 4) Bulk lock all products to Except TZ (!+255)
        cnt = await db.set_all_products_country_lock("!+255")
        assert cnt >= 1 and (await db.get_product(pid))["allowed_country_prefixes"] == "!+255"

    run(go())


def test_done_and_cancel_global_message_and_no_phone_echo():
    from app.country_lock import verify_contact_kb

    for lg, cancel_lbl in (("sw", "❌ Ghairi"), ("en", "❌ Cancel")):
        btns = [b for row in verify_contact_kb(lg).keyboard for b in row]
        assert len(btns) == 2
        assert btns[0].text == "✅ Done" and btns[0].request_contact is True
        assert btns[1].text == cancel_lbl

    async def go():
        db = make_db()
        pid = await seed(db, 2, price="5.00")
        await db.set_product_country_lock(pid, "+255")
        settings = make_settings(admin_ids=(1,), selcom_lipa_number="70001264")

        # 1) Prompt clean + clicking Cancel returns friendly Global message & clears state
        bot = SBot(); ctx = _ctx(db, settings, bot)
        await customer_callback(_upd(90, Query(f"o:new:{pid}:SELCOM_LIPA")), ctx)
        prompt = bot.sent[-1].get("text") or ""
        for banned in ("Faragha", "Privacy", "simu", "SMS"):
            assert banned not in prompt
        await input_router(_mupd(90, ContactMsg(text="❌ Cancel")), ctx)
        assert get_await(ctx) is None
        assert "Global" in (bot.sent[-1].get("text") or "")

        # 2) Never echo phone number on block or allow
        bot2 = SBot(); ctx2 = _ctx(db, settings, bot2)
        await customer_callback(_upd(91, Query(f"o:new:{pid}:SELCOM_LIPA")), ctx2)
        await input_router(_mupd(91, ContactMsg(contact=SimpleNamespace(phone_number="+254712345678", user_id=91))), ctx2)
        for m in bot2.sent:
            assert "254712345678" not in (m.get("text") or "")

        bot3 = SBot(); ctx3 = _ctx(db, settings, bot3)
        await customer_callback(_upd(92, Query(f"o:new:{pid}:SELCOM_LIPA")), ctx3)
        await input_router(_mupd(92, ContactMsg(contact=SimpleNamespace(phone_number="+255754321000", user_id=92))), ctx3)
        for m in bot3.sent:
            assert "255754321000" not in (m.get("text") or "")
    run(go())
