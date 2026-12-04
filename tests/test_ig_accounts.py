from datetime import datetime, timezone

import duckdb

from helios_data import ig_accounts


class FakeIG:
    """Offline stand-in for the IG client: two accounts, the second unreadable."""

    def __init__(self):
        self.current_account = "SB1"
        self.switched = []

    def accounts(self):
        return {"accounts": [
            {"accountId": "SB1", "accountName": "Spread bet", "accountType": "SPREADBET", "status": "ENABLED",
             "preferred": True, "balance": {"balance": 100.0, "deposit": 5.0, "profitLoss": 1.0, "available": 95.0},
             "currency": "GBP"},
            {"accountId": "SD1", "accountName": "Share dealing", "accountType": "PHYSICAL", "status": "ENABLED",
             "preferred": False, "balance": {}, "currency": "GBP"},
        ]}

    def switch_account(self, acc):
        self.switched.append(acc)
        self.current_account = acc

    def _req(self, method, path, version="1", **kw):
        if self.current_account == "SD1":
            raise RuntimeError("IG GET %s -> 403: not available for this account type" % path)

        class R:
            def __init__(self, body):
                self.body = body

            def json(self):
                return self.body

        if path == "/history/activity":
            return R({"activities": [{"date": "2026-12-03T10:00:00", "epic": "X", "dealId": "D1", "type": "POSITION",
                                      "status": "ACCEPTED", "description": "Position opened", "channel": "WEB",
                                      "details": {"marketName": "Gold", "direction": "BUY", "size": 1, "level": 3700}}],
                      "metadata": {"paging": {}}})
        if path == "/history/transactions":
            return R({"transactions": []})
        if path == "/positions":
            return R({"positions": []})
        raise AssertionError(path)


def test_update_all_reads_each_account_and_skips_unreadable():
    con = duckdb.connect()
    ig = FakeIG()
    now = datetime(2026, 12, 4, 21, 0, tzinfo=timezone.utc)
    acc = ig_accounts.update_all(con, ig, days=7, now=now)
    assert list(acc["account_id"]) == ["SB1", "SD1"]
    assert list(acc["read_ok"]) == [True, False]
    assert ig.current_account == "SB1"  # switched back to where it started
    assert con.execute("SELECT account_id, market FROM ig_activity_all").fetchall() == [("SB1", "Gold")]
    # empty positions snapshot recorded for the readable account only
    assert con.execute("SELECT account_id, count(*) FROM ig_positions_all GROUP BY 1").fetchall() == [("SB1", 1)]
    assert con.execute("SELECT count(*) FROM ig_accounts").fetchone()[0] == 2
    # re-running the same window replaces rather than duplicates the deals
    ig_accounts.update_all(con, ig, days=7, now=now)
    assert con.execute("SELECT count(*) FROM ig_activity_all").fetchone()[0] == 1
