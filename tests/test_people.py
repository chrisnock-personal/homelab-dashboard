"""People, PIN sign-in, the first admin and admin-only routes. No network, all files in tmp_path."""
import json
import re

import pytest
from fastapi.testclient import TestClient

from app import create_app
from conftest import ADMIN_PIN, SITE, admin_client, healthy_routes, make_pve_transport, pve_settings
from people import PeopleError, PeopleStore, check_pin, hash_pin


@pytest.fixture
def people_path(tmp_path):
    return tmp_path / "people.json"


def make_app(tmp_path, people_path):
    return create_app(
        pve_settings(), bookmarks_file=tmp_path / "bookmarks.json", people_file=people_path,
        pve_transport=make_pve_transport(healthy_routes()),
    )


def add_person(client, name, pin, admin=False):
    reply = client.post("/api/people", json={"name": name, "colour": "#cc6633", "pin": pin, "admin": admin})
    assert reply.status_code == 200, reply.text
    return reply.json()["person"]


def sign_in(app, person_id, pin):
    client = TestClient(app, base_url=SITE)
    return client, client.post("/api/session", json={"id": person_id, "pin": pin})


def test_pin_is_hashed_and_checked():
    stored = hash_pin("4821")
    assert stored.startswith("scrypt:") and stored != "4821"
    assert hash_pin("4821") != stored  # salted: the same PIN gives a different stored value each time
    assert check_pin("4821", stored) and not check_pin("4822", stored) and not check_pin("4821", "garbage")


def test_first_start_needs_the_one_time_code_from_the_log(tmp_path, people_path, caplog):
    with caplog.at_level("WARNING"):
        app = make_app(tmp_path, people_path)
    code = re.search(r"dashboard: (\S+) \(", caplog.text).group(1)
    client = TestClient(app, base_url=SITE)
    assert client.get("/api/session").json() == {"setup_needed": True, "person": None}

    wrong = client.post("/api/setup", json={"code": "0000-0000", "name": "Owner", "colour": "#336699", "pin": ADMIN_PIN})
    assert wrong.status_code == 403 and "setup code" in wrong.json()["detail"]

    made = client.post("/api/setup", json={"code": code, "name": "Owner", "colour": "#336699", "pin": ADMIN_PIN})
    assert made.status_code == 200 and made.json()["person"]["admin"] is True
    cookie = made.headers["set-cookie"].lower()
    assert "homelab_session=" in cookie and "httponly" in cookie and "samesite=strict" in cookie
    assert client.get("/api/session").json()["setup_needed"] is False

    again = client.post("/api/setup", json={"code": code, "name": "Mallory", "colour": "#336699", "pin": "9999"})
    assert again.status_code == 409


def test_wrong_pin_then_slow_down(tmp_path, people_path):
    app = make_app(tmp_path, people_path)
    owner = add_person(admin_client(people_path, app), "Owner", ADMIN_PIN, admin=True)

    for _ in range(5):
        _, reply = sign_in(app, owner["id"], "0000")
        assert reply.status_code == 401 and reply.json()["detail"] == "Wrong PIN."
    _, locked = sign_in(app, owner["id"], ADMIN_PIN)
    assert locked.status_code == 429 and "Try again in" in locked.json()["detail"]


def test_a_member_cannot_reach_admin_routes_directly(tmp_path, people_path):
    app = make_app(tmp_path, people_path)
    admin = admin_client(people_path, app)
    member = add_person(admin, "Sam", "2580")
    member_client, reply = sign_in(app, member["id"], "2580")
    assert reply.status_code == 200 and "pin" not in reply.text.lower()

    checks = [
        ("GET", "/api/bookmarks/settings", None),
        ("PUT", "/api/bookmarks", {"data": {"groups": []}, "revision": "x"}),
        ("GET", "/api/bookmarks/backup", None),
        ("POST", "/api/icons", None),
        ("GET", "/api/people", None),
        ("POST", "/api/people", {"name": "X", "colour": "#000000", "pin": "1111"}),
    ]
    for method, url, body in checks:
        assert member_client.request(method, url, json=body).status_code == 403, url

    nobody = TestClient(app, base_url=SITE)
    assert nobody.get("/api/bookmarks/settings").status_code == 401
    assert nobody.get("/api/bookmarks").status_code == 401  # the whole dashboard needs a sign-in (#218)


def test_the_last_admin_cannot_be_removed_or_demoted(tmp_path, people_path):
    app = make_app(tmp_path, people_path)
    admin = admin_client(people_path, app)  # the only admin so far
    owner = admin.get("/api/session").json()["person"]["id"]
    assert admin.patch(f"/api/people/{owner}", json={"admin": False}).status_code == 409
    assert admin.delete(f"/api/people/{owner}").status_code == 409

    second = add_person(admin, "Second", "2468", admin=True)
    assert admin.patch(f"/api/people/{owner}", json={"admin": False}).status_code == 200
    second_client, _ = sign_in(app, second["id"], "2468")  # now the only admin left
    assert second_client.patch(f"/api/people/{second['id']}", json={"admin": False}).status_code == 409


def test_pins_are_never_returned_or_stored_in_plain_text(tmp_path, people_path):
    app = make_app(tmp_path, people_path)
    admin = admin_client(people_path, app)
    add_person(admin, "Sam", "7531")
    for url in ["/api/people", "/api/people/public", "/api/session"]:
        assert "pin_hash" not in admin.get(url).text and "7531" not in admin.get(url).text
    assert "7531" not in people_path.read_text()


def test_public_list_has_names_and_colours_only(tmp_path, people_path):
    app = make_app(tmp_path, people_path)
    add_person(admin_client(people_path, app), "Sam", "1111")
    people = TestClient(app, base_url=SITE).get("/api/people/public").json()["items"]
    assert people and set(people[0]) == {"id", "name", "colour"}


def test_reset_pin_signs_that_person_out(tmp_path, people_path):
    app = make_app(tmp_path, people_path)
    admin = admin_client(people_path, app)
    member = add_person(admin, "Sam", "1111")
    member_client, _ = sign_in(app, member["id"], "1111")
    assert member_client.get("/api/session").json()["person"]["id"] == member["id"]

    assert admin.post(f"/api/people/{member['id']}/pin", json={"pin": "3333"}).status_code == 200
    assert member_client.get("/api/session").json()["person"] is None
    assert sign_in(app, member["id"], "1111")[1].status_code == 401
    assert sign_in(app, member["id"], "3333")[1].status_code == 200


def test_switch_person_signs_out(tmp_path, people_path):
    app = make_app(tmp_path, people_path)
    admin = admin_client(people_path, app)
    assert admin.get("/api/session").json()["person"] is not None
    assert admin.delete("/api/session").status_code == 200
    assert admin.get("/api/session").json()["person"] is None
    assert admin.get("/api/bookmarks/settings").status_code == 401


def test_removed_person_loses_access(tmp_path, people_path):
    app = make_app(tmp_path, people_path)
    admin = admin_client(people_path, app)
    member = add_person(admin, "Sam", "1111")
    member_client, _ = sign_in(app, member["id"], "1111")
    assert admin.delete(f"/api/people/{member['id']}").status_code == 200
    assert member_client.get("/api/session").json()["person"] is None


def test_every_save_keeps_a_backup(tmp_path, people_path):
    store = PeopleStore(people_path)
    store.add("Owner", "#336699", "1111", True)
    store.add("Sam", "#cc6633", "2222")
    assert store.backup.exists()
    assert len(json.loads(store.backup.read_text())["people"]) == 1


def test_a_damaged_file_is_reported_not_overwritten(tmp_path, people_path):
    people_path.write_text("{not json")
    app = make_app(tmp_path, people_path)
    reply = TestClient(app, base_url=SITE).post("/api/session", json={"id": "x", "pin": "1234"})
    assert reply.status_code == 500 and "could not be read" in reply.json()["detail"]
    assert people_path.read_text() == "{not json"


def test_bad_input_is_refused(tmp_path, people_path):
    store = PeopleStore(people_path)
    for name, colour, pin in [("", "#336699", "1234"), ("A" * 31, "#336699", "1234"), ("Sam", "red", "1234"),
                              ("Sam", "#336699", "123"), ("Sam", "#336699", "12a4"), ("Sam\x00", "#336699", "1234")]:
        with pytest.raises(PeopleError):
            store.add(name, colour, pin)


def test_recovery_tool_resets_a_pin_and_gives_admin_back(tmp_path, people_path, monkeypatch, capsys):
    import people_admin

    store = PeopleStore(people_path)
    owner = store.add("Owner", "#336699", "1111", True)
    store.add("Sam", "#cc6633", "2222")
    assert people_admin.main(["--file", str(people_path), "list"]) == 0
    assert "Sam\tMember" in capsys.readouterr().out and "1111" not in capsys.readouterr().out

    answers = iter(["5555", "5555"])
    monkeypatch.setattr(people_admin.getpass, "getpass", lambda prompt="": next(answers))
    assert people_admin.main(["--file", str(people_path), "reset-pin", "sam"]) == 0
    assert store.verify(store.list()[1]["id"], "5555") and not store.verify(store.list()[1]["id"], "2222")

    assert people_admin.main(["--file", str(people_path), "make-admin", "Sam"]) == 0
    assert [p["admin"] for p in store.list()] == [True, True]

    mismatch = iter(["6666", "6667"])
    monkeypatch.setattr(people_admin.getpass, "getpass", lambda prompt="": next(mismatch))
    assert people_admin.main(["--file", str(people_path), "reset-pin", "Owner"]) == 1
    assert store.verify(owner["id"], "1111")


def test_parallel_wrong_pins_cannot_skip_the_limit(tmp_path, people_path):
    from concurrent.futures import ThreadPoolExecutor
    from people import LOCK_AFTER

    app = make_app(tmp_path, people_path)
    owner = add_person(admin_client(people_path, app), "Owner", ADMIN_PIN, admin=True)

    def attempt(_):
        return TestClient(app, base_url=SITE).post("/api/session", json={"id": owner["id"], "pin": "0000"}).status_code

    with ThreadPoolExecutor(max_workers=20) as pool:
        codes = list(pool.map(attempt, range(40)))
    assert codes.count(401) == LOCK_AFTER and codes.count(429) == 40 - LOCK_AFTER
    assert sign_in(app, owner["id"], ADMIN_PIN)[1].status_code == 429


def test_unknown_ids_get_a_plain_refusal_every_time(tmp_path, people_path):
    app = make_app(tmp_path, people_path)
    add_person(admin_client(people_path, app), "Owner", ADMIN_PIN, admin=True)
    for n in range(12):  # never 429: unknown ids are not recorded, so they cannot fill the guard
        assert sign_in(app, f"nobody{n}", "0000")[1].status_code == 401
