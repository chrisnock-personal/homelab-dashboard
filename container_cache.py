"""Last good container list per host (#139).

The Containers view shows the cached list at once and refreshes it in the background, so one busy host no
longer holds up the page. A host that cannot be read keeps its last good list and says so. `failures` counts the
reads in a row that failed, so the change log can wait for two before it writes "could not be read".
"""
from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait
from typing import Any, Callable, Iterable

import causes

UNREADABLE_AFTER = 2  # failed reads in a row before the change log says a host could not be read
REFRESH_AFTER = 30.0  # seconds: a cached list older than this is refreshed in the background (#150)
QueryHost = Callable[[str, str], dict[str, Any]]  # (host name, ssh target) -> one host result


class ContainerCache:
    def __init__(self, query: QueryHost, timeout: float, clock: Callable[[], float] = time.time,
                 refresh_after: float = REFRESH_AFTER):
        self._query = query
        self._timeout = timeout
        self._clock = clock
        self._refresh_after = refresh_after
        self._lock = threading.Lock()
        self._state: dict[str, dict[str, Any]] = {}
        self._refreshing = False

    @property
    def refreshing(self) -> bool:
        with self._lock:
            return self._refreshing

    def read(self, hosts: dict[str, str], *, wait_all: bool = False) -> dict[str, Any]:
        """The hosts as the page shows them. A host with a cached list answers at once; when that list is older than
        `refresh_after`, it is refreshed in the background, so a page that asks again soon does not start another
        read. A host that has no list yet, that an action changed, or every host when `wait_all` is set, is read
        before the answer."""
        now = self._clock()
        with self._lock:
            must = [n for n in hosts if wait_all or n not in self._state or self._state[n]["must_wait"]]
            due = [n for n in hosts if n not in must and now - self._state[n].get("checked_at", float("-inf")) >= self._refresh_after]
        if must:
            self._run({n: hosts[n] for n in must})
        if due:
            self._start_background({n: hosts[n] for n in due})
        served = set(must)
        return {"hosts": [self._view(n, hosts[n], fresh=n in served) for n in hosts], "refreshing": self.refreshing}

    def invalidate(self, name: str) -> None:
        """After an action on a host: its next read waits for a fresh answer instead of the cached one."""
        with self._lock:
            st = self._state.get(name)
            if st is not None:
                st["must_wait"] = True
                st["gen"] += 1

    def _run(self, hosts: dict[str, str]) -> None:
        with self._lock:
            gens = {n: self._state.get(n, {}).get("gen", 0) for n in hosts}
        started = self._clock()
        executor = ThreadPoolExecutor(max_workers=min(8, len(hosts)))
        futures = {n: executor.submit(self._query, n, t) for n, t in hosts.items()}
        done, _ = wait(list(futures.values()), timeout=self._timeout + 1.0)
        executor.shutdown(wait=False, cancel_futures=True)
        for name, target in hosts.items():
            future = futures[name]
            if future in done and not future.cancelled():
                result = future.result()
            else:
                host_ip = target.split("@", 1)[1] if "@" in target else target
                result = {"host": name, "host_ip": host_ip, "ok": False, "error": causes.SLOW_HOST.text, "containers": []}
            self._record(name, result, started, gens[name])

    def _record(self, name: str, result: dict[str, Any], started: float, gen: int) -> None:
        with self._lock:
            st = self._state.setdefault(name, {"ok": False, "error": None, "good": None, "read_at": None,
                                               "failures": 0, "must_wait": False, "gen": 0})
            if st["gen"] != gen:
                return  # an action changed this host while the read ran: its answer is out of date
            st["ok"] = bool(result.get("ok"))
            st["error"] = result.get("error")
            st["checked_at"] = started
            st["must_wait"] = False
            if st["ok"]:
                st["good"] = result
                st["read_at"] = started
                st["failures"] = 0
            else:
                st["failures"] += 1

    def _start_background(self, hosts: dict[str, str]) -> None:
        with self._lock:
            if self._refreshing:
                return
            self._refreshing = True
        threading.Thread(target=self._background, args=(dict(hosts),), daemon=True, name="container-refresh").start()

    def _background(self, hosts: dict[str, str]) -> None:
        try:
            self._run(hosts)
        finally:
            with self._lock:
                self._refreshing = False

    def _view(self, name: str, target: str, *, fresh: bool) -> dict[str, Any]:
        host_ip = target.split("@", 1)[1] if "@" in target else target
        with self._lock:
            st = dict(self._state.get(name, {"ok": False, "error": causes.SLOW_HOST.text, "good": None,
                                              "read_at": None, "failures": 0}))
        good = st.get("good") or {}
        return {
            "host": name,
            "host_ip": host_ip,
            "ok": bool(st.get("ok")),
            "error": None if st.get("ok") else st.get("error"),
            "containers": list(good.get("containers", [])),
            "read_at": st.get("read_at"),  # epoch seconds of the read that produced `containers`
            "failures": st.get("failures", 0),
            "fresh": fresh,
        }


def change_inputs(hosts: Iterable[dict[str, Any]]) -> tuple[list[dict[str, Any]], dict[str, bool]]:
    """What the change log needs from the host results: container rows and whether each host counts as readable.

    A host counts as unreadable only after UNREADABLE_AFTER failed reads in a row. Throwaway containers
    (started with --rm) are left out: they are gone as soon as they finish, so they are not changes."""
    rows: list[dict[str, Any]] = []
    sources: dict[str, bool] = {}
    for host in hosts:
        sources[f"podman:{host['host']}"] = bool(host.get("ok")) or int(host.get("failures", 0)) < UNREADABLE_AFTER
        rows += [{"host": host["host"], "name": c["name"], "status": c.get("status")}
                 for c in host.get("containers", []) if not c.get("auto_remove")]
    return rows, sources
