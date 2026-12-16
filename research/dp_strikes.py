"""Strike-distance study for more profit per trade (BTC+ETH, full year,
5 entries, one trade per coin at a time, max 5 trades a day, 11% risk)."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import daily_premium_bt as bt

if __name__ == "__main__":
    for k in (1.0, 0.9, 1.1):
        for w in (1.0, 0.75, 1.25):
            r = bt.run_backtest("2025-12-02", "2026-12-15", {"k": k, "w": w, "underlyings": ["BTC", "ETH"]}, 1000.0)
            s = r["summary"]
            t = r["trades"]
            avg_usd = sum(x["pnl_usd"] for x in t) / len(t)
            avg_r = sum(x["r"] for x in t) / len(t)
            avg_credit_pct = 100 * sum(x["credit"] / x["width"] for x in t) / len(t)
            print(f"short {k}x  protection {w}x | trades {s['trades']} win {s['win_rate']} pf {s['profit_factor']} "
                  f"avg/trade {avg_r:+.4f}R (${avg_usd:+.2f}) premium {avg_credit_pct:.1f}% of width | "
                  f"$1000 -> ${s['end_capital']:,.0f} ({s['total_return_pct']:+.0f}%) dd {s['max_drawdown_pct']}% "
                  f"worst month {s['worst_month_pct']}%", flush=True)
