"""Bookmarks: reading the file, the API, and that a bad file never touches the rest of the dashboard."""
import json
import re
from pathlib import Path

import pytest

from app import BookmarksError, load_bookmarks

ROOT = Path(__file__).resolve().parent.parent


def one_link(**link):
    return {"hosts": {"media": "192.0.2.20"},
            "groups": [{"name": "Media", "links": [{"name": "Player", "note": "Films", "url": "http://{media}:1", **link}]}]}


def error_for(path, data):
    path.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")
    with pytest.raises(BookmarksError) as exc:
        load_bookmarks(path)
    return str(exc.value)


# ---------- normal ----------

def test_host_names_are_filled_in_for_links_and_services(path, client):
    data = one_link(url="http://{media}:32400/web", mark="Pl")
    data["services"] = [{"name": "Speech", "note": "Text", "address": "{media}:8090"}]
    path.write_text(json.dumps(data))
    reply = client.get("/api/bookmarks")
    assert reply.status_code == 200 and reply.json() == {
        "display": "comfortable",
        "sort": "defined",
        "groups": [{"name": "Media", "shown": True, "links": [
            {"name": "Player", "note": "Films", "url": "http://192.0.2.20:32400/web", "mark": "Pl",
             "icon": None, "icon_dark": None, "backing": None, "status": "unchecked"}]}],
        "services": [{"name": "Speech", "note": "Text", "address": "192.0.2.20:8090", "status": "unchecked"}]}


def test_an_edit_shows_without_a_restart(path, client):
    path.write_text(json.dumps(one_link(name="Before")))
    assert client.get("/api/bookmarks").json()["groups"][0]["links"][0]["name"] == "Before"
    path.write_text(json.dumps(one_link(name="After")))
    assert client.get("/api/bookmarks").json()["groups"][0]["links"][0]["name"] == "After"


@pytest.mark.parametrize("name,mark", [("Smart home hub", "SH"), ("player", "Pl"), ("X", "X"), ("☕", "☕")])
def test_a_missing_mark_comes_from_the_name(path, name, mark):
    path.write_text(json.dumps(one_link(name=name)), encoding="utf-8")
    assert load_bookmarks(path)["groups"][0]["links"][0]["mark"] == mark


def test_file_order_is_kept_and_a_byte_order_mark_is_accepted(path):
    data = {"groups": [{"name": n, "links": []} for n in ("Zed", "Alpha")]}
    path.write_text(json.dumps(data), encoding="utf-8-sig")
    assert [g["name"] for g in load_bookmarks(path)["groups"]] == ["Zed", "Alpha"]


def test_text_is_passed_on_unchanged_for_the_page_to_show_as_text(path):
    path.write_text(json.dumps(one_link(note="<b>hi</b> {media}")))
    assert load_bookmarks(path)["groups"][0]["links"][0]["note"] == "<b>hi</b> {media}"


# ---------- missing or broken ----------

def test_no_file_is_an_empty_list_not_an_error(client):
    reply = client.get("/api/bookmarks")
    assert reply.status_code == 200 and reply.json() == {"groups": [], "services": []}


def test_invalid_json_names_the_line(path):
    assert "line 3" in error_for(path, '{\n "groups": [\n oops\n]}')


def test_unknown_host_name_is_an_error_naming_the_link(path):
    message = error_for(path, one_link(url="http://{typo}:1"))
    assert '"typo"' in message and '"Player"' in message
    data = one_link()
    data["services"] = [{"name": "Speech", "address": "{nope}:1"}]
    assert '"nope"' in error_for(path, data)


@pytest.mark.parametrize("url", [
    "javascript:alert(1)", "JavaScript:alert(1)", "data:text/html,x", "file:///etc/passwd", "ftp://192.0.2.1",
    "//192.0.2.1", "192.0.2.1:80", "http://", "http:///path", "http://192.0.2.1:notaport", "http://192.0.2.1:99999",
    "http://192.0.2.1\\@example.com", "http://192.0.2.1/a b", "java\tscript:alert(1)", "http://[bad", "http://{media",
])
def test_only_full_http_and_https_addresses(path, url):
    assert "http:// or https://" in error_for(path, one_link(url=url))


def test_a_login_in_an_address_is_refused_and_not_repeated(path):
    message = error_for(path, one_link(url="http://user:hunter2@192.0.2.1"))
    assert "password" in message and "hunter2" not in message


def test_a_host_value_cannot_smuggle_in_another_scheme(path):
    data = one_link(url="{media}")
    data["hosts"]["media"] = "javascript:alert(1)"
    assert "http:// or https://" in error_for(path, data)


@pytest.mark.parametrize("data", [
    [], "null", "", {}, {"groups": {}}, {"groups": ["x"]}, {"groups": [{"links": []}]}, {"groups": [{"name": "A"}]},
    {"groups": [{"name": " ", "links": []}]}, {"hosts": ["x"], "groups": []}, {"hosts": {"a": 1}, "groups": []},
    {"groups": [], "services": {"name": "x"}}, {"groups": [], "services": [{"name": "x"}]},
    one_link(name=None), one_link(name=5), one_link(url=None), one_link(note=5), one_link(mark="LONG"),
    one_link(check="no"), one_link(check=0), one_link(icon=5), one_link(icon="nope"), one_link(icon="../../etc/passwd"),
    one_link(icon_dark="a" * 32 + ".svg"), one_link(icon="x" + "a" * 32 + ".png"), one_link(backing="pink"),
    {"groups": [], "services": [{"name": "x", "address": "y", "check": 1}]}, '{"groups": [], "x": NaN}',
    '{"groups": [], "x": "\\ud800"}',
    "[" * 200000,
])
def test_wrong_shapes_give_a_bookmarks_error(path, data):
    assert error_for(path, data)


def test_unreadable_and_non_utf8_files_give_a_bookmarks_error(path, tmp_path):
    with pytest.raises(BookmarksError):
        load_bookmarks(tmp_path)  # a directory
    path.write_bytes(b'{"groups": "\xff"}')
    with pytest.raises(BookmarksError):
        load_bookmarks(path)


@pytest.mark.parametrize("content", [None, "{broken", json.dumps(one_link(url="http://{typo}"))])
def test_metrics_work_whatever_the_bookmarks_file_holds(path, client, content):
    if content is not None:
        path.write_text(content)
        reply = client.get("/api/bookmarks")
        assert reply.status_code == 500 and reply.json()["detail"].startswith("bookmarks.json ")
    for url in ("/", "/api/host", "/api/vms", "/api/disks", "/api/storage", "/api/containers"):
        assert client.get(url).status_code == 200, url


# ---------- shipped files ----------

def test_example_file_is_valid_and_uses_placeholder_addresses_only():
    path = ROOT / "bookmarks.example.json"
    assert sum(len(g["links"]) for g in load_bookmarks(path)["groups"]) > 0
    addresses = re.findall(r"\d+\.\d+\.\d+\.\d+", path.read_text())
    assert addresses and all(a.startswith("192.0.2.") for a in addresses)


def test_real_bookmarks_are_ignored_by_git():
    ignored = (ROOT / ".gitignore").read_text().splitlines()
    assert {"bookmarks.json", "bookmarks.previous.json", "bookmarks.damaged.json", "/icons/"} <= set(ignored)


def test_service_listens_on_this_machine_only():
    unit = (ROOT / "homelab-dashboard.service").read_text()
    assert "--host 127.0.0.1" in unit and "0.0.0.0" not in unit


# ---------- display setting and hidden groups ----------

def test_display_is_comfortable_unless_the_file_says_compact(path, client):
    path.write_text(json.dumps(one_link()))
    assert client.get("/api/bookmarks").json()["display"] == "comfortable"
    path.write_text(json.dumps({**one_link(), "display": "compact"}))
    assert client.get("/api/bookmarks").json()["display"] == "compact"


def test_sort_is_as_defined_unless_the_file_says_az(path, client):
    path.write_text(json.dumps(one_link()))
    assert client.get("/api/bookmarks").json()["sort"] == "defined"
    path.write_text(json.dumps({**one_link(), "sort": "az"}))
    assert client.get("/api/bookmarks").json()["sort"] == "az"


def test_an_unknown_sort_is_an_error_naming_the_key(path):
    error = error_for(path, {**one_link(), "sort": "newest"})
    assert '"sort"' in str(error)


def test_a_group_can_be_hidden_and_keeps_its_links(path, client):
    data = one_link()
    data["groups"][0]["shown"] = False
    path.write_text(json.dumps(data))
    view = client.get("/api/bookmarks").json()
    assert view["groups"][0]["shown"] is False
    assert [link["name"] for link in view["groups"][0]["links"]] == ["Player"]


@pytest.mark.parametrize("data", [
    {**one_link(), "display": "large"},
    {**one_link(), "display": True},
])
def test_an_unknown_display_is_an_error_naming_the_setting(path, data):
    assert '"display"' in error_for(path, data)


@pytest.mark.parametrize("shown", ["no", 0, None])
def test_shown_must_be_true_or_false(path, shown):
    data = one_link()
    data["groups"][0]["shown"] = shown
    assert '"shown"' in error_for(path, data)


def test_display_and_shown_are_saved_as_written(path, client):
    path.write_text(json.dumps(one_link()))
    data = json.loads(path.read_text())
    data.update(display="compact")
    data["groups"][0]["shown"] = False
    path.write_text(json.dumps(data))
    saved = json.loads(path.read_text())
    assert saved["display"] == "compact" and saved["groups"][0]["shown"] is False

