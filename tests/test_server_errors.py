"""A failed tool call carries the MCP error flag, on mcp 1.x and on mcp 2.x."""

import asyncio
import json

import pytest
from mcp.types import CallToolRequest, CallToolRequestParams

from reddit_mcp import server

from .conftest import answer


@pytest.fixture(autouse=True)
def fake_client(client, monkeypatch):
    monkeypatch.setattr(server, "client", client)


def call(name: str, arguments: dict) -> tuple[bool, dict]:
    """Call a tool through the handler that the server registers. Return isError and the JSON answer."""
    params = CallToolRequestParams(name=name, arguments=arguments)
    if hasattr(server, "_on_call_tool"):  # mcp 2.x
        result = asyncio.run(server._on_call_tool(None, params))
    else:
        handler = server.server.request_handlers[CallToolRequest]
        result = asyncio.run(handler(CallToolRequest(method="tools/call", params=params))).root
    sent = result.model_dump(by_alias=True)
    return sent["isError"], json.loads(sent["content"][0]["text"])


def test_a_result_is_no_error(fake):
    fake.add("/r/sub/hot.json", answer(200, json={"data": {"children": []}}))

    assert call("reddit_listing", {"subreddit": "sub"}) == (False, {"success": True, "subreddit": "sub", "posts": []})


def test_a_raised_rate_limit_is_an_error(fake):
    fake.add("/r/sub/hot.json", answer(429, {"x-ratelimit-reset": "300"}))

    is_error, result = call("reddit_listing", {"subreddit": "sub"})
    assert is_error is True
    assert result["success"] is False
    assert result["error"].startswith("HTTP 429: Reddit rate limit, it resets in 302 s.")


def test_a_returned_failure_is_an_error(fake):
    fake.add("/comments/p1abc.json", answer(404))

    assert call("reddit_read", {"url": "p1abc"}) == (True, {"success": False, "error": "HTTP 404"})


def test_an_unexpected_exception_is_an_error(client, monkeypatch):
    def broken(*args, **kwargs):
        raise ValueError("broken page")

    monkeypatch.setattr(client, "search", broken)

    assert call("reddit_search", {"subreddit": "sub", "query": "x"}) == (True, {"success": False, "error": "broken page"})


def test_a_partial_thread_is_no_error(fake):
    post = {"name": "t3_p1", "is_self": True, "num_comments": 1, "permalink": "/r/sub/comments/p1/a_post/"}
    stub = {"kind": "more", "data": {"parent_id": "t3_p1", "children": ["c1"], "count": 1}}
    fake.add("/comments/p1abc.json", answer(200, json=[{"data": {"children": [{"kind": "t3", "data": post}]}},
                                                       {"data": {"children": [stub]}}]))
    fake.add("/api/morechildren", answer(429, {"x-ratelimit-reset": "300"}))

    is_error, result = call("reddit_read", {"url": "p1abc"})
    assert is_error is False
    assert result["comments_info"]["partial"] is True
