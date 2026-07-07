#!/usr/bin/env python3
"""Archive run artifacts before a real paper run. Moves (never deletes) into
archive/demo_cleanup_YYYYMMDD_HHMMSS/. Never touches .py/.md source."""
import glob, os, shutil
from datetime import datetime, timezone

PATTERNS = [
    "phase_a_trades.db", "phase_a_trades.db-*",
    "research_*.csv", "research_daily_*.txt", "research_final_*.txt",
    "shadow_exits.jsonl", "blocked_signals.jsonl", "supervisor_shadow.jsonl",
    "guard_events.jsonl", "fast_exit_watcher.jsonl",
    "grouped_trade_comparison*.csv", "shadow_exit_summary.csv",
    "shadow_report_*.txt", "run_config_run_*.json", "*.legacy_*",
]

def main():
    files = sorted({f for p in PATTERNS for f in glob.glob(p) if os.path.isfile(f)})
    files = [f for f in files if not f.endswith((".py", ".md"))]
    if not files:
        print("Nothing to clean — folder ready for a real run.")
        return
    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    dest = os.path.join("archive", f"demo_cleanup_{ts}")
    os.makedirs(dest, exist_ok=True)
    for f in files:
        shutil.move(f, os.path.join(dest, f))
        print(f"  moved {f} -> {dest}/")
    print(f"Archived {len(files)} file(s) to {dest}.")

if __name__ == "__main__":
    main()
