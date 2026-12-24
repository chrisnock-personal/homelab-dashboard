"""Job run logs (#219): a line that may hold a secret is removed, not shown; only the newest lines are kept."""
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
