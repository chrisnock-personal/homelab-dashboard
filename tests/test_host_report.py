"""Host health report (#181): read only. Sample copies only (no real hosts, no real paths). The tests check
that the reader never writes, that a missing or bad copy is shown as a problem and not as healthy hosts,
and that the page is sent with the restrictive policy."""
import hashlib
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import host_report as hr
from conftest import SITE, sign_in_admin

NOW = 1_800_000_000.0
STATUS = {
    "checked": int(NOW) - 600,
    "hosts": {
        "dev-services": [],
        "lab-services": ["disk /srv 94% full"],
        "dashboard": [{"message": "pihole2 unreachable"}],
        "home-services": [],
        "pihole2": [],
    },
}
PAGE = b"<!doctype html><html><body><h1>Sample host report</h1></body></html>"


def make_copy(folder: Path, status=None, page=PAGE):
    folder.mkdir(parents=True, exist_ok=True)
    if status is not None:
        (folder / "last-status.json").write_text(status if isinstance(status, str) else json.dumps(status))
    if page is not None:
        (folder / "report").mkdir(exist_ok=True)
        (folder / "report" / "index.html").write_bytes(page)
    return folder


def digest(folder: Path):
    return {str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(folder.rglob("*")) if p.is_file()}


def test_rows_are_good_warning_or_bad():
    rows = {r["name"]: r for r in hr.classify(STATUS["hosts"])}
    assert rows["dev-services"]["status"] == "good"
    assert rows["lab-services"] == {"name": "lab-services", "status": "warning", "reasons": ["disk /srv 94% full"]}
    assert rows["dashboard"]["status"] == "bad"
    assert rows["dashboard"]["reasons"] == ["pihole2 unreachable"]


def test_entry_with_no_text_is_a_warning_not_good():
    rows = hr.classify({"odd": [{"unknown": 1}]})
    assert rows == [{"name": "odd", "status": "warning", "reasons": []}]


def test_a_host_entry_that_is_not_a_list_is_never_good():
    rows = {r["name"]: r for r in hr.classify({"host-a": None, "host-b": "unreachable", "host-c": {"error": "timeout"}})}
    for name in ("host-a", "host-b", "host-c"):
        assert rows[name]["status"] == "bad"
        assert rows[name]["status"] != "good"


def test_status_read_reports_age_and_staleness(tmp_path):
    folder = make_copy(tmp_path / "copy", STATUS)
    out = hr.read_status(folder, now=NOW)
    assert out["available"] is True and out["problem"] is None
    assert out["age_s"] == 600 and out["stale"] is False
    old = hr.read_status(folder, now=NOW + 3 * 3600)
    assert old["stale"] is True


def test_missing_copy_is_a_problem_not_healthy_hosts(tmp_path):
    out = hr.read_status(tmp_path / "nothing", now=NOW)
    assert out["available"] is False and out["hosts"] == []
    assert "No status copy found" in out["problem"]


@pytest.mark.parametrize("bad", [
    "{not json",
    json.dumps({"checked": 1}),                      # no hosts
    json.dumps({"checked": "soon", "hosts": {}}),    # checked is not a time
    json.dumps({"checked": True, "hosts": {}}),      # a boolean is not a time
    json.dumps({"checked": 1, "hosts": []}),         # hosts is not a map
])
def test_bad_copy_is_refused(tmp_path, bad):
    folder = make_copy(tmp_path / "copy", bad)
    out = hr.read_status(folder, now=NOW)
    assert out["available"] is False and out["hosts"] == []
    assert "expected format" in out["problem"]


def test_oversized_copy_is_refused(tmp_path):
    folder = make_copy(tmp_path / "copy", " " * (hr.MAX_STATUS + 1) + json.dumps(STATUS))
    assert hr.read_status(folder, now=NOW)["available"] is False


def test_reading_never_changes_the_copy(tmp_path):
    folder = make_copy(tmp_path / "copy", STATUS)
    before = digest(folder)
    hr.read_status(folder, now=NOW)
    hr.read_page(folder)
    assert digest(folder) == before


def test_page_is_read_only_and_capped(tmp_path):
    folder = make_copy(tmp_path / "copy", STATUS)
    assert hr.read_page(folder) == PAGE
    assert hr.read_page(tmp_path / "none") is None
    big = make_copy(tmp_path / "big", STATUS, page=b"x" * (hr.MAX_PAGE + 1))
    assert hr.read_page(big) is None


def test_a_folder_is_not_read_as_a_file(tmp_path):
    folder = tmp_path / "copy"
    (folder / "last-status.json").mkdir(parents=True)
    assert hr.read_status(folder, now=NOW)["available"] is False


@pytest.fixture
def client(tmp_path, monkeypatch):
    from app import create_app
    folder = make_copy(tmp_path / "copy", STATUS)
    monkeypatch.setenv("HOST_REPORT_DIR", str(folder))
    app = create_app(bookmarks_file=tmp_path / "bookmarks.json")
    return sign_in_admin(TestClient(app, base_url=SITE)), folder


def test_status_route_returns_rows_once_signed_in(client):
    http, _ = client
    body = http.get("/api/host-report").json()
    assert body["available"] is True
    assert {r["name"] for r in body["hosts"]} == {"dev-services", "lab-services", "dashboard", "home-services", "pihole2"}


def test_page_route_is_sent_with_the_sandbox_policy(client):
    http, _ = client
    res = http.get("/api/host-report/page")
    assert res.status_code == 200 and res.content == PAGE
    assert res.headers["content-type"].startswith("text/html")
    csp = res.headers["content-security-policy"]
    assert "default-src 'none'" in csp and "sandbox" in csp and "script-src" not in csp
    assert res.headers["x-content-type-options"] == "nosniff"
    assert res.headers["x-frame-options"] == "SAMEORIGIN" and "frame-ancestors 'self'" in csp


def test_other_pages_still_refuse_to_be_framed(client):
    http, _ = client
    res = http.get("/api/host-report")
    assert res.headers["x-frame-options"] == "DENY"
    assert "frame-ancestors 'none'" in res.headers["content-security-policy"]


def test_routes_refuse_a_visitor_who_is_not_signed_in(client):
    http, _ = client
    http.cookies.clear()
    assert http.get("/api/host-report").status_code == 401
    assert http.get("/api/host-report/page").status_code == 401


def test_page_route_404_when_no_copy(tmp_path, monkeypatch):
    from app import create_app
    monkeypatch.setenv("HOST_REPORT_DIR", str(tmp_path / "empty"))
    http = sign_in_admin(TestClient(create_app(bookmarks_file=tmp_path / "b.json"), base_url=SITE))
    assert http.get("/api/host-report/page").status_code == 404
    assert http.get("/api/host-report").json()["available"] is False
