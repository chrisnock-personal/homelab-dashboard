"""Manual restore-test records (#133, step 3). Sample data only: placeholder job names, the made-up name "Owner"."""
import json
import time
from datetime import date, datetime

import pytest
from fastapi.testclient import TestClient

import restore_tests
from app import create_app
from conftest import SITE, healthy_routes, make_pve_transport, pve_settings, sign_in_admin

TODAY = date(2026, 12, 25)
NOW = datetime(2026, 12, 25, 12, 0).timestamp()
PROXY = {"name": "Proxy", "kind": "backup", "items": []}
GROUP = {"name": "Weekly", "kind": "backup", "items": [{"name": "Files"}, {"name": "Logs"}]}
LISTED = [PROXY, GROUP, {"name": "Health", "kind": "automation", "items": []}]


def good(**more):
    return {"job": "Proxy", "date": "2026-12-20", "result": "passed", "copy": "stored", "note": "3 files", **more}


def test_a_valid_request_gives_a_key_and_a_record():
    key, record = restore_tests.check_request(good(), LISTED, TODAY, NOW)
    assert key == "Proxy"
    assert record == {"at": datetime(2026, 12, 20).timestamp(), "date": "2026-12-20", "ok": True, "scope": "stored", "words": "3 files"}


def test_today_counts_from_now_and_a_failure_and_method_copy_are_kept():
    key, record = restore_tests.check_request(good(date="2026-12-25", result="failed", copy="method", note=""), LISTED, TODAY, NOW)
    assert (record["at"], record["ok"], record["scope"], record["words"]) == (NOW, False, "method", "")


def test_an_item_key_is_job_slash_item():
    key, _ = restore_tests.check_request(good(job="Weekly", item="Files"), LISTED, TODAY, NOW)
    assert key == "Weekly/Files"


@pytest.mark.parametrize("body, status", [
    (good(who="Ann"), 422),  # the name is the signed-in person's, never the request's
    (good(extra=1), 422),
    (good(date="2026-12-26"), 422),  # future
    (good(date="2026-02-30"), 422),  # not a day
    (good(date="26-12-20"), 422),
    (good(date=None), 422),
    (good(result="maybe"), 422),
    (good(copy="cloud"), 422),
    (good(note="x" * 201), 422),
    (good(job="Missing"), 404),
    (good(job="Health"), 422),  # automation: no backup
    (good(job="Weekly"), 422),  # grouped: an item is needed
    (good(job="Weekly", item="Nope"), 422),
    (good(item="Files"), 422),  # ungrouped: no item
    (["not", "a", "dict"], 422),
])
def test_refusals_say_so_and_save_nothing(body, status):
    with pytest.raises(restore_tests.RestoreTestError) as caught:
        restore_tests.check_request(body, LISTED, TODAY, NOW)
    assert caught.value.status == status
    assert "Nothing was saved" in caught.value.message


def test_store_round_trip_and_the_latest_record_is_kept(tmp_path):
    store = restore_tests.RestoreTestStore(tmp_path / "restore_tests.json")
    assert store.load() == ({}, None)
    store.save("Proxy", {"at": 1.0, "date": "2026-12-20", "ok": True, "scope": "stored", "words": "", "who": "Owner"})
    store.save("Proxy", {"at": 2.0, "date": "2026-12-21", "ok": False, "scope": "method", "words": "", "who": "Owner"})
    records, problem = store.load()
    assert problem is None and records["Proxy"]["ok"] is False and list(records) == ["Proxy"]
    assert not (tmp_path / "restore_tests.json.tmp").exists()


def test_a_damaged_file_is_not_read_and_not_overwritten(tmp_path):
    path = tmp_path / "restore_tests.json"
    path.write_text("{ not json", encoding="utf-8")
    store = restore_tests.RestoreTestStore(path)
    records, problem = store.load()
    assert records is None and problem == restore_tests.UNREAD
    with pytest.raises(restore_tests.RestoreTestError) as caught:
        store.save("Proxy", {"at": 1.0, "ok": True, "scope": "stored", "words": ""})
    assert caught.value.status == 503
    assert path.read_text(encoding="utf-8") == "{ not json"


def app_client(tmp_path, signed_in=True):
    jobs_path = tmp_path / "backup_jobs.json"
    jobs_path.write_text(json.dumps({"jobs": LISTED}))
    app = create_app(pve_settings(), pve_transport=make_pve_transport(healthy_routes()),
                     people_file=tmp_path / "people.json", jobs_file=jobs_path,
                     job_status_file=tmp_path / "job-status.json", job_logs_dir=tmp_path / "job-logs",
                     restore_tests_file=tmp_path / "restore_tests.json", activity_file=tmp_path / "activity.jsonl")
    client = TestClient(app, base_url=SITE)
    return sign_in_admin(client) if signed_in else client


def test_signed_out_gets_401_and_nothing_is_written(tmp_path):
    client = app_client(tmp_path, signed_in=False)
    response = client.post("/api/jobs/restore-test", json=good())
    assert response.status_code == 401
    assert not (tmp_path / "restore_tests.json").exists()


def test_signed_in_save_takes_the_name_from_the_session_and_is_logged(tmp_path):
    client = app_client(tmp_path)
    response = client.post("/api/jobs/restore-test", json=good())
    assert response.status_code == 200, response.text
    saved = json.loads((tmp_path / "restore_tests.json").read_text())["records"]["Proxy"]
    assert saved["who"] == "Owner" and saved["scope"] == "stored"
    log = (tmp_path / "activity.jsonl").read_text()
    assert "Restore test Proxy" in log and '"ok":true' in log.replace(" ", "")
    proxy = client.get("/api/jobs").json()["jobs"][0]
    assert (proxy["restore"]["state"], proxy["restore"]["label"].startswith("Restore tested "), proxy["restore"]["by"]) == ("tested", True, "Owner")


def test_a_client_sent_name_is_refused(tmp_path):
    client = app_client(tmp_path)
    assert client.post("/api/jobs/restore-test", json=good(who="Ann")).status_code == 422
    assert not (tmp_path / "restore_tests.json").exists()


def test_the_newer_of_the_status_file_and_the_dashboard_wins(tmp_path):
    client = app_client(tmp_path)
    now = time.time()
    (tmp_path / "job-status.json").write_text(json.dumps({"generated": now, "jobs": {
        "Proxy": {"last_run": now - 60, "ok": True, "restore_test": {"at": now - 10 * 86400, "ok": True, "scope": "stored", "words": "status"}}}}))
    (tmp_path / "restore_tests.json").write_text(json.dumps({"version": 1, "records": {
        "Proxy": {"at": now - 86400, "ok": False, "scope": "stored", "words": "manual", "who": "Owner"}}}))
    proxy = client.get("/api/jobs").json()["jobs"][0]
    assert proxy["restore"]["state"] == "failed" and proxy["restore"]["detail"] == "manual"
    (tmp_path / "restore_tests.json").write_text(json.dumps({"version": 1, "records": {
        "Proxy": {"at": now - 30 * 86400, "ok": False, "scope": "stored", "words": "manual", "who": "Owner"}}}))
    proxy = client.get("/api/jobs").json()["jobs"][0]
    assert proxy["restore"]["state"] == "tested" and proxy["restore"]["detail"] == "status"


def test_a_damaged_file_shows_not_read_but_keeps_a_status_record(tmp_path):
    client = app_client(tmp_path)
    now = time.time()
    (tmp_path / "restore_tests.json").write_text("[broken")
    (tmp_path / "job-status.json").write_text(json.dumps({"generated": now, "jobs": {
        "Proxy": {"restore_test": {"at": now - 60, "ok": True, "scope": "stored"}}}}))
    assert client.get("/api/jobs").json()["jobs"][0]["restore"]["state"] == "tested"
    (tmp_path / "job-status.json").unlink()
    proxy = client.get("/api/jobs").json()["jobs"][0]
    assert (proxy["restore"]["state"], proxy["restore"]["label"]) == ("unread", "Restore test not read")
    assert client.post("/api/jobs/restore-test", json=good()).status_code == 503
    assert (tmp_path / "restore_tests.json").read_text() == "[broken"


def test_a_group_item_record_counts_for_that_item_only(tmp_path):
    client = app_client(tmp_path)
    assert client.post("/api/jobs/restore-test", json=good(job="Weekly", item="Files")).status_code == 200
    group = client.get("/api/jobs").json()["jobs"][1]
    states = {item["name"]: item["restore"]["state"] for item in group["items"]}
    assert states == {"Files": "tested", "Logs": "never"} and group["restore"]["state"] == "never"


@pytest.mark.parametrize("field, value", [
    ("result", ["passed"]), ("result", {"value": "passed"}), ("copy", ["stored"]), ("copy", {"value": "method"}),
])
def test_a_list_or_object_is_refused_with_422_not_a_server_error(field, value):
    with pytest.raises(restore_tests.RestoreTestError) as caught:
        restore_tests.check_request(good(**{field: value}), LISTED, TODAY, NOW)
    assert caught.value.status == 422


def test_a_list_as_the_job_name_is_refused_with_404(tmp_path):
    with pytest.raises(restore_tests.RestoreTestError) as caught:
        restore_tests.check_request(good(job=["Proxy"]), LISTED, TODAY, NOW)
    assert caught.value.status == 404
