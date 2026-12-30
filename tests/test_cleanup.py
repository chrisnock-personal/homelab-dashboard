"""Clean-up candidates: parsing of sample podman and virsh output, read-only commands, and the API.
Offline only: invented names and 192.0.2.x addresses, a fake SSH runner, no real host."""
import json
import re
from datetime import datetime, timezone

import pytest

import cleanup
from app import SshError, load_settings, parse_cleanup_days, parse_name_list
from conftest import fake_ssh, pve_settings

NOW = 1_800_000_000.0  # a fixed "now" for every test
DAY = 86400
LIBVIRT_TARGET = "deploy@192.0.2.12"

IMAGES = json.dumps([
    {"Id": "aaaa1111bbbb2222cccc", "RepoTags": ["docker.io/example/app-old:1"], "Created": int(NOW - 90 * DAY),
     "Size": 500_000_000, "Containers": 0, "Dangling": False},
    {"Id": "bbbb1111cccc2222dddd", "RepoTags": ["docker.io/example/app-used:2"], "Created": int(NOW - 90 * DAY),
     "Size": 300_000_000, "Containers": 1, "Dangling": False},
    {"Id": "cccc1111dddd2222eeee", "RepoTags": ["docker.io/example/app-new:3"], "Created": int(NOW - 3 * DAY),
     "Size": 100_000_000, "Containers": 0, "Dangling": False},
    {"Id": "dddd1111eeee2222ffff", "RepoTags": ["docker.io/example/keep-me:4"], "Created": int(NOW - 90 * DAY),
     "Size": 50_000_000, "Containers": 0, "Dangling": False},
    {"Id": "eeee1111ffff2222aaaa", "RepoTags": None, "Created": int(NOW - 40 * DAY),
     "Size": 10_000_000, "Containers": 0, "Dangling": True},
])
CONTAINERS = json.dumps([
    {"Names": ["web-example"], "State": "running", "Exited": False, "ExitedAt": -62135596800,
     "Created": int(NOW - 90 * DAY)},
    {"Names": ["job-old"], "State": "exited", "Exited": True, "ExitedAt": int(NOW - 45 * DAY)},
    {"Names": ["job-recent"], "State": "exited", "Exited": True, "ExitedAt": int(NOW - 2 * DAY)},
    {"Names": ["job-no-time"], "State": "exited", "Exited": True, "ExitedAt": -62135596800},
])
VOLUMES = json.dumps([
    {"Name": "data-orphan", "Mountpoint": "/var/lib/containers/example", "Driver": "local"},
    {"Name": "keep-volume", "Mountpoint": "/var/lib/containers/keep", "Driver": "local"},
])
DF = json.dumps([
    {"Type": "Images", "Total": 5, "Active": 2, "RawSize": 960_000_000, "RawReclaimable": 600_000_000},
    {"Type": "Containers", "Total": 4, "Active": 1, "RawSize": 80_000_000, "RawReclaimable": 40_000_000},
    {"Type": "Local Volumes", "Total": 2, "Active": 0, "RawSize": 0, "RawReclaimable": 0},
])
PODMAN_OUT = (IMAGES + "\n---CONTAINERS---\n" + CONTAINERS + "\n---VOLUMES---\n" + VOLUMES
              + "\n---DF---\n" + DF)

# Real `virsh -r` output with invented names and paths, in the line form the command prints.
LIBVIRT_OUT = """\
PINFO default Name:           default
PINFO default Capacity:       100.00 GiB
PINFO default Available:      60.00 GiB
PINFO default
VOL default  Name   Path   Type   Capacity   Allocation
VOL default ---------------------------------------------
VOL default  qa-box.qcow2 /srv/example/qa-box.qcow2 file 10.00 GiB 2.00 GiB
VOL default  old-base.qcow2 /srv/example/old-base.qcow2 file 4.00 GiB 1.50 GiB
VOL default  stray.iso /srv/example/stray.iso file 700.00 MiB 700.00 MiB
STATE qa-box running
LOG qa-box 1800000000
DISK qa-box vda /srv/example/qa-box.qcow2 Capacity: 10737418240 Allocation: 2147483648 Physical: 2147483648
SNAP qa-box  Name   Creation Time   State
SNAP qa-box  ----------------------------
STATE tmp-run shut off
LOG tmp-run 1799000000
DISK tmp-run vda /srv/example/old-base.qcow2 Capacity: 4294967296 Allocation: 1610612736 Physical: 1610612736
SNAP tmp-run  clean  2026-11-01 10:00:00 +0000 shutoff
SNAP tmp-run  after-run  2026-11-02 10:00:00 +0000 shutoff
MEM 8388608
"""


def libvirt_result(out=LIBVIRT_OUT, keep=frozenset(), throwaway=frozenset(), days=30):
    return cleanup.parse_libvirt(out, NOW, days, frozenset(keep), frozenset(throwaway))


# ---------- podman: candidates ----------
def test_podman_flags_old_unused_images_only():
    r = cleanup.parse_podman(PODMAN_OUT, NOW, 30, frozenset({"docker.io/example/keep-me"}))
    by = {i["name"]: i for i in r["images"]}
    assert by["docker.io/example/app-old:1"]["candidate"] is True
    assert by["docker.io/example/app-old:1"]["in_use"] is False
    assert by["docker.io/example/app-used:2"]["candidate"] is False  # in use
    assert by["docker.io/example/app-new:3"]["candidate"] is False  # younger than 30 days
    assert by["docker.io/example/keep-me:4"]["kept"] is True and by["docker.io/example/keep-me:4"]["candidate"] is False


def test_podman_dangling_image_is_named_by_id_and_can_be_flagged():
    r = cleanup.parse_podman(PODMAN_OUT, NOW, 30, frozenset())
    dangling = next(i for i in r["images"] if i["name"].startswith("<none>"))
    assert dangling["candidate"] is True and dangling["age_days"] == 40


def test_podman_containers_stopped_past_the_limit_are_flagged():
    r = cleanup.parse_podman(PODMAN_OUT, NOW, 30, frozenset())
    by = {c["name"]: c for c in r["containers"]}
    assert by["job-old"]["candidate"] is True and by["job-old"]["stopped_days"] == 45
    assert by["job-recent"]["candidate"] is False
    assert by["web-example"]["candidate"] is False and by["web-example"]["stopped_days"] is None


def test_stopped_container_with_no_exit_time_is_listed_not_flagged():
    by = {c["name"]: c for c in cleanup.parse_podman(PODMAN_OUT, NOW, 30, frozenset())["containers"]}
    assert by["job-no-time"]["stopped_days"] is None and by["job-no-time"]["candidate"] is False


def test_podman_volumes_are_the_unmounted_ones_and_keep_list_protects_them():
    r = cleanup.parse_podman(PODMAN_OUT, NOW, 30, frozenset({"keep-volume"}))
    by = {v["name"]: v for v in r["volumes"]}
    assert by["data-orphan"]["candidate"] is True
    assert by["keep-volume"]["kept"] is True and by["keep-volume"]["candidate"] is False


def test_podman_reclaimable_as_df_reports_it():
    r = cleanup.parse_podman(PODMAN_OUT, NOW, 30, frozenset())
    assert r["reclaimable"] == {"images": 600_000_000, "containers": 40_000_000, "volumes": 0}


def test_podman_non_json_is_a_clear_error_not_a_crash():
    with pytest.raises(cleanup.CleanupError, match="not JSON"):
        cleanup.parse_podman("not json\n---CONTAINERS---\n[]\n---VOLUMES---\n[]\n---DF---\n[]", NOW, 30, frozenset())


def test_podman_empty_output_is_empty_lists():
    r = cleanup.parse_podman("[]\n---CONTAINERS---\n[]\n---VOLUMES---\n[]\n---DF---\n[]", NOW, 30, frozenset())
    assert r["images"] == [] and r["containers"] == [] and r["volumes"] == []


def test_keep_matches_tag_name_part_too():
    r = cleanup.parse_podman(PODMAN_OUT, NOW, 30, frozenset({"docker.io/example/keep-me"}))
    assert next(i for i in r["images"] if i["name"].endswith("keep-me:4"))["kept"] is True


# ---------- libvirt: nested VMs, orphans, headroom ----------
def test_libvirt_running_vm_with_disk_and_headroom():
    r = libvirt_result()
    vm = next(v for v in r["vms"] if v["name"] == "qa-box")
    assert vm["state"] == "running" and vm["off_days"] is None
    assert vm["disks"] == [{"target": "vda", "pool": "default", "virtual": 10737418240, "used": 2147483648}]
    assert "no snapshot named clean" in vm["flags"]
    assert r["free_ram"] == 8388608 * 1024
    assert r["pools"] == [{"name": "default", "available": 60 * 1024**3, "capacity": 100 * 1024**3}]


def test_libvirt_shut_off_throwaway_with_old_clean_snapshot():
    vm = next(v for v in libvirt_result(throwaway={"tmp-run"})["vms"] if v["name"] == "tmp-run")
    assert vm["state"] == "shut off" and vm["throwaway"] is True
    assert vm["off_days"] == int((NOW - 1799000000) // DAY)  # 11 days
    assert "throwaway VM still here after its run" in vm["flags"]
    assert "clean snapshot older than 30 days" in vm["flags"]
    assert "shut off for" not in " ".join(vm["flags"])  # only 11 days off
    assert [s["name"] for s in vm["snapshots"]] == ["clean", "after-run"]
    assert vm["snapshots"][0]["age_days"] == int((NOW - datetime(2026, 11, 1, 10, tzinfo=timezone.utc).timestamp()) // DAY)


def test_libvirt_shut_off_for_long_is_flagged_but_a_kept_vm_is_not():
    out = LIBVIRT_OUT.replace("LOG tmp-run 1799000000", "LOG tmp-run 1700000000")
    assert "shut off for" in " ".join(next(v for v in libvirt_result(out=out)["vms"] if v["name"] == "tmp-run")["flags"])
    kept = next(v for v in libvirt_result(out=out, keep={"tmp-run"})["vms"] if v["name"] == "tmp-run")
    assert kept["kept"] is True and not any("shut off" in f or "throwaway" in f for f in kept["flags"])


def test_libvirt_orphans_are_volumes_no_vm_uses():
    orphans = {o["name"]: o for o in libvirt_result()["orphans"]}
    assert "qa-box.qcow2" not in orphans  # in use
    assert orphans["stray.iso"]["candidate"] is True
    assert "old-base.qcow2" not in orphans  # used by tmp-run, so not an orphan


def test_libvirt_keep_protects_an_orphan():
    orphans = {o["name"]: o for o in libvirt_result(keep={"stray.iso"})["orphans"]}
    assert orphans["stray.iso"]["candidate"] is False


def test_human_sizes_as_virsh_prints_them():
    assert cleanup.parse_human_size("10.00 GiB") == 10 * 1024**3
    assert cleanup.parse_human_size("88.70 KiB") == int(88.70 * 1024)
    assert cleanup.parse_human_size("55.00 B") == 55
    assert cleanup.parse_human_size("12 furlongs") is None
    assert cleanup.parse_human_size("") is None


def test_age_days_treats_podman_zero_date_and_missing_as_unknown():
    assert cleanup.age_days(None, NOW) is None
    assert cleanup.age_days(-62135596800, NOW) is None
    assert cleanup.age_days(int(NOW - 3 * DAY), NOW) == 3


# ---------- read-only: what the commands are allowed to run ----------
def test_virsh_commands_are_all_read_only():
    for sub in re.findall(r"virsh (\S+)", cleanup.LIBVIRT_CLEANUP_CMD):
        assert sub == "-r", f"virsh without -r would not be read-only: {sub}"
    for word in ("undefine", "destroy", "shutdown", "start", "snapshot-delete", "vol-delete", "rm ", "prune"):
        assert word not in cleanup.LIBVIRT_CLEANUP_CMD


def test_podman_commands_only_list_and_report():
    allowed = {"images", "ps", "volume", "system"}
    for sub in re.findall(r"podman (\S+)", cleanup.PODMAN_CLEANUP_CMD):
        assert sub in allowed, sub
    assert "prune" not in cleanup.PODMAN_CLEANUP_CMD and "rm" not in cleanup.PODMAN_CLEANUP_CMD.split()


# ---------- config ----------
@pytest.mark.parametrize("raw, expected", [("", 30), ("14", 14), ("0", 30), ("abc", 30), ("99999", 30)])
def test_cleanup_days(raw, expected):
    assert parse_cleanup_days(raw) == expected


def test_name_list_drops_blanks_and_keeps_names():
    assert parse_name_list(" a , ,b,c ") == frozenset({"a", "b", "c"})


def test_settings_default_has_no_libvirt_and_30_days():
    s = load_settings({})
    assert s.libvirt_host == "" and s.cleanup_days == 30 and s.cleanup_keep == frozenset()


# ---------- API ----------
def test_cleanup_api_one_host_unreachable_does_not_blank_the_other(client_factory):
    ssh = fake_ssh({"deploy@192.0.2.10": PODMAN_OUT, "deploy@192.0.2.11": SshError("connection refused")})
    body = client_factory(settings=pve_settings(), ssh=ssh).get("/api/cleanup").json()
    a = next(h for h in body["hosts"] if h["host"] == "container-host-a")
    b = next(h for h in body["hosts"] if h["host"] == "container-host-b")
    assert a["ok"] is True and any(i["candidate"] for i in a["images"])
    assert b["ok"] is False and b["error"] and b["images"] == []  # "not checked", never zero
    assert body["libvirt"] is None


def test_cleanup_api_libvirt_unreachable_says_what_is_needed(client_factory):
    settings = pve_settings(libvirt_host=LIBVIRT_TARGET, cleanup_keep=frozenset({"keep-me"}))
    ssh = fake_ssh({"deploy@192.0.2.10": PODMAN_OUT, "deploy@192.0.2.11": PODMAN_OUT,
                    LIBVIRT_TARGET: SshError("Permission denied")})
    body = client_factory(settings=settings, ssh=ssh).get("/api/cleanup").json()
    assert body["libvirt"]["ok"] is False
    assert "libvirt group" in body["libvirt"]["error"]
    assert body["keep"] == ["keep-me"] and body["old_days"] == 30


def test_cleanup_api_libvirt_ok_and_read_only_commands_reached_ssh(client_factory):
    ssh = fake_ssh({"deploy@192.0.2.10": PODMAN_OUT, "deploy@192.0.2.11": PODMAN_OUT, LIBVIRT_TARGET: LIBVIRT_OUT})
    body = client_factory(settings=pve_settings(libvirt_host=LIBVIRT_TARGET), ssh=ssh).get("/api/cleanup").json()
    assert body["libvirt"]["ok"] is True and body["libvirt"]["vms"][0]["name"] == "qa-box"
    sent = [cmd for _, cmd in ssh.calls]
    assert sent and all(("virsh -r" in c) or c.startswith("podman") for c in sent)


def test_cleanup_api_no_hosts_configured(client_factory):
    body = client_factory(settings=pve_settings(podman_hosts={})).get("/api/cleanup").json()
    assert body["hosts"] == [] and body["libvirt"] is None


def test_cleanup_page_has_no_delete_control():
    from pathlib import Path
    page = (Path(__file__).resolve().parent.parent / "static" / "index.html").read_text(encoding="utf-8")
    start = page.index('id="cleanup"')
    end = page.index("</section>", start)
    block = page[start:end]
    assert not re.search(r"delete|remove|prune|destroy", block, re.IGNORECASE)


def test_podman6_image_names_come_from_names_field():
    # podman 6 puts image tags in "Names", not "RepoTags" (invented sample, same shape).
    images = json.dumps([
        {"Id": "f00d1111aaaa2222bbbb", "Names": ["docker.io/example/old-tool:9"], "RepoTags": None,
         "Created": int(NOW - 90 * DAY), "Size": 42_000_000, "Containers": 0, "Dangling": False},
        {"Id": "f00d3333cccc4444dddd", "Names": ["docker.io/example/keep-me:4"], "RepoTags": None,
         "Created": int(NOW - 90 * DAY), "Size": 7_000_000, "Containers": 0, "Dangling": False},
    ])
    out = images + "\n---CONTAINERS---\n[]\n---VOLUMES---\n[]\n---DF---\n[]"
    result = cleanup.parse_podman(out, NOW, 30, frozenset({"docker.io/example/keep-me"}))
    by_name = {img["name"]: img for img in result["images"]}
    assert "docker.io/example/old-tool:9" in by_name
    assert by_name["docker.io/example/old-tool:9"]["candidate"] is True
    assert by_name["docker.io/example/keep-me:4"]["kept"] is True
    assert by_name["docker.io/example/keep-me:4"]["candidate"] is False
    assert not any(img["name"].startswith("<none>") for img in result["images"])


def test_real_podman6_fixture_names_tagged_images_and_keeps_them():
    # tests/fixtures/podman6-images.json: trimmed `podman images --format json` from a podman 6 host
    # (Ids cut to 12 chars, Labels/History/RepoDigests removed, no addresses).
    from pathlib import Path
    raw = (Path(__file__).parent / "fixtures" / "podman6-images.json").read_text()
    now = 1797901479 + 40 * DAY  # about 40 days after the newest image was created
    result = cleanup.parse_podman(raw + "\n---CONTAINERS---\n[]\n---VOLUMES---\n[]\n---DF---\n[]",
                                  now, 30, frozenset({"localhost/sample-app:5c62a88"}))
    names = [img["name"] for img in result["images"]]
    assert "localhost/sample-app:5c62a88" in names
    assert "localhost/sample-tool:fa63171" in names
    assert "localhost/sample-cpu:latest" in names
    assert not any(n.startswith("<none> 539da54c3ef2") for n in names)
    by_name = {img["name"]: img for img in result["images"]}
    assert by_name["localhost/sample-app:5c62a88"]["kept"] is True
    assert by_name["localhost/sample-app:5c62a88"]["candidate"] is False
    assert by_name["localhost/sample-tool:fa63171"]["in_use"] is True
    # The two dangling images are unused and old enough at this "now", so both are candidates.
    dangling = [img for img in result["images"] if img["name"].startswith("<none> ")]
    assert len(dangling) == 2 and all(img["candidate"] for img in dangling)
