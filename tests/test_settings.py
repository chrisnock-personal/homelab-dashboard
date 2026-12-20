"""Settings: saving, the previous version, icons, backup and restore."""
import base64
import json
import os
import struct
import threading
import time

import pytest

import bookmarks as bm
from app import load_bookmarks

DATA = {
    "hosts": {"media": "192.0.2.20"},
    "groups": [{"name": "Media", "links": [{"name": "Player", "note": "Films", "url": "http://{media}:1", "mark": "Pl"}]}],
    "services": [{"name": "Speech", "note": "Text", "address": "{media}:8090", "check": False}],
    "my own field": {"kept": True},
}


def png(width=8, height=8, filler=b""):
    return b"\x89PNG\r\n\x1a\n" + struct.pack(">I4sIIBBBBB", 13, b"IHDR", width, height, 8, 6, 0, 0, 0) + b"crc." + filler


def jpg(width=8, height=8):
    return b"\xff\xd8\xff\xe0\x00\x04ab\xff\xff\xc0\x00\x11\x08" + struct.pack(">HH", height, width) + bytes(12)


def webp(kind, width=8, height=8):
    if kind == b"VP8X":
        body = bytes(4) + (width - 1).to_bytes(3, "little") + (height - 1).to_bytes(3, "little")
    elif kind == b"VP8L":
        body = b"\x2f" + (width - 1 | height - 1 << 14).to_bytes(4, "little") + bytes(8)
    else:
        body = bytes(3) + b"\x9d\x01\x2a" + struct.pack("<HH", width, height)
    return b"RIFF" + struct.pack("<I", 12 + len(body)) + b"WEBP" + kind + struct.pack("<I", len(body)) + body


@pytest.fixture
def saved(path):
    path.write_text(json.dumps(DATA))
    return path


def settings(client):
    return client.get("/api/bookmarks/settings").json()


def save(client, data, revision=None):
    return client.put("/api/bookmarks", json={"data": data, "revision": revision or settings(client)["revision"]})


def upload(client, data):
    reply = client.post("/api/icons", content=data)
    assert reply.status_code == 200, reply.text
    return reply.json()["icon"]


def with_icon(*icons, dark=None):
    links = [{"name": f"App {i}", "url": "http://192.0.2.1", "icon": icon} for i, icon in enumerate(icons)]
    if dark:
        links[0]["icon_dark"] = dark
    return {"groups": [{"name": "Apps", "links": links}]}


def make_old(path):
    for file in (path.parent / "icons").iterdir():
        os.utime(file, (1, 1))


def icon_files(path):
    return {f.name for f in (path.parent / "icons").iterdir()}


# ---------- saving ----------

def test_settings_gets_the_file_as_written_and_as_shown(saved, client):
    got = settings(client)
    assert got["data"] == DATA and got["error"] is None
    assert got["view"]["groups"][0]["links"][0]["url"] == "http://192.0.2.20:1"


def test_a_save_keeps_placeholders_services_and_unknown_fields(saved, client):
    data = settings(client)["data"]
    data["groups"][0]["links"][0]["note"] = "Films ☕"
    assert save(client, data).status_code == 200
    on_disk = json.loads(saved.read_text(encoding="utf-8"))
    assert on_disk["groups"][0]["links"][0] == {**DATA["groups"][0]["links"][0], "note": "Films ☕"}
    assert {k: on_disk[k] for k in ("hosts", "services", "my own field")} == {k: DATA[k] for k in ("hosts", "services", "my own field")}


def test_first_save_creates_the_file(path, client):
    got = settings(client)
    assert got["data"] == {"groups": []} and not path.exists()
    assert save(client, DATA).status_code == 200 and json.loads(path.read_text()) == DATA


def test_a_save_returns_the_new_state_and_keeps_the_previous_version(saved, client):
    before = saved.read_bytes()
    reply = save(client, {"groups": []}).json()
    assert reply == settings(client) and reply["has_previous"] and reply["data"] == {"groups": []}
    assert (saved.parent / "bookmarks.previous.json").read_bytes() == before


def test_saving_without_a_change_does_not_lose_the_previous_version(saved, client):
    save(client, {"groups": []})
    previous = (saved.parent / "bookmarks.previous.json").read_bytes()
    assert save(client, {"groups": []}).status_code == 200
    assert (saved.parent / "bookmarks.previous.json").read_bytes() == previous


@pytest.mark.parametrize("change", ["other tab", "edited by hand", "deleted"])
def test_a_save_from_an_old_copy_is_refused(saved, client, change):
    old = settings(client)["revision"]
    if change == "other tab":
        save(client, {"groups": [{"name": "Theirs", "links": []}]})
    elif change == "edited by hand":
        saved.write_text(json.dumps(DATA, indent=1))
    else:
        saved.unlink()
    before = saved.read_bytes() if saved.exists() else None
    reply = save(client, {"groups": []}, old)
    assert reply.status_code == 409 and "changed somewhere else" in reply.json()["detail"]
    assert (saved.read_bytes() if saved.exists() else None) == before


@pytest.mark.parametrize("revision", [None, 5, "", "new"])
def test_a_save_without_the_right_revision_is_refused(saved, client, revision):
    assert client.put("/api/bookmarks", json={"data": {"groups": []}, "revision": revision}).status_code == 409


def test_of_many_saves_at_once_exactly_one_wins(saved, client):
    revision, codes = settings(client)["revision"], []
    gate = threading.Barrier(8)

    def go(n):
        gate.wait()
        codes.append(save(client, {"groups": [{"name": f"G{n}", "links": []}]}, revision).status_code)

    threads = [threading.Thread(target=go, args=(n,)) for n in range(8)]
    [t.start() for t in threads], [t.join() for t in threads]
    assert sorted(codes) == [200] + [409] * 7


@pytest.mark.parametrize("data", [
    None, [], {}, {"groups": [{"name": "", "links": []}]},
    {"groups": [{"name": "A", "links": [{"name": "X", "url": "javascript:alert(1)"}]}]},
    {"groups": [{"name": "A", "links": [{"name": "X", "url": "http://me:pw@192.0.2.1"}]}]},
    {"groups": [{"name": "A", "links": [{"name": "X", "url": "http://{gone}"}]}]},
    {"groups": [{"name": "A", "links": [{"name": "X", "url": "http://192.0.2.1", "icon": "../x.png"}]}]},
])
def test_a_save_has_the_same_rules_as_loading(saved, client, data):
    before = saved.read_bytes()
    reply = save(client, data)
    assert reply.status_code == 422 and reply.json()["detail"].startswith("Not saved.") and saved.read_bytes() == before


def test_bad_bodies_are_refused(saved, client):
    for body in (b"", b"{", b"[]", b"\xff", b"[" * 100000):
        assert client.put("/api/bookmarks", content=body).status_code == 400
    assert client.put("/api/bookmarks", content=b" " * (bm.MAX_BOOKMARKS_BYTES + 1)).status_code == 413


def test_a_crash_during_a_save_leaves_the_old_file_whole(saved, client, monkeypatch):
    before, files = saved.read_bytes(), set(os.listdir(saved.parent))
    monkeypatch.setattr(bm.os, "replace", lambda *a: (_ for _ in ()).throw(OSError("disk full")))
    reply = save(client, {"groups": []})
    assert reply.status_code == 500 and "cannot write" in reply.json()["detail"]
    assert saved.read_bytes() == before and set(os.listdir(saved.parent)) == files


def test_a_save_keeps_the_file_mode_and_a_symlink(saved, client, tmp_path):
    real = tmp_path / "elsewhere.json"
    saved.rename(real)
    real.chmod(0o640)
    saved.symlink_to(real)
    assert save(client, {"groups": []}).status_code == 200
    assert saved.is_symlink() and json.loads(real.read_text()) == {"groups": []} and real.stat().st_mode & 0o777 == 0o640


# ---------- damaged file ----------

def test_a_damaged_file_is_reported_and_never_overwritten_by_a_save(path, client):
    path.write_text("{broken")
    got = settings(client)
    assert "not valid JSON" in got["error"] and got["data"] is None and got["has_previous"] is False
    reply = save(client, {"groups": []})
    assert reply.status_code == 409 and "damaged" in reply.json()["detail"] and path.read_text() == "{broken"
    assert client.get("/api/bookmarks/backup").status_code == 409


def test_the_previous_version_repairs_a_damaged_file_and_keeps_it_aside(saved, client):
    save(client, {"groups": []})
    saved.write_text("{broken")
    got = settings(client)
    assert got["has_previous"]
    reply = client.post("/api/bookmarks/previous", params={"revision": got["revision"]})
    assert reply.status_code == 200 and reply.json()["data"] == DATA and settings(client)["error"] is None
    assert (saved.parent / "bookmarks.damaged.json").read_text() == "{broken"
    assert json.loads((saved.parent / "bookmarks.previous.json").read_text()) == DATA


def test_previous_version_needs_the_revision_and_a_good_file(saved, client):
    revision = settings(client)["revision"]
    assert client.post("/api/bookmarks/previous", params={"revision": revision}).status_code == 404
    (saved.parent / "bookmarks.previous.json").write_text("{broken")
    assert client.post("/api/bookmarks/previous", params={"revision": revision}).status_code == 404
    (saved.parent / "bookmarks.previous.json").write_text('{"groups": []}')
    assert client.post("/api/bookmarks/previous", params={"revision": "old"}).status_code == 409


# ---------- icons ----------

@pytest.mark.parametrize("data,kind,mime", [
    (png(), "png", "image/png"), (jpg(), "jpg", "image/jpeg"), (webp(b"VP8 "), "webp", "image/webp"),
    (webp(b"VP8L"), "webp", "image/webp"), (webp(b"VP8X"), "webp", "image/webp"),
])
def test_icons_are_named_by_the_server_and_served_safely(client, data, kind, mime):
    reply = client.post("/api/icons", content=data, headers={"Content-Type": "text/html", "Content-Disposition": "filename=../../x.html"})
    name = reply.json()["icon"]
    assert bm.ICON_FILE_RE.fullmatch(name) and name.endswith(kind)
    got = client.get(f"/api/icons/{name}")
    assert got.content == data and got.headers["content-type"] == mime and got.headers["x-content-type-options"] == "nosniff"


@pytest.mark.parametrize("data", [
    b"", b"hello", b"<svg xmlns='http://www.w3.org/2000/svg'/>", b"<?xml version='1.0'?><svg/>", b"GIF89a" + bytes(40), b"<html>",
    b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff", b"\xff\xd8\xff\xe0\xff\xff", b"RIFF1234WEBPjunk" + bytes(30), b"RIFF1234WAVE" + bytes(30),
    png(0, 8), png(5000, 8), jpg(8, 5000), webp(b"VP8X", 5000, 8), webp(b"VP8L", 8, 5000), webp(b"VP8 ", 5000, 8),
])
def test_other_files_and_huge_pictures_are_refused(client, path, data):
    assert client.post("/api/icons", content=data).status_code == 415 and not (path.parent / "icons").exists()


def test_the_icon_limit_is_256_kb(client):
    room = bm.MAX_ICON_BYTES - len(png())
    assert client.post("/api/icons", content=png(filler=bytes(room))).status_code == 200
    assert client.post("/api/icons", content=png(filler=bytes(room + 1))).status_code == 413


def test_reading_stops_at_the_limit():
    import asyncio
    from app import read_limited
    read = []

    class Endless:
        async def stream(self):
            while True:
                read.append(1)
                yield bytes(1024)

    with pytest.raises(bm.StoreError):
        asyncio.run(read_limited(Endless(), 10 * 1024))
    assert len(read) == 11


@pytest.mark.parametrize("name", ["..%2fbookmarks.json", "%2e%2e%2fbookmarks.json", "..%5cbookmarks.json", "bookmarks.json", "x.png",
                                  "a" * 32 + ".png%00", "a" * 32 + ".png%0a", "A" * 32 + ".png", "a" * 32 + ".svg", "a" * 32 + ".png"])
def test_no_other_file_can_be_read_through_the_icon_address(saved, client, name):
    (saved.parent / "icons").mkdir()
    (saved.parent / "icons" / "x.png").write_bytes(png())
    assert client.get(f"/api/icons/{name}").status_code == 404


def test_unused_icons_go_but_not_those_in_the_current_or_previous_version(path, client):
    first, second, third = (upload(client, png(filler=bytes([n]))) for n in range(3))
    save(client, with_icon(first, dark=second))
    save(client, with_icon(third))
    make_old(path)
    save(client, with_icon(third, third))  # previous: third only
    assert icon_files(path) == {third}
    first = upload(client, png(filler=b"\x00"))
    save(client, with_icon(first))
    make_old(path)
    upload(client, png(filler=b"new"))
    assert {first, third} <= icon_files(path)


def test_a_fresh_upload_survives_a_save_in_another_tab(path, client):
    waiting = upload(client, png(filler=b"waiting"))
    save(client, {"groups": []})
    assert waiting in icon_files(path) and save(client, with_icon(waiting)).status_code == 200


def test_the_same_image_again_counts_as_fresh(path, client):
    name = upload(client, png())
    make_old(path)
    assert upload(client, png()) == name
    save(client, {"groups": []})
    assert name in icon_files(path)


def test_icons_named_in_a_damaged_file_are_kept(path, client):
    name = upload(client, png())
    save(client, with_icon(name))
    path.write_text(path.read_text()[:-4])
    (path.parent / "bookmarks.previous.json").unlink(missing_ok=True)
    make_old(path)
    upload(client, png(filler=b"other"))
    assert name in icon_files(path)


def test_files_that_are_not_ours_are_never_removed(path, client):
    upload(client, png())
    (path.parent / "icons" / "notes.txt").write_text("mine")
    make_old(path)
    save(client, {"groups": []})
    assert icon_files(path) == {"notes.txt"}


def test_a_new_link_to_a_missing_icon_is_refused_but_an_existing_one_never_blocks(path, client):
    gone = "a" * 32 + ".png"
    reply = save(client, with_icon(gone))
    assert reply.status_code == 409 and "Upload it again" in reply.json()["detail"]
    path.write_text(json.dumps(with_icon(gone)))
    assert save(client, with_icon(gone, "play")).status_code == 200


def test_the_number_and_the_total_size_of_icons_are_limited(path, client, monkeypatch):
    a, b = (upload(client, png(filler=bytes([n]))) for n in range(2))
    monkeypatch.setattr(bm, "MAX_ICON_TOTAL", len(png()) + 1)
    assert save(client, with_icon(a)).status_code == 200
    assert save(client, with_icon(a, b)).status_code == 413
    monkeypatch.setattr(bm, "MAX_ICON_FILES", 2)
    assert client.post("/api/icons", content=png(filler=b"third")).status_code == 409
    assert upload(client, png(filler=b"\x00")) == a


# ---------- backup and restore ----------

@pytest.fixture
def backup(path, client):
    data = with_icon(upload(client, png()), "play", dark=upload(client, webp(b"VP8L")))
    data["hosts"] = {"lab": "192.0.2.30"}
    save(client, data)
    reply = client.get("/api/bookmarks/backup")
    assert "attachment" in reply.headers["content-disposition"]
    return reply.json()


def restore(client, backup, revision=None):
    return client.post("/api/bookmarks/restore", params={"revision": revision or settings(client)["revision"]},
                       content=json.dumps(backup).encode())


def wipe(path):
    for file in list((path.parent / "icons").iterdir()) + [path]:
        file.unlink()


def test_a_backup_brings_everything_back_on_an_empty_server(path, client, backup):
    files = {f.name: f.read_bytes() for f in (path.parent / "icons").iterdir()}
    wipe(path)
    assert restore(client, backup).status_code == 200
    assert settings(client)["data"] == backup["bookmarks"]
    assert {f.name: f.read_bytes() for f in (path.parent / "icons").iterdir()} == files and len(files) == 2


def test_restore_repairs_a_damaged_file(path, client, backup):
    path.write_text("{broken")
    assert restore(client, backup).status_code == 200 and load_bookmarks(path)["groups"]
    assert (path.parent / "bookmarks.damaged.json").read_text() == "{broken"


def test_restore_from_an_old_copy_is_refused(path, client, backup):
    old = settings(client)["revision"]
    save(client, {"groups": []})
    assert restore(client, backup, old).status_code == 409 and settings(client)["data"] == {"groups": []}


def b64(data):
    return base64.b64encode(data).decode()


@pytest.mark.parametrize("change", [
    {"format": "other"}, {"version": 2}, {"bookmarks": None}, {"icons": None}, {"icons": ["x"]},
    {"bookmarks": {"groups": [{"name": "A", "links": [{"name": "X", "url": "javascript:alert(1)"}]}]}},
    {"icons": {"a" * 32 + ".png": "not base64!"}}, {"icons": {"a" * 32 + ".png": 5}}, {"icons": {"a" * 32 + ".png": "é"}},
    {"icons": {"a" * 32 + ".png": b64(png())}}, {"icons": {"../evil.png": b64(png())}},
    {"icons": {"a" * 32 + ".svg": b64(b"<svg/>")}}, {"icons": {"a" * 32 + ".png": b64(png(filler=bytes(bm.MAX_ICON_BYTES)))}},
])
def test_restore_checks_every_link_and_icon_and_changes_nothing_on_a_mistake(path, client, backup, change):
    before, files = path.read_bytes(), icon_files(path)
    reply = restore(client, {**backup, **change})
    assert reply.status_code in (413, 415, 422) and reply.json()["detail"].startswith("Not restored.")
    assert path.read_bytes() == before and icon_files(path) == files


def test_restore_has_its_own_size_limit(client, backup):
    big = {**backup, "padding": "x" * (bm.MAX_BOOKMARKS_BYTES + 10)}
    assert restore(client, big).status_code == 200
    big["padding"] = "x" * bm.MAX_BACKUP_BYTES
    assert restore(client, big).status_code == 413


def test_the_largest_possible_backup_fits_the_restore_limit():
    assert bm.MAX_ICON_TOTAL * 4 / 3 + bm.MAX_BOOKMARKS_BYTES + 100 * bm.MAX_ICON_FILES < bm.MAX_BACKUP_BYTES


def test_a_backup_with_a_missing_icon_can_still_be_restored(path, client, backup):
    backup["icons"] = {}
    wipe(path)
    assert restore(client, backup).status_code == 200


def test_metrics_do_not_need_the_bookmarks_folder(path, client):
    path.mkdir()
    assert client.get("/api/vms").status_code == 200 and "permissions" in settings(client)["error"]
    assert client.put("/api/bookmarks", json={"data": {"groups": []}, "revision": None}).status_code == 500
