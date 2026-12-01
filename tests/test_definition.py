"""Định nghĩa quy trình (file JSON có version) thay cho đọc mẫu HRM: snapshot cố định, role tường minh,
plan_cancel / plan_adopt / plan_export_definition, migrate DB cũ."""
import copy
import json
import sqlite3

import pytest

from taskflow_ai import server as srv
from taskflow_ai.planner import Planner, PlannerError, Store
from taskflow_ai.planner.models import Run, StepState
from tests.fake_hrm import COMPLETE, TODO, FakeHrm, preview_fixture
from tests.test_planner import WORK, client_for, created_steps, db, fake, planner_for, task_by_step  # noqa: F401
from tests.test_server import call

DATE = "2026-12-01"
SECS = [{"heading": "Mục tiêu", "text": "nội dung"}]


def step(key, name, role="task", assignee="runner", children=None, **kw):
    d = {"key": key, "name": name, "role": role, "assignee": assignee, "description": f"Mô tả {key}", "priority": 1,
         "start": {"day": 0, "time": "08:00"}, "due": {"day": 1, "time": "17:00"}}
    d.update(kw)
    if children:
        d["children"] = children
    return d


def base_def():
    """Tương đương preview_fixture(): 2 cổng, u-ba làm việc 3 (người khác), u-lead duyệt."""
    return {"schema": 1, "name": "feature", "version": "2026.12.01-1", "steps": [
        step("d1", "Việc 1: Phân tích", children=[
            step("d1a", "Soạn đặc tả"), step("d1g", "Cổng 1: Duyệt phân tích", "gate", "u-lead", gate_no=1)]),
        step("d2", "Việc 2: Phát triển", children=[step("d2a", "Cài đặt")]),
        step("d3", "Việc 3: Kiểm thử (BA)", assignee="u-ba"),
        step("d4", "Việc 4: Nghiệm thu", children=[
            step("d4g", "Cổng 2: Duyệt nghiệm thu", "gate", "u-lead", gate_no=2)])]}


def write_def(tmp_path, d, name="wf.json"):
    path = tmp_path / name
    path.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
    return str(path)


def preview_def(p, path, work=WORK):
    return p.preview(work, apply_date=DATE, definition_path=path)


def start_def(p, path, req="req-1", **kw):
    plan = preview_def(p, path)
    assert not plan.errors, plan.errors
    return plan, p.start(plan.plan_id, plan.plan_hash, req, **kw)


def codes(plan):
    return {i.code for i in plan.errors}


def finish(fake, p, run_id):
    """Từ WAIT_GATE_1 đi hết tới DONE (mẫu base_def)."""
    fake.complete(task_by_step(fake, "d1g")["id"], by="u-lead")
    assert p.resume(run_id).state == "WAIT_EXTERNAL"
    fake.complete(task_by_step(fake, "d3")["id"], by="u-ba")
    assert p.resume(run_id).state == "WAIT_GATE_2"
    fake.complete(task_by_step(fake, "d4g")["id"], by="u-lead")
    run = p.resume(run_id)
    assert run.state == "PUBLISH_ALL"
    for s in run.steps:
        if not s["is_gate"]:
            run = p.submit_content(run_id, s["step_id"], 0, SECS)
    return run


# ================================================================== T1: snapshot cố định
def test_t1_run_from_definition_ignores_template_and_definition_file_after_start(fake, db, tmp_path):
    path = write_def(tmp_path, base_def())
    p = planner_for(fake, db)
    plan, run = start_def(p, path)
    assert run.state == "WAIT_GATE_1" and fake.template_calls() == 0
    fake.template_gone = True                                    # mẫu bị xóa trên HRM (404)
    d = base_def()
    d["steps"][1]["name"] = "ĐÃ SỬA SAU KHI START"
    write_def(tmp_path, d)                                       # file cục bộ đổi cũng không ảnh hưởng
    run = finish(fake, p, run.run_id)
    assert run.state == "DONE"
    assert fake.template_calls() == 0
    ids = created_steps(fake)
    assert ids == sorted(["d1", "d1a", "d1g", "d2", "d2a", "d3", "d4", "d4g"])
    assert "Việc 2: Phát triển" in task_by_step(fake, "d2")["title"]
    assert fake.write_count("/api/task/create") == 8             # mỗi việc đúng 1 lần


def test_t1_snapshot_records_definition_hash_and_version(fake, db, tmp_path):
    path = write_def(tmp_path, base_def())
    plan = preview_def(planner_for(fake, db), path)
    assert plan.definition["name"] == "feature" and plan.definition_version == "2026.12.01-1"
    assert len(plan.definition_sha256) == 64
    assert preview_def(planner_for(fake, db), path).plan_hash == plan.plan_hash        # xác định
    assert [s.step_id for s in plan.steps] == ["d1", "d1a", "d1g", "d2", "d2a", "d3", "d4", "d4g"]
    s = {x.step_id: x for x in plan.steps}
    assert s["d1"].assignee_id == "u-dev" and s["d3"].assignee_id == "u-ba"        # runner = chủ token
    assert s["d1"].start == "2026-12-01T08:00:00" and s["d1"].due == "2026-12-02T17:00:00"
    assert s["d1g"].is_gate and s["d1g"].gate_no == 1 and plan.gates == {1: "d1g", 2: "d4g"}
    assert not [i for i in plan.issues if i.code == "ASSIGNEE_DEFAULTED"]


def test_t1_preview_requires_exactly_one_source(fake, db, tmp_path):
    p = planner_for(fake, db)
    path = write_def(tmp_path, base_def())
    with pytest.raises(PlannerError, match="đúng một"):
        p.preview(WORK, apply_date=DATE)
    with pytest.raises(PlannerError, match="đúng một"):
        p.preview(WORK, "tpl-1", DATE, definition_path=path)
    with pytest.raises(PlannerError, match="Không đọc được"):
        preview_def(p, str(tmp_path / "khong-co.json"))
    bad = tmp_path / "bad.json"
    bad.write_text("{không phải json", encoding="utf-8")
    with pytest.raises(PlannerError, match="JSON"):
        preview_def(p, str(bad))


def test_t1_root_title_uses_title_format_and_children_keep_name(fake, db, tmp_path):
    d = base_def()
    d["title_format"] = "[{work_code}] {name} ({root_title})"
    p = planner_for(fake, db)
    start_def(p, write_def(tmp_path, d))
    assert task_by_step(fake, "d1")["title"] == f"[{WORK}] Việc 1: Phân tích (Đầu mục)"
    assert task_by_step(fake, "d1a")["title"] == "Soạn đặc tả"
    t = task_by_step(fake, "d1")
    assert t["templateTaskId"] == fake.parent_id and "parentTaskId" not in t
    assert task_by_step(fake, "d1a")["parentTaskId"] == t["id"]


def test_t1_default_title_format_matches_legacy(fake, db, tmp_path):
    p = planner_for(fake, db)
    start_def(p, write_def(tmp_path, base_def()))
    assert task_by_step(fake, "d1")["title"] == f"Việc 1: Phân tích - {WORK} - Đầu mục"


# ================================================================== T2: validate chặt
def _dup_key(d):
    d["steps"][1]["children"][0]["key"] = "d1a"


def _gate_gap(d):
    d["steps"][3]["children"][0]["gate_no"] = 3


def _gate_dup(d):
    d["steps"][3]["children"][0]["gate_no"] = 1


def _gate_missing_no(d):
    del d["steps"][3]["children"][0]["gate_no"]


def _no_gate(d):
    d["steps"][0]["children"].pop()
    d["steps"][3]["children"] = []


def _approval_nested(d):
    d["steps"][1]["children"][0]["role"] = "approval"


def _bad_role(d):
    d["steps"][0]["role"] = "boss"


def _bad_schema(d):
    d["schema"] = 2


def _no_assignee(d):
    del d["steps"][0]["assignee"]


def _bad_time(d):
    d["steps"][0]["start"]["time"] = "8h"


def _empty(d):
    d["steps"] = []


@pytest.mark.parametrize("mutate,code", [
    (_dup_key, "DUP_STEP"), (_gate_gap, "GATE_SEQUENCE"), (_gate_dup, "DUP_GATE"), (_gate_missing_no, "GATE_NO"),
    (_no_gate, "NO_GATE"), (_approval_nested, "APPROVAL_NESTED"), (_bad_role, "BAD_ROLE"), (_bad_schema, "DEF_SCHEMA"),
    (_no_assignee, "BAD_ASSIGNEE"), (_bad_time, "BAD_TIME"), (_empty, "EMPTY_PLAN")])
def test_t2_invalid_definition_reports_error_and_start_refuses(fake, db, tmp_path, mutate, code):
    d = base_def()
    mutate(d)
    p = planner_for(fake, db)
    plan = preview_def(p, write_def(tmp_path, d))
    assert code in codes(plan), plan.issues
    with pytest.raises(PlannerError, match="Kế hoạch có lỗi"):
        p.start(plan.plan_id, plan.plan_hash, "req-1")
    assert fake.writes == []


def test_bundled_workflow_is_found_by_name_and_is_valid(fake, db, monkeypatch):
    monkeypatch.delenv("TASKFLOW_AI_WORKFLOWS", raising=False)
    from taskflow_ai.planner import definition as dfn
    for ref in ("feature", "feature.json"):
        assert dfn.load_file(ref)["name"] == "feature"
    names = sorted(f.stem for f in dfn.BUNDLED_DIR.glob("*.json"))
    assert {"feature", "bugfix"} <= set(names)
    for name in names:                                   # mọi quy trình đi kèm: tên khớp file, không lỗi, đủ 2 cổng
        d = dfn.load_file(name)
        assert d["name"] == name and not [i for i in dfn.validate(d) if i.level == "error"], name
        flat = dfn.flatten(d, DATE, "u-dev")
        assert sorted(s.gate_no for s in flat if s.is_gate) == [1, 2], name


def test_workflow_dir_env_overrides_bundled_and_bad_names_are_refused(tmp_path, monkeypatch):
    from taskflow_ai.planner import definition as dfn
    own = base_def() | {"name": "feature", "version": "own-1"}
    write_def(tmp_path, own, "feature.json")
    monkeypatch.setenv("TASKFLOW_AI_WORKFLOWS", str(tmp_path))
    assert dfn.load_file("feature")["version"] == "own-1"
    with pytest.raises(dfn.DefinitionError, match="Không tìm thấy quy trình 'missing'"):
        dfn.load_file("missing")
    with pytest.raises(dfn.DefinitionError):
        dfn.load_file("..")


def test_null_assignee_defaults_to_runner_with_warning(fake, db, tmp_path):
    """assignee: null (tường minh) = chưa giao ⇒ mặc định chủ token, chỉ cảnh báo; thiếu khóa vẫn là lỗi (gõ sót)."""
    d = base_def()
    d["steps"][2]["assignee"] = None                       # d3 (đang giao u-ba) → null
    p = planner_for(fake, db)
    plan = preview_def(p, write_def(tmp_path, d))
    assert not plan.errors, plan.errors
    assert "ASSIGNEE_DEFAULTED" in {i.code for i in plan.issues}
    assert next(s for s in plan.steps if s.step_id == "d3").assignee_id == p.actor


# ================================================================== T3: role tường minh
def role_def():
    return {"schema": 1, "name": "roles", "version": "1", "steps": [
        step("a", "Giai đoạn A", children=[step("a1", "Kiểm tra A"),
                                           step("a-chot", "Chốt giai đoạn A", "gate", "u-lead", gate_no=1)]),
        step("b", "Phê duyệt tài liệu", "task"),                # tên giống 'Phê duyệt' nhưng role task
        step("c", "Giai đoạn C", children=[step("c-chot", "Chốt C", "gate", "u-lead", gate_no=2)])]}


def test_t3_roles_are_explicit_not_guessed_from_names(fake, db, tmp_path):
    p = planner_for(fake, db)
    plan, run = start_def(p, write_def(tmp_path, role_def()))
    s = {x.step_id: x for x in plan.steps}
    assert s["a-chot"].is_gate and s["a-chot"].gate_no == 1 and s["c-chot"].gate_no == 2    # tên không chứa 'Cổng'
    assert not s["b"].is_approval and not s["a"].is_gate
    assert run.state == "WAIT_GATE_1"
    fake.complete(task_by_step(fake, "a-chot")["id"], by="u-lead")
    run = p.resume(run.run_id)
    assert task_by_step(fake, "b") and task_by_step(fake, "c-chot")
    assert run.state == "WAIT_GATE_2"                              # 'Phê duyệt tài liệu' role task ⇒ KHÔNG chờ như approval


def test_t3_role_approval_waits_until_completed(fake, db, tmp_path):
    d = role_def()
    d["steps"][1]["role"] = "approval"
    d["steps"][1]["assignee"] = "u-lead"
    p = planner_for(fake, db)
    plan, run = start_def(p, write_def(tmp_path, d))
    assert {x.step_id: x for x in plan.steps}["b"].is_approval
    fake.complete(task_by_step(fake, "a-chot")["id"], by="u-lead")
    run = p.resume(run.run_id)
    assert run.state == "WAIT_EXTERNAL" and created_steps(fake) == ["a", "a-chot", "a1", "b"]
    fake.complete(task_by_step(fake, "b")["id"], by="u-lead")
    assert p.resume(run.run_id).state == "WAIT_GATE_2"


# ================================================================== T4: plan_cancel
def test_t4_cancel_ends_run_keeps_hrm_and_frees_work_code(fake, db, tmp_path):
    path = write_def(tmp_path, base_def())
    p = planner_for(fake, db)
    plan, run = start_def(p, path)
    for bad in (f"Không hủy {WORK}", "Xác nhận hủy run này", "ok", f"Tôi chưa muốn hủy {WORK}", f"Tôi xác nhận {WORK}"):
        with pytest.raises(PlannerError):
            p.cancel_run(run.run_id, bad)
    assert p.status(run.run_id).state == "WAIT_GATE_1"
    writes = fake.write_count()
    out = p.cancel_run(run.run_id, f"Tôi xác nhận hủy run {WORK}")
    assert out.state == "CANCELLED" and fake.write_count() == writes                 # không xóa/sửa gì trên HRM
    assert {t["step_id"] for t in out.created_tasks} == {"d1", "d1a", "d1g"}
    assert all(t["task_id"] in fake.tasks for t in out.created_tasks)
    assert p.resume(run.run_id).state == "CANCELLED" and fake.write_count() == writes
    with pytest.raises(PlannerError):
        p.submit_content(run.run_id, "d1a", 0, SECS)
    # work_code đã tự do: run mới được tạo; run còn sống thì vẫn chặn trùng
    p2, run2 = start_def(p, path, "req-2", draft=True)
    assert run2.state == "DRAFT_PLAN" and run2.run_id != run.run_id
    with pytest.raises(PlannerError, match="đã có run"):
        p.start(plan.plan_id, plan.plan_hash, "req-3")


def test_t4_second_run_of_same_work_code_gets_its_own_idempotency_keys(fake, db, tmp_path):
    path = write_def(tmp_path, base_def())
    p = planner_for(fake, db)
    _, a = start_def(p, path)
    p.cancel_run(a.run_id, f"hủy run {WORK} để làm lại")
    _, b = start_def(p, path, "req-2")                              # cùng định nghĩa, cùng payload
    keys = [r["headers"]["idempotency-key"] for r in fake.requests if r["path"] == "/api/task/create"]
    assert len(keys) == 6 and len(set(keys)) == 6                   # không replay nhầm task của run cũ
    assert fake.idem_replays == 0 and keys[0].endswith(":d1") and keys[3].endswith(f"{b.run_id}:d1")


def test_t4_done_run_does_not_block_new_run_with_same_work_code(fake, db, tmp_path):
    path = write_def(tmp_path, base_def())
    p = planner_for(fake, db)
    _, run = start_def(p, path)
    assert finish(fake, p, run.run_id).state == "DONE"
    with pytest.raises(PlannerError):                              # DONE rồi thì không hủy được
        p.cancel_run(run.run_id, f"hủy {WORK} đi")
    assert start_def(p, path, "req-2", draft=True)[1].state == "DRAFT_PLAN"


OLD_SCHEMA = """
CREATE TABLE plans(plan_id TEXT PRIMARY KEY, data TEXT NOT NULL);
CREATE TABLE runs(
  run_id TEXT PRIMARY KEY, work_code TEXT UNIQUE NOT NULL, request_id TEXT UNIQUE NOT NULL,
  lease_owner TEXT, lease_until REAL, data TEXT NOT NULL);
CREATE TABLE steps(run_id TEXT NOT NULL, step_id TEXT NOT NULL, data TEXT NOT NULL, PRIMARY KEY(run_id, step_id));
CREATE TABLE events(id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT, ts REAL NOT NULL, kind TEXT NOT NULL,
  actor TEXT, data TEXT NOT NULL);
CREATE TRIGGER events_no_update BEFORE UPDATE ON events BEGIN SELECT RAISE(ABORT, 'events là append-only'); END;
CREATE TRIGGER events_no_delete BEFORE DELETE ON events BEGIN SELECT RAISE(ABORT, 'events là append-only'); END;
"""


def old_db(path):
    c = sqlite3.connect(path, isolation_level=None)
    c.executescript(OLD_SCHEMA)
    for rid, wc, st in (("run_aaaaaaaaaaaa", "DA-1", "DONE"), ("run_bbbbbbbbbbbb", "DA-2", "WAIT_GATE_1")):
        r = Run(run_id=rid, work_code=wc, request_id=f"req-{rid}", owner_user_id="u-dev", plan_id="plan_x", state=st)
        c.execute("INSERT INTO runs(run_id,work_code,request_id,data) VALUES(?,?,?,?)",
                  (rid, wc, r.request_id, r.model_dump_json()))
        c.execute("INSERT INTO steps VALUES(?,?,?)", (rid, "s1", StepState(step_id="s1").model_dump_json()))
        c.execute("INSERT INTO events(run_id,ts,kind,actor,data) VALUES(?,?,?,?,?)", (rid, 1.0, "run_created", "u", "{}"))
    c.close()


def test_t4_old_schema_db_migrates_in_place_keeping_data(tmp_path):
    path = str(tmp_path / "old.db")
    old_db(path)
    s = Store(path)
    assert s.get_run("run_aaaaaaaaaaaa").state == "DONE" and s.get_run("run_bbbbbbbbbbbb").state == "WAIT_GATE_1"
    assert s.load_steps("run_bbbbbbbbbbbb")["s1"].step_id == "s1" and len(s.events("run_aaaaaaaaaaaa")) == 1
    assert s.run_by_work_code("DA-1") is None and s.run_by_work_code("DA-2").run_id == "run_bbbbbbbbbbbb"
    new = Run(run_id="run_cccccccccccc", work_code="DA-1", request_id="req-new", owner_user_id="u-dev", plan_id="p")
    s.insert_run(new, [StepState(step_id="s1")])                    # DONE cũ không chặn
    dup = Run(run_id="run_dddddddddddd", work_code="DA-1", request_id="req-dup", owner_user_id="u-dev", plan_id="p")
    with pytest.raises(sqlite3.IntegrityError):                     # nhưng run sống vẫn duy nhất theo work_code
        s.insert_run(dup, [StepState(step_id="s1")])
    assert s.get_run("run_dddddddddddd") is None                    # transaction rollback
    new.state = "CANCELLED"
    s.save_run(new)
    s.insert_run(dup, [StepState(step_id="s1")])                    # hủy ⇒ mở lại work_code
    Store(path)                                                     # mở lại (đã migrate) không lỗi, không mất dữ liệu
    assert Store(path).get_run("run_bbbbbbbbbbbb") is not None


def test_t4_failed_migration_rolls_back_whole_db(tmp_path, monkeypatch):
    path = str(tmp_path / "old.db")
    old_db(path)
    orig = Store._backfill_finished

    def boom(self):
        raise RuntimeError("giả lập lỗi giữa migrate")
    monkeypatch.setattr(Store, "_backfill_finished", boom)
    with pytest.raises(RuntimeError):
        Store(path)
    monkeypatch.setattr(Store, "_backfill_finished", orig)
    assert Store(path).get_run("run_aaaaaaaaaaaa").state == "DONE"      # DB cũ còn nguyên, migrate lại được


# ================================================================== T5: plan_adopt
def adopt_def():
    return {"schema": 1, "name": "adopt", "version": "1", "steps": [
        step("p", "Lập kế hoạch", children=[step("p.a", "Tiếp nhận"),
                                            step("p.g1", "Cổng 1", "gate", "u-lead", gate_no=1)]),
        step("ap", "Phê duyệt kế hoạch", "approval", "u-lead"),
        step("b", "Code", children=[step("b.a", "Viết mã"), step("b.g2", "Cổng 2", "gate", "u-lead", gate_no=2)])]}


def put_task(fake, tid, code, **kw):
    fake.tasks[tid] = {"id": tid, "code": code, "title": f"việc {tid}", "projectId": "proj-1", "statusId": TODO,
                       "assigneeId": "u-dev", "tags": "", "parentTaskId": None, "templateTaskId": fake.parent_id,
                       "completedById": None, **kw}
    return fake.tasks[tid]


def ok_text(step_key):
    return f"Xác nhận gắn việc đã có vào bước {step_key} của {WORK}"


def test_t5_adopt_validations(fake, db, tmp_path):
    path = write_def(tmp_path, adopt_def())
    p = planner_for(fake, db)
    _, run = start_def(p, path, draft=True)
    rid = run.run_id
    P = put_task(fake, "tp", "DA001-507-90")
    put_task(fake, "tpa", "DA001-507-9001", parentTaskId="tp", templateTaskId=None)
    other = put_task(fake, "tx", "X-1", templateTaskId="nhom-khac")
    with pytest.raises(PlannerError):                                         # xác nhận sai
        p.adopt_task(rid, "p", "tp", "ok")
    with pytest.raises(PlannerError):
        p.adopt_task(rid, "p", "tp", f"không nhận {WORK} p")
    with pytest.raises(PlannerError, match="không có bước"):
        p.adopt_task(rid, "zzz", "tp", ok_text("zzz"))
    with pytest.raises(PlannerError, match="Không tìm thấy"):
        p.adopt_task(rid, "p", "khong-co", ok_text("p"))
    with pytest.raises(PlannerError, match="nhóm"):                           # sai nhóm
        p.adopt_task(rid, "ap", other["id"], ok_text("ap"))
    with pytest.raises(PlannerError, match="cha"):                            # con trước khi cha có việc
        p.adopt_task(rid, "p.a", "tpa", ok_text("p.a"))
    p.adopt_task(rid, "p", "tp", ok_text("p"))
    with pytest.raises(PlannerError, match="cha"):                            # sai cha: việc gốc không phải con của p
        p.adopt_task(rid, "p.a", other["id"], ok_text("p.a"))
    with pytest.raises(PlannerError, match="đã gắn"):                         # đã gắn bước khác
        p.adopt_task(rid, "ap", P["id"], ok_text("ap"))
    with pytest.raises(PlannerError, match="đã gắn|đã có việc"):              # bước đã có việc
        p.adopt_task(rid, "p", "tp", ok_text("p"))
    out = p.adopt_task(rid, "p.a", P["code"] + "01", ok_text("p.a"))          # theo mã việc con
    assert {r["step_id"]: r["task_id"] for r in out.steps}["p.a"] == "tpa" and out.state == "DRAFT_PLAN"
    assert fake.writes == []                                                  # adopt không ghi HRM


def test_t5_adopt_into_new_run_then_confirm_creates_only_next_stage(fake, db, tmp_path):
    path = write_def(tmp_path, adopt_def())
    p = planner_for(fake, db)
    _, a = start_def(p, path)                                                  # run A: tạo giai đoạn 1
    assert a.state == "WAIT_GATE_1"
    fake.complete(task_by_step(fake, "p.g1")["id"], by="u-lead")
    assert p.resume(a.run_id).state == "WAIT_EXTERNAL"                         # qua cổng 1, chờ 'Phê duyệt'
    fake.complete(task_by_step(fake, "ap")["id"], by="u-lead")
    ids = {k: task_by_step(fake, k)["id"] for k in ("p", "p.a", "p.g1", "ap")}
    p.cancel_run(a.run_id, f"hủy run {WORK} để làm lại")
    creates, patches = fake.write_count("/api/task/create"), fake.write_count("/api/task/update-status")
    _, b = start_def(p, path, "req-2", draft=True)
    assert b.state == "DRAFT_PLAN"
    for k, tid in ids.items():
        p.adopt_task(b.run_id, k, tid, ok_text(k))
    out = p.confirm_plan(b.run_id)
    assert out.state == "WAIT_GATE_2"
    assert fake.write_count("/api/task/create") == creates + 3                 # chỉ b, b.a, b.g2
    assert fake.write_count("/api/task/update-status") == patches              # việc đã hoàn thành không bị PATCH lại
    assert [t for t in fake.tasks.values() if t.get("tags", "").endswith(f"planner:{WORK}:p")] == [fake.tasks[ids["p"]]]
    row = {r["step_id"]: r for r in out.steps}
    assert row["p"]["task_id"] == ids["p"] and row["b"]["op_state"] == "CREATED" and out.gates_passed == 1


def test_t5_adopted_gate_completed_by_wrong_person_is_not_counted(fake, db, tmp_path):
    path = write_def(tmp_path, adopt_def())
    p = planner_for(fake, db)
    _, b = start_def(p, path, draft=True)
    put_task(fake, "tp", "DA001-507-90")
    put_task(fake, "tg", "DA001-507-9002", parentTaskId="tp", templateTaskId=None, assigneeId="u-lead",
             statusId=COMPLETE, completedById="u-dev")                         # hoàn thành bởi người khác, không phải u-lead
    p.adopt_task(b.run_id, "p", "tp", ok_text("p"))
    out = p.adopt_task(b.run_id, "p.g1", "tg", ok_text("p.g1"))
    assert any("completedById" in n or "KHÔNG" in n for n in out.notes), out.notes
    out = p.confirm_plan(b.run_id)
    assert out.state == "WAIT_GATE_1" and out.gates_passed == 0 and "không phải người duyệt" in (out.last_error or "")


def test_t5_adopt_while_running_prevents_duplicate_create(fake, db, tmp_path):
    path = write_def(tmp_path, base_def())
    p = planner_for(fake, db)
    _, run = start_def(p, path)
    x = put_task(fake, "tx2", "DA001-507-77", title="Việc 2 làm tay")
    p.adopt_task(run.run_id, "d2", x["id"], ok_text("d2"))
    fake.complete(task_by_step(fake, "d1g")["id"], by="u-lead")
    run = p.resume(run.run_id)
    assert run.state == "WAIT_EXTERNAL" and len([t for t in fake.tasks.values() if t.get("title", "").startswith("Việc 2")]) == 1
    assert task_by_step(fake, "d2a")["parentTaskId"] == "tx2"


# ================================================================== T6: plan_export_definition
def test_t6_export_then_preview_reads_back_and_matches_template_path(tmp_path):
    out = tmp_path / "exp.json"
    f1 = FakeHrm(preview_fixture())
    p1 = planner_for(f1, str(tmp_path / "a.db"))
    res = p1.export_definition("tpl-1", str(out), DATE)
    assert res["path"] == str(out) and res["steps"] == 8 and res["warnings"]
    assert any("d1g" in w and "gate" in w for w in res["warnings"])           # vai trò suy từ tên chỉ là gợi ý có cảnh báo
    d = json.loads(out.read_text(encoding="utf-8"))
    roles = {}

    def walk(ss):
        for s in ss:
            roles[s["key"]] = s["role"]
            walk(s.get("children") or [])
    walk(d["steps"])
    assert roles["d1g"] == "gate" and roles["d4g"] == "gate" and roles["d1"] == "task"
    plan = preview_def(p1, str(out))
    assert not plan.errors
    f2 = FakeHrm(preview_fixture())
    p2 = planner_for(f2, str(tmp_path / "b.db"))
    tplan = p2.preview(WORK, "tpl-1", DATE)
    assert [s.model_dump() for s in plan.steps] == [s.model_dump() for s in tplan.steps]
    r1 = p1.start(plan.plan_id, plan.plan_hash, "req-1")
    r2 = p2.start(tplan.plan_id, tplan.plan_hash, "req-1")
    assert r1.state == r2.state == "WAIT_GATE_1"

    def bodies(fk):
        return [json.loads(r["body"]) for r in fk.requests if r["path"] == "/api/task/create"]
    assert bodies(f1) == bodies(f2) and len(bodies(f1)) == 3


def test_t6_export_refuses_overwrite_and_reports_unresolved_assignee(fake, db, tmp_path):
    out = tmp_path / "exp.json"
    out.write_text("x")
    p = planner_for(fake, db)
    with pytest.raises(PlannerError, match="đã tồn tại"):
        p.export_definition("tpl-1", str(out), DATE)
    fake.preview_items[0]["assigneeName"] = None                               # HRM không resolve được người nhận
    res = p.export_definition("tpl-1", str(out), DATE, overwrite=True)
    assert any("ASSIGNEE_INVALID" in w for w in res["warnings"])


# ================================================================== run cũ
def test_old_run_blocked_template_changed_resumes_normally(fake, db, tmp_path):
    path = write_def(tmp_path, base_def())
    p = planner_for(fake, db)
    _, run = start_def(p, path)
    r = p.store.get_run(run.run_id)
    r.state, r.wait_reason = "BLOCKED_TEMPLATE_CHANGED", "Mẫu đổi giữa chừng"
    p.store.save_run(r)
    fake.template_gone = True
    assert p.resume(run.run_id).state == "WAIT_GATE_1"
    fake.complete(task_by_step(fake, "d1g")["id"], by="u-lead")
    assert p.resume(run.run_id).state == "WAIT_EXTERNAL"
    assert fake.template_calls() == 0


def test_template_path_run_is_also_snapshot_only(fake, db):
    p = planner_for(fake, db)
    plan = p.preview(WORK, "tpl-1", DATE)
    assert plan.definition and plan.definition_source == "template"
    run = p.start(plan.plan_id, plan.plan_hash, "req-1")
    n = fake.template_calls()
    fake.template_version = 9
    fake.template_description = "đổi hết"
    fake.template_gone = True
    fake.complete(task_by_step(fake, "d1g")["id"], by="u-lead")
    assert p.resume(run.run_id).state == "WAIT_EXTERNAL" and fake.template_calls() == n


# ================================================================== MCP
def make_server(fake, tmp_path, user="u-dev"):
    p = planner_for(fake, str(tmp_path / "s.db"), user)
    return srv.create_server(lambda: p, allow_text_confirmation=True)


def test_mcp_preview_definition_cancel_adopt_export(fake, tmp_path):
    s = make_server(fake, tmp_path)
    path = write_def(tmp_path, base_def())
    plan = call(s, "plan_preview", {"work_code": WORK, "apply_date": DATE, "definition_path": path})
    assert plan["definition_version"] == "2026.12.01-1" and not [i for i in plan["issues"] if i["level"] == "error"]
    assert "đúng một" in call(s, "plan_preview", {"work_code": WORK, "apply_date": DATE}, expect_error=True)
    run = call(s, "plan_start", {"plan_id": plan["plan_id"], "plan_hash": plan["plan_hash"], "request_id": "request-0001"})
    assert run["state"] == "DRAFT_PLAN"
    x = put_task(fake, "tp", "DA001-507-90")
    out = call(s, "plan_adopt", {"run_id": run["run_id"], "step_key": "d1", "task_id": x["id"],
                                 "user_confirmation": ok_text("d1")})
    assert {r["step_id"]: r["task_id"] for r in out["steps"]}["d1"] == "tp"
    call(s, "plan_adopt", {"run_id": run["run_id"], "step_key": "d1a", "task_id": "tp", "user_confirmation": "ok"},
         expect_error=True)
    call(s, "plan_cancel", {"run_id": run["run_id"], "user_confirmation": "không hủy"}, expect_error=True)
    out = call(s, "plan_cancel", {"run_id": run["run_id"], "user_confirmation": f"xác nhận hủy run {WORK}"})
    assert out["state"] == "CANCELLED" and out["created_tasks"][0]["task_id"] == "tp"
    exp = call(s, "plan_export_definition", {"template_id": "tpl-1", "out_path": str(tmp_path / "e.json"),
                                              "apply_date": DATE})
    assert exp["steps"] == 8 and (tmp_path / "e.json").exists()


def test_mcp_cancel_with_elicitation_accept_and_decline(fake, tmp_path):
    import asyncio

    from fastmcp import Client
    from fastmcp.client.elicitation import ElicitResult
    s = srv.create_server(lambda: planner_for(fake, str(tmp_path / "s.db")), allow_text_confirmation=False)
    path = write_def(tmp_path, base_def())
    plan = call(s, "plan_preview", {"work_code": WORK, "apply_date": DATE, "definition_path": path})
    run = call(s, "plan_start", {"plan_id": plan["plan_id"], "plan_hash": plan["plan_hash"], "request_id": "request-0001"})

    def go(action):
        async def handler(message, response_type, params, ctx):
            return ElicitResult(action=action, content=True)

        async def inner():
            async with Client(s, elicitation_handler=handler, mode="legacy") as c:
                return (await c.call_tool("plan_cancel", {"run_id": run["run_id"]})).structured_content
        return asyncio.run(inner())
    with pytest.raises(Exception):
        go("decline")
    assert go("accept")["state"] == "CANCELLED"
