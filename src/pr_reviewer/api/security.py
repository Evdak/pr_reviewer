"""Проверка подписи вебхуков GitHub (заголовок X-Hub-Signature-256)."""

from __future__ import annotations

import hashlib
import hmac


def compute_signature(secret: str, body: bytes) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def verify_signature(secret: str, body: bytes, header: str | None) -> bool:
    # Без секрета вебхук принимать нельзя: иначе кто угодно сможет запускать ревью.
    if not secret or not header:
        return False
    return hmac.compare_digest(compute_signature(secret, body), header)
