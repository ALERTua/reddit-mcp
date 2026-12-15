"""The search skips search.json after its first 403, and stops at a rate limit."""

import pytest

from reddit_mcp.reddit import RateLimited

from .conftest import answer

SEARCH_PAGE = (
    '<div class="search-result search-result-link has-thumbnail" data-fullname="t3_p1" data-x="1">'
    '<a href="https://old.reddit.com/r/sub/comments/p1/a_post/" class="search-title may-blank">A post</a>'
    '<span class="search-score">5 points</span>'
    '<a href="https://old.reddit.com/r/sub/comments/p1/a_post/" class="search-comments may-blank">2 comments</a>'
    '<time title="t" datetime="2026-01-01T00:00:00+00:00">t</time>'
    '<a href="https://old.reddit.com/user/bob" class="author may-blank">bob</a>'
    '</div>'
)


def test_search_skips_search_json_after_its_first_403(client, fake):
    fake.add("/r/sub/search.json", answer(403))
    fake.add("/r/sub/search", answer(200, text=SEARCH_PAGE))

    first = client.search("sub", "post")
    second = client.search("sub", "other")

    assert first["success"] is True
    assert [p["id"] for p in first["posts"]] == ["t3_p1"]
    assert second["success"] is True
    assert fake.paths() == ["/r/sub/search.json", "/r/sub/search", "/r/sub/search"]


def test_search_keeps_search_json_while_it_answers(client, fake):
    listing = {"data": {"children": [{"kind": "t3", "data": {"name": "t3_p1", "title": "A post"}}]}}
    fake.add("/r/sub/search.json", answer(200, json=listing))

    client.search("sub", "post")
    client.search("sub", "other")

    assert fake.paths() == ["/r/sub/search.json", "/r/sub/search.json"]


def test_search_page_429_does_not_try_search_rss(client, fake):
    fake.add("/r/sub/search.json", answer(403))
    fake.add("/r/sub/search", answer(429, {"x-ratelimit-reset": "300"}))

    with pytest.raises(RateLimited, match="resets in 302 s"):
        client.search("sub", "post")
    assert "/r/sub/search.rss" not in fake.paths()
    assert fake.paths() == ["/r/sub/search.json", "/r/sub/search"]
