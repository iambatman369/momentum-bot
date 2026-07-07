"""
strategy_engine.py — Single Source of Truth
=============================================
All strategy logic lives here. Both backtester.py and paper_trader.py
import from this module. If any rule changes, it changes once here and
both systems automatically use the updated logic.

Contents:
  - Constants (leverage, fees, slippage, ATR, stagnation, RSI thresholds)
  - Indicators: calc_rsi, calc_ema, calc_atr, ema_bearish, ema_bullish, vol_ratio
  - Slope thresholds: get_slope_thresholds (timeframe-aware)
  - Regime classification: classify_regime (single bar)
  - Signal generation: compute_signals (returns entry signals from ohlcv lists)
  - Exit logic: check_exits (returns exit reason or None)
  - Winner graduation: graduate_winner (state machine, in-place)
  - Position sizing: compute_size (fixed-risk)
  - PnL calculation: compute_pnl

DO NOT put exchange calls, file I/O, UI, or backtest-specific logic here.
This module must be importable with no side effects.
"""

from __future__ import annotations

import numpy as np
import pandas as pd
from typing import Optional

# ══════════════════════════════════════════════════════════════════
# SHARED CONSTANTS
# All values here are the single authoritative source.
# Both backtester and paper_trader read these.
# ══════════════════════════════════════════════════════════════════

LEVERAGE          = 5
TAKER_FEE_PCT     = 0.0004      # 0.04% per side
SLIPPAGE_PCT      = 0.0002      # 0.02% on entry
DAILY_LOSS_LIMIT  = 0.02        # 2% of day-start equity
ATR_SL_MULT       = 1.2         # stop = entry ± (ATR% × 1.2)
STAGNATION_BARS   = 15          # LOCKED — matrix confirmed optimal
STAGNATION_VOL    = 1.0         # vol_ratio must be above this to stay in
RSI_PERIOD        = 14
RSI_OVERSOLD      = 25          # QUICK_SWAP_LONG unlock
VOL_EXPANSION     = 1.2         # minimum vol ratio for oversold bounce

# Regimes
REGIME_SHORT      = "SHORT_ONLY"
REGIME_LONG       = "QUICK_SWAP_LONG"
# PAUSE removed per Tim 2026-07-05: never blocks trading. Log-only alias.
REGIME_CONTEXT    = "CONTEXT_ONLY"
REGIME_PAUSE      = REGIME_CONTEXT

# Slope thresholds per timeframe — timeframe-aware scaling
# RSI moves much less per 1m bar than per 1h bar
_SLOPE_THRESHOLDS: dict[str, tuple[float, float]] = {
    "1m":  (-0.05,  0.05),
    "5m":  (-0.15,  0.15),
    "15m": (-0.25,  0.25),
    "1h":  (-0.50,  0.50),
    "4h":  (-0.75,  0.75),
}

def get_slope_thresholds(fast_tf: str) -> tuple[float, float, float, float]:
    """
    Returns (slope_short_fast, slope_short_slow, slope_long_fast, slope_long_slow).
    Slow TF threshold is 2x fast TF — requires stronger confirmation on higher TF.
    """
    fast_short, fast_long = _SLOPE_THRESHOLDS.get(fast_tf, (-0.05, 0.05))
    return fast_short, fast_short * 2, fast_long, fast_long * 2


# ══════════════════════════════════════════════════════════════════
# INDICATORS
# All use pandas EWM — identical between backtester and paper trader.
# ══════════════════════════════════════════════════════════════════

def calc_rsi(closes: pd.Series, period: int = RSI_PERIOD) -> pd.Series:
    """
    Wilder RSI using pandas EWM (com=period-1).
    Accepts a pd.Series, returns a pd.Series of the same length.
    NaN for first <period> bars.
    """
    delta = closes.diff()
    gain  = delta.clip(lower=0)
    loss  = -delta.clip(upper=0)
    ag    = gain.ewm(com=period - 1, min_periods=period).mean()
    al    = loss.ewm(com=period - 1, min_periods=period).mean()
    rs    = ag / al.replace(0, np.nan)
    return 100 - (100 / (1 + rs))


def calc_rsi_scalar(closes: list[float], period: int = RSI_PERIOD) -> float:
    """
    Single RSI value from a Python list.
    Used by paper_trader for live signal computation.
    Internally builds a Series and returns the last value.
    """
    if len(closes) < period + 1:
        return 50.0
    s = pd.Series(closes, dtype=float)
    result = calc_rsi(s, period)
    val = result.iloc[-1]
    return round(float(val), 4) if not pd.isna(val) else 50.0


def calc_ema(closes: pd.Series, period: int) -> pd.Series:
    """EMA using pandas ewm — identical to backtester."""
    return closes.ewm(span=period, adjust=False).mean()


def calc_ema_scalar(closes: list[float], period: int) -> float:
    """Single EMA value from a Python list."""
    if len(closes) < period:
        return closes[-1] if closes else 0.0
    return float(calc_ema(pd.Series(closes, dtype=float), period).iloc[-1])


def calc_atr(df: pd.DataFrame, period: int = RSI_PERIOD) -> pd.Series:
    """
    ATR using pandas EWM (com=period-1) — identical to backtester.
    df must have columns: high, low, close.
    Returns a Series of ATR values.
    """
    h, l, pc = df["high"], df["low"], df["close"].shift(1)
    tr = pd.concat([h - l, (h - pc).abs(), (l - pc).abs()], axis=1).max(axis=1)
    return tr.ewm(com=period - 1, min_periods=period).mean()


def calc_atr_pct_scalar(ohlcv: list, period: int = RSI_PERIOD) -> float:
    """
    ATR as percentage of price from a raw ohlcv list.
    ohlcv: list of [ts, open, high, low, close, volume]
    Used by paper_trader for live signal computation.
    """
    if len(ohlcv) < period + 1:
        return 0.5
    df = pd.DataFrame(
        ohlcv, columns=["ts", "open", "high", "low", "close", "volume"]
    ).astype({"high": float, "low": float, "close": float})
    atr_series = calc_atr(df, period)
    atr_val    = atr_series.iloc[-1]
    last_close = df["close"].iloc[-1]
    if pd.isna(atr_val) or last_close == 0:
        return 0.5
    return round(float(atr_val) / last_close * 100, 6)


def ema_bearish(df: pd.DataFrame) -> pd.Series:
    """9 < 21 < 50 EMA — bearish stack. Returns bool Series."""
    return (calc_ema(df["close"], 9)  < calc_ema(df["close"], 21)) & \
           (calc_ema(df["close"], 21) < calc_ema(df["close"], 50))


def ema_bullish(df: pd.DataFrame) -> pd.Series:
    """9 > 21 > 50 EMA — bullish stack. Returns bool Series."""
    return (calc_ema(df["close"], 9)  > calc_ema(df["close"], 21)) & \
           (calc_ema(df["close"], 21) > calc_ema(df["close"], 50))


def ema_bearish_scalar(closes: list[float]) -> bool:
    """Single-bar EMA bearish check from a Python list."""
    if len(closes) < 50:
        return False
    s = pd.Series(closes, dtype=float)
    return bool(
        calc_ema_scalar(closes, 9) < calc_ema_scalar(closes, 21) < calc_ema_scalar(closes, 50)
    )


def ema_bullish_scalar(closes: list[float]) -> bool:
    if len(closes) < 50:
        return False
    return bool(
        calc_ema_scalar(closes, 9) > calc_ema_scalar(closes, 21) > calc_ema_scalar(closes, 50)
    )


def vol_ratio(vol: pd.Series, window: int = 5) -> pd.Series:
    """Volume ratio: recent / prior window. Used by backtester."""
    recent = vol.rolling(window).mean()
    prior  = vol.shift(window).rolling(window).mean()
    return (recent / prior.replace(0, np.nan)).fillna(1.0)


def vol_ratio_scalar(ohlcv: list, window: int = 5) -> float:
    """Single vol ratio value from ohlcv list. Used by paper_trader."""
    if len(ohlcv) < window * 2:
        return 1.0
    vols   = [float(b[5]) for b in ohlcv]
    recent = sum(vols[-window:]) / window
    prior  = sum(vols[-(window * 2):-window]) / window
    return round(recent / prior, 4) if prior > 0 else 1.0


# ══════════════════════════════════════════════════════════════════
# REGIME CLASSIFICATION
# ══════════════════════════════════════════════════════════════════

def classify_regime(btc_4h: pd.DataFrame) -> pd.Series:
    """
    Bar-by-bar regime for a BTC 4H DataFrame.
    Used by backtester RegimeEngine.compute.
    Returns a pd.Series of regime strings indexed same as btc_4h.

    SHORT_ONLY       — bearish 4H EMA stack (9 < 21 < 50)
    QUICK_SWAP_LONG  — bearish + RSI < RSI_OVERSOLD + volume expanding
    PAUSE_ALL_TRADING — EMAs tangled or bullish
    """
    df = btc_4h.copy()
    df["rsi"]      = calc_rsi(df["close"], RSI_PERIOD)
    df["bear_ema"] = ema_bearish(df)
    df["bull_ema"] = ema_bullish(df)
    df["vr"]       = vol_ratio(df["volume"])

    out = []
    for i in range(len(df)):
        row  = df.iloc[i]
        bear = bool(row["bear_ema"])
        bull = bool(row["bull_ema"])

        if pd.isna(row["rsi"]):
            out.append(REGIME_PAUSE); continue
        if not bear and not bull:
            out.append(REGIME_PAUSE); continue
        if bear:
            if row["rsi"] < RSI_OVERSOLD and row["vr"] > VOL_EXPANSION:
                out.append(REGIME_LONG)
            else:
                out.append(REGIME_SHORT)
        else:
            out.append(REGIME_PAUSE)

    return pd.Series(out, index=df.index, name="regime")


def classify_regime_scalar(ohlcv_4h: list) -> str:
    """
    Single regime value from a raw ohlcv list.
    Used by paper_trader for live regime computation.
    """
    if not ohlcv_4h or len(ohlcv_4h) < 60:
        return REGIME_PAUSE

    closes = [float(b[4]) for b in ohlcv_4h]
    rsi    = calc_rsi_scalar(closes)
    bear   = ema_bearish_scalar(closes)
    bull   = ema_bullish_scalar(closes)
    vr     = vol_ratio_scalar(ohlcv_4h)

    if not bear and not bull:
        return REGIME_PAUSE
    if bear:
        if rsi < RSI_OVERSOLD and vr > VOL_EXPANSION:
            return REGIME_LONG
        return REGIME_SHORT
    return REGIME_PAUSE


# ══════════════════════════════════════════════════════════════════
# SIGNAL GENERATION
# ══════════════════════════════════════════════════════════════════

def compute_signals_from_df(fast: pd.DataFrame, slow: pd.DataFrame,
                             fast_tf: str,
                             rsi_short_thresh: float = 50.0,
                             rsi_long_thresh: float  = 50.0) -> pd.DataFrame:
    """
    Compute entry signals bar-by-bar for the backtester.
    Adds rsi, slope, atr_pct, vr, short_signal, long_signal columns to fast.
    Returns the augmented fast DataFrame.
    """
    slope_short_fast, slope_short_slow, slope_long_fast, slope_long_slow = \
        get_slope_thresholds(fast_tf)

    fast = fast.copy()
    fast["rsi"]     = calc_rsi(fast["close"], RSI_PERIOD)
    fast["slope"]   = fast["rsi"].diff()
    fast["atr"]     = calc_atr(fast, RSI_PERIOD)
    fast["atr_pct"] = (fast["atr"] / fast["close"].replace(0, np.nan) * 100).fillna(0.5)
    fast["vr"]      = vol_ratio(fast["volume"])

    slow = slow.copy()
    slow["rsi"]   = calc_rsi(slow["close"], RSI_PERIOD)
    slow["slope"] = slow["rsi"].diff()

    return fast, slow, (slope_short_fast, slope_short_slow,
                        slope_long_fast,  slope_long_slow)


def compute_signals_scalar(ohlcv_1m: list, ohlcv_slow: list,
                            fast_tf: str = "1m") -> dict:
    """
    Compute entry signals from raw ohlcv lists.
    Used by paper_trader for live signal computation.
    Returns a signal dict with all values needed for entry/exit decisions.
    """
    slope_short_fast, slope_short_slow, slope_long_fast, slope_long_slow = \
        get_slope_thresholds(fast_tf)

    if not ohlcv_1m or not ohlcv_slow or len(ohlcv_1m) < 20:
        return {"short_signal": False, "long_signal": False,
                "valid": False, "price": 0.0}

    closes_fast = [float(b[4]) for b in ohlcv_1m]
    closes_slow = [float(b[4]) for b in ohlcv_slow]

    rsi_fast   = calc_rsi_scalar(closes_fast)
    rsi_fast_p = calc_rsi_scalar(closes_fast[:-1])
    slope_fast = round(rsi_fast - rsi_fast_p, 4)

    rsi_slow   = calc_rsi_scalar(closes_slow)
    rsi_slow_p = calc_rsi_scalar(closes_slow[:-1])
    slope_slow = round(rsi_slow - rsi_slow_p, 4)

    atr_pct = calc_atr_pct_scalar(ohlcv_1m)
    vr      = vol_ratio_scalar(ohlcv_1m)
    price   = closes_fast[-1]

    short_signal = (
        rsi_fast < 50.0
        and slope_fast < slope_short_fast
        and slope_slow < slope_short_slow
    )
    long_signal  = (
        rsi_fast > 50.0
        and slope_fast > slope_long_fast
        and slope_slow > slope_long_slow
    )

    return {
        "valid":        True,
        "price":        price,
        "high":         float(ohlcv_1m[-1][2]),
        "low":          float(ohlcv_1m[-1][3]),
        "rsi_fast":     rsi_fast,
        "slope_fast":   slope_fast,
        "rsi_slow":     rsi_slow,
        "slope_slow":   slope_slow,
        "atr_pct":      atr_pct,
        "vol_ratio":    vr,
        "short_signal": short_signal,
        "long_signal":  long_signal,
        "candle_ts":    ohlcv_1m[-2][0],  # last CLOSED candle timestamp
    }


# ══════════════════════════════════════════════════════════════════
# POSITION SIZING
# ══════════════════════════════════════════════════════════════════

def compute_size(starting_capital: float, fixed_risk_pct: float,
                 entry_price: float, stop_price: float) -> float:
    """
    Fixed-risk position sizing — identical formula in backtester and paper_trader.
    risk_dollars = starting_capital * fixed_risk_pct
    size = risk_dollars / (|entry - stop| * leverage)
    """
    if entry_price <= 0 or stop_price <= 0:
        return 0.0
    risk_dollars  = starting_capital * fixed_risk_pct
    risk_per_unit = abs(entry_price - stop_price) * LEVERAGE
    if risk_per_unit <= 0:
        return 0.0
    return round(risk_dollars / risk_per_unit, 6)


# ══════════════════════════════════════════════════════════════════
# PNL CALCULATION
# ══════════════════════════════════════════════════════════════════

def compute_size_margin(closed_balance: float, margin_pct: float,
                        entry_price: float) -> float:
    """v5_new HONEST SIZING (Tim 2026-07-07): fixed MARGIN budget per trade.
    margin = closed_balance * margin_pct  (e.g. $2.50 on a $250 account).
    size (base units) = margin / entry_price; leveraged notional = margin * LEVERAGE.
    The position is ALWAYS holdable — this replaces stop-risk sizing, which
    built positions needing more margin than the whole account (the v1-v4 bug).
    Dollar risk per trade EMERGES from stop distance: risk$ = notional * stop_pct."""
    if entry_price <= 0 or closed_balance <= 0 or margin_pct <= 0:
        return 0.0
    return round((closed_balance * margin_pct) / entry_price, 10)


def atr_pct_15m_from_5m(ohlcv_5m: list, period: int = 14):
    """15m ATR%% resampled locally from 5m bars (no extra API call).
    Returns None when insufficient data — caller falls back to 1m ATR."""
    if not ohlcv_5m or len(ohlcv_5m) < (period + 1) * 3:
        return None
    usable = (len(ohlcv_5m) // 3) * 3
    chunk = ohlcv_5m[-usable:]
    bars = []
    for i in range(0, usable, 3):
        b3 = chunk[i:i + 3]
        bars.append([b3[0][0], float(b3[0][1]),
                     max(float(b[2]) for b in b3),
                     min(float(b[3]) for b in b3),
                     float(b3[-1][4]),
                     sum(float(b[5]) for b in b3)])
    return calc_atr_pct_scalar(bars, period)


def compute_pnl(direction: str, entry_price: float, exit_price: float,
                size: float) -> tuple[float, float, float]:
    """
    Returns (gross_pnl, fees, net_pnl).
    Matches backtester Account.close_trade exactly.
    Slippage already baked into entry/exit prices at call time.
    """
    if direction == "short":
        gross = (entry_price - exit_price) * size * LEVERAGE
    else:
        gross = (exit_price - entry_price) * size * LEVERAGE
    # v5_new HONEST FEES: taker fee on LEVERAGED entry AND exit notional.
    entry_notional = size * entry_price * LEVERAGE
    exit_notional  = size * exit_price * LEVERAGE
    fees = (entry_notional + exit_notional) * TAKER_FEE_PCT
    net  = gross - fees
    return round(gross, 4), round(fees, 4), round(net, 4)


def compute_r(net_pnl: float, entry_price: float,
              initial_stop: float, size: float) -> float:
    """R-multiple: net PnL divided by initial dollar risk."""
    risk = abs(entry_price - initial_stop) * size * LEVERAGE
    return round(net_pnl / risk, 3) if risk > 0 else 0.0


# ══════════════════════════════════════════════════════════════════
# WINNER GRADUATION STATE MACHINE
# ══════════════════════════════════════════════════════════════════

class GraduationState:
    """
    Tracks winner graduation for a single open trade.
    Shared between backtester Trade object and paper_trader PaperPosition.

    Stage 0 — initial ATR stop active
    Stage 1 — stop moved to breakeven (entry price)
    Stage 2 — trailing stop active on slow TF highs/lows
    """
    __slots__ = ("stage", "stop_moved_to_be", "trailing_active")

    def __init__(self):
        self.stage          = 0
        self.stop_moved_to_be = False
        self.trailing_active  = False


def graduate_winner(
    direction:     str,
    entry_price:   float,
    current_stop:  float,
    unrealized_r:  float,
    breakeven_r:   float,
    trailing_r:    float,
    stage:         int,
    slow_highs:    Optional[list[float]] = None,  # last 5 slow TF highs
    slow_lows:     Optional[list[float]] = None,  # last 5 slow TF lows
) -> tuple[float, int, bool, bool]:
    """
    Pure function — no side effects.
    Returns (new_stop, new_stage, stop_moved_to_be, trailing_active).

    Identical logic used by both backtester._graduate_winner
    and paper_trader PaperAccount.graduate.

    If breakeven_r <= 0 or trailing_r <= 0, graduation is disabled.
    """
    stop             = current_stop
    stop_moved_to_be = stage >= 1
    trailing_active  = stage >= 2

    # Stage 0 → 1: move stop to breakeven
    if stage == 0 and breakeven_r > 0 and unrealized_r >= breakeven_r:
        stop             = entry_price
        stage            = 1
        stop_moved_to_be = True

    # Stage 1 → 2: activate trailing
    if stage == 1 and trailing_r > 0 and unrealized_r >= trailing_r:
        stage           = 2
        trailing_active = True

    # Stage 2: trail using slow TF swing points
    if stage == 2:
        if direction == "short" and slow_highs and len(slow_highs) >= 5:
            trail = max(slow_highs[-5:])
            if trail < stop:
                stop = trail
        elif direction == "long" and slow_lows and len(slow_lows) >= 5:
            trail = min(slow_lows[-5:])
            if trail > stop:
                stop = trail

    return stop, stage, stop_moved_to_be, trailing_active


# ══════════════════════════════════════════════════════════════════
# EXIT LOGIC
# ══════════════════════════════════════════════════════════════════

def check_exits(
    direction:       str,
    high:            float,
    low:             float,
    close:           float,
    stop_loss:       float,
    stop_moved_to_be: bool,
    trailing_active: bool,
    regime:          str,
    slope_fast:      float,
    vol_ratio_val:   float,
    bars_held:       int,
    daily_limit_hit: bool,
) -> Optional[str]:
    """
    Checks all exit conditions in the same priority order as the backtester.
    Returns the exit reason string if an exit should be triggered, else None.

    Priority order matches backtester SymbolEngine.run exactly:
    1. Daily loss limit
    2. Regime pause
    3. Stop loss (direction-aware)
    4. Velocity failure (long only, before stage 2)
    5. Stagnation (before stage 2)
    6. Regime flip (short only, QUICK_SWAP_LONG)
    """
    # 1. Daily loss limit
    if daily_limit_hit:
        return "DAILY_LOSS_LIMIT"

    # 2. Regime pause REMOVED (never vetoes)

    # 3. Stop loss
    if direction == "short" and high >= stop_loss:
        if trailing_active:
            return "TRAILING_SLOW_TF"
        if stop_moved_to_be:
            return "BREAK_EVEN_GUARD"
        return "STOP_LOSS"

    if direction == "long" and low <= stop_loss:
        if trailing_active:
            return "TRAILING_SLOW_TF"
        if stop_moved_to_be:
            return "BREAK_EVEN_GUARD"
        return "STOP_LOSS"

    # 4. Velocity failure — long positions only, before stage 2
    if not trailing_active and direction == "long" and slope_fast < -3.0:
        return "VELOCITY_FAILURE"

    # 5. Stagnation — before stage 2
    if (not trailing_active
            and bars_held > STAGNATION_BARS
            and vol_ratio_val < STAGNATION_VOL):
        return "STAGNATION"

    # 6. Regime flip — short position exits when oversold bounce unlocks
    if direction == "short" and regime == REGIME_LONG:
        return "REGIME_FLIP"

    return None  # still holding


# ══════════════════════════════════════════════════════════════════
# ENTRY PRICE / STOP CALCULATION
# ══════════════════════════════════════════════════════════════════

def entry_short(close: float, atr_pct: float) -> tuple[float, float]:
    """Returns (entry_price, stop_loss) for a short entry."""
    ep = close * (1 + SLIPPAGE_PCT)
    sl = ep * (1 + atr_pct * ATR_SL_MULT / 100)
    return ep, sl


def entry_long(close: float, atr_pct: float) -> tuple[float, float]:
    """Returns (entry_price, stop_loss) for a long entry."""
    ep = close * (1 - SLIPPAGE_PCT)
    sl = ep * (1 - atr_pct * ATR_SL_MULT / 100)
    return ep, sl




# ══════════════════════════════════════════════════════════════════
# PHASE A — 1H TREND GATE (with hysteresis; chop-trap fix from review)
# ══════════════════════════════════════════════════════════════════

def trend_gate_scalar(ohlcv_1h: list, ema_period: int = 200,
                      slope_bars: int = 5, buffer: float = 0.001) -> str:
    """Directional gate from 1H candles. Returns 'up' | 'down' | 'neutral'.

    Hysteresis to avoid EMA-hug whipsaw (Gemini/GPT review):
      - 'up'   requires price ABOVE ema*(1+buffer) AND ema rising over slope_bars
      - 'down' requires price BELOW ema*(1-buffer) AND ema falling
      - otherwise 'neutral' (no entries either direction)
    Pure function — no I/O. Returns 'neutral' if not enough bars.
    """
    if not ohlcv_1h or len(ohlcv_1h) < ema_period + slope_bars:
        return "neutral"
    closes = [float(b[4]) for b in ohlcv_1h]
    k = 2.0 / (ema_period + 1)
    ema = closes[0]
    emas = []
    for c in closes:
        ema = c * k + ema * (1 - k)
        emas.append(ema)
    ema_now  = emas[-1]
    ema_prev = emas[-1 - slope_bars]
    price    = closes[-1]
    slope    = ema_now - ema_prev
    if price > ema_now * (1 + buffer) and slope > 0:
        return "up"
    if price < ema_now * (1 - buffer) and slope < 0:
        return "down"
    return "neutral"


# ══════════════════════════════════════════════════════════════════
# PROFIT RATCHET (love-child fix for the exit-capture leak)
# ══════════════════════════════════════════════════════════════════

def ratchet_stop(direction: str, entry_price: float, current_stop: float,
                 mfe_r: float, initial_stop: float) -> float:
    """Lock profit in 2R tiers as MFE grows: 4R MFE -> protect +2R, 6R -> +4R, etc.
    tier = floor(mfe_r/2)*2 ; protected_r = tier - 2 (activates at 4R).
    Steps the stop FORWARD only (long: up, short: down); never loosens.
    Applied ON TOP of the normal graduation trail for ratchet lanes only."""
    tier = int((mfe_r // 2) * 2)
    protected_r = tier - 2
    if protected_r <= 0:
        return current_stop                       # need >=4R MFE before locking
    one_r = abs(entry_price - initial_stop)        # 1R in price terms
    if one_r <= 0:
        return current_stop
    if direction == "long":
        floor_p = entry_price + protected_r * one_r
        return max(current_stop, floor_p)
    else:
        floor_p = entry_price - protected_r * one_r
        return min(current_stop, floor_p)


# ══════════════════════════════════════════════════════════════════
# SHADOW-EXIT RESEARCH HELPERS (measurement only — never promoted)
# ══════════════════════════════════════════════════════════════════

def net_r_to_stop_price(side, entry_fill_price, qty, risk_dollars, desired_net_r,
                        entry_fee_rate, exit_fee_rate,
                        entry_slippage_rate, exit_slippage_rate):
    """Convert a desired NET R (after fees+slippage on BOTH legs) into the stop/exit
    price that realizes it. desired_net_r=0.0 => TRUE net breakeven (NOT raw entry).

    qty = leveraged position size (units actually exposed), so costs are charged on
    real notional. Raises ValueError on invalid qty/risk.
    """
    if qty is None or qty <= 0:
        raise ValueError(f"qty must be > 0 (got {qty})")
    if risk_dollars is None or risk_dollars <= 0:
        raise ValueError(f"risk_dollars must be > 0 (got {risk_dollars})")
    if entry_fill_price is None or entry_fill_price <= 0:
        raise ValueError(f"entry_fill_price must be > 0 (got {entry_fill_price})")

    target_net_pnl = desired_net_r * risk_dollars
    entry_cost_rate = entry_fee_rate + entry_slippage_rate
    exit_cost_rate  = exit_fee_rate + exit_slippage_rate

    if side == "long":
        # net = qty*exit*(1-exit_cost) - qty*entry*(1+entry_cost)
        return (target_net_pnl + qty * entry_fill_price * (1 + entry_cost_rate)) \
               / (qty * (1 - exit_cost_rate))
    elif side == "short":
        # net = qty*entry*(1-entry_cost) - qty*exit*(1+exit_cost)
        return (qty * entry_fill_price * (1 - entry_cost_rate) - target_net_pnl) \
               / (qty * (1 + exit_cost_rate))
    else:
        raise ValueError(f"side must be 'long' or 'short' (got {side!r})")


def lane_floor_r(lane, highest_confirmed_r):
    """Desired PROTECTED net-R floor for a shadow guard lane, given the highest
    confirmed R reached. Returns None if the lane is not yet armed (<+0.5R).
    Floors only ratchet UP (caller keeps max). Thesis: protect early at +0.5R."""
    hcr = highest_confirmed_r
    if hcr < 0.5:
        return None
    if lane == "GUARD_BE_05":
        return 0.0                                   # true net breakeven at +0.5R
    if lane == "GUARD_GREEN_05":
        return 0.1                                   # small positive net floor
    if lane == "GUARD_LADDER":
        if hcr >= 6: return max(4.0, hcr - 2.0)
        if hcr >= 4: return 2.0
        if hcr >= 2: return 1.0
        if hcr >= 1: return 0.3
        return 0.0                                   # 0.5–1.0
    if lane == "GUARD_LOOSE":
        if hcr >= 4: return max(2.0, hcr - 3.0)      # looser runner trail
        if hcr >= 2: return 0.5
        if hcr >= 1: return 0.1
        return 0.0
    if lane == "BASE":
        return None                                  # BASE = real exit (control)
    return None


def net_r_at_price(side, price, entry_fill_price, qty, risk_dollars,
                   entry_fee_rate, exit_fee_rate, entry_slippage_rate, exit_slippage_rate):
    """Net R currently realizable if exited at `price` (inverse of net_r_to_stop_price)."""
    if qty <= 0 or risk_dollars <= 0:
        return 0.0
    ec = entry_fee_rate + entry_slippage_rate
    xc = exit_fee_rate + exit_slippage_rate
    if side == "long":
        net = qty * price * (1 - xc) - qty * entry_fill_price * (1 + ec)
    else:
        net = qty * entry_fill_price * (1 - ec) - qty * price * (1 + xc)
    return net / risk_dollars
