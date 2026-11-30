"""HrmClient: httpx đồng bộ cho đúng các endpoint HRM đã khảo sát.

Quy tắc retry (có kiểm soát):
- GET/PATCH/DELETE (idempotent) + 5xx/lỗi mạng => retry có backoff, tối đa ``max_retries``.
- 429 => retry mọi phương thức (yêu cầu bị từ chối, chưa thực thi).
- POST ghi (task/create, attachment/create) gặp 5xx/timeout => KHÔNG retry mù, ném
  ``AmbiguousWriteError``; planner đối soát bằng cách gửi LẠI cùng ``Idempotency-Key`` (HRM trả task cũ,
  không tạo trùng).
- 401 => refresh một lần (cần refresh token + ``identity``) rồi gửi lại; refresh body = ``{identity, refreshToken}``.
- HTTP 200 + isSuccess:false => ``HrmApiError``. Thông báo lỗi từ HRM luôn qua ``redact`` (che token/mật khẩu).
- Actor = GUID người dùng HRM lấy từ ``GET /api/auth/me`` (không dùng ``sub`` thô của JWT), tra lại khi đổi token.
Token không bao giờ vào log / thông báo lỗi.
"""
from __future__ import annotations

import logging
import time
from typing import Any, Callable

import httpx

from .safety import redact, safe_filename

log = logging.getLogger("taskflow_ai.client")

MAX_PAGES = 500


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


class HrmClient:
    def __init__(self, base_url: str, token: str, *, refresh_token: str | None = None,
                 identity: str | None = None,
                 transport: httpx.BaseTransport | None = None, max_retries: int = 3,
                 timeout: float = 30.0, sleep: Callable[[float], None] = time.sleep):
        self._token = token
        self._refresh = refresh_token
        self._identity = identity
        self._max = max_retries
        self._sleep = sleep
        self._http = httpx.Client(base_url=base_url.rstrip("/"), transport=transport, timeout=timeout)
        self._me: dict | None = None

    # ---- danh tính (C13) ----------------------------------------------
    def me(self) -> dict:
        """``GET /api/auth/me``: GUID người dùng HRM + tenant (``database``). Cache theo token hiện tại."""
        if self._me is None:
            data = self._request("GET", "/api/auth/me")
            if not isinstance(data, dict) or not data.get("id"):
                raise HrmAuthError("HRM /auth/me không trả danh tính người dùng; cần đăng nhập lại")
            self._me = data
        return self._me

    @property
    def current_user_id(self) -> str:
        return str(self.me()["id"])

    @property
    def tenant(self) -> str:
        return str(self.me().get("database") or "default")

    # ---- lõi ----------------------------------------------------------
    def _request(self, method: str, path: str, *, write: bool = False, refreshed: bool = False,
                 headers: dict | None = None, **kw: Any) -> Any:
        idempotent = not (write and method == "POST")
        attempt = 0
        while True:
            try:
                resp = self._http.request(method, path, headers={"Authorization": f"Bearer {self._token}",
                                                                 **(headers or {})}, **kw)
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
                if self._refresh and self._identity and not refreshed:
                    self._do_refresh()
                    return self._request(method, path, write=write, refreshed=True, headers=headers, **kw)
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
            raise HrmApiError(redact(f"{method} {path}: HTTP {resp.status_code} {msg or ''}".strip()),
                              resp.status_code)
        if isinstance(body, dict) and "isSuccess" in body:
            if not body["isSuccess"]:
                raise HrmApiError(redact(f"{method} {path}: {body.get('message') or 'isSuccess=false'}"),
                                  int(body.get("errorCode") or resp.status_code))
            return body.get("data")
        return body

    def _do_refresh(self) -> None:
        # HRM yêu cầu {identity, refreshToken} (cả hai [Required]); không gửi access token cũ.
        resp = self._http.post("/api/auth/refresh", json={"identity": self._identity, "refreshToken": self._refresh})
        if resp.status_code != 200:
            raise HrmAuthError("Không refresh được token; cần đăng nhập lại")
        data = self._unwrap("POST", "/api/auth/refresh", resp) or {}
        self._token = data.get("token") or data.get("accessToken") or self._token
        self._refresh = data.get("refreshToken") or self._refresh
        self._me = None                      # token đổi ⇒ tra lại danh tính từ /auth/me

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
    def task_create(self, payload: dict, idempotency_key: str | None = None) -> dict:
        """POST /api/task/create. Có ``idempotency_key`` ⇒ header ``Idempotency-Key`` (HRM: replay 200 / xung đột 409)."""
        hdr = {"Idempotency-Key": idempotency_key} if idempotency_key else None
        return self._request("POST", "/api/task/create", write=True, json=payload, headers=hdr)

    def task_update_status(self, task_id: str, status_id: str) -> str:
        """HRM trả CHUỖI thông báo trong ``data`` (không phải task): luôn ``task_get_by_id`` lại để xác minh."""
        return self._request("PATCH", f"/api/task/update-status/{task_id}", write=True,
                             json={"statusId": status_id})

    def task_get_by_id(self, task_id: str) -> dict:
        return self._request("GET", f"/api/task/get-by-id/{task_id}")

    def task_status_get_all(self) -> list[dict]:
        return self._request("GET", "/api/task/status/get-all") or []

    def task_get_paging(self, *, parent_task_id: str | None = None, keyword: str | None = None,
                        page: int = 1, page_size: int = 100) -> dict:
        """GET + query. Trả ``PagedResult`` nguyên vẹn: currentPage/totalPages/pageSize/totalCount/items."""
        q: dict[str, Any] = {"page": page, "pageSize": page_size}
        if parent_task_id:
            q["parentTaskId"] = parent_task_id
        if keyword:
            q["keyword"] = keyword
        data = self._request("GET", "/api/task/get-paging", params=q)
        if not isinstance(data, dict) or "items" not in data:
            raise HrmApiError("get-paging: phản hồi không đúng hợp đồng PagedResult")
        return data

    def task_iter_paging(self, *, parent_task_id: str | None = None, keyword: str | None = None,
                         page_size: int = 100):
        """Duyệt ĐỦ mọi trang theo ``totalPages``."""
        page = 1
        while page <= MAX_PAGES:
            data = self.task_get_paging(parent_task_id=parent_task_id, keyword=keyword, page=page, page_size=page_size)
            yield from data.get("items") or []
            if page >= int(data.get("totalPages") or 0):
                return
            page += 1

    def task_find_by_code(self, code: str, page_size: int = 100) -> dict | None:
        """Tra chính xác theo mã: duyệt mọi trang của keyword=code, khớp ``code`` ở task gốc hoặc trong ``subTasks``
        (đầu mục có thể nằm dưới task khác), rồi ``get-by-id`` để lấy bản ghi đầy đủ."""
        def walk(items):
            for t in items or []:
                if t.get("code") == code:
                    return t
                hit = walk(t.get("subTasks"))
                if hit:
                    return hit
            return None
        for item in self.task_iter_paging(keyword=code, page_size=page_size):
            hit = walk([item])
            if hit:
                return self.task_get_by_id(hit["id"])
        return None

    def task_children(self, task_id: str) -> list[dict]:
        """Con trực tiếp của task, lấy từ ``subTasks`` của get-by-id (lookup chính xác theo ID cha)."""
        return (self.task_get_by_id(task_id) or {}).get("subTasks") or []

    # ---- attachment ---------------------------------------------------
    def attachment_create(self, entity_type: int, entity_id: str, file_group: int, filename: str,
                          content: bytes, content_type: str = "application/octet-stream") -> dict:
        return self._request(
            "POST", "/api/attachment/create", write=True,
            data={"entityType": str(entity_type), "entityId": entity_id, "fileGroup": str(file_group)},
            files={"file": (safe_filename(filename), content, content_type)})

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
