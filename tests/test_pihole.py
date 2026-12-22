"""Pi-hole card: the reader against a fake Pi-hole v6 API. No real server is contacted."""

import asyncio
import json

import httpx
import pytest

from pihole import PiholeReader, parse_pihole_hosts

TOKEN = "tok-test-123"
ENV = {"PIHOLE_TOKEN_HOME": TOKEN, "PIHOLE_TOKEN_CABIN": "tok-cabin-456"}
HOSTS = "home|https://192.0.2.53, cabin|http://192.0.2.54"


def fake_pihole(total=1200, blocked=310, status="enabled", sign_in=200, stats=200):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/auth":
            if sign_in != 200:
                return httpx.Response(sign_in, json={"error": "nope"})
            expected = {"192.0.2.53": TOKEN, "192.0.2.54": "tok-cabin-456"}[request.url.host]
            if json.loads(request.read()).get("password") != expected:
                return httpx.Response(401, json={})
            return httpx.Response(200, json={"session": {"sid": "sid-abc", "valid": True}})
        if request.headers.get("X-FTL-SID") != "sid-abc":
            return httpx.Response(401, json={})
        if request.url.path == "/api/stats/summary":
            return httpx.Response(stats, json={"queries": {"total": total, "blocked": blocked}})
        if request.url.path == "/api/dns/blocking":
            return httpx.Response(200, json={"blocking": status})
        return httpx.Response(404)
    return httpx.MockTransport(handler)


def read(reader):
    return asyncio.run(reader.read_all())


def hosts(raw=HOSTS, env=ENV):
    return parse_pihole_hosts(raw, env)


def test_each_pihole_is_read_with_its_own_token_and_figures_are_shown():
    rows = read(PiholeReader(hosts(), transport=fake_pihole()))
    assert [r["name"] for r in rows] == ["home", "cabin"]
    assert rows[0] == {**rows[0], "ok": True, "stale": False, "error": None,
                        "blocked_today": 310, "total_queries": 1200, "dns_up": True}


def test_dns_off_is_reported_as_not_up():
    row = read(PiholeReader(hosts("home|https://192.0.2.53", ENV), transport=fake_pihole(status="disabled")))[0]
    assert row["ok"] is True and row["dns_up"] is False


def test_a_refused_token_keeps_last_good_figures_marked_old():
    good = PiholeReader(hosts("home|https://192.0.2.53", ENV), transport=fake_pihole())
    read(good)
    good.transport = fake_pihole(sign_in=401)
    row = read(good)[0]
    assert row["ok"] is False and row["stale"] is True
    assert row["blocked_today"] == 310 and row["error"] == "the token was refused"


def test_a_failure_with_no_earlier_figures_shows_no_numbers():
    row = read(PiholeReader(hosts("home|https://192.0.2.53", ENV), transport=fake_pihole(stats=500)))[0]
    assert row["ok"] is False and row["stale"] is False and row["blocked_today"] is None
    assert "stats" in row["error"] and "500" in row["error"]


def test_an_unexpected_stats_shape_is_a_failure_not_a_zero():
    row = read(PiholeReader(hosts("home|https://192.0.2.53", ENV), transport=fake_pihole(blocked="lots")))[0]
    assert row["ok"] is False and row["blocked_today"] is None


def test_the_token_never_appears_in_an_error_or_a_row():
    rows = read(PiholeReader(hosts(), transport=fake_pihole(sign_in=500)))
    text = repr(rows)
    assert TOKEN not in text and "tok-cabin-456" not in text


def test_a_host_with_no_token_is_skipped_not_used_with_an_empty_one():
    assert [h.name for h in parse_pihole_hosts(HOSTS, {"PIHOLE_TOKEN_HOME": TOKEN})] == ["home"]


@pytest.mark.parametrize("raw", ["home", "home|ftp://192.0.2.53", "bad name|https://192.0.2.53", "|https://x"])
def test_bad_entries_are_skipped(raw):
    assert parse_pihole_hosts(raw, ENV) == ()


def test_a_repeated_name_is_skipped_once():
    assert [h.name for h in parse_pihole_hosts("home|https://192.0.2.53,home|https://192.0.2.99", ENV)] == ["home"]
