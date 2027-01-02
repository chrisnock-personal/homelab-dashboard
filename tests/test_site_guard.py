"""No sign-in, so the dashboard itself must refuse unknown names and changes sent by other web sites."""
import pytest
from fastapi.testclient import TestClient

from app import create_app, from_this_site, host_allowed, load_settings
from conftest import PODMAN_OK, fake_ssh, make_pve_transport, healthy_routes, pve_settings

WRITES = [("POST", "/api/vms/101/start"), ("POST", "/api/linux-machines/lab-box-02/wake"), ("POST", "/api/ntfy/test"), ("POST", "/api/containers/container-host-a/app_example_d/stop"),
          ("PUT", "/api/bookmarks"), ("PUT", "/api/local-ca"), ("POST", "/api/icons"), ("POST", "/api/bookmarks/restore?revision=new"),
          ("POST", "/api/bookmarks/previous?revision=new"), ("POST", "/api/smarthome/lounge-lamp"),
          ("POST", "/api/session"), ("DELETE", "/api/session"), ("POST", "/api/setup"), ("POST", "/api/people"),
          ("PATCH", "/api/people/abc123"), ("POST", "/api/people/abc123/pin"), ("DELETE", "/api/people/abc123"),
          ("POST", "/api/chores"), ("PATCH", "/api/chores/abc123"), ("DELETE", "/api/chores/abc123"),
          ("POST", "/api/chores/abc123/done"), ("DELETE", "/api/chores/abc123/done"),
          ("POST", "/api/calendar/events"), ("PATCH", "/api/calendar/events/abc123"), ("DELETE", "/api/calendar/events/abc123"),
          ("PUT", "/api/calendar/sources"),
          ("PUT", "/api/config/settings/PVE_NODE"), ("DELETE", "/api/config/settings/PVE_NODE"),
          ("PUT", "/api/config/secrets/HA_TOKEN"), ("DELETE", "/api/config/secrets/HA_TOKEN"),
          ("POST", "/api/config/secrets/HA_TOKEN/test"),
          ("POST", "/api/backup/inspect"), ("POST", "/api/backup/restore?preview=new"),
          ("POST", "/api/jobs/restore-test"), ("POST", "/api/config/import"), ("POST", "/api/config/import/preview")]


@pytest.mark.parametrize("method,url", WRITES)
@pytest.mark.parametrize("headers", [
    {"Origin": "http://evil.example"}, {"Origin": "null"}, {"Origin": "http://192.0.2.80:9090"}, {"Origin": ""},
    {"Sec-Fetch-Site": "cross-site"}, {"Sec-Fetch-Site": "same-site"},
    {"Origin": "http://192.0.2.80", "Sec-Fetch-Site": "cross-site"},
])
def test_changes_from_other_web_sites_never_reach_anything(path, method, url, headers):
    ssh, sent = fake_ssh({"deploy@192.0.2.10": PODMAN_OK}), []
    client = TestClient(create_app(pve_settings(), ssh_runner=ssh, bookmarks_file=path,
                                   pve_transport=make_pve_transport(healthy_routes(), record=sent)), base_url="http://192.0.2.80")
    reply = client.request(method, url, headers=headers, json={"data": {"groups": []}, "revision": "new"})
    assert reply.status_code == 403 and "another web site" in reply.json()["detail"]
    assert not ssh.calls and not sent and not list(path.parent.iterdir())


@pytest.mark.parametrize("headers", [{}, {"Origin": "http://192.0.2.80"}, {"Sec-Fetch-Site": "same-origin", "Origin": "http://192.0.2.80"}])
def test_the_own_page_and_scripts_can_change_things(client, headers):
    assert client.post("/api/vms/101/start", headers=headers).status_code == 200
    assert client.put("/api/bookmarks", headers=headers, json={"data": {"groups": []}, "revision": "new"}).status_code == 200


def test_every_route_that_changes_something_is_covered(client):
    found = {(m, r.path) for r in client.app.routes for m in getattr(r, "methods", None) or () if m not in ("GET", "HEAD", "OPTIONS")}
    assert len(found) == len(WRITES)  # a new one belongs in WRITES


@pytest.mark.parametrize("host,origin,ok", [
    ("192.0.2.80", "http://192.0.2.80", True),  # nginx on port 80 with Host $host
    ("dash.example.com", "https://dash.example.com", True),
    ("192.0.2.80:8000", "http://192.0.2.80:8000", True),  # opened on the port
    ("192.0.2.80:80", "http://192.0.2.80", True),
    ("[2001:db8::1]:8000", "http://[2001:db8::1]:8000", True),
    ("DASH.example.com", "http://dash.example.com", True),
    ("192.0.2.80:8000", "http://192.0.2.80", False),
    ("192.0.2.80:8000", "http://192.0.2.80:9090", False),
    ("192.0.2.80", "http://192.0.2.80:9090", False),  # another app on the same machine
    ("192.0.2.80", "http://192.0.2.80@evil.example", False),
    ("192.0.2.80", "http://192.0.2.80.evil.example", False),
    ("192.0.2.80", "file://192.0.2.80", False),
    ("192.0.2.80", "http://192.0.2.80:bad", False),
])
def test_origin_is_compared_with_host(host, origin, ok):
    assert from_this_site(host, origin, None) is ok


@pytest.mark.parametrize("host,ok", [
    ("192.0.2.80", True), ("192.0.2.80:8000", True), ("[2001:db8::1]", True), ("[::1]:80", True), ("localhost", True), ("localhost:8000", True),
    ("dash.example.com", True), ("Dash.Example.com.:80", True), ("evil.example", False), ("dash.example.com.evil.example", False),
    ("x.dash.example.com", False), ("192.0.2.80.evil.example", False), ("localhost.evil.example", False), ("", False),
    ("me@192.0.2.80", False), ("evil.example/192.0.2.80", False), ("192.0.2.80:bad", False), ("[bad", False),
])
def test_only_addresses_and_listed_names_are_accepted(host, ok):
    allowed = load_settings({"ALLOWED_HOSTS": " Dash.example.com, other.example.com. ,"}).allowed_hosts
    assert host_allowed(host, allowed) is ok


@pytest.mark.parametrize("url", ["/", "/api/bookmarks", "/api/vms", "/api/icons/x"])
def test_an_unknown_name_gets_nothing_until_it_is_listed(path, url):
    def status(allowed):
        app = create_app(pve_settings(allowed_hosts=frozenset(allowed)), bookmarks_file=path, pve_transport=make_pve_transport(healthy_routes()))
        return TestClient(app, base_url="http://rebound.example").get(url)

    refused = status([])
    assert refused.status_code == 403 and "ALLOWED_HOSTS" in refused.json()["detail"]
    assert status(["rebound.example"]).status_code != 403
