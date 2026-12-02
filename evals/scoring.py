"""Формат эталонных примеров и подсчёт метрик.

Модуль намеренно не импортирует pr_reviewer: оценка должна одинаково работать для любой версии
кода (v1.0.0, текущая ветка и т.д.). Замечания приходят сюда уже в нейтральном виде (dict).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, field_validator

SEVERITY_RANK = {"info": 0, "minor": 1, "major": 2, "critical": 3}


class CaseFile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    path: str
    status: str = "added"
    patch: str | None = None  # None — бинарный файл


class CallerEvidence(BaseModel):
    path: str
    code: str

    def returned_by(self, trace: list[dict]) -> bool:
        for entry in trace:
            result = entry.get("result", "")
            if entry["tool"] == "read_file" and entry["arguments"].get("path") == self.path:
                if self.code in result:
                    return True
            if entry["tool"] == "search_code" and any(
                line.startswith(self.path + ":") and self.code in line for line in result.splitlines()
            ):
                return True
        return False


class Expected(BaseModel):
    """Проблема, которую модель обязана найти."""

    model_config = ConfigDict(extra="forbid")

    id: str
    kind: Literal["line", "file"] = "line"  # file — проблема уровня файла (secret-file и т.п.)
    path: str
    lines: list[int] = []  # допустимые строки (любая из них, с допуском tolerance)
    rule: str | None = None  # ожидаемый rule_id (проверяется отдельно, на «найдено» не влияет)
    min_severity: Literal["info", "minor", "major", "critical"] | None = None
    keywords: list[str] = []  # хотя бы одно слово должно быть в тексте замечания (без учёта регистра)
    required_terms: list[list[str]] = []  # хотя бы одно выражение из каждой группы
    caller_evidence: CallerEvidence | None = None
    note: str = ""

    @field_validator("keywords", mode="before")
    @classmethod
    def _keywords_as_str(cls, value: object) -> object:
        # YAML превращает true / 0 / 19.99 без кавычек в bool / int / float.
        if isinstance(value, list):
            return [str(v).lower() if isinstance(v, bool) else str(v) for v in value]
        return value


class Forbidden(BaseModel):
    """Чего модель находить НЕ должна (ловушка на ложное срабатывание)."""

    model_config = ConfigDict(extra="forbid")

    path: str | None = None
    lines: list[int] = []
    rule: str | None = None
    note: str = ""


class Case(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    title: str
    source: str | None = None
    tags: list[str] = []
    pr_title: str = ""
    pr_description: str = ""
    config: dict | None = None  # .pr-reviewer.yml; по умолчанию — evals/cases/_defaults.yml
    tolerance: int = 1  # насколько модель может промахнуться номером строки
    snapshot: dict[str, str] = {}
    files: list[CaseFile]
    expected: list[Expected] = []
    acceptable: list[Expected] = []  # спорные, но допустимые замечания — не штрафуем и не требуем
    must_not_flag: list[Forbidden] = []
    expect_block: bool | None = None  # должен ли PR блокироваться при fail_on из конфига


def load_cases(cases_dir: Path, pattern: str = "*.yml") -> tuple[dict, list[Case]]:
    defaults_path = cases_dir / "_defaults.yml"
    defaults = yaml.safe_load(defaults_path.read_text(encoding="utf-8")) if defaults_path.exists() else {}
    cases = []
    for path in sorted(cases_dir.glob(pattern)):
        if path.name.startswith("_"):
            continue
        case = Case.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))
        cases.append(case)
    ids = [c.id for c in cases]
    if len(ids) != len(set(ids)):
        raise ValueError(f"повторяющиеся id примеров: {ids}")
    return defaults, cases


# ---------- оценка ----------

@dataclass
class ExpectedResult:
    id: str
    found: bool
    severity_ok: bool | None  # None — важность не задана в эталоне или не найдено
    rule_ok: bool | None
    severity: str | None = None


@dataclass
class CaseScore:
    expected: list[ExpectedResult] = field(default_factory=list)
    matched_findings: int = 0
    extra_findings: list[dict] = field(default_factory=list)
    forbidden_hits: list[dict] = field(default_factory=list)
    predicted_block: bool = False
    block_ok: bool | None = None

    @property
    def found(self) -> int:
        return sum(e.found for e in self.expected)

    def to_dict(self) -> dict:
        return {
            "expected": [e.__dict__ for e in self.expected],
            "matched_findings": self.matched_findings,
            "extra_findings": self.extra_findings,
            "forbidden_hits": self.forbidden_hits,
            "predicted_block": self.predicted_block,
            "block_ok": self.block_ok,
        }


def _path_match(expected: str, actual: str) -> bool:
    return actual == expected or actual.endswith("/" + expected) or expected.endswith("/" + actual)


def _lines_match(wanted: list[int], actual: list[int], tolerance: int) -> bool:
    return not wanted or any(abs(a - w) <= tolerance for a in actual for w in wanted)


def _matches(exp: Expected, f: dict, tolerance: int) -> bool:
    if not _path_match(exp.path, f["path"]) or not _lines_match(exp.lines, f["lines"], tolerance):
        return False
    text = (f.get("message") or "") + " " + (f.get("suggestion") or "")
    if not all(any(term.lower() in text.lower() for term in group) for group in exp.required_terms):
        return False
    return not exp.keywords or any(k.lower() in text.lower() for k in exp.keywords)


def _file_matches(exp: Expected, issue: dict) -> bool:
    return _path_match(exp.path, issue["path"]) and (exp.rule is None or issue.get("rule") == exp.rule)


def _forbidden(rule: Forbidden, f: dict, tolerance: int) -> bool:
    if rule.path and not _path_match(rule.path, f["path"]):
        return False
    if rule.rule and f.get("rule") != rule.rule:
        return False
    return _lines_match(rule.lines, f["lines"], tolerance)


def score_case(case: Case, findings: list[dict], file_issues: list[dict], fail_on: str | None,
               trace: list[dict] | None = None) -> CaseScore:
    """findings: {"path", "lines": [...], "severity", "rule", "message", "suggestion"}.

    file_issues: {"path", "severity", "rule"}.
    """
    score = CaseScore()
    used: set[int] = set()
    for exp in case.expected:
        if exp.kind == "file":
            hits = [i for i in file_issues if _file_matches(exp, i)]
            sev = max((h["severity"] for h in hits), key=SEVERITY_RANK.get, default=None)
            score.expected.append(_result(exp, bool(hits), sev, rule_ok=bool(hits) or None))
            continue
        idx = [i for i, f in enumerate(findings) if _matches(exp, f, case.tolerance)]
        if exp.caller_evidence:
            idx = [i for i in idx if findings[i].get("inline")] if exp.caller_evidence.returned_by(trace or []) else []
        used.update(idx)
        hits = [findings[i] for i in idx]
        sev = max((h["severity"] for h in hits), key=SEVERITY_RANK.get, default=None)
        rule_ok = None
        if exp.rule and hits:
            rule_ok = any(h.get("rule") == exp.rule for h in hits)
        score.expected.append(_result(exp, bool(hits), sev, rule_ok))

    for i, f in enumerate(findings):
        if i in used:
            continue
        if any(_matches(a, f, case.tolerance) for a in case.acceptable):
            used.add(i)
    score.matched_findings = len(used)
    score.extra_findings = [f for i, f in enumerate(findings) if i not in used]
    score.forbidden_hits = [f for f in findings if any(_forbidden(r, f, case.tolerance) for r in case.must_not_flag)]

    if fail_on and fail_on != "none":
        threshold = SEVERITY_RANK[fail_on]
        score.predicted_block = any(SEVERITY_RANK[f["severity"]] >= threshold for f in findings) or any(
            SEVERITY_RANK[i["severity"]] >= threshold for i in file_issues
        )
    if case.expect_block is not None:
        score.block_ok = score.predicted_block == case.expect_block
    return score


def _result(exp: Expected, found: bool, severity: str | None, rule_ok: bool | None) -> ExpectedResult:
    severity_ok = None
    if found and exp.min_severity:
        severity_ok = SEVERITY_RANK[severity] >= SEVERITY_RANK[exp.min_severity]
    return ExpectedResult(exp.id, found, severity_ok, rule_ok, severity)


# ---------- итоги ----------

@dataclass
class Totals:
    expected: int = 0
    found: int = 0
    findings: int = 0
    matched_findings: int = 0
    severity_checked: int = 0
    severity_ok: int = 0
    rule_checked: int = 0
    rule_ok: int = 0
    block_checked: int = 0
    block_ok: int = 0
    false_clean_blocks: int = 0
    missed_blocks: int = 0
    forbidden_hits: int = 0
    clean_cases: int = 0
    clean_cases_quiet: int = 0  # чистые примеры, где не было ни одного лишнего замечания
    invalid_response_runs: int = 0
    errors: int = 0
    runs: int = 0

    def add(self, case: Case, score: CaseScore | None) -> None:
        self.runs += 1
        if score is None:
            self.errors += 1
            self.expected += len(case.expected)
            return
        self.expected += len(score.expected)
        self.found += score.found
        self.findings += score.matched_findings + len(score.extra_findings)
        self.matched_findings += score.matched_findings
        for e in score.expected:
            if e.severity_ok is not None:
                self.severity_checked += 1
                self.severity_ok += e.severity_ok
            if e.rule_ok is not None:
                self.rule_checked += 1
                self.rule_ok += e.rule_ok
        if score.block_ok is not None:
            self.block_checked += 1
            self.block_ok += score.block_ok
            if not score.block_ok:
                self.false_clean_blocks += score.predicted_block and not case.expected
                self.missed_blocks += not score.predicted_block
        self.forbidden_hits += len(score.forbidden_hits)
        if not case.expected:
            self.clean_cases += 1
            self.clean_cases_quiet += not score.extra_findings

    @staticmethod
    def _pct(a: int, b: int) -> float | None:
        return round(100 * a / b, 1) if b else None

    def metrics(self) -> dict:
        return {
            "recall": self._pct(self.found, self.expected),
            "precision": self._pct(self.matched_findings, self.findings),
            "severity_accuracy": self._pct(self.severity_ok, self.severity_checked),
            "rule_accuracy": self._pct(self.rule_ok, self.rule_checked),
            "false_clean_blocks": self.false_clean_blocks,
            "missed_blocks": self.missed_blocks,
            "block_accuracy": self._pct(self.block_ok, self.block_checked),
            "clean_quiet": self._pct(self.clean_cases_quiet, self.clean_cases),
            "forbidden_hits": self.forbidden_hits,
            "errors": self.errors,
            "invalid_response_runs": self.invalid_response_runs,
        }
