# taskflow-ai

MCP server "AI Task Planner" cho HRM/TaskFlow: từ một mã đầu mục + quy trình (file JSON có version), tạo việc cha/con
theo giai đoạn, **dừng ở từng Cổng để người duyệt thật duyệt**, soạn biên bản `.docx` cho mỗi bước và đăng vào "kết quả"
của task. Agent (LLM) chỉ viết nội dung; cấu trúc do quy trình quyết định; agent không tự duyệt cổng.

Gói gồm 3 phần, cài cùng lúc bằng plugin Claude Code:

| Phần | Vị trí | Vai trò |
|---|---|---|
| MCP server `taskflow-ai` | `taskflow_ai/`, `.mcp.json` | 10 tool `plan_*` gọi HRM, lưu trạng thái run |
| Skill `taskflow-plan` | `skills/taskflow-plan/SKILL.md` | Hướng dẫn agent chạy quy trình: nháp → chốt → cổng → xong |
| Quy trình mẫu `feature` | `taskflow_ai/workflows/feature.json` | Phát triển chức năng: Lập kế hoạch → Cổng 1 → Phê duyệt → Code và kiểm thử → Cổng 2 |
| Quy trình mẫu `bugfix` | `taskflow_ai/workflows/bugfix.json` | Xử lý lỗi trong ngày: Lập kế hoạch xử lý lỗi (tái hiện, nguyên nhân gốc) → Cổng 1 → Sửa lỗi và kiểm thử → Cổng 2 |

Gói **không** kèm quy trình điều phối agent (leader/worker) của từng người: nó chỉ tạo và theo dõi việc trên HRM.

## Cài đặt nhanh (Claude Code, khuyến nghị)

Yêu cầu: Claude Code ≥ 2.1.275, [uv](https://docs.astral.sh/uv/getting-started/installation/)
(`curl -LsSf https://astral.sh/uv/install.sh | sh`; uv tự tải Python 3.14 khi chạy lần đầu), quyền đọc repo GitHub này
(SSH key hoặc `gh auth login`), tài khoản HRM có quyền tạo việc trong dự án.

1. Cài plugin (trong Claude Code):
   ```
   /plugin install taskflow-ai --marketplace hungnd-happyecotech/taskflow-ai
   ```
   Hoặc từ terminal: `claude plugin marketplace add hungnd-happyecotech/taskflow-ai` rồi
   `claude plugin install taskflow-ai@happyecotech`.
2. Nhập cấu hình: chạy `/plugin configure taskflow-ai@happyecotech` trong Claude Code (sửa lại sau cũng bằng lệnh
   này). Cài từ terminal có thể truyền luôn: `claude plugin install taskflow-ai@happyecotech --config hrm_identity=ecotech`.
   Lưu ý: các giá trị mặc định dưới đây chỉ là gợi ý, phải bấm lưu một lần thì mới được dùng.

   | Tùy chọn | Mặc định | Ghi chú |
   |---|---|---|
   | Địa chỉ HRM | `https://dev-task.happyecotech.com` | |
   | Tenant (identity) | `ecotech` | Tên tenant, không phải tên đăng nhập |
   | Refresh token HRM | (trống) | **Bắt buộc lần đầu**, lưu trong keychain; xem "Lấy refresh token" |
   | Id trạng thái Hoàn thành | `d5785f50-…` | Trạng thái IsComplete của tenant ecotech |
   | Duyệt cổng bằng lời trong chat | bật | Cho phép nói "duyệt đi" trong chat để duyệt cổng |
   | Thư mục quy trình riêng | (trống) | Thư mục chứa `<tên>.json` của bạn |
3. Khởi động lại Claude Code (hoặc `/mcp` → Reconnect `taskflow-ai`). Kiểm tra: `/mcp` thấy `plugin:taskflow-ai:taskflow-ai`
   đã kết nối.
4. Dùng thử, nói với Claude:
   ```
   bắt đầu DA014-723
   ```
   Claude dùng skill `taskflow-plan`: xem trước quy trình `feature`, mở **bản nháp** (chưa ghi HRM), soạn nội dung từng
   bước rồi chờ bạn. Sau đó:
   - `chốt` → tạo việc giai đoạn 1, duyệt luôn Cổng 1 (nếu bạn là người duyệt), hoàn thành các việc đã qua, tạo việc
     "Phê duyệt kế hoạch".
   - Người phê duyệt hoàn thành việc đó trên HRM → nói `tiếp tục` → tạo giai đoạn 2, dừng ở Cổng 2.
   - `duyệt` (hoặc "ok", "hoàn tất") → duyệt Cổng 2, hoàn thành các việc còn lại, run `DONE`.
   - Làm lại từ đầu: `hủy run DA014-723` (không xóa gì trên HRM; xóa việc đã tạo bằng tay nếu cần).
   - Xử lý lỗi: `bắt đầu DA014-800 theo quy trình bugfix` (không có bước "Phê duyệt": duyệt Cổng 1 là tạo luôn giai đoạn sửa).

Cập nhật bản mới: `claude plugin update taskflow-ai@happyecotech` rồi khởi động lại. Gỡ: `claude plugin uninstall taskflow-ai`.

### Lấy refresh token

Đăng nhập HRM trên trình duyệt → DevTools → Application (Local Storage hoặc Cookies) → lấy giá trị refresh token → dán vào tùy chọn
"Refresh token HRM". **Chỉ cần một lần**: refresh token HRM xoay vòng sau mỗi lần dùng, server tự lưu cặp mới vào
`~/.taskflow-ai/auth.json` (quyền 600). Khi token hết hạn hẳn (lỗi đăng nhập), dán refresh token mới vào tùy chọn rồi
Reconnect. Không gửi token cho người khác, không commit.

### Quy trình riêng

Sao chép `taskflow_ai/workflows/feature.json` vào thư mục của bạn (vd `~/taskflow-workflows/`), sửa rồi **tăng `version`**;
đặt thư mục đó vào tùy chọn "Thư mục quy trình riêng". File trùng tên được ưu tiên hơn bộ đi kèm; tên khác (vd
`bugfix.json`) gọi bằng "bắt đầu DA001-1 theo quy trình bugfix". Thường cần sửa: `assignee` của việc phê duyệt (GUID,
`runner` hoặc `null` = chủ token), `status_id`, `tags`, mô tả và giờ. Schema: mục "File định nghĩa quy trình" bên dưới.
Quy trình mẫu dùng id trạng thái của tenant ecotech; tenant khác phải sửa `status_id`.

### Dữ liệu cục bộ

| File | Nội dung |
|---|---|
| `~/.taskflow-ai/auth.json` | Cặp token đã xoay vòng (riêng từng máy, không chép sang máy khác) |
| `~/.taskflow-ai/state.db` | Trạng thái run + nhật ký audit (append-only); mỗi mã đầu mục 1 run đang chạy |

## Cài đặt thủ công / phát triển

Yêu cầu: Python ≥ 3.14, [uv](https://docs.astral.sh/uv/).

```bash
git clone git@github.com:hungnd-happyecotech/taskflow-ai.git && cd taskflow-ai
uv sync                      # tạo .venv + cài phụ thuộc
uv run pytest -q             # kiểm tra (không gọi mạng; dùng HRM giả)
uv run python -m taskflow_ai.server --help
claude --plugin-dir .        # chạy thử plugin từ thư mục repo, không cần cài
claude plugin validate .     # kiểm tra manifest plugin
```

Client khác Claude Code (Codex, Antigravity) không dùng được plugin: cấu hình MCP theo mục "Cấu hình MCP client" và chép
`skills/taskflow-plan/SKILL.md` vào thư mục skill của client (vd `~/.codex/skills/taskflow-plan/`).

## Biến môi trường

| Biến | Bắt buộc | Ý nghĩa |
|---|---|---|
| `HRM_BASE_URL` | có | URL API HRM, vd `https://hrm.example.com` |
| `HRM_TOKEN` | một trong hai | Access token của **chính bạn** (xem "Cấp token DEV") |
| `HRM_REFRESH_TOKEN` | một trong hai | Refresh token (cần thêm `HRM_IDENTITY`); cặp xoay vòng được lưu ở `~/.taskflow-ai/auth.json` |
| `HRM_IDENTITY` | khi dùng refresh | Định danh đăng nhập; HRM `POST /api/auth/refresh` yêu cầu `{identity, refreshToken}` |
| `HRM_ACTOR_ID` | không | GUID người dùng; CHỈ dùng khi `GET /auth/me` trả 403 (token ủy quyền) và phải khớp claim (`sub`/`nameid`/…) trong chính token, nếu không bị từ chối (N05) |
| `ALLOW_TEXT_CONFIRMATION` | không | Mặc định `false`. `true` = cho duyệt cổng bằng câu chữ khi client không có elicitation (xem "Rủi ro đã biết") |
| `HRM_COMPLETE_STATUS_ID` | để duyệt cổng | Id trạng thái `IsComplete` dùng đặt việc "Cổng" hoàn thành |
| `TASKFLOW_AI_DB` | không | Đường dẫn SQLite trạng thái + audit (mặc định `~/.taskflow-ai/state.db`) |
| `TASKFLOW_AI_AUTH` | không | Đường dẫn file token xoay vòng (mặc định `~/.taskflow-ai/auth.json`) |
| `TASKFLOW_AI_WORKFLOWS` | không | Thư mục quy trình riêng (nhiều thư mục phân tách bằng `:`), ưu tiên hơn bộ đi kèm |
| `HRM_TIMEOUT` | không | Timeout HTTP giây (mặc định 30) |

Server đọc biến khi gọi tool đầu tiên; không in token ra log. Danh tính (actor) **không cấu hình được**: lấy từ
`GET /api/auth/me` (GUID người dùng HRM + tenant), tra lại khi token đổi; thông báo lỗi HRM được che token/mật khẩu và
cắt độ dài trước khi vào state/audit.

## Cấu hình MCP client

Thay `/đường/dẫn/taskflow-ai` bằng thư mục repo. Token đặt trong env của client, **không** ghi vào repo.

### Claude Code

```bash
# stdio
claude mcp add taskflow-ai \
  -e HRM_BASE_URL=https://hrm.example.com -e HRM_IDENTITY=<tenant> -e HRM_REFRESH_TOKEN=<refresh> \
  -e HRM_COMPLETE_STATUS_ID=<id> -e ALLOW_TEXT_CONFIRMATION=true \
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

`plan_preview(definition_path="feature")` (tên quy trình hoặc đường dẫn file) → `plan_start` (nháp) → `plan_submit_content` → `plan_confirm` → `plan_resume` / `plan_approve_gate`; `plan_status` để xem.
Kẹt: `plan_cancel` (kết thúc run, không xóa gì trên HRM) và `plan_adopt` (gắn việc đã có vào bước chưa tạo). `plan_export_definition`
xuất mẫu HRM cũ thành file định nghĩa. Skill `taskflow-plan` (`skills/taskflow-plan/`) hướng dẫn agent dùng các tool này.

### File định nghĩa quy trình (JSON, `schema: 1`)

```json
{"schema": 1, "name": "feature", "version": "2026.12.01-1", "title_format": "{name} - {work_code} - {root_title}",
 "steps": [{"key": "plan", "name": "Lập kế hoạch", "role": "task", "assignee": "runner", "description": "…", "priority": 2,
            "start": {"day": 0, "time": "08:00"}, "due": {"day": 0, "time": "13:00"},
            "children": [{"key": "gate1", "name": "CỔNG 1", "role": "gate", "gate_no": 1, "assignee": "runner"}]},
           {"key": "approve", "name": "Phê duyệt kế hoạch", "role": "approval", "assignee": "<guid>"}]}
```

- `role` khai báo tường minh: `task` | `gate` (cần `gate_no` 1..n liên tục, không trùng) | `approval` (chỉ ở cấp gốc; chặn việc sau
  tới khi hoàn thành). Không nhận diện cổng/phê duyệt bằng tên.
- `assignee`: `runner` (chủ token đang chạy), GUID, hoặc `null` (chưa giao ⇒ mặc định chủ token, cảnh báo
  `ASSIGNEE_DEFAULTED`; thiếu hẳn khóa vẫn là lỗi `BAD_ASSIGNEE`). `key` duy nhất, ổn định (≤64 ký tự `[A-Za-z0-9._:-]`): là `step_id`
  và nằm trong `Idempotency-Key`. Trường tùy chọn: `description, priority, task_type, estimated_hours, radius, sort_order, tags,
  status_id, reporter, position_ids, follower_ids, checklist_titles, children`.
- Ngày giờ = `apply_date` + `day` (số ngày lệch) + `time` (`HH:MM[:SS]`). `title_format` chỉ áp cho việc gốc
  (`{name}`, `{work_code}`, `{root_title}`); việc con giữ `name`.
- Sai cấu trúc (key trùng, cổng trùng/thiếu/không liên tục, approval lồng, role/assignee/giờ sai…) ⇒ issue `error` ở
  `plan_preview` và `plan_start` từ chối. `plan_preview` nhận ĐÚNG MỘT trong `definition_path` / `template_id` (đường cũ: mẫu HRM
  được chuyển thành định nghĩa bằng cùng hàm với `plan_export_definition`).

## Đăng nhập tự duy trì

HRM xoay vòng refresh token (dùng một lần). Server ghi cặp token mới vào `~/.taskflow-ai/auth.json` (0600, đổi bằng
`TASKFLOW_AI_AUTH`) sau mỗi lần refresh, nên chỉ cần cấp refresh token **một lần** (`HRM_REFRESH_TOKEN` + `HRM_IDENTITY`,
không cần `HRM_TOKEN`); các lần khởi động sau tự dùng cặp đã xoay vòng. Cấp refresh token MỚI (khác hạt giống cũ) thì bản
đã lưu bị bỏ; cấp `HRM_TOKEN` tường minh thì không dùng file. Hết hạn cả access lẫn refresh mới phải đăng nhập lại.

## Vòng đời và cổng

```
plan_preview (không ghi HRM)
      │  plan_start (mặc định draft=true: chỉ lưu SQLite, KHÔNG ghi HRM)
      ▼
 DRAFT_PLAN  ◄── soạn/sửa kế hoạch (plan_submit_content), kế hoạch có thể đổi tới khi chốt
      │  plan_confirm (người dùng đã chốt) ⇒ mới tạo việc 1 + việc con; mặc định chốt = duyệt luôn Cổng 1
      │  khi người chạy chính là người duyệt cổng (approve_gate_1=false để dừng ở Cổng 1; cổng của người khác vẫn dừng)
      ▼
 STAGE_1_CREATED ──► WAIT_GATE_1 ──(người duyệt xác nhận)──► tạo giai đoạn kế
                                                                  │
        việc của người khác chưa xong ──► WAIT_EXTERNAL ◄─────────┤
                                                                  ▼
                                          WAIT_GATE_2 ──(duyệt)──► PUBLISH_ALL ──► DONE
```

- Sau Cổng 1: nếu định nghĩa có việc gốc `role: approval` thì tạo việc đó và CHỜ nó hoàn thành (`WAIT_EXTERNAL`)
  rồi mới tạo việc sau; không có thì tạo việc sau ngay. Mọi việc cha (kể cả việc giao cho người khác như 'Phê duyệt') KHÔNG lồng dưới task đầu mục mà thuộc nhóm công việc của nó:
  `templateTaskId` = id task đầu mục, không có `parentTaskId` (như HRM áp mẫu kiểu Group); việc con vẫn lồng qua `parentTaskId`.
  Việc cha được tạo với tên `<tên việc> - <mã> - <tên công việc gốc>` (mã và tên gốc ghép phía sau); việc con giữ tên mẫu.
  Qua cổng g, mọi việc đã qua của chính người chạy (trừ việc Cổng, việc 'Phê duyệt' và việc của người khác) được đặt hoàn thành
  (việc con trước, việc cha sau) TRƯỚC khi tạo giai đoạn kế; Cổng nhận nội dung mô tả kế hoạch như việc thường.
  `plan_start draft=false` giữ cách cũ (tạo việc 1 ngay, không qua DRAFT_PLAN).
- Sau Cổng 1: biên bản của việc do chính bạn làm được đăng ngay; việc của người khác giữ nháp tới khi Cổng 2 duyệt.
- **Duyệt cổng** (`plan_approve_gate`): chỉ assignee của việc cổng, bằng token của chính họ.
  Server hỏi bằng MCP elicitation (hộp thoại client hiển thị cho người dùng). Client không hỗ trợ elicitation
  (hoặc giao thức 2026-07-28 không có kênh ngược) thì `plan_approve_gate` **từ chối** và báo cần client hỗ trợ
  elicitation, trừ khi bật `ALLOW_TEXT_CONFIRMATION=true`: khi đó truyền `user_confirmation` = câu nguyên văn của
  người duyệt. Lời tự nhiên khi run đang chờ đúng cổng đó là đủ ("duyệt đi", "ok", "hoàn tất"…); chỉ cần nêu mã
  đầu mục khi có nhiều run đang chờ cổng. Bị từ chối khi: không có ý đồng ý, có phủ định (không/chưa/hủy/reject/
  đừng…), nêu cổng khác hoặc mã không thuộc run. Audit ghi người
  duyệt, thời điểm, kênh (`elicitation`/`confirmation_text`), câu xác nhận đã che bí mật và cắt 500 ký tự.
- **Cổng fail-closed**: cổng chỉ qua khi HRM trả `completedById` KHÔNG null và đúng người duyệt (assignee việc cổng).
  Việc cổng hoàn thành mà thiếu `completedById` (dữ liệu cũ) vẫn `WAIT_GATE_n` kèm cảnh báo rõ ở `last_error`.
- **Snapshot cố định**: `plan_preview` lưu bản chụp chuẩn hóa của định nghĩa (+ sha256, version) vào plan; sau `plan_start`
  KHÔNG bao giờ đọc lại mẫu HRM hay file để dựng việc (sửa/xóa mẫu hoặc file không ảnh hưởng run đang chạy). Đổi quy trình =
  sửa file + tăng `version`, áp cho run mới. Không còn drift/`BLOCKED_TEMPLATE_CHANGED`/`accept_template_*` (run cũ đang ở
  state đó trong DB: `plan_resume` chạy tiếp bình thường).
- **`plan_cancel(run_id)`**: state `CANCELLED` (kết thúc), KHÔNG xóa/sửa gì trên HRM, trả `created_tasks`. Mã đầu mục chỉ
  duy nhất với run CHƯA kết thúc (DONE/CANCELLED được tạo run mới cùng mã; DB SQLite cũ tự migrate trong 1 transaction; run
  thứ 2 trở đi của một mã có `Idempotency-Key` kèm run_id để không đụng khóa run cũ).
- **`plan_adopt(run_id, step_key, task_code|task_id)`**: gắn việc đã có vào bước chưa tạo (DRAFT_PLAN hoặc đang chạy). Kiểm: tồn
  tại, đúng chỗ (gốc: `templateTaskId` = task đầu mục & không có `parentTaskId`; con: `parentTaskId` = việc của bước cha), chưa
  gắn bước khác. Cổng đã hoàn thành chỉ tính đã duyệt nếu `completedById` = người duyệt (xem `notes`). Hủy/gắn dùng cùng cơ chế
  xác nhận như duyệt cổng (elicitation; dự phòng câu chữ có mã đầu mục + từ khóa, chặn phủ định); chỉ chủ run.
- **Trạng thái khi tạo**: chỉ nhận `statusId` KHỞI TẠO hợp lệ (`status/get-all`: `isComplete=false`, `isOutProcess=false`);
  status kết thúc/không hợp lệ ở preview (kể cả việc Cổng) bị thay bằng trạng thái khởi tạo (issue `STATUS_REPLACED`),
  không có trạng thái khởi tạo ⇒ `NO_STATUS`. Cổng mà HRM trả về đã hoàn thành ngay lúc tạo không được tính là đã duyệt.
- **Phục hồi bước `CREATING`**: payload + `Idempotency-Key` được lưu bền trước khi gọi HRM; resume replay NGUYÊN VĂN để
  HRM kiểm hash (không nhận task theo tag). 409 ⇒ bước ở `CREATING` + event `create_conflict`, resume sau không nhận task xung đột.
- **Tra theo mã**: HRM chỉ lọc keyword lên task gốc nên mã con/cháu được tìm bằng get-by-id từ tổ tiên (đệ quy `subTasks`);
  chạm `MAX_PAGES=500` mà HRM còn trang ⇒ lỗi rõ ràng, không kết luận "không tìm thấy".
- **Refresh token**: sau refresh luôn gọi lại `/auth/me` và so (actor, tenant) với phiên đã gắn TRƯỚC khi phát lại lệnh
  ghi; khác ⇒ dừng (`HrmAuthError`).
- Mọi `POST /api/task/create` gửi header `Idempotency-Key = taskflow-ai:<tenant>:<mã đầu mục>:<step_id>` (run thứ 2 trở đi của cùng mã: `…:<run_id>:<step_id>`; tenant từ
  `/auth/me`). Mất phản hồi sau khi ghi ⇒ planner gửi lại cùng khóa+payload: HRM trả task cũ (200), khác payload ⇒ 409
  (planner báo xung đột, không tạo thêm). Marker `planner:<mã>:<step>` vẫn nằm trong Tags chỉ để truy vết, không dùng
  để tìm. File biên bản tên có hash nội dung nên upload lại sau timeout/crash không tạo trùng; bản cũ do planner tạo
  bị xoá sau khi bản mới chắc chắn tồn tại. Tên file chỉ gồm `[A-Za-z0-9._-]`, tối đa 150 ký tự: chỉ cắt phần mã+slug,
  đuôi `-v<rev>-<hash8>.docx` luôn giữ nguyên. Lỗi/audit che bí mật cả dạng JSON có ngoặc kép, header phản chiếu
  (`Authorization: Basic …`, `Cookie`, `X-Api-Key`). `radius` và mọi trường preview có trong DTO tạo đều được chuyển sang
  `task/create`; checklist 0-based theo thứ tự mảng (như HRM).
- Hợp đồng HRM: `tests/contracts/*.json` là JSON mẫu sát DTO hrm (ghi nguồn file:dòng); `tests/fake_hrm.py` phải khớp
  mẫu và test so khớp. Task dùng `title` + `statusId` hợp lệ (từ preview, hoặc trạng thái khởi tạo của `status/get-all`);
  preview/get-paging là GET + `page`/`pageSize`, duyệt đủ `totalPages`.

## Rủi ro đã biết

Không sửa trong repo này (thuộc HRM hoặc ngoài phạm vi); nguồn: rà soát độc lập `hrm-ai-task-planner.review.md`.

- **Duyệt thật = việc "Cổng" trên HRM do đúng người đặt hoàn thành.** Elicitation/câu chữ chỉ là lớp xác nhận phía
  MCP; bằng chứng cuối cùng là `completedById` của việc cổng trên HRM. Nếu `ALLOW_TEXT_CONFIRMATION=true`, câu xác nhận
  do caller truyền nên một agent độc hại có thể tự sinh câu hợp lệ (chỉ khi token đang chạy là của chính người duyệt);
  để mặc định `false` ở môi trường dùng chung.
- **R02** — Scope delegated không ràng buộc đối tượng: HRM `DelegationGuardFilter.cs:13–21` chỉ kiểm scope theo action;
  `TaskService.cs:682–694,930–981,1813–1849` và `AttachmentService.cs:145–209,408–435` không kiểm quyền theo dự án/task/nhóm
  tệp; cờ `IgnoreProjectMember` (`TaskModel.cs:117`, `TaskService.cs:482–496`). Cần sửa phía HRM.
- **R03** — Apply template bằng token thường còn tin `ActorUserId` trong body: `TaskTemplateApplyController.cs:87–95`,
  `TaskTemplateApplyService.cs:250–258,500–504`. Planner này không gọi apply; HRM có sẵn.
- **R05** — Race sinh mã `max+1` dưới cùng cha: `TaskService.cs:944,3135–3178`, `AppDbContext.cs:171–173` (index thường,
  không unique). Hai khóa khác nhau có thể sinh cùng mã. Cần cấp mã nguyên tử phía HRM.
- **R06** — Replay idempotent có thể bỏ qua phần ghi dở (vị trí/follower/checklist ghi sau khi lưu task):
  `TaskService.cs:905–918,979–992,1106–1120`. Sau replay nên đối chiếu `followerIds/checklists/taskPositions` của task trả về.
- **R07** — Upload attachment tải Cloud trước khi lưu row, không bù trừ; xoá không xoá blob Cloud:
  `AttachmentService.cs:179–236,408–458`. Có thể còn blob mồ côi trên Cloud.

## Biên bản `.docx`

`taskflow_ai/docx/`: header (mã đầu mục, mã việc, tên việc, người thực hiện, ngày, trạng thái cổng) + các `sections`.
Dòng dạng `| a | b |` trong `text` thành bảng thật (lặp hàng tiêu đề qua trang). Upload:
`POST /api/attachment/create` (`entityType=2`, `entityId=<taskId>`, `fileGroup=1`).
Ghi tóm tắt vào Result/Description: móc `Planner(result_writer=...)`, mặc định tắt vì chưa có endpoint cập nhật riêng
(`PUT /task/update` ghi đè cả TaskModel).

## Giới hạn kiểm tra kiểu dữ liệu (review4, chưa xử lý)

Planner chép giá trị từ preview của HRM nên chưa tự kiểm lại: GUID hợp lệ cho `projectId/statusId/parentTaskId/assigneeId/reporterId/positionId/followerIds`
và `HRM_COMPLETE_STATUS_ID`; miền enum `priority` (0–5) và `taskType` (0–4); định dạng `startDate/dueDate`; `estimatedHours` đi qua float
(HRM dùng decimal); miền Int32 của `radius/sortOrder`. HRM từ chối giá trị sai bằng lỗi 4xx. Cổng tạo ở trạng thái hoàn thành hoặc phát
hiện hoàn thành khi replay thì giữ chờ (fail-closed) và cần người duyệt đặt lại. Regex `redact()` có thể che nhầm nhãn như `session_token: metrics`
(thà che thừa) và có thể để lọt giá trị chứa dấu nháy lồng nhau trong JSON escape nhiều lớp.

## Cấp token DEV (dán)

MVP chưa có đăng nhập SSO cho agent. Lấy token của chính bạn: đăng nhập HRM trên trình duyệt → DevTools → Application →
token (và refresh token nếu có) → dán vào biến `HRM_TOKEN`/`HRM_REFRESH_TOKEN` của cấu hình MCP client (hoặc `export` trong shell).
Không commit token, không gửi cho người khác; token hết hạn thì dán lại. Dùng tài khoản DEV, không dùng production.
