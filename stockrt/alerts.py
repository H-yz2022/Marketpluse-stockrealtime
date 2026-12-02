"""Phone alerts through ntfy (https://ntfy.sh): free, no account and no key - the website posts a message to a
topic, and the ntfy app on the phone (Android / iPhone), or the ntfy web page, shows it as a notification.

Set up once: put a long random topic name in the app's secrets (NTFY_TOPIC = "..."; or the STOCKRT_NTFY_TOPIC
variable) and subscribe to the same name in the ntfy app. Anyone who knows the name can read the messages, so it
has to be hard to guess. Optional: NTFY_SERVER (default https://ntfy.sh), NTFY_LANG = "en" for English alerts.

What is sent (only by the website's own runs - never by the GitHub job or the desktop app):
    实时信号        stocks newly in the top ALERT_TOP of the buy or sell ranking with ALERT_MIN points or more
                   (every 10 minutes during the session; a stock at its limit-up is left out of the buy side
                   and one at its limit-down out of the sell side)
    主力暗中吸筹 / 低位吸筹 / 资金选股   stocks newly meeting every default condition
Each stock is sent once per list per day (the record of what was sent is in the cache folder).
"""

from __future__ import annotations

import logging
import os
from datetime import date

log = logging.getLogger(__name__)

SERVER = "https://ntfy.sh"
ALERT_TOP = 5            # the top 5 on each side of the signal ranking
ALERT_MIN = 70.0         # ... with at least 70 points
MAX_LINES = 8            # stocks listed in one message
SITE = "https://china-hk-markets.streamlit.app"


def _secret(name: str) -> str | None:
    v = os.environ.get(f"STOCKRT_{name}") or os.environ.get(name)
    if v:
        return v.strip()
    try:
        import streamlit as st

        v = st.secrets.get(name)
    except Exception:  # noqa: BLE001 - no secrets file (tests, the GitHub job)
        return None
    return str(v).strip() if v else None


def topic() -> str | None:
    return _secret("NTFY_TOPIC")


def english() -> bool:
    return (_secret("NTFY_LANG") or "").lower().startswith("en")


def enabled() -> bool:
    from . import sample

    return bool(topic()) and os.environ.get("STOCKRT_DESKTOP") != "1" and not sample.is_sample()


def send(title: str, message: str, tags: list[str] | None = None, priority: int = 3,
         click: str | None = SITE) -> str:
    """Post one notification. Returns "sent" or why not."""
    import requests

    tp = topic()
    if not tp:
        return "no topic"
    body = {"topic": tp, "title": title, "message": message, "tags": tags or [], "priority": priority}
    if click:
        body["click"] = click
    try:
        r = requests.post(_secret("NTFY_SERVER") or SERVER, json=body, timeout=15)
    except requests.RequestException as e:
        return f"error: {type(e).__name__}"
    return "sent" if r.ok else f"HTTP {r.status_code}"


def _key(day: date) -> str:
    return f"sent_{day.isoformat()}"


def sent(day: date) -> dict[str, list[str]]:
    from . import storage

    return storage.load_json("alerts", _key(day)) or {}


def notify_new(kind: str, day: date, items: list[tuple[str, str]], title: str, tags: list[str] | None = None,
               priority: int = 3) -> str | None:
    """Send the items (code, line) not yet sent today for this list, in one message. None when nothing is new
    or alerts are off; otherwise send()'s outcome (and only a sent message is remembered)."""
    from . import storage

    if not enabled() or not items:
        return None
    state = sent(day)
    done = set(state.get(kind, []))
    new = [(c, line) for c, line in items if c not in done]
    if not new:
        return None
    lines = [line for _, line in new[:MAX_LINES]]
    if len(new) > MAX_LINES:
        lines.append(f"… +{len(new) - MAX_LINES}")
    out = send(title, "\n".join(lines), tags=tags, priority=priority)
    if out == "sent":
        state[kind] = sorted(done | {c for c, _ in new})
        storage.save_json("alerts", _key(day), state)
    log.info("alert %s %s: %d new -> %s", kind, day, len(new), out)
    return out


def _name(row) -> str:
    return f"{row.get('name') or ''} {str(row['code'])[2:]}".strip()


def signal_alerts(res: dict) -> list[str]:
    """New entries in the top ALERT_TOP of a live ranking (buy and sell), with their points and reasons."""
    from . import signals

    if res.get("final", True):
        return []
    en = english()
    f, at = res["frame"], (res.get("computed") or "")[-5:]
    outs = []
    for side, rank, pts, why_col, flag, title, tags in (
            ("buy", "buy_rank", "buy", "buy_why", "limit_up", ("买入信号", "Buy signals"),
             ["chart_with_upwards_trend"]),
            ("sell", "sell_rank", "sell", "sell_why", "limit_down", ("卖出信号", "Sell signals"),
             ["chart_with_downwards_trend"])):
        # at its limit-up a stock can't be bought (at its limit-down, not sold): the next one takes its place
        ok = f[~f[why_col].fillna("").str.contains(flag)]
        top = ok.nsmallest(ALERT_TOP, rank)
        top = top[top[pts] >= ALERT_MIN]
        items = []
        for r in top.to_dict("records"):
            reasons = signals.why(r[why_col], lang_zh=not en)
            items.append((r["code"], f"{_name(r)} · {r[pts]:.0f}{' pts' if en else '分'} · {r['pct_change']:+.2f}% · "
                                     f"{reasons}"))
        out = notify_new(f"signals_{side}", res["day"], items, f"{title[1 if en else 0]} {at}", tags)
        if out:
            outs.append(f"{side}: {out}")
    return outs


def screen_alerts(kind: str, day: date, hits, label: tuple[str, str], when: str = "") -> str | None:
    """Stocks newly meeting every condition of a screen. `hits`: rows with code, name and pct_change."""
    en = english()

    def line(r: dict) -> str:
        pct = r.get("pct_change")
        return f"{_name(r)} · {pct:+.2f}%" if isinstance(pct, (int, float)) and pct == pct else _name(r)

    items = [(r["code"], line(r)) for r in hits.to_dict("records")]
    title = f"{label[1 if en else 0]} · {'new' if en else '新入选'} {when}".strip()
    return notify_new(kind, day, items, title, ["bell"])
