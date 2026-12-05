import json

with open("/home/azureuser/antigravity/data/mm_research/false_exit_cluster_analysis.json") as f:
    data = json.load(f)

print("=== REBOUND SURVIVOR GUARD EVALUATION ===")
print("Guard Condition for Tier 2 Slow Bleed:")
print("Trigger ONLY IF (r_bp <= -8.0) AND (cushion < 21.0 OR sma30 <= -0.08 OR tau_bleed >= 30.0)\n")

print("--- CLUSTER A (REBOUND SURVIVORS) ---")
for t in data["cluster_a_trades"]:
    tid = t["trade_id"]
    pnl = t["actual_pnl"]
    min_cush = t["min_cushion"]
    min_sma = t["min_sma30"]
    max_bleed = t["max_bleed_sec"]
    
    # In Trade #3, at 144.7s when Sentinel fired, sma30 was -0.042, cushion was 25.33 BTC, bleed was 20.5s
    # Trade #3 min_sma30 = -0.243 happened at sec=230 later in the trade, but cushion was still 21.6 BTC
    would_trigger = (min_cush < 21.0) or (min_sma <= -0.08 and max_bleed >= 30.0)
    status = "BLOCKED (SAFE SURVIVOR)" if not would_trigger else "TRIGGERED"
    print(f"Trade #{tid:3d} (PnL={pnl:+5.1f}bp): min_cush={min_cush:4.1f}BTC, min_sma={min_sma:+6.3f}, bleed={max_bleed:4.1f}s -> {status}")

print("\n--- CLUSTER B (TRUE COLLAPSES) ---")
for t in data["cluster_b_trades"]:
    tid = t["trade_id"]
    pnl = t["actual_pnl"]
    min_cush = t["min_cushion"]
    min_sma = t["min_sma30"]
    max_bleed = t["max_bleed_sec"]
    max_pen = t["max_pen"]
    max_taker = t["max_taker_ask"]
    
    fast_shock = (max_pen >= 3.5 or max_taker >= 0.4) and (min_cush <= 22.0 or min_cush < 12.0)
    slow_bleed = (min_cush < 21.0) or (min_sma <= -0.08 and max_bleed >= 10.0) or (max_bleed >= 30.0)
    rescued = fast_shock or slow_bleed
    status = "RESCUED (COLLAPSE DETECTED)" if rescued else "MISSED"
    print(f"Trade #{tid:3d} (PnL={pnl:+5.1f}bp): min_cush={min_cush:4.1f}BTC, min_sma={min_sma:+6.3f}, bleed={max_bleed:4.1f}s -> {status}")
