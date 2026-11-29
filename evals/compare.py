"""Сравнение двух прогонов эталонного набора.

    uv run python evals/compare.py evals/results/v1.0.0__*.json evals/results/dev__*.json
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

_METRICS = [
    ("recall", "Полнота", "%"),
    ("precision", "Точность", "%"),
    ("severity_accuracy", "Важность верная", "%"),
    ("block_accuracy", "Блокировка верная", "%"),
    ("false_clean_blocks", "Ложных блокировок чистых PR", ""),
    ("missed_blocks", "Пропущенных блокировок", ""),
    ("clean_quiet", "Чистые без шума", "%"),
    ("forbidden_hits", "Срабатываний на ловушки", ""),
    ("errors", "Ошибок", ""),
    ("invalid_response_runs", "Прогонов с невалидным JSON", ""),
]
_LOWER_IS_BETTER = {"false_clean_blocks", "missed_blocks", "forbidden_hits", "errors", "invalid_response_runs"}


def _case_line(run: dict) -> tuple[str, int, int]:
    """(краткий статус, найдено, лишних) по первому прогону примера."""
    if "error" in run:
        return "ошибка", 0, 0
    s = run["score"]
    found = sum(e["found"] for e in s["expected"])
    bad_sev = [e["id"] for e in s["expected"] if e["severity_ok"] is False]
    status = f"{found}/{len(s['expected'])}"
    if bad_sev:
        status += " важн✗"
    if s["block_ok"] is False:
        status += " блок✗"
    return status, found, len(s["extra_findings"])


def main(a_path: str, b_path: str) -> None:
    a = json.loads(Path(a_path).read_text(encoding="utf-8"))
    b = json.loads(Path(b_path).read_text(encoding="utf-8"))
    for report in (a, b):
        report["metrics"].setdefault("invalid_response_runs", sum(
            bool(run.get("failed_files")) for case in report["cases"].values() for run in case["runs"]
        ))
    la, lb = f"{a['label']} ({a['model']})", f"{b['label']} ({b['model']})"
    print(f"A: {la}\nB: {lb}\n")
    print(f"{'метрика':<26} {'A':>8} {'B':>8} {'Δ':>8}")
    for key, title, unit in _METRICS:
        va, vb = a["metrics"].get(key), b["metrics"].get(key)
        if va is None or vb is None:
            print(f"{title:<26} {str(va):>8} {str(vb):>8}")
            continue
        delta = vb - va
        better = delta < 0 if key in _LOWER_IS_BETTER else delta > 0
        sign = "↑" if better else ("↓" if delta else " ")
        print(f"{title:<26} {va:>7}{unit} {vb:>7}{unit} {delta:>+7.1f} {sign}")

    print(f"\n{'пример':<28} {'A':>16} {'B':>16}")
    for case_id in sorted(set(a["cases"]) | set(b["cases"])):
        ra = (a["cases"].get(case_id) or {}).get("runs") or []
        rb = (b["cases"].get(case_id) or {}).get("runs") or []
        sa = _case_line(ra[0]) if ra else ("—", 0, 0)
        sb = _case_line(rb[0]) if rb else ("—", 0, 0)
        marker = "" if sa[0] == sb[0] and sa[2] == sb[2] else "  ←"
        print(f"{case_id:<28} {sa[0] + f' +{sa[2]}':>16} {sb[0] + f' +{sb[2]}':>16}{marker}")
    print("\nформат: найдено/ожидалось, +N — лишних замечаний; при --repeat показан первый прогон")
    for name, data in (("A", a), ("B", b)):
        st = data.get("stats", {})
        print(f"{name}: вызовов {st.get('calls')}, запрос {st.get('prompt_chars'):,} симв., "
              f"время {st.get('wall_seconds')} с")


if __name__ == "__main__":
    if len(sys.argv) != 3:
        print(__doc__)
        sys.exit(1)
    main(sys.argv[1], sys.argv[2])
