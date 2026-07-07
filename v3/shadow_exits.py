"""shadow_exits.py (v3) — SHADOW exit measurement engine.

Runs candidate exit policies in parallel on every real trade WITHOUT touching it.
All candidates are compared against **shadow BASE** (the real exit re-priced with the
same net-cost model) — never against the DB's final_r (different math model).

activation_mode = "ticker_sampled": floors/stops are evaluated on the 2s ticker, not
true wick_touch or close_confirmed (those are not implemented yet).
"""
import json
import os
import statistics
import time

import strategy_engine as se

# BASE = real exit (control). BASE_NET_BE = real BE-trigger but to TRUE net breakeven.
LANES = ["BASE", "BASE_NET_BE", "GUARD_BE_05", "GUARD_GREEN_05",
         "GUARD_LADDER_SIMPLE", "GUARD_LADDER_STRICT", "GUARD_LOOSE",
         "PARTIAL_25", "TIME_DECAY"]
GUARD_VIA_SCHEDULE = {"BASE_NET_BE", "GUARD_BE_05", "GUARD_GREEN_05",
                      "GUARD_LADDER_SIMPLE", "GUARD_LADDER_STRICT", "GUARD_LOOSE"}
RUNNER_THRESHOLDS = (4, 8, 12, 20)
ACTIVATION_MODE = "ticker_sampled"


def _blank_lane(ln):
    return {"lane": ln, "highest_R": -1e9, "lowest_R": 1e9,
            "floor_R": None, "stop_price": None, "would_exit": False,
            "exit_price": None, "exit_reason": None, "exit_net_R": None,
            "floor_ts": None, "exit_ts": None, "partial_done": False, "partial_R": None}


class ShadowTracker:
    def __init__(self, fees, log_dir=".",
                 partial_take_r=2.0, partial_frac=0.25, time_decay_secs=20 * 60):
        self.r = dict(fees)
        self.log_dir = log_dir
        self.partial_take_r = partial_take_r
        self.partial_frac = partial_frac
        self.time_decay_secs = time_decay_secs
        self.open = {}
        self.closed = []
        os.makedirs(log_dir, exist_ok=True)
        self.shadow_log = os.path.join(log_dir, "shadow_exits.jsonl")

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
                   history_complete=True):
        ts = ts if ts is not None else time.time()
        if isinstance(key, (tuple, list)) and len(key) >= 2:
            source_lane, symbol = key[0], key[1]   # key = (lane_name, symbol)
        else:
            source_lane, symbol = None, key
        self.open[key] = {
            "key": key, "side": side, "entry": entry_price, "qty": qty,
            "risk": risk_dollars, "symbol": symbol, "source_lane": source_lane,
            "open_ts": ts, "mfe_R": -1e9, "mae_R": 1e9, "last_high_ts": ts,
            "history_complete": bool(history_complete),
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
                floor = self._time_decay_floor(t, s, ts)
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

    def _time_decay_floor(self, t, s, ts):
        """Stall-based: arm at +0.5R; if no NEW high for N/2N/3N secs, tighten to 0/+0.1/+0.25R.
        Resets on every new MFE high (trade-level last_high_ts). Floors only ratchet up."""
        if s["highest_R"] < 0.5:
            return None
        stall = ts - t["last_high_ts"]
        N = self.time_decay_secs
        if stall >= 3 * N:
            return 0.25
        if stall >= 2 * N:
            return 0.10
        if stall >= 1 * N:
            return 0.0
        return None  # armed but not stalled -> ride (no floor yet)

    def _tick_partial(self, t, s, cr, price, ts):
        if not s["partial_done"] and s["highest_R"] >= self.partial_take_r:
            s["partial_done"] = True
            s["partial_R"] = cr
            s["floor_ts"] = ts
        ladder = se.lane_floor_r("GUARD_LADDER_SIMPLE", s["highest_R"])
        if ladder is None:
            return
        if s["floor_R"] is None or ladder > s["floor_R"]:
            s["floor_R"] = ladder
            s["stop_price"] = self._stop_for(t, ladder)
        sp = s["stop_price"]
        breached = (price <= sp) if t["side"] == "long" else (price >= sp)
        if breached:
            rem_R = self._net_r(t, sp)
            blended = (self.partial_frac * s["partial_R"] + (1 - self.partial_frac) * rem_R) \
                if s["partial_done"] else rem_R
            s["would_exit"] = True
            s["exit_price"] = sp
            s["exit_reason"] = "PARTIAL_25_blend"
            s["exit_net_R"] = blended
            s["exit_ts"] = ts

    def close_trade(self, key, real_exit_price, real_exit_reason, ts=None):
        t = self.open.pop(key, None)
        if not t:
            return []
        ts = ts if ts is not None else time.time()
        real_R = self._net_r(t, real_exit_price)   # this is shadow BASE
        mfe = t["mfe_R"] if t["mfe_R"] > -1e8 else 0.0
        mae = t["mae_R"] if t["mae_R"] < 1e8 else 0.0

        results = {}
        for ln, s in t["lanes"].items():
            if ln == "BASE":
                results[ln] = (real_R, real_exit_price, real_exit_reason, False)
            elif s["would_exit"]:
                results[ln] = (s["exit_net_R"], s["exit_price"], s["exit_reason"], True)
            else:
                results[ln] = (real_R, real_exit_price, f"{ln}_held_to_close", False)
        base_R = results["BASE"][0]

        recs = []
        for ln in LANES:
            exit_R, exit_price, reason, early = results[ln]
            s = t["lanes"][ln]
            rec = {
                "trade_key": str(key), "real_symbol": t["symbol"], "source_lane": t["source_lane"],
                "side": t["side"], "candidate_lane": ln,
                "shadow_base_exit_R": round(base_R, 4),
                "candidate_exit_R": round(exit_R, 4),
                "delta_R_vs_shadow_base": round(exit_R - base_R, 4),
                "candidate_would_exit_early": bool(early),
                "candidate_exit_reason": reason,
                "candidate_floor_R": s["floor_R"],
                "candidate_stop_price": s["stop_price"],
                "mfe_R": round(mfe, 4), "mae_R": round(mae, 4),
                "giveback_R": round(mfe - exit_R, 4),
                "saved_from_red": bool(base_R < 0 and exit_R >= 0),
                "worsened_trade": bool(exit_R < base_R),
                "killed_runner_before_4R": bool(mfe >= 4 and early and exit_R < 4),
                "killed_runner_before_8R": bool(mfe >= 8 and early and exit_R < 8),
                "killed_runner_before_12R": bool(mfe >= 12 and early and exit_R < 12),
                "killed_runner_before_20R": bool(mfe >= 20 and early and exit_R < 20),
                "activation_mode": ACTIVATION_MODE,
                "shadow_history_complete": t["history_complete"],
                "open_ts": t["open_ts"], "exit_ts": ts,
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

    # ---- reporting (compare candidates vs shadow BASE; complete-history only by default) ----
    def summary(self, complete_only=True):
        out = {}
        for ln in LANES:
            rows = [r for r in self.closed if r["candidate_lane"] == ln]
            ranked = [r for r in rows if r["shadow_history_complete"]] if complete_only else rows
            n = len(ranked)
            if n == 0:
                out[ln] = {"trades": 0,
                           "shadow_history_incomplete_count": sum(1 for r in rows if not r["shadow_history_complete"])}
                continue
            wins = [r for r in ranked if r["candidate_exit_R"] > 0]
            gw = sum(r["candidate_exit_R"] for r in wins)
            gl = sum(-r["candidate_exit_R"] for r in ranked if r["candidate_exit_R"] <= 0)
            deltas = [r["delta_R_vs_shadow_base"] for r in ranked]

            def gb(thr):
                xs = [r["giveback_R"] for r in ranked if r["mfe_R"] >= thr]
                return round(sum(xs) / len(xs), 4) if xs else 0.0
            out[ln] = {
                "trades": n,
                "net_R": round(sum(r["candidate_exit_R"] for r in ranked), 3),
                "avg_R": round(sum(r["candidate_exit_R"] for r in ranked) / n, 4),
                "profit_factor": round(gw / gl, 3) if gl > 0 else (float("inf") if gw > 0 else 0.0),
                "win_rate": round(len(wins) / n * 100, 1),
                "would_exit_early_count": sum(1 for r in ranked if r["candidate_would_exit_early"]),
                "mfe_ge_0_5_then_neg": sum(1 for r in ranked if r["mfe_R"] >= 0.5 and r["candidate_exit_R"] < 0),
                "mfe_ge_1_then_neg": sum(1 for r in ranked if r["mfe_R"] >= 1 and r["candidate_exit_R"] < 0),
                "mfe_ge_2_then_neg": sum(1 for r in ranked if r["mfe_R"] >= 2 and r["candidate_exit_R"] < 0),
                "mfe_ge_4_then_neg": sum(1 for r in ranked if r["mfe_R"] >= 4 and r["candidate_exit_R"] < 0),
                "saved_from_red_count": sum(1 for r in ranked if r["saved_from_red"]),
                "worsened_trade_count": sum(1 for r in ranked if r["worsened_trade"]),
                "avg_delta_R_vs_shadow_base": round(sum(deltas) / n, 4),
                "median_delta_R_vs_shadow_base": round(statistics.median(deltas), 4),
                "total_delta_R_vs_shadow_base": round(sum(deltas), 3),
                "avg_giveback_R": round(sum(r["giveback_R"] for r in ranked) / n, 4),
                "avg_giveback_R_mfe_ge_4": gb(4), "avg_giveback_R_mfe_ge_8": gb(8),
                "avg_giveback_R_mfe_ge_12": gb(12), "avg_giveback_R_mfe_ge_20": gb(20),
                "killed_runner_before_4R": sum(1 for r in ranked if r["killed_runner_before_4R"]),
                "killed_runner_before_8R": sum(1 for r in ranked if r["killed_runner_before_8R"]),
                "killed_runner_before_12R": sum(1 for r in ranked if r["killed_runner_before_12R"]),
                "killed_runner_before_20R": sum(1 for r in ranked if r["killed_runner_before_20R"]),
                "shadow_history_incomplete_count": sum(1 for r in rows if not r["shadow_history_complete"]),
            }
        return out

    def write_summary(self, path):
        s = self.summary()
        cols = ["trades", "net_R", "avg_R", "profit_factor", "win_rate", "would_exit_early_count",
                "mfe_ge_0_5_then_neg", "mfe_ge_1_then_neg", "mfe_ge_2_then_neg", "mfe_ge_4_then_neg",
                "saved_from_red_count", "worsened_trade_count", "avg_delta_R_vs_shadow_base",
                "median_delta_R_vs_shadow_base", "total_delta_R_vs_shadow_base", "avg_giveback_R",
                "avg_giveback_R_mfe_ge_4", "avg_giveback_R_mfe_ge_8", "avg_giveback_R_mfe_ge_12",
                "avg_giveback_R_mfe_ge_20", "killed_runner_before_4R", "killed_runner_before_8R",
                "killed_runner_before_12R", "killed_runner_before_20R", "shadow_history_incomplete_count"]
        try:
            with open(path, "w") as fh:
                fh.write("candidate_lane," + ",".join(cols) + "\n")
                for ln in LANES:
                    d = s.get(ln, {"trades": 0})
                    fh.write(ln + "," + ",".join(str(d.get(c, "")) for c in cols) + "\n")
        except Exception:
            pass
        return s
