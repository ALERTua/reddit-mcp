"""The shared rate limiter: blocks after HTTP 429, waits for a short reset, refuses a long one."""

import logging
import threading

import pytest

from reddit_mcp import reddit
from reddit_mcp.reddit import BASE_URL, RESET_MARGIN, RateLimited

from .conftest import answer


def test_429_blocks_the_next_request_until_the_reset(client, clock, fake):
    fake.add("/a", answer(429, {"x-ratelimit-reset": "30"}))
    fake.add("/b", answer(200))
    assert client.session.get(f"{BASE_URL}/a").status_code == 429

    assert client.session.get(f"{BASE_URL}/b").status_code == 200
    assert clock.sleeps == [30 + RESET_MARGIN]
    sent_at = fake.requests[1][0]
    assert sent_at >= 1000 + 30 + RESET_MARGIN


def test_429_with_a_far_reset_refuses_the_next_request(client, fake):
    fake.add("/a", answer(429, {"x-ratelimit-reset": "300"}))
    client.session.get(f"{BASE_URL}/a")

    with pytest.raises(RateLimited, match=r"resets in 302 s\. The server sends no request"):
        client.session.get(f"{BASE_URL}/b")
    assert fake.paths() == ["/a"]


@pytest.mark.parametrize(("reset", "waits"), [(57, True), (58, True), (59, False)],
                         ids=["59s-inside", "60s-at-cap", "61s-outside"])
def test_wait_cap_on_both_sides(client, clock, fake, reset, waits):
    assert reddit.MAX_RATE_WAIT == 60.0
    fake.add("/a", answer(429, {"x-ratelimit-reset": str(reset)}))
    fake.add("/b", answer(200))
    client.session.get(f"{BASE_URL}/a")

    if waits:
        assert client.session.get(f"{BASE_URL}/b").status_code == 200
        assert clock.sleeps == [reset + RESET_MARGIN]
    else:
        with pytest.raises(RateLimited):
            client.session.get(f"{BASE_URL}/b")
        assert clock.sleeps == []


def test_retry_after_wins_over_the_reset_header(client, clock, fake):
    fake.add("/a", answer(429, {"retry-after": "10", "x-ratelimit-reset": "300"}))
    fake.add("/b", answer(200))
    client.session.get(f"{BASE_URL}/a")

    client.session.get(f"{BASE_URL}/b")
    assert clock.sleeps == [10 + RESET_MARGIN]


def test_429_without_headers_blocks_until_the_window_boundary(client, clock, fake):
    # The fake wall clock starts 10 s before a boundary of the 10-minute window
    fake.add("/a", answer(429))
    fake.add("/b", answer(200))
    client.session.get(f"{BASE_URL}/a")

    client.session.get(f"{BASE_URL}/b")
    assert clock.sleeps == [pytest.approx(10 + RESET_MARGIN)]


def test_no_request_left_blocks_without_a_429(client, clock, fake):
    fake.add("/a", answer(200, {"x-ratelimit-remaining": "0.0", "x-ratelimit-reset": "20"}))
    fake.add("/b", answer(200))
    client.session.get(f"{BASE_URL}/a")

    client.session.get(f"{BASE_URL}/b")
    assert clock.sleeps == [20 + RESET_MARGIN]


def test_requests_left_do_not_block(client, clock, fake):
    fake.add("/a", answer(200, {"x-ratelimit-remaining": "1.0", "x-ratelimit-reset": "20"}))
    fake.add("/b", answer(200))
    client.session.get(f"{BASE_URL}/a")

    client.session.get(f"{BASE_URL}/b")
    assert clock.sleeps == []


def test_the_block_holds_for_another_thread(client, clock, fake):
    fake.add("/a", answer(429, {"x-ratelimit-reset": "30"}))
    fake.add("/b", answer(200))

    first = threading.Thread(target=client.session.get, args=(f"{BASE_URL}/a",))
    first.start()
    first.join()
    second = threading.Thread(target=client.session.get, args=(f"{BASE_URL}/b",))
    second.start()
    second.join()

    assert fake.paths() == ["/a", "/b"]
    assert fake.requests[1][0] >= 1000 + 30 + RESET_MARGIN


def test_429_writes_the_headers_to_the_log(client, fake, caplog):
    fake.add("/a", answer(429, {"x-ratelimit-used": "100", "x-ratelimit-remaining": "0.0",
                                "x-ratelimit-reset": "30"}))
    with caplog.at_level(logging.WARNING, logger="reddit-mcp"):
        client.session.get(f"{BASE_URL}/a")

    assert len(caplog.records) == 1
    line = caplog.records[0].getMessage()
    assert "x-ratelimit-used=100" in line
    assert "x-ratelimit-reset=30" in line
    assert "retry-after=None" in line


def test_request_retries_once_after_a_short_429(client, clock, fake):
    fake.add("/a", answer(429, {"x-ratelimit-reset": "5"}), answer(200))

    assert client._request("GET", f"{BASE_URL}/a").status_code == 200
    assert clock.sleeps == [5 + RESET_MARGIN]
    assert fake.paths() == ["/a", "/a"]


def test_request_stops_at_a_second_429(client, fake):
    fake.add("/a", answer(429, {"x-ratelimit-reset": "5"}))

    with pytest.raises(RateLimited):
        client._request("GET", f"{BASE_URL}/a")
    assert fake.paths() == ["/a", "/a"]


def test_write_requests_obey_the_block_and_are_not_retried(client, fake):
    # The write methods send with session.post. This test uses session.post on a fake
    # path, because the project never calls a write method, also not in a test.
    fake.add("/write", answer(429, {"x-ratelimit-reset": "300"}))
    assert client.session.post(f"{BASE_URL}/write").status_code == 429

    with pytest.raises(RateLimited):
        client.session.post(f"{BASE_URL}/write")
    assert fake.paths() == ["/write"]
