"""Hợp đồng với HRM thật: fake_hrm.py phải khớp JSON mẫu trong tests/contracts/ (sát DTO hrm, ghi nguồn
file:dòng), và client/planner phải gửi đúng hình dạng đó. (C01–C13)"""
import json
from pathlib import Path

import httpx
import pytest

from taskflow_ai.client import HrmApiError, HrmAuthError, HrmClient
from taskflow_ai.config import Settings
from tests.fake_hrm import COMPLETE, TENANT, TODO, FakeHrm, preview_fixture
from tests.test_planner import WORK, client_for, planner_for, started, task_by_step

CONTRACTS = Path(__file__).parent / "contracts"


def sample(name: str) -> dict:
    return json.loads((CONTRACTS / name).read_text(encoding="utf-8"))


def keys(d: dict) -> set[str]:
    return {k for k in d if not k.startswith("_")}


def make(fake, token="tok-u-dev", **kw):
    return HrmClient("https://hrm.test", token, transport=fake.transport, sleep=lambda s: None, **kw)


@pytest.fixture
def fake():
    return FakeHrm(preview_fixture())


@pytest.fixture
def db(tmp_path):
    return str(tmp_path / "state.db")


def test_every_contract_sample_documents_its_hrm_source():
    for f in CONTRACTS.glob("*.json"):
        text = json.loads(f.read_text(encoding="utf-8"))
        assert ".cs:" in json.dumps(text), f"{f.name}: thiếu ghi chú nguồn file:dòng của hrm"


# ---------------------------------------------------------------- fake ↔ mẫu
def test_fake_preview_items_match_task_apply_item_sample():
    for it in preview_fixture():
        assert set(it) == keys(sample("preview_item.json")), set(it) ^ keys(sample("preview_item.json"))


def test_fake_task_detail_matches_sample_and_flags_live_under_status(fake):
    ref = sample("task_detail_response.json")
    t = make(fake).task_get_by_id(fake.parent_id)
    assert set(ref["_data_keys_required"]) <= set(t), set(ref["_data_keys_required"]) - set(t)
    assert set(t["status"]) == set(ref["_status_keys"])
    assert "isComplete" not in t and "name" not in t
    raw = fake.handle(httpx.Request(
        "GET", f"https://hrm.test/api/task/get-by-id/{fake.parent_id}", headers={"Authorization": "Bearer tok-u-dev"}))
    assert set(raw.json()) == keys(ref)                 # envelope camelCase đúng 4 khóa


def test_fake_paging_envelope_matches_sample(fake):
    ref = sample("paging_response.json")
    page = make(fake).task_get_paging(keyword=WORK)
    assert set(page) == set(ref["data"])


def test_fake_auth_me_matches_sample(fake):
    ref = sample("auth_me_response.json")
    c = make(fake)
    assert c.current_user_id == "u-dev" and c.tenant == TENANT
    raw = fake.handle(httpx.Request("GET", "https://hrm.test/api/auth/me", headers={"Authorization": "Bearer tok-u-dev"}))
    assert set(ref["_data_keys_required"]) <= set(raw.json()["data"])


def test_fake_status_get_all_matches_sample(fake):
    st = make(fake).task_status_get_all()
    assert set(st[0]) == set(sample("misc.json")["status_get_all_item"]["keys"])


# ---------------------------------------------------------------- C01 / C02: paging
def test_c01_paging_is_get_with_query_not_post(fake):
    make(fake).task_get_paging(keyword="x", page=2, page_size=7)
    req = [r for r in fake.requests if r["path"] == "/api/task/get-paging"][0]
    assert req["method"] == "GET" and req["body"] == b""
    assert req["query"]["page"] == "2" and req["query"]["pageSize"] == "7" and req["query"]["keyword"] == "x"
    assert set(req["query"]) <= set(sample("paging_response.json")["_query_keys"])


def test_c02_walks_every_page_to_find_exact_code(fake):
    for i in range(45):
        fake.tasks[f"x{i}"] = {"id": f"x{i}", "code": f"ZZ-999{i:02d}", "title": "Z", "statusId": TODO,
                               "parentTaskId": None}          # chứa "ZZ-999" ⇒ cùng kết quả keyword
    fake.tasks["target"] = {"id": "target", "code": "ZZ-999", "title": "Z", "statusId": TODO, "parentTaskId": None}
    t = make(fake).task_find_by_code("ZZ-999", page_size=10)
    assert t and t["id"] == "target"
    pages = [r["query"]["page"] for r in fake.requests if r["path"] == "/api/task/get-paging"]
    assert pages == ["1", "2", "3", "4", "5"]          # đủ trang, dừng khi hết totalPages


# ---------------------------------------------------------------- C03: đầu mục nằm dưới task khác
def test_c03_parent_found_under_another_task_via_subtasks(fake, db):
    fake.tasks["grp"] = {"id": "grp", "code": "DA001-5", "title": "Nhóm", "statusId": TODO, "parentTaskId": None}
    fake.tasks[fake.parent_id]["parentTaskId"] = "grp"      # mã con = mã cha + 2 ký tự (H BuildSubTaskTree)
    plan = planner_for(fake, db).preview(WORK, "tpl-1", "2026-12-01")
    assert plan.parent_task_id == fake.parent_id
    assert not [i for i in plan.issues if i.code == "PARENT_NOT_FOUND"]


# ---------------------------------------------------------------- C04 / C09: Idempotency-Key
def test_c09_every_create_carries_stable_idempotency_key(fake, db):
    started(fake, db)
    creates = [r for r in fake.requests if r["path"] == "/api/task/create"]
    assert creates
    keys_ = [r["headers"]["idempotency-key"] for r in creates]
    assert len(set(keys_)) == len(keys_)
    assert f"taskflow-ai:{TENANT}:{WORK}:d1" in keys_ and all(len(k) <= 200 for k in keys_)


def test_c09_replay_returns_same_task_and_conflict_is_409(fake):
    c = make(fake)
    body = {"title": "A", "statusId": TODO, "projectId": "proj-1"}
    a = c.task_create(body, idempotency_key="k-1")
    b = c.task_create(dict(body), idempotency_key="k-1")
    assert a["id"] == b["id"] and fake.idem_replays == 1 and len(fake.tasks) == 2
    with pytest.raises(HrmApiError) as e:
        c.task_create({**body, "title": "B"}, idempotency_key="k-1")
    assert e.value.status == 409


def test_c04_timeout_after_commit_reconciled_by_idempotency_key_without_tag_search(fake, db):
    fake.drop_after_commit.add("/api/task/create")
    p, _, run = started(fake, db)
    assert run.state == "WAIT_GATE_1"
    assert len(fake.tasks) - 1 == 3                     # đúng 3 việc của giai đoạn 1, không trùng
    assert fake.idem_replays >= 1
    for r in fake.requests:
        assert "planner:" not in r["query"].get("keyword", "")


def test_c04_resume_after_crash_never_searches_marker_by_keyword(fake, db):
    p, _, run = started(fake, db)
    p.resume(run.run_id)
    for r in fake.requests:
        assert "planner:" not in r["query"].get("keyword", "")


def test_c09_key_conflict_surfaces_as_clear_error_not_duplicate(fake, db):
    p = planner_for(fake, db)
    plan = p.preview(WORK, "tpl-1", "2026-12-01")
    fake.tasks["old"] = {"id": "old", "code": "X", "title": "khác", "statusId": TODO, "parentTaskId": None,
                         "_key": f"taskflow-ai:{TENANT}:{WORK}:d1", "_hash": "other"}
    run = p.start(plan.plan_id, plan.plan_hash, request_id="req-1")
    assert "409" in (run.last_error or "") or "xung đột" in (run.last_error or "").lower()
    assert len([t for t in fake.tasks.values() if t.get("title") == "Việc 1: Phân tích"]) == 0


# ---------------------------------------------------------------- C05–C08: payload tạo task
def test_c05_c06_c07_c08_create_payload_matches_hrm_dto_and_preview(fake, db):
    started(fake, db)
    ref = sample("task_create_request.json")
    prev = {i["templateDetailId"]: i for i in preview_fixture()}
    for r in [r for r in fake.requests if r["path"] == "/api/task/create"]:
        body = json.loads(r["body"])
        assert set(body) <= keys(ref) - {"_required"} | {"clientRequestKey"}, set(body) - keys(ref)
        assert set(ref["_required"]) <= set(body)
        assert "name" not in body and "templateDetailId" not in body
    t = task_by_step(fake, "d1")
    p = prev["d1"]
    assert t["title"] == f"{p['title']} - {WORK} - Đầu mục" and t["statusId"] == TODO   # C05/C06/C07 (việc cha: hậu tố mã - tên gốc)
    assert t["description"] == p["description"] and t["taskType"] == p["taskType"]
    assert t["estimatedHours"] == 4.5 and t["sortOrder"] == p["sortOrder"]     # C08
    assert t["followerIds"] == ["u-ba"] and t["taskPositions"] == [{"positionId": "pos-1"}]
    assert [c["title"] for c in t["checklists"]] == ["Kiểm tra A", "Kiểm tra B"]
    assert [c["sortOrder"] for c in t["checklists"]] == [0, 1]       # H đánh 0-based theo mảng
    assert t["tags"].endswith(f"planner:{WORK}:d1")                           # marker vẫn để truy vết


def test_c07_missing_preview_status_falls_back_to_initial_status_from_status_get_all(fake, db):
    for it in fake.preview_items:
        it["statusId"] = None
    started(fake, db)
    assert task_by_step(fake, "d1")["statusId"] == TODO
    assert any(r["path"] == "/api/task/status/get-all" for r in fake.requests)


def test_c07_no_valid_status_is_a_plan_error_and_nothing_is_written(db):
    import tests.fake_hrm as fh
    f = FakeHrm(preview_fixture())
    for it in f.preview_items:
        it["statusId"] = None
    f.status_list = [fh.STATUSES[COMPLETE], fh.STATUSES[fh.CANCELLED]]      # chỉ có trạng thái cuối
    plan = planner_for(f, db).preview(WORK, "tpl-1", "2026-12-01")
    assert "NO_STATUS" in {i.code for i in plan.errors}
    assert f.writes == []


def test_c05_preview_title_is_used_for_gate_detection(fake, db):
    plan = planner_for(fake, db).preview(WORK, "tpl-1", "2026-12-01")
    assert plan.gates == {1: "d1g", 2: "d4g"} and plan.steps[0].name == "Việc 1: Phân tích"


# ---------------------------------------------------------------- C10: update-status trả chuỗi
def test_c10_update_status_returns_string_and_gate_is_reread_by_get(fake, db):
    r = make(fake).task_update_status(fake.parent_id, COMPLETE)
    assert isinstance(r, str)
    assert sample("misc.json")["update_status_response"]["data_type"] == "string"
    p, _, run = started(fake, db)
    fake.calls.clear()
    p2 = planner_for(fake, db, "u-lead", )
    p2.approve_gate(run.run_id, 1, "Tôi duyệt cổng 1 của DA001-507 đồng ý")
    i = fake.calls.index(("PATCH", f"/api/task/update-status/{task_by_step(fake, 'd1g')['id']}"))
    assert fake.calls[i + 1][0:2] == ("GET", f"/api/task/get-by-id/{task_by_step(fake, 'd1g')['id']}")


# ---------------------------------------------------------------- C11: refresh
def test_c11_refresh_body_is_identity_and_refresh_token(fake):
    fake.valid_tokens = set()
    c = make(fake, refresh_token="rt-u-dev", identity="dev@example.test")
    assert c.task_get_by_id(fake.parent_id)["id"] == fake.parent_id
    assert set(fake.refresh_bodies[0]) == set(sample("misc.json")["refresh_request"]["keys"])
    assert fake.refresh_bodies[0]["identity"] == "dev@example.test"


def test_c11_refresh_without_identity_is_auth_error_and_not_sent(fake):
    fake.valid_tokens = set()
    with pytest.raises(HrmAuthError):
        make(fake, refresh_token="rt-u-dev").task_get_by_id(fake.parent_id)
    assert fake.refresh_calls == 0


def test_c11_settings_read_identity_env():
    s = Settings.from_env({"HRM_BASE_URL": "https://x", "HRM_TOKEN": "t", "HRM_IDENTITY": "dev@example.test"})
    assert s.identity == "dev@example.test"


# ---------------------------------------------------------------- C12: attachment
def test_c12_attachment_listing_filters_entity_type_and_group(fake):
    c = make(fake)
    a = c.attachment_create(2, "T1", 1, "a.docx", b"1")
    c.attachment_create(2, "T1", 2, "b.docx", b"2")        # nhóm tệp khác
    c.attachment_create(3, "T1", 1, "c.docx", b"3")        # loại thực thể khác
    assert [x["id"] for x in c.attachment_get_by_entity(2, "T1", 1)] == [a["id"]]
    q = [r for r in fake.requests if r["path"] == "/api/attachment/get-by-entity"][0]["query"]
    assert set(q) == set(sample("misc.json")["attachment_get_by_entity_query"]["keys"])


# ---------------------------------------------------------------- C13: actor từ /auth/me
def test_c13_actor_is_hrm_guid_from_auth_me_not_raw_jwt_sub(fake):
    import base64
    p = base64.urlsafe_b64encode(json.dumps({"sub": "sso-subject-999"}).encode()).rstrip(b"=").decode()
    c = make(fake, token=f"tok-u-dev.{p}.sig")
    assert c.current_user_id == "u-dev"
    assert [r for r in fake.requests if r["path"] == "/api/auth/me"]


def test_c13_no_user_id_override_in_config_and_actor_reverified_after_refresh(fake):
    assert "user_id" not in Settings.model_fields
    fake.valid_tokens = set()
    c = make(fake, refresh_token="rt-u-dev", identity="i")
    fake.valid_tokens.add("tok-u-dev")
    assert c.current_user_id == "u-dev"
    n = len([r for r in fake.requests if r["path"] == "/api/auth/me"])
    fake.valid_tokens.clear()
    c.task_get_by_id(fake.parent_id)                      # 401 → refresh → token đổi
    assert c.current_user_id == "u-dev"
    assert len([r for r in fake.requests if r["path"] == "/api/auth/me"]) == n + 1


def test_c13_planner_actor_comes_from_me(fake, db):
    assert planner_for(fake, db, "u-lead").actor == "u-lead"
