import math

from app.redeem import ALPHABET, CODE_LEN, RedeemCrypto, generate_code, normalize_code
from app.txid import extract_pay_order_id, extract_txid


def test_code_format_and_entropy():
    code = generate_code()
    assert code.startswith("ESIM-") and len(code.replace("-", "")) == 4 + CODE_LEN
    assert not set("0O1IL") & set(code.replace("ESIM", ""))
    assert CODE_LEN * math.log2(len(ALPHABET)) > 80
    assert len({generate_code() for _ in range(500)}) == 500


def test_normalize_accepts_sloppy_input_and_rejects_garbage():
    code = generate_code()
    assert normalize_code(code.lower().replace("-", " ")) == normalize_code(code)
    assert normalize_code("ESIM-0000-1111-OOOO-IIII-LLLL") is None
    assert normalize_code("") is None and normalize_code("x" * 200) is None


def test_hash_and_encryption_roundtrip():
    rc = RedeemCrypto("s" * 40)
    code = generate_code()
    canon = normalize_code(code)
    assert rc.hash_code(canon) == rc.hash_code(canon)
    assert rc.hash_code(canon) != RedeemCrypto("z" * 40).hash_code(canon)
    assert rc.decrypt(rc.encrypt(canon)) == code
    assert RedeemCrypto("z" * 40).decrypt(rc.encrypt(canon)) is None


def test_txid_extraction():
    h = "0x" + "AB" * 32
    assert extract_txid(h) == h.lower()
    assert extract_txid(f"https://bscscan.com/tx/{h}") == h.lower()
    assert extract_txid("Internal transfer 1234567890") == "offchain:1234567890"
    assert extract_txid("1234567890") == "offchain:1234567890"
    assert extract_txid("0x" + "a" * 70) is None
    assert extract_txid("hello") is None
    assert extract_pay_order_id("ab-12_34XY") and not extract_pay_order_id("a b")
