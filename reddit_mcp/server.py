#!/usr/bin/env python3
"""MCP server for Reddit - read and write without API keys.

Copyright (C) 2026 Iris Thomas. Released under the Unlicense.
"""

import asyncio
import json
import logging
from typing import Any

from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import Tool, TextContent, ListToolsResult, CallToolResult

from .reddit import RateLimited, RedditClient

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("reddit-mcp")

# Initialize client
client = RedditClient()


# Annotations tell an MCP client what a tool can change on Reddit.
# They are plain dictionaries, because mcp 1.0 has no ToolAnnotations class.
_READ_ONLY = {"readOnlyHint": True, "openWorldHint": True}
_WRITE = {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": True}
_VOTE = {**_WRITE, "idempotentHint": True}
_DELETE = {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": True, "openWorldHint": True}


async def list_tools() -> list[Tool]:
    """List available Reddit tools."""
    return [
        Tool(
            name="reddit_read",
            annotations=_READ_ONLY,
            description=(
                "Read a Reddit post with its full comment tree. Returns post content, metadata, "
                "threaded comments, and comments_info, which tells if the tree is partial and why."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "url": {
                        "type": "string",
                        "description": "Post URL (e.g., https://reddit.com/r/sub/comments/xxx/title) or post ID"
                    },
                    "depth": {
                        "type": "integer",
                        "description": "How many levels of comment replies to include (default: all)"
                    },
                    "max_comments": {
                        "type": "integer",
                        "description": "Maximum number of comments to return (default: all)"
                    }
                },
                "required": ["url"]
            }
        ),
        Tool(
            name="reddit_thread_search",
            annotations=_READ_ONLY,
            description=(
                "Search the comments of one Reddit thread. Loads the full comment tree once and returns "
                "the matching comments with their id, author, score, depth, an excerpt, and the path of parent ids."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "url": {
                        "type": "string",
                        "description": "Post URL or post ID"
                    },
                    "query": {
                        "type": "string",
                        "description": "Text to find in the comment body (case-insensitive)"
                    },
                    "author": {
                        "type": "string",
                        "description": "Only comments of this author"
                    },
                    "min_score": {
                        "type": "integer",
                        "description": "Only comments with at least this score"
                    },
                    "max_results": {
                        "type": "integer",
                        "description": "Maximum matches to return (default: 25)",
                        "default": 25
                    },
                    "regex": {
                        "type": "boolean",
                        "description": "Treat query as a regular expression (default: false)",
                        "default": False
                    }
                },
                "required": ["url", "query"]
            }
        ),
        Tool(
            name="reddit_listing",
            annotations=_READ_ONLY,
            description="List posts from a subreddit. Returns titles, scores, and permalinks.",
            inputSchema={
                "type": "object",
                "properties": {
                    "subreddit": {
                        "type": "string",
                        "description": "Subreddit name without r/ prefix (e.g., 'LocalLLaMA')"
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Number of posts to return (default: 15)",
                        "default": 15
                    },
                    "skip": {
                        "type": "integer",
                        "description": "Number of posts to skip for pagination (default: 0)",
                        "default": 0
                    },
                    "sort": {
                        "type": "string",
                        "description": "Sort order: hot, new, top, rising (default: hot)",
                        "enum": ["hot", "new", "top", "rising"],
                        "default": "hot"
                    }
                },
                "required": ["subreddit"]
            }
        ),
        Tool(
            name="reddit_search",
            annotations=_READ_ONLY,
            description="Search for posts within a subreddit.",
            inputSchema={
                "type": "object",
                "properties": {
                    "subreddit": {
                        "type": "string",
                        "description": "Subreddit name without r/ prefix"
                    },
                    "query": {
                        "type": "string",
                        "description": "Search query"
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Maximum results (default: 15)",
                        "default": 15
                    },
                    "sort": {
                        "type": "string",
                        "description": "Sort: relevance, hot, top, new, comments",
                        "default": "relevance"
                    },
                    "time_filter": {
                        "type": "string",
                        "description": "Time filter: all, hour, day, week, month, year",
                        "default": "all"
                    }
                },
                "required": ["subreddit", "query"]
            }
        ),
        Tool(
            name="reddit_inbox",
            annotations=_READ_ONLY,
            description="Check Reddit inbox for replies, mentions, and messages. Requires authentication.",
            inputSchema={
                "type": "object",
                "properties": {
                    "limit": {
                        "type": "integer",
                        "description": "Maximum messages to retrieve (default: 25)",
                        "default": 25
                    },
                    "unread_only": {
                        "type": "boolean",
                        "description": "Only return unread messages (default: false)",
                        "default": False
                    }
                }
            }
        ),
        Tool(
            name="reddit_comment",
            annotations=_WRITE,
            description="Post a comment reply. Requires authentication.",
            inputSchema={
                "type": "object",
                "properties": {
                    "thing_id": {
                        "type": "string",
                        "description": "Fullname of thing to reply to (t3_xxx for post, t1_xxx for comment)"
                    },
                    "text": {
                        "type": "string",
                        "description": "Comment text (supports markdown)"
                    },
                    "check_existing": {
                        "type": "boolean",
                        "description": "Check if already replied to avoid duplicates (default: true)",
                        "default": True
                    }
                },
                "required": ["thing_id", "text"]
            }
        ),
        Tool(
            name="reddit_submit",
            annotations=_WRITE,
            description="Submit a new post to a subreddit. Requires authentication.",
            inputSchema={
                "type": "object",
                "properties": {
                    "subreddit": {
                        "type": "string",
                        "description": "Subreddit name without r/ prefix"
                    },
                    "title": {
                        "type": "string",
                        "description": "Post title"
                    },
                    "text": {
                        "type": "string",
                        "description": "Self post body text (for text posts)"
                    },
                    "url": {
                        "type": "string",
                        "description": "Link URL (for link posts, mutually exclusive with text)"
                    },
                    "flair_id": {
                        "type": "string",
                        "description": "Optional post flair template ID (UUID)"
                    },
                    "flair_text": {
                        "type": "string",
                        "description": "Optional post flair text"
                    }
                },
                "required": ["subreddit", "title"]
            }
        ),
        Tool(
            name="reddit_vote",
            annotations=_VOTE,
            description="Vote on a post or comment. Requires authentication.",
            inputSchema={
                "type": "object",
                "properties": {
                    "thing_id": {
                        "type": "string",
                        "description": "Fullname of thing to vote on (t3_xxx or t1_xxx)"
                    },
                    "direction": {
                        "type": "integer",
                        "description": "Vote direction: 1 (upvote), -1 (downvote), 0 (remove vote)",
                        "enum": [-1, 0, 1]
                    }
                },
                "required": ["thing_id", "direction"]
            }
        ),
        Tool(
            name="reddit_delete",
            annotations=_DELETE,
            description="Delete your own post or comment. Requires authentication.",
            inputSchema={
                "type": "object",
                "properties": {
                    "thing_id": {
                        "type": "string",
                        "description": "Fullname of thing to delete (t3_xxx or t1_xxx)"
                    }
                },
                "required": ["thing_id"]
            }
        ),
    ]


async def _dispatch_tool(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """Execute a Reddit tool and return the dictionary result."""
    # A thread read can wait between requests, so it runs in a thread of its own
    if name == "reddit_read":
        return await asyncio.to_thread(
            client.read_post,
            arguments["url"],
            depth=arguments.get("depth"),
            max_comments=arguments.get("max_comments")
        )

    elif name == "reddit_thread_search":
        return await asyncio.to_thread(
            client.thread_search,
            arguments["url"],
            arguments["query"],
            author=arguments.get("author"),
            min_score=arguments.get("min_score"),
            max_results=arguments.get("max_results", 25),
            regex=arguments.get("regex", False)
        )

    elif name == "reddit_listing":
        return client.read_listing(
            arguments["subreddit"],
            limit=arguments.get("limit", 15),
            skip=arguments.get("skip", 0),
            sort=arguments.get("sort", "hot")
        )

    elif name == "reddit_search":
        return client.search(
            arguments["subreddit"],
            arguments["query"],
            limit=arguments.get("limit", 15),
            sort=arguments.get("sort", "relevance"),
            time_filter=arguments.get("time_filter", "all")
        )

    elif name == "reddit_inbox":
        return await client.async_inbox(
            limit=arguments.get("limit", 25),
            unread_only=arguments.get("unread_only", False)
        )

    elif name == "reddit_comment":
        return await client.async_comment(
            arguments["thing_id"],
            arguments["text"],
            check_existing=arguments.get("check_existing", True)
        )

    elif name == "reddit_submit":
        return await client.async_submit(
            arguments["subreddit"],
            arguments["title"],
            text=arguments.get("text"),
            url=arguments.get("url"),
            flair_id=arguments.get("flair_id"),
            flair_text=arguments.get("flair_text")
        )

    elif name == "reddit_vote":
        return await client.async_vote(
            arguments["thing_id"],
            arguments["direction"]
        )

    elif name == "reddit_delete":
        return await client.async_delete(arguments["thing_id"])

    else:
        return {"success": False, "error": f"Unknown tool: {name}"}


class ToolFailed(Exception):
    """A failed tool call. The message is the JSON answer for the client."""


async def call_tool(name: str, arguments: dict[str, Any]) -> list[TextContent]:
    """Execute a Reddit tool. Raise ToolFailed when the tool fails."""
    try:
        result = await _dispatch_tool(name, arguments)
    except RateLimited as e:
        # An expected answer, not a fault: the rate limiter already logged the 429
        result = {"success": False, "error": str(e)}
    except Exception as e:
        logger.exception(f"Error in {name}")
        result = {"success": False, "error": str(e)}
    # Compact JSON: a full comment tree is large, and MCP clients cut long answers
    text = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
    if not result["success"]:
        raise ToolFailed(text)
    return [TextContent(type="text", text=text)]


# Compatibility layer: Support both MCP 1.x and MCP 2.x
if hasattr(Server, "list_tools"):
    # MCP 1.x API: the library answers an exception of call_tool with isError and its message
    server = Server("reddit-mcp")
    server.list_tools()(list_tools)
    server.call_tool()(call_tool)
else:
    # MCP 2.x API
    async def _on_list_tools(context, params) -> ListToolsResult:
        tools = await list_tools()
        return ListToolsResult(tools=tools)

    async def _on_call_tool(context, params) -> CallToolResult:
        try:
            content = await call_tool(params.name, params.arguments or {})
        except ToolFailed as e:
            return CallToolResult(content=[TextContent(type="text", text=str(e))], isError=True)
        return CallToolResult(content=content)

    server = Server("reddit-mcp", on_list_tools=_on_list_tools, on_call_tool=_on_call_tool)


async def _run():
    """Run the MCP server (async)."""
    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, server.create_initialization_options())


def main():
    """Entry point for the MCP server."""
    asyncio.run(_run())


if __name__ == "__main__":
    main()
