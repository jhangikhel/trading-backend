"""
Combined backtest - Iron condor + Iron butterfly + Daily premium + DP Overnight + DP 21:30 trend + Gold condor +
Twin spreads + Ladder spreads + Price Action patterns from ONE pot
================================================================================================================
Each strategy picks its trades with its own rules, exactly as its own backtest does
(iron_condor_bt.select_trades / daily_premium_bt.select_trades: every filter there works
in R, so no capital is needed yet). Then one pot holds all of them:

  * the expiry days of all the strategies are walked in order;
  * every strategy has its own part of the pot: share_pct % of the starting pot plus its own results so far,
    and sizes its trades of the day with its own size rules (risk %, $ cap, contracts cap, IV / calm-market
    share - daily_premium_bt.size_day) exactly as its own backtest started with that share does:
      - Daily premium from its part at the start of the day (it compounds on its own results, as its own
        backtest and paper trade do);
      - the condors the same way, or from share_pct % of the starting pot when a fixed amount is set for them
        (account_usd: iron_condor_bt.sizing_settings); a condor trade too
        small for one contract is skipped, as there;
  * the day's P&L of all of them is added up in the one pot. One strategy's wins and losses do not change
    another's trade sizes, so each strategy's trades here (the Strategy filter) are its own backtest's trades
    with share_pct % of the starting pot as its starting amount.

Twin spreads (ts) and Ladder spreads (ls) size every spread as a % of its part of the pot (btc_risk_pct / eth_risk_pct, Ladder's
late spreads late_risk_pct; its own contracts cap), compounding on its own results: its trades here are its own
backtest's trades from share_pct % of the starting pot (select_trades of twin_spreads_bt / ladder_spreads_bt). A day's spreads are all sized before the day's
results are known, so one strategy's results never change another's trades.

Price Action patterns (pp) is a futures strategy: its trades last hours to days. Each risks risk_pct % of its part at the
entry and is booked when it ends, on the settlement day its exit falls in (pot_day: 12:00 to 12:00 UTC), so its trades are
its own backtest's too. A trade still running at the end of the period is an open trade.

One shared pot (shared=True): the parts are not kept apart. Every strategy sizes from share_pct % of the WHOLE pot at the
start of the settlement day (the shares are sizes and need not add up to 100), so all of them compound on the common
result, and a loss of one makes the next trades of all smaller. A condor with a fixed amount still sizes from share_pct %
of the starting pot, and the $ and contracts caps apply as ever. Only results known at the entry are used: a pot day
starts with everything that ended by 12:00 UTC the day before, and pp sizes from the start of the pot day it enters on.
The trades then differ from each strategy's own backtest.

All live (all_live=True): the trades left when all of the strategies trade live at once. Delta nets the positions of one
option, so a live entry is refused while another live trade holds one of its options (options_trading.share_clash); only
Twin and Ladder spreads' trades share an option, on the same side. The trades of a day are walked in entry order
(live_day) with what each could be sized to: one that is refused goes to skips ("blocked"), and a roll whose new
spread is refused leaves the first spread as it was without the roll. Works with both kinds of pot. Not looked at: a
later Daily premium entry that would have been taken because an earlier one was refused, and Delta's margin.
Price Action patterns (futures) are never refused.

DP Overnight (ov) and DP 21:30 trend (t21) come from dp_evening_bt with the rules they trade with now; each sizes from
its own part like Daily premium (live: Daily premium's capital_pct of the starting account plus its own results).

Iron condor and Iron butterfly are both the BTC/ETH Iron condor section's engine (iron_condor_bt),
each with its structure fixed: "ic" (shorts k x the move out) and "fly" (both shorts at the money).

Timing: Daily premium enters 02-07 UTC and settles 12:00 UTC the same day; Iron condor and Iron
butterfly enter 16:05 UTC the day before and settle 12:00 UTC; DP Overnight enters 17:00-20:30 UTC and DP 21:30
trend 16:00 UTC the day before and both settle 12:00 UTC; Gold condor enters 17:05 UTC the
day before and settles 16:00 UTC; Twin spreads enters 10:00 UTC and Ladder spreads 10:00-11:00 UTC, both settle 12:00 UTC the same day
(its backtest lists a day once its expiry has settled). So everything that settles on a day was opened after the day before's
results were known - the start-of-day balance Daily premium sizes from is already final.

With one strategy at 100 % the result is that strategy's own backtest.

Up to now (upto_now and a to_date of today): every strategy takes today's entries made so far; the trades
still running are sized as the others but listed apart ("open_trades", strategy set) and left out of the
pot, the curve, the months and every figure until they settle (daily_premium_bt._report does the same).
"""
import ast
from datetime import datetime, timedelta, timezone

import numpy as np

import daily_premium_bt as bt
import dp_evening_bt as evening
import iron_condor_bt as icbt
import iron_condor_paper as icp
import gold_condor_paper as gcp
import ladder_spreads_bt as lsbt
import loss_double
import options_trading as ot
import pattern_trades_bt as ptbt
import twin_spreads_bt as tsbt

ORDER = ("ic", "fly", "dp", "ov", "t21", "gc", "ts", "ls", "pp")
TITLES = {"ic": "Iron condor", "fly": "Iron butterfly", "dp": "Daily premium", "ov": "DP Overnight",
          "t21": "DP 21:30 trend", "gc": "Gold condor", "ts": "Twin spreads", "ls": "Ladder spreads",
          "pp": "Price Action patterns"}
SPREADS = {"ts": tsbt, "ls": lsbt}              # the same-day spread strategies: sized by their own backtest
STOPS = ("STOP_LOSS", "DEFAULT_STOP", "SL")
PROFITS = ("TAKE_PROFIT", "T1", "T2", "T3")     # T1-T3: Price Action patterns' targets
CONDOR_STRUCTURE = {"ic": "ic", "fly": "fly"}   # parts on the Iron condor section, each with its structure fixed
# all live: the order the server looks at the strategies in, for entries at the same time (api.py), and their live sources
LIVE_ORDER = ("dp", "ov", "t21", "ic", "fly", "gc", "ts", "ls")
SHARING = {"ts": "twin_spreads", "ls": "ladder_spreads"}
GOLD_FROM = "2026-07-24"      # Delta's Gold options began 24 Jul 2026


def _select(key, from_date, to_date, settings, progress, asof=None, capital=None, shared=False):
    """(trades, skips, settings to show, settings to size with, coins, last day) of one strategy. asof: up to
    now (daily_premium_bt.asof_for). capital: the strategy's part of the starting pot (Twin and Ladder spreads are sized here,
    not with shared: sized day by day from the pot)."""
    if key == "dp":
        trades, skips, s, unders, to_day = bt.select_trades(from_date, to_date, settings, progress, asof=asof)
        return trades, skips, s, s, unders, to_day
    if key in evening.KEYS:
        trades, skips, s, coins, to_day = evening.select_trades(key, from_date, to_date, settings, progress, asof)
        return trades, skips, s, evening.sizing(key, s), coins, to_day
    if key in SPREADS:        # already sized (% of its part, compounding); only settled days
        m = SPREADS[key]
        with m.RUN_LOCK:
            trades, skips, s, to_day = m.select_trades(from_date, to_date, settings, progress, capital=capital,
                                                      sized=not shared)
        return trades, skips, s, s, lsbt.coins_of(s) if key == "ls" else list(s["coins"]), to_day
    if key == "pp":
        with ptbt.RUN_LOCK:
            trades, filtered, s, _ = ptbt.select_trades(from_date, to_date, settings,
                                                        progress)
        skips = [{"day": ptbt._day(x["T"]), "underlying": ptbt.coin(x["symbol"]),
                  "entry_hour": x["T"] // 3600 % 24, "reason": x["reason"]} for x in filtered]
        return trades, skips, s, {}, [ptbt.coin(x) for x in s["symbols"]], to_date
    sec = gcp.SECTION if key == "gc" else icp.SECTION
    trades, skips, s, coins, to_day = icbt.select_trades(from_date, to_date, settings, progress, section=sec,
                                                         asof=asof)
    return trades, skips, s, icbt.sizing_settings(s, coins), coins, to_day


def _sized_from(key, part, t, base):
    """What a trade was sized from: the strategy's part of the pot."""
    return t["sized_from"] if key in SPREADS else base


def pot_day(t, to_date):
    """The settlement day a time belongs to: 12:00 UTC the day before (not included) to 12:00 UTC. The last day of the
    period takes the rest of that day too."""
    d = datetime.fromtimestamp(t, timezone.utc) + timedelta(hours=12, seconds=-1)
    return min(d.strftime("%Y-%m-%d"), to_date)


def _patterns(trades, to_date):
    """(closed trades with the fields the report counts, open ones) of Price Action patterns, sized later."""
    closed, running = [], []
    for t in trades:
        t = {**t, "underlying": ptbt.coin(t["symbol"]), "pnl": t["r"], "reason": t["exit_reason"],
             "entry_day": pot_day(t["T"], to_date), "day": pot_day(t["exit_T"], to_date)}
        (running if ptbt.is_open(t) else closed).append(t)
    return closed, running


def _size_patterns(trades, start, risk_pct):
    """Each trade's sized_from, compounding on the trades that ended by its entry (its own backtest's sizing)."""
    bal, waiting = float(start), []
    for t in trades:                      # in entry order
        waiting.sort(key=lambda x: x[0])
        while waiting and waiting[0][0] <= t["T"]:
            bal += waiting.pop(0)[1]
        t["sized_from"] = max(bal, 0.0)
        if not ptbt.is_open(t):
            waiting.append((t["exit_T"], t["sized_from"] * risk_pct / 100 * t["r"]))


def _legs(t):
    """[(option, side)] of an option trade: option = (coin, expiry day, call / put, strike), side long / short."""
    fills = t.get("fills") or []
    if isinstance(fills, str):
        fills = ast.literal_eval(fills)
    return [((t["underlying"], t["day"], "call" if "call" in f["leg"] else "put", float(f["strike"])),
             "short" if "short" in f["leg"] else "long") for f in fills]


def live_day(by_k, fits):
    """({strategy: its trades}, skips) of one expiry day with all strategies live: by_k = {strategy: the day's trades},
    fits(k, t) = whether t is worth one contract or more (a trade too small to open holds nothing). A day's trades
    only hold options that expire that day, so each day stands on its own."""
    def until(t):
        return "9999" if bt.is_open(t) or not t.get("exit_time") else t["exit_time"]

    def holder(k, t):
        """The strategy whose open trade keeps t from being opened, or None."""
        for option, side in _legs(t):
            for h in held.get(option, []):
                if h["until"] > t["entry_time"] and not (
                        k in SHARING and h["k"] in SHARING
                        and {SHARING[k], SHARING[h["k"]]} <= set(ot.SHARED_SOURCES) and h["side"] == side):
                    return h["k"]
        return None

    def hold(k, i, t):
        for option, side in _legs(t):
            h = {"until": until(t), "side": side, "k": k}
            held.setdefault(option, []).append(h)
            mine.setdefault((k, i), []).append(h)

    def unroll(k, i):
        """The new spread of a roll is not opened: the first one (the trade before it) stays as it was."""
        gone.add((k, i))
        by_k[k][i - 1] = by_k[k][i - 1]["held"]
        for h in mine.get((k, i - 1), []):
            h["until"] = until(by_k[k][i - 1])

    by_k = {k: list(v) for k, v in by_k.items()}
    held, mine, gone, idle, skips = {}, {}, set(), set(), []
    order = sorted((t["entry_time"], LIVE_ORDER.index(k), i, k)
                   for k, v in by_k.items() if k in LIVE_ORDER for i, t in enumerate(v))
    for _, _, i, k in order:
        t = by_k[k][i]
        rolled = t.get("roll") == "in"
        if rolled and (k, i - 1) in gone:
            gone.add((k, i))
            continue
        if rolled and (k, i - 1) in idle:
            continue
        if not fits(k, t):                     # its sizing skips it
            if rolled:
                unroll(k, i)
            else:
                idle.add((k, i))
            continue
        by = holder(k, t)
        if by is None:
            hold(k, i, t)
            continue
        why = f"All live: {'another' if by == k else 'a'} {TITLES[by]} trade already held one of its options."
        if rolled:
            unroll(k, i)
            why = f"Not rolled, the first spread was kept. {why}"
        else:
            gone.add((k, i))
        hour = t.get("entry_hour")
        skips.append({"day": t["day"], "underlying": t["underlying"], "strategy": k, "blocked": by, "reason": why,
                      **({"rule": t["rule"], "side": t["side"], **({"slot": t["slot"]} if t.get("slot") else {})}
                         if k in SPREADS else {"entry_hour": int(t["entry_time"][11:13]) if hour is None else hour})})
    left = {k: [t for i, t in enumerate(v) if (k, i) not in gone] for k, v in by_k.items()}
    return {k: v for k, v in left.items() if v}, skips


def _pattern_row(t, s, start_eq):
    risk = t["sized_from"] * s["risk_pct"] / 100
    return {**ptbt.trade_row(t, risk, s["extra_cost_r"], t["sized_from"]), "day": t["day"], "strategy": "pp",
            "max_loss_usd": risk, "equity_before": start_eq, "balance_after": None}


def strategy_from(key, from_date):
    """First day a strategy can be tested from (Gold: when its options began)."""
    if key in SPREADS:
        return max(from_date, tsbt.MIN_DATE)
    return max(from_date, GOLD_FROM) if key == "gc" else from_date


def run_backtest(from_date, to_date, parts, start_capital=1000.0, progress=None, upto_now=False, shared=False,
                 all_live=False):
    """from/to: 'YYYY-MM-DD' (inclusive). parts: {key: {"settings": {...}, "share_pct": 1-100}} for the
    strategies to run (keys ORDER; settings as each strategy's own backtest takes them, with lots_cap).
    progress(key, done, total). Returns the report (daily_premium_bt._report format plus the per-strategy
    parts: strategies, together, months[].by (trades, wins, pnl after fees, fees), equity_curve[].cum / .day_pnl,
    trades[].strategy). upto_now: a to_date of today runs up to now (see the module's notes).
    shared: one pot all of them size from, share_pct % of it each; all_live: without the trades that can't be opened
    when all of them trade live (see the module's notes)."""
    asof = bt.asof_for(to_date) if upto_now else None
    keys = [k for k in ORDER if k in parts]
    sel, notes = {}, []
    for k in keys:
        f = strategy_from(k, from_date)
        if f > to_date:
            notes.append(f"{TITLES[k]}: no option history in this period (it starts on {GOLD_FROM}).")
            continue
        cb = (lambda done, total, k=k: progress(k, done, total)) if progress else None
        share = float(parts[k].get("share_pct") or 100) / 100
        trades, skips, shown, sizing, coins, to_day = _select(k, f, to_date, parts[k].get("settings") or {}, cb, asof,
                                                              float(start_capital) * share, shared or all_live)
        running = []
        if k == "pp":
            if not shared:
                _size_patterns(trades, float(start_capital) * share, shown["risk_pct"])
            trades, running = _patterns(trades, to_date)
        elif k not in SPREADS:
            trades = bt.drop_calm(trades, sizing, skips)
        sel[k] = {"trades": trades, "skips": skips, "shown": shown, "sizing": sizing, "coins": coins,
                  "from": f, "to": to_day, "share": share, "running": running}
        if f != from_date:
            notes.append(f"{TITLES[k]}: tested from {f} (its options began then).")
    last = max((p["to"] for p in sel.values()), default=to_date)

    equity = float(start_capital)
    peak, max_dd = equity, 0.0
    cum = {k: 0.0 for k in sel}
    curve = [{"time": from_date + "T00:00:00+00:00", "day": from_date, "equity": round(equity, 2),
              "cum": dict(cum), "day_pnl": {k: 0.0 for k in sel}}]
    by_day = {}
    for k, p in sel.items():
        for t in p["trades"]:
            by_day.setdefault(t["day"], {}).setdefault(k, []).append(t)
    out, month, days, open_rows = [], {}, [], []
    pot = {}                                              # {day: the pot at its start}
    entries = {t["entry_day"] for t in sel["pp"]["running"] + sel["pp"]["trades"]} if shared and "pp" in sel else set()
    most_risk = 0.0                                       # shared: most the trades settling on one day could lose, % of the pot
    # 2x after 3 losses, as each strategy's own backtest (daily_premium_bt._report); not Twin / Ladder spreads (no setting)
    streaks = {k: loss_double.Streaks() for k, p in sel.items()
               if k not in SPREADS and p["sizing"].get("double_after_losses")}

    def part_eq(k, start_eq):
        """A strategy's part of the pot now: its own results; one shared pot: its size of all of it."""
        p = sel[k]
        return max(start_eq * p["share"] if shared else float(start_capital) * p["share"] + cum[k], 0.0)

    def size_base(k, day_eq):
        return float(start_capital) * sel[k]["share"] if sel[k]["sizing"].get("size_from_start") else day_eq

    def fits(k, t):
        s, day_eq = sel[k]["sizing"], part_eq(k, equity)
        if k in SPREADS:
            return tsbt.lots_for(lsbt.rule_view(s, t["rule"]) if k == "ls" else s, t["underlying"], t["max_loss"],
                                 day_eq) >= 1
        one = bt.size_day([t], s, day_eq, size_base(k, day_eq))[0]
        return bool(one) and one[0][2] >= 1

    for day in sorted(entries | set(by_day)):
        start_eq = pot[day] = equity
        if all_live and day in by_day:
            by_day[day], refused = live_day(by_day[day], fits)
            for x in refused:
                sel[x["strategy"]]["skips"].append(x)
        if day not in by_day:                             # only entries of trades that last longer
            continue
        rows, day_k, fees_k, counted = [], {}, {}, {}
        for k in keys:
            if k not in by_day[day]:
                continue
            p = sel[k]
            day_eq = part_eq(k, start_eq)
            base = size_base(k, day_eq)
            if k == "pp":
                pnl_k = fee_k = 0.0
                for t in by_day[day][k]:
                    if shared:                            # from the pot at the start of the day it entered on
                        t["sized_from"] = max(pot[t["entry_day"]] * p["share"], 0.0)
                    row = _pattern_row(t, p["shown"], start_eq)
                    pnl_k += row["pnl_usd"]
                    fee_k += row["fees_usd"]
                    rows.append(row)
                day_k[k], fees_k[k], counted[k] = pnl_k, fee_k, by_day[day][k]
                continue
            if k in SPREADS:      # sized by its own backtest from its part (sized_from)
                base = None
                if shared or all_live:
                    by_day[day][k] = tsbt.size_trades(by_day[day][k], p["sizing"], day_eq, p["skips"],
                                                      lsbt.rule_view if k == "ls" else None)
                sized = [(t, bt.CONTRACT_VALUE[t["underlying"]], t["lots"],
                          t["max_loss"] * bt.CONTRACT_VALUE[t["underlying"]]) for t in by_day[day][k]]
                counted[k] = list(by_day[day][k])
            else:
                todays = streaks[k].mark(by_day[day][k]) if k in streaks else by_day[day][k]
                sized, counted[k] = bt.size_day(todays, p["sizing"], day_eq, base, p["skips"])
                if k in streaks:
                    for t, _, lots, _ in sized:
                        if lots >= 1 and not bt.is_open(t):
                            streaks[k].take(t, loss_double.bt_lost(t))
            if not sized:                                 # all too small for one contract
                continue
            if any(bt.is_open(x[0]) for x in sized):      # still running (up to now): listed apart, not counted
                for t, cv, lots, per_lot_loss in sized:
                    if bt.is_open(t):
                        open_rows.append({**bt.open_row(t, cv, lots, per_lot_loss, start_eq),
                                          "strategy": k, "sized_from": _sized_from(k, p, t, base)})
                counted[k] = [c for c, x in zip(counted[k], sized) if not bt.is_open(x[0])]   # lined up (size_day)
                sized = [x for x in sized if not bt.is_open(x[0])]
                if not sized:
                    continue
            pnl_k = fee_k = 0.0
            for t, cv, lots, per_lot_loss in sized:
                row = bt.sized_row(t, cv, lots, per_lot_loss, start_eq, 0.0)
                row.update(strategy=k, sized_from=_sized_from(k, p, t, base))
                pnl_k += row["pnl_usd"]
                fee_k += row.get("fees_usd", 0)
                rows.append(row)
            day_k[k], fees_k[k] = pnl_k, fee_k
        if not rows and all(bt.is_open(t) for tk in by_day[day].values() for t in tk):
            continue                                      # only open trades: nothing settled on this day yet
        rows.sort(key=lambda r: (r.get("exit_time") or day, ORDER.index(r["strategy"])))
        if start_eq > 0:
            most_risk = max(most_risk, sum(r["max_loss_usd"] for r in rows) / start_eq)
        bal = start_eq
        for row in rows:
            bal += row["pnl_usd"]
            row["balance_after"] = bal
        out.extend(rows)
        day_pnl = sum(day_k.values())
        equity += day_pnl
        for k, v in day_k.items():
            cum[k] += v
        peak = max(peak, equity)
        max_dd = max(max_dd, (peak - equity) / peak if peak > 0 else 0)
        curve.append({"time": day + "T12:00:00+00:00", "day": day, "equity": round(equity, 2),
                      "cum": {k: round(v, 2) for k, v in cum.items()},
                      "day_pnl": {k: round(day_k.get(k, 0.0), 2) for k in sel}})
        if day_k:
            days.append({"day": day, "start": start_eq, "pnl": day_pnl, "by": day_k})
        m = month.setdefault(day[:7], {"month": day[:7], "start": start_eq, "trades": 0, "wins": 0, "pnl": 0.0,
                                       "by": {}})
        for k, tk in counted.items():                     # counted as each strategy's own backtest counts them
            if not tk:
                continue
            b = m["by"].setdefault(k, {"trades": 0, "wins": 0, "pnl": 0.0, "fees": 0.0})
            b["trades"] += len(tk)
            b["wins"] += sum(1 for t in tk if t["pnl"] > 0)
            b["pnl"] += day_k.get(k, 0.0)
            b["fees"] += fees_k.get(k, 0.0)
        m["trades"] += sum(len(tk) for tk in counted.values())
        m["wins"] += sum(1 for tk in counted.values() for t in tk if t["pnl"] > 0)
        m["pnl"] += day_pnl
        m["end"] = equity

    for t in (sel["pp"]["running"] if "pp" in sel else []):
        if shared:
            t["sized_from"] = max(pot[t["entry_day"]] * sel["pp"]["share"], 0.0)
        open_rows.append({**_pattern_row(t, sel["pp"]["shown"], None), "win": None})

    months = bt.month_rows(month, out)
    for row in months:
        row["by"] = {k: {"trades": b["trades"], "wins": b["wins"], "pnl": round(b["pnl"], 2), "fees": round(b["fees"], 2)}
                     for k, b in month[row["month"]]["by"].items()}
    skips = [{**s, "strategy": k} for k, p in sel.items() for s in p["skips"]]
    skips.sort(key=lambda s: (s["day"], ORDER.index(s["strategy"])))
    summary = bt.summarize(out, months, len(skips), start_capital, equity, max_dd, from_date, last)
    summary["stop_loss_exits"] = sum(1 for t in out if t["reason"] in STOPS)
    if "pp" in sel:
        summary["take_profit_exits"] = sum(1 for t in out if t["reason"] in PROFITS)
    if shared:
        summary["most_risk_pct"] = round(100 * most_risk, 1)
    summary.update(_day_stats(days))
    summary["profit_factor_usd"] = _profit_factor_usd(out)
    if asof is not None:
        bt.open_summary(summary, open_rows, asof)
    elif open_rows:                                       # pp trades still running at the end of the period
        summary.update(open_trades=len(open_rows), open_pnl=round(sum(t["pnl_usd"] for t in open_rows), 2))
    unders = sorted({u for p in sel.values() for u in p["coins"]})
    strategies = {k: _strategy(k, p, out, days, start_capital) for k, p in sel.items()}
    if asof is not None or open_rows:
        for k, v in strategies.items():
            mine = [t for t in open_rows if t["strategy"] == k]
            v.update(open_trades=len(mine), open_pnl=round(sum(t["pnl_usd"] for t in mine), 2))
    return {"summary": summary,
            "pot": "shared" if shared else "split",
            "all_live": all_live,
            "strategies": strategies,
            "together": _together(days, list(sel)),
            "settings": {k: p["shown"] for k, p in sel.items()},
            "shares": {k: round(100 * p["share"], 2) for k, p in sel.items()},
            "notes": notes, "by_underlying": bt.by_underlying(out, unders), "months": months,
            "equity_curve": curve, "trades": [bt._round(t) for t in out], "skipped": skips,
            "open_trades": [bt._round(t) for t in sorted(open_rows, key=lambda r: (r["entry_time"], ORDER.index(r["strategy"])))]}


def _day_stats(days):
    worst = min(days, key=lambda d: d["pnl"], default=None)
    best = max(days, key=lambda d: d["pnl"], default=None)
    return {"days_traded": len(days), "losing_days": sum(1 for d in days if d["pnl"] < 0),
            "worst_day": worst["day"] if worst else None,
            "worst_day_usd": round(worst["pnl"], 2) if worst else None,
            "worst_day_pct": round(100 * worst["pnl"] / worst["start"], 2) if worst and worst["start"] > 0 else None,
            "best_day": best["day"] if best else None,
            "best_day_usd": round(best["pnl"], 2) if best else None}


def _profit_factor_usd(rows):
    """Profit factor in dollars: what the winning trades made over what the losing trades lost, after costs.
    profit_factor (as each strategy's own backtest gives it) is in R, a trade's result per unit it risked, so
    it does not change with the trade sizes; this one does, and is the one that adds up across strategies."""
    won = sum(t["pnl_usd"] for t in rows if t["pnl_usd"] > 0)
    lost = -sum(t["pnl_usd"] for t in rows if t["pnl_usd"] < 0)
    return round(won / lost, 2) if lost else None


def _strategy(k, p, out, days, start_capital):
    """One strategy's part of the combined result."""
    rows = [t for t in out if t["strategy"] == k]
    r = np.array([t["r"] for t in rows]) if rows else np.array([])
    gains, losses = (r[r > 0].sum(), -r[r < 0].sum()) if len(r) else (0, 0)
    mine = [d for d in days if k in d["by"]]
    run, top, dd = 0.0, 0.0, 0.0
    for d in days:
        run += d["by"].get(k, 0.0)
        top = max(top, run)
        dd = max(dd, top - run)
    pnl = sum(t["pnl_usd"] for t in rows)
    return {"title": TITLES[k], "share_pct": round(100 * p["share"], 2), "from_date": p["from"], "to_date": p["to"],
            "coins": p["coins"], "trades": len(rows), "wins": int((r > 0).sum()) if len(r) else 0,
            "win_rate": round(100 * float((r > 0).mean()), 1) if len(r) else None,
            "profit_factor": round(float(gains / losses), 2) if losses else None,
            "profit_factor_usd": _profit_factor_usd(rows),
            "pnl": round(pnl, 2), "pnl_pct_of_start": round(100 * pnl / start_capital, 2) if start_capital else None,
            "fees": round(sum(t.get("fees_usd", 0) for t in rows), 2),
            "spread_cost": round(sum(t.get("spread_usd", 0) for t in rows), 2),
            "take_profit_exits": sum(1 for t in rows if t["reason"] in PROFITS),
            "profit_lock_exits": sum(1 for t in rows if t["reason"] == "PROFIT_LOCK"),
            "stop_loss_exits": sum(1 for t in rows if t["reason"] in STOPS),
            "default_stop_exits": sum(1 for t in rows if t["reason"] == "DEFAULT_STOP"),
            "expiry_exits": sum(1 for t in rows if t["reason"] == "EXPIRY"),
            "skipped": len(p["skips"]), "blocked": sum(1 for x in p["skips"] if x.get("blocked")), "days": len(mine),
            "losing_days": sum(1 for d in mine if d["by"][k] < 0),
            "worst_day_usd": round(min(d["by"][k] for d in mine), 2) if mine else None,
            "best_trade_usd": round(max(t["pnl_usd"] for t in rows), 2) if rows else None,
            "worst_trade_usd": round(min(t["pnl_usd"] for t in rows), 2) if rows else None,
            "max_drawdown_usd": round(dd, 2),
            "by_underlying": bt.by_underlying(rows, p["coins"]),
            **(loss_double.summary(rows) if p["sizing"].get("double_after_losses") else {})}


def _together(days, keys):
    """How the strategies' days line up: days two or more traded and all of them lost, and per pair
    the days both traded, both lost, and the correlation of their day results (% of the pot)."""
    multi = [d for d in days if len(d["by"]) >= 2]
    pairs = []
    for i, a in enumerate(keys):
        for b in keys[i + 1:]:
            both = [d for d in days if a in d["by"] and b in d["by"]]
            corr = None
            if len(both) >= 5:
                xa = np.array([d["by"][a] / d["start"] for d in both if d["start"] > 0])
                xb = np.array([d["by"][b] / d["start"] for d in both if d["start"] > 0])
                if len(xa) >= 5 and xa.std() > 0 and xb.std() > 0:
                    corr = round(float(np.corrcoef(xa, xb)[0, 1]), 2)
            pairs.append({"a": a, "b": b, "days_both": len(both),
                          "both_lost": sum(1 for d in both if d["by"][a] < 0 and d["by"][b] < 0),
                          "correlation": corr})
    return {"days_two_or_more": len(multi),
            "days_all_lost": sum(1 for d in multi if all(v < 0 for v in d["by"].values())),
            "pairs": pairs}
