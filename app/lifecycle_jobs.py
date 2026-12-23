"""Background lifecycle jobs & callbacks: Post-Purchase Feedback + Renew/Upsell Reminders (F9)."""
from __future__ import annotations

import asyncio
import logging

from telegram import LinkPreviewOptions, Update
from telegram.constants import ParseMode
from telegram.error import Forbidden, TelegramError
from telegram.ext import ContextTypes

from app.button_style import InlineKeyboardButton, InlineKeyboardMarkup, make_button
from app.config import Settings
from app.database import Database
from app.handlers.states import set_await
from app.keyboards import cancel_await_kb
from app.locales import esc

logger = logging.getLogger(__name__)


async def lifecycle_maintenance_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Runs every 15 minutes:
    1) Sends 24h post-purchase feedback check-in.
    2) Sends renewal reminder 1 day before validity_days expires (F9).
    """
    bd = context.application.bot_data
    db: Database = bd["db"]
    settings: Settings = bd["settings"]
    bot = context.bot

    # 1) Post-Purchase Feedback Check-in
    if (await db.get_setting("feedback_enabled", "1")) == "1":
        try:
            for item in await db.get_feedback_candidates(min_age_seconds=86400, max_age_seconds=259200, limit=15):
                if not await db.mark_feedback_sent(int(item["id"])):
                    continue
                lang = item.get("lang") or "en"
                sw = lang == "sw"
                oid = int(item["id"])
                txt = (
                    f"⭐ <b>Vipi Huduma Yetu? — Oda #{esc(item['order_code'])}</b>\n\n"
                    f"<blockquote>Je, <b>{esc(item['product_name_snapshot'])}</b> imefanya kazi vizuri?\n"
                    "Bonyeza jibu moja hapa chini — ukipata tatizo lolote tutakusaidia papo hapo!</blockquote>"
                    if sw
                    else f"⭐ <b>Quick Check-In — Order #{esc(item['order_code'])}</b>\n\n"
                    f"<blockquote>Did your <b>{esc(item['product_name_snapshot'])}</b> work smoothly?\n"
                    "Tap below — if you have any issue, our support team will help you right away!</blockquote>"
                )
                kb = InlineKeyboardMarkup([
                    [
                        make_button("✅ Imefanya Kazi!" if sw else "✅ Worked Great!", f"fb:ok:{oid}", "success"),
                        make_button("⚠️ Nina Tatizo" if sw else "⚠️ Need Help", f"fb:bad:{oid}", "danger"),
                    ]
                ])
                try:
                    await bot.send_message(
                        chat_id=item["chat_id"],
                        text=txt,
                        parse_mode=ParseMode.HTML,
                        reply_markup=kb,
                        link_preview_options=LinkPreviewOptions(is_disabled=True),
                    )
                except Forbidden:
                    await db.mark_user_blocked(int(item["user_id"]), True)
                except TelegramError as exc:
                    logger.debug("Feedback send failed for order %s: %s", oid, exc)
                await asyncio.sleep(0.05)
        except Exception:  # noqa: BLE001
            logger.exception("Feedback check-in sweep failed")

    # 2) Renew / Upsell Reminders (F9)
    if (await db.get_setting("renew_enabled", "1")) == "1":
        try:
            for item in await db.get_renew_candidates(limit=15):
                if not await db.mark_renew_reminded(int(item["id"])):
                    continue
                lang = item.get("lang") or "en"
                sw = lang == "sw"
                pid = int(item["product_id"])
                pname = item["name_sw"] if sw else item["name_en"]
                vdays = int(item["validity_days"])
                txt = (
                    f"🔄 <b>Kumbusho la Kuhuisha — {esc(pname)}</b>\n\n"
                    f"<blockquote>Kifurushi chako cha siku {vdays} (Oda <code>#{esc(item['order_code'])}</code>) "
                    "kinakaribia kuisha muda wake!\n\n"
                    "Bonyeza <b>Nunua Tena</b> hapa chini uendelee kufurahia huduma bila kukatika.</blockquote>"
                    if sw
                    else f"🔄 <b>Renewal Reminder — {esc(pname)}</b>\n\n"
                    f"<blockquote>Your {vdays}-day plan (Order <code>#{esc(item['order_code'])}</code>) "
                    "is about to expire soon!\n\n"
                    "Tap <b>Renew Now</b> below to stay connected without interruption.</blockquote>"
                )
                rnw_cb = (
                    f"o:rnw:{int(item.get('renew_target_order_id') or item['id'])}"
                    if item.get("xui_client_uuid")
                    else f"p:v:{pid}"
                )
                kb = InlineKeyboardMarkup([
                    [make_button("🔄 Nunua Tena (Renew)" if sw else "🔄 Renew Now", rnw_cb, "success")],
                    [InlineKeyboardButton(text=("🛒 Ona Vifurushi Vyote" if sw else "🛒 Browse All Plans"), callback_data="m:shop")],
                ])
                try:
                    await bot.send_message(
                        chat_id=item["chat_id"],
                        text=txt,
                        parse_mode=ParseMode.HTML,
                        reply_markup=kb,
                        link_preview_options=LinkPreviewOptions(is_disabled=True),
                    )
                except Forbidden:
                    await db.mark_user_blocked(int(item["user_id"]), True)
                except TelegramError as exc:
                    logger.debug("Renew reminder failed for order %s: %s", item["id"], exc)
                await asyncio.sleep(0.05)
        except Exception:  # noqa: BLE001
            logger.exception("Renew reminder sweep failed")

    # 2b) Opt-In Wallet Auto-Renew Sweep (All eligible services: XUI, XUI_FILE, ESIM, SSH_FILE, CODE, FILE)
    try:
        await run_wallet_auto_renew_sweep(context)
    except Exception:  # noqa: BLE001
        logger.exception("Wallet auto-renew sweep failed")

    # 2c) 3x-ui Low-Data Alert (<15% GB remaining) with 1-tap Renew button
    try:
        xui_c = bd.get("xui")
        if (
            xui_c is not None
            and getattr(xui_c, "configured", False)
            and hasattr(db, "get_recent_xui_orders_for_low_data_check")
            and (await db.get_setting("low_data_alert_enabled", "1")) == "1"
        ):
            import time as _ld_t
            from app.ui_kit import make_progress_bar
            now_ld = int(_ld_t.time())
            for x_ord in await db.get_recent_xui_orders_for_low_data_check(limit=20):
                emails = [e.strip() for e in str(x_ord.get("xui_client_email") or "").split(",") if e.strip()]
                if not emails:
                    continue
                try:
                    st_u = await asyncio.to_thread(xui_c.get_client_usage, emails[0])
                except Exception:
                    continue
                if not st_u or not bool(st_u.get("enable", True)):
                    continue
                tot_b = int(st_u.get("total_bytes") or 0)
                rem_b = st_u.get("rem_bytes")
                exp_ts = st_u.get("expiry_ts")
                if tot_b <= 0 or rem_b is None or int(rem_b) <= 0:
                    continue
                if exp_ts and int(exp_ts) <= now_ld:
                    continue
                if (float(rem_b) / float(tot_b)) >= 0.15:
                    continue
                x_oid = int(x_ord["id"])
                if not await db.should_send_low_data_alert(x_oid, exp_ts):
                    continue
                await db.mark_low_data_alert_sent(x_oid, exp_ts)
                used_b = max(0, tot_b - int(rem_b))
                bar = make_progress_bar(used_b, tot_b, width=10)
                rem_gb = float(rem_b) / (1024 ** 3)
                tot_gb = float(tot_b) / (1024 ** 3)
                sw_l = (x_ord.get("lang") or "en") == "sw"
                rnw_tid = int(x_ord.get("renew_target_order_id") or x_oid)
                ld_txt = (
                    f"⚠️ <b>Data Inakaribia Kuisha — #{esc(x_ord['order_code'])}</b>\n\n"
                    f"<blockquote>📦 <b>Huduma:</b> {esc(x_ord['product_name_snapshot'])}\n"
                    f"📊 {bar}\n"
                    f"💾 Imebaki: <b>{rem_gb:.2f} GB</b> / {tot_gb:.2f} GB</blockquote>\n"
                    "<i>Bonyeza hapa chini kuongeza data au kuhuisha kabla haijakatika!</i>"
                    if sw_l
                    else f"⚠️ <b>Low Data Warning — #{esc(x_ord['order_code'])}</b>\n\n"
                    f"<blockquote>📦 <b>Service:</b> {esc(x_ord['product_name_snapshot'])}\n"
                    f"📊 {bar}\n"
                    f"💾 Remaining: <b>{rem_gb:.2f} GB</b> / {tot_gb:.2f} GB</blockquote>\n"
                    "<i>Tap below to top up data or renew before you run out!</i>"
                )
                ld_kb = InlineKeyboardMarkup([
                    [make_button("🔄 Ongeza Data / Renew" if sw_l else "🔄 Add Data / Renew", f"o:rnw:{rnw_tid}", "success")],
                    [InlineKeyboardButton(text=("📡 Huduma Hai" if sw_l else "📡 Active Services"), callback_data="m:services")],
                ])
                try:
                    await bot.send_message(
                        chat_id=int(x_ord["chat_id"]),
                        text=ld_txt,
                        parse_mode=ParseMode.HTML,
                        reply_markup=ld_kb,
                        link_preview_options=LinkPreviewOptions(is_disabled=True),
                    )
                except Forbidden:
                    await db.mark_user_blocked(int(x_ord["user_id"]), True)
                except TelegramError:
                    pass
                await asyncio.sleep(0.05)
    except Exception:  # noqa: BLE001
        logger.exception("Low-data alert sweep failed")

    # 3) Stock Expiry Guard (F6): auto-disable expired stock + alert 3 days before expiry
    try:
        from datetime import datetime, timezone as _tz
        if hasattr(db, "disable_expired_stock"):
            expired_groups = await db.disable_expired_stock()
            if expired_groups:
                lines_ex = "\n".join(
                    f"• <b>{esc(g['product_name'])}</b> (batch <code>{esc(g['batch_tag'])}</code>): <b>{g['count']}</b> disabled"
                    for g in expired_groups
                )
                ex_msg = (
                    "⏰ <b>Stock Expiry Guard — Expired Stock Auto-Disabled</b>\n\n"
                    f"<blockquote>{lines_ex}</blockquote>\n"
                    "<i>Expired items were automatically disabled before sale.</i>"
                )
                for aid in settings.admin_ids:
                    try:
                        await bot.send_message(chat_id=aid, text=ex_msg, parse_mode=ParseMode.HTML)
                    except TelegramError:
                        pass
        if hasattr(db, "get_expiring_soon_stock"):
            soon_groups = await db.get_expiring_soon_stock(within_seconds=3 * 86400, cooldown_s=24 * 3600)
            if soon_groups:
                lines_sn = "\n".join(
                    f"• <b>{esc(g['product_name'])}</b> (<code>{esc(g['batch_tag'])}</code>): "
                    f"<b>{g['count']}</b> avail — expires <code>{datetime.fromtimestamp(g['min_exp'], _tz.utc).strftime('%Y-%m-%d')}</code>"
                    for g in soon_groups
                )
                sn_msg = (
                    "⚠️ <b>Stock Expiring Within 3 Days</b>\n\n"
                    f"<blockquote>{lines_sn}</blockquote>\n"
                    "<i>Consider selling or replacing these batches under /admin → Store &amp; Stock → Stock Batches.</i>"
                )
                for aid in settings.admin_ids:
                    try:
                        await bot.send_message(chat_id=aid, text=sn_msg, parse_mode=ParseMode.HTML)
                    except TelegramError:
                        pass
    except Exception:  # noqa: BLE001
        logger.exception("Stock expiry guard sweep failed")

    # 4) Proactive MacroDroid Offline / Recovery Alert (when Selcom SMS auto-approve is active)
    try:
        if settings.selcom_sms_webhook_secret and (await db.get_setting("selcom_sms_auto_enabled", "1")) == "1":
            import time as _t
            from app.sms_webhook import format_macro_status_line, get_macro_online_status

            m_stat = await get_macro_online_status(db)
            if m_stat.get("configured"):
                alert_active = (await db.get_setting("macro_offline_alert_active", "0")) == "1"
                if m_stat.get("is_online"):
                    if alert_active:
                        await db.set_setting("macro_offline_alert_active", "0")
                        rec_msg = (
                            "✅ <b>Simu ya MacroDroid Imerejea ONLINE!</b>\n\n"
                            f"<blockquote>📱 Hali: {format_macro_status_line(m_stat)}</blockquote>\n"
                            "<i>Auto-Approve ya Selcom Pay SMS inafanya kazi kawaida tena.</i>"
                        )
                        for aid in settings.admin_ids:
                            try:
                                await bot.send_message(chat_id=aid, text=rec_msg, parse_mode=ParseMode.HTML)
                            except TelegramError:
                                pass
                else:
                    open_selcom = await db.count_open_selcom_items() if hasattr(db, "count_open_selcom_items") else 0
                    prolonged_offline = int(m_stat.get("age_sec") or 0) >= 3600
                    if open_selcom > 0 or prolonged_offline:
                        now_ts = int(_t.time())
                        raw_last = await db.get_setting("macro_offline_alert_ts", "0")
                        last_ts = int(raw_last) if str(raw_last).isdigit() else 0
                        macro_cd = 7200 if open_selcom > 0 else 86400
                        if (now_ts - last_ts) >= macro_cd:
                            await db.set_setting("macro_offline_alert_ts", str(now_ts))
                            await db.set_setting("macro_offline_alert_active", "1")
                            off_msg = (
                                "🚨 <b>ONYO: Simu ya MacroDroid Ipo OFFLINE!</b>\n\n"
                                f"<blockquote>📱 Hali: {format_macro_status_line(m_stat)}\n"
                                f"⏳ Oda/Top-Up za Selcom Wazi: <b>{open_selcom}</b></blockquote>\n"
                                "<i>Kagua mtandao/chaji ya simu yenye MacroDroid au pitisha malipo kwa mkono kupitia /admin → Queue.</i>"
                            )
                            for aid in settings.admin_ids:
                                try:
                                    await bot.send_message(chat_id=aid, text=off_msg, parse_mode=ParseMode.HTML)
                                except TelegramError:
                                    pass
    except Exception:  # noqa: BLE001
        logger.exception("MacroDroid offline check failed")

    # 4b) Auto-release 24h MANUAL vendor escrow if delivered & not disputed
    try:
        if hasattr(db, "get_expired_manual_escrow_orders") and hasattr(db, "release_vendor_escrow_atomic"):
            for esc_ord in await db.get_expired_manual_escrow_orders(age_seconds=86400, limit=20):
                rel = await db.release_vendor_escrow_atomic(int(esc_ord["id"]), buyer_user_id=None)
                if rel and rel["released_usdt"] > 0:
                    try:
                        await bot.send_message(
                            chat_id=rel["vendor_user_id"],
                            text=(
                                f"✅ <b>Escrow Imefunguliwa (Saa 24) — Oda #{esc(rel['order_code'])}</b>\n"
                                f"<b>+${rel['released_usdt']:.2f} USDT</b> imeingia kwenye Salio Available "
                                f"(Salio jipya: <b>${rel['new_balance_usdt']:.2f} USDT</b>)."
                            ),
                            parse_mode=ParseMode.HTML,
                        )
                    except TelegramError:
                        pass
    except Exception:  # noqa: BLE001
        logger.exception("Manual vendor escrow auto-release failed")

    # 5) Daily Data Retention Purge & PII Scrub (L14 — >180 days non-financial records)
    try:
        if hasattr(db, "run_retention_purge"):
            import time as _t
            now_ts = int(_t.time())
            raw_last = await db.get_setting("last_retention_purge_ts", "0")
            last_p = int(raw_last) if str(raw_last).isdigit() else 0
            if (now_ts - last_p) >= 86400:
                res_p = await db.run_retention_purge(retention_days=180)
                await db.set_setting("last_retention_purge_ts", str(now_ts))
                if res_p["total"] > 0 or res_p["sms_scrubbed"] > 0:
                    logger.info("Daily retention purge completed: %s", res_p)
    except Exception:  # noqa: BLE001
        logger.exception("Daily retention purge failed")

    # 6) Auto-expire ended Flash Sale announcements, publish due scheduled posts & refresh Live Channel Boards
    try:
        import app.channel_board as _cb_mod
        await _cb_mod.expire_flash_sale_channel_posts(bot, db, settings)
        if hasattr(_cb_mod, "publish_due_scheduled_posts"):
            await _cb_mod.publish_due_scheduled_posts(bot, db, settings)
        await _cb_mod.refresh_channel_board(bot, db, settings, force_new=False)
    except Exception:  # noqa: BLE001
        logger.exception("Channel board refresh failed")


async def feedback_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handles fb:ok:<oid> and fb:bad:<oid> post-purchase feedback taps."""
    query = update.callback_query
    user = update.effective_user
    if not query or not user:
        return
    bd = context.application.bot_data
    db: Database = bd["db"]
    settings: Settings = bd["settings"]
    parts = (query.data or "").split(":")
    action = parts[1] if len(parts) > 2 else ""
    try:
        oid = int(parts[2]) if len(parts) > 2 else 0
    except ValueError:
        oid = 0
    if oid <= 0 or action not in ("ok", "bad"):
        await query.answer()
        return

    lang = await db.get_user_lang(user.id)
    sw = lang == "sw"
    order = await db.record_order_feedback(oid, user.id, 1 if action == "ok" else -1)
    if not order:
        await query.answer("Asante, maoni tayari yamepokelewa." if sw else "Thanks, feedback already recorded.")
        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except TelegramError:
            pass
        return

    if action == "ok":
        await query.answer("🙏 Asante sana!" if sw else "🙏 Thank you!")
        txt = (
            "🎉 <b>Asante kwa kutuamini!</b>\n\n"
            "<blockquote>Tumefurahi kusikia huduma imefanya kazi vizuri.\n"
            "💡 Alika marafiki zako upate kamisheni moja kwa moja kwenye Wallet yako!</blockquote>"
            if sw
            else "🎉 <b>Thank you for the positive feedback!</b>\n\n"
            "<blockquote>We're glad everything worked smoothly.\n"
            "💡 Invite friends with your referral link to earn instant Wallet commission!</blockquote>"
        )
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton(text=("🤝 Alika Marafiki & Pata Pesa" if sw else "🤝 Invite & Earn"), callback_data="m:ref")],
            [InlineKeyboardButton(text=("🏠 Menu Kuu" if sw else "🏠 Main Menu"), callback_data="m:home")],
        ])
        try:
            await query.edit_message_text(txt, parse_mode=ParseMode.HTML, reply_markup=kb)
        except TelegramError:
            pass
        return

    # Customer reported an issue -> auto-open Live Support pre-tagged with the order
    await query.answer("💬 Tunafungua msaada..." if sw else "💬 Opening support...")
    auto_note = f"[Feedback Issue] Order #{order['order_code']} — {order['product_name_snapshot']} (Item #{order.get('qr_stock_id') or '-'})"
    await db.add_support_message(user.id, "CUSTOMER", auto_note)
    set_await(context, "support_msg")

    for op_id in settings.operator_ids:
        try:
            await context.bot.send_message(
                chat_id=op_id,
                text=(
                    f"⚠️ <b>Post-Purchase Issue Reported</b>\n\n"
                    f"<blockquote>🧾 <b>Order:</b> <code>#{esc(order['order_code'])}</code>\n"
                    f"📦 <b>Plan:</b> {esc(order['product_name_snapshot'])}\n"
                    f"🎟️ <b>Stock Item:</b> #{order.get('qr_stock_id') or '-'}\n"
                    f"👤 <b>Customer:</b> {esc(user.full_name)} [<code>{user.id}</code>]</blockquote>\n"
                    "Open /inbox to reply directly."
                ),
                parse_mode=ParseMode.HTML,
            )
        except TelegramError:
            pass

    txt = (
        f"🛠️ <b>Tuko hapa kukusaidia — Oda #{esc(order['order_code'])}</b>\n\n"
        "<blockquote>Tumefungua tiketi ya <b>Live Support</b> yenye taarifa za oda yako tayari.\n"
        "Tafadhali andika au tuma screenshot ya tatizo unalopata hapa chini sasa hivi:</blockquote>"
        if sw
        else f"🛠️ <b>We're here to help — Order #{esc(order['order_code'])}</b>\n\n"
        "<blockquote>We opened a <b>Live Support</b> ticket pre-filled with your order details.\n"
        "Please describe the issue or send a screenshot below right now:</blockquote>"
    )
    try:
        await query.edit_message_text(txt, parse_mode=ParseMode.HTML, reply_markup=cancel_await_kb(lang))
    except TelegramError:
        pass


async def run_wallet_auto_renew_sweep(context: ContextTypes.DEFAULT_TYPE) -> dict[str, int]:
    """Process opt-in Wallet Auto-Renewals for all eligible services nearing expiry."""
    import time as _ar_t

    stats = {"renewed": 0, "warned": 0, "skipped": 0}
    bd = context.application.bot_data
    db: Database = bd["db"]
    bot = context.bot
    verifier = bd.get("verifier")
    xui_c = bd.get("xui")
    if not hasattr(db, "get_auto_renew_candidates"):
        return stats
    if (await db.get_setting("auto_renew_enabled", "1")) != "1":
        return stats

    inflight: set[int] = bd.setdefault("_autorenew_inflight", set())
    now_ts = int(_ar_t.time())
    candidates = await db.get_auto_renew_candidates(limit=12)

    for item in candidates:
        oid = int(item["id"])
        if oid in inflight:
            stats["skipped"] += 1
            continue
        inflight.add(oid)
        try:
            lang = item.get("lang") or "en"
            sw = lang == "sw"
            uid = int(item["user_id"])
            chat_id = int(item["chat_id"])
            pid = int(item["product_id"])
            pname = item["name_sw"] if sw else item["name_en"]
            has_xui_uuid = bool(str(item.get("xui_client_uuid") or "").strip())
            xui_ems = [e.strip() for e in str(item.get("xui_client_email") or "").split(",") if e.strip()]

            # For 3x-ui services, verify live panel expiry/quota so manually-renewed plans aren't double-charged
            if has_xui_uuid and xui_ems and xui_c and getattr(xui_c, "configured", False):
                try:
                    st = await asyncio.to_thread(xui_c.get_client_usage, xui_ems[0])
                except Exception:
                    st = None
                if st:
                    exp_ts = st.get("expiry_ts")
                    tot_b = int(st.get("total_bytes") or 0)
                    rem_b = st.get("rem_bytes")
                    far_expiry = bool(exp_ts and int(exp_ts) > now_ts + 21600)
                    plenty_data = (tot_b == 0) or (rem_b is not None and int(rem_b) > int(tot_b * 0.05))
                    if far_expiry and plenty_data:
                        stats["skipped"] += 1
                        continue

            rnw_target = int(item.get("renew_target_order_id") or oid) if has_xui_uuid else None
            res = await db.purchase_with_wallet_atomic(
                user_id=uid,
                chat_id=chat_id,
                product_id=pid,
                lang=lang,
                quantity=1,
                renew_target_order_id=rnw_target,
            )

            if res.get("ok"):
                new_ord = res["order"]
                await db.mark_order_auto_renewed(oid, new_order_id=int(new_ord["id"]))
                delivered_ok = True
                if verifier is not None:
                    if new_ord.get("renew_target_order_id"):
                        delivered_ok = bool(await verifier.renew_and_deliver_xui(bot, new_ord, lang))
                    else:
                        delivered_ok = bool(
                            await verifier.deliver_and_mark(
                                bot, new_ord, res.get("qr_items") or res.get("qr_item") or []
                            )
                        )
                    if delivered_ok:
                        try:
                            await verifier._reward_referrer(bot, new_ord)
                            await verifier._credit_vendor(bot, new_ord)
                        except Exception:
                            logger.warning("Auto-renew post-hook failed for #%s", new_ord.get("order_code"))
                    else:
                        logger.warning("Auto-renew delivery failed for #%s (will retry via verifier)", new_ord.get("order_code"))
                        continue

                rec_txt = (
                    f"🔁✅ <b>Auto-Renew Imefanikiwa — #{esc(new_ord['order_code'])}</b>\n\n"
                    f"<blockquote>📦 <b>Huduma:</b> {esc(pname)}\n"
                    f"💰 <b>Imekatwa Wallet:</b> <b>{esc(new_ord['expected_amount'])} USDT</b>\n"
                    f"👛 <b>Salio Jipya:</b> <b>{res['new_balance_usdt']:.2f} USDT</b></blockquote>\n"
                    "<i>Unaweza kuzima Auto-Renew wakati wowote kupitia Huduma Zangu Hai.</i>"
                    if sw
                    else f"🔁✅ <b>Auto-Renew Completed — #{esc(new_ord['order_code'])}</b>\n\n"
                    f"<blockquote>📦 <b>Service:</b> {esc(pname)}\n"
                    f"💰 <b>Charged from Wallet:</b> <b>{esc(new_ord['expected_amount'])} USDT</b>\n"
                    f"👛 <b>New Wallet Balance:</b> <b>{res['new_balance_usdt']:.2f} USDT</b></blockquote>\n"
                    "<i>You can toggle Auto-Renew anytime under Active Services.</i>"
                )
                try:
                    await bot.send_message(
                        chat_id=chat_id,
                        text=rec_txt,
                        parse_mode=ParseMode.HTML,
                        link_preview_options=LinkPreviewOptions(is_disabled=True),
                    )
                except Forbidden:
                    await db.mark_user_blocked(uid, True)
                except TelegramError:
                    pass
                stats["renewed"] += 1
            else:
                err = str(res.get("error") or "")
                if err in ("insufficient_balance", "out_of_stock"):
                    if await db.mark_order_auto_renew_warned(oid, cooldown_s=86400):
                        if err == "insufficient_balance":
                            warn_txt = (
                                f"⚠️ <b>Auto-Renew Imeshindwa (Salio Halitoshi) — {esc(pname)}</b>\n\n"
                                f"<blockquote>Oda <code>#{esc(item['order_code'])}</code> inakaribia kuisha lakini salio lako la Wallet ni <b>{res.get('balance_usdt', 0):.2f} USDT</b> "
                                f"(unahitaji <b>{res.get('needed_usdt', 0):.2f} USDT</b>, pungufu <b>{res.get('short_usdt', 0):.2f} USDT</b>).\n\n"
                                "Ongeza salio la Wallet ili Auto-Renew iendelee au lipa moja kwa moja sasa.</blockquote>"
                                if sw
                                else f"⚠️ <b>Auto-Renew Paused (Low Wallet Balance) — {esc(pname)}</b>\n\n"
                                f"<blockquote>Order <code>#{esc(item['order_code'])}</code> is expiring soon, but your Wallet has <b>{res.get('balance_usdt', 0):.2f} USDT</b> "
                                f"(needs <b>{res.get('needed_usdt', 0):.2f} USDT</b>, short by <b>{res.get('short_usdt', 0):.2f} USDT</b>).\n\n"
                                "Top up your Wallet or renew manually below to avoid interruption.</blockquote>"
                            )
                            rnw_cb = f"o:rnw:{rnw_target}" if rnw_target else f"p:v:{pid}"
                            wkb = InlineKeyboardMarkup([
                                [make_button("💳 Ongeza Salio (Wallet)" if sw else "💳 Top Up Wallet", "m:wal", "primary")],
                                [make_button("🔄 Renew Sasa" if sw else "🔄 Renew Now", rnw_cb, "success")],
                            ])
                        else:
                            warn_txt = (
                                f"⚠️ <b>Auto-Renew Imesimama (Stock Imeisha) — {esc(pname)}</b>\n\n"
                                f"<blockquote>Hatujakata pesa yoyote kutoka Wallet yako kwa oda <code>#{esc(item['order_code'])}</code> kwa sababu stock imekwisha kwa sasa.</blockquote>"
                                if sw
                                else f"⚠️ <b>Auto-Renew Skipped (Out of Stock) — {esc(pname)}</b>\n\n"
                                f"<blockquote>No funds were deducted for order <code>#{esc(item['order_code'])}</code> because stock is temporarily unavailable.</blockquote>"
                            )
                            wkb = InlineKeyboardMarkup([
                                [InlineKeyboardButton("🛒 Duka / Shop" if sw else "🛒 Browse Shop", callback_data="m:shop")]
                            ])
                        try:
                            await bot.send_message(
                                chat_id=chat_id,
                                text=warn_txt,
                                parse_mode=ParseMode.HTML,
                                reply_markup=wkb,
                                link_preview_options=LinkPreviewOptions(is_disabled=True),
                            )
                        except Forbidden:
                            await db.mark_user_blocked(uid, True)
                        except TelegramError:
                            pass
                        stats["warned"] += 1
                else:
                    stats["skipped"] += 1
        finally:
            inflight.discard(oid)
        await asyncio.sleep(0.05)

    return stats
