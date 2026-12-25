"""Sina's money flow as the website's stand-in when East Money refuses it: one list, one source - East Money's when
it answers for 90% of the stocks, otherwise Sina's for all of them; never on the GitHub job or the Strategy lab."""

from datetime import date
from unittest.mock import patch

import pandas as pd
import pytest

from stockrt import http, realtime, signals, sinaflow, storage
from stockrt.sources import eastmoney, sina

DAY = date(2026, 12, 25)
CODES = [f"sz{n:06d}" for n in range(300)]


@pytest.fixture
def sina_on(monkeypatch):
    """Sina allowed (as on the website), its answers made up, and the cache kept in memory."""
    store = {}
    monkeypatch.setattr(sinaflow, "ALLOWED", True)
    monkeypatch.setattr(storage, "load_json", lambda kind, key, max_age=None: store.get((kind, key)))
    monkeypatch.setattr(storage, "save_json", lambda kind, key, obj: store.__setitem__((kind, key), obj))
    rank = pd.DataFrame({"code": CODES + ["sh510330"], "main_net": [10.0] * 300 + [99.0],
                         "main_net_ratio": [2.0] * 301, "amount": [500.0] * 301})
    calls = {"rank": 0, "hist": []}

    def money_flow_rank():
        calls["rank"] += 1
        return rank

    def daily_flow(code, n=10):
        calls["hist"].append(code)
        # five earlier sessions of +1 each, and today's row (left out: today comes from the ranking)
        days = pd.bdate_range(end=pd.Timestamp(DAY), periods=6).date
        return pd.DataFrame({"date": days, "main_net": [1.0] * 5 + [50.0]})

    monkeypatch.setattr(sina, "money_flow_rank", money_flow_rank)
    monkeypatch.setattr(sina, "daily_flow", daily_flow)
    return calls


def _em_answers(share):
    """East Money answering for the first `share` of the stocks."""
    def rows(chunk):
        keep = [c for c in chunk if int(c[2:]) < share * len(CODES)]
        return [{"code": c, "main_net": 5.0, "source": "eastmoney"} for c in keep]
    return rows


def test_east_money_refusing_means_sina_for_the_whole_list(sina_on):
    with patch.object(eastmoney, "flow_rows", side_effect=_em_answers(0.5)), patch("time.sleep", lambda s: None):
        df = realtime.main_flow(CODES)
    assert len(df) == 300 and set(df["source"]) == {"sina"}         # not 150 of each: never mixed
    assert df["main_net"].eq(10.0).all() and "sh510330" not in set(df["code"])


def test_east_money_answering_keeps_east_money(sina_on):
    with patch.object(eastmoney, "flow_rows", side_effect=_em_answers(0.95)), patch("time.sleep", lambda s: None):
        df = realtime.main_flow(CODES)
    assert set(df["source"]) == {"eastmoney"} and len(df) == 285     # the other 15 stay unknown
    assert sina_on["rank"] == 0


def test_the_lab_and_the_github_job_never_use_sina(sina_on, monkeypatch):
    refuse = http.SourceUnavailable("refused")
    with patch.object(eastmoney, "flow_rows", side_effect=refuse), patch("time.sleep", lambda s: None):
        assert realtime.main_flow(CODES, sina_ok=False).empty                 # the Strategy lab
        monkeypatch.setattr(sinaflow, "ALLOWED", False)                       # the GitHub job
        assert realtime.main_flow(CODES).empty
    assert sina_on["rank"] == 0


def test_multi_day_sums_earlier_sessions_once_a_day(sina_on):
    d = sinaflow.multi_day(CODES[:3], DAY)
    assert d["main_net"].tolist() == [10.0] * 3
    assert d["main_net3"].tolist() == [12.0] * 3 and d["main_net5"].tolist() == [14.0] * 3   # today + 2 / + 4
    sinaflow.multi_day(CODES[:3], DAY)
    assert len(sina_on["hist"]) == 3                       # earlier sessions fetched once per stock and day
    assert sina_on["rank"] == 1                            # today's ranking shared for a few minutes


def test_signals_rank_with_sina_when_east_money_refuses(sina_on):
    with patch("stockrt.sources.eastmoney.push_patient", side_effect=http.SourceUnavailable("refused")), \
            patch("time.sleep", lambda s: None):
        f = signals.flows(CODES[:5], DAY)
        assert set(f["source"]) == {"sina"} and f["main_ratio"].eq(2.0).all() and f["main_net3"].eq(12.0).all()
        assert signals.flows(CODES[:5]).empty              # without the day (Sina's history needs it): unknown
