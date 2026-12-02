"""Прогон эталонных примеров через движок ревью и подсчёт метрик.

Примеры:
    # текущая версия кода
    uv run python evals/run_eval.py --label dev

    # зафиксированная версия v1.0.0 (через git worktree)
    git worktree add .eval/v1.0.0 v1.0.0
    uv run python evals/run_eval.py --src .eval/v1.0.0/src --label v1.0.0

    # оценить размер запросов без обращения к модели
    uv run python evals/run_eval.py --dry-run

Модель и ключи берутся из .env (как у сервиса); --provider/--model переопределяют их.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))  # для импорта evals.scoring

from evals.scoring import Case, Totals, load_cases, score_case  # noqa: E402

CASES_DIR = Path(__file__).resolve().parent / "cases"
RESULTS_DIR = Path(__file__).resolve().parent / "results"


def _parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--src", help="путь к src/ проверяемой версии (по умолчанию — текущий код)")
    p.add_argument("--label", help="имя прогона в файле результатов (по умолчанию — версия пакета)")
    p.add_argument("--cases", default="*.yml", help="glob для выбора примеров, например '0[1-5]*.yml'")
    p.add_argument("--repeat", type=int, default=1, help="сколько раз прогнать каждый пример (модель случайна)")
    p.add_argument("--provider", help="провайдер вместо LLM_PROVIDER из .env")
    p.add_argument("--mode", choices=["agent", "diff-only"], help="по умолчанию diff-only для сравнения версий")
    p.add_argument("--model", help="модель вместо *_MODEL из .env")
    # У личного тарифа GigaChat (GIGACHAT_API_PERS) — один одновременный запрос, иначе 429.
    p.add_argument("--concurrency", type=int, default=1)
    p.add_argument("--retry-errors", metavar="RESULT_JSON",
                   help="перезапустить только примеры, упавшие с ошибкой в этом прогоне, и дописать результат в него")
    p.add_argument("--dry-run", action="store_true", help="только посчитать объём запросов, без вызова модели")
    return p.parse_args()


class CountingProvider:
    """Обёртка над провайдером: считает вызовы, объём запросов и ответов, время."""

    def __init__(self, inner):
        self._inner = inner
        self.name = inner.name
        self.model = inner.model
        self.calls = 0
        self.prompt_chars = 0
        self.output_chars = 0
        self.seconds = 0.0
        self.retries = 0

    async def complete(self, messages, *, attempts: int = 5):
        self.prompt_chars += sum(len(m.content) for m in messages)
        return await self._count(self._inner.complete, (messages,), attempts)

    async def agent_turn(self, messages, functions, enabled):
        self.prompt_chars += len(json.dumps([messages, functions], ensure_ascii=False))
        return await self._count(self._inner.agent_turn, (messages, functions, enabled), 5)

    async def _count(self, method, args, attempts):
        self.calls += 1
        started = time.monotonic()
        try:
            for attempt in range(attempts):
                try:
                    out = await method(*args)
                    break
                except Exception as exc:
                    # 429 и 5xx: подождать и повторить (2, 4, 8, 16 с). Остальные ошибки — сразу наверх.
                    if not getattr(exc, "transient", False) or attempt == attempts - 1:
                        raise
                    self.retries += 1
                    await asyncio.sleep(2 ** (attempt + 1))
        finally:
            self.seconds += time.monotonic() - started
        self.output_chars += len(out if isinstance(out, str) else json.dumps(out, ensure_ascii=False))
        return out

    async def aclose(self):
        await self._inner.aclose()


def _merge_config(defaults: dict, case: Case) -> dict:
    cfg = dict(defaults.get("config") or {})
    cfg.update(case.config or {})
    return cfg


def _normalize_findings(result) -> list[dict]:
    """Приводит замечания любой версии к нейтральному виду для evals.scoring."""
    out = []
    for f in list(result.inline) + list(result.general):
        lines = [f.line, *getattr(f, "also_lines", [])]
        end = getattr(f, "end_line", None)
        if end and end > f.line:
            lines += list(range(f.line + 1, end + 1))
        out.append(
            {
                "path": f.path,
                "lines": sorted(set(lines)),
                "inline": f in result.inline,
                "severity": f.severity.value,
                "rule": f.rule_id,
                "message": f.message,
                "suggestion": f.suggestion,
            }
        )
    return out


def main() -> int:
    args = _parse_args()
    if args.src:
        sys.path.insert(0, str(Path(args.src).resolve()))
    return asyncio.run(_run(args))


async def _run(args: argparse.Namespace) -> int:  # noqa: ASYNC240 — короткий CLI, блокирующее чтение файлов не страшно

    # Импорт после настройки sys.path — чтобы подхватить нужную версию кода.
    import pr_reviewer
    from pr_reviewer.config import Settings
    from pr_reviewer.llm.registry import create_provider
    from pr_reviewer.review.diff import prepare_files
    from pr_reviewer.review.engine import ReviewEngine
    from pr_reviewer.review.prompts import build_messages
    from pr_reviewer.review.repo_config import parse_repo_config
    from pr_reviewer.review.static_checks import SECRET_FILE_RULE, run_static_checks

    version = getattr(pr_reviewer, "__version__", "?")
    label = args.label or version
    print(f"Код: {Path(pr_reviewer.__file__).parent} (версия {version})")

    defaults, cases = load_cases(CASES_DIR, args.cases)
    if not cases:
        print("примеры не найдены")
        return 1
    settings = Settings()

    def prepare(case: Case):
        cfg_dict = _merge_config(defaults, case)
        config, err = parse_repo_config(yaml.safe_dump(cfg_dict, allow_unicode=True))
        if err:
            raise ValueError(f"{case.id}: {err}")
        language = config.language or settings.review_language
        files = [{"filename": f.path, "status": f.status, "patch": f.patch} for f in case.files]
        file_issues, static_findings = run_static_checks(files, language)
        secret_paths = {i.path for i in file_issues if i.rule_id == SECRET_FILE_RULE}
        prepared = prepare_files(
            [f for f in files if f["filename"] not in secret_paths],
            ignore=config.ignore_patterns(),
            max_files=settings.max_files,
            max_patch_chars=settings.max_patch_chars,
        )
        return config, language, prepared, file_issues, static_findings

    if args.dry_run:
        total = 0
        for case in cases:
            config, language, prepared, *_ = prepare(case)
            if not prepared.files:
                print(f"  {case.id:<28} без запроса к модели")
                continue
            msgs = build_messages(
                title=case.pr_title, description=case.pr_description, files=prepared.files,
                config=config, language=language, incremental=False,
            )
            chars = sum(len(m.content) for m in msgs)
            total += chars
            print(f"  {case.id:<28} {chars:>7} символов")
        runs = total * args.repeat
        # ~3 символа на токен для смеси английского промпта, кода и русского текста; ответ ~10% от запроса
        print(f"\nПримеров: {len(cases)}, повторов: {args.repeat}")
        print(f"Запросы: ~{runs:,} символов ≈ {runs // 3:,} токенов на вход (+ ~{runs // 30:,} на выход)")
        return 0

    # --retry-errors: берём прошлый прогон, оставляем успешные запуски, перезапускаем только упавшие.
    previous: dict | None = None
    out_path: Path | None = None
    repeat = args.repeat
    if args.retry_errors:
        out_path = Path(args.retry_errors)
        previous = json.loads(out_path.read_text(encoding="utf-8"))
        label, repeat = previous["label"], previous["repeat"]
        if previous.get("version") != version:
            print(f"⚠ версия кода {version} отличается от прогона {previous.get('version')} — проверьте --src")

    mode = args.mode or (previous or {}).get("mode", "diff-only")
    if previous and previous.get("mode", "diff-only") != mode:
        raise ValueError("Retry mode must match the original evaluation")
    base = create_provider(settings, args.provider, args.model)
    if mode == "agent" and not hasattr(base, "agent_turn"):
        raise ValueError("Agent evaluation requires a provider with native tools (GigaChat)")
    provider = CountingProvider(base)
    if previous and previous.get("model") != provider.model:
        print(f"⚠ модель {provider.model} отличается от прогона {previous.get('model')}")
    sem = asyncio.Semaphore(max(1, args.concurrency))

    async def run_one(case: Case) -> dict:
        async with sem:
            config, language, prepared, file_issues, static_findings = prepare(case)
            trace = []
            options = {}
            if mode == "agent":
                from evals.snapshot import snapshot_reader
                from pr_reviewer.review.context import RepositoryContext

                options["context"] = RepositoryContext(snapshot_reader(case.snapshot), config.ignore_patterns(),
                                                       [f.path for f in prepared.files], trace=trace)
            engine = ReviewEngine(
                provider, chunk_chars=settings.chunk_chars, max_chunks=settings.max_chunks, concurrency=1, **options
            )
            try:
                result = await engine.review(
                    title=case.pr_title,
                    description=case.pr_description,
                    prepared=prepared,
                    config=config,
                    language=language,
                    incremental=False,
                    max_comments=config.max_comments,
                    static_findings=static_findings,
                    file_issues=file_issues,
                )
            except Exception as exc:  # одна упавшая модель не должна ронять весь прогон
                return {"error": f"{type(exc).__name__}: {exc}"}
            fail_on = getattr(config, "fail_on", None) or getattr(settings, "default_fail_on", "critical")
            return {
                "tools": trace,
                "findings": _normalize_findings(result),
                "file_issues": [
                    {"path": i.path, "severity": i.severity.value, "rule": i.rule_id} for i in result.file_issues
                ],
                "summaries": list(result.summaries),
                "failed_files": list(result.failed_files),
                "fail_on": fail_on,
            }

    per_case: dict[str, dict] = {c.id: {"title": c.title, "tags": c.tags, "runs": []} for c in cases}
    jobs: list[tuple[Case, object]] = []
    for case in cases:
        kept = []
        if previous:
            kept = [
                r for r in (previous["cases"].get(case.id) or {}).get("runs", [])
                if "error" not in r and not r.get("failed_files")
            ]
        per_case[case.id]["runs"] = kept
        jobs += [(case, run_one(case)) for _ in range(max(0, repeat - len(kept)))]
    print(f"Модель: {provider.name}/{provider.model}; примеров: {len(cases)} × {repeat}; "
          f"запусков к выполнению: {len(jobs)}\n")

    started = time.monotonic()
    outputs = await asyncio.gather(*(j for _, j in jobs))
    await provider.aclose()
    for (case, _), out in zip(jobs, outputs, strict=True):
        per_case[case.id]["runs"].append(out)

    # Оценку всегда пересчитываем из сохранённых замечаний: так после правки эталона
    # старые прогоны можно переоценить без повторных запросов к модели.
    totals = Totals()
    for case in cases:
        for run in per_case[case.id]["runs"]:
            if "error" in run:
                totals.add(case, None)
                continue
            score = score_case(case, run["findings"], run["file_issues"], run["fail_on"], run.get("tools"))
            run["score"] = score.to_dict()
            totals.add(case, score)
            if run.get("failed_files"):
                totals.invalid_response_runs += 1

    _print_report(cases, per_case, totals)
    stats = {
        "calls": provider.calls,
        "retries": provider.retries,
        "prompt_chars": provider.prompt_chars,
        "output_chars": provider.output_chars,
        "llm_seconds": round(provider.seconds, 1),
        "wall_seconds": round(time.monotonic() - started, 1),
    }
    print(f"\nВызовов модели: {stats['calls']} (повторов после 429/5xx: {stats['retries']}), "
          f"запрос: {stats['prompt_chars']:,} симв., ответ: {stats['output_chars']:,} симв., "
          f"время: {stats['wall_seconds']} с")
    if previous:
        old = previous.get("stats", {})
        stats = {k: round(stats.get(k, 0) + old.get(k, 0), 1) for k in stats}

    RESULTS_DIR.mkdir(exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    # URI моделей могут содержать разделители пути. Внутри отчёта сохраняем исходный URI.
    model_filename = re.sub(r"[^\w.@-]+", "_", provider.model)
    out_path = out_path or RESULTS_DIR / f"{label}__{model_filename}__{stamp}.json"
    out_path.write_text(
        json.dumps(
            {
                "label": label,
                "version": version,
                "mode": mode,
                "provider": provider.name,
                "model": provider.model,
                "repeat": repeat,
                "timestamp": previous["timestamp"] if previous else stamp,
                "updated": stamp,
                "metrics": totals.metrics(),
                "totals": totals.__dict__,
                "stats": stats,
                "cases": per_case,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    print(f"Результаты: {out_path.resolve().relative_to(ROOT)}")
    return 0


def _mark(ok: bool | None) -> str:
    return {True: "✓", False: "✗", None: "·"}[ok]


def _print_report(cases: list[Case], per_case: dict, totals: Totals) -> None:
    print(f"{'пример':<28} {'найдено':>8} {'важн.':>6} {'лишние':>7} {'блок':>5}  примечания")
    for case in cases:
        for run in per_case[case.id]["runs"]:
            if "error" in run:
                print(f"{case.id:<28} {'ОШИБКА':>8}  {run['error'][:80]}")
                continue
            s = run["score"]
            found = sum(e["found"] for e in s["expected"])
            found_txt = f"{found}/{len(s['expected'])}"
            sev = [e["severity_ok"] for e in s["expected"] if e["severity_ok"] is not None]
            sev_txt = f"{sum(sev)}/{len(sev)}" if sev else "·"
            notes = []
            for e in s["expected"]:
                if not e["found"]:
                    notes.append(f"пропущено {e['id']}")
                elif e["severity_ok"] is False:
                    notes.append(f"{e['id']}: {e['severity']}")
            if s["forbidden_hits"]:
                notes.append(f"ловушка ×{len(s['forbidden_hits'])}")
            if run.get("failed_files"):
                notes.append("невалидный ответ")
            print(
                f"{case.id:<28} {found_txt:>8} {sev_txt:>6} "
                f"{len(s['extra_findings']):>7} {_mark(s['block_ok']):>5}  {'; '.join(notes)}"
            )
    m = totals.metrics()

    def pct(v):
        return "—" if v is None else f"{v}%"

    print("\nИтого:")
    print(f"  Полнота (найдено из эталона):       {pct(m['recall'])}  ({totals.found}/{totals.expected})")
    print(f"  Точность (замечания по делу):        {pct(m['precision'])}  "
          f"({totals.matched_findings}/{totals.findings})")
    print(f"  Важность не ниже эталонной:          {pct(m['severity_accuracy'])}  "
          f"({totals.severity_ok}/{totals.severity_checked})")
    print(f"  Верное решение о блокировке merge:   {pct(m['block_accuracy'])}  "
          f"({totals.block_ok}/{totals.block_checked})")
    print(f"  Ложных блокировок чистых PR:         {totals.false_clean_blocks}")
    print(f"  Пропущенных блокировок:              {totals.missed_blocks}")
    print(f"  Чистые примеры без лишних замечаний: {pct(m['clean_quiet'])}  "
          f"({totals.clean_cases_quiet}/{totals.clean_cases})")
    print(f"  Срабатываний на ловушки:             {m['forbidden_hits']}")
    print(f"  Прогонов с невалидным ответом:       {totals.invalid_response_runs}")
    print(f"  Ошибок прогона:                      {m['errors']}")


if __name__ == "__main__":
    sys.exit(main())
