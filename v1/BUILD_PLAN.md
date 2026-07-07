# Momentum Bot v1 — Build Plan

**Date:** 2026-06-26 · Decision source: 3,049-trade analysis of the old 8-bot run + Tim's calls.
**Verdict from the data:** the old engine was net +$2,566 (PF 1.16) after fees. The edge = correct direction + letting winners run (trailing exits hit +4R avg, up to +8R). Losses = many tight 1R stops. This is a trend-following profile, NOT a $1 scalp.

## What we REUSE (proven, made money — do not rewrite)
- `strategy_engine.py` — indicators, ATR position sizing, **winner-graduation state machine** (Stage 0 ATR stop → Stage 1 breakeven @1.5R → Stage 2 trailing @3R), `check_exits`, PnL/R math.
- `paper_trader.py` infrastructure — Database, CSVLogger, PaperPosition (MFE/MAE excursion tracking), PaperAccount, MarketFeed (ccxt OHLCV — runs on Tim's machine), dashboard, reporting. Rich per-trade logging already matches what we need.

## What we CHANGE (surgical, not a rewrite)
1. **Direction logic — simplify and de-invert.** The old `process_symbol` had "long" bots entering long on a SHORT signal (a regime-swap/reverse tangle). Replace with clean **momentum-aligned** entries: a lane's direction enters when that direction's own momentum signal fires. Direction bias comes from a clean source (see below), not the lagging 4H-EMA `classify_regime`.
2. **Lanes = the comparison grid** (Tim: test both exit styles, integrate what works):
   | Lane | Direction | Exit style | Sizing |
   |---|---|---|---|
   | L_TRAIL | long | winner-graduation trailing (let winners run) | risk-based (1% R) |
   | L_CAP | long | take +$1 net, tight stop | notional $500–$1,000 |
   | S_TRAIL | short | trailing | risk-based |
   | S_CAP | short | +$1 net cap | notional |
   Tests direction (market decides L vs S) × exit style (trail vs cap) head-to-head.
3. **Add $1-cap exit mode** — per-lane flag: close when `unrealized_net >= target_usd` (TARGET_HIT) with a tight fixed stop. Uses notional-based sizing so $1 needs only ~0.2–0.3% (per [[net-dollar-scalper]] fee math).
4. **Add notional-based sizing option** alongside the existing risk-% sizing.
5. **Keep** all logging, MFE/MAE, exit-reason tracking, dashboard, daily-loss caps, cooldowns.

## Direction source (phased)
- **Phase 1 (this build):** run both directions as lanes; the market reveals the favored side (exactly how the old run surfaced the long edge) — but now momentum-aligned, not inverted.
- **Phase 2 (next):** gate entries by the BTC Edge / [[btc-momentum-dashboard]] regime read Tim trusts, so we stop trading the wrong side instead of learning it after the fact.

## Risk controls (from [[net-dollar-scalper]] — non-negotiable)
Daily loss cap, max consecutive losses, cooldown after loss, max open positions, no martingale, no averaging down, kill-switch drawdown %.

## Validation (offline, before Tim runs)
- Syntax + import check on the modified files.
- Logic check: simulate the $1-cap exit + notional sizing on synthetic price paths; confirm graduation/trailing still fire; confirm fee math from notional.
- Then Tim runs on his machine (it has the ccxt data feed that produced the 3,049 trades). Same paper-first discipline. Judge by net expectancy + profit factor over 500+ trades.

## Engine choice note
Custom Python (this), not Freqtrade — fixed-$ targets, notional fee math, and trailing logic fight Freqtrade's % assumptions (GPT intake said the same). We keep the ONE thing the Freqtrade grid gave us that worked: the paper-first comparison-leaderboard discipline (paper_trader.py already has a built-in multi-lane dashboard).

---

## Review responses (Gemini's deep-dive + Claude's code-verified verdict) — 2026-06-26

**ACCEPTED (folding into the build):**
1. **Fee trap on cap lanes — CONFIRMED in code.** `PaperPosition.unrealized_pnl()` deducts only ONE taker fee (`size*price*TAKER_FEE_PCT`), but a round trip is TWO, and it ignores exit slippage. At a ~0.2% cap target that gap manufactures fake $1 wins. FIX: the cap trigger must use round-trip fees (×2) + exit slippage on BOTH legs before firing TARGET_HIT. Do NOT reuse the existing unrealized_pnl for the cap decision.
2. **Decouple exits — AGREED.** Keep `graduate_winner` + `check_exits` untouched for `_TRAIL` lanes. `_CAP` lanes bypass the graduation state machine entirely via a separate, simple evaluator (target hit / tight fixed stop / time stop). No spaghetti in the proven path.
3. **Accelerate the direction filter — AGREED.** Don't run blind both-directions. Add a simple trend gate now (1H EMA200 / regime): long lanes only fire with uptrend, short lanes only with downtrend. This pulls Phase-2 direction discipline into Phase 1 and removes counter-trend churn. (Note: it's paper, so no real capital bleeds — the real cost is muddier comparison + slower learning. Gate fixes both.)
4. **Notional guardrail — AGREED (light).** Add a hard max-notional cap + conservative slippage. Full order-book-depth modeling is overkill for BTC/ETH/SOL at ~$1k paper; matters only if thin alts (AVAX/LINK) are added.

**REJECTED (does not apply to this codebase):**
5. **Position collision / composite key — NOT A BUG HERE.** `PaperAccount` is "one per bot" (each lane = its own account, own `self.positions` dict, own `bot_name`-tagged DB rows + own CSV). Lanes are fully isolated; a shared symbol-keyed dict does not exist. No composite key needed. (Gemini assumed a single global positions dict.)

**CLAUDE'S ADDED RISK (bigger than the fee point):**
6. **Slippage assumption DOMINATES the cap-lane verdict.** The engine uses a flat `SLIPPAGE_PCT`. At a 0.2% target, the entire profit/loss conclusion hinges on whether fees+slippage are conservative. Even with correct ×2 fees, an optimistic slippage constant will make the cap lanes look fake-profitable — the exact illusion that makes $1 scalpers think they have an edge. MITIGATION: set conservative slippage, apply it to both legs of the cap trigger, and treat cap-lane results with extra skepticism vs trail-lane results.
7. **De-inversion changes the entry distribution** — the old +$2,566 came partly from inverted entries; the exit stats (velocity/stagnation) must be re-validated on the new momentum-aligned entries, not assumed to carry over.
8. **Per-lane config needed:** `MAX_OPEN_POSITIONS` is a global (10); cap lanes want max_open=1. Move position/risk caps into per-lane cfg.
9. Minor existing bug: `exit_efficiency_pct` and `profit_retention_pct` use the identical formula (`final_r/mfe_r*100`) — cosmetic, fix when touching `close()`.

**Net effect on plan:** cap lanes stay (they cheaply settle the $1 question with Tim's own data) but are sandboxed via a separate evaluator with honest round-trip fee+slippage; trail lanes remain the primary bet; a trend gate goes in for Phase 1.

---

## BUILD PLAN v2 — STAGED (after 3-model review: Gemini + GPT) — 2026-06-26

**Accepted core critique:** v1 changed too many variables at once (direction + lanes + exit + sizing + regime). Can't attribute cause/effect. Fix = stage it, isolate ONE variable per phase (matches Tim's own 8-bot "one variable at a time" philosophy). "Change is good — staged change is better."

### Phase A — prove the core edge survives de-inversion (ONE change)
- **Only change:** de-invert direction (long signal→long, short signal→short). Reuse trailing/graduation/check_exits UNTOUCHED.
- **2 lanes only:** L_TRAIL, S_TRAIL. Existing risk-based sizing.
- **Light trend gate** (1H EMA200) so each lane fires with trend, not blindly counter (Gemini).
- **Supervisor = OBSERVER/SHADOW mode:** every cycle, log its score, approval components, and the direction it WOULD have picked — builds the "WHY did it choose long / reject BTC" data layer GPT flagged as the biggest missing piece — but it gatekeeps NOTHING. Preserves Tim's supervisor investment without trusting it yet.
- **Success bar:** PF > 1.3, positive net expectancy after fees, over 500+ trades, AND across both an up-stretch and a down-stretch. (Critical: the old +$2,566 was ONE uptrend window — don't re-learn "longs win in a bull market." Needs regime coverage.)

### Phase B — add cap lanes as SEPARATE research
- L_CAP / S_CAP via a separate evaluator (graduation untouched). Honest round-trip fees (×2) + conservative slippage on BOTH legs. Notional $500–$1k + hard max-notional cap. **Judge by net expectancy, not win rate** (GPT). Score cap and trail SEPARATELY — never mixed into one number (GPT).

### Phase C — direction intelligence
- Add BTC Edge / [[btc-momentum-dashboard]] gating before entry. Promote supervisor observer→gatekeeper ONLY if its shadow logs prove its direction calls beat the simple trend gate.

### Hard DON'Ts (all three models agree)
- No live trading on this new plan yet.
- No mixing cap and trail results into one score.
- No AI/supervisor controlling direction until shadow data proves its decision quality.
- No full rewrite — surgical changes on the proven engine.

### Where the models split, and my call
- GPT first-take: "don't abandon the supervisor." GPT corrected-take + Gemini + Claude: rebuild is right, but stage it. **Resolution:** keep the supervisor as an OBSERVER that logs WHY-decisions (so its investment isn't lost and we finally build the calibration data), but the trend gate / market decides direction until the supervisor proves itself. Demote, don't delete.
- Gemini "position collision" — rejected (lanes are isolated PaperAccounts; see v1 review).

---

## BUILD PLAN v2.1 — accepted refinements (Gemini + GPT round 2) — 2026-06-26
Both models approve v2; immediate build = Phase A ONLY. Accepted:

- **Trend-gate chop-trap fix (Gemini):** not bare `price > EMA200`. Require hysteresis — EMA200 has a measurable slope over N bars AND price beyond EMA ± buffer — before a lane goes green. Stops whipsaw when price hugs the line.
- **Log blocked trades (GPT):** every signal the gate blocks is logged (ts, symbol, lane, direction, signal strength, gate state, reason, price) so we can see if the gate blocks losers (good) or winners (bias). No invisible filtering.
- **Per-lane config in Phase A (GPT):** move risk caps out of globals NOW. `lanes: {L_TRAIL, S_TRAIL}` each with direction, exit_mode, sizing_mode, risk_pct, max_open_positions, max_trades_per_day, cooldown. Phase B just appends cap lanes. Avoids global-config debt.
- **Supervisor shadow schema (GPT+Gemini):** log proposed_direction, final_score, threshold, component_scores (trend/momentum/vol/volume/risk), reason_codes, **raw feature snapshot at that ts**, expected_R, + lane's actual action & outcome. Save raw inputs or post-hoc feature-importance is impossible. Sandbox: shadow code must not write production tables or mutate lane state.
- **Reproducibility (GPT):** every trade + run stores config hash, strategy version, fee/slippage config, lane name.
- **Expanded Phase A metrics:** per lane / per symbol / per regime — PF, expectancy, win rate, avg win/loss, max DD, largest win/loss, MFE/MAE avg, fee drag, R-distribution, green-to-red, consecutive losses, the four regime cells (long-in-up, long-in-down, short-in-down, short-in-up), blocked-by-gate count, supervisor shadow accuracy + opportunity cost. PF alone insufficient.
- **Metric fix:** `profit_retention_pct = final_r/mfe_r*100`; give `exit_efficiency_pct` a real distinct definition or remove it (no fake second metric).
- **Isolation test:** architecture is safe, but ADD an explicit test that L_TRAIL/S_TRAIL stay isolated (accounts, DB rows, CSV, same-symbol no overwrite).

### Patch order (small, reviewable — GPT)
P1 lane config (L_TRAIL/S_TRAIL) · P2 de-inverted direction mapping · P3 1H-EMA200 trend gate + hysteresis · P4 blocked-signal logging · P5 supervisor shadow logging (+raw features) · P6 config/run hash + strategy version in DB/CSV · P7 invariant tests.
NOT in Phase A: cap lanes, notional sizing, $1 target, live, supervisor gatekeeping, dashboard gating.

### Required offline tests before any run (GPT)
Direction: L_TRAIL never enters short; S_TRAIL never enters long; gate blocks but never flips direction; blocked signals logged; shadow logs don't affect entries. Trailing invariants: Stage0 ATR / Stage1 BE@1.5R / Stage2 trail@3R unchanged for trail lanes. Lane isolation: separate accounts/DB/CSV, same-symbol no overwrite. Config: run stores config hash + lane + version + fee/slippage.

### OPEN DECISION — Phase A data source (Gemini asked this directly)
- **Backtester (Claude recommends for Phase A):** reuse `backtester.py` over historical ccxt data. Minutes not days, and lets us FORCE regime coverage (long-in-uptrend AND long-in-downtrend, etc.) — exactly the success-bar requirement. Shares `strategy_engine.py`, so de-inversion is tested identically.
- **Forward paper:** `paper_trader.py` live feed — realistic timing/fills but slow and only samples whatever regime happens next (the "all one regime" trap).
- Honest note: Tim earlier said "paper, not backtest." Phase A's question (clean variable isolation across regimes) is the one case where a backtest is the right tool; forward paper is better saved as execution-realism confirmation AFTER the edge is confirmed. Tim's call.
