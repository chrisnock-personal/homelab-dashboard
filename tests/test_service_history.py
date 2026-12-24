"""Services trend lines (#144): the kept numbers, what is never stored, and the read-only route. Sample data only."""

import math
import time

from fastapi.testclient import TestClient

import service_history as sh
from app import create_app
from conftest import SITE, pve_settings, sign_in_admin

NOW = 1_800_000_000.0


def test_only_known_numbers_are_kept(tmp_path):
    history = sh.ServiceHistory(tmp_path / "h.db")
    assert history.record("nzbget_mbps", 12.5, now=NOW)
    assert not history.record("nzbget_mbps", None, now=NOW + 400)       # missing is never 0
    assert not history.record("nzbget_mbps", True, now=NOW + 800)       # a flag is not a number
    assert not history.record("nzbget_mbps", math.nan, now=NOW + 1200)  # not a finite number
    assert not history.record("book_titles", 3, now=NOW)               # not a series we keep
    assert history.points("nzbget_mbps", NOW) == [[int(NOW), 12.5]]
    history.close()


def test_samples_are_spaced_by_the_sample_interval(tmp_path):
    history = sh.ServiceHistory(tmp_path / "h.db")
    assert history.record("calibre_books", 100, now=NOW)
    assert not history.record("calibre_books", 101, now=NOW + 60)       # too soon after the last one
    assert history.record("calibre_books", 102, now=NOW + sh.SAMPLE_SECONDS)
    assert [v for _, v in history.points("calibre_books", NOW + sh.SAMPLE_SECONDS)] == [100, 102]
    history.close()


def test_points_follow_each_series_window_and_prune_drops_old_ones(tmp_path):
    history = sh.ServiceHistory(tmp_path / "h.db")
    history.record("nzbget_mbps", 1, at=NOW - 2 * sh.DAY)     # outside the 24 hour window
    history.record("nzbget_mbps", 2, at=NOW - 3600)           # inside it
    history.record("speed_down_mbps", 300, at=NOW - 2 * sh.DAY)  # inside the 7 day window
    assert [v for _, v in history.points("nzbget_mbps", NOW)] == [2]
    assert [v for _, v in history.points("speed_down_mbps", NOW)] == [300]
    history.prune(NOW + (sh.KEEP_DAYS + 1) * sh.DAY)
    assert history.points("speed_down_mbps", NOW + (sh.KEEP_DAYS + 1) * sh.DAY) == []
    history.close()


def test_stale_and_failed_reads_are_not_stored(tmp_path):
    history = sh.ServiceHistory(tmp_path / "h.db")
    sh.record_readings(
        history, NOW,
        nzbget={"ok": True, "stale": True, "download_mbps": 9},          # old figures
        speedtracker={"row": {"ok": False, "stale": False, "state": "ok", "download_mbps": 80, "ran_at": "2026-12-22 08:00:00"}},
        arr_rows=[{"name": "Sonarr", "ok": False, "stale": True, "imported_recent": 4}],
        calibre={"ok": False, "stale": False, "books": 50},
    )
    for series in ("nzbget_mbps", "speed_down_mbps", "arr_imports_sonarr", "calibre_books"):
        assert history.points(series, NOW) == []
    history.close()


def test_speed_test_is_kept_at_its_own_time_and_only_when_measured(tmp_path):
    history = sh.ServiceHistory(tmp_path / "h.db")
    ran = sh.speed_test_time("2026-12-22 08:00:00")
    assert ran is not None
    sh.record_readings(history, ran, speedtracker={"row": {
        "ok": True, "stale": False, "state": "ok", "download_mbps": 240, "ran_at": "2026-12-22 08:00:00"}})
    sh.record_readings(history, ran + 3600, speedtracker={"row": {
        "ok": True, "stale": False, "state": "not-measured", "download_mbps": None, "ran_at": "2026-12-22 09:00:00"}})
    assert history.points("speed_down_mbps", ran + 3600) == [[int(ran), 240]]  # read a while after the test ran
    assert sh.speed_test_time("not a time") is None
    history.close()


def test_arr_rows_are_kept_per_app(tmp_path):
    history = sh.ServiceHistory(tmp_path / "h.db")
    sh.record_readings(history, NOW, arr_rows=[
        {"name": "Sonarr", "ok": True, "stale": False, "imported_recent": 4},
        {"name": "Radarr", "ok": True, "stale": False, "imported_recent": 0},
    ])
    assert [v for _, v in history.points("arr_imports_sonarr", NOW)] == [4]
    assert [v for _, v in history.points("arr_imports_radarr", NOW)] == [0]
    history.close()


def test_route_is_public_read_only_and_lists_the_kept_numbers(tmp_path):
    file = tmp_path / "service-history.db"
    seeded = sh.ServiceHistory(file)
    now = time.time()  # the route reads the window from the clock
    seeded.record("calibre_books", 40, at=now - 600)
    seeded.record("calibre_books", 42, at=now - 300)
    seeded.close()
    app = create_app(pve_settings(), service_history_file=file, bookmarks_file=tmp_path / "bookmarks.json")
    client = sign_in_admin(TestClient(app, base_url=SITE))
    body = client.get("/api/service-history").json()  # signed in: the whole dashboard needs it (#218)
    assert body["keep_days"] == sh.KEEP_DAYS
    assert set(body["series"]) == set(sh.SERIES)
    assert body["series"]["calibre_books"]["label"] == sh.SERIES["calibre_books"][0]
    assert [v for _, v in body["series"]["calibre_books"]["points"]] == [40, 42]
    assert body["series"]["nzbget_mbps"]["points"] == []
    assert client.post("/api/service-history", json={}).status_code == 405


def _linux_row(name, status="up", stale=False, cpu=12.5, mem=62.0):
    figures = {"cpu_pct": cpu, "mem_pct": mem} if status != "unreachable" else None
    return {"name": name, "status": status, "reasons": [], "figures": figures, "stale": stale}


def test_linux_cpu_and_memory_are_kept_per_machine_for_a_day(tmp_path):
    history = sh.ServiceHistory(tmp_path / "h.db")
    now = time.time()
    sh.record_readings(history, now, linux_rows=[_linux_row("pi-01", cpu=10.0, mem=50.0),
                                                 _linux_row("nas-01", status="warning", cpu=40.0, mem=70.0)])
    sh.record_readings(history, now + 3600, linux_rows=[_linux_row("pi-01", cpu=11.0, mem=51.0)])
    history.record("linux_cpu:pi-01", 9.0, at=now - 2 * sh.DAY)  # older than a day: not in the window
    assert [v for _, v in history.points("linux_cpu:pi-01", now + 3600)] == [10.0, 11.0]
    assert [v for _, v in history.points("linux_mem:nas-01", now + 3600)] == [70.0]
    history.close()


def test_linux_rows_that_are_down_stale_or_bad_names_are_not_kept(tmp_path):
    history = sh.ServiceHistory(tmp_path / "h.db")
    now = time.time()
    sh.record_readings(history, now, linux_rows=[
        _linux_row("old-box", status="unreachable"),
        _linux_row("pi-02", stale=True),
        _linux_row("pi-03", cpu=None, mem=None),
    ])
    assert history.points("linux_cpu:old-box", now) == []
    assert history.points("linux_cpu:pi-02", now) == []
    assert history.points("linux_mem:pi-03", now) == []
    assert sh.linux_series("cpu", "bad name") is None
    assert sh.linux_series("cpu", "x" * 60) is None
    assert history.record("linux_disk:pi-01", 5, now=now) is False
    history.close()


def test_linux_history_route_needs_sign_in(tmp_path):
    app = create_app(pve_settings(), service_history_file=tmp_path / "h.db", bookmarks_file=tmp_path / "bookmarks.json")
    client = TestClient(app, base_url=SITE)
    assert client.get("/api/linux-history").status_code == 401
    from conftest import sign_in_admin
    sign_in_admin(client)
    body = client.get("/api/linux-history").json()
    assert body["window_hours"] == 24 and body["machines"] == {}  # no LINUX_MACHINES configured in the test
