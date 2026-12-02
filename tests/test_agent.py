import asyncio
import base64
import json
import os
import shutil
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from urllib.parse import parse_qs, urlsplit

import pytest

from evals.snapshot import snapshot_reader
from pr_reviewer.github.mcp import ContextUnavailable, github_snapshot
from pr_reviewer.llm.base import ChatMessage
from pr_reviewer.review.agent import ReviewAgent
from pr_reviewer.review.context import RepositoryContext

MESSAGES = [ChatMessage("system", "Review."), ChatMessage("user", "+ charge(amount_rubles)")]
FINAL = {"role": "assistant", "content": '{"findings": []}'}


def call(name, **args):
    return {"role": "assistant", "function_call": {"name": name, "arguments": args}, "functions_state_id": "test"}


class Script:
    name = "gigachat"
    model = "test"

    def __init__(self, replies):
        self.replies = iter(replies)
        self.calls = []

    async def agent_turn(self, messages, functions, enabled):
        self.calls.append((messages, enabled))
        return next(self.replies)

    async def aclose(self):
        pass


@pytest.mark.parametrize(
    "tools", [[], [call("search_code", query="charge"), call("read_file", path="lib.py")], [call("list_directory")] * 4]
)
async def test_graph(tools):
    context = RepositoryContext(snapshot_reader({"lib.py": "def charge(kopecks): pass"}), [], [])
    model = Script([*tools, FINAL, FINAL])
    review = await ReviewAgent(model, context).review(MESSAGES)
    assert review.findings == []
    assert len(model.calls) == len(tools) + 1 + (0 < len(tools) < 4)
    assert model.calls[-1][1] == (len(tools) == 0)
    if len(tools) == 2:
        history = model.calls[len(tools)][0]
        assert history[-2]["functions_state_id"] == "test"
        assert "1: def charge(kopecks)" in history[-1]["content"]


async def test_partial_filtered_search():
    files = {f"src/{i}.py": "foo" for i in range(40)}
    files.update({".env": "foo", "ignored/secret.py": "foo", "config.py": 'token = "sensitive_value"'})
    seen = []
    read = snapshot_reader(files)

    async def fetch(path):
        seen.append(path)
        return await read(path)

    context = RepositoryContext(fetch, ["ignored/**"], ["src/x.py"])
    assert "partial" in await context.execute("search_code", {"query": "absent"}, 2000)
    for path in [".env", "ignored/secret.py", "../config.py"]:
        assert "foo" not in await context.execute("read_file", {"path": path}, 100)
    output = await asyncio.gather(*(context.execute("read_file", {"path": "config.py"}, 300) for _ in range(2)))
    assert output == ['1: token = "[REDACTED]"'] * 2
    assert seen.count("config.py") == 1
    assert ".env" not in seen and "ignored" not in seen


async def test_context_budget_and_repair():
    ctx = RepositoryContext(snapshot_reader({"long.py": "a" * 25000}), [], [])
    model = Script([call("read_file", path="long.py"), {"role": "assistant", "content": "oops"}, FINAL])
    review = await ReviewAgent(model, ctx).review(MESSAGES)
    assert review.findings == []
    history, enabled = model.calls[1]
    assert not enabled
    assert len(json.loads(history[-1]["content"])["result"]) == 24000
    assert json.loads(history[-1]["content"])["result"].endswith("[partial]")
    assert not model.calls[-1][1]


async def test_mcp_failure_marks_chunk_incomplete():
    async def broken(path):
        raise ContextUnavailable()

    agent = ReviewAgent(Script([call("read_file", path="x")]), RepositoryContext(broken, [], []))
    assert await agent.review(MESSAGES) is None


async def test_official_mcp_reads_head_snapshot(tmp_path):
    command = shutil.which(os.environ.get("GITHUB_MCP_COMMAND", "github-mcp-server"))
    if not command:
        pytest.skip("install github-mcp-server v0.32.0 for the stdio integration")
    sha = "a" * 40
    files = {"contract.py": "unit = 'kopecks'\n"}
    entries = await snapshot_reader(files)("")
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            url = urlsplit(self.path)
            requests.append(url)
            if "/contents" in url.path and parse_qs(url.query).get("ref") == [sha]:
                obj = (
                    entries
                    if url.path.rstrip("/").endswith("contents")
                    else {
                        **entries[0],
                        "encoding": "base64",
                        "content": base64.b64encode(files["contract.py"].encode()).decode(),
                    }
                )
                self.send_response(200)
            else:
                obj = {"message": "Not found"}
                self.send_response(404)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(obj).encode())

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    # v0.32.0 normalizes enterprise hostnames to the default port. Route its
    # fixture-only HTTP traffic through our ephemeral loopback proxy.
    wrapper = tmp_path / "mcp-fixture"
    wrapper.write_text(f'#!/bin/sh\nexport HTTP_PROXY=http://127.0.0.1:{server.server_port}\nexec "{command}" "$@"\n')
    wrapper.chmod(0o700)
    try:
        async with github_snapshot(
            "fork", "repo", sha, token="fixture", command=str(wrapper), host="http://github-fixture.invalid"
        ) as fetch:
            context = RepositoryContext(fetch, [], [])
            assert await context.execute("read_file", {"path": "contract.py"}, 1000) == "1: unit = 'kopecks'"
        assert any("/repos/fork/repo/contents/contract.py" in r.path for r in requests)
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


@pytest.mark.parametrize("tools,stale", [(True, False), (False, False), (True, True)])
async def test_worker_agent_publication(settings, monkeypatch, tools, stale):
    from contextlib import asynccontextmanager
    from unittest.mock import AsyncMock

    import httpx
    import respx

    from pr_reviewer import worker
    from pr_reviewer.github.client import GitHubClient
    from tests.test_flow import API, HEAD, LLM_ANSWER, PR, _mock_github

    opened = {**PR, "head": {"sha": HEAD, "repo": {"owner": {"login": "contributor"}, "name": "fork"}}}
    replies = [call("read_file", path="lib.py")] if tools else []
    model = Script([*replies, *[{"role": "assistant", "content": json.dumps(LLM_ANSWER)}] * 2])
    reads = []

    @asynccontextmanager
    async def snapshot(self, owner, repo, sha, command):
        assert (owner, repo, sha) == ("contributor", "fork", HEAD)
        fetch = snapshot_reader({"lib.py": "contract"})

        async def read(path):
            reads.append(path)
            return await fetch(path)

        yield read

    monkeypatch.setattr(GitHubClient, "snapshot", snapshot)
    monkeypatch.setattr(worker, "create_provider", lambda *_: model)
    with respx.mock(assert_all_called=False) as router:
        post = _mock_github(router)
        post.respond(200, json={"id": 8})
        latest = {**opened, "head": {"sha": "d" * 40}} if stale else opened
        router.get(f"{API}/repos/o/r/pulls/1").mock(
            side_effect=[httpx.Response(200, json=opened), httpx.Response(200, json=latest)]
        )
        async with httpx.AsyncClient() as http:
            ctx = {"settings": settings, "auth": AsyncMock(), "http": http}
            ctx["auth"].installation_token.return_value = "fixture"
            status = await worker.review_pr(
                ctx, owner="o", repo="r", number=1, installation_id=42, head_sha=HEAD, action="opened"
            )
        assert status == ("stale" if stale else "reviewed")
        assert reads == (["", "lib.py"] if tools else [])
        assert post.called != stale
        if not stale:
            body = json.loads(post.calls.last.request.content)
            assert "(agent)" in body["body"] and body["comments"][0]["path"] == "app.py"


async def test_changed_guard_fetches_caller_before_model_can_finish():
    from pr_reviewer.review.diff import prepare_files

    patch = "@@ -8,2 +8,2 @@ def convert(item):\n"
    patch += "-    if not item:\n+    if not item or item.saved:\n         return False"
    files = prepare_files(
        [{"filename": "pkg/media.py", "patch": patch}], ignore=[], max_files=1, max_patch_chars=1000
    ).files
    trace = []
    caller = "for item in existing_items():\n    convert(item)"
    read = snapshot_reader({"pkg/__init__.py": "", "pkg/jobs/repair.py": caller})

    async def fetch(path):
        assert path != "pkg/__init__.py"
        return await read(path)

    ctx = RepositoryContext(fetch, [], [], trace=trace)
    model = Script([FINAL, FINAL])
    review = await ReviewAgent(model, ctx).review(MESSAGES, files)
    assert review.findings == []
    assert len(trace) == 1
    assert trace[0]["tool"] == "search_code"
    assert "1: for item in existing_items()" in trace[0]["result"]
    assert "convert(item)" in model.calls[0][0][-1]["content"]
    assert model.calls[-1][0][-2] == FINAL
