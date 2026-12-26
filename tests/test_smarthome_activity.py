"""Smart home actions in the action log (#22). Fake Home Assistant only, no real device."""
import json

from fastapi.testclient import TestClient

from activity_log import UNKNOWN, ActionLog
from app import Settings, create_app
from conftest import sign_in_admin
from test_smarthome import CONFIG, SITE, TOKEN, FakeHomeAssistant


def make_client(tmp_path, ha, activity_file):
    settings = Settings(ha_url="http://192.0.2.30:8123", ha_token=TOKEN)
    home = tmp_path / "smarthome.json"
    home.write_text(json.dumps(CONFIG), encoding="utf-8")
    app = create_app(settings, smarthome_file=home, ha_transport=ha.transport(), activity_file=activity_file)
    return sign_in_admin(TestClient(app, base_url=SITE))


def logged(client):
    return client.get("/api/activity").json()["items"]


def test_a_done_action_is_logged_with_its_target_and_result(tmp_path, monkeypatch):
    monkeypatch.setattr("app.SETTLE_SECONDS", 0)
    activity_file = tmp_path / "activity.jsonl"
    client = make_client(tmp_path, FakeHomeAssistant(), activity_file)
    assert client.post("/api/smarthome/lounge-lamp", json={"action": "on"}).status_code == 200
    [row] = logged(client)
    assert row["target"] == "Smart home Lamp" and row["action"] == "on"
    assert row["ok"] is True and row["result"] == "Done"


def test_a_refused_action_is_logged_as_failed_and_the_value_is_not_written(tmp_path, monkeypatch):
    monkeypatch.setattr("app.SETTLE_SECONDS", 0)
    activity_file = tmp_path / "activity.jsonl"
    client = make_client(tmp_path, FakeHomeAssistant(), activity_file)
    reply = client.post("/api/smarthome/lounge-lamp", json={"action": "set_mode", "value": "SECRET-VALUE-123"})
    assert reply.status_code == 400
    [row] = logged(client)
    assert row["ok"] is False and row["result"].startswith("Failed")
    assert "SECRET-VALUE-123" not in activity_file.read_text(encoding="utf-8") and TOKEN not in activity_file.read_text(encoding="utf-8")


def test_a_home_assistant_error_is_logged_as_failed(tmp_path, monkeypatch):
    monkeypatch.setattr("app.SETTLE_SECONDS", 0)
    ha = FakeHomeAssistant()
    ha.status = 500
    client = make_client(tmp_path, ha, tmp_path / "activity.jsonl")
    assert client.post("/api/smarthome/lounge-lamp", json={"action": "on"}).status_code == 502
    [row] = logged(client)
    assert row["ok"] is False and row["result"].startswith("Failed")


def test_a_restart_in_the_middle_of_an_action_leaves_it_unknown_not_done(tmp_path, monkeypatch):
    monkeypatch.setattr("app.SETTLE_SECONDS", 0)
    activity_file = tmp_path / "activity.jsonl"
    # The action wrote its start, then the server stopped before the call ended: no result line.
    ActionLog(activity_file).begin("Alex", "Smart home Lamp", "on")
    client = make_client(tmp_path, FakeHomeAssistant(), activity_file)  # the restarted server
    [row] = logged(client)
    assert row["ok"] is None and row["result"] == UNKNOWN
    assert row["target"] == "Smart home Lamp"
    # A new action after the restart is logged on its own, with its own result.
    assert client.post("/api/smarthome/lounge-lamp", json={"action": "on"}).status_code == 200
    rows = logged(client)
    assert len(rows) == 2
    assert {(r["ok"], r["result"]) for r in rows} == {(None, UNKNOWN), (True, "Done")}
