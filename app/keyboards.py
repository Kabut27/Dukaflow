from __future__ import annotations

from app.country_lock import short_country_lock_badge

import time
from typing import Any
from app.button_style import InlineKeyboardButton, InlineKeyboardMarkup, make_button, make_copy_button

try:
    from telegram import WebAppInfo as _WebAppInfo
except ImportError:  # pragma: no cover
    _WebAppInfo = None

from app.locales import method_label, t
from urllib.parse import quote
from app.qr_utils import ios_esim_install_url, parse_lpa


# NOTE: Every callback_data string is intentionally short and strictly < 64 bytes.


def main_menu_kb(
    lang: str,
    is_admin: bool = False,
    is_vendor: bool = False,
    show_trial: bool = False,
    cart_count: int = 0,
    webapp_url: str = "",
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = [
        [InlineKeyboardButton(text=t("btn_buy", lang), callback_data="m:shop")],
    ]
    if webapp_url and _WebAppInfo is not None and webapp_url.startswith("https://"):
        rows.append([
            InlineKeyboardButton(
                text=("🛍️ Fungua Mini App (Store)" if lang == "sw" else "🛍️ Open Mini App Store"),
                web_app=_WebAppInfo(url=webapp_url),
            )
        ])
    action_row: list[InlineKeyboardButton] = []
    if show_trial:
        action_row.append(
            InlineKeyboardButton(
                text=("🎁 Jaribu Bure" if lang == "sw" else "🎁 Free Trial"),
                callback_data="m:trial",
            )
        )
    if int(cart_count or 0) > 0:
        action_row.append(
            InlineKeyboardButton(
                text=(f"🛒 Kikapu ({int(cart_count)})" if lang == "sw" else f"🛒 Cart ({int(cart_count)})"),
                callback_data="m:cart",
            )
        )
    if action_row:
        rows.append(action_row)
    rows.extend([
        [
            InlineKeyboardButton(
                text=("📡 Huduma Hai" if lang == "sw" else "📡 Active Services"),
                callback_data="m:services",
            ),
            InlineKeyboardButton(text=t("btn_orders", lang), callback_data="m:orders"),
        ],
        [
            InlineKeyboardButton(text=t("btn_wallet", lang), callback_data="m:wal"),
            InlineKeyboardButton(text=t("btn_redeem", lang), callback_data="m:redeem"),
        ],
        [
            InlineKeyboardButton(text=t("btn_referral", lang), callback_data="m:ref"),
            InlineKeyboardButton(text=t("btn_support", lang), callback_data="m:help"),
        ],
        [
            InlineKeyboardButton(text=t("btn_lang", lang), callback_data="m:lang"),
            InlineKeyboardButton(
                text=(("🏪 Duka Langu" if lang == "sw" else "🏪 My Shop") if is_vendor else ("🏪 Fungua Duka" if lang == "sw" else "🏪 Open Shop")),
                callback_data="v:home",
            ),
        ],
    ])
    if is_admin:
        rows.append([InlineKeyboardButton(text=t("btn_admin", lang), callback_data="a:home")])
    return InlineKeyboardMarkup(rows)


_UNLIMITED_WORDS = ("unlimited", "bila kikomo", "bila ukomo", "kikomo")


def product_label(name: str, price: str, stock: int, featured: bool = False, local_tzs: int | None = None) -> str:
    """'♾️ Unlimited 7 Days • 12.00 USDT (✅ 5)'. ♾️ is added automatically to unlimited plans,
    ⛔ marks sold-out ones (kept plain, never red: red looks like an error), ⭐ marks the featured one."""
    low = name.lower()
    icon = ""
    if featured:
        icon = "⭐ "
    elif any(w in low for w in _UNLIMITED_WORDS) and "♾" not in name:
        icon = "♾️ "
    badge = f"✅ {stock}" if stock > 0 else "⛔ 0"
    if local_tzs and int(local_tzs) > 0:
        return f"{icon}{name} • {int(local_tzs):,} TZS ({badge})"
    return f"{icon}{name} • {price} USDT ({badge})"


def category_key(name: str) -> str:
    import hashlib
    return hashlib.sha256((name or "Global").strip().lower().encode("utf-8")).hexdigest()[:10]


def categories_kb(
    categories: list[tuple[str, int]], lang: str, page: int = 0, per_page: int = 16
) -> InlineKeyboardMarkup:
    total = len(categories)
    pages = max(1, (total + per_page - 1) // per_page)
    page = max(0, min(int(page), pages - 1))
    chunk = categories[page * per_page : (page + 1) * per_page]
    rows: list[list[InlineKeyboardButton]] = []
    for cat, cnt in chunk:
        rows.append([InlineKeyboardButton(text=f"🌍 {cat[:32]} ({cnt})", callback_data=f"m:cat:{category_key(cat)}")])
    if pages > 1:
        nav: list[InlineKeyboardButton] = []
        if page > 0:
            nav.append(InlineKeyboardButton(text="◀️", callback_data=f"m:catp:{page - 1}"))
        nav.append(InlineKeyboardButton(text=f"{page + 1}/{pages}", callback_data=f"m:catp:{page}"))
        if page + 1 < pages:
            nav.append(InlineKeyboardButton(text="▶️", callback_data=f"m:catp:{page + 1}"))
        rows.append(nav)
    rows.append([InlineKeyboardButton(text=t("btn_all_plans", lang), callback_data="m:cat:all")])
    rows.append([InlineKeyboardButton(text=("🔍 Tafuta Bidhaa" if lang == "sw" else "🔍 Search Products"), callback_data="m:search")])
    rows.append([InlineKeyboardButton(text=t("btn_home", lang), callback_data="m:home")])
    return InlineKeyboardMarkup(rows)


def products_kb(
    products: list[dict[str, Any]], lang: str, featured_id: int | None = None, has_categories: bool = False
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for p in products[:45]:
        name = p["name_sw"] if lang == "sw" else p["name_en"]
        is_featured = featured_id is not None and p["id"] == featured_id and int(p["stock_count"]) > 0
        loc_tzs = int(p["effective_tzs"]) if (p.get("local_price_only") and p.get("effective_tzs")) else None
        label = product_label(name, p["price_usdt"], int(p["stock_count"]), is_featured, local_tzs=loc_tzs)
        rows.append([make_button(label, f"p:v:{p['id']}", "primary" if is_featured else None)])
    rows.append([InlineKeyboardButton(text=("🔍 Tafuta Bidhaa" if lang == "sw" else "🔍 Search Products"), callback_data="m:search")])
    if has_categories:
        rows.append([InlineKeyboardButton(text=t("btn_categories", lang), callback_data="m:shop")])
    rows.append([InlineKeyboardButton(text=t("btn_home", lang), callback_data="m:home")])
    return InlineKeyboardMarkup(rows)


def payment_methods_kb(
    product_id: int,
    methods: list[str],
    lang: str,
    coupon_code: str | None = None,
    qty: int = 1,
    stock: int = 1,
    wallet_usdt: str | None = None,
    wallet_can_pay: bool = False,
    is_gift: bool = False,
    can_gift: bool = True,
    can_cart: bool = False,
) -> InlineKeyboardMarkup:
    icons = {"BINANCE_PAY": "💛", "BEP20": "🟡", "SELCOM_LIPA": "🇹🇿", "DALIPAY": "🇹🇿"}
    rows: list[list[InlineKeyboardButton]] = []
    if stock > 1:
        choices = [q for q in (1, 2, 3, 5, 10) if q <= stock]
        if len(choices) > 1:
            rows.append(
                [
                    InlineKeyboardButton(
                        text=f"• {q}x •" if q == qty else f"{q}x",
                        callback_data=f"p:qty:{product_id}:{q}",
                    )
                    for q in choices
                ]
            )
    if wallet_usdt is not None:
        rows.append(
            [
                make_button(
                    t("btn_pay_wallet", lang, bal=wallet_usdt),
                    f"o:wal:{product_id}",
                    "success" if wallet_can_pay else None,
                )
            ]
        )
    for m in methods:
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"{icons.get(m, '💳')} {method_label(m, lang)}",
                    callback_data=f"o:new:{product_id}:{m}",
                )
            ]
        )
    if can_cart:
        rows.append([
            InlineKeyboardButton(
                text=("🛒 Ongeza Kikapuni" if lang == "sw" else "🛒 Add to Cart"),
                callback_data=f"cart:add:{product_id}",
            ),
            InlineKeyboardButton(
                text=("🧺 Fungua Kikapu" if lang == "sw" else "🧺 View Cart"),
                callback_data="m:cart",
            ),
        ])
    if can_gift:
        g_lbl = (
            ("🎁 Zawadi (Redeem Code): ✅ ON" if lang == "sw" else "🎁 Buy as Gift Code: ✅ ON")
            if is_gift
            else ("🎁 Nunua kama Zawadi (Redeem Code)" if lang == "sw" else "🎁 Buy as Gift (Redeem Code)")
        )
        rows.append([InlineKeyboardButton(text=g_lbl, callback_data=f"p:gft:{product_id}")])
    if coupon_code:
        rows.append([InlineKeyboardButton(text=t("btn_remove_coupon", lang, code=coupon_code), callback_data=f"p:cpclr:{product_id}")])
    else:
        rows.append([InlineKeyboardButton(text=t("btn_apply_coupon", lang), callback_data=f"p:cp:{product_id}")])
    rows.append([InlineKeyboardButton(text=t("btn_back", lang), callback_data="m:shop")])
    return InlineKeyboardMarkup(rows)




def account_kb(lang: str, is_reseller: bool = False) -> InlineKeyboardMarkup:
    lang_btn = "🌐 Switch to English 🇬🇧" if lang == "sw" else "🌐 Badili Kiswahili 🇹🇿"
    rows: list[list[InlineKeyboardButton]] = []
    if is_reseller:
        rsl_lbl = "👑 Paneli ya Wakala (VIP Bulk)" if lang == "sw" else "👑 VIP Reseller Panel (Bulk)"
        rows.append([make_button(rsl_lbl, "m:rsl", "primary")])
    rows.extend(
        [
            [
                InlineKeyboardButton(text=t("btn_wallet", lang), callback_data="m:wal"),
                InlineKeyboardButton(text=t("btn_referral", lang), callback_data="m:ref"),
            ],
            [
                InlineKeyboardButton(text=t("btn_support", lang), callback_data="m:help"),
                InlineKeyboardButton(text=lang_btn, callback_data="m:lang:acc"),
            ],
            [InlineKeyboardButton(text=t("btn_home", lang), callback_data="m:home")],
        ]
    )
    return InlineKeyboardMarkup(rows)


def support_menu_kb(lang: str) -> InlineKeyboardMarkup:
    sw = lang == "sw"
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(text="📱 eSIM iPhone", callback_data="m:faq:esim_ios"),
                InlineKeyboardButton(text="🤖 eSIM Android", callback_data="m:faq:esim_and"),
            ],
            [
                InlineKeyboardButton(text=("📁 Mwongozo Config/File" if sw else "📁 Config / File Guide"), callback_data="m:faq:vpn_cfg"),
                InlineKeyboardButton(text=("🔁 Tuma Tena (Resend)" if sw else "🔁 Resend Item"), callback_data="m:faq:resend"),
            ],
            [
                InlineKeyboardButton(text=("💳 Jinsi ya Kulipa" if sw else "💳 How to Pay"), callback_data="m:faq:pay"),
            ],
            [make_button(t("btn_support_write", lang), "m:sup:new", "primary")],
            [InlineKeyboardButton(text=t("btn_home", lang), callback_data="m:home")],
        ]
    )


def wallet_kb(lang: str) -> InlineKeyboardMarkup:
    topup_lbl = "➕ Ongeza Salio (Top-Up Wallet)" if lang == "sw" else "➕ Top-Up Wallet"
    return InlineKeyboardMarkup(
        [
            [make_button(topup_lbl, "m:wtop", "success")],
            [InlineKeyboardButton(text=t("btn_wallet_buy", lang), callback_data="m:shop")],
            [
                InlineKeyboardButton(text=t("btn_referral", lang), callback_data="m:ref"),
                InlineKeyboardButton(text=t("btn_home", lang), callback_data="m:home"),
            ],
        ]
    )


def referral_kb(link: str, lang: str) -> InlineKeyboardMarkup:
    share_txt = (
        "Pata eSIM na vifurushi vya haraka kupitia Telegram!"
        if lang == "sw"
        else "Get instant eSIM & digital plans right on Telegram!"
    )
    share_url = f"https://t.me/share/url?url={quote(link, safe='')}&text={quote(share_txt, safe='')}"
    return InlineKeyboardMarkup(
        [
            [
                make_copy_button(
                    "📋 Nakili Link" if lang == "sw" else "📋 Copy Link",
                    link,
                    style="primary",
                    fallback_cb="m:ref",
                ),
                InlineKeyboardButton(text=t("btn_share_ref", lang), url=share_url),
            ],
            [InlineKeyboardButton(text=t("btn_home", lang), callback_data="m:home")],
        ]
    )


def admin_resellers_kb(resellers: list[dict[str, Any]]) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = [
        [InlineKeyboardButton(text="➕ Add / Edit VIP Reseller", callback_data="a:res:add")]
    ]
    for r in resellers[:40]:
        name = (r.get("full_name") or "").strip() or (f"@{r['username']}" if r.get("username") else str(r["user_id"]))
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"👑 {name[:24]} ({r['user_id']}) · -{r['reseller_discount_pct']}% ❌",
                    callback_data=f"a:res:ask:{r['user_id']}",
                )
            ]
        )
    rows.append([InlineKeyboardButton(text="⬅️ Admin Menu", callback_data="a:home")])
    return InlineKeyboardMarkup(rows)


def admin_coupons_kb(coupons: list[dict[str, Any]]) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = [
        [InlineKeyboardButton(text="➕ Add Promo Code", callback_data="a:cp:add")]
    ]
    for c in coupons[:25]:
        st = "🟢" if c["active"] else "🔴"
        val = f"{c['value']}%" if c["discount_type"] == "PERCENT" else f"-{c['value']} USDT"
        uses = f"{c['used_count']}/{c['max_uses']}" if int(c["max_uses"]) > 0 else f"{c['used_count']}/∞"
        rows.append(
            [
                InlineKeyboardButton(text=f"{st} {c['code']} ({val} · {uses})", callback_data=f"a:cp:tg:{c['id']}"),
                InlineKeyboardButton(text=short_country_lock_badge(c.get("allowed_country_prefixes")), callback_data=f"a:cp:lk:{c['id']}"),
                InlineKeyboardButton(text="🗑️", callback_data=f"a:cp:del:{c['id']}"),
            ]
        )
    rows.append([InlineKeyboardButton(text="⬅️ Admin Menu", callback_data="a:home")])
    return InlineKeyboardMarkup(rows)


def order_payment_kb(
    order_id: int,
    lang: str,
    method: str = "BINANCE_PAY",
    has_selcom_qr: bool = False,
    selected_net: str | None = None,
    dalipay_pushed: bool = False,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if method == "DALIPAY":
        sw = lang == "sw"
        if dalipay_pushed:
            rows.append([make_button("🔄 Angalia Hali ya Malipo" if sw else "🔄 Check Payment Status", f"o:chk:{order_id}", "success")])
            rows.append([InlineKeyboardButton(text=("📲 Tuma USSD Push Tena" if sw else "📲 Retry USSD Push"), callback_data=f"o:dpretry:{order_id}")])
            rows.append([InlineKeyboardButton(text=t("btn_cancel_order", lang), callback_data=f"o:can:{order_id}")])
            return InlineKeyboardMarkup(rows)
        rows.append([
            InlineKeyboardButton(text="🔴 M-Pesa", callback_data=f"o:dpnet:{order_id}:Mpesa"),
            InlineKeyboardButton(text="🔵 Mixx by Yas", callback_data=f"o:dpnet:{order_id}:Tigo"),
        ])
        rows.append([
            InlineKeyboardButton(text="🔴 Airtel Money", callback_data=f"o:dpnet:{order_id}:Airtel"),
            InlineKeyboardButton(text="🟠 HaloPesa", callback_data=f"o:dpnet:{order_id}:Halopesa"),
        ])
        rows.append([
            InlineKeyboardButton(text="🟢 AzamPesa", callback_data=f"o:dpnet:{order_id}:Azampesa"),
        ])
        rows.append([InlineKeyboardButton(text=t("btn_cancel_order", lang), callback_data=f"o:can:{order_id}")])
        return InlineKeyboardMarkup(rows)
    if method == "SELCOM_LIPA":
        def _nlbl(code: str, label: str) -> str:
            return f"• {label} •" if selected_net == code else label

        rows.append([
            InlineKeyboardButton(text=_nlbl("mpesa", "🔴 M-Pesa"), callback_data=f"o:net:{order_id}:mpesa"),
            InlineKeyboardButton(text=_nlbl("mixx", "🟡 Mixx by Yas"), callback_data=f"o:net:{order_id}:mixx"),
        ])
        rows.append([
            InlineKeyboardButton(text=_nlbl("airtel", "🔴 Airtel Money"), callback_data=f"o:net:{order_id}:airtel"),
            InlineKeyboardButton(text=_nlbl("halo", "🟠 Halopesa"), callback_data=f"o:net:{order_id}:halo"),
        ])
        if selected_net:
            rows.append([make_button(t("btn_send_proof", lang), f"o:prf:{order_id}", "success")])
        if has_selcom_qr:
            rows.append([InlineKeyboardButton(text=t("btn_pay_qr", lang), callback_data=f"o:qr:{order_id}")])
        rows.append([InlineKeyboardButton(text=t("btn_cancel_order", lang), callback_data=f"o:can:{order_id}")])
        return InlineKeyboardMarkup(rows)
    if method == "BEP20":
        rows.append([InlineKeyboardButton(text=t("btn_submit_txid", lang), callback_data=f"o:sub:{order_id}")])
    rows.append([InlineKeyboardButton(text=t("btn_verify", lang), callback_data=f"o:chk:{order_id}")])
    if method == "BINANCE_PAY":
        rows.append([InlineKeyboardButton(text=t("btn_other_payer", lang), callback_data=f"o:poid:{order_id}")])
    rows.append([InlineKeyboardButton(text=t("btn_pay_qr", lang), callback_data=f"o:qr:{order_id}")])
    rows.append([InlineKeyboardButton(text=t("btn_cancel_order", lang), callback_data=f"o:can:{order_id}")])
    return InlineKeyboardMarkup(rows)


def cancel_await_kb(lang: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton(text=t("btn_cancel", lang), callback_data="m:cancel")]])


def orders_list_kb(orders: list[dict[str, Any]], lang: str) -> InlineKeyboardMarkup:
    icons = {
        "PAID": "✅",
        "PENDING": "⏳",
        "PAID_NO_STOCK": "⚠️",
        "EXPIRED": "⌛",
        "CANCELLED": "❌",
        "AWAITING_APPROVAL": "🕵️",
        "REJECTED": "🚫",
    }
    rows: list[list[InlineKeyboardButton]] = []
    from app.ui_kit import format_order_button_label

    for o in orders:
        icon = icons.get(o["status"], "•")
        amount = (
            "REDEEM"
            if o.get("payment_method") == "REDEEM"
            else (
                f"{int(o.get('expected_amount_tzs') or 0):,} TZS"
                if o.get("payment_method") in ("SELCOM_LIPA", "DALIPAY")
                else str(o["expected_amount"])
            )
        )
        label = format_order_button_label(
            icon=icon,
            order_code=str(o["order_code"]),
            product_name=str(o["product_name_snapshot"]),
            amount_text=amount,
            max_len=60,
        )
        rows.append([InlineKeyboardButton(text=label, callback_data=f"o:v:{o['id']}")])
    dead_count = sum(
        1 for o in orders
        if o.get("status") in ("EXPIRED", "CANCELLED", "REJECTED")
        and not o.get("paid_at")
        and not o.get("tx_uid")
    )
    if dead_count > 0:
        clr_lbl = (
            f"🧹 Futa Zilizokwisha / Ghairi ({dead_count})"
            if lang == "sw"
            else f"🧹 Clear Expired / Cancelled ({dead_count})"
        )
        rows.append([InlineKeyboardButton(text=clr_lbl, callback_data="o:clrexp")])
    rows.append([InlineKeyboardButton(text=t("btn_home", lang), callback_data="m:home")])
    return InlineKeyboardMarkup(rows)


def order_detail_kb(
    order: dict[str, Any],
    lang: str,
    grace_minutes: int = 120,
    can_auto_renew: bool = False,
    can_switch_xui: bool = False,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    status = order["status"]
    method = order["payment_method"]
    in_grace = (
        status == "EXPIRED"
        and not order.get("tx_uid")
        and grace_minutes > 0
        and int(order.get("expires_at") or 0) > int(time.time()) - grace_minutes * 60
    )
    is_refunded = bool(order.get("refunded_at"))
    if status == "PAID" and not is_refunded and order.get("xui_client_email"):
        x_row = [
            InlineKeyboardButton(
                text=("📊 Angalia GB / Traffic" if lang == "sw" else "📊 Check GB Usage"),
                callback_data=f"o:xui:{order['id']}",
            )
        ]
        if order.get("xui_client_uuid"):
            rnw_tid = int(order.get("renew_target_order_id") or order["id"])
            x_row.append(
                InlineKeyboardButton(
                    text=("🔄 Ongeza Muda / Renew" if lang == "sw" else "🔄 Renew Same File"),
                    callback_data=f"o:rnw:{rnw_tid}",
                )
            )
        rows.append(x_row)
        xui_extra_row = []
        if order.get("xui_config_uri"):
            xui_extra_row.append(
                InlineKeyboardButton(
                    text=("🔗 Tuma Link" if lang == "sw" else "🔗 Resend Link"),
                    callback_data=f"o:res:{order['id']}",
                )
            )
        if can_switch_xui:
            xui_extra_row.append(
                InlineKeyboardButton(
                    text=("🔀 Badili Server" if lang == "sw" else "🔀 Switch Server"),
                    callback_data=f"o:sw:{order['id']}",
                )
            )
        if xui_extra_row:
            rows.append(xui_extra_row)
    if status == "PAID" and not is_refunded and can_auto_renew:
        ar_on = bool(int(order.get("auto_renew") or 0))
        ar_lbl = (
            ("🔁 Auto-Renew: ON ✅" if ar_on else "🔁 Washa Auto-Renew (Wallet)")
            if lang == "sw"
            else ("🔁 Auto-Renew: ON ✅" if ar_on else "🔁 Enable Auto-Renew (Wallet)")
        )
        rows.append([InlineKeyboardButton(text=ar_lbl, callback_data=f"o:ar:{order['id']}")])
    if status == "PAID" and not is_refunded and order.get("qr_stock_id"):
        if order.get("is_gift"):
            res_lbl = "🎁 Ona Gift Redeem Code" if lang == "sw" else "🎁 View Gift Redeem Code"
        elif order.get("xui_client_uuid"):
            res_lbl = "📁 Tuma Tena Faili (.npvt)" if lang == "sw" else "📁 Resend VPN File (.npvt)"
        else:
            res_lbl = t("btn_resend_qr", lang)
        rows.append([InlineKeyboardButton(text=res_lbl, callback_data=f"o:res:{order['id']}")])
    elif status == "PAID" and order.get("fulfillment_mode") == "MANUAL":
        rows.append([
            InlineKeyboardButton(
                text=("💬 Chat na Muuzaji (Siri)" if lang == "sw" else "💬 Chat with Seller"),
                callback_data=f"och:open:{order['id']}",
            )
        ])
        if int(order.get("escrow_released") or 0) == 0:
            if order.get("vendor_delivered_at"):
                rows.append([
                    InlineKeyboardButton(
                        text=("✅ Nimepokea, Iko Sawa" if lang == "sw" else "✅ Confirm Received"),
                        callback_data=f"vc:ok:{order['id']}",
                    )
                ])
            rows.append([
                InlineKeyboardButton(
                    text=("⚠️ Ripoti Tatizo (Dispute)" if lang == "sw" else "⚠️ Report Issue / Dispute"),
                    callback_data=f"vc:bad:{order['id']}",
                )
            ])
    elif status == "PAID_NO_STOCK" and method != "REDEEM":
        rf_lbl = "💸 Rudisha Salio Kwenye Wallet" if lang == "sw" else "💸 Refund to Wallet"
        rows.append([InlineKeyboardButton(text=rf_lbl, callback_data=f"o:rfw:{order['id']}")])
    elif status == "PENDING" and method == "DALIPAY":
        sw_d = lang == "sw"
        dp_oid = order["id"]
        if order.get("dalipay_uuid") and order.get("dalipay_status") == "processing":
            rows.append([make_button("🔄 Angalia Hali ya Malipo" if sw_d else "🔄 Check Payment Status", f"o:chk:{dp_oid}", "success")])
        rows.append([make_button("📲 Lipa kwa Simu (USSD Push)" if sw_d else "📲 Pay via Mobile Money", f"o:dpretry:{dp_oid}", "primary")])
        rows.append([InlineKeyboardButton(text=("🔄 Badili Njia ya Malipo" if sw_d else "🔄 Switch Payment Method"), callback_data=f"o:swpay:{dp_oid}")])
        rows.append([InlineKeyboardButton(text=t("btn_cancel_order", lang), callback_data=f"o:can:{dp_oid}")])
    elif status == "PENDING" and method == "SELCOM_LIPA":
        rows.append([InlineKeyboardButton(text=t("btn_send_proof", lang), callback_data=f"o:prf:{order['id']}")])
        rows.append([InlineKeyboardButton(text=("🔄 Badili Njia ya Malipo" if lang == "sw" else "🔄 Switch Payment Method"), callback_data=f"o:swpay:{order['id']}")])
        rows.append([InlineKeyboardButton(text=t("btn_cancel_order", lang), callback_data=f"o:can:{order['id']}")])
    elif status == "PENDING":
        if method == "BEP20":
            rows.append([InlineKeyboardButton(text=t("btn_submit_txid", lang), callback_data=f"o:sub:{order['id']}")])
        rows.append([InlineKeyboardButton(text=t("btn_verify", lang), callback_data=f"o:chk:{order['id']}")])
        if method == "BINANCE_PAY":
            rows.append([InlineKeyboardButton(text=t("btn_other_payer", lang), callback_data=f"o:poid:{order['id']}")])
        rows.append([InlineKeyboardButton(text=t("btn_pay_qr", lang), callback_data=f"o:qr:{order['id']}")])
        rows.append([InlineKeyboardButton(text=("🔄 Badili Njia ya Malipo" if lang == "sw" else "🔄 Switch Payment Method"), callback_data=f"o:swpay:{order['id']}")])
        rows.append([InlineKeyboardButton(text=t("btn_cancel_order", lang), callback_data=f"o:can:{order['id']}")])
    elif in_grace:
        if method == "BEP20":
            rows.append([InlineKeyboardButton(text=t("btn_submit_txid", lang), callback_data=f"o:sub:{order['id']}")])
        elif method == "BINANCE_PAY":
            rows.append([InlineKeyboardButton(text=t("btn_other_payer", lang), callback_data=f"o:poid:{order['id']}")])
        elif method == "SELCOM_LIPA":
            rows.append([InlineKeyboardButton(text=t("btn_send_proof", lang), callback_data=f"o:prf:{order['id']}")])
        elif method == "DALIPAY" and order.get("dalipay_uuid"):
            rows.append([InlineKeyboardButton(text=("🔄 Angalia Hali ya Malipo" if lang == "sw" else "🔄 Check Payment Status"), callback_data=f"o:chk:{order['id']}")])
    if status in ("EXPIRED", "CANCELLED", "REJECTED") and not order.get("paid_at") and not order.get("tx_uid"):
        rm_lbl = "🗑️ Ondoa kwenye Orodha" if lang == "sw" else "🗑️ Remove from List"
        rows.append([InlineKeyboardButton(text=rm_lbl, callback_data=f"o:hide:{order['id']}")])
    rows.append([InlineKeyboardButton(text=t("btn_back", lang), callback_data="m:orders")])
    return InlineKeyboardMarkup(rows)


def back_home_kb(lang: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton(text=t("btn_home", lang), callback_data="m:home")]])



def out_of_stock_waitlist_kb(product_id: int, lang: str, already_joined: bool = False) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if not already_joined:
        rows.append([make_button(t("btn_waitlist_join", lang), f"p:wl:{product_id}", "primary")])
    rows.append([InlineKeyboardButton(text=t("btn_back", lang), callback_data="m:shop")])
    return InlineKeyboardMarkup(rows)


def restock_alert_kb(product_id: int, lang: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [[make_button(t("btn_buy_now", lang), f"p:v:{product_id}", "success")]]
    )


def esim_install_kb(lpa: str | None, lang: str) -> InlineKeyboardMarkup | None:
    parsed = parse_lpa(lpa)
    if not parsed:
        return None
    canonical_lpa, _, _ = parsed
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton(text=t("btn_ios_install", lang), url=ios_esim_install_url(canonical_lpa))],
            [make_copy_button("📋 Nakili LPA Code" if lang == "sw" else "📋 Copy LPA Code", canonical_lpa, fallback_cb="m:orders")],
        ]
    )


# ---------------------- Admin Keyboards ----------------------


def admin_home_kb(
    locked: bool = False, auto_backup: bool = True, unread_support: int = 0, is_owner: bool = True
) -> InlineKeyboardMarkup:
    inbox_lbl = f"💬 Support Inbox (🔴 {unread_support})" if unread_support > 0 else "💬 Support Inbox"
    if not is_owner:
        return _inject_admin_vendors_btn((InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(text="⏳ Queue & Approvals", callback_data="a:pend"),
                    InlineKeyboardButton(text="🔍 Find eSIM", callback_data="a:find"),
                ],
                [
                    InlineKeyboardButton(text="🎟️ View Stock", callback_data="a:stock"),
                    InlineKeyboardButton(text="🔄 Scan Binance", callback_data="a:scan"),
                ],
                [InlineKeyboardButton(text=inbox_lbl, callback_data="s:inbox:OPEN:0")],
                [InlineKeyboardButton(text="🏠 Customer Menu", callback_data="m:home")],
            ]
        )), bool(is_owner))
    store_lbl = "📦 Store & Stock 🔒" if locked else "📦 Store & Stock"
    return _inject_admin_vendors_btn((InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(text="⏳ Queue & Approvals", callback_data="a:pend"),
                InlineKeyboardButton(text=inbox_lbl, callback_data="s:inbox:OPEN:0"),
            ],
            [
                InlineKeyboardButton(text=store_lbl, callback_data="a:cat:store"),
                InlineKeyboardButton(text="🔍 Find eSIM", callback_data="a:find"),
            ],
            [
                InlineKeyboardButton(text="🎁 Promo & Growth", callback_data="a:cat:promo"),
                InlineKeyboardButton(text="📊 Sales & Reports", callback_data="a:cat:sales"),
            ],
            [
                InlineKeyboardButton(text="👥 Users & Staff", callback_data="a:cat:users"),
                InlineKeyboardButton(text="⚙️ System & Backup", callback_data="a:cat:sys"),
            ],
            [InlineKeyboardButton(text="🏠 Customer Menu", callback_data="m:home")],
        ]
    )), bool(is_owner))


def admin_category_kb(
    category: str,
    locked: bool = False,
    auto_backup: bool = True,
    unread_support: int = 0,
    daily_digest: bool = True,
) -> InlineKeyboardMarkup:
    inbox_lbl = f"💬 Support Inbox (🔴 {unread_support})" if unread_support > 0 else "💬 Support Inbox"
    back = [InlineKeyboardButton(text="⬅️ Back to Admin", callback_data="a:home")]

    if category == "store":
        rows = [
            [
                InlineKeyboardButton(text="📦 Products", callback_data="a:prods"),
                InlineKeyboardButton(text="🎟️ eSIM Stock", callback_data="a:stock"),
            ],
            [
                InlineKeyboardButton(text="🔍 Find Single Item", callback_data="a:find"),
                InlineKeyboardButton(text="🏷️ Stock Batches", callback_data="a:bat"),
            ],
            [
                InlineKeyboardButton(text="💱 USDT → TZS Rate", callback_data="a:rate"),
                InlineKeyboardButton(text="🇹🇿 Selcom QR", callback_data="a:sqr"),
            ],
            [
                InlineKeyboardButton(
                    text="🔓 Unlock Store" if locked else "🔒 Lock Store",
                    callback_data="a:lock",
                )
            ],
            back,
        ]
    elif category == "promo":
        rows = [
            [InlineKeyboardButton(text="🎁 New-User Auto Redeem", callback_data="a:newredeem")],
            [
                InlineKeyboardButton(text="🏷️ Promo Codes", callback_data="a:cp"),
                InlineKeyboardButton(text="🤝 Referral %", callback_data="a:refpct"),
            ],
            [
                InlineKeyboardButton(text="👑 Resellers (VIP)", callback_data="a:res"),
                InlineKeyboardButton(text="📦 Bundle Discounts", callback_data="a:bnd"),
            ],
            [
                InlineKeyboardButton(text="📢 Broadcast & Nudge", callback_data="bc:home"),
                InlineKeyboardButton(text="⭐ Feedback & Renew", callback_data="a:lcy"),
            ],
            [
                InlineKeyboardButton(text="⚡ Flash Sales", callback_data="a:fl"),
                InlineKeyboardButton(text="🏆 Loyalty Cashback", callback_data="a:loy"),
            ],
            [InlineKeyboardButton(text="📣 Channels & Groups Hub", callback_data="cb:home")],
            back,
        ]
    elif category == "sales":
        rows = [
            [
                InlineKeyboardButton(text="📊 Sales", callback_data="a:rep"),
                InlineKeyboardButton(text="⏳ Queue", callback_data="a:pend"),
            ],
            [
                InlineKeyboardButton(text="🔄 Scan Binance", callback_data="a:scan"),
                InlineKeyboardButton(text="📥 Export CSV", callback_data="ex:menu"),
            ],
            [
                InlineKeyboardButton(text="🔍 Search Order / SSH", callback_data="a:osrc"),
                InlineKeyboardButton(text="📥 Unmatched Deposits", callback_data="a:unm"),
            ],
            back,
        ]
    elif category == "users":
        rows = [
            [
                InlineKeyboardButton(text="👛 User Wallet", callback_data="a:wal"),
                InlineKeyboardButton(text="🚫 Ban / Unban Users", callback_data="b:list"),
            ],
            [
                InlineKeyboardButton(text="🧑‍💼 Owner & Staff", callback_data="st:list"),
                InlineKeyboardButton(text=inbox_lbl, callback_data="s:inbox:OPEN:0"),
            ],
            [InlineKeyboardButton(text="🏪 Marketplace / Maduka", callback_data="va:home")],
            back,
        ]
    else:  # "sys"
        rows = [
            [InlineKeyboardButton(text="🔧 Store & Payment Setup", callback_data="cfg:home")],
            [
                InlineKeyboardButton(text="💾 DB Backup", callback_data="a:bak"),
                InlineKeyboardButton(text="📦 Full Backup", callback_data="a:bak:full"),
            ],
            [
                InlineKeyboardButton(
                    text="⏰ Auto Backup: ON" if auto_backup else "⏰ Auto Backup: OFF",
                    callback_data="a:abk",
                ),
                InlineKeyboardButton(
                    text="📋 Digest: ON" if daily_digest else "📋 Digest: OFF",
                    callback_data="a:dg",
                ),
            ],
            [
                InlineKeyboardButton(text="📲 Selcom SMS Monitor", callback_data="sms:refresh"),
                InlineKeyboardButton(text="📖 Admin Guide (.txt)", callback_data="a:guide"),
            ],
            [
                InlineKeyboardButton(text="🩺 Health", callback_data="hl:check"),
                InlineKeyboardButton(text="📜 Audit Log", callback_data="au:list:0"),
            ],
            [
                InlineKeyboardButton(text="🛡️ Fraud Monitor", callback_data="fr:home"),
                InlineKeyboardButton(text="🔐 Owner 2FA", callback_data="tfa:home"),
            ],
            back,
        ]
    return InlineKeyboardMarkup(rows)


def admin_products_kb(products: list[dict[str, Any]]) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = [
        [InlineKeyboardButton(text="➕ Add New Product", callback_data="a:p:add")],
        [InlineKeyboardButton(text="🔒 Bulk Country Lock (All Products)", callback_data="a:p:lkall")]
    ]
    for p in products[:40]:
        state = "🟢" if p["is_active"] else "🔴"
        rows.append(
            [
                InlineKeyboardButton(
                    text=(
                        f"{state} {p['name_en']} | {int(p['effective_tzs']):,} TZS 🇹🇿 | Stock: {p['stock_count']}"
                        if (p.get("local_price_only") and p.get("effective_tzs"))
                        else f"{state} {p['name_en']} | {p['price_usdt']} USDT | Stock: {p['stock_count']}"
                    ),
                    callback_data=f"a:p:v:{p['id']}",
                )
            ]
        )
    rows.append([InlineKeyboardButton(text="⬅️ Admin Menu", callback_data="a:home")])
    return InlineKeyboardMarkup(rows)


def admin_product_detail_kb(product: dict[str, Any]) -> InlineKeyboardMarkup:
    pid = product["id"]
    toggle_label = "🔴 Hide Product" if product["is_active"] else "🟢 Activate Product"
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(text="💵 Edit Price", callback_data=f"a:p:ep:{pid}"),
                InlineKeyboardButton(text="✏️ Edit Name", callback_data=f"a:p:en:{pid}"),
            ],
            [
                InlineKeyboardButton(text="📝 Edit Desc", callback_data=f"a:p:ed:{pid}"),
                InlineKeyboardButton(text=toggle_label, callback_data=f"a:p:tg:{pid}"),
            ],
            [
                InlineKeyboardButton(text="🇹🇿 Fixed TZS Price", callback_data=f"a:p:tz:{pid}"),
                InlineKeyboardButton(text="⭐ Featured on/off", callback_data=f"a:p:ft:{pid}"),
            ],
            [
                InlineKeyboardButton(
                    text=("🇹🇿 Local Payment Only (TZS): ✅ ON" if product.get("local_price_only") else "🌐 Payment Mode: USDT + TZS (Tap → Local Only)"),
                    callback_data=f"a:p:loc:{pid}",
                ),
            ],
            [
                InlineKeyboardButton(text=f"🌍 Cat: {product.get('category') or 'Global'}", callback_data=f"a:p:cat:{pid}"),
                InlineKeyboardButton(text=f"⏳ Validity: {int(product.get('validity_days') or 0)}d", callback_data=f"a:p:vd:{pid}"),
            ],
            [
                InlineKeyboardButton(text="🚀 3x-ui (Port/Host/SNI)", callback_data=f"a:p:xui:{pid}"),
                InlineKeyboardButton(text="🎲 Zalisha UUID 10", callback_data=f"a:xui:gen:{pid}"),
            ],
            *(
                [[
                    InlineKeyboardButton(
                        text=("🎁 Trial: ✅ ON" if product.get("xui_trial_enabled") else "🎁 Trial: ❌ OFF"),
                        callback_data=f"a:p:tr:{pid}",
                    ),
                    InlineKeyboardButton(
                        text=f"⏱️ {float(product.get('xui_trial_gb') or 0.5):g}GB · {int(product.get('xui_trial_hours') or 24)}h",
                        callback_data=f"a:p:trl:{pid}",
                    ),
                ]]
                if (product.get("product_type") or "").upper() == "XUI"
                else []
            ),
            [
                InlineKeyboardButton(text=f"🏷️ Type: {product.get('product_type') or 'ESIM'} (Switch)", callback_data=f"a:p:tp:{pid}"),
                InlineKeyboardButton(text="📋 Delivery Note", callback_data=f"a:p:dn:{pid}"),
            ],
            [
                InlineKeyboardButton(
                    text=f"🌍 Country Lock: {short_country_lock_badge(product.get('allowed_country_prefixes'))}",
                    callback_data=f"a:p:lk:{pid}",
                ),
            ],
            [InlineKeyboardButton(text=("🔐 Upload SSH NPV Files (.npvs/.npvt)" if (product.get("product_type") or "").upper() == "SSH_FILE" else ("📁 Upload .npvt/.npvs Files (UUID)" if (product.get("product_type") or "").upper() == "XUI_FILE" else ("📁 Upload File Stock" if (product.get("product_type") or "").upper() == "FILE" else ("🔑 Upload Code / File Stock" if (product.get("product_type") or "").upper() == "CODE" else "🎟️ Upload QR Stock")))), callback_data=f"a:s:up:{pid}")],
            [InlineKeyboardButton(text="🧹 Clear All Stock / Files", callback_data=f"a:p:clr:{pid}")],
            [InlineKeyboardButton(text="🗑️ Delete Product", callback_data=f"a:p:del:{pid}")],
            [InlineKeyboardButton(text="⬅️ Back to Products", callback_data="a:prods")],
        ]
    )


def admin_delete_confirm_kb(product_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(text="✅ Yes, Delete", callback_data=f"a:p:delc:{product_id}"),
                InlineKeyboardButton(text="❌ Cancel", callback_data=f"a:p:v:{product_id}"),
            ]
        ]
    )


def admin_stock_list_kb(
    products: list[dict[str, Any]], low_threshold: int = 5, page: int = 0, per_page: int = 20
) -> InlineKeyboardMarkup:
    total = len(products)
    pages = max(1, (total + per_page - 1) // per_page)
    page = max(0, min(int(page), pages - 1))
    chunk = products[page * per_page : (page + 1) * per_page]
    rows: list[list[InlineKeyboardButton]] = []
    for p in chunk:
        warn = "⚠️ " if int(p["stock_count"]) < low_threshold else ""
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"{warn}{p['name_en'][:36]} — {p['stock_count']} left",
                    callback_data=f"a:s:v:{p['id']}",
                )
            ]
        )
    if pages > 1:
        nav: list[InlineKeyboardButton] = []
        if page > 0:
            nav.append(InlineKeyboardButton(text="◀️", callback_data=f"a:stock:p:{page - 1}"))
        nav.append(InlineKeyboardButton(text=f"{page + 1}/{pages}", callback_data=f"a:stock:p:{page}"))
        if page + 1 < pages:
            nav.append(InlineKeyboardButton(text="▶️", callback_data=f"a:stock:p:{page + 1}"))
        rows.append(nav)
    rows.append([InlineKeyboardButton(text="⬅️ Admin Menu", callback_data="a:home")])
    return InlineKeyboardMarkup(rows)


def admin_stock_detail_kb(product_id: int, counts: dict[str, int] | None = None) -> InlineKeyboardMarkup:
    c = counts or {"avail": 0, "disabled": 0, "sold": 0, "reserved": 0}
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton(text="➕ Upload Stock (Files / Photos / Text)", callback_data=f"a:s:up:{product_id}")],
            [
                InlineKeyboardButton(text=f"🟢 Available ({c['avail']})", callback_data=f"a:s:ls:{product_id}:a:0"),
                InlineKeyboardButton(text=f"🚫 Disabled ({c['disabled']})", callback_data=f"a:s:ls:{product_id}:d:0"),
            ],
            [
                InlineKeyboardButton(text=f"🔒 Reserved ({c.get('reserved', 0)})", callback_data=f"a:s:ls:{product_id}:r:0"),
                InlineKeyboardButton(text=f"✅ Sold ({c['sold']})", callback_data=f"a:s:ls:{product_id}:s:0"),
            ],
            [InlineKeyboardButton(text="🔍 Search eSIM (or redeem code)", callback_data="a:find")],
            [InlineKeyboardButton(text="🧹 Clear ALL Unused Stock", callback_data=f"a:s:clr:{product_id}")],
            [InlineKeyboardButton(text="⬅️ Back to Stock", callback_data="a:stock")],
        ]
    )


# ---------------------- Single-eSIM keyboards ----------------------

_KIND_TITLES = {"a": "🟢 Available", "r": "🔒 Reserved for redeem", "d": "🚫 Disabled", "s": "✅ Sold"}


def stock_item_label(item: dict[str, Any]) -> str:
    """Compact one-line label that makes a faulty eSIM easy to recognise."""
    if item.get("disabled"):
        icon = "🚫"
    elif item["status"] == "SOLD":
        icon = "✅"
    elif item.get("reserve_for_redeem"):
        icon = "🔒"
    else:
        icon = "🟢"
    if item.get("doc_file_id"):
        fname = (item.get("doc_file_name") or "file").strip()
        shown = f"📁 {fname[:24]}"
    elif item["item_type"] == "TEXT" and item.get("qr_text"):
        code = item["qr_text"]
        shown = code if len(code) <= 26 else f"{code[:10]}…{code[-12:]}"
    else:
        cap = (item.get("caption") or "").strip()
        shown = f"📷 {cap[:20]}" if cap else "📷 photo"
    extra = f" · #{item['order_code']}" if item.get("order_code") and item["status"] == "SOLD" else ""
    flags = ("📝" if item.get("admin_note") else "") + ("🔑" if item.get("activation_code") else "")
    return f"{icon} #{item['id']} {shown}{extra} {flags}".strip()[:60]


def admin_stock_items_kb(
    items: list[dict[str, Any]], product_id: int, kind: str, page: int, total: int, per_page: int = 8
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = [
        [InlineKeyboardButton(text=stock_item_label(it), callback_data=f"a:i:v:{it['id']}")] for it in items
    ]
    pages = max(1, -(-total // per_page))
    nav: list[InlineKeyboardButton] = []
    if page > 0:
        nav.append(InlineKeyboardButton(text="◀️", callback_data=f"a:s:ls:{product_id}:{kind}:{page - 1}"))
    nav.append(InlineKeyboardButton(text=f"{page + 1}/{pages}", callback_data=f"a:s:ls:{product_id}:{kind}:{page}"))
    if page + 1 < pages:
        nav.append(InlineKeyboardButton(text="▶️", callback_data=f"a:s:ls:{product_id}:{kind}:{page + 1}"))
    rows.append(nav)
    rows.append(
        [
            InlineKeyboardButton(text="🔍 Search", callback_data="a:find"),
            InlineKeyboardButton(text="⬅️ Stock", callback_data=f"a:s:v:{product_id}"),
        ]
    )
    return InlineKeyboardMarkup(rows)


def admin_search_results_kb(items: list[dict[str, Any]]) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(text=stock_item_label(it), callback_data=f"a:i:v:{it['id']}")] for it in items]
    rows.append(
        [
            InlineKeyboardButton(text="🔍 Search Again", callback_data="a:find"),
            InlineKeyboardButton(text="⬅️ Admin Menu", callback_data="a:home"),
        ]
    )
    return InlineKeyboardMarkup(rows)


def admin_item_detail_kb(item: dict[str, Any], back_cb: str) -> InlineKeyboardMarkup:
    iid = item["id"]
    rows: list[list[InlineKeyboardButton]] = []
    sold = item["status"] == "SOLD"
    if not sold:
        toggle = (
            InlineKeyboardButton(text="✅ Re-enable", callback_data=f"a:i:tg:{iid}")
            if item.get("disabled")
            else InlineKeyboardButton(text="🚫 Disable (keep, never sell)", callback_data=f"a:i:tg:{iid}")
        )
        rows.append([toggle])
        reserve = (
            InlineKeyboardButton(text="🔓 Unreserve (Public Sale)", callback_data=f"a:i:rs:{iid}")
            if item.get("reserve_for_redeem")
            else InlineKeyboardButton(text="🔒 Reserve for Redeem", callback_data=f"a:i:rs:{iid}")
        )
        rows.append([reserve])
        if not item.get("redeem_used_at"):
            rows.append(
                [
                    InlineKeyboardButton(text="🎟️ Show Redeem Code", callback_data=f"a:i:rc:{iid}"),
                    InlineKeyboardButton(text="♻️ Regenerate Code", callback_data=f"a:i:rg:{iid}"),
                ]
            )
        rows.append([InlineKeyboardButton(text="🗑️ Delete this Item", callback_data=f"a:i:del:{iid}")])
    elif not item.get("disabled") and item.get("order_id"):
        rows.append([InlineKeyboardButton(text="🔄 Replace for customer (send new item)", callback_data=f"a:i:rep:{iid}")])
    rows.append(
        [
            InlineKeyboardButton(text="📝 Admin Note", callback_data=f"a:i:note:{iid}"),
            InlineKeyboardButton(text="🔑 Activation Code", callback_data=f"a:i:act:{iid}"),
        ]
    )
    rows.append([InlineKeyboardButton(text="👁️ Preview Item", callback_data=f"a:i:img:{iid}")])
    rows.append([InlineKeyboardButton(text="⬅️ Back", callback_data=back_cb)])
    return InlineKeyboardMarkup(rows)


def admin_item_delete_confirm_kb(item_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(text="✅ Yes, Delete", callback_data=f"a:i:delc:{item_id}"),
                InlineKeyboardButton(text="❌ Cancel", callback_data=f"a:i:v:{item_id}"),
            ]
        ]
    )


def admin_item_replace_confirm_kb(item_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(text="✅ Yes, Replace", callback_data=f"a:i:repc:{item_id}"),
                InlineKeyboardButton(text="❌ Cancel", callback_data=f"a:i:v:{item_id}"),
            ]
        ]
    )


def admin_clear_stock_confirm_kb(product_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(text="✅ Confirm Clear", callback_data=f"a:s:clrc:{product_id}"),
                InlineKeyboardButton(text="❌ Cancel", callback_data=f"a:s:v:{product_id}"),
            ]
        ]
    )


def admin_upload_done_kb(product_id: int, batch_tag: str = "") -> InlineKeyboardMarkup:
    tag_lbl = f"🏷️ Batch: {batch_tag[:20]}" if batch_tag else "🏷️ Set Batch Tag (Optional)"
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton(text=tag_lbl, callback_data=f"a:s:tag:{product_id}")],
            [InlineKeyboardButton(text="✅ Done Uploading", callback_data=f"a:s:done:{product_id}")],
        ]
    )


def admin_cancel_input_kb(back_cb: str = "a:home") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton(text="❌ Cancel", callback_data=f"a:can:{back_cb}")]]
    )


def reupload_proof_kb(order_id: int, lang: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton(text=t("btn_send_proof", lang), callback_data=f"o:prf:{order_id}")],
            [InlineKeyboardButton(text=t("btn_cancel_order", lang), callback_data=f"o:can:{order_id}")],
        ]
    )


def admin_manual_review_kb(order_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton(text="✅ Kubali & Tuma Bidhaa", callback_data=f"a:man:ok:{order_id}")],
            [InlineKeyboardButton(text="📩 Omba SMS ya Selcom Tena", callback_data=f"a:man:re:{order_id}")],
            [InlineKeyboardButton(text="✍️ Andika Ujumbe / Omba Nyongeza", callback_data=f"a:man:msg:{order_id}")],
            [InlineKeyboardButton(text="❌ Kataa Malipo", callback_data=f"a:man:no:{order_id}")],
        ]
    )


def admin_manual_reject_reasons_kb(order_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton(text="🔍 SMS haijakamilika / haionekani", callback_data=f"a:man:rj:{order_id}:blurry")],
            [InlineKeyboardButton(text="💸 Kiasi pungufu", callback_data=f"a:man:rj:{order_id}:underpaid")],
            [InlineKeyboardButton(text="🚫 Muamala haujafika", callback_data=f"a:man:rj:{order_id}:not_received")],
            [InlineKeyboardButton(text="✍️ Andika Sababu Yako", callback_data=f"a:man:rjc:{order_id}")],
            [InlineKeyboardButton(text="❌ Kataa (bila sababu maalum)", callback_data=f"a:man:rj:{order_id}:other")],
            [InlineKeyboardButton(text="⬅️ Rudi Nyuma", callback_data=f"a:man:bk:{order_id}")],
        ]
    )


def admin_pending_kb(
    no_stock_orders: list[dict[str, Any]],
    stuck_orders: list[dict[str, Any]] | None = None,
    awaiting_orders: list[dict[str, Any]] | None = None,
    is_owner: bool = True,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for o in (awaiting_orders or [])[:10]:
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"🖼 Review #{o['order_code']} ({int(o.get('expected_amount_tzs') or 0):,} TZS)",
                    callback_data=f"a:man:v:{o['id']}",
                )
            ]
        )
    for o in (stuck_orders or [])[:10]:
        s_row = [
            InlineKeyboardButton(
                text=f"🔁 Retry #{o['order_code']}",
                callback_data=f"a:rty:{o['id']}",
            )
        ]
        if is_owner:
            s_row.append(
                InlineKeyboardButton(
                    text="💸 Refund & Free Stock",
                    callback_data=f"a:stkrf:{o['id']}",
                )
            )
        rows.append(s_row)
    for o in no_stock_orders[:15]:
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"🚀 Deliver #{o['order_code']} Now",
                    callback_data=f"a:ful:{o['id']}",
                )
            ]
        )
        if is_owner:
            rows.append(
                [
                    InlineKeyboardButton(
                        text=f"💸 Refund #{o['order_code']} → Wallet",
                        callback_data=f"a:rfw:{o['id']}",
                    )
                ]
            )
    rows.append([InlineKeyboardButton(text="🔄 Refresh", callback_data="a:pend")])
    rows.append([InlineKeyboardButton(text="⬅️ Admin Menu", callback_data="a:home")])
    return InlineKeyboardMarkup(rows)


def admin_item_regen_confirm_kb(item_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(text="✅ Yes, Regenerate", callback_data=f"a:i:rgc:{item_id}"),
                InlineKeyboardButton(text="❌ Cancel", callback_data=f"a:i:v:{item_id}"),
            ]
        ]
    )






def admin_country_lock_kb(
    product_id: int, current_prefixes: str = "", *, prefix: str = "a:p", back_cb: str | None = None, back_label: str = "⬅️ Rudi"
) -> InlineKeyboardMarkup:
    cur = (current_prefixes or "").strip()
    lbl = lambda t, c: f"✅ {t}" if cur == c else t
    b_cb = back_cb or (f"a:p:v:{product_id}" if prefix == "a:p" else ("a:cp" if prefix == "a:cp" else "a:prods"))
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(text=lbl("🌍 Global (Wote — Hakuna Lock)", ""), callback_data=f"{prefix}:lks:{product_id}:global")],
        [
            InlineKeyboardButton(text=lbl("🔒 🇹🇿 TZ Pekee", "+255"), callback_data=f"{prefix}:lks:{product_id}:+255"),
            InlineKeyboardButton(text=lbl("🚫 Except 🇹🇿 TZ", "!+255"), callback_data=f"{prefix}:lks:{product_id}:!+255"),
        ],
        [
            InlineKeyboardButton(text="🔒 Chagua Nchi (Allow) 🌍", callback_data=f"{prefix}:lkr:{product_id}:a"),
            InlineKeyboardButton(text="🚫 Zuia Nchi (Except) 🌍", callback_data=f"{prefix}:lkr:{product_id}:b"),
        ],
        [
            InlineKeyboardButton(text="✏️ Andika (Allow)", callback_data=f"{prefix}:lkc:{product_id}"),
            InlineKeyboardButton(text="✏️ Andika (Except)", callback_data=f"{prefix}:lkb:{product_id}"),
        ],
        [InlineKeyboardButton(text=back_label, callback_data=b_cb)],
    ])


def admin_country_regions_kb(product_id: int, mode: str, *, prefix: str = "a:p") -> InlineKeyboardMarkup:
    from app.country_lock import REGION_LABELS
    items = list(REGION_LABELS.items())
    rows: list[list[InlineKeyboardButton]] = []
    for i in range(0, len(items), 2):
        rows.append([
            InlineKeyboardButton(text=title, callback_data=f"{prefix}:lkp:{product_id}:{mode}:{rk}:0")
            for rk, title in items[i:i+2]
        ])
    rows.append([InlineKeyboardButton(text="⬅️ Rudi Country Lock", callback_data=f"{prefix}:lk:{product_id}")])
    return InlineKeyboardMarkup(rows)


def admin_country_page_kb(
    product_id: int, mode: str, region: str, page: int, current_prefixes: str = "", per_page: int = 12, *, prefix: str = "a:p"
) -> InlineKeyboardMarkup:
    from app.country_lock import REGION_COUNTRIES, parse_country_lock
    countries = REGION_COUNTRIES.get(region, [])
    cur_mode, cur_list = parse_country_lock(current_prefixes)
    selected = set(cur_list) if cur_mode == ("block" if mode == "b" else "allow") else set()
    total_pages = max(1, (len(countries) + per_page - 1) // per_page)
    page = max(0, min(page, total_pages - 1))
    chunk = countries[page * per_page : (page + 1) * per_page]
    rows: list[list[InlineKeyboardButton]] = []
    for i in range(0, len(chunk), 2):
        rows.append([
            InlineKeyboardButton(
                text=f"{'✅ ' if code in selected else ''}{flag} {name}",
                callback_data=f"{prefix}:lkt:{product_id}:{mode}:{region}:{page}:{code}",
            )
            for code, flag, name, _ in chunk[i:i+2]
        ])
    if total_pages > 1:
        nav = []
        if page > 0:
            nav.append(InlineKeyboardButton(text="◀️ Nyuma", callback_data=f"{prefix}:lkp:{product_id}:{mode}:{region}:{page-1}"))
        nav.append(InlineKeyboardButton(text=f"📄 {page+1}/{total_pages}", callback_data=f"{prefix}:lkp:{product_id}:{mode}:{region}:{page}"))
        if page + 1 < total_pages:
            nav.append(InlineKeyboardButton(text="Mbele ▶️", callback_data=f"{prefix}:lkp:{product_id}:{mode}:{region}:{page+1}"))
        rows.append(nav)
    rows.append([
        InlineKeyboardButton(text="🌍 Kanda Nyingine", callback_data=f"{prefix}:lkr:{product_id}:{mode}"),
        InlineKeyboardButton(text="✅ Nimemaliza", callback_data=f"{prefix}:lk:{product_id}"),
    ])
    return InlineKeyboardMarkup(rows)

def _inject_admin_vendors_btn(kb: InlineKeyboardMarkup, is_owner: bool = True) -> InlineKeyboardMarkup:
    if not is_owner or not hasattr(kb, "inline_keyboard"):
        return kb
    rows = [list(r) for r in kb.inline_keyboard]
    if any(getattr(b, "callback_data", None) == "vrev:list:ALL:0" for r in rows for b in r):
        return kb
    btn = InlineKeyboardButton(text="🏪 Maduka & Mapato (Vendors)", callback_data="vrev:list:ALL:0")
    ins_at = len(rows)
    for idx, r in enumerate(rows):
        cbs = [str(getattr(b, "callback_data", "") or "") for b in r]
        if any(cb.startswith(("va:", "a:rep", "a:m:sales", "a:m:mkt", "a:m:growth")) for cb in cbs):
            ins_at = idx + 1
            break
    if ins_at == len(rows) and rows:
        last_cbs = [str(getattr(b, "callback_data", "") or "") for b in rows[-1]]
        if any(cb in ("m:home", "a:close") for cb in last_cbs):
            ins_at = len(rows) - 1
    rows.insert(ins_at, [btn])
    return InlineKeyboardMarkup(rows)
