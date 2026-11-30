"""Tiện ích an toàn: che bí mật trong thông báo lỗi/audit (R09) và chuẩn hóa tên file (R10)."""
from __future__ import annotations

import re
import unicodedata

MAX_MESSAGE = 300

_PATTERNS = [
    # Authorization: Bearer xxx / Bearer xxx
    (re.compile(r"(?i)\bBearer\s+[^\s\"',;]+"), "Bearer [REDACTED]"),
    # chuỗi dạng JWT (3 đoạn base64url, đoạn đầu bắt đầu bằng eyJ)
    (re.compile(r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]*"), "[REDACTED]"),
    # key=value / key: value với khóa nhạy cảm
    (re.compile(r"(?i)\b(password|passwd|pwd|secret|token|refreshToken|access[_-]?token|api[_-]?key|authorization)"
                r"(\s*[=:]\s*)[^\s\"',;&]+"), r"\1\2[REDACTED]"),
]


def redact(text: object, limit: int = MAX_MESSAGE) -> str:
    """Che Bearer/token/password rồi cắt độ dài. An toàn để đưa vào state/audit/thông báo lỗi."""
    s = str(text if text is not None else "")
    for pat, repl in _PATTERNS:
        s = pat.sub(repl, s)
    s = s.replace("\x00", " ")
    return s if len(s) <= limit else s[: limit - 1] + "…"


def safe_filename(name: str, default: str = "file") -> str:
    """Chỉ giữ [A-Za-z0-9._-]; không `/`, `\\`, `..`, không bắt đầu bằng dấu chấm/gạch."""
    s = unicodedata.normalize("NFKD", (name or "").replace("đ", "d").replace("Đ", "D"))
    s = "".join(c for c in s if not unicodedata.combining(c))
    s = re.sub(r"[^A-Za-z0-9._-]", "-", s)
    s = re.sub(r"\.{2,}", "-", s)
    s = re.sub(r"-{2,}", "-", s).lstrip(".-")
    return s[:150] or default
