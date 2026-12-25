"""实时信号排名 - every A-share scored for buy-side and sell-side signals: live during the session (every 10
minutes), fixed after the close, and each session's closing top picks measured against the market afterwards.

The scores are rule points, not a model or a forecast - out of 100, every part shown on the page:

    Buy side                                        Sell side
    趋势 30  above MA20 10 · MA5 above MA20 5 ·      below MA20 10 · MA5 below MA20 5 · MA20 falling 5 ·
             MA20 rising 5 · above MA60 5 ·          below MA60 5 · under the 20-session low 5
             within 3% of the 20-session high 5
    资金 30  today's main-fund net inflow as a       today's net outflow share, ranked, up to 20 ·
             share of turnover, ranked, up to 20 ·   3-day main-fund net outflow 10
             3-day main-fund net inflow 10
    量能 20  量比 (volume against the last 5         only when down today: 量比 1 -> 0 ... 2.5 or more -> 20
             sessions at this time of day): 1 -> 0   (falling on heavy volume)
             ... 2.5 or more -> 20; halved above 6
    位置 20  up today but below 7% 10 ·              down today: 2 points per 1%, up to 10 ·
             20-session change below 25% 10          5-session fall: 1 point per 1%, up to 10

"Main funds" are East Money's large + extra-large orders (f62 today, f184 its share of turnover, f267 over 3
sessions) - the same definition as the other screens. It is fetched for the FLOW_TOP highest-scoring stocks on each
side before money flow (the only ones that can reach the top), so a run asks for ~8 batches. A stock at its
limit-up can't be bought and one at its limit-down can't be sold: both are flagged.

The benchmark (track_record): every session's closing top 10 on each side, bought at that close and sold at the
next close (and 5 sessions later), against the equal-weight market over the same days - the Strategy lab's main
benchmark - with the lab's round-trip costs (0.202%) charged to the buy side. A verdict needs 60 sessions.
"""

from __future__ import annotations

import json
import logging
import time as time_mod
from collections.abc import Callable
from datetime import date, datetime, time, timedelta

import numpy as np
import pandas as pd

from . import archive, http, sample
from .symbols import em_secid, from_em_secid, is_st

log = logging.getLogger(__name__)

CLOSE = time(15, 0)
LIVE_FROM = time(9, 40)        # first live run: 10 minutes of trading
REFRESH_MIN = 10
FLOW_TOP = 400                 # money flow fetched for this many leaders per side
FLOW_CHUNK = 100
HIST = 60                      # sessions of history used (MA60)
RECORD_TOP = 20                # codes kept per side in each session's record
TRACK_TOP = 10                 # picks per side measured by the track record
KEEP_ROWS = 50                 # older sessions keep the top 50 on each side
MIN_DAYS = 60                  # sessions before the track record means anything

BUY_PARTS = {"b_trend": 30, "b_flow": 30, "b_vol": 20, "b_pos": 20}
SELL_PARTS = {"s_trend": 30, "s_flow": 30, "s_vol": 20, "s_pos": 20}

# reason codes (shown in the visitor's language by the page; alerts use them too)
REASONS = {
    "ma20": ("站上MA20", "above MA20"), "ma5": ("MA5在MA20上方", "MA5 above MA20"),
    "ma20up": ("MA20上行", "MA20 rising"), "ma60": ("站上MA60", "above MA60"),
    "high20": ("接近20日高点", "near the 20-session high"), "inflow": ("主力净流入", "main-fund inflow"),
    "inflow3": ("近3日主力净流入", "3-day main inflow"), "volume": ("放量", "heavy volume"),
    "below20": ("跌破MA20", "below MA20"), "ma5dn": ("MA5在MA20下方", "MA5 below MA20"),
    "ma20dn": ("MA20下行", "MA20 falling"), "below60": ("跌破MA60", "below MA60"),
    "low20": ("跌破20日低点", "under the 20-session low"), "outflow": ("主力净流出", "main-fund outflow"),
    "outflow3": ("近3日主力净流出", "3-day main outflow"), "heavy": ("放量下跌", "falling on heavy volume"),
    "drop": ("今日大跌", "sharp fall today"), "fall5": ("近5日下跌", "down over 5 sessions"),
    "limit_up": ("涨停（买不进）", "limit-up (can't buy)"), "limit_down": ("跌停（卖不出）", "limit-down (can't sell)"),
}
TAGS = {"dip": ("低位吸筹", "Buy the dip"), "flow": ("资金选股", "Money flow"), "acc": ("主力暗中吸筹", "Quiet accum.")}


def limit_pct(code: str) -> float:
    """The daily price limit (non-ST): 20% on ChiNext and STAR, 30% on Beijing, 10% elsewhere."""
    if code.startswith(("sz300", "sz301", "sh688", "sh689")):
        return 20.0
    if code.startswith("bj"):
        return 30.0
    return 10.0


# --------------------------------------------------------------------------- measures

def _history(day: date, codes: list[str]) -> tuple[dict[str, pd.DataFrame], date | None]:
    """The last HIST sessions before `day` from the history panel, one wide frame (date x code) per field."""
    from . import panel

    df, _ = panel._loaded()
    if df is None or df.empty:                        # (None: no panel file at all)
        return {}, None
    h = df[(df["date"] < pd.Timestamp(day)) & df["code"].isin(codes)]
    if h.empty:
        return {}, None
    dates = sorted(h["date"].unique())[-HIST:]
    h = h[h["date"].isin(dates)]
    wide = {c: h.pivot_table(index="date", columns="code", values=c, aggfunc="last").reindex(dates)
            for c in ("close", "high", "low")}
    return wide, pd.Timestamp(dates[-1]).date()


def features(snap: pd.DataFrame, day: date, notes: list[str] | None = None) -> pd.DataFrame:
    """Every non-ST A-share trading on `day`: today's quote plus moving averages, 5- and 20-session change and the
    20-session range, from the saved history panel (vectorised: the whole market in about a second)."""
    from . import tradingdays

    notes = notes if notes is not None else []
    base = snap[(snap["price"] > 0) & (snap["volume"].fillna(0) > 0)].copy()
    base = base[~base["name"].fillna("").map(is_st) & base["code"].str.match(r"^(sh|sz|bj)")]
    base = base.drop_duplicates("code").reset_index(drop=True)
    wide, last = _history(day, base["code"].tolist())
    if not wide:
        raise http.SourceUnavailable("the history panel isn't available yet")
    prev = tradingdays.previous_trading_day("CN", day)
    fresh = last == prev
    base = base[base["code"].isin(wide["close"].columns)].reset_index(drop=True)
    codes = base["code"].tolist()
    C, H, L = (wide[k][codes].to_numpy(dtype=float) for k in ("close", "high", "low"))
    price = base["price"].to_numpy(dtype=float)
    if not fresh and prev is not None and last is not None and tradingdays.previous_trading_day("CN", prev) == last:
        # The panel is one session behind (the daily job publishes it after the close, sometimes late): that
        # session's close is today's previous close, so it is added from the quotes (its high and low aren't).
        pc = base["prev_close"].to_numpy(dtype=float)
        C, H, L = np.vstack([C, pc]), np.vstack([H, pc]), np.vstack([L, pc])
        fresh = True
        notes.append(f"History panel up to {last}; {prev}'s close taken from today's quotes.")
    elif not fresh:
        notes.append(f"History up to {last} (the panel isn't up to the previous session yet).")
    if fresh:
        # Forward-adjusted history: a stock that went ex-dividend today no longer matches yesterday's close.
        ratio = base["prev_close"].to_numpy(dtype=float) / C[-1]
        adj = np.where(np.isfinite(ratio) & (np.abs(ratio - 1) > 0.002), ratio, 1.0)
        C, H, L = C * adj, H * adj, L * adj
    allc = np.vstack([C, price])
    import warnings

    with np.errstate(all="ignore"), warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)       # all-NaN columns (long suspensions) give NaN
        d = base.reindex(columns=["code", "name", "price", "prev_close", "pct_change", "volume", "amount",
                                  "turnover_rate", "volume_ratio", "float_mcap"]).copy()
        d["ma5"] = np.nanmean(allc[-5:], axis=0)
        d["ma20"] = np.nanmean(allc[-20:], axis=0)
        d["ma60"] = np.nanmean(allc[-60:], axis=0) if len(allc) >= 60 else np.nan
        d["ma20_prev"] = np.nanmean(allc[-25:-5], axis=0) if len(allc) >= 25 else np.nan
        d["chg5"] = 100 * (price / allc[-6] - 1) if len(allc) >= 6 else np.nan
        d["chg20"] = 100 * (price / allc[-21] - 1) if len(allc) >= 21 else np.nan
        d["high20"] = np.nanmax(H[-20:], axis=0)
        d["low20"] = np.nanmin(L[-20:], axis=0)
        d["sessions"] = np.isfinite(C[-20:]).sum(axis=0)
    d = d[d["sessions"] >= 15].drop(columns="sessions").reset_index(drop=True)   # new listings: too little history
    d["above_ma20_pct"] = 100 * (d["price"] / d["ma20"] - 1)
    lim = d["code"].map(limit_pct)
    d["limit_up"] = d["pct_change"] >= lim - 0.15
    d["limit_down"] = d["pct_change"] <= -(lim - 0.15)
    return d


def flows(codes: list[str], day: date | None = None) -> pd.DataFrame:
    """Today's main-fund net inflow, its share of turnover and the 3-day net inflow, with a `source` column.

    East Money's (100 a batch, fetched patiently - eastmoney.gather; stocks it doesn't answer for are left out:
    unknown). When it answers for too few (it refuses the website's server), Sina's figures for all of them
    instead - never a mix (stockrt.sinaflow; `day` is needed for Sina's earlier sessions)."""
    from . import sinaflow
    from .sources import eastmoney

    cols = ["code", "main_net", "main_ratio", "main_net3", "source"]

    def batch(chunk: list[str]) -> list[dict]:
        data = eastmoney.push_patient("/api/qt/ulist.np/get", {
            "fltt": 2, "secids": ",".join(em_secid(c) for c in chunk), "fields": "f12,f13,f62,f184,f267"})
        num = lambda d, k: d.get(k) if isinstance(d.get(k), (int, float)) else None  # noqa: E731
        return [{"code": from_em_secid(f"{d['f13']}.{d['f12']}"), "main_net": num(d, "f62"),
                 "main_ratio": num(d, "f184"), "main_net3": num(d, "f267"), "source": "eastmoney"}
                for d in data.get("diff") or [] if num(d, "f62") is not None]

    chunks = [codes[i:i + FLOW_CHUNK] for i in range(0, len(codes), FLOW_CHUNK)]
    rows, _ = eastmoney.gather(chunks, batch, sleep=time_mod.sleep)
    em = pd.DataFrame(rows, columns=cols).drop_duplicates("code") if rows else pd.DataFrame(columns=cols)
    if day is not None and sinaflow.use_instead(len(codes), len(em)):
        try:
            s = sinaflow.multi_day(codes, day)
        except http.SourceUnavailable as e:
            log.info("sina money flow unavailable too: %s", e)
            return em
        return pd.DataFrame({"code": s["code"], "main_net": s["main_net"], "main_ratio": s["main_net_ratio"],
                             "main_net3": s["main_net3"], "source": "sina"}).reset_index(drop=True)
    return em


# --------------------------------------------------------------------------- scores

def _ramp(x: pd.Series, lo: float, hi: float) -> pd.Series:
    return ((x - lo) / (hi - lo)).clip(0, 1).fillna(0)


def score(d: pd.DataFrame) -> pd.DataFrame:
    """Buy and sell points (see the module docstring), their parts and the reasons behind them. Money-flow columns
    may be missing or NaN: those points are then 0."""
    d = d.copy()
    for c in ("main_net", "main_ratio", "main_net3"):
        if c not in d:
            d[c] = np.nan
    p, vr = d["price"], d["volume_ratio"].astype(float)
    pct, ratio = d["pct_change"].astype(float), d["main_ratio"].astype(float)
    f = {
        "ma20": p > d["ma20"], "ma5": d["ma5"] > d["ma20"], "ma20up": d["ma20"] > d["ma20_prev"],
        "ma60": p > d["ma60"], "high20": p >= 0.97 * d["high20"],
        "inflow": ratio > 0, "inflow3": d["main_net3"] > 0, "volume": vr >= 1.5,
        "below20": p < d["ma20"], "ma5dn": d["ma5"] < d["ma20"], "ma20dn": d["ma20"] < d["ma20_prev"],
        "below60": p < d["ma60"], "low20": p < d["low20"],
        "outflow": ratio < 0, "outflow3": d["main_net3"] < 0, "heavy": (pct < 0) & (vr >= 1.5),
        "drop": pct <= -3, "fall5": d["chg5"] <= -5, "limit_up": d["limit_up"].astype(bool),
        "limit_down": d["limit_down"].astype(bool),
    }
    f = {k: v.fillna(False).astype(bool) for k, v in f.items()}
    in_rank = ratio.where(ratio > 0).rank(pct=True).fillna(0)
    out_rank = (-ratio).where(ratio < 0).rank(pct=True).fillna(0)
    vol_pts = 20 * _ramp(vr, 1.0, 2.5)
    d["b_trend"] = 10 * f["ma20"] + 5 * f["ma5"] + 5 * f["ma20up"] + 5 * f["ma60"] + 5 * f["high20"]
    d["b_flow"] = 20 * in_rank + 10 * f["inflow3"]
    d["b_vol"] = vol_pts.where(vr <= 6, vol_pts / 2)
    d["b_pos"] = 10 * ((pct > 0) & (pct < 7)) + 10 * (d["chg20"] < 25).fillna(False)
    d["s_trend"] = 10 * f["below20"] + 5 * f["ma5dn"] + 5 * f["ma20dn"] + 5 * f["below60"] + 5 * f["low20"]
    d["s_flow"] = 20 * out_rank + 10 * f["outflow3"]
    d["s_vol"] = vol_pts.where(pct < 0, 0)
    d["s_pos"] = (2 * (-pct).clip(lower=0)).clip(upper=10).fillna(0) + \
        (-d["chg5"]).clip(lower=0).clip(upper=10).fillna(0)
    d["buy"] = d[list(BUY_PARTS)].sum(axis=1).round(1)
    d["sell"] = d[list(SELL_PARTS)].sum(axis=1).round(1)
    buy_keys = ("ma20", "ma5", "ma20up", "ma60", "high20", "inflow", "inflow3", "volume", "limit_up")
    sell_keys = ("below20", "ma5dn", "ma20dn", "below60", "low20", "outflow", "outflow3", "heavy", "drop", "fall5",
                 "limit_down")
    flags = pd.DataFrame(f)
    d["buy_why"] = [",".join(k for k in buy_keys if r[k]) for r in flags.to_dict("records")]
    d["sell_why"] = [",".join(k for k in sell_keys if r[k]) for r in flags.to_dict("records")]
    d["buy_rank"] = d["buy"].rank(ascending=False, method="first").astype(int)
    d["sell_rank"] = d["sell"].rank(ascending=False, method="first").astype(int)
    return d


def why(codes: str, lang_zh: bool = True) -> str:
    """'ma20,inflow' -> '站上MA20 · 主力净流入' (or English)."""
    if not isinstance(codes, str) or not codes:
        return ""
    return " · ".join(REASONS[k][0 if lang_zh else 1] for k in codes.split(",") if k in REASONS)


def screen_tags(day: date) -> dict[str, str]:
    """Which of today's other screens (at their default conditions) also list each stock: code -> 'dip,flow'."""
    from . import accumulation, dipbuy, flowpicks

    tags: dict[str, list[str]] = {}

    def add(codes, tag: str) -> None:
        for c in codes:
            tags.setdefault(c, []).append(tag)

    try:
        res = dipbuy.load(day)
        if res is not None:
            add(dipbuy.apply(res["frame"]).query("passes")["code"], "dip")
    except Exception as e:  # noqa: BLE001 - tags are extras
        log.info("signals: no 低位吸筹 tags (%s)", e)
    try:
        res = flowpicks.load(day)
        if res is not None:
            add(flowpicks.apply_basic(res["frame"]).query("passes")["code"], "flow")
    except Exception as e:  # noqa: BLE001
        log.info("signals: no 资金选股 tags (%s)", e)
    try:
        res = accumulation.load(day) or accumulation.load_partial(day, accumulation.CHECKPOINTS[:1])
        if res is not None and not res["frame"].empty:
            cps = tuple(res.get("checkpoints") or accumulation.CHECKPOINTS[:1])
            hit = accumulation.apply(res["frame"], cps)
            add(hit.loc[hit["hits"] > 0, "code"], "acc")
    except Exception as e:  # noqa: BLE001
        log.info("signals: no 主力暗中吸筹 tags (%s)", e)
    return {c: ",".join(v) for c, v in tags.items()}


# --------------------------------------------------------------------------- the run

KEEP = ["code", "name", "price", "pct_change", "buy", "sell", "buy_rank", "sell_rank", *BUY_PARTS, *SELL_PARTS,
        "main_net", "main_ratio", "main_net3", "volume_ratio", "turnover_rate", "float_mcap", "above_ma20_pct",
        "chg5", "chg20", "ma20", "ma60", "high20", "low20", "buy_why", "sell_why", "tags"]


def run(day: date, snap: pd.DataFrame, progress: Callable[[float, str], None] | None = None,
        now: datetime | None = None) -> dict:
    """Score the session `day` from a snapshot - live during it, the closing one after it - and save it."""
    from .calendar import now_bj

    now = now or now_bj()
    notes: list[str] = []
    live = day == now.date() and now.time() < CLOSE
    snap = snap[pd.to_datetime(snap["time"]).dt.date == day]
    if progress:
        progress(0.05, "均线与成交量 · Moving averages and volume")
    d = features(snap, day, notes)
    pre = score(d)
    cand = list(dict.fromkeys(pre.nsmallest(FLOW_TOP, "buy_rank")["code"].tolist()
                              + pre.nsmallest(FLOW_TOP, "sell_rank")["code"].tolist()))
    if progress:
        progress(0.3, f"主力资金 · Main-fund flow for {len(cand)} leading stocks")
    f = flows(cand, day)
    src = "Sina" if (f["source"] == "sina").any() else "East Money"
    if live and cand and len(f) < 0.5 * len(cand):
        # Ranked without money flow, a third of the points would be missing: keep the last ranking and retry.
        raise http.SourceUnavailable(f"{src} answered for only {len(f)} of {len(cand)} stocks' money flow; "
                                     "keeping the last ranking and retrying shortly")
    d = score(d.merge(f.drop(columns="source"), on="code", how="left"))
    tags = screen_tags(day)
    d["tags"] = [tags.get(c, "") for c in d["code"]]
    if live:
        notes.append(f"Live as of {now:%H:%M}; money flow is today's so far.")
    if src == "Sina":
        from . import sinaflow

        notes.append(sinaflow.note(len(cand), len(f)))
    else:
        notes.append(f"Money flow (East Money) for {len(f):,} of the {len(cand):,} stocks that could reach either "
                     "top list.")
    if len(f) < 0.9 * len(cand):
        notes.append(f"Money flow unknown for {len(cand) - len(f):,} stocks (no answer from {src}).")
    res = {"day": day, "frame": d.reindex(columns=KEEP), "notes": notes, "checked": len(d),
           "flow_checked": len(cand), "computed": now.strftime("%Y-%m-%d %H:%M"), "final": not live}
    save(res)
    if not live and src != "Sina":     # the track record is East Money's: the GitHub job records a Sina-ranked day
        record(res)
    return res


def stale(res: dict | None, now: datetime) -> bool:
    if res is None:
        return True
    if res.get("final", True):
        return False
    if now.time() >= CLOSE or res["day"] < now.date():
        return True
    age = now.replace(tzinfo=None) - datetime.strptime(res["computed"], "%Y-%m-%d %H:%M")
    return age > timedelta(minutes=REFRESH_MIN)


def bucket(now: datetime) -> str:
    if now.time() >= CLOSE:
        return "close"
    return f"{now.hour:02d}{now.minute // REFRESH_MIN * REFRESH_MIN:02d}"


def slots() -> tuple[str, ...]:
    """The live refresh times: every 10 minutes from 09:40 to 11:20 and from 13:00 to 14:50."""
    out = []
    for start, end in ((time(9, 40), time(11, 20)), (time(13, 0), time(14, 50))):
        t = datetime.combine(date.today(), start)
        while t.time() <= end:
            out.append(t.strftime("%H:%M"))
            t += timedelta(minutes=REFRESH_MIN)
    return tuple(out)


# --------------------------------------------------------------------------- archive

def _dir():
    return archive.RESULTS_DIR / "cn" / "signals"


def _base(day: date):
    return _dir() / day.isoformat()


def save(res: dict):
    if sample.is_sample():
        return None
    base = _base(res["day"])
    base.parent.mkdir(parents=True, exist_ok=True)
    archive.float32(res["frame"]).to_parquet(base.with_suffix(".parquet"), index=False, compression="zstd")
    meta = {k: res.get(k) for k in ("notes", "checked", "flow_checked", "computed", "final")}
    base.with_suffix(".json").write_text(json.dumps({"day": res["day"].isoformat(), **meta}, ensure_ascii=False),
                                         encoding="utf-8")
    return base


def load(day: date) -> dict | None:
    base = _base(day)
    if not base.with_suffix(".parquet").exists():
        return None
    meta = json.loads(base.with_suffix(".json").read_text(encoding="utf-8")) if base.with_suffix(".json").exists() \
        else {}
    return {"day": day, "frame": pd.read_parquet(base.with_suffix(".parquet")), "notes": meta.get("notes", []),
            "checked": meta.get("checked"), "flow_checked": meta.get("flow_checked"),
            "computed": meta.get("computed"), "compact": bool(meta.get("compact")),
            "final": meta.get("final") is not False}


def days() -> list[date]:
    d = _dir()
    return sorted((date.fromisoformat(f.stem) for f in d.glob("*.parquet")), reverse=True) if d.exists() else []


def prune(keep: int = archive.KEEP_SESSIONS, history: int = archive.SCREEN_HISTORY) -> list:
    """20 sessions: the last week whole, older ones shrunk to the top KEEP_ROWS on each side. The daily records
    (picks/) are tiny and kept for good - they are the track record."""
    def shrink(frame: pd.DataFrame) -> pd.DataFrame:
        return frame[(frame["buy_rank"] <= KEEP_ROWS) | (frame["sell_rank"] <= KEEP_ROWS)]

    return archive.keep_screen_window(days(), _base, shrink, keep=keep, history=history)


def record(res: dict):
    """The session's closing top picks on each side, one small file per session (kept for good)."""
    if sample.is_sample():
        return None
    f = res["frame"]
    buy = f.nsmallest(RECORD_TOP, "buy_rank")
    sell = f.nsmallest(RECORD_TOP, "sell_rank")
    rec = {"day": res["day"].isoformat(), "computed": res["computed"], "buy": buy["code"].tolist(),
           "sell": sell["code"].tolist(), "buy_score": buy["buy"].round(1).tolist(),
           "sell_score": sell["sell"].round(1).tolist(),
           "names": dict(zip(pd.concat([buy, sell])["code"], pd.concat([buy, sell])["name"]))}
    p = _dir() / "picks" / f"{res['day'].isoformat()}.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(rec, ensure_ascii=False), encoding="utf-8")
    return p


def records() -> list[dict]:
    d = _dir() / "picks"
    if not d.exists():
        return []
    return [json.loads(f.read_text(encoding="utf-8")) for f in sorted(d.glob("*.json"))]


# --------------------------------------------------------------------------- the benchmark

def track_record(recs: list[dict] | None = None, closes: pd.DataFrame | None = None,
                 top: int = TRACK_TOP) -> pd.DataFrame:
    """Per recorded session: the closing top `top` picks on each side, bought at that close, and their average
    return to the next close (1) and 5 sessions later (5), next to the equal-weight market's (every stock in the
    history panel). `closes`: date x code closing prices (forward-adjusted; the panel by default)."""
    recs = records() if recs is None else recs
    if closes is None:
        from . import panel

        df, _ = panel._loaded()
        if df is None or df.empty or not recs:
            return pd.DataFrame()
        closes = df.pivot_table(index="date", columns="code", values="close", aggfunc="last").sort_index()
    idx = pd.DatetimeIndex(closes.index)
    rows = []
    for rec in recs:
        d = pd.Timestamp(rec["day"])
        if d not in idx:
            continue
        i = idx.get_loc(d)
        row = {"day": d.date()}
        for h in (1, 5):
            if i + h >= len(idx):
                continue
            r = closes.iloc[i + h] / closes.iloc[i] - 1
            row[f"market_{h}"] = float(r.mean())
            for side in ("buy", "sell"):
                picks = [c for c in rec[side][:top] if c in r.index]
                row[f"{side}_{h}"] = float(r[picks].mean()) if picks else np.nan
        if "market_1" in row:
            rows.append(row)
    return pd.DataFrame(rows)


def summary(tr: pd.DataFrame, cost: float | None = None) -> dict:
    """Average excess return per session against the market: buy side after costs, sell side before (it measures
    what avoiding those stocks was worth), each with its t-statistic and the share of sessions it beat the market."""
    from .lab import ROUND_TRIP

    cost = ROUND_TRIP if cost is None else cost
    out = {"days": int(len(tr)), "enough": len(tr) >= MIN_DAYS}
    for h in (1, 5):
        if f"buy_{h}" not in tr:
            continue
        t = tr.dropna(subset=[f"buy_{h}", f"market_{h}"])
        for side in ("buy", "sell"):
            ex = t[f"{side}_{h}"] - t[f"market_{h}"] - (cost if side == "buy" else 0)
            n = len(ex)
            out[f"{side}_{h}"] = {
                "n": n, "excess": float(ex.mean()) if n else np.nan,
                "t": float(ex.mean() / (ex.std(ddof=1) / np.sqrt(n))) if n > 2 and ex.std(ddof=1) > 0 else np.nan,
                "beat": float((ex > 0).mean()) if n else np.nan}
    return out
