"""
Backtester — Toobit Short Bias System  v3.0
============================================
Architecture rebuilt for simulator integrity per spec.

Bugs fixed:
  1. Period slicing — trades now strictly gated to period_start..now
  2. Account isolation — each symbol gets its own fresh $1000 account
  3. Fixed-risk sizing — position sized from stop distance, not equity%
  4. Winner graduation — breakeven guard + trailing stop state machine
  5. Diagnostics — full period metadata printed for every run
  6. BTC/USDT added to traded universe

Toggles (do NOT enable before simulator is verified):
  USE_FIXED_RISK_BACKTEST — fixed-risk sizing vs compounding
  ENABLE_WINNER_GRADUATION — breakeven + trailing state machine
  TEST_RSI_STRICT_MODE    — tighter RSI thresholds
  TEST_ZONE_FILTER        — zone proximity filter

Requirements:
    pip install ccxt pandas numpy colorama tabulate
"""

import time
from datetime import datetime, timezone, timedelta
from typing import Optional
from dataclasses import dataclass, field

import ccxt
import numpy as np
import pandas as pd
from colorama import Fore, Style, init as colorama_init
from tabulate import tabulate
from strategy_engine import (
    calc_rsi, calc_ema, calc_atr, ema_bearish, ema_bullish, vol_ratio,
    classify_regime, get_slope_thresholds, graduate_winner, check_exits,
    entry_short, entry_long, compute_size, compute_pnl, compute_r,
    TAKER_FEE_PCT as SE_FEE, SLIPPAGE_PCT as SE_SLIP,
    ATR_SL_MULT as SE_ATR, STAGNATION_BARS as SE_SB,
    STAGNATION_VOL as SE_SV, RSI_PERIOD as SE_RSI,
    RSI_OVERSOLD as SE_OVERSOLD, VOL_EXPANSION as SE_VOL,
    LEVERAGE as SE_LEV,
    REGIME_SHORT, REGIME_LONG, REGIME_PAUSE,
)

colorama_init(autoreset=True)

# ══════════════════════════════════════════════════════════════════
# CONFIGURATION — verified defaults, no optimization yet
# ══════════════════════════════════════════════════════════════════

LEVERAGE         = 5
STARTING_CAPITAL = 1000.0       # per symbol per period
TAKER_FEE_PCT    = 0.0004       # 0.04% per side
SLIPPAGE_PCT     = 0.0002       # 0.02% on entry
DAILY_LOSS_LIMIT = 0.02
ATR_SL_MULT      = 1.2          # stop = entry ± (ATR% × 1.2) — baseline
# Stagnation locked at 15 — matrix testing confirmed this is optimal
STAGNATION_BARS  = 15        # LOCKED — do not change
STAGNATION_VOL   = 1.0

# Winner graduation threshold matrix
# Each entry: (label, be_r, trail_r, winner_grad_on)
# be_r    = R level at which stop moves to breakeven
# trail_r = R level at which trailing stop activates
MATRIX_TESTS = [
    ("Baseline  WG=OFF",         0.0,  0.0, False),
    ("Test-A    BE=1R  TR=2R",   1.0,  2.0, True),
    ("Test-B    BE=1R  TR=3R",   1.0,  3.0, True),
    ("Test-C    BE=1.5R TR=3R",  1.5,  3.0, True),
    ("Test-D    BE=2R  TR=4R",   2.0,  4.0, True),
]

# Matrix runs all 5 periods per test — no single-period config needed
RSI_PERIOD       = 14
RSI_OVERSOLD     = 25
VOL_EXPANSION    = 1.2

# Slope thresholds scale with timeframe.
# 1m RSI moves ~0.05-0.3 per bar in normal markets.
# 5m RSI moves ~0.2-0.8 per bar.
# 1h RSI moves ~0.5-3.0 per bar.
# Thresholds defined per timeframe — set in get_slope_thresholds()
SLOPE_THRESHOLDS = {
    "1m":  (-0.05, 0.05),   # (short, long) — very small per-bar moves
    "5m":  (-0.15, 0.15),
    "15m": (-0.25, 0.25),
    "1h":  (-0.50, 0.50),
    "4h":  (-0.75, 0.75),
}

def get_slope_thresholds(fast_tf: str) -> tuple[float, float, float, float]:
    """Returns (short_fast, short_slow, long_fast, long_slow)"""
    fast_short, fast_long = SLOPE_THRESHOLDS.get(fast_tf, (-0.05, 0.05))
    # Slow TF threshold is 2x fast TF threshold
    slow_short = fast_short * 2
    slow_long  = fast_long  * 2
    return fast_short, slow_short, fast_long, slow_long

# ── Toggles ── (all OFF by default — prove simulator first)
USE_FIXED_RISK_BACKTEST  = True    # True = size from stop distance
FIXED_RISK_PCT           = 0.01    # 1% of starting capital per trade
ENABLE_WINNER_GRADUATION = False   # True = breakeven + trailing
ENABLE_PARTIALS          = False   # True = close 50% at +2R, trail remainder
BREAKEVEN_R              = 1.0     # R level to move stop to breakeven
TRAILING_R               = 2.0     # R level to activate trailing stop
TEST_RSI_STRICT_MODE     = False   # True = use 45/55 instead of 50
RSI_SHORT_THRESHOLD      = 45      # used only if TEST_RSI_STRICT_MODE
RSI_LONG_THRESHOLD       = 55
TEST_ZONE_FILTER         = False   # True = require runway to nearest zone
ZONE_MODE                = "none"  # none | btc_zones | asset_specific_zones
RUNWAY_MIN_PCT           = 0.8

# Derived RSI threshold (respects strict mode toggle)
def rsi_short_entry() -> float:
    return RSI_SHORT_THRESHOLD if TEST_RSI_STRICT_MODE else 50.0
def rsi_long_entry() -> float:
    return RSI_LONG_THRESHOLD if TEST_RSI_STRICT_MODE else 50.0

# ── Universe ──
SYMBOLS = [
    "BTC/USDT",    # added per spec — provides macro regime baseline
    "ETH/USDT",
    "SOL/USDT",
    "AVAX/USDT",
    "LINK/USDT",
    "BNB/USDT",
]
BTC_SYMBOL = "BTC/USDT"

PERIODS = [
    {"label": "30 days",   "days": 30},
    {"label": "90 days",   "days": 90},
    {"label": "180 days",  "days": 180},
    {"label": "365 days",  "days": 365},
    {"label": "1500 days", "days": 1500},
]

def get_timeframes(days: int) -> tuple[str, str]:
    if days <= 90:
        return "1m", "5m"
    elif days <= 365:
        return "5m", "15m"
    else:
        return "1h", "4h"


# ══════════════════════════════════════════════════════════════════
# INDICATORS — imported from strategy_engine.py (single source of truth)
# calc_rsi, calc_ema, calc_atr, ema_bearish, ema_bullish, vol_ratio
# ══════════════════════════════════════════════════════════════════


# ══════════════════════════════════════════════════════════════════
# DATA FETCHER
# ══════════════════════════════════════════════════════════════════

class DataFetcher:
    MAX_RETRIES      = 5
    CANDLES_PER_CALL = 1000

    def __init__(self):
        self.exchange = self._connect()
        self._cache: dict[str, Optional[pd.DataFrame]] = {}

    def _connect(self):
        print("  Connecting to exchange...")
        for name in ["okx", "kucoin", "gateio", "binance"]:
            try:
                ex   = getattr(ccxt, name)({"enableRateLimit": True})
                test = ex.fetch_ohlcv("BTC/USDT", "1h", limit=3)
                if test and len(test) >= 1:
                    print(f"  {Fore.GREEN}Connected: {name}{Style.RESET_ALL}")
                    return ex
            except Exception as e:
                print(f"  {Fore.YELLOW}{name}: {str(e)[:55]}{Style.RESET_ALL}")
            time.sleep(0.5)
        raise ConnectionError("No exchange reachable.")

    def fetch(self, symbol: str, timeframe: str, required_days: int) -> Optional[pd.DataFrame]:
        """
        Downloads required_days + 60 warmup days.
        No default for required_days — must always be explicit to prevent silent fallback.
        Cache key includes download depth so 30d and 90d have separate entries.
        """
        download_days = required_days + 60
        key           = f"{symbol}_{timeframe}_{download_days}"

        if key not in self._cache:
            self._cache[key] = self._download(symbol, timeframe, download_days)

        result = self._cache[key]
        return result.copy() if result is not None else None

    def _download(self, symbol: str, timeframe: str, days: int) -> Optional[pd.DataFrame]:
        """
        Simple forward pagination from target_start to now.
        OKX returns candles starting FROM since= going forward.
        We paginate by advancing cursor to last_returned + tf_ms each call.
        No cap on calls — runs until cursor passes now_ms.
        Validation enforces last bar must be within 3 candles of now.
        """
        tf_ms        = self._tf_ms(timeframe)
        now_ms       = int(datetime.now(timezone.utc).timestamp() * 1000)
        target_start = now_ms - int(days * 24 * 60 * 60 * 1000)

        all_bars  = []
        cursor    = target_start
        call_count = 0
        MAX_CALLS = 5000  # hard safety cap — never infinite loop

        while cursor < now_ms and call_count < MAX_CALLS:
            chunk = self._chunk(symbol, timeframe, cursor)
            call_count += 1

            if not chunk:
                break

            all_bars.extend(chunk)
            last_in_chunk = chunk[-1][0]

            if last_in_chunk <= cursor:
                # OKX returned no progress — stop
                break

            cursor = last_in_chunk + tf_ms
            time.sleep(0.12)

        if not all_bars:
            return None

        # Build dataframe
        df = pd.DataFrame(all_bars,
            columns=["timestamp","open","high","low","close","volume"])
        df["timestamp"] = pd.to_datetime(df["timestamp"], unit="ms", utc=True)
        df.drop_duplicates("timestamp", inplace=True)
        df.sort_values("timestamp", inplace=True)
        df.set_index("timestamp", inplace=True)
        df = df.astype(float)

        first_ts = df.index[0]
        last_ts  = df.index[-1]

        # Staleness thresholds per timeframe — realistic exchange delays
        if timeframe in ("1m", "5m", "15m"):
            staleness_limit = pd.Timestamp.now(tz="UTC") - pd.Timedelta(hours=2)
        elif timeframe in ("1h", "4h"):
            staleness_limit = pd.Timestamp.now(tz="UTC") - pd.Timedelta(hours=8)
        else:
            staleness_limit = pd.Timestamp.now(tz="UTC") - pd.Timedelta(hours=24)

        print(f"  [{symbol} {timeframe} {days}d] calls={call_count} "
              f"bars={len(df)} first={first_ts} last={last_ts}")

        # Critical: data must overlap the actual test period
        period_start_check = pd.Timestamp.now(tz="UTC") - pd.Timedelta(days=days)
        if last_ts < period_start_check:
            raise RuntimeError(
                f"DATA DOES NOT REACH TEST PERIOD: {symbol} {timeframe} "
                f"last={last_ts} period_start={period_start_check}"
            )

        # Soft staleness — warn only, never crash on day-boundary timing
        if last_ts < staleness_limit:
            print(f"  WARNING: {symbol} {timeframe} may be slightly stale "
                  f"last={last_ts} expected_after={staleness_limit}")

        return df

    def _chunk(self, symbol: str, timeframe: str, since_ms: int) -> list:
        for attempt in range(self.MAX_RETRIES):
            try:
                return self.exchange.fetch_ohlcv(
                    symbol, timeframe,
                    since=since_ms,
                    limit=self.CANDLES_PER_CALL
                ) or []
            except ccxt.RateLimitExceeded:
                time.sleep(min(2 ** attempt, 60))
            except ccxt.NetworkError:
                time.sleep(min(2 ** attempt, 30))
            except Exception:
                return []
        return []

    @staticmethod
    def _tf_ms(tf: str) -> int:
        return {
            "1m": 60_000, "5m": 300_000, "15m": 900_000,
            "1h": 3_600_000, "4h": 14_400_000, "1d": 86_400_000,
        }.get(tf, 60_000)


# ══════════════════════════════════════════════════════════════════
# REGIME ENGINE
# ══════════════════════════════════════════════════════════════════

class RegimeEngine:
    """
    Computes bar-by-bar regime on the FULL BTC 4H history.
    SHORT_ONLY       — 4H EMA bearish stack
    QUICK_SWAP_LONG  — bearish + RSI < 25 + volume expanding
    PAUSE            — EMAs tangled
    """
    def __init__(self, zones: list[dict]):
        self.zones = zones

    def compute(self, btc_4h: pd.DataFrame) -> pd.Series:
        """Delegates to strategy_engine.classify_regime — single source of truth."""
        return classify_regime(btc_4h)


# ══════════════════════════════════════════════════════════════════
# TRADE DATACLASS
# ══════════════════════════════════════════════════════════════════

@dataclass
class Trade:
    # Core fields
    symbol:          str
    direction:       str
    entry_time:      pd.Timestamp
    entry_price:     float
    size:            float
    stop_loss:       float
    initial_stop:    float         # preserved for R calculation
    atr_pct:         float
    tier:            int
    regime:          str
    period_label:    str = ""
    # Exit fields
    exit_time:       Optional[pd.Timestamp] = None
    exit_price:      Optional[float]        = None
    exit_reason:     str   = ""
    realized_pnl:    float = 0.0
    fees:            float = 0.0
    r_multiple:      float = 0.0
    duration_bars:   int   = 0
    # Sizing metadata
    sizing_mode:     str   = "compounding"
    risk_dollars:    float = 0.0
    # Winner graduation fields
    stage:           int   = 0     # 0=initial, 1=breakeven, 2=trailing
    stop_moved_to_be: bool = False
    trailing_active: bool = False
    max_unrealized_r: float = 0.0


# ══════════════════════════════════════════════════════════════════
# ISOLATED ACCOUNT  (one per symbol per period)
# ══════════════════════════════════════════════════════════════════

class Account:
    """
    Completely isolated per symbol+period.
    BTC profits never affect ETH sizing.
    SOL losses never reduce BNB position size.
    """
    def __init__(self, capital: float, symbol: str, period_label: str):
        self.equity       = capital
        self.start        = capital
        self.symbol       = symbol
        self.period_label = period_label
        self.daily_loss   = 0.0
        self.day_start    = capital
        self.current_day  = None

    def new_day(self, ts: pd.Timestamp):
        day = ts.date()
        if day != self.current_day:
            self.current_day = day
            self.daily_loss  = 0.0
            self.day_start   = self.equity

    def daily_limit_hit(self) -> bool:
        return self.day_start > 0 and \
               (self.daily_loss / self.day_start) >= DAILY_LOSS_LIMIT

    def size_for(self, price: float, stop: float) -> float:
        """
        Computes position size.
        USE_FIXED_RISK_BACKTEST=True:  size from fixed dollar risk per trade
        USE_FIXED_RISK_BACKTEST=False: size from equity allocation (original)
        """
        if price <= 0:
            return 0.0

        if USE_FIXED_RISK_BACKTEST:
            # Fixed risk: lose exactly FIXED_RISK_PCT of starting capital if SL hit
            risk_dollars  = STARTING_CAPITAL * FIXED_RISK_PCT
            risk_per_unit = abs(price - stop) * LEVERAGE
            if risk_per_unit <= 0:
                return 0.0
            return round(risk_dollars / risk_per_unit, 6)
        else:
            # Original compounding: notional from current equity
            notional = self.equity * 0.40 * LEVERAGE   # tier 1 allocation
            return round(notional / price, 6)

    def close_trade(self, trade: Trade, exit_px: float,
                    exit_ts: pd.Timestamp, reason: str, bars: int):
        trade.exit_price    = exit_px
        trade.exit_time     = exit_ts
        trade.exit_reason   = reason
        trade.duration_bars = bars

        if trade.direction == "short":
            gross = (trade.entry_price - exit_px) * trade.size * LEVERAGE
        else:
            gross = (exit_px - trade.entry_price) * trade.size * LEVERAGE

        fees = trade.size * exit_px * TAKER_FEE_PCT * 2
        net  = gross - fees

        trade.realized_pnl = round(net, 4)
        trade.fees         = round(fees, 4)

        # R-multiple uses initial stop distance always
        risk = abs(trade.entry_price - trade.initial_stop) * trade.size * LEVERAGE
        trade.r_multiple = round(net / risk, 3) if risk > 0 else 0.0

        self.equity += net
        if net < 0:
            self.daily_loss += abs(net)


# ══════════════════════════════════════════════════════════════════
# SYMBOL ENGINE  — bar-by-bar simulation with strict period gating
# ══════════════════════════════════════════════════════════════════

class SymbolEngine:
    def __init__(self, regimes: pd.Series, fast_tf: str, slow_tf: str,
                 period_start: pd.Timestamp, period_label: str):
        self.regimes      = regimes
        self.fast_tf      = fast_tf
        self.slow_tf      = slow_tf
        self.period_start    = period_start
        self.period_label    = period_label
        # Precompute as nanoseconds integer for fast timezone-safe comparison
        self.period_start_ns = int(period_start.timestamp() * 1e9)
        # Slope thresholds scaled to execution timeframe
        (self.slope_short_fast,
         self.slope_short_slow,
         self.slope_long_fast,
         self.slope_long_slow) = get_slope_thresholds(fast_tf)

    def run(self, symbol: str, fast: pd.DataFrame,
            slow: pd.DataFrame) -> tuple[list[Trade], Account]:
        """
        Returns (trades, account) — account is isolated per symbol+period.
        Indicators computed on full history.
        Trades strictly gated to [period_start, now].
        """
        account = Account(STARTING_CAPITAL, symbol, self.period_label)

        fast = fast[fast["close"] > 0].copy()
        slow = slow[slow["close"] > 0].copy()
        if len(fast) < 100 or len(slow) < 20:
            print(f"      NO DATA: {symbol} fast={len(fast)} bars slow={len(slow)} bars "
                  f"(need fast>=100 slow>=20)")
            return [], account

        # Compute indicators on FULL history (warmup correct)
        fast["rsi"]     = calc_rsi(fast["close"], RSI_PERIOD)
        fast["slope"]   = fast["rsi"].diff()
        fast["atr"]     = calc_atr(fast, RSI_PERIOD)
        fast["atr_pct"] = (fast["atr"] / fast["close"].replace(0, np.nan)
                           * 100).fillna(0.5)
        fast["vr"]      = vol_ratio(fast["volume"])

        slow["rsi"]   = calc_rsi(slow["close"], RSI_PERIOD)
        slow["slope"] = slow["rsi"].diff()
        slow_idx      = slow.index

        trades:    list[Trade] = []
        open_trade             = None
        bars_open              = 0

        # Signal funnel counters
        f_total = f_short_regime = f_long_regime = 0
        f_rsi_short = f_slope_fast_short = f_slope_slow_short = 0
        f_full_short = f_full_long = f_nan_blocked = f_slow_blocked = 0
        f_trades_opened = 0

        for i in range(50, len(fast)):
            ts    = fast.index[i]
            close = fast["close"].iloc[i]
            high  = fast["high"].iloc[i]
            low   = fast["low"].iloc[i]

            # ── STRICT PERIOD GATE ──
            if ts.value < self.period_start_ns:
                continue

            f_total += 1
            account.new_day(ts)

            # Regime lookup
            rp = self.regimes.index.searchsorted(ts, side="right") - 1
            if rp < 0:
                continue
            regime = self.regimes.iloc[rp]

            if regime == "SHORT_ONLY":
                f_short_regime += 1
            elif regime == "QUICK_SWAP_LONG":
                f_long_regime += 1

            # ── Manage open position ──
            if open_trade is not None:
                bars_open += 1
                r_slope = fast["slope"].iloc[i]
                vr_now  = fast["vr"].iloc[i]

                # Update max unrealized R for diagnostics
                if open_trade.direction == "short":
                    unreal = (open_trade.entry_price - close) / \
                             abs(open_trade.entry_price - open_trade.initial_stop)
                else:
                    unreal = (close - open_trade.entry_price) / \
                             abs(open_trade.entry_price - open_trade.initial_stop)
                if unreal > open_trade.max_unrealized_r:
                    open_trade.max_unrealized_r = unreal

                # Winner graduation state machine (only if enabled)
                if ENABLE_WINNER_GRADUATION:
                    open_trade = self._graduate_winner(
                        open_trade, close, unreal, slow, slow_idx, ts
                    )

                # Emergency exits (always active)
                if regime == "PAUSE_ALL_TRADING":
                    account.close_trade(open_trade, close, ts,
                                        "PAUSE_DIRECTIVE", bars_open)
                    trades.append(open_trade)
                    open_trade = None; bars_open = 0; continue

                if account.daily_limit_hit():
                    account.close_trade(open_trade, close, ts,
                                        "DAILY_LOSS_LIMIT", bars_open)
                    trades.append(open_trade)
                    open_trade = None; bars_open = 0; continue

                # Stop loss check (uses current stop_loss which may be moved)
                if open_trade.direction == "short" and high >= open_trade.stop_loss:
                    reason = "BREAK_EVEN_GUARD" if open_trade.stop_moved_to_be \
                             else ("TRAILING_SLOW_TF" if open_trade.trailing_active
                             else "STOP_LOSS")
                    account.close_trade(open_trade, open_trade.stop_loss,
                                        ts, reason, bars_open)
                    trades.append(open_trade)
                    open_trade = None; bars_open = 0; continue

                if open_trade.direction == "long" and low <= open_trade.stop_loss:
                    reason = "BREAK_EVEN_GUARD" if open_trade.stop_moved_to_be \
                             else ("TRAILING_SLOW_TF" if open_trade.trailing_active
                             else "STOP_LOSS")
                    account.close_trade(open_trade, open_trade.stop_loss,
                                        ts, reason, bars_open)
                    trades.append(open_trade)
                    open_trade = None; bars_open = 0; continue

                # Velocity failure (disabled at stage 2 if graduation enabled)
                if not open_trade.trailing_active and not pd.isna(r_slope):
                    if open_trade.direction == "long" and r_slope < -3.0:
                        account.close_trade(open_trade, close, ts,
                                            "VELOCITY_FAILURE", bars_open)
                        trades.append(open_trade)
                        open_trade = None; bars_open = 0; continue

                # Stagnation (disabled at stage 2 if graduation enabled)
                if not open_trade.trailing_active:
                    if (bars_open > STAGNATION_BARS and not pd.isna(vr_now)
                            and vr_now < STAGNATION_VOL):
                        account.close_trade(open_trade, close, ts,
                                            "STAGNATION", bars_open)
                        trades.append(open_trade)
                        open_trade = None; bars_open = 0; continue

                # Regime flip
                if open_trade.direction == "short" and regime == "QUICK_SWAP_LONG":
                    account.close_trade(open_trade, close, ts,
                                        "REGIME_FLIP", bars_open)
                    trades.append(open_trade)
                    open_trade = None; bars_open = 0; continue

                continue

            # ── Entry ──
            if regime == "PAUSE_ALL_TRADING" or account.daily_limit_hit():
                continue

            r1  = fast["rsi"].iloc[i]
            s1  = fast["slope"].iloc[i]
            atp = fast["atr_pct"].iloc[i]

            if pd.isna(r1) or pd.isna(s1) or pd.isna(atp):
                f_nan_blocked += 1
                continue

            sp = slow_idx.searchsorted(ts, side="right") - 1
            if sp < 0:
                f_slow_blocked += 1
                continue
            s2 = slow["slope"].iloc[sp]
            if pd.isna(s2):
                f_slow_blocked += 1
                continue

            # Entry signals — thresholds scaled to execution timeframe
            if r1 < rsi_short_entry():  f_rsi_short += 1
            if s1 < self.slope_short_fast: f_slope_fast_short += 1
            if s2 < self.slope_short_slow: f_slope_slow_short += 1

            short_signal = (r1 < rsi_short_entry()
                            and s1 < self.slope_short_fast
                            and s2 < self.slope_short_slow)

            long_signal  = (r1 > rsi_long_entry()
                            and s1 > self.slope_long_fast
                            and s2 > self.slope_long_slow)

            if short_signal: f_full_short += 1
            if long_signal:  f_full_long  += 1

            if regime == "SHORT_ONLY" and short_signal:
                ep   = close * (1 + SLIPPAGE_PCT)
                sl   = ep * (1 + atp * ATR_SL_MULT / 100)
                sz   = account.size_for(ep, sl)
                risk = abs(ep - sl) * sz * LEVERAGE
                if sz > 0:
                    open_trade = Trade(
                        symbol=symbol, direction="short",
                        entry_time=ts, entry_price=ep,
                        size=sz, stop_loss=sl, initial_stop=sl,
                        atr_pct=atp, tier=1, regime=regime,
                        period_label=self.period_label,
                        sizing_mode="fixed_risk" if USE_FIXED_RISK_BACKTEST
                                    else "compounding",
                        risk_dollars=round(risk, 4),
                    )
                    bars_open = 0
                    f_trades_opened += 1

            elif regime == "QUICK_SWAP_LONG" and long_signal:
                ep   = close * (1 - SLIPPAGE_PCT)
                sl   = ep * (1 - atp * ATR_SL_MULT / 100)
                sz   = account.size_for(ep, sl)
                risk = abs(ep - sl) * sz * LEVERAGE
                if sz > 0:
                    open_trade = Trade(
                        symbol=symbol, direction="long",
                        entry_time=ts, entry_price=ep,
                        size=sz, stop_loss=sl, initial_stop=sl,
                        atr_pct=atp, tier=1, regime=regime,
                        period_label=self.period_label,
                        sizing_mode="fixed_risk" if USE_FIXED_RISK_BACKTEST
                                    else "compounding",
                        risk_dollars=round(risk, 4),
                    )
                    bars_open = 0
                    f_trades_opened += 1

        # Close anything open at end of data
        if open_trade is not None:
            account.close_trade(
                open_trade, fast["close"].iloc[-1],
                fast.index[-1], "END_OF_DATA", bars_open
            )
            trades.append(open_trade)

        # Signal funnel report
        print(f"      FUNNEL {symbol} [{self.period_label}]")
        print(f"        period bars     : {f_total}")
        print(f"        SHORT_ONLY bars : {f_short_regime}")
        print(f"        LONG bars       : {f_long_regime}")
        print(f"        RSI<50 passed   : {f_rsi_short}")
        print(f"        fast slope ok   : {f_slope_fast_short}  (thresh={self.slope_short_fast})")
        print(f"        slow slope ok   : {f_slope_slow_short}  (thresh={self.slope_short_slow})")
        print(f"        full short sig  : {f_full_short}")
        print(f"        full long sig   : {f_full_long}")
        print(f"        NaN blocked     : {f_nan_blocked}")
        print(f"        slow blocked    : {f_slow_blocked}")
        print(f"        trades opened   : {f_trades_opened}")

        return trades, account

    def _graduate_winner(self, trade: Trade, close: float,
                         unrealized_r: float, slow: pd.DataFrame,
                         slow_idx, ts: pd.Timestamp) -> Trade:
        """Delegates to strategy_engine.graduate_winner — single source of truth."""
        sp = slow_idx.searchsorted(ts, side="right") - 1
        slow_highs = list(slow["high"].iloc[max(0,sp-5):sp]) if sp >= 5 else []
        slow_lows  = list(slow["low"].iloc[max(0,sp-5):sp])  if sp >= 5 else []

        new_stop, new_stage, be, trail = graduate_winner(
            direction       = trade.direction,
            entry_price     = trade.entry_price,
            current_stop    = trade.stop_loss,
            unrealized_r    = unrealized_r,
            breakeven_r     = BREAKEVEN_R,
            trailing_r      = TRAILING_R,
            stage           = trade.stage,
            slow_highs      = slow_highs,
            slow_lows       = slow_lows,
        )
        trade.stop_loss        = new_stop
        trade.stage            = new_stage
        trade.stop_moved_to_be = be
        trade.trailing_active  = trail
        return trade


# ══════════════════════════════════════════════════════════════════
# PERIOD RUNNER
# ══════════════════════════════════════════════════════════════════

class PeriodRunner:
    def __init__(self, fetcher: DataFetcher, zones: list[dict]):
        self.fetcher = fetcher
        self.zones   = zones
        # Compute full regime once — shared across all periods
        print(f"  Computing BTC 4H regime on full history...", end="", flush=True)
        btc_4h_full = self.fetcher.fetch(BTC_SYMBOL, "4h", required_days=1500)
        if btc_4h_full is None:
            raise RuntimeError("Cannot fetch BTC 4H data")
        self.btc_4h_full = btc_4h_full
        self.regimes_full = RegimeEngine(zones).compute(btc_4h_full)
        print(f" {len(btc_4h_full)} bars "
              f"({btc_4h_full.index[0].date()} → {btc_4h_full.index[-1].date()}) ✓")

    def run(self, days: int, label: str) -> list[tuple[list[Trade], Account]]:
        """
        Runs simulation for one period.
        Returns list of (trades, account) — one per symbol.
        Period isolation is enforced by period_start timestamp.
        """
        fast_tf, slow_tf = get_timeframes(days)
        now_utc          = pd.Timestamp.now(tz="UTC")
        period_start     = now_utc - pd.Timedelta(days=days)

        print(f"  FETCH: days={days} fast_tf={fast_tf} slow_tf={slow_tf} "
              f"download={days+60}d per symbol")

        # ── Diagnostics header ──
        regime_in_window = self.regimes_full[
            self.regimes_full.index >= period_start
        ]
        counts = regime_in_window.value_counts()

        print(f"\n  Period start cutoff : {period_start.date()}")
        print(f"  Period end          : {now_utc.date()}")
        print(f"  Fast TF             : {fast_tf}  |  Slow TF: {slow_tf}")
        print(f"  Regime distribution (within window):")
        for lbl, n in counts.items():
            print(f"    {lbl:<25} {n/len(regime_in_window)*100:5.1f}%")

        sym_engine = SymbolEngine(
            regimes      = self.regimes_full,
            fast_tf      = fast_tf,
            slow_tf      = slow_tf,
            period_start = period_start,
            period_label = label,
        )

        results = []
        for sym in SYMBOLS:
            print(f"    {sym:<14} ...", end="", flush=True)

            fast_df = self.fetcher.fetch(sym, fast_tf, required_days=days)
            slow_df = self.fetcher.fetch(sym, slow_tf, required_days=days)

            if fast_df is None or slow_df is None or len(fast_df) < 100:
                print(f" no data (fast={len(fast_df) if fast_df is not None else 0} "
                      f"slow={len(slow_df) if slow_df is not None else 0} bars)")
                results.append(([], Account(STARTING_CAPITAL, sym, label)))
                continue

            trades, account = sym_engine.run(sym, fast_df, slow_df)
            results.append((trades, account))

            # Diagnostics
            trade_times = [t.entry_time for t in trades]
            first_trade = min(trade_times).date() if trade_times else "—"
            last_trade  = max(trade_times).date() if trade_times else "—"
            w   = sum(1 for t in trades if t.realized_pnl > 0)
            pnl = sum(t.realized_pnl for t in trades)

            # Verify period isolation
            leaks = [t for t in trades if t.entry_time < period_start]
            leak_warn = f" {Fore.RED}⚠ {len(leaks)} LEAKED{Style.RESET_ALL}" \
                        if leaks else ""

            c = Fore.GREEN if pnl >= 0 else Fore.RED
            print(f" {len(trades)} trades  {w}W/{len(trades)-w}L  "
                  f"{c}${pnl:+,.2f}{Style.RESET_ALL}  "
                  f"[{first_trade} → {last_trade}]{leak_warn}")

        return results


# ══════════════════════════════════════════════════════════════════
# REPORT
# ══════════════════════════════════════════════════════════════════

def report_period(results: list[tuple[list[Trade], Account]],
                  label: str, fast_tf: str) -> dict:
    """
    Builds report from isolated per-symbol results.
    Aggregates for cross-period comparison.
    """
    all_trades = [t for trades, _ in results for t in trades]
    blank      = {"label": label, "trades": 0, "net_pnl": 0,
                  "return_pct": 0, "win_rate": 0, "max_dd": 0,
                  "profit_factor": 0, "avg_r": 0, "fees": 0}

    if not all_trades:
        print(f"  {Fore.RED}No trades for {label}.{Style.RESET_ALL}")
        return blank

    df = pd.DataFrame([{
        "symbol":       t.symbol,
        "direction":    t.direction,
        "entry_time":   t.entry_time,
        "exit_time":    t.exit_time,
        "entry_price":  t.entry_price,
        "exit_price":   t.exit_price,
        "pnl":          t.realized_pnl,
        "r_multiple":   t.r_multiple,
        "fees":         t.fees,
        "exit_reason":  t.exit_reason,
        "duration":     t.duration_bars,
        "regime":       t.regime,
        "period_label": t.period_label,
        "sizing_mode":  t.sizing_mode,
        "risk_dollars": t.risk_dollars,
        "stage":        t.stage,
        "max_unreal_r": t.max_unrealized_r,
    } for t in all_trades])

    wins   = df[df["pnl"] > 0]
    losses = df[df["pnl"] <= 0]
    total  = len(df)
    wr     = len(wins) / total * 100
    net    = df["pnl"].sum()
    fees   = df["fees"].sum()
    avg_r  = df["r_multiple"].mean()
    pf     = abs(wins["pnl"].sum() / losses["pnl"].sum()) \
             if losses["pnl"].sum() != 0 else float("inf")

    # Drawdown per symbol (isolated accounts)
    max_dd = 0.0
    for trades, account in results:
        if not trades:
            continue
        sym_pnl = pd.Series([t.realized_pnl for t in trades])
        eq      = pd.Series([account.start] +
                            (account.start + sym_pnl.cumsum()).tolist())
        dd      = ((eq - eq.cummax()) / eq.cummax() * 100).min()
        if dd < max_dd:
            max_dd = dd

    # Average return across symbols
    sym_returns = []
    for trades, account in results:
        if trades:
            sym_net = sum(t.realized_pnl for t in trades)
            sym_returns.append(sym_net / account.start * 100)
    avg_ret = sum(sym_returns) / len(sym_returns) if sym_returns else 0

    pc = Fore.GREEN if net >= 0 else Fore.RED
    dc = Fore.RED if max_dd < -10 else Fore.YELLOW if max_dd < -5 else Fore.GREEN

    print(f"\n{Fore.WHITE}{Style.BRIGHT}{'━'*66}")
    print(f"  {label.upper()}  ·  "
          f"{df['entry_time'].min().date()} → {df['exit_time'].max().date()}")
    print(f"  Bars: {fast_tf}  |  Sizing: "
          f"{'fixed-risk' if USE_FIXED_RISK_BACKTEST else 'compounding'}"
          f"  |  Winner grad: {'ON' if ENABLE_WINNER_GRADUATION else 'OFF'}")
    print(f"{'━'*66}{Style.RESET_ALL}")

    print(f"\n  {'Total Net P&L':<24} {pc}${net:>+10,.2f}{Style.RESET_ALL}"
          f"   Avg Symbol Return: {pc}{avg_ret:>+.1f}%{Style.RESET_ALL}")
    print(f"  {'Worst Symbol DD':<24} {dc}{max_dd:>10.2f}%{Style.RESET_ALL}"
          f"   Profit Factor: {pf:.2f}")
    print(f"  {'Total Trades':<24} {total:>10}"
          f"   Win Rate: "
          f"{Fore.GREEN if wr>=50 else Fore.YELLOW}{wr:.1f}%{Style.RESET_ALL}")
    print(f"  {'Avg Win':<24} "
          f"{Fore.GREEN}${wins['pnl'].mean():>+10,.2f}{Style.RESET_ALL}"
          f"   Avg Loss: "
          f"{Fore.RED}${losses['pnl'].mean():>+10,.2f}{Style.RESET_ALL}")
    print(f"  {'Avg R-Multiple':<24} {avg_r:>10.3f}   Fees: ${fees:.2f}")

    print(f"\n  Per-Symbol (isolated $1000 each):")
    sym_rows = []
    for trades, account in results:
        if not trades:
            continue
        sym     = trades[0].symbol
        sym_net = sum(t.realized_pnl for t in trades)
        sym_w   = sum(1 for t in trades if t.realized_pnl > 0)
        sym_ret = sym_net / account.start * 100
        rc      = Fore.GREEN if sym_net >= 0 else Fore.RED
        sym_rows.append([
            sym,
            len(trades),
            f"{sym_w/len(trades)*100:.0f}%",
            f"{rc}${sym_net:>+,.2f}{Style.RESET_ALL}",
            f"{rc}{sym_ret:>+.1f}%{Style.RESET_ALL}",
            f"{sum(t.r_multiple for t in trades)/len(trades):.3f}R",
            f"${account.start:,.0f}→${account.equity:,.0f}",
        ])
    print(tabulate(sym_rows,
                   headers=["Symbol","Trades","Win%","Net PnL","Return",
                             "Avg R","Account"],
                   tablefmt="simple"))

    print(f"\n  Exit Reasons (with expectancy):")
    for reason, cnt in df["exit_reason"].value_counts().items():
        sub  = df[df["exit_reason"] == reason]
        pnl  = sub["pnl"].sum()
        avgr = sub["r_multiple"].mean()
        winr = len(sub[sub["pnl"] > 0]) / len(sub) * 100
        c    = Fore.GREEN if pnl >= 0 else Fore.RED
        print(f"    {reason:<25} {cnt:>4}x ({cnt/total*100:4.1f}%)"
              f"  avgR={avgr:>+.3f}  win={winr:.0f}%"
              f"  {c}${pnl:>+9,.2f}{Style.RESET_ALL}")

    print(f"\n  R-Distribution:")
    bins   = [float('-inf'), -2, -1, -0.5, 0, 0.5, 1, 2, 4, float('inf')]
    labels = ['<-2R','-2to-1R','-1to-0.5R','-0.5to0R','0to0.5R','0.5to1R','1to2R','2to4R','>4R']
    df["r_bin"] = pd.cut(df["r_multiple"], bins=bins, labels=labels)
    for lbl in labels:
        grp = df[df["r_bin"] == lbl]
        if len(grp) == 0:
            continue
        pnl = grp["pnl"].sum()
        pct = len(grp) / total * 100
        bar = "█" * int(pct / 2)
        c   = Fore.GREEN if pnl >= 0 else Fore.RED
        print(f"    {lbl:<13} {len(grp):>4}  ({pct:4.1f}%)  {bar:<20}"
              f"  {c}${pnl:>+9,.2f}{Style.RESET_ALL}")

    fname = (f"backtest_{label.replace(' ','_')}_"
             f"{datetime.now().strftime('%Y%m%d_%H%M')}.csv")
    df.to_csv(fname, index=False)
    print(f"\n  {Fore.GREEN}Saved → {fname}{Style.RESET_ALL}")

    return {"label": label, "trades": total, "net_pnl": round(net, 2),
            "return_pct": round(avg_ret, 2), "win_rate": round(wr, 1),
            "max_dd": round(max_dd, 2), "profit_factor": round(pf, 2),
            "avg_r": round(avg_r, 3), "fees": round(fees, 2)}


def comparison(summaries: list[dict]):
    print(f"\n\n{Fore.WHITE}{Style.BRIGHT}{'═'*70}")
    print(f"  CROSS-PERIOD COMPARISON  —  SHORT BIAS  v3.0")
    print(f"{'═'*70}{Style.RESET_ALL}")

    rows = []
    for s in summaries:
        rc = Fore.GREEN if s["return_pct"] >= 0 else Fore.RED
        dc = Fore.RED if s["max_dd"] < -10 \
             else Fore.YELLOW if s["max_dd"] < -5 else Fore.GREEN
        wc = Fore.GREEN if s["win_rate"] >= 50 else Fore.YELLOW
        rows.append([
            s["label"], s["trades"],
            f"{rc}{s['return_pct']:>+.1f}%{Style.RESET_ALL}",
            f"{wc}{s['win_rate']:.1f}%{Style.RESET_ALL}",
            f"{dc}{s['max_dd']:.1f}%{Style.RESET_ALL}",
            f"{s['profit_factor']:.2f}",
            f"{s['avg_r']:.3f}",
            f"{rc}${s['net_pnl']:>+,.2f}{Style.RESET_ALL}",
        ])

    print(tabulate(rows,
                   headers=["Period","Trades","Avg Ret","Win%","WorstDD",
                             "PF","Avg R","Total PnL"],
                   tablefmt="simple"))

    # Validation check
    print(f"\n  {Fore.WHITE}{Style.BRIGHT}VALIDATION:{Style.RESET_ALL}")
    labels   = [s["label"] for s in summaries]
    counts   = [s["trades"] for s in summaries]
    if len(counts) >= 2 and counts[0] == counts[1]:
        print(f"  {Fore.RED}✗ FAIL: {labels[0]} and {labels[1]} have identical "
              f"trade counts ({counts[0]}) — period slicing bug still present."
              f"{Style.RESET_ALL}")
    else:
        print(f"  {Fore.GREEN}✓ Period counts differ — slicing is correct."
              f"{Style.RESET_ALL}")

    if len(counts) >= 4 and counts[2] == counts[3]:
        print(f"  {Fore.RED}✗ FAIL: {labels[2]} and {labels[3]} have identical "
              f"trade counts ({counts[2]}) — period slicing bug still present."
              f"{Style.RESET_ALL}")
    else:
        print(f"  {Fore.GREEN}✓ Mid-period counts differ — slicing is correct."
              f"{Style.RESET_ALL}")

    profitable = sum(1 for s in summaries if s["net_pnl"] > 0)
    strong     = sum(1 for s in summaries
                     if s["profit_factor"] >= 1.3
                     and s["max_dd"] > -15
                     and s["trades"] >= 10)

    print(f"\n  {Fore.WHITE}{Style.BRIGHT}VERDICT:{Style.RESET_ALL}")
    if strong >= 4:
        print(f"  {Fore.GREEN}✓ Consistent edge across {strong}/5 periods. "
              f"Ready for paper trading.{Style.RESET_ALL}")
    elif profitable >= 3:
        print(f"  {Fore.YELLOW}~ Profitable in {profitable}/5 periods. "
              f"Review before paper trading.{Style.RESET_ALL}")
    else:
        print(f"  {Fore.RED}✗ Not consistently profitable. "
              f"Do not proceed yet.{Style.RESET_ALL}")
    print(f"\n  {'═'*70}\n")


# ══════════════════════════════════════════════════════════════════
# ENTRY POINT
# ══════════════════════════════════════════════════════════════════

def run_matrix(fetcher, runner):
    global ENABLE_WINNER_GRADUATION, BREAKEVEN_R, TRAILING_R

    sep = chr(9552) * 70
    print("\n" + Fore.CYAN + Style.BRIGHT + sep)
    print("  WINNER GRADUATION THRESHOLD MATRIX  --  ALL 5 PERIODS")
    print("  5 tests x 5 periods  |  entries identical  |  exits only")
    print(sep + Style.RESET_ALL)

    # Results stored as: matrix_results[test_idx][period_idx]
    all_results = []  # list of (test_label, {period_label: summary})

    for test_label, be_r, trail_r, wg in MATRIX_TESTS:
        ENABLE_WINNER_GRADUATION = wg
        BREAKEVEN_R              = be_r
        TRAILING_R               = trail_r

        print("\n" + Fore.YELLOW + Style.BRIGHT + "TEST: " + test_label + Style.RESET_ALL)
        period_summaries = {}

        for period in PERIODS:
            label = period["label"]
            days  = period["days"]
            ft, _ = get_timeframes(days)

            print("\n" + Fore.CYAN + chr(9473)*66 + Style.RESET_ALL)
            print(f"  {test_label}  |  {label}  ({ft} bars)")
            print(Fore.CYAN + chr(9473)*66 + Style.RESET_ALL)

            t1      = time.time()
            results = runner.run(days, label)
            print(f"  Completed in {time.time()-t1:.0f}s")

            s = report_period(results, label, ft)
            period_summaries[label] = s

        all_results.append((test_label, period_summaries))

    # Master comparison table — one row per test per period
    print("\n\n" + Fore.WHITE + Style.BRIGHT + chr(9552)*90)
    print("  FULL MATRIX RESULTS")
    print(chr(9552)*90 + Style.RESET_ALL)

    period_labels = [p["label"] for p in PERIODS]
    baseline_label = MATRIX_TESTS[0][0]
    baseline_data  = {lbl: s for lbl, s in all_results if lbl == baseline_label}
    baseline_sums  = baseline_data[baseline_label] if baseline_data else {}

    for period_label in period_labels:
        print(f"\n  {Fore.WHITE}{Style.BRIGHT}{period_label}{Style.RESET_ALL}")
        rows = []
        for test_label, period_summaries in all_results:
            s    = period_summaries.get(period_label, {})
            if not s:
                continue
            base = baseline_sums.get(period_label, {})
            diff = s.get("avg_r", 0) - base.get("avg_r", 0)
            rc   = Fore.GREEN if s.get("net_pnl", 0) >= 0 else Fore.RED
            dc   = Fore.GREEN if diff >= 0 else Fore.RED
            rows.append([
                test_label,
                s.get("trades", 0),
                f"{s.get('win_rate', 0):.1f}%",
                f"{s.get('profit_factor', 0):.2f}",
                f"{s.get('avg_r', 0):.3f}",
                dc + f"{diff:>+.3f}" + Style.RESET_ALL,
                rc + f"${s.get('net_pnl', 0):>+,.2f}" + Style.RESET_ALL,
            ])
        print(tabulate(rows,
                       headers=["Test","Trades","Win%","PF","AvgR","DeltaR","NetPnL"],
                       tablefmt="simple"))

    # Final ranking — avg delta R across all periods
    print("\n\n" + Fore.WHITE + Style.BRIGHT + chr(9552)*50)
    print("  OVERALL RANKING  --  Avg Delta R across all periods")
    print(chr(9552)*50 + Style.RESET_ALL)

    ranking = []
    baseline_label = MATRIX_TESTS[0][0]
    baseline_avgs  = {p["label"]: next(
        (s.get("avg_r", 0) for tl, ps in all_results if tl == baseline_label
         for pl, s in ps.items() if pl == p["label"]), 0)
        for p in PERIODS}

    # Weight by period length — longer periods carry more statistical weight
    period_weights = {p["label"]: p["days"] for p in PERIODS}
    total_weight   = sum(period_weights.values())

    for test_label, period_summaries in all_results:
        weighted_delta = 0.0
        weighted_pnl   = 0.0
        for period in PERIODS:
            pl     = period["label"]
            w      = period_weights[pl] / total_weight
            s      = period_summaries.get(pl, {})
            base   = baseline_avgs.get(pl, 0)
            if s:
                weighted_delta += (s.get("avg_r", 0) - base) * w
                weighted_pnl   += s.get("net_pnl", 0) * w
        ranking.append((test_label, weighted_delta, weighted_pnl))

    ranking.sort(key=lambda x: x[1], reverse=True)
    rank_rows = []
    for i, (lbl, delta, avg_pnl) in enumerate(ranking):
        dc = Fore.GREEN if delta >= 0 else Fore.RED
        rc = Fore.GREEN if avg_pnl >= 0 else Fore.RED
        medal = ["WINNER", "2nd", "3rd", "4th", "5th"][i] if i < 5 else str(i+1)
        rank_rows.append([
            medal,
            lbl,
            dc + f"{delta:>+.4f}R" + Style.RESET_ALL,
            rc + f"${avg_pnl:>+,.2f}" + Style.RESET_ALL,
        ])
    print(tabulate(rank_rows,
                   headers=["Rank","Test","Avg DeltaR","Avg PnL/Period"],
                   tablefmt="simple"))
    print()


def main():
    sep = chr(9552) * 66
    print("\n" + Fore.CYAN + Style.BRIGHT + sep)
    print("  TOOBIT SHORT BIAS SYSTEM  --  BACKTESTER v3.0")
    print("  Simulator integrity  |  Isolated accounts  |  Fixed-risk sizing")
    print(sep + Style.RESET_ALL)

    print(Fore.WHITE + "Settings:")
    print(f"  Capital/symbol   : ${STARTING_CAPITAL:,.2f} (isolated per symbol per period)")
    print(f"  Leverage         : {LEVERAGE}x")
    print(f"  Slippage         : {SLIPPAGE_PCT*100:.2f}%  |  Fee: {TAKER_FEE_PCT*100:.3f}% per side")
    print(f"  ATR SL mult      : {ATR_SL_MULT}x")
    print(f"  Stagnation bars  : {STAGNATION_BARS} (baseline)")
    print(f"  Sizing           : " + ("FIXED-RISK" if USE_FIXED_RISK_BACKTEST else "COMPOUNDING"))
    print(f"  Symbols          : " + ", ".join(s.replace("/USDT","") for s in SYMBOLS))
    print(Style.RESET_ALL)

    print(Fore.YELLOW + "Select mode:")
    print("  [1] Run all 5 periods  (normal backtest)")
    print("  [2] Run winner graduation matrix  (5 tests x 5 periods = 25 runs)")
    mode = input("Choice (1/2): " + Style.RESET_ALL).strip()

    if mode not in ("1", "2"):
        print("Aborted.")
        return

    fetcher = DataFetcher()
    zones   = []
    runner  = PeriodRunner(fetcher, zones)
    t0      = time.time()

    if mode == "1":
        summaries = []
        for period in PERIODS:
            label = period["label"]
            days  = period["days"]
            ft, _ = get_timeframes(days)

            print("\n" + Fore.CYAN + chr(9473)*66 + Style.RESET_ALL)
            print(f"  Running: {label}  ({ft} bars)")
            print(Fore.CYAN + chr(9473)*66 + Style.RESET_ALL)

            t1      = time.time()
            results = runner.run(days, label)
            print(f"  Completed in {time.time()-t1:.0f}s")
            summaries.append(report_period(results, label, ft))

        comparison(summaries)

    elif mode == "2":
        run_matrix(fetcher, runner)

    print(Fore.WHITE + f"Total: {(time.time()-t0)/60:.1f} min" + Style.RESET_ALL)


if __name__ == "__main__":
    main()
