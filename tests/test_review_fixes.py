"""Sửa theo rà soát độc lập: R01 (cổng fail-closed), R04 (xác nhận), R08 (drift theo nội dung), R09 (che bí mật),
R10 (tên file)."""
import asyncio
import json
import re
from pathlib import Path

import httpx
import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

from taskflow_ai import server as srv
from taskflow_ai.planner import PlannerError
from taskflow_ai.planner.service import render_docx_file
from taskflow_ai.safety import redact, safe_filename
from tests.fake_hrm import COMPLETE, FakeHrm, preview_fixture
from tests.test_planner import WORK, planner_for, started, task_by_step

CONFIRM = "Tôi duyệt cổng 1 của DA001-507, đồng ý chuyển tiếp"


@pytest.fixture
def fake():
    return FakeHrm(preview_fixture())


@pytest.fixture
def db(tmp_path):
    return str(tmp_path / "state.db")


def all_events_text(p, run_id) -> str:
    return json.dumps(p.store.events(run_id), ensure_ascii=False)


# ---------------------------------------------------------------- R01
def test_r01_gate_complete_without_completed_by_stays_waiting_with_clear_warning(fake, db):
    p, _, run = started(fake, db)
    fake.complete(task_by_step(fake, "d1g")["id"], by=None)       # assignee đúng, thiếu actor
    run = p.resume(run.run_id)
    assert run.state == "WAIT_GATE_1" and run.gates_passed == 0
    assert "completedById" in (run.last_error or "")
    assert len(fake.tasks) == 1 + 3                                 # không tạo việc giai đoạn 2


def test_r01_gate_passes_only_when_completed_by_equals_approver(fake, db):
    p, _, run = started(fake, db)
    fake.complete(task_by_step(fake, "d1g")["id"], by="u-lead")
    assert p.resume(run.run_id).gates_passed == 1


# ---------------------------------------------------------------- R04
@pytest.mark.parametrize("text", [
    "Tôi KHÔNG duyệt cổng 1 của DA001-507 nhé", "Chưa duyệt cổng 1 của DA001-507 đâu", "hủy duyệt cổng 1 DA001-507",
    "reject cổng 1 DA001-507 please", "Đừng duyệt cổng 1 của DA001-507"])
def test_r04_negated_confirmation_is_rejected(fake, db, text):
    p, _, run = started(fake, db)
    pl = planner_for(fake, db, "u-lead")
    with pytest.raises(PlannerError):
        pl.approve_gate(run.run_id, 1, text)
    assert fake.write_count("/api/task/update-status") == 0


def test_r04_positive_confirmation_still_accepted_at_planner_level(fake, db):
    p, _, run = started(fake, db)
    assert planner_for(fake, db, "u-lead").approve_gate(run.run_id, 1, CONFIRM).gates_passed == 1


def elicit_call(server, args, handler, expect_error=False):
    async def go():
        async with Client(server, elicitation_handler=handler, mode="legacy") as c:
            if expect_error:
                with pytest.raises(ToolError) as e:
                    await c.call_tool("plan_approve_gate", args)
                return str(e.value)
            return (await c.call_tool("plan_approve_gate", args)).structured_content
    return asyncio.run(go())


def test_r04_text_confirmation_disabled_by_default_without_elicitation(fake, db, monkeypatch):
    monkeypatch.delenv("ALLOW_TEXT_CONFIRMATION", raising=False)
    _, _, run = started(fake, db)
    s = srv.create_server(lambda: planner_for(fake, db, "u-lead"))
    msg = elicit_call(s, {"run_id": run.run_id, "gate_no": 1, "user_confirmation": CONFIRM}, None, True)
    assert "elicitation" in msg.lower() and fake.write_count("/api/task/update-status") == 0


def test_r04_text_confirmation_works_only_when_explicitly_allowed(fake, db):
    _, _, run = started(fake, db)
    s = srv.create_server(lambda: planner_for(fake, db, "u-lead"), allow_text_confirmation=True)
    neg = elicit_call(s, {"run_id": run.run_id, "gate_no": 1,
                          "user_confirmation": "Không duyệt cổng 1 của DA001-507"}, None, True)
    assert neg and fake.write_count("/api/task/update-status") == 0
    out = elicit_call(s, {"run_id": run.run_id, "gate_no": 1, "user_confirmation": CONFIRM}, None)
    assert out["gates_passed"] == 1


def test_r04_env_flag_enables_text_confirmation(fake, db, monkeypatch):
    monkeypatch.setenv("ALLOW_TEXT_CONFIRMATION", "true")
    _, _, run = started(fake, db)
    s = srv.create_server(lambda: planner_for(fake, db, "u-lead"))
    assert elicit_call(s, {"run_id": run.run_id, "gate_no": 1, "user_confirmation": CONFIRM}, None)["gates_passed"] == 1


# ---------------------------------------------------------------- R08
def test_r08_template_content_edit_without_version_bump_is_detected(fake, db):
    p, _, run = started(fake, db)
    fake.template_description = "Đã sửa nội dung mẫu, version không đổi"
    run = p.resume(run.run_id)
    assert run.state == "BLOCKED_TEMPLATE_CHANGED"


def test_r08_start_refuses_when_template_content_changed_since_preview_without_version_bump(fake, db):
    p = planner_for(fake, db)
    plan = p.preview(WORK, "tpl-1", "2026-12-01")
    fake.template_description = "sửa lén"
    with pytest.raises(PlannerError, match="đã đổi"):
        p.start(plan.plan_id, plan.plan_hash, request_id="r1")


def test_r08_accept_rebuilds_snapshot_for_uncreated_steps_and_keeps_created_ones(fake, db):
    p, plan0, run = started(fake, db)
    d1_task = task_by_step(fake, "d1")["id"]
    fake.template_version = 4
    for it in fake.preview_items:
        if it["templateDetailId"] == "d2":
            it["title"] = "Việc 2: Phát triển (bản mới)"
        if it["templateDetailId"] == "d1":
            it["title"] = "Việc 1 ĐÃ đổi tên trong mẫu"        # đã tạo rồi ⇒ giữ snapshot cũ
    assert p.resume(run.run_id).state == "BLOCKED_TEMPLATE_CHANGED"
    run = p.resume(run.run_id, accept_template_version=4)
    names = {s["step_id"]: s["name"] for s in run.steps}
    assert names["d2"] == "Việc 2: Phát triển (bản mới)" and names["d1"] == "Việc 1: Phân tích"
    fake.complete(task_by_step(fake, "d1g")["id"], by="u-lead")
    p.resume(run.run_id)
    assert task_by_step(fake, "d2")["title"] == f"Việc 2: Phát triển (bản mới) - {WORK} - Đầu mục"
    assert task_by_step(fake, "d1")["id"] == d1_task and task_by_step(fake, "d1")["title"] == f"Việc 1: Phân tích - {WORK} - Đầu mục"


def test_r08_accept_refuses_new_snapshot_with_invalid_assignee(fake, db):
    p, _, run = started(fake, db)
    fake.template_version = 4
    for it in fake.preview_items:
        if it["templateDetailId"] == "d2":
            it["assigneeId"], it["assigneeName"] = "u-gone", None       # HRM không resolve được người này
    p.resume(run.run_id)
    with pytest.raises(PlannerError, match="ASSIGNEE_INVALID"):
        p.resume(run.run_id, accept_template_version=4)


def test_r08_preview_flags_unresolvable_assignee(fake, db):
    fake.preview_items[0]["assigneeName"] = None
    plan = planner_for(fake, db).preview(WORK, "tpl-1", "2026-12-01")
    assert "ASSIGNEE_INVALID" in {i.code for i in plan.errors}


# ---------------------------------------------------------------- R09
def test_r09_redact_masks_bearer_tokens_passwords_and_truncates():
    s = redact("Lỗi Authorization: Bearer abc.DEF-123_x password=hunter2 token: s3cr3t eyJhbGciOi.eyJzdWIi.sigsigsig " + "x" * 900)
    for leak in ("abc.DEF-123_x", "hunter2", "s3cr3t", "eyJhbGciOi.eyJzdWIi.sigsigsig"):
        assert leak not in s
    assert len(s) <= 400


def test_r09_hrm_error_message_never_reaches_state_or_audit_with_secrets(fake, db):
    fake.faults.append(lambda r: httpx.Response(200, json={
        "isSuccess": False, "message": "Bad header Authorization: Bearer tok-u-dev password=hunter2"})
        if r.url.path == "/api/task/create" else None)
    p = planner_for(fake, db)
    plan = p.preview(WORK, "tpl-1", "2026-12-01")
    run = p.start(plan.plan_id, plan.plan_hash, request_id="req-9")
    blob = run.last_error + all_events_text(p, run.run_id) + json.dumps(p.store.get_run(run.run_id).model_dump())
    assert "tok-u-dev" not in blob and "hunter2" not in blob and "[REDACTED]" in blob


def test_r09_user_confirmation_is_redacted_and_length_limited_in_audit(fake, db):
    p, _, run = started(fake, db)
    text = CONFIRM + " token=abcd1234secret " + "y" * 3000
    planner_for(fake, db, "u-lead").approve_gate(run.run_id, 1, text)
    blob = all_events_text(p, run.run_id)
    assert "abcd1234secret" not in blob and "y" * 600 not in blob


# ---------------------------------------------------------------- R10
def test_r10_safe_filename_whitelist():
    for bad in ("../../etc/passwd", "a/b\\c.docx", "..", "x\x00y", "tên có dấu & space.docx", ""):
        out = safe_filename(bad)
        assert re.fullmatch(r"[A-Za-z0-9._-]+", out) and ".." not in out and not out.startswith("."), out


def test_r10_rendered_name_is_sanitized_even_with_hostile_task_code_or_step_id():
    from taskflow_ai.planner.models import PlanStep, StepState
    ps = PlanStep(step_id="../../x/y", root_index=0, name="Việc A", assignee_id="u")
    st = StepState(step_id=ps.step_id, content_rev=1, content_hash="a" * 64)
    from taskflow_ai.planner.models import ContentSection
    st.content = [ContentSection(heading="h", text="t")]
    name, _, _ = render_docx_file("DA001-507", "A/../B", ps, st)
    assert re.fullmatch(r"[A-Za-z0-9._-]+\.docx", name) and ".." not in name and "/" not in name


def test_r10_client_upload_sanitizes_filename_as_last_guard(fake):
    from taskflow_ai.client import HrmClient
    c = HrmClient("https://hrm.test", "tok-u-dev", transport=fake.transport, sleep=lambda s: None)
    a = c.attachment_create(2, "T1", 1, "../../evil/x.docx", b"1")
    assert a["fileName"] == "evil-x.docx" or re.fullmatch(r"[A-Za-z0-9._-]+", a["fileName"])
    assert ".." not in a["fileName"] and "/" not in a["fileName"]


# ---------------------------------------------------------------- README: rủi ro đã biết
def test_readme_lists_known_risks_and_confirmation_flag():
    text = (Path(__file__).parent.parent / "README.md").read_text(encoding="utf-8")
    assert "Rủi ro đã biết" in text and "ALLOW_TEXT_CONFIRMATION" in text and "HRM_IDENTITY" in text
    for rid in ("R02", "R03", "R05", "R06", "R07"):
        assert rid in text
    assert "DelegationGuardFilter.cs" in text and "Cổng" in text
