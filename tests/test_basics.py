from __future__ import annotations

import json
from functools import partial

import httpx
import openai
import pytest
from pydantic import SecretStr

from pr_reviewer.api.security import compute_signature, verify_signature
from pr_reviewer.llm.base import ChatMessage, LLMError, extract_json
from pr_reviewer.llm.registry import create_provider, normalize_provider
from pr_reviewer.review.diff import annotate_patch, chunk_files, prepare_files, restrict_to
from pr_reviewer.review.paths import path_matches
from pr_reviewer.review.repo_config import parse_repo_config
from pr_reviewer.review.schema import Finding, Severity

from .conftest import SAMPLE_PATCH


def test_signature():
    body = b'{"a":1}'
    sig = compute_signature("secret", body)
    assert verify_signature("secret", body, sig)
    assert not verify_signature("secret", body + b" ", sig)
    assert not verify_signature("secret", body, None)
    assert not verify_signature("", body, sig)  # без секрета не принимаем ничего


@pytest.mark.parametrize(
    ("path", "pattern", "expected"),
    [
        ("poetry.lock", "*.lock", True),
        ("sub/dir/uv.lock", "*.lock", True),
        ("src/a.py", "**/*.py", True),
        ("a.py", "**/*.py", True),
        ("src/a.pyc", "**/*.py", False),
        ("dist/x/y.js", "dist/**", True),
        ("src/dist/y.js", "dist/**", False),
        ("migrations/0001.py", "migrations/", True),
        ("src/app.py", "src/*.py", True),
        ("src/sub/app.py", "src/*.py", False),
    ],
)
def test_path_matches(path, pattern, expected):
    assert path_matches(path, pattern) is expected


def test_annotate_patch_line_numbers():
    text, commentable, added = annotate_patch(SAMPLE_PATCH)
    assert added == {2, 3}
    assert commentable == {1, 2, 3, 4}
    assert "     2 + import logging" in text
    assert "       - print(\"a\")" in text


def test_prepare_files_filters():
    files = [
        {"filename": "app.py", "status": "modified", "patch": SAMPLE_PATCH},
        {"filename": "uv.lock", "status": "modified", "patch": SAMPLE_PATCH},
        {"filename": "logo.png", "status": "added"},
        {"filename": "old.py", "status": "removed", "patch": "@@ -1 +0,0 @@\n-x"},
        {"filename": "big.py", "status": "modified", "patch": SAMPLE_PATCH * 100},
    ]
    prepared = prepare_files(files, ignore=["*.lock"], max_files=10, max_patch_chars=1000)
    assert [f.path for f in prepared.files] == ["app.py"]
    assert {p for p, _ in prepared.skipped} == {"logo.png", "big.py"}
    assert prepared.ignored_count == 1  # uv.lock исключён осознанно и в «Не проверено» не попадает


def test_restrict_to_pr_diff():
    prepared = prepare_files(
        [{"filename": "app.py", "status": "modified", "patch": SAMPLE_PATCH}],
        ignore=[], max_files=10, max_patch_chars=10_000,
    )
    restricted = restrict_to(prepared, {"app.py": {3}})
    assert restricted.files[0].added_lines == {3}
    assert restrict_to(prepared, {}).files == []


def test_chunking():
    prepared = prepare_files(
        [{"filename": f"f{i}.py", "status": "modified", "patch": SAMPLE_PATCH} for i in range(5)],
        ignore=[], max_files=10, max_patch_chars=10_000,
    )
    size = prepared.files[0].size
    chunks = chunk_files(prepared.files, budget_chars=size * 2)
    assert [len(c) for c in chunks] == [2, 2, 1]


def test_repo_config_parsing():
    cfg, err = parse_repo_config(
        """
language: en
max_comments: 5
min_severity: major
ignore: ["docs/**"]
rules:
  - id: no-print
    description: Use logger instead of print
    paths: ["**/*.py"]
"""
    )
    assert err is None
    assert cfg.language == "en" and cfg.max_comments == 5 and cfg.min_severity is Severity.major
    assert "docs/**" in cfg.ignore_patterns() and "*.lock" in cfg.ignore_patterns()
    assert cfg.rules[0].id == "no-print"

    cfg, err = parse_repo_config("rules: [unclosed")
    assert err is not None and cfg.rules == []
    assert parse_repo_config(None)[1] is None


def test_finding_normalization():
    f = Finding.model_validate(
        {"path": "b/src/a.py", "line": 3, "severity": "High", "rule_id": "null", "message": "x"}
    )
    assert f.path == "src/a.py" and f.severity is Severity.critical and f.rule_id is None


def test_extract_json_variants():
    assert extract_json('{"a": 1}') == {"a": 1}
    assert extract_json('Вот ответ:\n```json\n{"a": {"b": 2}}\n```') == {"a": {"b": 2}}
    assert extract_json('text {broken {"ok": true} tail') == {"ok": True}
    with pytest.raises(ValueError):
        extract_json("no json here")


def test_provider_registry(settings):
    assert normalize_provider("ChatGPT") == "openai"
    assert normalize_provider("claude") == "anthropic"
    with pytest.raises(LLMError):
        normalize_provider("unknown")
    with pytest.raises(LLMError, match="GIGACHAT_CREDENTIALS"):
        create_provider(settings)  # по умолчанию gigachat, ключ не задан

    s = settings.model_copy(update={"deepseek_api_key": SecretStr("k"), "qwen_api_key": SecretStr("k")})
    p = create_provider(s, "deepseek")
    assert (p.name, p.model) == ("deepseek", "deepseek-chat")
    p = create_provider(s, "qwen", "qwen-max")
    assert (p.name, p.model) == ("qwen", "qwen-max")


@pytest.mark.parametrize(("folder", "model", "uri"), [
    ("folder", None, "gpt://folder/yandexgpt-5.1"),
    (None, "gpt://folder/aliceai-llm", "gpt://folder/aliceai-llm"),
])
async def test_yandex_chat_request(settings, respx_mock, monkeypatch, folder, model, uri):
    settings.yandex_api_key = SecretStr("test-key")
    settings.yandex_folder_id = folder
    settings.llm_provider = "yandex"
    monkeypatch.setattr(openai, "AsyncOpenAI", partial(openai.AsyncOpenAI, http_client=httpx.AsyncClient()))
    provider = create_provider(settings, model=model)
    route = respx_mock.post("https://ai.api.cloud.yandex.net/v1/chat/completions").mock(
        return_value=httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": "{}"}}]})
    )
    try:
        assert await provider.complete([ChatMessage("user", "Return JSON")]) == "{}"
        request = route.calls.last.request
        assert request.headers["Authorization"] == "Bearer test-key"
        assert json.loads(request.content)["model"] == uri
    finally:
        await provider.aclose()


def test_yandex_requires_credentials(settings):
    with pytest.raises(LLMError, match="YANDEX_API_KEY"):
        create_provider(settings, "yandex")
    settings.yandex_api_key = SecretStr("test-key")
    with pytest.raises(LLMError, match="YANDEX_FOLDER_ID"):
        create_provider(settings, "yandex")
