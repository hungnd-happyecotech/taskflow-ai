"""Hai server MCP (plugin + repo) dùng chung auth.json: refresh token xoay vòng ⇒ chỉ MỘT tiến trình được gọi HRM,
tiến trình kia nạp cặp mới từ file (khóa fcntl.flock cạnh auth.json)."""
import fcntl
import json
import multiprocessing as mp
import os
import time

import httpx

from taskflow_ai.auth_store import AuthStore
from taskflow_ai.client import HrmClient


def _fake_hrm(state_path: str) -> httpx.MockTransport:
    """HRM giả dùng chung giữa các tiến trình: refresh token dùng một lần, ghi số lần gọi vào file."""
    def handler(req: httpx.Request) -> httpx.Response:
        assert req.url.path == "/api/auth/refresh"
        body = json.loads(req.content)
        with open(state_path + ".lk", "a+") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            st = json.loads(open(state_path).read())
            time.sleep(0.4)                                     # nới cửa sổ race
            if body["refreshToken"] not in st["valid"]:
                st["rejected"] += 1
                open(state_path, "w").write(json.dumps(st))
                return httpx.Response(401, json={"isSuccess": False, "message": "Refresh token không hợp lệ"})
            st["valid"].remove(body["refreshToken"])
            st["n"] += 1
            new_rt, new_at = f"R{st['n']}", f"A{st['n']}"
            st["valid"].append(new_rt)
            open(state_path, "w").write(json.dumps(st))
            return httpx.Response(200, json={"isSuccess": True, "data": {"token": new_at, "refreshToken": new_rt}})
    return httpx.MockTransport(handler)


def _worker(auth_path: str, state_path: str, barrier, out) -> None:
    os.environ.update({"HRM_BASE_URL": "http://hrm.test", "HRM_REFRESH_TOKEN": "R0", "HRM_IDENTITY": "eco",
                       "TASKFLOW_AI_AUTH": auth_path, "TASKFLOW_AI_DB": auth_path + ".db"})
    from taskflow_ai import server as srv
    # seed R0 + file chưa có ⇒ cả hai tiến trình khởi động cùng cặp (R0)
    planner = srv.planner_from_env(transport=_fake_hrm(state_path))
    barrier.wait(timeout=90)
    try:
        planner.client._do_refresh()
        out.put(("ok", planner.client._refresh, planner.client._token))
    except Exception as e:  # noqa: BLE001
        out.put(("err", type(e).__name__, str(e)))


def test_two_processes_refresh_once_and_share_rotated_pair(tmp_path):
    auth = str(tmp_path / "auth.json")
    state = str(tmp_path / "hrm.json")
    open(state, "w").write(json.dumps({"valid": ["R0"], "n": 0, "rejected": 0}))
    ctx = mp.get_context("spawn")
    barrier, out = ctx.Barrier(2), ctx.Queue()
    ps = [ctx.Process(target=_worker, args=(auth, state, barrier, out)) for _ in range(2)]
    for p in ps:
        p.start()
    results = [out.get(timeout=120) for _ in ps]
    for p in ps:
        p.join(30)
    st = json.loads(open(state).read())
    assert all(r[0] == "ok" for r in results), results
    assert st["n"] == 1 and st["rejected"] == 0, st                  # HRM chỉ thấy MỘT lần refresh, không bị từ chối
    assert {r[1] for r in results} == {"R1"} and {r[2] for r in results} == {"A1"}
    saved = AuthStore(auth, "http://hrm.test").load()
    assert saved["refresh"] == "R1" and saved["access"] == "A1"
    assert os.path.exists(auth + ".lock")


def test_lock_is_exclusive_and_reload_skips_refresh(tmp_path):
    store = AuthStore(str(tmp_path / "auth.json"))
    store.save(identity="eco", access="A9", refresh="R9", seed=None)
    calls = []
    transport = httpx.MockTransport(lambda r: calls.append(r) or httpx.Response(500))
    c = HrmClient("http://hrm.test", "A0", refresh_token="R0", identity="eco", transport=transport,
                  refresh_lock=store.lock, reload_tokens=lambda: (store.load() or {}).get("access") and
                  (store.load()["access"], store.load()["refresh"]))
    c._do_refresh()
    assert calls == [] and c._refresh == "R9" and c._token == "A9"


def test_lock_times_out_with_clear_error_and_releases(tmp_path):
    import pytest
    from taskflow_ai.auth_store import AuthLockTimeout
    store = AuthStore(str(tmp_path / "auth.json"), "https://hrm.test")
    with store.lock():
        t0 = time.monotonic()
        with pytest.raises(AuthLockTimeout, match="auth.json.lock"):
            with store.lock(timeout=0.3):
                pass
        assert time.monotonic() - t0 < 5
        # qua HrmClient: lỗi rõ ràng, không treo
        from taskflow_ai.client import HrmAuthError
        c = HrmClient("http://hrm.test", "A0", refresh_token="R0", identity="eco",
                      refresh_lock=lambda: store.lock(timeout=0.2))
        with pytest.raises(HrmAuthError, match="khóa refresh token"):
            c._do_refresh()
    with store.lock(timeout=0.5):          # khóa đã nhả sau khi thoát
        pass


def test_tokens_are_keyed_by_environment_and_never_cross(tmp_path, monkeypatch):
    from taskflow_ai.config import Settings
    auth = str(tmp_path / "auth.json")
    dev = AuthStore(auth, "https://dev.hrm.test/")
    prod = AuthStore(auth, "https://hrm.prod.test")
    dev.save(identity="eco", access="dev-a", refresh="dev-r", seed="s")
    assert prod.load() is None                                       # prod không thấy token dev
    prod.save(identity="eco", access="prod-a", refresh="prod-r", seed="s")
    assert dev.load()["refresh"] == "dev-r" and prod.load()["refresh"] == "prod-r"   # ghi prod không đè dev
    assert AuthStore(auth, "HTTPS://DEV.hrm.test").load()["refresh"] == "dev-r"      # chuẩn hóa base_url
    base = {"TASKFLOW_AI_AUTH": auth, "TASKFLOW_AI_DB": str(tmp_path / "s.db")}
    s_dev = Settings.from_env({**base, "HRM_BASE_URL": "https://dev.hrm.test"})
    s_prod = Settings.from_env({**base, "HRM_BASE_URL": "https://hrm.prod.test"})
    assert s_dev.refresh_token.get_secret_value() == "dev-r" and s_prod.refresh_token.get_secret_value() == "prod-r"
    with __import__("pytest").raises(ValueError):                    # môi trường lạ: không nạp gì, không mượn token môi trường khác
        Settings.from_env({**base, "HRM_BASE_URL": "https://other.test"})


def test_legacy_flat_file_without_proof_is_ignored(tmp_path):
    p = tmp_path / "auth.json"
    p.write_text(json.dumps({"identity": "eco", "access": "a", "refresh": "r", "seed": "s"}))
    assert AuthStore(str(p), "https://hrm.test").load() is None


def test_legacy_flat_file_migrates_only_when_it_belongs_to_this_env(tmp_path):
    from taskflow_ai.config import Settings
    auth = tmp_path / "auth.json"
    seed = AuthStore.seed_of("rt-seed")
    flat = {"identity": "eco", "access": "a-rot", "refresh": "r-rot", "seed": seed}
    base = {"HRM_BASE_URL": "https://hrm.test", "TASKFLOW_AI_AUTH": str(auth), "TASKFLOW_AI_DB": str(tmp_path / "s.db")}
    # 1) seed khớp refresh token env của môi trường này ⇒ migrate, giữ cặp đã xoay vòng
    auth.write_text(json.dumps(flat))
    s = Settings.from_env({**base, "HRM_REFRESH_TOKEN": "rt-seed", "HRM_IDENTITY": "eco"})
    assert s.refresh_token.get_secret_value() == "r-rot" and s.token.get_secret_value() == "a-rot"
    data = json.loads(auth.read_text())
    assert list(data) == ["envs"] and data["envs"]["https://hrm.test"]["refresh"] == "r-rot"
    # 2) file phẳng của token KHÁC (seed lệch) ⇒ bỏ qua, không đụng file
    auth.write_text(json.dumps(flat))
    s2 = Settings.from_env({**base, "HRM_REFRESH_TOKEN": "rt-other", "HRM_IDENTITY": "eco"})
    assert s2.refresh_token.get_secret_value() == "rt-other"
    assert json.loads(auth.read_text()) == flat
    # 3) file phẳng có base_url của môi trường khác ⇒ bỏ qua; cùng base_url ⇒ migrate
    auth.write_text(json.dumps({**flat, "base_url": "https://prod.test"}))
    assert AuthStore(str(auth), "https://hrm.test").migrate_legacy(seed) is False
    auth.write_text(json.dumps({**flat, "base_url": "https://HRM.test/"}))
    assert AuthStore(str(auth), "https://hrm.test").migrate_legacy(None) is True
    assert AuthStore(str(auth), "https://hrm.test").load()["refresh"] == "r-rot"
    assert AuthStore(str(auth), "https://prod.test").load() is None
