#!/usr/bin/env python3
"""The report the homelab dashboard reads from a standalone Linux machine (homelab-dashboard #113).

Install as /usr/local/bin/lab-report (root, mode 0755). It is the forced command of the dashboard's
low-rights user: it ignores SSH_ORIGINAL_COMMAND and reads no input. It only reads; it prints one JSON
object. A section that fails or times out is null, not an error for the whole report.
Standard library only, so it runs on a stock Ubuntu, Fedora, Debian or Raspberry Pi OS install.
"""
import glob
import json
import os
import re
import subprocess
import sys
import time

UPDATES_FILE = "/var/lib/labmon/updates.json"
DF_EXCLUDE = ("tmpfs", "devtmpfs", "squashfs", "overlay", "efivarfs")


def read_text(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return None


def os_release(text=None):
    """ID and VERSION_ID from /etc/os-release, or None for each."""
    text = read_text("/etc/os-release") if text is None else text
    values = {}
    for line in (text or "").splitlines():
        key, sep, value = line.partition("=")
        if sep and key in ("ID", "VERSION_ID"):
            values[key] = value.strip().strip('"')
    return {"id": values.get("ID"), "version": values.get("VERSION_ID")}


def uptime_s(text=None):
    text = read_text("/proc/uptime") if text is None else text
    try:
        return int(float(text.split()[0]))
    except (AttributeError, IndexError, ValueError):
        return None


def cpu_sample(text=None):
    """(total, idle) jiffies from the first line of /proc/stat; idle includes iowait."""
    text = read_text("/proc/stat") if text is None else text
    try:
        fields = [int(x) for x in text.splitlines()[0].split()[1:]]
        idle = fields[3] + (fields[4] if len(fields) > 4 else 0)
        return sum(fields), idle
    except (AttributeError, IndexError, ValueError):
        return None


def cpu_pct(first, second):
    if not first or not second:
        return None
    total, idle = second[0] - first[0], second[1] - first[1]
    if total <= 0:
        return None
    return round(100.0 * (1 - idle / total), 1)


def meminfo(text=None):
    text = read_text("/proc/meminfo") if text is None else text
    values = {}
    for line in (text or "").splitlines():
        m = re.match(r"(MemTotal|MemAvailable):\s+(\d+)\s+kB", line)
        if m:
            values[m.group(1)] = int(m.group(2))
    return values.get("MemTotal"), values.get("MemAvailable")


def parse_df(output):
    """Rows of `df -lPk`: filesystem, 1024-blocks, used, available, capacity, mount (mount may have spaces)."""
    disks = []
    for line in (output or "").splitlines()[1:]:
        parts = line.split(None, 5)
        if len(parts) == 6 and parts[1].isdigit() and parts[2].isdigit():
            disks.append({"mount": parts[5], "size_kb": int(parts[1]), "used_kb": int(parts[2])})
    return disks


def disks():
    cmd = ["df", "-lPk"] + [x for name in DF_EXCLUDE for x in ("-x", name)]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=3, check=True).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    return parse_df(out)


def temperature():
    """The highest reading in Celsius, from thermal zones and hwmon. Values outside 1-130 are dropped."""
    paths = glob.glob("/sys/class/thermal/thermal_zone*/temp") + glob.glob("/sys/class/hwmon/hwmon*/temp*_input")
    readings = []
    for path in paths:
        raw = read_text(path)
        try:
            c = int(raw.strip()) / 1000.0
        except (AttributeError, ValueError):
            continue
        if 1 <= c <= 130:
            readings.append(round(c, 1))
    return max(readings) if readings else None


def failed_units():
    try:
        out = subprocess.run(["systemctl", "list-units", "--state=failed", "--plain", "--no-legend"],
                             capture_output=True, text=True, timeout=3)
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0:
        return None
    return [line.split()[0] for line in out.stdout.splitlines() if line.strip()][:50]


def updates():
    """The collector's file (tools/labmon_collect.py). Missing or unreadable: null."""
    text = read_text(UPDATES_FILE)
    if text is None:
        return None
    try:
        data = json.loads(text)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def reboot_required(os_id):
    """True, False or None (not known). Fedora asks dnf; Pi OS has no marker file that is verified to exist."""
    if os_id == "fedora":
        try:
            out = subprocess.run(["dnf", "needs-restarting", "-r"], capture_output=True, text=True, timeout=10)
        except (OSError, subprocess.SubprocessError):
            return None
        text = (out.stdout + out.stderr).lower()
        if out.returncode == 0:
            return False
        if out.returncode == 1 and "reboot" in text:
            return True
        return None
    present = os.path.exists("/var/run/reboot-required") or os.path.exists("/run/reboot-required")
    if os_id == "raspbian":
        return True if present else None  # absence is not verified on Pi OS
    return present


def report():
    first = cpu_sample()
    time.sleep(1)
    second = cpu_sample()
    total, avail = meminfo()
    osr = os_release()
    return {
        "v": 1,
        "os": osr,
        "uptime_s": uptime_s(),
        "cpu_pct": cpu_pct(first, second),
        "mem_total_kb": total,
        "mem_avail_kb": avail,
        "disks": disks(),
        "temp_c": temperature(),
        "failed_units": failed_units(),
        "updates": updates(),
        "reboot_required": reboot_required(osr["id"]),
    }


def main():
    # Input is ignored: the forced command runs this and nothing else.
    sys.stdout.write(json.dumps(report(), separators=(",", ":")) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
