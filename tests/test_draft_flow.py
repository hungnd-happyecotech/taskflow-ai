"""Quy trình chốt kế hoạch TRƯỚC khi tạo việc trên HRM (draft → plan_confirm), và việc 'Phê duyệt' chặn việc sau."""
import pytest

from taskflow_ai.planner import PlannerError
from taskflow_ai.planner.service import _is_complete
from tests.fake_hrm import FakeHrm, preview_fixture
from tests.test_planner import WORK, created_steps, db, fake, planner_for, task_by_step  # noqa: F401


def drafted(fake, db, user="u-dev"):
    p = planner_for(fake, db, user)
    plan = p.preview(WORK, "tpl-1", "2026-12-01")
    run = p.start(plan.plan_id, plan.plan_hash, request_id="req-draft", draft=True)
    return p, plan, run


def test_draft_start_writes_nothing_to_hrm_and_waits_for_confirm(fake, db):
    p, plan, run = drafted(fake, db)
    assert run.state == "DRAFT_PLAN" and "plan_confirm" in run.wait_reason
    assert fake.writes == [] and created_steps(fake) == []


def test_draft_survives_resume_and_does_not_create_tasks(fake, db):
    p, _, run = drafted(fake, db)
    for _ in range(2):
        run = p.resume(run.run_id)
    assert run.state == "DRAFT_PLAN" and fake.writes == []


def test_draft_accepts_content_edits_without_publishing(fake, db):
    p, _, run = drafted(fake, db)
    run = p.submit_content(run.run_id, "d1", 0, [{"heading": "Kế hoạch", "text": "v1"}])
    run = p.submit_content(run.run_id, "d1", 1, [{"heading": "Kế hoạch", "text": "v2 (đổi trước khi chốt)"}])
    assert run.state == "DRAFT_PLAN" and fake.writes == []


def test_confirm_creates_first_item_and_stops_at_gate1(fake, db):
    p, _, run = drafted(fake, db)
    run = p.confirm_plan(run.run_id)
    assert run.state == "WAIT_GATE_1"
    assert created_steps(fake) == ["d1", "d1a", "d1g"]
    assert task_by_step(fake, "d1")["templateTaskId"] == fake.parent_id    # việc cha thuộc nhóm của task chỉ định


def test_content_drafted_before_confirm_is_published_when_task_is_created(fake, db):
    p, _, run = drafted(fake, db)
    p.submit_content(run.run_id, "d1a", 0, [{"heading": "Nội dung", "text": "test"}])
    assert fake.write_count("/api/attachment/create") == 0             # nháp: chưa đẩy file nào
    run = p.confirm_plan(run.run_id)
    assert run.state == "WAIT_GATE_1" and next(s for s in run.steps if s["step_id"] == "d1a")["published"]
    assert fake.write_count("/api/attachment/create") == 2             # việc tạo xong ⇒ có file (d1a + Cổng tự tổng hợp)


def test_content_submitted_after_confirm_is_published_before_gate1(fake, db):
    p, _, run = drafted(fake, db)
    run = p.confirm_plan(run.run_id)
    run = p.submit_content(run.run_id, "d1a", 0, [{"heading": "Nội dung", "text": "test"}])
    assert run.state == "WAIT_GATE_1" and next(s for s in run.steps if s["step_id"] == "d1a")["published"]


# ---------------------------------------------------------------- việc đã qua phải hoàn thành (trừ cổng)
def is_done(p, fake, step_id):
    return _is_complete(p.client.task_get_by_id(task_by_step(fake, step_id)["id"]))


def test_past_steps_completed_after_gate1_but_not_the_gate_or_future_steps(fake, db):
    p, _, run = drafted(fake, db)
    run = p.confirm_plan(run.run_id)
    assert not is_done(p, fake, "d1") and not is_done(p, fake, "d1a")          # chưa qua cổng: chưa hoàn thành
    fake.complete(task_by_step(fake, "d1g")["id"], by="u-lead")                # người duyệt hoàn thành Cổng 1
    p.resume(run.run_id)
    assert is_done(p, fake, "d1") and is_done(p, fake, "d1a")                  # việc đã qua ⇒ hoàn thành
    assert task_by_step(fake, "d1g")["completedById"] == "u-lead"              # cổng do người duyệt, planner không đụng
    assert not is_done(p, fake, "d2")                                          # việc tiếp theo chưa qua ⇒ chưa hoàn thành


def test_past_steps_of_other_people_are_not_completed_by_planner(fake, db):
    p, _, run = drafted(fake, db)
    run = p.confirm_plan(run.run_id)
    fake.complete(task_by_step(fake, "d1g")["id"], by="u-lead")
    p.resume(run.run_id)
    assert not is_done(p, fake, "d3")                                          # việc của u-ba: tự họ hoàn thành


def test_approver_with_other_token_does_not_complete_owners_tasks_owner_resume_does(fake, db):
    p, _, run = drafted(fake, db)
    run = p.confirm_plan(run.run_id)
    lead = planner_for(fake, db, "u-lead")
    lead.approve_gate(run.run_id, 1, "Tôi duyệt Cổng 1 của DA001-507")
    assert not is_done(p, fake, "d1") and not is_done(p, fake, "d1a")          # token u-lead không hoàn thành việc của u-dev
    p.resume(run.run_id)
    assert is_done(p, fake, "d1") and is_done(p, fake, "d1a")                  # u-dev chạy tiếp ⇒ hoàn thành
    n = fake.write_count("/api/task/update-status")
    p.resume(run.run_id)
    assert fake.write_count("/api/task/update-status") == n                    # idempotent


def test_gate_accepts_content_and_publishes_it_when_created(fake, db):
    p, _, run = drafted(fake, db)
    p.submit_content(run.run_id, "d1g", 0, [{"heading": "Kế hoạch", "text": "mô tả kế hoạch để tiến hành"}])
    run = p.confirm_plan(run.run_id)
    assert next(s for s in run.steps if s["step_id"] == "d1g")["published"]


def test_parent_task_titles_append_code_and_root_task_name_children_are_not(fake, db):
    p, _, run = drafted(fake, db)
    p.confirm_plan(run.run_id)
    assert task_by_step(fake, "d1")["title"] == f"Việc 1: Phân tích - {WORK} - Đầu mục"
    assert task_by_step(fake, "d1a")["title"] == "Soạn đặc tả"


def test_parent_tasks_join_the_group_of_the_root_task_not_nested_children_still_nest(fake, db):
    p, _, run = drafted(fake, db)
    p.confirm_plan(run.run_id)
    root, child, gate = (task_by_step(fake, s) for s in ("d1", "d1a", "d1g"))
    assert root["templateTaskId"] == fake.parent_id and not root.get("parentTaskId")   # nhóm công việc, KHÔNG lồng
    assert child["parentTaskId"] == root["id"] and not child.get("templateTaskId")      # việc con lồng dưới việc cha
    assert gate["parentTaskId"] == root["id"]


def test_approval_item_of_another_person_is_a_group_member_not_a_nested_child(db):
    f = FakeHrm(approval_fixture())
    p = planner_for(f, db)
    plan = p.preview(WORK, "tpl-1", "2026-12-01")
    run = p.start(plan.plan_id, plan.plan_hash, request_id="r-appr-grp")
    f.complete(task_by_step(f, "d1g")["id"], by="u-lead")
    p.resume(run.run_id)
    appr = task_by_step(f, "d2")
    assert appr["assigneeId"] == "u-lead"
    assert appr["templateTaskId"] == f.parent_id and not appr.get("parentTaskId")


def own_gate_fixture():
    items = preview_fixture()
    for i in items:                                   # Cổng 1 giao cho chính người chạy (u-dev)
        if i["templateDetailId"] == "d1g":
            i["assigneeId"], i["assigneeName"] = "u-dev", "Tên u-dev"
    return items


def test_confirm_also_approves_gate1_and_continues_when_runner_is_the_gate_approver(db):
    f = FakeHrm(own_gate_fixture())
    p = planner_for(f, db)
    plan = p.preview(WORK, "tpl-1", "2026-12-01")
    run = p.start(plan.plan_id, plan.plan_hash, request_id="r-own", draft=True)
    run = p.confirm_plan(run.run_id)
    assert run.gates_passed == 1 and run.state == "WAIT_EXTERNAL"             # đã qua Cổng 1, đi tiếp tới việc của người khác
    g = task_by_step(f, "d1g")
    assert g["statusId"] == "st-done" or _is_complete(p.client.task_get_by_id(g["id"]))
    assert g["completedById"] == "u-dev"                                        # cổng hoàn thành bằng token của người duyệt
    assert "d2" in created_steps(f) and "d3" in created_steps(f)                # tạo luôn công việc bước tiếp theo
    assert is_done(p, f, "d1") and is_done(p, f, "d1a")                         # việc đã qua đã hoàn thành
    ev = [e for e in p.store.events(run.run_id) if e["kind"] == "gate_approve_requested"]
    assert ev and ev[0]["data"]["via"] == "plan_confirm"                        # audit ghi rõ kênh duyệt


def test_confirm_does_not_approve_gate1_of_another_person(fake, db):
    p, _, run = drafted(fake, db)                    # Cổng 1 giao u-lead, người chạy là u-dev
    run = p.confirm_plan(run.run_id)
    assert run.state == "WAIT_GATE_1" and run.gates_passed == 0
    assert fake.write_count("/api/task/update-status") == 0


def test_confirm_can_opt_out_of_gate_approval(db):
    f = FakeHrm(own_gate_fixture())
    p = planner_for(f, db)
    plan = p.preview(WORK, "tpl-1", "2026-12-01")
    run = p.start(plan.plan_id, plan.plan_hash, request_id="r-own2", draft=True)
    run = p.confirm_plan(run.run_id, approve_gate_1=False)
    assert run.state == "WAIT_GATE_1" and run.gates_passed == 0


def test_confirm_twice_or_on_non_draft_is_refused(fake, db):
    p, _, run = drafted(fake, db)
    p.confirm_plan(run.run_id)
    with pytest.raises(PlannerError, match="DRAFT_PLAN"):
        p.confirm_plan(run.run_id)


def test_default_start_still_creates_immediately(fake, db):
    p = planner_for(fake, db)
    plan = p.preview(WORK, "tpl-1", "2026-12-01")
    assert p.start(plan.plan_id, plan.plan_hash, request_id="req-old").state == "WAIT_GATE_1"


# ---------------------------------------------------------------- việc 'Phê duyệt'
def approval_fixture():
    items = preview_fixture()
    for i in items:                                   # Việc 2 trở thành 'Phê duyệt kế hoạch' do u-lead làm
        if i["templateDetailId"] == "d2":
            i["title"], i["assigneeId"], i["assigneeName"] = "Phê duyệt kế hoạch", "u-lead", "Tên u-lead"
    return items


GOOD = "Tôi duyệt Cổng 1 của DA001-507"


def test_approval_item_created_after_gate1_and_blocks_next_items(db):
    f = FakeHrm(approval_fixture())
    p = planner_for(f, db)
    plan = p.preview(WORK, "tpl-1", "2026-12-01")
    run = p.start(plan.plan_id, plan.plan_hash, request_id="r-appr")
    assert created_steps(f) == ["d1", "d1a", "d1g"]                       # chưa có việc phê duyệt trước Cổng 1
    f.complete(task_by_step(f, "d1g")["id"], by="u-lead")
    run = p.resume(run.run_id)
    assert "d2" in created_steps(f) and "d3" not in created_steps(f)      # có việc phê duyệt ⇒ dừng chờ
    assert run.state == "WAIT_EXTERNAL" and "Phê duyệt" in run.wait_reason
    f.complete(task_by_step(f, "d2")["id"], by="u-lead")
    run = p.resume(run.run_id)
    assert "d3" in created_steps(f)                                       # duyệt xong mới tạo việc sau


def test_approval_item_of_another_person_gets_its_content_published_when_created(db):
    f = FakeHrm(approval_fixture())
    p = planner_for(f, db)
    plan = p.preview(WORK, "tpl-1", "2026-12-01")
    run = p.start(plan.plan_id, plan.plan_hash, request_id="r-appr-content", draft=True)
    for sid in ("d2", "d3"):                                   # d2 = Phê duyệt (u-lead), d3 = việc của người khác khác (u-ba)
        p.submit_content(run.run_id, sid, 0, [{"heading": "Tóm tắt", "text": "test"}])
    run = p.confirm_plan(run.run_id, approve_gate_1=False)
    f.complete(task_by_step(f, "d1g")["id"], by="u-lead")
    run = p.resume(run.run_id)
    appr = task_by_step(f, "d2")
    assert [a["entityId"] for a in f.attachments.values()] == [appr["id"]]      # chỉ việc Phê duyệt được đăng ngay
    assert next(s for s in run.steps if s["step_id"] == "d2")["published"]
    assert "d3" not in created_steps(f)                                          # việc sau chưa tạo (đang chờ phê duyệt)


def test_approval_item_assigned_to_runner_still_blocks_next_items(db):
    items = approval_fixture()
    for i in items:
        if i["templateDetailId"] == "d2":
            i["assigneeId"], i["assigneeName"] = "u-dev", "Tên u-dev"
    f = FakeHrm(items)
    p = planner_for(f, db)
    plan = p.preview(WORK, "tpl-1", "2026-12-01")
    run = p.start(plan.plan_id, plan.plan_hash, request_id="r-appr-self")
    f.complete(task_by_step(f, "d1g")["id"], by="u-lead")
    run = p.resume(run.run_id)
    assert "d2" in created_steps(f) and "d3" not in created_steps(f) and run.state == "WAIT_EXTERNAL"
    f.complete(task_by_step(f, "d2")["id"], by="u-dev")
    p.resume(run.run_id)
    assert "d3" in created_steps(f)


def test_no_approval_item_creates_next_item_right_after_gate1(fake, db):
    p, plan, run = None, None, None
    p = planner_for(fake, db)
    plan = p.preview(WORK, "tpl-1", "2026-12-01")
    run = p.start(plan.plan_id, plan.plan_hash, request_id="r-none")
    fake.complete(task_by_step(fake, "d1g")["id"], by="u-lead")
    p.resume(run.run_id)
    assert "d2" in created_steps(fake)                                    # không có 'Phê duyệt' ⇒ đi tiếp ngay
