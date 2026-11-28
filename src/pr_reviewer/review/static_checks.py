"""Детерминированные проверки до LLM: закоммиченные секреты, файлы с ключами, служебный мусор.

Они бесплатные, мгновенные и не дают ложных срабатываний модели, поэтому выполняются всегда —
в том числе для файлов, которые исключены из LLM-ревью правилами ignore.
"""

from __future__ import annotations

from pr_reviewer.review.diff import iter_added_lines
from pr_reviewer.review.paths import matches_any
from pr_reviewer.review.schema import FileIssue, Finding, Severity
from pr_reviewer.review.secrets import find_secrets, is_config_file

SECRET_FILE_RULE = "secret-file"
JUNK_FILE_RULE = "junk-file"
HARDCODED_SECRET_RULE = "hardcoded-secret"

SECRET_FILES = [
    ".env",
    ".env.*",
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
    "*.jks",
    "*.keystore",
    "id_rsa",
    "id_dsa",
    "id_ecdsa",
    "id_ed25519",
    "credentials.json",
    "*service-account*.json",
    "*service_account*.json",
    ".htpasswd",
    ".netrc",
    ".pgpass",
]
SAFE_SECRET_FILES = ["*.example", "*.sample", "*.template", "*.dist", "*.tpl", "*.pub", "*.example.*"]

JUNK_FILES = [
    "**/__pycache__/**",
    "*.pyc",
    "*.pyo",
    ".DS_Store",
    "Thumbs.db",
    "desktop.ini",
    "*.swp",
    "**/.idea/**",
    "**/node_modules/**",
    "*.log",
]

_TEXT = {
    "ru": {
        SECRET_FILE_RULE: "Файл с секретами попал в репозиторий. Удалите его (`git rm --cached`), "
        "добавьте в .gitignore и перевыпустите ключи — они уже остались в истории git.",
        JUNK_FILE_RULE: "Служебный или сгенерированный файл попал в репозиторий. "
        "Удалите его (`git rm --cached`) и добавьте шаблон в .gitignore.",
        HARDCODED_SECRET_RULE: "Похоже на {kind} в открытом виде. Уберите значение из кода, читайте его "
        "из переменных окружения или хранилища секретов и перевыпустите ключ — он уже попал в историю git.",
    },
    "en": {
        SECRET_FILE_RULE: "A file with secrets was committed. Remove it (`git rm --cached`), add it to "
        ".gitignore and rotate the credentials — they are already in the git history.",
        JUNK_FILE_RULE: "A generated or local-only file was committed. "
        "Remove it (`git rm --cached`) and add the pattern to .gitignore.",
        HARDCODED_SECRET_RULE: "This looks like a hard-coded {kind}. Move it to environment variables or a "
        "secret store and rotate it — it is already in the git history.",
    },
}


def run_static_checks(files: list[dict], language: str) -> tuple[list[FileIssue], list[Finding]]:
    """Возвращает (проблемы уровня файла, замечания к строкам)."""
    text = _TEXT.get(language.lower(), _TEXT["en"])
    file_issues: list[FileIssue] = []
    findings: list[Finding] = []
    for f in files:
        path = f.get("filename", "")
        if f.get("status") == "removed":
            continue
        name_matches = matches_any(path, SECRET_FILES) and not matches_any(path, SAFE_SECRET_FILES)
        if name_matches:
            file_issues.append(FileIssue(path, Severity.critical, SECRET_FILE_RULE, text[SECRET_FILE_RULE]))
        elif matches_any(path, JUNK_FILES):
            file_issues.append(FileIssue(path, Severity.minor, JUNK_FILE_RULE, text[JUNK_FILE_RULE]))
            continue  # в мусорных файлах секреты не ищем

        patch = f.get("patch")
        if not patch:
            continue
        config_file = is_config_file(path)
        for line, content in iter_added_lines(patch):
            secrets = find_secrets(content, config_file=config_file)
            if secrets:
                findings.append(
                    Finding(
                        path=path,
                        line=line,
                        severity=Severity.critical,
                        rule_id=HARDCODED_SECRET_RULE,
                        message=text[HARDCODED_SECRET_RULE].format(kind=secrets[0].kind),
                    )
                )
    return file_issues, findings
