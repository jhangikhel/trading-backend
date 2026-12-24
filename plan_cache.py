"""
Per-bar analysis cache for backtests
====================================
Nearly all backtest time goes into building, for every closed 1H bar, the
prepared candle (swings, EMAs, RSI, volume MA) and the strategy's plan from
the 300-bar windows ending there. That work depends ONLY on those closed
candles and on the strategy's code/settings - so it is computed once and
stored, and every later run (other periods, other reports, the portfolio
backtest) reuses it. Results are identical by construction:

  key   = hash of the exact 1H window (OHLCV of the 300 bars ending at the bar)
          + the exact confirmed 4H window used for the plan
  scope = fingerprint of the strategy (class, label/settings) and of the
          source of every module that shapes a plan (strategy_core, smc,
          strategy_pa, analyze, trade_rules) - a code change starts a fresh cache

Stored as gzip pickles per (strategy fingerprint, symbol, month) under
trading_data/plan_cache/. Written only by this app (atomic replace). Set
PLAN_CACHE=0 to disable.
"""
import glob
import gzip
import hashlib
import os
import pickle
import shutil
import time
from functools import lru_cache

import numpy as np
import pandas as pd

import db

CACHE_DIR = os.path.join(db.TRADING_DATA_DIR, "plan_cache")
SOURCES = ("strategy_core.py", "smc.py", "strategy_pa.py", "strategy_bu.py", "analyze.py", "trade_rules.py", "plan_cache.py")
OHLCV = ["open", "high", "low", "close", "volume"]
KEEP_DAYS = 30            # caches of old code / settings untouched this long are deleted


def enabled():
    return os.environ.get("PLAN_CACHE", "1") != "0"


@lru_cache(maxsize=1)
def _source_hash():
    h = hashlib.blake2b(digest_size=12)
    base = os.path.dirname(os.path.abspath(__file__))
    for name in SOURCES:
        with open(os.path.join(base, name), "rb") as f:
            h.update(f.read())
    return h.hexdigest()


def _stable(v):
    """Sets print in a per-process random order - sort them so every process
    computes the same fingerprint."""
    if isinstance(v, (set, frozenset)):
        return sorted(map(str, v))
    if isinstance(v, (list, tuple)):
        return [_stable(x) for x in v]
    return v


def fingerprint(strategy):
    # entry_tf (1H vs 15m entry candles) doesn't change a plan - share the cache
    settings = {k: _stable(v) for k, v in sorted(vars(strategy).items())
                if not k.startswith("_") and k != "entry_tf"}
    inner = vars(strategy).get("_inner")          # research wrappers: include the wrapped strategy
    if inner is not None:
        settings["_inner"] = fingerprint(inner)
    raw = f"{type(strategy).__module__}.{type(strategy).__name__}|{getattr(strategy, 'label', '')}|{settings!r}"
    return f"{getattr(strategy, 'name', 'strategy')}-{hashlib.blake2b(raw.encode(), digest_size=8).hexdigest()}-{_source_hash()}"


class Store:
    """Month shards of {window key: (bar dict, plan)} for one strategy x symbol."""

    def __init__(self, strategy, symbol, timeframe="1h"):
        # one folder per timeframe pair (1h keeps the old path, so its cache stays valid)
        self.dir = os.path.join(CACHE_DIR, fingerprint(strategy), symbol if timeframe == "1h" else f"{symbol}_{timeframe}")
        self.shards, self.dirty = {}, set()

    def _path(self, month):
        return os.path.join(self.dir, f"{month}.pkl.gz")

    def _shard(self, month):
        if month not in self.shards:
            data = {}
            p = self._path(month)
            if os.path.exists(p):
                try:
                    with gzip.open(p, "rb") as f:
                        data = pickle.load(f)
                except Exception:
                    data = {}          # corrupt / partial file: rebuild it
            self.shards[month] = data
        return self.shards[month]

    def get(self, month, key):
        return self._shard(month).get(key)

    def put(self, month, key, value):
        self._shard(month)[key] = value
        self.dirty.add(month)

    def save(self):
        if not self.dirty:
            return
        os.makedirs(self.dir, exist_ok=True)
        for month in self.dirty:
            p = self._path(month)
            # merge with what another process may have written meanwhile
            current = {}
            if os.path.exists(p):
                try:
                    with gzip.open(p, "rb") as f:
                        current = pickle.load(f)
                except Exception:
                    current = {}
            current.update(self.shards[month])
            tmp = f"{p}.{os.getpid()}.tmp"
            with gzip.open(tmp, "wb", compresslevel=3) as f:
                pickle.dump(current, f, protocol=pickle.HIGHEST_PROTOCOL)
            os.replace(tmp, p)
        self.dirty.clear()


class WindowKeys:
    """Exact-data keys for the windows ending at each 1H bar (same windows as
    strategy_core._Windows / plan_at: 300 closed 1H bars, confirmed 4H tail)."""

    def __init__(self, df_1h, df_4h, h1_window, h4_window, htf_len=pd.Timedelta(hours=4)):
        self.a1 = np.ascontiguousarray(df_1h[OHLCV].to_numpy(float))
        self.a4 = np.ascontiguousarray(df_4h[OHLCV].to_numpy(float))
        t4 = pd.to_datetime(df_4h["datetime"], utc=True)
        self.close4 = (t4 + htf_len).to_numpy(dtype="datetime64[ns]")
        self.t1 = pd.to_datetime(df_1h["datetime"], utc=True).to_numpy(dtype="datetime64[ns]")
        self.h1w, self.h4w = h1_window, h4_window

    def key(self, i):
        n4 = int(np.searchsorted(self.close4, self.t1[i], side="right"))   # 4H bars closed by bar i's open
        h = hashlib.blake2b(digest_size=16)
        h.update(self.a1[max(0, i - self.h1w + 1):i + 1].tobytes())
        h.update(self.a4[max(0, n4 - self.h4w):n4].tobytes())
        h.update(str(i - max(0, i - self.h1w + 1)).encode())
        return h.digest()

    def month(self, i):
        return str(self.t1[i])[:7]


def prune():
    """Deletes cache folders (old code / settings) unused for KEEP_DAYS."""
    cutoff = time.time() - KEEP_DAYS * 86400
    for d in glob.glob(os.path.join(CACHE_DIR, "*")):
        try:
            newest = max((os.path.getmtime(p) for p in glob.glob(os.path.join(d, "*", "*"))), default=0)
            if newest < cutoff:
                shutil.rmtree(d, ignore_errors=True)
        except OSError:
            pass
