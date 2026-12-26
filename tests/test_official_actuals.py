from datetime import date, datetime

import duckdb
import pandas as pd

from helios_data import official_actuals_ingest as oa


def calendar(rows):
    con = duckdb.connect()
    con.execute("""CREATE TABLE econ_calendar (event_date DATE, event_time_utc TIMESTAMP, currency VARCHAR,
                   impact VARCHAR, event VARCHAR, actual VARCHAR, forecast VARCHAR, previous VARCHAR, source VARCHAR)""")
    for r in rows:
        con.execute("INSERT INTO econ_calendar VALUES (?, ?, ?, ?, ?, NULL, ?, ?, 'ff_weekly')", r)
    return con


def monthly(values, start=(2025, 1)):
    y, m = start
    out = []
    for v in values:
        out.append({"d": date(y, m, 1), "value": v})
        y, m = (y, m + 1) if m < 12 else (y + 1, 1)
    return pd.DataFrame(out)


def test_formats_match_forex_factory():
    assert oa.fmt(0.25, "pct1") == "0.3%"            # half up, like the publishers
    assert oa.fmt(-0.149, "pct1") == "-0.1%"
    assert oa.fmt(92.0, "k0") == "92K"
    assert oa.fmt(219_600, "kcount") == "220K"
    assert oa.fmt(7_444, "m2") == "7.44M"
    assert oa.fmt(12.34, "lvl1") == "12.3"
    assert oa._fix_neg_zero(oa.fmt(-0.01, "pct1")) == "0.0%"


def test_fred_transformations():
    obs = monthly([100.0] * 12 + [103.0, 103.309])
    assert round(oa.fred_value(obs, "mom"), 3) == 0.3
    assert round(oa.fred_value(obs, "yoy"), 3) == 3.309
    assert oa.fred_value(monthly([159_000.0, 159_092.0]), "diff") == 92.0
    assert oa.fred_value(monthly([4.0, 4.1]), "level") == 4.1


def test_ons_reference_periods():
    cpi, earn, gdpq = oa.MAP[("GBP", "CPI y/y")], oa.MAP[("GBP", "Average Earnings Index 3m/y")], oa.MAP[("GBP", "Prelim GDP q/q")]
    assert oa.ons_ref_label(cpi, date(2026, 12, 16)) == "2026 NOV"
    assert oa.ons_ref_label(earn, date(2026, 12, 15)) == "2026 OCT"
    assert oa.ons_ref_label(oa.MAP[("GBP", "Unemployment Rate")], date(2026, 12, 15)) == "2026 SEP"   # Aug-Oct
    assert oa.ons_ref_label(cpi, date(2027, 1, 20)) == "2026 DEC"
    assert oa.ons_ref_label(gdpq, date(2026, 11, 12)) == "2026 Q3"
    assert oa.ons_ref_label(gdpq, date(2027, 2, 12)) == "2026 Q4"


def test_ons_waits_for_the_release_date():
    js = {"description": {"releaseDate": "2026-12-15T00:00:00.000Z"}, "months": [{"date": "2026 OCT", "value": "3.3"}]}
    assert oa.ons_value(js, "2026 OCT", date(2026, 12, 15)) == 3.3
    assert oa.ons_value(js, "2026 NOV", date(2026, 12, 15)) is None
    assert oa.ons_value(js, "2026 NOV", date(2027, 1, 19)) is None     # next release not out yet


def test_run_stores_official_rows_and_skips_unpublished():
    con = calendar([
        (date(2026, 12, 10), datetime(2026, 12, 10, 13, 30), "USD", "high", "CPI m/m", "0.2%", "0.4%"),
        (date(2026, 12, 10), datetime(2026, 12, 10, 13, 30), "USD", "high", "CPI m/m", "0.2%", "0.4%"),   # feed seen twice
        (date(2026, 12, 15), datetime(2026, 12, 15, 7, 0), "GBP", "high", "Average Earnings Index 3m/y", "3.4%", "3.6%"),
        (date(2026, 12, 16), datetime(2026, 12, 16, 7, 0), "GBP", "high", "CPI y/y", "3.7%", "3.6%"),
        (date(2026, 12, 22), datetime(2026, 12, 22, 15, 0), "USD", "high", "CB Consumer Confidence", "101.6", "103.3"),  # not covered
    ])

    def fred_obs(series, key, vintage):
        assert series == "CPIAUCSL" and vintage == date(2026, 12, 10)
        return monthly([300.0, 300.9], start=(2026, 10))

    def fred_vint(series, key, since):
        return {date(2026, 12, 10)}

    def ons(src, ds):
        if src.cdid == "KAC3":
            return {"description": {"releaseDate": "2026-12-15T00:00:00Z"}, "months": [{"date": "2026 OCT", "value": "3.3"}]}
        return {"description": {"releaseDate": "2026-11-18T00:00:00Z"}, "months": [{"date": "2026 OCT", "value": "3.6"}]}

    res = oa.run(con, "k", date(2026, 12, 1), date(2026, 12, 24), pause=0, fred_obs=fred_obs, fred_vint=fred_vint, ons=ons)
    assert res == {"events": 3, "stored": 2, "waiting": 1, "failed": 0}
    got = con.execute("""SELECT currency, event, actual, forecast, previous FROM econ_calendar
                         WHERE source = 'official' ORDER BY event_date""").fetchall()
    assert got == [("USD", "CPI m/m", "0.3%", "0.2%", "0.4%"), ("GBP", "Average Earnings Index 3m/y", "3.3%", "3.4%", "3.6%")]

    again = oa.run(con, "k", date(2026, 12, 1), date(2026, 12, 24), pause=0, fred_obs=fred_obs, fred_vint=fred_vint, ons=ons)
    assert again["events"] == 1                       # stored events are not looked up again
    assert con.execute("SELECT count(*) FROM econ_calendar WHERE source = 'official'").fetchone()[0] == 2


def test_no_vintage_on_release_day_means_wait_and_failures_are_counted():
    con = calendar([
        (date(2026, 12, 4), datetime(2026, 12, 4, 13, 30), "USD", "high", "Non-Farm Employment Change", "92K", "165K"),
        (date(2026, 12, 18), datetime(2026, 12, 18, 7, 0), "GBP", "medium", "Retail Sales m/m", "-0.3%", "0.7%"),
    ])

    def ons(src, ds):
        raise RuntimeError("ONS down")

    res = oa.run(con, "k", date(2026, 12, 1), date(2026, 12, 24), pause=0,
                 fred_obs=lambda *a: None, fred_vint=lambda *a: {date(2026, 11, 7)}, ons=ons)
    assert res == {"events": 2, "stored": 0, "waiting": 1, "failed": 1}


def test_nightly_start_from_feed_then_from_last_official():
    con = calendar([(date(2026, 11, 8), None, "USD", "high", "CPI m/m", None, None)])
    assert oa.nightly_start(con, date(2026, 12, 26)) == date(2026, 11, 8)
    con.execute("INSERT INTO econ_calendar VALUES ('2026-12-16', NULL, 'GBP', 'high', 'CPI y/y', '3.8%', '3.7%', '3.6%', 'official')")
    assert oa.nightly_start(con, date(2026, 12, 26)) == date(2026, 12, 9)
    assert oa.nightly_start(con, date(2027, 6, 1)) == date(2027, 4, 2)   # never more than 60 days back


RBA_H5 = "\r\n".join([
    "H5 LABOUR FORCE,,,",
    "Title,Employed persons,Unemployment rate,Unemployment rate",
    "Description,Employed; Persons,Unemployment rate; Persons,Unemployment rate; Persons",
    "Frequency,Monthly,Monthly,Monthly",
    "Type,Seasonally adjusted,Seasonally adjusted,Original",
    "Units,'000,Per cent,Per cent",
    ",,,",
    "Source,ABS 6202.0,ABS 6202.0,ABS 6202.0",
    "Publication date,17-Dec-2026,17-Dec-2026,17-Dec-2026",
    "Series ID,GLFSEPTPOPSA,GLFSURSA,GLFSURNSA",
    "31-Oct-2026,14800.0,4.9,4.8",
    "30-Nov-2026,14821.5,4.9,4.7",
])

EURO_JS = {"id": ["freq", "unit", "coicop18", "geo", "time"], "size": [1, 1, 1, 1, 2],
           "dimension": {"time": {"category": {"index": {"2026-10": 0, "2026-11": 1}}}},
           "value": {"0": 4.0, "1": 3.7}}


def test_rba_columns_by_title_and_values():
    cols = oa.parse_rba(RBA_H5)
    emp = oa.rba_column(cols, oa.MAP[("AUD", "Employment Change")])
    ur = oa.rba_column(cols, oa.MAP[("AUD", "Unemployment Rate")])
    assert (emp["id"], ur["id"]) == ("GLFSEPTPOPSA", "GLFSURSA")     # SA chosen over original
    day = date(2026, 12, 17)
    assert oa.fmt(oa.rba_value(emp, oa.MAP[("AUD", "Employment Change")], day), "k1") == "21.5K"
    assert oa.rba_value(ur, oa.MAP[("AUD", "Unemployment Rate")], day) == 4.9
    assert oa.rba_value(ur, oa.MAP[("AUD", "Unemployment Rate")], date(2027, 1, 21)) is None   # not published yet


def test_rba_no_match_lists_columns():
    try:
        oa.rba_column(oa.parse_rba(RBA_H5), oa.Rba("h5", titles=("wage price index",)))
    except ValueError as e:
        assert "GLFSURSA" in str(e)
    else:
        raise AssertionError("expected ValueError")


def test_rba_quarter_reference():
    gdp = oa.MAP[("AUD", "GDP q/q")]
    assert oa.rba_ref(gdp, date(2026, 12, 2)) == (2026, 9)
    assert oa.rba_ref(gdp, date(2027, 3, 3)) == (2026, 12)
    assert oa.rba_ref(oa.MAP[("AUD", "CPI m/m")], date(2026, 11, 25)) == (2026, 10)


def test_eurostat_flash_month():
    assert oa.euro_value(EURO_JS, date(2026, 12, 1)) == 3.7          # November flash
    assert oa.euro_value(EURO_JS, date(2026, 11, 3)) == 4.0          # October
    assert oa.euro_value(EURO_JS, date(2027, 1, 7)) is None          # December not in yet
