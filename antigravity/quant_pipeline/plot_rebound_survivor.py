import json
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np

with open("/home/azureuser/antigravity/data/mm_research/false_exit_cluster_analysis.json") as f:
    data = json.load(f)

a_trades = data["cluster_a_trades"]
b_trades = data["cluster_b_trades"]

fig, axes = plt.subplots(2, 2, figsize=(15, 12))

# Plot 1: Min Cushion vs Min SMA30 (Net Drift)
ax = axes[0, 0]
for t in a_trades:
    bleed = t["max_bleed_sec"]
    cush = t["min_cushion"]
    pen = t["max_pen"]
    tid = t["trade_id"]
    if bleed <= 5.0:
        color = "deepskyblue"
        marker = "^"
    elif cush >= 25.0 and pen < 50.0:
        color = "limegreen"
        marker = "o"
    else:
        color = "royalblue"
        marker = "s"
    ax.scatter(cush, t["min_sma30"], color=color, s=130, edgecolors="black", marker=marker, zorder=4)
    ax.annotate(f"#{tid}", (cush + 0.4, t["min_sma30"] + 0.005), fontsize=9)

for t in b_trades:
    cush = t["min_cushion"]
    tid = t["trade_id"]
    ax.scatter(cush, t["min_sma30"], color="crimson", s=150, edgecolors="black", marker="X", zorder=4)
    ax.annotate(f"#{tid}", (cush + 0.4, t["min_sma30"] + 0.005), fontsize=9, color="darkred", weight="bold")

# Threshold lines
ax.axvline(22.0, color="orange", linestyle="--", alpha=0.8, label="Cushion Floor (22 BTC)")
ax.axhline(-0.08, color="purple", linestyle="--", alpha=0.8, label="Structural Necrosis SMA30 (-0.08)")
ax.set_title("Rebound Survivor vs Collapse: Cushion vs Min SMA30", fontsize=11, fontweight="bold")
ax.set_xlabel("Minimum Total Bid Cushion (BTC)")
ax.set_ylabel("Minimum SMA30 Net Drift")
ax.grid(True, linestyle=":", alpha=0.6)
ax.legend(loc="lower left", fontsize=8)

# Plot 2: Penetration vs Bleed Duration
ax = axes[0, 1]
for t in a_trades:
    bleed = t["max_bleed_sec"]
    cush = t["min_cushion"]
    pen = t["max_pen"]
    tid = t["trade_id"]
    color = "deepskyblue" if bleed <= 5.0 else ("limegreen" if (cush >= 25.0 and pen < 50.0) else "royalblue")
    ax.scatter(bleed, np.log10(pen + 1), color=color, s=130, edgecolors="black", zorder=4)
    ax.annotate(f"#{tid}", (bleed + 1.0, np.log10(pen + 1)), fontsize=9)

for t in b_trades:
    bleed = t["max_bleed_sec"]
    pen = t["max_pen"]
    tid = t["trade_id"]
    ax.scatter(bleed, np.log10(pen + 1), color="crimson", s=150, edgecolors="black", marker="X", zorder=4)
    ax.annotate(f"#{tid}", (bleed + 1.0, np.log10(pen + 1)), fontsize=9, color="darkred", weight="bold")

ax.set_title("Penetration (log10) vs Max Bleed Duration", fontsize=11, fontweight="bold")
ax.set_xlabel("Max Continuous Bleed Duration (seconds)")
ax.set_ylabel("Max Penetration (log10 scale)")
ax.grid(True, linestyle=":", alpha=0.6)

# Plot 3: Subclusters Breakdown Bar Chart
ax = axes[1, 0]
sub_labels = ["A1: Flash Dip\n(#34, #82)", "A2: Heavy Cushion\n(#68, #190)", "A3: Bleed Survivor\n(#3, #24, #162)", "Cluster B: Collapse\n(#58, #60, #100, #134, #147, #152)"]
avg_cushion = [25.1, 27.2, 25.2, 22.7]
avg_mae = [21.7, 6.8, 13.3, 41.8]
colors = ["deepskyblue", "limegreen", "royalblue", "crimson"]
x = np.arange(len(sub_labels))
width = 0.35
ax.bar(x - width/2, avg_cushion, width, label="Min Cushion (BTC)", color=colors, alpha=0.85, edgecolor="black")
ax.bar(x + width/2, avg_mae, width, label="Avg Max Drawdown |MAE| (bp)", color="gold", alpha=0.85, edgecolor="black")
ax.set_ylabel("Metrics Magnitude (BTC / bp)")
ax.set_title("Subcluster Micro Metrics: Cushion vs Drawdown Depth", fontsize=11, fontweight="bold")
ax.set_xticks(x)
ax.set_xticklabels(sub_labels, fontsize=8)
ax.grid(True, linestyle=":", alpha=0.6)
ax.legend(loc="upper left", fontsize=8)

# Plot 4: 4AGENT FAKE_BREAKOUT Verdict Distribution
ax = axes[1, 1]
labels_4agent = ["Opportunity Cost\n(Missed +30s Surge)\n39,837 (52.0%)", "Saved Capital\n(True Reversal)\n36,417 (47.6%)", "Flat\n331 (0.4%)"]
sizes = [39837, 36417, 331]
colors_pie = ["gold", "crimson", "gray"]
ax.pie(sizes, labels=labels_4agent, colors=colors_pie, autopct="%1.1f%%", startangle=140, explode=(0.05, 0, 0), textprops={"fontsize": 9, "weight": "bold"})
ax.set_title("4AGENT FAKE_BREAKOUT Veto Audit (76,585 Episodes)\nTotal Opportunity Cost: -97,645 bp", fontsize=11, fontweight="bold")

plt.tight_layout()
out_path = "/home/azureuser/.gemini/antigravity-cli/brain/68fa5b15-3a34-44b5-a222-1f8ec5f39d64/rebound_survivor_cluster_analysis.png"
plt.savefig(out_path, dpi=160)
print(f"Saved plot to {out_path}")
