"""Planner ưu tiên contentRevision do hrm trả (7e583b2) làm fingerprint mẫu; không có thì băm ổn định như cũ."""
from taskflow_ai.planner.service import Planner

REV = "ab" * 32


def test_fingerprint_uses_hrm_content_revision():
    a = {"id": "t1", "canManage": True, "contentRevision": REV.upper()}
    b = {"id": "t1", "canManage": False, "contentRevision": REV}
    assert Planner._fingerprint(a) == Planner._fingerprint(b) == REV


def test_fingerprint_changes_when_revision_changes():
    assert Planner._fingerprint({"contentRevision": REV}) != Planner._fingerprint({"contentRevision": "cd" * 32})


def test_fingerprint_fallback_without_revision():
    fp = Planner._fingerprint({"id": "t1", "name": "x"})
    assert len(fp) == 64 and fp != REV
    assert fp == Planner._fingerprint({"id": "t1", "name": "x"})
