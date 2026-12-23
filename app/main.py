from __future__ import annotations

import asyncio
import logging
import socket

# Force IPv4-first DNS resolution inside Docker (prevents httpx IPv6 ConnectError)
_orig_getaddrinfo = socket.getaddrinfo

def _ipv4_only_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
    if family in (0, socket.AF_UNSPEC):
        try:
            res = _orig_getaddrinfo(host, port, socket.AF_INET, type, proto, flags)
            if res:
                return res
        except socket.gaierror:
            pass
    return _orig_getaddrinfo(host, port, family, type, proto, flags)

socket.getaddrinfo = _ipv4_only_getaddrinfo
import os
import sys
from datetime import time as dtime
from datetime import timezone

from telegram import Update
from telegram.ext import (
    Application,
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    PersistenceInput,
    PicklePersistence,
    TypeHandler,
    filters,
)

from app.backup_job import auto_backup_job
from app.digest_job import daily_digest_job, digest_cmd
from app.handlers.fraud import fraud_callback, fraud_cmd
from app.handlers.reseller import reseller_callback, reseller_cmd
from app.handlers.vendor import vendor_admin_callback, vendor_buyer_confirm_callback, vendor_callback, vendor_cmd
from app.handlers.vendor_earnings import vendor_earnings_callback, vendors_earnings_cmd
from app.handlers.order_chat import order_chat_callback
from app.channel_board import bind_board_cmd, channel_callback, chatid_cmd, gift_channel_cmd, group_shop_cmd
from app.sales_chart import chart_callback, chart_cmd
from app.handlers.totp_admin import require_tfa_callback, tfa_callback, tfa_cmd
from app.lifecycle_jobs import feedback_callback, lifecycle_maintenance_job
from app.sms_webhook import SmsWebhookServer, sms_admin_callback, sms_admin_command
from app.binance_api import BinanceClient
from app.dalipay import DalipayClient
from app.xui_client import XuiClient
from app.config import apply_db_overrides, load_settings
from app.database import Database
from app.handlers.admin import admin_callback, admin_cmd, find_cmd, order_cmd
from app.handlers.audit import audit_callback, audit_cmd
from app.handlers.ops import csv_cmd, export_callback, health_callback, health_cmd
from app.handlers.broadcast import abandoned_order_nudge_job, broadcast_callback, broadcast_cmd
from app.handlers.setup import setup_callback
from app.handlers.staff import staff_callback, staff_cmd
from app.handlers.ban import ban_callback, ban_cmd, ban_gatekeeper, unban_cmd
from app.handlers.inputs import input_router
from app.handlers.support import bind_support_cmd, support_admin_callback, support_group_reply_handler, support_inbox_cmd
from app.handlers.redeem_customer import redeem_cmd
from app.welcome_jobs import welcome_maintenance_job
from app.redeem import RedeemCrypto
from app.guards import ADMIN_TRANSIENT_KEYS, per_user
from app.handlers.customer import customer_callback, lang_cmd, menu_text_handler, start_cmd, trial_cmd, status_cmd, services_cmd
from app.handlers.cart import cart_callback
from app.handlers.topup import topup_callback
from app.menu import MENU_REGEX
from app.verifier import PaymentVerifier, payment_check_job


_EPHEMERAL_USER_KEYS = (
    *ADMIN_TRANSIENT_KEYS,
    "await",
    "_cp_fails",
    "_cp_lock_until",
    "_cooldowns",
    "_last_act_ts",
    "flood",
    "last_verify_ts",
    "_tx_submits",
    "wal_confirm",
    "rnw_wal_confirm",
    "rsl_confirm",
)


class SafePicklePersistence(PicklePersistence):
    """Strips transient & runtime-only keys so pickle never bloats or persists monotonic timestamps."""

    @staticmethod
    def _clean_ud(udata: dict) -> dict:
        return {
            k: v for k, v in udata.items()
            if k not in _EPHEMERAL_USER_KEYS and not str(k).startswith(("sms_fail_", "topup_sms_fail_"))
        }

    async def get_user_data(self):
        data = await super().get_user_data()
        for uid, udata in list(data.items()):
            if isinstance(udata, dict):
                data[uid] = self._clean_ud(udata)
        return data

    async def update_user_data(self, user_id: int, data: dict) -> None:
        cleaned = self._clean_ud(data) if isinstance(data, dict) else data
        await super().update_user_data(user_id, cleaned)

    async def flush(self) -> None:
        await super().flush()
        try:
            fp = getattr(self, "filepath", None)
            if fp and os.path.exists(fp):
                os.chmod(fp, 0o600)
        except OSError:
            pass
logger = logging.getLogger(__name__)


_LAST_ERR_ALERT: dict[str, float] = {}


def _scrub_secret_text(raw: str) -> str:
    import re as _re
    s = _re.sub(r"(?:(?<=bot)|\b)\d{6,12}:[A-Za-z0-9_-]{25,60}\b", "[REDACTED_TOKEN]", raw or "")
    s = _re.sub(r"://[^/\s:@]+:[^/\s@]+@", "://[REDACTED]@", s)
    s = _re.sub(r"(?i)(Bearer)\s+[A-Za-z0-9._\-]{8,}", r"\1 [REDACTED]", s)
    s = _re.sub(
        r'''(?i)(signature|secret|token|password|cf_api_token|api_?key|x-api-key|x-mbx-apikey)\s*["']?\s*[=:]\s*["']?[^&\s"',}]+''',
        r"\1=[REDACTED]",
        s,
    )
    return s


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    # Log the error type and stack, but not the whole update (avoids storing personal data in logs).
    from telegram.error import Conflict as _TgConflict
    err_name = type(context.error).__name__ if context.error else "UnknownError"
    logger.error("Unhandled exception: %s", err_name, exc_info=context.error)
    if isinstance(update, Update) and update.callback_query:
        try:
            await update.callback_query.answer("⚠️ Error. Please try again / Jaribu tena.", show_alert=True)
        except Exception:
            pass
    # L11/L4/L13: Rate-limited Owner alert (max once per 5 min per error type, scrubbed of secrets)
    try:
        import time as _t
        from telegram.constants import ParseMode as _PM
        from app.locales import esc as _esc
        now_m = _t.monotonic()
        alert_cd = 21600.0 if err_name in ("NetworkError", "TimedOut") else 300.0
        last_m = _LAST_ERR_ALERT.get(err_name)
        if last_m is None or (now_m - last_m) >= alert_cd:
            _LAST_ERR_ALERT[err_name] = now_m
            settings = context.application.bot_data.get("settings")
            if settings:
                safe_err = _scrub_secret_text(str(context.error))[:240]
                if isinstance(context.error, _TgConflict):
                    msg_txt = (
                        "🚨 <b>CRITICAL: Bot Instance Conflict!</b>\n"
                        "<blockquote>Another bot instance (e.g. old VPS) is polling with the same BOT_TOKEN!\n"
                        "Stop the old container immediately: <code>docker compose down</code></blockquote>"
                    )
                else:
                    msg_txt = (
                        f"⚠️ <b>Bot Runtime Error:</b> <code>{_esc(err_name)}</code>\n"
                        f"<blockquote><code>{_esc(safe_err)}</code></blockquote>\n"
                        "<i>Check logs: docker compose logs --tail=50</i>"
                    )
                for aid in settings.admin_ids:
                    try:
                        await context.bot.send_message(chat_id=aid, text=msg_txt, parse_mode=_PM.HTML)
                    except Exception as _aexc:
                        logger.debug("Owner error alert failed for %s: %s", aid, _aexc)
    except Exception as _eexc:
        logger.debug("Error handler alert block failed: %s", _eexc)


async def sync_webapp_menu_button(bot, settings) -> str:
    """Sync the Telegram bottom Menu Button & runtime reply keyboard with the Mini App URL.

    Never overwrites an existing @BotFather Menu Button with MenuButtonDefault when webhook_domain
    is unset (so redeploys/restarts never make a manually configured Mini App button disappear).
    """
    from app.menu import set_runtime_webapp_url
    dom = str(getattr(settings, "webhook_domain", "") or "").strip().strip("/").lower()
    webapp_url = f"https://{dom}/app" if (dom and "." in dom and not any(ch.isspace() for ch in dom)) else ""
    set_runtime_webapp_url(webapp_url)
    if not webapp_url:
        logger.info("Mini App cfg:webhook_domain not set; leaving existing Telegram Menu Button untouched.")
        return ""
    try:
        from telegram import MenuButtonWebApp, WebAppInfo
        await bot.set_chat_menu_button(
            menu_button=MenuButtonWebApp(text="🛍️ Duka", web_app=WebAppInfo(url=webapp_url))
        )
        logger.info("Telegram Mini App menu button set to %s", webapp_url)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not update Telegram Mini App menu button: %s", exc)
    return webapp_url


async def ensure_webhook_server(application: Application) -> bool:
    """Start SmsWebhookServer on demand when Selcom SMS or Dalipay keys are configured."""
    if application.bot_data.get("sms_server") is not None:
        return True
    settings = application.bot_data.get("settings")
    db = application.bot_data.get("db")
    verifier = application.bot_data.get("verifier")
    if not settings or not db or not verifier:
        return False
    if not (
        getattr(settings, "selcom_sms_webhook_secret", "")
        or getattr(settings, "dalipay_public_key", "")
        or getattr(settings, "dalipay_callback_secret", "")
        or getattr(settings, "webhook_domain", "")
    ):
        return False
    lock = application.bot_data.setdefault("_webhook_srv_lock", asyncio.Lock())
    async with lock:
        if application.bot_data.get("sms_server") is not None:
            return True
        sms_srv = SmsWebhookServer(application.bot, db, settings, verifier)
        await sms_srv.start()
        application.bot_data["sms_server"] = sms_srv
        return True


async def post_init(application: Application) -> None:
    db: Database = application.bot_data["db"]
    settings = application.bot_data["settings"]
    binance: BinanceClient = application.bot_data["binance"]
    overrides = await db.get_all_settings_prefix("cfg:")
    if overrides:
        apply_db_overrides(settings, overrides, db.redeem)
        binance.update_credentials(settings.binance_api_key, settings.binance_api_secret)
        # C2: Verify encrypted secrets actually decrypted; alert Owners loudly if .redeem_secret mismatched
        from app.config import decrypt_secret
        xui_c = application.bot_data.get("xui")
        if xui_c is not None:
            xui_c.update_config(settings.xui_url, settings.xui_user, settings.xui_pass, settings.xui_api_token)
        dp_c = application.bot_data.get("dalipay")
        if dp_c is not None:
            dp_c.update_credentials(
                settings.dalipay_base_url,
                settings.dalipay_public_key,
                settings.dalipay_secret_key,
                settings.dalipay_callback_secret,
            )
        broken_keys = []
        totp_keys = [k for k in overrides if k.startswith("cfg:owner_totp_secret")]
        for k in list(dict.fromkeys([
            "cfg:binance_api_key",
            "cfg:binance_api_secret",
            "cfg:owner_totp_secret",
            *totp_keys,
            "cfg:xui_pass",
            "cfg:xui_api_token",
            "cfg:dalipay_public_key",
            "cfg:dalipay_secret_key",
            "cfg:dalipay_callback_secret",
            "cfg:selcom_sms_webhook_secret",
        ])):
            v = overrides.get(k, "")
            if v.startswith("ENC:"):
                try:
                    decrypt_secret(v[4:], settings.redeem_secret)
                except Exception:
                    broken_keys.append(k)
        if broken_keys:
            from telegram.constants import ParseMode as _PM
            alert = (
                "🚨 <b>CRITICAL: Encrypted Secrets Failed to Decrypt on Startup!</b>\n\n"
                f"Failed keys: <code>{', '.join(broken_keys)}</code>\n"
                "Check <code>REDEEM_SECRET</code> / <code>data/.redeem_secret</code>, or re-enter your "
                "Binance API keys under /admin → System &amp; Backup → Store &amp; Payment Setup."
            )
            for aid in settings.admin_ids:
                try:
                    await application.bot.send_message(chat_id=aid, text=alert, parse_mode=_PM.HTML)
                except Exception as _sexc:
                    logger.debug("Startup secret alert failed for %s: %s", aid, _sexc)
    if settings.has_binance:
        await asyncio.to_thread(binance.sync_server_time)  # blocking HTTP: keep it off the event loop
    await ensure_webhook_server(application)
    await sync_webapp_menu_button(application.bot, settings)
    logger.info("Bot initialized and ready.")


async def post_shutdown(application: Application) -> None:
    from app.handlers.broadcast import _BG_TASKS as _BC_TASKS
    if _BC_TASKS:
        for _t in list(_BC_TASKS):
            _t.cancel()
        try:
            await asyncio.wait_for(asyncio.gather(*list(_BC_TASKS), return_exceptions=True), timeout=5.0)
        except asyncio.TimeoutError:
            pass
    sms_srv = application.bot_data.get("sms_server")
    if sms_srv is not None:
        await sms_srv.stop()
    binance_c = application.bot_data.get("binance")
    if binance_c is not None and hasattr(binance_c, "close"):
        binance_c.close()
    db = application.bot_data.get("db")
    if db is not None:
        db.close()
    logger.info("Database closed cleanly.")


def main() -> None:
    settings = load_settings()

    logging.basicConfig(
        level=getattr(logging, settings.log_level, logging.INFO),
        format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        stream=sys.stdout,
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)   # httpx INFO logs contain the bot token in the URL
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    logging.getLogger("apscheduler").setLevel(logging.WARNING)

    db = Database(settings.db_path, RedeemCrypto(settings.redeem_secret, settings.redeem_enc_key))
    binance = BinanceClient(settings.binance_api_key, settings.binance_api_secret)
    xui_client = XuiClient(settings.xui_url, settings.xui_user, settings.xui_pass, settings.xui_api_token)
    dalipay_client = DalipayClient(
        settings.dalipay_base_url,
        settings.dalipay_public_key,
        settings.dalipay_secret_key,
        settings.dalipay_callback_secret,
    )
    verifier = PaymentVerifier(db=db, binance=binance, settings=settings, xui=xui_client, dalipay=dalipay_client)

    pickle_path = os.path.join(os.path.dirname(os.path.abspath(settings.db_path)), "bot_persistence.pickle")
    if os.path.exists(pickle_path):
        import pickle as _pickle
        import time as _ptime
        try:
            os.chmod(pickle_path, 0o600)
        except OSError:
            pass
        try:
            with open(pickle_path, "rb") as _pf:
                _pickle.load(_pf)
        except Exception as _pexc:
            bad_path = f"{pickle_path}.corrupt.{int(_ptime.time())}"
            logger.warning("Corrupt persistence file detected (%s); moving to %s", _pexc, bad_path)
            try:
                os.replace(pickle_path, bad_path)
            except OSError:
                pass
    persistence = SafePicklePersistence(
        filepath=pickle_path,
        store_data=PersistenceInput(bot_data=False, chat_data=False, user_data=True, callback_data=False),
    )

    app = (
        ApplicationBuilder()
        .token(settings.bot_token)
        .persistence(persistence)
        # Different users are served in parallel (one slow Binance check can no longer freeze
        # /start for everybody); per_user() below keeps each single user strictly in order.
        .concurrent_updates(True)
        # Generous network timeouts: on a slow VPS->Telegram route the default 5 s made replies
        # fail silently, which looked like "the bot only answers on the second /start".
        .connect_timeout(15)
        .read_timeout(25)
        .write_timeout(25)
        .pool_timeout(10)
        .get_updates_connect_timeout(15)
        .get_updates_pool_timeout(10)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )

    app.bot_data["settings"] = settings
    app.bot_data["db"] = db
    app.bot_data["binance"] = binance
    app.bot_data["xui"] = xui_client
    app.bot_data["dalipay"] = dalipay_client
    app.bot_data["verifier"] = verifier

    # Commands
    private = filters.ChatType.PRIVATE
    app.add_handler(TypeHandler(Update, ban_gatekeeper), group=-1)
    app.add_handler(CommandHandler("ban", per_user(ban_cmd), filters=private))
    app.add_handler(CommandHandler("unban", per_user(unban_cmd), filters=private))
    app.add_handler(CommandHandler("inbox", per_user(support_inbox_cmd), filters=private))
    app.add_handler(CommandHandler("bind_support", bind_support_cmd))
    app.add_handler(CommandHandler("chatid", chatid_cmd))
    app.add_handler(CommandHandler("shop", per_user(group_shop_cmd)))
    app.add_handler(CommandHandler("bind_board", per_user(bind_board_cmd), filters=private))
    app.add_handler(CommandHandler("gift_channel", per_user(gift_channel_cmd), filters=private))
    app.add_handler(CommandHandler("chart", per_user(chart_cmd), filters=private))
    app.add_handler(CommandHandler("start", per_user(start_cmd), filters=private))
    app.add_handler(CommandHandler("trial", per_user(trial_cmd), filters=private))
    app.add_handler(CommandHandler("status", per_user(status_cmd), filters=private))
    app.add_handler(CommandHandler("services", per_user(services_cmd), filters=private))
    app.add_handler(CommandHandler("lang", per_user(lang_cmd), filters=private))
    app.add_handler(CommandHandler("admin", per_user(admin_cmd), filters=private))
    app.add_handler(CommandHandler("audit", per_user(audit_cmd), filters=private))
    app.add_handler(CommandHandler("health", per_user(health_cmd), filters=private))
    app.add_handler(CommandHandler("digest", per_user(digest_cmd), filters=private))
    app.add_handler(CommandHandler("fraud", per_user(fraud_cmd), filters=private))
    app.add_handler(CommandHandler("2fa", per_user(tfa_cmd), filters=private))
    app.add_handler(CommandHandler("reseller", per_user(reseller_cmd), filters=private))
    app.add_handler(CommandHandler("vendor", per_user(vendor_cmd), filters=private))
    app.add_handler(CommandHandler("csv", per_user(csv_cmd), filters=private))
    app.add_handler(CommandHandler("broadcast", per_user(broadcast_cmd), filters=private))
    app.add_handler(CommandHandler("staff", per_user(staff_cmd), filters=private))
    app.add_handler(CommandHandler("find", per_user(find_cmd), filters=private))
    app.add_handler(CommandHandler("order", per_user(order_cmd), filters=private))
    app.add_handler(CommandHandler("redeem", per_user(redeem_cmd), filters=private))

    # Callbacks (strict prefix routing)
    app.add_handler(CallbackQueryHandler(per_user(require_tfa_callback(ban_callback)), pattern=r"^b:"))
    app.add_handler(CallbackQueryHandler(per_user(audit_callback), pattern=r"^au:"))
    app.add_handler(CallbackQueryHandler(per_user(health_callback), pattern=r"^hl:"))
    app.add_handler(CallbackQueryHandler(per_user(export_callback), pattern=r"^ex:"))
    app.add_handler(CallbackQueryHandler(per_user(require_tfa_callback(broadcast_callback)), pattern=r"^bc:"))
    app.add_handler(CallbackQueryHandler(per_user(require_tfa_callback(staff_callback)), pattern=r"^st:"))
    app.add_handler(CallbackQueryHandler(per_user(require_tfa_callback(setup_callback)), pattern=r"^cfg:"))
    app.add_handler(CallbackQueryHandler(per_user(fraud_callback), pattern=r"^fr:"))
    app.add_handler(CallbackQueryHandler(per_user(tfa_callback), pattern=r"^tfa:"))
    app.add_handler(CallbackQueryHandler(per_user(support_admin_callback), pattern=r"^s:"))
    app.add_handler(CallbackQueryHandler(per_user(admin_callback), pattern=r"^a:"))
    app.add_handler(CallbackQueryHandler(per_user(feedback_callback), pattern=r"^fb:"))
    app.add_handler(CommandHandler("sms", per_user(sms_admin_command), filters=private))
    app.add_handler(CallbackQueryHandler(per_user(sms_admin_callback), pattern=r"^sms:"))
    app.add_handler(CallbackQueryHandler(per_user(reseller_callback), pattern=r"^(m:rsl|rsl:)"))
    app.add_handler(CallbackQueryHandler(per_user(vendor_callback), pattern=r"^v:"))
    app.add_handler(CallbackQueryHandler(per_user(vendor_admin_callback), pattern=r"^va:"))
    app.add_handler(CommandHandler("vendors", per_user(vendors_earnings_cmd), filters=private))
    app.add_handler(CallbackQueryHandler(per_user(vendor_earnings_callback), pattern=r"^vrev:"))
    app.add_handler(CallbackQueryHandler(per_user(vendor_buyer_confirm_callback), pattern=r"^vc:"))
    app.add_handler(CallbackQueryHandler(per_user(order_chat_callback), pattern=r"^och:"))
    app.add_handler(CallbackQueryHandler(per_user(chart_callback), pattern=r"^ch:"))
    app.add_handler(CallbackQueryHandler(per_user(channel_callback), pattern=r"^cb:"))
    app.add_handler(CallbackQueryHandler(per_user(topup_callback), pattern=r"^(m:wtop|wt:)"))
    app.add_handler(CallbackQueryHandler(per_user(cart_callback), pattern=r"^(m:cart|cart:)"))
    app.add_handler(CallbackQueryHandler(per_user(customer_callback), pattern=r"^(m:|p:|o:)"))

    # Persistent bottom keyboard taps (must be registered BEFORE the generic admin input handler)
    app.add_handler(MessageHandler(private & filters.TEXT & filters.Regex(MENU_REGEX), per_user(menu_text_handler)))

    # Free text / photos / .txt files: admin flows first, then customer prompts (Binance ID, TxID, redeem code)
    app.add_handler(
        MessageHandler(
            private & ((filters.TEXT & ~filters.COMMAND) | filters.PHOTO | filters.VIDEO | filters.VOICE | filters.Document.ALL | filters.CONTACT),
            per_user(input_router),
        )
    )

    # Forum Topics live support replies from Supergroup -> Customer
    app.add_handler(
        MessageHandler(
            filters.ChatType.SUPERGROUP
            & (filters.TEXT | filters.PHOTO | filters.Document.ALL | filters.VOICE | filters.VIDEO),
            support_group_reply_handler,
        )
    )

    app.add_error_handler(error_handler)

    # Background payment verification job (every CHECK_INTERVAL_SECONDS)
    if app.job_queue is None:
        raise RuntimeError(
            "JobQueue is not available. Install python-telegram-bot[job-queue]>=21.0"
        )
    import time as _hb_time_mod
    _hb_state = {"mono": _hb_time_mod.monotonic()}

    async def _heartbeat_job(_context) -> None:
        from pathlib import Path as _Path
        try:
            if await db.ping():
                _hb_state["mono"] = _hb_time_mod.monotonic()
                _Path("/tmp/dukabot_heartbeat").write_text(str(int(_hb_time_mod.time())), encoding="utf-8")
        except Exception as exc:  # noqa: BLE001
            logger.error("Heartbeat DB ping failed: %s", type(exc).__name__)

    try:
        from pathlib import Path as _HBPath
        _HBPath("/tmp/dukabot_heartbeat").write_text(str(int(_hb_time_mod.time())), encoding="utf-8")
    except OSError:
        pass

    app.job_queue.run_repeating(
        _heartbeat_job,
        interval=30,
        first=5,
        name="heartbeat",
    )
    # M7: Event-loop watchdog (monotonic clock — immune to NTP jumps)
    def _watchdog_loop() -> None:
        _hb_time_mod.sleep(90)
        while True:
            _hb_time_mod.sleep(60)
            age = _hb_time_mod.monotonic() - _hb_state["mono"]
            if age > 240:
                logger.critical("Event loop heartbeat stale for %.0fs — forcing restart!", age)
                os._exit(1)

    import threading as _threading
    _threading.Thread(target=_watchdog_loop, name="hb-watchdog", daemon=True).start()
    app.job_queue.run_repeating(
        payment_check_job,
        interval=settings.check_interval_seconds,
        first=10,
        name="binance_payment_verifier",
    )
    app.job_queue.run_repeating(
        abandoned_order_nudge_job,
        interval=60,
        first=45,
        name="abandoned_order_nudge",
    )
    app.job_queue.run_repeating(
        welcome_maintenance_job,
        interval=300,
        first=90,
        name="welcome_maintenance",
    )
    app.job_queue.run_repeating(
        lifecycle_maintenance_job,
        interval=900,
        first=120,
        name="lifecycle_maintenance",
    )

    # Daily Executive Digest -> Owners (5 min before nightly backup)
    digest_hour = (settings.auto_backup_hour_utc - 1) % 24
    app.job_queue.run_daily(
        daily_digest_job,
        time=dtime(hour=digest_hour, minute=55, tzinfo=timezone.utc),
        name="daily_digest",
    )

    # Daily automatic database backup -> every admin on Telegram
    app.job_queue.run_daily(
        auto_backup_job,
        time=dtime(hour=settings.auto_backup_hour_utc, minute=0, tzinfo=timezone.utc),
        name="auto_backup",
    )

    logger.info(
        "Starting %s (check interval=%ss, expire=%sm, methods=%s)",
        settings.store_name,
        settings.check_interval_seconds,
        settings.order_expire_minutes,
        ",".join(settings.enabled_payment_methods()),
    )
    app.run_polling(allowed_updates=Update.ALL_TYPES, drop_pending_updates=False)


if __name__ == "__main__":
    main()
