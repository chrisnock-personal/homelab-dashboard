"""Warning levels on the Settings tab (issue 77): storage, memory, certificate notice and silence lists.
Offline only: sample names and 192.0.2.x addresses."""
import pytest

import certificates as ct
from app import parse_threshold_pct, settings_from_env
from config_fields import check_cert_notice, check_pct, validate
from conftest import pve_settings


def test_defaults_keep_today_behaviour():
    s = settings_from_env({})
    assert (s.storage_warn_pct, s.storage_bad_pct, s.memory_warn_pct) == (90.0, 95.0, 90.0)
    assert (s.cert_changed_notice, s.storage_silent, s.cert_silent) == ("all", frozenset(), frozenset())


def test_env_values_are_read_and_bad_ones_fall_back():
    s = settings_from_env({"STORAGE_WARN_PCT": "80", "STORAGE_BAD_PCT": "70", "MEMORY_WARN_PCT": "abc",
                           "STORAGE_SILENT": "nas-archive, ,nas-old", "CERT_CHANGED_NOTICE": "Unexpected",
                           "CERT_SILENT": "lab-page"})
    assert s.storage_warn_pct == 80.0
    assert s.storage_bad_pct == 95.0  # red not above amber: back to the default
    assert s.memory_warn_pct == 90.0
    assert s.storage_silent == frozenset({"nas-archive", "nas-old"})
    assert s.cert_changed_notice == "unexpected"
    assert s.cert_silent == frozenset({"lab-page"})


@pytest.mark.parametrize("raw, expected", [("0", 90.0), ("101", 90.0), ("-5", 90.0), ("75", 75.0), ("", 90.0)])
def test_percent_range(raw, expected):
    assert parse_threshold_pct(raw, 90.0) == expected


def test_notice_values_are_checked_on_save():
    assert check_cert_notice(" OFF ") == "off"
    with pytest.raises(ValueError):
        check_cert_notice("sometimes")
    with pytest.raises(ValueError):
        check_pct("0")
    assert validate("STORAGE_WARN_PCT", "85") == "85"


def test_storage_amber_must_be_below_red_on_save():
    from config_fields import check_order
    with pytest.raises(ValueError):
        check_order({"STORAGE_WARN_PCT": "96", "STORAGE_BAD_PCT": "95"})


def test_thresholds_endpoint_reflects_settings(client_factory):
    client = client_factory(settings=pve_settings(storage_warn_pct=80.0, storage_silent=frozenset({"nas-archive"}),
                                                  cert_changed_notice="off"))
    body = client.get("/api/thresholds").json()
    assert body["storage_warn_pct"] == 80.0 and body["storage_silent"] == ["nas-archive"]
    assert body["cert_changed_notice"] == "off" and body["cert_silent"] == []


def test_changed_notice_marks_only_a_change_of_authority():
    checker = ct.CertificateChecker.__new__(ct.CertificateChecker)
    checker._seen = {}
    checker._label = ct.CertificateChecker._label
    where = ("192.0.2.5", 443)
    checker._remember(where, {"kind": "self", "fingerprint": "a", "signer": "Lab CA"}, 1000.0)
    renewal = {"kind": "self", "fingerprint": "b", "signer": "Lab CA"}
    checker._remember(where, renewal, 2000.0)
    assert renewal["changed_at"] == 2000.0 and renewal["changed_unexpected"] is False
    other = {"kind": "private", "fingerprint": "c", "signer": "Other CA"}
    checker._remember(where, other, 3000.0)
    assert other["changed_unexpected"] is True
