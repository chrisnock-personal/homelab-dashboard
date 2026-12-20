"""The online status check, against real servers on this machine only."""
import asyncio
import contextlib
import json
import ssl
import subprocess
import time

import pytest
from fastapi.testclient import TestClient

import bookmarks as bm
from app import create_app
from conftest import SITE, pve_settings
from people import PeopleStore


@contextlib.asynccontextmanager
async def server(reply, tls=None):
    """A raw server: records what it was sent, then answers with the given bytes (None: says nothing)."""
    seen, stop = [], asyncio.Event()

    async def handle(reader, writer):
        with contextlib.suppress(Exception):
            seen.append(await reader.readuntil(b"\r\n\r\n"))
            if reply is None:
                await stop.wait()
            writer.write(reply)
            await writer.drain()
            await stop.wait()  # stay open: a check that waits for the body would time out
        writer.close()

    srv = await asyncio.start_server(handle, "127.0.0.1", 0, ssl=tls)
    try:
        yield srv.sockets[0].getsockname()[1], seen
    finally:
        stop.set()
        srv.close()


def http(status, extra=""):
    return f"HTTP/1.1 {status} X\r\nContent-Length: 1000\r\nSet-Cookie: a=b\r\n{extra}\r\n".encode()


def rounds(keys, count=1, **options):
    async def go():
        checker = bm.StatusChecker(lambda: keys, **options)
        for _ in range(count):
            await checker.check()
        return [checker.status(k) for k in keys]
    return asyncio.run(go())


@pytest.mark.parametrize("status", [200, 204, 301, 401, 403, 404, 500, 503])
def test_any_http_reply_is_online(status):
    async def go():
        async with server(http(status)) as (port, _):
            return await bm.probe(f"http://127.0.0.1:{port}/")
    assert asyncio.run(asyncio.wait_for(go(), 3)) is True


def test_redirects_are_not_followed_and_nothing_private_is_sent(monkeypatch, tmp_path):
    netrc = tmp_path / "netrc"
    netrc.write_text("machine 127.0.0.1 login me password hunter2\n")
    monkeypatch.setenv("NETRC", str(netrc))
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")

    async def go():
        async with server(http(200)) as (other, other_seen):
            async with server(http(302, f"Location: http://127.0.0.1:{other}/\r\n")) as (port, seen):
                checker = bm.StatusChecker(lambda: [f"http://127.0.0.1:{port}/x"])
                await checker.check()
                await checker.check()
                return seen, other_seen, checker.status(f"http://127.0.0.1:{port}/x")
    seen, other_seen, status = asyncio.run(go())
    assert len(seen) == 2 and not other_seen and status == "online"
    sent = b"".join(seen).lower()
    assert b"authorization" not in sent and b"cookie" not in sent and b"get /x " in sent


def test_a_self_signed_certificate_is_accepted_here(tmp_path):
    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", key, "-out", cert, "-days", "1",
                    "-subj", "/CN=other.example"], check=True, capture_output=True)
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(cert, key)

    async def go():
        async with server(http(200), tls) as (port, _):
            return await bm.probe(f"https://127.0.0.1:{port}/")
    assert asyncio.run(go()) is True


def test_services_are_checked_by_connecting():
    async def go():
        async with server(None) as (port, _):
            checker = bm.StatusChecker(lambda: [f"tcp://127.0.0.1:{port}"])
            await checker.check()
            return checker.status(f"tcp://127.0.0.1:{port}")
    assert asyncio.run(go()) == "online"


def test_silence_closed_ports_and_non_http_replies_fail_twice_before_down():
    async def go():
        async with server(None) as (silent, _), server(b"SSH-2.0-x\r\n\r\n") as (odd, _):
            keys = [f"http://127.0.0.1:{silent}", f"http://127.0.0.1:{odd}", "http://127.0.0.1:1", "tcp://127.0.0.1:1", "http://no-such.invalid"]
            checker = bm.StatusChecker(lambda: keys, timeout=0.5)
            await checker.check()
            first = [checker.status(k) for k in keys]
            await checker.check()
            return first, [checker.status(k) for k in keys]
    first, second = asyncio.run(go())
    assert set(first) == {"unchecked"} and set(second) == {"down"}


def test_one_failure_keeps_online_and_one_success_resets_the_count():
    answers, seen = iter([True, False, True, False, False, True]), []

    async def fake(key):
        return next(answers)

    async def go():
        checker = bm.StatusChecker(lambda: ["k"], probe=fake)
        for _ in range(6):
            await checker.check()
            seen.append(checker.status("k"))
    asyncio.run(go())
    assert seen == ["online"] * 4 + ["down", "online"]


def test_checks_run_in_parallel_with_a_limit_on_the_whole_check():
    async def slow(key):
        await asyncio.sleep(60)

    start = time.monotonic()
    assert rounds([f"k{n}" for n in range(15)], count=2, probe=slow, timeout=0.2) == ["down"] * 15
    assert time.monotonic() - start < 1.5


def test_removed_addresses_are_forgotten():
    keys = ["a"]

    async def fake(key):
        return True

    async def go():
        checker = bm.StatusChecker(lambda: list(keys), probe=fake)
        await checker.check()
        keys[:] = ["b"]
        await checker.check()
        return checker.status("a"), checker.status("b")
    assert asyncio.run(go()) == ("unchecked", "online")


@pytest.mark.parametrize("item,key", [
    ({"url": "http://192.0.2.1", "check": True}, "http://192.0.2.1"), ({"url": "http://192.0.2.1", "check": False}, None),
    ({"address": "192.0.2.1:80", "check": True}, "tcp://192.0.2.1:80"), ({"address": "[2001:db8::1]:80", "check": True}, "tcp://[2001:db8::1]:80"),
    ({"address": "192.0.2.1", "check": True}, None), ({"address": "ask Sam", "check": True}, None),
    ({"address": "192.0.2.1:80/x", "check": True}, None), ({"address": "192.0.2.1:99999", "check": True}, None),
])
def test_what_is_checked(item, key):
    assert bm.status_key(item) == key


# ---------- with the app ----------

def wait_for(test, seconds=5):
    end = time.monotonic() + seconds
    while not test() and time.monotonic() < end:
        time.sleep(0.02)
    return test()


def app_with(path, probe, **options):
    def targets():
        view = bm.load_bookmarks(path)
        return {k for k in map(bm.status_key, [x for g in view["groups"] for x in g["links"]] + view["services"]) if k}
    return create_app(pve_settings(), bookmarks_file=path, people_file=path.parent / "people.json",
                      status_checker=bm.StatusChecker(targets, probe=probe, **options))


def signed_in_admin(client, path):
    """Adds the one admin and signs this client in (admin-only routes need it)."""
    person = PeopleStore(path.parent / "people.json").add("Owner", "#336699", "1234", True)
    assert client.post("/api/session", json={"id": person["id"], "pin": "1234"}).status_code == 200
    return client


def link(name, **more):
    return {"name": name, "url": f"http://{name}.example", **more}


def test_page_loads_never_wait_for_or_cause_a_check(path):
    path.write_text(json.dumps({"groups": [{"name": "G", "links": [link("slow"), link("off", check=False)]}]}))
    calls = []

    async def stuck(key):
        calls.append(key)
        await asyncio.sleep(60)

    with TestClient(app_with(path, stuck), base_url=SITE) as client:
        signed_in_admin(client, path)
        assert wait_for(lambda: calls)
        start = time.monotonic()
        for _ in range(30):
            links = client.get("/api/bookmarks").json()["groups"][0]["links"]
        assert time.monotonic() - start < 2 and [x["status"] for x in links] == ["unchecked", "unchecked"]
    assert calls == ["http://slow.example"]


def test_a_saved_address_is_checked_soon_and_old_ones_are_not_checked_again(path):
    path.write_text(json.dumps({"groups": [{"name": "G", "links": [link("one")]}]}))
    calls = []

    async def ok(key):
        calls.append(key)
        return True

    with TestClient(app_with(path, ok), base_url=SITE) as client:
        signed_in_admin(client, path)
        def statuses():
            return [x["status"] for x in client.get("/api/bookmarks").json()["groups"][0]["links"]]
        assert wait_for(lambda: statuses() == ["online"])
        revision = client.get("/api/bookmarks/settings").json()["revision"]
        data = {"groups": [{"name": "G", "links": [link("one"), link("two")]}]}
        assert client.put("/api/bookmarks", json={"data": data, "revision": revision}).status_code == 200
        assert wait_for(lambda: statuses() == ["online", "online"])
    assert calls == ["http://one.example", "http://two.example"]


def test_rounds_repeat_and_survive_a_damaged_file_and_a_surprise(path):
    path.write_text("{broken")
    calls = []

    async def ok(key):
        calls.append(key)
        return True

    app = app_with(path, ok, interval=0.05)
    with TestClient(app, base_url=SITE):
        time.sleep(0.15)
        path.unlink()
        path.mkdir()
        time.sleep(0.15)
        path.rmdir()
        path.write_text(json.dumps({"groups": [{"name": "G", "links": [link("one")]}]}))
        assert wait_for(lambda: len(calls) >= 3)


def test_the_real_app_checks_the_bookmarks_file(path):
    path.write_text(json.dumps({"hosts": {"x": "127.0.0.1"}, "groups": [{"name": "G", "links": [{"name": "A", "url": "http://{x}:1"}]}],
                                "services": [{"name": "S", "address": "{x}:1"}, {"name": "T", "address": "{x}:2", "check": False}]}))
    app = create_app(pve_settings(), bookmarks_file=path)
    checked = []
    original = bm.StatusChecker.check

    async def spy(self, only_new=False):
        checked.append(set(self._targets()))
        await original(self, only_new)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(bm.StatusChecker, "check", spy)
        with TestClient(app, base_url=SITE):
            assert wait_for(lambda: checked)
    assert checked[0] == {"http://127.0.0.1:1", "tcp://127.0.0.1:1"}
