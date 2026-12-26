"""IG market details for commodity markets: minimum bet, dated or undated, spread, margin (board Q22.23).

Stuart 26 Dec 2026: the softs and grains cards (coffee, cocoa, sugar, wheat, corn, soybeans) need IG's
minimum bet and contract type before any learning position. Undated (cash) bets pay overnight funding;
dated (forward) bets carry the cost in the price, which matters for multi-week holds (H52).

Read-only: searches IG markets and reads each market's details. Nothing is traded.

    python -m helios_data.ig_market_details          # record today's details for every term below
    python -m helios_data.ig_market_details --show   # also print them
"""

from __future__ import annotations

import argparse
import logging
from datetime import datetime, timezone

import pandas as pd

from .ig_sentiment import _paced

log = logging.getLogger("ig_market_details")

# Helios card market -> IG search term. Up to MAX_PER_TERM matching markets are recorded per term
# (typically the undated bet plus the nearest dated contracts).
TERMS = {
    "COFFEE": "Coffee", "COCOA": "Cocoa", "SUGAR": "Sugar", "ZW=F": "Wheat", "ZC=F": "Corn",
    "SOYBEAN": "Soybean", "COTTON": "Cotton", "OJUICE": "Orange Juice", "NATGAS": "Natural Gas",
    "GASOIL": "Gas Oil", "LE=F": "Live Cattle", "HE=F": "Lean Hogs",
}
# Extra search terms tried when the first finds no commodity market (IG names vary: "London Cocoa",
# "Sugar No.11", "London Gas Oil", "Chicago Wheat").
ALT_TERMS = {"COCOA": ["London Cocoa", "NY Cocoa"], "SUGAR": ["Sugar No", "London Sugar"],
             "ZW=F": ["Chicago Wheat", "London Wheat"], "COTTON": ["Cotton No"], "OJUICE": ["Orange"],
             "GASOIL": ["Gasoil", "London Gas Oil"]}
MAX_PER_TERM = 4

SCHEMA = """
CREATE TABLE IF NOT EXISTS ig_market_details (
  as_of DATE, symbol VARCHAR, epic VARCHAR, name VARCHAR, instrument_type VARCHAR, expiry VARCHAR,
  dated BOOLEAN, min_deal_size DOUBLE, min_size_unit VARCHAR, currency VARCHAR, bid DOUBLE, offer DOUBLE,
  spread DOUBLE, margin_factor DOUBLE, margin_unit VARCHAR, one_pip_means VARCHAR, value_of_one_pip VARCHAR,
  last_dealing_date VARCHAR, market_status VARCHAR, fetched_at TIMESTAMP
);
"""
COLUMNS = ["as_of", "symbol", "epic", "name", "instrument_type", "expiry", "dated", "min_deal_size", "min_size_unit",
           "currency", "bid", "offer", "spread", "margin_factor", "margin_unit", "one_pip_means", "value_of_one_pip",
           "last_dealing_date", "market_status", "fetched_at"]


def matching(results: list[dict], term: str) -> list[dict]:
    """Commodity markets whose name contains the term, undated first, then by expiry as listed.
    Shares with similar names (Coffee Inc, Corning, Wheaton Precious Metals) are excluded by type."""
    t = term.lower()
    named = [m for m in results if t in (m.get("instrumentName") or "").lower()
             and (m.get("instrumentType") or "COMMODITIES") == "COMMODITIES"]
    named.sort(key=lambda m: 0 if m.get("expiry") in ("DFB", "-") else 1)
    return named[:MAX_PER_TERM]


def parse_details(symbol: str, d: dict, as_of, now) -> dict:
    ins, rules, snap = d.get("instrument") or {}, d.get("dealingRules") or {}, d.get("snapshot") or {}
    mds = rules.get("minDealSize") or {}
    cur = (ins.get("currencies") or [{}])[0]
    bid, offer = snap.get("bid"), snap.get("offer")
    expiry = ins.get("expiry")
    return {
        "as_of": as_of, "symbol": symbol, "epic": ins.get("epic"), "name": ins.get("name"),
        "instrument_type": ins.get("type"), "expiry": expiry, "dated": expiry not in (None, "", "-", "DFB"),
        "min_deal_size": mds.get("value"), "min_size_unit": mds.get("unit"), "currency": cur.get("code"),
        "bid": bid, "offer": offer, "spread": (offer - bid) if bid is not None and offer is not None else None,
        "margin_factor": ins.get("marginFactor"), "margin_unit": ins.get("marginFactorUnit"),
        "one_pip_means": ins.get("onePipMeans"), "value_of_one_pip": ins.get("valueOfOnePip"),
        "last_dealing_date": (ins.get("expiryDetails") or {}).get("lastDealingDate"),
        "market_status": snap.get("marketStatus"), "fetched_at": now,
    }


def update(con, ig, today=None) -> pd.DataFrame:
    con.execute(SCHEMA)
    today = today or datetime.now(timezone.utc).date()
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    rows = []
    for sym, term in TERMS.items():
        found = []
        for t in [term] + ALT_TERMS.get(sym, []):
            try:
                found = matching(_paced(ig.search, t), t)
            except Exception as e:
                log.warning("%s: search '%s' failed: %s", sym, t, e)
            if found:
                break
        if not found:
            log.warning("%s: no IG market found for '%s'", sym, term)
        for m in found:
            try:
                rows.append(parse_details(sym, _paced(ig._req, "GET", f"/markets/{m['epic']}", "3").json(), today, now))
            except Exception as e:
                log.warning("%s %s: details failed: %s", sym, m.get("epic"), e)
    if not rows:
        return pd.DataFrame(columns=COLUMNS)
    df = pd.DataFrame(rows, columns=COLUMNS)
    con.register("igmd_df", df)
    con.execute("DELETE FROM ig_market_details WHERE as_of = ?", [today])
    con.execute("INSERT INTO ig_market_details SELECT * FROM igmd_df")
    con.unregister("igmd_df")
    log.info("ig_market_details: %d markets recorded for %s", len(df), today)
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
        if args.show:
            print(df[["symbol", "epic", "name", "expiry", "min_deal_size", "spread", "currency"]].to_string(index=False))
        if df.empty:
            raise SystemExit(2)
    finally:
        ig.logout()


if __name__ == "__main__":
    main()
