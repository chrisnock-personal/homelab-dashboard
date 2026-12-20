"""Chores over HTTP: who may add, edit and tick, and what the Family tab gets back."""
from datetime import date

from fastapi.testclient import TestClient

from app import create_app
from conftest import ADMIN_PIN, SITE, admin_client, healthy_routes, make_pve_transport, pve_settings
from people import PeopleStore


def make_app(tmp_path):
    return create_app(
        pve_settings(), bookmarks_file=tmp_path / "bookmarks.json", people_file=tmp_path / "people.json",
        chores_file=tmp_path / "chores.json", pve_transport=make_pve_transport(healthy_routes()),
    )


def member_client(app, people_path, name, pin):
    person = PeopleStore(people_path).add(name, "#cc6633", pin, False)
    client = TestClient(app, base_url=SITE)
    assert client.post("/api/session", json={"id": person["id"], "pin": pin}).status_code == 200
    return client, person["id"]


def test_admin_adds_and_members_tick_only_their_own(tmp_path):
    app = make_app(tmp_path)
    people_path = tmp_path / "people.json"
    admin = admin_client(people_path, app)
    sam, sam_id = member_client(app, people_path, "Sam", "2222")
    mia, mia_id = member_client(app, people_path, "Mia", "3333")
    today = date.today().isoformat()

    mine = admin.post("/api/chores", json={"title": "Feed cat", "person_id": sam_id, "points": 2, "repeat": "daily", "start": today})
    assert mine.status_code == 200, mine.text
    cid = mine.json()["chore"]["id"]

    assert mia.post(f"/api/chores/{cid}/done").status_code == 403
    assert sam.post(f"/api/chores/{cid}/done").status_code == 200
    assert admin.post(f"/api/chores/{cid}/done?date={today}").status_code == 200  # admins tick any chore
    assert TestClient(app, base_url=SITE).post(f"/api/chores/{cid}/done").status_code == 401


def test_only_admins_add_edit_delete_or_set_points(tmp_path):
    app = make_app(tmp_path)
    people_path = tmp_path / "people.json"
    admin = admin_client(people_path, app)
    sam, sam_id = member_client(app, people_path, "Sam", "2222")
    body = {"title": "Bins", "person_id": sam_id, "points": 1, "repeat": "weekly"}
    assert sam.post("/api/chores", json=body).status_code == 403
    assert TestClient(app, base_url=SITE).post("/api/chores", json=body).status_code == 401
    cid = admin.post("/api/chores", json=body).json()["chore"]["id"]
    assert sam.patch(f"/api/chores/{cid}", json={"points": 9}).status_code == 403
    assert sam.delete(f"/api/chores/{cid}").status_code == 403
    assert admin.patch(f"/api/chores/{cid}", json={"points": 9}).status_code == 200


def test_bad_input_is_refused_and_unknown_people_are_refused(tmp_path):
    app = make_app(tmp_path)
    admin = admin_client(tmp_path / "people.json", app)
    assert admin.post("/api/chores", json={"title": "x", "person_id": "nobody", "points": 1}).status_code == 400
    owner = admin.get("/api/session").json()["person"]["id"]
    assert admin.post("/api/chores", json={"title": "x", "person_id": owner, "points": 500}).status_code == 400
    assert admin.post("/api/chores", json={"title": "x", "person_id": owner, "repeat": "hourly"}).status_code == 400


def test_the_week_view_has_totals_and_a_signed_out_viewer_can_read_it(tmp_path):
    app = make_app(tmp_path)
    people_path = tmp_path / "people.json"
    admin = admin_client(people_path, app)
    owner = admin.get("/api/session").json()["person"]["id"]
    cid = admin.post("/api/chores", json={"title": "Dishes", "person_id": owner, "points": 4, "repeat": "daily",
                                          "start": date.today().isoformat()}).json()["chore"]["id"]
    admin.post(f"/api/chores/{cid}/done")
    view = TestClient(app, base_url=SITE).get("/api/chores").json()
    assert view["is_current_week"] is True and view["items"]
    assert view["totals"][owner]["points"] == 4 and view["totals"][owner]["done"] == 1
    assert "pin_hash" not in TestClient(app, base_url=SITE).get("/api/chores").text


def test_undo_and_backup(tmp_path):
    app = make_app(tmp_path)
    admin = admin_client(tmp_path / "people.json", app)
    owner = admin.get("/api/session").json()["person"]["id"]
    cid = admin.post("/api/chores", json={"title": "Dishes", "person_id": owner, "points": 1, "repeat": "once",
                                          "start": date.today().isoformat()}).json()["chore"]["id"]
    admin.post(f"/api/chores/{cid}/done")
    assert admin.delete(f"/api/chores/{cid}/done").status_code == 200
    assert admin.get("/api/chores/backup").json()["chores"][0]["done"] == {}
    anon = TestClient(app, base_url=SITE)
    assert anon.get("/api/chores/backup").status_code == 401
