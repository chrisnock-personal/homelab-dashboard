"""Disk SMART (#318): a failed Proxmox read logs the reason Proxmox gave, with any serial number hidden.
Sample figures only (placeholder device and example serial)."""
import logging

import httpx

from app import proxmox_reason
from test_disk_smart import client, disk_routes


def test_reason_is_the_proxmox_message_when_there_is_one():
    r = httpx.Response(500, json={"data": None, "message": "smartctl exited with code 4"})
    assert proxmox_reason(r) == "smartctl exited with code 4"


def test_reason_falls_back_to_the_http_reason_phrase():
    assert proxmox_reason(httpx.Response(500, text="denied")) == "Internal Server Error"


def test_serial_numbers_in_the_reason_are_hidden():
    r = httpx.Response(500, json={"message": "read failed for serial: EX-0001 on sda"})
    text = proxmox_reason(r)
    assert "EX-0001" not in text and "serial: [hidden]" in text


def test_long_reasons_are_cut_short():
    r = httpx.Response(500, json={"message": "x" * 500})
    assert len(proxmox_reason(r)) == 200


def test_a_failed_smart_read_logs_the_status_and_reason(tmp_path, caplog):
    caplog.set_level(logging.WARNING, logger="homelab-dashboard")
    client(tmp_path, disk_routes(None), status_overrides={"/disks/smart": 500}).get("/api/disks/smart")
    lines = [r.getMessage() for r in caplog.records if "Proxmox answered HTTP 500" in r.getMessage()]
    assert lines and all("/disks/smart" in line and "Internal Server Error" in line for line in lines)
