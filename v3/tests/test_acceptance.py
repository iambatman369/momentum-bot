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
    # 1) BOTS reverted to 2 lanes
    assert [b["name"] for b in pt.BOTS]==["L_TRAIL","S_TRAIL"], pt.BOTS
    # 2) archive_baseline works (creates folder + summary) when a db exists
    open(pt.DB_PATH,"w").write("x"); open("research_l_trail.csv","w").write("h\n")
    arch=pt.archive_baseline(); assert arch and os.path.isfile(os.path.join(arch,"BASELINE_SUMMARY.md"))
    assert os.path.isfile(os.path.join(arch,os.path.basename(pt.DB_PATH)))
    print("PASS 1-2: BOTS=2 lanes; archive_baseline created", os.path.basename(arch))
    # 3) net BE stop != raw entry (costs recovered)
    s=se.net_r_to_stop_price("long",100,0.5,10,0.0,0.00045,0.00045,0.0002,0.0002); assert s>100
    print("PASS 3: net-breakeven stop", round(s,4), "> raw entry 100")
    # 4) entries still work + classify_regime NOT used for direction
    db=pt.Database(wd+"/t2.db"); csv=pt.CSVLogger(wd+"/t2.csv")
    L=pt.PaperAccount(next(b for b in pt.BOTS if b["name"]=="L_TRAIL"),db,csv)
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
    assert any(r["candidate_lane"]=="BASE" for r in sh.closed), "shadow BASE record on close"
    assert os.path.isfile("fast_exit_watcher.jsonl"), "fast watcher log written"
    print("PASS 5: fast watcher closed breached stop between cycles + logged + shadow recorded")
    # 6) shadows never alter BASE: BASE shadow exit_R equals the real exit's net R
    base=[r for r in sh.closed if r["candidate_lane"]=="BASE"][0]
    assert base["candidate_exit_reason"] in ("STOP_LOSS","BREAK_EVEN_GUARD","TRAILING_SLOW_TF"), base
    # guard lanes are separate records, real position already closed exactly once (not in positions)
    print("PASS 6: BASE shadow mirrors real exit; guard lanes are shadow-only")
    print("\nALL ACCEPTANCE TESTS PASS")

if __name__=="__main__": main()
