"""Backup and certificate day settings: a saved value is the value the dashboard uses.
Offline: no server, no real .env."""
import pytest

import app as app_module
import config_fields


@pytest.mark.parametrize("key", ["BACKUP_WARN_DAYS", "BACKUP_BAD_DAYS", "CERT_WARN_DAYS", "CERT_BAD_DAYS"])
@pytest.mark.parametrize("text", ["0", "0.0", "-1", "-0.5"])
def test_zero_and_below_are_refused(key, text):
    with pytest.raises(ValueError, match="above 0"):
        config_fields.validate(key, text)


@pytest.mark.parametrize("text", ["0.5", "1", "10", "3650"])
def test_an_accepted_value_is_the_value_used(text):
    saved = config_fields.validate("BACKUP_BAD_DAYS", text)
    assert float(saved) == float(text)
    # Both parsers keep a value that is accepted, rather than falling back to the defaults.
    assert app_module.parse_backup_days("0.5", saved) == (0.5, float(saved))
    assert app_module.parse_cert_days(saved, "0.5") == (float(saved), 0.5)


def test_a_saved_zero_no_longer_reaches_the_parsers():
    with pytest.raises(ValueError):
        config_fields.validate("BACKUP_WARN_DAYS", "0")
    assert app_module.parse_backup_days("0", "20") == (2.0, 7.0)  # what a stored 0 used to produce


@pytest.mark.parametrize("key", ["BACKUP_WARN_DAYS", "BACKUP_BAD_DAYS", "CERT_WARN_DAYS", "CERT_BAD_DAYS"])
@pytest.mark.parametrize("text", ["nan", "NaN", "inf", "-inf", "Infinity"])
def test_a_non_finite_day_is_refused(key, text):
    with pytest.raises(ValueError, match="Use a number of days"):
        config_fields.validate(key, text)
