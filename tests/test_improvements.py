"""Тесты улучшений: группировка, suggestion, summary, статические проверки, ignore, require_repo_config."""

from __future__ import annotations

import json

import httpx
import respx

from pr_reviewer.review.diff import FileDiff, prepare_files
from pr_reviewer.review.engine import ReviewEngine, _prepare_suggestion, looks_like_code
from pr_reviewer.review.paths import matches_any
from pr_reviewer.review.prompts import build_messages
from pr_reviewer.review.publisher import render_comment, render_summary, review_comment_payload
from pr_reviewer.review.repo_config import DEFAULT_IGNORE, RepoConfig
from pr_reviewer.review.schema import FileIssue, Finding, ReviewResult, Severity
from pr_reviewer.review.secrets import find_secrets, redact
from pr_reviewer.review.static_checks import run_static_checks

from .conftest import SAMPLE_PATCH, FakeProvider
from .test_flow import API, BASE, HEAD, PR, _run, mock_checks

INDENTED_PATCH = """@@ -1,4 +1,5 @@
 def f(x):
     try:
-        return 1 / x
+        print("debug")
+        return 1 / x
     except:"""


def _file(patch: str = INDENTED_PATCH, path: str = "app.py"):
    return prepare_files(
        [{"filename": path, "status": "modified", "patch": patch}],
        ignore=[], max_files=10, max_patch_chars=10_000,
    ).files[0]


def _finding(**kw) -> Finding:
    data = {"path": "app.py", "line": 3, "severity": "major", "message": "m", **kw}
    return Finding.model_validate(data)


# ---------- 1. группировка ----------

async def test_same_rule_is_grouped_into_one_comment():
    findings = [
        {"path": "app.py", "line": ln, "severity": sev, "rule_id": "no-print", "message": f"print {ln}"}
        for ln, sev in ((4, "minor"), (2, "major"), (3, "minor"))
    ] + [{"path": "app.py", "line": 3, "severity": "minor", "message": "без правила"}]
    engine = ReviewEngine(FakeProvider([{"findings": findings}]))
    prepared = prepare_files(
        [{"filename": "app.py", "status": "modified", "patch": SAMPLE_PATCH + "\n+y = 2\n+z = 3"}],
        ignore=[], max_files=10, max_patch_chars=10_000,
    )
    result = await engine.review(
        title="t", description=None, prepared=prepared, config=RepoConfig(), language="ru",
        incremental=False, max_comments=20,
    )
    grouped = [f for f in result.inline if f.rule_id == "no-print"]
    assert len(grouped) == 1
    assert grouped[0].line == 2 and grouped[0].also_lines == [3, 4]  # основное — самое серьёзное
    assert len(result.inline) == 2
    assert "Также в строках: 3, 4." in render_comment(grouped[0], "ru")


# ---------- 2. suggestion ----------

def test_looks_like_code():
    assert looks_like_code('logger.info("x")')
    assert looks_like_code("return 0")
    assert not looks_like_code("Удалить старую версию функции, оставить только одну актуальную реализацию.")
    assert not looks_like_code("Remove the duplicate function.")


def test_prose_suggestion_moves_to_message():
    f = _prepare_suggestion(_finding(suggestion="Удалить дублирующую функцию."), _file())
    assert f.suggestion is None and not f.apply_suggestion
    assert f.message.endswith("Удалить дублирующую функцию.")


def test_suggestion_is_reindented_and_applicable():
    f = _prepare_suggestion(_finding(line=3, suggestion='logger.debug("debug")'), _file())
    assert f.apply_suggestion and f.suggestion == '        logger.debug("debug")'
    body = render_comment(f, "ru")
    assert "```suggestion\n        logger.debug(\"debug\")\n```" in body


def test_fenced_multiline_suggestion_uses_range():
    code = "```python\n        logger.debug('x')\n        return 1 / x\n```"
    f = _prepare_suggestion(_finding(line=3, end_line=4, suggestion=code), _file())
    assert f.apply_suggestion and f.end_line == 4 and "```" not in f.suggestion
    payload = review_comment_payload(f, "ru")
    assert payload["start_line"] == 3 and payload["line"] == 4 and payload["start_side"] == "RIGHT"


def test_non_applicable_suggestions():
    # диапазон выходит за пределы diff
    f = _prepare_suggestion(_finding(line=3, end_line=40, suggestion="x = 1"), _file())
    assert not f.apply_suggestion and f.end_line is None
    assert "Предлагаемый вариант:" in render_comment(f, "ru")
    # реальный случай GigaChat: одну строку "except Exception:" заменяет тремя, без end_line
    code = 'except Exception as e:\n    logger.error("x: %s", e)\n    raise'
    f = _prepare_suggestion(_finding(line=3, suggestion=code), _file())
    assert not f.apply_suggestion and f.suggestion == code
    # заглушка "..." — это не готовая замена
    f = _prepare_suggestion(_finding(suggestion="import logging\n...\nlogger.info(x)"), _file())
    assert not f.apply_suggestion
    assert "line" in review_comment_payload(f, "ru") and "start_line" not in review_comment_payload(f, "ru")


# ---------- 3. summary ----------

def test_prompt_contains_severity_threshold():
    system, _ = build_messages(
        title="t", description=None, files=[_file()], config=RepoConfig(min_severity=Severity.major),
        language="ru", incremental=False,
    )
    assert 'severity "major" or higher' in system.content
    assert "must mention only problems that are listed" in system.content


def test_summary_is_built_from_findings():
    f = _finding(rule_id="no-print").model_copy(update={"also_lines": [5, 9]})
    result = ReviewResult(inline=[f, _finding(line=4)], summaries=["Есть print."])
    body = render_summary(result, language="ru", head_sha=HEAD, model_label="m")
    assert "Есть print." in body
    assert "🟠 4" in body and "комментариев в коде: 2" in body  # 3 вхождения no-print + 1
    assert "**Сработавшие правила:** `no-print` ×3 · без правила ×1" in body

    # все замечания отсечены порогом — текст модели не показываем, чтобы не было противоречия
    empty = ReviewResult(summaries=["Найдены проблемы с валидацией."])
    body = render_summary(empty, language="ru", head_sha=HEAD, model_label="m")
    assert "валидацией" not in body and "Замечаний не найдено" in body


# ---------- 4. статические проверки ----------

def test_find_and_redact_secrets():
    line = 'TOKEN = "ghp_' + "a" * 36 + '"; password = "Sup3rS3cret!"'
    kinds = {m.kind for m in find_secrets(line)}
    assert kinds == {"GitHub token", "password/secret"}
    redacted = redact(line)
    assert "ghp_" not in redacted and "Sup3rS3cret" not in redacted and redacted.count("[REDACTED]") == 2
    # заглушки и чтение из окружения — не секреты
    assert find_secrets('password = "changeme123"') == []
    assert find_secrets('api_key = "${API_KEY}"') == []
    assert find_secrets("SECRET_KEY = os.getenv('SECRET_KEY')") == []
    assert find_secrets("SECRET_KEY = 'django-insecure-abc123xyz'")


def test_secret_regressions_from_real_prs():
    # Django-ключи содержат $, { и т.п. — это не заглушка
    assert find_secrets("SECRET_KEY = 'django-insecure-k$9{a!x7^h=0p+q)w2@z'")
    # префикс через подчёркивание: client_secret, DB_PASSWORD
    assert find_secrets('  "client_secret": "GOCSPX-abcdefghijklmnop12345",')
    assert find_secrets("DB_PASSWORD = 'hunter2hunter2'")
    # значение без кавычек — только в конфигах
    line = "      - POSTGRES_PASSWORD=s3cr3tPassw0rd"
    assert find_secrets(line, config_file=True) and not find_secrets(line)
    assert redact(line, config_file=True).endswith("POSTGRES_PASSWORD=[REDACTED]")
    # чтение из окружения и подстановки — не секреты
    assert not find_secrets("      - POSTGRES_PASSWORD=${POSTGRES_PASSWORD}", config_file=True)
    assert not find_secrets("password: {{ vault_password }}", config_file=True)
    assert not find_secrets('TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")')
    assert not find_secrets("token = request.headers['Authorization']", config_file=True)


def test_static_checks():
    secret_patch = '@@ -0,0 +1,2 @@\n+DEBUG=1\n+API_KEY="sk-proj-' + "x" * 30 + '"'
    files = [
        {"filename": ".env", "status": "added", "patch": secret_patch},
        {"filename": ".env.example", "status": "added", "patch": "@@ -0,0 +1 @@\n+API_KEY=your-key"},
        {"filename": "order/services/credentials.json", "status": "added", "patch": "@@ -0,0 +1 @@\n+{}"},
        {"filename": "__pycache__/a.cpython-310.pyc", "status": "added"},
        {"filename": "pkg/__pycache__/b.cpython-310.pyc", "status": "added"},
        {"filename": ".DS_Store", "status": "added"},
        {"filename": "gone.env", "status": "removed"},
    ]
    issues, findings = run_static_checks(files, "ru")
    by_rule = {}
    for i in issues:
        by_rule.setdefault(i.rule_id, set()).add(i.path)
    assert by_rule["secret-file"] == {".env", "order/services/credentials.json"}
    assert by_rule["junk-file"] == {
        "__pycache__/a.cpython-310.pyc", "pkg/__pycache__/b.cpython-310.pyc", ".DS_Store",
    }
    (secret,) = findings
    assert (secret.path, secret.line, secret.severity) == (".env", 2, Severity.critical)
    assert "sk-proj" not in secret.message  # сам секрет в комментарий не попадает


def test_file_issues_rendering():
    issues = [FileIssue(f"__pycache__/{i}.pyc", Severity.minor, "junk-file", "мусор") for i in range(12)]
    issues.append(FileIssue(".env", Severity.critical, "secret-file", "секреты"))
    body = render_summary(ReviewResult(file_issues=issues), language="ru", head_sha=HEAD, model_label="m")
    section = body.split("### ⚠️ Проблемы с файлами")[1]
    assert section.index("secret-file") < section.index("junk-file")  # критичное первым
    assert "и ещё 2" in section and "Замечаний не найдено" not in body


# ---------- 5. ignore ----------

def test_default_ignore_covers_junk():
    for path in ("Pipfile.lock", "poetry.lock", "a/b/__pycache__/x.pyc", ".DS_Store",
                 "web/node_modules/x/index.js", "pkg.egg-info/PKG-INFO"):
        assert matches_any(path, DEFAULT_IGNORE), path
    assert not matches_any("src/app.py", DEFAULT_IGNORE)


async def test_ignored_count_in_footer():
    body = render_summary(ReviewResult(ignored_count=3), language="ru", head_sha=HEAD, model_label="m")
    assert "исключено правилами ignore: 3" in body


# ---------- сквозные сценарии ----------

def _mock_minimal(router, *, files, config_text: str | None = "rules: []"):
    router.get(f"{API}/repos/o/r/pulls/1").respond(json=PR)
    cfg = router.get(f"{API}/repos/o/r/contents/.pr-reviewer.yml", params={"ref": BASE})
    if config_text is not None:
        cfg.respond(text=config_text)
    else:
        cfg.respond(404, json={"message": "Not Found"})
    router.get(f"{API}/repos/o/r/contents/.pr-reviewer.yaml", params={"ref": BASE}).respond(
        404, json={"message": "Not Found"}
    )
    router.get(f"{API}/repos/o/r/pulls/1/reviews").respond(json=[])
    router.get(f"{API}/repos/o/r/pulls/1/files").respond(json=files)
    mock_checks(router)
    return router.post(f"{API}/repos/o/r/pulls/1/reviews")


@respx.mock
async def test_require_repo_config(settings):
    post = _mock_minimal(respx.mock, files=[], config_text=None)
    strict = settings.model_copy(update={"require_repo_config": True})
    assert await _run(strict, FakeProvider([])) == "skipped:no-config"
    assert not post.called


@respx.mock
async def test_secrets_are_flagged_and_not_sent_to_model(settings):
    token = "ghp_" + "b" * 36
    patch = f'@@ -0,0 +1,2 @@\n+import os\n+GITHUB_TOKEN = "{token}"'
    files = [
        {"filename": "settings.py", "status": "added", "patch": patch},
        {"filename": ".env", "status": "added", "patch": "@@ -0,0 +1 @@\n+DEBUG=1"},
    ]
    post = _mock_minimal(respx.mock, files=files)
    post.respond(json={"id": 1})
    provider = FakeProvider([{"summary": "", "findings": []}, {"summary": "", "findings": []}])

    assert await _run(settings, provider) == "reviewed"
    sent_to_model = "\n".join(m.content for call in provider.calls for m in call)
    assert token not in sent_to_model and "[REDACTED]" in sent_to_model

    review = json.loads(post.calls.last.request.content)
    (comment,) = review["comments"]
    assert comment["path"] == "settings.py" and comment["line"] == 2 and "hardcoded-secret" in comment["body"]
    assert token not in json.dumps(review)
    assert "`secret-file` — `.env`" in review["body"]


def test_filediff_keeps_line_text():
    f: FileDiff = _file()
    assert f.line_text[3] == '        print("debug")'


async def test_static_only_review_without_model(settings):
    # только .env без кода: модель не вызывается, но ревью с проблемой файла публикуется
    with respx.mock:
        files = [{"filename": ".env", "status": "added", "patch": "@@ -0,0 +1 @@\n+DEBUG=1"}]
        post = _mock_minimal(respx.mock, files=files)
        post.mock(return_value=httpx.Response(200, json={"id": 1}))
        provider = FakeProvider([])
        assert await _run(settings, provider) == "reviewed"
        assert provider.calls == []
        assert "secret-file" in json.loads(post.calls.last.request.content)["body"]
