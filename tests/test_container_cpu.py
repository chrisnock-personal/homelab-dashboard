"""Container CPU: the use now, from two readings of the total, not the average since the start."""
import json

import pytest

from conftest import HOSTS, fake_ssh
from container_cpu import CpuMeter, parse_cpu_time, parse_uptime


@pytest.mark.parametrize("text, seconds", [
    ("10m22.5s", 622.5), ("1h2m3s", 3723.0), ("384.342ms", 0.384342), ("12.5µs", 12.5e-6), ("0s", 0.0),
    ("", None), (None, None), ("--", None), ("5", None), ("3.2%", None), ("1m junk", None),
])
def test_parse_cpu_time(text, seconds):
    assert parse_cpu_time(text) == (None if seconds is None else pytest.approx(seconds))


def test_parse_uptime():
    assert parse_uptime("\n1234.56 99.1\n") == 1234.56
    assert parse_uptime("") is None and parse_uptime("no clock") is None


def test_meter_uses_the_growth_between_two_readings():
    meter = CpuMeter()
    assert meter.update("a", 1000, {"x": 600}) == {"x": None}
    assert meter.update("a", 1010, {"x": 605}) == {"x": 50.0}
    assert meter.update("a", 1020, {"x": 625}) == {"x": 200.0}  # two full cores
    assert meter.update("a", 1030, {"x": 625}) == {"x": 0.0}


def test_quick_second_reading_keeps_the_last_figure_and_its_start():
    meter = CpuMeter()
    meter.update("a", 1000, {"x": 0})
    assert meter.update("a", 1010, {"x": 1}) == {"x": 10.0}
    assert meter.update("a", 1010.1, {"x": 1.1}) == {"x": 10.0}
    assert meter.update("a", 1013, {"x": 2}) == {"x": 10.0}
    assert meter.update("a", 1016, {"x": 4}) == {"x": 50.0}  # 3 s of use in the 6 s since 1010


def test_nothing_recent_to_compare_with_gives_no_figure():
    meter = CpuMeter()
    meter.update("a", 1000, {"x": 5, "y": 5})
    assert meter.update("a", 5000, {"x": 9}) == {"x": None}  # the page was closed
    assert meter.update("a", 5010, {"x": 1, "y": 9}) == {"x": None, "y": None}  # total went back; y was gone
    assert meter.update("a", 20, {"x": 2}) == {"x": None}  # the host restarted
    assert meter.update("a", None, {"x": 3}) == {"x": None}
    assert meter.update("b", 30, {"x": 3}) == {"x": None}  # hosts are separate


def answer(uptime, cpu_time, started=1, state="running"):
    box = {"Id": "abcdef1234567890", "Names": ["app_example_d"], "State": state, "StartedAt": started}
    stats = [{"id": "abcdef123456", "name": "app_example_d", "cpu_time": cpu_time, "cpu_percent": "0.7%"}]
    clock = "" if uptime is None else f"\n---UPTIME---\n{uptime} 1.0\n"
    return json.dumps([box]) + "\n---STATS---\n" + json.dumps(stats) + clock


def read(client_factory, *answers):
    left = list(answers)
    other = fake_ssh({"deploy@192.0.2.11": "[]"})

    def ssh(target, *args, **kwargs):
        return left.pop(0) if target == "deploy@192.0.2.10" else other(target, *args, **kwargs)

    client, seen = client_factory(ssh=ssh), []
    for _ in answers:
        hosts = client.get("/api/containers?fresh=1").json()["hosts"]
        assert len(hosts) == len(HOSTS)
        box = next(h for h in hosts if h["host"] == "container-host-a")["containers"][0]
        assert "_key" not in box
        seen.append(box["cpu"])
    return seen


def test_api_shows_a_container_that_has_just_become_busy(client_factory):
    assert read(client_factory, answer(5000, "10m0s"), answer(5010, "10m9s"), answer(5020, "10m9s")) == [None, 90.0, 0.0]


def test_api_starts_again_after_a_container_restart(client_factory):
    assert read(client_factory, answer(5000, "1s"), answer(5010, "5s", started=2), answer(5020, "6s", started=2)) == [None, None, 10.0]


def test_api_never_shows_the_average_as_the_use_now(client_factory):
    assert read(client_factory, answer(None, "1s"), answer(None, "2s")) == [None, None]
    assert read(client_factory, answer(5000, None), answer(5010, None)) == [None, None]


def test_api_stopped_container_uses_nothing(client_factory):
    assert read(client_factory, answer(5000, "1s", state="exited")) == [0.0]
