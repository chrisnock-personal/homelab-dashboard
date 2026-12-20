"""Chores: week boundaries, repeats, ticks and undo, edits that keep past weeks, two devices, file safety."""
from datetime import date

import pytest

from chores import ChoreStore, monday_of, total_by_person
from people import PeopleError

SUN = date(2026, 12, 20)   # a Sunday
MON = date(2026, 12, 21)   # the next Monday


@pytest.fixture
def store(tmp_path):
    return ChoreStore(tmp_path / "chores.json")


def add(store, today, **fields):
    base = {"title": "Tidy room", "person_id": "p1", "points": 3, "repeat": "once", "start": today.isoformat()}
    return store.add({**base, **fields}, today)


def week_of(store, day, today=None):
    return store.week(monday_of(day), today or day)


def test_the_week_runs_monday_to_sunday_and_turns_over_at_midnight(store):
    add(store, SUN, title="Sunday job", repeat="daily", start="2026-12-14")
    days = {i["date"] for i in week_of(store, SUN) if i["title"] == "Sunday job"}
    assert days == {"2026-12-14", "2026-12-15", "2026-12-16", "2026-12-17", "2026-12-18", "2026-12-19", "2026-12-20"}
    assert "2026-12-21" not in days
    assert {i["date"] for i in week_of(store, MON) if i["title"] == "Sunday job"} >= {"2026-12-21"}


def test_daily_weekly_and_once(store):
    add(store, MON, title="Daily", repeat="daily")
    add(store, MON, title="Weekly", repeat="weekly")
    add(store, MON, title="Once", repeat="once")
    week = week_of(store, MON)
    count = lambda t: sum(1 for i in week if i["title"] == t)
    assert (count("Daily"), count("Weekly"), count("Once")) == (7, 1, 1)


def test_tick_and_undo_only_on_the_due_day(store):
    chore = add(store, MON, repeat="daily")
    store.tick(chore["id"], MON, "p1", "2026-12-21T08:00:00Z", today=MON)
    item = [i for i in week_of(store, MON, MON) if i["chore_id"] == chore["id"] and i["date"] == "2026-12-21"][0]
    assert item["done"] == {"by": "p1", "at": "2026-12-21T08:00:00Z"}
    store.untick(chore["id"], MON, today=MON)
    assert store.raw()[0]["done"] == {}
    with pytest.raises(PeopleError) as late:
        store.tick(chore["id"], MON, "p1", "x", today=date(2026, 12, 22))
    assert late.value.status == 409  # a missed chore stays missed


def test_two_devices_ticking_at_once_keep_the_first_record(store):
    chore = add(store, MON)
    first = store.tick(chore["id"], MON, "p1", "2026-12-21T08:00:00Z", today=MON)
    second = store.tick(chore["id"], MON, "p2", "2026-12-21T08:00:01Z", today=MON)
    assert first == second == {"by": "p1", "at": "2026-12-21T08:00:00Z"}


def test_a_date_that_is_not_due_is_refused(store):
    chore = add(store, MON, repeat="weekly")
    with pytest.raises(PeopleError):
        store.tick(chore["id"], date(2026, 12, 22), "p1", "x", today=date(2026, 12, 22))


def test_an_edit_changes_this_week_onwards_and_keeps_past_weeks(store):
    chore = add(store, date(2026, 12, 14), title="Bins", repeat="weekly", points=2)
    store.tick(chore["id"], date(2026, 12, 14), "p1", "2026-12-14T09:00:00Z", today=date(2026, 12, 14))
    before = week_of(store, date(2026, 12, 14), date(2026, 12, 14))
    new = store.edit(chore["id"], {"title": "Recycling", "points": 5}, today=MON)
    assert new["id"] != chore["id"] and new["start"] == "2026-12-21"
    after_old_week = week_of(store, date(2026, 12, 14), MON)
    assert [(i["title"], i["points"], i["done"]) for i in after_old_week] == [(i["title"], i["points"], i["done"]) for i in before]
    next_week = week_of(store, date(2026, 12, 21), MON)
    assert next_week[0]["title"] == "Recycling" and next_week[0]["points"] == 5


def test_a_delete_keeps_past_weeks_and_removes_this_one(store):
    chore = add(store, date(2026, 12, 14), title="Dishes", repeat="daily")
    store.delete(chore["id"], today=MON)
    assert week_of(store, date(2026, 12, 14), MON)  # the old week still shows the chore
    assert not week_of(store, MON, MON)


def test_points_and_titles_are_checked(store):
    for bad in [{"points": -1}, {"points": 101}, {"points": True}, {"points": "3"}]:
        with pytest.raises(PeopleError):
            add(store, MON, **bad)
    with pytest.raises(PeopleError):
        add(store, MON, title="")
    with pytest.raises(PeopleError):
        add(store, MON, title="x" * 61)
    with pytest.raises(PeopleError):
        add(store, MON, repeat="hourly")


def test_data_survives_a_restart_and_is_backed_up(tmp_path):
    path = tmp_path / "chores.json"
    chore = ChoreStore(path).add({"title": "Feed cat", "person_id": "p1", "points": 1, "repeat": "daily"}, MON)
    ChoreStore(path).tick(chore["id"], MON, "p1", "t", today=MON)
    add_again = ChoreStore(path).add({"title": "Water plants", "person_id": "p2", "points": 1, "repeat": "weekly"}, MON)
    assert {c["title"] for c in ChoreStore(path).raw()} == {"Feed cat", "Water plants"}
    assert ChoreStore(path).backup.exists() and add_again


def test_a_damaged_file_is_reported_not_overwritten(tmp_path):
    path = tmp_path / "chores.json"
    path.write_text("{bad")
    with pytest.raises(PeopleError) as err:
        ChoreStore(path).week(MON, MON)
    assert err.value.status == 500 and path.read_text() == "{bad"


def test_totals_per_person(store):
    a = add(store, MON, person_id="p1", points=3, repeat="daily")
    add(store, MON, person_id="p2", points=2)
    store.tick(a["id"], MON, "p1", "t", today=MON)
    totals = total_by_person(week_of(store, MON, MON))
    assert totals["p1"] == {"due": 7, "done": 1, "points": 3, "points_due": 21}
    assert totals["p2"]["points"] == 0


def test_an_edit_keeps_a_weekly_chores_weekday(store):
    thursday = date(2026, 12, 3)  # a Thursday
    chore = add(store, thursday, title="Bins", repeat="weekly")
    store.edit(chore["id"], {"points": 4}, today=date(2026, 12, 22))
    later = week_of(store, date(2026, 12, 24), date(2026, 12, 22))
    assert [i["date"] for i in later] == ["2026-12-24"]  # still a Thursday, not a Monday
    assert [i["date"] for i in week_of(store, date(2026, 12, 14), date(2026, 12, 22))] == ["2026-12-17"]


def test_a_past_one_off_chore_cannot_be_moved_into_this_week(store):
    chore = add(store, date(2026, 12, 16), title="Post form")  # one-off on a Wednesday
    with pytest.raises(PeopleError) as err:
        store.edit(chore["id"], {"title": "Post form (late)"}, today=MON)
    assert err.value.status == 400
    assert not week_of(store, MON, MON)  # it did not reappear this Monday
    assert [i["date"] for i in week_of(store, date(2026, 12, 14), MON)] == ["2026-12-16"]


def test_a_one_off_edited_this_week_stays_on_its_weekday(store):
    chore = add(store, date(2026, 12, 23), title="Dentist")  # Wednesday next week
    store.edit(chore["id"], {"points": 2}, today=MON)
    assert [i["date"] for i in week_of(store, date(2026, 12, 23), MON)] == ["2026-12-23"]


def test_editing_a_future_one_off_keeps_its_date(store):
    chore = add(store, date(2027, 1, 7), title="Dentist")  # a future one-off
    store.edit(chore["id"], {"points": 2}, today=date(2026, 12, 22))
    assert [i["date"] for i in week_of(store, date(2027, 1, 7), date(2026, 12, 22))] == ["2027-01-07"]

def test_an_edit_of_a_deleted_chore_does_not_bring_it_back(store):
    chore = add(store, date(2026, 12, 7), title="Holiday rota", repeat="weekly")
    store.delete(chore["id"], today=MON)
    with pytest.raises(PeopleError) as err:
        store.edit(chore["id"], {"points": 9}, today=date(2026, 12, 28))
    assert err.value.status == 409
    assert not week_of(store, date(2026, 12, 28), date(2026, 12, 28))
