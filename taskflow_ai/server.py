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
StepId = Annotated[str, Field(min_length=1, max_length=64, description="step_id trong kế hoạch (templateDetailId)")]


class Section(BaseModel):
    heading: str = Field(min_length=1, max_length=200, description="Tiêu đề mục")
    text: str = Field(max_length=20000, description="Nội dung văn bản của mục")


def planner_from_env(transport=None) -> Planner:
    s = Settings.from_env()
    store = AuthStore(s.auth_path)

    def persist(access: str, refresh: str | None) -> None:     # refresh token xoay vòng ⇒ ghi cặp mới (0600)
        store.save(identity=s.identity, access=access, refresh=refresh, seed=s.seed)

    client = HrmClient(s.base_url, s.token.get_secret_value(), timeout=s.timeout, identity=s.identity, actor_id=s.actor_id,
                       refresh_token=s.refresh_token.get_secret_value() if s.refresh_token else None,
                       transport=transport, on_tokens=persist if s.refresh_token else None)
    return Planner(Store(s.db_path), client, complete_status_id=s.complete_status_id)


def create_server(planner_factory: Callable[[], Planner] = planner_from_env,
                  allow_text_confirmation: bool | None = None) -> FastMCP:
    """``allow_text_confirmation`` (mặc định đọc env ALLOW_TEXT_CONFIRMATION, mặc định false): cho phép
    duyệt cổng bằng câu chữ khi client không có elicitation. Mặc định TẮT (fail-closed)."""
    allow_text = env_flag(os.environ.get("ALLOW_TEXT_CONFIRMATION")) if allow_text_confirmation is None \
        else allow_text_confirmation
    mcp = FastMCP("taskflow-ai", instructions=(
        "AI Task Planner cho HRM/TaskFlow. Quy trình: plan_preview → (xem issues) → plan_start (nháp, chưa ghi HRM) → "
        "soạn/sửa kế hoạch bằng plan_submit_content → người dùng chốt → plan_confirm tạo việc 1 + việc con rồi "
        "DỪNG ở Cổng 1. Chỉ người duyệt thật được duyệt cổng: "
        "hỏi người dùng và gọi plan_approve_gate kèm câu xác nhận nguyên văn của họ. Bạn (LLM) chỉ viết nội dung "
        "qua plan_submit_content; cấu trúc việc do mẫu quyết định."))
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
                     template_id: Annotated[str, Field(min_length=1, max_length=64, description="Id mẫu công việc (AppTaskTemplate)")],
                     apply_date: Annotated[str, Field(pattern=r"^\d{4}-\d{2}-\d{2}$", description="Ngày áp dụng YYYY-MM-DD")]) -> dict:
        """Lập kế hoạch (KHÔNG ghi HRM): đọc mẫu công việc + preview ngày/người nhận, tìm task đầu mục
        `work_code`, trả plan_id, plan_hash, các bước (cha/con, hạn, người nhận), các cổng và danh sách `issues`.
        Phải không còn issue mức error mới gọi được plan_start. Cấu trúc do mẫu quyết định, không tự bịa thêm việc."""
        return run(lambda p: p.preview(work_code, template_id, apply_date).model_dump(mode="json"))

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
        Không dùng cho việc 'Cổng'."""
        return run(lambda p: p.submit_content(run_id, step_id, revision, [s.model_dump() for s in sections]).model_dump(mode="json"))

    @mcp.tool(annotations=rw)
    def plan_resume(run_id: RunId,
                    dry_run: Annotated[bool, Field(description="true = chỉ xem bước kế tiếp, không ghi")] = False,
                    accept_template_version: Annotated[int | None, Field(ge=1, description="Chỉ khi run đang BLOCKED_TEMPLATE_CHANGED: version mới của mẫu mà NGƯỜI DÙNG đã xem và đồng ý tiếp tục")] = None,
                    accept_template_fingerprint: Annotated[str | None, Field(min_length=8, max_length=64, description="Dùng thay accept_template_version khi mẫu KHÔNG có version (HRM không trả): mã vân tay nội dung mẫu (≥8 ký tự hex đầu) hiển thị trong wait_reason")] = None) -> dict:
        """Đọc lại HRM và đưa run tiến tới điểm chờ kế tiếp (cổng chưa duyệt / việc của người khác chưa hoàn thành).
        An toàn khi gọi lại nhiều lần và sau khi tiến trình bị chết: không tạo việc trùng. Không bao giờ tự đặt trạng thái cổng.
        Nếu mẫu công việc đổi version giữa chừng, run dừng ở BLOCKED_TEMPLATE_CHANGED cho tới khi người dùng chấp nhận version mới."""
        return run(lambda p: p.resume(run_id, dry_run, accept_template_version, accept_template_fingerprint).model_dump(mode="json"))

    @mcp.tool(annotations=rw)
    async def plan_approve_gate(
            run_id: RunId,
            gate_no: Annotated[int, Field(ge=1, le=20, description="Số cổng (1, 2, …)")],
            ctx: Context,
            user_confirmation: Annotated[str | None, Field(max_length=1000, description="CHỈ dùng khi client không hỗ trợ elicitation VÀ server bật ALLOW_TEXT_CONFIRMATION: câu xác nhận NGUYÊN VĂN của người duyệt, nêu rõ mã đầu mục và 'cổng N'; câu có phủ định (không/chưa/hủy/reject/đừng) bị từ chối")] = None) -> dict:
        """Ghi nhận người dùng duyệt cổng. Server hỏi xác nhận tường minh qua MCP elicitation (hộp thoại do
        client hiển thị cho người dùng, agent không giả mạo được). Nếu client KHÔNG hỗ trợ elicitation thì
        mặc định bị từ chối; chỉ khi server bật ALLOW_TEXT_CONFIRMATION mới dùng user_confirmation: dán nguyên
        văn câu người duyệt vừa xác nhận trong chat (có mã đầu mục và
        'cổng N'); tuyệt đối không tự suy diễn hay tự duyệt. Server đặt việc 'Cổng' hoàn thành bằng token của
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
