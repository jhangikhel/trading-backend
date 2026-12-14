"""Generate annotated candlestick charts (1H & 15M) for each asset with
buy/sell/SL/target levels drawn as horizontal lines."""
import pandas as pd
import mplfinance as mpf
import matplotlib.pyplot as plt
import os
import json
import analysis_store

DATA_DIR = os.path.join(os.path.dirname(__file__), "data")
CHART_DIR = os.path.join(os.path.dirname(__file__), "charts")
os.makedirs(CHART_DIR, exist_ok=True)

ASSET_NAMES = {
    "BTCUSD": "Bitcoin (BTCUSD)",
    "ETHUSD": "Ethereum (ETHUSD)",
    "SOLUSD": "Solana (SOLUSD)",
    "XAUTUSD": "Gold (XAUT/USD)",
    "SLVONUSD": "Silver (SLVON/USD)",
    "QQQBUSD": "Nasdaq 100 (QQQB/USD)",
    "NVDABUSD": "NVIDIA (NVDAB/USD)",
    "ANTBUSD": "Anthropic (ANTB/USD)",
    "GOOGLBUSD": "Alphabet / Google (GOOGLB/USD)",
    "TSLABUSD": "Tesla (TSLAB/USD)",
    "MSFTBUSD": "Microsoft (MSFTB/USD)",
    "AAPLBUSD": "Apple (AAPLB/USD)",
    "AMZNBUSD": "Amazon (AMZNB/USD)",
    "METABUSD": "Meta (METAB/USD)",
}


def load_ohlc(symbol, res):
    df = pd.read_csv(os.path.join(DATA_DIR, f"{symbol}_{res}.csv"), parse_dates=["datetime"])
    df = df.set_index("datetime")
    # Candle times are stored in UTC; plot them in India time (IST).
    idx = pd.to_datetime(df.index, utc=True)
    df.index = idx.tz_convert("Asia/Kolkata").tz_localize(None)
    df = df.rename(columns={"open": "Open", "high": "High", "low": "Low", "close": "Close", "volume": "Volume"})
    return df


def draw_trendline(ax, trendline, offset, n_bars, color, label):
    """Draw a fitted diagonal trendline across the plotted candle window.
    `offset` realigns the regression (fit on the full historical df) onto
    the shorter df_plot window, since mplfinance uses an integer 0..n-1
    x-axis for the bars actually shown."""
    if not trendline:
        return
    slope = trendline["slope"]
    intercept = trendline["intercept"]
    x0, x1 = 0, n_bars - 1
    y0 = slope * (offset + x0) + intercept
    y1 = slope * (offset + x1) + intercept
    ax.plot([x0, x1], [y0, y1], linestyle="-.", linewidth=1.4,
            color=color, alpha=0.85, label=label, zorder=5)


def plot_chart(symbol, res, plan, info, n_bars):
    df = load_ohlc(symbol, res)
    df_plot = df.tail(n_bars)

    buy_entry = plan["buy_entry"]
    buy_sl = plan["buy_sl"]
    sell_entry = plan["sell_entry"]
    sell_sl = plan["sell_sl"]

    hlines = dict(
        hlines=[buy_entry, buy_sl, sell_entry, sell_sl],
        colors=["#1b8a3a", "#b00020", "#1b4fb0", "#b00020"],
        linestyle=["--", ":", "--", ":"],
        linewidths=[1.4, 1.2, 1.4, 1.2],
    )

    mc = mpf.make_marketcolors(up="#26a69a", down="#ef5350", inherit=True)
    style = mpf.make_mpf_style(base_mpf_style="charles", marketcolors=mc, gridstyle=":", gridcolor="#dddddd")

    title = f"{ASSET_NAMES.get(symbol, symbol)} - {res.upper()} Chart (IST)"
    fname = os.path.join(CHART_DIR, f"{symbol}_{res}.png")

    fig, axlist = mpf.plot(
        df_plot, type="candle", style=style, hlines=hlines,
        volume=True, title=title, returnfig=True, figsize=(11, 6.2),
        tight_layout=True,
    )
    ax = axlist[0]
    # mplfinance plots candles on an integer x-axis (0..n-1), not real datetimes,
    # so annotation x-coordinates must use the integer index, not Timestamps.
    n = len(df_plot)
    label_x = n * 1.002
    box = dict(boxstyle="round,pad=0.2", fc="white", ec="none", alpha=0.85)

    # Draw diagonal trendlines (support/resistance) fitted on this timeframe.
    trendlines = info.get("trendlines") if info else None
    if trendlines:
        n_total = trendlines.get("n_total", n)
        offset = max(0, n_total - n)
        st = trendlines.get("support_trend")
        rt = trendlines.get("resistance_trend")
        drew_any = False
        if st:
            draw_trendline(ax, st, offset, n, "#2e7d32", f"Diagonal Support ({st['direction']})")
            drew_any = True
        if rt:
            draw_trendline(ax, rt, offset, n, "#8e24aa", f"Diagonal Resistance ({rt['direction']})")
            drew_any = True
        if drew_any:
            ax.legend(loc="upper left", fontsize=7.5, framealpha=0.85)

    # Auto-space labels vertically so they don't overlap when levels are close
    # together relative to the chart's visible price range (common on 4H charts
    # where the full range spans many more % than the tight buy/sell/SL band).
    y_lo, y_hi = ax.get_ylim()
    min_gap = (y_hi - y_lo) * 0.045
    items = [
        [buy_entry, f"BUY {buy_entry:,.2f}", "#1b8a3a", 9, "bold"],
        [buy_sl, f"SL {buy_sl:,.2f}", "#b00020", 8, "normal"],
        [sell_entry, f"SELL {sell_entry:,.2f}", "#1b4fb0", 9, "bold"],
        [sell_sl, f"SL {sell_sl:,.2f}", "#b00020", 8, "normal"],
    ]
    items.sort(key=lambda it: it[0])
    for i in range(1, len(items)):
        if items[i][0] - items[i - 1][0] < min_gap:
            items[i][0] = items[i - 1][0] + min_gap

    # The pairwise spacing above only keeps labels from overlapping EACH
    # OTHER - it never expands the axis itself, so if the lowest (or, after
    # being pushed up repeatedly, the highest) label ends up at/below/above
    # the candle-derived y-limits, its text gets clipped by the plot/volume
    # subplot boundary instead of just rendering in blank margin. Expand the
    # y-axis to guarantee headroom for every label, regardless of where the
    # underlying candles happen to sit.
    label_margin = min_gap * 0.6
    lowest_label_y = items[0][0] - label_margin
    highest_label_y = items[-1][0] + label_margin
    if lowest_label_y < y_lo or highest_label_y > y_hi:
        ax.set_ylim(min(y_lo, lowest_label_y), max(y_hi, highest_label_y))

    for y_label, text, color, fontsize, weight in items:
        ax.text(label_x, y_label, text, color=color, fontsize=fontsize, va="center",
                fontweight=weight, bbox=box)
    ax.set_xlim(right=n * 1.18)
    fig.savefig(fname, dpi=150)
    plt.close(fig)
    print(f"Saved {fname}")
    return fname


def run_chart_gen():
    all_plans = analysis_store.load_plans()

    for symbol, info in all_plans.items():
        plan = info["plan"]
        plot_chart(symbol, "4h", plan, info["h4"], n_bars=120)
        plot_chart(symbol, "1h", plan, info["h1"], n_bars=120)
        plot_chart(symbol, "15m", plan, info["m15"], n_bars=120)
    print("All charts generated.")


if __name__ == "__main__":
    run_chart_gen()
