"""Stay logged in (#218). A kept sign-in survives a restart, gets its days again on use (at most one save a day),
and an unticked sign-in ends with the browser. Offline: a temporary file, example names only."""
import json
import time

import people as people_module
from people import Sessions, SESSION_DAYS


def test_a_kept_session_survives_a_restart(tmp_path):
    path = tmp_path / "sessions.json"
    token = Sessions(path).create("p1", stay=True)
    assert Sessions(path).lookup(token) == "p1"  # a new process reads the file


def test_an_unticked_session_is_not_saved(tmp_path):
    path = tmp_path / "sessions.json"
    token = Sessions(path).create("p1", stay=False)
    assert Sessions(path).lookup(token) is None
    assert not path.exists() or json.loads(path.read_text()).get("sessions") == {}


def test_a_kept_session_renews_on_use_but_saves_at_most_once_a_day(tmp_path):
    path = tmp_path / "sessions.json"
    s = Sessions(path)
    token = s.create("p1", stay=True)
    assert s.renew(token) is False  # a fresh 30 days needs no renewal
    key = s._key(token)
    person, expires, kept = s._by_hash[key]
    s._by_hash[key] = (person, time.time() + 3600, kept)  # one hour left: due
    assert s.renew(token) is True
    assert s._by_hash[key][1] > time.time() + (SESSION_DAYS - 0.01) * 86400
    assert s.renew(token) is False  # renewed just now


def test_an_unticked_session_never_renews(tmp_path):
    s = Sessions(tmp_path / "sessions.json")
    token = s.create("p1", stay=False)
    key = s._key(token)
    person, expires, kept = s._by_hash[key]
    s._by_hash[key] = (person, time.time() + 60, kept)
    assert s.renew(token) is False


def test_the_stay_default_is_ticked_in_the_page():
    import pathlib
    page = (pathlib.Path(__file__).resolve().parent.parent / "static" / "index.html").read_text()
    assert 'id: "signin-stay", checked: true' in page
    assert "Applies to this address only." in page


def test_stay_ticked_sets_a_thirty_day_cookie_and_unticked_sets_a_session_cookie(client):
    from fastapi.testclient import TestClient
    from conftest import ADMIN_PIN, SITE
    person = client.app.state.people.add("Owner", "#336699", ADMIN_PIN, True)
    kept = TestClient(client.app, base_url=SITE)
    response = kept.post("/api/session", json={"id": person["id"], "pin": ADMIN_PIN, "stay": True})
    assert response.status_code == 200, response.text
    assert f"Max-Age={SESSION_DAYS * 86400}" in response.headers["set-cookie"]
    unticked = TestClient(client.app, base_url=SITE)
    response = unticked.post("/api/session", json={"id": person["id"], "pin": ADMIN_PIN, "stay": False})
    assert response.status_code == 200, response.text
    assert "Max-Age" not in response.headers["set-cookie"]
