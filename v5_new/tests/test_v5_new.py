"""v5_new RECOVERY MATH tests.
Run from v5_new:  python -m unittest tests.test_v5_new -v
"""
import os, sys, tempfile, unittest
from datetime import datetime, timezone

V5_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, V5_DIR)
UTC = timezone.utc

from strategy_engine import (
    compute_pnl, compute_size_margin, atr_pct_15m_from_5m, compute_r,
    check_exits, LEVERAGE, TAKER_FEE_PCT, SLIPPAGE_PCT,
)


class TestHonestFees(unittest.TestCase):
    def test_fees_on_leveraged_entry_and_exit_notional(self):
        gross, fees, net = compute_pnl("short", 100.0, 99.0, 1.0)
        self.assertAlmostEqual(gross, 5.0, places=4)
        expected = (1.0*100.0*LEVERAGE + 1.0*99.0*LEVERAGE) * TAKER_FEE_PCT
        self.assertAlmostEqual(fees, round(expected, 4), places=4)
        self.assertAlmostEqual(net, round(gross - expected, 4), places=4)

    def test_real_world_scale(self):
        """$2.50 margin at 5x = $12.50 notional -> round-trip fee ~1 cent."""
        size = compute_size_margin(250.0, 0.01, 100.0)   # 0.025 units
        _, fees, _ = compute_pnl("long", 100.0, 100.0, size)
        self.assertLess(fees, 0.02)
        self.assertGreater(fees, 0.005)


class TestMarginSizing(unittest.TestCase):
    def test_margin_is_one_pct_of_balance(self):
        size = compute_size_margin(250.0, 0.01, 50000.0)
        self.assertAlmostEqual(size * 50000.0, 2.50, places=6)      # margin
        self.assertAlmostEqual(size * 50000.0 * LEVERAGE, 12.50, places=4)  # notional

    def test_position_always_holdable(self):
        for bal in (250.0, 100.0, 1000.0):
            for px in (0.5, 7.9, 580.0, 63000.0):
                size = compute_size_margin(bal, 0.01, px)
                self.assertLessEqual(size * px, bal * 0.011, "margin must be ~1% of balance")

    def test_size_independent_of_stop_distance(self):
        """The v1-v4 bug: thin stops -> monster size. v5_new size ignores the stop."""
        s1 = compute_size_margin(250.0, 0.01, 100.0)
        self.assertAlmostEqual(s1, 250.0*0.01/100.0, places=10)


class TestAtr15m(unittest.TestCase):
    def _bars5(self, n=62, base=100.0):
        return [[i*300000, base, base+0.5, base-0.5, base+0.1, 1000.0] for i in range(n)]

    def test_resample_returns_value(self):
        v = atr_pct_15m_from_5m(self._bars5())
        self.assertIsNotNone(v)
        self.assertGreater(v, 0)

    def test_insufficient_data_returns_none(self):
        self.assertIsNone(atr_pct_15m_from_5m(self._bars5(20)))
        self.assertIsNone(atr_pct_15m_from_5m([]))


class PT(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._cwd = os.getcwd()
        os.chdir(tempfile.mkdtemp(prefix="v5new_"))
        import paper_trader as pt
        cls.pt = pt

    @classmethod
    def tearDownClass(cls):
        os.chdir(cls._cwd)

    def _acct(self, lane, db):
        pt = self.pt
        cfg = next(b for b in pt.BOTS if b["name"] == lane)
        return pt.PaperAccount(cfg, pt.Database(db), pt.CSVLogger(db + ".csv"))

    def _sig(self, price, high, low, minute, *, short=True, atr1=0.10, atr15=0.60):
        dt = datetime(2026, 7, 7, 10, minute, tzinfo=UTC)
        return {"valid": True, "price": price, "current_price": price,
                "high_1m": high, "low_1m": low, "ohlcv_5m": [],
                "rsi_fast": 40.0, "slope_fast": -0.3, "rsi_slow": 45.0,
                "slope_slow": -0.2, "atr_pct": atr1, "vol_ratio": 1.5,
                "short_signal": short, "long_signal": not short,
                "candle_ts": int(dt.timestamp()*1000), "candle_time": dt,
                "trend_1h": "down" if short else "up",
                "atr_pct_15m": atr15}


class TestLaneSet(PT):
    def test_eight_lanes_no_guards(self):
        names = [b["name"] for b in self.pt.BOTS]
        self.assertEqual(len(names), 8)
        for bad in names:
            self.assertNotIn("GUARD", bad)
            self.assertNotIn("ADAPTIVE", bad)
        for base in ("L_TRAIL", "S_TRAIL", "L_RATCHET", "S_RATCHET"):
            self.assertIn(base, names)
            self.assertIn(base + "_15M", names)

    def test_twins_differ_only_by_stop_tf(self):
        for base in ("L_TRAIL", "S_TRAIL", "L_RATCHET", "S_RATCHET"):
            b = next(x for x in self.pt.BOTS if x["name"] == base)
            t = next(x for x in self.pt.BOTS if x["name"] == base + "_15M")
            bb = {k: v for k, v in b.items() if k not in ("name", "label", "stop_tf")}
            tt = {k: v for k, v in t.items() if k not in ("name", "label", "stop_tf")}
            self.assertEqual(bb, tt)
            self.assertEqual(b["stop_tf"], "1m")
            self.assertEqual(t["stop_tf"], "15m")

    def test_starting_balance_and_margin(self):
        self.assertEqual(self.pt.STARTING_BALANCE, 250.0)
        self.assertEqual(self.pt.MARGIN_PCT_PER_TRADE, 0.01)


class TestEntrySizing(PT):
    def test_open_uses_margin_sizing_and_real_risk(self):
        pt = self.pt
        a = self._acct("S_TRAIL", "es1.db")
        pt.process_symbol(a, "BNB/USDT", self._sig(100.0, 100.2, 99.8, 0), "SHORT_ONLY")
        pos = a.positions["BNB/USDT"]
        self.assertAlmostEqual(pos.margin_used, 2.50, places=4)
        self.assertAlmostEqual(pos.notional_used, 12.50, places=4)
        self.assertAlmostEqual(pos.size * pos.entry_price, 2.50, places=3)
        expected_risk = abs(pos.entry_price - pos.initial_stop) * pos.size * pt.LEVERAGE
        self.assertAlmostEqual(pos.risk_dollars, expected_risk, places=8)
        self.assertLess(pos.risk_dollars, 1.0)   # thin 1m stop -> small honest risk

    def test_15m_twin_uses_wider_stop(self):
        pt = self.pt
        a1 = self._acct("S_TRAIL", "es2.db")
        a15 = self._acct("S_TRAIL_15M", "es3.db")
        sig = self._sig(100.0, 100.2, 99.8, 1)
        pt.process_symbol(a1, "BNB/USDT", dict(sig), "SHORT_ONLY")
        pt.process_symbol(a15, "BNB/USDT", dict(sig), "SHORT_ONLY")
        d1  = abs(a1.positions["BNB/USDT"].initial_stop - a1.positions["BNB/USDT"].entry_price)
        d15 = abs(a15.positions["BNB/USDT"].initial_stop - a15.positions["BNB/USDT"].entry_price)
        self.assertGreater(d15, d1 * 3)   # 0.60% vs 0.10% ATR -> ~6x wider
        self.assertEqual(a15.positions["BNB/USDT"].stop_tf, "15m")
        # same signal -> same trade_group_id (matched pairs in report)
        self.assertEqual(a1.positions["BNB/USDT"].trade_group_id,
                         a15.positions["BNB/USDT"].trade_group_id)

    def test_15m_falls_back_to_1m_when_no_data(self):
        pt = self.pt
        a15 = self._acct("S_TRAIL_15M", "es4.db")
        sig = self._sig(100.0, 100.2, 99.8, 2)
        sig["atr_pct_15m"] = None
        pt.process_symbol(a15, "BNB/USDT", sig, "SHORT_ONLY")
        pos = a15.positions["BNB/USDT"]
        d = abs(pos.initial_stop - pos.entry_price) / pos.entry_price * 100
        self.assertAlmostEqual(d, 0.10 * 1.2, places=3)   # 1m ATR * ATR_SL_MULT


class TestExitMath(PT):
    def test_exit_slippage_and_r_identity(self):
        pt = self.pt
        a = self._acct("S_TRAIL", "ex1.db")
        pt.process_symbol(a, "BNB/USDT", self._sig(100.0, 100.2, 99.8, 3), "SHORT_ONLY")
        stop = a.positions["BNB/USDT"].stop_loss
        trade = a.close("BNB/USDT", stop, "STOP_LOSS")
        # slippage: short buys back HIGHER than the trigger
        self.assertEqual(trade["exit_price_raw"], stop)
        self.assertAlmostEqual(trade["exit_price"], stop * (1 + SLIPPAGE_PCT), places=8)
        # R identity: final_r == net / risk_dollars
        self.assertAlmostEqual(trade["final_r"],
                               round(trade["net_pnl"] / trade["risk_dollars"], 3),
                               places=3)
        # honest picture at 1m stops: stop-out worse than -1R (fees+slip visible)
        self.assertLess(trade["final_r"], -1.0)
        # audit fields present
        self.assertAlmostEqual(trade["margin_used"], 2.50, places=4)
        self.assertEqual(trade["stop_tf"], "1m")

    def test_dollars_are_realistic_cents(self):
        pt = self.pt
        a = self._acct("S_TRAIL", "ex2.db")
        pt.process_symbol(a, "BNB/USDT", self._sig(100.0, 100.2, 99.8, 4), "SHORT_ONLY")
        stop = a.positions["BNB/USDT"].stop_loss
        trade = a.close("BNB/USDT", stop, "STOP_LOSS")
        self.assertGreater(trade["net_pnl"], -0.20)   # cents, not dollars
        self.assertLess(trade["net_pnl"], 0)

    def test_no_pause_veto_on_entries(self):
        pt = self.pt
        a = self._acct("S_TRAIL", "ex3.db")
        pt.process_symbol(a, "BNB/USDT", self._sig(100.0, 100.2, 99.8, 5), pt.REGIME_PAUSE)
        self.assertIn("BNB/USDT", a.positions, "CONTEXT_ONLY regime must not block entries")

    def test_exit_reasons_unchanged(self):
        self.assertEqual(check_exits(direction="short", high=101.5, low=99.0, close=99.5,
                                     stop_loss=101.0, stop_moved_to_be=False,
                                     trailing_active=False, regime="SHORT_ONLY",
                                     slope_fast=0.0, vol_ratio_val=1.5, bars_held=1,
                                     daily_limit_hit=False), "STOP_LOSS")
        self.assertEqual(check_exits(direction="short", high=101.5, low=99.0, close=99.5,
                                     stop_loss=101.0, stop_moved_to_be=False,
                                     trailing_active=True, regime="SHORT_ONLY",
                                     slope_fast=0.0, vol_ratio_val=1.5, bars_held=1,
                                     daily_limit_hit=False), "TRAILING_SLOW_TF")


if __name__ == "__main__":
    unittest.main(verbosity=2)
