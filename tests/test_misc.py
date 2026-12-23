import os
import tempfile

from dotenv import dotenv_values

from app.binance_api import BinanceClient
from app.handlers.admin import _dotenv_quote, _env_text_from_environ


def test_dotenv_roundtrip_dollar_hash_quotes_newline():
    values = {"A": "pa$ss${HOME}word#x", "B": "has space", "C": "multi\nline", "D": "it's \"q\" $x", "E": "plain-1.2"}
    text = "\n".join(f"{k}={_dotenv_quote(v)}" for k, v in values.items()) + "\n"
    p = os.path.join(tempfile.mkdtemp(), ".env")
    open(p, "w").write(text)
    got = dotenv_values(p, interpolate=False)
    assert dict(got) == values


def test_binance_pay_pagination_collects_more_than_100():
    calls = []

    class C(BinanceClient):
        def _signed_get(self, path, params=None, retry_time=True):
            calls.append(dict(params))
            end = params.get("endTime", 10_000)
            # newest-first pages of 100 over 250 records (ids 250..1)
            ids = [i for i in range(250, 0, -1) if i * 10 <= end][:100]
            return {"data": [{"currency": "USDT", "amount": "1", "transactionId": f"t{i}",
                              "transactionTime": i * 10, "payerInfo": {"binanceId": "5"}} for i in ids]}

    txs = C("k", "s").fetch_binance_pay_incoming_usdt(1)
    assert len({t.raw_tx_id for t in txs}) == 250 and len(calls) >= 3


def test_deposit_parsing_internal_and_bsc_only():
    p = BinanceClient._parse_deposit_item
    h = "0x" + "ab" * 32
    assert p({"coin": "USDT", "network": "BSC", "amount": "4", "status": 1, "txId": h.upper().replace("0X", "0x")}).canonical_id == h
    assert p({"coin": "USDT", "network": "TRX", "amount": "4", "status": 1, "txId": "x"}) is None
    internal = p({"coin": "USDT", "network": "", "transferType": 1, "amount": "4", "status": 1, "txId": "Off-chain transfer 123456789"})
    assert internal and internal.canonical_id == "offchain:123456789"
