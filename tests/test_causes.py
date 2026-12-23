"""Each cause of a failed read, for each source, with real exceptions and real ssh wording. No network."""
import errno
import logging
import socket
import ssl
import subprocess

import httpx
import pytest

import app as app_module
import causes

try:  # Python 3.11 and newer have ExceptionGroup built in; 3.10 uses the backport (requirements-dev.txt)
    ExceptionGroup
except NameError:
    from exceptiongroup import ExceptionGroup  # noqa: F811
from conftest import PODMAN_OK, fake_ssh, make_pve_transport, pve_settings
from smarthome import HomeAssistant, HomeAssistantError

TOKEN = "secret-for-tests"


def caused(exc, reason):
    """The way httpx raises it: its own error, with the system error behind it."""
    middle = RuntimeError("httpcore")
    middle.__cause__ = reason
    exc.__cause__ = middle
    return exc


def cert_error(code, message="failed"):
    exc = ssl.SSLCertVerificationError(1, "certificate verify failed")
    exc.verify_code, exc.verify_message = code, message
    return exc


# name -> (exception, words of the cause, words of the fix, status)
FAULTS = {
    "name": (caused(httpx.ConnectError("x"), socket.gaierror(-2, "Name or service not known")), "was not found", "spelling", 502),
    "refused": (caused(httpx.ConnectError("x"), ConnectionRefusedError(111, "Connection refused")), "refused the connection", "running", 502),
    "no route": (caused(httpx.ConnectError("x"), OSError(errno.EHOSTUNREACH, "No route to host")), "cannot find a way", "switched on", 502),
    "off": (httpx.ConnectTimeout("x"), "did not answer in time", "switched on", 504),
    "busy": (httpx.ReadTimeout("x"), "did not answer in time", "Try again", 504),
    "untrusted": (caused(httpx.ConnectError("x"), cert_error(19)), "is not trusted", "Certificates in the README", 502),
    "expired": (caused(httpx.ConnectError("x"), cert_error(10)), "has expired", "Renew", 502),
    "wrong name": (caused(httpx.ConnectError("x"), cert_error(62)), "for another name", "on the certificate", 502),
    "wrong address": (caused(httpx.ConnectError("x"), cert_error(64)), "for another name", "on the certificate", 502),
    "too early": (caused(httpx.ConnectError("x"), cert_error(9)), "not valid yet", "date", 502),
    "not https": (caused(httpx.ConnectError("x"), ssl.SSLError(1, "wrong version number")), "unexpected reply", "http://", 502),
    "not http": (httpx.RemoteProtocolError("x"), "unexpected reply", "http://", 502),
    "http to https": (httpx.ReadError("x"), "unexpected reply", "https://", 502),
    "bad address": (httpx.UnsupportedProtocol("x"), "not a valid web address", ".env", 502),
    "bad token text": (httpx.LocalProtocolError(f"Illegal header value b'{TOKEN}\\n'"), "cannot be sent", "again", 502),
    "other": (httpx.ConnectError("x"), "cannot be reached", "Check", 502),
}


def raising(exc):
    def handler(request):
        raise exc
    return httpx.MockTransport(handler)


@pytest.mark.parametrize("name", FAULTS)
def test_proxmox_says_the_cause_and_the_fix(name, client_factory, caplog):
    exc, cause, fix, status = FAULTS[name]
    with caplog.at_level(logging.WARNING):
        reply = client_factory(transport=raising(exc)).get("/api/host")
    detail = reply.json()["detail"]
    assert reply.status_code == status
    said, _, todo = detail.partition(". ")
    assert cause in said and fix in todo, detail
    assert TOKEN not in detail and "192.0.2." not in detail and not detail.endswith(".")
    assert "Proxmox request failed" in caplog.text and TOKEN not in caplog.text


@pytest.mark.parametrize("name", FAULTS)
@pytest.mark.parametrize("action", [False, True])
def test_home_assistant_says_the_cause_and_the_fix(name, action, caplog):
    import asyncio
    exc, cause, fix, status = FAULTS[name]
    ha = HomeAssistant("http://192.0.2.30:8123", TOKEN, raising(exc))
    with caplog.at_level(logging.WARNING), pytest.raises(HomeAssistantError) as caught:
        asyncio.run(ha.call("light", "turn_on", {}) if action else ha.states())
    said, _, todo = str(caught.value).partition(". ")
    assert cause in said and caught.value.status == status
    assert ("may still have gone through" if action and name == "busy" else fix) in todo
    assert TOKEN not in str(caught.value) and TOKEN not in caplog.text


def test_the_certificate_fix_comes_before_switching_the_check_off():
    text = causes.http_cause(FAULTS["untrusted"][0], causes.PROXMOX).text
    assert text.index("PVE_CA_FILE") < text.index("PVE_VERIFY_SSL=false")


def test_the_log_has_the_reason():
    assert "Connection refused" in causes.describe(FAULTS["refused"][0])
    assert "self-signed" in causes.describe(caused(httpx.ConnectError("x"), cert_error(19, "self-signed certificate")))


def test_a_loop_or_a_group_of_exceptions_is_read():
    group = ExceptionGroup("all attempts failed", [ConnectionRefusedError(111, "no"), ConnectionRefusedError(111, "no")])
    group.__context__ = exc = caused(httpx.ConnectError("x"), group)
    assert causes.http_cause(exc, causes.PROXMOX).code == "refused"


# ---------- answers that say no ----------

def test_proxmox_tells_a_refused_token_from_a_missing_permission(client_factory):
    refused = client_factory(transport=make_pve_transport({}, status_overrides={"/status": 401})).get("/api/host")
    missing = client_factory(transport=make_pve_transport({}, status_overrides={"/status": 403})).get("/api/host")
    assert refused.status_code == missing.status_code == 403
    assert "refused the token" in refused.json()["detail"] and "PVE_TOKEN_SECRET" in refused.json()["detail"]
    assert "lacks a permission" in missing.json()["detail"] and "Sys.Audit" in missing.json()["detail"]


@pytest.mark.parametrize("answer", [
    httpx.Response(200, text="<html>router</html>"), httpx.Response(200, json=[1]), httpx.Response(200, json={}),
    httpx.Response(302, headers={"Location": "https://192.0.2.99/"}),
])
def test_proxmox_unexpected_reply(answer, client_factory):
    reply = client_factory(transport=httpx.MockTransport(lambda request: answer)).get("/api/host")
    assert reply.status_code == 502 and "unexpected reply" in reply.json()["detail"] and "PVE_HOST" in reply.json()["detail"]


def test_proxmox_fault_names_the_node_setting(client_factory):
    reply = client_factory(transport=httpx.MockTransport(lambda request: httpx.Response(500))).get("/api/host")
    assert reply.status_code == 502 and "HTTP 500" in reply.json()["detail"] and "PVE_NODE" in reply.json()["detail"]


def test_a_refused_vm_action_points_to_the_task_log(client_factory):
    reply = client_factory(transport=make_pve_transport({}, status_overrides={"/status/start": 500})).post("/api/vms/111/start")
    assert reply.status_code == 502 and "task log" in reply.json()["detail"] and "PVE_NODE" not in reply.json()["detail"]


def test_a_slow_vm_action_warns_that_it_may_have_worked(client_factory):
    reply = client_factory(transport=raising(httpx.ReadTimeout("x"))).post("/api/vms/111/start")
    assert reply.status_code == 504 and "may still have gone through" in reply.json()["detail"]
    reply = client_factory(transport=raising(httpx.ConnectTimeout("x"))).post("/api/vms/111/start")
    assert reply.status_code == 504 and "may still" not in reply.json()["detail"]


def test_a_bad_proxmox_address_or_token_is_a_message_not_a_crash(client_factory):
    reply = client_factory(settings=pve_settings(pve_host="https://192.0.2.5:port")).get("/api/host")
    assert reply.status_code == 502 and "PVE_HOST is not a valid web address" in reply.json()["detail"]
    reply = client_factory(settings=pve_settings(pve_token_secret="secrét")).get("/api/host")
    assert reply.status_code == 502 and "cannot be sent" in reply.json()["detail"] and "secr" not in reply.text


def test_a_missing_or_broken_ca_file_is_a_message(client_factory, tmp_path):
    broken = tmp_path / "ca.pem"
    broken.write_text("not a certificate")
    for path in (tmp_path / "none.pem", broken):
        reply = client_factory(settings=pve_settings(pve_ca_file=str(path))).get("/api/host")
        assert reply.status_code == 503 and "PVE_CA_FILE" in reply.json()["detail"]
        assert str(tmp_path) not in reply.text


@pytest.mark.parametrize("status, kind, words", [
    (401, "refused", "HA_TOKEN"), (403, "forbidden", "ip_bans.yaml"), (302, "reply", "redirect"), (500, "reply", "HTTP 500"),
])
def test_home_assistant_answers_that_say_no(status, kind, words):
    import asyncio
    ha = HomeAssistant("http://192.0.2.30:8123", TOKEN, httpx.MockTransport(lambda request: httpx.Response(status)))
    with pytest.raises(HomeAssistantError) as caught:
        asyncio.run(ha.states())
    assert caught.value.kind == kind and words in str(caught.value)


# ---------- container hosts ----------

CHANGED = "@@@@@@@@@@@\n@ WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED! @\n@@@@@@@@@@@\nHost key verification failed."
SSH_FAULTS = {
    "name": (255, "ssh: Could not resolve hostname host-a: Name or service not known", "was not found", "DNS"),
    "refused": (255, "ssh: connect to host 192.0.2.10 port 22: Connection refused", "refused the SSH connection", "running"),
    "timeout": (255, "ssh: connect to host 192.0.2.10 port 22: Connection timed out", "did not answer in time", "switched on"),
    "banner": (255, "Connection timed out during banner exchange", "did not answer in time", "switched on"),
    "no route": (255, "ssh: connect to host 192.0.2.10 port 22: No route to host", "cannot find a way", "switched on"),
    "key refused": (255, 'Load key "/home/deploy/.ssh/id_example": error in libcrypto\ndeploy@192.0.2.10: Permission denied (publickey).', "refused the SSH sign-in", "public key"),
    "new host key": (255, "Host key verification failed.", "does not know", "Connect once"),
    "changed host key": (255, CHANGED, "has changed", "Find out why"),
    "closed": (255, "kex_exchange_identification: Connection closed by remote host", "closed the SSH connection", "log"),
    "unknown": (255, "something about /home/deploy/.ssh/id_example", "connection failed", "server log"),
    "no podman": (127, "bash: line 1: podman: command not found", "Podman was not found", "Install"),
    "podman not allowed": (126, "bash: line 1: /usr/bin/podman: Permission denied", "not allowed to use Podman", "podman ps"),
}


def ssh_fails(monkeypatch, code, text):
    def check_output(args, **kwargs):
        merged = kwargs["stderr"] == subprocess.STDOUT
        raise subprocess.CalledProcessError(code, args, output=text if merged else "", stderr=None if merged else text)
    monkeypatch.setattr(app_module.subprocess, "check_output", check_output)


@pytest.mark.parametrize("name", SSH_FAULTS)
@pytest.mark.parametrize("merged", [False, True])
def test_container_host_says_the_cause_and_the_fix(name, merged, monkeypatch, caplog):
    code, text, cause, fix = SSH_FAULTS[name]
    ssh_fails(monkeypatch, code, text)
    with caplog.at_level(logging.WARNING), pytest.raises(app_module.SshError) as caught:
        app_module._run_ssh("deploy@192.0.2.10", app_module.PODMAN_LIST_CMD, 8, merge_stderr=merged)
    said, _, todo = str(caught.value).partition(". ")
    assert cause in said and fix in todo, str(caught.value)
    for secret in ("id_example", "192.0.2.", "--format"):
        assert secret not in str(caught.value)
    assert caught.value.timed_out is (name in ("timeout", "banner"))
    assert "deploy@192.0.2.10" in caplog.text  # the log says which host


@pytest.mark.parametrize("code, text", [
    (125, 'Error: no container with name or ID "app" found: no such container'),
    (126, "Error: OCI runtime error: crun: open executable: Permission denied"),
    (127, "Error: podman start: OCI runtime attempted to invoke a command that was not found"),
])
def test_podmans_own_message_is_kept(code, text, monkeypatch):
    ssh_fails(monkeypatch, code, text)
    with pytest.raises(app_module.SshError) as caught:
        app_module._run_ssh("deploy@192.0.2.10", "podman start app", 8, merge_stderr=True)
    assert text in str(caught.value)


def test_the_list_command_fails_when_podman_fails(tmp_path):
    """It used to end with success and an empty list, so a host with no Podman looked healthy."""
    run = subprocess.run(["/bin/sh", "-c", app_module.PODMAN_LIST_CMD], env={"PATH": str(tmp_path)}, capture_output=True, text=True)
    assert run.returncode == 127 and "podman" in run.stderr
    assert causes.ssh_cause(run.returncode, run.stderr).code == "missing"


# ---------- one failing source leaves the others working ----------

def test_each_source_fails_on_its_own(client_factory):
    client = client_factory(transport=raising(FAULTS["untrusted"][0]))
    assert client.get("/api/host").status_code == 502
    assert all(host["ok"] for host in client.get("/api/containers").json()["hosts"])

    client = client_factory(ssh=fake_ssh({"deploy@192.0.2.10": PODMAN_OK, "deploy@192.0.2.11": app_module.SshError("The host refused")}))
    assert [host["ok"] for host in client.get("/api/containers").json()["hosts"]] == [True, False]
    assert client.get("/api/host").status_code == 200
