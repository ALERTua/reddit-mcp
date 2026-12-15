"""Shared fixtures: a RedditClient on a mocked transport with a fake clock.

No test reaches Reddit, and no test waits for real time.
"""

import threading

import httpx
import pytest

from reddit_mcp import reddit

# 10 seconds before a boundary of the 10-minute rate limit window
WALL_START = 1_800_000_590.0


class FakeTime:
    """A clock that moves only when the code under test sleeps."""

    def __init__(self, wall_start: float = WALL_START):
        self._lock = threading.Lock()
        self.now = 1000.0
        self._wall_offset = wall_start - self.now
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        with self._lock:
            return self.now

    def time(self) -> float:
        with self._lock:
            return self.now + self._wall_offset

    def sleep(self, seconds: float) -> None:
        with self._lock:
            self.sleeps.append(seconds)
            self.now += seconds


def answer(status: int, headers: dict | None = None, **kwargs):
    """One answer of the fake Reddit. A new Response is built for each request."""
    return lambda: httpx.Response(status, headers=headers, **kwargs)


class FakeReddit:
    """A mock transport. Each URL path has a list of answers that go out in order.

    The last answer of a path repeats. A path with no answer gets 404.
    """

    def __init__(self, clock: FakeTime):
        self.clock = clock
        self.routes: dict[str, list] = {}
        self.requests: list[tuple[float, str, str]] = []  # (fake time, method, path)

    def add(self, path: str, *answers) -> None:
        self.routes.setdefault(path, []).extend(answers)

    def paths(self) -> list[str]:
        return [path for _, _, path in self.requests]

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append((self.clock.monotonic(), request.method, request.url.path))
        answers = self.routes.get(request.url.path)
        if not answers:
            return httpx.Response(404)
        make = answers.pop(0) if len(answers) > 1 else answers[0]
        return make()


@pytest.fixture(autouse=True)
def no_session_file(tmp_path, monkeypatch):
    """Keep the real cookie out of each test."""
    monkeypatch.setattr(reddit, "SESSION_FILE", tmp_path / "session.json")


@pytest.fixture
def clock() -> FakeTime:
    return FakeTime()


@pytest.fixture
def fake(clock) -> FakeReddit:
    return FakeReddit(clock)


@pytest.fixture
def client(clock, fake, monkeypatch) -> reddit.RedditClient:
    monkeypatch.setattr(reddit, "REQUEST_DELAY", 0.0)
    rate = reddit.RateLimiter(clock=clock.monotonic, wall_clock=clock.time, sleep=clock.sleep,
                              rand=lambda low, high: 0.0)
    c = reddit.RedditClient(transport=httpx.MockTransport(fake.handler), rate=rate)
    c.logged_in = True
    return c
