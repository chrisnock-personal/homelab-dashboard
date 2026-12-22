"""Down-service alerts through ntfy: a fake ntfy endpoint records every post. Nothing is sent anywhere real."""

import asyncio

import httpx

import ntfy
from bookmarks import FAILS_BEFORE_DOWN, StatusChecker

ADDRESS = "https://192.0.2.80:8443"


def fake_ntfy(status=200, fail_network=False):
    posts = []

    def handler(request: httpx.Request) -> httpx.Response:
        if fail_network:
            raise httpx.ConnectError("no route", request=request)
        posts.append({"url": str(request.url), "headers": dict(request.headers), "body": request.read().decode()})
        return httpx.Response(status)

    return posts, httpx.MockTransport(handler)


def notifier(transport, token=""):
    return ntfy.Notifier("https://ntfy.example", "homelab-alerts", token, transport)


def scripted(results):
    """A probe that answers from a list, one entry per check of the address."""
    it = iter(results)

    async def probe(key):
        return next(it)
    return probe


async def run_checks(checker, rounds):
    for _ in range(rounds):
        await checker.check()
    await asyncio.gather(*checker._tasks)


def checker_with(results, transport):
    n = notifier(transport)

    async def send(address, state):
        if state == "down":
            await n.down(address)
        else:
            await n.recovered(address)

    return StatusChecker(lambda: [ADDRESS], probe=scripted(results), on_change=send)


def test_one_down_and_one_recovery_message_not_one_per_check():
    posts, transport = fake_ntfy()
    # up, then down for 4 checks, then up again for 2 checks
    results = [True] + [False] * (FAILS_BEFORE_DOWN + 3) + [True, True]
    checker = checker_with(results, transport)
    asyncio.run(run_checks(checker, len(results)))
    assert [p["headers"]["title"] for p in posts] == [
        f"{ADDRESS} is not answering", f"{ADDRESS} is answering again"]


def test_no_message_for_a_single_failed_check():
    posts, transport = fake_ntfy()
    checker = checker_with([True, False, True], transport)
    asyncio.run(run_checks(checker, 3))
    assert posts == []


def test_a_service_that_never_answered_is_not_announced_at_startup():
    posts, transport = fake_ntfy()
    checker = checker_with([False] * (FAILS_BEFORE_DOWN + 2), transport)
    asyncio.run(run_checks(checker, FAILS_BEFORE_DOWN + 2))
    assert posts == []


def test_a_failed_send_does_not_stop_the_checks():
    posts, transport = fake_ntfy(fail_network=True)
    results = [True] + [False] * FAILS_BEFORE_DOWN + [True]
    checker = checker_with(results, transport)
    asyncio.run(run_checks(checker, len(results)))
    assert checker.status(ADDRESS) == "online"


def test_a_refused_post_is_logged_and_checks_go_on():
    posts, transport = fake_ntfy(status=500)
    results = [True] + [False] * FAILS_BEFORE_DOWN + [True]
    checker = checker_with(results, transport)
    asyncio.run(run_checks(checker, len(results)))
    assert checker.status(ADDRESS) == "online"
    assert len(posts) == 2  # the down and the recovery were both attempted; both were refused


def test_the_message_is_plain_text_with_title_and_priority():
    posts, transport = fake_ntfy()
    assert asyncio.run(notifier(transport).down("Media")) is True
    post = posts[0]
    assert post["url"] == "https://ntfy.example/homelab-alerts"
    assert post["headers"]["priority"] == "high"
    assert "Media stopped answering" in post["body"]


def test_the_token_is_sent_as_a_bearer_header_only_when_set():
    posts, transport = fake_ntfy()
    asyncio.run(notifier(transport, token="tk_sample").down("Media"))
    asyncio.run(notifier(transport).down("Media"))
    assert posts[0]["headers"]["authorization"] == "Bearer tk_sample"
    assert "authorization" not in posts[1]["headers"]


def test_an_unconfigured_notifier_sends_nothing():
    posts, transport = fake_ntfy()
    assert asyncio.run(ntfy.Notifier("", "", "", transport).down("Media")) is False
    assert posts == []


def test_from_env_drops_a_bad_topic_name():
    assert ntfy.from_env({"NTFY_URL": "https://ntfy.example", "NTFY_TOPIC": "bad topic/x"}).configured is False
    assert ntfy.from_env({"NTFY_URL": "https://ntfy.example", "NTFY_TOPIC": "homelab-alerts"}).configured is True


def test_the_test_message_reports_success_and_failure():
    _, ok = fake_ntfy()
    _, bad = fake_ntfy(status=403)
    assert asyncio.run(notifier(ok).test()) == {"ok": True}
    assert asyncio.run(notifier(bad).test()) == {"ok": False}
