"""Phase A integration tests — imports the REAL patched paper_trader.
Stubs ccxt/colorama if missing so it runs offline. Run from momentum-bot/:
    python tests/test_integration.py
"""
import os, sys, tempfile
HERE = os.path.dirname(os.path.abspath(__file__)); ROOT = os.path.dirname(HERE)
try:
    import ccxt  # noqa
except ImportError:
    d = tempfile.mkdtemp()
    open(os.path.join(d,"ccxt.py"),"w").write(
        "class RateLimitExceeded(Exception):pass\n"
        "class _E:\n def __init__(s,*a,**k):pass\n def fetch_ohlcv(s,*a,**k):return []\n"
        "def okx(*a,**k):return _E()\ndef kucoin(*a,**k):return _E()\n"
        "def gateio(*a,**k):return _E()\ndef binance(*a,**k):return _E()\n")
    open(os.path.join(d,"colorama.py"),"w").write(
        "class _C:\n def __getattr__(s,n):return ''\n"
        "Fore=_C();Back=_C();Style=_C()\ndef init(*a,**k):pass\n")
    sys.path.insert(0, d)
sys.path.insert(0, ROOT)
import paper_trader as pt

def sig(**kw):
    b=dict(price=100.0,high_1m=100.5,low_1m=99.5,vol_ratio=1.2,ohlcv_5m=[],candle_time=None,
           atr_pct=0.5,long_signal=False,short_signal=False,trend_1h="neutral",current_price=100.0,
           rsi_fast=55,slope_fast=2,rsi_slow=55,slope_slow=1); b.update(kw); return b

def main():
    assert hasattr(pt.MarketFeed,"trend") and "trend_gate_scalar" in dir(pt)
    wd=tempfile.mkdtemp(); os.chdir(wd)
    db=pt.Database(wd+"/t.db"); csv=pt.CSVLogger(wd+"/t.csv")
    L=pt.PaperAccount(next(b for b in pt.BOTS if b["name"]=="L_TRAIL"),db,csv)
    L.positions.clear(); pt.process_symbol(L,"BTC/USDT",sig(long_signal=True,trend_1h="up"),"SHORT_ONLY")
    assert L.positions.get("BTC/USDT") and L.positions["BTC/USDT"].direction=="long"
    L.positions.clear(); pt.process_symbol(L,"ETH/USDT",sig(long_signal=True,trend_1h="down"),"SHORT_ONLY")
    assert "ETH/USDT" not in L.positions and os.path.exists("blocked_signals.jsonl")
    L.positions.clear(); pt.process_symbol(L,"SOL/USDT",sig(short_signal=True,trend_1h="down"),"SHORT_ONLY")
    assert "SOL/USDT" not in L.positions
    assert sum(1 for _ in open("supervisor_shadow.jsonl"))>=1
    S=pt.PaperAccount(next(b for b in pt.BOTS if b["name"]=="S_TRAIL"),db,csv)
    S.positions.clear(); pt.process_symbol(S,"BTC/USDT",sig(long_signal=True,trend_1h="up"),"SHORT_ONLY")
    assert "BTC/USDT" not in S.positions
    pt.process_symbol(S,"BTC/USDT",sig(short_signal=True,trend_1h="down"),"SHORT_ONLY")
    assert S.positions.get("BTC/USDT") and S.positions["BTC/USDT"].direction=="short"
    print("ALL PHASE A INTEGRATION TESTS PASS")

if __name__=="__main__": main()
