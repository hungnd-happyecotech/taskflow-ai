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

import base64
import contextlib
import json
import logging
import time
import uuid
from typing import Any, Callable, ContextManager

import httpx

from .auth_store import AuthLockTimeout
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
                 identity: str | None = None, actor_id: str | None = None,
                 transport: httpx.BaseTransport | None = None, max_retries: int = 3,
                 timeout: float = 30.0, sleep: Callable[[float], None] = time.sleep,
                 on_tokens: Callable[[str, str | None], None] | None = None,
                 refresh_lock: Callable[[], ContextManager[Any]] | None = None,
                 reload_tokens: Callable[[], tuple[str, str | None] | None] | None = None):
        # refresh_lock: khóa liên tiến trình bao quanh refresh; reload_tokens: đọc lại cặp token mới nhất đã lưu (trong khóa)
        self._refresh_lock = refresh_lock
        self._reload_tokens = reload_tokens
        self._on_tokens = on_tokens         # gọi sau mỗi lần refresh thành công: HRM xoay vòng refresh token ⇒ phải ghi bền
        self._token = token
        self._refresh = refresh_token
        self._identity = identity
        self._max = max_retries
        self._sleep = sleep
        self._http = httpx.Client(base_url=base_url.rstrip("/"), transport=transport, timeout=timeout)
        self._me: dict | None = None
        self._actor_id = actor_id
        self._bound: tuple[str, str] | None = None     # (actor, tenant) đã gắn; sau refresh phải khớp (N06)

    # ---- danh tính (C13) ----------------------------------------------
    def me(self) -> dict:
        """``GET /api/auth/me``: GUID người dùng HRM + tenant (``database``). Cache theo token hiện tại.
        Lần đầu gắn (actor, tenant); lần tra lại sau refresh phải trùng, nếu khác ⇒ ``HrmAuthError`` (N06)."""
        if self._me is None:
            try:
                data = self._request("GET", "/api/auth/me")
            except HrmApiError as e:
                if e.status != 403:
                    raise
                data = self._delegated_me()               # N05: token ủy quyền bị filter chặn /auth/me
            if not isinstance(data, dict) or not data.get("id"):
                raise HrmAuthError("HRM /auth/me không trả danh tính người dùng; cần đăng nhập lại")
            ident = (str(data["id"]).lower(), str(data.get("database") or "default"))
            if self._bound is not None and ident != self._bound:
                raise HrmAuthError("Sau khi refresh, token thuộc actor/tenant KHÁC với actor đã gắn của phiên này; "
                                   "dừng, không phát lại lệnh ghi. Kiểm tra HRM_TOKEN/HRM_REFRESH_TOKEN cùng một người dùng")
            self._bound = ident
            self._me = data
        return self._me

    _ACTOR_CLAIMS = ("sub", "nameid", "uid", "userId", "user_id", "id",
                     "http://schemas.xmlsoap.org/ws/2005/05/identity/claims/nameidentifier")
    _TENANT_CLAIMS = ("database", "tenant", "tenantId", "db")

    def _token_claims(self) -> dict:
        parts = self._token.split(".")
        if len(parts) != 3:
            return {}
        try:
            raw = base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4))
            data = json.loads(raw)
        except (ValueError, UnicodeDecodeError):
            return {}
        return data if isinstance(data, dict) else {}

    def _delegated_me(self) -> dict:
        """GET /auth/me trả 403 (HRM DelegationGuardFilter chặn token ủy quyền). Chỉ dùng actor cấu hình
        ``HRM_ACTOR_ID`` khi nó là GUID VÀ khớp claim người dùng trong chính token; ngược lại báo lỗi hướng dẫn."""
        hint = ("HRM /auth/me trả 403: token có vẻ là token ủy quyền (delegated) nên không đọc được danh tính. "
                "Dùng token HRM thường, hoặc đặt HRM_ACTOR_ID=<GUID người dùng> khớp claim của token")
        if not self._actor_id:
            raise HrmAuthError(hint)
        try:
            actor = str(uuid.UUID(self._actor_id))
        except ValueError:
            raise HrmAuthError(f"HRM_ACTOR_ID không phải GUID hợp lệ. {hint}") from None
        claims = self._token_claims()
        claimed = next((str(claims[k]) for k in self._ACTOR_CLAIMS if claims.get(k)), None)
        if not claimed or claimed.lower() != actor:
            raise HrmAuthError(f"HRM_ACTOR_ID không khớp/không kiểm chứng được bằng claim của token. {hint}")
        tenant = next((str(claims[k]) for k in self._TENANT_CLAIMS if claims.get(k)), "default")
        return {"id": actor, "database": tenant}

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
        if not self._token and not refreshed:          # chưa có access token (chỉ có refresh token): refresh TRƯỚC, không gửi "Bearer " rỗng
            if not (self._refresh and self._identity):
                raise HrmAuthError("Thiếu access token và không có refresh token + identity; cần đăng nhập lại")
            self._do_refresh()
            if path != "/api/auth/me":
                self.me()
            refreshed = True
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
                    if path != "/api/auth/me":            # N06: kiểm lại actor+tenant TRƯỚC khi phát lại request
                        self.me()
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
        try:
            with (self._refresh_lock() if self._refresh_lock else contextlib.nullcontext()):
                self._refresh_in_lock()
        except AuthLockTimeout:
            raise HrmAuthError("Không lấy được khóa refresh token (tiến trình khác giữ quá lâu); thử lại sau") from None

    def _refresh_in_lock(self) -> None:
        if self._reload_tokens:
            cur = self._reload_tokens()
            if cur and cur[1] and cur[1] != self._refresh:
                # tiến trình khác (server MCP kia) đã xoay token trong lúc ta chờ khóa ⇒ nạp cặp mới, KHÔNG refresh nữa
                self._token = cur[0] or self._token
                self._refresh = cur[1]
                self._me = None
                return
        self._refresh_locked()

    def _refresh_locked(self) -> None:
        # HRM yêu cầu {identity, refreshToken} (cả hai [Required]); không gửi access token cũ.
        resp = self._http.post("/api/auth/refresh", json={"identity": self._identity, "refreshToken": self._refresh})
        if resp.status_code != 200:
            raise HrmAuthError("Không refresh được token; cần đăng nhập lại")
        data = self._unwrap("POST", "/api/auth/refresh", resp) or {}
        self._token = data.get("token") or data.get("accessToken") or self._token
        self._refresh = data.get("refreshToken") or self._refresh
        self._me = None                      # token đổi ⇒ tra lại danh tính từ /auth/me
        if self._on_tokens:                  # ghi bền TRƯỚC khi dùng token mới: mất cặp này là mất đăng nhập
            self._on_tokens(self._token, self._refresh)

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
        data = self._request("GET", f"/api/task/get-by-id/{task_id}")
        if not isinstance(data, dict):                 # data=null / body 200 không phải object ⇒ lỗi rõ ràng, không AttributeError
            raise HrmApiError(f"GET /api/task/get-by-id/{task_id}: phản hồi không phải object công việc", 502)
        return data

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
        """Duyệt ĐỦ mọi trang theo ``totalPages``. Chạm trần ``MAX_PAGES`` mà HRM còn trang ⇒ LỖI rõ ràng (C02),
        không lặng lẽ kết luận "không tìm thấy"."""
        page = 1
        while page <= MAX_PAGES:
            data = self.task_get_paging(parent_task_id=parent_task_id, keyword=keyword, page=page, page_size=page_size)
            yield from data.get("items") or []
            if page >= int(data.get("totalPages") or 0):
                return
            page += 1
        raise HrmApiError(f"get-paging: vượt MAX_PAGES={MAX_PAGES} trang mà HRM vẫn còn trang; kết quả không đầy đủ, "
                          f"từ chối kết luận (thu hẹp keyword hoặc tăng page_size)")

    @staticmethod
    def _walk_code(items, code: str):
        for t in items or []:
            if t.get("code") == code:
                return t
            hit = HrmClient._walk_code(t.get("subTasks"), code)
            if hit:
                return hit
        return None

    def _descend_to_code(self, node_id: str, code: str) -> dict | None:
        """Đi xuống từ task cha bằng get-by-id (``subTasks``), đệ quy theo tiền tố mã (mã con = mã cha + 2 ký tự)."""
        node = self.task_get_by_id(node_id) or {}
        hit = self._walk_code(node.get("subTasks"), code)
        if hit:
            return self.task_get_by_id(hit["id"])
        for child in node.get("subTasks") or []:
            c = child.get("code") or ""
            if c and code.startswith(c) and len(code) > len(c):
                return self._descend_to_code(child["id"], code)
        return None

    def task_find_by_code(self, code: str, page_size: int = 100) -> dict | None:
        """Tra chính xác theo mã. HRM lọc keyword lên task GỐC rồi lọc lại con (TaskService.cs:151-164,259-268,
        434-450) nên mã con/cháu KHÔNG tìm được bằng keyword=mã đó. Cách làm: (1) keyword=code, khớp ở task gốc hoặc
        ``subTasks``; (2) nếu chưa thấy, lần lượt thử tổ tiên (bỏ 2 ký tự cuối mỗi lần) làm task gốc rồi đọc
        ``subTasks`` bằng get-by-id (đệ quy). Kết quả luôn là ``get-by-id`` đầy đủ."""
        for item in self.task_iter_paging(keyword=code, page_size=page_size):
            hit = self._walk_code([item], code)
            if hit:
                return self.task_get_by_id(hit["id"])
        for cut in range(len(code) - 2, 2, -2):
            prefix = code[:cut]
            for root in self.task_iter_paging(keyword=prefix, page_size=page_size):
                if root.get("code") == prefix:
                    return self._descend_to_code(root["id"], code)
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
