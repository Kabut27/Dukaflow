import asyncio
import os
import tempfile
import time
from decimal import Decimal

from app.binance_api import IncomingTx
from app.config import Settings
from app.database import Database
from app.redeem import RedeemCrypto

SECRET = "t" * 48


def make_db() -> Database:
    d = tempfile.mkdtemp()
    return Database(os.path.join(d, "t.db"), RedeemCrypto(SECRET))


def make_settings(**over) -> Settings:
    base = dict(
        bot_token="1:x", admin_ids=(1,), binance_api_key="k", binance_api_secret="s", binance_pay_id="111",
        binance_pay_nickname="Shop", usdt_bep20_address="0x" + "a" * 40, support_contact="@sup",
        store_name="Shop", order_expire_minutes=15, late_payment_grace_minutes=120, check_interval_seconds=15,
        low_stock_threshold=5, db_path=":memory:", log_level="INFO", redeem_secret=SECRET,
    )
    base.update(over)
    return Settings(**base)


async def seed(db: Database, n: int = 3, price="4.00"):
    await db.upsert_user(10, "u10", "User Ten")
    pid = await db.add_product("P", "P", "d", "d", price)
    await db.add_qr_photo(pid, "f0", "", 1, unique_id="u0")  # photo item -> no qrcode needed
    for i in range(1, n):
        await db.add_qr_photo(pid, f"f{i}", "", 1, unique_id=f"u{i}")
    return pid


class FakeBot:
    def __init__(self):
        self.sent = []
        self.edited = []
        self.photos = []

    async def send_message(self, **kw):
        self.sent.append(kw)
        return type("M", (), {"message_id": len(self.sent)})()

    async def edit_message_text(self, **kw):
        self.edited.append(kw)

    async def send_photo(self, **kw):
        self.photos.append(kw)
        return type("M", (), {"photo": []})()


class FakeBinance:
    def __init__(self, pay=(), chain=()):
        self.pay, self.chain = list(pay), list(chain)

    def fetch_binance_pay_incoming_usdt(self, start, end=None, **kw):
        return list(self.pay)

    def fetch_onchain_usdt_deposits(self, start, end=None, status=None, **kw):
        return list(self.chain)


def pay_tx(tid="T1", amount="4.00", payer=("999",), alt=(), ts=None):
    return IncomingTx(
        tx_uid=f"PAY:{tid}", raw_tx_id=tid, source="BINANCE_PAY", amount=Decimal(amount),
        timestamp_ms=ts or int(time.time() * 1000) + 1000, payer_ids=tuple(payer), alt_ids=tuple(alt),
    )


def chain_tx(txid, amount="4.00", status=1, ts=None, address="0x" + "a" * 40):
    return IncomingTx(
        tx_uid=f"CHAIN:{txid}", raw_tx_id=txid, source="BEP20", amount=Decimal(amount),
        timestamp_ms=ts or int(time.time() * 1000) + 1000, address=address, status=status, canonical_id=txid,
    )


def run(coro):
    return asyncio.run(coro)
