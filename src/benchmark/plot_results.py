import json
from pathlib import Path
import matplotlib.pyplot as plt
import numpy as np

RESULTS_PATH = Path("benchmarks/results.json")
OUT_PATH = Path("benchmarks/comparison.png")

data = json.loads(RESULTS_PATH.read_text())

modes = ["static_detect_only", "uncorrelated_restart", "aegis5g"]
labels = ["Static\nDetect-Only", "Uncorrelated\nRestart", "Aegis5G\n(EWMA + RCA)"]
colors = ["#64748b", "#ef4444", "#22c55e"]

def agg(mode):
    rows = [r for r in data if r["mode"] == mode]
    total_raw = sum(r["raw_alerts"] for r in rows)
    total_inc = sum(r["incidents_created"] for r in rows)
    recovered = sum(1 for r in rows if r["mttr_s"] is not None)
    return {
        "top1_pct": 100.0 * sum(1 for r in rows if r["top1_hit"]) / len(rows),
        "recovery_pct": 100.0 * recovered / len(rows),
        "compression": total_raw / max(1, total_inc),
        "flaps": sum(r["flaps"] for r in rows),
        "false_rem": sum(r["false_remediations"] for r in rows),
        "incidents": total_inc,
    }

stats = [agg(m) for m in modes]

plt.style.use("dark_background")
fig, axes = plt.subplots(1, 3, figsize=(14, 4.5), dpi=160)
fig.patch.set_facecolor("#0f172a")

x = np.arange(len(modes))

# Panel 1: Top-1 RCA Accuracy & Verified Recovery Rate (%)
ax = axes[0]
ax.set_facecolor("#1e293b")
w = 0.35
b1 = ax.bar(x - w / 2, [s["top1_pct"] for s in stats], w, label="Top-1 RCA (%)", color="#38bdf8")
b2 = ax.bar(x + w / 2, [s["recovery_pct"] for s in stats], w, label="Recovery Rate (%)", color="#22c55e")
ax.set_title("RCA Accuracy & Recovery Rate", fontsize=11, fontweight="bold", pad=10)
ax.set_xticks(x)
ax.set_xticklabels(labels, fontsize=9)
ax.set_ylim(0, 118)
ax.set_ylabel("Percentage (%)")
ax.legend(frameon=False, fontsize=8, loc="upper left")
for bars in (b1, b2):
    for bar in bars:
        h = bar.get_height()
        ax.text(bar.get_x() + bar.get_width() / 2, h + 2, f"{h:.0f}%", ha="center", va="bottom", fontsize=8)

# Panel 2: Alert Compression Ratio (x)
ax = axes[1]
ax.set_facecolor("#1e293b")
bars = ax.bar(x, [s["compression"] for s in stats], width=0.52, color=colors)
ax.set_title("Alert Compression Ratio (Higher = Less Noise)", fontsize=11, fontweight="bold", pad=10)
ax.set_xticks(x)
ax.set_xticklabels(labels, fontsize=9)
ax.set_ylim(0, max(s["compression"] for s in stats) + 1.0)
ax.set_ylabel("Raw Alerts / Incident (x)")
for bar, s in zip(bars, stats):
    h = bar.get_height()
    ax.text(bar.get_x() + bar.get_width() / 2, h + 0.08, f"{h:.2f}x\n({s['incidents']} inc)", ha="center", va="bottom", fontsize=8)

# Panel 3: Stability — Total Flaps & False Remediations (Lower = Safer)
ax = axes[2]
ax.set_facecolor("#1e293b")
b1 = ax.bar(x - w / 2, [s["flaps"] for s in stats], w, label="Total Flaps", color="#f97316")
b2 = ax.bar(x + w / 2, [s["false_rem"] for s in stats], w, label="False Remediations", color="#ef4444")
ax.set_title("Remediation Instability (Lower = Safer)", fontsize=11, fontweight="bold", pad=10)
ax.set_xticks(x)
ax.set_xticklabels(labels, fontsize=9)
ax.set_ylim(0, max(s["flaps"] for s in stats) + 6)
ax.set_ylabel("Count across 5 Trials")
ax.legend(frameon=False, fontsize=8, loc="upper right")
for bars in (b1, b2):
    for bar in bars:
        h = bar.get_height()
        ax.text(bar.get_x() + bar.get_width() / 2, h + 0.5, f"{int(h)}", ha="center", va="bottom", fontsize=8)

for a in axes:
    a.grid(axis="y", linestyle="--", alpha=0.25)
    a.spines["top"].set_visible(False)
    a.spines["right"].set_visible(False)

fig.suptitle("Aegis5G Live 5G SA Benchmark (Open5GS v2.8.0 + UERANSIM — 15 Trials)", fontsize=13, fontweight="bold", y=0.99)
plt.tight_layout(rect=[0, 0, 1, 0.94])
plt.savefig(OUT_PATH, facecolor=fig.get_facecolor())
print(f"Saved chart to {OUT_PATH}")
