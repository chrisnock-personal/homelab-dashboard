"""Internet outage log (#167): what counts as an outage, restarts, pruning, the sign-in route, and the Settings check.
Sample addresses only (example.net, 192.0.2.x). No network: the probe is a fake."""

import pytest
from fastapi.testclient import TestClient

import time

import internet_outages as io
from app import create_app
from conftest import SITE, pve_settings, sign_in_admin

NOW = 1_800_000_000


def run(monitor, at, results):
    monitor.round(at, results)


def test_parse_targets_accepts_names_and_addresses_and_refuses_the_rest():
    assert io.parse_targets("") == []
    assert io.parse_targets(" example.net , 192.0.2.53,example.net ") == ["example.net", "192.0.2.53"]
    for bad in ["http://example.net", "example.net:443", "-x", "a" * 300, ",".join(f"h{i}.example.net" for i in range(6))]:
        with pytest.raises(ValueError):
            io.parse_targets(bad)


def test_one_address_failing_is_not_an_outage(tmp_path):
    log = io.OutageLog(tmp_path / "o.db")
    monitor = io.Monitor(log, ["example.net", "192.0.2.53"])
    for k in range(5):
        run(monitor, NOW + 60 * k, {"example.net": False, "192.0.2.53": True})
    assert log.open_outage() is None and log.recent(NOW + 600) == []
    log.close()


def test_all_failing_twice_starts_at_the_first_failed_round_and_ends_when_one_answers(tmp_path):
    log = io.OutageLog(tmp_path / "o.db")
    monitor = io.Monitor(log, ["example.net", "192.0.2.53"])
    run(monitor, NOW, {"example.net": True, "192.0.2.53": True})
    run(monitor, NOW + 60, {"example.net": False, "192.0.2.53": False})
    assert log.open_outage() is None  # one round is not enough
    run(monitor, NOW + 120, {"example.net": False, "192.0.2.53": False})
    assert log.open_outage() == (1, NOW + 60)  # starts at the first failed round
    run(monitor, NOW + 180, {"example.net": False, "192.0.2.53": True})
    rows = log.recent(NOW + 200)
    assert rows == [(1, NOW + 60, NOW + 180)]
    log.close()


def test_a_short_glitch_that_is_not_confirmed_is_not_recorded(tmp_path):
    log = io.OutageLog(tmp_path / "o.db")
    monitor = io.Monitor(log, ["example.net"])
    run(monitor, NOW, {"example.net": False})
    run(monitor, NOW + 60, {"example.net": True})
    run(monitor, NOW + 120, {"example.net": False})
    assert log.recent(NOW + 200) == []
    log.close()


def test_duration_is_right_across_a_restart(tmp_path):
    path = tmp_path / "o.db"
    log = io.OutageLog(path)
    monitor = io.Monitor(log, ["example.net"])
    run(monitor, NOW, {"example.net": False})
    run(monitor, NOW + 60, {"example.net": False})
    log.close()  # the dashboard restarts in the middle of the outage

    log = io.OutageLog(path)
    monitor = io.Monitor(log, ["example.net"])
    run(monitor, NOW + 120, {"example.net": False})  # a short restart: still down, no second outage
    assert len(log.recent(NOW + 400)) == 1
    run(monitor, NOW + 180, {"example.net": True})
    assert log.recent(NOW + 400) == [(1, NOW, NOW + 180)]
    state = io.state_of(log, NOW + 400, NOW + 400)
    assert state["outages"][0]["seconds"] == 180 and state["state"] == "up"
    log.close()


def test_a_long_gap_without_checks_drops_the_open_outage_instead_of_inventing_its_end(tmp_path):
    path = tmp_path / "o.db"
    log = io.OutageLog(path)
    monitor = io.Monitor(log, ["example.net"])
    run(monitor, NOW, {"example.net": False})
    run(monitor, NOW + 60, {"example.net": False})
    assert log.open_outage() == (1, NOW)
    log.close()  # the server is off for days; nothing is checked meanwhile

    log = io.OutageLog(path)
    monitor = io.Monitor(log, ["example.net"])
    run(monitor, NOW + 3 * io.DAY, {"example.net": True})  # the line is up when checks resume
    assert log.recent(NOW + 3 * io.DAY + 60) == []  # no days-long outage was observed, so none is recorded
    assert log.open_outage() is None
    log.close()


def test_turning_checks_off_or_changing_addresses_drops_an_open_outage(tmp_path):
    log = io.OutageLog(tmp_path / "o.db")
    monitor = io.Monitor(log, ["example.net"])
    run(monitor, NOW, {"example.net": False})
    run(monitor, NOW + 60, {"example.net": False})
    assert log.open_outage() == (1, NOW)
    log.drop_open()  # what the sampler does when addresses are cleared or changed
    assert log.open_outage() is None and log.recent(NOW + 600) == []
    log.close()


def test_old_outages_are_pruned_and_an_open_one_is_never_pruned(tmp_path):
    log = io.OutageLog(tmp_path / "o.db")
    old = log.start(NOW - 40 * io.DAY)
    log.end(old, NOW - 39 * io.DAY)
    recent = log.start(NOW - 2 * io.DAY)
    log.end(recent, NOW - io.DAY)
    still_open = log.start(NOW - 45 * io.DAY)
    log.prune(NOW)
    assert log.open_outage() == (still_open, NOW - 45 * io.DAY)
    assert [i for i, _, _ in log.recent(NOW)] == [recent]
    log.close()


def test_the_route_needs_sign_in_and_shows_the_outages(tmp_path):
    seeded = io.OutageLog(tmp_path / "o.db")
    a = seeded.start(int(time.time()) - 3600)
    seeded.end(a, int(time.time()) - 3500)
    seeded.close()
    app = create_app(pve_settings(), internet_outages_file=tmp_path / "o.db", bookmarks_file=tmp_path / "b.json")
    client = TestClient(app, base_url=SITE)
    assert client.get("/api/internet-outages").status_code == 401
    sign_in_admin(client)
    body = client.get("/api/internet-outages").json()
    assert body["configured"] is False and body["state"] == "up"
    assert body["outages"][0]["seconds"] == 100 and body["keep_days"] == io.KEEP_DAYS


def test_settings_field_normalises_the_addresses():
    import config_fields
    assert config_fields.check_internet_targets(" example.net,192.0.2.53 ") == "example.net, 192.0.2.53"
    with pytest.raises(ValueError):
        config_fields.check_internet_targets("https://example.net")


def test_first_round_is_kept_and_failing_count_is_reported(tmp_path):
    """#184: the first round ever recorded is kept (days before it are no data on the card), and the number of
    addresses that failed in the last round is reported so the card can show Checking."""
    log = io.OutageLog(tmp_path / "o.db")
    assert log.first_round() is None
    monitor = io.Monitor(log, ["example.net", "192.0.2.53"])
    monitor.round(NOW, {"example.net": True, "192.0.2.53": False})
    monitor.round(NOW + 60, {"example.net": True, "192.0.2.53": True})
    assert log.first_round() == NOW
    assert monitor.failing == 0
    state = io.state_of(log, NOW + 60, NOW + 60, failing=1)
    assert state["watch_since"] == NOW and state["failing"] == 1 and state["state"] == "up"
    log.close()
