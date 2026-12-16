"""Stage 1: which 1H conditions predict the next hours? Forward return in ATR
(entry at next bar open), per feature quintile (edges fixed on tune data),
for tune and verify separately and per symbol."""
import os, sys
import numpy as np, pandas as pd
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from intraday_study import load, rsi, atr, adx, SPLIT

SYMS = os.environ.get("SYMS", "BTCUSD,ETHUSD,SOLUSD,XAUTUSD,SLVONUSD").split(",")
SUFFIX = os.environ.get("SUFFIX", "")
TF = os.environ.get("TF", "1h")


def frame(sym):
    m15 = pd.read_csv(os.path.join(os.path.dirname(__file__), "..", "data_backtest", "intraday", f"{sym}_15m{SUFFIX}.csv"))
    m15.index = pd.to_datetime(m15.time, unit="s", utc=True)
    m15 = m15[["open", "high", "low", "close", "volume"]].astype(float)
    b = m15.resample(TF).agg({"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"}).dropna()
    b = b.iloc[:-1]
    c = b.close; a = atr(b)
    f = pd.DataFrame(index=b.index)
    f["rsi2"] = rsi(c, 2); f["rsi14"] = rsi(c, 14)
    f["bbz"] = (c - c.rolling(20).mean()) / c.rolling(20).std()
    for n in (1, 4, 12, 24):
        f[f"ret{n}"] = (c - c.shift(n)) / a
    e50 = c.ewm(span=50).mean(); e200 = c.ewm(span=200).mean()
    f["d50"] = (c - e50) / a; f["d200"] = (c - e200) / a; f["slope50"] = e50.diff(5) / a
    f["adx"] = adx(b)
    f["atrpct"] = (a / c).rolling(24 * 30).rank(pct=True)
    f["volz"] = (b.volume - b.volume.rolling(48).mean()) / b.volume.rolling(48).std()
    f["hour"] = b.index.hour; f["dow"] = b.index.dayofweek
    day = b.index.floor("D")
    dopen = b.open.groupby(day).transform("first")
    f["from_dopen"] = (c - dopen) / a
    dh = b.high.groupby(day).cummax(); dl = b.low.groupby(day).cummin()
    f["day_pos"] = (c - dl) / (dh - dl).replace(0, np.nan)
    ph = b.high.groupby(day).max().shift(1).reindex(day).values; pl = b.low.groupby(day).min().shift(1).reindex(day).values
    f["vs_pdh"] = (c - ph) / a; f["vs_pdl"] = (c - pl) / a
    f["body"] = (c - b.open) / a
    f["wick_up"] = (b.high - np.maximum(c, b.open)) / a; f["wick_dn"] = (np.minimum(c, b.open) - b.low) / a
    # 4H trend from closed 4H bars
    h4 = b.resample("4h").agg({"close": "last"}).dropna()
    h4e = h4.close.ewm(span=50).mean(); h4s = (h4e.diff(3) / h4.close)
    h4s.index = h4s.index + pd.Timedelta("4h")
    f["h4slope"] = h4s.reindex(b.index + pd.Timedelta(TF), method="ffill").values
    # forward returns from next open, in ATR
    nxt = b.open.shift(-1)
    for n in (1, 2, 4, 8):
        f[f"fwd{n}"] = (c.shift(-n) - nxt) / a
    f["sym"] = sym
    return f.dropna()


if __name__ == "__main__":
    F = pd.concat([frame(s) for s in SYMS])
    feats = [k for k in F.columns if not k.startswith("fwd") and k != "sym"]
    F["per"] = np.where(F.index < SPLIT, 0, 1)
    for n in (1, 2, 4, 8):  # remove each symbol's average drift per period
        F[f"fwd{n}"] = F[f"fwd{n}"] - F.groupby(["sym", "per"])[f"fwd{n}"].transform("mean")
    feats = [k for k in feats if k != "per"]
    tune = F[F.index < SPLIT]; ver = F[F.index >= SPLIT]
    out = []
    for k in feats:
        if k in ("hour", "dow"):
            edges = None
            qt, qv = tune[k], ver[k]
        else:
            edges = np.unique(np.nanquantile(tune[k], [0, .1, .3, .5, .7, .9, 1]))
            edges[0], edges[-1] = -np.inf, np.inf
            qt, qv = pd.cut(tune[k], edges, labels=False), pd.cut(ver[k], edges, labels=False)
        for b in sorted(qt.dropna().unique()):
            mt, mv = tune[qt == b], ver[qv == b]
            if len(mt) < 200 or len(mv) < 80: continue
            for n in (2, 4, 8):
                ft, fv = mt[f"fwd{n}"], mv[f"fwd{n}"]
                tt = ft.mean() / (ft.std() / np.sqrt(len(ft)))
                # consistency: same sign on how many symbols (tune)
                ss = mt.groupby("sym")[f"fwd{n}"].mean()
                out.append(dict(feat=k, bin=b, h=n, n_t=len(ft), m_t=round(ft.mean(), 3), t_t=round(tt, 1),
                                m_v=round(fv.mean(), 3), n_v=len(fv), sym_agree=int((np.sign(ss) == np.sign(ft.mean())).sum())))
    df = pd.DataFrame(out)
    df["both"] = np.sign(df.m_t) == np.sign(df.m_v)
    df["score"] = np.minimum(df.m_t.abs(), df.m_v.abs()) * df.both
    pd.set_option("display.width", 200); pd.set_option("display.max_rows", 100)
    print(df.sort_values("score", ascending=False).head(50).to_string())
