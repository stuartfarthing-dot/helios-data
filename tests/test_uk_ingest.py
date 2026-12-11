from datetime import date

import duckdb
import pytest

from helios_data import uk_ingest as uk

BOE_CSV = "DATE,IUDBEDR\n02 Jan 2026,3.75\n05 Nov 2026,4.00\n06 Nov 2026,4.00\n"
ONS_M = {"months": [{"date": "2026 SEP", "value": "3.5"}, {"date": "2026 OCT", "value": "3.6"}, {"date": "2026 NOV", "value": ""}],
         "quarters": [{"date": "2026 Q3", "value": "9.9"}]}
ONS_Q = {"months": [], "quarters": [{"date": "2026 Q2", "value": "0.2"}, {"date": "2026 Q3", "value": "0.1"}]}


def test_boe_url_dates_and_codes():
    u = uk.boe_url("IUDBEDR", date(2020, 1, 1), date(2026, 12, 11))
    assert "SeriesCodes=IUDBEDR" in u and "Datefrom=01/Jan/2020" in u and "Dateto=11/Dec/2026" in u


def test_parse_boe():
    df = uk.parse_boe(BOE_CSV, "IUDBEDR")
    assert list(df["series_id"].unique()) == ["BOE_IUDBEDR"]
    assert df.set_index("d").loc[date(2026, 11, 5), "value"] == 4.0


def test_boe_html_page_is_an_error():
    with pytest.raises(ValueError):
        uk.parse_boe("<html><body>Sorry</body></html>", "IUDBEDR")


def test_parse_ons_months_first_then_quarters():
    m = uk.parse_ons(ONS_M, "D7G7")
    assert len(m) == 2 and m.set_index("d").loc[date(2026, 10, 1), "value"] == 3.6
    q = uk.parse_ons(ONS_Q, "IHYQ")
    assert list(q["d"]) == [date(2026, 4, 1), date(2026, 7, 1)]


def test_update_skips_failures_and_is_idempotent():
    con = duckdb.connect()

    def fb(code):
        if code == "IUDSOIA":
            raise RuntimeError("down")
        return BOE_CSV.replace("IUDBEDR", code)

    def fo(cdid, ds=None):
        if cdid == "IHYQ":
            return ONS_Q if ds == "pn2" else {"quarters": [{"date": "2026 Q2", "value": "0.2"}]}
        return ONS_M

    r1 = uk.update(con, fetch_b=fb, fetch_o=fo)
    r2 = uk.update(con, fetch_b=fb, fetch_o=fo)
    assert r1["BOE_IUDSOIA"] is None and r1["BOE_IUDBEDR"] == 3
    assert r1 == r2
    n = con.execute("SELECT count(*) FROM fred_series WHERE series_id = 'ONS_D7G7'").fetchone()[0]
    assert n == 2
    assert con.execute("SELECT max(d) FROM fred_series WHERE series_id = 'ONS_IHYQ'").fetchone()[0] == date(2026, 7, 1)


def test_ons_urls_try_website_then_beta_api():
    a, b = uk.ons_urls("D7G7")
    assert a == "https://www.ons.gov.uk/economy/inflationandpriceindices/timeseries/d7g7/mm23/data"
    assert b.startswith("https://api.beta.ons.gov.uk/v1/data?uri=/economy/")
