"""Down-service alerts through ntfy.

The server posts to the ntfy topic in NTFY_URL/NTFY_TOPIC, with the optional
access token NTFY_TOKEN, all from .env. The browser never sees them. A failed
send is logged and never stops the status checks.

Only two kinds of message are sent: a service going down (two failed checks in
a row), and the same service answering again. Nothing is sent every check.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Optional

import httpx

log = logging.getLogger("homelab-dashboard")

TIMEOUT = 4.0  # seconds, for one send
TOPIC_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


class Notifier:
    def __init__(self, server: str, topic: str, token: str = "", transport: Optional[httpx.AsyncBaseTransport] = None):
        self.server = server.rstrip("/")
        self.topic = topic
        self.token = token
        self.transport = transport

    @property
    def configured(self) -> bool:
        return bool(self.server and self.topic)

    def url(self) -> str:
        return f"{self.server}/{self.topic}"

    async def send(self, title: str, message: str, priority: str = "default", tags: str = "") -> bool:
        """Post one message. Returns False and logs when it cannot be sent. Never raises."""
        ok, _reason = await self.deliver(title, message, priority, tags)
        return ok

    async def deliver(self, title: str, message: str, priority: str = "default", tags: str = "") -> tuple[bool, str]:
        """Post one message. Returns (sent, reason): the reason is short words for the alert history when not sent."""
        if not self.configured:
            return False, "Alerts are not set up"
        headers = {"Title": title, "Priority": priority}
        if tags:
            headers["Tags"] = tags
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        try:
            async with httpx.AsyncClient(timeout=TIMEOUT, transport=self.transport) as client:
                resp = await client.post(self.url(), content=message.encode("utf-8"), headers=headers)
        except httpx.HTTPError:
            log.warning("ntfy alert could not be sent: the server did not answer")
            return False, "ntfy did not answer in time"
        if resp.status_code >= 300:
            log.warning("ntfy alert was refused (HTTP %s)", resp.status_code)
            return False, f"ntfy refused the message (HTTP {resp.status_code})"
        return True, ""

    async def alert(self, name: str, state: str) -> tuple[bool, str]:
        """The down or recovered message for one service, with the send result."""
        if state == "down":
            return await self.deliver(f"{name} is not answering", f"{name} stopped answering two checks in a row.",
                                      priority="high", tags="warning")
        return await self.deliver(f"{name} is answering again", f"{name} answers again.",
                                  priority="default", tags="white_check_mark")

    async def down(self, name: str) -> bool:
        return await self.send(f"{name} is not answering", f"{name} stopped answering two checks in a row.",
                               priority="high", tags="warning")

    async def recovered(self, name: str) -> bool:
        return await self.send(f"{name} is answering again", f"{name} answers again.",
                               priority="default", tags="white_check_mark")

    async def test(self) -> dict[str, Any]:
        ok = await self.send("Test from the homelab dashboard", "If you can read this, down-service alerts work.",
                             priority="low", tags="test_tube")
        return {"ok": ok}


def from_env(env: dict[str, str], transport: Optional[httpx.AsyncBaseTransport] = None) -> Notifier:
    topic = (env.get("NTFY_TOPIC") or "").strip()
    if topic and not TOPIC_RE.match(topic):
        log.warning("NTFY_TOPIC is not a valid topic name; ntfy alerts are off")
        topic = ""
    return Notifier((env.get("NTFY_URL") or "").strip(), topic, (env.get("NTFY_TOKEN") or "").strip(), transport)
