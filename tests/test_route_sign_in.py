"""Every /api/ route needs a signed-in person unless it is on PUBLIC_API (issue #118).
Walks the registered routes: fails if a route is public but not on the list in this file, and checks that an
anonymous request to every other route, with every method, is refused with 401 before the handler runs.
Offline: the test app, a made-up admin PIN, example addresses only."""
import re

from fastapi.testclient import TestClient

import app as app_module
from conftest import SITE, sign_in_admin

# The routes that were open before #118, by first path segment. Adding a name here is a decision, not a fix.
EXPECTED_PUBLIC = {
    "session", "setup", "people", "bookmarks", "icons", "chores", "calendar", "smarthome",
    "pihole", "nzbget", "arr", "plex", "jellyfin", "qbittorrent", "calibre", "music",
    "service-history",
}


def api_routes(app):
    for route in app.routes:
        path = getattr(route, "path", "")
        if path.startswith("/api/"):
            yield route


def sample(path):
    return re.sub(r"\{[^}]+\}", "sample", path)


def test_public_routes_are_only_the_listed_ones(client_factory):
    app = client_factory().app
    for route in api_routes(app):
        if app_module.PUBLIC_API.match(route.path):
            first = route.path.split("/")[2]
            assert first in EXPECTED_PUBLIC, f"{route.path} is public but not listed in EXPECTED_PUBLIC"


def test_every_other_api_route_is_refused_without_sign_in(client_factory):
    c = client_factory()
    sign_in_admin(c)  # the gate works once an admin exists
    anon = TestClient(c.app, base_url=SITE)
    checked = 0
    for route in api_routes(c.app):
        if app_module.PUBLIC_API.match(route.path):
            continue
        for method in sorted(route.methods or {"GET"}):
            if method == "HEAD":
                continue
            r = anon.request(method, sample(route.path))
            assert r.status_code == 401, f"{method} {route.path} answered {r.status_code} without sign-in"
            checked += 1
    assert checked > 20  # the walk really covered the protected routes


def test_a_route_that_does_not_exist_yet_is_refused_too(client_factory):
    c = client_factory()
    sign_in_admin(c)
    anon = TestClient(c.app, base_url=SITE)
    assert anon.get("/api/not-a-route-yet").status_code == 401


def test_config_and_host_need_sign_in(client_factory):
    c = client_factory()
    sign_in_admin(c)
    anon = TestClient(c.app, base_url=SITE)
    assert anon.get("/api/config/settings").status_code == 401
    assert anon.get("/api/host").status_code == 401
