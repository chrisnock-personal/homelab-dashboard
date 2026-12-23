"""The API reference pages (/docs, /redoc, /openapi.json) need a signed-in person (issue #128).
They list every route, so they are not open to a signed-out visitor. Offline, example addresses only."""
from fastapi.testclient import TestClient

from conftest import SITE, sign_in_admin

REFERENCE = ["/docs", "/docs/oauth2-redirect", "/redoc", "/openapi.json"]


def test_reference_pages_are_refused_without_sign_in(client_factory):
    c = client_factory()
    sign_in_admin(c)  # the gate applies once an admin exists
    anon = TestClient(c.app, base_url=SITE)
    for path in REFERENCE:
        r = anon.get(path)
        assert r.status_code == 401, f"{path} answered {r.status_code} without sign-in"
        assert r.json() == {"detail": "Sign in to see this."}


def test_reference_pages_open_for_a_signed_in_person(client_factory):
    c = client_factory()
    sign_in_admin(c)
    for path in ("/docs", "/redoc"):
        assert c.get(path).status_code == 200, path
    schema = c.get("/openapi.json")
    assert schema.status_code == 200
    assert "/api/vms" in schema.json()["paths"]
