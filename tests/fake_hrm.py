"""In-memory HRM giả dựa trên httpx.MockTransport. KHÔNG gọi mạng thật.

Token hợp lệ có dạng ``tok-<userId>``. Mọi lệnh ghi được ghi vào ``self.writes``.
"""
from __future__ import annotations

import json
import re
from typing import Any, Callable
from urllib.parse import parse_qs

import httpx

COMPLETE = "st-done"
TODO = "st-todo"
CANCELLED = "st-cancel"
STATUSES = {
    TODO: {"id": TODO, "isComplete": False, "isOutProcess": False},
    COMPLETE: {"id": COMPLETE, "isComplete": True, "isOutProcess": False},
    CANCELLED: {"id": CANCELLED, "isComplete": False, "isOutProcess": True},
}
WRITE_PATHS = ("/api/task/create", "/api/task/update-status", "/api/attachment/create",
               "/api/attachment/delete")


def ok(data: Any = None, status: int = 200) -> httpx.Response:
    return httpx.Response(status, json={"isSuccess": True, "data": data})


def fail(msg: str, status: int = 200) -> httpx.Response:
    return httpx.Response(status, json={"isSuccess": False, "message": msg})


class FakeHrm:
    def __init__(self, preview_items: list[dict] | None = None, parent_code: str = "DA001-507"):
        self.preview_items = preview_items or []
        self.tasks: dict[str, dict] = {}
        self.attachments: dict[str, dict] = {}
        self.calls: list[tuple[str, str]] = []   # (method, path) mọi request
        self.writes: list[tuple[str, str, Any]] = []
        self.seq = 0
        self.valid_tokens: set[str] | None = None
        self.refresh_calls = 0
        self.faults: list[Callable[[httpx.Request], httpx.Response | None]] = []
        self.drop_after_commit: set[str] = set()   # path -> commit rồi ném timeout
        self.template_version = 3
        self.blobs: dict[str, bytes] = {}
        self.parent_id = "parent-507"
        self.tasks[self.parent_id] = {
            "id": self.parent_id, "code": parent_code, "name": "Đầu mục", "projectId": "proj-1",
            "statusId": TODO, "assigneeId": "u-lead", "tags": "", "parentTaskId": None}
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
        return h.removeprefix("Bearer tok-")

    def view(self, t: dict) -> dict:
        st = STATUSES[t["statusId"]]
        return {**t, "status": st, "isComplete": st["isComplete"]}

    def complete(self, task_id: str, by: str) -> None:
        """Mô phỏng người dùng bấm hoàn thành trên UI."""
        self.tasks[task_id].update(statusId=COMPLETE, completedById=by)

    def tasks_with_tag(self, marker: str) -> list[dict]:
        return [t for t in self.tasks.values() if marker in (t.get("tags") or "").split(",")]

    def write_count(self, path: str | None = None) -> int:
        return len([w for w in self.writes if path is None or w[0] == path])

    # ---- handler -----------------------------------------------------
    def handle(self, req: httpx.Request) -> httpx.Response:
        path = req.url.path
        self.calls.append((req.method, path))
        for f in self.faults:
            r = f(req)
            if r is not None:
                return r
        if path == "/api/auth/refresh":
            self.refresh_calls += 1
            body = json.loads(req.content or b"{}")
            u = body.get("refreshToken", "x").removeprefix("rt-")
            if self.valid_tokens is not None:
                self.valid_tokens.add(f"tok-{u}")
            return ok({"token": f"tok-{u}", "refreshToken": f"rt-{u}"})
        user = self.user_of(req)
        if user is None or (self.valid_tokens is not None and f"tok-{user}" not in self.valid_tokens):
            return httpx.Response(401, json={"isSuccess": False, "message": "unauthorized"})
        is_write = any(path.startswith(w) for w in WRITE_PATHS)
        resp = self.route(req, path, user)
        if is_write:
            self.writes.append((next(w for w in WRITE_PATHS if path.startswith(w)), req.method, path))
            if path in self.drop_after_commit:
                self.drop_after_commit.discard(path)
                raise httpx.ReadTimeout("timeout sau commit", request=req)
        return resp

    def route(self, req: httpx.Request, path: str, user: str) -> httpx.Response:
        m = req.method
        if path == "/api/task-template/get-all" and m == "GET":
            return ok([{"id": "tpl-1", "name": "Phát triển tính năng", "version": self.template_version}])
        if path.startswith("/api/task-template/get-by-id/") and m == "GET":
            return ok({"id": "tpl-1", "name": "Phát triển tính năng", "version": self.template_version})
        if path == "/api/task-template-apply/preview" and m == "POST":
            return ok(self.preview_items)
        if path == "/api/task/create" and m == "POST":
            body = json.loads(req.content)
            if not body.get("name"):
                return fail("name required")
            self.seq += 1
            tid = f"task-{self.seq}"
            t = {"id": tid, "code": f"DA001-507-{self.seq:02d}", "statusId": TODO,
                 "projectId": "proj-1", "createdById": user, **body}
            self.tasks[tid] = t
            return ok(self.view(t))
        if path.startswith("/api/task/update-status/") and m == "PATCH":
            tid = path.rsplit("/", 1)[1]
            body = json.loads(req.content)
            if tid not in self.tasks or body["statusId"] not in STATUSES:
                return fail("not found")
            self.tasks[tid]["statusId"] = body["statusId"]
            if STATUSES[body["statusId"]]["isComplete"]:
                self.tasks[tid]["completedById"] = user
            return ok(self.view(self.tasks[tid]))
        if path.startswith("/api/task/get-by-id/") and m == "GET":
            t = self.tasks.get(path.rsplit("/", 1)[1])
            return ok(self.view(t)) if t else fail("not found")
        if path == "/api/task/get-paging" and m == "POST":
            body = json.loads(req.content)
            items = list(self.tasks.values())
            if body.get("parentTaskId"):
                items = [t for t in items if t.get("parentTaskId") == body["parentTaskId"]
                         or t["id"] == body["parentTaskId"]]
            kw = body.get("keyword")
            if kw:
                items = [t for t in items if kw in (t.get("tags") or "").split(",") or kw == t.get("code")]
            return ok({"items": [self.view(t) for t in items], "total": len(items)})
        if path == "/api/attachment/create" and m == "POST":
            text = req.content.decode("utf-8", "replace")
            fields = dict(re.findall(r'name="(\w+)"\r\n\r\n([^\r]*)\r\n', text))
            fn = re.search(r'filename="([^"]+)"', text).group(1)
            self.seq += 1
            aid = f"att-{self.seq}"
            self.attachments[aid] = {"id": aid, "fileName": fn, "entityId": fields["entityId"],
                                     "entityType": int(fields["entityType"]),
                                     "fileGroup": int(fields["fileGroup"]), "size": len(req.content)}
            self.blobs[aid] = self._file_bytes(req)
            return ok(self.attachments[aid])
        if path == "/api/attachment/get-by-entity" and m == "GET":
            q = parse_qs(req.url.query.decode())
            eid = q["entityId"][0]
            return ok([a for a in self.attachments.values() if a["entityId"] == eid])
        if path.startswith("/api/attachment/delete/") and m == "DELETE":
            self.attachments.pop(path.rsplit("/", 1)[1], None)
            return ok(True)
        return httpx.Response(404, json={"isSuccess": False, "message": f"no route {m} {path}"})


def preview_fixture() -> list[dict]:
    """Quy trình 2 cổng, 2 nhân viên: u-dev (agent/người dùng), u-ba (người khác), u-lead (duyệt)."""
    def it(tid, parent, did, name, assignee, order, day):
        return {"tempId": tid, "parentTempId": parent, "templateDetailId": did, "name": name,
                "assigneeId": assignee, "reporterId": "u-lead", "sortOrder": order,
                "startDate": f"2026-12-{day:02d}T08:00:00", "dueDate": f"2026-12-{day+1:02d}T17:00:00",
                "tags": "", "priority": 1}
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
