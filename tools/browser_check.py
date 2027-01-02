"""Opens the page in headless Chromium with sample data and checks it. Writes screenshots to docs/screenshots/.

Usage (from the repo root):  python3 tools/browser_check.py [overview backups ...]   (no names: everything)
Needs: pip install -r requirements-dev.txt && python3 -m playwright install chromium
"""
import datetime
import json
import os
from urllib.parse import parse_qs
import pathlib
import copy
import re
import socket
import sys
import tempfile
import threading
import time
import functools
import http.server
from urllib.parse import urlparse

import httpx
import uvicorn
from playwright.sync_api import sync_playwright

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import sample_data as S  # noqa: E402

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from app import Settings, create_app  # noqa: E402
from alert_history import AlertHistory  # noqa: E402
from changes import ChangeStore  # noqa: E402
from bookmarks import StatusChecker, load_bookmarks, status_key  # noqa: E402
from people import PeopleStore  # noqa: E402


def sample_bookmarks():
    """The example file, plus the status and icons that a running server would add."""
    data = load_bookmarks(ROOT / "bookmarks.example.json")
    items = {item["name"]: item for item in [*(link for g in data["groups"] for link in g["links"]), *data["services"]]}
    for item in items.values():
        item["status"] = "online"
    items["Example downloads"]["status"] = items["Example models"]["status"] = "down"
    items["Example router"]["status"] = "unchecked"
    colour, white, blue, full = S.ICONS
    items["Example home hub"]["icon"] = colour
    items["Example player"]["icon"] = full
    items["Example books"].update(icon=blue, icon_dark=white, backing="dark")
    items["Example hypervisor"]["icon"] = white
    return data


BOOKMARKS = sample_bookmarks()
SHOTS = ROOT / "docs" / "screenshots"
results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    print(("PASS " if ok else "FAIL ") + name + (f" ({detail})" if detail else ""))


def serve_static():
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(ROOT / "static"))
    handler.log_message = lambda *a, **k: None
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}/index.html"


def wake_checks(browser, url):
    """Wake-on-LAN (#168): admin only, on an unreachable card with a MAC set. Confirm first, then one POST.
    The browser never sends a packet; the route is answered by the mock. Sample data only (192.0.2.x, example MAC)."""
    now = int(time.time())
    figs = {"cpu_pct": 12.5, "mem_pct": 62.0, "disk_pct": 38, "temp_c": 51.0, "uptime_s": 90061, "failed": 0, "updates": 3, "security": 0, "lists_stale": False, "os": "debian 12"}
    machines = [
        {"name": "pi-01", "status": "up", "reasons": [], "figures": figs, "at": now - 60, "stale": False, "error": None},
        {"name": "old-box", "status": "unreachable", "reasons": [], "figures": None, "at": now - 7200, "stale": True, "error": "not answering"},
        {"name": "spare-01", "status": "unreachable", "reasons": [], "figures": None, "at": now - 7200, "stale": True, "error": "not answering"},
    ]
    admin = {"setup_needed": False, "person": {"id": "p1", "name": "Owner", "admin": True}}
    member = {"setup_needed": False, "person": {"id": "p2", "name": "Guest", "admin": False}}
    linux = {"machines": machines, "problems": [], "wakeable": ["old-box"]}
    ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
    actions = []
    install_routes(page, overrides={"/api/linux-machines": linux, "/api/session": admin}, actions=actions)
    page.goto(url + "#infrastructure")
    page.wait_for_selector("#linux:visible")
    if not page.is_visible("#linux-body"):
        page.locator("#linux .collapse-btn").click()
    card = page.locator("#linux .linux-card[aria-label='old-box']")
    check("wake: an admin sees Send wake packet on an unreachable card with a MAC", card.locator("button", has_text="Send wake packet").count() == 1)
    check("wake: a card with no MAC says how to enable it, with no button", page.locator("#linux .linux-card[aria-label='spare-01']").locator("button", has_text="Send wake packet").count() == 0
          and "Not set: add a MAC address" in page.inner_text("#linux .linux-card[aria-label='spare-01']"))
    check("wake: a reachable machine has no Wake button", page.locator("#linux .linux-card[aria-label='pi-01']").locator("button", has_text="Send wake packet").count() == 0)
    card.locator("button", has_text="Send wake packet").click()
    page.wait_for_selector("#confirm-modal:not([hidden])")
    check("wake: the confirm step says no packet is checked", "It does not check that the machine wakes up" in page.inner_text("#confirm-message"))
    check("wake: nothing is sent before the confirm", actions == [], str(actions))
    page.click("#confirm-cancel")
    check("wake: cancel sends nothing", actions == [], str(actions))
    card.locator("button", has_text="Send wake packet").click()
    page.wait_for_selector("#confirm-modal:not([hidden])")
    page.click("#confirm-ok")
    page.wait_for_function("document.body.innerText.includes('Wake packet sent to old-box')")
    check("wake: one POST to the wake route, nothing else", [a[:2] for a in actions] == [("POST", "/api/linux-machines/old-box/wake")], str(actions))
    card_text = page.inner_text("#linux .linux-card[aria-label='old-box']")
    check("wake: the card then says sent, not awake", "Wake packet sent" in card_text and "the card shows \"sent\", not \"awake\"" in card_text and "Not answering" in card_text, card_text[:160])
    check("wake: no console errors (admin)", not errors, "; ".join(errors)[:200])
    ctx.close()
    ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
    install_routes(page, overrides={"/api/linux-machines": linux, "/api/session": member})
    page.goto(url + "#infrastructure")
    page.wait_for_selector("#linux:visible")
    if not page.is_visible("#linux-body"):
        page.locator("#linux .collapse-btn").click()
    check("wake: a member does not see the Wake button", page.locator("#linux .linux-card", has_text="old-box").locator("button", has_text="Send wake packet").count() == 0)
    check("wake: member: no console errors", not errors, "; ".join(errors)[:200])
    ctx.close()


def container_history_sample(range_name="day", empty=False, hourly=False):
    """Made-up history for one container (#224), shaped like the server's reply: CPU, Memory, Disk and Network with a
    peak per point (pk, drawn as the dashed line). Day has 5-minute points; hourly=True is a rolled-up range (one point
    an hour, older than 7 days) where each point's peak is higher than its average. A gap is no value, never zero.
    empty=True is a container with no data yet."""
    now = int(time.time())
    step = 3600 if hourly else 300
    times = [now - (287 - i) * step for i in range(288)]
    def value(i, base, span):
        return None if empty or 100 <= i < 130 else round(base + i % span, 1)  # the gap: no value, never zero
    def peak(i, v):
        return None if v is None else round(v + (3 + i % 4 if hourly else 0), 1)
    specs = [("CPU", "% of a core", lambda i: value(i, 12, 7)),
             ("Memory", "MiB", lambda i: value(i, 40, 10)),
             ("Disk", "kB/s", lambda i: value(i, 50, 5)),
             ("Network", "kB/s", lambda i: value(i, 120, 9))]
    metrics = []
    for label, unit, fn in specs:
        pts = [{"t": t, "v": fn(i), "pk": peak(i, fn(i))} for i, t in enumerate(times)]
        known = [p["v"] for p in pts if p["v"] is not None]
        metrics.append({"label": label, "unit": unit, "points": pts, "peakKey": "pk",
                        "current": known[-1] if known else None, "current_source": "saved",
                        "average": round(sum(known) / len(known), 1) if known else None,
                        "peak": max(known) if known else None})
    return {"host": "container-host-a", "name": "app_example_d", "range": range_name, "subject": "container",
            "metrics": metrics, "cap_mb": 200}


# #19: sample SMART readings for the sample disks (placeholder devices; one over its limit, one refused)
SMART_SAMPLE = {"checked_at": "2026-12-25T00:00:00+00:00", "items": [
    {"device": "/dev/sda", "kind": "ssd", "limit_c": 70, "temperature_c": 41, "temperature_state": "ok",
     "state": "ok", "access": "ok", "power_on_hours": 18342, "errors": {"reallocated_sector_ct": 0}, "reason": None},
    {"device": "/dev/sdb", "kind": "hdd", "limit_c": 50, "temperature_c": 54, "temperature_state": "over",
     "state": "ok", "access": "ok", "power_on_hours": 40210, "errors": {}, "reason": None},
    {"device": "/dev/sdc", "kind": None, "limit_c": None, "temperature_c": None, "temperature_state": "unknown",
     "state": "not_reported", "access": "refused", "power_on_hours": None, "errors": {}, "reason": "Permission refused"},
]}


def smart_disk_checks(browser, url):
    """#19: the Temperature column and the disk panel show the SMART reading, "Not reported" when it is refused,
    and a warning when a disk is at or over its limit. Sample data only; nothing is read from a host."""
    ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
    install_routes(page)
    page.goto(url + "#metrics")
    page.wait_for_selector("#disks-body tbody tr")
    rows = page.locator("#disks-body tbody tr")

    def temp_cell(device):
        return rows.filter(has_text=device).locator("td[data-label='Temperature']")

    check("smart: a disk under its limit shows its temperature, not flagged",
          "41 °C" in temp_cell("/dev/sda").inner_text() and temp_cell("/dev/sda").locator(".badge.bad").count() == 0)
    check("smart: a disk over its limit is flagged red and says so",
          "54 °C, over limit" in temp_cell("/dev/sdb").inner_text()
          and temp_cell("/dev/sdb").locator(".badge.bad").count() == 1)
    check("smart: a refused reading says Not reported", "Not reported" in temp_cell("/dev/sdc").inner_text())
    rows.filter(has_text="/dev/sdb").first.click()
    drawer = page.inner_text("#disk-drawer")
    check("smart: the disk panel shows temperature, hours and no errors",
          "54 °C" in drawer and "40210 h" in drawer and "Error counts" in drawer, drawer[:120])
    check("smart: the panel says the reading comes about every 30 minutes",
          "about every 30 minutes" in drawer)
    page.keyboard.press("Escape")
    rows.filter(has_text="/dev/sdc").first.click()
    check("smart: a refused read says the permission is needed",
          "wider permission" in page.inner_text("#disk-drawer"))
    page.keyboard.press("Escape")
    check("smart: no console errors", not errors, "; ".join(errors)[:200])
    ctx.close()
    disks = [{**S.DISKS[0], "health": "PASSED"}, {**S.DISKS[1], "health": "FAILED", "wear": None},
             {**S.DISKS[2], "health": None}]
    for width in (360, 390, 1280):
        ctx, page, errors = new_page(browser, width, 900, theme="dark")
        install_routes(page, overrides={"/api/disks": {"items": disks}})
        page.goto(url + "#metrics")
        page.wait_for_selector("#disks-body tbody tr", state="attached")
        if not page.is_visible("#disks-body"):
            page.locator("#disks h2").click()
        cells = page.locator("#disks-body td[data-label='Health']")
        words = [cells.nth(i).inner_text().strip() for i in range(cells.count())]
        check(f"disk health {width}: sentence case", words == ["Passed", "Failed", "Not reported"], str(words))
        check(f"disk health {width}: missing wear reads Not reported",
              page.locator("#disks-body td[data-label='Life left']").nth(1).inner_text().strip() == "Not reported")
        page.locator("#disks-body tbody tr").nth(2).click()
        drawer = page.inner_text("#disk-drawer")
        check(f"disk health {width}: the panel uses the same words", "Not reported" in drawer and "not reported" not in drawer, drawer[:160])
        check(f"disk health {width}: no sideways scroll", page.evaluate("document.documentElement.scrollWidth <= innerWidth"))
        check(f"disk health {width}: no console errors", not errors, "; ".join(errors)[:200])
        ctx.close()


def host_row_sample(key, name, **changes):
    """One host row as /api/hosts gives it (#354). Sample numbers only."""
    row = {"key": key, "name": name, "ok": True, "error": None, "cpu": S.HOST["cpu"], "uptime": S.HOST["uptime"],
           "mem_used": S.HOST["mem_used"], "mem_total": S.HOST["mem_total"], "disk_used": S.HOST["disk_used"],
           "disk_total": S.HOST["disk_total"], "vms_running": 1, "vms_total": 3}
    row.update(changes)
    return row


def host_rows_checks(browser, url):
    """#354: VM Hosts shows one row per Proxmox host, a row's figures open that host's history, an unreadable host
    says why in its own row, and one host keeps the single-host cards. Desktop and phone widths. Sample data only."""
    main = host_row_sample("default", "pve-node")
    second = host_row_sample("pve-second", "pve-second", cpu=12.0, mem_used=28.0, vms_running=2, vms_total=4)
    unreadable = host_row_sample("pve-third", "pve-third", ok=False, cpu=None, mem_used=None,
                                 error="Proxmox refused the status read; the token needs Sys.Audit on this node",
                                 vms_running=None, vms_total=None)
    def open_host_card(page):
        """The VM Hosts card starts folded; open it the way a person would, then wait for the rows to show."""
        page.wait_for_selector(".host-row", state="attached")
        if not page.is_visible(".host-row"):
            page.locator("#overview .collapse-btn").click()
        page.wait_for_selector(".host-row", state="visible")

    for width, label in ((1280, "desktop"), (390, "phone")):
        ctx, page, errors = new_page(browser, width, 900, theme="dark")
        install_routes(page, overrides={"/api/hosts": {"hosts": [main]}})
        page.goto(url + "#metrics")
        page.wait_for_selector("#vms-body", state="attached")
        check(f"host rows {label}: one host keeps the single-host cards", page.locator(".host-row").count() == 0
              and "Host CPU" in page.inner_text("#kpis-body"))
        check(f"host rows {label}: no console errors (one host)", not errors, "; ".join(errors)[:200])
        ctx.close()

        ctx, page, errors = new_page(browser, width, 900, theme="dark")
        install_routes(page, overrides={"/api/hosts": {"hosts": [main, second]}})
        page.goto(url + "#metrics")
        open_host_card(page)
        rows = page.locator(".host-row")
        sub = page.inner_text("#overview-sub")
        check(f"host rows {label}: two hosts, two rows", rows.count() == 2, str(rows.count()))
        check(f"host rows {label}: heading counts hosts and VMs running", "2 hosts · 3 of 7 VMs running" in sub, sub)
        check(f"host rows {label}: each row names its host", "pve-node" in rows.nth(0).inner_text()
              and "pve-second" in rows.nth(1).inner_text())
        check(f"host rows {label}: each row has four figures", page.locator(".host-fig").count() == 8)
        tops = page.evaluate("[...document.querySelectorAll('.host-row')[0].querySelectorAll('.host-fig')].map(e => Math.round(e.getBoundingClientRect().top))")
        lines = len(set(tops))
        check(f"host rows {label}: figures sit in one line on desktop and stack on phone", lines == (1 if width > 600 else 4), f"{lines} lines, tops {tops}")
        check(f"host rows {label}: no horizontal overflow (two hosts)", overflow_of(page) <= 0, f"overflow {overflow_of(page)}px")
        check(f"host rows {label}: no console errors (two hosts)", not errors, "; ".join(errors)[:200])
        with page.expect_request(lambda r: "/api/history/host" in r.url and "host=pve-second" in r.url) as req:
            rows.nth(1).locator(".host-fig").nth(1).click()
        check(f"host rows {label}: a figure asks for that host's history", "host=pve-second" in req.value.url, req.value.url)
        ctx.close()

        ctx, page, errors = new_page(browser, width, 900, theme="dark")
        install_routes(page, overrides={"/api/hosts": {"hosts": [main, unreadable]}})
        page.goto(url + "#metrics")
        open_host_card(page)
        rows = page.locator(".host-row")
        check(f"host rows {label}: an unreadable host says why in its own row", "Not reachable" in rows.nth(1).inner_text()
              and "Sys.Audit" in rows.nth(1).inner_text(), rows.nth(1).inner_text()[:160])
        check(f"host rows {label}: the other row still shows its figures", rows.nth(0).locator(".host-fig").count() == 4)
        check(f"host rows {label}: no horizontal overflow (unreadable host)", overflow_of(page) <= 0, f"overflow {overflow_of(page)}px")
        check(f"host rows {label}: no console errors (unreadable host)", not errors, "; ".join(errors)[:200])
        ctx.close()


def disk_limit_checks(browser, url):
    """#19: the Temperature cell shows the limit for the disk type under the reading (SSD 70 °C, HDD 50 °C), the
    drawer has a Temperature limit row, power-on hours and error counts, and a missing value says Not reported.
    Sample data only; nothing is read from a host. Checked at phone and desktop widths."""
    for width in (360, 390, 1280):
        ctx, page, errors = new_page(browser, width, 900, theme="dark")
        install_routes(page)
        page.goto(url + "#metrics")
        page.wait_for_selector("#disks-body tbody tr", state="attached")
        if not page.is_visible("#disks-body"):
            page.locator("#disks h2").click()
        rows = page.locator("#disks-body tbody tr")
        temp = lambda dev: rows.filter(has_text=dev).locator("td[data-label='Temperature']").inner_text()
        check(f"disk limits {width}: SSD card line shows its limit", "limit 70 °C (SSD)" in temp("/dev/sda"), temp("/dev/sda"))
        check(f"disk limits {width}: HDD over its limit shows the limit and the state",
              "54 °C, over limit" in temp("/dev/sdb") and "limit 50 °C (HDD)" in temp("/dev/sdb"), temp("/dev/sdb"))
        check(f"disk limits {width}: unknown disk says no limit and Not reported",
              "Not reported" in temp("/dev/sdc") and "no limit: not reported" in temp("/dev/sdc"), temp("/dev/sdc"))
        rows.filter(has_text="/dev/sda").first.click()
        drawer = page.inner_text("#disk-drawer")
        check(f"disk limits {width}: drawer shows temperature limit, hours and errors",
              "Temperature limit" in drawer and "70 °C (SSD)" in drawer and "18342 h" in drawer
              and "reallocated sector ct: 0" in drawer, drawer[:300])
        page.keyboard.press("Escape")
        rows.filter(has_text="/dev/sdc").first.click()
        drawer = page.inner_text("#disk-drawer")
        check(f"disk limits {width}: drawer says Not reported for a disk with no limit",
              "Temperature limit" in drawer and "Not reported" in drawer, drawer[:300])
        page.keyboard.press("Escape")
        check(f"disk limits {width}: no sideways scroll", page.evaluate("document.documentElement.scrollWidth <= innerWidth"))
        check(f"disk limits {width}: no console errors", not errors, "; ".join(errors)[:200])
        ctx.close()


def disk_wording_checks(browser, url):
    """#318: "Wear" reads as life left (Proxmox wearout is life left), a boot partition is not shown as the main use,
    and a failed or empty SMART read says what happened. Sample data only; nothing is read from a host."""
    disks = [{**S.DISKS[0], "used": "BIOS boot", "wear": 97}, {**S.DISKS[1], "wear": 100}, S.DISKS[2]]
    smart = copy.deepcopy(SMART_SAMPLE)
    smart["items"][0].update(state="not_reported", access="no_value", temperature_c=None, power_on_hours=None,
                             temperature_state="unknown", reason=None)
    smart["items"][1].update(state="not_reported", access="failed", temperature_c=None, power_on_hours=None,
                             temperature_state="unknown", reason=None)
    for width in (360, 390, 1280):
        ctx, page, errors = new_page(browser, width, 900, theme="dark")
        install_routes(page, overrides={"/api/disks": {"items": disks}, "/api/disks/smart": smart})
        page.goto(url + "#metrics")
        page.wait_for_selector("#disks-body tbody tr", state="attached")
        if not page.is_visible("#disks-body"):
            page.locator("#disks h2").click()
        rows = page.locator("#disks-body tbody tr")
        head = page.locator("#disks-body thead th").all_inner_texts()
        check(f"disk wording {width}: column reads Life left, not Wear", "Life left" in head and "Wear" not in head, str(head))
        check(f"disk wording {width}: life left values", [page.locator("#disks-body td[data-label='Life left']").nth(i).inner_text().strip() for i in range(3)]
              == ["97%", "100%", "Not reported"])
        check(f"disk wording {width}: boot partition is not shown as the main use",
              "boot partition; main use not reported" in rows.nth(0).inner_text() and "ext4" in rows.nth(1).inner_text())
        rows.nth(0).click()
        drawer = page.inner_text("#disk-drawer")
        check(f"disk wording {width}: panel shows life left and wear used", "Life left 97% (wear used 3%)" in drawer, drawer[:200])
        check(f"disk wording {width}: a read that worked but had no values says so",
              "The read worked, but Proxmox sent no temperature" in drawer and "tried again" not in drawer)
        page.keyboard.press("Escape")
        rows.nth(1).click()
        drawer = page.inner_text("#disk-drawer")
        check(f"disk wording {width}: panel shows full life at 100", "Life left 100% (wear used 0%)" in drawer)
        check(f"disk wording {width}: a failed read says it will be tried again, and no reason was given",
              "failed on the last try" in drawer and "Proxmox gave no reason" in drawer and "about every 30 minutes" in drawer, drawer[:300])
        page.keyboard.press("Escape")
        check(f"disk wording {width}: no sideways scroll", page.evaluate("document.documentElement.scrollWidth <= innerWidth"))
        check(f"disk wording {width}: no console errors", not errors, "; ".join(errors)[:200])
        if width == 1280:
            with page.expect_download() as dl:
                page.locator("#disks").get_by_role("button", name="Export CSV").click()
            text = pathlib.Path(dl.value.path()).read_text(encoding="utf-8")
            lines = text.splitlines()
            head = next((ln for ln in lines if ln.startswith('"Device"')), "")
            row = next((ln for ln in lines if ln.startswith('"/dev/sda"')), "")
            check("disk wording: CSV export header says Life left (%)", '"Life left (%)"' in head, text[:300])
            check("disk wording: CSV export gives the life left value", row.split(",")[-1].strip(chr(34)) == "97", repr(row))
        ctx.close()


def host_disk_sample(second_health="FAILED"):
    """Two Proxmox hosts (#356). Both have /dev/sda, and both have a pool named local, to prove the keys do not collide."""
    items = [dict(d, host="default", host_name="pve-node") for d in S.DISKS]
    items.append(dict(S.DISKS[0], host="pve-second", host_name="pve-second", health=second_health))
    return {"items": items, "hosts": [{"key": "default", "name": "pve-node", "ok": True, "error": None},
                                      {"key": "pve-second", "name": "pve-second", "ok": True, "error": None}]}


def host_smart_sample():
    main = [dict(i, host="default", host_name="pve-node") for i in SMART_SAMPLE["items"]]
    second = [dict(SMART_SAMPLE["items"][0], temperature_c=33, temperature_state="ok", host="pve-second", host_name="pve-second")]
    return {"checked_at": SMART_SAMPLE["checked_at"], "items": main + second,
            "hosts": [{"key": "default", "name": "pve-node", "ok": True, "error": None},
                      {"key": "pve-second", "name": "pve-second", "ok": True, "error": None}]}


def host_forecast_sample():
    ok = {"state": "ok", "days": 90, "basis_days": 14}
    return {"system": ok, "pools": {}, "pools_listed": True, "hosts": [
        {"key": "default", "name": "pve-node", "ok": True, "error": None, "system": ok, "pools_listed": True,
         "pools": {"local": {"state": "not_growing", "days": None, "basis_days": 14}}},
        {"key": "pve-second", "name": "pve-second", "ok": True, "error": None, "system": ok, "pools_listed": True,
         "pools": {"local": {"state": "ok", "days": 20, "basis_days": 14}}}]}


def host_storage_sample(second_ok=True):
    """The pool shared-nfs is on both hosts with the same name; Proxmox marks it shared. local is on each host."""
    shared = {"storage": "shared-nfs", "type": "nfs", "content": "images", "active": True, "shared": True,
              "total_gb": 400.0, "used_gb": 368.0, "used_pct": 92.0}
    local = S.STORAGE["items"][0]
    items = [dict(local, shared=False, host="default", host_name="pve-node"),
             dict(shared, host="default", host_name="pve-node")]
    if second_ok:
        items += [dict(local, shared=False, used_pct=60.0, used_gb=56.3, host="pve-second", host_name="pve-second"),
                  dict(shared, host="pve-second", host_name="pve-second")]
    hosts = [{"key": "default", "name": "pve-node", "ok": True, "error": None},
             {"key": "pve-second", "name": "pve-second", "ok": second_ok,
              "error": None if second_ok else "Proxmox refused the storage list; the token needs Datastore.Audit on /storage"}]
    return {"items": items, "hosts": hosts, "message": None}


def disks_hosts_checks(browser, url):
    """#356: Physical disks and Storage show every Proxmox host. Two hosts with a shared pool, one host unreadable, and
    one host (the page as it was). Desktop and phone widths. Sample data only."""
    def open_cards(page):
        page.wait_for_selector("#disks-body tbody tr", state="attached")
        page.wait_for_selector("#storage-body .card, #storage-body .empty", state="attached")
        page.wait_for_timeout(300)  # the storage fold opens after its data is drawn
        if not page.is_visible("#disks-body"):
            page.locator("#disks .collapse-btn").first.click()
        if not page.is_visible("#storage-body"):
            page.locator("#storage .collapse-btn").first.click()

    for width, label in ((1280, "desktop"), (390, "phone")):
        # Two hosts, a shared pool, and a failing disk on the second host (the attention list gets it).
        ctx, page, errors = new_page(browser, width, 900, theme="dark")
        install_routes(page, overrides={"/api/disks": host_disk_sample(), "/api/disks/smart": host_smart_sample(),
                                        "/api/disks/forecast": host_forecast_sample(), "/api/storage": host_storage_sample()})
        page.goto(url + "#metrics")
        open_cards(page)
        disk_sub = page.inner_text("#disks-sub")
        heads = [t.strip().split(". System disk")[0] for t in page.locator("#disks-body tr.host-head").all_inner_texts()]
        check(f"hosts {label}: disks heading counts disks and hosts (the badge summary comes first)", disk_sub.endswith("4 disks on 2 hosts"), disk_sub)
        check(f"hosts {label}: one heading row per host with its disk count",
              heads == ["pve-node: 3 disks", "pve-second: 1 disk"], str(heads))
        check(f"hosts {label}: the same device name on two hosts has two rows",
              page.locator('#disks-body tr[data-find="disk:default:/dev/sda"]').count() == 1
              and page.locator('#disks-body tr[data-find="disk:pve-second:/dev/sda"]').count() == 1)
        temp = page.locator('#disks-body tr[data-find="disk:pve-second:/dev/sda"] td[data-label="Temperature"]').inner_text()
        check(f"hosts {label}: each host's own SMART reading", "33 °C" in temp and "41 °C" not in temp, temp)
        page.locator('#disks-body tr[data-find="disk:pve-second:/dev/sda"]').click()
        drawer = page.inner_text("#disk-drawer")
        check(f"hosts {label}: the disk panel reads that host's disk", "33 °C" in drawer and "41 °C" not in drawer, drawer[:160])
        page.keyboard.press("Escape")
        check(f"hosts {label}: the Escape key closes the disk panel", page.is_hidden("#disk-drawer"))
        storage_sub = page.inner_text("#storage-sub")
        check(f"hosts {label}: storage heading counts pools, hosts and pools at 85%",
              storage_sub == "3 pools on 2 hosts · 1 at 85% or more", storage_sub)
        shared_heads = page.locator("#storage-body .host-head", has_text="Shared · used by both hosts")
        check(f"hosts {label}: a shared pool is shown once under its heading",
              shared_heads.count() == 1 and page.locator('#storage-body [data-find="storage:shared:shared-nfs"]').count() == 1
              and "Read from" not in page.inner_text('#storage-body [data-find="storage:shared:shared-nfs"]'))
        check(f"hosts {label}: each host's own forecast on its pool",
              "Full in about 20 days" in page.inner_text('#storage-body [data-find="storage:pve-second:local"]')
              and "Not growing" in page.inner_text('#storage-body [data-find="storage:default:local"]'))
        check(f"hosts {label}: no horizontal overflow (two hosts)", overflow_of(page) <= 0, f"overflow {overflow_of(page)}px")
        keys = page.evaluate("attentionItems().map(i => i.jump)")
        check(f"hosts {label}: attention entries carry their jump key",
              "disk:pve-second:/dev/sda" in keys and "storage:shared:shared-nfs" in keys, str(keys))
        page.evaluate("goToItem(attentionItems().find(i => i.jump === 'disk:pve-second:/dev/sda'))")
        page.wait_for_timeout(400)
        check(f"hosts {label}: the jump link opens that host's disk",
              page.locator('[data-find="disk:pve-second:/dev/sda"]').evaluate("e => e.classList.contains('found') || document.activeElement === e"))
        if width == 1280:
            with page.expect_download() as info:
                page.click("#export-disks")
            head = next((ln for ln in pathlib.Path(info.value.path()).read_text(encoding="utf-8").splitlines() if ln.startswith('"Host"')), "")
            check(f"hosts {label}: disk CSV has a host column when more than one host", head.startswith('"Host"'), head[:120])
        check(f"hosts {label}: no console errors (two hosts)", not errors, "; ".join(errors)[:200])
        ctx.close()

        # One host unreadable: it says why under its own heading; the other host still shows.
        ctx, page, errors = new_page(browser, width, 900, theme="dark")
        main_only = host_disk_sample()
        install_routes(page, overrides={"/api/disks": {"items": main_only["items"][:3], "hosts": [
            main_only["hosts"][0],
            {"key": "pve-second", "name": "pve-second", "ok": False,
             "error": "Proxmox refused the disk list; the token needs Sys.Audit on this node"}]},
            "/api/storage": host_storage_sample(second_ok=False)})
        page.goto(url + "#metrics")
        open_cards(page)
        table = page.inner_text("#disks-body")
        check(f"hosts {label}: the unreadable host says why under its own heading",
              "pve-second: not read" in table and "Sys.Audit" in table, table[:200])
        check(f"hosts {label}: the other host's disks still show", page.locator("#disks-body tr[data-find^='disk:default:']").count() == 3)
        check(f"hosts {label}: an unreadable storage host says why and the other host still shows",
              "Could not be read" in page.inner_text("#storage-body") and "Datastore.Audit" in page.inner_text("#storage-body")
              and page.locator('#storage-body [data-find="storage:default:local"]').count() == 1)
        check(f"hosts {label}: no horizontal overflow (unreadable host)", overflow_of(page) <= 0, f"overflow {overflow_of(page)}px")
        check(f"hosts {label}: no console errors (unreadable host)", not errors, "; ".join(errors)[:200])
        ctx.close()

        # One host: the page is as it was, with no host headings and no host keys.
        ctx, page, errors = new_page(browser, width, 900, theme="dark")
        install_routes(page)
        page.goto(url + "#metrics")
        open_cards(page)
        check(f"hosts {label}: one host has no host headings", page.locator(".host-head").count() == 0)
        check(f"hosts {label}: one host keeps the disk and storage headings",
              "reported by Proxmox" in page.inner_text("#disks-sub") and " on " not in page.inner_text("#storage-sub"),
              page.inner_text("#disks-sub") + " | " + page.inner_text("#storage-sub"))
        check(f"hosts {label}: one host keeps its keys", page.locator('[data-find="disk:/dev/sda"]').count() == 1)
        check(f"hosts {label}: no console errors (one host)", not errors, "; ".join(errors)[:200])
        ctx.close()


def smart_for_badges(second_temp=33):
    """SMART readings for the badge checks: the main host's HDD is under its limit; the second host's first disk is at second_temp."""
    main = [dict(i, host="default", host_name="pve-node") for i in SMART_SAMPLE["items"]]
    main[1] = dict(main[1], temperature_c=40, temperature_state="ok")
    second = [dict(SMART_SAMPLE["items"][0], temperature_c=second_temp, temperature_state="over" if second_temp >= 70 else "ok",
                   host="pve-second", host_name="pve-second")]
    return {"checked_at": SMART_SAMPLE["checked_at"], "items": main + second,
            "hosts": [{"key": "default", "name": "pve-node", "ok": True, "error": None},
                      {"key": "pve-second", "name": "pve-second", "ok": True, "error": None}]}


def badge_of(page, sec):
    """The status pill on a section heading: [text, class], or None when it is hidden (#345)."""
    return page.evaluate(f"""(() => {{ const t = document.querySelector('#{sec} .head-l .fold-pill');
        return t && !t.hidden ? [t.textContent.trim(), t.className] : null; }})()""")


def status_badges_checks(browser, url):
    """#345: the Physical disks and VM Hosts badges (All good, Needs attention, Not checked), open and collapsed,
    at 1280 and 390 px. Sample data only."""
    def open_all(page):
        page.wait_for_selector("#disks-body tbody tr", state="attached")
        page.wait_for_selector("#kpis-body .kpis, #kpis-body .host-rows", state="attached")
        page.wait_for_timeout(300)
        for sec, body in (("disks", "#disks-body"), ("overview", "#kpis-body")):
            if not page.is_visible(body):
                page.locator(f"#{sec} .collapse-btn").first.click()

    def case(width, label, name, routes, sec, want, cls, sub_has, collapse=False):
        ctx, page, errors = new_page(browser, width, 900, theme="dark")
        install_routes(page, overrides=routes)
        page.goto(url + "#metrics")
        open_all(page)
        if collapse:
            page.locator(f"#{sec} .collapse-btn").first.click()
            folded = page.locator(f"#{sec}").evaluate("e => e.classList.contains('collapsed')")
            check(f"badge {name} {label}: the section is collapsed, so the badge is read with it folded", folded)
        got = badge_of(page, sec)
        check(f"badge {name} {label}{' collapsed' if collapse else ''}: reads {want}", bool(got) and got[0] == want and cls in got[1], str(got))
        sub = page.inner_text("#disks-sub" if sec == "disks" else "#overview-sub")
        check(f"badge {name} {label}: the summary line says it", sub_has in sub, sub[:220])
        check(f"badge {name} {label}: no horizontal overflow", overflow_of(page) <= 0, f"overflow {overflow_of(page)}px")
        check(f"badge {name} {label}: no console errors", not errors, "; ".join(errors)[:200])
        ctx.close()

    main_ok = {"key": "default", "name": "pve-node", "ok": True, "error": None}
    for width, label in ((1280, "desktop"), (390, "phone")):
        disks_items = host_disk_sample("PASSED")["items"]
        case(width, label, "Physical disks", {"/api/disks": host_disk_sample("PASSED"), "/api/disks/smart": smart_for_badges()},
             "disks", "All good", "fold-good", "4 disks on 2 hosts")
        case(width, label, "Physical disks", {"/api/disks": host_disk_sample(), "/api/disks/smart": smart_for_badges()},
             "disks", "Needs attention", "fold-bad", "Needs attention: pve-second disk /dev/sda health FAILED", collapse=True)
        case(width, label, "Physical disks", {"/api/disks": host_disk_sample("PASSED"), "/api/disks/smart": smart_for_badges(second_temp=75)},
             "disks", "Needs attention", "fold-warn", "pve-second disk /dev/sda temperature 75 °C, over the 70 °C limit")
        case(width, label, "Physical disks", {"/api/disks": {"items": disks_items[:3], "hosts": [main_ok,
             {"key": "pve-second", "name": "pve-second", "ok": False, "error": "Proxmox refused the disk list; the token needs Sys.Audit on this node"}]},
             "/api/disks/smart": smart_for_badges()},
             "disks", "Not checked", "fold-warn", "Not checked: pve-second")
        rows_ok = {"hosts": [host_row_sample("default", "pve-node", mem_used=4, mem_total=64),
                             host_row_sample("pve-second", "pve-second", mem_used=8, mem_total=64)]}
        case(width, label, "VM Hosts", {"/api/hosts": rows_ok}, "overview", "All good", "fold-good", "2 hosts")
        case(width, label, "VM Hosts", {"/api/hosts": {"hosts": [host_row_sample("default", "pve-node", mem_used=4, mem_total=64),
             host_row_sample("pve-second", "pve-second", mem_used=62, mem_total=64)]}},
             "overview", "Needs attention", "fold-warn", "Needs attention: pve-second memory 97%", collapse=True)
        case(width, label, "VM Hosts", {"/api/hosts": {"hosts": [host_row_sample("default", "pve-node", mem_used=4, mem_total=64),
             host_row_sample("pve-second", "pve-second", ok=False, error="Proxmox refused the host status; the token needs Sys.Audit")]}},
             "overview", "Not checked", "fold-warn", "Not checked: pve-second")


def storage_columns_checks(browser, url):
    """#358: one column per host, the shared pools in a last column, pools by name under every host, columns stacked on
    a phone, no 'Read from' line. An unreadable host keeps its column. One host keeps the page as it was. Sample data only."""
    def open_storage(page):
        page.wait_for_selector("#storage-body .card, #storage-body .empty", state="attached")
        page.wait_for_timeout(300)
        if not page.is_visible("#storage-body"):
            page.locator("#storage .collapse-btn").first.click()

    def columns(page):
        return page.evaluate("""[...document.querySelectorAll('#storage-body .host-col')].map(c => {
            const r = c.getBoundingClientRect();
            return { head: c.querySelector('.host-head').textContent.trim(), text: c.innerText,
                     pools: [...c.querySelectorAll('[data-find]')].map(e => e.dataset.find),
                     x: r.x, y: r.y, bottom: r.bottom };
        })""")

    two = host_storage_sample()
    two["items"].append(dict(two["items"][0], storage="archive", shared=False, used_pct=10.0, host="default", host_name="pve-node"))
    for width, label in ((1280, "desktop"), (390, "phone")):
        ctx, page, errors = new_page(browser, width, 900, theme="dark")
        install_routes(page, overrides={"/api/storage": two})
        page.goto(url + "#metrics")
        open_storage(page)
        cols = columns(page)
        heads = [c["head"] for c in cols]
        check(f"columns {label}: two hosts and a shared column, shared last", heads == ["pve-node: 2 pools", "pve-second: 1 pool", "Shared · used by both hosts"], str(heads))
        check(f"columns {label}: pools by name under each host, shared pool in its column",
              [c["pools"] for c in cols] == [["storage:default:archive", "storage:default:local"], ["storage:pve-second:local"], ["storage:shared:shared-nfs"]],
              str([c["pools"] for c in cols]))
        check(f"columns {label}: no 'Read from' line on a shared card", "Read from" not in page.inner_text("#storage-body"))
        if width == 1280:
            check(f"columns {label}: side by side, in order", abs(cols[0]["y"] - cols[2]["y"]) < 2 and cols[0]["x"] < cols[1]["x"] < cols[2]["x"], str([(c["x"], c["y"]) for c in cols]))
        else:
            check(f"columns {label}: stacked, one after another", cols[1]["y"] >= cols[0]["bottom"] - 1 and cols[2]["y"] >= cols[1]["bottom"] - 1
                  and abs(cols[0]["x"] - cols[2]["x"]) < 2, str([(c["x"], c["y"], c["bottom"]) for c in cols]))
        check(f"columns {label}: no horizontal overflow (two hosts)", overflow_of(page) <= 0, f"overflow {overflow_of(page)}px")
        check(f"columns {label}: no console errors (two hosts)", not errors, "; ".join(errors)[:200])
        ctx.close()

        # An unreadable host keeps its own column and says why; the other host's column still shows.
        ctx, page, errors = new_page(browser, width, 900, theme="dark")
        install_routes(page, overrides={"/api/storage": host_storage_sample(second_ok=False)})
        page.goto(url + "#metrics")
        open_storage(page)
        cols = columns(page)
        check(f"columns {label}: unreadable host keeps its column and says why",
              len(cols) == 2 and cols[1]["head"] == "pve-second: not read" and "Could not be read" in cols[1]["text"]
              and "Datastore.Audit" in cols[1]["text"] and cols[0]["pools"], str([(c["head"], c["pools"]) for c in cols]))
        check(f"columns {label}: no horizontal overflow (unreadable host)", overflow_of(page) <= 0, f"overflow {overflow_of(page)}px")
        check(f"columns {label}: no console errors (unreadable host)", not errors, "; ".join(errors)[:200])
        ctx.close()

        # One host: no columns, the page as it was.
        ctx, page, errors = new_page(browser, width, 900, theme="dark")
        install_routes(page)
        page.goto(url + "#metrics")
        open_storage(page)
        check(f"columns {label}: one host has no columns", page.locator("#storage-body .host-col").count() == 0
              and page.locator("#storage-body.host-cols").count() == 0)
        check(f"columns {label}: no console errors (one host)", not errors, "; ".join(errors)[:200])
        ctx.close()


def install_routes(page, overrides=None, actions=None, action_delay=0):
    overrides = overrides or {}
    replies = {
        "/api/host": S.HOST, "/api/hosts": {"hosts": [host_row_sample("default", S.HOST["node"])]}, "/api/vms": S.VMS, "/api/vms/host-errors": {"hosts": [], "checked": True, "errors": [], "lxc_errors": []}, "/api/disks": {"items": S.DISKS},
        "/api/storage": S.STORAGE, "/api/jobs": {"configured": False, "error": None, "jobs": []}, "/api/disks/forecast": {"system": {"state": "ok", "days": 90, "basis_days": 14}, "pools": {}}, "/api/disks/smart": SMART_SAMPLE, "/api/backups": S.BACKUPS, "/api/certificates": S.CERTIFICATES, "/api/containers": S.HOSTS,
        "/api/container-history": container_history_sample(),
        "/api/chores": {"week": sample_week(), "today": sample_week(), "is_current_week": True, "people": [], "items": [], "totals": {}},
        "/api/bookmarks": BOOKMARKS,
        "/api/smarthome": {"configured": False},
        "/api/config/status": {"ok": True, "error": ""},
        # Settings tab loads these when it opens (View in log); without samples the mock 404s and the console-error check fails
        "/api/config/settings": {"store_ok": True, "error": "", "items": []},
        "/api/config/secrets": {"store_ok": True, "error": "", "items": []},
        "/api/bookmarks/settings": {"revision": "sample-1", "data": BOOKMARKS, "view": BOOKMARKS, "has_previous": False, "error": None},
        "/api/thresholds": {"storage_warn_pct": 80, "storage_bad_pct": 90, "memory_warn_pct": 90, "storage_silent": [], "cert_changed_notice": "all", "cert_silent": []},
        "/api/alerts/history": {"keep_days": 30, "entries": [], "summary": {"sent_down": 0, "recovered": 0, "failed": 0, "still_down": [], "still_down_since": {}}},  # nothing sent, no red strip (#63)
        "/api/changes": {"since": 0, "now": 0, "total": 0, "lines": [], "items": []},  # nothing changed (#21)
        "/api/pihole": {"hosts": []},  # the four cards, not set up
        "/api/host-report": {"available": False, "problem": "", "hosts": [], "checked": None, "age_s": None, "stale": False},  # no report file, section hidden (#181)
        "/api/linux-machines": {"machines": [], "problems": []},  # not set up
        "/api/service-history": {"keep_days": 30, "sample_minutes": 5, "series": {}},  # no kept readings: no trend lines (#144)
        "/api/internet-outages": {"configured": False, "targets": [], "error": None, "state": "up", "since": None, "last_check": None, "keep_days": 30, "outages": []},  # checks off (#167)
        "/api/linux-history": {"window_hours": 24, "sample_minutes": 5, "machines": {}},  # no kept readings: no Linux trend lines (#161)
        "/api/nzbget": {"configured": False, "row": None},
        "/api/speedtest-tracker": {"configured": False, "url": "", "row": None},
        "/api/arr": {"configured": False, "rows": []},
        "/api/bindery": {"configured": False, "row": None},
        "/api/github": {"configured": False, "row": None},
        "/api/updates": {"configured": False, "row": None},
        "/api/image-updates": {"configured": False, "enabled": False, "hosts": []},
        "/api/plex": {"configured": False, "row": None},
        "/api/jellyfin": {"configured": False, "row": None},
        "/api/qbittorrent": {"configured": False, "row": None},
        "/api/calibre": {"configured": False, "row": None},
        "/api/music": {"configured": False, "row": None},
        "/api/session": {"setup_needed": False, "person": {"id": "p1", "name": "Ann", "role": "admin"}},  # signed in by default; short name keeps the header one line at 900px; sign-in checks override this
        "/api/people/public": {"items": [{"id": "p1", "name": "Sam", "colour": "#cc6633"}, {"id": "p2", "name": "Mia", "colour": "#3366cc"}]},
    }
    replies.update(overrides)

    def handle(route, request):
        path = urlparse(request.url).path
        if path.startswith("/api/icons/"):
            image = S.ICONS.get(path.rsplit("/", 1)[1])
            return route.fulfill(body=image, content_type="image/png") if image else route.fulfill(status=404, json={"detail": "not found"})
        if path.startswith("/api/history/"):
            window = (parse_qs(urlparse(request.url).query).get("range") or ["hour"])[0]
            if path == "/api/history/host":
                return route.fulfill(json=S.history("host", "node-host", "online", window))
            vmid = int(path.rsplit("/", 1)[1])
            vm = next((v for v in S.VMS if v["vmid"] == vmid), None)
            if vm is None:
                return route.fulfill(status=502, json={"detail": "Proxmox returned HTTP 500"})
            return route.fulfill(json=S.history("vm", vm["name"], vm["status"], window))
        if "/logs" in path:
            return route.fulfill(json={"host": "x", "container": "x", "tail": 150, "logs": S.LOGS})
        if request.method == "POST":
            body = request.post_data_json if request.post_data else None
            if actions is not None:
                actions.append((request.method, path, body))
            if path.startswith("/api/smarthome/"):
                if action_delay:
                    time.sleep(action_delay)
                return route.fulfill(json=S.smart_action(path.rsplit("/", 1)[1], body or {}))
            return route.fulfill(json={"ok": True})
        value = replies.get(path)
        if isinstance(value, tuple):
            status, body = value
            return route.fulfill(status=status, json={"detail": body})
        if value is None:
            return route.fulfill(status=404, json={"detail": "not found"})
        return route.fulfill(json=value)

    page.route("**/api/**", handle)


def new_page(browser, width, height, theme=None, touch=False):
    ctx = browser.new_context(viewport={"width": width, "height": height}, device_scale_factor=1, has_touch=touch)
    if theme:
        # try: the sandboxed host report frame (#181) has no storage; the theme is only for the dashboard page
        ctx.add_init_script(f"try {{ localStorage.setItem('homelab_theme', '{theme}') }} catch (e) {{}}")
    page = ctx.new_page()
    errors = []
    page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
    page.on("pageerror", lambda e: errors.append(str(e)))
    return ctx, page, errors


def open_folded(page, sid):
    """VMs, storage and clean-up start folded (#124): open one the way a person would, before reading or clicking in it."""
    if "collapsed" in (page.locator(f"#{sid}").get_attribute("class") or ""):
        page.locator(f"#{sid}").locator(".collapse-btn").click()
        page.evaluate("document.activeElement && document.activeElement.blur()")  # leave focus where it was


def overflow_of(page):
    return page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth")


def bookmarks_checks(browser, url):
    links_url, metrics_url = url, url + "#infrastructure"
    total = sum(len(g["links"]) for g in BOOKMARKS["groups"])

    # B1. Both tabs, both themes, desktop and phone. overview-dark, overview-light and phone-dark come from checks 1 to 3.
    for theme in ("dark", "light"):
        for size, width, height in (("", 1280, 900), ("-phone", 390, 844)):
            name = f"bookmarks{size}-{theme}"
            ctx, page, errors = new_page(browser, width, height, theme=theme)
            install_routes(page)
            page.goto(links_url)
            page.wait_for_selector("a.tile")
            page.wait_for_load_state("networkidle")
            check(f"{name}: every link is shown", page.locator("a.tile").count() == total)
            check(f"{name}: no horizontal page overflow", overflow_of(page) <= 0, f"overflow {overflow_of(page)}px")
            page.screenshot(path=str(SHOTS / f"{name}.png"), full_page=True)
            check(f"{name}: no console errors", not errors, "; ".join(errors)[:200])
            ctx.close()
    ctx, page, errors = new_page(browser, 390, 844, theme="light")
    install_routes(page)
    page.goto(metrics_url)
    page.wait_for_selector("text=vm_example_a", state="attached")
    open_folded(page, "vms")
    page.screenshot(path=str(SHOTS / "phone-light.png"), full_page=True)
    ctx.close()

    # B2. Which address opens which tab
    for tail, tab in (("", "bookmarks"), ("#bookmarks", "bookmarks"), ("#unknown", "bookmarks"), ("#settings", "settings"), ("#metrics", "metrics"), ("#infrastructure", "metrics"),
                      ("#top", "metrics"), ("#disks", "metrics"), ("#containers", "metrics")):
        ctx, page, errors = new_page(browser, 1280, 800, theme="dark")
        install_routes(page)
        page.goto(url + tail)
        page.wait_for_selector({"bookmarks": "a.tile", "metrics": "#vms-body .card", "settings": "#settings-view *"}[tab], state="attached")
        check(f"/{tail} opens {tab}", page.get_attribute(f"#tab-{tab}", "aria-current") == "page"
              and page.locator("nav.tabs [aria-current]").count() == 1
              and page.is_visible("#top") == (tab == "metrics") and page.is_visible("#links-view") == (tab == "bookmarks")
              and page.is_visible("#settings-view") == (tab == "settings"))
        if tail in ("#disks", "#containers"):
            try:  # the app retries the scroll until the section is in view (up to 30 s); wait for that position, not the first scroll
                page.wait_for_function("id => { const t = document.querySelector(id + ' h2').getBoundingClientRect().top; return t >= 100 && t < 800 && scrollY > 0; }", arg=tail, timeout=32000)
            except Exception:
                pass
            seen = page.evaluate("id => { const r = document.querySelector(id + ' h2').getBoundingClientRect(); return [r.top, scrollY]; }", tail)
            check(f"/{tail} shows that section once the data is in", 100 < seen[0] < 800 and seen[1] > 0, f"heading at {seen[0]:.0f}px, scrollY {seen[1]:.0f}, doc {page.evaluate('document.documentElement.scrollHeight')}px, innerHeight {page.evaluate('innerHeight')}")
        if tab != "settings":  # the sample server has no Settings data; settings_checks uses a real one
            check(f"/{tail}: no console errors", not errors, "; ".join(errors)[:200])
        ctx.close()

    # B2b. Tab switch, jump links, Back button
    ctx, page, errors = new_page(browser, 1280, 800, theme="dark")
    install_routes(page)
    page.goto(metrics_url)
    page.wait_for_selector("#vms-body .card", state="attached")
    open_folded(page, "vms")
    check("Bookmarks is first in the tab switch, /#infrastructure shows Infrastructure", page.locator("nav.tabs a:visible").all_inner_texts() == ["Bookmarks", "Infrastructure", "Jobs", "Services", "Family", "Settings"] and page.is_visible("#top") and not page.is_visible("#links-view"))
    check("Infrastructure tab is marked as current", page.get_attribute("#tab-metrics", "aria-current") == "page")
    page.keyboard.press("/")
    check("/ does nothing new on Metrics", page.evaluate("document.activeElement === document.body"))
    page.locator("#disks-body tbody tr").first.click()
    page.click("#tab-bookmarks")
    page.wait_for_selector("a.tile")
    check("tab click opens Bookmarks at /#bookmarks", page.url.endswith("#bookmarks") and not page.is_visible("#top"))
    check("open disk panel closes with the tab switch", not page.is_visible("#disk-drawer"))
    check("Bookmarks hides Metrics controls", not any(page.is_visible(s) for s in ("nav.sections", "#filter", "#status", "#refresh-btn")))
    page.go_back()
    page.wait_for_selector("#top")
    check("Back returns to Metrics with its controls", page.is_visible("#top") and all(page.is_visible(s) for s in ("nav.sections", "#filter", "#status", "#refresh-btn")))
    page.locator("nav.sections a", has_text="Containers").click()
    check("Jump to link stays on Metrics", page.is_visible("#top") and page.url.endswith("#containers"))
    page.click("#tab-bookmarks")
    page.go_back()
    page.wait_for_timeout(200)
    box = page.locator("#containers").bounding_box()
    check("Back to a section link shows that section below the header", 100 <= box["y"] < 800, f"y={box['y']}")
    for width in (1280, 900, 390):
        page.set_viewport_size({"width": width, "height": 800})
        page.locator("nav.sections a", has_text="Disks").click()
        page.wait_for_timeout(100)
        gap = page.evaluate("""() => {
            const header = document.querySelector("header.top"), stuck = getComputedStyle(header).position === "sticky";
            return document.querySelector("#disks h2").getBoundingClientRect().top - (stuck ? header.offsetHeight : 0);
        }""")
        check(f"{width}px: Jump to shows the section heading, not under the header", 0 <= gap < 60, f"gap {gap:.0f}px")
    check("tabs: no console errors", not errors, "; ".join(errors)[:200])
    ctx.close()

    # B3. Link attributes, search and keyboard
    ctx, page, errors = new_page(browser, 1280, 800, theme="dark")
    install_routes(page)
    ctx.route("http://192.0.2.20:8080/**", lambda route: route.fulfill(body="opened"))
    page.goto(links_url)
    page.wait_for_selector("a.tile")
    attrs = page.eval_on_selector_all("a.tile", "els => els.map(a => [a.target, a.rel, new URL(a.href).protocol])")
    check("links open in a new tab with noopener noreferrer", all(a[:2] == ["_blank", "noopener noreferrer"] and a[2] in ("http:", "https:") for a in attrs))
    page.keyboard.press("/")
    check("/ focuses the search box without typing it", page.evaluate("document.activeElement.id") == "link-search" and page.input_value("#link-search") == "")
    page.keyboard.type("BOOK")
    check("search matches name and purpose, any letter case", page.locator("a.tile").count() == 1 and "Example books" in page.inner_text("a.tile"))
    check("search shows how many match", "1 of 5" in page.inner_text("#links-view"))
    with ctx.expect_page() as opened:
        page.keyboard.press("Enter")
    opened.value.wait_for_url("http://192.0.2.20:8080/")
    check("Enter opens the first match in a new tab", opened.value.evaluate("window.opener === null") and page.url == links_url)
    opened.value.close()
    page.keyboard.press("Tab")
    # The "Use fallback addresses" switch sits between the search box and Theme (its order on screen), so Tab lands on it first.
    check("Tab from the search box reaches the fallback switch", page.evaluate("document.activeElement.id") == "use-fallback")
    page.keyboard.press("Tab")
    check("Tab from the fallback switch reaches Theme, then the first link", page.evaluate("document.activeElement.id") == "theme-btn")
    page.keyboard.press("Tab")
    check("focused link has a visible ring", page.evaluate("document.activeElement.matches('a.tile') && getComputedStyle(document.activeElement).outlineStyle") == "solid")
    page.fill("#link-search", "192.0.2.30")
    check("search finds addresses, in links and background services", page.locator("a.tile").count() == 1 and page.locator(".apis div").count() == 2)
    page.fill("#link-search", "no such thing")
    check("no match says so", "No links match" in page.inner_text("#links-view"))
    page.focus("#link-search")
    page.keyboard.press("Escape")
    check("Esc clears the search", page.input_value("#link-search") == "" and page.locator("a.tile").count() == total)
    page.keyboard.press("Enter")
    page.wait_for_timeout(200)
    check("Enter with an empty search opens nothing", len(ctx.pages) == 1)
    check("search: no console errors", not errors, "; ".join(errors)[:200])
    ctx.close()

    # B4. No bookmarks yet, and a broken file. Metrics keeps working in both.
    broken = (500, "bookmarks.json is not valid JSON (line 7). Fix the file and reload. The Infrastructure tab is not affected.")
    for label, reply, text in (
        ("no file", {"groups": [], "services": []}, "No bookmarks yet"),
        ("broken file", broken, "Bookmarks could not be loaded. bookmarks.json is not valid JSON (line 7). Fix the file"),
        ("odd reply", {"hello": 1}, "unexpected reply"),
    ):
        ctx, page, errors = new_page(browser, 1280, 800, theme="dark")
        install_routes(page, overrides={"/api/bookmarks": reply})
        page.goto(links_url)
        page.wait_for_selector(f"#links-view >> text={text.split('.')[0]}")
        check(f"{label}: Bookmarks says so", text in page.inner_text("#links-view"))
        page.click("#tab-metrics")
        page.wait_for_selector("#vms-body .card", state="attached")
        open_folded(page, "vms")
        check(f"{label}: Metrics is not affected", page.locator("#vms-body .card").count() == 4 and "Updated" in page.inner_text("#status"))
        ctx.close()

    # B5. Text from the file is shown as text, and only http(s) links are made
    evil = "<img src=x onerror=\"window.__xss=1\">"
    hostile = {"groups": [{"name": evil, "links": [
        {"name": evil, "note": evil, "url": "http://192.0.2.1/" + "long" * 60, "mark": "<b>"},
        {"name": "Script link", "note": "", "url": "javascript:window.__xss=1", "mark": "SL"}]}],
        "services": [{"name": evil, "note": evil, "address": evil}]}
    ctx, page, errors = new_page(browser, 390, 844, theme="dark")
    install_routes(page, overrides={"/api/bookmarks": hostile})
    page.goto(links_url)
    page.wait_for_selector("a.tile")
    check("hostile bookmark text is literal", page.locator("#links-view img").count() == 0 and "<img src=x" in page.inner_text("a.tile"))
    check("hostile bookmark runs no script", page.evaluate("window.__xss === undefined"))
    check("a non-http address gets no link and is named", page.locator("a.tile").count() == 1 and "Script link" in page.inner_text("#links-view .notice"))
    check("long text does not widen the phone page", overflow_of(page) <= 0, f"overflow {overflow_of(page)}px")
    ctx.close()

    status_and_icon_checks(browser, links_url)


def tile(page, name):
    return page.locator("a.tile", has=page.get_by_text(name, exact=True))


def faces(page, name):
    """The icon boxes of a tile that can be seen: class and image address."""
    return tile(page, name).locator(".mark").evaluate_all(
        "els => els.filter(el => el.offsetWidth).map(el => [el.className.trim().split(/\\s+/).join(' '), el.querySelector('img')?.src.split('/').pop() || el.textContent])")


def status_and_icon_checks(browser, url):
    colour, white, blue, full = S.ICONS

    # B6. Status: words and shape, not only colour
    ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
    install_routes(page)
    page.goto(url)
    page.wait_for_selector("a.tile")
    for name, text in (("Example games", "Online"), ("Example downloads", "Not answering"), ("Example router", "Not checked")):
        check(f"status says {text}", tile(page, name).locator(".st").inner_text() == text)
    shapes = [tile(page, name).locator(".st i").evaluate("el => { const c = getComputedStyle(el); return c.borderRadius + c.borderTopWidth; }")
              for name in ("Example games", "Example downloads", "Example router")]
    check("the three statuses have three shapes", len(set(shapes)) == 3, str(shapes))
    check("background services show their status", page.locator(".apis .st").all_inner_texts() == ["Online", "Not answering"])

    # B7. Icons: built-in, uploaded, theme pair, backing, missing file
    page.wait_for_load_state("networkidle")
    check("built-in icon is drawn", tile(page, "Example games").locator("svg use").evaluate("el => el.getBBox().width > 10"))
    check("letters when there is no icon", faces(page, "Example photos") == [["mark", "Ph"]], str(faces(page, "Example photos")))
    check("a coloured icon gets a light background", faces(page, "Example home hub") == [["mark on-light", colour]], str(faces(page, "Example home hub")))
    check("an almost white icon gets a dark background", faces(page, "Example hypervisor") == [["mark on-dark", white]], str(faces(page, "Example hypervisor")))
    check("an icon that fills its square gets no border", faces(page, "Example player") == [["mark fill", full]], str(faces(page, "Example player")))
    check("dark theme shows the dark icon", faces(page, "Example books") == [["mark for-dark on-dark", white]], str(faces(page, "Example books")))
    page.click("#theme-btn")
    check("light theme shows the other icon", faces(page, "Example books") == [["mark for-light on-dark", blue]], str(faces(page, "Example books")))
    check("status and icons: no console errors", not errors, "; ".join(errors)[:200])
    ctx.close()
    for scheme, icon in (("dark", white), ("light", blue)):
        ctx = browser.new_context(color_scheme=scheme)
        page = ctx.new_page()
        install_routes(page)
        page.goto(url)
        page.wait_for_selector("a.tile")
        check(f"no theme chosen, system is {scheme}: the matching icon shows", [f[1] for f in faces(page, "Example books")] == [icon], str(faces(page, "Example books")))
        ctx.close()

    # B8. Refresh: new results come in without a reload, focus stays, old results are not shown as current
    changed = json.loads(json.dumps(BOOKMARKS))
    changed["groups"][0]["links"][0].update(status="down", icon="e" * 32 + ".png")
    ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
    install_routes(page)
    page.goto(url)
    page.wait_for_selector("a.tile")
    tile(page, "Example music").focus()
    install_routes(page, overrides={"/api/bookmarks": changed})
    page.evaluate("refreshStatus()")
    page.wait_for_function("document.querySelector('a.tile .st').textContent === 'Not answering'")
    check("a new status shows without a reload", True)
    check("the focused link keeps the focus", page.evaluate("document.activeElement.textContent").find("Example music") >= 0)
    page.wait_for_function("""() => {
        const t = [...document.querySelectorAll('a.tile')].find(a => a.textContent.includes('Example games'));
        return !!t && !t.querySelector('.mark img');
    }""")
    check("a missing icon file falls back to the letters", faces(page, "Example games") == [["mark", "EG"]], str(faces(page, "Example games")))
    install_routes(page, overrides={"/api/bookmarks": (500, "server trouble")})
    page.evaluate("refreshStatus()")
    page.wait_for_selector("#links-view .notice")
    check("a failed refresh keeps the links", page.locator("a.tile").count() == 11 and "last list that worked" in page.inner_text("#links-view .notice"))
    check("a failed refresh shows no old status as current", set(page.locator(".st").all_inner_texts()) == {"Not checked"})
    ctx.close()


def compact_checks(browser, url):
    """Compact view, the address button, status shapes, and hidden groups."""
    # C1. Compact tiles: one info button per link, status shapes, and the address on demand
    ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
    compact = json.loads(json.dumps(BOOKMARKS))
    compact["display"] = "compact"
    install_routes(page, overrides={"/api/bookmarks": compact})
    page.goto(url)
    page.wait_for_selector("#links-view.compact a.tile")
    total = sum(len(g["links"]) for g in compact["groups"])
    check("compact: every link is shown", page.locator("a.tile").count() == total)
    check("compact: one address button per link", page.locator(".tile-wrap button[aria-label^='Address of ']").count() == total)
    check("compact: no horizontal page overflow", overflow_of(page) <= 0, f"overflow {overflow_of(page)}px")
    check("compact: the address is hidden until asked", not page.locator(".addrpop").first.is_visible())
    info = page.get_by_role("button", name="Address of Example books", exact=True)
    info.click()
    pop = page.locator(".tile-wrap", has=info).locator(".addrpop")
    check("compact: the address button shows the address", pop.is_visible() and pop.locator(".mono").inner_text().strip() == page.evaluate("shownAddress(bookmarks.groups.flatMap(g => g.links).find(l => l.name === 'Example books').url)"))
    check("compact: the address button says it is open", info.get_attribute("aria-expanded") == "true")
    page.evaluate("renderBookmarks()")
    info = page.get_by_role("button", name="Address of Example books", exact=True)
    pop = page.locator(".tile-wrap", has=info).locator(".addrpop")
    check("compact: an open address stays open after the status refresh", pop.is_visible())
    copy = pop.locator(".copy")
    copy.click()
    page.wait_for_function("[...document.querySelectorAll('.addrpop .copy')].some(b => b.textContent !== 'Copy')")
    check("compact: Copy says Copied on a secure page", copy.inner_text() == "Copied" and not errors, f"{copy.inner_text()}; {errors}")
    info.click()
    check("compact: a second click closes the address", not pop.is_visible() and info.get_attribute("aria-expanded") == "false")
    info.click()
    page.keyboard.press("Escape")
    check("compact: Escape closes the address, focus stays on the button", not pop.is_visible() and page.evaluate("document.activeElement.classList.contains('info')"))
    page.hover("a.tile >> nth=0")
    check("compact: hovering a tile does not open its address", page.locator(".tile-wrap.open").count() == 0 and not page.locator(".addrpop").first.is_visible())
    page.screenshot(path=str(SHOTS / "compact-dark.png"), full_page=True)
    check("compact: no console errors", not errors, "; ".join(errors)[:200])
    ctx.close()

    # C1b. Copy over plain http, on a name that is not localhost: the selection fallback is used
    ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
    install_routes(page, overrides={"/api/bookmarks": compact})
    page.goto(url.replace("127.0.0.1", "dashboard.test"))
    page.wait_for_selector("#links-view.compact a.tile")
    check("compact over plain http: the page is not a secure page", page.evaluate("!window.isSecureContext"))
    info = page.get_by_role("button", name="Address of Example books", exact=True)
    info.click()
    copy = page.locator(".tile-wrap", has=info).locator(".copy")
    copy.click()
    page.wait_for_function("[...document.querySelectorAll('.addrpop .copy')].some(b => b.textContent !== 'Copy')")
    check("compact over plain http: Copy says Copied", copy.inner_text() == "Copied", copy.inner_text())
    check("compact over plain http: no page errors", not errors, "; ".join(errors)[:200])
    ctx.close()

    # C1c. Touch: a tap opens the address, a second tap closes it
    ctx, page, errors = new_page(browser, 390, 844, theme="dark", touch=True)
    install_routes(page, overrides={"/api/bookmarks": compact})
    page.goto(url)
    page.wait_for_selector("#links-view.compact a.tile")
    info = page.get_by_role("button", name="Address of Example books", exact=True)
    info.tap()
    pop = page.locator(".tile-wrap", has=info).locator(".addrpop")
    check("compact touch: a tap opens the address", pop.is_visible())
    info.tap()
    check("compact touch: a second tap closes it", not pop.is_visible())
    check("compact touch: no console errors", not errors, "; ".join(errors)[:200])
    ctx.close()

    # C2. Status shapes: circle online, square not answering, ring not checked
    ctx, page, errors = new_page(browser, 1280, 900, theme="light")
    install_routes(page, overrides={"/api/bookmarks": compact})
    page.goto(url)
    page.wait_for_selector("#links-view.compact a.tile")
    check("compact: a down link has the square", tile(page, "Example downloads").locator(".sdot.down i").count() == 1)
    check("compact: an unchecked link has the ring", tile(page, "Example router").locator(".sdot.off i").count() == 1)
    check("compact: an online link has the circle", tile(page, "Example music").locator(".sdot:not(.down):not(.off) i").count() == 1)
    ring_bg = tile(page, "Example router").locator(".sdot").evaluate("e => getComputedStyle(e).backgroundColor")
    check("compact: the not-checked ring has no fill behind it", ring_bg in ("rgba(0, 0, 0, 0)", "transparent"), ring_bg)
    check("compact: status words for screen readers", "Not answering" in tile(page, "Example downloads").inner_text())
    for name in ("Example music", "Example downloads", "Example router"):
        box = tile(page, name).locator(".sdot i").bounding_box()
        check(f"compact: {name} shape is square", box is not None and abs(box["width"] - box["height"]) < 1, str(box))
    ctx.close()

    # C3. Hidden group: its links are not shown, Manage groups leads to Settings
    hidden = json.loads(json.dumps(BOOKMARKS))
    hidden_name = hidden["groups"][0]["name"]
    hidden_links = [link["name"] for link in hidden["groups"][0]["links"]]
    hidden["groups"][0]["shown"] = False
    shown_total = sum(len(g["links"]) for g in hidden["groups"][1:])
    ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
    settings_reply = {"revision": "hidden-test", "data": hidden, "view": hidden, "has_previous": False, "error": None}
    install_routes(page, overrides={"/api/bookmarks": hidden, "/api/bookmarks/settings": settings_reply,
                                    "/api/config/settings": {"store_ok": True, "error": "", "items": []},
                                    "/api/config/secrets": {"store_ok": True, "error": "", "items": []}})
    page.goto(url)
    page.wait_for_selector("a.tile")
    check("hidden group: its links are not shown", page.locator("a.tile").count() == shown_total and not any(tile(page, n).count() for n in hidden_links))
    check("hidden group: Manage groups link is there", page.get_by_role("link", name="Manage groups").count() == 1)
    page.get_by_role("link", name="Manage groups").click()
    page.wait_for_selector("#settings-view *")
    switch = page.get_by_role("switch", name=f"Show {hidden_name} on Bookmarks")
    switch.wait_for()
    check("hidden group: Settings shows the Shown switch off", switch.count() == 1 and switch.is_checked() is False)
    check("hidden group: no console errors", not errors, "; ".join(errors)[:200])
    ctx.close()

    # C4. All groups hidden says so
    everything_hidden = json.loads(json.dumps(BOOKMARKS))
    for g in everything_hidden["groups"]:
        g["shown"] = False
    everything_hidden["services"] = []  # services are not in a group, so they would still be shown
    ctx, page, errors = new_page(browser, 390, 844, theme="light")
    install_routes(page, overrides={"/api/bookmarks": everything_hidden})
    page.goto(url)
    page.wait_for_selector("#links-view")
    page.wait_for_selector("text=All groups are hidden")  # the notice comes after the bookmarks load (#218 race)
    check("all groups hidden: the page says so", "All groups are hidden" in page.locator("#links-view").text_content())
    ctx.close()


def host_report_frame_checks(browser):
    """Full report (#336 follow-up): the "Full report" frame in Hourly checks shows the copied report from the real app, with the
    app's own response headers (not a stub). The frame is same-origin (sandbox allow-same-origin), so same-origin framing must be allowed."""
    folder = tempfile.TemporaryDirectory()
    root = pathlib.Path(folder.name)
    (root / "last-status.json").write_text(json.dumps({"checked": int(time.time()) - 900, "hosts": {"pi-01": [], "pihole2": ["sensor offline"]}}), encoding="utf-8")
    (root / "report").mkdir()
    (root / "report" / "index.html").write_text("<!doctype html><html><body><h1>Sample host report</h1><p>No scripts run here.</p></body></html>", encoding="utf-8")
    saved = os.environ.get("HOST_REPORT_DIR")
    os.environ["HOST_REPORT_DIR"] = str(root)
    site = None
    try:
        site = RealApp()
        ctx, page, errors = signed_in_page(site, browser, 1280, 900, theme="dark")
        page.goto(site.url + "#infrastructure")
        page.wait_for_function("document.querySelector('#hosthealth-full') && !document.querySelector('#hosthealth-full').hidden", timeout=15000)
        page.locator("#hosthealth-full > summary").click()
        shown = False
        try:
            page.frame_locator("#hosthealth-frame").locator("h1", has_text="Sample host report").wait_for(state="visible", timeout=8000)
            shown = True
        except Exception:
            pass
        check("hourly full report: the copied report shows inside its frame", shown, "; ".join(e for e in errors if "503" not in e)[:200])
        # The test app has no Proxmox, so its /api/vms, /api/disks and similar answer 503; that is expected here.
        real = [e for e in errors if not e.startswith("Failed to load resource: the server responded with a status of 503")]
        check("hourly full report: no console errors (the 503s from the Proxmox-less test app are ignored)", not real, "; ".join(real)[:200])
        ctx.close()
    finally:
        if site is not None:
            site.stop()
        if saved is None:
            os.environ.pop("HOST_REPORT_DIR", None)
        else:
            os.environ["HOST_REPORT_DIR"] = saved
        folder.cleanup()


class RealApp:
    """The real app in a new empty folder, with fast status checks. Nothing outside this computer is contacted."""

    def __init__(self, with_settings=False):
        self.folder = tempfile.TemporaryDirectory()
        self.file = pathlib.Path(self.folder.name) / "bookmarks.json"
        settings = Settings(pve_host="", pve_node="", pve_token_id="", pve_token_secret="", pve_verify_ssl=True, podman_hosts={})

        def targets():
            view = load_bookmarks(self.file)
            return {k for k in map(status_key, [*(link for g in view["groups"] for link in g["links"]), *view["services"]]) if k}

        folder = pathlib.Path(self.folder.name)
        # With settings: the Settings tab saves to databases in the temp folder, never next to app.py.
        saved_env = {k: os.environ.get(k) for k in ("CONFIG_DB", "SECRETS_DB")}
        if with_settings:
            os.environ["CONFIG_DB"] = str(folder / "config.db")
            os.environ["SECRETS_DB"] = str(folder / "secrets.db")
        try:
            app = create_app(settings, bookmarks_file=self.file, people_file=folder / "people.json",
                             chores_file=folder / "chores.json", events_file=folder / "events.json", smarthome_file=folder / "smarthome.json",
                             alert_history_file=folder / "alert_history.jsonl",
                             changes_file=folder / "changes.json",
                             jobs_file=folder / "backup_jobs.json", job_status_file=folder / "job-status.json",
                             status_checker=StatusChecker(targets, interval=0.3))
        finally:
            for key, value in saved_env.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
        self.socket = socket.create_server(("127.0.0.1", 0))
        self.url = f"http://127.0.0.1:{self.socket.getsockname()[1]}"
        self.server = uvicorn.Server(uvicorn.Config(app, log_level="warning"))
        self.thread = threading.Thread(target=self.server.run, kwargs={"sockets": [self.socket]}, daemon=True)
        self.thread.start()
        while not self.server.started:
            time.sleep(0.05)
        # One admin, signed in, so Settings and People work as they would for the owner.
        person = PeopleStore(pathlib.Path(self.folder.name) / "people.json").add("Owner", "#336699", "1234", True)
        reply = httpx.post(f"{self.url}/api/session", json={"id": person["id"], "pin": "1234"}, headers={"Origin": self.url})
        self.token = reply.cookies["homelab_session"]

    def data(self):
        return json.loads(self.file.read_text(encoding="utf-8"))

    def stop(self):
        self.server.should_exit = True
        self.thread.join(10)
        self.folder.cleanup()


def signed_in_page(site, browser, *args, **kw):
    ctx, page, errors = new_page(browser, *args, **kw)
    ctx.add_cookies([{"name": "homelab_session", "value": site.token, "url": site.url}])
    return ctx, page, errors


def wait_containers(page):
    """Waits for the container rows. Running containers are a count until Show all (#124), so this opens the full list when there is one."""
    page.wait_for_function("document.querySelector('#ct-sub').textContent.trim() !== ''")
    if page.locator("#ct-body button", has_text="Show all").count():
        page.locator("#ct-body button", has_text="Show all").first.click()
    page.wait_for_selector("#ct-body tbody tr:not(.group-row)")


def search_checks(browser, url):
    """The one search box (Ctrl K): grouped results, jumping, a hidden section, no match, names with HTML. Sample data only."""
    twin = {"id": "a1", "name": "app_twin <img src=x onerror=alert(1)>", "image": "localhost/app_twin", "status": "running", "ports": [], "cpu": 0, "mem_pct": 1, "mem_usage": "1MB / 8GB"}
    hosts = {"hosts": [{"host": name, "host_ip": ip, "ok": True, "error": None, "containers": [{**twin, "host": name, "host_ip": ip}]}
                       for name, ip in (("container-host-a", "192.0.2.10"), ("container-host-b", "192.0.2.11"))]}
    for name, width, height in (("search", 1280, 900), ("search-phone", 390, 844)):
        ctx, page, errors = new_page(browser, width, height, theme="dark")
        install_routes(page, overrides={"/api/containers": hosts})
        posts = []
        page.on("request", lambda request: posts.append(request.url) if request.method != "GET" else None)
        page.goto(url + "#infrastructure")
        page.wait_for_selector("#vms-body .card", state="attached")  # VMs start open now (#140)
        page.wait_for_function("document.querySelector('#ct-sub').textContent.includes('running')")
        # running containers are not rows by default, so this section starts folded; fold it if it opened
        if "collapsed" not in (page.locator("#containers").get_attribute("class") or ""):
            page.locator("#containers .collapse-btn").click()
        asked = []
        page.on("request", lambda request: asked.append(request.url) if "/api/" in request.url else None)
        if width > 500:
            page.keyboard.press("Control+k")
        else:
            page.click("#search-btn")
        page.wait_for_selector("#search-dialog[open]")
        box = page.locator("#search-all")
        box.fill("zzz-nothing")
        check(f"{name}: no match is said", "No matches" in page.inner_text("#search-note") and page.locator(".search-hit").count() == 0)
        box.fill("app_twin")
        rows = page.locator(".search-hit")
        check(f"{name}: the same name on two hosts gives two results, HTML shown as text", rows.count() == 2 and "<img" in rows.first.inner_text()
              and "container-host-b" in rows.nth(1).inner_text() and page.locator("#search-dialog img").count() == 0)
        check(f"{name}: no horizontal overflow", overflow_of(page) <= 0 and page.evaluate("(d => d.scrollWidth <= d.clientWidth)(document.getElementById('search-dialog'))"))
        page.screenshot(path=str(SHOTS / f"{name}.png"))
        page.keyboard.press("ArrowDown")
        page.keyboard.press("Enter")
        found = page.locator("#ct-body tr.found")
        check(f"{name}: Enter opens the hidden section and marks the chosen one", not page.is_visible("#search-dialog") and found.count() == 1
              and found.is_visible() and "container-host-b" in found.inner_text())
        page.click("#search-btn")
        box.fill("vm_example_a")
        check(f"{name}: results are grouped", page.locator(".search-group").all_text_contents()[0] == "VMs")
        page.keyboard.press("Escape")
        check(f"{name}: Esc closes the search", not page.is_visible("#search-dialog"))
        page.click("#tab-bookmarks")
        page.click("#search-btn")
        box.fill("vm_example_a")
        rows.first.click()
        check(f"{name}: a VM result jumps to its tab and card", page.is_visible("#vms") and "vm_example_a" in page.inner_text("#vms-body .card.found"))
        check(f"{name}: searching changes nothing on a host", not posts, "; ".join(posts)[:200])
        check(f"{name}: no console errors", not errors, "; ".join(errors)[:200])
        ctx.close()


def backups_checks(browser, url):
    """The Backups tab: results, filters and what it says when there is no list. Sample data only."""
    def job(name, kind, state, words, source=None, **more):
        return {"name": name, "kind": kind, "source": source, "what": "Sample job.", "runs_on": "services host", "schedule": "Daily 03:50",
                "destination": "NAS backup share", "note": "", "items": [], "state": state, "words": words, "age": None, **more}
    listed = [job("Health checks", "automation", "not_checked", "Not checked", items=[{"name": "Image clean-up", "schedule": "Sunday 04:00", "note": ""}]),
              job("Proxy config backup", "backup", "not_checked", "Not checked"),
              job("VM backups", "backup", "failed", "Failed: 1 of 6 VMs", "sample-vm-backups", age=7200, schedule="sun 01:00",
                  retention="Keep 1 weekly", next_run=1798333200, last_run={"age": 90000, "words": "failed"}),
              job("Photo library backup", "backup", "ok", "OK", age=3600, result="1.2 GB copied"),
              job("Weekly tidy-up", "automation", "ok", "OK: 2 of 2", age=7200, items=[
                  {"name": name, "schedule": "Sunday 05:00", "note": "", "state": "ok", "words": "OK", "result": "done", "age": 7200}
                  for name in ("Old logs", "Temporary files")])]
    for name, width, height, theme in (("backups", 1280, 900, "dark"), ("backups-light", 1280, 900, "light"), ("backups-phone", 390, 844, "dark")):
        ctx, page, errors = new_page(browser, width, height, theme=theme)
        install_routes(page, overrides={"/api/jobs": {"configured": True, "error": None, "jobs": listed}})
        page.goto(url + "#backups")
        page.wait_for_selector(".job")
        first = page.locator(".job").first.inner_text()
        check(f"{name}: the failed job comes first, with schedule, retention, last and next run",
              all(t in first for t in ("VM backups", "Failed: 1 of 6 VMs", "sun 01:00", "Keep 1 weekly", "25 h ago, failed")) and "Not read" not in first)
        check(f"{name}: a job without a source says Not checked, never OK", "Not checked" in page.locator(".job", has_text="Proxy config").inner_text()
              and "green" not in page.locator(".job", has_text="Proxy config").get_attribute("class"))
        looks = page.evaluate("""() => {
            const probe = document.body.appendChild(document.createElement('i'));
            probe.style.color = 'var(--good)';
            const good = getComputedStyle(probe).color;
            probe.remove();
            return [...document.querySelectorAll('.job')].map(j => [j.querySelector('h3').textContent,
              getComputedStyle(j).borderTopColor === good, getComputedStyle(j.querySelector('.svc-state')).backgroundColor === good]);
        }""")
        check(f"{name}: only the jobs that ran OK have a green edge and badge",
              sorted(n for n, edge, badge in looks if edge and badge) == ["Photo library backup", "Weekly tidy-up"]
              and not any(edge or badge for n, edge, badge in looks if n not in ("Photo library backup", "Weekly tidy-up")), str(looks))
        check(f"{name}: no horizontal page overflow", overflow_of(page) <= 0, f"overflow {overflow_of(page)}px")
        check(f"{name}: every tab label fits its tab", page.evaluate("[...document.querySelectorAll('nav.tabs a')].every(a => a.scrollWidth <= a.clientWidth)"))
        page.screenshot(path=str(SHOTS / f"{name}.png"), full_page=True)
        page.get_by_role("button", name="Automations (2)").click()
        check(f"{name}: a filter chip shows only its jobs", page.locator(".job").count() == 2 and "Image clean-up" in page.text_content("#backups-view"))
        page.get_by_role("button", name="Missed (0)").click()
        check(f"{name}: Missed says it is not detected", "not detected" in page.inner_text("#backups-view .empty"))
        check(f"{name}: no console errors", not errors, "; ".join(errors)[:200])
        ctx.close()
    watched = [job("Proxy config backup", "backup", "failed", "Failed", age=600, result="no space <b>left</b>"),
               job("Checks", "automation", "missed", "Missed: 1 of 2", result="", items=[
                   {"name": "Image clean-up", "schedule": "Sunday 04:00", "note": "", "state": "missed", "words": "Missed", "result": "done", "age": 900000},
                   {"name": "Health check", "schedule": "Daily 04:10", "note": "", "state": "ok", "words": "OK", "result": "fine", "age": 3600}]),
               job("Podman update", "automation", "off", "Turned off by owner", result=""),
               job("Mixed checks", "automation", "ok", "OK: 1 of 2", result="", age=600, items=[
                   {"name": "Disk check", "schedule": "Daily 04:20", "note": "", "state": "ok", "words": "OK", "result": "fine", "age": 600},
                   {"name": "Old sync", "schedule": "Daily 04:30", "note": "", "state": "off", "words": "Off", "result": "", "age": None}])]
    for name, problem in (("job-results", None), ("job-results-old", "The job status file is old: last written 5 hours ago")):
        ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
        install_routes(page, overrides={"/api/jobs": {"configured": True, "error": None, "jobs": watched,
                                                      "status_read": not problem, "status_problem": problem}})
        page.goto(url + "#infrastructure")
        page.wait_for_selector("#attention-block .attn .items:has-text('item')")
        page.click("#attention-block button.info-tip")  # the i button lists every item (#286)
        page.wait_for_selector("#attention-modal:not([hidden])")
        strip = page.inner_text("#attention-list")
        page.keyboard.press("Escape")
        check(f"{name}: failed and missed jobs are under Needs attention", "Checks / Image clean-up missed its run" in strip and "Health check" not in strip)
        page.click("#attention-block button.info-tip")
        page.wait_for_selector("#attention-modal:not([hidden])")
        page.locator("#attention-list a", has_text="Open Jobs").first.click()  # a job item must land on the Backups tab (#299 review)
        page.wait_for_selector("#backups-view:visible")
        check(f"{name}: the job link lands on the Backups tab, where the job is", page.locator("#backups-view .job").count() > 0)
        check(f"{name}: a status file that is not updated is said so", ("Backup job results not updated" in strip) == bool(problem))
        page.goto(url + "#backups")
        page.wait_for_selector(".job")
        shown = page.inner_text("#backups-view")
        check(f"{name}: the file's words are plain text, with each item's result", "no space <b>left</b>" in shown and "Missed · done" in shown and "OK · fine" in shown)
        check(f"{name}: a group whose other items are OK, with one item off, is green (#289)",
              "green" in page.locator(".job", has_text="Mixed checks").get_attribute("class"))
        check(f"{name}: a switched-off job has a neutral badge and is not under Needs attention",
              "Turned off by owner" in page.inner_text(".job.off .svc-state") and "Podman" not in strip)
        check(f"{name}: the page says when the file is old", ("Those jobs show Not checked" in shown) == bool(problem))
        check(f"{name}: no console errors", not errors, "; ".join(errors)[:200])
        ctx.close()
    ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
    install_routes(page)
    page.goto(url + "#backups")
    page.wait_for_selector("#backups-view .blank")
    check("backups: with no list the tab says how to add one", "backup_jobs.example.json" in page.inner_text("#backups-view"))
    ctx.close()


def vm_host_backup_checks(browser, url):
    """Backups are matched on host and VM ID (#54): the same VM ID on two hosts is two VMs, and a host
    whose backups cannot be read makes its VMs unknown, never OK. Sample data only, two fake hosts."""
    def vm(vmid, name, host=None):
        row = {"vmid": vmid, "name": name, "status": "running", "cpu": 0.5, "mem": 2, "maxmem": 8, "uptime": 4000,
               "mem_source": "proxmox", "mem_stale": False, "mem_age": None}
        return {**row, "host": host} if host else row

    def backup(vmid, state, host=None, age=None):
        return {"vmid": vmid, "host": host, "state": state, "age": age, "failed_age": None, "running": False}

    vms = [vm(101, "vm_main"), vm(101, "vm_two", "node-a"), vm(205, "vm_node_a_b", "node-a"), vm(301, "vm_node_b", "node-b")]
    backups = {"items": [
        backup(101, "ok", None, 3600),            # main host's 101: OK
        backup(101, "none", "node-a"),              # node-a's 101 has no backup: must not borrow the main host's OK
        backup(205, "ok", "node-a", 7200),
        backup(301, "ok", None, 3600),            # main host's 301 is OK
        backup(None, "unknown", "node-b"),          # node-b cannot be read: its 301 is unknown, not the main host's OK
    ]}
    ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
    install_routes(page, overrides={"/api/vms": vms, "/api/backups": backups})
    page.goto(url + "#vms")
    page.wait_for_selector("#vms-body .backup")
    words = page.evaluate("""(name) => {
        const els = [...document.querySelectorAll('#vms-body *')].filter(el => el.innerText && el.innerText.includes(name)
            && el.querySelectorAll('.backup').length === 1);
        els.sort((a, b) => a.innerText.length - b.innerText.length);
        return els.length ? els[0].querySelector('.backup').textContent : null;
    }""", "vm_main")
    check("vm-host-backups: the main host's VM shows its own backup", words is not None and "old" in words, str(words))
    for name, want, bad in (("vm_two", "No backup found", "old"), ("vm_node_a_b", "old", "unknown"), ("vm_node_b", "Backup state unknown", " old")):
        shown = page.evaluate("""(name) => {
            const els = [...document.querySelectorAll('#vms-body *')].filter(el => el.innerText && el.innerText.includes(name)
                && el.querySelectorAll('.backup').length === 1);
            els.sort((a, b) => a.innerText.length - b.innerText.length);
            return els.length ? els[0].querySelector('.backup').textContent : null;
        }""", name) or ""
        check(f"vm-host-backups: {name} shows its own host's backup state", want in shown and bad not in shown, shown)
    check("vm-host-backups: no console errors", not errors, "; ".join(errors)[:200])
    ctx.close()


def alert_history_checks(browser, url):
    """Issue #63: Settings > Down alerts shows the last 30 days, with the summary, filters and failed sends with their reason. Sample data only."""
    site = RealApp()
    # The strip only names services that still have a bookmark and are not answering (nothing listens on port 9).
    site.file.write_text(json.dumps({"groups": [{"name": "Sample", "links": [
        {"name": name, "url": f"http://127.0.0.1:9/{name.lower()}", "check": True} for name in ("Plex", "Pi-hole")]}], "services": []}), encoding="utf-8")
    AlertHistory(pathlib.Path(site.folder.name) / "alert_history.jsonl").record("Plex", "down", False, "ntfy refused the message (HTTP 500)")
    AlertHistory(pathlib.Path(site.folder.name) / "alert_history.jsonl").record("Jellyfin", "recovered", True)
    AlertHistory(pathlib.Path(site.folder.name) / "alert_history.jsonl").record("Pi-hole", "down", True)
    for width, label in ((1100, "desktop"), (390, "phone")):
        ctx, page, errors = signed_in_page(site, browser, width, 900, theme="dark")
        page.goto(site.url)
        page.wait_for_selector("#alert-strip", state="visible")
        strip_text = page.locator("#alert-strip").inner_text()
        check(f"alerts {label}: the red strip names each service still down", "Not answering: Pi-hole since" in strip_text and "Not answering: Plex since" in strip_text, strip_text[:160])
        page.get_by_role("button", name="View history").click()
        page.wait_for_selector(".alert-history-block", state="visible")
        check(f"alerts {label}: View history opens the history", page.locator(".alert-history-block").is_visible())
        page.goto(site.url + "#settings")
        page.locator("nav.set-nav button[data-page=alerts]").click()
        page.wait_for_selector(".alert-history-block", state="visible")
        summary_text = page.locator(".alert-history-block").inner_text()
        check(f"alerts {label}: the summary counts sent, recovered and failed", "Sent: 1 not answering, 1 recovered. Failed sends: 1." in summary_text, summary_text[:160])
        check(f"alerts {label}: still down names the services", "Still down: Pi-hole, Plex." in summary_text)
        check(f"alerts {label}: all three events are listed", page.locator(".alert-history tbody tr").count() == 3)
        page.get_by_role("button", name="Failed sends only").click()
        rows = page.locator(".alert-history tbody tr")
        check(f"alerts {label}: Failed sends only shows the one failed send", rows.count() == 1 and "Plex" in rows.first.inner_text())
        check(f"alerts {label}: the failed send says why", "ntfy refused the message (HTTP 500)" in rows.first.inner_text())
        sent_cell = rows.first.locator("td").nth(3)
        plain_cell = rows.first.locator("td").nth(2)
        sent_colour = sent_cell.evaluate("el => getComputedStyle(el).color")
        plain_colour = plain_cell.evaluate("el => getComputedStyle(el).color")
        check(f"alerts {label}: a failed send is red and says Failed, in a colour the other cells do not have",
              sent_cell.inner_text() == "Failed" and sent_colour != plain_colour, f"failed {sent_colour} other {plain_colour}")
        check(f"alerts {label}: the selected filter is marked by aria-pressed", page.get_by_role("button", name="Failed sends only").get_attribute("aria-pressed") == "true" and page.get_by_role("button", name="All").get_attribute("aria-pressed") == "false")
        check(f"alerts {label}: the selected filter is bold, not colour only", page.get_by_role("button", name="Failed sends only").evaluate("el => getComputedStyle(el).fontWeight") in ("700", "bold"))
        check(f"alerts {label}: no horizontal page overflow", overflow_of(page) <= 0, f"overflow {overflow_of(page)}px")
        # This test app has no Proxmox host, so its host, VM, disk, storage and backup reads answer 503. Only those are allowed.
        other = [e for e in errors if "503 (Service Unavailable)" not in e]
        check(f"alerts {label}: no console errors except the unset Proxmox reads", not other, "; ".join(other[:2]))
        ctx.close()
    site.stop()


def changes_checks(browser, url):
    """Issue #21: What changed since your last visit. Top five, Show all, Go to, Got it, the quiet line and a first visit. Sample data only."""
    site = RealApp()
    now = time.time()
    store = ChangeStore(pathlib.Path(site.folder.name) / "changes.json")
    store.save({"vms": {}, "containers": {}, "backups": {}, "sources": {}}, now, [
        {"time": now - 120, "kind": "stopped", "target": "#vms", "subject": "vm_example_a", "detail": ""},
        {"time": now - 240, "kind": "started", "target": "#vms", "subject": "vm_example_c", "detail": ""},
        {"time": now - 300, "kind": "source_down", "target": "#containers", "subject": "container-host-b", "detail": ""},
        {"time": now - 400, "kind": "backup_old", "target": "#vms", "subject": "VM 101", "detail": ""},
        {"time": now - 500, "kind": "removed", "target": "#containers", "subject": "old-app", "detail": ""},
        {"time": now - 600, "kind": "gap", "target": None, "subject": "",
         "detail": "The dashboard was not checking from 12:00 to 12:30. Changes in that time are not shown."},
    ])
    AlertHistory(pathlib.Path(site.folder.name) / "alert_history.jsonl").record("Plex", "down", True)
    for width, label in ((1100, "desktop"), (390, "phone")):
        ctx, page, errors = signed_in_page(site, browser, width, 900, theme="dark")
        page.goto(site.url + "#metrics")
        page.wait_for_function("() => typeof session !== 'undefined' && session && session.person && session.person.id", timeout=10000)  # the session loads after the page
        page.evaluate("localStorage.setItem('homelab_last_visit_v1:' + session.person.id, String(Date.now() - 3600000))")
        page.reload()
        page.wait_for_selector("#changes", state="visible")
        check(f"changes {label}: the heading names the list", "What changed since your last visit" in page.locator("#changes").inner_text())
        check(f"changes {label}: only the newest five lines show at first", page.locator("#changes li").count() == 5, str(page.locator("#changes li").count()))
        page.get_by_role("button", name="Show all (7)").click()
        page.wait_for_function("document.querySelectorAll('#changes li').length === 7")
        check(f"changes {label}: Show all lists all seven", page.locator("#changes li").count() == 7)
        page.get_by_role("button", name="Show fewer").click()
        page.wait_for_function("document.querySelectorAll('#changes li').length === 5")
        check(f"changes {label}: Show fewer goes back to five", page.locator("#changes li").count() == 5)
        check(f"changes {label}: a gap line has no Go to button", page.locator("#changes li", has_text="not checking").locator("button").count() == 0)
        check(f"changes {label}: a VM line has a Go to VMs button", page.locator("#changes li", has_text="vm_example_a").get_by_role("button", name="Go to VMs").count() == 1)
        if label == "phone":
            check("changes phone: the Got it button is 44 px tall", (page.get_by_role("button", name="Got it").bounding_box() or {}).get("height", 0) >= 44)
        page.get_by_role("button", name="Got it").click()
        page.wait_for_selector("#changes", state="hidden")
        check(f"changes {label}: Got it clears the list", page.locator("#changes").is_hidden())
        visit = page.evaluate("Number(localStorage.getItem('homelab_last_visit_v1:' + session.person.id))")
        check(f"changes {label}: Got it moves the visit time to now", visit > time.time() * 1000 - 60000, str(visit))
        page.reload()
        page.wait_for_selector("#changes", state="visible")
        check(f"changes {label}: a quiet check says nothing changed", "Nothing changed since" in page.locator("#changes").inner_text(), page.locator("#changes").inner_text()[:120])
        check(f"changes {label}: no horizontal page overflow", overflow_of(page) <= 0, f"overflow {overflow_of(page)}px")
        other = [e for e in errors if "503 (Service Unavailable)" not in e]
        check(f"changes {label}: no console errors except the unset Proxmox reads", not other, "; ".join(other[:2]))
        ctx.close()
    # Another person's visit time on this browser does not count for this person (#21).
    ctx, page, errors = signed_in_page(site, browser, 1100, 900, theme="dark")
    page.goto(site.url + "#metrics")
    page.evaluate("localStorage.removeItem('homelab_last_visit_v1:' + session.person.id)")
    page.evaluate("localStorage.setItem('homelab_last_visit_v1:someone-else', String(Date.now() - 3600000))")
    page.reload()
    page.wait_for_selector("#changes", state="hidden")
    check("changes per person: another person's visit time is ignored", page.locator("#changes").is_hidden())
    ctx.close()
    ctx, page, errors = signed_in_page(site, browser, 1100, 900, theme="dark")
    page.goto(site.url + "#metrics")
    page.wait_for_selector("#changes", state="hidden")
    check("changes first visit: nothing is listed on the first visit", page.locator("#changes").is_hidden())
    check("changes first visit: the visit time is set", page.evaluate("Number(localStorage.getItem('homelab_last_visit_v1:' + session.person.id)) > 0"))
    ctx.close()
    # Go to: a VM line opens its section quietly (not saved as the viewer's choice); a service line goes to Services.
    store.save({"vms": {}, "containers": {}, "backups": {}, "sources": {}}, time.time(), [
        {"time": time.time() - 5, "kind": "service_down", "target": "#services", "subject": "nas-share", "detail": ""}])
    ctx, page, errors = signed_in_page(site, browser, 1100, 900, theme="dark")
    page.goto(site.url + "#metrics")
    page.evaluate("localStorage.setItem('homelab_last_visit_v1:' + session.person.id, String(Date.now() - 3600000))")
    page.reload()
    page.wait_for_selector("#changes", state="visible")
    page.locator("#changes li", has_text="vm_example_a").get_by_role("button", name="Go to VMs").click()
    page.wait_for_selector("#vms", state="visible")
    check("changes go to: a VM line opens Infrastructure with its VMs section showing", page.url.endswith("#infrastructure") and "collapsed" not in (page.locator("#vms").get_attribute("class") or ""))
    check("changes go to: opening it does not save the viewer's choice", "vms" not in (page.evaluate("localStorage.getItem('homelab_sections_chosen_v1') || ''")))
    page.goto(site.url + "#metrics")
    page.evaluate("localStorage.setItem('homelab_last_visit_v1:' + session.person.id, String(Date.now() - 3600000))")
    page.reload()
    page.wait_for_selector("#changes", state="visible")
    # Service lines inside ten minutes become one line ("2 services: offline"), which still has the Services jump.
    check("changes go to: the service line is listed", page.locator("#changes li", has_text="services: offline").count() == 1, page.locator("#changes").inner_text()[:300])
    page.locator("#changes li", has_text="services: offline").get_by_role("button", name="Go to services").click()
    page.wait_for_selector("#tab-services[aria-current='page']")
    check("changes go to: a service line opens the Services tab", page.url.endswith("#services") and page.locator("#tab-services").get_attribute("aria-current") == "page")
    check("changes go to: no console errors from the jumps", not [e for e in errors if "503 (Service Unavailable)" not in e])
    ctx.close()
    site.stop()


def container_width_checks(browser, url):
    """Issue #121: a 120-character image and a long name never push Actions out of the table, at four widths."""
    long_image = "registry.example.test/" + "a" * 98  # 120 characters, no spaces
    long_name = "container-" + "n" * 60
    rows = [
        {"id": "c1", "name": long_name, "image": long_image, "status": "running", "ports": [{"host_port": 8080, "container_port": 80, "protocol": "tcp"}], "cpu": 1, "mem_pct": 5, "mem_usage": "100MB / 8GB"},
        {"id": "c2", "name": "short-one", "image": long_image, "status": "exited", "ports": [], "cpu": None, "mem_pct": 0, "mem_usage": ""},
    ]
    hosts = {"hosts": [{"host": "container-host-a", "host_ip": "192.0.2.10", "ok": True, "error": None, "containers": [{**r, "host": "container-host-a", "host_ip": "192.0.2.10"} for r in rows]}]}
    for width in (1456, 1280, 1040, 900):
        ctx, page, errors = new_page(browser, width, 900, theme="dark")
        install_routes(page, overrides={"/api/containers": hosts})
        page.goto(url + "#infrastructure")
        wait_containers(page)
        page.locator("#containers .collapse-btn").click() if page.locator("#containers .collapse-btn[aria-expanded=false]").count() else None
        wrap = page.locator("#ct-body .table-wrap").bounding_box()
        buttons = page.locator("#ct-body tbody tr:not(.group-row)").first.locator("td.actions-cell button")  # Start, Restart, Stop, Logs (the Memory button was replaced by the row pop-up, #224)
        boxes = [buttons.nth(i).bounding_box() for i in range(buttons.count())]
        inside = bool(wrap) and all(b and b["width"] > 0 and b["x"] >= wrap["x"] - 1 and b["x"] + b["width"] <= wrap["x"] + wrap["width"] + 1 for b in boxes)
        check(f"containers {width}px: all four action buttons are inside the table", buttons.count() == 4 and inside, f"{buttons.count()} buttons")
        check(f"containers {width}px: no horizontal page overflow", overflow_of(page) <= 0, f"overflow {overflow_of(page)}px")
        name_box = page.locator("#ct-body tbody tr:not(.group-row)").first.locator("td.name-cell").bounding_box()
        check(f"containers {width}px: the Name cell wraps inside the table", bool(wrap) and bool(name_box) and name_box["x"] + name_box["width"] <= wrap["x"] + wrap["width"] + 1, f"name cell {round(name_box['width']) if name_box else 0}px")
        check(f"containers {width}px: no console errors", not errors, "; ".join(errors[:2]))
        ctx.close()


def container_cache_checks(browser, url):
    """Issue #139: the last good list shows at once with its read time while a refresh runs; a stopped rollback copy
    (name ends -prev or -old) is shown as stopped and is not counted as needing attention. Sample data only."""
    def ct(name, status):
        return {"id": name, "name": name, "image": "registry.example.test/" + name, "status": status, "ports": [], "cpu": None, "mem_pct": 0, "mem_usage": "", "host": "container-host-a", "host_ip": "192.0.2.10"}
    def reply(refreshing):
        host = {"host": "container-host-a", "host_ip": "192.0.2.10", "ok": True, "error": None, "failures": 0,
                "read_at": time.time() - 600, "fresh": not refreshing,
                "containers": [ct("web", "running"), ct("app-prev", "exited"), ct("db", "exited")]}
        return {**S.HOSTS, "hosts": [host], "refreshing": refreshing}
    ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
    install_routes(page, overrides={"/api/containers": reply(True)})
    page.goto(url + "#infrastructure")
    page.wait_for_function("document.querySelector('#ct-sub').textContent.includes('need')")
    page.wait_for_selector("#ct-notice .notice", state="attached")
    notice = page.locator("#ct-notice").inner_text()
    check("containers while refreshing: the last list shows at once with a checking note", "Checking now" in notice and "as last read at" in notice, notice[:80])
    rows = page.locator("#ct-body tbody tr:not(.group-row)")
    names = rows.all_inner_texts() if rows.count() else []
    check("containers while refreshing: the stopped copy is shown as a stopped row", any("app-prev" in n and "exited" in n for n in names), "; ".join(n[:40] for n in names))
    summary = page.locator("#ct-sub").inner_text()
    check("containers: a stopped rollback copy is not counted as needing attention", "1 needs attention" in summary, summary)
    check("containers while refreshing: no console errors", not errors, "; ".join(errors[:2]))
    ctx.close()

    ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
    install_routes(page, overrides={"/api/containers": reply(False)})
    page.goto(url + "#infrastructure")
    page.wait_for_function("document.querySelector('#ct-sub').textContent.includes('need')")
    page.wait_for_timeout(500)
    check("containers when the refresh is done: the checking note is gone", "Checking now" not in page.locator("#ct-notice").inner_text())
    ctx.close()


def container_history_checks(browser, url):
    """Issue #224: clicking an app container opens the same over-time pop-up as a VM: CPU, Memory, Disk and Network in
    that order, the Hour, Day and Week ranges plus Month and Year for containers, Enter and Space, buttons that keep
    their own job, a container with no data yet, a phone width, and the VM pop-up unchanged. Sample data only."""
    requests = []
    def remember(r):
        if "/api/container-history" in r.url or "/api/history/vms/" in r.url:
            requests.append(r.url)

    # Desktop: click opens it, the four charts in order, every range, CSV, Pause, Close.
    ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
    page.on("request", remember)
    install_routes(page)
    page.goto(url + "#infrastructure")
    wait_containers(page)
    row = page.locator("#ct-body tr.clickable").first
    name = row.get_attribute("aria-label").replace("History of ", "")
    row.locator("td.name-cell").click()
    page.wait_for_selector("#history-modal:not([hidden]) .hchart")
    check("container history: a click on the row opens the pop-up", page.inner_text("#history-title") == f"History: {name}", page.inner_text("#history-title"))
    labels = page.locator("#history-body .hchart figcaption b").all_inner_texts()
    check("container history: four charts in the VM order", labels == ["CPU", "Memory", "Disk", "Network"], str(labels))
    check("container history: the first request is for 1 hour and the container", any("range=hour" in u and f"name={name}" in u for u in requests), "; ".join(requests[:2]))
    check("container history: the stats line names current, average and peak", all(w in page.inner_text("#history-body .hstats") for w in ["average", "peak"]))
    summaries = page.evaluate("[...document.querySelectorAll('#history-body .hchart > .sm:not(.peak-key)')].map(e => e.textContent)")
    spaced = all(re.search(r"^[A-Za-z]+: (now|latest saved) (\d|no data)", t) for t in summaries)
    check("container history: the chart summary has a space before the current value", len(summaries) == 4 and spaced, " | ".join(summaries)[:300])
    check("container history: Month and Year are offered", page.is_visible("#history-range [data-range=month]") and page.is_visible("#history-range [data-range=year]"))
    for key, word in (("week", "7 days"), ("month", "30 days"), ("year", "365 days"), ("day", "24 hours"), ("hour", "1 hour")):
        page.click(f"#history-range [data-range={key}]")
        page.wait_for_function(f"document.querySelector('#history-range [data-range={key}]').getAttribute('aria-pressed') === 'true'")
        page.wait_for_timeout(300)
        check(f"container history: the {key} range asks the server for {key}", any(f"range={key}" in u for u in requests), "; ".join(requests[-2:]))
        check(f"container history: the {key} range is named in the header", word in page.inner_text("#history-sub"), page.inner_text("#history-sub"))
    with page.expect_download() as info:
        page.click("#history-csv")
    text = pathlib.Path(info.value.path()).read_text(encoding="utf-8")
    check("container history CSV: the four units are in the header", '"CPU (% of a core)"' in text and '"Memory (MiB)"' in text and '"Disk (kB/s)"' in text and '"Network (kB/s)"' in text)
    page.click("#history-pause")
    check("container history: Pause stops the live refresh", page.inner_text("#history-pause") == "Resume" and "paused" in page.inner_text("#history-sub"))
    page.click("#history-pause")
    page.click("#history-close")
    check("container history: Close hides the pop-up", page.is_hidden("#history-modal"))
    check("container history: focus goes back to the row", page.evaluate("document.activeElement && document.activeElement.getAttribute('aria-label')") == f"History of {name}")
    check("container history: no console errors on the desktop path", not errors, "; ".join(errors)[:200])
    ctx.close()

    # Keyboard: Enter and Space on the focused row, Escape closes and returns focus.
    ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
    install_routes(page)
    page.goto(url + "#infrastructure")
    wait_containers(page)
    row = page.locator("#ct-body tr.clickable").first
    row.focus()
    page.keyboard.press("Enter")
    page.wait_for_selector("#history-modal:not([hidden]) .hchart")
    check("container history: Enter on the focused row opens it", not page.is_hidden("#history-modal"))
    page.keyboard.press("Escape")
    check("container history: Escape closes it", page.is_hidden("#history-modal"))
    row.focus()
    page.keyboard.press("Space")
    page.wait_for_selector("#history-modal:not([hidden]) .hchart")
    check("container history: Space on the focused row opens it", not page.is_hidden("#history-modal"))
    page.keyboard.press("Escape")
    check("container history: no console errors on the keyboard path", not errors, "; ".join(errors)[:200])
    ctx.close()

    # Buttons in the row keep their own job: Logs opens the logs pop-up, not the history.
    ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
    install_routes(page)
    page.goto(url + "#infrastructure")
    wait_containers(page)
    page.locator("#ct-body tr.clickable").first.locator("button.btn-logs").click()
    page.wait_for_timeout(400)
    check("container history: a button in the row does not open the history", page.is_hidden("#history-modal"))
    if page.is_visible("#logs-modal"):
        page.keyboard.press("Escape")
    check("container history: the Memory button is gone", page.locator("#ct-body .btn-memory").count() == 0)
    ctx.close()

    # A container with no data yet: every chart says no data, none is drawn as zero.
    ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
    install_routes(page, overrides={"/api/container-history": container_history_sample(empty=True)})
    page.goto(url + "#infrastructure")
    wait_containers(page)
    page.locator("#ct-body tr.clickable").first.locator("td.name-cell").click()
    page.wait_for_selector("#history-modal:not([hidden]) .hgap")
    gaps = page.locator("#history-body .hgap").all_inner_texts()
    check("container history with no data: each chart says no data", len(gaps) == 4 and all(g == "no data" for g in gaps), str(gaps))
    check("container history with no data: nothing is drawn as zero", page.locator("#history-body svg").count() == 0)
    check("container history with no data: no console errors", not errors, "; ".join(errors)[:200])
    ctx.close()

    # Phone width: the row opens the pop-up and it fits the screen.
    ctx, page, errors = new_page(browser, 390, 844, theme="dark")
    install_routes(page)
    page.goto(url + "#infrastructure")
    wait_containers(page)
    page.locator("#ct-body tr.clickable").first.locator("td.name-cell").click()
    page.wait_for_selector("#history-modal:not([hidden]) .hchart")
    box = page.locator("#history-modal .modal").bounding_box()
    check("container history on a phone: the pop-up fits the width", box is not None and box["width"] <= 390 and box["x"] >= 0, str(box))
    check("container history on a phone: four charts are there", page.locator("#history-body .hchart").count() == 4)
    check("container history on a phone: no console errors", not errors, "; ".join(errors)[:200])
    ctx.close()

    # A rolled-up range (hourly points, older than 7 days): every chart keeps its dashed peak line, so spikes still show.
    ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
    install_routes(page, overrides={"/api/container-history": container_history_sample(range_name="year", hourly=True)})
    page.goto(url + "#infrastructure")
    wait_containers(page)
    page.locator("#ct-body tr.clickable").first.locator("td.name-cell").click()
    page.wait_for_selector("#history-modal:not([hidden]) .hchart")
    # A gap splits a line into runs, so count the charts that have a line, not the polylines.
    peak_charts = page.locator("#history-body .hchart:has(svg polyline.peak-line)").count()
    solid_charts = page.locator("#history-body .hchart:has(svg polyline.hline:not(.peak-line))").count()
    check("container history hourly: each of the four charts draws a dashed peak line", peak_charts == 4, str(peak_charts))
    check("container history hourly: each chart also keeps its solid average line", solid_charts == 4, str(solid_charts))
    check("container history hourly: the dashed line sits above the average for the spikes", page.evaluate("""() => {
        const c = document.querySelector('#history-body .hchart svg');
        const pk = c.querySelector('polyline.peak-line').getAttribute('points').split(' ')[0].split(',')[1];
        const av = c.querySelector('polyline.hline:not(.peak-line)').getAttribute('points').split(' ')[0].split(',')[1];
        return Number(pk) < Number(av);
    }"""))
    key_lines = page.locator("#history-body .peak-key").count()
    check("container history hourly: the dashed line is explained under each chart", key_lines == 4 and "Dashed line: peak" in page.inner_text("#history-body .hchart"), str(key_lines))
    check("container history hourly: no console errors", not errors, "; ".join(errors)[:200])
    ctx.close()

    # The VM pop-up is unchanged: four charts, Hour, Day and Week only.
    ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
    page.on("request", remember)
    install_routes(page)
    page.goto(url + "#metrics")
    page.wait_for_selector("text=vm_example_c", state="attached")
    open_folded(page, "vms")
    page.locator("#vms-body .card", has_text="vm_example_c").locator("h3").click()
    page.wait_for_selector("#history-modal:not([hidden]) .hchart")
    check("VM pop-up: still four charts and the VM title", page.locator("#history-body .hchart").count() == 4 and page.inner_text("#history-title") == "History: vm_example_c")
    check("VM pop-up: Month and Year stay hidden", page.is_hidden("#history-range [data-range=month]") and page.is_hidden("#history-range [data-range=year]"))
    check("VM pop-up: asks the VM endpoint, not the container one", any("/api/history/vms/" in u for u in requests) and not any("/api/container-history" in u and "vm_example_c" in u for u in requests))
    check("VM pop-up: no console errors", not errors, "; ".join(errors)[:200])
    ctx.close()


def csv_export_checks(browser, url):
    """Issue #31: Export CSV for the VM, container, disk and storage lists. The file holds what is on screen (the
    filter applies), units in the headings, the read time, an empty cell for a missing value (never 0), names with
    commas, quotes and line breaks, a formula-like name guarded, and the old-data column. The notice sits next to
    the VM and container buttons only. Sample data only (vm_example, vm-sample-b, 192.0.2.x)."""
    import csv
    import io

    def rows_of(path):
        text = pathlib.Path(path).read_text(encoding="utf-8")
        return list(csv.reader(io.StringIO(text))), text

    def table_from(rows):
        start = next(i for i, r in enumerate(rows) if r and r[0] == "Name" or (r and r[0] == "Device") or (r and r[0] == "Storage"))
        return rows[start], [r for r in rows[start + 1:] if r]

    vms = [
        {"vmid": 201, "name": 'vm_example "quoted", a', "status": "running", "cpu": 2.5, "mem": 1.2, "maxmem": 4, "uptime": 900, "mem_source": "proxmox", "mem_stale": False, "mem_age": None, "type": "vm"},
        {"vmid": 202, "name": '=HYPERLINK("http://192.0.2.1")', "status": "stopped", "cpu": 0, "mem": None, "maxmem": 2, "uptime": 0, "mem_source": "proxmox", "mem_stale": False, "mem_age": None, "type": "vm"},
        {"vmid": 203, "name": "vm-sample-b\nline two", "status": "running", "cpu": 1, "mem": 0.5, "maxmem": 1, "uptime": 50, "mem_source": "guest", "mem_stale": True, "mem_age": 900, "type": "lxc"},
    ]
    ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
    install_routes(page, overrides={"/api/vms": vms})
    page.goto(url + "#vms")
    page.wait_for_selector("#vms-body .vm")
    check("csv export: the VM export button shows once the list has rows", page.is_visible("#export-vms"))
    check("csv export: the notice about real names and addresses sits next to the VM button", "real names and addresses" in page.inner_text("#vms .export"))

    # Filter: only the matching row is exported, in the on-screen order.
    page.fill("#filter", "vm-sample")
    page.wait_for_function("document.querySelectorAll('#vms-body .vm').length === 1")
    with page.expect_download() as info:
        page.click("#export-vms")
    rows, text = rows_of(info.value.path())
    check("csv export: the file is named for the list", info.value.suggested_filename.startswith("vms-") and info.value.suggested_filename.endswith(".csv"), info.value.suggested_filename)
    check("csv export: the read time is an ISO time", any(r[:1] == ["Read"] and re.match(r"\d{4}-\d{2}-\d{2}T", r[1]) for r in rows), str(rows[:2]))
    header, data = table_from(rows)
    check("csv export: units are in the headings", "CPU (%)" in header and "Memory used (GB)" in header and "Memory total (GB)" in header, str(header))
    check("csv export: the filter applies (one row)", len(data) == 1, str(data))
    check("csv export: a name with a line break and a comma stays one cell", data and data[0][header.index("Name")] == "vm-sample-b\nline two", str(data[:1]))
    check("csv export: old memory is marked as old", data and data[0][header.index("Old data")] == "yes", str(data[:1]))

    # No filter: a quoted name and a formula-like name; a missing memory value is an empty cell, not 0.
    page.fill("#filter", "")
    page.wait_for_function("document.querySelectorAll('#vms-body .vm').length === 3")
    with page.expect_download() as info:
        page.click("#export-vms")
    rows, text = rows_of(info.value.path())
    header, data = table_from(rows)
    by_id = {r[header.index("VM ID")]: r for r in data}
    check("csv export: all three rows without a filter", len(data) == 3, str(len(data)))
    check("csv export: quotes and commas survive", by_id["201"][header.index("Name")] == 'vm_example "quoted", a', str(by_id.get("201")))
    check("csv export: a formula-like name is guarded", by_id["202"][header.index("Name")] == "'=HYPERLINK(\"http://192.0.2.1\")", str(by_id.get("202")))
    check("csv export: a missing value is an empty cell, never 0", by_id["202"][header.index("Memory used (GB)")] == "", str(by_id.get("202")))
    check("csv export: an old row is marked and a fresh row is not", by_id["203"][header.index("Old data")] == "yes" and by_id["201"][header.index("Old data")] == "", str(by_id))
    check("csv export: the on-screen order is kept", [r[header.index("VM ID")] for r in data] == ["201", "202", "203"], str([r[header.index("VM ID")] for r in data]))
    check("csv export: no console errors on the VM path", not errors, "; ".join(errors)[:200])

    # The other lists: disks and storage have no notice, their buttons show with rows.
    check("csv export: the disk button shows", page.is_visible("#export-disks"))
    check("csv export: no real-names notice next to the disk button", "real names" not in page.inner_text("#disks"))
    # Storage is folded when all is well, so its button is inside the folded part until the section is opened.
    page.click("#storage .collapse-btn")
    page.wait_for_selector("#export-storage", state="visible")
    check("csv export: the storage button shows once the section is open", page.is_visible("#export-storage"))
    with page.expect_download() as info:
        page.click("#export-disks")
    rows, _ = rows_of(info.value.path())
    header, data = table_from(rows)
    check("csv export: disks has every disk and an empty cell for a missing model", len(data) == 3 and data[2][header.index("Model")] == "", str(data))
    with page.expect_download() as info:
        page.click("#export-storage")
    rows, _ = rows_of(info.value.path())
    header, data = table_from(rows)
    check("csv export: storage has both pools with the used percentage", len(data) == 2 and "Used (%)" in header, str(data))
    ctx.close()

    # Containers: the rows match what is on screen.
    ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
    install_routes(page)
    page.goto(url + "#containers")
    wait_containers(page)
    shown = page.locator("#ct-body tbody tr.clickable").count()
    with page.expect_download() as info:
        page.click("#export-containers")
    rows, text = rows_of(info.value.path())
    header, data = table_from(rows)
    check("csv export: containers match the rows on screen", len(data) == shown and shown > 0, f"{len(data)} vs {shown}")
    check("csv export: the containers notice sits next to its button", "real names and addresses" in page.inner_text("#containers .export"))
    ctx.close()

    # Empty list: no button.
    ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
    install_routes(page, overrides={"/api/vms": []})
    page.goto(url + "#vms")
    page.wait_for_selector("#vms-body .empty")
    check("csv export: no button when the list is empty", page.is_hidden("#export-vms"))
    ctx.close()

    # Phone width: the button and notice fit.
    ctx, page, errors = new_page(browser, 390, 844, theme="dark", touch=True)
    install_routes(page, overrides={"/api/vms": vms})
    page.goto(url + "#vms")
    page.wait_for_selector("#vms-body .vm")
    check("csv export: phone width shows the button and notice without sideways scrolling", page.is_visible("#export-vms") and overflow_of(page) <= 0, str(overflow_of(page)))
    ctx.close()


def console_link_checks(browser, url):
    """Issue #20: a VM that has a console address gets an "Open console" link to its own Proxmox page.
    The link opens in a new tab, sends nothing to the dashboard and does not open the history pop-up.
    Only the mocked API is called; the Proxmox page is answered by the test, so no real host is reached."""
    console_base = "https://pve.example.com:8006/?console=kvm&novnc=1&vmid="
    vms = [dict(v, console=f"{console_base}{v['vmid']}&node=NODE") if v["vmid"] in (101, 110) else dict(v) for v in S.VMS]

    for width in (1280, 390):
        actions = []
        ctx, page, errors = new_page(browser, width, 900, theme="dark")
        install_routes(page, overrides={"/api/vms": vms}, actions=actions)
        ctx.route("https://pve.example.com:8006/**", lambda route: route.fulfill(status=200, content_type="text/html", body="<p>sample</p>"))
        page.goto(url + "#metrics")
        page.wait_for_selector("#vms-body .card", state="attached")
        open_folded(page, "vms")
        tag = f"console link ({width}px)"

        def card(name):
            return page.locator("#vms-body .card", has_text=name)

        link = card("vm_example_b").get_by_role("link", name="Open console")
        check(f"{tag}: a running VM has one Open console link", link.count() == 1)
        check(f"{tag}: a stopped VM with a console address also has the link", card("vm_example_a").get_by_role("link", name="Open console").count() == 1)
        check(f"{tag}: a VM without a console address has no link", card("vm_example_c").get_by_role("link", name="Open console").count() == 0)
        if link.count() == 1:
            check(f"{tag}: the link opens the VM's noVNC console on its own Proxmox", link.get_attribute("href") == f"{console_base}110&node=NODE", link.get_attribute("href") or "")
            check(f"{tag}: the link opens in a new tab without giving the new page this one", link.get_attribute("target") == "_blank" and "noopener" in (link.get_attribute("rel") or ""))
            link.scroll_into_view_if_needed()
            box = link.bounding_box()
            check(f"{tag}: the link is at least 36 px tall", box is not None and box["height"] >= 36, str(box))
            check(f"{tag}: the link stays inside the card", page.evaluate("(el) => { const c = el.closest('.card').getBoundingClientRect(); const r = el.getBoundingClientRect(); return r.left >= c.left - 1 && r.right <= c.right + 1; }", link.element_handle()))

            # Clicking the link opens a new tab, sends no request to the dashboard and does not open the history pop-up.
            before = len(actions)
            with ctx.expect_page() as popup_info:
                link.click()
            popup = popup_info.value
            popup.wait_for_load_state()
            check(f"{tag}: clicking opens the Proxmox page in a new tab", popup.url.startswith(console_base), popup.url)
            popup.close()
            page.wait_for_timeout(300)
            check(f"{tag}: clicking the link does not open the history pop-up", not page.is_visible("#history-modal"))
            check(f"{tag}: clicking the link sends no dashboard request", len(actions) == before, str(actions[before:]))
        check(f"{tag}: no console errors", not errors, str(errors[:2]))
        ctx.close()


def bindery_card_checks(browser, url):
    """Issue #66: the Bindery card on the Services tab. Read-only; the key never reaches the page.
    States: Working, Needs a look, Could not check (no figures), and Could not check with old figures marked old.
    Sample data only (Bindery is a made-up address on 192.0.2.x); no real service is contacted."""
    key_text = "bindery-key-sample-1234"
    now = int(time.time())

    def row(**kw):
        base = {"name": "Bindery", "ok": True, "stale": False, "error": None, "queued": 4, "stuck": 0,
                "missing": 12, "warnings": 0, "at": now}
        base.update(kw)
        return {"configured": True, "row": base}

    cases = [
        ("working", row(), "Working", "Queued 4", "No health warnings"),
        ("needs a look", row(stuck=3), "Needs a look", "Stuck 3", "No health warnings"),
        ("health warning", row(warnings=2), "Needs a look", "Stuck 0", "2 health warning(s)"),
        ("could not check", row(ok=False, queued=None, stuck=None, missing=None, warnings=None, at=None,
                                error="the address did not answer in time"), "Could not check", "the address did not answer in time", None),
        ("old figures", row(ok=False, stale=True, error="the API key was refused", at=now - 3 * 3600), "Could not check", "Old data", "Not current"),
    ]
    for width in (1280, 390):
        for label, reply, word, want_a, want_b in cases:
            ctx, page, errors = new_page(browser, width, 900, theme="dark")
            install_routes(page, overrides={"/api/bindery": reply})
            page.goto(url + "#services")
            page.wait_for_selector("#services-view", state="attached")
            tag = f"bindery {label} ({width}px)"
            page.wait_for_selector("#bindery:visible", timeout=10000)
            card = page.locator("#bindery-body .pihole-card")
            text = card.inner_text()
            check(f"{tag}: the card and its jump link show", page.is_visible("#jump-bindery"))
            check(f"{tag}: the state word is {word}", word in text, text[:120])
            check(f"{tag}: the figures or message show", want_a in text, text[:160])
            if want_b:
                check(f"{tag}: {want_b} shows", want_b in text, text[:160])
            check(f"{tag}: the API key never reaches the page", key_text not in page.content())
            check(f"{tag}: no console errors", not errors, "; ".join(errors[:2]))
            if width == 390:
                box = card.bounding_box()
                check(f"{tag}: the card fits the phone width", box is not None and box["width"] <= 390, str(box))
            ctx.close()

    ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
    install_routes(page, overrides={"/api/bindery": {"configured": False, "row": None}})
    page.goto(url + "#services")
    page.wait_for_function("() => document.querySelector('#services-empty') && document.querySelector('#services-empty').textContent.includes('No services are set up')", timeout=15000)
    check("bindery not set up: the card is hidden", not page.is_visible("#bindery") and not page.is_visible("#jump-bindery"))
    check("bindery not set up: no console errors", not errors, "; ".join(errors[:2]))
    ctx.close()


def github_card_checks(browser, url):
    """Issue #269: the GitHub card on the Services tab and its token row in Settings. Sample data only; no GitHub is contacted.
    The token is write-only: it never reaches the page. States: figures (with the repo fold), not set up, could not reach
    GitHub, and old figures marked old."""
    token = "ghp_sample-token-9876-0000"
    now = int(time.time())
    repos = [{"repo": "sample/example-app", "merged_today": 2, "merged_7d": 5, "open_prs": 1, "open_issues": 3},
             {"repo": "sample/demo-lab", "merged_today": 0, "merged_7d": 1, "open_prs": 2, "open_issues": 2}]

    def row(**kw):
        base = {"ok": True, "stale": False, "state": "ok", "error": None, "merged_today": 2, "merged_7d": 6,
                "open_prs": 3, "open_issues": 5, "repos": repos, "repo_count": 2, "truncated": False, "at": now}
        base.update(kw)
        return {"configured": True, "row": base}

    cases = [
        ("figures", row(), "2 repos", ["2 merged today", "6 merged in 7 days", "3 open pull requests, 5 open issues"], True),
        ("not set up", {"configured": False, "row": None}, "Not set up", ["Add a read-only GitHub token under Settings"], False),
        ("could not reach", row(ok=False, state="error", error="could not reach GitHub", merged_today=None,
                                merged_7d=None, open_prs=None, open_issues=None, repos=[], repo_count=None, at=None),
         "Can't reach GitHub", ["Could not be read: could not reach GitHub."], False),
        ("old figures", row(ok=False, stale=True, state="stale", error="GitHub replied HTTP 500", at=now - 3 * 3600),
         "Can't reach GitHub", ["Old data", "2 merged today (old)", "GitHub did not answer in time."], False),
    ]
    for width in (1100, 390):
        for label, reply, word, wants, fold in cases:
            ctx, page, errors = new_page(browser, width, 900, theme="dark")
            install_routes(page, overrides={"/api/github": reply})
            page.goto(url + "#services")
            page.wait_for_selector("#github:visible", timeout=10000)
            tag = f"github {label} ({width}px)"
            card = page.locator("#github-body .pihole-card")
            text = card.inner_text()
            check(f"{tag}: the card and its jump link show", page.is_visible("#jump-github"))
            check(f"{tag}: the state word is {word}", word in text, text[:160])
            for want in wants:
                check(f"{tag}: '{want}' shows", want in text, text[:200])
            if fold:
                check(f"{tag}: the repo table is folded until asked", not page.locator("#github details").evaluate("d => d.open"))
                page.locator("#github summary", has_text="Show repos").click()
                table = page.locator("#github table").inner_text()
                check(f"{tag}: the fold lists each repo", "example-app" in table and "demo-lab" in table and "sample/" not in table, table[:200])
                check(f"{tag}: the fold has the Repo, Today, 7 days, PRs and Issues columns",
                      all(c in table for c in ["Repo", "Today", "7 days", "PRs", "Issues"]), table[:200])
            check(f"{tag}: the token never reaches the page", token not in page.content())
            check(f"{tag}: no console errors", not errors, "; ".join(errors[:2]))
            if width == 390:
                box = card.bounding_box()
                check(f"{tag}: the card fits the phone width", box is not None and box["width"] <= 390, str(box))
                if fold:
                    check(f"{tag}: the page does not scroll sideways", overflow_of(page) <= 0, str(overflow_of(page)))
            ctx.close()

    # The token row in Settings, Services: write-only, never shown back.
    sent = []
    ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
    install_routes(page, overrides={
        "/api/config/settings": {"store_ok": True, "error": "", "items": []},
        "/api/bookmarks/settings": {"revision": "sample-1", "data": {"groups": [], "services": [], "hosts": {}}, "view": {"groups": [], "services": []}},
        "/api/config/secrets": {"store_ok": True, "error": "", "items": [
            {"key": "GITHUB_TOKEN", "label": "GitHub read-only token", "help": "Write-only.", "set": False,
             "source": "not set", "updated_by": "", "updated_at": ""}]},
        "/api/people": {"items": []},
    })

    def handle(route, request):
        body = request.post_data_json if request.post_data else None
        sent.append((request.method, urlparse(request.url).path, body))
        return route.fulfill(json={"ok": True, "item": {"key": "GITHUB_TOKEN", "label": "GitHub read-only token",
                                                       "help": "Write-only.", "set": True, "source": "set here",
                                                       "updated_by": "Owner", "updated_at": "2026-12-25T10:00:00+00:00"}})

    page.route("**/api/config/secrets/**", handle)
    page.goto(url + "#settings")
    settings_page(page, "services")
    page.get_by_role("button", name="Set GitHub read-only token").click()
    field = page.get_by_label("New GitHub read-only token")
    field.wait_for()
    check("github settings: the token field is a password box and starts empty",
          field.get_attribute("type") == "password" and field.input_value() == "")
    field.fill(token)
    page.get_by_role("button", name="Save GitHub read-only token").click()
    page.wait_for_function("document.querySelector('[role=status]:not(#alert-strip)')?.textContent.includes('not shown again')", timeout=10000)
    check("github settings: saving sends the value once, to the GitHub token key",
          any(m == "PUT" and p == "/api/config/secrets/GITHUB_TOKEN" and b == {"value": token} for m, p, b in sent))
    check("github settings: the value is never shown back", token not in page.content())
    check("github settings: no console errors", not errors, "; ".join(errors[:2]))
    ctx.close()


def settings_audit_checks(browser, url):
    """Issue #371: the container image check and the read-only dashboard token are on Settings, not only in .env.
    The token is write-only (set or not set, never shown back) and opens GET /api/vms once saved. Real sample server,
    a temporary settings folder, a made-up token. Desktop and phone widths."""
    token = "lab-read-token-0192-audit-000001"
    for label, width in (("desktop", 1280), ("phone", 390)):
        site = RealApp(with_settings=True)
        ctx, page, errors = signed_in_page(site, browser, width, 900, theme="dark")
        page.goto(site.url + "#settings")
        settings_page(page, "containers")
        image_box = page.get_by_label("Container image update checks", exact=True)
        image_box.wait_for()
        image_box.fill("off")
        containers = page.locator("[data-settings-page='containers']")
        containers.get_by_role("button", name="Save (Container hosts)").click()
        saved_off = None
        for _ in range(40):
            saved_off = page.evaluate("fetch('/api/config/settings').then(r => r.json()).then(d => d.items.find(i => i.key === 'IMAGE_UPDATE_CHECK').value)")
            if saved_off == "off":
                break
            page.wait_for_timeout(250)
        notice = containers.inner_text()[:200].replace("\n", " | ")
        check(f"settings audit {label}: the container image check can be turned off on Settings and is saved",
              saved_off == "off", f"{saved_off}; page says: {notice}")
        check(f"settings audit {label}: no sideways scroll on Container hosts", overflow_of(page) <= 0, str(overflow_of(page)))

        settings_page(page, "access")
        page.get_by_role("button", name="Set Read-only dashboard token").click()
        field = page.get_by_label("New Read-only dashboard token")
        field.wait_for()
        check(f"settings audit {label}: the token field is a password box and starts empty",
              field.get_attribute("type") == "password" and field.input_value() == "")
        field.fill(token)
        page.get_by_role("button", name="Save Read-only dashboard token").click()
        listed = False
        for _ in range(40):
            listed = page.evaluate("fetch('/api/config/secrets').then(r => r.json()).then(d => !!d.items.find(i => i.key === 'DASHBOARD_READ_TOKEN' && i.set))")
            if listed:
                break
            page.wait_for_timeout(250)
        check(f"settings audit {label}: the token is saved and listed as set", bool(listed), "")
        status = page.evaluate("fetch('/api/vms', {headers: {Authorization: 'Bearer %s'}}).then(r => r.status)" % token)
        check(f"settings audit {label}: the saved token opens GET /api/vms (not refused as a sign-in)",
              status != 401, str(status))
        check(f"settings audit {label}: the token is never shown back", token not in page.content())
        check(f"settings audit {label}: no sideways scroll on Access and names", overflow_of(page) <= 0, str(overflow_of(page)))
        real = [e for e in errors if "status of 503" not in e and "status of 401" not in e]
        check(f"settings audit {label}: no console errors", not real, "; ".join(real[:2]))
        ctx.close()


def chart_png_checks(browser, url):
    """Issue #31 (PNG part): "Save PNG" in the over-time pop-up writes the charts as a PNG, in the current theme,
    with a title, the range and the time of the save. The file is made in the page: the save makes no request to
    any other address. Sample data only (the host pop-up of node-host)."""
    import hashlib
    import struct

    hashes = {}
    for theme in ("dark", "light"):
        ctx, page, errors = new_page(browser, 1280, 900, theme=theme)
        install_routes(page)
        page.goto(url + "#metrics")
        page.wait_for_selector("text=vm_example_a", state="attached")
        open_folded(page, "vms")
        page.locator(".card.kpi.clickable", has_text="Host CPU").click()
        page.wait_for_selector("#history-modal:not([hidden]) .hchart")
        check(f"chart PNG {theme}: the Save PNG button shows", page.is_visible("#history-png"))
        asked = []
        page.on("request", lambda r: asked.append(r.url))
        with page.expect_download() as info:
            page.click("#history-png")
        dl = info.value
        data = pathlib.Path(dl.path()).read_bytes()
        name = dl.suggested_filename
        check(f"chart PNG {theme}: safe dated file name", re.fullmatch(r"history-pve-node-hour-\d{12}\.png", name) is not None, name)
        check(f"chart PNG {theme}: a real PNG file", data[:8] == b"\x89PNG\r\n\x1a\n", repr(data[:8]))
        width, height = struct.unpack(">II", data[16:24])
        check(f"chart PNG {theme}: four charts at 2x, with a title area", width == 1296 and height > 800, f"{width}x{height}")
        outside = [u for u in asked if not u.startswith(url)]
        check(f"chart PNG {theme}: the save asks no other address", not outside, "; ".join(outside[:2]))
        check(f"chart PNG {theme}: no console errors", not errors, "; ".join(errors[:2]))
        hashes[theme] = hashlib.sha256(data).hexdigest()
        if theme == "dark":
            saved = page.evaluate("() => pngSavedAt('2026-12-25T12:30:45.123Z')")
            check("chart PNG: saved time reads like 2026-12-25 12:30 UTC", saved == "2026-12-25 12:30 UTC", saved)
            stats = page.evaluate("() => pngStats(document.querySelector('#history-body .hchart'))")
            check("chart PNG: the three figures on the stats line are separated", stats.count("   ·   ") == 2, stats)
        ctx.close()
    check("chart PNG: the picture changes with the theme", hashes["dark"] != hashes["light"])


def updates_card_checks(browser, url):
    """#26 first slice: the Proxmox host updates card on the Services tab. Read-only; counts only.
    States: the count with security not known and the split by Origin (#298), no updates listed (age unknown), an Origin
    not given, can't check, and not set up (hidden). Sample package names only; no real host is contacted."""
    def row(**kw):
        base = {"ok": True, "error": None, "total": 3, "security": None, "security_known": False,
                "origins": [{"origin": "Debian", "count": 2}, {"origin": "Proxmox", "count": 1}],
                "names": ["openssl", "pve-manager", "libc6"], "age_known": False}
        base.update(kw)
        return {"configured": True, "row": base}

    cases = [
        ("origin split", row(), "3 to update", "3 to upgrade, security: not known", "From Debian 2, From Proxmox 1"),
        ("origin not given", row(total=2, origins=[{"origin": "not given", "count": 2}], names=["pve-manager", "libc6"]), "2 to update", "Origin not given 2", "pve-manager"),
        ("none listed", row(total=0, origins=[], names=[]), "No updates listed", "Age of the list unknown", None),
        ("can't check", row(ok=False, total=None, origins=None, names=None,
                            error="Can't check: the token cannot read the update list"),
         "Can't check", "the token cannot read the update list", None),
    ]
    for width in (1280, 390):
        for label, reply, word, want_a, want_b in cases:
            ctx, page, errors = new_page(browser, width, 900, theme="dark")
            install_routes(page, overrides={"/api/updates": reply})
            page.goto(url + "#services")
            page.wait_for_selector("#services-view", state="attached")
            tag = f"updates {label} ({width}px)"
            page.wait_for_selector("#updates:visible", timeout=10000)
            card = page.locator("#updates-body .pihole-card")
            text = card.inner_text()
            check(f"{tag}: the card and its jump link show", page.is_visible("#jump-updates"))
            check(f"{tag}: the state word is {word}", word in text, text[:120])
            check(f"{tag}: the figures or message show", want_a in text, text[:160])
            if want_b:
                check(f"{tag}: {want_b} shows", want_b in text, text[:160])
            check(f"{tag}: never says up to date", "up to date" not in text.lower(), text[:120])
            check(f"{tag}: never counts security (no '0 security' or 'N security')", " security" not in text.lower().replace("security: not known", ""), text[:160])
            check(f"{tag}: no console errors", not errors, "; ".join(errors[:2]))
            if width == 390:
                box = card.bounding_box()
                check(f"{tag}: the card fits the phone width", box is not None and box["width"] <= 390, str(box))
            ctx.close()

    ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
    install_routes(page, overrides={"/api/updates": {"configured": False, "row": None}})
    page.goto(url + "#services")
    page.wait_for_function("() => document.querySelector('#services-empty') && document.querySelector('#services-empty').textContent.includes('No services are set up')", timeout=15000)
    check("updates not set up: the card is hidden", not page.is_visible("#updates") and not page.is_visible("#jump-updates"))
    check("updates not set up: no console errors", not errors, "; ".join(errors[:2]))
    ctx.close()


def updates_popup_origin_checks(browser, url):
    """#295 follow-up: the Proxmox updates pop-up puts the origin line and the "In the order Proxmox lists them" line
    on their own lines (they were running together as "From Debian 12In the order"). Sample package names only."""
    now = int(time.time())
    row = {"ok": True, "error": None, "total": 3, "security": None, "security_known": False, "age_known": False,
           "origins": [{"origin": "Debian", "count": 2}, {"origin": "Proxmox", "count": 1}],
           "names": ["openssl", "pve-manager", "libc6"], "listed_all": True,
           "packages": [{"name": "openssl", "origin": "Debian", "current": "3.0.1", "new": "3.0.2"},
                        {"name": "pve-manager", "origin": "Proxmox", "current": "8.1.1", "new": "8.1.2"},
                        {"name": "libc6", "origin": "Debian", "current": "2.36", "new": "2.37"}]}
    for width in (1280, 390):
        ctx, page, errors = new_page(browser, width, 900, theme="dark")
        install_routes(page, overrides={"/api/updates": {"configured": True, "row": row}})
        page.goto(url + "#services")
        page.wait_for_selector("#updates:visible", timeout=10000)
        page.locator("#updates-body .pihole-card").click()
        page.wait_for_selector("#job-log-dialog[open]", timeout=10000)
        geo = page.evaluate("""() => {
            const d = document.getElementById('job-log-dialog');
            const find = t => [...d.querySelectorAll('span.sm, div.sm')].find(e => e.textContent.includes(t));
            const o = find('From Debian'), r = find('In the order Proxmox lists them');
            if (!o || !r) return null;
            const a = o.getBoundingClientRect(), b = r.getBoundingClientRect();
            return { originDisplay: getComputedStyle(o).display, orderDisplay: getComputedStyle(r).display,
                     originText: o.textContent, orderText: r.textContent, originBottom: a.bottom, orderTop: b.top };
        }""")
        tag = f"updates pop-up origin line ({width}px)"
        check(f"{tag}: both lines are found", geo is not None)
        if geo:
            check(f"{tag}: the origin line is a block", geo["originDisplay"] == "block", geo["originDisplay"])
            check(f"{tag}: the order line starts on its own line", geo["orderTop"] >= geo["originBottom"] - 1, f"{geo['originBottom']} vs {geo['orderTop']}")
            check(f"{tag}: the origin text is not joined to the next sentence", "12In" not in geo["originText"] and geo["originText"].strip() == "From Debian 2, From Proxmox 1", geo["originText"])
        check(f"{tag}: no console errors", not errors, "; ".join(errors[:2]))
        if width == 390:
            page.screenshot(path=os.path.join(os.environ.get("SHOT_DIR", "/tmp"), "updates-popup-origin-390.png"))
        ctx.close()


def image_updates_card_checks(browser, url):
    """#26 first slice: the container image card on the Services tab. Read-only; counts and image names only.
    States: newer image found, all current, pinned, built locally, registry needs sign-in, rate limit, no answer,
    too many containers, and off (switch set to off). Never says "up to date" for a pinned or local image.
    Sample names on 192.0.2.x only; no real host is contacted."""
    def host(rows=None, ok=True, error=None):
        return {"host": "sample-host", "ok": ok, "error": error,
                "rows": rows if rows is not None else [], "checked_at": int(time.time()) - 3600}

    rows_all = [
        {"name": "web-sample", "image": "docker.io/library/nginx:1.27", "state": "newer", "word": "Newer image available"},
        {"name": "notes-sample", "image": "ghcr.io/example/notes:latest", "state": "current", "word": "Up to date"},
        {"name": "db-sample", "image": "docker.io/library/postgres:16.2", "state": "pinned", "word": "Pinned"},
        {"name": "local-sample", "image": "localhost/app:dev", "state": "local", "word": "Can't check: built locally"},
        {"name": "priv-sample", "image": "registry.example.net/team/api:latest", "state": "private",
         "word": "Can't check: the registry needs a sign-in"},
        {"name": "rate-sample", "image": "docker.io/library/redis:latest", "state": "rate",
         "word": "Can't check: registry rate limit reached"},
    ]
    cases = [
        ("mixed states", {"configured": True, "enabled": True, "hosts": [host(rows_all)]},
         ["1 newer", "Newer image available", "Pinned", "Can't check: built locally", "Can't check: the registry needs a sign-in"], None),
        ("nothing newer", {"configured": True, "enabled": True, "hosts": [host(rows_all[1:2])]},
         ["No newer images", "Up to date"], "Newer image"),
        ("no host answered", {"configured": True, "enabled": True,
                              "hosts": [host(ok=False, error="The container list could not be read.")]},
         ["Can't check", "The container list could not be read."], "No newer images"),
        ("too many", {"configured": True, "enabled": True,
                      "hosts": [host([{"name": "many-sample", "image": "docker.io/library/x:latest",
                                       "state": "skipped", "word": "Not checked: too many containers on this host"}])]},
         ["Not checked: too many containers on this host"], "Up to date"),
    ]
    for width in (1280, 390):
        for label, reply, wants, banned in cases:
            ctx, page, errors = new_page(browser, width, 900, theme="dark")
            install_routes(page, overrides={"/api/image-updates": reply})
            page.goto(url + "#services")
            page.wait_for_selector("#services-view", state="attached")
            tag = f"image updates {label} ({width}px)"
            page.wait_for_selector("#updates:visible", timeout=10000)
            text = page.locator("#updates").text_content()
            for want in wants:
                check(f"{tag}: shows '{want}'", want in text, text[:200])
            if banned:
                check(f"{tag}: does not show '{banned}'", banned not in text, text[:200])
            rows_text = page.evaluate("() => [...document.querySelectorAll('#updates tr')].map(tr => tr.textContent)")
            bad = [t for t in rows_text if ("db-sample" in t or "local-sample" in t) and "Up to date" in t]
            check(f"{tag}: never says up to date for a pinned or local image", not bad, "; ".join(bad))
            check(f"{tag}: no console errors", not errors, "; ".join(errors[:2]))
            if width == 390:
                box = page.locator("#updates").bounding_box()
                check(f"{tag}: the card fits the phone width", box is not None and box["width"] <= 390, str(box))
            ctx.close()

    ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
    install_routes(page, overrides={"/api/image-updates": {"configured": True, "enabled": False, "hosts": []}})
    page.goto(url + "#services")
    page.wait_for_selector("#updates:visible", timeout=10000)
    text = page.locator("#updates").text_content()
    check("image updates off: the card says the check is off", "off" in text.lower(), text[:200])
    check("image updates off: no console errors", not errors, "; ".join(errors[:2]))
    ctx.close()


def phone_card_button_checks(browser, url):
    """Services cards on a phone (390 px): the Refresh and Hide buttons sit at the right edge of the card,
    whether the title is short (GitHub) or long (Internet outages, Proxmox updates). Sample data only."""
    now = int(time.time())
    up = {"configured": True, "targets": ["example.net"], "error": None, "state": "up", "since": now - 7200,
          "last_check": now - 40, "keep_days": 30, "failing": 0, "watch_since": now - 86400 * 20, "outages": []}
    gh = {"configured": True, "row": {"ok": True, "error": None, "name": "homelab", "open": 2, "failing": 0, "checked_at": now - 30}}
    upd = {"configured": True, "row": {"ok": True, "error": None, "total": 3, "security": 1, "names": ["openssl"], "age_known": False}}
    cases = [("internet", "internet", {"/api/internet-outages": up}),
             ("updates", "updates", {"/api/updates": upd}),
             ("github", "github", {"/api/github": gh})]
    box_js = """(id) => { const s = document.getElementById(id); const b = sel => { const e = s.querySelector(sel); if (!e) return null;
        const r = e.getBoundingClientRect(); return { x: r.x, right: r.right, top: r.top }; };
        return { card: s.getBoundingClientRect().right, hide: b('.collapse-btn'), refresh: b('.refresh-one') }; }"""
    for label, sec_id, overrides in cases:
        ctx, page, errors = new_page(browser, 390, 900, theme="dark")
        install_routes(page, overrides=overrides)
        page.goto(url + "#services")
        page.wait_for_selector("#services-view", state="attached")
        page.wait_for_selector(f"#{sec_id}:not([hidden])", timeout=10000)
        page.wait_for_timeout(500)
        m = page.evaluate(box_js, sec_id)
        tag = f"phone card buttons {label} (390px)"
        check(f"{tag}: Hide sits at the card's right edge", m["hide"] and abs(m["card"] - 14 - m["hide"]["right"]) <= 2, str(m))
        check(f"{tag}: Refresh sits just left of Hide", m["refresh"] and m["hide"] and 0 < m["hide"]["x"] - m["refresh"]["right"] <= 12, str(m))
        check(f"{tag}: no console errors", not errors, "; ".join(errors[:2]))
        ctx.close()


def image_updates_long_names_checks(browser, url):
    """#26 layout (review of #274): real-length names in the Containers table. The Status column must stay
    on screen inside the card, and the page must not scroll sideways, at 1280 and 390 px. Sample names only."""
    now = int(time.time())
    rows = [
        {"name": "vaultwarden-prev-20261223-150349", "image": "docker.io/vaultwarden/server:1.33.2", "state": "pinned", "word": "Pinned"},
        {"name": "parley_controller-frontend-1", "image": "localhost/parley_controller-frontend:latest",
         "state": "local", "word": "Can't check: built locally"},
        {"name": "notes-sample", "image": "ghcr.io/example/notes-with-a-very-long-image-path-name:latest",
         "state": "current", "word": "Up to date"},
    ]
    reply = {"configured": True, "enabled": True,
             "hosts": [{"host": "sample-host", "ok": True, "error": None, "rows": rows, "checked_at": now - 600}]}
    for width in (1280, 390):
        ctx, page, errors = new_page(browser, width, 900, theme="dark")
        install_routes(page, overrides={"/api/image-updates": reply})
        page.goto(url + "#services")
        page.wait_for_selector("#updates:visible", timeout=10000)
        page.click("#updates details.svc-detail summary")
        page.wait_for_selector("#updates table.img-tbl", state="visible", timeout=5000)
        tag = f"image table long names ({width}px)"
        m = page.evaluate("""() => {
            const card = document.querySelector('#updates').getBoundingClientRect();
            const status = [...document.querySelectorAll('#updates table.img-tbl th')].find(t => t.textContent.trim() === 'Status');
            const sr = status.getBoundingClientRect();
            const cells = [...document.querySelectorAll('#updates table.img-tbl td:nth-child(3)')].map(td => td.getBoundingClientRect().right);
            return { cardRight: card.right, statusRight: sr.right, cellMax: Math.max(...cells),
                     pageScroll: document.documentElement.scrollWidth, viewport: window.innerWidth };
        }""")
        if width == 1280:
            check(f"{tag}: the Status column is shown inside the card",
                  m["statusRight"] <= m["cardRight"] + 1 and m["cellMax"] <= m["cardRight"] + 1, str(m))
        else:  # on a phone the table stacks: each row's status word is the line under the name and image
            words = page.locator("#updates table.img-tbl td", has_text="Can't check: built locally")
            check(f"{tag}: the status word is shown inside the card",
                  words.count() == 1 and words.is_visible() and m["cellMax"] <= m["cardRight"] + 1, str(m))
        check(f"{tag}: the page does not scroll sideways", m["pageScroll"] <= m["viewport"], str(m))
        check(f"{tag}: the long names are all shown", page.locator("#updates table.img-tbl td").filter(has_text="vaultwarden-prev-20261223-150349").count() == 1)
        check(f"{tag}: no console errors", not errors, "; ".join(errors[:2]))
        ctx.close()


def stop_hold_checks(browser, url):
    """Issue #20: a running VM has one "Power off…" button. It opens a pop-up with a 2-second hold or the VM name typed in.
    Opening, Escape, Cancel, letting go early or leaving the button send nothing; the page refreshing does not cut a hold. Desktop and 390 px.
    Only the mocked API is called (sample VM vm_example_b, vmid 110); no real VM is touched."""
    stop_path = "/api/vms/110/stop"

    def open_page(actions, width=1280, refuse=False):
        ctx, page, errors = new_page(browser, width, 900, theme="dark")
        install_routes(page, actions=actions)
        if refuse:
            def fail(route):
                actions.append((route.request.method, urlparse(route.request.url).path, None))
                route.fulfill(status=403, json={"detail": "Proxmox accepted the token, but it lacks a permission"})
            page.route("**/api/vms/110/stop", fail)
        page.goto(url + "#metrics")
        page.wait_for_selector("#vms-body .card", state="attached")
        open_folded(page, "vms")
        return ctx, page, errors

    def card(page):
        return page.locator("#vms-body .card", has_text="vm_example_b")

    def power_button(page):
        return card(page).get_by_role("button", name="Power off…")

    def open_popup(page):
        power_button(page).click()
        page.wait_for_selector("#form-dialog[open]")

    def hold_button(page):
        return page.locator("#form-dialog").get_by_role("button", name=re.compile(r"^Hold 2 seconds to power off"))

    def press(page, hold_ms, leave_to=None):
        hold_button(page).scroll_into_view_if_needed()
        box = hold_button(page).bounding_box()
        page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
        page.mouse.down()
        page.wait_for_timeout(hold_ms)
        if leave_to:
            page.mouse.move(*leave_to)
        page.mouse.up()
        page.wait_for_timeout(300)

    def stops(actions):
        return [a for a in actions if a[0] == "POST" and a[1] == stop_path]

    def hold_through_refresh(page):
        hold_button(page).scroll_into_view_if_needed()
        box = hold_button(page).bounding_box()
        page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
        page.mouse.down()
        page.wait_for_timeout(800)
        page.evaluate("refreshAll()")
        page.wait_for_timeout(1700)
        page.mouse.up()
        page.wait_for_timeout(300)

    # The card: one wide Power off… button, and none of the old stop controls.
    actions = []
    ctx, page, errors = open_page(actions)
    check("power off: the card has one Power off… button", power_button(page).count() == 1)
    text = card(page).inner_text()
    check("power off: the card has no old stop text or hold button", "Type name to stop" not in text and "Stop (pull the plug)" not in text and "Use only if" not in text and card(page).get_by_role("button", name=re.compile(r"Stop")).count() == 0)
    check("power off: Reboot and Shutdown stay on the card", card(page).get_by_role("button", name="Reboot").count() == 1 and card(page).get_by_role("button", name="Shutdown").count() == 1)

    # Opening the pop-up sends nothing; the title and warning are as agreed.
    open_popup(page)
    check("power off: opening the pop-up sends nothing", not stops(actions), str(actions))
    check("power off: the pop-up title names the VM", "Power off vm_example_b?" in page.inner_text("#form-dialog"))
    check("power off: the pop-up says when to use it", "Use only if Shutdown does not work. Unsaved data is lost." in page.inner_text("#form-dialog"))
    check("power off: the confirm button says Power off VM", page.locator("#form-dialog button.primary").inner_text().strip() == "Power off VM")

    # Letting go early, or leaving the button before the 2 seconds, sends nothing.
    press(page, 700)
    page.wait_for_timeout(1700)
    check("power off: letting go early sends nothing", not stops(actions), str(actions))
    box = hold_button(page).bounding_box()
    press(page, 700, leave_to=(box["x"] + box["width"] / 2, 5))
    page.wait_for_timeout(1700)
    check("power off: leaving the button before 2 s sends nothing", not stops(actions), str(actions))

    # The page refreshing during a hold does not cut it: the pop-up is not redrawn, so one stop is sent.
    hold_button(page).scroll_into_view_if_needed()
    box = hold_button(page).bounding_box()
    page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
    page.mouse.down()
    page.wait_for_timeout(800)
    check("power off: the hold shows progress while held", "holding" in (hold_button(page).get_attribute("class") or ""))
    check("power off: nothing is sent before 2 s", not stops(actions), str(actions))
    page.evaluate("refreshAll()")
    page.wait_for_timeout(1700)
    page.mouse.up()
    page.wait_for_timeout(300)
    check("power off: a full hold through a list refresh sends one stop", len(stops(actions)) == 1, str(actions))
    check("power off: the pop-up closes after the hold", not page.is_visible("#form-dialog[open]"))
    check("power off: no console errors", not errors, str(errors[:2]))
    ctx.close()

    # Escape and Cancel mid-hold send nothing.
    actions = []
    ctx, page, errors = open_page(actions)
    open_popup(page)
    hold_button(page).scroll_into_view_if_needed()
    box = hold_button(page).bounding_box()
    page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
    page.mouse.down()
    page.wait_for_timeout(800)
    page.keyboard.press("Escape")
    page.mouse.up()
    page.wait_for_timeout(2000)
    check("power off: Escape mid-hold closes and sends nothing", not page.is_visible("#form-dialog[open]") and not stops(actions), str(actions))
    open_popup(page)
    page.locator("#form-dialog .modal-actions button", has_text="Cancel").click()
    check("power off: Cancel closes without sending", not page.is_visible("#form-dialog[open]") and not stops(actions), str(actions))
    ctx.close()

    # The keyboard holds too: Space held briefly does nothing; Enter held 2 seconds sends one stop.
    actions = []
    ctx, page, errors = open_page(actions)
    open_popup(page)
    hold_button(page).focus()
    page.keyboard.down("Space")
    page.wait_for_timeout(500)
    page.keyboard.up("Space")
    page.wait_for_timeout(2000)
    check("power off: a short Space tap sends nothing", not stops(actions), str(actions))
    hold_button(page).focus()
    page.keyboard.down("Enter")
    page.wait_for_timeout(2300)
    page.keyboard.up("Enter")
    page.wait_for_timeout(300)
    check("power off: Enter held 2 seconds sends one stop", len(stops(actions)) == 1, str(actions))
    ctx.close()

    # A refused stop says so, and the card button works again.
    actions = []
    ctx, page, errors = open_page(actions, refuse=True)
    open_popup(page)
    press(page, 2300)
    page.wait_for_selector("text=Failed stop on vm_example_b", timeout=5000)
    check("power off: a refused stop says it failed, with the reason", "lacks a permission" in page.inner_text("#toast"), page.inner_text("#toast")[:200])
    page.wait_for_timeout(300)
    check("power off: after a refusal Power off… works again", power_button(page).is_enabled())
    ctx.close()

    # The typed name: wrong is refused and sends nothing; exact sends one stop.
    actions = []
    ctx, page, errors = open_page(actions)
    open_popup(page)
    page.fill("#form-dialog input", "vm_example_x")
    page.click("#form-dialog button.primary")
    page.wait_for_selector("#form-dialog .notice.err")
    check("power off: a wrong name is refused and nothing is sent", "does not match" in page.inner_text("#form-dialog") and not stops(actions), str(actions))
    page.fill("#form-dialog input", "vm_example_b")
    page.click("#form-dialog button.primary")
    page.wait_for_timeout(400)
    check("power off: the exact name sends one stop", len(stops(actions)) == 1, str(actions))
    ctx.close()

    # 390 px: the card button and the pop-up fit, and the hold works through a list refresh.
    actions = []
    ctx, page, errors = open_page(actions, width=390)
    check("power off at 390 px: no page overflow on the card", overflow_of(page) <= 0, str(overflow_of(page)))
    open_popup(page)
    fits = page.evaluate("() => { const r = document.querySelector('#form-dialog').getBoundingClientRect(); return r.left >= 0 && r.right <= innerWidth; }")
    check("power off at 390 px: the pop-up fits the screen", fits)
    hold_through_refresh(page)
    check("power off at 390 px: a full hold through a refresh sends one stop", len(stops(actions)) == 1, str(actions))
    check("power off at 390 px: no console errors", not errors, str(errors[:2]))
    ctx.close()


def activity_log_checks(browser, url):
    """Issue #22: the action log is an admin-only Settings page. Admins see the table, the filters narrow it, the
    period asks the server for the matching days, and a failed or unfinished action says so. Members do not see it.
    Sample data only (Ann, Sam, vm_example_a, vm-sample-b, 192.0.2.x)."""
    now = time.time()
    entries = [
        {"id": "a1", "time": now - 600, "who": "Ann", "target": "VM 201 on node-1", "action": "start", "ok": True, "result": ""},
        {"id": "a2", "time": now - 300, "who": "Sam", "target": "VM 202 on node-1", "action": "stop", "ok": False, "result": "Proxmox returned HTTP 500"},
        {"id": "a3", "time": now - 60, "who": "Sam", "target": "vm-sample-b on node-2", "action": "reboot", "ok": None, "result": "Unknown: the dashboard stopped before the result was written"},
    ]
    admin = {"/api/session": {"setup_needed": False, "person": {"id": "p1", "name": "Ann", "admin": True}}, "/api/activity": {"items": entries},
             "/api/calendar/sources": {"calendars": [], "available": [], "available_error": "", "people": [], "saved": True},
             "/api/people": {"items": []}, "/api/config/settings": {"store_ok": True, "error": "", "items": []},
             "/api/config/secrets": {"store_ok": True, "error": "", "items": []},
             "/api/bookmarks/settings": {"revision": "sample-1", "data": {"groups": [], "services": [], "hosts": {}}, "view": {"groups": [], "services": []}}}
    ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
    install_routes(page, overrides=admin)
    bad = []
    page.on("response", lambda r: bad.append(f"{r.status} {urlparse(r.url).path}") if r.status >= 400 else None)
    page.goto(url + "#settings")
    page.click('.set-nav button[data-page="activity"]')
    page.wait_for_selector('[data-settings-page="activity"]:not([hidden])')
    rows =page.locator("#activity .activity-log tbody tr").count()
    check("activity log: admin sees all three entries", rows == 3, str(rows))
    text = page.inner_text("#activity")
    check("activity log: the footer says what is kept and for how long", "Kept 90 days." in text and "No PINs, tokens or request text are stored." in text)
    check("activity log: a failed action is marked failed with its result", "Failed" in text and "Proxmox returned HTTP 500" in text)
    check("activity log: an unfinished action says so", "Not finished" in text)
    page.select_option('#activity select[aria-label="Person"]', "Sam")
    page.wait_for_function("document.querySelectorAll('#activity .activity-log tbody tr').length === 2")
    check("activity log: the Person filter narrows the rows", page.locator("#activity .activity-log tbody tr").count() == 2)
    page.select_option('#activity select[aria-label="Target"]', "VM 202 on node-1")
    page.wait_for_function("document.querySelectorAll('#activity .activity-log tbody tr').length === 1")
    check("activity log: both filters together leave one row", page.locator("#activity .activity-log tbody tr").count() == 1)
    page.select_option('#activity select[aria-label="Person"]', "")
    page.select_option('#activity select[aria-label="Target"]', "")
    with page.expect_request(lambda r: "/api/activity?day_from=" in r.url and "day_to=" in r.url) as req:
        page.select_option('#activity select[aria-label="Period"]', "30")
    check("activity log: the period asks the server for the matching days", "day_from=" in req.value.url, req.value.url)
    table_text = page.inner_text("#activity .activity-log")
    check("activity log: the table shows no PIN or token", not re.search(r"\bpin\b|token", table_text, re.IGNORECASE), table_text[:200])
    check("activity log: no console errors", not errors, f"{errors[:2]} failed responses: {sorted(set(bad))}")
    ctx.close()

    # The server cut the list: the page says so, and the entries it did send still show.
    ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
    install_routes(page, overrides={**admin, "/api/activity": {"items": entries, "limit": 2000, "truncated": True}})
    page.goto(url + "#settings")
    page.click('.set-nav button[data-page="activity"]')
    page.wait_for_selector('[data-settings-page="activity"]:not([hidden])')
    notice = page.inner_text("#activity")
    check("activity log: a cut-off list says how many newest actions are shown", "Only the newest 2000 actions are shown" in notice, notice[:160])
    check("activity log: the entries that did arrive still show", page.locator("#activity .activity-log tbody tr").count() == 3)
    ctx.close()

    # Members do not see the page or the request.
    ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
    install_routes(page, overrides={"/api/session": {"setup_needed": False, "person": {"id": "p2", "name": "Mia", "admin": False}}, "/api/activity": (403, "Admins only")})
    page.goto(url + "#settings")
    page.wait_for_selector("#settings-view")
    page.wait_for_timeout(500)
    check("activity log: a member does not see the Action log page", page.locator("#activity").count() == 0 and page.locator('text=Action log').count() == 0)
    ctx.close()

    # Phone width: the filters and table fit without sideways scrolling.
    ctx, page, errors = new_page(browser, 390, 844, theme="dark", touch=True)
    install_routes(page, overrides=admin)
    page.goto(url + "#settings")
    page.click('.set-nav button[data-page="activity"]')
    page.wait_for_selector('[data-settings-page="activity"]:not([hidden])')
    check("activity log: phone width without sideways scrolling", overflow_of(page) <= 0, str(overflow_of(page)))
    ctx.close()


def container_refresh_loop_checks(browser, url):
    """Issue #139 review: a page that opens with a refresh running must stop asking for containers once the refresh
    ends. A stateful stand-in for the server: the first read says refreshing, every later read says it is done.
    Sample data only."""
    def ct(name, status):
        return {"id": name, "name": name, "image": "registry.example.test/" + name, "status": status, "ports": [], "cpu": None, "mem_pct": 0, "mem_usage": "", "host": "container-host-a", "host_ip": "192.0.2.10"}
    reads = {"n": 0}
    def stateful(route):
        reads["n"] += 1
        host = {"host": "container-host-a", "host_ip": "192.0.2.10", "ok": True, "error": None, "failures": 0,
                "read_at": time.time() - 600, "fresh": reads["n"] > 1,
                "containers": [ct("web", "running")]}
        route.fulfill(json={**S.HOSTS, "hosts": [host], "refreshing": reads["n"] == 1})
    ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
    install_routes(page, overrides={"/api/containers": {"hosts": []}})
    page.route("**/api/containers*", stateful)
    page.goto(url + "#infrastructure")
    page.wait_for_function("document.querySelector('#ct-notice').innerText.includes('Checking now')", timeout=10000)
    page.wait_for_function("!document.querySelector('#ct-notice').innerText.includes('Checking now')", timeout=10000)
    check("containers refresh loop: 'Checking now' goes away after the refresh ends", True, f"reads so far {reads['n']}")
    settled = reads["n"]
    page.wait_for_timeout(6000)
    check("containers refresh loop: the page stops asking for containers once the refresh has ended", reads["n"] == settled and settled <= 3, f"reads at settle {settled}, after 6 s {reads['n']}")
    check("containers refresh loop: no console errors", not errors, "; ".join(errors[:2]))
    ctx.close()


def phone_layout_checks(browser, url):
    """Issues #134 and #135 at 390 px: the Infrastructure Jump to row wraps and the host cards sit in one column;
    the Down alerts history keeps each label in one column with its value to the right, and every Settings
    sub-tab shows. Sample data only."""
    ctx, page, errors = new_page(browser, 390, 844, theme="dark")
    install_routes(page)
    page.goto(url + "#infrastructure")
    page.wait_for_selector("nav.sections a", state="attached")
    links = page.locator("nav.sections[data-view=metrics] a:visible")
    rights = [links.nth(i).bounding_box()["x"] + links.nth(i).bounding_box()["width"] for i in range(links.count())]
    check("phone-135: every Jump to link is on screen", links.count() > 0 and all(r <= 390 for r in rights), f"rightmost {round(max(rights)) if rights else 0}px")
    check("phone-135: the Jump to row does not scroll sideways", page.evaluate("document.querySelector('nav.sections[data-view=metrics]').scrollWidth <= document.querySelector('nav.sections[data-view=metrics]').clientWidth + 1"))
    cards = page.locator(".kpis > .card")
    lefts = {round(cards.nth(i).bounding_box()["x"]) for i in range(cards.count())}
    check("phone-135: the host cards are in one column (no card left alone in a row)", cards.count() >= 2 and len(lefts) == 1, f"{cards.count()} cards, {len(lefts)} columns")
    check("phone-135: no horizontal page overflow", overflow_of(page) <= 0, f"overflow {overflow_of(page)}px")
    check("phone-135: no console errors", not errors, "; ".join(errors[:2]))
    ctx.close()

    site = RealApp()
    AlertHistory(pathlib.Path(site.folder.name) / "alert_history.jsonl").record("Plex", "down", False, "ntfy refused the message (HTTP 500), so the alert was not delivered to the phone")
    AlertHistory(pathlib.Path(site.folder.name) / "alert_history.jsonl").record("Pi-hole", "recovered", True)
    ctx, page, errors = signed_in_page(site, browser, 390, 844, theme="dark")
    page.goto(site.url + "#settings")
    page.locator("nav.set-nav button[data-page=alerts]").click()
    page.wait_for_selector(".alert-history tbody tr", state="visible")
    subs = page.locator("nav.set-nav button")
    sub_rights = [subs.nth(i).bounding_box()["x"] + subs.nth(i).bounding_box()["width"] for i in range(subs.count())]
    check("phone-134: every Settings sub-tab is on screen (none cut off)", subs.count() > 0 and all(r <= 390 for r in sub_rights), f"rightmost {round(max(sub_rights)) if sub_rights else 0}px")
    rows = page.locator(".alert-history tbody tr")
    check("phone-134: each history cell is a label-left, value-right pair", rows.count() == 2 and page.evaluate(
        "[...document.querySelectorAll('.alert-history tbody td[data-label]')].length > 0 && [...document.querySelectorAll('.alert-history tbody td[data-label]')].every(td => getComputedStyle(td).textAlign === 'right' && getComputedStyle(td).display === 'flex' && getComputedStyle(td, '::before').textAlign === 'left')"))
    note = page.locator(".alert-history td[data-label=Note]", has_text="ntfy refused")
    box = note.bounding_box()
    check("phone-134: the Note value stays on screen", box is not None and box["x"] + box["width"] <= 390 and "ntfy refused" in note.inner_text(), f"right edge {round(box['x'] + box['width']) if box else 0}px")
    check("phone-134: no horizontal page overflow", overflow_of(page) <= 0, f"overflow {overflow_of(page)}px")
    other = [e for e in errors if "503 (Service Unavailable)" not in e]
    check("phone-134: no console errors except the unset Proxmox reads", not other, "; ".join(other[:2]))
    ctx.close()


def speedtracker_checks(browser, url):
    """Issue #147: the Speedtest Tracker card on the Services tab. Sample data and example addresses only.
    A missing figure shows as not measured, never 0; a failed run and an old result are said so; the Home Assistant
    speed card waits while the tracker is set up."""
    addr = "https://192.0.2.70"
    now = time.time()
    good = {"ok": True, "stale": False, "error": None, "state": "ok", "download_mbps": 912.4, "upload_mbps": 44.1,
            "ping_ms": 9.8, "ran_at": "2026-12-23 06:00:00", "status": "completed", "old": False, "at": now}
    def reply(row):
        return {"configured": True, "url": addr, "row": row}
    cases = [
        ("configured", reply(good), "912.4 Mbps", None),
        ("no result", reply({**good, "state": "none", "download_mbps": None, "upload_mbps": None, "ping_ms": None, "ran_at": None}), "No result yet", None),
        ("not measured", reply({**good, "state": "not-measured", "download_mbps": None, "upload_mbps": None, "ping_ms": None}), "Not measured", "0 Mbps"),
        ("failed run", reply({**good, "state": "not-finished", "status": "failed", "download_mbps": None, "upload_mbps": None, "ping_ms": None}), "did not finish (failed)", "Mbps"),
        ("error", reply({**good, "ok": False, "stale": False, "state": "error", "error": "could not reach the tracker", "download_mbps": None, "upload_mbps": None, "ping_ms": None, "ran_at": None, "status": None, "at": None}), "Could not be read: could not reach the tracker", "Mbps"),
        ("old data", reply({**good, "ok": False, "stale": True, "error": "could not reach the tracker"}), "Old data", None),
        ("old result", reply({**good, "old": True, "ran_at": "2026-12-10 06:00:00"}), "over two days old", None),
    ]
    for name, body, expect, absent in cases:
        for label, width, height in (("", 1280, 900), (" phone", 390, 844)):
            if label and name not in ("configured", "error"):
                continue
            ctx, page, errors = new_page(browser, width, height, theme="dark")
            install_routes(page, overrides={"/api/speedtest-tracker": body, "/api/smarthome": SMART_REPLY})
            page.goto(url + "#services")
            page.wait_for_selector("#speedtracker:visible")
            card = page.inner_text("#speedtracker-body")
            check(f"speedtracker {name}{label}: the card shows what the tracker reported", expect in card, card[:120])
            if absent:
                check(f"speedtracker {name}{label}: nothing is shown as a figure it does not have", absent not in card, card[:120])
            if name == "configured":
                check("speedtracker: the Home Assistant speed card waits while the tracker is set up", not page.is_visible("#speed") and not page.is_visible("#jump-speed"))
                check("speedtracker: the card links to the tracker", page.get_attribute("#speedtracker a", "href") == addr)
                check("speedtracker: the card and its jump link show", page.is_visible("#jump-speedtracker") and not page.is_visible("#services-empty"))
            check(f"speedtracker {name}{label}: no horizontal page overflow", overflow_of(page) <= 0, f"overflow {overflow_of(page)}px")
            check(f"speedtracker {name}{label}: no console errors", not errors, "; ".join(errors[:2]))
            ctx.close()

    ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
    install_routes(page, overrides={"/api/speedtest-tracker": {"configured": False, "url": "", "row": None}, "/api/smarthome": SMART_REPLY})
    page.goto(url + "#services")
    page.wait_for_selector("#speed:visible")
    check("speedtracker not set up: the card is hidden", not page.is_visible("#speedtracker") and not page.is_visible("#jump-speedtracker"))
    check("speedtracker not set up: the Home Assistant speed card still shows", page.is_visible("#speed"))
    check("speedtracker not set up: no console errors", not errors, "; ".join(errors[:2]))
    ctx.close()


def folded_card_checks(browser, url):
    """Folded sections as cards (#141): state pill, a Show control that says what it opens, whole-card click, keyboard, Refresh on its own, phone width."""
    pools = len(S.STORAGE["items"])
    ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
    install_routes(page)
    page.goto(url + "#infrastructure")
    page.wait_for_selector("#storage .fold-pill", state="attached")
    page.wait_for_function("document.querySelector('#storage .collapse-btn').textContent.includes('Show')")
    folded = lambda sid: "collapsed" in (page.locator(f"#{sid}").get_attribute("class") or "")
    pill = page.locator("#storage .fold-pill").inner_text()
    btn = page.locator("#storage .collapse-btn").inner_text()
    check("folded card: storage is a card with its state pill", folded("storage") and pill == "All good", pill)
    check("folded card: the Show control says what it opens", re.fullmatch(rf"Show {pools} pools? ›", btn) is not None, btn)
    check("folded card: no horizontal page overflow at desktop", overflow_of(page) <= 0, f"overflow {overflow_of(page)}px")
    page.evaluate("document.querySelector('#storage').scrollIntoView({block: 'center'})")
    title = page.locator("#storage h2").bounding_box()
    page.mouse.click(title["x"] + title["width"] / 2, title["y"] + title["height"] / 2)  # the whole card is the button, so a click on the title opens it
    check("folded card: a click on the title opens the section", not folded("storage") and page.locator("#storage .collapse-btn").inner_text() == "Hide")
    page.locator("#storage .collapse-btn").click()  # Hide folds it again
    page.wait_for_function("document.querySelector('#storage').classList.contains('collapsed')")
    page.locator("#storage .collapse-btn").focus()
    page.keyboard.press("Enter")
    check("folded card: Enter on the focused Show button opens it", not folded("storage"))
    page.locator("#storage .collapse-btn").click()
    page.locator("#storage .collapse-btn").focus()
    page.keyboard.press("Space")
    check("folded card: Space on the focused Show button opens it", not folded("storage"))
    page.locator("#storage .collapse-btn").click()
    page.keyboard.press("Tab")
    page.keyboard.press("Shift+Tab")
    ring = page.evaluate("getComputedStyle(document.querySelector('#storage')).outlineStyle")
    check("folded card: a keyboard-focused card shows a visible focus ring", ring == "solid", ring)
    page.evaluate("document.querySelector('#storage').scrollIntoView({block: 'center'})")
    refresh = page.locator("#storage .refresh-one")
    refresh.click()
    check("folded card: Refresh works on its own and does not open the card", folded("storage") and refresh.count() == 1)
    check("folded card: no console errors", not errors, "; ".join(errors)[:200])
    ctx.close()

    ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
    install_routes(page, overrides={"/api/storage": {"items": [dict(i, used_pct=92) if n == 0 else i for n, i in enumerate(S.STORAGE["items"])]}})
    page.goto(url + "#infrastructure")
    page.wait_for_function("document.querySelector('#storage .fold-pill') && document.querySelector('#storage .fold-pill').textContent.includes('Nearly full')")
    folded = lambda sid: "collapsed" in (page.locator(f"#{sid}").get_attribute("class") or "")
    pill = page.locator("#storage .fold-pill").inner_text()
    check("problem state: an open card shows a warning pill and a Hide control", not folded("storage") and pill == "Nearly full" and page.locator("#storage .collapse-btn").inner_text() == "Hide", pill)
    check("problem state: no console errors", not errors, "; ".join(errors)[:200])
    ctx.close()

    ctx, page, errors = new_page(browser, 390, 844, theme="dark")
    install_routes(page)
    page.goto(url + "#infrastructure")
    page.wait_for_function("document.querySelector('#storage .collapse-btn').textContent.includes('Show')")
    box = page.locator("#storage").bounding_box()
    btn_box = page.locator("#storage .collapse-btn").bounding_box()
    check("folded card phone: the card is full width", box is not None and box["width"] >= 390 - 40, str(box))
    check("folded card phone: the Show control sits inside the card", btn_box is not None and box is not None and btn_box["x"] >= box["x"] and btn_box["x"] + btn_box["width"] <= box["x"] + box["width"])
    check("folded card phone: no horizontal page overflow", overflow_of(page) <= 0, f"overflow {overflow_of(page)}px")
    check("folded card phone: no console errors", not errors, "; ".join(errors)[:200])
    ctx.close()


def folded_state_checks(browser, url):
    """Folded cards (#146): every state names itself. Empty and load-error states never say All good, one item reads
    'needs attention', the Show control names what it opens even without a count, and the layout follows the approved design."""
    def ct(name, status):
        return {"id": name, "name": name, "image": "registry.example.test/" + name, "status": status, "ports": [], "cpu": 1, "mem_pct": 0, "mem_usage": "300MB / 8GB"}
    def host(name, ip, rows):
        return {"host": name, "host_ip": ip, "ok": True, "error": None, "containers": [{**r, "host": name, "host_ip": ip} for r in rows]}
    cases = [
        ("storage", {"/api/storage": {"items": []}}, "Nothing visible", "Show details ›", "storage with no pools"),
        ("storage", {"/api/storage": (500, "Proxmox returned HTTP 500")}, "Could not be read", "Show details ›", "storage load error"),
        ("vms", {"/api/vms": []}, "Nothing visible", "Show details ›", "VMs with none on the node"),
        ("vms", {"/api/vms": (500, "Proxmox returned HTTP 500")}, "Could not be read", "Show details ›", "VMs load error"),
        ("containers", {"/api/containers": {"hosts": []}}, "No hosts", "Show details ›", "containers with no hosts"),
        ("containers", {"/api/containers": {"hosts": [host("container-host-a", "192.0.2.10", [])]}}, "Nothing visible", "Show details ›", "containers on a host with none"),
        ("containers", {"/api/containers": {"hosts": [host("container-host-a", "192.0.2.10", [ct("db", "exited")])]}}, "1 needs attention", "Show 1 container ›", "one container needs attention"),
        ("containers", {"/api/containers": (500, "Docker hosts timed out")}, "Could not be read", "Show details ›", "containers load error"),
    ]
    for sid, overrides, pill_text, show_text, label in cases:
        ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
        install_routes(page, overrides=overrides)
        page.goto(url + "#infrastructure")
        page.wait_for_function(f"(() => {{ const p = document.querySelector('#{sid} .fold-pill'); return !!p && !p.hidden && p.textContent.length > 0; }})()")
        pill = page.locator(f"#{sid} .fold-pill").inner_text()
        check(f"{label}: the card says {pill_text}", pill == pill_text, pill)
        if "collapsed" not in (page.locator(f"#{sid}").get_attribute("class") or ""):
            page.locator(f"#{sid} .collapse-btn").click()  # fold it too, so the folded card is checked as well
            page.wait_for_function(f"document.querySelector('#{sid}').classList.contains('collapsed')")
        pill = page.locator(f"#{sid} .fold-pill").inner_text()
        btn = page.locator(f"#{sid} .collapse-btn").inner_text()
        check(f"{label}: folded, the card keeps its pill and says what Show opens", pill == pill_text and btn == show_text, f"{pill} / {btn}")
        ctx.close()

    ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
    install_routes(page)
    page.goto(url + "#infrastructure")
    page.wait_for_function("document.querySelector('#storage .collapse-btn') && document.querySelector('#storage .collapse-btn').textContent.includes('Show')")
    title = page.locator("#storage h2").bounding_box()
    summary = page.locator("#storage-sub").bounding_box()
    btn = page.locator("#storage .collapse-btn").bounding_box()
    check("folded layout (desktop): the summary sits under the title, left aligned", abs(summary["x"] - title["x"]) < 2 and summary["y"] >= title["y"] + title["height"] - 2, f"title {title}, summary {summary}")
    check("folded layout (desktop): the Show button is on the right, level with the title", btn["x"] >= summary["x"] + summary["width"] - 1 and btn["y"] < summary["y"], f"button {btn}")
    ctx.close()

    ctx, page, errors = new_page(browser, 390, 844, theme="dark")
    install_routes(page)
    page.goto(url + "#infrastructure")
    page.wait_for_function("document.querySelector('#storage .collapse-btn') && document.querySelector('#storage .collapse-btn').textContent.includes('Show')")
    title = page.locator("#storage h2").bounding_box()
    summary = page.locator("#storage-sub").bounding_box()
    btn = page.locator("#storage .collapse-btn").bounding_box()
    check("folded layout (phone): the Show button sits under the title", btn["y"] >= title["y"] + title["height"] - 2 and btn["y"] < summary["y"], f"title {title}, button {btn}")
    check("folded layout (phone): the summary comes after the button", summary["y"] >= btn["y"] + btn["height"] - 2, f"summary {summary}, button {btn}")
    check("folded layout (phone): no console errors", not errors, "; ".join(errors)[:200])
    ctx.close()


def infra_layout_checks(browser, url):
    """Issues #124 and #125: Containers and Certificates fold with a summary, only problems are rows, Show all groups by host,
    sorting by header (desktop) or Sort by (phone), search opens the full list. Sample data only."""
    def ct(name, status, cpu=None, mem=""):
        return {"id": name, "name": name, "image": "registry.example.test/" + name, "status": status, "ports": [], "cpu": cpu, "mem_pct": 0, "mem_usage": mem}
    def host(name, ip, rows):
        return {"host": name, "host_ip": ip, "ok": True, "error": None, "containers": [{**r, "host": name, "host_ip": ip} for r in rows]}
    problems = {"hosts": [
        host("container-host-a", "192.0.2.10", [ct("web", "running", 5, "300MB / 8GB"), ct("db", "exited"), ct("cache", "restarting", 2, "1GB / 8GB")]),
        host("container-host-b", "192.0.2.11", [ct("api", "running", 40, "2GB / 8GB"), ct("ai", "paused", 0, "100MB / 8GB")])]}
    healthy = {"hosts": [host("container-host-a", "192.0.2.10", [ct("web", "running", 5, "300MB / 8GB")])]}
    names = lambda page: page.locator("#ct-body tbody tr td.name-cell b").all_inner_texts()
    for width, label in ((1280, "desktop"), (390, "phone")):
        ctx, page, errors = new_page(browser, width, 900, theme="dark")
        install_routes(page, overrides={"/api/containers": problems})
        page.goto(url + "#infrastructure")
        page.wait_for_selector("#ct-body tbody tr:not(.group-row)")
        check(f"infra {label}: summary counts running, restarting and need attention", page.locator("#ct-sub").inner_text() == "2 running · 1 restarting · 2 need attention", page.locator("#ct-sub").inner_text())
        check(f"infra {label}: a section with a problem opens by itself", "collapsed" not in (page.locator("#containers").get_attribute("class") or ""))
        check(f"infra {label}: only the problems are rows by default, by name", names(page) == ["ai", "cache", "db"], str(names(page)))
        page.get_by_role("button", name="Show all 5").click()
        check(f"infra {label}: Show all lists every container", len(names(page)) == 5, str(names(page)))
        check(f"infra {label}: the full list is grouped by host", page.locator("#ct-body tbody tr.group-row").count() == 2)
        page.get_by_role("button", name="Show only the ones needing attention").click()
        check(f"infra {label}: back to the problems only", names(page) == ["ai", "cache", "db"])
        if width == 1280:
            head = lambda t: page.locator("#ct-body thead th button", has_text=t)
            head("Name").click()  # Name is the default column, so the first click reverses it
            check("containers: Name reverses to Z to A, aria-sort set", names(page) == ["db", "cache", "ai"] and page.locator("#ct-body thead th").first.get_attribute("aria-sort") == "descending", str(names(page)))
            head("Name").click()
            check("containers: Name back to A to Z", names(page) == ["ai", "cache", "db"] and page.locator("#ct-body thead th").first.get_attribute("aria-sort") == "ascending")
            head("State").click()
            check("containers: State puts problems first on the first click", names(page) == ["db", "ai", "cache"], str(names(page)))
            head("State").click()
            check("containers: State reverses to running first", names(page) == ["cache", "ai", "db"], str(names(page)))
            head("CPU").click()
            check("containers: CPU highest first, rows without a reading last", names(page) == ["cache", "ai", "db"], str(names(page)))
            head("CPU").click()
            check("containers: CPU lowest first, rows without a reading still last", names(page) == ["ai", "cache", "db"], str(names(page)))
            head("Memory").click()
            check("containers: Memory most used first (1 GB above 100 MB)", names(page) == ["cache", "ai", "db"], str(names(page)))
            head("Memory").click()
            check("containers: Memory least used first, rows without a reading last", names(page) == ["ai", "cache", "db"], str(names(page)))
            head("Runs on").click()
            check("containers: Runs on sorts A to Z by host, then by name", names(page) == ["cache", "db", "ai"], str(names(page)))
            head("Runs on").click()
            check("containers: Runs on reverses to Z to A by host", names(page) == ["ai", "cache", "db"], str(names(page)))
            # the choice is kept in this browser
            page.reload()
            page.wait_for_selector("#ct-body tbody tr:not(.group-row)")
            check("containers: the sort choice is remembered after a reload", names(page) == ["ai", "cache", "db"], str(names(page)))
        else:
            picker = page.locator("#ct-body .sort-pick select")
            picker.select_option("name:desc")
            check("containers phone: Sort by name Z to A", names(page) == ["db", "cache", "ai"], str(names(page)))
            picker.select_option("state:asc")
            check("containers phone: Sort by state, problems first", names(page) == ["db", "ai", "cache"], str(names(page)))
            picker.select_option("mem:asc")
            check("containers phone: Sort by memory, least used first, no reading last", names(page) == ["ai", "cache", "db"], str(names(page)))
        check(f"infra {label}: no horizontal page overflow", overflow_of(page) <= 0, f"overflow {overflow_of(page)}px")
        check(f"infra {label}: no console errors except the unset Proxmox reads", not [e for e in errors if "503 (Service Unavailable)" not in e], "; ".join(errors[:2]))
        ctx.close()
    for width, label in ((1280, "desktop"), (390, "phone")):
        ctx, page, errors = new_page(browser, width, 900, theme="dark")
        install_routes(page, overrides={"/api/containers": healthy})
        page.goto(url + "#infrastructure")
        page.wait_for_selector("#ct-sub")
        page.wait_for_function("document.querySelector('#ct-sub').textContent.includes('running')")
        check(f"infra {label}: all running means the section stays folded with its summary", "collapsed" in (page.locator("#containers").get_attribute("class") or "") and page.locator("#ct-sub").is_visible())
        check(f"infra {label}: a folded section says nothing needs attention", page.locator("#ct-sub").inner_text() == "1 running · 0 restarting · nothing needs attention", page.locator("#ct-sub").inner_text())
        page.locator("#containers .collapse-btn").click()
        check(f"infra {label}: opening the folded section shows the full list directly, with no Show all button (#343)", page.get_by_role("button", name="Show all 1").count() == 0 and "Show all" not in page.locator("#containers").inner_text())
        page.fill("#filter", "web")
        page.wait_for_function("document.querySelectorAll('#ct-body tbody tr td.name-cell b').length === 1")
        check(f"infra {label}: search shows the matching running container", names(page) == ["web"], str(names(page)))
        page.fill("#filter", "")
        ctx.close()
    # Search opens a folded section and shows the container it found (#124)
    ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
    install_routes(page, overrides={"/api/containers": healthy})
    page.goto(url + "#infrastructure")
    page.wait_for_function("document.querySelector('#ct-sub').textContent.includes('running')")
    check("infra search: the running-only section starts folded", "collapsed" in (page.locator("#containers").get_attribute("class") or ""))
    page.click("#search-btn")
    page.fill("#search-all", "web")
    page.keyboard.press("Enter")
    page.wait_for_timeout(400)
    check("infra search: choosing a running container opens its folded section", "collapsed" not in (page.locator("#containers").get_attribute("class") or ""))
    check("infra search: the found container is shown and marked", page.locator('#ct-body tr.found, #ct-body tr[data-find]').first.is_visible())
    ctx.close()
    # Every section says what it holds, folded or not (#124 review): VMs & LXCs, storage and clean-up
    ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
    install_routes(page, overrides={"/api/cleanup": cleanup_sample()})
    page.goto(url + "#infrastructure")
    page.wait_for_function("document.querySelector('#vm-sub').textContent.trim() !== ''")
    page.wait_for_function("!document.querySelector('#storage-sub').textContent.includes('How full')")
    vm_sub = page.locator("#vm-sub").inner_text()
    check("summary: VMs & LXCs counts running and stopped", re.fullmatch(r"\d+ running · \d+ stopped", vm_sub) is not None, vm_sub)
    storage_sub = page.locator("#storage-sub").inner_text()
    check("summary: storage says how many pools and how many are nearly full", re.fullmatch(r"\d+ pools? · (all below 85%|\d+ at 85% or more)", storage_sub) is not None, storage_sub)
    folded = lambda sid: "collapsed" in (page.locator(f"#{sid}").get_attribute("class") or "")
    check("open default: VMs & LXCs starts open", not folded("vms") and page.is_visible("#vms-body"))
    page.locator("#vms .collapse-btn").click()  # the viewer chooses Hide
    page.reload()
    page.wait_for_selector("#vms", state="attached")
    page.wait_for_function("document.querySelector('#vm-sub').textContent.trim() !== ''")
    check("open default: a saved Hide stays folded after reload", folded("vms") and page.locator("#vm-sub").is_visible())
    check("folded: storage starts folded when no pool is nearly full", folded("storage") and page.locator("#storage-sub").is_visible())
    check("folded: clean-up starts folded before it is read", folded("cleanup") and page.locator("#cu-sub").is_visible())
    page.locator("#cleanup .collapse-btn").click()
    page.click("#cu-check")
    page.wait_for_function("document.querySelector('#cu-sub').textContent.includes('Old means')")
    cu_sub = page.locator("#cu-sub").inner_text()
    check("summary: clean-up says how many candidates were read", re.fullmatch(r"\d+ candidates? · Read .+\. Old means .+", cu_sub) is not None, cu_sub)
    ctx.close()
    # Search/jump opens a folded section without saving it as the user's choice, and keeps it open while the result is highlighted or filtered (#130)
    ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
    install_routes(page, overrides={"/api/containers": healthy})
    page.goto(url + "#infrastructure")
    page.wait_for_function("document.querySelector('#ct-sub').textContent.includes('running')")
    chosen = lambda: page.evaluate("JSON.parse(localStorage.getItem('homelab_sections_chosen_v1') || '[]')")
    is_open = lambda: "collapsed" not in (page.locator("#containers").get_attribute("class") or "")
    before = chosen()
    page.click("#search-btn")
    page.fill("#search-all", "web")
    page.keyboard.press("Enter")
    page.wait_for_timeout(400)
    check("search jump: opens the folded section", is_open())
    check("search jump: does not save the section as the user's choice", chosen() == before and "containers" not in chosen(), str(chosen()))
    page.evaluate("refreshAll()")
    page.wait_for_timeout(500)
    check("search jump: a refresh does not re-fold it while the result is highlighted", is_open())
    page.wait_for_timeout(2600)
    page.fill("#filter", "web")
    page.evaluate("refreshAll()")
    page.wait_for_timeout(500)
    check("search jump: a refresh does not re-fold it while the filter is typed", is_open())
    check("search jump: still not saved as the user's choice after refresh", chosen() == before, str(chosen()))
    check("search jump: no page errors", not errors, "; ".join(errors[:2]))
    ctx.close()
    # Certificates (#125): the sample has one page expiring in 21 days, so the section opens by itself
    cert_names = [c["names"][0] for c in S.CERTIFICATES["items"]]
    by_end = [c["names"][0] for c in sorted(S.CERTIFICATES["items"], key=lambda c: c["not_after"])]
    for width, label in ((1280, "desktop"), (390, "phone")):
        ctx, page, errors = new_page(browser, width, 900, theme="dark")
        install_routes(page)
        page.goto(url + "#infrastructure")
        page.wait_for_selector("#certs-body tbody tr")
        cert_rows = lambda: [r.inner_text().split("\n")[0] for r in page.locator("#certs-body tbody tr").all()]
        check(f"certs {label}: a list with a problem opens by itself, with a summary", "collapsed" not in (page.locator("#certificates").get_attribute("class") or "") and "need" in page.locator("#certs-sub").inner_text(), page.locator("#certs-sub").inner_text())
        order = lambda: [next(n for n in cert_names if n in t) for t in cert_rows()]
        if width == 1280:
            head = lambda t: page.locator("#certs-body thead th button", has_text=t)
            check("certs: the default order is the order the list arrives in", order() == cert_names, str(order()))
            head("Page").click()
            check("certs: Page sorts A to Z on the first click", order() == sorted(cert_names, key=str.lower), str(order()))
            head("Page").click()
            check("certs: Page reverses to Z to A", order() == sorted(cert_names, key=str.lower)[::-1], str(order()))
            head("Ends").click()
            check("certs: Ends puts the soonest expiry first on the first click", order() == by_end, str(order()))
            head("Ends").click()
            check("certs: Ends reverses to latest first", order() == by_end[::-1], str(order()))
            head("Time left").click()
            check("certs: Time left sorts soonest first, like Ends", order() == by_end, str(order()))
        else:
            page.locator("#certs-body .sort-pick select").select_option("ends:asc")
            check("certs phone: Sort by ends, soonest first", order() == by_end, str(order()))
        check(f"certs {label}: no horizontal page overflow", overflow_of(page) <= 0, f"overflow {overflow_of(page)}px")
        ctx.close()

def services_chart_checks(browser, url):
    """Services charts (#143): NZBGet queue bar, Sonarr and Radarr queue split, Calibre count, speed bars against an optional plan.
    Words sit beside every colour; a missing value is never drawn as 0; no rings for Linux machines. Sample data only (192.0.2.x)."""
    now = int(time.time())
    nzb = {"ok": True, "stale": False, "error": None, "download_mbps": 12.5, "queue_items": 3, "remaining_mb": 1200,
           "total_mb": 2000, "time_left_s": 96, "paused": False, "at": now}
    arr_rows = [
        {"name": "Sonarr", "ok": True, "stale": False, "error": None, "queued": 11, "stuck": 10, "imported_recent": 18, "missing": 534, "warnings": 0, "at": now},
        {"name": "Radarr", "ok": True, "stale": False, "error": None, "queued": 0, "stuck": 0, "imported_recent": 5, "missing": 62, "warnings": 2, "at": now},
    ]
    calibre = {"ok": True, "stale": False, "error": None, "books": 515, "at": now,
               "recent": [{"title": "The Missing Golden Ticket (Sample)", "authors": "Roald Dahl"}]}
    speed = {"configured": True, "url": "https://192.0.2.70", "plan": {"down_mbps": 100, "up_mbps": None},
             "row": {"ok": True, "stale": False, "error": None, "state": "ok", "download_mbps": 32.75, "upload_mbps": 105.39,
                     "ping_ms": 29, "ran_at": "2026-12-23 10:00", "status": "completed", "old": False, "at": now}}
    normal = {"/api/nzbget": {"configured": True, "row": nzb}, "/api/arr": {"configured": True, "rows": arr_rows},
              "/api/calibre": {"configured": True, "row": calibre}, "/api/speedtest-tracker": speed}
    for name, width, height, theme in (("services-charts", 1280, 900, "dark"), ("services-charts-light", 900, 900, "light"),
                                       ("services-charts-phone", 390, 844, "dark")):
        ctx, page, errors = new_page(browser, width, height, theme=theme)
        install_routes(page, overrides=normal)
        page.goto(url + "#services")
        page.wait_for_selector("#nzbget:visible")
        page.wait_for_selector("#speedtracker:visible")
        page.wait_for_selector("#sonarr:visible")
        shown = page.eval_on_selector_all("#services-view > section.service-card:not([hidden])", "els => els.map(e => e.id)")
        check(f"{name}: Sonarr and Radarr have their own cards, and cards are grouped by size",
              shown == ["nzbget", "speedtracker", "github", "sonarr", "radarr", "calibre", "internet"], str(shown))
        body = page.inner_text("#services-view")
        check(f"{name}: NZBGet shows speed, queue and a queue bar with its words",
              page.locator("#nzbget .svc-pill", has_text="Downloading").count() == 1 and "12.5 MB/s" in page.inner_text("#nzbget")
              and page.locator('#nzbget [aria-label="Queue 40 percent done"]').count() == 1 and "40% of the queue done" in page.inner_text("#nzbget"))
        check(f"{name}: Sonarr shows its stuck count as a red word, with a split bar and a legend",
              page.locator("#sonarr .pihole-card").locator(".svc-pill.bad", has_text="10 stuck").count() == 1
              and page.locator('#sonarr [aria-label="Sonarr queue: 1 running, 10 stuck"] i').count() == 2
              and "running 1" in page.inner_text("#sonarr") and "stuck 10" in page.inner_text("#sonarr"))
        check(f"{name}: Radarr shows health warnings in amber words",
              page.locator("#radarr .pihole-card").locator(".svc-pill.warn", has_text="2 health warning").count() == 1)
        check(f"{name}: Calibre shows the library count in large figures and no book spines",
              page.locator("#calibre .svc-big", has_text="515 books").count() == 1 and page.locator("#calibre .spines").count() == 0
              and page.locator("#calibre .svc-pill", has_text="Library read").count() == 1)
        check(f"{name}: speed bars compare with the plan only where a plan is set",
              page.locator('#speedtracker [aria-label="Download 32.75 of 100 Mbps plan"]').count() == 1
              and "33% of the 100 Mbps plan" in page.inner_text("#speedtracker")
              and page.locator('#speedtracker [aria-label^="Upload "]').count() == 0
              and page.inner_text("#speedtracker").count("plan") == 1)
        check(f"{name}: every colour has a word next to it", page.locator(".svc-pill").count() >= 4
              and all(t.strip() for t in page.locator(".svc-pill").all_inner_texts()))
        check(f"{name}: no Linux machine rings on the Services tab", page.locator("#services svg circle").count() == 0)
        check(f"{name}: no horizontal page overflow", overflow_of(page) <= 0, f"overflow {overflow_of(page)}px")
        check(f"{name}: no console errors", not errors, "; ".join(errors)[:200])
        ctx.close()

    # Problem and no-data states: words, colour classes and nothing drawn as 0
    problem = {"/api/nzbget": {"configured": True, "row": {"ok": False, "stale": False, "error": "the login was refused", "download_mbps": None,
                                                           "queue_items": None, "remaining_mb": None, "total_mb": None,
                                                           "time_left_s": None, "paused": None, "at": None}},
               "/api/arr": {"configured": True, "rows": [{"name": "Sonarr", "ok": False, "stale": False, "error": "the API key was refused",
                                                          "queued": None, "stuck": None, "imported_recent": None, "missing": None, "warnings": None, "at": None}]},
               "/api/calibre": {"configured": True, "row": {"ok": True, "stale": False, "error": None, "books": 0, "recent": [], "at": now}},
               "/api/speedtest-tracker": {"configured": True, "url": "https://192.0.2.70", "plan": {"down_mbps": None, "up_mbps": None},
                                          "row": {"ok": True, "stale": False, "error": None, "state": "none", "download_mbps": None,
                                                  "upload_mbps": None, "ping_ms": None, "ran_at": None, "status": None, "old": False, "at": now}}}
    ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
    install_routes(page, overrides=problem)
    page.goto(url + "#services")
    page.wait_for_selector("#nzbget:visible")
    check("problem: NZBGet down is a red word that says what to check",
          page.locator("#nzbget .svc-pill.bad", has_text="Down").count() == 1 and "Check that the service is running" in page.inner_text("#nzbget"))
    check("problem: Sonarr that cannot be read is red and shows no figures as 0",
          page.locator("#sonarr .svc-pill.bad", has_text="Could not be read").count() == 1 and page.locator("#sonarr .svc-stack").count() == 0)
    check("problem: an empty Calibre folder is grey Empty, not an error",
          page.locator("#calibre .svc-pill.none", has_text="Empty").count() == 1 and page.locator("#calibre .svc-pill.bad").count() == 0)
    check("problem: no speed test yet is grey and says so",
          page.locator("#speedtracker .svc-pill.none", has_text="No test").count() == 1)
    check("problem: the failed cards carry a red border class", page.locator(".pihole-card.svc.bad").count() >= 2)
    check("problem: no console errors", not errors, "; ".join(errors)[:200])
    ctx.close()

    # Stale: the server stopped answering. Old figures stay visible, but no card says "fine" any more.
    stale = {"/api/nzbget": {"configured": True, "row": {**nzb, "ok": False, "stale": True, "error": "timed out", "at": now - 900}},
             "/api/arr": {"configured": True, "rows": [{**r, "ok": False, "stale": True, "error": "timed out", "at": now - 900} for r in arr_rows]},
             "/api/calibre": {"configured": True, "row": {**calibre, "ok": False, "stale": True, "error": "timed out", "at": now - 900}},
             "/api/speedtest-tracker": speed}
    ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
    install_routes(page, overrides=stale)
    page.goto(url + "#services")
    page.wait_for_selector("#nzbget:visible")
    page.wait_for_selector("#calibre:visible")
    for area in ("#nzbget", "#sonarr", "#radarr", "#calibre"):
        check(f"stale {area}: the card says Not answering in a red word, not a fine one", page.locator(f"{area} .svc-pill.bad", has_text="Not answering").count() >= 1
              and page.locator(f"{area} .svc-pill.good").count() == 0)
    check("stale: NZBGet keeps its old figures and says when they were taken", "12.5 MB/s" in page.inner_text("#nzbget") and "Figures at" in page.inner_text("#nzbget"))
    check("stale: Sonarr and Radarr keep their old counts under red words", page.locator("#sonarr .svc-pill.bad, #radarr .svc-pill.bad", has_text="Not answering").count() == 2
          and "10 stuck" in page.inner_text("#sonarr"))
    check("stale: Calibre keeps its count with a warning word, and does not say Library read", "515 books" in page.inner_text("#calibre")
          and page.locator("#calibre .svc-pill", has_text="Library read").count() == 0)
    check("stale: no console errors", not errors, "; ".join(errors)[:200])
    ctx.close()


def services_checks(browser, url):
    """The Services tab: the four cards, old links to them, and what it says when none is set up. Sample data only."""
    ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
    install_routes(page)
    page.goto(url + "#services")
    page.wait_for_selector("#services-empty h2")
    check("services: with nothing set up the tab says so and points to Settings",
          "No services are set up" in page.inner_text("#services-empty") and page.locator("#services-empty a", has_text="Settings").is_visible())
    check("services: the tab is marked and no card shows", page.get_attribute("#tab-services", "aria-current") == "page"
          and not any(page.is_visible(f"#{c}") for c in ("pihole", "nzbget", "sonarr", "radarr", "plex")))
    ctx.close()
    row = {"error": None, "stale": False, "at": 1797984000, "streams": 1, "viewers": 1, "paused": 0, "libraries": [{"name": "Films", "items": 3}]}
    for name, width, height in (("services", 1280, 900), ("services-phone", 390, 844)):
        ctx, page, errors = new_page(browser, width, height, theme="dark")
        install_routes(page, overrides={"/api/plex": {"configured": True, "row": row}})
        page.goto(url + "#plex")
        page.wait_for_selector("#plex:visible")
        check(f"{name}: an old card link opens the Services tab", page.is_visible("#services-view") and not page.is_visible("#top")
              and page.get_attribute("#tab-services", "aria-current") == "page")
        check(f"{name}: only the set up card shows, with its jump link and Refresh", page.is_visible("#jump-plex") and not page.is_visible("#jump-nzbget")
              and not page.is_visible("#nzbget") and not page.is_visible("#services-empty") and page.get_by_role("button", name="Refresh Plex").is_visible())
        check(f"{name}: no horizontal page overflow", overflow_of(page) <= 0, f"overflow {overflow_of(page)}px")
        check(f"{name}: every tab label fits its tab", page.evaluate("[...document.querySelectorAll('nav.tabs a')].every(a => a.scrollWidth <= a.clientWidth)"))
        page.screenshot(path=str(SHOTS / f"{name}.png"), full_page=True)
        page.click("#tab-metrics")
        page.wait_for_selector("#vms-body .card", state="attached")
        page.wait_for_selector("#vms", state="visible")  # VMs start open (#140), so wait for the section to settle
        check(f"{name}: Infrastructure has no service cards", page.is_visible("#vms") and not page.is_visible("#plex"))
        check(f"{name}: no console errors", not errors, "; ".join(errors)[:200])
        ctx.close()


def services_grid_checks(browser, url):
    """Services cards sit side by side on a wide screen and stack on a phone; hide and refresh are named icon buttons. Sample data only."""
    plex = {"error": None, "stale": False, "at": 1797984000, "streams": 1, "viewers": 1, "paused": 0, "libraries": [{"name": "Films", "items": 3}]}
    jellyfin = {"error": None, "stale": False, "at": 1797984000, "streams": 0, "paused": 0, "watching": [], "libraries": [{"name": "Shows", "items": 12}]}
    for name, width, height, theme in (("services-grid", 1280, 900, "dark"), ("services-grid-900", 900, 900, "light"), ("services-grid-phone", 390, 844, "dark")):
        ctx, page, errors = new_page(browser, width, height, theme=theme)
        install_routes(page, overrides={"/api/plex": {"configured": True, "row": plex}, "/api/jellyfin": {"configured": True, "row": jellyfin}})
        page.goto(url + "#services")
        page.wait_for_selector("#plex:visible")
        page.wait_for_selector("#jellyfin:visible")
        # The visible cards in grid order. Other optional cards (GitHub, #269) can sit in between, so any pair is checked.
        boxes = page.evaluate("Array.from(document.querySelectorAll('#services-view > section.service-card:not([hidden])')).map(e => { const r = e.getBoundingClientRect(); return [e.id, r.left, r.top, r.bottom]; })")
        if width >= 900:
            pairs = [(a, b) for i, a in enumerate(boxes) for b in boxes[i + 1:]]
            check(f"{name}: two cards sit side by side", any(abs(a[2] - b[2]) < 2 and abs(a[1] - b[1]) > 100 for a, b in pairs), str(boxes))
        else:
            (_, p_left, _, p_bottom), (_, j_left, j_top, _) = boxes[0], boxes[1]  # neighbours in the size order
            check(f"{name}: cards stack on a phone", j_top >= p_bottom - 1 and abs(p_left - j_left) < 2, str(boxes))
        check(f"{name}: hide and refresh are named icon buttons", page.get_by_role("button", name="Hide Plex").is_visible()
              and page.get_by_role("button", name="Refresh Plex").is_visible() and page.get_by_role("button", name="Hide Jellyfin").count() == 1)
        page.get_by_role("button", name="Hide Plex").click()
        check(f"{name}: a hidden card keeps only its name and a show icon", not page.is_visible("#plex-body")
              and page.get_by_role("button", name="Show Plex").is_visible() and not page.get_by_role("button", name="Refresh Plex").is_visible())
        page.get_by_role("button", name="Show Plex").click()
        check(f"{name}: showing the card brings its body back", page.is_visible("#plex-body") and page.get_by_role("button", name="Hide Plex").is_visible())
        check(f"{name}: no horizontal page overflow", overflow_of(page) <= 0, f"overflow {overflow_of(page)}px")
        # #114: the read-only note is visible on the card, and cards are at least 300px wide when side by side
        check(f"{name}: the read-only note is visible on the card", page.locator("#plex .service-note").is_visible()
              and page.locator("#plex .service-note").inner_text().startswith("Read-only."))
        sizes = page.evaluate("['plex','jellyfin'].map(id => document.getElementById(id).getBoundingClientRect().width)")
        check(f"{name}: cards are at least 300px wide when side by side", width < 900 or min(sizes) >= 299, str(sizes))
        page.screenshot(path=str(SHOTS / f"{name}.png"), full_page=True)
        check(f"{name}: no console errors", not errors, "; ".join(errors)[:200])
        ctx.close()


def host_report_checks(browser, url):
    """Hourly checks (#217), folded into the cards: a VM, a Physical machine and a Linux machine inside a VM each get one badge
    (the worse of live and hourly) with the reasons under it; a row that names no card goes to Other machines; an old copy is said so;
    the Linux readings of a VM sit in a collapsed "Inside the VM" block that stays open across refreshes; a Physical machine opens a
    24 h history pop-up. Desktop, 900 px and phone, plus an old copy. Sample data only (vm_example_*, pi-01, vm-sample-b)."""
    now = int(time.time())
    figs = {"cpu_pct": 12.5, "mem_pct": 62.0, "disk_pct": 38, "temp_c": 51.0, "uptime_s": 90061, "failed": 0, "updates": 3,
            "security": 0, "lists_stale": False, "os": "debian 12"}
    linux = {"machines": [
        {"name": "pi-01", "status": "up", "reasons": [], "figures": figs, "at": now - 60, "stale": False, "error": None},
        {"name": "vm-sample-b", "status": "up", "reasons": [], "figures": figs, "at": now - 60, "stale": False, "error": None},
        {"name": "vm_example_d", "status": "warning", "reasons": ["disk /srv 94% full"], "figures": figs, "at": now - 60, "stale": False, "error": None},
    ], "problems": [], "wakeable": [], "links": {"vm-sample-b": "vm_example_c"}}
    history = {"window_hours": 24, "sample_minutes": 5, "machines": {"pi-01": {
        "cpu": [[now - 1800 * k, 10 + 3 * (6 - k)] for k in range(6, -1, -1)],
        "mem": [[now - 1800 * k, 50 + 2 * (6 - k)] for k in range(6, -1, -1)]}}}
    hourly = {"available": True, "problem": None, "checked": now - 900, "age_s": 900, "stale": False, "hosts": [
        {"name": "pi-01", "status": "bad", "reasons": ["sensor offline"]},
        {"name": "vm_example_b", "status": "warning", "reasons": ["disk /srv 94% full"]},
        {"name": "vm_example_c", "status": "good", "reasons": []},
        {"name": "vm_example_d", "status": "good", "reasons": []},
        {"name": "pihole2", "status": "good", "reasons": []},
    ]}
    page_html = b"<!doctype html><html><body><h1>Sample host report</h1><p>No scripts run here.</p></body></html>"
    frame_route = lambda route: route.fulfill(status=200, body=page_html, content_type="text/html; charset=utf-8",
                                              headers={"Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; sandbox"})
    for name, width, height, theme in (("hourly", 1280, 900, "dark"), ("hourly-900", 900, 900, "light"), ("hourly-phone", 390, 844, "dark")):
        ctx, page, errors = new_page(browser, width, height, theme=theme)
        install_routes(page, overrides={"/api/linux-machines": linux, "/api/linux-history": history, "/api/host-report": hourly})
        page.route("**/api/host-report/page", frame_route)
        page.goto(url + "#infrastructure")
        page.wait_for_selector("#linux:visible")
        check(f"{name}: no Hourly checks section or jump link", page.locator("#jump-hosthealth").count() == 0
              and page.locator("h2", has_text="Hourly checks").count() == 0)
        check(f"{name}: the Linux section is named Physical machines, in its jump link too",
              page.inner_text("#linux h2").strip() == "Physical machines" and page.inner_text("#jump-linux").strip() == "Physical machines")
        check(f"{name}: the VM Hosts section keeps its name", page.text_content("#overview h2").strip() == "VM Hosts")
        check(f"{name}: a VM's hourly reason shows, and its badge is Needs attention",
              page.locator("#vms .card.vm:has-text('vm_example_b') .badge", has_text="Needs attention").count() == 1
              and "disk /srv 94% full" in page.inner_text("#vms .card.vm:has-text('vm_example_b')"))
        check(f"{name}: a Physical machine's hourly Failing badge is one badge, the worse of the two",
              page.locator("#linux .linux-card[aria-label='pi-01'] .badge", has_text="Failing").count() == 1
              and page.locator("#linux .linux-card[aria-label='pi-01'] .badge").count() == 1)
        page.locator("#vms .card.vm:has-text('vm_example_d') button.info-tip").click()
        page.wait_for_selector("#attention-modal:not([hidden])")
        check(f"{name}: a Linux machine that is a VM is not a Physical card; its VM card carries its warning",
              page.locator("#linux .linux-card[aria-label='vm_example_d']").count() == 0
              and page.locator("#vms .card.vm:has-text('vm_example_d') .badge", has_text="Needs attention").count() == 1
              and "vm_example_d: disk /srv 94% full" in page.inner_text("#attention-list"), page.inner_text("#attention-list")[:300].replace("\n", " | "))
        page.keyboard.press("Escape")
        check(f"{name}: a Linux machine linked to a VM by name in Settings shows inside that VM",
              page.locator("#vms .card.vm:has-text('vm_example_c') .inside-vm").count() == 1
              and page.locator("#linux .linux-card[aria-label='vm-sample-b']").count() == 0)
        check(f"{name}: the Inside the VM block starts collapsed", page.evaluate("document.querySelector('#vms .inside-vm').open") is False)
        page.click("#vms .inside-vm > summary")
        page.wait_for_timeout(150)  # the toggle event records the open state
        page.evaluate("renderVms(); renderLinux()")
        check(f"{name}: the Inside the VM block stays open after a redraw", page.evaluate("document.querySelector('#vms .inside-vm').open") is True)
        check(f"{name}: an unmatched row is listed under Other machines", "pihole2" in page.inner_text("#linux-body .other-machines"))
        check(f"{name}: no trend lines on Physical machine cards", page.locator("#linux .svc-trend").count() == 0)
        check(f"{name}: the badge does not wrap the machine name to two lines", page.evaluate("""() => {
            const h = document.querySelector('#linux .linux-card h3'); return h.getBoundingClientRect().height < 26; }"""))
        page.click("#linux .linux-card[aria-label='pi-01'] h3")
        page.wait_for_selector("#history-modal:not([hidden])")
        page.wait_for_selector("#history-body .hchart")
        check(f"{name}: a Physical machine opens its 24 h history with two labelled charts",
              page.inner_text("#history-title").strip() == "History: pi-01" and "last 24 hours" in page.inner_text("#history-sub")
              and page.locator("#history-body .hchart").count() == 2)
        page.click("#history-close")
        check(f"{name}: the old-copy note is absent when the copy is fresh", page.locator("#vms-notice", has_text="Hourly copy is old").count() == 0)
        sandbox = page.get_attribute("#hosthealth-frame", "sandbox") or ""
        check(f"{name}: the full report frame is sandboxed with no scripts", "allow-scripts" not in sandbox and "allow-same-origin" in sandbox, sandbox)
        page.click("#hosthealth-full > summary")
        try:
            page.frame_locator("#hosthealth-frame").locator("h1").first.wait_for(timeout=8000)
            loaded = True
        except Exception:
            loaded = False
        check(f"{name}: the full report loads under Physical machines", loaded and page.locator("#linux #hosthealth-full").count() == 1)
        check(f"{name}: no sideways scroll", not page.evaluate("document.documentElement.scrollWidth > window.innerWidth + 1"))
        check(f"{name}: no page errors", not errors, "; ".join(errors)[:200])
        ctx.close()
    stale = {**hourly, "stale": True, "age_s": 7200}
    ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
    install_routes(page, overrides={"/api/linux-machines": linux, "/api/linux-history": history, "/api/host-report": stale})
    page.goto(url + "#infrastructure")
    page.wait_for_selector("#linux:visible")
    check("hourly old: VM Hosts, Virtual machines and Physical machines say the copy is old",
          page.locator("#overview-notice", has_text="Hourly copy is old").count() == 1
          and page.locator("#vms-notice", has_text="Hourly copy is old").count() == 1
          and page.locator("#linux-notice", has_text="Hourly copy is old").count() == 1)
    check("hourly old: an old verdict is not shown as current", page.locator("#vms .card.vm:has-text('vm_example_b') .badge", has_text="(old)").count() == 1)
    check("hourly old: no console errors", not errors, "; ".join(errors)[:200])
    ctx.close()


def containers_one_press_checks(browser, url):
    """Issue #343: with every container running, one press on the Containers heading opens the full table (no empty
    panel, no second Show all) and Hide closes it in one press; with a problem, the problems come first with Show all
    for the rest. Desktop and phone widths. Sample data only."""
    healthy = copy.deepcopy(S.HOSTS)
    for host in healthy["hosts"]:
        for c in host["containers"]:
            c["status"] = "running"
    problems = copy.deepcopy(S.HOSTS)
    total = sum(len(host["containers"]) for host in S.HOSTS["hosts"])
    for width, tag in [(1280, "desktop"), (390, "phone")]:
        ctx, page, errors = new_page(browser, width, 900, theme="dark")
        install_routes(page, overrides={"/api/containers": healthy})
        page.goto(url + "#containers")
        page.wait_for_function("document.querySelector('#ct-sub').textContent.includes('running')")
        check(f"containers one press {tag}: with all running, the section starts folded", "collapsed" in (page.locator("#containers").get_attribute("class") or ""))
        page.locator("#containers .collapse-btn").click()
        page.wait_for_selector("#ct-body tbody tr:not(.group-row)")
        body = page.inner_text("#ct-body")
        check(f"containers one press {tag}: one press opens the full table", page.locator("#ct-body tbody tr:not(.group-row)").count() > 0)
        check(f"containers one press {tag}: no empty panel and no second Show all button",
              "Nothing needs attention" not in body and page.locator("#ct-body button", has_text="Show all").count() == 0, body[:80])
        check(f"containers one press {tag}: no horizontal page overflow", overflow_of(page) <= 0, f"overflow {overflow_of(page)}px")
        page.locator("#containers .collapse-btn").click()
        page.wait_for_function("document.querySelector('#containers').classList.contains('collapsed')")
        check(f"containers one press {tag}: Hide closes the list in one press", "collapsed" in (page.locator("#containers").get_attribute("class") or ""))
        check(f"containers one press {tag}: no console errors", not errors, "; ".join(errors[:2]))
        ctx.close()

        ctx, page, errors = new_page(browser, width, 900, theme="dark")
        install_routes(page, overrides={"/api/containers": problems})
        page.goto(url + "#containers")
        page.wait_for_function("document.querySelector('#ct-sub').textContent.includes('need')")
        if "collapsed" in (page.locator("#containers").get_attribute("class") or ""):
            page.locator("#containers .collapse-btn").click()
        page.wait_for_selector("#ct-body tbody tr:not(.group-row)")
        check(f"containers one press {tag}: with a problem, Show all is still offered for the rest",
              page.locator("#ct-body button", has_text="Show all").count() == 1)
        check(f"containers one press {tag}: with a problem, the rest stay hidden until Show all",
              0 < page.locator("#ct-body tbody tr:not(.group-row)").count() < total)
        check(f"containers one press {tag}: no console errors", not errors, "; ".join(errors[:2]))
        ctx.close()


def containers_attention_checks(browser, url):
    """Heading counts with an i (#288, #300): the Containers heading's i opens one line per container that needs attention,
    including a restarting one, so the pop-up count matches the pill; Failing first; each line opens its container's card;
    no page overflow at 1100 and 390 px. Sample data only."""
    hosts = copy.deepcopy(S.HOSTS)
    extra = dict(hosts["hosts"][0]["containers"][0], name="app_example_e", id="7777666655554444", status="restarting")
    hosts["hosts"][0]["containers"].append(extra)
    for width, tag in [(1100, "desktop"), (390, "phone")]:
        ctx, page, errors = new_page(browser, width, 900, theme="dark")
        install_routes(page, overrides={"/api/containers": hosts})
        page.goto(url + "#containers")
        wait_containers(page)
        pill = page.inner_text("#containers .fold-pill")
        found = re.search(r"(\d+) need", pill)
        count = int(found.group(1)) if found else 0
        check(f"containers attention {tag}: the Containers heading has one i beside its count",
              count == 2 and page.locator("#containers .head-l .info-tip").count() == 1, pill)
        page.click("#containers .head-l .info-tip")
        page.wait_for_selector("#attention-modal:not([hidden])")
        rows = page.locator("#attention-list li")
        n = rows.count()
        check(f"containers attention {tag}: the pop-up has one line per container that needs attention (restarting too), titled with the count",
              n == count and page.inner_text("#attention-title") == f"Containers that need attention: {count}", f"{n} lines, pill {pill}, title {page.inner_text('#attention-title')}")
        levels = [rows.nth(i).locator(".svc-state").get_attribute("class") for i in range(n)]
        check(f"containers attention {tag}: Failing lines come before the others",
              [("bad" in c) for c in levels] == sorted([("bad" in c) for c in levels], reverse=True), str(levels))
        check(f"containers attention {tag}: each line names its container, host and state, and links to the Containers card",
              all(" on " in rows.nth(i).locator(".attn-text").inner_text() and rows.nth(i).locator(".attn-link").get_attribute("href") == "#containers"
                  for i in range(n)))
        check(f"containers attention {tag}: the pop-up does not overflow the page", overflow_of(page) <= 0, f"overflow {overflow_of(page)}px")
        first_key = page.evaluate("(() => { const t = document.querySelector('#attention-list .attn-text').textContent; return t.includes('app_example_b') ? 'ct:container-host-b:app_example_b' : 'ct:container-host-a:app_example_e'; })()")
        page.locator("#attention-list .attn-link").first.click()
        page.wait_for_selector("#containers:visible")
        check(f"containers attention {tag}: the link closes the pop-up, shows the Containers card and focuses that container's row",
              page.is_hidden("#attention-modal") and page.evaluate("document.activeElement && document.activeElement.dataset.find") == first_key, first_key)
        check(f"containers attention {tag}: no console errors", not errors, "; ".join(errors)[:200])
        ctx.close()


def heading_items_checks(browser, url):
    """Every heading with a count has an i that lists its items (#300): Certificates (warn/bad certs), Storage (pools at 85% or more,
    Almost full first), Physical machines (a machine not up, Failing first). Each line opens its card where it names one.
    Sample data only, at 1100 and 390 px."""
    storage = {"items": [dict(i, used_pct=92) if n == 0 else dict(i, used_pct=96) if n == 1 else i for n, i in enumerate(S.STORAGE["items"])]}
    machines = {"machines": [
        {"name": "vm-sample-b", "status": "unreachable", "reasons": [], "figures": None, "at": int(time.time()) - 7200, "stale": True, "error": "not answering; last values"},
    ], "problems": [], "wakeable": [], "links": {}}
    for width, tag in [(1100, "desktop"), (390, "phone")]:
        ctx, page, errors = new_page(browser, width, 900, theme="dark")
        install_routes(page, overrides={"/api/storage": storage, "/api/linux-machines": machines})
        page.goto(url + "#infrastructure")
        page.wait_for_function("document.querySelector('#storage .fold-pill') && document.querySelector('#storage .fold-pill').textContent.includes('Nearly full')")
        page.wait_for_function("document.querySelector('#certificates .fold-pill') && document.querySelector('#certificates .fold-pill').textContent.includes('need')")
        for sec, title, pill_word in (("storage", "Storage that need attention: 2", "Nearly full"), ("certificates", "Certificates that need attention: 1", "need"), ("linux", "Physical machines that need attention: 1", "need")):
            i_count = page.locator(f"#{sec} .head-l .info-tip").count()
            check(f"heading items {tag}: {sec} heading has one i beside its count", i_count == 1, str(i_count))
            if i_count != 1:
                continue
            page.click(f"#{sec} .head-l .info-tip")
            page.wait_for_selector("#attention-modal:not([hidden])")
            lines = page.locator("#attention-list li")
            check(f"heading items {tag}: {sec} pop-up is titled with its count and lists each item",
                  page.inner_text("#attention-title").startswith(title.split(": ")[0]) and lines.count() >= 1, f"{page.inner_text('#attention-title')}, {lines.count()} lines")
            if sec == "storage":
                check(f"heading items {tag}: storage lists pools at 85% or more, the fullest first, each opening its pool",
                      lines.count() == 2 and "Almost full" in lines.nth(0).inner_text() and lines.nth(1).locator(".attn-link").count() == 1,
                      lines.nth(0).inner_text()[:120])
            page.keyboard.press("Escape")
            page.wait_for_selector("#attention-modal", state="hidden")
        page.click("#linux .head-l .info-tip")
        page.wait_for_selector("#attention-modal:not([hidden])")
        page.locator("#attention-list .attn-link").first.click()
        page.wait_for_selector("#linux:visible")
        check(f"heading items {tag}: a physical machine line opens its card", page.evaluate("document.activeElement && document.activeElement.dataset.find") == "linux:vm-sample-b",
              str(page.evaluate("document.activeElement && document.activeElement.dataset.find")))
        check(f"heading items {tag}: no console errors", not errors, "; ".join(errors)[:200])
        ctx.close()


def box_items(page):
    """Every line of the Needs attention pop-up (#286); the box itself only names the first two."""
    page.wait_for_selector("#attention-block .attn .items:has-text('item')")
    page.click("#attention-block button.info-tip")
    page.wait_for_selector("#attention-modal:not([hidden])")
    text = page.inner_text("#attention-list")
    page.keyboard.press("Escape")
    return text


def attention_summary_checks(browser, url):
    """Overview Needs attention box (#286): a short summary with a count, the i button opens one line per item, most urgent
    first, each with a link to its section; a linked machine with the VM's own name is not written twice; no page overflow
    at 1100 and 390 px. Sample data only (vm_example_c, vm-sample-b)."""
    now = int(time.time())
    figs = {"cpu_pct": 12.5, "mem_pct": 62.0, "disk_pct": 38, "temp_c": 51.0, "uptime_s": 90061, "failed": 0, "updates": 3,
            "security": 0, "lists_stale": False, "os": "debian 12"}
    # A machine with the same name as its VM (needs a reboot), and a second machine that is not answering.
    linux = {"machines": [
        {"name": "vm_example_c", "status": "unreachable", "reasons": ["reboot needed"], "figures": figs, "at": now - 60, "stale": False, "error": None},
        {"name": "vm-sample-b", "status": "unreachable", "reasons": [], "figures": figs, "at": now - 7200, "stale": True, "error": "not answering; last values"},
    ], "problems": [], "wakeable": [], "links": {"vm_example_c": "vm_example_c", "vm-sample-b": "vm_example_c"}}
    hourly = {"available": True, "problem": None, "checked": now - 900, "age_s": 900, "stale": False, "hosts": [
        {"name": "vm_example_a", "status": "warning", "reasons": ["disk /srv 94% full"]},  # a warning collected before the failing one (#299 review)
    ]}
    for width, tag in [(1100, "desktop"), (390, "phone")]:
        ctx, page, errors = new_page(browser, width, 900, theme="dark")
        install_routes(page, overrides={"/api/linux-machines": linux, "/api/host-report": hourly})
        page.goto(url + "#overview")
        page.wait_for_selector("#attention-block .attn:visible")
        box = page.inner_text("#attention-block .attn")
        check(f"attention summary {tag}: the box says how many items and names the first ones",
              "items:" in box and "vm_example_c" in box, box[:200].replace("\n", " | "))
        check(f"attention summary {tag}: the doubled host name is gone from the box",
              "vm_example_c: vm_example_c" not in page.inner_text("#attention-block"))
        page.click("#attention-block button.info-tip")
        page.wait_for_selector("#attention-modal:not([hidden])")
        rows = page.locator("#attention-list li")
        n = rows.count()
        check(f"attention summary {tag}: the pop-up has one line per item and a title with the count",
              n >= 2 and page.inner_text("#attention-title") == f"Needs attention: {n} items", f"{n} lines")
        words = [rows.nth(i).locator(".svc-state").inner_text() for i in range(n)]
        check(f"attention summary {tag}: Failing lines come before Needs attention lines", words == sorted(words, key=lambda w: w != "Failing") and words[0] == "Failing", str(words))
        first_text = rows.nth(0).locator(".attn-text").inner_text()
        check(f"attention summary {tag}: the box's summary starts with the most urgent item",
              first_text in page.inner_text("#attention-block .attn .items"), first_text)
        check(f"attention summary {tag}: each line has a level word and a link to its section",
              all(rows.nth(i).locator(".svc-state").count() == 1 and rows.nth(i).locator("a").get_attribute("href").startswith("#") for i in range(n)))
        check(f"attention summary {tag}: the doubled host name is not in any line",
              "vm_example_c: vm_example_c" not in page.inner_text("#attention-list"))
        check(f"attention summary {tag}: the reboot line is shown once as vm_example_c: reboot needed",
              "vm_example_c: reboot needed" in page.inner_text("#attention-list"))
        check(f"attention summary {tag}: the pop-up does not overflow the page", overflow_of(page) <= 0, f"overflow {overflow_of(page)}px")
        page.keyboard.press("Escape")
        check(f"attention summary {tag}: Escape closes the pop-up", page.is_hidden("#attention-modal"))
        page.click("#attention-block button.info-tip")
        page.wait_for_selector("#attention-modal:not([hidden])")
        page.locator("#attention-list a", has_text="Open VMs").first.click()
        page.wait_for_selector("#vms:visible")
        check(f"attention summary {tag}: a VM item's link lands on the VMs section that shows it", page.is_visible("#vms"))
        check(f"attention summary {tag}: no console errors", not errors, "; ".join(errors)[:200])
        ctx.close()


def attention_checks(browser, url):
    """Physical machines and VMs need attention (#217 review): a VM heading and card count an unreachable machine inside it and an
    hourly warning or failing verdict; a Physical heading counts its own cards and the Other rows, not the machines inside a VM;
    the Physical history pop-up has no Pause; a VM's Inside block names its OS. Sample data only (vm_example_*, pi-01, nas-01)."""
    now = int(time.time())
    figs = {"cpu_pct": 12.5, "mem_pct": 62.0, "disk_pct": 38, "temp_c": 51.0, "uptime_s": 90061, "failed": 0, "updates": 3,
            "security": 0, "lists_stale": False, "os": "debian 12"}
    linux = {"machines": [
        {"name": "pi-01", "status": "up", "reasons": [], "figures": figs, "at": now - 60, "stale": False, "error": None},
        {"name": "nas-01", "status": "up", "reasons": [], "figures": figs, "at": now - 60, "stale": False, "error": None},
        {"name": "vm-sample-b", "status": "unreachable", "reasons": [], "figures": figs, "at": now - 7200, "stale": True, "error": "not answering; last values"},
    ], "problems": [], "wakeable": [], "links": {"vm-sample-b": "vm_example_c"}}
    history = {"window_hours": 24, "sample_minutes": 5, "machines": {"pi-01": {
        "cpu": [[now - 1800 * k, 10 + 3 * (6 - k)] for k in range(6, -1, -1)],
        "mem": [[now - 1800 * k, 50 + 2 * (6 - k)] for k in range(6, -1, -1)]}}}
    # pi-01 is failing by its hourly check, pihole2 (no card) is a warning, vm_example_b is a warning.
    hourly = {"available": True, "problem": None, "checked": now - 900, "age_s": 900, "stale": False, "hosts": [
        {"name": "pi-01", "status": "bad", "reasons": ["sensor offline"]},
        {"name": "vm_example_b", "status": "warning", "reasons": ["disk /srv 94% full"]},
        {"name": "pihole2", "status": "warning", "reasons": ["backup late"]},
    ]}
    ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
    install_routes(page, overrides={"/api/linux-machines": linux, "/api/linux-history": history, "/api/host-report": hourly})
    page.goto(url + "#infrastructure")
    page.wait_for_selector("#linux:visible")
    page.wait_for_selector("#vms .card.vm")
    vms_pill = page.inner_text("#vms .fold-pill") if page.locator("#vms .fold-pill").count() else ""
    page.locator("#vms .card.vm:has-text('vm_example_c') button.info-tip").click()
    page.wait_for_selector("#attention-modal:not([hidden])")
    check("attention: a VM with an unreachable linked machine is Needs attention, and its i button says why",
          page.locator("#vms .card.vm:has-text('vm_example_c') .badge", has_text="Needs attention").count() == 1
          and "vm-sample-b" in page.inner_text("#attention-list") and "not answering" in page.inner_text("#attention-list"))
    page.keyboard.press("Escape")
    check("attention: the VM heading counts the VM with an unreachable machine and the hourly warning",
          "2 need attention" in vms_pill, vms_pill)
    check("attention: the VM heading is not All good when a VM needs attention", "All good" not in vms_pill)
    check("attention: the Inside the VM block names the OS of the machine inside",
          "debian 12" in (page.text_content("#vms .card.vm:has-text('vm_example_c') .inside-vm") or ""))
    check("attention: the Physical section starts open when a card or Other row needs attention",
          page.evaluate("document.getElementById('linux').classList.contains('collapsed')") is False)
    pill = page.inner_text("#linux .fold-pill")
    check("attention: the Physical heading counts its cards and the Other rows", "2 need attention" in pill, pill)
    sub = page.inner_text("#linux-sub")
    check("attention: the Physical summary counts only the Physical cards, not the machine inside a VM",
          "1 up" in sub and "1 need attention" in sub, sub)
    check("attention: the Other row is still listed", "pihole2" in page.inner_text("#linux-body .other-machines"))
    page.click("#linux .linux-card[aria-label='pi-01'] h3")
    page.wait_for_selector("#history-modal:not([hidden])")
    page.wait_for_selector("#history-body .hchart")
    check("attention: the Physical history pop-up has no Pause button", not page.is_visible("#history-pause"))
    page.click("#history-close")
    check("attention: no console errors", not errors, "; ".join(errors)[:200])
    ctx.close()
    # Everything up, the only VM is fine: nothing needs attention, so the VM heading stays All good and Physical is folded.
    ok_hourly = {**hourly, "hosts": [{"name": "pi-01", "status": "good", "reasons": []}]}
    ok_linux = {**linux, "machines": [linux["machines"][0], linux["machines"][1]], "links": {}}
    ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
    install_routes(page, overrides={"/api/linux-machines": ok_linux, "/api/host-report": ok_hourly})
    page.goto(url + "#infrastructure")
    page.wait_for_selector("#linux:visible")
    page.wait_for_selector("#vms .card.vm")
    check("attention quiet: with nothing to act on, the Physical section is folded and says All good",
          page.evaluate("document.getElementById('linux').classList.contains('collapsed')") and "All good" in page.inner_text("#linux .fold-pill"))
    check("attention quiet: no console errors", not errors, "; ".join(errors)[:200])
    ctx.close()


def attention_reasons_checks(browser, url):
    """Issue #226: every "Needs attention" or "Failing" badge (VM and physical cards, section headings and the top line)
    has a small i button. It opens a pop-up that lists each item needing attention: the machine, the reason in plain
    words, and a jump to its card where there is one. Keyboard, Escape, Close, phone width, and the card's history
    pop-up stays shut. Sample data only (vm_example_a, vm_example_c, vm-sample-b, pi-01, vm_example_d)."""
    now = int(time.time())
    figs = {"cpu_pct": 12.5, "mem_pct": 62.0, "disk_pct": 38, "temp_c": 51.0, "uptime_s": 90061, "failed": 0, "updates": 3,
            "security": 2, "lists_stale": False, "os": "debian 12"}

    def machines(lab_status, lab_reasons, lab_error=None, pi=("up", [])):
        return {"machines": [
            {"name": "pi-01", "status": pi[0], "reasons": pi[1], "figures": figs, "at": now - 60, "stale": False, "error": None},
            {"name": "vm-sample-b", "status": lab_status, "reasons": lab_reasons, "figures": figs, "at": now - 60, "stale": False, "error": lab_error},
            {"name": "vm_example_d", "status": "up", "reasons": [], "figures": figs, "at": now - 60, "stale": False, "error": None},
        ], "problems": [], "wakeable": [], "links": {"vm-sample-b": "vm_example_c"}}

    quiet_hourly = {"available": True, "problem": None, "checked": now - 900, "age_s": 900, "stale": False, "hosts": []}
    flagged_hourly = {**quiet_hourly, "hosts": [{"name": "vm_example_c", "status": "warning", "reasons": ["backup late"]}]}
    many = ["2 security updates", "reboot needed", "disk /srv 94% full"]

    def vm_tip(page, vm):
        return page.locator(f"#vms .card.vm:has-text('{vm}') button.info-tip")

    def pop(page):
        return page.locator("#attention-modal:not([hidden])")

    def open_pop(page, locator):
        locator.click()
        page.wait_for_selector("#attention-modal:not([hidden])")
        return page.inner_text("#attention-list")

    # 1. The owner's case: the card names no reason, its i button opens the pop-up with the machine, the reason and a jump.
    ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
    install_routes(page, overrides={"/api/linux-machines": machines("warning", ["2 security updates"]), "/api/host-report": quiet_hourly})
    page.goto(url + "#infrastructure")
    page.wait_for_selector("#vms .card.vm")
    card_text = page.locator("#vms .card.vm:has-text('vm_example_c')").inner_text()
    check("attention tip: the VM card has an i button beside its badge", vm_tip(page, "vm_example_c").count() == 1)
    check("attention tip: the card itself does not list the reason", "2 security updates" not in card_text, card_text[:200])
    items = open_pop(page, vm_tip(page, "vm_example_c"))
    check("attention tip: the pop-up names the linked machine and its reason", "vm-sample-b" in items and "2 security updates" in items, items[:300])
    check("attention tip: the pop-up says which VM the machine sits on", "vm_example_c" in items, items[:300])
    check("attention tip: the pop-up has a jump to the VM card", page.locator("#attention-list .btn-jump").count() >= 1)
    check("attention tip: opening it does not open the VM history pop-up", page.is_hidden("#history-modal"))
    page.keyboard.press("Escape")
    check("attention tip: Escape closes the pop-up", page.is_hidden("#attention-modal"))
    check("attention tip: focus goes back to the i button", page.evaluate("document.activeElement && document.activeElement.classList.contains('info-tip')"))
    open_pop(page, vm_tip(page, "vm_example_c"))
    page.click("#attention-close")
    check("attention tip: Close closes the pop-up", page.is_hidden("#attention-modal"))
    check("attention tip: a healthy VM card has no i button", vm_tip(page, "vm_example_a").count() == 0)
    check("attention tip: no console errors", not errors, "; ".join(errors)[:200])
    ctx.close()

    # 2. The top line and the VM heading each have an i button that lists the same items.
    ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
    install_routes(page, overrides={"/api/linux-machines": machines("warning", ["2 security updates"]), "/api/host-report": quiet_hourly})
    page.goto(url + "#infrastructure")
    page.wait_for_selector("#attention-block .attn")
    top = open_pop(page, page.locator("#attention-block button.info-tip"))
    check("attention tip: the top line's i button lists the VM and the reason", "vm_example_c" in top and "2 security updates" in top, top[:300])
    page.click("#attention-close")
    heading = open_pop(page, page.locator("#vms .head-l button.info-tip"))
    check("attention tip: the VM heading's i button lists the reason", "2 security updates" in heading, heading[:300])
    page.keyboard.press("Escape")
    check("attention tip: no console errors", not errors, "; ".join(errors)[:200])
    ctx.close()

    # 3. Unreachable: the error is in the pop-up. Several reasons: every one is listed, with the hourly check.
    ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
    install_routes(page, overrides={"/api/linux-machines": machines("unreachable", [], "not answering; last values"), "/api/host-report": quiet_hourly})
    page.goto(url + "#infrastructure")
    page.wait_for_selector("#vms .card.vm")
    items = open_pop(page, vm_tip(page, "vm_example_c"))
    check("attention tip: an unreachable linked machine shows its error in the pop-up", "not answering; last values" in items and "vm-sample-b" in items, items[:300])
    page.keyboard.press("Escape")
    ctx.close()

    ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
    install_routes(page, overrides={"/api/linux-machines": machines("warning", many), "/api/host-report": flagged_hourly})
    page.goto(url + "#infrastructure")
    page.wait_for_selector("#vms .card.vm")
    items = open_pop(page, vm_tip(page, "vm_example_c"))
    check("attention tip: every reason is listed, not only the first", all(r in items for r in many), items[:400])
    check("attention tip: the hourly reason is listed too", "backup late" in items, items[:400])
    page.keyboard.press("Escape")
    check("attention tip: no console errors", not errors, "; ".join(errors)[:200])
    ctx.close()

    # 4. A physical machine card with its own warning: its i button names the machine and the reason.
    ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
    install_routes(page, overrides={"/api/linux-machines": machines("up", [], pi=("warning", ["reboot needed"])), "/api/host-report": quiet_hourly})
    page.goto(url + "#infrastructure")
    page.wait_for_selector("#linux .card")
    items = open_pop(page, page.locator("#linux .card:has-text('pi-01') button.info-tip"))
    check("attention tip: a physical machine's i button names it and the reason", "pi-01" in items and "reboot needed" in items, items[:300])
    page.keyboard.press("Escape")
    check("attention tip: no console errors", not errors, "; ".join(errors)[:200])
    ctx.close()

    # 5. Keyboard: Enter and Space open it on the focused i button; Go to card closes it and lands on the card.
    ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
    install_routes(page, overrides={"/api/linux-machines": machines("warning", ["2 security updates"]), "/api/host-report": quiet_hourly})
    page.goto(url + "#infrastructure")
    page.wait_for_selector("#vms .card.vm")
    vm_tip(page, "vm_example_c").focus()
    page.keyboard.press("Enter")
    page.wait_for_selector("#attention-modal:not([hidden])")
    check("attention tip keyboard: Enter on the i button opens it", not page.is_hidden("#attention-modal"))
    page.keyboard.press("Escape")
    vm_tip(page, "vm_example_c").focus()
    page.keyboard.press("Space")
    page.wait_for_selector("#attention-modal:not([hidden])")
    check("attention tip keyboard: Space on the i button opens it", not page.is_hidden("#attention-modal"))
    page.click("#attention-list .btn-jump")
    check("attention tip: Go to card closes the pop-up", page.is_hidden("#attention-modal"))
    on_card = page.evaluate("(() => { const c = document.activeElement && document.activeElement.closest('#vms .card.vm'); return !!c && c.innerText.includes('vm_example_c'); })()")
    check("attention tip: Go to card lands on the VM card and does not open its history", on_card and page.is_hidden("#history-modal"), f"on_card={on_card}")
    check("attention tip keyboard: no console errors", not errors, "; ".join(errors)[:200])
    ctx.close()

    # 6. Phone width: the pop-up fits the screen and the page does not scroll sideways.
    ctx, page, errors = new_page(browser, 390, 844, theme="dark")
    install_routes(page, overrides={"/api/linux-machines": machines("warning", many), "/api/host-report": flagged_hourly})
    page.goto(url + "#infrastructure")
    page.wait_for_selector("#vms .card.vm")
    open_pop(page, vm_tip(page, "vm_example_c"))
    box = page.locator("#attention-modal .modal").bounding_box()
    check("attention tip, phone: the pop-up fits the width", box is not None and box["x"] >= 0 and box["x"] + box["width"] <= 390, str(box))
    page.keyboard.press("Escape")
    check("attention tip, phone: no horizontal overflow", page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"))
    check("attention tip, phone: no console errors", not errors, "; ".join(errors)[:200])
    ctx.close()


def linux_checks(browser, url):
    """Linux machines (#113, #151): on the Infrastructure tab as cards like the VMs and LXCs. States, Not available (never 0),
    last-good age, the configuration notice, folding, desktop and phone. Sample data only (192.0.2.x)."""
    now = int(time.time())
    figs = {"cpu_pct": 12.5, "mem_pct": 62.0, "disk_pct": 38, "temp_c": 51.0, "uptime_s": 90061, "failed": 0, "updates": 3, "security": 0, "lists_stale": False, "os": "debian 12"}
    machines = [
        {"name": "pi-01", "status": "up", "reasons": [], "figures": figs, "at": now - 60, "stale": False, "error": None},
        {"name": "nas-01", "status": "warning", "reasons": ["disk /srv 94% full", "1 failed service"],
         "figures": {**figs, "temp_c": None, "updates": None}, "at": now - 60, "stale": False, "error": None},
        {"name": "old-box", "status": "unreachable", "reasons": [], "figures": figs, "at": now - 7200, "stale": True,
         "error": "not answering; last values"},
    ]
    problems = ["'bad one' is not name|user@address (letters, digits, dots, dashes)"]
    payload = {"machines": machines, "problems": problems}
    for name, width, height, theme in (("linux", 1280, 900, "dark"), ("linux-900", 900, 900, "light"), ("linux-phone", 390, 844, "dark")):
        ctx, page, errors = new_page(browser, width, height, theme=theme)
        install_routes(page, overrides={"/api/linux-machines": payload})
        page.goto(url + "#infrastructure")
        page.wait_for_selector("#linux:visible")
        where = page.evaluate("document.getElementById('linux').closest('main').id")
        check(f"{name}: the section and its jump link show on Infrastructure", page.is_visible("#jump-linux") and where == "top", f"section in {where}")
        check(f"{name}: one card per machine, the same card as a VM", page.locator("#linux .linux-card.vm").count() == 3)
        same = page.evaluate("""() => {
            const l = document.querySelector('#linux .linux-card'), v = document.querySelector('#vms .card.vm');
            if (!l || !v) return false;
            const a = l.getBoundingClientRect(), b = v.getBoundingClientRect(), ps = getComputedStyle(l), pv = getComputedStyle(v);
            return Math.abs(a.width - b.width) < 1 && ps.padding === pv.padding && ps.borderRadius === pv.borderRadius;
        }""") if page.locator("#vms .card.vm").count() else None
        check(f"{name}: a Linux card has the VM card's width, padding and corners", same is True, f"result {same}")
        check(f"{name}: status words read Up, Warning with reasons, and Not answering",
              "Warning: disk /srv 94% full, 1 failed service" in page.inner_text("#linux-body")
              and page.locator("#linux .badge", has_text="Up").count() == 1
              and page.locator("#linux .badge", has_text="Not answering").count() == 1)
        check(f"{name}: a value that is missing reads Not available, never 0", page.locator("#linux .linux-na").count() >= 2)
        check(f"{name}: an unreachable machine says how old its last values are", "Last values from" in page.inner_text("#linux-body"))
        check(f"{name}: a bad LINUX_MACHINES entry is named in the section", "is not name|user@address" in page.inner_text("#linux-notice"))
        check(f"{name}: the summary line counts up and need-attention machines", "1 up" in page.inner_text("#linux-sub") and "2 need attention" in page.inner_text("#linux-sub"))
        if name == "linux":
            page.fill("#filter", "nas")
            page.wait_for_timeout(100)
            check("filter: typing narrows the Linux cards to the match", page.locator("#linux .linux-card:visible").count() == 1
                  and page.locator("#linux .linux-card:visible").first.get_attribute("aria-label") == "nas-01", str(page.locator("#linux .linux-card:visible").count()))
            page.fill("#filter", "zzz-none")
            page.wait_for_timeout(100)
            check("filter: no match shows the empty line, not the cards", page.locator("#linux .linux-card:visible").count() == 0
                  and "No matching Linux machines." in page.inner_text("#linux-body"))
            page.fill("#filter", "")
            page.wait_for_timeout(100)
            check("filter: clearing it brings every machine back", page.locator("#linux .linux-card:visible").count() == 3)
        check(f"{name}: the cards are in one column on the phone", name != "linux-phone" or len({round(page.locator("#linux .linux-card").nth(i).bounding_box()["x"]) for i in range(3)}) == 1)
        check(f"{name}: no horizontal page overflow", overflow_of(page) <= 0, f"overflow {overflow_of(page)}px")
        page.locator("#linux .collapse-btn").click()
        check(f"{name}: a hidden section keeps only its name and a show button", not page.is_visible("#linux-body")
              and page.locator("#linux .collapse-btn", has_text="Show").count() == 1)
        page.locator("#linux .collapse-btn").click()
        check(f"{name}: showing the section brings its cards back", page.is_visible("#linux-body"))
        page.screenshot(path=str(SHOTS / f"{name}.png"), full_page=True)
        check(f"{name}: no console errors", not errors, "; ".join(errors)[:200])
        ctx.close()
    # All machines up: the section starts folded with its summary, as the VM list does when nothing needs attention (#151).
    ok_machines = [{**machines[0], "name": "pi-02"}]
    ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
    install_routes(page, overrides={"/api/linux-machines": {"machines": ok_machines, "problems": []}})
    page.goto(url + "#infrastructure")
    page.wait_for_selector("#linux:visible")
    check("linux folded: a section with everything up starts folded and says All good",
          page.evaluate("document.getElementById('linux').classList.contains('collapsed')") and "All good" in page.inner_text("#linux .fold-pill"))
    check("linux folded: no console errors", not errors, "; ".join(errors)[:200])
    ctx.close()


def settings_page(page, name):
    """Show one group of the Settings tab."""
    page.click(f'#settings-view [data-page="{name}"]')


def settings_checks(browser, web_url):
    site = RealApp()
    png = list(S.ICONS.values())
    web = re.match(r"http://(127\.0\.0\.1):(\d+)", web_url)
    closed = socket.create_server(("127.0.0.1", 0))
    closed_port = closed.getsockname()[1]
    closed.close()
    ctx, page, errors = signed_in_page(site, browser, 1280, 900, theme="dark")
    dialog = page.locator("#form-dialog")

    def save(text="saved"):
        dialog.get_by_role("button", name="Save").click()
        page.wait_for_function("t => document.querySelector('#toast').textContent.includes(t)", arg=text)
        dialog.wait_for(state="hidden")

    def names():
        return [[link["name"] for link in g["links"]] for g in site.data()["groups"]]

    # S1. From nothing: the empty page leads to the form
    page.goto(site.url)
    page.get_by_role("button", name="Add a bookmark").click()
    dialog.wait_for()
    check("Settings: the empty page opens the add form", page.url.endswith("#settings") and page.evaluate("document.activeElement.closest('dialog') !== null"))
    dialog.get_by_label("Name", exact=True).fill("Player")
    dialog.get_by_label("Purpose").fill("Films")
    dialog.get_by_role("textbox", name=re.compile(r"^Address")).fill("javascript:alert(1)")
    dialog.get_by_role("button", name="Save").click()
    dialog.locator("[role=alert]").wait_for()
    check("Settings: a bad address is refused in the form, which stays filled in",
          "http://" in dialog.locator("[role=alert]").inner_text() and dialog.get_by_label("Name", exact=True).input_value() == "Player" and not site.file.exists())
    dialog.get_by_role("textbox", name=re.compile(r"^Address")).fill(web_url)
    with page.expect_file_chooser() as chooser:
        dialog.get_by_role("button", name="Upload icon").click()
    chooser.value.set_files({"name": "drawing.png", "mimeType": "image/png", "buffer": b"<svg xmlns='http://www.w3.org/2000/svg'/>"})
    dialog.locator("[role=alert]").wait_for()
    check("Settings: a file that only looks like a PNG is refused", "not a PNG" in dialog.locator("[role=alert]").inner_text())
    with page.expect_file_chooser() as chooser:
        dialog.get_by_role("button", name="Upload icon").click()
    chooser.value.set_files({"name": "big.png", "mimeType": "image/png", "buffer": png[0] + bytes(300 * 1024)})
    page.wait_for_function("document.querySelector('dialog [role=alert]')?.textContent.includes('256 KB')")
    check("Settings: a file over 256 KB is refused", True)
    for label, content in (("Upload icon", png[2]), ("Upload dark icon", png[1])):
        with page.expect_file_chooser() as chooser:
            dialog.get_by_role("button", name=label).click()
        chooser.value.set_files({"name": "x.png", "mimeType": "image/png", "buffer": content})
        page.wait_for_function("n => document.querySelectorAll('dialog .mark img').length >= n", arg=1 if label == "Upload icon" else 2)
    save()
    link = site.data()["groups"][0]["links"][0]
    check("Settings: link, group and both icons are saved", names() == [["Player"]] and site.data()["groups"][0]["name"] == "Home"
          and link["icon"] != link["icon_dark"] and len(list((site.file.parent / "icons").iterdir())) == 2, str(link))

    # S2. Named machines, and an address with {name} that stays as written
    page.get_by_role("button", name="Add machine").click()
    dialog.get_by_label("Name", exact=True).fill("media")
    dialog.get_by_role("textbox", name=re.compile(r"^Address")).fill(web[1])
    save()
    page.get_by_role("button", name="Add bookmark").click()
    dialog.get_by_label("Name", exact=True).fill("Books")
    dialog.get_by_role("textbox", name=re.compile(r"^Address")).fill(f"http://{{media}}:{closed_port}")
    check("Settings: the form shows where {name} leads", f"http://127.0.0.1:{closed_port}" in dialog.inner_text())
    dialog.locator("select").first.select_option("new")
    dialog.get_by_label("Name of the new group").fill("Media")
    dialog.get_by_role("button", name="book icon").click()
    check("Settings: the chosen icon is marked", dialog.locator(".icons [aria-pressed=true]").get_attribute("aria-label") == "book icon")
    save()
    page.get_by_role("button", name="Edit Books").click()
    dialog.get_by_label("Purpose").fill("Ebooks")
    save()
    book = site.data()["groups"][1]["links"][0]
    check("Settings: editing keeps {name} in the address", book == {"name": "Books", "url": f"http://{{media}}:{closed_port}", "note": "Ebooks", "icon": "book"}, str(book))
    page.get_by_role("button", name="Edit machine media").click()
    dialog.get_by_label("Name", exact=True).fill("shelf")
    save()
    check("Settings: renaming a machine follows through in the addresses", site.data()["hosts"] == {"shelf": web[1]} and "{shelf}" in site.data()["groups"][1]["links"][0]["url"])
    page.get_by_role("button", name="Delete machine shelf").click()
    page.locator("#confirm-modal").get_by_role("button", name="Delete").click()
    check("Settings: a machine in use cannot be deleted", "still used by Books" in page.inner_text("#settings-view [role=alert]") and not page.is_visible("#confirm-modal"))
    page.locator("#settings-view [role=alert]").get_by_role("button", name="Close").click()

    # S3. Background service, group and link changes
    page.get_by_role("button", name="Add service").click()
    dialog.get_by_label("Name", exact=True).fill("Speech")
    dialog.get_by_role("textbox", name=re.compile(r"^Address")).fill(f"{{shelf}}:{web[2]}")
    save()
    page.get_by_role("button", name="Add bookmark").click()
    dialog.get_by_label("Name", exact=True).fill("Quiet")
    dialog.get_by_role("textbox", name=re.compile(r"^Address")).fill("http://192.0.2.9")
    dialog.get_by_label("Show online status").uncheck()
    save()
    check("Settings: status can be turned off for one link", site.data()["groups"][0]["links"][1].get("check") is False)
    page.get_by_role("button", name="Move Quiet up").focus()
    page.keyboard.press("Enter")
    page.wait_for_function("document.querySelector('#toast').textContent === 'Quiet moved'")
    page.wait_for_function("document.activeElement.ariaLabel === 'Move Quiet down'")
    check("Settings: links can be moved with the keyboard, and the focus follows", names()[0] == ["Quiet", "Player"])
    page.get_by_role("button", name="Edit Quiet").click()
    dialog.locator("select").first.select_option(label="Media")
    save()
    check("Settings: a link can move to another group", names() == [["Player"], ["Books", "Quiet"]], str(names()))
    page.get_by_role("button", name="Move group Media up").click()
    page.wait_for_function("document.querySelector('#toast').textContent === 'Media moved'")
    page.get_by_role("button", name="Rename group Home").click()
    dialog.get_by_label("Name", exact=True).fill("House")
    save("Group saved")
    check("Settings: groups can be moved and renamed", [g["name"] for g in site.data()["groups"]] == ["Media", "House"])

    # S4. The live status of real addresses on this computer
    page.click("#tab-bookmarks")
    page.wait_for_selector("a.tile")
    deadline = time.time() + 10
    seen = {}
    while time.time() < deadline and seen != {"Player": "Online", "Books": "Not answering", "Quiet": "Not checked"}:
        page.evaluate("refreshStatus()")
        page.wait_for_timeout(200)
        seen = {n: tile(page, n).locator(".st").inner_text() for n in ("Player", "Books", "Quiet")}
    check("live status: online, not answering and not checked", seen == {"Player": "Online", "Books": "Not answering", "Quiet": "Not checked"}, str(seen))
    check("live status of a background service", page.locator(".apis .st").inner_text() == "Online")
    check("uploaded icons load on the page", tile(page, "Player").locator(".for-dark img").evaluate("el => el.naturalWidth") == 64)
    page.click("#tab-settings")

    # S5. Two tabs: the older one cannot overwrite
    page.wait_for_selector("#settings-view:not([hidden])")
    page.locator("#settings-view").get_by_text("Background services").wait_for()
    other = ctx.new_page()
    other.goto(site.url + "#settings")
    settings_page(other, "bookmarks")
    other.get_by_role("button", name="Rename group Media").click()
    other.locator("#form-dialog").get_by_label("Name", exact=True).fill("Media room")
    other.locator("#form-dialog").get_by_role("button", name="Save").click()
    other.locator("#form-dialog").wait_for(state="hidden")
    other.close()
    page.get_by_role("button", name="Edit Books").click()
    dialog.get_by_label("Purpose").fill("Old tab")
    dialog.get_by_role("button", name="Save").click()
    dialog.locator("[role=alert]").wait_for()
    check("Settings: an out-of-date tab is told so and changes nothing", "not saved" in dialog.locator("[role=alert]").inner_text() and "Old tab" not in site.file.read_text())
    dialog.get_by_role("button", name="Load the latest").click()
    page.wait_for_selector("text=Media room")
    errors[:] = [e for e in errors if not re.search("status of 4(09|13|15|22)", e)]  # the refusals above, as the browser logs them

    # S6. Backup, delete with a confirm step, restore
    with page.expect_download() as download:
        page.get_by_role("link", name="Download backup").click()
    backup = pathlib.Path(site.folder.name) / "download.json"
    download.value.save_as(backup)
    before = site.data()
    page.get_by_role("button", name="Delete group Media room").click()
    check("Settings: deleting a group asks first and says what goes with it", "all 2 links" in page.inner_text("#confirm-modal"))
    page.keyboard.press("Escape")
    check("Settings: Escape cancels the delete", site.data() == before and page.evaluate("document.activeElement.ariaLabel") == "Delete group Media room")
    page.get_by_role("button", name="Delete group Media room").click()
    page.click("#confirm-ok")
    page.wait_for_function("document.querySelector('#toast').textContent === 'Media room deleted'")
    page.get_by_role("button", name="Delete Player").click()
    page.click("#confirm-ok")
    page.wait_for_function("document.querySelector('#toast').textContent === 'Player deleted'")
    check("Settings: groups and links can be deleted", names() == [[]])
    for path in (site.file.parent / "icons").iterdir():
        path.unlink()

    def restore(content):
        with page.expect_file_chooser() as chooser:
            page.get_by_role("button", name="Restore", exact=True).first.click()
        chooser.value.set_files({"name": "backup.json", "mimeType": "application/json", "buffer": content})

    restore(b'{"hello": 1}')
    page.wait_for_selector("#settings-view [role=alert]")
    check("Settings: a file that is not a backup is refused", "not a backup" in page.inner_text("#settings-view [role=alert]") and names() == [[]])
    restore(backup.read_bytes())
    page.wait_for_selector("#confirm-modal:visible")
    check("Settings: restore says what it will replace", "3 links" in page.inner_text("#confirm-modal"))
    page.click("#confirm-ok")
    page.wait_for_function("document.querySelector('#toast').textContent === 'Backup restored'")
    check("Settings: restore brings back links and icons", site.data() == before and len(list((site.file.parent / "icons").iterdir())) == 2)

    # S7. A damaged file: Metrics still opens, nothing is overwritten, the previous version can be used
    site.file.write_text('{"groups": [', encoding="utf-8")
    page.reload()
    settings_page(page, "bookmarks")
    page.wait_for_selector("text=The saved bookmarks are damaged")
    check("Settings: a damaged file blocks changes", page.get_by_role("button", name="Add bookmark").count() == 0 and site.file.read_text() == '{"groups": [')
    page.get_by_role("button", name="Use the previous version").click()
    page.click("#confirm-ok")
    page.wait_for_function("document.querySelector('#toast').textContent === 'Previous version is back'")
    check("Settings: the previous version is back and the damaged file is kept", names() == [[]] and (site.file.parent / "bookmarks.damaged.json").read_text() == '{"groups": [')
    check("Settings: no console errors", not [e for e in errors if "503" not in e], "; ".join(errors)[:200])  # 503: no Proxmox here
    # S-addr. host:port typed without a scheme is saved with http:// (#115); a refused address shows its error next to the field
    page.get_by_role("button", name="Add bookmark").click()
    dialog.get_by_label("Name", exact=True).fill("Scheme")
    dialog.get_by_role("textbox", name=re.compile(r"^Address")).fill(f"127.0.0.1:{closed_port}")
    save()
    check("Settings: an address typed as host:port is saved with http://", site.data()["groups"][0]["links"][-1]["url"] == f"http://127.0.0.1:{closed_port}")
    page.get_by_role("button", name="Add bookmark").click()
    dialog.get_by_label("Name", exact=True).fill("Refused")
    dialog.get_by_role("textbox", name=re.compile(r"^Address")).fill("javascript:alert(1)")
    dialog.get_by_role("button", name="Save").click()
    dialog.locator(".field-error").wait_for()
    check("Settings: a refused address shows its error next to the field", dialog.get_by_role("textbox", name=re.compile(r"^Address")).locator("xpath=..").locator(".field-error").count() == 1)
    dialog.get_by_role("button", name="Cancel").click()
    dialog.wait_for(state="hidden")
    ctx.close()

    # S9. A card address typed as host:port is saved with http://; a refused one shows its error next to its field (#115)
    ctx, page, errors = signed_in_page(site, browser, 1280, 900)
    page.goto(site.url + "#settings")
    settings_page(page, "services")
    card = page.locator('#settings-view [data-card]').filter(has=page.locator('input[aria-label="Sonarr address"]'))
    card.wait_for()
    card.get_by_role("textbox", name="Sonarr address", exact=True).fill("192.0.2.52:8989")
    card.get_by_role("button", name="Save address").click()
    page.wait_for_function("() => document.querySelector('#settings-view input[aria-label=\"Sonarr address\"]')?.value === 'http://192.0.2.52:8989'")
    check("Settings: a card address typed as host:port is saved with http://", card.get_by_role("textbox", name="Sonarr address", exact=True).input_value() == "http://192.0.2.52:8989")
    card.get_by_role("textbox", name="Sonarr address", exact=True).fill("javascript:alert(1)")
    card.get_by_role("button", name="Save address").click()
    card.locator(".field-error").wait_for()
    check("Settings: a refused card address shows its error next to the field", card.locator(".cfg-field .field-error").count() == 1 and "http" in card.locator(".field-error").inner_text())
    card.get_by_role("textbox", name="Sonarr address", exact=True).fill("http://192.0.2.52:8989")
    check("Settings: editing the refused address clears its error", card.locator(".field-error").count() == 0)
    # Put the address back to the .env value, so later checks see the state they expect
    card.get_by_role("button", name="Reset Sonarr address to the .env value").click()
    page.wait_for_function("() => document.querySelector('#settings-view input[aria-label=\"Sonarr address\"]')?.value !== 'http://192.0.2.52:8989'")
    check("Settings: the card address can be reset to the .env value", card.get_by_role("button", name=re.compile("^Reset Sonarr")).count() == 0)
    # 503: no Proxmox here. 400: the refused address, which the page is meant to refuse
    unexpected = [e for e in errors if "503" not in e and "status of 400" not in e]
    check("Settings: the card page has no unexpected console errors", not unexpected, "; ".join(unexpected)[:300])
    ctx.close()

    # S8. The example file with icons, in both themes and sizes
    site.file.write_text((ROOT / "bookmarks.example.json").read_text(encoding="utf-8"), encoding="utf-8")
    example = site.data()
    for theme in ("dark", "light"):
        for size, width, height in (("", 1280, 900), ("-phone", 390, 844)):
            name = f"settings{size}-{theme}"
            ctx, page, errors = signed_in_page(site, browser, width, height, theme=theme)
            page.goto(site.url + "#settings")
            page.wait_for_selector("#settings-view .service")
            for group, extra in (("services", "-services"), ("thresholds", "-thresholds")):
                settings_page(page, group)
                check(f"{name}: {group} has no horizontal page overflow", overflow_of(page) <= 0, f"overflow {overflow_of(page)}px")
                check(f"{name}: only {group} is shown", page.locator("#settings-view [data-settings-page]:visible").count() == 1)
                page.screenshot(path=str(SHOTS / f"settings{extra}{size}-{theme}.png"), full_page=True)
            settings_page(page, "services")
            address = page.get_by_label("Sonarr address")
            address.fill("http://192.0.2.20:8989")
            settings_page(page, "thresholds")
            settings_page(page, "services")
            check(f"{name}: a typed address survives a change of group", address.input_value() == "http://192.0.2.20:8989")
            check(f"{name}: no reset button for a value that was not set here", page.get_by_role("button", name=re.compile("^Reset ")).count() == 0)
            address.fill("")
            settings_page(page, "bookmarks")
            page.wait_for_selector(".srow")
            check(f"{name}: every link, service and machine has a row", page.locator(".srow:not(.person-row)").count() == 11 + 2 + 3)
            check(f"{name}: no horizontal page overflow", overflow_of(page) <= 0, f"overflow {overflow_of(page)}px")
            page.screenshot(path=str(SHOTS / f"{name}.png"), full_page=True)
            page.get_by_role("button", name="Edit Example music").click()
            page.locator("#form-dialog").wait_for()
            check(f"{name}: the form fits the screen", page.evaluate("(() => { const d = document.querySelector('dialog'), r = d.getBoundingClientRect(); return r.left >= 0 && r.right <= innerWidth && r.bottom <= innerHeight && d.scrollWidth <= d.clientWidth; })()"))
            page.screenshot(path=str(SHOTS / f"settings-edit{size}-{theme}.png"))
            page.keyboard.press("Escape")
            page.wait_for_timeout(100)
            check(f"{name}: Escape closes the form, focus returns to Edit", not page.is_visible("#form-dialog") and page.evaluate("document.activeElement.ariaLabel") == "Edit Example music")
            ctx.close()
    check("Settings: looking changes nothing in the file", site.data() == example)
    site.stop()


SMART_REPLY = {"configured": True, "home": S.SMART_HOME, "error": None}


def smarthome_checks(browser, url):
    home_url = url + "#home"

    # H1. The tab appears only when Home Assistant is configured, and in the right place
    ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
    install_routes(page, overrides={"/api/smarthome": {"configured": False}})
    page.goto(url)
    page.wait_for_selector("a.tile")
    check("no Home Assistant: the Smart home tab is hidden", page.is_hidden("#tab-home")
          and page.locator("nav.tabs a:visible").all_inner_texts() == ["Bookmarks", "Infrastructure", "Jobs", "Services", "Family", "Settings"])
    page.goto(home_url)
    page.wait_for_selector("#home-view .blank")
    check("no Home Assistant: /#home says how to set it up", "HA_URL" in page.inner_text("#home-view") and page.is_hidden("#tab-home"))
    ctx.close()

    ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
    install_routes(page, overrides={"/api/smarthome": SMART_REPLY})
    page.goto(url)
    page.wait_for_selector("#tab-home:visible")
    check("Smart home comes after Metrics and before Settings",
          page.locator("nav.tabs a:visible").all_inner_texts() == ["Bookmarks", "Infrastructure", "Jobs", "Services", "Smart home", "Family", "Settings"])
    for tail, view in (("", "#links-view"), ("#home", "#home-view"), ("#metrics", "#top")):
        page.goto(url + tail)
        page.wait_for_selector(f"{view} *:visible")
        check(f"/{tail} opens the right tab", page.is_visible(view) and page.get_attribute("#tab-" + ("home" if tail == "#home" else "metrics" if tail == "#metrics" else "bookmarks"), "aria-current") == "page"
              and page.locator("nav.tabs [aria-current]").count() == 1)
    ctx.close()

    # H2. Summary and rooms
    ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
    install_routes(page, overrides={"/api/smarthome": SMART_REPLY})
    page.goto(home_url)
    page.wait_for_selector('[data-room="Lounge"]')
    check("four summary cards", page.locator(".glance .box").count() == 4)
    glance = page.inner_text(".glance")
    check("needs a look counts what does not answer and names the room",
          "3 things" in glance and "TV (Lounge)" in glance and "Lights (Hallway)" in glance, glance[:200])
    check("who is home, the alarm and the weather", "Alex" in glance and "Off" in glance and "5.7°" in glance and "Partly cloudy" in glance and "Mbit/s" not in glance, glance[:240])
    check("every room is shown", page.locator("[data-room]").count() == 6)
    check("room temperature", "15°" in page.inner_text('[data-room="Lounge"] h3') and "°C" not in page.inner_text('[data-room="Lounge"] h3'))
    check("room humidity is shown", "Humidity" in page.inner_text('[data-room="Lounge"]') and "48%" in page.inner_text('[data-room="Lounge"]'))
    check("a room without humidity shows no empty line", "Humidity" not in page.inner_text('[data-room="Guest room"]'))
    check("unavailable reads Not answering, with no switch",
          "Not answering" in page.inner_text('[data-room="Hallway"]') and page.locator('[data-room="Hallway"] [data-sm-key="switch:hall-lights"]').count() == 0)
    check("a media player that does not answer has no play button, in red",
          "Not answering" in page.inner_text('[data-room="Lounge"]')
          and page.locator('[data-room="Lounge"] [data-sm-key="play:lounge-tv"]').count() == 0
          and page.locator('[data-room="Lounge"] b.bad').count() >= 1)
    check("a scene that was never used can still be pressed", page.is_enabled('[data-sm-key="scene:hall-scene-night"]'))
    check("listed sensors are shown, not dropped", "CO2" in page.inner_text('[data-room="Lounge"]')
          and "Motion" in page.inner_text('[data-room="Hallway"]'))
    check("heating shows its target and what it is doing", "set 18.5°, idle" in page.inner_text('[data-room="Bedroom"]')
          and "set 19.4°, heating" in page.inner_text('[data-room="Hallway"]'))
    check("unknown volume shows no percentage", "Unknown" in page.inner_text('[data-room="Kitchen"]')
          and "%" not in page.inner_text('[data-room="Kitchen"]'))
    check("the alarm has no control", page.locator('[data-sm-key*="alarm"]').count() == 0)
    page.fill("#smarthome-search", "Office")
    page.wait_for_timeout(100)
    check("search keeps only matching rooms", page.locator("[data-room]").all_inner_texts() and page.locator("[data-room]").count() == 1
          and page.locator("[data-room]").first.get_attribute("data-room") == "Office")
    page.fill("#smarthome-search", "")
    page.wait_for_timeout(100)
    check("clearing the search brings every room back", page.locator("[data-room]").count() == 6)
    check("whole house column", "Using now" in page.inner_text("#home-view") and page.locator("a.ha-link").count() == 1)
    check("smart home: no console errors", not errors, "; ".join(errors)[:200])
    ctx.close()

    # H2a. A speed test without a ping reply keeps its speeds and invents no ping
    ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
    no_ping = {**S.SMART_HOME, "internet": [*S.SMART_HOME["internet"][:2],
                                            {**S._reading("ping", "Ping", None, "ms"), "not_measured": True}]}
    install_routes(page, overrides={"/api/smarthome": {"configured": True, "home": no_ping, "error": None}})
    page.goto(home_url)
    page.wait_for_selector('[data-room="Lounge"]')
    page.click("#tab-services")
    page.wait_for_selector("#speed:visible")
    net_card = page.inner_text("#speed-body")
    check("a ping nobody answered says not measured",
          "Download 99.2 Mbit/s" in net_card and "Upload 69 Mbit/s" in net_card and "Ping not measured" in net_card, net_card)
    check("the speed card has its jump link and no empty message",
          page.is_visible("#jump-speed") and not page.is_visible("#services-empty"))
    check("no ping: no console errors", not errors, "; ".join(errors)[:200])
    ctx.close()

    # H2b. Nobody's location is known: one clear answer, not "Unknown" and "Everyone is out"
    ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
    unknown_people = {**S.SMART_HOME, "people": [S._reading("alex", "Alex", "unknown"), S._reading("sam", "Sam", "unknown")]}
    install_routes(page, overrides={"/api/smarthome": {"configured": True, "home": unknown_people, "error": None}})
    page.goto(home_url)
    page.wait_for_selector('[data-room="Lounge"]')
    home_card = page.locator(".glance .box").nth(1).inner_text()
    check("an unknown location does not also say everyone is out",
          "Unknown" in home_card and "Everyone is out" not in home_card and "Location unknown" in home_card, home_card)
    check("unknown people: no console errors", not errors, "; ".join(errors)[:200])
    ctx.close()

    # H3. Controls: one action, the reported state, quick presses, no double press
    ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
    actions = []
    install_routes(page, overrides={"/api/smarthome": SMART_REPLY}, actions=actions)
    page.goto(home_url)
    page.wait_for_selector('[data-room="Lounge"]')
    page.click('[data-sm-key="switch:lounge-lamp"]')
    page.wait_for_function("document.querySelector('[data-sm-key=\"switch:lounge-lamp\"]')?.getAttribute('aria-checked') === 'false'")
    check("a lamp switch sends off and then shows what Home Assistant reports",
          [a[1:] for a in actions] == [("/api/smarthome/lounge-lamp", {"action": "off"})], str(actions))
    actions.clear()
    tv = '[data-sm-key="switch:bedroom-tv"]'
    check("a TV is a switch, without play or volume", page.get_attribute(tv, "aria-checked") == "true"
          and page.locator('[data-sm-key="play:bedroom-tv"], [data-sm-key="louder:bedroom-tv"]').count() == 0)
    for wanted in ("off", "on"):
        page.click(tv)
        page.wait_for_function("want => document.querySelector('[data-sm-key=\"switch:bedroom-tv\"]')?.getAttribute('aria-checked') === want", arg=str(wanted == "on").lower())
    check("a TV switch sends off, then on", [a[1:] for a in actions] == [("/api/smarthome/bedroom-tv", {"action": x}) for x in ("off", "on")], str(actions))
    check("a TV that cannot be switched on reads Off, with no switch",
          "Off" in page.inner_text('[data-room="Guest room"]') and page.locator('[data-sm-key="switch:guest-tv"]').count() == 0)
    actions.clear()
    page.click('[data-sm-key="scene:hall-scene-bright"]')
    page.wait_for_timeout(150)
    check("a scene sends activate", [a[1:] for a in actions] == [("/api/smarthome/hall-scene-bright", {"action": "activate"})], str(actions))
    actions.clear()
    page.click('[data-sm-key="mode:lounge-air-con:cool"]')
    page.wait_for_timeout(150)
    check("air con mode sends set_mode with the chosen mode",
          [a[1:] for a in actions] == [("/api/smarthome/lounge-air-con", {"action": "set_mode", "value": "cool"})], str(actions))
    actions.clear()
    for _ in range(3):
        page.click('[data-sm-key="warmer:hall-heating"]')
    page.wait_for_timeout(900)
    check("three quick + presses send one final temperature",
          [a[2] for a in actions] == [{"action": "set_temperature", "value": 21.0}], str(actions))
    actions.clear()
    page.evaluate("""() => { const b = document.querySelector('[data-sm-key="switch:lounge-lamp"]'); b.click(); b.click(); }""")
    page.wait_for_timeout(250)
    check("a control cannot be pressed twice while an action runs", len([a for a in actions if a[1] == "/api/smarthome/lounge-lamp"]) == 1, str(actions))
    check("controls: no console errors", not errors, "; ".join(errors)[:200])
    ctx.close()

    # H3b. A temperature press made while a mode press runs is sent afterwards, not lost
    ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
    actions = []
    install_routes(page, overrides={"/api/smarthome": SMART_REPLY}, actions=actions, action_delay=0.8)
    page.goto(home_url)
    page.wait_for_selector('[data-room="Hallway"]')
    page.click('[data-sm-key="warmer:hall-heating"]')
    page.click('[data-sm-key="mode:hall-heating:off"]')
    page.wait_for_timeout(2500)
    check("a temperature press waits for a running mode press instead of being lost",
          [a[2] for a in actions] == [{"action": "set_mode", "value": "off"}, {"action": "set_temperature", "value": 20.0}], str(actions))
    check("quick presses: no console errors", not errors, "; ".join(errors)[:200])
    ctx.close()

    # H4. Both themes and phone width
    for theme in ("dark", "light"):
        for size, width, height in (("", 1280, 900), ("-phone", 390, 844)):
            ctx, page, errors = new_page(browser, width, height, theme=theme)
            install_routes(page, overrides={"/api/smarthome": SMART_REPLY})
            page.goto(home_url)
            page.wait_for_selector('[data-room="Lounge"]')
            name = f"smart-home{size}-{theme}"
            check(f"{name}: no horizontal page overflow", overflow_of(page) <= 0, f"overflow {overflow_of(page)}px")
            page.screenshot(path=str(SHOTS / f"{name}.png"), full_page=True)
            check(f"{name}: no console errors", not errors, "; ".join(errors)[:200])
            ctx.close()

    # H4b. The dashboard server itself is gone: its own message, not the browser's wording, and old data stays
    for name, answer, words in (
        ("server gone", lambda route: route.abort("connectionrefused"), "This page can't reach the dashboard server"),
        ("proxy only", lambda route: route.fulfill(status=502, body="<html>Bad Gateway</html>"), "The dashboard server is not answering (HTTP 502)"),
    ):
        ctx, page, errors = new_page(browser, 390, 844, theme="dark")
        install_routes(page, overrides={"/api/smarthome": SMART_REPLY})
        page.goto(home_url)
        page.wait_for_selector('[data-room="Lounge"]')
        page.unroute("**/api/**")
        page.route("**/api/**", answer)
        page.evaluate("Promise.all([refreshAll(), loadSmartHome(true)])")
        home = page.inner_text("#home-view")
        page.click("#tab-metrics")
        page.wait_for_selector("#top:visible")
        metrics = page.inner_text("#top")
        check(f"{name}: both tabs say so", words in home and words in metrics and "Failed to fetch" not in home + metrics, home[:200])
        check(f"{name}: the last data stays, with its time", "Showing data from" in metrics, metrics[:200])
        check(f"{name}: no horizontal page overflow", overflow_of(page) <= 0, f"overflow {overflow_of(page)}px")
        ctx.close()

    # H5. Failure states say which, turn controls off, and leave Metrics working
    for kind, message, words in (
        ("refused", "Home Assistant refused the token. Make a new one and put it in HA_TOKEN", "refused the token"),
        ("settings", "HA_URL is not a valid web address. Check the address and port in .env", "mistake in the settings"),
        ("config", 'smarthome.json item 1 "name" must be text', "file has a mistake"),
        ("forbidden", "Home Assistant does not allow this request. Look in its ip_bans.yaml", "refused access"),
        ("reply", "Home Assistant answered with a redirect. Put the final address in HA_URL", "unexpected reply"),
        ("unreachable", "Home Assistant refused the connection. Check that it is running", "cannot be reached"),
    ):
        ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
        install_routes(page, overrides={"/api/smarthome": {"configured": True, "home": None, "error": {"kind": kind, "message": message}}})
        page.goto(home_url)
        page.wait_for_selector("#home-view .notice")
        check(f"{kind}: says what is wrong and shows no controls",
              words in page.inner_text("#home-view") and page.locator("[data-sm-key]").count() == 0, page.inner_text("#home-view")[:160])
        page.click("#tab-metrics")
        page.wait_for_selector("#top:visible")
        check(f"{kind}: the Infrastructure tab still works", page.is_visible("#top"))
        ctx.close()


def smarthome_dial_checks(browser, url):
    """#145: the climate dials in all four states, +/- set point, switch words, not responding, Tab order, icons, phone width."""
    home_url = url + "#home"
    units = [
        S._item("dial-idle", "Idle unit", "Dial room", "climate", "heat", ["set_mode", "set_temperature"], mode="heat", action="idle",
                current=18.4, target=18.5, minimum=5, maximum=30, step=0.5, modes=["off", "heat", "cool"]),
        S._item("dial-heat", "Heating unit", "Dial room", "climate", "heat", ["set_mode", "set_temperature"], mode="heat", action="heating",
                current=19.2, target=19.5, minimum=5, maximum=30, step=0.5, modes=["off", "heat"]),
        S._item("dial-cool", "Cooling unit", "Dial room", "climate", "cool", ["set_mode", "set_temperature"], mode="cool", action="cooling",
                current=25.0, target=23.0, minimum=16, maximum=30, step=0.5, modes=["off", "heat", "cool"]),
        S._item("dial-off", "Off unit", "Dial room", "climate", "off", ["set_mode", "set_temperature"], mode="off", action=None,
                current=17.0, target=16.0, minimum=5, maximum=30, step=0.5, modes=["off", "heat", "cool"]),
        S._item("dial-none", "Unknown unit", "Dial room", "climate", "heat", ["set_mode", "set_temperature"], mode="heat", action=None,
                current=12.0, target=21.0, minimum=5, maximum=30, step=0.5, modes=["off", "heat"]),
        S._item("dial-dry", "Drying unit", "Dial room", "climate", "dry", ["set_mode", "set_temperature"], mode="dry", action="drying",
                current=20.0, target=20.0, minimum=5, maximum=30, step=0.5, modes=["off", "dry"]),
        S._item("dial-blow", "Fan unit", "Dial room", "climate", "fan_only", ["set_mode", "set_temperature"], mode="fan_only", action="fan",
                current=20.0, target=20.0, minimum=5, maximum=30, step=0.5, modes=["off", "fan_only"]),
        S._item("dial-dead", "Dead unit", "Dial room", "climate", "unavailable", ["set_mode", "set_temperature"], mode=None, action=None,
                current=None, target=None, minimum=5, maximum=30, step=0.5, modes=["off", "heat"]),
        S._item("dial-fan", "Office fan", "Dial room", "switch", "off", ["off", "on"], on=False),
    ]
    payload = {**S.SMART_HOME, "rooms": S.SMART_HOME["rooms"] + [{"name": "Dial room", "temperature": None, "humidity": None}],
               "items": units}
    reply = {"configured": True, "home": payload, "error": None}

    ctx, page, errors = new_page(browser, 1280, 900, theme="light")
    actions = []
    install_routes(page, overrides={"/api/smarthome": reply}, actions=actions)
    page.goto(home_url)
    page.wait_for_selector('[data-room="Dial room"] [data-sm-key="warmer:dial-heat"]')
    info = page.evaluate("""() => {
      const out = {};
      for (const id of ["dial-idle", "dial-heat", "dial-cool", "dial-off", "dial-none", "dial-dry", "dial-blow"]) {
        const wrap = document.querySelector(`[data-sm-key="warmer:${id}"]`).closest(".dialwrap");
        const arcPath = wrap.querySelector(".dial-face svg path[class^='arc-']:not(.arc-track)");
        out[id] = {
          tint: wrap.className.split(" ").find(c => c.startsWith("t-")) || "",
          word: wrap.querySelector(".dmeta > span[class^='st-']") ? wrap.querySelector(".dmeta > span[class^='st-']").textContent : "",
          arcClass: arcPath ? arcPath.className.baseVal : "",
          dot: !!wrap.querySelector(".dial-dot"),
          label: wrap.querySelector(".dial-face svg").getAttribute("aria-label"),
          target: wrap.querySelector("output").textContent,
          minus: !!document.querySelector(`[data-sm-key="cooler:${id}"]`) && document.querySelector(`[data-sm-key="cooler:${id}"]`).getAttribute("aria-label").startsWith("Lower "),
          plus: !!document.querySelector(`[data-sm-key="warmer:${id}"]`).getAttribute("aria-label").startsWith("Raise "),
        };
      }
      return out;
    }""")
    check("dials: idle is a neutral tint with the word Idle", info["dial-idle"]["tint"] == "t-idle" and info["dial-idle"]["word"] == "Idle", str(info["dial-idle"]))
    check("dials: heating is orange with the word Heating", info["dial-heat"]["tint"] == "t-heat" and info["dial-heat"]["word"] == "Heating"
          and info["dial-heat"]["arcClass"] == "arc-heat", str(info["dial-heat"]))
    check("dials: cooling is blue with the word Cooling", info["dial-cool"]["tint"] == "t-cool" and info["dial-cool"]["word"] == "Cooling"
          and info["dial-cool"]["arcClass"] == "arc-cool", str(info["dial-cool"]))
    check("dials: off is neutral (muted arc, no tint) and says Off", info["dial-off"]["tint"] == "t-off" and info["dial-off"]["word"] == "Off"
          and info["dial-off"]["arcClass"] == "arc-off",
          str(info["dial-off"]))
    check("dials: unknown action shows no action word and a neutral tint, never Idle",
          info["dial-none"]["word"] == "" and info["dial-none"]["tint"] == "t-none" and info["dial-none"]["arcClass"] == "arc-off"
          and "Idle" not in info["dial-none"]["label"], str(info["dial-none"]))
    check("dials: drying and fan have their own words, neutral tint",
          info["dial-dry"]["word"].startswith("Drying") and info["dial-blow"]["word"].startswith("Fanning")
          and info["dial-dry"]["tint"] == "t-none" and info["dial-blow"]["tint"] == "t-none", str((info["dial-dry"], info["dial-blow"])))
    check("dials: each shows the set-point dot, a labelled face and both buttons",
          all(info[k]["dot"] and info[k]["minus"] and info[k]["plus"] for k in info) and "set" in info["dial-heat"]["label"]
          and "19.5" in info["dial-heat"]["target"], str(info["dial-heat"]))
    check("dials: the dial face says the state in words for screen readers",
          "Heating" in info["dial-heat"]["label"] and "now 19.2" in info["dial-heat"]["label"], info["dial-heat"]["label"])
    check("dials: the reading comes with its word, not only colour",
          page.locator('[data-room="Dial room"] .dialwrap .dmeta').all_inner_texts()[1].startswith("Heating"))

    # +/- set point: one press each way, sent after the short pause
    actions.clear()
    page.click('[data-sm-key="warmer:dial-heat"]')
    check("plus: the set point shows the next step at once", page.inner_text('[data-room="Dial room"] .dialwrap.t-heat output') == "20°",
          page.inner_text('[data-room="Dial room"] .dialwrap.t-heat output'))
    page.click('[data-sm-key="cooler:dial-idle"]')
    page.click('[data-sm-key="cooler:dial-idle"]')
    page.wait_for_timeout(900)
    check("plus sends set_temperature with the new value", [a[2] for a in actions if a[1].endswith("dial-heat")] == [{"action": "set_temperature", "value": 20.0}], str(actions))
    check("minus twice sends one final lower value", [a[2] for a in actions if a[1].endswith("dial-idle")] == [{"action": "set_temperature", "value": 17.5}], str(actions))
    actions.clear()

    # Switches: On/Off as words, with a labelled switch
    check("switch: the fan reads Off in words with a labelled switch",
          page.inner_text('[data-room="Dial room"] .swrow').startswith("Off")
          and page.get_attribute('[data-sm-key="switch:dial-fan"]', "aria-label") == "Office fan, Off")
    check("switch: is a real switch control", page.get_attribute('[data-sm-key="switch:dial-fan"]', "role") == "switch")

    # Not answering: red word with an icon, no dial or buttons
    dead = page.locator('[data-room="Dial room"] .st-bad')
    check("not responding: a red word with an icon", dead.count() == 1 and "Not answering" in dead.inner_text() and dead.locator("svg").count() == 1,
          dead.first.inner_text() if dead.count() else "missing")
    check("not responding: no set-point buttons for that unit", page.locator('[data-sm-key="warmer:dial-dead"]').count() == 0)

    # Icons: inline SVG on modes and the Home Assistant link
    check("icons: each mode button has an inline icon",
          page.locator('[data-sm-key="mode:dial-heat:heat"] svg').count() == 1 and page.locator('[data-sm-key="mode:dial-heat:cool"]').count() == 0)
    icons = page.evaluate("""() => {
      const pick = name => [...document.querySelectorAll('[data-room="Dial room"] .lbl-text')].find(e => e.textContent === name)
        .parentElement.querySelector("svg path").getAttribute("d");
      return { heat: pick("Heating unit") === ICON_PATHS.flame[0], cool: pick("Cooling unit") === ICON_PATHS.snow[0] };
    }""")
    check("icons: a heating-only unit shows a flame, an air con that cools shows a snowflake", icons["heat"] and icons["cool"], str(icons))

    # Tab order: minus, then plus, then the mode buttons of the same unit
    page.focus('[data-sm-key="cooler:dial-heat"]')
    order = []
    for _ in range(3):
        page.keyboard.press("Tab")
        order.append(page.evaluate("() => document.activeElement.getAttribute('data-sm-key') || document.activeElement.id"))
    check("tab order: minus, then plus, then the modes", order[0] == "warmer:dial-heat" and order[1] == "mode:dial-heat:off" and order[2] == "mode:dial-heat:heat", str(order))
    check("dials: no console errors", not errors, "; ".join(errors)[:200])
    ctx.close()

    # A long name is cut with an ellipsis before the play button, never drawn over it (Kitchen speaker, 1280 px)
    ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
    install_routes(page, overrides={"/api/smarthome": SMART_REPLY})
    page.goto(home_url)
    page.wait_for_selector('[data-room="Kitchen"] .lbl-text')
    clip = page.evaluate("""() => {
      const t = [...document.querySelectorAll('[data-room="Kitchen"] .lbl-text')].find(e => e.textContent === "Speaker");
      const row = t.closest(".ln"), after = row.lastElementChild;
      const r = document.createRange(); r.selectNodeContents(t);
      return { textW: r.getBoundingClientRect().width, boxW: t.getBoundingClientRect().width,
               fits: r.getBoundingClientRect().width <= t.getBoundingClientRect().width + 1,
               gap: after.getBoundingClientRect().left - t.getBoundingClientRect().right };
    }""")
    check("labels: the Kitchen Speaker name is not cut by the play button", clip["fits"] and clip["gap"] >= 0, str(clip))
    check("labels: no console errors at 1280 px", not errors, "; ".join(errors)[:200])
    ctx.close()

    # Phone 390 wide: no sideways scroll and buttons at least 44px
    ctx, page, errors = new_page(browser, 390, 844, theme="dark")
    install_routes(page, overrides={"/api/smarthome": reply})
    page.goto(home_url)
    page.wait_for_selector('[data-room="Dial room"] [data-sm-key="warmer:dial-heat"]')
    check("dials phone: no horizontal page overflow", overflow_of(page) <= 0, f"overflow {overflow_of(page)}px")
    small = page.evaluate("""() => [...document.querySelectorAll('[data-room="Dial room"] .dbtn')].map(b => b.getBoundingClientRect().width)""")
    check("dials phone: the set-point buttons are at least 44px wide", small and min(small) >= 44, str(small))
    page.screenshot(path=str(SHOTS / "smart-home-dials-phone-dark.png"), full_page=True)
    check("dials phone: no console errors", not errors, "; ".join(errors)[:200])
    ctx.close()


def internet_outage_checks(browser, url):
    """#167 and #184: the Internet outages card on Services. One status block per state (Online, Checking, Down now,
    Status unknown, Waiting, Off), the key figures, the 30-day strip with no-data days, hover and keyboard focus,
    light and dark themes, and the phone width. Sample data only (example.net, 192.0.2.x)."""
    now = int(time.time())
    # Anchor the seeded days to local noon so a check near midnight never splits one
    # outage across two day marks or shifts the no-data day count.
    today = datetime.datetime.now().replace(hour=12, minute=0, second=0, microsecond=0)
    noon = lambda days_ago: int((today - datetime.timedelta(days=days_ago)).timestamp())
    up = {"configured": True, "targets": ["example.net", "192.0.2.53"], "error": None, "state": "up", "since": now - 7200,
          "last_check": now - 40, "keep_days": 30, "failing": 0, "watch_since": noon(20),
          "outages": [{"started": noon(7), "ended": noon(7) + 400, "seconds": 400},
                      {"started": noon(14), "ended": noon(14) + 1260, "seconds": 1260}]}
    down = {**up, "state": "down", "since": now - 300, "outages": [{"started": now - 300, "ended": None, "seconds": None}, *up["outages"]]}
    checking = {**up, "failing": 1}
    stale = {**up, "last_check": now - 900}
    waiting = {**up, "last_check": None, "watch_since": None, "outages": []}
    off = {"configured": False, "targets": [], "error": None, "state": "up", "since": None, "last_check": None, "keep_days": 30, "outages": []}
    cases = (
        ("internet", 1280, up, "dark", "good", "Online"),
        ("internet-light", 1280, up, "light", "good", "Online"),
        ("internet-checking", 1280, checking, "dark", "warn", "Checking"),
        ("internet-down", 1280, down, "dark", "bad", "Down now"),
        ("internet-stale", 1280, stale, "dark", "off", "Status unknown"),
        ("internet-waiting", 1280, waiting, "dark", "off", "Waiting for the first check"),
        ("internet-off", 1280, off, "dark", None, None),
        ("internet-phone", 390, up, "dark", "good", "Online"),
    )
    for name, width, reply, theme, level, word in cases:
        ctx, page, errors = new_page(browser, width, 900, theme=theme)
        install_routes(page, overrides={"/api/internet-outages": reply})
        page.goto(url + "#services")
        page.wait_for_selector("#internet:not([hidden])")
        body = page.inner_text("#internet")
        check(f"{name}: the card is on Services and its jump link shows",
              page.is_visible("#internet") and page.is_visible("#jump-internet"))
        if level is None:
            check(f"{name}: off by default, with the Settings place to turn it on",
                  "Off by default" in body and "Settings, Services (Internet check addresses)" in body, body[:200])
        else:
            block = page.locator("#internet .net-status")
            check(f"{name}: the status block says {word} with its level", block.count() == 1 and word in block.inner_text()
                  and f"net-status {level}" in (block.get_attribute("class") or ""), block.first.get_attribute("class") if block.count() else "none")
            icon = page.locator("#internet .net-icon").inner_text().strip() if block.count() else ""
            check(f"{name}: the state has an icon as well as colour", icon in ("✓", "!", "✕", "○"), repr(icon))
            if level == "good":
                check(f"{name}: the key figures show no outage in the last hour and two outages",
                      "Outages, last 30 days" in body and "21 min" in body and "2" in page.locator(".net-fig").nth(1).inner_text())
                check(f"{name}: the 30 days have one mark each, and the days before the first check are no data",
                      page.locator("#internet .net-day").count() == 30
                      and page.locator("#internet .net-day.nodata").count() == 9
                      and page.locator("#internet .net-day.outage").count() == 2)
                check(f"{name}: the explanation is footer text", "One address failing is not an outage" in body)
            if level == "bad":
                check(f"{name}: an open outage says Down now and counts the running time",
                      "Down for" in body and "Still down" in body and page.locator("#internet .net-fig").nth(0).inner_text().strip().endswith("Now"))
            if level == "warn":
                check(f"{name}: the amber state names the failing address count",
                      "1 of 2 addresses did not answer" in body)
            if level == "off" and word == "Status unknown":
                check(f"{name}: stale data is never shown as Online", "Online" not in block.inner_text())
            if page.locator("#internet .net-day.outage").count():
                page.locator("#internet .net-day.outage").first.hover()
                check(f"{name}: a strip mark names its day and downtime on hover",
                      "outage" in page.locator("#internet .net-info").inner_text() and "down" in page.locator("#internet .net-info").inner_text(),
                      page.locator("#internet .net-info").inner_text())
        if name == "internet":
            page.locator("#internet .net-day").nth(20).focus()
            check("internet: a strip mark names its day on keyboard focus", "no data" not in page.locator("#internet .net-info").inner_text()
                  and page.locator("#internet .net-info").inner_text() != "Hover or focus a day for its details.")
            check("internet: a day mark can be reached with the keyboard", page.locator("#internet .net-day").first.get_attribute("tabindex") == "0")
        check(f"{name}: no horizontal page overflow", overflow_of(page) <= 0, f"overflow {overflow_of(page)}px")
        if name == "internet-phone":
            check(f"{name}: no console errors", not errors, "; ".join(errors)[:200])
        ctx.close()

def morning_settings_checks(browser, url):
    """#166: Settings, Services, ntfy card: the morning summary mode and time are saved, and a bad value is refused in the card.
    Real server with its settings in a temp folder. No ntfy message is sent (the test app has no ntfy topic)."""
    site = RealApp(with_settings=True)
    ctx, page, errors = signed_in_page(site, browser, 1280, 900, theme="dark")
    page.goto(site.url + "#settings")
    settings_page(page, "services")
    card = page.locator('[data-card="ntfy"]')
    card.wait_for()
    mode = card.get_by_label("Morning summary", exact=True)
    at = card.get_by_label("Morning summary time", exact=True)
    check("morning settings: both fields start empty, so the summary is off",
          mode.input_value() == "" and at.input_value() == "")
    mode.fill("sometimes")
    at.fill("07:30")
    card.get_by_role("button", name=re.compile(r"^Save")).click()
    card.locator("[role=alert]").wait_for()
    alert = card.locator("[role=alert]").inner_text()
    stored = httpx.get(f"{site.url}/api/config/settings", cookies={"homelab_session": site.token}).json()
    value = next(i["value"] for i in stored["items"] if i["key"] == "MORNING_SUMMARY")
    check("morning settings: a mode that is not off, attention or always is refused, and nothing is saved",
          "off, attention or always" in alert and value == "", alert[:200])
    mode.fill("attention")
    at.fill("7.30")
    card.get_by_role("button", name=re.compile(r"^Save")).click()
    card.locator("[role=alert]").wait_for()
    check("morning settings: a time that is not HH:MM is refused in the card", "HH:MM" in card.locator("[role=alert]").inner_text())
    at.fill("07:45")
    card.get_by_role("button", name=re.compile(r"^Save")).click()
    saved = ""
    for _ in range(50):
        stored = httpx.get(f"{site.url}/api/config/settings", cookies={"homelab_session": site.token}).json()
        saved = next(i["value"] for i in stored["items"] if i["key"] == "MORNING_SUMMARY_TIME")
        if saved:
            break
        time.sleep(0.1)
    check("morning settings: a valid mode and time are saved", saved == "07:45" and next(i["value"] for i in stored["items"] if i["key"] == "MORNING_SUMMARY") == "attention", saved)
    page.reload()
    settings_page(page, "services")
    card = page.locator('[data-card="ntfy"]')
    card.wait_for()
    check("morning settings: the saved values are shown back after a reload",
          card.get_by_label("Morning summary", exact=True).input_value() == "attention" and card.get_by_label("Morning summary time", exact=True).input_value() == "07:45")
    # Exactly two 400s are expected: the two refused saves above. The 503s are the test app's missing Proxmox.
    unexpected = [e for e in errors if "503" not in e and "status of 400" not in e]
    refused = sum("status of 400" in e for e in errors)
    check("morning settings: no console errors except the expected 503s and the two refused saves (400)", not unexpected and refused == 2, "; ".join(errors)[:200])
    ctx.close()
    site.stop()


def ntfy_topic_checks(browser, url):
    """#207: Settings, Services, ntfy: a topic with a space is refused in the field and nothing is saved; a valid topic is saved.
    Sample addresses only (192.0.2.10); a temporary settings folder."""
    site = RealApp(with_settings=True)
    ctx, page, errors = signed_in_page(site, browser, 1280, 900, theme="dark")
    page.goto(site.url + "#settings")
    settings_page(page, "services")
    row = page.locator(".cfg-row", has=page.get_by_label("ntfy topic", exact=True))
    row.wait_for()
    card = page.locator("section.block", has=row)
    field = row.get_by_label("ntfy topic", exact=True)

    def stored_topic():
        stored = httpx.get(f"{site.url}/api/config/settings", cookies={"homelab_session": site.token}).json()
        return next(i["value"] for i in stored["items"] if i["key"] == "NTFY_TOPIC")

    field.fill("homelab alerts")
    card.get_by_role("button", name=re.compile(r"^Save")).click()
    row.locator("[role=alert]").wait_for()
    alert = row.locator("[role=alert]").inner_text()
    check("ntfy topic: a topic with a space is refused in the field, and nothing is saved",
          "letters, digits" in alert and stored_topic() != "homelab alerts", alert[:200])
    field.fill("homelab-alerts")
    card.get_by_role("button", name=re.compile(r"^Save")).click()
    for _ in range(50):
        if stored_topic() == "homelab-alerts":
            break
        time.sleep(0.1)
    check("ntfy topic: a valid topic is saved", stored_topic() == "homelab-alerts", f"stored {stored_topic()!r}")
    # Expected: the refused save (400) and the sample site having no Proxmox (503). Anything else is an error.
    real = [e for e in errors if "status of 503" not in e and "status of 400" not in e]
    check("ntfy topic: no console errors", not real, "; ".join(real[:2]))
    ctx.close()
    site.stop()


def restart_notice_checks(browser, url):
    """#209: Settings, Access: saving a name the dashboard is opened by says a restart is needed.
    Sample names only (dash.example.net); a temporary settings folder."""
    site = RealApp(with_settings=True)
    ctx, page, errors = signed_in_page(site, browser, 1280, 900, theme="dark")
    page.goto(site.url + "#settings")
    settings_page(page, "access")
    row = page.locator(".cfg-row", has=page.get_by_label("Names you open the dashboard by", exact=True))
    row.wait_for()
    card = page.locator("section.block", has=row)
    field = row.get_by_label("Names you open the dashboard by", exact=True)
    field.fill("dash.example.net")
    card.get_by_role("button", name=re.compile(r"^Save")).click()
    note = page.locator("#settings-view").get_by_text("saved.", exact=False).first
    note.wait_for(timeout=10000)
    text = page.locator("#settings-view").inner_text()
    check("restart notice: a saved name shows that a restart is needed",
          "Restart the dashboard for it to take effect" in text, text[text.find("saved"):][:160])
    real = [e for e in errors if "status of 503" not in e and "status of 400" not in e]
    check("restart notice: no console errors", not real, "; ".join(real[:2]))
    ctx.close()
    site.stop()


def settings_day_checks(browser, url):
    """#206: Settings, Advanced, Clean-up and backups: a 0 for a backup or certificate day is refused in the field,
    nothing is saved, and a valid value is saved and shown back. Sample addresses only; a temporary settings folder."""
    site = RealApp(with_settings=True)
    ctx, page, errors = signed_in_page(site, browser, 1280, 900, theme="dark")
    page.goto(site.url + "#settings")
    settings_page(page, "advanced")
    row = page.locator(".cfg-row", has_text="Backup turns amber after (days)")
    row.wait_for()
    card = page.locator("section.block", has=row)
    field = row.locator("input")
    field.fill("0")
    card.get_by_role("button", name=re.compile(r"^Save")).click()
    row.locator("[role=alert]").wait_for()
    alert = row.locator("[role=alert]").inner_text()
    stored = httpx.get(f"{site.url}/api/config/settings", cookies={"homelab_session": site.token}).json()
    value = next(i["value"] for i in stored["items"] if i["key"] == "BACKUP_WARN_DAYS")
    check("settings days: a 0 is refused in the field, and nothing is saved",
          "above 0" in alert and value != "0", alert[:200])
    field.fill("5")  # amber must stay below red (7 by default)
    card.get_by_role("button", name=re.compile(r"^Save")).click()
    for _ in range(50):
        stored = httpx.get(f"{site.url}/api/config/settings", cookies={"homelab_session": site.token}).json()
        value = next(i["value"] for i in stored["items"] if i["key"] == "BACKUP_WARN_DAYS")
        if value == "5":
            break
        time.sleep(0.1)
    check("settings days: a valid value is saved", value == "5", f"stored {value!r}")
    # Expected: the refused 0 save (400) and the sample site having no Proxmox (503). Anything else is an error.
    real = [e for e in errors if "status of 503" not in e and "status of 400" not in e]
    check("settings days: no console errors", not real, "; ".join(real[:2]))
    ctx.close()
    site.stop()


def activity_cap_checks(browser, url):
    """#195: Settings, Advanced: the activity log size cap is refused in the field when it is not a whole number of MB
    or is out of range, and a valid value is saved and shown back. Desktop and phone widths; sample data only."""
    for width, height in ((1280, 900), (390, 844)):
        site = RealApp(with_settings=True)
        ctx, page, errors = signed_in_page(site, browser, width, height, theme="dark")
        page.goto(site.url + "#settings")
        settings_page(page, "advanced")
        row = page.locator(".cfg-row", has_text="Activity log size cap (MB)")
        row.wait_for()
        card = page.locator("section.block", has=row)
        field = row.locator("input")

        def stored_value():
            stored = httpx.get(f"{site.url}/api/config/settings", cookies={"homelab_session": site.token}).json()
            return next((i["value"] for i in stored["items"] if i["key"] == "ACTIVITY_LOG_CAP_MB"), "")

        before = stored_value()
        field.fill("-5")
        card.get_by_role("button", name=re.compile(r"^Save")).click()
        row.locator("[role=alert]").wait_for()
        alert = row.locator("[role=alert]").inner_text()
        check(f"activity cap {width}px: a negative value is refused in the field, and nothing is saved",
              "0 for no limit" in alert and stored_value() == before, alert[:200])
        field.fill("50")
        card.get_by_role("button", name=re.compile(r"^Save")).click()
        for _ in range(50):
            if stored_value() == "50":
                break
            time.sleep(0.1)
        check(f"activity cap {width}px: a valid value is saved", stored_value() == "50", f"stored {stored_value()!r}")
        real = [e for e in errors if "status of 503" not in e and "status of 400" not in e]
        check(f"activity cap {width}px: no console errors", not real, "; ".join(real[:2]))
        ctx.close()
        site.stop()


def history_cap_checks(browser, url):
    """#195: Settings, Advanced: the history size cap (trends, outages, alerts, changes) is refused in the field when it is not a whole number of MB
    or is out of range, and a valid value is saved and shown back. Desktop and phone widths; sample data only."""
    for width, height in ((1280, 900), (390, 844)):
        site = RealApp(with_settings=True)
        ctx, page, errors = signed_in_page(site, browser, width, height, theme="dark")
        page.goto(site.url + "#settings")
        settings_page(page, "advanced")
        row = page.locator(".cfg-row", has_text=re.compile(r"^History size cap \(MB\)"))
        row.wait_for()
        card = page.locator("section.block", has=row)
        field = row.locator("input")

        def stored_value():
            stored = httpx.get(f"{site.url}/api/config/settings", cookies={"homelab_session": site.token}).json()
            return next((i["value"] for i in stored["items"] if i["key"] == "HISTORY_CAP_MB"), "")

        before = stored_value()
        field.fill("-5")
        card.get_by_role("button", name=re.compile(r"^Save")).click()
        row.locator("[role=alert]").wait_for()
        alert = row.locator("[role=alert]").inner_text()
        check(f"history cap {width}px: a negative value is refused in the field, and nothing is saved",
              "0 for no limit" in alert and stored_value() == before, alert[:200])
        field.fill("50")
        card.get_by_role("button", name=re.compile(r"^Save")).click()
        for _ in range(50):
            if stored_value() == "50":
                break
            time.sleep(0.1)
        check(f"history cap {width}px: a valid value is saved", stored_value() == "50", f"stored {stored_value()!r}")
        real = [e for e in errors if "status of 503" not in e and "status of 400" not in e]
        check(f"history cap {width}px: no console errors", not real, "; ".join(real[:2]))
        ctx.close()
        site.stop()


def stored_data_checks(browser, url):
    """#195: Settings, Advanced: the Stored data table lists each store with its limit, size and status. The journald
    row is read-only (no controls). Desktop and phone widths; a temporary settings folder, sample data only."""
    for width, height in ((1280, 900), (390, 844)):
        site = RealApp(with_settings=True)
        ctx, page, errors = signed_in_page(site, browser, width, height, theme="dark")
        page.goto(site.url + "#settings")
        settings_page(page, "advanced")
        block = page.locator("section#stored-data")
        block.wait_for()
        block.locator("tr[data-store]").first.wait_for()
        rows = block.locator("tr[data-store]")
        names = [rows.nth(i).get_attribute("data-store") for i in range(rows.count())]
        check(f"stored data {width}px: each store is listed",
              names == ["Activity log", "Alert history", "Changes", "Trend history", "Outage history",
                        "Settings change history", "Service logs (journald)"], str(names))
        activity = block.locator("tr[data-store='Activity log']").inner_text()
        check(f"stored data {width}px: the activity log says the owner decides, with no size limit",
              "Owner decides" in activity and "no limit" in activity, activity[:200])
        journald = block.locator("tr[data-store='Service logs (journald)']")
        check(f"stored data {width}px: journald is read-only and says it is set on the host",
              journald.locator("input, select, button").count() == 0 and "Set on the host" in journald.inner_text(),
              journald.inner_text()[:200])
        real = [e for e in errors if "status of 503" not in e and "status of 400" not in e]
        check(f"stored data {width}px: no console errors", not real, "; ".join(real[:2]))
        ctx.close()
        site.stop()


def header_one_checks(browser, url):
    """#154 step 1: one header on every page, the same tabs, the logo and the Theme control (icon plus word) on each
    of the six pages, at desktop and phone width. Sample data only."""
    views = ["#bookmarks", "#infrastructure", "#backups", "#services", "#family", "#settings"]
    for width, height in ((1280, 900), (390, 844)):
        site = RealApp(with_settings=True)
        ctx, page, errors = signed_in_page(site, browser, width, height, theme="dark")
        tab_sets = []
        for view in views:
            page.goto(site.url + view)
            page.wait_for_selector("header.top", state="attached")
            page.wait_for_timeout(300)
            name = view[1:]
            check(f"header {width}px {name}: one header on the page", page.locator("header.top").count() == 1)
            logo = page.locator("header.top .brand svg")
            check(f"header {width}px {name}: logo is shown", logo.count() == 1 and logo.is_visible())
            theme = page.locator("#theme-btn")
            check(f"header {width}px {name}: Theme control has an icon and the word",
                  theme.is_visible() and theme.locator("svg").count() == 1 and "Theme" in theme.inner_text(),
                  theme.inner_text()[:40])
            tab_sets.append(tuple(page.locator("nav.tabs a:visible").all_inner_texts()))
            # #154 step 2: one search control with the same Ctrl K hint on every tab; it opens the search
            search = page.locator("header.top #search-btn")
            check(f"search {width}px {name}: one search control, visible", search.count() == 1 and search.is_visible())
            if width == 1280:
                check(f"search 1280px {name}: same Ctrl K hint", search.locator("kbd").inner_text() == "Ctrl K",
                      search.inner_text()[:40])
            search.click()
            opened = page.wait_for_selector("#search-dialog[open]", timeout=3000) is not None
            check(f"search {width}px {name}: the control opens search", opened)
            page.keyboard.press("Escape")
            if name == "bookmarks":
                placeholders = [page.get_attribute("#link-search", "placeholder"),
                                page.get_attribute("#smarthome-search", "placeholder")]
                check("search: filter boxes have no second keyboard hint",
                      all("/" not in (p or "") for p in placeholders), str(placeholders))
        check(f"header {width}px: the same tabs on every page", len(set(tab_sets)) == 1, str(set(tab_sets))[:200])
        real = [e for e in errors if "status of 503" not in e and "status of 400" not in e and "status of 401" not in e]
        check(f"header {width}px: no console errors", not real, "; ".join(real[:2]))
        ctx.close()
        site.stop()


def touch_button_checks(browser, url):
    """#154 step 4: on a touch phone width (390 px) the VM and container actions and the Settings secret buttons are
    at least 44 px high. Sample data only; the VM action is only read, the confirm dialog is cancelled."""
    # Infrastructure: VM Reboot button
    ctx, page, errors = new_page(browser, 390, 844, theme="dark", touch=True)
    install_routes(page)
    page.goto(url + "#metrics")
    page.wait_for_selector("text=vm_example_a", state="attached")
    open_folded(page, "vms")
    reboot = page.locator("#vms-body .card", has_text="vm_example_b").get_by_role("button", name="Reboot")
    height = reboot.bounding_box()["height"] if reboot.count() else 0
    check("touch 390px: VM Reboot button is at least 44 px high", height >= 44, f"{height:.1f}px")
    # Section head buttons (Refresh, Hide) of the Containers section
    head_heights = page.eval_on_selector_all(
        "section:has(#ct-body) .head-tools > button",
        "els => els.filter(e => e.offsetParent !== null).map(e => [e.className, e.getBoundingClientRect().height])")
    check("touch 390px: Containers section Refresh and Hide are at least 44 px high",
          bool(head_heights) and all(hh >= 44 for _, hh in head_heights),
          ", ".join(f"{c or 'button'} {hh:.1f}px" for c, hh in head_heights))
    ctx.close()

    # Settings: secret Set/Replace/Clear buttons
    site = RealApp(with_settings=True)
    ctx, page, errors = signed_in_page(site, browser, 390, 844, theme="dark")
    page.goto(site.url + "#settings")
    settings_page(page, "services")
    # Only buttons that are shown (a hidden one has no size); the count of hidden ones is in the detail
    shown = page.eval_on_selector_all("button[data-key^='secret-']", "els => els.filter(e => e.offsetParent !== null).map(e => e.getBoundingClientRect().height)")
    total = page.locator("button[data-key^='secret-']").count()
    check("touch 390px: shown Settings secret buttons are at least 44 px high",
          bool(shown) and all(hh >= 44 for hh in shown), f"{len(shown)} shown of {total}, smallest {min(shown) if shown else 'none'} px")
    ctx.close()
    site.stop()


def vm_memory_host_checks(browser, url):
    """#208: Settings, Proxmox hosts: VM memory from hosts with a name that is not a Container host is refused in the field;
    a name from Container hosts is saved. Sample addresses only (192.0.2.11); a temporary settings folder."""
    site = RealApp(with_settings=True)
    ctx, page, errors = signed_in_page(site, browser, 1280, 900, theme="dark")
    page.goto(site.url + "#settings")
    settings_page(page, "containers")
    hosts_row = page.locator(".cfg-row", has=page.get_by_label("Container hosts", exact=True))
    hosts_row.wait_for()
    hosts_row.get_by_label("Container hosts", exact=True).fill("box1:deploy@192.0.2.11")
    page.locator("section.block", has=hosts_row).get_by_role("button", name=re.compile(r"^Save")).click()
    for _ in range(50):
        stored = httpx.get(f"{site.url}/api/config/settings", cookies={"homelab_session": site.token}).json()
        if any(i["key"] == "PODMAN_HOSTS" and i["value"] == "box1:deploy@192.0.2.11" for i in stored["items"]):
            break
        time.sleep(0.1)
    settings_page(page, "proxmox")
    row = page.locator(".cfg-row", has=page.get_by_label("VM memory from hosts", exact=True))
    row.wait_for()
    card = page.locator("section.block", has=row)
    field = row.get_by_label("VM memory from hosts", exact=True)

    def stored_value():
        stored = httpx.get(f"{site.url}/api/config/settings", cookies={"homelab_session": site.token}).json()
        return next(i["value"] for i in stored["items"] if i["key"] == "VM_MEMORY_HOSTS")

    before = stored_value()
    field.fill("101:boxx")
    card.get_by_role("button", name=re.compile(r"^Save")).click()
    row.locator("[role=alert]").wait_for()
    alert = row.locator("[role=alert]").inner_text()
    check("vm memory host: a name that is not a container host is refused in the field, and nothing is saved",
          "not in Container hosts" in alert and stored_value() == before, alert[:200])
    field.fill("101:box1")
    card.get_by_role("button", name=re.compile(r"^Save")).click()
    for _ in range(50):
        if stored_value() == "101:box1":
            break
        time.sleep(0.1)
    check("vm memory host: a container host name is saved", stored_value() == "101:box1", f"stored {stored_value()!r}")
    # A VM link still uses box1: renaming that Container host is refused beside its field, and nothing is saved.
    settings_page(page, "containers")
    hosts_row = page.locator(".cfg-row", has=page.get_by_label("Container hosts", exact=True))
    hosts_row.wait_for()
    hosts_card = page.locator("section.block", has=hosts_row)
    hosts_row.get_by_label("Container hosts", exact=True).fill("box2:deploy@192.0.2.11")
    hosts_card.get_by_role("button", name=re.compile(r"^Save")).click()
    hosts_row.locator("[role=alert]").wait_for()
    host_alert = hosts_row.locator("[role=alert]").inner_text()
    check("vm memory host: renaming a Container host that a VM uses is refused, and nothing is saved",
          "VM 101 still uses box1" in host_alert and stored_value() == "101:box1"
          and any(i["key"] == "PODMAN_HOSTS" and i["value"] == "box1:deploy@192.0.2.11" for i in httpx.get(f"{site.url}/api/config/settings", cookies={"homelab_session": site.token}).json()["items"]),
          host_alert[:200])
    # Expected: the refused save (400) and the sample site having no Proxmox (503). Anything else is an error.
    real = [e for e in errors if "status of 503" not in e and "status of 400" not in e]
    check("vm memory host: no console errors", not real, "; ".join(real[:2]))
    ctx.close()


def container_settings_checks(browser, url):
    """#361: Settings has a Container hosts section; Proxmox hosts no longer holds its fields. Desktop and phone widths.
    Sample addresses only (192.0.2.11); a temporary settings folder."""
    site = RealApp(with_settings=True)
    for label, width, height in (("desktop", 1280, 900), ("phone", 390, 844)):
        ctx, page, errors = signed_in_page(site, browser, width, height, theme="dark")
        page.goto(site.url + "#settings")
        settings_page(page, "containers")
        row = page.locator(".cfg-row", has=page.get_by_label("Container hosts", exact=True))
        row.wait_for()
        check(f"container settings ({label}): the Container hosts section has its own field",
              row.get_by_label("Container hosts", exact=True).count() == 1
              and page.locator("#settings-view .block h2, #settings-view .block h3").filter(has_text="Container hosts").count() >= 1,
              row.inner_text()[:200])
        check(f"container settings ({label}): the memory history size cap is in this section",
              page.locator("section.block", has=row).get_by_label("Container memory history size cap (MB)", exact=True).count() == 1,
              "")
        settings_page(page, "proxmox")
        page.get_by_label("Proxmox address", exact=True).wait_for()
        check(f"container settings ({label}): Proxmox hosts has no Container hosts field",
              page.locator('[data-settings-page="proxmox"] .cfg-row', has=page.get_by_label("Container hosts", exact=True)).count() == 0
              and page.locator('[data-settings-page="containers"]').get_by_label("Container hosts", exact=True).count() == 1,
              "")
        check(f"container settings ({label}): no sideways scroll", overflow_of(page) <= 0, str(overflow_of(page)))
        real = [e for e in errors if "status of 503" not in e]
        check(f"container settings ({label}): no console errors", not real, "; ".join(real[:2]))
        ctx.close()


def smarthome_settings_checks(browser, url):
    """#363: Settings has a Smart home section with the Home Assistant connection; Services no longer holds it.
    Desktop and phone widths. Sample address only (192.0.2.20); a temporary settings folder."""
    site = RealApp(with_settings=True)
    for label, width, height in (("desktop", 1280, 900), ("phone", 390, 844)):
        ctx, page, errors = signed_in_page(site, browser, width, height, theme="dark")
        page.goto(site.url + "#settings")
        settings_page(page, "smarthome")
        card = page.locator('[data-settings-page="smarthome"] [data-card="ha"]')
        card.wait_for()
        field = card.get_by_label("Home Assistant address", exact=True)
        check(f"smart home settings ({label}): the Home Assistant address has its own section",
              field.count() == 1, card.inner_text()[:200])
        check(f"smart home settings ({label}): Services no longer holds the Home Assistant card",
              page.locator('[data-settings-page="services"] [data-card="ha"]').count() == 0, "")
        field.fill("http://192.0.2.20:8123")
        card.get_by_role("button", name=re.compile(r"^Save")).click()
        for _ in range(50):
            stored = httpx.get(f"{site.url}/api/config/settings", cookies={"homelab_session": site.token}).json()
            if any(i["key"] == "HA_URL" and i["value"] == "http://192.0.2.20:8123" for i in stored["items"]):
                break
            time.sleep(0.1)
        check(f"smart home settings ({label}): the address is saved",
              any(i["key"] == "HA_URL" and i["value"] == "http://192.0.2.20:8123" for i in stored["items"]), "")
        page.reload()
        settings_page(page, "smarthome")
        check(f"smart home settings ({label}): the saved address is shown back after a reload",
              page.locator('[data-settings-page="smarthome"] [data-card="ha"]').get_by_label("Home Assistant address", exact=True).input_value()
              == "http://192.0.2.20:8123", "")
        check(f"smart home settings ({label}): no sideways scroll", overflow_of(page) <= 0, str(overflow_of(page)))
        real = [e for e in errors if "status of 503" not in e]
        check(f"smart home settings ({label}): no console errors", not real, "; ".join(real[:2]))
        ctx.close()


def internet_settings_checks(browser, url):
    """#167 review: Settings, Services, Internet check addresses: enter, save, shown back after a reload, invalid refused.
    Real server with its settings in a temp folder. Sample addresses only (example.net, 192.0.2.53)."""
    site = RealApp(with_settings=True)
    ctx, page, errors = signed_in_page(site, browser, 1280, 900, theme="dark")
    page.goto(site.url + "#settings")
    settings_page(page, "services")
    card = page.locator('[data-card="internet"]')
    card.wait_for()
    field = card.get_by_label("Internet check addresses", exact=True)
    check("internet settings: the field starts empty, with checks off",
          field.input_value() == "" and "Off" in card.inner_text(), card.inner_text()[:200])
    field.fill("https://example.net")
    card.get_by_role("button", name=re.compile(r"^Save")).click()
    card.locator("[role=alert]").wait_for()
    alert = card.locator("[role=alert]").inner_text()
    stored = httpx.get(f"{site.url}/api/config/settings", cookies={"homelab_session": site.token}).json()
    value = next(i["value"] for i in stored["items"] if i["key"] == "INTERNET_CHECK_TARGETS")
    check("internet settings: an address with http:// is refused, in the card, and nothing is saved",
          "not a host name or address" in alert and value == "", alert[:200])
    field.fill("example.net, 192.0.2.53")
    card.get_by_role("button", name=re.compile(r"^Save")).click()
    value = ""
    for _ in range(50):  # the save is a request: wait for the stored value rather than reading too early
        stored = httpx.get(f"{site.url}/api/config/settings", cookies={"homelab_session": site.token}).json()
        value = next(i["value"] for i in stored["items"] if i["key"] == "INTERNET_CHECK_TARGETS")
        if value:
            break
        time.sleep(0.1)
    check("internet settings: a valid list is saved, normalised", value == "example.net, 192.0.2.53", value)
    page.reload()
    settings_page(page, "services")
    card = page.locator('[data-card="internet"]')
    card.wait_for()
    check("internet settings: the saved addresses are shown back after a reload",
          card.get_by_label("Internet check addresses", exact=True).input_value() == "example.net, 192.0.2.53")
    # The test app has no Proxmox, so its status calls answer 503 (expected, as in the other real-server groups).
    # Exactly one 400 is expected: the refused http:// address.
    unexpected = [e for e in errors if "503" not in e and "status of 400" not in e]
    refused = sum("status of 400" in e for e in errors)
    check("internet settings: no console errors except the expected 503s and the one refused address (400)",
          not unexpected and refused == 1, "; ".join(unexpected[:2])[:200])
    ctx.close()


def home_layout_checks(browser, url):
    """#163: phone order and legend, one-line states, room cards keep their own height, no sideways scroll."""
    home_url = url + "#home"
    items = [
        S._item("lay-up", "Upstairs light", "Hall", "light", "unavailable", ["on", "off"], on=False),
        S._item("lay-down", "Downstairs light", "Hall", "light", "on", ["on", "off"], on=True),
        S._item("lay-hall", "Hall lamp", "Hall", "light", "off", ["on", "off"], on=False),
        S._item("lay-bed", "Bedside lamp", "Bedroom", "light", "off", ["on", "off"], on=False),
    ]
    payload = {**S.SMART_HOME, "rooms": [{"name": "Hall", "temperature": None, "humidity": None},
                                         {"name": "Bedroom", "temperature": None, "humidity": None}],
               "items": items}
    reply = {"configured": True, "home": payload, "error": None}

    ctx, page, errors = new_page(browser, 1100, 900, theme="light")
    install_routes(page, overrides={"/api/smarthome": reply})
    page.goto(home_url)
    page.wait_for_selector('[data-room="Bedroom"]')
    check("layout desktop: no horizontal page overflow", overflow_of(page) <= 0, f"overflow {overflow_of(page)}px")
    info = page.evaluate("""() => {
      const pill = [...document.querySelectorAll('[data-room="Hall"] .ln b')].find(b => b.textContent.includes('Not answering'));
      const hall = document.querySelector('[data-room="Hall"]').getBoundingClientRect();
      const bed = document.querySelector('[data-room="Bedroom"]').getBoundingClientRect();
      return {pillHeight: pill ? pill.getBoundingClientRect().height : -1, hallH: hall.height, bedH: bed.height,
              sameRow: Math.abs(hall.top - bed.top) < 4};
    }""")
    check("layout desktop: the Not answering label stays on one line", 0 < info["pillHeight"] < 26, str(info))
    check("layout desktop: a short room card does not stretch to the tall one beside it",
          info["sameRow"] and info["bedH"] < info["hallH"] - 20, str(info))
    check("layout desktop: the legend is one tap away, not four lines",
          page.evaluate("() => !document.querySelector('.legend-help').open && document.querySelector('.legend-help summary').textContent === 'What do these words mean?'"))
    page.click('.legend-help summary')
    page.wait_for_timeout(100)
    page.evaluate("() => renderSmartHome()")
    page.wait_for_timeout(100)
    check("layout desktop: the legend stays open after the Home tab re-renders",
          page.evaluate("() => document.querySelector('.legend-help').open") is True
          and page.evaluate("() => document.activeElement && document.activeElement.dataset.smKey") == "legend-help")
    ctx.close()

    ctx, page, errors = new_page(browser, 390, 844, theme="dark")
    install_routes(page, overrides={"/api/smarthome": reply})
    page.goto(home_url)
    page.wait_for_selector('[data-room="Bedroom"]')
    check("layout phone: no horizontal page overflow", overflow_of(page) <= 0, f"overflow {overflow_of(page)}px")
    order = page.evaluate("""() => ({
      whole: document.querySelector('.cols > .stack:last-child').getBoundingClientRect().top,
      rooms: document.querySelector('.rooms').getBoundingClientRect().top})""")
    check("layout phone: whole-house cards (with Updates) come before the rooms", order["whole"] < order["rooms"], str(order))
    legend = page.evaluate("""() => {
      const s = document.querySelector('.legend-help summary');
      return {open: document.querySelector('.legend-help').open, h: s.getBoundingClientRect().height};
    }""")
    check("layout phone: the legend is a single closed line", not legend["open"] and 0 < legend["h"] < 40, str(legend))
    check("layout phone: no console errors", not errors, "; ".join(errors)[:200])
    ctx.close()


def linux_trend_checks(browser, url):
    """#161, moved by #217: Physical machine cards have no trend lines; a click opens the 24 h pop-up with CPU and memory charts.
    With no kept readings the pop-up says so. Desktop and phone. Sample data only."""
    now = int(time.time())
    figs = {"cpu_pct": 12.5, "mem_pct": 62.0, "disk_pct": 38, "temp_c": 51.0, "uptime_s": 90061, "failed": 0, "updates": 3,
            "security": 0, "lists_stale": False, "os": "debian 12"}
    machines = [
        {"name": "pi-01", "status": "up", "reasons": [], "figures": figs, "at": now - 60, "stale": False, "error": None},
        {"name": "nas-01", "status": "warning", "reasons": ["disk /srv 94% full"], "figures": figs, "at": now - 60, "stale": False, "error": None},
    ]
    history = {"window_hours": 24, "sample_minutes": 5, "machines": {
        "pi-01": {"cpu": [[now - 3600 * k, 10 + k] for k in (3, 2, 1, 0)], "mem": [[now - 3600 * k, 60 + k] for k in (3, 2, 1, 0)]},
        "nas-01": {"cpu": [[now - 300, 30]], "mem": []},
    }}
    payload = {"machines": machines, "problems": []}
    for name, width, height, theme in (("linux-trends", 1280, 900, "dark"), ("linux-trends-phone", 390, 844, "dark")):
        ctx, page, errors = new_page(browser, width, height, theme=theme)
        install_routes(page, overrides={"/api/linux-machines": payload, "/api/linux-history": history})
        page.goto(url + "#infrastructure")
        page.wait_for_selector("#linux .linux-card")
        check(f"{name}: no inline trend lines on the cards", page.locator("#linux .svc-trend").count() == 0)
        page.click("#linux .linux-card[aria-label='pi-01'] h3")
        page.wait_for_selector("#history-modal:not([hidden])")
        page.wait_for_selector("#history-body .hchart")
        check(f"{name}: a click opens CPU and Memory charts for the last 24 hours",
              page.locator("#history-body .hchart").count() == 2 and "last 24 hours" in page.inner_text("#history-sub")
              and "CPU" in page.inner_text("#history-body") and "Memory" in page.inner_text("#history-body"))
        check(f"{name}: the charts have value and time labels", page.locator("#history-body svg .htick").count() >= 4)
        check(f"{name}: no horizontal page overflow", overflow_of(page) <= 0, f"overflow {overflow_of(page)}px")
        check(f"{name}: the chart stays inside the pop-up", page.evaluate("""() => {
          const m = document.querySelector('#history-modal .modal').getBoundingClientRect();
          return [...document.querySelectorAll('#history-body svg')].every(s => { const r = s.getBoundingClientRect(); return r.left >= m.left - 1 && r.right <= m.right + 1; });
        }"""))
        page.click("#history-close")
        if name == "linux-trends-phone":
            check(f"{name}: no console errors", not errors, "; ".join(errors)[:200])
        ctx.close()

    ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
    install_routes(page, overrides={"/api/linux-machines": payload, "/api/linux-history": {"window_hours": 24, "sample_minutes": 5, "machines": {}}})
    page.goto(url + "#infrastructure")
    page.wait_for_selector("#linux .linux-card")
    page.click("#linux .linux-card[aria-label='nas-01'] h3")
    page.wait_for_selector("#history-modal:not([hidden])")
    page.wait_for_selector("#history-body .hgap")  # wait past the Loading state (#221 review)
    check("linux-trends no history: the pop-up says no data, and draws no line", page.locator("#history-body .hgap").count() == 2
          and page.locator("#history-body polyline").count() == 0)
    check("linux-trends no history: no console errors", not errors, "; ".join(errors)[:200])
    ctx.close()


def memory_gap(page, name):
    """Gap in px between the Memory label and its value on one VM card, and whether they share a line."""
    return page.evaluate("""(name) => {
        const card = [...document.querySelectorAll('#vms-body .card')].find(c => c.textContent.includes(name));
        const stat = [...card.querySelectorAll('.stat')].find(s => s.firstElementChild.textContent === 'Memory');
        const label = stat.firstElementChild.getBoundingClientRect(), value = stat.lastElementChild.getBoundingClientRect();
        return {gap: value.left - label.right, sameLine: Math.abs(value.top - label.top) < 4};
    }""", name)


def job_log_checks(browser, url):
    """#219: a card opens the newest run's log in a centred pop-up. A job without a log says so; a long
    log shows the newest lines; a failed read says why. Secret-looking lines are removed by the server (unit tests).
    Log replies are mocked in the browser; sample names only."""
    def job(name, kind, state, words, source=None, **more):
        return {"name": name, "kind": kind, "source": source, "what": "Sample job.", "runs_on": "services host", "schedule": "Daily 03:50",
                "destination": "NAS backup share", "note": "", "items": [], "state": state, "words": words, "age": None, **more}
    listed = [job("Health checks", "automation", "not_checked", "Not checked"),
              job("Proxy config backup", "backup", "not_checked", "Not checked"),
              job("VM backups", "backup", "failed", "Failed: 1 of 6 VMs", "sample-vm-backups", age=7200, schedule="sun 01:00"),
              job("Photo library backup", "backup", "ok", "OK", age=3600, result="1.2 GB copied"),
              job("Weekly tidy-up", "automation", "ok", "OK: 2 of 2", age=7200),
              job("Sample group", "automation", "not_checked", "Not checked", items=[{"name": n} for n in
                  ("sample-one", "sample-two", "sample-three", "sample-four")])]
    listed = [{**entry, "index": n} for n, entry in enumerate(listed)]  # the list route numbers each job
    short = {"name": "VM backups", "log": ["INFO: starting backup: VM 101 (sample)", "[line removed: it may hold a secret]",
                                            "INFO: 101: OK", "INFO: Backup finished"],
             "truncated": False, "task": {"started": 1798333200, "ended": 1798333500, "status": "OK", "running": False},
             "message": None}
    long_log = {"name": "Photo library backup", "log": [f"INFO: line {n}" for n in range(1, 501)], "truncated": True,
                "task": {"started": 1798333200, "ended": 1798333500, "status": "OK", "running": False}, "message": None}
    nolog = {"name": "Weekly tidy-up", "log": None, "truncated": False, "task": None,
             "message": "This job has not run yet. First run due 27 Dec 2026 01:00 UTC."}
    saved = {"name": "Health checks", "log": ["INFO: saved log line"], "truncated": False, "message": None,
             "task": {"started": None, "ended": None, "status": "OK", "running": False}}  # a saved log with no start time
    def group_item(name, state, status, message, age=None, result=""):
        return {"name": name, "log": None, "truncated": False, "task": None, "message": message,
                "status": status, "state": state, "age": age, "result": result}
    lab_checks = {"name": "Sample group", "log": None, "truncated": False, "task": None, "message": None, "items": [
        group_item("sample-one", "ok", "OK", "The last run finished OK and wrote no output.", age=3600, result="12 of 12 names"),
        group_item("sample-two", "off", "Turned off", "This job is turned off."),
        group_item("sample-three", "not_checked", "Not checked", "This job has not run yet. First run due 27 Dec 2026 01:00 UTC."),
        group_item("sample-four", "not_checked", "Not checked", "The log has not been collected yet.")]}
    replies = {0: saved, 2: short, 3: long_log, 4: nolog, 5: lab_checks}
    for name, width, height, theme in (("job logs", 1280, 900, "dark"), ("job logs phone", 390, 844, "dark"),
                                      ("job logs light", 1280, 900, "light"), ("job logs phone light", 390, 844, "light")):
        ctx, page, errors = new_page(browser, width, height, theme=theme)
        install_routes(page, overrides={"/api/jobs": {"configured": True, "error": None, "jobs": listed}})

        hold = [False]  # while True, the Photo library reply is kept back and sent later (a slow reply)
        held = []

        def answer(route, request):
            index = int(urlparse(request.url).path.split("/")[3])
            if index == 1:  # the Proxy config card: the read fails
                return route.fulfill(status=503, json={"detail": "The backup task list could not be read"})
            if index == 3 and hold[0]:
                held.append(route)
                return None
            return route.fulfill(json=replies[index])
        page.route("**/api/jobs/*/log", answer)
        page.goto(url + "#backups")
        page.wait_for_selector("article.job")
        page.locator(".job", has_text="VM backups").click()
        page.wait_for_selector("#job-log-dialog[open] [data-testid=job-log-text]")
        text = page.locator("[data-testid=job-log-text]").inner_text()
        check(f"{name}: a card opens the newest run's log", "INFO: 101: OK" in text and "Backup finished" in text, text[:120])
        ratio = page.eval_on_selector("[data-testid=job-log-text]", """el => {
            const light = c => { const [r, g, b] = c.match(/[\\d.]+/g).slice(0, 3).map(v => { v /= 255; return v <= .03928 ? v / 12.92 : ((v + .055) / 1.055) ** 2.4; });
                                 return .2126 * r + .7152 * g + .0722 * b; };
            const st = getComputedStyle(el), [hi, lo] = [light(st.color), light(st.backgroundColor)].sort((a, b) => b - a);
            return (hi + .05) / (lo + .05); }""")
        check(f"{name}: the log text is readable against its box", ratio >= 4.5, f"contrast {ratio:.1f}")
        check(f"{name}: a line that may hold a secret is shown as a removed line", "[line removed: it may hold a secret]" in text)
        box = page.locator("#job-log-dialog").bounding_box()
        centre_x = box["x"] + box["width"] / 2
        centre_y = box["y"] + box["height"] / 2
        vw, vh = page.viewport_size["width"], page.viewport_size["height"]
        check(f"{name}: the pop-up is centred on the screen", abs(centre_x - vw / 2) < 40 and abs(centre_y - vh / 2) < 60,
              f"centre {centre_x:.0f},{centre_y:.0f} in {vw}x{vh}")
        page.keyboard.press("Escape")
        page.locator(".job", has_text="Weekly tidy-up").click()
        page.wait_for_selector("[data-testid=job-log-missing]")
        check(f"{name}: a job without a log says so, and shows no log box",
              "has not run yet. First run due 27 Dec 2026 01:00 UTC" in page.locator("[data-testid=job-log-missing]").inner_text()
              and page.locator("[data-testid=job-log-text]").count() == 0)
        page.keyboard.press("Escape")
        # The whole card is the control: labelled, focusable, Enter and Space open it, and it holds no button.
        card = page.locator(".job", has_text="Weekly tidy-up")
        check(f"{name}: each card is a button named by its text, with no View log button inside",
              card.get_attribute("role") == "button" and card.get_attribute("aria-label") is None
              and "Weekly tidy-up" in card.inner_text() and card.locator("button").count() == 0
              and page.locator("button", has_text="View log").count() == 0)
        card.focus()
        page.keyboard.press("Enter")
        page.wait_for_selector("[data-testid=job-log-missing]")
        page.keyboard.press("Escape")
        page.locator(".job", has_text="Weekly tidy-up").focus()
        page.keyboard.press(" ")
        page.wait_for_selector("[data-testid=job-log-missing]")
        page.keyboard.press("Escape")
        check(f"{name}: Enter and Space open the log from the keyboard", True)
        page.locator(".job", has_text="Health checks").click()
        page.wait_for_selector("[data-testid=job-log-text]")
        saved_text = page.locator("#job-log-dialog").inner_text()
        check(f"{name}: a saved log with no start time shows its lines and no made-up date",
              "INFO: saved log line" in saved_text and "1970" not in saved_text and "Started" not in saved_text, saved_text[:120])
        page.keyboard.press("Escape")
        page.locator(".job", has_text="Sample group").click()
        page.wait_for_selector("[data-testid=job-log-missing]")
        reasons = " | ".join(page.locator("[data-testid=job-log-missing]").all_inner_texts())
        check(f"{name}: a group pop-up says why each item has no log",
              all(words in reasons for words in ("wrote no output", "This job is turned off", "First run due 27 Dec 2026 01:00 UTC",
                                                  "has not been collected yet")),
              reasons[:200])
        box = page.locator("#job-log-dialog").bounding_box()
        check(f"{name}: the group pop-up fits the screen width without sideways scrolling",
              box["x"] >= 0 and box["x"] + box["width"] <= page.viewport_size["width"] + 1, f"x {box['x']:.0f} width {box['width']:.0f}")
        page.keyboard.press("Escape")
        page.locator(".job", has_text="Photo library backup").click()
        page.wait_for_selector("[data-testid=job-log-text]")
        log_box = page.locator("[data-testid=job-log-text]")
        scrolls = log_box.evaluate("el => el.scrollHeight > el.clientHeight && el.scrollTop > 0")
        check(f"{name}: a long log opens at its end, scrolls, and says older lines are left out",
              scrolls and "Older lines are left out" in page.locator("#job-log-dialog").inner_text(),
              f"scrolled {scrolls}")
        page.keyboard.press("Escape")
        page.locator(".job", has_text="Proxy config").click()
        page.wait_for_selector("#job-log-dialog[open] [role=alert]")
        check(f"{name}: a failed read shows its reason", "could not be read" in page.locator("#job-log-dialog[open] [role=alert]").inner_text())
        page.keyboard.press("Escape")
        # A drag that selects card text must not open the pop-up.
        card = page.locator(".job", has_text="Photo library backup")
        start, end = card.locator("h3").bounding_box(), card.locator("dl").bounding_box()
        page.mouse.move(start["x"] + 2, start["y"] + start["height"] / 2)
        page.mouse.down()
        page.mouse.move(end["x"] + end["width"] - 4, end["y"] + end["height"] - 4, steps=8)
        page.mouse.up()
        selected = page.evaluate("String(window.getSelection())")
        opened = page.locator("#job-log-dialog[open]").count()
        page.evaluate("window.getSelection().removeAllRanges()")
        check(f"{name}: selecting card text does not open the log", len(selected) > 0 and opened == 0,
              f"selected {len(selected)} characters, dialog open {opened}")
        # A slow reply for an earlier pop-up must not replace the one that is open now.
        page.keyboard.press("Escape")
        hold[0] = True
        page.locator(".job", has_text="Photo library backup").click()
        page.wait_for_timeout(300)
        page.keyboard.press("Escape")
        hold[0] = False
        page.locator(".job", has_text="VM backups").click()
        page.wait_for_selector("#job-log-dialog[open] [data-testid=job-log-text]")
        if held:
            held[0].fulfill(json=long_log)
        page.wait_for_timeout(500)
        late = page.locator("[data-testid=job-log-text]").inner_text()
        check(f"{name}: a late reply does not fill the pop-up that is open now",
              len(held) == 1 and "INFO: 101: OK" in late and "line 500" not in late, f"held {len(held)}; {late[:80]}")
        real = [e for e in errors if "status of 503" not in e]
        check(f"{name}: no console errors besides the mocked 503", not real, "; ".join(real[:2]))
        ctx.close()


def backup_checks(browser, url):
    """Issue #18: backup age in words and colour; what cannot be read is never green."""
    def colour(page, name):
        line = page.locator("#vms-body .card", has_text=name).locator(".backup")
        return line.inner_text(), line.evaluate("e => getComputedStyle(e).color")

    for theme in ("dark", "light"):
        ctx, page, errors = new_page(browser, 1280, 900, theme=theme)
        rows = [{**b, **extra} for b, extra in zip(S.BACKUPS["items"], (
            {"state": "bad", "age": 9 * 86400}, {}, {"running": True}, {"state": "none", "age": None, "failed_age": 3000}))]
        install_routes(page, overrides={"/api/backups": {"items": rows}})
        page.goto(url)
        page.wait_for_selector(".backup.ok", state="attached")
        looks = {n: colour(page, f"vm_example_{n}") for n in "abcd"}
        check(f"backups {theme}: age in words", [looks[n][0] for n in "abcd"] == ["Backup 9 days old", "Backup 14 h old", "Backup 3 days old", "No backup found"], str(looks))
        check(f"backups {theme}: green, amber and red differ, no backup is red", len({looks[n][1] for n in "abc"}) == 3 and looks["d"][1] == looks["a"][1], str(looks))
        card = page.locator("#vms-body .card", has_text="vm_example_c").inner_text()
        check(f"backups {theme}: failed try and running backup are said", "Last try failed" in card and "A backup is running now" in card, card)
        attention = box_items(page)
        check(f"backups {theme}: summary lists old, missing and failed", all(x in attention for x in (
            "vm_example_a last backed up 9 days ago", "vm_example_c last backed up 3 days ago", "vm_example_c last backup try failed", "vm_example_d has no backup")) and "vm_example_b last" not in attention, attention)
        good = looks["b"][1]
        # The next read fails: the old answer must not stay green.
        install_routes(page, overrides={"/api/backups": (403, "Proxmox accepted the token, but it lacks a permission")})
        page.evaluate("refresh('backups')")
        page.wait_for_selector(".backup.u", state="attached")
        open_folded(page, "vms")  # the backup badges sit on the VM cards, which start folded
        after = [colour(page, f"vm_example_{n}") for n in "abcd"]
        check(f"backups {theme}: refused access is unknown and not green", all(w == "Backup state unknown" and c != good for w, c in after), str(after))
        check(f"backups {theme}: summary says backups are not refreshing", "Backups not refreshing" in box_items(page))
        check(f"backups {theme}: only the expected console message", all("403" in e for e in errors), "; ".join(errors)[:200])
        ctx.close()

    ctx, page, errors = new_page(browser, 360, 780, theme="dark")
    install_routes(page, overrides={"/api/vms": [{**S.VMS[1], "mem": 1}], "/api/backups": {"items": [{"vmid": 110, "state": "unknown", "age": 300000, "failed_age": None, "running": False}]}})
    page.goto(url)
    page.wait_for_selector(".backup.u", state="attached")  # badges sit in the folded VM list
    check("backups phone: unreadable log is unknown and in the summary", "vm_example_b backup state unknown" in box_items(page))
    check("backups phone: no sideways scroll", overflow_of(page) <= 0, str(overflow_of(page)))
    ctx.close()

    # Issue #312: a VM with a warned or unknown backup must not show "All good" in the VM heading.
    ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
    install_routes(page, overrides={"/api/backups": {"items": [{"vmid": 110, "state": "unknown", "age": 300000, "failed_age": None, "running": False}]}})
    page.goto(url)
    page.wait_for_selector(".backup.u", state="attached")
    head = page.locator("#vms .head").inner_text()
    check("vms heading: a VM backup that needs attention is not 'All good'", "All good" not in head and "need" in head, head.replace("\n", " | ")[:200])
    ctx.close()


def certificate_checks(browser, url):
    """Issue #24: days left in words and colour, self-signed as information, a change pointed out."""
    rows = [
        S.cert("Old", "192.0.2.2:443", "bad", "known", -3, "Example Public CA"),
        S.cert("Soon", "192.0.2.3:443", "bad", "self", 0),
        S.cert("Amber", "192.0.2.4:443", "warn", "known", 1, "Example Public CA"),
        S.cert("Fine", "192.0.2.5:443", "ok", "self", 400, changed_at=S._NOW - 3600),
        S.cert("Odd", "192.0.2.6:443", "ok", "private", 400, "<b>Example</b>", name_ok=False),
        S.cert("Early", "192.0.2.7:443", "bad", "self", 400, early=True),
        S.cert("Silent", "192.0.2.8:443", "unknown", None, None, name_ok=None, problem="No answer on the last check"),
        S.cert("New", "192.0.2.9:443", "pending", None, None, name_ok=None),
    ]
    for theme, width in (("dark", 1280), ("light", 1280), ("dark", 360)):
        label = f"certificates {theme} {width}"
        ctx, page, errors = new_page(browser, width, 900, theme=theme)
        install_routes(page, overrides={"/api/certificates": {"items": rows}})
        page.goto(url)
        page.wait_for_selector(".cert")
        words = page.locator(".cert").all_inner_texts()
        check(f"{label}: days in words", words == ["Expired", "Ends within a day", "1 day left", "400 days left", "400 days left", "Not valid yet", "Could not read it", "Not checked yet"], str(words))
        colours = page.locator(".cert").evaluate_all("list => list.map(e => getComputedStyle(e).color)")
        check(f"{label}: red, amber, green, and grey when unknown", len({colours[0], colours[2], colours[3], colours[6]}) == 4
              and colours[0] == colours[1] == colours[5] and colours[6] == colours[7], str(colours))
        text = page.inner_text("#certs-body")
        check(f"{label}: self-signed is expected, a change and a wrong name are said", all(x in text for x in (
            "Self-signed, so your browser will warn you. That is expected.", "Changed around", "is not in the certificate", "(<b>Example</b>)", "No answer on the last check")), text[:300])
        check(f"{label}: an end date is not presented as trust", "does not mean the page can be trusted" in page.inner_text("#certificates"))
        attention = box_items(page)
        check(f"{label}: summary lists ended, ending and changed only", all(x in attention for x in (
            "Old certificate: expired", "Soon certificate: ends within a day", "Amber certificate: 1 day left", "Early certificate: not valid yet", "Fine certificate changed"))
            and not any(x in attention for x in ("Odd", "Silent", "New ")), attention)
        check(f"{label}: no sideways scroll", overflow_of(page) <= 0, str(overflow_of(page)))
        install_routes(page, overrides={"/api/certificates": (500, "broken")})
        page.evaluate("refreshAll()")
        page.wait_for_selector("#certs-notice .notice")
        after = set(page.locator(".cert").evaluate_all("list => list.map(e => getComputedStyle(e).color)"))
        check(f"{label}: old data loses its colour and is called old", after == {colours[6]} and "Certificates not refreshing" in box_items(page), str(after))
        check(f"{label}: only the expected console message", all("500" in e for e in errors), "; ".join(errors)[:200])
        install_routes(page, overrides={"/api/certificates": {"items": []}})
        page.evaluate("refreshAll()")
        page.wait_for_selector("#certificates", state="hidden")
        check(f"{label}: hidden when there is nothing to show", page.locator("#jump-certs").is_hidden())
        ctx.close()


LOCAL_CA_PEM = """-----BEGIN CERTIFICATE-----
MIIBujCCAV+gAwIBAgIUb8/NZPdfK71PE3fz2nmt+I3mcFQwCgYIKoZIzj0EAwIw
KjEXMBUGA1UEAwwOU2FtcGxlIEhvbWUgQ0ExDzANBgNVBAoMBlNhbXBsZTAeFw0y
NjEyMzAwODU5MDRaFw0zNjEyMjcwODU5MDRaMCoxFzAVBgNVBAMMDlNhbXBsZSBI
b21lIENBMQ8wDQYDVQQKDAZTYW1wbGUwWTATBgcqhkjOPQIBBggqhkjOPQMBBwNC
AAQ9Fh5isHfLMjn1iWrPLU7spb8BUJcj7MBLWmzWpGWh1KJ3APH23BZRXs8ayfdJ
rWMxIhfexKq0iNI1tDSPSQHWo2MwYTAdBgNVHQ4EFgQUghfhU6DqSo8HVSatImom
mWGXDtAwHwYDVR0jBBgwFoAUghfhU6DqSo8HVSatImommWGXDtAwDwYDVR0TAQH/
BAUwAwEB/zAOBgNVHQ8BAf8EBAMCAQYwCgYIKoZIzj0EAwIDSQAwRgIhAJEwX0Fs
CZY2SgVpKJMskA7Em5jIEu0u0+Up9zRbg7onAiEAliizlGGLgMx0RDscS2ZXJh30
l+ruevSTHJ6AqsliKGs=
-----END CERTIFICATE-----
"""
LOCAL_CA_KEY = "-----BEGIN PRIVATE KEY-----\nMIIBVAIBADANBgkqhkiG9w0BAQEFAASCAT4w\n-----END PRIVATE KEY-----\n"


def local_ca_checks(browser, url):
    """Issue #370: an admin pastes or chooses the public root certificate in Settings; Certificates offers it as a .crt.
    Real sample server, a temporary settings folder, a generated sample certificate (Sample Home CA). Desktop and phone widths."""
    for label, width in (("desktop", 1280), ("phone", 390)):
        site = RealApp(with_settings=True)
        ctx, page, errors = signed_in_page(site, browser, width, 900, theme="dark")
        page.goto(site.url + "#infrastructure")
        page.wait_for_selector("#certificates", state="attached")
        check(f"local CA {label}: nothing is shown when no certificate is set", page.get_attribute("#certificates", "hidden") is not None and page.get_attribute("#jump-certs", "hidden") is not None, "")
        page.goto(site.url + "#settings")
        settings_page(page, "access")
        text_box = page.get_by_label("Certificate text (PEM)", exact=True)
        text_box.wait_for()
        check(f"local CA {label}: the Settings block says it is not set yet", "Not set." in page.locator("[data-card='local-ca-settings']").inner_text(), "")
        text_box.fill(LOCAL_CA_KEY)
        page.get_by_role("button", name="Save certificate").click()
        page.wait_for_function("document.querySelector('#local-ca-alert').textContent.length > 0")
        alert = page.locator("#local-ca-alert").inner_text()
        check(f"local CA {label}: a private key is refused in the field, and nothing is saved",
              "private key" in alert and not (site.file.parent / "local-ca.pem").exists(), alert[:160])
        # Choose the file instead of pasting: the text fills the box, then it is saved.
        page.locator("#local-ca-file").set_input_files({"name": "local-ca.pem", "mimeType": "application/x-x509-ca-cert", "buffer": LOCAL_CA_PEM.encode()})
        page.wait_for_function("document.querySelector('textarea#local-ca-text').value.includes('BEGIN CERTIFICATE')")
        page.get_by_role("button", name="Save certificate").click()
        page.wait_for_function("document.querySelector('#toast').textContent.includes('Certificate saved')")
        page.wait_for_function("document.querySelector('#local-ca-current') && document.querySelector('#local-ca-current').textContent.includes('Sample Home CA')")
        check(f"local CA {label}: the saved certificate shows in Settings with its fingerprint",
              "Sample Home CA" in page.locator("#local-ca-current").inner_text() and "fingerprint" in page.locator("#local-ca-current").inner_text(),
              page.locator("#local-ca-current").inner_text()[:200])
        page.goto(site.url + "#infrastructure")
        block = page.locator("section.local-ca")
        block.wait_for()
        text = block.inner_text()
        check(f"local CA {label}: Certificates shows the name, expiry, fingerprint and install steps",
              all(x in text for x in ("Local certificate authority", "Sample Home CA", "SHA-256 fingerprint", "iPhone and iPad", "Android", "Windows", "Linux", "Certificate Trust Settings")), text[:300])
        check(f"local CA {label}: the download is a .crt link", block.get_by_role("link", name="Download certificate (.crt)").get_attribute("href") == "/api/local-ca/download"
              and block.get_by_role("link", name="Download certificate (.crt)").get_attribute("download") is not None, "")
        got = page.evaluate("fetch('/api/local-ca/download').then(r => r.arrayBuffer().then(b => [r.status, r.headers.get('content-disposition'), new Uint8Array(b)[0], b.byteLength]))")
        check(f"local CA {label}: the download is DER, named local-ca.crt", got[0] == 200 and "local-ca.crt" in (got[1] or "") and got[2] == 0x30, str(got))
        check(f"local CA {label}: no sideways scroll", overflow_of(page) <= 0, str(overflow_of(page)))
        block.screenshot(path=str(SHOTS / f"local-ca-{label}.png"))
        real = [e for e in errors if "status of 503" not in e and "status of 400" not in e]
        check(f"local CA {label}: no console errors except the refused key (400)", not real, "; ".join(real[:2]))
        ctx.close()


def cert_detail_checks(browser, url):
    """Issue #319: a click or Enter on a certificate row opens its details; the downloads give the PEM the daily check read."""
    details = {"subject": "CN=photos.example.com", "issuer": "CN=Example Public CA", "names": ["photos.example.com", "www.photos.example.com"],
               "key": "RSA 2048 bits", "fingerprint": "AB:CD:EF:01", "not_before": S._NOW - 90 * S._DAY, "chain_count": 2}
    rows = [{**S.cert("Photos", "photos.example.com:443", "warn", "known", 21, "Example Public CA"), "details": details, "downloads": True},
            S.cert("New", "192.0.2.9:443", "pending", None, None, name_ok=None)]
    pem = "-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----\n"
    for theme, width in (("dark", 1280), ("light", 390)):
        label = f"cert details {theme} {width}"
        ctx, page, errors = new_page(browser, width, 900, theme=theme)
        install_routes(page, overrides={"/api/certificates": {"items": rows}})
        asked = []

        def serve_pem(route):
            asked.append(route.request.url)
            route.fulfill(status=200, content_type="application/x-pem-file", body=pem,
                          headers={"Content-Disposition": 'attachment; filename="certificate-photos-example-com-443-with-chain.pem"'})
        page.route("**/api/certificates/download**", serve_pem)
        page.goto(url)
        page.wait_for_selector("tr[aria-label='Open details for Photos']")
        page.click("tr[aria-label='Open details for Photos']")
        page.wait_for_selector("#cert-drawer:not([hidden])")
        text = page.inner_text("#cert-drawer")
        check(f"{label}: the panel shows covers, issuer, subject, dates, fingerprint, key and chain",
              all(x in text for x in ("photos.example.com, www.photos.example.com", "CN=Example Public CA", "CN=photos.example.com",
                                      "Valid from", "Valid to", "21 days left", "AB:CD:EF:01", "RSA 2048 bits", "2 certificates")), text[:400])
        check(f"{label}: says no private key is read, stored or offered", "No private key is read, stored or offered." in text)
        check(f"{label}: two download links", page.locator("#cert-drawer a").count() == 2)
        check(f"{label}: the close button takes focus", page.evaluate("document.activeElement.getAttribute('aria-label')") == "Close certificate details")
        check(f"{label}: no sideways scroll", overflow_of(page) <= 0, str(overflow_of(page)))
        page.locator("#cert-drawer").screenshot(path=str(SHOTS / f"cert-details-{theme}-{width}.png"))
        link = page.evaluate("(() => { const a = document.querySelector(\"#cert-drawer a[href*='chain=1']\"); return a ? [a.getAttribute('href'), a.hasAttribute('download'), a.textContent] : null })()")
        check(f"{label}: the chain download link names the listed page and has the download attribute",
              link is not None and link[1] and "address=photos.example.com%3A443&chain=1" in link[0] and link[2] == "Download PEM with chain", str(link))
        # The link itself is a plain download; the page's own request is read here, because the test server has no API.
        got = page.evaluate("fetch(document.querySelector(\"#cert-drawer a[href*='chain=1']\").href).then(r => r.text().then(t => [r.status, r.headers.get('content-disposition'), t]))")
        check(f"{label}: the download is the PEM with chain for the listed page", "address=photos.example.com%3A443&chain=1" in asked[-1] and got[2] == pem and got[0] == 200, str(asked[-1:]))
        check(f"{label}: the file is named as the server sends it", "certificate-photos-example-com-443-with-chain.pem" in (got[1] or ""), str(got[1]))
        page.keyboard.press("Escape")
        page.wait_for_selector("#cert-drawer", state="hidden")
        check(f"{label}: Escape closes it", page.locator("#cert-drawer").is_hidden())
        page.focus("tr[aria-label='Open details for Photos']")
        page.keyboard.press("Enter")
        page.wait_for_selector("#cert-drawer:not([hidden])")
        check(f"{label}: Enter opens it", page.locator("#cert-drawer h2").inner_text() == "Photos")
        page.click("#cert-drawer button:has-text('Close')")
        page.wait_for_selector("#cert-drawer", state="hidden")
        page.click("tr[aria-label='Open details for New']")
        page.wait_for_selector("#cert-drawer:not([hidden])")
        text = page.inner_text("#cert-drawer")
        check(f"{label}: a page not checked yet has no downloads", page.locator("#cert-drawer a").count() == 0 and "Not checked yet" in text and "nothing to download" in text, text[:200])
        check(f"{label}: only the expected console message", not errors, "; ".join(errors)[:200])
        ctx.close()


def chart_readout_checks(browser, url):
    """Issue #320: hover (mouse) or tap (touch) reads the nearest reading under the chart; the arrow keys, Home and End
    when the chart is focused; a gap says there is no reading and marks nothing; the peak is named where its dashed
    line is; the service trend lines read the same way. Sample data only."""
    def frac(i):  # where reading i of the 288 sits across the chart, as a share of its width (plot runs from x 46 to 590 of 600)
        return (46 + i / 287 * 544) / 600

    def mark(page, fraction):
        box = page.locator("#history-body .hchart svg").first.bounding_box()
        return box["x"] + box["width"] * fraction, box["y"] + box["height"] * 0.5

    def readout(page):
        return page.locator("#history-body .hchart .hread").first.inner_text()

    def shown_marks(page):
        return page.evaluate("[...document.querySelectorAll('#history-body .hchart')[0].querySelectorAll('.hmark')].filter(e => e.getAttribute('visibility') === 'visible').length")

    def open_history(page):
        install_routes(page)
        page.goto(url + "#infrastructure")
        wait_containers(page)
        page.locator("#ct-body tr.clickable").first.locator("td.name-cell").click()
        page.wait_for_selector("#history-modal:not([hidden]) .hchart")

    # Desktop: hover, gap, leave, keys
    ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
    open_history(page)
    hint = "Hover or tap the chart to read a value"
    check("readout desktop: the hint is there before any hover", hint in readout(page))
    page.mouse.move(*mark(page, frac(200)))
    text = readout(page)
    check("readout desktop: hover names the time in UTC, the value and the unit", "UTC" in text and "% of a core" in text, text)
    check("readout desktop: the peak is named where the dashed peak line is", ", peak " in text, text)
    check("readout desktop: the marker and the peak dot show on hover", shown_marks(page) == 2, str(shown_marks(page)))
    page.mouse.move(*mark(page, frac(115)))
    text = readout(page)
    check("readout desktop: a gap says there is no reading and shows no value", "no reading at this time" in text and "% of a core" not in text, text)
    check("readout desktop: no marker in a gap", shown_marks(page) == 0, str(shown_marks(page)))
    page.mouse.move(2, 2)
    check("readout desktop: leaving the chart puts the hint back", hint in readout(page), readout(page))
    page.focus("#history-body .hchart svg")
    page.keyboard.press("ArrowRight")
    first = readout(page)  # the sample's first reading is 12 % (the 12 + i % 7 pattern at i = 0)
    check("readout keys: the first arrow press reads the first reading", "12 % of a core" in first, first)
    page.keyboard.press("End")
    last = readout(page)
    check("readout keys: End reads the last reading, a later time", "12 % of a core" in last and last != first, last)
    page.keyboard.press("Home")
    check("readout keys: Home reads the first reading again", readout(page) == first, readout(page))
    page.keyboard.press("ArrowLeft")
    check("readout keys: Left at the first reading stays on it", readout(page) == first, readout(page))
    page.keyboard.press("ArrowRight")
    check("readout keys: Right moves to the next reading", readout(page) != first and "% of a core" in readout(page), readout(page))
    check("readout desktop: no sideways scroll", overflow_of(page) <= 0, str(overflow_of(page)))
    check("readout desktop: only the expected console message", not errors, "; ".join(errors)[:200])
    ctx.close()

    # Phone: a tap reads the nearest reading
    ctx, page, errors = new_page(browser, 390, 900, theme="light", touch=True)
    open_history(page)
    x, y = mark(page, frac(200))
    page.touchscreen.tap(x, y)
    text = readout(page)
    check("readout phone: a tap reads the nearest reading with its time and value", "UTC" in text and "% of a core" in text, text)
    check("readout phone: no sideways scroll", overflow_of(page) <= 0, str(overflow_of(page)))
    check("readout phone: only the expected console message", not errors, "; ".join(errors)[:200])
    ctx.close()

    # Service card trend lines (#144): the same readout
    now = int(time.time())
    speed = {"configured": True, "url": "https://192.0.2.70", "plan": {"down_mbps": 100, "up_mbps": None},
             "row": {"ok": True, "stale": False, "error": None, "state": "ok", "download_mbps": 32.75, "upload_mbps": 105.39,
                     "ping_ms": 29, "ran_at": "2026-12-23 10:00", "status": "completed", "old": False, "at": now}}
    kept = {"keep_days": 30, "sample_minutes": 5, "series": {
        "speed_down_mbps": {"label": "Download speed tests", "points": [[now - 86400, 180], [now - 43200, 240], [now - 3600, 32.75]]}}}
    ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
    install_routes(page, overrides={"/api/speedtest-tracker": speed, "/api/service-history": kept})
    page.goto(url + "#services")
    page.wait_for_selector("#speedtracker .svc-trend svg")
    box = page.locator("#speedtracker .svc-trend svg").bounding_box()
    page.mouse.move(box["x"] + box["width"] * 0.5, box["y"] + box["height"] * 0.5)
    text = page.locator("#speedtracker .hread").inner_text()
    check("readout trend: hover reads a saved reading with its time", "UTC" in text and "no reading" not in text, text)
    page.focus("#speedtracker .svc-trend svg")
    page.keyboard.press("End")
    check("readout trend: End reads the newest saved reading", "32.75" in page.locator("#speedtracker .hread").inner_text(), page.locator("#speedtracker .hread").inner_text())
    check("readout trend: only the expected console message", not errors, "; ".join(errors)[:200])
    ctx.close()


def section_age_checks(browser, url):
    """Issue #28: each section has its own age and refresh button. The page's clock is set by the test."""
    ages = lambda page: {i: page.inner_text(f"#{i}-age") for i in ("overview", "disks", "storage", "certificates", "vms", "containers")}

    def about(text, seconds):
        """The test's own work also takes a moment, so a few seconds more are fine."""
        found = re.fullmatch(r"updated (\d+) s ago", text)
        # Reads now begin once /api/session answers, a fraction of a second after the page loads, so the whole-second age can read one less.
        return bool(found) and seconds - 1 <= int(found[1]) <= seconds + 4

    def start(clock="2026-01-02T03:04:05Z", held=(), **kw):
        """held: paths that get no answer until the test lets them go."""
        ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
        page.clock.install(time=clock)
        install_routes(page, **kw)
        seen, waiting, hold = [], [], set(held)

        def watch(route, request):
            path = urlparse(request.url).path
            seen.append(path)
            waiting.append(route) if path in hold else route.fallback()
        page.route("**/api/**", watch)
        page.goto(url)
        page.wait_for_selector("#ct-body tbody tr:not(.group-row)" if "/api/containers" not in hold else ".backup.ok", state="attached")
        page.wait_for_function("Object.keys(inFlight).length === " + str(len(hold)))
        return ctx, page, seen, waiting, hold

    # Counting, one section at a time, repeated presses.
    ctx, page, seen, waiting, hold = start()
    page.evaluate("refreshAll = () => Promise.resolve()")  # only the buttons read from here on
    page.clock.run_for(20000)
    got = ages(page)
    check("ages: every section counts up", all(about(got[i], 20) for i in got if i != "certificates"), str(got))
    check("ages: certificates count from the server's daily check", got["certificates"] == "checked 5 h ago", got["certificates"])
    check("ages: the counter is not read out", page.evaluate("[...document.querySelectorAll('.age')].every(e => !e.closest('[aria-live],[role=status],[role=alert]'))"))
    seen.clear(); hold.add("/api/disks")
    button = page.get_by_role("button", name="Refresh Physical disks")
    for _ in range(3):
        button.click()
    check("refresh one: three presses send one request and nothing else reloads", seen == ["/api/disks"], str(seen))
    check("refresh one: shown as busy and still focusable", button.get_attribute("aria-busy") == "true" and button.is_enabled())
    page.clock.run_for(5000)
    hold.clear(); waiting.pop().fallback()
    page.wait_for_function("!document.querySelector('.refresh-one[aria-busy]')")
    got = ages(page)
    check("refresh one: age counts from when the read began", about(got["disks"], 5) and about(got["storage"], 25), str(got))
    ctx.close()

    # One slow source: the others keep going, it becomes old, then fails, then recovers.
    ctx, page, seen, waiting, hold = start()
    hold.add("/api/storage"); seen.clear()
    for _ in range(4):
        page.clock.run_for(10000)
        page.wait_for_function("Object.keys(inFlight).join() === 'storage' || !!store.storage.error")
    page.clock.run_for(5000)
    page.wait_for_function("!!store.storage.error")
    got = ages(page)
    check("slow source: only that section is old", got["storage"].endswith("· old") and not any("old" in got[i] for i in got if i != "storage"), str(got))
    check("slow source: amber", page.locator("#storage-age.late").count() == 1 and page.locator(".age.late").count() == 1)
    check("slow source: the others were read each time", seen.count("/api/disks") == 4, str(seen.count("/api/disks")))
    check("slow source: given up after 30 s, with a reason", "took too long" in page.inner_text("#storage-notice") and "Storage not refreshing" in box_items(page))
    check("slow source: the status says partly old", "Partly old" in page.inner_text("#status-text"), page.inner_text("#status-text"))
    hold.clear()
    page.clock.run_for(11000)
    page.wait_for_function("!isOld('storage')")
    check("slow source: recovers", page.locator(".age.late").count() == 0 and page.locator("#storage-notice .notice").count() == 0)
    ctx.close()

    # Never answered at all: no false "All clear", and the rest is drawn.
    ctx, page, seen, waiting, hold = start(held=["/api/containers"], overrides={
        "/api/host": {**S.HOST, "mem_used": 1}, "/api/backups": {"items": [{"vmid": v["vmid"], "state": "ok", "age": 50000, "failed_age": None, "running": False} for v in S.VMS]},
        "/api/certificates": {"items": []}, "/api/storage": {"items": []}, "/api/vms": [{**v, "mem": 1} for v in S.VMS]})
    check("first load: the rest is drawn while one is slow", page.locator("#disks-body tbody tr").count() > 0)
    check("first load: not called all clear yet", "All clear" not in page.inner_text("#attention-block"), page.inner_text("#attention-block"))
    ctx.close()

    # A failed refresh keeps the time of the last good read.
    ctx, page, seen, waiting, hold = start()
    install_routes(page, overrides={"/api/disks": (502, "Proxmox did not answer")})
    for _ in range(4):
        page.clock.run_for(10000)
        page.wait_for_function("!Object.keys(inFlight).length")
    got = ages(page)
    check("failed refresh: the age keeps counting and turns old", got["disks"].endswith(" · old") and about(got["disks"][:-6], 40) and "old" not in got["vms"], str(got))
    check("failed refresh: the message is still there", "Proxmox did not answer" in page.inner_text("#disks-notice"))
    ctx.close()

    # Sleep: requests on their way are lost, three hours pass at once.
    ctx, page, seen, waiting, hold = start()
    hold.update({"/api/vms", "/api/disks", "/api/storage", "/api/host", "/api/containers"})
    page.clock.run_for(10000)
    seen.clear()
    page.clock.pause_at("2026-01-02T06:10:00Z")
    got = ages(page)
    check("sleep: the right age at once, called old", all(got[i] == "updated 3 h ago · old" for i in got if i != "certificates"), str(got))
    check("sleep: overview cards are marked old", page.locator("#kpis-body .old-badge").count() == 5, str(page.locator("#kpis-body .old-badge").count()))
    hold.clear()
    page.clock.resume()
    page.clock.run_for(11000)
    page.wait_for_function("!document.querySelector('.age.late')")
    check("sleep: lost requests do not block a new read", "/api/vms" in seen and page.locator("#kpis-body .old-badge").count() == 0)
    # The timer that ends a read can sleep too. A read that began hours ago is replaced.
    hold.add("/api/disks"); seen.clear()
    page.evaluate("void refresh('disks'); inFlight.disks.start -= 3 * 3600e3")
    hold.clear()
    page.evaluate("refresh('disks')")
    check("sleep: a read from before the sleep is replaced", seen.count("/api/disks") == 2 and page.evaluate("!inFlight.disks && !store.disks.error"), str(seen))
    ctx.close()

    # A clock that is years wrong.
    for name, clock in (("behind", "2009-01-01T00:00:00Z"), ("ahead", "2041-01-01T00:00:00Z")):
        ctx, page, seen, waiting, hold = start(clock=clock)
        page.evaluate("refreshAll = () => Promise.resolve()")
        page.clock.run_for(10000)
        got = ages(page)
        check(f"wrong clock, {name}: ages are right", about(got["vms"], 10) and got["certificates"] == "checked 5 h ago" and page.locator(".age.late").count() == 0, str(got))
        ctx.close()

    # Phone
    ctx, page, errors = new_page(browser, 360, 780, theme="light")
    install_routes(page)
    page.goto(url)
    wait_containers(page)
    check("ages phone: no sideways scroll", overflow_of(page) <= 0, str(overflow_of(page)))
    ctx.close()


def select_checks(browser):
    """A drop-down has to be readable when the theme picked on the page is not the one of the device."""
    site = RealApp()
    for theme, device in (("dark", "light"), ("light", "dark"), ("dark", "dark"), ("light", "light")):
        ctx, page, errors = signed_in_page(site, browser, 1280, 900, theme=theme)
        page.emulate_media(color_scheme=device)
        page.goto(site.url + "#settings")
        settings_page(page, "proxmox")
        page.wait_for_selector("#settings-view select:visible")
        worst = page.evaluate(r"""() => {
          const light = (c) => { const [r, g, b] = c.match(/[\d.]+/g).slice(0, 3).map(v => { v /= 255; return v <= .03928 ? v / 12.92 : ((v + .055) / 1.055) ** 2.4; }); return .2126 * r + .7152 * g + .0722 * b; };
          return Math.min(...[...document.querySelectorAll("#settings-view select, #settings-view option")].map(e => { const s = getComputedStyle(e), p = getComputedStyle(e.closest("select"));
            const back = s.backgroundColor === "rgba(0, 0, 0, 0)" ? p.backgroundColor : s.backgroundColor, a = light(s.color), b = light(back);
            return (Math.max(a, b) + .05) / (Math.min(a, b) + .05); })); }""")
        check(f"drop-down readable, {theme} page on a {device} device", worst >= 4.5, f"{worst:.1f}")
        check(f"drop-down list follows the page, {theme} on {device}", page.evaluate("getComputedStyle(document.documentElement).colorScheme") == theme)
        ctx.close()


def sample_week():
    """The Monday of this week, so the sample chores stay current (they were pinned to 14 Dec and went stale)."""
    today = datetime.date.today()
    return (today - datetime.timedelta(days=today.weekday())).isoformat()


def family_sample():
    """Sample chores and calendar for the Family tab (sample names only)."""
    week = sample_week()
    chores = {
        "week": week, "today": week, "is_current_week": True,
        "people": [{"id": "p1", "name": "Sam", "colour": "#cc6633", "admin": True},
                   {"id": "p2", "name": "Mia", "colour": "#3366cc", "admin": False}],
        "items": [
            {"chore_id": "c1", "title": "Bins", "person_id": "p1", "points": 3, "due": "by 8pm", "repeat": "weekly",
             "date": week, "done": {"by": "p1", "at": f"{week}T18:00:00+00:00"}, "editable_today": True},
            {"chore_id": "c2", "title": "Homework", "person_id": "p2", "points": 5, "due": None, "repeat": "daily",
             "date": week, "done": None, "editable_today": True},
        ],
        "totals": {"p1": {"due": 1, "done": 1, "points": 3, "points_due": 3},
                   "p2": {"due": 1, "done": 0, "points": 0, "points_due": 5}},
    }
    calendar = {
        "month": "2026-12", "today": "2026-12-20", "grid_start": "2026-11-30",
        "people": chores["people"],
        "days": {"2026-12-22": [
            {"id": "e1", "title": "Dentist", "person_id": "p2", "date": "2026-12-22", "end_date": "2026-12-22", "all_day": False, "start": "09:00", "end": "09:30"},
            {"id": "e2", "title": "Holiday", "person_id": "p1", "date": "2026-12-22", "end_date": "2026-12-24", "all_day": True, "start": None, "end": None},
            {"id": "e3", "title": "Choir", "person_id": "p2", "date": "2026-12-22", "end_date": "2026-12-22", "all_day": False, "start": "18:00", "end": "19:00"},
        ]},
    }
    return chores, calendar


def family_checks(browser, url):
    """Family tab with mocked chores, seen by a signed-in member (#218): person cards, no admin controls."""
    member = {"setup_needed": False, "person": {"id": "p1", "name": "Sam", "role": "member"}}
    ctx, page, errors = new_page(browser, 1280, 900, theme="light")
    chores, calendar = family_sample()
    install_routes(page, overrides={"/api/chores": chores, "/api/calendar": calendar, "/api/session": member})
    page.goto(url)
    page.wait_for_selector("#tab-family")
    page.click("#tab-family")
    page.wait_for_selector("#family-view .cal-grid")
    check("calendar: six-week grid opens first", page.locator("#family-view .cal-day").count() == 42)
    day = page.locator("#family-view .cal-day", has_text="22")
    check("calendar: two chips then +1 more", day.locator(".cal-chip").count() == 2 and "+1 more" in day.inner_text())
    check("calendar: member sees Add event", page.locator("#family-view button", has_text="Add event").count() == 1)
    check("calendar: member gets no backup link", page.locator("#family-view a", has_text="calendar backup").count() == 0)
    day.locator(".cal-more").click()
    check("calendar: +more opens the whole day", "3 events" in page.locator("#family-view .cal-panel").inner_text())
    page.locator("#family-view .subtabs button", has_text="Chores").click()
    page.wait_for_selector("#family-view .family-cards")
    cards = page.locator("#family-view .family-card")
    check("family: one card per person", cards.count() == 2)
    check("family: card shows done count", "1 of 1 done" in cards.nth(0).inner_text())
    boxes = page.locator("#family-view .family-row input[type=checkbox]")
    check("family: one tick box per person row", boxes.count() == 2, f"{boxes.count()} boxes")
    check("family: member sees no Add chore button", page.locator("#family-view button", has_text="Add chore").count() == 0)
    check("family: week switcher present", page.locator("#family-view button", has_text="Next week").count() == 1)
    check("family: no console errors", not errors, "; ".join(errors[:3]))
    ctx.close()
    ctx, page, errors = new_page(browser, 390, 844, theme="dark", touch=True)
    install_routes(page, overrides={"/api/chores": chores, "/api/calendar": calendar, "/api/session": member})
    page.goto(url)
    page.wait_for_selector("#tab-family")
    page.click("#tab-family")
    page.wait_for_selector("#family-view .cal-grid")
    check("family phone: calendar fits the width", overflow_of(page) <= 0, f"overflow {overflow_of(page)}px")
    check("family phone: sub-tabs visible", page.locator("#family-view .subtabs button").count() == 2)
    # Day cells must be wide enough to read (a 16rem Today column squeezed them to about 11px on phones).
    day_w = page.evaluate("() => document.querySelector('#family-view .cal-day').getBoundingClientRect().width")
    panel_top = page.evaluate("() => document.querySelector('#family-view .cal-panel').getBoundingClientRect().top")
    grid_bottom = page.evaluate("() => document.querySelector('#family-view .cal-grid').getBoundingClientRect().bottom")
    check("family phone: a calendar day cell is at least 40px wide", day_w >= 40, f"{day_w}px")
    check("family phone: the Today panel sits under the month grid", panel_top >= grid_bottom - 1, f"panel top {panel_top}, grid bottom {grid_bottom}")
    page.locator("#family-view .subtabs button", has_text="Chores").click()
    page.wait_for_selector("#family-view .family-row")
    # Due today / Done by must not sit on top of the chore title (issue #30 overlap on main da896a6).
    rows = page.evaluate("""() => [...document.querySelectorAll('#family-view .family-row')].map(row => {
        const status = [...row.children].find(c => c.classList.contains('sm') && !c.classList.contains('fam-title'));
        const t = row.querySelector('.fam-title').getBoundingClientRect(), s = status.getBoundingClientRect();
        const r = row.getBoundingClientRect();
        return { overlap: t.left < s.right && s.left < t.right && t.top < s.bottom && s.top < t.bottom,
                 fits: t.right <= r.right + 0.5 && s.right <= r.right + 0.5 };
    })""")
    check("family phone: chore titles and status text do not overlap", bool(rows) and not any(r["overlap"] for r in rows), str(rows))
    check("family phone: chore titles and status stay inside their row", bool(rows) and all(r["fits"] for r in rows), str(rows))
    check("family phone: no console errors", not errors, "; ".join(errors[:3]))
    ctx.close()


def chore_nudge_checks(browser, url):
    """Issue #30: a gentle chore nudge, page only. A count on the Family tab, one line a day per person until "Got it",
    quiet hours (may cross midnight), and a per-device off switch. Sample data only (Sam and Mia); no server route."""
    member = {"setup_needed": False, "person": {"id": "p1", "name": "Sam", "role": "member"}}
    chores, calendar = family_sample()
    # Give Sam one undone chore due today, so both Sam and Mia have a line (the sample has only Mia's Homework undone).
    chores = {**chores,
              "items": chores["items"] + [{"chore_id": "c3", "title": "Dishes", "person_id": "p1", "points": 2, "due": None,
                                           "repeat": "daily", "date": chores["week"], "done": None, "editable_today": True}],
              "totals": {"p1": {"due": 2, "done": 1, "points": 3, "points_due": 5}, "p2": chores["totals"]["p2"]}}
    key = "homelab.chore-nudge"

    def open_family(page):
        page.goto(url)
        page.wait_for_selector("#tab-family")
        page.wait_for_function("document.querySelector('#tab-family .nudge-count') !== null", timeout=10000)
        page.click("#tab-family")
        page.wait_for_selector("#family-view .subtabs")
        page.locator("#family-view .subtabs button", has_text="Chores").click()
        page.wait_for_selector("#family-view .family-cards")

    def lines(page):
        return page.locator("#family-view .nudge-line").all_inner_texts()

    ctx, page, errors = new_page(browser, 1280, 900, theme="light")
    # Quiet hours would hide the "Got it" button, so the quiet window is set to two hours away from the clock now (not at night).
    hour = datetime.datetime.now().hour
    quiet = {"on": True, "quietStart": (hour + 12) % 24, "quietEnd": (hour + 13) % 24, "seen": ""}
    ctx.add_init_script(f"if (!localStorage.getItem('{key}')) localStorage.setItem('{key}', JSON.stringify({{ p1: {json.dumps(quiet)}, p2: {json.dumps(quiet)} }}))")
    install_routes(page, overrides={"/api/chores": chores, "/api/calendar": calendar, "/api/session": member})
    open_family(page)
    check("nudge: the Family tab shows the count of chores left today", page.inner_text("#tab-family .nudge-count") == "2", page.inner_text("#tab-family"))
    check("nudge: one line each for Sam and Mia", len(lines(page)) == 2 and "Sam: 1 chore left today" in lines(page)[0] and "Mia: 1 chore left today" in lines(page)[1], str(lines(page)))
    page.locator("#family-view .nudge-line button", has_text="Got it").first.click()
    check("nudge: Got it hides Sam's line for today", len(lines(page)) == 1 and "Mia" in lines(page)[0], str(lines(page)))
    open_family(page)
    check("nudge: a reload today does not bring Sam's line back", len(lines(page)) == 1 and "Mia" in lines(page)[0], str(lines(page)))
    check("nudge: the count stays on the tab", page.inner_text("#tab-family .nudge-count") == "2")
    check("nudge: no console errors", not errors, "; ".join(errors[:3]))
    ctx.close()

    ctx, page, errors = new_page(browser, 1280, 900, theme="light")
    install_routes(page, overrides={"/api/chores": chores, "/api/calendar": calendar, "/api/session": member})
    page.goto(url)
    page.wait_for_selector("#tab-family")
    page.evaluate("""() => {
        const h = new Date().getHours();
        const s = (h + 23) % 24, e = (h + 1) % 24;
        const both = { on: true, quietStart: s, quietEnd: e, seen: '' };
        window.__quiet = [inQuietHours(23, 20, 7), inQuietHours(6, 20, 7), inQuietHours(20, 20, 7), inQuietHours(7, 20, 7),
            inQuietHours(12, 20, 7), inQuietHours(10, 9, 17), inQuietHours(9, 9, 17), inQuietHours(5, 9, 9)];
        localStorage.setItem('homelab.chore-nudge', JSON.stringify({ p1: both, p2: both }));
    }""")
    check("nudge quiet: 23:00 and 06:00 are quiet, 07:00 and noon are not, 20:00 starts it, 09:00 to 09:00 is never quiet",
          page.evaluate("window.__quiet") == [True, True, True, False, False, True, True, False], str(page.evaluate("window.__quiet")))
    page.reload()
    open_family(page)
    check("nudge quiet: both lines say reminders are paused, with no Got it",
          len(lines(page)) == 2 and all("Quiet hours now" in t and "Got it" not in t for t in lines(page)), str(lines(page)))
    ctx.close()

    ctx, page, errors = new_page(browser, 1280, 900, theme="light")
    install_routes(page, overrides={"/api/chores": chores, "/api/calendar": calendar, "/api/session": member})
    page.goto(url)
    page.wait_for_selector("#tab-family")
    page.evaluate("() => localStorage.setItem('homelab.chore-nudge', JSON.stringify({ p1: { on: false } }))")
    page.reload()
    open_family(page)
    check("nudge off: Sam's switch off means no line for Sam, Mia's stays", len(lines(page)) == 1 and "Mia" in lines(page)[0], str(lines(page)))
    check("nudge off: the count stays on the tab", page.inner_text("#tab-family .nudge-count") == "2")
    check("nudge off: Sam's switch is listed as off in settings", page.locator("#family-view .nudge-set input[type=checkbox]").first.is_checked() is False)
    ctx.close()

    ctx, page, errors = new_page(browser, 390, 844, theme="dark", touch=True)
    install_routes(page, overrides={"/api/chores": chores, "/api/calendar": calendar, "/api/session": member})
    open_family(page)
    box = page.locator("#family-view .nudge").bounding_box()
    check("nudge phone: the panel fits the width", box is not None and box["x"] >= 0 and box["x"] + box["width"] <= 390, str(box))
    check("nudge phone: no console errors", not errors, "; ".join(errors[:3]))
    ctx.close()


CONTRAST_JS = """() => {
    const lum = c => { const m = c.match(/[\\d.]+/g).slice(0, 3).map(Number).map(v => {
        v /= 255; return v <= 0.03928 ? v / 12.92 : Math.pow((v + 0.055) / 1.055, 2.4); });
        return 0.2126 * m[0] + 0.7152 * m[1] + 0.0722 * m[2]; };
    const ratio = (a, b) => { const x = lum(a), y = lum(b); return (Math.max(x, y) + 0.05) / (Math.min(x, y) + 0.05); };
    const card = document.querySelector('.card');
    const cs = getComputedStyle(card), btn = getComputedStyle(document.getElementById('theme-btn'));
    return {
        text: ratio(cs.color, cs.backgroundColor),
        border: ratio(btn.borderTopColor, cs.backgroundColor),
        theme: document.documentElement.dataset.theme || '',
    };
}"""


def contrast_theme_checks(browser, url):
    """#32 (theme part): a third theme, High contrast, beside dark and light. Text at least 7:1 and borders at least 3:1
    in high contrast; the focus ring is visible; the Theme button cycles through all three; a device that asks for more
    contrast gets the high-contrast theme unless a choice is saved. Sample data, overview page."""
    for width in (390, 1100):
        for theme in ("dark", "light", "contrast"):
            ctx, page, errors = new_page(browser, width, 900, theme=theme)
            install_routes(page)
            page.goto(url + "#metrics")
            page.wait_for_selector("text=vm_example_a", state="attached")
            m = page.evaluate(CONTRAST_JS)
            check(f"contrast {theme} {width}px: the theme is applied", m["theme"] == theme, m["theme"])
            need = 7 if theme == "contrast" else 4.5
            check(f"contrast {theme} {width}px: text is at least {need}:1 on its card", m["text"] >= need, f"{m['text']:.1f}:1")
            if theme == "contrast":
                check(f"contrast {width}px: the Theme button border is at least 3:1", m["border"] >= 3, f"{m['border']:.1f}:1")
                page.focus("#theme-btn")
                page.keyboard.press("Shift+Tab")
                page.keyboard.press("Tab")
                ring = page.evaluate("() => { const s = getComputedStyle(document.activeElement); return [s.outlineColor, s.outlineWidth, document.activeElement.id]; }")
                check(f"contrast {width}px: the focus ring is yellow and 3 px on the focused button", ring[0] == "rgb(255, 225, 77)" and ring[1] == "3px" and ring[2] == "theme-btn", str(ring))
                warn = page.evaluate("""() => {
                    const root = getComputedStyle(document.documentElement);
                    const probe = document.createElement('span');
                    probe.style.color = 'var(--warn)';
                    document.body.appendChild(probe);
                    const warnCol = getComputedStyle(probe).color;
                    probe.remove();
                    const lum = c => { const m = c.match(/[\\d.]+/g).slice(0, 3).map(Number).map(v => {
                        v /= 255; return v <= 0.03928 ? v / 12.92 : Math.pow((v + 0.055) / 1.055, 2.4); });
                        return 0.2126 * m[0] + 0.7152 * m[1] + 0.0722 * m[2]; };
                    const bg = getComputedStyle(document.querySelector('.card')).backgroundColor;
                    const x = lum(warnCol), y = lum(bg);
                    return { warn: root.getPropertyValue('--warn').trim(), accent: root.getPropertyValue('--accent').trim(),
                             ratio: (Math.max(x, y) + 0.05) / (Math.min(x, y) + 0.05) };
                }""")
                check(f"contrast {width}px: warnings are not the same colour as the accent (bars and links stay apart)",
                      warn["warn"] != "" and warn["warn"].lower() != warn["accent"].lower(), str(warn))
                check(f"contrast {width}px: warning text is at least 7:1 on its card", warn["ratio"] >= 7, f"{warn['ratio']:.1f}:1")
            check(f"contrast {theme} {width}px: no console errors", not errors, "; ".join(errors[:2]))
            ctx.close()

    ctx, page, errors = new_page(browser, 1100, 900, theme=None)
    install_routes(page)
    page.goto(url + "#metrics")
    page.wait_for_selector("#theme-btn")
    # The cycle is dark, light, high contrast, starting from what the device asks for (light in this browser).
    order = ["dark", "light", "contrast"]
    start = page.evaluate("() => matchMedia('(prefers-color-scheme: light)').matches ? 'light' : 'dark'")
    expected = [order[(order.index(start) + k) % 3] for k in range(1, 4)]
    seen = []
    for _ in range(3):
        page.click("#theme-btn")
        seen.append(page.evaluate("() => document.documentElement.dataset.theme"))
    check("contrast: the Theme button cycles dark, light, high contrast", seen == expected, f"{seen} expected {expected}")
    check("contrast: the choice is saved on this device", page.evaluate("() => localStorage.getItem('homelab_theme')") == seen[-1], str(seen[-1]))
    ctx.close()

    ctx = browser.new_context(viewport={"width": 1100, "height": 900}, color_scheme="dark", contrast="more")
    page = ctx.new_page()
    install_routes(page)
    page.goto(url + "#metrics")
    page.wait_for_selector("text=vm_example_a", state="attached")
    check("contrast: a device asking for more contrast gets the high-contrast theme", page.evaluate("() => document.documentElement.dataset.theme") == "contrast")
    ctx.close()


def signin_checks(browser, url):
    """Sign-in dialog with the mock server: people tiles, keypad PIN entry, and the signed-out Settings message."""
    ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
    install_routes(page, overrides={
        "/api/session": {"setup_needed": False, "person": None},
        "/api/bookmarks/settings": (403, "Only admins can change settings and people."),
    })
    page.goto(url)
    page.wait_for_selector("#person-button", state="attached")
    check("sign-in: the header does not repeat Sign in while signed out (the gate has it)", page.locator("#person-button").is_hidden())
    dialog = page.locator("#signin-dialog")
    dialog.wait_for()
    check("sign-in: the keypad opens on load while signed out", dialog.get_attribute("open") is not None)
    dialog.get_by_role("button", name="Sign in as Sam").wait_for()
    check("sign-in: person tiles show names", dialog.get_by_role("button", name="Sign in as Sam").count() == 1 and dialog.get_by_role("button", name="Sign in as Mia").count() == 1)
    dialog.get_by_role("button", name="Sign in as Sam").click()
    check("sign-in: PIN pad appears with four dots", dialog.locator(".pin-dots .dot").count() == 4)
    page.keyboard.type("1")
    check("sign-in: keyboard digit fills a dot", dialog.locator(".pin-dots .dot.on").count() == 1)
    page.keyboard.press("Backspace")
    check("sign-in: Backspace removes it", dialog.locator(".pin-dots .dot.on").count() == 0)
    # Mock answers every POST with ok; a wrong PIN is refused by the real server, so the mock returns the refusal here.
    page.route("**/api/session", lambda route, req: route.fulfill(status=401, json={"detail": "Wrong PIN."}) if req.method == "POST" else route.continue_())
    for digit in "9999":
        page.keyboard.type(digit)
    page.wait_for_function("document.querySelector('#signin-dialog .notice')?.textContent.includes('Wrong PIN')")
    check("sign-in: wrong PIN says so and clears the dots", dialog.locator(".pin-dots .dot.on").count() == 0)
    unexpected = [e for e in errors if "status of 401" not in e]  # the wrong-PIN answer is expected
    check("sign-in: no console errors besides the expected wrong-PIN answer", not unexpected, "; ".join(unexpected[:3]))
    ctx.close()


PROTECTED_CALLS = ("/api/host", "/api/vms", "/api/disks", "/api/storage", "/api/containers", "/api/certificates", "/api/backups", "/api/jobs", "/api/thresholds", "/api/linux-machines")


def signin_fixes_checks(browser, url):
    """Issue #227, signed out, desktop and phone: a Cancel on the person step that leaves the gate, empty PIN dots that
    do not look filled, one Sign in button (the gate's), Theme on the logo row on a phone, gate text that reads behind
    the keypad, and no sideways scroll. Sample data only (Sam and Mia)."""
    for width, label in ((1280, "desktop"), (390, "phone")):
        ctx, page, errors = new_page(browser, width, 844 if width < 800 else 900, theme="dark")
        asked = []
        page.on("request", lambda req: asked.append(req.url) if any(part in req.url for part in PROTECTED_CALLS) else None)
        install_routes(page, overrides={"/api/session": {"setup_needed": False, "person": None}})
        page.goto(url + "#home")
        page.wait_for_selector("#signin-dialog[open] .person-tile")
        check(f"sign-in fixes {label}: the person step has a Cancel button", page.locator("#signin-dialog").get_by_role("button", name="Cancel").count() == 1)
        page.locator("#signin-dialog").get_by_role("button", name="Cancel").click()
        page.wait_for_selector("#signin-gate:not([hidden])")
        check(f"sign-in fixes {label}: Cancel closes the keypad and leaves the gate", page.locator("#signin-dialog[open]").count() == 0 and page.locator("#gate-sign-in").is_visible())
        check(f"sign-in fixes {label}: one Sign in button is shown while signed out", page.locator("#person-button").is_hidden())
        page.locator("#gate-sign-in").click()
        page.wait_for_selector("#signin-dialog[open] .person-tile", timeout=5000)
        check(f"sign-in fixes {label}: the gate's Sign in reopens the keypad", page.locator("#signin-dialog[open]").count() == 1)
        page.locator("#signin-dialog .person-tile").first.click()
        page.wait_for_selector("#signin-dialog .pin-dots")
        dots = page.evaluate("[...document.querySelectorAll('#signin-dialog .pin-dots .dot')].map(d => getComputedStyle(d).backgroundColor)")
        check(f"sign-in fixes {label}: empty PIN dots are not filled", all(c in ("rgba(0, 0, 0, 0)", "transparent") for c in dots), str(dots))
        page.keyboard.press("1")
        dots = page.evaluate("[...document.querySelectorAll('#signin-dialog .pin-dots .dot')].map(d => getComputedStyle(d).backgroundColor)")
        check(f"sign-in fixes {label}: one digit fills exactly one dot", sum(1 for c in dots if c not in ("rgba(0, 0, 0, 0)", "transparent")) == 1, str(dots))
        page.keyboard.press("Escape")
        page.wait_for_selector("#signin-gate:not([hidden])")
        page.wait_for_timeout(200)
        gate_color = page.evaluate("getComputedStyle(document.querySelector('#signin-gate p')).color")
        text_color = page.evaluate("getComputedStyle(document.documentElement).getPropertyValue('--text').trim()")
        check(f"sign-in fixes {label}: gate text uses the main text colour", gate_color == "rgb(234, 241, 251)" and text_color.upper() == "#EAF1FB", f"{gate_color} / {text_color}")
        check(f"sign-in fixes {label}: gate fits the width", overflow_of(page) <= 0, f"overflow {overflow_of(page)}px")
        if width < 800:
            logo = page.evaluate("Math.round(document.querySelector('header.top .brand, header.top h1, header.top img, header.top a').getBoundingClientRect().top)")
            theme_top = page.evaluate("Math.round(document.getElementById('theme-btn').getBoundingClientRect().top)")
            check("sign-in fixes phone: Theme sits on the logo row, not a second row", abs(theme_top - logo) <= 6, f"logo {logo}, theme {theme_top}")
        check("sign-in fixes " + label + ": no protected source is read while signed out", not asked, ", ".join(asked[:3]))
        check("sign-in fixes " + label + ": no console errors", not errors, "; ".join(errors)[:200])
        ctx.close()


def gate_checks(browser, url):
    """Signed out (#218): every view shows the keypad or the gate and reads no protected source, desktop and phone."""
    views = ("#home", "#family", "#services", "#metrics", "#settings", "#backups", "#bookmarks")
    for width, label in ((1280, "desktop"), (390, "phone")):
        ctx, page, errors = new_page(browser, width, 900, theme="dark")
        install_routes(page, overrides={"/api/session": {"setup_needed": False, "person": None}})
        asked = []
        page.on("request", lambda req: asked.append(req.url) if any(part in req.url for part in PROTECTED_CALLS + ("/api/bookmarks", "/api/chores", "/api/calendar", "/api/family")) else None)
        page.goto(url + "#home")
        page.wait_for_selector("#signin-dialog[open]")
        page.wait_for_timeout(400)
        check(f"gate {label}: the keypad opens on load", page.locator("#signin-dialog[open]").count() == 1)
        page.get_by_role("button", name="Sign in as Sam").click()
        page.wait_for_selector("#signin-stay")
        check(f"gate {label}: the stay box is ticked by default", page.locator("#signin-stay").is_checked())
        check(f"gate {label}: the address note says it applies to this address only", page.get_by_text("Applies to this address only.").count() == 1)
        page.keyboard.press("Escape")
        page.wait_for_selector("#signin-dialog[open]", state="detached", timeout=5000) if page.locator("#signin-dialog[open]").count() else None
        if page.locator("#signin-dialog[open]").count():
            page.keyboard.press("Escape")
        check(f"gate {label}: no protected source is read while signed out", not asked, ", ".join(asked[:3]))
        check(f"gate {label}: the tabs are hidden while signed out", page.locator("body.signed-out .tabs").count() == 1 and page.locator(".tabs").is_hidden())
        page.keyboard.press("Escape")
        page.wait_for_selector("#signin-gate:not([hidden])")
        check(f"gate {label}: declined keypad leaves the gate in place of the page", page.locator("#top").is_hidden())
        check(f"gate {label}: gate fits the width", overflow_of(page) <= 0, f"overflow {overflow_of(page)}px")
        for view in views[1:]:
            page.evaluate(f"location.hash = '{view}'")
            page.wait_for_timeout(250)
            page.wait_for_selector("#signin-dialog[open], #signin-gate:not([hidden])")
            check(f"gate {label}: {view} shows the sign-in, not the page", page.locator("#top").is_hidden())
            if page.locator("#signin-dialog[open]").count():
                page.keyboard.press("Escape")
                page.wait_for_selector("#signin-gate:not([hidden])")
        check(f"gate {label}: no protected source is read on any view while signed out", not asked, ", ".join(asked[:3]))
        check(f"gate {label}: one Sign in button, in the gate", page.locator("#person-button").is_hidden() and page.locator("#gate-sign-in").is_visible())
        # The mock has no route for Calendar or the Settings reads made after sign-in, so their 404s are expected here.
        unexpected = [e for e in errors if "status of 401" not in e and "status of 404" not in e]
        check(f"gate {label}: no console errors", not unexpected, "; ".join(unexpected[:3]))
        ctx.close()

    ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
    install_routes(page, overrides={"/api/session": {"setup_needed": False, "person": {"id": "p1", "name": "Sam", "role": "member"}}})
    page.goto(url + "#metrics")
    page.wait_for_selector("#top:not([hidden])")
    page.wait_for_timeout(400)
    check("gate signed in: the page shows and no keypad opens", page.locator("#signin-dialog[open]").count() == 0 and page.locator("#top").is_visible())
    check("gate signed in: the tabs show", page.locator("body.signed-out").count() == 0 and page.locator(".tabs").is_visible())
    ctx.close()

    ctx, page, errors = new_page(browser, 390, 900, theme="dark")
    install_routes(page, overrides={"/api/session": {"setup_needed": True, "person": None}})
    asked = []
    page.on("request", lambda req: asked.append(req.url) if any(part in req.url for part in PROTECTED_CALLS) else None)
    page.goto(url + "#metrics")
    page.wait_for_selector("#top:not([hidden])")
    page.wait_for_timeout(400)
    check("gate first run: no sign-in is asked", page.locator("#signin-dialog[open]").count() == 0 and page.locator("#signin-gate").is_hidden())
    check("gate first run: setup is offered", page.get_by_text("Set up the first admin").count() >= 1)
    check("gate first run: no protected source is read before setup", not asked, ", ".join(asked[:3]))
    ctx.close()


def overview_checks(browser, url):
    metrics_url = url + "#metrics"

    # 1. Dark desktop overview
    ctx, page, errors = new_page(browser, 1280, 1000, theme="dark")
    install_routes(page)
    page.goto(metrics_url)
    page.wait_for_selector("text=vm_example_a", state="attached")  # VMs are folded by default
    if "collapsed" in (page.locator("#vms").get_attribute("class") or ""):
        page.locator("#vms .collapse-btn").click()  # open the list to read its cards
    page.wait_for_selector("text=vm_example_a", state="attached")
    open_folded(page, "vms")
    check("dark: VM cards rendered", page.locator("#vms-body .card").count() == 4)
    attention = box_items(page)
    check("dark: attention lists high memory", "vm_example_b memory 95%" in attention)
    check("dark: Proxmox figure near 100% gives no memory warning", "vm_example_c memory" not in attention)
    check("dark: old guest reading gives no memory warning", "vm_example_d memory" not in attention)
    check("dark: Proxmox figure is labelled includes cache", page.locator("#vms-body .card", has_text="vm_example_c").get_by_text("includes cache").count() == 1)
    check("dark: old guest reading is marked old", page.locator("#vms-body .card", has_text="vm_example_d").get_by_text("Old: read").count() == 1)
    check("dark: old note is on its own line under the bar", page.locator("#vms-body .card", has_text="vm_example_d").locator(".sm", has_text="Old: read").count() == 1
          and "from inside the VM" not in page.inner_text("#vms-body"))
    check("#185: the old VM memory note says why (the last read failed or was slow)", page.locator("#vms-body .card", has_text="vm_example_d").get_by_text("The last read failed or was slow.").count() == 1)
    gap = memory_gap(page, "vm_example_b")
    check("dark: memory label and value do not touch", gap["gap"] >= 8 and gap["sameLine"], str(gap))
    if page.locator("#ct-body button", has_text="Show all").count():  # running containers are a count until Show all (#124)
        page.locator("#ct-body button", has_text="Show all").first.click()
    check("dark: containers table has 4 rows", page.locator("#ct-body tbody tr:not(.group-row)").count() == 4)
    cpu = page.locator("#ct-body td[data-label='CPU (%)']").all_inner_texts()
    check("dark: container CPU shows a dash until it is measured, values without a unit", sorted(cpu) == ["0", "3.2", "3.5", "–"], str(cpu))
    link = page.locator("a[href^='http://192.0.2.10:11434']").first
    check("container port is a clickable http link", link.count() == 1 and link.get_attribute("href") == "http://192.0.2.10:11434/")
    page.screenshot(path=str(SHOTS / "overview-dark.png"), full_page=True)
    check("dark: no console errors", not errors, "; ".join(errors)[:200])
    ctx.close()

    # 2. Light desktop
    ctx, page, errors = new_page(browser, 1280, 1000, theme="light")
    install_routes(page)
    page.goto(metrics_url)
    page.wait_for_selector("text=vm_example_a", state="attached")  # VMs are folded by default
    bg = page.evaluate("getComputedStyle(document.body).backgroundColor")
    check("light: light background applied", bg in ("rgb(245, 248, 252)",), bg)
    page.screenshot(path=str(SHOTS / "overview-light.png"), full_page=True)
    check("light: no console errors", not errors, "; ".join(errors)[:200])
    ctx.close()

    # 3. Phone width
    ctx, page, errors = new_page(browser, 390, 844, theme="dark")
    install_routes(page)
    page.goto(metrics_url)
    page.wait_for_selector("text=vm_example_a", state="attached")
    open_folded(page, "vms")
    overflow = page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth")
    check("phone: no horizontal page overflow", overflow <= 0, f"overflow {overflow}px")
    gap = memory_gap(page, "vm_example_b")
    check("phone: memory label and value do not touch", gap["gap"] >= 8 and gap["sameLine"], str(gap))
    page.screenshot(path=str(SHOTS / "phone-dark.png"), full_page=True)
    check("phone: no console errors", not errors, "; ".join(errors)[:200])
    ctx.close()

    # 4. Disk panel opens from a row, closes with Escape
    ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
    install_routes(page)
    page.goto(metrics_url)
    page.wait_for_selector("#disks-body tbody tr")
    page.locator("#disks-body tbody tr").first.click()
    check("disk drawer opens", page.is_visible("#disk-drawer"))
    check("disk drawer shows Serial and the SMART reading (about every 30 minutes)", "EX-0001" in page.inner_text("#disk-drawer") and "about every 30 minutes" in page.inner_text("#disk-drawer"))
    check("disk forecast: the system disk says when it will be full", "Full in about 90 days, from the last 14 days" in page.text_content("body"))
    page.screenshot(path=str(SHOTS / "disk-detail-dark.png"))
    page.keyboard.press("Escape")
    check("disk drawer closes with Escape", not page.is_visible("#disk-drawer"))
    check("missing disk values say Not reported", "Not reported" in page.inner_text("#disks-body"))
    ctx.close()

    # 5. Confirm dialog and VM action
    actions = []
    ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
    install_routes(page, actions=actions)
    page.goto(metrics_url)
    page.wait_for_selector("#vms-body .card", state="attached")
    open_folded(page, "vms")
    page.locator("#vms-body .card", has_text="vm_example_b").get_by_role("button", name="Reboot").click()
    check("reboot asks for confirmation", page.is_visible("#confirm-modal") and "vm_example_b" in page.inner_text("#confirm-title"))
    page.keyboard.press("Escape")
    check("Escape cancels confirmation without sending", not page.is_visible("#confirm-modal") and not actions)
    page.locator("#vms-body .card", has_text="vm_example_b").get_by_role("button", name="Reboot").click()
    page.click("#confirm-ok")
    page.wait_for_timeout(300)
    check("confirmed reboot sends one POST to the VM path", any(a[0] == "POST" and a[1].endswith("/api/vms/110/reboot") for a in actions), str(actions))
    ctx.close()

    # 6. Logs viewer: pause, line count, and the export menu
    ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
    install_routes(page)
    page.goto(metrics_url)
    wait_containers(page)
    page.locator("#ct-body tbody tr:not(.group-row)", has_text="app_example_d").get_by_role("button", name="Logs").click()
    page.wait_for_selector("text=model loaded")
    check("logs show text", "model loaded" in page.inner_text("#logs-output"))
    page.click("#logs-pause")
    check("logs pause button toggles to Resume", page.inner_text("#logs-pause") == "Resume")
    page.select_option("#logs-tail", "50")
    page.screenshot(path=str(SHOTS / "logs-dark.png"))

    # 6a. Export menu: keyboard, Escape closes only the menu, and each item works
    export = page.locator("#logs-export")
    menu = page.locator("#logs-export-menu")
    check("export: the button says it opens a menu", export.get_attribute("aria-haspopup") == "menu" and export.get_attribute("aria-expanded") == "false")
    export.focus()
    page.keyboard.press("ArrowDown")
    check("export: ArrowDown opens the menu on the first item", menu.is_visible() and page.evaluate("document.activeElement.dataset.export") == "log")
    check("export: the button says the menu is open", export.get_attribute("aria-expanded") == "true")
    page.keyboard.press("ArrowDown")
    check("export: ArrowDown moves to the next item", page.evaluate("document.activeElement.dataset.export") == "txt")
    page.keyboard.press("Escape")
    check("export: Escape closes the menu and keeps the pop-up", not menu.is_visible() and page.is_visible("#logs-modal") and page.evaluate("document.activeElement.id") == "logs-export")
    page.keyboard.press("Enter")
    check("export: Enter opens the menu again", menu.is_visible())
    page.keyboard.press("Escape")
    unsafe = page.evaluate("safeFilePart('../My App: logs/..\\\\n<script>')")
    check("export: file names keep only safe characters", re.fullmatch(r"[a-z0-9][a-z0-9._-]*", unsafe) is not None and ".." not in unsafe and "/" not in unsafe and "\\\\" not in unsafe, unsafe)
    check("export: an empty name still gives a usable one", page.evaluate("safeFilePart('')") == "container")

    shown = page.evaluate("document.getElementById('logs-output').textContent")
    for ext, label in (("log", "Download as .log"), ("txt", "Download as .txt")):
        export.click()
        with page.expect_download() as info:
            page.get_by_role("menuitem", name=label).click()
        dl = info.value
        name = dl.suggested_filename
        text = pathlib.Path(dl.path()).read_text(encoding="utf-8")
        check(f"export: {ext} file name is safe and dated", re.fullmatch(r"logs-app_example_d-\d{4}-\d{2}-\d{2}-\d{4}\." + ext, name) is not None, name)
        check(f"export: {ext} file holds exactly what is on screen", text == shown)
        check(f"export: {ext} says it saved", f"Saved {name}" in page.inner_text("#toast"))

    export.click()
    page.get_by_role("menuitem", name="Copy to clipboard").click()
    page.wait_for_function("document.querySelector('#toast') && document.querySelector('#toast').textContent.includes('Logs copied')", timeout=5000)
    check("export: Copy says the logs were copied", "Logs copied" in page.inner_text("#toast"), page.inner_text("#toast"))
    check("export: no console errors", not errors, "; ".join(errors)[:200])
    export.click()
    page.evaluate("document.activeElement && document.activeElement.blur()")
    page.keyboard.press("Escape")
    check("export: Esc with focus outside the menu closes only the menu", not page.is_visible("#logs-export-menu") and page.is_visible("#logs-modal"))
    page.click("#logs-close")
    check("logs close", not page.is_visible("#logs-modal"))
    ctx.close()

    # 6b. Over plain http the clipboard API is not offered, so Copy uses the selection fallback
    ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
    install_routes(page)
    page.goto(metrics_url.replace("127.0.0.1", "dashboard.test"))
    wait_containers(page)
    page.locator("#ct-body tbody tr:not(.group-row)", has_text="app_example_d").get_by_role("button", name="Logs").click()
    page.wait_for_selector("text=model loaded")
    check("export over plain http: the page is not a secure page", page.evaluate("!window.isSecureContext"))
    page.click("#logs-export")
    page.get_by_role("menuitem", name="Copy to clipboard").click()
    page.wait_for_function("document.querySelector('#toast') && document.querySelector('#toast').textContent.includes('Logs copied')", timeout=5000)
    check("export over plain http: Copy falls back and says copied", "Logs copied" in page.inner_text("#toast"), page.inner_text("#toast"))
    ctx.close()

    # 6c. The export menu fits a phone
    ctx, page, errors = new_page(browser, 390, 844, theme="dark", touch=True)
    install_routes(page)
    page.goto(metrics_url)
    wait_containers(page)
    page.locator("#ct-body tbody tr:not(.group-row)", has_text="app_example_d").get_by_role("button", name="Logs").click()
    page.wait_for_selector("text=model loaded")
    page.tap("#logs-export")
    menu = page.locator("#logs-export-menu")
    box = menu.bounding_box()
    check("export: the menu fits a phone", box is not None and box["x"] >= 0 and box["x"] + box["width"] <= 390 and box["y"] + box["height"] <= 844, str(box))
    page.keyboard.press("Escape")
    check("export on a phone: Escape closes the menu and keeps the pop-up", not menu.is_visible() and page.is_visible("#logs-modal"))
    ctx.close()

    # 8. Over-time charts: one pop-up from a host card or a VM row
    ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
    install_routes(page)
    page.goto(metrics_url)
    page.wait_for_selector("text=vm_example_a", state="attached")
    open_folded(page, "vms")
    page.locator(".card.kpi.clickable", has_text="Host CPU").click()
    page.wait_for_selector("#history-modal:not([hidden]) .hchart")
    check("history: host card opens one pop-up with four charts", page.locator("#history-body .hchart").count() == 4, str(page.locator("#history-body .hchart").count()))
    check("history: title and 1 h range shown", page.inner_text("#history-title") == "Host history" and page.get_attribute("#history-range [data-range=hour]", "aria-pressed") == "true")
    check("history: a gap draws a break, not a zero", page.locator("#history-body polyline").count() >= 4)
    page.click("#history-range [data-range=day]")
    page.wait_for_function("document.querySelector('#history-range [data-range=day]').getAttribute('aria-pressed') === 'true'")
    check("history: 24 h range is chosen", page.get_attribute("#history-range [data-range=day]", "aria-pressed") == "true")
    check("history: stats line names current, average and peak", all(w in page.inner_text("#history-body .hstats") for w in ["average", "peak"]))
    check("history: pop-up says it refreshes live, in UTC", "live every 5 s" in page.inner_text("#history-sub") and "UTC" in page.inner_text("#history-sub"))
    with page.expect_download() as info:
        page.click("#history-csv")
    dl = info.value
    name = dl.suggested_filename
    text = pathlib.Path(dl.path()).read_text(encoding="utf-8")
    check("history CSV: safe dated file name", re.fullmatch(r"history-pve-node-day-\d{12}\.csv", name) is not None, name)
    check("history CSV: units and time zone in the header", '"Time zone","UTC (times are ISO 8601)"' in text and '"CPU (%)"' in text and '"Network (MB/s)"' in text)
    check("history CSV: times in ISO UTC", re.search(r'(?m)^"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.000Z"', text) is not None)
    check("history CSV: a gap is an empty cell", re.search(r'(?m)^"[^"]+",.*"",""\r?$', text) is not None)
    check("history CSV: formulas are neutralised", page.evaluate("csvCell('=1+1')") == '"\'=1+1"' and page.evaluate("csvCell('@x')") == '"\'@x"')
    page.click("#history-pause")
    check("history: Pause stops live refresh and says so", page.inner_text("#history-pause") == "Resume" and "paused" in page.inner_text("#history-sub"))
    page.click("#history-pause")
    page.keyboard.press("Escape")
    check("history: Esc closes the pop-up", page.is_hidden("#history-modal"))
    check("history: focus returns to the host card", page.evaluate("document.activeElement && document.activeElement.getAttribute('aria-label')") == "Host CPU: open history")
    check("history: no console errors on the desktop path", not errors, "; ".join(errors)[:200])
    ctx.close()

    ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
    install_routes(page)
    page.goto(metrics_url)
    page.wait_for_selector("text=vm_example_c", state="attached")
    open_folded(page, "vms")
    page.locator("#vms-body .card", has_text="vm_example_a").locator("button", has_text="Start").click()
    page.wait_for_timeout(400)
    check("history: a button inside a VM row keeps its own job", page.is_hidden("#history-modal"))
    if page.is_visible("#confirm-modal"):
        page.keyboard.press("Escape")
    page.locator("#vms-body .card", has_text="vm_example_c").locator("h3").click()
    page.wait_for_selector("#history-modal:not([hidden]) .hchart")
    check("history: a click on a VM row opens its history", page.inner_text("#history-title") == "History: vm_example_c")
    page.keyboard.press("Escape")
    page.locator("#vms-body .card", has_text="vm_example_c").focus()
    page.keyboard.press("Enter")
    page.wait_for_selector("#history-modal:not([hidden])")
    check("history: Enter on a focused VM row opens it", not page.is_hidden("#history-modal"))
    page.keyboard.press("Escape")
    page.locator("#vms-body .card", has_text="vm_example_a").click(position={"x": 6, "y": 6})
    page.wait_for_selector("#history-modal:not([hidden]) .hchart")
    check("history: a stopped VM says so and shows no data, not zero", "is stopped" in page.inner_text("#history-body") and page.locator("#history-body .hgap").count() == 4)
    page.keyboard.press("Escape")
    check("history: no console errors on the VM path", not errors, "; ".join(errors)[:200])
    ctx.close()

    ctx, page, errors = new_page(browser, 390, 844, theme="dark", touch=True)
    install_routes(page)
    page.goto(metrics_url)
    page.wait_for_selector("text=vm_example_c", state="attached")
    open_folded(page, "vms")
    page.locator(".card.kpi.clickable", has_text="Host CPU").tap()
    page.wait_for_selector("#history-modal:not([hidden]) .hchart")
    first = page.locator("#history-body .hchart").nth(0).bounding_box()
    second = page.locator("#history-body .hchart").nth(1).bounding_box()
    check("history phone: charts stack in one column", second["y"] > first["y"] and abs(second["x"] - first["x"]) < 2)
    sheet = page.locator("#history-modal .modal").bounding_box()
    check("history phone: pop-up is a bottom sheet inside the screen", sheet["x"] >= 0 and sheet["x"] + sheet["width"] <= 391 and sheet["y"] + sheet["height"] <= 845)
    check("history phone: no sideways scroll", page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"))
    page.screenshot(path=str(SHOTS / "history-phone-dark.png"))
    check("history phone: no console errors", not errors, "; ".join(errors)[:200])
    ctx.close()

    ctx, page, errors = new_page(browser, 1280, 900, theme="light")
    install_routes(page)
    page.goto(metrics_url)
    page.wait_for_selector("text=vm_example_c", state="attached")
    open_folded(page, "vms")
    page.locator("#vms-body .card", has_text="vm_example_c").locator("h3").click()
    page.wait_for_selector("#history-modal:not([hidden]) .hchart")
    page.screenshot(path=str(SHOTS / "history-light.png"))
    check("history light: pop-up opens", not page.is_hidden("#history-modal"))
    ctx.close()

    # 7. Filter narrows VMs and containers
    ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
    install_routes(page)
    page.goto(metrics_url)
    page.wait_for_selector("#vms-body .card", state="attached")
    open_folded(page, "vms")
    page.fill("#filter", "app_example_d")
    check("filter hides non-matching containers", page.locator("#ct-body tbody tr:not(.group-row)").count() == 1)
    check("filter hides non-matching VMs", "No matching VMs" in page.inner_text("#vms-body"))
    ctx.close()

    # 8. Hostile names and text are shown as text, never run
    evil = "<img src=x onerror=\"window.__xss=1\"><b>boom</b>"
    hostile = json.loads(json.dumps(S.HOSTS))
    hostile["hosts"][0]["containers"][0]["name"] = evil
    hostile["hosts"][0]["containers"][0]["ports"] = [{"host_port": 1, "container_port": 1, "protocol": "tcp"}]
    hostile["hosts"][1] = {"host": "container-host-b", "host_ip": "192.0.2.11", "ok": False, "error": evil, "containers": []}
    ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
    install_routes(page, overrides={"/api/containers": hostile})
    page.goto(metrics_url)
    wait_containers(page)
    page.wait_for_selector("text=<img src=x", timeout=5000)
    check("hostile name shown as literal text", "<b>boom</b>" in page.inner_text("#ct-body"))
    check("hostile name does not run script", page.evaluate("window.__xss === undefined"))
    check("hostile host error shown as text", "<b>boom</b>" in page.inner_text("#ct-notice") or "<b>boom</b>" in page.inner_text("#ct-body"))
    ctx.close()

    # 9. One section failing keeps the others and marks old data
    ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
    install_routes(page, overrides={"/api/disks": (403, "Proxmox refused access (HTTP 403). The token needs Sys.Audit on the node.")})
    page.goto(metrics_url)
    page.wait_for_selector("text=vm_example_a", state="attached")
    open_folded(page, "vms")
    check("disk error shows its own notice naming Sys.Audit", "Sys.Audit" in page.inner_text("#disks-notice"))
    check("VMs still load when disks fail", page.locator("#vms-body .card").count() == 4)
    ctx.close()

    # 11. Sections collapse and the choice is remembered
    ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
    install_routes(page)
    page.goto(metrics_url)
    page.wait_for_selector("#vms-body .card", state="attached")
    open_folded(page, "vms")
    page.locator("#vms .collapse-btn").click()
    check("section collapses on Hide", not page.is_visible("#vms-body"))
    page.reload()
    page.wait_for_selector("#vms .collapse-btn")
    check("collapsed section stays collapsed after reload", not page.is_visible("#vms-body"))
    page.locator("#vms .collapse-btn").click()
    check("section expands again on Show", page.is_visible("#vms-body"))
    check("collapse section: no console errors", not errors, "; ".join(errors)[:200])
    ctx.close()

    # 10. Storage empty message names the permission
    ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
    install_routes(page, overrides={"/api/storage": {"items": [], "message": "No storage is visible to this token. The token needs Datastore.Audit on /storage."}})
    page.goto(metrics_url)
    page.wait_for_selector("text=Datastore.Audit")
    check("empty storage names Datastore.Audit", "Datastore.Audit" in page.inner_text("#storage-body"))
    ctx.close()

    # 12. Unknown disk health is not shown as healthy; PASSED still is
    unknown = json.loads(json.dumps(S.DISKS))
    unknown[0]["health"] = "UNKNOWN"
    ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
    install_routes(page, overrides={"/api/disks": {"items": unknown}})
    page.goto(metrics_url)
    page.wait_for_selector("#disks-body tbody tr")
    unknown_cls = page.locator("#disks-body .badge", has_text="UNKNOWN").get_attribute("class") or ""
    passed_cls = page.locator("#disks-body .badge", has_text="PASSED").first.get_attribute("class") or ""
    check("UNKNOWN disk health has no green badge", "running" not in unknown_cls.split(), unknown_cls)
    check("PASSED disk health still shows green", "running" in passed_cls.split(), passed_cls)
    check("unknown health: no console errors", not errors, "; ".join(errors)[:200])
    ctx.close()

    # 13. Whole /api/containers failure keeps rows, marks them old, and says so
    ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
    install_routes(page)
    page.goto(metrics_url)
    wait_containers(page)
    install_routes(page, overrides={"/api/containers": (500, "container query failed")})
    page.evaluate("refreshAll()")
    page.wait_for_selector("#ct-notice .notice")
    check("containers failure keeps the old rows", page.locator("#ct-body tbody tr:not(.group-row)").count() == 4)
    check("containers failure marks rows old", page.locator("#ct-body tbody tr.old").count() == 4)
    check("containers failure says data is from an earlier time", "Showing data from" in page.inner_text("#ct-notice") and "No data yet" not in page.inner_text("#ct-notice"))
    check("containers failure adds Needs attention item", "Containers not refreshing" in box_items(page))
    ctx.close()


def cleanup_sample():
    """Clean-up candidates with sample names only: two hosts (one not checked) and a libvirt host."""
    def image(name, size, age, candidate, kept=False):
        return {"name": name, "size": size, "age_days": age, "candidate": candidate, "kept": kept}
    return {
        "generated_at": "2026-12-20T09:30:00Z", "old_days": 30, "keep": ["example-app"],
        "prune_note": "Weekly prune timer on the example host removes unused images older than 30 days.",
        "hosts": [
            {"host": "container-host-a", "host_ip": "192.0.2.10", "ok": True, "error": None,
             "images": [image("docker.io/example/app:1", 812_000_000, 74, True),
                        image("docker.io/example/web:2", 240_000_000, 3, False),
                        image("example-app:latest", 300_000_000, 5, False, kept=True)],
             "containers": [{"name": "old-worker", "state": "exited", "stopped_days": 41, "candidate": True, "kept": False},
                            {"name": "web", "state": "running", "stopped_days": None, "candidate": False, "kept": False}],
             "volumes": [{"name": "scratch-data", "kept": False, "candidate": True},
                         {"name": "app-data", "kept": False, "candidate": False}],
             "reclaimable": {"images": 1_052_000_000, "containers": 0, "volumes": None}},
            {"host": "container-host-b", "host_ip": "192.0.2.11", "ok": False,
             "error": "No answer in time. Check that the host is on and reachable.", "images": [], "containers": [], "volumes": [],
             "reclaimable": {}},
        ],
        "libvirt": {"ok": True, "error": None, "free_ram": 6_200_000_000,
                    "pools": [{"name": "default", "available": 120_000_000_000, "capacity": 500_000_000_000}],
                    "vms": [{"name": "vm_example_lab", "state": "shut off", "off_days": 62, "kept": False,
                             "disks": [{"target": "vda", "used": 18_000_000_000, "virtual": 40_000_000_000, "pool": "default"}],
                             "snapshots": [{"name": "before-upgrade", "age_days": 70}], "flags": ["shut off for 62 days"]}],
                    "orphans": [{"pool": "default", "name": "old-disk.qcow2", "allocation": 9_000_000_000, "candidate": True}]},
    }


def overview_shots(browser, url):
    """Project-overview screenshots, sample data only. Element shots, not full page, to keep the files small."""
    metrics_url = url + "#metrics"
    chores, calendar = family_sample()
    family = {"/api/chores": chores, "/api/calendar": calendar}

    for theme in ("dark", "light"):
        for width, height, touch, suffix in ((1280, 900, False, ""), (390, 844, True, "-phone")):
            ctx, page, errors = new_page(browser, width, height, theme=theme, touch=touch)
            install_routes(page, overrides=family)
            page.goto(url)
            page.wait_for_selector("#tab-family")
            page.click("#tab-family")
            page.wait_for_selector("#family-view .cal-grid")
            page.locator("#family-view .cal-day", has_text="22").locator(".cal-more").click()
            page.wait_for_selector("#family-view .cal-panel")
            page.locator("#family-view").screenshot(path=str(SHOTS / f"family-calendar{suffix}-{theme}.png"))
            if not suffix:
                page.locator("#family-view .subtabs button", has_text="Chores").click()
                page.wait_for_selector("#family-view .family-cards")
                page.locator("#family-view").screenshot(path=str(SHOTS / f"family-chores-{theme}.png"))
            ctx.close()

        for width, height, touch, suffix in ((1280, 900, False, ""), (390, 844, True, "-phone")):
            ctx, page, errors = new_page(browser, width, height, theme=theme, touch=touch)
            install_routes(page, overrides={"/api/cleanup": cleanup_sample()})
            page.goto(metrics_url)
            open_folded(page, "cleanup")
            page.click("#cu-check")
            page.wait_for_selector("#cu-body .cu-host")
            page.locator("#cleanup").screenshot(path=str(SHOTS / f"cleanup{suffix}-{theme}.png"))
            ctx.close()

        ctx, page, errors = new_page(browser, 1280, 900, theme=theme)
        install_routes(page)
        page.goto(metrics_url)
        page.wait_for_selector("text=vm_example_a", state="attached")
        open_folded(page, "vms")
        page.locator("#certificates").screenshot(path=str(SHOTS / f"certificates-{theme}.png"))
        page.locator("#vms").screenshot(path=str(SHOTS / f"vms-age-{theme}.png"))
        page.locator("#vms .head").screenshot(path=str(SHOTS / f"section-age-{theme}.png"))
        page.locator(".card.kpi.clickable", has_text="Host CPU").click()
        page.wait_for_selector("#history-modal:not([hidden]) .hchart")
        page.locator("#history-modal .modal").screenshot(path=str(SHOTS / f"history-host-{theme}.png"))
        page.keyboard.press("Escape")
        page.locator("#vms-body .card", has_text="vm_example_c").locator("h3").click()
        page.wait_for_selector("#history-modal:not([hidden]) .hchart")
        page.locator("#history-modal .modal").screenshot(path=str(SHOTS / f"history-vm-{theme}.png"))
        page.keyboard.press("Escape")
        ctx.close()

        ctx, page, errors = new_page(browser, 1280, 900, theme=theme)
        install_routes(page, overrides={"/api/vms": (403, "Proxmox accepted the token, but it lacks a permission")})
        page.goto(metrics_url)
        page.wait_for_selector("#vms .notice")
        page.locator("#vms").screenshot(path=str(SHOTS / f"error-cause-{theme}.png"))
        ctx.close()


def address_suggest_checks(browser, url):
    """Settings, card addresses: a bookmark address is offered only in an empty field, is saved only by the card's Save,
    and never replaces a set address. Sample data: 192.0.2.x and example.net only."""
    def field(key, label, value, suggested, secret_label):
        return {"key": key, "label": label, "group": "Cards", "kind": "text", "help": "", "value": value,
                "source": "changed here" if value else "not set", "env_value": "", "restart": False,
                "secret_label": secret_label, "suggested": suggested}
    items = [field("PLEX_URL", "Plex address", "", "http://192.0.2.20:32400", "Plex token"),
             field("SONARR_URL", "Sonarr address", "http://192.0.2.21:8989", "", "Sonarr API key"),
             field("RADARR_URL", "Radarr address", "", "", "Radarr API key"),
             field("SPEEDTEST_TRACKER_URL", "Speedtest Tracker address", "", "https://speed.example.net", "Speedtest Tracker token")]
    saved = []
    ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
    install_routes(page, overrides={
        "/api/config/settings": {"store_ok": True, "error": "", "items": items},
        "/api/config/secrets": {"store_ok": True, "error": "", "items": []},
        "/api/people": {"items": []},
        "/api/bookmarks/settings": {"revision": "sample-1", "data": {"groups": [], "services": [], "hosts": {}}, "view": {"groups": [], "services": []}},
    })

    def handle(route, request):
        path = urlparse(request.url).path
        body = request.post_data_json if request.post_data else None
        saved.append((request.method, path, body))
        key = path.rsplit("/", 1)[-1]
        item = next(i for i in items if i["key"] == key)
        return route.fulfill(json={"ok": True, "restart": False, "item": {**item, "value": body["value"], "source": "changed here", "suggested": ""}})

    page.route("**/api/config/settings/**", handle)
    page.goto(url + "#settings")
    settings_page(page, "services")
    plex = page.locator('[data-card="plex"]')
    use = plex.get_by_role("button", name="Use http://192.0.2.20:32400 for Plex address")
    use.wait_for()
    check("address suggest: an empty address shows the bookmark address, and says it is not saved yet",
          "Bookmark address: http://192.0.2.20:32400. Not saved until you press Save." in plex.inner_text())
    check("address suggest: a set address shows no suggestion", "Bookmark address" not in page.locator('[data-card="sonarr"]').inner_text()
          and page.locator('[data-card="sonarr"]').get_by_label("Sonarr address", exact=True).input_value() == "http://192.0.2.21:8989")
    check("address suggest: an empty address with no usable bookmark shows nothing", "Bookmark address" not in page.locator('[data-card="radarr"]').inner_text())
    check("address suggest: the suggestion is shown on its own line in the card", page.locator('[data-card="speedtracker"]', has_text="https://speed.example.net").count() == 1)
    use.click()
    check("address suggest: Use this address only fills the field", plex.get_by_label("Plex address", exact=True).input_value() == "http://192.0.2.20:32400"
          and not saved and "Bookmark address" not in plex.inner_text())
    plex.get_by_role("button", name="Save address (Plex)").click()
    page.wait_for_timeout(400)
    check("address suggest: the card's Save is what saves it, once, with the suggested address",
          saved == [("PUT", "/api/config/settings/PLEX_URL", {"value": "http://192.0.2.20:32400"})], str(saved))
    check("address suggest: no console errors", not errors, "; ".join(errors[:2]))
    ctx.close()
    ctx, page, errors = new_page(browser, 390, 844, theme="dark")
    install_routes(page, overrides={"/api/config/settings": {"store_ok": True, "error": "", "items": items},
                                    "/api/config/secrets": {"store_ok": True, "error": "", "items": []}, "/api/people": {"items": []},
                                    "/api/bookmarks/settings": {"revision": "sample-1", "data": {"groups": [], "services": [], "hosts": {}}, "view": {"groups": [], "services": []}}})
    page.goto(url + "#settings")
    settings_page(page, "services")
    page.locator('[data-card="plex"]').get_by_role("button", name="Use http://192.0.2.20:32400 for Plex address").wait_for()
    check("address suggest phone: the suggestion and its button fit the width", overflow_of(page) <= 0, f"overflow {overflow_of(page)}px")
    ctx.close()


def tokens_checks(browser, url):
    """Settings tab, write-only tokens: the field starts empty, a saved value is never shown, a test keeps the draft."""
    token = "sample-token-0192-0000-0000-000000000001"
    items = [{"key": "PVE_TOKEN_SECRET", "label": "Proxmox token secret", "help": "Only the secret.", "set": True,
              "source": "set here", "updated_by": "Owner", "updated_at": "2026-12-22T10:30:00+00:00"},
             {"key": "HA_TOKEN", "label": "Home Assistant token", "help": "A long-lived token.", "set": False,
              "source": "not set", "updated_by": "", "updated_at": ""}]
    sent = []
    ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
    install_routes(page, overrides={
        "/api/config/settings": {"store_ok": True, "error": "", "items": []},
        "/api/config/secrets": {"store_ok": True, "error": "", "items": items},
        "/api/people": {"items": []},
    })

    def handle(route, request):
        body = request.post_data_json if request.post_data else None
        path = urlparse(request.url).path
        sent.append((request.method, path, body))
        if path.endswith("/test"):
            return route.fulfill(json={"ok": True, "message": "Proxmox accepted this token. Save it to use it."})
        if request.method == "DELETE":
            return route.fulfill(json={"ok": True, "item": {**items[0], "set": False, "source": "not set"}})
        return route.fulfill(json={"ok": True, "item": {**items[0], "updated_by": "Owner", "updated_at": "2026-12-22T11:00:00+00:00"}})

    page.route("**/api/config/secrets/**", handle)
    page.goto(url + "#settings")
    settings_page(page, "proxmox")
    field = page.get_by_label("New Proxmox token secret")
    replace = page.get_by_role("button", name="Replace Proxmox token secret")
    replace.wait_for()
    check("tokens: a saved token shows as set, with no field until asked", field.count() == 0)
    replace.click()
    check("tokens: the field is a password box and starts empty", field.get_attribute("type") == "password" and field.input_value() == "")
    check("tokens: the status says who set it, not the value", "changed by Owner" in page.locator(".cfg-row", has_text="Proxmox token secret").inner_text()
          and token not in page.content())
    field.fill(token)
    page.get_by_role("button", name="Test Proxmox token secret").click()
    page.wait_for_function("document.querySelector('[role=status]:not(#alert-strip)')?.textContent.includes('accepted this token')")
    check("tokens: a test sends the value once and keeps the draft", any(m == "POST" and p.endswith("/test") and b == {"value": token} for m, p, b in sent)
          and field.input_value() == token)
    page.get_by_role("button", name="Save Proxmox token secret").click()
    page.wait_for_function("document.querySelector('[role=status]:not(#alert-strip)')?.textContent.includes('not shown again')")
    check("tokens: after a save the field is empty and the value is not on the page",
          field.count() == 0 and token not in page.content() and any(m == "PUT" and b == {"value": token} for m, p, b in sent))
    page.get_by_role("button", name="Clear saved Proxmox token secret").click()
    check("tokens: clearing asks first", page.is_visible("#confirm-modal") and not any(m == "DELETE" for m, p, b in sent))
    page.click("#confirm-ok")
    page.wait_for_function("document.querySelector('[role=status]:not(#alert-strip)')?.textContent.includes('removed')")
    check("tokens: remove sends a delete", any(m == "DELETE" for m, p, b in sent))
    ctx.close()

    ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
    install_routes(page, overrides={
        "/api/session": {"setup_needed": False, "person": {"id": "p1", "name": "Owner", "role": "admin"}},
        "/api/config/settings": {"store_ok": True, "error": "", "items": []},
        "/api/config/secrets": {"store_ok": True, "error": "", "items": items},
        "/api/people": {"items": []},
    })
    page.goto(url + "#settings")
    settings_page(page, "proxmox")
    page.get_by_role("button", name="Replace Proxmox token secret").click()
    page.get_by_label("New Proxmox token secret").fill(token)
    page.click("#person-button")
    page.wait_for_selector("#signin-dialog[open]")
    page.keyboard.press("Escape")
    settings_page(page, "proxmox")
    page.get_by_role("button", name="Replace Proxmox token secret").wait_for()
    check("tokens: a typed, unsaved secret is forgotten on sign-out", page.get_by_label("New Proxmox token secret").count() == 0)
    ctx.close()


def fallback_checks(browser, url):
    """Fallback addresses: the info button shows one, and the switch opens it instead. Sample addresses only."""
    data = json.loads(json.dumps(BOOKMARKS))
    first = data["groups"][0]["links"][0]
    first["fallback"] = "https://192.0.2.10:8443"
    name = first["name"]
    ctx, page, errors = new_page(browser, 1280, 900, theme="light")
    install_routes(page, overrides={"/api/bookmarks": data})
    page.goto(url)
    page.wait_for_selector("a.tile")
    card = page.locator(".tile-wrap.fb", has_text=name)
    check("fallback: the info button is on the link with a fallback only", card.count() == 1 and page.locator(".tile-wrap.fb").count() == 1)
    own = first["url"] if first["url"].count("/") > 2 else first["url"] + "/"
    check("fallback: the link opens its own address by default", card.locator("a.tile").get_attribute("href") == own)
    card.locator("button.info").click()
    check("fallback: the info button shows the fallback address", "192.0.2.10:8443" in card.locator(".addrpop").inner_text())
    page.keyboard.press("Escape")
    page.locator("#use-fallback").check()
    check("fallback: the switch opens the fallback address", card.locator("a.tile").get_attribute("href") == "https://192.0.2.10:8443/")
    check("fallback: the choice is kept in this browser", page.evaluate("localStorage.getItem('homelab_fallback')") == "1")
    page.reload()
    page.wait_for_selector("a.tile")
    check("fallback: the switch is still on after a reload", page.locator("#use-fallback").is_checked())
    ctx.close()


def service_trend_checks(browser, url):
    """Trend lines (#144): a dashed line through the kept readings on the NZBGet, speed test, Sonarr and Radarr and Calibre
    cards; fewer than two readings says so instead of drawing a flat line. Sample data only (192.0.2.x)."""
    now = int(time.time())
    nzb = {"ok": True, "stale": False, "error": None, "download_mbps": 12.5, "queue_items": 3, "remaining_mb": 1200,
           "total_mb": 2000, "time_left_s": 96, "paused": False, "at": now}
    arr_rows = [
        {"name": "Sonarr", "ok": True, "stale": False, "error": None, "queued": 11, "stuck": 10, "imported_recent": 18, "missing": 534, "warnings": 0, "at": now},
        {"name": "Radarr", "ok": True, "stale": False, "error": None, "queued": 0, "stuck": 0, "imported_recent": 5, "missing": 62, "warnings": 2, "at": now},
    ]
    calibre = {"ok": True, "stale": False, "error": None, "books": 515, "at": now, "recent": []}
    speed = {"configured": True, "url": "https://192.0.2.70", "plan": {"down_mbps": 100, "up_mbps": None},
             "row": {"ok": True, "stale": False, "error": None, "state": "ok", "download_mbps": 32.75, "upload_mbps": 105.39,
                     "ping_ms": 29, "ran_at": "2026-12-23 10:00", "status": "completed", "old": False, "at": now}}
    normal = {"/api/nzbget": {"configured": True, "row": nzb}, "/api/arr": {"configured": True, "rows": arr_rows},
              "/api/calibre": {"configured": True, "row": calibre}, "/api/speedtest-tracker": speed}
    kept = {"keep_days": 30, "sample_minutes": 5, "series": {
        "nzbget_mbps": {"label": "NZBGet download speed", "points": [[now - 7200, 4.0], [now - 3600, 9.5], [now - 300, 12.5]]},
        "speed_down_mbps": {"label": "Download speed tests", "points": [[now - 86400, 180], [now - 43200, 240], [now - 3600, 32.75]]},
        "arr_imports_sonarr": {"label": "Sonarr imports", "points": [[now - 3600, 12], [now - 300, 18]]},
        "arr_imports_radarr": {"label": "Radarr imports", "points": []},
        "calibre_books": {"label": "Books in the library", "points": [[now - 86400, 510], [now - 300, 515]]},
    }}
    empty = {"keep_days": 30, "sample_minutes": 5, "series": {k: {"label": v["label"], "points": []} for k, v in kept["series"].items()}}

    ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
    install_routes(page, overrides={**normal, "/api/service-history": kept})
    page.goto(url + "#services")
    page.wait_for_selector("#nzbget polyline")
    for area, label in (("#nzbget", "NZBGet"), ("#speedtracker", "Internet"), ("#calibre", "Calibre")):
        check(f"trends: {label} card draws a dashed line from the kept readings",
              page.locator(f"{area} .svc-trend polyline.svc-trend-line").count() == 1
              and page.locator(f"{area} .svc-trend-none").count() == 0)
    check("trends: Sonarr with two readings gets a line, Radarr with none says so",
          page.locator('#sonarr .pihole-card polyline').count() == 1
          and page.locator('#radarr .pihole-card .svc-trend-none', has_text="Needs stored history").count() == 1)
    check("trends: the line's dashes are set in the stylesheet",
          page.evaluate("getComputedStyle(document.querySelector('#nzbget .svc-trend polyline')).strokeDasharray") not in ("none", ""))
    check("trends: the line says how many readings it is drawn from", "3 saved readings" in page.inner_text("#nzbget"))
    check("trends: Calibre says how much the library grew", "Library grew by 5 over the kept readings" in page.inner_text("#calibre"))
    check("trends: one line per card", page.locator("#nzbget .svc-trend svg").count() == 1)
    check("trends: no console errors", not errors, "; ".join(errors)[:200])
    ctx.close()

    ctx, page, errors = new_page(browser, 390, 844, theme="dark")
    install_routes(page, overrides={**normal, "/api/service-history": kept})
    page.goto(url + "#services")
    page.wait_for_selector("#nzbget polyline")
    check("trends phone: no horizontal page overflow", overflow_of(page) <= 0, f"overflow {overflow_of(page)}px")
    check("trends phone: no console errors", not errors, "; ".join(errors)[:200])
    ctx.close()

    ctx, page, errors = new_page(browser, 1280, 900, theme="light")
    install_routes(page, overrides={**normal, "/api/service-history": empty})
    page.goto(url + "#services")
    page.wait_for_selector("#nzbget:visible")
    page.wait_for_selector("#nzbget .svc-trend-none")
    check("trends empty: no line is drawn, and each card says it needs stored history",
          page.locator("#services-view polyline").count() == 0
          and page.locator("#services-view .svc-trend-none", has_text="Needs stored history").count() == 5,
          f"lines {page.locator('#services-view polyline').count()}, notes {page.locator('#services-view .svc-trend-none').count()}")
    check("trends empty: the cards keep their live figures", "12.5 MB/s" in page.inner_text("#nzbget") and "515 books" in page.inner_text("#calibre"))
    check("trends empty: no console errors", not errors, "; ".join(errors)[:200])
    ctx.close()


def trend_switch_checks(browser, url):
    """Trend lines switch (#162): on by default, off hides every trend line and its text, the choice is kept on this
    device across a reload, and the switch works from the keyboard and on a phone. Sample data only (192.0.2.x)."""
    now = int(time.time())
    nzb = {"ok": True, "stale": False, "error": None, "download_mbps": 12.5, "queue_items": 3, "remaining_mb": 1200,
           "total_mb": 2000, "time_left_s": 96, "paused": False, "at": now}
    calibre = {"ok": True, "stale": False, "error": None, "books": 515, "at": now, "recent": []}
    arr_rows = [{"name": "Sonarr", "ok": True, "stale": False, "error": None, "queued": 11, "stuck": 10, "imported_recent": 18,
                 "missing": 534, "warnings": 0, "at": now}]
    speed = {"configured": True, "url": "https://192.0.2.70", "plan": {"down_mbps": None, "up_mbps": None},
             "row": {"ok": True, "stale": False, "error": None, "state": "ok", "download_mbps": 32.75, "upload_mbps": 105.39,
                     "ping_ms": 29, "ran_at": "2026-12-23 10:00", "status": "completed", "old": False, "at": now}}
    kept = {"keep_days": 30, "sample_minutes": 5, "series": {
        "nzbget_mbps": {"label": "NZBGet download speed", "points": [[now - 3600, 9.5], [now - 300, 12.5]]},
        "speed_down_mbps": {"label": "Download speed tests", "points": [[now - 43200, 240], [now - 3600, 32.75]]},
        "arr_imports_sonarr": {"label": "Sonarr imports", "points": [[now - 3600, 12], [now - 300, 18]]},
        "arr_imports_radarr": {"label": "Radarr imports", "points": []},
        "calibre_books": {"label": "Books in the library", "points": [[now - 86400, 510], [now - 300, 515]]},
    }}
    overrides = {"/api/nzbget": {"configured": True, "row": nzb}, "/api/arr": {"configured": True, "rows": arr_rows},
                 "/api/calibre": {"configured": True, "row": calibre}, "/api/speedtest-tracker": speed,
                 "/api/service-history": kept}

    ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
    install_routes(page, overrides=overrides)
    page.goto(url + "#services")
    page.wait_for_selector("#nzbget polyline")
    sw = page.locator("#trend-switch")
    check("trend switch: on by default, with its state in words and aria-checked",
          sw.get_attribute("aria-checked") == "true" and "Trend lines: on" in sw.inner_text())
    sw.click()
    check("trend switch: off hides every trend line and its text",
          sw.get_attribute("aria-checked") == "false" and "Trend lines: off" in sw.inner_text()
          and page.locator("#services-view polyline").count() == 0 and page.locator("#services-view .svc-trend").count() == 0
          and "Library grew" not in page.inner_text("#calibre") and "Needs stored history" not in page.inner_text("#services-view"))
    check("trend switch: off keeps the live figures", "12.5 MB/s" in page.inner_text("#nzbget") and "515 books" in page.inner_text("#calibre"))
    page.reload()
    page.wait_for_selector("#nzbget:visible")
    page.wait_for_timeout(300)
    check("trend switch: still off after a reload", page.get_attribute("#trend-switch", "aria-checked") == "false"
          and page.locator("#services-view polyline").count() == 0)
    page.focus("#trend-switch")
    page.keyboard.press("Space")
    page.wait_for_selector("#nzbget polyline")
    check("trend switch: Space from the keyboard turns the lines back on",
          page.get_attribute("#trend-switch", "aria-checked") == "true" and page.locator("#services-view polyline").count() >= 3)
    check("trend switch: the Calibre growth line is back", "Library grew by 5" in page.inner_text("#calibre"))
    check("trend switch: no console errors", not errors, "; ".join(errors)[:200])
    ctx.close()

    ctx, page, errors = new_page(browser, 390, 844, theme="dark")
    install_routes(page, overrides=overrides)
    page.goto(url + "#services")
    page.wait_for_selector("#trend-switch")
    box = page.locator("#trend-switch").bounding_box()
    check("trend switch phone: the switch is at least 44 px tall", box is not None and box["height"] >= 44, str(box))
    check("trend switch phone: no horizontal page overflow", overflow_of(page) <= 0, f"overflow {overflow_of(page)}px")
    check("trend switch phone: no console errors", not errors, "; ".join(errors)[:200])
    ctx.close()


def backup_restore_checks(browser, web_url):
    """#170: Settings, Clean-up and backups: download link, preview of a chosen file, restore only after the
    confirm box, and a damaged file that changes nothing. Real server, sample data, temporary folder."""
    import backup_archive
    site = RealApp()
    chores = pathlib.Path(site.folder.name) / "chores.json"
    chores.write_text(json.dumps({"version": 1, "chores": [{"id": "c1", "title": "Sample chore", "person_id": "p1", "points": 1,
                                                          "due": None, "repeat": "weekly", "start": "2026-12-01", "done": {}}]}), encoding="utf-8")
    sample_zip = pathlib.Path(site.folder.name) / "sample-backup.zip"
    def _chore(cid, title):  # every field the chore store reads, so /api/chores can still list the restored file
        return {"id": cid, "title": title, "person_id": "p1", "points": 1, "due": None, "repeat": "weekly",
                "start": "2026-12-01", "done": {}}
    sample_zip.write_bytes(backup_archive.build({"chores.json": json.dumps({"version": 1, "chores": [_chore("c2", "Restored chore"), _chore("c3", "Second")]}).encode()}, {}))
    bad_file = pathlib.Path(site.folder.name) / "photo.zip"
    bad_file.write_bytes(b"this is not a backup archive")
    ctx, page, errors = signed_in_page(site, browser, 1280, 900, theme="dark")
    page.goto(site.url + "#settings")
    page.locator('[data-page="advanced"]').click()
    page.wait_for_selector("#data-backup")
    href = page.get_attribute("#data-backup a[download]", "href")
    check("backup: the download link points at the archive", href == "/api/backup/download", str(href))
    page.set_input_files("#backup-file", str(sample_zip))
    page.wait_for_selector("#backup-preview table")
    preview = page.inner_text("#backup-preview")
    check("backup: the preview lists the data and says what restore replaces",
          "Chores" in preview and "Restore replaces" in preview and "Settings (shown only, not restored)" in preview, preview[:200])
    check("backup: restore stays disabled until the confirm box is ticked",
          page.is_disabled("#backup-go") and not chores.read_text(encoding="utf-8").count("Restored chore"))
    page.check("#backup-confirm")
    page.click("#backup-go")
    page.wait_for_selector("#backup-preview [role=status]")
    check("backup: the restored file is on disk, and the page says the tokens must be entered again",
          "Restored chore" in chores.read_text(encoding="utf-8") and "Enter them again" in page.inner_text("#backup-preview"),
          page.inner_text("#backup-preview")[:200])
    page.set_input_files("#backup-file", str(bad_file))
    page.wait_for_selector("#backup-preview [role=alert]")
    check("backup: a damaged file says so and changes nothing",
          "not a dashboard backup" in page.inner_text("#backup-preview") or "not recognised" in page.inner_text("#backup-preview"),
          page.inner_text("#backup-preview")[:200])
    # This test app has no Proxmox host, so its host, VM, disk, storage and backup reads answer 503. Only those are allowed.
    # The damaged-file step is refused with a 400 on purpose, so that status is expected here too.
    other = [e for e in errors if "503 (Service Unavailable)" not in e and "status of 400" not in e]
    check("backup: no console errors except the expected 503s and the refused damaged file", not other, "; ".join(other)[:200])
    ctx.close()
def pihole_pair_checks(browser, url):
    """#169: the Pi-hole pair check (read only): answering or not, the differences under Needs attention,
    a Pi-hole with no token shown as not checked (never as agreeing), and the phone width. Sample data only."""
    def fig(name, blocked, total, up=True, stale=False):
        return {"name": name, "ok": True, "stale": stale, "error": None, "blocked_today": blocked, "total_queries": total,
                "dns_up": up, "at": 1798000000}
    main_row, backup_row = fig("main", 310, 1200), fig("backup", 280, 1100)
    differs = {"hosts": [main_row, backup_row], "pair": {"hosts": [
        {"name": "main", "address": "http://192.0.2.5", "answers": True, "checked": True,
         "figures": {"blocklist": 412300, "version": "v6.1", "local_records": 24}},
        {"name": "backup", "address": "http://192.0.2.6", "answers": False, "checked": True,
         "figures": {"blocklist": 398100, "version": "v6.0", "local_records": 24}}],
        "differences": [
            {"item": "Blocklist size", "values": {"main": 412300, "backup": 398100}},
            {"item": "Version", "values": {"main": "v6.1", "backup": "v6.0"}},
            {"item": "DNS question", "values": {"main": "Answering", "backup": "Not answering"}}]}}
    no_token = {"hosts": [main_row], "pair": {"hosts": [
        {"name": "main", "address": "http://192.0.2.5", "answers": True, "checked": True,
         "figures": {"blocklist": 412300, "version": "v6.1", "local_records": 24}},
        {"name": "backup", "address": "http://192.0.2.6", "answers": True, "checked": False, "figures": None}],
        "differences": [
            {"item": "Blocklist size", "values": {"main": 412300, "backup": "not checked"}},
            {"item": "Version", "values": {"main": "v6.1", "backup": "not checked"}},
            {"item": "Local DNS records", "values": {"main": 24, "backup": "not checked"}}]}}
    agree = {"hosts": [main_row, backup_row], "pair": {"hosts": [
        {"name": "main", "address": "http://192.0.2.5", "answers": True, "checked": True,
         "figures": {"blocklist": 412300, "version": "v6.1", "local_records": 24}},
        {"name": "backup", "address": "http://192.0.2.6", "answers": True, "checked": True,
         "figures": {"blocklist": 412300, "version": "v6.1", "local_records": 24}}],
        "differences": []}}
    for name, width, reply in (("pihole-differs", 1280, differs), ("pihole-phone", 390, differs),
                               ("pihole-no-token", 1280, no_token), ("pihole-agree", 1280, agree)):
        ctx, page, errors = new_page(browser, width, 900, theme="dark")
        install_routes(page, overrides={"/api/pihole": reply})
        page.goto(url + "#services")
        page.wait_for_selector("#pihole:not([hidden])")
        body = page.inner_text("#pihole")
        if name == "pihole-differs":
            check(f"{name}: each Pi-hole says whether its DNS question was answered",
                  "DNS question: Answering" in body and "DNS question: Not answering" in body, body[:300])
            check(f"{name}: the differences sit under Needs attention in a table",
                  "Needs attention" in body and page.locator("#pihole table.pihole-diff tbody tr").count() == 3)
            check(f"{name}: the blocklist sizes are shown side by side",
                  "412300" in body and "398100" in body and "6.1" in body and "6.0" in body)
        if name == "pihole-phone":
            check(f"{name}: no horizontal page overflow", overflow_of(page) <= 0, f"overflow {overflow_of(page)}px")
            check(f"{name}: no console errors", not errors, "; ".join(errors)[:200])
        if name == "pihole-no-token":
            check(f"{name}: a Pi-hole with no token is shown as not checked, not as agreeing",
                  "not checked: no token set" in body and page.locator("#pihole table.pihole-diff td", has_text="not checked").count() == 3
                  and "The configured Pi-holes agree" not in body, body[:300])
        if name == "pihole-agree":
            check(f"{name}: the pair is said to agree when every figure matches",
                  "The configured Pi-holes agree" in body and page.locator("#pihole table.pihole-diff").count() == 0, body[:300])
        ctx.close()


def newest_card_checks(browser, url):
    """Issue #185 (desktop): the filter sits in the Infrastructure row, one "not configured" line names the shared cause,
    the status pill says which sections are old, and the containers table keeps State inside its box on a phone."""
    not_set = "Proxmox is not configured (see .env.example)"
    errors = {k: (503, not_set) for k in ("/api/host", "/api/vms", "/api/disks", "/api/storage", "/api/containers")}
    ctx, page, console = new_page(browser, 1280, 900, theme="dark")
    install_routes(page, overrides=errors)
    page.goto(url + "#infrastructure")
    page.wait_for_function("document.querySelector('#status-text').textContent.trim() !== 'Loading…'")
    filter_home = page.evaluate("(() => { const f = document.getElementById('filter'); const n = f && f.closest('nav'); return n ? n.getAttribute('aria-label') : null; })()")
    check("#185 desktop: the filter is in the Infrastructure row, not the header tools", filter_home == "Sections", f"nav {filter_home}")
    body = page.inner_text("body")
    check("#185 desktop: 'Proxmox is not configured' is said once on the page", body.count("Proxmox is not configured") == 1, f"{body.count('Proxmox is not configured')} times")
    check("#185 desktop: sections say 'Not configured' briefly", page.locator("#vms-notice", has_text="Not configured").count() == 1 and page.locator("#ct-notice", has_text="Not configured").count() == 1)
    attn = box_items(page)
    check("#185 desktop: one shared cause, the failed sections are named together", "Containers" in attn and "VMs" in attn and attn.count("not refreshing") == 1, attn[:160])
    status = page.inner_text("#status-text")
    check("#185 desktop: the pill names the old sections", status.startswith("Partly old: Proxmox host, VMs") and status.endswith("+3"), status)
    check("#185 desktop: no console errors besides the unset Proxmox reads", all("not configured" in e or "503" in e for e in console) or not console, "; ".join(console[:2]))
    ctx.close()
    ctx, page, console = new_page(browser, 390, 844, theme="dark")
    install_routes(page)
    page.goto(url + "#infrastructure")
    wait_containers(page)
    wrap = page.locator("#ct-body .table-wrap").bounding_box()
    state = page.locator("#ct-body tbody tr:not(.group-row)").first.locator("td[data-label=State]").bounding_box()
    inside = bool(wrap) and bool(state) and state["x"] >= wrap["x"] - 1 and state["x"] + state["width"] <= wrap["x"] + wrap["width"] + 1
    check("#185 phone 390px: the State column stays inside the containers box", inside, f"wrap {wrap and round(wrap['x'])} state {state and round(state['x'])}")
    check("#185 phone 390px: no horizontal page overflow", overflow_of(page) <= 0, f"overflow {overflow_of(page)}px")
    ctx.close()


def restore_test_checks(browser, url):
    """Issue #133 step 1: each backup job shows its last restore test in words (tested, method only, due, failed, never),
    and a grouped job's items show theirs. Sample data only; the payload has the shape the API gives."""
    def rec(state, label, detail=""):
        return {"state": state, "label": label, "age": None, "detail": detail}
    def job(name, restore, **more):
        return {"name": name, "kind": "backup", "source": None, "what": "Sample job.", "runs_on": "services host", "schedule": "Daily 03:50",
                "destination": "NAS backup share", "note": "", "items": [], "state": "ok", "words": "OK", "age": 3600,
                "result": "1.2 GB copied", "restore": restore, **more}
    group = {"name": "Weekly tidy-up", "kind": "backup", "source": None, "what": "Sample job.", "runs_on": "services host", "schedule": "Sunday 05:00",
             "destination": "NAS backup share", "note": "", "state": "ok", "words": "OK: 2 of 2", "age": 7200, "result": "", "restore": rec("due", "Restore test due, last 100 days ago"),
             "items": [{"name": "Old logs", "schedule": "Sunday 05:00", "note": "", "state": "ok", "words": "OK", "result": "done", "age": 7200,
                        "restore": rec("due", "Restore test due, last 100 days ago")},
                       {"name": "Temporary files", "schedule": "Sunday 05:00", "note": "", "state": "ok", "words": "OK", "result": "done", "age": 7200,
                        "restore": rec("tested", "Restore tested 3 days ago")}]}
    listed = [job("Photo library backup", rec("tested", "Restore tested 3 days ago", "25 tables, 0 errors")),
              job("Proxy config backup", rec("method", "Method tested only, 3 days ago")),
              job("VM backups", rec("due", "Restore test due, last 100 days ago")),
              job("Health checks", rec("failed", "Restore test failed 2 days ago")),
              job("Mail archive", rec("never", "Never tested")), group]
    expect = {"Photo library backup": ("tested", "Restore tested 3 days ago"), "Proxy config backup": ("method", "Method tested only, 3 days ago"),
              "VM backups": ("due", "Restore test due, last 100 days ago"), "Health checks": ("failed", "Restore test failed 2 days ago"),
              "Mail archive": ("never", "Never tested")}
    for width, theme in ((1280, "dark"), (390, "light")):
        ctx, page, errors = new_page(browser, width, 900, theme=theme)
        install_routes(page, overrides={"/api/jobs": {"configured": True, "error": None, "jobs": listed}})
        page.goto(url + "#backups")
        page.wait_for_selector("article.job", state="attached")
        for name, (state, label) in expect.items():
            card = page.locator("article.job", has_text=name).first
            got = card.locator("p.restore").first
            ok = got.count() == 1 and got.get_attribute("class") == f"restore {state}" and label in got.inner_text()
            check(f"restore {width}px: {name} says '{label}'", ok, got.inner_text() if got.count() else "no line")
        grouped = page.locator("article.job", has_text="Weekly tidy-up").first
        items = grouped.inner_text()
        check(f"restore {width}px: a group's items each say their restore test", "Restore test due, last 100 days ago" in items and "Restore tested 3 days ago" in items, items[-200:])
        check(f"restore {width}px: no horizontal page overflow", overflow_of(page) <= 0, f"overflow {overflow_of(page)}px")
        check(f"restore {width}px: no console errors", not errors, "; ".join(errors)[:200])
        ctx.close()


def restore_record_checks(browser, url):
    """Issue #133 step 3: 'Record a test' on a backup card opens a form; the name shown on the card is the one that saved it.
    Sample data only. The API is mocked here; the rules are checked in tests/test_restore_tests.py."""
    def rec(state, label, detail="", by=""):
        return {"state": state, "label": label, "age": None, "detail": detail, "by": by}
    def job(name, restore, **more):
        return {"name": name, "kind": "backup", "source": None, "what": "Sample job.", "runs_on": "services host", "schedule": "Daily 03:50",
                "destination": "NAS backup share", "note": "", "items": [], "state": "ok", "words": "OK", "age": 3600,
                "result": "1.2 GB copied", "restore": restore, **more}
    group = job("Weekly tidy-up", rec("never", "Never tested"), words="OK: 2 of 2", items=[
        {"name": "Old logs", "schedule": "Sunday 05:00", "note": "", "state": "ok", "words": "OK", "result": "done", "age": 7200, "restore": rec("never", "Never tested")},
        {"name": "Temporary files", "schedule": "Sunday 05:00", "note": "", "state": "ok", "words": "OK", "result": "done", "age": 7200, "restore": rec("tested", "Restore tested 3 days ago", "", "Sam")}])
    listed = [job("Photo library backup", rec("tested", "Restore tested 3 days ago", "", "Sam")), job("Mail archive", rec("unread", "Restore test not read")), group]
    reply = {"configured": True, "error": None, "jobs": listed}
    for width, theme in ((1280, "dark"), (390, "light")):
        ctx, page, errors = new_page(browser, width, 900, theme=theme)
        posts = []
        install_routes(page, overrides={"/api/jobs": reply}, actions=posts)
        page.goto(url + "#backups")
        page.wait_for_selector("article.job", state="attached")
        card = page.locator("article.job", has_text="Photo library backup").first
        check(f"record {width}px: the card names who recorded the test", "by Sam" in card.inner_text(), card.inner_text()[-160:])
        unread = page.locator("article.job", has_text="Mail archive").first.locator("p.restore").first
        check(f"record {width}px: an unreadable record says 'not read', not 'never tested'", unread.get_attribute("class") == "restore unread" and "Restore test not read" in unread.inner_text(), unread.inner_text())
        card.locator("button", has_text="Record a test").click()
        page.wait_for_selector("#restore-test-dialog[open] [data-testid=restore-test-form]")
        box = page.locator("#restore-test-dialog").bounding_box()
        check(f"record {width}px: the form fits the screen", box is not None and box["width"] <= width, str(box))
        today = page.locator("#restore-date").get_attribute("max")
        check(f"record {width}px: the date cannot be later than today", today and page.locator("#restore-date").input_value() == today, str(today))
        page.select_option("#restore-result", "failed")
        page.fill("#restore-note", "Sample note")
        page.locator("#restore-test-dialog button[type=submit]").click()
        page.wait_for_function("!document.getElementById('restore-test-dialog').open")
        saved = [body for method, path, body in posts if path == "/api/jobs/restore-test"]
        check(f"record {width}px: the form sends the job, date, result, copy and note only",
              len(saved) == 1 and saved[0] == {"job": "Photo library backup", "date": today, "result": "failed", "copy": "stored", "note": "Sample note"}, str(saved))
        check(f"record {width}px: no overflow", overflow_of(page) <= 0, f"overflow {overflow_of(page)}px")
        check(f"record {width}px: no console errors", not errors, "; ".join(errors)[:200])
        ctx.close()
    # A grouped job records a test for one item; a refusal from the server is shown in the form and nothing closes.
    ctx, page, errors = new_page(browser, 1280, 900, theme="dark")
    posts = []
    install_routes(page, overrides={"/api/jobs": reply}, actions=posts)
    sent = []

    def refuse(route):
        sent.append(route.request.post_data_json)
        route.fulfill(status=422, json={"detail": "The date is in the future. Nothing was saved."})
    page.route("**/api/jobs/restore-test", refuse)
    page.goto(url + "#backups")
    page.wait_for_selector("article.job", state="attached")
    page.locator("article.job", has_text="Weekly tidy-up").first.locator("button", has_text="Record a test").click()
    page.wait_for_selector("#restore-test-dialog[open] [data-testid=restore-test-form]")
    options = page.locator("#restore-item option").all_inner_texts()
    check("record group: the form asks which item was tested", options == ["Old logs", "Temporary files"], str(options))
    page.locator("#restore-item").select_option("Old logs")
    page.locator("#restore-test-dialog button[type=submit]").click()
    page.wait_for_selector("[data-testid=restore-test-error]:not(:empty)")
    check("record group: the server's refusal is shown and the form stays open",
          "Nothing was saved" in page.locator("[data-testid=restore-test-error]").inner_text() and page.locator("#restore-test-dialog").evaluate("d => d.open"),
          page.locator("[data-testid=restore-test-error]").inner_text())
    check("record group: the item sent is the one chosen", len(sent) == 1 and sent[0].get("item") == "Old logs" and sent[0].get("job") == "Weekly tidy-up", str(sent))
    # The refusal above is answered with a 422 on purpose; the browser logs that response as an error. Only other errors count.
    unexpected = [text for text in errors if "status of 422" not in text]
    check("record group: no console errors except the refusal's own 422 log", not unexpected, "; ".join(unexpected)[:200])
    ctx.close()


def phone_title_checks(browser, url):
    """Issue #185 (phone): a service card title stays on one line; its buttons drop to their own row.
    Sample data only: the Internet outages card is shown in its 'Off by default' state."""
    ctx, page, console = new_page(browser, 390, 844, theme="dark")
    install_routes(page)
    page.goto(url + "#services")
    page.wait_for_selector("#internet", state="attached")
    page.evaluate("() => { document.getElementById('internet').hidden = false; }")
    page.wait_for_timeout(300)
    title = page.locator("#internet > .head h2").bounding_box()
    buttons = page.locator("#internet > .head button").all()
    tops = [b.bounding_box()["y"] for b in buttons] if buttons else []
    check("#185 phone 390px: 'Internet outages' title is one line", bool(title) and title["height"] < 30, f"height {title and round(title['height'])}px")
    check("#185 phone 390px: the card buttons sit below the title, not beside it", bool(title) and bool(tops) and all(y > title["y"] + title["height"] - 1 for y in tops), f"title {title and round(title['y'])}, buttons {[round(y) for y in tops]}")
    check("#185 phone 390px: no horizontal page overflow (title row)", overflow_of(page) <= 0, f"overflow {overflow_of(page)}px")
    ctx.close()
    ctx, page, console = new_page(browser, 390, 844, theme="dark")
    install_routes(page)
    page.goto(url + "#metrics")
    page.wait_for_selector("#ct-body p.ct-note", state="attached")
    more = page.locator("#ct-body p.ct-note > button", has_text="Show all").first.bounding_box()
    check("#185 phone 390px: 'Show all' is a 44px target with space above it", bool(more) and more["height"] >= 43, f"height {more and round(more['height'])}px")
    ctx.close()


def review_fault_checks(browser, url):
    """Issue #185 rest (review of c3fe4cd): host health name and pill keep a gap, the outage 'Down for' value
    stays on one line, and a 'Last outage' older than two days reads in days. Sample data only (example.net, 192.0.2.x)."""
    now = int(time.time())
    up = {"configured": True, "targets": ["example.net", "192.0.2.53"], "error": None, "state": "up", "since": now - 7200,
          "last_check": now - 40, "keep_days": 30, "failing": 0, "watch_since": now - 86400 * 200,
          "outages": [{"started": now - 167 * 3600 - 400, "ended": now - 167 * 3600, "seconds": 400},
                      {"started": now - 86400 * 14, "ended": now - 86400 * 14 + 400, "seconds": 400}]}
    hosts = {"configured": True, "problem": None, "checked": now - 900, "age_s": 900, "stale": False, "available": True, "hosts": [
        {"name": "sample-services-with-a-long-name", "status": "warning", "reasons": ["disk /srv 94% full"]},
        {"name": "host-b", "status": "good", "reasons": []}]}
    for width in (1280, 390):
        ctx, page, console = new_page(browser, width, 900, theme="dark")
        install_routes(page, overrides={"/api/internet-outages": up, "/api/host-report": hosts})
        page.goto(url + "#services")
        page.wait_for_selector("#internet:not([hidden])")
        last = page.locator("#internet .net-fig", has_text="Last outage").locator("b").inner_text()
        check(f"review {width}px: 'Last outage' reads in days past two days (167 h 53 min is 6 days)", last == "6 days ago", last)
        down_cell = page.locator("#internet td[data-label='Down for']").first
        tops = down_cell.evaluate("e => { const r = document.createRange(); r.selectNodeContents(e); return [...new Set([...r.getClientRects()].map(x => Math.round(x.top)))]; }")
        check(f"review {width}px: the outage duration stays on one line", len(tops) == 1, f"{len(tops)} lines")
        page.goto(url + "#infrastructure")
        page.wait_for_selector("#vms .card.vm:visible")
        gap = page.evaluate("""() => { const c = document.querySelector('#vms .card.vm');
            const name = c.querySelector('h3').getBoundingClientRect(), pill = c.querySelector('.row .badge').getBoundingClientRect();
            return {across: Math.round(pill.left - name.right), below: Math.round(pill.top - name.bottom)}; }""")
        check(f"review {width}px: host name and status pill do not touch", gap["across"] >= 6 or gap["below"] >= 4, f"gap {gap}")
        ctx.close()


def review_fault_more_checks(browser, url):
    """Issue #185 rest (review of c3fe4cd): the Backups filter chips all show on a phone (they wrap, no hidden
    scroll), and Settings keeps a gap between Save and the Data backup and restore heading. Sample data only."""
    def job(name, state, words, **more):
        return {"name": name, "kind": "backup", "source": None, "what": "Sample job.", "runs_on": "services host", "schedule": "Daily 03:50",
                "destination": "NAS backup share", "note": "", "items": [], "state": state, "words": words, "age": None, **more}
    listed = [job("Health checks", "not_checked", "Not checked"), job("VM backups", "failed", "Failed: 1 of 6 VMs", age=7200),
              job("Photo library backup", "ok", "OK", age=3600, result="1.2 GB copied")]
    ctx, page, console = new_page(browser, 390, 844, theme="dark")
    install_routes(page, overrides={"/api/jobs": {"configured": True, "error": None, "jobs": listed}})
    page.goto(url + "#backups")
    page.wait_for_selector(".job-chips button", state="attached")
    chips = page.evaluate("""() => [...document.querySelectorAll('.job-chips button')].map(b => { const r = b.getBoundingClientRect(); return [Math.round(r.left), Math.round(r.right)]; })""")
    check("review 390px: every Backups filter chip is on screen", len(chips) >= 4 and all(l >= 0 and r <= 390 for l, r in chips), str(chips))
    ctx.close()
    site = RealApp()
    for width in (1280, 390):
        ctx, page, console = new_page(browser, width, 900, theme="dark")
        ctx.add_cookies([{"name": "homelab_session", "value": site.token, "url": site.url}])
        page.goto(site.url + "#settings")
        page.locator('[data-page="advanced"]').click()
        page.wait_for_selector("#data-backup")
        gap = page.evaluate("""() => { const db = document.getElementById('data-backup').getBoundingClientRect();
            const saves = [...document.querySelectorAll('#settings-view button')].filter(b => b.textContent.trim() === 'Save' && b.offsetParent !== null && b.compareDocumentPosition(document.getElementById('data-backup')) & Node.DOCUMENT_POSITION_FOLLOWING);
            if (!saves.length) return null; return Math.round(db.top - saves[saves.length - 1].getBoundingClientRect().bottom); }""")
        check(f"review {width}px: Data backup and restore has space below Save", gap is not None and gap >= 16, f"gap {gap}px")
        ctx.close()
    site.stop()


def issue185_review_checks(browser, url):
    """review of b71c9ca (#185): the header keeps tabs and tools on one row at 1280 px; the
    'running containers are not listed' sentence is not a link; Home Assistant switches say On or Off and
    media buttons have names (items 2 and 3). Sample data only."""
    metrics_url = url + "#infrastructure"
    for width in (1280, 1366):
        ctx, page, console = new_page(browser, width, 900, theme="dark")
        install_routes(page)
        page.goto(metrics_url)
        page.wait_for_timeout(800)  # the header tools appear once the page has its first data
        tabs_y = page.locator("#tab-metrics").bounding_box()["y"]
        tools_y = page.locator("#refresh-btn").bounding_box()["y"]
        check(f"#185 header {width}px: tabs and tools share one row on Infrastructure", abs(tools_y - tabs_y) < 20, f"tabs {tabs_y:.0f}, tools {tools_y:.0f}")
        check(f"#185 header {width}px: no page overflow", overflow_of(page) <= 0, f"overflow {overflow_of(page)}px")
        check(f"#185 header {width}px: the Homelab title is still in the page for screen readers", page.locator(".brand h1", has_text="Homelab").count() == 1)
        ctx.close()

    ctx, page, console = new_page(browser, 1280, 1000, theme="dark")
    install_routes(page)
    page.goto(metrics_url)
    page.wait_for_selector("#ct-body p.ct-note", state="attached")
    note = page.locator("#ct-body p.ct-note")
    check("#185 containers note: the 'not listed' sentence is not underlined", note.evaluate("el => getComputedStyle(el).textDecorationLine") == "none")
    check("#185 containers note: only the Show all button is a link-style control", note.locator("button", has_text="Show all").count() == 1)
    check("#185 containers note: the sentence itself names the count", "are not listed." in note.inner_text() or "is not listed." in note.inner_text(), note.inner_text()[:80])
    ctx.close()

    for width in (1280, 390):
        ctx, page, console = new_page(browser, width, 900, theme="dark")
        install_routes(page, overrides={"/api/smarthome": SMART_REPLY})
        page.goto(url + "#home")
        page.wait_for_selector("[data-sm-key^='switch:']", state="attached")
        words = page.eval_on_selector_all(".swrow .swword", "els => els.map(e => e.textContent.trim())")
        check(f"#185 Home {width}px: every switch says On or Off as text", len(words) >= 3 and set(words) <= {"On", "Off"}, str(words))
        check(f"#185 Home {width}px: a switch is named with its state", page.get_by_role("switch", name="Screen, On", exact=True).count() == 1)
        media = page.eval_on_selector_all("[data-sm-key^='play:'], [data-sm-key^='quieter:'], [data-sm-key^='louder:']",
                                          "els => els.map(e => e.getAttribute('aria-label') || '')")
        check(f"#185 Home {width}px: every media play, minus and plus button has an accessible name", len(media) >= 6 and all(media), str(media[:6]))
        check(f"#185 Home {width}px: a playing speaker is named Pause", page.get_by_role("button", name="Pause Speaker", exact=True).count() == 1)
        check(f"#185 Home {width}px: no horizontal page overflow", overflow_of(page) <= 0, f"overflow {overflow_of(page)}px")
        ctx.close()


def header_one_row_checks(browser, url):
    """Follow-up on #197 (refs #185): the tab links and the header tools share one row on every tab at
    1280 and 1366 px. The 'Jump to' links on Infrastructure and Services are a second line and are not checked here."""
    tabs = ["bookmarks", "metrics", "backups", "services", "family", "settings"]
    for width in (1280, 1366):
        for tab in tabs:
            ctx, page, console = new_page(browser, width, 900, theme="dark")
            install_routes(page)
            page.goto(url + "#" + ("infrastructure" if tab == "metrics" else tab))
            page.wait_for_timeout(700)
            tab_tops = page.eval_on_selector_all("nav.tabs a", "els => els.filter(e => e.offsetParent !== null).map(e => Math.round(e.getBoundingClientRect().top))")
            tool_tops = page.eval_on_selector_all("header.top .tools button, header.top .tools input, header.top .tools label",
                                                  "els => els.filter(e => e.offsetParent !== null).map(e => Math.round(e.getBoundingClientRect().top))")
            header_h = page.locator("header.top").bounding_box()["height"]
            top_row = min(tab_tops)
            ok = all(abs(t - top_row) < 6 for t in tab_tops) and all(abs(t - top_row) < 12 for t in tool_tops)
            check(f"header {width}px on {tab}: tabs and tools share one row", ok,
                  f"tabs {sorted(set(tab_tops))}, tools {sorted(set(tool_tops))}, header {header_h:.0f}px")
            check(f"header {width}px on {tab}: no page overflow", overflow_of(page) <= 0, f"overflow {overflow_of(page)}px")
            ctx.close()


def button_size_checks(browser, url):
    """#32 (bigger buttons): on a touch screen, buttons and the Console link are at least 44 px high, Shutdown sits on its own
    row away from Start and Reboot, and the VM card buttons fit inside the card at phone and desktop widths. Sample data."""
    for width, touch in ((390, True), (1100, False)):
        ctx, page, errors = new_page(browser, width, 900, theme="light", touch=touch)
        install_routes(page)
        page.goto(url + "#metrics")
        page.wait_for_selector("text=vm_example_a", state="attached")
        data = page.evaluate("""() => {
            const card = [...document.querySelectorAll('.vm')].find(c => c.querySelector('.btns button.btn-stop'));
            if (!card) return null;
            const r = el => { const b = el.getBoundingClientRect(); return { x: b.x, y: b.y, w: b.width, h: b.height, r: b.right, b: b.bottom }; };
            const cr = r(card);
            const btns = [...card.querySelectorAll('.btns > *')].map(el => ({ label: el.textContent.trim(), ...r(el), sw: el.scrollWidth, cw: el.clientWidth }));
            return { coarse: matchMedia('(pointer:coarse)').matches, card: cr, btns };
        }""")
        if data is None:
            check(f"buttons {width}px: a running VM card with buttons is shown", False, "no card")
            ctx.close()
            continue
        if touch:
            check(f"buttons {width}px: the browser reports a touch pointer", data["coarse"], str(data["coarse"]))
            small = [b["label"] for b in data["btns"] if b["h"] < 44]
            check(f"buttons {width}px: every button and the Console link is at least 44 px high on touch", not small, str(small))
            shut = next((b for b in data["btns"] if b["label"] == "Shutdown"), None)
            reboot = next((b for b in data["btns"] if b["label"] == "Reboot"), None)
            check("buttons 390px touch: Shutdown is on its own row, below Reboot",
                  shut is not None and reboot is not None and shut["y"] >= reboot["b"] - 1, str((shut, reboot)))
        out = [b["label"] for b in data["btns"] if b["x"] < data["card"]["x"] - 0.5 or b["r"] > data["card"]["r"] + 0.5]
        check(f"buttons {width}px: the VM card buttons stay inside the card", not out, str(out))
        clipped = [b["label"] for b in data["btns"] if b["sw"] > b["cw"] + 1]
        check(f"buttons {width}px: no button label is cut off", not clipped, str(clipped))
        check(f"buttons {width}px: no console errors", not errors, "; ".join(errors[:2]))
        ctx.close()


def outside_calendar_checks(browser, url):
    """#29 (first slice): Home Assistant calendar events on the family calendar, read-only, tagged by source, with the
    age of a last copy and a clear note when a calendar has no copy. Sample data only; signed-in member."""
    member = {"setup_needed": False, "person": {"id": "p1", "name": "Sam", "role": "member"}}
    chores, base = family_sample()
    outside_event = {"id": "ha-sample1", "title": "Parents evening", "person_id": "p2", "date": "2026-12-22", "end_date": "2026-12-22",
                     "all_day": False, "start": "08:00", "end": "08:30", "source": "Home Assistant: family", "readonly": True,
                     "created_by": None}

    def calendar_with(state, age=0, message=None):
        entry = {"entity": "calendar.family", "label": "Home Assistant: family", "person_id": "p2", "state": state, "age_minutes": age}
        if message:
            entry["message"] = message
        days = {k: list(v) for k, v in base["days"].items()}
        if state != "unreachable":
            # The server sorts each day: all-day first, then by start time.
            days["2026-12-22"] = sorted(days["2026-12-22"] + [outside_event], key=lambda e: (not e["all_day"], e["start"] or ""))
        return {**base, "days": days, "outside": [entry]}

    def open_day(page):
        page.goto(url)
        page.wait_for_selector("#tab-family")
        page.click("#tab-family")
        page.wait_for_selector("#family-view .cal-layout")
        page.locator("#family-view button.cal-num", has_text="22").first.click()

    ctx, page, errors = new_page(browser, 1280, 900, theme="light")
    install_routes(page, overrides={"/api/chores": chores, "/api/calendar": calendar_with("ok"), "/api/session": member})
    open_day(page)
    panel = page.locator("#family-view .cal-panel").inner_text()
    check("outside: a Home Assistant event shows in the day panel with its source", "Parents evening" in panel and "from Home Assistant: family" in panel, panel[:160])
    check("outside: the event is tagged (HA) on its chip", page.locator("#family-view .cal-chip", has_text="Parents evening").count() == 1
          and "(HA)" in page.locator("#family-view .cal-chip", has_text="Parents evening").first.inner_text())
    check("outside: no Edit or Delete for a Home Assistant event", page.get_by_role("button", name="Edit Parents evening").count() == 0
          and page.get_by_role("button", name="Delete Parents evening").count() == 0)
    check("outside: a fresh copy shows no warning", page.locator("#family-view [role=status]").count() == 0)
    check("outside 1280px: no console errors", not errors, "; ".join(errors[:2]))
    ctx.close()

    ctx, page, errors = new_page(browser, 1280, 900, theme="light")
    install_routes(page, overrides={"/api/chores": chores, "/api/calendar": calendar_with("stale", age=42), "/api/session": member})
    open_day(page)
    note = page.locator("#family-view [role=status]").all_inner_texts()
    check("outside: an unreachable calendar with a copy says how old it is", any("copy from 42 min ago" in t for t in note), str(note))
    ctx.close()

    ctx, page, errors = new_page(browser, 1280, 900, theme="light")
    install_routes(page, overrides={"/api/chores": chores, "/api/calendar": calendar_with("unreachable", message="Home Assistant did not answer in time."),
                                     "/api/session": member})
    open_day(page)
    note = page.locator("#family-view [role=status]").all_inner_texts()
    check("outside: with no copy, the page says the calendar is unreachable and shows no events from it",
          any("can't be reached and has no copy yet" in t for t in note) and page.locator("#family-view .cal-chip", has_text="Parents evening").count() == 0, str(note))
    ctx.close()

    ctx, page, errors = new_page(browser, 390, 844, theme="light", touch=True)
    install_routes(page, overrides={"/api/chores": chores, "/api/calendar": calendar_with("ok"), "/api/session": member})
    open_day(page)
    check("outside 390px: the calendar with an outside event still fits the width", overflow_of(page) <= 0, f"overflow {overflow_of(page)}px")
    check("outside 390px: no console errors", not errors, "; ".join(errors[:2]))
    ctx.close()


def calendar_source_checks(browser, url):
    """#29 (review of #265): an admin picks the Home Assistant calendar and the person by name in Settings;
    Save sends the ids, the list shows names, and the block fits a phone. Sample data only (Ann, Sam, Family).
    Set PR265_SHOTS to a folder to save the screenshots for the owner's review."""
    shots = pathlib.Path(os.environ["PR265_SHOTS"]) if os.environ.get("PR265_SHOTS") else None
    admin = {"setup_needed": False, "person": {"id": "p1", "name": "Ann", "admin": True}}
    people = {"items": [{"id": "p1", "name": "Ann", "colour": "#cc6633", "admin": True}, {"id": "p2", "name": "Sam", "colour": "#3366cc", "admin": False}]}
    state = {"calendars": []}
    sent = []
    family = [{"entity": "calendar.family", "name": "Family"}, {"entity": "calendar.school_term", "name": "School term"}]

    def sources_reply():
        names = {p["id"]: p["name"] for p in people["items"]}
        return {"calendars": [{"entity": c["entity"], "person_id": c["person_id"], "person_name": names.get(c["person_id"], "Former member")}
                              for c in state["calendars"]],
                "available": family, "available_error": "", "people": [{"id": p["id"], "name": p["name"]} for p in people["items"]], "saved": True}

    def handle(route, request):
        body = request.post_data_json if request.post_data else None
        sent.append((request.method, urlparse(request.url).path, body))
        if request.method == "PUT":
            state["calendars"] = body["calendars"]
            return route.fulfill(json={"ok": True, "calendars": len(body["calendars"])})
        return route.fulfill(json=sources_reply())

    def open_services(page):
        page.goto(url + "#settings")
        page.click('.set-nav button[data-page="services"]')
        page.wait_for_selector('[data-card="ha-calendars"]')

    overrides = {"/api/session": admin, "/api/people": people, "/api/activity": {"items": []}, "/api/config/settings": {"store_ok": True, "error": "", "items": []},
                 "/api/config/secrets": {"store_ok": True, "error": "", "items": []},
                 "/api/bookmarks/settings": {"revision": "sample-1", "data": {"groups": [], "services": [], "hosts": {}}, "view": {"groups": [], "services": []}}}

    ctx, page, errors = new_page(browser, 1280, 900, theme="light")
    install_routes(page, overrides=overrides)
    page.route("**/api/calendar/sources", handle)
    missing = []
    page.on("response", lambda r: missing.append(urlparse(r.url).path) if r.status >= 400 else None)
    open_services(page)
    card = page.locator('[data-card="ha-calendars"]')
    check("sources: an admin sees the Home Assistant calendars block in Services", card.count() == 1)
    page.locator('[data-card="ha-calendars"] select[aria-label="Calendar from Home Assistant"]').select_option(label="Family")
    page.locator('[data-card="ha-calendars"] select[aria-label="Person"]').select_option(label="Sam")
    card.get_by_role("button", name="Add calendar").click()
    card.get_by_role("button", name="Save calendars").click()
    page.wait_for_function("() => document.querySelector('[data-card=\"ha-calendars\"] .card')")
    put = [b for m, p, b in sent if m == "PUT"]
    check("sources: Save sends the calendar id and the person id", put == [{"calendars": [{"entity": "calendar.family", "person_id": "p2"}]}], str(put))
    shown = card.inner_text()
    check("sources: the list shows the calendar and person by name, not id", "Family" in shown and "for Sam" in shown and "calendar.family" not in shown and "p2" not in shown, shown[:200])
    if shots:
        shots.mkdir(parents=True, exist_ok=True)
        page.wait_for_timeout(500)  # Save re-draws Settings; let it settle before the picture
        page.locator('[data-card="ha-calendars"]').screenshot(path=str(shots / "setting-desktop.png"))
    check("sources 1280px: no console errors", not errors, "; ".join(errors[:2]) + " " + str(sorted(set(missing))))
    ctx.close()

    ctx, page, errors = new_page(browser, 390, 844, theme="light", touch=True)
    install_routes(page, overrides=overrides)
    page.route("**/api/calendar/sources", handle)
    open_services(page)
    page.locator('[data-card="ha-calendars"]').scroll_into_view_if_needed()
    check("sources 390px: the calendar block fits the width", overflow_of(page) <= 0, f"overflow {overflow_of(page)}px")
    if shots:
        page.wait_for_timeout(300)
        page.locator('[data-card="ha-calendars"]').screenshot(path=str(shots / "setting-phone.png"))
    check("sources 390px: no console errors", not errors, "; ".join(errors[:2]))
    ctx.close()


def calendar_panel_checks(browser, url):
    """#29 (review of #265): in the day panel, Edit and Delete never cover the event text, on desktop and phone;
    the panel heading has the same side padding as the rows. Writes month-desktop.png and month-phone.png when
    PR265_SHOTS is set. Sample data only (Sam is signed in; Mia's Home Assistant event)."""
    member = {"setup_needed": False, "person": {"id": "p1", "name": "Sam", "role": "member"}}
    chores, base = family_sample()
    own = {"id": "own-1", "title": "Dentist visit with a long title", "person_id": "p1", "date": "2026-12-22", "end_date": "2026-12-22",
           "all_day": False, "start": "10:00", "end": "10:30", "start_time": "10:00", "readonly": False, "created_by": "p1", "source": None}
    outside_event = {"id": "ha-sample1", "title": "Parents evening", "person_id": "p2", "date": "2026-12-22", "end_date": "2026-12-22",
                     "all_day": False, "start": "18:00", "end": "19:00", "source": "Home Assistant: family", "readonly": True, "created_by": None}
    days = {k: list(v) for k, v in base["days"].items()}
    days["2026-12-22"] = sorted(days["2026-12-22"] + [own, outside_event], key=lambda e: (not e["all_day"], e["start"] or ""))
    cal = {**base, "days": days, "outside": [{"entity": "calendar.family", "label": "Home Assistant: family", "person_id": "p2", "state": "ok", "age_minutes": 0}]}

    def disjoint(a, b):
        return (a["x"] + a["width"] <= b["x"] + 0.5 or b["x"] + b["width"] <= a["x"] + 0.5
                or a["y"] + a["height"] <= b["y"] + 0.5 or b["y"] + b["height"] <= a["y"] + 0.5)

    shots = os.environ.get("PR265_SHOTS")
    for label, width, height, touch in (("desktop", 1280, 900, False), ("phone", 390, 844, True)):
        ctx, page, errors = new_page(browser, width, height, theme="light", touch=touch)
        install_routes(page, overrides={"/api/chores": chores, "/api/calendar": cal, "/api/session": member})
        page.goto(url)
        page.wait_for_selector("#tab-family")
        page.click("#tab-family")
        page.wait_for_selector("#family-view .cal-layout")
        page.locator("#family-view button.cal-num", has_text="22").first.click()
        row = page.locator("#family-view .cal-event", has_text="Dentist visit").first
        title = row.locator(".fam-title").bounding_box()
        edit = row.get_by_role("button", name="Edit Dentist visit with a long title").bounding_box()
        delete = row.get_by_role("button", name="Delete Dentist visit with a long title").bounding_box()
        check(f"calendar panel {label}: Edit and Delete do not cover the event text",
              title and edit and delete and disjoint(title, edit) and disjoint(title, delete) and disjoint(edit, delete),
              f"title {title} edit {edit} delete {delete}")
        pads = page.evaluate("""() => {
            const panel = document.querySelector('#family-view .cal-panel');
            const row = panel.querySelector('.srow');
            const side = el => getComputedStyle(el).paddingLeft;
            return { heading: side(panel.querySelector('h3')), row: side(row) };
        }""")
        check(f"calendar panel {label}: the heading has the same side padding as the rows", pads["heading"] == pads["row"], str(pads))
        check(f"calendar panel {label}: no console errors", not errors, "; ".join(errors[:2]))
        if shots:
            pathlib.Path(shots).mkdir(parents=True, exist_ok=True)
            page.locator("#family-view").screenshot(path=os.path.join(shots, f"month-{'desktop' if label == 'desktop' else 'phone'}.png"))
        ctx.close()


def session_retry_checks(browser, url):
    """A failed first /api/session request (network not ready, server restarting) is retried, not taken as signed out:
    a valid sign-in then ends signed in with no keypad. A real reply with no person still shows the sign-in. Sample data."""
    ann = {"setup_needed": False, "person": {"id": "p1", "name": "Ann", "role": "admin"}}
    ctx, page, errors = new_page(browser, 1280, 900)
    install_routes(page)
    calls = {"n": 0}

    def flaky(route, request):
        calls["n"] += 1
        if calls["n"] == 1:
            route.abort()
        else:
            route.fulfill(status=200, content_type="application/json", body=json.dumps(ann))

    page.route("**/api/session", flaky)
    page.goto(url + "#metrics")
    page.wait_for_function("sessionKnown === true", timeout=15000)
    check("session retry: the first request failed and a second one was made", calls["n"] >= 2, str(calls["n"]))
    check("session retry: the page ends signed in without the keypad",
          page.evaluate("document.body.classList.contains('signed-out')") is False
          and page.evaluate("document.getElementById('signin-dialog').open") is False
          and "Ann" in (page.inner_text("#person-button") or ""), page.inner_text("#person-button"))
    ctx.close()
    ctx, page, errors = new_page(browser, 1280, 900)
    install_routes(page, overrides={"/api/session": {"setup_needed": False, "person": None}})
    page.goto(url + "#metrics")
    page.wait_for_function("sessionKnown === true", timeout=15000)
    page.wait_for_function("document.getElementById('signin-dialog').open === true", timeout=10000)
    check("session retry: a real reply with no person still shows the sign-in", page.evaluate("document.body.classList.contains('signed-out')") is True)
    ctx.close()


def install_checks(browser, url):
    """#27 (home screen install): the page links the manifest and icons, the manifest lists the icons, the service worker
    registers on a secure page, and with the server gone a page opens the offline screen (no saved figures). /api/ is never
    answered from a cache. Sample data only. The network is cut by stopping a private server, since Playwright's offline switch
    does not stop requests to 127.0.0.1."""
    own_srv, own_url = serve_static()
    own_url = own_url.replace("/index.html", "/")
    ctx, page, errors = new_page(browser, 390, 844, theme="light", touch=True)
    page.goto(own_url + "index.html")
    head = page.evaluate("""() => ({
        manifest: document.querySelector('link[rel=manifest]')?.getAttribute('href'),
        icon: document.querySelector('link[rel=apple-touch-icon]')?.getAttribute('href'),
        viewportFit: /viewport-fit=cover/.test(document.querySelector('meta[name=viewport]').content),
        secure: window.isSecureContext })""")
    check("install: the page links the manifest and the Apple touch icon", head["manifest"] == "manifest.webmanifest" and head["icon"] == "icons/apple-touch-icon.png", str(head))
    check("install: the viewport lets content reach the notch edges", head["viewportFit"])
    man = page.evaluate("""async () => {
        const m = await (await fetch('manifest.webmanifest')).json();
        const icons = await Promise.all(m.icons.map(async i => [i.purpose, (await fetch(i.src)).status]));
        return { display: m.display, start: m.start_url, icons };
    }""")
    check("install: the manifest opens standalone from ./", man["display"] == "standalone" and man["start"] == "./", str(man))
    check("install: every manifest icon loads", all(s == 200 for _, s in man["icons"]), str(man["icons"]))
    check("install: the page is a secure context here, so the service worker can register", head["secure"])
    page.wait_for_function("navigator.serviceWorker.controller !== null", timeout=15000)
    own_srv.shutdown(); own_srv.server_close()  # the network is gone
    page.goto(own_url + "?offline-check")
    page.wait_for_selector("text=You're not on the home network", timeout=10000)
    shown = page.locator("h1").inner_text()
    check("install: with no network the offline screen opens", "not on the home network" in shown, shown)
    btn = page.get_by_role("button", name="Try again").bounding_box()
    check("install: the Try again button is at least 44 px high on touch", btn is not None and btn["height"] >= 44, str(btn))
    check("install: the offline screen fits a phone", overflow_of(page) <= 0, str(overflow_of(page)))
    api = page.evaluate("""async () => { try { await fetch('api/state'); return 'answered'; } catch (e) { return 'refused'; } }""")
    stored = page.evaluate("""async () => { const out = []; for (const n of await caches.keys()) { for (const r of await (await caches.open(n)).keys()) out.push(new URL(r.url).pathname); } return out; }""")
    check("install: the worker stores only the offline screen and its icon, never /api/",
          api == "refused" and stored and not any(x.startswith("/api/") for x in stored) and all(x.endswith(("/offline.html", "/icons/icon-192.png")) for x in stored), str(stored))
    ctx.close()
    # desktop: the same screen on a wide window, with a fresh worker
    srv2, url2 = serve_static()
    base2 = url2.replace("/index.html", "/")
    ctx, page, errors = new_page(browser, 1280, 900)
    page.goto(base2 + "index.html")
    page.wait_for_function("navigator.serviceWorker.controller !== null", timeout=15000)
    srv2.shutdown(); srv2.server_close()
    page.goto(base2 + "?offline-desktop")
    page.wait_for_selector("text=You're not on the home network", timeout=10000)
    check("install: the offline screen fits a desktop window", overflow_of(page) <= 0, str(overflow_of(page)))
    ctx.close()
    own_srv.server_close()


STANDALONE_INIT = """(() => { const orig = window.matchMedia.bind(window);
  window.matchMedia = q => q === '(display-mode: standalone)' ? { matches: true, media: q, onchange: null, addListener() {}, removeListener() {}, addEventListener() {}, removeEventListener() {}, dispatchEvent() { return false; } } : orig(q); })();"""


def installed_tab_checks(browser, url):
    """#27 (installed app): an installed app reopens on the tab used last; a normal browser visit still opens the default
    tab. Sample data only. The installed app is faked with matchMedia('(display-mode: standalone)')."""
    ctx = browser.new_context(viewport={"width": 390, "height": 844})
    ctx.add_init_script(STANDALONE_INIT)
    page = ctx.new_page()
    install_routes(page)
    page.goto(url)
    page.wait_for_selector("#tab-bookmarks[aria-current]", state="attached")
    page.locator("#tab-backups").click()
    page.wait_for_function("location.hash === '#backups'")
    check("installed app: the Backups tab is used", page.evaluate("location.hash") == "#backups")
    again = ctx.new_page()
    install_routes(again)
    again.goto(url)
    again.wait_for_selector("#tab-backups[aria-current]", state="attached")
    check("installed app: opening it again reopens on the last tab (Backups)",
          again.evaluate("location.hash") == "#backups" and again.get_attribute("#tab-backups", "aria-current") == "page",
          again.evaluate("location.hash"))
    ctx.close()
    # A normal browser visit: the last tab is not used, so the default tab opens.
    ctx = browser.new_context(viewport={"width": 390, "height": 844})
    page = ctx.new_page()
    install_routes(page)
    page.goto(url)
    page.wait_for_selector("#tab-bookmarks[aria-current]", state="attached")
    page.locator("#tab-backups").click()
    page.wait_for_function("location.hash === '#backups'")
    fresh = ctx.new_page()
    install_routes(fresh)
    fresh.goto(url)
    fresh.wait_for_selector("#tab-bookmarks[aria-current]", state="attached")
    check("normal browser: a plain visit still opens the default tab, not the last one",
          fresh.evaluate("location.hash") == "" and fresh.get_attribute("#tab-bookmarks", "aria-current") == "page",
          fresh.evaluate("location.hash"))
    ctx.close()

def filter_style_checks(browser, url):
    """#154 finding 18: Backups filter chips use the same pill style as Alert history (rounded, bold outline when pressed),
    at least 44 px high on touch. Sample data only."""
    listed = [{"name": "Proxy config backup", "kind": "backup", "source": None, "what": "Sample job.", "runs_on": "services host",
               "schedule": "Daily 03:50", "destination": "NAS backup share", "note": "", "items": [], "state": "ok", "words": "OK",
               "age": 3600, "result": "1 file copied"}]
    style = """() => { const b = document.querySelector(SEL); if (!b) return null; const c = getComputedStyle(b);
        return { radius: c.borderTopLeftRadius, border: c.borderTopWidth, weight: c.fontWeight, height: b.getBoundingClientRect().height }; }"""
    ctx, page, errors = new_page(browser, 390, 844, theme="dark", touch=True)
    install_routes(page, overrides={"/api/jobs": {"configured": True, "error": None, "jobs": listed}})
    page.goto(url + "#backups")
    page.wait_for_selector(".job-chips button")
    chip = page.evaluate(style.replace("SEL", "'.job-chips button'"))
    pressed = page.evaluate("() => { const b = document.querySelector('.job-chips button[aria-pressed=true]'); if (!b) return null; const c = getComputedStyle(b); return { radius: c.borderTopLeftRadius, border: c.borderTopWidth, weight: c.fontWeight }; }")
    check("filters 390px touch: Backups chips are pills at least 44 px high", chip and chip["radius"] == "999px" and chip["height"] >= 44, str(chip))
    check("filters 390px touch: Backups pressed chip has the bold outline", pressed and pressed["border"] == "2px" and pressed["weight"] in ("700", "bold"), str(pressed))
    check("filters 390px: no console errors on Backups", not errors, "; ".join(errors[:2]))
    ctx.close()


def touch_buttons_checks(browser, url):
    """#154 finding 18 and step 4: on touch (390 px), the Settings calendar buttons and the empty-state
    "Add a bookmark" are at least 44 px high, like the VM, container, Replace and Clear buttons. Sample data only."""
    site = RealApp(with_settings=True)
    height = "() => { const b = document.querySelector(SEL); return b ? Math.round(b.getBoundingClientRect().height) : null; }"
    ctx, page, errors = signed_in_page(site, browser, 390, 844, theme="dark", touch=True)
    page.goto(site.url + "#settings")
    page.wait_for_selector("[data-key='add-cal']")
    for key in ("add-cal", "save-cal"):
        h = page.evaluate(height.replace("SEL", f"'button[data-key=\"{key}\"]'"))
        check(f"touch buttons 390px: Settings {key} is at least 44 px high", h is not None and h >= 44, str(h))
    ctx.close()
    ctx, page, errors = signed_in_page(site, browser, 390, 844, theme="dark", touch=True)
    page.goto(site.url + "#alerts")
    page.wait_for_selector("[data-key='add-bookmark']")
    h = page.evaluate(height.replace("SEL", "'button[data-key=\"add-bookmark\"]'"))
    check("touch buttons 390px: empty-state Add a bookmark is at least 44 px high", h is not None and h >= 44, str(h))
    # the sample app's status checks for unreachable test services answer 503; only other errors count
    errors = [e for e in errors if "status of 503" not in e]
    check("touch buttons 390px: no console errors", not errors, "; ".join(errors[:2]))
    ctx.close()


def when_words_checks(browser, url):
    """#154 finding 17: a moment shows the time alone when it is today, else the day and month with the time.
    Alert history holds older sends, so one from three days ago must show its date. Sample data only."""
    import datetime
    site = RealApp()
    site.file.write_text(json.dumps({"groups": [{"name": "Sample", "links": [
        {"name": "Plex", "url": "http://127.0.0.1:9/plex", "check": True}]}], "services": []}), encoding="utf-8")
    three_days = (datetime.datetime.now() - datetime.timedelta(days=3)).replace(hour=9, minute=12, second=0, microsecond=0)
    old_entry = {"time": three_days.timestamp(), "service": "Sample Media Downloader With A Very Long Service Name", "event": "down", "sent": True, "reason": ""}
    (pathlib.Path(site.folder.name) / "alert_history.jsonl").write_text(json.dumps(old_entry) + "\n", encoding="utf-8")
    AlertHistory(pathlib.Path(site.folder.name) / "alert_history.jsonl").record("Pi-hole", "down", True)
    month = three_days.strftime("%b")
    for width, label in ((1100, "desktop"), (390, "phone")):
        ctx, page, errors = signed_in_page(site, browser, width, 900, theme="dark")
        page.goto(site.url + "#settings")
        page.locator("nav.set-nav button[data-page=alerts]").click()
        page.wait_for_selector(".alert-history tbody tr", state="visible")
        whens = [r.locator("td").first.inner_text().strip() for r in page.locator(".alert-history tbody tr").all()]
        today_cell = next((w for w in whens if month not in w), "")
        old_cell = next((w for w in whens if month in w), "")
        check(f"when words {label}: today's send shows the time alone", bool(today_cell) and ":" in today_cell and "," not in today_cell, str(whens))
        check(f"when words {label}: a send from three days ago shows its day and month", bool(old_cell) and "," in old_cell and month in old_cell and ":" in old_cell, str(whens))
        page.screenshot(path=str(SHOTS / f"when-words-{label}.png"), full_page=True)
        check(f"when words {label}: no horizontal page overflow", overflow_of(page) <= 0, f"overflow {overflow_of(page)}px")
        other = [e for e in errors if "503 (Service Unavailable)" not in e]
        check(f"when words {label}: no console errors except the unset Proxmox reads", not other, "; ".join(other[:2]))
        ctx.close()


def stopped_by_checks(browser, url):
    """#22 stopped-by line: a stopped VM and container show who stopped it and when, with a View in log link, for admins only.
    A member gets no line and no link. Long names, 1280 and 390 px. Sample names and 192.0.2.x only; mocked API."""
    long_vm = "sample-vm-with-a-very-long-name-for-the-layout-check-home"
    long_ct = "sample-container-with-a-very-long-name-for-the-layout-check"
    now = time.time()
    vms = [
        {"vmid": 102, "type": "vm", "name": "sample-vm-2", "status": "stopped", "cpu": 0, "uptime": 0, "host": "default",
         "mem_source": "proxmox", "mem_stale": False, "mem": 2.0, "maxmem": 4.0,
         "stopped_by": {"who": "Example Person", "time": now - 3600}},
        {"vmid": 103, "type": "vm", "name": long_vm, "status": "stopped", "cpu": 0, "uptime": 0, "host": "default",
         "mem_source": "proxmox", "mem_stale": False, "mem": 2.0, "maxmem": 4.0,
         "stopped_by": {"who": "Sample Admin With A Long Display Name", "time": now - 3 * 86400}},
        {"vmid": 104, "type": "vm", "name": "sample-vm-3", "status": "stopped", "cpu": 0, "uptime": 0, "host": "default",
         "mem_source": "proxmox", "mem_stale": False, "mem": 2.0, "maxmem": 4.0,
         "stopped_by": {"outside": True, "time": now - 2 * 3600}},
        {"vmid": 101, "type": "vm", "name": "sample-vm-1", "status": "running", "cpu": 1, "uptime": 500, "host": "default",
         "mem_source": "proxmox", "mem_stale": False, "mem": 2.0, "maxmem": 4.0},
    ]
    cts = [
        {"id": "c1", "name": "notes-sample", "host": "container-host-a", "host_ip": "192.0.2.10", "status": "exited",
         "image": "example/notes:latest", "ports": [], "cpu": 0, "mem_pct": 0, "mem_usage": "0B / 1GB",
         "stopped_by": {"who": "Example Person", "time": now - 3600}},
        {"id": "c2", "name": long_ct, "host": "container-host-a", "host_ip": "192.0.2.10", "status": "exited",
         "image": "example/very-long-image-name-for-the-layout-check:1.2.3", "ports": [], "cpu": 0, "mem_pct": 0, "mem_usage": "0B / 1GB",
         "stopped_by": {"who": "Sample Admin With A Long Display Name", "time": now - 3 * 86400}},
        {"id": "c4", "name": "db-sample", "host": "container-host-a", "host_ip": "192.0.2.10", "status": "exited",
         "image": "postgres:16.2", "ports": [], "cpu": 0, "mem_pct": 0, "mem_usage": "0B / 1GB",
         "stopped_by": {"outside": True, "time": now - 2 * 3600}},
        {"id": "c3", "name": "web-sample", "host": "container-host-a", "host_ip": "192.0.2.10", "status": "running",
         "image": "example/web:stable", "ports": [], "cpu": 1, "mem_pct": 1, "mem_usage": "10MB / 1GB"},
    ]
    hosts = {"hosts": [{"host": "container-host-a", "host_ip": "192.0.2.10", "ok": True, "error": None, "containers": cts}]}
    admin = {"setup_needed": False, "person": {"id": "p1", "name": "Ann", "role": "admin"}}
    member = {"setup_needed": False, "person": {"id": "p2", "name": "Sam", "role": "member"}}
    activity = {"items": [], "limit": 2000, "truncated": False}
    for who, session in (("admin", admin), ("member", member)):
        for width in (1280, 390):
            ctx, page, errors = new_page(browser, width, 900, theme="dark")
            # The server sends stopped_by only to admins (#22); a member's mocked reply carries no such field.
            strip = (lambda rows: rows) if who == "admin" else (lambda rows: [{k: v for k, v in r.items() if k != "stopped_by"} for r in rows])
            member_hosts = {"hosts": [{**hh, "containers": strip(hh["containers"])} for hh in hosts["hosts"]]}
            install_routes(page, overrides={"/api/vms": strip(vms), "/api/containers": hosts if who == "admin" else member_hosts,
                                            "/api/session": session, "/api/activity": activity})
            tag = f"stopped-by {who} ({width}px)"
            page.goto(url + "#vms")
            page.wait_for_selector("#vms-body .card.vm", state="attached", timeout=10000)
            vm_line = page.locator("#vms-body .stopped-by")
            page.goto(url + "#infrastructure")
            wait_containers(page)
            ct_line = page.locator("#ct-body .stopped-by")
            links = page.locator("#vms-body, #ct-body").locator("text=View in log")
            if who == "admin":
                check(f"{tag}: a stopped VM and a stopped container each show a line",
                      vm_line.count() == 3 and ct_line.count() == 3, f"vm={vm_line.count()} ct={ct_line.count()}")
                check(f"{tag}: a stop outside the dashboard shows the time, no name, no link",
                      "Stopped outside this dashboard at" in page.locator("#vms-body .card.vm", has_text="sample-vm-3").locator(".stopped-by").inner_text()
                      and "Stopped outside this dashboard at" in page.locator("#ct-body tr", has_text="db-sample").locator(".stopped-by").inner_text()
                      and page.locator("#vms-body .card.vm", has_text="sample-vm-3").locator("text=View in log").count() == 0)
                check(f"{tag}: the line names who stopped it and when",
                      "Stopped by Example Person at" in vm_line.first.inner_text(), vm_line.first.inner_text())
                check(f"{tag}: a date shows when it was not today", " on " in vm_line.nth(1).inner_text(), vm_line.nth(1).inner_text())
                check(f"{tag}: a running container has no line",
                      page.locator("#ct-body tr", has_text="web-sample").locator(".stopped-by").count() == 0)
                check(f"{tag}: View in log is shown on each line", links.count() == 4, f"count={links.count()}")
                m = page.evaluate("""() => {
                    const card = [...document.querySelectorAll('#vms-body .card.vm')].find(c => c.textContent.includes('very-long-name'));
                    const line = card.querySelector('.stopped-by').getBoundingClientRect();
                    return { cardRight: card.getBoundingClientRect().right, lineRight: line.right,
                             pageScroll: document.documentElement.scrollWidth, viewport: window.innerWidth };
                }""")
                check(f"{tag}: the long-name VM line stays inside its card", m["lineRight"] <= m["cardRight"] + 1, str(m))
                check(f"{tag}: the page does not scroll sideways", m["pageScroll"] <= m["viewport"], str(m))
                page.locator("#ct-body .stopped-by a", has_text="View in log").first.click()
                page.wait_for_function("location.hash === '#settings' && typeof settingsPage !== 'undefined' && settingsPage === 'activity'", timeout=5000)
                check(f"{tag}: View in log opens Settings on the Action log page", True)
            else:
                check(f"{tag}: no line and no link", vm_line.count() == 0 and ct_line.count() == 0 and links.count() == 0,
                      f"vm={vm_line.count()} ct={ct_line.count()} links={links.count()}")
                check(f"{tag}: no name of who stopped it", "Example Person" not in page.locator("body").inner_text()
                      and "Sample Admin" not in page.locator("body").inner_text())
            check(f"{tag}: no console errors", not errors, "; ".join(errors[:2]))
            ctx.close()


def when_words_checks(browser, url):
    """#154 findings 7 and 17: one date format. Today shows the time alone; any other day shows the date with its month
    name, never a numeric date and never a weekday. Covers the stopped-by line, the job card's next run, the job log's
    Started and ended line and the Internet outages When column, at 1280 and 390 px. Sample data only (192.0.2.x)."""
    now = time.time()
    weekday = re.compile(r"\b(Mon|Tue|Wed|Thu|Fri|Sat|Sun)\b")
    month = re.compile(r"\b(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\b")
    clock = re.compile(r"\d{1,2}:\d{2}")

    def vm(vmid, name, when):
        return {"vmid": vmid, "type": "vm", "name": name, "status": "stopped", "cpu": 0, "uptime": 0, "host": "default",
                "mem_source": "proxmox", "mem_stale": False, "mem": 2.0, "maxmem": 4.0,
                "stopped_by": {"who": "Example Person", "time": when}}

    def job(name, next_run, index):
        return {"index": index, "name": name, "kind": "backup", "source": "sample-vm-backups", "what": "Sample job.", "runs_on": "services host",
                "schedule": "Daily 03:50", "destination": "NAS backup share", "note": "", "items": [], "state": "ok", "words": "OK",
                "age": 3600, "result": "1.2 GB copied", "next_run": next_run}

    vms = [vm(102, "sample-vm-2", now - 60), vm(103, "sample-vm-3", now - 3 * 86400)]
    # Keep the "next run today" sample on today's local calendar day, even near midnight.
    today = datetime.datetime.now()
    end_of_today = datetime.datetime(today.year, today.month, today.day, 23, 59).timestamp()
    jobs = [job("Photo library backup", min(now + 1800, end_of_today), 0), job("Weekly copy", now + 3 * 86400, 1)]
    outages = {"configured": True, "targets": ["example.net", "192.0.2.53"], "error": None, "state": "down", "since": now - 600,
               "last_check": now - 40, "keep_days": 30, "failing": 1, "watch_since": now - 86400 * 20,
               "outages": [{"started": now - 600, "ended": None, "seconds": None},
                           {"started": now - 3 * 86400, "ended": now - 3 * 86400 + 400, "seconds": 400}]}
    admin = {"setup_needed": False, "person": {"id": "p1", "name": "Ann", "role": "admin"}}
    log_reply = {"name": "Photo library backup", "log": ["INFO: sample line"], "truncated": False, "message": None,
                 "task": {"started": now - 120, "ended": now - 60, "status": "OK", "running": False}}
    for width, height, label in ((1280, 900, "desktop"), (390, 844, "phone")):
        ctx, page, errors = new_page(browser, width, height, theme="dark")
        install_routes(page, overrides={"/api/vms": vms, "/api/session": admin, "/api/activity": {"items": [], "limit": 2000, "truncated": False},
                                        "/api/jobs": {"configured": True, "error": None, "jobs": jobs},
                                        "/api/internet-outages": outages})
        page.route("**/api/jobs/*/log", lambda route, request: route.fulfill(json=log_reply))
        tag = f"when words {label} ({width}px)"

        page.goto(url + "#vms")
        page.wait_for_selector("#vms-body .card.vm", state="attached", timeout=10000)
        lines = page.locator("#vms-body .stopped-by").all_inner_texts()
        check(f"{tag}: a stop today shows the time alone",
              len(lines) == 2 and "today" in lines[0] and clock.search(lines[0]) is not None and not month.search(lines[0]), str(lines))
        check(f"{tag}: a stop on another day shows the date with its month name",
              len(lines) == 2 and month.search(lines[1]) is not None and "/" not in lines[1] and "today" not in lines[1], str(lines))

        page.goto(url + "#backups")
        page.wait_for_selector("article.job")
        soon = page.locator(".job", has_text="Photo library backup").inner_text()
        soon_next = re.split(r"next run", soon, maxsplit=1, flags=re.I)[1].strip().split("\n")[0]  # the label is CSS-uppercased
        check(f"{tag}: next run today shows the time alone", clock.search(soon_next) is not None
              and not weekday.search(soon_next) and not month.search(soon_next), soon_next)
        later = page.locator(".job", has_text="Weekly copy").inner_text()
        later_next = re.split(r"next run", later, maxsplit=1, flags=re.I)[1].strip().split("\n")[0]
        check(f"{tag}: next run on another day shows the month name, no weekday",
              month.search(later_next) is not None and not weekday.search(later_next), later_next)
        page.locator(".job", has_text="Photo library backup").click()
        page.wait_for_selector("#job-log-dialog[open] [data-testid=job-log-text]")
        started = page.locator("#job-log-dialog .sm", has_text="Started").first.inner_text()  # only the Started line, not the log text
        check(f"{tag}: the job log shows Started and ended as times alone",
              re.search(r"Started \d{1,2}:\d{2}(?: [AP]M)?, ended \d{1,2}:\d{2}(?: [AP]M)?", started) is not None
              and not month.search(started) and not weekday.search(started), started[:160])
        page.keyboard.press("Escape")

        page.goto(url + "#services")
        page.wait_for_selector("#internet:not([hidden])")
        whens = page.locator("#internet td[data-label=When]").all_inner_texts()
        check(f"{tag}: an outage today shows the time alone, an older one the month name",
              len(whens) == 2 and clock.search(whens[0]) is not None and not month.search(whens[0])
              and month.search(whens[1]) is not None and not weekday.search(whens[1]) and not weekday.search(whens[0]), str(whens))
        check(f"{tag}: no console errors", not errors, "; ".join(errors[:2]))
        ctx.close()


def backup_off_items_checks(browser, url):
    """#289: an item the owner turned off does not keep its job grey. A group with every other item OK and fresh is green,
    with the badge "OK: 2 of 2, 1 off". A group with no OK item (all off, or one not checked) stays grey.
    The mocked API carries the states the server sends (jobs.py, pytest covers the words). Sample data; 1280 and 390 px."""
    def item(name, state, words, age=None):
        return {"name": name, "schedule": "Daily 03:50", "note": "", "state": state, "words": words, "result": "done" if state == "ok" else "",
                "age": age}

    def group(name, state, words, items):
        return {"index": 0, "name": name, "kind": "backup", "source": None, "what": "Sample group.", "runs_on": "services host",
                "schedule": "Daily 03:50", "destination": "NAS backup share", "note": "", "state": state, "words": words,
                "age": 3600 if state == "ok" else None, "result": "", "items": items}

    listed = [
        group("Photo group", "ok", "OK: 2 of 2, 1 off", [item("Photos", "ok", "OK", 3600), item("Music", "ok", "OK", 3600), item("Old share", "off", "Turned off by owner")]),
        group("All off group", "off", "Off: 2 of 2", [item("Share one", "off", "Turned off by owner"), item("Share two", "off", "Turned off by owner")]),
        group("Unchecked group", "not_checked", "Not checked: 1 of 2, 1 off", [item("Fresh one", "not_checked", "Not checked"), item("Old one", "off", "Turned off by owner")]),
    ]
    for width, height, label in ((1280, 900, "desktop"), (390, 844, "phone")):
        ctx, page, errors = new_page(browser, width, height, theme="dark")
        install_routes(page, overrides={"/api/jobs": {"configured": True, "error": None, "jobs": listed}})
        page.goto(url + "#backups")
        page.wait_for_selector("article.job")
        tag = f"off items ({label})"
        green = page.locator("article.job.green")
        check(f"{tag}: the group with every other item OK and fresh is green", green.count() == 1
              and "Photo group" in green.first.inner_text(), str(green.count()))
        badge = page.locator("article.job", has_text="Photo group").locator(".svc-state").inner_text().strip()
        check(f"{tag}: the badge names the off item apart", badge == "OK: 2 of 2, 1 off", badge)
        check(f"{tag}: a group with all items off stays grey", "green" not in (page.locator("article.job", has_text="All off group").get_attribute("class") or ""))
        check(f"{tag}: a group with no OK item stays grey", "green" not in (page.locator("article.job", has_text="Unchecked group").get_attribute("class") or ""))
        card = page.locator("article.job", has_text="Photo group")
        card.scroll_into_view_if_needed()
        shot = pathlib.Path(tempfile.gettempdir()) / f"issue-289-backups-{label}.png"
        card.screenshot(path=str(shot))
        check(f"{tag}: card screenshot saved", shot.exists(), str(shot))
        check(f"{tag}: no horizontal page overflow", overflow_of(page) <= 0, f"overflow {overflow_of(page)}px")
        check(f"{tag}: no console errors", not errors, "; ".join(errors[:2]))
        ctx.close()


def chore_done_checks(browser, url):
    """Issue #30: once a chore is done its line goes away by itself, the Family count drops, and no reminder
    outside the page is offered or allowed by default. Sample data only; the mock flips the chore on its POST."""
    member = {"setup_needed": False, "person": {"id": "p1", "name": "Sam", "role": "member"}}
    chores, calendar = family_sample()
    chores = {**chores,
              "items": chores["items"] + [{"chore_id": "c3", "title": "Dishes", "person_id": "p1", "points": 2, "due": None,
                                           "repeat": "daily", "date": chores["week"], "done": None, "editable_today": True}],
              "totals": {"p1": {"due": 2, "done": 1, "points": 3, "points_due": 5}, "p2": chores["totals"]["p2"]}}
    key = "homelab.chore-nudge"
    ctx, page, errors = new_page(browser, 1280, 900, theme="light")
    hour = datetime.datetime.now().hour
    quiet = {"on": True, "quietStart": (hour + 12) % 24, "quietEnd": (hour + 13) % 24, "seen": ""}
    ctx.add_init_script(f"if (!localStorage.getItem('{key}')) localStorage.setItem('{key}', JSON.stringify({{ p1: {json.dumps(quiet)}, p2: {json.dumps(quiet)} }}))")
    install_routes(page, overrides={"/api/chores": chores, "/api/calendar": calendar, "/api/session": member})
    done_ids = set()

    def chores_now(route, request):
        if request.method == "POST" and "/done" in request.url:
            done_ids.add(urlparse(request.url).path.split("/")[3])
            return route.fulfill(json={"ok": True})
        if request.method == "GET" and urlparse(request.url).path == "/api/chores":
            data = json.loads(json.dumps(chores))
            for item in data["items"]:
                if item["chore_id"] in done_ids:
                    item["done"] = "2026-12-26T09:00:00Z"
            return route.fulfill(json=data)
        return route.fallback()
    page.route("**/api/chores**", chores_now)
    page.goto(url)
    page.wait_for_selector("#tab-family")
    page.wait_for_function("document.querySelector('#tab-family .nudge-count') !== null", timeout=10000)
    page.click("#tab-family")
    page.wait_for_selector("#family-view .subtabs")
    page.locator("#family-view .subtabs button", has_text="Chores").click()
    page.wait_for_selector("#family-view .family-cards")
    lines = lambda: page.locator("#family-view .nudge-line").all_inner_texts()
    check("chore done: before ticking, Sam has a line", any("Sam" in x for x in lines()), str(lines()))
    page.get_by_label("Dishes on", exact=False).first.check()
    page.wait_for_function("document.querySelector('#tab-family .nudge-count')?.textContent === '1'", timeout=10000)
    check("chore done: Sam's line goes away once his chore is done", not any("Sam" in x for x in lines()) and any("Mia" in x for x in lines()), str(lines()))
    check("chore done: the Family count drops from 2 to 1", page.inner_text("#tab-family .nudge-count") == "1", page.inner_text("#tab-family"))
    perm = page.evaluate("typeof Notification === 'undefined' ? 'none' : Notification.permission")
    check("chore done: no outside-page reminder permission is granted by default", perm != "granted", perm)
    settings_text = page.locator("#family-view .nudge-settings").inner_text() if page.locator("#family-view .nudge-settings").count() else ""
    check("chore done: reminder settings offer no outside-page or phone reminder", "Home Assistant" not in settings_text and "phone" not in settings_text.lower() and "speaker" not in settings_text.lower(), settings_text[:120])
    check("chore done: no console errors", not errors, "; ".join(errors[:3]))
    ctx.close()


def trend_png_checks(browser, url):
    """#290: the service trend charts have no Save PNG button (the owner removed them from the cards). The five charts
    still draw, the page does not scroll sideways, and there are no console errors. The over-time pop-up keeps its PNG
    (chart-png group). Desktop and phone. Sample data only."""
    now = int(time.time())
    arr_rows = [
        {"name": "Sonarr", "ok": True, "stale": False, "error": None, "queued": 11, "stuck": 10, "imported_recent": 18, "missing": 534, "warnings": 0, "at": now},
        {"name": "Radarr", "ok": True, "stale": False, "error": None, "queued": 0, "stuck": 0, "imported_recent": 5, "missing": 62, "warnings": 2, "at": now},
    ]
    nzb = {"ok": True, "stale": False, "error": None, "download_mbps": 12.5, "queue_items": 3, "remaining_mb": 1200,
           "total_mb": 2000, "time_left_s": 96, "paused": False, "at": now}
    calibre = {"ok": True, "stale": False, "error": None, "books": 515, "at": now, "recent": []}
    speed = {"configured": True, "url": "https://192.0.2.70", "plan": {"down_mbps": 100, "up_mbps": None},
             "row": {"ok": True, "stale": False, "error": None, "state": "ok", "download_mbps": 32.75, "upload_mbps": 105.39,
                     "ping_ms": 29, "ran_at": "2026-12-23 10:00", "status": "completed", "old": False, "at": now}}
    normal = {"/api/nzbget": {"configured": True, "row": nzb}, "/api/arr": {"configured": True, "rows": arr_rows},
              "/api/calibre": {"configured": True, "row": calibre}, "/api/speedtest-tracker": speed}
    pts = [[now - 7200, 4.0], [now - 3600, 9.5], [now - 300, 12.5]]
    kept = {"keep_days": 30, "sample_minutes": 5, "series": {
        "nzbget_mbps": {"label": "NZBGet download speed", "points": pts},
        "speed_down_mbps": {"label": "Download speed tests", "points": pts},
        "arr_imports_sonarr": {"label": "Sonarr imports", "points": [[now - 3600, 12], [now - 300, 18]]},
        "arr_imports_radarr": {"label": "Radarr imports", "points": pts},
        "calibre_books": {"label": "Books in the library", "points": pts},
    }}
    for width, label in ((1280, "desktop"), (390, "phone")):
        ctx, page, errors = new_page(browser, width, 900, theme="dark")
        install_routes(page, overrides={**normal, "/api/service-history": kept})
        page.goto(url + "#services")
        page.wait_for_selector("#nzbget polyline")
        check(f"trend no PNG {label}: the five trend charts still draw", page.locator("polyline.svc-trend-line").count() >= 5,
              f"{page.locator('polyline.svc-trend-line').count()} lines")
        check(f"trend no PNG {label}: no service card has a Save PNG button",
              page.locator("#services button", has_text="Save PNG").count() == 0 and page.locator(".svc-trend-png").count() == 0,
              f"{page.locator('#services button', has_text='Save PNG').count()} buttons")
        check(f"trend no PNG {label}: the over-time pop-up keeps its Save PNG", page.locator("#history-png").count() == 1)
        check(f"trend no PNG {label}: no horizontal page overflow", overflow_of(page) <= 0, f"overflow {overflow_of(page)}px")
        check(f"trend no PNG {label}: no console errors", not errors, "; ".join(errors[:2]))
        ctx.close()


def pihole_frame_checks(browser, url):
    """#154 finding 9: a Pi-hole card has the same frame as the media cards (name, status pill, figures), with a
    long host name at desktop and phone width, and a blocking-paused card. Sample data only (192.0.2.x)."""
    long_name = "Sample Pi-hole Resolver Behind The Front Door Rack"
    def fig(name, blocked, total, up=True):
        return {"name": name, "ok": True, "stale": False, "error": None, "blocked_today": blocked, "total_queries": total,
                "dns_up": up, "at": 1798000000}
    rows = {"hosts": [fig(long_name, 310, 1200), fig("backup", 280, 1100, up=False)]}
    for width, label in ((1280, "desktop"), (390, "phone")):
        ctx, page, errors = new_page(browser, width, 900, theme="dark")
        install_routes(page, overrides={"/api/pihole": rows})
        page.goto(url + "#services")
        page.wait_for_selector("#pihole .pihole-card")
        cards = page.locator("#pihole .pihole-card.svc")
        check(f"pihole frame {label}: both Pi-hole cards use the media card frame", cards.count() == 2, f"{cards.count()} cards")
        check(f"pihole frame {label}: the status pill says Blocking on, and Blocking paused when paused",
              cards.nth(0).locator(".svc-pill.good", has_text="Blocking on").count() == 1
              and cards.nth(1).locator(".svc-pill.warn", has_text="Blocking paused").count() == 1)
        check(f"pihole frame {label}: the long host name is shown in full",
              long_name in cards.nth(0).locator(".pihole-head b").inner_text())
        check(f"pihole frame {label}: no sideways scroll", overflow_of(page) <= 0, f"overflow {overflow_of(page)}px")
        check(f"pihole frame {label}: no console errors", not errors, "; ".join(errors[:2]))
        ctx.close()


def vm_pair_checks(browser, url):
    """#287: on a VM card, Open console and Power off... share one row, half width each, like Reboot and Shutdown.
    A lone button takes the full row. Buttons are 44 px high at 390 px. Power off... still opens its pop-up and sends
    nothing on opening. Sample VMs only (vm_example_b running with a console, vm_example_a stopped with one,
    vm_example_c running without one); the mocked API is called, no real VM is touched."""
    console_base = "https://pve.example.com:8006/?console=kvm&novnc=1&vmid="
    vms = [dict(v, console=f"{console_base}{v['vmid']}&node=NODE") if v["vmid"] in (101, 110) else dict(v) for v in S.VMS]
    box_js = """(name) => {
        const card = [...document.querySelectorAll('#vms-body .card')].find(c => c.querySelector('h3') && c.querySelector('h3').textContent.trim() === name);
        if (!card) return null;
        const pair = card.querySelector('.btn-pair');
        const r = el => { const b = el.getBoundingClientRect(); return { top: b.top, width: b.width, height: b.height }; };
        return { pair: pair ? r(pair) : null,
                 kids: pair ? [...pair.children].map(r) : [],
                 kidText: pair ? [...pair.children].map(k => k.textContent.trim()) : [],
                 kidClass: pair ? [...pair.children].map(k => k.className) : [],
                 directBtns: [...card.querySelectorAll('.btns > button')].map(r) };
    }"""
    for width, height in ((1280, 900), (390, 844)):
        actions = []
        ctx, page, errors = new_page(browser, width, height, theme="dark")
        install_routes(page, overrides={"/api/vms": vms}, actions=actions)
        page.goto(url + "#metrics")
        page.wait_for_selector("#vms-body .card", state="attached")
        open_folded(page, "vms")
        tag = f"vm pair ({width}px)"

        both = page.evaluate(box_js, "vm_example_b")
        check(f"{tag}: a running VM with a console has both buttons in one row",
              both is not None and len(both["kids"]) == 2 and abs(both["kids"][0]["top"] - both["kids"][1]["top"]) < 1,
              str(both and both["kidText"]))
        if both and len(both["kids"]) == 2:
            w0, w1 = both["kids"][0]["width"], both["kids"][1]["width"]
            half = (both["pair"]["width"] - 8) / 2
            check(f"{tag}: the two buttons are half width each",
                  abs(w0 - half) < 2 and abs(w1 - half) < 2, f"{w0:.1f} {w1:.1f} half {half:.1f}")
            check(f"{tag}: the two buttons are the same labels and colours as before",
                  both["kidText"] == ["Open console", "Power off…"]
                  and "btn-console" in both["kidClass"][0] and "btn-stop" in both["kidClass"][1],
                  str(both["kidText"]) + " " + str(both["kidClass"]))
            if width == 390:  # the 44 px rule is for touch and phone widths; desktop keeps its existing 36 px
                check(f"{tag}: both buttons are at least 44 px high", min(k["height"] for k in both["kids"]) >= 44,
                      str([round(k["height"]) for k in both["kids"]]))
            btns = both["directBtns"]
            check(f"{tag}: Reboot and Shutdown still share one row, half width each",
                  len(btns) == 2 and abs(btns[0]["top"] - btns[1]["top"]) < 1
                  and all(abs(b["width"] - (btns[0]["width"] + btns[1]["width"]) / 2) < 2 for b in btns),
                  str([(round(b["top"]), round(b["width"])) for b in btns]))
        for name, expect in (("vm_example_a", "Open console"), ("vm_example_c", "Power off…")):
            one = page.evaluate(box_js, name)
            ok = one is not None and len(one["kids"]) == 1 and abs(one["kids"][0]["width"] - one["pair"]["width"]) < 2 and one["kidText"] == [expect]
            check(f"{tag}: a lone {expect} takes the full row ({name})", ok, str(one and (one["kidText"], one["kids"])))
            if one and one["kids"] and width == 390:
                check(f"{tag}: the lone button on {name} is at least 44 px high", one["kids"][0]["height"] >= 44, str(round(one["kids"][0]["height"])))

        card = page.locator("#vms-body .card", has_text="vm_example_b")
        card.scroll_into_view_if_needed()
        shot = pathlib.Path(tempfile.gettempdir()) / f"issue-287-vm-card-{width}.png"
        card.screenshot(path=str(shot))
        check(f"{tag}: card screenshot saved", shot.exists(), str(shot))

        power = card.get_by_role("button", name="Power off…")
        power.click()
        page.wait_for_selector("#form-dialog[open]")
        check(f"{tag}: Power off… still opens its pop-up", "Power off vm_example_b?" in page.inner_text("#form-dialog"))
        check(f"{tag}: opening it sends nothing to the server", not [a for a in actions if a[0] == "POST"], str(actions)[:200])
        page.keyboard.press("Escape")
        check(f"{tag}: no console errors", not errors, "; ".join(errors[:2]))
        ctx.close()


def chore_done_checks(browser, url):
    """Issue #30: once a chore is done its line goes away by itself, the Family count drops, and no reminder
    outside the page is offered or allowed by default. Sample data only; the mock flips the chore on its POST."""
    member = {"setup_needed": False, "person": {"id": "p1", "name": "Sam", "role": "member"}}
    chores, calendar = family_sample()
    chores = {**chores,
              "items": chores["items"] + [{"chore_id": "c3", "title": "Dishes", "person_id": "p1", "points": 2, "due": None,
                                           "repeat": "daily", "date": chores["week"], "done": None, "editable_today": True}],
              "totals": {"p1": {"due": 2, "done": 1, "points": 3, "points_due": 5}, "p2": chores["totals"]["p2"]}}
    key = "homelab.chore-nudge"
    ctx, page, errors = new_page(browser, 1280, 900, theme="light")
    hour = datetime.datetime.now().hour
    quiet = {"on": True, "quietStart": (hour + 12) % 24, "quietEnd": (hour + 13) % 24, "seen": ""}
    ctx.add_init_script(f"if (!localStorage.getItem('{key}')) localStorage.setItem('{key}', JSON.stringify({{ p1: {json.dumps(quiet)}, p2: {json.dumps(quiet)} }}))")
    install_routes(page, overrides={"/api/chores": chores, "/api/calendar": calendar, "/api/session": member})
    done_ids = set()

    def chores_now(route, request):
        if request.method == "POST" and "/done" in request.url:
            done_ids.add(urlparse(request.url).path.split("/")[3])
            return route.fulfill(json={"ok": True})
        if request.method == "GET" and urlparse(request.url).path == "/api/chores":
            data = json.loads(json.dumps(chores))
            for item in data["items"]:
                if item["chore_id"] in done_ids:
                    item["done"] = "2026-12-26T09:00:00Z"
            return route.fulfill(json=data)
        return route.fallback()
    page.route("**/api/chores**", chores_now)
    page.goto(url)
    page.wait_for_selector("#tab-family")
    page.wait_for_function("document.querySelector('#tab-family .nudge-count') !== null", timeout=10000)
    page.click("#tab-family")
    page.wait_for_selector("#family-view .subtabs")
    page.locator("#family-view .subtabs button", has_text="Chores").click()
    page.wait_for_selector("#family-view .family-cards")
    lines = lambda: page.locator("#family-view .nudge-line").all_inner_texts()
    check("chore done: before ticking, Sam has a line", any("Sam" in x for x in lines()), str(lines()))
    page.get_by_label("Dishes on", exact=False).first.check()
    page.wait_for_function("document.querySelector('#tab-family .nudge-count')?.textContent === '1'", timeout=10000)
    check("chore done: Sam's line goes away once his chore is done", not any("Sam" in x for x in lines()) and any("Mia" in x for x in lines()), str(lines()))
    check("chore done: the Family count drops from 2 to 1", page.inner_text("#tab-family .nudge-count") == "1", page.inner_text("#tab-family"))
    perm = page.evaluate("typeof Notification === 'undefined' ? 'none' : Notification.permission")
    check("chore done: no outside-page reminder permission is granted by default", perm != "granted", perm)
    settings_text = page.locator("#family-view .nudge-settings").inner_text() if page.locator("#family-view .nudge-settings").count() else ""
    check("chore done: reminder settings offer no outside-page or phone reminder", "Home Assistant" not in settings_text and "phone" not in settings_text.lower() and "speaker" not in settings_text.lower(), settings_text[:120])
    check("chore done: no console errors", not errors, "; ".join(errors[:3]))
    ctx.close()


def trend_png_checks(browser, url):
    """#290: the service trend charts have no Save PNG button (the owner removed them from the cards). The five charts
    still draw, the page does not scroll sideways, and there are no console errors. The over-time pop-up keeps its PNG
    (chart-png group). Desktop and phone. Sample data only."""
    now = int(time.time())
    arr_rows = [
        {"name": "Sonarr", "ok": True, "stale": False, "error": None, "queued": 11, "stuck": 10, "imported_recent": 18, "missing": 534, "warnings": 0, "at": now},
        {"name": "Radarr", "ok": True, "stale": False, "error": None, "queued": 0, "stuck": 0, "imported_recent": 5, "missing": 62, "warnings": 2, "at": now},
    ]
    nzb = {"ok": True, "stale": False, "error": None, "download_mbps": 12.5, "queue_items": 3, "remaining_mb": 1200,
           "total_mb": 2000, "time_left_s": 96, "paused": False, "at": now}
    calibre = {"ok": True, "stale": False, "error": None, "books": 515, "at": now, "recent": []}
    speed = {"configured": True, "url": "https://192.0.2.70", "plan": {"down_mbps": 100, "up_mbps": None},
             "row": {"ok": True, "stale": False, "error": None, "state": "ok", "download_mbps": 32.75, "upload_mbps": 105.39,
                     "ping_ms": 29, "ran_at": "2026-12-23 10:00", "status": "completed", "old": False, "at": now}}
    normal = {"/api/nzbget": {"configured": True, "row": nzb}, "/api/arr": {"configured": True, "rows": arr_rows},
              "/api/calibre": {"configured": True, "row": calibre}, "/api/speedtest-tracker": speed}
    pts = [[now - 7200, 4.0], [now - 3600, 9.5], [now - 300, 12.5]]
    kept = {"keep_days": 30, "sample_minutes": 5, "series": {
        "nzbget_mbps": {"label": "NZBGet download speed", "points": pts},
        "speed_down_mbps": {"label": "Download speed tests", "points": pts},
        "arr_imports_sonarr": {"label": "Sonarr imports", "points": [[now - 3600, 12], [now - 300, 18]]},
        "arr_imports_radarr": {"label": "Radarr imports", "points": pts},
        "calibre_books": {"label": "Books in the library", "points": pts},
    }}
    for width, label in ((1280, "desktop"), (390, "phone")):
        ctx, page, errors = new_page(browser, width, 900, theme="dark")
        install_routes(page, overrides={**normal, "/api/service-history": kept})
        page.goto(url + "#services")
        page.wait_for_selector("#nzbget polyline")
        check(f"trend no PNG {label}: the five trend charts still draw", page.locator("polyline.svc-trend-line").count() >= 5,
              f"{page.locator('polyline.svc-trend-line').count()} lines")
        check(f"trend no PNG {label}: no service card has a Save PNG button",
              page.locator("#services button", has_text="Save PNG").count() == 0 and page.locator(".svc-trend-png").count() == 0,
              f"{page.locator('#services button', has_text='Save PNG').count()} buttons")
        check(f"trend no PNG {label}: the over-time pop-up keeps its Save PNG", page.locator("#history-png").count() == 1)
        check(f"trend no PNG {label}: no horizontal page overflow", overflow_of(page) <= 0, f"overflow {overflow_of(page)}px")
        check(f"trend no PNG {label}: no console errors", not errors, "; ".join(errors[:2]))
        ctx.close()


def pihole_frame_checks(browser, url):
    """#154 finding 9: a Pi-hole card has the same frame as the media cards (name, status pill, figures), with a
    long host name at desktop and phone width, and a blocking-paused card. Sample data only (192.0.2.x)."""
    long_name = "Sample Pi-hole Resolver Behind The Front Door Rack"
    def fig(name, blocked, total, up=True):
        return {"name": name, "ok": True, "stale": False, "error": None, "blocked_today": blocked, "total_queries": total,
                "dns_up": up, "at": 1798000000}
    rows = {"hosts": [fig(long_name, 310, 1200), fig("backup", 280, 1100, up=False)]}
    for width, label in ((1280, "desktop"), (390, "phone")):
        ctx, page, errors = new_page(browser, width, 900, theme="dark")
        install_routes(page, overrides={"/api/pihole": rows})
        page.goto(url + "#services")
        page.wait_for_selector("#pihole .pihole-card")
        cards = page.locator("#pihole .pihole-card.svc")
        check(f"pihole frame {label}: both Pi-hole cards use the media card frame", cards.count() == 2, f"{cards.count()} cards")
        check(f"pihole frame {label}: the status pill says Blocking on, and Blocking paused when paused",
              cards.nth(0).locator(".svc-pill.good", has_text="Blocking on").count() == 1
              and cards.nth(1).locator(".svc-pill.warn", has_text="Blocking paused").count() == 1)
        check(f"pihole frame {label}: the long host name is shown in full",
              long_name in cards.nth(0).locator(".pihole-head b").inner_text())
        check(f"pihole frame {label}: no sideways scroll", overflow_of(page) <= 0, f"overflow {overflow_of(page)}px")
        check(f"pihole frame {label}: no console errors", not errors, "; ".join(errors[:2]))
        ctx.close()


def group_log_checks(browser, url):
    """#283: a grouped job's pop-up lists each item with its status, last run and its own saved log, or the
    plain reason none can be read. One log opens at a time. Sample names only; replies are mocked here."""
    group = {"name": "Sample group", "kind": "automation", "source": None, "what": "Sample checks.", "runs_on": "lab host",
             "schedule": "", "destination": "", "note": "", "index": 0, "state": "failed", "words": "Failed: 1 of 3", "age": 7200,
             "items": [{"name": "sample-one", "schedule": "every hour", "words": "OK", "state": "ok", "age": 7200, "restore": None},
                       {"name": "sample-two", "schedule": "every hour", "words": "Failed", "state": "failed", "age": 7200, "restore": None},
                       {"name": "sample-three", "schedule": "every day", "words": "Not checked", "state": "not_checked", "age": None, "restore": None}],
             "restore": None}
    reply = {"name": "Sample group", "log": None, "truncated": False, "task": None, "message": None, "items": [
        {"name": "sample-one", "log": ["INFO: 12 of 12 names", "[line removed: it may hold a secret]", "INFO: all matched"], "truncated": False,
         "message": None, "status": "OK", "state": "ok", "age": 7200, "result": "12 of 12 names", "task": None},
        {"name": "sample-two", "log": ["INFO: connect timed out after 10 s"], "truncated": False,
         "message": None, "status": "Failed", "state": "failed", "age": 7200, "result": "timed out", "task": None},
        {"name": "sample-three", "log": None, "truncated": False, "task": None, "status": "Not checked", "state": "not_checked", "age": None,
         "message": "No log has been saved for the last run yet."}]}
    for width, label in ((1280, "desktop"), (390, "phone")):
        ctx, page, errors = new_page(browser, width, 900, theme="dark")
        install_routes(page, overrides={"/api/jobs": {"configured": True, "error": None, "jobs": [group]}})
        page.route("**/api/jobs/0/log", lambda route, request: route.fulfill(json=reply))
        page.goto(url + "#backups")
        page.wait_for_selector("article.job")
        page.locator(".job", has_text="Sample group").click()
        page.wait_for_selector("#job-log-dialog[open] [data-testid=job-log-missing]")
        dialog = page.locator("#job-log-dialog")
        text = dialog.inner_text()
        check(f"group logs {label}: every item is listed with its status and last run",
              all(name in text for name in ("sample-one", "sample-two", "sample-three")) and "last run" in text, text[:160])
        lasts = [t.strip() for t in page.locator("[data-testid=item-last-run]").all_inner_texts()]
        check(f"group logs {label}: each item reads Last run: <age>, <result>, or Not read",
              len(lasts) == 3 and lasts[0].startswith("Last run:") and "12 of 12 names" in lasts[0]
              and "timed out" in lasts[1] and lasts[2] == "Last run: Not read", str(lasts))
        check(f"group logs {label}: an item with no saved log says why",
              "No log has been saved" in page.locator("[data-testid=job-log-missing]").inner_text())
        page.locator("#job-log-dialog button", has_text="Show log").first.click()
        page.wait_for_selector("#job-log-dialog pre.log")
        check(f"group logs {label}: Show log opens that item's log, with a secret line removed",
              "all matched" in page.locator("#job-log-dialog pre.log").inner_text()
              and "[line removed: it may hold a secret]" in page.locator("#job-log-dialog pre.log").inner_text())
        page.locator("#job-log-dialog button", has_text="Show log").first.click()  # the first item now reads Hide log
        check(f"group logs {label}: only one item log is open at a time",
              page.locator("#job-log-dialog pre.log").count() == 1
              and "connect timed out" in page.locator("#job-log-dialog pre.log").inner_text())
        check(f"group logs {label}: no sideways scroll", overflow_of(page) <= 0, f"overflow {overflow_of(page)}px")
        page.screenshot(path=f"/tmp/issue-283-group-log-{label}.png")
        check(f"group logs {label}: no console errors", not errors, "; ".join(errors[:2]))
        ctx.close()


def updates_popup_checks(browser, url):
    """#284: the Proxmox and Containers update cards open one pop-up: every package (security first, current version
    only where Proxmox gives it) and each container's result per host. Keyboard works too. Sample names only."""
    now = int(time.time())
    pkgs = []
    for i in range(60):
        origin = None if i % 4 == 3 else ("Proxmox" if i % 4 in (0, 2) else "Debian")  # 30 Proxmox, 15 Debian, 15 not given
        pkgs.append({"name": f"sample-pkg-{i + 1:02d}", "origin": origin,
                     "current": None if i % 4 == 3 else f"3.{i % 7}.{max(i % 9 - 1, 0)}-{i % 5}", "new": f"3.{i % 7}.{i % 9}-{i % 5 + 1}"})
    upd = {"configured": True, "row": {"ok": True, "error": None, "total": 60, "security": None, "security_known": False,
                                       "origins": [{"origin": "Proxmox", "count": 30}, {"origin": "Debian", "count": 15}, {"origin": "not given", "count": 15}],
                                       "names": [p["name"] for p in pkgs[:8]], "packages": pkgs, "listed_all": True, "age_known": False}}
    img = {"configured": True, "enabled": True, "hosts": [
        {"host": "lab-host-1", "ok": True, "checked_at": now - 4 * 3600, "rows": [
            {"name": "web-sample", "image": "example.net/web:stable", "state": "newer", "word": "Newer image available"},
            {"name": "db-sample", "image": "postgres:16.2 (digest pinned)", "state": "pinned", "word": "Pinned"},
            {"name": "cache-sample", "image": "example.net/cache:1.4", "state": "rate", "word": "Can't check: registry rate limit reached"}]},
        {"host": "lab-host-2", "ok": False, "checked_at": None, "rows": []}]}
    for width, label in ((1280, "desktop"), (390, "phone")):
        ctx, page, errors = new_page(browser, width, 900, theme="dark")
        install_routes(page, overrides={"/api/updates": upd, "/api/image-updates": img})
        page.goto(url + "#services")
        page.wait_for_timeout(1500)
        page.wait_for_selector("#updates:visible", timeout=10000)
        page.locator("#updates .pihole-card", has_text="Proxmox host").click()
        page.wait_for_selector("#job-log-dialog[open] table")
        text = page.locator("#job-log-dialog").inner_text()
        rows = page.locator("#job-log-dialog table").first.locator("tbody tr")
        check(f"updates popup {label}: every package is listed (60)", rows.count() == 60, f"{rows.count()} rows")
        check(f"updates popup {label}: the heading gives the count and says security is not known",
              "60 to upgrade, security: not known" in text, text[:120])
        check(f"updates popup {label}: the split by Origin is given",
              "From Proxmox 30" in text and "From Debian 15" in text and "Origin not given 15" in text, text[:200])
        first_origins = [rows.nth(i).locator("td").nth(1).inner_text() for i in range(4)]
        check(f"updates popup {label}: packages stay in Proxmox's order, each with its Origin",
              first_origins == ["Proxmox", "Debian", "Proxmox", "Not given by Proxmox"], str(first_origins))
        check(f"updates popup {label}: no Security badge or Security first claim",
              "Security first" not in text and page.locator("#job-log-dialog .svc-state.bad", has_text="Security").count() == 0)
        check(f"updates popup {label}: a missing current version is said, not left blank",
              rows.nth(3).locator("td").nth(2).inner_text() == "Not given by Proxmox")
        check(f"updates popup {label}: containers are listed per host with their result",
              "lab-host-1" in text and "Newer image available" in text and "Pinned" in text and "lab-host-2" in text
              and "could not be read" in text)
        check(f"updates popup {label}: the package list's age is said when packages are listed",
              "The package list's age is not known here." in text)
        amber = page.evaluate("""() => {
            const probe = document.createElement('span');
            probe.style.color = 'var(--warn)';
            document.body.appendChild(probe);
            const want = getComputedStyle(probe).color;
            probe.remove();
            const newer = [...document.querySelectorAll('#job-log-dialog .svc-state.warn')];
            const others = [...document.querySelectorAll('#job-log-dialog .svc-state')].filter(el => !el.classList.contains('warn'));
            return { want, warn: newer.map(el => el.textContent.trim()), colours: newer.map(el => getComputedStyle(el).color),
                     othersWarn: others.filter(el => getComputedStyle(el).color === want).map(el => el.textContent.trim()) };
        }""")
        check(f"updates popup {label}: 'Newer image available' is in the warning colour, with its word",
              amber["warn"] == ["Newer image available"] and amber["colours"] == [amber["want"]], str(amber))
        check(f"updates popup {label}: no other result uses the warning colour", not amber["othersWarn"], str(amber["othersWarn"]))
        check(f"updates popup {label}: no sideways scroll", overflow_of(page) <= 0, f"overflow {overflow_of(page)}px")
        page.screenshot(path=f"/tmp/issue-284-updates-{label}.png")
        page.keyboard.press("Escape")
        page.locator("#updates .pihole-card", has_text="Containers").focus()
        page.keyboard.press("Enter")
        page.wait_for_selector("#job-log-dialog[open] table")
        check(f"updates popup {label}: the Containers card opens it from the keyboard",
              page.locator("#job-log-dialog").inner_text().count("Proxmox host") == 1)
        page.keyboard.press("Escape")
        check(f"updates popup {label}: no console errors", not errors, "; ".join(errors[:2]))
        ctx.close()


def arr_warnings_checks(browser, url):
    """#285: a Sonarr card opens its health warnings: level, plain message, and a help link only when http or https.
    A javascript: link, a secret-looking message and a private address are never shown. Keyboard works. Sample data only."""
    now = int(time.time())
    warnings = [
        {"level": "error", "message": "Download client sample-client is unavailable because of repeated failures.", "help": "https://example.net/wiki/download-client"},
        {"level": "warning", "message": "Indexer sample-indexer is not reachable at [address removed]. Last check failed with a timeout.", "help": ""},
        {"level": "notice", "message": "<img src=x onerror=alert(1)> Root folder /sample/tv is not set up. [line removed: it may hold a secret]", "help": ""},
    ]
    row = {"name": "Sonarr", "ok": True, "stale": False, "error": None, "queued": 12, "stuck": 0, "imported_recent": 5,
           "missing": 3, "warnings": len(warnings), "warning_list": warnings, "at": now}
    for width, label in ((1280, "desktop"), (390, "phone")):
        ctx, page, errors = new_page(browser, width, 900, theme="dark")
        install_routes(page, overrides={"/api/arr": {"configured": True, "rows": [row]}})
        page.goto(url + "#services")
        page.wait_for_selector("#sonarr:not([hidden])", timeout=10000)
        page.locator("#sonarr .pihole-card", has_text="Sonarr").click()
        page.wait_for_selector("#job-log-dialog[open]")
        text = page.locator("#job-log-dialog").inner_text()
        check(f"arr warnings {label}: the Sonarr card opens the list with its count",
              "Sonarr: 3 health warnings" in text and "Download client sample-client" in text, text[:120])
        check(f"arr warnings {label}: each warning shows its level",
              "Error" in text and "Warning" in text and "Notice" in text)
        links = page.locator("#job-log-dialog a")
        hrefs = [links.nth(i).get_attribute("href") for i in range(links.count())]
        check(f"arr warnings {label}: only the http or https help link is a link",
              hrefs == ["https://example.net/wiki/download-client"], str(hrefs))
        check(f"arr warnings {label}: a message that looks like markup is shown as text, not run",
              "<img src=x onerror=alert(1)>" in text and page.locator("#job-log-dialog img").count() == 0)
        check(f"arr warnings {label}: a secret-looking line is removed, and a private address is not shown",
              "[line removed: it may hold a secret]" in text and "192.168" not in text and "[address removed]" in text)
        check(f"arr warnings {label}: no sideways scroll", overflow_of(page) <= 0, f"overflow {overflow_of(page)}px")
        badges = page.evaluate("""() => {
            const job = document.querySelector('#job-log-dialog .job');
            const badge = job && job.querySelector('.svc-state');
            return !job || !badge ? null : [badge.getBoundingClientRect().width, job.getBoundingClientRect().width];
        }""")
        check(f"arr warnings {label}: the level badge is a small pill, not the full width of the row",
              badges is not None and badges[0] < badges[1] / 2, str(badges))
        page.screenshot(path=f"/tmp/issue-285-arr-{label}.png")
        page.keyboard.press("Escape")
        page.locator("#sonarr .pihole-card", has_text="Sonarr").focus()
        page.keyboard.press("Enter")
        page.wait_for_selector("#job-log-dialog[open]")
        check(f"arr warnings {label}: Enter opens the list from the keyboard",
              "health warnings" in page.locator("#job-log-dialog").inner_text())
        page.keyboard.press("Escape")
        check(f"arr warnings {label}: no console errors", not errors, "; ".join(errors[:2]))
        ctx.close()

    # A Radarr that has never been read: its card and pop-up say so; neither shows a count of zero (#285 review)
    unread = {"name": "Radarr", "ok": False, "stale": False, "error": "Connection refused by sample host", "queued": None,
              "stuck": 0, "imported_recent": 0, "missing": 0, "warnings": 0, "warning_list": [], "at": now}
    for width, label in ((1280, "desktop"), (390, "phone")):
        ctx, page, errors = new_page(browser, width, 900, theme="dark")
        install_routes(page, overrides={"/api/arr": {"configured": True, "rows": [unread]}})
        page.goto(url + "#services")
        page.wait_for_selector("#radarr:not([hidden])", timeout=10000)
        card_text = page.locator("#radarr").inner_text()
        check(f"arr unread {label}: the card says the health warnings could not be read, not 'No health warnings'",
              "could not be read" in card_text.lower() and "No health warnings" not in card_text, card_text[:160])
        page.locator("#radarr .pihole-card", has_text="Radarr").click()
        page.wait_for_selector("#job-log-dialog[open]")
        text = page.locator("#job-log-dialog").inner_text()
        check(f"arr unread {label}: the pop-up says Radarr could not be read",
              "Radarr: could not be read" in text and "The health warnings could not be read." in text, text[:160])
        check(f"arr unread {label}: the pop-up does not say 'No health warnings' or show a count of zero",
              "No health warnings" not in text and "0 health warning" not in text, text[:160])
        check(f"arr unread {label}: no console errors", not errors, "; ".join(errors[:2]))
        ctx.close()


def tab_width_checks(browser, url):
    """Every top-level tab at 360, 390 and 1280 px, with the default sample data: no page-wide sideways scroll and no
    console or page errors. The per-screen checks above cover single screens; this one catches a tab that only breaks
    on a phone."""
    for tab in ("bookmarks", "metrics", "backups", "services", "family", "settings"):
        for width in (360, 390, 1280):
            ctx, page, errors = new_page(browser, width, 800, theme="dark")
            overrides = {}
            if tab == "family":
                chores, calendar = family_sample()
                overrides = {"/api/chores": chores, "/api/calendar": calendar}
            install_routes(page, overrides=overrides)
            page.goto(url)
            page.wait_for_selector(f"#tab-{tab}")
            page.click(f"#tab-{tab}")
            page.wait_for_timeout(400)
            check(f"tabs {width}: {tab} has no sideways scroll", overflow_of(page) <= 0, f"overflow {overflow_of(page)}px")
            check(f"tabs {width}: {tab} raises no console errors", not errors, "; ".join(errors)[:200])
            ctx.close()


def config_transfer_checks(browser, url):
    """#365: Settings has Import and export. Export downloads config (no secrets). Import previews, asks, applies, keeps previous copy, reports missing secrets. Rejects damaged/unsupported. Desktop and phone. Sample data only."""
    site = RealApp(with_settings=True)
    # seed some config and a job
    (pathlib.Path(site.folder.name) / "backup_jobs.json").write_text(json.dumps({"jobs":[{"name":"VM backups","kind":"backup","what":"Backs up VMs","runs_on":"pve-node","schedule":"Daily 02:00","destination":"backup-share","note":"","items":[]}]}))
    httpx.put(f"{site.url}/api/config/settings/BACKUP_WARN_DAYS", json={"value":"3"}, cookies={"homelab_session": site.token}, headers={"Origin": site.url}).raise_for_status()

    r = httpx.get(f"{site.url}/api/config/export", cookies={"homelab_session": site.token})
    check("config transfer: export status", r.status_code == 200, str(r.status_code))
    payload = r.json()
    check("config transfer: export has format/version", payload.get("format") == "homelab-dashboard-config" and payload.get("version") == 1, str(payload.keys()))
    check("config transfer: export has config/bookmarks/jobs", isinstance(payload.get("config"), dict) and isinstance(payload.get("bookmarks"), dict) and isinstance(payload.get("jobs"), list), str(payload.keys()))
    check("config transfer: export contains setting", payload["config"].get("BACKUP_WARN_DAYS") == "3", str(payload["config"].get("BACKUP_WARN_DAYS")))
    check("config transfer: export contains job", len(payload["jobs"]) == 1 and payload["jobs"][0]["name"] == "VM backups", str(payload.get("jobs")))
    dump = json.dumps(payload)
    check("config transfer: export has no secret values", "PVE_TOKEN_SECRET" not in dump and "HA_TOKEN" not in dump and "password" not in dump.lower(), "secret-like key found")

    bad = httpx.post(f"{site.url}/api/config/import/preview", json={"nope": True}, cookies={"homelab_session": site.token}, headers={"Origin": site.url})
    check("config transfer: bad file rejected", bad.status_code == 400, str(bad.status_code) + " " + bad.text[:120])
    badv = httpx.post(f"{site.url}/api/config/import/preview", json={"format":"homelab-dashboard-config","version":99,"config":{},"bookmarks":{"groups":[]},"jobs":[]}, cookies={"homelab_session": site.token}, headers={"Origin": site.url})
    check("config transfer: bad version rejected", badv.status_code == 400, str(badv.status_code))
    badj = httpx.post(f"{site.url}/api/config/import/preview", json={"format":"homelab-dashboard-config","version":1,"config":{},"bookmarks":{"groups":[]},"jobs":[{"name":"x","kind":"nope"}]}, cookies={"homelab_session": site.token}, headers={"Origin": site.url})
    check("config transfer: bad jobs rejected", badj.status_code == 400, str(badj.status_code))

    changed = json.loads(json.dumps(payload))
    changed["config"]["BACKUP_WARN_DAYS"] = "5"
    changed["jobs"][0]["name"] = "VM backups nightly"
    prev = httpx.post(f"{site.url}/api/config/import/preview", json=changed, cookies={"homelab_session": site.token}, headers={"Origin": site.url})
    check("config transfer: preview ok", prev.status_code == 200, str(prev.status_code) + " " + prev.text[:200])
    pdata = prev.json()
    names = [c["name"] for c in pdata.get("settings_changes", [])]
    check("config transfer: preview shows setting change", "BACKUP_WARN_DAYS" in names, str(pdata.get("settings_changes")))
    check("config transfer: preview shows jobs change", pdata.get("jobs_will_change") is True, str(pdata))

    imp = httpx.post(f"{site.url}/api/config/import", json=changed, cookies={"homelab_session": site.token}, headers={"Origin": site.url})
    check("config transfer: import ok", imp.status_code == 200, str(imp.status_code) + " " + imp.text[:200])
    after = httpx.get(f"{site.url}/api/config/export", cookies={"homelab_session": site.token}).json()
    check("config transfer: setting imported", after["config"].get("BACKUP_WARN_DAYS") == "5", str(after["config"].get("BACKUP_WARN_DAYS")))
    check("config transfer: job imported", after["jobs"][0]["name"] == "VM backups nightly", str(after["jobs"]))
    prev_copy = pathlib.Path(site.folder.name) / "config-import-previous.json"
    check("config transfer: previous copy kept", prev_copy.exists(), str(prev_copy))
    if prev_copy.exists():
        prev_payload = json.loads(prev_copy.read_text())
        check("config transfer: previous copy has old value", prev_payload["config"].get("BACKUP_WARN_DAYS") == "3", str(prev_payload["config"].get("BACKUP_WARN_DAYS")))

    needs = json.loads(json.dumps(payload))
    needs["config"]["PLEX_URL"] = "http://plex.local:32400"
    prev2 = httpx.post(f"{site.url}/api/config/import/preview", json=needs, cookies={"homelab_session": site.token}, headers={"Origin": site.url}).json()
    missing = [s["key"] for s in prev2.get("secrets_needed", [])]
    check("config transfer: missing secret reported", "PLEX_TOKEN" in missing, str(prev2.get("secrets_needed")))

    for idx, (label, width, height) in enumerate((("desktop", 1280, 900), ("phone", 390, 844))):
        ctx, page, errors = signed_in_page(site, browser, width, height, theme="dark")
        page.goto(site.url + "#settings")
        settings_page(page, "transfer")
        section = page.locator('[data-card="config-transfer"]')
        section.wait_for()
        check(f"config transfer ({label}): section visible", section.is_visible(), "not visible")

        with page.expect_download() as dl_info:
            section.get_by_role("button", name="Export configuration").click()
        download = dl_info.value
        suggested = download.suggested_filename
        check(f"config transfer ({label}): export downloads json", suggested.endswith(".json") and "homelab-config" in suggested, suggested)

        import json as _json, tempfile as _tf, os as _os
        ui_payload = json.loads(json.dumps(payload))
        day_val = "7" if idx == 0 else "9"
        job_name = f"VM backups UI {label}"
        ui_payload["config"]["BACKUP_WARN_DAYS"] = day_val
        ui_payload["jobs"][0]["name"] = job_name
        tmp = _tf.NamedTemporaryFile("w", delete=False, suffix=".json")
        _json.dump(ui_payload, tmp); tmp.close()
        section.locator('input[type="file"]').set_input_files(tmp.name)
        page.locator('[data-card="import-preview"]').wait_for()
        preview_text = page.locator('[data-card="import-preview"]').inner_text()
        check(f"config transfer ({label}): preview shown", "What will change" in preview_text and "BACKUP_WARN_DAYS" in preview_text, preview_text[:200])
        page.once("dialog", lambda d: d.accept())
        section.get_by_role("button", name="Import this configuration").click()
        page.get_by_text("Configuration imported.").wait_for()
        after_ui = httpx.get(f"{site.url}/api/config/export", cookies={"homelab_session": site.token}).json()
        check(f"config transfer ({label}): import applied", after_ui["config"].get("BACKUP_WARN_DAYS") == day_val and after_ui["jobs"][0]["name"] == job_name, str(after_ui["config"].get("BACKUP_WARN_DAYS")))
        _os.unlink(tmp.name)

        bad_tmp = _tf.NamedTemporaryFile("w", delete=False, suffix=".json")
        bad_tmp.write("{not json"); bad_tmp.close()
        section.locator('input[type="file"]').set_input_files(bad_tmp.name)
        page.get_by_text("The file is not valid JSON.").wait_for()
        check(f"config transfer ({label}): bad json rejected in UI", True, "ok")
        _os.unlink(bad_tmp.name)

        bad2 = _tf.NamedTemporaryFile("w", delete=False, suffix=".json")
        _json.dump({"format":"homelab-dashboard-config","version":99,"config":{},"bookmarks":{"groups":[]},"jobs":[]}, bad2); bad2.close()
        section.locator('input[type="file"]').set_input_files(bad2.name)
        page.get_by_text("This export file version is not supported.").wait_for()
        check(f"config transfer ({label}): unsupported version rejected in UI", True, "ok")
        _os.unlink(bad2.name)

        check(f"config transfer ({label}): no sideways scroll", overflow_of(page) <= 0, str(overflow_of(page)))
        real = [e for e in errors if "status of 503" not in e and "status of 400" not in e]
        check(f"config transfer ({label}): no console errors", not real, "; ".join(real[:2]))
        ctx.close()


def main():
    SHOTS.mkdir(parents=True, exist_ok=True)
    srv, url = serve_static()
    metrics_url = url + "#metrics"
    with sync_playwright() as p:
        browser = p.chromium.launch(args=["--host-resolver-rules=MAP dashboard.test 127.0.0.1"])

        groups = {
            "overview": lambda: overview_checks(browser, url),
            "backups": lambda: backup_checks(browser, metrics_url),
            "job-logs": lambda: job_log_checks(browser, url),
            "group-logs": lambda: group_log_checks(browser, url),
            "updates-popup": lambda: updates_popup_checks(browser, url),
            "arr-warnings": lambda: arr_warnings_checks(browser, url),
            "certificates": lambda: certificate_checks(browser, metrics_url),
            "local-ca": lambda: local_ca_checks(browser, url),
            "cert-details": lambda: cert_detail_checks(browser, metrics_url),
            "chart-readout": lambda: chart_readout_checks(browser, url),
            "ages": lambda: section_age_checks(browser, metrics_url),
            "dropdowns": lambda: select_checks(browser),
            "bookmarks": lambda: bookmarks_checks(browser, url),
            "compact": lambda: compact_checks(browser, url),
            "smarthome": lambda: (smarthome_checks(browser, url), smarthome_dial_checks(browser, url)),
            "internet-outages": lambda: internet_outage_checks(browser, url),
            "internet-settings": lambda: internet_settings_checks(browser, url),
            "smarthome-settings": lambda: smarthome_settings_checks(browser, url),
        "config-transfer": lambda: config_transfer_checks(browser, url),
            "morning-settings": lambda: morning_settings_checks(browser, url),
            "linux-trends": lambda: linux_trend_checks(browser, url),
            "home-layout": lambda: home_layout_checks(browser, url),
            "backup-restore": lambda: backup_restore_checks(browser, url),
            "pihole-pair": lambda: pihole_pair_checks(browser, url),
            "pihole-frame": lambda: pihole_frame_checks(browser, url),
            "settings": lambda: settings_checks(browser, url),
            "settings-audit": lambda: settings_audit_checks(browser, url),
            "tokens": lambda: tokens_checks(browser, url),
            "address-suggest": lambda: address_suggest_checks(browser, url),
            "search": lambda: search_checks(browser, url),
            "alerts": lambda: alert_history_checks(browser, url),
            "changes": lambda: changes_checks(browser, url),
            "container-width": lambda: container_width_checks(browser, url),
            "container-cache": lambda: container_cache_checks(browser, url),
            "container-refresh-loop": lambda: container_refresh_loop_checks(browser, url),
            "container-history": lambda: container_history_checks(browser, url),
            "csv-export": lambda: csv_export_checks(browser, url),
            "activity-log": lambda: activity_log_checks(browser, url),
            "console-link": lambda: console_link_checks(browser, url),
            "bindery-card": lambda: bindery_card_checks(browser, url),
            "github-card": lambda: github_card_checks(browser, url),
            "contrast-theme": lambda: contrast_theme_checks(browser, url),
            "button-size": lambda: button_size_checks(browser, url),
            "install": lambda: install_checks(browser, url),
            "install-tab": lambda: installed_tab_checks(browser, url),
            "chart-png": lambda: chart_png_checks(browser, url),
            "updates-card": lambda: updates_card_checks(browser, url),
            "updates-popup-origin": lambda: updates_popup_origin_checks(browser, url),
            "image-updates-card": lambda: image_updates_card_checks(browser, url),
            "image-updates-long-names": lambda: image_updates_long_names_checks(browser, url),
            "phone-card-buttons": lambda: phone_card_button_checks(browser, url),
            "stopped-by": lambda: stopped_by_checks(browser, url),
            "backup-off-items": lambda: backup_off_items_checks(browser, url),
            "when-words": lambda: when_words_checks(browser, url),
            "stop-hold": lambda: stop_hold_checks(browser, url),
            "phone-layout": lambda: phone_layout_checks(browser, url),
            "restore-test": lambda: restore_test_checks(browser, url),
            "restore-record": lambda: restore_record_checks(browser, url),
            "phone-titles": lambda: phone_title_checks(browser, url),
            "review-faults": lambda: (review_fault_checks(browser, url), review_fault_more_checks(browser, url)),
            "speedtracker": lambda: speedtracker_checks(browser, url),
            "ntfy-topic": lambda: ntfy_topic_checks(browser, url),
            "settings-days": lambda: settings_day_checks(browser, url),
            "restart-notice": lambda: restart_notice_checks(browser, url),
            "vm-memory-host": lambda: vm_memory_host_checks(browser, url),
            "container-settings": lambda: container_settings_checks(browser, url),
            "activity-cap": lambda: activity_cap_checks(browser, url),
            "history-cap": lambda: history_cap_checks(browser, url),
            "stored-data": lambda: stored_data_checks(browser, url),
            "touch-buttons": lambda: touch_button_checks(browser, url),
            "filter-style": lambda: filter_style_checks(browser, url),
            "touch-targets": lambda: touch_buttons_checks(browser, url),
            "header-one": lambda: header_one_checks(browser, url),
            "smart-disks": lambda: smart_disk_checks(browser, url),
            "disk-wording": lambda: disk_wording_checks(browser, url),
            "disk-limits": lambda: disk_limit_checks(browser, url),
            "infra": lambda: infra_layout_checks(browser, url),
            "when-words": lambda: when_words_checks(browser, url),
            "vm-pair": lambda: vm_pair_checks(browser, url),
            "vm-host-backups": lambda: vm_host_backup_checks(browser, url),
            "folded": lambda: folded_card_checks(browser, url),
            "folded-states": lambda: folded_state_checks(browser, url),
            "jobs": lambda: backups_checks(browser, url),
            "services": lambda: (services_checks(browser, url), services_grid_checks(browser, url)),
            "service-charts": lambda: services_chart_checks(browser, url),
            "service-trends": lambda: service_trend_checks(browser, url),
            "trend-png": lambda: trend_png_checks(browser, url),
            "trend-switch": lambda: trend_switch_checks(browser, url),
            "signin": lambda: (signin_checks(browser, url), gate_checks(browser, url)),
            "signin-fixes": lambda: signin_fixes_checks(browser, url),
            "linux": lambda: linux_checks(browser, url),
            "newest-cards": lambda: newest_card_checks(browser, url),
            "hosthealth": lambda: host_report_checks(browser, url),
            "hosthealth-frame": lambda: host_report_frame_checks(browser),
            "attention": lambda: attention_checks(browser, url),
            "containers-attention": lambda: containers_attention_checks(browser, url),
            "host-rows": lambda: host_rows_checks(browser, url),
            "disks-hosts": lambda: disks_hosts_checks(browser, url),
            "status-badges": lambda: status_badges_checks(browser, url),
            "storage-columns": lambda: storage_columns_checks(browser, url),
            "containers-one-press": lambda: containers_one_press_checks(browser, url),
            "heading-items": lambda: heading_items_checks(browser, url),
            "attention-summary": lambda: attention_summary_checks(browser, url),
            "attention-reasons": lambda: attention_reasons_checks(browser, url),
            "wake": lambda: wake_checks(browser, url),
            "family": lambda: family_checks(browser, url),
            "chore-nudge": lambda: chore_nudge_checks(browser, url),
            "chore-done": lambda: chore_done_checks(browser, url),
            "outside-calendar": lambda: outside_calendar_checks(browser, url),
            "calendar-sources": lambda: calendar_source_checks(browser, url),
            "calendar-panel": lambda: calendar_panel_checks(browser, url),
            "shots": lambda: overview_shots(browser, url),
            "fallback": lambda: fallback_checks(browser, url),
            "185-review": lambda: issue185_review_checks(browser, url),
            "header-row": lambda: header_one_row_checks(browser, url),
            "session-retry": lambda: session_retry_checks(browser, url),
            "tab-widths": lambda: tab_width_checks(browser, url),
        }
        unknown = set(sys.argv[1:]) - groups.keys()
        if unknown:
            sys.exit(f"No such checks: {', '.join(sorted(unknown))}. There are: {', '.join(groups)}")
        for name in sys.argv[1:] or groups:
            groups[name]()
        browser.close()
    srv.shutdown()
    failed = [r for r in results if not r[1]]
    print(f"\n{len(results) - len(failed)} passed, {len(failed)} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
