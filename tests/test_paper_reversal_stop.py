import asyncio
import json
import tempfile
import unittest
from dataclasses import asdict
from pathlib import Path
from unittest.mock import patch

from app import main
from app.trading.paper import PaperAccount, Position


def observation(price, buy=350, **changes):
    return dict(
        dict(price=price, source="gmgn", liquidity=16000, buy_volume_1m=buy,
             sell_volume_1m=100, top10_ratio=0.2, sniper_ratio=0.15, bundler_ratio=0.1),
        **changes,
    )


def samples():
    return [observation(p, buy=200 + i * 20) for i, p in enumerate((100, 90, 65, 69, 73, 76))]


class PaperReversalTests(unittest.TestCase):
    def setUp(self):
        self.signal = {"chain": "sol", "address": "demo", "score": 72, "price": 100}
        self.account = PaperAccount()
        self.account_patch = patch.object(main, "ACCOUNT", self.account)
        self.account_patch.start()
        self.addCleanup(self.account_patch.stop)

    def test_confirms_floor_and_entry_quote(self):
        quotes = samples()
        setup, error = main.confirm_entry_samples(self.signal, quotes[:-1], quotes[-1])
        self.assertIsNone(error)
        self.assertEqual(setup, {"price": 76, "floor": 65})

    def test_refuses_weak_incomplete_or_unverifiable_setups(self):
        for end in (observation(68), observation(76, source="dexscreener"),
                    observation(76, buy=200), observation(76, bundler_ratio=None),
                    observation(76, top10_ratio=0.30), observation(76, liquidity=11999)):
            with self.subTest(end=end):
                quotes = samples()
                setup, reason = main.confirm_entry_samples(self.signal, quotes[:-1], end)
                self.assertIsNone(setup)
                self.assertTrue(reason)
        self.assertIsNone(main.confirm_entry_samples(self.signal, samples()[:3], samples()[3])[0])

    def open_reversal(self):
        return main.buy_every_alert("sol:demo", "sol", 76, reversal_floor=65, entry_patterns=["spot_reversal"])

    def test_stop_persists_and_executes_at_observed_quote_not_trigger(self):
        self.open_reversal()
        old = self.account.positions["sol:demo"]
        self.account.positions["sol:demo"] = Position(**asdict(old))
        result = self.account.evaluate_exit("sol:demo", 60)
        self.assertEqual(result["exit_reason"], "reversal_floor_break")
        self.assertEqual(result["stop_trigger_price"], 65 * 0.99)
        self.assertAlmostEqual(result["exit_price"], 59.4)
        self.assertEqual(result["fraction"], 1)
        self.assertLess(result["realized_pnl_usd"], 0)

    def test_trail_does_not_move_down_or_sell_partially(self):
        self.open_reversal()
        self.assertIsNone(self.account.evaluate_exit("sol:demo", 120))
        self.assertIsNone(self.account.evaluate_exit("sol:demo", 100))
        self.assertEqual(self.account.positions["sol:demo"].dynamic_stop_price, 84)
        result = self.account.evaluate_exit("sol:demo", 83)
        self.assertEqual(result["exit_reason"], "reversal_trailing_stop")
        self.assertEqual(result["fraction"], 1)

    def test_emergency_exit_still_works(self):
        self.open_reversal()
        result = self.account.evaluate_exit("sol:demo", 74, {"liquidity": 7900})
        self.assertEqual(result["exit_reason"], "reversal_liquidity_risk")

    def test_legacy_position_keeps_legacy_strategy(self):
        main.buy_every_alert("sol:demo", "sol", 76)
        result = self.account.evaluate_exit("sol:demo", 60)
        self.assertEqual(result["exit_reason"], "adaptive_risk_stop")

    def test_public_mutation_routes_deny_changes(self):
        self.open_reversal()
        expected_cash = self.account.cash_usd
        routes = {route.path: route for route in main.app.routes}
        for path in ("/api/paper/settings", "/api/paper/reset"):
            with self.subTest(path=path):
                self.assertIn("POST", routes[path].methods)
                response = asyncio.run(routes[path].endpoint())
                self.assertEqual(response.status_code, 403)
                self.assertEqual(self.account.cash_usd, expected_cash)
                self.assertEqual(len(self.account.events), 1)

    def test_radar_journal_buy_and_dashboard_status(self):
        timestamp = main.time.time()
        tick = [0]
        stats = dict(received=0, bought=0, skipped=0, last_error=None, last_signal=None)

        def advance(_seconds):
            tick[0] += 61
            if tick[0] >= 366:
                raise SystemExit

        with tempfile.TemporaryDirectory() as temp:
            journal = Path(temp) / "signals.jsonl"
            journal.write_text(json.dumps(dict(self.signal, timestamp=timestamp)) + "\n")
            with patch.object(main, "RADAR_SIGNAL_FILE", journal), patch.object(main, "RADAR_SIGNAL_OFFSET", 0), \
                 patch.object(main, "SIGNAL_STATS", stats), patch.object(main, "MARKET", dict(main.MARKET)), \
                 patch.object(main, "LAST_PRICES", {}), patch.object(main, "LAST_MARKET_CAPS", {}), \
                 patch.object(main, "save"), patch.object(main.time, "monotonic", side_effect=lambda: tick[0]), \
                 patch.object(main.time, "sleep", side_effect=advance), \
                 patch.object(main, "fetch_market_observation", side_effect=samples()):
                with self.assertRaises(SystemExit):
                    main.signal_worker()
                data = main.status()

        self.assertEqual(stats["bought"], 1)
        self.assertFalse(data["trading_enabled"])
        self.assertEqual(data["positions"][0]["stop_price"], 65 * 0.99)
        self.assertEqual(data["trades"][0]["reversal_floor"], 65)


if __name__ == "__main__":
    unittest.main()
