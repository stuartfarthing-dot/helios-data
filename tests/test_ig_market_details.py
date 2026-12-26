from datetime import date, datetime

import duckdb

from helios_data import ig_market_details as md

DETAIL = {"instrument": {"epic": "MT.D.KC.Month1.IP", "name": "Coffee (US$)", "type": "COMMODITIES",
                         "expiry": "MAR-27", "currencies": [{"code": "GBP"}], "marginFactor": 10,
                         "marginFactorUnit": "PERCENTAGE", "onePipMeans": "0.01", "valueOfOnePip": "1.00",
                         "expiryDetails": {"lastDealingDate": "2027-02-18T19:30"}},
          "dealingRules": {"minDealSize": {"unit": "POINTS", "value": 0.5}},
          "snapshot": {"bid": 293.1, "offer": 293.7, "marketStatus": "TRADEABLE"}}


def test_matching_prefers_undated_and_name_prefix():
    res = [{"epic": "a", "instrumentName": "Coffee Arabica", "expiry": "MAR-27", "instrumentType": "COMMODITIES"},
           {"epic": "b", "instrumentName": "Coffee Arabica", "expiry": "DFB", "instrumentType": "COMMODITIES"},
           {"epic": "c", "instrumentName": "Coffee Inc", "expiry": "DFB", "instrumentType": "SHARES"},
           {"epic": "d", "instrumentName": "London Coffee", "expiry": "MAR-27", "instrumentType": "COMMODITIES"}]
    assert [m["epic"] for m in md.matching(res, "Coffee")] == ["b", "a", "d"]


def test_parse_details_dated_and_spread():
    row = md.parse_details("COFFEE", DETAIL, date(2026, 12, 26), datetime(2026, 12, 26, 9))
    assert row["dated"] is True and row["min_deal_size"] == 0.5 and round(row["spread"], 2) == 0.6
    assert row["currency"] == "GBP" and row["last_dealing_date"] == "2027-02-18T19:30"


class _FakeIG:
    def search(self, term):
        return [{"epic": f"E.{term}", "instrumentName": term, "expiry": "DFB"}]

    def _req(self, method, path, version):
        class R:
            def json(self_inner):
                d = dict(DETAIL)
                d["instrument"] = dict(DETAIL["instrument"], epic=path.split("/")[-1], expiry="DFB")
                return d
        return R()


def test_update_writes_one_row_per_market(monkeypatch):
    monkeypatch.setattr(md, "_paced", lambda fn, *a, **k: fn(*a, **k))
    con = duckdb.connect()
    df = md.update(con, _FakeIG(), today=date(2026, 12, 26))
    assert len(df) == len(md.TERMS) and not df["dated"].any()
    assert con.execute("SELECT count(*) FROM ig_market_details").fetchone()[0] == len(md.TERMS)
