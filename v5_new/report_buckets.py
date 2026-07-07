#!/usr/bin/env python3
"""v5_new RECOVERY-MATH report (honest fees + margin sizing + exit slippage).
Run after a run:  python report_buckets.py [phase_a_trades.db] [--all-runs]

Sections:
  1. LANE SUMMARY        — 8 v5_new lanes (trail/ratchet pairs x 1m/15m stops).
  2. 15M TWIN vs 1M      — matched trade_group_id pairs: does the edge survive
                           when fee drag drops from ~1R to ~0.1R per trade?
  3. SYMBOL BREAKDOWN    — every short lane x symbol.
  4. COST AUDIT          — fees/notional/margin per lane (honest-math verification).

Default scope: LATEST run_id. --all-runs for everything.
"""
import sqlite3, sys, os, json, glob, statistics

DB = "phase_a_trades.db"
ALL_RUNS = False
for a in sys.argv[1:]:
    if a == "--all-runs":
        ALL_RUNS = True
    else:
        DB = a

V5_LANES = ["S_TRAIL", "S_RATCHET", "L_TRAIL", "L_RATCHET",
            "S_TRAIL_15M", "S_RATCHET_15M", "L_TRAIL_15M", "L_RATCHET_15M"]
SHORT_LANES = ["S_TRAIL", "S_RATCHET", "S_TRAIL_15M", "S_RATCHET_15M"]
SYMBOLS = ["BTC/USDT", "ETH/USDT", "BNB/USDT", "LINK/USDT", "SOL/USDT", "AVAX/USDT"]
JUNK_R = 0.5

TWIN_PAIRS = [
    ("S_TRAIL_15M",   "S_TRAIL"),
    ("L_TRAIL_15M",   "L_TRAIL"),
    ("S_RATCHET_15M", "S_RATCHET"),
    ("L_RATCHET_15M", "L_RATCHET"),
]


def load():
    if not os.path.exists(DB):
        sys.exit(f"no db: {DB}")
    c = sqlite3.connect(DB); c.row_factory = sqlite3.Row
    rows = [dict(r) for r in c.execute("SELECT * FROM trades ORDER BY id")]
    c.close()
    if not rows:
        sys.exit("no trades in db")
    run_ids = sorted({r.get("run_id") or "" for r in rows})
    latest = run_ids[-1]
    if not ALL_RUNS:
        rows = [r for r in rows if (r.get("run_id") or "") == latest]
    for r in rows:
        r["lane"] = r.get("bot_name")
        r["fr"]   = r.get("final_r") or 0.0
        r["mfe"]  = r.get("mfe_r") or 0.0
        r["net"]  = r.get("net_pnl") or 0.0
        r["tg"]   = r.get("trade_group_id")
    scope = "ALL RUNS" if ALL_RUNS else f"run {latest}"
    return rows, scope


def by_lane(rows):
    d = {}
    for r in rows:
        d.setdefault(r["lane"], []).append(r)
    return d


def dd_dollars(rs):
    cum = peak = dd = 0.0
    for r in sorted(rs, key=lambda x: x.get("exit_time") or ""):
        cum += r["net"]; peak = max(peak, cum); dd = max(dd, peak - cum)
    return dd


def print_lane_summary(lanes):
    print("=" * 130)
    print("1. LANE SUMMARY — v5_new RECOVERY MATH ($250 account, $2.50 margin/trade)")
    print("=" * 130)
    print(f"  {'lane':<16}{'trd':>5}{'net$':>10}{'avgR':>8}{'PF':>7}{'win%':>6}"
          f"{'maxDD$':>9}{'avgMFE':>8}{'g2r.5':>7}{'<.5R n':>7}{'4R+':>5}{'8R+':>5}"
          f"{'avg fee$':>9}{'avg notl$':>10}")
    print("  " + "-" * 118)
    for ln in V5_LANES:
        rs = lanes.get(ln)
        if not rs:
            print(f"  {ln:<16}{'0':>5}   (no trades)")
            continue
        n = len(rs)
        net = sum(r["net"] for r in rs)
        wins = [r for r in rs if r["net"] > 0]
        gw = sum(r["net"] for r in wins)
        gl = sum(-r["net"] for r in rs if r["net"] <= 0)
        pf = (gw / gl) if gl > 0 else 0.0
        fees = [(r.get("gross_pnl") or 0) - r["net"] for r in rs]
        notl = [r.get("notional_used") or 0 for r in rs]
        print(f"  {ln:<16}{n:>5}{net:>10.2f}{sum(r['fr'] for r in rs)/n:>8.3f}"
              f"{pf:>7.2f}{len(wins)/n*100:>6.1f}{dd_dollars(rs):>9.2f}"
              f"{sum(r['mfe'] for r in rs)/n:>8.2f}"
              f"{sum(1 for r in rs if r['mfe']>=0.5 and r['fr']<0):>7}"
              f"{sum(1 for r in rs if r['mfe']<JUNK_R):>7}"
              f"{sum(1 for r in rs if r['mfe']>=4):>5}"
              f"{sum(1 for r in rs if r['mfe']>=8):>5}"
              f"{statistics.mean(fees):>9.4f}{statistics.mean(notl):>10.2f}")
    extra = sorted(ln for ln in lanes if ln not in V5_LANES)
    if extra:
        print(f"\n  NOT in v5_new lane set (present in DB): {', '.join(extra)}")


def print_twins(lanes):
    print("\n" + "=" * 130)
    print("2. 15M-STOP TWIN vs 1M PARENT — matched trade_group_id pairs (fee-drag escape test)")
    print("=" * 130)
    for twin, parent in TWIN_PAIRS:
        trs = lanes.get(twin, []); prs = lanes.get(parent, [])
        if not prs and not trs:
            print(f"\n  -- {twin} vs {parent}: no trades either side --")
            continue
        tmap = {r["tg"]: r for r in trs if r["tg"]}
        pmap = {r["tg"]: r for r in prs if r["tg"]}
        common = [(tmap[tg], pmap[tg]) for tg in tmap if tg in pmap]
        print(f"\n  -- {twin} ({len(trs)} trd) vs {parent} ({len(prs)} trd) --")
        if common:
            deltas = [t_["fr"] - p_["fr"] for t_, p_ in common]
            dnet   = [t_["net"] - p_["net"] for t_, p_ in common]
            w = sum(1 for d in deltas if d > 1e-9)
            l = sum(1 for d in deltas if d < -1e-9)
            print(f"    matched pairs: {len(common)}   sum dR {sum(deltas):+.2f}"
                  f"   avg dR {statistics.mean(deltas):+.3f}"
                  f"   median dR {statistics.median(deltas):+.3f}"
                  f"   W/L/T {w}/{l}/{len(deltas)-w-l}"
                  f"   sum d$ {sum(dnet):+.2f}")
        t_only = [r for tg, r in tmap.items() if tg not in pmap]
        p_only = [r for tg, r in pmap.items() if tg not in tmap]
        print(f"    twin-only entries: {len(t_only)} (net$ {sum(r['net'] for r in t_only):+.2f})"
              f"   parent-only: {len(p_only)} (net$ {sum(r['net'] for r in p_only):+.2f})")


def print_symbols(lanes):
    print("\n" + "=" * 130)
    print("3. SYMBOL BREAKDOWN — short lanes")
    print("=" * 130)
    print(f"  {'lane':<16}{'symbol':<8}{'trd':>5}{'net$':>10}{'avgR':>8}{'<.5R n':>8}{'4R+':>5}{'8R+':>5}")
    print("  " + "-" * 66)
    for ln in SHORT_LANES:
        for sym in SYMBOLS:
            srs = [r for r in lanes.get(ln, []) if r.get("symbol") == sym]
            if not srs:
                continue
            n = len(srs)
            print(f"  {ln:<16}{sym.replace('/USDT',''):<8}{n:>5}"
                  f"{sum(r['net'] for r in srs):>10.2f}"
                  f"{sum(r['fr'] for r in srs)/n:>8.3f}"
                  f"{sum(1 for r in srs if r['mfe']<JUNK_R):>8}"
                  f"{sum(1 for r in srs if r['mfe']>=4):>5}"
                  f"{sum(1 for r in srs if r['mfe']>=8):>5}")


def print_cost_audit(rows):
    print("\n" + "=" * 130)
    print("4. COST AUDIT — honest-math verification (positions must be holdable)")
    print("=" * 130)
    margins = [r.get("margin_used") or 0 for r in rows]
    notls   = [r.get("notional_used") or 0 for r in rows]
    fees    = [(r.get("gross_pnl") or 0) - (r.get("net_pnl") or 0) for r in rows]
    bad     = sum(1 for m in margins if m > 250)
    if rows:
        print(f"  trades: {len(rows)}   margin/trade: median ${statistics.median(margins):.2f}"
              f"   notional: median ${statistics.median(notls):.2f}"
              f"   fee/trade: median ${statistics.median(fees):.4f}")
        print(f"  trades needing more margin than the $250 account: {bad} "
              f"{'<-- MUST BE 0' if bad else '(OK — every position holdable)'}")
        by_tf = {}
        for r in rows:
            by_tf.setdefault(r.get("stop_tf") or "?", []).append(r)
        for tf, rs in sorted(by_tf.items()):
            f_ = [(r.get("gross_pnl") or 0) - (r.get("net_pnl") or 0) for r in rs]
            rd = [r.get("risk_dollars") or 0 for r in rs]
            drag = [f/r_ for f, r_ in zip(f_, rd) if r_ > 0]
            if drag:
                print(f"  stop_tf={tf}: {len(rs)} trades, median fee drag "
                      f"{statistics.median(drag):.2f}R per trade")


def main():
    rows, scope = load()
    lanes = by_lane(rows)
    print(f"v5_new RECOVERY-MATH REPORT — {DB} — scope: {scope}")
    print_lane_summary(lanes)
    print_twins(lanes)
    print_symbols(lanes)
    print_cost_audit([r for r in rows if r["lane"] in V5_LANES])
    print("\nVERDICT KEY: the 15m twins win if matched-pair avg dR > 0 AND their "
          "fee drag is ~0.1-0.2R vs ~1R+ on 1m lanes.\nDollars are honest cents "
          "now — judge R and PF, not the small absolute $.")


if __name__ == "__main__":
    main()
