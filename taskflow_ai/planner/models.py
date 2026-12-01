from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Literal

from pydantic import BaseModel, Field

GATE_RE = re.compile(r"(?i)\b(?:cổng|cong|gate)\s*(\d+)")
# Việc 'Phê duyệt …' (không phải Cổng): sau Cổng 1 được tạo, và việc sau nó chỉ được tạo khi nó hoàn thành.
APPROVAL_RE = re.compile(r"(?i)\b(?:phê\s*duyệt|phe\s*duyet|approval|approve)\b")


class Issue(BaseModel):
    level: Literal["error", "warning"]
    code: str
    message: str


class PlanStep(BaseModel):
    step_id: str                      # templateDetailId (ổn định giữa các lần preview)
    parent_step_id: str | None = None
    root_index: int
    name: str
    assignee_id: str | None = None
    reporter_id: str | None = None
    start: str | None = None
    due: str | None = None
    sort_order: int = 0
    is_gate: bool = False
    gate_no: int | None = None
    is_approval: bool = False         # việc gốc 'Phê duyệt …' (không phải Cổng): chặn việc sau tới khi hoàn thành
    priority: int | None = None
    tags: str = ""
    # Trường lấy từ preview (TaskApplyItem) để mang sang POST /task/create (C07/C08)
    status_id: str | None = None
    description: str | None = None
    task_type: int | None = None
    estimated_hours: float | None = None
    radius: int | None = None         # bán kính (CheckInOut); H TaskApplyItem.Radius → TaskModel.Radius (C08)
    position_ids: list[str] = Field(default_factory=list)
    follower_ids: list[str] = Field(default_factory=list)
    checklist_titles: list[str] = Field(default_factory=list)
    assignee_resolved: bool = True       # preview có tên người nhận (HRM resolve được ID)


class Plan(BaseModel):
    plan_id: str
    plan_hash: str
    work_code: str
    template_id: str | None = None    # chỉ có khi snapshot dựng từ mẫu HRM (đường cũ); chỉ để truy vết
    template_version: int | None = None
    # Bản chụp định nghĩa quy trình (nguồn sự thật DUY NHẤT sau plan_start; không bao giờ đọc lại mẫu/file)
    definition: dict | None = None
    definition_sha256: str | None = None
    definition_version: str | None = None
    definition_source: str | None = None      # "file" | "template"
    definition_path: str | None = None
    title_format: str = "{name} - {work_code} - {root_title}"
    apply_date: str
    parent_task_id: str | None = None
    parent_title: str | None = None   # tên task đầu mục (công việc gốc): tiền tố tên các việc cha được tạo
    project_id: str | None = None
    steps: list[PlanStep]
    gates: dict[int, str]             # gate_no -> step_id
    issues: list[Issue] = Field(default_factory=list)

    @property
    def errors(self) -> list[Issue]:
        return [i for i in self.issues if i.level == "error"]


def compute_hash(core: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(core, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


class ContentSection(BaseModel):
    heading: str = Field(min_length=1, max_length=200)
    text: str = Field(max_length=20000)


class StepState(BaseModel):
    step_id: str
    op_state: Literal["PLANNED", "CREATING", "CREATED"] = "PLANNED"
    task_id: str | None = None
    task_code: str | None = None
    external: bool = False
    completed: bool = False
    auto_completed: bool = False         # planner đã đặt hoàn thành (việc đã qua của chính chủ run, không phải cổng)
    content: list[ContentSection] = Field(default_factory=list)
    content_rev: int = 0
    content_hash: str | None = None
    published_hash: str | None = None
    attachment_id: str | None = None
    # Đường phục hồi CREATING (C04/C09/N02): khóa + payload đã lưu được replay NGUYÊN VĂN để HRM kiểm hash.
    create_key: str | None = None
    create_payload: dict | None = None
    tainted: bool = False                # cổng được tạo ra đã ở trạng thái hoàn thành ⇒ không tin là đã duyệt (N01)


class Run(BaseModel):
    run_id: str
    work_code: str
    request_id: str
    owner_user_id: str
    plan_id: str
    state: str = "PLANNED"
    wait_reason: str | None = None
    last_error: str | None = None
    next_root: int = 0
    gates_passed: int = 0
    key_ns: str = ""                  # tiền tố khóa idempotency: rỗng cho run đầu của mã, run_id cho các run sau


class RunView(BaseModel):
    run_id: str
    work_code: str
    state: str
    wait_reason: str | None = None
    last_error: str | None = None
    gates_passed: int = 0
    dry_run: bool = False
    steps: list[dict] = Field(default_factory=list)
    pending_content: list[str] = Field(default_factory=list)
    actions: list[dict] = Field(default_factory=list)
    created_tasks: list[dict] = Field(default_factory=list)   # plan_cancel: việc đã tạo trên HRM (không bị xóa)
    notes: list[str] = Field(default_factory=list)
