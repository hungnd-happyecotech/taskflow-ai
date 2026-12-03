"""FastMCP server: tool nghiệp vụ cho AI Task Planner (stdio mặc định, --http streamable).

Cấu hình qua env: HRM_BASE_URL, HRM_TOKEN (bắt buộc, chỉ cần khi gọi tool đầu tiên);
HRM_REFRESH_TOKEN, HRM_IDENTITY (cần cho refresh), HRM_COMPLETE_STATUS_ID, TASKFLOW_AI_DB, HRM_TIMEOUT,
ALLOW_TEXT_CONFIRMATION (mặc định false) (tuỳ chọn). Actor lấy từ GET /api/auth/me, không cấu hình được.
"""
from __future__ import annotations

import argparse
import os
import threading
from typing import Annotated, Callable

from fastmcp import Context, FastMCP
from fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field

from .auth_store import AuthStore
from .client import HrmClient, HrmError
from .config import Settings, env_flag
from .planner import Planner, PlannerError, Store

WorkCode = Annotated[str, Field(pattern=r"^[A-Za-z0-9._-]{1,64}$", description="Mã đầu mục HRM, vd DA001-507")]
RunId = Annotated[str, Field(pattern=r"^run_[0-9a-f]{12}$", description="run_id do plan_start trả về")]
StepId = Annotated[str, Field(min_length=1, max_length=64, description="key của bước trong file định nghĩa (step_id)")]
UserConfirmation = Annotated[str | None, Field(max_length=1000, description="CHỈ dùng khi client không hỗ trợ elicitation VÀ server bật ALLOW_TEXT_CONFIRMATION: câu xác nhận NGUYÊN VĂN của người dùng, nêu rõ mã đầu mục (và phần được nêu trong mô tả tool); câu có phủ định bị từ chối")]


class Section(BaseModel):
    heading: str = Field(min_length=1, max_length=200, description="Tiêu đề mục")
    text: str = Field(max_length=20000, description="Nội dung văn bản của mục")


def planner_from_env(transport=None) -> Planner:
    s = Settings.from_env()
    store = AuthStore(s.auth_path, s.base_url)

    def persist(access: str, refresh: str | None) -> None:     # refresh token xoay vòng ⇒ ghi cặp mới (0600)
        store.save(identity=s.identity, access=access, refresh=refresh, seed=s.seed)

    def reload() -> tuple[str, str | None] | None:             # trong khóa: cặp token mới nhất do tiến trình khác ghi (cùng seed)
        data = store.load()
        if not data or data.get("seed") != s.seed:
            return None
        return data.get("access") or "", data.get("refresh")

    client = HrmClient(s.base_url, s.token.get_secret_value(), timeout=s.timeout, identity=s.identity, actor_id=s.actor_id,
                       refresh_token=s.refresh_token.get_secret_value() if s.refresh_token else None,
                       transport=transport, on_tokens=persist if s.refresh_token else None,
                       refresh_lock=store.lock if s.refresh_token else None,
                       reload_tokens=reload if s.refresh_token else None)
    return Planner(Store(s.db_path), client, complete_status_id=s.complete_status_id)


def create_server(planner_factory: Callable[[], Planner] = planner_from_env,
                  allow_text_confirmation: bool | None = None) -> FastMCP:
    """``allow_text_confirmation`` (mặc định đọc env ALLOW_TEXT_CONFIRMATION, mặc định false): cho phép
    duyệt cổng bằng câu chữ khi client không có elicitation. Mặc định TẮT (fail-closed)."""
    allow_text = env_flag(os.environ.get("ALLOW_TEXT_CONFIRMATION")) if allow_text_confirmation is None \
        else allow_text_confirmation
    mcp = FastMCP("taskflow-ai", instructions=(
        "AI Task Planner cho HRM/TaskFlow. Quy trình do FILE ĐỊNH NGHĨA (JSON có version; tên trơn như 'feature' lấy từ "
        "TASKFLOW_AI_WORKFLOWS rồi bộ đi kèm) khai báo; MCP chỉ thực thi bản chụp cố định của file. Luồng: "
        "plan_preview(definition_path='feature') → (xem issues) → plan_start "
        "(nháp, chưa ghi HRM) → soạn/sửa nội dung bằng plan_submit_content → người dùng chốt → plan_confirm tạo việc 1 + "
        "việc con rồi DỪNG ở Cổng 1 → plan_approve_gate / plan_resume. Sau plan_start không đọc lại mẫu hay file. "
        "Chỉ người duyệt thật được duyệt cổng: hỏi người dùng và gọi plan_approve_gate. Kẹt: plan_cancel (kết thúc run, "
        "không xóa gì trên HRM) hoặc plan_adopt (gắn việc đã có vào bước chưa tạo); cả hai cần người dùng xác nhận. "
        "plan_export_definition xuất mẫu HRM cũ thành file định nghĩa. Bạn (LLM) chỉ viết nội dung qua "
        "plan_submit_content; cấu trúc việc do file định nghĩa quyết định."))
    lock = threading.Lock()
    holder: dict[str, Planner] = {}

    def planner() -> Planner:
        with lock:
            if "p" not in holder:
                try:
                    holder["p"] = planner_factory()
                except ValueError as e:
                    raise ToolError(str(e)) from None
            return holder["p"]

    def run(fn):
        try:
            return fn(planner())
        except (PlannerError, HrmError) as e:
            raise ToolError(str(e)) from None

    ro = ToolAnnotations(readOnlyHint=True, idempotentHint=True, openWorldHint=True)
    rw = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=True)

    @mcp.tool(annotations=ro)
    def plan_preview(work_code: WorkCode,
                     apply_date: Annotated[str, Field(pattern=r"^\d{4}-\d{2}-\d{2}$", description="Ngày áp dụng YYYY-MM-DD (mốc tính ngày giờ từng việc)")],
                     definition_path: Annotated[str | None, Field(min_length=1, max_length=1000, description="Tên quy trình (vd 'feature': tìm trong TASKFLOW_AI_WORKFLOWS rồi bộ đi kèm) hoặc đường dẫn file định nghĩa JSON trên máy chạy server")] = None,
                     template_id: Annotated[str | None, Field(min_length=1, max_length=64, description="Đường cũ: id mẫu công việc HRM (được chuyển thành định nghĩa). ĐÚNG MỘT trong definition_path / template_id")] = None) -> dict:
        """Lập kế hoạch (KHÔNG ghi HRM) từ ĐÚNG MỘT nguồn: file định nghĩa quy trình (`definition_path`, khuyến nghị) hoặc
        mẫu HRM (`template_id`, đường cũ). Tìm task đầu mục `work_code`, tính ngày giờ = apply_date + day + time, trả
        plan_id, plan_hash, snapshot định nghĩa (+ sha256), các bước (cha/con, hạn, người nhận, vai trò), các cổng và
        danh sách `issues`. Phải không còn issue mức error mới gọi được plan_start. Cấu trúc do định nghĩa quyết định,
        không tự bịa thêm việc."""
        return run(lambda p: p.preview(work_code, template_id, apply_date, definition_path=definition_path)
                   .model_dump(mode="json"))

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True))
    def plan_export_definition(
            template_id: Annotated[str, Field(min_length=1, max_length=64, description="Id mẫu công việc HRM (chỉ đọc)")],
            out_path: Annotated[str, Field(min_length=1, max_length=1000, description="File JSON đích (ghi cục bộ, không ghi HRM)")],
            apply_date: Annotated[str | None, Field(pattern=r"^\d{4}-\d{2}-\d{2}$", description="Mốc tính số ngày lệch (mặc định hôm nay)")] = None,
            overwrite: Annotated[bool, Field(description="true = ghi đè file đã có")] = False) -> dict:
        """Xuất mẫu công việc HRM thành file định nghĩa quy trình (chỉ ĐỌC HRM). Vai trò cổng/phê duyệt được SUY từ tên
        việc chỉ ở bước này và liệt kê trong `warnings` để người dùng soát lại trước khi dùng; file kết quả dùng được ngay
        với plan_preview(definition_path)."""
        return run(lambda p: p.export_definition(template_id, out_path, apply_date, overwrite))

    @mcp.tool(annotations=rw)
    def plan_start(plan_id: Annotated[str, Field(min_length=1, max_length=64)],
                   plan_hash: Annotated[str, Field(min_length=8, max_length=128, description="plan_hash từ plan_preview")],
                   request_id: Annotated[str, Field(min_length=8, max_length=64, description="Khóa idempotency do bạn sinh; gọi lại cùng giá trị trả về run cũ")],
                   dry_run: Annotated[bool, Field(description="true = chỉ liệt kê hành động dự kiến, KHÔNG ghi HRM/SQLite")] = False,
                   draft: Annotated[bool, Field(description="true (mặc định) = chỉ mở run ở DRAFT_PLAN, KHÔNG ghi HRM: soạn/sửa kế hoạch bằng plan_submit_content, người dùng chốt thì gọi plan_confirm mới tạo việc. false = tạo việc 1 ngay (cách cũ)")] = True) -> dict:
        """Bắt đầu run cho một mã đầu mục (1 run/mã). Mặc định (draft=true) chỉ lưu kế hoạch nháp (state DRAFT_PLAN),
        CHƯA tạo việc nào trên HRM; sau khi người dùng chốt kế hoạch, gọi plan_confirm để tạo việc 1 + các việc con
        dưới task đầu mục rồi DỪNG ở Cổng 1 (WAIT_GATE_1). Idempotent theo request_id; plan_hash phải khớp bản preview.
        Nên gọi dry_run=true trước."""
        return run(lambda p: p.start(plan_id, plan_hash, request_id, dry_run, draft).model_dump(mode="json"))

    @mcp.tool(annotations=rw)
    def plan_confirm(run_id: RunId,
                     approve_gate_1: Annotated[bool, Field(description="true (mặc định) = chốt kế hoạch cũng là duyệt Cổng 1 (chỉ khi người chạy chính là người duyệt cổng 1) rồi tạo luôn bước kế; false = dừng ở Cổng 1")] = True) -> dict:
        """Người dùng ĐÃ chốt kế hoạch (DRAFT_PLAN): bây giờ mới tạo việc 1 + các việc con trên HRM (việc cha thuộc nhóm của
        task đầu mục). Mặc định chốt kế hoạch = duyệt luôn Cổng 1 khi người chạy là người duyệt cổng: hoàn thành Cổng 1, hoàn
        thành các việc đã qua và tạo bước kế (việc 'Phê duyệt' nếu có, chờ nó hoàn thành rồi mới tạo việc sau; không có thì
        tạo việc sau ngay). Cổng giao cho người khác thì dừng ở Cổng 1. Chỉ gọi khi người dùng nói rõ chốt kế hoạch; không tự gọi."""
        return run(lambda p: p.confirm_plan(run_id, approve_gate_1).model_dump(mode="json"))

    @mcp.tool(annotations=ro)
    def plan_status(run_id: RunId) -> dict:
        """Xem trạng thái bền của run (không gọi HRM): state, lý do đang chờ (cổng/người khác), từng bước với
        task_id/mã task, nội dung còn thiếu (pending_content) và lỗi gần nhất."""
        return run(lambda p: p.status(run_id).model_dump(mode="json"))

    @mcp.tool(annotations=rw)
    def plan_submit_content(run_id: RunId, step_id: StepId,
                            revision: Annotated[int, Field(ge=0, description="Phiên bản hiện tại của nháp (0 nếu chưa có); sai sẽ bị từ chối")],
                            sections: Annotated[list[Section], Field(min_length=1, max_length=50, description="Nội dung theo mục")]) -> dict:
        """Lưu nội dung (do bạn soạn) cho một bước thành nháp có version. Việc của chính chủ run được đăng lên
        'kết quả' task ngay sau Cổng 1; việc của người khác chỉ giữ nháp nội bộ tới khi Cổng 2 được duyệt.
        Việc 'Cổng' và việc 'Phê duyệt' cũng nhận nội dung và được đăng ngay (file .docx trong 'kết quả'). Cổng không soạn
        riêng thì tự tổng hợp từ nội dung các việc con cùng cha (vd Cổng 1 = kế hoạch của các việc 'plan.*')."""
        return run(lambda p: p.submit_content(run_id, step_id, revision, [s.model_dump() for s in sections]).model_dump(mode="json"))

    @mcp.tool(annotations=rw)
    def plan_resume(run_id: RunId,
                    dry_run: Annotated[bool, Field(description="true = chỉ xem bước kế tiếp, không ghi")] = False) -> dict:
        """Đọc lại HRM (trạng thái việc/cổng) và đưa run tiến tới điểm chờ kế tiếp (cổng chưa duyệt / việc của người khác
        chưa hoàn thành). An toàn khi gọi lại nhiều lần và sau khi tiến trình bị chết: không tạo việc trùng. Không bao giờ
        tự đặt trạng thái cổng. Dùng bản chụp định nghĩa đã lưu lúc plan_start; không đọc lại mẫu hay file định nghĩa."""
        return run(lambda p: p.resume(run_id, dry_run).model_dump(mode="json"))

    async def confirm(ctx: Context, question: str, user_confirmation: str | None, what: str, work_code: str,
                      hint: str) -> tuple[str, str]:
        """Xác nhận tường minh như duyệt cổng: elicitation (client hiển thị cho người dùng); không có thì chỉ khi
        ALLOW_TEXT_CONFIRMATION bật mới nhận câu chữ. Trả (câu xác nhận, kênh)."""
        try:
            res = await ctx.elicit(question, response_type=bool)
        except Exception:                                                   # client không hỗ trợ elicitation
            res = None
        if res is None:
            if not allow_text:
                raise ToolError(f"Client cần hỗ trợ elicitation (MCP) để người dùng xác nhận {what} trực tiếp; xác nhận "
                                f"bằng câu chữ đang tắt (ALLOW_TEXT_CONFIRMATION=false)")
            if not user_confirmation:
                raise ToolError(f"Client không hỗ trợ elicitation: cần tham số user_confirmation chứa câu xác nhận "
                                f"nguyên văn của người dùng, nêu rõ mã {work_code} và {hint}")
            return user_confirmation, "confirmation_text"
        if res.action != "accept" or getattr(res, "data", None) is not True:
            raise ToolError(f"Người dùng từ chối hoặc hủy {what}; không thay đổi gì")
        return f"[elicitation] Người dùng xác nhận {what} của {work_code}", "elicitation"

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=True))
    async def plan_cancel(run_id: RunId, ctx: Context, user_confirmation: UserConfirmation = None) -> dict:
        """KẾT THÚC run (state CANCELLED) khi kẹt/làm sai. KHÔNG xóa hay sửa gì trên HRM: trả `created_tasks` (các việc đã
        tạo) để người dùng xử lý tay; mã đầu mục được dùng lại cho run mới. Cần người dùng xác nhận tường minh (elicitation;
        dự phòng bằng câu chữ có mã đầu mục và từ 'hủy'). Chỉ chủ run. Không tự gọi."""
        wc = run(lambda p: p.status(run_id).work_code)
        text, via = await confirm(ctx, f"Xác nhận HỦY run của đầu mục {wc}? Việc đã tạo trên HRM được giữ nguyên.",
                                  user_confirmation, "việc hủy run", wc, "từ 'hủy'")
        return run(lambda p: p.cancel_run(run_id, text, via=via).model_dump(mode="json"))

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True))
    async def plan_adopt(run_id: RunId, step_key: StepId, ctx: Context,
                         task_code: Annotated[str | None, Field(min_length=1, max_length=64, description="Mã việc đã có trên HRM (vd DA001-50701)")] = None,
                         task_id: Annotated[str | None, Field(min_length=1, max_length=64, description="Hoặc id (GUID) việc đã có")] = None,
                         user_confirmation: UserConfirmation = None) -> dict:
        """GẮN việc ĐÃ CÓ trên HRM vào bước `step_key` chưa tạo của run (DRAFT_PLAN hoặc đang chạy; dùng để nối run mới vào
        việc đã tạo trước đó, tránh tạo trùng). Kiểm: việc tồn tại, đúng chỗ (gốc: thuộc nhóm của đầu mục và không có cha;
        con: con của việc của bước cha), chưa gắn bước khác. Cổng đã hoàn thành chỉ tính là đã duyệt nếu completedById
        khớp người duyệt (xem `notes`). Không ghi HRM. Cần xác nhận người dùng (câu chữ dự phòng phải nêu mã đầu mục và
        step_key). Truyền ĐÚNG MỘT trong task_code / task_id."""
        if bool(task_code) == bool(task_id):
            raise ToolError("Truyền đúng một trong task_code / task_id")
        wc = run(lambda p: p.status(run_id).work_code)
        text, via = await confirm(ctx, f"Xác nhận GẮN việc {task_code or task_id} vào bước {step_key} của đầu mục {wc}?",
                                  user_confirmation, "việc gắn việc có sẵn", wc, f"bước '{step_key}'")
        return run(lambda p: p.adopt_task(run_id, step_key, task_code or task_id, text,
                                          kind="code" if task_code else "id", via=via).model_dump(mode="json"))

    @mcp.tool(annotations=rw)
    async def plan_approve_gate(
            run_id: RunId,
            gate_no: Annotated[int, Field(ge=1, le=20, description="Số cổng (1, 2, …)")],
            ctx: Context,
            user_confirmation: Annotated[str | None, Field(max_length=1000, description="CHỈ dùng khi client không hỗ trợ elicitation VÀ server bật ALLOW_TEXT_CONFIRMATION: câu NGUYÊN VĂN người duyệt vừa nói khi run đang chờ cổng này (vd 'duyệt đi', 'ok', 'hoàn tất'); chỉ cần nêu mã đầu mục khi có nhiều run đang chờ cổng; câu có phủ định (không/chưa/hủy/reject/đừng), nêu cổng hay mã khác bị từ chối")] = None) -> dict:
        """Ghi nhận người dùng duyệt cổng. Server hỏi xác nhận tường minh qua MCP elicitation (hộp thoại do
        client hiển thị cho người dùng, agent không giả mạo được). Nếu client KHÔNG hỗ trợ elicitation thì
        mặc định bị từ chối; chỉ khi server bật ALLOW_TEXT_CONFIRMATION mới dùng user_confirmation: dán nguyên
        văn câu người duyệt vừa nói trong chat khi run đang chờ cổng (lời tự nhiên như 'duyệt đi' là đủ; nhiều run
        đang chờ thì cần mã đầu mục); tuyệt đối không tự suy diễn hay tự duyệt. Server đặt việc 'Cổng' hoàn thành bằng token của
        chính người duyệt (phải là assignee của việc cổng), ghi audit người duyệt + thời điểm + kênh xác nhận,
        rồi tiếp tục run."""
        work_code = run(lambda p: p.check_approvable(run_id, gate_no))     # sai người/lượt thì không làm phiền người dùng
        try:
            res = await ctx.elicit(f"Xác nhận DUYỆT Cổng {gate_no} của đầu mục {work_code}? "
                                   f"Chỉ chọn Accept nếu bạn là người duyệt và đã xem xét kết quả.", response_type=bool)
        except Exception:                                                   # client không hỗ trợ elicitation
            res = None
        if res is None:
            if not allow_text:
                raise ToolError("Client cần hỗ trợ elicitation (MCP) để người duyệt xác nhận trực tiếp; duyệt bằng "
                                "câu chữ đang tắt (ALLOW_TEXT_CONFIRMATION=false). Hoặc người duyệt hoàn thành "
                                "việc 'Cổng' ngay trên HRM bằng tài khoản của mình rồi gọi plan_resume")
            if not user_confirmation:
                raise ToolError("Client không hỗ trợ elicitation: cần tham số user_confirmation chứa câu xác nhận "
                                f"nguyên văn của người duyệt, nêu rõ mã {work_code} và 'cổng {gate_no}'")
            return run(lambda p: p.approve_gate(run_id, gate_no, user_confirmation).model_dump(mode="json"))
        if res.action != "accept" or getattr(res, "data", None) is not True:
            raise ToolError("Người dùng từ chối hoặc hủy việc duyệt cổng; không thay đổi gì")
        text = f"[elicitation] Người duyệt xác nhận duyệt Cổng {gate_no} của {work_code}"
        return run(lambda p: p.approve_gate(run_id, gate_no, text, via="elicitation").model_dump(mode="json"))

    return mcp


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        prog="python -m taskflow_ai.server",
        description="MCP server AI Task Planner (HRM/TaskFlow). Mặc định stdio; cấu hình qua env "
                    "HRM_BASE_URL, HRM_TOKEN (+ HRM_REFRESH_TOKEN, HRM_IDENTITY, HRM_COMPLETE_STATUS_ID, "
                    "TASKFLOW_AI_DB, ALLOW_TEXT_CONFIRMATION).")
    ap.add_argument("--http", action="store_true", help="chạy streamable-HTTP thay vì stdio (cần xác thực từng người ở lớp trước)")
    ap.add_argument("--host", default="127.0.0.1", help="host cho --http (mặc định 127.0.0.1)")
    ap.add_argument("--port", type=int, default=8000, help="port cho --http (mặc định 8000)")
    return ap.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    a = parse_args(argv)
    server = create_server()
    if a.http:
        server.run(transport="http", host=a.host, port=a.port)
    else:
        server.run(show_banner=False)


if __name__ == "__main__":
    main()
