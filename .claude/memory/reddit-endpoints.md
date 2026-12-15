---
name: reddit-endpoints
description: "Read this file before you change how the client reads Reddit, or how it handles an HTTP 403 or an HTTP 429."
metadata:
  type: reference
---

- Reddit blocks the TLS fingerprint of the Python `requests` library. With `requests`, each read answers HTTP 403 and `inbox` answers "Not logged in", also with a valid cookie. Use `httpx`.
- Without the `reddit_session` cookie, each endpoint answers HTTP 403. Each read calls `_ensure_logged_in` first, which puts the cookie on the session.
- With the cookie, these endpoints answer HTTP 403 "Blocked" on old.reddit.com and on www.reddit.com:
    - each `.json` listing and search, for example `new.json` and `search.json`
    - `/api/morechildren.json`
    - `/api/info` and `/api/info.json`
    - the Atom feed of a search, `search.rss`, also with an `Accept` header for a feed
- With the cookie, these endpoints answer HTTP 200:
    - a thread `.json` and a comment permalink `.json`
    - `message/inbox.json` and `message/unread.json`
    - the Atom feeds `new.rss`, `<sort>.rss` and a thread `.rss`
    - the HTML pages of old.reddit.com, the search page `/r/<sub>/search` too
    - `/api/morechildren` without `.json`, with GET or POST
- After an HTTP 403, `search` reads the HTML search page of old.reddit.com, and then `search.rss`. After the first 403 of `search.json` in a process, `search` skips `search.json`, because each 403 costs one request of the rate limit. A post of the HTML page has a `score` and a `num_comments`, but no `url` and no `is_self`. Each post is a `div` with the class `search-result-link` and the attribute `data-fullname="t3_..."`.
- After an HTTP 403, `read_listing` reads the `.rss` feed. An RSS post has no `score`, no `num_comments` and no `is_self`, so these fields are `None`.
- Each fallback answer has a `note` that names the source and the missing fields.
- The rate limit is 100 requests for each account (the cookie), not for each IP address. A request without the cookie has its own count of 200. The window is fixed, 10 minutes long, and aligned to the clock: it resets at :00, :10, :20 and so on. Each answer counts, a 403 too.
- Other clients of the same account use the same count, for example the browser of the user or the server on another machine. Thus a 429 can come at the first request of the server, and the count in the log of the server can be lower than `x-ratelimit-used`.
- Each answer has the headers `x-ratelimit-used`, `x-ratelimit-remaining` and `x-ratelimit-reset`, which gives the seconds to the reset. The login page `old.reddit.com` has them too. When the limit is used, Reddit answers HTTP 429 with an empty body. The log of the server shows the headers of each 429.
- Parallel requests alone do not cause a 429. In the log, 61 groups of 2 to 6 answers within 50 ms all got 200. Thus do not serialize the requests to prevent a 429.
- When Reddit blocks one more endpoint, first find the endpoints that still answer HTTP 200 with a probe. Then change the client to the most reliable one. For the probe, read this file: [live-checks.md](live-checks.md).
