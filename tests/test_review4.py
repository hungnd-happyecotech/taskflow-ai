"""Vòng 4 (Codex, phạm vi hẹp): GET sai cấu trúc, hash fake ↔ hrm, redact (ranh giới, hiệu năng)."""
import time

import pytest

from taskflow_ai.client import HrmApiError
from taskflow_ai.safety import redact
from tests.fake_hrm import FakeHrm, payload_hash
from tests.test_planner import client_for


# ---- 2a.3: GET theo id trả null / không phải object không được gây AttributeError ----
@pytest.mark.parametrize("bad", [None, [], "x", 5])
def test_task_get_by_id_rejects_non_object(monkeypatch, bad):
    c = client_for(FakeHrm(), "u-dev")
    monkeypatch.setattr(c, "_request", lambda *a, **k: bad)
    with pytest.raises(HrmApiError):
        c.task_get_by_id("task-1")


# ---- 2b.4: fake băm giống hrm (SortOrder, TaskPositions, checklist đã trim) ----
BASE = {"title": "t", "projectId": "p", "statusId": "s", "sortOrder": 1,
        "taskPositions": [{"positionId": "a"}, {"positionId": "b"}], "checklists": [{"title": "x"}]}


def test_fake_hash_includes_sort_order_and_positions_and_trims_checklist():
    assert payload_hash(BASE) != payload_hash({**BASE, "sortOrder": 2})
    assert payload_hash(BASE) != payload_hash({**BASE, "taskPositions": [{"positionId": "a"}]})
    assert payload_hash(BASE) == payload_hash({**BASE, "taskPositions": [{"positionId": "b"}, {"positionId": "a"}]})
    assert payload_hash(BASE) == payload_hash({**BASE, "checklists": [{"title": "  x "}]})


# ---- 4.x redact ----
def test_unquoted_value_followed_by_backslash_is_fully_redacted():
    assert "SUFFIX" not in redact(r"id_token=DEMO\SUFFIX")


def test_url_userinfo_does_not_swallow_query_or_host():
    out = redact("https://u1:ZZpw@host.example:8443/p?next=a@b&x=1")
    assert "ZZpw" not in out and "host.example:8443" in out and "next=a@b" in out


def test_redact_is_roughly_linear_on_long_backslash_runs():
    s = "\\" * 8192
    t0 = time.perf_counter()
    redact(s)
    assert time.perf_counter() - t0 < 0.01          # trước: ~28 ms (gần bậc hai)
