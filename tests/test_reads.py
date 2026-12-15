"""The read tools wait for a short rate limit block and report a long one."""

import pytest

from reddit_mcp.reddit import RESET_MARGIN, RateLimited

from .conftest import answer

SHORT_429 = answer(429, {"x-ratelimit-reset": "20"})
LONG_429 = answer(429, {"x-ratelimit-reset": "300"})

LISTING = {"data": {"children": [{"kind": "t3", "data": {
    "name": "t3_p1", "title": "A post", "author": "bob", "score": 5, "num_comments": 2,
    "created_utc": 1.0, "permalink": "/r/sub/comments/p1/a_post/", "is_self": True}}]}}


def thread(more_ids: list[str]) -> list:
    """A thread .json with one comment and one 'more' stub."""
    comments = [{"kind": "t1", "data": {"name": "t1_c1", "parent_id": "t3_p1", "author": "ann",
                                        "body": "first", "score": 1, "created_utc": 1.0,
                                        "replies": ""}}]
    if more_ids:
        comments.append({"kind": "more", "data": {"parent_id": "t3_p1", "children": more_ids,
                                                  "count": len(more_ids)}})
    post = {"name": "t3_p1", "subreddit": "sub", "author": "bob", "title": "A post",
            "selftext": "", "is_self": True, "score": 5, "created_utc": 1.0,
            "num_comments": 1 + len(more_ids), "permalink": "/r/sub/comments/p1/a_post/"}
    return [{"data": {"children": [{"kind": "t3", "data": post}]}},
            {"data": {"children": comments}}]


def test_listing_waits_for_a_short_block(client, clock, fake):
    fake.add("/r/sub/hot.json", SHORT_429, answer(200, json=LISTING))

    result = client.read_listing("sub", limit=5)
    assert result["success"] is True
    assert [p["id"] for p in result["posts"]] == ["t3_p1"]
    assert clock.sleeps == [20 + RESET_MARGIN]


def test_search_waits_for_a_short_block(client, clock, fake):
    fake.add("/r/sub/search.json", SHORT_429, answer(200, json=LISTING))

    result = client.search("sub", "post")
    assert result["success"] is True
    assert clock.sleeps == [20 + RESET_MARGIN]


def test_inbox_waits_for_a_short_block(client, clock, fake):
    fake.add("/message/inbox.json", SHORT_429, answer(200, json={"data": {"children": []}}))

    assert client.inbox(limit=1) == {"success": True, "messages": []}
    assert clock.sleeps == [20 + RESET_MARGIN]


def test_listing_reports_a_long_block(client, fake):
    fake.add("/r/sub/hot.json", LONG_429)

    with pytest.raises(RateLimited, match="resets in 302 s"):
        client.read_listing("sub")
    assert fake.paths() == ["/r/sub/hot.json"]


def test_read_post_reports_a_long_block_at_the_first_request(client, fake):
    fake.add("/comments/p1abc.json", LONG_429)

    result = client.read_post("p1abc")
    assert result["success"] is False
    assert result["error"].startswith("HTTP 429: Reddit rate limit, it resets in 302 s.")
    assert fake.paths() == ["/comments/p1abc.json"]


def test_read_post_returns_a_partial_tree_when_the_block_starts_in_the_expansion(client, fake):
    fake.add("/comments/p1abc.json", answer(200, json=thread(["c2", "c3"])))
    fake.add("/api/morechildren", LONG_429)

    result = client.read_post("p1abc")
    assert result["success"] is True
    assert [c["id"] for c in result["comments"]] == ["t1_c1"]
    info = result["comments_info"]
    assert info["partial"] is True
    assert any(n.startswith("HTTP 429: Reddit rate limit") for n in info["notes"])
    assert any("about 2 comments are not loaded" in n for n in info["notes"])
    assert fake.paths() == ["/comments/p1abc.json", "/api/morechildren"]


def test_read_post_without_a_block_is_unchanged(client, clock, fake):
    fake.add("/comments/p1abc.json", answer(200, json=thread([])))

    result = client.read_post("p1abc")
    assert result["success"] is True
    assert result["comments_info"]["partial"] is False
    assert clock.sleeps == []


def test_mcp_tool_answers_the_rate_limit_error(client, fake, monkeypatch):
    import asyncio
    import json

    from reddit_mcp import server

    monkeypatch.setattr(server, "client", client)
    fake.add("/r/sub/hot.json", LONG_429)

    content = asyncio.run(server.call_tool("reddit_listing", {"subreddit": "sub"}))
    result = json.loads(content[0].text)
    assert result["success"] is False
    assert result["error"].startswith("HTTP 429: Reddit rate limit, it resets in 302 s.")
