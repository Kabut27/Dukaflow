"""Regression tests for Audit Wave 4 (End-to-End TCP Webhook Server, Cooldown Edge Case & Cleanup)."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import patch

from app.database import Database
from app.guards import on_cooldown
from app.redeem import RedeemCrypto
from app.sms_webhook import SmsWebhookServer
from app.verifier import PaymentVerifier
from tests.helpers import FakeBinance, FakeBot, make_settings, seed


async def _raw_http(port: int, payload: bytes) -> tuple[int, dict]:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        writer.write(payload)
        await writer.drain()
        raw = await asyncio.wait_for(reader.read(65536), timeout=5.0)
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:
            pass
    head, _, body = raw.partition(b"\r\n\r\n")
    status = int(head.split(b" ", 2)[1])
    return status, json.loads(body.decode("utf-8"))


def test_sms_webhook_tcp_health_anti_spoof_lockout_and_chunked_match(tmp_path):
    async def go():
        db = Database(str(tmp_path / "w4_tcp.db"), RedeemCrypto("t" * 48))
        pid = await seed(db, 3, price="4.00")
        settings = make_settings(
            admin_ids=(1,),
            selcom_lipa_number="70001264",
            selcom_sms_webhook_secret="top_secret_webhook_token_2026",
            selcom_sms_webhook_host="127.0.0.1",
            selcom_sms_webhook_port=0,
        )
        bot = FakeBot()
        ver = PaymentVerifier(db, FakeBinance(), settings)
        srv = SmsWebhookServer(bot, db, settings, ver)
        await srv.start()
        try:
            port = srv._server.sockets[0].getsockname()[1]

            # 1) GET /health -> 200 OK
            st_h, js_h = await _raw_http(port, b"GET /health HTTP/1.1\r\nHost: localhost\r\n\r\n")
            assert st_h == 200 and js_h["ok"] is True

            # 2) 10 bad auth attempts rotating X-Real-IP while X-Forwarded-For stays same -> 11th locked (429)!
            for i in range(10):
                req = (
                    f"POST /webhook/selcom-sms HTTP/1.1\r\n"
                    f"Host: localhost\r\n"
                    f"X-Forwarded-For: 203.0.113.50\r\n"
                    f"X-Real-IP: 198.51.100.{i + 1}\r\n"
                    f"X-Webhook-Secret: wrong_{i}\r\n"
                    f"Content-Length: 2\r\n\r\n{{}}"
                ).encode("utf-8")
                st_b, _ = await _raw_http(port, req)
                assert st_b == 403
            req_11 = (
                b"POST /webhook/selcom-sms HTTP/1.1\r\n"
                b"Host: localhost\r\n"
                b"X-Forwarded-For: 203.0.113.50\r\n"
                b"X-Real-IP: 198.51.100.99\r\n"
                b"X-Webhook-Secret: top_secret_webhook_token_2026\r\n"
                b"Content-Length: 2\r\n\r\n{}"
            )
            st_lk, js_lk = await _raw_http(port, req_11)
            assert st_lk == 429 and js_lk["error"] == "rate_limited"

            await db.set_setting("selcom_require_customer_sms", "0")
            # 3) Valid chunked POST from clean IP auto-matches PENDING Selcom order
            o = await db.create_order(10, 10, pid, "SELCOM_LIPA", 60, default_tzs_rate=2700)
            sms_json = json.dumps({
                "text": (
                    "Selcom Pay\nTEST\nMerchant# 70001264\n"
                    f"TZS {o['expected_amount_tzs']:,}.00\n"
                    "TransID 503-TCPCHUNK99\nRef 778899\n"
                    "Channel TanQR (M-Pesa)\nPayer BUYER (0754***2222)\n26/11/2026 11:30:00 PM"
                )
            }).encode("utf-8")
            mid_idx = len(sms_json) // 2
            c1, c2 = sms_json[:mid_idx], sms_json[mid_idx:]
            chunked_body = (
                f"{len(c1):x}\r\n".encode() + c1 + b"\r\n"
                + f"{len(c2):x}\r\n".encode() + c2 + b"\r\n0\r\n\r\n"
            )
            req_ok = (
                b"POST /webhook/selcom-sms HTTP/1.1\r\n"
                b"Host: localhost\r\n"
                b"X-Forwarded-For: 203.0.113.77\r\n"
                b"X-Webhook-Secret: top_secret_webhook_token_2026\r\n"
                b"Content-Type: application/json\r\n"
                b"Transfer-Encoding: chunked\r\n\r\n"
                + chunked_body
            )
            st_ok, js_ok = await _raw_http(port, req_ok)
            assert st_ok == 200 and js_ok["status"] == "matched_order"
            assert (await db.get_order(o["id"]))["status"] == "PAID"
        finally:
            await srv.stop()
            db.close()

    asyncio.run(go())


def test_on_cooldown_early_uptime_and_order_tiebreaker(tmp_path):
    ctx = SimpleNamespace(user_data={})
    with patch("app.guards.time.monotonic", return_value=2.0):
        assert on_cooldown(ctx, "start", 8.0) is False  # First tap at uptime 2s must NOT be blocked
        assert on_cooldown(ctx, "start", 8.0) is True   # Second tap immediately IS blocked

    async def go():
        db = Database(str(tmp_path / "w4_ord.db"), RedeemCrypto("o" * 48))
        pid = await seed(db, 3, price="4.00")
        o1 = await db.create_order(10, 10, pid, "BINANCE_PAY", 15)
        o2 = await db.create_order(10, 10, pid, "BINANCE_PAY", 15)
        db._conn.execute("UPDATE orders SET created_at = 1700000000")
        db._conn.commit()
        ords = await db.get_user_orders(10, limit=5)
        assert [o["id"] for o in ords[:2]] == [o2["id"], o1["id"]]
        db.close()

    asyncio.run(go())


def test_referral_idempotency_and_trusted_proxy_ip_strictness(tmp_path):
    assert SmsWebhookServer._is_trusted_proxy_ip("127.0.0.1") is True
    assert SmsWebhookServer._is_trusted_proxy_ip("172.18.0.2") is True
    assert SmsWebhookServer._is_trusted_proxy_ip("172.32.0.1") is False  # public IP, NOT RFC1918
    assert SmsWebhookServer._is_trusted_proxy_ip("203.0.113.5") is False

    async def go():
        db = Database(str(tmp_path / "w4_ref_idem.db"), RedeemCrypto("r" * 48))
        await db.upsert_user(1, "ref", "Referrer")
        pid = await seed(db, 2, price="10.00")
        assert await db.set_referrer_if_new(10, 1) is True
        await db.set_setting("referral_pct", "10")
        o = await db.create_order(10, 10, pid, "BINANCE_PAY", 15)
        await db.fulfill_order_atomic(o["id"], "PAY:REF1", "REF1", "BINANCE_PAY", "10.00")
        c1 = await db.credit_referral_commission(o["id"])
        assert c1 is not None and c1["commission_usdt"] == 1
        assert await db.credit_referral_commission(o["id"]) is None  # Strictly idempotent
        assert await db.get_wallet_balance_usdt(1) == 1
        db.close()

    asyncio.run(go())
