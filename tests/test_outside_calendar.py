"""Home Assistant calendars shown read-only on the family calendar (#29). Sample data only; a fake Home Assistant answers."""
import asyncio
import dataclasses
import json
from datetime import date

import httpx
from fastapi.testclient import TestClient

from app import create_app
from conftest import SITE, admin_client, healthy_routes, make_pve_transport, pve_settings
from outside_calendar import CACHE_SECONDS, RETRY_SECONDS, OutsideCalendars, parse_calendars, to_event
from people import PeopleStore
from smarthome import HomeAssistant

TOKEN = "tok-sample-not-real"


def settings_with_calendars(pairs=(("calendar.family", "sam"),)):
    return dataclasses.replace(pve_settings(), ha_url="http://ha.example.net:8123", ha_token=TOKEN, ha_calendars=tuple(pairs))


class FakeHA:
    """Answers /api/calendars/<entity> with the events it holds; can be switched off to act as unreachable."""

    def __init__(self, events=None, calendars=None):
        self.events = dict(events or {})
        self.calendars = list(calendars or [])
        self.down = False
        self.requests = []

    def transport(self):
        return httpx.MockTransport(self.handler)

    def handler(self, request):
        self.requests.append(str(request.url))
        if self.down:
            raise httpx.ConnectError("refused")
        if request.url.path == "/api/calendars":
            return httpx.Response(200, json=self.calendars)
        entity = request.url.path.rsplit("/", 1)[-1]
        if request.url.path.startswith("/api/calendars/") and entity in self.events:
            return httpx.Response(200, json=self.events[entity])
        return httpx.Response(404, json={"message": "Not found"})


def timed(summary, start, end):
    return {"summary": summary, "start": {"dateTime": start}, "end": {"dateTime": end}}


def all_day(summary, start, end):
    return {"summary": summary, "start": {"date": start}, "end": {"date": end}}


def test_calendar_setting_keeps_valid_pairs_and_skips_bad_ones():
    assert parse_calendars("calendar.family=sam, calendar.school_term=mia, nonsense, calendar.x=, =sam, calendar.ok=") == (
        ("calendar.family", "sam"), ("calendar.school_term", "mia"))
    assert parse_calendars("") == ()


def test_all_day_end_is_exclusive_and_multi_day_events_span_days():
    event = to_event(all_day("Holiday", "2026-12-24", "2026-12-27"), "calendar.family", "sam")
    assert (event["date"], event["end_date"], event["all_day"], event["start"]) == ("2026-12-24", "2026-12-26", True, None)
    single = to_event(all_day("Birthday", "2026-12-25", "2026-12-26"), "calendar.family", "sam")
    assert single["end_date"] == "2026-12-25"


def test_timed_events_keep_the_wall_clock_home_assistant_reports_and_a_midnight_end_ends_the_day_before():
    event = to_event(timed("Club", "2026-03-29T01:30:00+01:00", "2026-03-29T03:00:00+02:00"), "calendar.family", "sam")
    assert (event["start"], event["end"], event["date"], event["end_date"]) == ("01:30", "03:00", "2026-03-29", "2026-03-29")
    overnight = to_event(timed("Camp", "2026-12-30T22:00:00+00:00", "2026-12-31T00:00:00+00:00"), "calendar.family", "sam")
    assert (overnight["date"], overnight["end_date"], overnight["end"]) == ("2026-12-30", "2026-12-30", None)


def test_titles_are_plain_text_and_short():
    script = to_event(timed("<img src=x onerror=alert(1)>\x07 Dinner " + "x" * 200, "2026-12-24T18:00:00+00:00",
                            "2026-12-24T19:00:00+00:00"), "calendar.family", "sam")
    assert "\x07" not in script["title"] and len(script["title"]) <= 80 and script["readonly"] is True
    assert to_event({"summary": "No times", "start": {}}, "calendar.family", "sam") is None


def test_reads_are_cached_for_fifteen_minutes_and_a_failure_keeps_the_last_copy_with_its_age():
    fake = FakeHA({"calendar.family": [all_day("Holiday", "2026-12-24", "2026-12-25")]})
    ha = HomeAssistant("http://ha.example.net:8123", TOKEN, fake.transport())
    clock = [1000.0]
    outside = OutsideCalendars(lambda: (ha, (("calendar.family", "sam"),)), clock=lambda: clock[0])
    first, last = date(2026, 11, 30), date(2027, 1, 10)

    got = asyncio.run(outside.grid(first, last))
    assert [e["title"] for e in got["events"]] == ["Holiday"] and got["calendars"][0]["state"] == "ok"
    asyncio.run(outside.grid(first, last))
    assert len(fake.requests) == 1  # the second page load used the copy

    clock[0] += CACHE_SECONDS + 1
    fake.down = True
    stale = asyncio.run(outside.grid(first, last))
    assert [e["title"] for e in stale["events"]] == ["Holiday"]
    assert stale["calendars"][0]["state"] == "stale" and stale["calendars"][0]["age_minutes"] == 15

    asyncio.run(outside.grid(first, last))
    assert len(fake.requests) == 2  # within the retry wait, Home Assistant is not asked again

    clock[0] += RETRY_SECONDS + 1
    asyncio.run(outside.grid(first, last))
    assert len(fake.requests) == 3


def test_no_copy_and_unreachable_says_so_and_shows_no_events():
    fake = FakeHA()
    fake.down = True
    ha = HomeAssistant("http://ha.example.net:8123", TOKEN, fake.transport())
    outside = OutsideCalendars(lambda: (ha, (("calendar.family", "sam"),)))
    got = asyncio.run(outside.grid(date(2026, 11, 30), date(2027, 1, 10)))
    assert got["events"] == [] and got["calendars"][0]["state"] == "unreachable"
    assert TOKEN not in json.dumps(got)


def test_signed_out_visitors_never_see_outside_events_and_members_do(tmp_path):
    fake = FakeHA({"calendar.family": [timed("Parents evening", "2026-12-24T18:00:00+00:00", "2026-12-24T19:00:00+00:00")]})
    app = create_app(settings_with_calendars(), bookmarks_file=tmp_path / "b.json", people_file=tmp_path / "people.json",
                     chores_file=tmp_path / "c.json", events_file=tmp_path / "e.json",
                     pve_transport=make_pve_transport(healthy_routes()), ha_transport=fake.transport())
    anon = TestClient(app, base_url=SITE)
    admin = admin_client(tmp_path / "people.json", app)

    assert anon.get("/api/calendar?month=2026-12").status_code == 401  # the whole calendar needs a sign-in
    assert not any("/api/calendars/" in url for url in fake.requests)

    signed_in = admin.get("/api/calendar?month=2026-12").json()
    day = signed_in["days"]["2026-12-24"][0]
    assert day["title"] == "Parents evening" and day["readonly"] is True and day["source"] == "Home Assistant: family"
    assert signed_in["outside"][0]["state"] == "ok" and TOKEN not in json.dumps(signed_in)
    assert admin.patch(f"/api/calendar/events/{day['id']}", json={"title": "Changed"}).status_code == 404  # not an event of the family's


def sources_app(tmp_path, monkeypatch, fake):
    monkeypatch.setenv("CONFIG_DB", str(tmp_path / "config.db"))
    return create_app(settings_with_calendars(()), bookmarks_file=tmp_path / "b.json", people_file=tmp_path / "people.json",
                      chores_file=tmp_path / "c.json", events_file=tmp_path / "e.json",
                      pve_transport=make_pve_transport(healthy_routes()), ha_transport=fake.transport())


def test_calendar_sources_are_admin_only_and_list_names_not_ids(tmp_path, monkeypatch):
    fake = FakeHA(calendars=[{"entity_id": "calendar.family", "name": "Family"}, {"entity_id": "sensor.power", "name": "Power"}])
    app = sources_app(tmp_path, monkeypatch, fake)
    anon = TestClient(app, base_url=SITE)
    admin = admin_client(tmp_path / "people.json", app)
    member = PeopleStore(tmp_path / "people.json").add("Kid", "#aa5500", "4321", False)
    kid = TestClient(app, base_url=SITE)
    assert kid.post("/api/session", json={"id": member["id"], "pin": "4321"}).status_code == 200

    assert anon.get("/api/calendar/sources").status_code == 401 and anon.put("/api/calendar/sources", json={"calendars": []}).status_code == 401
    assert kid.get("/api/calendar/sources").status_code == 403 and kid.put("/api/calendar/sources", json={"calendars": []}).status_code == 403

    body = admin.get("/api/calendar/sources").json()
    assert body["available"] == [{"entity": "calendar.family", "name": "Family"}] and body["available_error"] == ""
    assert body["calendars"] == [] and body["saved"] is True
    assert {p["name"] for p in body["people"]} == {"Owner", "Kid"}


def test_calendar_sources_say_why_when_home_assistant_is_down(tmp_path, monkeypatch):
    fake = FakeHA()
    fake.down = True
    admin = admin_client(tmp_path / "people.json", sources_app(tmp_path, monkeypatch, fake))
    body = admin.get("/api/calendar/sources").json()
    assert body["available"] == [] and body["available_error"] and TOKEN not in json.dumps(body)


def test_saving_calendars_checks_each_choice_then_applies_without_restart(tmp_path, monkeypatch):
    fake = FakeHA({"calendar.family": [timed("Parents evening", "2026-12-24T18:00:00+00:00", "2026-12-24T19:00:00+00:00")]},
                  calendars=[{"entity_id": "calendar.family", "name": "Family"}])
    app = sources_app(tmp_path, monkeypatch, fake)
    admin = admin_client(tmp_path / "people.json", app)
    sam = PeopleStore(tmp_path / "people.json").add("Sam", "#336699", "5678", False)
    url = "/api/calendar/sources"

    before = admin.get("/api/calendar?month=2026-12").json()
    assert before["days"].get("2026-12-24", []) == []  # nothing chosen yet, so no outside events
    bad = [
        {"calendars": [{"entity": "family", "person_id": sam["id"]}]},            # not a calendar id
        {"calendars": [{"entity": "calendar.family", "person_id": "nobody"}]},    # not a current person
        {"calendars": [{"entity": "calendar.family", "person_id": sam["id"]}] * 2},  # same calendar twice
        {"calendars": [{"entity": f"calendar.c{i}", "person_id": sam["id"]} for i in range(9)]},  # over the limit
        {"calendars": "all"},
    ]
    for payload in bad:
        assert admin.put(url, json=payload).status_code == 400, payload

    saved = admin.put(url, json={"calendars": [{"entity": "calendar.family", "person_id": sam["id"]}]})
    assert saved.status_code == 200 and saved.json() == {"ok": True, "calendars": 1}
    listed = admin.get(url).json()
    assert listed["calendars"] == [{"entity": "calendar.family", "person_id": sam["id"], "person_name": "Sam"}]

    # Applies at once: the same app now shows the Home Assistant event on the family calendar.
    after = admin.get("/api/calendar?month=2026-12").json()
    assert after["days"]["2026-12-24"][0]["title"] == "Parents evening" and after["days"]["2026-12-24"][0]["readonly"] is True
    assert TOKEN not in json.dumps(listed) and TOKEN not in json.dumps(after)


def test_remembered_copies_stay_bounded(monkeypatch):
    from datetime import timedelta

    from outside_calendar import MAX_CACHE_ENTRIES

    fake = FakeHA({"calendar.family": []})
    ha = HomeAssistant("http://ha.example.net:8123", TOKEN, fake.transport())
    outside = OutsideCalendars(lambda: (ha, (("calendar.family", "sam"),)))

    async def many_months():
        for i in range(MAX_CACHE_ENTRIES + 20):
            first = date(2020, 1, 1) + timedelta(days=31 * i)
            await outside.grid(first, first + timedelta(days=41))

    asyncio.run(many_months())
    assert len(outside._copies) <= MAX_CACHE_ENTRIES and len(outside._failed) <= MAX_CACHE_ENTRIES
