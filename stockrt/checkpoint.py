"""Replay the late-session screen at fixed checkpoints of the latest session, per market.

A-shares: 14:00, 14:30 and the 15:00 close (beats the CSI 300).
Hong Kong: 15:00, 15:30 and the 16:00 close (beats the Hang Seng Index) - the same
"one hour, half an hour, close" pattern, used as a live pre-test of the A-share pipeline.

After the close, quote feeds only show end-of-day values, so each stock's state
at a checkpoint is rebuilt from its 1-minute series:

    price, change %      last minute at or before the checkpoint vs previous close
    volume ratio (量比)   (volume so far / minutes elapsed) / (5-session avg volume / 240)
    turnover rate        volume so far / float shares
    float market cap     checkpoint price x float shares
    MA5 / MA10           daily closes before that session + the checkpoint price
    volume & price up    up at the checkpoint, and volume so far paced to a full
                         session above the previous session's volume
    beats the market     change % above the CSI 300's at the same minute
    main funds           East Money minute flow when reachable; otherwise the
                         session's end-of-day net inflow (flagged lower confidence)

To keep requests down, minute data is fetched only for stocks that end-of-day
facts don't already rule out (a stock whose whole-day range never touched
+3..+5% cannot have been inside it at 14:00; cumulative turnover only grows).
If a capture from data/snapshots exists for that minute, its real values are
used instead (scripts/capture_snapshot.py or auto-capture).
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import time as _time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, time, timedelta

import numpy as np
import pandas as pd

from . import archive, http, realtime, sample, storage
from .calendar import CLOSE_AUCTION_END, elapsed_at, now_bj, total_minutes
from .config import SNAPSHOT_DIR
from .screener import BOARDS, ScreenParams, trend_features
from .sources import eastmoney, tencent

log = logging.getLogger(__name__)

GRACE = timedelta(minutes=1)  # let the minute's bar (and the closing auction) print
WORKERS = int(os.environ.get("STOCKRT_WORKERS", "24"))  # parallel requests: each is slow from an overseas server


@dataclass(frozen=True)
class MarketSpec:
    mkt: str
    label: str
    index: str
    index_name: str
    checkpoints: tuple[str, ...]
    currency: str

    @property
    def close(self) -> str:
        return self.checkpoints[-1]


SPECS = {
    "CN": MarketSpec("CN", "A-shares", "sh000300", "CSI 300", ("14:00", "14:30", "15:00"), "CNY"),
    "HK": MarketSpec("HK", "Hong Kong", "hkHSI", "Hang Seng Index", ("15:00", "15:30", "16:00"), "HKD"),
}
CN = SPECS["CN"]
CHECKPOINTS = CN.checkpoints
CLOSE = CN.close
INDEX = CN.index


def rule_labels(p: ScreenParams, spec: MarketSpec = CN) -> list[tuple[str, str]]:
    def rng(lo, hi, unit=""):
        if lo is not None and hi is not None:
            return f"{lo:g}–{hi:g}{unit}"
        return f"≥ {lo:g}{unit}" if lo is not None else (f"≤ {hi:g}{unit}" if hi is not None else "any")

    cap_unit = " bn" if spec.mkt == "CN" else f" bn {spec.currency}"
    return [
        ("rule_not_st", "Non-ST"),
        ("rule_pct", f"Up {rng(p.pct_min, p.pct_max, '%')}"),
        ("rule_vr", f"Volume ratio > {p.volume_ratio_min:g}" if p.volume_ratio_min is not None else "Volume ratio"),
        ("rule_turnover", f"Turnover {rng(p.turnover_min, p.turnover_max, '%')}"),
        ("rule_cross", "MA5 crosses above MA10"),
        ("rule_ma_rising", "MAs rising"),
        ("rule_vol_price", "Volume & price up"),
        ("rule_inflow", "Main funds flowing in"),
        ("rule_outperform", f"Beats the {spec.index_name}"),
        ("rule_float_cap", f"Float cap {rng(p.float_mcap_min_bn, p.float_mcap_max_bn, cap_unit)}"),
    ]


def _hhmm(s: str) -> time:
    h, m = (int(x) for x in s.split(":"))
    return time(h, m)


def session_day(snap: pd.DataFrame) -> date:
    t = snap["time"].dropna()
    return pd.Timestamp(t.max()).date()


def checkpoint_reached(day: date, hhmm: str) -> bool:
    now = now_bj()
    if day < now.date():
        return True
    return (now - GRACE).time() >= _hhmm(hhmm)


def latest_session_day(mkt: str = "CN") -> date:
    """The session the front page should show, from the official calendar (no network):
    today once the market has opened on a trading day, otherwise the previous trading day."""
    from . import tradingdays

    now = now_bj()
    today = now.date()
    if tradingdays.is_trading_day(mkt, today) is not False and today.weekday() < 5 and \
            now.time() >= time(9, 30):
        return today
    return tradingdays.previous_trading_day(mkt, today) or today - timedelta(days=1)


def _until(hhmm: str) -> str:
    now = now_bj()
    target = now.replace(hour=int(hhmm[:2]), minute=int(hhmm[3:]), second=0, microsecond=0) + GRACE
    mins = max(math.ceil((target - now).total_seconds() / 60), 1)
    h, m = divmod(mins, 60)
    return f"{h} h {m} min" if h else f"{m} min"


def plan(day: date, spec: MarketSpec = CN) -> list[dict]:
    """Each checkpoint for `day`: shown, or not yet - and why, in plain words."""
    out = []
    for cp in spec.checkpoints:
        if checkpoint_reached(day, cp):
            out.append({"checkpoint": cp, "ready": True, "reason": ""})
        elif cp == spec.close:
            out.append({"checkpoint": cp, "ready": False,
                        "reason": f"Not yet - the market closes at {cp} Beijing (in {_until(cp)})."})
        else:
            out.append({"checkpoint": cp, "ready": False,
                        "reason": f"Not yet - comes at {cp} Beijing (in {_until(cp)})."})
    return out


def session_note(day: date, spec: MarketSpec = CN) -> str:
    """Why the page shows `day` rather than today, when they differ."""
    from .calendar import status

    today = now_bj().date()
    if day == today:
        return ""
    s = status(spec.mkt)
    when = pd.Timestamp(day).strftime("%a %d %b")
    if s.phase in ("holiday", "weekend"):
        subject = "A-shares are" if spec.mkt == "CN" else "The Hong Kong market is"
        return f"{subject} {s.label[0].lower() + s.label[1:]}. Showing the latest session, {when}."
    if s.phase in ("before open", "pre-open"):
        return f"Today's session hasn't started yet (opens 09:30 Beijing). Showing the latest session, {when}."
    return f"Showing the latest session, {when}."


# --------------------------------------------------------------------------- candidate pre-filter

def prefilter(snap: pd.DataFrame, p: ScreenParams) -> pd.DataFrame:
    """Stocks that could have met the snapshot rules at an earlier minute of the same session.

    Only conditions that end-of-day (or now) values can rule out are applied: the
    checkpoint price lies inside the session's high-low range, and cumulative
    turnover can only have been lower earlier in the day."""
    d = snap[~snap["suspended"].fillna(False)]
    if p.exclude_st:
        d = d[~d["is_st"]]
    if set(p.boards) != set(BOARDS):
        d = d[d["board"].isin(p.boards)]
    d = d[d["prev_close"] > 0]
    lo_pct = 100 * (d["low"] / d["prev_close"] - 1)
    hi_pct = 100 * (d["high"] / d["prev_close"] - 1)
    m = pd.Series(True, index=d.index)
    if p.pct_min is not None:
        m &= hi_pct >= p.pct_min
    if p.pct_max is not None:
        m &= lo_pct <= p.pct_max
    if p.turnover_min is not None:
        m &= d["turnover_rate"] >= p.turnover_min
    shares = d["float_mcap"] / d["price"]
    if p.float_mcap_min_bn is not None:
        m &= d["high"] * shares >= p.float_mcap_min_bn * 1e9
    if p.float_mcap_max_bn is not None:
        m &= d["low"] * shares <= p.float_mcap_max_bn * 1e9
    return d[m.fillna(False)]


def history_prefilter(cands: pd.DataFrame, p: ScreenParams, day: date, reached: tuple[str, ...],
                      spec: MarketSpec = CN) -> tuple[pd.DataFrame, int]:
    """Drop stocks that must fail two or more history rules at every price they traded at today.

    From the saved history panel (no downloads): MA5 crosses above MA10 only above one price, both moving
    averages rise only above another, and the volume ratio / volume-up rules need at least some volume by
    the earliest checkpoint - which today's volume so far bounds from above. A stock that can't meet two of
    these anywhere in today's range can't be in the ranked list (it shows near misses one rule short), so its
    minute data isn't downloaded. Returns (kept, skipped count)."""
    from . import panel

    if spec.mkt != "CN" or cands.empty or not reached:
        return cands, 0
    frac = min(elapsed_at(spec.mkt, hh) for hh in reached) / total_minutes(spec.mkt)
    keep = []
    for r in cands.itertuples():
        h = panel.history(r.code, day, r.prev_close, min_rows=13)
        if h is None:
            keep.append(True)                       # no panel history: decide after downloading
            continue
        c = h["close"].to_numpy(dtype=float)
        v = h["volume"].to_numpy(dtype=float)
        hi = min(float(r.high), float(r.prev_close) * (1 + (p.pct_max if p.pct_max is not None else 100) / 100))
        fails = 0
        if p.golden_cross:
            spreads = [c[len(c) - 5 - k:len(c) - k].mean() - c[len(c) - 10 - k:len(c) - k].mean() for k in range(3)]
            fresh = any(sp <= 0 for sp in spreads[:max(p.cross_within, 1)])
            fails += not (fresh and hi > c[-9:].sum() - 2 * c[-4:].sum())
        if p.ma_rising:
            fails += not (hi > max(5 * c[-5:].mean() - c[-4:].sum(), 10 * c[-10:].mean() - c[-9:].sum()))
        if p.volume_ratio_min is not None:
            fails += not (float(r.volume) > p.volume_ratio_min * v[-5:].mean() * frac)
        if p.volume_price_up:
            fails += not (float(r.volume) > v[-1] * frac)
        keep.append(fails <= 1)
    kept = cands[np.array(keep, dtype=bool)]
    return kept, len(cands) - len(kept)


# --------------------------------------------------------------------------- per-stock reconstruction

def past_minutes(day: date) -> Callable[[str], tuple[date, float | None, pd.DataFrame]]:
    """A minute source for an earlier session (one of the last five), shaped like tencent.minute_today."""

    def get(code: str) -> tuple[date, float | None, pd.DataFrame]:
        five = tencent.minute_5day(code)
        if five.empty or day not in set(five["date"]):
            return day, None, pd.DataFrame()
        d = five[five["date"] == day]
        pc = d["prev_close"].iloc[0]
        return day, (float(pc) if pd.notna(pc) else None), d.drop(columns=["date", "prev_close"]).reset_index(drop=True)

    return get


def _index_pct(day: date, cps: tuple[str, ...], spec: MarketSpec = CN, minutes=None) -> dict[str, float]:
    out: dict[str, float] = {}
    try:
        mday, pc, bars = (minutes or tencent.minute_today)(spec.index)
    except Exception as e:  # noqa: BLE001 - the rule is then reported as unchecked
        log.warning("index minute data unavailable: %s", e)
        return out
    if mday != day or bars.empty or not pc:
        return out
    for hh in cps:
        cut = CLOSE_AUCTION_END[spec.mkt] if hh == spec.close else _hhmm(hh)
        b = bars[bars["datetime"].dt.time <= cut]
        if not b.empty:
            out[hh] = 100 * (float(b["price"].iloc[-1]) / pc - 1)
    return out


def _history(code: str, day: date, prev_close: float | None) -> pd.DataFrame:
    """Daily bars before `day`: from the saved history panel when it covers the stock (no download),
    else downloaded."""
    from . import panel

    hist = panel.history(code, day, prev_close)
    if hist is None:
        hist = tencent.daily(code, start=day - timedelta(days=100), fq="qfq")
        hist = hist[hist["date"] < pd.Timestamp(day)]
    return hist


def _stock_rows(code: str, q: dict, day: date, cps: tuple[str, ...], spec: MarketSpec = CN,
                minutes=None) -> list[dict]:
    mday, prev_close, bars = (minutes or tencent.minute_today)(code)
    if mday != day or bars.empty or not prev_close:
        return []
    reg = bars[bars["session"].isin(["AM", "PM"])]
    hist = _history(code, day, prev_close)
    if len(hist) < 10 or reg.empty:
        return []
    avg5 = float(hist["volume"].tail(5).mean())
    float_shares = q.get("float_shares") or (q["float_mcap"] / q["price"] if q.get("price") else None)
    last_t = reg["datetime"].iloc[-1].time()
    eod_price = float(reg["price"].iloc[-1])
    complete = last_t >= _hhmm(spec.close) or day < now_bj().date()
    per_min_base = avg5 / total_minutes(spec.mkt) if avg5 else np.nan
    rows = []
    session_over = day < now_bj().date() or now_bj().time() >= CLOSE_AUCTION_END[spec.mkt]
    for hh in cps:
        t = _hhmm(hh)
        is_close = hh == spec.close
        if (is_close and not (session_over or last_t >= t)) or (not is_close and last_t < t):
            continue  # session hasn't reached this checkpoint
        b = reg[reg["datetime"].dt.time <= (CLOSE_AUCTION_END[spec.mkt] if is_close else t)]
        price = float(b["price"].iloc[-1])
        cum_vol, cum_amt = float(b["volume"].sum()), float(b["amount"].sum())
        elapsed = elapsed_at(spec.mkt, hh)
        trend = trend_features(pd.Series(hist["close"].tolist() + [price]))
        hi, lo = float(b["price"].max()), float(b["price"].min())
        rows.append({
            "code": code, "checkpoint": hh, "trade_date": day, "price": price,
            "pct_change": 100 * (price / prev_close - 1),
            "volume_ratio": (cum_vol / elapsed) / per_min_base if per_min_base else np.nan,
            "turnover_rate": 100 * cum_vol / float_shares if float_shares else np.nan,
            "float_mcap": price * float_shares if float_shares else np.nan,
            "volume": cum_vol, "amount": cum_amt,
            "vwap": cum_amt / cum_vol if cum_vol else np.nan,
            "range_position": (price - lo) / (hi - lo) if hi > lo else 0.5,
            "from_high": price / hi - 1,
            **trend,
            "prev_volume": float(hist["volume"].iloc[-1]),
            "projected_volume": cum_vol / (elapsed / total_minutes(spec.mkt)),
            "after": (eod_price / price - 1),
            "after_label": "to close" if complete else "to latest",
            "source": "minute data",
        })
    return rows


def _captured(day: date, hh: str, spec: MarketSpec = CN) -> pd.DataFrame | None:
    if spec.mkt != "CN":
        return None  # free HK quotes lag ~15 min: a "15:00" capture really shows ~14:45, so rebuild instead
    path = SNAPSHOT_DIR / day.isoformat() / f"{hh.replace(':', '')}_cn_market.csv"
    if not path.exists():
        return None
    try:
        return pd.read_csv(path, encoding="utf-8-sig", dtype={"code": str})
    except Exception as e:  # noqa: BLE001
        log.warning("unreadable capture %s: %s", path, e)
        return None


def _captured_rows(cap: pd.DataFrame, p: ScreenParams, day: date, hh: str, codes: list[str]) -> list[dict]:
    """Rows from a real capture at that minute: quote fields as they were, history from daily bars."""
    cap = cap[cap["code"].isin(codes)]
    rows = []

    def one(r: dict) -> dict | None:
        hist = _history(r["code"], day, r.get("prev_close"))
        if len(hist) < 10:
            return None
        elapsed = elapsed_at("CN", hh)
        hi, lo, price = r.get("high"), r.get("low"), r["price"]
        return {
            "code": r["code"], "checkpoint": hh, "trade_date": day, "price": price,
            "pct_change": r["pct_change"], "volume_ratio": r["volume_ratio"], "turnover_rate": r["turnover_rate"],
            "float_mcap": r["float_mcap"], "volume": r["volume"], "amount": r["amount"], "vwap": r.get("vwap"),
            "range_position": (price - lo) / (hi - lo) if hi and lo and hi > lo else 0.5,
            "from_high": price / hi - 1 if hi else 0.0,
            **trend_features(pd.Series(hist["close"].tolist() + [price])),
            "prev_volume": float(hist["volume"].iloc[-1]),
            "projected_volume": r["volume"] / (elapsed / total_minutes("CN")),
            "main_net_at": r.get("main_net"), "after": np.nan, "after_label": "",
            "source": "captured snapshot",
        }

    for res in http.pmap(one, cap.to_dict("records"), workers=8):
        if isinstance(res, dict):
            rows.append(res)
    return rows


# --------------------------------------------------------------------------- rules and score

def apply_rules(df: pd.DataFrame, p: ScreenParams, index_pct: float | None, spec: MarketSpec = CN,
                flow_known: bool = True) -> pd.DataFrame:
    d = df.copy()

    def between(s, lo, hi):
        m = s.notna()
        if lo is not None:
            m &= s >= lo
        if hi is not None:
            m &= s <= hi
        return m

    d["rule_not_st"] = ~d["is_st"].fillna(False).astype(bool)
    d["rule_pct"] = between(d["pct_change"], p.pct_min, p.pct_max)
    d["rule_vr"] = d["volume_ratio"] > (p.volume_ratio_min if p.volume_ratio_min is not None else -np.inf)
    d["rule_turnover"] = between(d["turnover_rate"], p.turnover_min, p.turnover_max)
    d["rule_cross"] = (d["ma5"] > d["ma10"]) & d["cross_days_ago"].notna() & \
        (d["cross_days_ago"] < max(p.cross_within, 1))
    d["rule_ma_rising"] = (d["ma5"] > d["ma5_prev"]) & (d["ma10"] > d["ma10_prev"])
    d["rule_vol_price"] = (d["pct_change"] > 0) & (d["projected_volume"] > d["prev_volume"])
    # With no money-flow source at all the rule is skipped (and confidence marked Low), not failed.
    d["rule_inflow"] = d["main_net"] > 0 if flow_known else True
    d["rule_outperform"] = d["pct_change"] > index_pct if index_pct is not None else False
    d["rule_float_cap"] = between(d["float_mcap"] / 1e9, p.float_mcap_min_bn, p.float_mcap_max_bn)
    rule_cols = [c for c, _ in rule_labels(p, spec)]
    d["rules_met"] = d[rule_cols].fillna(False).astype(int).sum(axis=1)
    d["passes"] = d["rules_met"] == len(rule_cols)
    labels = dict(rule_labels(p, spec))
    d["missed"] = d[rule_cols].apply(lambda r: ", ".join(labels[c] for c in rule_cols if not bool(r[c])), axis=1)
    return d


def _clip(x):
    return np.clip(x, 0.0, 1.0)


def score(df: pd.DataFrame, index_pct: float | None) -> pd.DataFrame:
    """Signal-quality score 0-100 from six transparent components (each 0-1).

    trend 25%      fresh golden cross (today best), both MAs rising
    volume 20%     volume ratio sweet spot 2-4 (thin <1 and overheated >6 score lower)
    money 20%      main-fund net inflow as a share of value traded
    intraday 20%   above VWAP, near the day's high, not fading from it
    relative 10%   lead over the CSI 300
    liquidity 5%   value traded so far (deeper books, harder to push around)
    """
    d = df.copy()
    cross = d["cross_days_ago"].map(lambda x: {0: 1.0, 1: 0.8, 2: 0.6}.get(x, 0.4) if pd.notna(x) else 0.0)
    cross = cross.where(d["ma5"] > d["ma10"], 0.0)
    d["s_trend"] = 0.6 * cross + 0.2 * (d["ma5"] > d["ma5_prev"]) + 0.2 * (d["ma10"] > d["ma10_prev"])
    vr = d["volume_ratio"].fillna(0)
    d["s_volume"] = np.select([vr < 1, vr < 2, vr <= 4, vr <= 8], [vr * 0.5, 0.5 + 0.5 * (vr - 1), 1.0,
                              1.0 - 0.125 * (vr - 4)], 0.4)
    ratio = (d["main_net"] / d["amount_for_flow"]).fillna(0)
    d["s_money"] = _clip(0.5 + ratio * 5)  # +10% of turnover -> 1.0, -10% -> 0.0
    vs_vwap = (d["price"] / d["vwap"] - 1).fillna(0)
    d["s_intraday"] = (0.4 * _clip(0.5 + vs_vwap * 50) + 0.4 * d["range_position"].fillna(0.5)
                       + 0.2 * _clip(1 + d["from_high"].fillna(0) / 0.03))
    excess = d["pct_change"] - (index_pct if index_pct is not None else 0)
    d["s_relative"] = _clip(excess / 5)
    d["s_liquidity"] = _clip((np.log10(d["amount"].clip(lower=1)) - 7) / 2)  # 10M -> 0, 1B -> 1
    d["score"] = 100 * (0.25 * d["s_trend"] + 0.20 * d["s_volume"] + 0.20 * d["s_money"]
                        + 0.20 * d["s_intraday"] + 0.10 * d["s_relative"] + 0.05 * d["s_liquidity"])
    return d


# --------------------------------------------------------------------------- orchestration

def _cache_key(day: date, p: ScreenParams, cps: tuple[str, ...], spec: MarketSpec = CN) -> str:
    h = hashlib.md5(json.dumps(p.to_dict(), sort_keys=True).encode()).hexdigest()[:8]
    prefix = "" if spec.mkt == "CN" else f"{spec.mkt.lower()}_"
    return f"{prefix}{day.isoformat()}_{'-'.join(c.replace(':', '') for c in cps)}_{h}"


def _result_key(day: date, p: ScreenParams, reached: tuple[str, ...], spec: MarketSpec = CN) -> str:
    return "result_" + _cache_key(day, p, reached, spec)


def save_result(res: dict, p: ScreenParams, spec: MarketSpec = CN) -> None:
    if not res["frames"]:
        return
    key = _result_key(res["day"], p, tuple(res["frames"]), spec)
    rows = pd.concat([f.assign(checkpoint=c) for c, f in res["frames"].items()], ignore_index=True)
    storage.save_frame("checkpoints", key, rows)
    storage.save_json("checkpoints", key, {"day": res["day"].isoformat(), "checkpoints": list(res["frames"]),
                                           "index_pct": res["index_pct"], "notes": res["notes"],
                                           "candidates": res["candidates"],
                                           "flow_checked": res.get("flow_checked", True)})


def load_result(day: date, p: ScreenParams | None = None, spec: MarketSpec = CN) -> dict | None:
    """A finished result for `day` at every checkpoint reached so far, without touching the market:
    the disk cache, else the bundled sample when it covers that same session."""
    p = p or ScreenParams()
    reached = tuple(c for c in spec.checkpoints if checkpoint_reached(day, c))
    if not reached:
        return None
    key = _result_key(day, p, reached, spec)
    meta = storage.load_json("checkpoints", key)
    rows = storage.load_frame("checkpoints", key)
    if meta and rows is not None:
        frames = {c: rows[rows["checkpoint"] == c].reset_index(drop=True) for c in meta["checkpoints"]}
        return {"day": day, "frames": frames, "index_pct": meta["index_pct"], "pending": [],
                "notes": meta["notes"], "candidates": meta["candidates"], "source": "saved",
                "flow_checked": meta.get("flow_checked", True)}
    if p == ScreenParams() and set(reached) == set(spec.checkpoints):
        archived = archive.load(spec.mkt, day)
        if archived is not None:
            return archived
    if spec.mkt != "CN":
        return None
    saved = sample.picks() if sample.available() else None
    if saved and saved["day"] == day and saved["params"] == p.to_dict() and tuple(saved["frames"]) == reached:
        return {**saved, "source": "bundled"}
    return None


def evaluate(snap: pd.DataFrame, p: ScreenParams | None = None, cps: tuple[str, ...] | None = None,
             progress: Callable[[float, str], None] | None = None, use_cache: bool = True,
             spec: MarketSpec = CN, day: date | None = None) -> dict:
    """Screen the latest session at each checkpoint. Returns a dict with per-checkpoint frames,
    the index move at each checkpoint, candidate counts and data-quality notes."""
    p = p or ScreenParams()
    cps = cps or spec.checkpoints
    if sample.is_sample() and spec.mkt == "CN":
        saved = sample.picks()
        if saved and saved["params"] == p.to_dict() and tuple(saved["frames"]) == cps:
            return saved
    snap_day = session_day(snap)
    if day is not None and snap_day != day:
        # The feed has moved on (e.g. today's pre-open auction has started): that session can no longer be rebuilt.
        return {"day": day, "frames": {}, "index_pct": {}, "pending": [], "candidates": 0,
                "notes": [f"The market data has moved on to {snap_day}; {day} can no longer be rebuilt."]}
    day = snap_day
    reached = tuple(c for c in cps if checkpoint_reached(day, c))
    pending = [c for c in cps if c not in reached]
    out = {"day": day, "frames": {}, "index_pct": {}, "pending": pending, "notes": [], "candidates": 0}
    if not reached:
        return out
    idx = _index_pct(day, reached, spec)
    out["index_pct"] = idx
    cands = prefilter(snap, p)
    cands, skipped = history_prefilter(cands, p, day, reached, spec)
    out["candidates"] = len(cands)
    if skipped:
        out["notes"].append(f"{skipped} stocks couldn't meet two or more of the history rules at any price they "
                            "traded at today, so they weren't rebuilt.")
    if cands.empty and len(snap) >= MIN_HEALTHY_SNAPSHOT:
        return _nothing_qualified(out, p, reached, spec)
    quotes = {r["code"]: r for r in cands.to_dict("records")}
    codes = list(quotes)
    # A checkpoint's picture is fixed once it has passed, so results are cached as soon as they exist.
    key = _cache_key(day, p, reached, spec)
    cached = storage.load_frame("checkpoints", key) if use_cache else None

    if cached is not None:
        rows = cached
    else:
        recs: list[dict] = []
        captured = {hh: _captured(day, hh, spec) for hh in reached}
        minute_cps = tuple(hh for hh in reached if captured[hh] is None)
        for hh in reached:
            if captured[hh] is not None:
                recs += _captured_rows(captured[hh], p, day, hh, codes)
        if minute_cps:
            recs += _rebuild_stocks(codes, quotes, day, minute_cps, spec, f"{key}_parts", use_cache, progress, out)
        rows = pd.DataFrame(recs)
        if rows.empty and codes and len(snap) >= MIN_HEALTHY_SNAPSHOT:
            storage.delete("checkpoints", f"{key}_parts")
            return _nothing_qualified(out, p, reached, spec)   # every stock answered; none has usable bars
        if not rows.empty:
            if progress:
                progress(FLOW_STAGE, "主力资金 · Main-fund flow")
            rows = _attach_flow(rows, day, spec)
        if not rows.empty:
            storage.save_frame("checkpoints", key, rows)
        storage.delete("checkpoints", f"{key}_parts")

    if progress:
        progress(0.95, "排名 · Ranking")
    return _assemble(out, rows, quotes, p, idx, reached, spec)


MIN_HEALTHY_SNAPSHOT = 200    # fewer quotes than this means the feed failed, not that nothing qualified
FLOW_STAGE = 0.75             # progress when the per-stock downloads end and the money flow starts
MAX_MISSING = 0.03            # more stocks than this unreadable: the run fails (and resumes) instead of ranking a part
RETRY_PAUSE = 10.0


class IncompleteRebuild(RuntimeError):
    """Too many stocks could not be read. What was read is kept: the next attempt continues from there."""


def _rebuild_stocks(codes: list[str], quotes: dict, day: date, cps: tuple[str, ...], spec: MarketSpec, parts_key: str,
                    use_cache: bool, progress: Callable[[float, str], None] | None, out: dict) -> list[dict]:
    """Every stock's rows at the checkpoints, saved after each batch so a failed run resumes where it stopped.

    A stock that fails gets a second try at the end, more gently, after a pause. If too many still fail the run
    raises rather than ranking part of the market as if it were all of it."""
    recs: list[dict] = []
    done: set[str] = set()
    saved = storage.load_frame("checkpoints", parts_key) if use_cache else None
    meta = storage.load_json("checkpoints", parts_key) if use_cache else None
    if meta is not None:
        done = set(meta["done"]) & set(codes)
        recs = [] if saved is None else [r for r in saved.to_dict("records") if r["code"] in done]
    errors: dict[str, str] = {}

    def run(todo: list[str], workers: int) -> None:
        step = max(40, workers * 3)
        for i in range(0, len(todo), step):
            chunk = todo[i:i + step]
            for c, res in zip(chunk, http.pmap(lambda c: _stock_rows(c, quotes[c], day, cps, spec), chunk,
                                               workers=workers)):
                if isinstance(res, list):
                    recs.extend(res)
                    done.add(c)
                    errors.pop(c, None)
                elif isinstance(res, http.NotFound):
                    done.add(c)                     # the stock has no data at this source: nothing to retry
                    errors.pop(c, None)
                else:
                    errors[c] = f"{type(res).__name__}: {str(res)[:120]}"
            if recs:
                storage.save_frame("checkpoints", parts_key, pd.DataFrame(recs))
            storage.save_json("checkpoints", parts_key, {"done": sorted(done)})
            if progress:
                progress(FLOW_STAGE * len(done) / max(len(codes), 1),
                         f"Rebuilding {len(done)}/{len(codes)} stocks at {', '.join(cps)}")

    run([c for c in codes if c not in done], WORKERS)
    if errors:
        if progress:
            progress(FLOW_STAGE * len(done) / max(len(codes), 1),
                     f"重试 {len(errors)} 只 · Retrying {len(errors)} stocks that didn't answer")
        _time.sleep(RETRY_PAUSE)
        http.reset_breakers()
        run(list(errors), max(4, WORKERS // 4))
    if len(errors) > max(2, MAX_MISSING * len(codes)):
        raise IncompleteRebuild(f"{len(errors)} of {len(codes)} stocks didn't answer ({next(iter(errors.values()))}). "
                                f"{len(done)} are saved and the next attempt continues from there.")
    if errors:
        out["notes"].append(f"{len(errors)} of {len(codes)} stocks couldn't be read and were left out.")
    return recs


def _nothing_qualified(out: dict, p: ScreenParams, reached: tuple[str, ...], spec: MarketSpec) -> dict:
    """No stock got past the first screen: a valid result, saved like any other, not a failure to retry."""
    empty = pd.DataFrame({"code": pd.Series(dtype=str), "name": pd.Series(dtype=str),
                          "passes": pd.Series(dtype=bool), "rules_met": pd.Series(dtype=int),
                          "score": pd.Series(dtype=float), "flow_at": pd.Series(dtype=str)})
    out["frames"] = {hh: empty.copy() for hh in reached}
    out["flow_checked"] = False
    out["notes"].append(f"No stock passed the first screen on {out['day']} (price change, turnover and market value "
                        "together), so nothing qualified. 当日没有股票通过第一轮筛选。")
    _save_finished(out, p, reached, spec)
    return out


def _save_finished(out: dict, p: ScreenParams, reached: tuple[str, ...], spec: MarketSpec) -> None:
    save_result(out, p, spec)
    if set(reached) == set(spec.checkpoints) and p == ScreenParams():
        archive.save(out, spec.mkt, p.to_dict())  # a finished session for the "Past sessions" list
        archive.write_report(out, spec.mkt, ranked(out, p, spec=spec), [lbl for _, lbl in rule_labels(p, spec)],
                             spec.index_name)


def _assemble(out: dict, rows: pd.DataFrame, quotes: dict, p: ScreenParams, idx: dict, reached: tuple[str, ...],
              spec: MarketSpec) -> dict:
    """Rules, score and ranking per checkpoint; save, and archive a finished session."""
    if rows.empty:
        out["notes"].append("No stock could be rebuilt for this session.")
        return out
    meta = pd.DataFrame([{"code": c, "name": q["name"], "board": q["board"], "is_st": q["is_st"],
                          "eod_pct": q["pct_change"]} for c, q in quotes.items()])
    rows = rows.drop(columns=[c for c in ("name", "board", "is_st", "eod_pct") if c in rows]).merge(meta, on="code")
    flow_known = bool(rows["main_net"].notna().any())
    out["flow_checked"] = flow_known
    for hh in reached:
        f = rows[rows["checkpoint"] == hh]
        f = score(apply_rules(f, p, idx.get(hh), spec, flow_known), idx.get(hh))
        out["frames"][hh] = f.sort_values(["rules_met", "score"], ascending=False).reset_index(drop=True)
    early = " / ".join(spec.checkpoints[:-1])
    if not flow_known:
        out["notes"].append("No main-fund flow source is reachable right now, so 'main funds flowing in' was not "
                            "checked (confidence: low).")
    elif (rows["flow_at"] == "end of day").any():
        out["notes"].append(f"Main-fund flow at {early} isn't available for this session from your network; "
                            "the session's end-of-day net inflow is used instead (confidence: medium).")
    if "flow_source" in rows and (rows["flow_source"] == "sina").any():
        n = rows.loc[rows["flow_source"] == "sina", "code"].nunique()
        out["notes"].append(f"Main-fund flow for {n} stocks is Sina's (East Money didn't answer): extra-large orders "
                            "only, a different measure.")
    if idx == {}:
        out["notes"].append(f"{spec.index_name} minute data unavailable - 'beats the market' could not be checked.")
    _save_finished(out, p, reached, spec)
    return out


def past_flows(codes: list[str], day: date, progress=None) -> tuple[dict, dict]:
    """A past session's end-of-day main-fund net inflow per stock.

    East Money's daily history first, one stock at a time (it drops connections under load - and it is the
    same definition as the live batch endpoint). Stocks it doesn't answer for stay unknown (Sina's history is no
    longer used: its figures measure something else - see realtime.main_flow)."""
    flows: dict[str, float] = {}
    sources: dict[str, str] = {}
    fails = 0
    for i, c in enumerate(codes):
        if fails >= 6:
            break  # blocked for now: don't spend minutes on timeouts
        try:
            res = eastmoney.daily_flow(c, 10)
            fails = 0
        except http.SourceUnavailable:
            fails += 1
            continue
        hit = res[res["date"] == day] if not res.empty else res
        if not hit.empty:
            flows[c], sources[c] = float(hit["main_net"].iloc[0]), "eastmoney"
        if progress and i % 20 == 0:
            progress(i / max(len(codes), 1), f"Main-fund flow {len(flows)}/{len(codes)}")
    # No Sina fallback: its daily figure measures something else (贵州茅台 on 23 Nov 2026: Sina -832M, East Money
    # +469M); a stock East Money's history doesn't answer for stays unknown and misses the money-flow rule.
    return flows, sources


def backfill(day: date, p: ScreenParams | None = None, spec: MarketSpec = CN,
             progress: Callable[[float, str], None] | None = None) -> dict:
    """Rebuild a finished A-share session after the feed has moved on (it must be one of the last five).

    The end-of-day facts that pick the candidates come from that session's volume book
    (results/cn/volumes/<date>.parquet); prices and volumes at each checkpoint from the 5-session
    minute series; main-fund flow from East Money's daily history (the session's end-of-day net
    inflow, flagged as such - exact at the close)."""
    if spec.mkt != "CN":
        raise ValueError("backfill is A-shares only (the volume books are A-shares)")
    p = p or ScreenParams()
    path = archive.RESULTS_DIR / "cn" / "volumes" / f"{day.isoformat()}.parquet"
    if not path.exists():
        raise FileNotFoundError(f"no volume book for {day} - build it with scripts/build_volume_book.py")
    from .symbols import board, is_st

    b = pd.read_parquet(path)
    if "float_shares" not in b or b["float_shares"].isna().all():
        raise ValueError(f"the {day} volume book has no float shares (rebuild it with scripts/strategy_lab.py books)")
    snap = pd.DataFrame({
        "code": b["code"], "name": b["name"], "price": b["close"], "prev_close": b["prev_close"],
        "open": b["open"], "high": b["high"], "low": b["low"], "volume": b["volume"], "amount": b["amount"],
        "pct_change": b["pct_change"], "turnover_rate": b["turnover_rate"], "float_shares": b["float_shares"],
        "float_mcap": b["close"] * b["float_shares"], "time": pd.Timestamp(f"{day} 15:00", tz="Asia/Shanghai")})
    snap["is_st"] = snap["name"].fillna("").map(is_st)
    snap["board"] = snap["code"].map(board)
    snap["suspended"] = snap["volume"].fillna(0) <= 0
    cps = spec.checkpoints
    minutes = past_minutes(day)
    out = {"day": day, "frames": {}, "index_pct": {}, "pending": [], "notes": [], "candidates": 0}
    idx = _index_pct(day, cps, spec, minutes)
    out["index_pct"] = idx
    cands = prefilter(snap, p)
    out["candidates"] = len(cands)
    quotes = {r["code"]: r for r in cands.to_dict("records")}
    codes = list(quotes)
    recs: list[dict] = []
    step = max(40, WORKERS * 3)
    for i in range(0, len(codes), step):
        chunk = codes[i:i + step]
        for res in http.pmap(lambda c: _stock_rows(c, quotes[c], day, cps, spec, minutes), chunk, workers=WORKERS):
            if isinstance(res, list):
                recs += res
        if progress:
            progress(min(i + step, len(codes)) / max(len(codes), 1),
                     f"Rebuilding {min(i + step, len(codes))}/{len(codes)} stocks for {day}")
    rows = pd.DataFrame(recs)
    if not rows.empty:
        flows, sources = past_flows(rows["code"].unique().tolist(), day, progress)
        rows["main_net"] = rows["code"].map(flows)
        rows["flow_source"] = rows["code"].map(sources)
        n_sina = sum(1 for v in sources.values() if v == "sina")
        missing = rows["main_net"].isna().groupby(rows["code"]).first().sum()
        if n_sina:
            out["notes"].append(f"Main-fund flow for {n_sina} stocks is Sina's (East Money's history didn't answer).")
        if missing:
            out["notes"].append(f"Main-fund flow unavailable for {int(missing)} stocks: they miss that rule.")
        rows["flow_at"] = np.where(rows["checkpoint"] == spec.close, "checkpoint", "end of day")
        rows.loc[rows["main_net"].isna(), "flow_at"] = None
        rows["amount_for_flow"] = rows["code"].map(dict(zip(b["code"], b["amount"])))
        rows["main_net"] = pd.to_numeric(rows["main_net"], errors="coerce")
    out["notes"].append(f"Rebuilt afterwards from {day}'s minute data and end-of-day volume book.")
    return _assemble(out, rows, quotes, p, idx, cps, spec)


def catch_up(lookback: int = archive.KEEP_SESSIONS - 1,
             progress: Callable[[float, str], None] | None = None) -> list[date]:
    """Rebuild any of the last `lookback` finished A-share sessions missing from the archive (the minute
    series only reaches five sessions back). Only sessions inside the rolling window: an older one would be
    pruned again at once (that loop cost 90 s a run). Builds a missing volume book first. Returns the days added."""
    from . import lab, tradingdays

    days, d = [], now_bj().date()
    for _ in range(lookback):
        d = tradingdays.previous_trading_day("CN", d)
        if d is None:
            break
        days.append(d)
    have = set(archive.sessions("CN"))
    redo = [x for x in days if x in have and _sina_flows(x) and _east_money_answers()]
    added = []
    for day in sorted([x for x in days if x not in have] + redo):
        path = archive.RESULTS_DIR / "cn" / "volumes" / f"{day.isoformat()}.parquet"
        if not path.exists() or "float_shares" not in pd.read_parquet(path).columns:
            books = lab.daily_books([pd.Timestamp(day)])
            if pd.Timestamp(day) not in books:
                log.warning("catch-up: no daily bars for %s", day)
                continue
            archive.save_volumes("CN", day, books[pd.Timestamp(day)])
        res = backfill(day, progress=progress)
        if res["frames"]:
            added.append(day)
    return added


def _sina_flows(day: date) -> bool:
    """Was this archived session rebuilt with Sina's flow because East Money refused? (Redo it when it answers.)"""
    f = archive.RESULTS_DIR / "cn" / f"{day.isoformat()}.json"
    try:
        return any("is Sina's" in n for n in json.loads(f.read_text(encoding="utf-8")).get("notes", []))
    except (OSError, ValueError):
        return False


def _east_money_answers() -> bool:
    try:
        return not eastmoney.daily_flow("sz000001", 2).empty
    except http.SourceUnavailable:
        return False


def latest_saved(spec: MarketSpec = CN, p: ScreenParams | None = None, on_or_before: date | None = None) -> dict | None:
    """The newest result already on disk or in the archive (no network) - what the page shows while a newer
    checkpoint is still being computed."""
    p = p or ScreenParams()
    h = _cache_key(date(2000, 1, 1), p, ("x",), spec).rsplit("_", 1)[1]
    prefix = "result_" + ("" if spec.mkt == "CN" else f"{spec.mkt.lower()}_")
    found: list[tuple[date, int, str]] = []
    for key in storage.list_keys("checkpoints", prefix):
        parts = key[len(prefix):].split("_")
        if len(parts) != 3 or parts[2] != h or not parts[0][:4].isdigit():
            continue
        d = date.fromisoformat(parts[0])
        found.append((d, len(parts[1].split("-")), key))
    if p == ScreenParams():
        found += [(d, len(spec.checkpoints), "archive") for d in archive.sessions(spec.mkt)]
    if spec.mkt == "CN" and sample.available() and p == ScreenParams():
        saved = sample.picks()
        if saved:
            found.append((saved["day"], len(saved["frames"]), "bundled"))
    found = [f for f in found if on_or_before is None or f[0] <= on_or_before]
    for d, _, key in sorted(found, reverse=True):
        if key == "archive":
            res = archive.load(spec.mkt, d)
        elif key == "bundled":
            res = {**sample.picks(), "source": "bundled"}
        else:
            meta, rows = storage.load_json("checkpoints", key), storage.load_frame("checkpoints", key)
            res = None if not meta or rows is None else {
                "day": d, "frames": {c: rows[rows["checkpoint"] == c].reset_index(drop=True)
                                     for c in meta["checkpoints"]},
                "index_pct": meta["index_pct"], "pending": [], "notes": meta["notes"],
                "candidates": meta["candidates"], "flow_checked": meta.get("flow_checked", True),
                "source": "saved"}
        if res and res.get("frames"):
            return res
    return None


def _attach_flow(rows: pd.DataFrame, day: date, spec: MarketSpec = CN) -> pd.DataFrame:
    """main_net at the checkpoint: capture value, East Money minute flow, else end-of-day (flagged)."""
    rows = rows.copy()
    rows["main_net"] = rows.get("main_net_at")
    rows["flow_at"] = np.where(rows["main_net"].notna(), "checkpoint", None)
    rows["amount_for_flow"] = rows["amount"]
    need = rows[rows["main_net"].isna()]["code"].unique().tolist()
    if not need:
        return rows
    minute_flow: dict[str, pd.DataFrame] = {}
    try:
        first = eastmoney.intraday_flow(need[0])
        if not first.empty and first["datetime"].dt.date.iloc[-1] == day:
            minute_flow[need[0]] = first
            for c, res in zip(need[1:], http.pmap(eastmoney.intraday_flow, need[1:], workers=8)):
                if isinstance(res, pd.DataFrame) and not res.empty:
                    minute_flow[c] = res
    except Exception as e:  # noqa: BLE001 - East Money often unreachable outside mainland China
        log.info("minute money flow unavailable: %s", e)
    for i, r in rows[rows["main_net"].isna()].iterrows():
        mf = minute_flow.get(r["code"])
        if mf is not None:
            at = mf[mf["datetime"].dt.time <= _hhmm(r["checkpoint"])]
            if not at.empty:
                rows.at[i, "main_net"] = float(at["main_net"].iloc[-1])
                rows.at[i, "flow_at"] = "checkpoint"
    still = rows[rows["main_net"].isna()]["code"].unique().tolist()
    if still:
        eod = realtime.main_flow(still)
        if not eod.empty:
            m = eod.set_index("code")["main_net"]
            mask = rows["main_net"].isna() & rows["code"].isin(m.index)
            rows.loc[mask, "main_net"] = rows.loc[mask, "code"].map(m)
            rows.loc[mask, "flow_at"] = "end of day"
            rows.loc[mask, "flow_source"] = rows.loc[mask, "code"].map(eod.set_index("code")["source"])
            # At 15:00 (the close) an end-of-day flow IS the checkpoint value.
            closed = day < now_bj().date() or now_bj().time() >= _hhmm(spec.close)
            at_close = mask & (rows["checkpoint"] == spec.close) & closed
            rows.loc[at_close, "flow_at"] = "checkpoint"
            # Compare an end-of-day flow with end-of-day value traded.
            amt = realtime.quotes(still).set_index("code")["amount"]
            rows.loc[mask, "amount_for_flow"] = rows.loc[mask, "code"].map(amt)
    rows["main_net"] = pd.to_numeric(rows["main_net"], errors="coerce")
    return rows


TIERS = {
    "A": "Met every rule at every checkpoint so far",
    "B": "Met every rule at the latest checkpoint",
    "C": "Met every rule earlier, not at the latest checkpoint",
    "D": "One rule narrowly missed at the latest checkpoint",
}


def close_miss(r: pd.Series, p: ScreenParams, spec: MarketSpec = CN) -> bool:
    """Is the single missed rule only narrowly missed? (A limit-up stock 'misses' +3-5% by a mile.)"""
    missed = [c for c, _ in rule_labels(p, spec) if not bool(r[c])]
    if len(missed) != 1:
        return False
    rule = missed[0]

    def near(v, lo, hi, tol):
        if pd.isna(v):
            return False
        return (lo is None or v >= lo - tol) and (hi is None or v <= hi + tol)

    if rule == "rule_not_st":
        return False  # ST is a hard exclusion
    if rule == "rule_pct":
        return near(r["pct_change"], p.pct_min, p.pct_max, 1.0)
    if rule == "rule_turnover":
        return near(r["turnover_rate"], p.turnover_min, p.turnover_max, 1.0)
    if rule == "rule_vr":
        return pd.notna(r["volume_ratio"]) and r["volume_ratio"] >= (p.volume_ratio_min or 0) - 0.2
    if rule == "rule_float_cap":
        lo = p.float_mcap_min_bn * 0.85 if p.float_mcap_min_bn is not None else None
        hi = p.float_mcap_max_bn * 1.15 if p.float_mcap_max_bn is not None else None
        return near(r["float_mcap"] / 1e9, lo, hi, 0)
    return True  # yes/no rules (cross, slopes, volume-price, inflow, beats market)


def ranked(result: dict, p: ScreenParams | None = None, top: int = 30, spec: MarketSpec = CN) -> pd.DataFrame:
    """One ranked list across checkpoints: tier first (persistence = reliability), then score.

    A needs every rule at every checkpoint reached (at least two). Tier D holds stocks one rule
    short at the latest checkpoint, and only when that rule was narrowly missed."""
    p = p or ScreenParams()
    frames = result["frames"]
    if not frames:
        return pd.DataFrame()
    cps = [c for c in spec.checkpoints if c in frames]
    latest = cps[-1]
    by_cp = {c: frames[c].set_index("code") for c in cps}
    passes = {c: set(by_cp[c].index[by_cp[c]["passes"].astype(bool)]) for c in cps}
    first = by_cp[cps[0]]
    rows = []
    for code in dict.fromkeys(code for c in reversed(cps) for code in by_cp[c].index):
        passed_at = [c for c in cps if code in passes[c]]
        r = next(by_cp[c].loc[code] for c in reversed(cps) if code in by_cp[c].index)
        if len(cps) >= 2 and len(passed_at) == len(cps):
            tier = "A"
        elif latest in passed_at:
            tier = "B"
        elif passed_at:
            tier = "C"
        elif code in by_cp[latest].index and close_miss(by_cp[latest].loc[code], p, spec):
            tier = "D"
        else:
            continue
        row = {"tier": tier, "code": code, **r.to_dict()}
        for c in cps:
            row[f"at_{c}"] = "✓" if code in passes[c] else ("·" if code in by_cp[c].index else "")
        if code in first.index:  # hindsight from the first checkpoint, never used for ranking
            row["after_first"] = first.loc[code].get("after", np.nan)
            row["after_first_label"] = first.loc[code].get("after_label", "")
        rows.append(row)
    out = pd.DataFrame(rows)
    if out.empty:
        return out
    out = out.sort_values(["tier", "score"], ascending=[True, False]).head(top).reset_index(drop=True)
    out.insert(0, "rank", range(1, len(out) + 1))
    out["confidence"] = np.where(out["flow_at"] == "end of day", "Medium", "High")
    if not result.get("flow_checked", True):
        out["confidence"] = "Low"
    return out
