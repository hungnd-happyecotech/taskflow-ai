"""DOCX: biên bản mỗi bước (python-docx), tiếng Việt có dấu, bảng nhiều trang, tiêu đề dài."""
import io

from docx import Document
from docx.oxml.ns import qn

from taskflow_ai.docx import DocMeta, render_docx

META = DocMeta(work_code="DA001-507", task_code="DA001-512", step_name="Đặc tả yêu cầu & thiết kế",
               assignee="u-dev", date="2026-12-05", gate_status="Cổng 1: đã duyệt; Cổng 2: chờ duyệt")


def reopen(data: bytes) -> Document:
    return Document(io.BytesIO(data))


def all_text(doc: Document) -> str:
    parts = [p.text for p in doc.paragraphs]
    for t in doc.tables:
        for row in t.rows:
            parts += [c.text for c in row.cells]
    return "\n".join(parts)


def test_vietnamese_content_and_header_roundtrip():
    data = render_docx(META, [{"heading": "Mục tiêu", "text": "Triển khai đăng nhập một lần (SSO)\nƯu tiên: Cao"},
                              {"heading": "Phạm vi", "text": "Người dùng nội bộ — Đà Nẵng, Hà Nội"}])
    doc = reopen(data)
    txt = all_text(doc)
    for want in ("DA001-507", "DA001-512", "Đặc tả yêu cầu & thiết kế", "u-dev", "2026-12-05",
                 "Cổng 1: đã duyệt; Cổng 2: chờ duyệt", "Mục tiêu", "Triển khai đăng nhập một lần (SSO)",
                 "Ưu tiên: Cao", "Người dùng nội bộ — Đà Nẵng, Hà Nội"):
        assert want in txt, want
    heads = [p.text for p in doc.paragraphs if p.style.name.startswith("Heading")]
    assert "Mục tiêu" in heads and "Phạm vi" in heads


def test_very_long_title_and_unbreakable_words_do_not_fail():
    meta = DocMeta(**{**META.__dict__, "step_name": "Rất dài " * 80 + "X" * 400})
    data = render_docx(meta, [{"heading": "T" * 200, "text": "Y" * 5000}])
    assert meta.step_name in all_text(reopen(data))


def test_pipe_table_spans_pages_with_repeating_header_and_unsplittable_rows():
    rows = "\n".join(f"| TC{i:03d} | Kiểm tra chức năng số {i} | Đạt |" for i in range(1, 201))
    md = "| Mã | Mô tả | Kết quả |\n|---|---|---|\n" + rows
    doc = reopen(render_docx(META, [{"heading": "Ca kiểm thử", "text": "Bảng dưới đây:\n" + md + "\nHết."}]))
    big = max(doc.tables, key=lambda t: len(t.rows))
    assert len(big.rows) == 201                                   # 1 tiêu đề + 200 dòng
    assert big.rows[0].cells[0].text == "Mã" and big.rows[200].cells[1].text == "Kiểm tra chức năng số 200"
    hdr = big.rows[0]._tr.trPr.find(qn("w:tblHeader"))
    assert hdr is not None                                        # lặp hàng tiêu đề khi sang trang
    assert all(r._tr.trPr.find(qn("w:cantSplit")) is not None for r in big.rows)
    assert "Hết." in all_text(doc) and "Bảng dưới đây:" in all_text(doc)


def test_control_chars_are_stripped_instead_of_crashing():
    data = render_docx(META, [{"heading": "Có\x00ký\x0btự lạ", "text": "a\x01b\x1fc\ttab"}])
    assert "Cóký" in all_text(reopen(data)) or "Có" in all_text(reopen(data))


def test_output_is_deterministic_for_same_input():
    secs = [{"heading": "A", "text": "b"}]
    a, b = reopen(render_docx(META, secs)), reopen(render_docx(META, secs))
    assert all_text(a) == all_text(b)
    assert a.core_properties.modified == b.core_properties.modified
