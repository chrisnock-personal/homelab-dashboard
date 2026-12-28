"""Shared fixtures: fake Proxmox (httpx MockTransport) and fake SSH runner. No network, no real hosts."""
import atexit
import json
import os
import shutil
import tempfile
from pathlib import Path

import httpx
import pytest

# Tests never touch a real config.db: the settings database is in memory unless a test sets its own.
os.environ.setdefault("CONFIG_DB", ":memory:")
os.environ.setdefault("SECRETS_DB", ":memory:")
# Data files (people, activity, history databases) go to a temporary folder, never the app folder (#201).
_TEST_DATA_DIR = tempfile.mkdtemp(prefix="homelab-test-data-")
os.environ["HOMELAB_DATA_DIR"] = _TEST_DATA_DIR
atexit.register(shutil.rmtree, _TEST_DATA_DIR, True)

import app as app_module  # noqa: E402
from people import PeopleStore
from app import Settings, SshError, create_app
from fastapi.testclient import TestClient

DATA_SUFFIXES = (".json", ".jsonl", ".db", ".bak")


def _app_data_snapshot():
    """Size and mtime of each data file in the app folder (the folder next to app.py)."""
    snap = {}
    for path in app_module.BASE_DIR.iterdir():
        if path.is_file() and path.suffix in DATA_SUFFIXES:
            stat = path.stat()
            snap[path.name] = (stat.st_size, stat.st_mtime_ns)
    return snap


@pytest.fixture(autouse=True, scope="session")
def app_folder_is_not_changed_by_tests():
    """Guard for #201: a test run must not create or change data files in the app folder."""
    before = _app_data_snapshot()
    yield
    after = _app_data_snapshot()
    changed = sorted(name for name in set(before) | set(after) if before.get(name) != after.get(name))
    assert not changed, f"the test run changed data files in the app folder: {changed}"


@pytest.fixture(autouse=True)
def local_env_file_is_not_read(monkeypatch):
    """#230: a developer's own .env (copied from .env.example) or the system env file must not change test results.
    Only a file a test names itself, with HOMELAB_ENV_FILE, is read."""
    def only_a_named_file(env):
        named = env.get("HOMELAB_ENV_FILE")
        return Path(named) if named and Path(named).is_file() else None

    monkeypatch.setattr(app_module, "_find_env_file", only_a_named_file)


NODE = "pve-node"
SITE = "http://192.0.2.80"  # where the tests "open" the dashboard
HOSTS = {"container-host-a": "deploy@192.0.2.10", "container-host-b": "deploy@192.0.2.11"}


def pve_settings(**overrides):
    base = dict(
        pve_host="https://pve.example.com:8006",
        pve_node=NODE,
        pve_token_id="dashboard@pve!test",
        pve_token_secret="secret-for-tests",
        pve_verify_ssl=True,
        podman_hosts=dict(HOSTS),
    )
    base.update(overrides)
    return Settings(**base)


def healthy_routes():
    return {
        f"/api2/json/nodes/{NODE}/status": {
            "cpu": 0.025, "uptime": 179000,
            "memory": {"used": 20 * 1024**3, "total": 30 * 1024**3},
            "rootfs": {"used": 23.5 * 1024**3, "total": 93.9 * 1024**3},
        },
        f"/api2/json/nodes/{NODE}/qemu": [
            {"vmid": 111, "name": "vm_example_c", "status": "running", "cpu": 0.015, "mem": 8.04 * 1024**3, "maxmem": 8 * 1024**3, "uptime": 200000},
            {"vmid": 101, "name": "vm_example_a", "status": "stopped", "cpu": 0, "mem": 0, "maxmem": 8 * 1024**3, "uptime": 0},
        ],
        f"/api2/json/nodes/{NODE}/disks/list": [
            {"devpath": "/dev/sda", "model": "EXAMPLE SSD 1000", "type": "ssd", "size": 1000204886016,
             "used": "partitions", "health": "PASSED", "wearout": 97, "serial": "EX-0001"},
            {"type": "partition", "parent": "/dev/sda", "size": 1031168, "used": "BIOS boot"},
            {"type": "partition", "parent": "/dev/sda", "size": 1073741824, "used": "EFI"},
            {"type": "partition", "parent": "/dev/sda", "size": 998000000000, "used": "LVM"},
        ],
        f"/api2/json/nodes/{NODE}/storage": [
            {"storage": "local", "type": "dir", "content": "iso,vztmpl", "active": 1,
             "total": 93.9 * 1024**3, "used": 23.5 * 1024**3},
        ],
    }


def make_pve_transport(routes, status_overrides=None, raise_for=None, record=None):
    status_overrides = status_overrides or {}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if record is not None:
            record.append((request.method, path, request.headers.get("Authorization")))
        if raise_for and raise_for(path):
            raise httpx.ReadTimeout("timed out", request=request)
        for suffix, code in status_overrides.items():
            if path.endswith(suffix):
                return httpx.Response(code, text="denied")
        for route, data in routes.items():
            if path == route:
                return httpx.Response(200, json={"data": data})
        if request.method == "POST" and "/status/" in path:
            return httpx.Response(200, json={"data": "UPID:fake"})
        return httpx.Response(404, text="not found")

    return httpx.MockTransport(handler)


def fake_ssh(outputs):
    """outputs: {target: str | Exception}. Records each call in .calls."""
    calls = []

    def run(target, command, timeout, merge_stderr=False):
        calls.append((target, command))
        value = outputs.get(target)
        if isinstance(value, Exception):
            raise value
        if value is None:
            raise SshError("connection refused")
        return value

    run.calls = calls
    return run


PODMAN_OK = json.dumps([
    {"Id": "abcdef1234567890", "Names": ["app_example_d"], "Image": "docker.io/app_example_d/app_example_d",
     "State": "running", "Ports": [{"host_port": 11434, "container_port": 11434, "protocol": "tcp"}]},
    {"Id": "1111222233334444", "Names": ["app_example_c"], "Image": "localhost/app_example_c", "State": "exited", "Ports": []},
]) + "\n---STATS---\n" + json.dumps([
    {"id": "abcdef123456", "name": "app_example_d", "cpu_time": "1m0.5s", "cpu_percent": "3.2%", "mem_percent": "0.1%", "mem_usage": "9MB / 8GB"},
])


@pytest.fixture
def pve_routes():
    return healthy_routes()


ADMIN_PIN = "1234"


def admin_client(people_file, app):
    """A client already signed in as the one admin (PIN 1234), so admin-only routes can be tested as an admin."""
    person = PeopleStore(people_file).add("Owner", "#336699", ADMIN_PIN, True)
    client = TestClient(app, base_url=SITE)
    response = client.post("/api/session", json={"id": person["id"], "pin": ADMIN_PIN})
    assert response.status_code == 200, response.text
    return client


def sign_in_admin(client, pin=ADMIN_PIN):
    """Signs a client in as an admin through the app's own people store, with no file of its own (so the default people file is never written)."""
    person = client.app.state.people.add("Owner", "#336699", pin, True)
    response = client.post("/api/session", json={"id": person["id"], "pin": pin})
    assert response.status_code == 200, response.text
    return client


@pytest.fixture
def people_file(tmp_path):
    return tmp_path / "people.json"


@pytest.fixture
def client_factory(pve_routes, people_file):
    def make(settings=None, ssh=None, transport=None):
        app = create_app(
            settings or pve_settings(),
            ssh_runner=ssh or fake_ssh({"deploy@192.0.2.10": PODMAN_OK, "deploy@192.0.2.11": PODMAN_OK}),
            pve_transport=transport or make_pve_transport(pve_routes),
            people_file=people_file,
        )
        return admin_client(people_file, app)
    return make


@pytest.fixture
def path(tmp_path):
    return tmp_path / "bookmarks.json"


@pytest.fixture
def client(path, people_file):
    app = create_app(
        pve_settings(), ssh_runner=fake_ssh({"deploy@192.0.2.10": PODMAN_OK, "deploy@192.0.2.11": PODMAN_OK}),
        pve_transport=make_pve_transport(healthy_routes()), bookmarks_file=path, people_file=people_file)
    return admin_client(people_file, app)
