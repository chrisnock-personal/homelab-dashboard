#!/usr/bin/env python3
"""Pending package updates for the homelab dashboard (homelab-dashboard #113), run hourly as the `labmon` user.

It only reads the package lists already on disk (apt simulation, or dnf check-upgrade) and writes
/var/lib/labmon/updates.json atomically. It never refreshes the lists and needs no root. The dashboard's
lab-report reads that file, so the SSH answer stays fast.
Standard library only.
"""
import json
import os
import re
import subprocess
import sys
import tempfile
import time

OUT = os.environ.get("LABMON_OUT", "/var/lib/labmon/updates.json")
APT_LISTS = "/var/lib/apt/lists"
SECURITY_RE = re.compile(r"-security|Debian-Security")


def dnf_cache():
    """libdnf5's user cache: under XDG_CACHE_HOME when the unit sets it (the labmon service does), else ~/.cache."""
    base = os.environ.get("XDG_CACHE_HOME") or os.path.join(os.path.expanduser("~"), ".cache")
    return os.path.join(base, "libdnf5")


def newest_mtime(path):
    newest = None
    try:
        for entry in os.scandir(path):
            try:
                m = entry.stat(follow_symlinks=False).st_mtime
            except OSError:
                continue
            newest = m if newest is None or m > newest else newest
    except OSError:
        return None
    return newest


def parse_apt_simulation(output):
    """(count, security) from `apt-get -s upgrade`: one `Inst` line per package that would be upgraded."""
    count = security = 0
    for line in output.splitlines():
        if line.startswith("Inst "):
            count += 1
            if SECURITY_RE.search(line):
                security += 1
    return count, security


def parse_dnf_list(output):
    """Package lines of `dnf check-upgrade`: the list ends where the Obsoleting section starts."""
    skip = ("Last metadata", "Upgrading", "Security:")
    count = 0
    for line in output.splitlines():
        if line.startswith("Obsoleting"):
            break
        if line.strip() and not line.startswith(skip):
            count += 1
    return count


def reboot_status():
    """True, False or None. Fedora: dnf needs-restarting (hourly here, so the SSH call stays fast).
    Debian family: the marker file. Raspberry Pi OS (also ID=debian on 64-bit): absence is not verified, so None."""
    if os.path.exists("/usr/bin/dnf") or os.path.exists("/usr/bin/dnf5"):
        try:
            out = subprocess.run(["dnf", "needs-restarting", "-r"], capture_output=True, text=True, timeout=60)
        except (OSError, subprocess.SubprocessError):
            return None
        if out.returncode == 0:
            return False
        if out.returncode == 1:
            return True
        return None
    if os.path.exists("/var/run/reboot-required") or os.path.exists("/run/reboot-required"):
        return True
    if os.path.exists("/etc/rpi-issue"):
        return None
    return False


def apt_status():
    env = dict(os.environ, LC_ALL="C")
    try:
        out = subprocess.run(["apt-get", "-s", "-q", "--with-new-pkgs", "upgrade"], capture_output=True,
                             text=True, timeout=120, env=env)
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0:
        return None
    count, security = parse_apt_simulation(out.stdout)
    return {"count": count, "security": security, "lists_at": newest_mtime(APT_LISTS)}


def dnf_status():
    def check(extra):
        try:
            out = subprocess.run(["dnf", "-q", "check-upgrade", "--cacheonly", *extra], capture_output=True, text=True, timeout=300)
        except (OSError, subprocess.SubprocessError):
            return None
        if out.returncode == 0:
            return 0
        if out.returncode == 100:
            return parse_dnf_list(out.stdout)
        return None  # any other code: unknown, not zero
    count = check([])
    security = check(["--security"])  # check() adds --cacheonly: it never reaches the network or refreshes lists
    return {"count": count, "security": security, "lists_at": newest_mtime(dnf_cache())}


def collect():
    # The reboot check runs first: on Fedora, `dnf needs-restarting` fills the user cache that check-upgrade reads.
    reboot = reboot_status()
    status = None
    if os.path.exists("/usr/bin/apt-get"):
        status = apt_status()
    elif os.path.exists("/usr/bin/dnf") or os.path.exists("/usr/bin/dnf5"):
        status = dnf_status()
    if status is None:
        status = {"count": None, "security": None, "lists_at": None}
    status["reboot_required"] = reboot
    status["checked_at"] = int(time.time())
    return status


def write_atomic(path, data):
    folder = os.path.dirname(path) or "."
    os.makedirs(folder, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=folder, prefix=".updates-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f)
            f.write("\n")
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def main():
    write_atomic(OUT, collect())
    return 0


if __name__ == "__main__":
    sys.exit(main())
