"""GitHub card (#269): the reader against a fake GitHub that pages like the real API. No real GitHub is contacted."""

import asyncio

import httpx

import github
from github import GithubReader

TOKEN = "ghp_test-token-4242"
NOW = 1798200000.0  # sample clock: 2026-12-25 12:00:00 UTC
TODAY = "2026-12-25T08:00:00Z"
THIS_WEEK = "2026-12-21T10:00:00Z"
OLD = "2026-11-01T10:00:00Z"


def pr(state="closed", merged_at=None, updated_at=None):
    return {"state": state, "merged_at": merged_at, "updated_at": updated_at or merged_at or OLD}


def repo(name, open_issues=0, archived=False):
    return {"full_name": f"sample/{name}", "open_issues_count": open_issues, "archived": archived}


class Clock:
    def __init__(self, at=NOW):
        self.now = at

    def __call__(self):
        return self.now


def page_of(items, request):
    per_page = int(request.url.params.get("per_page", 30))
    page = int(request.url.params.get("page", 1))
    return items[(page - 1) * per_page: page * per_page]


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
            return httpx.Response(200, json=page_of(repos, request))
        name = request.url.path.removeprefix("/repos/").removesuffix("/pulls")
        if name not in pulls:
            return httpx.Response(404)
        wanted = request.url.params.get("state", "open")
        items = [p for p in pulls[name] if p["state"] == wanted]
        return httpx.Response(200, json=page_of(items, request))
    return httpx.MockTransport(handler)


def read(reader):
    return asyncio.run(reader.read())


def pulls_requests(seen):
    return [r for r in seen if "/pulls" in r.url.path]


def test_counts_merges_today_week_and_open_work_across_repos():
    repos = [repo("alpha", open_issues=5), repo("beta", open_issues=1)]
    pulls = {
        "sample/alpha": [pr("closed", TODAY), pr("closed", THIS_WEEK), pr("closed", OLD), pr("open", updated_at=TODAY)],
        "sample/beta": [pr("open", updated_at=TODAY), pr("closed", TODAY)],
    }
    row = read(GithubReader(TOKEN, transport=fake_github(repos, pulls), clock=Clock()))
    assert row["ok"] and row["state"] == "ok" and not row["stale"]
    assert row["merged_today"] == 2
    assert row["merged_7d"] == 3
    assert row["open_prs"] == 2
    # GitHub counts pull requests in open_issues_count; issues are the rest.
    assert row["open_issues"] == (5 - 1) + (1 - 1)
    assert row["repo_count"] == 2 and not row["truncated"]
    assert [r["repo"] for r in row["repos"]] == ["sample/alpha", "sample/beta"]


def test_archived_repos_are_skipped():
    seen = []
    row = read(GithubReader(TOKEN, transport=fake_github([repo("alpha"), repo("old-one", archived=True)],
                                                         {"sample/alpha": []}, seen=seen), clock=Clock()))
    assert row["repo_count"] == 1
    assert not any("old-one" in str(r.url) for r in seen)


def test_not_set_is_unset_without_a_request():
    seen = []
    row = read(GithubReader("", transport=fake_github(seen=seen), clock=Clock()))
    assert row["ok"] is False and row["state"] == "unset"
    assert seen == []


def test_refused_token_is_reported_without_the_token():
    row = read(GithubReader("ghp_wrong-token", transport=fake_github(), clock=Clock()))
    assert row["state"] == "error"
    assert row["error"] == "the token was refused"
    assert "ghp_wrong" not in row["error"]


def test_unreachable_github_with_no_good_figures_is_an_error():
    def boom(request):
        raise httpx.ConnectError("no route to host " + TOKEN)
    row = read(GithubReader(TOKEN, transport=httpx.MockTransport(boom), clock=Clock()))
    assert row["state"] == "error"
    assert row["error"] == "could not reach GitHub"
    assert TOKEN not in str(row)


def test_failed_read_after_a_good_one_shows_old_figures():
    clock = Clock()
    good = GithubReader(TOKEN, transport=fake_github([repo("alpha")], {"sample/alpha": [pr("closed", TODAY)]}),
                        clock=clock)
    assert read(good)["merged_today"] == 1
    good.transport = fake_github(status=500)
    clock.now = NOW + github.CACHE_S + 1  # the cache has run out, so GitHub is asked again
    row = read(good)
    assert row["ok"] is False and row["stale"] is True and row["state"] == "stale"
    assert row["merged_today"] == 1
    assert row["error"] == "GitHub replied HTTP 500"


def test_non_json_reply_is_an_error():
    row = read(GithubReader(TOKEN, transport=fake_github(text="<html>busy</html>"), clock=Clock()))
    assert row["state"] == "error" and row["error"] == "the reply was not JSON"


def test_more_than_the_limit_is_marked_truncated():
    repos = [repo(f"r{i}") for i in range(github.MAX_REPOS + 2)]
    pulls = {r["full_name"]: [] for r in repos}
    row = read(GithubReader(TOKEN, transport=fake_github(repos, pulls), clock=Clock()))
    assert row["truncated"] is True
    assert len(row["repos"]) == github.MAX_REPOS
    assert row["repo_count"] == github.MAX_REPOS + 2


def test_token_is_sent_as_bearer_and_never_in_the_row():
    seen = []
    row = read(GithubReader(TOKEN, transport=fake_github([repo("alpha")], {"sample/alpha": []}, seen=seen),
                            clock=Clock()))
    assert seen and all(r.headers["Authorization"] == f"Bearer {TOKEN}" for r in seen)
    assert TOKEN not in repr(row)


# --- caching, backoff and concurrency (the rate limit) ---

def test_repeated_reads_within_the_cache_make_no_new_requests():
    clock = Clock()
    reader = GithubReader(TOKEN, transport=fake_github([repo("alpha")], {"sample/alpha": []}), clock=clock)
    read(reader)
    after_first = reader.requests
    assert after_first > 0
    for _ in range(10):  # a page refresh every ten seconds
        clock.now += 10
        assert read(reader)["ok"] is True
    assert reader.requests == after_first
    clock.now += github.CACHE_S
    read(reader)
    assert reader.requests > after_first


def test_concurrent_reads_share_one_read():
    async def both(reader):
        return await asyncio.gather(reader.read(), reader.read(), reader.read())

    solo = GithubReader(TOKEN, transport=fake_github([repo("alpha")], {"sample/alpha": []}), clock=Clock())
    read(solo)
    shared = GithubReader(TOKEN, transport=fake_github([repo("alpha")], {"sample/alpha": []}), clock=Clock())
    rows = asyncio.run(both(shared))
    assert all(r["ok"] for r in rows)
    assert shared.requests == solo.requests


def test_a_failed_read_is_not_retried_for_a_minute():
    clock = Clock()
    failing = GithubReader(TOKEN, transport=fake_github(status=500), clock=clock)
    assert read(failing)["state"] == "error"
    first = failing.requests
    clock.now += 30
    row = read(failing)
    assert row["state"] == "error" and row["error"] == "GitHub replied HTTP 500"
    assert failing.requests == first
    clock.now += github.RETRY_AFTER_FAILURE_S
    failing.transport = fake_github([repo("alpha")], {"sample/alpha": []})
    assert read(failing)["ok"] is True


def test_changed_token_gives_a_new_reader_with_no_cache():
    # The card keeps one reader per token and zone (app.py reader_for), so a changed token starts with an empty cache.
    clock = Clock()
    first = GithubReader(TOKEN, transport=fake_github([repo("alpha")], {"sample/alpha": []}), clock=clock)
    read(first)
    second = GithubReader("ghp_other", transport=fake_github(status=401), clock=clock)
    assert read(second)["state"] == "error"


# --- pages and the time window ---

def test_more_than_one_page_of_repos_is_counted():
    repos = [repo(f"r{i}") for i in range(120)]
    pulls = {r["full_name"]: [] for r in repos[:github.MAX_REPOS]}
    row = read(GithubReader(TOKEN, transport=fake_github(repos, pulls), clock=Clock()))
    assert row["repo_count"] == 120
    assert row["truncated"] is True


def test_merges_and_open_pulls_past_the_first_page_are_counted():
    seen = []
    closed = [pr("closed", TODAY) for _ in range(150)]
    opened = [pr("open", updated_at=OLD) for _ in range(120)]  # old, but still open: no cut-off for open pulls
    row = read(GithubReader(TOKEN, transport=fake_github([repo("busy")], {"sample/busy": closed + opened}, seen=seen),
                            clock=Clock()))
    assert row["merged_today"] == 150
    assert row["merged_7d"] == 150
    assert row["open_prs"] == 120
    assert len(pulls_requests(seen)) >= 4  # two pages of closed, two of open


def test_closed_paging_stops_once_a_page_is_older_than_a_week():
    seen = []
    recent = [pr("closed", THIS_WEEK, updated_at=THIS_WEEK) for _ in range(99)]
    old = [pr("closed", OLD, updated_at=OLD)]
    later = [pr("closed", TODAY) for _ in range(5)]
    # the first page ends with an old pull request, so no later page is asked for
    row = read(GithubReader(TOKEN, transport=fake_github([repo("busy")], {"sample/busy": recent + old + later}, seen=seen),
                            clock=Clock()))
    closed_pages = [r for r in pulls_requests(seen) if r.url.params.get("state") == "closed"]
    assert len(closed_pages) == 1
    assert row["merged_today"] == 0 and row["merged_7d"] == 99


def test_today_is_the_local_day_of_the_dashboard_zone():
    # 23:30 UTC on 24 December is 00:30 on 25 December in Warsaw, and still 24 December in London (UTC in winter).
    just_past_midnight = "2026-12-24T23:30:00Z"
    pulls = {"sample/alpha": [pr("closed", just_past_midnight)]}
    warsaw = read(GithubReader(TOKEN, transport=fake_github([repo("alpha")], pulls), clock=Clock(), zone="Europe/Warsaw"))
    default = read(GithubReader(TOKEN, transport=fake_github([repo("alpha")], pulls), clock=Clock()))
    assert warsaw["merged_today"] == 1
    assert default["merged_today"] == 0
