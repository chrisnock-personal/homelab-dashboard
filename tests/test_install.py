"""Home screen install files (#27): the manifest, icons, offline screen and service worker are served to anyone,
without sign-in, and the manifest lists the icons the install needs. Offline: the test app, no network."""
import json

from fastapi.testclient import TestClient

from conftest import SITE


def test_install_files_are_served_without_sign_in(client_factory):
    anon = TestClient(client_factory().app, base_url=SITE)
    manifest = anon.get("/manifest.webmanifest")
    assert manifest.status_code == 200
    data = json.loads(manifest.text)
    assert data["display"] == "standalone"
    assert data["start_url"] == "./" and data["scope"] == "./"
    purposes = {icon["purpose"] for icon in data["icons"]}
    assert {"any", "maskable"} <= purposes
    for icon in data["icons"]:
        got = anon.get("/" + icon["src"])
        assert got.status_code == 200 and got.headers["content-type"] == "image/png", icon["src"]
        assert got.content[:8] == b"\x89PNG\r\n\x1a\n", icon["src"]
    for path in ("/offline.html", "/sw.js", "/icons/apple-touch-icon.png"):
        assert anon.get(path).status_code == 200, path


def test_service_worker_never_caches_api_answers(client_factory):
    anon = TestClient(client_factory().app, base_url=SITE)
    sw = anon.get("/sw.js").text
    assert 'startsWith("/api/")' in sw and "return;" in sw
    # the only cache it fills is the offline screen and its icon
    assert 'OFFLINE = ["./offline.html", "./icons/icon-192.png"]' in sw
