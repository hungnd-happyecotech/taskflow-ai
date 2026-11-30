from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Literal

from pydantic import BaseModel, Field

GATE_RE = re.compile(r"(?i)\b(?:cổng|cong|gate)\s*(\d+)")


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
    priority: int | None = None
    tags: str = ""


class Plan(BaseModel):
    plan_id: str
    plan_hash: str
    work_code: str
    template_id: str
    template_version: int | None = None
    apply_date: str
    parent_task_id: str | None = None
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
    content: list[ContentSection] = Field(default_factory=list)
    content_rev: int = 0
    content_hash: str | None = None
    published_hash: str | None = None
    attachment_id: str | None = None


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
    accepted_template_version: int | None = None   # người dùng đã chấp nhận mẫu đổi version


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
