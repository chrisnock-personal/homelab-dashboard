"""Size caps for the trend and outage histories (#195). Sample data only."""
import history_cap
import internet_outages
import service_history

NOW = 1_798_000_000
DAY = 86400


def test_cap_text_means_default_off_or_a_number():
    assert history_cap.cap_bytes(None) == 200 * 1024 * 1024
    assert history_cap.cap_bytes("") == 200 * 1024 * 1024
    assert history_cap.cap_bytes("bad") == 200 * 1024 * 1024
    assert history_cap.cap_bytes("0") == 0
    assert history_cap.cap_bytes("5") == 5 * 1024 * 1024
    assert history_cap.cap_bytes("20000") == 0


def test_trend_points_over_the_cap_go_oldest_first_and_newest_per_series_stays(tmp_path):
    store = service_history.ServiceHistory(tmp_path / "history.db")
    for n in range(20):  # one series, 20 points over the last 20 days
        store.record("nzbget_mbps", 1.5, at=NOW - (20 - n) * DAY // 2)
    store.record("speed_down_mbps", 9.0, at=NOW - 25 * DAY)  # an old point of another series
    before = store._db.execute("SELECT COUNT(*) FROM samples").fetchone()[0]
    culled = store.prune(NOW, max_bytes=3 * 40)  # room for only a few rows
    after = store._db.execute("SELECT at FROM samples ORDER BY at").fetchall()
    assert culled > 0 and len(after) == before - culled
    nz = store._db.execute("SELECT COUNT(*) FROM samples WHERE series = 'nzbget_mbps'").fetchone()[0]
    assert nz < 20  # the oldest nzbget points went first
    assert store._db.execute("SELECT COUNT(*) FROM samples WHERE series = 'speed_down_mbps'").fetchone()[0] == 1  # the only, so newest, point of its series stays
    newest = store._db.execute("SELECT MAX(at) FROM samples WHERE series = 'nzbget_mbps'").fetchone()[0]
    assert newest == NOW - DAY // 2  # the newest nzbget point is never removed


def test_age_and_size_work_on_their_own(tmp_path):
    store = service_history.ServiceHistory(tmp_path / "history.db")
    store.record("nzbget_mbps", 1.0, at=NOW - 29 * DAY)
    store.record("nzbget_mbps", 2.0, at=NOW - 31 * DAY)
    assert store.prune(NOW, max_bytes=0) == 0  # no size cap: only the 30-day age removes, and it does
    assert store._db.execute("SELECT COUNT(*) FROM samples").fetchone()[0] == 1
    store.record("nzbget_mbps", 3.0, at=NOW - 2 * DAY)
    assert store.prune(NOW, max_bytes=1) == 1  # the size cap removes the older point, the newest stays


def test_outage_history_keeps_a_running_outage_even_over_the_cap(tmp_path):
    log = internet_outages.OutageLog(tmp_path / "outages.db")
    for n in range(5):
        oid = log.start(NOW - (10 - n) * DAY)
        log.end(oid, NOW - (10 - n) * DAY + 3600)
    running = log.start(NOW - 60)  # still open: it has no end and must stay
    culled = log.prune(NOW, max_bytes=1)
    kept = log._db.execute("SELECT id, ended FROM outages ORDER BY started").fetchall()
    assert culled == 5
    assert kept == [(running, None)]
    assert log.open_outage() == (running, NOW - 60)


def test_outages_over_the_cap_are_removed_oldest_first_until_under(tmp_path):
    log = internet_outages.OutageLog(tmp_path / "outages.db")
    ids = []
    for n in range(10):
        oid = log.start(NOW - (9 - n) * 3600)
        log.end(oid, NOW - (9 - n) * 3600 + 60)
        ids.append(oid)
    culled = log.prune(NOW, max_bytes=24 * 4)  # room for four outages
    left = [row[0] for row in log._db.execute("SELECT id FROM outages ORDER BY started")]
    assert culled == 6 and left == ids[-4:]


def test_first_kept_drops_oldest_and_keeps_the_newest():
    assert history_cap.first_kept([10, 10, 10], 0) == 0  # no cap
    assert history_cap.first_kept([10, 10, 10], 100) == 0  # already under
    assert history_cap.first_kept([10, 10, 10], 25) == 1
    assert history_cap.first_kept([10, 10, 10], 1) == 2  # never removes the newest one
    assert history_cap.first_kept([10, 10, 10], 15, base=10) == 2


def test_alert_history_over_the_cap_keeps_the_newest_entries(tmp_path):
    import alert_history
    clock = {"t": NOW}
    hist = alert_history.AlertHistory(tmp_path / "alerts.jsonl", clock=lambda: clock["t"])
    hist.max_bytes = 1  # far below one entry: only the newest stays
    for n in range(4):
        clock["t"] = NOW + n
        hist.record("example-svc", "down", True, "sample")
    lines = (tmp_path / "alerts.jsonl").read_text().splitlines()
    assert len(lines) == 1 and '"time":%d' % (NOW + 3) in lines[0]


def test_changes_over_the_cap_drop_old_events_and_keep_the_snapshot(tmp_path):
    import changes
    store = changes.ChangeStore(tmp_path / "changes.json", clock=lambda: NOW)
    snap = {"vms": {"vm_example_a": {"running": True}}}
    store.max_bytes = 1
    for n in range(5):
        store.save(snap, NOW + n, [{"time": NOW + n, "kind": "started", "target": "#vms", "subject": "vm_example_a", "detail": ""}])
    data = store.state()
    assert data["snapshot"] == snap and len(data["events"]) == 1 and data["events"][0]["time"] == NOW + 4


def test_the_size_measure_ignores_space_left_in_the_file_after_deletes(tmp_path):
    """The page compares the same measure the cap uses (row contents), not the file size: SQLite does not shrink
    after rows are deleted, so a file can stay large while its rows are under the cap."""
    store = service_history.ServiceHistory(tmp_path / "history.db")
    for n in range(3000):
        store.record("nzbget_mbps", 1.25, at=NOW - n * 60)
    before = store.bytes_used()
    store.prune(NOW, max_bytes=before // 10)
    assert store.bytes_used() <= before // 10 + 200
    assert (tmp_path / "history.db").stat().st_size > store.bytes_used()  # the file still holds the freed pages
