"""Sina's money flow: the website's stand-in when East Money refuses it (chosen by the user, 25 Dec 2026).

East Money's money-flow servers refuse the website's cloud server (in the US): on 25 Dec 2026 every in-session
run of 实时信号, 资金选股 and 低位吸筹 got 0 answers out of 800-1,900, while Sina answered at once. So when East
Money answers for less than EM_ENOUGH of the stocks asked, the WHOLE list uses Sina's figures instead - one list,
one measure (the two disagree too much to mix: on 26 Nov 2026 they agreed on the direction for 18 of the 30
most-traded stocks, correlation 0.14). The notes and the `source` column say which one was used.

Sina's measure, for every day alike: the net inflow of its extra-large orders (r0) - its whole-market ranking for
today (one pass of about 65 pages, ~20 s, shared by the jobs for SHARE_FOR seconds) and its per-stock daily
history for the sessions before (fetched once a day per stock and kept in the cache, since they don't change).
East Money's 主力 is extra-large + large orders, so Sina's figures run smaller and the thresholds read stricter.

The GitHub daily job never uses Sina (ALLOWED = False there): the published, fixed lists - which replace the
website's own after each close - and the Strategy lab stay East Money's.
"""

from __future__ import annotations

import logging
import os
import threading
from datetime import date

import pandas as pd

from . import http, storage

log = logging.getLogger(__name__)

ALLOWED = os.environ.get("STOCKRT_SINA_FLOW", "1") != "0"
EM_ENOUGH = 0.9           # East Money must answer for 90% of the stocks asked, or the list uses Sina's figures
SHARE_FOR = 300           # seconds one whole-market download serves the jobs that follow
KIND = "sinaflow"
_lock = threading.Lock()


def use_instead(asked: int, answered: int) -> bool:
    """Whether a list should use Sina's figures: East Money answered for too few of the stocks it was asked about."""
    return ALLOWED and asked > 0 and answered < EM_ENOUGH * asked


def today(max_age: float = SHARE_FOR) -> pd.DataFrame:
    """Today's extra-large-order net inflow for every A-share: code, main_net, main_net_ratio (% of today's
    turnover), amount. Kept on disk for `max_age` seconds, so 实时信号, 资金选股 and 低位吸筹 share one download."""
    from .sources import sina

    with _lock:
        saved = storage.load_json(KIND, "today", max_age=max_age)
        if saved:
            return pd.DataFrame(saved)
        d = sina.money_flow_rank()
        if d.empty:
            raise http.SourceUnavailable("sina: empty money-flow ranking")
        d = d[d["code"].str[:2].isin(["sh", "sz", "bj"])][["code", "main_net", "main_net_ratio", "amount"]]
        storage.save_json(KIND, "today", d.astype(object).where(d.notna(), None).to_dict("records"))
        return d.reset_index(drop=True)


def main_flow(codes: list[str]) -> pd.DataFrame:
    """Today's figure for `codes`, shaped like realtime.main_flow (source "sina")."""
    t = today()
    t = t[t["code"].isin(set(codes))]
    return pd.DataFrame({"code": t["code"], "main_net": t["main_net"], "main_net_ratio": t["main_net_ratio"],
                         "source": "sina"}).reset_index(drop=True)


def prior(codes: list[str], day: date, n: int = 4, workers: int = 8) -> dict[str, list[float]]:
    """Each stock's net inflow on the `n` sessions before `day`, oldest first (fewer for a new listing). Fetched
    once per stock and day; stocks Sina doesn't answer for are left out."""
    from .sources import sina

    key = f"hist_{day.isoformat()}"
    have: dict[str, list[float]] = storage.load_json(KIND, key) or {}
    todo = [c for c in codes if c not in have]
    if todo:
        def one(code: str) -> list[float] | None:
            h = sina.daily_flow(code, n + 2)
            if h.empty:
                return None
            h = h[h["date"] < day].sort_values("date").tail(n)
            return [float(x) for x in h["main_net"]]

        got = 0
        for c, res in zip(todo, http.pmap(one, todo, workers=workers)):
            if isinstance(res, list):
                have[c], got = res, got + 1
        log.info("sina history: %d of %d stocks fetched for %s", got, len(todo), day)
        storage.save_json(KIND, key, have)
    return {c: have[c] for c in codes if c in have}


def multi_day(codes: list[str], day: date) -> pd.DataFrame:
    """code, main_net (today), main_net_ratio (today, % of turnover), main_net3 and main_net5 (today plus the 2 / 4
    sessions before; None when the history is too short)."""
    t = main_flow(codes)
    hist = prior(t["code"].tolist(), day)

    def total(code: str, net: float, k: int) -> float | None:
        h = hist.get(code)
        return net + sum(h[-k:]) if h is not None and len(h) >= k else None

    t["main_net3"] = [total(c, v, 2) for c, v in zip(t["code"], t["main_net"])]
    t["main_net5"] = [total(c, v, 4) for c, v in zip(t["code"], t["main_net"])]
    return t


def note(asked: int, used: int) -> str:
    return (f"Money flow from Sina for {used:,} of {asked:,} stocks (East Money didn't answer this server): Sina's "
            "extra-large orders, a different measure from East Money's 主力 - the fixed list after the close is "
            "East Money's.")
