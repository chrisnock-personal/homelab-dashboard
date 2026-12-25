"""/api/image-updates: the route for the container image check (#26, second slice). No network: fake SSH only."""

import app as app_module
import image_updates as iu
from conftest import admin_client, pve_settings

LISTING = "\n".join([
    "web|nginx:stable|" + '["docker.io/library/nginx@sha256:aaa111"]',
    "db|postgres:16.2|" + '["docker.io/library/postgres@sha256:ccc333"]',
])
REGISTRY = "nginx:stable\t200\tsha256:bbb222\n"


def runner(calls, list_out=LISTING, registry_out=REGISTRY):
    def run(target, command, timeout, merge_stderr=False):
        calls.append((target, command))
        if command == iu.LIST_CMD:
            return list_out
        return registry_out

    return run


def test_route_is_hidden_when_no_container_host_is_set(people_file):
    app = app_module.create_app(pve_settings(podman_hosts={}), ssh_runner=runner([]), people_file=people_file)
    body = admin_client(people_file, app).get("/api/image-updates").json()
    assert body["configured"] is False and body["hosts"] == []


def test_route_shows_states_and_never_the_ssh_target(people_file):
    calls = []
    app = app_module.create_app(pve_settings(podman_hosts={"lab": "deploy@192.0.2.10"}),
                                ssh_runner=runner(calls), people_file=people_file)
    resp = admin_client(people_file, app).get("/api/image-updates")
    body = resp.json()
    assert body["configured"] is True and body["enabled"] is True
    host = body["hosts"][0]
    assert host["host"] == "lab" and host["ok"] is True
    states = {r["name"]: r["state"] for r in host["rows"]}
    assert states == {"web": "newer", "db": "pinned"}
    assert "deploy@192.0.2.10" not in resp.text and "192.0.2.10" not in resp.text


def test_second_request_within_a_day_does_not_ssh_again(people_file):
    calls = []
    app = app_module.create_app(pve_settings(podman_hosts={"lab": "deploy@192.0.2.10"}),
                                ssh_runner=runner(calls), people_file=people_file)
    client = admin_client(people_file, app)
    client.get("/api/image-updates")
    client.get("/api/image-updates")
    assert sum(1 for _, c in calls if c == iu.LIST_CMD) == 1


def test_switch_off_means_no_ssh_at_all(people_file, monkeypatch):
    monkeypatch.setenv("IMAGE_UPDATE_CHECK", "off")
    calls = []
    app = app_module.create_app(pve_settings(podman_hosts={"lab": "deploy@192.0.2.10"}),
                                ssh_runner=runner(calls), people_file=people_file)
    body = admin_client(people_file, app).get("/api/image-updates").json()
    assert body == {"configured": True, "enabled": False, "hosts": []}
    assert calls == []
