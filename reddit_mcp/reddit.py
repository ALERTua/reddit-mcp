#!/usr/bin/env python3
"""Reddit client using session cookies - no API required.

Combines reading (public JSON endpoints) and writing (session-authenticated forms).
Reddit no longer issues API keys, so this uses browser-style authentication.

Copyright (C) 2026 Iris Thomas. Released under the Unlicense.
"""

import html
import json
import logging
import os
import random
import re
import sys
import threading
import time
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path
from typing import Optional
from urllib.parse import urlencode

import httpx

logger = logging.getLogger("reddit-mcp")

# Session file location (configurable via env)
SESSION_DIR = Path(os.environ.get("REDDIT_SESSION_DIR", Path.home() / ".config" / "reddit-mcp"))
SESSION_FILE = SESSION_DIR / "session.json"

# Reddit URLs
BASE_URL = "https://old.reddit.com"

# Headers to look like a browser
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Accept": "application/json, text/javascript, */*; q=0.01",
    "Accept-Language": "en-US,en;q=0.5",
    "X-Requested-With": "XMLHttpRequest",
    "Origin": "https://old.reddit.com",
    "Referer": "https://old.reddit.com/",
}

# Limits for reading a thread: Reddit hides part of a large thread behind "more"
# stubs, and each stub costs one more request to expand.
THREAD_LIMIT = 500              # comments that Reddit sends in the first page
MORE_BATCH = 100                # comment ids per /api/morechildren request
MAX_THREAD_REQUESTS = 30        # hard cap on requests for one thread, retries included
REQUEST_DELAY = 1.0             # seconds between the requests of one thread
RETRY_DELAYS = (2.0, 4.0, 8.0)  # backoff after HTTP 5xx or a network error
RETRY_STATUSES = (429, 500, 502, 503, 504)
# Reddit allows 100 requests for each account in a fixed 10-minute window that starts
# at :00, :10, :20 and so on, and tells the rest in the x-ratelimit-* headers. Each
# answer counts, a 403 too, and other clients of the same account use the same count.
# A thread read keeps a reserve for other tools.
RATE_RESERVE = 10               # stop expanding a thread below this many requests left
RATE_WINDOW = 600.0             # seconds of one rate limit window, aligned to the clock
MAX_RATE_WAIT = 60.0            # wait for a reset only when it is this close: an MCP client
                                # can stop a long tool call, mcpproxy for example after 2 minutes
RESET_MARGIN = 2.0              # seconds added to each reset, because Reddit rounds it
RESET_JITTER = 1.0              # random spread of the margin, so waiting calls do not wake together


class RateLimited(Exception):
    """Reddit refuses requests until its rate limit window resets."""

    def __init__(self, seconds: float):
        self.seconds = seconds
        super().__init__(f"HTTP 429: Reddit rate limit, it resets in {seconds:.0f} s. "
                         "The server sends no request to Reddit until then.")


def _header_float(headers: httpx.Headers, name: str) -> Optional[float]:
    try:
        return float(headers[name])
    except (KeyError, ValueError):
        return None


class RateLimiter:
    """The rate limit state of one client, shared by all its requests in all threads.

    After an HTTP 429, or after an answer with no request left, no request goes out
    until the window resets. A request that meets a short block waits for its end.
    A request that meets a longer block raises RateLimited and is not sent.
    """

    def __init__(self, clock=None, wall_clock=None, sleep=None, rand=None):
        self._clock = clock or time.monotonic
        self._wall_clock = wall_clock or time.time
        self._sleep = sleep or time.sleep
        self._rand = rand or random.uniform
        self._lock = threading.Lock()
        self._blocked_until = 0.0

    def seconds_left(self) -> float:
        """Seconds until the block ends, 0 when no block holds."""
        with self._lock:
            return max(self._blocked_until - self._clock(), 0.0)

    def before_request(self, request: Optional[httpx.Request] = None) -> None:
        """Wait for a short block to end. Raise RateLimited for a longer one."""
        wait = self.seconds_left()
        if wait <= 0:
            return
        if wait > MAX_RATE_WAIT:
            raise RateLimited(wait)
        logger.info("Reddit rate limit: waiting %.0f s for the reset", wait)
        self._sleep(wait)

    def after_response(self, response: httpx.Response) -> None:
        """Block the next requests after a 429, or when no request is left."""
        headers = response.headers
        remaining = _header_float(headers, "x-ratelimit-remaining")
        reset = _header_float(headers, "x-ratelimit-reset")
        if response.status_code == 429:
            delay = _header_float(headers, "retry-after")
            if delay is None:
                delay = reset
            if delay is None:
                delay = RATE_WINDOW - self._wall_clock() % RATE_WINDOW
            logger.warning(
                "Reddit answered HTTP 429 (x-ratelimit-used=%s, x-ratelimit-remaining=%s, "
                "x-ratelimit-reset=%s, retry-after=%s): no request goes out for %.0f s",
                headers.get("x-ratelimit-used"), headers.get("x-ratelimit-remaining"),
                headers.get("x-ratelimit-reset"), headers.get("retry-after"), delay)
        elif remaining is not None and remaining <= 0 and reset is not None:
            delay = reset
        else:
            return
        until = self._clock() + delay + RESET_MARGIN + self._rand(-RESET_JITTER, RESET_JITTER)
        with self._lock:
            self._blocked_until = max(self._blocked_until, until)


def _html_thing_to_json(thing: dict) -> dict:
    """Convert a thing from /api/morechildren to the shape of the thread .json.

    With cookie auth, Reddit answers /api/morechildren only with rendered HTML:
    data has "id", "parent", "contentText" (the markdown source) and "content"
    (the HTML of the comment). The .json variant of the endpoint answers HTTP 403.
    """
    d = thing.get("data", {})
    if "content" not in d:
        return thing
    content = html.unescape(d.get("content", ""))
    if thing.get("kind") == "more":
        ids = re.search(r"morechildren\(this, '[^']*', '[^']*', '([^']*)'", content)
        children = [i for i in ids.group(1).split(",") if i] if ids else []
        return {"kind": "more", "data": {"parent_id": d.get("parent"), "children": children,
                                         "count": len(children)}}

    author = re.search(r'data-author="([^"]+)"', content)
    score = re.search(r'class="score unvoted" title="(-?\d+)"', content)
    created = re.search(r'<time[^>]* datetime="([^"]+)"', content)
    body = d.get("contentText", "")

    # The markdown source names an embedded image by its media id only; put the URL back
    def image_url(m):
        href = re.search(r'href="([^"]*%s[^"]*)"' % re.escape(m.group(1)), content)
        return href.group(1) if href else m.group(0)

    body = re.sub(r"!\[(?:img|gif)\]\(([A-Za-z0-9]+)\)", image_url, body)
    return {"kind": "t1", "data": {
        "name": d.get("id"),
        "parent_id": d.get("parent"),
        "author": author.group(1) if author else "[deleted]",
        "body": body,
        "score": int(score.group(1)) if score else None,
        "created_utc": datetime.fromisoformat(created.group(1)).timestamp() if created else None,
    }}


def save_session(cookies: dict, username: str, browser: str | None = None):
    """Save session to disk."""
    SESSION_DIR.mkdir(parents=True, exist_ok=True)
    data = {
        "cookies": cookies,
        "username": username,
        "saved_at": time.time(),
    }
    if browser:
        data["browser"] = browser
    SESSION_FILE.write_text(json.dumps(data, indent=2))


def load_session() -> Optional[dict]:
    """Load session from disk if it exists."""
    if not SESSION_FILE.exists():
        return None

    try:
        data = json.loads(SESSION_FILE.read_text())
        # Check required fields exist
        if "cookies" not in data or "username" not in data:
            return None
        return data
    except (json.JSONDecodeError, KeyError):
        return None


class RedditClient:
    """Reddit client for both reading and writing."""

    def __init__(self, transport: Optional[httpx.BaseTransport] = None,
                 rate: Optional[RateLimiter] = None):
        # Each request of the session, a write too, passes the shared rate limiter
        self.rate = rate or RateLimiter()
        self.session = httpx.Client(headers=HEADERS, follow_redirects=True, timeout=30.0,
                                    transport=transport,
                                    event_hooks={"request": [self.rate.before_request],
                                                 "response": [self.rate.after_response]})
        self.session.headers.update(HEADERS)
        self.modhash: Optional[str] = None
        self.username: Optional[str] = None
        self.logged_in = False
        self.search_json_blocked = False  # search.json answered 403 in this process

    def _get_modhash_from_page(self) -> Optional[str]:
        """Fetch modhash from old.reddit.com page."""
        resp = self._request("GET", BASE_URL)
        match = re.search(r'modhash["\s:]+([a-z0-9]+)', resp.text)
        if match:
            return match.group(1)
        match = re.search(r'"modhash":\s*"([a-z0-9]+)"', resp.text)
        if match:
            return match.group(1)
        return None

    def login(self, allow_refresh: bool = True) -> bool:
        """Log in to Reddit using saved session. Returns True on success.

        If the session is expired and we know which browser it came from,
        automatically tries to refresh from that browser.
        """
        saved = load_session()
        if not saved:
            return False

        for name, value in saved["cookies"].items():
            self.session.cookies.set(name, value, domain='.reddit.com')
        self.username = saved["username"]
        self.modhash = self._get_modhash_from_page()
        if self.modhash:
            self.logged_in = True
            return True

        # Session expired - try to auto-refresh if we know the browser
        if allow_refresh and saved.get("browser"):
            result = auth_from_browser(saved["browser"])
            if result.get("success"):
                # Clear old cookies and retry with fresh session
                self.session.cookies.clear()
                return self.login(allow_refresh=False)

        return False

    def _ensure_logged_in(self) -> bool:
        """Ensure we're logged in, logging in if needed."""
        if not self.logged_in:
            return self.login()
        return True

    async def _async_ensure_logged_in(self) -> bool:
        """Ensure we're logged in (async version - same as sync since no Playwright)."""
        if not self.logged_in:
            return self.login()
        return True

    # =========================================================================
    # READ OPERATIONS
    #
    # As of 2026-06, Reddit returns HTTP 403 on unauthenticated *.json endpoints
    # (old.reddit.com and www.reddit.com alike). The session cookie is now
    # required for reads as well as writes, so each read ensures we're logged in
    # first. _ensure_logged_in() loads the saved cookie onto self.session; even
    # if modhash retrieval fails, the cookie is attached, which is what unlocks
    # the JSON endpoints.
    # =========================================================================

    def _normalize_url(self, url: str) -> str:
        """Normalize Reddit URL to old.reddit.com."""
        # Handle bare subreddit names
        if url.startswith('r/') or url.startswith('/r/'):
            url = f"https://old.reddit.com/{url.lstrip('/')}"
        # Handle bare post IDs
        elif re.match(r'^[a-zA-Z0-9]{5,10}$', url):
            url = f"https://old.reddit.com/comments/{url}"

        # Convert to old.reddit.com
        url = url.replace('www.reddit.com', 'old.reddit.com')
        url = re.sub(r'(?<!old\.)reddit\.com', 'old.reddit.com', url)

        return url

    def _request(self, method: str, url: str, counter: Optional[dict] = None,
                 **kwargs) -> httpx.Response:
        """Send one request with a retry on HTTP 429, 5xx or a network error.

        After a 5xx or a network error the next attempt waits RETRY_DELAYS. After a 429
        the shared rate limiter holds the next attempt until the window resets, or raises
        RateLimited when the reset is more than MAX_RATE_WAIT away. A second 429 raises
        RateLimited at once.

        Each attempt adds one to counter["requests"], so the caller can enforce its cap.
        The rate limit headers of the last answer go to counter["rate_remaining"] and
        counter["rate_reset"].
        """
        if counter is None:
            counter = {"requests": 0}
        last_status = None
        for attempt, delay in enumerate((0.0, *RETRY_DELAYS)):
            if delay and last_status != 429:
                time.sleep(delay)
            counter["requests"] += 1
            try:
                resp = self.session.request(method, url, **kwargs)
            except httpx.TransportError:
                if attempt == len(RETRY_DELAYS) or counter["requests"] >= MAX_THREAD_REQUESTS:
                    raise
                last_status = None
                continue
            try:
                counter["rate_remaining"] = float(resp.headers["x-ratelimit-remaining"])
                counter["rate_reset"] = float(resp.headers["x-ratelimit-reset"])
            except (KeyError, ValueError):
                pass
            if resp.status_code not in RETRY_STATUSES or counter["requests"] >= MAX_THREAD_REQUESTS:
                return resp
            if resp.status_code == 429 and last_status == 429:
                raise RateLimited(self.rate.seconds_left())
            last_status = resp.status_code
        return resp

    def read_post(self, url: str, depth: Optional[int] = None,
                  max_comments: Optional[int] = None) -> dict:
        """Read a Reddit post with its full comment tree.

        Reddit sends at most THREAD_LIMIT comments in the first page and hides the
        rest behind "more" stubs. This method expands each stub with
        /api/morechildren, or with the permalink of the parent comment for a
        "continue this thread" stub, until the tree is complete or the request cap
        is reached. The "comments_info" field tells if the tree is partial and why.

        Args:
            url: Post URL or ID
            depth: How many levels of comment replies to return (None: all)
            max_comments: Maximum comments to return (None: all)

        Returns:
            Dict with post data, comments and comments_info
        """
        url = self._normalize_url(url)

        # Strip query params and the .json suffix
        url = url.split('?')[0].rstrip('/')
        url = url.removesuffix('.json')

        self._ensure_logged_in()
        counter = {"requests": 0}
        params = {"limit": THREAD_LIMIT, "raw_json": 1}
        try:
            resp = self._request("GET", f"{url}.json", counter, params=params)
        except RateLimited as e:
            return {"success": False, "error": str(e)}
        if resp.status_code != 200:
            return {"success": False, "error": f"HTTP {resp.status_code}"}

        try:
            data = resp.json()
        except json.JSONDecodeError:
            return {"success": False, "error": "Invalid JSON response"}

        if isinstance(data, dict) and 'error' in data:
            return {"success": False, "error": data.get('message', data['error'])}

        # Extract post data
        post_data = data[0]['data']['children'][0]['data']
        post = {
            "id": post_data.get('name'),
            "subreddit": post_data.get('subreddit'),
            "author": post_data.get('author'),
            "title": post_data.get('title'),
            "selftext": post_data.get('selftext'),
            "url": post_data.get('url') if not post_data.get('is_self') else None,
            "score": post_data.get('score'),
            "created_utc": post_data.get('created_utc'),
            "num_comments": post_data.get('num_comments'),
            "permalink": post_data.get('permalink'),
            "flair": post_data.get('link_flair_text'),
        }
        link_id = post["id"]
        sort = post_data.get('suggested_sort') or "confidence"

        top: list = []
        nodes: dict = {}   # comment fullname -> comment dict
        stubs: list = []   # "more" stubs that are not expanded yet

        def add_children(children, parent_id):
            """Put Reddit things into the tree under parent_id. Return the ones whose parent is unknown."""
            orphans = []
            for child in children:
                c = child.get('data', {})
                pid = c.get('parent_id', parent_id)
                if child.get('kind') == 'more':
                    stubs.append(c)
                    continue
                if child.get('kind') != 't1' or not c.get('name') or c['name'] in nodes:
                    continue
                if pid == link_id:
                    siblings, level = top, 1
                elif pid in nodes:
                    siblings, level = nodes[pid]['replies'], nodes[pid]['depth'] + 1
                else:
                    orphans.append(child)
                    continue
                node = {
                    "id": c.get('name'),
                    "parent_id": pid,
                    "author": c.get('author'),
                    "body": c.get('body'),
                    "score": c.get('score'),
                    "created_utc": c.get('created_utc'),
                    "depth": level,
                    "replies": [],
                }
                nodes[node["id"]] = node
                siblings.append(node)
                replies = c.get('replies')
                if replies and isinstance(replies, dict):
                    orphans += add_children(replies.get('data', {}).get('children', []), node["id"])
            return orphans

        comment_children = data[1]['data']['children'] if len(data) > 1 else []
        add_children(comment_children, link_id)

        # Expand the "more" stubs
        errors = []
        retried: set = set()  # ids that were asked for a second time
        hidden: list = []     # ids that did not come back twice
        waiting: list = []    # comments whose parent did not come yet
        while stubs and (max_comments is None or len(nodes) < max_comments):
            if counter["requests"] >= MAX_THREAD_REQUESTS:
                break
            if counter.get("rate_remaining", RATE_RESERVE) < RATE_RESERVE:
                errors.append(f"Reddit rate limit: {counter['rate_remaining']:.0f} requests left, "
                              f"the limit resets in {counter['rate_reset']:.0f} s")
                break
            stub = stubs.pop(0)
            if not stub.get('children') and stub.get('parent_id') not in nodes:
                errors.append(f"a 'continue this thread' stub under {stub.get('parent_id')} has no loaded parent")
                continue
            time.sleep(REQUEST_DELAY)
            if stub.get('children'):
                # Batch the ids of this stub with the ids of the next stubs
                ids = list(stub['children'])
                while stubs and stubs[0].get('children') and len(ids) + len(stubs[0]['children']) <= MORE_BATCH:
                    ids += stubs.pop(0)['children']
                rest = ids[MORE_BATCH:]
                if rest:
                    stubs.insert(0, {**stub, "children": rest, "count": len(rest)})
                    ids = ids[:MORE_BATCH]
                try:
                    resp = self._request("POST", f"{BASE_URL}/api/morechildren", counter, data={
                        "api_type": "json",
                        "link_id": link_id,
                        "children": ",".join(ids),
                        "limit_children": "false",
                        "sort": sort,
                        "raw_json": 1,
                    })
                except RateLimited as e:
                    stubs.insert(0, {**stub, "children": ids, "count": len(ids)})
                    errors.append(str(e))
                    break
                try:
                    things = resp.json()["json"]["data"]["things"] if resp.status_code == 200 else None
                except (json.JSONDecodeError, KeyError, TypeError):
                    things = None
                if things is None:
                    errors.append(f"/api/morechildren answered HTTP {resp.status_code}")
                    continue
                things = [_html_thing_to_json(t) for t in things]
                # Reddit cuts a long answer and does not always list the cut ids in a new
                # stub. Ask once more for each such id. An id that does not come back
                # twice is a comment that Reddit does not show.
                seen = {t["data"].get("name") for t in things}
                seen |= {f"t1_{i}" for t in things if t["kind"] == "more" for i in t["data"]["children"]}
                lost = [i for i in ids if f"t1_{i}" not in seen and f"t1_{i}" not in nodes]
                hidden += [i for i in lost if i in retried]
                lost = [i for i in lost if i not in retried]
                if lost:
                    retried.update(lost)
                    stubs.append({"parent_id": stub.get("parent_id"), "children": lost, "count": len(lost)})
                # Things come in tree order, but keep the ones whose parent comes later
                pending = waiting + things
                while pending:
                    left = add_children(pending, link_id)
                    if len(left) == len(pending):
                        break
                    pending = left
                waiting = pending
            else:
                # "Continue this thread": read the permalink of the parent comment
                parent_id = stub['parent_id']
                try:
                    resp = self._request("GET", f"{url}/{parent_id.removeprefix('t1_')}.json",
                                         counter, params=params)
                except RateLimited as e:
                    stubs.insert(0, stub)
                    errors.append(str(e))
                    break
                try:
                    sub = resp.json()[1]['data']['children'] if resp.status_code == 200 else None
                except (json.JSONDecodeError, KeyError, IndexError, TypeError):
                    sub = None
                if not sub:
                    errors.append(f"comment permalink answered HTTP {resp.status_code}")
                    continue
                replies = sub[0].get('data', {}).get('replies')
                if replies and isinstance(replies, dict):
                    add_children(replies.get('data', {}).get('children', []), parent_id)

        # Cut the tree to depth and max_comments, in reading order
        returned = 0

        def trim(comments):
            nonlocal returned
            out = []
            for c in comments:
                if max_comments is not None and returned >= max_comments:
                    break
                returned += 1
                kept = {**c, "replies": []}
                if depth is None or c["depth"] < depth:
                    kept["replies"] = trim(c["replies"])
                out.append(kept)
            return out

        comments = trim(top)

        deleted = sum(1 for c in nodes.values()
                      if c["author"] in (None, '[deleted]') or c["body"] in ('[deleted]', '[removed]'))
        not_loaded = sum(s.get('count', 0) or 1 for s in stubs)
        reasons = []
        if stubs:
            reasons.append(f"{len(stubs)} 'more' stubs with about {not_loaded} comments are not loaded"
                           + (f": the cap of {MAX_THREAD_REQUESTS} requests was reached"
                              if counter["requests"] >= MAX_THREAD_REQUESTS else ""))
        reasons += errors
        if waiting:
            reasons.append(f"{len(waiting)} comments are not returned because their parent did not come back")
        if returned < len(nodes):
            reasons.append(f"cut to max_comments={max_comments} and depth={depth}: "
                           f"{len(nodes) - returned} loaded comments are not returned")
        if hidden:
            reasons.append(f"{len(hidden)} comment ids from 'more' stubs did not come back after two "
                           "requests: Reddit does not show them (removed or filtered)")
        num = post["num_comments"] or 0
        if len(nodes) < num:
            reasons.append(f"num_comments={num} also counts comments that Reddit does not show, "
                           f"so it can be higher than the {len(nodes)} loaded comments")

        return {
            "success": True,
            "post": post,
            "comments": comments,
            "comments_info": {
                "num_comments": post["num_comments"],
                "loaded": len(nodes),
                "returned": returned,
                "deleted_or_removed": deleted,
                "hidden_by_reddit": len(hidden),
                "requests": counter["requests"],
                "partial": bool(stubs or errors or waiting or returned < len(nodes)),
                "notes": reasons,
            },
        }

    def thread_search(self, url: str, query: str, author: Optional[str] = None,
                      min_score: Optional[int] = None, max_results: int = 25,
                      regex: bool = False) -> dict:
        """Search the comments of one thread.

        Loads the full comment tree once, then returns the comments whose body
        matches the query (case-insensitive text, or a regular expression).

        Args:
            url: Post URL or ID
            query: Text or regular expression to find in the comment body
            author: Only comments of this author (case-insensitive)
            min_score: Only comments with at least this score
            max_results: Maximum matches to return
            regex: Treat query as a regular expression

        Returns:
            Dict with the matches, each with the path of parent comment ids
        """
        try:
            pattern = re.compile(query if regex else re.escape(query), re.IGNORECASE)
        except re.error as e:
            return {"success": False, "error": f"Invalid regex: {e}"}

        result = self.read_post(url)
        if not result.get("success"):
            return result

        matches = []
        total = 0

        def walk(comments, path):
            nonlocal total
            for c in comments:
                body = c.get("body") or ""
                m = pattern.search(body)
                if (m and (author is None or (c.get("author") or "").lower() == author.lower())
                        and (min_score is None or (c.get("score") or 0) >= min_score)):
                    total += 1
                    if len(matches) < max_results:
                        start = max(m.start() - 80, 0)
                        end = min(m.end() + 120, len(body))
                        excerpt = ("…" if start else "") + body[start:end] + ("…" if end < len(body) else "")
                        matches.append({
                            "id": c["id"],
                            "author": c["author"],
                            "score": c["score"],
                            "depth": c["depth"],
                            "excerpt": excerpt,
                            "path": path,
                        })
                walk(c["replies"], path + [c["id"]])

        walk(result["comments"], [])

        return {
            "success": True,
            "post": {k: result["post"][k] for k in ("id", "title", "permalink", "num_comments")},
            "query": query,
            "total_matches": total,
            "matches": matches,
            "comments_info": result["comments_info"],
        }

    def _get_rss(self, url: str) -> dict:
        """Read a Reddit Atom feed and return its posts in the listing shape."""
        resp = self._request("GET", url)
        if resp.status_code != 200:
            return {"success": False, "error": f"HTTP {resp.status_code}"}

        try:
            root = ET.fromstring(resp.text)
        except ET.ParseError:
            return {"success": False, "error": "Invalid RSS response"}

        ns = {"a": "http://www.w3.org/2005/Atom"}
        posts = []
        for entry in root.findall("a:entry", ns):
            author = (entry.findtext("a:author/a:name", default="", namespaces=ns) or "").removeprefix("/u/")
            link = entry.find("a:link", ns)
            permalink = re.sub(r"^https?://[^/]+", "", link.get("href", "")) if link is not None else None
            created = None
            updated = entry.findtext("a:updated", namespaces=ns)
            if updated:
                try:
                    created = datetime.fromisoformat(updated).timestamp()
                except ValueError:
                    pass
            posts.append({
                "id": entry.findtext("a:id", namespaces=ns),
                "title": entry.findtext("a:title", namespaces=ns),
                "author": author,
                "score": None,
                "num_comments": None,
                "created_utc": created,
                "permalink": permalink,
                "url": None,
                "is_self": None,
                "stickied": None,
            })
        return {"success": True, "posts": posts}

    def _get_search_html(self, url: str) -> dict:
        """Read an old.reddit.com HTML search page and return its posts in the listing shape.

        Each post of the page is a div with the class "search-result-link" and a
        data-fullname="t3_..." attribute. The page has no post URL and no is_self flag,
        so these fields are None.
        """
        resp = self._request("GET", url)
        if resp.status_code != 200:
            return {"success": False, "error": f"HTTP {resp.status_code}"}

        posts = []
        blocks = re.split(r'<div class="[^"]*\bsearch-result-link\b[^"]*"\s', resp.text)[1:]
        for block in blocks:
            fullname = re.match(r'data-fullname="(t3_[a-z0-9]+)"', block)
            if not fullname:
                continue
            title = re.search(r'<a href="([^"]*)" class="search-title[^"]*"[^>]*>(.*?)</a>', block, re.S)
            score = re.search(r'class="search-score">(-?[\d,]+) points?<', block)
            comments = re.search(r'class="search-comments[^"]*"[^>]*>([\d,]+) comments?<', block)
            created = re.search(r'<time[^>]* datetime="([^"]+)"', block)
            author = re.search(r'class="author[^"]*"[^>]*>([^<]+)</a>', block)
            posts.append({
                "id": fullname.group(1),
                "title": html.unescape(re.sub(r"<[^>]+>", "", title.group(2))).strip() if title else None,
                "author": author.group(1) if author else "[deleted]",
                "score": int(score.group(1).replace(",", "")) if score else None,
                "num_comments": int(comments.group(1).replace(",", "")) if comments else 0,
                "created_utc": datetime.fromisoformat(created.group(1)).timestamp() if created else None,
                "permalink": re.sub(r"^https?://[^/]+", "", title.group(1)) if title else None,
                "url": None,
                "is_self": None,
                "stickied": None,
            })
        return {"success": True, "posts": posts}

    def read_listing(self, subreddit: str, limit: int = 15, skip: int = 0,
                     sort: str = "hot") -> dict:
        """Read posts from a subreddit.

        Args:
            subreddit: Subreddit name (without r/)
            limit: Number of posts to return
            skip: Number of posts to skip
            sort: Sort order (hot, new, top, rising)

        Returns:
            Dict with list of posts
        """
        fetch_count = skip + limit
        url = f"{BASE_URL}/r/{subreddit}/{sort}.json?limit={fetch_count}"

        self._ensure_logged_in()
        resp = self._request("GET", url)
        if resp.status_code == 403:
            # Reddit blocks the .json listings but still serves the Atom feed.
            rss = self._get_rss(f"{BASE_URL}/r/{subreddit}/{sort}.rss?limit={fetch_count}")
            if rss.get("success"):
                return {
                    "success": True,
                    "subreddit": subreddit,
                    "posts": rss["posts"][skip:skip + limit],
                    "note": "From the RSS feed: score and num_comments are not available.",
                }
        if resp.status_code != 200:
            return {"success": False, "error": f"HTTP {resp.status_code}"}

        try:
            data = resp.json()
        except json.JSONDecodeError:
            return {"success": False, "error": "Invalid JSON response"}

        if isinstance(data, dict) and 'error' in data:
            return {"success": False, "error": data.get('message', data['error'])}

        posts = []
        children = data.get('data', {}).get('children', [])
        for child in children[skip:skip+limit]:
            if child.get('kind') != 't3':
                continue
            p = child['data']
            posts.append({
                "id": p.get('name'),
                "title": p.get('title'),
                "author": p.get('author'),
                "score": p.get('score'),
                "num_comments": p.get('num_comments'),
                "created_utc": p.get('created_utc'),
                "permalink": p.get('permalink'),
                "url": p.get('url') if not p.get('is_self') else None,
                "is_self": p.get('is_self'),
                "stickied": p.get('stickied'),
            })

        return {
            "success": True,
            "subreddit": subreddit,
            "posts": posts,
        }

    def search(self, subreddit: str, query: str, limit: int = 15,
               sort: str = "relevance", time_filter: str = "all") -> dict:
        """Search within a subreddit.

        Args:
            subreddit: Subreddit name
            query: Search query
            limit: Max results
            sort: relevance, hot, top, new, comments
            time_filter: all, hour, day, week, month, year

        Returns:
            Dict with search results
        """
        params = {
            "q": query,
            "restrict_sr": "on",
            "sort": sort,
            "t": time_filter,
            "limit": limit,
        }
        url = f"{BASE_URL}/r/{subreddit}/search.json?{urlencode(params)}"

        self._ensure_logged_in()
        # Each 403 costs one request of the rate limit, so after the first 403 the
        # search skips search.json for the life of the process
        resp = None
        if not self.search_json_blocked:
            resp = self._request("GET", url)
            self.search_json_blocked = resp.status_code == 403
        if self.search_json_blocked:
            # Reddit blocks the .json search for a logged-in session, and also its
            # Atom feed, but still serves the HTML search page of old.reddit.com.
            page = self._get_search_html(f"{BASE_URL}/r/{subreddit}/search?{urlencode(params)}")
            if page.get("success"):
                return {
                    "success": True,
                    "subreddit": subreddit,
                    "query": query,
                    "posts": page["posts"][:limit],
                    "note": "From the HTML search page: url and is_self are not available.",
                }
            rss = self._get_rss(f"{BASE_URL}/r/{subreddit}/search.rss?{urlencode(params)}")
            if rss.get("success"):
                return {
                    "success": True,
                    "subreddit": subreddit,
                    "query": query,
                    "posts": rss["posts"][:limit],
                    "note": "From the RSS feed: score and num_comments are not available.",
                }
            return {"success": False,
                    "error": f"HTTP 403 on search.json, {page['error']} on the HTML search page, "
                             f"{rss['error']} on search.rss"}
        if resp.status_code != 200:
            return {"success": False, "error": f"HTTP {resp.status_code}"}

        try:
            data = resp.json()
        except json.JSONDecodeError:
            return {"success": False, "error": "Invalid JSON response"}

        posts = []
        for child in data.get('data', {}).get('children', []):
            if child.get('kind') != 't3':
                continue
            p = child['data']
            posts.append({
                "id": p.get('name'),
                "title": p.get('title'),
                "author": p.get('author'),
                "score": p.get('score'),
                "num_comments": p.get('num_comments'),
                "created_utc": p.get('created_utc'),
                "permalink": p.get('permalink'),
                "is_self": p.get('is_self'),
            })

        return {
            "success": True,
            "subreddit": subreddit,
            "query": query,
            "posts": posts,
        }

    # =========================================================================
    # WRITE OPERATIONS (auth required)
    # =========================================================================

    def _already_replied(self, thing_id: str) -> bool:
        """Check if we've already replied to this thing."""
        if not self.username:
            return False

        info_url = f"{BASE_URL}/api/info.json"
        resp = self.session.get(info_url, params={"id": thing_id})

        try:
            data = resp.json()
        except json.JSONDecodeError:
            return False

        children = data.get("data", {}).get("children", [])
        if not children:
            return False

        thing_data = children[0].get("data", {})
        permalink = thing_data.get("permalink")
        if not permalink:
            return False

        reply_url = f"{BASE_URL}{permalink}.json"
        resp = self.session.get(reply_url, params={"limit": 100})

        try:
            thread_data = resp.json()
        except json.JSONDecodeError:
            return False

        def check_replies(obj) -> bool:
            if isinstance(obj, dict):
                if obj.get("kind") == "t1":
                    author = obj.get("data", {}).get("author", "")
                    if author.lower() == self.username.lower():
                        return True
                    replies = obj.get("data", {}).get("replies")
                    if replies and isinstance(replies, dict):
                        return check_replies(replies)
                elif obj.get("kind") == "Listing":
                    for child in obj.get("data", {}).get("children", []):
                        if check_replies(child):
                            return True
                elif "data" in obj:
                    return check_replies(obj.get("data"))
                elif "children" in obj:
                    for child in obj.get("children", []):
                        if check_replies(child):
                            return True
            elif isinstance(obj, list):
                for item in obj:
                    if check_replies(item):
                        return True
            return False

        if isinstance(thread_data, list) and len(thread_data) > 1:
            return check_replies(thread_data[1])
        return check_replies(thread_data)

    def comment(self, thing_id: str, text: str, check_existing: bool = True) -> dict:
        """Post a comment.

        Args:
            thing_id: The fullname to reply to (t3_xxx for post, t1_xxx for comment).
                      Bare IDs without a type prefix are assumed to be comments (t1_).
            text: Comment text (markdown)
            check_existing: If True, check if we already replied

        Returns:
            Dict with success status and comment info
        """
        # Auto-prefix bare IDs (assume comment/t1_ if no Reddit fullname prefix)
        import re
        if thing_id and not re.match(r'^t\d_', thing_id):
            thing_id = f"t1_{thing_id}"

        if not self._ensure_logged_in():
            return {"success": False, "error": "Not logged in"}

        if check_existing and self._already_replied(thing_id):
            return {"success": False, "error": f"Already replied to {thing_id}"}

        data = {
            "thing_id": thing_id,
            "text": text,
            "api_type": "json",
            "uh": self.modhash,
        }

        resp = self.session.post(f"{BASE_URL}/api/comment", data=data)

        try:
            result = resp.json()
        except json.JSONDecodeError:
            return {"success": False, "error": "Invalid response"}

        if "json" in result:
            errors = result["json"].get("errors", [])
            if errors:
                return {"success": False, "error": str(errors)}

            things = result["json"].get("data", {}).get("things", [])
            if things:
                d = things[0].get("data", {})
                comment_id = d.get("id") or d.get("name")
                # Permalink not in response directly; parse from HTML content
                permalink = None
                content = d.get("content", "")
                match = re.search(r'data-permalink="([^"]+)"', content)
                if match:
                    permalink = match.group(1)
                return {
                    "success": True,
                    "id": comment_id,
                    "permalink": f"https://reddit.com{permalink}" if permalink else None,
                }

        return {"success": True, "id": None, "permalink": None}

    def submit(self, subreddit: str, title: str, text: Optional[str] = None,
               url: Optional[str] = None, flair_id: Optional[str] = None,
               flair_text: Optional[str] = None) -> dict:
        """Submit a new post.

        Args:
            subreddit: Subreddit name (without r/)
            title: Post title
            text: Self post text (for text posts)
            url: Link URL (for link posts)
            flair_id: Optional flair ID

        Returns:
            Dict with success status and post info
        """
        if not self._ensure_logged_in():
            return {"success": False, "error": "Not logged in"}

        if text and url:
            return {"success": False, "error": "Cannot submit both text and url"}

        data = {
            "sr": subreddit,
            "title": title,
            "kind": "link" if url else "self",
            "api_type": "json",
            "uh": self.modhash,
            "resubmit": "true",
        }

        if text:
            data["text"] = text
        if url:
            data["url"] = url
        if flair_id:
            data["flair_id"] = flair_id
        if flair_text:
            data["flair_text"] = flair_text

        resp = self.session.post(f"{BASE_URL}/api/submit", data=data)

        try:
            result = resp.json()
        except json.JSONDecodeError:
            return {"success": False, "error": "Invalid response"}

        if "json" in result:
            errors = result["json"].get("errors", [])
            if errors:
                return {"success": False, "error": str(errors)}

            d = result["json"].get("data", {})
            if d.get("url"):
                return {
                    "success": True,
                    "url": d["url"],
                    "id": d.get("name"),
                }

        return {"success": True, "raw": result}

    def vote(self, thing_id: str, direction: int) -> dict:
        """Vote on a post or comment.

        Args:
            thing_id: The fullname to vote on
            direction: 1 (upvote), -1 (downvote), 0 (remove vote)

        Returns:
            Dict with success status
        """
        if not self._ensure_logged_in():
            return {"success": False, "error": "Not logged in"}

        if direction not in (-1, 0, 1):
            return {"success": False, "error": "Direction must be -1, 0, or 1"}

        data = {
            "id": thing_id,
            "dir": direction,
            "uh": self.modhash,
        }

        resp = self.session.post(f"{BASE_URL}/api/vote", data=data)

        if resp.status_code == 200:
            return {"success": True, "thing_id": thing_id, "direction": direction}
        return {"success": False, "error": f"HTTP {resp.status_code}"}

    def delete(self, thing_id: str) -> dict:
        """Delete a post or comment.

        Args:
            thing_id: The fullname to delete

        Returns:
            Dict with success status
        """
        if not self._ensure_logged_in():
            return {"success": False, "error": "Not logged in"}

        data = {
            "id": thing_id,
            "uh": self.modhash,
        }

        resp = self.session.post(f"{BASE_URL}/api/del", data=data)

        if resp.status_code == 200:
            return {"success": True, "thing_id": thing_id}
        return {"success": False, "error": f"HTTP {resp.status_code}"}

    def inbox(self, limit: int = 25, unread_only: bool = False) -> dict:
        """Get inbox messages.

        Args:
            limit: Max messages to retrieve
            unread_only: Only get unread messages

        Returns:
            Dict with messages list
        """
        if not self._ensure_logged_in():
            return {"success": False, "error": "Not logged in"}

        url = f"{BASE_URL}/message/{'unread' if unread_only else 'inbox'}.json"
        resp = self._request("GET", url, params={"limit": limit})

        if resp.status_code != 200:
            return {"success": False, "error": f"HTTP {resp.status_code}"}

        try:
            data = resp.json()
        except json.JSONDecodeError:
            return {"success": False, "error": "Invalid JSON response"}

        messages = []
        for child in data.get("data", {}).get("children", []):
            msg = child.get("data", {})
            messages.append({
                "id": msg.get("name"),
                "author": msg.get("author"),
                "subject": msg.get("subject"),
                "body": msg.get("body"),
                "context": msg.get("context"),
                "created_utc": msg.get("created_utc"),
                "new": msg.get("new"),
                "type": child.get("kind"),
            })

        return {"success": True, "messages": messages}

    # =========================================================================
    # ASYNC WRITE OPERATIONS (for MCP server)
    # =========================================================================

    async def async_comment(self, thing_id: str, text: str, check_existing: bool = True) -> dict:
        """Post a comment (async version)."""
        if not await self._async_ensure_logged_in():
            return {"success": False, "error": "Not logged in"}

        if check_existing and self._already_replied(thing_id):
            return {"success": False, "error": f"Already replied to {thing_id}"}

        data = {
            "thing_id": thing_id,
            "text": text,
            "api_type": "json",
            "uh": self.modhash,
        }

        resp = self.session.post(f"{BASE_URL}/api/comment", data=data)

        try:
            result = resp.json()
        except json.JSONDecodeError:
            return {"success": False, "error": "Invalid response"}

        if "json" in result:
            errors = result["json"].get("errors", [])
            if errors:
                return {"success": False, "error": str(errors)}

            things = result["json"].get("data", {}).get("things", [])
            if things:
                d = things[0].get("data", {})
                comment_id = d.get("id") or d.get("name")
                # Permalink not in response directly; parse from HTML content
                permalink = None
                content = d.get("content", "")
                match = re.search(r'data-permalink="([^"]+)"', content)
                if match:
                    permalink = match.group(1)
                return {
                    "success": True,
                    "id": comment_id,
                    "permalink": f"https://reddit.com{permalink}" if permalink else None,
                }

        return {"success": True, "id": None, "permalink": None}

    async def async_submit(self, subreddit: str, title: str, text: Optional[str] = None,
                           url: Optional[str] = None, flair_id: Optional[str] = None,
                           flair_text: Optional[str] = None) -> dict:
        """Submit a new post (async version)."""
        if not await self._async_ensure_logged_in():
            return {"success": False, "error": "Not logged in"}

        if text and url:
            return {"success": False, "error": "Cannot submit both text and url"}

        data = {
            "sr": subreddit,
            "title": title,
            "kind": "link" if url else "self",
            "api_type": "json",
            "uh": self.modhash,
            "resubmit": "true",
        }

        if text:
            data["text"] = text
        if url:
            data["url"] = url
        if flair_id:
            data["flair_id"] = flair_id
        if flair_text:
            data["flair_text"] = flair_text

        resp = self.session.post(f"{BASE_URL}/api/submit", data=data)

        try:
            result = resp.json()
        except json.JSONDecodeError:
            return {"success": False, "error": "Invalid response"}

        if "json" in result:
            errors = result["json"].get("errors", [])
            if errors:
                return {"success": False, "error": str(errors)}

            d = result["json"].get("data", {})
            if d.get("url"):
                return {
                    "success": True,
                    "url": d["url"],
                    "id": d.get("name"),
                }

        return {"success": True, "raw": result}

    async def async_vote(self, thing_id: str, direction: int) -> dict:
        """Vote on a post or comment (async version)."""
        if not await self._async_ensure_logged_in():
            return {"success": False, "error": "Not logged in"}

        if direction not in (-1, 0, 1):
            return {"success": False, "error": "Direction must be -1, 0, or 1"}

        data = {
            "id": thing_id,
            "dir": direction,
            "uh": self.modhash,
        }

        resp = self.session.post(f"{BASE_URL}/api/vote", data=data)

        if resp.status_code == 200:
            return {"success": True, "thing_id": thing_id, "direction": direction}
        return {"success": False, "error": f"HTTP {resp.status_code}"}

    async def async_delete(self, thing_id: str) -> dict:
        """Delete a post or comment (async version)."""
        if not await self._async_ensure_logged_in():
            return {"success": False, "error": "Not logged in"}

        data = {
            "id": thing_id,
            "uh": self.modhash,
        }

        resp = self.session.post(f"{BASE_URL}/api/del", data=data)

        if resp.status_code == 200:
            return {"success": True, "thing_id": thing_id}
        return {"success": False, "error": f"HTTP {resp.status_code}"}

    async def async_inbox(self, limit: int = 25, unread_only: bool = False) -> dict:
        """Get inbox messages (async version)."""
        if not await self._async_ensure_logged_in():
            return {"success": False, "error": "Not logged in"}

        url = f"{BASE_URL}/message/{'unread' if unread_only else 'inbox'}.json"
        resp = self._request("GET", url, params={"limit": limit})

        if resp.status_code != 200:
            return {"success": False, "error": f"HTTP {resp.status_code}"}

        try:
            data = resp.json()
        except json.JSONDecodeError:
            return {"success": False, "error": "Invalid JSON response"}

        messages = []
        for child in data.get("data", {}).get("children", []):
            msg = child.get("data", {})
            messages.append({
                "id": msg.get("name"),
                "author": msg.get("author"),
                "subject": msg.get("subject"),
                "body": msg.get("body"),
                "context": msg.get("context"),
                "created_utc": msg.get("created_utc"),
                "new": msg.get("new"),
                "type": child.get("kind"),
            })

        return {"success": True, "messages": messages}


# =============================================================================
# CLI
# =============================================================================

def format_post(post: dict, comments: list, depth: int = 1) -> str:
    """Format a post and comments for display."""
    lines = []
    lines.append("=" * 79)
    lines.append(f"r/{post['subreddit']} | u/{post['author']} | {post['score']} points | {post['id']}")
    lines.append("=" * 79)
    lines.append("")
    lines.append(post['title'])
    lines.append("")

    if post.get('url'):
        lines.append(f"Link: {post['url']}")
        lines.append("")

    if post.get('selftext'):
        lines.append(post['selftext'])
        lines.append("")

    lines.append("-" * 79)
    lines.append(f"COMMENTS (depth: {depth or 'all'})")
    lines.append("-" * 79)

    def format_comments(comments: list, indent: int = 0):
        for c in comments:
            prefix = "  " * indent
            marker = "▸" if indent == 0 else "↳"
            lines.append("")
            lines.append(f"{prefix}{marker} u/{c['author']} ({c['score']} pts) [{c['id']}]")
            for body_line in (c['body'] or '').split('\n'):
                lines.append(f"{prefix}{body_line}")
            if c.get('replies'):
                format_comments(c['replies'], indent + 1)

    format_comments(comments)
    return '\n'.join(lines)


def format_listing(subreddit: str, posts: list) -> str:
    """Format a subreddit listing for display."""
    lines = []
    lines.append("=" * 79)
    lines.append(f"r/{subreddit}")
    lines.append("=" * 79)
    lines.append("")

    for p in posts:
        score = str(p['score']).rjust(5)
        icon = "📌 " if p.get('stickied') else ("💬 " if p.get('is_self') else "🔗 ")
        title = p['title'][:70] + ("..." if len(p['title']) > 70 else "")
        lines.append(f"{score} │ {icon}{title}")
        lines.append(f"       https://reddit.com{p['permalink']}")

    return '\n'.join(lines)


def _try_extract_session(cj) -> Optional[dict]:
    """Try to extract and verify a Reddit session from a cookie jar.

    Returns dict with username and cookie value if successful, None otherwise.
    """
    cookies = {c.name: c.value for c in cj if 'reddit' in c.domain}

    if 'reddit_session' not in cookies:
        return None

    # Got a session cookie - verify it works
    session = httpx.Client(headers=HEADERS, follow_redirects=True, timeout=30.0)
    session.headers.update(HEADERS)
    session.cookies.set('reddit_session', cookies['reddit_session'], domain='.reddit.com')

    # Fetch user info to get username
    resp = session.get(f"{BASE_URL}/api/me.json")
    if resp.status_code != 200:
        return None

    try:
        user_data = resp.json()
        username = user_data.get('data', {}).get('name')
        if not username:
            return None
        return {"username": username, "cookie": cookies['reddit_session']}
    except json.JSONDecodeError:
        return None


def auth_from_browser(browser: str = None) -> dict:
    """Extract Reddit session from browser cookies.

    Args:
        browser: Specific browser to use (firefox, chrome, chromium, edge, opera, brave).
                 If None, tries each in order.

    Returns:
        Dict with success status and session info
    """
    try:
        import browser_cookie3
    except ImportError:
        return {"success": False, "error": "browser_cookie3 not installed. Run: pip install \"reddit-mcp-noapi[browser]\""}

    # Snap/Flatpak alternate paths for Chrome-based browsers
    home = Path.home()
    alternate_paths = {
        "chromium": [
            home / "snap/chromium/common/chromium/Default/Cookies",
            home / ".var/app/org.chromium.Chromium/config/chromium/Default/Cookies",
        ],
        "chrome": [
            home / "snap/google-chrome/common/google-chrome/Default/Cookies",
            home / ".var/app/com.google.Chrome/config/google-chrome/Default/Cookies",
        ],
    }

    # Map of browser names to functions
    browsers = {
        "firefox": browser_cookie3.firefox,
        "chrome": browser_cookie3.chrome,
        "chromium": browser_cookie3.chromium,
        "safari": browser_cookie3.safari,
        "edge": browser_cookie3.edge,
        "opera": browser_cookie3.opera,
        "brave": browser_cookie3.brave,
    }

    # If specific browser requested, only try that one
    if browser:
        browser = browser.lower()
        if browser not in browsers:
            return {"success": False, "error": f"Unknown browser: {browser}. Options: {', '.join(browsers.keys())}"}
        browsers_to_try = [(browser, browsers[browser])]
    else:
        browsers_to_try = list(browsers.items())

    # Try each browser
    for browser_name, browser_func in browsers_to_try:
        # First try standard path via browser_cookie3
        try:
            cj = browser_func(domain_name='.reddit.com')
            result = _try_extract_session(cj)
            if result:
                save_session({'reddit_session': result['cookie']}, result['username'], browser_name)
                return {
                    "success": True,
                    "browser": browser_name,
                    "username": result['username'],
                    "session_file": str(SESSION_FILE),
                }
        except Exception:
            pass

        # Try alternate paths (Snap/Flatpak) for Chrome-based browsers
        if browser_name in alternate_paths:
            for alt_path in alternate_paths[browser_name]:
                if not alt_path.exists():
                    continue
                try:
                    # Use Chrome class with custom cookie_file (works for Chromium too)
                    # Note: Chrome() returns an object, need to call .load() to get cookies
                    chrome = browser_cookie3.Chrome(
                        cookie_file=str(alt_path),
                        domain_name='.reddit.com'
                    )
                    cj = chrome.load()
                    result = _try_extract_session(cj)
                    if result:
                        # Save just browser_name so auto-refresh can find it
                        save_session({'reddit_session': result['cookie']}, result['username'], browser_name)
                        return {
                            "success": True,
                            "browser": f"{browser_name} (snap/flatpak)",
                            "username": result['username'],
                            "session_file": str(SESSION_FILE),
                        }
                except Exception:
                    continue

    return {
        "success": False,
        "error": "No Reddit session found in any browser. Make sure you're logged into Reddit."
    }


def main():
    try:
        _main()
    except RateLimited as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)


def _main():
    import argparse

    parser = argparse.ArgumentParser(
        description="Reddit client - read and write without API keys"
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    # Auth - import session from browser
    auth_parser = subparsers.add_parser("auth", help="Import Reddit session from browser")
    auth_parser.add_argument("--browser", "-b",
                            choices=["firefox", "chrome", "chromium", "safari", "edge", "opera", "brave"],
                            help="Specific browser to use (auto-detects if not specified)")

    # Read post
    read_parser = subparsers.add_parser("read", help="Read a post with comments")
    read_parser.add_argument("url", help="Post URL or ID")
    read_parser.add_argument("--depth", type=int, default=None, help="Comment reply depth (default: all)")
    read_parser.add_argument("--max-comments", type=int, default=None, help="Max comments (default: all)")
    read_parser.add_argument("--json", action="store_true", help="Output JSON")

    # Listing
    listing_parser = subparsers.add_parser("listing", help="List subreddit posts")
    listing_parser.add_argument("subreddit", help="Subreddit name")
    listing_parser.add_argument("--limit", type=int, default=15, help="Number of posts")
    listing_parser.add_argument("--skip", type=int, default=0, help="Posts to skip")
    listing_parser.add_argument("--sort", default="hot", choices=["hot", "new", "top", "rising"])
    listing_parser.add_argument("--json", action="store_true", help="Output JSON")

    # Search
    search_parser = subparsers.add_parser("search", help="Search within subreddit")
    search_parser.add_argument("subreddit", help="Subreddit name")
    search_parser.add_argument("query", help="Search query")
    search_parser.add_argument("--limit", type=int, default=15, help="Max results")
    search_parser.add_argument("--sort", default="relevance")
    search_parser.add_argument("--time", default="all", dest="time_filter")
    search_parser.add_argument("--json", action="store_true", help="Output JSON")

    # Inbox
    inbox_parser = subparsers.add_parser("inbox", help="Check inbox")
    inbox_parser.add_argument("--unread", action="store_true", help="Unread only")
    inbox_parser.add_argument("--limit", type=int, default=25, help="Max messages")
    inbox_parser.add_argument("--json", action="store_true", help="Output JSON")

    # Comment
    comment_parser = subparsers.add_parser("comment", help="Post a comment")
    comment_parser.add_argument("thing_id", help="Thing ID to reply to")
    comment_parser.add_argument("text", help="Comment text")
    comment_parser.add_argument("--no-check", action="store_true", help="Skip duplicate check")

    # Submit
    submit_parser = subparsers.add_parser("submit", help="Submit a new post")
    submit_parser.add_argument("subreddit", help="Subreddit name")
    submit_parser.add_argument("title", help="Post title")
    submit_parser.add_argument("--text", help="Self post text")
    submit_parser.add_argument("--url", help="Link URL")

    # Vote
    vote_parser = subparsers.add_parser("vote", help="Vote on a post/comment")
    vote_parser.add_argument("thing_id", help="Thing ID")
    vote_parser.add_argument("direction", type=int, choices=[-1, 0, 1], help="-1/0/1")

    # Delete
    delete_parser = subparsers.add_parser("delete", help="Delete a post/comment")
    delete_parser.add_argument("thing_id", help="Thing ID to delete")

    args = parser.parse_args()

    if args.command == "auth":
        result = auth_from_browser(browser=args.browser)
        if result.get("success"):
            print(f"✓ Imported session from {result['browser']}")
            print(f"  Username: {result['username']}")
            print(f"  Saved to: {result['session_file']}")
        else:
            print(f"✗ {result.get('error')}", file=sys.stderr)
            print("\nManual setup instructions:", file=sys.stderr)
            print("1. Log into Reddit in your browser", file=sys.stderr)
            print("2. Open DevTools (F12) → Application → Cookies → reddit.com", file=sys.stderr)
            print("3. Copy the 'reddit_session' cookie value", file=sys.stderr)
            print(f"4. Create {SESSION_FILE} with:", file=sys.stderr)
            print('   {"cookies": {"reddit_session": "YOUR_COOKIE"}, "username": "YOUR_USERNAME"}', file=sys.stderr)
            sys.exit(1)
        sys.exit(0)

    client = RedditClient()

    if args.command == "read":
        result = client.read_post(args.url, depth=args.depth, max_comments=args.max_comments)
        if args.json:
            print(json.dumps(result, indent=2))
        elif result.get("success"):
            print(format_post(result["post"], result["comments"], args.depth))
        else:
            print(f"Error: {result.get('error')}", file=sys.stderr)
            sys.exit(1)

    elif args.command == "listing":
        result = client.read_listing(args.subreddit, limit=args.limit, skip=args.skip, sort=args.sort)
        if args.json:
            print(json.dumps(result, indent=2))
        elif result.get("success"):
            print(format_listing(result["subreddit"], result["posts"]))
        else:
            print(f"Error: {result.get('error')}", file=sys.stderr)
            sys.exit(1)

    elif args.command == "search":
        result = client.search(args.subreddit, args.query, limit=args.limit,
                               sort=args.sort, time_filter=args.time_filter)
        if args.json:
            print(json.dumps(result, indent=2))
        elif result.get("success"):
            print(format_listing(f"{result['subreddit']} (search: {result['query']})", result["posts"]))
        else:
            print(f"Error: {result.get('error')}", file=sys.stderr)
            sys.exit(1)

    elif args.command == "inbox":
        result = client.inbox(limit=args.limit, unread_only=args.unread)
        if args.json:
            print(json.dumps(result, indent=2))
        elif result.get("success"):
            if not result["messages"]:
                print("No messages.")
            else:
                for msg in result["messages"]:
                    status = "[NEW] " if msg.get("new") else ""
                    print(f"\n{status}From u/{msg['author']}:")
                    if msg.get("subject"):
                        print(f"  Subject: {msg['subject']}")
                    body = msg.get('body', '')[:200]
                    print(f"  {body}{'...' if len(msg.get('body', '')) > 200 else ''}")
                    if msg.get("context"):
                        print(f"  Context: https://reddit.com{msg['context']}")
        else:
            print(f"Error: {result.get('error')}", file=sys.stderr)
            sys.exit(1)

    elif args.command == "comment":
        result = client.comment(args.thing_id, args.text, check_existing=not args.no_check)
        print(json.dumps(result, indent=2))
        sys.exit(0 if result.get("success") else 1)

    elif args.command == "submit":
        result = client.submit(args.subreddit, args.title, text=args.text, url=args.url)
        print(json.dumps(result, indent=2))
        sys.exit(0 if result.get("success") else 1)

    elif args.command == "vote":
        result = client.vote(args.thing_id, args.direction)
        print(json.dumps(result, indent=2))
        sys.exit(0 if result.get("success") else 1)

    elif args.command == "delete":
        result = client.delete(args.thing_id)
        print(json.dumps(result, indent=2))
        sys.exit(0 if result.get("success") else 1)


if __name__ == "__main__":
    main()
