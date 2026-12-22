"""Bookmarks: a fallback address per link. Sample addresses only (192.0.2.x)."""
import json

import pytest

from bookmarks import BookmarksError, check_bookmarks, status_key


def link(**extra):
    return {"hosts": {"media": "192.0.2.20"},
            "groups": [{"name": "Media", "links": [{"name": "Player", "url": "https://player.lab", **extra}]}]}


@pytest.mark.parametrize("fallback", ["https://192.0.2.10:8443", "http://192.0.2.10:8080/web", "https://{media}:8443"])
def test_a_good_fallback_is_kept_with_host_names_filled_in(fallback):
    out = check_bookmarks(link(fallback=fallback))
    assert out["groups"][0]["links"][0]["fallback"] == fallback.replace("{media}", "192.0.2.20")


@pytest.mark.parametrize("fallback", ["ftp://192.0.2.10", "192.0.2.10:8443", "https://user:pw@192.0.2.10", "https://192.0.2.10:0", "https://192.0.2.10/a b"])
def test_a_bad_fallback_is_refused_and_names_the_link(fallback):
    with pytest.raises(BookmarksError) as exc:
        check_bookmarks(link(fallback=fallback))
    assert 'link "Player"' in str(exc.value)


def test_a_missing_or_empty_fallback_adds_nothing_to_the_output():
    assert "fallback" not in check_bookmarks(link())["groups"][0]["links"][0]
    assert "fallback" not in check_bookmarks(link(fallback=""))["groups"][0]["links"][0]


def test_an_unknown_host_name_in_the_fallback_is_an_error():
    with pytest.raises(BookmarksError):
        check_bookmarks(link(fallback="https://{nowhere}:8443"))


def test_the_api_shows_the_fallback(path, client):
    data = link(fallback="https://{media}:8443")
    path.write_text(json.dumps(data))
    body = client.get("/api/bookmarks").json()
    assert body["groups"][0]["links"][0]["fallback"] == "https://192.0.2.20:8443"
    assert body["groups"][0]["links"][0]["url"] == "https://player.lab"


def test_the_status_check_uses_the_fallback_when_there_is_one():
    with_fallback = check_bookmarks(link(fallback="https://192.0.2.10:8443"))["groups"][0]["links"][0]
    without = check_bookmarks(link())["groups"][0]["links"][0]
    unchecked = check_bookmarks(link(fallback="https://192.0.2.10:8443", check=False))["groups"][0]["links"][0]
    assert status_key(with_fallback) == "https://192.0.2.10:8443"
    assert status_key(without) == "https://player.lab"
    assert status_key(unchecked) is None
