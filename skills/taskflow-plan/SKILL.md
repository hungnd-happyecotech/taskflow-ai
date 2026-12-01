---
name: taskflow-plan
description: Lập và chạy quy trình công việc trên HRM/TaskFlow bằng MCP taskflow-ai từ file định nghĩa có version (quy trình 'feature' cho chức năng mới, 'bugfix' cho xử lý lỗi). Dùng khi người dùng muốn lên kế hoạch/tạo việc theo quy trình cho một mã đầu mục (vd DA001-507), chốt kế hoạch, duyệt cổng, chạy tiếp, hủy hoặc nối run vào việc đã có.
---

# taskflow-plan

Quy trình là file JSON có version. MCP `taskflow-ai` chỉ thực thi **bản chụp** của file lúc `plan_start`; sửa file hay mẫu HRM sau đó không ảnh hưởng run đang chạy.

- Quy trình đi kèm:
  - `feature` – phát triển chức năng: Lập kế hoạch → Cổng 1 → Phê duyệt kế hoạch → Code và kiểm thử → Cổng 2.
  - `bugfix` – xử lý lỗi trong ngày: Lập kế hoạch xử lý lỗi (tiếp nhận, tái hiện bằng test, nguyên nhân gốc, rủi ro) → Cổng 1 → Sửa lỗi và kiểm thử (sửa đúng nguyên nhân gốc, quét lỗi cùng mẫu, rà soát) → Cổng 2 → Đẩy mã.
  - Người dùng nói "lỗi", "bug", "vá", "sửa lỗi" → dùng `bugfix`; còn lại mặc định `feature`. Không chắc thì hỏi.
- Quy trình riêng: đặt file `<tên>.json` vào thư mục khai báo ở biến `TASKFLOW_AI_WORKFLOWS` (tùy chọn "Thư mục quy trình riêng" của plugin); file cùng tên ở đó được ưu tiên hơn bộ đi kèm.

## Chạy một quy trình
1. Hỏi người dùng mã đầu mục (`work_code`) nếu chưa có; ngày áp dụng mặc định hôm nay; chọn quy trình như trên.
2. `plan_preview(work_code, apply_date, definition_path="<tên quy trình>")` → đọc `issues`; còn `error` thì báo người dùng/sửa file, không `plan_start`.
3. `plan_start(plan_id, plan_hash, request_id)` → run ở `DRAFT_PLAN` (chưa ghi HRM).
4. Soạn nội dung cho **mọi** bước (kể cả cổng và việc phê duyệt) bằng `plan_submit_content`. Việc "Phê duyệt" là bản tóm tắt ngắn các chức năng sẽ làm; cổng là mô tả kế hoạch/kết quả để duyệt.
5. Người dùng chốt ("chốt", "ok chốt kế hoạch"…) → `plan_confirm`: tạo việc giai đoạn 1; nếu người chạy là người duyệt Cổng 1 thì chốt = duyệt luôn Cổng 1, hoàn thành các việc đã qua và tạo bước kế.
6. Đang chờ việc "Phê duyệt" của người khác: khi người dùng báo đã xong → `plan_resume`.
7. Đang chờ cổng: người dùng nói ý duyệt ("duyệt", "duyệt đi", "ok", "hoàn tất") → `plan_approve_gate(run_id, gate_no, user_confirmation=<nguyên văn câu người dùng>)`. Không bắt người dùng gõ câu mẫu; chỉ khi server báo có nhiều run đang chờ thì hỏi mã đầu mục. Tuyệt đối không tự duyệt khi người dùng chưa nói ý duyệt.
8. Lặp tới `DONE`. Báo người dùng ngắn gọn: việc nào vừa tạo (mã), đang chờ ai/cái gì, bước tiếp theo.

## Sửa quy trình
Sửa file JSON và **tăng `version`** (vd `2026.12.01-4`). Vai trò khai báo tường minh (`role`: `task`|`gate`|`approval`, cổng có `gate_no`); người nhận là `runner` (chủ token), GUID, hoặc `null` (chưa giao ⇒ chủ token, có cảnh báo); ngày giờ = ngày áp dụng + `day` + `time`. Tiêu đề việc cha theo `title_format` (mặc định `{name} - {work_code} - {root_title}`). Schema chi tiết: README của taskflow-ai.

## Từ mẫu HRM cũ
`plan_export_definition(template_id, out_path)` xuất mẫu thành file; vai trò cổng/phê duyệt chỉ được **suy từ tên** ở bước này, soát `warnings` trước khi dùng.

## Khi kẹt
- Làm sai/muốn làm lại: `plan_cancel(run_id)` (kết thúc run, KHÔNG xóa gì trên HRM, trả danh sách việc đã tạo); mã đầu mục dùng lại được.
- Việc đã có sẵn trên HRM: `plan_adopt(run_id, step_key, task_code|task_id)` gắn vào bước chưa tạo để không tạo trùng.
- `plan_cancel`/`plan_adopt` cần người dùng xác nhận (câu có mã đầu mục); không tự gọi.
- Lỗi đăng nhập (thiếu/hết hạn refresh token): hướng dẫn người dùng nhập lại refresh token ở tùy chọn plugin (`/plugin` → taskflow-ai → Configure) rồi `/mcp` → Reconnect.
