"""Sinh biên bản .docx cho mỗi bước từ ``sections[{heading,text}]`` + header.

- Tiếng Việt có dấu: đặt font cho cả ascii/hAnsi/eastAsia/cs.
- Bảng nhiều trang: dòng văn bản dạng ``| a | b |`` liên tiếp thành bảng thật; hàng đầu lặp lại ở mỗi
  trang (``w:tblHeader``), mỗi hàng không bị cắt ngang trang (``w:cantSplit``).
- Tiêu đề dài / chuỗi không ngắt: ô và đoạn tự xuống dòng; ký tự điều khiển XML bị loại.
- Kết quả xác định (core properties cố định) để so hash nội dung ổn định.
"""
from __future__ import annotations

import datetime as dt
import io
import re
from dataclasses import dataclass
from typing import Any, Iterable

from docx import Document
from docx.enum.table import WD_TABLE_ALIGNMENT
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Pt

FONT = "Times New Roman"
_BAD = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f￾￿]")
_SEP = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$")
_FIXED = dt.datetime(2000, 1, 1, tzinfo=dt.timezone.utc)


@dataclass
class DocMeta:
    work_code: str
    task_code: str | None
    step_name: str
    assignee: str | None
    date: str | None
    gate_status: str


def clean(s: Any) -> str:
    return _BAD.sub("", "" if s is None else str(s))


def _font(run) -> None:
    run.font.name = FONT
    rpr = run._element.get_or_add_rPr()
    rf = rpr.find(qn("w:rFonts"))
    if rf is None:
        rf = OxmlElement("w:rFonts")
        rpr.insert(0, rf)
    for a in ("w:ascii", "w:hAnsi", "w:eastAsia", "w:cs"):
        rf.set(qn(a), FONT)


def _para(container, text: str, *, bold: bool = False, style: str | None = None):
    p = container.add_paragraph(style=style) if style else container.add_paragraph()
    r = p.add_run(clean(text))
    r.bold = bold
    _font(r)
    return p


def _cell(cell, text: str, bold: bool = False) -> None:
    cell.text = ""
    p = cell.paragraphs[0]
    r = p.add_run(clean(text))
    r.bold = bold
    r.font.size = Pt(10)
    _font(r)


def _row_flags(row, header: bool) -> None:
    trpr = row._tr.get_or_add_trPr()
    trpr.append(OxmlElement("w:cantSplit"))
    if header:
        trpr.append(OxmlElement("w:tblHeader"))


def _split_row(line: str) -> list[str]:
    return [c.strip() for c in line.strip().strip("|").split("|")]


def _table(doc, rows: list[list[str]]) -> None:
    width = max(len(r) for r in rows)
    t = doc.add_table(rows=0, cols=width)
    t.style = "Table Grid"
    t.alignment = WD_TABLE_ALIGNMENT.CENTER
    t.autofit = True
    for n, vals in enumerate(rows):
        row = t.add_row()
        _row_flags(row, header=(n == 0))
        for i in range(width):
            _cell(row.cells[i], vals[i] if i < len(vals) else "", bold=(n == 0))


def _blocks(text: str) -> Iterable[tuple[str, Any]]:
    """Tách văn bản thành ('p', dòng) và ('table', [[ô…]…])."""
    buf: list[str] = []
    lines = clean(text).replace("\r\n", "\n").replace("\r", "\n").split("\n")

    def flush():
        if not buf:
            return None
        rows = [_split_row(x) for x in buf if not _SEP.match(x)]
        buf.clear()
        return ("table", rows) if rows else None

    for ln in lines:
        if ln.lstrip().startswith("|") and ln.count("|") >= 2:
            buf.append(ln)
            continue
        t = flush()
        if t:
            yield t
        if ln.strip():
            yield ("p", ln.rstrip())
    t = flush()
    if t:
        yield t


def render_docx(meta: DocMeta, sections: list[Any]) -> bytes:
    doc = Document()
    cp = doc.core_properties
    cp.created = cp.modified = cp.last_printed = _FIXED.replace(tzinfo=None)
    cp.author = cp.last_modified_by = "taskflow-ai"
    cp.title = clean(f"{meta.work_code} {meta.task_code or ''} {meta.step_name}")[:250]
    st = doc.styles["Normal"]
    st.font.name, st.font.size = FONT, Pt(12)
    st.element.get_or_add_rPr().rFonts.set(qn("w:eastAsia"), FONT)

    title = doc.add_heading(level=1)
    r = title.add_run(clean(meta.step_name))
    _font(r)

    info = [("Mã đầu mục", meta.work_code), ("Mã việc", meta.task_code or ""), ("Tên việc", meta.step_name),
            ("Người thực hiện", meta.assignee or ""), ("Ngày", meta.date or ""),
            ("Trạng thái cổng", meta.gate_status)]
    t = doc.add_table(rows=0, cols=2)
    t.style = "Table Grid"
    for k, v in info:
        row = t.add_row()
        _row_flags(row, header=False)
        _cell(row.cells[0], k, bold=True)
        _cell(row.cells[1], v)

    for s in sections:
        heading = s["heading"] if isinstance(s, dict) else s.heading
        text = s["text"] if isinstance(s, dict) else s.text
        h = doc.add_heading(level=2)
        _font(h.add_run(clean(heading)))
        for kind, val in _blocks(text):
            if kind == "p":
                _para(doc, val)
            else:
                _table(doc, val)
                doc.add_paragraph()

    out = io.BytesIO()
    doc.save(out)
    return out.getvalue()
