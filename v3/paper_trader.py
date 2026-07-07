"""
paper_trader.py — Strategy Research Platform  v4.0
====================================================
8-bot research framework for determining:
  - Which strategy performs best
  - Which direction (short/long) performs best
  - Whether winner graduation helps
  - Whether daily loss protection helps
  - Whether exits are leaking profit
  - Whether this system is ready for real-money deployment

BOT_A: Short  WG=OFF  DLP=ON    BOT_E: Short  WG=OFF  DLP=OFF
BOT_B: Short  WG=ON   DLP=ON    BOT_F: Short  WG=ON   DLP=OFF
BOT_C: Long   WG=OFF  DLP=ON    BOT_G: Long   WG=OFF  DLP=OFF
BOT_D: Long   WG=ON   DLP=ON    BOT_H: Long   WG=ON   DLP=OFF

All strategy logic imported from strategy_engine.py.
No strategy logic defined here.
Observational only — no metric influences trading decisions.

Requirements:
    pip install ccxt pandas numpy colorama tabulate

Usage:
    python paper_trader.py
"""

import os, csv, time, sqlite3, traceback, threading, json
from datetime import datetime, timezone
from typing import Optional
from dataclasses import dataclass, field
from pathlib import Path

import ccxt
import numpy as np
import pandas as pd
from colorama import Fore, Style, init as colorama_init
from tabulate import tabulate

import shutil as _shutil
import shadow_exits as shx
from strategy_engine import (
    classify_regime_scalar, compute_signals_scalar,
    entry_short, entry_long, compute_size, compute_pnl, compute_r,
    check_exits, graduate_winner, trend_gate_scalar, ratchet_stop,
    LEVERAGE, TAKER_FEE_PCT, SLIPPAGE_PCT, ATR_SL_MULT,
    STAGNATION_BARS, STAGNATION_VOL,
    REGIME_SHORT, REGIME_LONG, REGIME_PAUSE, DAILY_LOSS_LIMIT,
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
FIXED_RISK_PCT     = 0.01
MAX_OPEN_POSITIONS = 10

LOOP_INTERVAL_SEC   = 30     # strategy evaluation interval (positions/prices update this often)
DASHBOARD_INTERVAL  = 5      # dashboard refresh (display only)
REPORT_INTERVAL_H   = 24
WEEKLY_INTERVAL_D   = 7
MIN_TRADES_SAMPLE   = 100

DB_PATH = "phase_a_trades.db"

# ── Phase A lanes (de-inverted, trail-only) ──
# Per-lane config (GPT: avoid global-config debt). winner_grad/dlp kept for engine compat.
BOTS = [
    # NOTE: per-lane caps (max_open_positions, max_trades/day, cooldown) are NOT enforced,
    # so they are intentionally OMITTED rather than faked. Global MAX_OPEN_POSITIONS/FIXED_RISK_PCT
    # apply. (Reviewer fix #9, Option B — chosen to avoid altering entry behavior mid-experiment.)
    {"name":"L_TRAIL","label":"Long Trail","direction":"long","winner_grad":True,"dlp":False,
     "exit_mode":"trail"},
    {"name":"S_TRAIL","label":"Short Trail","direction":"short","winner_grad":True,"dlp":False,
     "exit_mode":"trail"},
]

WG_BE_R    = 1.5
WG_TRAIL_R = 3.0


# ══════════════════════════════════════════════════════════════════
# DATABASE
# ══════════════════════════════════════════════════════════════════

TRADE_COLS = """
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    bot_name             TEXT NOT NULL,
    bot_label            TEXT NOT NULL,
    symbol               TEXT NOT NULL,
    direction            TEXT NOT NULL,
    entry_time           TEXT,
    exit_time            TEXT,
    duration_minutes     REAL,
    entry_price          REAL,
    exit_price           REAL,
    risk_dollars         REAL,
    final_r              REAL,
    gross_pnl            REAL,
    net_pnl              REAL,
    exit_reason          TEXT,
    regime               TEXT,
    hour_bucket          TEXT,
    mfe_r                REAL,
    mae_r                REAL,
    mfd_r                REAL,
    best_price_seen      REAL,
    worst_price_seen     REAL,
    time_to_mfe_minutes  REAL,
    time_to_mae_minutes  REAL,
    time_in_profit_min   REAL,
    time_in_loss_min     REAL,
    pct_time_in_profit   REAL,
    pct_time_in_loss     REAL,
    profit_retention_pct REAL,
    exit_efficiency_pct  REAL,
    breakeven_activated  INTEGER DEFAULT 0,
    trailing_activated   INTEGER DEFAULT 0
"""

POS_COLS = """
    bot_name      TEXT NOT NULL,
    symbol        TEXT NOT NULL,
    direction     TEXT NOT NULL,
    entry_time    TEXT,
    entry_price   REAL,
    size          REAL,
    stop_loss     REAL,
    initial_stop  REAL,
    atr_pct       REAL,
    risk_dollars  REAL,
    bars_held     INTEGER DEFAULT 0,
    stage         INTEGER DEFAULT 0,
    breakeven_act INTEGER DEFAULT 0,
    trailing_act  INTEGER DEFAULT 0,
    current_price REAL DEFAULT 0,
    regime        TEXT DEFAULT '',
    mfe_r         REAL DEFAULT 0,
    mae_r         REAL DEFAULT 0,
    best_price    REAL DEFAULT 0,
    worst_price   REAL DEFAULT 0,
    mfe_ts        TEXT DEFAULT '',
    mae_ts        TEXT DEFAULT '',
    bars_in_profit INTEGER DEFAULT 0,
    bars_in_loss   INTEGER DEFAULT 0,
    PRIMARY KEY (bot_name, symbol)
"""

class Database:
    def __init__(self, path: str):
        self.path = path
        self._init()

    def _conn(self):
        c = sqlite3.connect(self.path, timeout=10)
        c.row_factory = sqlite3.Row
        return c

    def _init(self):
        with self._conn() as c:
            c.execute(f"CREATE TABLE IF NOT EXISTS trades ({TRADE_COLS})")
            c.execute(f"CREATE TABLE IF NOT EXISTS open_positions ({POS_COLS})")
            c.commit()

    def write_trade(self, t: dict):
        cols = [c.strip().split()[0] for c in TRADE_COLS.strip().split('\n')
                if c.strip() and not c.strip().startswith('id')]
        vals = [t.get(c) for c in cols]
        qs   = ','.join(['?']*len(cols))
        with self._conn() as c:
            c.execute(f"INSERT INTO trades ({','.join(cols)}) VALUES ({qs})", vals)
            c.commit()

    def save_pos(self, name: str, pos: "PaperPosition"):
        with self._conn() as c:
            c.execute("""
                INSERT OR REPLACE INTO open_positions
                (bot_name,symbol,direction,entry_time,entry_price,size,
                 stop_loss,initial_stop,atr_pct,risk_dollars,bars_held,
                 stage,breakeven_act,trailing_act,current_price,regime,
                 mfe_r,mae_r,best_price,worst_price,mfe_ts,mae_ts,
                 bars_in_profit,bars_in_loss)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """, (name, pos.symbol, pos.direction,
                  pos.entry_time.isoformat(), pos.entry_price, pos.size,
                  pos.stop_loss, pos.initial_stop, pos.atr_pct,
                  pos.risk_dollars, pos.bars_held, pos.stage,
                  int(pos.breakeven_act), int(pos.trailing_act),
                  pos.current_price, pos.regime,
                  pos.mfe_r, pos.mae_r,
                  pos.best_price, pos.worst_price,
                  pos.mfe_ts.isoformat() if pos.mfe_ts else '',
                  pos.mae_ts.isoformat() if pos.mae_ts else '',
                  pos.bars_in_profit, pos.bars_in_loss))
            c.commit()

    def del_pos(self, name: str, symbol: str):
        with self._conn() as c:
            c.execute("DELETE FROM open_positions WHERE bot_name=? AND symbol=?",
                      (name, symbol))
            c.commit()

    def load_pos(self, name: str) -> list:
        with self._conn() as c:
            rows = c.execute(
                "SELECT * FROM open_positions WHERE bot_name=?", (name,)
            ).fetchall()
        return [dict(r) for r in rows]

    def load_trades(self, name: str) -> list:
        with self._conn() as c:
            rows = c.execute(
                "SELECT * FROM trades WHERE bot_name=? ORDER BY id", (name,)
            ).fetchall()
        return [dict(r) for r in rows]

    def stats(self, name: str) -> dict:
        trades = self.load_trades(name)
        if not trades:
            return {k: 0 for k in ["trades","win_rate","avg_r","profit_factor",
                                    "net_pnl","max_dd","expectancy","avg_mfe",
                                    "avg_mae","avg_mfd","avg_retention",
                                    "win_streak","lose_streak"]}
        pnls   = [t["net_pnl"] for t in trades]
        rs     = [t["final_r"]  for t in trades]
        wins   = [p for p in pnls if p > 0]
        losses = [p for p in pnls if p <= 0]
        win_r  = [r for r,p in zip(rs,pnls) if p > 0]
        los_r  = [r for r,p in zip(rs,pnls) if p <= 0]
        wr     = len(wins) / len(pnls) * 100
        avg_r  = sum(rs) / len(rs)
        pf     = abs(sum(wins)/sum(losses)) if losses and sum(losses)!=0 else 0.0
        net    = sum(pnls)
        lr     = len(losses) / len(pnls)
        aw     = sum(win_r)/len(win_r) if win_r else 0
        al     = sum(los_r)/len(los_r) if los_r else 0
        exp    = (wr/100 * aw) + (lr * al)

        # Max drawdown
        eq = [STARTING_BALANCE]
        for p in pnls: eq.append(eq[-1]+p)
        peak = eq[0]; max_dd = 0.0
        for e in eq:
            if e > peak: peak = e
            dd = (e-peak)/peak*100
            if dd < max_dd: max_dd = dd

        # Streaks
        cur_w = cur_l = max_w = max_l = 0
        for p in pnls:
            if p > 0:
                cur_w += 1; cur_l = 0
                max_w = max(max_w, cur_w)
            else:
                cur_l += 1; cur_w = 0
                max_l = max(max_l, cur_l)

        mfe_vals  = [t["mfe_r"] for t in trades if t.get("mfe_r") is not None]
        mae_vals  = [t["mae_r"] for t in trades if t.get("mae_r") is not None]
        mfd_vals  = [t["mfd_r"] for t in trades if t.get("mfd_r") is not None]
        ret_vals  = [t["profit_retention_pct"] for t in trades
                     if t.get("profit_retention_pct") is not None]

        return {
            "trades": len(trades), "win_rate": wr, "avg_r": avg_r,
            "profit_factor": pf, "net_pnl": net, "max_dd": max_dd,
            "expectancy": exp,
            "avg_mfe": sum(mfe_vals)/len(mfe_vals) if mfe_vals else 0,
            "avg_mae": sum(mae_vals)/len(mae_vals) if mae_vals else 0,
            "avg_mfd": sum(mfd_vals)/len(mfd_vals) if mfd_vals else 0,
            "avg_retention": sum(ret_vals)/len(ret_vals) if ret_vals else 0,
            "win_streak": max_w, "lose_streak": max_l,
        }


# ══════════════════════════════════════════════════════════════════
# CSV LOGGER
# ══════════════════════════════════════════════════════════════════

CSV_FIELDS = [
    "bot_name","bot_label","symbol","direction","entry_time","exit_time",
    "duration_minutes","entry_price","exit_price","risk_dollars","final_r",
    "gross_pnl","net_pnl","exit_reason","regime","hour_bucket",
    "mfe_r","mae_r","mfd_r","best_price_seen","worst_price_seen",
    "time_to_mfe_minutes","time_to_mae_minutes",
    "time_in_profit_min","time_in_loss_min",
    "pct_time_in_profit","pct_time_in_loss",
    "profit_retention_pct","exit_efficiency_pct",
    "breakeven_activated","trailing_activated",
]

class CSVLogger:
    def __init__(self, path: str):
        self.path = path
        if not Path(path).exists():
            with open(path,"w",newline="") as f:
                csv.DictWriter(f, fieldnames=CSV_FIELDS).writeheader()

    def write(self, trade: dict):
        with open(self.path,"a",newline="") as f:
            csv.DictWriter(f, fieldnames=CSV_FIELDS,
                           extrasaction="ignore").writerow(trade)


# ══════════════════════════════════════════════════════════════════
# PAPER POSITION  — includes MFE/MAE/time analytics
# ══════════════════════════════════════════════════════════════════

@dataclass
class PaperPosition:
    symbol:        str
    direction:     str
    entry_time:    datetime
    entry_price:   float
    size:          float
    stop_loss:     float
    initial_stop:  float
    atr_pct:       float
    risk_dollars:  float
    regime:        str   = ""
    bars_held:     int   = 0
    stage:         int   = 0
    breakeven_act: bool  = False
    trailing_act:  bool  = False
    current_price: float = 0.0
    # MFE / MAE tracking
    mfe_r:         float = 0.0
    mae_r:         float = 0.0
    best_price:    float = 0.0
    worst_price:   float = 0.0
    mfe_ts:        Optional[datetime] = None
    mae_ts:        Optional[datetime] = None
    bars_in_profit: int  = 0
    bars_in_loss:   int  = 0

    def _risk_usd(self) -> float:
        return abs(self.entry_price - self.initial_stop) * self.size * LEVERAGE

    def _cur_r(self) -> float:
        if self.direction == "short":
            gross = (self.entry_price - self.current_price) * self.size * LEVERAGE
        else:
            gross = (self.current_price - self.entry_price) * self.size * LEVERAGE
        risk = self._risk_usd()
        return gross / risk if risk > 0 else 0.0

    def unrealized_pnl(self) -> float:
        if self.current_price <= 0: return 0.0
        if self.direction == "short":
            gross = (self.entry_price - self.current_price) * self.size * LEVERAGE
        else:
            gross = (self.current_price - self.entry_price) * self.size * LEVERAGE
        return round(gross - self.size * self.current_price * TAKER_FEE_PCT, 4)

    def unrealized_r(self) -> float:
        risk = self._risk_usd()
        return round(self.unrealized_pnl() / risk, 3) if risk > 0 else 0.0

    def update_excursion(self, ts: datetime, bar_high: float, bar_low: float):
        """
        Update MFE/MAE using intrabar high/low — true excursion, not close-price only.

        For a SHORT position:
          MFE = best case = lowest LOW seen    (price moved down = profit)
          MAE = worst case = highest HIGH seen  (price moved up = loss)

        For a LONG position:
          MFE = best case = highest HIGH seen   (price moved up = profit)
          MAE = worst case = lowest LOW seen     (price moved down = loss)

        Using high/low captures the full range of the bar, not just where it closed.
        A trade that reached +2.4R intrabar but closed at +1.1R records MFE=2.4R.
        """
        risk = self._risk_usd()
        if risk <= 0:
            return

        if self.direction == "short":
            # MFE: how far down did price go (profit for short)
            mfe_price  = bar_low
            mae_price  = bar_high
            mfe_gross  = (self.entry_price - mfe_price) * self.size * LEVERAGE
            mae_gross  = (self.entry_price - mae_price) * self.size * LEVERAGE
        else:
            # MFE: how far up did price go (profit for long)
            mfe_price  = bar_high
            mae_price  = bar_low
            mfe_gross  = (mfe_price - self.entry_price) * self.size * LEVERAGE
            mae_gross  = (mae_price - self.entry_price) * self.size * LEVERAGE

        bar_mfe_r = mfe_gross / risk
        bar_mae_r = mae_gross / risk

        if bar_mfe_r > self.mfe_r:
            self.mfe_r      = bar_mfe_r
            self.best_price = mfe_price
            self.mfe_ts     = ts

        if bar_mae_r < self.mae_r:
            self.mae_r       = bar_mae_r
            self.worst_price = mae_price
            self.mae_ts      = ts

        # Time in profit/loss uses close price R (where the bar actually settled)
        cur_r = self._cur_r()
        if cur_r > 0:
            self.bars_in_profit += 1
        else:
            self.bars_in_loss += 1


# ══════════════════════════════════════════════════════════════════
# PAPER ACCOUNT  — one per bot
# ══════════════════════════════════════════════════════════════════

class PaperAccount:
    def __init__(self, cfg: dict, db: Database, csv_log: CSVLogger):
        self.cfg      = cfg
        self.name     = cfg["name"]
        self.label    = cfg["label"]
        self.db       = db
        self.csv      = csv_log
        self.positions: dict[str, PaperPosition] = {}
        self.completed: list[dict] = []

        # Daily loss tracking
        self.daily_loss       = 0.0
        self.day_start_bal    = STARTING_BALANCE
        self.current_day      = None

        # Streak tracking
        self.cur_win_streak   = 0
        self.cur_lose_streak  = 0

        # Startup recovery
        hist         = db.load_trades(self.name)
        self.balance = STARTING_BALANCE + sum(t["net_pnl"] for t in hist)
        self.completed = hist

        for row in db.load_pos(self.name):
            pos = PaperPosition(
                symbol        = row["symbol"],
                direction     = row["direction"],
                entry_time    = datetime.fromisoformat(row["entry_time"]),
                entry_price   = row["entry_price"],
                size          = row["size"],
                stop_loss     = row["stop_loss"],
                initial_stop  = row["initial_stop"],
                atr_pct       = row["atr_pct"],
                risk_dollars  = row["risk_dollars"],
                regime        = row.get("regime",""),
                bars_held     = row["bars_held"],
                stage         = row["stage"],
                breakeven_act = bool(row["breakeven_act"]),
                trailing_act  = bool(row["trailing_act"]),
                current_price = row["current_price"],
                mfe_r         = row.get("mfe_r", 0.0),
                mae_r         = row.get("mae_r", 0.0),
                best_price    = row.get("best_price", 0.0),
                worst_price   = row.get("worst_price", 0.0),
                bars_in_profit = row.get("bars_in_profit", 0),
                bars_in_loss   = row.get("bars_in_loss", 0),
            )
            if row.get("mfe_ts"):
                try: pos.mfe_ts = datetime.fromisoformat(row["mfe_ts"])
                except: pass
            if row.get("mae_ts"):
                try: pos.mae_ts = datetime.fromisoformat(row["mae_ts"])
                except: pass
            self.positions[row["symbol"]] = pos

        if hist or self.positions:
            print(f"  {self.name}: {len(hist)} trades recovered, "
                  f"{len(self.positions)} open, "
                  f"balance=${self.balance:,.2f}")

    @property
    def open_pnl(self) -> float:
        return sum(p.unrealized_pnl() for p in self.positions.values())

    @property
    def equity(self) -> float:
        return self.balance + self.open_pnl

    def _check_day(self):
        today = datetime.now(timezone.utc).date()
        if today != self.current_day:
            self.current_day   = today
            self.daily_loss    = 0.0
            self.day_start_bal = self.balance

    def daily_limit_hit(self) -> bool:
        if not self.cfg["dlp"]:
            return False  # daily loss protection disabled for this bot
        self._check_day()
        return self.day_start_bal > 0 and \
               (self.daily_loss / self.day_start_bal) >= DAILY_LOSS_LIMIT

    def open(self, symbol: str, ep: float, sl: float,
             atr_pct: float, direction: str, regime: str):
        if symbol in self.positions: return
        if len(self.positions) >= MAX_OPEN_POSITIONS: return
        sz = compute_size(STARTING_BALANCE, FIXED_RISK_PCT, ep, sl)
        if sz <= 0: return
        now = datetime.now(timezone.utc)
        pos = PaperPosition(
            symbol=symbol, direction=direction,
            entry_time=now, entry_price=ep,
            size=sz, stop_loss=sl, initial_stop=sl,
            atr_pct=atr_pct,
            risk_dollars=STARTING_BALANCE * FIXED_RISK_PCT,
            regime=regime, current_price=ep,
            best_price=ep, worst_price=ep,
        )
        self.positions[symbol] = pos
        self.db.save_pos(self.name, pos)

    def close(self, symbol: str, exit_px: float, reason: str) -> Optional[dict]:
        pos = self.positions.get(symbol)
        if not pos: return None

        now      = datetime.now(timezone.utc)
        dur      = (now - pos.entry_time).total_seconds() / 60
        gross, fees, net = compute_pnl(pos.direction, pos.entry_price, exit_px, pos.size)
        final_r  = compute_r(net, pos.entry_price, pos.initial_stop, pos.size)

        # MFE / MAE analytics
        mfd_r         = pos.mfe_r - final_r
        total_bars    = pos.bars_held if pos.bars_held > 0 else 1
        pct_profit    = pos.bars_in_profit / total_bars * 100
        pct_loss      = pos.bars_in_loss   / total_bars * 100
        time_to_mfe   = (pos.mfe_ts - pos.entry_time).total_seconds()/60 \
                        if pos.mfe_ts else 0.0
        time_to_mae   = (pos.mae_ts - pos.entry_time).total_seconds()/60 \
                        if pos.mae_ts else 0.0
        retention     = (final_r / pos.mfe_r * 100) if pos.mfe_r > 0 else 0.0
        efficiency    = (final_r / pos.mfe_r * 100) if pos.mfe_r > 0 else 0.0
        hour_bucket   = pos.entry_time.strftime("%H") + "-" + \
                        f"{(pos.entry_time.hour + 4) % 24:02d} UTC"

        self.balance += net
        self._check_day()
        if net < 0: self.daily_loss += abs(net)

        # Streak tracking
        if net > 0:
            self.cur_win_streak  += 1
            self.cur_lose_streak  = 0
        else:
            self.cur_lose_streak += 1
            self.cur_win_streak   = 0

        trade = {
            "bot_name": self.name, "bot_label": self.label,
            "symbol": symbol, "direction": pos.direction,
            "entry_time": pos.entry_time.isoformat(),
            "exit_time":  now.isoformat(),
            "duration_minutes": round(dur, 2),
            "entry_price": pos.entry_price, "exit_price": exit_px,
            "risk_dollars": pos.risk_dollars,
            "final_r": round(final_r, 3),
            "gross_pnl": gross, "net_pnl": net,
            "exit_reason": reason, "regime": pos.regime,
            "hour_bucket": hour_bucket,
            "mfe_r": round(pos.mfe_r, 3),
            "mae_r": round(pos.mae_r, 3),
            "mfd_r": round(mfd_r, 3),
            "best_price_seen":  pos.best_price,
            "worst_price_seen": pos.worst_price,
            "time_to_mfe_minutes": round(time_to_mfe, 2),
            "time_to_mae_minutes": round(time_to_mae, 2),
            "time_in_profit_min":  round(pos.bars_in_profit, 0),
            "time_in_loss_min":    round(pos.bars_in_loss, 0),
            "pct_time_in_profit":  round(pct_profit, 1),
            "pct_time_in_loss":    round(pct_loss, 1),
            "profit_retention_pct": round(retention, 1),
            "exit_efficiency_pct":  round(efficiency, 1),
            "breakeven_activated":  int(pos.breakeven_act),
            "trailing_activated":   int(pos.trailing_act),
        }
        self.db.write_trade(trade)
        self.csv.write(trade)
        self.completed.append(trade)
        del self.positions[symbol]
        self.db.del_pos(self.name, symbol)
        return trade

    def graduate(self, symbol: str, ohlcv_5m: list):
        if not self.cfg["winner_grad"]: return
        pos = self.positions.get(symbol)
        if not pos: return
        sh = [float(b[2]) for b in ohlcv_5m[-5:]] if len(ohlcv_5m) >= 5 else []
        sl = [float(b[3]) for b in ohlcv_5m[-5:]] if len(ohlcv_5m) >= 5 else []
        ns, nstage, be, trail = graduate_winner(
            direction=pos.direction, entry_price=pos.entry_price,
            current_stop=pos.stop_loss, unrealized_r=pos.unrealized_r(),
            breakeven_r=WG_BE_R, trailing_r=WG_TRAIL_R,
            stage=pos.stage, slow_highs=sh, slow_lows=sl,
        )
        pos.stop_loss = ns; pos.stage = nstage
        pos.breakeven_act = be; pos.trailing_act = trail
        if self.cfg.get("ratchet"):
            pos.stop_loss = ratchet_stop(pos.direction, pos.entry_price,
                                         pos.stop_loss, pos.mfe_r, pos.initial_stop)
        self.db.save_pos(self.name, pos)


# ══════════════════════════════════════════════════════════════════
# MARKET FEED
# ══════════════════════════════════════════════════════════════════

class MarketFeed:
    MAX_RETRIES = 4

    def __init__(self):
        self.exchange        = self._connect()
        self._4h_cache: list = []
        self._4h_ts: float   = 0.0
        self._last_candle: dict[str, int] = {}
        self._1h_cache: dict[str, list]   = {}
        self._1h_ts: dict[str, float]     = {}

    def _connect(self):
        for name in ["okx","kucoin","gateio","binance"]:
            try:
                ex   = getattr(ccxt, name)({"enableRateLimit": True})
                test = ex.fetch_ohlcv("BTC/USDT","1h",limit=3)
                if test:
                    print(f"  {Fore.GREEN}Connected: {name}{Style.RESET_ALL}")
                    return ex
            except Exception:
                pass
        raise ConnectionError("No exchange reachable.")

    def _fetch(self, symbol: str, tf: str, limit: int = 62) -> Optional[list]:
        for attempt in range(self.MAX_RETRIES):
            try:
                return self.exchange.fetch_ohlcv(symbol, tf, limit=limit)
            except ccxt.RateLimitExceeded:
                time.sleep(min(2**attempt, 30))
            except Exception:
                time.sleep(2)
        return None

    def regime(self) -> str:
        now = time.time()
        if now - self._4h_ts > 14400:
            bars = self._fetch("BTC/USDT","4h",limit=100)
            if bars and len(bars) >= 2:
                self._4h_cache = bars[:-1]  # exclude forming candle
                self._4h_ts    = now
        return classify_regime_scalar(self._4h_cache)

    def trend(self, symbol: str) -> str:
        """1H trend-gate state per symbol ('up'/'down'/'neutral'), cached hourly."""
        now = time.time()
        if now - self._1h_ts.get(symbol, 0) > 3600:
            bars = self._fetch(symbol, "1h", limit=260)
            if bars and len(bars) >= 205:
                self._1h_cache[symbol] = bars[:-1]
                self._1h_ts[symbol]    = now
        return trend_gate_scalar(self._1h_cache.get(symbol, []))

    def ticker(self, symbol):
        """Latest price for the fast exit watcher. Returns (price, source).
        Prefers mark/last, falls back to bid/ask mid; logs which field was used."""
        try:
            tk = self.exchange.fetch_ticker(symbol)
        except Exception:
            return None, "none"
        if not isinstance(tk, dict):
            return None, "none"
        info = tk.get("info") or {}
        for fld, val in (("mark", info.get("markPx") or info.get("mark")),
                         ("last", tk.get("last")),
                         ("close", tk.get("close"))):
            if val:
                try:
                    return float(val), fld
                except Exception:
                    pass
        bid, ask = tk.get("bid"), tk.get("ask")
        if bid and ask:
            return (float(bid) + float(ask)) / 2.0, "bidask_mid"
        return None, "none"

    def signals(self, symbol: str) -> Optional[dict]:
        ohlcv_1m = self._fetch(symbol,"1m",limit=62)
        time.sleep(0.15)
        ohlcv_5m = self._fetch(symbol,"5m",limit=62)
        if not ohlcv_1m or not ohlcv_5m or len(ohlcv_1m) < 20:
            return None

        # Completed-candle protection
        last_closed_ts = ohlcv_1m[-2][0]
        if self._last_candle.get(symbol) == last_closed_ts:
            return None
        self._last_candle[symbol] = last_closed_ts

        sig = compute_signals_scalar(ohlcv_1m[:-1], ohlcv_5m[:-1], fast_tf="1m")
        if not sig.get("valid"):
            return None

        sig["current_price"] = float(ohlcv_1m[-1][4])
        sig["high_1m"]       = float(ohlcv_1m[-2][2])
        sig["low_1m"]        = float(ohlcv_1m[-2][3])
        sig["ohlcv_5m"]      = ohlcv_5m
        sig["candle_time"]   = datetime.fromtimestamp(
            last_closed_ts / 1000, tz=timezone.utc)
        sig["trend_1h"]      = self.trend(symbol)
        return sig


# ══════════════════════════════════════════════════════════════════
# TRADE MANAGEMENT
# ══════════════════════════════════════════════════════════════════

def _feature_snapshot(symbol, direction, trend, regime, sig):
    return {
        "ts": datetime.now(timezone.utc).isoformat(),
        "symbol": symbol, "lane_direction": direction,
        "trend_1h": trend, "regime": regime,
        "long_signal": bool(sig.get("long_signal")),
        "short_signal": bool(sig.get("short_signal")),
        "price": sig.get("price"),
        "rsi_fast": sig.get("rsi_fast"), "slope_fast": sig.get("slope_fast"),
        "rsi_slow": sig.get("rsi_slow"), "slope_slow": sig.get("slope_slow"),
        "atr_pct": sig.get("atr_pct"), "vol_ratio": sig.get("vol_ratio"),
    }


def _append_jsonl(fname, rec):
    import json
    try:
        with open(fname, "a") as fh:
            fh.write(json.dumps(rec) + "\n")
    except Exception:
        pass


def _shadow_log(acct, symbol, direction, trend, regime, sig):
    rec = _feature_snapshot(symbol, direction, trend, regime, sig)
    rec["event"] = "shadow"; rec["lane"] = acct.name
    _append_jsonl("supervisor_shadow.jsonl", rec)


def _blocked_log(acct, symbol, direction, trend, regime, sig):
    rec = _feature_snapshot(symbol, direction, trend, regime, sig)
    rec["event"] = "blocked_by_trend_gate"; rec["lane"] = acct.name
    _append_jsonl("blocked_signals.jsonl", rec)


def process_symbol(acct: PaperAccount, symbol: str,
                   sig: dict, regime: str):
    price    = sig["price"]
    high     = sig["high_1m"]
    low      = sig["low_1m"]
    vr       = sig.get("vol_ratio", 1.0)
    ohlcv_5m = sig.get("ohlcv_5m", [])
    ts       = sig.get("candle_time", datetime.now(timezone.utc))
    direction = acct.cfg["direction"]

    # Update live price and excursion tracking
    if symbol in acct.positions:
        pos = acct.positions[symbol]
        pos.current_price = sig.get("current_price", price)
        pos.bars_held    += 1
        pos.update_excursion(ts, bar_high=high, bar_low=low)

        # Winner graduation
        acct.graduate(symbol, ohlcv_5m)

        # Exit check via strategy_engine — single source of truth
        exit_reason = check_exits(
            direction        = pos.direction,
            high             = high,
            low              = low,
            close            = price,
            stop_loss        = pos.stop_loss,
            stop_moved_to_be = pos.breakeven_act,
            trailing_active  = pos.trailing_act,
            regime           = regime,
            slope_fast       = sig.get("slope_fast", 0.0),
            vol_ratio_val    = vr,
            bars_held        = pos.bars_held,
            daily_limit_hit  = acct.daily_limit_hit(),
        )

        if exit_reason is not None:
            exit_px = pos.stop_loss if any(x in exit_reason
                      for x in ("STOP_LOSS","GUARD","TRAILING")) else price
            acct.close(symbol, exit_px, exit_reason)
            if _rt["shadow"] is not None:
                _rt["shadow"].close_trade((acct.name, symbol), exit_px, exit_reason)
            return

        acct.db.save_pos(acct.name, pos)
        return

    # Entry
    if regime == REGIME_PAUSE or acct.daily_limit_hit():
        return
    if len(acct.positions) >= MAX_OPEN_POSITIONS:
        return

    atr_pct = sig.get("atr_pct", 0.5)

    # Phase A: momentum-ALIGNED entries, gated by the 1H trend (P3),
    # with blocked-signal (P4) and supervisor-shadow (P5) logging.
    trend = sig.get("trend_1h", "neutral")
    want  = "up" if direction == "long" else "down"
    fired = sig.get("long_signal") if direction == "long" else sig.get("short_signal")

    if fired:
        _shadow_log(acct, symbol, direction, trend, regime, sig)
    if fired and trend != want:
        _blocked_log(acct, symbol, direction, trend, regime, sig)
        return

    if direction == "long" and sig.get("long_signal"):
        ep, sl = entry_long(price, atr_pct)
        acct.open(symbol, ep, sl, atr_pct, "long", regime)
    elif direction == "short" and sig.get("short_signal"):
        ep, sl = entry_short(price, atr_pct)
        acct.open(symbol, ep, sl, atr_pct, "short", regime)

    npos = acct.positions.get(symbol)
    if npos is not None and _rt["shadow"] is not None:
        k = (acct.name, symbol)
        if k not in _rt["shadow"].open:
            _rt["shadow"].open_trade(k, npos.direction, npos.entry_price,
                                     npos.size * LEVERAGE, npos.risk_dollars,
                                     history_complete=True)


# ══════════════════════════════════════════════════════════════════
# DASHBOARD  — refreshes every 30s independent of strategy loop
# ══════════════════════════════════════════════════════════════════

_dashboard_data = {
    "accounts": {},
    "db": None,
    "regime": REGIME_PAUSE,
    "lock": threading.Lock(),
}

# ── Shadow-exit research runtime (fast watcher + shadow tracker) ──
FAST_WATCH_SECS = 2
SHADOW_FEES = {"entry_fee_rate": TAKER_FEE_PCT, "exit_fee_rate": TAKER_FEE_PCT,
               "entry_slippage_rate": SLIPPAGE_PCT, "exit_slippage_rate": SLIPPAGE_PCT}
_rt = {"feed": None, "accounts": {}, "shadow": None,
       "mkt": {}, "lock": threading.Lock(), "stop": False}

def _log_fast(rec):
    try:
        with open("fast_exit_watcher.jsonl", "a") as fh:
            fh.write(json.dumps(rec) + "\n")
    except Exception:
        pass

def fast_exit_watcher():
    """Independent 1-2s loop: evaluates stops/guards on TICKER price (not candle close)
    and drives the shadow tracker. ADDITIVE — does not change which exits the strategy
    takes; it only makes stop exits prompt and feeds the shadow research."""
    import json as _json  # local
    while not _rt["stop"]:
        try:
            feed = _rt["feed"]; accounts = _rt["accounts"]; shadow = _rt["shadow"]
            if not feed or not accounts:
                time.sleep(FAST_WATCH_SECS); continue
            for acct in list(accounts.values()):
                for symbol in list(acct.positions.keys()):
                    price, src = feed.ticker(symbol)
                    if price is None:
                        continue
                    mkt = _rt["mkt"].get(symbol, {})
                    with _rt["lock"]:
                        pos = acct.positions.get(symbol)
                        if not pos:
                            continue
                        pos.current_price = price
                        pos.update_excursion(datetime.now(timezone.utc), price, price)
                        acct.graduate(symbol, mkt.get("ohlcv_5m", []))
                        key = (acct.name, symbol)
                        if shadow is not None:
                            if key not in shadow.open:
                                # opened here only if entry hook didn't -> recovered/mid-trade
                                shadow.open_trade(key, pos.direction, pos.entry_price,
                                                  pos.size * LEVERAGE, pos.risk_dollars,
                                                  history_complete=False)
                            shadow.tick(key, price)
                        breached = (price <= pos.stop_loss) if pos.direction == "long" \
                                   else (price >= pos.stop_loss)
                        if breached:
                            reason = ("TRAILING_SLOW_TF" if pos.trailing_act else
                                      "BREAK_EVEN_GUARD" if pos.breakeven_act else "STOP_LOSS")
                            acct.close(symbol, pos.stop_loss, reason)
                            if shadow is not None:
                                shadow.close_trade(key, pos.stop_loss, reason)
                            _log_fast({"ts": datetime.now(timezone.utc).isoformat(),
                                       "symbol": symbol, "lane": acct.name, "side": pos.direction,
                                       "price": price, "price_source": src, "event": "fast_stop",
                                       "reason": reason, "stop": pos.stop_loss})
            time.sleep(FAST_WATCH_SECS)
        except Exception:
            time.sleep(FAST_WATCH_SECS)


def archive_baseline():
    """Copy current DB/CSV/jsonl/reports into a timestamped archive before this run."""
    if not os.path.exists(DB_PATH):
        return None
    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    dest = os.path.join("archive", f"phase_a_baseline_{ts}")
    os.makedirs(dest, exist_ok=True)
    pats = [DB_PATH] + [f for f in os.listdir(".")
                        if f.endswith((".csv", ".jsonl")) or f.startswith("research_final_")
                        or f.startswith("research_daily_")]
    for f in pats:
        if os.path.isfile(f):
            try: _shutil.copy2(f, dest)
            except Exception: pass
    try:
        with open(os.path.join(dest, "BASELINE_SUMMARY.md"), "w") as fh:
            fh.write("# Phase A Baseline (archived " + ts + ")\n\n"
                     "Closed trades: 620 | Gross +$1,413 | Costs -$1,625 | Net -$211\n"
                     "L_TRAIL: 224 trd, +$58.68, PF 1.05, avgR +0.026, green->red 70/224 (31.2%)\n"
                     "S_TRAIL: 396 trd, -$270.25, PF 0.92, avgR -0.068, green->red 225/396 (56.8%)\n"
                     "MFE>=0.5R then negative: 295/620 (47.6%) | >=1R:185 | >=2R:77 | >=4R:22\n"
                     "STOP_LOSS 259 avgR -1.288 net -$3,335 | BREAK_EVEN_GUARD 54 avgR -0.296 net -$160 "
                     "| TRAILING_SLOW_TF 99 avgR +3.194 net +$3,162\n"
                     "classify_regime = SHORT_ONLY all rows (NOT direction source); 1H trend gate is.\n")
    except Exception:
        pass
    return dest

def dashboard_thread():
    """Runs in background, refreshes display every 30 seconds."""
    while True:
        try:
            time.sleep(DASHBOARD_INTERVAL)
            with _dashboard_data["lock"]:
                accounts = _dashboard_data["accounts"]
                db       = _dashboard_data["db"]
                regime   = _dashboard_data["regime"]
            if not accounts or not db:
                continue
            _render_dashboard(accounts, db, regime)
        except Exception:
            pass

def _render_dashboard(accounts: dict, db: Database, regime: str):
    os.system("cls" if os.name == "nt" else "clear")
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    print(Fore.CYAN + Style.BRIGHT + "═" * 80)
    print("  MOMENTUM BOT v1 — PHASE A  ·  2 lanes  ·  paper")
    print(f"  {now}  ·  Regime: {regime}")
    print("═" * 80 + Style.RESET_ALL)

    # Check minimum sample
    any_short = any(db.stats(n)["trades"] >= MIN_TRADES_SAMPLE
                    for n in ["L_TRAIL","S_TRAIL"])
    if not any_short:
        print(f"\n  {Fore.YELLOW}⚠ Minimum {MIN_TRADES_SAMPLE} trades not yet "
              f"reached — results preliminary{Style.RESET_ALL}\n")

    # Main stats table
    rows = []
    for name, acct in accounts.items():
        s   = db.stats(name)
        pnl = s["net_pnl"]
        rc  = Fore.GREEN if pnl >= 0 else Fore.RED
        rows.append([
            name,
            acct.cfg["label"][:28],
            f"${acct.balance:,.0f}",
            f"${acct.open_pnl:>+,.0f}",
            f"${acct.equity:,.0f}",
            f"{len(acct.positions)}/{MAX_OPEN_POSITIONS}",
            s["trades"],
            f"{s['win_rate']:.0f}%",
            f"{s['avg_r']:>+.3f}",
            f"{s['profit_factor']:.2f}",
            rc + f"${pnl:>+,.0f}" + Style.RESET_ALL,
            f"{s['avg_mfe']:>+.2f}",
            f"{s['avg_mae']:>.2f}",
            f"{s['avg_retention']:.0f}%",
        ])
    print(tabulate(rows,
                   headers=["Bot","Label","Bal","OpenPnL","Equity",
                             "Pos","Trades","WR","AvgR","PF","NetPnL",
                             "AvgMFE","AvgMAE","Retain"],
                   tablefmt="simple"))

    # Open positions with live MFE/MAE
    has_pos = any(acct.positions for acct in accounts.values())
    if has_pos:
        print(f"\n  {Fore.WHITE}Open positions:{Style.RESET_ALL}")
        for name, acct in accounts.items():
            for sym, pos in acct.positions.items():
                ur  = pos.unrealized_r()
                rc2 = Fore.GREEN if ur >= 0 else Fore.RED
                dur = (datetime.now(timezone.utc) -
                       pos.entry_time).total_seconds() / 60
                print(f"    {name} {sym:<14} {pos.direction:<6} "
                      f"cur={rc2}{ur:>+.2f}R{Style.RESET_ALL}  "
                      f"MFE={pos.mfe_r:>+.2f}R  "
                      f"MAE={pos.mae_r:>.2f}R  "
                      f"SL={pos.stop_loss:.4f}  "
                      f"{'trail' if pos.trailing_act else 'be' if pos.breakeven_act else 'init'}  "
                      f"{dur:.0f}m")

    # Comparisons
    print(f"\n  {Fore.WHITE}Key comparisons:{Style.RESET_ALL}")
    comparisons = [
        ("Long vs Short (real lanes, avg R)", "L_TRAIL", "S_TRAIL"),
    ]
    for label, a_name, b_name in comparisons:
        sa = db.stats(a_name)
        sb = db.stats(b_name)
        dr = sb["avg_r"] - sa["avg_r"]
        rc = Fore.GREEN if dr >= 0 else Fore.RED
        print(f"    {label:<40} "
              f"{a_name}={sa['avg_r']:>+.3f}R  "
              f"{b_name}={sb['avg_r']:>+.3f}R  "
              f"delta={rc}{dr:>+.3f}R{Style.RESET_ALL}")

    sh = _rt.get("shadow")
    if sh is not None:
        ss = sh.summary()
        def _nr(l): return ss.get(l, {}).get("net_R", 0.0)
        print(f"\n  {Fore.WHITE}Shadow net R (vs BASE):{Style.RESET_ALL} "
              f"BASE={_nr('BASE'):+.1f}  BASE_NET_BE={_nr('BASE_NET_BE'):+.1f}  "
              f"BE_05={_nr('GUARD_BE_05'):+.1f}  GREEN_05={_nr('GUARD_GREEN_05'):+.1f}  "
              f"LADDER_S={_nr('GUARD_LADDER_SIMPLE'):+.1f}  LADDER_STR={_nr('GUARD_LADDER_STRICT'):+.1f}  "
              f"LOOSE={_nr('GUARD_LOOSE'):+.1f}   (full: shadow_exit_summary.csv)")

    print(f"\n  Strategy loop: {LOOP_INTERVAL_SEC}s  Fast watcher: {FAST_WATCH_SECS}s  "
          f"Dashboard: {DASHBOARD_INTERVAL}s  Ctrl+C to stop")


# ══════════════════════════════════════════════════════════════════
# REPORTS
# ══════════════════════════════════════════════════════════════════

def _report_section(name: str, label: str, s: dict, bal: float) -> list:
    rf = abs(s["net_pnl"] / s["max_dd"]) if s["max_dd"] != 0 else 0
    return [
        f"{name} — {label}",
        f"  Trades           : {s['trades']}",
        f"  Win Rate         : {s['win_rate']:.1f}%",
        f"  Avg R            : {s['avg_r']:.3f}",
        f"  Profit Factor    : {s['profit_factor']:.2f}",
        f"  Net PnL          : ${s['net_pnl']:+,.2f}",
        f"  Max Drawdown     : {s['max_dd']:.2f}%",
        f"  Recovery Factor  : {rf:.2f}",
        f"  Expectancy       : {s['expectancy']:.4f}R",
        f"  Avg MFE          : {s['avg_mfe']:+.3f}R",
        f"  Avg MAE          : {s['avg_mae']:+.3f}R",
        f"  Avg MFD          : {s['avg_mfd']:+.3f}R",
        f"  Avg Retention    : {s['avg_retention']:.1f}%",
        f"  Longest Win Str  : {s['win_streak']}",
        f"  Longest Lose Str : {s['lose_streak']}",
        f"  Balance          : ${bal:,.2f}",
        "",
    ]

def write_report(accounts: dict, db: Database, title: str, path: str):
    lines = [title, "=" * 64, ""]
    for name, acct in accounts.items():
        s = db.stats(name)
        lines += _report_section(name, acct.cfg["label"], s, acct.balance)
    lines += ["KEY COMPARISONS", "─" * 40]
    pairs = [
        ("Long vs Short (real lanes)", "L_TRAIL", "S_TRAIL"),
    ]
    for label, a, b in pairs:
        sa = db.stats(a); sb = db.stats(b)
        dr = sb["avg_r"] - sa["avg_r"]
        winner = b if dr > 0 else a if dr < 0 else "TIE"
        lines.append(f"  {label:<30} {a}={sa['avg_r']:>+.3f}  "
                     f"{b}={sb['avg_r']:>+.3f}  delta={dr:>+.3f}  → {winner}")
    lines += ["", "=" * 64]
    with open(path,"w") as f:
        f.write("\n".join(lines))
    print(f"\n  {Fore.GREEN}Report → {path}{Style.RESET_ALL}")


# ══════════════════════════════════════════════════════════════════
# MAIN
# ══════════════════════════════════════════════════════════════════

def _write_shadow_report(shadow, path):
    """P7: BASE vs candidate guard lanes — net_R, PF, green-to-red, saved/lost runners."""
    s = shadow.summary()
    lines = ["SHADOW EXIT COMPARISON (BASE control vs candidate guards)", "=" * 78,
             "Honest cost model: fees+slippage on LEVERAGED notional (qty=size*LEV).",
             "BASE = the real exit. Guards are SHADOW-ONLY; they never touched real trades.", ""]
    lines.append(f"{'lane':<16}{'trd':>5}{'net_R':>9}{'avgR':>8}{'PF':>7}{'g2r':>6}"
                 f"{'saved':>7}{'lostRun':>9}{'giveR':>8}")
    lines.append("-" * 78)
    for ln in shx.LANES:
        d = s.get(ln, {"trades": 0})
        if d.get("trades", 0) == 0:
            lines.append(f"{ln:<16}{0:>5}"); continue
        pf = d["pf"]; pfs = "inf" if pf == float("inf") else f"{pf:.2f}"
        lines.append(f"{ln:<16}{d['trades']:>5}{d['net_R']:>9.2f}{d['avg_R']:>8.3f}{pfs:>7}"
                     f"{d['green_to_red']:>6}{d['saved_green']:>7}{d['lost_runner']:>9}{d['avg_giveback_R']:>8.2f}")
    lines.append("-" * 78)
    lines.append("g2r=MFE>=0.5R then closed negative. saved=green saved. lostRun=>=2R MFE given back >2R.")
    txt = "\n".join(lines)
    print("\n" + txt)
    try:
        with open(path, "w") as fh:
            fh.write(txt + "\n")
    except Exception:
        pass


def main():
    print(Fore.CYAN + Style.BRIGHT + "\n" + "═" * 62)
    print("  MOMENTUM BOT v1 — PHASE A")
    print("  2 lanes (L_TRAIL, S_TRAIL)  ·  de-inverted + 1H trend gate")
    print("  trailing winners  ·  shadow supervisor  ·  paper only")
    print("═" * 62 + Style.RESET_ALL + "\n")

    arch = archive_baseline()
    if arch:
        print(f"  {Fore.GREEN}Archived baseline -> {arch}{Style.RESET_ALL}")
    db   = Database(DB_PATH)
    feed = MarketFeed()
    shadow = shx.ShadowTracker(SHADOW_FEES, log_dir=".")

    print("\n  Initialising bots...")
    accounts: dict[str, PaperAccount] = {}
    csv_logs: dict[str, CSVLogger]    = {}
    for cfg in BOTS:
        name = cfg["name"]
        csv_logs[name] = CSVLogger(f"research_{name.lower()}.csv")
        accounts[name] = PaperAccount(cfg, db, csv_logs[name])

    print(f"\n  Starting balance  : ${STARTING_BALANCE:,.2f} per bot")
    print(f"  Max positions     : {MAX_OPEN_POSITIONS}")
    print(f"  Risk per trade    : ${STARTING_BALANCE * FIXED_RISK_PCT:.2f}")
    print(f"  WG thresholds     : BE={WG_BE_R}R Trail={WG_TRAIL_R}R")
    print(f"  Symbols           : "
          f"{', '.join(s.replace('/USDT','') for s in SYMBOLS)}")
    print(f"  Strategy loop     : {LOOP_INTERVAL_SEC}s")
    print(f"  Dashboard refresh : {DASHBOARD_INTERVAL}s\n")

    # Update shared state for dashboard thread
    with _dashboard_data["lock"]:
        _dashboard_data["accounts"] = accounts
        _dashboard_data["db"]       = db

    _rt["feed"] = feed; _rt["accounts"] = accounts; _rt["shadow"] = shadow

    # Start dashboard thread
    t = threading.Thread(target=dashboard_thread, daemon=True)
    t.start()
    # Start INDEPENDENT fast exit watcher (every %ds) — separate from entry scan
    fw = threading.Thread(target=fast_exit_watcher, daemon=True)
    fw.start()
    print(f"  {Fore.GREEN}Fast exit watcher running every {FAST_WATCH_SECS}s (entries scan every {LOOP_INTERVAL_SEC}s){Style.RESET_ALL}")

    last_daily  = datetime.now(timezone.utc)
    last_weekly = datetime.now(timezone.utc)

    while True:
        try:
            t0     = time.time()
            regime = feed.regime()

            # Update regime for dashboard
            with _dashboard_data["lock"]:
                _dashboard_data["regime"] = regime

            for symbol in SYMBOLS:
                sig = feed.signals(symbol)
                if sig is None:
                    continue
                _rt["mkt"][symbol] = {"ohlcv_5m": sig.get("ohlcv_5m", []),
                                      "slope_fast": sig.get("slope_fast", 0.0),
                                      "vol_ratio": sig.get("vol_ratio", 1.0),
                                      "regime": regime}
                with _rt["lock"]:
                    for acct in accounts.values():
                        process_symbol(acct, symbol, sig, regime)
                time.sleep(0.1)

            # Reports
            now = datetime.now(timezone.utc)
            if (now - last_daily).total_seconds() >= REPORT_INTERVAL_H * 3600:
                date = now.strftime("%Y%m%d")
                write_report(accounts, db,
                             f"DAILY RESEARCH REPORT — {date}",
                             f"research_daily_{date}.txt")
                shadow.write_summary("shadow_exit_summary.csv")
                _write_shadow_report(shadow, f"shadow_report_{date}.txt")
                last_daily = now
            if (now - last_weekly).total_seconds() >= WEEKLY_INTERVAL_D * 86400:
                date = now.strftime("%Y%m%d")
                write_report(accounts, db,
                             f"WEEKLY RESEARCH REPORT — {date}",
                             f"research_weekly_{date}.txt")
                last_weekly = now

            time.sleep(max(0, LOOP_INTERVAL_SEC - (time.time() - t0)))

        except KeyboardInterrupt:
            print(f"\n\n  {Fore.YELLOW}Stopped. Writing reports..."
                  f"{Style.RESET_ALL}")
            _rt["stop"] = True
            shadow.write_summary("shadow_exit_summary.csv")
            _write_shadow_report(shadow,
                f"shadow_report_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M')}.txt")
            write_report(accounts, db,
                         f"FINAL RESEARCH REPORT — "
                         f"{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M')}",
                         f"research_final_"
                         f"{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M')}.txt")
            break
        except Exception as e:
            print(f"\n  {Fore.RED}Error: {e}{Style.RESET_ALL}")
            traceback.print_exc()
            time.sleep(30)


if __name__ == "__main__":
    main()
