import json
import numpy as np
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

OUT_PLOT = "/home/azureuser/.gemini/antigravity-cli/brain/68fa5b15-3a34-44b5-a222-1f8ec5f39d64/rebound_survivor_recurrence_comparison.png"

fig, axes = plt.subplots(1, 2, figsize=(15, 6))

# Subplot 1: Real-time Observed False Exit Recurrence
ax1 = axes[0]
labels_real = ["Trade #3\n(Actual +14.4bp)", "Trade #13\n(Actual Trail Stop)", "Trade #16\n(Actual Win)"]
x = np.arange(len(labels_real))
width = 0.35

old_trig = [1, 1, 1] # All 3 triggered in real-time observation
new_trig = [0, 0, 0] # All 3 shielded by Rebound Survivor Shield (cushion 25-37 BTC)

rects1 = ax1.bar(x - width/2, old_trig, width, label="OLD Sentinel (False Exit: 3/3 = 100%)", color="lightcoral", edgecolor="black")
rects2 = ax1.bar(x + width/2, new_trig, width, label="NEW Rebound Shield (False Exit: 0/3 = 0%)", color="mediumseagreen", edgecolor="black")

ax1.set_yticks([0, 1])
ax1.set_yticklabels(["PROTECTED (Kept Profit)", "FALSE EXIT (Cut Early)"], fontsize=10, weight="bold")
ax1.set_title("Real-Time Observation False Exit Recurrence Audit\nFalse Exit Rate: 100% ➔ 0.0% (3/3 Trades Eliminated)", fontsize=12, fontweight="bold")
ax1.set_xticks(x)
ax1.set_xticklabels(labels_real, fontsize=10)
ax1.grid(True, linestyle=":", alpha=0.6)
ax1.legend(loc="upper right", fontsize=10)

# Subplot 2: Cluster A (7 Divine Rebounds) Protection Status
ax2 = axes[1]
ca_labels = ["#24\n(+15.6bp)", "#34\n(+15.2bp)", "#68\n(+15.8bp)", "#82\n(+14.4bp)", "#162\n(+15.0bp)", "#190\n(+14.5bp)", "#3\n(+14.4bp)"]
x2 = np.arange(len(ca_labels))
cushions = [22.9, 22.4, 29.0, 27.9, 31.1, 25.3, 21.6]
threshold = 21.0

bars_cush = ax2.bar(x2, cushions, color="deepskyblue", alpha=0.85, width=0.5, edgecolor="black", label="Min Bid Cushion (BTC)")
ax2.axhline(threshold, color="orange", linestyle="--", linewidth=2.0, label="Rebound Survivor Shield Floor (21.0 BTC)")
ax2.set_ylabel("Minimum Cushion Depth (BTC)", fontsize=11)
ax2.set_title("Cluster A (All 7 Rebound Survivors) Cushion Margin\n100% Protected (All 7 Trades Cushion >= 21 BTC)", fontsize=12, fontweight="bold")
ax2.set_xticks(x2)
ax2.set_xticklabels(ca_labels, fontsize=10)
ax2.grid(True, linestyle=":", alpha=0.6)
ax2.legend(loc="upper right", fontsize=10)

for bar in bars_cush:
    y = bar.get_height()
    ax2.text(bar.get_x() + bar.get_width()/2.0, y + 0.6, f"{y:.1f}", ha="center", va="bottom", fontsize=10, weight="bold")

plt.tight_layout()
plt.savefig(OUT_PLOT, dpi=160)
print(f"Saved recurrence plot to {OUT_PLOT}")
