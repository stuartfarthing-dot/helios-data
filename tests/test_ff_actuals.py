from datetime import date

import duckdb

from helios_data import ff_actuals_ingest as fa

ITEM = {"source": "forexfactory", "title": "CPI y/y", "currency": "GBP", "datetimeUtc": "2026-11-12T07:00:00.000Z",
        "date": "2026-11-12", "impact": "high", "actual": "3.1%", "forecast": "3.0%", "previous": "2.9%"}


def test_parse_skips_status_records_and_maps_fields():
    df = fa.parse([ITEM, {"status": "unavailable", "message": "blocked"}])
    assert len(df) == 1
    row = df.iloc[0]
    assert row["event_date"] == date(2026, 11, 12) and row["source"] == "ff_actuals"
    assert (row["actual"], row["forecast"], row["currency"]) == ("3.1%", "3.0%", "GBP")


def test_rerun_replaces_window_and_respects_cap():
    con = duckdb.connect()
    calls = []

    def fake(token, a, b, cap):
        calls.append((a, b, cap))
        return [ITEM]

    fa.run(con, "t", date(2026, 11, 9), date(2026, 11, 15), cap_usd=1.0, fetch=fake)
    fa.run(con, "t", date(2026, 11, 9), date(2026, 11, 15), cap_usd=1.0, fetch=fake)
    n = con.execute("SELECT count(*) FROM econ_calendar WHERE source = 'ff_actuals'").fetchone()[0]
    assert n == 1                                   # second run replaced, no duplicates
    assert calls[0][2] == 1.0


def test_windows_cover_range_without_gaps():
    w = list(fa.windows(date(2025, 4, 7), date(2025, 8, 31), days=62))
    assert w[0][0] == date(2025, 4, 7) and w[-1][1] == date(2025, 8, 31)
    assert all((w[i + 1][0] - w[i][1]).days == 1 for i in range(len(w) - 1))


SM = {"eventId": "149224", "date": "2026-12-05", "time": "8:30am", "timestamp": "2026-12-05T13:30:00Z",
      "displayTimezone": "America/New_York", "currency": "USD", "impact": "high",
      "title": "Non-Farm Employment Change", "actual": "175K", "forecast": "200K", "previous": "236K"}


def test_scrapemint_parse_maps_fields_and_utc_time():
    df = fa.parse_scrapemint([SM, dict(SM, title="FOMC Member Speaks", actual=None, forecast=None, previous=None)])
    assert len(df) == 2
    r = df.iloc[0]
    assert r["event_date"] == date(2026, 12, 5) and str(r["event_time_utc"]) == "2026-12-05 13:30:00"
    assert (r["event"], r["actual"], r["forecast"], r["source"]) == ("Non-Farm Employment Change", "175K", "200K", "ff_actuals")


def test_scrapemint_epoch_timestamp():
    df = fa.parse_scrapemint([dict(SM, timestamp=1765027800)])
    assert str(df.iloc[0]["event_time_utc"]) == "2025-12-06 13:30:00"


def test_blocked_run_keeps_stored_rows():
    con = duckdb.connect()
    fa.run(con, "t", date(2026, 12, 1), date(2026, 12, 7), 1.0, fetch=lambda *a: [SM], actor="scrapemint")
    res = fa.run(con, "t", date(2026, 12, 1), date(2026, 12, 7), 1.0,
                 fetch=lambda *a: [{"blocked": True}], actor="scrapemint")
    assert res["status"] == "blocked"
    assert con.execute("SELECT count(*) FROM econ_calendar").fetchone()[0] == 1


def test_degraded_pull_does_not_wipe_window():
    con = duckdb.connect()
    good = [dict(SM, eventId=str(i), title=f"Event {i}") for i in range(10)]
    fa.run(con, "t", date(2026, 12, 1), date(2026, 12, 7), 1.0, fetch=lambda *a: good, actor="scrapemint")
    fa.run(con, "t", date(2026, 12, 1), date(2026, 12, 7), 1.0, fetch=lambda *a: good[:2], actor="scrapemint")
    assert con.execute("SELECT count(*) FROM econ_calendar").fetchone()[0] == 10
    fa.run(con, "t", date(2026, 12, 1), date(2026, 12, 7), 1.0, fetch=lambda *a: good[:8], actor="scrapemint")
    assert con.execute("SELECT count(*) FROM econ_calendar").fetchone()[0] == 8


def test_nightly_start_fills_gap_from_last_actual():
    con = duckdb.connect()
    assert fa.nightly_start(con, date(2026, 12, 10)) == date(2026, 11, 26)
    fa.run(con, "t", date(2026, 11, 23), date(2026, 11, 23), 1.0,
           fetch=lambda *a: [dict(SM, timestamp="2026-11-23T08:15:00Z")], actor="scrapemint")
    assert fa.nightly_start(con, date(2026, 12, 10)) == date(2026, 11, 21)
    assert fa.nightly_start(con, date(2027, 3, 1)) == date(2027, 3, 1) - fa.timedelta(days=45)


def test_scrapemint_windows_are_30_days():
    w = list(fa.windows(date(2025, 4, 7), date(2025, 8, 31), days=fa.ACTORS["scrapemint"]["window"]))
    assert all((b - a).days <= 29 for a, b in w)
