"""Smart home: reads and controls a Home Assistant home, safely.

The browser never talks to Home Assistant. The address and the token come from
.env (HA_URL, HA_TOKEN) and stay on the server: the token is never sent to the
page, logged, or put in an error message.

Home Assistant tokens are not read-only, so the page can only ask for a fixed
set of actions on the items listed in smarthome.json. It sends the server's own
item id and an action, never an entity id or a service name.

Nothing here contacts a real Home Assistant in the tests: they pass a fake
httpx transport.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlsplit

import httpx

from causes import HOME_ASSISTANT, describe, http_cause, token_refused, unexpected_reply

log = logging.getLogger("homelab-dashboard")

TIMEOUT = 4.0  # seconds, for reading states from Home Assistant
ACTION_TIMEOUT = 10.0  # seconds, for one control: Home Assistant can take longer to finish it
SETTLE_SECONDS = 1.5  # after an action, wait briefly so a late state report is read too
POWER_WAIT_SECONDS = 12.0  # a TV takes several seconds to start and report that it is on
CACHE_SECONDS = 3.0  # brief, so several open browsers share one fetch (and one failure)

ITEM_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
ENTITY_RE = re.compile(r"^[a-z_]+\.[a-z0-9_]+$")

# What each kind of Home Assistant entity may do. Anything else is refused,
# even when the entity is listed in smarthome.json.
ACTIONS: dict[str, frozenset[str]] = {
    "light": frozenset({"on", "off"}),
    "switch": frozenset({"on", "off"}),
    "scene": frozenset({"activate"}),
    "climate": frozenset({"set_mode", "set_temperature"}),
    "media_player": frozenset({"play", "pause", "volume"}),
    "sensor": frozenset(),
    "binary_sensor": frozenset(),
    "alarm_control_panel": frozenset(),
    "weather": frozenset(),
    "person": frozenset(),
}
# The alarm is shown only: there is no arm or disarm action anywhere in the server.
DEFAULT_MODES = ("off", "heat", "cool")
# A media player with "power": true, such as a TV, is an on/off switch and nothing else.
POWER_ACTIONS = frozenset({"on", "off"})
TURN_ON_FEATURE, TURN_OFF_FEATURE = 128, 256  # Home Assistant's MediaPlayerEntityFeature


class SmartHomeError(Exception):
    """A mistake in smarthome.json, with a message that says what to fix."""

    def __init__(self, where: str, problem: str):
        super().__init__(f"{where} {problem}")
        self.where, self.problem = where, problem


class HomeAssistantError(Exception):
    """Home Assistant could not be reached or refused a request. Never holds the token."""

    def __init__(self, kind: str, message: str, status: int = 502):
        super().__init__(message)
        self.kind, self.status = kind, status


def _text(item: dict[str, Any], key: str, where: str, required: bool = True) -> str:
    value = item.get(key)
    if value is None and not required:
        return ""
    if not isinstance(value, str) or not value.strip():
        raise SmartHomeError(where, f'"{key}" must be text')
    return value.strip()


def _entity(item: dict[str, Any], key: str, where: str, required: bool = True) -> Optional[str]:
    value = _text(item, key, where, required) or None
    if value is not None and not ENTITY_RE.match(value):
        raise SmartHomeError(where, f'"{key}" must be one entity id such as light.example_name')
    return value


def _number(item: dict[str, Any], key: str, where: str) -> Optional[float]:
    value = item.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise SmartHomeError(where, f'"{key}" must be a number')
    return float(value)


def _objects(parent: dict[str, Any], key: str, where: str, required: bool = True) -> list[dict[str, Any]]:
    value = parent.get(key)
    if value is None and not required:
        return []
    if not isinstance(value, list) or not all(isinstance(x, dict) for x in value):
        raise SmartHomeError(where, f'"{key}" must be a list of {{ }} objects')
    return value


@dataclass
class Item:
    id: str
    name: str
    room: str
    entity: str
    modes: tuple[str, ...] = DEFAULT_MODES
    minimum: Optional[float] = None
    maximum: Optional[float] = None
    step: Optional[float] = None
    power: bool = False

    @property
    def domain(self) -> str:
        return self.entity.split(".", 1)[0]

    @property
    def actions(self) -> frozenset[str]:
        return POWER_ACTIONS if self.power else ACTIONS.get(self.domain, frozenset())


@dataclass
class Room:
    name: str
    temperature: Optional[str] = None
    humidity: Optional[str] = None


@dataclass
class Reading:
    """One numbered value in the "whole house" column or a summary card."""
    key: str
    name: str
    entity: str
    unit: str = ""
    group: str = ""
    words: dict[str, str] = field(default_factory=dict)


@dataclass
class Home:
    rooms: list[Room] = field(default_factory=list)
    items: list[Item] = field(default_factory=list)
    people: list[Reading] = field(default_factory=list)
    alarm: Optional[Reading] = None
    weather: Optional[Reading] = None
    internet: list[Reading] = field(default_factory=list)
    whole: list[Reading] = field(default_factory=list)
    ha_link: str = ""

    def readings(self) -> list[Reading]:
        out = [*self.people, *self.internet, *self.whole]
        if self.alarm:
            out.append(self.alarm)
        if self.weather:
            out.append(self.weather)
        for room in self.rooms:
            for entity in (room.temperature, room.humidity):
                if entity:
                    out.append(Reading(entity, entity, entity))
        return out

    def item(self, item_id: str) -> Optional[Item]:
        return next((x for x in self.items if x.id == item_id), None)

    def entities(self) -> set[str]:
        return {x.entity for x in self.items} | {r.entity for r in self.readings()}


def _web_link(value: str) -> str:
    try:
        parts = urlsplit(value)
    except ValueError:
        return ""
    return value if parts.scheme in ("http", "https") and parts.hostname and not parts.username else ""


def parse_home(data: Any) -> Home:
    """Checks smarthome.json and returns it, or raises SmartHomeError with one clear message."""
    if not isinstance(data, dict):
        raise SmartHomeError("smarthome.json", "must be one { } object")

    link = data.get("ha_link")
    home = Home(ha_link=_web_link(link) if isinstance(link, str) else "")
    seen_ids, seen_entities = set(), set()

    def reading(raw: dict[str, Any], where: str) -> Reading:
        entity = _entity(raw, "entity", where)
        assert entity
        key = _text(raw, "id", where, False) or entity
        if key in seen_ids:
            raise SmartHomeError(where, f'"{key}" is used twice. Every id must be different')
        seen_ids.add(key)
        if entity in seen_entities:
            raise SmartHomeError(where, f"{entity} is used twice. Each entity appears once")
        seen_entities.add(entity)
        unit = _text(raw, "unit", where, False)
        words_raw = raw.get("words") or {}
        if not isinstance(words_raw, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in words_raw.items()):
            raise SmartHomeError(where, '"words" must be a { } object of state names and what to show')
        return Reading(key, _text(raw, "name", where, False) or entity.split(".", 1)[1].replace("_", " "), entity, unit,
                       _text(raw, "group", where, False), {k.strip(): v.strip() for k, v in words_raw.items()})

    names = set()
    for number, raw in enumerate(_objects(data, "rooms", "the top level", required=False), 1):
        where = f"room {number}"
        name = _text(raw, "name", where)
        if name in names:
            raise SmartHomeError(where, f'"{name}" is used twice')
        names.add(name)
        home.rooms.append(Room(name, _entity(raw, "temperature", where, False), _entity(raw, "humidity", where, False)))
    if not home.rooms:
        raise SmartHomeError("smarthome.json", 'needs at least one room in "rooms"')

    for number, raw in enumerate(_objects(data, "items", "the top level"), 1):
        where = f"item {number}"
        item_id = _text(raw, "id", where)
        if not ITEM_ID_RE.match(item_id):
            raise SmartHomeError(where, f'"{item_id}" is not a valid id: use lowercase letters, digits and -')
        if item_id in seen_ids:
            raise SmartHomeError(where, f'"{item_id}" is used twice')
        seen_ids.add(item_id)
        room = _text(raw, "room", where)
        if room not in names:
            raise SmartHomeError(where, f'"{room}" is not one of the rooms')
        entity = _entity(raw, "entity", where)
        assert entity
        if entity in seen_entities:
            raise SmartHomeError(where, f"{entity} is used twice. Each entity appears once")
        seen_entities.add(entity)
        domain = entity.split(".", 1)[0]
        if domain not in ACTIONS:
            raise SmartHomeError(where, f'"{domain}" entities cannot be shown. Allowed: {", ".join(sorted(ACTIONS))}')
        modes = raw.get("modes", list(DEFAULT_MODES))
        if not isinstance(modes, list) or not all(isinstance(x, str) and x.strip() for x in modes):
            raise SmartHomeError(where, '"modes" must be a list of names such as off, heat, cool (or [] for no mode buttons)')
        low, high, step = _number(raw, "min", where), _number(raw, "max", where), _number(raw, "step", where)
        if step is not None and step <= 0:
            raise SmartHomeError(where, '"step" must be more than 0')
        if low is not None and high is not None and low >= high:
            raise SmartHomeError(where, '"min" must be less than "max"')
        power = raw.get("power", False)
        if not isinstance(power, bool):
            raise SmartHomeError(where, '"power" must be true or false')
        if power and domain != "media_player":
            raise SmartHomeError(where, '"power" is only for media_player entities such as a TV')
        home.items.append(Item(item_id, _text(raw, "name", where), room, entity,
                              tuple(x.strip() for x in modes), low, high, step, power))

    for number, raw in enumerate(_objects(data, "people", "the top level", required=False), 1):
        home.people.append(reading(raw, f"person {number}"))
    for number, raw in enumerate(_objects(data, "whole_house", "the top level", required=False), 1):
        home.whole.append(reading(raw, f"whole house item {number}"))
    for number, raw in enumerate(_objects(data, "internet", "the top level", required=False), 1):
        home.internet.append(reading(raw, f"internet item {number}"))
    if data.get("alarm") is not None:
        if not isinstance(data["alarm"], dict):
            raise SmartHomeError("the top level", '"alarm" must be one { } object')
        home.alarm = reading(data["alarm"], "alarm")
    if data.get("weather") is not None:
        if not isinstance(data["weather"], dict):
            raise SmartHomeError("the top level", '"weather" must be one { } object')
        home.weather = reading(data["weather"], "weather")
    return home


def load_home(path: Path) -> Home:
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        raise SmartHomeError("smarthome.json", "is missing. Copy smarthome.example.json to smarthome.json and edit it")
    except OSError:
        raise SmartHomeError("smarthome.json", "could not be read")
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        line = f" (line {exc.lineno})" if isinstance(exc, json.JSONDecodeError) else ""
        raise SmartHomeError("smarthome.json", f"is not valid JSON{line}")
    return parse_home(data)


class HomeAssistant:
    """Talks to Home Assistant. The token lives in this object and nowhere else."""

    def __init__(self, url: str, token: str, transport: Optional[httpx.AsyncBaseTransport] = None):
        self.url = url.rstrip("/")
        self._token = token
        self._transport = transport

    def _client(self, timeout: float = TIMEOUT) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=self.url,
            headers={"Authorization": f"Bearer {self._token}"},
            timeout=httpx.Timeout(timeout),
            follow_redirects=False,  # a redirect could carry the token to another host
            transport=self._transport,
        )

    async def _send(self, method: str, path: str, timeout: float, data: Optional[dict[str, Any]] = None,
                    params: Optional[dict[str, str]] = None) -> httpx.Response:
        """One request. Every fault that states() and call() share ends here, with its cause and fix."""
        try:
            async with self._client(timeout) as client:
                reply = await client.request(method, path, json=data, params=params)
        except (httpx.HTTPError, httpx.InvalidURL, UnicodeError) as exc:
            log.warning("Home Assistant request failed (%s %s): %s", method, path, describe(exc))
            cause = http_cause(exc, HOME_ASSISTANT)
            if method == "POST" and isinstance(exc, httpx.ReadTimeout):
                raise HomeAssistantError("unreachable", "Home Assistant did not answer in time. The action may still have gone through", 504)
            kind = cause.code if cause.code in ("settings", "reply") else "unreachable"
            raise HomeAssistantError(kind, cause.text, 504 if cause.code == "timeout" else 502)
        if reply.status_code >= 300:
            log.warning("Home Assistant answered HTTP %s (%s %s)", reply.status_code, method, path)
        if reply.status_code == 401:
            raise HomeAssistantError("refused", token_refused(HOME_ASSISTANT).text)
        if reply.status_code == 403:
            raise HomeAssistantError(
                "forbidden", "Home Assistant does not allow this request. It may have blocked this server after failed sign-ins (look in its ip_bans.yaml), or the token's user lacks the permission")
        if 300 <= reply.status_code < 400:
            raise HomeAssistantError("reply", "Home Assistant answered with a redirect, which is not followed. Put the final address in HA_URL")
        return reply

    async def states(self) -> dict[str, dict[str, Any]]:
        reply = await self._send("GET", "/api/states", TIMEOUT)
        if reply.status_code >= 400:
            raise HomeAssistantError("reply", f"Home Assistant reported a fault (HTTP {reply.status_code}). Check HA_URL, then look in the Home Assistant log")
        try:
            data = reply.json()
        except ValueError:
            data = None
        if not isinstance(data, list):
            raise HomeAssistantError("reply", unexpected_reply(HOME_ASSISTANT).text)
        return {entry["entity_id"]: entry for entry in data if isinstance(entry, dict) and isinstance(entry.get("entity_id"), str)}

    async def calendar_list(self) -> list[dict[str, str]]:
        """The calendars Home Assistant has: entity id and the name it shows. Used by Settings (#29)."""
        reply = await self._send("GET", "/api/calendars", TIMEOUT)
        if reply.status_code >= 400:
            raise HomeAssistantError("reply", f"Home Assistant could not list its calendars (HTTP {reply.status_code}). Check HA_URL")
        try:
            data = reply.json()
        except ValueError:
            data = None
        if not isinstance(data, list):
            raise HomeAssistantError("reply", unexpected_reply(HOME_ASSISTANT).text)
        out = []
        for item in data:
            if isinstance(item, dict) and isinstance(item.get("entity_id"), str) and item["entity_id"].startswith("calendar."):
                name = item.get("name") if isinstance(item.get("name"), str) else item["entity_id"]
                out.append({"entity": item["entity_id"], "name": name[:80]})
        return out

    async def calendar_events(self, entity_id: str, start: str, end: str) -> list[dict[str, Any]]:
        """Events of one calendar between two ISO times, as Home Assistant reports them (repeats already expanded)."""
        reply = await self._send("GET", f"/api/calendars/{entity_id}", TIMEOUT, params={"start": start, "end": end})
        if reply.status_code >= 400:
            raise HomeAssistantError("reply", f"Home Assistant could not read the calendar (HTTP {reply.status_code}). Check its entity id in HA_CALENDARS")
        try:
            data = reply.json()
        except ValueError:
            data = None
        if not isinstance(data, list):
            raise HomeAssistantError("reply", unexpected_reply(HOME_ASSISTANT).text)
        return [item for item in data if isinstance(item, dict)]

    async def call(self, domain: str, service: str, data: dict[str, Any]) -> None:
        reply = await self._send("POST", f"/api/services/{domain}/{service}", ACTION_TIMEOUT, data)
        if reply.status_code >= 400:
            raise HomeAssistantError("failed", f"Home Assistant refused the action (HTTP {reply.status_code}). Look in the Home Assistant log")


class StateCache:
    """One short-lived copy of the states, shared by every browser and every request."""

    def __init__(self, client: HomeAssistant, seconds: float = CACHE_SECONDS):
        self.client, self.seconds = client, seconds
        self._data: Optional[dict[str, dict[str, Any]]] = None
        self._at = 0.0
        self._error_at = 0.0
        self._lock: Optional[asyncio.Lock] = None
        self._loop: Any = None
        self.error: Optional[HomeAssistantError] = None

    def _now(self) -> float:
        return asyncio.get_running_loop().time()

    async def get(self, fresh: bool = False) -> dict[str, dict[str, Any]]:
        # A lock per running loop, so tests and a restart never share one.
        loop = asyncio.get_running_loop()
        if self._loop is not loop:
            self._loop, self._lock = loop, asyncio.Lock()
        async with self._lock:
            # A failure is shared for the same few seconds, so five open pages do not
            # queue five slow timeouts one after another.
            if not fresh and self.error is not None and self._now() - self._error_at < self.seconds:
                raise self.error
            if not fresh and self._data is not None and self._now() - self._at < self.seconds:
                return self._data
            try:
                data = await self.client.states()
            except HomeAssistantError as exc:
                self.error, self._error_at = exc, self._now()
                raise
            self.error = None
            self._data, self._at = data, self._now()
            return data


def _state_of(states: dict[str, dict[str, Any]], entity: Optional[str]) -> Optional[dict[str, Any]]:
    return states.get(entity) if entity else None


def _float(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


# A speed test that gets no ping reply still reports a number: a stand-in of many
# minutes (1800000 ms when every try fails). No real ping takes a minute.
MAX_PING_MS = 60_000


def _internet_view(reading: Reading, states: dict[str, dict[str, Any]]) -> dict[str, Any]:
    view = _reading_view(reading, states)
    if view["known"] and view["unit"] == "ms":
        try:
            failed = float(view["state"]) >= MAX_PING_MS
        except ValueError:
            failed = False
        if failed:
            view.update(state=None, known=False, not_measured=True)
    return view


def _reading_view(reading: Reading, states: dict[str, dict[str, Any]]) -> dict[str, Any]:
    entry = _state_of(states, reading.entity) or {}
    state = entry.get("state") if isinstance(entry.get("state"), str) else None
    attrs = entry.get("attributes") if isinstance(entry.get("attributes"), dict) else {}
    view = {
        "key": reading.key,
        "name": reading.name,
        "state": state,
        "unit": reading.unit or (attrs.get("unit_of_measurement") if isinstance(attrs.get("unit_of_measurement"), str) else ""),
        "group": reading.group,
        "words": reading.words,
        "domain": reading.entity.split(".", 1)[0],
        "responding": state != "unavailable",
        "known": state not in (None, "unknown", "unavailable"),
    }
    if state == "unavailable":
        view["state"] = "unavailable"
    for key in ("temperature", "humidity", "pressure"):
        if key in attrs:
            view[key] = attrs[key]
    return view


def _climate_modes(item: Item, attrs: dict[str, Any]) -> list[str]:
    """Only modes that are both allowed in smarthome.json and reported by Home Assistant."""
    reported = attrs.get("hvac_modes")
    if isinstance(reported, list):
        names = {m for m in reported if isinstance(m, str)}
        return [m for m in item.modes if m in names]
    return list(item.modes)


def power_actions(attrs: dict[str, Any]) -> list[str]:
    """Which of on and off Home Assistant can really do. Many TVs need Wake on LAN before "on" works."""
    features = attrs.get("supported_features")
    features = features if isinstance(features, int) and not isinstance(features, bool) else 0
    return [name for name, bit in (("off", TURN_OFF_FEATURE), ("on", TURN_ON_FEATURE)) if features & bit]


def power_is_on(state: Any) -> bool:
    """A TV that is playing, paused or idle is on too."""
    return state not in (None, "off", "standby", "unknown", "unavailable")


def item_view(item: Item, states: dict[str, dict[str, Any]]) -> dict[str, Any]:
    entry = _state_of(states, item.entity) or {}
    state = entry.get("state") if isinstance(entry.get("state"), str) else None
    attrs = entry.get("attributes") if isinstance(entry.get("attributes"), dict) else {}
    view: dict[str, Any] = {
        "id": item.id,
        "name": item.name,
        "room": item.room,
        "type": item.domain,
        "state": state,
        "responding": state not in (None, "unavailable"),
        "known": state not in (None, "unknown", "unavailable"),
        "actions": sorted(item.actions),
    }
    if item.domain == "climate":
        view.update(
            mode=state if state != "unavailable" else None,
            action=attrs.get("hvac_action") if isinstance(attrs.get("hvac_action"), str) else None,
            current=_float(attrs.get("current_temperature")),
            target=_float(attrs.get("temperature")),
            minimum=_float(attrs.get("min_temp")) if _float(attrs.get("min_temp")) is not None else item.minimum,
            maximum=_float(attrs.get("max_temp")) if _float(attrs.get("max_temp")) is not None else item.maximum,
            step=_float(attrs.get("target_temp_step")) or item.step,
            modes=_climate_modes(item, attrs),
        )
    if item.power:
        view.update(power=True, on=power_is_on(state), actions=power_actions(attrs))
    elif item.domain == "media_player":
        volume = _float(attrs.get("volume_level"))
        view.update(volume=None if volume is None else round(volume * 100), playing=state == "playing")
    if item.domain in ("light", "switch"):
        view["on"] = state == "on"
    return view


def home_view(home: Home, states: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Only the fields the page needs, never raw Home Assistant data."""
    return {
        "rooms": [
            {"name": room.name, "temperature": _reading_view(Reading("t", "t", room.temperature), states) if room.temperature else None,
             "humidity": _reading_view(Reading("h", "h", room.humidity), states) if room.humidity else None}
            for room in home.rooms
        ],
        "items": [item_view(item, states) for item in home.items],
        "people": [_reading_view(x, states) for x in home.people],
        "internet": [_internet_view(x, states) for x in home.internet],
        "whole_house": [_reading_view(x, states) for x in home.whole],
        "alarm": _reading_view(home.alarm, states) if home.alarm else None,
        "weather": _reading_view(home.weather, states) if home.weather else None,
        "ha_link": home.ha_link,
    }


def check_action(item: Item, action: Any, value: Any, states: dict[str, dict[str, Any]]) -> tuple[str, dict[str, Any]]:
    """The Home Assistant service and data for one requested action, or a refusal to raise."""
    if not isinstance(action, str) or action not in item.actions:
        raise SmartHomeError(item.id, "cannot do that" if item.actions else "is shown only, it cannot be controlled")
    entry = _state_of(states, item.entity)
    if entry is None or entry.get("state") == "unavailable":
        raise SmartHomeError(item.id, "is not responding. Nothing was sent")
    domain = item.domain
    if item.power:
        attrs = entry.get("attributes") if isinstance(entry.get("attributes"), dict) else {}
        if action not in power_actions(attrs):
            raise SmartHomeError(item.id, f"cannot be switched {action} by Home Assistant yet (see the README)")
    if action in ("on", "off"):
        return f"{domain}.turn_{action}", {"entity_id": item.entity}
    if action == "activate":
        return "scene.turn_on", {"entity_id": item.entity}
    if action == "play":
        return "media_player.media_play", {"entity_id": item.entity}
    if action == "pause":
        return "media_player.media_pause", {"entity_id": item.entity}
    if action == "volume":
        number = _float(value)
        if number is None or number < 0 or number > 100:
            raise SmartHomeError(item.id, "volume must be between 0 and 100")
        return "media_player.volume_set", {"entity_id": item.entity, "volume_level": round(number / 100, 2)}
    if action == "set_mode":
        attrs = entry.get("attributes") if isinstance(entry.get("attributes"), dict) else {}
        modes = _climate_modes(item, attrs)
        if not modes:
            raise SmartHomeError(item.id, "has no mode buttons. Change the temperature instead")
        if value not in modes:
            raise SmartHomeError(item.id, f'mode must be one of {", ".join(modes)}')
        return "climate.set_hvac_mode", {"entity_id": item.entity, "hvac_mode": value}
    if action == "set_temperature":
        entry = _state_of(states, item.entity) or {}
        attrs = entry.get("attributes") if isinstance(entry.get("attributes"), dict) else {}
        low = _float(attrs.get("min_temp")) if _float(attrs.get("min_temp")) is not None else item.minimum
        high = _float(attrs.get("max_temp")) if _float(attrs.get("max_temp")) is not None else item.maximum
        step = _float(attrs.get("target_temp_step")) or item.step
        number = _float(value)
        if number is None:
            raise SmartHomeError(item.id, "the temperature must be a number")
        if low is not None and number < low:
            raise SmartHomeError(item.id, f"the temperature cannot be below {low:g}")
        if high is not None and number > high:
            raise SmartHomeError(item.id, f"the temperature cannot be above {high:g}")
        if step:
            base = low if low is not None else 0.0
            on_step = base + round((number - base) / step) * step
            if abs(on_step - number) > 1e-6:
                raise SmartHomeError(item.id, f"the temperature must go in steps of {step:g}")
        return "climate.set_temperature", {"entity_id": item.entity, "temperature": number}
    raise SmartHomeError(item.id, "cannot do that")
