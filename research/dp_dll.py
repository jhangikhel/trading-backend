"""Daily loss limit study (5 entries, one trade per coin at a time)."""
import os, sys, random
import numpy as np
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import dp_sl
import daily_premium_bt as bt

if __name__ == "__main__":
    base = dp_sl.trades({})
    for risk in (11.0, 8.0):
        for lim in (None, 8.0, 5.0, 3.0, 2.0):
            tr = bt.daily_loss_limit(base, lim, risk, [])
            sm = bt._report(tr, [], {"risk_pct": risk}, ["BTC", "ETH"], 1000.0, "a", "b")["summary"]
            med, p30, worst = dp_sl.mc(tr, risk)
            days = {}
            for t in tr: days[t["day"]] = days.get(t["day"], 0) + risk * t["r"]
            print(f"risk {risk:4.1f}% limit {str(lim)+'%' if lim else 'off':5} | $1000 -> ${sm['end_capital']:,.0f} ({sm['total_return_pct']:+.0f}%) "
                  f"dd {sm['max_drawdown_pct']:.1f}% win {sm['win_rate']} pf {sm['profit_factor']} n {sm['trades']} "
                  f"worst month {sm['worst_month_pct']:+.1f}% | worst day {min(days.values()):+.1f}% | shuffled dd median {100*med:.1f}% P(>30%) {100*p30:.1f}%", flush=True)
