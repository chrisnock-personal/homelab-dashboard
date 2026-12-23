"""Wake-on-LAN for the Linux machines (#168).

LINUX_WAKE_MACS: name=MAC, comma separated. The name must be a machine in LINUX_MACHINES.
The server sends one magic packet (6 bytes of FF, then the MAC repeated 16 times) as a UDP
broadcast. A sent packet is not proof that the machine woke up; the card says "sent" only.
"""

from __future__ import annotations

import re
import socket
from typing import Callable, Optional

import linux_machines

BROADCAST = ("255.255.255.255", 9)
MAC_RE = re.compile(r"^[0-9A-Fa-f]{2}([:-])[0-9A-Fa-f]{2}(\1[0-9A-Fa-f]{2}){4}$")

Sender = Callable[[bytes, tuple[str, int]], None]


def parse_mac(text: str) -> Optional[bytes]:
    """'00:11:22:33:44:55' or '00-11-22-33-44-55' to 6 bytes. None if it is not a MAC address."""
    text = (text or "").strip()
    if not MAC_RE.match(text):
        return None
    return bytes.fromhex(re.sub(r"[:-]", "", text))


def parse_wake_macs(text: str, machine_names: set[str]) -> tuple[dict[str, bytes], list[str]]:
    """Returns the valid name to MAC pairs and a plain message per bad entry."""
    macs, problems = {}, []
    for part in (text or "").split(","):
        part = part.strip()
        if not part:
            continue
        name, sep, mac_text = part.partition("=")
        name, mac_text = name.strip(), mac_text.strip()
        if not sep or not linux_machines.NAME_RE.match(name):
            problems.append(f"'{part}' is not name=MAC (for example lab-box-02=00:00:5E:00:53:01)")
            continue
        if name not in machine_names:
            problems.append(f"'{name}' is not one of the Linux machines")
            continue
        mac = parse_mac(mac_text)
        if mac is None:
            problems.append(f"'{mac_text}' is not a MAC address (six pairs, for example 00:00:5E:00:53:01)")
            continue
        if name in macs:
            problems.append(f"'{name}' is listed twice; the second entry is not used")
            continue
        macs[name] = mac
    return macs, problems


def magic_packet(mac: bytes) -> bytes:
    if len(mac) != 6:
        raise ValueError("a MAC address is six bytes")
    return b"\xff" * 6 + mac * 16


def udp_sender(packet: bytes, address: tuple[str, int]) -> None:
    """The real sender: one UDP broadcast. Used only when the owner presses Wake."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.sendto(packet, address)


def send_wake(mac: bytes, sender: Optional[Sender] = None) -> None:
    (sender or udp_sender)(magic_packet(mac), BROADCAST)
