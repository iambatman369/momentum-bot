"""ratchet_stop unit test (logic now lives in the GUARD_LADDER shadow lane;
the function is retained and validated here). Run: python tests/test_ratchet.py"""
import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import strategy_engine as se

def main():
    e, init = 100.0, 98.0   # 1R = 2.0
    assert se.ratchet_stop("long", e, 99.0, 3.9, init) == 99.0     # <4R: no lock
    assert se.ratchet_stop("long", e, 99.0, 4.37, init) == 104.0   # 4R -> +2R
    assert se.ratchet_stop("long", e, 104.0, 6.0, init) == 108.0   # 6R -> +4R
    assert se.ratchet_stop("long", e, 110.0, 4.37, init) == 110.0  # never loosens
    assert se.ratchet_stop("short", e, 101.0, 4.37, init) == 96.0  # short mirror
    print("PASS ratchet_stop: <4R no-lock, 4R->+2R, 6R->+4R, never-loosens, short-mirror")

if __name__ == "__main__": main()
