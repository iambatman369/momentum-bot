# RUN v5_new — RECOVERY MATH (48h paper run)

**This is NOT the old v5 in Obsidian notes.** Folder `v5_new`, strategy tag
`v5_new_recovery_math_20260707`. Seeded from v4 code (v4 untouched, keeps running).

## What changed vs v4 (math only — entries/exits/trail/ratchet logic identical)
1. **Sizing**: fixed MARGIN per trade = 1% of closed balance ($2.50 on $250 -> $12.50 notional at 5x). Positions are always holdable. Replaces stop-risk sizing (the v1–v4 bug: 71–100% of trades needed more margin than the whole account).
2. **Fees**: taker fee on leveraged entry+exit notional (was undercounted ~5x).
3. **Exit slippage**: 0.02% applied to every exit fill (`exit_price_raw` keeps the trigger price).
4. **risk_dollars / R**: 1R = real gross $ at the initial stop of the REAL position.
5. **Lanes**: 8 — L/S_TRAIL, L/S_RATCHET (1m-ATR stops, v4 behavior) + `_15M` twins (15m-ATR stops, resampled locally from 5m bars). Guards excluded. No pause veto. No anti-churn (Tim's call).
6. New audit fields logged per trade: `margin_used`, `notional_used`, `stop_tf`, `exit_price_raw`.

## READ THIS before judging the dashboard
- Dollar swings are CENTS. That's correct — it mirrors the real $250/$2.50 plan.
- On 1m-stop lanes a normal stop-out reads about **-2R** (fees+slippage ≈ price risk at 0.05–0.1% stops). Not a bug — the toll made visible. The 15m twins should stop out near **-1.1R**. That gap IS the experiment.
- Verdict after 48h: `python report_buckets.py` — section 2 (15m twin vs 1m parent, matched pairs) and section 4 (fee drag per stop_tf) decide it.

## Commands (PowerShell)
```powershell
cd "C:\Users\iamba\Claude\Projects\trading bot\momentum-bot\v5_new"
python -m unittest tests.test_v5_new      # expect: Ran 17 tests ... OK
python clean_demo_outputs.py              # archive any strays (should say nothing to clean)
python paper_trader.py                    # start the 48h run
```
After 48h (or anytime): `python report_buckets.py`

Restart note: if the bot restarts mid-run, open positions recover but their
margin/notional audit fields reset to 0 on the recovered rows (metadata only;
PnL math unaffected).
