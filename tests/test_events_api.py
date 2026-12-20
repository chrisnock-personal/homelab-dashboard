"""Calendar over HTTP: anyone reads, members change only their own events, admins change any, backup is admin only."""
from fastapi.testclient import TestClient

from app import create_app
from conftest import SITE, admin_client, healthy_routes, make_pve_transport, pve_settings
from people import PeopleStore


def make_app(tmp_path):
    return create_app(
        pve_settings(), bookmarks_file=tmp_path / "bookmarks.json", people_file=tmp_path / "people.json",
        chores_file=tmp_path / "chores.json", events_file=tmp_path / "events.json",
        pve_transport=make_pve_transport(healthy_routes()),
    )


def member_client(app, people_path, name, pin):
    person = PeopleStore(people_path).add(name, "#cc6633", pin, False)
    client = TestClient(app, base_url=SITE)
    assert client.post("/api/session", json={"id": person["id"], "pin": pin}).status_code == 200
    return client, person["id"]


def event_body(person_id, **extra):
    return {"title": "Dentist", "person_id": person_id, "date": "2026-12-22", "start": "09:00", "end": "09:30", **extra}


def test_anyone_reads_the_month_but_only_signed_in_people_change_it(tmp_path):
    app = make_app(tmp_path)
    people_path = tmp_path / "people.json"
    admin = admin_client(people_path, app)
    sam, sam_id = member_client(app, people_path, "Sam", "2222")
    mia, mia_id = member_client(app, people_path, "Mia", "3333")
    anon = TestClient(app, base_url=SITE)

    view = anon.get("/api/calendar?month=2026-12")
    assert view.status_code == 200 and view.json()["grid_start"] == "2026-11-30" and view.json()["days"] == {}
    assert anon.post("/api/calendar/events", json=event_body(sam_id)).status_code == 401
    assert sam.post("/api/calendar/events", json=event_body(mia_id)).status_code == 403  # members only for themselves
    added = sam.post("/api/calendar/events", json=event_body(sam_id))
    assert added.status_code == 200, added.text
    event_id = added.json()["event"]["id"]
    assert anon.get("/api/calendar?month=2026-12").json()["days"]["2026-12-22"][0]["title"] == "Dentist"

    assert mia.patch(f"/api/calendar/events/{event_id}", json={"title": "Hacked"}).status_code == 403
    assert mia.delete(f"/api/calendar/events/{event_id}").status_code == 403
    assert sam.patch(f"/api/calendar/events/{event_id}", json={"title": "Dentist (moved)"}).status_code == 200
    assert admin.patch(f"/api/calendar/events/{event_id}", json={"person_id": mia_id}).status_code == 200  # admins change any
    assert anon.delete(f"/api/calendar/events/{event_id}").status_code == 401
    assert admin.delete(f"/api/calendar/events/{event_id}").status_code == 200


def test_an_admin_can_save_a_former_members_event_from_the_page(tmp_path):
    app = make_app(tmp_path)
    people_path = tmp_path / "people.json"
    admin = admin_client(people_path, app)
    _, sam_id = member_client(app, people_path, "Sam", "2222")
    event_id = admin.post("/api/calendar/events", json=event_body(sam_id)).json()["event"]["id"]
    assert admin.delete(f"/api/people/{sam_id}").status_code == 200
    saved = admin.patch(f"/api/calendar/events/{event_id}", json={**event_body(sam_id), "title": "Renamed", "all_day": False})
    assert saved.status_code == 200, saved.text
    assert saved.json()["event"]["title"] == "Renamed" and saved.json()["event"]["person_id"] == sam_id
    moved = admin.patch(f"/api/calendar/events/{event_id}", json={"person_id": "nobody"})
    assert moved.status_code == 400  # a new owner must still be a known person


def test_bad_month_and_unknown_people_are_refused(tmp_path):
    app = make_app(tmp_path)
    admin = admin_client(tmp_path / "people.json", app)
    assert TestClient(app, base_url=SITE).get("/api/calendar?month=2026-13").status_code == 400
    assert admin.post("/api/calendar/events", json=event_body("nobody")).status_code == 400


def test_the_calendar_backup_is_for_admins_only(tmp_path):
    app = make_app(tmp_path)
    people_path = tmp_path / "people.json"
    admin = admin_client(people_path, app)
    sam, sam_id = member_client(app, people_path, "Sam", "2222")
    admin.post("/api/calendar/events", json=event_body(sam_id))
    assert TestClient(app, base_url=SITE).get("/api/calendar/backup").status_code in (401, 403)
    assert sam.get("/api/calendar/backup").status_code == 403
    backup = admin.get("/api/calendar/backup")
    assert backup.status_code == 200 and len(backup.json()["events"]) == 1
