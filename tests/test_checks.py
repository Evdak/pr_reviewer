"""Check Run, блокировка merge, ручной запуск и Changes requested."""

from __future__ import annotations

import json

import httpx
import respx

from pr_reviewer.jobs import ReviewJob, parse_event
from pr_reviewer.review.gate import evaluate_gate, parse_fail_on
from pr_reviewer.review.schema import FileIssue, Finding, Severity

from .conftest import FakeProvider
from .test_flow import API, BASE, HEAD, LLM_ANSWER, PR, PR_FILES, graphql_threads, mock_checks

BOT = "reviewer[bot]"


def _thread(severity="major", rule="no-print", resolved=False, outdated=False, author="reviewer", line=3):
    marker = f"<!-- pr-reviewer:finding severity={severity} rule={rule} -->"
    return {
        "isResolved": resolved, "isOutdated": outdated, "path": "app.py", "line": line,
        "comments": {"nodes": [{"author": {"login": author}, "body": f"text\n\n{marker}", "url": "https://x/1"}]},
    }


# ---------- разбор событий ----------

def _base_payload(**extra):
    return {"installation": {"id": 42}, "repository": {"name": "r", "owner": {"login": "o"}}, **extra}


def _comment(body="/review", association="COLLABORATOR", login="lead", pr_author="dev"):
    return _base_payload(
        action="created",
        issue={"number": 1, "state": "open", "pull_request": {}, "user": {"login": pr_author}},
        comment={"id": 555, "body": body, "author_association": association, "user": {"login": login}},
    )


def test_review_command(settings):
    job, _ = parse_event("issue_comment", _comment(), settings)
    assert (job.mode, job.number, job.head_sha, job.comment_id) == ("full", 1, "", 555)
    assert job.job_id == "full:o/r#1@head:555"

    assert parse_event("issue_comment", _comment(body="/review please"), settings)[0] is not None
    assert parse_event("issue_comment", _comment(body="looks good"), settings)[0] is None
    # посторонний не может запускать (тратить деньги на модель), автор PR — может
    assert parse_event("issue_comment", _comment(association="NONE", login="stranger"), settings)[0] is None
    assert parse_event("issue_comment", _comment(association="NONE", login="dev"), settings)[0] is not None


def test_check_run_events(settings):
    run = {"id": 9, "head_sha": HEAD, "app": {"id": 1}, "pull_requests": [{"number": 1}]}
    job, _ = parse_event("check_run", _base_payload(action="rerequested", check_run=run), settings, "d-1")
    assert (job.mode, job.number, job.head_sha, job.nonce) == ("full", 1, HEAD, "d-1")

    payload = _base_payload(action="requested_action", check_run=run,
                            requested_action={"identifier": "full_review"})
    assert parse_event("check_run", payload, settings, "d-2")[0].mode == "full"

    foreign = {**run, "app": {"id": 999}}
    assert parse_event("check_run", _base_payload(action="rerequested", check_run=foreign), settings)[0] is None
    assert parse_event("check_run", _base_payload(action="created", check_run=run), settings)[0] is None


def test_thread_events(settings):
    payload = _base_payload(action="resolved", pull_request={"number": 1, "head": {"sha": HEAD}})
    job, _ = parse_event("pull_request_review_thread", payload, settings, "d-3")
    assert job.mode == "gate"
    assert parse_event("pull_request_review_thread", {**payload, "action": "created"}, settings)[0] is None


# ---------- правило блокировки ----------

def test_gate_thresholds():
    from pr_reviewer.review.gate import OpenThread

    threads = [OpenThread("a.py", 3, Severity.major, "r"), OpenThread("b.py", 1, Severity.minor, None)]
    issues = [FileIssue(".env", Severity.critical, "secret-file", "x")]
    new = [Finding(path="c.py", line=2, severity="critical", message="m")]

    assert len(evaluate_gate(Severity.critical, threads=threads, file_issues=issues, new_findings=new).blocking) == 2
    assert len(evaluate_gate(Severity.major, threads=threads, file_issues=issues).blocking) == 2
    assert len(evaluate_gate(Severity.minor, threads=threads, file_issues=[]).blocking) == 2
    gate = evaluate_gate(None, threads=threads, file_issues=issues, new_findings=new)
    assert gate.passed and gate.fail_on is None
    assert parse_fail_on("none") is None and parse_fail_on("Major") is Severity.major


# ---------- сквозные сценарии ----------

async def _run(settings, provider, job: ReviewJob):
    from pr_reviewer.github.client import GitHubClient
    from pr_reviewer.service import run_review

    async with httpx.AsyncClient() as http:
        return await run_review(
            job, gh=GitHubClient(http, "token"), settings=settings, bot_login=BOT,
            provider_factory=lambda p, m: provider,
        )


def _job(**kw) -> ReviewJob:
    data = {"installation_id": 42, "owner": "o", "repo": "r", "number": 1, "head_sha": HEAD, "action": "opened"}
    return ReviewJob(**{**data, **kw})


def _mock_pr(router, *, config="rules: []\n", reviews=None, files=None):
    router.get(f"{API}/repos/o/r/pulls/1").respond(json=PR)
    router.get(f"{API}/repos/o/r/contents/.pr-reviewer.yml", params={"ref": BASE}).respond(text=config)
    router.get(f"{API}/repos/o/r/pulls/1/reviews").respond(json=reviews or [])
    router.get(f"{API}/repos/o/r/pulls/1/files").respond(json=files if files is not None else PR_FILES)
    post = router.post(f"{API}/repos/o/r/pulls/1/reviews")
    post.respond(json={"id": 100, "html_url": "https://github.com/o/r/pull/1#pullrequestreview-100"})
    return post


def _payload(route) -> dict:
    return json.loads(route.calls.last.request.content)


@respx.mock
async def test_check_run_lifecycle_success(settings):
    post = _mock_pr(respx.mock)
    create, update = mock_checks(respx.mock)
    answer = {"summary": "", "findings": [{"path": "app.py", "line": 3, "severity": "major", "message": "m"}]}

    assert await _run(settings, FakeProvider([answer]), _job()) == "reviewed"
    started = _payload(create)
    assert started["status"] == "in_progress" and started["head_sha"] == HEAD and started["name"] == "AI Review"
    done = _payload(update)
    # по умолчанию блокируют только critical — major не роняет проверку
    assert done["conclusion"] == "success" and done["actions"][0]["identifier"] == "full_review"
    assert "pullrequestreview-100" in done["output"]["summary"]
    # в комментарии есть скрытая метка важности — по ней потом считается блокировка
    assert "<!-- pr-reviewer:finding severity=major rule=- -->" in _payload(post)["comments"][0]["body"]
    assert _payload(post)["event"] == "COMMENT"
    assert "блокирует merge" not in _payload(post)["comments"][0]["body"]  # major ниже порога critical


def _graphql_calls(route) -> list[dict]:
    return [json.loads(c.request.content) for c in route.calls]


def _stale(tid: str, *, can_resolve=False, can_minimize=True, minimized=False, **kw) -> dict:
    node = {**_thread(outdated=True, **kw), "id": tid, "viewerCanResolve": can_resolve}
    first = node["comments"]["nodes"][0]
    node["comments"]["nodes"][0] = {
        **first, "id": f"C_{tid}", "viewerCanMinimize": can_minimize, "isMinimized": minimized,
    }
    return node


def _mutations(name: str) -> list[dict]:
    return [c["variables"] for c in _graphql_calls(respx.mock["graphql"]) if name in c["query"]]


@respx.mock
async def test_outdated_bot_threads_are_cleaned_up(settings):
    _mock_pr(respx.mock)
    mock_checks(respx.mock, threads=[
        _stale("T_resolve", can_resolve=True),  # есть право Contents: write — закрываем
        _stale("T_minimize"),  # права нет — сворачиваем комментарий как устаревший
        _stale("T_hidden", minimized=True),  # уже свёрнут
        _stale("T_human", author="human"),  # чужое не трогаем
        _stale("T_done", resolved=True),  # уже закрыто
        {**_thread(line=9), "id": "T_open", "viewerCanResolve": True},  # актуальное — оставляем
    ])
    assert await _run(settings, FakeProvider([{"summary": "", "findings": []}]), _job()) == "reviewed"
    assert _mutations("resolveReviewThread") == [{"id": "T_resolve"}]
    assert _mutations("minimizeComment") == [{"id": "C_T_minimize"}]


@respx.mock
async def test_resolve_outdated_can_be_disabled(settings):
    _mock_pr(respx.mock, config="resolve_outdated: false\n")
    mock_checks(respx.mock, threads=[_stale("T_old", can_resolve=True), _stale("T_min")])
    assert await _run(settings, FakeProvider([{"summary": "", "findings": []}]), _job()) == "reviewed"
    assert not _mutations("resolveReviewThread") and not _mutations("minimizeComment")


@respx.mock
async def test_blocking_with_request_changes(settings):
    config = "fail_on: major\nrequest_changes: true\n"
    post = _mock_pr(respx.mock, config=config)
    _, update = mock_checks(respx.mock)

    assert await _run(settings, FakeProvider([LLM_ANSWER]), _job()) == "reviewed"
    review = _payload(post)
    assert review["event"] == "REQUEST_CHANGES"
    assert "Merge заблокирован" in review["body"]
    # блокирующее замечание видно прямо в коде
    comment = review["comments"][0]["body"]
    assert "⛔ **блокирует merge**" in comment and "отметят Resolved" in comment
    done = _payload(update)
    assert done["conclusion"] == "failure" and done["output"]["title"] == "Блокирующих замечаний: 1"


@respx.mock
async def test_secret_file_blocks_by_default(settings):
    files = [*PR_FILES, {"filename": ".env", "status": "added", "patch": "@@ -0,0 +1 @@\n+DEBUG=1"}]
    _mock_pr(respx.mock, files=files)
    _, update = mock_checks(respx.mock)
    assert await _run(settings, FakeProvider([{"summary": "", "findings": []}]), _job()) == "reviewed"
    done = _payload(update)
    assert done["conclusion"] == "failure" and "`.env` `secret-file`" in done["output"]["summary"]


@respx.mock
async def test_manual_full_review_command(settings):
    # бот уже ревьюил этот коммит — автоматически повторять не стал бы, а по /review повторяет
    reviews = [{"id": 5, "user": {"login": BOT}, "state": "COMMENTED", "body": f"<!-- pr-reviewer:sha={HEAD} -->"}]
    post = _mock_pr(respx.mock, reviews=reviews)
    mock_checks(respx.mock, threads=[_thread(rule="no-print", line=3)])
    reaction = respx.mock.post(f"{API}/repos/o/r/issues/comments/555/reactions").respond(201, json={})

    job = _job(head_sha="", action="command", mode="full", comment_id=555, nonce="555")
    assert await _run(settings, FakeProvider([LLM_ANSWER]), job) == "reviewed"
    assert _payload(reaction) == {"content": "eyes"}
    # замечание no-print на строке 3 уже висит открытым обсуждением — повторно не публикуем
    body = _payload(post)
    assert "comments" not in body
    assert "Новых замечаний нет. Ещё открыты замечания из прошлых ревью: 1" in body["body"]
    assert "Замечаний не найдено" not in body["body"]


@respx.mock
async def test_check_run_without_pr_number(settings):
    _mock_pr(respx.mock)
    mock_checks(respx.mock)
    respx.mock.get(f"{API}/repos/o/r/commits/{HEAD}/pulls").respond(json=[{"number": 1, "state": "open"}])
    job = _job(number=0, action="check_run.rerequested", mode="full", nonce="d")
    assert await _run(settings, FakeProvider([{"summary": "", "findings": []}]), job) == "reviewed"


@respx.mock
async def test_gate_reevaluation_dismisses_changes_requested(settings):
    reviews = [{"id": 5, "user": {"login": BOT}, "state": "CHANGES_REQUESTED", "body": "x"}]
    _mock_pr(respx.mock, config="fail_on: major\n", reviews=reviews)
    completed = [{"id": 77, "status": "completed"}]
    # единственное блокирующее обсуждение отмечено Resolved
    _, update = mock_checks(respx.mock, threads=[_thread(resolved=True)], runs=completed)
    dismiss = respx.mock.put(f"{API}/repos/o/r/pulls/1/reviews/5/dismissals").respond(json={})

    provider = FakeProvider([])
    assert await _run(settings, provider, _job(mode="gate", action="thread.resolved", nonce="d")) == "gate:passed"
    assert provider.calls == []  # модель не вызывается
    assert _payload(update)["conclusion"] == "success"
    assert _payload(dismiss)["event"] == "DISMISS"


@respx.mock
async def test_gate_counts_only_open_bot_threads(settings):
    _mock_pr(respx.mock, config="fail_on: minor\n")
    threads = [
        _thread(severity="major"),  # блокирует
        _thread(severity="critical", outdated=True),  # код исправлен
        _thread(severity="critical", author="human"),  # не бот
        _thread(severity="info"),  # ниже порога
    ]
    _, update = mock_checks(respx.mock, threads=threads, runs=[{"id": 77, "status": "completed"}])
    assert await _run(settings, FakeProvider([]), _job(mode="gate", nonce="d")) == "gate:failed"
    assert _payload(update)["output"]["title"] == "Блокирующих замечаний: 1"


@respx.mock
async def test_gate_skips_while_review_running(settings):
    _mock_pr(respx.mock)
    _, update = mock_checks(respx.mock, runs=[{"id": 77, "status": "in_progress"}])
    assert await _run(settings, FakeProvider([]), _job(mode="gate", nonce="d")) == "gate:review-running"
    assert not update.called


@respx.mock
async def test_review_works_without_checks_permission(settings):
    post = _mock_pr(respx.mock)
    respx.mock.post(f"{API}/graphql").respond(json=graphql_threads())
    respx.mock.post(f"{API}/repos/o/r/check-runs").respond(403, json={"message": "Resource not accessible"})
    assert await _run(settings, FakeProvider([LLM_ANSWER]), _job()) == "reviewed"
    assert post.called


@respx.mock
async def test_llm_failure_marks_check_neutral(settings):
    from pr_reviewer.llm.base import LLMError

    class Broken(FakeProvider):
        async def complete(self, messages):
            raise LLMError("gigachat: 401 Unauthorized")

    _mock_pr(respx.mock)
    _, update = mock_checks(respx.mock)
    try:
        await _run(settings, Broken([]), _job())
    except LLMError:
        pass
    done = _payload(update)
    assert done["conclusion"] == "neutral" and "401 Unauthorized" in done["output"]["summary"]


@respx.mock
async def test_incomplete_review_stays_incomplete_until_successful_retry(settings):
    post = _mock_pr(respx.mock)
    _, update = mock_checks(respx.mock)
    assert await _run(settings, FakeProvider([{}, {}]), _job()) == "incomplete"
    assert _payload(update)["conclusion"] == "action_required"
    assert "app.py" in _payload(post)["body"]

    review = {"user": {"login": BOT}, "body": _payload(post)["body"]}
    _mock_pr(respx.mock, reviews=[review])
    assert await _run(settings, FakeProvider([]), _job(mode="gate")) == "gate:incomplete"
    assert await _run(settings, FakeProvider([{"findings": []}]), _job()) == "reviewed"
    assert _payload(update)["conclusion"] == "success"
