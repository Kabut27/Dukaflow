import time
from types import SimpleNamespace

import app.handlers.customer as cust_mod
from app.handlers.inputs import input_router
from app.handlers.states import get_await, set_await
from app.sms_webhook import (
    extract_sms_amounts_tzs,
    get_macro_online_status,
    is_heartbeat_payload,
    is_selcom_customer_sms,
    match_customer_sms_to_receipt,
    parse_selcom_sms,
    record_macro_heartbeat,
    validate_customer_selcom_sms,
)
from app.verifier import PaymentVerifier
from tests.helpers import FakeBinance, make_db, make_settings, run, seed
from tests.test_selcom import SBot

SELCOM_SMS_SAMPLE = """Selcom Pay
EMMANUEL FAUSTIN KIHWELE
Merchant# 70001264
TZS 100.00
TransID 503-DKPIC3MGSB
Ref 1991548570
Channel TanQR (M-Pesa)
Payer ZAINAB JUMA (0754***7463)
25/11/2026 11:45:19 PM"""

MPESA_NETWORK_SMS = (
    "DKPIC3MGSB Imethibitishwa. Umelipa Tsh100.00 kwa EMMANUEL FAUSTIN KIHWELE "
    "tarehe 25/11/26 saa 11:45 PM. Salio lako jipya la M-Pesa ni Tsh50,000.00."
)

NMB_MERCHANT_SMS = """Selcom Pay
EMMANUEL FAUSTIN KIHWELE
Merchant# 70001264
TZS 2,000.00
TransID 016-605NTQR2632900M6
Ref 1991514256
Channel TanQR (NMB Bank)
Payer ZAINAB MIKIDADI JUMA (605***3237)
25/11/2026 11:11:28 PM"""

NMB_CUSTOMER_SMS = (
    "Kumb: GWX103704828513. Umelipa TZS 2000 kutoka akaunti inayoishia 3237 "
    "kwa EMMANUEL FAUSTIN KIHWELE 70001264  Tar 2026-11-25 23:10:42"
)


def test_strict_7_field_selcom_validation():
    parsed, err, _ = validate_customer_selcom_sms(SELCOM_SMS_SAMPLE, "70001264", 100)
    assert err is None and parsed is not None
    assert parsed["trans_id"] == "503-DKPIC3MGSB"
    assert parsed["ref_id"] == "1991548570"
    assert is_selcom_customer_sms(SELCOM_SMS_SAMPLE)

    # M-Pesa network SMS -> not_selcom
    assert validate_customer_selcom_sms(MPESA_NETWORK_SMS, "70001264", 100)[1] == "not_selcom"

    # Missing timestamp or Payer -> incomplete_format
    no_ts = "\n".join(SELCOM_SMS_SAMPLE.splitlines()[:-1])
    _, err_ts, info_ts = validate_customer_selcom_sms(no_ts, "70001264", 100)
    assert err_ts == "incomplete_format" and "Tarehe/Muda" in info_ts["missing"]

    no_ref = "\n".join(ln for ln in SELCOM_SMS_SAMPLE.splitlines() if not ln.startswith("Ref "))
    _, err_ref, info_ref = validate_customer_selcom_sms(no_ref, "70001264", 100)
    assert err_ref == "incomplete_format" and "Ref" in info_ref["missing"]

    # Wrong merchant -> wrong_merchant
    wrong_m = SELCOM_SMS_SAMPLE.replace("70001264", "99999999")
    assert validate_customer_selcom_sms(wrong_m, "70001264", 100)[1] == "wrong_merchant"

    # Wrong amount -> wrong_amount
    assert validate_customer_selcom_sms(SELCOM_SMS_SAMPLE, "70001264", 5000)[1] == "wrong_amount"

    # Bank channel -> bank_not_allowed
    assert validate_customer_selcom_sms(NMB_MERCHANT_SMS, "70001264", 2000)[1] == "bank_not_allowed"


def test_mobile_money_selcom_sms_match():
    rcpt = parse_selcom_sms(SELCOM_SMS_SAMPLE)
    assert rcpt is not None
    assert match_customer_sms_to_receipt(SELCOM_SMS_SAMPLE, rcpt, 100) == "trans_id"
    assert match_customer_sms_to_receipt(SELCOM_SMS_SAMPLE, rcpt, 500) is None
    other = SELCOM_SMS_SAMPLE.replace("503-DKPIC3MGSB", "503-XXXXXXXXXX").replace("1991548570", "9999999999")
    assert match_customer_sms_to_receipt(other, rcpt, 100) is None


def test_bank_channel_is_never_auto_matched():
    rcpt = parse_selcom_sms(NMB_MERCHANT_SMS)
    assert rcpt is not None
    assert extract_sms_amounts_tzs(NMB_CUSTOMER_SMS) == [2000]
    assert match_customer_sms_to_receipt(NMB_CUSTOMER_SMS, rcpt, 2000) is None
    assert match_customer_sms_to_receipt(NMB_MERCHANT_SMS, rcpt, 2000) is None


def test_heartbeat_parsing_and_online_offline_status():
    ok, batt = is_heartbeat_payload("DUKABOT_HEARTBEAT_PING status=online battery=87")
    assert ok and batt == "87"
    assert not is_heartbeat_payload(SELCOM_SMS_SAMPLE)[0]

    async def go():
        db = make_db()
        st0 = await get_macro_online_status(db)
        assert not st0["configured"] and not st0["is_online"]

        await record_macro_heartbeat(db, battery="92")
        st1 = await get_macro_online_status(db)
        assert st1["configured"] and st1["is_online"] and st1["battery"] == "92"

        # Simulate phone offline for 30 minutes
        await db.set_setting("selcom_macro_last_seen_ts", str(int(time.time()) - 1800))
        st2 = await get_macro_online_status(db)
        assert st2["configured"] and not st2["is_online"]

    run(go())


def test_macro_online_blocks_fake_sms_and_alerts_on_3rd_attempt():
    async def go():
        db = make_db()
        pid = await seed(db, 3)
        settings = make_settings(admin_ids=(1,), selcom_lipa_number="70001264")
        o = await db.create_order(10, 10, pid, "SELCOM_LIPA", 60)
        await record_macro_heartbeat(db, battery="85")

        bot = SBot()
        v = PaymentVerifier(db=db, binance=FakeBinance(), settings=settings)
        ctx = SimpleNamespace(
            user_data={},
            bot=bot,
            application=SimpleNamespace(bot_data={"db": db, "settings": settings, "verifier": v}),
        )

        fake_sms = (
            "Selcom Pay\nEMMANUEL FAUSTIN KIHWELE\nMerchant# 70001264\n"
            f"TZS {o['expected_amount_tzs']:,}.00\n"
            "TransID 503-FAKE999999\nRef 1991999999\n"
            "Channel TanQR (M-Pesa)\nPayer SCAMMER (0754***0000)\n25/11/2026 11:45:19 PM"
        )

        orig_polls, orig_int = cust_mod._ONLINE_WAIT_POLLS, cust_mod._ONLINE_WAIT_INTERVAL
        cust_mod._ONLINE_WAIT_POLLS, cust_mod._ONLINE_WAIT_INTERVAL = 1, 0.0
        try:
            for attempt in range(1, 4):
                set_await(ctx, "payment_proof", order_id=o["id"])
                msg = SimpleNamespace(photo=[], text=fake_sms, caption=None, document=None)
                upd = SimpleNamespace(
                    effective_user=SimpleNamespace(id=10, username="scam", full_name="Scam"),
                    effective_message=msg,
                    effective_chat=SimpleNamespace(id=10, type="private"),
                )
                await input_router(upd, ctx)
                row = await db.get_order(o["id"])
                assert row["status"] == "PENDING"  # NEVER moves to AWAITING_APPROVAL
                assert get_await(ctx) is None

            admin_msgs = [m for m in bot.sent if m["chat_id"] == 1]
            assert len(admin_msgs) == 1  # Admin NOT spammed on attempts 1 & 2, alerted on attempt 3
            assert "Suspected Fake Selcom SMS" in admin_msgs[0]["text"]
        finally:
            cust_mod._ONLINE_WAIT_POLLS, cust_mod._ONLINE_WAIT_INTERVAL = orig_polls, orig_int

    run(go())
