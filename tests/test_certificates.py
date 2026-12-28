"""Certificates, against real TLS servers on this machine only."""
import asyncio
import contextlib
import json
import ssl
import subprocess
import time

import pytest
from fastapi.testclient import TestClient

import certificates as ct
from app import create_app, load_settings
from bookmarks import BookmarksError
from conftest import SITE, pve_settings, sign_in_admin

DAY = 86400


def openssl(folder, *args):
    subprocess.run(["openssl", *args], cwd=folder, check=True, capture_output=True, timeout=30)


class Maker:
    """Makes certificates with any dates, self-signed or signed by one test authority."""

    def __init__(self, folder):
        self.folder, self.count = folder, 0
        (folder / "index").write_text("")
        (folder / "ca.cnf").write_text(
            "[ca]\ndefault_ca=d\n[d]\ndatabase=index\nnew_certs_dir=.\nrand_serial=yes\ndefault_md=sha256\npolicy=p\n"
            "unique_subject=no\nemail_in_dn=no\n[p]\ncommonName=supplied\n[root]\nbasicConstraints=critical,CA:TRUE\nsubjectKeyIdentifier=hash\n")
        openssl(folder, "req", "-newkey", "rsa:2048", "-nodes", "-keyout", "key.pem", "-out", "spare.csr", "-subj", "/CN=x")
        self.root = self.make("Example Lab CA", None, days=(-3000, 3000), root=True)

    def make(self, name, san, days=(-10, 200.5), signed=False, root=False):
        self.count += 1
        stem = f"c{self.count}"
        now = time.time()
        start, end = (time.strftime("%Y%m%d%H%M%SZ", time.gmtime(now + d * DAY)) for d in days)
        (self.folder / f"{stem}.ext").write_text(f"[e]\nsubjectAltName={san}\n" if san else "[e]\nbasicConstraints=CA:FALSE\n")
        openssl(self.folder, "req", "-new", "-key", "key.pem", "-out", f"{stem}.csr", "-subj", f"/CN={name}")
        who = ["-cert", self.root.name, "-keyfile", "key.pem"] if signed else ["-selfsign", "-keyfile", "key.pem"]
        extra = ["-extensions", "root"] if root else ["-extfile", f"{stem}.ext", "-extensions", "e"]
        openssl(self.folder, "ca", "-config", "ca.cnf", "-batch", "-notext", *who, *extra,
                "-startdate", start, "-enddate", end, "-in", f"{stem}.csr", "-out", f"{stem}.pem")
        return self.folder / f"{stem}.pem"


@pytest.fixture(scope="module")
def maker(tmp_path_factory):
    return Maker(tmp_path_factory.mktemp("certs"))


@contextlib.asynccontextmanager
async def serve(maker, pem, port=0):
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(pem, maker.folder / "key.pem")
    seen = []

    async def handle(reader, writer):
        with contextlib.suppress(Exception):
            seen.append(await reader.read(100))
        writer.close()

    running = await asyncio.start_server(handle, "127.0.0.1", port, ssl=context)
    try:
        yield running.sockets[0].getsockname()[1], seen
    finally:
        running.close()


def authorities(maker=None):
    context = ct._known_authorities()
    if maker:
        context.load_verify_locations(maker.root)
    return context


def read(maker, pem, known=True):
    async def go():
        async with serve(maker, pem) as (port, seen):
            result = await ct.fetch("127.0.0.1", port, authorities(maker if known else None))
            await asyncio.sleep(0.05)
            return result, seen
    return asyncio.run(go())


GOOD = "IP:127.0.0.1"


# ---------- what one certificate says ----------


@pytest.mark.parametrize("signed, known, kind, signer", [
    (False, True, "self", "page.example.com"), (True, True, "known", "Example Lab CA"), (True, False, "private", "Example Lab CA")])
def test_who_signed_it(maker, signed, known, kind, signer):
    result, seen = read(maker, maker.make("page.example.com", GOOD, signed=signed), known)
    assert (result["kind"], result["signer"], result["name_ok"]) == (kind, signer, True)
    assert result["not_after"] - time.time() == pytest.approx(200.5 * DAY, abs=60)
    assert not any(seen), "nothing may be sent after the handshake"


@pytest.mark.parametrize("days", [(-20, -1), (5, 50)])
@pytest.mark.parametrize("signed, kind", [(True, "known"), (False, "self")])
def test_out_of_date_still_says_who_signed_it(maker, days, signed, kind):
    result, _ = read(maker, maker.make("page.example.com", GOOD, days, signed))
    assert result["kind"] == kind


def test_out_of_date_from_an_unknown_authority_is_not_called_known(maker):
    assert read(maker, maker.make("page.example.com", GOOD, (-20, -1), True), known=False)[0]["kind"] == "private"


@pytest.mark.parametrize("san", [None, "DNS:127.0.0.1", "IP:192.0.2.1", "DNS:page.example.com"])
def test_wrong_name_is_noticed(maker, san):
    assert read(maker, maker.make("127.0.0.1", san))[0]["name_ok"] is False


@pytest.mark.parametrize("host, dns, ok", [
    ("nas.example.com", ["nas.example.com"], True), ("NAS.example.com.", ["nas.example.com"], True),
    ("nas.example.com", ["*.example.com"], True), ("a.nas.example.com", ["*.example.com"], False),
    ("example.com", ["*.example.com"], False), ("example.com", ["*.com"], False), ("nas", ["*"], False),
    ("bücher.example.com", ["xn--bcher-kva.example.com"], True), ("nas..example.com", ["*.example.com"], False), ("nas.example.com", [], False)])
def test_names_follow_browser_rules(host, dns, ok):
    assert ct.covers({"dns": dns, "ips": []}, host) is ok


def test_ipv6_address_matches():
    assert ct.covers({"dns": [], "ips": [bytes.fromhex("20010db8" + "0" * 23 + "1")]}, "2001:db8::1")


def test_damaged_certificates_raise_only_value_error(maker):
    der = ssl.PEM_cert_to_DER_cert(maker.make("page.example.com", GOOD).read_text())
    assert ct.parse(der)["own_signer"]
    for cut in range(0, len(der)):
        with pytest.raises(ValueError):
            ct.parse(der[:cut])
    for at in range(len(der)):  # any single wrong byte
        with contextlib.suppress(ValueError):
            ct.parse(der[:at] + bytes([der[at] ^ 0xFF]) + der[at + 1 :])


@pytest.mark.parametrize("tag, text, year", [(0x17, b"490101000000Z", 2049), (0x17, b"500101000000Z", 1950), (0x18, b"99991231235959Z", 9999)])
def test_both_date_forms(tag, text, year):
    assert time.gmtime(ct._time(tag, text)).tm_year == year


@pytest.mark.parametrize("url, expected", [
    ("https://192.0.2.1", ("192.0.2.1", 443)), ("https://nas.example.com:8006/x", ("nas.example.com", 8006)), ("https://[2001:db8::1]:1", ("2001:db8::1", 1)),
    ("http://192.0.2.1", None), ("tcp://192.0.2.1:22", None), ("https://x:99999", None), ("", None)])
def test_only_https_addresses(url, expected):
    assert ct.address(url) == expected


# ---------- the daily check ----------


class Lab:
    """A checker with a clock and answers the test sets."""

    def __init__(self, folder, targets=(("NAS", "https://192.0.2.5"),)):
        self.now, self.targets, self.calls = 1_800_000_000.0, list(targets), []
        self.answer = {}
        self.memory = folder / "certificates.json"
        self.restart()

    def restart(self):
        self.checker = ct.CertificateChecker(lambda: self.targets, self.memory, self.fetch, 0.2, lambda: self.now)

    def set(self, fingerprint="a", kind="self", days=100.0, host="192.0.2.5", early=False):
        self.answer[host] = {"kind": kind, "signer": "x", "not_before": self.now + (5 if early else -5), "not_after": self.now + days * DAY,
                             "name_ok": True, "fingerprint": fingerprint}

    async def fetch(self, host, port):
        self.calls.append((host, port))
        answer = self.answer.get(host)
        if answer == "silent":
            await asyncio.sleep(5)
        if isinstance(answer, Exception) or answer is None:
            raise answer or ConnectionRefusedError()
        return dict(answer)

    def check(self):
        asyncio.run(self.checker.check())
        return self.rows()

    def rows(self):
        return self.checker.rows(30, 7)


@pytest.fixture
def lab(tmp_path):
    return Lab(tmp_path)


@pytest.mark.parametrize("days, state, left", [(100.5, "ok", 100), (30, "ok", 30), (29.9, "warn", 29), (7, "warn", 7), (6.9, "bad", 6), (0.5, "bad", 0), (-0.5, "bad", -1)])
def test_colours(lab, days, state, left):
    lab.set(days=days)
    row = lab.check()[0]
    assert (row["state"], row["days_left"]) == (state, left)


def test_not_valid_yet_is_bad(lab):
    lab.set(early=True)
    row = lab.check()[0]
    assert row["state"] == "bad" and row["early"]


def test_days_are_counted_when_shown(lab):
    lab.set(days=30.5)
    lab.check()
    lab.now += DAY
    assert (lab.rows()[0]["state"], lab.rows()[0]["days_left"]) == ("warn", 29)


@pytest.mark.parametrize("answer, words", [(None, "No answer"), ("silent", "No answer"), (ct.CertificateError("It answers, but no certificate"), "It answers, but")])
def test_no_answer_is_unknown_even_after_a_good_one(lab, answer, words):
    lab.set()
    assert lab.check()[0]["state"] == "ok"
    lab.answer["192.0.2.5"] = answer
    lab.now += DAY
    row = lab.check()[0]
    assert row["state"] == "unknown" and words in row["problem"] and row["days_left"] is None and row["kind"] is None


def test_once_a_day_and_an_hour_after_no_answer(lab):
    lab.set()
    lab.check()
    lab.now += DAY - 1
    lab.check()
    assert len(lab.calls) == 1
    lab.now += 1
    lab.answer.clear()
    lab.check()
    lab.now += 3599
    lab.check()
    assert len(lab.calls) == 2
    lab.now += 1
    lab.check()
    assert len(lab.calls) == 3


def test_age_is_that_of_the_oldest_check(lab):
    assert lab.checker.checked_age() is None
    lab.set()
    lab.check()
    lab.now += 7200
    assert lab.checker.checked_age() == 7200


def test_new_and_removed_bookmarks(lab):
    lab.set()
    lab.check()
    lab.targets += [("Same", "https://192.0.2.5/admin"), ("Other", "https://192.0.2.6:8443"), ("Plain", "http://192.0.2.7")]
    rows = lab.check()
    assert lab.calls == [("192.0.2.5", 443), ("192.0.2.6", 8443)]
    assert [(r["names"], r["address"]) for r in rows] == [(["NAS", "Same"], "192.0.2.5:443"), (["Other"], "192.0.2.6:8443")]
    lab.targets.clear()
    assert lab.check() == [] and json.loads(lab.memory.read_text()) == {}


def test_changed_self_signed_certificate_is_pointed_out_for_two_weeks(lab):
    lab.set("a")
    assert lab.check()[0]["changed_at"] is None
    lab.now += DAY
    lab.restart()  # remembered across a restart
    lab.set("b")
    changed = lab.now
    assert lab.check()[0]["changed_at"] == changed
    lab.now += 13 * DAY
    lab.restart()
    assert lab.check()[0]["changed_at"] == changed
    lab.now += DAY
    assert lab.rows()[0]["changed_at"] is None


@pytest.mark.parametrize("before, after, told", [("known", "known", False), ("known", "self", True), ("self", "private", True), ("private", "private", True), ("self", "known", False)])
def test_which_changes_are_pointed_out(lab, before, after, told):
    lab.set("a", before)
    lab.check()
    lab.now += DAY
    lab.set("b", after)
    assert (lab.check()[0]["changed_at"] is not None) is told


def test_no_answer_in_between_does_not_hide_a_change(lab):
    lab.set("a")
    lab.check()
    lab.now += DAY
    lab.answer.clear()
    lab.check()
    lab.now += 3600
    lab.set("b")
    assert lab.check()[0]["changed_at"] == lab.now


@pytest.mark.parametrize("text", ["", "{", "[]", '{"192.0.2.5:443": 1}', '{"192.0.2.5:443": {"fingerprint": "a"}}', "\udcff"])
def test_damaged_memory_starts_again(lab, text):
    lab.memory.write_bytes(text.encode("utf-8", "surrogateescape"))
    lab.set("b")
    assert lab.check()[0]["state"] == "ok"
    assert json.loads(lab.memory.read_text())["192.0.2.5:443"]["fingerprint"] == "b"


def test_memory_that_cannot_be_saved_does_not_stop_the_check(lab):
    lab.memory.mkdir()
    lab.set()
    assert lab.check()[0]["state"] == "ok"


def test_damaged_bookmarks_keep_the_last_results(lab):
    lab.set()
    lab.check()

    def broken():
        raise BookmarksError("is damaged")
    lab.checker._targets = broken
    with pytest.raises(BookmarksError):
        asyncio.run(lab.checker.check())
    assert lab.rows()[0]["state"] == "ok" and "192.0.2.5:443" in lab.memory.read_text()


def test_real_change_and_real_silence(maker, tmp_path, monkeypatch):
    """The whole way: one port, first one certificate, then another, then something that is not TLS, then nothing."""
    first, second = maker.make("one", GOOD), maker.make("two", GOOD)
    context = authorities(maker)
    monkeypatch.setattr(ct, "_known_authorities", lambda: context)
    clock = [time.time()]

    async def plain(reader, writer):
        writer.write(b"HTTP/1.1 400 Bad Request\r\n\r\n")
        writer.close()

    async def go():
        async with serve(maker, first) as (port, _):
            checker = ct.CertificateChecker(lambda: [("Page", f"https://127.0.0.1:{port}")], tmp_path / "c.json", clock=lambda: clock[0])
            await checker.check()
            rows = checker.rows(30, 7)
        async with serve(maker, second, port):
            clock[0] += DAY
            await checker.check()
            rows += checker.rows(30, 7)
        server = await asyncio.start_server(plain, "127.0.0.1", port)
        clock[0] += DAY
        await checker.check()
        rows += checker.rows(30, 7)
        server.close()
        await server.wait_closed()
        clock[0] += DAY
        await checker.check()
        return rows + checker.rows(30, 7)

    one, two, not_tls, gone = asyncio.run(go())
    assert (one["state"], one["changed_at"]) == ("ok", None)
    assert two["changed_at"] is not None and two["signer"] == "two"
    assert not_tls["problem"].startswith("It answers") and gone["problem"].startswith("No answer")


# ---------- the app ----------


def test_the_app_checks_proxmox_and_https_bookmarks(maker, tmp_path, monkeypatch):
    link = {"name": "Page", "url": "https://nas.example.com"}
    (tmp_path / "bookmarks.json").write_text(json.dumps({
        "groups": [{"name": "G", "links": [link, {"name": "Off", "url": "https://192.0.2.9", "check": False}, {"name": "Plain", "url": "http://192.0.2.8"}]}],
        "services": [{"name": "SSH", "address": "192.0.2.8:22"}]}))
    calls = []

    async def fetch(host, port, _):
        calls.append((host, port))
        return {"kind": "self", "signer": None, "not_before": 0, "not_after": time.time() + 20.5 * DAY, "name_ok": True, "fingerprint": "a"}

    async def no_probe(key):
        return True
    monkeypatch.setattr(ct, "fetch", fetch)
    import bookmarks as bm
    checker = bm.StatusChecker(lambda: [], no_probe)
    app = create_app(pve_settings(pve_host="https://192.0.2.1:8006"), status_checker=checker, bookmarks_file=tmp_path / "bookmarks.json", people_file=tmp_path / "people.json")
    with TestClient(app, base_url=SITE) as client:
        sign_in_admin(client)
        for _ in range(100):
            items = client.get("/api/certificates").json()["items"]
            if len(items) == 2 and all(i["state"] != "pending" for i in items):
                break
            time.sleep(0.05)
    assert sorted(calls) == [("192.0.2.1", 8006), ("nas.example.com", 443)]
    assert {i["names"][0]: (i["state"], i["days_left"]) for i in items} == {"Proxmox": ("warn", 20), "Page": ("warn", 20)}
    assert "fingerprint" not in items[0]


@pytest.mark.parametrize("warn, bad, expected", [("", "", (30, 7)), ("60", "14", (60, 14)), ("5", "", (30, 7)), ("x", "7", (30, 7)), ("30", "0", (30, 7)), ("nan", "7", (30, 7))])
def test_limits_are_settings(warn, bad, expected):
    settings = load_settings({"CERT_WARN_DAYS": warn, "CERT_BAD_DAYS": bad})
    assert (settings.cert_warn_days, settings.cert_bad_days) == expected


def test_memory_file_is_not_committed():
    assert "certificates.json" in (ct.Path(ct.__file__).parent / ".gitignore").read_text().splitlines()


# ---------- details and downloads (#319) ----------


def chain_file(maker, name, out):
    """A server file with its own certificate and then the test authority, as a server sends its chain."""
    path = maker.folder / out
    path.write_text(maker.make(name, GOOD, signed=True).read_text() + maker.root.read_text())
    return path


def test_details_say_what_the_certificate_is(maker):
    result, _ = read(maker, maker.make("page.example.com", GOOD, signed=True))
    details = result["details"]
    assert details["subject"] == "CN=page.example.com" and details["issuer"] == "CN=Example Lab CA"
    assert details["key"] == "RSA 2048 bits" and details["names"] == ["127.0.0.1"]
    assert len(details["fingerprint"].split(":")) == 32 and details["fingerprint"] == details["fingerprint"].upper()
    assert details["chain_count"] == 1 and result["der"][0] == 0x30
    assert ssl.DER_cert_to_PEM_cert(result["der"]).startswith("-----BEGIN CERTIFICATE-----")


# The chain is read with SSLObject.get_unverified_chain, which Python 3.13 added. Older Pythons
# report an empty chain (see certificates._handshake), so chain assertions only run where it exists.
CHAIN_READABLE = hasattr(ssl.SSLObject, "get_unverified_chain")
needs_chain = pytest.mark.skipif(not CHAIN_READABLE, reason="Python 3.13+ is needed to read the server's chain")


@needs_chain
def test_the_chain_the_server_sent_is_kept(maker):
    result, _ = read(maker, chain_file(maker, "chain.example.com", "chain.pem"))
    assert result["details"]["chain_count"] == 2 and len(result["chain"]) == 2
    assert result["chain"][0] == result["der"] and result["chain"][1] != result["der"]


def test_download_is_only_for_pages_on_the_list(maker, tmp_path):
    path = chain_file(maker, "dl.example.com", "dl.pem")

    async def go():
        async with serve(maker, path) as (port, _):
            checker = ct.CertificateChecker(lambda: [("NAS", f"https://127.0.0.1:{port}")], tmp_path / "certificates.json")
            await checker.check()
            return f"127.0.0.1:{port}", checker
    address, checker = asyncio.run(go())
    name, body = checker.download(address, False)
    assert name == f"certificate-{address.replace('.', '-').replace(':', '-')}.pem" and body.count(b"BEGIN CERTIFICATE") == 1
    if CHAIN_READABLE:
        name, body = checker.download(address, True)
        assert name.endswith("-with-chain.pem") and body.count(b"BEGIN CERTIFICATE") == 2
    assert checker.download("evil.example:443", False) is None
    assert checker.download("127.0.0.1:1", True) is None


def test_the_app_gives_the_pem_only_to_a_signed_in_admin(maker, tmp_path):
    der = ssl.PEM_cert_to_DER_cert(maker.make("app.example.com", GOOD, signed=True).read_text())

    async def fetch(host, port):
        return {"kind": "known", "signer": "Example Lab CA", "not_before": 0, "not_after": time.time() + 20.5 * DAY,
                "name_ok": True, "fingerprint": "a", "der": der, "chain": [der], "details": {"names": ["127.0.0.1"]}}
    checker = ct.CertificateChecker(lambda: [("Page", "https://nas.example.com")], tmp_path / "certificates.json", fetch=fetch)
    app = create_app(pve_settings(pve_host="https://192.0.2.1:8006"), certificate_checker=checker,
                     bookmarks_file=tmp_path / "bookmarks.json", people_file=tmp_path / "people.json")
    params = {"address": "nas.example.com:443", "chain": "1"}
    with TestClient(app, base_url=SITE) as client:
        assert client.get("/api/certificates/download", params=params).status_code == 401
        sign_in_admin(client)
        for _ in range(100):
            if client.get("/api/certificates").json()["items"][0]["state"] != "pending":
                break
            time.sleep(0.05)
        got = client.get("/api/certificates/download", params=params)
        missing = client.get("/api/certificates/download", params={"address": "192.0.2.99:443"})
    assert got.status_code == 200 and got.headers["content-type"].startswith("application/x-pem-file")
    assert "attachment" in got.headers["content-disposition"] and "nas-example-com-443-with-chain.pem" in got.headers["content-disposition"]
    assert got.text.startswith("-----BEGIN CERTIFICATE-----") and missing.status_code == 404
