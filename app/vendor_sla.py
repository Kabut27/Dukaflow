"""Vendor Manual Order SLA Monitor (6h vendor reminder, 12h owner alert, optional 24h auto-refund)."""
from __future__ import annotations

import logging
import time
from decimal import Decimal
from typing import Any

from telegram.constants import ParseMode

from app.locales import esc

logger = logging.getLogger(__name__)

_LAST_SLA_TICK: float = 0.0
_SLA_MIN_INTERVAL_S: float = 300.0


async def run_vendor_sla_check(
    bot: Any,
    db: Any,
    settings: Any,
    *,
    force: bool = False,
    now_ts: int | None = None,
) -> dict[str, int]:
    """Scan undelivered PAID manual vendor orders and enforce 6h/12h/24h SLA."""
    global _LAST_SLA_TICK
    now_f = time.monotonic()
    if not force and (now_f - _LAST_SLA_TICK) < _SLA_MIN_INTERVAL_S:
        return {"checked": 0, "reminded": 0, "escalated": 0, "refunded": 0}
    _LAST_SLA_TICK = now_f

    now = int(now_ts if now_ts is not None else time.time())
    enabled = (await db.get_setting("sla_enabled", "1")).strip() == "1"
    if not enabled and not force:
        return {"checked": 0, "reminded": 0, "escalated": 0, "refunded": 0}

    auto_refund_on = (await db.get_setting("sla_auto_refund", "0")).strip() == "1"
    try:
        rem_h = max(1, int((await db.get_setting("sla_remind_hours", "6")).strip() or "6"))
    except ValueError:
        rem_h = 6
    try:
        esc_h = max(rem_h + 1, int((await db.get_setting("sla_escalate_hours", "12")).strip() or "12"))
    except ValueError:
        esc_h = 12
    try:
        ref_h = max(esc_h + 1, int((await db.get_setting("sla_refund_hours", "24")).strip() or "24"))
    except ValueError:
        ref_h = 24

    def _fetch_open_manual() -> list[dict[str, Any]]:
        conn = getattr(db, "_conn", None)
        if conn is None:
            return []
        o_cols = {r[1] for r in conn.execute("PRAGMA table_info(orders)").fetchall()}
        if "vendor_delivered_at" not in o_cols or "escrow_released" not in o_cols:
            return []
        rows = conn.execute(
            """
            SELECT o.id, o.order_code, o.user_id, o.product_name_snapshot,
                   o.payment_method, o.expected_amount,
                   COALESCE(o.expected_amount_tzs, 0) AS expected_amount_tzs,
                   COALESCE(o.paid_at, o.created_at) AS paid_ts,
                   v.id AS vendor_id, v.user_id AS vendor_user_id, v.shop_name
            FROM orders o
            JOIN products p ON p.id = o.product_id
            JOIN vendors v ON v.id = p.vendor_id
            WHERE o.status = 'PAID'
              AND o.refunded_at IS NULL
              AND COALESCE(o.escrow_released, 0) = 0
              AND o.vendor_delivered_at IS NULL
              AND UPPER(COALESCE(p.product_type, '')) = 'MANUAL'
            ORDER BY paid_ts ASC
            LIMIT 50
            """
        ).fetchall()
        return [dict(r) for r in rows]

    open_orders = await db._run_db(_fetch_open_manual) if hasattr(db, "_run_db") else _fetch_open_manual()
    stats = {"checked": len(open_orders), "reminded": 0, "escalated": 0, "refunded": 0}
    rate = await db.get_tzs_rate(settings.usdt_to_tzs_rate) if hasattr(db, "get_tzs_rate") else int(getattr(settings, "usdt_to_tzs_rate", 2700))

    for o in open_orders:
        oid = int(o["id"])
        age_s = max(0, now - int(o["paid_ts"] or now))
        age_h = age_s / 3600.0
        code = str(o["order_code"])
        shop = str(o["shop_name"])
        pname = str(o["product_name_snapshot"])

        if auto_refund_on and age_h >= ref_h:
            done_k = f"sla_ref:{oid}"
            if (await db.get_setting(done_k, "")) != "1":
                ref_res = None
                try:
                    if hasattr(db, "refund_disputed_vendor_order_atomic"):
                        ref_res = await db.refund_disputed_vendor_order_atomic(oid, default_tzs_rate=rate)
                    elif hasattr(db, "refund_order_atomic"):
                        ref_res = await db.refund_order_atomic(oid, mode="wallet", admin_id=0)
                except Exception as exc:
                    logger.warning("SLA auto-refund failed for #%s: %s", code, exc)
                if ref_res:
                    await db.set_setting(done_k, "1")
                    stats["refunded"] += 1
                    amt_r = (
                        ref_res.get("refund_usdt") or ref_res.get("credited_usdt") or o.get("expected_amount") or "0.00"
                        if isinstance(ref_res, dict)
                        else o.get("expected_amount") or "0.00"
                    )
                    if bot is not None and hasattr(bot, "send_message"):
                        try:
                            await bot.send_message(
                                chat_id=int(o["user_id"]),
                                text=(
                                    f"💸 <b>Auto-Refund (SLA {ref_h}h) — Oda #{esc(code)}</b>\n\n"
                                    f"Muuzaji (<b>{esc(shop)}</b>) hakutuma huduma ndani ya saa {ref_h}. "
                                    f"Salio la <b>${Decimal(str(amt_r)):.2f} USDT</b> limerudishwa kwenye Wallet yako."
                                ),
                                parse_mode=ParseMode.HTML,
                            )
                        except Exception:
                            pass
                        try:
                            await bot.send_message(
                                chat_id=int(o["vendor_user_id"]),
                                text=(
                                    f"⚠️ <b>Oda #{esc(code)} Imerefundiwa (SLA {ref_h}h)</b>\n\n"
                                    f"Bidhaa: {esc(pname)}\n"
                                    f"Kwa kuwa huduma haikutumwa ndani ya saa {ref_h}, mfumo umerudisha pesa kwa mteja na kufuta Escrow."
                                ),
                                parse_mode=ParseMode.HTML,
                            )
                        except Exception:
                            pass
                    continue

        if age_h >= esc_h:
            adm_k = f"sla_adm:{oid}"
            if (await db.get_setting(adm_k, "")) != "1":
                await db.set_setting(adm_k, "1")
                stats["escalated"] += 1
                if bot is not None and hasattr(bot, "send_message"):
                    for aid in getattr(settings, "admin_ids", ()) or ():
                        try:
                            await bot.send_message(
                                chat_id=int(aid),
                                text=(
                                    f"🚨 <b>Tahadhari ya SLA ({int(age_h)}h) — Vendor Hajatumia Huduma</b>\n\n"
                                    f"🧾 Oda: <code>#{esc(code)}</code> · {esc(pname)}\n"
                                    f"🏪 Duka: <b>{esc(shop)}</b>\n"
                                    f"👤 Mteja ID: <code>{o['user_id']}</code>\n\n"
                                    "<i>Unaweza kumkumbusha vendor au kurefund kupitia Mini App / Admin Panel.</i>"
                                ),
                                parse_mode=ParseMode.HTML,
                            )
                        except Exception:
                            pass

        if age_h >= rem_h:
            rem_k = f"sla_rem:{oid}"
            if (await db.get_setting(rem_k, "")) != "1":
                await db.set_setting(rem_k, "1")
                stats["reminded"] += 1
                if bot is not None and hasattr(bot, "send_message"):
                    try:
                        await bot.send_message(
                            chat_id=int(o["vendor_user_id"]),
                            text=(
                                f"⏰ <b>Ukumbusho wa Oda — #{esc(code)}</b>\n\n"
                                f"Mteja wako anasubiri huduma: <b>{esc(pname)}</b> (imepita saa {int(age_h)}).\n"
                                "Tafadhali tuma huduma mapema kupitia Mini App (<b>🏪 Duka Langu → Oda</b>) ili Escrow yako iachiliwe."
                            ),
                            parse_mode=ParseMode.HTML,
                        )
                    except Exception:
                        pass

    return stats
