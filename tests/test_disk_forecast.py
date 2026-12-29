"""Disk forecast: the trend rules and the read-only endpoint. Sample figures only."""
import pytest
from fastapi.testclient import TestClient

import diskforecast
from app import create_app
from conftest import NODE, SITE, sign_in_admin, healthy_routes, make_pve_transport, pve_settings

GB = 1_000_000_000
DAY = diskforecast.DAY


def series(values, total=100 * GB, start=1_700_000_000):
    return [(start + i * DAY, v * GB, total) for i, v in enumerate(values)]


def test_steady_growth():
    result = diskforecast.forecast(series(range(20, 35)))  # 1 GB a day, 66 GB left
    assert result == {"state": "full_in", "days": 66, "basis_days": 14}


def test_one_off_jump_is_not_a_trend():
    assert diskforecast.forecast(series([20] * 7 + [60] * 8))["state"] == "not_growing"


def test_growth_around_a_jump_still_counts_and_fast_growth_is_kept():
    jumped = diskforecast.forecast(series([20 + i + (30 if i > 6 else 0) for i in range(15)]))
    assert jumped["state"] == "full_in" and jumped["days"] == 36
    assert diskforecast.forecast(series([i * 6 for i in range(15)]))["days"] == 2


def test_flat_and_falling_give_no_number():
    assert diskforecast.forecast(series([30] * 15))["state"] == "not_growing"
    assert diskforecast.forecast(series([30 - i * 0.2 for i in range(15)]))["state"] == "not_growing"


@pytest.mark.parametrize("rows", [
    series([20, 21, 22, 23, 24]),
    series(list(range(60, 70)) + [20, 21, 22]),  # a clean-up starts the history again
    series(range(20, 30)) + series([31, 32], total=200 * GB, start=1_700_000_000 + 10 * DAY),  # resized
    [],
])
def test_not_enough_history(rows):
    assert diskforecast.forecast(rows)["state"] == "short"


def test_gaps_are_left_out_not_read_as_zero():
    rows = [{"time": 1_700_000_000 + i * DAY, "used": (20 + i) * GB, "total": 100 * GB} for i in range(15)]
    for i in (3, 4, 9):
        rows[i] = {"time": rows[i]["time"]}
    rows.append("junk")
    result = diskforecast.forecast(diskforecast.points(rows, "used", "total"))
    assert result["state"] == "full_in" and result["days"] == 66


def client(tmp_path, routes, **kwargs):
    app = create_app(pve_settings(), pve_transport=make_pve_transport(routes, **kwargs),
                     bookmarks_file=tmp_path / "b.json", people_file=tmp_path / "p.json",
                     chores_file=tmp_path / "c.json", events_file=tmp_path / "e.json",
                     smarthome_file=tmp_path / "s.json", secrets_file=str(tmp_path / "secrets.db"))
    return sign_in_admin(TestClient(app, base_url=SITE))


def with_history():
    routes = healthy_routes()
    routes[f"/api2/json/nodes/{NODE}/rrddata"] = [
        {"time": 1_700_000_000 + i * DAY, "rootused": (20 + i) * GB, "roottotal": 100 * GB} for i in range(15)]
    routes[f"/api2/json/nodes/{NODE}/storage/local/rrddata"] = [
        {"time": 1_700_000_000 + i * DAY, "used": 30 * GB, "total": 100 * GB} for i in range(15)]
    return routes


def test_endpoint_reports_system_disk_and_pools(tmp_path):
    body = client(tmp_path, with_history()).get("/api/disks/forecast").json()
    assert body["system"]["days"] == 66
    assert body["pools"]["local"]["state"] == "not_growing"


def test_refused_pool_history_is_not_checked(tmp_path):
    body = client(tmp_path, with_history(), status_overrides={"/storage/local/rrddata": 403}).get("/api/disks/forecast").json()
    assert body["system"]["state"] == "full_in"
    assert body["pools"]["local"]["state"] == "not_checked" and body["pools"]["local"]["days"] is None


def test_page_shows_temperature_as_not_reported_and_never_reads_smart(tmp_path):
    record = []
    web = client(tmp_path, with_history(), record=record)
    web.get("/api/disks/forecast")
    assert "Not reported" in web.get("/").text
    assert not [path for _, path, _ in record if "smart" in path]
    assert all(method == "GET" for method, _, _ in record)


def test_two_readings_eight_days_apart_are_not_enough():
    rows = [(1_700_000_000, 20 * GB, 100 * GB), (1_700_000_000 + 8 * DAY, 28 * GB, 100 * GB)]
    assert diskforecast.forecast(rows)["state"] == "short"


def test_seven_days_of_history_on_fewer_than_five_days_is_not_enough():
    days = [0, 1, 2, 7]  # the span is 7 days, but only four separate days have a reading
    rows = [(1_700_000_000 + d * DAY, (20 + d) * GB, 100 * GB) for d in days]
    assert diskforecast.forecast(rows)["state"] == "short"


def test_readings_on_five_separate_days_give_a_forecast():
    days = [0, 2, 4, 6, 8, 10, 12, 14]  # 14 days, eight separate days, 1 GB a day
    rows = [(1_700_000_000 + d * DAY, (20 + d) * GB, 100 * GB) for d in days]
    assert diskforecast.forecast(rows) == {"state": "full_in", "days": 66, "basis_days": 14}


def test_refused_pool_history_is_read_again_next_time(tmp_path):
    record = []
    web = client(tmp_path, with_history(), status_overrides={"/storage/local/rrddata": 403}, record=record)
    web.get("/api/disks/forecast")
    web.get("/api/disks/forecast")
    assert len([p for _, p, _ in record if p.endswith("/storage/local/rrddata")]) == 2


def test_complete_forecast_is_cached(tmp_path):
    record = []
    web = client(tmp_path, with_history(), record=record)
    web.get("/api/disks/forecast")
    first = len(record)
    web.get("/api/disks/forecast")
    assert len(record) == first
