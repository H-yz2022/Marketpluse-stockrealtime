"""After the close: compute, save and publish the session (run by GitHub Actions on weekdays).

    python scripts/daily_update.py                       # what the scheduled job runs
    python scripts/daily_update.py --backfill 2026-10-09  # just rebuild one missed session

Every step checks what is already saved, so running it twice is harmless and fast. The workflow runs
it several times each afternoon (GitHub sometimes skips a scheduled run); whichever run comes first
does the work.

1. Volume book: every A-share's closing volume, from one whole-market snapshot - "yesterday" for the
   next session's auction and volume queries.
2. Front page (尾盘选股): today's A-share session at 14:00 / 14:30 / 15:00, and Hong Kong's once it
   has closed (16:10 Beijing).
3. Strategy lab: today's picks for every strategy, with the live-only checks (main-fund flow, auction
   volume), and the exits of earlier picks.
4. Catch-up: any of the last few sessions missing from the front page is rebuilt (the minute series
   reaches five sessions back); a session rebuilt with Sina's money flow is redone once East
   Money answers again.
5. 收盘选股 (成交量翻倍，突破压力位，换手率＞3%，站上牛熊线), 长线 (the long-term screen on closing data) and
   主力暗中吸筹 (its 09:35 and 13:30 checkpoints, from each stock's minute money flow), 资金选股 and 实时信号 (the
   closing buy / sell ranking, whose top picks are recorded for its track record); then the history panel - the
   last 130 sessions of every stock - so tomorrow's live updates download only intraday data.
6. Rolling window: the front page's Past sessions list grows slowly (the newest 5 sessions in full, older ones
   compacted to the ranked list, up to 60 sessions); the other screens keep 5 sessions and 5 volume books (the
   Strategy lab's log is kept whole: it is the test itself, and grows by a few MB a year).
7. job_log.json (what each run did, including errors) and manifest.json, which tells the website that new
   results are published.

Each step is independent: one failing doesn't stop the others (the exit code reports it).
"""

from __future__ import annotations

import argparse
import logging
import sys
import time
import traceback
from datetime import date
from datetime import time as dtime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from stockrt import (  # noqa: E402
    accumulation,
    archive,
    checkpoint,
    closescreen,
    dipbuy,
    flowpicks,
    lab,
    longterm,
    panel,
    realtime,
    signals,
    sinaflow,
    themes,
)
from stockrt.calendar import now_bj  # noqa: E402

ROLLING = (longterm, accumulation, dipbuy, flowpicks, signals)   # result folders kept to the rolling window
LOG: list[dict] = []   # written to results/job_log.json, so failures are visible without GitHub access


def step(name: str, fn) -> bool:
    t0 = time.time()
    print(f"== {name}", flush=True)
    try:
        out = fn()
        print(f"   ok in {time.time() - t0:,.0f}s: {out}", flush=True)
        LOG.append({"step": name, "ok": True, "seconds": round(time.time() - t0), "result": str(out)[:300]})
        return True
    except Exception as e:  # noqa: BLE001 - keep going, report at the end
        traceback.print_exc()
        print(f"   FAILED after {time.time() - t0:,.0f}s", flush=True)
        tb = traceback.format_exc().strip().splitlines()
        LOG.append({"step": name, "ok": False, "seconds": round(time.time() - t0),
                    "error": f"{type(e).__name__}: {str(e)[:300]}", "where": " | ".join(tb[-4:])[:600]})
        return False


def close_screens(now) -> str:
    """收盘选股 for every recent session that has a volume book and no list yet - today's from 16:00."""
    done = []
    for day in archive.sessions("CN")[:archive.KEEP_SESSIONS]:
        if day in archive.screen_days():
            continue
        if day == now.date() and now.time() < dtime(16, 0):
            continue
        if day not in archive.volume_days("CN"):
            continue
        res = closescreen.run(day)
        done.append(f"{day}: {int(closescreen.apply(res['frame']).passes.sum()) if not res['frame'].empty else 0} "
                    f"of {res['shortlisted']}")
    return "; ".join(done) or "up to date"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--force", action="store_true", help="run even before today's close")
    ap.add_argument("--workers", type=int, default=24)
    ap.add_argument("--backfill", type=date.fromisoformat, metavar="YYYY-MM-DD",
                    help="only rebuild this past A-share session for the front page (one of the last five)")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    sinaflow.ALLOWED = False    # the published lists and the Strategy lab are East Money's (it answers here)
    if args.backfill:
        res = checkpoint.backfill(args.backfill)
        print(f"{args.backfill}: checkpoints {list(res['frames'])}; " + " ".join(res["notes"]))
        return 0 if res["frames"] else 1
    now = now_bj()
    session = checkpoint.latest_session_day("CN")
    if not args.force and session == now.date() and now.time() < dtime(15, 2):
        print(f"{now:%Y-%m-%d %H:%M} Beijing: today's A-share session hasn't closed yet - nothing to do.")
        return 0
    ok = True
    snap = {}

    def cn_snapshot():
        if "cn" not in snap:
            snap["cn"] = realtime.market_snapshot("CN")
        return snap["cn"]

    ok &= step("Volume book", lambda: archive.save_volumes_from_snapshot("CN", cn_snapshot()) or "already saved")

    def front(mkt: str):
        spec = checkpoint.SPECS[mkt]
        s = cn_snapshot() if mkt == "CN" else realtime.market_snapshot(mkt)
        day = checkpoint.session_day(s)
        if day in archive.sessions(mkt):
            return f"{day} already saved"
        res = checkpoint.evaluate(s, spec=spec)
        if not res["frames"]:  # nothing rebuilt: say why in the job log instead of passing silently
            raise RuntimeError(f"{res['day']}: " + ("; ".join(res["notes"]) or f"pending {res.get('pending')}"))
        return f"{res['day']} checkpoints {list(res['frames'])}"

    ok &= step("Front page, A-shares", lambda: front("CN"))
    hk_session = checkpoint.latest_session_day("HK")
    if hk_session < now.date() or now.time() >= dtime(16, 12):  # Hong Kong's closing auction ends 16:10
        ok &= step("Front page, Hong Kong", lambda: front("HK"))
    ok &= step("Strategy lab", lambda: lab.update(workers=args.workers))
    ok &= step("Catch up missed sessions", lambda: [str(d) for d in checkpoint.catch_up()] or "none missing")
    ok &= step("After-close screen (16:00)", lambda: close_screens(now_bj()))

    def long_term():
        day = checkpoint.session_day(cn_snapshot())
        if longterm.load(day) is not None:
            return f"{day} already saved"
        res = longterm.run(day, cn_snapshot(), workers=args.workers)
        return f"{day}: {int(longterm.apply(res['frame']).passes.sum())} of {res['shortlisted']}"

    def dip():
        day = checkpoint.session_day(cn_snapshot())
        saved = dipbuy.load(day)
        unknown = saved is not None and any(n.startswith("Money flow unknown") for n in saved["notes"])
        if saved is not None and saved["final"] and not unknown:
            return f"{day} already saved"
        res = dipbuy.run(day, cn_snapshot(), workers=args.workers)
        return f"{day}: {int(dipbuy.apply(res['frame']).passes.sum())} of {res['shortlisted']}"

    def money_flow():
        day = checkpoint.session_day(cn_snapshot())
        saved = flowpicks.load(day)
        unknown = saved is not None and any(n.startswith("Money flow unknown") for n in saved["notes"])
        if saved is not None and saved["final"] and not unknown:
            return f"{day} already saved"
        # The website's run may have left some money flow unknown (East Money refuses it at times; it answers
        # here): computed again, and the published copy replaces the website's.
        res = flowpicks.run(day, cn_snapshot(), workers=args.workers)
        hits = int(flowpicks.apply_basic(res["frame"]).passes.sum())
        return f"{day}: {hits} basic+advanced; " + " ".join(res["notes"])

    def signal_ranking():
        day = checkpoint.session_day(cn_snapshot())
        saved = signals.load(day)
        unknown = saved is not None and any(n.startswith("Money flow unknown") for n in saved["notes"])
        if saved is not None and saved["final"] and not unknown:
            return f"{day} already saved"
        res = signals.run(day, cn_snapshot())           # also records the session's closing top picks
        return f"{day}: {res['checked']} stocks scored; " + " ".join(res["notes"])

    def concept_map():
        if not themes.stale(now.date()):
            return f"fresh (updated {themes.updated()}; weekly)"
        res = themes.refresh()
        return f"{res['boards']} concepts, {res['rows']:,} companies-in-concepts"

    def morning_accumulation():
        day = checkpoint.session_day(cn_snapshot())
        if accumulation.load(day) is not None:
            return f"{day} already saved"
        res = accumulation.compute(day, cn_snapshot(), accumulation.CHECKPOINTS, workers=12)
        accumulation.save(res)
        hits = 0
        if not res["frame"].empty:
            hits = int((accumulation.apply(res["frame"], accumulation.CHECKPOINTS).hits > 0).sum())
        return f"{day}: {hits} of {res['candidates']}"

    def history_panel():
        day = checkpoint.session_day(cn_snapshot())
        if (panel.last_day() or day) >= day and panel.path().exists():
            return f"up to {panel.last_day()}"
        codes = realtime.universe("CN")["code"].tolist()
        return panel.save(panel.build(codes, day, workers=args.workers))

    ok &= step("长线 (after the close)", long_term)
    ok &= step("低位吸筹 (after the close)", dip)
    ok &= step("Concept map (weekly)", concept_map)
    ok &= step("资金选股 (after the close)", money_flow)
    ok &= step("实时信号 (closing ranking)", signal_ranking)
    ok &= step("主力暗中吸筹 (09:35 and 13:30)", morning_accumulation)
    ok &= step("History panel (for tomorrow's live updates)", history_panel)
    ok &= step("Rolling window", lambda: f"{len(archive.prune_sessions('CN')) + len(archive.prune_sessions('HK'))} "
                                         f"session files, {len(archive.prune_volumes('CN'))} volume books and "
                                         f"{len(archive.prune_screens())} screen files, "
                                         f"{sum(len(m.prune()) for m in ROLLING)} other "
                                         "files removed")
    archive.write_index()
    archive.write_job_log(LOG, now_bj())
    ok &= step("Manifest", lambda: archive.write_manifest(now_bj()))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
