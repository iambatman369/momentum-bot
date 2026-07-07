"""
paper_trader.py — RECOVERY BUILD (clean reconstruction)
=======================================================
Focused momentum paper-trader for the S_TRAIL / S_RATCHET comparison, plus
optional L_TRAIL / L_RATCHET. Reuses the proven strategy_engine logic
(momentum signals, 1H trend gate, winner-graduation trail, 2R profit ratchet).

Deliberately EXCLUDED (per recovery spec):
  - PAUSE_ALL_TRADING regime veto           (regime is log-only here)
  - profit-guard lanes / reentry locks       (guard/reset/wait/pullback)
  - adaptive guard                            (v5 July-4 contamination)
  - shadow-exit measurement subsystem         (clutter)

Sizing is BALANCE-BASED on the current CLOSED balance (not equity):
  margin_usd = balance * allocation_pct   ->  open PnL never changes new size.

Paper only. No API keys, no withdrawals. Live market data via ccxt.
"""

from __future__ import annotations

import os, csv, time, sqlite3, threading, json, hashlib
from datetime import datetime, timezone
from typing import Optional
from dataclasses import dataclass

import ccxt
from colorama import Fore, Style, init as colorama_init

from strategy_engine import (
    compute_signals_scalar, classify_regime_scalar, trend_gate_scalar,
    entry_short, entry_long, check_exits, graduate_winner, ratchet_stop,
    LEVERAGE, TAKER_FEE_PCT, SLIPPAGE_PCT,
    REGIME_SHORT, REGIME_LONG, REGIME_CONTEXT,
)

colorama_init(autoreset=True)

# ══════════════════════════════════════════════════════════════════
# CONFIGURATION
# ══════════════════════════════════════════════════════════════════

SYMBOLS = [
    "BTC/USDT", "ETH/USDT", "SOL/USDT",
    "AVAX/USDT", "LINK/USDT", "BNB/USDT",
]

STARTING_BALANCE   = 1000.0
ALLOCATION_PCT     = 0.01     # 1% of CLOSED balance allocated as margin per trade
MAX_OPEN_POSITIONS = 10

WG_BE_R    = 1.5              # winner-graduation: move stop to breakeven at +1.5R
WG_TRAIL_R = 3.0             # winner-graduation: activate trailing at +3.0R

LOOP_INTERVAL_SEC = 30       # strategy evaluation cadence (entries)
FAST_WATCH_SECS   = 2        # stop-breach watcher cadence (much faster than dash)
DASHBOARD_SECS    = 15

DB_PATH  = "phase_a_trades.db"
CSV_PATH = "trades.csv"

# ── Recovery lanes: short trail control + short ratchet challenger,
#    plus long trail/ratchet for comparison. NO guard/reset/wait/pullback. ──
BOTS = [
    {"name": "S_TRAIL",   "label": "Short Trail",   "direction": "short",
     "exit_mode": "trail", "allocation_pct": 0.01, "ratchet": False,
     "max_open_positions": 10, "dlp": False},
    {"name": "S_RATCHET", "label": "Short Ratchet", "direction": "short",
     "exit_mode": "trail", "allocation_pct": 0.01, "ratchet": True,
     "max_open_positions": 10, "dlp": False},
    {"name": "L_TRAIL",   "label": "Long Trail",    "direction": "long",
     "exit_mode": "trail", "allocation_pct": 0.01, "ratchet": False,
     "max_open_positions": 10, "dlp": False},
    {"name": "L_RATCHET", "label": "Long Ratchet",  "direction": "long",
     "exit_mode": "trail", "allocation_pct": 0.01, "ratchet": True,
     "max_open_positions": 10, "dlp": False},
]

RUN_ID = "run_" + datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
STRATEGY_VERSION = "recovery_momentum_short_trail_ratchet"


# ══════════════════════════════════════════════════════════════════
# SIZING + PNL + R  (balance-based, per recovery spec)
# ══════════════════════════════════════════════════════════════════

def margin_for(balance: float, allocation_pct: float,
               max_margin: Optional[float] = None) -> float:
    """Dollars of margin allocated to a new trade = CLOSED balance * pct.
    Open PnL is NOT included -> new trade size is independent of open positions."""
    if balance <= 0:
        return 0.0
    m = balance * allocation_pct
    if max_margin is not None:
        m = min(m, max_margin)
    return round(m, 4)


def compute_size(balance: float, allocation_pct: float,
                 entry_price: float, stop_price: float = 0.0,
                 max_margin: Optional[float] = None) -> float:
    """Base (un-leveraged) unit size from a balance-allocation margin."""
    if balance <= 0 or entry_price <= 0:
        return 0.0
    margin_usd = margin_for(balance, allocation_pct, max_margin)
    if margin_usd <= 0:
        return 0.0
    return round(margin_usd / entry_price, 8)


def exposed_qty(size: float) -> float:
    return size * LEVERAGE


def position_notional(size: float, price: float) -> float:
    return exposed_qty(size) * price


def compute_pnl(direction: str, entry_price: float, exit_price: float,
                size: float) -> "tuple[float, float, float]":
    """Returns (gross, fees, net) on the leveraged exposure. Taker fee both legs."""
    qty = exposed_qty(size)
    if direction == "short":
        gross = (entry_price - exit_price) * qty
    else:
        gross = (exit_price - entry_price) * qty
    fees = (entry_price * qty + exit_price * qty) * TAKER_FEE_PCT
    net = gross - fees
    return round(gross, 4), round(fees, 4), round(net, 4)


def stop_risk_dollars(direction: str, entry_price: float, stop_price: float,
                      size: float) -> float:
    """Estimated dollar loss if the initial stop is hit (a positive number)."""
    net_at_stop = compute_pnl(direction, entry_price, stop_price, size)[2]
    return round(-net_at_stop, 4)


# ══════════════════════════════════════════════════════════════════
# PAPER POSITION
# ══════════════════════════════════════════════════════════════════

@dataclass
class PaperPosition:
    symbol: str
    direction: str
    entry_time: datetime
    entry_price: float
    size: float
    stop_loss: float
    initial_stop: float
    atr_pct: float
    risk_dollars: float
    regime: str = ""
    trend_at_entry: str = ""
    margin_usd: float = 0.0
    run_id: str = RUN_ID
    trade_group_id: str = ""
    entry_signal_ts: str = ""
    current_price: float = 0.0
    bars_held: int = 0
    stage: int = 0
    breakeven_act: bool = False
    trailing_act: bool = False
    mfe_r: float = 0.0
    mae_r: float = 0.0
    best_price: float = 0.0
    worst_price: float = 0.0

    def net_pnl_at(self, price: float) -> float:
        if price <= 0:
            return 0.0
        return compute_pnl(self.direction, self.entry_price, price, self.size)[2]

    def r_at_price(self, price: float) -> float:
        return self.net_pnl_at(price) / self.risk_dollars if self.risk_dollars > 0 else 0.0

    def unrealized_r(self) -> float:
        return round(self.r_at_price(self.current_price), 3)

    def update_excursion(self, bar_high: float, bar_low: float):
        if self.risk_dollars <= 0:
            return
        if self.direction == "short":
            mfe_price, mae_price = bar_low, bar_high
        else:
            mfe_price, mae_price = bar_high, bar_low
        bar_mfe = self.r_at_price(mfe_price)
        bar_mae = self.r_at_price(mae_price)
        if bar_mfe > self.mfe_r:
            self.mfe_r, self.best_price = bar_mfe, mfe_price
        if bar_mae < self.mae_r:
            self.mae_r, self.worst_price = bar_mae, mae_price


# ══════════════════════════════════════════════════════════════════
# STORAGE
# ══════════════════════════════════════════════════════════════════

TRADE_COLS = [
    "run_id", "strategy_version", "trade_group_id", "entry_signal_ts",
    "bot_name", "bot_label", "symbol", "direction",
    "entry_time", "exit_time", "duration_min",
    "entry_price", "exit_price", "size", "margin_usd", "notional",
    "risk_dollars", "initial_stop", "final_stop", "final_r",
    "gross_pnl", "fees", "net_pnl", "exit_reason", "regime", "trend_at_entry",
    "mfe_r", "mae_r", "stage", "breakeven_activated", "trailing_activated",
    "balance_after", "leverage", "fee_rate",
]

_NUM = {"entry_price", "exit_price", "size", "margin_usd", "notional",
        "risk_dollars", "initial_stop", "final_stop", "final_r",
        "gross_pnl", "fees", "net_pnl", "mfe_r", "mae_r", "stage",
        "breakeven_activated", "trailing_activated", "balance_after",
        "leverage", "fee_rate", "duration_min"}


class Database:
    def __init__(self, path: str = DB_PATH):
        self.path = path
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.lock = threading.Lock()
        cols = ",\n".join(f"{c} {'REAL' if c in _NUM else 'TEXT'}" for c in TRADE_COLS)
        with self.lock:
            self.conn.execute(
                f"CREATE TABLE IF NOT EXISTS trades "
                f"(id INTEGER PRIMARY KEY AUTOINCREMENT,\n{cols})")
            self.conn.commit()

    def write_trade(self, t: dict):
        with self.lock:
            placeholders = ",".join("?" for _ in TRADE_COLS)
            self.conn.execute(
                f"INSERT INTO trades ({','.join(TRADE_COLS)}) VALUES ({placeholders})",
                [t.get(c) for c in TRADE_COLS])
            self.conn.commit()

    def load_trades(self, bot_name: str) -> "list[dict]":
        with self.lock:
            cur = self.conn.execute(
                "SELECT net_pnl FROM trades WHERE bot_name=?", (bot_name,))
            return [{"net_pnl": r[0]} for r in cur.fetchall()]


class CSVLogger:
    def __init__(self, path: str = CSV_PATH):
        self.path = path
        if not os.path.isfile(path):
            with open(path, "w", newline="") as fh:
                csv.writer(fh).writerow(TRADE_COLS)

    def write(self, t: dict):
        with open(self.path, "a", newline="") as fh:
            csv.writer(fh).writerow([t.get(c) for c in TRADE_COLS])


# ══════════════════════════════════════════════════════════════════
# PAPER ACCOUNT  — one per lane
# ══════════════════════════════════════════════════════════════════

class PaperAccount:
    def __init__(self, cfg: dict, db: "Optional[Database]" = None,
                 csv_log: "Optional[CSVLogger]" = None):
        self.cfg = cfg
        self.name = cfg["name"]
        self.label = cfg["label"]
        self.db = db
        self.csv = csv_log
        self.positions: "dict[str, PaperPosition]" = {}
        self.completed: "list[dict]" = []
        hist = db.load_trades(self.name) if db else []
        self.balance = STARTING_BALANCE + sum(t["net_pnl"] for t in hist)

    def daily_limit_hit(self) -> bool:
        return False  # daily-loss protection disabled for these lanes (dlp:False)

    def open(self, symbol: str, ep: float, sl: float, atr_pct: float,
             direction: str, regime: str, trend: str,
             trade_group_id: str = "", entry_signal_ts: str = ""):
        if symbol in self.positions:
            return None
        if len(self.positions) >= self.cfg.get("max_open_positions", MAX_OPEN_POSITIONS):
            return None
        alloc = self.cfg.get("allocation_pct", ALLOCATION_PCT)
        margin = margin_for(self.balance, alloc)          # CLOSED balance only
        size = compute_size(self.balance, alloc, ep, sl)
        if size <= 0:
            return None
        risk = stop_risk_dollars(direction, ep, sl, size)
        pos = PaperPosition(
            symbol=symbol, direction=direction,
            entry_time=datetime.now(timezone.utc), entry_price=ep,
            size=size, stop_loss=sl, initial_stop=sl, atr_pct=atr_pct,
            risk_dollars=risk, regime=regime, trend_at_entry=trend,
            margin_usd=margin, current_price=ep, best_price=ep, worst_price=ep,
            trade_group_id=trade_group_id, entry_signal_ts=entry_signal_ts,
        )
        self.positions[symbol] = pos
        return pos

    def graduate(self, symbol: str, ohlcv_5m: list):
        pos = self.positions.get(symbol)
        if not pos:
            return
        sh = [float(b[2]) for b in ohlcv_5m[-5:]] if len(ohlcv_5m) >= 5 else []
        sl = [float(b[3]) for b in ohlcv_5m[-5:]] if len(ohlcv_5m) >= 5 else []
        ns, nstage, be, trail = graduate_winner(
            direction=pos.direction, entry_price=pos.entry_price,
            current_stop=pos.stop_loss, unrealized_r=pos.unrealized_r(),
            breakeven_r=WG_BE_R, trailing_r=WG_TRAIL_R,
            stage=pos.stage, slow_highs=sh, slow_lows=sl)
        pos.stop_loss, pos.stage = ns, nstage
        pos.breakeven_act, pos.trailing_act = be, trail
        if self.cfg.get("ratchet"):
            pos.stop_loss = ratchet_stop(pos.direction, pos.entry_price,
                                         pos.stop_loss, pos.mfe_r, pos.initial_stop)

    def close(self, symbol: str, exit_px: float, reason: str):
        pos = self.positions.get(symbol)
        if not pos:
            return None
        now = datetime.now(timezone.utc)
        gross, fees, net = compute_pnl(pos.direction, pos.entry_price, exit_px, pos.size)
        final_r = net / pos.risk_dollars if pos.risk_dollars > 0 else 0.0
        self.balance += net
        trade = {
            "run_id": pos.run_id, "strategy_version": STRATEGY_VERSION,
            "trade_group_id": pos.trade_group_id, "entry_signal_ts": pos.entry_signal_ts,
            "bot_name": self.name, "bot_label": self.label,
            "symbol": symbol, "direction": pos.direction,
            "entry_time": pos.entry_time.isoformat(), "exit_time": now.isoformat(),
            "duration_min": round((now - pos.entry_time).total_seconds() / 60, 2),
            "entry_price": pos.entry_price, "exit_price": exit_px,
            "size": pos.size, "margin_usd": pos.margin_usd,
            "notional": round(position_notional(pos.size, pos.entry_price), 4),
            "risk_dollars": pos.risk_dollars,
            "initial_stop": pos.initial_stop, "final_stop": pos.stop_loss,
            "final_r": round(final_r, 3),
            "gross_pnl": gross, "fees": fees, "net_pnl": net,
            "exit_reason": reason, "regime": pos.regime, "trend_at_entry": pos.trend_at_entry,
            "mfe_r": round(pos.mfe_r, 3), "mae_r": round(pos.mae_r, 3), "stage": pos.stage,
            "breakeven_activated": int(pos.breakeven_act),
            "trailing_activated": int(pos.trailing_act),
            "balance_after": round(self.balance, 4),
            "leverage": LEVERAGE, "fee_rate": TAKER_FEE_PCT,
        }
        if self.db:
            self.db.write_trade(trade)
        if self.csv:
            self.csv.write(trade)
        self.completed.append(trade)
        del self.positions[symbol]
        return trade


# ══════════════════════════════════════════════════════════════════
# ENTRY / EXIT PROCESSING   (regime is LOG-ONLY — never a veto)
# ══════════════════════════════════════════════════════════════════
# TREND_GATE_MODE controls how the 1H trend gate treats entries:
#   "strict"   -> only enter when 1H trend matches the lane (up=long, down=short)
#                 (the promising v4/v5 behavior; shorts wait for a downtrend)
#   "neutral"  -> enter when trend matches OR is neutral
#   "momentum" -> ignore the trend gate; enter on any signal (shorts fire even
#                 in an uptrend). The gate is only LOGGED, never blocks.
# DATA-COLLECTION DEFAULT = "momentum": take every signal both directions
# (longs AND shorts) in any market, like the original churny runs. Switch to
# "strict" for the trend-gated variant.
TREND_GATE_MODE = "momentum"


def _append_jsonl(fname: str, rec: dict):
    try:
        with open(fname, "a") as fh:
            fh.write(json.dumps(rec) + "\n")
    except Exception:
        pass


def _trade_group_id(symbol: str, direction: str, sig: dict) -> str:
    ts = str(sig.get("candle_ts") or "")
    raw = f"{RUN_ID}|{symbol}|{direction}|{ts}"
    return raw + "|" + hashlib.sha256(raw.encode()).hexdigest()[:12]


def _gate_allows(trend: str, want: str) -> bool:
    if TREND_GATE_MODE == "momentum":
        return True
    if TREND_GATE_MODE == "neutral":
        return trend in (want, "neutral")
    return trend == want


def process_symbol(acct: PaperAccount, symbol: str, sig: dict, regime: str,
                   lock: "Optional[threading.Lock]" = None):
    price = sig["price"]
    high = sig.get("high_1m", price)
    low = sig.get("low_1m", price)
    vr = sig.get("vol_ratio", 1.0)
    ohlcv_5m = sig.get("ohlcv_5m", [])
    direction = acct.cfg["direction"]

    if lock:
        lock.acquire()
    try:
        # ---- manage an open position ----
        if symbol in acct.positions:
            pos = acct.positions[symbol]
            pos.current_price = sig.get("current_price", price)
            pos.bars_held += 1
            pos.update_excursion(high, low)
            acct.graduate(symbol, ohlcv_5m)
            reason = check_exits(
                direction=pos.direction, high=high, low=low, close=price,
                stop_loss=pos.stop_loss, stop_moved_to_be=pos.breakeven_act,
                trailing_active=pos.trailing_act, regime=regime,
                slope_fast=sig.get("slope_fast", 0.0), vol_ratio_val=vr,
                bars_held=pos.bars_held, daily_limit_hit=acct.daily_limit_hit())
            if reason is not None:
                stop_type = any(x in reason for x in ("STOP_LOSS", "TRAILING", "BREAK_EVEN"))
                exit_px = pos.stop_loss if stop_type else price
                return acct.close(symbol, exit_px, reason)
            return None

        # ---- evaluate an entry (NO regime veto) ----
        if len(acct.positions) >= acct.cfg.get("max_open_positions", MAX_OPEN_POSITIONS):
            return None
        trend = sig.get("trend_1h", "neutral")
        want = "up" if direction == "long" else "down"
        fired = sig.get("long_signal") if direction == "long" else sig.get("short_signal")
        if not fired:
            return None
        if not _gate_allows(trend, want):
            _append_jsonl("blocked_signals.jsonl", {
                "ts": datetime.now(timezone.utc).isoformat(), "lane": acct.name,
                "symbol": symbol, "direction": direction, "trend_1h": trend,
                "regime": regime, "reason": "trend_gate", "mode": TREND_GATE_MODE})
            return None
        atr_pct = sig.get("atr_pct", 0.5)
        if direction == "short":
            ep, sl = entry_short(price, atr_pct)
        else:
            ep, sl = entry_long(price, atr_pct)
        return acct.open(symbol, ep, sl, atr_pct, direction, regime, trend,
                         _trade_group_id(symbol, direction, sig),
                         str(sig.get("candle_ts") or ""))
    finally:
        if lock:
            lock.release()


# ══════════════════════════════════════════════════════════════════
# MARKET FEED
# ══════════════════════════════════════════════════════════════════

class MarketFeed:
    MAX_RETRIES = 4

    def __init__(self):
        self.exchange = self._connect()
        self._4h_cache: list = []
        self._4h_ts = 0.0
        self._1h_cache: "dict[str, list]" = {}
        self._1h_ts: "dict[str, float]" = {}
        self._last_candle: "dict[str, int]" = {}

    def _connect(self):
        for name in ["okx", "kucoin", "gateio", "binance"]:
            try:
                ex = getattr(ccxt, name)({"enableRateLimit": True})
                if ex.fetch_ohlcv("BTC/USDT", "1h", limit=3):
                    print(f"  {Fore.GREEN}Connected: {name}{Style.RESET_ALL}")
                    return ex
            except Exception:
                pass
        raise ConnectionError("No exchange reachable.")

    def _fetch(self, symbol, tf, limit=62):
        for attempt in range(self.MAX_RETRIES):
            try:
                return self.exchange.fetch_ohlcv(symbol, tf, limit=limit)
            except ccxt.RateLimitExceeded:
                time.sleep(min(2 ** attempt, 30))
            except Exception:
                time.sleep(2)
        return None

    def regime(self) -> str:
        now = time.time()
        if now - self._4h_ts > 14400:
            bars = self._fetch("BTC/USDT", "4h", limit=100)
            if bars and len(bars) >= 2:
                self._4h_cache = bars[:-1]
                self._4h_ts = now
        return classify_regime_scalar(self._4h_cache)

    def trend(self, symbol) -> str:
        now = time.time()
        if now - self._1h_ts.get(symbol, 0) > 3600:
            bars = self._fetch(symbol, "1h", limit=260)
            if bars and len(bars) >= 205:
                self._1h_cache[symbol] = bars[:-1]
                self._1h_ts[symbol] = now
        return trend_gate_scalar(self._1h_cache.get(symbol, []))

    def ticker(self, symbol):
        try:
            tk = self.exchange.fetch_ticker(symbol)
        except Exception:
            return None
        if not isinstance(tk, dict):
            return None
        for val in (tk.get("last"), tk.get("close")):
            if val:
                try:
                    return float(val)
                except Exception:
                    pass
        bid, ask = tk.get("bid"), tk.get("ask")
        if bid and ask:
            return (float(bid) + float(ask)) / 2.0
        return None

    def signals(self, symbol):
        ohlcv_1m = self._fetch(symbol, "1m", limit=62)
        time.sleep(0.15)
        ohlcv_5m = self._fetch(symbol, "5m", limit=62)
        if not ohlcv_1m or not ohlcv_5m or len(ohlcv_1m) < 20:
            return None
        last_closed = ohlcv_1m[-2][0]
        if self._last_candle.get(symbol) == last_closed:
            return None
        self._last_candle[symbol] = last_closed
        sig = compute_signals_scalar(ohlcv_1m[:-1], ohlcv_5m[:-1], fast_tf="1m")
        if not sig.get("valid"):
            return None
        sig["current_price"] = float(ohlcv_1m[-1][4])
        sig["high_1m"] = float(ohlcv_1m[-2][2])
        sig["low_1m"] = float(ohlcv_1m[-2][3])
        sig["ohlcv_5m"] = ohlcv_5m
        sig["trend_1h"] = self.trend(symbol)
        return sig


# ══════════════════════════════════════════════════════════════════
# FAST STOP WATCHER  (ticker-based, faster than the entry loop)
# ══════════════════════════════════════════════════════════════════

def fast_exit_watcher(feed, accounts, lock, stop_flag):
    while not stop_flag.get("stop"):
        for acct in accounts.values():
            for symbol in list(acct.positions.keys()):
                price = feed.ticker(symbol)
                if price is None:
                    continue
                with lock:
                    pos = acct.positions.get(symbol)
                    if not pos:
                        continue
                    breached = ((pos.direction == "short" and price >= pos.stop_loss) or
                                (pos.direction == "long" and price <= pos.stop_loss))
                    if breached:
                        reason = ("TRAILING_SLOW_TF" if pos.trailing_act else
                                  "BREAK_EVEN_GUARD" if pos.breakeven_act else "STOP_LOSS")
                        acct.close(symbol, pos.stop_loss, reason)
                        _append_jsonl("fast_exit_watcher.jsonl", {
                            "ts": datetime.now(timezone.utc).isoformat(),
                            "lane": acct.name, "symbol": symbol, "price": price,
                            "stop": pos.stop_loss, "reason": reason})
        time.sleep(FAST_WATCH_SECS)


# ══════════════════════════════════════════════════════════════════
# DASHBOARD + MAIN
# ══════════════════════════════════════════════════════════════════

def print_dashboard(accounts, regime):
    print("\n" + "=" * 74)
    print(f"  RECOVERY paper trader | regime(log-only): {regime} | gate: {TREND_GATE_MODE} | "
          f"{datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')} UTC")
    print("=" * 74)
    for acct in accounts.values():
        closed = acct.completed
        n = len(closed)
        net = sum(t["net_pnl"] for t in closed)
        wins = sum(1 for t in closed if t["net_pnl"] > 0)
        wr = (wins / n * 100) if n else 0.0
        avg_r = (sum(t["final_r"] for t in closed) / n) if n else 0.0
        print(f"  {acct.label:<14} bal=${acct.balance:>9,.2f}  open={len(acct.positions)}  "
              f"closed={n:>4}  win%={wr:>5.1f}  avgR={avg_r:>+5.2f}  net=${net:>+8.2f}")
    print("=" * 74)


def run_config_dump():
    cfg = {"run_id": RUN_ID, "strategy_version": STRATEGY_VERSION,
           "symbols": SYMBOLS, "bots": BOTS, "starting_balance": STARTING_BALANCE,
           "allocation_pct": ALLOCATION_PCT, "leverage": LEVERAGE,
           "trend_gate_mode": TREND_GATE_MODE,
           "wg_be_r": WG_BE_R, "wg_trail_r": WG_TRAIL_R,
           "loop_interval_sec": LOOP_INTERVAL_SEC, "fast_watch_secs": FAST_WATCH_SECS}
    with open(f"run_config_{RUN_ID}.json", "w") as fh:
        json.dump(cfg, fh, indent=2)


def main():
    print(f"\n  {Fore.CYAN}RECOVERY momentum paper trader{Style.RESET_ALL}  "
          f"({len(BOTS)} lanes, balance-based sizing, no pause veto, gate={TREND_GATE_MODE})\n")
    db = Database(DB_PATH)
    csv_log = CSVLogger(CSV_PATH)
    accounts = {b["name"]: PaperAccount(b, db, csv_log) for b in BOTS}
    feed = MarketFeed()
    run_config_dump()

    lock = threading.Lock()
    stop_flag = {"stop": False}
    watcher = threading.Thread(target=fast_exit_watcher,
                               args=(feed, accounts, lock, stop_flag), daemon=True)
    watcher.start()
    print(f"  Fast stop watcher every {FAST_WATCH_SECS}s; entries scan every {LOOP_INTERVAL_SEC}s\n")

    last_dash = 0.0
    try:
        while True:
            regime = feed.regime()  # log-only context
            for symbol in SYMBOLS:
                sig = feed.signals(symbol)
                if not sig:
                    continue
                for acct in accounts.values():
                    process_symbol(acct, symbol, sig, regime, lock)
            if time.time() - last_dash > DASHBOARD_SECS:
                print_dashboard(accounts, regime)
                last_dash = time.time()
            time.sleep(LOOP_INTERVAL_SEC)
    except KeyboardInterrupt:
        stop_flag["stop"] = True
        print(f"\n  {Fore.YELLOW}Stopped. Trades saved to {DB_PATH} / {CSV_PATH}{Style.RESET_ALL}")


if __name__ == "__main__":
    main()
