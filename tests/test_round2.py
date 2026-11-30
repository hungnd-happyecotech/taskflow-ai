"""Sửa vòng 2 theo rà soát hrm-ai-task-planner.review2: C02 C03 C04/C09/N02 C07/N01 C08 R08/N03/N04 R09 R10 N05 N06
và đối chiếu mẫu JSON/fake. Mỗi mục có test riêng."""
import base64
import json
import re
import sqlite3
import uuid

import httpx
import pytest

from taskflow_ai.client import HrmApiError, HrmAuthError, HrmClient
from taskflow_ai.config import Settings
from taskflow_ai.planner import PlannerError
from taskflow_ai.planner.models import PlanStep, StepState
from taskflow_ai.planner.service import _VERSIONED, render_docx_file
from taskflow_ai.safety import redact
from tests.fake_hrm import COMPLETE, CANCELLED, TENANT, TODO, FakeHrm, ok, preview_fixture
from tests.test_contracts import CONTRACTS, keys, make, sample
from tests.test_planner import Crash, WORK, client_for, planner_for, started, task_by_step


@pytest.fixture
def fake():
    return FakeHrm(preview_fixture())


@pytest.fixture
def db(tmp_path):
    return str(tmp_path / "state.db")


def creates(fake):
    return [r for r in fake.requests if r["path"] == "/api/task/create"]


def step_row(run, sid):
    return next(r for r in run.steps if r["step_id"] == sid)


def dump(db) -> str:
    return "\n".join(sqlite3.connect(db).iterdump())


# ================================================================ C02
def test_c02_hitting_max_pages_raises_clear_error_instead_of_not_found(fake):
    fake.max_page_total = 501                 # HRM báo 501 trang; client chỉ được phép duyệt 500
    with pytest.raises(HrmApiError, match="MAX_PAGES|500"):
        make(fake).task_find_by_code("KHONG-CO")
    pages = [int(r["query"]["page"]) for r in fake.requests if r["path"] == "/api/task/get-paging"]
    assert max(pages) == 500


def test_c02_exactly_500_pages_is_fine(fake):
    fake.max_page_total = 500
    assert make(fake).task_find_by_code("KHONG-CO") is None


# ================================================================ C03
def _tree(fake):
    fake.tasks["c1"] = {"id": "c1", "code": f"{WORK}01", "title": "Con 1", "statusId": TODO,
                        "parentTaskId": fake.parent_id}
    fake.tasks["g1"] = {"id": "g1", "code": f"{WORK}0101", "title": "Cháu 1", "statusId": TODO,
                        "parentTaskId": "c1"}


def test_c03_fake_follows_h_keyword_rule_child_code_is_not_found_by_keyword(fake):
    _tree(fake)
    items = make(fake).task_get_paging(keyword=f"{WORK}01")["items"]
    assert items == []                        # cha (WORK) không khớp keyword ⇒ cây không chứa con (H TaskService.cs:151-164)


def test_c03_finds_child_and_grandchild_by_code_without_keyword_hit(fake):
    _tree(fake)
    c = make(fake)
    assert c.task_find_by_code(f"{WORK}01")["id"] == "c1"
    assert c.task_find_by_code(f"{WORK}0101")["id"] == "g1"
    assert c.task_find_by_code(f"{WORK}0199") is None


def test_c03_preview_finds_parent_that_is_a_child_of_another_task(fake, db):
    fake.tasks["grp"] = {"id": "grp", "code": "DA001-5", "title": "Nhóm", "statusId": TODO, "parentTaskId": None}
    fake.tasks[fake.parent_id]["parentTaskId"] = "grp"
    plan = planner_for(fake, db).preview(WORK, "tpl-1", "2026-12-01")
    assert plan.parent_task_id == fake.parent_id


# ================================================================ C04 / C09 / N02
def test_c04_resume_replays_post_with_same_key_and_stored_payload(fake, db):
    p = planner_for(fake, db)
    plan = p.preview(WORK, "tpl-1", "2026-12-01")
    calls = {"n": 0}

    def crash(req):
        if req.url.path == "/api/task/create":
            calls["n"] += 1
            if calls["n"] == 1:
                raise Crash()
    fake.faults.append(crash)
    with pytest.raises(Crash):
        p.start(plan.plan_id, plan.plan_hash, request_id="r1")
    first = creates(fake)[0]
    fake.faults.clear()
    run_id = p.store.run_by_request_id("r1").run_id
    run = p.resume(run_id)
    again = creates(fake)[1]
    assert again["headers"]["idempotency-key"] == first["headers"]["idempotency-key"]
    assert again["body"] == first["body"]                         # đúng payload đã lưu, không dựng lại
    assert run.state == "WAIT_GATE_1"


def test_n02_conflict_is_investigable_and_resume_never_adopts_conflicting_task(fake, db):
    p = planner_for(fake, db)
    plan = p.preview(WORK, "tpl-1", "2026-12-01")
    fake.tasks["old"] = {"id": "old", "code": "X1", "title": "khác", "statusId": TODO, "parentTaskId": fake.parent_id,
                         "tags": f"planner:{WORK}:d1", "_key": f"taskflow-ai:{TENANT}:{WORK}:d1", "_hash": "other"}
    run = p.start(plan.plan_id, plan.plan_hash, request_id="r1")
    assert "409" in (run.last_error or "")
    assert step_row(run, "d1")["op_state"] == "CREATING" and step_row(run, "d1")["task_id"] is None
    kinds = [e["kind"] for e in p.store.events(run.run_id)]
    assert "create_conflict" in kinds
    for _ in range(2):                                            # resume nhiều lần vẫn không nhận task xung đột
        again = p.resume(run.run_id)
        assert "409" in (again.last_error or "")
        assert step_row(again, "d1")["task_id"] is None and again.state != "WAIT_GATE_1"
    assert len(creates(fake)) == 3                                # mỗi lần resume replay POST để HRM kiểm hash
    assert not [r for r in fake.requests if r["path"] == "/api/task/get-paging"
                and "planner:" in r["query"].get("keyword", "")]


# ================================================================ C07 / N01
def test_n01_gate_created_with_complete_status_is_replaced_and_does_not_self_pass(fake, db):
    for it in fake.preview_items:
        if it["templateDetailId"] == "d1g":
            it["statusId"] = COMPLETE
    p = planner_for(fake, db, "u-lead")                           # actor tạo = người duyệt ⇒ H đóng dấu completedBy
    plan = p.preview(WORK, "tpl-1", "2026-12-01")
    assert next(s for s in plan.steps if s.step_id == "d1g").status_id == TODO
    assert any(i.code == "STATUS_REPLACED" and i.level == "warning" for i in plan.issues)
    run = p.start(plan.plan_id, plan.plan_hash, request_id="r1")
    gate = task_by_step(fake, "d1g")
    assert gate["statusId"] == TODO and gate["completedById"] is None
    assert run.state == "WAIT_GATE_1" and run.gates_passed == 0
    assert fake.write_count("/api/task/update-status") == 0


def test_c07_terminal_or_unknown_preview_status_is_replaced_for_all_steps(fake, db):
    for it, sid in zip(fake.preview_items, [COMPLETE, CANCELLED, "khong-co"] + [TODO] * 10):
        it["statusId"] = sid
    p = planner_for(fake, db)
    plan = p.preview(WORK, "tpl-1", "2026-12-01")
    assert {s.status_id for s in plan.steps} == {TODO}


def test_c07_terminal_preview_status_without_initial_status_is_an_error(fake, db):
    fake.status_list = [fake.statuses[COMPLETE], fake.statuses[CANCELLED]]
    for it in fake.preview_items:
        it["statusId"] = COMPLETE
    plan = planner_for(fake, db).preview(WORK, "tpl-1", "2026-12-01")
    assert "NO_STATUS" in {i.code for i in plan.errors}


def test_n01_gate_that_comes_back_complete_from_create_is_not_accepted(fake, db):
    """Phòng thủ chiều sâu: dù status đã được thay, nếu HRM trả task cổng đã hoàn thành thì không tính là duyệt."""
    p = planner_for(fake, db, "u-lead")
    orig = fake._create

    def sneaky(req, user):
        r = orig(req, user)
        body = json.loads(req.content)
        if body["title"].startswith("Cổng 1"):
            tid = r.json()["data"]["id"]
            fake.tasks[tid].update(statusId=COMPLETE, completedById=user)
            return ok(fake.view(fake.tasks[tid]))             # H trả luôn trạng thái hoàn thành trong phản hồi tạo
        return r
    fake._create = sneaky
    plan = p.preview(WORK, "tpl-1", "2026-12-01")
    run = p.start(plan.plan_id, plan.plan_hash, request_id="r1")
    assert run.gates_passed == 0 and run.state != "WAIT_GATE_2"


def test_n07_gate_completed_after_preview_is_detected_even_when_create_returns_echo(fake, db):
    """N07: HRM thật trả bản echo ở lần tạo đầu (status/completedById null) ⇒ phải đọc lại task bằng GET trước khi coi cổng hợp lệ."""
    fake.create_echo = True
    p = planner_for(fake, db, "u-lead")
    orig = fake._create

    def drifted(req, user):
        r = orig(req, user)
        body = json.loads(req.content)
        if body["title"].startswith("Cổng 1"):               # cờ status đổi sau preview ⇒ H đóng dấu người tạo là người hoàn thành
            tid = r.json()["data"]["id"]
            fake.tasks[tid].update(statusId=COMPLETE, completedById=user)
        return r
    fake._create = drifted
    plan = p.preview(WORK, "tpl-1", "2026-12-01")
    run = p.start(plan.plan_id, plan.plan_hash, request_id="r1")
    assert run.gates_passed == 0 and run.state != "WAIT_GATE_2"
    assert fake.write_count("/api/task/update-status") == 0


# ================================================================ C08
def test_c08_radius_is_carried_from_preview_to_create_and_contract(fake, db):
    for it in fake.preview_items:
        if it["templateDetailId"] == "d1":
            it["radius"] = 150
    started(fake, db)
    assert task_by_step(fake, "d1")["radius"] == 150
    assert task_by_step(fake, "d1a")["radius"] == 0               # 0 là giá trị hợp lệ, không bị bỏ
    ref = keys(sample("task_create_request.json"))
    assert "radius" in ref
    for r in creates(fake):
        assert set(json.loads(r["body"])) <= ref | {"clientRequestKey"}


def test_c08_every_preview_field_maps_to_a_create_field(fake, db):
    started(fake, db)
    body = json.loads(creates(fake)[0]["body"])
    for k in ("description", "priority", "taskType", "radius", "startDate", "dueDate", "estimatedHours",
              "sortOrder", "assigneeId", "reporterId", "statusId", "followerIds", "taskPositions", "checklists"):
        assert k in body, k


# ================================================================ R09
def test_r09_redact_json_quoted_header_and_cloud_messages():
    raw = ('{"password":"PW-FAKE-1","refreshToken": "RT-FAKE-2", "x": "ok"} Authorization: Basic QkFTSUNGQUtF '
           "X-Api-Key: KEY-FAKE-3 Cookie: sid=CK-FAKE-4; Set-Cookie: s=SC-FAKE-5 "
           'Cloud: upload failed {"access_token":"AT-FAKE-6","client_secret":"CS-FAKE-7"}')
    out = redact(raw, limit=2000)
    for secret in ("PW-FAKE-1", "RT-FAKE-2", "QkFTSUNGQUtF", "KEY-FAKE-3", "CK-FAKE-4", "SC-FAKE-5", "AT-FAKE-6",
                   "CS-FAKE-7"):
        assert secret not in out, secret
    assert '"x": "ok"' in out                                      # không che thừa trường vô hại


def test_r09_secrets_in_http_error_never_reach_sqlite_runs_or_events(fake, db):
    msg = ('{"password":"PW-FAKE-1","refreshToken":"RT-FAKE-2"} Authorization: Basic QkFTSUNGQUtF '
           "X-Api-Key: KEY-FAKE-3 Cookie: sid=CK-FAKE-4")

    def boom(req):
        if req.url.path == "/api/task/create":
            return httpx.Response(400, json={"isSuccess": False, "message": msg})
    fake.faults.append(boom)
    p, _, run = started(fake, db)
    assert run.last_error and "[REDACTED]" in run.last_error
    text = dump(db)
    assert "error" in text
    for secret in ("PW-FAKE-1", "RT-FAKE-2", "QkFTSUNGQUtF", "KEY-FAKE-3", "CK-FAKE-4"):
        assert secret not in text, secret


# ================================================================ R10
def _ps(name="Soạn đặc tả " * 8):
    return PlanStep(step_id="s1", root_index=0, name=name)


def _st(rev, h="a1b2c3d4e5f6"):
    from taskflow_ai.planner.models import ContentSection
    return StepState(step_id="s1", content=[ContentSection(heading="H", text="T")], content_rev=rev, content_hash=h)


def test_r10_long_task_code_keeps_hash_and_docx_suffix_and_old_versions_still_match():
    code = "DA" + "9" * 98                                          # mã 100 ký tự (AppTask.cs:14-18)
    n1, _, _ = render_docx_file(WORK, code, _ps(), _st(1))
    n12, _, _ = render_docx_file(WORK, code, _ps(), _st(12, "ffeeddcc0011"))
    assert n1.endswith("-v1-a1b2c3d4.docx") and n12.endswith("-v12-ffeeddcc.docx")
    assert len(n1) <= 150 and len(n12) <= 150
    m1, m12 = _VERSIONED.match(n1), _VERSIONED.match(n12)
    assert m1 and m12 and m1["prefix"] == m12["prefix"]            # bản cũ nhận ra được dù tên bị cắt
    assert re.fullmatch(rf"{re.escape(m12['prefix'])}-v\d+-[0-9a-f]{{8}}\.docx", n1)


def test_r10_short_names_unchanged():
    n, _, _ = render_docx_file(WORK, "DA001-512", _ps("Đặc tả"), _st(2))
    assert n == "DA001-512-dac-ta-v2-a1b2c3d4.docx"


# ================================================================ R08 / N03 / N04
def _drift_setup(fake, db):
    p, plan, run = started(fake, db)
    assert run.state == "WAIT_GATE_1"
    return p, plan, run


def test_n03_merge_rejects_duplicate_gate_number_before_any_hrm_write(fake, db):
    p, plan, run = _drift_setup(fake, db)
    for it in fake.preview_items:                                  # Cổng 1 cũ thành việc thường; Cổng 1 mới ở stage 2
        if it["templateDetailId"] == "d1g":
            it["title"] = "Duyệt phân tích (không còn là cổng)"
    new = dict(preview_fixture()[4], tempId="t2g", templateDetailId="d2g", title="Cổng 1: Duyệt phát triển",
               parentTempId="t2", assigneeId="u-lead", sortOrder=9)
    fake.preview_items.append(new)
    fake.template_description = "Mẫu đã sửa"
    writes_before, plan_before = fake.write_count(), p.store.get_run(run.run_id).plan_id
    with pytest.raises(PlannerError, match="[Tt]rùng"):
        p.resume(run.run_id, accept_template_version=3)
    assert fake.write_count() == writes_before
    assert p.store.get_run(run.run_id).plan_id == plan_before


def test_n04_fingerprint_ignores_caller_dependent_fields(fake, db):
    p, _, run = _drift_setup(fake, db)                              # preview/start bằng u-dev (canManage=False)
    lead = planner_for(fake, db, "u-lead")                          # người duyệt: canManage=True
    out = lead.resume(run.run_id)
    assert out.state == "WAIT_GATE_1", out.last_error
    assert not [e for e in p.store.events(run.run_id) if e["kind"] == "template_drift"]


def test_n04_version_comes_from_list_endpoint_when_detail_lacks_it(fake, db):
    fake.detail_has_version = False
    p = planner_for(fake, db)
    plan = p.preview(WORK, "tpl-1", "2026-12-01")
    assert plan.template_version == 3
    run = p.start(plan.plan_id, plan.plan_hash, request_id="r1")
    fake.template_version = 4
    blocked = p.resume(run.run_id)
    assert blocked.state == "BLOCKED_TEMPLATE_CHANGED" and "3 → 4" in (blocked.wait_reason or "")
    assert p.resume(run.run_id, accept_template_version=4).state == "WAIT_GATE_1"


def test_n04_accept_works_when_template_has_no_version_at_all(fake, db):
    fake.detail_has_version = False
    fake.template_version = None
    p = planner_for(fake, db)
    plan = p.preview(WORK, "tpl-1", "2026-12-01")
    run = p.start(plan.plan_id, plan.plan_hash, request_id="r1")
    fake.template_description = "Mẫu đã sửa nội dung"
    blocked = p.resume(run.run_id)
    assert blocked.state == "BLOCKED_TEMPLATE_CHANGED"
    fp = re.search(r"accept_template_fingerprint='?([0-9a-f]{12})", blocked.wait_reason or "")
    assert fp, blocked.wait_reason                                   # hướng dẫn không còn là accept_template_version=None
    with pytest.raises(PlannerError):
        p.resume(run.run_id, accept_template_fingerprint="000000000000")
    assert p.resume(run.run_id, accept_template_fingerprint=fp.group(1)).state == "WAIT_GATE_1"


# ================================================================ N05
def b64(d: dict) -> str:
    return base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")


GUID = "6f1c2a8e-3b0d-4c55-9a77-0a1b2c3d4e03"


def forbid_me(fake):
    fake.faults.append(lambda req: httpx.Response(403, json={"isSuccess": False, "message": "forbidden"})
                       if req.url.path == "/api/auth/me" else None)


def test_n05_403_on_auth_me_gives_clear_guidance(fake):
    forbid_me(fake)
    with pytest.raises(HrmAuthError, match="HRM_ACTOR_ID") as e:
        make(fake).current_user_id
    assert "ủy quyền" in str(e.value)


def test_n05_verified_actor_id_from_token_claim_is_used(fake):
    forbid_me(fake)
    tok = f"tok-u-dev.{b64({'sub': GUID, 'database': 'tenant-z'})}.sig"
    c = make(fake, token=tok, actor_id=GUID.upper())
    assert c.current_user_id == GUID and c.tenant == "tenant-z"


@pytest.mark.parametrize("actor,claims", [("không-phải-guid", {"sub": GUID}),
                                          (GUID, {"sub": "00000000-0000-0000-0000-000000000009"}),
                                          (GUID, {}), (GUID, None)])
def test_n05_unverifiable_actor_id_is_rejected(fake, actor, claims):
    forbid_me(fake)
    tok = "tok-u-dev" if claims is None else f"tok-u-dev.{b64(claims)}.sig"
    with pytest.raises(HrmAuthError):
        make(fake, token=tok, actor_id=actor).current_user_id


def test_n05_settings_reads_hrm_actor_id():
    s = Settings.from_env({"HRM_BASE_URL": "https://h", "HRM_TOKEN": "t", "HRM_ACTOR_ID": GUID})
    assert s.actor_id == GUID


# ================================================================ N06
def test_n06_refresh_to_different_actor_stops_before_replaying_write(fake):
    fake.valid_tokens = {"tok-u-dev"}
    c = make(fake, refresh_token="rt-u-lead", identity="dev")
    assert c.current_user_id == "u-dev"
    fake.valid_tokens.discard("tok-u-dev")                          # token hết hạn ⇒ 401 ⇒ refresh ⇒ token của u-lead
    with pytest.raises(HrmAuthError, match="actor|người dùng"):
        c.task_create({"title": "A", "statusId": TODO, "projectId": "p"}, idempotency_key="k")
    assert len(creates(fake)) == 1 and not fake.tasks.keys() - {fake.parent_id}      # KHÔNG replay, không tạo gì


def test_n06_refresh_same_actor_revalidates_then_replays(fake):
    fake.valid_tokens = {"tok-u-dev"}
    c = make(fake, refresh_token="rt-u-dev", identity="dev")
    assert c.current_user_id == "u-dev"
    fake.valid_tokens.discard("tok-u-dev")
    c.task_create({"title": "A", "statusId": TODO, "projectId": "p"}, idempotency_key="k")
    order = [p for _, p in fake.calls if p in ("/api/auth/me", "/api/auth/refresh", "/api/task/create")]
    assert order == ["/api/auth/me", "/api/task/create", "/api/auth/refresh", "/api/auth/me", "/api/task/create"]


# ================================================================ mẫu JSON / fake
ID_KEYS = {"id", "tempId", "parentTempId", "templateDetailId", "assigneeId", "reporterId", "statusId", "projectId",
           "parentTaskId"}


def test_contract_samples_use_real_guids_and_success_message():
    for name in ("auth_me_response.json", "preview_item.json", "task_create_request.json",
                 "task_detail_response.json"):
        data = sample(name)
        body = data.get("data", data)
        for k, v in body.items():
            if k in ID_KEYS and v is not None:
                uuid.UUID(str(v))                                    # raise nếu không phải GUID
        if "message" in data:
            assert data["message"] == "Success", name


def test_fake_envelope_message_is_success_and_detail_has_name_and_completed_date(fake):
    raw = fake.handle(httpx.Request("GET", f"https://hrm.test/api/task/get-by-id/{fake.parent_id}",
                                    headers={"Authorization": "Bearer tok-u-dev"})).json()
    assert raw["message"] == "Success"
    ref = sample("task_detail_response.json")
    assert set(raw["data"]["status"]) == set(ref["_status_keys"]) and "completedDate" in raw["data"]


def test_status_null_in_detail_is_treated_as_not_complete(fake, db):
    p, _, run = started(fake, db)
    gate = task_by_step(fake, "d1g")
    fake.complete(gate["id"], by="u-lead")
    fake.null_status.add(gate["id"])                                 # H có thể trả status=null
    out = planner_for(fake, db).resume(run.run_id)
    assert out.state == "WAIT_GATE_1" and out.gates_passed == 0


def test_whole_flow_with_real_guids(fake, db):
    ns = uuid.UUID("12345678-1234-5678-1234-567812345678")
    g = lambda s: str(uuid.uuid5(ns, s)) if s else s                # noqa: E731
    fk = FakeHrm([])
    fk.statuses = {g(k): {**v, "id": g(k)} for k, v in fake.statuses.items()}
    fk.tasks[fk.parent_id]["statusId"] = g(TODO)
    for it in preview_fixture():
        for k in ("tempId", "parentTempId", "templateDetailId", "assigneeId", "reporterId", "statusId"):
            it[k] = g(it[k])
        it["positionIds"] = [g(x) for x in it["positionIds"]]
        it["followerIds"] = [g(x) for x in it["followerIds"]]
        fk.preview_items.append(it)
    dev = g("u-dev")
    p = planner_for(fk, db, dev)
    plan = p.preview(WORK, "tpl-1", "2026-12-01")
    run = p.start(plan.plan_id, plan.plan_hash, request_id="r1")
    assert run.state == "WAIT_GATE_1", run.last_error
    for r in creates(fk):
        b = json.loads(r["body"])
        for k in ("statusId", "assigneeId", "reporterId"):
            uuid.UUID(b[k])
        assert all(uuid.UUID(x) for x in b.get("followerIds", []))
