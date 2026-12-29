"""Response headers (nosniff, framing) and the Secure flag on the session cookie, only over HTTPS (#335). No real hosts, no real people file."""
from fastapi.testclient import TestClient

from conftest import SITE, healthy_routes, make_pve_transport, pve_settings, fake_ssh, PODMAN_OK
from people import PeopleStore
from app import SESSION_COOKIE, create_app

HTTPS_SITE = "https://192.0.2.80"  # same test address as SITE; the host guard always accepts an IP address


def make_app(tmp_path):
    return create_app(
        pve_settings(), ssh_runner=fake_ssh({"deploy@192.0.2.10": PODMAN_OK}),
        pve_transport=make_pve_transport(healthy_routes()), bookmarks_file=tmp_path / "bookmarks.json",
        people_file=tmp_path / "people.json",
    )


def sign_in_response(tmp_path, base_url, stay=False):
    app = make_app(tmp_path)
    person = PeopleStore(tmp_path / "people.json").add("Sam", "#cc6633", "2222", False)
    client = TestClient(app, base_url=base_url)
    return client.post("/api/session", json={"id": person["id"], "pin": "2222", "stay": stay})


def cookie_header(reply):
    return [value for value in reply.headers.get_list("set-cookie") if value.startswith(SESSION_COOKIE + "=")]


def test_plain_http_sign_in_keeps_the_cookie_without_secure(tmp_path):
    reply = sign_in_response(tmp_path, SITE)
    assert reply.status_code == 200
    cookies = cookie_header(reply)
    assert cookies and "secure" not in cookies[0].lower()
    assert "httponly" in cookies[0].lower()


def test_https_sign_in_sets_the_cookie_secure(tmp_path):
    reply = sign_in_response(tmp_path, HTTPS_SITE)
    assert reply.status_code == 200
    cookies = cookie_header(reply)
    assert cookies and "secure" in cookies[0].lower()


def test_https_sign_in_kept_cookie_is_secure_too(tmp_path):
    reply = sign_in_response(tmp_path, HTTPS_SITE, stay=True)
    cookies = cookie_header(reply)
    assert "secure" in cookies[0].lower() and "max-age" in cookies[0].lower()


def test_responses_send_nosniff_and_refuse_framing(tmp_path):
    client = TestClient(make_app(tmp_path), base_url=SITE)
    reply = client.get("/api/session")
    assert reply.headers["x-content-type-options"] == "nosniff"
    assert reply.headers["x-frame-options"] == "DENY"
    assert reply.headers["content-security-policy"] == "frame-ancestors 'none'"


def test_headers_are_added_to_refused_api_replies_too(tmp_path):
    client = TestClient(make_app(tmp_path), base_url=SITE)
    reply = client.get("/api/vms")
    assert reply.status_code == 401
    assert reply.headers["x-content-type-options"] == "nosniff"
