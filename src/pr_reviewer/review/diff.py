"""Подготовка diff для модели: фильтрация файлов, нумерация строк, разбиение на части."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from pr_reviewer.review.paths import matches_any

_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")


@dataclass
class FileDiff:
    path: str
    status: str
    annotated: str
    commentable_lines: set[int]  # строки новой версии файла, видимые в diff (можно комментировать)
    added_lines: set[int]

    @property
    def size(self) -> int:
        return len(self.annotated)


@dataclass
class PreparedDiff:
    files: list[FileDiff] = field(default_factory=list)
    skipped: list[tuple[str, str]] = field(default_factory=list)


def annotate_patch(patch: str) -> tuple[str, set[int], set[int]]:
    """Добавляет к каждой строке patch номер строки в новой версии файла.

    Формат строки:  "    42 + code" (добавлена), "    42   code" (контекст), "       - code" (удалена).
    """
    out: list[str] = []
    commentable: set[int] = set()
    added: set[int] = set()
    new_line: int | None = None
    for raw in patch.splitlines():
        m = _HUNK_RE.match(raw)
        if m:
            new_line = int(m.group(1))
            out.append(raw)
            continue
        if new_line is None or raw.startswith("\\"):  # "\ No newline at end of file"
            continue
        tag, text = raw[:1], raw[1:]
        if tag == "+":
            out.append(f"{new_line:>6} + {text}")
            commentable.add(new_line)
            added.add(new_line)
            new_line += 1
        elif tag == "-":
            out.append(f"{'':>6} - {text}")
        else:
            out.append(f"{new_line:>6}   {text}")
            commentable.add(new_line)
            new_line += 1
    return "\n".join(out), commentable, added


def prepare_files(
    files: list[dict], *, ignore: list[str], max_files: int, max_patch_chars: int
) -> PreparedDiff:
    """Принимает элементы из GitHub API (pulls/files или compare.files)."""
    result = PreparedDiff()
    for f in files:
        path = f.get("filename", "")
        status = f.get("status", "modified")
        patch = f.get("patch")
        if status == "removed":
            continue
        if matches_any(path, ignore):
            result.skipped.append((path, "исключён правилами ignore"))
            continue
        if not patch:
            if status == "renamed":
                continue  # только переименование, содержимое не менялось
            result.skipped.append((path, "бинарный файл или diff слишком большой"))
            continue
        if len(patch) > max_patch_chars:
            result.skipped.append((path, f"diff больше {max_patch_chars} символов"))
            continue
        if len(result.files) >= max_files:
            result.skipped.append((path, f"превышен лимит в {max_files} файлов"))
            continue
        annotated, commentable, added = annotate_patch(patch)
        if not added:
            continue  # только удаления — комментировать нечего
        result.files.append(FileDiff(path, status, annotated, commentable, added))
    return result


def restrict_to(prepared: PreparedDiff, allowed: dict[str, set[int]]) -> PreparedDiff:
    """Оставляет только строки, видимые в diff всего PR.

    Нужно для инкрементального ревью: diff между двумя коммитами может содержать строки
    (например, после merge из основной ветки), к которым GitHub не позволит оставить комментарий.
    """
    out = PreparedDiff(skipped=list(prepared.skipped))
    for f in prepared.files:
        lines = allowed.get(f.path)
        if not lines:
            continue
        added = f.added_lines & lines
        if not added:
            continue
        out.files.append(FileDiff(f.path, f.status, f.annotated, f.commentable_lines & lines, added))
    return out


def chunk_files(files: list[FileDiff], budget_chars: int) -> list[list[FileDiff]]:
    """Жадно группирует файлы так, чтобы суммарный объём части не превышал бюджет."""
    chunks: list[list[FileDiff]] = []
    current: list[FileDiff] = []
    size = 0
    for f in files:
        if current and size + f.size > budget_chars:
            chunks.append(current)
            current, size = [], 0
        current.append(f)
        size += f.size
    if current:
        chunks.append(current)
    return chunks
