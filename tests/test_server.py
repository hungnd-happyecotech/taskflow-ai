import asyncio
import json
import subprocess
import sys

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

from taskflow_ai import server as srv
from tests.fake_hrm import COMPLETE, FakeHrm, preview_fixture
from tests.test_planner import WORK, client_for, planner_for

TOOLS = {"plan_preview", "plan_start", "plan_status", "plan_submit_content", "plan_resume", "plan_approve_gate"}


def call(server, name, args, expect_error=False):
    async def go():
        async with Client(server) as c:
            if expect_error:
                with pytest.raises(ToolError) as e:
                    await c.call_tool(name, args)
                return str(e.value)
            r = await c.call_tool(name, args)
            return r.structured_content
    return asyncio.run(go())


@pytest.fixture
def fake():
    return FakeHrm(preview_fixture())


def make_server(fake, tmp_path, user="u-dev"):
    p = planner_for(fake, str(tmp_path / "s.db"), user)
    return srv.create_server(lambda: p)


def test_lists_exactly_the_business_tools_with_clear_descriptions(fake, tmp_path):
    async def go():
        async with Client(make_server(fake, tmp_path)) as c:
            return await c.list_tools()
    tools = {t.name: t for t in asyncio.run(go())}
    assert set(tools) == TOOLS
    for t in tools.values():
        assert len(t.description) > 60, t.name
        assert t.input_schema.get("required"), t.name
    assert "xác nhận" in tools["plan_approve_gate"].description.lower()
    assert tools["plan_preview"].annotations.read_only_hint is True
    assert tools["plan_status"].annotations.read_only_hint is True


def test_schema_is_strict(fake, tmp_path):
    s = make_server(fake, tmp_path)
    assert call(s, "plan_preview", {"work_code": "bad code!", "template_id": "t", "apply_date": "2026-12-01"}, True)
    assert call(s, "plan_preview", {"work_code": WORK, "template_id": "t", "apply_date": "01/12/2026"}, True)
    assert call(s, "plan_submit_content", {"run_id": "r", "step_id": "s", "revision": 0, "sections": []}, True)
    assert call(s, "plan_approve_gate", {"run_id": "r", "gate_no": 0, "user_confirmation": "x" * 20}, True)


def test_full_flow_over_mcp(fake, tmp_path):
    s = make_server(fake, tmp_path)
    plan = call(s, "plan_preview", {"work_code": WORK, "template_id": "tpl-1", "apply_date": "2026-12-01"})
    assert plan["gates"] == {"1": "d1g", "2": "d4g"} and not [i for i in plan["issues"] if i["level"] == "error"]
    dry = call(s, "plan_start", {"plan_id": plan["plan_id"], "plan_hash": plan["plan_hash"],
                                 "request_id": "request-0001", "dry_run": True})
    assert dry["dry_run"] and fake.writes == []
    run = call(s, "plan_start", {"plan_id": plan["plan_id"], "plan_hash": plan["plan_hash"],
                                 "request_id": "request-0001"})
    assert run["state"] == "WAIT_GATE_1"
    st = call(s, "plan_status", {"run_id": run["run_id"]})
    assert st["state"] == "WAIT_GATE_1"
    out = call(s, "plan_submit_content", {"run_id": run["run_id"], "step_id": "d1a", "revision": 0,
                                          "sections": [{"heading": "Đặc tả", "text": "..."}]})
    assert out["pending_content"]
    assert call(s, "plan_resume", {"run_id": run["run_id"]})["state"] == "WAIT_GATE_1"


def test_approve_gate_tool_needs_explicit_confirmation_and_right_person(fake, tmp_path):
    s_dev = make_server(fake, tmp_path)
    plan = call(s_dev, "plan_preview", {"work_code": WORK, "template_id": "tpl-1", "apply_date": "2026-12-01"})
    run = call(s_dev, "plan_start", {"plan_id": plan["plan_id"], "plan_hash": plan["plan_hash"],
                                     "request_id": "request-0001"})
    args = {"run_id": run["run_id"], "gate_no": 1,
            "user_confirmation": "Tôi duyệt Cổng 1 của DA001-507, đồng ý chuyển tiếp"}
    msg = call(s_dev, "plan_approve_gate", args, True)       # u-dev không phải người duyệt
    assert "u-lead" in msg
    s_lead = make_server(fake, tmp_path, "u-lead")
    assert call(s_lead, "plan_approve_gate", {**args, "user_confirmation": "duyệt đi nhé anh"}, True)
    assert fake.write_count("/api/task/update-status") == 0
    out = call(s_lead, "plan_approve_gate", args)
    assert out["state"] == "WAIT_EXTERNAL"


def test_planner_error_becomes_tool_error(fake, tmp_path):
    s = make_server(fake, tmp_path)
    assert "run" in call(s, "plan_status", {"run_id": "run_missing"}, True).lower()


def test_help_exits_0_without_env():
    r = subprocess.run([sys.executable, "-m", "taskflow_ai.server", "--help"], capture_output=True, text=True,
                       env={"PATH": "/usr/bin"}, timeout=60)
    assert r.returncode == 0 and "--http" in r.stdout


def test_parse_args_defaults_to_stdio():
    a = srv.parse_args([])
    assert a.http is False
    b = srv.parse_args(["--http", "--port", "9100"])
    assert b.http and b.port == 9100 and b.host == "127.0.0.1"


def test_planner_built_lazily_from_env(monkeypatch, tmp_path):
    monkeypatch.setenv("HRM_BASE_URL", "https://hrm.test")
    monkeypatch.setenv("HRM_TOKEN", "tok-u-dev")
    monkeypatch.setenv("TASKFLOW_AI_DB", str(tmp_path / "x.db"))
    monkeypatch.setenv("HRM_COMPLETE_STATUS_ID", COMPLETE)
    p = srv.planner_from_env()
    assert p.complete_status_id == COMPLETE
    monkeypatch.delenv("HRM_TOKEN")
    with pytest.raises(ValueError, match="HRM_TOKEN"):
        srv.planner_from_env()
