"""Down-alert history (#63): every send is recorded, kept 30 days, shown to a signed-in person. Sample data only."""

import asyncio
import json

import httpx
import pytest
from fastapi.testclient import TestClient

import ntfy
from alert_history import AlertHistory, summary
from app import create_app
from conftest import SITE, pve_settings, sign_in_admin

DAY = 86400


class Clock:
    def __init__(self, now=1_800_000_000.0):
        self.now = now

    def __call__(self):
        return self.now


def history(tmp_path, clock=None, **kwargs):
    return AlertHistory(tmp_path / "alert_history.jsonl", clock or Clock(), **kwargs)


def test_entries_are_newest_first_and_hold_the_reason(tmp_path):
    clock = Clock()
    log = history(tmp_path, clock)
    log.record("Plex", "down", True)
    clock.now += 60
    log.record("Plex", "recovered", False, "ntfy refused the message (HTTP 500)")
    entries = log.entries()
    assert [e["event"] for e in entries] == ["recovered", "down"]
    assert entries[0]["sent"] is False
    assert entries[0]["reason"] == "ntfy refused the message (HTTP 500)"


def test_entries_older_than_thirty_days_are_not_shown_and_are_dropped_on_write(tmp_path):
    clock = Clock()
    log = history(tmp_path, clock)
    log.record("Old", "down", True)
    clock.now += 31 * DAY
    assert log.entries() == []
    log.record("New", "down", True)
    lines = (tmp_path / "alert_history.jsonl").read_text().splitlines()
    assert [json.loads(line)["service"] for line in lines] == ["New"]


def test_the_history_keeps_only_the_newest_entries(tmp_path):
    clock = Clock()
    log = history(tmp_path, clock, max_entries=3)
    for n in range(5):
        clock.now += 1
        log.record(f"svc-{n}", "down", True)
    assert [e["service"] for e in log.entries()] == ["svc-4", "svc-3", "svc-2"]


def test_a_torn_line_is_skipped_not_fatal(tmp_path):
    log = history(tmp_path)
    log.record("Plex", "down", True)
    with (tmp_path / "alert_history.jsonl").open("a", encoding="utf-8") as fh:
        fh.write('{"time": 1, "serv')  # a crash in the middle of a write
    assert [e["service"] for e in log.entries()] == ["Plex"]


def test_an_unwritable_history_never_raises(tmp_path):
    blocker = tmp_path / "not-a-folder"
    blocker.write_text("x", encoding="utf-8")
    log = AlertHistory(blocker / "alert_history.jsonl", Clock())
    log.record("Plex", "down", True)  # must not raise: the status checks keep running
    assert log.entries() == []


def test_unknown_events_are_ignored(tmp_path):
    log = history(tmp_path)
    log.record("Plex", "sideways", True)
    assert log.entries() == []


def test_summary_counts_sent_recovered_failed_and_still_down():
    entries = [
        {"time": 4, "service": "Plex", "event": "down", "sent": False, "reason": "x"},
        {"time": 3, "service": "Jellyfin", "event": "recovered", "sent": True, "reason": ""},
        {"time": 2, "service": "Jellyfin", "event": "down", "sent": True, "reason": ""},
        {"time": 1, "service": "Pi-hole", "event": "down", "sent": True, "reason": ""},
    ]
    result = summary(sorted(entries, key=lambda e: -e["time"]))
    assert result == {"sent_down": 2, "recovered": 1, "failed": 1, "still_down": ["Pi-hole", "Plex"],
                      "still_down_since": {"Pi-hole": 1, "Plex": 4}}


def test_a_send_that_fails_says_why_in_words():
    def handler(request):
        raise httpx.ConnectError("no route", request=request)

    notifier = ntfy.Notifier("https://ntfy.example", "homelab-alerts", "", httpx.MockTransport(handler))
    sent, reason = asyncio.run(notifier.alert("Plex", "down"))
    assert sent is False and reason == "ntfy did not answer in time"


def test_a_refused_send_gives_the_status_code(tmp_path):
    notifier = ntfy.Notifier("https://ntfy.example", "homelab-alerts", "", httpx.MockTransport(lambda r: httpx.Response(401)))
    assert asyncio.run(notifier.alert("Plex", "recovered")) == (False, "ntfy refused the message (HTTP 401)")


@pytest.fixture
def ntfy_env(monkeypatch):
    monkeypatch.setenv("NTFY_URL", "https://ntfy.example")
    monkeypatch.setenv("NTFY_TOPIC", "homelab-alerts")


def test_a_refused_alert_is_kept_in_the_history_and_shown_to_a_signed_in_person(tmp_path, people_file, ntfy_env):
    posts = []

    def handler(request):
        posts.append(request.url.path)
        return httpx.Response(500)

    file = tmp_path / "alert_history.jsonl"
    app = create_app(pve_settings(), alert_history_file=file, people_file=people_file,
                     ntfy_transport=httpx.MockTransport(handler), bookmarks_file=tmp_path / "bookmarks.json")
    client = TestClient(app, base_url=SITE)
    asyncio.run(app.state.send_alert("https://192.0.2.80:8443", "down"))
    assert posts == ["/homelab-alerts"]
    app.state.people.add("Owner", "#336699", "1234", True)  # the gate applies once an admin exists
    assert client.get("/api/alerts/history").status_code == 401  # signed out: nothing shown
    sign_in_admin(client)
    body = client.get("/api/alerts/history").json()
    assert body["keep_days"] == 30
    assert body["entries"][0]["service"] == "https://192.0.2.80:8443"  # no bookmark name, so the address
    assert body["entries"][0]["sent"] is False
    assert body["entries"][0]["reason"] == "ntfy refused the message (HTTP 500)"
    assert body["summary"]["failed"] == 1
    assert body["summary"]["still_down"] == []  # no bookmark for this address, so nothing checks it any more


def test_the_history_uses_the_bookmark_name_when_there_is_one(tmp_path, people_file, ntfy_env):
    bookmarks = tmp_path / "bookmarks.json"
    bookmarks.write_text(json.dumps({"groups": [{"name": "Media", "links": [
        {"name": "Plex", "url": "https://192.0.2.80:8443", "check": True}]}], "services": []}), encoding="utf-8")
    app = create_app(pve_settings(), alert_history_file=tmp_path / "alert_history.jsonl", people_file=people_file,
                     ntfy_transport=httpx.MockTransport(lambda r: httpx.Response(200)), bookmarks_file=bookmarks)
    asyncio.run(app.state.send_alert("https://192.0.2.80:8443", "recovered"))
    client = sign_in_admin(TestClient(app, base_url=SITE))
    assert client.get("/api/alerts/history").json()["entries"][0]["service"] == "Plex"


def test_no_history_is_written_when_no_ntfy_is_set_up(tmp_path, people_file, monkeypatch):
    monkeypatch.delenv("NTFY_URL", raising=False)
    monkeypatch.delenv("NTFY_TOPIC", raising=False)
    file = tmp_path / "alert_history.jsonl"
    app = create_app(pve_settings(), alert_history_file=file, people_file=people_file, bookmarks_file=tmp_path / "bookmarks.json")
    asyncio.run(app.state.send_alert("https://192.0.2.80:8443", "down"))
    assert not file.exists()


ADDRESS = "https://192.0.2.80:8443"


class States:
    """What the status checker reports per address; unlisted addresses are not checked yet."""

    def __init__(self, states):
        self.states = states

    def status(self, key):
        return self.states.get(key, "unchecked")


def write_bookmarks(path, name):
    path.write_text(json.dumps({"groups": [{"name": "Media", "links": [
        {"name": name, "url": ADDRESS, "check": True}]}], "services": []}), encoding="utf-8")


def strip_for(tmp_path, people_file, states, name="Plex"):
    """A dashboard instance started now, with the bookmarks and checker it is given."""
    bookmarks = tmp_path / "bookmarks.json"
    write_bookmarks(bookmarks, name)
    app = create_app(pve_settings(), alert_history_file=tmp_path / "alert_history.jsonl", people_file=people_file,
                     ntfy_transport=httpx.MockTransport(lambda r: httpx.Response(200)), bookmarks_file=bookmarks,
                     status_checker=states)
    client = sign_in_admin(TestClient(app, base_url=SITE))
    return app, client, client.get("/api/alerts/history").json()["summary"]["still_down"]


def record_down(tmp_path, people_file, ntfy_env):
    app = create_app(pve_settings(), alert_history_file=tmp_path / "alert_history.jsonl", people_file=people_file,
                     ntfy_transport=httpx.MockTransport(lambda r: httpx.Response(200)),
                     bookmarks_file=tmp_path / "bookmarks.json")
    write_bookmarks(tmp_path / "bookmarks.json", "Plex")
    asyncio.run(app.state.send_alert(ADDRESS, "down"))


def test_strip_clears_after_a_restart_when_the_service_is_back_online(tmp_path, people_file, ntfy_env):
    from bookmarks import StatusChecker
    record_down(tmp_path, people_file, ntfy_env)
    checker = StatusChecker(lambda: {ADDRESS}, probe=lambda key: asyncio.sleep(0, result=True))
    asyncio.run(checker.check())  # the new instance's first round: the service answers
    _, _, still = strip_for(tmp_path, people_file, checker)
    assert still == []


def test_strip_keeps_a_service_that_is_still_down_after_a_restart(tmp_path, people_file, ntfy_env):
    record_down(tmp_path, people_file, ntfy_env)
    _, _, still = strip_for(tmp_path, people_file, States({ADDRESS: "down"}))
    assert still == ["Plex"]


def test_strip_keeps_a_service_that_has_not_been_checked_yet(tmp_path, people_file, ntfy_env):
    record_down(tmp_path, people_file, ntfy_env)
    _, _, still = strip_for(tmp_path, people_file, States({}))
    assert still == ["Plex"]


def test_strip_clears_when_the_bookmark_is_removed(tmp_path, people_file, ntfy_env):
    record_down(tmp_path, people_file, ntfy_env)
    bookmarks = tmp_path / "bookmarks.json"
    bookmarks.write_text(json.dumps({"groups": [], "services": []}), encoding="utf-8")
    app = create_app(pve_settings(), alert_history_file=tmp_path / "alert_history.jsonl", people_file=people_file,
                     ntfy_transport=httpx.MockTransport(lambda r: httpx.Response(200)), bookmarks_file=bookmarks,
                     status_checker=States({ADDRESS: "down"}))
    client = sign_in_admin(TestClient(app, base_url=SITE))
    assert client.get("/api/alerts/history").json()["summary"]["still_down"] == []


def test_strip_clears_when_the_bookmark_is_renamed(tmp_path, people_file, ntfy_env):
    record_down(tmp_path, people_file, ntfy_env)
    _, _, still = strip_for(tmp_path, people_file, States({ADDRESS: "down"}), name="Jellyfin")
    assert still == []


def test_an_unreadable_history_file_gives_a_readable_error(tmp_path, people_file, ntfy_env):
    (tmp_path / "alert_history.jsonl").mkdir()  # reading a directory fails like an unreadable file
    app = create_app(pve_settings(), alert_history_file=tmp_path / "alert_history.jsonl", people_file=people_file,
                     bookmarks_file=tmp_path / "bookmarks.json")
    client = sign_in_admin(TestClient(app, base_url=SITE))
    r = client.get("/api/alerts/history")
    assert r.status_code == 503
    assert "cannot be read" in r.json()["detail"]
