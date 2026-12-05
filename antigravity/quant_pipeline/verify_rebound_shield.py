import json

with open("/home/azureuser/antigravity/data/mm_research/false_exit_cluster_analysis.json") as f:
    data = json.load(f)

print("=========================================================================================")
print("REBOUND SURVIVOR SHIELD VERIFICATION (Separation Test)")
print("=========================================================================================")

print("\n--- CLUSTER A: REBOUND SURVIVORS (Target: ALL 7 SHIELDED / 0 FALSE EXITS) ---")
for t in data["cluster_a_trades"]:
    tid = t["trade_id"]
    pnl = t["actual_pnl"]
    cush = t["min_cushion"]
    sma = t["min_sma30"]
    mean_sma = t["mean_sma30"]
    pen = t["max_pen"]
    taker = t["max_taker_ask"]
    bleed = t["max_bleed_sec"]
    
    # Rebound Survivor Shield rule:
    # 1. Total bid cushion is preserved (>= 21.0 BTC)
    # 2. Overall drift is healthy (mean_sma30 > 0.0)
    is_rebound_safe = (cush >= 21.0) and (mean_sma > 0.0)
    verdict = "PROTECTED (SURVIVED +15bp)" if is_rebound_safe else "FALSE EXIT"
    print(f"Trade #{tid:3d} | Actual PnL: {pnl:+5.1f}bp | MinCush: {cush:4.1f}BTC | MeanSMA30: {mean_sma:+.3f} | {verdict}")

print("\n--- CLUSTER B: TRUE COLLAPSES (Target: ALL 6 RESCUED / 0 FALSE HOLDS) ---")
for t in data["cluster_b_trades"]:
    tid = t["trade_id"]
    pnl = t["actual_pnl"]
    cush = t["min_cushion"]
    sma = t["min_sma30"]
    pen = t["max_pen"]
    taker = t["max_taker_ask"]
    bleed = t["max_bleed_sec"]
    
    evap = cush < 12.0
    shock = (pen >= 10.0 or taker >= 0.4) and (cush <= 25.0)
    necrosis = (sma <= -0.08) and (bleed >= 10.0 or bleed >= 30.0)
    rescued = evap or shock or necrosis
    verdict = "RESCUED (AVOIDED DISASTER)" if rescued else "MISSED HOLD"
    print(f"Trade #{tid:3d} | Actual PnL: {pnl:+5.1f}bp | MinCush: {cush:4.1f}BTC | MinSMA30: {sma:+.3f} | Pen: {pen:6.1f}x | {verdict}")
