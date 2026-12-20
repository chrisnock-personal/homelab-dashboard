"""Family calendar: month grids, leap years, clock changes, several events a day, checks and file safety."""
from datetime import date

import pytest

from events import EventStore, expand, month_grid, normalise, parse_month
from people import PeopleError


@pytest.fixture
def store(tmp_path):
    return EventStore(tmp_path / "events.json")


def add(store, **fields):
    base = {"title": "Dentist", "person_id": "p1", "date": "2026-12-22", "all_day": False, "start": "09:00", "end": "09:30"}
    return store.add({**base, **fields}, created_by="p1")


def test_month_grid_is_six_weeks_monday_first_for_any_weekday():
    # Dec 2026 starts on a Tuesday; Nov 2026 starts on a Sunday; Jun 2026 starts on a Monday.
    assert month_grid(date(2026, 12, 1)) == (date(2026, 11, 30), date(2027, 1, 10))
    assert month_grid(date(2026, 11, 1))[0] == date(2026, 10, 26)
    assert month_grid(date(2026, 6, 1))[0] == date(2026, 6, 1)
    for first in (date(2026, 1, 1), date(2026, 2, 1), date(2026, 3, 1)):
        start, end = month_grid(first)
        assert start.weekday() == 0 and (end - start).days == 41


def test_leap_day_is_a_real_day_only_in_leap_years(store):
    leap = add(store, date="2028-02-29", title="Leap day")
    assert leap["date"] == "2028-02-29"
    with pytest.raises(PeopleError) as err:
        add(store, date="2027-02-29")
    assert err.value.status == 400


def test_a_clock_change_does_not_move_a_timed_event(store):
    # 29 March 2026 is a clock-change day in many countries; the time is stored as typed.
    event = add(store, date="2026-03-29", start="02:30", end="03:30")
    assert (event["start"], event["end"]) == ("02:30", "03:30")
    days = expand([event], date(2026, 3, 1), date(2026, 3, 31))
    assert [e["start"] for e in days["2026-03-29"]] == ["02:30"]


def test_several_events_a_day_come_back_sorted_all_day_first(store):
    add(store, title="Late", start="18:00", end="19:00")
    add(store, title="Early", start="08:00", end="08:30")
    add(store, title="Holiday", all_day=True, start=None, end=None)
    add(store, title="Also early", start="08:00", end="08:15")
    day = expand(store.in_range(date(2026, 12, 22), date(2026, 12, 22)), date(2026, 12, 22), date(2026, 12, 22))["2026-12-22"]
    assert [e["title"] for e in day] == ["Holiday", "Also early", "Early", "Late"]  # the page shows two, then "+2 more"


def test_a_multi_day_event_shows_on_each_day_in_the_month_only(store):
    event = add(store, title="Trip", date="2026-12-30", end_date="2027-01-02", all_day=True, start=None, end=None)
    first, last = month_grid(date(2026, 12, 1))
    days = expand([event], first, last)
    assert sorted(days) == ["2026-12-30", "2026-12-31", "2027-01-01", "2027-01-02"]


@pytest.mark.parametrize("fields", [
    {"title": ""}, {"title": "x" * 81}, {"title": "Bad\x07bell"},
    {"start": "25:00"}, {"start": "9am"}, {"start": None, "end": None},
    {"start": "10:00", "end": "09:00"}, {"end_date": "2026-12-21"},
    {"end_date": "2028-01-01"}, {"person_id": ""}, {"date": "2026-13-01"},
])
def test_bad_events_are_refused(fields):
    base = {"title": "Dentist", "person_id": "p1", "date": "2026-12-22", "start": "09:00", "end": "09:30"}
    with pytest.raises(PeopleError) as err:
        normalise({**base, **fields})
    assert err.value.status == 400


def test_text_is_kept_as_typed_for_the_page_to_show_as_plain_text(store):
    event = add(store, title="<img src=x onerror=alert(1)>")
    assert event["title"] == "<img src=x onerror=alert(1)>"  # the page sets text, never HTML


def test_edit_changes_the_event_and_delete_removes_it(store):
    event = add(store)
    changed = store.edit(event["id"], {"title": "Dentist (moved)", "start": "10:00", "end": "10:30"})
    assert changed["title"] == "Dentist (moved)" and changed["start"] == "10:00" and changed["id"] == event["id"]
    store.delete(event["id"])
    assert store.raw() == []
    with pytest.raises(PeopleError) as err:
        store.edit(event["id"], {"title": "gone"})
    assert err.value.status == 404


def test_data_survives_a_restart_and_a_backup_is_kept(tmp_path):
    path = tmp_path / "events.json"
    first = EventStore(path)
    add(first, title="Kept")
    add(first, title="Also kept")
    again = EventStore(path)  # a new store reads the same file, as after a restart
    assert sorted(e["title"] for e in again.raw()) == ["Also kept", "Kept"]
    assert (tmp_path / "events.json.bak").exists()


def test_a_damaged_file_is_reported_not_overwritten(tmp_path):
    path = tmp_path / "events.json"
    path.write_text("{not json", encoding="utf-8")
    store = EventStore(path)
    with pytest.raises(PeopleError) as err:
        add(store)
    assert err.value.status == 500
    assert path.read_text(encoding="utf-8") == "{not json"


def test_month_text_is_checked():
    assert parse_month("2028-02", date(2026, 12, 1)) == date(2028, 2, 1)
    assert parse_month(None, date(2026, 12, 20)) == date(2026, 12, 1)
    with pytest.raises(PeopleError):
        parse_month("2026-13", date(2026, 12, 1))


@pytest.mark.parametrize("value", ["false", "true", 0, 1, None])
def test_all_day_must_be_a_real_yes_or_no(value):
    with pytest.raises(PeopleError) as err:
        normalise({"title": "Dentist", "person_id": "p1", "date": "2026-12-22", "all_day": value, "start": "09:00"})
    assert err.value.status == 400


def test_an_edit_keeps_a_former_members_event_with_its_owner(store):
    event = add(store, person_id="gone-member")
    changed = store.edit(event["id"], {"title": "Still theirs"})
    assert changed["person_id"] == "gone-member"
