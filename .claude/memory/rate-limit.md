---
name: rate-limit
description: "Read this file before you change how the client handles an HTTP 429, the waits or the retries of `RateLimiter` and `_request`, or before you analyze the rate limit in the log of the server."
metadata:
  type: reference
---

## How Reddit counts

- The rate limit is 100 requests for each account (the cookie), not for each IP address. A request without the cookie has its own count of 200. To tell an account count from an IP count, compare `x-ratelimit-used` of a request without the cookie with a request with the cookie.
- The window is fixed, 10 minutes long, and aligned to the clock: it resets at :00, :10, :20 and so on. Each answer counts, a 403 too.
- Other clients of the same account use the same count, for example the browser of the user or the server on another machine. Thus a 429 can come at the first request of the server, and the count in the log of the server can be lower than `x-ratelimit-used`.
- Each answer 200 has the headers `x-ratelimit-used`, `x-ratelimit-remaining` and `x-ratelimit-reset`, which gives the seconds to the reset. The login page `old.reddit.com` has them too. A 403 of `search.json` has none of them.
- When the limit is used, Reddit answers HTTP 429 with an empty body. Community reports show the `x-ratelimit-*` headers on a 429. The official Reddit Data API Wiki does not name `Retry-After`. The log of the server shows the headers of each 429.
- Parallel requests alone do not cause a 429. In the log, 61 groups of 2 to 6 answers within 50 ms all got 200.
- Reddit can give a class of clients a much smaller budget with no notice, for example 1 request in 60 s for an RSS reader with no login. `RateLimiter` reads the headers of each answer, so it follows a new budget. Only the fallback for a 429 with no header assumes the window of 10 minutes.
- Once a request got 200 at 0.1 s after a 429 in the same window. A plain counter does not explain it. The block then waits for nothing, at most `MAX_RATE_WAIT`.

## Decisions

- Do not add a token bucket or a pacer. The budget is a count for each fixed window, so a spread of the requests gives no more of them. The block at `remaining` 0 already stops the request that gets the 429.
- Do not serialize the requests with a global lock, because parallel requests do not cause a 429.
- Do not add a cache of reads. Only 4 % of the GETs in the log repeated a URL that answered 200 within 10 minutes.
- Do not keep the rate state on disk across a restart. Each answer brings the current state, and other clients change the count anyway.
- Never retry a write after a 429, because a retry can post a comment twice.
- Keep `MAX_RATE_WAIT` well below the timeout of the MCP client. A read of a large thread after the wait takes about 35 s more.

## Analysis of the log

- The log of the server in the log folder of mcpproxy holds each httpx request line, with a backslash before each quote: `HTTP Request: GET <url> \"HTTP/1.1 200 OK\"`. A regex for the status needs `\\?"`.
- To count the requests before a 429, count them in the fixed clock window of the 429, not in a rolling window of 10 minutes. A rolling window shows more than 100 requests, because it spans two windows.
