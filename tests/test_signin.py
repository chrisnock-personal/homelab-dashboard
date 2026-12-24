"""Sign-in for Infrastructure and Settings (#108), and the "Stay logged in" option. No real hosts, no real people file."""
import json

import pytest
from fastapi.testclient import TestClient

from app import SESSION_COOKIE, create_app
from conftest import SITE, healthy_routes, make_pve_transport, pve_settings, sign_in_admin, fake_ssh, PODMAN_OK
from people import PeopleStore

# Routes that must refuse a signed-out visitor: the infrastructure and config read and change.
GATED_GET = [
    "/api/host", "/api/vms", "/api/vms/host-errors", "/api/thresholds", "/api/containers",
    "/api/backups", "/api/jobs", "/api/history/host", "/api/disks", "/api/disks/forecast",
    "/api/storage", "/api/activity", "/api/certificates", "/api/config/fields",
]
# Routes that stay open: sign-in itself and the names the sign-in screen shows (#218).
OPEN_GET = ["/api/session", "/api/people/public"]
# Routes that used to be open and now need a sign-in like everything else (#218).
CLOSED_GET = ["/api/bookmarks", "/api/chores", "/api/pihole", "/api/plex", "/api/calendar", "/api/smarthome", "/api/icons", "/api/service-history"]


def make_app(tmp_path, **kwargs):
    return create_app(
        pve_settings(), ssh_runner=fake_ssh({"deploy@192.0.2.10": PODMAN_OK}),
        pve_transport=make_pve_transport(healthy_routes()), bookmarks_file=tmp_path / "bookmarks.json",
        people_file=tmp_path / "people.json", **kwargs,
    )


def add_member(tmp_path, name="Sam", pin="2222"):
    return PeopleStore(tmp_path / "people.json").add(name, "#cc6633", pin, False)


@pytest.mark.parametrize("path", GATED_GET)
def test_signed_out_visitors_are_refused_infrastructure_and_config(tmp_path, path):
    client = TestClient(make_app(tmp_path), base_url=SITE)
    reply = client.get(path)
    assert reply.status_code == 401
    assert reply.json() == {"detail": "Sign in to see this."}


def test_signed_out_visitors_cannot_change_infrastructure(tmp_path):
    client = TestClient(make_app(tmp_path), base_url=SITE)
    assert client.post("/api/vms/111/start").status_code == 401
    assert client.post("/api/ntfy/test").status_code == 401


@pytest.mark.parametrize("path", OPEN_GET)
def test_open_pages_stay_open_without_a_sign_in(tmp_path, path):
    client = TestClient(make_app(tmp_path), base_url=SITE)
    assert client.get(path).status_code != 401


@pytest.mark.parametrize("path", CLOSED_GET)
def test_every_other_page_needs_a_sign_in(tmp_path, path):
    client = TestClient(make_app(tmp_path), base_url=SITE)
    assert client.get(path).status_code == 401


def test_signed_in_admin_reads_infrastructure(tmp_path):
    client = sign_in_admin(TestClient(make_app(tmp_path), base_url=SITE))
    assert client.get("/api/vms").status_code == 200


def test_a_member_is_signed_in_but_still_cannot_change_settings(tmp_path):
    client = TestClient(make_app(tmp_path), base_url=SITE)
    sam = add_member(tmp_path)
    assert client.post("/api/session", json={"id": sam["id"], "pin": "2222"}).status_code == 200
    assert client.get("/api/vms").status_code == 200
    assert client.get("/api/people").status_code == 403


def test_a_cross_site_request_is_still_refused_as_another_site(tmp_path):
    client = TestClient(make_app(tmp_path), base_url=SITE)
    reply = client.post("/api/vms/111/start", headers={"Origin": "https://evil.example"})
    assert reply.status_code == 403 and "another web site" in reply.json()["detail"]


def sign_in(tmp_path, client, stay):
    sam = add_member(tmp_path)
    body = {"id": sam["id"], "pin": "2222"}
    if stay is not None:
        body["stay"] = stay
    return client.post("/api/session", json=body)


def test_stay_logged_in_sets_a_long_cookie(tmp_path):
    reply = sign_in(tmp_path, TestClient(make_app(tmp_path), base_url=SITE), stay=True)
    assert reply.status_code == 200
    cookie = reply.headers["set-cookie"].lower()
    assert "max-age=" in cookie and "max-age=2592000" in cookie  # 30 days


def test_without_stay_the_cookie_ends_with_the_browser(tmp_path):
    for stay in (False, None):
        reply = sign_in(tmp_path, TestClient(make_app(tmp_path), base_url=SITE), stay=stay)
        assert reply.status_code == 200
        assert "max-age" not in reply.headers["set-cookie"].lower()


def test_stay_logged_in_survives_a_restart(tmp_path):
    first = TestClient(make_app(tmp_path), base_url=SITE)
    sign_in(tmp_path, first, stay=True)
    token = first.cookies.get(SESSION_COOKIE)
    assert token
    restarted = TestClient(make_app(tmp_path), base_url=SITE)  # a new process reads sessions.json
    restarted.cookies.set(SESSION_COOKIE, token)
    assert restarted.get("/api/session").json()["person"]["name"] == "Sam"


def test_a_browser_only_sign_in_is_not_saved_to_disk(tmp_path):
    client = TestClient(make_app(tmp_path), base_url=SITE)
    sign_in(tmp_path, client, stay=False)
    saved = tmp_path / "sessions.json"
    assert not saved.exists() or json.loads(saved.read_text())["sessions"] == {}
    restarted = TestClient(make_app(tmp_path), base_url=SITE)
    restarted.cookies.set(SESSION_COOKIE, client.cookies.get(SESSION_COOKIE))
    assert restarted.get("/api/session").json()["person"] is None


def test_saved_sessions_are_stored_as_hashes_with_private_permissions(tmp_path):
    client = TestClient(make_app(tmp_path), base_url=SITE)
    sign_in(tmp_path, client, stay=True)
    token = client.cookies.get(SESSION_COOKIE)
    text = (tmp_path / "sessions.json").read_text()
    assert token not in text  # only a hash of the token is written
    assert (tmp_path / "sessions.json").stat().st_mode & 0o777 == 0o600


def test_a_pin_reset_signs_out_saved_sessions(tmp_path):
    app = make_app(tmp_path)
    admin = sign_in_admin(TestClient(app, base_url=SITE))
    sam = add_member(tmp_path)
    member = TestClient(app, base_url=SITE)
    assert member.post("/api/session", json={"id": sam["id"], "pin": "2222", "stay": True}).status_code == 200
    token = member.cookies.get(SESSION_COOKIE)
    assert admin.post(f"/api/people/{sam['id']}/pin", json={"pin": "3333"}).status_code == 200
    restarted = TestClient(make_app(tmp_path), base_url=SITE)
    restarted.cookies.set(SESSION_COOKIE, token)
    assert restarted.get("/api/session").json()["person"] is None


def test_first_run_reports_setup_and_keeps_infrastructure_closed(tmp_path):
    client = TestClient(make_app(tmp_path), base_url=SITE)
    assert client.get("/api/session").json()["setup_needed"] is True
    assert client.get("/api/vms").status_code == 401  # nobody is signed in yet, so infrastructure stays closed


READ_TOKEN = "lab-read-token-0123456789abcdef"


def make_app_with_token(tmp_path, token=READ_TOKEN):
    return create_app(
        pve_settings(read_token=token), ssh_runner=fake_ssh({"deploy@192.0.2.10": PODMAN_OK}),
        pve_transport=make_pve_transport(healthy_routes()), bookmarks_file=tmp_path / "bookmarks.json",
        people_file=tmp_path / "people.json",
    )


def test_the_read_token_reads_the_vm_list_without_a_sign_in(tmp_path):
    client = TestClient(make_app_with_token(tmp_path), base_url=SITE)
    assert client.get("/api/vms", headers={"Authorization": f"Bearer {READ_TOKEN}"}).status_code == 200
    assert client.get("/api/vms", headers={"Authorization": "Bearer wrong-token-000000000000000"}).status_code == 401
    assert client.get("/api/vms").status_code == 401


def test_the_read_token_opens_nothing_else(tmp_path):
    client = TestClient(make_app_with_token(tmp_path), base_url=SITE)
    headers = {"Authorization": f"Bearer {READ_TOKEN}"}
    assert client.get("/api/host", headers=headers).status_code == 401
    assert client.get("/api/backups", headers=headers).status_code == 401
    assert client.post("/api/vms/111/start", headers=headers).status_code == 401


def test_a_short_read_token_is_not_used(tmp_path):
    client = TestClient(make_app_with_token(tmp_path, token="short"), base_url=SITE)
    assert client.get("/api/vms", headers={"Authorization": "Bearer short"}).status_code == 401


def test_the_read_token_is_never_returned(tmp_path):
    client = sign_in_admin(TestClient(make_app_with_token(tmp_path), base_url=SITE))
    for path in ("/api/session", "/api/config/settings", "/api/people"):
        assert READ_TOKEN not in client.get(path).text
