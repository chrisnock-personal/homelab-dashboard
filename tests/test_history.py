"""Over-time charts: Proxmox's saved history, read-only. Fake Proxmox only, sample names and 192.0.2.x."""
import httpx
import pytest

import history
from conftest import NODE, healthy_routes

MB = 1_000_000
BASE = f"/api2/json/nodes/{NODE}"


def query_transport(answers, fail=None):
    """Answers keyed by path, or by path?query. Unknown paths are 404, like Proxmox."""
    def handler(request: httpx.Request) -> httpx.Response:
        if fail and fail(request.url.path):
            raise httpx.ReadTimeout("timed out", request=request)
        key = request.url.path + ("?" + request.url.query.decode() if request.url.query else "")
        for candidate in (key, request.url.path):
            if candidate in answers:
                return httpx.Response(200, json={"data": answers[candidate]})
        return httpx.Response(404, text="not found")
    return httpx.MockTransport(handler)


def host_answers():
    avg = [
        {"time": 1000, "cpu": 0.10, "memused": 10 * 1024**3, "memtotal": 20 * 1024**3, "iowait": 0.01, "netin": 2 * MB, "netout": 3 * MB},
        {"time": 1060, "cpu": 0.30, "memused": 15 * 1024**3, "memtotal": 20 * 1024**3, "iowait": 0.03, "netin": None, "netout": None},
        {"time": 1120, "cpu": None, "memused": None, "memtotal": None, "iowait": None},
    ]
    mx = [
        {"time": 1000, "cpu": 0.20},
        {"time": 1060, "cpu": 0.90},
        {"time": 1120, "cpu": 0.50},
    ]
    return {
        f"{BASE}/rrddata?timeframe=hour&cf=AVERAGE": avg,
        f"{BASE}/rrddata?timeframe=hour&cf=MAX": mx,
        f"{BASE}/status": {"cpu": 0.05, "wait": 0.002, "memory": {"used": 5 * 1024**3, "total": 20 * 1024**3}},
    }


def metric(payload, key):
    return next(m for m in payload["metrics"] if m["key"] == key)


# ---------- the calculations ----------

def test_host_cpu_memory_and_io_wait_are_percentages():
    avg = [{"time": 1000, "cpu": 0.25, "memused": 5 * 1024**3, "memtotal": 20 * 1024**3, "iowait": 0.02}]
    payload = history.build_history("host", NODE, "online", "hour", avg, avg, {})
    assert metric(payload, "cpu")["points"][0]["v"] == 25.0
    assert metric(payload, "mem")["points"][0]["v"] == 25.0
    assert metric(payload, "disk")["points"][0]["v"] == 2.0
    assert metric(payload, "disk")["unit"] == "%"


def test_network_is_in_plus_out_in_megabytes_per_second():
    avg = [{"time": 1000, "netin": 2 * MB, "netout": 3 * MB}]
    payload = history.build_history("host", NODE, "online", "hour", avg, avg, {})
    net = metric(payload, "net")
    assert net["unit"] == "MB/s"
    assert net["points"][0]["v"] == 5.0


def test_missing_points_are_gaps_not_zero_and_leave_the_average_alone():
    payload = history.build_history("host", NODE, "online", "hour", *host_answers_rows(), {})
    cpu = metric(payload, "cpu")
    assert [p["v"] for p in cpu["points"]] == [10.0, 30.0, None]
    assert cpu["average"] == 20.0  # the gap is not counted as a zero


def test_peak_comes_from_the_maximum_series():
    payload = history.build_history("host", NODE, "online", "hour", *host_answers_rows(), {})
    assert metric(payload, "cpu")["peak"] == 90.0


def test_no_data_at_all_is_marked_without_a_flat_zero():
    payload = history.build_history("vm", "vm_example_a", "stopped", "hour", [{"time": 1000}], [{"time": 1000}], {})
    for m in payload["metrics"]:
        assert m["average"] is None and m["peak"] is None and m["current"] is None
        assert m["points"][0]["v"] is None


def test_rates_are_used_as_given_so_a_counter_reset_cannot_show_as_a_spike():
    # Proxmox gives rates already; a reboot shows as a gap or a low point, never a huge jump from subtraction.
    rows = [{"time": 1000, "diskread": 1 * MB, "diskwrite": 0}, {"time": 1060, "diskread": 0, "diskwrite": 0}]
    payload = history.build_history("vm", "vm_example_c", "running", "hour", rows, rows, {})
    disk = metric(payload, "disk")
    assert [p["v"] for p in disk["points"]] == [1.0, 0.0]
    assert disk["peak"] == 1.0


def test_vm_created_during_the_range_shows_gaps_before_it_existed():
    rows = [{"time": 1000}, {"time": 1060, "cpu": 0.5, "mem": 1, "maxmem": 2}]
    payload = history.build_history("vm", "vm_example_d", "running", "hour", rows, rows, {})
    assert metric(payload, "cpu")["points"][0]["v"] is None
    assert metric(payload, "cpu")["points"][1]["v"] == 50.0


def test_live_values_win_for_current_and_saved_points_are_the_fallback():
    payload = history.build_history("host", NODE, "online", "hour", *host_answers_rows(), {"cpu": 7.0})
    cpu = metric(payload, "cpu")
    assert cpu["current"] == 7.0 and cpu["current_source"] == "live"
    net = metric(payload, "net")
    assert net["current_source"] == "saved" and net["current"] == 5.0  # no live value: the latest saved point


def test_bad_rows_are_skipped_and_step_is_reported():
    rows = ["junk", {"time": "nope"}, {"time": 1000, "cpu": True}, {"time": 1060, "cpu": 0.1}, {"time": 1120, "cpu": 0.2}]
    payload = history.build_history("host", NODE, "online", "hour", rows, rows, {})
    assert [p["t"] for p in metric(payload, "cpu")["points"]] == [1000, 1060, 1120]
    assert metric(payload, "cpu")["points"][0]["v"] is None  # a bool is not a number
    assert payload["step_seconds"] == 60
    assert payload["time_zone"] == "UTC"


def host_answers_rows():
    answers = host_answers()
    return answers[f"{BASE}/rrddata?timeframe=hour&cf=AVERAGE"], answers[f"{BASE}/rrddata?timeframe=hour&cf=MAX"]


# ---------- the endpoints ----------

def test_host_history_returns_the_four_charts(client_factory):
    client = client_factory(transport=query_transport(host_answers()))
    r = client.get("/api/history/host?range=hour")
    assert r.status_code == 200
    body = r.json()
    assert [m["key"] for m in body["metrics"]] == ["cpu", "mem", "disk", "net"]
    assert body["range"] == "hour"


def test_host_history_asks_proxmox_for_both_averages_and_maxima(client_factory):
    seen = []

    answers = {k.replace("timeframe=hour", "timeframe=day"): v for k, v in host_answers().items()}
    inner = query_transport(answers)

    def handler_record(request):
        seen.append(request.url.path + "?" + request.url.query.decode())
        return inner.handle_request(request)
    client = client_factory(transport=httpx.MockTransport(handler_record))
    client.get("/api/history/host?range=day")
    assert f"{BASE}/rrddata?timeframe=day&cf=AVERAGE" in seen
    assert f"{BASE}/rrddata?timeframe=day&cf=MAX" in seen


def test_unknown_range_is_rejected(client_factory):
    client = client_factory(transport=query_transport(host_answers()))
    assert client.get("/api/history/host?range=year").status_code == 422


def test_vm_history_uses_the_vm_path_and_its_name(client_factory):
    answers = {
        f"{BASE}/qemu/111/rrddata?timeframe=week&cf=AVERAGE": [{"time": 1000, "cpu": 0.4, "mem": 4, "maxmem": 8, "diskread": 0, "diskwrite": 2 * MB, "netin": 0, "netout": 0}],
        f"{BASE}/qemu/111/rrddata?timeframe=week&cf=MAX": [{"time": 1000, "cpu": 0.6}],
        f"{BASE}/qemu/111/status/current": {"status": "running", "name": "vm_example_c", "cpu": 0.1, "mem": 2 * 1024**3, "maxmem": 8 * 1024**3},
    }
    client = client_factory(transport=query_transport(answers))
    body = client.get("/api/history/vms/111?range=week").json()
    assert body["name"] == "vm_example_c" and body["status"] == "running"
    assert metric(body, "cpu")["current"] == 10.0 and metric(body, "cpu")["current_source"] == "live"
    assert metric(body, "disk")["points"][0]["v"] == 2.0


def test_vm_history_for_a_stopped_vm_has_no_data(client_factory):
    answers = {
        f"{BASE}/qemu/101/rrddata?timeframe=hour&cf=AVERAGE": [{"time": 1000}],
        f"{BASE}/qemu/101/rrddata?timeframe=hour&cf=MAX": [{"time": 1000}],
        f"{BASE}/qemu/101/status/current": {"status": "stopped", "name": "vm_example_a", "cpu": 0, "mem": 0, "maxmem": 8 * 1024**3},
    }
    client = client_factory(transport=query_transport(answers))
    body = client.get("/api/history/vms/101?range=hour").json()
    assert body["status"] == "stopped"
    assert all(m["average"] is None for m in body["metrics"])


def test_vm_id_must_be_positive(client_factory):
    client = client_factory(transport=query_transport(host_answers()))
    assert client.get("/api/history/vms/0").status_code == 400


def test_slow_proxmox_is_504_for_history(client_factory):
    client = client_factory(transport=query_transport(host_answers(), fail=lambda p: p.endswith("/rrddata")))
    r = client.get("/api/history/host")
    assert r.status_code == 504
    assert "Proxmox did not answer" in r.json()["detail"]


def test_proxmox_down_is_502_and_does_not_leak(client_factory):
    client = client_factory(transport=query_transport({}))
    r = client.get("/api/history/host")
    assert r.status_code == 502
    assert "pve-node" not in r.text and "example.com" not in r.text


def test_history_needs_no_write_and_leaves_vms_alone(client_factory):
    seen = []
    client = client_factory(transport=httpx.MockTransport(lambda req: (seen.append(req.method), query_transport(host_answers()).handle_request(req))[1]))
    client.get("/api/history/host")
    assert set(seen) == {"GET"}
