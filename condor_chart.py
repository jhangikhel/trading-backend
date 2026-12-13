"""Generate Iron Condor payoff diagrams (P&L vs underlying price at expiry)."""
import json
import os
import numpy as np
import matplotlib.pyplot as plt

DATA_DIR = os.path.join(os.path.dirname(__file__), "data")
CHART_DIR = os.path.join(os.path.dirname(__file__), "charts")
os.makedirs(CHART_DIR, exist_ok=True)

ASSET_NAMES = {
    "BTCUSD": "Bitcoin (BTC/USD)",
    "ETHUSD": "Ethereum (ETH/USD)",
    "XAUTUSD": "Gold (XAU/USD)",
}


def payoff(condor, spot_range):
    sp = condor["legs"]["short_put"]["strike"]
    lp = condor["legs"]["long_put"]["strike"]
    sc = condor["legs"]["short_call"]["strike"]
    lc = condor["legs"]["long_call"]["strike"]
    net_credit = condor["net_credit"]

    pnl = np.zeros_like(spot_range)
    for i, s in enumerate(spot_range):
        put_leg = max(sp - s, 0) - max(lp - s, 0)   # short put payoff - long put payoff (cost basis)
        call_leg = max(s - sc, 0) - max(s - lc, 0)  # short call payoff - long call payoff
        pnl[i] = net_credit - put_leg - call_leg
    return pnl


def plot_condor(symbol, condor):
    sp = condor["legs"]["short_put"]["strike"]
    lp = condor["legs"]["long_put"]["strike"]
    sc = condor["legs"]["short_call"]["strike"]
    lc = condor["legs"]["long_call"]["strike"]

    pad = (sc - sp) * 0.6
    lo = lp - pad * 0.5
    hi = lc + pad * 0.5
    spot_range = np.linspace(lo, hi, 400)
    pnl = payoff(condor, spot_range)

    fig, ax = plt.subplots(figsize=(9, 5.4))
    ax.plot(spot_range, pnl, color="#1b2a4a", linewidth=2)
    ax.axhline(0, color="#888888", linewidth=0.8)
    ax.fill_between(spot_range, pnl, 0, where=(pnl >= 0), color="#1b8a3a", alpha=0.25, label="Profit zone")
    ax.fill_between(spot_range, pnl, 0, where=(pnl < 0), color="#b00020", alpha=0.2, label="Loss zone")

    ymax = max(pnl) * 1.35
    ymin = min(pnl) * 1.15
    for x, lbl, color in [
        (lp, f"Long Put\n{lp:,.0f}", "#b00020"),
        (sp, f"Short Put\n{sp:,.0f}", "#1b8a3a"),
        (sc, f"Short Call\n{sc:,.0f}", "#1b8a3a"),
        (lc, f"Long Call\n{lc:,.0f}", "#b00020"),
    ]:
        ax.axvline(x, color=color, linestyle=":", linewidth=1)
        ax.text(x, max(pnl) * 1.12, lbl, color=color, fontsize=7.5, ha="center", va="bottom")

    ax.set_ylim(ymin, ymax)
    ax.axhline(condor["max_profit"], color="#1b8a3a", linestyle="--", linewidth=0.8, alpha=0.6)
    ax.axhline(-condor["max_loss"], color="#b00020", linestyle="--", linewidth=0.8, alpha=0.6)
    ax.text(hi, condor["max_profit"], f" Max Profit {condor['max_profit']:.2f}", color="#1b8a3a", fontsize=8, va="center")
    ax.text(hi, -condor["max_loss"], f" Max Loss {condor['max_loss']:.2f}", color="#b00020", fontsize=8, va="center")

    ax.set_title(f"{ASSET_NAMES.get(symbol, symbol)} - Iron Condor Payoff at Expiry", fontsize=13, fontweight="bold", pad=38)
    ax.set_xlabel("Underlying Price at Expiry")
    ax.set_ylabel("Profit / Loss (per 1 contract/lot, in quote currency)")
    ax.legend(loc="lower center", fontsize=8, ncol=2)
    ax.grid(True, linestyle=":", alpha=0.5)
    fig.tight_layout()

    fname = os.path.join(CHART_DIR, f"{symbol}_iron_condor.png")
    fig.savefig(fname, dpi=150)
    plt.close(fig)
    print(f"Saved {fname}")


def run_condor_charts():
    with open(os.path.join(DATA_DIR, "iron_condors.json")) as f:
        condors = json.load(f)
    for symbol, condor in condors.items():
        if condor is None:
            continue
        plot_condor(symbol, condor)
    print("All Iron Condor payoff diagrams generated.")


if __name__ == "__main__":
    run_condor_charts()
