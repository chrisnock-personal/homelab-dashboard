"""Signed-out visitors cannot see who is admin on the chores and calendar routes (#136)."""
from fastapi.testclient import TestClient

from conftest import SITE, admin_client, healthy_routes, make_pve_transport, pve_settings
from app import create_app
from people import PeopleStore


def make_app(tmp_path):
    return create_app(
        pve_settings(), bookmarks_file=tmp_path / "bookmarks.json", people_file=tmp_path / "people.json",
        chores_file=tmp_path / "chores.json", pve_transport=make_pve_transport(healthy_routes()),
    )


def test_signed_out_people_lists_carry_no_admin_flag(tmp_path):
    app = make_app(tmp_path)
    people_path = tmp_path / "people.json"
    admin = admin_client(people_path, app)
    PeopleStore(people_path).add("Sam", "#cc6633", "2222", False)
    anon = TestClient(app, base_url=SITE)

    for path in ("/api/chores", "/api/calendar"):
        response = anon.get(path)
        assert response.status_code == 200, response.text
        people = response.json()["people"]
        assert {p["name"] for p in people} == {"Owner", "Sam"}
        for person in people:
            assert set(person) == {"id", "name", "colour"}, person
        assert "admin" not in response.text, path


def test_signed_in_people_lists_keep_the_admin_flag(tmp_path):
    app = make_app(tmp_path)
    people_path = tmp_path / "people.json"
    admin = admin_client(people_path, app)
    for path in ("/api/chores", "/api/calendar"):
        people = admin.get(path).json()["people"]
        assert any(p.get("admin") is True for p in people), path
