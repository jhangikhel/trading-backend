"""
Gold condor - the iron condor / iron butterfly section for Gold only (XAUT options on
Delta Exchange), paper or live (Strategy control; live = real orders, live_options.py).

Same engine and rules as the BTC/ETH Iron condor (iron_condor_paper.CondorSection;
backtest iron_condor_bt.run_backtest(..., section=SECTION)), with its own settings,
trades (gc_settings, gc_trades), decision log (GOLD_CONDOR_*) and defaults.

Gold's options are different from BTC/ETH's:
  * they settle at 16:00 UTC (21:30 IST), not 12:00 UTC;
  * one-day expected move ~$45-70 on a $10 strike grid ($20 further out), and only
    strikes about -$80..+$120 around the price are listed, so wings wider than about
    1.25 x the move are often missing;
  * listed for every day except (mostly) Sunday; Monday's option often shows up
    only on Monday;
  * the market behind XAUT is shut from Friday ~21:00 UTC to Sunday ~22:00 UTC.

Defaults (rules version 1) - research/gold_condor.py on Delta's Gold option history,
expiries 25 Jul - 21 Dec 2026 (150 days, the whole history; options began 24 Jul):
  * entry 17:00 UTC (22:30 IST) on the option that settles 21:30 IST the next day.
    17, 19 and 21 UTC were all good; daytime same-day entries lost or barely broke even.
  * iron butterfly, wings 1.25 x the expected move, held to expiry, no adjustment.
  * skip weekday options priced below 1.2 x the last 3 days' move (min_iv_rv) - but not
    Saturday's (iv_off_weekdays [5]): with the market shut, Saturday's option prices a
    small move and looks "cheap" against the weekdays, yet those were the best days
    (22 trades, 86% won).
  Result in R (one R = a trade's max loss): every day +3.0R, drawdown 5.0R; with the
  rule above 57 trades, +12.7R, drawdown 1.2R, +6.6R in Jul-Oct and +6.1R in Oct-Dec.
  The level is not knife-edge (1.15-1.25 all give +11.8..+12.7R) but below 1.1 the edge
  is gone. Picked from ~11 hours x 40 structures x several filters on five months, so
  expect live results well below the test. No losing-streak pause (it cost return here);
  Wednesday options were weak in every variant (skip_weekdays [2] is available) but
  that is ~20 days, left off.
  IV sizing (iv_rank_below / iv_rv24_above, on for BTC/ETH) is OFF here: on Gold the
  trades it would halve made money (IV rank below 0.2: 16 trades, +3.0R - 15 of them
  Saturdays, whose IV always ranks low with the market shut; IV above 1.4 x the 24-hour
  volatility: 4 trades, +0.5R). With it on: return 85% -> 71%, drawdown 6.3% -> 5.1%.
Size: max loss per trade 5% of the strategy capital ($400 cap), like BTC/ETH. One
contract is 0.001 oz, so a butterfly risks only ~$0.04 per contract and a trade needs
hundreds of them: Gold's contracts are capped by its own max_lots (1000) only, not by
the Risk management 'max option contracts' (10 by default, sized for BTC/ETH contracts),
which would cut every Gold trade to ~$0.40 of risk (+0.5% instead of +85% in the test).
Live trades too: Gold condor's real orders are capped by its max_lots, not by 'max option
contracts' (options_trading.contracts_cap); the size is still risk_pct of the capital and max_loss_usd.
"""
import iron_condor_paper as icp
from db import gc_settings, gc_trades

COINS = ("XAUT",)
EXPIRY_HOUR = 16
ENTRY_HOURS = tuple(range(0, 15)) + tuple(range(17, 24))   # UTC; 17-23 take the next day's option
RULES_VERSION = 3
RULE_CHANGES = {2: ("double_after_losses",),   # version 2 only switched 2x after 3 losses on, version 3 only switched it
                3: ("double_after_losses",)}   # off again (never 3 losses in a row in the test): saved settings keep the rest
DEFAULTS = {"enabled": False, "coins": ["XAUT"], "structure": "fly", "entry_hour_utc": 17,
            "k": 0.5, "w": 1.25, "adjust": "none", "trigger": 0.25, "tp": None, "sl": None,
            "min_iv_rv": 1.2, "max_iv_rv": None, "max_pre_move": None, "pause_days": None,
            "min_quiet_range": None, "quiet_hours": 12,
            "iv_rank_below": None, "iv_rv24_above": None, "iv_size": 0.5,
            "skip_weekdays": [], "iv_off_weekdays": [5],
            "risk_pct": 5.0, "max_loss_usd": 400.0, "capital_pct": 20.0, "account_usd": 1000.0, "max_lots": 1000,
            "double_after_losses": False,   # 2x after 3 losses (loss_double.py): off by default (rules version 3)
            "rules_version": RULES_VERSION}
KEEP_ON_UPGRADE = icp.KEEP_ON_UPGRADE

SECTION = icp.CondorSection("gold_condor", "Gold condor", COINS, EXPIRY_HOUR, ENTRY_HOURS, DEFAULTS, icp.LIMITS,
                            KEEP_ON_UPGRADE, gc_settings, gc_trades, own_lots_cap=True, rule_changes=RULE_CHANGES)
monitor_pass = SECTION.monitor_pass        # api.py adds it to the price-monitor loop
