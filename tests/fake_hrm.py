"""In-memory HRM giả dựa trên httpx.MockTransport. KHÔNG gọi mạng thật.

Mô phỏng ĐÚNG hợp đồng HRM thật (xem tests/contracts/*.json, kèm nguồn file:dòng bên hrm):
- Envelope camelCase ``{isSuccess, errorCode, message, data}``.
- ``GET /api/task/get-paging`` (query ``page``/``pageSize``) trả ``PagedResult``
  ``{currentPage,totalPages,pageSize,totalCount,items}``; chỉ task gốc, kèm ``subTasks``;
  ``keyword`` khớp mã/tiêu đề (KHÔNG khớp tags).
- Task dùng ``title`` (không ``name``), ``statusId`` bắt buộc hợp lệ; cờ hoàn thành nằm trong ``status``;
  ``completedById`` ở cấp ngoài (null nếu chưa có).
- ``POST /api/task/create`` nhận header ``Idempotency-Key``: cùng khóa+cùng payload ⇒ 200 trả task cũ,
  khác payload ⇒ 409.
- ``PATCH /api/task/update-status/{id}`` trả CHUỖI trong ``data``.
- ``POST /api/auth/refresh`` yêu cầu ``{identity, refreshToken}``.
- ``GET /api/auth/me`` trả GUID người dùng HRM (``id``) + ``database`` (tenant).

Token hợp lệ có dạng ``tok-<userId>[.<phần JWT tuỳ ý>]``. Mọi lệnh ghi được ghi vào ``self.writes``.
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Callable
from urllib.parse import parse_qs

import httpx

COMPLETE = "st-done"
TODO = "st-todo"
CANCELLED = "st-cancel"
TENANT = "tenant-a"
STATUSES = {
    TODO: {"id": TODO, "name": "Chưa làm", "order": 1, "isComplete": False, "isOutProcess": False},
    COMPLETE: {"id": COMPLETE, "name": "Hoàn thành", "order": 2, "isComplete": True, "isOutProcess": False},
    CANCELLED: {"id": CANCELLED, "name": "Huỷ", "order": 3, "isComplete": False, "isOutProcess": True},
}
WRITE_PATHS = ("/api/task/create", "/api/task/update-status", "/api/attachment/create",
               "/api/attachment/delete")
_HASH_FIELDS = ("title", "description", "projectId", "parentTaskId", "templateTaskId", "assigneeId", "reporterId", "statusId",
                "priority", "taskType", "startDate", "dueDate", "estimatedHours", "tags")


def ok(data: Any = None, status: int = 200) -> httpx.Response:
    return httpx.Response(status, json={"isSuccess": True, "errorCode": 0, "message": "Success", "data": data})


def fail(msg: str, status: int = 200, code: int = 0) -> httpx.Response:
    return httpx.Response(status, json={"isSuccess": False, "errorCode": code, "message": msg, "data": None})


def payload_hash(body: dict) -> str:
    canon = {k: body.get(k) for k in _HASH_FIELDS}
    # H TaskService.ComputeCreatePayloadHash (2ef7869): thêm SortOrder + TaskPositions; checklist trim tiêu đề
    canon["sortOrder"] = body.get("sortOrder")
    canon["taskPositions"] = sorted(p.get("positionId") for p in body.get("taskPositions") or [])
    canon["checklists"] = [(c.get("title") or "").strip() for c in body.get("checklists") or []]
    canon["followerIds"] = sorted(body.get("followerIds") or [])
    return hashlib.sha256(json.dumps(canon, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


class FakeHrm:
    def __init__(self, preview_items: list[dict] | None = None, parent_code: str = "DA001-507"):
        self.preview_items = preview_items or []
        self.tasks: dict[str, dict] = {}
        self.attachments: dict[str, dict] = {}
        self.calls: list[tuple[str, str]] = []   # (method, path) mọi request
        self.requests: list[dict] = []           # method, path, query, headers, body
        self.writes: list[tuple[str, str, Any]] = []
        self.seq = 0
        self.valid_tokens: set[str] | None = None
        self.refresh_calls = 0
        self.refresh_bodies: list[dict] = []
        self.idem_replays = 0
        self.status_list: list[dict] | None = None   # ghi đè status/get-all (test: không có trạng thái khởi tạo)
        self.faults: list[Callable[[httpx.Request], httpx.Response | None]] = []
        self.drop_after_commit: set[str] = set()   # path -> commit rồi ném timeout
        self.template_version = 3
        self.template_gone = False                  # True ⇒ endpoint mẫu trả 404 (T1: mẫu bị xóa sau plan_start)
        self.template_description = "Mẫu chuẩn"    # sửa mà KHÔNG bump version ⇒ test drift theo nội dung
        self.blobs: dict[str, bytes] = {}
        self.statuses: dict[str, dict] = dict(STATUSES)   # ghi đè được (test GUID thật)
        self.detail_has_version = True              # H detail thiếu version; list endpoint mới có (N04)
        self.null_status: set[str] = set()        # task id -> detail trả status=null (H có thể trả null)
        self.max_page_total: int | None = None      # test C02: ép totalPages giả
        self.parent_id = "parent-507"
        self.tasks[self.parent_id] = {
            "id": self.parent_id, "code": parent_code, "title": "Đầu mục", "projectId": "proj-1",
            "statusId": TODO, "assigneeId": "u-lead", "tags": "", "parentTaskId": None,
            "completedById": None}
        self.transport = httpx.MockTransport(self.handle)

    # ---- helpers -----------------------------------------------------
    @staticmethod
    def _file_bytes(req: httpx.Request) -> bytes:
        boundary = re.search(r"boundary=([^;]+)", req.headers["content-type"]).group(1).strip('"').encode()
        for part in req.content.split(b"--" + boundary):
            if b'name="file"' in part:
                return part.split(b"\r\n\r\n", 1)[1].removesuffix(b"\r\n")
        return b""

    def attachment_bytes(self, att_id: str) -> bytes:
        return self.blobs[att_id]

    def user_of(self, req: httpx.Request) -> str | None:
        h = req.headers.get("authorization", "")
        if not h.startswith("Bearer tok-"):
            return None
        return h.removeprefix("Bearer tok-").split(".")[0]

    def children(self, tid: str) -> list[dict]:
        return [t for t in self.tasks.values() if t.get("parentTaskId") == tid]

    def view(self, t: dict, with_subs: bool = True, kw: str | None = None) -> dict:
        """H TaskModel: status có name/isComplete/isOutProcess (hoặc null), completedDate. ``kw`` mô phỏng H
        TaskService.cs:259-268: task con phải TỰ khớp keyword, con không khớp bị loại cùng nhánh."""
        st = self.statuses[t["statusId"]]
        out = {k: v for k, v in t.items() if not k.startswith("_")}
        out.setdefault("completedById", None)
        out.setdefault("completedDate", "2026-12-01T09:00:00" if st["isComplete"] else None)
        out["status"] = None if t["id"] in self.null_status else {
            "id": st["id"], "name": st["name"], "isComplete": st["isComplete"], "isOutProcess": st["isOutProcess"]}
        if with_subs:
            kids = self.children(t["id"])
            if kw:
                kids = [c for c in kids if self._matches(c, kw)]
            out["subTasks"] = [self.view(c, kw=kw) for c in kids]
        return out

    def complete(self, task_id: str, by: str | None) -> None:
        """Mô phỏng người dùng bấm hoàn thành trên UI (by=None: dữ liệu cũ thiếu completedById)."""
        self.tasks[task_id].update(statusId=COMPLETE, completedById=by)

    def tasks_with_tag(self, marker: str) -> list[dict]:
        return [t for t in self.tasks.values() if marker in (t.get("tags") or "").split(",")]

    def template_calls(self) -> int:
        return len([c for c in self.calls if c[1].startswith("/api/task-template")])

    def write_count(self, path: str | None = None) -> int:
        return len([w for w in self.writes if path is None or w[0] == path])

    def _matches(self, t: dict, kw: str) -> bool:
        k = kw.lower()
        return k in (t.get("code") or "").lower() or k in (t.get("title") or "").lower()

    # ---- handler -----------------------------------------------------
    def handle(self, req: httpx.Request) -> httpx.Response:
        path = req.url.path
        self.calls.append((req.method, path))
        self.requests.append({"method": req.method, "path": path,
                              "query": {k: v[0] for k, v in parse_qs(req.url.query.decode()).items()},
                              "headers": dict(req.headers), "body": req.content})
        for f in self.faults:
            r = f(req)
            if r is not None:
                return r
        if path == "/api/auth/refresh":
            self.refresh_calls += 1
            body = json.loads(req.content or b"{}")
            self.refresh_bodies.append(body)
            if not body.get("identity") or not body.get("refreshToken"):
                return httpx.Response(400, json={"errors": {"Identity": ["required"]}})
            u = body["refreshToken"].removeprefix("rt-")
            if self.valid_tokens is not None:
                self.valid_tokens.add(f"tok-{u}")
            return ok({"token": f"tok-{u}", "refreshToken": f"rt-{u}"})
        user = self.user_of(req)
        if user is None or (self.valid_tokens is not None and f"tok-{user}" not in self.valid_tokens):
            return httpx.Response(401, json={"isSuccess": False, "message": "unauthorized"})
        if self.template_gone and path.startswith("/api/task-template"):   # mẫu bị xóa/đổi: mọi endpoint mẫu 404
            return httpx.Response(404, json={"isSuccess": False, "message": "template not found"})
        is_write = any(path.startswith(w) for w in WRITE_PATHS)
        resp = self.route(req, path, user)
        if is_write:
            self.writes.append((next(w for w in WRITE_PATHS if path.startswith(w)), req.method, path))
            if path in self.drop_after_commit:
                self.drop_after_commit.discard(path)
                raise httpx.ReadTimeout("timeout sau commit", request=req)
        return resp

    def _create(self, req: httpx.Request, user: str) -> httpx.Response:
        body = json.loads(req.content)
        key = (req.headers.get("idempotency-key") or body.get("clientRequestKey") or "").strip() or None
        if key and len(key) > 200:
            return fail("Idempotency-Key tối đa 200 ký tự", 400, 400)
        if not body.get("title"):
            return fail("Tiêu đề công việc bắt buộc", 400)
        if body.get("statusId") not in self.statuses:
            return fail("StatusId không hợp lệ", 400)
        if body.get("templateTaskId"):                 # H TaskGroupQueryExtensions.ValidateTemplateTask (TaskService.cs:937)
            grp = self.tasks.get(body["templateTaskId"])
            if body.get("parentTaskId"):
                return fail("Công việc con không thể thuộc nhóm công việc", 400)
            if not grp:
                return fail("Nhóm công việc không tồn tại", 400)
            if grp.get("parentTaskId"):
                return fail("Nhóm công việc phải là công việc gốc", 400)
        h = payload_hash(body)
        if key:
            prior = next((t for t in self.tasks.values() if t.get("_key") == key), None)
            if prior:
                if prior["_hash"] != h:
                    return fail("Idempotency-Key đã được dùng với payload khác.", 409, 409)
                self.idem_replays += 1
                return ok(self.view(prior))
        self.seq += 1
        tid = f"task-{self.seq}"
        parent = self.tasks.get(body.get("parentTaskId") or "")
        # H BuildSubTaskTree: mã con = mã cha + 2 chữ số
        code = f"{parent['code']}{len(self.children(parent['id'])) + 1:02d}" if parent else f"DA001-507-{self.seq:02d}"
        t = {"id": tid, "code": code, "projectId": "proj-1", "createdById": user,
             "completedById": None, **{k: v for k, v in body.items() if k != "clientRequestKey"}}
        if self.statuses[t["statusId"]]["isComplete"]:  # H TaskService.cs:958-971: đóng dấu actor khi tạo ở status complete
            t["completedById"] = user
        if "checklists" in t:                          # H TaskService.cs:1105-1119: tự đánh thứ tự 0-based theo mảng
            t["checklists"] = [{**c, "sortOrder": i} for i, c in enumerate(t["checklists"])]
        if key:
            t["_key"], t["_hash"] = key, h
        self.tasks[tid] = t
        if getattr(self, "create_echo", False):        # H TaskService.cs:1104-1159: lần tạo ĐẦU trả bản echo của request
            echo = {k: v for k, v in t.items() if not k.startswith("_") and k not in ("completedById",)}
            echo.update(status=None, completedById=None, completedDate=None)
            return ok(echo)
        return ok(self.view(t))

    def _paging(self, q: dict[str, str]) -> httpx.Response:
        page, size = int(q.get("page", 1)), int(q.get("pageSize", 20))
        parent = q.get("parentTaskId")
        kw = q.get("keyword")
        if parent:
            items = self.children(parent)
            if kw:
                items = [t for t in items if self._matches(t, kw)]
        else:
            items = [t for t in self.tasks.values() if not self._is_child(t)]
            if kw:                                      # H: keyword lên task GỐC; cây con lọc lại theo keyword
                items = [t for t in items if self._matches(t, kw)]
        total = len(items)
        pages = total // size + (1 if total % size else 0)
        if self.max_page_total is not None:
            pages = self.max_page_total
        chunk = items[(page - 1) * size: page * size]
        return ok({"currentPage": page, "totalPages": pages, "pageSize": size, "totalCount": total,
                   "items": [self.view(t, kw=kw) for t in chunk]})

    def _is_child(self, t: dict) -> bool:
        return bool(t.get("parentTaskId")) and t["parentTaskId"] in self.tasks

    def route(self, req: httpx.Request, path: str, user: str) -> httpx.Response:
        m = req.method
        if path == "/api/auth/me" and m == "GET":
            return ok({"id": user, "userName": user, "fullName": f"Người dùng {user}", "database": TENANT,
                       "ssoId": f"sso-{user}", "role": "User", "isRootAdmin": False})
        if path == "/api/task-template/get-all" and m == "GET":
            return ok([{"id": "tpl-1", "name": "Phát triển tính năng", "version": self.template_version}])
        if path.startswith("/api/task-template/get-by-id/") and m == "GET":
            d = {"id": "tpl-1", "name": "Phát triển tính năng", "description": self.template_description,
                 "canManage": user == "u-lead"}           # H TaskTemplateService.cs:124-152: phụ thuộc người gọi
            if self.detail_has_version:
                d["version"] = self.template_version
            return ok(d)
        if path == "/api/task-template-apply/preview" and m == "POST":
            return ok(self.preview_items)
        if path == "/api/task/status/get-all" and m == "GET":
            return ok(self.status_list if self.status_list is not None else list(self.statuses.values()))
        if path == "/api/task/create" and m == "POST":
            return self._create(req, user)
        if path.startswith("/api/task/update-status/") and m == "PATCH":
            tid = path.rsplit("/", 1)[1]
            body = json.loads(req.content)
            if tid not in self.tasks or body["statusId"] not in self.statuses:
                return fail("not found", 400)
            self.tasks[tid]["statusId"] = body["statusId"]
            if self.statuses[body["statusId"]]["isComplete"]:
                self.tasks[tid]["completedById"] = user
            return ok("Cập nhật trạng thái thành công")
        if path.startswith("/api/task/get-by-id/") and m == "GET":
            t = self.tasks.get(path.rsplit("/", 1)[1])
            return ok(self.view(t)) if t else fail("not found", 404)
        if path == "/api/task/get-paging" and m == "GET":
            return self._paging({k: v[0] for k, v in parse_qs(req.url.query.decode()).items()})
        if path == "/api/attachment/create" and m == "POST":
            text = req.content.decode("utf-8", "replace")
            fields = dict(re.findall(r'name="(\w+)"\r\n\r\n([^\r]*)\r\n', text))
            fn = re.search(r'filename="([^"]+)"', text).group(1)
            self.seq += 1
            aid = f"att-{self.seq}"
            self.attachments[aid] = {"id": aid, "fileName": fn, "entityId": fields["entityId"],
                                     "entityType": int(fields["entityType"]),
                                     "fileGroup": int(fields["fileGroup"]), "size": len(req.content),
                                     "isDeleted": False}
            self.blobs[aid] = self._file_bytes(req)
            return ok(self.attachments[aid])
        if path == "/api/attachment/get-by-entity" and m == "GET":
            q = parse_qs(req.url.query.decode())
            eid, et, fg = q["entityId"][0], int(q["entityType"][0]), int(q["fileGroup"][0])
            return ok([a for a in self.attachments.values() if a["entityId"] == eid and a["entityType"] == et
                       and a["fileGroup"] == fg and not a.get("isDeleted")])
        if path.startswith("/api/attachment/delete/") and m == "DELETE":
            self.attachments.pop(path.rsplit("/", 1)[1], None)
            return ok(True)
        return httpx.Response(404, json={"isSuccess": False, "message": f"no route {m} {path}"})


def preview_fixture() -> list[dict]:
    """Quy trình 2 cổng, 2 nhân viên: u-dev (agent/người dùng), u-ba (người khác), u-lead (duyệt).
    Khóa theo ``TaskApplyItem`` của HRM (tests/contracts/preview_item.json)."""
    def it(tid, parent, did, title, assignee, order, day):
        return {"tempId": tid, "parentTempId": parent, "templateDetailId": did, "title": title,
                "description": f"Mô tả {did}", "priority": 1, "taskType": 1, "radius": 0,
                "startDate": f"2026-12-{day:02d}T08:00:00", "dueDate": f"2026-12-{day+1:02d}T17:00:00",
                "estimatedHours": 4.5, "sortOrder": order, "tags": "", "assigneeId": assignee,
                "assigneeName": f"Tên {assignee}", "reporterId": "u-lead", "reporterName": "Tên u-lead",
                "statusId": TODO, "positionIds": ["pos-1"] if did == "d1" else [],
                "followerIds": ["u-ba"] if did == "d1" else [],
                "checklistTitles": ["Kiểm tra A", "Kiểm tra B"] if did == "d1" else None}
    return [
        it("t1", None, "d1", "Việc 1: Phân tích", "u-dev", 1, 1),
        it("t1a", "t1", "d1a", "Soạn đặc tả", "u-dev", 1, 1),
        it("t1g", "t1", "d1g", "Cổng 1: Duyệt phân tích", "u-lead", 2, 2),
        it("t2", None, "d2", "Việc 2: Phát triển", "u-dev", 2, 3),
        it("t2a", "t2", "d2a", "Cài đặt", "u-dev", 1, 3),
        it("t3", None, "d3", "Việc 3: Kiểm thử (BA)", "u-ba", 3, 5),
        it("t4", None, "d4", "Việc 4: Nghiệm thu", "u-dev", 4, 8),
        it("t4g", "t4", "d4g", "Cổng 2: Duyệt nghiệm thu", "u-lead", 1, 9),
    ]
