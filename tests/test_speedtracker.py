"""Speedtest Tracker card: the reader and the route against a fake tracker. No real tracker is contacted."""

import asyncio
import json

import httpx

import app as app_module
from speedtracker import SpeedtestTrackerReader

URL = "https://192.0.2.70"
TOKEN = "stt-token-test-4242"
NOW = 1798070400.0  # sample clock: 2026-12-23 12:00:00 UTC


def result(**fields):
    base = {"id": 7, "service": "ookla", "ping": 9.8, "download": 114_050_000.0, "upload": 5_512_500.0,
            "status": "completed", "healthy": True, "created_at": "2026-12-23 06:00:00"}
    return {**base, **fields}


def fake_tracker(data=None, status_code=200, seen=None, text=None):
    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        if request.url.path != "/api/v1/results":
            return httpx.Response(404)
        if request.headers.get("Authorization") != f"Bearer {TOKEN}":
            return httpx.Response(401, json={"message": "Unauthenticated."})
        if status_code != 200:
            return httpx.Response(status_code)
        if text is not None:
            return httpx.Response(200, text=text)
        return httpx.Response(200, json={"data": data if data is not None else [], "links": {}, "meta": {}})
    return httpx.MockTransport(handler)


def read(reader):
    return asyncio.run(reader.read())


def reader(transport, clock=lambda: NOW):
    return SpeedtestTrackerReader(URL, TOKEN, transport=transport, clock=clock)


def test_newest_result_becomes_mbps_and_ms():
    seen = []
    row = read(reader(fake_tracker([result()], seen=seen)))
    assert row["ok"] is True and row["stale"] is False and row["state"] == "ok"
    assert row["download_mbps"] == 912.4  # 114,050,000 bytes/s x 8 / 1,000,000
    assert row["upload_mbps"] == 44.1
    assert row["ping_ms"] == 9.8
    assert row["ran_at"] == "2026-12-23 06:00:00"
    assert row["old"] is False
    request = seen[0]
    assert request.url.params["page[size]"] == "1" and request.url.params["sort"] == "-created_at"
    assert request.headers["Accept"] == "application/json"


def test_no_result_is_not_zero():
    row = read(reader(fake_tracker([])))
    assert row["ok"] is True and row["state"] == "none"
    assert row["download_mbps"] is None and row["ping_ms"] is None


def test_missing_speeds_stay_not_measured():
    row = read(reader(fake_tracker([result(download=None, upload=None, ping=None)])))
    assert row["state"] == "not-measured"
    assert row["download_mbps"] is None and row["upload_mbps"] is None and row["ping_ms"] is None


def test_failed_run_shows_no_speeds():
    row = read(reader(fake_tracker([result(status="failed", download=None, upload=None, ping=None)])))
    assert row["state"] == "not-finished" and row["status"] == "failed"
    assert row["download_mbps"] is None


def test_result_over_two_days_old_is_marked_old():
    row = read(reader(fake_tracker([result(created_at="2026-12-10 06:00:00")])))
    assert row["old"] is True


def test_refused_token_is_reported_without_the_token():
    row = read(SpeedtestTrackerReader(URL, "wrong-token", transport=fake_tracker([result()]), clock=lambda: NOW))
    assert row["ok"] is False and row["state"] == "error"
    assert row["error"] == "the token was refused"
    assert TOKEN not in json.dumps(row)


def test_unreachable_tracker_with_no_good_read_says_so():
    def boom(request):
        raise httpx.ConnectError("refused", request=request)
    row = read(reader(httpx.MockTransport(boom)))
    assert row["ok"] is False and row["stale"] is False and row["state"] == "error"
    assert row["error"] == "could not reach the tracker"
    assert row["download_mbps"] is None


def test_failed_read_after_a_good_one_keeps_figures_and_marks_them_stale():
    good = fake_tracker([result()])
    r = reader(good)
    read(r)
    bad = SpeedtestTrackerReader(URL, TOKEN, transport=fake_tracker(status_code=500), clock=lambda: NOW)
    bad.last_good = r.last_good
    row = read(bad)
    assert row["ok"] is False and row["stale"] is True and row["state"] == "ok"  # the last good state is kept
    assert row["download_mbps"] == 912.4
    assert row["error"] == "the tracker replied HTTP 500"


def test_unexpected_reply_is_an_error():
    row = read(reader(fake_tracker(text="<html>not json</html>")))
    assert row["state"] == "error" and row["error"] == "the reply was not JSON"


def test_not_configured_makes_no_call():
    seen = []
    row = read(SpeedtestTrackerReader("", "", transport=fake_tracker([result()], seen=seen)))
    assert row["ok"] is False and row["state"] == "unset"
    assert seen == []


def test_route_is_hidden_when_unset(monkeypatch, client_factory):
    monkeypatch.setattr(app_module, "read_env", lambda *a, **k: {})
    resp = client_factory().get("/api/speedtest-tracker")
    assert resp.status_code == 200
    assert resp.json() == {"configured": False, "url": "", "row": None, "plan": {"down_mbps": None, "up_mbps": None}}


def test_route_reads_through_the_injected_transport(monkeypatch, pve_routes, people_file):
    from conftest import PODMAN_OK, admin_client, fake_ssh, make_pve_transport, pve_settings

    env = {"SPEEDTEST_TRACKER_URL": URL, "SPEEDTEST_TRACKER_TOKEN": TOKEN}
    monkeypatch.setattr(app_module, "read_env", lambda *a, **k: env)
    app = app_module.create_app(
        pve_settings(), ssh_runner=fake_ssh({"deploy@192.0.2.10": PODMAN_OK, "deploy@192.0.2.11": PODMAN_OK}),
        pve_transport=make_pve_transport(pve_routes), people_file=people_file,
        speedtracker_transport=fake_tracker([result()]))
    resp = admin_client(people_file, app).get("/api/speedtest-tracker")
    body = resp.json()
    assert resp.status_code == 200 and body["configured"] is True and body["url"] == URL
    assert body["row"]["download_mbps"] == 912.4 and body["row"]["ping_ms"] == 9.8
    assert TOKEN not in resp.text
