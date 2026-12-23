"""Coloured buttons: the colour rules, and that callback_data is never touched."""
import os

import app.button_style as bs


class Btn:
    def __init__(self, text=None, callback_data=None, url=None, style=None, **kw):
        self.text, self.callback_data, self.url, self.style = text, callback_data, url, style


class Markup:
    def __init__(self, rows):
        self.inline_keyboard = rows


def _enable():
    saved = (bs.InlineKeyboardButton, bs._PTBMarkup, bs._STYLE_SUPPORTED)
    bs.InlineKeyboardButton, bs._PTBMarkup, bs._STYLE_SUPPORTED = Btn, Markup, True
    return saved


def _restore(saved):
    bs.InlineKeyboardButton, bs._PTBMarkup, bs._STYLE_SUPPORTED = saved


def test_only_important_buttons_are_coloured():
    f = bs.style_for
    # red: refuse / destroy
    assert f("❌ Cancel Order", "o:can:5") == "danger"
    assert f("❌ Kataa Malipo", "a:man:no:5") == "danger"
    assert f("🗑️ Delete Product", "a:p:del:2") == "danger"
    assert f("Yes, delete", "a:p:delc:2") == "danger"
    # green: the action that completes something
    assert f("✅ Kubali & Tuma eSIM", "a:man:ok:5") == "success"
    assert f("📸 Tuma Screenshot ya Malipo", "o:prf:5") == "success"
    assert f("✅ Verify", "o:chk:5") == "success"
    assert f("🚀 Deliver", "a:ful:5") == "success"
    # green too: choosing how to pay is the "buy" moment
    assert f("🇹🇿 Lipa kwa Simu", "o:new:3:SELCOM_LIPA") == "success"
    assert f("💛 Binance Pay", "o:new:3:BINANCE_PAY") == "success"
    # blue: the main entrance
    assert f("🛒 Shop", "m:shop") == "primary"
    # everything else stays plain, including Back / Home / Cancel-input and normal menu items
    for text, cb in [
        ("⬅️ Back", "a:prods"), ("⬅️ Back", "m:shop"), ("⬅️ Rudi Nyuma", "m:shop"), ("🏠 Main Menu", "m:home"), ("⬅️ Admin Menu", "a:home"),
        ("❌ Cancel", "m:cancel"), ("📦 My Orders", "m:orders"), ("📷 QR", "o:qr:5"), ("🌐 Language", "m:lang"),
        ("📊 Sales", "a:rep"), ("⏳ Queue", "a:pend"), ("🖼 Review", "a:man:v:5"),
    ]:
        assert f(text, cb) is None, (text, cb)


def test_markup_gets_styles_and_keeps_callback_data():
    saved = _enable()
    try:
        os.environ.pop("BUTTON_STYLES", None)
        m = bs.InlineKeyboardMarkup(
            [
                [Btn(text="📸 Send", callback_data="o:prf:1")],
                [Btn(text="❌ Cancel", callback_data="o:can:1"), Btn(text="Open site", url="https://x.y")],
            ]
        )
        a, b, c = m.inline_keyboard[0][0], m.inline_keyboard[1][0], m.inline_keyboard[1][1]
        assert (a.callback_data, a.style) == ("o:prf:1", "success")
        assert (b.callback_data, b.style) == ("o:can:1", "danger")
        assert c.url == "https://x.y" and c.style is None            # url buttons untouched
        plain = bs.InlineKeyboardMarkup([[Btn(text="⬅️ Back", callback_data="m:home")]]).inline_keyboard[0][0]
        assert plain.style is None and plain.callback_data == "m:home"   # Back stays uncoloured
    finally:
        _restore(saved)


def test_can_be_switched_off_and_never_overrides_a_chosen_style():
    saved = _enable()
    try:
        os.environ["BUTTON_STYLES"] = "0"
        m = bs.InlineKeyboardMarkup([[Btn(text="Shop", callback_data="m:shop")]])
        assert m.inline_keyboard[0][0].style is None
        os.environ["BUTTON_STYLES"] = "1"
        m = bs.InlineKeyboardMarkup([[Btn(text="Shop", callback_data="m:shop", style="danger")]])
        assert m.inline_keyboard[0][0].style == "danger"
    finally:
        os.environ.pop("BUTTON_STYLES", None)
        _restore(saved)


def test_old_python_telegram_bot_falls_back_to_plain_buttons():
    saved = _enable()
    try:
        bs._STYLE_SUPPORTED = False
        m = bs.InlineKeyboardMarkup([[Btn(text="Shop", callback_data="m:shop")]])
        assert m.inline_keyboard[0][0].style is None
    finally:
        _restore(saved)


def test_bold_labels_only_on_coloured_buttons_and_emoji_survive():
    assert bs.to_bold("Shop") == "𝗦𝗵𝗼𝗽"
    assert bs.to_bold("📸 Tuma 2") == "📸 𝗧𝘂𝗺𝗮 𝟮"
    assert bs.to_bold("❌ Ghairi Oda (TZS)") == "❌ 𝗚𝗵𝗮𝗶𝗿𝗶 𝗢𝗱𝗮 (𝗧𝗭𝗦)"
    saved = _enable()
    try:
        os.environ.pop("BUTTON_BOLD", None)
        m = bs.InlineKeyboardMarkup(
            [[Btn(text="📸 Send", callback_data="o:prf:1")], [Btn(text="My Orders", callback_data="m:orders")]]
        )
        coloured, plain = m.inline_keyboard[0][0], m.inline_keyboard[1][0]
        assert coloured.text == "📸 𝗦𝗲𝗻𝗱" and coloured.callback_data == "o:prf:1"   # callback untouched
        assert plain.text == "My Orders"                                              # plain buttons stay normal
        os.environ["BUTTON_BOLD"] = "0"
        m = bs.InlineKeyboardMarkup([[Btn(text="📸 Send", callback_data="o:prf:1")]])
        assert m.inline_keyboard[0][0].text == "📸 Send" and m.inline_keyboard[0][0].style == "success"
    finally:
        os.environ.pop("BUTTON_BOLD", None)
        _restore(saved)


def test_product_labels_unlimited_soldout_featured():
    from app.keyboards import product_label as pl
    assert pl("Unlimited 7 Days", "12.00", 5) == "♾️ Unlimited 7 Days • 12.00 USDT (✅ 5)"
    assert pl("eSIM Bila Kikomo Siku 30", "20.00", 2).startswith("♾️ ")
    assert pl("Maya eSIM — 7 Days", "4.00", 3) == "Maya eSIM — 7 Days • 4.00 USDT (✅ 3)"      # no icon when not unlimited
    assert pl("Unlimited 7 Days", "12.00", 0) == "♾️ Unlimited 7 Days • 12.00 USDT (⛔ 0)"     # sold out: plain, never red
    assert pl("♾️ Unlimited", "12.00", 1).count("♾") == 1                                    # no double icon
    assert pl("Unlimited 7 Days", "12.00", 5, featured=True).startswith("⭐ ")


def test_only_the_featured_product_is_blue():
    saved = _enable()
    try:
        import app.keyboards as K
        saved_k = (K.InlineKeyboardButton, K.InlineKeyboardMarkup, K.make_button)
        K.InlineKeyboardButton, K.InlineKeyboardMarkup = bs.InlineKeyboardButton, bs.InlineKeyboardMarkup
        K.make_button = bs.make_button
        prods = [
            {"id": 1, "name_en": "Unlimited 7 Days", "name_sw": "Bila Kikomo 7", "price_usdt": "9.00", "stock_count": 4},
            {"id": 2, "name_en": "Unlimited 30 Days", "name_sw": "Bila Kikomo 30", "price_usdt": "25.00", "stock_count": 0},
            {"id": 3, "name_en": "3GB", "name_sw": "3GB", "price_usdt": "3.00", "stock_count": 9},
        ]
        rows = K.products_kb(prods, "en", featured_id=1).inline_keyboard
        assert rows[0][0].style == "primary" and rows[0][0].text.startswith("⭐")
        assert rows[1][0].style is None and rows[2][0].style is None       # all other products stay plain
        assert [r[0].callback_data for r in rows[:3]] == ["p:v:1", "p:v:2", "p:v:3"]
        # a sold-out product can't be the highlighted one
        rows = K.products_kb(prods, "en", featured_id=2).inline_keyboard
        assert all(r[0].style is None for r in rows[:3])
        K.InlineKeyboardButton, K.InlineKeyboardMarkup, K.make_button = saved_k
    finally:
        _restore(saved)
