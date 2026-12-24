"""Morning summary by ntfy (#166). Offline only: a fixed clock and a fake ntfy transport (httpx.MockTransport).
Sample names and numbers only; no real ntfy server and no real addresses (192.0.2.x examples)."""
import asyncio
import time
from datetime import datetime, time as dtime

import httpx
import pytest
from fastapi.testclient import TestClient

import morning
import ntfy
from conftest import SITE, sign_in_admin

DAY = datetime(2026, 12, 23, 8, 0)
AT = dtime(7, 30)
EPOCH = time.mktime(DAY.timetuple())


class Recorder:
    """Stands in for ntfy: returns the answers in order and remembers each message."""

    def __init__(self, answers=None):
        self.answers = list(answers or [])
        self.sent = []

    async def __call__(self, title, body):
        self.sent.append((title, body))
        return self.answers.pop(0) if self.answers else (True, "")


async def no_items():
    return []


def items(*lines):
    async def collect():
        return list(lines)
    return collect


def run(now, epoch, mode, collect, deliver, state):
    return asyncio.run(morning.run_once(now, epoch, morning.Settings(mode, AT), collect, deliver, state))


def test_time_must_be_hh_mm():
    assert morning.parse_time("07:30") == AT
    assert morning.parse_time(" 23:59 ") == dtime(23, 59)
    for bad in ["7:30", "24:00", "07:60", "noon", ""]:
        assert morning.parse_time(bad) is None, bad


def test_the_message_lists_items_and_says_when_clear():
    title, body = morning.build(["Disk \"media\" at 91%", "Certificate ends in 12 days", "Backup \"photos\" ran 9 days ago"], "2026-12-23")
    assert title == "Dashboard: 3 items"
    assert body.splitlines() == ["- Disk \"media\" at 91%", "- Certificate ends in 12 days", "- Backup \"photos\" ran 9 days ago"]
    assert morning.build(["one"], "2026-12-23")[0] == "Dashboard: 1 item"
    assert morning.build([], "2026-12-23")[0] == "Dashboard: all clear, 2026-12-23"


def test_nothing_is_due_before_the_time_or_twice_in_a_day():
    assert morning.is_due(datetime(2026, 12, 23, 7, 29), AT, "") is False
    assert morning.is_due(datetime(2026, 12, 23, 7, 30), AT, "") is True
    assert morning.is_due(datetime(2026, 12, 23, 9, 0), AT, "2026-12-23") is False
    assert morning.is_due(datetime(2026, 12, 24, 7, 30), AT, "2026-12-23") is True


def test_off_sends_nothing(tmp_path):
    send = Recorder()
    assert run(DAY, EPOCH, "off", items("Disk \"media\" at 91%"), send, morning.SummaryState(tmp_path / "s.json")) is None
    assert send.sent == []


def test_attention_sends_one_message_a_day_and_not_again_after_a_restart(tmp_path):
    path = tmp_path / "summary.json"
    send = Recorder()
    outcome = run(DAY, EPOCH, "attention", items("Disk \"media\" at 91%", "Certificate ends in 12 days"), send, morning.SummaryState(path))
    assert outcome == "2 items sent"
    assert send.sent == [("Dashboard: 2 items", "- Disk \"media\" at 91%\n- Certificate ends in 12 days")]
    # a restart reads the saved day, so the same day is not sent again
    assert run(DAY.replace(hour=9), EPOCH + 3600, "attention", items("x"), send, morning.SummaryState(path)) is None
    assert len(send.sent) == 1


def test_attention_sends_nothing_when_the_list_is_clear_and_records_why(tmp_path):
    send = Recorder()
    state = morning.SummaryState(tmp_path / "summary.json")
    assert run(DAY, EPOCH, "attention", no_items, send, state) == "not sent (list clear)"
    assert send.sent == []
    assert state.load()["log"][-1]["outcome"] == "not sent (list clear)"


def test_always_sends_an_all_clear_message(tmp_path):
    send = Recorder()
    assert run(DAY, EPOCH, "always", no_items, send, morning.SummaryState(tmp_path / "s.json")) == "all clear sent"
    assert send.sent[0][0] == "Dashboard: all clear, 2026-12-23"


def test_a_failed_send_does_not_count_as_sent_and_is_retried_later(tmp_path):
    path = tmp_path / "summary.json"
    send = Recorder([(False, "ntfy did not answer in time"), (True, "")])
    state = morning.SummaryState(path)
    first = run(DAY, EPOCH, "attention", items("Disk \"media\" at 91%"), send, state)
    assert first == "send failed (ntfy did not answer in time), will retry"
    assert state.load()["last_day"] == ""  # not done for the day
    # too soon: no second try for 15 minutes
    assert run(DAY, EPOCH + 60, "attention", items("Disk \"media\" at 91%"), send, state) is None
    assert len(send.sent) == 1
    # after 15 minutes it is sent and the day is done
    assert run(DAY, EPOCH + morning.RETRY_S + 1, "attention", items("Disk \"media\" at 91%"), send, state) == "1 item sent"
    assert state.load()["last_day"] == "2026-12-23"
    assert len(send.sent) == 2


def test_the_log_keeps_the_last_ten_entries(tmp_path):
    state = morning.SummaryState(tmp_path / "summary.json")
    for day in range(12):
        now = datetime(2026, 12, 1 + day, 8, 0)
        run(now, time.mktime(now.timetuple()), "attention", no_items, Recorder(), state)
    assert len(state.load()["log"]) == morning.KEEP_LOG


def test_the_real_notifier_posts_names_and_numbers_only(tmp_path):
    seen = []

    def handler(request):
        seen.append((request.headers["Title"], request.content.decode()))
        return httpx.Response(200, json={"id": "x"})

    notifier = ntfy.Notifier("https://ntfy.example", "homelab-alerts", "", httpx.MockTransport(handler))
    state = morning.SummaryState(tmp_path / "summary.json")
    outcome = run(DAY, EPOCH, "attention", items("Disk \"media\" at 91%"),
                  lambda t, b: notifier.deliver(t, b, priority="default", tags="sunrise"), state)
    assert outcome == "1 item sent"
    assert seen == [("Dashboard: 1 item", "- Disk \"media\" at 91%")]
    assert "192.0.2" not in seen[0][1]


def test_the_state_file_is_only_read_when_it_is_valid(tmp_path):
    path = tmp_path / "summary.json"
    path.write_text("not json", encoding="utf-8")
    assert morning.SummaryState(path).load() == {"last_day": "", "last_attempt": 0.0, "log": []}


# The app: the job runs from the app's own lifespan, with the fixed clock and the fake ntfy transport

def test_the_app_sends_one_summary_through_its_own_job(tmp_path, monkeypatch, people_file):
    import app as app_module
    from conftest import pve_settings

    monkeypatch.setenv("NTFY_URL", "https://ntfy.example")
    monkeypatch.setenv("NTFY_TOPIC", "homelab-alerts")
    monkeypatch.setenv("MORNING_SUMMARY", "always")
    monkeypatch.setenv("MORNING_SUMMARY_TIME", "07:30")
    posts = []

    def handler(request):
        posts.append(request.headers["Title"])
        return httpx.Response(200, json={"id": "x"})

    app = app_module.create_app(
        pve_settings(), ssh_runner=lambda *a, **k: "", people_file=people_file,
        pve_transport=httpx.MockTransport(lambda request: httpx.Response(500)),
        bookmarks_file=tmp_path / "bookmarks.json", activity_file=tmp_path / "activity.json",
        morning_file=tmp_path / "morning.json", morning_clock=lambda: DAY, morning_tick_s=0.01,
        ntfy_transport=httpx.MockTransport(handler),
    )
    with TestClient(app, base_url=SITE) as client:
        for _ in range(100):
            if posts:
                break
            time.sleep(0.02)
        time.sleep(0.05)
        assert len(posts) == 1, posts
        admin = sign_in_admin(client)
        body = admin.get("/api/morning-summary").json()
        assert body["mode"] == "always" and body["time"] == "07:30"
        assert body["log"][-1]["outcome"].endswith("sent")
        assert TestClient(app, base_url=SITE).get("/api/morning-summary").status_code == 401


def test_the_morning_settings_are_checked():
    import config_fields
    assert config_fields.check_morning_mode("Attention") == "attention"
    assert config_fields.check_morning_mode("") == "off"
    with pytest.raises(ValueError):
        config_fields.check_morning_mode("daily")
    assert config_fields.check_morning_time("07:30") == "07:30"
    with pytest.raises(ValueError):
        config_fields.check_morning_time("7.30")


def test_a_save_that_fails_after_a_send_does_not_send_again_in_the_same_run(tmp_path):
    blocked = tmp_path / "blocked"
    blocked.write_text("a file, so the folder cannot be made", encoding="utf-8")
    send = Recorder()
    state = morning.SummaryState(blocked / "summary.json")
    assert run(DAY, EPOCH, "attention", items("Disk \"media\" at 91%"), send, state) == "1 item sent"
    assert run(DAY.replace(hour=9), EPOCH + 3600, "attention", items("Disk \"media\" at 91%"), send, state) is None
    assert len(send.sent) == 1


def test_a_failed_source_is_named_and_counts_as_attention_in_the_app(tmp_path, monkeypatch, people_file):
    import app as app_module
    from conftest import pve_settings

    monkeypatch.setenv("NTFY_URL", "https://ntfy.example")
    monkeypatch.setenv("NTFY_TOPIC", "homelab-alerts")
    monkeypatch.setenv("MORNING_SUMMARY", "always")
    monkeypatch.setenv("MORNING_SUMMARY_TIME", "07:30")
    bodies = []

    def handler(request):
        bodies.append((request.headers["Title"], request.content.decode()))
        return httpx.Response(200, json={"id": "x"})

    app = app_module.create_app(
        pve_settings(), ssh_runner=lambda *a, **k: "", people_file=people_file,
        pve_transport=httpx.MockTransport(lambda request: httpx.Response(500)),
        bookmarks_file=tmp_path / "bookmarks.json", activity_file=tmp_path / "activity.json",
        morning_file=tmp_path / "morning.json", morning_clock=lambda: DAY, morning_tick_s=0.01,
        ntfy_transport=httpx.MockTransport(handler),
    )
    with TestClient(app, base_url=SITE):
        for _ in range(100):
            if bodies:
                break
            time.sleep(0.02)
    assert len(bodies) == 1
    title, body = bodies[0]
    assert "Could not check storage" in body
    assert title != "Dashboard: all clear, 2026-12-23"


class UnknownCertificate:
    """Stands in for the certificate checker: one certificate that could not be checked (sample name)."""

    def rows(self, warn_days, bad_days):
        return [{"names": ["vault.example.net"], "state": "unknown", "days_left": None}]

    async def run(self):
        await asyncio.sleep(3600)


def test_an_unchecked_certificate_is_named_and_never_all_clear(tmp_path, monkeypatch, people_file):
    import app as app_module
    from conftest import pve_settings

    monkeypatch.setenv("NTFY_URL", "https://ntfy.example")
    monkeypatch.setenv("NTFY_TOPIC", "homelab-alerts")
    monkeypatch.setenv("MORNING_SUMMARY", "always")
    monkeypatch.setenv("MORNING_SUMMARY_TIME", "07:30")
    bodies = []

    def handler(request):
        bodies.append((request.headers["Title"], request.content.decode()))
        return httpx.Response(200, json={"id": "x"})

    app = app_module.create_app(
        pve_settings(), ssh_runner=lambda *a, **k: "", people_file=people_file,
        pve_transport=httpx.MockTransport(lambda request: httpx.Response(200, json={"data": []})),
        bookmarks_file=tmp_path / "bookmarks.json", activity_file=tmp_path / "activity.json",
        morning_file=tmp_path / "morning.json", morning_clock=lambda: DAY, morning_tick_s=0.01,
        ntfy_transport=httpx.MockTransport(handler), certificate_checker=UnknownCertificate(),
    )
    with TestClient(app, base_url=SITE):
        for _ in range(100):
            if bodies:
                break
            time.sleep(0.02)
    assert len(bodies) == 1
    title, body = bodies[0]
    assert "Could not check certificate for vault.example.net" in body
    assert title != "Dashboard: all clear, 2026-12-23"


def test_ip_addresses_are_never_used_as_certificate_names():
    import app as app_module
    assert app_module._is_ip_text("192.0.2.10") is True
    assert app_module._is_ip_text("[2001:db8::1]") is True
    assert app_module._is_ip_text("grafana.example.net") is False
