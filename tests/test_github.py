"""GitHub card (#269): the reader against a fake GitHub. No real GitHub is contacted."""

import asyncio

import httpx

from github import GithubReader

TOKEN = "ghp_test-token-4242"
NOW = 1798200000.0  # sample clock: 2026-12-25 12:00:00 UTC, so "today" starts at 00:00 UTC that day
TODAY = "2026-12-25T08:00:00Z"
THIS_WEEK = "2026-12-21T10:00:00Z"
OLD = "2026-11-01T10:00:00Z"


def pr(state="closed", merged_at=None):
    return {"state": state, "merged_at": merged_at}


def repo(name, open_issues=0, archived=False):
    return {"full_name": f"sample/{name}", "open_issues_count": open_issues, "archived": archived}


def fake_github(repos=None, pulls=None, status=200, seen=None, text=None):
    repos = repos if repos is not None else []
    pulls = pulls or {}

    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        if request.headers.get("Authorization") != f"Bearer {TOKEN}":
            return httpx.Response(401, json={"message": "Bad credentials"})
        if status != 200:
            return httpx.Response(status)
        if text is not None:
            return httpx.Response(200, text=text)
        if request.url.path == "/user/repos":
            return httpx.Response(200, json=repos)
        name = request.url.path.removeprefix("/repos/").removesuffix("/pulls")
        if name in pulls:
            return httpx.Response(200, json=pulls[name])
        return httpx.Response(404)
    return httpx.MockTransport(handler)


def read(reader):
    return asyncio.run(reader.read())


def test_counts_merges_today_week_and_open_work_across_repos():
    repos = [repo("alpha", open_issues=5), repo("beta", open_issues=1)]
    pulls = {
        "sample/alpha": [pr("closed", TODAY), pr("closed", THIS_WEEK), pr("closed", OLD), pr("open")],
        "sample/beta": [pr("open"), pr("closed", TODAY)],
    }
    row = read(GithubReader(TOKEN, transport=fake_github(repos, pulls), clock=lambda: NOW))
    assert row["ok"] and row["state"] == "ok" and not row["stale"]
    assert row["merged_today"] == 2
    assert row["merged_7d"] == 3
    assert row["open_prs"] == 2
    # GitHub counts pull requests in open_issues_count; issues are the rest.
    assert row["open_issues"] == (5 - 1) + (1 - 1)
    assert row["repo_count"] == 2 and not row["truncated"]
    assert [r["repo"] for r in row["repos"]] == ["sample/alpha", "sample/beta"]


def test_archived_repos_are_skipped():
    repos = [repo("alpha"), repo("old-one", archived=True)]
    seen = []
    row = read(GithubReader(TOKEN, transport=fake_github(repos, {"sample/alpha": []}, seen=seen), clock=lambda: NOW))
    assert row["repo_count"] == 1
    assert not any("old-one" in str(r.url) for r in seen)


def test_not_set_is_unset_without_a_request():
    seen = []
    row = read(GithubReader("", transport=fake_github(seen=seen), clock=lambda: NOW))
    assert row["ok"] is False and row["state"] == "unset"
    assert seen == []


def test_refused_token_is_reported_without_the_token():
    reader = GithubReader("ghp_wrong-token", transport=fake_github(), clock=lambda: NOW)
    row = read(reader)
    assert row["state"] == "error"
    assert row["error"] == "the token was refused"
    assert "ghp_wrong" not in row["error"]


def test_unreachable_github_with_no_good_figures_is_an_error():
    def boom(request):
        raise httpx.ConnectError("no route to host " + TOKEN)
    row = read(GithubReader(TOKEN, transport=httpx.MockTransport(boom), clock=lambda: NOW))
    assert row["state"] == "error"
    assert row["error"] == "could not reach GitHub"
    assert TOKEN not in str(row)


def test_failed_read_after_a_good_one_shows_old_figures():
    good = GithubReader(TOKEN, transport=fake_github([repo("alpha")], {"sample/alpha": [pr("closed", TODAY)]}),
                        clock=lambda: NOW)
    assert read(good)["merged_today"] == 1
    good.transport = fake_github(status=500)
    row = read(good)
    assert row["ok"] is False and row["stale"] is True and row["state"] == "stale"
    assert row["merged_today"] == 1
    assert row["error"] == "GitHub replied HTTP 500"


def test_non_json_reply_is_an_error():
    row = read(GithubReader(TOKEN, transport=fake_github(text="<html>busy</html>"), clock=lambda: NOW))
    assert row["state"] == "error" and row["error"] == "the reply was not JSON"


def test_more_than_the_limit_is_marked_truncated():
    import github
    repos = [repo(f"r{i}") for i in range(github.MAX_REPOS + 2)]
    pulls = {r["full_name"]: [] for r in repos}
    row = read(GithubReader(TOKEN, transport=fake_github(repos, pulls), clock=lambda: NOW))
    assert row["truncated"] is True
    assert len(row["repos"]) == github.MAX_REPOS
    assert row["repo_count"] == github.MAX_REPOS + 2


def test_token_is_sent_as_bearer_and_never_in_the_row():
    seen = []
    row = read(GithubReader(TOKEN, transport=fake_github([repo("alpha")], {"sample/alpha": []}, seen=seen),
                            clock=lambda: NOW))
    assert seen and all(r.headers["Authorization"] == f"Bearer {TOKEN}" for r in seen)
    assert TOKEN not in repr(row)
