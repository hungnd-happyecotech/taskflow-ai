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
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Callable, Literal, Protocol

from pydantic import TypeAdapter, ValidationError

from taskflow_ai.client import AmbiguousWriteError, HrmApiError, HrmClient, HrmError, ReadOnlyClient
from taskflow_ai.docx import DocMeta, render_docx
from taskflow_ai.safety import redact, safe_filename

from . import definition
from .models import ContentSection, Issue, Plan, PlanStep, Run, RunView, StepState, compute_hash
from .store import Store

ENTITY_TASK, GROUP_RESULT = 2, 1
_SECTIONS = TypeAdapter(list[ContentSection])
MAX_CONFIRMATION_AUDIT = 500
# Từ phủ định/từ chối: câu xác nhận chứa bất kỳ từ nào ⇒ bị từ chối (fail-closed, R04)
_NEGATION = re.compile(r"(?<!\w)(?:không|khong|chưa|chua|hủy|huỷ|huy|từ chối|tu choi|đừng|reject(?:ed)?|"
                       r"cancel(?:led)?|den(?:y|ied)|decline[d]?|no|not|never|don't|dont)(?!\w)", re.IGNORECASE)
# plan_cancel: 'hủy/cancel' là nội dung của lệnh, không phải phủ định; các từ phủ định/từ chối khác vẫn chặn
_NEGATION_CANCEL = re.compile(r"(?<!\w)(?:không|khong|chưa|chua|từ chối|tu choi|đừng|reject(?:ed)?|"
                              r"den(?:y|ied)|decline[d]?|no|not|never|don't|dont)(?!\w)", re.IGNORECASE)
_CANCEL_WORD = re.compile(r"(?<!\w)(?:hủy|huỷ|huy|cancel)(?!\w)", re.IGNORECASE)
# Duyệt cổng bằng lời tự nhiên: cần ý đồng ý; mã đầu mục chỉ bắt buộc khi có >1 run đang chờ cổng
_APPROVE_WORD = re.compile(r"(?<!\w)(?:duyệt|duyet|approve[d]?|ok|oke|okay|lgtm|đồng ý|dong y|hoàn tất|hoan tat|"
                           r"hoàn thành|hoan thanh|chốt|chot|xong|tiếp tục|tiep tuc|qua cổng|pass)(?!\w)", re.IGNORECASE)
_GATE_NO = re.compile(r"(?<!\w)(?:cổng|cong|gate)\s*(\d+)", re.IGNORECASE)
_CODE = re.compile(r"(?<![\w-])([a-z]+\d+-\d+)(?![\w-])", re.IGNORECASE)


class PlannerError(Exception):
    pass


def _count_steps(steps: list[dict]) -> int:
    return sum(1 + _count_steps(s.get("children") or []) for s in steps)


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
    def preview(self, work_code: str, template_id: str | None = None, apply_date: str | None = None, *,
                definition_path: str | None = None) -> Plan:
        """Đúng MỘT nguồn quy trình: ``definition_path`` (file định nghĩa cục bộ) hoặc ``template_id`` (mẫu HRM, được chuyển
        thành định nghĩa bằng cùng hàm với ``export_definition``). Kết quả là BẢN CHỤP cố định: sau ``start`` không bao giờ
        đọc lại mẫu/file."""
        if bool(template_id) == bool(definition_path):
            raise PlannerError("Cần đúng một nguồn quy trình: definition_path (file định nghĩa) hoặc template_id (mẫu HRM)")
        self._check_date(apply_date)
        plan = self._build_plan(work_code, apply_date, template_id=template_id, definition_path=definition_path)
        self.store.save_plan(plan)
        return plan

    @staticmethod
    def _check_date(apply_date: str | None) -> None:
        try:
            date.fromisoformat(apply_date or "")
        except ValueError:
            raise PlannerError("apply_date phải dạng YYYY-MM-DD") from None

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

    def _definition_from_template(self, template_id: str, apply_date: str) \
            -> tuple[dict, list[Issue], list[str], int | None]:
        """Đọc mẫu HRM (CHỈ ĐỌC) → định nghĩa. Vai trò suy từ tên chỉ ở đây, kèm cảnh báo."""
        items = self.client.template_apply_preview(template_id, apply_date)
        tpl = self.client.template_get_by_id(template_id) or {}
        ver = self._template_version(self.client, template_id, tpl)
        version = f"template-{template_id}-v{ver}" if ver is not None else f"template-{template_id}"
        defn, issues, warn = definition.from_template(items, tpl, ver, apply_date, version)
        return defn, issues, warn, ver

    def export_definition(self, template_id: str, out_path: str, apply_date: str | None = None,
                          overwrite: bool = False) -> dict:
        """Xuất mẫu HRM thành file định nghĩa (không ghi HRM). ``apply_date`` chỉ là mốc tính ``day`` (mặc định hôm nay)."""
        ref = apply_date or date.today().isoformat()
        self._check_date(ref)
        out = Path(out_path).expanduser()
        if out.exists() and not overwrite:
            raise PlannerError(f"File {out} đã tồn tại; truyền overwrite=true để ghi đè")
        defn, _issues, warn, _ver = self._definition_from_template(template_id, ref)
        if not defn["steps"]:
            raise PlannerError(f"Mẫu {template_id} không có việc nào (preview rỗng)")
        problems = [f"{i.code}: {i.message}" for i in definition.validate(defn)]
        try:
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(json.dumps(defn, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        except OSError as e:
            raise PlannerError(f"Không ghi được {out}: {e.strerror or e}") from None
        return {"path": str(out), "name": defn["name"], "version": defn["version"], "sha256": definition.sha256_of(defn),
                "steps": _count_steps(defn["steps"]),
                "warnings": warn, "problems": problems}

    def _build_plan(self, work_code: str, apply_date: str, *, template_id: str | None = None,
                    definition_path: str | None = None) -> Plan:
        extra: list[Issue] = []
        tpl_version = None
        if definition_path:
            try:
                defn = definition.load_file(definition_path)
            except definition.DefinitionError as e:
                raise PlannerError(str(e)) from None
            source = "file"
        else:
            defn, extra, _warn, tpl_version = self._definition_from_template(template_id, apply_date)
            source = "template"
        issues = definition.validate(defn) + extra
        broken = any(i.level == "error" for i in issues)
        parent = self.client.task_find_by_code(work_code)
        statuses = self.client.task_status_get_all()
        default_status = self._initial_status_id(statuses)
        initial_ok = {str(s["id"]) for s in statuses if s.get("id") and not s.get("isComplete")
                      and not s.get("isOutProcess")}
        if not parent:
            issues.append(Issue(level="error", code="PARENT_NOT_FOUND",
                                message=f"Không tìm thấy task đầu mục {work_code} trên HRM"))
        steps: list[PlanStep] = []
        gates: dict[int, str] = {}
        if not broken:
            steps = definition.flatten(defn, apply_date, self.actor)       # runner = chủ token đang chạy
            replaced = [s for s in steps if s.status_id and s.status_id not in initial_ok]
            if replaced:
                issues.append(Issue(level="warning", code="STATUS_REPLACED",
                                    message=f"{len(replaced)} việc có status_id là trạng thái kết thúc/không hợp lệ "
                                            f"khi tạo (kể cả Cổng); thay bằng trạng thái khởi tạo {default_status}"))
            if default_status is None:
                issues.append(Issue(level="error", code="NO_STATUS",
                                    message="HRM không có trạng thái khởi tạo hợp lệ (isComplete=false, isOutProcess=false)"))
            for s in steps:                     # C07/N01: chỉ nhận trạng thái KHỞI TẠO hợp lệ (kể cả việc Cổng)
                s.status_id = s.status_id if s.status_id in initial_ok else default_status
            gates = {s.gate_no: s.step_id for s in steps if s.is_gate}
        sha = definition.sha256_of(defn)
        core = {"work_code": work_code, "template_id": template_id, "template_version": tpl_version,
                "definition_sha256": sha, "apply_date": apply_date, "parent_task_id": parent and parent["id"],
                "steps": [s.model_dump() for s in steps]}
        h = compute_hash(core)
        fmt = defn.get("title_format")
        return Plan(plan_id=f"plan_{h[:16]}", plan_hash=h, work_code=work_code, template_id=template_id,
                    template_version=tpl_version, definition=defn, definition_sha256=sha,
                    definition_version=defn.get("version") if isinstance(defn.get("version"), str) else None,
                    definition_source=source, definition_path=definition_path,
                    title_format=fmt if isinstance(fmt, str) and not broken else definition.DEFAULT_TITLE_FORMAT,
                    apply_date=apply_date, parent_task_id=parent and parent["id"],
                    parent_title=parent and parent.get("title"), project_id=parent and parent.get("projectId"),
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
            raise PlannerError(f"{plan.work_code} đã có run đang chạy (1 run chưa kết thúc / mã đầu mục); dùng plan_resume "
                               f"hoặc plan_cancel rồi tạo run mới")
        rid = f"run_{uuid.uuid4().hex[:12]}"
        run = Run(run_id=rid, work_code=plan.work_code, request_id=request_id, owner_user_id=self.actor,
                  plan_id=plan.plan_id, key_ns=rid if self.store.count_runs(plan.work_code) else "")
        steps = {s.step_id: StepState(step_id=s.step_id, external=bool(s.assignee_id and s.assignee_id != self.actor))
                 for s in plan.steps}
        if draft:
            run.state, run.wait_reason = "DRAFT_PLAN", self._DRAFT_WAIT
        ctx = _Ctx(run, plan, steps, dry_run, ReadOnlyClient(self.client) if dry_run else self.client)
        if not dry_run:
            self.store.insert_run(run, list(steps.values()))
            self._event(ctx, "run_created", {"plan_id": plan.plan_id, "plan_hash": plan.plan_hash,
                                              "request_id": request_id, "definition_sha256": plan.definition_sha256,
                                              "definition_version": plan.definition_version, "draft": draft})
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

    def resume(self, run_id: str, dry_run: bool = False) -> RunView:
        ctx = self._load(run_id, dry_run)
        with self._locked(ctx):
            if not dry_run:
                ctx = self._load(run_id, False)
            self._advance(ctx)
        return self._view(ctx)

    def status(self, run_id: str) -> RunView:
        return self._view(self._load(run_id, False))

    # =============================================================== nội dung
    def submit_content(self, run_id: str, step_id: str, revision: int, sections: list) -> RunView:
        ctx = self._load(run_id, False)
        self._not_cancelled(ctx)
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

    @staticmethod
    def _not_cancelled(ctx: _Ctx) -> None:
        if ctx.run.state == "CANCELLED":
            raise PlannerError(f"Run {ctx.run.run_id} đã hủy; không thao tác thêm (tạo run mới nếu cần)")

    def _approve_checks(self, ctx: _Ctx, gate_no: int) -> tuple[StepState, str | None]:
        self._not_cancelled(ctx)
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
        if via != "elicitation":
            self._check_gate_text(ctx, gate_no, t)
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

    def _check_gate_text(self, ctx: _Ctx, gate_no: int, t: str) -> None:
        """Lời duyệt tự nhiên ("duyệt", "ok", "hoàn tất"…) được nhận khi run đang chờ đúng cổng này. Từ chối khi:
        không có ý đồng ý; nêu cổng khác; nêu mã không thuộc run; hoặc có >1 run đang chờ cổng mà câu không nêu mã."""
        wc = ctx.run.work_code.lower()
        own = {wc} | {(s.task_code or "").lower() for s in ctx.steps.values() if s.task_code}

        def reject(why: str, msg: str) -> None:
            self._event(ctx, "gate_approve_rejected", {"gate_no": gate_no, "reason": why})
            raise PlannerError(msg)

        if not _APPROVE_WORD.search(t):
            reject("thiếu ý đồng ý", f"Cần xác nhận của người dùng là duyệt cổng {gate_no} của {ctx.run.work_code}")
        if any(int(n) != gate_no for n in _GATE_NO.findall(t)):
            reject("nêu cổng khác", f"Câu xác nhận nêu cổng khác với cổng {gate_no} đang chờ; không duyệt")
        codes = {c.lower() for c in _CODE.findall(t)}
        if codes - own:
            reject("nêu mã khác", f"Câu xác nhận nêu mã không thuộc {ctx.run.work_code}; không duyệt")
        waiting = [r for r in self.store.active_runs() if r.state.startswith("WAIT_GATE_")]
        if len(waiting) > 1 and not codes & own:
            reject("nhiều run đang chờ, thiếu mã",
                   "Có nhiều run đang chờ duyệt cổng: cần nêu mã đầu mục ("
                   + ", ".join(sorted(r.work_code for r in waiting)) + ")")

    # =============================================================== hủy run / gắn việc có sẵn
    def _owner_only(self, ctx: _Ctx, what: str) -> None:
        if self.actor != ctx.run.owner_user_id:
            raise PlannerError(f"Chỉ chủ run ({ctx.run.owner_user_id}) mới được {what}")

    def _check_confirmation(self, ctx: _Ctx, text: str, via: str, action: str, needs: list[tuple[re.Pattern | str, str]],
                            negation: re.Pattern = _NEGATION) -> None:
        """Cùng cơ chế với duyệt cổng: elicitation (via) thì tin; còn lại câu chữ phải chứa mã đầu mục + các cụm
        bắt buộc, và không chứa từ phủ định/từ chối (fail-closed)."""
        if via == "elicitation":
            return
        t = (text or "").lower()
        if negation.search(t):
            self._event(ctx, f"{action}_rejected", {"reason": "xác nhận chứa phủ định/từ chối"})
            raise PlannerError("Xác nhận chứa từ phủ định/từ chối (không/chưa/reject/đừng…); không thực hiện")
        wc = ctx.run.work_code
        missing = [d for n, d in needs if not (n.search(t) if isinstance(n, re.Pattern) else n.lower() in t)]
        if len(t) < 10 or wc.lower() not in t or missing:
            self._event(ctx, f"{action}_rejected", {"reason": "thiếu xác nhận tường minh"})
            raise PlannerError("Cần xác nhận tường minh của người dùng, nêu rõ mã " + wc
                               + "".join(f" và {d}" for _, d in needs))

    def _created_tasks(self, ctx: _Ctx) -> list[dict]:
        return [{"step_id": ps.step_id, "name": ps.name, "task_id": ctx.steps[ps.step_id].task_id,
                 "task_code": ctx.steps[ps.step_id].task_code, "op_state": ctx.steps[ps.step_id].op_state}
                for ps in ctx.plan.steps if ctx.steps[ps.step_id].op_state != "PLANNED"]

    def cancel_run(self, run_id: str, user_confirmation: str, *, via: str = "confirmation_text") -> RunView:
        """Kết thúc run (CANCELLED). KHÔNG xóa/sửa gì trên HRM; trả danh sách việc đã tạo. Mã đầu mục được dùng lại cho run mới."""
        ctx = self._load(run_id, False)
        self._owner_only(ctx, "hủy run")
        if ctx.run.state in ("DONE", "CANCELLED"):
            raise PlannerError(f"Run {run_id} đã {ctx.run.state}; không hủy được")
        self._check_confirmation(ctx, user_confirmation, via, "cancel", [(_CANCEL_WORD, "từ 'hủy'")], _NEGATION_CANCEL)
        with self._locked(ctx):
            ctx = self._load(run_id, False)
            if ctx.run.state in ("DONE", "CANCELLED"):
                raise PlannerError(f"Run {run_id} đã {ctx.run.state}; không hủy được")
            created = self._created_tasks(ctx)
            self._event(ctx, "run_cancelled", {"via": via, "from_state": ctx.run.state, "created_tasks": created,
                                               "user_confirmation": redact(user_confirmation, MAX_CONFIRMATION_AUDIT)})
            ctx.run.last_error = None
            self._set_state(ctx, "CANCELLED", "Đã hủy; việc đã tạo trên HRM được giữ nguyên (không xóa)")
        view = self._view(ctx)
        view.created_tasks = created
        return view

    def adopt_task(self, run_id: str, step_key: str, task_ref: str, user_confirmation: str, *,
                   kind: Literal["auto", "id", "code"] = "auto", via: str = "confirmation_text") -> RunView:
        """Gắn việc ĐÃ CÓ trên HRM vào bước chưa tạo (DRAFT_PLAN hoặc đang chạy). Kiểm: tồn tại, đúng chỗ (gốc: thuộc nhóm
        của đầu mục & không có cha; con: con của việc của bước cha), chưa gắn bước khác. Không ghi HRM."""
        ctx = self._load(run_id, False)
        self._owner_only(ctx, "gắn việc vào run")
        if ctx.run.state in ("DONE", "CANCELLED"):
            raise PlannerError(f"Run {run_id} đã {ctx.run.state}; không gắn thêm việc")
        ps = next((s for s in ctx.plan.steps if s.step_id == step_key), None)
        if not ps:
            raise PlannerError(f"Run không có bước '{step_key}' (kiểm tra key trong định nghĩa quy trình)")
        self._check_confirmation(ctx, user_confirmation, via, "adopt", [(step_key, f"bước '{step_key}'")])
        task = self._lookup_task(task_ref, kind)
        with self._locked(ctx):
            ctx = self._load(run_id, False)
            st = ctx.steps[step_key]
            if st.op_state != "PLANNED":
                raise PlannerError(f"Bước {step_key} đã có việc ({st.task_code or st.task_id or st.op_state}); không gắn thêm")
            plan, tid = ctx.plan, task["id"]
            if ps.parent_step_id is None:
                if task.get("parentTaskId") or task.get("templateTaskId") != plan.parent_task_id:
                    raise PlannerError(f"Việc {task.get('code')} không thuộc nhóm của đầu mục {plan.work_code} "
                                       f"(việc gốc phải có templateTaskId = task đầu mục và không có cha)")
            else:
                pt = ctx.steps[ps.parent_step_id].task_id
                if not pt:
                    raise PlannerError(f"Bước cha {ps.parent_step_id} chưa có việc; gắn/tạo bước cha trước")
                if task.get("parentTaskId") != pt:
                    raise PlannerError(f"Việc {task.get('code')} không phải con của việc của bước cha {ps.parent_step_id}")
            other = next((k for k, s in ctx.steps.items() if s.task_id == tid), None)
            if other:
                raise PlannerError(f"Việc {task.get('code')} đã gắn bước {other} trong run này")
            if plan.project_id and task.get("projectId") and task["projectId"] != plan.project_id:
                raise PlannerError(f"Việc {task.get('code')} thuộc dự án khác với đầu mục {plan.work_code}")
            notes: list[str] = []
            done = _is_complete(task)
            st.op_state, st.task_id, st.task_code = "CREATED", tid, task.get("code")
            if done and not ps.is_gate and not ps.is_approval:
                st.auto_completed = True                    # đã hoàn thành sẵn trên HRM ⇒ không PATCH lại
            if task.get("assigneeId") != ps.assignee_id:
                notes.append(f"Người nhận trên HRM ({task.get('assigneeId')}) khác kế hoạch ({ps.assignee_id})")
            if ps.is_gate and done:
                by = task.get("completedById")
                if by and by == ps.assignee_id and task.get("assigneeId") == ps.assignee_id:
                    notes.append(f"Cổng {ps.gate_no} đã hoàn thành bởi người duyệt {by}: tính là đã duyệt")
                else:
                    notes.append(f"Cổng {ps.gate_no} đã hoàn thành nhưng completedById={by} không khớp người duyệt "
                                 f"{ps.assignee_id}: KHÔNG tính là đã duyệt, người duyệt cần hoàn thành lại cổng")
            self._save_step(ctx, st)
            self._event(ctx, "task_adopted_manual", {
                "step_id": step_key, "task_id": tid, "code": st.task_code, "via": via, "complete": done,
                "user_confirmation": redact(user_confirmation, MAX_CONFIRMATION_AUDIT)})
            self._advance(ctx)                              # DRAFT_PLAN: no-op; đang chạy: đi tiếp (không tạo lại việc này)
        view = self._view(ctx)
        view.notes = notes
        return view

    def _lookup_task(self, ref: str, kind: str) -> dict:
        if not re.fullmatch(r"[A-Za-z0-9._:-]{1,64}", ref or ""):      # đi vào URL ⇒ chỉ ký tự an toàn
            raise PlannerError("Mã/ID việc chỉ gồm chữ, số và . _ : -")
        task = None
        if kind in ("auto", "id"):
            try:
                task = self.client.task_get_by_id(ref)
            except HrmApiError:
                task = None
        if not task and kind in ("auto", "code"):
            task = self.client.task_find_by_code(ref)
        if not task or not task.get("id"):
            raise PlannerError(f"Không tìm thấy việc '{ref}' trên HRM")
        return task

    # =============================================================== lõi
    def _advance(self, ctx: _Ctx) -> None:
        if ctx.run.state in ("DONE", "DRAFT_PLAN", "CANCELLED"):   # DRAFT_PLAN: chưa chốt ⇒ không ghi HRM; CANCELLED: đã hủy
            return
        self._guarded(ctx, lambda: self._advance_inner(ctx))

    def _advance_inner(self, ctx: _Ctx) -> None:
        ctx.run.last_error = None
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
            # key bước (ổn định, duy nhất trong định nghĩa); run thứ 2 trở đi của cùng mã (sau plan_cancel/DONE) thêm
            # run_id để không đụng khóa của run cũ (replay nhầm / 409)
            ns = ctx.run.key_ns
            st.create_key = idempotency_key(self.client.tenant, plan.work_code, f"{ns}:{ps.step_id}" if ns else ps.step_id)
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
            title = definition.render_title(plan.title_format, ps.name, plan.work_code, plan.parent_title)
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

    def _compose_gate_content(self, ctx: _Ctx, gate: PlanStep, st: StepState) -> None:
        """Việc Cổng chưa có nội dung do người soạn (content_rev == 0) ⇒ tự tổng hợp từ nội dung các việc con cùng cha
        (không phải Cổng) để người duyệt có đủ kế hoạch ngay trong việc Cổng. Soạn riêng cho Cổng (rev ≥ 1) thì giữ nguyên."""
        if not gate.is_gate or st.content_rev != 0:
            return
        secs: list[ContentSection] = []
        for sib in ctx.plan.steps:
            if sib.parent_step_id != gate.parent_step_id or sib.is_gate or sib.step_id == gate.step_id:
                continue
            for s in ctx.steps[sib.step_id].content or []:
                secs.append(ContentSection(heading=f"{sib.name} — {s.heading}"[:200], text=s.text))
        if not secs:
            return
        h = hashlib.sha256(json.dumps([s.model_dump() for s in secs], ensure_ascii=False, sort_keys=True).encode()).hexdigest()
        if h != st.content_hash:
            st.content, st.content_hash = secs, h

    def _publish_eligible(self, ctx: _Ctx) -> None:
        final = ctx.run.state in ("PUBLISH_ALL", "DONE")
        for ps in ctx.plan.steps:
            st = ctx.steps[ps.step_id]
            self._compose_gate_content(ctx, ps, st)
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
