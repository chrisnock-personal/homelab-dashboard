"""Wake-on-LAN for the Linux machines (#168). Offline only: a fake sender records the packet bytes;
no real packet is sent. Example MACs and addresses only (sample data)."""
import socket

import pytest
from fastapi.testclient import TestClient

import wake
from conftest import SITE, sign_in_admin

MAC = "00:00:5E:00:53:01"
MAC_BYTES = bytes.fromhex("00005E005301")


class FakeSender:
    def __init__(self, fail=None):
        self.sent = []
        self.fail = fail

    def __call__(self, packet, address):
        if self.fail:
            raise self.fail
        self.sent.append((packet, address))


def set_machines(monkeypatch, macs=f"lab-box-02={MAC}"):
    monkeypatch.setenv("LINUX_MACHINES", "lab-box-01|labmon@192.0.2.21, lab-box-02|labmon@192.0.2.22")
    monkeypatch.setenv("LINUX_WAKE_MACS", macs)


def no_ssh(*args, **kwargs):
    raise OSError("no machine in tests")


def make_wake_app(tmp_path, sender, people_file):
    import app as app_module
    from conftest import pve_settings
    return app_module.create_app(
        pve_settings(),
        ssh_runner=no_ssh,
        wake_sender=sender,
        people_file=people_file,
        bookmarks_file=tmp_path / "bookmarks.json",
        activity_file=tmp_path / "activity.json",
    )


# The packet itself

def test_magic_packet_is_six_ff_then_the_mac_sixteen_times():
    packet = wake.magic_packet(MAC_BYTES)
    assert len(packet) == 102
    assert packet[:6] == b"\xff" * 6
    assert packet[6:] == MAC_BYTES * 16


def test_mac_parsing_accepts_colons_or_dashes_and_refuses_the_rest():
    assert wake.parse_mac(MAC) == MAC_BYTES
    assert wake.parse_mac("00-00-5e-00-53-01") == MAC_BYTES
    for bad in ["", "00:00:5E:00:53", "00:00:5E:00:53:GG", "0000.5e00.5301", "00:00:5E:00:53:01:02", "192.0.2.1"]:
        assert wake.parse_mac(bad) is None, bad


def test_wake_macs_must_name_a_known_machine_and_have_a_valid_mac():
    names = {"lab-box-01", "lab-box-02"}
    macs, problems = wake.parse_wake_macs(f"lab-box-02={MAC}, nobody={MAC}, lab-box-01=not-a-mac, lab-box-02={MAC}", names)
    assert macs == {"lab-box-02": MAC_BYTES}
    assert len(problems) == 3
    assert any("nobody" in p for p in problems) and any("not-a-mac" in p for p in problems) and any("twice" in p for p in problems)


def test_send_wake_uses_one_broadcast_to_port_9():
    sender = FakeSender()
    wake.send_wake(MAC_BYTES, sender)
    assert sender.sent == [(wake.magic_packet(MAC_BYTES), ("255.255.255.255", 9))]


def test_the_real_sender_sets_broadcast_and_uses_udp(monkeypatch):
    calls = []

    class Sock:
        def __init__(self, family, kind):
            calls.append(("socket", family, kind))

        def setsockopt(self, level, opt, value):
            calls.append(("setsockopt", level, opt, value))

        def sendto(self, data, address):
            calls.append(("sendto", len(data), address))

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(wake.socket, "socket", Sock)
    wake.udp_sender(b"x" * 102, ("255.255.255.255", 9))
    assert ("socket", socket.AF_INET, socket.SOCK_DGRAM) in calls
    assert ("setsockopt", socket.SOL_SOCKET, socket.SO_BROADCAST, 1) in calls
    assert ("sendto", 102, ("255.255.255.255", 9)) in calls


# The route

def test_admin_can_send_one_packet_and_it_is_logged(tmp_path, monkeypatch, people_file):
    set_machines(monkeypatch)
    sender = FakeSender()
    app = make_wake_app(tmp_path, sender, people_file)
    admin = sign_in_admin(TestClient(app, base_url=SITE))
    response = admin.post("/api/linux-machines/lab-box-02/wake")
    assert response.status_code == 200, response.text
    assert response.json() == {"ok": True, "name": "lab-box-02", "result": "sent"}
    assert sender.sent == [(wake.magic_packet(MAC_BYTES), ("255.255.255.255", 9))]
    rows = admin.get("/api/activity").json()["items"]
    assert rows[0]["action"] == "wake" and rows[0]["who"] == "Owner" and rows[0]["result"] == "Done"


def test_wake_refused_for_a_machine_without_a_mac_and_nothing_is_sent(tmp_path, monkeypatch, people_file):
    set_machines(monkeypatch)
    sender = FakeSender()
    admin = sign_in_admin(TestClient(make_wake_app(tmp_path, sender, people_file), base_url=SITE))
    assert admin.post("/api/linux-machines/lab-box-01/wake").status_code == 400
    assert admin.post("/api/linux-machines/nobody/wake").status_code == 400
    assert sender.sent == []


def test_a_bad_mac_in_settings_is_not_used(tmp_path, monkeypatch, people_file):
    set_machines(monkeypatch, macs="lab-box-02=00:00:5E:00:53")
    sender = FakeSender()
    admin = sign_in_admin(TestClient(make_wake_app(tmp_path, sender, people_file), base_url=SITE))
    assert admin.post("/api/linux-machines/lab-box-02/wake").status_code == 400
    assert sender.sent == []


def test_signed_out_and_members_cannot_wake(tmp_path, monkeypatch, people_file):
    set_machines(monkeypatch)
    sender = FakeSender()
    app = make_wake_app(tmp_path, sender, people_file)
    anon = TestClient(app, base_url=SITE)
    sign_in_admin(TestClient(app, base_url=SITE))  # an admin exists, so the gate applies
    assert anon.post("/api/linux-machines/lab-box-02/wake").status_code == 401
    member = app.state.people.add("Guest", "#557799", "2468", False)
    client = TestClient(app, base_url=SITE)
    assert client.post("/api/session", json={"id": member["id"], "pin": "2468"}).status_code == 200
    assert client.post("/api/linux-machines/lab-box-02/wake").status_code == 403
    assert sender.sent == []


def test_a_failed_send_is_reported_and_logged_as_failed(tmp_path, monkeypatch, people_file):
    set_machines(monkeypatch)
    sender = FakeSender(fail=OSError(101, "Network is unreachable"))
    admin = sign_in_admin(TestClient(make_wake_app(tmp_path, sender, people_file), base_url=SITE))
    response = admin.post("/api/linux-machines/lab-box-02/wake")
    assert response.status_code == 502
    assert "could not be sent" in response.json()["detail"]
    row = admin.get("/api/activity").json()["items"][0]
    assert row["action"] == "wake" and row["result"].startswith("Failed")


def test_the_card_lists_only_machines_with_a_valid_mac(tmp_path, monkeypatch, people_file):
    set_machines(monkeypatch, macs=f"lab-box-02={MAC}, lab-box-01=bad")
    admin = sign_in_admin(TestClient(make_wake_app(tmp_path, FakeSender(), people_file), base_url=SITE))
    body = admin.get("/api/linux-machines").json()
    assert body["wakeable"] == ["lab-box-02"]


def test_the_mac_field_refuses_a_bad_form():
    import config_fields
    assert config_fields.check_wake_macs(f"lab-box-02={MAC}") == f"lab-box-02={MAC}"
    assert config_fields.check_wake_macs("") == ""
    with pytest.raises(ValueError):
        config_fields.check_wake_macs("lab-box-02=00:00:5E")
    with pytest.raises(ValueError):
        config_fields.check_wake_macs("lab-box-02")
