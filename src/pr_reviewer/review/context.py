"""Bounded navigation of one immutable repository snapshot."""

import asyncio
import hashlib
import time
from collections import deque
from pathlib import PurePosixPath

from pydantic import BaseModel, ConfigDict, Field

from pr_reviewer.github.mcp import ContextUnavailable
from pr_reviewer.review.paths import matches_any
from pr_reviewer.review.secrets import is_config_file, redact
from pr_reviewer.review.static_checks import SAFE_SECRET_FILES, SECRET_FILES


class Directory(BaseModel):
    """List visible files and directories at path (empty for root)."""

    model_config = ConfigDict(extra="forbid", strict=True)
    path: str = Field(default="", max_length=4096)


class Read(Directory):
    """Read numbered lines of a UTF-8 file at the reviewed commit."""

    path: str = Field(min_length=1, max_length=4096)
    start_line: int = Field(default=1, ge=1)
    end_line: int = Field(default=200, ge=1)


class Search(Directory):
    """Search for literal text in path. Partial results may omit matches."""

    context_lines: int = Field(default=0, ge=0, le=24, description="Lines around each match")
    query: str = Field(min_length=1, max_length=512)


TOOLS = {"read_file": Read, "list_directory": Directory, "search_code": Search}


def function_specs():
    return [
        {"name": name, "description": model.__doc__, "parameters": model.model_json_schema()}
        for name, model in TOOLS.items()
    ]


class RepositoryContext:
    def __init__(self, fetch, ignore, changed, *, trace=None):
        self.fetch = fetch
        self.ignore = ignore
        self.preferred = {str(parent) for path in changed for parent in PurePosixPath(path).parents}
        self.cache = {}
        self.partial_directories = set()
        self.lock = asyncio.Lock()
        self.trace = trace

    def allowed(self, path):
        return not (
            matches_any(path, self.ignore)
            or matches_any(path + "/", self.ignore)
            or (matches_any(path, SECRET_FILES) and not matches_any(path, SAFE_SECRET_FILES))
        )

    async def entry(self, path):
        if path in self.cache:
            return self.cache[path]
        meta = None
        if path:
            parent, _, name = path.rpartition("/")
            listing = await self.entry(parent)
            if not isinstance(listing, dict) or name not in listing:
                return None
            meta = listing[name]
            # The MCP server omits the resource text for empty files. The pinned
            # directory listing already identifies the empty Git blob unambiguously.
            if meta["type"] == "file" and meta.get("sha") == "e69de29bb2d1d6434b8b29ae775ad8c2e48c5391":
                return ""
            if meta.get("size", 0) >= 1_048_576 and meta["type"] == "file":
                return None
        async with self.lock:
            if path in self.cache:
                return self.cache[path]
            raw = await self.fetch(path)
            if meta is None or meta["type"] == "dir":
                if not isinstance(raw, list):
                    raise ContextUnavailable()
                if len(raw) >= 1000:  # GitHub Contents API directory limit
                    self.partial_directories.add(path)
                value = {
                    e["name"]: e
                    for e in raw
                    if e.get("type") in {"file", "dir"}
                    and e.get("name")
                    and "/" not in e["name"]
                    and e["name"] not in {".", ".."}
                    and e.get("path") == (path + "/" if path else "") + e["name"]
                    and self.allowed(e["path"])
                }
            elif isinstance(raw, str):
                # Contents API can follow symlinks. Accept only the blob listed in the pinned parent.
                data = raw.encode()
                blob = hashlib.sha1(f"blob {len(data)}\0".encode() + data, usedforsecurity=False).hexdigest()
                value = redact(raw, config_file=is_config_file(path)) if blob == meta["sha"] else None
            else:
                value = None
            self.cache[path] = value
            return value

    async def execute(self, name: str, arguments: dict, budget: int) -> str:
        started = time.monotonic()
        if name not in TOOLS:
            return "Unknown tool"
        try:
            args = TOOLS[name].model_validate(arguments)
        except ValueError:
            return "Invalid tool arguments"
        path = args.path
        if path.count("/") > 100:
            return "Path too deep"
        if path and (any(p in {"", ".", ".."} for p in path.split("/")) or "\\" in path):
            return "Invalid repository path"
        value = await self.entry(path)
        if isinstance(args, Search):
            output = await self.search(path, args.query, args.context_lines)
        elif isinstance(args, Read) and isinstance(value, str):
            last_line = args.end_line if "end_line" in args.model_fields_set else args.start_line + 199
            if last_line < args.start_line:
                return "Invalid line range"
            lines = value.splitlines()
            output = "\n".join(f"{i}: {lines[i - 1]}" for i in range(args.start_line, min(last_line, len(lines)) + 1))
        elif name == "list_directory" and isinstance(value, dict):
            output = "\n".join(e["path"] + ("/" if e["type"] == "dir" else "") for e in value.values())
            if path in self.partial_directories:
                output += "\n[partial directory]"
        else:
            output = "Path unavailable or unsupported"
        if len(output) > budget:
            marker = "\n[partial]"
            output = (output[: max(0, budget - len(marker))] + marker)[:budget]
        if self.trace is not None:
            self.trace.append(
                {
                    "tool": name,
                    "arguments": arguments,
                    "result": output,
                    "chars": len(output),
                    "seconds": round(time.monotonic() - started, 3),
                }
            )
        return output

    async def search(self, path, query, context_lines=0):
        pending = deque([path])
        hits = []
        files = directories = 0
        partial = False
        while pending and files < 30 and directories < 30 and len(hits) < 10:
            current = pending.popleft()
            value = await self.entry(current)
            if isinstance(value, dict):
                directories += 1
                partial |= current in self.partial_directories
                paths = sorted((e["path"] for e in value.values()), key=lambda p: (p not in self.preferred, p))
                pending.extendleft(reversed(paths))
                continue
            files += 1
            if value is None:
                partial = True
                continue
            lines = value.splitlines()
            for i, line in enumerate(lines, 1):
                if query in line:
                    start = max(1, i - context_lines)
                    end = min(len(lines), i + context_lines)
                    excerpt = [
                        f"{current}:{n}: {lines[n - 1][:400]}" if n == i else f"  {n}: {lines[n - 1][:400]}"
                        for n in range(start, end + 1)
                    ]
                    if context_lines:
                        excerpt.insert(0, f"[{current}]")
                    hits.append("\n".join(excerpt))
                    if len(hits) == 10:
                        partial = True
                        break
        if partial or pending:
            hits.append("[partial search]")
        return "\n".join(hits) or "No matches in searched files"
