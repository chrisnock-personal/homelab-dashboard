"""Tests for the Proxmox host update count (#26, first slice). Read-only."""

import httpx
import pytest

import app as app_module
import updates
from conftest import PODMAN_OK, admin_client, fake_ssh, make_pve_transport, pve_settings

ROWS = [
    {"Package": "openssl", "Origin": "Debian-Security:12/stable-security", "Version": "3.0.1"},
    {"Package": "pve-manager", "Origin": "Proxmox:bookworm", "Version": "8.2.2"},
    {"Package": "libc6", "Origin": "Debian:12/stable", "Version": "2.36"},
    {"Package": "", "Origin": "Debian-Security", "Version": "1"},
    "not a row",
]


def apt_transport(status=200, rows=ROWS, seen=None):
    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append((request.method, request.url.path))
        if request.url.path.endswith("/apt/update") and request.method == "GET":
            if status != 200:
                return httpx.Response(status, text="denied")
            return httpx.Response(200, json={"data": rows})
        return httpx.Response(404, text="not found")

    return httpx.MockTransport(handler)


# summarise(): the pure part

def test_summary_counts_all_packages_and_says_security_is_not_known():
    got = updates.summarise(ROWS)
    assert got["total"] == 3
    assert got["security"] is None and got["security_known"] is False  # no 0: the reply cannot tell (#298)
    assert got["age_known"] is False


def test_packages_stay_in_the_order_proxmox_gives_them():
    assert updates.summarise(ROWS)["names"] == ["openssl", "pve-manager", "libc6"]


def test_origin_split_is_counted_biggest_first():
    rows = [{"Package": "a", "Origin": "Proxmox"}, {"Package": "b", "Origin": "Debian"}, {"Package": "c", "Origin": "Proxmox"},
            {"Package": "d"}]
    assert updates.summarise(rows)["origins"] == [
        {"origin": "Proxmox", "count": 2}, {"origin": "Debian", "count": 1}, {"origin": "not given", "count": 1}]


def test_empty_list_is_zero_not_an_error():
    assert updates.summarise([]) == {"total": 0, "security": None, "security_known": False, "origins": [], "names": [],
                                     "packages": [], "listed_all": True, "age_known": False}


def test_names_are_capped_but_count_is_full():
    rows = [{"Package": f"pkg{i}", "Origin": "Proxmox"} for i in range(20)]
    got = updates.summarise(rows)
    assert got["total"] == 20 and len(got["names"]) == updates.SHOWN_NAMES


@pytest.mark.parametrize("bad", [None, {"data": []}, "text", 3])
def test_non_list_reply_is_refused(bad):
    with pytest.raises(updates.UpdatesError):
        updates.summarise(bad)


# /api/updates: the route

def test_route_is_hidden_when_proxmox_is_unset(people_file):
    app = app_module.create_app(pve_settings(pve_host=""), ssh_runner=fake_ssh({}), pve_transport=apt_transport(),
                                people_file=people_file)
    resp = admin_client(people_file, app).get("/api/updates")
    assert resp.status_code == 200
    assert resp.json() == {"configured": False, "row": None}


def test_route_reports_the_counts(people_file):
    app = app_module.create_app(pve_settings(), ssh_runner=fake_ssh({"deploy@192.0.2.10": PODMAN_OK,
                                "deploy@192.0.2.11": PODMAN_OK}), pve_transport=apt_transport(),
                                people_file=people_file)
    body = admin_client(people_file, app).get("/api/updates").json()
    assert body["configured"] is True
    assert body["row"]["ok"] is True
    assert body["row"]["total"] == 3 and body["row"]["security"] is None
    assert body["row"]["age_known"] is False


def test_route_says_so_when_the_token_cannot_read_the_list(people_file):
    app = app_module.create_app(pve_settings(), ssh_runner=fake_ssh({}), pve_transport=apt_transport(status=403),
                                people_file=people_file)
    row = admin_client(people_file, app).get("/api/updates").json()["row"]
    assert row["ok"] is False
    assert row["error"] == "Can't check: the token cannot read the update list"


def test_route_reports_a_proxmox_failure_as_an_error_not_a_count(people_file):
    app = app_module.create_app(pve_settings(), ssh_runner=fake_ssh({}), pve_transport=apt_transport(status=500),
                                people_file=people_file)
    row = admin_client(people_file, app).get("/api/updates").json()["row"]
    assert row["ok"] is False and row["error"]
    assert "total" not in row


def test_route_reads_proxmox_once_within_the_cache_window(people_file):
    seen = []
    app = app_module.create_app(pve_settings(), ssh_runner=fake_ssh({}), pve_transport=apt_transport(seen=seen),
                                people_file=people_file)
    client = admin_client(people_file, app)
    first = client.get("/api/updates").json()
    second = client.get("/api/updates").json()
    assert first == second
    assert [m for m, p in seen if p.endswith("/apt/update")] == ["GET"]


def test_route_never_refreshes_the_package_lists(people_file):
    seen = []
    app = app_module.create_app(pve_settings(), ssh_runner=fake_ssh({}), pve_transport=apt_transport(seen=seen),
                                people_file=people_file)
    admin_client(people_file, app).get("/api/updates")
    assert all(method == "GET" for method, _ in seen)


# The cache: only good reads, and only while the host, node and token stay the same (#26 review)

def switchable_transport(state, seen):
    """Answers the apt list with state["status"]; records each Proxmox call and its Authorization header."""
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/apt/update"):
            seen.append((request.method, request.headers.get("Authorization", "")))
            if state["status"] != 200:
                return httpx.Response(state["status"], text="denied")
            return httpx.Response(200, json={"data": ROWS})
        return httpx.Response(404, text="not found")
    return httpx.MockTransport(handler)


@pytest.fixture
def switch(people_file, tmp_path, monkeypatch):
    monkeypatch.setenv("PVE_HOST", "https://pve.example.com:8006")  # a token is saved only for an address in .env
    state, seen = {"status": 403}, []
    app = app_module.create_app(pve_settings(), ssh_runner=fake_ssh({}), pve_transport=switchable_transport(state, seen),
                                people_file=people_file, secrets_file=str(tmp_path / "secrets.db"))
    return admin_client(people_file, app), state, seen


def test_an_error_is_not_kept_once_the_token_is_fixed(switch):
    client, state, seen = switch
    assert client.get("/api/updates").json()["row"]["ok"] is False
    state["status"] = 200
    row = client.get("/api/updates").json()["row"]
    assert row["ok"] is True and row["total"] == 3
    assert len(seen) == 2  # the error was not cached, so Proxmox was asked again


def test_a_good_read_is_not_kept_after_the_token_is_removed(switch):
    client, state, seen = switch
    state["status"] = 200
    assert client.get("/api/updates").json()["row"]["ok"] is True
    assert client.delete("/api/config/secrets/PVE_TOKEN_SECRET").status_code == 200
    assert client.get("/api/updates").json() == {"configured": False, "row": None}
    assert len(seen) == 1  # nothing was read again once the token was gone


def test_a_changed_token_starts_a_new_read_and_is_not_echoed(switch):
    client, state, seen = switch
    state["status"] = 200
    assert client.get("/api/updates").json()["row"]["ok"] is True
    new_token = "sample-updates-token-0192-000000000009"
    assert client.put("/api/config/secrets/PVE_TOKEN_SECRET", json={"value": new_token}).status_code == 200
    body = client.get("/api/updates").json()
    assert body["row"]["ok"] is True
    assert len(seen) == 2
    assert seen[1][1].endswith(new_token) and not seen[0][1].endswith(new_token)
    assert new_token not in str(body)  # the token is never returned


def test_every_package_is_listed_in_proxmox_order_with_origin_and_versions_when_given():
    rows = [{"Package": "libc6", "Origin": "Debian:12", "Version": "2.36", "OldVersion": "2.35"},
            {"Package": "openssl", "Origin": "Debian-Security", "Version": "3.0.1"}]
    got = updates.summarise(rows)
    assert got["packages"] == [
        {"name": "libc6", "origin": "Debian:12", "current": "2.35", "new": "2.36"},
        {"name": "openssl", "origin": "Debian-Security", "current": None, "new": "3.0.1"}]
    assert got["listed_all"] is True


def test_long_package_list_is_capped_and_says_so():
    rows = [{"Package": f"pkg{i}", "Origin": "Proxmox"} for i in range(updates.MAX_LISTED + 3)]
    got = updates.summarise(rows)
    assert len(got["packages"]) == updates.MAX_LISTED and got["listed_all"] is False and got["total"] == updates.MAX_LISTED + 3
