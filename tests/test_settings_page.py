"""The Settings tab is split into pages: every setting and token keeps a place. A static check of the page."""
import re
from pathlib import Path

import config_fields
import secrets_store

PAGE = (Path(__file__).resolve().parent.parent / "static" / "index.html").read_text(encoding="utf-8")
KEYS = PAGE.split("const PAGE_KEYS = {", 1)[1].split("};", 1)[0]
SERVICES = PAGE.split("const SERVICES = [", 1)[1].split("\n];", 1)[0]


def test_every_setting_has_one_place():
    placed = re.findall(r'"([A-Z][A-Z_]+)"', KEYS) + [
        key for group in re.findall(r"keys: \[([^\]]*)\]", SERVICES) for key in re.findall(r'"(\w+)"', group)]
    assert sorted(placed) == sorted(field.key for field in config_fields.FIELDS)


def test_every_token_is_in_its_service_or_on_the_proxmox_page():
    cards = set(re.findall(r'secret: "(\w+)"', SERVICES)) - {"PIHOLE"}
    assert cards | {"PVE_TOKEN_SECRET", "DASHBOARD_READ_TOKEN"} == set(secrets_store.SECRET_KEYS)
    assert 'k === "PVE_TOKEN_SECRET" || k.startsWith("PVE_TOKEN_SECRET:")' in PAGE
    assert 'tokens(k => k === "DASHBOARD_READ_TOKEN")' in PAGE  # the read-only token sits on Access and names


def test_every_service_says_what_it_drives():
    assert len(re.findall(r'drives: "', SERVICES)) == len(re.findall(r'id: "', SERVICES))


def test_token_prefix_matches_the_server():
    assert secrets_store.PIHOLE_KEY_PREFIX.startswith("PIHOLE")
