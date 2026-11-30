"""HrmClient: httpx đồng bộ cho đúng các endpoint HRM đã khảo sát.

Quy tắc retry (có kiểm soát):
- GET/PATCH/DELETE (idempotent) + 5xx/lỗi mạng => retry có backoff, tối đa ``max_retries``.
- 429 => retry mọi phương thức (yêu cầu bị từ chối, chưa thực thi).
- POST ghi (task/create, attachment/create) gặp 5xx/timeout => KHÔNG retry mù, ném
  ``AmbiguousWriteError`` để planner đối soát theo marker (tránh tạo trùng).
- 401 => refresh một lần (nếu có refresh token) rồi gửi lại.
- HTTP 200 + isSuccess:false => ``HrmApiError``.
Token không bao giờ vào log / thông báo lỗi.
"""
from __future__ import annotations

import base64
import json
import logging
import time
from typing import Any, Callable

import httpx

log = logging.getLogger("taskflow_ai.client")

_JWT_USER_CLAIMS = ("nameid", "sub", "userId",
                    "http://schemas.xmlsoap.org/ws/2005/05/identity/claims/nameidentifier")


class HrmError(Exception):
    pass


class HrmApiError(HrmError):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


class HrmAuthError(HrmError):
    """Token hết hạn/không hợp lệ và không refresh được: cần đăng nhập lại."""


class AmbiguousWriteError(HrmError):
    """Lệnh ghi có thể đã commit phía HRM nhưng ta không biết kết quả."""


class WriteBlocked(HrmError):
    """Dry-run: bị chặn gọi endpoint ghi."""


def _jwt_user(token: str) -> str | None:
    try:
        seg = token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(seg + "=" * (-len(seg) % 4)))
    except Exception:
        return None
    for k in _JWT_USER_CLAIMS:
        if claims.get(k):
            return str(claims[k])
    return None


class HrmClient:
    def __init__(self, base_url: str, token: str, *, refresh_token: str | None = None,
                 transport: httpx.BaseTransport | None = None, max_retries: int = 3,
                 timeout: float = 30.0, sleep: Callable[[float], None] = time.sleep,
                 user_id: str | None = None):
        self._token = token
        self._refresh = refresh_token
        self._max = max_retries
        self._sleep = sleep
        self._http = httpx.Client(base_url=base_url.rstrip("/"), transport=transport, timeout=timeout)
        self.current_user_id = user_id or _jwt_user(token)

    # ---- lõi ----------------------------------------------------------
    def _request(self, method: str, path: str, *, write: bool = False, refreshed: bool = False,
                 **kw: Any) -> Any:
        idempotent = not (write and method == "POST")
        attempt = 0
        while True:
            try:
                resp = self._http.request(method, path, headers={"Authorization": f"Bearer {self._token}"}, **kw)
            except httpx.TransportError as e:
                if not idempotent:
                    raise AmbiguousWriteError(f"{method} {path}: {type(e).__name__}") from None
                if attempt >= self._max:
                    raise HrmApiError(f"{method} {path}: {type(e).__name__}") from None
                attempt += 1
                self._sleep(min(2 ** attempt * 0.2, 5))
                continue
            st = resp.status_code
            if st == 401:
                if self._refresh and not refreshed:
                    self._do_refresh()
                    return self._request(method, path, write=write, refreshed=True, **kw)
                raise HrmAuthError("Token HRM hết hạn hoặc không hợp lệ; cần đăng nhập lại")
            if st == 429 and attempt < self._max:
                attempt += 1
                try:
                    wait = float(resp.headers.get("retry-after", "1"))
                except ValueError:
                    wait = 1.0
                self._sleep(min(wait, 30))
                continue
            if st >= 500:
                if not idempotent:
                    raise AmbiguousWriteError(f"{method} {path}: HTTP {st}")
                if attempt < self._max:
                    attempt += 1
                    self._sleep(min(2 ** attempt * 0.2, 5))
                    continue
                raise HrmApiError(f"{method} {path}: HTTP {st}", st)
            return self._unwrap(method, path, resp)

    @staticmethod
    def _unwrap(method: str, path: str, resp: httpx.Response) -> Any:
        try:
            body = resp.json()
        except ValueError:
            body = None
        if resp.status_code >= 400:
            msg = body.get("message") if isinstance(body, dict) else None
            raise HrmApiError(f"{method} {path}: HTTP {resp.status_code} {msg or ''}".strip(), resp.status_code)
        if isinstance(body, dict) and "isSuccess" in body:
            if not body["isSuccess"]:
                raise HrmApiError(f"{method} {path}: {body.get('message') or 'isSuccess=false'}", resp.status_code)
            return body.get("data")
        return body

    def _do_refresh(self) -> None:
        resp = self._http.post("/api/auth/refresh", json={"token": self._token, "refreshToken": self._refresh})
        if resp.status_code != 200:
            raise HrmAuthError("Không refresh được token; cần đăng nhập lại")
        data = self._unwrap("POST", "/api/auth/refresh", resp) or {}
        self._token = data.get("token") or data.get("accessToken") or self._token
        self._refresh = data.get("refreshToken") or self._refresh
        self.current_user_id = self.current_user_id or _jwt_user(self._token)

    # ---- template (đọc) ----------------------------------------------
    def template_get_all(self, keyword: str | None = None) -> list[dict]:
        return self._request("GET", "/api/task-template/get-all", params={"keyword": keyword} if keyword else None)

    def template_get_by_id(self, template_id: str) -> dict:
        return self._request("GET", f"/api/task-template/get-by-id/{template_id}")

    def template_apply_preview(self, template_id: str, apply_date: str, **exclude: bool) -> list[dict]:
        """POST nhưng chỉ đọc (không ghi HRM)."""
        return self._request("POST", "/api/task-template-apply/preview",
                             json={"templateId": template_id, "applyDate": apply_date, **exclude})

    # ---- task ---------------------------------------------------------
    def task_create(self, payload: dict) -> dict:
        return self._request("POST", "/api/task/create", write=True, json=payload)

    def task_update_status(self, task_id: str, status_id: str) -> dict:
        return self._request("PATCH", f"/api/task/update-status/{task_id}", write=True,
                             json={"statusId": status_id})

    def task_get_by_id(self, task_id: str) -> dict:
        return self._request("GET", f"/api/task/get-by-id/{task_id}")

    def task_get_paging(self, *, parent_task_id: str | None = None, keyword: str | None = None,
                        page_index: int = 1, page_size: int = 100) -> list[dict]:
        body = {"parentTaskId": parent_task_id, "keyword": keyword, "pageIndex": page_index, "pageSize": page_size}
        data = self._request("POST", "/api/task/get-paging", json=body)
        return data.get("items", []) if isinstance(data, dict) else (data or [])

    # ---- attachment ---------------------------------------------------
    def attachment_create(self, entity_type: int, entity_id: str, file_group: int, filename: str,
                          content: bytes, content_type: str = "application/octet-stream") -> dict:
        return self._request(
            "POST", "/api/attachment/create", write=True,
            data={"entityType": str(entity_type), "entityId": entity_id, "fileGroup": str(file_group)},
            files={"file": (filename, content, content_type)})

    def attachment_get_by_entity(self, entity_type: int, entity_id: str, file_group: int) -> list[dict]:
        return self._request("GET", "/api/attachment/get-by-entity",
                             params={"entityType": entity_type, "entityId": entity_id, "fileGroup": file_group}) or []

    def attachment_delete(self, attachment_id: str) -> Any:
        return self._request("DELETE", f"/api/attachment/delete/{attachment_id}", write=True)


class ReadOnlyClient:
    """Bọc client cho dry-run: đọc thì chuyển tiếp, ghi thì ném WriteBlocked."""
    _WRITES = {"task_create", "task_update_status", "attachment_create", "attachment_delete"}

    def __init__(self, inner: HrmClient):
        self._inner = inner

    def __getattr__(self, name: str):
        if name in self._WRITES:
            def blocked(*a, **k):
                raise WriteBlocked(f"dry-run: chặn {name}")
            return blocked
        return getattr(self._inner, name)
