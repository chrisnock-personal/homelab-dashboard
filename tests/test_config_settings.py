"""Settings tab, non-secret items: checks, admin only, save and reset-to-.env, values applied at once.
Offline only: example addresses (192.0.2.x), temporary files, no real .env or config.db."""
import pytest
from fastapi.testclient import TestClient

import config_fields
import config_store
from app import create_app
from conftest import SITE, PODMAN_OK, admin_client, fake_ssh, healthy_routes, make_pve_transport, pve_settings


def app_for(tmp_path, settings=None, db=None):
    return create_app(settings or pve_settings(), ssh_runner=fake_ssh({"deploy@192.0.2.10": PODMAN_OK}),
                      pve_transport=make_pve_transport(healthy_routes()),
                      bookmarks_file=tmp_path / "b.json", people_file=tmp_path / "p.json",
                      chores_file=tmp_path / "c.json", events_file=tmp_path / "e.json",
                      smarthome_file=tmp_path / "s.json")


def test_checks_accept_good_values_and_refuse_bad_ones():
    ok = config_fields.validate
    assert ok("PVE_HOST", "https://pve.example.com:8006/") == "https://pve.example.com:8006"
    assert ok("PVE_HOST", "") == ""
    assert ok("PVE_VERIFY_SSL", "TRUE") == "true"
    assert ok("PODMAN_HOSTS", "host-a:deploy@192.0.2.10, host-b:deploy@192.0.2.11") == "host-a:deploy@192.0.2.10,host-b:deploy@192.0.2.11"
    assert ok("BACKUP_WARN_DAYS", "2.5") == "2.5"
    assert ok("CLEANUP_OLD_DAYS", "30") == "30"
    assert ok("PVE_TOKEN_ID", "dashboard@pve!readonly") == "dashboard@pve!readonly"
    bad = {
        "PVE_HOST": "http://pve.example.com:8006", "PVE_NODE": "pve node", "PVE_TOKEN_ID": "not-a-token",
        "PODMAN_HOSTS": "host-a-without-target", "BACKUP_WARN_DAYS": "lots", "CLEANUP_OLD_DAYS": "0",
        "CLEANUP_PRUNE_NOTE": "one\ntwo", "CLEANUP_KEEP": "bad name!", "LIBVIRT_HOST": "no-user-here",
        "PVE_CA_FILE": "relative/path.pem", "BACKUP_SKIP_VMS": "101,abc", "ALLOWED_HOSTS": "bad_host!",
        "HA_URL": "ftp://192.0.2.30", "CERT_WARN_DAYS": "999999",
    }
    for key, value in bad.items():
        with pytest.raises(ValueError):
            config_fields.validate(key, value)


def test_pihole_address_with_user_name_or_password_is_refused():
    assert config_fields.validate("PIHOLE_HOSTS", "pi-a|https://192.0.2.60") == "pi-a|https://192.0.2.60"
    for bad in ("pi-a|http://user:pass-example@192.0.2.60", "pi-a|https://user@192.0.2.60"):
        with pytest.raises(ValueError) as exc:
            config_fields.validate("PIHOLE_HOSTS", bad)
        assert "pass-example" not in str(exc.value)


def test_secrets_are_not_settable_here():
    with pytest.raises(KeyError):
        config_fields.validate("PVE_TOKEN_SECRET", "x")
    with pytest.raises(KeyError):
        config_fields.validate("HA_TOKEN", "x")


def test_order_rules():
    config_fields.check_order({"BACKUP_WARN_DAYS": "2", "BACKUP_BAD_DAYS": "7", "CERT_WARN_DAYS": "30", "CERT_BAD_DAYS": "7"})
    with pytest.raises(ValueError):
        config_fields.check_order({"BACKUP_WARN_DAYS": "8", "BACKUP_BAD_DAYS": "7"})
    with pytest.raises(ValueError):
        config_fields.check_order({"CERT_WARN_DAYS": "3", "CERT_BAD_DAYS": "7"})


def test_listing_is_admin_only_and_shows_no_secrets(tmp_path):
    app = app_for(tmp_path)
    anonymous = TestClient(app, base_url=SITE)
    assert anonymous.get("/api/config/settings").status_code == 401
    body = admin_client(tmp_path / "p.json", app).get("/api/config/settings").json()
    keys = {item["key"] for item in body["items"]}
    assert keys == {field.key for field in config_fields.FIELDS}
    assert not keys & {"PVE_TOKEN_SECRET", "HA_TOKEN"}
    assert body["store_ok"] is True


def test_save_is_validated_stored_applied_and_logged(tmp_path, monkeypatch):
    db = tmp_path / "config.db"
    monkeypatch.setenv("CONFIG_DB", str(db))
    app = app_for(tmp_path)
    client = admin_client(tmp_path / "p.json", app)

    refused = client.put("/api/config/settings/CLEANUP_OLD_DAYS", json={"value": "0"})
    assert refused.status_code == 400 and "1 to 3650" in refused.json()["detail"]
    assert client.put("/api/config/settings/PVE_TOKEN_SECRET", json={"value": "x"}).status_code == 404
    assert client.put("/api/config/settings/CLEANUP_OLD_DAYS", json={"value": 5}).status_code == 400

    saved = client.put("/api/config/settings/CLEANUP_OLD_DAYS", json={"value": "45"})
    assert saved.status_code == 200
    assert saved.json()["item"]["value"] == "45" and saved.json()["item"]["source"] == "changed here"

    store = config_store.ConfigStore(db)
    history = store._db.execute("SELECT old_value, new_value, changed_by FROM history WHERE key='CLEANUP_OLD_DAYS'").fetchall()
    assert history and history[-1][1] == "45" and history[-1][2] == "Owner"
    store.close()


def test_order_rule_refuses_a_save_that_breaks_it(tmp_path):
    app = app_for(tmp_path)
    client = admin_client(tmp_path / "p.json", app)
    # The red default is 7 days, so amber at 9 days is refused even though nothing is stored yet.
    refused = client.put("/api/config/settings/BACKUP_WARN_DAYS", json={"value": "9"})
    assert refused.status_code == 400 and "Amber must be less than red" in refused.json()["detail"]
    assert client.put("/api/config/settings/BACKUP_WARN_DAYS", json={"value": "3"}).status_code == 200


def test_reset_brings_back_the_env_value(tmp_path):
    app = app_for(tmp_path, pve_settings(cleanup_days=30))
    client = admin_client(tmp_path / "p.json", app)
    client.put("/api/config/settings/CLEANUP_OLD_DAYS", json={"value": "45"})
    reset = client.delete("/api/config/settings/CLEANUP_OLD_DAYS")
    assert reset.status_code == 200
    assert reset.json()["item"]["source"] in (".env", "not set")


def test_restart_flag_marks_the_settings_that_need_one(tmp_path):
    app = app_for(tmp_path)
    client = admin_client(tmp_path / "p.json", app)
    items = {item["key"]: item for item in client.get("/api/config/settings").json()["items"]}
    assert items["HA_URL"]["restart"] is True and items["ALLOWED_HOSTS"]["restart"] is True
    assert items["CLEANUP_OLD_DAYS"]["restart"] is False


def test_without_a_database_saving_is_refused_and_listing_says_why(tmp_path, monkeypatch):
    monkeypatch.setenv("CONFIG_DB", str(tmp_path))  # a folder, not a file: the database cannot open
    app = app_for(tmp_path)
    client = admin_client(tmp_path / "p.json", app)
    listing = client.get("/api/config/settings").json()
    assert listing["store_ok"] is False and listing["error"] == config_store.PUBLIC_ERROR
    assert client.put("/api/config/settings/PVE_NODE", json={"value": "pve"}).status_code == 503


def test_plan_speeds_are_optional_numbers_in_mbit_per_second():
    ok = config_fields.validate
    assert ok("SPEED_PLAN_DOWN_MBPS", "") == ""
    assert ok("SPEED_PLAN_DOWN_MBPS", "100") == "100"
    assert ok("SPEED_PLAN_UP_MBPS", "20.5") == "20.5"
    for bad in ("fast", "0", "-5", "1000000"):
        with pytest.raises(ValueError):
            ok("SPEED_PLAN_UP_MBPS", bad)


def test_speedtest_route_sends_the_plan_speeds_or_none(tmp_path):
    from app import _plan_speed
    assert _plan_speed("100") == 100.0 and _plan_speed("") is None and _plan_speed("abc") is None and _plan_speed("-1") is None


def test_every_setting_on_the_page_can_be_saved():
    """A field missing from STORED_KEYS shows on the Settings tab but answers 500 on save."""
    assert [f.key for f in config_fields.FIELDS if f.key not in config_store.STORED_KEYS] == []
    assert len(config_store.STORED_KEYS) == len(set(config_store.STORED_KEYS))


@pytest.mark.parametrize("key,bad", [
    ("PODMAN_HOSTS", "web:u@192.0.2.1,web:u@192.0.2.2"),
    ("PIHOLE_HOSTS", "dns|https://192.0.2.3,dns|https://192.0.2.4"),
    ("PVE_EXTRA_HOSTS", "two|https://192.0.2.30:8006|pve-b|dashboard@pve!read,two|https://192.0.2.31:8006|pve-c|dashboard@pve!read"),
    ("VM_MEMORY_HOSTS", "100:a,100:b"),
    ("LINUX_VM_LINKS", "pi=a,pi=b"),
    ("LINUX_WAKE_MACS", "pi=00:00:5E:00:53:01,pi=00:00:5E:00:53:02"),
])
def test_a_repeated_name_in_a_host_list_is_refused(key, bad):
    # #306: the app used one of the two entries and ignored the other, with no message.
    with pytest.raises(ValueError, match="listed twice"):
        config_fields.validate(key, bad)


def test_an_exact_repeat_of_a_host_entry_is_refused():
    with pytest.raises(ValueError, match="listed twice"):
        config_fields.validate("PIHOLE_HOSTS", "dns|https://192.0.2.3,dns|https://192.0.2.3")
    with pytest.raises(ValueError, match="listed twice"):
        config_fields.validate("PODMAN_HOSTS", "web:u@192.0.2.1,web:u@192.0.2.1")


@pytest.mark.parametrize("key,bad", [
    ("HA_URL", "http://nas:abc"),
    ("PLEX_URL", "nas:99999"),
    ("PVE_HOST", "https://192.0.2.9:abc"),
    ("PVE_HOST", "https://192.0.2.9:0"),
    ("PIHOLE_HOSTS", "dns|https://"),
    ("PIHOLE_HOSTS", "dns|https://192.0.2.3:99999"),
    ("PVE_EXTRA_HOSTS", "lab-b|https://192.0.2.30:abc|pve-b|dashboard@pve!read"),
    ("PVE_EXTRA_HOSTS", "lab-b|https://|pve-b|dashboard@pve!read"),
])
def test_an_address_with_a_bad_port_or_no_host_is_refused(key, bad):
    # #305: the page said "saved" and the card failed later.
    with pytest.raises(ValueError):
        config_fields.validate(key, bad)


def test_good_ports_and_no_port_are_still_accepted():
    assert config_fields.validate("HA_URL", "http://192.0.2.30:8123") == "http://192.0.2.30:8123"
    assert config_fields.validate("PLEX_URL", "192.0.2.40") == "http://192.0.2.40"
    assert config_fields.validate("PVE_HOST", "https://pve.example.com:8006") == "https://pve.example.com:8006"
    assert config_fields.validate("PIHOLE_HOSTS", "dns|https://192.0.2.3") == "dns|https://192.0.2.3"
