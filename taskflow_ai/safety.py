"""Tiện ích an toàn: che bí mật trong thông báo lỗi/audit (R09) và chuẩn hóa tên file (R10)."""
from __future__ import annotations

import re
import unicodedata

MAX_MESSAGE = 300

_SENSITIVE = (r"password|passwd|pwd|secret|client[_-]?secret|token|refresh[_-]?token|access[_-]?token|id[_-]?token|"
              r"api[_-]?key|x-api-key|authorization|proxy-authorization|cookie|set-cookie|identity")

_PATTERNS = [
    # JSON/YAML có ngoặc kép: "password": "gia tri co dau cach"  /  'token': 'xxx'  (R09)
    (re.compile(rf"(?i)([\"'])({_SENSITIVE})\1(\s*[:=]\s*)(\"(?:[^\"\\]|\\.)*\"|'[^']*'|[^\s,;&}}\]]+)"),
     r'\1\2\1\3"[REDACTED]"'),
    # Header phản chiếu: Authorization: Basic xxx / Cookie: a=b; c=d / X-Api-Key: xxx → che cả phần còn lại của dòng/đoạn
    (re.compile(r"(?i)\b(authorization|proxy-authorization|cookie|set-cookie|x-api-key)(\s*:\s*)"
                r"(?:(?:Bearer|Basic|Digest|Negotiate)\s+)?[^\r\n\"',}]+?(?=\s+[A-Za-z][\w-]*\s*:\s|[\"',}\r\n]|$)"),
     r"\1\2[REDACTED]"),
    # Authorization: Bearer xxx / Bearer xxx
    (re.compile(r"(?i)\bBearer\s+[^\s\"',;]+"), "Bearer [REDACTED]"),
    # chuỗi dạng JWT (3 đoạn base64url, đoạn đầu bắt đầu bằng eyJ)
    (re.compile(r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]*"), "[REDACTED]"),
    # key=value / key: value với khóa nhạy cảm
    (re.compile(r"(?i)(?<![A-Za-z0-9])((?:client|refresh|access|id)?[_-]?(?:password|passwd|pwd|secret|token)|api[_-]?key|authorization)"
                r"(\s*[=:]\s*)(?:[^\s\"',;&\\]|\\(?![\"']))+"), r"\1\2[REDACTED]"),
    # URL có userinfo: scheme://user:pass@host (userinfo không vượt qua / ? #)
    (re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)[^\s/@:?#]+:[^\s/@?#]+@"), r"\1[REDACTED]@"),
    # JSON bị escape (một hoặc nhiều lớp): \"token\": \"xxx\"
    (re.compile(rf"(?i)(\\+\")({_SENSITIVE})(\\+\")(\s*[:=]\s*)(\\+\")((?:(?!\\+\").)*)(\\+\")"),
     r"\1\2\3\4\5[REDACTED]\7"),
]


def redact(text: object, limit: int = MAX_MESSAGE) -> str:
    """Che Bearer/token/password rồi cắt độ dài. An toàn để đưa vào state/audit/thông báo lỗi."""
    s = str(text if text is not None else "")
    s = s[: max(limit * 4, 1024)]                       # giới hạn công việc của regex (tránh gần bậc hai trên chuỗi dài)
    for pat, repl in _PATTERNS:
        s = pat.sub(repl, s)
    s = s.replace("\x00", " ")
    return s if len(s) <= limit else s[: limit - 1] + "…"


def safe_filename(name: str, default: str = "file", max_len: int = 150) -> str:
    """Chỉ giữ [A-Za-z0-9._-]; không `/`, `\\`, `..`, không bắt đầu bằng dấu chấm/gạch."""
    s = unicodedata.normalize("NFKD", (name or "").replace("đ", "d").replace("Đ", "D"))
    s = "".join(c for c in s if not unicodedata.combining(c))
    s = re.sub(r"[^A-Za-z0-9._-]", "-", s)
    s = re.sub(r"\.{2,}", "-", s)
    s = re.sub(r"-{2,}", "-", s).lstrip(".-")
    return s[:max_len].rstrip(".-") or default
