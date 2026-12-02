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
    saved = AuthStore(auth).load()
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
