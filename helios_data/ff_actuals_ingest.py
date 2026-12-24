"""Economic-calendar ACTUAL figures from Forex Factory, via a pay-per-event Apify actor (board Q14.10 / Q14.29 / Q22.19).

The free weekly feed (events_ingest, source 'ff_weekly') has forecasts but no actual figures, and the
Hugging Face archive (source 'ff_archive') stops on 7 Apr 2025. This fills the gap and keeps it current,
so the published-data "surprise" layer (actual against forecast) can join the economic-forces pull.

Actors (both read the public Forex Factory calendar; rows keep Forex Factory's own event titles):
  * scrapemint  (default from 10 Dec 2026): scrapemint/forexfactory-economic-calendar. Custom ranges of up
    to 30 days, released actuals with includeActuals. Pay per event: high impact $0.005, medium $0.002,
    first 2 rows of each run free (price list of 4 Dec 2026). A blocked run returns one row with
    blocked = true; that is treated as a failure and nothing stored is touched.
  * romajure    (24 Nov to 9 Dec 2026): romajure/economic-calendar, Forex Factory source. From about
    17 Nov 2026 it returned only ~2 events per fortnight (source-side breakage, board Q22.19). Kept as a
    fallback: --actor romajure, or FF_ACTUALS_ACTOR=romajure.
Every run passes a hard spending cap (maxTotalChargeUsd).

Rows go into econ_calendar with source = 'ff_actuals' (downstream: research.macro_surprise_src).
A window is replaced only when the new pull looks complete: an empty or blocked pull, or one with fewer
than half the actual figures already stored for that window, leaves the stored rows alone. (Before
10 Dec 2026 a degraded source could wipe good rows.)

The nightly run starts two days before the latest stored actual (at most 45 days back), so a gap after
an outage fills itself on the next good run and a normal night pulls only a few days.

Needs APIFY_TOKEN (GitHub secret, or .env locally). Never print the token.

    python -m helios_data.ff_actuals_ingest --test        # last full week: count, actuals and cost only
    python -m helios_data.ff_actuals_ingest --backfill    # 7 Apr 2025 to today
    python -m helios_data.ff_actuals_ingest               # nightly: from the last stored actual
"""
from __future__ import annotations

import argparse
import logging
import os
from datetime import date, timedelta

import pandas as pd
import requests

log = logging.getLogger("ff_actuals")

CURRENCIES = ["USD", "GBP", "EUR", "JPY", "AUD", "CNY"]      # the regions in the surprise layer
IMPACTS = ["high", "medium"]
BACKFILL_START = date(2025, 4, 7)
NIGHTLY_BACK_DAYS = 2                                        # re-read the last two days for late actuals
NIGHTLY_MAX_DAYS = 45                                        # never reach further back than this nightly
KEEP_RATIO = 0.5                                             # replace a window only if >= half its stored actuals come back
COLUMNS = ["event_date", "event_time_utc", "currency", "impact", "event", "actual", "forecast", "previous", "source"]


class SourceBlocked(RuntimeError):
    """The actor ran but Forex Factory blocked it; no data came back."""


def _run_url(actor_id: str) -> str:
    return f"https://api.apify.com/v2/acts/{actor_id}/run-sync-get-dataset-items"


def _apify_reason(r) -> str:
    """Apify's own error type and message (never the token: it travels in a header, not the URL)."""
    try:
        err = (r.json() or {}).get("error") or {}
    except ValueError:
        err = {}
    kind, msg = err.get("type") or "", err.get("message") or (r.text or "")[:200]
    return f"Apify HTTP {r.status_code}" + (f" {kind}" if kind else "") + (f": {msg}" if msg else "")


def _post(actor_id: str, token: str, body: dict, cap_usd: float) -> list[dict]:
    r = requests.post(_run_url(actor_id), params={"maxTotalChargeUsd": cap_usd, "timeout": 290},
                      headers={"Authorization": f"Bearer {token}"}, json=body, timeout=320)
    if r.status_code >= 400:
        # 402/403 = plan or usage limit, 401 = bad token: nothing useful will come back this run
        raise SourceBlocked(_apify_reason(r))
    return r.json()


def _utc(ts) -> pd.Timestamp | None:
    if ts is None or ts == "":
        return None
    if isinstance(ts, (int, float)):
        t = pd.Timestamp(ts, unit="ms" if ts > 1e12 else "s", tz="UTC")
    else:
        t = pd.Timestamp(ts)
        t = t.tz_localize("UTC") if t.tzinfo is None else t.tz_convert("UTC")
    return t.tz_localize(None)


# ---------------------------------------------------------------------------- scrapemint (default)
def fetch_scrapemint(token: str, start: date, end: date, cap_usd: float) -> list[dict]:
    body = {"range": "custom", "startDate": start.isoformat(), "endDate": end.isoformat(),
            "currencies": CURRENCIES, "impactLevels": IMPACTS, "includeActuals": True,
            "includeDetail": False, "maxEvents": 1000}
    return _post("scrapemint~forexfactory-economic-calendar", token, body, cap_usd)


def parse_scrapemint(items: list[dict]) -> pd.DataFrame:
    if any(e.get("blocked") for e in items):
        raise SourceBlocked("scrapemint: Forex Factory blocked the run (row with blocked = true)")
    if items and not any(e.get("actual") for e in items):
        fields = sorted({k for e in items[:50] for k in e})
        log.warning("scrapemint returned %d items but no 'actual' values; fields present: %s", len(items), ", ".join(fields))
    rows = []
    for e in items:
        if not e.get("title") or e.get("isAllDay") and not e.get("actual"):
            continue
        ts = _utc(e.get("timestamp"))
        if ts is None and e.get("date"):
            day = pd.Timestamp(e["date"]).date()
        elif ts is not None:
            day = ts.date()
        else:
            continue
        rows.append({"event_date": day, "event_time_utc": ts, "currency": e.get("currency"),
                     "impact": (e.get("impact") or "").lower(), "event": e.get("title"),
                     "actual": e.get("actual") or None, "forecast": e.get("forecast") or None,
                     "previous": e.get("previous") or None, "source": "ff_actuals"})
    return pd.DataFrame(rows, columns=COLUMNS)


def cost_scrapemint(df: pd.DataFrame) -> float:
    price = {"high": 0.005, "medium": 0.002}
    return round(max(0.0, sum(price.get(i, 0.001) for i in df["impact"]) - 2 * 0.002), 4) if len(df) else 0.0


# ---------------------------------------------------------------------------- romajure (fallback)
def fetch_romajure(token: str, start: date, end: date, cap_usd: float) -> list[dict]:
    body = {"sources": ["forexfactory"], "dateFrom": start.isoformat(), "dateTo": end.isoformat(),
            "currencies": CURRENCIES, "impact": IMPACTS, "includeDetails": False}
    return _post("romajure~economic-calendar", token, body, cap_usd)


def parse_romajure(items: list[dict]) -> pd.DataFrame:
    rows = []
    for e in items:
        if e.get("status") in ("unavailable", "empty") or not e.get("title"):
            continue                                    # status records from a failed source
        ts = _utc(e.get("datetimeUtc"))
        day = ts.date() if ts is not None else pd.Timestamp(e["date"]).date()
        rows.append({"event_date": day, "event_time_utc": ts, "currency": e.get("currency"),
                     "impact": (e.get("impact") or "").lower(), "event": e.get("title"),
                     "actual": e.get("actual") or None, "forecast": e.get("forecast") or None,
                     "previous": e.get("previous") or None, "source": "ff_actuals"})
    return pd.DataFrame(rows, columns=COLUMNS)


def cost_romajure(df: pd.DataFrame) -> float:
    return round(len(df) * 0.002, 4)


ACTORS = {
    "scrapemint": dict(fetch=fetch_scrapemint, parse=parse_scrapemint, cost=cost_scrapemint, window=30),
    "romajure": dict(fetch=fetch_romajure, parse=parse_romajure, cost=cost_romajure, window=62),
}
parse = parse_romajure          # kept for older callers and tests


# ---------------------------------------------------------------------------- storage
def ensure_table(con) -> None:
    con.execute("""CREATE TABLE IF NOT EXISTS econ_calendar (
      event_date DATE, event_time_utc TIMESTAMP, currency VARCHAR, impact VARCHAR, event VARCHAR,
      actual VARCHAR, forecast VARCHAR, previous VARCHAR, source VARCHAR)""")


def write(con, df: pd.DataFrame, start: date, end: date) -> int:
    """Replace the window's ff_actuals rows, but only if the new pull looks at least half as complete."""
    ensure_table(con)
    if df.empty:
        log.warning("no events for %s to %s; stored rows kept", start, end)
        return 0
    have = con.execute("""SELECT count(*) FROM econ_calendar WHERE source = 'ff_actuals'
                          AND event_date BETWEEN ? AND ? AND actual IS NOT NULL""", [start, end]).fetchone()[0]
    got = int(df["actual"].notna().sum())
    if have and got < KEEP_RATIO * have:
        log.warning("%s to %s: new pull has %d actuals against %d stored; looks degraded, stored rows kept",
                    start, end, got, have)
        return 0
    con.execute("DELETE FROM econ_calendar WHERE source = 'ff_actuals' AND event_date BETWEEN ? AND ?", [start, end])
    con.register("ffa_df", df)
    con.execute("INSERT INTO econ_calendar SELECT * FROM ffa_df")
    con.unregister("ffa_df")
    return len(df)


def windows(start: date, end: date, days: int = 30):
    d = start
    while d <= end:
        e = min(d + timedelta(days=days - 1), end)
        yield d, e
        d = e + timedelta(days=1)


def nightly_start(con, today: date) -> date:
    ensure_table(con)
    last = con.execute("""SELECT max(event_date) FROM econ_calendar
                          WHERE source = 'ff_actuals' AND actual IS NOT NULL""").fetchone()[0]
    if last is None:
        return today - timedelta(days=14)
    return max(last - timedelta(days=NIGHTLY_BACK_DAYS), today - timedelta(days=NIGHTLY_MAX_DAYS))


def run(con, token: str, start: date, end: date, cap_usd: float, fetch=None, actor: str = "romajure") -> dict:
    a_ = ACTORS[actor]
    fetch = fetch or a_["fetch"]
    total, actuals, spent, status = 0, 0, 0.0, "ok"
    for a, b in windows(start, end, a_["window"]):
        left = cap_usd - spent
        if left < 0.05:
            log.warning("spending cap reached before %s; stopping", a)
            status = "cap"
            break
        try:
            df = a_["parse"](fetch(token, a, b, round(left, 2)))
        except SourceBlocked as err:
            log.error("%s", err)
            status = "blocked"
            break
        spent += a_["cost"](df)
        n = write(con, df, a, b)
        total += n
        actuals += int(df["actual"].notna().sum()) if n else 0
        log.info("ff_actuals (%s) %s to %s: %d events, %d with actuals (about $%.2f so far)",
                 actor, a, b, len(df), int(df["actual"].notna().sum()), spent)
    return {"events": total, "actuals": actuals, "approx_cost_usd": round(spent, 2), "status": status}


def main(argv=None):
    from . import db
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    g = p.add_mutually_exclusive_group()
    g.add_argument("--test", action="store_true", help="last full Monday-Sunday week, to measure count and cost")
    g.add_argument("--backfill", action="store_true", help="7 Apr 2025 to today")
    p.add_argument("--cap", type=float, default=None, help="hard spending cap in USD for this run")
    p.add_argument("--actor", choices=sorted(ACTORS), default=None,
                   help="which Apify actor (default: FF_ACTUALS_ACTOR or scrapemint)")
    args = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    try:
        from dotenv import load_dotenv
        load_dotenv()
    except ImportError:
        pass
    token = os.getenv("APIFY_TOKEN")
    if not token:
        raise SystemExit("APIFY_TOKEN is not set (GitHub secret, or .env locally).")
    actor = args.actor or os.getenv("FF_ACTUALS_ACTOR") or "scrapemint"
    today = date.today()
    con = db.connect()
    if args.test:
        end = today - timedelta(days=today.weekday() + 1)          # last Sunday
        start, cap = end - timedelta(days=6), args.cap or 0.5
    elif args.backfill:
        start, end, cap = BACKFILL_START, today, args.cap or 40.0
    else:
        start, end, cap = nightly_start(con, today), today, args.cap or 1.0
    res = run(con, token, start, end, cap, actor=actor)
    con.close()
    print(f"ff_actuals ({actor}) {start} to {end}: {res['events']} events stored, {res['actuals']} with actuals, "
          f"about ${res['approx_cost_usd']:.2f}, status {res['status']}")
    no_actuals = res["events"] > 0 and res["actuals"] == 0 and (args.test or end - start >= timedelta(days=7))
    if res["status"] == "blocked" or no_actuals:
        raise SystemExit(2)                                         # shows as a failed step in Actions


if __name__ == "__main__":
    main()
