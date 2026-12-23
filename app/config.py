from __future__ import annotations

from dataclasses import field
from decimal import Decimal, InvalidOperation
import logging
import os
import re
from dataclasses import dataclass
from typing import Iterable

from dotenv import load_dotenv

# interpolate=False: a "$" or "${...}" inside a secret must never be expanded.
load_dotenv(interpolate=False)

logger = logging.getLogger(__name__)

_DB_STAFF_IDS: frozenset[int] = frozenset()


def set_runtime_staff_ids(ids: Iterable[int]) -> None:
    global _DB_STAFF_IDS
    parsed: set[int] = set()
    for x in ids:
        try:
            v = int(x)
            if v > 0:
                parsed.add(v)
        except (TypeError, ValueError):
            continue
    _DB_STAFF_IDS = frozenset(parsed)


_BOT_TOKEN_RE = re.compile(r"^\d{6,12}:[A-Za-z0-9_-]{30,50}$")
_BEP20_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")


def _parse_admin_ids(raw: str) -> tuple[int, ...]:
    ids: list[int] = []
    for part in raw.split(","):
        cleaned = part.strip()
        if not cleaned:
            continue
        try:
            value = int(cleaned)
        except ValueError as exc:
            raise ValueError(f"ADMIN_IDS ina thamani isiyo sahihi: {cleaned!r} (inapaswa kuwa namba tu)") from exc
        if value <= 0:
            raise ValueError("ADMIN_IDS lazima ziwe namba chanya za Telegram user ID")
        if value not in ids:
            ids.append(value)
    return tuple(ids)


def _parse_staff_ids(raw: str, admin_ids: tuple[int, ...]) -> tuple[int, ...]:
    ids: list[int] = []
    for part in raw.split(","):
        cleaned = part.strip()
        if not cleaned:
            continue
        try:
            value = int(cleaned)
        except ValueError as exc:
            raise ValueError(f"STAFF_IDS ina thamani isiyo sahihi: {cleaned!r}") from exc
        if value <= 0:
            raise ValueError("STAFF_IDS lazima ziwe namba chanya za Telegram user ID")
        if value not in admin_ids and value not in ids:
            ids.append(value)
    return tuple(ids)


def _int_env(name: str, default: int, minimum: int, maximum: int) -> int:
    raw = os.getenv(name, str(default)).strip()
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} lazima iwe namba kamili (umeweka {raw!r})") from exc
    return max(minimum, min(maximum, value))



def _env_bep20_fee_tolerance() -> Decimal:
    raw = os.getenv("BEP20_FEE_TOLERANCE_USDT", "0.05").strip().replace(",", ".")
    try:
        val = Decimal(raw or "0.05")
        if not val.is_finite() or val < Decimal("0"):
            return Decimal("0.05")
        if val > Decimal("1.00"):
            logger.warning("BEP20_FEE_TOLERANCE_USDT=%s exceeds safe cap 1.00; using 0.05", val)
            return Decimal("0.05")
        return val
    except (InvalidOperation, ValueError):
        return Decimal("0.05")



def _env_sms_webhook_secret() -> str:
    return os.getenv("SELCOM_SMS_WEBHOOK_SECRET", "").strip()

def _env_sms_webhook_host() -> str:
    return os.getenv("SELCOM_SMS_WEBHOOK_HOST", "127.0.0.1").strip() or "127.0.0.1"

def _env_sms_webhook_port() -> int:
    try:
        p = int(os.getenv("SELCOM_SMS_WEBHOOK_PORT", "8787").strip() or "8787")
        return p if 1024 <= p <= 65535 else 8787
    except ValueError:
        return 8787

@dataclass
class Settings:
    bot_token: str
    admin_ids: tuple[int, ...]
    binance_api_key: str
    binance_api_secret: str
    binance_pay_id: str
    binance_pay_nickname: str
    usdt_bep20_address: str
    support_contact: str
    store_name: str
    order_expire_minutes: int
    late_payment_grace_minutes: int
    check_interval_seconds: int
    low_stock_threshold: int
    db_path: str
    log_level: str
    redeem_secret: str
    redeem_enc_key: str = ""          # optional Fernet key; derived from REDEEM_SECRET when empty
    redeem_valid_days: int = 0        # 0 = redeem codes never expire
    backup_passphrase: str = ""       # when set, the .env inside a Telegram "full backup" is encrypted with it
    max_unpaid_orders: int = 5
    unpaid_window_minutes: int = 30
    auto_backup_hour_utc: int = 21
    # ---- Selcom Lipa Namba (manual TZS payment, screenshot + admin approval) ----
    selcom_lipa_number: str = ""
    usdt_to_tzs_rate: int = 2700      # default rate; the admin can override it in /admin (bot_settings)
    selcom_order_expire_minutes: int = 20
    bep20_fee_tolerance_usdt: Decimal = field(default_factory=_env_bep20_fee_tolerance)
    selcom_sms_webhook_secret: str = field(default_factory=_env_sms_webhook_secret)
    webhook_domain: str = ""
    selcom_sms_webhook_host: str = field(default_factory=_env_sms_webhook_host)
    selcom_sms_webhook_port: int = field(default_factory=_env_sms_webhook_port)
    max_awaiting_approval: int = 2    # per user: screenshots waiting for an admin at the same time

    display_timezone: str = "Africa/Dar_es_Salaam"
    support_group_id: int | None = None
    staff_ids: tuple[int, ...] = ()
    enable_binance_pay: bool = True
    enable_bep20: bool = True
    enable_selcom: bool = True
    # ---- Dalipay AutoPay (API USSD Push + HMAC-SHA256 Signed Webhooks) ----
    dalipay_base_url: str = "https://app.dalipay.co.tz"
    dalipay_public_key: str = ""
    dalipay_secret_key: str = ""
    dalipay_callback_secret: str = ""
    dalipay_webhook_url: str = ""
    enable_dalipay: bool = True
    xui_url: str = ""
    xui_user: str = ""
    xui_pass: str = ""
    xui_api_token: str = ""
    xui_inbound_id: int = 0
    xui_host: str = ""
    xui_port: int = 443
    xui_protocol: str = "vless"
    xui_trial_enabled: bool = False
    xui_trial_inbound_id: int = 0
    xui_trial_gb: float = 0.5
    xui_trial_hours: int = 24
    xui_trial_protocol: str = ""
    xui_trial_host: str = ""
    xui_trial_sni: str = ""
    xui_trial_port: int = 0
    xui_trial_max_per_user: int = 3
    welcome_message: str = ""
    turnstile_site_key: str = ""
    turnstile_secret_key: str = ""

    @property
    def all_staff_ids(self) -> tuple[int, ...]:
        out: list[int] = []
        for uid in (*self.staff_ids, *sorted(_DB_STAFF_IDS)):
            if uid not in self.admin_ids and uid not in out:
                out.append(uid)
        return tuple(out)

    @property
    def operator_ids(self) -> tuple[int, ...]:
        out: list[int] = []
        for uid in (*self.admin_ids, *self.all_staff_ids):
            if uid not in out:
                out.append(uid)
        return tuple(out)

    def is_owner(self, user_id: int) -> bool:
        return int(user_id) in self.admin_ids

    def is_staff(self, user_id: int) -> bool:
        return int(user_id) in self.all_staff_ids

    def is_operator(self, user_id: int) -> bool:
        uid = int(user_id)
        return uid in self.admin_ids or uid in self.all_staff_ids

    @property
    def has_binance(self) -> bool:
        return bool(
            self.binance_api_key
            and self.binance_api_secret
            and ((self.binance_pay_id and self.enable_binance_pay) or (self.usdt_bep20_address and self.enable_bep20))
        )

    @property
    def has_dalipay(self) -> bool:
        return bool(self.dalipay_public_key and self.dalipay_secret_key and self.enable_dalipay)

    def enabled_payment_methods(self) -> list[str]:
        methods: list[str] = []
        has_api = bool(self.binance_api_key and self.binance_api_secret)
        if self.binance_pay_id and has_api and self.enable_binance_pay:
            methods.append("BINANCE_PAY")
        if self.usdt_bep20_address and has_api and self.enable_bep20:
            methods.append("BEP20")
        if self.has_dalipay:
            methods.append("DALIPAY")
        elif self.selcom_lipa_number and self.enable_selcom:
            methods.append("SELCOM_LIPA")
        return methods


def load_settings() -> Settings:
    bot_token = os.getenv("BOT_TOKEN", "").strip()
    if not bot_token:
        raise ValueError("BOT_TOKEN haipo kwenye .env")
    if not _BOT_TOKEN_RE.match(bot_token):
        raise ValueError("BOT_TOKEN haionekani sahihi. Nakili tena kutoka @BotFather bila nafasi.")

    binance_api_key = os.getenv("BINANCE_API_KEY", "").strip()
    binance_api_secret = os.getenv("BINANCE_API_SECRET", "").strip()

    admin_ids = _parse_admin_ids(os.getenv("ADMIN_IDS") or os.getenv("ADMIN_ID", ""))
    staff_ids = _parse_staff_ids(os.getenv("STAFF_IDS", ""), admin_ids)
    if not admin_ids:
        raise ValueError("ADMIN_IDS lazima iwe na angalau Telegram user ID moja kwenye .env")

    bep20 = os.getenv("USDT_BEP20_ADDRESS", "").strip()
    if bep20 and not _BEP20_RE.match(bep20):
        raise ValueError("USDT_BEP20_ADDRESS si sahihi (inapaswa kuanza na 0x na kuwa na herufi 42)")
    # NOTE: TRC20 support was removed. A leftover USDT_TRC20_ADDRESS in .env is ignored.

    db_path_pre = os.getenv("DB_PATH", "").strip() or "/app/data/esim_bot.db"
    redeem_secret = os.getenv("REDEEM_SECRET", "").strip()
    if len(redeem_secret) < 32:
        import secrets as _secrets
        from pathlib import Path as _Path
        sec_file = _Path(os.path.dirname(os.path.abspath(db_path_pre))) / ".redeem_secret"
        if sec_file.exists():
            redeem_secret = sec_file.read_text(encoding="utf-8").strip()
        if len(redeem_secret) < 32:
            sec_file.parent.mkdir(parents=True, exist_ok=True)
            redeem_secret = _secrets.token_urlsafe(48)
            sec_file.write_text(redeem_secret, encoding="utf-8")
            try:
                os.chmod(sec_file, 0o600)
            except OSError:
                pass
    redeem_enc_key = os.getenv("REDEEM_ENC_KEY", "").strip()
    if redeem_enc_key:
        try:
            from cryptography.fernet import Fernet

            Fernet(redeem_enc_key.encode("utf-8"))
        except Exception as exc:  # noqa: BLE001
            raise ValueError(
                "REDEEM_ENC_KEY si Fernet key sahihi. Tengeneza: "
                "python -c \"from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())\""
            ) from exc

    pay_id = os.getenv("BINANCE_PAY_ID", "").strip()
    if pay_id and not pay_id.isdigit():
        raise ValueError("BINANCE_PAY_ID lazima iwe namba tu")

    selcom_lipa = os.getenv("SELCOM_LIPA_NUMBER", "").strip().replace(" ", "")
    if selcom_lipa and not selcom_lipa.isdigit():
        raise ValueError("SELCOM_LIPA_NUMBER lazima iwe namba tu (mfano 70001264)")

    # Binance API keys can also be configured later inside Telegram (/admin -> Setup)
    display_timezone = os.getenv("DISPLAY_TIMEZONE", "Africa/Dar_es_Salaam").strip() or "Africa/Dar_es_Salaam"
    raw_sg = os.getenv("SUPPORT_GROUP_ID", "").strip()
    try:
        support_group_id = int(raw_sg) if raw_sg else None
    except ValueError:
        logger.warning("Ignoring invalid SUPPORT_GROUP_ID: %r", raw_sg)
        support_group_id = None

    settings = Settings(
        bot_token=bot_token,
        admin_ids=admin_ids,
        binance_api_key=binance_api_key,
        binance_api_secret=binance_api_secret,
        binance_pay_id=pay_id,
        binance_pay_nickname=os.getenv("BINANCE_PAY_NICKNAME", "Global eSIM Store").strip(),
        usdt_bep20_address=bep20,
        support_contact=os.getenv("SUPPORT_CONTACT", "Live Support (ndani ya Bot)").strip() or "Live Support (ndani ya Bot)",
        store_name=os.getenv("STORE_NAME", "Global eSIM Store").strip(),
        turnstile_site_key=os.getenv("TURNSTILE_SITE_KEY", "").strip(),
        turnstile_secret_key=os.getenv("TURNSTILE_SECRET_KEY", "").strip(),
        welcome_message=os.getenv("WELCOME_MESSAGE", "").strip(),
        order_expire_minutes=_int_env("ORDER_EXPIRE_MINUTES", 15, 5, 120),
        late_payment_grace_minutes=_int_env("LATE_PAYMENT_GRACE_MINUTES", 120, 0, 1440),
        check_interval_seconds=_int_env("CHECK_INTERVAL_SECONDS", 15, 10, 300),
        low_stock_threshold=_int_env("LOW_STOCK_THRESHOLD", 5, 1, 1000),
        db_path=db_path_pre,
        log_level=os.getenv("LOG_LEVEL", "INFO").strip().upper(),
        auto_backup_hour_utc=_int_env("AUTO_BACKUP_HOUR_UTC", 21, 0, 23),
        redeem_secret=redeem_secret,
        redeem_enc_key=redeem_enc_key,
        redeem_valid_days=_int_env("REDEEM_VALID_DAYS", 0, 0, 3650),
        backup_passphrase=os.getenv("BACKUP_PASSPHRASE", "").strip(),
        max_unpaid_orders=_int_env("MAX_UNPAID_ORDERS", 5, 1, 50),
        unpaid_window_minutes=_int_env("UNPAID_WINDOW_MINUTES", 30, 5, 1440),
        selcom_lipa_number=selcom_lipa,
        usdt_to_tzs_rate=_int_env("USDT_TO_TZS_RATE", 2700, 1, 100000),
        selcom_order_expire_minutes=_int_env("SELCOM_ORDER_EXPIRE_MINUTES", 20, 10, 1440),
        max_awaiting_approval=_int_env("MAX_AWAITING_APPROVAL", 2, 1, 20),
        display_timezone=display_timezone,
        support_group_id=support_group_id,
        staff_ids=staff_ids,
    )

    # Payment methods can be configured live inside Telegram (/admin -> Setup)

    return settings



def _cfg_fernet(secret: str):
    import base64
    import hashlib
    from cryptography.fernet import Fernet
    key = base64.urlsafe_b64encode(hashlib.sha256(f"cfg-secret:{secret}".encode("utf-8")).digest())
    return Fernet(key)


def encrypt_secret(val: str, secret: str) -> str:
    return _cfg_fernet(secret).encrypt(val.encode("utf-8")).decode("utf-8")


def decrypt_secret(token: str, secret: str) -> str:
    return _cfg_fernet(secret).decrypt(token.encode("utf-8")).decode("utf-8")


def mask_secret(val: str | None) -> str:
    v = (val or "").strip()
    if not v:
        return "Not set"
    if len(v) <= 10:
        return "•" * len(v)
    return f"{v[:4]}••••{v[-4:]}"


def apply_db_overrides(settings: Settings, overrides: dict[str, str], redeem_crypto=None) -> None:
    """Apply persisted Telegram admin overrides onto the live Settings object (Hot-Reload)."""
    def _dec(raw: str, key_name: str) -> str | None:
        if raw.startswith("ENC:"):
            try:
                return decrypt_secret(raw[4:], settings.redeem_secret)
            except Exception as exc:  # noqa: BLE001
                logger.error(
                    "CRITICAL: Failed to decrypt %s from bot_settings (%s). "
                    "Check REDEEM_SECRET / data/.redeem_secret! Keeping existing value.",
                    key_name,
                    type(exc).__name__,
                )
                return None
        return raw

    str_fields = {
        "cfg:store_name": "store_name",
        "cfg:support_contact": "support_contact",
        "cfg:binance_pay_id": "binance_pay_id",
        "cfg:binance_pay_nickname": "binance_pay_nickname",
        "cfg:usdt_bep20_address": "usdt_bep20_address",
        "cfg:selcom_lipa_number": "selcom_lipa_number",
    }
    for k, attr in str_fields.items():
        if k in overrides:
            val_s = (overrides[k] or "").strip()
            if val_s:
                if attr == "usdt_bep20_address" and not _BEP20_RE.match(val_s):
                    logger.warning("Ignoring invalid DB override for %s", k)
                    continue
                if attr in ("binance_pay_id", "selcom_lipa_number"):
                    val_s = val_s.replace(" ", "")
                    if not val_s.isdigit():
                        logger.warning("Ignoring invalid DB override for %s", k)
                        continue
            if attr == "support_contact" and not val_s:
                val_s = "Live Support (ndani ya Bot)"
            if attr == "store_name" and not val_s:
                val_s = "Global eSIM Store"
            setattr(settings, attr, val_s)

    for k, attr in (
        ("cfg:binance_api_key", "binance_api_key"),
        ("cfg:binance_api_secret", "binance_api_secret"),
        ("cfg:xui_url", "xui_url"),
        ("cfg:xui_user", "xui_user"),
        ("cfg:xui_pass", "xui_pass"),
        ("cfg:xui_api_token", "xui_api_token"),
        ("cfg:dalipay_base_url", "dalipay_base_url"),
        ("cfg:dalipay_public_key", "dalipay_public_key"),
        ("cfg:dalipay_secret_key", "dalipay_secret_key"),
        ("cfg:dalipay_callback_secret", "dalipay_callback_secret"),
        ("cfg:dalipay_webhook_url", "dalipay_webhook_url"),
    ):
        if k in overrides:
            val = _dec(overrides[k] or "", k)
            if val is not None:
                cleaned = val.strip()
                if attr == "dalipay_base_url" and not cleaned:
                    cleaned = "https://app.dalipay.co.tz"
                setattr(settings, attr, cleaned)

    for k, attr in (("cfg:xui_host", "xui_host"), ("cfg:xui_protocol", "xui_protocol")):
        if k in overrides:
            setattr(settings, attr, (overrides[k] or "").strip())
    if "cfg:xui_inbound_id" in overrides and str(overrides["cfg:xui_inbound_id"]).isdigit():
        settings.xui_inbound_id = max(0, int(overrides["cfg:xui_inbound_id"]))
    if "cfg:xui_port" in overrides and str(overrides["cfg:xui_port"]).isdigit():
        p_v = int(overrides["cfg:xui_port"])
        if 1 <= p_v <= 65535:
            settings.xui_port = p_v

    if "cfg:xui_trial_enabled" in overrides:
        settings.xui_trial_enabled = overrides["cfg:xui_trial_enabled"] == "1"
    if "cfg:xui_trial_inbound_id" in overrides and str(overrides["cfg:xui_trial_inbound_id"]).isdigit():
        settings.xui_trial_inbound_id = max(0, int(overrides["cfg:xui_trial_inbound_id"]))
    if "cfg:xui_trial_gb" in overrides:
        try:
            gb_t = float(str(overrides["cfg:xui_trial_gb"]).strip())
            if 0.05 <= gb_t <= 100.0:
                settings.xui_trial_gb = round(gb_t, 3)
        except ValueError:
            pass
    if "cfg:xui_trial_hours" in overrides and str(overrides["cfg:xui_trial_hours"]).isdigit():
        h_t = int(overrides["cfg:xui_trial_hours"])
        if 1 <= h_t <= 720:
            settings.xui_trial_hours = h_t
    if "cfg:xui_trial_protocol" in overrides:
        pr_t = (overrides["cfg:xui_trial_protocol"] or "").strip().lower()
        settings.xui_trial_protocol = pr_t if pr_t in ("", "vless", "vmess", "trojan") else ""
    for k_t, attr_t in (("cfg:xui_trial_host", "xui_trial_host"), ("cfg:xui_trial_sni", "xui_trial_sni")):
        if k_t in overrides:
            setattr(settings, attr_t, (overrides[k_t] or "").strip()[:120])
    if "cfg:xui_trial_port" in overrides and str(overrides["cfg:xui_trial_port"]).isdigit():
        tp_v = int(overrides["cfg:xui_trial_port"])
        if 0 <= tp_v <= 65535:
            settings.xui_trial_port = tp_v
    if "cfg:xui_trial_max_per_user" in overrides and str(overrides["cfg:xui_trial_max_per_user"]).isdigit():
        tm_v = int(overrides["cfg:xui_trial_max_per_user"])
        if 0 <= tm_v <= 50:
            settings.xui_trial_max_per_user = tm_v

    for k, attr, lo, hi in (
        ("cfg:order_expire_minutes", "order_expire_minutes", 5, 120),
        ("cfg:low_stock_threshold", "low_stock_threshold", 1, 1000),
    ):
        if k in overrides and str(overrides[k]).isdigit():
            setattr(settings, attr, max(lo, min(hi, int(overrides[k]))))

    for k, attr in (
        ("cfg:pay_on_binance_pay", "enable_binance_pay"),
        ("cfg:pay_on_bep20", "enable_bep20"),
        ("cfg:pay_on_selcom", "enable_selcom"),
        ("cfg:pay_on_dalipay", "enable_dalipay"),
    ):
        if k in overrides:
            setattr(settings, attr, overrides[k] == "1")
    if "cfg:webhook_domain" in overrides:
        _wd_raw = str(overrides.get("cfg:webhook_domain") or "").strip()
        if not _wd_raw:
            settings.webhook_domain = ""
        else:
            _wd_clean = _wd_raw.lower()
            for _pfx in ("https://", "http://"):
                if _wd_clean.startswith(_pfx):
                    _wd_clean = _wd_clean[len(_pfx):]
            _wd_clean = _wd_clean.split("/", 1)[0].strip().rstrip(".")
            if _wd_clean and not any(ch.isspace() for ch in _wd_clean) and "." in _wd_clean:
                settings.webhook_domain = _wd_clean[:120]
    if "cfg:selcom_sms_webhook_secret" in overrides:
        _ss_raw = str(overrides.get("cfg:selcom_sms_webhook_secret") or "").strip()
        if not _ss_raw:
            settings.selcom_sms_webhook_secret = ""
        elif _ss_raw.startswith("ENC:"):
            try:
                settings.selcom_sms_webhook_secret = decrypt_secret(_ss_raw[4:], settings.redeem_secret)
            except Exception as exc:  # noqa: BLE001
                logger.error(
                    "CRITICAL: Failed to decrypt cfg:selcom_sms_webhook_secret from bot_settings (%s). "
                    "Check REDEEM_SECRET / data/.redeem_secret! Keeping existing value.",
                    type(exc).__name__,
                )
        else:
            settings.selcom_sms_webhook_secret = _ss_raw
    if "cfg:welcome_message" in overrides:
        _wm_raw = str(overrides.get("cfg:welcome_message") or "").strip()
        settings.welcome_message = _wm_raw[:1800] if _wm_raw else ""
    if "cfg:turnstile_site_key" in overrides:
        settings.turnstile_site_key = str(overrides.get("cfg:turnstile_site_key") or "").strip()[:120]
    if "cfg:turnstile_secret_key" in overrides:
        _ts_dec = _dec(overrides.get("cfg:turnstile_secret_key") or "", "cfg:turnstile_secret_key")
        if _ts_dec is not None:
            settings.turnstile_secret_key = _ts_dec.strip()[:180]
