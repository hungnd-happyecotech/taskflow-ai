"""File định nghĩa quy trình (JSON, chỉ stdlib) → danh sách bước của kế hoạch.

Skill khai báo quy trình bằng file có version; MCP chỉ thực thi BẢN CHỤP cố định của nó. Vai trò (task|gate|approval)
khai báo tường minh; việc suy vai trò từ tên chỉ tồn tại ở ``from_template`` (xuất định nghĩa từ mẫu HRM, kèm cảnh báo).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from .models import APPROVAL_RE, GATE_RE, Issue, PlanStep

SCHEMA_VERSION = 1
RUNNER = "runner"
ROLES = ("task", "gate", "approval")
DEFAULT_TITLE_FORMAT = "{name} - {work_code} - {root_title}"
_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$")
_TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d(?::[0-5]\d)?$")
_FORMAT_FIELDS = {"name", "work_code", "root_title"}


class DefinitionError(Exception):
    pass


def canonical(defn: dict) -> str:
    return json.dumps(defn, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def sha256_of(defn: dict) -> str:
    return hashlib.sha256(canonical(defn).encode()).hexdigest()


BUNDLED_DIR = Path(__file__).resolve().parent.parent / "workflows"
_WF_NAME = re.compile(r"^[A-Za-z0-9_-][A-Za-z0-9._-]{0,63}$")


def resolve(ref: str) -> Path:
    """Đường dẫn file (có '/' hoặc file tồn tại) giữ nguyên; tên trơn ('feature' hay 'feature.json') được tìm lần lượt
    trong các thư mục ``TASKFLOW_AI_WORKFLOWS`` (phân tách bằng os.pathsep) rồi thư mục quy trình đi kèm gói."""
    p = Path(ref).expanduser()
    if "/" in ref or "\\" in ref or p.is_file():
        return p
    name = ref.removesuffix(".json")
    if not _WF_NAME.match(name) or ".." in name:
        raise DefinitionError(f"Tên quy trình không hợp lệ: {ref!r}")
    dirs = [Path(d).expanduser() for d in os.environ.get("TASKFLOW_AI_WORKFLOWS", "").split(os.pathsep) if d]
    for d in dirs + [BUNDLED_DIR]:
        if (d / f"{name}.json").is_file():
            return d / f"{name}.json"
    raise DefinitionError(f"Không tìm thấy quy trình '{name}' trong: " + ", ".join(map(str, dirs + [BUNDLED_DIR])))


def load_file(path: str) -> dict:
    p = resolve(path)
    try:
        raw = p.read_text(encoding="utf-8")
    except OSError as e:
        raise DefinitionError(f"Không đọc được file định nghĩa {path}: {e.strerror or e}") from None
    try:
        d = json.loads(raw)
    except ValueError as e:
        raise DefinitionError(f"File định nghĩa {path} không phải JSON hợp lệ: {e}") from None
    if not isinstance(d, dict):
        raise DefinitionError(f"File định nghĩa {path}: gốc phải là object JSON")
    return d


def render_title(fmt: str, name: str, work_code: str, root_title: str | None) -> str:
    """Tiêu đề việc gốc. Phần trống (vd. đầu mục không có tên) bị bỏ cùng dấu nối thừa."""
    vals = {"name": name or "", "work_code": work_code or "", "root_title": root_title or ""}
    out = fmt.format(**vals)
    if not all(vals.values()):
        out = re.sub(r"(?:\s+-\s+){2,}", " - ", out)
        out = re.sub(r"^(?:\s*-\s+)+|(?:\s+-\s*)+$", "", out)
    return out.strip()


# ------------------------------------------------------------------ kiểm tra
def _err(code: str, msg: str) -> Issue:
    return Issue(level="error", code=code, message=msg)


def _check_when(where: str, v: Any, out: list[Issue]) -> None:
    if v is None:
        return
    if not isinstance(v, dict):
        out.append(_err("BAD_TIME", f"{where}: phải là object {{day, time}}"))
        return
    day, tm = v.get("day", 0), v.get("time", "00:00")
    if isinstance(day, bool) or not isinstance(day, int):
        out.append(_err("BAD_DAY", f"{where}: day phải là số nguyên (ngày lệch so với ngày áp dụng)"))
    if not isinstance(tm, str) or not _TIME_RE.match(tm):
        out.append(_err("BAD_TIME", f"{where}: time phải dạng HH:MM"))


def _is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def validate(defn: dict) -> list[Issue]:
    """Mọi lỗi cấu trúc ⇒ issue level error (không raise): plan_preview báo, plan_start từ chối."""
    out: list[Issue] = []
    if defn.get("schema") != SCHEMA_VERSION:
        out.append(_err("DEF_SCHEMA", f"schema phải là {SCHEMA_VERSION}"))
    for f in ("name", "version"):
        if not isinstance(defn.get(f), str) or not defn[f].strip():
            out.append(_err("DEF_SCHEMA", f"thiếu '{f}' (chuỗi không rỗng)"))
    fmt = defn.get("title_format", DEFAULT_TITLE_FORMAT)
    try:
        if not isinstance(fmt, str):
            raise ValueError
        from string import Formatter
        names = {f for _, f, _, _ in Formatter().parse(fmt) if f is not None}
        if not names <= _FORMAT_FIELDS:
            raise ValueError
        fmt.format(name="a", work_code="b", root_title="c")
    except (ValueError, KeyError, IndexError):
        out.append(_err("DEF_SCHEMA", "title_format chỉ được dùng {name}, {work_code}, {root_title}"))
    steps = defn.get("steps")
    if not isinstance(steps, list):
        out.append(_err("DEF_SCHEMA", "'steps' phải là danh sách"))
        return out
    if not steps:
        out.append(_err("EMPTY_PLAN", "Định nghĩa không có bước nào"))
        return out
    seen: set[str] = set()
    gates: dict[int, str] = {}

    def walk(s: Any, depth: int, where: str) -> None:
        if not isinstance(s, dict):
            out.append(_err("BAD_STEP", f"{where}: bước phải là object"))
            return
        key = s.get("key")
        label = key if isinstance(key, str) else where
        if not isinstance(key, str) or not _KEY_RE.match(key):
            out.append(_err("BAD_KEY", f"{where}: key phải khớp {_KEY_RE.pattern} (ổn định, ≤64 ký tự)"))
        elif key in seen:
            out.append(_err("DUP_STEP", f"Trùng key {key}"))
        else:
            seen.add(key)
        if not isinstance(s.get("name"), str):
            out.append(_err("BAD_NAME", f"{label}: thiếu name (chuỗi)"))
        elif not s["name"].strip():          # HRM tự từ chối tiêu đề rỗng khi tạo; ở đây chỉ cảnh báo sớm
            out.append(Issue(level="warning", code="EMPTY_NAME", message=f"{label}: name rỗng; HRM sẽ từ chối khi tạo"))
        role = s.get("role", "task")
        if role not in ROLES:
            out.append(_err("BAD_ROLE", f"{label}: role phải là {'|'.join(ROLES)}"))
        a = s.get("assignee")
        if "assignee" in s and a is None:                 # null tường minh = chưa giao ⇒ chủ token (flatten)
            out.append(Issue(level="warning", code="ASSIGNEE_DEFAULTED",
                             message=f"{label}: assignee null, mặc định giao cho chủ token ('runner')"))
        elif not isinstance(a, str) or not a.strip():
            out.append(_err("BAD_ASSIGNEE", f"{label}: assignee phải là 'runner' hoặc GUID người nhận"))
        if role == "gate":
            n = s.get("gate_no")
            if not _is_int(n) or n < 1:
                out.append(_err("GATE_NO", f"{label}: việc role gate cần gate_no nguyên ≥ 1"))
            elif n in gates:
                out.append(_err("DUP_GATE", f"Trùng cổng {n} ({gates[n]} và {label})"))
            else:
                gates[n] = label
        elif "gate_no" in s:
            out.append(_err("GATE_NO", f"{label}: gate_no chỉ dùng với role gate"))
        if role == "approval" and depth > 0:
            out.append(_err("APPROVAL_NESTED", f"{label}: việc approval chỉ được ở cấp gốc"))
        for f in ("start", "due"):
            _check_when(f"{label}.{f}", s.get(f), out)
        for f in ("priority", "task_type", "radius", "sort_order"):
            if s.get(f) is not None and not _is_int(s[f]):
                out.append(_err("BAD_FIELD", f"{label}: {f} phải là số nguyên"))
        eh = s.get("estimated_hours")
        if eh is not None and (isinstance(eh, bool) or not isinstance(eh, (int, float))):
            out.append(_err("BAD_FIELD", f"{label}: estimated_hours phải là số"))
        for f in ("position_ids", "follower_ids", "checklist_titles"):
            v = s.get(f)
            if v is not None and not (isinstance(v, list) and all(isinstance(x, str) for x in v)):
                out.append(_err("BAD_FIELD", f"{label}: {f} phải là danh sách chuỗi"))
        for f in ("description", "tags", "status_id", "reporter"):
            if s.get(f) is not None and not isinstance(s[f], str):
                out.append(_err("BAD_FIELD", f"{label}: {f} phải là chuỗi"))
        kids = s.get("children")
        if kids is not None:
            if not isinstance(kids, list):
                out.append(_err("BAD_STEP", f"{label}: children phải là danh sách"))
            else:
                for i, c in enumerate(kids):
                    walk(c, depth + 1, f"{label}.children[{i}]")

    for i, s in enumerate(steps):
        walk(s, 0, f"steps[{i}]")
    if not gates:
        out.append(_err("NO_GATE", "Định nghĩa không có việc role gate; không thể chạy an toàn"))
    elif sorted(gates) != list(range(1, len(gates) + 1)):
        out.append(_err("GATE_SEQUENCE", "Số cổng phải liên tục từ 1"))
    return out


# ------------------------------------------------------------------ định nghĩa → bước
def _when(v: dict | None, apply_date: date) -> str | None:
    if not v:
        return None
    d = apply_date + timedelta(days=int(v.get("day", 0)))
    t = v.get("time", "00:00")
    return f"{d.isoformat()}T{t}" + (":00" if len(t) == 5 else "")


def flatten(defn: dict, apply_date: str, runner: str) -> list[PlanStep]:
    """Định nghĩa đã qua ``validate`` ⇒ PlanStep theo thứ tự cha trước con (DFS); ngày giờ = apply_date + day + time."""
    base = date.fromisoformat(apply_date)
    steps: list[PlanStep] = []

    def who(v: str | None) -> str | None:
        return runner if v == RUNNER else v

    def walk(s: dict, root_index: int, parent: str | None, order: int) -> None:
        role = s.get("role", "task")
        steps.append(PlanStep(
            step_id=s["key"], parent_step_id=parent, root_index=root_index, name=s["name"],
            assignee_id=who(s.get("assignee") or RUNNER), reporter_id=who(s.get("reporter")),
            start=_when(s.get("start"), base), due=_when(s.get("due"), base),
            sort_order=s["sort_order"] if s.get("sort_order") is not None else order,
            is_gate=role == "gate", gate_no=s.get("gate_no") if role == "gate" else None,
            is_approval=role == "approval", priority=s.get("priority"), tags=s.get("tags") or "",
            status_id=s.get("status_id"), description=s.get("description"), task_type=s.get("task_type"),
            estimated_hours=s.get("estimated_hours"), radius=s.get("radius"),
            position_ids=list(s.get("position_ids") or []), follower_ids=list(s.get("follower_ids") or []),
            checklist_titles=list(s.get("checklist_titles") or [])))
        for i, c in enumerate(s.get("children") or [], 1):
            walk(c, root_index, s["key"], i)

    for n, root in enumerate(defn["steps"]):
        walk(root, n, None, n + 1)
    return steps


# ------------------------------------------------------------------ mẫu HRM → định nghĩa (chỉ để xuất/chuyển đường cũ)
def _split_when(raw: Any, ref: date, label: str, warn: list[str]) -> dict | None:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(str(raw).replace("Z", ""))
    except ValueError:
        warn.append(f"{label}: ngày giờ '{raw}' không đọc được, bỏ qua")
        return None
    t = dt.strftime("%H:%M:%S") if dt.second else dt.strftime("%H:%M")
    return {"day": (dt.date() - ref).days, "time": t}


def _intish(v: Any) -> Any:
    """HRM có thể trả 0.0 cho trường nguyên (radius…): đưa về int để định nghĩa hợp lệ."""
    return int(v) if isinstance(v, float) and v.is_integer() else v


def from_template(items: list[dict], tpl: dict, tpl_version: Any, apply_date: str, version: str) \
        -> tuple[dict, list[Issue], list[str]]:
    """Chuyển preview + mẫu HRM thành định nghĩa. Vai trò gate/approval SUY TỪ TÊN (GATE_RE/APPROVAL_RE) — chỉ làm gợi ý
    kèm cảnh báo để người dùng soát. Trả (định nghĩa, issue cho đường template_id, cảnh báo dạng chuỗi)."""
    ref = date.fromisoformat(apply_date)
    issues: list[Issue] = []
    warn: list[str] = []
    order = {i["tempId"]: n for n, i in enumerate(items)}
    kids: dict[str | None, list[dict]] = {}
    for it in items:
        kids.setdefault(it.get("parentTempId"), []).append(it)
    for k in kids.values():
        k.sort(key=lambda i: (i.get("sortOrder") or 0, order[i["tempId"]]))
    detail_of = {i["tempId"]: i.get("templateDetailId") or i["tempId"] for i in items}
    defaulted: list[str] = []

    def conv(it: dict, root: bool) -> dict:
        key, title = detail_of[it["tempId"]], it.get("title") or ""
        m = GATE_RE.search(title)
        role = "gate" if m else ("approval" if root and APPROVAL_RE.search(title) else "task")
        s: dict[str, Any] = {"key": key, "name": title, "role": role}
        if m:
            s["gate_no"] = int(m.group(1))
        if role != "task":
            warn.append(f"{key} '{title}': vai trò suy từ tên → {role}" + (f" {s['gate_no']}" if m else "")
                        + "; hãy soát lại")
        if it.get("assigneeId"):
            s["assignee"] = it["assigneeId"]
            if not it.get("assigneeName"):
                issues.append(_err("ASSIGNEE_INVALID", f"Người nhận {it['assigneeId']} của '{title}' không còn hợp lệ trên HRM"))
                warn.append(f"ASSIGNEE_INVALID {key}: người nhận {it['assigneeId']} không resolve được trên HRM")
        else:
            s["assignee"] = RUNNER
            defaulted.append(title)
        if it.get("reporterId"):
            s["reporter"] = it["reporterId"]
        for f, src in (("description", "description"), ("priority", "priority"), ("task_type", "taskType"),
                       ("estimated_hours", "estimatedHours"), ("radius", "radius"), ("status_id", "statusId")):
            if it.get(src) is not None:
                s[f] = str(it[src]) if f == "status_id" else _intish(it[src]) if f != "estimated_hours" else it[src]
        if it.get("sortOrder") is not None:
            s["sort_order"] = _intish(it["sortOrder"])
        if it.get("tags"):
            s["tags"] = it["tags"]
        for f, src in (("position_ids", "positionIds"), ("follower_ids", "followerIds"),
                       ("checklist_titles", "checklistTitles")):
            if it.get(src):
                s[f] = [str(x) for x in it[src]]
        for f, src in (("start", "startDate"), ("due", "dueDate")):
            w = _split_when(it.get(src), ref, f"{key}.{f}", warn)
            if w:
                s[f] = w
        ch = [conv(c, False) for c in kids.get(it["tempId"], [])]
        if ch:
            s["children"] = ch
        return s

    roots = [conv(r, True) for r in kids.get(None, [])]
    if any(i.get("parentTempId") and i["parentTempId"] not in order for i in items):
        issues.append(_err("ORPHAN", "Có việc con thiếu cha trong preview"))
    if defaulted:
        issues.append(Issue(level="warning", code="ASSIGNEE_DEFAULTED",
                            message=f"{len(defaulted)} việc chưa có người nhận trong mẫu, mặc định giao cho chủ token "
                                    f"(assignee 'runner'): " + "; ".join(defaulted)))
        warn.append(f"ASSIGNEE_DEFAULTED: {len(defaulted)} việc không có người nhận trong mẫu → 'runner'")
    name = str((tpl or {}).get("name") or (tpl or {}).get("id") or "template")
    return ({"schema": SCHEMA_VERSION, "name": name, "version": version, "title_format": DEFAULT_TITLE_FORMAT,
             "steps": roots}, issues, warn)
