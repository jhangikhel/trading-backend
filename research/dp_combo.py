"""Several same-day entry times together (cache only). Best return with max
drawdown <= DD_CAP, for 'independent' and 'one trade per coin at a time'."""
import os, sys, itertools, json
from concurrent.futures import ProcessPoolExecutor
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import dp_opt
import daily_premium_bt as bt

BASE = json.loads(os.environ.get("BASE", '{"em_source":"straddle","k":1.0,"w":1.0,"tp":0.7,"sides":"trend","trend_hours":24}'))
HOURS = [int(x) for x in os.environ.get("HOURS", "2,3,4,6").split(",")]


def one_at_a_time(trades):
    out, busy = [], {}
    for t in sorted(trades, key=lambda t: (t["entry_time"], t["underlying"])):
        if busy.get(t["underlying"], "") > t["entry_time"]:
            continue
        out.append(t)
        busy[t["underlying"]] = t["exit_time"]
    return out


def split_stats(trades, risk):
    res = {}
    for name, f in (("tune", lambda t: t["day"] < "2026-08-01"), ("verify", lambda t: t["day"] >= "2026-08-01")):
        s = bt._report([t for t in trades if f(t)], [], {"risk_pct": risk}, ["BTC", "ETH"], 1000.0, "x", "y")["summary"]
        res[name] = (s["total_return_pct"], s["max_drawdown_pct"], s["win_rate"], s["profit_factor"])
    return res


if __name__ == "__main__":
    configs = [dict(BASE, entry_hour_utc=h, underlyings=["BTC", "ETH"]) for h in HOURS]
    with ProcessPoolExecutor(6) as ex:
        per_hour = {g["entry_hour_utc"]: tr for g, tr in ex.map(dp_opt.trades_for, configs)}
    sizes = [int(x) for x in os.environ.get("SIZES", ",".join(str(i) for i in range(1, len(HOURS) + 1))).split(",")]
    for n in sizes:
        for combo in itertools.combinations(HOURS, n):
            allt = [dict(t, stream=h) for h in combo for t in per_hour[h]]
            modes = (("indep", allt), ("1-at-a-time", one_at_a_time(allt)))
            if os.environ.get("ONLY_ONE"):
                modes = modes[1:]
            for mode, tr in modes:
                b = dp_opt.best_risk(tr, ["BTC", "ETH"])
                if not b:
                    continue
                risk, s = b
                sp = split_stats(tr, risk)
                print(f"{str(combo):14} {mode:12} risk {risk:4.1f}% ret {s['total_return_pct']:7.1f}% dd {s['max_drawdown_pct']:5.1f} "
                      f"win {s['win_rate']} pf {s['profit_factor']} n {s['trades']} avgM {s['avg_month_pct']} | "
                      f"tune {sp['tune'][0]:.0f}%/dd{sp['tune'][1]:.0f} verify {sp['verify'][0]:.0f}%/dd{sp['verify'][1]:.0f}", flush=True)
