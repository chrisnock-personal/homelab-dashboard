"""Container memory history (#196): parsing, sampling rules, age and size culls, the read-only route.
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


def test_the_route_needs_sign_in_checks_its_inputs_and_returns_points(tmp_path):
    app = create_app(pve_settings(podman_hosts={HOST: "deploy@192.0.2.10"}),
                     container_memory_file=tmp_path / "m.db", bookmarks_file=tmp_path / "b.json")
    client = TestClient(app, base_url=SITE)
    url = f"/api/container-memory?host={HOST}&name=web&range=day"
    assert client.get(url).status_code == 401
    sign_in_admin(client)
    assert client.get(f"/api/container-memory?host={HOST}&name=web&range=decade").status_code == 400
    assert client.get("/api/container-memory?host=nowhere&name=web&range=day").status_code == 404
    assert client.get(f"/api/container-memory?host={HOST}&name=../etc&range=day").status_code == 400
    body = client.get(url).json()
    assert body["unit"] == "bytes" and body["points"] == [] and body["cap_mb"] == ch.DEFAULT_CAP_MB
