import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import tax_stats as app

TOKEN = app.address(app.DEFAULT_CA)
COLLECTOR = app.address(app.DEFAULT_COLLECTOR)
QUOTE = "0x" + "2" * 40
POOL = "0x" + "3" * 40
TRADER = "0x" + "4" * 40
FEE = "0x" + "5" * 40
OTHER = "0x" + "6" * 40


def log(token, sender, recipient, amount, index=0, tx="0xabc", block=10):
    return {"address": token, "topics": [app.TRANSFER, app.topic_address(sender), app.topic_address(recipient)],
            "data": hex(amount), "logIndex": hex(index), "transactionHash": tx, "blockNumber": hex(block)}


def receipt(*logs, sender=TRADER, tx="0xabc", block=10):
    return {"logs": list(logs), "from": sender, "transactionHash": tx,
            "blockNumber": hex(block), "transactionIndex": "0x0", "status": "0x1"}


class ReceiptTests(unittest.TestCase):
    def test_tax_excludes_ordinary_fee(self):
        r = receipt(log(TOKEN, POOL, TRADER, 100), log(QUOTE, TRADER, FEE, 1, 1),
                    log(QUOTE, TRADER, COLLECTOR, 99, 2))
        accepted, unclear = app.receipt_collections(r, TOKEN, QUOTE, COLLECTOR)
        self.assertEqual([x["raw"] for x in accepted], [99])
        self.assertEqual(unclear, [])

    def test_unrelated_wallet_inflow_not_assigned(self):
        r = receipt(log(TOKEN, POOL, TRADER, 100), log(QUOTE, OTHER, COLLECTOR, 99, 1))
        accepted, unclear = app.receipt_collections(r, TOKEN, QUOTE, COLLECTOR)
        self.assertEqual(accepted, [])
        self.assertEqual(len(unclear), 1)

    def test_other_project_not_assigned(self):
        r = receipt(log(OTHER, POOL, TRADER, 100), log(QUOTE, TRADER, COLLECTOR, 99, 1))
        self.assertEqual(app.receipt_collections(r, TOKEN, QUOTE, COLLECTOR)[0], [])

    def test_refund_in_own_buyback_is_not_tax(self):
        r = receipt(log(TOKEN, POOL, COLLECTOR, 100), log(QUOTE, POOL, COLLECTOR, 4, 1),
                    sender=COLLECTOR)
        self.assertEqual(app.receipt_collections(r, TOKEN, QUOTE, COLLECTOR), ([], []))

    def test_duplicate_and_removed_logs_ignored(self):
        l = log(QUOTE, TRADER, COLLECTOR, 99)
        removed = dict(log(QUOTE, TRADER, COLLECTOR, 100, 1), removed=True)
        self.assertEqual(len(app.transfers(receipt(l, l, removed))), 1)

    def test_buyback_net_spending_fee_and_refund(self):
        r = receipt(log(QUOTE, COLLECTOR, POOL, 100), log(QUOTE, COLLECTOR, FEE, 1, 1),
                    log(QUOTE, POOL, COLLECTOR, 4, 2), log(TOKEN, POOL, COLLECTOR, 1000, 3),
                    log(TOKEN, COLLECTOR, POOL, 10, 4), sender=COLLECTOR)
        self.assertEqual(app.receipt_buyback(r, TOKEN, QUOTE, COLLECTOR), (97, 990))

    def test_gift_does_not_count_as_buyback(self):
        self.assertEqual(app.receipt_buyback(receipt(log(TOKEN, TRADER, COLLECTOR, 100)),
                                            TOKEN, QUOTE, COLLECTOR), (0, 0))

    def test_mint_does_not_count_as_buyback(self):
        r = receipt(log(TOKEN, app.ZERO, COLLECTOR, 100), log(QUOTE, COLLECTOR, app.ZERO, 1, 1),
                    sender=COLLECTOR)
        self.assertEqual(app.receipt_buyback(r, TOKEN, QUOTE, COLLECTOR), (0, 0))

    def test_wei_precision_preserved(self):
        amount = 10 ** 45 + 1
        r = receipt(log(TOKEN, POOL, TRADER, 100), log(QUOTE, TRADER, COLLECTOR, amount, 1))
        self.assertEqual(app.receipt_collections(r, TOKEN, QUOTE, COLLECTOR)[0][0]["raw"], amount)

    def test_invalid_address_rejected(self):
        for value in ("../file", "0x123", None, "0x" + "g" * 40):
            with self.assertRaises(app.QueryError):
                app.address(value)


class FakeRpc:
    def __init__(self, *args):
        self.data = {}
        for block, amount in ((10, 2), (19, 3), (20, 7)):
            tx = f"0x{block:064x}"
            self.data[tx] = receipt(log(TOKEN, POOL, TRADER, 100, tx=tx, block=block),
                                    log(QUOTE, TRADER, COLLECTOR, amount * 10 ** 18, 1, tx, block),
                                    tx=tx, block=block)

    def call(self, method, params):
        return {"eth_chainId": hex(8453), "eth_blockNumber": hex(100)}[method]

    def eth_call(self, contract, signature):
        if signature == "tokenA()":
            return app.topic_address(TOKEN)
        if signature == "tokenB()":
            return app.topic_address(QUOTE)
        if signature == "startTime()":
            return hex(1000)
        if signature == "decimals()":
            return hex(18)
        if signature == "symbol()":
            return "0x" + b"VIRTUAL".ljust(32, b"\0").hex()
        raise AssertionError(signature)

    def block_time(self, block):
        return {10: 1000, 19: 1059, 20: 1060, 70: 1100}[block]

    def receipt_time(self, r):
        return self.block_time(int(r["blockNumber"], 16))

    def first_block_at(self, timestamp, latest):
        return {1000: 10, 1060: 20}[timestamp]

    def logs(self, contract, *args):
        return [l for r in self.data.values() for l in r["logs"] if l["address"] == contract]

    def receipts(self, hashes, report):
        return {tx: self.data[tx] for tx in hashes}

    def close(self):
        pass


class WindowTests(unittest.TestCase):
    def test_start_inclusive_end_exclusive_and_exports(self):
        info = {"chain": "BASE", "factory": "BONDING_V5", "launchInfo": {"antiSniperTaxType": 1},
                "preTokenPair": POOL, "name": "Test", "symbol": "TEST"}
        with tempfile.TemporaryDirectory() as folder:
            with patch.object(app, "ROOT", Path(folder)), patch.object(app, "project_info", return_value=info), \
                    patch.object(app, "Rpc", FakeRpc):
                result = app.analyse(TOKEN, COLLECTOR)
            self.assertEqual(result["totals"]["tax_received"], "5")
            self.assertEqual(result["totals"]["late_received"], "7")
            self.assertEqual(result["totals"]["tax_transfers"], 2)
            self.assertEqual(result["totals"]["buyback_spent"], "0")
            self.assertTrue(result["window"]["finished"])
            saved = json.loads(next((Path(folder) / "reports").glob("*.json")).read_text())
            self.assertEqual(saved, result)
            self.assertTrue(next((Path(folder) / "reports").glob("*.csv")).read_bytes().startswith(b"\xef\xbb\xbf"))


class BoundaryCacheTests(unittest.TestCase):
    def test_first_block_cache_survives_new_snapshot(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(app, "ROOT", Path(folder)):
            rpc = app.Rpc("unused", 123)
            with patch.object(rpc, "call", side_effect=lambda method, params: {"timestamp": params[0]}):
                self.assertEqual(rpc.first_block_at(100, 120), 100)
                with patch.object(rpc, "block_time", side_effect=AssertionError("should not search again")):
                    # The latest timestamp is checked; the historical boundary itself is cached.
                    rpc.block_time.side_effect = lambda n: 130 if n == 130 else (_ for _ in ()).throw(AssertionError(n))
                    self.assertEqual(rpc.first_block_at(100, 130), 100)
            rpc.close()

    def test_future_boundary_not_cached(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(app, "ROOT", Path(folder)):
            rpc = app.Rpc("unused", 123)
            with patch.object(rpc, "block_time", return_value=90), self.assertRaises(app.QueryError):
                rpc.first_block_at(100, 90)
            self.assertEqual(rpc.cache.execute("SELECT count(*) FROM cache").fetchone()[0], 0)
            rpc.close()


if __name__ == "__main__":
    unittest.main()
