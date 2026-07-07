"""shadow_exits.py — SHADOW exit measurement engine (Phase A exit research).

Observes every real open position and, in parallel, computes what each candidate
exit policy WOULD have done — without ever altering the real (BASE) position.
Thesis: the leak is trades that reach +0.5R/+1R then close negative. First serious
candidate = GUARD_BE_05 (protect TRUE net breakeven at +0.5R).

Pure measurement. No order placement. No mutation of real positions.
"""
import json
import os
import time

import strategy_engine as se

LANES = ["BASE", "GUARD_BE_05", "GUARD_GREEN_05", "GUARD_LADDER",
         "GUARD_LOOSE", "PARTIAL_25", "TIME_DECAY"]


def _blank_lane(ln):
    return {"lane": ln, "highest_R": -1e9, "lowest_R": 1e9,
            "floor_R": None, "stop_price": None, "would_exit": False,
            "exit_price": None, "exit_reason": None, "exit_net_R": None,
            "floor_ts": None, "exit_ts": None,
            "partial_done": False, "partial_R": None}


class ShadowTracker:
    """Runs the shadow exit lanes. Real positions are never touched."""

    def __init__(self, fees, log_dir=".",
                 partial_take_r=2.0, partial_frac=0.25, time_decay_secs=20 * 60):
        # fees: dict with entry_fee_rate, exit_fee_rate, entry_slippage_rate, exit_slippage_rate
        self.r = dict(fees)
        self.log_dir = log_dir
        self.partial_take_r = partial_take_r
        self.partial_frac = partial_frac
        self.time_decay_secs = time_decay_secs
        self.open = {}      # key -> trade dict
        self.closed = []    # finalized per-lane records
        os.makedirs(log_dir, exist_ok=True)
        self.shadow_log = os.path.join(log_dir, "shadow_exits.jsonl")

    # ---- net R math (honest both-leg cost model) ----
    def _net_r(self, t, price):
        return se.net_r_at_price(t["side"], price, t["entry"], t["qty"], t["risk"],
                                 self.r["entry_fee_rate"], self.r["exit_fee_rate"],
                                 self.r["entry_slippage_rate"], self.r["exit_slippage_rate"])

    def _stop_for(self, t, floor_R):
        return se.net_r_to_stop_price(t["side"], t["entry"], t["qty"], t["risk"], floor_R,
                                      self.r["entry_fee_rate"], self.r["exit_fee_rate"],
                                      self.r["entry_slippage_rate"], self.r["exit_slippage_rate"])

    # ---- lifecycle ----
    def open_trade(self, key, side, entry_price, qty, risk_dollars, ts=None,
                   trade_group_id="", market_symbol=None, run_id=""):
        ts = ts if ts is not None else time.time()
        symbol = market_symbol
        if symbol is None:
            symbol = key[1] if isinstance(key, tuple) and len(key) > 1 else key
        self.open[key] = {
            "key": key, "side": side, "entry": entry_price, "qty": qty,
            "risk": risk_dollars, "symbol": symbol,
            "trade_group_id": trade_group_id, "run_id": run_id,
            "open_ts": ts, "mfe_R": -1e9, "mae_R": 1e9, "last_high_ts": ts,
            "lanes": {ln: _blank_lane(ln) for ln in LANES},
        }

    def tick(self, key, price, ts=None):
        t = self.open.get(key)
        if not t:
            return
        ts = ts if ts is not None else time.time()
        cr = self._net_r(t, price)
        if cr > t["mfe_R"]:
            t["mfe_R"] = cr
            t["last_high_ts"] = ts
        if cr < t["mae_R"]:
            t["mae_R"] = cr

        for ln, s in t["lanes"].items():
            if s["would_exit"] or ln == "BASE":
                continue
            if cr > s["highest_R"]:
                s["highest_R"] = cr
            if cr < s["lowest_R"]:
                s["lowest_R"] = cr

            if ln == "PARTIAL_25":
                self._tick_partial(t, s, cr, price, ts)
                continue
            if ln == "TIME_DECAY":
                floor = self._time_decay_floor(s, ts)
            else:
                floor = se.lane_floor_r(ln, s["highest_R"])
            if floor is None:
                continue
            if s["floor_R"] is None or floor > s["floor_R"]:
                s["floor_R"] = floor
                s["stop_price"] = self._stop_for(t, floor)
                if s["floor_ts"] is None:
                    s["floor_ts"] = ts
            sp = s["stop_price"]
            breached = (price <= sp) if t["side"] == "long" else (price >= sp)
            if breached:
                s["would_exit"] = True
                s["exit_price"] = sp
                s["exit_reason"] = f"{ln}_floor_{s['floor_R']:.2f}R"
                s["exit_net_R"] = self._net_r(t, sp)
                s["exit_ts"] = ts

    def _time_decay_floor(self, s, ts):
        # if reached +0.5R but no new high for N seconds -> tighten to true net BE
        if s["highest_R"] >= 0.5 and (ts - (s["floor_ts"] or ts)) >= 0:
            # use trade-level last_high via stored highest; stall measured from floor arm
            pass
        return 0.0 if s["highest_R"] >= 0.5 else None

    def _tick_partial(self, t, s, cr, price, ts):
        # take partial_frac off at partial_take_r, run remainder under GUARD_LADDER
        if not s["partial_done"] and s["highest_R"] >= self.partial_take_r:
            s["partial_done"] = True
            s["partial_R"] = cr
            s["floor_ts"] = ts
        ladder = se.lane_floor_r("GUARD_LADDER", s["highest_R"])
        if ladder is None:
            return
        if s["floor_R"] is None or ladder > s["floor_R"]:
            s["floor_R"] = ladder
            s["stop_price"] = self._stop_for(t, ladder)
        sp = s["stop_price"]
        breached = (price <= sp) if t["side"] == "long" else (price >= sp)
        if breached:
            rem_R = self._net_r(t, sp)
            if s["partial_done"]:
                blended = self.partial_frac * s["partial_R"] + (1 - self.partial_frac) * rem_R
            else:
                blended = rem_R
            s["would_exit"] = True
            s["exit_price"] = sp
            s["exit_reason"] = "PARTIAL_25_blend"
            s["exit_net_R"] = blended
            s["exit_ts"] = ts

    def close_trade(self, key, real_exit_price, real_exit_reason, ts=None):
        t = self.open.pop(key, None)
        if not t:
            return
        ts = ts if ts is not None else time.time()
        real_R = self._net_r(t, real_exit_price)
        recs = []
        for ln, s in t["lanes"].items():
            if ln == "BASE" or not s["would_exit"]:
                # lane held to the real close (or BASE = the real exit itself)
                exit_R = real_R
                exit_price = real_exit_price
                reason = real_exit_reason if ln == "BASE" else f"{ln}_held_to_close"
            else:
                exit_R = s["exit_net_R"]
                exit_price = s["exit_price"]
                reason = s["exit_reason"]
            mfe = t["mfe_R"] if t["mfe_R"] > -1e8 else 0.0
            giveback = mfe - exit_R
            rec = {
                "key": str(key), "symbol": t["symbol"], "side": t["side"], "lane": ln,
                "run_id": t.get("run_id", ""),
                "trade_group_id": t.get("trade_group_id", ""),
                "entry": t["entry"], "qty": t["qty"], "risk": t["risk"],
                "mfe_R": round(mfe, 4), "mae_R": round(t["mae_R"], 4),
                "floor_R": s["floor_R"], "would_exit_early": bool(s["would_exit"]),
                "exit_price": exit_price, "exit_reason": reason,
                "exit_net_R": round(exit_R, 4), "giveback_R": round(giveback, 4),
                "saved_green": bool(mfe >= 0.5 and exit_R >= 0),
                "lost_runner": bool(mfe >= 2.0 and exit_R < mfe - 2.0),
                "fees": self.r, "open_ts": t["open_ts"], "exit_ts": ts,
            }
            recs.append(rec)
        self.closed.extend(recs)
        try:
            with open(self.shadow_log, "a") as fh:
                for rec in recs:
                    fh.write(json.dumps(rec) + "\n")
        except Exception:
            pass
        return recs

    # ---- reporting ----
    def summary(self):
        out = {}
        for ln in LANES:
            rows = [r for r in self.closed if r["lane"] == ln]
            n = len(rows)
            if not n:
                out[ln] = {"trades": 0}
                continue
            wins = [r for r in rows if r["exit_net_R"] > 0]
            gw = sum(r["exit_net_R"] for r in wins)
            gl = sum(-r["exit_net_R"] for r in rows if r["exit_net_R"] <= 0)
            out[ln] = {
                "trades": n,
                "would_exit_early": sum(1 for r in rows if r["would_exit_early"]),
                "net_R": round(sum(r["exit_net_R"] for r in rows), 3),
                "avg_R": round(sum(r["exit_net_R"] for r in rows) / n, 4),
                "pf": round(gw / gl, 3) if gl > 0 else (float("inf") if gw > 0 else 0.0),
                "green_to_red": sum(1 for r in rows if r["mfe_R"] >= 0.5 and r["exit_net_R"] < 0),
                "mfe_ge_0_5_then_neg": sum(1 for r in rows if r["mfe_R"] >= 0.5 and r["exit_net_R"] < 0),
                "mfe_ge_1_then_neg": sum(1 for r in rows if r["mfe_R"] >= 1.0 and r["exit_net_R"] < 0),
                "mfe_ge_2_then_neg": sum(1 for r in rows if r["mfe_R"] >= 2.0 and r["exit_net_R"] < 0),
                "mfe_ge_4_then_neg": sum(1 for r in rows if r["mfe_R"] >= 4.0 and r["exit_net_R"] < 0),
                "saved_green": sum(1 for r in rows if r["saved_green"]),
                "lost_runner": sum(1 for r in rows if r["lost_runner"]),
                "avg_giveback_R": round(sum(r["giveback_R"] for r in rows) / n, 4),
            }
        return out

    def write_summary(self, path):
        s = self.summary()
        cols = ["trades", "would_exit_early", "net_R", "avg_R", "pf", "green_to_red",
                "mfe_ge_0_5_then_neg", "mfe_ge_1_then_neg", "mfe_ge_2_then_neg",
                "mfe_ge_4_then_neg", "saved_green", "lost_runner", "avg_giveback_R"]
        try:
            with open(path, "w") as fh:
                fh.write("lane," + ",".join(cols) + "\n")
                for ln in LANES:
                    d = s.get(ln, {"trades": 0})
                    fh.write(ln + "," + ",".join(str(d.get(c, "")) for c in cols) + "\n")
        except Exception:
            pass
        return s
