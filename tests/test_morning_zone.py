"""The morning summary time is read in the chosen time zone, not the server's clock (#189)."""
from datetime import datetime, time as dtime, timezone

import morning


def test_summer_london_is_one_hour_ahead_of_utc():
    instant = datetime(2026, 7, 1, 6, 30, tzinfo=timezone.utc)
    local = morning.local_now("Europe/London", instant)
    assert local.strftime("%H:%M") == "07:30"
    assert morning.is_due(local, dtime(7, 30), "")  # 07:30 in London sends now


def test_utc_zone_does_not_send_at_london_time():
    instant = datetime(2026, 7, 1, 6, 30, tzinfo=timezone.utc)
    local = morning.local_now("UTC", instant)
    assert local.strftime("%H:%M") == "06:30"
    assert not morning.is_due(local, dtime(7, 30), "")


def test_blank_zone_means_london_and_bad_zone_is_refused():
    assert morning.parse_zone("") == "Europe/London"
    assert morning.parse_zone("   ") == "Europe/London"
    assert morning.parse_zone("Mars/Base") is None
    assert morning.parse_zone("Not a zone") is None
