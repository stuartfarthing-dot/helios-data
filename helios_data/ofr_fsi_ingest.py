"""OFR Financial Stress Index, daily from 2000, into the warehouse table fred_series (board Q15.8).

The US Office of Financial Research publishes a daily, market-based index of systemic financial stress built
from 33 market variables (positive = stress above average, negative = below). Besides the headline index the
file carries its contributions by category (credit, equity valuation, funding, safe assets, volatility) and by
region (United States, other advanced economies, emerging markets). It is a free stand-in for the Goldman
Sachs Financial Conditions Index (proprietary), and complements the weekly NFCI and STLFSI4 already loaded
from FRED. Data are current to two business days before publication.

Each column is stored as its own series in fred_series, with ids prefixed OFR_ (for example OFR_FSI for the
headline). No key is needed. Safe to re-run: each run replaces the last 60 days (the OFR revises recent
values) unless --full is given.

    python -m helios_data.ofr_fsi_ingest            # update
    python -m helios_data.ofr_fsi_ingest --full     # reload full history
"""
from __future__ import annotations

import argparse
import io
import logging
import re
from datetime import timedelta

import pandas as pd
import requests

log = logging.getLogger("ofr_fsi")
URL = "https://www.financialresearch.gov/financial-stress-index/data/fsi.csv"
PREFIX = "OFR_"

SCHEMA = """
CREATE TABLE IF NOT EXISTS fred_series (
  series_id VARCHAR, d DATE, value DOUBLE, loaded_at TIMESTAMP DEFAULT current_timestamp,
  PRIMARY KEY (series_id, d)
);
"""


def series_id(column: str) -> str:
    """'OFR FSI' -> 'OFR_FSI'; 'Equity valuation' -> 'OFR_EQUITY_VALUATION'; 'Other advanced economies' -> ..."""
    slug = re.sub(r"[^A-Za-z0-9]+", "_", column.strip()).strip("_").upper()
    if slug in ("OFR_FSI", "FSI"):
        return "OFR_FSI"
    return slug if slug.startswith(PREFIX) else PREFIX + slug


def parse(text: str) -> pd.DataFrame:
    """Wide CSV (first column = date, one column per series) -> long frame (series_id, d, value)."""
    df = pd.read_csv(io.StringIO(text))
    if df.empty or df.shape[1] < 2:
        return pd.DataFrame(columns=["series_id", "d", "value"])
    date_col = df.columns[0]
    df[date_col] = pd.to_datetime(df[date_col], errors="coerce")
    df = df.dropna(subset=[date_col])
    long = df.melt(id_vars=[date_col], var_name="column", value_name="value")
    long["value"] = pd.to_numeric(long["value"], errors="coerce")
    long = long.dropna(subset=["value"])
    return pd.DataFrame({
        "series_id": long["column"].map(series_id),
        "d": long[date_col].dt.date,
        "value": long["value"].astype(float),
    }).drop_duplicates(subset=["series_id", "d"], keep="last")


def fetch(url: str = URL) -> str:
    r = requests.get(url, timeout=120, headers={"User-Agent": "helios-data (research)"})
    r.raise_for_status()
    return r.text


def write(con, df: pd.DataFrame, since=None) -> int:
    con.execute(SCHEMA)
    if since is not None:
        df = df[df["d"] >= since]
    if df.empty:
        return 0
    con.register("ofr_new", df)
    con.execute("""DELETE FROM fred_series f USING (SELECT series_id, min(d) AS d0 FROM ofr_new GROUP BY 1) n
                   WHERE f.series_id = n.series_id AND f.d >= n.d0""")
    con.execute("INSERT INTO fred_series (series_id, d, value) SELECT series_id, d, value FROM ofr_new")
    con.unregister("ofr_new")
    return len(df)


def update(con, full: bool = False, fetcher=fetch) -> int:
    con.execute(SCHEMA)
    df = parse(fetcher())
    since = None
    if not full:
        last = con.execute("SELECT max(d) FROM fred_series WHERE series_id = 'OFR_FSI'").fetchone()[0]
        since = (last - timedelta(days=60)) if last else None
    n = write(con, df, since)
    log.info("ofr_fsi: %s rows, %s series, to %s", n, df["series_id"].nunique(), df["d"].max() if len(df) else None)
    return n


def main(argv=None):
    from . import db
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--full", action="store_true", help="reload full history")
    args = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    try:
        from dotenv import load_dotenv
        load_dotenv()
    except ImportError:
        pass
    con = db.connect()
    n = update(con, full=args.full)
    con.close()
    if n == 0:
        log.warning("ofr_fsi: nothing new written")


if __name__ == "__main__":
    main()
