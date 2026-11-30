"""Cấu hình qua biến môi trường. Không hardcode, không in token."""
from __future__ import annotations

import os
from pathlib import Path

from pydantic import BaseModel, SecretStr


class Settings(BaseModel):
    base_url: str
    token: SecretStr
    refresh_token: SecretStr | None = None
    user_id: str | None = None            # HRM_USER_ID (nếu không suy ra được từ JWT)
    complete_status_id: str | None = None  # HRM_COMPLETE_STATUS_ID: status IsComplete dùng cho cổng
    db_path: str = str(Path.home() / ".taskflow-ai" / "state.db")
    timeout: float = 30.0

    @classmethod
    def from_env(cls, env: dict | None = None) -> "Settings":
        e = os.environ if env is None else env
        missing = [k for k in ("HRM_BASE_URL", "HRM_TOKEN") if not e.get(k)]
        if missing:
            raise ValueError(f"Thiếu biến môi trường: {', '.join(missing)}")
        rt = e.get("HRM_REFRESH_TOKEN")
        return cls(
            base_url=e["HRM_BASE_URL"].rstrip("/"),
            token=SecretStr(e["HRM_TOKEN"]),
            refresh_token=SecretStr(rt) if rt else None,
            user_id=e.get("HRM_USER_ID") or None,
            complete_status_id=e.get("HRM_COMPLETE_STATUS_ID") or None,
            db_path=e.get("TASKFLOW_AI_DB") or cls.model_fields["db_path"].default,
            timeout=float(e.get("HRM_TIMEOUT", "30")),
        )
