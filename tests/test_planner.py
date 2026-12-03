"""Planner: máy trạng thái bền, cổng, người khác, resume sau crash, dry-run, audit."""
import sqlite3

import pytest

from taskflow_ai.client import AmbiguousWriteError, HrmClient
from taskflow_ai.planner import Planner, PlannerError, Store
from taskflow_ai.planner.service import DirectTaskCreator
from tests.fake_hrm import COMPLETE, FakeHrm, preview_fixture

WORK = "DA001-507"


class Crash(BaseException):
    """Mô phỏng tiến trình bị kill (không bị `except Exception` bắt)."""


def client_for(fake, user):
    return HrmClient("https://hrm.test", f"tok-{user}", transport=fake.transport, sleep=lambda s: None)


def planner_for(fake, db, user="u-dev", **kw):
    return Planner(Store(db), client_for(fake, user), complete_status_id=COMPLETE, **kw)


@pytest.fixture
def fake():
    return FakeHrm(preview_fixture())


@pytest.fixture
def db(tmp_path):
    return str(tmp_path / "state.db")


def started(fake, db, user="u-dev", **kw):
    p = planner_for(fake, db, user, **kw)
    plan = p.preview(WORK, "tpl-1", "2026-12-01")
    run = p.start(plan.plan_id, plan.plan_hash, request_id="req-1")
    return p, plan, run


def task_by_step(fake, step_id):
    ts = fake.tasks_with_tag(f"planner:{WORK}:{step_id}")
    assert len(ts) <= 1, f"trùng task cho {step_id}"
    return ts[0] if ts else None


def created_steps(fake):
    return sorted(t["tags"].split("planner:")[1].split(":")[1] for t in fake.tasks.values()
                  if "planner:" in (t.get("tags") or ""))


# ---------------------------------------------------------------- preview (A1)
def test_preview_builds_deterministic_plan_without_writes(fake, db):
    p = planner_for(fake, db)
    a = p.preview(WORK, "tpl-1", "2026-12-01")
    b = p.preview(WORK, "tpl-1", "2026-12-01")
    assert a.plan_hash == b.plan_hash and a.plan_id == b.plan_id
    assert [s.step_id for s in a.steps if s.root_index == 0] == ["d1", "d1a", "d1g"]
    assert [s.step_id for s in a.steps if s.parent_step_id is None] == ["d1", "d2", "d3", "d4"]
    assert a.gates == {1: "d1g", 2: "d4g"}
    assert a.parent_task_id == fake.parent_id and a.template_version == 3
    assert not [i for i in a.issues if i.level == "error"]
    assert fake.writes == []


def test_preview_flags_missing_parent_gate_and_assignee(db):
    items = [i for i in preview_fixture() if "Cổng" not in i["title"]]
    items[0]["assigneeId"] = None
    f = FakeHrm(items)
    plan = planner_for(f, db).preview("DA999-1", "tpl-1", "2026-12-01")
    codes = {i.code for i in plan.issues if i.level == "error"}
    assert {"PARENT_NOT_FOUND", "NO_GATE"} <= codes
    assert "NO_ASSIGNEE" not in codes                      # chưa có người nhận ⇒ mặc định chủ token (cảnh báo)


def test_unassigned_steps_default_to_token_owner_including_gates(db):
    items = preview_fixture()
    for i in items:
        if i["templateDetailId"] in ("d1", "d1g"):
            i["assigneeId"] = i["assigneeName"] = None
    f = FakeHrm(items)
    plan = planner_for(f, db, "u-dev").preview(WORK, "tpl-1", "2026-12-01")
    by = {s.step_id: s for s in plan.steps}
    assert by["d1"].assignee_id == "u-dev" and by["d1g"].assignee_id == "u-dev"
    assert by["d2"].assignee_id == "u-dev" and by["d3"].assignee_id == "u-ba"       # đã có người nhận thì giữ nguyên
    assert not plan.errors
    assert {i.code for i in plan.issues if i.level == "warning"} >= {"ASSIGNEE_DEFAULTED"}


def test_start_refuses_plan_with_errors(db):
    f = FakeHrm([i for i in preview_fixture() if "Cổng" not in i["title"]])
    p = planner_for(f, db)
    plan = p.preview(WORK, "tpl-1", "2026-12-01")
    with pytest.raises(PlannerError, match="NO_GATE"):
        p.start(plan.plan_id, plan.plan_hash, request_id="r")
    assert f.writes == []


def test_start_rejects_wrong_hash(fake, db):
    p = planner_for(fake, db)
    plan = p.preview(WORK, "tpl-1", "2026-12-01")
    with pytest.raises(PlannerError, match="hash"):
        p.start(plan.plan_id, "deadbeef", request_id="r")


# ---------------------------------------------------------------- A2: dừng ở cổng 1
def test_start_creates_first_item_and_children_then_stops_at_gate1(fake, db):
    p, plan, run = started(fake, db)
    assert run.state == "WAIT_GATE_1"
    assert created_steps(fake) == ["d1", "d1a", "d1g"]
    root = task_by_step(fake, "d1")
    assert root["templateTaskId"] == fake.parent_id and not root.get("parentTaskId") and root["assigneeId"] == "u-dev"
    assert task_by_step(fake, "d1a")["parentTaskId"] == root["id"]
    assert fake.write_count("/api/task/update-status") == 0


def test_gate_does_not_pass_by_itself_or_by_resume(fake, db):
    p, _, run = started(fake, db)
    for _ in range(3):
        run = p.resume(run.run_id)
    assert run.state == "WAIT_GATE_1" and created_steps(fake) == ["d1", "d1a", "d1g"]
    assert fake.write_count("/api/task/update-status") == 0


def test_gate_completed_by_wrong_person_is_not_accepted(fake, db):
    p, _, run = started(fake, db)
    fake.complete(task_by_step(fake, "d1g")["id"], by="u-dev")      # agent/người yêu cầu tự đặt
    run = p.resume(run.run_id)
    assert run.state == "WAIT_GATE_1" and "u-lead" in run.last_error
    assert created_steps(fake) == ["d1", "d1a", "d1g"]


def test_gate_reassigned_to_other_user_is_not_accepted(fake, db):
    p, _, run = started(fake, db)
    g = task_by_step(fake, "d1g")
    g["assigneeId"] = "u-dev"
    fake.complete(g["id"], by="u-dev")
    assert p.resume(run.run_id).state == "WAIT_GATE_1"


def test_cancelled_gate_is_not_a_pass(fake, db):
    p, _, run = started(fake, db)
    task_by_step(fake, "d1g")["statusId"] = "st-cancel"
    assert p.resume(run.run_id).state == "WAIT_GATE_1"


# ---------------------------------------------------------------- A3: người khác
def test_after_gate1_creates_next_then_waits_for_other_assignee(fake, db):
    p, _, run = started(fake, db)
    fake.complete(task_by_step(fake, "d1g")["id"], by="u-lead")
    run = p.resume(run.run_id)
    assert run.state == "WAIT_EXTERNAL"
    assert created_steps(fake) == ["d1", "d1a", "d1g", "d2", "d2a", "d3"]
    assert "u-ba" in run.wait_reason
    assert task_by_step(fake, "d4") is None            # chưa tạo việc kế của người khác


def test_external_content_stays_internal_draft_until_complete_and_gate2(fake, db):
    p, _, run = started(fake, db)
    fake.complete(task_by_step(fake, "d1g")["id"], by="u-lead")
    run = p.resume(run.run_id)
    atts = lambda: fake.write_count("/api/attachment/create")
    p.submit_content(run.run_id, "d3", 0, [{"heading": "Kế hoạch test", "text": "TC1"}])
    assert atts() == 0
    fake.complete(task_by_step(fake, "d3")["id"], by="u-ba")
    run = p.resume(run.run_id)
    assert run.state == "WAIT_GATE_2" and atts() == 0
    assert created_steps(fake)[-2:] == ["d4", "d4g"]


def test_own_content_published_as_soon_as_task_exists_others_stay_draft(fake, db):
    p, _, run = started(fake, db)
    p.submit_content(run.run_id, "d1a", 0, [{"heading": "Đặc tả", "text": "nội dung"}])
    t = task_by_step(fake, "d1a")                                   # việc của chính chủ run: đăng ngay, không chờ Cổng 1
    assert sorted(a["entityId"] for a in fake.attachments.values()) == sorted([t["id"], task_by_step(fake, "d1g")["id"]])
    assert all(a["fileGroup"] == 1 for a in fake.attachments.values())
    fake.complete(task_by_step(fake, "d1g")["id"], by="u-lead")
    p.resume(run.run_id)
    assert len(fake.attachments) == 2                               # resume không đăng thêm/trùng (d1a + Cổng)


# ---------------------------------------------------------------- A4: cổng 2 → publish toàn bộ
def run_to_gate2(fake, p, run):
    fake.complete(task_by_step(fake, "d1g")["id"], by="u-lead")
    run = p.resume(run.run_id)
    fake.complete(task_by_step(fake, "d3")["id"], by="u-ba")
    return p.resume(run.run_id)


def test_gate2_publishes_everything_and_done(fake, db):
    p, _, run = started(fake, db)
    run = run_to_gate2(fake, p, run)
    assert run.state == "WAIT_GATE_2"
    non_gate = ["d1", "d1a", "d2", "d2a", "d3", "d4"]
    for s in non_gate:
        p.submit_content(run.run_id, s, 0, [{"heading": s, "text": "x"}])
    fake.complete(task_by_step(fake, "d4g")["id"], by="u-lead")
    run = p.resume(run.run_id)
    assert run.state == "DONE"
    owners = sorted(a["entityId"] for a in fake.attachments.values())
    d1g = task_by_step(fake, "d1g")["id"]                          # Cổng 1 tự tổng hợp từ việc con cùng cha
    assert owners == sorted([task_by_step(fake, s)["id"] for s in non_gate] + [d1g])
    assert fake.write_count("/api/attachment/create") == 7


def test_gate2_with_missing_content_waits_in_publish_all(fake, db):
    p, _, run = started(fake, db)
    run = run_to_gate2(fake, p, run)
    p.submit_content(run.run_id, "d3", 0, [{"heading": "a", "text": "b"}])
    fake.complete(task_by_step(fake, "d4g")["id"], by="u-lead")
    run = p.resume(run.run_id)
    assert run.state == "PUBLISH_ALL" and "d1" in run.pending_content
    for s in ["d1", "d1a", "d2", "d2a", "d4"]:
        p.submit_content(run.run_id, s, 0, [{"heading": s, "text": "x"}])
    assert p.status(run.run_id).state == "DONE"


def test_submit_content_revision_conflict_and_schema(fake, db):
    p, _, run = started(fake, db)
    p.submit_content(run.run_id, "d1a", 0, [{"heading": "a", "text": "b"}])
    with pytest.raises(PlannerError, match="revision"):
        p.submit_content(run.run_id, "d1a", 0, [{"heading": "a", "text": "c"}])
    with pytest.raises(PlannerError):
        p.submit_content(run.run_id, "d1a", 1, [])
    with pytest.raises(PlannerError, match="step"):
        p.submit_content(run.run_id, "nope", 0, [{"heading": "a", "text": "b"}])
    p.submit_content(run.run_id, "d1g", 0, [{"heading": "a", "text": "b"}])   # Cổng nhận nội dung mô tả kế hoạch


def test_revised_content_replaces_attachment(fake, db):
    p, _, run = started(fake, db)
    fake.complete(task_by_step(fake, "d1g")["id"], by="u-lead")
    p.resume(run.run_id)
    p.submit_content(run.run_id, "d1a", 0, [{"heading": "v1", "text": "x"}])
    p.submit_content(run.run_id, "d1a", 1, [{"heading": "v2", "text": "y"}])
    mine = [a for a in fake.attachments.values() if a["entityId"] == task_by_step(fake, "d1a")["id"]]
    assert len(mine) == 1 and "-v2-" in mine[0]["fileName"] and mine[0]["fileName"].endswith(".docx")


# ---------------------------------------------------------------- A5: idempotency / resume
def test_start_is_idempotent_by_request_id_and_one_run_per_work_code(fake, db):
    p, plan, run = started(fake, db)
    again = p.start(plan.plan_id, plan.plan_hash, request_id="req-1")
    assert again.run_id == run.run_id
    with pytest.raises(PlannerError, match="đã có run"):
        p.start(plan.plan_id, plan.plan_hash, request_id="req-2")
    p.resume(run.run_id)
    p.resume(run.run_id)
    assert created_steps(fake) == ["d1", "d1a", "d1g"]


class CrashAfterCommit(DirectTaskCreator):
    """Task đã tạo trên HRM nhưng tiến trình chết trước khi planner kịp lưu task_id."""
    def __init__(self, client, crash_on_step):
        super().__init__(client)
        self.crash_on = crash_on_step

    def create(self, payload, idempotency_key):
        out = super().create(payload, idempotency_key)
        if payload["tags"].endswith(f":{self.crash_on}"):
            raise Crash()
        return out


@pytest.mark.parametrize("crash_step", ["d1", "d1a", "d1g"])
def test_kill_midway_then_resume_creates_no_duplicates(fake, db, crash_step):
    p1 = planner_for(fake, db)
    p1._creator = CrashAfterCommit(p1.client, crash_step)
    plan = p1.preview(WORK, "tpl-1", "2026-12-01")
    with pytest.raises(Crash):
        p1.start(plan.plan_id, plan.plan_hash, request_id="req-1")
    assert task_by_step(fake, crash_step) is not None            # đã commit trên HRM
    p2 = planner_for(fake, db)                                   # tiến trình mới, cùng SQLite
    run_id = p2.store.run_by_work_code(WORK).run_id
    p2.store.force_release_lease(run_id)                         # lease của tiến trình đã chết
    run = p2.resume(run_id)
    assert run.state == "WAIT_GATE_1"
    assert created_steps(fake) == ["d1", "d1a", "d1g"]           # đúng 1 task mỗi bước
    assert p2.resume(run_id).state == "WAIT_GATE_1" and len(fake.tasks) == 4


def test_ambiguous_timeout_after_commit_is_reconciled(fake, db):
    fake.drop_after_commit.add("/api/task/create")
    p = planner_for(fake, db)
    plan = p.preview(WORK, "tpl-1", "2026-12-01")
    run = p.start(plan.plan_id, plan.plan_hash, request_id="r")
    assert run.state != "WAIT_GATE_1" or run.last_error is None
    run = p.resume(run.run_id)
    assert run.state == "WAIT_GATE_1"
    assert created_steps(fake) == ["d1", "d1a", "d1g"]


def test_dead_process_lease_expires(fake, db):
    now = {"t": 1000.0}
    p, _, run = started(fake, db, clock=lambda: now["t"])
    assert p.store.acquire_lease(run.run_id, "dead-owner", now["t"] + 120, now["t"])
    with pytest.raises(PlannerError, match="đang được xử lý"):
        p.resume(run.run_id)
    now["t"] += 500
    assert p.resume(run.run_id).state == "WAIT_GATE_1"


def test_state_persists_across_planner_instances(fake, db):
    p, _, run = started(fake, db)
    fake.complete(task_by_step(fake, "d1g")["id"], by="u-lead")
    p2 = planner_for(fake, db)
    assert p2.status(run.run_id).state == "WAIT_GATE_1"
    assert p2.resume(run.run_id).state == "WAIT_EXTERNAL"


# ---------------------------------------------------------------- dry-run
def test_dry_run_never_writes_hrm_nor_state(fake, db):
    p = planner_for(fake, db)
    plan = p.preview(WORK, "tpl-1", "2026-12-01")
    run = p.start(plan.plan_id, plan.plan_hash, request_id="r", dry_run=True)
    assert run.dry_run and [a["action"] for a in run.actions].count("create_task") == 3
    assert fake.writes == [] and len(fake.tasks) == 1
    assert p.store.run_by_work_code(WORK) is None


def test_dry_run_resume_reports_next_actions_without_writing(fake, db):
    p, _, run = started(fake, db)
    fake.complete(task_by_step(fake, "d1g")["id"], by="u-lead")
    before_writes, before_events = len(fake.writes), len(p.store.events(run.run_id))
    d = p.resume(run.run_id, dry_run=True)
    assert [a["step_id"] for a in d.actions if a["action"] == "create_task"] == ["d2", "d2a", "d3"]
    assert len(fake.writes) == before_writes
    assert len(p.store.events(run.run_id)) == before_events
    assert p.status(run.run_id).state == "WAIT_GATE_1"          # trạng thái bền không đổi


# ---------------------------------------------------------------- phê duyệt cổng qua chat
GOOD = "Tôi duyệt Cổng 1 của DA001-507, đồng ý chuyển sang giai đoạn sau"


def test_approve_gate_rejects_text_without_consent_or_pointing_elsewhere(fake, db):
    p, _, run = started(fake, db)
    lead = planner_for(fake, db, "u-lead")
    for bad in ["", "xem lại giúp tôi", "Tôi duyệt Cổng 2 của DA001-507", "duyệt DA999-1 đi"]:
        with pytest.raises(PlannerError, match="xác nhận"):
            lead.approve_gate(run.run_id, 1, bad)
    assert fake.write_count("/api/task/update-status") == 0


@pytest.mark.parametrize("text", ["duyệt đi", "ok", "hoàn tất công việc đi", "duyệt cổng 1 và hoàn tất"])
def test_approve_gate_accepts_natural_consent_when_run_waits_at_that_gate(fake, db, text):
    p, _, run = started(fake, db)
    assert planner_for(fake, db, "u-lead").approve_gate(run.run_id, 1, text).gates_passed == 1


def test_approve_gate_needs_work_code_when_several_runs_wait_at_gates(fake, db):
    p, _, run = started(fake, db)
    other = p.store.get_run(run.run_id).model_copy(update={"run_id": "run_000000000002", "work_code": "DA999-1",
                                                           "request_id": "req-other"})
    p.store.insert_run(other, [])
    lead = planner_for(fake, db, "u-lead")
    with pytest.raises(PlannerError, match="DA001-507, DA999-1"):
        lead.approve_gate(run.run_id, 1, "duyệt đi")
    assert lead.approve_gate(run.run_id, 1, "duyệt DA001-507 đi").gates_passed == 1


def test_only_the_gate_approver_can_approve_with_own_token(fake, db):
    p, _, run = started(fake, db)
    with pytest.raises(PlannerError, match="u-lead"):
        p.approve_gate(run.run_id, 1, GOOD)                     # u-dev không phải người duyệt
    assert fake.write_count("/api/task/update-status") == 0
    lead = planner_for(fake, db, "u-lead")
    out = lead.approve_gate(run.run_id, 1, GOOD)
    assert out.state == "WAIT_EXTERNAL"
    g = task_by_step(fake, "d1g")
    assert g["statusId"] == COMPLETE and g["completedById"] == "u-lead"
    assert fake.write_count("/api/task/update-status") == 1


def test_cannot_approve_future_gate_and_audit_records_approver(fake, db):
    p, _, run = started(fake, db)
    lead = planner_for(fake, db, "u-lead")
    with pytest.raises(PlannerError, match="cổng 2"):
        lead.approve_gate(run.run_id, 2, "Tôi duyệt Cổng 2 của DA001-507 nhé")
    lead.approve_gate(run.run_id, 1, GOOD)
    ev = [e for e in lead.store.events(run.run_id) if e["kind"] == "gate_approved"]
    assert len(ev) == 1 and ev[0]["actor"] == "u-lead" and GOOD in ev[0]["data"]["user_confirmation"]


def test_stranger_cannot_touch_run(fake, db):
    p, _, run = started(fake, db)
    with pytest.raises(PlannerError, match="quyền"):
        planner_for(fake, db, "u-ba").resume(run.run_id)
    with pytest.raises(PlannerError, match="quyền"):
        planner_for(fake, db, "u-ba").status(run.run_id)


# ---------------------------------------------------------------- audit
def test_audit_log_is_append_only_and_records_hrm_writes(fake, db):
    p, _, run = started(fake, db)
    ev = p.store.events(run.run_id)
    kinds = [e["kind"] for e in ev]
    assert kinds.count("task_created") == 3 and "run_created" in kinds
    assert all(e["actor"] == "u-dev" for e in ev)
    con = sqlite3.connect(db)
    with pytest.raises(sqlite3.DatabaseError):
        con.execute("UPDATE events SET kind='x'")
    with pytest.raises(sqlite3.DatabaseError):
        con.execute("DELETE FROM events")


def test_hrm_error_response_recorded_not_crash(fake, db):
    p = planner_for(fake, db)
    plan = p.preview(WORK, "tpl-1", "2026-12-01")
    fake.preview_items[1]["title"] = ""           # việc con (không có tiền tố): HRM trả lỗi tiêu đề bắt buộc
    plan = p.preview(WORK, "tpl-1", "2026-12-01")
    run = p.start(plan.plan_id, plan.plan_hash, request_id="r")
    assert run.last_error and "Tiêu đề công việc bắt buộc" in run.last_error
    assert run.state == "PLANNED"
