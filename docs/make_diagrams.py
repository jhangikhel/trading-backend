"""
One-off script to (re)generate the architecture diagrams embedded in
docs/GCP_DEPLOYMENT.md. Not part of the application pipeline - run this
manually if you ever need to refresh the images:

    python docs/make_diagrams.py
"""
import os
import matplotlib.pyplot as plt
from matplotlib.patches import FancyBboxPatch, FancyArrowPatch
from matplotlib.lines import Line2D

OUT_DIR = os.path.join(os.path.dirname(__file__), "images")
os.makedirs(OUT_DIR, exist_ok=True)

BOX_FACE = "#eef2fb"
BOX_EDGE = "#2f4bc0"
ACCENT_FACE = "#fdeeee"
ACCENT_EDGE = "#b00020"
STORE_FACE = "#eefaf0"
STORE_EDGE = "#1b8a3a"


def box(ax, xy, w, h, text, face=BOX_FACE, edge=BOX_EDGE, fontsize=10.5, weight="bold"):
    x, y = xy
    patch = FancyBboxPatch(
        (x, y), w, h, boxstyle="round,pad=0.02,rounding_size=0.08",
        facecolor=face, edgecolor=edge, linewidth=1.6, zorder=2,
    )
    ax.add_patch(patch)
    ax.text(x + w / 2, y + h / 2, text, ha="center", va="center",
             fontsize=fontsize, fontweight=weight, color="#1a1a2e", zorder=3, linespacing=1.6)
    return patch


def arrow(ax, p1, p2, label=None, style="-|>", color="#555", ls="-"):
    a = FancyArrowPatch(p1, p2, arrowstyle=style, mutation_scale=16,
                         color=color, linewidth=1.4, linestyle=ls, zorder=1)
    ax.add_patch(a)
    if label:
        mx, my = (p1[0] + p2[0]) / 2, (p1[1] + p2[1]) / 2
        ax.text(mx, my + 0.15, label, ha="center", fontsize=8.5, color="#333", style="italic")


def architecture_overview():
    fig, ax = plt.subplots(figsize=(10, 6.5))
    ax.set_xlim(0, 10)
    ax.set_ylim(0, 7)
    ax.axis("off")
    ax.set_title("Delta Exchange Automated Trading - Architecture Overview", fontsize=13, fontweight="bold", pad=14)

    box(ax, (0.4, 4.9), 2.6, 1.3, "React Dashboard\n(Browser, Vite)")
    box(ax, (3.7, 4.0), 3.0, 2.3,
        "FastAPI Backend (uvicorn)\n\n"
        "trading_api.py - REST endpoints\n"
        "trading_scheduler.py - 10-min loop\n"
        "risk_manager.py - sizing & breaker\n"
        "credential_store.py - Fernet enc.")
    box(ax, (7.5, 5.3), 2.1, 1.0, "Delta Exchange\nIndia API", face=ACCENT_FACE, edge=ACCENT_EDGE)
    box(ax, (7.5, 3.9), 2.1, 1.0, "CoinDesk RSS\n(market news)", face=ACCENT_FACE, edge=ACCENT_EDGE)
    box(ax, (3.9, 1.1), 2.6, 1.3,
        "trading_data/\nSQLite (state/trades/\ndecisions) + encrypted\nAPI credentials",
        face=STORE_FACE, edge=STORE_EDGE)

    arrow(ax, (3.0, 5.55), (3.7, 5.55), "HTTP/JSON\n:8000")
    arrow(ax, (3.7, 5.3), (3.0, 5.3), "")
    arrow(ax, (6.7, 5.7), (7.5, 5.8), "HMAC-signed\nREST")
    arrow(ax, (6.7, 4.6), (7.5, 4.4), "public GET")
    arrow(ax, (5.2, 4.0), (5.2, 2.4), "read / write", style="<|-|>")

    fig.tight_layout()
    out = os.path.join(OUT_DIR, "architecture_overview.png")
    fig.savefig(out, dpi=160)
    plt.close(fig)
    print("Saved", out)


def gcp_deployment_topology():
    fig, ax = plt.subplots(figsize=(11.5, 7.5))
    ax.set_xlim(0, 11.5)
    ax.set_ylim(0, 7.8)
    ax.axis("off")
    ax.set_title("GCP Deployment Topology (single Compute Engine VM)", fontsize=13, fontweight="bold", pad=14)

    # Inbound path: browser -> firewall -> VM (straight down the middle-left)
    box(ax, (1.2, 6.5), 2.8, 0.9, "Internet\n(your browser)")
    box(ax, (0.9, 5.1), 3.4, 0.9, "GCP Firewall rules\nallow tcp:80, 443\n(8000 too if accessed directly)",
        face=ACCENT_FACE, edge=ACCENT_EDGE, fontsize=9)
    arrow(ax, (2.6, 6.5), (2.6, 6.0))
    arrow(ax, (2.6, 5.1), (2.6, 4.65))

    # VM container
    box(ax, (0.5, 0.5), 7.6, 4.15, "", face="#f7f9ff", edge="#555", fontsize=1)
    ax.text(0.9, 4.3, "Compute Engine VM  (e2-small, Ubuntu 22.04 LTS)", fontsize=10.5, fontweight="bold")

    box(ax, (0.9, 2.8), 3.3, 1.1, "nginx  (:80 / :443)\nserves frontend/dist\n(React production build)")
    box(ax, (4.5, 2.8), 3.3, 1.1, "systemd service\nuvicorn api:app  (:8000)")
    box(ax, (0.9, 1.0), 3.3, 1.1, "trading_data/ (persistent disk)\nSQLite + encrypted creds", face=STORE_FACE, edge=STORE_EDGE, fontsize=9.5)
    box(ax, (4.5, 1.0), 3.3, 1.1, "Optional: Cloud Storage bucket\nscheduled backups of trading_data/",
        face="#f3f0fb", edge="#6a3fb0", fontsize=9)

    arrow(ax, (4.2, 3.35), (4.5, 3.35), "reverse proxy\n/api/* (optional)")
    arrow(ax, (2.55, 2.8), (2.55, 2.1), "read / write", style="<|-|>")
    arrow(ax, (6.15, 2.8), (6.15, 2.1), "read / write", style="<|-|>")
    arrow(ax, (4.2, 1.55), (4.5, 1.55), "scheduled\nbackup", ls="--")

    # Outbound calls to external APIs, placed to the right of the VM so
    # arrows run horizontally and never cross the inbound browser/firewall path.
    box(ax, (9.3, 5.0), 2.0, 1.0, "Delta Exchange\nIndia API", face=ACCENT_FACE, edge=ACCENT_EDGE, fontsize=9.5)
    box(ax, (9.3, 3.5), 2.0, 1.0, "CoinDesk RSS\n(market news)", face=ACCENT_FACE, edge=ACCENT_EDGE, fontsize=9.5)
    arrow(ax, (7.8, 3.6), (9.3, 5.4), "HMAC-signed\nREST (outbound)", color="#777")
    arrow(ax, (7.8, 3.35), (9.3, 3.9), "public GET\n(outbound)", color="#777")

    fig.tight_layout()
    out = os.path.join(OUT_DIR, "gcp_deployment_topology.png")
    fig.savefig(out, dpi=160)
    plt.close(fig)
    print("Saved", out)


if __name__ == "__main__":
    architecture_overview()
    gcp_deployment_topology()
