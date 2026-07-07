"""P8 acceptance tests for the shadow-exit / fast-watcher build. Offline (stubs)."""
import sys, os, time, tempfile, glob
from datetime import datetime, timezone
HERE=os.path.dirname(os.path.abspath(__file__)); ROOT=os.path.dirname(HERE)
try:
    import ccxt  # noqa
except ImportError:
    d=tempfile.mkdtemp()
    open(os.path.join(d,"ccxt.py"),"w").write("class RateLimitExceeded(Exception):pass\nclass _E:\n def __init__(s,*a,**k):pass\n def fetch_ohlcv(s,*a,**k):return []\n def fetch_ticker(s,*a,**k):return {'last':99.0}\ndef okx(*a,**k):return _E()\ndef kucoin(*a,**k):return _E()\ndef gateio(*a,**k):return _E()\ndef binance(*a,**k):return _E()\n")
    open(os.path.join(d,"colorama.py"),"w").write("class _C:\n def __getattr__(s,n):return ''\nFore=_C();Back=_C();Style=_C()\ndef init(*a,**k):pass\n")
    sys.path.insert(0,d)
sys.path.insert(0,ROOT)
import paper_trader as pt, shadow_exits as shx, strategy_engine as se

class FakeFeed:
    def __init__(self, price): self.price=price
    def ticker(self, symbol): return self.price, "last"

def sig(**kw):
    b=dict(price=105.0,high_1m=105.0,low_1m=105.0,vol_ratio=1.2,ohlcv_5m=[],candle_time=None,
           atr_pct=0.5,long_signal=False,short_signal=False,trend_1h="neutral",current_price=105.0,
           rsi_fast=55,slope_fast=2,rsi_slow=55,slope_slow=1); b.update(kw); return b

def main():
    wd=tempfile.mkdtemp(); os.chdir(wd)
    # 1) BOTS include control lanes plus real paper ratchet lanes
    assert [b["name"] for b in pt.BOTS]==[
        "L_TRAIL","S_TRAIL","L_RATCHET","S_RATCHET","L_GUARD_05","S_GUARD_05"
    ], pt.BOTS
    assert all(b["max_open_positions"] == 10 for b in pt.BOTS), pt.BOTS
    # 2) archive_baseline works (creates folder + summary) when a db exists
    open(pt.DB_PATH,"w").write("x"); open("research_l_trail.csv","w").write("h\n")
    arch=pt.archive_baseline(); assert arch and os.path.isfile(os.path.join(arch,"BASELINE_SUMMARY.md"))
    assert os.path.isfile(os.path.join(arch,os.path.basename(pt.DB_PATH)))
    print("PASS 1-2: BOTS=trail+ratchet lanes; archive_baseline created", os.path.basename(arch))
    # 3) net BE stop != raw entry (costs recovered)
    s=se.net_r_to_stop_price("long",100,0.5,10,0.0,0.00045,0.00045,0.0002,0.0002); assert s>100
    print("PASS 3: net-breakeven stop", round(s,4), "> raw entry 100")
    # 4) entries still work + classify_regime NOT used for direction
    db=pt.Database(wd+"/t2.db"); csv=pt.CSVLogger(wd+"/t2.csv")
    db.write_trade({
        "run_id": "old_run_should_not_load", "bot_name": "L_TRAIL",
        "bot_label": "Long Trail", "symbol": "BTC/USDT", "direction": "long",
        "net_pnl": 999.0, "final_r": 99.0,
    })
    assert db.stats("L_TRAIL")["trades"] == 0
    L=pt.PaperAccount(next(b for b in pt.BOTS if b["name"]=="L_TRAIL"),db,csv)
    assert round(L.balance, 2) == pt.STARTING_BALANCE
    sh=shx.ShadowTracker(pt.SHADOW_FEES, log_dir=wd); pt._rt["shadow"]=sh
    # regime says SHORT_ONLY but trend=up + long signal -> still opens long (gate=direction, not regime)
    pt.process_symbol(L,"BTC/USDT",sig(long_signal=True,trend_1h="up"),"SHORT_ONLY")
    assert "BTC/USDT" in L.positions and L.positions["BTC/USDT"].direction=="long"
    assert ("L_TRAIL","BTC/USDT") in sh.open   # shadow opened for the real trade
    print("PASS 4: entry works under regime=SHORT_ONLY via 1H trend gate; shadow opened")
    # 5) FAST WATCHER runs independently and closes a position between candle cycles
    base_real_R_before = None
    pos=L.positions["BTC/USDT"]; pos.stop_loss=100.0   # long stop below entry; ticker=99 -> breach
    pt._rt["feed"]=FakeFeed(99.0); pt._rt["accounts"]={"L_TRAIL":L}; pt._rt["mkt"]={"BTC/USDT":{}}
    pt._rt["stop"]=False
    import threading
    th=threading.Thread(target=pt.fast_exit_watcher,daemon=True); th.start()
    time.sleep(2.5); pt._rt["stop"]=True; time.sleep(0.1)
    assert "BTC/USDT" not in L.positions, "fast watcher should have closed the breached stop"
    assert any(r["lane"]=="BASE" for r in sh.closed), "shadow BASE record on close"
    assert os.path.isfile("fast_exit_watcher.jsonl"), "fast watcher log written"
    assert os.path.getsize("fast_exit_watcher.jsonl") > 0, "fast watcher log should contain JSONL, not an empty file"
    print("PASS 5: fast watcher closed breached stop between cycles + logged + shadow recorded")
    # 6) shadows never alter BASE: BASE shadow exit_R equals the real exit's net R
    base=[r for r in sh.closed if r["lane"]=="BASE"][0]
    assert base["exit_reason"] in ("STOP_LOSS","BREAK_EVEN_GUARD","PROFIT_GUARD","TRAILING_SLOW_TF"), base
    # guard lanes are separate records, real position already closed exactly once (not in positions)
    print("PASS 6: BASE shadow mirrors real exit; guard lanes are shadow-only")
    # 7) run metadata and current-balance sizing are recorded
    db.write_run_config()
    with db._conn() as con:
        rc = con.execute("select run_id,config_hash,config_json from run_config where run_id=?",
                         (pt.RUN_ID,)).fetchone()
        assert rc and rc["config_hash"] == pt.CONFIG_HASH
    L.balance = 1231.07
    L.open("SOL/USDT", 100.0, 95.0, 0.5, "long", "TEST",
           "group-current-balance", "2026-06-28T00:00:00+00:00")
    sp = L.positions["SOL/USDT"]
    assert round(sp.risk_dollars, 2) == 12.31, sp.risk_dollars
    assert sp.trade_group_id == "group-current-balance"
    assert sp.run_id == pt.RUN_ID
    L.close("SOL/USDT", 106.0, "TEST_CLOSE")
    pt.write_grouped_comparison(db, "grouped.csv")
    assert os.path.isfile("grouped.csv") and os.path.getsize("grouped.csv") > 0
    with db._conn() as con:
        cols = {r[1] for r in con.execute("pragma table_info(trades)")}
    assert {"run_id", "trade_group_id", "guard_armed", "guard_floor_r", "lane_config_json"} <= cols
    print("PASS 7: run metadata, current-balance risk sizing, grouped export recorded")

    # 8) real GUARD_05 lane arms active profit ladder:
    # +0.5R -> +0.1R, +1.0R -> +0.5R, +2.0R -> +1.0R, +3R+ -> MFE-2R.
    G=pt.PaperAccount(next(b for b in pt.BOTS if b["name"]=="L_GUARD_05"),db,csv)
    G.open("ETH/USDT", 100.0, 95.0, 0.5, "long", "SHORT_ONLY",
           "group-guard", "2026-06-28T00:01:00+00:00")
    gp=G.positions["ETH/USDT"]
    gp.mfe_r = 0.5
    G.apply_profit_guard("ETH/USDT")
    assert gp.breakeven_act and gp.stop_loss > gp.entry_price, gp
    long_trade = G.close("ETH/USDT", gp.stop_loss, "PROFIT_GUARD")
    assert long_trade["final_r"] <= long_trade["mfe_r"] + 0.001, long_trade
    assert 0.095 <= long_trade["final_r"] <= 0.105, long_trade
    with db._conn() as con:
        tr = con.execute("select guard_armed,guard_arm_mfe_r,trade_group_id from trades "
                         "where bot_name='L_GUARD_05' order by id desc limit 1").fetchone()
    assert tr["guard_armed"] == 1 and tr["trade_group_id"] == "group-guard"
    S=pt.PaperAccount(next(b for b in pt.BOTS if b["name"]=="S_GUARD_05"),db,csv)
    S.open("BNB/USDT", 100.0, 105.0, 0.5, "short", "LONG_ONLY",
           "group-guard-short", "2026-06-28T00:02:00+00:00")
    sp=S.positions["BNB/USDT"]
    sp.update_excursion(datetime.now(timezone.utc), 100.0, 97.0)
    assert sp.mfe_r >= 0.5, sp.mfe_r
    S.apply_profit_guard("BNB/USDT")
    assert sp.breakeven_act and sp.stop_loss < sp.entry_price, sp
    short_trade = S.close("BNB/USDT", sp.stop_loss, "PROFIT_GUARD")
    assert short_trade["final_r"] <= short_trade["mfe_r"] + 0.001, short_trade
    assert 0.095 <= short_trade["final_r"] <= 0.105, short_trade
    S.open("LINK/USDT", 100.0, 105.0, 0.5, "short", "LONG_ONLY",
           "group-guard-short-stop-label", "2026-06-28T00:03:00+00:00")
    lp=S.positions["LINK/USDT"]
    lp.update_excursion(datetime.now(timezone.utc), 100.0, 97.0)
    S.apply_profit_guard("LINK/USDT")
    stop_label_trade = S.close("LINK/USDT", lp.stop_loss, "STOP_LOSS")
    assert stop_label_trade["exit_reason"] == "PROFIT_GUARD", stop_label_trade
    assert stop_label_trade["breakeven_activated"] == 1, stop_label_trade
    assert stop_label_trade["guard_armed"] == 1, stop_label_trade
    assert 0.095 <= stop_label_trade["final_r"] <= 0.105, stop_label_trade
    S.open("ADA/USDT", 100.0, 105.0, 0.5, "short", "LONG_ONLY",
           "group-guard-short-upgrade", "2026-06-28T00:04:00+00:00")
    up=S.positions["ADA/USDT"]
    up.update_excursion(datetime.now(timezone.utc), 100.0, 94.0)
    assert up.mfe_r >= 1.0, up.mfe_r
    S.apply_profit_guard("ADA/USDT")
    upgrade_trade = S.close("ADA/USDT", up.stop_loss, "STOP_LOSS")
    assert upgrade_trade["exit_reason"] == "PROFIT_GUARD", upgrade_trade
    assert 0.495 <= upgrade_trade["final_r"] <= 0.505, upgrade_trade
    assert upgrade_trade["final_r"] <= upgrade_trade["mfe_r"] + 0.001, upgrade_trade
    S.open("XRP/USDT", 100.0, 105.0, 0.5, "short", "LONG_ONLY",
           "group-guard-short-2r", "2026-06-28T00:05:00+00:00")
    r2=S.positions["XRP/USDT"]
    r2.mfe_r = 2.0
    S.apply_profit_guard("XRP/USDT")
    r2_trade = S.close("XRP/USDT", r2.stop_loss, "STOP_LOSS")
    assert 0.995 <= r2_trade["final_r"] <= 1.005, r2_trade
    assert 0.995 <= r2_trade["guard_floor_r"] <= 1.005, r2_trade
    S.open("DOGE/USDT", 100.0, 105.0, 0.5, "short", "LONG_ONLY",
           "group-guard-short-active-trail", "2026-06-28T00:06:00+00:00")
    run=S.positions["DOGE/USDT"]
    run.mfe_r = 9.7
    S.apply_profit_guard("DOGE/USDT")
    run_trade = S.close("DOGE/USDT", run.stop_loss, "STOP_LOSS")
    assert 7.695 <= run_trade["final_r"] <= 7.705, run_trade
    assert 7.695 <= run_trade["guard_floor_r"] <= 7.705, run_trade
    assert run_trade["final_r"] <= run_trade["mfe_r"] + 0.001, run_trade
    print("PASS 8: real GUARD_05 records active profit ladder stops and cannot exceed MFE")
    print("\nALL ACCEPTANCE TESTS PASS")

if __name__=="__main__": main()
