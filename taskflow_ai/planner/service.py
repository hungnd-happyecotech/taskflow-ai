"""Planner: máy trạng thái bền cho mỗi mã đầu mục.

PLANNED → STAGE_n_CREATED → WAIT_GATE_k → WAIT_EXTERNAL → … → PUBLISH_ALL → DONE

Nguyên tắc:
- Kế hoạch xác định từ preview (A1) + hash; LLM chỉ điền nội dung (sections).
- Mỗi bước: persist intent (CREATING) → gọi HRM → lưu task_id; crash giữa chừng ⇒ resume đối soát
  theo marker ``planner:<work_code>:<step_id>`` trong Tags (A3/A5).
- Agent KHÔNG tự đặt trạng thái cổng; chỉ ``approve_gate`` (xác nhận tường minh + token của
  chính người duyệt) mới ghi trạng thái hoàn thành lên việc "Cổng".
- dry_run: mọi ghi (HRM lẫn SQLite) bị bỏ qua, chỉ trả về danh sách hành động dự kiến.
"""
from __future__ import annotations

import hashlib
import json
import re
import time
import unicodedata
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Protocol

from pydantic import TypeAdapter, ValidationError

from taskflow_ai.client import AmbiguousWriteError, HrmApiError, HrmClient, HrmError, ReadOnlyClient
from taskflow_ai.docx import DocMeta, render_docx
from taskflow_ai.safety import redact, safe_filename

from .models import (APPROVAL_RE, GATE_RE,ContentSection, Issue, Plan, PlanStep, Run, RunView, StepState,
                     compute_hash)
from .store import Store

ENTITY_TASK, GROUP_RESULT = 2, 1
_SECTIONS = TypeAdapter(list[ContentSection])
MAX_CONFIRMATION_AUDIT = 500
# Từ phủ định/từ chối: câu xác nhận chứa bất kỳ từ nào ⇒ bị từ chối (fail-closed, R04)
_NEGATION = re.compile(r"(?<!\w)(?:không|khong|chưa|chua|hủy|huỷ|huy|từ chối|tu choi|đừng|reject(?:ed)?|"
                       r"cancel(?:led)?|den(?:y|ied)|decline[d]?|no|not|never|don't|dont)(?!\w)", re.IGNORECASE)


class PlannerError(Exception):
    pass


class TaskCreator(Protocol):
    """Điểm thay thế: S1 có thể quyết dùng apply theo giai đoạn thay cho POST /task/create."""
    def create(self, payload: dict, idempotency_key: str) -> dict: ...


class DirectTaskCreator:
    """Đối soát CHỈ bằng cách replay POST với cùng Idempotency-Key + payload đã lưu (HRM kiểm hash);
    KHÔNG nhận task theo tag/marker."""
    def __init__(self, client: HrmClient):
        self.client = client

    def create(self, payload: dict, idempotency_key: str) -> dict:
        return self.client.task_create(payload, idempotency_key)


def idempotency_key(tenant: str, work_code: str, step_id: str) -> str:
    """Khóa ổn định theo (tenant, work_code, step_id); HRM giới hạn 200 ký tự."""
    k = f"taskflow-ai:{tenant}:{work_code}:{step_id}"
    if len(k) > 200:
        k = "taskflow-ai:sha256:" + hashlib.sha256(k.encode()).hexdigest()
    return k


def _slug(s: str) -> str:
    s = unicodedata.normalize("NFKD", s.replace("đ", "d").replace("Đ", "D"))
    s = "".join(c for c in s if not unicodedata.combining(c))
    return re.sub(r"[^a-zA-Z0-9]+", "-", s).strip("-").lower()[:40] or "noi-dung"


MAX_FILENAME = 150
_TAIL_RESERVE = len("-v999999-xxxxxxxx.docx")
DOCX_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
_VERSIONED = re.compile(r"^(?P<prefix>.*)-v\d+-[0-9a-f]{8}\.docx$")


def render_docx_file(work_code: str, task_code: str | None, ps: PlanStep, st: StepState,
                     meta: dict | None = None) -> tuple[str, bytes, str]:
    """Renderer mặc định: ``<mã việc>-<slug>-v<rev>-<hash8>.docx``. Tên chứa hash nội dung nên
    cùng tên = cùng nội dung (dùng để bỏ qua upload trùng / đối soát sau timeout)."""
    meta = meta or {}
    # R10: chỉ cắt phần đầu (mã + slug); đuôi ``-v<rev>-<hash8>.docx`` luôn nguyên vẹn. Dành sẵn chỗ cho rev tới
    # 6 chữ số để tiền tố ổn định giữa các bản ⇒ regex nhận bản cũ vẫn khớp.
    tail = f"-v{st.content_rev}-{(st.content_hash or '0' * 8)[:8]}.docx"
    base = safe_filename(f"{task_code or ps.step_id}-{_slug(ps.name)}", max_len=MAX_FILENAME - _TAIL_RESERVE)
    fname = f"{base}{tail}"
    data = render_docx(DocMeta(work_code=work_code, task_code=task_code, step_name=ps.name,
                               assignee=meta.get("assignee", ps.assignee_id), date=meta.get("date"),
                               gate_status=meta.get("gate_status", "")), st.content)
    return fname, data, DOCX_TYPE


def _summary(work_code: str, ps: PlanStep, st: StepState, fname: str) -> str:
    heads = "; ".join(s.heading for s in st.content)
    return f"[{work_code}] {ps.name} — biên bản {fname} (v{st.content_rev}). Mục: {heads}"[:1000]


def _is_complete(task: dict) -> bool:
    status = task.get("status") or {}                 # HRM: cờ hoàn thành nằm trong ``status`` (TaskStatusFlags)
    return bool(status.get("isComplete")) and not status.get("isOutProcess")


@dataclass
class _Ctx:
    run: Run
    plan: Plan
    steps: dict[str, StepState]
    dry: bool
    client: Any
    actions: list[dict] = field(default_factory=list)


class Planner:
    def __init__(self, store: Store, client: HrmClient, *, creator: TaskCreator | None = None,
                 complete_status_id: str | None = None, clock: Callable[[], float] = time.time,
                 renderer: Callable = render_docx_file, lease_ttl: float = 120.0,
                 result_writer: Callable[[str, str], Any] | None = None):
        """``result_writer(task_id, summary)``: tuỳ chọn, ghi tóm tắt vào Result/Description của task.
        Chưa có endpoint riêng an toàn (PUT /task/update ghi đè cả TaskModel) nên mặc định tắt."""
        self.store = store
        self.client = client
        self.result_writer = result_writer
        self._creator: TaskCreator = creator or DirectTaskCreator(client)
        self.complete_status_id = complete_status_id
        self.clock = clock
        self.renderer = renderer
        self.lease_ttl = lease_ttl

    @property
    def actor(self) -> str:
        """GUID người dùng HRM từ GET /auth/me (C13); tra lại khi token đổi."""
        return self.client.current_user_id

    # =============================================================== preview (A1)
    def preview(self, work_code: str, template_id: str, apply_date: str) -> Plan:
        plan = self._build_plan(work_code, template_id, apply_date)
        self.store.save_plan(plan)
        return plan

    # Trường phụ thuộc NGƯỜI GỌI (H TaskTemplateService.cs:124-152,430-447): không thuộc nội dung mẫu ⇒ không băm (N04)
    _CALLER_DEPENDENT = frozenset({"canManage", "canEdit", "canDelete", "canView", "canApply", "canUse", "isOwner",
                                   "isMine", "isFavorite", "isFavourite", "permissions"})

    @classmethod
    def _stable(cls, v: Any) -> Any:
        if isinstance(v, dict):
            return {k: cls._stable(x) for k, x in v.items() if k not in cls._CALLER_DEPENDENT}
        if isinstance(v, list):
            return [cls._stable(x) for x in v]
        return v

    @classmethod
    def _fingerprint(cls, tpl: dict) -> str:
        # hrm (7e583b2) trả contentRevision = SHA-256 nội dung mẫu, không phụ thuộc người gọi ⇒ ưu tiên dùng nó.
        rev = tpl.get("contentRevision")
        if isinstance(rev, str) and len(rev) >= 16:
            return rev.lower()
        return hashlib.sha256(json.dumps(cls._stable(tpl), sort_keys=True, ensure_ascii=False,
                                         default=str).encode()).hexdigest()

    @staticmethod
    def _template_version(client: Any, template_id: str, detail: dict) -> int | None:
        """H chỉ trả ``version`` ở DTO danh sách (TaskTemplateModel.cs:12-21,35-48); detail có thể thiếu ⇒ lấy từ list."""
        if detail.get("version") is not None:
            return detail["version"]
        for t in client.template_get_all() or []:
            if str(t.get("id")) == str(template_id):
                return t.get("version")
        return None

    @staticmethod
    def _initial_status_id(statuses: list[dict]) -> str | None:
        """Trạng thái khởi tạo hợp lệ từ status/get-all: order nhỏ nhất, không hoàn thành, không ngoài quy trình."""
        ok = [s for s in statuses if s.get("id") and not s.get("isComplete") and not s.get("isOutProcess")]
        return str(min(ok, key=lambda s: s.get("order") or 0)["id"]) if ok else None

    def _build_plan(self, work_code: str, template_id: str, apply_date: str) -> Plan:
        items = self.client.template_apply_preview(template_id, apply_date)
        tpl = self.client.template_get_by_id(template_id) or {}
        tpl_version = self._template_version(self.client, template_id, tpl)
        parent = self.client.task_find_by_code(work_code)
        issues: list[Issue] = []
        statuses = self.client.task_status_get_all()
        default_status = self._initial_status_id(statuses)
        initial_ok = {str(s["id"]) for s in statuses if s.get("id") and not s.get("isComplete")
                      and not s.get("isOutProcess")}

        def status_of(it: dict) -> str | None:        # C07/N01: chỉ nhận trạng thái KHỞI TẠO hợp lệ (kể cả việc Cổng)
            sid = it.get("statusId")
            return str(sid) if sid and str(sid) in initial_ok else default_status
        replaced = [i for i in items if i.get("statusId") and str(i["statusId"]) not in initial_ok]
        if replaced:
            issues.append(Issue(level="warning", code="STATUS_REPLACED",
                                message=f"{len(replaced)} việc có statusId ở preview là trạng thái kết thúc/không hợp lệ "
                                        f"khi tạo (kể cả Cổng); thay bằng trạng thái khởi tạo {default_status}"))
        if items and default_status is None:
            issues.append(Issue(level="error", code="NO_STATUS",
                                message="HRM không có trạng thái khởi tạo hợp lệ (isComplete=false, isOutProcess=false)"))
        if not parent:
            issues.append(Issue(level="error", code="PARENT_NOT_FOUND",
                                message=f"Không tìm thấy task đầu mục {work_code} trên HRM"))
        if not items:
            issues.append(Issue(level="error", code="EMPTY_PLAN", message="Preview không trả việc nào"))
        order = {i["tempId"]: n for n, i in enumerate(items)}
        kids: dict[str | None, list[dict]] = {}
        for it in items:
            kids.setdefault(it.get("parentTempId"), []).append(it)
        for k in kids.values():
            k.sort(key=lambda i: (i.get("sortOrder") or 0, order[i["tempId"]]))
        detail_of = {i["tempId"]: i.get("templateDetailId") or i["tempId"] for i in items}
        steps: list[PlanStep] = []
        seen: set[str] = set()

        def walk(it: dict, root_index: int, parent_step: str | None):
            sid = detail_of[it["tempId"]]
            if sid in seen:
                issues.append(Issue(level="error", code="DUP_STEP", message=f"Trùng step {sid}"))
            seen.add(sid)
            title = it.get("title") or ""              # HRM TaskApplyItem.Title (không phải ``name``)
            m = GATE_RE.search(title)
            steps.append(PlanStep(
                step_id=sid, parent_step_id=parent_step, root_index=root_index, name=title,
                assignee_id=it.get("assigneeId"), reporter_id=it.get("reporterId"),
                start=it.get("startDate"), due=it.get("dueDate"), sort_order=it.get("sortOrder") or 0,
                is_gate=bool(m), gate_no=int(m.group(1)) if m else None,
                is_approval=parent_step is None and not m and bool(APPROVAL_RE.search(title)),
                priority=it.get("priority"), tags=it.get("tags") or "",
                status_id=status_of(it), description=it.get("description"),
                task_type=it.get("taskType"), estimated_hours=it.get("estimatedHours"), radius=it.get("radius"),
                position_ids=[str(x) for x in it.get("positionIds") or []],
                follower_ids=[str(x) for x in it.get("followerIds") or []],
                checklist_titles=[str(x) for x in it.get("checklistTitles") or []],
                assignee_resolved=bool(it.get("assigneeName")) or not it.get("assigneeId")))
            for c in kids.get(it["tempId"], []):
                walk(c, root_index, sid)

        for n, root in enumerate(kids.get(None, [])):
            walk(root, n, None)
        orphans = [i for i in items if i.get("parentTempId") and i["parentTempId"] not in order]
        if orphans:
            issues.append(Issue(level="error", code="ORPHAN", message="Có việc con thiếu cha trong preview"))
        gates: dict[int, str] = {}
        for s in steps:
            if s.is_gate:
                if s.gate_no in gates:
                    issues.append(Issue(level="error", code="DUP_GATE", message=f"Trùng cổng {s.gate_no}"))
                gates[s.gate_no] = s.step_id
        if not gates:
            issues.append(Issue(level="error", code="NO_GATE", message="Mẫu không có việc 'Cổng n'; không thể chạy an toàn"))
        elif sorted(gates) != list(range(1, len(gates) + 1)):
            issues.append(Issue(level="error", code="GATE_SEQUENCE", message="Số cổng phải liên tục từ 1"))
        defaulted = [s for s in steps if not s.assignee_id]
        if defaulted:                                   # chưa có người nhận ⇒ mặc định chủ token (kể cả việc Cổng)
            me = self.actor
            for s in defaulted:
                s.assignee_id, s.assignee_resolved = me, True
            issues.append(Issue(level="warning", code="ASSIGNEE_DEFAULTED",
                                message=f"{len(defaulted)} việc chưa có người nhận trong mẫu, mặc định giao cho chủ token "
                                        f"({me}): " + "; ".join(s.name for s in defaulted)))
        for s in steps:
            if not s.assignee_resolved:
                issues.append(Issue(level="error", code="ASSIGNEE_INVALID",
                                    message=f"Người nhận {s.assignee_id} của '{s.name}' không còn hợp lệ trên HRM"))
        fp = self._fingerprint(tpl)
        core = {"work_code": work_code, "template_id": template_id, "template_version": tpl_version,
                "template_fingerprint": fp, "apply_date": apply_date, "parent_task_id": parent and parent["id"],
                "steps": [s.model_dump() for s in steps]}
        h = compute_hash(core)
        return Plan(plan_id=f"plan_{h[:16]}", plan_hash=h, work_code=work_code, template_id=template_id,
                    template_version=tpl_version, template_fingerprint=fp, apply_date=apply_date,
                    parent_task_id=parent and parent["id"], parent_title=parent and parent.get("title"),
                    project_id=parent and parent.get("projectId"),
                    steps=steps, gates=gates, issues=issues)

    # =============================================================== start / resume
    def start(self, plan_id: str, plan_hash: str, request_id: str, dry_run: bool = False,
              draft: bool = False) -> RunView:
        """``draft=True``: chỉ lưu run vào SQLite ở DRAFT_PLAN (KHÔNG ghi HRM) để soạn/sửa kế hoạch;
        việc chỉ được tạo trên HRM sau ``confirm_plan``."""
        prior = self.store.run_by_request_id(request_id)
        if prior:
            return self._reload_and_view(prior.run_id)
        plan = self.store.get_plan(plan_id)
        if not plan:
            raise PlannerError(f"Không có plan {plan_id}; gọi plan_preview trước")
        if plan.plan_hash != plan_hash:
            raise PlannerError("plan_hash không khớp; preview lại")
        if plan.errors:
            raise PlannerError("Kế hoạch có lỗi: " + "; ".join(f"{i.code}: {i.message}" for i in plan.errors))
        if self.store.run_by_work_code(plan.work_code):
            raise PlannerError(f"{plan.work_code} đã có run (1 run / mã đầu mục); dùng plan_resume")
        drift = self._template_drift_of(self.client, plan, plan.template_version, plan.template_fingerprint)
        if drift:
            raise PlannerError(f"Mẫu {plan.template_id} đã đổi ({self._drift_text(drift)}) "
                               f"từ lúc preview; preview lại (version/nội dung thay đổi)")
        run = Run(run_id=f"run_{uuid.uuid4().hex[:12]}", work_code=plan.work_code, request_id=request_id,
                  owner_user_id=self.actor, plan_id=plan.plan_id)
        steps = {s.step_id: StepState(step_id=s.step_id, external=bool(s.assignee_id and s.assignee_id != self.actor))
                 for s in plan.steps}
        if draft:
            run.state, run.wait_reason = "DRAFT_PLAN", self._DRAFT_WAIT
        ctx = _Ctx(run, plan, steps, dry_run, ReadOnlyClient(self.client) if dry_run else self.client)
        if not dry_run:
            self.store.insert_run(run, list(steps.values()))
            self._event(ctx, "run_created", {"plan_id": plan.plan_id, "plan_hash": plan.plan_hash,
                                              "request_id": request_id, "template_version": plan.template_version,
                                              "draft": draft})
        if draft:
            return self._view(ctx)
        with self._locked(ctx):
            self._advance(ctx)
        return self._view(ctx)

    _DRAFT_WAIT = "Kế hoạch đang soạn (chưa tạo việc trên HRM); người dùng chốt rồi gọi plan_confirm"

    def confirm_plan(self, run_id: str, approve_gate_1: bool = True) -> RunView:
        """Người dùng đã chốt kế hoạch: tạo việc 1 + việc con trên HRM. ``approve_gate_1`` (mặc định): chốt kế hoạch cũng là
        duyệt Cổng 1 — nếu người chạy chính là người duyệt cổng (assignee việc Cổng 1) thì hoàn thành Cổng 1 bằng token
        của họ rồi chạy tiếp tạo bước kế; cổng giao cho người khác thì vẫn dừng ở WAIT_GATE_1 chờ họ."""
        ctx = self._load(run_id, False)
        if ctx.run.state != "DRAFT_PLAN":
            raise PlannerError(f"Run {run_id} đang {ctx.run.state}, không phải DRAFT_PLAN; không có kế hoạch để chốt")
        with self._locked(ctx):
            ctx = self._load(run_id, False)
            if ctx.run.state != "DRAFT_PLAN":                       # có tiến trình khác chốt trước
                raise PlannerError(f"Run {run_id} đã được chốt (state {ctx.run.state})")
            self._event(ctx, "plan_confirmed", {"by": self.actor, "approve_gate_1": approve_gate_1})
            self._set_state(ctx, "PLANNED", None)
            self._advance(ctx)
        gate1 = ctx.plan.gates.get(1)
        if (approve_gate_1 and ctx.run.state == "WAIT_GATE_1" and ctx.run.gates_passed == 0 and gate1
                and self._plan_step(ctx, gate1).assignee_id == self.actor):
            return self.approve_gate(run_id, 1, f"Người dùng chốt kế hoạch {ctx.run.work_code}: duyệt cổng 1",
                                     via="plan_confirm")
        return self._view(ctx)

    def resume(self, run_id: str, dry_run: bool = False, accept_template_version: int | None = None,
               accept_template_fingerprint: str | None = None) -> RunView:
        ctx = self._load(run_id, dry_run)
        with self._locked(ctx):
            if not dry_run:
                ctx = self._load(run_id, False)
                if accept_template_version is not None or accept_template_fingerprint:
                    self._accept_template(ctx, accept_template_version, accept_template_fingerprint)
            self._advance(ctx)
        return self._view(ctx)

    # =============================================================== template đổi version
    def _template_drift_of(self, client: Any, plan: Plan, base_version: int | None,
                           base_fp: str | None) -> dict | None:
        """So version VÀ hash nội dung mẫu (R08): sửa mẫu chưa khóa không tự bump version."""
        if base_version is None and base_fp is None:
            return None
        tpl = client.template_get_by_id(plan.template_id) or {}
        cur_v, cur_fp = self._template_version(client, plan.template_id, tpl), self._fingerprint(tpl)
        v_changed = base_version is not None and cur_v is not None and cur_v != base_version
        c_changed = base_fp is not None and cur_fp != base_fp
        if not (v_changed or c_changed):
            return None
        return {"base_version": base_version, "cur_version": cur_v, "cur_fp": cur_fp, "content_changed": c_changed}

    @staticmethod
    def _drift_text(d: dict) -> str:
        if d["cur_version"] is None:
            return "nội dung đổi (mẫu không có version)"
        return (f"version {d['base_version']} → {d['cur_version']}" if d["base_version"] != d["cur_version"]
                else f"nội dung đổi, version vẫn {d['cur_version']}")

    @staticmethod
    def _accept_hint(d: dict) -> str:
        """Tham số chấp nhận KHÔNG phụ thuộc cur_version=None (N04)."""
        if d["cur_version"] is None:
            return f"accept_template_fingerprint='{d['cur_fp'][:12]}'"
        return f"accept_template_version={d['cur_version']}"

    def _template_drift(self, ctx: _Ctx) -> dict | None:
        r, p = ctx.run, ctx.plan
        return self._template_drift_of(ctx.client, p, r.accepted_template_version or p.template_version,
                                       r.accepted_template_fingerprint or p.template_fingerprint)

    def _accept_template(self, ctx: _Ctx, version: int | None, fingerprint: str | None = None) -> None:
        drift = self._template_drift(ctx)
        if not drift:
            return
        fp_ok = bool(fingerprint) and len(fingerprint) >= 8 and drift["cur_fp"].startswith(fingerprint.lower())
        ver_ok = version is not None and drift["cur_version"] is not None and version == drift["cur_version"]
        if not (ver_ok or fp_ok):
            raise PlannerError(f"Xác nhận mẫu không khớp (version={version}, fingerprint={fingerprint}); mẫu hiện tại: "
                               f"{self._drift_text(drift)}. Xem lại thay đổi của mẫu rồi gọi lại với "
                               f"{self._accept_hint(drift)}")
        version = drift["cur_version"]
        old = ctx.plan
        new = self._build_plan(old.work_code, old.template_id, old.apply_date)
        if new.errors:
            raise PlannerError("Mẫu mới không hợp lệ, không thể chấp nhận: "
                               + "; ".join(f"{i.code}: {i.message}" for i in new.errors))
        # Dựng lại snapshot: giữ nguyên việc đã/đang tạo (và cả giai đoạn đã tạo), lấy bản mới cho phần chưa tạo.
        kept = {s.step_id for s in old.steps
                if s.root_index < ctx.run.next_root or ctx.steps[s.step_id].op_state != "PLANNED"}
        old_by_id = {s.step_id: s for s in old.steps}
        new_ids = {s.step_id for s in new.steps}
        if not kept <= new_ids or {s.step_id for s in new.steps if s.root_index < ctx.run.next_root} \
                != {i for i in kept if old_by_id[i].root_index < ctx.run.next_root}:
            raise PlannerError("Cấu trúc các giai đoạn đã tạo đã đổi trong mẫu; không thể tiếp tục an toàn — "
                               "xử lý thủ công hoặc tạo run mới")
        merged = [old_by_id[s.step_id] if s.step_id in kept else s for s in new.steps]
        gates: dict[int, str] = {}
        for s in merged:                               # N03: bảo toàn cổng đã tạo; từ chối số cổng trùng TRƯỚC mọi ghi
            if s.is_gate:
                if s.gate_no in gates:
                    raise PlannerError(f"Trùng số cổng {s.gate_no} sau khi gộp mẫu mới ({gates[s.gate_no]} và "
                                       f"{s.step_id}); không chấp nhận — xử lý thủ công hoặc tạo run mới")
                gates[s.gate_no] = s.step_id
        if not gates or sorted(gates) != list(range(1, len(gates) + 1)):
            raise PlannerError("Sau khi dựng lại snapshot, các cổng không còn liên tục từ 1; không chấp nhận")
        core = {"work_code": old.work_code, "template_id": old.template_id, "template_version": new.template_version,
                "template_fingerprint": new.template_fingerprint, "apply_date": old.apply_date,
                "parent_task_id": old.parent_task_id, "steps": [s.model_dump() for s in merged]}
        h = compute_hash(core)
        plan = old.model_copy(update={
            "plan_id": f"plan_{h[:16]}", "plan_hash": h, "template_version": new.template_version,
            "template_fingerprint": new.template_fingerprint, "steps": merged, "gates": gates, "issues": []})
        self.store.save_plan(plan)
        for s in merged:
            if s.step_id not in ctx.steps:
                st = StepState(step_id=s.step_id)
                ctx.steps[s.step_id] = st
                self.store.add_step(ctx.run.run_id, st)
            st = ctx.steps[s.step_id]
            if st.op_state == "PLANNED":
                st.external = bool(s.assignee_id and s.assignee_id != self.actor)
                self._save_step(ctx, st)
        ctx.plan = plan
        ctx.run.plan_id = plan.plan_id
        ctx.run.accepted_template_version = version
        ctx.run.accepted_template_fingerprint = drift["cur_fp"]
        self._save_run(ctx)
        self._event(ctx, "template_drift_accepted", {
            "from_version": drift["base_version"], "to_version": version, "content_changed": drift["content_changed"],
            "template_id": plan.template_id, "old_plan_id": old.plan_id, "new_plan_id": plan.plan_id})

    def status(self, run_id: str) -> RunView:
        return self._view(self._load(run_id, False))

    # =============================================================== nội dung
    def submit_content(self, run_id: str, step_id: str, revision: int, sections: list) -> RunView:
        ctx = self._load(run_id, False)
        ps = self._plan_step(ctx, step_id)
        try:
            secs = _SECTIONS.validate_python(sections)
        except ValidationError as e:
            raise PlannerError(f"sections không hợp lệ: {e.errors()[0]['msg']}") from None
        if not secs:
            raise PlannerError("sections không được rỗng")
        with self._locked(ctx):
            ctx = self._load(run_id, False)
            st = ctx.steps[step_id]
            if revision != st.content_rev:
                raise PlannerError(f"revision không khớp: hiện tại {st.content_rev}, nhận {revision}")
            st.content, st.content_rev = secs, st.content_rev + 1
            st.content_hash = hashlib.sha256(json.dumps([s.model_dump() for s in secs], ensure_ascii=False,
                                                        sort_keys=True).encode()).hexdigest()
            self.store.save_step(run_id, st)
            self._event(ctx, "content_draft", {"step_id": step_id, "revision": st.content_rev, "hash": st.content_hash})
            self._guarded(ctx, lambda: (self._publish_eligible(ctx), self._finalize(ctx)))
        return self._view(ctx)

    # =============================================================== duyệt cổng
    def check_approvable(self, run_id: str, gate_no: int) -> str:
        """Kiểm điều kiện duyệt (lượt cổng, người duyệt) TRƯỚC khi hỏi người dùng; trả mã đầu mục."""
        ctx = self._load(run_id, False)
        self._approve_checks(ctx, gate_no)
        return ctx.run.work_code

    def _approve_checks(self, ctx: _Ctx, gate_no: int) -> tuple[StepState, str | None]:
        sid = ctx.plan.gates.get(gate_no)
        st = ctx.steps.get(sid) if sid else None
        if not st or st.op_state != "CREATED" or gate_no != ctx.run.gates_passed + 1:
            raise PlannerError(f"Chưa thể duyệt cổng {gate_no}: cổng chưa tới lượt hoặc chưa được tạo")
        approver = self._plan_step(ctx, sid).assignee_id
        if self.actor != approver:
            raise PlannerError(f"Cổng {gate_no} chỉ người duyệt {approver} được duyệt (bằng token của chính họ)")
        if not self.complete_status_id:
            raise PlannerError("Chưa cấu hình HRM_COMPLETE_STATUS_ID (status IsComplete)")
        return st, approver

    def approve_gate(self, run_id: str, gate_no: int, user_confirmation: str, *,
                     via: str = "confirmation_text") -> RunView:
        ctx = self._load(run_id, False)
        wc = ctx.run.work_code
        t = (user_confirmation or "").lower()
        if via != "elicitation" and _NEGATION.search(t):
            self._event(ctx, "gate_approve_rejected", {"gate_no": gate_no, "reason": "xác nhận chứa phủ định/từ chối"})
            raise PlannerError("Xác nhận chứa từ phủ định/từ chối (không/chưa/hủy/reject/đừng…); không duyệt cổng")
        if len(t) < 10 or wc.lower() not in t or not re.search(rf"(?:cổng|cong|gate)\s*{gate_no}\b", t):
            self._event(ctx, "gate_approve_rejected", {"gate_no": gate_no, "reason": "thiếu xác nhận tường minh"})
            raise PlannerError(f"Cần xác nhận tường minh của người dùng, nêu rõ mã {wc} và 'cổng {gate_no}'")
        st, approver = self._approve_checks(ctx, gate_no)
        audit_text = redact(user_confirmation, MAX_CONFIRMATION_AUDIT)
        with self._locked(ctx):
            ctx = self._load(run_id, False)
            self._event(ctx, "gate_approve_requested", {"gate_no": gate_no, "task_id": st.task_id, "via": via,
                                                        "user_confirmation": audit_text})
            try:
                self.client.task_update_status(st.task_id, self.complete_status_id)
                task = self.client.task_get_by_id(st.task_id)
            except HrmError as e:
                self._fail(ctx, redact(e))
                return self._view(ctx)
            if not _is_complete(task):
                self._fail(ctx, f"Cổng {gate_no}: HRM không xác nhận trạng thái hoàn thành")
                return self._view(ctx)
            now = self.clock()
            if ctx.steps[st.step_id].tainted:           # duyệt thật (người duyệt vừa PATCH) xóa dấu "tạo sẵn hoàn thành"
                ctx.steps[st.step_id].tainted = False
                self._save_step(ctx, ctx.steps[st.step_id])
            self._event(ctx, "gate_approved", {
                "gate_no": gate_no, "task_id": st.task_id, "approver": approver, "via": via,
                "approved_at": datetime.fromtimestamp(now, timezone.utc).isoformat(),
                "user_confirmation": audit_text})
            self._advance(ctx)
        return self._view(ctx)

    # =============================================================== lõi
    def _advance(self, ctx: _Ctx) -> None:
        if ctx.run.state in ("DONE", "DRAFT_PLAN"):                # DRAFT_PLAN: chưa chốt ⇒ không ghi HRM
            return
        self._guarded(ctx, lambda: self._advance_inner(ctx))

    def _advance_inner(self, ctx: _Ctx) -> None:
        ctx.run.last_error = None
        drift = self._template_drift(ctx)
        if drift:
            reason = (f"Mẫu {ctx.plan.template_id} đổi {self._drift_text(drift)} giữa chừng; dừng tạo việc mới. "
                      f"Xem lại mẫu rồi gọi plan_resume với {self._accept_hint(drift)} để tiếp tục")
            self._set_state(ctx, "BLOCKED_TEMPLATE_CHANGED", reason)
            data = {"template_id": ctx.plan.template_id, "from_version": drift["base_version"],
                    "to_version": drift["cur_version"], "fingerprint": drift["cur_fp"][:12]}
            if not ctx.dry and not any(e["kind"] == "template_drift" and e["data"] == data
                                       for e in self.store.events(ctx.run.run_id)):
                self._event(ctx, "template_drift", data)
            return
        n_roots = 1 + max(s.root_index for s in ctx.plan.steps)
        while True:
            self._complete_passed(ctx)                  # việc đã qua cổng phải hoàn thành TRƯỚC khi tạo giai đoạn kế
            block = self._blocking(ctx)
            if block:
                self._set_state(ctx, *block)
                break
            if ctx.run.next_root < n_roots:
                self._create_root(ctx, ctx.run.next_root)
                continue
            self._set_state(ctx, "PUBLISH_ALL", None)
            break
        self._complete_passed(ctx)
        self._publish_eligible(ctx)
        self._finalize(ctx)

    def _blocking(self, ctx: _Ctx) -> tuple[str, str] | None:
        plan = ctx.plan
        g = ctx.run.gates_passed + 1
        while g in plan.gates:
            gs = ctx.steps[plan.gates[g]]
            if gs.op_state != "CREATED":
                break
            ok, why = self._gate_check(ctx, g, gs)
            if not ok:
                return f"WAIT_GATE_{g}", why
            ctx.run.gates_passed = g
            self._save_run(ctx)
            self._event(ctx, "gate_passed", {"gate_no": g, "task_id": gs.task_id})
            ctx.actions.append({"action": "gate_passed", "gate_no": g})
            g += 1
        for ps in plan.steps:
            st = ctx.steps[ps.step_id]
            if ps.parent_step_id is None and (st.external or ps.is_approval) \
                    and st.op_state == "CREATED" and not st.completed:
                if self._external_done(ctx, st):
                    st.completed = True
                    self._save_step(ctx, st)
                    continue
                return "WAIT_EXTERNAL", f"Chờ {ps.assignee_id} hoàn thành '{ps.name}' ({st.task_code})"
        return None

    def _complete_passed(self, ctx: _Ctx) -> None:
        for g in range(1, ctx.run.gates_passed + 1):     # idempotent: việc đã hoàn thành (auto_completed) bị bỏ qua
            self._complete_past(ctx, g)

    def _complete_past(self, ctx: _Ctx, g: int) -> None:
        """Qua cổng g ⇒ các việc đã qua (root_index ≤ root của cổng) của CHÍNH chủ run phải hoàn thành. Trừ: việc Cổng
        (điểm chặn duyệt thủ công), việc của người khác (tự họ hoàn thành) và việc 'Phê duyệt' (người duyệt hoàn thành)."""
        gate_root = self._plan_step(ctx, ctx.plan.gates[g]).root_index
        me = self.actor                                  # chỉ hoàn thành việc giao cho CHÍNH người đang chạy (token của họ)
        todo = [ps for ps in ctx.plan.steps
                if ps.root_index <= gate_root and not ps.is_gate and not ps.is_approval and ps.assignee_id == me
                and ctx.steps[ps.step_id].op_state == "CREATED" and not ctx.steps[ps.step_id].auto_completed]
        todo.sort(key=lambda s: s.parent_step_id is None)             # việc con trước, việc cha sau
        for ps in todo:
            st = ctx.steps[ps.step_id]
            if ctx.dry or not st.task_id or st.task_id.startswith("dry:"):
                ctx.actions.append({"action": "complete_task", "step_id": ps.step_id})
                continue
            if not self.complete_status_id:
                raise PlannerError("Chưa cấu hình HRM_COMPLETE_STATUS_ID (status IsComplete) để hoàn thành việc đã qua")
            self.client.task_update_status(st.task_id, self.complete_status_id)
            st.auto_completed = True
            self._save_step(ctx, st)
            self._event(ctx, "task_completed", {"step_id": ps.step_id, "task_id": st.task_id, "gate_no": g})
            ctx.actions.append({"action": "complete_task", "step_id": ps.step_id, "task_id": st.task_id})

    def _gate_check(self, ctx: _Ctx, g: int, gs: StepState) -> tuple[bool, str]:
        approver = self._plan_step(ctx, gs.step_id).assignee_id
        wait = f"Chờ {approver} duyệt cổng {g} ({gs.task_code or gs.task_id}); agent không tự duyệt"
        if (gs.task_id or "").startswith("dry:"):
            return False, wait
        task = ctx.client.task_get_by_id(gs.task_id)
        if gs.tainted:                                  # N01: cổng sinh ra đã hoàn thành ⇒ phải được mở lại rồi duyệt thật
            if _is_complete(task):
                ctx.run.last_error = (f"Cổng {g} được HRM tạo ở trạng thái hoàn thành (không phải duyệt thật); không "
                                      f"chấp nhận. {approver} cần mở lại cổng rồi duyệt bằng plan_approve_gate")
                return False, wait
            gs.tainted = False
            self._save_step(ctx, gs)
        if not _is_complete(task):
            return False, wait
        by = task.get("completedById")
        # Fail-closed (R01): chỉ qua khi completedById KHÔNG null và đúng người duyệt, assignee đúng người duyệt.
        if not by or by != approver or task.get("assigneeId") != approver:
            if not by:
                msg = (f"Cổng {g} đã ở trạng thái hoàn thành nhưng HRM không trả completedById nên không xác minh được "
                       f"người duyệt (dữ liệu cũ?); chưa chấp nhận — {approver} cần hoàn thành lại cổng trên HRM "
                       f"bằng tài khoản của mình")
            else:
                msg = (f"Cổng {g} được hoàn thành bởi {by} / assignee {task.get('assigneeId')}, "
                       f"không phải người duyệt {approver}; không chấp nhận")
            ctx.run.last_error = msg
            self._event(ctx, "gate_rejected", {"gate_no": g, "completed_by": by, "assignee": task.get("assigneeId"),
                                               "reason": "missing_completed_by" if not by else "wrong_actor"})
            return False, wait
        return True, ""

    def _external_done(self, ctx: _Ctx, st: StepState) -> bool:
        if (st.task_id or "").startswith("dry:"):
            return False
        return _is_complete(ctx.client.task_get_by_id(st.task_id))

    def _create_root(self, ctx: _Ctx, idx: int) -> None:
        for ps in [s for s in ctx.plan.steps if s.root_index == idx]:
            self._create_step(ctx, ps)
        ctx.run.next_root = idx + 1
        self._set_state(ctx, f"STAGE_{idx + 1}_CREATED", None)
        self._event(ctx, "stage_created", {"stage": idx + 1})

    def _create_step(self, ctx: _Ctx, ps: PlanStep) -> None:
        st = ctx.steps[ps.step_id]
        if st.op_state == "CREATED":
            return
        plan = ctx.plan
        marker = f"planner:{plan.work_code}:{ps.step_id}"
        parent_id = plan.parent_task_id if ps.parent_step_id is None else ctx.steps[ps.parent_step_id].task_id
        resumed = st.op_state == "CREATING"
        if ctx.dry:
            st.op_state, st.task_id = "CREATED", f"dry:{ps.step_id}"
            ctx.actions.append({"action": "replay_create" if resumed else "create_task", "step_id": ps.step_id,
                                "name": ps.name, "assignee_id": ps.assignee_id, "parent_task_id": parent_id})
            return
        if not st.create_payload:                      # lần đầu (hoặc dữ liệu cũ chưa lưu payload): chốt payload + khóa
            if not ps.status_id:
                raise PlannerError(f"Việc '{ps.name}' thiếu statusId hợp lệ; preview lại")
            st.create_payload = self._create_payload(plan, ps, parent_id, marker)
            st.create_key = idempotency_key(self.client.tenant, plan.work_code, ps.step_id)
        if not resumed:
            st.op_state = "CREATING"
            self._event(ctx, "intent_create", {"step_id": ps.step_id, "marker": marker, "key": st.create_key})
        self._save_step(ctx, st)                       # payload + khóa bền TRƯỚC khi gọi HRM (crash ⇒ replay nguyên văn)
        payload, key, kind = st.create_payload, st.create_key, ("task_adopted" if resumed else "task_created")
        try:
            try:
                found = self._creator.create(payload, key)
            except AmbiguousWriteError:
                # Đối soát bằng Idempotency-Key: gửi LẠI cùng khóa+payload ⇒ HRM trả task đã commit (replay 200)
                found, kind = self._creator.create(payload, key), "task_adopted"
        except HrmApiError as e:
            if e.status == 409:                        # HRM thấy khóa gắn với payload khác: KHÔNG nhận task, giữ CREATING
                msg = (f"Xung đột Idempotency-Key (HTTP 409) ở bước {ps.step_id}: khóa đã gắn với payload khác; "
                       f"không tạo thêm và không nhận task đó. Điều tra task giữ khóa {key[:80]} rồi xử lý thủ công. {e}")
                self._event(ctx, "create_conflict", {"step_id": ps.step_id, "key": key, "message": redact(msg)})
                raise HrmApiError(msg, 409) from None
            raise
        st.op_state, st.task_id, st.task_code = "CREATED", found["id"], found.get("code")
        # N01/N07: lần tạo đầu HRM chỉ trả bản echo của request (status/completedById null) ⇒ PHẢI đọc lại bằng GET
        if ps.is_gate and _is_complete(self.client.task_get_by_id(st.task_id)):  # cổng sinh ra đã "hoàn thành" ⇒ không phải lần duyệt thật
            st.tainted = True
            self._event(ctx, "gate_created_complete", {"step_id": ps.step_id, "task_id": st.task_id})
        self._save_step(ctx, st)
        self._event(ctx, kind, {"step_id": ps.step_id, "task_id": st.task_id, "code": st.task_code})
        ctx.actions.append({"action": "create_task" if kind == "task_created" else "adopt_task",
                            "step_id": ps.step_id, "task_id": st.task_id})

    @staticmethod
    def _create_payload(plan: Plan, ps: PlanStep, parent_id: str | None, marker: str) -> dict:
        """TaskModel của HRM (camelCase): ``title`` (không ``name``), ``statusId`` hợp lệ, và các trường chi tiết
        từ preview khi DTO create có field tương ứng. Marker giữ trong tags chỉ để truy vết."""
        title, parent_id, group_id = ps.name, parent_id, None
        if ps.parent_step_id is None:
            # Việc cha: tên "<tên việc> - <mã> - <tên công việc gốc>"; KHÔNG lồng dưới task gốc (ParentTaskId) mà thuộc
            # nhóm công việc của nó (TemplateTaskId = id task gốc, như HRM áp mẫu kiểu Group). Việc con vẫn lồng qua ParentTaskId.
            title = " - ".join(x for x in (ps.name, plan.work_code, plan.parent_title) if x)
            parent_id, group_id = None, plan.parent_task_id
        p: dict[str, Any] = {
            "title": title, "description": ps.description or f"[{plan.work_code}] {ps.name}",
            "projectId": plan.project_id, "parentTaskId": parent_id, "templateTaskId": group_id,
            "assigneeId": ps.assignee_id,
            "reporterId": ps.reporter_id, "statusId": ps.status_id, "priority": ps.priority,
            "taskType": ps.task_type, "startDate": ps.start, "dueDate": ps.due,
            "estimatedHours": ps.estimated_hours, "radius": ps.radius, "sortOrder": ps.sort_order,
            "tags": ",".join(x for x in (ps.tags, marker) if x)}
        if ps.follower_ids:
            p["followerIds"] = ps.follower_ids
        if ps.position_ids:
            p["taskPositions"] = [{"positionId": x} for x in ps.position_ids]
        if ps.checklist_titles:
            p["checklists"] = [{"title": t, "sortOrder": i} for i, t in enumerate(ps.checklist_titles)]   # H: 0-based
        return {k: v for k, v in p.items() if v is not None}

    def _publish_eligible(self, ctx: _Ctx) -> None:
        final = ctx.run.state in ("PUBLISH_ALL", "DONE")
        for ps in ctx.plan.steps:
            st = ctx.steps[ps.step_id]
            if not st.content or not st.task_id or st.published_hash == st.content_hash:
                continue
            # việc của chính chủ run, việc Cổng (mô tả kế hoạch) và việc 'Phê duyệt' (tóm tắt chức năng để người khác duyệt):
            # đăng ngay khi đã tạo; việc khác của người khác giữ nháp tới khi Cổng cuối được duyệt.
            if final or not st.external or ps.is_gate or ps.is_approval:
                self._publish(ctx, ps, st)

    def _publish(self, ctx: _Ctx, ps: PlanStep, st: StepState) -> None:
        if ctx.dry:
            ctx.actions.append({"action": "publish_content", "step_id": ps.step_id})
            return
        fname, data, ctype = self.renderer(ctx.plan.work_code, st.task_code, ps, st, self._doc_meta(ctx, ps))
        by_name = lambda lst: next((a for a in lst if a.get("fileName") == fname), None)   # noqa: E731
        existing = self.client.attachment_get_by_entity(ENTITY_TASK, st.task_id, GROUP_RESULT)
        att, reused = by_name(existing), True
        if not att:                                    # tên chứa hash nội dung: khác tên = khác nội dung
            reused = False
            try:
                att = self.client.attachment_create(ENTITY_TASK, st.task_id, GROUP_RESULT, fname, data, ctype)
            except AmbiguousWriteError:                # timeout sau commit: đối soát, không tạo lại
                existing = self.client.attachment_get_by_entity(ENTITY_TASK, st.task_id, GROUP_RESULT)
                att = by_name(existing)
                if not att:
                    raise
                reused = True
        # Dọn bản cũ SAU khi bản mới đã chắc chắn tồn tại (crash giữa chừng chỉ để lại bản thừa, resume sẽ dọn).
        # Chỉ xoá file do planner tạo (cùng tiền tố tên) hoặc file đang được theo dõi; không đụng file lạ.
        m = _VERSIONED.match(fname)
        for old in existing:
            if old.get("id") == att["id"]:
                continue
            ours = old.get("id") == st.attachment_id or bool(
                m and re.fullmatch(rf"{re.escape(m['prefix'])}-v\d+-[0-9a-f]{{8}}\.docx", old.get("fileName") or ""))
            if ours:
                self.client.attachment_delete(old["id"])
        st.attachment_id, st.published_hash = att["id"], st.content_hash
        self._save_step(ctx, st)
        self._event(ctx, "content_published", {"step_id": ps.step_id, "attachment_id": att["id"], "file": fname,
                                               "reused": reused})
        ctx.actions.append({"action": "publish_content", "step_id": ps.step_id, "attachment_id": att["id"]})
        if self.result_writer:
            try:
                self.result_writer(st.task_id, _summary(ctx.plan.work_code, ps, st, fname))
            except HrmError as e:                      # tóm tắt chỉ là phụ; file đã đăng thành công
                self._event(ctx, "result_summary_failed", {"step_id": ps.step_id, "message": redact(e)})

    def _doc_meta(self, ctx: _Ctx, ps: PlanStep) -> dict:
        gates = "; ".join(f"Cổng {g}: " + ("đã duyệt" if g <= ctx.run.gates_passed else "chờ duyệt")
                          for g in sorted(ctx.plan.gates))
        return {"assignee": ps.assignee_id, "date": (ps.due or ps.start or "")[:10], "gate_status": gates}

    def _finalize(self, ctx: _Ctx) -> None:
        if ctx.run.state != "PUBLISH_ALL":
            return
        need = [s for s in ctx.plan.steps if not s.is_gate]
        missing = [s.step_id for s in need if not ctx.steps[s.step_id].content]
        unpublished = [s.step_id for s in need if ctx.steps[s.step_id].content
                       and ctx.steps[s.step_id].published_hash != ctx.steps[s.step_id].content_hash]
        if missing or unpublished:
            self._set_state(ctx, "PUBLISH_ALL", "Thiếu nội dung: " + ", ".join(missing + unpublished))
        else:
            self._set_state(ctx, "DONE", None)

    # =============================================================== tiện ích
    def _plan_step(self, ctx: _Ctx, step_id: str) -> PlanStep:
        for s in ctx.plan.steps:
            if s.step_id == step_id:
                return s
        raise PlannerError(f"Không có step {step_id} trong kế hoạch")

    def _load(self, run_id: str, dry: bool) -> _Ctx:
        run = self.store.get_run(run_id)
        if not run:
            raise PlannerError(f"Không có run {run_id}")
        plan = self.store.get_plan(run.plan_id)
        approvers = {self._gate_assignee(plan, g) for g in plan.gates}
        if self.actor != run.owner_user_id and self.actor not in approvers:
            raise PlannerError(f"Không có quyền với run {run_id} (chủ run: {run.owner_user_id})")
        ctx = _Ctx(run, plan, self.store.load_steps(run_id), dry, ReadOnlyClient(self.client) if dry else self.client)
        return ctx

    @staticmethod
    def _gate_assignee(plan: Plan, g: int) -> str | None:
        return next(s.assignee_id for s in plan.steps if s.step_id == plan.gates[g])

    def _reload_and_view(self, run_id: str) -> RunView:
        return self._view(self._load(run_id, False))

    @contextmanager
    def _locked(self, ctx: _Ctx):
        if ctx.dry:
            yield
            return
        owner = uuid.uuid4().hex
        now = self.clock()
        if not self.store.acquire_lease(ctx.run.run_id, owner, now + self.lease_ttl, now):
            raise PlannerError("Run đang được xử lý bởi tiến trình khác; thử lại sau")
        try:
            yield
        finally:
            self.store.release_lease(ctx.run.run_id, owner)

    def _guarded(self, ctx: _Ctx, fn: Callable[[], Any]) -> None:
        try:
            fn()
        except AmbiguousWriteError as e:
            self._fail(ctx, f"Ghi HRM chưa rõ kết quả ({e}); chạy plan_resume để đối soát")
        except HrmError as e:
            self._fail(ctx, str(e))

    def _fail(self, ctx: _Ctx, msg: str) -> None:
        msg = redact(msg)                              # R09: che token/mật khẩu + giới hạn độ dài trước khi lưu
        ctx.run.last_error = msg
        self._save_run(ctx)
        self._event(ctx, "error", {"message": msg})

    def _set_state(self, ctx: _Ctx, state: str, reason: str | None) -> None:
        changed = ctx.run.state != state
        ctx.run.state, ctx.run.wait_reason = state, reason
        self._save_run(ctx)
        if changed:
            self._event(ctx, "state", {"state": state, "reason": reason})

    def _save_run(self, ctx: _Ctx) -> None:
        if not ctx.dry:
            self.store.save_run(ctx.run)

    def _save_step(self, ctx: _Ctx, st: StepState) -> None:
        if not ctx.dry:
            self.store.save_step(ctx.run.run_id, st)

    def _event(self, ctx: _Ctx, kind: str, data: dict) -> None:
        if not ctx.dry:
            self.store.add_event(ctx.run.run_id, kind, self.actor, data, self.clock())

    def _view(self, ctx: _Ctx) -> RunView:
        rows = []
        for ps in ctx.plan.steps:
            st = ctx.steps[ps.step_id]
            rows.append({"step_id": ps.step_id, "name": ps.name, "is_gate": ps.is_gate, "gate_no": ps.gate_no,
                         "assignee_id": ps.assignee_id, "external": st.external, "op_state": st.op_state,
                         "task_id": st.task_id, "task_code": st.task_code, "completed": st.completed,
                         "content_rev": st.content_rev, "published": bool(st.published_hash)
                         and st.published_hash == st.content_hash})
        pending = [s.step_id for s in ctx.plan.steps if not s.is_gate and ctx.steps[s.step_id].op_state == "CREATED"
                   and not ctx.steps[s.step_id].content]
        r = ctx.run
        return RunView(run_id=r.run_id, work_code=r.work_code, state=r.state, wait_reason=r.wait_reason,
                       last_error=r.last_error, gates_passed=r.gates_passed, dry_run=ctx.dry, steps=rows,
                       pending_content=pending, actions=ctx.actions)
