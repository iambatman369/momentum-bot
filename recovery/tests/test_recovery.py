"""Recovery acceptance tests — prove the clean bot opens BOTH directions,
sizes off closed balance, has no pause veto, and fires stops."""
import os, sys, time, threading, inspect
HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

import strategy_engine as se
import paper_trader as pt

PASS = []
def ok(name):  PASS.append(name); print(f"  PASS  {name}")

def base_sig(**over):
    sig = {"valid": True, "price": 100.0, "high_1m": 100.0, "low_1m": 100.0,
           "current_price": 100.0, "vol_ratio": 1.0, "slope_fast": 0.0,
           "atr_pct": 0.5, "ohlcv_5m": [], "trend_1h": "neutral",
           "long_signal": False, "short_signal": False, "candle_ts": 1}
    sig.update(over); return sig

def acct(name):
    cfg = next(b for b in pt.BOTS if b["name"] == name)
    return pt.PaperAccount(cfg, None, None)

class FakeFeed:
    def __init__(self, price): self.price = price
    def ticker(self, symbol): return self.price

# 1. SHORT opens on short_signal (momentum mode: any market)
def t_short_opens():
    pt.TREND_GATE_MODE = "momentum"
    a = acct("S_TRAIL")
    pt.process_symbol(a, "BTC/USDT", base_sig(short_signal=True, trend_1h="up"), "CONTEXT_ONLY")
    assert "BTC/USDT" in a.positions, "S_TRAIL did not open a short"
    assert a.positions["BTC/USDT"].direction == "short"
    ok("S_TRAIL opens SHORT on short_signal (even in uptrend, momentum mode)")

def t_ratchet_short_opens():
    pt.TREND_GATE_MODE = "momentum"
    a = acct("S_RATCHET")
    pt.process_symbol(a, "ETH/USDT", base_sig(short_signal=True, trend_1h="up"), "CONTEXT_ONLY")
    assert "ETH/USDT" in a.positions and a.positions["ETH/USDT"].direction == "short"
    ok("S_RATCHET opens SHORT on short_signal")

# 2. LONG opens on long_signal
def t_long_opens():
    pt.TREND_GATE_MODE = "momentum"
    a = acct("L_TRAIL")
    pt.process_symbol(a, "SOL/USDT", base_sig(long_signal=True, trend_1h="down"), "CONTEXT_ONLY")
    assert "SOL/USDT" in a.positions and a.positions["SOL/USDT"].direction == "long"
    ok("L_TRAIL opens LONG on long_signal")

# 3. Direction isolation
def t_direction_isolation():
    pt.TREND_GATE_MODE = "momentum"
    a = acct("S_TRAIL")
    pt.process_symbol(a, "BTC/USDT", base_sig(long_signal=True), "CONTEXT_ONLY")
    assert "BTC/USDT" not in a.positions, "short lane wrongly opened on long_signal"
    b = acct("L_TRAIL")
    pt.process_symbol(b, "BTC/USDT", base_sig(short_signal=True), "CONTEXT_ONLY")
    assert "BTC/USDT" not in b.positions, "long lane wrongly opened on short_signal"
    ok("No lane opens the wrong direction")

# 4. No pause veto anywhere
def t_no_pause():
    src_pt = inspect.getsource(pt)
    src_se = inspect.getsource(se)
    assert "PAUSE_ALL_TRADING" not in src_pt
    assert "PAUSE_DIRECTIVE" not in src_pt and "PAUSE_DIRECTIVE" not in src_se
    assert se.REGIME_PAUSE == "CONTEXT_ONLY", se.REGIME_PAUSE
    # check_exits never returns a pause on any regime
    for rg in ("CONTEXT_ONLY", "SHORT_ONLY", "PAUSE_ALL_TRADING", "anything"):
        r = se.check_exits("short", 100, 100, 100, 200, False, False, rg, 0.0, 1.0, 1, False)
        assert r != "PAUSE_DIRECTIVE"
    ok("No PAUSE veto: regime never blocks entries or forces exits")

# 5. Balance-based sizing (spec example) + open PnL does not change size
def t_sizing():
    assert pt.margin_for(1231.07, 0.01) == 12.3107, pt.margin_for(1231.07, 0.01)
    # size uses balance, not equity: same margin regardless of open positions
    a = acct("S_TRAIL"); a.balance = 1231.07
    m_before = pt.margin_for(a.balance, 0.01)
    pt.TREND_GATE_MODE = "momentum"
    pt.process_symbol(a, "BTC/USDT", base_sig(short_signal=True, price=100.0), "CTX")
    # move price hugely against/for the open trade -> open PnL changes, balance doesn't
    a.positions["BTC/USDT"].current_price = 50.0
    m_after = pt.margin_for(a.balance, 0.01)
    assert m_before == m_after, (m_before, m_after)
    p = a.positions["BTC/USDT"]
    assert abs(p.margin_usd - m_before) < 1e-6
    ok("Sizing balance-based: 1231.07 -> 12.3107 margin; open PnL does NOT change size")

# 6. max_open_positions respected
def t_max_open():
    pt.TREND_GATE_MODE = "momentum"
    a = acct("S_TRAIL")
    for i in range(12):
        pt.process_symbol(a, f"SYM{i}/USDT", base_sig(short_signal=True), "CTX")
    assert len(a.positions) == 10, len(a.positions)
    ok("max_open_positions = 10 enforced")

# 7. Stop breach closes via the fast watcher
def t_stop_fires():
    pt.TREND_GATE_MODE = "momentum"
    a = acct("S_TRAIL")
    pt.process_symbol(a, "BTC/USDT", base_sig(short_signal=True, price=100.0), "CTX")
    pos = a.positions["BTC/USDT"]
    breach = pos.stop_loss + 5.0            # short stop breached when price rises above stop
    feed = FakeFeed(breach)
    lock = threading.Lock(); stop_flag = {"stop": False}
    th = threading.Thread(target=pt.fast_exit_watcher,
                          args=(feed, {"S_TRAIL": a}, lock, stop_flag), daemon=True)
    th.start(); time.sleep(0.3); stop_flag["stop"] = True; time.sleep(0.05)
    assert "BTC/USDT" not in a.positions, "fast watcher did not close on stop breach"
    assert a.completed and a.completed[-1]["exit_reason"] in ("STOP_LOSS","BREAK_EVEN_GUARD","TRAILING_SLOW_TF")
    ok("Fast watcher closes position on stop breach")

# 8. strict gate blocks counter-trend; momentum allows it
def t_gate_modes():
    pt.TREND_GATE_MODE = "strict"
    a = acct("S_TRAIL")
    pt.process_symbol(a, "BTC/USDT", base_sig(short_signal=True, trend_1h="up"), "CTX")
    assert "BTC/USDT" not in a.positions, "strict gate should block short in uptrend"
    pt.TREND_GATE_MODE = "momentum"
    b = acct("S_TRAIL")
    pt.process_symbol(b, "BTC/USDT", base_sig(short_signal=True, trend_1h="up"), "CTX")
    assert "BTC/USDT" in b.positions, "momentum gate should allow short in uptrend"
    ok("Trend-gate switch works (strict blocks counter-trend, momentum allows)")

def main():
    for fn in [t_short_opens, t_ratchet_short_opens, t_long_opens, t_direction_isolation,
               t_no_pause, t_sizing, t_max_open, t_stop_fires, t_gate_modes]:
        fn()
    print(f"\n  ALL {len(PASS)} RECOVERY TESTS PASSED")

if __name__ == "__main__":
    main()
