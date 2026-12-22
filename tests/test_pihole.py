"""Pi-hole card: the reader against a fake Pi-hole v6 API. No real server is contacted."""

import asyncio
import json
import shutil
import ssl
import subprocess
from pathlib import Path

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
    # The server ended the session and now refuses the token on sign-in.
    good.transport = httpx.MockTransport(lambda request: httpx.Response(401, json={}))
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


class CountingPihole:
    """Fake v6 API that counts sign-ins. valid_sids lets a test end a session on the server."""

    def __init__(self):
        self.sign_ins = 0
        self.attempts = 0
        self.valid_sids = set()
        self.next = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/auth":
            self.attempts += 1
            if json.loads(request.read()).get("password") != TOKEN:
                return httpx.Response(401, json={})
            self.sign_ins += 1
            self.next += 1
            sid = f"sid-{self.next}"
            self.valid_sids.add(sid)
            return httpx.Response(200, json={"session": {"sid": sid, "valid": True}})
        if request.headers.get("X-FTL-SID") not in self.valid_sids:
            return httpx.Response(401, json={})
        if request.url.path == "/api/stats/summary":
            return httpx.Response(200, json={"queries": {"total": 1200, "blocked": 310}})
        if request.url.path == "/api/dns/blocking":
            return httpx.Response(200, json={"blocking": "enabled"})
        return httpx.Response(404)


def test_two_reads_sign_in_once_and_reuse_the_session():
    server = CountingPihole()
    reader = PiholeReader(hosts("home|https://192.0.2.53", ENV), transport=httpx.MockTransport(server))
    assert read(reader)[0]["ok"] is True
    assert read(reader)[0]["ok"] is True
    assert server.sign_ins == 1


def test_an_ended_session_is_replaced_with_one_new_sign_in():
    server = CountingPihole()
    reader = PiholeReader(hosts("home|https://192.0.2.53", ENV), transport=httpx.MockTransport(server))
    read(reader)
    server.valid_sids.clear()  # the server ended the session
    row = read(reader)[0]
    assert row["ok"] is True and row["blocked_today"] == 310
    assert server.sign_ins == 2


def test_a_refused_token_is_not_retried_in_a_loop():
    server = CountingPihole()
    reader = PiholeReader(hosts("home|https://192.0.2.53", {"PIHOLE_TOKEN_HOME": "wrong"}), transport=httpx.MockTransport(server))
    row = read(reader)[0]
    assert row["ok"] is False and row["error"] == "the token was refused"
    assert server.attempts == 1  # one sign-in try per read, no loop


def test_a_bad_ca_file_is_an_error_on_each_card_not_a_silent_fallback():
    reader = PiholeReader(hosts("home|https://192.0.2.53", ENV), ca_file="/nonexistent/pihole-ca.pem")
    rows = read(reader)
    assert rows[0]["ok"] is False and rows[0]["blocked_today"] is None
    assert "PIHOLE_CA_FILE" in rows[0]["error"]


def test_checking_is_on_by_default_and_a_good_ca_file_is_used(tmp_path):
    assert PiholeReader(hosts())._verify() is True
    openssl = shutil.which("openssl")
    if not openssl:
        pytest.skip("openssl is not installed")
    pem = tmp_path / "pihole-ca.pem"
    subprocess.run([openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", str(tmp_path / "k.pem"),
                    "-out", str(pem), "-subj", "/CN=test-private-ca", "-days", "2"], check=True, capture_output=True)
    context = PiholeReader(hosts(), ca_file=str(pem))._verify()
    assert isinstance(context, ssl.SSLContext)
    assert context.verify_mode == ssl.CERT_REQUIRED


def test_the_card_has_styles_and_an_old_data_tag():
    page = (Path(__file__).resolve().parent.parent / "static" / "index.html").read_text(encoding="utf-8")
    for selector in (".pihole-grid{", ".pihole-card{", ".pihole-card.old{", ".pihole-card.old .pihole-figs{"):
        assert selector in page
    assert '"Old data"' in page
