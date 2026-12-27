"""Unit tests for the pure strategy math in bot.py (stdlib unittest)."""

import sys
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import bot  # noqa: E402


def trending_closes(start=1.10, step=0.0004, n=400):
    return [start * (1 + step) ** i for i in range(n)]


class SignalTests(unittest.TestCase):
    def test_uptrend_scores_positive(self):
        self.assertGreater(bot.signal_score(trending_closes(step=0.0004)), 0.3)

    def test_downtrend_scores_negative(self):
        self.assertLess(bot.signal_score(trending_closes(step=-0.0004)), -0.3)

    def test_flat_scores_near_zero(self):
        self.assertAlmostEqual(bot.signal_score([1.10] * 400), 0.0, places=6)

    def test_short_history_is_flat(self):
        self.assertEqual(bot.signal_score([1.10] * 50), 0.0)

    def test_carry_tilt_nudges_score(self):
        closes = trending_closes(step=0.00005)
        self.assertGreater(bot.signal_score(closes, 0.85),
                           bot.signal_score(closes, -0.85))


class SizingTests(unittest.TestCase):
    def test_weak_signal_stays_flat(self):
        self.assertEqual(bot.target_fraction(0.1, 0.003), 0.0)

    def test_strong_signal_within_per_pair_cap(self):
        frac = bot.target_fraction(0.99, 0.003)
        self.assertGreater(frac, 0)
        self.assertLessEqual(frac, bot.MAX_PER_PAIR_FRAC)

    def test_short_signal_is_negative(self):
        self.assertLess(bot.target_fraction(-0.9, 0.003), 0)

    def test_wild_pair_gets_less_size(self):
        calm = bot.target_fraction(0.9, 0.003)
        wild = bot.target_fraction(0.9, 0.012)
        self.assertLess(wild, calm * 0.6)

    def test_gross_cap_scales_down(self):
        targets = {s: 0.45 for s in bot.PAIRS}
        capped = bot.cap_book(targets)
        self.assertLessEqual(sum(abs(v) for v in capped.values()),
                             bot.MAX_GROSS_FRAC + 1e-9)

    def test_net_usd_cap_shrinks_crowded_side_only(self):
        # Long EUR-USD + long GBP-USD is short dollars; long USD-JPY hedges.
        targets = {"EUR-USD.MASSIVE_FX": 0.45, "GBP-USD.MASSIVE_FX": 0.45,
                   "AUD-USD.MASSIVE_FX": 0.45, "USD-JPY.MASSIVE_FX": 0.10}
        capped = bot.cap_book(targets)
        net = sum(bot.usd_delta_sign(k) * v for k, v in capped.items())
        self.assertGreaterEqual(net, -bot.MAX_NET_USD_FRAC - 1e-9)
        self.assertAlmostEqual(capped["USD-JPY.MASSIVE_FX"], 0.10)

    def test_usd_per_unit(self):
        self.assertEqual(bot.usd_per_unit("USD-JPY.MASSIVE_FX", 162.0), 1.0)
        self.assertEqual(bot.usd_per_unit("EUR-USD.MASSIVE_FX", 1.09), 1.09)


class CalendarTests(unittest.TestCase):
    def test_sunday_before_open_is_closed(self):
        # Sunday 27 Dec 2026, 19:00 UTC = 14:00 New York.
        self.assertFalse(bot.market_open(
            datetime(2026, 12, 27, 19, 0, tzinfo=timezone.utc)))

    def test_sunday_evening_is_open(self):
        # Sunday 27 Dec 2026, 23:00 UTC = 18:00 New York.
        self.assertTrue(bot.market_open(
            datetime(2026, 12, 27, 23, 0, tzinfo=timezone.utc)))

    def test_new_year_closure(self):
        # Friday 1 Jan 2027, 15:00 UTC: inside the long closure.
        self.assertFalse(bot.market_open(
            datetime(2027, 1, 1, 15, 0, tzinfo=timezone.utc)))

    def test_daily_rollover_pause(self):
        # Tuesday 29 Dec 2026, 21:58 UTC = 16:58 New York.
        self.assertFalse(bot.market_open(
            datetime(2026, 12, 29, 21, 58, tzinfo=timezone.utc)))

    def test_trading_day_key_rolls_at_1700_ny(self):
        # 22:30 UTC = 17:30 NY: already the next trading day.
        self.assertEqual(bot.trading_day_key(
            datetime(2026, 12, 28, 22, 30, tzinfo=timezone.utc)),
            "2026-12-29")


class RiskTests(unittest.TestCase):
    def test_stop_loss_long(self):
        self.assertIn("stop-loss", bot.risk_exit(1, 1.10, 1.09, 1.0))

    def test_stop_loss_short(self):
        self.assertIn("stop-loss", bot.risk_exit(-1, 1.10, 1.11, 1.0))

    def test_take_profit(self):
        self.assertIn("take-profit", bot.risk_exit(1, 1.10, 1.12, 1.0))

    def test_hold_when_calm(self):
        self.assertIsNone(bot.risk_exit(1, 1.10, 1.101, 5.0))

    def test_max_hold_flattens(self):
        self.assertIn("max hold", bot.risk_exit(1, 1.10, 1.1005, 70.0))


class QtyTests(unittest.TestCase):
    def test_round_down_to_increment(self):
        self.assertEqual(bot.round_qty_down(Decimal("12345.9"), Decimal("1")),
                         Decimal("12345"))

    def test_qty_text_plain_decimal(self):
        self.assertEqual(bot.qty_text(Decimal("12000.00")), "12000")

    def test_only_forex_pairs(self):
        for symbol in bot.PAIRS:
            self.assertRegex(symbol, r"^[A-Z]{3}-[A-Z]{3}\.MASSIVE_FX$")


class InstrumentSpecTests(unittest.TestCase):
    def test_confirms_only_listed_forex(self):
        items = [
            {"symbol": "EUR-USD.MASSIVE_FX", "asset_class": "fx",
             "status": "active", "close_only": False, "tradable": False,
             "qty_increment": "1", "min_qty": "1"},
            {"symbol": "GBP-USD.MASSIVE_FX", "asset_class": "fx",
             "status": "active", "close_only": True,
             "qty_increment": "1", "min_qty": "1"},
            {"symbol": "USD-MXN.MASSIVE_FX", "asset_class": "fx",
             "status": "active", "close_only": False,
             "qty_increment": "1", "min_qty": "1"},
        ]
        self.assertEqual(bot.apply_instrument_specs(items),
                         ["EUR-USD.MASSIVE_FX"])


if __name__ == "__main__":
    unittest.main()
