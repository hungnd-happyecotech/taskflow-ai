"""Lưu cặp token đã xoay vòng. HRM thu hồi refresh token cũ mỗi lần refresh, nên cặp mới PHẢI được ghi bền,
nếu không lần khởi động sau sẽ mất đăng nhập. File quyền 0600, ghi nguyên tử, không bao giờ in ra."""
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import time
from collections.abc import Iterator
from pathlib import Path

DEFAULT_PATH = str(Path.home() / ".taskflow-ai" / "auth.json")


class AuthLockTimeout(TimeoutError):
    """Không lấy được khóa auth.json trong thời hạn (tiến trình khác giữ khóa quá lâu)."""


class AuthStore:
    """File dùng chung nhưng KHÓA THEO MÔI TRƯỜNG (base_url): ``{"envs": {<base_url>: {identity, access, refresh, seed}}}``.
    Token của môi trường này không bao giờ được nạp cho môi trường khác (dev/prod dùng chung ~/.taskflow-ai/auth.json).
    File định dạng cũ (phẳng, không gắn base_url) bị bỏ qua vì không biết thuộc môi trường nào."""

    def __init__(self, path: str | None = None, base_url: str | None = None):
        self.path = Path(path or DEFAULT_PATH)
        self.key = (base_url or "").strip().rstrip("/").lower()

    @staticmethod
    def seed_of(refresh: str | None) -> str | None:
        """Dấu vân tay (không đảo ngược được) của refresh token do người dùng cấp, để biết token mới hay đã xoay vòng."""
        return hashlib.sha256(refresh.encode()).hexdigest()[:16] if refresh else None

    def _read_envs(self) -> dict:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        envs = data.get("envs") if isinstance(data, dict) else None
        return envs if isinstance(envs, dict) else {}

    def load(self) -> dict | None:
        entry = self._read_envs().get(self.key)
        return entry if isinstance(entry, dict) and entry.get("refresh") else None

    @contextlib.contextmanager
    def lock(self, timeout: float = 30.0) -> Iterator[None]:
        """Khóa độc quyền liên tiến trình (fcntl.flock) trên file ``.lock`` cạnh auth.json. Hai server MCP
        (plugin + repo) dùng chung auth.json: refresh token xoay vòng nên chỉ một tiến trình được refresh một lúc."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.path.parent, 0o700)
        except OSError:
            pass
        fd = os.open(self.path.with_name(self.path.name + ".lock"), os.O_WRONLY | os.O_CREAT, 0o600)
        try:
            deadline = time.monotonic() + timeout
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise AuthLockTimeout(f"Không lấy được khóa {self.path.name}.lock sau {timeout:g}s") from None
                    time.sleep(0.05)
            yield
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

    def migrate_legacy(self, seed: str | None) -> bool:
        """File phẳng cũ (không gắn môi trường) → dạng ``envs``. Chỉ migrate khi chắc chắn thuộc môi trường này:
        ``base_url`` trong file khớp, hoặc ``seed`` khớp refresh token do người dùng cấp cho môi trường này qua env.
        Khác môi trường / không xác minh được thì để nguyên file (không đụng). Trả True nếu đã migrate."""
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        if not isinstance(data, dict) or "envs" in data or not data.get("refresh"):
            return False
        file_url = str(data.get("base_url") or "").strip().rstrip("/").lower()
        if not ((file_url and file_url == self.key) or (not file_url and seed and data.get("seed") == seed)):
            return False
        try:
            with self.lock(timeout=5.0):
                # đọc lại trong khóa: tiến trình khác có thể đã migrate/ghi dạng mới
                cur = json.loads(self.path.read_text(encoding="utf-8"))
                if not isinstance(cur, dict) or "envs" in cur:
                    return False
                self._write_envs({self.key: {k: cur.get(k) for k in ("identity", "access", "refresh", "seed")}})
        except (AuthLockTimeout, OSError, ValueError):
            return False
        return True

    def _write_envs(self, envs: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.path.parent, 0o700)
        except OSError:
            pass
        tmp = self.path.with_name(self.path.name + ".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"envs": envs}, f)
        os.replace(tmp, self.path)

    def save(self, *, identity: str | None, access: str, refresh: str | None, seed: str | None) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.path.parent, 0o700)
        except OSError:
            pass
        envs = self._read_envs()
        envs[self.key] = {"identity": identity, "access": access, "refresh": refresh, "seed": seed}
        self._write_envs(envs)
