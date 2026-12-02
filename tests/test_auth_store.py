"""Refresh token HRM xoay vòng mỗi lần dùng ⇒ cặp token mới phải được ghi bền (0600) để lần khởi động sau không mất."""
import json
import os
import stat

from taskflow_ai.auth_store import AuthStore
from taskflow_ai.client import HrmClient
from taskflow_ai.config import Settings
from tests.fake_hrm import FakeHrm, preview_fixture


def env(tmp_path, **kw):
    return {"HRM_BASE_URL": "https://hrm.test", "TASKFLOW_AI_AUTH": str(tmp_path / "auth.json"),
            "TASKFLOW_AI_DB": str(tmp_path / "s.db"), **kw}


def test_store_writes_private_file_atomically_and_roundtrips(tmp_path):
    st = AuthStore(str(tmp_path / "d" / "auth.json"))
    assert st.load() is None
    st.save(identity="ecotech", access="a1", refresh="r1", seed="s1")
    assert stat.S_IMODE(os.stat(st.path).st_mode) == 0o600
    assert st.load() == {"identity": "ecotech", "access": "a1", "refresh": "r1", "seed": "s1"}
    st.save(identity="ecotech", access="a2", refresh="r2", seed="s1")
    assert st.load()["refresh"] == "r2" and not list(st.path.parent.glob("*.tmp"))


def test_store_ignores_corrupt_file(tmp_path):
    p = tmp_path / "auth.json"
    p.write_text("{không phải json")
    assert AuthStore(str(p)).load() is None


def test_client_reports_rotated_tokens_after_refresh():
    fake = FakeHrm(preview_fixture())
    fake.valid_tokens = set()
    got = []
    c = HrmClient("https://hrm.test", "", refresh_token="rt-u-dev", identity="ecotech", transport=fake.transport,
                  sleep=lambda s: None, on_tokens=lambda a, r: got.append((a, r)))
    assert c.task_get_by_id(fake.parent_id)["id"] == fake.parent_id          # token rỗng ⇒ 401 ⇒ refresh ⇒ phát lại
    assert got == [("tok-u-dev", "rt-u-dev")]


def test_client_without_access_token_refreshes_first_and_never_sends_empty_bearer():
    fake = FakeHrm(preview_fixture())
    fake.valid_tokens = set()
    c = HrmClient("https://hrm.test", "", refresh_token="rt-u-dev", identity="ecotech", transport=fake.transport,
                  sleep=lambda s: None)
    c.task_get_by_id(fake.parent_id)
    assert fake.refresh_calls == 1
    assert all(r["headers"].get("authorization", "Bearer x").strip() != "Bearer" for r in fake.requests)


def test_settings_start_with_only_refresh_token_and_identity(tmp_path):
    s = Settings.from_env(env(tmp_path, HRM_REFRESH_TOKEN="rt-1", HRM_IDENTITY="ecotech"))
    assert s.token.get_secret_value() == "" and s.refresh_token.get_secret_value() == "rt-1"


def test_settings_requires_some_credential(tmp_path):
    import pytest
    with pytest.raises(ValueError, match="HRM_TOKEN"):
        Settings.from_env(env(tmp_path))


def test_saved_rotated_pair_wins_over_the_same_env_seed_but_new_env_seed_wins_over_saved(tmp_path):
    e = env(tmp_path, HRM_REFRESH_TOKEN="rt-seed", HRM_IDENTITY="ecotech")
    seed = Settings.from_env(e).seed
    AuthStore(e["TASKFLOW_AI_AUTH"], e["HRM_BASE_URL"]).save(identity="ecotech", access="acc-new", refresh="rt-rotated", seed=seed)
    s = Settings.from_env(e)                                                  # cùng seed ⇒ dùng cặp đã xoay vòng
    assert s.refresh_token.get_secret_value() == "rt-rotated" and s.token.get_secret_value() == "acc-new"
    s2 = Settings.from_env({**e, "HRM_REFRESH_TOKEN": "rt-brand-new"})        # người dùng cấp token mới ⇒ bỏ bản cũ
    assert s2.refresh_token.get_secret_value() == "rt-brand-new" and s2.token.get_secret_value() == ""


def test_file_only_mode_and_explicit_access_token_mode(tmp_path):
    e = env(tmp_path)
    AuthStore(e["TASKFLOW_AI_AUTH"], e["HRM_BASE_URL"]).save(identity="ecotech", access="a", refresh="r", seed="x")
    s = Settings.from_env(e)                                                  # không env nào ⇒ dùng file
    assert s.refresh_token.get_secret_value() == "r" and s.identity == "ecotech"
    s2 = Settings.from_env({**e, "HRM_TOKEN": "explicit"})                    # cấp access token tường minh ⇒ không dùng file
    assert s2.token.get_secret_value() == "explicit" and s2.refresh_token is None


def test_planner_from_env_persists_rotated_pair(tmp_path, monkeypatch):
    from taskflow_ai import server as srv
    fake = FakeHrm(preview_fixture())
    fake.valid_tokens = set()
    e = env(tmp_path, HRM_REFRESH_TOKEN="rt-u-dev", HRM_IDENTITY="ecotech", HRM_COMPLETE_STATUS_ID="st-done")
    for k, v in e.items():
        monkeypatch.setenv(k, v)
    p = srv.planner_from_env(transport=fake.transport)
    p.client.task_get_by_id(fake.parent_id)
    saved = json.loads(open(e["TASKFLOW_AI_AUTH"]).read())["envs"]["https://hrm.test"]
    assert saved["refresh"] == "rt-u-dev" and saved["access"] == "tok-u-dev" and saved["identity"] == "ecotech"
    assert stat.S_IMODE(os.stat(e["TASKFLOW_AI_AUTH"]).st_mode) == 0o600
