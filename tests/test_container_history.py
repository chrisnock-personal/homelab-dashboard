"""Container history (#196, #224): memory, CPU, disk and network; parsing, rates, gaps, age and size culls, the read-only route.
Offline: example host names and a made-up file in a temporary folder."""
import json
import os
import time

import pytest
from fastapi.testclient import TestClient

import container_history as ch
from app import create_app
from conftest import SITE, pve_settings, sign_in_admin

MIB = 1024 * 1024
NOW = 1_800_000_000  # a fixed clock for the store tests
HOST = "container-host-a"


def stats(**sizes):
    return json.dumps([{"name": name, "mem_usage": f"{size} / 1GiB"} for name, size in sizes.items()])


def test_parses_podman_memory_text_and_skips_bad_items():
    assert ch.parse_used_bytes("12.5MiB / 1GiB") == 12.5 * MIB
    assert ch.parse_used_bytes("bad") is None
    assert ch.parse_used_bytes("") is None
    used = ch.memory_from_stats(json.dumps([
        {"name": "web", "mem_usage": "1MiB / 1GiB"},
        {"Name": "db", "MemUsage": "2MiB / 1GiB"},
        {"name": "../bad", "mem_usage": "3MiB / 1GiB"},
        {"name": "junk", "mem_usage": "nonsense"},
    ]))
    assert used == {"web": MIB, "db": 2 * MIB}
    with pytest.raises(ValueError):
        ch.memory_from_stats('{"not": "a list"}')


def test_a_failed_or_empty_read_stores_nothing(tmp_path):
    store = ch.ContainerMemoryHistory(tmp_path / "m.db")
    assert store.record(HOST, {}, NOW) == 0
    assert store.record("bad host", {"web": MIB}, NOW) == 0
    assert store.query(HOST, "web", ch.RANGES["day"], NOW) == []
    store.close()


def test_an_unreachable_host_is_a_gap_not_a_zero(tmp_path):
    store = ch.ContainerMemoryHistory(tmp_path / "m.db")
    store.record(HOST, {"web": MIB}, NOW - 3600)
    store.record(HOST, {"web": 2 * MIB}, NOW - 600)
    points = store.query(HOST, "web", ch.RANGES["day"], NOW)
    assert [p["avg"] for p in points if p["avg"] is not None] == [MIB, 2 * MIB]
    assert any(p["avg"] is None for p in points), "a gap point is expected between the two readings"
    assert all(p["avg"] != 0 for p in points)
    store.close()


def test_old_raw_points_roll_up_to_hourly_and_keep_the_peak(tmp_path):
    store = ch.ContainerMemoryHistory(tmp_path / "m.db")
    hour = (NOW - 30 * ch.DAY) // ch.HOUR * ch.HOUR
    for i, used in enumerate([1 * MIB, 9 * MIB, 3 * MIB]):  # three readings in one hour, one of them a peak
        store.record(HOST, {"web": used}, hour + i * ch.SAMPLE_SECONDS)
    store.cull(NOW)
    points = store.query(HOST, "web", ch.RANGES["month"], NOW)
    rolled = [p for p in points if p["avg"] is not None]
    assert len(rolled) == 1
    assert rolled[0]["peak"] == 9 * MIB
    assert rolled[0]["avg"] == pytest.approx(13 * MIB / 3)
    store.close()


def test_points_older_than_a_year_are_dropped(tmp_path):
    store = ch.ContainerMemoryHistory(tmp_path / "m.db")
    store.record(HOST, {"web": MIB}, NOW - 400 * ch.DAY)
    store.record(HOST, {"web": MIB}, NOW - 2 * ch.DAY)
    store.cull(NOW)
    times = [p["avg"] for p in store.query(HOST, "web", ch.RANGES["year"], NOW) if p["avg"] is not None]
    assert len(times) == 1
    store.close()


def test_the_size_cap_removes_the_oldest_points_first_and_shrinks_the_file(tmp_path):
    path = tmp_path / "m.db"
    store = ch.ContainerMemoryHistory(path)
    names = [f"c{i:03d}" for i in range(40)]
    first = NOW - 40 * ch.DAY
    for hour in range(300):  # 300 hours of 40 containers, all old enough to be rolled up
        for n, name in enumerate(names):
            store.record(HOST, {name: (hour + 1) * MIB + n}, first + hour * ch.HOUR)
    store.cull(NOW)
    before = os.path.getsize(path)
    store.cap_bytes = before // 4  # a cap well below what is stored now
    store.cull(NOW)
    assert os.path.getsize(path) <= store.cap_bytes, "the file must be held to the cap and shrink on disk"
    kept = store.query(HOST, names[0], ch.RANGES["year"], NOW)
    kept_times = [p["t"] for p in kept if p["avg"] is not None]
    assert kept_times, "some of the newest points must remain"
    assert min(kept_times) > first + 150 * ch.HOUR, "the oldest points go first"
    assert max(kept_times) == first + 299 * ch.HOUR
    store.close()


def test_history_survives_a_restart_so_a_redeploy_keeps_it(tmp_path):
    path = tmp_path / "m.db"
    store = ch.ContainerMemoryHistory(path)
    store.record(HOST, {"web": MIB}, NOW - 600)
    store.close()
    store = ch.ContainerMemoryHistory(path)
    assert [p["avg"] for p in store.query(HOST, "web", ch.RANGES["day"], NOW) if p["avg"] is not None] == [MIB]
    store.close()


def test_the_cap_setting_falls_back_to_the_default_when_not_usable():
    assert ch.cap_mb("500") == 500
    assert ch.cap_mb("") == ch.DEFAULT_CAP_MB
    assert ch.cap_mb("5") == ch.DEFAULT_CAP_MB
    assert ch.cap_mb("lots") == ch.DEFAULT_CAP_MB


def test_the_route_needs_sign_in_checks_its_inputs_and_returns_the_view(tmp_path):
    app = create_app(pve_settings(podman_hosts={HOST: "deploy@192.0.2.10"}),
                     container_memory_file=tmp_path / "m.db", bookmarks_file=tmp_path / "b.json")
    client = TestClient(app, base_url=SITE)
    url = f"/api/container-history?host={HOST}&name=web&range=day"
    assert client.get(url).status_code == 401
    sign_in_admin(client)
    assert client.get(f"/api/container-history?host={HOST}&name=web&range=decade").status_code == 400
    assert client.get("/api/container-history?host=nowhere&name=web&range=day").status_code == 404
    assert client.get(f"/api/container-history?host={HOST}&name=../etc&range=day").status_code == 400
    body = client.get(url).json()
    assert body["subject"] == "container" and body["range"] == "day" and body["cap_mb"] == ch.DEFAULT_CAP_MB
    assert [m["label"] for m in body["metrics"]] == ["CPU", "Memory", "Disk", "Network"]
    assert all(m["points"] == [] and m["average"] is None and m["peak"] is None for m in body["metrics"])
    for window in ("hour", "month", "year"):
        assert client.get(f"/api/container-history?host={HOST}&name=web&range={window}").status_code == 200


def sample_output(started="2026-12-01T10:00:00Z", cpu="10s", net="1kB / 2kB", blk="0B / 4kB", mem="2MiB / 1GiB"):
    boxes = json.dumps([{"Names": ["web"], "Id": "abc", "StartedAt": started, "State": "running"}])
    stats_text = json.dumps([{"name": "web", "cpu_time": cpu, "mem_usage": mem, "net_io": net, "block_io": blk}])
    return f"{boxes}\n---STATS---\n{stats_text}\n"


def test_podman_output_becomes_readings_and_skips_bad_items():
    out = ch.readings_from_output(sample_output(cpu="9.575299s", net="1kB / 2kB", blk="0B / 4kB"))
    reading = out["web"]
    assert reading.used == 2 * MIB
    assert reading.cpu_s == pytest.approx(9.575299)
    assert reading.net == (1000.0, 2000.0)
    assert reading.blk == (0.0, 4000.0)
    assert reading.started == "2026-12-01T10:00:00Z"
    with pytest.raises(ValueError):
        ch.readings_from_output("[]")  # no stats section at all


def rec(store, cpu, net, blk, t, started="A", used=MIB):
    store.record(HOST, {"web": ch.Reading(used=used, cpu_s=cpu, net=net, blk=blk, started=started)}, t)


def stored_rates(store, t):
    row = store._db.execute("SELECT cpu, disk, net FROM raw WHERE host=? AND name=? AND t=?", (HOST, "web", t)).fetchone()
    return row


def test_rates_come_from_growth_between_two_samples(tmp_path):
    store = ch.ContainerMemoryHistory(tmp_path / "m.db")
    t0 = 300 * 1000
    rec(store, 10.0, (0, 0), (0, 0), t0)
    rec(store, 13.0, (3000, 6000), (0, 300000), t0 + 300)
    cpu, disk, net = stored_rates(store, t0 + 300)
    assert cpu == pytest.approx(1.0)  # 3 CPU seconds over 300 s is 1% of a core
    assert disk == pytest.approx(1000.0)  # 300000 bytes in 300 s
    assert net == pytest.approx(30.0)  # 9000 bytes in 300 s
    store.close()


def test_a_restart_or_counter_drop_is_a_gap_never_negative(tmp_path):
    store = ch.ContainerMemoryHistory(tmp_path / "m.db")
    t0 = 300 * 1000
    rec(store, 10.0, (0, 0), (0, 0), t0)
    rec(store, 0.5, (0, 0), (0, 0), t0 + 300, started="B")  # new run: the totals start again
    assert stored_rates(store, t0 + 300) == (None, None, None)
    rec(store, 0.2, (0, 0), (0, 0), t0 + 600, started="B")  # CPU total went down within a run: a reset
    assert stored_rates(store, t0 + 600)[0] is None
    rec(store, 0.4, (0, 0), (0, 4000), t0 + 900, started="B")  # disk total grew: a real rate
    assert stored_rates(store, t0 + 900)[1] == pytest.approx(13.3)
    rec(store, 0.6, (0, 0), (0, 1000), t0 + 1200, started="B")  # disk total went down: no disk rate, never negative
    cpu, disk, net = stored_rates(store, t0 + 1200)
    assert disk is None and cpu is not None
    store.close()


def test_a_gap_that_is_too_long_or_too_short_gives_no_rate(tmp_path):
    store = ch.ContainerMemoryHistory(tmp_path / "m.db")
    t0 = 300 * 1000
    rec(store, 10.0, (0, 0), (0, 0), t0)
    rec(store, 20.0, (0, 0), (0, 0), t0 + 3600)  # an hour with no samples: not "now"
    assert stored_rates(store, t0 + 3600)[0] is None
    rec(store, 21.0, (0, 0), (0, 0), t0 + 3610)  # 10 s after the last sample: too close for a steady rate
    assert stored_rates(store, t0 + 3600)[0] is None
    store.close()


def test_missing_counters_store_no_value_not_zero(tmp_path):
    store = ch.ContainerMemoryHistory(tmp_path / "m.db")
    t0 = 300 * 1000
    store.record(HOST, {"web": ch.Reading(used=MIB)}, t0)
    store.record(HOST, {"web": ch.Reading(used=MIB)}, t0 + 300)
    assert stored_rates(store, t0 + 300) == (None, None, None)
    store.close()


def test_a_file_from_before_this_change_gains_the_new_columns(tmp_path):
    path = tmp_path / "m.db"
    import sqlite3
    db = sqlite3.connect(str(path))
    db.executescript("""
        CREATE TABLE raw (host TEXT NOT NULL, name TEXT NOT NULL, t INTEGER NOT NULL, used REAL NOT NULL, PRIMARY KEY (host, name, t));
        CREATE TABLE hourly (host TEXT NOT NULL, name TEXT NOT NULL, t INTEGER NOT NULL, avg REAL NOT NULL, peak REAL NOT NULL, n INTEGER NOT NULL, PRIMARY KEY (host, name, t));
        INSERT INTO raw VALUES ('container-host-a', 'web', 1800000000, 1048576.0);
    """)
    db.commit()
    db.close()
    store = ch.ContainerMemoryHistory(path)
    assert [p["avg"] for p in store.query(HOST, "web", ch.RANGES["year"], NOW + 600) if p["avg"] is not None] == [MIB]
    store.record(HOST, {"web": ch.Reading(used=MIB, cpu_s=1.0, started="A")}, NOW)
    store.close()


def test_history_view_has_the_same_shape_and_units_as_the_vm_pop_up():
    points = [
        {"t": 0, "step": 300, "mem": (MIB, MIB), "cpu": (50.0, 60.0), "disk": (None, None), "net": (None, None)},
        {"t": 300, "step": 300, "mem": (None, None), "cpu": (None, None), "disk": (None, None), "net": (None, None)},
        {"t": 600, "step": 300, "mem": (2 * MIB, 3 * MIB), "cpu": (70.0, 80.0), "disk": (1000.0, 1000.0), "net": (2000.0, 2000.0)},
    ]
    view = ch.history_view(HOST, "web", "day", points)
    assert [m["label"] for m in view["metrics"]] == ["CPU", "Memory", "Disk", "Network"]
    cpu, mem, disk, net = view["metrics"]
    assert cpu["unit"] == "% of a core" and cpu["current"] == 70.0 and cpu["peak"] == 80.0
    assert mem["unit"] == "MiB" and mem["current"] == 2.0 and mem["peak"] == 3.0
    assert disk["current"] == 1.0 and net["current"] == 2.0
    assert mem["points"][1] == {"t": 300, "v": None, "pk": None}, "a gap is no value, never zero"
    assert disk["points"][0]["v"] is None
    assert mem["points"][2] == {"t": 600, "v": 2.0, "pk": 3.0}, "the peak of each point is kept for the dashed line"
    assert cpu["peakKey"] == "pk" and mem["peakKey"] == "pk", "every metric names its peak line"
    assert cpu["average"] == 60.0
