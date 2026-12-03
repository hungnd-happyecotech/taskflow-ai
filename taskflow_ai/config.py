"""Cấu hình qua biến môi trường. Không hardcode, không in token."""
from __future__ import annotations

import os
from pathlib import Path

from pydantic import BaseModel, SecretStr

from .auth_store import DEFAULT_PATH as DEFAULT_AUTH_PATH
from .auth_store import AuthStore


def env_flag(value: str | None) -> bool:
    return (value or "").strip().lower() in ("1", "true", "yes", "on")


class Settings(BaseModel):
    base_url: str
    token: SecretStr = SecretStr("")      # rỗng được nếu có refresh token + identity (lần gọi đầu 401 ⇒ tự refresh)
    refresh_token: SecretStr | None = None
    seed: str | None = None               # dấu vân tay refresh token người dùng cấp (xem AuthStore.seed_of)
    auth_path: str = DEFAULT_AUTH_PATH
    identity: str | None = None           # HRM_IDENTITY: định danh đăng nhập, bắt buộc để refresh token (C11)
    actor_id: str | None = None           # HRM_ACTOR_ID: GUID người dùng, chỉ dùng khi /auth/me trả 403 (token ủy quyền) và khớp claim (N05)
    allow_text_confirmation: bool = False  # ALLOW_TEXT_CONFIRMATION: cho phép duyệt cổng bằng câu chữ (R04)
    complete_status_id: str | None = None  # HRM_COMPLETE_STATUS_ID: status IsComplete dùng cho cổng
    db_path: str = str(Path.home() / ".taskflow-ai" / "state.db")
    timeout: float = 30.0

    @classmethod
    def from_env(cls, env: dict | None = None) -> "Settings":
        e = os.environ if env is None else env
        if not e.get("HRM_BASE_URL"):
            raise ValueError("Thiếu biến môi trường: HRM_BASE_URL")
        auth_path = e.get("TASKFLOW_AI_AUTH") or DEFAULT_AUTH_PATH
        tok, rt, identity = e.get("HRM_TOKEN") or "", e.get("HRM_REFRESH_TOKEN") or None, e.get("HRM_IDENTITY") or None
        seed = AuthStore.seed_of(rt)
        store = AuthStore(auth_path, e["HRM_BASE_URL"])
        store.migrate_legacy(seed)          # file phẳng cũ khớp môi trường này (theo base_url/seed) ⇒ chuyển sang dạng envs
        saved = store.load()   # chỉ cặp của ĐÚNG môi trường (base_url)
        # Cặp token đã xoay vòng được dùng khi: không cấp gì qua env, hoặc refresh token env chính là hạt giống của nó.
        # Cấp refresh token MỚI (seed khác) hoặc access token tường minh ⇒ bỏ qua file.
        if saved and ((rt is None and not tok) or (rt is not None and saved.get("seed") == seed)):
            tok, rt, identity = saved.get("access") or "", saved["refresh"], identity or saved.get("identity")
            seed = seed or saved.get("seed")
        if not tok and not (rt and identity):
            raise ValueError("Thiếu biến môi trường: HRM_TOKEN (hoặc HRM_REFRESH_TOKEN + HRM_IDENTITY)")
        return cls(
            base_url=e["HRM_BASE_URL"].rstrip("/"),
            token=SecretStr(tok),
            refresh_token=SecretStr(rt) if rt else None,
            seed=seed, auth_path=auth_path,
            identity=identity,
            actor_id=e.get("HRM_ACTOR_ID") or None,
            allow_text_confirmation=env_flag(e.get("ALLOW_TEXT_CONFIRMATION")),
            complete_status_id=e.get("HRM_COMPLETE_STATUS_ID") or None,
            db_path=e.get("TASKFLOW_AI_DB") or cls.model_fields["db_path"].default,
            timeout=float(e.get("HRM_TIMEOUT", "30")),
        )
