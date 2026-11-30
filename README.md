# taskflow-ai

MCP server "AI Task Planner" cho HRM/TaskFlow: từ một mã đầu mục + mẫu công việc, tạo việc cha/con theo giai đoạn,
**dừng ở từng Cổng để người duyệt thật duyệt**, soạn biên bản `.docx` cho mỗi bước và đăng vào "kết quả" của task.
Agent (LLM) chỉ viết nội dung; cấu trúc do mẫu quyết định; agent không tự duyệt cổng.

## Cài đặt

Yêu cầu: Python ≥ 3.14, [uv](https://docs.astral.sh/uv/).

```bash
git clone <repo> && cd taskflow-ai
uv sync                      # tạo .venv + cài phụ thuộc
uv run pytest -q             # kiểm tra (không gọi mạng; dùng HRM giả)
uv run python -m taskflow_ai.server --help
```

## Biến môi trường

| Biến | Bắt buộc | Ý nghĩa |
|---|---|---|
| `HRM_BASE_URL` | có | URL API HRM, vd `https://hrm.example.com` |
| `HRM_TOKEN` | có | Token của **chính bạn** (xem "Cấp token DEV") |
| `HRM_REFRESH_TOKEN` | không | Cho phép tự làm mới token hết hạn |
| `HRM_USER_ID` | không | Id người dùng nếu không suy ra được từ JWT |
| `HRM_COMPLETE_STATUS_ID` | để duyệt cổng | Id trạng thái `IsComplete` dùng đặt việc "Cổng" hoàn thành |
| `TASKFLOW_AI_DB` | không | Đường dẫn SQLite trạng thái + audit (mặc định `~/.taskflow-ai/state.db`) |
| `HRM_TIMEOUT` | không | Timeout HTTP giây (mặc định 30) |

Server đọc biến khi gọi tool đầu tiên; không in token ra log.

## Cấu hình MCP client

Thay `/đường/dẫn/taskflow-ai` bằng thư mục repo. Token đặt trong env của client, **không** ghi vào repo.

### Claude Code

```bash
# stdio
claude mcp add taskflow-ai \
  -e HRM_BASE_URL=https://hrm.example.com -e HRM_TOKEN=<token> -e HRM_COMPLETE_STATUS_ID=<id> \
  -- uv run --directory /đường/dẫn/taskflow-ai python -m taskflow_ai.server

# HTTP (chạy server trước: uv run python -m taskflow_ai.server --http --port 8000)
claude mcp add --transport http taskflow-ai http://127.0.0.1:8000/mcp
```

### Codex (`~/.codex/config.toml`)

```toml
# stdio
[mcp_servers.taskflow-ai]
command = "uv"
args = ["run", "--directory", "/đường/dẫn/taskflow-ai", "python", "-m", "taskflow_ai.server"]
env = { HRM_BASE_URL = "https://hrm.example.com", HRM_TOKEN = "<token>", HRM_COMPLETE_STATUS_ID = "<id>" }

# HTTP
[mcp_servers.taskflow-ai-http]
url = "http://127.0.0.1:8000/mcp"
```

### Antigravity (`mcp_config.json`)

```json
{
  "mcpServers": {
    "taskflow-ai": {
      "command": "uv",
      "args": ["run", "--directory", "/đường/dẫn/taskflow-ai", "python", "-m", "taskflow_ai.server"],
      "env": { "HRM_BASE_URL": "https://hrm.example.com", "HRM_TOKEN": "<token>", "HRM_COMPLETE_STATUS_ID": "<id>" }
    },
    "taskflow-ai-http": { "serverUrl": "http://127.0.0.1:8000/mcp" }
  }
}
```

> `--http` mặc định bind `127.0.0.1`, chưa có xác thực từng người: chỉ dùng cục bộ hoặc đặt sau lớp xác thực.
> Mỗi người chạy server với token của chính mình (server dùng token đó để đặt việc "Cổng" hoàn thành).

## Công cụ

`plan_preview` → `plan_start` (nên `dry_run=true` trước) → `plan_submit_content` → `plan_resume` → `plan_approve_gate`; `plan_status` để xem.

## Vòng đời và cổng

```
plan_preview (không ghi HRM)
      │  plan_start
      ▼
 STAGE_1_CREATED ──► WAIT_GATE_1 ──(người duyệt xác nhận)──► tạo giai đoạn kế
                                                                  │
        việc của người khác chưa xong ──► WAIT_EXTERNAL ◄─────────┤
                                                                  ▼
                                          WAIT_GATE_2 ──(duyệt)──► PUBLISH_ALL ──► DONE
```

- Sau Cổng 1: biên bản của việc do chính bạn làm được đăng ngay; việc của người khác giữ nháp tới khi Cổng 2 duyệt.
- **Duyệt cổng** (`plan_approve_gate`): chỉ assignee của việc cổng, bằng token của chính họ.
  Server hỏi bằng MCP elicitation (hộp thoại client hiển thị cho người dùng). Client không hỗ trợ elicitation
  (hoặc giao thức 2026-07-28 không có kênh ngược) thì truyền `user_confirmation` = câu nguyên văn của người duyệt,
  có mã đầu mục + "cổng N". Audit ghi người duyệt, thời điểm, kênh (`elicitation`/`confirmation_text`).
- **Mẫu đổi version giữa chừng**: `plan_start` từ chối nếu version khác lúc preview; `plan_resume` dừng ở
  `BLOCKED_TEMPLATE_CHANGED` (không tạo việc mới) tới khi người dùng xem mẫu và gọi lại với `accept_template_version=<version mới>`.
- Mọi ghi HRM idempotent: marker `planner:<mã>:<step>` trong Tags; file biên bản tên có hash nội dung nên upload lại sau
  timeout/crash không tạo trùng; bản cũ do planner tạo bị xoá sau khi bản mới chắc chắn tồn tại.

## Biên bản `.docx`

`taskflow_ai/docx/`: header (mã đầu mục, mã việc, tên việc, người thực hiện, ngày, trạng thái cổng) + các `sections`.
Dòng dạng `| a | b |` trong `text` thành bảng thật (lặp hàng tiêu đề qua trang). Upload:
`POST /api/attachment/create` (`entityType=2`, `entityId=<taskId>`, `fileGroup=1`).
Ghi tóm tắt vào Result/Description: móc `Planner(result_writer=...)`, mặc định tắt vì chưa có endpoint cập nhật riêng
(`PUT /task/update` ghi đè cả TaskModel).

## Cấp token DEV (dán)

MVP chưa có đăng nhập SSO cho agent. Lấy token của chính bạn: đăng nhập HRM trên trình duyệt → DevTools → Application →
token (và refresh token nếu có) → dán vào biến `HRM_TOKEN`/`HRM_REFRESH_TOKEN` của cấu hình MCP client (hoặc `export` trong shell).
Không commit token, không gửi cho người khác; token hết hạn thì dán lại. Dùng tài khoản DEV, không dùng production.
