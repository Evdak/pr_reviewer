"""Проверки самого эталонного набора и подсчёта метрик (без вызова модели)."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from evals.scoring import Case, Totals, load_cases, score_case
from pr_reviewer.review.diff import annotate_patch
from pr_reviewer.review.repo_config import parse_repo_config
from pr_reviewer.review.static_checks import run_static_checks

CASES_DIR = Path(__file__).resolve().parent.parent / "evals" / "cases"
DEFAULTS, CASES = load_cases(CASES_DIR)


def test_case_set_is_reasonable():
    assert len(CASES) >= 20
    clean = [c for c in CASES if not c.expected]
    assert len(clean) >= 5, "нужны чистые примеры-ловушки на ложные срабатывания"
    config, err = parse_repo_config(yaml.safe_dump(DEFAULTS["config"], allow_unicode=True))
    assert err is None and config.fail_on == "major"


@pytest.mark.parametrize("case", CASES, ids=lambda c: c.id)
def test_expected_lines_exist_in_patch(case: Case):
    """Опечатка в ручном patch или в номере строки эталона — самая частая ошибка в наборе."""
    commentable: dict[str, set[int]] = {}
    for f in case.files:
        if f.patch:
            _, lines, added = annotate_patch(f.patch)
            assert added, f"{case.id}: в {f.path} нет добавленных строк — проверьте patch"
            commentable[f.path] = lines
    for exp in case.expected + case.acceptable:
        if exp.kind == "file":
            assert exp.path in {f.path for f in case.files}
            continue
        assert exp.path in commentable, f"{case.id}/{exp.id}: файла {exp.path} нет в примере"
        for line in exp.lines:
            assert line in commentable[exp.path], f"{case.id}/{exp.id}: строки {line} нет в diff {exp.path}"


@pytest.mark.parametrize("case", [c for c in CASES if "static" in c.tags], ids=lambda c: c.id)
def test_static_cases_are_caught_without_model(case: Case):
    files = [{"filename": f.path, "status": f.status, "patch": f.patch} for f in case.files]
    issues, findings = run_static_checks(files, "ru")
    norm_f = [{"path": f.path, "lines": [f.line], "severity": f.severity.value, "rule": f.rule_id,
               "message": f.message, "suggestion": None} for f in findings]
    norm_i = [{"path": i.path, "severity": i.severity.value, "rule": i.rule_id} for i in issues]
    score = score_case(case, norm_f, norm_i, "major")
    assert all(e.found and e.severity_ok is not False for e in score.expected)
    assert score.block_ok is not False


def test_clean_secret_case_has_no_static_hits():
    case = next(c for c in CASES if c.id == "clean-env-secrets")
    files = [{"filename": f.path, "status": f.status, "patch": f.patch} for f in case.files]
    assert run_static_checks(files, "ru") == ([], [])


# ---------- подсчёт метрик ----------

def _case(**kw) -> Case:
    base = {"id": "c", "title": "t", "files": [{"path": "a.py", "patch": "@@ -0,0 +1 @@\n+x"}]}
    return Case.model_validate({**base, **kw})


def _f(line, severity="major", rule=None, message="bug", path="a.py"):
    return {"path": path, "lines": [line] if isinstance(line, int) else line, "severity": severity,
            "rule": rule, "message": message, "suggestion": None}


def test_required_token_warning_is_distinct_from_optional_password_advice():
    case = next(c for c in CASES if c.id == "clean-env-secrets")
    token = _f(3, "critical", path="app/config.py", message="Добавьте значение по умолчанию для API_TOKEN")
    password = _f(4, "minor", path="app/config.py", message="Пустой пароль по умолчанию")

    score = score_case(case, [token, password], [], "major")
    assert score.matched_findings == 1
    assert score.extra_findings == score.forbidden_hits == [token]
    assert score.block_ok is False


def test_scoring_match_and_severity():
    case = _case(
        expected=[{"id": "e", "path": "a.py", "lines": [3], "min_severity": "major", "keywords": ["скидк"]}],
        expect_block=True,
    )
    # строка в пределах допуска, ключевое слово есть, важность ниже эталонной
    s = score_case(case, [_f(4, "minor", message="Скидка прибавляется")], [], "major")
    assert s.expected[0].found and s.expected[0].severity_ok is False
    assert s.predicted_block is False and s.block_ok is False
    # без ключевого слова — не засчитывается, а само замечание считается лишним
    s = score_case(case, [_f(3, message="другое")], [], "major")
    assert not s.expected[0].found and len(s.extra_findings) == 1


def test_scoring_grouped_finding_covers_several_expected():
    case = _case(expected=[
        {"id": "a", "path": "a.py", "lines": [6], "rule": "no-bare-except"},
        {"id": "b", "path": "a.py", "lines": [15], "rule": "no-bare-except"},
    ])
    s = score_case(case, [_f([6, 15], rule="no-bare-except")], [], "major")
    assert s.found == 2 and s.matched_findings == 1 and all(e.rule_ok for e in s.expected)


def test_scoring_acceptable_forbidden_and_clean():
    case = _case(
        acceptable=[{"id": "ok", "path": "a.py", "lines": [1]}],
        must_not_flag=[{"rule": "no-secrets"}],
        expect_block=False,
    )
    s = score_case(case, [_f(1, "minor"), _f(9, "critical", rule="no-secrets")], [], "major")
    assert s.matched_findings == 1 and len(s.extra_findings) == 1 and len(s.forbidden_hits) == 1
    assert s.block_ok is False

    totals = Totals()
    totals.add(case, s)
    totals.add(case, score_case(case, [], [], "major"))
    m = totals.metrics()
    assert m["clean_quiet"] == 50.0 and m["forbidden_hits"] == 1 and m["block_accuracy"] == 50.0


def test_scoring_file_issue():
    case = _case(expected=[{"id": "env", "kind": "file", "path": ".env", "rule": "secret-file"}], expect_block=True)
    s = score_case(case, [], [{"path": ".env", "severity": "critical", "rule": "secret-file"}], "major")
    assert s.found == 1 and s.block_ok


@pytest.mark.parametrize("line", [1, 10])
def test_duplicate_definition_accepts_both_declarations(line):
    case = next(c for c in CASES if c.id == "duplicate-function")
    def detected(message):
        finding = _f(line, path=case.files[0].path, message=message)
        result = score_case(case, [finding], [], "major")
        return next(e.found for e in result.expected if e.id == "duplicate-definition")

    assert detected("Функция объявлена дважды")
    assert not detected("Использован print для вывода")


def test_wrong_block_decisions_are_counted_separately():
    totals = Totals()
    cases = [_case(expect_block=False), _case(expect_block=True), _case(expect_block=None)]
    for case, findings in zip(cases, [[_f(1)], [], [_f(1)]], strict=True):
        totals.add(case, score_case(case, findings, [], "major"))
    assert totals.metrics()["false_clean_blocks"] == 1
    assert totals.metrics()["missed_blocks"] == 1


def test_saved_images_case_requires_returned_caller_and_inline_explanation():
    case = next(c for c in CASES if c.id == "context-saved-images")
    evidence = case.expected[0].caller_evidence
    finding = {**_f(2, path="menu/image_utils.py", message="optimize_menu_images skips saved photos"), "inline": True}
    trace = [{"tool": "search_code", "arguments": {}, "result": f"{evidence.path}:8: if {evidence.code}:"}]
    assert score_case(case, [finding], [], None, trace).found == 1
    assert score_case(case, [finding], [], None).found == 0
    assert score_case(case, [{**finding, "inline": False}], [], None, trace).found == 0
    assert score_case(case, [{**finding, "message": "optimize_menu_images"}], [], None, trace).found == 0
