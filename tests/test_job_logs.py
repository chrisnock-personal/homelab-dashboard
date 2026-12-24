"""Job run logs (#219): a line that may hold a secret is removed, not shown; only the newest lines are kept."""
import pytest

import job_logs


def test_a_line_with_a_secret_word_is_removed_whole():
    shown, cut = job_logs.clean(["INFO: starting", "using password=sample-only", "PVEAPIToken=root@pam!x:abc", "Cookie: session=1", "done"])
    assert shown == ["INFO: starting", job_logs.REMOVED, job_logs.REMOVED, job_logs.REMOVED, "done"]
    assert not cut
    assert not any("sample-only" in line or "abc" in line for line in shown)


def test_the_word_token_in_normal_text_is_removed_too_so_nothing_secret_slips_through():
    shown, _ = job_logs.clean(["Token expired for VM 101"])
    assert shown == [job_logs.REMOVED]


def test_only_the_newest_lines_are_kept_and_the_cut_is_reported():
    lines = [f"line {n}" for n in range(job_logs.MAX_LINES + 30)]
    shown, cut = job_logs.clean(lines)
    assert cut is True
    assert len(shown) == job_logs.MAX_LINES
    assert shown[-1] == lines[-1]


def test_a_long_line_is_cut_to_the_limit():
    shown, _ = job_logs.clean(["x" * (job_logs.MAX_CHARS + 50)])
    assert len(shown[0]) == job_logs.MAX_CHARS


def test_empty_and_missing_lines_are_safe():
    assert job_logs.clean([]) == ([], False)
    assert job_logs.clean([None, 3])[0] == ["", "3"]


def test_the_samples_from_review_are_removed():
    samples = [
        "-o user=x,pass=VALUE",
        "PGPWD=VALUE",
        "smb://name:VALUE@host/share",
        "Bearer VALUE",
        "sshpass -p VALUE",
    ]
    shown, _ = job_logs.clean(samples)
    assert shown == [job_logs.REMOVED] * len(samples)


def test_ordinary_words_are_kept():
    shown, _ = job_logs.clean(["Backup passed for VM 101", "pass through the dashboard"])
    assert shown == ["Backup passed for VM 101", "pass through the dashboard"]


def test_a_private_key_block_is_removed_from_begin_to_end():
    lines = ["INFO: start", "-----BEGIN OPENSSH PRIVATE KEY-----", "AAAAB3NzaC1yc2E", "more key text", "-----END OPENSSH PRIVATE KEY-----", "INFO: after"]
    shown, _ = job_logs.clean(lines)
    assert shown == ["INFO: start", job_logs.REMOVED, job_logs.REMOVED, job_logs.REMOVED, job_logs.REMOVED, "INFO: after"]


def test_a_key_block_cut_by_the_newest_lines_is_still_removed():
    body = ["-----BEGIN RSA PRIVATE KEY-----"] + [f"KEYLINE{n}" for n in range(520)] + ["-----END RSA PRIVATE KEY-----", "INFO: done"]
    shown, cut = job_logs.clean(body)
    assert cut is True
    assert not any("KEYLINE" in line for line in shown)
    assert shown[-1] == "INFO: done"


def test_a_log_over_5000_lines_is_read_to_the_end_and_the_newest_lines_are_kept():
    total = 12345
    source = [{"n": n + 1, "t": f"line {n + 1}"} for n in range(total)]
    calls = []

    def fetch(start, limit):
        calls.append((start, limit))
        return source[start:start + limit]

    rows = job_logs.read_all(fetch)
    assert len(rows) == total
    assert calls == [(0, 5000), (5000, 5000), (10000, 5000)]
    shown, cut = job_logs.clean(row["t"] for row in rows)
    assert cut is True
    assert shown[0] == "line 11846" and shown[-1] == f"line {total}"


def test_a_log_of_exactly_one_page_stops_after_the_short_read():
    calls = []
    rows = job_logs.read_all(lambda start, limit: calls.append(start) or [{"t": "x"}] * (5000 if start == 0 else 3))
    assert len(rows) == 5003
    assert calls == [0, 5000]


def test_a_log_longer_than_the_read_limit_is_refused():
    import pytest
    with pytest.raises(job_logs.TooLong):
        job_logs.read_all(lambda start, limit: [{"t": "x"}] * limit)


def test_a_saved_log_is_read_from_its_last_part_only(tmp_path):
    folder = tmp_path / "job-logs"
    folder.mkdir()
    text = "".join(f"line {n:07d} {'x' * 90}\n" for n in range(30000))  # about 3 MB
    (folder / "big.log").write_text(text, encoding="utf-8")
    lines, reason = job_logs.read_job_log(folder, "big.log")
    assert reason is None
    assert lines[-1] == text.splitlines()[-1]
    assert lines[0].startswith("line ") and len(lines[0]) == len("line 0000000 ") + 90
    assert len(lines) < 30000


def test_a_saved_log_with_bad_bytes_is_still_shown(tmp_path):
    folder = tmp_path / "job-logs"
    folder.mkdir()
    (folder / "bad.log").write_bytes(b"INFO ok\nbad \xff byte\n")
    lines, reason = job_logs.read_job_log(folder, "bad.log")
    assert reason is None and lines == ["INFO ok", "bad \ufffd byte"]


@pytest.mark.parametrize("name", [None, 3, "", "a/b.log", "..log", "x.txt", "x.log/", "é.log"])
def test_only_plain_log_names_are_read(tmp_path, name):
    lines, reason = job_logs.read_job_log(tmp_path, name)
    assert lines is None and reason == "missing"
