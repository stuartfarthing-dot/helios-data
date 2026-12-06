from datetime import datetime, timezone

from helios_data import ig_weekend


def test_pick_weekend_matches_name_start():
    results = [{"epic": "A", "instrumentName": "Spot Gold"}, {"epic": "B", "instrumentName": "Weekend Gold"}]
    assert ig_weekend.pick_weekend(results, "Weekend Gold")["epic"] == "B"
    assert ig_weekend.pick_weekend(results, "Weekend Silver") is None


def test_hours_needed():
    now = datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc)
    assert ig_weekend.hours_needed(None, now) == ig_weekend.FIRST_RUN_HOURS
    assert ig_weekend.hours_needed(datetime(2026, 12, 6, 9, 0), now) == 5
    assert ig_weekend.hours_needed(datetime(2026, 11, 1), now) == ig_weekend.FIRST_RUN_HOURS


def test_snapshot_row():
    details = {"snapshot": {"bid": 3790.0, "offer": 3791.0, "marketStatus": "TRADEABLE", "netChange": 12.0,
                            "percentageChange": 0.32, "high": 3795.0, "low": 3770.0},
               "instrument": {"marketId": "GOLDWKD"}}
    r = ig_weekend.snapshot_row("Weekend Gold", "XAUUSD", "E", details, datetime(2026, 12, 6, tzinfo=timezone.utc))
    assert r["mid"] == 3790.5 and r["market_status"] == "TRADEABLE" and r["market_id"] == "GOLDWKD"
