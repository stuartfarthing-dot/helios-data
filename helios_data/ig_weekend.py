"""IG weekend markets: the only live prices on weekend news (read-only).

IG makes its own prices on Saturday and Sunday (about 08:00 Saturday to 22:40 Sunday, UK time) for
Spot Gold, FTSE 100, Germany 40, Wall Street, US Tech 100, Hong Kong HS50 and three currency pairs.
They are IG's quotes (driven by its clients and the weekend news), not an exchange, so they read as
weekend sentiment: where the crowd thinks Monday will open.

Each run records, for every weekend market:
  bars (source 'ig_weekend', timeframe '1h', symbol 'WKD_<underlying>'): hourly mid prices
  ig_weekend_snap: the latest bid/offer, the change on the weekend so far, market status and the
                   share of IG clients long/short
  ig_weekend_markets: which IG epic was matched for each market (searched once, then reused)

    python -m helios_data.ig_weekend           # record now
    python -m helios_data.ig_weekend --show    # also print the snapshot

Nothing is traded. Requests are paced to stay inside IG's per-minute allowance.
"""

from __future__ import annotations

import argparse
import logging
from datetime import datetime, timezone

import pandas as pd

from .ig_sentiment import _paced, parse_sentiment

log = logging.getLogger("ig_weekend")
SOURCE = "ig_weekend"

# Weekend market name (as IG lists it) -> Helios underlying symbol
WEEKEND = {
    "Weekend Gold": "XAUUSD",
    "Weekend Wall Street": "US30",
    "Weekend US Tech 100": "NAS100",
    "Weekend UK 100": "UK100",
    "Weekend Germany 40": "GER40",
    "Weekend Hong Kong HS50": "HK50",
    "Weekend GBP/USD": "GBPUSD",
    "Weekend EUR/USD": "EURUSD",
    "Weekend USD/JPY": "USDJPY",
}
# IG also names some of these "Sunday ..." on older lists; tried if the first search finds nothing.
ALT_TERMS = {
    "Weekend Gold": ["Weekend Spot Gold", "Sunday Gold"],
    "Weekend UK 100": ["Weekend FTSE 100", "Sunday UK 100"],
    "Weekend Germany 40": ["Sunday Germany 40"],
    "Weekend Wall Street": ["Sunday Wall Street"],
    "Weekend GBP/USD": ["Sunday GBP/USD"],
    "Weekend EUR/USD": ["Sunday EUR/USD"],
    "Weekend USD/JPY": ["Sunday USD/JPY"],
}
FIRST_RUN_HOURS = 48

SCHEMA = """
CREATE TABLE IF NOT EXISTS ig_weekend_markets (
  name VARCHAR, symbol VARCHAR, epic VARCHAR, instrument_name VARCHAR, found_utc TIMESTAMP
);
CREATE TABLE IF NOT EXISTS ig_weekend_snap (
  fetched_utc TIMESTAMP, name VARCHAR, symbol VARCHAR, epic VARCHAR, market_status VARCHAR,
  bid DOUBLE, offer DOUBLE, mid DOUBLE, net_change DOUBLE, pct_change DOUBLE, high DOUBLE, low DOUBLE,
  long_pct DOUBLE, short_pct DOUBLE
);
"""


def pick_weekend(results: list[dict], term: str) -> dict | None:
    """The first market whose name starts with the term (case-insensitive)."""
    t = term.lower()
    for m in results:
        if (m.get("instrumentName") or "").lower().startswith(t):
            return m
    return None


def resolve(con, ig) -> dict[str, str]:
    """Weekend market name -> epic, from the table when known, otherwise by search (then stored)."""
    known = dict(con.execute("SELECT name, epic FROM ig_weekend_markets").fetchall())
    for name, sym in WEEKEND.items():
        if known.get(name):
            continue
        found = None
        for term in [name] + ALT_TERMS.get(name, []):
            try:
                found = pick_weekend(_paced(ig.search, term), term)
            except Exception as e:
                log.warning("search '%s' failed: %s", term, e)
            if found:
                break
        if not found:
            log.warning("%s: no IG weekend market found", name)
            continue
        con.execute("INSERT INTO ig_weekend_markets VALUES (?,?,?,?,?)",
                    [name, sym, found["epic"], found.get("instrumentName"),
                     datetime.now(timezone.utc).replace(tzinfo=None)])
        known[name] = found["epic"]
        log.info("%s -> %s (%s)", name, found["epic"], found.get("instrumentName"))
    return known


def hours_needed(last, now) -> int:
    if last is None:
        return FIRST_RUN_HOURS
    hrs = int((now.replace(tzinfo=None) - last).total_seconds() // 3600)
    return max(3, min(hrs + 2, FIRST_RUN_HOURS))


def snapshot_row(name: str, sym: str, epic: str, details: dict, now: datetime) -> dict:
    snap = details.get("snapshot") or {}
    bid, offer = snap.get("bid"), snap.get("offer")
    mid = (bid + offer) / 2 if bid is not None and offer is not None else (bid if bid is not None else offer)
    return {
        "fetched_utc": now.replace(tzinfo=None), "name": name, "symbol": sym, "epic": epic,
        "market_status": snap.get("marketStatus"), "bid": bid, "offer": offer, "mid": mid,
        "net_change": snap.get("netChange"), "pct_change": snap.get("percentageChange"),
        "high": snap.get("high"), "low": snap.get("low"),
        "market_id": (details.get("instrument") or {}).get("marketId"),
    }


def update(con, ig, now: datetime | None = None) -> pd.DataFrame:
    from . import db
    from .ig_ingest import prices_to_frame
    con.execute(SCHEMA)
    now = now or datetime.now(timezone.utc)
    epics = resolve(con, ig)
    rows = []
    for name, epic in epics.items():
        sym = WEEKEND.get(name)
        if not sym:
            continue
        try:
            details = _paced(ig._req, "GET", f"/markets/{epic}", "3").json()
            rows.append(snapshot_row(name, sym, epic, details, now))
            n = hours_needed(db.last_bar(con, SOURCE, f"WKD_{sym}", "1h"), now)
            resp = _paced(ig._req, "GET", f"/prices/{epic}", "3",
                          params={"resolution": "HOUR", "max": n, "pageSize": 0}).json()
            db.write_bars(con, SOURCE, f"WKD_{sym}", "1h", prices_to_frame(resp), note=epic)
        except Exception as e:
            log.warning("%s (%s): not recorded: %s", name, epic, e)
    if not rows:
        return pd.DataFrame()
    ids = ",".join(sorted({r["market_id"] for r in rows if r.get("market_id")}))
    sent = {}
    if ids:
        try:
            sent = parse_sentiment(_paced(ig._req, "GET", "/clientsentiment", "1", params={"marketIds": ids}).json())
        except Exception as e:
            log.warning("client sentiment not recorded: %s", e)
    for r in rows:
        r["long_pct"], r["short_pct"] = sent.get(r.pop("market_id", None), (None, None))
    df = pd.DataFrame(rows)[["fetched_utc", "name", "symbol", "epic", "market_status", "bid", "offer", "mid",
                             "net_change", "pct_change", "high", "low", "long_pct", "short_pct"]]
    con.register("wk_df", df)
    con.execute("INSERT INTO ig_weekend_snap SELECT * FROM wk_df")
    con.unregister("wk_df")
    log.info("ig_weekend: %d markets recorded", len(df))
    return df


def main(argv=None):
    from . import db
    from .ig_ingest import IG
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--show", action="store_true")
    args = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    ig = IG()
    ig.login()
    try:
        df = update(db.connect(), ig)
        if args.show and not df.empty:
            print(df.to_string(index=False))
    finally:
        ig.logout()


if __name__ == "__main__":
    main()
