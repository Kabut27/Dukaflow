"""Hardened Web Email+Password Authentication, Cloudflare Turnstile, Recovery Reset & Web Delivery Proxy."""
from __future__ import annotations

import asyncio
import base64
import collections
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import time
import urllib.parse
import urllib.request
from types import SimpleNamespace
from typing import Any

logger = logging.getLogger(__name__)

_EMAIL_RE = re.compile(r"^[a-z0-9._%+\-]{2,64}@[a-z0-9.\-]{2,120}\.[a-z]{2,24}$")
_SESSION_TTL_S = 7 * 86400
_MAX_FAILS = 5
_LOCKOUT_S = 15 * 60
_REG_WINDOW_S = 3600.0
_REG_MAX_PER_IP = 3
_REG_BUCKETS: dict[str, collections.deque[float]] = {}
_TABLES_READY_DB_IDS: set[int] = set()


def get_client_ip(headers: dict[str, str]) -> str:
    """Extract client IP safely without trusting spoofable leftmost XFF or untrusted CF headers."""
    if os.getenv("TRUST_CLOUDFLARE_PROXY", "0").strip() == "1":
        cf_ip = str(headers.get("cf-connecting-ip") or "").strip()
        if cf_ip:
            return cf_ip[:64]
    xff = str(headers.get("x-forwarded-for") or "").strip()
    if xff:
        parts = [p.strip() for p in xff.split(",") if p.strip()]
        if parts:
            return parts[-1][:64]
    xri = str(headers.get("x-real-ip") or headers.get("remote-addr") or "").strip()
    return (xri or "local")[:64]


def _check_reg_ip_limit(ip: str) -> bool:
    if ip in ("", "local", "127.0.0.1", "::1"):
        return True
    now = time.monotonic()
    cutoff = now - _REG_WINDOW_S
    dq = _REG_BUCKETS.get(ip)
    if dq is None:
        if len(_REG_BUCKETS) > 5000:
            stale = [k for k, v in _REG_BUCKETS.items() if not v or v[-1] < cutoff]
            for k in stale:
                _REG_BUCKETS.pop(k, None)
            if len(_REG_BUCKETS) > 5000:
                for k in list(_REG_BUCKETS.keys())[:2500]:
                    _REG_BUCKETS.pop(k, None)
        dq = collections.deque()
        _REG_BUCKETS[ip] = dq
    while dq and dq[0] < cutoff:
        dq.popleft()
    if len(dq) >= _REG_MAX_PER_IP:
        return False
    dq.append(now)
    return True


def reset_web_auth_limiters() -> None:
    _REG_BUCKETS.clear()


def normalize_email(raw: str) -> str:
    return str(raw or "").strip().lower()


def validate_email(email: str) -> bool:
    return bool(_EMAIL_RE.match(email)) and len(email) <= 180


def validate_password(password: str) -> tuple[bool, str]:
    pw = str(password or "")
    if len(pw) < 8:
        return False, "Password lazima iwe na angalau herufi 8."
    if len(pw) > 128:
        return False, "Password ni ndefu sana."
    if not (any(c.isalpha() for c in pw) and any(c.isdigit() for c in pw)):
        return False, "Password lazima ichanganye herufi na namba (mf. Duka2026)."
    return True, ""


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=16384, r=8, p=1, dklen=32)
    return f"scrypt$16384$8$1${salt.hex()}${dk.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        parts = str(stored or "").split("$")
        if len(parts) != 6 or parts[0] != "scrypt":
            return False
        n_v, r_v, p_v = int(parts[1]), int(parts[2]), int(parts[3])
        salt = bytes.fromhex(parts[4])
        expected = bytes.fromhex(parts[5])
        calc = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=n_v, r=r_v, p=p_v, dklen=len(expected))
        return hmac.compare_digest(calc, expected)
    except Exception:
        return False


def generate_recovery_code() -> str:
    raw = secrets.token_hex(6).upper()
    return f"DF-{raw[0:4]}-{raw[4:8]}-{raw[8:12]}"


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


async def _ensure_tables(db: Any) -> None:
    db_key = id(db)
    if db_key in _TABLES_READY_DB_IDS:
        return

    def _create() -> None:
        conn = getattr(db, "_conn", None)
        if conn is None:
            return
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS web_accounts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER UNIQUE NOT NULL,
                email TEXT UNIQUE NOT NULL,
                full_name TEXT NOT NULL DEFAULT '',
                password_hash TEXT NOT NULL,
                recovery_hash TEXT NOT NULL DEFAULT '',
                failed_attempts INTEGER NOT NULL DEFAULT 0,
                locked_until INTEGER NOT NULL DEFAULT 0,
                created_at INTEGER NOT NULL,
                last_login_at INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        cols = {r[1] for r in conn.execute("PRAGMA table_info(web_accounts)").fetchall()}
        if "recovery_hash" not in cols:
            conn.execute("ALTER TABLE web_accounts ADD COLUMN recovery_hash TEXT NOT NULL DEFAULT ''")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS web_sessions (
                token_hash TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                email TEXT NOT NULL,
                created_at INTEGER NOT NULL,
                expires_at INTEGER NOT NULL,
                user_agent TEXT NOT NULL DEFAULT ''
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS web_deliveries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                order_id INTEGER NOT NULL,
                kind TEXT NOT NULL DEFAULT 'TEXT',
                label TEXT NOT NULL DEFAULT '',
                content_text TEXT NOT NULL DEFAULT '',
                file_name TEXT NOT NULL DEFAULT '',
                mime_type TEXT NOT NULL DEFAULT '',
                file_b64 TEXT NOT NULL DEFAULT '',
                created_at INTEGER NOT NULL
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_web_sessions_uid ON web_sessions(user_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_web_deliveries_oid ON web_deliveries(order_id)")
        conn.commit()

    if hasattr(db, "_run_db"):
        await db._run_db(_create)
    else:
        _create()
    _TABLES_READY_DB_IDS.add(db_key)


async def record_web_delivery(
    db: Any,
    order_id: int,
    *,
    kind: str = "TEXT",
    label: str = "",
    content_text: str = "",
    file_name: str = "",
    mime_type: str = "",
    file_b64: str = "",
) -> None:
    await _ensure_tables(db)
    now = int(time.time())

    def _ins() -> None:
        conn = getattr(db, "_conn", None)
        if conn is None:
            return
        conn.execute(
            """
            INSERT INTO web_deliveries (order_id, kind, label, content_text, file_name, mime_type, file_b64, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (int(order_id), kind[:20], label[:80], content_text[:8000], file_name[:120], mime_type[:80], file_b64, now),
        )
        conn.commit()

    if hasattr(db, "_run_db"):
        await db._run_db(_ins)
    else:
        _ins()


async def get_web_deliveries(db: Any, order_id: int) -> list[dict[str, Any]]:
    await _ensure_tables(db)

    def _sel() -> list[dict[str, Any]]:
        conn = getattr(db, "_conn", None)
        if conn is None:
            return []
        rows = conn.execute(
            "SELECT kind, label, content_text, file_name, mime_type, file_b64 FROM web_deliveries WHERE order_id = ? ORDER BY id ASC",
            (int(order_id),),
        ).fetchall()
        return [dict(r) for r in rows]

    return await db._run_db(_sel) if hasattr(db, "_run_db") else _sel()


class WebDeliveryProxyBot:
    """Proxy around Telegram Bot for Web customers (uid < 0): runs full delivery pipeline
    (3x-ui VPN, SSH, Gift codes, QR photos, files), captures everything sent to chat_id < 0
    into `web_deliveries` for on-screen display/download, and forwards admin alerts to real bot.
    """

    def __init__(self, real_bot: Any, db: Any, order_id: int, web_chat_id: int) -> None:
        self._real = real_bot
        self._db = db
        self._order_id = int(order_id)
        self._web_chat_id = int(web_chat_id)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)

    @staticmethod
    def _strip_html(s: str) -> str:
        t = re.sub(r"<br\s*/?>", "\n", str(s or ""), flags=re.IGNORECASE)
        t = re.sub(r"</?(?:b|i|u|s|code|pre|blockquote|a|strong|em)[^>]*>", "", t, flags=re.IGNORECASE)
        return t.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&").replace("&quot;", '"').strip()

    async def _extract_bytes(self, media: Any, default_name: str = "") -> tuple[bytes, str]:
        if isinstance(media, (bytes, bytearray)):
            return bytes(media), default_name
        if hasattr(media, "getvalue"):
            try:
                raw = media.getvalue()
                fname = str(getattr(media, "name", "") or default_name)
                return (bytes(raw) if isinstance(raw, (bytes, bytearray)) else str(raw).encode("utf-8")), fname
            except Exception:
                return b"", default_name
        if hasattr(media, "read"):
            try:
                pos = media.tell() if hasattr(media, "tell") else None
                raw = media.read()
                if pos is not None and hasattr(media, "seek"):
                    media.seek(pos)
                fname = str(getattr(media, "name", "") or default_name)
                return (bytes(raw) if isinstance(raw, (bytes, bytearray)) else str(raw).encode("utf-8")), fname
            except Exception:
                return b"", default_name
        if hasattr(media, "input_file_content"):
            try:
                raw = media.input_file_content
                fname = str(getattr(media, "filename", "") or default_name)
                return (bytes(raw) if isinstance(raw, (bytes, bytearray)) else b""), fname
            except Exception:
                return b"", default_name
        if isinstance(media, str) and media and hasattr(self._real, "get_file"):
            try:
                f_obj = await self._real.get_file(media)
                if hasattr(f_obj, "download_as_bytearray"):
                    return bytes(await f_obj.download_as_bytearray()), default_name
            except Exception:
                pass
        return b"", default_name

    def _is_web_target(self, chat_id: Any) -> bool:
        try:
            return int(chat_id) == self._web_chat_id or int(chat_id) < 0
        except (TypeError, ValueError):
            return False

    async def send_chat_action(self, chat_id: Any, *args: Any, **kwargs: Any) -> bool:
        if self._is_web_target(chat_id):
            return True
        return await self._real.send_chat_action(chat_id=chat_id, *args, **kwargs)

    async def send_message(self, chat_id: Any, text: str = "", **kwargs: Any) -> Any:
        if not self._is_web_target(chat_id):
            return await self._real.send_message(chat_id=chat_id, text=text, **kwargs)
        clean = self._strip_html(text)
        if clean:
            await record_web_delivery(self._db, self._order_id, kind="TEXT", label="Delivery", content_text=clean)
        return SimpleNamespace(message_id=0, text=clean)

    async def send_photo(self, chat_id: Any, photo: Any = None, caption: str = "", **kwargs: Any) -> Any:
        if not self._is_web_target(chat_id):
            return await self._real.send_photo(chat_id=chat_id, photo=photo, caption=caption, **kwargs)
        raw, fname = await self._extract_bytes(photo, "qr.png")
        b64 = ""
        mime = "image/png"
        if raw and len(raw) <= 2_500_000:
            if raw[:3] == b"\xff\xd8\xff":
                mime = "image/jpeg"
                if not fname.lower().endswith((".jpg", ".jpeg")):
                    fname = "qr.jpg"
            b64 = base64.b64encode(raw).decode("ascii")
        clean_cap = self._strip_html(caption)
        await record_web_delivery(
            self._db, self._order_id, kind="IMAGE" if b64 else "TEXT",
            label="QR Image", content_text=clean_cap, file_name=fname or "qr.png", mime_type=mime, file_b64=b64,
        )
        return SimpleNamespace(message_id=0, photo=[SimpleNamespace(file_id="", file_unique_id="")], caption=clean_cap)

    async def send_document(self, chat_id: Any, document: Any = None, caption: str = "", filename: str = "", **kwargs: Any) -> Any:
        if not self._is_web_target(chat_id):
            return await self._real.send_document(chat_id=chat_id, document=document, caption=caption, filename=filename, **kwargs)
        raw, fname = await self._extract_bytes(document, filename or "config.txt")
        eff_name = filename or fname or "config.txt"
        b64 = ""
        if raw and len(raw) <= 2_500_000:
            b64 = base64.b64encode(raw).decode("ascii")
        clean_cap = self._strip_html(caption)
        await record_web_delivery(
            self._db, self._order_id, kind="FILE" if b64 else "TEXT",
            label=eff_name, content_text=clean_cap, file_name=eff_name, mime_type="application/octet-stream", file_b64=b64,
        )
        return SimpleNamespace(message_id=0, document=SimpleNamespace(file_id="", file_unique_id=""), caption=clean_cap)


def _safe_dec_ts(raw: str, db: Any, settings: Any) -> str:
    if not raw.upper().startswith("ENC:"):
        return raw
    tok = raw[4:]
    from app.config import decrypt_secret
    for k in (getattr(settings, "redeem_secret", ""), getattr(getattr(db, "redeem", None), "secret", "")):
        if not k:
            continue
        try:
            out = decrypt_secret(tok, k)
            if out:
                return str(out)
        except Exception:
            pass
    return ""


async def get_turnstile_keys(db: Any, settings: Any) -> tuple[str, str]:
    site_k = (
        (await db.get_setting("cfg:turnstile_site_key", "")).strip()
        or str(getattr(settings, "turnstile_site_key", "") or "").strip()
        or os.getenv("TURNSTILE_SITE_KEY", "").strip()
    )
    sec_raw = (
        (await db.get_setting("cfg:turnstile_secret_key", "")).strip()
        or str(getattr(settings, "turnstile_secret_key", "") or "").strip()
        or os.getenv("TURNSTILE_SECRET_KEY", "").strip()
    )
    sec_k = _safe_dec_ts(sec_raw, db, settings)
    return site_k, sec_k


def _verify_turnstile_sync(secret_key: str, token: str, remote_ip: str = "") -> tuple[bool, str]:
    if not token:
        return False, "captcha_required"
    data = {"secret": secret_key, "response": token}
    if remote_ip and remote_ip not in ("local", "127.0.0.1", "::1"):
        data["remoteip"] = remote_ip
    encoded = urllib.parse.urlencode(data).encode("utf-8")
    req = urllib.request.Request(
        "https://challenges.cloudflare.com/turnstile/v0/siteverify",
        data=encoded,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            body = json.loads(resp.read().decode("utf-8", errors="replace"))
        if body.get("success") is True:
            return True, ""
        codes = ",".join(body.get("error-codes") or [])
        return False, f"captcha_failed:{codes or 'invalid'}"
    except Exception as exc:
        logger.warning("Cloudflare Turnstile verify error: %s", exc)
        return False, "captcha_network_error"


async def verify_turnstile(db: Any, settings: Any, token: str, remote_ip: str = "") -> tuple[bool, str]:
    site_k, sec_k = await get_turnstile_keys(db, settings)
    if not (site_k and sec_k):
        return True, ""
    return await asyncio.to_thread(_verify_turnstile_sync, sec_k, str(token or "").strip(), remote_ip)


async def verify_web_session(db: Any, raw_token: str) -> dict[str, Any] | None:
    tok = str(raw_token or "").strip()
    if len(tok) < 20:
        return None
    await _ensure_tables(db)
    t_hash = _hash_token(tok)
    now = int(time.time())

    def _lookup() -> dict[str, Any] | None:
        conn = getattr(db, "_conn", None)
        if conn is None:
            return None
        row = conn.execute(
            """
            SELECT s.user_id, s.email, s.expires_at, a.full_name
            FROM web_sessions s
            JOIN web_accounts a ON a.user_id = s.user_id
            WHERE s.token_hash = ?
            """,
            (t_hash,),
        ).fetchone()
        if not row:
            return None
        if int(row["expires_at"]) <= now:
            conn.execute("DELETE FROM web_sessions WHERE token_hash = ?", (t_hash,))
            conn.commit()
            return None
        return {
            "id": int(row["user_id"]),
            "username": str(row["email"]),
            "email": str(row["email"]),
            "full_name": str(row["full_name"] or row["email"].split("@")[0]),
            "language_code": "sw",
            "auth_kind": "web",
        }

    return await db._run_db(_lookup) if hasattr(db, "_run_db") else _lookup()


def _parse_json(body_bytes: bytes | None) -> dict[str, Any] | None:
    try:
        data = json.loads((body_bytes or b"{}").decode("utf-8", errors="replace"))
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


async def _create_session(db: Any, uid: int, email: str, user_agent: str = "") -> tuple[str, int]:
    token = secrets.token_urlsafe(32)
    t_hash = _hash_token(token)
    now = int(time.time())
    exp = now + _SESSION_TTL_S

    def _ins() -> None:
        conn = getattr(db, "_conn", None)
        if conn is None:
            return
        conn.execute("DELETE FROM web_sessions WHERE expires_at <= ?", (now,))
        conn.execute(
            "INSERT INTO web_sessions (token_hash, user_id, email, created_at, expires_at, user_agent) VALUES (?, ?, ?, ?, ?, ?)",
            (t_hash, uid, email, now, exp, user_agent[:180]),
        )
        conn.commit()

    if hasattr(db, "_run_db"):
        await db._run_db(_ins)
    else:
        _ins()
    return token, exp


async def handle_web_auth_api(
    *,
    method: str,
    path: str,
    headers: dict[str, str],
    body_bytes: bytes | None,
    db: Any,
    settings: Any,
) -> tuple[int, str, dict[str, Any]]:
    await _ensure_tables(db)
    remote_ip = get_client_ip(headers)
    ua = str(headers.get("user-agent") or "")[:180]

    if method == "GET" and path == "/api/shop/auth/config":
        site_k, sec_k = await get_turnstile_keys(db, settings)
        return 200, "OK", {
            "ok": True,
            "turnstile_enabled": bool(site_k and sec_k),
            "turnstile_site_key": site_k if (site_k and sec_k) else "",
        }

    if method == "POST" and path == "/api/shop/auth/register":
        if not _check_reg_ip_limit(remote_ip):
            return 429, "Too Many Requests", {"ok": False, "error": "Umeunda akaunti nyingi sana kwa saa hii. Jaribu tena baadaye."}
        payload = _parse_json(body_bytes) or {}
        email = normalize_email(payload.get("email") or "")
        password = str(payload.get("password") or "")
        full_name = str(payload.get("full_name") or "").strip()[:60]
        cf_token = str(payload.get("cf_token") or "").strip()

        ok_cf, err_cf = await verify_turnstile(db, settings, cf_token, remote_ip)
        if not ok_cf:
            return 400, "Bad Request", {"ok": False, "error": err_cf}
        if not validate_email(email):
            return 400, "Bad Request", {"ok": False, "error": "invalid_email"}
        ok_pw, err_pw = validate_password(password)
        if not ok_pw:
            return 400, "Bad Request", {"ok": False, "error": err_pw}
        if not full_name:
            full_name = email.split("@")[0][:40]

        recovery_code = generate_recovery_code()
        pw_hash = await asyncio.to_thread(hash_password, password)
        rec_hash = await asyncio.to_thread(hash_password, recovery_code)
        now = int(time.time())

        def _register_sync() -> tuple[int | None, str]:
            conn = getattr(db, "_conn", None)
            if conn is None:
                return None, "db_unavailable"
            exists = conn.execute("SELECT 1 FROM web_accounts WHERE email = ?", (email,)).fetchone()
            if exists:
                return None, "email_already_registered"
            row_min = conn.execute("SELECT MIN(user_id) AS m FROM web_accounts").fetchone()
            min_uid = int(row_min["m"]) if (row_min and row_min["m"] is not None) else -1000000
            new_uid = min(min_uid - 1, -1000001)
            conn.execute(
                """
                INSERT INTO web_accounts (user_id, email, full_name, password_hash, recovery_hash, created_at, last_login_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (new_uid, email, full_name, pw_hash, rec_hash, now, now),
            )
            conn.commit()
            return new_uid, ""

        new_uid, reg_err = await (db._run_db(_register_sync) if hasattr(db, "_run_db") else _register_sync())
        if reg_err or new_uid is None:
            return 409, "Conflict", {"ok": False, "error": reg_err or "register_failed"}

        await db.upsert_user(new_uid, email, full_name)
        token, exp = await _create_session(db, new_uid, email, ua)
        return 200, "OK", {
            "ok": True,
            "token": token,
            "expires_at": exp,
            "recovery_code": recovery_code,
            "user": {"id": new_uid, "email": email, "full_name": full_name},
        }

    if method == "POST" and path == "/api/shop/auth/login":
        payload = _parse_json(body_bytes) or {}
        email = normalize_email(payload.get("email") or "")
        password = str(payload.get("password") or "")
        cf_token = str(payload.get("cf_token") or "").strip()

        ok_cf, err_cf = await verify_turnstile(db, settings, cf_token, remote_ip)
        if not ok_cf:
            return 400, "Bad Request", {"ok": False, "error": err_cf}
        if not email or not password:
            return 400, "Bad Request", {"ok": False, "error": "invalid_credentials"}

        now = int(time.time())

        def _fetch_acc() -> dict[str, Any] | None:
            conn = getattr(db, "_conn", None)
            if conn is None:
                return None
            r = conn.execute("SELECT * FROM web_accounts WHERE email = ?", (email,)).fetchone()
            return dict(r) if r else None

        acc = await (db._run_db(_fetch_acc) if hasattr(db, "_run_db") else _fetch_acc())
        if not acc:
            await asyncio.to_thread(verify_password, password, "scrypt$16384$8$1$" + ("00" * 16) + "$" + ("00" * 32))
            return 401, "Unauthorized", {"ok": False, "error": "Email au password si sahihi."}

        if int(acc.get("locked_until") or 0) > now:
            rem_m = max(1, (int(acc["locked_until"]) - now + 59) // 60)
            return 429, "Too Many Requests", {"ok": False, "error": f"Akaunti imefungwa kwa muda (majaribio mengi). Subiri dakika {rem_m}."}

        ok_pw = await asyncio.to_thread(verify_password, password, str(acc["password_hash"]))
        if not ok_pw:
            def _bump_fail_atomic() -> tuple[int, int]:
                conn = getattr(db, "_conn", None)
                if conn is None:
                    return 1, 0
                cur_t = int(time.time())
                lock_t = cur_t + _LOCKOUT_S
                conn.execute(
                    """
                    UPDATE web_accounts
                    SET failed_attempts = CASE
                            WHEN locked_until > 0 AND locked_until <= ? THEN 1
                            ELSE failed_attempts + 1
                        END,
                        locked_until = CASE
                            WHEN (CASE WHEN locked_until > 0 AND locked_until <= ? THEN 1 ELSE failed_attempts + 1 END) >= ?
                            THEN ?
                            ELSE 0
                        END
                    WHERE id = ?
                    """,
                    (cur_t, cur_t, _MAX_FAILS, lock_t, int(acc["id"])),
                )
                row_f = conn.execute("SELECT failed_attempts, locked_until FROM web_accounts WHERE id = ?", (int(acc["id"]),)).fetchone()
                conn.commit()
                return (int(row_f["failed_attempts"]), int(row_f["locked_until"])) if row_f else (1, 0)

            fails, lock_until = await (db._run_db(_bump_fail_atomic) if hasattr(db, "_run_db") else _bump_fail_atomic())
            if lock_until > 0:
                return 429, "Too Many Requests", {"ok": False, "error": "Majaribio 5 yameshindwa. Akaunti imefungwa dakika 15 kwa usalama."}
            return 401, "Unauthorized", {"ok": False, "error": "Email au password si sahihi."}

        uid = int(acc["user_id"])
        if db.is_user_banned_fast(uid):
            return 403, "Forbidden", {"ok": False, "error": "banned"}

        def _clear_fail() -> None:
            conn = getattr(db, "_conn", None)
            if conn is None:
                return
            conn.execute(
                "UPDATE web_accounts SET failed_attempts = 0, locked_until = 0, last_login_at = ? WHERE id = ?",
                (now, int(acc["id"])),
            )
            conn.commit()

        if hasattr(db, "_run_db"):
            await db._run_db(_clear_fail)
        else:
            _clear_fail()

        token, exp = await _create_session(db, uid, email, ua)
        return 200, "OK", {
            "ok": True,
            "token": token,
            "expires_at": exp,
            "user": {"id": uid, "email": email, "full_name": str(acc.get("full_name") or "")},
        }

    if method == "POST" and path == "/api/shop/auth/reset-password":
        payload = _parse_json(body_bytes) or {}
        email = normalize_email(payload.get("email") or "")
        rec_code = str(payload.get("recovery_code") or "").strip().upper()
        new_pw = str(payload.get("new_password") or "")
        cf_token = str(payload.get("cf_token") or "").strip()

        ok_cf, err_cf = await verify_turnstile(db, settings, cf_token, remote_ip)
        if not ok_cf:
            return 400, "Bad Request", {"ok": False, "error": err_cf}
        if not email or not rec_code:
            return 400, "Bad Request", {"ok": False, "error": "Weka Email na Recovery Code yako."}
        ok_pw, err_pw = validate_password(new_pw)
        if not ok_pw:
            return 400, "Bad Request", {"ok": False, "error": err_pw}

        def _get_acc() -> dict[str, Any] | None:
            conn = getattr(db, "_conn", None)
            if conn is None:
                return None
            r = conn.execute("SELECT * FROM web_accounts WHERE email = ?", (email,)).fetchone()
            return dict(r) if r else None

        acc = await (db._run_db(_get_acc) if hasattr(db, "_run_db") else _get_acc())
        stored_rec = str(acc.get("recovery_hash") or "") if acc else ""
        if not acc or not stored_rec:
            await asyncio.to_thread(verify_password, rec_code, "scrypt$16384$8$1$" + ("00" * 16) + "$" + ("00" * 32))
            return 401, "Unauthorized", {"ok": False, "error": "Email au Recovery Code si sahihi."}
        if db.is_user_banned_fast(int(acc["user_id"])):
            return 403, "Forbidden", {"ok": False, "error": "Akaunti hii imefungwa."}

        now = int(time.time())
        if int(acc.get("locked_until") or 0) > now:
            return 429, "Too Many Requests", {"ok": False, "error": "Akaunti imefungwa kwa muda. Jaribu baadaye."}

        ok_rec = await asyncio.to_thread(verify_password, rec_code, stored_rec)
        if not ok_rec:
            def _bump_r() -> None:
                conn = getattr(db, "_conn", None)
                if conn is None:
                    return
                cur_t = int(time.time())
                conn.execute(
                    "UPDATE web_accounts SET "
                    "failed_attempts = CASE WHEN locked_until > 0 AND locked_until <= ? THEN 1 ELSE failed_attempts + 1 END, "
                    "locked_until = CASE WHEN (CASE WHEN locked_until > 0 AND locked_until <= ? THEN 1 ELSE failed_attempts + 1 END) >= ? THEN ? ELSE 0 END "
                    "WHERE id = ?",
                    (cur_t, cur_t, _MAX_FAILS, cur_t + _LOCKOUT_S, int(acc["id"])),
                )
                conn.commit()

            if hasattr(db, "_run_db"):
                await db._run_db(_bump_r)
            else:
                _bump_r()
            return 401, "Unauthorized", {"ok": False, "error": "Email au Recovery Code si sahihi."}

        new_rec = generate_recovery_code()
        new_pw_h = await asyncio.to_thread(hash_password, new_pw)
        new_rec_h = await asyncio.to_thread(hash_password, new_rec)
        uid = int(acc["user_id"])

        def _apply_reset() -> None:
            conn = getattr(db, "_conn", None)
            if conn is None:
                return
            conn.execute(
                "UPDATE web_accounts SET password_hash = ?, recovery_hash = ?, failed_attempts = 0, locked_until = 0, last_login_at = ? WHERE id = ?",
                (new_pw_h, new_rec_h, now, int(acc["id"])),
            )
            conn.execute("DELETE FROM web_sessions WHERE user_id = ?", (uid,))
            conn.commit()

        if hasattr(db, "_run_db"):
            await db._run_db(_apply_reset)
        else:
            _apply_reset()

        token, exp = await _create_session(db, uid, email, ua)
        return 200, "OK", {
            "ok": True,
            "token": token,
            "expires_at": exp,
            "recovery_code": new_rec,
            "user": {"id": uid, "email": email, "full_name": str(acc.get("full_name") or "")},
        }

    if method == "POST" and path == "/api/shop/auth/logout":
        auth_hdr = (headers.get("authorization") or "").strip()
        tok = auth_hdr[7:].strip() if auth_hdr.lower().startswith("bearer ") else ""
        payload = _parse_json(body_bytes) or {}
        all_dev = bool(payload.get("all_devices"))
        if tok:
            t_hash = _hash_token(tok)
            sess_u = await verify_web_session(db, tok)

            def _del_sess() -> None:
                conn = getattr(db, "_conn", None)
                if conn is None:
                    return
                if all_dev and sess_u:
                    conn.execute("DELETE FROM web_sessions WHERE user_id = ?", (int(sess_u["id"]),))
                else:
                    conn.execute("DELETE FROM web_sessions WHERE token_hash = ?", (t_hash,))
                conn.commit()

            if hasattr(db, "_run_db"):
                await db._run_db(_del_sess)
            else:
                _del_sess()
        return 200, "OK", {"ok": True, "logged_out": True}

    return 404, "Not Found", {"ok": False, "error": "not_found"}

# ---------------- Professional Account Center APIs (Profile, Change Password, Sessions, Recovery) ----------------
async def get_web_account_details(db: Any, uid: int, current_token: str = "") -> dict[str, Any] | None:
    """Return profile metadata and active sessions for a web account (uid < 0)."""
    await _ensure_tables(db)
    cur_hash = _hash_token(current_token) if current_token else ""
    now = int(time.time())

    def _fetch() -> dict[str, Any] | None:
        conn = getattr(db, "_conn", None)
        if conn is None:
            return None
        acc = conn.execute(
            "SELECT user_id, email, full_name, recovery_hash, created_at, last_login_at FROM web_accounts WHERE user_id = ?",
            (int(uid),),
        ).fetchone()
        if not acc:
            return None
        conn.execute("DELETE FROM web_sessions WHERE expires_at <= ?", (now,))
        sess_rows = conn.execute(
            "SELECT token_hash, created_at, expires_at, user_agent FROM web_sessions WHERE user_id = ? ORDER BY created_at DESC LIMIT 20",
            (int(uid),),
        ).fetchall()
        conn.commit()
        sessions = [
            {
                "id": str(r["token_hash"])[:10],
                "user_agent": str(r["user_agent"] or "Web Browser")[:120],
                "created_at": int(r["created_at"] or 0),
                "expires_at": int(r["expires_at"] or 0),
                "is_current": bool(cur_hash and hmac.compare_digest(str(r["token_hash"]), cur_hash)),
            }
            for r in sess_rows
        ]
        return {
            "user_id": int(acc["user_id"]),
            "email": str(acc["email"] or ""),
            "full_name": str(acc["full_name"] or ""),
            "has_recovery_code": bool(str(acc["recovery_hash"] or "").strip()),
            "created_at": int(acc["created_at"] or 0),
            "last_login_at": int(acc["last_login_at"] or 0),
            "sessions": sessions,
        }

    return await db._run_db(_fetch) if hasattr(db, "_run_db") else _fetch()


async def handle_account_center_api(
    *,
    method: str,
    path: str,
    headers: dict[str, str],
    body_bytes: bytes | None,
    uid: int,
    auth_user: dict[str, Any],
    db: Any,
    settings: Any,
) -> tuple[int, str, dict[str, Any]] | None:
    """Handle `/api/shop/account/*` endpoints for both Web and Telegram users."""
    if not path.startswith("/api/shop/account/"):
        return None

    auth_kind = str(auth_user.get("auth_kind") or ("web" if uid < 0 else "telegram"))
    auth_hdr = (headers.get("authorization") or "").strip()
    cur_tok = auth_hdr[7:].strip() if auth_hdr.lower().startswith("bearer ") else ""

    if method == "GET" and path == "/api/shop/account/me":
        u_rec = await db.get_user(uid) or {}
        rate = await db.get_tzs_rate(settings.usdt_to_tzs_rate) if hasattr(db, "get_tzs_rate") else int(getattr(settings, "usdt_to_tzs_rate", 2700))
        bal_u = await db.get_wallet_balance_units(uid) if hasattr(db, "get_wallet_balance_units") else 0
        from decimal import Decimal
        bal_dec = (Decimal(int(bal_u or 0)) / Decimal(10000)).quantize(Decimal("0.01"))
        bal_tzs = int((bal_dec * Decimal(int(rate or 2700))).to_integral_value())

        def _order_counts() -> tuple[int, int, int]:
            conn = getattr(db, "_conn", None)
            if conn is None:
                return 0, 0, 0
            r_tot = conn.execute("SELECT COUNT(*) FROM orders WHERE user_id = ?", (int(uid),)).fetchone()
            r_paid = conn.execute("SELECT COUNT(*) FROM orders WHERE user_id = ? AND status = 'PAID' AND refunded_at IS NULL", (int(uid),)).fetchone()
            now_i = int(time.time())
            o_cols = {r[1] for r in conn.execute("PRAGMA table_info(orders)").fetchall()}
            if "xui_expiry_ts" in o_cols:
                r_srv = conn.execute(
                    "SELECT COUNT(*) FROM orders WHERE user_id = ? AND status = 'PAID' AND refunded_at IS NULL AND COALESCE(xui_expiry_ts, 0) > ?",
                    (int(uid), now_i),
                ).fetchone()
                srv_cnt = int(r_srv[0]) if r_srv else 0
            else:
                srv_cnt = 0
            return int(r_tot[0] if r_tot else 0), int(r_paid[0] if r_paid else 0), srv_cnt

        ord_total, ord_paid, srv_active = await (db._run_db(_order_counts) if hasattr(db, "_run_db") else _order_counts())
        v_me = (await db.get_vendor_by_user(uid)) if (uid != 0 and hasattr(db, "get_vendor_by_user")) else None
        web_det = (await get_web_account_details(db, uid, cur_tok)) if uid < 0 else None

        full_name = str(
            (web_det or {}).get("full_name")
            or u_rec.get("full_name")
            or auth_user.get("full_name")
            or ("User" if uid > 0 else "Web User")
        ).strip()
        email = str((web_det or {}).get("email") or auth_user.get("email") or "").strip()
        username = str(u_rec.get("username") or auth_user.get("username") or "").strip()

        return 200, "OK", {
            "ok": True,
            "profile": {
                "user_id": int(uid),
                "auth_kind": auth_kind,
                "full_name": full_name,
                "email": email,
                "username": "" if auth_kind == "web" else username,
                "lang": str(u_rec.get("lang") or auth_user.get("language_code") or "sw"),
                "created_at": int((web_det or {}).get("created_at") or u_rec.get("created_at") or 0),
                "last_login_at": int((web_det or {}).get("last_login_at") or 0),
                "has_recovery_code": bool((web_det or {}).get("has_recovery_code")),
                "wallet_usdt": f"{bal_dec:.2f}",
                "wallet_tzs": bal_tzs,
                "tzs_rate": int(rate or 2700),
                "orders_total": ord_total,
                "orders_paid": ord_paid,
                "active_services": srv_active,
                "is_vendor": bool(v_me),
                "vendor_status": str(v_me.get("status") or "").upper() if v_me else "",
                "vendor_shop_name": str(v_me.get("shop_name") or "") if v_me else "",
                "is_operator": bool(uid > 0 and settings.is_operator(uid)),
                "is_owner": bool(uid > 0 and settings.is_owner(uid)),
                "support_contact": str(getattr(settings, "support_contact", "") or ""),
                "sessions": (web_det or {}).get("sessions") or [],
            },
        }

    if method == "POST" and path == "/api/shop/account/profile":
        payload = _parse_json(body_bytes) or {}
        new_name = " ".join(str(payload.get("full_name") or "").strip().split())[:60]
        if len(new_name) < 2:
            return 400, "Bad Request", {"ok": False, "error": "Jina lazima liwe na angalau herufi 2."}

        await _ensure_tables(db)

        def _upd_name() -> None:
            conn = getattr(db, "_conn", None)
            if conn is None:
                return
            conn.execute("UPDATE users SET full_name = ? WHERE user_id = ?", (new_name, int(uid)))
            if uid < 0:
                conn.execute("UPDATE web_accounts SET full_name = ? WHERE user_id = ?", (new_name, int(uid)))
            conn.commit()

        if hasattr(db, "_run_db"):
            await db._run_db(_upd_name)
        else:
            _upd_name()
        return 200, "OK", {"ok": True, "full_name": new_name}

    if method == "POST" and path == "/api/shop/account/change-password":
        if uid >= 0 or auth_kind != "web":
            return 400, "Bad Request", {"ok": False, "error": "web_account_only"}
        payload = _parse_json(body_bytes) or {}
        cur_pw = str(payload.get("current_password") or "")
        new_pw = str(payload.get("new_password") or "")
        revoke_others = bool(payload.get("revoke_others", True))

        if not cur_pw:
            return 400, "Bad Request", {"ok": False, "error": "Weka password yako ya sasa."}
        ok_pw, err_pw = validate_password(new_pw)
        if not ok_pw:
            return 400, "Bad Request", {"ok": False, "error": err_pw}
        if cur_pw == new_pw:
            return 400, "Bad Request", {"ok": False, "error": "Password mpya haiwezi kufanana na ya zamani."}

        await _ensure_tables(db)

        def _get_acc() -> dict[str, Any] | None:
            conn = getattr(db, "_conn", None)
            if conn is None:
                return None
            r = conn.execute("SELECT * FROM web_accounts WHERE user_id = ?", (int(uid),)).fetchone()
            return dict(r) if r else None

        acc = await (db._run_db(_get_acc) if hasattr(db, "_run_db") else _get_acc())
        if not acc:
            return 404, "Not Found", {"ok": False, "error": "account_not_found"}

        now = int(time.time())
        if int(acc.get("locked_until") or 0) > now:
            return 429, "Too Many Requests", {"ok": False, "error": "Akaunti imefungwa kwa muda kutokana na majaribio mengi."}

        ok_cur = await asyncio.to_thread(verify_password, cur_pw, str(acc["password_hash"]))
        if not ok_cur:
            def _bump_cp() -> None:
                conn = getattr(db, "_conn", None)
                if conn is None:
                    return
                t_now = int(time.time())
                conn.execute(
                    "UPDATE web_accounts SET "
                    "failed_attempts = CASE WHEN locked_until > 0 AND locked_until <= ? THEN 1 ELSE failed_attempts + 1 END, "
                    "locked_until = CASE WHEN (CASE WHEN locked_until > 0 AND locked_until <= ? THEN 1 ELSE failed_attempts + 1 END) >= ? THEN ? ELSE 0 END "
                    "WHERE id = ?",
                    (t_now, t_now, _MAX_FAILS, t_now + _LOCKOUT_S, int(acc["id"])),
                )
                conn.commit()

            if hasattr(db, "_run_db"):
                await db._run_db(_bump_cp)
            else:
                _bump_cp()
            return 401, "Unauthorized", {"ok": False, "error": "Password ya sasa si sahihi."}

        new_hash = await asyncio.to_thread(hash_password, new_pw)
        cur_t_hash = _hash_token(cur_tok) if cur_tok else ""

        def _save_pw() -> int:
            conn = getattr(db, "_conn", None)
            if conn is None:
                return 0
            conn.execute(
                "UPDATE web_accounts SET password_hash = ?, failed_attempts = 0, locked_until = 0 WHERE id = ?",
                (new_hash, int(acc["id"])),
            )
            revoked = 0
            if revoke_others and cur_t_hash:
                cur = conn.execute(
                    "DELETE FROM web_sessions WHERE user_id = ? AND token_hash != ?",
                    (int(uid), cur_t_hash),
                )
                revoked = int(cur.rowcount or 0)
            conn.commit()
            return revoked

        revoked_cnt = await (db._run_db(_save_pw) if hasattr(db, "_run_db") else _save_pw())
        return 200, "OK", {"ok": True, "changed": True, "revoked_other_sessions": revoked_cnt}

    if method == "POST" and path == "/api/shop/account/rotate-recovery":
        if uid >= 0 or auth_kind != "web":
            return 400, "Bad Request", {"ok": False, "error": "web_account_only"}
        payload = _parse_json(body_bytes) or {}
        cur_pw = str(payload.get("current_password") or "")
        if not cur_pw:
            return 400, "Bad Request", {"ok": False, "error": "Weka password yako ya sasa kuthibitisha."}

        await _ensure_tables(db)

        def _get_acc_r() -> dict[str, Any] | None:
            conn = getattr(db, "_conn", None)
            if conn is None:
                return None
            r = conn.execute("SELECT id, password_hash, locked_until FROM web_accounts WHERE user_id = ?", (int(uid),)).fetchone()
            return dict(r) if r else None

        acc = await (db._run_db(_get_acc_r) if hasattr(db, "_run_db") else _get_acc_r())
        if not acc:
            return 404, "Not Found", {"ok": False, "error": "account_not_found"}
        now_rr = int(time.time())
        if int(acc.get("locked_until") or 0) > now_rr:
            return 429, "Too Many Requests", {"ok": False, "error": "Akaunti imefungwa kwa muda. Jaribu baadaye."}
        if not await asyncio.to_thread(verify_password, cur_pw, str(acc["password_hash"])):
            def _bump_rr() -> None:
                conn = getattr(db, "_conn", None)
                if conn is None:
                    return
                tn = int(time.time())
                conn.execute(
                    "UPDATE web_accounts SET "
                    "failed_attempts = CASE WHEN locked_until > 0 AND locked_until <= ? THEN 1 ELSE failed_attempts + 1 END, "
                    "locked_until = CASE WHEN (CASE WHEN locked_until > 0 AND locked_until <= ? THEN 1 ELSE failed_attempts + 1 END) >= ? THEN ? ELSE 0 END "
                    "WHERE id = ?",
                    (tn, tn, _MAX_FAILS, tn + _LOCKOUT_S, int(acc["id"])),
                )
                conn.commit()
            if hasattr(db, "_run_db"):
                await db._run_db(_bump_rr)
            else:
                _bump_rr()
            return 401, "Unauthorized", {"ok": False, "error": "Password ya sasa si sahihi."}

        new_rec = generate_recovery_code()
        new_rec_h = await asyncio.to_thread(hash_password, new_rec)

        def _save_rec() -> None:
            conn = getattr(db, "_conn", None)
            if conn is None:
                return
            conn.execute("UPDATE web_accounts SET recovery_hash = ?, failed_attempts = 0, locked_until = 0 WHERE id = ?", (new_rec_h, int(acc["id"])))
            conn.commit()

        if hasattr(db, "_run_db"):
            await db._run_db(_save_rec)
        else:
            _save_rec()
        return 200, "OK", {"ok": True, "recovery_code": new_rec}

    if method == "POST" and path == "/api/shop/account/revoke-sessions":
        if uid >= 0 or auth_kind != "web":
            return 400, "Bad Request", {"ok": False, "error": "web_account_only"}
        await _ensure_tables(db)
        cur_t_hash = _hash_token(cur_tok) if cur_tok else ""

        def _rev() -> int:
            conn = getattr(db, "_conn", None)
            if conn is None:
                return 0
            if cur_t_hash:
                cur = conn.execute("DELETE FROM web_sessions WHERE user_id = ? AND token_hash != ?", (int(uid), cur_t_hash))
            else:
                cur = conn.execute("DELETE FROM web_sessions WHERE user_id = ?", (int(uid),))
            conn.commit()
            return int(cur.rowcount or 0)

        revoked = await (db._run_db(_rev) if hasattr(db, "_run_db") else _rev())
        return 200, "OK", {"ok": True, "revoked": revoked}

    return 404, "Not Found", {"ok": False, "error": "not_found"}

# ---------------- Admin Telegram Alert for Web / Wallet Paid Orders ----------------
_NOTIFIED_WEB_ORDERS: set[tuple[int, int]] = set()


async def resolve_web_uid_by_email(db: Any, raw_email: str) -> int | None:
    em = normalize_email(raw_email)
    if "@" not in em:
        return None
    await _ensure_tables(db)

    def _q() -> int | None:
        conn = getattr(db, "_conn", None)
        if conn is None:
            return None
        row = conn.execute("SELECT user_id FROM web_accounts WHERE email = ?", (em,)).fetchone()
        return int(row["user_id"]) if row else None

    return await db._run_db(_q) if hasattr(db, "_run_db") else _q()


async def notify_admins_web_or_wallet_order(
    bot: Any,
    db: Any,
    settings: Any,
    order: dict[str, Any] | None,
) -> bool:
    """Send a single deduplicated Telegram alert to store owners/admins when a Web or Wallet order is paid."""
    if not order or bot is None or not hasattr(bot, "send_message"):
        return False
    oid = int(order.get("id") or 0)
    dedup_key = (id(db), oid)
    if oid <= 0 or dedup_key in _NOTIFIED_WEB_ORDERS:
        return False
    uid_o = int(order.get("user_id") or 0)
    pm = str(order.get("payment_method") or "").upper()
    st = str(order.get("status") or "").upper()
    if st not in ("PAID", "PAID_NO_STOCK"):
        return False
    if uid_o >= 0 and pm != "WALLET":
        return False

    if len(_NOTIFIED_WEB_ORDERS) > 5000:
        _NOTIFIED_WEB_ORDERS.clear()
    _NOTIFIED_WEB_ORDERS.add(dedup_key)

    admin_ids = tuple(getattr(settings, "admin_ids", ()) or ())
    if not admin_ids:
        return False

    u_rec = (await db.get_user(uid_o)) if hasattr(db, "get_user") else None
    u_name = str((u_rec or {}).get("full_name") or "Customer")
    u_ref = str((u_rec or {}).get("username") or "").strip()
    cust_disp = f"{u_name} ({u_ref})" if u_ref else f"{u_name} [{uid_o}]"
    src_badge = "🌐 WEB BROWSER" if uid_o < 0 else "📲 MINI APP"
    ocode = str(order.get("order_code") or oid)
    pname = str(order.get("product_name_snapshot") or "Product")
    qty = int(order.get("quantity") or 1)
    if pm in ("SELCOM_LIPA", "DALIPAY") and int(order.get("expected_amount_tzs") or 0) > 0:
        amt_disp = f"{int(order.get('expected_amount_tzs') or 0):,} TZS"
    else:
        amt_disp = f"${order.get('expected_amount') or '0.00'} USDT"
    deliv_tag = "✅ Imewasilishwa" if order.get("delivered_at") else ("⚠️ Hakuna Stoo (PAID_NO_STOCK)" if st == "PAID_NO_STOCK" else "⏳ Inasubiri Uwasilishaji (Manual)")

    from html import escape as _hesc
    txt = (
        f"🛒 <b>Oda Mpya Imelipiwa ({src_badge})</b>\n\n"
        f"<blockquote>"
        f"🧾 <b>Oda:</b> <code>#{_hesc(ocode)}</code>\n"
        f"📦 <b>Bidhaa:</b> {_hesc(pname)} (x{qty})\n"
        f"💳 <b>Malipo:</b> {_hesc(amt_disp)} · {_hesc(pm)}\n"
        f"👤 <b>Mteja:</b> {_hesc(cust_disp)} [<code>{uid_o}</code>]\n"
        f"📬 <b>Hali:</b> {deliv_tag}"
        f"</blockquote>"
    )
    sent_any = False
    for aid in admin_ids:
        try:
            aid_i = int(aid)
            if aid_i <= 0:
                continue
            await bot.send_message(chat_id=aid_i, text=txt, parse_mode="HTML")
            sent_any = True
        except Exception as exc:  # noqa: BLE001
            logger.warning("Admin paid-order alert failed for %s: %s", aid, exc)
    return sent_any

# ---------------- Live Support Pro API (Real-Time Alerts + Photos, Videos & Files Bidirectional) ----------------
_MAX_SUPPORT_MEDIA_BYTES = 10 * 1024 * 1024  # 10 MB raw file cap


async def _ensure_support_media_table(db: Any) -> None:
    def _ddl() -> None:
        conn = getattr(db, "_conn", None)
        if conn is None:
            return
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS support_media_blobs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                msg_id INTEGER NOT NULL UNIQUE,
                user_id INTEGER NOT NULL,
                media_kind TEXT NOT NULL DEFAULT 'DOCUMENT',
                file_name TEXT NOT NULL DEFAULT '',
                mime_type TEXT NOT NULL DEFAULT 'application/octet-stream',
                file_bytes BLOB NOT NULL,
                created_at INTEGER NOT NULL
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_sup_media_uid ON support_media_blobs(user_id, msg_id DESC)")
        conn.commit()

    if hasattr(db, "_run_db"):
        await db._run_db(_ddl)
    else:
        _ddl()


async def save_support_media_blob(
    db: Any,
    msg_id: int,
    user_id: int,
    *,
    media_kind: str,
    file_name: str,
    mime_type: str,
    file_bytes: bytes,
) -> None:
    await _ensure_support_media_table(db)
    now = int(time.time())

    def _ins() -> None:
        conn = getattr(db, "_conn", None)
        if conn is None:
            return
        conn.execute(
            """
            INSERT OR REPLACE INTO support_media_blobs (msg_id, user_id, media_kind, file_name, mime_type, file_bytes, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                int(msg_id),
                int(user_id),
                str(media_kind or "DOCUMENT")[:16],
                str(file_name or "")[:120],
                str(mime_type or "application/octet-stream")[:80],
                file_bytes,
                now,
            ),
        )
        conn.commit()

    if hasattr(db, "_run_db"):
        await db._run_db(_ins)
    else:
        _ins()


async def fetch_support_media_for_msg(
    db: Any,
    bot: Any,
    msg_id: int,
    requester_uid: int,
    *,
    is_operator: bool = False,
) -> dict[str, Any] | None:
    """Return media bytes + metadata for a support message (local blob or lazy-fetched from Telegram file_id)."""
    await _ensure_support_media_table(db)

    def _get_msg_and_blob() -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        conn = getattr(db, "_conn", None)
        if conn is None:
            return None, None
        m = conn.execute(
            "SELECT id, user_id, msg_type, file_id FROM support_messages WHERE id = ?",
            (int(msg_id),),
        ).fetchone()
        if not m:
            return None, None
        if not is_operator and int(m["user_id"]) != int(requester_uid):
            return None, None
        b = conn.execute(
            "SELECT media_kind, file_name, mime_type, file_bytes FROM support_media_blobs WHERE msg_id = ?",
            (int(msg_id),),
        ).fetchone()
        return dict(m), (dict(b) if b else None)

    msg_row, blob_row = await (db._run_db(_get_msg_and_blob) if hasattr(db, "_run_db") else _get_msg_and_blob())
    if not msg_row:
        return None
    if blob_row and blob_row.get("file_bytes"):
        return {
            "msg_id": int(msg_id),
            "media_kind": str(blob_row.get("media_kind") or msg_row.get("msg_type") or "DOCUMENT").upper(),
            "file_name": str(blob_row.get("file_name") or f"file_{msg_id}"),
            "mime_type": str(blob_row.get("mime_type") or "application/octet-stream"),
            "file_bytes": bytes(blob_row["file_bytes"]),
        }

    fid = str(msg_row.get("file_id") or "").strip()
    if not fid or bot is None or not hasattr(bot, "get_file"):
        return None
    try:
        tg_file = await bot.get_file(fid)
        raw_bytes = bytes(await tg_file.download_as_bytearray())
        if not raw_bytes or len(raw_bytes) > _MAX_SUPPORT_MEDIA_BYTES:
            return None
        mt = str(msg_row.get("msg_type") or "DOCUMENT").upper()
        fpath = str(getattr(tg_file, "file_path", "") or "")
        ext = ("." + fpath.rsplit(".", 1)[-1].lower()) if "." in fpath else ""
        if mt == "PHOTO":
            mime, fname = ("image/png" if ext == ".png" else "image/jpeg"), f"support_{msg_id}{ext or '.jpg'}"
        elif mt == "VIDEO":
            mime, fname = "video/mp4", f"support_{msg_id}{ext or '.mp4'}"
        elif mt in ("VOICE", "AUDIO"):
            mime, fname = ("audio/ogg" if mt == "VOICE" else "audio/mpeg"), f"support_{msg_id}{ext or '.ogg'}"
        else:
            import mimetypes as _mt
            mime = _mt.guess_type(fpath)[0] or "application/octet-stream"
            fname = (fpath.rsplit("/", 1)[-1] if "/" in fpath else "") or f"support_{msg_id}{ext or '.bin'}"
        await save_support_media_blob(
            db, int(msg_id), int(msg_row["user_id"]),
            media_kind=mt, file_name=fname, mime_type=mime, file_bytes=raw_bytes,
        )
        return {
            "msg_id": int(msg_id),
            "media_kind": mt,
            "file_name": fname,
            "mime_type": mime,
            "file_bytes": raw_bytes,
        }
    except Exception as exc:  # noqa: BLE001
        logger.warning("Failed to fetch Telegram support media msg_id=%s: %s", msg_id, exc)
        return None


async def handle_live_support_api(
    *,
    method: str,
    path: str,
    qparams: dict[str, list[str]],
    body_bytes: bytes | None,
    uid: int,
    auth_user: dict[str, Any],
    bot: Any,
    db: Any,
    settings: Any,
) -> tuple[int, str, dict[str, Any]] | None:
    """Handle `/api/shop/support`, `/api/shop/support-media`, and `/api/shop/support-file`."""
    if path not in ("/api/shop/support", "/api/shop/support-media", "/api/shop/support-file"):
        return None

    import base64 as _b64
    import io as _io
    from html import escape as _hesc

    is_op = bool(uid > 0 and settings.is_operator(uid))

    if method == "GET" and path == "/api/shop/support":
        await _ensure_support_media_table(db)
        since_raw = str((qparams.get("since_id") or ["0"])[0] or "0").strip()
        since_id = int(since_raw) if since_raw.isdigit() else 0
        th = await db.get_support_thread(uid) if hasattr(db, "get_support_thread") else None

        def _fetch_chat() -> tuple[list[dict[str, Any]], dict[int, dict[str, str]]]:
            conn = getattr(db, "_conn", None)
            if conn is None:
                return [], {}
            rows = conn.execute(
                "SELECT id, sender, msg_type, text, file_id, created_at FROM support_messages WHERE user_id = ? ORDER BY id DESC LIMIT 40",
                (int(uid),),
            ).fetchall()
            rows_list = [dict(r) for r in reversed(rows)]
            mids = [int(r["id"]) for r in rows_list]
            meta: dict[int, dict[str, str]] = {}
            if mids:
                ph = ",".join("?" for _ in mids)
                brows = conn.execute(
                    f"SELECT msg_id, media_kind, file_name, mime_type FROM support_media_blobs WHERE msg_id IN ({ph})",
                    mids,
                ).fetchall()
                meta = {
                    int(b["msg_id"]): {
                        "media_kind": str(b["media_kind"] or "DOCUMENT"),
                        "file_name": str(b["file_name"] or ""),
                        "mime_type": str(b["mime_type"] or "application/octet-stream"),
                    }
                    for b in brows
                }
            return rows_list, meta

        msgs_raw, media_meta = await (db._run_db(_fetch_chat) if hasattr(db, "_run_db") else _fetch_chat())
        admin_msgs = [m for m in msgs_raw if str(m.get("sender") or "").upper() == "ADMIN"]
        latest_admin_id = int(admin_msgs[-1]["id"]) if admin_msgs else 0
        latest_admin_preview = ""
        if admin_msgs:
            lm = admin_msgs[-1]
            latest_admin_preview = str(lm.get("text") or f"[{lm.get('msg_type') or 'MEDIA'}]")[:110]
        unread_admin_count = sum(1 for m in admin_msgs if int(m["id"]) > since_id)

        out_msgs = []
        for m in msgs_raw:
            mid = int(m["id"])
            raw_s = str(m.get("sender") or "CUSTOMER").upper()
            norm_s = "ADMIN" if raw_s == "ADMIN" else "USER"
            mm = media_meta.get(mid)
            has_med = bool(mm or str(m.get("file_id") or "").strip())
            mt = str((mm or {}).get("media_kind") or m.get("msg_type") or "TEXT").upper()
            out_msgs.append(
                {
                    "id": mid,
                    "sender": norm_s,
                    "msg_type": mt,
                    "text": str(m.get("text") or (f"[{mt}]" if has_med else "")),
                    "has_media": has_med,
                    "file_name": str((mm or {}).get("file_name") or ""),
                    "mime_type": str((mm or {}).get("mime_type") or ""),
                    "created_at": int(m.get("created_at") or 0),
                }
            )

        return 200, "OK", {
            "ok": True,
            "status": str((th or {}).get("status") or "OPEN"),
            "latest_admin_id": latest_admin_id,
            "latest_admin_preview": latest_admin_preview,
            "unread_admin_count": unread_admin_count,
            "messages": out_msgs,
        }

    if method == "GET" and path == "/api/shop/support-file":
        mid_raw = str((qparams.get("id") or ["0"])[0] or "0").strip()
        if not mid_raw.isdigit() or int(mid_raw) <= 0:
            return 400, "Bad Request", {"ok": False, "error": "invalid_msg_id"}
        med = await fetch_support_media_for_msg(db, bot, int(mid_raw), uid, is_operator=is_op)
        if not med:
            return 404, "Not Found", {"ok": False, "error": "media_not_found"}
        return 200, "OK", {
            "ok": True,
            "msg_id": med["msg_id"],
            "media_kind": med["media_kind"],
            "file_name": med["file_name"],
            "mime_type": med["mime_type"],
            "file_b64": _b64.b64encode(med["file_bytes"]).decode("ascii"),
        }

    def _admin_chat_kb(target_uid: int) -> Any:
        try:
            from telegram import InlineKeyboardButton, InlineKeyboardMarkup
            return InlineKeyboardMarkup(
                [[InlineKeyboardButton(text="💬 Fungua Chat & Jibu", callback_data=f"s:chat:{target_uid}")]]
            )
        except Exception:
            return None

    if method == "POST" and path == "/api/shop/support":
        payload = _parse_json(body_bytes) or {}
        txt = str(payload.get("text") or "").strip()[:1500]
        if len(txt) < 2:
            return 400, "Bad Request", {"ok": False, "error": "message_too_short"}
        await db.add_support_message(uid, "USER", text=txt, msg_type="TEXT")
        if hasattr(db, "set_support_thread_status"):
            try:
                await db.set_support_thread_status(uid, "OPEN")
            except Exception:
                pass
        if bot is not None and hasattr(bot, "send_message"):
            fname = str(auth_user.get("full_name") or uid)
            uname = f" ({auth_user['email']})" if auth_user.get("email") else (f" (@{auth_user['username']})" if auth_user.get("username") else "")
            src_tag = "Web Browser" if uid < 0 else "Mini App"
            ops = set(getattr(settings, "admin_ids", ()) or ()) | set(getattr(settings, "staff_ids", ()) or ())
            kb = _admin_chat_kb(uid)
            for aid in ops:
                try:
                    kwargs: dict[str, Any] = {
                        "chat_id": int(aid),
                        "text": (
                            f"💬 <b>Ujumbe Mpya wa Support ({src_tag})</b>\n\n"
                            f"👤 {_hesc(fname)}{_hesc(uname)} [<code>{uid}</code>]\n"
                            f"<blockquote>{_hesc(txt[:500])}</blockquote>\n"
                            "<i>Bonyeza kitufe hapo chini kumjibu moja kwa moja.</i>"
                        ),
                        "parse_mode": "HTML",
                    }
                    if kb is not None:
                        kwargs["reply_markup"] = kb
                    await bot.send_message(**kwargs)
                except Exception:
                    pass
        return 200, "OK", {"ok": True}

    if method == "POST" and path == "/api/shop/support-media":
        payload = await asyncio.to_thread(_parse_json, body_bytes) or {}
        txt = str(payload.get("text") or "").strip()[:1000]
        b64_raw = str(payload.get("file_b64") or "").strip()
        fname_raw = str(payload.get("file_name") or "attachment").strip()
        fname = re.sub(r"[^A-Za-z0-9._ -]+", "_", fname_raw)[:100] or "attachment"
        mime = str(payload.get("mime_type") or "application/octet-stream").strip().lower()[:80]
        if not b64_raw:
            return 400, "Bad Request", {"ok": False, "error": "missing_file"}
        try:
            raw_bytes = await asyncio.to_thread(_b64.b64decode, b64_raw, None, True)
        except Exception:
            return 400, "Bad Request", {"ok": False, "error": "invalid_file_encoding"}
        if not raw_bytes or len(raw_bytes) > _MAX_SUPPORT_MEDIA_BYTES:
            return 413, "Payload Too Large", {"ok": False, "error": "file_too_large_max_10mb"}

        ext = ("." + fname.rsplit(".", 1)[-1].lower()) if "." in fname else ""
        # Block dangerous active/executable extensions & MIME types (SVG/HTML/JS/APK/SH)
        _bad_exts = (".svg", ".svgz", ".html", ".htm", ".xhtml", ".js", ".mjs", ".php", ".sh", ".bat", ".exe", ".apk", ".jar")
        _bad_mimes = ("image/svg+xml", "text/html", "application/xhtml+xml", "application/javascript", "text/javascript")
        if ext in _bad_exts or mime in _bad_mimes:
            return 400, "Bad Request", {"ok": False, "error": "unsupported_file_type"}
        if (mime in ("image/jpeg", "image/png", "image/webp", "image/gif")) or ext in (".jpg", ".jpeg", ".png", ".webp", ".gif"):
            media_kind = "PHOTO"
            if mime not in ("image/jpeg", "image/png", "image/webp", "image/gif"):
                mime = {".png": "image/png", ".webp": "image/webp", ".gif": "image/gif"}.get(ext, "image/jpeg")
        elif (mime in ("video/mp4", "video/webm", "video/quicktime")) or ext in (".mp4", ".mov", ".webm"):
            media_kind = "VIDEO"
            if mime not in ("video/mp4", "video/webm", "video/quicktime"):
                mime = {".webm": "video/webm", ".mov": "video/quicktime"}.get(ext, "video/mp4")
        elif (mime in ("audio/mpeg", "audio/ogg", "audio/wav", "audio/mp4")) or ext in (".mp3", ".ogg", ".wav", ".m4a"):
            media_kind = "AUDIO"
            if mime not in ("audio/mpeg", "audio/ogg", "audio/wav", "audio/mp4"):
                mime = "audio/mpeg"
        else:
            media_kind = "DOCUMENT"
            mime = "application/pdf" if ext == ".pdf" else "application/octet-stream"

        msg_row = await db.add_support_message(uid, "USER", text=txt, msg_type=media_kind)
        msg_id = int((msg_row or {}).get("msg_id") or (msg_row or {}).get("id") or 0)
        if msg_id <= 0:
            def _last_id() -> int:
                conn = getattr(db, "_conn", None)
                if conn is None:
                    return 0
                r = conn.execute("SELECT MAX(id) FROM support_messages WHERE user_id = ?", (int(uid),)).fetchone()
                return int(r[0] or 0) if r else 0
            msg_id = await (db._run_db(_last_id) if hasattr(db, "_run_db") else _last_id())

        if msg_id > 0:
            await save_support_media_blob(
                db, msg_id, uid,
                media_kind=media_kind, file_name=fname, mime_type=mime, file_bytes=raw_bytes,
            )
        if hasattr(db, "set_support_thread_status"):
            try:
                await db.set_support_thread_status(uid, "OPEN")
            except Exception:
                pass

        if bot is not None:
            fname_u = str(auth_user.get("full_name") or uid)
            uname_u = f" ({auth_user['email']})" if auth_user.get("email") else (f" (@{auth_user['username']})" if auth_user.get("username") else "")
            src_tag = "Web Browser" if uid < 0 else "Mini App"
            cap = (
                f"📎 <b>Faili Jipya la Support ({src_tag})</b>\n"
                f"👤 {_hesc(fname_u)}{_hesc(uname_u)} [<code>{uid}</code>]\n"
                + (f"<blockquote>{_hesc(txt[:400])}</blockquote>" if txt else f"<i>{_hesc(fname)}</i>")
            )
            ops = set(getattr(settings, "admin_ids", ()) or ()) | set(getattr(settings, "staff_ids", ()) or ())
            kb = _admin_chat_kb(uid)
            for aid in ops:
                try:
                    bio = _io.BytesIO(raw_bytes)
                    bio.name = fname
                    kw: dict[str, Any] = {"chat_id": int(aid), "caption": cap, "parse_mode": "HTML"}
                    if kb is not None:
                        kw["reply_markup"] = kb
                    if media_kind == "PHOTO" and hasattr(bot, "send_photo"):
                        await bot.send_photo(photo=bio, **kw)
                    elif media_kind == "VIDEO" and hasattr(bot, "send_video"):
                        await bot.send_video(video=bio, **kw)
                    elif hasattr(bot, "send_document"):
                        await bot.send_document(document=bio, **kw)
                    elif hasattr(bot, "send_message"):
                        await bot.send_message(chat_id=int(aid), text=cap, parse_mode="HTML", **({"reply_markup": kb} if kb else {}))
                except Exception:
                    try:
                        if hasattr(bot, "send_message"):
                            await bot.send_message(chat_id=int(aid), text=cap, parse_mode="HTML", **({"reply_markup": kb} if kb else {}))
                    except Exception:
                        pass

        return 200, "OK", {"ok": True, "msg_id": msg_id, "media_kind": media_kind, "file_name": fname}

    return 404, "Not Found", {"ok": False, "error": "not_found"}
