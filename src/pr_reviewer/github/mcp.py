"""One lazy stdio session per review, shared by concurrent graph runs."""

import asyncio
import json
from contextlib import asynccontextmanager
from datetime import timedelta

from mcp import ClientSession, StdioServerParameters, stdio_client


class ContextUnavailable(Exception):
    """The requested snapshot could not be read reliably."""


@asynccontextmanager
async def github_snapshot(owner, repo, sha, *, token, command, host=None):
    requested = asyncio.Event()
    finished = asyncio.Event()
    ready = asyncio.get_running_loop().create_future()

    async def serve():
        await requested.wait()
        env = {"GITHUB_PERSONAL_ACCESS_TOKEN": token}
        if host:
            env["GITHUB_HOST"] = host
        params = StdioServerParameters(
            command=command, args=["stdio", "--read-only", "--tools", "get_file_contents"], env=env
        )
        try:
            async with (
                stdio_client(params) as streams,
                ClientSession(*streams, read_timeout_seconds=timedelta(seconds=30)) as session,
            ):
                async with asyncio.timeout(30):
                    await session.initialize()
                ready.set_result(session)
                await finished.wait()
        except Exception:
            if not ready.done():
                ready.set_result(None)

    task = asyncio.create_task(serve())

    async def fetch(path):
        requested.set()
        try:
            session = await asyncio.wait_for(asyncio.shield(ready), 35)
            if session is None:
                raise ContextUnavailable()
            res = await session.call_tool(
                "get_file_contents", {"owner": owner, "repo": repo, "sha": sha, "path": path or "/"}
            )
            if res.isError:
                raise ContextUnavailable()
            for item in res.content:
                if item.type == "resource":
                    return getattr(item.resource, "text", None)
                if item.type == "resource_link":
                    return None
            entries = json.loads(res.content[0].text)
            if not isinstance(entries, list):
                raise ContextUnavailable()
            return entries
        except Exception as exc:
            raise ContextUnavailable("GitHub MCP unavailable") from exc

    try:
        yield fetch
    finally:
        if requested.is_set():
            finished.set()
            await task
        else:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
