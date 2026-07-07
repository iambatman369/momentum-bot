"""Phase A offline invariant tests (no ccxt/network needed).
Run: python tests/test_invariants.py   (from momentum-bot/)
Proves the reused trailing engine is unchanged after the de-inversion patch."""
import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import strategy_engine as se

BE, TR = 1.5, 3.0  # paper_trader WG_BE_R / WG_TRAIL_R
def grad(stage, ur, stop, direction="long", lows=None, highs=None):
    return se.graduate_winner(direction=direction, entry_price=100.0, current_stop=stop,
        unrealized_r=ur, breakeven_r=BE, trailing_r=TR, stage=stage,
        slow_highs=highs, slow_lows=lows)

def main():
    s,stg,be,tr = grad(0, 1.0, 95.0); assert stg==0 and not be and not tr
    s,stg,be,tr = grad(0, 1.5, 95.0); assert stg==1 and be and s==100.0
    s,stg,be,tr = grad(1, 3.0, 100.0); assert stg==2 and tr
    s,stg,be,tr = grad(2, 5.0, 100.0, lows=[101,102,103,104,105]); assert s==101.0
    s,stg,be,tr = grad(2, 5.0, 104.0, lows=[101,102,103,104,105]); assert s==104.0
    el,sll = se.entry_long(100.0,0.5);  assert el<100.0*1.0001 and sll<el
    es,sls = se.entry_short(100.0,0.5); assert es>100.0*0.9999 and sls>es
    g,f,n = se.compute_pnl("long",100.0,101.0,1.0)
    assert abs(f - 1.0*101.0*se.TAKER_FEE_PCT*2) < 1e-9
    print("ALL PHASE A INVARIANTS PASS")

if __name__ == "__main__":
    main()
