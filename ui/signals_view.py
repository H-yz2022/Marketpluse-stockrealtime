"""实时信号 - the buy / sell signal ranking of every A-share (stockrt.signals), its phone alerts (stockrt.alerts) and
its track record against the market.
"""

from __future__ import annotations

import time as time_mod

import pandas as pd
import streamlit as st

from stockrt import alerts, checkpoint, sample, signals
from stockrt.calendar import now_bj
from stockrt.export import to_csv_bytes
from ui.fmt import style_signed
from ui.i18n import day as fday
from ui.i18n import note, t, zh
from ui.progress import job_card

P = st.column_config
SHOW = 30
TEST_EVERY = 600            # seconds between test notifications (the page is public)
_last_test = {"at": 0.0}


def signals_key(day, part: str = "close") -> tuple:
    return ("signals", str(day), part)


def _runner():
    from ui.picks_view import job_runner

    return job_runner()


def _result() -> dict | None:
    """Today's ranking: live during the session (recomputed in the background when opened, at most every 10
    minutes, from 09:40), fixed after the close; before the first live run, the latest saved session."""
    now = now_bj()
    day = checkpoint.latest_session_day("CN")
    today = day == now.date()
    can_run = not today or now.time() >= signals.LIVE_FROM
    res = signals.load(day)
    if can_run and signals.stale(res, now):
        job = _runner().submit(signals_key(day, signals.bucket(now) if today else "close"), "signals",
                               {"day": str(day)}, front=True)
        if job.active or job.state == "failed":
            job_card(job, t("实时信号 · 正在打分", "Live signals · scoring"),
                     t("全市场均线、量比与主力资金", "Moving averages, volume ratio and main-fund flow, whole market"),
                     typical=30)
        res = signals.load(day) or res
    if res is None:
        older = [d for d in signals.days() if d < day]
        res = signals.load(older[0]) if older else None
        if today and not can_run:
            st.caption(t("今日第一次计算在北京时间 09:40 之后。" + ("先显示最近保存的交易日。" if res else ""),
                         "Today's first run is after 09:40 Beijing." + (" Showing the latest saved session." if res
                                                                       else "")))
    return res


def _tags(s: str) -> str:
    if not isinstance(s, str) or not s:
        return ""
    return " · ".join(signals.TAGS[k][0 if zh() else 1] for k in s.split(",") if k in signals.TAGS)


def _table(d: pd.DataFrame, side: str, file: str) -> None:
    pts, parts = (("buy", signals.BUY_PARTS) if side == "buy" else ("sell", signals.SELL_PARTS))
    names = dict(zip(parts, [t("趋势", "Trend"), t("资金", "Flow"), t("量能", "Volume"),
                             t("位置", "Position") if side == "buy" else t("跌势", "Fall")]))
    show = d.assign(why=d[f"{side}_why"].map(lambda s: signals.why(s, zh())), tag=d["tags"].map(_tags))
    cols = [f"{side}_rank", "code", "name", "price", "pct_change", pts, *parts, "main_ratio", "volume_ratio", "why",
            "tag"]
    cfg = {f"{side}_rank": P.NumberColumn("#", width="small"), "code": P.TextColumn(t("代码", "Code")),
           "name": P.TextColumn(t("名称", "Name")), "price": P.NumberColumn(t("现价", "Price"), format="%.2f"),
           "pct_change": P.NumberColumn(t("涨幅", "Change"), format="%+.2f%%"),
           pts: P.ProgressColumn(t("买入分", "Buy score") if side == "buy" else t("卖出分", "Sell score"),
                                 min_value=0, max_value=100, format="%.0f"),
           "main_ratio": P.NumberColumn(t("主力净占比", "Main net share"), format="%+.1f%%",
                                        help=t("今日主力（大单+特大单）净流入占成交额的比例（东方财富）。",
                                               "Today's main-fund (large + extra-large order) net inflow as a share "
                                               "of turnover (East Money).")),
           "volume_ratio": P.NumberColumn(t("量比", "Vol. ratio"), format="%.2f",
                                          help=t("今日成交量与过去5日同一时段平均的比值。",
                                                 "Today's volume against the last 5 sessions' at this time of day.")),
           "why": P.TextColumn(t("理由", "Why")), "tag": P.TextColumn(t("也在", "Also on"))}
    cfg |= {k: P.NumberColumn(f"{names[k]} /{v}", format="%.0f") for k, v in parts.items()}
    st.dataframe(style_signed(show[cols].head(SHOW), ["pct_change", "main_ratio"]), hide_index=True, height=420,
                 column_config=cfg)
    st.download_button(t("下载完整排名（CSV）", "Download the full ranking (CSV)"),
                       to_csv_bytes(show[cols].drop(columns=["why", "tag"])), file_name=file, mime="text/csv",
                       on_click="ignore", icon=":material/download:", key=f"dl_{file}")


def render() -> None:
    st.subheader(t("实时信号排名 · 买入 / 卖出", "Live signal ranking · buy / sell"), anchor=False)
    with st.container(border=True):
        st.markdown(t("**每只A股按固定规则打分（满分 100）**：趋势 30 · 主力资金 30 · 量能 20 · 位置 20。"
                      "买入分高 = 走势、资金和成交量同时偏强；卖出分高 = 同时偏弱。",
                      "**Every A-share scored by fixed rules (out of 100)**: trend 30 · main-fund flow 30 · "
                      "volume 20 · position 20. A high buy score means trend, money flow and volume are all strong; "
                      "a high sell score means they are all weak."))
        st.caption(t("交易时间内每 10 分钟更新（09:40 起），收盘后固定。这是规则信号，不是投资建议；"
                     "这些规则是否有效，见下方“历史表现”。",
                     "Updated every 10 minutes during the session (from 09:40), fixed after the close. These are "
                     "rule signals, not investment advice; whether the rules work is measured under "
                     "**Track record** below."))
    if sample.is_sample():
        st.caption(t("只使用实时数据——请在侧边栏打开 **实时数据**。",
                     "Runs on live data only - turn on **Live data** in the sidebar."))
        return
    from ui.screens_view import _past

    res = _past(_result(), signals.days(), signals.load, "sig_day")
    if res is not None:
        when = t("收盘后固定", "fixed after the close") if res["final"] else \
            t(f"实时，截至北京时间 {(res.get('computed') or '')[-5:]}（每 10 分钟更新）",
              f"live, as of {(res.get('computed') or '')[-5:]} Beijing (updated every 10 minutes)")
        st.caption(f":material/schedule: {fday(res['day'])} · {when}")
        f = res["frame"]
        c1, c2, c3 = st.columns([1, 1.2, 1.8])
        cap = c1.number_input(t("最低流通市值（亿元）", "Min. free float (¥ 100 million)"), min_value=0.0, value=0.0,
                              step=10.0, key="sig_cap")
        tradable = c2.toggle(t("排除涨跌停", "No limit moves"), value=True, key="sig_limit",
                             help=t("涨停时买不进，跌停时卖不出。", "A stock at its limit-up can't be bought; at its "
                                    "limit-down it can't be sold."))
        q = c3.text_input(t("查找股票（代码或名称）", "Find a stock (code or name)"), key="sig_find").strip()
        if cap > 0:
            f = f[f["float_mcap"].fillna(0) >= cap * 1e8]
        if q:
            hit = f[f["code"].str.contains(q, case=False) | f["name"].fillna("").str.contains(q, case=False)]
            st.dataframe(hit[["code", "name", "price", "pct_change", "buy", "buy_rank", "sell", "sell_rank"]].head(20),
                         hide_index=True, column_config={
                             "code": P.TextColumn(t("代码", "Code")), "name": P.TextColumn(t("名称", "Name")),
                             "price": P.NumberColumn(t("现价", "Price"), format="%.2f"),
                             "pct_change": P.NumberColumn(t("涨幅", "Change"), format="%+.2f%%"),
                             "buy": P.NumberColumn(t("买入分", "Buy score"), format="%.0f"),
                             "buy_rank": P.NumberColumn(t("买入排名", "Buy rank")),
                             "sell": P.NumberColumn(t("卖出分", "Sell score"), format="%.0f"),
                             "sell_rank": P.NumberColumn(t("卖出排名", "Sell rank"))})
        buy_tab, sell_tab = st.tabs([t("买入信号", "Buy signals"), t("卖出信号", "Sell signals")])
        with buy_tab:
            b = f[~f["buy_why"].fillna("").str.contains("limit_up")] if tradable else f
            _table(b.sort_values("buy_rank"), "buy", f"signals_buy_{res['day']}.csv")
        with sell_tab:
            s = f[~f["sell_why"].fillna("").str.contains("limit_down")] if tradable else f
            _table(s.sort_values("sell_rank"), "sell", f"signals_sell_{res['day']}.csv")
        with st.expander(t("评分规则", "How the points are given")):
            st.markdown(t(RULES_ZH, RULES_EN))
        st.caption(t(f":material/info: 给 {res.get('checked') or 0:,} 只非ST、当日交易的A股打分；主力资金查询了两边"
                     f"各前 {signals.FLOW_TOP} 名（共 {res.get('flow_checked') or 0:,} 只）。",
                     f":material/info: {res.get('checked') or 0:,} non-ST A-shares trading that day were scored; "
                     f"money flow was fetched for the top {signals.FLOW_TOP} on each side "
                     f"({res.get('flow_checked') or 0:,} stocks)."))
        for n in res.get("notes", []):
            st.caption(note(n))
    _alerts_box()
    _track_record()


RULES_ZH = """
| | 买入分 | 卖出分 |
|---|---|---|
| **趋势 30** | 站上MA20 10 · MA5在MA20上方 5 · MA20上行 5 · 站上MA60 5 · 距20日高点3%以内 5 | 跌破MA20 10 · MA5在MA20下方 5 · MA20下行 5 · 跌破MA60 5 · 跌破20日低点 5 |
| **资金 30** | 今日主力净流入占成交额比例（排名）最多 20 · 近3日主力净流入 10 | 今日主力净流出比例（排名）最多 20 · 近3日主力净流出 10 |
| **量能 20** | 量比 1 → 0 分，2.5 以上 → 20 分；量比超过 6 减半 | 只在今日下跌时：量比 1 → 0 分，2.5 以上 → 20 分（放量下跌） |
| **位置 / 跌势 20** | 今日上涨但涨幅小于 7% 10 · 近20日涨幅小于 25% 10 | 今日跌幅每 1% 计 2 分，最多 10 · 近5日跌幅每 1% 计 1 分，最多 10 |

主力资金为东方财富的大单+特大单净额（与其他页面相同）；东方财富不响应本网站服务器时（交易时段常见），改用新浪的超大单净额——整张榜单只用一个来源，说明中会注明；收盘后的固定结果与历史战绩只用东方财富。买入分与卖出分各自独立排名。
"""
RULES_EN = """
| | Buy score | Sell score |
|---|---|---|
| **Trend 30** | above MA20 10 · MA5 above MA20 5 · MA20 rising 5 · above MA60 5 · within 3% of the 20-session high 5 | below MA20 10 · MA5 below MA20 5 · MA20 falling 5 · below MA60 5 · under the 20-session low 5 |
| **Flow 30** | today's main-fund net inflow share of turnover (ranked) up to 20 · 3-day net inflow 10 | today's net outflow share (ranked) up to 20 · 3-day net outflow 10 |
| **Volume 20** | volume ratio 1 -> 0, 2.5 or more -> 20; halved above 6 | only when down today: volume ratio 1 -> 0, 2.5 or more -> 20 (falling on heavy volume) |
| **Position / fall 20** | up today but less than 7% 10 · 20-session change below 25% 10 | 2 points per 1% fall today, up to 10 · 1 point per 1% fall over 5 sessions, up to 10 |

Main funds are East Money's large + extra-large orders (as on the other screens); when East Money doesn't answer the website's server (common during the session), Sina's extra-large orders are used instead - one source for the whole ranking, named in the notes; the fixed ranking after the close and the track record are East Money's only. The two scores are ranked separately.
"""


def _alerts_box() -> None:
    with st.expander(t("手机通知（免费）", "Phone alerts (free)"), icon=":material/notifications:"):
        if alerts.topic():
            st.markdown(t("**已开启。** 本网站通过 ntfy 推送：", "**On.** This site pushes through ntfy:"))
            st.markdown(t(
                f"- **实时信号**：新进入买入或卖出前 {alerts.ALERT_TOP} 名、且得分 ≥ {alerts.ALERT_MIN:.0f} 的股票（每 10 分钟检查）\n"
                "- **主力暗中吸筹 / 低位吸筹 / 资金选股**：新满足全部默认条件的股票\n"
                "- 每只股票在每个名单中每天只通知一次。",
                f"- **Live signals**: stocks newly in the top {alerts.ALERT_TOP} of the buy or sell ranking with "
                f"{alerts.ALERT_MIN:.0f} points or more (checked every 10 minutes)\n"
                "- **Quiet accumulation / Buy the dip / Money flow**: stocks newly meeting every default condition\n"
                "- Each stock is sent once per list per day."))
            today = alerts.sent(now_bj().date())
            if today:
                st.caption(t("今日已通知：", "Sent today: ") + " · ".join(f"{k} {len(v)}" for k, v in today.items()))
            if st.button(t("发送测试通知", "Send a test notification"), icon=":material/send:", key="sig_test"):
                if time_mod.time() - _last_test["at"] < TEST_EVERY:
                    st.caption(t("10 分钟内只能发送一次测试通知。", "One test notification per 10 minutes."))
                else:
                    _last_test["at"] = time_mod.time()
                    out = alerts.send(t("测试通知", "Test notification"),
                                      t("本网站的手机通知已开启。", "This site's phone alerts are on."), ["white_check_mark"])
                    st.caption(t("已发送。", "Sent.") if out == "sent" else t(f"发送失败：{out}", f"Not sent: {out}"))
        else:
            st.markdown(t(
                "**未开启。** 免费设置（不需要账号）：\n"
                "1. 在手机上安装 **ntfy**（App Store / Google Play，免费）。\n"
                "2. 在 Streamlit 应用设置的 **Secrets** 中加入一行：`NTFY_TOPIC = \"一个很难猜的名字\"`。\n"
                "3. 在 ntfy 中订阅同一个名字。\n\n"
                "知道这个名字的人都能看到通知，所以要用长而随机的名字。",
                "**Off.** Free to set up (no account):\n"
                "1. Install **ntfy** on your phone (App Store / Google Play, free).\n"
                "2. In the Streamlit app's **Secrets**, add the line `NTFY_TOPIC = \"a hard-to-guess name\"`.\n"
                "3. Subscribe to the same name in ntfy.\n\n"
                "Anyone who knows the name can read the alerts, so use a long random one."))


@st.cache_data(ttl=1800, show_spinner=False)
def _track(stamp: tuple) -> tuple[pd.DataFrame, dict]:
    tr = signals.track_record()
    return tr, signals.summary(tr) if not tr.empty else {"days": 0, "enough": False}


def _track_record() -> None:
    from stockrt import panel

    with st.expander(t("历史表现（与全市场等权比较）", "Track record (against the equal-weight market)"),
                     icon=":material/query_stats:"):
        st.caption(t(f"每个交易日收盘时买入/卖出两边各前 {signals.TRACK_TOP} 名，持有到下一交易日收盘（以及5个交易日后），"
                     "与同期全部A股等权平均比较（策略实验室的主要基准）。买入一边扣除往返成本 0.202%。"
                     f"至少 {signals.MIN_DAYS} 个交易日后才能判断规则是否有效。",
                     f"Each session's closing top {signals.TRACK_TOP} on each side, held to the next close (and 5 "
                     "sessions later), against the equal-weight average of every A-share over the same days (the "
                     "Strategy lab's main benchmark). The buy side pays 0.202% round-trip costs. It takes at least "
                     f"{signals.MIN_DAYS} sessions to tell whether the rules work."))
        p = panel.path()
        recs = signals.records()
        tr, sm = _track((p.stat().st_mtime if p.exists() else 0, len(recs)))
        if tr.empty:
            st.caption(t(f"已记录 {len(recs)} 个交易日的收盘排名；结果在下一交易日收盘后出现。",
                         f"{len(recs)} sessions' closing rankings recorded so far; results appear after the next "
                         "session's close."))
            return
        c = st.columns(3)
        b1, s1 = sm.get("buy_1", {}), sm.get("sell_1", {})
        c[0].metric(t("已有结果的交易日", "Sessions with results"), f"{sm['days']} / {signals.MIN_DAYS}")
        c[1].metric(t("买入前10 · 次日超额（扣成本）", "Buy top 10 · next-day excess (after costs)"),
                    f"{100 * b1.get('excess', float('nan')):+.2f}%",
                    t(f"跑赢 {100 * b1.get('beat', 0):.0f}% 的交易日", f"beat the market on {100 * b1.get('beat', 0):.0f}%"
                      " of sessions"), delta_color="off")
        c[2].metric(t("卖出前10 · 次日超额", "Sell top 10 · next-day excess"),
                    f"{100 * s1.get('excess', float('nan')):+.2f}%",
                    t("越负说明卖出信号越有用", "the more negative, the more useful the sell signal"), delta_color="off")
        if not sm["enough"]:
            st.caption(t(f":material/hourglass_top: 只有 {sm['days']} 个交易日，样本太少，还不能下结论。",
                         f":material/hourglass_top: Only {sm['days']} sessions - too few to conclude anything yet."))
        show = tr.copy()
        for col in show.columns:
            if col != "day":
                show[col] = 100 * show[col]
        st.dataframe(show.sort_values("day", ascending=False), hide_index=True, column_config={
            "day": P.DateColumn(t("交易日", "Session")),
            "buy_1": P.NumberColumn(t("买入·次日", "Buy, next day"), format="%+.2f%%"),
            "sell_1": P.NumberColumn(t("卖出·次日", "Sell, next day"), format="%+.2f%%"),
            "market_1": P.NumberColumn(t("全市场·次日", "Market, next day"), format="%+.2f%%"),
            "buy_5": P.NumberColumn(t("买入·5日", "Buy, 5 sessions"), format="%+.2f%%"),
            "sell_5": P.NumberColumn(t("卖出·5日", "Sell, 5 sessions"), format="%+.2f%%"),
            "market_5": P.NumberColumn(t("全市场·5日", "Market, 5 sessions"), format="%+.2f%%")})
        st.caption(t("5日持有期互相重叠，其统计显著性会被高估。", "The 5-session holds overlap, which overstates their "
                     "statistical significance."))
