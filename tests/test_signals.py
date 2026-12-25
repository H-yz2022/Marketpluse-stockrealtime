"""实时信号: the buy / sell scores, the vectorised measures, the run and its record, the track record, and the
phone alerts."""

from datetime import date, datetime

import numpy as np
import pandas as pd
import pytest

from stockrt import alerts, archive, http, panel, sample, signals, storage
from stockrt.calendar import BJ

DAY = date(2026, 12, 2)          # a Wednesday
LOAD_JSON = storage.load_json    # (conftest stubs it for the trading calendar; the alert record needs the real one)


@pytest.fixture
def results(tmp_path, monkeypatch):
    monkeypatch.setattr(archive, "RESULTS_DIR", tmp_path / "results")
    monkeypatch.setattr(storage, "CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(sample, "is_sample", lambda: False)
    monkeypatch.setattr(signals, "screen_tags", lambda day: {})
    monkeypatch.setattr(storage, "load_json", LOAD_JSON)
    return tmp_path


def _frame(**over) -> pd.DataFrame:
    """Three stocks: strong (a), weak (b) and flat (c), with every column score() reads."""
    d = pd.DataFrame({
        "code": ["sh600001", "sh600002", "sz000003"], "name": ["强", "弱", "平"],
        "price": [11.0, 8.0, 10.0], "pct_change": [3.0, -4.0, 0.0], "volume_ratio": [2.5, 3.0, 1.0],
        "ma5": [10.6, 8.6, 10.0], "ma20": [10.0, 9.0, 10.0], "ma20_prev": [9.8, 9.3, 10.0], "ma60": [9.5, 9.5, 10.0],
        "high20": [11.1, 10.0, 10.5], "low20": [9.0, 8.2, 9.5], "chg5": [4.0, -9.0, 0.0], "chg20": [10.0, -15.0, 0.0],
        "main_net": [5e7, -6e7, 0.0], "main_ratio": [8.0, -12.0, 0.0], "main_net3": [9e7, -8e7, 0.0],
        "limit_up": False, "limit_down": False})
    return d.assign(**over)


def test_strong_stocks_score_high_to_buy_and_weak_ones_high_to_sell():
    d = signals.score(_frame()).set_index("code")
    a, b, c = d.loc["sh600001"], d.loc["sh600002"], d.loc["sz000003"]
    assert a["b_trend"] == 30 and a["b_flow"] == 30 and a["b_vol"] == 20 and a["b_pos"] == 20 and a["buy"] == 100
    assert b["s_trend"] == 30 and b["s_flow"] == 30 and b["s_vol"] == 20 and b["s_pos"] == 8 + 9
    assert a["buy_rank"] == 1 and b["sell_rank"] == 1 and c["buy"] < a["buy"] and c["sell"] < b["sell"]
    assert set(a["buy_why"].split(",")) == {"ma20", "ma5", "ma20up", "ma60", "high20", "inflow", "inflow3", "volume"}
    assert "heavy" in b["sell_why"] and "drop" in b["sell_why"] and "fall5" in b["sell_why"]
    assert signals.why("ma20,inflow") == "站上MA20 · 主力净流入"
    assert signals.why("ma20,inflow", lang_zh=False) == "above MA20 · main-fund inflow"
    # unknown money flow scores 0 there; a blow-off volume ratio is halved; a limit-up stock is flagged
    e = signals.score(_frame(main_ratio=np.nan, main_net3=np.nan, volume_ratio=8.0, limit_up=[True, False, False]))
    e = e.set_index("code")
    assert e.loc["sh600001", "b_flow"] == 0 and e.loc["sh600001", "b_vol"] == 10
    assert "limit_up" in e.loc["sh600001", "buy_why"]


def _panel(codes, n=70, end=date(2026, 12, 1)):
    dates = pd.bdate_range(end=end, periods=n)
    rows = []
    for k, c in enumerate(codes):
        close = np.linspace(10, 12, n) if k == 0 else np.linspace(12, 9, n)
        rows.append(pd.DataFrame({"code": c, "date": dates, "close": close, "high": close * 1.01,
                                  "low": close * 0.99}))
    return pd.concat(rows, ignore_index=True)


def _snap(codes, prices, prev, pct):
    return pd.DataFrame({"code": codes, "name": ["甲", "乙"], "price": prices, "prev_close": prev,
                         "pct_change": pct, "volume": 1e6, "amount": 1e7, "turnover_rate": 1.0,
                         "volume_ratio": 1.2, "float_mcap": 5e9, "time": pd.Timestamp(f"{DAY} 10:00")})


def test_measures_come_from_the_panel_with_ex_dividends_and_a_missing_session(monkeypatch):
    codes = ["sh600001", "sz000002"]
    df = _panel(codes)
    monkeypatch.setattr(panel, "_loaded", lambda: (df, {}))
    from stockrt import tradingdays

    prev = {DAY: date(2026, 12, 1), date(2026, 12, 1): date(2026, 11, 30)}
    monkeypatch.setattr(tradingdays, "previous_trading_day", lambda m, d: prev.get(d))
    # sz000002 went ex-dividend today: its previous close is 10% below the panel's last close
    snap = _snap(codes, [12.2, 8.2], [12.0, 9.0 * 0.9], [1.7, 1.2])
    notes: list = []
    d = signals.features(snap, DAY, notes).set_index("code")
    assert notes == []
    c1 = df[df.code == "sh600001"]["close"].to_numpy()
    assert d.loc["sh600001", "ma20"] == pytest.approx((c1[-19:].sum() + 12.2) / 20)
    assert d.loc["sh600001", "chg5"] == pytest.approx(100 * (12.2 / c1[-5] - 1))
    c2 = df[df.code == "sz000002"]["close"].to_numpy() * 0.9                 # adjusted to today's prices
    assert d.loc["sz000002", "ma20"] == pytest.approx((c2[-19:].sum() + 8.2) / 20)
    assert d.loc["sz000002", "low20"] == pytest.approx(c2[-20:].min() * 0.99)
    # the panel one session behind: yesterday's close comes from the quotes
    behind = df[df["date"] < pd.Timestamp("2026-12-01")]
    monkeypatch.setattr(panel, "_loaded", lambda: (behind, {}))
    notes = []
    d = signals.features(_snap(codes, [12.2, 8.2], [12.0, 9.0], [1.7, -8.9]), DAY, notes).set_index("code")
    assert "close taken from today's quotes" in notes[0]
    c1b = behind[behind.code == "sh600001"]["close"].to_numpy()
    assert d.loc["sh600001", "ma20"] == pytest.approx((c1b[-18:].sum() + 12.0 + 12.2) / 20)
    assert not d.loc["sz000002", "limit_down"] and d.loc["sz000002", "pct_change"] == -8.9
    assert signals.limit_pct("sz300750") == 20 and signals.limit_pct("bj920001") == 30
    assert signals.limit_pct("sh600519") == 10


def test_run_saves_records_and_keeps_the_last_live_ranking_without_money_flow(results, monkeypatch):
    feats = _frame().drop(columns=["main_net", "main_ratio", "main_net3"]).assign(
        prev_close=10.0, volume=1e6, amount=1e7, turnover_rate=1.0, float_mcap=5e9, above_ma20_pct=1.0)
    monkeypatch.setattr(signals, "features", lambda snap, day, notes: feats.copy())
    flow = _frame()[["code", "main_net", "main_ratio", "main_net3"]].assign(source="eastmoney")
    monkeypatch.setattr(signals, "flows", lambda codes, day=None: flow)
    snap = pd.DataFrame({"time": [pd.Timestamp(f"{DAY} 15:00")]})
    res = signals.run(DAY, snap, now=datetime(2026, 12, 2, 15, 9, tzinfo=BJ))
    assert res["final"] and signals.load(DAY)["final"]
    rec = signals.records()[0]
    assert rec["buy"][0] == "sh600001" and rec["sell"][0] == "sh600002" and rec["names"]["sh600001"] == "强"
    # live, with East Money answering for too few: an error (the page keeps the last ranking), nothing saved
    monkeypatch.setattr(signals, "flows", lambda codes, day=None: flow.head(1))
    with pytest.raises(http.SourceUnavailable):
        signals.run(DAY, snap.assign(time=pd.Timestamp(f"{DAY} 10:20")), now=datetime(2026, 12, 2, 10, 20, tzinfo=BJ))
    monkeypatch.setattr(signals, "flows", lambda codes, day=None: flow)
    live = signals.run(DAY, snap.assign(time=pd.Timestamp(f"{DAY} 10:20")),
                       now=datetime(2026, 12, 2, 10, 20, tzinfo=BJ))
    assert not live["final"] and len(signals.records()) == 1
    assert not signals.stale(live, datetime(2026, 12, 2, 10, 29, tzinfo=BJ))
    assert signals.stale(live, datetime(2026, 12, 2, 10, 31, tzinfo=BJ))
    assert signals.bucket(datetime(2026, 12, 2, 10, 27, tzinfo=BJ)) == "1020"
    assert signals.slots()[0] == "09:40" and signals.slots()[-1] == "14:50" and len(signals.slots()) == 23


def test_track_record_measures_the_picks_against_the_equal_weight_market():
    days = pd.bdate_range("2026-11-02", periods=8)
    closes = pd.DataFrame({"a": 10.0, "b": 10.0, "c": 10.0, "d": 10.0}, index=days)
    closes.loc[days[1]:, "a"] = 11.0          # a: +10% the day after the first session
    closes.loc[days[1]:, "d"] = 9.0           # d: -10%
    recs = [{"day": str(days[0].date()), "buy": ["a"], "sell": ["d"]},
            {"day": str(days[-1].date()), "buy": ["a"], "sell": ["d"]}]          # no next day yet: left out
    tr = signals.track_record(recs, closes)
    assert len(tr) == 1
    r = tr.iloc[0]
    assert r["buy_1"] == pytest.approx(0.10) and r["sell_1"] == pytest.approx(-0.10)
    assert r["market_1"] == pytest.approx(0, abs=1e-12)
    assert r["buy_5"] == pytest.approx(0.10)
    sm = signals.summary(tr, cost=0.002)
    assert sm["days"] == 1 and not sm["enough"]
    assert sm["buy_1"]["excess"] == pytest.approx(0.098) and sm["sell_1"]["excess"] == pytest.approx(-0.10)


def test_alerts_go_once_per_stock_per_list_per_day(results, monkeypatch):
    monkeypatch.delenv("STOCKRT_NTFY_TOPIC", raising=False)
    monkeypatch.delenv("NTFY_TOPIC", raising=False)
    monkeypatch.setattr(alerts, "_secret", lambda name: None)
    assert not alerts.enabled() and alerts.notify_new("dip", DAY, [("sh600001", "x")], "t") is None
    sent = []
    monkeypatch.setattr(alerts, "_secret", lambda name: {"NTFY_TOPIC": "test-topic"}.get(name))
    monkeypatch.setattr(alerts, "send", lambda title, msg, tags=None, priority=3: sent.append((title, msg)) or "sent")
    res = {"day": DAY, "computed": f"{DAY} 10:20", "final": False, "frame": signals.score(_frame())}
    assert alerts.signal_alerts(res) == ["buy: sent", "sell: sent"]
    assert sent[0][0] == "买入信号 10:20" and "强 600001 · 100分" in sent[0][1] and "站上MA20" in sent[0][1]
    assert sent[1][0] == "卖出信号 10:20" and "弱 600002" in sent[1][1]
    assert alerts.signal_alerts(res) == [] and len(sent) == 2                      # nothing new
    assert alerts.signal_alerts({**res, "final": True}) == []                     # the closing ranking: no alerts
    capped = signals.score(_frame(limit_up=[True, False, False], ma20=[10.0, 9.0, 9.0]))
    n = len(sent)
    alerts.signal_alerts({**res, "day": date(2026, 12, 3), "frame": capped})
    assert [t for t, _ in sent[n:]] == ["卖出信号 10:20"]                          # limit-up: no buy alert
    hits = pd.DataFrame({"code": ["sh600001", "sh600009"], "name": ["强", "新"], "pct_change": [1.0, np.nan]})
    assert alerts.screen_alerts("dip", DAY, hits, ("低位吸筹", "Buy the dip"), "10:30") == "sent"
    assert sent[-1] == ("低位吸筹 · 新入选 10:30", "强 600001 · +1.00%\n新 600009")
    assert alerts.screen_alerts("dip", DAY, hits, ("低位吸筹", "Buy the dip")) is None
    monkeypatch.setattr(alerts, "send", lambda *a, **k: "HTTP 500")
    assert alerts.screen_alerts("acc", DAY, hits, ("主力暗中吸筹", "x")) == "HTTP 500"
    assert "acc" not in alerts.sent(DAY)                                          # a failed send is retried later
    monkeypatch.setenv("STOCKRT_DESKTOP", "1")
    assert not alerts.enabled()


def test_a_closing_ranking_on_sinas_figures_is_not_recorded(results, monkeypatch):
    feats = _frame().drop(columns=["main_net", "main_ratio", "main_net3"]).assign(
        prev_close=10.0, volume=1e6, amount=1e7, turnover_rate=1.0, float_mcap=5e9, above_ma20_pct=1.0)
    monkeypatch.setattr(signals, "features", lambda snap, day, notes: feats.copy())
    flow = _frame()[["code", "main_net", "main_ratio", "main_net3"]].assign(source="sina")
    monkeypatch.setattr(signals, "flows", lambda codes, day=None: flow)
    snap = pd.DataFrame({"time": [pd.Timestamp(f"{DAY} 15:00")]})
    res = signals.run(DAY, snap, now=datetime(2026, 12, 2, 15, 9, tzinfo=BJ))
    assert res["final"] and any("from Sina" in n for n in res["notes"])
    assert signals.records() == []          # the track record stays East Money's (the GitHub job records the day)
