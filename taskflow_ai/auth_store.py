"""Lưu cặp token đã xoay vòng. HRM thu hồi refresh token cũ mỗi lần refresh, nên cặp mới PHẢI được ghi bền,
nếu không lần khởi động sau sẽ mất đăng nhập. File quyền 0600, ghi nguyên tử, không bao giờ in ra."""
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
from collections.abc import Iterator
from pathlib import Path

DEFAULT_PATH = str(Path.home() / ".taskflow-ai" / "auth.json")


class AuthStore:
    def __init__(self, path: str | None = None):
        self.path = Path(path or DEFAULT_PATH)

    @staticmethod
    def seed_of(refresh: str | None) -> str | None:
        """Dấu vân tay (không đảo ngược được) của refresh token do người dùng cấp, để biết token mới hay đã xoay vòng."""
        return hashlib.sha256(refresh.encode()).hexdigest()[:16] if refresh else None

    def load(self) -> dict | None:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) and data.get("refresh") else None

    @contextlib.contextmanager
    def lock(self) -> Iterator[None]:
        """Khóa độc quyền liên tiến trình (fcntl.flock) trên file ``.lock`` cạnh auth.json. Hai server MCP
        (plugin + repo) dùng chung auth.json: refresh token xoay vòng nên chỉ một tiến trình được refresh một lúc."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.path.parent, 0o700)
        except OSError:
            pass
        fd = os.open(self.path.with_name(self.path.name + ".lock"), os.O_WRONLY | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

    def save(self, *, identity: str | None, access: str, refresh: str | None, seed: str | None) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.path.parent, 0o700)
        except OSError:
            pass
        tmp = self.path.with_name(self.path.name + ".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"identity": identity, "access": access, "refresh": refresh, "seed": seed}, f)
        os.replace(tmp, self.path)
