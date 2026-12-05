import json
from collections import defaultdict

with open("/home/azureuser/antigravity/data/mm_research/unified_dryrun/unified_ledger.jsonl") as f:
    trades = [json.loads(l) for l in f if l.strip()]

t_restart = "2026-11-12T11:45:22+09:00"
recent = [t for t in trades if t["time"] >= t_restart]
print("Total trades in ledger:", len(trades))
print("Trades since 11:45 restart:", len(recent))

by_strat = defaultdict(list)
for t in recent:
    by_strat[t["strategy"]].append(t)

pairs = [
    "WOBIMM4x2", "WOBIMM5", "MS1x2", "ABS1", "WOBIMM4", "MS1_WOBI", 
    "MS1_D2xS10", "MS1_D3xS10", "MS1_D1xS10", "MS2", "VR1", "TF1a", "TF2a"
]

print(f"{'Strategy':<16} | {'Norm Tr':>7} {'Norm PnL':>11} {'Norm WR':>8} | {'PROT Tr':>7} {'PROT PnL':>11} {'PROT WR':>8} | {'PnL Diff':>10}")
print("-" * 88)

tot_n_pnl = 0.0
tot_p_pnl = 0.0
tot_n_tr = 0
tot_p_tr = 0

for p in pairs:
    nt = by_strat.get(p, [])
    pt = by_strat.get(f"{p}_PROT", [])
    
    n_cnt = len(nt)
    n_pnl = sum(t["ret_bp"] for t in nt)
    n_wr = (sum(1 for t in nt if t["ret_bp"] > 0) / n_cnt * 100) if n_cnt else 0
    
    p_cnt = len(pt)
    p_pnl = sum(t["ret_bp"] for t in pt)
    p_wr = (sum(1 for t in pt if t["ret_bp"] > 0) / p_cnt * 100) if p_cnt else 0
    
    tot_n_pnl += n_pnl
    tot_p_pnl += p_pnl
    tot_n_tr += n_cnt
    tot_p_tr += p_cnt

    diff = p_pnl - n_pnl
    print(f"{p:<16} | {n_cnt:>7} {n_pnl:>+10.2f}bp {n_wr:>7.1f}% | {p_cnt:>7} {p_pnl:>+10.2f}bp {p_wr:>7.1f}% | {diff:>+9.2f}bp")

print("-" * 88)
print(f"{'TOTAL':<16} | {tot_n_tr:>7} {tot_n_pnl:>+10.2f}bp {tot_p_tr:>7} {tot_p_pnl:>+10.2f}bp | {tot_p_pnl - tot_n_pnl:>+9.2f}bp")
