"""#370: the local certificate authority that the dashboard offers for download. Sample certificates only (Sample Home CA)."""
import base64
import re

import pytest
from fastapi.testclient import TestClient

import local_ca
from conftest import SITE, sign_in_admin

# Public sample certificates, generated for these tests. The key is never stored; the fake key block below is refused before it is read.
SAMPLE_CA = """-----BEGIN CERTIFICATE-----
MIIBujCCAV+gAwIBAgIUb8/NZPdfK71PE3fz2nmt+I3mcFQwCgYIKoZIzj0EAwIw
KjEXMBUGA1UEAwwOU2FtcGxlIEhvbWUgQ0ExDzANBgNVBAoMBlNhbXBsZTAeFw0y
NjEyMzAwODU5MDRaFw0zNjEyMjcwODU5MDRaMCoxFzAVBgNVBAMMDlNhbXBsZSBI
b21lIENBMQ8wDQYDVQQKDAZTYW1wbGUwWTATBgcqhkjOPQIBBggqhkjOPQMBBwNC
AAQ9Fh5isHfLMjn1iWrPLU7spb8BUJcj7MBLWmzWpGWh1KJ3APH23BZRXs8ayfdJ
rWMxIhfexKq0iNI1tDSPSQHWo2MwYTAdBgNVHQ4EFgQUghfhU6DqSo8HVSatImom
mWGXDtAwHwYDVR0jBBgwFoAUghfhU6DqSo8HVSatImommWGXDtAwDwYDVR0TAQH/
BAUwAwEB/zAOBgNVHQ8BAf8EBAMCAQYwCgYIKoZIzj0EAwIDSQAwRgIhAJEwX0Fs
CZY2SgVpKJMskA7Em5jIEu0u0+Up9zRbg7onAiEAliizlGGLgMx0RDscS2ZXJh30
l+ruevSTHJ6AqsliKGs=
-----END CERTIFICATE-----
"""
SAMPLE_LEAF = """-----BEGIN CERTIFICATE-----
MIIBizCCATKgAwIBAgIUCtk1pzE/aEqmWHBXkBD8krYMhLMwCgYIKoZIzj0EAwIw
HTEbMBkGA1UEAwwSc2FtcGxlLmV4YW1wbGUubmV0MB4XDTI2MTIzMDA4NTkwNFoX
DTI3MTIzMDA4NTkwNFowHTEbMBkGA1UEAwwSc2FtcGxlLmV4YW1wbGUubmV0MFkw
EwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAExBAaCeUqgYR8n8zKk4fT8qliRRcnzFxk
DP8NSJZYVdVP9w/tmLGDavC+YuElI6McZGrjn4yzoE4xXKQSGkYtA6NQME4wHQYD
VR0OBBYEFNKykBtf4R5kiemkgq7CzVxaurgaMB8GA1UdIwQYMBaAFNKykBtf4R5k
iemkgq7CzVxaurgaMAwGA1UdEwEB/wQCMAAwCgYIKoZIzj0EAwIDRwAwRAIgY/mb
WqNCOhAxkdSm94qJ0mymN5hiroIKtaVVmJwJCKkCIERsf3CX3nU21O5D4Neu7hn3
lllu+/MF0Ir7AZOox0L4
-----END CERTIFICATE-----
"""
FAKE_KEY = "-----BEGIN PRIVATE KEY-----\nMIIBVAIBADANBgkqhkiG9w0BAQEFAASCAT4wggE6AgEAAkEA\n-----END PRIVATE KEY-----\n"


def _der(pem):
    body = re.search(r"-----BEGIN CERTIFICATE-----(.*?)-----END CERTIFICATE-----", pem, re.S).group(1)
    return base64.b64decode(re.sub(r"\s", "", body))


@pytest.fixture
def ca_file(path):
    return path.with_name(local_ca.FILE_NAME)


def test_nothing_is_offered_when_no_certificate_is_set(client, ca_file):
    assert client.get("/api/certificates").json()["local_ca"] is None
    assert client.get("/api/local-ca/download").status_code == 404
    assert not ca_file.exists()


def test_admin_pastes_the_ca_and_it_is_offered_as_a_crt_file(client, ca_file):
    saved = client.put("/api/local-ca", json={"pem": SAMPLE_CA})
    assert saved.status_code == 200, saved.text
    assert saved.json()["name"].startswith("CN=Sample Home CA") and re.fullmatch(r"([0-9A-F]{2}:){31}[0-9A-F]{2}", saved.json()["fingerprint"])
    listed = client.get("/api/certificates").json()["local_ca"]
    assert listed["fingerprint"] == saved.json()["fingerprint"] and listed["download_name"] == "local-ca.crt"
    got = client.get("/api/local-ca/download")
    assert got.status_code == 200 and got.headers["content-type"].startswith("application/x-x509-ca-cert")
    assert "local-ca.crt" in got.headers["content-disposition"] and got.content == _der(SAMPLE_CA)
    assert got.content[:1] == b"\x30"  # DER, which phones and Windows open directly
    assert ca_file.read_text().startswith("-----BEGIN CERTIFICATE-----")
    assert "PRIVATE KEY" not in ca_file.read_text()


@pytest.mark.parametrize("text, words", [
    (SAMPLE_CA + FAKE_KEY, "private key"),
    (SAMPLE_LEAF, "not an authority"),
    (SAMPLE_CA + SAMPLE_CA, "exactly one certificate"),
    ("hello", "exactly one certificate"),
])
def test_refused_text_is_not_saved_and_the_saved_certificate_stays(client, ca_file, text, words):
    assert client.put("/api/local-ca", json={"pem": SAMPLE_CA}).status_code == 200
    before = ca_file.read_text()
    refused = client.put("/api/local-ca", json={"pem": text})
    assert refused.status_code == 400 and words in refused.json()["detail"].lower()
    assert ca_file.read_text() == before


def test_only_admins_can_save_and_the_pages_need_sign_in(client):
    anonymous = TestClient(client.app, base_url=SITE)
    assert anonymous.put("/api/local-ca", json={"pem": SAMPLE_CA}).status_code == 401
    assert anonymous.get("/api/local-ca/download").status_code == 401
    assert anonymous.get("/api/certificates").status_code == 401


def test_the_key_is_refused_before_anything_is_read(client, ca_file):
    assert client.put("/api/local-ca", json={"pem": FAKE_KEY}).status_code == 400
    assert not ca_file.exists()


def test_extra_bytes_after_the_certificate_are_refused():
    pem = (
        "-----BEGIN CERTIFICATE-----\n"
        + base64.b64encode(b"\x30\x03\x02\x01\x01" + b"\x30\x03\x02\x01\x02").decode()
        + "\n-----END CERTIFICATE-----\n"
    )
    with pytest.raises(local_ca.LocalCAError, match="more than the certificate"):
        local_ca.read_pem(pem)
