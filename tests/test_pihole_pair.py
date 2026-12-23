"""Pi-hole pair check (issue 169). Read only. Offline: a local UDP server for the DNS question, fake Pi-hole
replies, example addresses (192.0.2.x), made-up tokens and temporary files. No real Pi-hole is contacted."""
import asyncio
import json
import socket
import threading

import httpx

import app as app_module
import pihole
from conftest import admin_client
from test_pihole_token import TOKEN, make_app  # same app wiring as the token tests

HOST_A = "http://192.0.2.50"
HOST_B = "http://192.0.2.51"


def row(name, gravity=412300, version="v6.1", local=24, ok=True):
    return {"name": name, "ok": ok, "gravity": gravity, "version": version, "local_records": local}


def test_both_fine_and_agreeing_shows_no_differences():
    report = pihole.pair_report([("main", HOST_A), ("backup", HOST_B)], {"main": True, "backup": True},
                                {"main": row("main"), "backup": row("backup")})
    assert report["differences"] == []
    assert [h["answers"] for h in report["hosts"]] == [True, True]


def test_one_silent_pihole_is_listed_as_not_answering():
    report = pihole.pair_report([("main", HOST_A), ("backup", HOST_B)], {"main": True, "backup": False},
                                {"main": row("main"), "backup": row("backup")})
    assert {"item": "DNS question", "values": {"main": "Answering", "backup": "Not answering"}} in report["differences"]


def test_counts_and_versions_that_differ_are_listed():
    report = pihole.pair_report([("main", HOST_A), ("backup", HOST_B)], {"main": True, "backup": True},
                                {"main": row("main"), "backup": row("backup", gravity=398100, version="v6.0", local=23)})
    items = {d["item"]: d["values"] for d in report["differences"]}
    assert items["Blocklist size"] == {"main": 412300, "backup": 398100}
    assert items["Version"] == {"main": "v6.1", "backup": "v6.0"}
    assert items["Local DNS records"] == {"main": 24, "backup": 23}


def test_a_host_with_no_token_is_not_checked_never_agreeing():
    report = pihole.pair_report([("main", HOST_A), ("backup", HOST_B)], {"main": True, "backup": True},
                                {"main": row("main")})  # backup has no figures this round
    items = {d["item"]: d["values"] for d in report["differences"]}
    assert items["Blocklist size"]["backup"] == "not checked"
    assert report["hosts"][1]["checked"] is False and report["hosts"][1]["figures"] is None


def test_one_pihole_alone_has_no_pair_differences():
    report = pihole.pair_report([("main", HOST_A)], {"main": False}, {"main": row("main")})
    assert report["differences"] == []


def test_figures_the_pihole_does_not_give_are_not_read_not_zero():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/auth":
            return httpx.Response(200, json={"session": {"sid": "s"}})
        if request.url.path == "/api/stats/summary":
            return httpx.Response(200, json={"queries": {"total": 10, "blocked": 2}, "gravity": {"domains_being_blocked": 5}})
        if request.url.path == "/api/dns/blocking":
            return httpx.Response(200, json={"blocking": "enabled"})
        if request.url.path == "/api/info/version":
            return httpx.Response(200, json={"version": {"core": {"local": {"version": "v6.1"}}}})
        return httpx.Response(404)  # no local DNS record list on this reply
    reader = pihole.PiholeReader((pihole.PiholeHost("main", HOST_A, TOKEN),), transport=httpx.MockTransport(handler))
    figures = asyncio.run(reader.read_all())[0]
    assert figures["gravity"] == 5 and figures["version"] == "v6.1" and figures["local_records"] is None


class _SilentOrAnswering(threading.Thread):
    """A UDP server that answers each question with a reply (flags: response bit set), or never answers."""

    def __init__(self, answer):
        super().__init__(daemon=True)
        self.answer = answer
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]

    def run(self):
        self.sock.settimeout(3)
        try:
            data, peer = self.sock.recvfrom(512)
        except OSError:
            return
        if self.answer:
            self.sock.sendto(data[:2] + b"\x81\x80" + data[4:], peer)  # same id, response bit, no error
        self.sock.close()


def _ask(monkeypatch, answer):
    server = _SilentOrAnswering(answer)
    server.start()
    monkeypatch.setattr(pihole, "DNS_PORT", server.port)
    monkeypatch.setattr(pihole, "TIMEOUT", 0.5)
    result = asyncio.run(pihole.dns_answers("http://127.0.0.1"))
    server.join(timeout=5)
    return result


def test_a_dns_reply_means_answering(monkeypatch):
    assert _ask(monkeypatch, answer=True) is True


def test_no_dns_reply_means_not_answering(monkeypatch):
    assert _ask(monkeypatch, answer=False) is False


def test_the_dns_question_is_a_plain_a_query():
    packet = pihole.dns_question("example.com", 0x1234)
    assert packet[:2] == b"\x12\x34" and packet[2:4] == b"\x01\x00"  # id, recursion desired
    assert packet.endswith(b"\x00\x01\x00\x01")  # type A, class IN
    assert b"\x07example\x03com\x00" in packet


def test_pair_route_checks_every_configured_pihole_and_never_shows_a_token(tmp_path, people_file, monkeypatch):
    monkeypatch.setattr(app_module, "read_env", lambda *a, **k: {})

    async def fake_answers(address):
        return address == HOST_A  # the backup stays silent

    monkeypatch.setattr(pihole, "dns_answers", fake_answers)
    admin = admin_client(people_file, make_app(tmp_path, people_file))
    admin.put("/api/config/settings/PIHOLE_HOSTS", json={"value": f"main|{HOST_A}, backup|{HOST_B}"})
    admin.put("/api/config/secrets/PIHOLE_TOKEN:main", json={"value": TOKEN})
    body = admin.get("/api/pihole").json()
    assert TOKEN not in json.dumps(body)
    assert [r["name"] for r in body["hosts"]] == ["main"]
    names = {h["name"]: h for h in body["pair"]["hosts"]}
    assert names["main"]["answers"] is True and names["backup"]["answers"] is False
    assert names["backup"]["checked"] is False
    items = {d["item"]: d["values"] for d in body["pair"]["differences"]}
    assert items["Blocklist size"]["backup"] == "not checked"
    assert items["DNS question"] == {"main": "Answering", "backup": "Not answering"}
