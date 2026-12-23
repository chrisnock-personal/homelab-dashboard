"""The last good container list per host, served at once (#139), and what the change log takes from it."""
import threading

import causes
from container_cache import UNREADABLE_AFTER, ContainerCache, change_inputs

HOSTS = {"container-host-a": "deploy@192.0.2.10", "container-host-b": "deploy@192.0.2.11"}


def good(name, target, rows=(("web", "running"),)):
    return {"host": name, "host_ip": target.split("@", 1)[1], "ok": True, "error": None,
            "containers": [{"name": n, "status": s, "host": name} for n, s in rows]}


def bad(name, target, error="ssh failed"):
    return {"host": name, "host_ip": target.split("@", 1)[1], "ok": False, "error": error, "containers": []}


class Clock:
    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now


def make(answer, clock=None):
    return ContainerCache(lambda name, target: answer(name, target), timeout=5.0, clock=clock or Clock())


def by_host(data):
    return {h["host"]: h for h in data["hosts"]}


def test_first_read_waits_for_every_host_and_is_fresh():
    cache = make(lambda name, target: good(name, target))
    data = cache.read(HOSTS)
    hosts = by_host(data)
    assert set(hosts) == set(HOSTS)
    assert all(h["ok"] and h["fresh"] for h in hosts.values())
    assert hosts["container-host-a"]["containers"][0]["name"] == "web"


def test_cached_list_is_served_at_once_with_its_age_while_a_refresh_runs():
    clock = Clock(1000.0)
    cache = make(lambda name, target: good(name, target), clock)
    cache.read(HOSTS, wait_all=True)

    release = threading.Event()

    def slow(name, target):
        release.wait(5)
        return good(name, target, rows=(("web", "exited"),))

    cache._query = slow
    clock.now = 1600.0
    data = cache.read(HOSTS)
    assert data["refreshing"] is True
    host = by_host(data)["container-host-a"]
    assert host["ok"] and host["fresh"] is False
    assert host["read_at"] == 1000.0, "the age shown is the age of the list served, not now"
    assert host["containers"][0]["status"] == "running"
    release.set()


def test_a_refresh_that_is_already_running_is_not_started_again():
    clock = Clock(1000.0)
    cache = make(lambda name, target: good(name, target), clock)
    cache.read(HOSTS, wait_all=True)
    release = threading.Event()
    calls = []

    def blocked(name, target):
        calls.append(name)
        release.wait(5)
        return good(name, target)

    cache._query = blocked
    clock.now = 1600.0
    cache.read(HOSTS)
    cache.read(HOSTS)
    release.set()
    for _ in range(100):
        if not cache.refreshing:
            break
        threading.Event().wait(0.02)
    assert calls.count("container-host-a") == 1


def test_a_failed_read_keeps_the_last_good_list_and_counts_the_failures_in_a_row():
    answers = {"container-host-a": good("container-host-a", HOSTS["container-host-a"])}
    cache = make(lambda name, target: answers.get(name) or bad(name, target))
    cache.read(HOSTS, wait_all=True)
    answers.pop("container-host-a")
    first = by_host(cache.read(HOSTS, wait_all=True))["container-host-a"]
    assert first["ok"] is False and first["failures"] == 1
    assert first["containers"] and first["containers"][0]["name"] == "web"
    second = by_host(cache.read(HOSTS, wait_all=True))["container-host-a"]
    assert second["failures"] == 2
    answers["container-host-a"] = good("container-host-a", HOSTS["container-host-a"])
    back = by_host(cache.read(HOSTS, wait_all=True))["container-host-a"]
    assert back["ok"] and back["failures"] == 0


def test_a_host_that_never_answered_says_why_and_is_not_served_from_nothing():
    cache = make(lambda name, target: bad(name, target, error="no route"))
    host = by_host(cache.read(HOSTS, wait_all=True))["container-host-a"]
    assert host["ok"] is False
    assert host["error"] == "no route"
    assert host["containers"] == []
    assert host["read_at"] is None


def test_a_host_that_is_too_slow_is_reported_with_the_slow_host_message():
    release = threading.Event()

    def stuck(name, target):
        release.wait(5)
        return good(name, target)

    cache = ContainerCache(stuck, timeout=0.05)
    host = by_host(cache.read({"container-host-a": HOSTS["container-host-a"]}, wait_all=True))["container-host-a"]
    release.set()
    assert host["ok"] is False and host["error"] == causes.SLOW_HOST.text


def test_after_an_action_the_next_read_of_that_host_waits_for_a_fresh_answer():
    state = {"status": "running"}
    cache = make(lambda name, target: good(name, target, rows=(("web", state["status"]),)))
    cache.read(HOSTS, wait_all=True)
    state["status"] = "exited"
    cache.invalidate("container-host-a")
    host = by_host(cache.read(HOSTS))["container-host-a"]
    assert host["fresh"] is True
    assert host["containers"][0]["status"] == "exited"


def test_a_read_that_started_before_an_action_does_not_overwrite_the_wait():
    cache = make(lambda name, target: good(name, target))
    cache.read(HOSTS, wait_all=True)
    gen_before = cache._state["container-host-a"]["gen"]
    cache.invalidate("container-host-a")
    cache._record("container-host-a", good("container-host-a", HOSTS["container-host-a"]), 1.0, gen_before)
    assert cache._state["container-host-a"]["must_wait"] is True


def test_the_change_log_waits_for_two_failed_reads_before_a_host_counts_as_unreadable():
    assert UNREADABLE_AFTER == 2
    _, once = change_inputs([{"host": "container-host-a", "ok": False, "failures": 1, "containers": []}])
    _, twice = change_inputs([{"host": "container-host-a", "ok": False, "failures": 2, "containers": []}])
    assert once == {"podman:container-host-a": True}
    assert twice == {"podman:container-host-a": False}


def test_throwaway_containers_started_with_rm_are_left_out_of_the_change_log():
    rows, _ = change_inputs([{"host": "container-host-a", "ok": True, "containers": [
        {"name": "web", "status": "running", "auto_remove": False},
        {"name": "backup-run-1", "status": "running", "auto_remove": True},
    ]}])
    assert [r["name"] for r in rows] == ["web"]


def test_the_podman_list_marks_containers_started_with_rm():
    import json
    from app import parse_podman_output
    from container_cpu import CpuMeter
    out = json.dumps([
        {"Id": "a" * 12, "Names": ["web"], "State": "running", "Image": "example/web"},
        {"Id": "b" * 12, "Names": ["job"], "State": "running", "Image": "example/job", "AutoRemove": True},
    ]) + "\n---STATS---\n[]\n---UPTIME---\n"
    rows = {r["name"]: r for r in parse_podman_output(out, "192.0.2.10", "deploy@192.0.2.10", CpuMeter())}
    assert rows["web"]["auto_remove"] is False
    assert rows["job"]["auto_remove"] is True


def wait_idle(cache):
    for _ in range(300):
        if not cache.refreshing:
            return
        threading.Event().wait(0.01)
    raise AssertionError("the refresh did not finish")


def test_a_list_read_recently_is_not_read_again_for_a_page_that_asks_soon_after():
    clock = Clock(1000.0)
    calls = []
    cache = make(lambda name, target: (calls.append(name), good(name, target))[1], clock)
    cache.read(HOSTS, wait_all=True)
    assert len(calls) == 2
    clock.now = 1005.0
    data = cache.read(HOSTS)
    wait_idle(cache)
    assert data["refreshing"] is False
    assert len(calls) == 2, "a list read 5 s ago is served as it is, without a new host read"


def test_the_follow_up_after_a_finished_refresh_says_not_refreshing_and_reads_no_host_again():
    clock = Clock(1000.0)
    calls = []
    cache = make(lambda name, target: (calls.append(name), good(name, target))[1], clock)
    cache.read(HOSTS, wait_all=True)  # 2 host reads
    clock.now = 1600.0
    cache.read(HOSTS)  # the list is 600 s old: one background refresh
    wait_idle(cache)
    assert len(calls) == 4, "the stale list was refreshed once, one read per host"
    clock.now = 1602.0
    follow = cache.read(HOSTS)  # the page's follow-up, 2 s later
    wait_idle(cache)
    assert follow["refreshing"] is False
    assert len(calls) == 4, "the follow-up does not start another refresh or read the hosts again"
