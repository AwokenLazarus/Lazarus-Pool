"""The site's XBT price: NonKYC's BTCB2/USDT and BTCB2/BTC books, weighted by 24h USD volume."""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

POOL = Path(__file__).resolve().parent
_cfg = POOL / "config.json"
_made_cfg = not _cfg.exists() and "server" not in sys.modules
if _made_cfg:
    _cfg.write_text(json.dumps({"public_url": "https://pool.lazarus-xbt.xyz"}))
if "server" not in sys.modules:
    os.environ["POOL_DB"] = str(Path(tempfile.mkdtemp(prefix="price-")) / "pool.sqlite")
sys.path.insert(0, str(POOL))
try:
    import server
finally:
    if _made_cfg:
        _cfg.unlink()


class PriceSources(unittest.TestCase):
    def setUp(self):
        self.saved = dict(server._price_cache)
        server._price_cache.update(doc=None, ts=0.0, refreshing=False)
        self.addCleanup(lambda: server._price_cache.update(self.saved))
        fiat = mock.patch.object(server, "_fiat_from_sha_basket", return_value={})
        fiat.start()
        self.addCleanup(fiat.stop)

    def compute(self, usdt, btc, btc_usd):
        with mock.patch.object(server, "_price_quotes", return_value=(usdt, btc, btc_usd)):
            return server._price_compute()

    def test_both_books_are_weighted_by_usd_volume(self):
        doc = self.compute((230.0, 600_000.0), (0.004, 200_000.0), 60_000.0)
        # BTC book: 0.004 * 60,000 = 240; (230 * 600k + 240 * 200k) / 800k = 232.5
        self.assertEqual(doc["USD"], 232.5)
        self.assertEqual(doc["method"], "volume_weighted")
        self.assertEqual(doc["average_of"], 2)
        self.assertEqual(set(doc["sources"]), {"nonkyc", "nonkyc_btc"})
        self.assertEqual(doc["sources"]["nonkyc_btc"]["last_usd"], 240.0)
        self.assertEqual(doc["sources"]["nonkyc"]["url"], "https://nonkyc.io/market/BTCB2_USDT")
        self.assertEqual(doc["sources"]["nonkyc_btc"]["url"], "https://nonkyc.io/market/BTCB2_BTC")

    def test_btc_book_is_left_out_without_a_btc_usd_quote(self):
        doc = self.compute((230.0, 600_000.0), (0.004, 200_000.0), None)
        self.assertEqual(doc["USD"], 230.0)
        self.assertEqual(doc["average_of"], 1)
        self.assertIsNone(doc["sources"]["nonkyc_btc"]["last_usd"])

    def test_btc_book_alone_still_prices(self):
        doc = self.compute((None, None), (0.004, 200_000.0), 60_000.0)
        self.assertEqual(doc["USD"], 240.0)
        self.assertEqual(doc["average_of"], 1)

    def test_no_answer_keeps_the_last_price_marked_stale(self):
        self.compute((230.0, 600_000.0), (None, None), None)
        doc = self.compute((None, None), (None, None), None)
        self.assertEqual(doc["USD"], 230.0)
        self.assertTrue(doc["stale"])

    def test_no_answer_and_no_history_is_no_price(self):
        doc = self.compute((None, None), (None, None), None)
        self.assertIsNone(doc["USD"])
        self.assertEqual(set(doc["sources"]), {"nonkyc", "nonkyc_btc"})

    def test_ticker_reads_last_and_usd_volume(self):
        body = {"ticker_id": "BTCB2_BTC", "last_price": "0.00384482", "target_volume": "6.0112", "usd_volume_est": "359660.3"}
        with mock.patch.object(server, "_http_json", return_value=body):
            self.assertEqual(server._nonkyc_ticker("x"), (0.00384482, 359660.3))
        with mock.patch.object(server, "_http_json", return_value=None):
            self.assertEqual(server._nonkyc_ticker("x"), (None, None))


if __name__ == "__main__":
    unittest.main()
