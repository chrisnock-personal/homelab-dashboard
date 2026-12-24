"""Stored data (#195): the settings change history size cap, and the admin-only /api/retention view.
Offline only: example names and values, temporary files, no real .env or config.db."""
from fastapi.testclient import TestClient

import config_store
from app import create_app
from conftest import SITE, PODMAN_OK, admin_client, fake_ssh, healthy_routes, make_pve_transport, pve_settings


def app_with_files(tmp_path):
    return create_app(pve_settings(), ssh_runner=fake_ssh({"deploy@192.0.2.10": PODMAN_OK}),
                      pve_transport=make_pve_transport(healthy_routes()),
                      bookmarks_file=tmp_path / "b.json", people_file=tmp_path / "p.json",
                      chores_file=tmp_path / "c.json", events_file=tmp_path / "e.json",
                      smarthome_file=tmp_path / "s.json", activity_file=tmp_path / "activity.jsonl")


def test_settings_history_over_the_cap_drops_the_oldest_changes(tmp_path):
    store = config_store.ConfigStore(tmp_path / "config.db")
    for n in range(30):
        store.set("SETTINGS_HISTORY_CAP_MB", str(n + 1), source="settings", changed_by="Owner")
    assert store.prune_history(0) == 0  # 0 is no limit: nothing goes
    removed = store.prune_history(600)  # room for only a few change rows
    rows = store._db.execute("SELECT new_value FROM history ORDER BY id").fetchall()
    assert removed > 0 and len(rows) == 30 - removed
    assert rows[-1][0] == "30"  # the newest change stays


def test_retention_is_admin_only_and_lists_each_store(tmp_path):
    app = app_with_files(tmp_path)
    anonymous = TestClient(app, base_url=SITE).get("/api/retention")
    assert anonymous.status_code in (401, 403)
    (tmp_path / "activity.jsonl").write_text('{"who":"Owner","what":"sample"}\n' * 20, encoding="utf-8")
    body = admin_client(tmp_path / "p.json", app).get("/api/retention").json()
    stores = {s["name"]: s for s in body["stores"]}
    assert set(stores) == {"Activity log", "Alert history", "Changes", "Trend history", "Outage history",
                           "Settings change history", "Service logs (journald)"}
    assert stores["Activity log"]["size_bytes"] > 0 and stores["Activity log"]["status"] == "owner"  # cap off by default
    assert stores["Alert history"]["cap_bytes"] == 200 * 1024 * 1024  # default 200 MB
    assert stores["Settings change history"]["cap_bytes"] == 0 and stores["Settings change history"]["status"] == "owner"
    assert stores["Service logs (journald)"]["read_only"] is True
    assert stores["Changes"]["age_days"] == 14 and stores["Alert history"]["age_days"] == 30
