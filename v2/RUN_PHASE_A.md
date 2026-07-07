# Run Phase A — Momentum Bot v1 (forward paper)

Two lanes (L_TRAIL long, S_TRAIL short), de-inverted momentum entries, 1H-EMA200
trend gate, trailing winners. Paper only — public market data, NO keys, NO real money.

## One-time setup (desktop, in the momentum-bot folder)
```
python -m venv .venv
.venv\Scripts\activate
pip install ccxt pandas numpy colorama
```

## Run it
```
python paper_trader.py
```
- Connects to a public exchange (OKX/KuCoin/Gate/Binance — first reachable) for candles.
- Runs both lanes forward, prints a dashboard every ~30s.
- It's normal to see long quiet stretches — entries need a momentum signal AND the 1H trend to agree.

## What it writes (in the folder)
- `phase_a_trades.db` — every closed trade (full MFE/MAE/R/exit-reason schema)
- per-lane CSV logs
- `supervisor_shadow.jsonl` — what classify_regime would have decided + raw features each cycle (observer only)
- `blocked_signals.jsonl` — every signal the trend gate blocked (so we can see if it blocks losers or winners)

## Let it run, then send me
The `.db` + the two `.jsonl` files once it's logged a few hundred trades **across both an
up-trend and a down-trend stretch** (critical — the old +$2,566 was one uptrend; we need
both so we don't fool ourselves). I'll give the honest read: PF, expectancy, MFE/MAE,
long-in-up vs long-in-down, and whether the de-inverted edge is real.

## Validate before trusting (optional)
```
python tests/test_invariants.py     # trailing engine intact
python tests/test_integration.py     # direction/gate/logging correct
```

NOT in this phase: $1-cap lanes, notional sizing, live trading, supervisor gatekeeping.
