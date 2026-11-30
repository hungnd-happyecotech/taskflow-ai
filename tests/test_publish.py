"""P2: publish docx (idempotent, fault-injection), duyệt cổng audit, drift version template."""
import io

import pytest
from docx import Document

from taskflow_ai.planner import PlannerError
from tests.test_planner import (GOOD, WORK, Crash, created_steps, db, fake, planner_for,  # noqa: F401
                                started, task_by_step)

SECS = [{"heading": "Mục tiêu", "text": "Đăng nhập một lần cho người dùng nội bộ"}]


def after_gate1(fake, db):
    p, plan, run = started(fake, db)
    fake.complete(task_by_step(fake, "d1g")["id"], by="u-lead")
    p.resume(run.run_id)
    return p, run


def docs_of(fake, task_id):
    return [a for a in fake.attachments.values() if a["entityId"] == task_id]


def text_of(fake, att):
    d = Document(io.BytesIO(fake.attachment_bytes(att["id"])))
    return "\n".join(p.text for p in d.paragraphs) + "\n" + "\n".join(
        c.text for t in d.tables for r in t.rows for c in r.cells)


# ------------------------------------------------------------------ docx qua planner
def test_published_file_is_docx_with_vietnamese_content_and_header(fake, db):
    p, run = after_gate1(fake, db)
    p.submit_content(run.run_id, "d1a", 0, SECS)
    t = task_by_step(fake, "d1a")
    (att,) = docs_of(fake, t["id"])
    assert att["fileName"].endswith(".docx") and att["fileGroup"] == 1
    txt = text_of(fake, att)
    for want in (WORK, t["code"], "u-dev", "Đăng nhập một lần cho người dùng nội bộ", "Cổng 1"):
        assert want in txt, want


def test_same_content_is_not_uploaded_twice(fake, db):
    p, run = after_gate1(fake, db)
    p.submit_content(run.run_id, "d1a", 0, SECS)
    p.submit_content(run.run_id, "d1a", 1, SECS)                  # cùng nội dung, revision mới
    t = task_by_step(fake, "d1a")
    assert len(docs_of(fake, t["id"])) == 1
    assert fake.write_count("/api/attachment/delete") == 0
    p.resume(run.run_id)
    assert fake.write_count("/api/attachment/create") == 1


def test_changed_content_deletes_old_and_creates_new(fake, db):
    p, run = after_gate1(fake, db)
    p.submit_content(run.run_id, "d1a", 0, SECS)
    p.submit_content(run.run_id, "d1a", 1, [{"heading": "Mục tiêu", "text": "Bản sửa đổi"}])
    t = task_by_step(fake, "d1a")
    (att,) = docs_of(fake, t["id"])
    assert "Bản sửa đổi" in text_of(fake, att)
    assert fake.write_count("/api/attachment/delete") == 1


def test_foreign_files_in_result_group_are_never_deleted(fake, db):
    p, run = after_gate1(fake, db)
    t = task_by_step(fake, "d1a")
    fake.attachments["att-x"] = {"id": "att-x", "fileName": "tai-lieu-nguoi-dung.docx", "entityId": t["id"],
                                 "entityType": 2, "fileGroup": 1, "size": 1}
    p.submit_content(run.run_id, "d1a", 0, SECS)
    p.submit_content(run.run_id, "d1a", 1, [{"heading": "Mục tiêu", "text": "đổi"}])
    assert "att-x" in fake.attachments and len(docs_of(fake, t["id"])) == 2


def test_timeout_after_upload_commit_then_resume_creates_no_duplicate(fake, db):
    p, run = after_gate1(fake, db)
    fake.drop_after_commit.add("/api/attachment/create")          # server đã lưu file nhưng client timeout
    out = p.submit_content(run.run_id, "d1a", 0, SECS)
    t = task_by_step(fake, "d1a")
    assert len(docs_of(fake, t["id"])) == 1                       # đối soát ngay theo tên, không tạo lại
    out = p.resume(run.run_id)
    assert len(docs_of(fake, t["id"])) == 1
    assert fake.write_count("/api/attachment/create") == 1
    assert out.last_error is None and next(s for s in out.steps if s["step_id"] == "d1a")["published"]


def test_kill_between_upload_and_state_write_then_resume_creates_no_duplicate(fake, db, monkeypatch):
    p, run = after_gate1(fake, db)
    real = p.store.save_step

    def boom(run_id, st):
        if st.published_hash:                                      # ngay sau khi upload xong, trước khi ghi trạng thái
            raise Crash()
        return real(run_id, st)

    monkeypatch.setattr(p.store, "save_step", boom)
    with pytest.raises(Crash):
        p.submit_content(run.run_id, "d1a", 0, SECS)
    t = task_by_step(fake, "d1a")
    assert len(docs_of(fake, t["id"])) == 1
    p2 = planner_for(fake, db)                                    # tiến trình mới, cùng SQLite
    p2.store.force_release_lease(run.run_id)
    out = p2.resume(run.run_id)
    assert len(docs_of(fake, t["id"])) == 1 and fake.write_count("/api/attachment/create") == 1
    assert next(s for s in out.steps if s["step_id"] == "d1a")["published"]


def test_kill_after_upload_then_content_revised_cleans_stale_version(fake, db, monkeypatch):
    p, run = after_gate1(fake, db)
    real = p.store.save_step
    monkeypatch.setattr(p.store, "save_step",
                        lambda rid, st: (_ for _ in ()).throw(Crash()) if st.published_hash else real(rid, st))
    with pytest.raises(Crash):
        p.submit_content(run.run_id, "d1a", 0, SECS)
    p2 = planner_for(fake, db)
    p2.store.force_release_lease(run.run_id)
    p2.submit_content(run.run_id, "d1a", 1, [{"heading": "Mục tiêu", "text": "Bản mới"}])
    t = task_by_step(fake, "d1a")
    (att,) = docs_of(fake, t["id"])                               # v1 mồ côi bị dọn, chỉ còn bản mới
    assert "Bản mới" in text_of(fake, att)


def test_result_writer_hook_gets_summary_after_publish_and_not_in_dry_run(fake, db):
    seen = []
    p = planner_for(fake, db, result_writer=lambda task_id, summary: seen.append((task_id, summary)))
    plan = p.preview(WORK, "tpl-1", "2026-12-01")
    run = p.start(plan.plan_id, plan.plan_hash, request_id="req-1")
    fake.complete(task_by_step(fake, "d1g")["id"], by="u-lead")
    p.resume(run.run_id, dry_run=True)
    p.resume(run.run_id)
    p.submit_content(run.run_id, "d1a", 0, SECS)
    t = task_by_step(fake, "d1a")
    assert len(seen) == 1 and seen[0][0] == t["id"]
    assert "Mục tiêu" in seen[0][1] and ".docx" in seen[0][1]


# ------------------------------------------------------------------ audit duyệt cổng
def test_gate_audit_records_approver_time_and_channel(fake, db):
    p, _, run = started(fake, db)
    lead = planner_for(fake, db, "u-lead", clock=lambda: 1700000000.0)
    lead.approve_gate(run.run_id, 1, GOOD)
    (ev,) = [e for e in lead.store.events(run.run_id) if e["kind"] == "gate_approved"]
    assert ev["actor"] == "u-lead" and ev["ts"] == 1700000000.0
    assert ev["data"]["approver"] == "u-lead" and ev["data"]["approved_at"] == "2023-11-14T22:13:20+00:00"
    assert ev["data"]["via"] == "confirmation_text"


# ------------------------------------------------------------------ template đổi version
def test_start_refuses_when_template_changed_since_preview(fake, db):
    p = planner_for(fake, db)
    plan = p.preview(WORK, "tpl-1", "2026-12-01")
    fake.template_version = 4
    with pytest.raises(PlannerError, match="version"):
        p.start(plan.plan_id, plan.plan_hash, request_id="req-1")
    assert fake.write_count() == 0


def test_resume_blocks_new_stages_when_template_bumped_midway(fake, db):
    p, _, run = started(fake, db)
    fake.template_version = 4
    fake.complete(task_by_step(fake, "d1g")["id"], by="u-lead")
    out = p.resume(run.run_id)
    assert out.state == "BLOCKED_TEMPLATE_CHANGED"
    assert "3" in out.wait_reason and "4" in out.wait_reason
    assert created_steps(fake) == ["d1", "d1a", "d1g"]            # không tạo giai đoạn 2
    assert [e for e in p.store.events(run.run_id) if e["kind"] == "template_drift"]
    assert p.resume(run.run_id).state == "BLOCKED_TEMPLATE_CHANGED"   # vẫn chặn, không tự thoát


def test_dry_run_resume_reports_drift_without_writing(fake, db):
    p, _, run = started(fake, db)
    fake.template_version = 4
    n = fake.write_count()
    out = p.resume(run.run_id, dry_run=True)
    assert out.state == "BLOCKED_TEMPLATE_CHANGED" and fake.write_count() == n
    assert p.status(run.run_id).state == "WAIT_GATE_1"            # không ghi SQLite


def test_user_can_explicitly_accept_new_template_version_and_continue(fake, db):
    p, _, run = started(fake, db)
    fake.template_version = 4
    fake.complete(task_by_step(fake, "d1g")["id"], by="u-lead")
    p.resume(run.run_id)
    with pytest.raises(PlannerError, match="version"):
        p.resume(run.run_id, accept_template_version=5)           # phải khớp version hiện tại
    out = p.resume(run.run_id, accept_template_version=4)
    assert out.state == "WAIT_EXTERNAL"                            # đi tiếp, tạo giai đoạn 2
    ev = [e for e in p.store.events(run.run_id) if e["kind"] == "template_drift_accepted"]
    assert len(ev) == 1 and ev[0]["actor"] == "u-dev" and ev[0]["data"]["to_version"] == 4


def test_gate_can_still_be_approved_while_blocked(fake, db):
    p, _, run = started(fake, db)
    fake.template_version = 4
    lead = planner_for(fake, db, "u-lead")
    out = lead.approve_gate(run.run_id, 1, GOOD)                  # duyệt không bị chặn; run vẫn dừng
    assert fake.write_count("/api/task/update-status") == 1
    assert out.state == "BLOCKED_TEMPLATE_CHANGED"
