"""#207: an ntfy topic is refused on save when the alert code would drop it, so a saved value is a used value.
Offline: no server, no real .env."""
import pytest

import config_fields
import ntfy


@pytest.mark.parametrize("text", ["homelab alerts", "homelab/alerts", "a.b", "x" * 65, "héllo"])
def test_a_topic_the_alert_code_drops_is_refused(text):
    assert ntfy.TOPIC_RE.match(text) is None
    with pytest.raises(ValueError, match="letters, digits"):
        config_fields.validate("NTFY_TOPIC", text)


@pytest.mark.parametrize("text", ["homelab-alerts", "Alerts_01", "a", "x" * 64])
def test_an_accepted_topic_is_kept_by_the_alert_code(text):
    saved = config_fields.validate("NTFY_TOPIC", text)
    assert saved == text
    notifier = ntfy.from_env({"NTFY_URL": "http://192.0.2.10:8080", "NTFY_TOPIC": saved})
    assert notifier.topic == saved


def test_empty_topic_turns_ntfy_off_without_error():
    assert config_fields.validate("NTFY_TOPIC", "") == ""
    assert config_fields.validate("NTFY_TOPIC", "   ") == ""
