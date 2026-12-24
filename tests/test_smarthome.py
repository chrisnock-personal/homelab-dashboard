"""Smart home tests. Every run uses a fake Home Assistant: no network, no real device, no real token."""
import json
import logging

import httpx
import pytest
from fastapi.testclient import TestClient

from app import Settings, create_app
from smarthome import SmartHomeError, parse_home
from conftest import sign_in_admin

SITE = "http://192.0.2.80"
TOKEN = "test-token-not-real-0123456789"

CONFIG = {
    "ha_link": "http://192.0.2.30:8123",
    "rooms": [
        {"name": "Lounge", "temperature": "sensor.example_lounge_temperature", "humidity": "sensor.example_lounge_humidity"},
        {"name": "Hallway"},
    ],
    "items": [
        {"id": "lounge-lamp", "name": "Lamp", "room": "Lounge", "entity": "light.example_lounge_lamp"},
        {"id": "hall-lights", "name": "Lights", "room": "Hallway", "entity": "light.example_hall_lights"},
        {"id": "hall-scene", "name": "Bright", "room": "Hallway", "entity": "scene.example_hall_bright"},
        {"id": "hall-heat", "name": "Heating", "room": "Hallway", "entity": "climate.example_hall", "min": 10, "max": 25, "step": 0.5},
        {"id": "lounge-speaker", "name": "Speaker", "room": "Lounge", "entity": "media_player.example_lounge"},
        {"id": "office-screen", "name": "Screen", "room": "Hallway", "entity": "switch.example_office_screen"},
    ],
    "people": [{"id": "alex", "name": "Alex", "entity": "person.example_alex"}],
    "alarm": {"id": "alarm", "name": "Alarm", "entity": "alarm_control_panel.example_home"},
    "weather": {"id": "weather", "name": "Outside", "entity": "weather.example_home"},
    "internet": [{"id": "download", "name": "Download", "entity": "sensor.example_speed", "unit": "Mbit/s"}],
    "whole_house": [
        {"id": "power", "name": "Using now", "entity": "sensor.example_power", "unit": "W"},
        {"id": "updates", "name": "Updates", "entity": "sensor.example_updates"},
    ],
}

STATES = [
    {"entity_id": "light.example_lounge_lamp", "state": "on", "attributes": {"friendly_name": "Secret Lamp"}},
    {"entity_id": "light.example_hall_lights", "state": "unavailable", "attributes": {}},
    {"entity_id": "scene.example_hall_bright", "state": "2026-12-20T10:00:00", "attributes": {}},
    {"entity_id": "climate.example_hall", "state": "heat",
     "attributes": {"current_temperature": 19.2, "temperature": 19.5, "min_temp": 10, "max_temp": 25, "target_temp_step": 0.5, "hvac_modes": ["off", "heat", "cool"]}},
    {"entity_id": "media_player.example_lounge", "state": "playing", "attributes": {"volume_level": 0.18, "media_title": "Secret Song"}},
    {"entity_id": "switch.example_office_screen", "state": "unknown", "attributes": {}},
    {"entity_id": "person.example_alex", "state": "home", "attributes": {}},
    {"entity_id": "alarm_control_panel.example_home", "state": "disarmed", "attributes": {}},
    {"entity_id": "weather.example_home", "state": "cloudy", "attributes": {"temperature": 5.7, "humidity": 91}},
    {"entity_id": "sensor.example_lounge_temperature", "state": "15.0", "attributes": {"unit_of_measurement": "°C"}},
    {"entity_id": "sensor.example_lounge_humidity", "state": "55", "attributes": {"unit_of_measurement": "%"}},
    {"entity_id": "sensor.example_speed", "state": "99.2", "attributes": {"unit_of_measurement": "Mbit/s"}},
    {"entity_id": "sensor.example_power", "state": "0", "attributes": {"unit_of_measurement": "W"}},
    {"entity_id": "sensor.example_updates", "state": "unknown", "attributes": {}},
]


class FakeHomeAssistant:
    """A fake Home Assistant on an httpx transport. Records every request it gets."""

    def __init__(self, states=None):
        self.states = states if states is not None else STATES
        self.requests = []
        self.calls = []  # (domain, service, data)
        self.timeouts = []  # the timeout dict of every request
        self.after_call = None  # called after a service call, to report a late state
        self.status = 200
        self.redirect = False
        self.raise_error = None
        self.token_seen = set()

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append((request.method, request.url.path))
        self.timeouts.append(request.extensions.get("timeout"))
        self.token_seen.add(request.headers.get("Authorization", ""))
        if self.raise_error:
            raise self.raise_error
        if self.redirect:
            return httpx.Response(302, headers={"Location": "http://192.0.2.99:8123/api/states"})
        if self.status != 200:
            return httpx.Response(self.status)
        if request.method == "GET" and request.url.path == "/api/states":
            return httpx.Response(200, json=self.states)
        if request.method == "POST" and request.url.path.startswith("/api/services/"):
            call = (*request.url.path.split("/")[3:5], json.loads(request.content or b"{}"))
            self.calls.append(call)
            if self.after_call:
                self.after_call(*call)
            return httpx.Response(200, json=[])
        return httpx.Response(404)

    def transport(self):
        return httpx.MockTransport(self.handler)


@pytest.fixture
def ha():
    return FakeHomeAssistant()


@pytest.fixture
def home_file(tmp_path):
    path = tmp_path / "smarthome.json"
    path.write_text(json.dumps(CONFIG), encoding="utf-8")
    return path


def make_client(ha, home_file, **overrides):
    settings = Settings(ha_url="http://192.0.2.30:8123", ha_token=TOKEN, **overrides)
    return sign_in_admin(TestClient(create_app(settings, smarthome_file=home_file, ha_transport=ha.transport()), base_url=SITE))


@pytest.fixture
def client(ha, home_file):
    return make_client(ha, home_file)


@pytest.fixture(autouse=True)
def no_settle(monkeypatch):
    """The 1.5 s wait for a late state is real for people, not for tests."""
    monkeypatch.setattr("app.SETTLE_SECONDS", 0)


def item(body, item_id):
    return next(x for x in body["home"]["items"] if x["id"] == item_id)


@pytest.mark.parametrize("state, shown", [
    ("1800000", None), ("600012.5", None), ("60000", None),  # every try, one try, the limit
    ("43", "43"), ("950.2", "950.2"), ("fast", "fast"),
])
def test_a_ping_nobody_answered_is_not_measured(ha, home_file, state, shown):
    config = json.loads(home_file.read_text(encoding="utf-8"))
    config["internet"].append({"id": "ping", "name": "Ping", "entity": "sensor.example_ping"})
    home_file.write_text(json.dumps(config), encoding="utf-8")
    ha.states = [*STATES, {"entity_id": "sensor.example_ping", "state": state, "attributes": {"unit_of_measurement": "ms"}}]
    download, ping = make_client(ha, home_file).get("/api/smarthome").json()["home"]["internet"]
    assert download["state"] == "99.2" and download["known"] is True
    assert ping["state"] == shown and ping["known"] is (shown is not None)
    assert ping.get("not_measured", False) is (shown is None)


def test_a_large_number_that_is_not_a_ping_stays(ha, home_file):
    ha.states = [{**x, "state": "1800000"} if x["entity_id"] in ("sensor.example_speed", "sensor.example_power") else x for x in STATES]
    home = make_client(ha, home_file).get("/api/smarthome").json()["home"]
    assert home["internet"][0]["state"] == "1800000" and home["whole_house"][0]["state"] == "1800000"


def test_not_configured_hides_the_tab(tmp_path):
    client = sign_in_admin(TestClient(create_app(Settings(), smarthome_file=tmp_path / "none.json"), base_url=SITE))
    assert client.get("/api/smarthome").json() == {"configured": False}


def test_view_has_only_the_fields_the_page_needs(client):
    body = client.get("/api/smarthome").json()
    assert body["configured"] is True and body["error"] is None
    lamp = item(body, "lounge-lamp")
    assert lamp["state"] == "on" and lamp["on"] is True and lamp["actions"] == ["off", "on"]
    assert "friendly_name" not in json.dumps(body) and "Secret" not in json.dumps(body)
    speaker = item(body, "lounge-speaker")
    assert speaker["volume"] == 18 and speaker["playing"] is True and "Secret Song" not in json.dumps(body)
    heat = item(body, "hall-heat")
    assert heat["current"] == 19.2 and heat["target"] == 19.5 and heat["step"] == 0.5 and heat["modes"] == ["off", "heat", "cool"]
    assert item(body, "hall-lights")["responding"] is False  # unavailable
    assert item(body, "office-screen")["known"] is False  # unknown
    assert body["home"]["alarm"]["state"] == "disarmed"
    assert body["home"]["weather"]["temperature"] == 5.7
    assert body["home"]["rooms"][0]["temperature"]["state"] == "15.0"


def test_token_is_never_in_responses_or_logs(client, ha, caplog):
    with caplog.at_level(logging.DEBUG):
        body = client.get("/api/smarthome").text
        client.post("/api/smarthome/lounge-lamp", json={"action": "on"})
    assert TOKEN not in body and TOKEN not in caplog.text
    # It is sent to Home Assistant, and only there.
    assert ha.token_seen == {f"Bearer {TOKEN}"}


def test_light_action_calls_only_that_entity(client, ha):
    reply = client.post("/api/smarthome/lounge-lamp", json={"action": "on"})
    assert reply.status_code == 200
    assert ha.calls == [("light", "turn_on", {"entity_id": "light.example_lounge_lamp"})]
    assert [path for method, path in ha.requests if method == "GET"] == ["/api/states", "/api/states"]


def test_scene_climate_media_and_switch(client, ha):
    assert client.post("/api/smarthome/hall-scene", json={"action": "activate"}).status_code == 200
    assert client.post("/api/smarthome/hall-heat", json={"action": "set_mode", "value": "cool"}).status_code == 200
    assert client.post("/api/smarthome/hall-heat", json={"action": "set_temperature", "value": 21.5}).status_code == 200
    assert client.post("/api/smarthome/lounge-speaker", json={"action": "volume", "value": 35}).status_code == 200
    assert client.post("/api/smarthome/office-screen", json={"action": "off"}).status_code == 200
    assert ha.calls == [
        ("scene", "turn_on", {"entity_id": "scene.example_hall_bright"}),
        ("climate", "set_hvac_mode", {"entity_id": "climate.example_hall", "hvac_mode": "cool"}),
        ("climate", "set_temperature", {"entity_id": "climate.example_hall", "temperature": 21.5}),
        ("media_player", "volume_set", {"entity_id": "media_player.example_lounge", "volume_level": 0.35}),
        ("switch", "turn_off", {"entity_id": "switch.example_office_screen"}),
    ]


@pytest.mark.parametrize("item_id,body", [
    ("not-listed", {"action": "on"}),
    ("hall-scene", {"action": "on"}),               # wrong action for the type
    ("hall-heat", {"action": "set_mode", "value": "dry"}),   # mode not allowed
    ("hall-heat", {"action": "set_temperature", "value": 30}),  # above max
    ("hall-heat", {"action": "set_temperature", "value": 9}),   # below min
    ("hall-heat", {"action": "set_temperature", "value": 21.3}),  # not on the 0.5 step
    ("hall-heat", {"action": "set_temperature", "value": "hot"}),
    ("lounge-speaker", {"action": "volume", "value": 101}),
    ("lounge-speaker", {"action": "volume", "value": -1}),
    ("lounge-lamp", {"action": "arm"}),
    ("lounge-lamp", {}),
])
def test_refused_actions(client, ha, item_id, body):
    reply = client.post(f"/api/smarthome/{item_id}", json=body)
    assert reply.status_code in (400, 404), reply.text
    assert ha.calls == []


def test_alarm_is_shown_only(home_file, ha):
    data = json.loads(home_file.read_text())
    data["items"].append({"id": "alarm-control", "name": "Alarm", "room": "Hallway", "entity": "alarm_control_panel.example_other"})
    home_file.write_text(json.dumps(data))
    client = make_client(ha, home_file)
    assert client.get("/api/smarthome").status_code == 200
    reply = client.post("/api/smarthome/alarm-control", json={"action": "disarm"})
    assert reply.status_code == 400 and "shown only" in reply.json()["detail"]
    assert ha.calls == []


def test_other_origin_is_refused(client, ha):
    reply = client.post("/api/smarthome/lounge-lamp", json={"action": "on"}, headers={"Origin": "http://192.0.2.99"})
    assert reply.status_code == 403
    assert ha.calls == [] and ha.requests == []


def test_other_site_header_is_refused(client, ha):
    reply = client.post("/api/smarthome/lounge-lamp", json={"action": "on"}, headers={"Sec-Fetch-Site": "cross-site"})
    assert reply.status_code == 403 and ha.calls == []


def test_refused_token(ha, home_file):
    ha.status = 401
    body = make_client(ha, home_file).get("/api/smarthome").json()
    assert body["configured"] is True and body["error"]["kind"] == "refused"
    assert TOKEN not in json.dumps(body)


def test_unreachable(ha, home_file):
    ha.raise_error = httpx.ConnectError("no route")
    body = make_client(ha, home_file).get("/api/smarthome").json()
    assert body["error"]["kind"] == "unreachable"
    reply = make_client(ha, home_file).post("/api/smarthome/lounge-lamp", json={"action": "on"})
    assert reply.status_code == 502


def test_timeout(ha, home_file):
    ha.raise_error = httpx.ReadTimeout("slow")
    body = make_client(ha, home_file).get("/api/smarthome").json()
    assert body["error"]["kind"] == "unreachable"


def test_redirect_is_not_followed(ha, home_file):
    ha.redirect = True
    body = make_client(ha, home_file).get("/api/smarthome").json()
    assert body["error"]["kind"] == "reply"
    assert [path for method, path in ha.requests] == ["/api/states"]  # nothing went to the new host


def test_bad_config_says_what_to_fix(ha, home_file):
    data = json.loads(home_file.read_text())
    data["items"][0]["entity"] = "not an entity"
    home_file.write_text(json.dumps(data))
    body = make_client(ha, home_file).get("/api/smarthome").json()
    assert body["error"]["kind"] == "config" and "entity" in body["error"]["message"]
    assert ha.requests == []


def test_missing_config_file(ha, tmp_path):
    body = make_client(ha, tmp_path / "none.json").get("/api/smarthome").json()
    assert body["error"]["kind"] == "config" and "missing" in body["error"]["message"]


def test_one_fetch_for_several_pages(client, ha):
    for _ in range(3):
        client.get("/api/smarthome")
    assert [path for method, path in ha.requests] == ["/api/states"]


def test_action_failure_is_a_clear_message(client, ha):
    ha.status = 500
    reply = client.post("/api/smarthome/lounge-lamp", json={"action": "on"})
    assert reply.status_code == 502
    assert "Home Assistant" in reply.json()["detail"] and TOKEN not in reply.text


def test_scene_that_was_never_used_can_be_activated(ha, home_file):
    # Home Assistant says "unknown" for a scene until its first use: that is not a fault.
    ha.states = [dict(x, attributes=dict(x.get("attributes") or {})) for x in STATES]
    next(x for x in ha.states if x["entity_id"] == "scene.example_hall_bright")["state"] = "unknown"
    client = make_client(ha, home_file)
    view = item(client.get("/api/smarthome").json(), "hall-scene")
    assert view["responding"] is True and view["known"] is False
    assert client.post("/api/smarthome/hall-scene", json={"action": "activate"}).status_code == 200
    assert ha.calls == [("scene", "turn_on", {"entity_id": "scene.example_hall_bright"})]


def test_unavailable_or_missing_item_refuses_actions(ha, home_file):
    data = json.loads(home_file.read_text())
    data["items"].append({"id": "missing-lamp", "name": "Missing", "room": "Hallway", "entity": "light.example_missing"})
    home_file.write_text(json.dumps(data))
    client = make_client(ha, home_file)
    for item_id in ("hall-lights", "missing-lamp"):  # unavailable, then not reported at all
        reply = client.post(f"/api/smarthome/{item_id}", json={"action": "off"})
        assert reply.status_code == 400, reply.text
        assert "not responding" in reply.json()["detail"]
    assert ha.calls == []


def test_climate_offers_only_configured_and_reported_modes(ha, home_file):
    ha.states = [dict(x, attributes=dict(x.get("attributes") or {})) for x in STATES]
    next(x for x in ha.states if x["entity_id"] == "climate.example_hall")["attributes"]["hvac_modes"] = [
        "off", "heat", "cool", "dry", "fan_only"]
    data = json.loads(home_file.read_text())
    data["items"][3]["modes"] = ["off", "heat"]
    home_file.write_text(json.dumps(data))
    client = make_client(ha, home_file)
    assert item(client.get("/api/smarthome").json(), "hall-heat")["modes"] == ["off", "heat"]

    data["items"][3]["modes"] = []  # target only, no mode buttons
    home_file.write_text(json.dumps(data))
    client = make_client(ha, home_file)
    assert item(client.get("/api/smarthome").json(), "hall-heat")["modes"] == []
    reply = client.post("/api/smarthome/hall-heat", json={"action": "set_mode", "value": "heat"})
    assert reply.status_code == 400 and "no mode buttons" in reply.json()["detail"]
    assert ha.calls == []


def test_room_humidity_is_in_the_view(client):
    room = client.get("/api/smarthome").json()["home"]["rooms"][0]
    assert room["humidity"]["state"] == "55" and room["humidity"]["unit"] == "%"


def test_listed_sensor_is_shown_read_only(ha, home_file):
    data = json.loads(home_file.read_text())
    data["items"].append({"id": "hall-motion", "name": "Motion", "room": "Hallway", "entity": "binary_sensor.example_motion"})
    home_file.write_text(json.dumps(data))
    ha.states = [*STATES, {"entity_id": "binary_sensor.example_motion", "state": "off", "attributes": {}}]
    client = make_client(ha, home_file)
    view = item(client.get("/api/smarthome").json(), "hall-motion")
    assert view["state"] == "off" and view["actions"] == []
    reply = client.post("/api/smarthome/hall-motion", json={"action": "on"})
    assert reply.status_code == 400 and "shown only" in reply.json()["detail"]


def test_a_bad_ha_url_is_a_settings_mistake(ha, home_file):
    settings = Settings(ha_url="http://192.0.2.30:notaport", ha_token=TOKEN)
    client = sign_in_admin(TestClient(create_app(settings, smarthome_file=home_file, ha_transport=ha.transport()), base_url=SITE))
    body = client.get("/api/smarthome").json()
    assert body["error"]["kind"] == "settings" and "HA_URL" in body["error"]["message"]
    assert TOKEN not in json.dumps(body)


def test_a_failure_is_shared_for_a_few_seconds(ha, home_file):
    ha.raise_error = httpx.ConnectError("no route")
    client = make_client(ha, home_file)
    for _ in range(5):
        assert client.get("/api/smarthome").json()["error"]["kind"] == "unreachable"
    assert [path for method, path in ha.requests] == ["/api/states"]


def test_controls_get_a_longer_timeout(ha, home_file):
    client = make_client(ha, home_file)
    client.get("/api/smarthome")
    client.post("/api/smarthome/lounge-lamp", json={"action": "on"})
    reads = {method: timeout["read"] for (method, _), timeout in zip(ha.requests, ha.timeouts)}
    assert reads["GET"] == 4.0 and reads["POST"] == 10.0


def test_a_control_timeout_says_it_may_have_happened(ha, home_file):
    client = make_client(ha, home_file)
    client.get("/api/smarthome")  # a known state, so the action itself times out
    ha.raise_error = httpx.ReadTimeout("slow")
    reply = client.post("/api/smarthome/lounge-lamp", json={"action": "on"})
    assert reply.status_code == 504
    assert "may still have gone through" in reply.json()["detail"]


def test_late_state_is_read_again(client, ha):
    def report_late(*_):
        next(x for x in ha.states if x["entity_id"] == "light.example_lounge_lamp")["state"] = "off"
    ha.after_call = report_late
    reply = client.post("/api/smarthome/lounge-lamp", json={"action": "on"})
    assert reply.json()["item"]["on"] is False
    assert [method for method, _ in ha.requests] == ["GET", "POST", "GET"]


def tv_client(ha, home_file, state, features):
    data = json.loads(home_file.read_text())
    data["items"].append({"id": "tv", "name": "TV", "room": "Lounge", "entity": "media_player.example_tv", "power": True})
    home_file.write_text(json.dumps(data))
    ha.states = [*STATES, {"entity_id": "media_player.example_tv", "state": state, "attributes": {"supported_features": features}}]
    return make_client(ha, home_file)


def test_tv_switches_on_and_off_and_nothing_else(ha, home_file):
    client = tv_client(ha, home_file, "idle", 128 | 256 | 4 | 1)

    def obey(domain, service, data):
        ha.states[-1]["state"] = service.removeprefix("turn_")
    ha.after_call = obey
    view = item(client.get("/api/smarthome").json(), "tv")
    assert view["power"] is True and view["on"] is True and view["actions"] == ["off", "on"] and "volume" not in view
    assert client.post("/api/smarthome/tv", json={"action": "off"}).json()["item"]["on"] is False
    assert client.post("/api/smarthome/tv", json={"action": "on"}).json()["item"]["on"] is True
    for action in ("play", "pause", "volume"):
        assert client.post("/api/smarthome/tv", json={"action": action, "value": 10}).status_code == 400
    assert ha.calls == [("media_player", f"turn_{x}", {"entity_id": "media_player.example_tv"}) for x in ("off", "on")]


def test_tv_without_wake_on_lan_cannot_be_switched_on(ha, home_file):
    client = tv_client(ha, home_file, "off", 256)
    assert item(client.get("/api/smarthome").json(), "tv")["actions"] == ["off"]
    reply = client.post("/api/smarthome/tv", json={"action": "on"})
    assert reply.status_code == 400 and "cannot be switched on" in reply.json()["detail"]
    assert ha.calls == []


def test_a_slow_tv_is_waited_for(ha, home_file):
    client = tv_client(ha, home_file, "off", 128 | 256)
    handler, reads = ha.handler, []

    def slow(request):
        if request.method == "GET" and ha.calls:
            reads.append(1)
            if len(reads) == 3:
                ha.states[-1]["state"] = "on"
        return handler(request)
    ha.handler = slow
    client = make_client(ha, home_file)
    reply = client.post("/api/smarthome/tv", json={"action": "on"}).json()
    assert reply["item"]["on"] is True and len(reads) == 3


def test_a_tv_that_never_reports_back_says_so(ha, home_file, monkeypatch):
    monkeypatch.setattr("app.POWER_WAIT_SECONDS", 0)
    reply = tv_client(ha, home_file, "off", 128 | 256).post("/api/smarthome/tv", json={"action": "on"})
    assert reply.status_code == 200 and "not reported" in reply.json()["message"] and reply.json()["item"]["on"] is False


def test_speaker_without_power_cannot_be_switched_off(client, ha):
    assert client.post("/api/smarthome/lounge-speaker", json={"action": "off"}).status_code == 400
    assert ha.calls == []


@pytest.mark.parametrize("entity,power", [("light.example_x", True), ("media_player.example_x", "yes")])
def test_power_is_checked(entity, power):
    with pytest.raises(SmartHomeError, match="power"):
        parse_home({"rooms": [{"name": "A"}], "items": [{"id": "x", "name": "X", "room": "A", "entity": entity, "power": power}]})


def test_config_rules():
    good = {"rooms": [{"name": "Lounge"}], "items": []}
    assert parse_home(good).rooms[0].name == "Lounge"
    for change, words in [
        ({"rooms": []}, "room"),
        ({"items": [{"id": "x y", "name": "X", "room": "Lounge", "entity": "light.a"}]}, "id"),
        ({"items": [{"id": "x", "name": "X", "room": "Nowhere", "entity": "light.a"}]}, "rooms"),
        ({"items": [{"id": "x", "name": "X", "room": "Lounge", "entity": "camera.a"}]}, "cannot be shown"),
    ]:
        data = {**good, **change}
        with pytest.raises(SmartHomeError) as caught:
            parse_home(data)
        assert words in str(caught.value)
