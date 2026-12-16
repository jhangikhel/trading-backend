"""SL <= 150% of the target: stop when the loss reaches 1.5 x the take-profit
amount (TP 0.7 -> loss 1.05 x credit -> buy-back cost 2.05 x credit)."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import dp_sl
import daily_premium_bt as bt

def v(tp, **kw):
    return {"tp": tp, "sl_x": 1 + 1.5 * tp, **kw}

VARIANTS = [("No stop (now)", {}),
            ("SL 150% (TP 70%)", v(0.7)),
            ("SL 150%, confirm 2 checks (10 min)", v(0.7, sl_confirm=2)),
            ("SL 150%, confirm 3 checks (15 min)", v(0.7, sl_confirm=3)),
            ("SL 150% (TP 50%)", v(0.5)),
            ("SL 150%, short strike 1.25x", v(0.7, k=1.25)),
            ("SL 150%, short strike 1.5x", v(0.7, k=1.5)),
            ("SL 150%, short 1.5x, confirm 2", v(0.7, k=1.5, sl_confirm=2))]

if __name__ == "__main__":
    for name, over in VARIANTS:
        tr = dp_sl.trades(over)
        fixed = bt._report(tr, [], {"risk_pct": 11.0}, ["BTC", "ETH"], 1000.0, "a", "b")["summary"]
        b = dp_sl.best(tr)
        stops = sum(1 for t in tr if t["reason"] == "STOP_LOSS")
        wins = [t["pnl"] for t in tr if t["pnl"] > 0]; losses = [t["pnl"] for t in tr if t["pnl"] < 0]
        ratio = (sum(losses) / len(losses)) / (sum(wins) / len(wins)) if wins and losses else 0
        line = (f"{name:36} | at 11%: $1000 -> ${fixed['end_capital']:,.0f} ({fixed['total_return_pct']:+.0f}%) dd {fixed['max_drawdown_pct']:.0f}% "
                f"win {fixed['win_rate']} pf {fixed['profit_factor']} | stops {stops}/{len(tr)} avg loss = {abs(ratio):.1f}x avg win")
        if b:
            line += f" | best under dd30: risk {b[0]}% -> {b[1]['total_return_pct']:+.0f}%"
        else:
            line += " | no risk keeps dd<=30%"
        print(line, flush=True)
