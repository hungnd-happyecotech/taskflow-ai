import json
import logging

import httpx
import pytest

from taskflow_ai.client import (AmbiguousWriteError, HrmApiError, HrmAuthError, HrmClient,
                                WriteBlocked, ReadOnlyClient)
from taskflow_ai.config import Settings
from tests.fake_hrm import COMPLETE, TODO, FakeHrm, ok, preview_fixture

SECRET = "tok-u-dev"
NEW = {"title": "a", "statusId": TODO, "projectId": "proj-1"}


def make(fake: FakeHrm, **kw) -> HrmClient:
    return HrmClient("https://hrm.test", SECRET, transport=fake.transport, sleep=lambda s: None, **kw)


def test_settings_from_env_and_no_secret_in_repr(monkeypatch):
    monkeypatch.setenv("HRM_BASE_URL", "https://hrm.test/")
    monkeypatch.setenv("HRM_TOKEN", "s3cret-token")
    s = Settings.from_env()
    assert s.base_url == "https://hrm.test"
    assert s.token.get_secret_value() == "s3cret-token"
    assert "s3cret-token" not in repr(s) and "s3cret-token" not in str(s)


def test_settings_missing_env(monkeypatch):
    monkeypatch.delenv("HRM_BASE_URL", raising=False)
    monkeypatch.delenv("HRM_TOKEN", raising=False)
    with pytest.raises(ValueError, match="HRM_BASE_URL"):
        Settings.from_env()


def test_unwraps_envelope_and_sends_bearer():
    fake = FakeHrm(preview_fixture())
    items = make(fake).template_apply_preview("tpl-1", "2026-12-01")
    assert len(items) == 8


def test_success_false_with_http_200_raises():
    fake = FakeHrm()
    fake.faults.append(lambda r: httpx.Response(200, json={"isSuccess": False, "message": "lỗi nghiệp vụ"})
                       if r.url.path == "/api/task/create" else None)
    with pytest.raises(HrmApiError, match="lỗi nghiệp vụ"):
        make(fake).task_create(NEW)


def test_http_400_with_envelope_raises_with_message():
    fake = FakeHrm()
    with pytest.raises(HrmApiError, match="Tiêu đề công việc bắt buộc") as e:
        make(fake).task_create({"title": "", "statusId": TODO})
    assert e.value.status == 400


def test_get_retries_on_5xx_then_succeeds():
    fake = FakeHrm(preview_fixture())
    n = {"c": 0}

    def flaky(req):
        if req.url.path.startswith("/api/task/get-by-id") and n["c"] < 2:
            n["c"] += 1
            return httpx.Response(503, json={})
    fake.faults.append(flaky)
    t = make(fake).task_get_by_id("parent-507")
    assert t["id"] == "parent-507" and n["c"] == 2


def test_get_gives_up_after_max_retries():
    fake = FakeHrm()
    fake.faults.append(lambda r: httpx.Response(500, json={}))
    with pytest.raises(HrmApiError):
        make(fake, max_retries=2).task_get_by_id("x")
    assert len(fake.calls) == 3


def test_create_not_retried_on_5xx_is_ambiguous():
    fake = FakeHrm()
    fake.faults.append(lambda r: httpx.Response(502, json={}) if r.url.path == "/api/task/create" else None)
    with pytest.raises(AmbiguousWriteError):
        make(fake).task_create(NEW)
    assert [c for c in fake.calls if c[1] == "/api/task/create"] == [("POST", "/api/task/create")]


def test_create_timeout_after_commit_is_ambiguous_and_not_retried():
    fake = FakeHrm()
    fake.drop_after_commit.add("/api/task/create")
    with pytest.raises(AmbiguousWriteError):
        make(fake).task_create({**NEW, "tags": "m"})
    assert len(fake.tasks) == 2  # parent + 1 (đã commit, không bị tạo lần 2)


def test_429_retried_even_for_writes():
    fake = FakeHrm()
    n = {"c": 0}

    def limited(req):
        if req.url.path == "/api/task/create" and n["c"] < 1:
            n["c"] += 1
            return httpx.Response(429, headers={"retry-after": "0"}, json={})
    fake.faults.append(limited)
    t = make(fake).task_create(NEW)
    assert t["title"] == "a" and len(fake.tasks) == 2


def test_401_refreshes_once_and_retries():
    fake = FakeHrm()
    fake.valid_tokens = set()          # token hiện tại bị coi hết hạn
    c = make(fake, refresh_token="rt-u-dev", identity="dev@example.test")
    assert c.task_get_by_id("parent-507")["id"] == "parent-507"
    assert fake.refresh_calls == 1


def test_401_without_refresh_token_raises_auth_error():
    fake = FakeHrm()
    fake.valid_tokens = set()
    with pytest.raises(HrmAuthError):
        make(fake).task_get_by_id("parent-507")


def test_token_never_logged(caplog):
    fake = FakeHrm()
    fake.faults.append(lambda r: httpx.Response(500, json={}))
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(HrmApiError) as e:
            make(fake, max_retries=1).task_get_by_id("x")
    assert SECRET not in caplog.text and SECRET not in str(e.value)


def test_update_status_patch_body():
    fake = FakeHrm()
    assert isinstance(make(fake).task_update_status("parent-507", COMPLETE), str)
    assert json.loads(fake.requests[-1]["body"]) == {"statusId": COMPLETE}
    assert fake.writes[0][:2] == ("/api/task/update-status", "PATCH")
    assert make(fake).task_get_by_id("parent-507")["status"]["isComplete"] is True


def test_attachment_roundtrip():
    fake = FakeHrm()
    c = make(fake)
    a = c.attachment_create(2, "parent-507", 1, "kq.md", b"xin chao", "text/markdown")
    assert a["fileGroup"] == 1 and a["fileName"] == "kq.md"
    assert [x["id"] for x in c.attachment_get_by_entity(2, "parent-507", 1)] == [a["id"]]
    c.attachment_delete(a["id"])
    assert c.attachment_get_by_entity(2, "parent-507", 1) == []


def test_read_only_client_blocks_writes_allows_reads():
    fake = FakeHrm()
    ro = ReadOnlyClient(make(fake))
    assert ro.task_get_by_id("parent-507")["id"] == "parent-507"
    with pytest.raises(WriteBlocked):
        ro.task_create(NEW)
    with pytest.raises(WriteBlocked):
        ro.task_update_status("parent-507", COMPLETE)
    assert fake.writes == []
