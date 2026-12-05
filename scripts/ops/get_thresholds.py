#!/usr/bin/env python3
import sys
from pathlib import Path
sys.path.insert(0, str(Path('/home/azureuser/antigravity/scripts/ops')))
from tf2b10_mfe_state import bisect_left, parse_trades
from tf2b11_market_state import load_observations, pct
def main():
    obs = load_observations()
    times = [r["ts"] for r in obs]
    trades = parse_trades()
    labeled = []
    for trade in trades:
        idx = bisect_left(times, trade["entry_ts"]+1e-6)-1
        if idx>=0 and trade["entry_ts"]-times[idx]<=20:
            labeled.append(obs[idx])
    early = labeled[:len(labeled)//2]
    print(f"imbalance terciles: {pct([r['imb'] for r in early if r.get('imb') is not None], 1/3)}, {pct([r['imb'] for r in early if r.get('imb') is not None], 2/3)}")
    print(f"ask_depth terciles: {pct([r['ask_depth'] for r in early if r.get('ask_depth') is not None], 1/3)}, {pct([r['ask_depth'] for r in early if r.get('ask_depth') is not None], 2/3)}")
main()
