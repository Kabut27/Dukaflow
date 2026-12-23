"""Owner-only in-Telegram Store & Payment Setup (Hot-Reload + Encrypted Secrets)."""
from __future__ import annotations

import asyncio
import logging
import re
from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from app.config import apply_db_overrides, encrypt_secret, mask_secret
from app.handlers.audit import record_audit
from app.locales import esc

logger = logging.getLogger(__name__)

_BEP20_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")

_SENSITIVE_PAYOUT_FIELDS = {
    "binance_pay_id",
    "usdt_bep20_address",
    "selcom_lipa_number",
    "binance_api_key",
    "binance_api_secret",
    "dalipay_public_key",
    "dalipay_secret_key",
    "dalipay_callback_secret",
    "dalipay_base_url",
    "xui_url",
    "xui_api_token",
    "webhook_domain",
    "selcom_sms_webhook_secret",
}


async def _notify_owners_security(bot, settings, actor, label: str, old_val: str, new_val: str) -> None:
    who = f"@{actor.username}" if getattr(actor, "username", None) else (getattr(actor, "full_name", "") or str(actor.id))
    alert = (
        "🚨 <b>SECURITY ALERT — Payment Settings Changed</b>\n\n"
        "<blockquote>"
        f"⚙️ <b>Field:</b> {label}\n"
        f"👤 <b>By:</b> {esc(who)} (<code>{actor.id}</code>)\n"
        f"📤 <b>Before:</b> <code>{esc(old_val)}</code>\n"
        f"📥 <b>After:</b> <code>{esc(new_val)}</code>"
        "</blockquote>\n"
        "<i>If you did NOT authorize this change, revoke your bot/Telegram session immediately!</i>"
    )
    for aid in settings.admin_ids:
        try:
            await bot.send_message(chat_id=aid, text=alert, parse_mode=ParseMode.HTML)
        except TelegramError as exc:
            logger.warning("Failed to send security alert to owner %s: %s", aid, exc)

# Field metadata: (db_key, label, is_secret, hint, back_section)
FIELDS: dict[str, tuple[str, str, bool, str, str]] = {
    "store_name": (
        "cfg:store_name",
        "🏪 Store Name",
        False,
        "Send your new Store Name (e.g. <code>Global eSIM Store</code>).",
        "store",
    ),
    "welcome_message": (
        "cfg:welcome_message",
        "💬 Welcome Message",
        False,
        "Tuma <b>Welcome Message</b> mpya itakayoonekana mteja akibonyeza <code>/start</code> (hadi herufi 1800), au andika <code>CLEAR</code> kurudisha ya awali.",
        "store",
    ),
    "turnstile_site_key": (
        "cfg:turnstile_site_key",
        "🛡️ Cloudflare Site Key",
        False,
        "Tuma <b>Cloudflare Turnstile Site Key</b> (mf. <code>0x4AAAAAAA...</code>), au andika <code>CLEAR</code> kuzima CAPTCHA.",
        "store",
    ),
    "turnstile_secret_key": (
        "cfg:turnstile_secret_key",
        "🔑 Cloudflare Secret Key",
        True,
        "Tuma <b>Cloudflare Turnstile Secret Key</b> (hii itahifadhiwa kwa usimbaji / encrypted), au andika <code>CLEAR</code> kuifuta.",
        "store",
    ),
    "support_contact": (
        "cfg:support_contact",
        "💬 Support Contact",
        False,
        "Andika jina la msaada ndani ya bot (mf. <code>Live Support (ndani ya Bot)</code>). Epuka kuweka @username yako binafsi ili wateja watumie bot pekee.",
        "store",
    ),
    "order_expire_minutes": (
        "cfg:order_expire_minutes",
        "⏱️ Order Expiry (minutes)",
        False,
        "Send minutes before an unpaid Binance order expires (<code>5</code> to <code>120</code>).",
        "store",
    ),
    "low_stock_threshold": (
        "cfg:low_stock_threshold",
        "📉 Low-Stock Alert Threshold",
        False,
        "Alert owner when product stock drops to or below this number (<code>1</code> to <code>1000</code>).",
        "store",
    ),
    "binance_pay_id": (
        "cfg:binance_pay_id",
        "💛 Binance Pay ID",
        False,
        "Send your numeric <b>Binance Pay ID</b> (or type <code>CLEAR</code> to remove).",
        "binance",
    ),
    "binance_pay_nickname": (
        "cfg:binance_pay_nickname",
        "🏷️ Binance Pay Nickname",
        False,
        "Send the recipient nickname shown to buyers on Binance Pay.",
        "binance",
    ),
    "usdt_bep20_address": (
        "cfg:usdt_bep20_address",
        "🟡 USDT BEP20 Address",
        False,
        "Send your <b>BEP20 (BSC)</b> wallet address starting with <code>0x</code> (42 chars), or type <code>CLEAR</code>.",
        "binance",
    ),
    "binance_api_key": (
        "cfg:binance_api_key",
        "🔑 Binance API Key",
        True,
        "Paste your <b>Read-Only Binance API Key</b> (or type <code>CLEAR</code>).\n"
        "🔐 <i>Your message will be auto-deleted immediately and stored encrypted.</i>",
        "binance",
    ),
    "binance_api_secret": (
        "cfg:binance_api_secret",
        "🔐 Binance API Secret",
        True,
        "Paste your <b>Binance API Secret</b> (or type <code>CLEAR</code>).\n"
        "🔐 <i>Your message will be auto-deleted immediately and stored encrypted.</i>",
        "binance",
    ),
    "selcom_lipa_number": (
        "cfg:selcom_lipa_number",
        "🇹🇿 Selcom Lipa Namba",
        False,
        "Send your numeric <b>Selcom Lipa Namba</b> (e.g. <code>70001264</code>), or type <code>CLEAR</code>.",
        "selcom",
    ),
    "webhook_domain": (
        "cfg:webhook_domain",
        "🌐 Webhook Domain",
        False,
        "Tuma <b>Domain</b> yako ya seva (mfano <code>g.rayoo.uk</code> au <code>https://pay.example.com</code>), au andika <code>CLEAR</code>.\n"
        "<i>Inatumika kuunda Webhook URL za Selcom SMS na Dalipay.</i>",
        "selcom",
    ),
    "selcom_sms_webhook_secret": (
        "cfg:selcom_sms_webhook_secret",
        "🔑 Selcom SMS Webhook Secret",
        True,
        "Bandika <b>Secret Token</b> ya MacroDroid / SMS Forwarder (angalau herufi 12, bila nafasi), au andika <code>CLEAR</code>.\n"
        "🔐 <i>Ujumbe wako utafutwa papo hapo na kuhifadhiwa kwa encryption.</i>",
        "selcom",
    ),
    "dalipay_public_key": (
        "cfg:dalipay_public_key",
        "🔑 Dalipay Public Key",
        True,
        "Bandika <b>Dalipay Public Key</b> (<code>gw_pk_test_...</code> au <code>gw_pk_production_...</code>), au andika <code>CLEAR</code>.\n"
        "🔐 <i>Ujumbe wako utafutwa papo hapo na kuhifadhiwa kwa encryption.</i>",
        "dalipay",
    ),
    "dalipay_secret_key": (
        "cfg:dalipay_secret_key",
        "🔐 Dalipay Secret Key",
        True,
        "Bandika <b>Dalipay Secret Key</b> (<code>gw_sk_test_...</code> au <code>gw_sk_production_...</code>), au andika <code>CLEAR</code>.\n"
        "🔐 <i>Ujumbe wako utafutwa papo hapo na kuhifadhiwa kwa encryption.</i>",
        "dalipay",
    ),
    "dalipay_callback_secret": (
        "cfg:dalipay_callback_secret",
        "🛡️ Dalipay Callback Secret",
        True,
        "Bandika <b>Callback Secret</b> kutoka Dalipay Settings (kwa uhakiki wa <code>X-Signature</code> HMAC-SHA256), au andika <code>CLEAR</code>.\n"
        "🔐 <i>Ujumbe wako utafutwa papo hapo na kuhifadhiwa kwa encryption.</i>",
        "dalipay",
    ),
    "dalipay_base_url": (
        "cfg:dalipay_base_url",
        "🌐 Dalipay API Base URL",
        False,
        "Tuma Base URL ya Dalipay (default: <code>https://app.dalipay.co.tz</code>), au andika <code>CLEAR</code> kurudisha default.",
        "dalipay",
    ),
    "xui_url": ("cfg:xui_url", "🌐 3x-ui Panel URL", False,
        "Send your 3x-ui base URL (e.g. <code>https://panel.example.com:2053/path</code>), or type <code>CLEAR</code>.", "xui"),
    "xui_user": ("cfg:xui_user", "👤 3x-ui Username", False,
        "Send your 3x-ui login username, or type <code>CLEAR</code>.", "xui"),
    "xui_api_token": ("cfg:xui_api_token", "🔑 3x-ui API Token (Bearer)", True,
        "Paste your 3x-ui v3.x Admin API Token from <b>Settings → Security → API Token</b> (auto-deleted &amp; encrypted), or type <code>CLEAR</code>.", "xui"),
    "xui_pass": ("cfg:xui_pass", "🔐 3x-ui Password", True,
        "Send your 3x-ui login password (auto-deleted &amp; encrypted), or type <code>CLEAR</code>.", "xui"),
    "xui_inbound_id": ("cfg:xui_inbound_id", "📥 Default Inbound ID", False,
        "Send numeric Inbound ID from 3x-ui (e.g. <code>1</code>).", "xui"),
    "xui_host": ("cfg:xui_host", "📡 Client Connect Host", False,
        "Send client connect domain/IP (e.g. <code>vpn.example.com</code>), or <code>CLEAR</code>.", "xui"),
    "xui_port": ("cfg:xui_port", "🔌 Client Port", False,
        "Send client port (e.g. <code>443</code>).", "xui"),
    "xui_protocol": ("cfg:xui_protocol", "🛡️ Protocol", False,
        "Send <code>vless</code>, <code>vmess</code>, or <code>trojan</code>.", "xui"),
    "xui_trial_cfg": ("cfg:xui_trial_cfg", "🎁 3x-ui Free Trial Config", False,
        "Send Trial config in one line:\n"
        "<code>InboundID | GB | Hours | Protocol | Host | SNI | Port</code>\n\n"
        "• <b>Short (uses Setup defaults):</b> <code>103 | 0.5 | 24</code>\n"
        "• <b>Full:</b> <code>103 | 0.5 | 12 | vmess | saily.com | g.rayoo.uk | 443</code>\n"
        "• GB must be <code>0.05–100</code>, Hours <code>1–720</code>. Use <code>DEFAULT</code> on optional fields to inherit Setup.",
        "xui_trial"),
    "xui_trial_max": ("cfg:xui_trial_max_per_user", "🔢 Max Trials per User", False,
        "Send maximum total Free Trials a single Telegram user can claim across different products "
        "(e.g. <code>3</code>, or <code>0</code> for unlimited products; range <code>0–50</code>).",
        "xui_trial"),
}


def _deps(context: ContextTypes.DEFAULT_TYPE):
    return (
        context.application.bot_data["db"],
        context.application.bot_data["settings"],
        context.application.bot_data["binance"],
    )


async def _safe_edit(query, text: str, kb: InlineKeyboardMarkup) -> None:
    try:
        await query.edit_message_text(text=text, parse_mode=ParseMode.HTML, reply_markup=kb)
    except TelegramError as exc:
        if "not modified" not in str(exc).lower():
            logger.warning("setup _safe_edit error: %s", exc)


async def _reload_runtime(db, settings, binance, xui=None, dalipay=None, application=None) -> None:
    raw = await db.get_all_settings_prefix("cfg:")
    apply_db_overrides(settings, raw, db.redeem)
    if binance is not None and hasattr(binance, "update_credentials"):
        binance.update_credentials(settings.binance_api_key, settings.binance_api_secret)
    if xui is not None and hasattr(xui, "update_config"):
        xui.update_config(settings.xui_url, settings.xui_user, settings.xui_pass, getattr(settings, "xui_api_token", ""))
    if dalipay is not None and hasattr(dalipay, "update_credentials"):
        dalipay.update_credentials(
            getattr(settings, "dalipay_base_url", "https://app.dalipay.co.tz"),
            getattr(settings, "dalipay_public_key", ""),
            getattr(settings, "dalipay_secret_key", ""),
            getattr(settings, "dalipay_callback_secret", ""),
        )
    if application is not None and hasattr(application, "bot"):
        try:
            from app.main import ensure_webhook_server, sync_webapp_menu_button
            await ensure_webhook_server(application)
            await sync_webapp_menu_button(application.bot, settings)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Hot-start webhook server skipped: %s", exc)


def _render_home(settings) -> tuple[str, InlineKeyboardMarkup]:
    methods = settings.enabled_payment_methods()
    b_api = "✅ Set" if (settings.binance_api_key and settings.binance_api_secret) else "⬜ Not set"
    b_pay = "🟢 ON" if "BINANCE_PAY" in methods else ("🔴 OFF" if settings.binance_pay_id else "⬜ Not set")
    b_bep = "🟢 ON" if "BEP20" in methods else ("🔴 OFF" if settings.usdt_bep20_address else "⬜ Not set")
    from app.dalipay import detect_environment as _dp_env
    dp_env = _dp_env(getattr(settings, "dalipay_public_key", ""), getattr(settings, "dalipay_secret_key", ""))
    if "DALIPAY" in methods:
        dp_st = f"🟢 ON ({'🧪 TEST' if dp_env == 'TEST' else 'LIVE'})"
    elif dp_env != "UNCONFIGURED":
        dp_st = f"🔴 OFF ({dp_env})"
    else:
        dp_st = "⬜ Not set"
    sel = (
        "🟢 ON"
        if "SELCOM_LIPA" in methods
        else ("⏸️ Replaced by Dalipay" if ("DALIPAY" in methods and settings.selcom_lipa_number) else ("🔴 OFF" if settings.selcom_lipa_number else "⬜ Not set"))
    )

    text = (
        "🔧 <b>Store &amp; Payment Setup</b>\n\n"
        "<blockquote>"
        f"🏪 <b>Store:</b> {esc(settings.store_name)}\n"
        f"💬 <b>Support:</b> {esc(settings.support_contact)}\n"
        f"🔑 <b>Binance API:</b> {b_api}\n"
        f"💛 <b>Binance Pay:</b> {b_pay}\n"
        f"🟡 <b>USDT BEP20:</b> {b_bep}\n"
        f"🇹🇿 <b>Dalipay AutoPay:</b> {dp_st}\n"
        f"📟 <b>Selcom (Legacy):</b> {sel}\n"
        "</blockquote>\n"
        "<i>Changes apply immediately (Hot-Reload) — no VPS restart needed.</i>"
    )
    kb = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("🏪 Store Identity", callback_data="cfg:sec:store"),
                InlineKeyboardButton("💛 Binance Setup", callback_data="cfg:sec:binance"),
            ],
            [
                InlineKeyboardButton("🇹🇿 Dalipay AutoPay", callback_data="cfg:sec:dalipay"),
                InlineKeyboardButton("🚀 3x-ui VPN API", callback_data="cfg:sec:xui"),
            ],
            [
                InlineKeyboardButton("📟 Selcom (Legacy)", callback_data="cfg:sec:selcom"),
                InlineKeyboardButton("🧪 Test Binance API", callback_data="cfg:test:binance"),
            ],
            [InlineKeyboardButton("⬅️ Back to System", callback_data="a:cat:sys")],
        ]
    )
    return text, kb


def _render_store(settings) -> tuple[str, InlineKeyboardMarkup]:
    text = (
        "🏪 <b>Store Identity &amp; Limits</b>\n\n"
        "<blockquote>"
        f"🏷️ <b>Store Name:</b> {esc(settings.store_name)}\n"
        f"💬 <b>Support Contact:</b> {esc(settings.support_contact)}\n"
        f"⏱️ <b>Order Expiry:</b> {settings.order_expire_minutes} min\n"
        f"📉 <b>Low-Stock Alert:</b> ≤ {settings.low_stock_threshold} left"
        f"\n💬 <b>Welcome Message:</b> {'✅ Custom (' + str(len(getattr(settings, 'welcome_message', ''))) + ' chars)' if getattr(settings, 'welcome_message', '') else 'Default'}"
        f"\n🛡️ <b>Cloudflare Turnstile:</b> {'✅ Active' if (getattr(settings, 'turnstile_site_key', '') and getattr(settings, 'turnstile_secret_key', '')) else ('⚠️ Incomplete (weka zote 2)' if (getattr(settings, 'turnstile_site_key', '') or getattr(settings, 'turnstile_secret_key', '')) else 'Off')}"
        "</blockquote>"
    )
    kb = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("✏️ Store Name", callback_data="cfg:ed:store_name"),
                InlineKeyboardButton("✏️ Support Contact", callback_data="cfg:ed:support_contact"),
            ],
            [
                InlineKeyboardButton("⏱️ Order Expiry", callback_data="cfg:ed:order_expire_minutes"),
                InlineKeyboardButton("📉 Low-Stock Limit", callback_data="cfg:ed:low_stock_threshold"),
            ],
            [InlineKeyboardButton("💬 Welcome Message", callback_data="cfg:ed:welcome_message")],
            [InlineKeyboardButton("🛡️ CF Site Key", callback_data="cfg:ed:turnstile_site_key"), InlineKeyboardButton("🔑 CF Secret Key", callback_data="cfg:ed:turnstile_secret_key")],
            [InlineKeyboardButton("⬅️ Back to Setup", callback_data="cfg:home")],
        ]
    )
    return text, kb


def _render_binance(settings) -> tuple[str, InlineKeyboardMarkup]:
    pay_state = "🟢 ON" if settings.enable_binance_pay else "🔴 OFF"
    bep_state = "🟢 ON" if settings.enable_bep20 else "🔴 OFF"
    text = (
        "💛 <b>Binance Pay &amp; BEP20 Setup</b>\n\n"
        "<blockquote>"
        f"💛 <b>Binance Pay:</b> {pay_state} · ID: <code>{esc(settings.binance_pay_id or 'Not set')}</code>\n"
        f"🏷️ <b>Pay Nickname:</b> {esc(settings.binance_pay_nickname or '-')}\n"
        f"🟡 <b>BEP20:</b> {bep_state} · <code>{esc(mask_secret(settings.usdt_bep20_address) if settings.usdt_bep20_address else 'Not set')}</code>\n"
        f"🔑 <b>API Key:</b> <code>{esc(mask_secret(settings.binance_api_key))}</code>\n"
        f"🔐 <b>API Secret:</b> <code>{esc(mask_secret(settings.binance_api_secret))}</code>"
        "</blockquote>\n"
        "<i>API keys are encrypted in SQLite and your chat message is auto-deleted.</i>"
    )
    kb = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(f"Binance Pay: {pay_state}", callback_data="cfg:tg:binance_pay"),
                InlineKeyboardButton(f"BEP20: {bep_state}", callback_data="cfg:tg:bep20"),
            ],
            [
                InlineKeyboardButton("✏️ Pay ID", callback_data="cfg:ed:binance_pay_id"),
                InlineKeyboardButton("✏️ Pay Nickname", callback_data="cfg:ed:binance_pay_nickname"),
            ],
            [InlineKeyboardButton("✏️ USDT BEP20 Address", callback_data="cfg:ed:usdt_bep20_address")],
            [
                InlineKeyboardButton("🔑 Set API Key", callback_data="cfg:ed:binance_api_key"),
                InlineKeyboardButton("🔐 Set API Secret", callback_data="cfg:ed:binance_api_secret"),
            ],
            [InlineKeyboardButton("🧪 Test Binance Connection", callback_data="cfg:test:binance")],
            [InlineKeyboardButton("⬅️ Back to Setup", callback_data="cfg:home")],
        ]
    )
    return text, kb


def _resolve_webhook_domain(settings) -> str:
    from urllib.parse import urlsplit as _us
    dom = str(getattr(settings, "webhook_domain", "") or "").strip()
    if dom:
        return dom
    xui_u = str(getattr(settings, "xui_url", "") or "").strip()
    if xui_u:
        host_x = _us(xui_u).netloc.split(":")[0].strip()
        if host_x:
            return host_x
    return ""


def _render_selcom(settings) -> tuple[str, InlineKeyboardMarkup]:
    sel_state = "🟢 ON" if settings.enable_selcom else "🔴 OFF"
    dom = _resolve_webhook_domain(settings)
    sms_url = f"https://{dom}/webhook/selcom-sms" if dom else "https://<YOUR_DOMAIN>/webhook/selcom-sms"
    sec = str(getattr(settings, "selcom_sms_webhook_secret", "") or "")
    text = (
        "🇹🇿 <b>Selcom Lipa Namba &amp; SMS Webhook Setup</b>\n\n"
        "<blockquote>"
        f"📍 <b>Status:</b> {sel_state}\n"
        f"🔢 <b>Lipa Namba:</b> <code>{esc(settings.selcom_lipa_number or 'Not set')}</code>\n"
        f"🌐 <b>Webhook Domain:</b> <code>{esc(dom or 'Not set')}</code>\n"
        f"🔑 <b>SMS Secret:</b> <code>{esc(mask_secret(sec))}</code>\n"
        f"🪝 <b>MacroDroid URL:</b>\n<code>{esc(sms_url)}</code>\n"
        "📋 <b>Header:</b> <code>X-Webhook-Secret: &lt;YOUR_SECRET&gt;</code>"
        "</blockquote>"
    )
    kb = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(f"Selcom Lipa: {sel_state}", callback_data="cfg:tg:selcom"),
                InlineKeyboardButton("✏️ Edit Lipa Namba", callback_data="cfg:ed:selcom_lipa_number"),
            ],
            [
                InlineKeyboardButton("🌐 Webhook Domain", callback_data="cfg:ed:webhook_domain:selcom"),
                InlineKeyboardButton("🔑 Set SMS Secret", callback_data="cfg:ed:selcom_sms_webhook_secret"),
            ],
            [
                InlineKeyboardButton("🎲 Generate SMS Secret", callback_data="cfg:gen:selcom_secret"),
                InlineKeyboardButton("📲 SMS Monitor", callback_data="sms:refresh"),
            ],
            [
                InlineKeyboardButton("💱 USDT → TZS Rate", callback_data="a:rate"),
                InlineKeyboardButton("🇹🇿 Selcom QR", callback_data="a:sqr"),
            ],
            [InlineKeyboardButton("⬅️ Back to Setup", callback_data="cfg:home")],
        ]
    )
    return text, kb




def _render_dalipay(settings) -> tuple[str, InlineKeyboardMarkup]:
    from app.dalipay import detect_environment as _dp_env, normalize_base_url as _dp_url
    dp_on = bool(getattr(settings, "enable_dalipay", True))
    pk = getattr(settings, "dalipay_public_key", "")
    sk = getattr(settings, "dalipay_secret_key", "")
    cb = getattr(settings, "dalipay_callback_secret", "")
    base_u = _dp_url(getattr(settings, "dalipay_base_url", ""))
    env_tag = _dp_env(pk, sk)
    env_lbl = {
        "TEST": "🧪 TEST (Simulated — hakuna pesa halisi)",
        "LIVE": "🟢 PRODUCTION (LIVE Mobile Money)",
        "CUSTOM": "🔑 Configured",
        "UNCONFIGURED": "⬜ Keys hazijawekwa bado",
    }.get(env_tag, env_tag)
    _dp_wh_url = str(getattr(settings, "dalipay_webhook_url", "") or "").strip()
    if not _dp_wh_url:
        _x_dom = _resolve_webhook_domain(settings)
        _dp_wh_url = f"https://{_x_dom}/webhook/dalipay" if _x_dom else "https://<YOUR_DOMAIN>/webhook/dalipay"
    st_lbl = "🟢 ON (Inachukua nafasi ya Selcom)" if (dp_on and pk and sk) else ("🔴 OFF" if not dp_on else "🟡 ON (Weka Keys kwanza)")
    text = (
        "🇹🇿 <b>Dalipay AutoPay Setup (Mobile Money USSD Push)</b>\n\n"
        "<blockquote>"
        f"📍 <b>Status:</b> {st_lbl}\n"
        f"⚡ <b>Mode:</b> {env_lbl}\n"
        f"🌐 <b>Base URL:</b> <code>{esc(base_u)}</code>\n"
        f"🔑 <b>Public Key:</b> <code>{esc(mask_secret(pk))}</code>\n"
        f"🔐 <b>Secret Key:</b> <code>{esc(mask_secret(sk))}</code>\n"
        f"🛡️ <b>Callback Secret:</b> <code>{esc(mask_secret(cb))}</code>\n"
        "🪝 <b>Webhook URL (Bandika Dalipay Settings):</b>\n"
        f"<code>{esc(_dp_wh_url)}</code>"
        "</blockquote>\n"
        "<i>Ukiwasha Dalipay ikiwa na Public + Secret Key, inachukua nafasi ya Selcom Lipa Namba moja kwa moja (USSD Push + Webhook + Auto-Poll).</i>"
    )
    kb = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(f"Dalipay: {'🟢 ON' if dp_on else '🔴 OFF'}", callback_data="cfg:tg:dalipay"),
                InlineKeyboardButton("💱 USDT → TZS Rate", callback_data="a:rate"),
            ],
            [
                InlineKeyboardButton("🔑 Set Public Key", callback_data="cfg:ed:dalipay_public_key"),
                InlineKeyboardButton("🔐 Set Secret Key", callback_data="cfg:ed:dalipay_secret_key"),
            ],
            [
                InlineKeyboardButton("🛡️ Set Callback Secret", callback_data="cfg:ed:dalipay_callback_secret"),
                InlineKeyboardButton("🌐 Base URL", callback_data="cfg:ed:dalipay_base_url"),
            ],
            [
                InlineKeyboardButton("🌐 Webhook Domain", callback_data="cfg:ed:webhook_domain:dalipay"),
                InlineKeyboardButton("🧪 Test Dalipay API", callback_data="cfg:test:dalipay"),
            ],
            [InlineKeyboardButton("⬅️ Back to Setup", callback_data="cfg:home")],
        ]
    )
    return text, kb


def _render_xui(settings) -> tuple[str, InlineKeyboardMarkup]:
    has_tok = bool(getattr(settings, "xui_api_token", ""))
    if settings.xui_url and has_tok:
        st = "🟢 Active (🔑 API Token Bearer — v3.x)"
    else:
        st = "⚪ Not configured (Set Panel URL + API Token)"
    txt = (
        f"🚀 <b>3x-ui Auto-VPN API — {esc(settings.store_name)}</b>\n\n"
        "<blockquote>"
        f"Status: <b>{st}</b>\n"
        f"🌐 <b>Panel URL:</b> <code>{esc(settings.xui_url or 'Not set')}</code>\n"
        f"🔑 <b>API Token:</b> <code>{esc(mask_secret(getattr(settings, 'xui_api_token', '')))}</code>\n"
        f"📥 <b>Default Inbound ID:</b> <code>{int(settings.xui_inbound_id or 0)}</code>\n"
        f"📡 <b>Default Host:</b> <code>{esc(settings.xui_host or 'Auto from Panel')}</code> · Port <code>{int(settings.xui_port or 443)}</code>\n"
        f"🛡️ <b>Default Protocol:</b> <code>{esc(settings.xui_protocol or 'vmess')}</code>"
        "</blockquote>\n\n"
        "<i>🔑 <b>API Token Only:</b> Create an Admin-scoped token in 3x-ui → Settings → Security → API Token. No username/password needed.</i>"
    )
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("🔑 Set API Token (Bearer)", callback_data="cfg:ed:xui_api_token")],
        [InlineKeyboardButton("🌐 Panel URL", callback_data="cfg:ed:xui_url"),
         InlineKeyboardButton("📥 Inbound ID", callback_data="cfg:ed:xui_inbound_id")],
        [InlineKeyboardButton("📡 Default Host", callback_data="cfg:ed:xui_host"),
         InlineKeyboardButton("🔌 Default Port", callback_data="cfg:ed:xui_port")],
        [InlineKeyboardButton("🛡️ Protocol", callback_data="cfg:ed:xui_protocol"),
         InlineKeyboardButton("🧪 Test 3x-ui", callback_data="cfg:test:xui")],
        [InlineKeyboardButton(f"🎁 Free Trial: {'🟢 ON' if getattr(settings, 'xui_trial_enabled', False) else '🔴 OFF'}", callback_data="cfg:sec:xui_trial")],
        [InlineKeyboardButton("⬅️ Back to Setup", callback_data="cfg:home")],
    ])
    return txt, kb


def _render_xui_trial(settings, claimed_count: int | None = None) -> tuple[str, InlineKeyboardMarkup]:
    on = bool(getattr(settings, "xui_trial_enabled", False))
    eff_ib = int(getattr(settings, "xui_trial_inbound_id", 0) or settings.xui_inbound_id or 0)
    ib_note = f"{eff_ib}" if getattr(settings, "xui_trial_inbound_id", 0) else f"{eff_ib} (Default)"
    gb_v = float(getattr(settings, "xui_trial_gb", 0.5) or 0.5)
    hrs_v = int(getattr(settings, "xui_trial_hours", 24) or 24)
    proto_v = getattr(settings, "xui_trial_protocol", "") or settings.xui_protocol or "vmess"
    host_v = getattr(settings, "xui_trial_host", "") or settings.xui_host or "Auto from Panel"
    sni_v = getattr(settings, "xui_trial_sni", "") or "Auto"
    port_v = int(getattr(settings, "xui_trial_port", 0) or settings.xui_port or 443)
    cnt_line = f"\n📊 <b>Total Claimed:</b> <code>{claimed_count}</code> users" if claimed_count is not None else ""
    txt = (
        f"🎁 <b>3x-ui Free Trial — {esc(settings.store_name)}</b>\n\n"
        "<blockquote>"
        f"Status: <b>{'🟢 ENABLED' if on else '🔴 DISABLED'}</b>\n"
        f"📥 <b>Inbound ID:</b> <code>{esc(ib_note)}</code>\n"
        f"📦 <b>Data Limit:</b> <code>{gb_v:g} GB</code> · ⏳ <b>Duration:</b> <code>{hrs_v}h</code>\n"
        f"🛡️ <b>Protocol:</b> <code>{esc(proto_v.upper())}</code> · 🔌 <b>Port:</b> <code>{port_v}</code>\n"
        f"📡 <b>Host:</b> <code>{esc(host_v)}</code> · 🔒 <b>SNI:</b> <code>{esc(sni_v)}</code>"
        f"{cnt_line}"
        "</blockquote>\n\n"
        "<i>🔒 Strictly locked 1-per-Telegram-ID in SQLite + tagged with <code>tgId</code> on 3x-ui "
        "(immune to double-clicks, refunds, renewals, or manual client deletion).</i>"
    )
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton(
            f"🎁 Free Trial: {'🟢 ON (Tap to Disable)' if on else '🔴 OFF (Tap to Enable)'}",
            callback_data="cfg:tg:xui_trial",
        )],
        [InlineKeyboardButton("✏️ Edit Trial Config (IB | GB | Hours | Host | Port)", callback_data="cfg:ed:xui_trial_cfg")],
        [InlineKeyboardButton(f"🔢 Max Trials/User: {int(getattr(settings, 'xui_trial_max_per_user', 3) or 0) or 'Unlimited'}", callback_data="cfg:ed:xui_trial_max")],
        [InlineKeyboardButton("⬅️ Back to 3x-ui", callback_data="cfg:sec:xui")],
    ])
    return txt, kb


def _render_section(settings, sec: str) -> tuple[str, InlineKeyboardMarkup]:
    if sec == "store":
        return _render_store(settings)
    if sec == "binance":
        return _render_binance(settings)
    if sec == "selcom":
        return _render_selcom(settings)
    if sec == "dalipay":
        return _render_dalipay(settings)
    if sec == "xui":
        return _render_xui(settings)
    if sec == "xui_trial":
        return _render_xui_trial(settings)
    return _render_home(settings)


async def setup_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    user = update.effective_user
    if not query or not user:
        return
    db, settings, binance = _deps(context)
    if not settings.is_owner(user.id):
        await query.answer("⛔ Owner only.", show_alert=True)
        return
    if query.message and query.message.chat.type != "private":
        await query.answer("Use Setup in private chat.", show_alert=True)
        return

    data = query.data or ""
    if data == "cfg:home":
        context.user_data.pop("admin_state", None)
        await query.answer()
        txt, kb = _render_home(settings)
        await _safe_edit(query, txt, kb)
        return

    if data.startswith("cfg:sec:"):
        context.user_data.pop("admin_state", None)
        sec = data.split(":", 2)[2]
        await query.answer()
        if sec == "xui_trial":
            txt, kb = _render_xui_trial(settings, await db.count_xui_trial_claims())
        else:
            txt, kb = _render_section(settings, sec)
        await _safe_edit(query, txt, kb)
        return

    if data.startswith("cfg:tg:"):
        which = data.split(":", 2)[2]
        toggle_map = {
            "binance_pay": ("cfg:pay_on_binance_pay", settings.enable_binance_pay, "binance"),
            "bep20": ("cfg:pay_on_bep20", settings.enable_bep20, "binance"),
            "selcom": ("cfg:pay_on_selcom", settings.enable_selcom, "selcom"),
            "dalipay": ("cfg:pay_on_dalipay", bool(getattr(settings, "enable_dalipay", True)), "dalipay"),
            "xui_trial": ("cfg:xui_trial_enabled", bool(getattr(settings, "xui_trial_enabled", False)), "xui_trial"),
        }
        if which not in toggle_map:
            await query.answer()
            return
        db_key, cur_val, back_sec = toggle_map[which]
        new_val = not cur_val
        if which == "xui_trial" and new_val:
            eff_ib_chk = int(getattr(settings, "xui_trial_inbound_id", 0) or settings.xui_inbound_id or 0)
            has_pp_trials = bool(await db.list_xui_trial_products())
            if not (settings.xui_url and getattr(settings, "xui_api_token", "") and (eff_ib_chk > 0 or has_pp_trials)):
                await query.answer(
                    "⚠️ Weka kwanza 3x-ui Panel URL, API Token, na Inbound ID kabla ya kuwasha Free Trial.",
                    show_alert=True,
                )
                return
        await db.set_setting(db_key, "1" if new_val else "0")
        await _reload_runtime(db, settings, binance, context.application.bot_data.get("xui"), context.application.bot_data.get("dalipay"), application=context.application)
        await record_audit(db, settings, user, "CFG_TOGGLE", f"{which}={'ON' if new_val else 'OFF'}")
        await query.answer("🟢 Enabled" if new_val else "🔴 Disabled")
        if back_sec == "xui_trial":
            txt, kb = _render_xui_trial(settings, await db.count_xui_trial_claims())
        else:
            txt, kb = _render_section(settings, back_sec)
        await _safe_edit(query, txt, kb)
        return

    if data == "cfg:gen:selcom_secret":
        import secrets as _sec
        old_disp = mask_secret(str(getattr(settings, "selcom_sms_webhook_secret", "") or ""))
        new_sec = _sec.token_urlsafe(24)
        await db.set_setting("cfg:selcom_sms_webhook_secret", "ENC:" + encrypt_secret(new_sec, settings.redeem_secret))
        await _reload_runtime(db, settings, binance, context.application.bot_data.get("xui"), context.application.bot_data.get("dalipay"), application=context.application)
        await record_audit(db, settings, user, "CFG_UPDATE", "selcom_sms_webhook_secret=GENERATED")
        await _notify_owners_security(context.bot, settings, user, "🔑 Selcom SMS Webhook Secret", old_disp, mask_secret(new_sec))
        dom = _resolve_webhook_domain(settings)
        sms_url = f"https://{dom}/webhook/selcom-sms" if dom else "https://<YOUR_DOMAIN>/webhook/selcom-sms"
        await query.answer("🔑 Secret mpya imetengenezwa!")
        try:
            await context.bot.send_message(
                chat_id=user.id,
                text=(
                    "🔑 <b>Selcom SMS Webhook Secret Mpya (Hot-Reloaded)</b>\n\n"
                    "<blockquote>"
                    f"🪝 <b>URL:</b> <code>{esc(sms_url)}</code>\n"
                    "📋 <b>Header Name:</b> <code>X-Webhook-Secret</code>\n"
                    f"🔐 <b>Secret Value:</b> <code>{esc(new_sec)}</code>"
                    "</blockquote>\n"
                    "<i>Bandika kwenye MacroDroid kisha ufute ujumbe huu kwa usalama.</i>"
                ),
                parse_mode=ParseMode.HTML,
            )
        except TelegramError:
            pass
        txt, kb = _render_selcom(settings)
        await _safe_edit(query, txt, kb)
        return

    if data.startswith("cfg:ed:"):
        ed_parts = data.split(":")
        field = ed_parts[2] if len(ed_parts) > 2 else ""
        if field not in FIELDS:
            await query.answer()
            return
        _db_key, label, _is_secret, hint, back_sec = FIELDS[field]
        if len(ed_parts) > 3 and ed_parts[3] in ("store", "binance", "selcom", "dalipay", "xui", "xui_trial"):
            back_sec = ed_parts[3]
        context.user_data["admin_state"] = {"action": "cfg_edit", "field": field, "back_sec": back_sec}
        await query.answer()
        await _safe_edit(
            query,
            f"✏️ <b>Edit {label}</b>\n\n<blockquote>{hint}</blockquote>",
            InlineKeyboardMarkup([[InlineKeyboardButton("❌ Cancel", callback_data=f"cfg:sec:{back_sec}")]]),
        )
        return

    if data == "cfg:test:xui":
        _xc = context.application.bot_data.get("xui")
        if _xc is None or not getattr(_xc, "configured", False):
            await query.answer("⚠️ Set 3x-ui Panel URL + API Token (or Username & Password) first.", show_alert=True)
            return
        await query.answer("🧪 Testing 3x-ui...")
        ok_x, det_x = await asyncio.to_thread(_xc.test_connection)
        m_x = (f"✅ <b>3x-ui Connected!</b>\n<blockquote>{esc(det_x)}</blockquote>" if ok_x
               else f"❌ <b>3x-ui Test Failed</b>\n<blockquote>{esc(det_x)}</blockquote>")
        await _safe_edit(query, m_x, InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Back to 3x-ui Setup", callback_data="cfg:sec:xui")]]))
        return

    if data == "cfg:test:dalipay":
        _dp = context.application.bot_data.get("dalipay")
        if _dp is None or not getattr(_dp, "is_configured", False):
            await query.answer("⚠️ Weka kwanza Dalipay Public Key na Secret Key.", show_alert=True)
            return
        await query.answer("🧪 Inajaribu Dalipay API...")
        ok_d, det_d = await _dp.atest_connection()
        m_d = (
            f"✅ <b>Dalipay API Connected!</b>\n<blockquote>{esc(det_d)}</blockquote>"
            if ok_d
            else f"❌ <b>Dalipay Test Failed</b>\n<blockquote>{esc(det_d)}</blockquote>"
        )
        await _safe_edit(
            query,
            m_d,
            InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Back to Dalipay Setup", callback_data="cfg:sec:dalipay")]]),
        )
        return

    if data == "cfg:test:binance":
        if not settings.binance_api_key or not settings.binance_api_secret:
            await query.answer("⚠️ Set both Binance API Key & Secret first.", show_alert=True)
            return
        await query.answer("🧪 Testing Binance connection...")
        ok, detail = await asyncio.to_thread(binance.test_connection)
        msg_txt = (
            f"✅ <b>Binance Connected!</b>\n<blockquote>{esc(detail)}</blockquote>"
            if ok
            else f"❌ <b>Binance Test Failed</b>\n<blockquote>{esc(detail)}</blockquote>"
        )
        await _safe_edit(
            query,
            msg_txt,
            InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Back to Binance Setup", callback_data="cfg:sec:binance")]]),
        )
        return

    await query.answer()


async def handle_setup_input(update: Update, context: ContextTypes.DEFAULT_TYPE, state: dict[str, Any]) -> None:
    msg = update.effective_message
    user = update.effective_user
    if not msg or not user:
        return
    db, settings, binance = _deps(context)
    if not settings.is_owner(user.id):
        context.user_data.pop("admin_state", None)
        return

    field = str(state.get("field") or "")
    if field not in FIELDS:
        context.user_data.pop("admin_state", None)
        return

    db_key, label, is_secret, _hint, back_sec = FIELDS[field]
    raw = (msg.text or "").strip()

    # Immediately delete sensitive messages (API Key / Secret) from Telegram chat
    if is_secret:
        try:
            await msg.delete()
        except TelegramError:
            pass

    from app.handlers.totp_admin import check_tfa_gate_msg
    if not await check_tfa_gate_msg(msg, user, context):
        return

    async def _send(text: str, reply_markup=None) -> None:
        await context.bot.send_message(
            chat_id=msg.chat_id,
            text=text,
            parse_mode=ParseMode.HTML,
            reply_markup=reply_markup,
        )

    if not raw:
        await _send("⚠️ Please send a text value (or tap Cancel).")
        return

    is_clear = raw.upper() == "CLEAR"
    val_to_store = ""

    if field == "xui_trial_cfg" and is_clear:
        for k_rst, v_rst in (
            ("cfg:xui_trial_inbound_id", "0"),
            ("cfg:xui_trial_gb", "0.5"),
            ("cfg:xui_trial_hours", "24"),
            ("cfg:xui_trial_protocol", ""),
            ("cfg:xui_trial_host", ""),
            ("cfg:xui_trial_sni", ""),
            ("cfg:xui_trial_port", "0"),
        ):
            await db.set_setting(k_rst, v_rst)
        await _reload_runtime(db, settings, binance, context.application.bot_data.get("xui"), context.application.bot_data.get("dalipay"), application=context.application)
        context.user_data.pop("admin_state", None)
        await record_audit(db, settings, user, "CFG_UPDATE", "xui_trial_cfg=CLEARED")
        txt, kb = _render_xui_trial(settings, await db.count_xui_trial_claims())
        await _send("✅ <b>3x-ui Free Trial Config cleared (reset to defaults)!</b>\n\n" + txt, reply_markup=kb)
        return

    if not is_clear:
        if field == "binance_pay_id":
            cleaned = raw.replace(" ", "")
            if not cleaned.isdigit():
                await _send("⚠️ Binance Pay ID must be numbers only (e.g. <code>123456789</code>).")
                return
            val_to_store = cleaned
        elif field == "selcom_lipa_number":
            cleaned = raw.replace(" ", "")
            if not cleaned.isdigit():
                await _send("⚠️ Selcom Lipa Namba must be numbers only (e.g. <code>70001264</code>).")
                return
            val_to_store = cleaned
        elif field == "usdt_bep20_address":
            if not _BEP20_RE.match(raw):
                await _send("⚠️ Invalid BEP20 address. Must start with <code>0x</code> and be 42 characters.")
                return
            val_to_store = raw
        elif field == "order_expire_minutes":
            if not raw.isdigit() or not (5 <= int(raw) <= 120):
                await _send("⚠️ Enter a whole number between <code>5</code> and <code>120</code>.")
                return
            val_to_store = raw
        elif field == "low_stock_threshold":
            if not raw.isdigit() or not (1 <= int(raw) <= 1000):
                await _send("⚠️ Enter a whole number between <code>1</code> and <code>1000</code>.")
                return
            val_to_store = raw
        elif field == "xui_inbound_id":
            if not raw.isdigit() or not (0 <= int(raw) <= 100000):
                await _send("⚠️ Enter a valid Inbound ID number.")
                return
            val_to_store = str(int(raw))
        elif field == "xui_port":
            if not raw.isdigit() or not (1 <= int(raw) <= 65535):
                await _send("⚠️ Enter a port between <code>1</code> and <code>65535</code>.")
                return
            val_to_store = str(int(raw))
        elif field == "xui_trial_max":
            if not raw.isdigit() or not (0 <= int(raw) <= 50):
                await _send("⚠️ Enter a whole number between <code>0</code> (unlimited) and <code>50</code>.")
                return
            val_to_store = str(int(raw))
        elif field == "xui_trial_cfg":
            parts_t = [p.strip() for p in raw.split("|")]
            if len(parts_t) < 3 or len(parts_t) > 7:
                await _send(
                    "⚠️ Tumia mpangilio: <code>InboundID | GB | Hours</code> au "
                    "<code>InboundID | GB | Hours | Protocol | Host | SNI | Port</code>"
                )
                return
            if not parts_t[0].isdigit() or not (0 <= int(parts_t[0]) <= 100000):
                await _send("⚠️ InboundID lazima iwe namba halali (mfano <code>103</code>, au <code>0</code> kutumia Default).")
                return
            t_ib = int(parts_t[0])
            try:
                t_gb = float(parts_t[1].replace(",", "."))
            except ValueError:
                await _send("⚠️ GB lazima iwe namba (mfano <code>0.5</code> au <code>1</code>).")
                return
            if not (0.05 <= t_gb <= 100.0):
                await _send("⚠️ Data ya Free Trial lazima iwe kati ya <code>0.05</code> na <code>100</code> GB (haiwezi kuwa 0/unlimited).")
                return
            if not parts_t[2].isdigit() or not (1 <= int(parts_t[2]) <= 720):
                await _send("⚠️ Muda wa Free Trial lazima uwe kati ya <code>1</code> na <code>720</code> masaa.")
                return
            t_hrs = int(parts_t[2])

            def _opt_str(idx: int) -> str | None:
                if idx >= len(parts_t):
                    return None
                v = parts_t[idx].strip()
                if not v or v.upper() in ("DEFAULT", "-", "AUTO", "CLEAR"):
                    return ""
                return v

            t_proto = _opt_str(3)
            if t_proto is not None and t_proto != "":
                t_proto = t_proto.lower()
                if t_proto not in ("vless", "vmess", "trojan"):
                    await _send("⚠️ Protocol lazima iwe <code>vless</code>, <code>vmess</code>, <code>trojan</code>, au <code>DEFAULT</code>.")
                    return

            t_host = _opt_str(4)
            if t_host and any(ch.isspace() for ch in t_host):
                await _send("⚠️ Host haiwezi kuwa na nafasi (spaces).")
                return

            t_sni = _opt_str(5)
            if t_sni and any(ch.isspace() for ch in t_sni):
                await _send("⚠️ SNI haiwezi kuwa na nafasi (spaces).")
                return

            t_port_s = _opt_str(6)
            t_port: int | None = None
            if t_port_s is not None:
                if t_port_s == "" or t_port_s == "0":
                    t_port = 0
                elif t_port_s.isdigit() and 1 <= int(t_port_s) <= 65535:
                    t_port = int(t_port_s)
                else:
                    await _send("⚠️ Port lazima iwe kati ya <code>1</code> na <code>65535</code> (au <code>DEFAULT</code>).")
                    return

            await db.set_setting("cfg:xui_trial_inbound_id", str(t_ib))
            await db.set_setting("cfg:xui_trial_gb", f"{t_gb:g}")
            await db.set_setting("cfg:xui_trial_hours", str(t_hrs))
            if t_proto is not None:
                await db.set_setting("cfg:xui_trial_protocol", t_proto)
            if t_host is not None:
                await db.set_setting("cfg:xui_trial_host", t_host[:120])
            if t_sni is not None:
                await db.set_setting("cfg:xui_trial_sni", t_sni[:120])
            if t_port is not None:
                await db.set_setting("cfg:xui_trial_port", str(t_port))

            await _reload_runtime(db, settings, binance, context.application.bot_data.get("xui"), context.application.bot_data.get("dalipay"), application=context.application)
            context.user_data.pop("admin_state", None)
            await record_audit(db, settings, user, "CFG_UPDATE", f"xui_trial_cfg=ib:{t_ib},gb:{t_gb:g},h:{t_hrs}")
            txt, kb = _render_xui_trial(settings, await db.count_xui_trial_claims())
            await _send("✅ <b>3x-ui Free Trial Config saved (hot-reloaded)!</b>\n\n" + txt, reply_markup=kb)
            return
        elif field == "xui_protocol":
            if raw.lower() not in ("vless", "vmess", "trojan"):
                await _send("⚠️ Protocol must be <code>vless</code>, <code>vmess</code>, or <code>trojan</code>.")
                return
            val_to_store = raw.lower()
        elif is_secret:
            if field in ("binance_api_key", "binance_api_secret"):
                if len(raw) < 16 or " " in raw:
                    await _send("⚠️ That does not look like a valid Binance API key/secret (no spaces, at least 16 chars).")
                    return
            elif field in ("dalipay_public_key", "dalipay_secret_key", "dalipay_callback_secret"):
                if len(raw) < 8 or " " in raw:
                    await _send("⚠️ Key/Secret ya Dalipay haifai kuwa na nafasi (spaces) na lazima iwe angalau herufi 8.")
                    return
            elif field == "selcom_sms_webhook_secret":
                if len(raw) < 12 or any(ch.isspace() for ch in raw):
                    await _send("⚠️ Selcom SMS Webhook Secret lazima iwe na angalau herufi 12 na isiwe na nafasi (spaces).")
                    return
            elif len(raw) < 2:
                await _send("⚠️ Password haiwezi kuwa fupi sana (angalau herufi 2).")
                return
            val_to_store = "ENC:" + encrypt_secret(raw, settings.redeem_secret)
        elif field == "dalipay_base_url":
            from app.dalipay import normalize_base_url as _dp_norm_u
            norm_dp_u = _dp_norm_u(raw)[:200]
            if not norm_dp_u.startswith("https://") or any(ch.isspace() for ch in norm_dp_u):
                await _send("⚠️ Dalipay Base URL must start with <code>https://</code> and contain no spaces.")
                return
            val_to_store = norm_dp_u
        elif field == "welcome_message":
            if len(raw) < 3:
                await _send("⚠️ Welcome Message ni fupi sana (angalau herufi 3).")
                return
            val_to_store = raw[:1800]
        elif field in ("turnstile_site_key", "turnstile_secret_key"):
            clean_k = raw.strip()
            if len(clean_k) < 8 or any(ch.isspace() for ch in clean_k):
                await _send("⚠️ Key ya Cloudflare si sahihi (hakikisha haina nafasi na ina angalau herufi 8).")
                return
            val_to_store = clean_k[:180]
        elif field == "xui_url":
            if not raw.startswith(("http://", "https://")) or any(ch.isspace() for ch in raw):
                await _send("⚠️ 3x-ui Panel URL must start with <code>https://</code> (or <code>http://</code>) with no spaces.")
                return
            val_to_store = raw.rstrip("/")[:250]
        elif field == "webhook_domain":
            dom_c = raw.strip().lower()
            for _pfx in ("https://", "http://"):
                if dom_c.startswith(_pfx):
                    dom_c = dom_c[len(_pfx):]
            dom_c = dom_c.split("/", 1)[0].strip().rstrip(".")
            if not re.match(r"^[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?(?::[0-9]{2,5})?$", dom_c) or "." not in dom_c:
                await _send("⚠️ Domain si sahihi. Tuma mfano <code>g.rayoo.uk</code> au <code>pay.example.com</code>.")
                return
            val_to_store = dom_c[:120]
        else:
            val_to_store = raw[:120]

    prev_raw = str(getattr(settings, field, "") or "")
    old_disp = mask_secret(prev_raw) if (is_secret or field == "usdt_bep20_address") else (prev_raw or "Not set")
    new_disp = "CLEARED" if is_clear else (mask_secret(raw) if (is_secret or field == "usdt_bep20_address") else val_to_store)

    await db.set_setting(db_key, val_to_store)
    if field == "xui_api_token" and not is_clear:
        await db.set_setting("cfg:xui_user", "")
        await db.set_setting("cfg:xui_pass", "")
    await _reload_runtime(db, settings, binance, context.application.bot_data.get("xui"), context.application.bot_data.get("dalipay"), application=context.application)
    context.user_data.pop("admin_state", None)
    await record_audit(db, settings, user, "CFG_UPDATE", f"{field}={'CLEARED' if is_clear else ('***' if is_secret else val_to_store[:40])}")

    if field in _SENSITIVE_PAYOUT_FIELDS and old_disp != new_disp:
        await _notify_owners_security(context.bot, settings, user, label, old_disp, new_disp)

    eff_back = str(state.get("back_sec") or back_sec)
    if eff_back == "xui_trial":
        txt, kb = _render_xui_trial(settings, await db.count_xui_trial_claims())
    else:
        txt, kb = _render_section(settings, eff_back)
    prefix = f"✅ <b>{label}</b> {'cleared' if is_clear else 'saved (hot-reloaded)'}!\n\n"
    await _send(prefix + txt, reply_markup=kb)
