"""Encryption at rest for secrets.db. Offline, temporary files, made-up tokens, 192.0.2.x addresses."""
import base64
import sqlite3
import stat

import pytest

import secrets_store
from tools import make_secrets_key

SAMPLE = "sample-token-0192-0000-0000-000000000001"
SAMPLE_NEW = "sample-token-0192-0000-0000-000000000002"


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    monkeypatch.delenv("SECRETS_KEY_FILE", raising=False)
    monkeypatch.delenv("CREDENTIALS_DIRECTORY", raising=False)


def make_key(tmp_path, monkeypatch, name="secrets.key"):
    path = tmp_path / name
    assert make_secrets_key.main([str(path)]) == 0
    monkeypatch.setenv("SECRETS_KEY_FILE", str(path))
    return path


def raw_rows(path):
    db = sqlite3.connect(path)
    rows = db.execute("SELECT key, value, encrypted FROM secrets ORDER BY key").fetchall()
    db.close()
    return rows


def test_key_tool_is_private_and_never_overwrites(tmp_path, monkeypatch):
    path = make_key(tmp_path, monkeypatch)
    before = path.read_bytes()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert len(base64.b64decode(before.strip())) == 32
    assert make_secrets_key.main([str(path)]) == 1 and path.read_bytes() == before


def test_no_key_keeps_working_unencrypted(tmp_path):
    store = secrets_store.SecretStore(tmp_path / "s.db")
    store.set("HA_TOKEN", SAMPLE, changed_by="Owner")
    assert not store.encrypted and store.value("HA_TOKEN") == SAMPLE
    store.close()


def test_saved_and_older_tokens_are_encrypted_and_leave_no_plain_text(tmp_path, monkeypatch):
    path = tmp_path / "s.db"
    store = secrets_store.SecretStore(path)
    store.set("HA_TOKEN", SAMPLE, changed_by="Owner", address="http://192.0.2.5:8123")
    store.close()
    make_key(tmp_path, monkeypatch)
    for _ in range(2):  # a second start changes nothing
        store = secrets_store.SecretStore(path)
        assert store.value("HA_TOKEN") == SAMPLE
        assert store.bound_address("HA_TOKEN") == "http://192.0.2.5:8123"
        store.set("PLEX_TOKEN", SAMPLE_NEW, changed_by="Owner")
        store.close()
    data = path.read_bytes()
    assert SAMPLE.encode() not in data and SAMPLE_NEW.encode() not in data
    assert [row[2] for row in raw_rows(path)] == [1, 1]


@pytest.mark.parametrize("case", ["no key", "wrong key", "missing file", "junk file", "swapped rows"])
def test_unusable_key_refuses_and_changes_nothing(tmp_path, monkeypatch, case):
    path = tmp_path / "s.db"
    make_key(tmp_path, monkeypatch)
    store = secrets_store.SecretStore(path)
    store.set("HA_TOKEN", SAMPLE, changed_by="Owner")
    store.set("PLEX_TOKEN", SAMPLE_NEW, changed_by="Owner")
    store.close()
    if case == "no key":
        monkeypatch.delenv("SECRETS_KEY_FILE")
    elif case == "wrong key":
        make_key(tmp_path, monkeypatch, "other.key")
    elif case == "missing file":
        monkeypatch.setenv("SECRETS_KEY_FILE", str(tmp_path / "gone.key"))
    elif case == "junk file":
        (tmp_path / "secrets.key").write_text("not a key")
    else:
        db = sqlite3.connect(path)
        values = dict(db.execute("SELECT key, value FROM secrets"))
        db.execute("UPDATE secrets SET value = ? WHERE key = 'HA_TOKEN'", (values["PLEX_TOKEN"],))
        db.commit()
        db.close()
    before = raw_rows(path)
    with pytest.raises(secrets_store.SecretStoreError) as error:
        secrets_store.SecretStore(path)
    assert SAMPLE not in str(error.value)
    assert raw_rows(path) == before


def test_systemd_credential_folder_is_used(tmp_path, monkeypatch):
    make_key(tmp_path, monkeypatch)
    monkeypatch.delenv("SECRETS_KEY_FILE")
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(tmp_path))
    store = secrets_store.SecretStore(tmp_path / "s.db")
    assert store.encrypted
    store.close()


ENV_FILE = {"PVE_HOST": "https://192.0.2.20:8006", "PVE_TOKEN_SECRET": SAMPLE,
            "PLEX_URL": "http://192.0.2.21:32400", "PLEX_TOKEN": SAMPLE_NEW,
            "PIHOLE_HOSTS": "ns1|http://192.0.2.22", "PIHOLE_TOKEN_NS1": "sample-pihole-password"}


def test_env_tokens_are_imported_once_and_stay_removed(tmp_path, monkeypatch):
    path = tmp_path / "s.db"
    make_key(tmp_path, monkeypatch)
    env = dict(ENV_FILE)
    assert secrets_store.apply_secrets(env, path, ENV_FILE) == ""
    assert env["PVE_TOKEN_SECRET"] == SAMPLE
    store = secrets_store.SecretStore(path)
    assert store.value("PLEX_TOKEN") == SAMPLE_NEW
    assert store.bound_address("PIHOLE_TOKEN:ns1") == "http://192.0.2.22"
    assert store.status()["PVE_TOKEN_SECRET"]["updated_by"] == secrets_store.IMPORTED_BY
    store.delete("PLEX_TOKEN", changed_by="Owner")
    store.close()
    secrets_store.apply_secrets(dict(ENV_FILE), path, ENV_FILE)
    store = secrets_store.SecretStore(path)
    assert store.value("PLEX_TOKEN") == ""
    store.close()


def test_env_token_is_not_imported_for_another_address(tmp_path, monkeypatch):
    make_key(tmp_path, monkeypatch)
    moved = dict(ENV_FILE, PVE_HOST="https://192.0.2.99:8006", PLEX_URL="http://192.0.2.98:32400")
    secrets_store.apply_secrets(moved, tmp_path / "s.db", ENV_FILE)
    store = secrets_store.SecretStore(tmp_path / "s.db")
    assert store.value("PVE_TOKEN_SECRET") == "" and store.value("PLEX_TOKEN") == ""
    assert moved["PVE_TOKEN_SECRET"] == ""
    store.close()


def test_no_import_without_a_key(tmp_path):
    secrets_store.apply_secrets(dict(ENV_FILE), tmp_path / "s.db", ENV_FILE)
    store = secrets_store.SecretStore(tmp_path / "s.db")
    assert store.status() == {}
    store.close()


def test_settings_api_reports_state_and_never_returns_a_value(tmp_path, monkeypatch):
    from conftest import admin_client
    from test_secrets import app_for

    make_key(tmp_path, monkeypatch)
    store = secrets_store.SecretStore(tmp_path / "secrets.db")
    store.set("HA_TOKEN", SAMPLE, changed_by="Owner")
    store.close()
    reply = admin_client(tmp_path / "p.json", app_for(tmp_path)).get("/api/config/secrets")
    assert reply.json()["encrypted"] is True and reply.json()["store_ok"] is True
    assert SAMPLE not in reply.text

    monkeypatch.delenv("SECRETS_KEY_FILE")
    (tmp_path / "p.json").unlink()  # a fresh admin for the second start
    reply = admin_client(tmp_path / "p.json", app_for(tmp_path)).get("/api/config/secrets")
    assert reply.json()["store_ok"] is False and "no secrets key is set" in reply.json()["error"]
    assert SAMPLE not in reply.text
