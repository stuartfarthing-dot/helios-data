import duckdb

from helios_data import ofr_fsi_ingest as ofr

CSV = """Date,OFR FSI,Credit,Equity valuation,Funding,Safe assets,Volatility,United States,Other advanced economies,Emerging markets
2000-01-03,1.2,0.1,0.2,0.3,0.4,0.2,0.6,0.4,0.2
2000-01-04,1.1,0.1,0.2,0.2,0.4,0.2,0.5,0.4,0.2
2026-12-04,-1.5,-0.4,-0.3,,-0.2,-0.6,-0.9,-0.4,-0.2
"""


def test_series_ids():
    assert ofr.series_id("OFR FSI") == "OFR_FSI"
    assert ofr.series_id("Equity valuation") == "OFR_EQUITY_VALUATION"
    assert ofr.series_id("Other advanced economies") == "OFR_OTHER_ADVANCED_ECONOMIES"


def test_parse_long_and_drops_blanks():
    df = ofr.parse(CSV)
    assert set(df["series_id"]) >= {"OFR_FSI", "OFR_CREDIT", "OFR_UNITED_STATES"}
    assert len(df[df["series_id"] == "OFR_FSI"]) == 3
    assert len(df[df["series_id"] == "OFR_FUNDING"]) == 2          # the blank is dropped


def test_update_is_incremental_and_idempotent():
    con = duckdb.connect()
    n1 = ofr.update(con, full=True, fetcher=lambda: CSV)
    n2 = ofr.update(con, fetcher=lambda: CSV)                       # re-run replaces the last 60 days only
    assert n1 == 26 and n2 == 8
    assert con.execute("SELECT count(*) FROM fred_series").fetchone()[0] == 26
    assert con.execute("SELECT value FROM fred_series WHERE series_id='OFR_FSI' AND d='2026-12-04'").fetchone()[0] == -1.5
