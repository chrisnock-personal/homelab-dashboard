"""Data backup and restore (issue 170). Real app, real files in temporary folders, sample data only.
No secrets: the secret store file and token values are seeded only to check they never reach an archive."""
import io
import json
import zipfile

import pytest

from fastapi.testclient import TestClient

import app as app_module
import backup_archive
from conftest import SITE, PODMAN_OK, admin_client, fake_ssh, healthy_routes, make_pve_transport, pve_settings

SECRET = "sample-secret-value-0192-000000000009"
FILES = {
    "people.json": {"version": 1, "people": [{"id": "p1", "name": "Sample Parent", "colour": "#1f6fd1", "admin": True}]},
    "bookmarks.json": {"groups": [{"name": "Home", "links": [{"name": "Sample link", "url": "https://example.net"}]}], "services": []},
    "chores.json": {"version": 1, "chores": [
        {"id": "c1", "title": "Sample chore", "person_id": "p1", "points": 1, "due": None, "repeat": "once", "start": "2026-12-27"},
        {"id": "c2", "title": "Second chore", "person_id": "p1", "points": 2, "due": None, "repeat": "weekly", "start": "2026-12-27"}]},
    "events.json": {"version": 1, "events": [{"id": "e1", "title": "Sample event", "person_id": "p1", "date": "2026-12-27",
                                             "end_date": "2026-12-27", "all_day": True, "start": None, "end": None}]},
    "smarthome.json": {"rooms": [{"id": "sample-room", "name": "Sample room"}], "items": [{"id": "lamp", "name": "Lamp", "room": "Sample room", "entity": "light.sample_lamp"}],
                       "people": [{"id": "alex", "name": "Alex", "entity": "person.sample_alex"}],
                       "whole_house": [{"id": "power", "name": "Using now", "entity": "sensor.sample_power", "unit": "W", "group": "Sample"}]},
}


def write_site(folder):
    folder.mkdir(parents=True, exist_ok=True)
    for name, data in FILES.items():
        (folder / name).write_text(json.dumps(data), encoding="utf-8")
    return folder


def make_app(folder, monkeypatch=None):
    return app_module.create_app(
        pve_settings(), ssh_runner=fake_ssh({"deploy@192.0.2.10": PODMAN_OK}),
        pve_transport=make_pve_transport(healthy_routes()), people_file=folder / "people.json",
        bookmarks_file=folder / "bookmarks.json", chores_file=folder / "chores.json", events_file=folder / "events.json",
        smarthome_file=folder / "smarthome.json", secrets_file=str(folder / "secrets.db"))


def snapshot(folder):
    return {name: (folder / name).read_bytes() for name in FILES if (folder / name).exists()}


def test_round_trip_into_an_empty_instance(tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, "read_env", lambda *a, **k: {})
    source = write_site(tmp_path / "source")
    archive = admin_client(source / "people.json", make_app(source)).get("/api/backup/download")
    assert archive.status_code == 200 and archive.headers["content-type"] == "application/zip"
    expected = snapshot(source)  # people.json now also holds the signed-in admin, as it was at download time

    target = tmp_path / "empty"
    target.mkdir()
    admin = admin_client(target / "people.json", make_app(target))
    preview = admin.post("/api/backup/inspect", content=archive.content)
    assert preview.status_code == 200, preview.text
    assert admin.get("/api/backup/download").status_code == 200  # still signed in
    result = admin.post(f"/api/backup/restore?preview={preview.json()['preview_id']}", content=archive.content)
    assert result.status_code == 200, result.text
    assert set(result.json()["restored"]) == set(FILES) - {"settings.json"}
    assert snapshot(target) == expected


def test_the_preview_shows_counts_now_and_changes_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, "read_env", lambda *a, **k: {})
    source = write_site(tmp_path / "source")
    archive = admin_client(source / "people.json", make_app(source)).get("/api/backup/download").content
    target = tmp_path / "target"
    write_site(target)
    (target / "chores.json").write_text(json.dumps({"version": 1, "chores": [{"id": "c9", "title": "Only one", "person_id": "p1", "points": 1, "due": None, "repeat": "once", "start": "2026-12-27"}]}), encoding="utf-8")
    admin = admin_client(target / "people.json", make_app(target))
    before = snapshot(target)
    rows = {row["file"]: row for row in admin.post("/api/backup/inspect", content=archive).json()["rows"]}
    assert rows["chores.json"]["in_archive"] == 2 and rows["chores.json"]["now"] == 1  # counts the entries, not the wrapper
    assert rows["events.json"]["action"] == "replace"
    assert rows["settings.json"]["action"] == "not restored"
    assert snapshot(target) == before


def test_a_damaged_file_changes_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, "read_env", lambda *a, **k: {})
    source = write_site(tmp_path / "source")
    archive = admin_client(source / "people.json", make_app(source)).get("/api/backup/download").content
    # Change one byte of people.json inside the archive, keep the manifest as it was.
    damaged = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(archive)) as src, zipfile.ZipFile(damaged, "w") as dst:
        for name in src.namelist():
            data = src.read(name)
            if name == "people.json":
                data = data.replace(b"Sample Parent", b"Sample Pyrent")
            dst.writestr(name, data)
    target = write_site(tmp_path / "target")
    admin = admin_client(target / "people.json", make_app(target))
    before = snapshot(target)
    response = admin.post("/api/backup/restore?preview=anything", content=damaged.getvalue())
    assert response.status_code == 400 and "checksum" in response.json()["detail"]
    assert snapshot(target) == before


def test_a_foreign_or_broken_file_changes_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, "read_env", lambda *a, **k: {})
    target = write_site(tmp_path / "target")
    admin = admin_client(target / "people.json", make_app(target))
    before = snapshot(target)
    not_a_zip = admin.post("/api/backup/inspect", content=b"this is a photo, not an archive")
    assert not_a_zip.status_code == 400 and "not recognised" in not_a_zip.json()["detail"]
    foreign = io.BytesIO()
    with zipfile.ZipFile(foreign, "w") as archive:
        archive.writestr("holiday.jpg", b"sample bytes")
    assert admin.post("/api/backup/inspect", content=foreign.getvalue()).status_code == 400
    assert snapshot(target) == before


def test_names_inside_the_archive_cannot_write_outside_the_data_folder(tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, "read_env", lambda *a, **k: {})
    target = write_site(tmp_path / "target")
    admin = admin_client(target / "people.json", make_app(target))
    before = snapshot(target)
    for bad in ("../escape.json", "sub/people.json", "..\\escape.json", "/tmp/escape.json"):
        crafted = io.BytesIO()
        with zipfile.ZipFile(crafted, "w") as archive:
            archive.writestr("manifest.json", json.dumps({"format": backup_archive.FORMAT, "version": 1, "files": {}}))
            archive.writestr(bad, b"[]")
        response = admin.post("/api/backup/inspect", content=crafted.getvalue())
        assert response.status_code == 400, bad
    assert not (tmp_path / "escape.json").exists()
    assert snapshot(target) == before


def test_the_archive_holds_no_secrets(tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, "read_env", lambda *a, **k: {"PIHOLE_TOKEN_HOME": SECRET, "PIHOLE_HOSTS": "home|http://192.0.2.53"})
    folder = write_site(tmp_path / "site")
    (folder / "secrets.db").write_bytes(SECRET.encode() * 3)  # the secrets store is never part of a backup
    (folder / "sessions.json").write_text(json.dumps({"sessions": {"abc": {"token": SECRET, "person": "p1", "expires": 9999999999}}}), encoding="utf-8")
    archive = admin_client(folder / "people.json", make_app(folder)).get("/api/backup/download").content
    assert SECRET.encode() not in archive
    with zipfile.ZipFile(io.BytesIO(archive)) as zipped:
        assert set(zipped.namelist()) == set(FILES) | {"manifest.json", "settings.json"}
        assert all(SECRET not in zipped.read(name).decode("utf-8", "replace") for name in zipped.namelist())
        settings = json.loads(zipped.read("settings.json"))
    assert settings == {"PIHOLE_HOSTS": "home|http://192.0.2.53"}


def test_a_restore_needs_the_file_that_was_previewed(tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, "read_env", lambda *a, **k: {})
    source = write_site(tmp_path / "source")
    archive = admin_client(source / "people.json", make_app(source)).get("/api/backup/download").content
    target = write_site(tmp_path / "target")
    admin = admin_client(target / "people.json", make_app(target))
    before = snapshot(target)
    wrong = admin.post("/api/backup/restore?preview=not-the-checksum", content=archive)
    assert wrong.status_code == 400 and "not the one that was previewed" in wrong.json()["detail"]
    assert snapshot(target) == before


def test_backup_routes_need_an_admin(tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, "read_env", lambda *a, **k: {})
    folder = write_site(tmp_path / "site")
    anonymous = TestClient(make_app(folder), base_url=SITE)
    assert anonymous.get("/api/backup/download").status_code == 401
    assert anonymous.post("/api/backup/inspect", content=b"x").status_code == 401
    assert anonymous.post("/api/backup/restore?preview=x", content=b"x").status_code == 401


def test_counts_are_the_entries_in_the_real_store_format(tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, "read_env", lambda *a, **k: {})
    source = write_site(tmp_path / "source")
    archive = admin_client(source / "people.json", make_app(source)).get("/api/backup/download").content
    target = write_site(tmp_path / "target")
    five = [{"id": f"c{i}", "title": f"Chore {i}", "person_id": "p1", "points": 1, "due": None, "repeat": "once", "start": "2026-12-27"} for i in range(5)]
    (target / "chores.json").write_text(json.dumps({"version": 1, "chores": five}), encoding="utf-8")
    (target / "people.json").write_text(json.dumps({"version": 1, "people": []}), encoding="utf-8")
    admin = admin_client(target / "people.json", make_app(target))
    rows = {row["file"]: row for row in admin.post("/api/backup/inspect", content=archive).json()["rows"]}
    assert rows["chores.json"]["now"] == 5 and rows["chores.json"]["in_archive"] == 2
    assert rows["people.json"]["now"] == 1 and rows["people.json"]["in_archive"] == 2  # the sample parent and the admin who downloaded it
    assert rows["bookmarks.json"]["in_archive"] == 1  # one link, no services
    assert rows["smarthome.json"]["in_archive"] == 2  # one item and one person, as the smart home store counts them


def test_a_file_with_the_wrong_shape_is_refused_not_a_server_error(tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, "read_env", lambda *a, **k: {})
    target = write_site(tmp_path / "target")
    admin = admin_client(target / "people.json", make_app(target))
    before = snapshot(target)
    wrong_shapes = {
        "people.json": b"[]",  # a bare list, not the store's object
        "chores.json": b'{"version": 1, "chores": "many"}',
        "bookmarks.json": b'{"groups": "none"}',
    }
    for name, content in wrong_shapes.items():
        archive = backup_archive.build({name: content}, {})  # checksums are correct: only the shape is wrong
        response = admin.post("/api/backup/inspect", content=archive)
        assert response.status_code == 400, name
        assert "shape" in response.json()["detail"] or "not valid" in response.json()["detail"], response.json()
    settings_list = backup_archive.build({}, {})
    with zipfile.ZipFile(io.BytesIO(settings_list)) as zipped:
        manifest = json.loads(zipped.read("manifest.json"))
    crafted = io.BytesIO()
    with zipfile.ZipFile(crafted, "w") as archive:
        archive.writestr("manifest.json", json.dumps({**manifest, "files": {"settings.json": "oops"}}))
        archive.writestr("settings.json", b"[1, 2]")
    response = admin.post("/api/backup/inspect", content=crafted.getvalue())
    assert response.status_code == 400 and "manifest entry" in response.json()["detail"]
    assert snapshot(target) == before


def test_certificate_memory_is_not_in_the_backup_and_is_refused_if_offered(tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, "read_env", lambda *a, **k: {})
    folder = write_site(tmp_path / "site")
    (folder / "certificates.json").write_text(json.dumps([["example.net", "192.0.2.10"]]), encoding="utf-8")
    archive = admin_client(folder / "people.json", make_app(folder)).get("/api/backup/download").content
    with zipfile.ZipFile(io.BytesIO(archive)) as zipped:
        assert "certificates.json" not in zipped.namelist()
    with pytest.raises(backup_archive.RestoreError):
        backup_archive.count_of("certificates.json", b"[]")
    crafted = backup_archive.build({"people.json": json.dumps({"version": 1, "people": []}).encode()}, {})
    with zipfile.ZipFile(io.BytesIO(crafted)) as zipped:
        manifest = json.loads(zipped.read("manifest.json"))
    offered = io.BytesIO()
    with zipfile.ZipFile(offered, "w") as archive_out:
        archive_out.writestr("manifest.json", json.dumps({**manifest, "files": {**manifest["files"], "certificates.json": {"sha256": "x", "size": 2}}}))
        archive_out.writestr("certificates.json", b"[]")
    with pytest.raises(backup_archive.RestoreError):
        backup_archive.inspect(offered.getvalue())


RESTORE_RECORDS = json.dumps({"version": 1, "records": {"Proxy": {"at": 1.0, "date": "2026-01-01", "ok": True,
                                                                  "scope": "stored", "words": "", "who": "Owner"}}}).encode()


def test_restore_test_records_are_in_the_archive_checked_and_restored(tmp_path):
    archive = backup_archive.build({"restore_tests.json": RESTORE_RECORDS}, {})
    preview = backup_archive.inspect(archive)
    assert preview["contents"]["restore_tests.json"] == RESTORE_RECORDS
    assert backup_archive.count_of("restore_tests.json", RESTORE_RECORDS) == 1
    target = tmp_path / "restore_tests.json"
    backup_archive.restore(preview, {"restore_tests.json": target})
    assert target.read_bytes() == RESTORE_RECORDS


def test_a_damaged_restore_test_file_is_refused_before_anything_is_written():
    with pytest.raises(backup_archive.RestoreError):
        backup_archive.count_of("restore_tests.json", b'{"version": 1, "records": {"Proxy": {"at": "soon"}}}')
    with pytest.raises(backup_archive.RestoreError):
        backup_archive.count_of("restore_tests.json", b"not json")


def test_a_people_file_with_no_admin_is_refused_on_restore(tmp_path, monkeypatch):
    # #304: nobody could sign in afterwards, so an archive with no admin is refused before anything is written.
    empty = json.dumps({"version": 1, "people": []}).encode()
    not_admin = json.dumps({"version": 1, "people": [{"id": "p1", "name": "Sample", "colour": "#1f6fd1", "admin": False}]}).encode()
    with pytest.raises(backup_archive.RestoreError, match="no admin"):
        backup_archive.count_of("people.json", empty)
    with pytest.raises(backup_archive.RestoreError, match="no admin"):
        backup_archive.count_of("people.json", not_admin)
    assert backup_archive.count_of("people.json", json.dumps({"version": 1, "people": [
        {"id": "p1", "name": "Sample", "colour": "#1f6fd1", "admin": True}]}).encode()) == 1


# --- #303 / #304: restore refuses entries that the stores cannot read ---

BAD_FILES = {
    "chores.json": {"version": 1, "chores": [{"id": "a"}]},
    "events.json": {"version": 1, "events": [{"id": "a", "title": "x", "date": "2026-12-27"}]},
    "people.json": {"version": 1, "people": [{"id": "a"}]},
}


@pytest.mark.parametrize("name", sorted(BAD_FILES))
def test_an_entry_missing_fields_the_store_reads_is_refused(name):
    raw = json.dumps(BAD_FILES[name]).encode()
    with pytest.raises(backup_archive.RestoreError, match="File damaged"):
        backup_archive.count_of(name, raw)
