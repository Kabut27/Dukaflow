from __future__ import annotations

import asyncio
import functools
import logging
import threading
from concurrent.futures import ThreadPoolExecutor
import os
import secrets
import shutil
import sqlite3
import tempfile
import time
from datetime import datetime, timezone
from decimal import Decimal, ROUND_CEILING, ROUND_DOWN, ROUND_HALF_UP
from pathlib import Path
from typing import Any

from app.database_redeem import RedeemMixin
from app.database_lifecycle import LifecycleMixin
from app.database_ops_ext import OpsExtMixin
from app.database_topup import TopupMixin
from app.database_vendor import VendorMixin
from app.database_growth import GrowthMixin
from app.database_cart import CartMixin
from app.pricing import resolve_qty_pricing
from app.db_async import offload_db
from app.product_types import normalize_type
from app.redeem import RedeemCrypto, normalize_code
from app.selcom import SELCOM, compute_tzs_amount

logger = logging.getLogger(__name__)

DEFAULT_PRODUCTS = [
    (
        "Global eSIM — 3 Days",
        "Global eSIM — Siku 3",
        "High-speed global roaming eSIM valid for 3 days. Instant QR delivery.",
        "eSIM ya kimataifa yenye kasi kubwa kwa siku 3. QR inatumwa papo hapo.",
        "1.00",
    ),
    (
        "Global eSIM — 7 Days",
        "Global eSIM — Siku 7",
        "High-speed global roaming eSIM valid for 7 days. Instant QR delivery.",
        "eSIM ya kimataifa yenye kasi kubwa kwa siku 7. QR inatumwa papo hapo.",
        "3.00",
    ),
    (
        "Global eSIM — 14 Days",
        "Global eSIM — Siku 14",
        "High-speed global roaming eSIM valid for 14 days. Instant QR delivery.",
        "eSIM ya kimataifa yenye kasi kubwa kwa siku 14. QR inatumwa papo hapo.",
        "6.00",
    ),
    (
        "Global eSIM — 30 Days",
        "Global eSIM — Siku 30",
        "High-speed global roaming eSIM valid for 30 days. Instant QR delivery.",
        "eSIM ya kimataifa yenye kasi kubwa kwa siku 30. QR inatumwa papo hapo.",
        "10.00",
    ),
]


MAX_QR_TEXT_LEN = 2000
MAX_ACT_LEN = 300
MAX_NOTE_LEN = 500


def split_stock_line(raw: str) -> tuple[str, str, str]:
    """'main | admin note' -> (main, "", admin_note). The activation code is never set here;
    it is added later from the eSIM's own page (🔑 Activation Code button)."""
    main, _, note = raw.partition("|")
    return main.strip(), "", note.strip()[:MAX_NOTE_LEN]


MAX_PRICE = Decimal("100000")
# Only EXPIRED orders can still receive a late payment. CANCELLED orders are never polled again.
LATE_STATUSES = ("EXPIRED",)


class ManualApprovalLimit(Exception):
    """The user already has the maximum number of Selcom orders waiting for an admin."""


class OrderLimitReached(Exception):
    """Too many unpaid orders from one user inside the anti-spam window."""


class CouponInvalidError(Exception):
    """The supplied promo code is invalid, expired, exhausted, blocked, or already used."""


def _units(amount: str | Decimal) -> int:
    """USDT amount -> integer units of 1/10000 USDT (so SQLite can SUM() it exactly)."""
    return int((Decimal(str(amount)) * 10000).to_integral_value(ROUND_HALF_UP))


ORDERS_DDL = """
CREATE TABLE IF NOT EXISTS {name} (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    order_code TEXT NOT NULL UNIQUE,
    user_id INTEGER NOT NULL REFERENCES users(user_id),
    product_id INTEGER NOT NULL REFERENCES products(id),
    product_name_snapshot TEXT NOT NULL,
    base_price_usdt TEXT NOT NULL,
    expected_amount TEXT NOT NULL,
    expected_amount_units INTEGER NOT NULL DEFAULT 0,
    payment_method TEXT NOT NULL CHECK(payment_method IN ('BINANCE_PAY', 'BEP20', 'TRC20', 'REDEEM', 'SELCOM_LIPA', 'WALLET', 'DALIPAY')),
    status TEXT NOT NULL DEFAULT 'PENDING'
        CHECK(status IN ('PENDING', 'PAID', 'PAID_NO_STOCK', 'EXPIRED', 'CANCELLED', 'AWAITING_APPROVAL', 'REJECTED')),
    tx_uid TEXT,
    tx_id TEXT,
    qr_stock_id INTEGER REFERENCES qr_stock(id),
    chat_id INTEGER NOT NULL,
    payment_message_id INTEGER,
    created_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    paid_at INTEGER,
    delivered_at INTEGER,
    delivery_attempts INTEGER NOT NULL DEFAULT 0,
    payer_binance_id TEXT,
    submitted_tx_id TEXT,
    submit_flag TEXT,
    currency TEXT DEFAULT 'USDT',
    expected_amount_tzs INTEGER,
    proof_file_id TEXT,
    proof_unique_id TEXT,
    proof_is_doc INTEGER NOT NULL DEFAULT 0,
    proof_submitted_at INTEGER,
    reviewed_by INTEGER,
    reviewed_at INTEGER,
    coupon_code TEXT,
    discount_usdt TEXT,
    referral_credited INTEGER NOT NULL DEFAULT 0,
    quantity INTEGER NOT NULL DEFAULT 1,
    nudge_sent_at INTEGER
)
"""


def _utc_now_ts() -> int:
    return int(time.time())


def _display_tz():
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
    name = os.getenv("DISPLAY_TIMEZONE", "Africa/Dar_es_Salaam").strip() or "Africa/Dar_es_Salaam"
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, KeyError, ValueError):
        return timezone.utc


def _month_start_ts() -> int:
    now = datetime.now(_display_tz())
    start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    return int(start.timestamp())


def _day_start_ts() -> int:
    now = datetime.now(_display_tz())
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    return int(start.timestamp())


def _fmt_price(value: str | Decimal | float) -> str:
    d = Decimal(str(value))
    if not d.is_finite() or d <= 0 or d > MAX_PRICE:
        raise ValueError("Price must be a positive number up to 100000")
    d = d.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if d <= 0:
        raise ValueError("Price too small")
    return f"{d:.2f}"


class Database(RedeemMixin, TopupMixin, LifecycleMixin, OpsExtMixin, VendorMixin, GrowthMixin, CartMixin):
    """SQLite persistence layer with WAL mode and asyncio.Lock concurrency safety."""

    def __init__(self, db_path: str, redeem: RedeemCrypto) -> None:
        self.db_path = db_path
        self.redeem = redeem
        self._db_thread_lock = threading.RLock()
        self._db_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="dukabot-db")
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(db_path, check_same_thread=False, timeout=30.0)
        self._conn.row_factory = sqlite3.Row
        self._init_db()
        self._ensure_xui_extended_schema()
        self._ensure_growth_v2_schema()
        self._ensure_admin_ops_schema()
        self._init_cart_and_growth3_schema()

    def _ensure_growth_v2_schema(self) -> None:
        """Idempotent migration for Vendor-Scoped Coupons & Channel Analytics."""
        cur = self._conn.cursor()
        c_cols = {r['name'] for r in cur.execute('PRAGMA table_info(coupons)').fetchall()}
        if 'vendor_id' not in c_cols:
            cur.execute('ALTER TABLE coupons ADD COLUMN vendor_id INTEGER')
        u_cols = {r['name'] for r in cur.execute('PRAGMA table_info(users)').fetchall()}
        if 'source_channel' not in u_cols:
            cur.execute('ALTER TABLE users ADD COLUMN source_channel TEXT')
        o_cols = {r['name'] for r in cur.execute('PRAGMA table_info(orders)').fetchall()}
        if 'source_channel' not in o_cols:
            cur.execute('ALTER TABLE orders ADD COLUMN source_channel TEXT')
        cur.execute(
            '''
            CREATE TABLE IF NOT EXISTS channel_clicks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                channel_tag TEXT NOT NULL,
                user_id INTEGER NOT NULL,
                is_new_user INTEGER NOT NULL DEFAULT 0,
                target_type TEXT NOT NULL DEFAULT 'shop',
                product_id INTEGER,
                created_at INTEGER NOT NULL
            )
            '''
        )
        cur.execute('CREATE INDEX IF NOT EXISTS idx_ch_clicks_tag ON channel_clicks(channel_tag, created_at)')
        cur.execute('CREATE INDEX IF NOT EXISTS idx_orders_src_ch ON orders(source_channel, status)')
        self._conn.commit()

    def _ensure_admin_ops_schema(self) -> None:
        """Idempotent migration for Order Refunds & Cross-Product Replacements."""
        cur = self._conn.cursor()
        o_cols = {r['name'] for r in cur.execute('PRAGMA table_info(orders)').fetchall()}
        for col, ddl in (
            ('refunded_at', 'INTEGER'),
            ('refund_amount_usdt', 'TEXT'),
            ('refund_method', 'TEXT'),
            ('refunded_by', 'INTEGER'),
            ('replaced_by_order_id', 'INTEGER'),
            ('replacement_for_order_id', 'INTEGER'),
            ('user_hidden', 'INTEGER NOT NULL DEFAULT 0'),
        ):
            if col not in o_cols:
                cur.execute(f'ALTER TABLE orders ADD COLUMN {col} {ddl}')
        p_cols = {r['name'] for r in cur.execute('PRAGMA table_info(products)').fetchall()}
        if 'local_price_only' not in p_cols:
            cur.execute('ALTER TABLE products ADD COLUMN local_price_only INTEGER NOT NULL DEFAULT 0')
        for col, ddl in (
            ('dalipay_uuid', 'TEXT'),
            ('dalipay_reference', 'TEXT'),
            ('dalipay_external_id', 'TEXT'),
            ('dalipay_provider', 'TEXT'),
            ('dalipay_phone', 'TEXT'),
            ('dalipay_status', 'TEXT'),
            ('dalipay_error', 'TEXT'),
            ('dalipay_pushed_at', 'INTEGER'),
        ):
            if col not in o_cols:
                cur.execute(f'ALTER TABLE orders ADD COLUMN {col} {ddl}')
        cur.execute('CREATE INDEX IF NOT EXISTS idx_orders_dalipay_uuid ON orders(dalipay_uuid)')
        cur.execute('CREATE INDEX IF NOT EXISTS idx_orders_dalipay_ext ON orders(dalipay_external_id)')
        t_tbl = cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='wallet_topups'").fetchone()
        if t_tbl:
            t_cols = {r['name'] for r in cur.execute('PRAGMA table_info(wallet_topups)').fetchall()}
            for col, ddl in (
                ('dalipay_uuid', 'TEXT'),
                ('dalipay_reference', 'TEXT'),
                ('dalipay_external_id', 'TEXT'),
                ('dalipay_provider', 'TEXT'),
                ('dalipay_phone', 'TEXT'),
                ('dalipay_status', 'TEXT'),
                ('dalipay_error', 'TEXT'),
                ('dalipay_pushed_at', 'INTEGER'),
            ):
                if col not in t_cols:
                    cur.execute(f'ALTER TABLE wallet_topups ADD COLUMN {col} {ddl}')
            cur.execute('CREATE INDEX IF NOT EXISTS idx_topups_dalipay_uuid ON wallet_topups(dalipay_uuid)')
            cur.execute('CREATE INDEX IF NOT EXISTS idx_topups_dalipay_ext ON wallet_topups(dalipay_external_id)')
        self._conn.commit()
        self._upgrade_table_check_for_dalipay('orders', "'WALLET')", "'WALLET', 'DALIPAY')")
        self._upgrade_table_check_for_dalipay('wallet_topups', "'SELCOM_LIPA')", "'SELCOM_LIPA', 'DALIPAY')")

    def _ensure_xui_extended_schema(self) -> None:
        """Idempotent migration for 3x-ui locked-file UUIDs, per-product Host/SNI & Renewals."""
        cur = self._conn.cursor()
        o_cols = {r['name'] for r in cur.execute('PRAGMA table_info(orders)').fetchall()}
        for col, ddl in (
            ('xui_client_email', 'TEXT'),
            ('xui_config_uri', 'TEXT'),
            ('xui_client_uuid', 'TEXT'),
            ('xui_inbound_id', 'INTEGER NOT NULL DEFAULT 0'),
            ('renew_target_order_id', 'INTEGER'),
            ('ssh_username', 'TEXT'),
            ('auto_renew', 'INTEGER NOT NULL DEFAULT 0'),
            ('auto_renewed_at', 'INTEGER'),
            ('auto_renew_warned_at', 'INTEGER'),
            ('xui_last_switched_at', 'INTEGER'),
        ):
            if col not in o_cols:
                cur.execute(f'ALTER TABLE orders ADD COLUMN {col} {ddl}')
        p_cols = {r['name'] for r in cur.execute('PRAGMA table_info(products)').fetchall()}
        for col, ddl in (
            ('xui_inbound_id', 'INTEGER NOT NULL DEFAULT 0'),
            ('xui_gb_limit', 'REAL NOT NULL DEFAULT 0'),
            ('xui_protocol', "TEXT NOT NULL DEFAULT 'vless'"),
            ('xui_host', 'TEXT'),
            ('xui_sni', 'TEXT'),
            ('xui_port', 'INTEGER'),
            ('xui_trial_enabled', 'INTEGER NOT NULL DEFAULT 0'),
            ('xui_trial_hours', 'INTEGER'),
            ('xui_trial_gb', 'REAL'),
        ):
            if col not in p_cols:
                cur.execute(f'ALTER TABLE products ADD COLUMN {col} {ddl}')
        q_cols = {r['name'] for r in cur.execute('PRAGMA table_info(qr_stock)').fetchall()}
        if 'xui_uuid' not in q_cols:
            cur.execute('ALTER TABLE qr_stock ADD COLUMN xui_uuid TEXT')
        # Migrate xui_trial_claims from PRIMARY KEY(user_id) -> PRIMARY KEY(user_id, product_id)
        tc_cols = {r['name'] for r in cur.execute('PRAGMA table_info(xui_trial_claims)').fetchall()}
        if tc_cols and 'product_id' not in tc_cols:
            cur.execute(
                '''
                CREATE TABLE xui_trial_claims_v2 (
                    user_id INTEGER NOT NULL,
                    product_id INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL CHECK(status IN ('PENDING', 'CLAIMED')),
                    client_email TEXT NOT NULL DEFAULT '',
                    client_uuid TEXT NOT NULL DEFAULT '',
                    inbound_id INTEGER NOT NULL DEFAULT 0,
                    protocol TEXT NOT NULL DEFAULT '',
                    gb_limit REAL NOT NULL DEFAULT 0,
                    hours_limit INTEGER NOT NULL DEFAULT 0,
                    uri TEXT NOT NULL DEFAULT '',
                    expiry_ts INTEGER NOT NULL DEFAULT 0,
                    claimed_at INTEGER NOT NULL,
                    revoked_at INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (user_id, product_id)
                )
                '''
            )
            cur.execute(
                '''
                INSERT INTO xui_trial_claims_v2 (
                    user_id, product_id, status, client_email, client_uuid,
                    inbound_id, protocol, gb_limit, hours_limit, uri,
                    expiry_ts, claimed_at, revoked_at
                )
                SELECT
                    user_id, 0, status, client_email, client_uuid,
                    inbound_id, protocol, gb_limit, hours_limit, uri,
                    expiry_ts, claimed_at, 0
                FROM xui_trial_claims
                '''
            )
            cur.execute('DROP TABLE xui_trial_claims')
            cur.execute('ALTER TABLE xui_trial_claims_v2 RENAME TO xui_trial_claims')
        elif tc_cols and 'revoked_at' not in tc_cols:
            cur.execute('ALTER TABLE xui_trial_claims ADD COLUMN revoked_at INTEGER NOT NULL DEFAULT 0')
        self._conn.commit()

    def _init_db(self) -> None:
        cur = self._conn.cursor()
        cur.execute("PRAGMA journal_mode=WAL;")
        sync_mode = os.getenv("DB_SYNCHRONOUS", "FULL").strip().upper()
        if sync_mode not in ("FULL", "NORMAL", "EXTRA"):
            sync_mode = "FULL"
        cur.execute(f"PRAGMA synchronous={sync_mode};")
        cur.execute("PRAGMA foreign_keys=ON;")
        cur.execute("PRAGMA busy_timeout=5000;")
        cur.execute("PRAGMA temp_store=MEMORY;")
        cur.execute("PRAGMA cache_size=-8000;")

        cur.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                full_name TEXT,
                lang TEXT NOT NULL DEFAULT 'en',
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS products (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name_en TEXT NOT NULL,
                name_sw TEXT NOT NULL,
                desc_en TEXT NOT NULL DEFAULT '',
                desc_sw TEXT NOT NULL DEFAULT '',
                price_usdt TEXT NOT NULL,
                is_active INTEGER NOT NULL DEFAULT 1,
                is_deleted INTEGER NOT NULL DEFAULT 0,
                created_at INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS qr_stock (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                product_id INTEGER NOT NULL REFERENCES products(id) ON DELETE CASCADE,
                item_type TEXT NOT NULL CHECK(item_type IN ('PHOTO', 'TEXT')),
                photo_file_id TEXT,
                qr_text TEXT,
                caption TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'AVAILABLE' CHECK(status IN ('AVAILABLE', 'SOLD')),
                order_id INTEGER,
                added_by INTEGER,
                created_at INTEGER NOT NULL,
                sold_at INTEGER
            );
            CREATE INDEX IF NOT EXISTS idx_qr_stock_prod_status ON qr_stock(product_id, status);


            CREATE TABLE IF NOT EXISTS used_transactions (
                tx_uid TEXT PRIMARY KEY,
                raw_tx_id TEXT NOT NULL,
                order_id INTEGER NOT NULL REFERENCES orders(id),
                payment_method TEXT NOT NULL,
                amount TEXT NOT NULL,
                recorded_at INTEGER NOT NULL
            );
            """
        )
        cur.execute(ORDERS_DDL.format(name="orders"))
        self._conn.commit()
        self._migrate()
        self._init_vendor_schema(cur)
        self._init_growth_schema(cur)
        self._conn.commit()
        self._load_banned_cache()
        self._load_staff_cache()
        self._seed_default_products()

        # [SELCOM_CUSTOMER_SMS_MIGRATION]
        for _tbl in ('orders', 'wallet_topups'):
            try:
                _cols = {r[1] for r in cur.execute(f'PRAGMA table_info({_tbl})').fetchall()}
                if _cols and 'customer_sms_text' not in _cols:
                    cur.execute(f'ALTER TABLE {_tbl} ADD COLUMN customer_sms_text TEXT')
            except sqlite3.OperationalError:
                pass
        self._conn.commit()

        # [COUNTRY_LOCK_MIGRATION]
        for _tbl, _col, _ddl in (
            ('products', 'allowed_country_prefixes', "TEXT NOT NULL DEFAULT ''"),
            ('coupons', 'allowed_country_prefixes', "TEXT NOT NULL DEFAULT ''"),
            ('users', 'verified_phone', "TEXT NOT NULL DEFAULT ''"),
            ('users', 'verified_phone_at', 'INTEGER NOT NULL DEFAULT 0'),
        ):
            try:
                _cols = {r[1] for r in cur.execute(f'PRAGMA table_info({_tbl})').fetchall()}
                if _cols and _col not in _cols:
                    cur.execute(f'ALTER TABLE {_tbl} ADD COLUMN {_col} {_ddl}')
            except sqlite3.OperationalError:
                pass
        self._conn.commit()

    def _migrate(self) -> None:
        """Safe, idempotent schema upgrades for databases created by older versions."""
        self._rebuild_orders_if_needed()
        cur = self._conn.cursor()
        order_cols = {r["name"] for r in cur.execute("PRAGMA table_info(orders)").fetchall()}
        if "delivered_at" not in order_cols:
            cur.execute("ALTER TABLE orders ADD COLUMN delivered_at INTEGER")
            # Orders that were already PAID before this upgrade were delivered by the old code.
            cur.execute("UPDATE orders SET delivered_at = paid_at WHERE status = 'PAID' AND delivered_at IS NULL")
        if "delivery_attempts" not in order_cols:
            cur.execute("ALTER TABLE orders ADD COLUMN delivery_attempts INTEGER NOT NULL DEFAULT 0")

        stock_cols = {r["name"] for r in cur.execute("PRAGMA table_info(qr_stock)").fetchall()}
        if "photo_unique_id" not in stock_cols:
            cur.execute("ALTER TABLE qr_stock ADD COLUMN photo_unique_id TEXT")
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS bot_settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
            """
        )
        # Telegram file_unique_id of every QR picture the bot SENT, so an admin can send/forward
        # a QR in chat and learn which eSIM it belongs to.
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS qr_sent (
                unique_id TEXT PRIMARY KEY,
                stock_id INTEGER NOT NULL,
                created_at INTEGER NOT NULL
            )
            """
        )
        if "activation_code" not in stock_cols:
            cur.execute("ALTER TABLE qr_stock ADD COLUMN activation_code TEXT")
        if "admin_note" not in stock_cols:
            cur.execute("ALTER TABLE qr_stock ADD COLUMN admin_note TEXT")
        if "disabled" not in stock_cols:
            cur.execute("ALTER TABLE qr_stock ADD COLUMN disabled INTEGER NOT NULL DEFAULT 0")
        if "disabled_at" not in stock_cols:
            cur.execute("ALTER TABLE qr_stock ADD COLUMN disabled_at INTEGER")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_qr_stock_text ON qr_stock(qr_text)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_qr_stock_photo ON qr_stock(photo_unique_id)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_orders_deliv ON orders(status, delivered_at)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_orders_status ON orders(status, expires_at)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_orders_user ON orders(user_id, created_at DESC)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_orders_method_status_paid ON orders(payment_method, status, paid_at)")
        cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS ux_orders_tx_uid ON orders(tx_uid) WHERE tx_uid IS NOT NULL")

        # ---- v3: Binance ID, BEP20 TxID submission, redeem codes, exact SUM() reports ----
        prod_cols = {r["name"] for r in cur.execute("PRAGMA table_info(products)").fetchall()}
        user_cols_ban = {r["name"] for r in cur.execute("PRAGMA table_info(users)").fetchall()}
        if "is_banned" not in user_cols_ban:
            cur.execute("ALTER TABLE users ADD COLUMN is_banned INTEGER NOT NULL DEFAULT 0")
        if "ban_reason" not in user_cols_ban:
            cur.execute("ALTER TABLE users ADD COLUMN ban_reason TEXT NOT NULL DEFAULT ''")
        if "banned_at" not in user_cols_ban:
            cur.execute("ALTER TABLE users ADD COLUMN banned_at INTEGER")
        if "category" not in prod_cols:
            cur.execute("ALTER TABLE products ADD COLUMN category TEXT NOT NULL DEFAULT 'Global'")
        if "product_type" not in prod_cols:
            cur.execute("ALTER TABLE products ADD COLUMN product_type TEXT NOT NULL DEFAULT 'ESIM'")
        if "delivery_note" not in prod_cols:
            cur.execute("ALTER TABLE products ADD COLUMN delivery_note TEXT NOT NULL DEFAULT ''")
        if "validity_days" not in prod_cols:
            cur.execute("ALTER TABLE products ADD COLUMN validity_days INTEGER NOT NULL DEFAULT 0")
            # Auto-seed validity_days for existing plans whose name clearly specifies days (e.g. '7 Days', 'Siku 30')
            import re as _re
            for _pr in cur.execute("SELECT id, name_en, name_sw FROM products WHERE validity_days = 0").fetchall():
                _m = _re.search(r"(?:(\d+)\s*(?:days?|d\b))|(?:siku\s*(\d+))", f"{_pr['name_en']} {_pr['name_sw']}", _re.I)
                if _m:
                    _d = int(_m.group(1) or _m.group(2))
                    if 1 <= _d <= 365:
                        cur.execute("UPDATE products SET validity_days = ? WHERE id = ?", (_d, _pr["id"]))
        user_cols = {r["name"] for r in cur.execute("PRAGMA table_info(users)").fetchall()}
        for col, ddl in (
            ("binance_id", "TEXT"),
            ("referred_by", "INTEGER"),
            ("wallet_units", "INTEGER NOT NULL DEFAULT 0"),
            ("referral_earned_units", "INTEGER NOT NULL DEFAULT 0"),
            ("reseller_discount_pct", "INTEGER NOT NULL DEFAULT 0"),
            ("is_blocked", "INTEGER NOT NULL DEFAULT 0"),
        ):
            if col not in user_cols:
                cur.execute(f"ALTER TABLE users ADD COLUMN {col} {ddl}")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_users_binance_id ON users(binance_id) WHERE binance_id IS NOT NULL")
        order_cols = {r["name"] for r in cur.execute("PRAGMA table_info(orders)").fetchall()}
        for col, ddl in (
            ("expected_amount_units", "INTEGER NOT NULL DEFAULT 0"),
            ("payer_binance_id", "TEXT"),
            ("submitted_tx_id", "TEXT"),
            ("submit_flag", "TEXT"),
            # Selcom Lipa Namba (manual TZS payment)
            ("currency", "TEXT DEFAULT 'USDT'"),
            ("expected_amount_tzs", "INTEGER"),
            ("proof_file_id", "TEXT"),
            ("proof_unique_id", "TEXT"),
            ("proof_is_doc", "INTEGER NOT NULL DEFAULT 0"),
            ("proof_submitted_at", "INTEGER"),
            ("reviewed_by", "INTEGER"),
            ("reviewed_at", "INTEGER"),
            ("coupon_code", "TEXT"),
            ("discount_usdt", "TEXT"),
            ("referral_credited", "INTEGER NOT NULL DEFAULT 0"),
            ("quantity", "INTEGER NOT NULL DEFAULT 1"),
            ("nudge_sent_at", "INTEGER"),
            ("feedback_sent_at", "INTEGER"),
            ("feedback_rating", "INTEGER"),
            ("renew_reminded_at", "INTEGER"),
            ("resend_count", "INTEGER NOT NULL DEFAULT 0"),
            ("cashback_credited", "INTEGER NOT NULL DEFAULT 0"),
        ):
            if col not in order_cols:
                cur.execute(f"ALTER TABLE orders ADD COLUMN {col} {ddl}")
        stock_cols = {r["name"] for r in cur.execute("PRAGMA table_info(qr_stock)").fetchall()}
        for col, ddl in (
            ("redeem_code_hash", "TEXT"),
            ("redeem_code_enc", "TEXT"),
            ("redeem_used_at", "INTEGER"),
            ("redeemed_by", "INTEGER"),
            ("redeem_expires_at", "INTEGER"),
            ("reserve_for_redeem", "INTEGER NOT NULL DEFAULT 0"),
            ("welcome_gifted_to", "INTEGER"),
            ("welcome_gifted_at", "INTEGER"),
        ):
            if col not in stock_cols:
                cur.execute(f"ALTER TABLE qr_stock ADD COLUMN {col} {ddl}")
        if "doc_file_id" not in stock_cols:
            cur.execute("ALTER TABLE qr_stock ADD COLUMN doc_file_id TEXT")
        if "doc_file_name" not in stock_cols:
            cur.execute("ALTER TABLE qr_stock ADD COLUMN doc_file_name TEXT")
        if "delivered_at" not in stock_cols:
            cur.execute("ALTER TABLE qr_stock ADD COLUMN delivered_at INTEGER")
            cur.execute(
                "UPDATE qr_stock SET delivered_at = sold_at "
                "WHERE status = 'SOLD' AND order_id IN (SELECT id FROM orders WHERE delivered_at IS NOT NULL)"
            )
        if "batch_tag" not in stock_cols:
            cur.execute("ALTER TABLE qr_stock ADD COLUMN batch_tag TEXT")
        if "expires_at" not in stock_cols:
            cur.execute("ALTER TABLE qr_stock ADD COLUMN expires_at INTEGER")
        if "cost_units" not in stock_cols:
            cur.execute("ALTER TABLE qr_stock ADD COLUMN cost_units INTEGER NOT NULL DEFAULT 0")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_qr_stock_batch ON qr_stock(batch_tag) WHERE batch_tag IS NOT NULL")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_qr_stock_expires ON qr_stock(expires_at) WHERE expires_at IS NOT NULL AND status = 'AVAILABLE' AND disabled = 0")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_qr_stock_order ON qr_stock(order_id)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_qr_stock_sellable ON qr_stock(product_id, status, disabled, reserve_for_redeem)")
        user_cols = {r[1] for r in cur.execute("PRAGMA table_info(users)").fetchall()}
        if "welcome_followup_sent_at" not in user_cols:
            cur.execute("ALTER TABLE users ADD COLUMN welcome_followup_sent_at INTEGER")
        cur.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_qr_redeem_hash ON qr_stock(redeem_code_hash) "
            "WHERE redeem_code_hash IS NOT NULL"
        )
        # one TxID can only ever be attached to ONE order
        cur.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_orders_submitted_tx ON orders(submitted_tx_id) "
            "WHERE submitted_tx_id IS NOT NULL"
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS redeem_attempts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                ts INTEGER NOT NULL,
                ok INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        cur.execute("CREATE INDEX IF NOT EXISTS idx_redeem_attempts_user ON redeem_attempts(user_id, ts)")
        cur.execute(
            "CREATE TABLE IF NOT EXISTS redeem_locks (user_id INTEGER PRIMARY KEY, until INTEGER NOT NULL)"
        )
        # exact integer units for SUM() in reports (old rows: derive from the stored text amount)
        cur.execute(
            "UPDATE orders SET expected_amount_units = CAST(ROUND(CAST(expected_amount AS REAL) * 10000) AS INTEGER) "
            "WHERE expected_amount_units = 0 AND expected_amount != '0.00' AND expected_amount != '0' "
            "AND payment_method NOT IN ('SELCOM_LIPA', 'DALIPAY', 'REDEEM')"   # TZS orders never add USDT units
        )
        cur.execute("UPDATE orders SET currency = 'USDT' WHERE currency IS NULL")
        cur.execute(
            "CREATE INDEX IF NOT EXISTS idx_orders_awaiting ON orders(status, proof_submitted_at) "
            "WHERE status = 'AWAITING_APPROVAL'"
        )
        cur.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_orders_proof_uid ON orders(proof_unique_id) "
            "WHERE proof_unique_id IS NOT NULL AND status IN ('AWAITING_APPROVAL', 'PAID', 'PAID_NO_STOCK')"
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS stock_waitlist (
                user_id INTEGER NOT NULL,
                product_id INTEGER NOT NULL REFERENCES products(id) ON DELETE CASCADE,
                created_at INTEGER NOT NULL,
                PRIMARY KEY (user_id, product_id)
            )
            """
        )
        cur.execute("CREATE INDEX IF NOT EXISTS idx_waitlist_prod ON stock_waitlist(product_id)")
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS wallet_transactions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES users(user_id),
                amount_units INTEGER NOT NULL,
                tx_type TEXT NOT NULL,
                reference TEXT NOT NULL DEFAULT '',
                created_at INTEGER NOT NULL
            )
            """
        )
        cur.execute("CREATE INDEX IF NOT EXISTS idx_wallet_tx_user ON wallet_transactions(user_id, created_at DESC)")
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS wallet_topups (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                topup_code TEXT NOT NULL UNIQUE,
                user_id INTEGER NOT NULL REFERENCES users(user_id),
                chat_id INTEGER NOT NULL,
                amount_usdt TEXT NOT NULL,
                expected_amount TEXT NOT NULL,
                expected_amount_units INTEGER NOT NULL DEFAULT 0,
                expected_amount_tzs INTEGER,
                payment_method TEXT NOT NULL CHECK(payment_method IN ('BINANCE_PAY', 'BEP20', 'SELCOM_LIPA', 'DALIPAY')),
                status TEXT NOT NULL DEFAULT 'PENDING'
                    CHECK(status IN ('PENDING', 'PAID', 'EXPIRED', 'CANCELLED', 'AWAITING_APPROVAL', 'REJECTED')),
                tx_uid TEXT,
                tx_id TEXT,
                submitted_tx_id TEXT,
                submit_flag TEXT,
                proof_file_id TEXT,
                proof_unique_id TEXT,
                proof_is_doc INTEGER NOT NULL DEFAULT 0,
                proof_submitted_at INTEGER,
                reviewed_by INTEGER,
                reviewed_at INTEGER,
                payment_message_id INTEGER,
                created_at INTEGER NOT NULL,
                expires_at INTEGER NOT NULL,
                paid_at INTEGER
            )
            """
        )
        cur.execute("CREATE INDEX IF NOT EXISTS idx_topups_status ON wallet_topups(status, expires_at)")
        cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_topups_tx_uid ON wallet_topups(tx_uid) WHERE tx_uid IS NOT NULL")
        cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_topups_sub_tx ON wallet_topups(submitted_tx_id) WHERE submitted_tx_id IS NOT NULL")
        cur.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_topups_proof_uid ON wallet_topups(proof_unique_id) "
            "WHERE proof_unique_id IS NOT NULL AND status IN ('AWAITING_APPROVAL', 'PAID')"
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS support_topics (
                user_id INTEGER PRIMARY KEY,
                group_id INTEGER NOT NULL,
                thread_id INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            )
            """
        )
        cur.execute("CREATE INDEX IF NOT EXISTS idx_support_thread ON support_topics(group_id, thread_id)")
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS support_threads (
                user_id INTEGER PRIMARY KEY,
                status TEXT NOT NULL DEFAULT 'OPEN' CHECK(status IN ('OPEN', 'CLOSED')),
                unread_count INTEGER NOT NULL DEFAULT 0,
                last_sender TEXT NOT NULL DEFAULT 'CUSTOMER',
                last_preview TEXT NOT NULL DEFAULT '',
                last_message_at INTEGER NOT NULL,
                created_at INTEGER NOT NULL
            )
            """
        )
        cur.execute("CREATE INDEX IF NOT EXISTS idx_sup_threads_status ON support_threads(status, last_message_at DESC)")
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS support_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                sender TEXT NOT NULL CHECK(sender IN ('CUSTOMER', 'ADMIN')),
                admin_id INTEGER,
                msg_type TEXT NOT NULL DEFAULT 'TEXT',
                text TEXT NOT NULL DEFAULT '',
                file_id TEXT,
                created_at INTEGER NOT NULL
            )
            """
        )
        cur.execute("CREATE INDEX IF NOT EXISTS idx_sup_msg_user ON support_messages(user_id, id DESC)")
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS coupons (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                code TEXT NOT NULL UNIQUE,
                discount_type TEXT NOT NULL CHECK(discount_type IN ('PERCENT', 'FIXED')),
                value TEXT NOT NULL,
                max_uses INTEGER NOT NULL DEFAULT 0,
                used_count INTEGER NOT NULL DEFAULT 0,
                expires_at INTEGER,
                active INTEGER NOT NULL DEFAULT 1,
                created_at INTEGER NOT NULL
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS coupon_redemptions (
                coupon_code TEXT NOT NULL,
                user_id INTEGER NOT NULL,
                order_id INTEGER,
                used_at INTEGER NOT NULL,
                PRIMARY KEY (coupon_code, user_id)
            )
            """
        )
        # Admin-side copies of a payment screenshot: lets every admin's message be closed when one decides.
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS manual_review_msgs (
                order_id INTEGER NOT NULL,
                admin_id INTEGER NOT NULL,
                message_id INTEGER NOT NULL,
                PRIMARY KEY (order_id, admin_id, message_id)
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS audit_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                actor_id INTEGER NOT NULL,
                actor_role TEXT NOT NULL DEFAULT 'OWNER',
                action TEXT NOT NULL,
                target TEXT NOT NULL DEFAULT '',
                details TEXT NOT NULL DEFAULT '',
                created_at INTEGER NOT NULL
            )
            """
        )
        cur.execute("CREATE INDEX IF NOT EXISTS idx_audit_logs_id ON audit_logs(id DESC)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_used_tx_raw ON used_transactions(raw_tx_id)")
        cur.execute(
            "CREATE INDEX IF NOT EXISTS idx_orders_coupon_status ON orders(coupon_code, status) "
            "WHERE coupon_code IS NOT NULL"
        )
        cur.execute(
            "CREATE INDEX IF NOT EXISTS idx_users_referred_by ON users(referred_by) "
            "WHERE referred_by IS NOT NULL"
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS proof_hashes (
                dhash TEXT NOT NULL,
                order_id INTEGER NOT NULL,
                order_code TEXT NOT NULL,
                created_at INTEGER NOT NULL,
                PRIMARY KEY (dhash, order_id)
            )
            """
        )
        cur.execute("CREATE INDEX IF NOT EXISTS idx_proof_hashes_dhash ON proof_hashes(dhash)")
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS unmatched_deposits (
                tx_uid TEXT PRIMARY KEY,
                raw_tx_id TEXT NOT NULL,
                source TEXT NOT NULL,
                amount TEXT NOT NULL,
                sender_info TEXT NOT NULL DEFAULT '',
                tx_ts INTEGER NOT NULL DEFAULT 0,
                first_seen_at INTEGER NOT NULL,
                alerted_at INTEGER
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS xui_trial_claims (
                user_id INTEGER NOT NULL,
                product_id INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL CHECK(status IN ('PENDING', 'CLAIMED')),
                client_email TEXT NOT NULL DEFAULT '',
                client_uuid TEXT NOT NULL DEFAULT '',
                inbound_id INTEGER NOT NULL DEFAULT 0,
                protocol TEXT NOT NULL DEFAULT '',
                gb_limit REAL NOT NULL DEFAULT 0,
                hours_limit INTEGER NOT NULL DEFAULT 0,
                uri TEXT NOT NULL DEFAULT '',
                expiry_ts INTEGER NOT NULL DEFAULT 0,
                claimed_at INTEGER NOT NULL,
                revoked_at INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (user_id, product_id)
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS selcom_sms_receipts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                trans_id TEXT NOT NULL UNIQUE,
                ref_id TEXT NOT NULL DEFAULT '',
                merchant_no TEXT NOT NULL DEFAULT '',
                amount_tzs INTEGER NOT NULL,
                channel TEXT NOT NULL DEFAULT '',
                payer TEXT NOT NULL DEFAULT '',
                raw_text TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'RECEIVED',
                matched_order_id INTEGER,
                matched_topup_id INTEGER,
                received_at INTEGER NOT NULL
            )
            """
        )
        # Performance indexes for hot payment, escrow, lifecycle, and SMS queries
        for _idx_sql in (
            "CREATE INDEX IF NOT EXISTS idx_selcom_rcpt_amt_st ON selcom_sms_receipts(amount_tzs, status, received_at)",
            "CREATE INDEX IF NOT EXISTS idx_selcom_rcpt_st_ts ON selcom_sms_receipts(status, received_at)",
            "CREATE INDEX IF NOT EXISTS idx_orders_user_st_ts ON orders(user_id, status, created_at)",
            "CREATE INDEX IF NOT EXISTS idx_orders_prod_st ON orders(product_id, status)",
            "CREATE INDEX IF NOT EXISTS idx_orders_st_pm_tzs ON orders(status, payment_method, expected_amount_tzs)",
            "CREATE INDEX IF NOT EXISTS idx_orders_escrow ON orders(fulfillment_mode, status, escrow_released, vendor_delivered_at)",
            "CREATE INDEX IF NOT EXISTS idx_orders_st_ref_paid ON orders(status, refunded_at, paid_at)",
            "CREATE INDEX IF NOT EXISTS idx_topups_user_st_ts ON wallet_topups(user_id, status, created_at)",
            "CREATE INDEX IF NOT EXISTS idx_qr_gift_ord ON qr_stock(gift_order_id)",
            "CREATE INDEX IF NOT EXISTS idx_qr_welcome ON qr_stock(welcome_gifted_to)",
        ):
            try:
                cur.execute(_idx_sql)
            except sqlite3.OperationalError:
                pass
        # every unsold eSIM that predates redeem codes gets one now
        for r in cur.execute(
            "SELECT id FROM qr_stock WHERE redeem_code_hash IS NULL AND status = 'AVAILABLE'"
        ).fetchall():
            _display, h, enc = self._new_code_unlocked()
            cur.execute("UPDATE qr_stock SET redeem_code_hash = ?, redeem_code_enc = ? WHERE id = ?", (h, enc, r["id"]))
        self._conn.commit()


    def _upgrade_table_check_for_dalipay(self, table_name: str, old_tail: str, new_tail: str) -> None:
        import re
        """Losslessly add 'DALIPAY' to SQLite CHECK(payment_method ...) keeping every live column and index."""
        row = self._conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?",
            (table_name,),
        ).fetchone()
        ddl = (row["sql"] or "") if row else ""
        if not ddl or "'DALIPAY'" in ddl or old_tail not in ddl:
            return
        new_ddl = re.sub(
            rf'(?i)(CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?)"?{re.escape(table_name)}"?',
            rf"\1{table_name}_dalipay_new",
            ddl,
            count=1,
        ).replace(old_tail, new_tail, 1)
        idx_sqls = [
            r["sql"]
            for r in self._conn.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'index' AND tbl_name = ? AND sql IS NOT NULL",
                (table_name,),
            ).fetchall()
        ]
        logger.info("Upgrading %s table CHECK constraint to allow DALIPAY...", table_name)
        cur = self._conn.cursor()
        self._conn.commit()
        if self.db_path != ":memory:" and os.path.exists(self.db_path):
            try:
                cur.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                shutil.copy2(self.db_path, f"{self.db_path}.premigrate_dalipay.{_utc_now_ts()}")
            except Exception as exc:
                logger.warning("Pre-migration DB copy failed: %s", exc)
        cur.execute("PRAGMA foreign_keys=OFF")
        cur.execute("PRAGMA legacy_alter_table=ON")
        try:
            cur.execute("BEGIN")
            cur.execute(f"DROP TABLE IF EXISTS {table_name}_dalipay_new")
            cur.execute(new_ddl)
            cols = ", ".join(f'"{r["name"]}"' for r in cur.execute(f"PRAGMA table_info({table_name})").fetchall())
            cur.execute(f"INSERT INTO {table_name}_dalipay_new ({cols}) SELECT {cols} FROM {table_name}")
            cur.execute(f"DROP TABLE {table_name}")
            cur.execute(f"ALTER TABLE {table_name}_dalipay_new RENAME TO {table_name}")
            for isql in idx_sqls:
                cur.execute(isql)
            self._conn.commit()
        except Exception:
            self._conn.rollback()
            raise
        finally:
            cur.execute("PRAGMA legacy_alter_table=OFF")
            cur.execute("PRAGMA foreign_keys=ON")

    def _rebuild_orders_if_needed(self) -> None:
        """SQLite cannot alter a CHECK constraint: an old `orders` table (no 'SELCOM_LIPA' /
        'AWAITING_APPROVAL' / 'REJECTED') is rebuilt, copying every existing row and column."""
        row = self._conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'orders'"
        ).fetchone()
        ddl = (row["sql"] or "") if row else ""
        if not row or ("'SELCOM_LIPA'" in ddl and "'AWAITING_APPROVAL'" in ddl and "'REJECTED'" in ddl and "'WALLET'" in ddl):
            return
        logger.info("Upgrading orders table (adding Selcom Lipa / manual approval support)...")
        cur = self._conn.cursor()
        self._conn.commit()
        if self.db_path != ":memory:" and os.path.exists(self.db_path):
            try:
                cur.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                shutil.copy2(self.db_path, f"{self.db_path}.premigrate.{_utc_now_ts()}")
            except Exception as exc:
                logger.warning("Pre-migration DB copy failed: %s", exc)
        cur.execute("PRAGMA foreign_keys=OFF")
        try:
            cur.execute("BEGIN")
            cur.execute("DROP TABLE IF EXISTS orders_new")
            cur.execute(ORDERS_DDL.format(name="orders_new"))
            old_cols = [r["name"] for r in cur.execute("PRAGMA table_info(orders)").fetchall()]
            new_cols = {r["name"] for r in cur.execute("PRAGMA table_info(orders_new)").fetchall()}
            cols = ", ".join(c for c in old_cols if c in new_cols)
            cur.execute(f"INSERT INTO orders_new ({cols}) SELECT {cols} FROM orders")
            cur.execute("DROP TABLE orders")
            cur.execute("ALTER TABLE orders_new RENAME TO orders")
            if "delivered_at" not in old_cols:
                cur.execute(
                    "UPDATE orders SET delivered_at = paid_at WHERE status = 'PAID' AND delivered_at IS NULL"
                )
            self._conn.commit()
        except Exception:
            self._conn.rollback()
            raise
        finally:
            cur.execute("PRAGMA foreign_keys=ON")

    def _seed_default_products(self) -> None:
        cur = self._conn.cursor()
        count = cur.execute("SELECT COUNT(*) FROM products").fetchone()[0]
        if count == 0:
            now = _utc_now_ts()
            for name_en, name_sw, desc_en, desc_sw, price in DEFAULT_PRODUCTS:
                cur.execute(
                    """
                    INSERT INTO products (name_en, name_sw, desc_en, desc_sw, price_usdt, is_active, is_deleted, created_at)
                    VALUES (?, ?, ?, ?, ?, 1, 0, ?)
                    """,
                    (name_en, name_sw, desc_en, desc_sw, _fmt_price(price), now),
                )
            self._conn.commit()
            logger.info("Seeded %d default Global eSIM packages.", len(DEFAULT_PRODUCTS))

    def _exec_db_sync(self, fn: Any, *args: Any, **kwargs: Any) -> Any:
        with self._db_thread_lock:
            t0 = time.monotonic()
            try:
                return fn(*args, **kwargs)
            except Exception:
                try:
                    if self._conn.in_transaction:
                        self._conn.rollback()
                except Exception:
                    pass
                raise
            finally:
                dt = time.monotonic() - t0
                if dt > 1.0:
                    logger.warning("Slow DB call %s took %.2fs", getattr(fn, "__name__", repr(fn)), dt)

    async def _run_db(self, fn: Any, *args: Any, **kwargs: Any) -> Any:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            self._db_executor,
            functools.partial(self._exec_db_sync, fn, *args, **kwargs),
        )

    def close(self) -> None:
        executor = getattr(self, "_db_executor", None)
        if executor is not None:
            executor.shutdown(wait=True)
        with self._db_thread_lock:
            self._conn.close()

    # ---------------------- Users ----------------------

    @offload_db
    def user_exists(self, user_id: int) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM users WHERE user_id = ? LIMIT 1",
            (int(user_id),),
        ).fetchone()
        return row is not None

    @offload_db
    def get_welcome_redeem_summary(self) -> dict[str, Any]:
        now = _utc_now_ts()
        def _get(k: str, d: str) -> str:
            r = self._conn.execute("SELECT value FROM bot_settings WHERE key = ?", (k,)).fetchone()
            return str(r["value"]) if r else d

        enabled = _get("new_user_auto_redeem", "0").strip().lower() in ("1", "true", "on", "yes")
        try:
            product_id = int(_get("new_user_redeem_product_id", "0").strip() or "0")
        except ValueError:
            product_id = 0
        reserved_only = _get("new_user_redeem_reserved_only", "1").strip().lower() in ("1", "true", "on", "yes")
        if product_id <= 0:
            reserved_only = True

        prods = []
        rows = self._conn.execute(
            "SELECT id, name_en, is_active FROM products WHERE is_deleted = 0 ORDER BY id ASC"
        ).fetchall()
        for r in rows:
            pid = int(r["id"])
            res_cnt = int(
                self._conn.execute(
                    """
                    SELECT COUNT(*) FROM qr_stock
                    WHERE product_id = ? AND status = 'AVAILABLE' AND disabled = 0
                      AND reserve_for_redeem = 1 AND redeem_used_at IS NULL
                      AND welcome_gifted_to IS NULL AND gift_order_id IS NULL AND redeem_code_enc IS NOT NULL
                      AND (redeem_expires_at IS NULL OR redeem_expires_at > ?)
                      AND (expires_at IS NULL OR expires_at > ?)
                    """,
                    (pid, now, now),
                ).fetchone()[0]
            )
            all_cnt = int(
                self._conn.execute(
                    """
                    SELECT COUNT(*) FROM qr_stock
                    WHERE product_id = ? AND status = 'AVAILABLE' AND disabled = 0
                      AND redeem_used_at IS NULL AND welcome_gifted_to IS NULL AND gift_order_id IS NULL
                      AND redeem_code_enc IS NOT NULL
                      AND (redeem_expires_at IS NULL OR redeem_expires_at > ?)
                      AND (expires_at IS NULL OR expires_at > ?)
                    """,
                    (pid, now, now),
                ).fetchone()[0]
            )
            prods.append(
                {
                    "id": pid,
                    "name_en": str(r["name_en"]),
                    "is_active": int(r["is_active"]),
                    "reserved_ready": res_cnt,
                    "all_ready": all_cnt,
                }
            )

        clauses = [
            "status = 'AVAILABLE'",
            "disabled = 0",
            "redeem_used_at IS NULL",
            "welcome_gifted_to IS NULL",
            "gift_order_id IS NULL",
            "redeem_code_enc IS NOT NULL",
            "(redeem_expires_at IS NULL OR redeem_expires_at > ?)",
            "(expires_at IS NULL OR expires_at > ?)",
        ]
        params: list[Any] = [now, now]
        if product_id > 0:
            clauses.append("product_id = ?")
            params.append(product_id)
        if reserved_only or product_id <= 0:
            clauses.append("reserve_for_redeem = 1")
        ready_count = int(
            self._conn.execute(
                f"SELECT COUNT(*) FROM qr_stock WHERE {' AND '.join(clauses)}",
                params,
            ).fetchone()[0]
        )
        return {
            "enabled": enabled,
            "product_id": product_id,
            "reserved_only": reserved_only,
            "ready_count": ready_count,
            "products": prods,
        }

    @offload_db
    def count_recent_welcome_gifts(self, window_seconds: int = 3600) -> int:
        cutoff = _utc_now_ts() - max(60, int(window_seconds))
        row = self._conn.execute(
            "SELECT COUNT(*) FROM qr_stock WHERE welcome_gifted_at IS NOT NULL AND welcome_gifted_at >= ?",
            (cutoff,),
        ).fetchone()
        return int(row[0]) if row else 0

    @offload_db
    def claim_new_user_redeem_code(self, user_id: int, hourly_cap: int = 0) -> str | None:
        uid = int(user_id)
        cur = self._conn.cursor()
        try:
            if self._conn.in_transaction:
                self._conn.rollback()
            cur.execute("BEGIN IMMEDIATE")
            now = _utc_now_ts()
            if int(hourly_cap) > 0:
                recent = int(
                    cur.execute(
                        "SELECT COUNT(*) FROM qr_stock WHERE welcome_gifted_at IS NOT NULL AND welcome_gifted_at >= ?",
                        (now - 3600,),
                    ).fetchone()[0]
                )
                if recent >= int(hourly_cap):
                    self._conn.rollback()
                    return None
            already = cur.execute(
                """
                SELECT 1 FROM qr_stock
                WHERE welcome_gifted_to = ?
                   OR (redeemed_by = ? AND redeem_used_at IS NOT NULL)
                LIMIT 1
                """,
                (uid, uid),
            ).fetchone()
            if already:
                self._conn.rollback()
                return None

            def _get(k: str, d: str) -> str:
                r = cur.execute("SELECT value FROM bot_settings WHERE key = ?", (k,)).fetchone()
                return str(r["value"]) if r else d

            try:
                product_id = int(_get("new_user_redeem_product_id", "0").strip() or "0")
            except ValueError:
                product_id = 0
            reserved_only = _get("new_user_redeem_reserved_only", "1").strip().lower() in ("1", "true", "on", "yes")

            clauses = [
                "q.status = 'AVAILABLE'",
                "q.disabled = 0",
                "q.redeem_used_at IS NULL",
                "q.welcome_gifted_to IS NULL",
                "q.gift_order_id IS NULL",
                "q.redeem_code_enc IS NOT NULL",
                "(q.redeem_expires_at IS NULL OR q.redeem_expires_at > ?)",
                "(q.expires_at IS NULL OR q.expires_at > ?)",
                "p.is_deleted = 0",
            ]
            params: list[Any] = [now, now]
            if product_id > 0:
                clauses.append("q.product_id = ?")
                params.append(product_id)
            if reserved_only or product_id <= 0:
                clauses.append("q.reserve_for_redeem = 1")

            row = cur.execute(
                f"""
                SELECT q.id, q.redeem_code_enc
                FROM qr_stock q
                JOIN products p ON p.id = q.product_id
                WHERE {' AND '.join(clauses)}
                ORDER BY q.reserve_for_redeem DESC, q.id ASC
                LIMIT 1
                """,
                params,
            ).fetchone()
            if not row:
                self._conn.rollback()
                return None
            code_str = self.redeem.decrypt(row["redeem_code_enc"])
            if not code_str:
                self._conn.rollback()
                return None
            upd = cur.execute(
                """
                UPDATE qr_stock
                SET welcome_gifted_to = ?, welcome_gifted_at = ?, reserve_for_redeem = 1
                WHERE id = ? AND welcome_gifted_to IS NULL AND redeem_used_at IS NULL
                """,
                (uid, now, int(row["id"])),
            )
            self._conn.commit()
            return code_str if upd.rowcount > 0 else None
        except Exception:
            self._conn.rollback()
            raise

    @offload_db
    def get_user_welcome_gift_code(self, user_id: int) -> str | None:
        uid = int(user_id)
        now = _utc_now_ts()
        row = self._conn.execute(
            """
            SELECT redeem_code_enc
            FROM qr_stock
            WHERE welcome_gifted_to = ?
              AND status = 'AVAILABLE'
              AND disabled = 0
              AND redeem_used_at IS NULL
              AND redeem_code_enc IS NOT NULL
              AND (redeem_expires_at IS NULL OR redeem_expires_at > ?)
              AND (expires_at IS NULL OR expires_at > ?)
            ORDER BY id DESC
            LIMIT 1
            """,
            (uid, now, now),
        ).fetchone()
        if not row:
            return None
        return self.redeem.decrypt(row["redeem_code_enc"])

    @offload_db
    def count_pending_welcome_gifts(self) -> int:
        row = self._conn.execute(
            """
            SELECT COUNT(*) FROM qr_stock
            WHERE welcome_gifted_to IS NOT NULL
              AND status = 'AVAILABLE'
              AND redeem_used_at IS NULL
            """
        ).fetchone()
        return int(row[0])

    @offload_db
    def reclaim_expired_welcome_gifts(self, max_age_seconds: int = 86400) -> int:
        """Return unclaimed welcome gifts older than max_age_seconds back to stock with fresh codes."""
        cutoff = _utc_now_ts() - max(60, int(max_age_seconds))
        def _get(k: str, d: str) -> str:
            r = self._conn.execute("SELECT value FROM bot_settings WHERE key = ?", (k,)).fetchone()
            return str(r["value"]) if r else d

        try:
            pid = int(_get("new_user_redeem_product_id", "0").strip() or "0")
        except ValueError:
            pid = 0
        reserved_only = _get("new_user_redeem_reserved_only", "1").strip().lower() in ("1", "true", "on", "yes")
        keep_reserved = 1 if (reserved_only or pid <= 0) else 0

        cur = self._conn.cursor()
        try:
            if self._conn.in_transaction:
                self._conn.rollback()
            cur.execute("BEGIN IMMEDIATE")
            rows = cur.execute(
                """
                SELECT id FROM qr_stock
                WHERE welcome_gifted_to IS NOT NULL
                  AND welcome_gifted_at IS NOT NULL
                  AND welcome_gifted_at <= ?
                  AND status = 'AVAILABLE'
                  AND redeem_used_at IS NULL
                  AND gift_order_id IS NULL
                """,
                (cutoff,),
            ).fetchall()
            if not rows:
                self._conn.rollback()
                return 0
            reclaimed = 0
            for r in rows:
                _disp, new_h, new_enc = self._new_code_unlocked()
                u_cur = cur.execute(
                    """
                    UPDATE qr_stock
                    SET welcome_gifted_to = NULL,
                        welcome_gifted_at = NULL,
                        reserve_for_redeem = ?,
                        redeem_code_hash = ?,
                        redeem_code_enc = ?
                    WHERE id = ? AND status = 'AVAILABLE' AND redeem_used_at IS NULL AND gift_order_id IS NULL
                    """,
                    (keep_reserved, new_h, new_enc, int(r["id"])),
                )
                if u_cur.rowcount > 0:
                    reclaimed += 1
            self._conn.commit()
            return reclaimed
        except Exception:
            self._conn.rollback()
            raise

    @offload_db
    def get_low_stock_alerts(
        self,
        threshold: int = 5,
        gift_cooldown_s: int = 6 * 3600,
        prod_cooldown_s: int = 12 * 3600,
    ) -> list[dict[str, Any]]:
        """Check welcome gift stock + active paid products; return alerts respecting cooldowns."""
        now = _utc_now_ts()
        thr = max(1, int(threshold))
        alerts: list[dict[str, Any]] = []
        def _get(k: str, d: str = "") -> str:
            r = self._conn.execute("SELECT value FROM bot_settings WHERE key = ?", (k,)).fetchone()
            return str(r["value"]) if r else d

        def _set(k: str, v: str) -> None:
            self._conn.execute(
                "INSERT INTO bot_settings (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (k, v),
            )

        def _del(k: str) -> None:
            self._conn.execute("DELETE FROM bot_settings WHERE key = ?", (k,))

        # 1) Welcome Gift Stock check (only if enabled)
        gift_on = _get("new_user_auto_redeem", "0").strip().lower() in ("1", "true", "on", "yes")
        if gift_on:
            try:
                g_pid = int(_get("new_user_redeem_product_id", "0").strip() or "0")
            except ValueError:
                g_pid = 0
            g_res = _get("new_user_redeem_reserved_only", "1").strip().lower() in ("1", "true", "on", "yes")
            clauses = [
                "status = 'AVAILABLE'",
                "disabled = 0",
                "redeem_used_at IS NULL",
                "welcome_gifted_to IS NULL",
                "gift_order_id IS NULL",
                "redeem_code_enc IS NOT NULL",
                "(redeem_expires_at IS NULL OR redeem_expires_at > ?)",
                "(expires_at IS NULL OR expires_at > ?)",
            ]
            params: list[Any] = [now, now]
            if g_pid > 0:
                clauses.append("product_id = ?")
                params.append(g_pid)
            if g_res or g_pid <= 0:
                clauses.append("reserve_for_redeem = 1")
            g_ready = int(
                self._conn.execute(
                    f"SELECT COUNT(*) FROM qr_stock WHERE {' AND '.join(clauses)}",
                    params,
                ).fetchone()[0]
            )
            g_key = "low_stock_alert_ts:welcome_gift"
            if g_ready > thr:
                _del(g_key)
            else:
                last_ts = int(_get(g_key, "0") or "0")
                if now - last_ts >= gift_cooldown_s:
                    _set(g_key, str(now))
                    pname = "Reserved Gift Pool"
                    if g_pid > 0:
                        pr = self._conn.execute("SELECT name_en FROM products WHERE id = ?", (g_pid,)).fetchone()
                        if pr:
                            pname = str(pr["name_en"])
                    alerts.append({"kind": "gift", "name": pname, "count": g_ready, "threshold": thr})

        # 2) Active Paid Products (only products that have ever had stock)
        prods = self._conn.execute(
            """
            SELECT p.id, p.name_en,
                   COUNT(q.id) AS total_ever,
                   SUM(CASE WHEN q.status = 'AVAILABLE' AND q.disabled = 0 AND q.reserve_for_redeem = 0 AND (q.expires_at IS NULL OR q.expires_at > CAST(strftime('%s','now') AS INTEGER)) THEN 1 ELSE 0 END) AS sellable
            FROM products p
            LEFT JOIN qr_stock q ON q.product_id = p.id
            WHERE p.is_deleted = 0 AND p.is_active = 1
              AND p.vendor_id IS NULL
              AND COALESCE(p.product_type, 'ESIM') NOT IN ('MANUAL', 'XUI')
            GROUP BY p.id
            """
        ).fetchall()
        for r in prods:
            pid = int(r["id"])
            total_ever = int(r["total_ever"] or 0)
            sellable = int(r["sellable"] or 0)
            if total_ever <= 0:
                continue
            p_key = f"low_stock_alert_ts:prod:{pid}"
            if sellable > thr:
                _del(p_key)
            else:
                last_ts = int(_get(p_key, "0") or "0")
                if now - last_ts >= prod_cooldown_s:
                    _set(p_key, str(now))
                    alerts.append({"kind": "product", "name": str(r["name_en"]), "count": sellable, "threshold": thr})

        self._conn.commit()
        return alerts

    @offload_db
    def get_welcome_followup_candidates(
        self,
        min_age_seconds: int = 12 * 3600,
        max_age_seconds: int = 72 * 3600,
        limit: int = 25,
    ) -> list[dict[str, Any]]:
        """Users who redeemed a welcome gift 12-72h ago, have no paid order, and haven't been followed up."""
        now = _utc_now_ts()
        lo = now - int(max_age_seconds)
        hi = now - int(min_age_seconds)
        rows = self._conn.execute(
            """
            SELECT DISTINCT u.user_id, u.lang, u.full_name, p.name_en AS gift_product
            FROM users u
            JOIN qr_stock q ON q.welcome_gifted_to = u.user_id
            LEFT JOIN products p ON p.id = q.product_id
            WHERE COALESCE(u.is_banned, 0) = 0
              AND u.welcome_followup_sent_at IS NULL
              AND q.redeemed_by = u.user_id
              AND q.redeem_used_at IS NOT NULL
              AND q.redeem_used_at BETWEEN ? AND ?
              AND NOT EXISTS (
                  SELECT 1 FROM orders o
                  WHERE o.user_id = u.user_id
                    AND o.payment_method != 'REDEEM'
                    AND o.status IN ('PAID', 'PAID_NO_STOCK', 'AWAITING_APPROVAL')
              )
            ORDER BY q.redeem_used_at ASC
            LIMIT ?
            """,
            (lo, hi, int(limit)),
        ).fetchall()
        return [dict(r) for r in rows]

    @offload_db
    def mark_welcome_followup_sent(self, user_id: int) -> bool:
        now = _utc_now_ts()
        cur = self._conn.execute(
            "UPDATE users SET welcome_followup_sent_at = ? WHERE user_id = ? AND welcome_followup_sent_at IS NULL",
            (now, int(user_id)),
        )
        self._conn.commit()
        return cur.rowcount > 0

    @offload_db
    def upsert_user(self, user_id: int, username: str | None, full_name: str) -> dict[str, Any]:
        now = _utc_now_ts()
        cur = self._conn.cursor()
        row = cur.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
        if row is None:
            cur.execute(
                """
                INSERT INTO users (user_id, username, full_name, lang, created_at, updated_at)
                VALUES (?, ?, ?, 'en', ?, ?)
                """,
                (user_id, username or "", full_name or "", now, now),
            )
        else:
            cur.execute(
                """
                UPDATE users SET username = ?, full_name = ?, updated_at = ?, is_blocked = 0
                WHERE user_id = ?
                """,
                (username or "", full_name or "", now, user_id),
            )
        self._conn.commit()
        row = cur.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
        return dict(row)

    @offload_db
    def get_user_lang(self, user_id: int) -> str:
        row = self._conn.execute("SELECT lang FROM users WHERE user_id = ?", (user_id,)).fetchone()
        return row["lang"] if row else "en"

    @offload_db
    def set_user_lang(self, user_id: int, lang: str) -> str:
        lang = "sw" if lang == "sw" else "en"
        now = _utc_now_ts()
        self._conn.execute(
            """
            INSERT INTO users (user_id, username, full_name, lang, created_at, updated_at)
            VALUES (?, '', '', ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET lang = excluded.lang, updated_at = excluded.updated_at
            """,
            (user_id, lang, now, now),
        )
        self._conn.commit()
        return lang

    @offload_db
    def get_user(self, user_id: int) -> dict[str, Any] | None:
        row = self._conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
        return dict(row) if row else None

    @offload_db
    def mark_user_blocked(self, user_id: int, blocked: bool = True) -> None:
        self._conn.execute(
            "UPDATE users SET is_blocked = ? WHERE user_id = ?",
            (1 if blocked else 0, int(user_id)),
        )
        self._conn.commit()

    # ---------------------- Products ----------------------

    @offload_db
    def list_products(
        self, include_inactive: bool = False, category: str | None = None
    ) -> list[dict[str, Any]]:
        now = _utc_now_ts()
        where = "p.is_deleted = 0"
        params: list[Any] = [now]
        if not include_inactive:
            where += (
                " AND p.is_active = 1"
                " AND COALESCE(p.approval_status, 'APPROVED') = 'APPROVED'"
                " AND (p.vendor_id IS NULL OR EXISTS (SELECT 1 FROM vendors v WHERE v.id = p.vendor_id AND v.status = 'ACTIVE'))"
            )
        if category:
            where += " AND LOWER(COALESCE(p.category, 'Global')) = LOWER(?)"
            params.append(category.strip())
        rows = self._conn.execute(
            f"""
            SELECT p.*,
                   CASE WHEN COALESCE(p.product_type, 'ESIM') IN ('MANUAL', 'XUI') THEN 999
                        ELSE (SELECT COUNT(*) FROM qr_stock q
                              WHERE q.product_id = p.id AND q.status = 'AVAILABLE' AND q.disabled = 0 AND q.reserve_for_redeem = 0 AND (q.expires_at IS NULL OR q.expires_at > ?))
                   END AS stock_count
            FROM products p
            WHERE {where}
            ORDER BY CAST(p.price_usdt AS REAL) ASC, p.id ASC
            """,
            params,
        ).fetchall()
        return [self._attach_local_tzs(dict(r)) for r in rows]

    @offload_db
    def list_categories(self, include_inactive: bool = False) -> list[tuple[str, int]]:
        where = "is_deleted = 0"
        if not include_inactive:
            where += (
                " AND is_active = 1"
                " AND COALESCE(approval_status, 'APPROVED') = 'APPROVED'"
                " AND (vendor_id IS NULL OR EXISTS (SELECT 1 FROM vendors v WHERE v.id = products.vendor_id AND v.status = 'ACTIVE'))"
            )
        rows = self._conn.execute(
            f"""
            SELECT COALESCE(NULLIF(TRIM(category), ''), 'Global') AS cat, COUNT(*) AS cnt
            FROM products
            WHERE {where}
            GROUP BY LOWER(COALESCE(NULLIF(TRIM(category), ''), 'Global'))
            ORDER BY CASE WHEN LOWER(cat) = 'global' THEN 0 ELSE 1 END, cat ASC
            """
        ).fetchall()
        return [(str(r["cat"]), int(r["cnt"])) for r in rows]


    @offload_db
    def set_product_country_lock(self, product_id: int, prefixes: str) -> None:
        self._conn.execute(
            "UPDATE products SET allowed_country_prefixes = ? WHERE id = ?",
            ((prefixes or "").strip(), int(product_id)),
        )
        self._conn.commit()


    @offload_db
    def set_all_products_country_lock(self, prefixes: str) -> int:
        cur = self._conn.execute(
            "UPDATE products SET allowed_country_prefixes = ? WHERE is_deleted = 0 AND vendor_id IS NULL",
            ((prefixes or "").strip(),),
        )
        self._conn.commit()
        return int(cur.rowcount or 0)

    @offload_db
    def get_coupon_by_id(self, coupon_id: int) -> dict[str, Any] | None:
        row = self._conn.execute("SELECT * FROM coupons WHERE id = ?", (int(coupon_id),)).fetchone()
        return dict(row) if row else None

    @offload_db
    def get_coupon_by_code(self, code: str) -> dict[str, Any] | None:
        clean = (code or "").strip().upper()
        if not clean:
            return None
        row = self._conn.execute("SELECT * FROM coupons WHERE code = ?", (clean,)).fetchone()
        return dict(row) if row else None

    @offload_db
    def set_coupon_country_lock(self, coupon_id: int, prefixes: str) -> None:
        self._conn.execute(
            "UPDATE coupons SET allowed_country_prefixes = ? WHERE id = ?",
            ((prefixes or "").strip(), int(coupon_id)),
        )
        self._conn.commit()

    @offload_db
    def set_user_verified_phone(self, user_id: int, phone: str) -> None:
        now = _utc_now_ts()
        self._conn.execute(
            """
            UPDATE users
            SET verified_phone = ?, verified_phone_at = ?, updated_at = ?
            WHERE user_id = ?
            """,
            ((phone or "").strip(), now, now, int(user_id)),
        )
        self._conn.commit()

    @offload_db
    def get_user_verified_phone(self, user_id: int) -> str:
        row = self._conn.execute(
            "SELECT verified_phone FROM users WHERE user_id = ?",
            (int(user_id),),
        ).fetchone()
        return str((row["verified_phone"] if row else "") or "").strip()

    @offload_db
    def update_product_category(self, product_id: int, category: str) -> bool:
        cat = (category or "").strip()[:40] or "Global"
        cur = self._conn.execute(
            "UPDATE products SET category = ? WHERE id = ? AND is_deleted = 0",
            (cat, int(product_id)),
        )
        self._conn.commit()
        return cur.rowcount > 0

    @offload_db
    def get_user_reseller_discount(self, user_id: int) -> int:
        row = self._conn.execute(
            "SELECT reseller_discount_pct FROM users WHERE user_id = ?",
            (int(user_id),),
        ).fetchone()
        pct = int(row["reseller_discount_pct"]) if row else 0
        return max(0, min(80, pct))

    @offload_db
    def set_user_reseller_discount(self, user_id: int, pct: int) -> None:
        val = max(0, min(80, int(pct)))
        now = _utc_now_ts()
        self._conn.execute(
            """
            INSERT INTO users (user_id, username, full_name, lang, created_at, updated_at, reseller_discount_pct)
            VALUES (?, '', '', 'en', ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET reseller_discount_pct = excluded.reseller_discount_pct,
                                               updated_at = excluded.updated_at
            """,
            (int(user_id), now, now, val),
        )
        self._conn.commit()

    @offload_db
    def list_resellers(self) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            """
            SELECT user_id, username, full_name, reseller_discount_pct
            FROM users
            WHERE reseller_discount_pct > 0
            ORDER BY reseller_discount_pct DESC, user_id ASC
            LIMIT 50
            """
        ).fetchall()
        return [dict(r) for r in rows]

    @offload_db
    def get_order_qr_items(self, order_id: int) -> list[dict[str, Any]]:
        """Return all sold QR items assigned to an order (supports bulk quantity >= 1)."""
        rows = self._conn.execute(
            "SELECT * FROM qr_stock WHERE order_id = ? AND status = 'SOLD' AND disabled = 0 ORDER BY id ASC",
            (int(order_id),),
        ).fetchall()
        if rows:
            return [dict(r) for r in rows]
        ord_row = self._conn.execute("SELECT qr_stock_id FROM orders WHERE id = ?", (int(order_id),)).fetchone()
        if ord_row and ord_row["qr_stock_id"]:
            one = self._conn.execute(
                "SELECT * FROM qr_stock WHERE id = ? AND disabled = 0", (ord_row["qr_stock_id"],)
            ).fetchone()
            return [dict(one)] if one else []
        return []

    @offload_db
    def get_product(self, product_id: int) -> dict[str, Any] | None:
        now = _utc_now_ts()
        row = self._conn.execute(
            """
            SELECT p.*,
                   CASE WHEN COALESCE(p.product_type, 'ESIM') IN ('MANUAL', 'XUI') THEN 999
                        ELSE (SELECT COUNT(*) FROM qr_stock q
                              WHERE q.product_id = p.id AND q.status = 'AVAILABLE' AND q.disabled = 0 AND q.reserve_for_redeem = 0 AND (q.expires_at IS NULL OR q.expires_at > ?))
                   END AS stock_count
            FROM products p
            WHERE p.id = ? AND p.is_deleted = 0
            """,
            (now, product_id),
        ).fetchone()
        return self._attach_local_tzs(dict(row)) if row else None

    @offload_db
    def add_product(
        self,
        name_en: str,
        name_sw: str,
        desc_en: str,
        desc_sw: str,
        price_usdt: str | Decimal,
        category: str = "Global",
        product_type: str = "ESIM",
    ) -> int:
        cat = (category or "").strip()[:40] or "Global"
        ptype = normalize_type(product_type)
        now = _utc_now_ts()
        cur = self._conn.execute(
            """
            INSERT INTO products (name_en, name_sw, desc_en, desc_sw, price_usdt, category, product_type, is_active, is_deleted, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, 1, 0, ?)
            """,
            (name_en.strip(), name_sw.strip(), desc_en.strip(), desc_sw.strip(), _fmt_price(price_usdt), cat, ptype, now),
        )
        self._conn.commit()
        return int(cur.lastrowid)

    @offload_db
    def get_product_type(self, product_id: int) -> str:
        row = self._conn.execute("SELECT product_type FROM products WHERE id = ?", (int(product_id),)).fetchone()
        return str(row["product_type"]) if row and row["product_type"] else "ESIM"

    @offload_db
    def get_product_delivery_info(self, product_id: int) -> tuple[str, str]:
        row = self._conn.execute(
            "SELECT product_type, delivery_note FROM products WHERE id = ?",
            (int(product_id),),
        ).fetchone()
        if not row:
            return ("ESIM", "")
        return (str(row["product_type"] or "ESIM"), str(row["delivery_note"] or ""))

    @offload_db
    def update_product_type(self, product_id: int, product_type: str) -> bool:
        ptype = normalize_type(product_type)
        cur = self._conn.execute(
            "UPDATE products SET product_type = ? WHERE id = ?",
            (ptype, int(product_id)),
        )
        self._conn.commit()
        return cur.rowcount > 0

    @offload_db
    def update_product_delivery_note(self, product_id: int, note: str) -> bool:
        clean = (note or "").strip()[:500]
        cur = self._conn.execute(
            "UPDATE products SET delivery_note = ? WHERE id = ?",
            (clean, int(product_id)),
        )
        self._conn.commit()
        return cur.rowcount > 0

    @offload_db
    def update_product_price(self, product_id: int, price_usdt: str | Decimal) -> bool:
        cur = self._conn.execute(
            "UPDATE products SET price_usdt = ? WHERE id = ? AND is_deleted = 0",
            (_fmt_price(price_usdt), product_id),
        )
        self._conn.commit()
        return cur.rowcount > 0

    @offload_db
    def update_product_names(self, product_id: int, name_en: str, name_sw: str) -> bool:
        cur = self._conn.execute(
            "UPDATE products SET name_en = ?, name_sw = ? WHERE id = ? AND is_deleted = 0",
            (name_en.strip(), name_sw.strip(), product_id),
        )
        self._conn.commit()
        return cur.rowcount > 0

    @offload_db
    def update_product_descriptions(self, product_id: int, desc_en: str, desc_sw: str) -> bool:
        cur = self._conn.execute(
            "UPDATE products SET desc_en = ?, desc_sw = ? WHERE id = ? AND is_deleted = 0",
            (desc_en.strip(), desc_sw.strip(), product_id),
        )
        self._conn.commit()
        return cur.rowcount > 0

    def _attach_local_tzs(self, prod: dict[str, Any]) -> dict[str, Any]:
        """Attach effective_tzs integer for products marked local_price_only."""
        if not prod or not prod.get("local_price_only"):
            return prod
        try:
            from app.selcom import compute_tzs_amount
            pid_i = int(prod["id"])
            fixed = None
            row_p = self._conn.execute(
                "SELECT value FROM bot_settings WHERE key = ?",
                (f"tzs_price:{pid_i}",),
            ).fetchone()
            if row_p and row_p["value"] is not None:
                try:
                    fv = int(float(str(row_p["value"]).strip()))
                    if fv > 0:
                        fixed = fv
                except (TypeError, ValueError):
                    pass

            try:
                rate = max(1, int(os.getenv("USDT_TO_TZS_RATE", "2700").strip() or "2700"))
            except ValueError:
                rate = 2700
            row_r = self._conn.execute(
                "SELECT value FROM bot_settings WHERE key IN ('usdt_tzs_rate', 'tzs_rate', 'usdt_to_tzs_rate') "
                "ORDER BY CASE key WHEN 'usdt_tzs_rate' THEN 0 ELSE 1 END LIMIT 1"
            ).fetchone()
            if row_r and row_r["value"]:
                try:
                    rv = int(float(str(row_r["value"]).strip()))
                    if rv > 0:
                        rate = rv
                except (TypeError, ValueError):
                    pass

            prod["effective_tzs"] = int(compute_tzs_amount(prod["price_usdt"], rate, fixed))
        except Exception:  # noqa: BLE001
            pass
        return prod
    @offload_db
    def toggle_product_local_price_only(self, product_id: int) -> bool | None:
        row = self._conn.execute(
            "SELECT local_price_only FROM products WHERE id = ? AND is_deleted = 0",
            (int(product_id),),
        ).fetchone()
        if not row:
            return None
        new_val = 0 if int(row["local_price_only"] or 0) else 1
        self._conn.execute(
            "UPDATE products SET local_price_only = ? WHERE id = ?",
            (new_val, int(product_id)),
        )
        self._conn.commit()
        return bool(new_val)

    @offload_db
    def toggle_product_active(self, product_id: int) -> bool | None:
        row = self._conn.execute(
            "SELECT is_active FROM products WHERE id = ? AND is_deleted = 0",
            (product_id,),
        ).fetchone()
        if not row:
            return None
        new_state = 0 if row["is_active"] else 1
        self._conn.execute("UPDATE products SET is_active = ? WHERE id = ?", (new_state, product_id))
        self._conn.commit()
        return bool(new_state)

    @offload_db
    def delete_product(self, product_id: int) -> bool:
        """Soft-delete product so existing order history stays intact."""
        cur = self._conn.execute(
            "UPDATE products SET is_deleted = 1, is_active = 0 WHERE id = ? AND is_deleted = 0",
            (product_id,),
        )
        self._conn.commit()
        return cur.rowcount > 0

    # ---------------------- Referrals, Wallet Ledger & Coupons (2.4 & 2.5) ----------------------

    @offload_db
    def set_referrer_if_new(self, user_id: int, referrer_id: int) -> bool:
        """Bind referred_by once for a new user (no self-referral, referrer must exist, no prior paid orders)."""
        uid, rid = int(user_id), int(referrer_id)
        if uid <= 0 or rid <= 0 or uid == rid:
            return False
        cur = self._conn.cursor()
        me = cur.execute("SELECT referred_by FROM users WHERE user_id = ?", (uid,)).fetchone()
        if not me or me["referred_by"] is not None:
            return False
        ref = cur.execute("SELECT referred_by FROM users WHERE user_id = ?", (rid,)).fetchone()
        if not ref or (ref["referred_by"] is not None and int(ref["referred_by"]) == uid):
            return False
        paid = cur.execute(
            "SELECT 1 FROM orders WHERE user_id = ? AND status IN ('PAID', 'PAID_NO_STOCK') LIMIT 1",
            (uid,),
        ).fetchone()
        if paid:
            return False
        cur.execute("UPDATE users SET referred_by = ? WHERE user_id = ? AND referred_by IS NULL", (rid, uid))
        self._conn.commit()
        return cur.rowcount > 0

    def _get_referral_pct_sync(self) -> int:
        row = self._conn.execute("SELECT value FROM bot_settings WHERE key = 'referral_pct'").fetchone()
        raw = str(row["value"]) if row else "5"
        try:
            v = int(raw)
        except (TypeError, ValueError):
            return 5
        return max(0, min(50, v))

    async def get_referral_pct(self) -> int:
        raw = await self.get_setting("referral_pct", "5")
        try:
            v = int(raw)
        except (TypeError, ValueError):
            return 5
        return max(0, min(50, v))

    @offload_db
    def get_referral_stats(self, user_id: int) -> dict[str, Any]:
        pct = self._get_referral_pct_sync()
        cur = self._conn.cursor()
        u = cur.execute(
            "SELECT wallet_units, referral_earned_units FROM users WHERE user_id = ?",
            (int(user_id),),
        ).fetchone()
        cnt = cur.execute(
            "SELECT COUNT(*) FROM users WHERE referred_by = ?",
            (int(user_id),),
        ).fetchone()[0]
        wallet = Decimal(int(u["wallet_units"] if u else 0)) / Decimal(10000)
        earned = Decimal(int(u["referral_earned_units"] if u else 0)) / Decimal(10000)
        return {
            "invited_count": int(cnt),
            "wallet_usdt": wallet,
            "earned_usdt": earned,
            "commission_pct": pct,
        }


    @offload_db
    def add_support_message(
        self,
        user_id: int,
        sender: str,
        text: str = "",
        msg_type: str = "TEXT",
        file_id: str | None = None,
        admin_id: int | None = None,
    ) -> dict[str, Any]:
        now = _utc_now_ts()
        snd = "ADMIN" if sender.upper() == "ADMIN" else "CUSTOMER"
        mt = (msg_type or "TEXT").upper()[:16]
        clean_txt = (text or "")[:2000]
        preview = (clean_txt or f"[{mt}]").replace("\n", " ")[:120]
        cur = self._conn.cursor()
        cur.execute(
            """
            INSERT INTO support_messages (user_id, sender, admin_id, msg_type, text, file_id, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (int(user_id), snd, int(admin_id) if admin_id else None, mt, clean_txt, file_id, now),
        )
        msg_row_id = int(cur.lastrowid or 0)
        if snd == "CUSTOMER":
            cur.execute(
                """
                INSERT INTO support_threads (user_id, status, unread_count, last_sender, last_preview, last_message_at, created_at)
                VALUES (?, 'OPEN', 1, 'CUSTOMER', ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    status = 'OPEN',
                    unread_count = support_threads.unread_count + 1,
                    last_sender = 'CUSTOMER',
                    last_preview = excluded.last_preview,
                    last_message_at = excluded.last_message_at
                """,
                (int(user_id), preview, now, now),
            )
        else:
            cur.execute(
                """
                INSERT INTO support_threads (user_id, status, unread_count, last_sender, last_preview, last_message_at, created_at)
                VALUES (?, 'OPEN', 0, 'ADMIN', ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    status = 'OPEN',
                    unread_count = 0,
                    last_sender = 'ADMIN',
                    last_preview = excluded.last_preview,
                    last_message_at = excluded.last_message_at
                """,
                (int(user_id), preview, now, now),
            )
        row = cur.execute("SELECT * FROM support_threads WHERE user_id = ?", (int(user_id),)).fetchone()
        self._conn.commit()
        out_t = dict(row)
        out_t["msg_id"] = msg_row_id
        out_t["id"] = msg_row_id
        return out_t

    @offload_db
    def list_support_threads(
        self, status_filter: str = "OPEN", limit: int = 8, offset: int = 0
    ) -> list[dict[str, Any]]:
        st = "CLOSED" if status_filter == "CLOSED" else "OPEN"
        rows = self._conn.execute(
            """
            SELECT t.*, u.full_name, u.username
            FROM support_threads t
            LEFT JOIN users u ON u.user_id = t.user_id
            WHERE t.status = ?
            ORDER BY CASE WHEN t.unread_count > 0 THEN 0 ELSE 1 END, t.last_message_at DESC
            LIMIT ? OFFSET ?
            """,
            (st, int(limit), int(offset)),
        ).fetchall()
        return [dict(r) for r in rows]

    @offload_db
    def count_support_threads(self, status_filter: str = "OPEN") -> int:
        st = "CLOSED" if status_filter == "CLOSED" else "OPEN"
        row = self._conn.execute(
            "SELECT COUNT(*) FROM support_threads WHERE status = ?", (st,)
        ).fetchone()
        return int(row[0]) if row else 0

    @offload_db
    def count_unread_support_threads(self) -> int:
        row = self._conn.execute(
            "SELECT COUNT(*) FROM support_threads WHERE status = 'OPEN' AND unread_count > 0"
        ).fetchone()
        return int(row[0]) if row else 0

    @offload_db
    def get_support_thread(self, user_id: int) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT * FROM support_threads WHERE user_id = ?", (int(user_id),)
        ).fetchone()
        return dict(row) if row else None

    @offload_db
    def get_support_messages(self, user_id: int, limit: int = 14) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            """
            SELECT * FROM support_messages
            WHERE user_id = ?
            ORDER BY id DESC
            LIMIT ?
            """,
            (int(user_id), int(limit)),
        ).fetchall()
        return [dict(r) for r in reversed(rows)]

    @offload_db
    def mark_support_thread_read(self, user_id: int) -> None:
        self._conn.execute(
            "UPDATE support_threads SET unread_count = 0 WHERE user_id = ?", (int(user_id),)
        )
        self._conn.commit()

    @offload_db
    def set_support_thread_status(self, user_id: int, status: str) -> None:
        st = "CLOSED" if status.upper() == "CLOSED" else "OPEN"
        if st == "CLOSED":
            self._conn.execute(
                "UPDATE support_threads SET status = 'CLOSED', unread_count = 0 WHERE user_id = ?",
                (int(user_id),),
            )
        else:
            self._conn.execute(
                "UPDATE support_threads SET status = 'OPEN' WHERE user_id = ?",
                (int(user_id),),
            )
        self._conn.commit()

    @offload_db
    def delete_support_thread(self, user_id: int) -> bool:
        """Permanently delete a customer's support thread, messages, and forum topic mapping."""
        uid = int(user_id)
        cur = self._conn.cursor()
        c1 = cur.execute("DELETE FROM support_messages WHERE user_id = ?", (uid,)).rowcount
        c2 = cur.execute("DELETE FROM support_threads WHERE user_id = ?", (uid,)).rowcount
        c3 = cur.execute("DELETE FROM support_topics WHERE user_id = ?", (uid,)).rowcount
        self._conn.commit()
        return (c1 + c2 + c3) > 0

    @offload_db
    def get_support_topic(self, user_id: int, group_id: int) -> int | None:
        row = self._conn.execute(
            "SELECT thread_id FROM support_topics WHERE user_id = ? AND group_id = ?",
            (int(user_id), int(group_id)),
        ).fetchone()
        return int(row["thread_id"]) if row else None

    @offload_db
    def get_user_by_support_thread(self, group_id: int, thread_id: int) -> int | None:
        row = self._conn.execute(
            "SELECT user_id FROM support_topics WHERE group_id = ? AND thread_id = ?",
            (int(group_id), int(thread_id)),
        ).fetchone()
        return int(row["user_id"]) if row else None

    @offload_db
    def upsert_support_topic(self, user_id: int, group_id: int, thread_id: int) -> None:
        self._conn.execute(
            """
            INSERT INTO support_topics (user_id, group_id, thread_id, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                group_id = excluded.group_id,
                thread_id = excluded.thread_id,
                updated_at = excluded.updated_at
            """,
            (int(user_id), int(group_id), int(thread_id), _utc_now_ts()),
        )
        self._conn.commit()

    @offload_db
    def delete_support_topic(self, user_id: int) -> None:
        self._conn.execute("DELETE FROM support_topics WHERE user_id = ?", (int(user_id),))
        self._conn.commit()

    def _load_staff_cache(self) -> None:
        from app.config import set_runtime_staff_ids
        row = self._conn.execute("SELECT value FROM bot_settings WHERE key = 'dynamic_staff_ids'").fetchone()
        raw = str(row["value"]) if row else ""
        ids: list[int] = []
        for part in raw.split(","):
            part = part.strip()
            if part.isdigit() and int(part) > 0 and int(part) not in ids:
                ids.append(int(part))
        self._dynamic_staff_ids: list[int] = ids
        set_runtime_staff_ids(ids)

    @offload_db
    def list_dynamic_staff_ids(self) -> list[int]:
        return list(getattr(self, "_dynamic_staff_ids", []))

    @offload_db
    def add_staff_id(self, user_id: int) -> bool:
        from app.config import set_runtime_staff_ids
        uid = int(user_id)
        if uid <= 0:
            return False
        cur_ids = list(getattr(self, "_dynamic_staff_ids", []))
        if uid not in cur_ids:
            cur_ids.append(uid)
        self._dynamic_staff_ids = cur_ids
        self._conn.execute(
            "INSERT INTO bot_settings (key, value) VALUES ('dynamic_staff_ids', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (",".join(str(x) for x in cur_ids),),
        )
        self._conn.commit()
        set_runtime_staff_ids(cur_ids)
        return True

    @offload_db
    def remove_staff_id(self, user_id: int) -> bool:
        from app.config import set_runtime_staff_ids
        uid = int(user_id)
        cur_ids = [x for x in getattr(self, "_dynamic_staff_ids", []) if x != uid]
        self._dynamic_staff_ids = cur_ids
        self._conn.execute(
            "INSERT INTO bot_settings (key, value) VALUES ('dynamic_staff_ids', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (",".join(str(x) for x in cur_ids),),
        )
        self._conn.commit()
        set_runtime_staff_ids(cur_ids)
        return True

    @offload_db
    def get_users_brief(self, user_ids: list[int]) -> dict[int, dict[str, Any]]:
        clean = list(dict.fromkeys(int(x) for x in user_ids if int(x) > 0))
        if not clean:
            return {}
        out: dict[int, dict[str, Any]] = {}
        for i in range(0, len(clean), 400):
            chunk = clean[i : i + 400]
            placeholders = ",".join("?" for _ in chunk)
            rows = self._conn.execute(
                f"SELECT user_id, username, full_name FROM users WHERE user_id IN ({placeholders})",
                chunk,
            ).fetchall()
            for r in rows:
                out[int(r["user_id"])] = dict(r)
        return out

    def _load_banned_cache(self) -> None:
        rows = self._conn.execute("SELECT user_id FROM users WHERE is_banned = 1").fetchall()
        self._banned_ids: set[int] = {int(r["user_id"]) for r in rows}

    def is_user_banned_fast(self, user_id: int) -> bool:
        return int(user_id) in getattr(self, "_banned_ids", ())

    @offload_db
    def get_ban_info(self, user_id: int) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT user_id, username, full_name, lang, is_banned, ban_reason, banned_at FROM users WHERE user_id = ?",
            (int(user_id),),
        ).fetchone()
        return dict(row) if row else None

    @offload_db
    def ban_user(self, user_id: int, reason: str = "") -> None:
        uid = int(user_id)
        now = _utc_now_ts()
        clean_reason = (reason or "").strip()[:200]
        cur = self._conn.cursor()
        exists = cur.execute("SELECT 1 FROM users WHERE user_id = ?", (uid,)).fetchone()
        if exists:
            cur.execute(
                "UPDATE users SET is_banned = 1, ban_reason = ?, banned_at = ?, updated_at = ? WHERE user_id = ?",
                (clean_reason, now, now, uid),
            )
        else:
            cur.execute(
                "INSERT INTO users (user_id, username, full_name, lang, created_at, updated_at, is_banned, ban_reason, banned_at) "
                "VALUES (?, '', '', 'sw', ?, ?, 1, ?, ?)",
                (uid, now, now, clean_reason, now),
            )
        # Clean up open unpaid orders (without attached TxID) and close any open support ticket
        cur.execute(
            "UPDATE orders SET status = 'CANCELLED' WHERE user_id = ? AND status = 'PENDING' AND submitted_tx_id IS NULL",
            (uid,),
        )
        cur.execute(
            "UPDATE wallet_topups SET status = 'CANCELLED' WHERE user_id = ? AND status = 'PENDING' AND submitted_tx_id IS NULL",
            (uid,),
        )
        cur.execute(
            "UPDATE support_threads SET status = 'CLOSED', unread_count = 0 WHERE user_id = ?",
            (uid,),
        )
        cur.execute(
            "UPDATE vendors SET status = 'SUSPENDED' WHERE user_id = ? AND status IN ('ACTIVE', 'PENDING')",
            (uid,),
        )
        cur.execute(
            "UPDATE products SET is_active = 0 WHERE vendor_id IN (SELECT id FROM vendors WHERE user_id = ?)",
            (uid,),
        )
        self._conn.commit()
        if not hasattr(self, "_banned_ids"):
            self._banned_ids = set()
        self._banned_ids.add(uid)

    @offload_db
    def unban_user(self, user_id: int) -> None:
        uid = int(user_id)
        self._conn.execute(
            "UPDATE users SET is_banned = 0, ban_reason = '', banned_at = NULL, updated_at = ? WHERE user_id = ?",
            (_utc_now_ts(), uid),
        )
        self._conn.commit()
        if hasattr(self, "_banned_ids"):
            self._banned_ids.discard(uid)

    @offload_db
    def list_banned_users(self, limit: int = 30) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT user_id, username, full_name, ban_reason, banned_at FROM users "
            "WHERE is_banned = 1 ORDER BY banned_at DESC LIMIT ?",
            (int(limit),),
        ).fetchall()
        return [dict(r) for r in rows]

    @offload_db
    def get_wallet_balance_units(self, user_id: int) -> int:
        row = self._conn.execute(
            "SELECT wallet_units FROM users WHERE user_id = ?", (int(user_id),)
        ).fetchone()
        return int(row["wallet_units"]) if row else 0

    async def get_wallet_balance_usdt(self, user_id: int) -> Decimal:
        units = await self.get_wallet_balance_units(user_id)
        return (Decimal(units) / Decimal(10000)).quantize(Decimal("0.01"), rounding=ROUND_DOWN)

    @offload_db
    def get_wallet_transactions(self, user_id: int, limit: int = 12) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            """
            SELECT id, user_id, amount_units, tx_type, reference, created_at
            FROM wallet_transactions
            WHERE user_id = ?
            ORDER BY id DESC
            LIMIT ?
            """,
            (int(user_id), int(limit)),
        ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["amount_usdt"] = Decimal(int(d["amount_units"])) / Decimal(10000)
            out.append(d)
        return out

    @offload_db
    def adjust_wallet(
        self,
        user_id: int,
        delta_usdt: str | Decimal,
        tx_type: str,
        reference: str = "",
        allow_negative: bool = False,
    ) -> dict[str, Any] | None:
        """Atomically credit (+) or debit (-) a user's wallet and log in wallet_transactions."""
        delta_units = _units(delta_usdt)
        if delta_units == 0:
            return None
        cur = self._conn.cursor()
        try:
            if self._conn.in_transaction:
                logger.warning("Rolling back dangling SQLite transaction before BEGIN IMMEDIATE")
                self._conn.rollback()
            cur.execute("BEGIN IMMEDIATE")
            now = _utc_now_ts()
            u = cur.execute(
                "SELECT wallet_units FROM users WHERE user_id = ?", (int(user_id),)
            ).fetchone()
            if not u:
                cur.execute(
                    "INSERT INTO users (user_id, username, full_name, lang, created_at, updated_at) "
                    "VALUES (?, '', '', 'en', ?, ?)",
                    (int(user_id), now, now),
                )
                cur_units = 0
            else:
                cur_units = int(u["wallet_units"] or 0)
            new_units = cur_units + delta_units
            if not allow_negative and new_units < 0:
                self._conn.rollback()
                return None
            cur.execute(
                "UPDATE users SET wallet_units = ?, updated_at = ? WHERE user_id = ?",
                (new_units, now, int(user_id)),
            )
            cur.execute(
                "INSERT INTO wallet_transactions (user_id, amount_units, tx_type, reference, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (int(user_id), delta_units, tx_type.upper()[:24], reference[:200], now),
            )
            self._conn.commit()
            return {
                "user_id": int(user_id),
                "delta_usdt": Decimal(delta_units) / Decimal(10000),
                "new_balance_usdt": Decimal(new_units) / Decimal(10000),
            }
        except Exception:
            self._conn.rollback()
            raise

    @offload_db
    def credit_wallet_from_underpaid_tx(
        self,
        order_id: int,
        tx_uid: str,
        raw_tx_id: str,
        payment_method: str,
        received_usdt: Decimal,
    ) -> dict[str, Any] | None:
        """Record an underpaid Binance tx as used and credit its exact value to the buyer's wallet."""
        credit_dec = Decimal(str(received_usdt)).quantize(Decimal("0.01"), rounding=ROUND_DOWN)
        recv_units = _units(credit_dec)
        if recv_units <= 0:
            return None
        cur = self._conn.cursor()
        try:
            if self._conn.in_transaction:
                logger.warning("Rolling back dangling SQLite transaction before BEGIN IMMEDIATE")
                self._conn.rollback()
            cur.execute("BEGIN IMMEDIATE")
            if (
                cur.execute("SELECT 1 FROM used_transactions WHERE tx_uid = ?", (tx_uid,)).fetchone()
                or cur.execute("SELECT 1 FROM wallet_topups WHERE tx_uid = ?", (tx_uid,)).fetchone()
            ):
                self._conn.rollback()
                return None
            order = cur.execute("SELECT * FROM orders WHERE id = ?", (int(order_id),)).fetchone()
            if not order or order["status"] not in ("PENDING", "EXPIRED"):
                self._conn.rollback()
                return None
            now = _utc_now_ts()
            cur.execute(
                """
                INSERT INTO used_transactions (tx_uid, raw_tx_id, order_id, payment_method, amount, recorded_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (tx_uid, raw_tx_id, int(order_id), payment_method, f"{received_usdt:.2f}", now),
            )
            cur.execute(
                "UPDATE orders SET status = 'CANCELLED', submit_flag = ? WHERE id = ?",
                (f"UNDERPAID_WALLET:{received_usdt:.2f}", int(order_id)),
            )
            cur.execute(
                "UPDATE users SET wallet_units = wallet_units + ?, updated_at = ? WHERE user_id = ?",
                (recv_units, now, int(order["user_id"])),
            )
            cur.execute(
                "INSERT INTO wallet_transactions (user_id, amount_units, tx_type, reference, created_at) "
                "VALUES (?, ?, 'UNDERPAY', ?, ?)",
                (int(order["user_id"]), recv_units, f"Underpaid Order #{order['order_code']}", now),
            )
            cur.execute("DELETE FROM unmatched_deposits WHERE tx_uid = ?", (tx_uid,))
            bal_row = cur.execute(
                "SELECT wallet_units FROM users WHERE user_id = ?", (int(order["user_id"]),)
            ).fetchone()
            self._conn.commit()
            return {
                "order": dict(order),
                "credited_usdt": Decimal(recv_units) / Decimal(10000),
                "new_balance_usdt": Decimal(int(bal_row["wallet_units"])) / Decimal(10000),
            }
        except Exception:
            self._conn.rollback()
            raise

    @offload_db
    def purchase_with_wallet_atomic(
        self,
        user_id: int,
        chat_id: int,
        product_id: int,
        lang: str = "en",
        coupon_code: str | None = None,
        quantity: int = 1,
        expected_units: int | None = None,
        is_gift: bool = False,
        renew_target_order_id: int | None = None,
    ) -> dict[str, Any]:
        """Atomically deduct wallet balance, create PAID order, and claim FIFO QR stock (1-click checkout)."""
        cur = self._conn.cursor()
        try:
            if self._conn.in_transaction:
                logger.warning("Rolling back dangling SQLite transaction before BEGIN IMMEDIATE")
                self._conn.rollback()
            cur.execute("BEGIN IMMEDIATE")
            prod = cur.execute(
                "SELECT * FROM products WHERE id = ? AND is_active = 1 AND is_deleted = 0 "
                "AND COALESCE(approval_status, 'APPROVED') = 'APPROVED' "
                "AND (vendor_id IS NULL OR EXISTS (SELECT 1 FROM vendors v WHERE v.id = products.vendor_id AND v.status = 'ACTIVE'))",
                (int(product_id),),
            ).fetchone()
            if not prod:
                self._conn.rollback()
                return {"ok": False, "error": "not_found"}
            if "local_price_only" in prod.keys() and int(prod["local_price_only"] or 0) == 1:
                self._conn.rollback()
                return {"ok": False, "error": "local_price_only"}
            p_rule = str((prod["allowed_country_prefixes"] if "allowed_country_prefixes" in prod.keys() else "") or "").strip()
            if p_rule:
                from app.country_lock import phone_matches_prefixes
                vp_row = cur.execute("SELECT verified_phone FROM users WHERE user_id = ?", (int(user_id),)).fetchone()
                vphone = str((vp_row["verified_phone"] if vp_row else "") or "").strip()
                if not vphone or not phone_matches_prefixes(vphone, p_rule):
                    self._conn.rollback()
                    return {"ok": False, "error": "country_blocked"}

            qty = max(1, min(10, int(quantity)))
            p_type_w = str(prod["product_type"] if "product_type" in prod.keys() else "ESIM").upper()
            is_manual_prod = p_type_w == "MANUAL"
            if renew_target_order_id is not None and not self._validate_renew_target_unlocked(
                cur, int(user_id), int(product_id), p_type_w, int(renew_target_order_id)
            ):
                self._conn.rollback()
                return {"ok": False, "error": "invalid_renew_target"}
            is_xui_prod = p_type_w == "XUI" or (renew_target_order_id is not None and p_type_w in ("XUI", "XUI_FILE"))
            if is_manual_prod or is_xui_prod:
                qr_rows = []
            else:
                now_wal = _utc_now_ts()
                qr_rows = cur.execute(
                    """
                    SELECT * FROM qr_stock
                    WHERE product_id = ? AND status = 'AVAILABLE' AND disabled = 0 AND reserve_for_redeem = 0
                      AND (expires_at IS NULL OR expires_at > ?)
                    ORDER BY id ASC
                    LIMIT ?
                    """,
                    (int(product_id), now_wal, qty),
                ).fetchall()
                if len(qr_rows) < qty:
                    self._conn.rollback()
                    return {"ok": False, "error": "out_of_stock"}

            now = _utc_now_ts()
            u_row = cur.execute(
                "SELECT wallet_units, reseller_discount_pct FROM users WHERE user_id = ?",
                (int(user_id),),
            ).fetchone()
            bal_units = int(u_row["wallet_units"] or 0) if u_row else 0
            is_vendor_prod = bool("vendor_id" in prod.keys() and prod["vendor_id"] is not None)
            vip_pct = 0 if is_vendor_prod else max(0, min(80, int(u_row["reseller_discount_pct"] or 0) if u_row else 0))
            p_cat = prod["category"] if "category" in prod.keys() else "Global"
            fl_pct = 0 if is_vendor_prod else self._get_active_flash_pct_unlocked(int(prod["id"]), p_cat)
            b_tiers = [] if is_vendor_prod else self._get_bundle_tiers_unlocked()
            pr_res = resolve_qty_pricing(
                prod["price_usdt"], qty, vip_pct=vip_pct, bundle_tiers=b_tiers, flash_pct=fl_pct
            )
            subtotal_price = pr_res.subtotal_usdt
            final_price = subtotal_price
            applied_code: str | None = None
            discount_usdt: str | None = None
            cp_row = None
            if coupon_code:
                cp_row = cur.execute(
                    "SELECT * FROM coupons WHERE code = ?", (coupon_code.strip().upper(),)
                ).fetchone()
                cp_vid_w = cp_row["vendor_id"] if (cp_row and "vendor_id" in cp_row.keys()) else None
                prod_vid_w = prod["vendor_id"] if "vendor_id" in prod.keys() else None
                cp_scope_ok_w = (cp_vid_w is None and prod_vid_w is None) or (
                    cp_vid_w is not None and prod_vid_w is not None and int(cp_vid_w) == int(prod_vid_w)
                )
                if not cp_row or not cp_scope_ok_w:
                    self._conn.rollback()
                    return {"ok": False, "error": "coupon_invalid"}
                pending_cp = 0
                already_used_cp = False
                if cp_row:
                    already_used_cp = bool(
                        cur.execute(
                            "SELECT 1 FROM coupon_redemptions WHERE coupon_code = ? AND user_id = ? LIMIT 1",
                            (cp_row["code"], int(user_id)),
                        ).fetchone()
                        or cur.execute(
                            "SELECT 1 FROM orders WHERE coupon_code = ? AND user_id = ? AND status IN ('PENDING', 'AWAITING_APPROVAL') LIMIT 1",
                            (cp_row["code"], int(user_id)),
                        ).fetchone()
                    )
                    if int(cp_row["max_uses"]) > 0:
                        pending_cp = int(
                            cur.execute(
                                "SELECT COUNT(*) FROM orders WHERE coupon_code = ? AND status IN ('PENDING', 'AWAITING_APPROVAL')",
                                (cp_row["code"],),
                            ).fetchone()[0]
                        )
                cp_country_ok = True
                if cp_row:
                    c_rule = str((cp_row["allowed_country_prefixes"] if "allowed_country_prefixes" in cp_row.keys() else "") or "").strip()
                    if c_rule:
                        from app.country_lock import phone_matches_prefixes
                        vp_row = cur.execute("SELECT verified_phone FROM users WHERE user_id = ?", (int(user_id),)).fetchone()
                        vphone = str((vp_row["verified_phone"] if vp_row else "") or "").strip()
                        cp_country_ok = bool(vphone and phone_matches_prefixes(vphone, c_rule))
                if (
                    cp_row
                    and cp_row["active"]
                    and cp_country_ok
                    and not already_used_cp
                    and (not cp_row["expires_at"] or int(cp_row["expires_at"]) > now)
                    and (int(cp_row["max_uses"]) == 0 or int(cp_row["used_count"]) + pending_cp < int(cp_row["max_uses"]))
                ):
                    final_price, disc = self._calc_coupon_discount(subtotal_price, cp_row)
                    applied_code = cp_row["code"]
                    discount_usdt = f"{disc:.2f}"
                else:
                    self._conn.rollback()
                    return {"ok": False, "error": "coupon_invalid"}

            cost_units = _units(final_price)
            if expected_units is not None and cost_units != int(expected_units):
                self._conn.rollback()
                return {"ok": False, "error": "price_changed", "needed_usdt": final_price}
            if bal_units < cost_units:
                self._conn.rollback()
                return {
                    "ok": False,
                    "error": "insufficient_balance",
                    "balance_usdt": (Decimal(bal_units) / Decimal(10000)).quantize(

                        Decimal("0.01"), rounding=ROUND_DOWN

                    ),

                    "needed_usdt": final_price,

                    "short_usdt": (Decimal(cost_units - bal_units) / Decimal(10000)).quantize(

                        Decimal("0.01"), rounding=ROUND_CEILING

                    ),
                }

            snap_name = prod["name_sw"] if lang == "sw" else prod["name_en"]
            if qty > 1:
                snap_name = f"{snap_name} (x{qty})"

            order_id: int | None = None
            order_code = ""
            for _ in range(5):
                order_code = f"ES{datetime.now(timezone.utc).strftime('%y%m%d')}-{secrets.token_hex(3).upper()}"
                try:
                    cur.execute(
                        """
                        INSERT INTO orders (
                            order_code, user_id, product_id, product_name_snapshot,
                            base_price_usdt, expected_amount, expected_amount_units, payment_method, status,
                            tx_uid, tx_id, qr_stock_id, chat_id, created_at, expires_at, paid_at,
                            currency, coupon_code, discount_usdt, quantity
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, 'WALLET', 'PAID', ?, ?, ?, ?, ?, ?, ?, 'USDT', ?, ?, ?)
                        """,
                        (
                            order_code,
                            int(user_id),
                            int(product_id),
                            snap_name,
                            prod["price_usdt"],
                            f"{final_price:.2f}",
                            cost_units,
                            f"WALLET:{order_code}",
                            f"WALLET:{order_code}",
                            (int(qr_rows[0]["id"]) if qr_rows else None),
                            int(chat_id),
                            now,
                            now,
                            now,
                            applied_code,
                            discount_usdt,
                            qty,
                        ),
                    )
                    order_id = int(cur.lastrowid)
                    _sc_row = cur.execute("SELECT source_channel FROM users WHERE user_id = ?", (int(user_id),)).fetchone()
                    if _sc_row and _sc_row["source_channel"] and order_id is not None:
                        cur.execute("UPDATE orders SET source_channel = ? WHERE id = ?", (_sc_row["source_channel"], order_id))
                    if renew_target_order_id is not None:
                        cur.execute("UPDATE orders SET renew_target_order_id = ? WHERE id = ?", (int(renew_target_order_id), order_id))
                    break
                except sqlite3.IntegrityError:
                    continue
            if order_id is None:
                self._conn.rollback()
                raise RuntimeError("Could not allocate unique wallet order code")

            gift_flag = 1 if (is_gift and not is_manual_prod and not is_xui_prod) else 0
            if is_manual_prod:
                cur.execute("UPDATE orders SET fulfillment_mode = 'MANUAL' WHERE id = ?", (order_id,))
            elif gift_flag:
                cur.execute("UPDATE orders SET is_gift = 1 WHERE id = ?", (order_id,))
            for qr_r in qr_rows:
                if gift_flag:
                    _disp_g, new_h_g, new_enc_g = self._new_code_unlocked()
                    cur.execute(
                        "UPDATE qr_stock SET reserve_for_redeem = 1, gift_order_id = ?, "
                        "redeem_code_hash = ?, redeem_code_enc = ?, redeem_expires_at = NULL WHERE id = ?",
                        (order_id, new_h_g, new_enc_g, int(qr_r["id"])),
                    )
                else:
                    cur.execute(
                        "UPDATE qr_stock SET status = 'SOLD', order_id = ?, sold_at = ? WHERE id = ?",
                        (order_id, now, int(qr_r["id"])),
                    )
            if cp_row:
                cp_cur = cur.execute(
                    "UPDATE coupons SET used_count = used_count + 1 WHERE id = ? AND (max_uses = 0 OR used_count < max_uses)",
                    (int(cp_row["id"]),),
                )
                if cp_cur.rowcount == 0:
                    self._conn.rollback()
                    return {"ok": False, "error": "coupon_exhausted"}
                cur.execute(
                    "INSERT OR IGNORE INTO coupon_redemptions (coupon_code, user_id, order_id, used_at) VALUES (?, ?, ?, ?)",
                    (cp_row["code"], int(user_id), order_id, now),
                )
            new_units = bal_units - cost_units
            cur.execute(
                "UPDATE users SET wallet_units = ?, updated_at = ? WHERE user_id = ?",
                (new_units, now, int(user_id)),
            )
            cur.execute(
                "INSERT INTO wallet_transactions (user_id, amount_units, tx_type, reference, created_at) "
                "VALUES (?, ?, 'PURCHASE', ?, ?)",
                (int(user_id), -cost_units, f"Order #{order_code}", now),
            )
            remaining = cur.execute(
                "SELECT COUNT(*) FROM qr_stock WHERE product_id = ? AND status = 'AVAILABLE' "
                "AND disabled = 0 AND reserve_for_redeem = 0 AND (expires_at IS NULL OR expires_at > CAST(strftime('%s','now') AS INTEGER))",
                (int(product_id),),
            ).fetchone()[0]
            order_dict = dict(cur.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone())
            self._conn.commit()
            qr_items = [dict(r) for r in qr_rows]
            return {
                "ok": True,
                "order": order_dict,
                "qr_item": (qr_items[0] if qr_items else None),
                "qr_items": qr_items,
                "remaining_stock": (999 if (is_manual_prod or is_xui_prod) else int(remaining)),
                "new_balance_usdt": Decimal(new_units) / Decimal(10000),
            }
        except Exception:
            self._conn.rollback()
            raise

    @offload_db
    def credit_referral_commission(self, order_id: int, default_tzs_rate: int = 2700) -> dict[str, Any] | None:
        """Atomically credit referrer's wallet once when a referred user's paid order completes."""
        pct = self._get_referral_pct_sync()
        if pct <= 0:
            return None
        cur = self._conn.cursor()
        try:
            if self._conn.in_transaction:
                logger.warning("Rolling back dangling SQLite transaction before BEGIN IMMEDIATE")
                self._conn.rollback()
            cur.execute("BEGIN IMMEDIATE")
            order = cur.execute(
                "SELECT o.* FROM orders o JOIN products p ON p.id = o.product_id "
                "WHERE o.id = ? AND o.status = 'PAID' AND o.refunded_at IS NULL "
                "AND o.payment_method NOT IN ('REDEEM', 'WALLET') AND o.referral_credited = 0 "
                "AND o.vendor_id IS NULL AND p.vendor_id IS NULL",
                (int(order_id),),
            ).fetchone()
            if not order:
                self._conn.rollback()
                return None
            buyer = cur.execute(
                "SELECT referred_by FROM users WHERE user_id = ?",
                (order["user_id"],),
            ).fetchone()
            ref_id = buyer["referred_by"] if buyer else None
            if not ref_id or int(ref_id) == int(order["user_id"]):
                self._conn.rollback()
                return None
            base_units = int(order["expected_amount_units"] or 0)
            if base_units <= 0:
                if order["payment_method"] in (SELCOM, "DALIPAY") and int(order["expected_amount_tzs"] or 0) > 0:
                    r_row = cur.execute("SELECT value FROM bot_settings WHERE key = 'usdt_tzs_rate'").fetchone()
                    fallback_rate = max(1, int(default_tzs_rate))
                    try:
                        tzs_rate = int(r_row["value"]) if r_row and int(r_row["value"]) > 0 else fallback_rate
                    except (TypeError, ValueError):
                        tzs_rate = fallback_rate
                    eq_usdt = (Decimal(int(order["expected_amount_tzs"])) / Decimal(tzs_rate)).quantize(
                        Decimal("0.01"), rounding=ROUND_HALF_UP
                    )
                    base_units = _units(eq_usdt)
                else:
                    base_units = _units(order["expected_amount"])
            comm_units = (base_units * pct) // 100
            if comm_units <= 0:
                self._conn.rollback()
                return None
            now = _utc_now_ts()
            cur.execute("UPDATE orders SET referral_credited = 1 WHERE id = ?", (int(order_id),))
            cur.execute(
                "UPDATE users SET wallet_units = wallet_units + ?, "
                "referral_earned_units = referral_earned_units + ?, updated_at = ? WHERE user_id = ?",
                (comm_units, comm_units, now, int(ref_id)),
            )
            cur.execute(
                "INSERT INTO wallet_transactions (user_id, amount_units, tx_type, reference, created_at) "
                "VALUES (?, ?, 'REFERRAL', ?, ?)",
                (int(ref_id), comm_units, f"Order #{order['order_code']} ({pct}%)", now),
            )
            bal_row = cur.execute("SELECT wallet_units FROM users WHERE user_id = ?", (int(ref_id),)).fetchone()
            self._conn.commit()
            return {
                "referrer_id": int(ref_id),
                "order_code": order["order_code"],
                "commission_usdt": Decimal(comm_units) / Decimal(10000),
                "new_balance_usdt": Decimal(int(bal_row["wallet_units"])) / Decimal(10000),
                "pct": pct,
            }
        except Exception:
            self._conn.rollback()
            raise

    @staticmethod
    def _calc_coupon_discount(base_price: Decimal, coupon: sqlite3.Row | dict[str, Any]) -> tuple[Decimal, Decimal]:
        """Return (final_price_usdt, discount_usdt)."""
        val = Decimal(str(coupon["value"]))
        if coupon["discount_type"] == "PERCENT":
            disc = (base_price * val / Decimal("100")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        else:
            disc = val.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        max_disc = max(Decimal("0.00"), base_price - Decimal("0.01"))
        disc = max(Decimal("0.00"), min(disc, max_disc))
        final_price = (base_price - disc).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        return final_price, disc

    @offload_db
    def create_coupon(
        self,
        code: str,
        discount_type: str,
        value: Decimal,
        max_uses: int = 0,
        valid_days: int = 0,
        vendor_id: int | None = None,
    ) -> int | None:
        clean = code.strip().upper()
        dtype = discount_type.strip().upper()
        if not clean or dtype not in ("PERCENT", "FIXED") or not value.is_finite() or value <= 0:
            raise ValueError("Invalid coupon parameters")
        if dtype == "PERCENT" and value > Decimal("95"):
            raise ValueError("Percent discount max is 95%")
        now = _utc_now_ts()
        exp = (now + int(valid_days) * 86400) if int(valid_days) > 0 else None
        vid = int(vendor_id) if vendor_id is not None else None
        try:
            cur = self._conn.execute(
                """
                INSERT INTO coupons (code, discount_type, value, max_uses, used_count, expires_at, active, created_at, vendor_id)
                VALUES (?, ?, ?, ?, 0, ?, 1, ?, ?)
                """,
                (clean, dtype, f"{value:.2f}", max(0, int(max_uses)), exp, now, vid),
            )
            self._conn.commit()
            return int(cur.lastrowid)
        except sqlite3.IntegrityError:
            self._conn.rollback()
            return None

    @offload_db
    def list_coupons(self) -> list[dict[str, Any]]:
        rows = self._conn.execute("SELECT * FROM coupons ORDER BY id DESC LIMIT 30").fetchall()
        return [dict(r) for r in rows]

    @offload_db
    def list_vendor_coupons(self, vendor_id: int) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM coupons WHERE vendor_id = ? ORDER BY id DESC LIMIT 20",
            (int(vendor_id),),
        ).fetchall()
        return [dict(r) for r in rows]

    @offload_db
    def vendor_has_active_coupons(self, vendor_id: int) -> bool:
        now = _utc_now_ts()
        row = self._conn.execute(
            """
            SELECT 1 FROM coupons
            WHERE vendor_id = ? AND active = 1
              AND (expires_at IS NULL OR expires_at > ?)
              AND (max_uses = 0 OR used_count < max_uses)
            LIMIT 1
            """,
            (int(vendor_id), now),
        ).fetchone()
        return row is not None

    @offload_db
    def toggle_vendor_coupon(self, coupon_id: int, vendor_id: int) -> bool | None:
        row = self._conn.execute(
            "SELECT active FROM coupons WHERE id = ? AND vendor_id = ?",
            (int(coupon_id), int(vendor_id)),
        ).fetchone()
        if not row:
            return None
        new_st = 0 if row["active"] else 1
        self._conn.execute(
            "UPDATE coupons SET active = ? WHERE id = ? AND vendor_id = ?",
            (new_st, int(coupon_id), int(vendor_id)),
        )
        self._conn.commit()
        return bool(new_st)

    @offload_db
    def delete_vendor_coupon(self, coupon_id: int, vendor_id: int) -> bool:
        cur = self._conn.execute(
            "DELETE FROM coupons WHERE id = ? AND vendor_id = ?",
            (int(coupon_id), int(vendor_id)),
        )
        self._conn.commit()
        return cur.rowcount > 0

    @offload_db
    def record_channel_click(
        self,
        channel_tag: str,
        user_id: int,
        *,
        is_new_user: bool = False,
        target_type: str = "shop",
        product_id: int | None = None,
    ) -> None:
        tag = "".join(ch for ch in (channel_tag or "").strip().lower() if ch.isalnum() or ch in ("-", "_"))[:32]
        if not tag:
            return
        now = _utc_now_ts()
        self._conn.execute(
            """
            INSERT INTO channel_clicks (channel_tag, user_id, is_new_user, target_type, product_id, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (tag, int(user_id), 1 if is_new_user else 0, (target_type or "shop")[:24], int(product_id) if product_id else None, now),
        )
        self._conn.execute(
            "UPDATE users SET source_channel = ? WHERE user_id = ?",
            (tag, int(user_id)),
        )
        self._conn.commit()

    @offload_db
    def get_channel_analytics(self, days: int = 30) -> list[dict[str, Any]]:
        since = _utc_now_ts() - max(1, int(days)) * 86400
        clicks_rows = self._conn.execute(
            """
            SELECT channel_tag,
                   COUNT(*) AS clicks_total,
                   SUM(CASE WHEN created_at >= ? THEN 1 ELSE 0 END) AS clicks_period,
                   COUNT(DISTINCT user_id) AS unique_users,
                   SUM(CASE WHEN is_new_user = 1 THEN 1 ELSE 0 END) AS new_users
            FROM channel_clicks
            GROUP BY channel_tag
            """,
            (since,),
        ).fetchall()
        orders_rows = self._conn.execute(
            """
            SELECT source_channel AS channel_tag,
                   COUNT(*) AS paid_orders,
                   SUM(CASE WHEN paid_at >= ? THEN 1 ELSE 0 END) AS paid_period,
                   COALESCE(SUM(CASE WHEN COALESCE(currency, 'USDT') != 'TZS' THEN COALESCE(expected_amount_units, 0) / 10000.0 ELSE 0 END), 0) AS rev_usdt,
                   COALESCE(SUM(CASE WHEN COALESCE(currency, 'USDT') = 'TZS' THEN COALESCE(expected_amount_tzs, 0) ELSE 0 END), 0) AS rev_tzs
            FROM orders
            WHERE status IN ('PAID', 'PAID_NO_STOCK')
              AND payment_method != 'REDEEM'
              AND refunded_at IS NULL
              AND replacement_for_order_id IS NULL
              AND source_channel IS NOT NULL AND source_channel != ''
            GROUP BY source_channel
            """,
            (since,),
        ).fetchall()
        merged: dict[str, dict[str, Any]] = {}
        for r in clicks_rows:
            t_k = str(r["channel_tag"])
            merged[t_k] = {
                "channel_tag": t_k,
                "clicks_total": int(r["clicks_total"] or 0),
                "clicks_period": int(r["clicks_period"] or 0),
                "unique_users": int(r["unique_users"] or 0),
                "new_users": int(r["new_users"] or 0),
                "paid_orders": 0,
                "paid_period": 0,
                "rev_usdt": 0.0,
                "rev_tzs": 0,
            }
        for r in orders_rows:
            t_k = str(r["channel_tag"])
            entry = merged.setdefault(
                t_k,
                {
                    "channel_tag": t_k,
                    "clicks_total": 0,
                    "clicks_period": 0,
                    "unique_users": 0,
                    "new_users": 0,
                    "paid_orders": 0,
                    "paid_period": 0,
                    "rev_usdt": 0.0,
                    "rev_tzs": 0,
                },
            )
            entry["paid_orders"] = int(r["paid_orders"] or 0)
            entry["paid_period"] = int(r["paid_period"] or 0)
            entry["rev_usdt"] = round(float(r["rev_usdt"] or 0.0), 2)
            entry["rev_tzs"] = int(r["rev_tzs"] or 0)
        res = list(merged.values())
        res.sort(key=lambda x: (x["paid_orders"], x["clicks_period"], x["clicks_total"]), reverse=True)
        return res

    @offload_db
    def toggle_coupon(self, coupon_id: int) -> bool | None:
        row = self._conn.execute("SELECT active FROM coupons WHERE id = ?", (int(coupon_id),)).fetchone()
        if not row:
            return None
        new_val = 0 if row["active"] else 1
        self._conn.execute("UPDATE coupons SET active = ? WHERE id = ?", (new_val, int(coupon_id)))
        self._conn.commit()
        return bool(new_val)

    @offload_db
    def delete_coupon(self, coupon_id: int) -> bool:
        cur = self._conn.execute("DELETE FROM coupons WHERE id = ?", (int(coupon_id),))
        self._conn.commit()
        return cur.rowcount > 0

    @offload_db
    def validate_coupon(
        self,
        code: str,
        base_price_usdt: str | Decimal,
        user_id: int | None = None,
        product_vendor_id: int | None = None,
    ) -> tuple[dict[str, Any] | None, str]:
        """Validate a promo code against a product price and store/vendor scope."""
        clean = (code or "").strip().upper()
        if not clean:
            return None, "invalid"
        row = self._conn.execute("SELECT * FROM coupons WHERE code = ?", (clean,)).fetchone()
        if not row or not row["active"]:
            return None, "invalid"
        cp_vid = row["vendor_id"] if "vendor_id" in row.keys() else None
        if cp_vid is None and product_vendor_id is not None:
            return None, "invalid"
        if cp_vid is not None and (product_vendor_id is None or int(cp_vid) != int(product_vendor_id)):
            return None, "invalid"
        if row["expires_at"] and int(row["expires_at"]) <= _utc_now_ts():
            return None, "expired"
        if int(row["max_uses"]) > 0 and int(row["used_count"]) >= int(row["max_uses"]):
            return None, "exhausted"
        if user_id is not None:
            used_by_me = self._conn.execute(
                "SELECT 1 FROM coupon_redemptions WHERE coupon_code = ? AND user_id = ? LIMIT 1",
                (row["code"], int(user_id)),
            ).fetchone()
            if used_by_me:
                return None, "already_used"
        c_rule = str((row["allowed_country_prefixes"] if "allowed_country_prefixes" in row.keys() else "") or "").strip()
        if c_rule and user_id is not None:
            from app.country_lock import phone_matches_prefixes
            urow = self._conn.execute("SELECT verified_phone FROM users WHERE user_id = ?", (int(user_id),)).fetchone()
            vphone = str((urow["verified_phone"] if urow else "") or "").strip()
            if not vphone:
                return None, "country_verify_required"
            if not phone_matches_prefixes(vphone, c_rule):
                return None, "country_blocked"
        base = Decimal(str(base_price_usdt))
        final_price, disc = self._calc_coupon_discount(base, row)
        return {
            "code": row["code"],
            "discount_type": row["discount_type"],
            "value": row["value"],
            "vendor_id": cp_vid,
            "discount_usdt": f"{disc:.2f}",
            "final_price_usdt": f"{final_price:.2f}",
        }, "ok"

    # ---------------------- Stock Waitlist (2.3) ----------------------

    @offload_db
    def add_to_waitlist(self, user_id: int, product_id: int) -> bool:
        """Add user to restock waitlist. Returns True if newly added, False if already waiting."""
        cur = self._conn.execute(
            "INSERT OR IGNORE INTO stock_waitlist (user_id, product_id, created_at) VALUES (?, ?, ?)",
            (int(user_id), int(product_id), _utc_now_ts()),
        )
        self._conn.commit()
        return cur.rowcount > 0

    @offload_db
    def is_on_waitlist(self, user_id: int, product_id: int) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM stock_waitlist WHERE user_id = ? AND product_id = ? LIMIT 1",
            (int(user_id), int(product_id)),
        ).fetchone()
        return row is not None

    @offload_db
    def count_waitlist(self, product_id: int) -> int:
        row = self._conn.execute(
            "SELECT COUNT(*) FROM stock_waitlist WHERE product_id = ?",
            (int(product_id),),
        ).fetchone()
        return int(row[0])

    @offload_db
    def pop_waitlist_users(self, product_id: int) -> list[dict[str, Any]]:
        """Atomically fetch and clear all users waiting for a restocked product."""
        cur = self._conn.cursor()
        rows = cur.execute(
            """
            SELECT w.user_id, COALESCE(u.lang, 'en') AS lang
            FROM stock_waitlist w
            LEFT JOIN users u ON u.user_id = w.user_id
            WHERE w.product_id = ?
            ORDER BY w.created_at ASC
            """,
            (int(product_id),),
        ).fetchall()
        if rows:
            cur.execute("DELETE FROM stock_waitlist WHERE product_id = ?", (int(product_id),))
            self._conn.commit()
        return [dict(r) for r in rows]

    @offload_db
    def get_restocked_waitlist_product_ids(self) -> list[int]:
        """Return active product IDs that currently have both waiting users and available sellable stock."""
        rows = self._conn.execute(
            """
            SELECT DISTINCT w.product_id
            FROM stock_waitlist w
            JOIN products p ON p.id = w.product_id
            WHERE p.is_active = 1 AND p.is_deleted = 0
              AND EXISTS (
                  SELECT 1 FROM qr_stock q
                  WHERE q.product_id = w.product_id
                    AND q.status = 'AVAILABLE' AND q.disabled = 0 AND q.reserve_for_redeem = 0 AND (q.expires_at IS NULL OR q.expires_at > CAST(strftime('%s','now') AS INTEGER))
              )
            """
        ).fetchall()
        return [int(r["product_id"]) for r in rows]

    # ---------------------- QR Stock ----------------------

    @offload_db
    def add_qr_photo(
        self,
        product_id: int,
        file_id: str,
        caption: str,
        added_by: int,
        unique_id: str = "",
        valid_days: int = 0,
    ) -> int | None:
        """Store a QR photo. Returns the new row id, or None if the same photo already exists."""
        if unique_id:
            dup = self._conn.execute(
                "SELECT 1 FROM qr_stock WHERE photo_unique_id = ? LIMIT 1", (unique_id,)
            ).fetchone()
            if dup:
                return None
        now = _utc_now_ts()
        cap, act, note = split_stock_line(caption)
        _display, code_hash, code_enc = self._new_code_unlocked()
        cur = self._conn.execute(
            """
            INSERT INTO qr_stock (product_id, item_type, photo_file_id, photo_unique_id, qr_text, caption,
                                  activation_code, admin_note, status, added_by, created_at,
                                  redeem_code_hash, redeem_code_enc, redeem_expires_at)
            VALUES (?, 'PHOTO', ?, ?, NULL, ?, ?, ?, 'AVAILABLE', ?, ?, ?, ?, ?)
            """,
            (product_id, file_id, unique_id or None, cap[:500], act or None, note or None, added_by, now,
             code_hash, code_enc, self._expiry_ts(valid_days)),
        )
        self._conn.commit()
        return int(cur.lastrowid)

    @offload_db
    def add_qr_file(
        self,
        product_id: int,
        file_id: str,
        file_name: str,
        caption: str,
        added_by: int,
        unique_id: str = "",
        valid_days: int = 0,
        xui_uuid: str = "",
    ) -> int | None:
        """Store a downloadable file as 1 stock item (safe with existing CHECK constraint)."""
        clean_uuid = (xui_uuid or "").strip().lower()
        if unique_id:
            dup = self._conn.execute(
                "SELECT 1 FROM qr_stock WHERE photo_unique_id = ? LIMIT 1",
                (unique_id,),
            ).fetchone()
            if dup:
                return None
        if clean_uuid:
            dup_u = self._conn.execute(
                "SELECT 1 FROM qr_stock WHERE LOWER(COALESCE(xui_uuid, '')) = ? LIMIT 1",
                (clean_uuid,),
            ).fetchone()
            if dup_u:
                return None
        now = _utc_now_ts()
        cap, act, note = split_stock_line(caption)
        _display, code_hash, code_enc = self._new_code_unlocked()
        clean_name = (file_name or "file").strip()[:200]
        cur = self._conn.execute(
            """
            INSERT INTO qr_stock (
                product_id, item_type, photo_file_id, photo_unique_id,
                doc_file_id, doc_file_name, qr_text, caption,
                activation_code, admin_note, status, added_by, created_at,
                redeem_code_hash, redeem_code_enc, redeem_expires_at, xui_uuid
            )
            VALUES (?, 'PHOTO', NULL, ?, ?, ?, NULL, ?, ?, ?, 'AVAILABLE', ?, ?, ?, ?, ?, ?)
            """,
            (
                product_id,
                unique_id or None,
                file_id,
                clean_name,
                cap[:500],
                act or None,
                note or None,
                added_by,
                now,
                code_hash,
                code_enc,
                self._expiry_ts(valid_days),
                clean_uuid or None,
            ),
        )
        self._conn.commit()
        return int(cur.lastrowid)

    async def add_qr_texts_bulk(
        self, product_id: int, items: list[str], added_by: int, valid_days: int = 0
    ) -> tuple[int, int, list[tuple[int, str]]]:
        """Insert text/LPA codes. Each line may be: LPA | admin note
        (the note is optional and admin-only). Duplicates (even of already-sold codes) are skipped so
        the same eSIM can never be sold twice. Every new eSIM also gets its own redeem code.
        Returns (added, skipped, [(stock_id, redeem_code), ...])."""
        cleaned: list[tuple[str, str, str]] = []
        seen: set[str] = set()
        skipped = 0
        for line in items:
            if not line.strip():
                continue
            code, act, note = split_stock_line(line)
            if not code:
                continue
            if len(code) > MAX_QR_TEXT_LEN or code in seen:
                skipped += 1
                continue
            seen.add(code)
            cleaned.append((code, act, note))
        if not cleaned:
            return 0, skipped, []
        def _gen_codes_offloop(count: int) -> list[tuple[str, str, str]]:
            from app.redeem import generate_code as _gen_rc
            out: list[tuple[str, str, str]] = []
            seen_h: set[str] = set()
            while len(out) < count:
                disp = _gen_rc()
                canon = normalize_code(disp)
                assert canon is not None
                h = self.redeem.hash_code(canon)
                if h in seen_h:
                    continue
                seen_h.add(h)
                out.append((disp, h, self.redeem.encrypt(canon)))
            return out

        def _existing_texts_unlocked(texts: list[str]) -> set[str]:
            found: set[str] = set()
            for i in range(0, len(texts), 400):
                chunk = texts[i : i + 400]
                ph = ",".join("?" for _ in chunk)
                rows = self._conn.execute(
                    f"SELECT qr_text FROM qr_stock WHERE qr_text IN ({ph})", chunk
                ).fetchall()
                found.update(str(r["qr_text"]) for r in rows)
            return found

        # 1) Fast chunked duplicate filter (off-loop on DB worker)
        existing = await self._run_db(_existing_texts_unlocked, [c for c, _, _ in cleaned])
        candidates = [(c, a, n) for c, a, n in cleaned if c not in existing]
        skipped += len(cleaned) - len(candidates)
        if not candidates:
            return 0, skipped, []

        # 2) Heavy HMAC + Fernet encryption OFF the event loop
        pre_codes = await asyncio.to_thread(_gen_codes_offloop, len(candidates))

        # 3) Atomic insert on DB worker (re-checks concurrent duplicates cleanly)
        def _insert_bulk_sync() -> tuple[int, int, list[tuple[int, str]]]:
            now = _utc_now_ts()
            expiry = self._expiry_ts(valid_days)
            cur = self._conn.cursor()
            local_skipped = skipped
            try:
                if self._conn.in_transaction:
                    logger.warning("Rolling back dangling SQLite transaction before BEGIN IMMEDIATE")
                    self._conn.rollback()
                cur.execute("BEGIN IMMEDIATE")
                existing_now = _existing_texts_unlocked([c for c, _, _ in candidates])
                codes: list[tuple[int, str]] = []
                inserted = 0
                for (c, a, n), (display, code_hash, code_enc) in zip(candidates, pre_codes):
                    if c in existing_now:
                        local_skipped += 1
                        continue
                    if cur.execute("SELECT 1 FROM qr_stock WHERE redeem_code_hash = ?", (code_hash,)).fetchone():
                        display, code_hash, code_enc = self._new_code_unlocked()
                    cur.execute(
                        """
                        INSERT INTO qr_stock (product_id, item_type, photo_file_id, qr_text, caption,
                                              activation_code, admin_note, status, added_by, created_at,
                                              redeem_code_hash, redeem_code_enc, redeem_expires_at)
                        VALUES (?, 'TEXT', NULL, ?, '', ?, ?, 'AVAILABLE', ?, ?, ?, ?, ?)
                        """,
                        (product_id, c, a or None, n or None, added_by, now, code_hash, code_enc, expiry),
                    )
                    codes.append((int(cur.lastrowid), display))
                    inserted += 1
                self._conn.commit()
                return inserted, local_skipped, codes
            except Exception:
                self._conn.rollback()
                raise

        return await self._run_db(_insert_bulk_sync)

    @offload_db
    def count_available_stock(self, product_id: int) -> int:
        now = _utc_now_ts()
        row = self._conn.execute(
            "SELECT COUNT(*) FROM qr_stock WHERE product_id = ? AND status = 'AVAILABLE' AND disabled = 0 AND reserve_for_redeem = 0 AND (expires_at IS NULL OR expires_at > ?)",
            (product_id, now),
        ).fetchone()
        return int(row[0])

    @offload_db
    def clear_available_stock(self, product_id: int) -> int:
        cur = self._conn.execute(
            "DELETE FROM qr_stock WHERE product_id = ? AND status = 'AVAILABLE' AND disabled = 0 "
            "AND reserve_for_redeem = 0 AND gift_order_id IS NULL AND welcome_gifted_to IS NULL",
            (product_id,),
        )
        self._conn.commit()
        return cur.rowcount

    @offload_db
    def get_qr_stock_item(self, qr_stock_id: int) -> dict[str, Any] | None:
        row = self._conn.execute("SELECT * FROM qr_stock WHERE id = ?", (qr_stock_id,)).fetchone()
        return dict(row) if row else None

    # ---------------------- Bot settings (lock, auto backup, ...) ----------------------

    @offload_db
    def get_all_settings_prefix(self, prefix: str) -> dict[str, str]:
        rows = self._conn.execute(
            "SELECT key, value FROM bot_settings WHERE key LIKE ?",
            (f"{prefix}%",),
        ).fetchall()
        return {str(r["key"]): str(r["value"]) for r in rows}

    @offload_db
    def get_setting(self, key: str, default: str = "") -> str:
        row = self._conn.execute("SELECT value FROM bot_settings WHERE key = ?", (key,)).fetchone()
        return str(row["value"]) if row else default

    @offload_db
    def update_product_xui_trial_limits(
        self, product_id: int, gb: float | None, hours: int | None
    ) -> bool:
        gb_v = round(float(gb), 3) if gb is not None else None
        hrs_v = int(hours) if hours is not None else None
        cur = self._conn.execute(
            "UPDATE products SET xui_trial_gb = ?, xui_trial_hours = ? WHERE id = ? AND is_deleted = 0",
            (gb_v, hrs_v, int(product_id)),
        )
        self._conn.commit()
        return cur.rowcount > 0

    @offload_db
    def set_product_xui_trial(self, product_id: int, enabled: bool) -> bool:
        cur = self._conn.execute(
            "UPDATE products SET xui_trial_enabled = ? WHERE id = ? AND is_deleted = 0",
            (1 if enabled else 0, int(product_id)),
        )
        self._conn.commit()
        return cur.rowcount > 0

    @offload_db
    def list_xui_trial_products(self) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            """
            SELECT p.*, 999 AS stock_count
            FROM products p
            WHERE p.is_deleted = 0
              AND p.is_active = 1
              AND COALESCE(p.approval_status, 'APPROVED') = 'APPROVED'
              AND UPPER(COALESCE(p.product_type, 'ESIM')) = 'XUI'
              AND COALESCE(p.xui_trial_enabled, 0) = 1
              AND COALESCE(p.xui_inbound_id, 0) > 0
            ORDER BY p.id ASC
            """
        ).fetchall()
        return [self._attach_local_tzs(dict(r)) for r in rows]

    @offload_db
    def get_xui_trial_claim(
        self, user_id: int, product_id: int | None = None
    ) -> dict[str, Any] | None:
        if product_id is not None:
            row = self._conn.execute(
                "SELECT * FROM xui_trial_claims WHERE user_id = ? AND product_id = ?",
                (int(user_id), int(product_id)),
            ).fetchone()
        else:
            row = self._conn.execute(
                "SELECT * FROM xui_trial_claims WHERE user_id = ? ORDER BY claimed_at DESC LIMIT 1",
                (int(user_id),),
            ).fetchone()
        return dict(row) if row else None

    @offload_db
    def list_user_xui_trial_claims(self, user_id: int) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM xui_trial_claims WHERE user_id = ? ORDER BY claimed_at DESC",
            (int(user_id),),
        ).fetchall()
        return [dict(r) for r in rows]

    @offload_db
    def has_claimed_xui_trial(
        self, user_id: int, product_id: int | None = None
    ) -> bool:
        if product_id is not None:
            row = self._conn.execute(
                "SELECT 1 FROM xui_trial_claims WHERE user_id = ? AND product_id = ? LIMIT 1",
                (int(user_id), int(product_id)),
            ).fetchone()
        else:
            row = self._conn.execute(
                "SELECT 1 FROM xui_trial_claims WHERE user_id = ? LIMIT 1",
                (int(user_id),),
            ).fetchone()
        return row is not None

    @offload_db
    def count_user_xui_trial_claims(self, user_id: int) -> int:
        row = self._conn.execute(
            "SELECT COUNT(*) FROM xui_trial_claims WHERE user_id = ? AND status = 'CLAIMED'",
            (int(user_id),),
        ).fetchone()
        return int(row[0]) if row else 0

    @offload_db
    def count_xui_trial_claims(self) -> int:
        row = self._conn.execute(
            "SELECT COUNT(*) FROM xui_trial_claims WHERE status = 'CLAIMED'"
        ).fetchone()
        return int(row[0]) if row else 0

    @offload_db
    def reserve_xui_trial_atomic(
        self,
        user_id: int,
        product_id: int = 0,
        *,
        max_trials: int = 0,
        stale_pending_seconds: int = 120,
    ) -> dict[str, Any]:
        """Atomically lock (user_id, product_id) for a 3x-ui free trial.

        - Blocks cross-product concurrent clicks (only 1 PENDING per user_id at a time).
        - Enforces 1 claim per (user_id, product_id) permanently.
        - Enforces optional max_trials lifetime cap per user_id.
        - Returns any active unrevoked prior claims for Auto-Revoke on 3x-ui.
        """
        uid = int(user_id)
        pid = max(0, int(product_id or 0))
        if uid <= 0:
            return {"ok": False, "error": "invalid_user"}
        cur = self._conn.cursor()
        try:
            if self._conn.in_transaction:
                self._conn.rollback()
            cur.execute("BEGIN IMMEDIATE")
            u_row = cur.execute(
                "SELECT is_banned FROM users WHERE user_id = ?", (uid,)
            ).fetchone()
            if u_row and int(u_row["is_banned"] or 0) == 1:
                self._conn.rollback()
                return {"ok": False, "error": "banned"}

            now = _utc_now_ts()

            # 1) Block ANY concurrent PENDING claim for this user (even across different products)
            pend_rows = cur.execute(
                "SELECT * FROM xui_trial_claims WHERE user_id = ? AND status = 'PENDING'",
                (uid,),
            ).fetchall()
            for pr in pend_rows:
                age = now - int(pr["claimed_at"] or 0)
                if age < max(15, int(stale_pending_seconds)) or str(pr["client_uuid"] or "").strip():
                    self._conn.rollback()
                    return {"ok": False, "error": "in_progress"}
                cur.execute(
                    "DELETE FROM xui_trial_claims WHERE user_id = ? AND product_id = ? AND status = 'PENDING'",
                    (uid, int(pr["product_id"])),
                )

            # 2) Permanent 1-per-(user_id, product_id) lock
            existing = cur.execute(
                "SELECT * FROM xui_trial_claims WHERE user_id = ? AND product_id = ?",
                (uid, pid),
            ).fetchone()
            if existing is not None:
                self._conn.rollback()
                return {"ok": False, "error": "already_claimed", "claim": dict(existing)}

            # 3) Optional lifetime Max Trials cap per user
            claimed_rows = cur.execute(
                "SELECT * FROM xui_trial_claims WHERE user_id = ? AND status = 'CLAIMED'",
                (uid,),
            ).fetchall()
            if int(max_trials or 0) > 0 and len(claimed_rows) >= int(max_trials):
                self._conn.rollback()
                return {
                    "ok": False,
                    "error": "max_reached",
                    "claimed_count": len(claimed_rows),
                    "max_trials": int(max_trials),
                }

            # 4) Collect active unrevoked prior trials for Auto-Revoke (1 active trial at a time)
            revoke_targets: list[dict[str, Any]] = []
            for cr in claimed_rows:
                if int(cr["revoked_at"] or 0) > 0:
                    continue
                if not str(cr["client_email"] or "").strip():
                    continue
                exp_ts = int(cr["expiry_ts"] or 0)
                if exp_ts == 0 or exp_ts > now:
                    revoke_targets.append(dict(cr))

            cur.execute(
                "INSERT INTO xui_trial_claims (user_id, product_id, status, claimed_at, revoked_at) "
                "VALUES (?, ?, 'PENDING', ?, 0)",
                (uid, pid, now),
            )
            self._conn.commit()
            return {"ok": True, "revoke_targets": revoke_targets}
        except Exception:
            if self._conn.in_transaction:
                self._conn.rollback()
            raise

    @offload_db
    def mark_xui_trial_revoked(self, user_id: int, product_id: int) -> None:
        self._conn.execute(
            "UPDATE xui_trial_claims SET revoked_at = ? WHERE user_id = ? AND product_id = ?",
            (_utc_now_ts(), int(user_id), int(product_id)),
        )
        self._conn.commit()

    @offload_db
    def finalize_xui_trial_claim(
        self,
        user_id: int,
        *,
        product_id: int = 0,
        client_email: str,
        client_uuid: str,
        inbound_id: int,
        protocol: str,
        gb_limit: float,
        hours_limit: int,
        uri: str,
        expiry_ts: int,
    ) -> None:
        now = _utc_now_ts()
        self._conn.execute(
            """
            UPDATE xui_trial_claims
            SET status = 'CLAIMED',
                client_email = ?,
                client_uuid = ?,
                inbound_id = ?,
                protocol = ?,
                gb_limit = ?,
                hours_limit = ?,
                uri = ?,
                expiry_ts = ?,
                claimed_at = ?,
                revoked_at = 0
            WHERE user_id = ? AND product_id = ?
            """,
            (
                str(client_email),
                str(client_uuid),
                int(inbound_id),
                str(protocol),
                float(gb_limit),
                int(hours_limit),
                str(uri),
                int(expiry_ts),
                now,
                int(user_id),
                max(0, int(product_id or 0)),
            ),
        )
        self._conn.commit()

    @offload_db
    def release_xui_trial_pending(self, user_id: int, product_id: int = 0) -> None:
        self._conn.execute(
            "DELETE FROM xui_trial_claims WHERE user_id = ? AND product_id = ? AND status = 'PENDING'",
            (int(user_id), max(0, int(product_id or 0))),
        )
        self._conn.commit()

    @offload_db
    def set_setting(self, key: str, value: str) -> None:
        self._conn.execute(
            "INSERT INTO bot_settings (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )
        self._conn.commit()

    @offload_db
    def record_sent_qr(self, unique_id: str, stock_id: int) -> None:
        if not unique_id:
            return
        self._conn.execute(
            "INSERT OR IGNORE INTO qr_sent (unique_id, stock_id, created_at) VALUES (?, ?, ?)",
            (unique_id, stock_id, _utc_now_ts()),
        )
        self._conn.commit()

    # ---------------------- Single eSIM management ----------------------

    _ITEM_SELECT = """
        SELECT q.*, p.name_en AS product_name, o.order_code AS order_code,
               o.user_id AS order_user_id, o.qr_stock_id AS order_current_stock_id
        FROM qr_stock q
        JOIN products p ON p.id = q.product_id
        LEFT JOIN orders o ON o.id = q.order_id
    """

    @staticmethod
    def _stock_kind_clause(kind: str) -> str:
        if kind == "d":
            return "q.disabled = 1"
        if kind == "s":
            return "q.status = 'SOLD' AND q.disabled = 0"
        if kind == "r":
            return "q.status = 'AVAILABLE' AND q.disabled = 0 AND q.reserve_for_redeem = 1"
        return (
            "q.status = 'AVAILABLE' AND q.disabled = 0 AND q.reserve_for_redeem = 0 "
            "AND (q.expires_at IS NULL OR q.expires_at > CAST(strftime('%s','now') AS INTEGER))"
        )

    @offload_db
    def stock_counts(self, product_id: int) -> dict[str, int]:
        now = _utc_now_ts()
        row = self._conn.execute(
            """
            SELECT
              SUM(CASE WHEN status = 'AVAILABLE' AND disabled = 0 AND reserve_for_redeem = 0 AND (expires_at IS NULL OR expires_at > ?) THEN 1 ELSE 0 END) AS avail,
              SUM(CASE WHEN disabled = 1 THEN 1 ELSE 0 END) AS dis,
              SUM(CASE WHEN status = 'AVAILABLE' AND disabled = 0 AND reserve_for_redeem = 1
                       THEN 1 ELSE 0 END) AS res,
              SUM(CASE WHEN status = 'SOLD' AND disabled = 0 THEN 1 ELSE 0 END) AS sold
            FROM qr_stock WHERE product_id = ?
            """,
            (now, product_id),
        ).fetchone()
        return {
            "avail": int(row["avail"] or 0),
            "disabled": int(row["dis"] or 0),
            "reserved": int(row["res"] or 0),
            "sold": int(row["sold"] or 0),
        }

    @offload_db
    def list_stock_items(
        self, product_id: int, kind: str, offset: int = 0, limit: int = 8
    ) -> tuple[list[dict[str, Any]], int]:
        clause = self._stock_kind_clause(kind)
        total = self._conn.execute(
            f"SELECT COUNT(*) FROM qr_stock q WHERE q.product_id = ? AND {clause}",
            (product_id,),
        ).fetchone()[0]
        rows = self._conn.execute(
            f"{self._ITEM_SELECT} WHERE q.product_id = ? AND {clause} ORDER BY q.id DESC LIMIT ? OFFSET ?",
            (product_id, limit, max(0, offset)),
        ).fetchall()
        return [dict(r) for r in rows], int(total)

    @offload_db
    def search_stock(self, term: str, limit: int = 15) -> list[dict[str, Any]]:
        """Find eSIMs by code text, caption, id, order code or customer user id."""
        term = term.strip()
        if term.startswith("photo:"):
            uid = term[6:].strip()
            if not uid:
                return []
            rows = self._conn.execute(
                f"{self._ITEM_SELECT} WHERE q.photo_unique_id = ? "
                "OR q.id IN (SELECT stock_id FROM qr_sent WHERE unique_id = ?) "
                "ORDER BY q.id DESC LIMIT ?",
                (uid, uid, limit),
            ).fetchall()
            return [dict(r) for r in rows]
        term = term.lstrip("#").strip()
        if not term or len(term) > 300:
            return []
        like = "%" + term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        clauses = [
            "q.qr_text LIKE ? ESCAPE '\\'",
            "q.caption LIKE ? ESCAPE '\\'",
            "q.activation_code LIKE ? ESCAPE '\\'",
            "q.admin_note LIKE ? ESCAPE '\\'",
            "q.doc_file_name LIKE ? ESCAPE '\\'",
            "o.order_code LIKE ? ESCAPE '\\'",
        ]
        params: list[Any] = [like, like, like, like, like, like]
        code_norm = normalize_code(term)
        if code_norm:
            clauses.append("q.redeem_code_hash = ?")
            params.append(self.redeem.hash_code(code_norm))
        if term.isdigit():
            clauses.append("q.id = ?")
            params.append(int(term))
            clauses.append("o.user_id = ?")
            params.append(int(term))
        params.append(limit)
        rows = self._conn.execute(
            f"{self._ITEM_SELECT} WHERE ({' OR '.join(clauses)}) ORDER BY q.id DESC LIMIT ?",
            params,
        ).fetchall()
        return [dict(r) for r in rows]

    @offload_db
    def get_stock_item_detail(self, item_id: int) -> dict[str, Any] | None:
        row = self._conn.execute(f"{self._ITEM_SELECT} WHERE q.id = ?", (item_id,)).fetchone()
        return dict(row) if row else None

    @offload_db
    def set_stock_field(self, item_id: int, field: str, value: str | None) -> bool:
        """Set the customer-visible activation code or the admin-only note. Empty value clears it."""
        if field not in ("activation_code", "admin_note"):
            raise ValueError("bad field")
        limit = MAX_ACT_LEN if field == "activation_code" else MAX_NOTE_LEN
        value = (value or "").strip()[:limit] or None
        cur = self._conn.execute(f"UPDATE qr_stock SET {field} = ? WHERE id = ?", (value, item_id))
        self._conn.commit()
        return cur.rowcount > 0

    @offload_db
    def delete_stock_item(self, item_id: int) -> bool:
        """Delete ONE unsold, ungifted eSIM. Sold/gifted items are protected."""
        cur = self._conn.execute(
            "DELETE FROM qr_stock WHERE id = ? AND status = 'AVAILABLE' AND welcome_gifted_to IS NULL AND gift_order_id IS NULL", (item_id,)
        )
        self._conn.commit()
        return cur.rowcount > 0

    @offload_db
    def set_stock_disabled(self, item_id: int, disabled: bool) -> bool:
        """Disable = keep the unsold row (so the same code can never be re-uploaded) but never sell it."""
        cur = self._conn.execute(
            "UPDATE qr_stock SET disabled = ?, disabled_at = ? WHERE id = ? AND status = 'AVAILABLE'",
            (1 if disabled else 0, _utc_now_ts() if disabled else None, item_id),
        )
        self._conn.commit()
        return cur.rowcount > 0

    @offload_db
    def count_order_replacements(self, order_id: int) -> int:
        row = self._conn.execute(
            "SELECT COUNT(*) FROM qr_stock WHERE order_id = ? AND disabled = 1",
            (int(order_id),),
        ).fetchone()
        return int(row[0] or 0) if row else 0

    @offload_db
    def replace_order_stock(self, order_id: int, old_item_id: int | None = None) -> dict[str, Any] | None:
        """Swap any faulty SOLD item on a PAID order (supports bulk qty >= 1) for a fresh one."""
        cur = self._conn.cursor()
        try:
            if self._conn.in_transaction:
                logger.warning("Rolling back dangling SQLite transaction before BEGIN IMMEDIATE")
                self._conn.rollback()
            cur.execute("BEGIN IMMEDIATE")
            order = cur.execute(
                "SELECT * FROM orders WHERE id = ? AND status = 'PAID' AND qr_stock_id IS NOT NULL",
                (order_id,),
            ).fetchone()
            if not order:
                self._conn.rollback()
                return None
            target_old_id = int(old_item_id) if old_item_id is not None else int(order["qr_stock_id"])
            old_row = cur.execute(
                "SELECT id FROM qr_stock WHERE id = ? AND order_id = ? AND status = 'SOLD' AND disabled = 0",
                (target_old_id, order_id),
            ).fetchone()
            if not old_row:
                self._conn.rollback()
                return None
            new = cur.execute(
                """
                SELECT * FROM qr_stock
                WHERE product_id = ? AND status = 'AVAILABLE' AND disabled = 0 AND reserve_for_redeem = 0 AND (expires_at IS NULL OR expires_at > CAST(strftime('%s','now') AS INTEGER)) AND id != ?
                ORDER BY id ASC LIMIT 1
                """,
                (order["product_id"], target_old_id),
            ).fetchone()
            if not new:
                self._conn.rollback()
                return {"error": "no_stock"}
            now = _utc_now_ts()
            cur.execute(
                "UPDATE qr_stock SET disabled = 1, disabled_at = ? WHERE id = ?",
                (now, target_old_id),
            )
            cur.execute(
                "UPDATE qr_stock SET status = 'SOLD', order_id = ?, sold_at = ? WHERE id = ?",
                (order_id, now, new["id"]),
            )
            if target_old_id == int(order["qr_stock_id"]):
                cur.execute(
                    "UPDATE orders SET qr_stock_id = ?, delivered_at = NULL, delivery_attempts = 0 WHERE id = ?",
                    (new["id"], order_id),
                )
            else:
                cur.execute(
                    "UPDATE orders SET delivered_at = NULL, delivery_attempts = 0 WHERE id = ?",
                    (order_id,),
                )
            remaining = cur.execute(
                "SELECT COUNT(*) FROM qr_stock WHERE product_id = ? AND status = 'AVAILABLE' AND disabled = 0 AND reserve_for_redeem = 0 AND (expires_at IS NULL OR expires_at > CAST(strftime('%s','now') AS INTEGER))",
                (order["product_id"],),
            ).fetchone()[0]
            updated = dict(cur.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone())
            self._conn.commit()
            return {
                "order": updated,
                "qr_item": dict(new),
                "old_id": target_old_id,
                "remaining_stock": int(remaining),
            }
        except Exception:
            self._conn.rollback()
            raise

    # ---------------------- Orders ----------------------

    @offload_db
    def create_order(
        self,
        user_id: int,
        chat_id: int,
        product_id: int,
        payment_method: str,
        expire_minutes: int,
        lang: str = "en",
        grace_minutes: int = 120,
        payer_binance_id: str | None = None,
        max_unpaid: int = 5,
        unpaid_window_minutes: int = 30,
        default_tzs_rate: int = 2700,
        max_awaiting: int = 2,
        coupon_code: str | None = None,
        quantity: int = 1,
        is_gift: bool = False,
        renew_target_order_id: int | None = None,
    ) -> dict[str, Any] | None:
        """Create a PENDING order at the EXACT package price (no unique decimals).

        SELCOM_LIPA orders are priced in TZS (expected_amount_tzs); their USDT price is kept only for
        reference and they never add USDT units to the revenue report.

        Returns None when the product is gone / out of stock. Raises OrderLimitReached when the user
        already has `max_unpaid` unpaid orders inside the window. The result carries `superseded`: the
        user's earlier PENDING orders that were cancelled (so their payment messages can be closed)."""
        cur = self._conn.cursor()
        try:
            if self._conn.in_transaction:
                logger.warning("Rolling back dangling SQLite transaction before BEGIN IMMEDIATE")
                self._conn.rollback()
            cur.execute("BEGIN IMMEDIATE")
            prod = cur.execute(
                "SELECT * FROM products WHERE id = ? AND is_active = 1 AND is_deleted = 0 "
                "AND COALESCE(approval_status, 'APPROVED') = 'APPROVED' "
                "AND (vendor_id IS NULL OR EXISTS (SELECT 1 FROM vendors v WHERE v.id = products.vendor_id AND v.status = 'ACTIVE'))",
                (product_id,),
            ).fetchone()
            if not prod:
                self._conn.rollback()
                return None
            if payment_method not in (SELCOM, "DALIPAY") and "local_price_only" in prod.keys() and int(prod["local_price_only"] or 0) == 1:
                self._conn.rollback()
                return None
            p_rule = str((prod["allowed_country_prefixes"] if "allowed_country_prefixes" in prod.keys() else "") or "").strip()
            if p_rule:
                from app.country_lock import phone_matches_prefixes
                vp_row = cur.execute("SELECT verified_phone FROM users WHERE user_id = ?", (int(user_id),)).fetchone()
                vphone = str((vp_row["verified_phone"] if vp_row else "") or "").strip()
                if not vphone or not phone_matches_prefixes(vphone, p_rule):
                    self._conn.rollback()
                    return None

            p_type_c = str(prod["product_type"] if "product_type" in prod.keys() else "ESIM").upper()
            is_manual_prod = p_type_c == "MANUAL"
            if renew_target_order_id is not None and not self._validate_renew_target_unlocked(
                cur, int(user_id), int(product_id), p_type_c, int(renew_target_order_id)
            ):
                self._conn.rollback()
                return None
            is_xui_prod = p_type_c == "XUI" or (renew_target_order_id is not None and p_type_c in ("XUI", "XUI_FILE"))
            now_ord = _utc_now_ts()
            avail_stock = 999 if (is_manual_prod or is_xui_prod) else cur.execute(
                "SELECT COUNT(*) FROM qr_stock WHERE product_id = ? AND status = 'AVAILABLE' "
                "AND disabled = 0 AND reserve_for_redeem = 0 AND (expires_at IS NULL OR expires_at > ?)",
                (product_id, now_ord),
            ).fetchone()[0]
            qty = max(1, min(10, int(quantity)))
            if avail_stock < qty:
                self._conn.rollback()
                return None

            now = _utc_now_ts()
            is_manual = payment_method == SELCOM
            is_tzs = payment_method in (SELCOM, "DALIPAY")
            if is_manual:
                awaiting_o = cur.execute(
                    "SELECT COUNT(*) FROM orders WHERE user_id = ? AND status = 'AWAITING_APPROVAL'",
                    (user_id,),
                ).fetchone()[0]
                awaiting_t = cur.execute(
                    "SELECT COUNT(*) FROM wallet_topups WHERE user_id = ? AND status = 'AWAITING_APPROVAL'",
                    (user_id,),
                ).fetchone()[0]
                if (awaiting_o + awaiting_t) >= max_awaiting:
                    raise ManualApprovalLimit(f"{awaiting_o + awaiting_t} manual approvals already waiting")
            unpaid = cur.execute(
                """
                SELECT COUNT(*) FROM orders
                WHERE user_id = ? AND created_at > ? AND payment_method != 'REDEEM'
                  AND status IN ('EXPIRED', 'REJECTED')
                """,
                (user_id, now - unpaid_window_minutes * 60),
            ).fetchone()[0]
            if unpaid >= max_unpaid:
                raise OrderLimitReached(f"{unpaid} unpaid orders in {unpaid_window_minutes} min")
            cancelled_recent = cur.execute(
                """
                SELECT COUNT(*) FROM orders
                WHERE user_id = ? AND created_at > ? AND payment_method != 'REDEEM'
                  AND status = 'CANCELLED'
                """,
                (user_id, now - unpaid_window_minutes * 60),
            ).fetchone()[0]
            if (unpaid + cancelled_recent) >= max(max_unpaid + 3, max_unpaid * 2):
                raise OrderLimitReached(f"{unpaid + cancelled_recent} unpaid/cancelled orders in {unpaid_window_minutes} min")

            # An older still-open order of the same user is replaced (unless a TxID or active Dalipay push is attached)
            superseded = [
                dict(r)
                for r in cur.execute(
                    "SELECT * FROM orders WHERE user_id = ? AND status = 'PENDING' AND submitted_tx_id IS NULL "
                    "AND NOT (payment_method = 'DALIPAY' AND COALESCE(dalipay_uuid, '') != '' "
                    "AND LOWER(COALESCE(dalipay_status, '')) IN ('processing', 'pending', 'initiated', 'queued'))",
                    (user_id,),
                ).fetchall()
            ]
            if superseded:
                cur.execute(
                    "UPDATE orders SET status = 'CANCELLED' "
                    "WHERE user_id = ? AND status = 'PENDING' AND submitted_tx_id IS NULL "
                    "AND NOT (payment_method = 'DALIPAY' AND COALESCE(dalipay_uuid, '') != '' "
                    "AND LOWER(COALESCE(dalipay_status, '')) IN ('processing', 'pending', 'initiated', 'queued'))",
                    (user_id,),
                )

            is_vendor_prod = bool("vendor_id" in prod.keys() and prod["vendor_id"] is not None)
            u_row = cur.execute("SELECT reseller_discount_pct FROM users WHERE user_id = ?", (user_id,)).fetchone()
            vip_pct = 0 if is_vendor_prod else max(0, min(80, int(u_row["reseller_discount_pct"]) if u_row else 0))
            p_cat = prod["category"] if "category" in prod.keys() else "Global"
            fl_pct = 0 if is_vendor_prod else self._get_active_flash_pct_unlocked(int(prod["id"]), p_cat)
            b_tiers = [] if is_vendor_prod else self._get_bundle_tiers_unlocked()
            pr_res = resolve_qty_pricing(
                prod["price_usdt"], qty, vip_pct=vip_pct, bundle_tiers=b_tiers, flash_pct=fl_pct
            )
            vip_pct = pr_res.effective_pct
            vip_mult = pr_res.multiplier
            subtotal_price = pr_res.subtotal_usdt
            final_price = subtotal_price
            applied_code: str | None = None
            discount_usdt: str | None = None
            cp_row = None
            if coupon_code:
                cp_row = cur.execute("SELECT * FROM coupons WHERE code = ?", (coupon_code.strip().upper(),)).fetchone()
                cp_vid_c = cp_row["vendor_id"] if (cp_row and "vendor_id" in cp_row.keys()) else None
                prod_vid_c = prod["vendor_id"] if "vendor_id" in prod.keys() else None
                cp_scope_ok_c = (cp_vid_c is None and prod_vid_c is None) or (
                    cp_vid_c is not None and prod_vid_c is not None and int(cp_vid_c) == int(prod_vid_c)
                )
                if not cp_row or not cp_scope_ok_c:
                    raise CouponInvalidError("Promo code is not valid for this product")
                pending_cp = 0
                already_used_cp = False
                if cp_row:
                    already_used_cp = bool(
                        cur.execute(
                            "SELECT 1 FROM coupon_redemptions WHERE coupon_code = ? AND user_id = ? LIMIT 1",
                            (cp_row["code"], int(user_id)),
                        ).fetchone()
                        or cur.execute(
                            "SELECT 1 FROM orders WHERE coupon_code = ? AND user_id = ? AND status IN ('PENDING', 'AWAITING_APPROVAL') LIMIT 1",
                            (cp_row["code"], int(user_id)),
                        ).fetchone()
                    )
                    if int(cp_row["max_uses"]) > 0:
                        pending_cp = int(
                            cur.execute(
                                "SELECT COUNT(*) FROM orders WHERE coupon_code = ? AND status IN ('PENDING', 'AWAITING_APPROVAL')",
                                (cp_row["code"],),
                            ).fetchone()[0]
                        )
                cp_country_ok = True
                if cp_row:
                    c_rule = str((cp_row["allowed_country_prefixes"] if "allowed_country_prefixes" in cp_row.keys() else "") or "").strip()
                    if c_rule:
                        from app.country_lock import phone_matches_prefixes
                        vp_row = cur.execute("SELECT verified_phone FROM users WHERE user_id = ?", (int(user_id),)).fetchone()
                        vphone = str((vp_row["verified_phone"] if vp_row else "") or "").strip()
                        cp_country_ok = bool(vphone and phone_matches_prefixes(vphone, c_rule))
                if (
                    cp_row
                    and cp_row["active"]
                    and cp_country_ok
                    and not already_used_cp
                    and (not cp_row["expires_at"] or int(cp_row["expires_at"]) > now)
                    and (int(cp_row["max_uses"]) == 0 or int(cp_row["used_count"]) + pending_cp < int(cp_row["max_uses"]))
                ):
                    final_price, disc = self._calc_coupon_discount(subtotal_price, cp_row)
                    applied_code = cp_row["code"]
                    discount_usdt = f"{disc:.2f}"
                else:
                    raise CouponInvalidError("Promo code is invalid, expired, exhausted, or already used")

            expected_amount = f"{final_price:.2f}"
            expires_at = now + (expire_minutes * 60)
            amount_tzs: int | None = None
            if is_tzs:
                rate_row = cur.execute("SELECT value FROM bot_settings WHERE key = 'usdt_tzs_rate'").fetchone()
                try:
                    rate = int(rate_row["value"]) if rate_row else int(default_tzs_rate)
                except (TypeError, ValueError):
                    rate = int(default_tzs_rate)
                ov_row = cur.execute(
                    "SELECT value FROM bot_settings WHERE key = ?", (f"tzs_price:{product_id}",)
                ).fetchone()
                try:
                    override = int(ov_row["value"]) if ov_row else None
                except (TypeError, ValueError):
                    override = None
                if override:
                    raw_tzs = Decimal(override) * Decimal(qty)
                    if vip_pct > 0:
                        raw_tzs = raw_tzs * vip_mult
                    if cp_row:
                        if cp_row["discount_type"] == "PERCENT":
                            raw_tzs = raw_tzs * (Decimal("100") - Decimal(str(cp_row["value"]))) / Decimal("100")
                        else:
                            raw_tzs = raw_tzs - (Decimal(discount_usdt or "0") * Decimal(rate))
                    amount_tzs = compute_tzs_amount(max(Decimal("100"), raw_tzs), 1, None)
                else:
                    amount_tzs = compute_tzs_amount(final_price, rate, None)
            snap_name = prod["name_sw"] if lang == "sw" else prod["name_en"]
            if qty > 1:
                snap_name = f"{snap_name} (x{qty})"

            order_id: int | None = None
            for attempt in range(5):
                order_code = f"ES{datetime.now(timezone.utc).strftime('%y%m%d')}-{secrets.token_hex(3).upper()}"
                try:
                    cur.execute(
                        """
                        INSERT INTO orders (
                            order_code, user_id, product_id, product_name_snapshot,
                            base_price_usdt, expected_amount, expected_amount_units, payment_method, status,
                            chat_id, created_at, expires_at, payer_binance_id, currency, expected_amount_tzs,
                            coupon_code, discount_usdt, quantity
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'PENDING', ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            order_code, user_id, product_id, snap_name, prod["price_usdt"], expected_amount,
                            0 if is_tzs else _units(expected_amount), payment_method, chat_id, now,
                            expires_at, payer_binance_id, "TZS" if is_tzs else "USDT", amount_tzs,
                            applied_code, discount_usdt, qty,
                        ),
                    )
                    order_id = int(cur.lastrowid)
                    break
                except sqlite3.IntegrityError:
                    if attempt == 4:
                        self._conn.rollback()
                        raise
            _sc_row = cur.execute("SELECT source_channel FROM users WHERE user_id = ?", (int(user_id),)).fetchone()
            if _sc_row and _sc_row["source_channel"] and order_id is not None:
                cur.execute("UPDATE orders SET source_channel = ? WHERE id = ?", (_sc_row["source_channel"], order_id))
            if renew_target_order_id is not None and order_id is not None:
                cur.execute("UPDATE orders SET renew_target_order_id = ? WHERE id = ?", (int(renew_target_order_id), order_id))
            if is_gift and not is_manual_prod and not is_xui_prod and order_id is not None:
                cur.execute("UPDATE orders SET is_gift = 1 WHERE id = ?", (order_id,))
            self._conn.commit()
            row = dict(cur.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone())
            row["superseded"] = superseded
            return row
        except Exception:
            self._conn.rollback()
            raise

    @offload_db
    def set_order_payment_message_id(self, order_id: int, message_id: int) -> None:
        self._conn.execute(
            "UPDATE orders SET payment_message_id = ? WHERE id = ?",
            (message_id, order_id),
        )
        self._conn.commit()

    @offload_db
    def get_order(self, order_id: int) -> dict[str, Any] | None:
        row = self._conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
        return dict(row) if row else None

    @offload_db
    def save_order_ssh_user(self, order_id: int, ssh_username: str) -> None:
        self._conn.execute(
            "UPDATE orders SET ssh_username = ? WHERE id = ?",
            ((ssh_username or "").strip()[:120] or None, int(order_id)),
        )
        self._conn.commit()

    @offload_db
    def clear_product_stock(self, product_id: int) -> int:
        """Delete all sellable AVAILABLE stock/files for a product while preserving SOLD, gifted, reserved & disabled items."""
        cur = self._conn.execute(
            "DELETE FROM qr_stock WHERE product_id = ? AND status = 'AVAILABLE' "
            "AND disabled = 0 AND reserve_for_redeem = 0 "
            "AND gift_order_id IS NULL AND welcome_gifted_to IS NULL",
            (int(product_id),),
        )
        self._conn.commit()
        return int(cur.rowcount or 0)

    @staticmethod
    def _validate_renew_target_unlocked(
        cur: sqlite3.Cursor,
        user_id: int,
        product_id: int,
        product_type: str,
        renew_target_order_id: int,
    ) -> bool:
        if str(product_type or "").upper() not in ("XUI", "XUI_FILE"):
            return False
        if int(renew_target_order_id) <= 0:
            return False
        prow = cur.execute(
            "SELECT user_id, product_id, status, refunded_at, xui_client_uuid FROM orders WHERE id = ?",
            (int(renew_target_order_id),),
        ).fetchone()
        if not prow:
            return False
        if int(prow["user_id"] or 0) != int(user_id):
            return False
        if int(prow["product_id"] or 0) != int(product_id):
            return False
        if str(prow["status"] or "").upper() != "PAID":
            return False
        if prow["refunded_at"]:
            return False
        if not str(prow["xui_client_uuid"] or "").strip():
            return False
        return True

    @offload_db
    def refund_order_atomic(
        self,
        order_id: int,
        *,
        mode: str = "wallet",
        admin_id: int = 0,
        amount_usdt: str | Decimal | None = None,
    ) -> dict[str, Any]:
        """Atomically refund a PAID order to customer wallet or record manual refund (prevents double refund)."""
        m = (mode or "wallet").strip().lower()
        if m not in ("wallet", "manual"):
            return {"ok": False, "error": "invalid_mode"}
        cur = self._conn.cursor()
        try:
            if self._conn.in_transaction:
                self._conn.rollback()
            cur.execute("BEGIN IMMEDIATE")
            row = cur.execute("SELECT * FROM orders WHERE id = ?", (int(order_id),)).fetchone()
            if not row:
                self._conn.rollback()
                return {"ok": False, "error": "not_found"}
            if str(row["status"] or "").upper() != "PAID":
                self._conn.rollback()
                return {"ok": False, "error": "not_paid"}
            if str(row["payment_method"] or "").upper() == "REDEEM":
                self._conn.rollback()
                return {"ok": False, "error": "cannot_refund_redeem"}
            if row["refunded_at"]:
                self._conn.rollback()
                return {"ok": False, "error": "already_refunded"}

            max_amt = Decimal(str(row["expected_amount"] or "0")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            if max_amt <= 0 and "expected_amount_tzs" in row.keys() and int(row["expected_amount_tzs"] or 0) > 0:
                rate_row = cur.execute("SELECT value FROM bot_settings WHERE key = 'usdt_tzs_rate'").fetchone()
                try:
                    rate_val = Decimal(str(rate_row["value"])) if (rate_row and rate_row["value"]) else Decimal(os.getenv("USDT_TO_TZS_RATE", "2700") or "2700")
                except Exception:
                    rate_val = Decimal("2700")
                if rate_val > 0:
                    max_amt = (Decimal(str(row["expected_amount_tzs"])) / rate_val).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            if amount_usdt is not None:
                try:
                    cand = Decimal(str(amount_usdt))
                except Exception:
                    self._conn.rollback()
                    return {"ok": False, "error": "invalid_amount"}
                if not cand.is_finite() or cand < 0:
                    self._conn.rollback()
                    return {"ok": False, "error": "invalid_amount"}
                amt = cand.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                if amt <= 0:
                    amt = max_amt
                elif max_amt > 0 and amt > max_amt:
                    self._conn.rollback()
                    return {"ok": False, "error": "amount_exceeds_order"}
            else:
                amt = max_amt
            if not amt.is_finite() or amt <= 0:
                self._conn.rollback()
                return {"ok": False, "error": "zero_amount"}

            now = _utc_now_ts()
            new_bal_str = None
            uid = int(row["user_id"])
            if m == "wallet":
                u = cur.execute("SELECT wallet_units FROM users WHERE user_id = ?", (uid,)).fetchone()
                if not u:
                    cur.execute(
                        "INSERT INTO users (user_id, username, full_name, lang, created_at, updated_at) "
                        "VALUES (?, '', '', 'sw', ?, ?)",
                        (uid, now, now),
                    )
                    cur_units = 0
                else:
                    cur_units = int(u["wallet_units"] or 0)
                delta_units = _units(amt)
                cb_claw_units = 0
                if "cashback_credited" in row.keys() and int(row["cashback_credited"] or 0) == 1:
                    cb_row = cur.execute(
                        "SELECT amount_units FROM wallet_transactions WHERE user_id = ? AND tx_type = 'CASHBACK' AND reference LIKE ? ORDER BY id DESC LIMIT 1",
                        (uid, f"%#{row['order_code']}%"),
                    ).fetchone()
                    if cb_row and int(cb_row["amount_units"] or 0) > 0:
                        cb_claw_units = min(delta_units, int(cb_row["amount_units"]))
                net_delta = delta_units - cb_claw_units
                new_units = cur_units + net_delta
                cur.execute(
                    "UPDATE users SET wallet_units = ?, updated_at = ? WHERE user_id = ?",
                    (new_units, now, uid),
                )
                cur.execute(
                    "INSERT INTO wallet_transactions (user_id, amount_units, tx_type, reference, created_at) "
                    "VALUES (?, ?, 'REFUND', ?, ?)",
                    (uid, delta_units, f"Refund #{row['order_code']}", now),
                )
                if cb_claw_units > 0:
                    cur.execute(
                        "INSERT INTO wallet_transactions (user_id, amount_units, tx_type, reference, created_at) "
                        "VALUES (?, ?, 'CASHBACK_CLAWBACK', ?, ?)",
                        (uid, -cb_claw_units, f"Refund Clawback #{row['order_code']}", now),
                    )
                new_bal_str = f"{(Decimal(new_units) / Decimal('10000')).quantize(Decimal('0.01'), rounding=ROUND_DOWN):.2f}"

            if "referral_credited" in row.keys() and int(row["referral_credited"] or 0) == 1:
                ref_tx = cur.execute(
                    "SELECT user_id, amount_units FROM wallet_transactions WHERE tx_type = 'REFERRAL' AND reference LIKE ? ORDER BY id DESC LIMIT 1",
                    (f"Order #{row['order_code']}%",),
                ).fetchone()
                if ref_tx and int(ref_tx["amount_units"] or 0) > 0:
                    ref_uid = int(ref_tx["user_id"])
                    ref_u = cur.execute("SELECT wallet_units FROM users WHERE user_id = ?", (ref_uid,)).fetchone()
                    ref_deduct = min(int(ref_u["wallet_units"] or 0) if ref_u else 0, int(ref_tx["amount_units"]))
                    if ref_deduct > 0:
                        cur.execute(
                            "UPDATE users SET wallet_units = MAX(0, wallet_units - ?), "
                            "referral_earned_units = MAX(0, referral_earned_units - ?), updated_at = ? WHERE user_id = ?",
                            (ref_deduct, ref_deduct, now, ref_uid),
                        )
                        cur.execute(
                            "INSERT INTO wallet_transactions (user_id, amount_units, tx_type, reference, created_at) "
                            "VALUES (?, ?, 'REFERRAL_CLAWBACK', ?, ?)",
                            (ref_uid, -ref_deduct, f"Refund Clawback #{row['order_code']}", now),
                        )

            # Claw back vendor credit / freeze escrow so refunded orders cannot double-pay vendors
            row_keys = set(row.keys())
            vid_rf = row["vendor_id"] if "vendor_id" in row_keys else None
            if vid_rf and "vendor_credited" in row_keys and int(row["vendor_credited"] or 0) == 1:
                vnet_u = max(0, int(row["vendor_net_units"] or 0))
                esc_st = int(row["escrow_released"] or 0) if "escrow_released" in row_keys else 0
                if esc_st in (0, 2) and vnet_u > 0:
                    cur.execute(
                        "UPDATE vendors SET pending_units = MAX(0, pending_units - ?), "
                        "total_earned_units = MAX(0, total_earned_units - ?), "
                        "total_sales_count = MAX(0, total_sales_count - 1) WHERE id = ?",
                        (vnet_u, vnet_u, int(vid_rf)),
                    )
                elif esc_st == 1 and vnet_u > 0:
                    cur.execute(
                        "UPDATE vendors SET balance_units = MAX(0, balance_units - ?), "
                        "total_earned_units = MAX(0, total_earned_units - ?), "
                        "total_sales_count = MAX(0, total_sales_count - 1) WHERE id = ?",
                        (vnet_u, vnet_u, int(vid_rf)),
                    )

            esc_set_sql = ", escrow_released = 3" if "escrow_released" in row_keys else ""
            cur.execute(
                f"""
                UPDATE orders
                SET refunded_at = ?, refund_amount_usdt = ?, refund_method = ?, refunded_by = ?{esc_set_sql}
                WHERE id = ?
                """,
                (now, f"{amt:.2f}", m.upper(), int(admin_id), int(order_id)),
            )
            self._conn.commit()
            updated = cur.execute("SELECT * FROM orders WHERE id = ?", (int(order_id),)).fetchone()
            return {
                "ok": True,
                "order": dict(updated),
                "amount_usdt": f"{amt:.2f}",
                "mode": m,
                "new_balance_usdt": new_bal_str,
            }
        except Exception:
            if self._conn.in_transaction:
                self._conn.rollback()
            raise

    @offload_db
    def create_replacement_order_atomic(
        self,
        orig_order_id: int,
        new_product_id: int,
        *,
        admin_id: int = 0,
    ) -> dict[str, Any]:
        """Atomically create a $0.00 PAID replacement order (same or different product) & reserve stock."""
        import secrets as _rpl_sec
        cur = self._conn.cursor()
        try:
            if self._conn.in_transaction:
                self._conn.rollback()
            cur.execute("BEGIN IMMEDIATE")
            orig = cur.execute("SELECT * FROM orders WHERE id = ?", (int(orig_order_id),)).fetchone()
            if not orig:
                self._conn.rollback()
                return {"ok": False, "error": "order_not_found"}
            new_prod = cur.execute("SELECT * FROM products WHERE id = ? AND is_deleted = 0", (int(new_product_id),)).fetchone()
            if not new_prod:
                self._conn.rollback()
                return {"ok": False, "error": "product_not_found"}

            ptype = str((new_prod["product_type"] if "product_type" in new_prod.keys() else "ESIM") or "ESIM").upper()
            stock_row = None
            if ptype not in ("XUI", "MANUAL"):
                stock_row = cur.execute(
                    "SELECT * FROM qr_stock WHERE product_id = ? AND status = 'AVAILABLE' "
                    "AND disabled = 0 AND reserve_for_redeem = 0 "
                    "AND gift_order_id IS NULL AND welcome_gifted_to IS NULL "
                    "AND (expires_at IS NULL OR expires_at > CAST(strftime('%s','now') AS INTEGER)) "
                    "ORDER BY id ASC LIMIT 1",
                    (int(new_product_id),),
                ).fetchone()
                if not stock_row:
                    self._conn.rollback()
                    return {"ok": False, "error": "out_of_stock"}

            now = _utc_now_ts()
            new_code = f"RPL{_rpl_sec.token_hex(3).upper()}"
            while cur.execute("SELECT 1 FROM orders WHERE order_code = ?", (new_code,)).fetchone():
                new_code = f"RPL{_rpl_sec.token_hex(3).upper()}"

            tinfo = cur.execute("PRAGMA table_info(orders)").fetchall()
            orig_d = dict(orig)
            overrides: dict[str, Any] = {
                "order_code": new_code,
                "user_id": int(orig_d["user_id"]),
                "chat_id": int(orig_d["chat_id"]),
                "product_id": int(new_product_id),
                "product_name_snapshot": str(new_prod["name_en"]),
                "base_price_usdt": str(new_prod["price_usdt"]),
                "expected_amount": "0.00",
                "expected_amount_units": 0,
                "referral_credited": 1,
                "cashback_credited": 1,
                "vendor_credited": 1,
                "payment_method": orig_d.get("payment_method") or "WALLET",
                "status": "PAID",
                "created_at": now,
                "expires_at": now,
                "paid_at": now,
                "qr_stock_id": int(stock_row["id"]) if stock_row else None,
                "replacement_for_order_id": int(orig_order_id),
                "currency": "USDT",
                "expected_amount_tzs": 0,
                "quantity": 1,
                "is_gift": 0,
                "delivery_attempts": 0,
                "xui_inbound_id": 0,
            }
            cols: list[str] = []
            vals: list[Any] = []
            for ci in tinfo:
                cname = ci["name"]
                if cname == "id":
                    continue
                if cname in overrides:
                    cols.append(cname)
                    vals.append(overrides[cname])
                elif int(ci["notnull"] or 0) == 1 and ci["dflt_value"] is None:
                    ctype = str(ci["type"] or "").upper()
                    cols.append(cname)
                    vals.append(0 if "INT" in ctype or "REAL" in ctype else "")

            placeholders = ", ".join("?" for _ in cols)
            col_sql = ", ".join(cols)
            cur.execute(f"INSERT INTO orders ({col_sql}) VALUES ({placeholders})", tuple(vals))
            new_oid = int(cur.lastrowid)

            if stock_row:
                cur.execute(
                    "UPDATE qr_stock SET status = 'SOLD', order_id = ?, sold_at = ? WHERE id = ?",
                    (new_oid, now, int(stock_row["id"])),
                )
                stock_row = cur.execute("SELECT * FROM qr_stock WHERE id = ?", (int(stock_row["id"]),)).fetchone()

            cur.execute(
                "UPDATE orders SET replaced_by_order_id = ? WHERE id = ?",
                (new_oid, int(orig_order_id)),
            )
            self._conn.commit()
            new_ord = cur.execute("SELECT * FROM orders WHERE id = ?", (new_oid,)).fetchone()
            return {
                "ok": True,
                "order": dict(new_ord),
                "qr_items": [dict(stock_row)] if stock_row else [],
                "orig_order": orig_d,
                "new_product": dict(new_prod),
            }
        except Exception:
            if self._conn.in_transaction:
                self._conn.rollback()
            raise

    @offload_db
    def lookup_order_or_ssh(self, query_str: str) -> list[dict[str, Any]]:
        """Search orders by order_code, ssh_username, or delivered SSH/NPV file name."""
        q = (query_str or "").strip().lstrip("#")
        if not q:
            return []
        like_q = f"%{q}%"
        rows = self._conn.execute(
            """
            SELECT o.*, u.username AS buyer_username, u.full_name AS buyer_name,
                   q_it.doc_file_name AS stock_file_name
            FROM orders o
            LEFT JOIN users u ON u.user_id = o.user_id
            LEFT JOIN qr_stock q_it ON q_it.id = o.qr_stock_id
            WHERE UPPER(o.order_code) = UPPER(?)
               OR LOWER(COALESCE(o.ssh_username, '')) LIKE LOWER(?)
               OR LOWER(COALESCE(q_it.doc_file_name, '')) LIKE LOWER(?)
            ORDER BY o.created_at DESC, o.id DESC
            LIMIT 10
            """,
            (q, like_q, like_q),
        ).fetchall()
        return [dict(r) for r in rows]

    @offload_db
    def get_user_orders(self, user_id: int, limit: int = 12, include_hidden: bool = False) -> list[dict[str, Any]]:
        if include_hidden:
            rows = self._conn.execute(
                """
                SELECT * FROM orders
                WHERE user_id = ?
                ORDER BY created_at DESC, id DESC
                LIMIT ?
                """,
                (user_id, limit),
            ).fetchall()
        else:
            rows = self._conn.execute(
                """
                SELECT * FROM orders
                WHERE user_id = ?
                  AND COALESCE(user_hidden, 0) = 0
                ORDER BY created_at DESC, id DESC
                LIMIT ?
                """,
                (user_id, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    @offload_db
    def hide_user_order(self, order_id: int, user_id: int) -> bool:
        """Soft-hide ONE unpaid unsuccessful order from the customer's list (preserves DB audit/anti-replay)."""
        cur = self._conn.execute(
            """
            UPDATE orders
            SET user_hidden = 1
            WHERE id = ?
              AND user_id = ?
              AND status IN ('EXPIRED', 'CANCELLED', 'REJECTED')
              AND paid_at IS NULL
              AND tx_uid IS NULL
              AND COALESCE(user_hidden, 0) = 0
            """,
            (int(order_id), int(user_id)),
        )
        self._conn.commit()
        return cur.rowcount > 0

    @offload_db
    def clear_user_unsuccessful_orders(self, user_id: int) -> int:
        """Soft-hide ALL unpaid unsuccessful orders (EXPIRED/CANCELLED/REJECTED) from the customer's list."""
        cur = self._conn.execute(
            """
            UPDATE orders
            SET user_hidden = 1
            WHERE user_id = ?
              AND status IN ('EXPIRED', 'CANCELLED', 'REJECTED')
              AND paid_at IS NULL
              AND tx_uid IS NULL
              AND COALESCE(user_hidden, 0) = 0
            """,
            (int(user_id),),
        )
        self._conn.commit()
        return int(cur.rowcount or 0)

    @offload_db
    def count_user_unsuccessful_orders(self, user_id: int) -> int:
        row = self._conn.execute(
            """
            SELECT COUNT(*) FROM orders
            WHERE user_id = ?
              AND status IN ('EXPIRED', 'CANCELLED', 'REJECTED')
              AND paid_at IS NULL
              AND tx_uid IS NULL
              AND COALESCE(user_hidden, 0) = 0
            """,
            (int(user_id),),
        ).fetchone()
        return int(row[0]) if row else 0

    @offload_db
    def get_pending_orders(self) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM orders WHERE status = 'PENDING' ORDER BY created_at ASC"
        ).fetchall()
        return [dict(r) for r in rows]

    @offload_db
    def get_paid_no_stock_orders(self) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM orders WHERE status = 'PAID_NO_STOCK' ORDER BY paid_at ASC"
        ).fetchall()
        return [dict(r) for r in rows]

    @offload_db
    def cancel_order(self, order_id: int, user_id: int) -> bool:
        cur = self._conn.execute(
            "UPDATE orders SET status = 'CANCELLED' "
            "WHERE id = ? AND user_id = ? AND status = 'PENDING' AND submitted_tx_id IS NULL "
            "AND NOT (payment_method = 'DALIPAY' AND COALESCE(dalipay_uuid, '') != '' "
            "AND LOWER(COALESCE(dalipay_status, '')) IN ('processing', 'pending', 'initiated', 'queued'))",
            (order_id, user_id),
        )
        self._conn.commit()
        return cur.rowcount > 0

    @offload_db
    def expire_overdue_orders(self) -> list[dict[str, Any]]:
        """Mark expired PENDING orders as EXPIRED and return the expired rows.
        ONLY 'PENDING' is ever expired: an order in AWAITING_APPROVAL must wait for an admin."""
        now = _utc_now_ts()
        cur = self._conn.cursor()
        try:
            if self._conn.in_transaction:
                self._conn.rollback()
            cur.execute("BEGIN IMMEDIATE")
            rows = cur.execute(
                "SELECT * FROM orders WHERE status = 'PENDING' AND expires_at <= ? ORDER BY id ASC LIMIT 500",
                (now,),
            ).fetchall()
            if not rows:
                self._conn.rollback()
                return []
            ids = [int(r["id"]) for r in rows]
            for i in range(0, len(ids), 400):
                chunk = ids[i : i + 400]
                placeholders = ",".join("?" for _ in chunk)
                cur.execute(
                    f"UPDATE orders SET status = 'EXPIRED' WHERE id IN ({placeholders}) AND status = 'PENDING'",
                    chunk,
                )
            self._conn.commit()
            return [dict(r) for r in rows]
        except Exception:
            self._conn.rollback()
            raise

    @offload_db
    def get_late_candidate_orders(self, grace_minutes: int) -> list[dict[str, Any]]:
        """Recently expired/cancelled orders that may still receive a late payment."""
        if grace_minutes <= 0:
            return []
        cutoff = _utc_now_ts() - grace_minutes * 60
        rows = self._conn.execute(
            """
            SELECT * FROM orders
            WHERE status = 'EXPIRED' AND expires_at > ? AND tx_uid IS NULL
            ORDER BY created_at ASC
            """,
            (cutoff,),
        ).fetchall()
        return [dict(r) for r in rows]

    @offload_db
    def save_order_xui_meta(
        self,
        order_id: int,
        client_email: str,
        client_uuid: str,
        inbound_id: int,
        config_uri: str | None = None,
    ) -> None:
        """Persist 3x-ui tracking metadata (email, UUID, inbound_id, optional URI) BEFORE Telegram send."""
        if config_uri is not None:
            self._conn.execute(
                "UPDATE orders SET xui_client_email = ?, xui_client_uuid = ?, xui_inbound_id = ?, xui_config_uri = ? WHERE id = ?",
                ((client_email or "").strip()[:240], (client_uuid or "").strip()[:360], max(0, int(inbound_id)), (config_uri or "").strip()[:4000], int(order_id)),
            )
        else:
            self._conn.execute(
                "UPDATE orders SET xui_client_email = ?, xui_client_uuid = ?, xui_inbound_id = ? WHERE id = ?",
                ((client_email or "").strip()[:240], (client_uuid or "").strip()[:360], max(0, int(inbound_id)), int(order_id)),
            )
        self._conn.commit()

    @offload_db
    def get_undelivered_paid_orders(self, max_attempts: int = 8) -> list[dict[str, Any]]:
        """PAID orders whose QR or 3x-ui config could not be sent to the customer yet."""
        rows = self._conn.execute(
            """
            SELECT o.* FROM orders o
            LEFT JOIN products p ON p.id = o.product_id
            WHERE o.status = 'PAID'
              AND o.refunded_at IS NULL
              AND (o.qr_stock_id IS NOT NULL OR COALESCE(p.product_type, 'ESIM') = 'XUI' OR o.renew_target_order_id IS NOT NULL)
              AND o.delivered_at IS NULL AND o.delivery_attempts < ?
            ORDER BY o.paid_at ASC
            LIMIT 20
            """,
            (max_attempts,),
        ).fetchall()
        return [dict(r) for r in rows]

    @offload_db
    def get_stuck_delivery_orders(self, max_attempts: int = 8) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            """
            SELECT o.* FROM orders o
            LEFT JOIN products p ON p.id = o.product_id
            WHERE o.status = 'PAID'
              AND o.refunded_at IS NULL
              AND (o.qr_stock_id IS NOT NULL OR COALESCE(p.product_type, 'ESIM') = 'XUI' OR o.renew_target_order_id IS NOT NULL)
              AND o.delivered_at IS NULL AND o.delivery_attempts >= ?
            ORDER BY o.paid_at ASC
            """,
            (max_attempts,),
        ).fetchall()
        return [dict(r) for r in rows]

    @offload_db
    def mark_order_delivered(self, order_id: int) -> None:
        self._conn.execute(
            "UPDATE orders SET delivered_at = ? WHERE id = ? AND delivered_at IS NULL AND refunded_at IS NULL AND status = 'PAID'",
            (_utc_now_ts(), order_id),
        )
        self._conn.commit()

    @offload_db
    def mark_stock_item_delivered(self, stock_id: int) -> None:
        self._conn.execute(
            "UPDATE qr_stock SET delivered_at = ? WHERE id = ? AND delivered_at IS NULL",
            (_utc_now_ts(), int(stock_id)),
        )
        self._conn.commit()

    @offload_db
    def get_used_tx_uids(self, tx_uids: list[str]) -> set[str]:
        clean = [u for u in tx_uids if u]
        if not clean:
            return set()
        found: set[str] = set()
        for i in range(0, len(clean), 400):
            chunk = clean[i : i + 400]
            placeholders = ",".join("?" for _ in chunk)
            rows = self._conn.execute(
                f"SELECT tx_uid FROM used_transactions WHERE tx_uid IN ({placeholders})",
                chunk,
            ).fetchall()
            found.update(str(r["tx_uid"]) for r in rows)
            trows = self._conn.execute(
                f"SELECT tx_uid FROM wallet_topups WHERE tx_uid IN ({placeholders})",
                chunk,
            ).fetchall()
            found.update(str(r["tx_uid"]) for r in trows)
            orows = self._conn.execute(
                f"SELECT tx_uid FROM orders WHERE tx_uid IN ({placeholders})",
                chunk,
            ).fetchall()
            found.update(str(r["tx_uid"]) for r in orows)
        return found

    @offload_db
    def find_user_by_binance_ids(self, payer_ids: tuple[str, ...]) -> dict[str, Any] | None:
        clean = [p.strip() for p in payer_ids if p and p.strip()]
        if not clean:
            return None
        placeholders = ",".join("?" for _ in clean)
        row = self._conn.execute(
            f"SELECT user_id, username, full_name, binance_id FROM users WHERE binance_id IN ({placeholders}) LIMIT 1",
            clean,
        ).fetchone()
        return dict(row) if row else None

    @offload_db
    def record_and_claim_unmatched_alert(
        self,
        tx_uid: str,
        raw_tx_id: str,
        source: str,
        amount: str,
        sender_info: str = "",
        tx_ts: int = 0,
        min_age_seconds: int = 180,
    ) -> bool:
        """Track an unmatched incoming Binance deposit and return True ONCE after min_age_seconds."""
        now = _utc_now_ts()
        cur = self._conn.cursor()
        if (
            cur.execute("SELECT 1 FROM used_transactions WHERE tx_uid = ?", (tx_uid,)).fetchone()
            or cur.execute("SELECT 1 FROM wallet_topups WHERE tx_uid = ?", (tx_uid,)).fetchone()
        ):
            return False
        row = cur.execute(
            "SELECT first_seen_at, alerted_at FROM unmatched_deposits WHERE tx_uid = ?",
            (tx_uid,),
        ).fetchone()
        if row is None:
            cur.execute(
                """
                INSERT INTO unmatched_deposits (tx_uid, raw_tx_id, source, amount, sender_info, tx_ts, first_seen_at, alerted_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, NULL)
                """,
                (tx_uid, raw_tx_id, source, str(amount), (sender_info or "")[:120], int(tx_ts or 0), now),
            )
            first_seen = now
            already_alerted = False
        else:
            first_seen = int(row["first_seen_at"])
            already_alerted = row["alerted_at"] is not None

        if already_alerted:
            self._conn.commit()
            return False

        raw_ts = int(tx_ts or 0)
        tx_sec = (raw_ts // 1000) if raw_ts > 10**11 else raw_ts
        tx_age_s = (now - tx_sec) if tx_sec > 0 else 0
        seen_age_s = now - first_seen
        if max(tx_age_s, seen_age_s) >= max(0, int(min_age_seconds)):
            cur.execute(
                "UPDATE unmatched_deposits SET alerted_at = ? WHERE tx_uid = ? AND alerted_at IS NULL",
                (now, tx_uid),
            )
            self._conn.commit()
            return cur.rowcount > 0

        self._conn.commit()
        return False

    @offload_db
    def bump_delivery_attempt(self, order_id: int) -> int:
        self._conn.execute(
            "UPDATE orders SET delivery_attempts = delivery_attempts + 1 WHERE id = ?",
            (order_id,),
        )
        self._conn.commit()
        row = self._conn.execute(
            "SELECT delivery_attempts FROM orders WHERE id = ?", (order_id,)
        ).fetchone()
        return int(row[0]) if row else 0

    @offload_db
    def reset_delivery_attempts(self, order_id: int) -> None:
        self._conn.execute("UPDATE orders SET delivery_attempts = 0 WHERE id = ? AND refunded_at IS NULL", (order_id,))
        self._conn.commit()

    @offload_db
    def increment_order_resend(self, order_id: int, user_id: int, max_resends: int = 5) -> tuple[bool, int]:
        """F14: Atomically increment resend_count up to max_resends for a customer's PAID order."""
        cur = self._conn.cursor()
        row = cur.execute(
            "SELECT resend_count FROM orders WHERE id = ? AND user_id = ? AND status = 'PAID'",
            (int(order_id), int(user_id)),
        ).fetchone()
        if not row:
            return False, 0
        used = int(row["resend_count"] or 0)
        if used >= int(max_resends):
            return False, used
        cur.execute(
            "UPDATE orders SET resend_count = resend_count + 1 "
            "WHERE id = ? AND user_id = ? AND status = 'PAID' AND resend_count < ?",
            (int(order_id), int(user_id), int(max_resends)),
        )
        self._conn.commit()
        return (cur.rowcount == 1), (used + 1 if cur.rowcount == 1 else used)

    @offload_db
    def refund_stuck_delivery_to_wallet_atomic(
        self, order_id: int, default_tzs_rate: int = 2700
    ) -> dict[str, Any] | None:
        """F5: Atomically refund an undelivered PAID order (e.g. buyer blocked bot) to buyer's Wallet
        and release its undelivered stock back to AVAILABLE."""
        cur = self._conn.cursor()
        try:
            if self._conn.in_transaction:
                logger.warning("Rolling back dangling SQLite transaction before BEGIN IMMEDIATE")
                self._conn.rollback()
            cur.execute("BEGIN IMMEDIATE")
            order = cur.execute(
                """
                SELECT * FROM orders
                WHERE id = ? AND status = 'PAID' AND delivered_at IS NULL
                  AND refunded_at IS NULL
                  AND payment_method != 'REDEEM'
                  AND COALESCE(fulfillment_mode, 'AUTO') != 'MANUAL'
                """,
                (int(order_id),),
            ).fetchone()
            if not order:
                self._conn.rollback()
                return None
            # Clawback vendor auto-credit if vendor already credited (refuse if vendor already withdrew balance)
            v_claw_vid = int(order["vendor_id"] or 0) if "vendor_id" in order.keys() else 0
            v_claw_net = int(order["vendor_net_units"] or 0) if "vendor_net_units" in order.keys() else 0
            v_was_cred = int(order["vendor_credited"] or 0) if "vendor_credited" in order.keys() else 0
            if v_was_cred == 1 and v_claw_vid > 0 and v_claw_net > 0:
                v_chk = cur.execute("SELECT balance_units FROM vendors WHERE id = ?", (v_claw_vid,)).fetchone()
                if not v_chk or int(v_chk["balance_units"] or 0) < v_claw_net:
                    self._conn.rollback()
                    return None
                cur.execute(
                    "UPDATE vendors SET balance_units = balance_units - ?, "
                    "total_earned_units = MAX(0, total_earned_units - ?), "
                    "total_sales_count = MAX(0, total_sales_count - 1) WHERE id = ?",
                    (v_claw_net, v_claw_net, v_claw_vid),
                )
            is_gift_ord = bool("is_gift" in order.keys() and int(order["is_gift"] or 0) == 1)
            if is_gift_ord:
                # Safety: never refund a gift order if any gift code was already redeemed or delivered
                gift_used = cur.execute(
                    "SELECT 1 FROM qr_stock WHERE gift_order_id = ? "
                    "AND (status != 'AVAILABLE' OR redeem_used_at IS NOT NULL OR delivered_at IS NOT NULL) LIMIT 1",
                    (int(order_id),),
                ).fetchone()
                if gift_used:
                    self._conn.rollback()
                    return None
            else:
                # Safety: never auto-refund & free stock if any stock item on this order was already delivered
                any_deliv = cur.execute(
                    "SELECT 1 FROM qr_stock WHERE order_id = ? AND delivered_at IS NOT NULL LIMIT 1",
                    (int(order_id),),
                ).fetchone()
                if any_deliv:
                    self._conn.rollback()
                    return None

            if order["payment_method"] in (SELCOM, "DALIPAY") and int(order["expected_amount_tzs"] or 0) > 0:
                r_row = cur.execute("SELECT value FROM bot_settings WHERE key = 'usdt_tzs_rate'").fetchone()
                try:
                    rate = int(r_row["value"]) if r_row and int(r_row["value"]) > 0 else int(default_tzs_rate)
                except (TypeError, ValueError):
                    rate = max(1, int(default_tzs_rate))
                refund_dec = (Decimal(int(order["expected_amount_tzs"])) / Decimal(rate)).quantize(
                    Decimal("0.01"), rounding=ROUND_CEILING
                )
                refund_units = _units(max(Decimal("0.01"), refund_dec))
                exp_cap = _units(order["expected_amount"]) if order["expected_amount"] else 0
                if exp_cap > 0 and refund_units > exp_cap:
                    refund_units = exp_cap
            else:
                refund_units = int(order["expected_amount_units"] or 0)
                if refund_units <= 0:
                    refund_units = _units(order["expected_amount"])
            if refund_units <= 0:
                self._conn.rollback()
                return None

            now = _utc_now_ts()
            if is_gift_ord:
                gift_rows = cur.execute(
                    "SELECT id FROM qr_stock WHERE gift_order_id = ? AND status = 'AVAILABLE' "
                    "AND redeem_used_at IS NULL AND delivered_at IS NULL",
                    (int(order_id),),
                ).fetchall()
                freed_cnt = 0
                for gr in gift_rows:
                    _d_code, new_h, new_enc = self._new_code_unlocked()
                    u_gr = cur.execute(
                        "UPDATE qr_stock SET reserve_for_redeem = 0, gift_order_id = NULL, "
                        "redeem_code_hash = ?, redeem_code_enc = ? "
                        "WHERE id = ? AND status = 'AVAILABLE' AND redeem_used_at IS NULL",
                        (new_h, new_enc, int(gr["id"])),
                    )
                    freed_cnt += int(u_gr.rowcount or 0)
            else:
                freed_cur = cur.execute(
                    """
                    UPDATE qr_stock
                    SET status = 'AVAILABLE', order_id = NULL, sold_at = NULL
                    WHERE order_id = ? AND status = 'SOLD' AND delivered_at IS NULL
                    """,
                    (int(order_id),),
                )
                freed_cnt = int(freed_cur.rowcount or 0)
            upd = cur.execute(
                """
                UPDATE orders
                SET status = 'CANCELLED', qr_stock_id = NULL, submit_flag = 'STUCK_REFUND_WALLET'
                WHERE id = ? AND status = 'PAID' AND delivered_at IS NULL
                """,
                (int(order_id),),
            )
            if upd.rowcount != 1:
                self._conn.rollback()
                return None
            # Clawback loyalty cashback if credited for this order (prevents cashback farming)
            cb_claw_units = 0
            if int(order["cashback_credited"] or 0) == 1:
                cb_row = cur.execute(
                    "SELECT amount_units FROM wallet_transactions WHERE user_id = ? AND tx_type = 'CASHBACK' AND reference LIKE ? ORDER BY id DESC LIMIT 1",
                    (int(order["user_id"]), f"%#{order['order_code']}%"),
                ).fetchone()
                if cb_row and int(cb_row["amount_units"] or 0) > 0:
                    cb_claw_units = min(refund_units, int(cb_row["amount_units"]))
            net_refund_units = refund_units - cb_claw_units
            cur.execute(
                "UPDATE users SET wallet_units = wallet_units + ?, updated_at = ? WHERE user_id = ?",
                (net_refund_units, now, int(order["user_id"])),
            )
            cur.execute(
                "INSERT INTO wallet_transactions (user_id, amount_units, tx_type, reference, created_at) "
                "VALUES (?, ?, 'REFUND', ?, ?)",
                (int(order["user_id"]), refund_units, f"Stuck Delivery Refund #{order['order_code']}", now),
            )
            if cb_claw_units > 0:
                cur.execute(
                    "INSERT INTO wallet_transactions (user_id, amount_units, tx_type, reference, created_at) "
                    "VALUES (?, ?, 'CASHBACK_CLAWBACK', ?, ?)",
                    (int(order["user_id"]), -cb_claw_units, f"Refund Clawback #{order['order_code']}", now),
                )
            # Clawback referral commission if credited for this order (prevents referral farming)
            if int(order["referral_credited"] or 0) == 1:
                ref_tx = cur.execute(
                    "SELECT user_id, amount_units FROM wallet_transactions WHERE tx_type = 'REFERRAL' AND reference LIKE ? ORDER BY id DESC LIMIT 1",
                    (f"Order #{order['order_code']}%",),
                ).fetchone()
                if ref_tx and int(ref_tx["amount_units"] or 0) > 0:
                    ref_uid = int(ref_tx["user_id"])
                    ref_u_row = cur.execute("SELECT wallet_units FROM users WHERE user_id = ?", (ref_uid,)).fetchone()
                    ref_deduct = min(int(ref_u_row["wallet_units"] or 0) if ref_u_row else 0, int(ref_tx["amount_units"]))
                    if ref_deduct > 0:
                        cur.execute(
                            "UPDATE users SET wallet_units = MAX(0, wallet_units - ?), "
                            "referral_earned_units = MAX(0, referral_earned_units - ?), updated_at = ? WHERE user_id = ?",
                            (ref_deduct, ref_deduct, now, ref_uid),
                        )
                        cur.execute(
                            "INSERT INTO wallet_transactions (user_id, amount_units, tx_type, reference, created_at) "
                            "VALUES (?, ?, 'REFERRAL_CLAWBACK', ?, ?)",
                            (ref_uid, -ref_deduct, f"Refund Clawback #{order['order_code']}", now),
                        )
            bal_row = cur.execute(
                "SELECT wallet_units FROM users WHERE user_id = ?", (int(order["user_id"]),)
            ).fetchone()
            updated_order = dict(cur.execute("SELECT * FROM orders WHERE id = ?", (int(order_id),)).fetchone())
            cur.execute(
                "UPDATE orders SET refunded_at = COALESCE(refunded_at, CAST(strftime('%s', 'now') AS INTEGER)) WHERE id = ?",
                (int(order_id),),
            )
            self._conn.commit()
            return {
                "order": updated_order,
                "freed_stock": freed_cnt,
                "refund_usdt": (Decimal(refund_units) / Decimal(10000)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP),
                "new_balance_usdt": (Decimal(int(bal_row["wallet_units"])) / Decimal(10000)).quantize(
                    Decimal("0.01"), rounding=ROUND_DOWN
                ),
            }
        except Exception:
            self._conn.rollback()
            raise

    @offload_db
    def is_tx_used(self, tx_uid: str) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM used_transactions WHERE tx_uid = ?",
            (tx_uid,),
        ).fetchone()
        if row is not None:
            return True
        trow = self._conn.execute(
            "SELECT 1 FROM wallet_topups WHERE tx_uid = ?",
            (tx_uid,),
        ).fetchone()
        return trow is not None

    @offload_db
    def fulfill_order_atomic(
        self,
        order_id: int,
        tx_uid: str,
        raw_tx_id: str,
        payment_method: str,
        paid_amount: str,
        *,
        credit_overpay: bool = True,
    ) -> dict[str, Any] | None:
        """Atomically lock transaction ID (Anti-Double Claim), claim 1 QR from stock,
        and mark order PAID.
        """
        cur = self._conn.cursor()
        try:
            if self._conn.in_transaction:
                logger.warning("Rolling back dangling SQLite transaction before BEGIN IMMEDIATE")
                self._conn.rollback()
            cur.execute("BEGIN IMMEDIATE")

            # 1. Verify tx_uid not previously used (across both orders and wallet top-ups)
            if (
                cur.execute("SELECT 1 FROM used_transactions WHERE tx_uid = ?", (tx_uid,)).fetchone()
                or cur.execute("SELECT 1 FROM wallet_topups WHERE tx_uid = ?", (tx_uid,)).fetchone()
            ):
                self._conn.rollback()
                return None

            # 2. Verify order is still open (PENDING, or expired/cancelled but paid late)
            order_row = cur.execute(
                "SELECT * FROM orders WHERE id = ? AND status IN ('PENDING', 'EXPIRED') AND tx_uid IS NULL",
                (order_id,),
            ).fetchone()
            if not order_row:
                self._conn.rollback()
                return None

            now = _utc_now_ts()

            # 3. Record tx_uid permanently (Anti-Double Claim)
            cur.execute(
                """
                INSERT INTO used_transactions (tx_uid, raw_tx_id, order_id, payment_method, amount, recorded_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (tx_uid, raw_tx_id, order_id, payment_method, paid_amount, now),
            )

            # 4. Claim `quantity` available QR codes FIFO (or mark MANUAL vendor fulfillment)
            qty = max(1, int(order_row["quantity"] or 1))
            p_meta = cur.execute("SELECT product_type FROM products WHERE id = ?", (order_row["product_id"],)).fetchone()
            p_type_f = str(p_meta["product_type"] or "").upper() if p_meta else "ESIM"
            is_manual_prod = p_type_f == "MANUAL"
            is_xui_prod = (p_type_f == "XUI") or (
                bool(order_row["renew_target_order_id"] if "renew_target_order_id" in order_row.keys() else None)
                and p_type_f in ("XUI", "XUI_FILE")
            )
            if is_manual_prod or is_xui_prod:
                cur.execute(
                    """
                    UPDATE orders
                    SET status = 'PAID', tx_uid = ?, tx_id = ?, qr_stock_id = NULL, paid_at = ?, fulfillment_mode = ?
                    WHERE id = ?
                    """,
                    (tx_uid, raw_tx_id, now, ("MANUAL" if is_manual_prod else "AUTO"), order_id),
                )
                out_of_stock = False
                qr_items = []
                qr_item = None
            else:
                qr_rows = cur.execute(
                    """
                    SELECT * FROM qr_stock
                    WHERE product_id = ? AND status = 'AVAILABLE' AND disabled = 0 AND reserve_for_redeem = 0
                      AND (expires_at IS NULL OR expires_at > CAST(strftime('%s','now') AS INTEGER))
                    ORDER BY id ASC
                    LIMIT ?
                    """,
                    (order_row["product_id"], qty),
                ).fetchall()

                is_gift_ord = bool("is_gift" in order_row.keys() and int(order_row["is_gift"] or 0) == 1)
                if len(qr_rows) >= qty:
                    for qr_r in qr_rows:
                        if is_gift_ord:
                            _disp_g, new_h_g, new_enc_g = self._new_code_unlocked()
                            cur.execute(
                                "UPDATE qr_stock SET reserve_for_redeem = 1, gift_order_id = ?, "
                                "redeem_code_hash = ?, redeem_code_enc = ?, redeem_expires_at = NULL WHERE id = ?",
                                (order_id, new_h_g, new_enc_g, qr_r["id"]),
                            )
                        else:
                            cur.execute(
                                "UPDATE qr_stock SET status = 'SOLD', order_id = ?, sold_at = ? WHERE id = ?",
                                (order_id, now, qr_r["id"]),
                            )
                    cur.execute(
                        """
                        UPDATE orders
                        SET status = 'PAID', tx_uid = ?, tx_id = ?, qr_stock_id = ?, paid_at = ?
                        WHERE id = ?
                        """,
                        (tx_uid, raw_tx_id, qr_rows[0]["id"], now, order_id),
                    )
                    out_of_stock = False
                    qr_items = [dict(r) for r in qr_rows]
                    qr_item = qr_items[0]
                else:
                    cur.execute(
                        """
                        UPDATE orders
                        SET status = 'PAID_NO_STOCK', tx_uid = ?, tx_id = ?, paid_at = ?
                        WHERE id = ?
                        """,
                        (tx_uid, raw_tx_id, now, order_id),
                    )
                    out_of_stock = True
                    qr_items = []
                    qr_item = None

            remaining = cur.execute(
                "SELECT COUNT(*) FROM qr_stock WHERE product_id = ? AND status = 'AVAILABLE' AND disabled = 0 AND reserve_for_redeem = 0 AND (expires_at IS NULL OR expires_at > CAST(strftime('%s','now') AS INTEGER))",
                (order_row["product_id"],),
            ).fetchone()[0]

            if order_row["coupon_code"]:
                cur.execute(
                    "UPDATE coupons SET used_count = used_count + 1 WHERE code = ? AND (max_uses = 0 OR used_count < max_uses)",
                    (order_row["coupon_code"],),
                )
                cur.execute(
                    "INSERT OR IGNORE INTO coupon_redemptions (coupon_code, user_id, order_id, used_at) VALUES (?, ?, ?, ?)",
                    (order_row["coupon_code"], int(order_row["user_id"]), order_id, now),
                )

            # M2: Atomic overpayment change credit for BINANCE_PAY inside the same transaction
            overpay_excess = Decimal("0.00")
            overpay_credited = Decimal("0.00")
            overpay_new_balance: Decimal | None = None
            paid_dec = Decimal(str(paid_amount))
            exp_dec = Decimal(str(order_row["expected_amount"]))
            if paid_dec > exp_dec:
                excess = (paid_dec - exp_dec).quantize(Decimal("0.01"), rounding=ROUND_DOWN)
                if excess >= Decimal("0.01"):
                    overpay_excess = excess
                    if order_row["payment_method"] == "BINANCE_PAY" and credit_overpay:
                        ex_units = _units(excess)
                        cur.execute(
                            "UPDATE users SET wallet_units = wallet_units + ?, updated_at = ? WHERE user_id = ?",
                            (ex_units, now, int(order_row["user_id"])),
                        )
                        cur.execute(
                            "INSERT INTO wallet_transactions (user_id, amount_units, tx_type, reference, created_at) "
                            "VALUES (?, ?, 'OVERPAY', ?, ?)",
                            (
                                int(order_row["user_id"]),
                                ex_units,
                                f"Overpayment change on #{order_row['order_code']}",
                                now,
                            ),
                        )
                        bal_row = cur.execute(
                            "SELECT wallet_units FROM users WHERE user_id = ?",
                            (int(order_row["user_id"]),),
                        ).fetchone()
                        overpay_credited = excess
                        overpay_new_balance = (
                            Decimal(int(bal_row["wallet_units"])) / Decimal(10000) if bal_row else excess
                        )

            cur.execute("DELETE FROM unmatched_deposits WHERE tx_uid = ?", (tx_uid,))
            updated_order = dict(cur.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone())
            self._conn.commit()
            return {
                "order": updated_order,
                "qr_item": qr_item,
                "qr_items": qr_items,
                "remaining_stock": (999 if (is_manual_prod or is_xui_prod) else int(remaining)),
                "out_of_stock": out_of_stock,
                "overpay_excess": overpay_excess,
                "overpay_credited": overpay_credited,
                "overpay_new_balance": overpay_new_balance,
            }
        except sqlite3.IntegrityError:
            self._conn.rollback()
            return None
        except Exception:
            self._conn.rollback()
            raise

    @offload_db
    def fulfill_pending_no_stock_order(self, order_id: int) -> dict[str, Any] | None:
        """Assign newly uploaded stock to a PAID_NO_STOCK order."""
        cur = self._conn.cursor()
        try:
            if self._conn.in_transaction:
                logger.warning("Rolling back dangling SQLite transaction before BEGIN IMMEDIATE")
                self._conn.rollback()
            cur.execute("BEGIN IMMEDIATE")
            order_row = cur.execute(
                "SELECT * FROM orders WHERE id = ? AND status = 'PAID_NO_STOCK'",
                (order_id,),
            ).fetchone()
            if not order_row:
                self._conn.rollback()
                return None

            qty = max(1, int(order_row["quantity"] or 1))
            qr_rows = cur.execute(
                """
                SELECT * FROM qr_stock
                WHERE product_id = ? AND status = 'AVAILABLE' AND disabled = 0 AND reserve_for_redeem = 0
                  AND (expires_at IS NULL OR expires_at > CAST(strftime('%s','now') AS INTEGER))
                ORDER BY id ASC
                LIMIT ?
                """,
                (order_row["product_id"], qty),
            ).fetchall()
            if len(qr_rows) < qty:
                self._conn.rollback()
                return None

            now = _utc_now_ts()
            is_gift_ns = bool("is_gift" in order_row.keys() and int(order_row["is_gift"] or 0) == 1)
            for qr_r in qr_rows:
                if is_gift_ns:
                    _disp_g, new_h_g, new_enc_g = self._new_code_unlocked()
                    cur.execute(
                        "UPDATE qr_stock SET reserve_for_redeem = 1, gift_order_id = ?, "
                        "redeem_code_hash = ?, redeem_code_enc = ?, redeem_expires_at = NULL WHERE id = ?",
                        (order_id, new_h_g, new_enc_g, qr_r["id"]),
                    )
                else:
                    cur.execute(
                        "UPDATE qr_stock SET status = 'SOLD', order_id = ?, sold_at = ? WHERE id = ?",
                        (order_id, now, qr_r["id"]),
                    )
            cur.execute(
                "UPDATE orders SET status = 'PAID', qr_stock_id = ? WHERE id = ?",
                (qr_rows[0]["id"], order_id),
            )
            remaining = cur.execute(
                "SELECT COUNT(*) FROM qr_stock WHERE product_id = ? AND status = 'AVAILABLE' AND disabled = 0 AND reserve_for_redeem = 0 AND (expires_at IS NULL OR expires_at > CAST(strftime('%s','now') AS INTEGER))",
                (order_row["product_id"],),
            ).fetchone()[0]
            updated_order = dict(cur.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone())
            self._conn.commit()
            qr_items = [dict(r) for r in qr_rows]
            return {
                "order": updated_order,
                "qr_item": qr_items[0],
                "qr_items": qr_items,
                "remaining_stock": int(remaining),
            }
        except Exception:
            self._conn.rollback()
            raise

    # ---------------------- Selcom Lipa Namba (manual TZS payment) ----------------------

    async def get_featured_product_id(self) -> int | None:
        raw = await self.get_setting("featured_product_id", "")
        try:
            return int(raw) if raw else None
        except (TypeError, ValueError):
            return None

    async def toggle_featured_product(self, product_id: int) -> bool:
        """Make this product the featured one (only one at a time); a second tap removes it. True = now featured."""
        if await self.get_featured_product_id() == int(product_id):
            await self.set_setting("featured_product_id", "")
            return False
        await self.set_setting("featured_product_id", str(int(product_id)))
        return True

    async def get_tzs_rate(self, default: int = 2700) -> int:
        raw = await self.get_setting("usdt_tzs_rate", "")
        try:
            value = int(raw)
        except (TypeError, ValueError):
            return int(default)
        return value if value > 0 else int(default)

    async def get_product_tzs_price(self, product_id: int) -> int | None:
        """Fixed TZS price of one product (None = use USDT price x rate)."""
        raw = await self.get_setting(f"tzs_price:{int(product_id)}", "")
        try:
            value = int(raw)
        except (TypeError, ValueError):
            return None
        return value if value > 0 else None

    @offload_db
    def set_product_tzs_price(self, product_id: int, tzs: int | None) -> None:
        key = f"tzs_price:{int(product_id)}"
        if tzs is None:
            self._conn.execute("DELETE FROM bot_settings WHERE key = ?", (key,))
        else:
            self._conn.execute(
                "INSERT INTO bot_settings (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, str(int(tzs))),
            )
        self._conn.commit()

    @offload_db
    def find_proof_reuse(
        self, unique_id: str, exclude_order_id: int | None = None, include_rejected: bool = False
    ) -> dict[str, Any] | None:
        uid = (unique_id or "").strip()
        if not uid:
            return None
        statuses = (
            "('AWAITING_APPROVAL', 'PAID', 'PAID_NO_STOCK', 'REJECTED')"
            if include_rejected
            else "('AWAITING_APPROVAL', 'PAID', 'PAID_NO_STOCK')"
        )
        sql = f"SELECT id, order_code, user_id, status FROM orders WHERE proof_unique_id = ? AND status IN {statuses}"
        params: list[Any] = [uid]
        if exclude_order_id is not None:
            sql += " AND id != ?"
            params.append(int(exclude_order_id))
        sql += " ORDER BY id DESC LIMIT 1"
        row = self._conn.execute(sql, params).fetchone()
        return dict(row) if row else None

    @offload_db
    def submit_payment_proof(
        self,
        order_id: int,
        user_id: int,
        file_id: str,
        max_awaiting: int = 2,
        unique_id: str = "",
        is_doc: bool = False,
        grace_minutes: int = 0,
    ) -> str:
        """Customer screenshot -> order becomes AWAITING_APPROVAL. Atomic.
        Returns: 'ok' | 'closed' | 'limit' | 'duplicate'."""
        uid = (unique_id or "").strip() or None
        cur = self._conn.cursor()
        try:
            if self._conn.in_transaction:
                logger.warning("Rolling back dangling SQLite transaction before BEGIN IMMEDIATE")
                self._conn.rollback()
            cur.execute("BEGIN IMMEDIATE")
            now = _utc_now_ts()
            if grace_minutes > 0:
                grace_cutoff = now - int(grace_minutes) * 60
                order = cur.execute(
                    "SELECT * FROM orders WHERE id = ? AND user_id = ? AND payment_method = 'SELCOM_LIPA' "
                    "AND (status = 'PENDING' OR (status = 'EXPIRED' AND expires_at > ?))",
                    (order_id, user_id, grace_cutoff),
                ).fetchone()
            else:
                order = cur.execute(
                    "SELECT * FROM orders WHERE id = ? AND user_id = ? AND payment_method = 'SELCOM_LIPA' "
                    "AND status = 'PENDING'",
                    (order_id, user_id),
                ).fetchone()
            if not order:
                self._conn.rollback()
                return "closed"
            if uid:
                dup = cur.execute(
                    "SELECT id FROM orders WHERE proof_unique_id = ? AND id != ? "
                    "AND status IN ('AWAITING_APPROVAL', 'PAID', 'PAID_NO_STOCK') LIMIT 1",
                    (uid, order_id),
                ).fetchone()
                dup_t = cur.execute(
                    "SELECT id FROM wallet_topups WHERE proof_unique_id = ? "
                    "AND status IN ('AWAITING_APPROVAL', 'PAID') LIMIT 1",
                    (uid,),
                ).fetchone()
                if dup or dup_t:
                    self._conn.rollback()
                    return "duplicate"
            awaiting_o = cur.execute(
                "SELECT COUNT(*) FROM orders WHERE user_id = ? AND status = 'AWAITING_APPROVAL'",
                (user_id,),
            ).fetchone()[0]
            awaiting_t = cur.execute(
                "SELECT COUNT(*) FROM wallet_topups WHERE user_id = ? AND status = 'AWAITING_APPROVAL'",
                (user_id,),
            ).fetchone()[0]
            if (awaiting_o + awaiting_t) >= max_awaiting:
                self._conn.rollback()
                return "limit"
            cur.execute(
                "UPDATE orders SET status = 'AWAITING_APPROVAL', proof_file_id = ?, "
                "proof_unique_id = ?, proof_is_doc = ?, proof_submitted_at = ? "
                "WHERE id = ? AND status IN ('PENDING', 'EXPIRED')",
                (file_id, uid, 1 if is_doc else 0, now, order_id),
            )
            self._conn.commit()
            return "ok"
        except sqlite3.IntegrityError:
            self._conn.rollback()
            return "duplicate"
        except Exception:
            self._conn.rollback()
            raise

    @offload_db
    def count_user_awaiting(self, user_id: int) -> int:
        o_c = int(
            self._conn.execute(
                "SELECT COUNT(*) FROM orders WHERE user_id = ? AND status = 'AWAITING_APPROVAL'", (int(user_id),)
            ).fetchone()[0]
        )
        t_c = int(
            self._conn.execute(
                "SELECT COUNT(*) FROM wallet_topups WHERE user_id = ? AND status = 'AWAITING_APPROVAL'", (int(user_id),)
            ).fetchone()[0]
        )
        return o_c + t_c

    @offload_db
    def get_awaiting_approval_orders(self) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM orders WHERE status = 'AWAITING_APPROVAL' ORDER BY proof_submitted_at ASC"
        ).fetchall()
        return [dict(r) for r in rows]

    @offload_db
    def approve_manual_order_atomic(self, order_id: int, admin_id: int, allow_self: bool = False) -> dict[str, Any] | None:
        """Admin approved the screenshot: still AWAITING_APPROVAL? -> claim 1 eSIM FIFO and mark PAID
        (PAID_NO_STOCK if the stock is empty). BEGIN IMMEDIATE makes a double tap, or two admins tapping
        together, safe: the loser gets None. Same result shape as fulfill_order_atomic()."""
        cur = self._conn.cursor()
        try:
            if self._conn.in_transaction:
                logger.warning("Rolling back dangling SQLite transaction before BEGIN IMMEDIATE")
                self._conn.rollback()
            cur.execute("BEGIN IMMEDIATE")
            order = cur.execute(
                "SELECT * FROM orders WHERE id = ? AND status = 'AWAITING_APPROVAL' "
                "AND payment_method = 'SELCOM_LIPA'",
                (order_id,),
            ).fetchone()
            if not order or (not allow_self and int(admin_id) == int(order["user_id"])):
                self._conn.rollback()
                return None
            now = _utc_now_ts()
            # Consume Selcom TransID from customer_sms_text atomically so manual approval & SMS auto-match can NEVER double-claim
            sms_tx_clean = ""
            sms_tx_uid = None
            cust_sms = (order["customer_sms_text"] if "customer_sms_text" in order.keys() else "") or ""
            if cust_sms.strip():
                import re as _re
                m_tx = _re.search(r"(?i)\bTransID\s+([A-Za-z0-9_-]{6,64})\b", cust_sms)
                if m_tx:
                    sms_tx_clean = m_tx.group(1).strip().upper()
                    sms_tx_uid = f"SELCOM_SMS:{sms_tx_clean}"
                    if (
                        cur.execute("SELECT 1 FROM used_transactions WHERE UPPER(tx_uid) = UPPER(?)", (sms_tx_uid,)).fetchone()
                        or cur.execute("SELECT 1 FROM orders WHERE UPPER(tx_uid) = UPPER(?) AND id != ?", (sms_tx_uid, order_id)).fetchone()
                        or cur.execute("SELECT 1 FROM wallet_topups WHERE UPPER(tx_uid) = UPPER(?)", (sms_tx_uid,)).fetchone()
                        or cur.execute(
                            "SELECT 1 FROM selcom_sms_receipts WHERE UPPER(trans_id) = UPPER(?) AND status = 'MATCHED'",
                            (sms_tx_clean,),
                        ).fetchone()
                    ):
                        self._conn.rollback()
                        return None
                    cur.execute(
                        "INSERT INTO used_transactions (tx_uid, raw_tx_id, order_id, payment_method, amount, recorded_at) "
                        "VALUES (?, ?, ?, 'SELCOM_LIPA', ?, ?)",
                        (sms_tx_uid, sms_tx_clean, int(order_id), str(order["expected_amount_tzs"] or 0), now),
                    )
                    cur.execute(
                        "UPDATE selcom_sms_receipts SET status = 'MATCHED', matched_order_id = ? "
                        "WHERE UPPER(trans_id) = UPPER(?) AND matched_order_id IS NULL AND matched_topup_id IS NULL "
                        "AND status != 'MATCHED'",
                        (int(order_id), sms_tx_clean),
                    )
            qty = max(1, int(order["quantity"] or 1))
            p_meta = cur.execute("SELECT product_type FROM products WHERE id = ?", (order["product_id"],)).fetchone()
            p_type_m = str(p_meta["product_type"] or "").upper() if p_meta else "ESIM"
            is_manual_prod = p_type_m == "MANUAL"
            is_xui_prod = (p_type_m == "XUI") or (
                bool(order["renew_target_order_id"] if "renew_target_order_id" in order.keys() else None)
                and p_type_m in ("XUI", "XUI_FILE")
            )
            if is_manual_prod or is_xui_prod:
                cur.execute(
                    "UPDATE orders SET status = 'PAID', qr_stock_id = NULL, paid_at = ?, reviewed_by = ?, "
                    "reviewed_at = ?, fulfillment_mode = ?, tx_uid = COALESCE(tx_uid, ?), tx_id = COALESCE(tx_id, ?) WHERE id = ?",
                    (now, admin_id, now, ("MANUAL" if is_manual_prod else "AUTO"), sms_tx_uid, sms_tx_clean or None, order_id),
                )
                qr_items = []
            else:
                qr_rows = cur.execute(
                    """
                    SELECT * FROM qr_stock
                    WHERE product_id = ? AND status = 'AVAILABLE' AND disabled = 0 AND reserve_for_redeem = 0
                      AND (expires_at IS NULL OR expires_at > CAST(strftime('%s','now') AS INTEGER))
                    ORDER BY id ASC LIMIT ?
                    """,
                    (order["product_id"], qty),
                ).fetchall()
                is_gift_man = bool("is_gift" in order.keys() and int(order["is_gift"] or 0) == 1)
                if len(qr_rows) >= qty:
                    for qr_r in qr_rows:
                        if is_gift_man:
                            _disp_g, new_h_g, new_enc_g = self._new_code_unlocked()
                            cur.execute(
                                "UPDATE qr_stock SET reserve_for_redeem = 1, gift_order_id = ?, "
                                "redeem_code_hash = ?, redeem_code_enc = ?, redeem_expires_at = NULL WHERE id = ?",
                                (order_id, new_h_g, new_enc_g, qr_r["id"]),
                            )
                        else:
                            cur.execute(
                                "UPDATE qr_stock SET status = 'SOLD', order_id = ?, sold_at = ? WHERE id = ?",
                                (order_id, now, qr_r["id"]),
                            )
                    cur.execute(
                        "UPDATE orders SET status = 'PAID', qr_stock_id = ?, paid_at = ?, reviewed_by = ?, "
                        "reviewed_at = ?, tx_uid = COALESCE(tx_uid, ?), tx_id = COALESCE(tx_id, ?) WHERE id = ?",
                        (qr_rows[0]["id"], now, admin_id, now, sms_tx_uid, sms_tx_clean or None, order_id),
                    )
                    qr_items = [dict(r) for r in qr_rows]
                else:
                    cur.execute(
                        "UPDATE orders SET status = 'PAID_NO_STOCK', paid_at = ?, reviewed_by = ?, "
                        "reviewed_at = ?, tx_uid = COALESCE(tx_uid, ?), tx_id = COALESCE(tx_id, ?) WHERE id = ?",
                        (now, admin_id, now, sms_tx_uid, sms_tx_clean or None, order_id),
                    )
                    qr_items = []
            remaining = cur.execute(
                "SELECT COUNT(*) FROM qr_stock WHERE product_id = ? AND status = 'AVAILABLE' "
                "AND disabled = 0 AND reserve_for_redeem = 0 AND (expires_at IS NULL OR expires_at > CAST(strftime('%s','now') AS INTEGER))",
                (order["product_id"],),
            ).fetchone()[0]
            if order["coupon_code"]:
                cur.execute(
                    "UPDATE coupons SET used_count = used_count + 1 WHERE code = ? AND (max_uses = 0 OR used_count < max_uses)",
                    (order["coupon_code"],),
                )
                cur.execute(
                    "INSERT OR IGNORE INTO coupon_redemptions (coupon_code, user_id, order_id, used_at) VALUES (?, ?, ?, ?)",
                    (order["coupon_code"], int(order["user_id"]), order_id, now),
                )
            updated = dict(cur.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone())
            self._conn.commit()
            return {
                "order": updated,
                "qr_item": qr_items[0] if qr_items else None,
                "qr_items": qr_items,
                "remaining_stock": (999 if (is_manual_prod or is_xui_prod) else int(remaining)),
                "out_of_stock": (False if (is_manual_prod or is_xui_prod) else len(qr_items) < qty),
            }
        except Exception:
            self._conn.rollback()
            raise

    @offload_db
    def reject_manual_order(self, order_id: int, admin_id: int) -> dict[str, Any] | None:
        """AWAITING_APPROVAL -> REJECTED (atomic). None if the order was already decided."""
        now = _utc_now_ts()
        cur = self._conn.execute(
            "UPDATE orders SET status = 'REJECTED', reviewed_by = ?, reviewed_at = ? "
            "WHERE id = ? AND status = 'AWAITING_APPROVAL' AND payment_method = 'SELCOM_LIPA'",
            (admin_id, now, order_id),
        )
        self._conn.commit()
        if cur.rowcount <= 0:
            return None
        row = self._conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
        return dict(row) if row else None

    @offload_db
    def record_review_message(self, order_id: int, admin_id: int, message_id: int) -> None:
        self._conn.execute(
            "INSERT OR IGNORE INTO manual_review_msgs (order_id, admin_id, message_id) VALUES (?, ?, ?)",
            (order_id, admin_id, message_id),
        )
        self._conn.commit()

    @offload_db
    def request_new_proof(
        self, order_id: int, admin_id: int, extra_minutes: int = 60
    ) -> dict[str, Any] | None:
        now = _utc_now_ts()
        new_exp = now + max(15, int(extra_minutes)) * 60
        cur = self._conn.execute(
            "UPDATE orders SET status = 'PENDING', proof_file_id = NULL, proof_unique_id = NULL, "
            "customer_sms_text = NULL, proof_is_doc = 0, proof_submitted_at = NULL, reviewed_by = ?, reviewed_at = ?, "
            "expires_at = CASE WHEN expires_at > ? THEN expires_at ELSE ? END "
            "WHERE id = ? AND status = 'AWAITING_APPROVAL' AND payment_method = 'SELCOM_LIPA'",
            (admin_id, now, new_exp, new_exp, order_id),
        )
        self._conn.commit()
        if cur.rowcount <= 0:
            return None
        row = self._conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
        return dict(row) if row else None

    @offload_db
    def clear_review_messages(self, order_id: int) -> None:
        self._conn.execute("DELETE FROM manual_review_msgs WHERE order_id = ?", (order_id,))
        self._conn.commit()

    @offload_db
    def get_review_messages(self, order_id: int) -> list[tuple[int, int]]:
        rows = self._conn.execute(
            "SELECT admin_id, message_id FROM manual_review_msgs WHERE order_id = ?", (order_id,)
        ).fetchall()
        return [(int(r["admin_id"]), int(r["message_id"])) for r in rows]

    # ---------------------- Binance ID / TxID submission ----------------------

    @offload_db
    def set_user_binance_id(self, user_id: int, binance_id: str) -> bool:
        """Bind a Binance Pay ID exclusively to one user. Returns False if another user already owns it."""
        clean = (binance_id or "").strip()
        if not clean:
            return False
        cur = self._conn.cursor()
        try:
            if self._conn.in_transaction:
                logger.warning("Rolling back dangling SQLite transaction before BEGIN IMMEDIATE")
                self._conn.rollback()
            cur.execute("BEGIN IMMEDIATE")
            other = cur.execute(
                "SELECT user_id FROM users WHERE binance_id = ? AND user_id != ? LIMIT 1",
                (clean, int(user_id)),
            ).fetchone()
            if other:
                self._conn.rollback()
                return False
            cur.execute(
                "UPDATE users SET binance_id = ?, updated_at = ? WHERE user_id = ?",
                (clean, _utc_now_ts(), int(user_id)),
            )
            self._conn.commit()
            return True
        except Exception:
            self._conn.rollback()
            raise

    @offload_db
    def clear_order_submitted_tx(self, order_id: int) -> None:
        """Detach a mismatched TxID from an unpaid order so its real owner is never blocked by UNIQUE index."""
        self._conn.execute(
            "UPDATE orders SET submitted_tx_id = NULL WHERE id = ? AND tx_uid IS NULL",
            (int(order_id),),
        )
        self._conn.commit()

    @offload_db
    def submit_tx_to_order(
        self, order_id: int, user_id: int, key: str, grace_minutes: int = 120
    ) -> str:
        """Attach a customer-supplied TxID key to an open (or grace-window EXPIRED) order.
        -> 'ok' | 'same' | 'closed' | 'duplicate'."""
        cur = self._conn.cursor()
        try:
            if self._conn.in_transaction:
                self._conn.rollback()
            cur.execute("BEGIN IMMEDIATE")
            order = cur.execute(
                "SELECT * FROM orders WHERE id = ? AND user_id = ?", (int(order_id), int(user_id))
            ).fetchone()
            now = _utc_now_ts()
            grace_cutoff = now - max(0, int(grace_minutes)) * 60
            is_open = bool(
                order
                and order["tx_uid"] is None
                and (
                    order["status"] == "PENDING"
                    or (order["status"] == "EXPIRED" and int(grace_minutes) > 0 and int(order["expires_at"] or 0) > grace_cutoff)
                )
            )
            if not is_open:
                self._conn.rollback()
                return "closed"
            if (key.startswith("pay:") and order["payment_method"] != "BINANCE_PAY") or (
                not key.startswith("pay:") and order["payment_method"] != "BEP20"
            ):
                self._conn.rollback()
                return "closed"
            if order["submitted_tx_id"] == key:
                self._conn.rollback()
                return "same"
            if key.startswith("pay:"):
                used = (
                    cur.execute("SELECT 1 FROM used_transactions WHERE raw_tx_id = ?", (key[4:],)).fetchone()
                    or cur.execute("SELECT 1 FROM wallet_topups WHERE tx_id = ?", (key[4:],)).fetchone()
                    or cur.execute("SELECT 1 FROM wallet_topups WHERE submitted_tx_id = ?", (key,)).fetchone()
                )
            else:
                used = (
                    cur.execute("SELECT 1 FROM used_transactions WHERE tx_uid = ?", (f"CHAIN:{key}",)).fetchone()
                    or cur.execute("SELECT 1 FROM wallet_topups WHERE tx_uid = ?", (f"CHAIN:{key}",)).fetchone()
                    or cur.execute("SELECT 1 FROM wallet_topups WHERE submitted_tx_id = ?", (key,)).fetchone()
                )
            if used:
                self._conn.rollback()
                return "duplicate"
            cur.execute(
                "UPDATE orders SET submitted_tx_id = ?, submit_flag = NULL WHERE id = ? AND tx_uid IS NULL",
                (key, int(order_id)),
            )
            self._conn.commit()
            return "ok"
        except sqlite3.IntegrityError:
            self._conn.rollback()
            return "duplicate"
        except Exception:
            self._conn.rollback()
            raise

    @offload_db
    def set_order_submit_flag(self, order_id: int, flag: str | None) -> None:
        self._conn.execute("UPDATE orders SET submit_flag = ? WHERE id = ?", (flag, order_id))
        self._conn.commit()

    @offload_db
    def get_orders_with_submitted_tx(self, grace_minutes: int) -> list[dict[str, Any]]:
        cutoff = _utc_now_ts() - max(0, grace_minutes) * 60
        rows = self._conn.execute(
            """
            SELECT * FROM orders
            WHERE submitted_tx_id IS NOT NULL AND tx_uid IS NULL
              AND (status = 'PENDING' OR (status = 'EXPIRED' AND expires_at > ?))
            ORDER BY created_at ASC
            """,
            (cutoff,),
        ).fetchall()
        return [dict(r) for r in rows]

    @offload_db
    def get_abandoned_submitted_orders(self, grace_minutes: int) -> list[dict[str, Any]]:
        """EXPIRED orders with a TxID that never showed up on Binance and are now past the grace window."""
        cutoff = _utc_now_ts() - max(0, grace_minutes) * 60
        rows = self._conn.execute(
            """
            SELECT * FROM orders
            WHERE submitted_tx_id IS NOT NULL AND tx_uid IS NULL AND status = 'EXPIRED'
              AND expires_at <= ? AND COALESCE(submit_flag, '') != 'ABANDONED'
            """,
            (cutoff,),
        ).fetchall()
        return [dict(r) for r in rows]

    @offload_db
    def check_and_record_proof_dhash(
        self, dhash: str, order_id: int, order_code: str
    ) -> dict[str, Any] | None:
        """Check if a visually identical/near-identical proof image (64-bit dHash, Hamming <= 4)
        was used on another active/paid/rejected order or top-up, then record this dHash."""
        clean = (dhash or "").strip().lower()
        if len(clean) != 16:
            return None
        try:
            target_int = int(clean, 16)
        except ValueError:
            return None
        prev = self._conn.execute(
            """
            SELECT h.order_id, h.order_code,
                   COALESCE(o.status, t.status) AS status,
                   COALESCE(o.user_id, t.user_id) AS user_id
            FROM proof_hashes h
            LEFT JOIN orders o ON o.order_code = h.order_code
            LEFT JOIN wallet_topups t ON t.topup_code = h.order_code
            WHERE h.dhash = ? AND h.order_code != ?
              AND COALESCE(o.status, t.status) IN ('AWAITING_APPROVAL', 'PAID', 'PAID_NO_STOCK', 'REJECTED')
            ORDER BY h.created_at DESC
            LIMIT 1
            """,
            (clean, str(order_code)),
        ).fetchone()
        if prev is None:
            recent = self._conn.execute(
                """
                SELECT h.dhash, h.order_id, h.order_code,
                       COALESCE(o.status, t.status) AS status,
                       COALESCE(o.user_id, t.user_id) AS user_id
                FROM proof_hashes h
                LEFT JOIN orders o ON o.order_code = h.order_code
                LEFT JOIN wallet_topups t ON t.topup_code = h.order_code
                WHERE h.order_code != ?
                  AND COALESCE(o.status, t.status) IN ('AWAITING_APPROVAL', 'PAID', 'PAID_NO_STOCK', 'REJECTED')
                ORDER BY h.created_at DESC
                LIMIT 1500
                """,
                (str(order_code),),
            ).fetchall()
            for r in recent:
                try:
                    if (int(str(r["dhash"]), 16) ^ target_int).bit_count() <= 4:
                        prev = r
                        break
                except ValueError:
                    continue
        self._conn.execute(
            "INSERT OR IGNORE INTO proof_hashes (dhash, order_id, order_code, created_at) VALUES (?, ?, ?, ?)",
            (clean, int(order_id), str(order_code), _utc_now_ts()),
        )
        self._conn.commit()
        return dict(prev) if prev else None

    @offload_db
    def get_uncredited_referral_orders(self, limit: int = 20) -> list[dict[str, Any]]:
        """Paid orders of referred buyers whose referral commission was missed (e.g. crash before credit)."""
        rows = self._conn.execute(
            """
            SELECT o.*
            FROM orders o
            JOIN users u ON u.user_id = o.user_id
            JOIN products p ON p.id = o.product_id
            WHERE o.status = 'PAID'
              AND o.refunded_at IS NULL
              AND o.payment_method NOT IN ('REDEEM', 'WALLET')
              AND o.referral_credited = 0
              AND o.vendor_id IS NULL AND p.vendor_id IS NULL
              AND u.referred_by IS NOT NULL
              AND u.referred_by != o.user_id
            ORDER BY o.paid_at ASC
            LIMIT ?
            """,
            (int(limit),),
        ).fetchall()
        return [dict(r) for r in rows]

    @offload_db
    def refund_paid_no_stock_to_wallet_atomic(
        self, order_id: int, default_tzs_rate: int = 2700
    ) -> dict[str, Any] | None:
        """Atomically convert a PAID_NO_STOCK order into buyer Wallet credit (F4).
        Returns None if the order is no longer in PAID_NO_STOCK (double-tap safe)."""
        cur = self._conn.cursor()
        try:
            if self._conn.in_transaction:
                logger.warning("Rolling back dangling SQLite transaction before BEGIN IMMEDIATE")
                self._conn.rollback()
            cur.execute("BEGIN IMMEDIATE")
            order = cur.execute(
                "SELECT * FROM orders WHERE id = ? AND status = 'PAID_NO_STOCK' AND refunded_at IS NULL AND payment_method != 'REDEEM'",
                (int(order_id),),
            ).fetchone()
            if not order:
                self._conn.rollback()
                return None

            if order["payment_method"] in (SELCOM, "DALIPAY") and int(order["expected_amount_tzs"] or 0) > 0:
                r_row = cur.execute("SELECT value FROM bot_settings WHERE key = 'usdt_tzs_rate'").fetchone()
                try:
                    rate = int(r_row["value"]) if r_row and int(r_row["value"]) > 0 else int(default_tzs_rate)
                except (TypeError, ValueError):
                    rate = max(1, int(default_tzs_rate))
                refund_dec = (Decimal(int(order["expected_amount_tzs"])) / Decimal(rate)).quantize(
                    Decimal("0.01"), rounding=ROUND_CEILING
                )
                refund_units = _units(max(Decimal("0.01"), refund_dec))
                exp_cap = _units(order["expected_amount"]) if order["expected_amount"] else 0
                if exp_cap > 0 and refund_units > exp_cap:
                    refund_units = exp_cap
            else:
                refund_units = int(order["expected_amount_units"] or 0)
                if refund_units <= 0:
                    refund_units = _units(order["expected_amount"])
            if refund_units <= 0:
                self._conn.rollback()
                return None

            now = _utc_now_ts()
            upd = cur.execute(
                "UPDATE orders SET status = 'CANCELLED', submit_flag = 'REFUNDED_WALLET' "
                "WHERE id = ? AND status = 'PAID_NO_STOCK'",
                (int(order_id),),
            )
            if upd.rowcount != 1:
                self._conn.rollback()
                return None
            cur.execute(
                "UPDATE users SET wallet_units = wallet_units + ?, updated_at = ? WHERE user_id = ?",
                (refund_units, now, int(order["user_id"])),
            )
            cur.execute(
                "INSERT INTO wallet_transactions (user_id, amount_units, tx_type, reference, created_at) "
                "VALUES (?, ?, 'REFUND', ?, ?)",
                (int(order["user_id"]), refund_units, f"Refund #{order['order_code']} (Out of Stock)", now),
            )
            bal_row = cur.execute(
                "SELECT wallet_units FROM users WHERE user_id = ?", (int(order["user_id"]),)
            ).fetchone()
            updated_order = dict(cur.execute("SELECT * FROM orders WHERE id = ?", (int(order_id),)).fetchone())
            cur.execute(
                "UPDATE orders SET refunded_at = COALESCE(refunded_at, CAST(strftime('%s', 'now') AS INTEGER)) WHERE id = ?",
                (int(order_id),),
            )
            self._conn.commit()
            return {
                "order": updated_order,
                "refund_usdt": (Decimal(refund_units) / Decimal(10000)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP),
                "new_balance_usdt": (Decimal(int(bal_row["wallet_units"])) / Decimal(10000)).quantize(
                    Decimal("0.01"), rounding=ROUND_DOWN
                ),
            }
        except Exception:
            self._conn.rollback()
            raise

    @offload_db
    def list_unmatched_deposits(self, limit: int = 15) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            """
            SELECT rowid AS rid, tx_uid, raw_tx_id, source, amount, sender_info, tx_ts, first_seen_at, alerted_at
            FROM unmatched_deposits
            ORDER BY first_seen_at DESC
            LIMIT ?
            """,
            (int(limit),),
        ).fetchall()
        return [dict(r) for r in rows]

    @offload_db
    def dismiss_unmatched_deposit(self, rid: int) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT rowid AS rid, tx_uid, raw_tx_id, source, amount FROM unmatched_deposits WHERE rowid = ?",
            (int(rid),),
        ).fetchone()
        if not row:
            return None
        self._conn.execute("DELETE FROM unmatched_deposits WHERE rowid = ?", (int(rid),))
        self._conn.commit()
        return dict(row)

    # ---------------------- Reports & Backup ----------------------

    @offload_db
    def get_sales_report(self) -> dict[str, Any]:
        """All money sums are done by SQLite on integer units (USDT x 10000). REDEEM orders are free
        claims, so they are counted separately and never add to revenue."""
        cur = self._conn.cursor()
        day_ts = _day_start_ts()
        month_ts = _month_start_ts()
        paid = "status IN ('PAID', 'PAID_NO_STOCK') AND refunded_at IS NULL AND COALESCE(stats_cleared, 0) = 0 AND replacement_for_order_id IS NULL"

        def _agg(since_ts: int | None) -> tuple[int, Decimal]:
            sql = (
                f"SELECT COUNT(*), COALESCE(SUM(expected_amount_units), 0) FROM orders "
                f"WHERE {paid} AND payment_method NOT IN ('REDEEM', 'SELCOM_LIPA', 'DALIPAY')"
            )
            args: tuple[Any, ...] = ()
            if since_ts is not None:
                sql += " AND paid_at >= ?"
                args = (since_ts,)
            n, units = cur.execute(sql, args).fetchone()
            return int(n), Decimal(int(units)) / Decimal(10000)

        today_cnt, today_sum = _agg(day_ts)
        month_cnt, month_sum = _agg(month_ts)
        all_cnt, all_sum = _agg(None)

        by_method: dict[str, tuple[int, Decimal]] = {}
        for r in cur.execute(
            f"SELECT payment_method, COUNT(*) AS cnt, COALESCE(SUM(expected_amount_units), 0) AS units "
            f"FROM orders WHERE {paid} AND payment_method NOT IN ('SELCOM_LIPA', 'DALIPAY') GROUP BY payment_method"
        ).fetchall():
            by_method[r["payment_method"]] = (int(r["cnt"]), Decimal(int(r["units"])) / Decimal(10000))

        # TZS (Selcom Lipa) revenue is summed on its own: it must never be mixed into the USDT totals.
        def _agg_tzs(since_ts: int | None) -> tuple[int, int]:
            sql = (
                f"SELECT COUNT(*), COALESCE(SUM(expected_amount_tzs), 0) FROM orders "
                f"WHERE {paid} AND payment_method IN ('SELCOM_LIPA', 'DALIPAY')"
            )
            args: tuple[Any, ...] = ()
            if since_ts is not None:
                sql += " AND paid_at >= ?"
                args = (since_ts,)
            n, tzs = cur.execute(sql, args).fetchone()
            return int(n), int(tzs)

        tzs_today_cnt, tzs_today = _agg_tzs(day_ts)
        tzs_month_cnt, tzs_month = _agg_tzs(month_ts)
        tzs_all_cnt, tzs_all = _agg_tzs(None)
        awaiting_cnt = cur.execute(
            "SELECT COUNT(*) FROM orders WHERE status = 'AWAITING_APPROVAL'"
        ).fetchone()[0]

        redeem_total = cur.execute(
            f"SELECT COUNT(*) FROM orders WHERE {paid} AND payment_method = 'REDEEM'"
        ).fetchone()[0]
        redeem_today = cur.execute(
            f"SELECT COUNT(*) FROM orders WHERE {paid} AND payment_method = 'REDEEM' AND paid_at >= ?",
            (day_ts,),
        ).fetchone()[0]

        top_products = [
            (r["product_name_snapshot"], int(r["cnt"]))
            for r in cur.execute(
                f"""
                SELECT product_name_snapshot, COUNT(*) AS cnt FROM orders
                WHERE {paid} GROUP BY product_name_snapshot ORDER BY cnt DESC LIMIT 5
                """
            ).fetchall()
        ]

        users_total = cur.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        pending_cnt = cur.execute("SELECT COUNT(*) FROM orders WHERE status = 'PENDING'").fetchone()[0]
        no_stock_cnt = cur.execute("SELECT COUNT(*) FROM orders WHERE status = 'PAID_NO_STOCK'").fetchone()[0]
        avail_stock_total = cur.execute(
            "SELECT COUNT(*) FROM qr_stock WHERE status = 'AVAILABLE' AND disabled = 0 AND reserve_for_redeem = 0 AND (expires_at IS NULL OR expires_at > CAST(strftime('%s','now') AS INTEGER))"
        ).fetchone()[0]
        reserved_total = cur.execute(
            "SELECT COUNT(*) FROM qr_stock WHERE status = 'AVAILABLE' AND disabled = 0 AND reserve_for_redeem = 1"
        ).fetchone()[0]

        v_row = cur.execute(
            f"""
            SELECT
                COUNT(*) AS v_cnt,
                COALESCE(SUM(CASE WHEN o.payment_method NOT IN ('SELCOM_LIPA', 'DALIPAY') THEN o.expected_amount_units ELSE 0 END), 0) AS v_gmv_u,
                COALESCE(SUM(CASE WHEN o.payment_method IN ('SELCOM_LIPA', 'DALIPAY') THEN COALESCE(o.expected_amount_tzs, 0) ELSE 0 END), 0) AS v_gmv_tzs,
                COALESCE(SUM(COALESCE(o.vendor_commission_units, 0)), 0) AS v_comm_u
            FROM orders o
            LEFT JOIN products p ON p.id = o.product_id
            WHERE o.status IN ('PAID', 'PAID_NO_STOCK') AND o.refunded_at IS NULL AND COALESCE(o.stats_cleared, 0) = 0 AND o.replacement_for_order_id IS NULL AND o.payment_method != 'REDEEM'
              AND (o.vendor_id IS NOT NULL OR p.vendor_id IS NOT NULL)
            """
        ).fetchone()
        return {
            "vendor_sales_count": int(v_row["v_cnt"] or 0),
            "vendor_gmv_usdt": Decimal(int(v_row["v_gmv_u"] or 0)) / Decimal(10000),
            "vendor_gmv_tzs": int(v_row["v_gmv_tzs"] or 0),
            "vendor_commission_usdt": Decimal(int(v_row["v_comm_u"] or 0)) / Decimal(10000),
            "today_count": today_cnt,
            "today_usdt": today_sum,
            "month_count": month_cnt,
            "month_usdt": month_sum,
            "all_count": all_cnt,
            "all_usdt": all_sum,
            "by_method": by_method,
            "tzs_today_count": tzs_today_cnt,
            "tzs_today": tzs_today,
            "tzs_month_count": tzs_month_cnt,
            "tzs_month": tzs_month,
            "tzs_all_count": tzs_all_cnt,
            "tzs_all": tzs_all,
            "awaiting_count": int(awaiting_cnt),
            "redeem_count": int(redeem_total),
            "redeem_today": int(redeem_today),
            "top_products": top_products,
            "users_total": int(users_total),
            "pending_count": int(pending_cnt),
            "no_stock_count": int(no_stock_cnt),
            "avail_stock_total": int(avail_stock_total),
            "reserved_total": int(reserved_total),
        }

    @offload_db
    def log_audit(
        self,
        actor_id: int,
        actor_role: str,
        action: str,
        target: str = "",
        details: str = "",
    ) -> None:
        role = (actor_role or "OWNER").upper()[:16]
        act = (action or "UNKNOWN").upper()[:64]
        tgt = (target or "").strip()[:120]
        det = (details or "").strip()[:300]
        self._conn.execute(
            "INSERT INTO audit_logs (actor_id, actor_role, action, target, details, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (int(actor_id), role, act, tgt, det, _utc_now_ts()),
        )
        self._conn.commit()

    @offload_db
    def list_audit_logs(self, limit: int = 10, offset: int = 0) -> tuple[list[dict[str, Any]], int]:
        total = int(self._conn.execute("SELECT COUNT(*) FROM audit_logs").fetchone()[0])
        rows = self._conn.execute(
            "SELECT * FROM audit_logs ORDER BY id DESC LIMIT ? OFFSET ?",
            (int(limit), max(0, int(offset))),
        ).fetchall()
        return [dict(r) for r in rows], total

    @offload_db
    def get_broadcast_counts(self) -> dict[str, int]:
        cur = self._conn.cursor()
        all_cnt = int(
            cur.execute(
                "SELECT COUNT(*) FROM users WHERE COALESCE(is_banned, 0) = 0 AND COALESCE(is_blocked, 0) = 0"
            ).fetchone()[0]
        )
        buyers_cnt = int(
            cur.execute(
                "SELECT COUNT(DISTINCT u.user_id) FROM users u "
                "JOIN orders o ON o.user_id = u.user_id "
                "WHERE COALESCE(u.is_banned, 0) = 0 AND COALESCE(u.is_blocked, 0) = 0 "
                "AND o.status IN ('PAID', 'PAID_NO_STOCK')"
            ).fetchone()[0]
        )
        sw_cnt = int(
            cur.execute(
                "SELECT COUNT(*) FROM users WHERE COALESCE(is_banned, 0) = 0 AND COALESCE(is_blocked, 0) = 0 AND lang = 'sw'"
            ).fetchone()[0]
        )
        en_cnt = int(
            cur.execute(
                "SELECT COUNT(*) FROM users WHERE COALESCE(is_banned, 0) = 0 AND COALESCE(is_blocked, 0) = 0 AND lang = 'en'"
            ).fetchone()[0]
        )
        return {"ALL": all_cnt, "BUYERS": buyers_cnt, "SW": sw_cnt, "EN": en_cnt}

    @offload_db
    def get_broadcast_recipients(self, segment: str) -> list[int]:
        seg = (segment or "ALL").upper()
        cur = self._conn.cursor()
        if seg == "BUYERS":
            rows = cur.execute(
                "SELECT DISTINCT u.user_id FROM users u "
                "JOIN orders o ON o.user_id = u.user_id "
                "WHERE COALESCE(u.is_banned, 0) = 0 AND COALESCE(u.is_blocked, 0) = 0 "
                "AND o.status IN ('PAID', 'PAID_NO_STOCK') "
                "ORDER BY u.user_id ASC"
            ).fetchall()
        elif seg == "SW":
            rows = cur.execute(
                "SELECT user_id FROM users WHERE COALESCE(is_banned, 0) = 0 AND COALESCE(is_blocked, 0) = 0 "
                "AND lang = 'sw' ORDER BY user_id ASC"
            ).fetchall()
        elif seg == "EN":
            rows = cur.execute(
                "SELECT user_id FROM users WHERE COALESCE(is_banned, 0) = 0 AND COALESCE(is_blocked, 0) = 0 "
                "AND lang = 'en' ORDER BY user_id ASC"
            ).fetchall()
        else:
            rows = cur.execute(
                "SELECT user_id FROM users WHERE COALESCE(is_banned, 0) = 0 AND COALESCE(is_blocked, 0) = 0 "
                "ORDER BY user_id ASC"
            ).fetchall()
        _tg_only_recips = [int(r["user_id"]) for r in rows]
        return [int(_u) for _u in (_tg_only_recips or []) if int(_u) > 0]

    @offload_db
    def get_abandoned_orders_to_nudge(
        self,
        min_age_seconds: int = 600,
        min_remaining_seconds: int = 60,
        max_age_seconds: int | None = 3300,
    ) -> list[dict[str, Any]]:
        now = _utc_now_ts()
        sql = """
            SELECT o.*, COALESCE(u.lang, 'en') AS lang
            FROM orders o
            LEFT JOIN users u ON u.user_id = o.user_id
            WHERE o.status = 'PENDING'
              AND o.payment_method IN ('BINANCE_PAY', 'BEP20', 'SELCOM_LIPA', 'DALIPAY')
              AND o.submitted_tx_id IS NULL
              AND o.proof_file_id IS NULL
              AND COALESCE(o.customer_sms_text, '') = ''
              AND NOT (o.payment_method = 'DALIPAY' AND COALESCE(o.dalipay_uuid, '') != ''
                       AND LOWER(COALESCE(o.dalipay_status, '')) IN ('processing', 'pending', 'initiated', 'queued'))
              AND o.nudge_sent_at IS NULL
              AND o.created_at <= ?
              AND o.expires_at > ?
              AND COALESCE(u.is_banned, 0) = 0
        """
        params: list[Any] = [now - int(min_age_seconds), now + int(min_remaining_seconds)]
        if max_age_seconds is not None and int(max_age_seconds) >= int(min_age_seconds):
            sql += " AND o.created_at >= ?"
            params.append(now - int(max_age_seconds))
        sql += " ORDER BY o.created_at ASC LIMIT 25"
        rows = self._conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    @offload_db
    def mark_order_nudged(self, order_id: int) -> bool:
        cur = self._conn.execute(
            "UPDATE orders SET nudge_sent_at = ? "
            "WHERE id = ? AND status = 'PENDING' AND nudge_sent_at IS NULL "
            "AND submitted_tx_id IS NULL AND proof_file_id IS NULL "
            "AND COALESCE(customer_sms_text, '') = ''",
            (_utc_now_ts(), int(order_id)),
        )
        self._conn.commit()
        return cur.rowcount > 0

    @offload_db
    def get_sales_rows_for_export(self, period: str = "all") -> list[dict[str, Any]]:
        """Return paid orders joined with user info for CSV export (today / month / all)."""
        p = (period or "all").lower()
        since: int | None = None
        if p == "today":
            since = _day_start_ts()
        elif p == "month":
            since = _month_start_ts()
        sql = (
            "SELECT o.*, u.username, u.full_name "
            "FROM orders o "
            "LEFT JOIN users u ON u.user_id = o.user_id "
            "WHERE o.status IN ('PAID', 'PAID_NO_STOCK') AND COALESCE(o.stats_cleared, 0) = 0"
        )
        params: list[Any] = []
        if since is not None:
            sql += " AND o.paid_at >= ?"
            params.append(since)
        sql += " ORDER BY COALESCE(o.paid_at, o.created_at) DESC, o.id DESC"
        rows = self._conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def _quick_check_sync(self) -> str:
        if self.db_path == ":memory:":
            return "ok"
        c = sqlite3.connect(self.db_path, timeout=10.0)
        try:
            c.execute("PRAGMA busy_timeout=5000")
            c.execute("PRAGMA temp_store=MEMORY")
            c.execute("PRAGMA query_only=ON")
            row = c.execute("PRAGMA quick_check").fetchone()
            return str(row[0]) if row else "unknown"
        finally:
            c.close()

    async def get_health_summary(self) -> dict[str, Any]:
        try:
            integrity = await asyncio.to_thread(self._quick_check_sync)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Off-loop quick_check failed (%s), falling back to main conn", exc)
            try:
                def _fallback_qc() -> str:
                    row = self._conn.execute("PRAGMA quick_check").fetchone()
                    return str(row[0]) if row else "unknown"
                integrity = await self._run_db(_fallback_qc)
            except Exception as exc2:  # noqa: BLE001
                integrity = f"error: {type(exc2).__name__}"

        def _counts_sync() -> dict[str, Any]:
            cur = self._conn.cursor()
            users = int(cur.execute("SELECT COUNT(*) FROM users").fetchone()[0])
            orders = int(cur.execute("SELECT COUNT(*) FROM orders").fetchone()[0])
            avail = int(
                cur.execute(
                    "SELECT COUNT(*) FROM qr_stock WHERE status = 'AVAILABLE' AND disabled = 0 AND reserve_for_redeem = 0 AND (expires_at IS NULL OR expires_at > CAST(strftime('%s','now') AS INTEGER))"
                ).fetchone()[0]
            )
            return {"integrity": integrity, "users": users, "orders": orders, "avail_stock": avail}

        return await self._run_db(_counts_sync)

    def _backup_sync(self, dst_path: str) -> None:
        """Runs in a worker thread. Uses its OWN read connection (WAL: readers never block writers)."""
        src = sqlite3.connect(self.db_path, timeout=30.0)
        dst = sqlite3.connect(dst_path)
        try:
            src.backup(dst)
            result = dst.execute("PRAGMA integrity_check").fetchone()[0]
            if result != "ok":
                raise RuntimeError(f"Backup snapshot failed integrity_check: {result}")
        finally:
            dst.close()
            src.close()

    async def create_online_backup(self) -> str:
        """Consistent snapshot of the live DB, built OFF the event loop so the bot never freezes."""
        bak_dir = os.path.dirname(os.path.abspath(self.db_path)) if self.db_path != ":memory:" else None
        fd, tmp_path = tempfile.mkstemp(prefix=".esim_backup_", suffix=".db", dir=bak_dir)
        os.close(fd)
        try:
            await asyncio.to_thread(self._backup_sync, tmp_path)
        except Exception:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
            raise
        return tmp_path

    # ---- Wave 11: Auto-Lipa Namba (Selcom Pay) SMS Receipts ----

    @offload_db
    def record_selcom_sms(self, parsed: dict[str, Any], raw_text: str) -> int | None:
        cur = self._conn.execute(
            """
            INSERT OR IGNORE INTO selcom_sms_receipts
                (trans_id, ref_id, merchant_no, amount_tzs, channel, payer, raw_text, status, received_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, 'RECEIVED', ?)
            """,
            (
                str(parsed["trans_id"]).strip().upper(),
                str(parsed.get("ref_id") or ""),
                str(parsed.get("merchant") or ""),
                int(parsed["amount_tzs"]),
                str(parsed.get("channel") or ""),
                str(parsed.get("payer") or ""),
                str(raw_text or "")[:1000],
                _utc_now_ts(),
            ),
        )
        self._conn.commit()
        if cur.rowcount <= 0:
            return None
        return int(cur.lastrowid)

    @offload_db
    def update_selcom_sms_receipt(
        self,
        receipt_id: int,
        status: str,
        matched_order_id: int | None = None,
        matched_topup_id: int | None = None,
    ) -> bool:
        cur = self._conn.execute(
            """
            UPDATE selcom_sms_receipts
            SET status = ?,
                matched_order_id = COALESCE(?, matched_order_id),
                matched_topup_id = COALESCE(?, matched_topup_id)
            WHERE id = ? AND status != 'MATCHED'
            """,
            (status, matched_order_id, matched_topup_id, int(receipt_id)),
        )
        self._conn.commit()
        return cur.rowcount > 0

    @offload_db
    def get_selcom_sms_receipt(self, receipt_id: int) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT * FROM selcom_sms_receipts WHERE id = ?", (int(receipt_id),)
        ).fetchone()
        return dict(row) if row else None

    @offload_db
    def list_recent_selcom_sms(self, limit: int = 8) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM selcom_sms_receipts ORDER BY id DESC LIMIT ?", (int(limit),)
        ).fetchall()
        return [dict(r) for r in rows]

    @offload_db
    def find_matching_selcom_orders(self, amount_tzs: int, grace_minutes: int = 120) -> list[dict[str, Any]]:
        now = _utc_now_ts()
        grace_cutoff = now - max(0, int(grace_minutes)) * 60
        rows = self._conn.execute(
            """
            SELECT * FROM orders
            WHERE payment_method = 'SELCOM_LIPA'
              AND expected_amount_tzs = ?
              AND tx_uid IS NULL
              AND (
                  status IN ('PENDING', 'AWAITING_APPROVAL')
                  OR (status = 'EXPIRED' AND expires_at >= ?)
              )
            ORDER BY created_at DESC
            LIMIT 10
            """,
            (int(amount_tzs), grace_cutoff),
        ).fetchall()
        return [dict(r) for r in rows]

    @offload_db
    def find_matching_selcom_topups(self, amount_tzs: int, grace_minutes: int = 120) -> list[dict[str, Any]]:
        now = _utc_now_ts()
        grace_cutoff = now - max(0, int(grace_minutes)) * 60
        rows = self._conn.execute(
            """
            SELECT * FROM wallet_topups
            WHERE payment_method = 'SELCOM_LIPA'
              AND expected_amount_tzs = ?
              AND tx_uid IS NULL
              AND (
                  status IN ('PENDING', 'AWAITING_APPROVAL')
                  OR (status = 'EXPIRED' AND expires_at >= ?)
              )
            ORDER BY created_at DESC
            LIMIT 10
            """,
            (int(amount_tzs), grace_cutoff),
        ).fetchall()
        return [dict(r) for r in rows]

    @offload_db
    def prepare_selcom_order_for_sms_approval(self, order_id: int, grace_minutes: int = 120) -> bool:
        now = _utc_now_ts()
        grace_cutoff = now - max(0, int(grace_minutes)) * 60
        cur = self._conn.execute(
            """
            UPDATE orders
            SET status = 'AWAITING_APPROVAL'
            WHERE id = ?
              AND payment_method = 'SELCOM_LIPA'
              AND (
                  status IN ('PENDING', 'AWAITING_APPROVAL')
                  OR (status = 'EXPIRED' AND expires_at >= ?)
              )
            """,
            (int(order_id), grace_cutoff),
        )
        self._conn.commit()
        return cur.rowcount > 0

    @offload_db
    def attach_selcom_sms_to_order(self, order_id: int, trans_id: str) -> None:
        self._conn.execute(
            "UPDATE orders SET tx_id = ?, tx_uid = ? WHERE id = ? AND tx_uid IS NULL",
            (str(trans_id), f"SELCOM_SMS:{trans_id}", int(order_id)),
        )
        self._conn.commit()


    @offload_db
    def find_unmatched_selcom_sms_by_amount(
        self, amount_tzs: int, since_ts: int = 0
    ) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            """
            SELECT * FROM selcom_sms_receipts
            WHERE amount_tzs = ?
              AND status IN ('RECEIVED', 'UNMATCHED', 'AMBIGUOUS', 'LOGGED_AUTO_OFF')
              AND matched_order_id IS NULL
              AND matched_topup_id IS NULL
              AND received_at >= ?
            ORDER BY id DESC
            LIMIT 30
            """,
            (int(amount_tzs), int(since_ts)),
        ).fetchall()
        return [dict(r) for r in rows]

    @offload_db
    def save_order_customer_sms(
        self,
        order_id: int,
        user_id: int,
        sms_text: str,
        max_awaiting: int = 2,
        grace_minutes: int = 120,
    ) -> str:
        import re as _re
        clean = " ".join((sms_text or "").strip().split())
        if not clean:
            return "invalid"
        m_tx = _re.search(r"(?i)\bTransID\s+([A-Za-z0-9_-]{6,64})\b", clean)
        tx_up = m_tx.group(1).strip().upper() if m_tx else ""
        now = _utc_now_ts()
        grace_cutoff = now - max(0, int(grace_minutes)) * 60
        cur = self._conn.cursor()
        try:
            if self._conn.in_transaction:
                self._conn.rollback()
            cur.execute("BEGIN IMMEDIATE")
            row = cur.execute("SELECT * FROM orders WHERE id = ?", (int(order_id),)).fetchone()
            if not row or int(row["user_id"]) != int(user_id) or row["payment_method"] != "SELCOM_LIPA":
                self._conn.rollback()
                return "closed"
            status = row["status"]
            grace_ok = status == "EXPIRED" and int(row["expires_at"] or 0) >= grace_cutoff
            if status != "PENDING" and not grace_ok:
                self._conn.rollback()
                return "closed"
            dup = cur.execute(
                """
                SELECT id FROM orders
                WHERE id != ?
                  AND customer_sms_text = ?
                  AND status IN ('PAID', 'PAID_NO_STOCK', 'AWAITING_APPROVAL')
                LIMIT 1
                """,
                (int(order_id), clean),
            ).fetchone()
            dup_t = cur.execute(
                """
                SELECT id FROM wallet_topups
                WHERE customer_sms_text = ?
                  AND status IN ('PAID', 'AWAITING_APPROVAL')
                LIMIT 1
                """,
                (clean,),
            ).fetchone()
            tx_dup = False
            if tx_up:
                tx_uid = f"SELCOM_SMS:{tx_up}"
                tx_esc = tx_up.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
                tx_dup = bool(
                    cur.execute("SELECT 1 FROM selcom_sms_receipts WHERE UPPER(trans_id) = ? AND status = 'MATCHED' LIMIT 1", (tx_up,)).fetchone()
                    or cur.execute("SELECT 1 FROM used_transactions WHERE UPPER(tx_uid) = ? LIMIT 1", (tx_uid,)).fetchone()
                    or cur.execute(
                        "SELECT 1 FROM orders WHERE id != ? AND status IN ('PAID', 'PAID_NO_STOCK', 'AWAITING_APPROVAL') "
                        "AND (UPPER(COALESCE(tx_id,'')) = ? OR UPPER(COALESCE(tx_uid,'')) = ? OR UPPER(COALESCE(customer_sms_text,'')) LIKE ? ESCAPE '\\') LIMIT 1",
                        (int(order_id), tx_up, tx_uid, f"%TRANSID {tx_esc}%"),
                    ).fetchone()
                    or cur.execute(
                        "SELECT 1 FROM wallet_topups WHERE status IN ('PAID', 'AWAITING_APPROVAL') "
                        "AND (UPPER(COALESCE(tx_id,'')) = ? OR UPPER(COALESCE(tx_uid,'')) = ? OR UPPER(COALESCE(customer_sms_text,'')) LIKE ? ESCAPE '\\') LIMIT 1",
                        (tx_up, tx_uid, f"%TRANSID {tx_esc}%"),
                    ).fetchone()
                )
            if dup or dup_t or tx_dup:
                self._conn.rollback()
                return "duplicate"
            aw_o = cur.execute(
                "SELECT COUNT(*) FROM orders WHERE user_id = ? AND status = 'AWAITING_APPROVAL'",
                (int(user_id),),
            ).fetchone()[0]
            aw_t = cur.execute(
                "SELECT COUNT(*) FROM wallet_topups WHERE user_id = ? AND status = 'AWAITING_APPROVAL'",
                (int(user_id),),
            ).fetchone()[0]
            if (aw_o + aw_t) >= int(max_awaiting):
                self._conn.rollback()
                return "limit"
            upd = cur.execute(
                """
                UPDATE orders
                SET customer_sms_text = ?,
                    proof_submitted_at = ?,
                    status = 'AWAITING_APPROVAL'
                WHERE id = ? AND status IN ('PENDING', 'EXPIRED')
                """,
                (clean, now, int(order_id)),
            )
            if upd.rowcount != 1:
                self._conn.rollback()
                return "closed"
            self._conn.commit()
            return "ok"
        except Exception:
            self._conn.rollback()
            raise

    @offload_db
    def save_topup_customer_sms(
        self,
        topup_id: int,
        user_id: int,
        sms_text: str,
        max_awaiting: int = 2,
        grace_minutes: int = 120,
    ) -> str:
        import re as _re
        clean = " ".join((sms_text or "").strip().split())
        if not clean:
            return "invalid"
        m_tx = _re.search(r"(?i)\bTransID\s+([A-Za-z0-9_-]{6,64})\b", clean)
        tx_up = m_tx.group(1).strip().upper() if m_tx else ""
        now = _utc_now_ts()
        grace_cutoff = now - max(0, int(grace_minutes)) * 60
        cur = self._conn.cursor()
        try:
            if self._conn.in_transaction:
                self._conn.rollback()
            cur.execute("BEGIN IMMEDIATE")
            row = cur.execute("SELECT * FROM wallet_topups WHERE id = ?", (int(topup_id),)).fetchone()
            if not row or int(row["user_id"]) != int(user_id) or row["payment_method"] != "SELCOM_LIPA":
                self._conn.rollback()
                return "closed"
            status = row["status"]
            grace_ok = status == "EXPIRED" and int(row["expires_at"] or 0) >= grace_cutoff
            if status != "PENDING" and not grace_ok:
                self._conn.rollback()
                return "closed"
            dup = cur.execute(
                """
                SELECT id FROM wallet_topups
                WHERE id != ?
                  AND customer_sms_text = ?
                  AND status IN ('PAID', 'AWAITING_APPROVAL')
                LIMIT 1
                """,
                (int(topup_id), clean),
            ).fetchone()
            dup_o = cur.execute(
                """
                SELECT id FROM orders
                WHERE customer_sms_text = ?
                  AND status IN ('PAID', 'PAID_NO_STOCK', 'AWAITING_APPROVAL')
                LIMIT 1
                """,
                (clean,),
            ).fetchone()
            tx_dup = False
            if tx_up:
                tx_uid = f"SELCOM_SMS:{tx_up}"
                tx_esc = tx_up.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
                tx_dup = bool(
                    cur.execute("SELECT 1 FROM selcom_sms_receipts WHERE UPPER(trans_id) = ? AND status = 'MATCHED' LIMIT 1", (tx_up,)).fetchone()
                    or cur.execute("SELECT 1 FROM used_transactions WHERE UPPER(tx_uid) = ? LIMIT 1", (tx_uid,)).fetchone()
                    or cur.execute(
                        "SELECT 1 FROM orders WHERE status IN ('PAID', 'PAID_NO_STOCK', 'AWAITING_APPROVAL') "
                        "AND (UPPER(COALESCE(tx_id,'')) = ? OR UPPER(COALESCE(tx_uid,'')) = ? OR UPPER(COALESCE(customer_sms_text,'')) LIKE ? ESCAPE '\\') LIMIT 1",
                        (tx_up, tx_uid, f"%TRANSID {tx_esc}%"),
                    ).fetchone()
                    or cur.execute(
                        "SELECT 1 FROM wallet_topups WHERE id != ? AND status IN ('PAID', 'AWAITING_APPROVAL') "
                        "AND (UPPER(COALESCE(tx_id,'')) = ? OR UPPER(COALESCE(tx_uid,'')) = ? OR UPPER(COALESCE(customer_sms_text,'')) LIKE ? ESCAPE '\\') LIMIT 1",
                        (int(topup_id), tx_up, tx_uid, f"%TRANSID {tx_esc}%"),
                    ).fetchone()
                )
            if dup or dup_o or tx_dup:
                self._conn.rollback()
                return "duplicate"
            aw_o = cur.execute(
                "SELECT COUNT(*) FROM orders WHERE user_id = ? AND status = 'AWAITING_APPROVAL'",
                (int(user_id),),
            ).fetchone()[0]
            aw_t = cur.execute(
                "SELECT COUNT(*) FROM wallet_topups WHERE user_id = ? AND status = 'AWAITING_APPROVAL'",
                (int(user_id),),
            ).fetchone()[0]
            if (aw_o + aw_t) >= int(max_awaiting):
                self._conn.rollback()
                return "limit"
            upd = cur.execute(
                """
                UPDATE wallet_topups
                SET customer_sms_text = ?,
                    proof_submitted_at = ?,
                    status = 'AWAITING_APPROVAL'
                WHERE id = ? AND status IN ('PENDING', 'EXPIRED')
                """,
                (clean, now, int(topup_id)),
            )
            if upd.rowcount != 1:
                self._conn.rollback()
                return "closed"
            self._conn.commit()
            return "ok"
        except Exception:
            self._conn.rollback()
            raise


    @offload_db
    def is_selcom_trans_id_used(
        self,
        trans_id: str,
        exclude_order_id: int | None = None,
        exclude_topup_id: int | None = None,
    ) -> bool:
        tx = (trans_id or "").strip().upper()
        if not tx:
            return False
        tx_uid = f"SELCOM_SMS:{tx}"
        tx_esc = tx.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        cur = self._conn.cursor()
        row = cur.execute(
            """
            SELECT id FROM selcom_sms_receipts
            WHERE UPPER(trans_id) = ?
              AND status = 'MATCHED'
            LIMIT 1
            """,
            (tx,),
        ).fetchone()
        if row:
            return True
        ex_o = int(exclude_order_id) if exclude_order_id is not None else -1
        row_o = cur.execute(
            """
            SELECT id FROM orders
            WHERE id != ?
              AND status IN ('PAID', 'PAID_NO_STOCK', 'AWAITING_APPROVAL')
              AND (
                  UPPER(COALESCE(tx_id, '')) = ?
                  OR UPPER(COALESCE(tx_uid, '')) = ?
                  OR UPPER(COALESCE(customer_sms_text, '')) LIKE ? ESCAPE '\\'
              )
            LIMIT 1
            """,
            (ex_o, tx, tx_uid, f"%{tx_esc}%"),
        ).fetchone()
        if row_o:
            return True
        ex_t = int(exclude_topup_id) if exclude_topup_id is not None else -1
        try:
            row_t = cur.execute(
                """
                SELECT id FROM wallet_topups
                WHERE id != ?
                  AND status IN ('PAID', 'AWAITING_APPROVAL')
                  AND (
                      UPPER(COALESCE(tx_id, '')) = ?
                      OR UPPER(COALESCE(tx_uid, '')) = ?
                      OR UPPER(COALESCE(customer_sms_text, '')) LIKE ? ESCAPE '\\'
                  )
                LIMIT 1
                """,
                (ex_t, tx, tx_uid, f"%{tx_esc}%"),
            ).fetchone()
            if row_t:
                return True
        except sqlite3.OperationalError:
            pass
        return False

    @offload_db
    def save_pending_order_customer_sms(
        self, order_id: int, user_id: int, sms_text: str, grace_minutes: int = 120
    ) -> None:
        clean = " ".join((sms_text or "").strip().split())
        if not clean:
            return
        grace_cutoff = _utc_now_ts() - max(0, int(grace_minutes)) * 60
        self._conn.execute(
            """
            UPDATE orders
            SET customer_sms_text = ?
            WHERE id = ? AND user_id = ?
              AND (status = 'PENDING' OR (status = 'EXPIRED' AND expires_at >= ?))
            """,
            (clean, int(order_id), int(user_id), grace_cutoff),
        )
        self._conn.commit()

    @offload_db
    def save_pending_topup_customer_sms(
        self, topup_id: int, user_id: int, sms_text: str, grace_minutes: int = 120
    ) -> None:
        clean = " ".join((sms_text or "").strip().split())
        if not clean:
            return
        grace_cutoff = _utc_now_ts() - max(0, int(grace_minutes)) * 60
        self._conn.execute(
            """
            UPDATE wallet_topups
            SET customer_sms_text = ?
            WHERE id = ? AND user_id = ?
              AND (status = 'PENDING' OR (status = 'EXPIRED' AND expires_at >= ?))
            """,
            (clean, int(topup_id), int(user_id), grace_cutoff),
        )
        self._conn.commit()

    @offload_db
    def prepare_selcom_topup_for_sms_approval(self, topup_id: int, grace_minutes: int = 120) -> bool:
        now = _utc_now_ts()
        grace_cutoff = now - max(0, int(grace_minutes)) * 60
        cur = self._conn.execute(
            """
            UPDATE wallet_topups
            SET status = 'AWAITING_APPROVAL'
            WHERE id = ?
              AND payment_method = 'SELCOM_LIPA'
              AND (
                  status IN ('PENDING', 'AWAITING_APPROVAL')
                  OR (status = 'EXPIRED' AND expires_at >= ?)
              )
            """,
            (int(topup_id), grace_cutoff),
        )
        self._conn.commit()
        return cur.rowcount > 0

    @offload_db
    def ping(self) -> bool:
        row = self._conn.execute("SELECT 1").fetchone()
        return bool(row and row[0] == 1)

    @offload_db
    def get_ledger_integrity(self) -> dict[str, Any]:
        """F2: Fast read-only financial & inventory invariant audit."""
        cur = self._conn.cursor()
        now = _utc_now_ts()
        neg_wallets = int(cur.execute("SELECT COUNT(*) FROM users WHERE wallet_units < 0").fetchone()[0])
        paid_missing_stock = int(
            cur.execute(
                """
                SELECT COUNT(*) FROM orders o LEFT JOIN products xp ON xp.id = o.product_id 
                WHERE o.status = 'PAID'
                  AND COALESCE(o.fulfillment_mode, 'AUTO') != 'MANUAL'
                  AND COALESCE(o.is_gift, 0) = 0
                  AND COALESCE(xp.product_type, 'ESIM') != 'XUI' AND o.renew_target_order_id IS NULL AND NOT EXISTS (SELECT 1 FROM qr_stock q WHERE q.order_id = o.id AND q.status = 'SOLD')
                """
            ).fetchone()[0]
        )
        orphan_sold_stock = int(
            cur.execute(
                """
                SELECT COUNT(*) FROM qr_stock q
                LEFT JOIN orders o ON o.id = q.order_id
                WHERE q.status = 'SOLD'
                  AND (q.order_id IS NULL OR o.id IS NULL OR o.status != 'PAID')
                """
            ).fetchone()[0]
        )
        stuck_sms = int(
            cur.execute(
                "SELECT COUNT(*) FROM selcom_sms_receipts WHERE status = 'RECEIVED' AND received_at <= ?",
                (now - 600,),
            ).fetchone()[0]
        )
        unmatched_deps = int(cur.execute("SELECT COUNT(*) FROM unmatched_deposits").fetchone()[0])
        issues = neg_wallets + paid_missing_stock + orphan_sold_stock + stuck_sms
        return {
            "ok": issues == 0,
            "issues": issues,
            "neg_wallets": neg_wallets,
            "paid_missing_stock": paid_missing_stock,
            "orphan_sold_stock": orphan_sold_stock,
            "stuck_sms": stuck_sms,
            "unmatched_deposits": unmatched_deps,
        }

    @offload_db
    def credit_wallet_from_cancelled_order_tx(
        self,
        tx_uid: str,
        raw_tx_id: str,
        payment_method: str,
        received_usdt: Decimal,
        note: str,
        grace_minutes: int = 120,
    ) -> dict[str, Any] | None:
        """M3: If a buyer paid a CANCELLED/superseded Binance Pay order (exact order_code in payment note),
        atomically consume tx_uid and credit their Wallet so funds are never stranded."""
        note_norm = "".join(ch for ch in (note or "").upper() if ch.isalnum())
        if len(note_norm) < 8:
            return None
        credit_dec = Decimal(str(received_usdt)).quantize(Decimal("0.01"), rounding=ROUND_DOWN)
        recv_units = _units(credit_dec)
        if recv_units <= 0:
            return None
        cur = self._conn.cursor()
        try:
            if self._conn.in_transaction:
                logger.warning("Rolling back dangling SQLite transaction before BEGIN IMMEDIATE")
                self._conn.rollback()
            cur.execute("BEGIN IMMEDIATE")
            if (
                cur.execute("SELECT 1 FROM used_transactions WHERE UPPER(tx_uid) = UPPER(?)", (tx_uid,)).fetchone()
                or cur.execute("SELECT 1 FROM orders WHERE UPPER(tx_uid) = UPPER(?)", (tx_uid,)).fetchone()
                or cur.execute("SELECT 1 FROM wallet_topups WHERE UPPER(tx_uid) = UPPER(?)", (tx_uid,)).fetchone()
            ):
                self._conn.rollback()
                return None

            now = _utc_now_ts()
            cutoff = now - max(7200, int(grace_minutes) * 60)
            rows = cur.execute(
                """
                SELECT * FROM orders
                WHERE status = 'CANCELLED'
                  AND payment_method = 'BINANCE_PAY'
                  AND tx_uid IS NULL
                  AND COALESCE(submit_flag, '') = ''
                  AND created_at >= ?
                ORDER BY created_at DESC
                LIMIT 200
                """,
                (cutoff,),
            ).fetchall()
            matches = [
                r for r in rows
                if len("".join(ch for ch in str(r["order_code"]).upper() if ch.isalnum())) >= 8
                and "".join(ch for ch in str(r["order_code"]).upper() if ch.isalnum()) in note_norm
            ]
            if len(matches) != 1:
                self._conn.rollback()
                return None

            order = matches[0]
            cur.execute(
                """
                INSERT INTO used_transactions (tx_uid, raw_tx_id, order_id, payment_method, amount, recorded_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (tx_uid, raw_tx_id, int(order["id"]), payment_method, f"{credit_dec:.2f}", now),
            )
            cur.execute(
                "UPDATE orders SET submit_flag = ? WHERE id = ?",
                (f"CANCELLED_WALLET:{credit_dec:.2f}", int(order["id"])),
            )
            cur.execute(
                "UPDATE users SET wallet_units = wallet_units + ?, updated_at = ? WHERE user_id = ?",
                (recv_units, now, int(order["user_id"])),
            )
            cur.execute(
                "INSERT INTO wallet_transactions (user_id, amount_units, tx_type, reference, created_at) "
                "VALUES (?, ?, 'RECOVERY', ?, ?)",
                (int(order["user_id"]), recv_units, f"Cancelled Order #{order['order_code']} Recovery", now),
            )
            cur.execute("DELETE FROM unmatched_deposits WHERE tx_uid = ?", (tx_uid,))
            bal_row = cur.execute(
                "SELECT wallet_units FROM users WHERE user_id = ?", (int(order["user_id"]),)
            ).fetchone()
            self._conn.commit()
            return {
                "order": dict(order),
                "credited_usdt": credit_dec,
                "new_balance_usdt": (Decimal(int(bal_row["wallet_units"])) / Decimal(10000)).quantize(
                    Decimal("0.01"), rounding=ROUND_DOWN
                ),
            }
        except sqlite3.IntegrityError:
            self._conn.rollback()
            return None
        except Exception:
            self._conn.rollback()
            raise

    @offload_db
    def approve_selcom_sms_order_atomic(
        self,
        order_id: int,
        receipt_id: int,
        trans_id: str,
        admin_id: int = 0,
        allow_self: bool = True,
        grace_minutes: int = 120,
    ) -> dict[str, Any] | None:
        """Atomically claim a Selcom SMS receipt, record anti-double-claim tx_uid, claim FIFO stock,
        and mark the SELCOM_LIPA order PAID/PAID_NO_STOCK inside one BEGIN IMMEDIATE transaction (C3)."""
        tx_clean = (trans_id or "").strip().upper()
        if not tx_clean:
            return None
        tx_uid = f"SELCOM_SMS:{tx_clean}"
        cur = self._conn.cursor()
        try:
            if self._conn.in_transaction:
                logger.warning("Rolling back dangling SQLite transaction before BEGIN IMMEDIATE")
                self._conn.rollback()
            cur.execute("BEGIN IMMEDIATE")
            now = _utc_now_ts()
            grace_cutoff = now - max(0, int(grace_minutes)) * 60

            rcpt = cur.execute(
                "SELECT id, status, amount_tzs, matched_order_id, matched_topup_id FROM selcom_sms_receipts WHERE id = ?",
                (int(receipt_id),),
            ).fetchone()
            if (
                not rcpt
                or rcpt["matched_order_id"] is not None
                or rcpt["matched_topup_id"] is not None
                or rcpt["status"] not in ("RECEIVED", "UNMATCHED", "AMBIGUOUS", "LOGGED_AUTO_OFF")
            ):
                self._conn.rollback()
                return None

            if (
                cur.execute("SELECT 1 FROM used_transactions WHERE tx_uid = ?", (tx_uid,)).fetchone()
                or cur.execute("SELECT 1 FROM orders WHERE tx_uid = ?", (tx_uid,)).fetchone()
                or cur.execute("SELECT 1 FROM wallet_topups WHERE tx_uid = ?", (tx_uid,)).fetchone()
            ):
                self._conn.rollback()
                return None

            order = cur.execute(
                """
                SELECT * FROM orders
                WHERE id = ?
                  AND payment_method = 'SELCOM_LIPA'
                  AND tx_uid IS NULL
                  AND (
                      status IN ('PENDING', 'AWAITING_APPROVAL')
                      OR (status = 'EXPIRED' AND expires_at >= ?)
                  )
                """,
                (int(order_id), grace_cutoff),
            ).fetchone()
            exp_tzs = int(order["expected_amount_tzs"] or 0) if order else 0
            if (
                not order
                or exp_tzs <= 0
                or int(rcpt["amount_tzs"] or 0) < exp_tzs
                or (not allow_self and int(admin_id) > 0 and int(admin_id) == int(order["user_id"]))
            ):
                self._conn.rollback()
                return None

            upd_r = cur.execute(
                """
                UPDATE selcom_sms_receipts
                SET status = 'MATCHED', matched_order_id = ?
                WHERE id = ?
                  AND matched_order_id IS NULL
                  AND matched_topup_id IS NULL
                  AND status IN ('RECEIVED', 'UNMATCHED', 'AMBIGUOUS', 'LOGGED_AUTO_OFF')
                """,
                (int(order_id), int(receipt_id)),
            )
            if upd_r.rowcount != 1:
                self._conn.rollback()
                return None

            cur.execute(
                """
                INSERT INTO used_transactions (tx_uid, raw_tx_id, order_id, payment_method, amount, recorded_at)
                VALUES (?, ?, ?, 'SELCOM_LIPA', ?, ?)
                """,
                (tx_uid, tx_clean, int(order_id), str(order["expected_amount_tzs"] or 0), now),
            )

            qty = max(1, int(order["quantity"] or 1))
            p_meta = cur.execute("SELECT product_type FROM products WHERE id = ?", (order["product_id"],)).fetchone()
            p_type_s = str(p_meta["product_type"] or "").upper() if p_meta else "ESIM"
            is_manual_prod = p_type_s == "MANUAL"
            is_xui_prod = (p_type_s == "XUI") or (
                bool(order["renew_target_order_id"] if "renew_target_order_id" in order.keys() else None)
                and p_type_s in ("XUI", "XUI_FILE")
            )
            if is_manual_prod or is_xui_prod:
                cur.execute(
                    """
                    UPDATE orders
                    SET status = 'PAID', qr_stock_id = NULL, tx_uid = ?, tx_id = ?,
                        paid_at = ?, reviewed_by = ?, reviewed_at = ?, fulfillment_mode = ?
                    WHERE id = ?
                    """,
                    (tx_uid, tx_clean, now, int(admin_id), now, ("MANUAL" if is_manual_prod else "AUTO"), int(order_id)),
                )
                qr_items = []
            else:
                qr_rows = cur.execute(
                    """
                    SELECT * FROM qr_stock
                    WHERE product_id = ? AND status = 'AVAILABLE' AND disabled = 0 AND reserve_for_redeem = 0
                      AND (expires_at IS NULL OR expires_at > CAST(strftime('%s','now') AS INTEGER))
                    ORDER BY id ASC LIMIT ?
                    """,
                    (order["product_id"], qty),
                ).fetchall()
                is_gift_sms = bool("is_gift" in order.keys() and int(order["is_gift"] or 0) == 1)
                if len(qr_rows) >= qty:
                    for qr_r in qr_rows:
                        if is_gift_sms:
                            _disp_g, new_h_g, new_enc_g = self._new_code_unlocked()
                            cur.execute(
                                "UPDATE qr_stock SET reserve_for_redeem = 1, gift_order_id = ?, "
                                "redeem_code_hash = ?, redeem_code_enc = ?, redeem_expires_at = NULL WHERE id = ?",
                                (int(order_id), new_h_g, new_enc_g, qr_r["id"]),
                            )
                        else:
                            cur.execute(
                                "UPDATE qr_stock SET status = 'SOLD', order_id = ?, sold_at = ? WHERE id = ?",
                                (int(order_id), now, qr_r["id"]),
                            )
                    cur.execute(
                        """
                        UPDATE orders
                        SET status = 'PAID', qr_stock_id = ?, tx_uid = ?, tx_id = ?,
                            paid_at = ?, reviewed_by = ?, reviewed_at = ?
                        WHERE id = ?
                        """,
                        (qr_rows[0]["id"], tx_uid, tx_clean, now, int(admin_id), now, int(order_id)),
                    )
                    qr_items = [dict(r) for r in qr_rows]
                else:
                    cur.execute(
                        """
                        UPDATE orders
                        SET status = 'PAID_NO_STOCK', tx_uid = ?, tx_id = ?,
                            paid_at = ?, reviewed_by = ?, reviewed_at = ?
                        WHERE id = ?
                        """,
                        (tx_uid, tx_clean, now, int(admin_id), now, int(order_id)),
                    )
                    qr_items = []

            remaining = cur.execute(
                "SELECT COUNT(*) FROM qr_stock WHERE product_id = ? AND status = 'AVAILABLE' "
                "AND disabled = 0 AND reserve_for_redeem = 0 "
                "AND (expires_at IS NULL OR expires_at > CAST(strftime('%s','now') AS INTEGER))",
                (order["product_id"],),
            ).fetchone()[0]
            if order["coupon_code"]:
                cur.execute(
                    "UPDATE coupons SET used_count = used_count + 1 WHERE code = ? AND (max_uses = 0 OR used_count < max_uses)",
                    (order["coupon_code"],),
                )
                cur.execute(
                    "INSERT OR IGNORE INTO coupon_redemptions (coupon_code, user_id, order_id, used_at) VALUES (?, ?, ?, ?)",
                    (order["coupon_code"], int(order["user_id"]), int(order_id), now),
                )
            updated = dict(cur.execute("SELECT * FROM orders WHERE id = ?", (int(order_id),)).fetchone())
            self._conn.commit()
            return {
                "order": updated,
                "qr_item": qr_items[0] if qr_items else None,
                "qr_items": qr_items,
                "remaining_stock": (999 if (is_manual_prod or is_xui_prod) else int(remaining)),
                "out_of_stock": (False if (is_manual_prod or is_xui_prod) else len(qr_items) < qty),
            }
        except sqlite3.IntegrityError:
            self._conn.rollback()
            return None
        except Exception:
            self._conn.rollback()
            raise


    # ---- Dalipay AutoPay Order Helpers & Atomic Fulfillment ----
    @offload_db
    def record_dalipay_order_push(
        self,
        order_id: int,
        *,
        uuid: str,
        reference: str = "",
        external_id: str = "",
        provider: str = "",
        phone: str = "",
        status: str = "processing",
        error: str = "",
    ) -> dict[str, Any] | None:
        now = _utc_now_ts()
        self._conn.execute(
            """
            UPDATE orders
            SET dalipay_uuid = ?, dalipay_reference = ?, dalipay_external_id = ?,
                dalipay_provider = ?, dalipay_phone = ?, dalipay_status = ?,
                dalipay_error = ?, dalipay_pushed_at = ?
            WHERE id = ? AND payment_method = 'DALIPAY' AND status = 'PENDING'
            """,
            (
                (uuid or "").strip(),
                (reference or "").strip(),
                (external_id or "").strip(),
                (provider or "").strip(),
                (phone or "").strip(),
                (status or "processing").strip().lower(),
                (error or "").strip()[:240],
                now,
                int(order_id),
            ),
        )
        self._conn.commit()
        row = self._conn.execute("SELECT * FROM orders WHERE id = ?", (int(order_id),)).fetchone()
        return dict(row) if row else None

    @offload_db
    def mark_dalipay_order_failed(self, order_id: int, reason: str = "", *, dalipay_uuid: str = "") -> None:
        u_clean = (dalipay_uuid or "").strip()
        if u_clean:
            self._conn.execute(
                """
                UPDATE orders
                SET dalipay_status = 'failed', dalipay_error = ?
                WHERE id = ? AND payment_method = 'DALIPAY' AND status = 'PENDING' AND dalipay_uuid = ?
                """,
                ((reason or "").strip()[:240], int(order_id), u_clean),
            )
        else:
            self._conn.execute(
                """
                UPDATE orders
                SET dalipay_status = 'failed', dalipay_error = ?
                WHERE id = ? AND payment_method = 'DALIPAY' AND status = 'PENDING'
                """,
                ((reason or "").strip()[:240], int(order_id)),
            )
        self._conn.commit()

    @offload_db
    def get_order_by_dalipay_ref(self, *, uuid: str = "", external_id: str = "") -> dict[str, Any] | None:
        u = (uuid or "").strip()
        ext = (external_id or "").strip()
        row = None
        if u:
            row = self._conn.execute(
                "SELECT * FROM orders WHERE dalipay_uuid = ? ORDER BY id DESC LIMIT 1",
                (u,),
            ).fetchone()
        if not row and ext:
            row = self._conn.execute(
                "SELECT * FROM orders WHERE dalipay_external_id = ? ORDER BY id DESC LIMIT 1",
                (ext,),
            ).fetchone()
        return dict(row) if row else None

    @offload_db
    def get_open_dalipay_orders(self, grace_minutes: int = 120) -> list[dict[str, Any]]:
        cutoff = _utc_now_ts() - max(0, int(grace_minutes)) * 60
        rows = self._conn.execute(
            """
            SELECT * FROM orders
            WHERE payment_method = 'DALIPAY'
              AND tx_uid IS NULL
              AND COALESCE(dalipay_uuid, '') != ''
              AND COALESCE(dalipay_status, 'processing') NOT IN ('success', 'failed')
              AND (status = 'PENDING' OR (status = 'EXPIRED' AND expires_at >= ?))
            ORDER BY id ASC
            LIMIT 40
            """,
            (cutoff,),
        ).fetchall()
        return [dict(r) for r in rows]

    @offload_db
    def approve_dalipay_order_atomic(
        self,
        order_id: int,
        dalipay_uuid: str,
        *,
        reference: str = "",
        amount_tzs: int = 0,
        grace_minutes: int = 120,
    ) -> dict[str, Any] | None:
        """Atomically fulfill a DALIPAY order on verified webhook or status poll."""
        u_clean = (dalipay_uuid or "").strip()
        if not u_clean:
            return None
        tx_uid = f"DALIPAY:{u_clean}"
        tx_ref = (reference or u_clean).strip()[:120]
        cur = self._conn.cursor()
        try:
            if self._conn.in_transaction:
                self._conn.rollback()
            cur.execute("BEGIN IMMEDIATE")
            now = _utc_now_ts()
            grace_cutoff = now - max(0, int(grace_minutes)) * 60

            if (
                cur.execute("SELECT 1 FROM used_transactions WHERE tx_uid = ?", (tx_uid,)).fetchone()
                or cur.execute("SELECT 1 FROM orders WHERE tx_uid = ?", (tx_uid,)).fetchone()
                or cur.execute("SELECT 1 FROM wallet_topups WHERE tx_uid = ?", (tx_uid,)).fetchone()
            ):
                self._conn.rollback()
                return None

            order = cur.execute(
                """
                SELECT * FROM orders
                WHERE id = ?
                  AND payment_method = 'DALIPAY'
                  AND tx_uid IS NULL
                  AND (status = 'PENDING' OR (status = 'EXPIRED' AND expires_at >= ?))
                """,
                (int(order_id), grace_cutoff),
            ).fetchone()
            exp_tzs = int(order["expected_amount_tzs"] or 0) if order else 0
            if not order or exp_tzs <= 0 or int(amount_tzs or 0) < exp_tzs:
                self._conn.rollback()
                return None

            cur.execute(
                """
                INSERT INTO used_transactions (tx_uid, raw_tx_id, order_id, payment_method, amount, recorded_at)
                VALUES (?, ?, ?, 'DALIPAY', ?, ?)
                """,
                (tx_uid, tx_ref, int(order_id), str(exp_tzs), now),
            )

            qty = max(1, int(order["quantity"] or 1))
            p_meta = cur.execute("SELECT product_type FROM products WHERE id = ?", (order["product_id"],)).fetchone()
            p_type_s = str(p_meta["product_type"] or "").upper() if p_meta else "ESIM"
            is_manual_prod = p_type_s == "MANUAL"
            is_xui_prod = (p_type_s == "XUI") or (
                bool(
                    order["renew_target_order_id"] if "renew_target_order_id" in order.keys() else None
                )
                and p_type_s in ("XUI", "XUI_FILE")
            )

            if is_manual_prod or is_xui_prod:
                cur.execute(
                    """
                    UPDATE orders
                    SET status = 'PAID', qr_stock_id = NULL, tx_uid = ?, tx_id = ?,
                        paid_at = ?, dalipay_status = 'success',
                        dalipay_reference = CASE WHEN ? != '' THEN ? ELSE dalipay_reference END,
                        fulfillment_mode = ?
                    WHERE id = ?
                    """,
                    (tx_uid, tx_ref, now, tx_ref, tx_ref, ("MANUAL" if is_manual_prod else "AUTO"), int(order_id)),
                )
                qr_items = []
            else:
                qr_rows = cur.execute(
                    """
                    SELECT * FROM qr_stock
                    WHERE product_id = ? AND status = 'AVAILABLE' AND disabled = 0 AND reserve_for_redeem = 0
                      AND (expires_at IS NULL OR expires_at > ?)
                    ORDER BY id ASC LIMIT ?
                    """,
                    (order["product_id"], now, qty),
                ).fetchall()
                is_gift = bool("is_gift" in order.keys() and int(order["is_gift"] or 0) == 1)
                if len(qr_rows) >= qty:
                    for qr_r in qr_rows:
                        if is_gift:
                            _disp_g, new_h_g, new_enc_g = self._new_code_unlocked()
                            cur.execute(
                                "UPDATE qr_stock SET reserve_for_redeem = 1, gift_order_id = ?, "
                                "redeem_code_hash = ?, redeem_code_enc = ?, redeem_expires_at = NULL WHERE id = ?",
                                (int(order_id), new_h_g, new_enc_g, qr_r["id"]),
                            )
                        else:
                            cur.execute(
                                "UPDATE qr_stock SET status = 'SOLD', order_id = ?, sold_at = ? WHERE id = ?",
                                (int(order_id), now, qr_r["id"]),
                            )
                    cur.execute(
                        """
                        UPDATE orders
                        SET status = 'PAID', qr_stock_id = ?, tx_uid = ?, tx_id = ?,
                            paid_at = ?, dalipay_status = 'success',
                            dalipay_reference = CASE WHEN ? != '' THEN ? ELSE dalipay_reference END
                        WHERE id = ?
                        """,
                        (qr_rows[0]["id"], tx_uid, tx_ref, now, tx_ref, tx_ref, int(order_id)),
                    )
                    qr_items = [dict(r) for r in qr_rows]
                else:
                    cur.execute(
                        """
                        UPDATE orders
                        SET status = 'PAID_NO_STOCK', tx_uid = ?, tx_id = ?,
                            paid_at = ?, dalipay_status = 'success',
                            dalipay_reference = CASE WHEN ? != '' THEN ? ELSE dalipay_reference END
                        WHERE id = ?
                        """,
                        (tx_uid, tx_ref, now, tx_ref, tx_ref, int(order_id)),
                    )
                    qr_items = []

            remaining = cur.execute(
                "SELECT COUNT(*) FROM qr_stock WHERE product_id = ? AND status = 'AVAILABLE' "
                "AND disabled = 0 AND reserve_for_redeem = 0 AND (expires_at IS NULL OR expires_at > ?)",
                (order["product_id"], now),
            ).fetchone()[0]
            if order["coupon_code"]:
                cur.execute(
                    "UPDATE coupons SET used_count = used_count + 1 WHERE code = ? AND (max_uses = 0 OR used_count < max_uses)",
                    (order["coupon_code"],),
                )
                cur.execute(
                    "INSERT OR IGNORE INTO coupon_redemptions (coupon_code, user_id, order_id, used_at) VALUES (?, ?, ?, ?)",
                    (order["coupon_code"], int(order["user_id"]), int(order_id), now),
                )
            updated = dict(cur.execute("SELECT * FROM orders WHERE id = ?", (int(order_id),)).fetchone())
            self._conn.commit()
            return {
                "order": updated,
                "qr_item": qr_items[0] if qr_items else None,
                "qr_items": qr_items,
                "remaining_stock": (999 if (is_manual_prod or is_xui_prod) else int(remaining)),
                "out_of_stock": (False if (is_manual_prod or is_xui_prod) else len(qr_items) < qty),
            }
        except sqlite3.IntegrityError:
            self._conn.rollback()
            return None
        except Exception:
            self._conn.rollback()
            raise

    @offload_db
    def claim_stuck_selcom_sms_receipts(self, min_age_seconds: int = 90) -> list[dict[str, Any]]:
        """Promote receipts stuck in RECEIVED (e.g. crash mid-processing) to UNMATCHED for operator alert (M4)."""
        cutoff = _utc_now_ts() - max(30, int(min_age_seconds))
        cur = self._conn.cursor()
        rows = cur.execute(
            """
            SELECT * FROM selcom_sms_receipts
            WHERE status = 'RECEIVED'
              AND matched_order_id IS NULL
              AND matched_topup_id IS NULL
              AND received_at <= ?
            ORDER BY id ASC
            LIMIT 10
            """,
            (cutoff,),
        ).fetchall()
        if not rows:
            return []
        ids = [int(r["id"]) for r in rows]
        ph = ",".join("?" for _ in ids)
        cur.execute(
            f"UPDATE selcom_sms_receipts SET status = 'UNMATCHED' WHERE id IN ({ph}) AND status = 'RECEIVED'",
            ids,
        )
        self._conn.commit()
        return [dict(r) for r in rows]

    @offload_db
    def get_recent_expired_orders(self, hours: int = 24, limit: int = 12) -> list[dict[str, Any]]:
        """Return recently expired unpaid orders so Owners can manually approve if payment arrived."""
        import time as _t_re
        cutoff = int(_t_re.time()) - max(1, int(hours)) * 3600
        rows = self._conn.execute(
            """
            SELECT * FROM orders
            WHERE status = 'EXPIRED'
              AND tx_uid IS NULL
              AND payment_method != 'REDEEM'
              AND COALESCE(expires_at, created_at) >= ?
            ORDER BY id DESC
            LIMIT ?
            """,
            (cutoff, int(limit)),
        ).fetchall()
        return [dict(r) for r in rows]

    @offload_db
    def force_approve_order_atomic(self, order_id: int, admin_id: int) -> dict[str, Any] | None:
        """Owner emergency manual approval for PENDING, AWAITING_APPROVAL, or EXPIRED orders."""
        import re as _re_fa
        import time as _t_fa
        cur = self._conn.cursor()
        try:
            if self._conn.in_transaction:
                self._conn.rollback()
            cur.execute("BEGIN IMMEDIATE")
            order = cur.execute(
                """
                SELECT * FROM orders
                WHERE id = ?
                  AND status IN ('PENDING', 'AWAITING_APPROVAL', 'EXPIRED')
                  AND tx_uid IS NULL
                  AND payment_method != 'REDEEM'
                """,
                (int(order_id),),
            ).fetchone()
            if not order:
                self._conn.rollback()
                return None

            now = int(_t_fa.time())
            tx_uid = f"ADMIN_MANUAL:{int(order_id)}"
            tx_id = f"MANUAL-{order['order_code']}"
            cust_sms = (order["customer_sms_text"] if "customer_sms_text" in order.keys() else "") or ""
            if cust_sms.strip():
                m_tx = _re_fa.search(r"(?i)\bTransID\s+([A-Za-z0-9_-]{6,64})\b", cust_sms)
                if m_tx:
                    sms_tx_clean = m_tx.group(1).strip().upper()
                    cand_uid = f"SELCOM_SMS:{sms_tx_clean}"
                    dup = (
                        cur.execute("SELECT 1 FROM used_transactions WHERE UPPER(tx_uid) = UPPER(?)", (cand_uid,)).fetchone()
                        or cur.execute("SELECT 1 FROM orders WHERE UPPER(tx_uid) = UPPER(?) AND id != ?", (cand_uid, int(order_id))).fetchone()
                        or cur.execute("SELECT 1 FROM wallet_topups WHERE UPPER(tx_uid) = UPPER(?)", (cand_uid,)).fetchone()
                    )
                    if dup:
                        # Fail closed: never bypass a duplicate TransID via ADMIN_MANUAL fallback
                        self._conn.rollback()
                        return None
                    rcpt_row = cur.execute(
                        "SELECT id, status FROM selcom_sms_receipts WHERE UPPER(trans_id) = UPPER(?)",
                        (sms_tx_clean,),
                    ).fetchone()
                    if rcpt_row and str(rcpt_row["status"] or "").upper() == "MATCHED":
                        self._conn.rollback()
                        return None
                    tx_uid = cand_uid
                    tx_id = sms_tx_clean
                    if rcpt_row:
                        cur.execute(
                            "UPDATE selcom_sms_receipts SET status = 'MATCHED', matched_order_id = ? "
                            "WHERE id = ? AND matched_order_id IS NULL AND matched_topup_id IS NULL "
                            "AND status != 'MATCHED'",
                            (int(order_id), int(rcpt_row["id"])),
                        )

            cur.execute(
                "INSERT INTO used_transactions (tx_uid, raw_tx_id, order_id, payment_method, amount, recorded_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    tx_uid,
                    tx_id,
                    int(order_id),
                    str(order["payment_method"] or "SELCOM_LIPA"),
                    str(order["expected_amount_tzs"] if order["payment_method"] in (SELCOM, "DALIPAY") else order["expected_amount"]),
                    now,
                ),
            )
            prod = cur.execute("SELECT * FROM products WHERE id = ?", (int(order["product_id"]),)).fetchone()
            ptype = str((prod["product_type"] if prod and "product_type" in prod.keys() else "ESIM") or "ESIM").upper()
            is_manual = ptype == "MANUAL"
            is_xui_direct = ptype == "XUI"
            is_renew = bool(order["renew_target_order_id"] if "renew_target_order_id" in order.keys() else 0) and ptype in ("XUI", "XUI_FILE")
            is_gift = bool(order["is_gift"] if "is_gift" in order.keys() else 0)
            qty = max(1, int(order["quantity"] or 1))
            fmode = "MANUAL" if is_manual else "AUTO"

            qr_items: list[dict[str, Any]] = []
            out_of_stock = False
            first_qr_id: int | None = None

            if not is_manual and not is_xui_direct and not is_renew:
                qr_rows = cur.execute(
                    """
                    SELECT * FROM qr_stock
                    WHERE product_id = ? AND status = 'AVAILABLE' AND disabled = 0 AND reserve_for_redeem = 0
                      AND (expires_at IS NULL OR expires_at > ?)
                    ORDER BY id ASC
                    LIMIT ?
                    """,
                    (int(order["product_id"]), now, qty),
                ).fetchall()
                if len(qr_rows) < qty:
                    out_of_stock = True
                else:
                    first_qr_id = int(qr_rows[0]["id"])
                    for qr_r in qr_rows:
                        if is_gift:
                            _, new_h, new_enc = self._new_code_unlocked()
                            cur.execute(
                                "UPDATE qr_stock SET reserve_for_redeem = 1, gift_order_id = ?, "
                                "redeem_code_hash = ?, redeem_code_enc = ?, redeem_expires_at = NULL, "
                                "welcome_gifted_to = NULL, welcome_gifted_at = NULL WHERE id = ?",
                                (int(order_id), new_h, new_enc, int(qr_r["id"])),
                            )
                        else:
                            cur.execute(
                                "UPDATE qr_stock SET status = 'SOLD', order_id = ?, sold_at = ? WHERE id = ?",
                                (int(order_id), now, int(qr_r["id"])),
                            )
                        qr_items.append(dict(cur.execute("SELECT * FROM qr_stock WHERE id = ?", (int(qr_r["id"]),)).fetchone()))

            new_status = "PAID_NO_STOCK" if out_of_stock else "PAID"
            cur.execute(
                """
                UPDATE orders
                SET status = ?, tx_uid = ?, tx_id = ?, qr_stock_id = COALESCE(?, qr_stock_id),
                    paid_at = ?, reviewed_by = ?, reviewed_at = ?, fulfillment_mode = ?
                WHERE id = ? AND status IN ('PENDING', 'AWAITING_APPROVAL', 'EXPIRED') AND tx_uid IS NULL
                """,
                (new_status, tx_uid, tx_id, first_qr_id, now, int(admin_id), now, fmode, int(order_id)),
            )
            if cur.rowcount != 1:
                self._conn.rollback()
                return None

            if is_manual or is_xui_direct:
                remaining = 999
            else:
                remaining = self._sellable_count_unlocked(cur, int(order["product_id"]))

            updated = dict(cur.execute("SELECT * FROM orders WHERE id = ?", (int(order_id),)).fetchone())
            self._conn.commit()
            return {
                "order": updated,
                "qr_item": qr_items[0] if qr_items else None,
                "qr_items": qr_items,
                "out_of_stock": out_of_stock,
                "remaining_stock": int(remaining),
            }
        except Exception:
            self._conn.rollback()
            raise

    @offload_db
    def clear_sales_stats(self, scope: str = "week") -> int:
        """Reset sales report/chart counters ('week' = last 7d, 'all' = all-time, 'restore' = un-clear)
        without deleting customer orders, active services, wallets, or anti-replay tx logs."""
        import time as _t_cs
        sc = (scope or "").strip().lower()
        now = int(_t_cs.time())
        if sc == "restore":
            cur = self._conn.execute("UPDATE orders SET stats_cleared = 0 WHERE COALESCE(stats_cleared, 0) = 1")
            self._conn.commit()
            return int(cur.rowcount)
        if sc == "week":
            cutoff = now - 7 * 86400
            cur = self._conn.execute(
                "UPDATE orders SET stats_cleared = 1 "
                "WHERE status IN ('PAID', 'PAID_NO_STOCK') AND COALESCE(stats_cleared, 0) = 0 "
                "AND COALESCE(paid_at, created_at) >= ?",
                (cutoff,),
            )
            self._conn.commit()
            return int(cur.rowcount)
        if sc == "all":
            cur = self._conn.execute(
                "UPDATE orders SET stats_cleared = 1 "
                "WHERE status IN ('PAID', 'PAID_NO_STOCK') AND COALESCE(stats_cleared, 0) = 0"
            )
            self._conn.commit()
            return int(cur.rowcount)
        raise ValueError(f"Unknown sales clear scope: {scope}")

    @offload_db
    def count_cleared_sales_stats(self) -> int:
        row = self._conn.execute("SELECT COUNT(*) FROM orders WHERE COALESCE(stats_cleared, 0) = 1").fetchone()
        return int(row[0] or 0) if row else 0

    def _vendor_earnings_snapshot_unlocked(self, default_tzs_rate: int = 2700, status_filter: str = "ALL", vendor_id: int | None = None) -> dict[str, Any]:
        from decimal import Decimal as _D, ROUND_HALF_UP as _RHU

        _tables_pre = {r[0] for r in self._conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        eff_rate = max(1, int(default_tzs_rate or 2700))
        for _stbl in ("bot_settings", "app_settings", "settings"):
            if _stbl in _tables_pre:
                try:
                    rate_row = self._conn.execute(f"SELECT value FROM {_stbl} WHERE key = 'usdt_tzs_rate'").fetchone()
                    if rate_row and str(rate_row["value"]).strip().isdigit():
                        eff_rate = max(1, int(rate_row["value"]))
                except Exception:
                    pass
                break

        v_cols = {r[1] for r in self._conn.execute("PRAGMA table_info(vendors)").fetchall()}
        o_cols = {r[1] for r in self._conn.execute("PRAGMA table_info(orders)").fetchall()}
        tables = {r[0] for r in self._conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}

        has_payouts = "vendor_payouts" in tables
        po_cols = {r[1] for r in self._conn.execute("PRAGMA table_info(vendor_payouts)").fetchall()} if has_payouts else set()
        po_amt_col = "amount_units" if "amount_units" in po_cols else ("amount_usdt" if "amount_usdt" in po_cols else "")

        payout_col = "payout_details" if "payout_details" in v_cols else ("payout_info" if "payout_info" in v_cols else "")
        select_payout = f"COALESCE(v.{payout_col}, '') AS payout_details" if payout_col else "'' AS payout_details"

        where_v = ""
        params_v: list[Any] = []
        if vendor_id is not None:
            where_v = "WHERE v.id = ?"
            params_v.append(int(vendor_id))

        v_rows = self._conn.execute(
            f"""
            SELECT v.id, v.user_id, v.shop_name, v.status,
                   COALESCE(v.commission_pct, 10) AS commission_pct,
                   COALESCE(v.balance_units, 0) AS balance_units,
                   COALESCE(v.pending_units, 0) AS pending_units,
                   {select_payout},
                   COALESCE(u.username, '') AS username,
                   COALESCE(u.full_name, '') AS full_name
            FROM vendors v
            LEFT JOIN users u ON u.user_id = v.user_id
            {where_v}
            ORDER BY v.id DESC
            """,
            params_v,
        ).fetchall()

        prod_map: dict[int, tuple[int, int]] = {}
        for pr in self._conn.execute(
            """
            SELECT vendor_id,
                   COUNT(*) AS tot_p,
                   SUM(CASE WHEN is_active = 1 AND COALESCE(approval_status, 'APPROVED') = 'APPROVED' THEN 1 ELSE 0 END) AS act_p
            FROM products
            WHERE vendor_id IS NOT NULL AND is_deleted = 0
            GROUP BY vendor_id
            """
        ).fetchall():
            prod_map[int(pr["vendor_id"])] = (int(pr["tot_p"] or 0), int(pr["act_p"] or 0))

        po_paid_map: dict[int, _D] = {}
        po_pend_map: dict[int, _D] = {}
        if has_payouts and po_amt_col:
            for por in self._conn.execute(
                f"SELECT vendor_id, status, {po_amt_col} AS amt FROM vendor_payouts WHERE status IN ('PAID', 'PENDING')"
            ).fetchall():
                vid_k = int(por["vendor_id"])
                if po_amt_col == "amount_units":
                    val_d = (_D(int(por["amt"] or 0)) / _D(10000)).quantize(_D("0.01"))
                else:
                    try:
                        val_d = _D(str(por["amt"] or "0")).quantize(_D("0.01"))
                    except Exception:
                        val_d = _D("0.00")
                if str(por["status"]).upper() == "PAID":
                    po_paid_map[vid_k] = po_paid_map.get(vid_k, _D("0.00")) + val_d
                else:
                    po_pend_map[vid_k] = po_pend_map.get(vid_k, _D("0.00")) + val_d

        has_v_net = "vendor_net_units" in o_cols
        has_v_comm = "vendor_commission_units" in o_cols
        extra_sel = ""
        if has_v_net:
            extra_sel += ", COALESCE(o.vendor_net_units, 0) AS vendor_net_units"
        if has_v_comm:
            extra_sel += ", COALESCE(o.vendor_commission_units, 0) AS vendor_commission_units"

        ord_rows = self._conn.execute(
            f"""
            SELECT o.id, o.order_code, o.product_name_snapshot, o.payment_method,
                   o.expected_amount, COALESCE(o.expected_amount_units, 0) AS expected_amount_units,
                   COALESCE(o.expected_amount_tzs, 0) AS expected_amount_tzs,
                   o.created_at, o.paid_at,
                   p.vendor_id, COALESCE(v.commission_pct, 10) AS v_comm_pct
                   {extra_sel}
            FROM orders o
            JOIN products p ON p.id = o.product_id
            JOIN vendors v ON v.id = p.vendor_id
            WHERE o.status IN ('PAID', 'PAID_NO_STOCK')
              AND o.refunded_at IS NULL
              AND o.payment_method != 'REDEEM'
            ORDER BY COALESCE(o.paid_at, o.created_at) DESC, o.id DESC
            """
        ).fetchall()

        sales_stats: dict[int, dict[str, Any]] = {}
        for r in ord_rows:
            vid_k = int(r["vendor_id"])
            st = sales_stats.setdefault(
                vid_k,
                {"count": 0, "gross_u": _D("0.00"), "gross_tzs": 0, "net_u": _D("0.00"), "comm_u": _D("0.00"), "recent": []},
            )
            st["count"] += 1
            pm = str(r["payment_method"] or "")
            if pm in ("SELCOM_LIPA", "DALIPAY") and int(r["expected_amount_tzs"] or 0) > 0:
                tzs_v = int(r["expected_amount_tzs"])
                st["gross_tzs"] += tzs_v
                gross_d = (_D(tzs_v) / _D(eff_rate)).quantize(_D("0.01"), rounding=_RHU)
            else:
                gross_d = (_D(int(r["expected_amount_units"] or 0)) / _D(10000)).quantize(_D("0.01"), rounding=_RHU)

            comm_pct = max(0, min(100, int(r["v_comm_pct"] or 0)))
            if has_v_net and int(r["vendor_net_units"] or 0) > 0:
                net_d = (_D(int(r["vendor_net_units"])) / _D(10000)).quantize(_D("0.01"), rounding=_RHU)
                comm_d = (
                    (_D(int(r["vendor_commission_units"])) / _D(10000)).quantize(_D("0.01"), rounding=_RHU)
                    if has_v_comm and int(r["vendor_commission_units"] or 0) > 0
                    else max(_D("0.00"), (gross_d - net_d).quantize(_D("0.01")))
                )
            else:
                comm_d = (gross_d * _D(comm_pct) / _D(100)).quantize(_D("0.01"), rounding=_RHU)
                net_d = max(_D("0.00"), (gross_d - comm_d).quantize(_D("0.01")))

            st["gross_u"] += gross_d
            st["net_u"] += net_d
            st["comm_u"] += comm_d
            if len(st["recent"]) < 10:
                st["recent"].append(dict(r))

        totals = {
            "shops_total": 0,
            "shops_active": 0,
            "shops_pending": 0,
            "shops_suspended": 0,
            "sales_count": 0,
            "gross_usdt": _D("0.00"),
            "gross_tzs": 0,
            "net_usdt": _D("0.00"),
            "commission_usdt": _D("0.00"),
            "balance_usdt": _D("0.00"),
            "pending_escrow_usdt": _D("0.00"),
            "paid_out_usdt": _D("0.00"),
        }

        items: list[dict[str, Any]] = []
        filt = (status_filter or "ALL").upper()
        for vr in v_rows:
            vid_i = int(vr["id"])
            st_u = str(vr["status"] or "").upper()
            totals["shops_total"] += 1
            if st_u == "ACTIVE":
                totals["shops_active"] += 1
            elif st_u == "PENDING":
                totals["shops_pending"] += 1
            elif st_u == "SUSPENDED":
                totals["shops_suspended"] += 1

            s_info = sales_stats.get(vid_i, {"count": 0, "gross_u": _D("0.00"), "gross_tzs": 0, "net_u": _D("0.00"), "comm_u": _D("0.00"), "recent": []})
            bal_d = (_D(int(vr["balance_units"] or 0)) / _D(10000)).quantize(_D("0.01"))
            esc_d = (_D(int(vr["pending_units"] or 0)) / _D(10000)).quantize(_D("0.01"))
            paid_d = po_paid_map.get(vid_i, _D("0.00"))
            pend_po_d = po_pend_map.get(vid_i, _D("0.00"))
            p_tot, p_act = prod_map.get(vid_i, (0, 0))

            totals["sales_count"] += s_info["count"]
            totals["gross_usdt"] += s_info["gross_u"]
            totals["gross_tzs"] += s_info["gross_tzs"]
            totals["net_usdt"] += s_info["net_u"]
            totals["commission_usdt"] += s_info["comm_u"]
            totals["balance_usdt"] += bal_d
            totals["pending_escrow_usdt"] += esc_d
            totals["paid_out_usdt"] += paid_d

            entry = {
                "id": vid_i,
                "user_id": int(vr["user_id"]),
                "shop_name": str(vr["shop_name"]),
                "username": str(vr["username"] or ""),
                "full_name": str(vr["full_name"] or ""),
                "status": st_u,
                "commission_pct": int(vr["commission_pct"] or 0),
                "payout_details": str(vr["payout_details"] or ""),
                "products_total": p_tot,
                "products_active": p_act,
                "sales_count": int(s_info["count"]),
                "gross_usdt": s_info["gross_u"],
                "gross_tzs": int(s_info["gross_tzs"]),
                "net_usdt": s_info["net_u"],
                "commission_usdt": s_info["comm_u"],
                "balance_usdt": bal_d,
                "pending_escrow_usdt": esc_d,
                "paid_out_usdt": paid_d,
                "pending_payout_usdt": pend_po_d,
                "_recent_sales": s_info["recent"],
            }
            if filt == "ALL" or st_u == filt:
                items.append(entry)

        items.sort(key=lambda x: (-x["gross_usdt"], -x["balance_usdt"], 0 if x["status"] == "ACTIVE" else 1, -x["id"]))
        return {"totals": totals, "vendors": items}

    @offload_db
    def get_vendors_earnings_report(self, default_tzs_rate: int = 2700, status_filter: str = "ALL") -> dict[str, Any]:
        snap = self._vendor_earnings_snapshot_unlocked(default_tzs_rate=default_tzs_rate, status_filter=status_filter)
        for v in snap["vendors"]:
            v.pop("_recent_sales", None)
        return snap

    @offload_db
    def get_vendor_earnings_detail(self, vendor_id: int, default_tzs_rate: int = 2700) -> dict[str, Any] | None:
        snap = self._vendor_earnings_snapshot_unlocked(default_tzs_rate=default_tzs_rate, status_filter="ALL", vendor_id=int(vendor_id))
        if not snap["vendors"]:
            return None
        v = snap["vendors"][0]
        recent = v.pop("_recent_sales", [])
        return {"vendor": v, "recent_sales": recent}

    @offload_db
    def resolve_vendor_escrow_offline(self, vendor_id: int, mode: str, admin_id: int) -> dict[str, Any] | None:
        """Owner action to clear (served/settled offline) or manually release a vendor's pending escrow.
        Marks open escrow orders as escrow_released = 1 so background auto-release never double-credits."""
        import time as _t_ve
        from decimal import Decimal as _D

        m = (mode or "").strip().lower()
        if m not in ("clear", "release"):
            raise ValueError(f"Unsupported escrow mode: {mode}")

        cur = self._conn.cursor()
        try:
            if self._conn.in_transaction:
                self._conn.rollback()
            cur.execute("BEGIN IMMEDIATE")
            v_row = cur.execute(
                "SELECT id, user_id, shop_name, COALESCE(balance_units, 0) AS balance_units, "
                "COALESCE(pending_units, 0) AS pending_units FROM vendors WHERE id = ?",
                (int(vendor_id),),
            ).fetchone()
            if not v_row:
                self._conn.rollback()
                return None

            pend_u = int(v_row["pending_units"] or 0)
            o_cols = {r[1] for r in cur.execute("PRAGMA table_info(orders)").fetchall()}
            now = int(_t_ve.time())

            orders_closed = 0
            open_order_ids: list[int] = []
            open_units_sum = 0
            disputed_count = 0
            if "escrow_released" in o_cols:
                fmode_cond = "AND o.fulfillment_mode = 'MANUAL'" if "fulfillment_mode" in o_cols else ""
                cred_cond = "AND COALESCE(o.vendor_credited, 0) = 1" if "vendor_credited" in o_cols else ""
                vid_expr = "COALESCE(o.vendor_id, p.vendor_id)" if "vendor_id" in o_cols else "p.vendor_id"
                net_expr = "COALESCE(o.vendor_net_units, 0)" if "vendor_net_units" in o_cols else "0"
                open_rows = cur.execute(
                    f"""
                    SELECT o.id, {net_expr} AS net_u
                    FROM orders o
                    JOIN products p ON p.id = o.product_id
                    WHERE {vid_expr} = ?
                      AND o.status = 'PAID'
                      AND o.refunded_at IS NULL
                      {fmode_cond}
                      {cred_cond}
                      AND COALESCE(o.escrow_released, 0) = 0
                    """,
                    (int(vendor_id),),
                ).fetchall()
                open_order_ids = [int(r["id"]) for r in open_rows]
                open_units_sum = sum(max(0, int(r["net_u"] or 0)) for r in open_rows)
                disp_row = cur.execute(
                    f"""
                    SELECT COUNT(*) AS cnt
                    FROM orders o
                    JOIN products p ON p.id = o.product_id
                    WHERE {vid_expr} = ?
                      AND o.status = 'PAID'
                      AND o.refunded_at IS NULL
                      {fmode_cond}
                      AND COALESCE(o.escrow_released, 0) = 2
                    """,
                    (int(vendor_id),),
                ).fetchone()
                disputed_count = int(disp_row["cnt"] or 0) if disp_row else 0

                if open_order_ids:
                    ph_o = ",".join("?" for _ in open_order_ids)
                    set_parts = ["escrow_released = 1"]
                    params_u: list[Any] = []
                    if "vendor_delivered_at" in o_cols:
                        set_parts.append("vendor_delivered_at = COALESCE(vendor_delivered_at, ?)")
                        params_u.append(now)
                    if "buyer_confirmed_at" in o_cols and m == "release":
                        set_parts.append("buyer_confirmed_at = COALESCE(buyer_confirmed_at, ?)")
                        params_u.append(now)
                    params_u.extend(open_order_ids)
                    cur_o = cur.execute(
                        f"""
                        UPDATE orders
                        SET {", ".join(set_parts)}
                        WHERE id IN ({ph_o})
                          AND COALESCE(escrow_released, 0) = 0
                        """,
                        params_u,
                    )
                    orders_closed = int(cur_o.rowcount)

            if not open_order_ids and disputed_count > 0:
                self._conn.rollback()
                return {
                    "ok": False,
                    "reason": "disputed_only",
                    "vendor_id": int(vendor_id),
                    "shop_name": str(v_row["shop_name"]),
                    "amount_usdt": _D("0.00"),
                    "orders_closed": 0,
                    "disputed_kept": disputed_count,
                }

            settle_u = min(pend_u, open_units_sum) if open_order_ids else pend_u
            if settle_u <= 0 and orders_closed <= 0:
                self._conn.rollback()
                return {
                    "ok": False,
                    "reason": "empty",
                    "vendor_id": int(vendor_id),
                    "shop_name": str(v_row["shop_name"]),
                    "amount_usdt": _D("0.00"),
                    "orders_closed": 0,
                    "disputed_kept": disputed_count,
                }

            if m == "release":
                cur.execute(
                    "UPDATE vendors SET balance_units = COALESCE(balance_units, 0) + ?, "
                    "pending_units = MAX(0, COALESCE(pending_units, 0) - ?) WHERE id = ?",
                    (settle_u, settle_u, int(vendor_id)),
                )
            else:
                cur.execute(
                    "UPDATE vendors SET pending_units = MAX(0, COALESCE(pending_units, 0) - ?) WHERE id = ?",
                    (settle_u, int(vendor_id)),
                )

            new_v = cur.execute(
                "SELECT COALESCE(balance_units, 0) AS balance_units, COALESCE(pending_units, 0) AS pending_units "
                "FROM vendors WHERE id = ?",
                (int(vendor_id),),
            ).fetchone()
            self._conn.commit()
            return {
                "ok": True,
                "mode": m,
                "vendor_id": int(vendor_id),
                "vendor_user_id": int(v_row["user_id"]),
                "shop_name": str(v_row["shop_name"]),
                "amount_usdt": (_D(settle_u) / _D(10000)).quantize(_D("0.01")),
                "new_balance_usdt": (_D(int(new_v["balance_units"] or 0)) / _D(10000)).quantize(_D("0.01")),
                "new_pending_usdt": (_D(int(new_v["pending_units"] or 0)) / _D(10000)).quantize(_D("0.01")),
                "orders_closed": orders_closed,
                "disputed_kept": disputed_count,
                "admin_id": int(admin_id),
            }
        except Exception:
            self._conn.rollback()
            raise

