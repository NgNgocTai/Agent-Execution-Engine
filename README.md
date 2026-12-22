# NOC Agent Assistant

Trợ lý AI cho kỹ sư vận hành mạng viễn thông (NOC). Bạn hỏi bằng tiếng Việt hoặc tiếng Anh; agent
gọi công cụ để lấy dữ liệu alarm, inventory và node, trả lời kèm bằng chứng, và dừng lại chờ người
duyệt trước mọi lệnh có tác động.

- **Có bằng chứng**: câu trả lời trích `evidence_id`; số liệu không có trong kết quả công cụ và dữ
  liệu đã cũ được cảnh báo.
- **Không tự ý tác động**: restart luôn chờ duyệt. Ở chế độ nhiều người dùng, người yêu cầu không tự
  duyệt lệnh của mình.
- **Không mất việc**: run chạy trong worker riêng và lưu vào database. Đóng tab hay restart web
  không làm mất run.
- **Mở rộng được**: tải lên skill Python; mã được quét, chạy thử trong sandbox và được người khác duyệt.

## Chạy thử

Cần Docker Compose. Bản này dùng dữ liệu mẫu nên không cần API key.

```bash
make up            # http://localhost:8080
make down          # dừng, giữ lại database
```

Nếu không có `make`:

```bash
DATA_MODE=fixture docker compose --env-file .env.example up --build --detach
```

Để tải lên và chạy skill, dùng `make up-sandbox`. Lệnh này thêm một Docker daemon riêng chạy ở chế độ
privileged; đọc phần sandbox trong [runbook](operations/runbook.txt) trước khi dùng ngoài máy cá nhân.

## Chạy với dữ liệu thật

1. Sao chép `.env.example` thành `.env` rồi điền giá trị. Không commit file này.
2. Chạy từng phần khi phát triển:

   ```bash
   make install
   cd backend && uvicorn main:app --port 8000     # worker chạy chung tiến trình
   cd frontend && npm run dev                     # http://localhost:5173
   ```

Các biến hay cần nhất; danh sách đầy đủ kèm giải thích nằm trong [.env.example](.env.example).

| Nhóm | Biến |
| --- | --- |
| Model | `OPENAI_*`, `ANTHROPIC_*`, `DEEPSEEK_*` (key, model, base URL), `LLM_CONTEXT_TOKENS` |
| Alarm | `CLICKHOUSE_*` |
| Inventory | `POSTGRES_*` |
| Database điều khiển | `DATABASE_URL`: SQLite khi phát triển, PostgreSQL khi triển khai |
| SSH và restart | `SSH_*`, `SSH_ALLOWED_HOSTS`, `SSH_ALLOWED_SERVICES` (để trống là không restart được) |
| Người dùng và duyệt | `AUTH_MODE`, `AUTH_PRINCIPALS_JSON`, `APPROVAL_ALLOW_SELF`, `APPROVAL_EXPIRY_SECONDS` |
| Worker | `WORKER_MODE`, `WORKER_CONCURRENCY` |
| Trace | `LANGFUSE_*` |

`DEPLOYMENT_MODE=production` bắt buộc dùng PostgreSQL, worker riêng và bearer token. Cách tạo người
dùng, migration, sao lưu và nâng cấp: [operations/runbook.txt](operations/runbook.txt).

## Công cụ có sẵn

| Công cụ | Việc làm |
| --- | --- |
| `network_alarm_overview` | Alarm đang mở của toàn mạng: tổng, mức độ, mã lỗi, thiết bị và trạm nhiều nhất |
| `site_alarm_overview`, `site_inventory`, `site_list` | Alarm và thiết bị theo trạm |
| `alarm_statistics` | Thống kê alarm trong một khoảng thời gian |
| `noc_alarm_enrichment` | Tìm alarm theo loại, trích thiết bị từ log và ghép với inventory |
| `device_inventory_lookup` | Tra thiết bị theo tên, IP hoặc mã |
| `schema_catalog` | Tên bảng và cột được phép xem |
| `ping_node` | Kiểm tra node có phản hồi không |
| `node_health_remediate` | Đo RAM/CPU, đề xuất xử lý theo ngưỡng; restart phải được duyệt |
| `restart_service` | Restart một container được nêu tên, luôn phải được duyệt |

`ping_node` và hai công cụ SSH chỉ xuất hiện khi đã cấu hình danh sách host cho phép.

Câu hỏi thử:

```text
Hiện toàn mạng có bao nhiêu alarm đang mở, phân theo mức độ nào?
Thống kê alarm 24 giờ tính từ alarm mới nhất, top 3 thiết bị
Kiểm tra sức khỏe node node-a, chỉ dry-run
```

## Kiến trúc

```text
React ──HTTP/SSE──> FastAPI ──> PostgreSQL điều khiển <── Worker ──> LLM
                    (nhận run,   (run, sự kiện,            │
                     duyệt lệnh)  phiên duyệt)             ├─> ClickHouse (alarm)
                                                           ├─> PostgreSQL (inventory)
                                                           ├─> SSH (node)
                                                           └─> Docker sandbox (skill)
```

Web ghi run, worker nhận và chạy, giao diện đọc sự kiện qua SSE và nối lại được khi mất kết nối. Lệnh
đã duyệt chạy đúng như lúc duyệt; kết quả chưa rõ được giữ lại để người vận hành đối soát, không tự
chạy lại. Chi tiết: [operations/architecture.txt](operations/architecture.txt).

| Thư mục | Nội dung |
| --- | --- |
| `backend/controllers` | API |
| `backend/services` | Agent, worker, provider, công cụ, quy trình skill |
| `backend/repositories`, `backend/alembic` | Database và migration |
| `backend/evals` | Đánh giá agent và kịch bản tấn công |
| `frontend/src` | Giao diện |
| `skills`, `skill_examples` | Hướng dẫn cho công cụ có sẵn; gói skill mẫu |
| `operations` | Tài liệu vận hành |

## API chính

| Endpoint | Việc làm |
| --- | --- |
| `POST /api/runs` | Bắt đầu một run |
| `GET /api/runs/{id}` và `/events` | Trạng thái; luồng sự kiện SSE |
| `POST /api/runs/{id}/interventions` | Thêm chỉ dẫn khi run đang chạy |
| `POST /api/runs/{id}/approve`, `/cancel` | Duyệt hoặc từ chối; dừng run |
| `GET /api/approvals/pending` | Yêu cầu đang chờ trong phạm vi của bạn |
| `/api/skills` | Tải lên, phân tích, duyệt, kích hoạt skill |
| `GET /health`, `GET /ready` | Tiến trình còn sống; sẵn sàng phục vụ |

Đặc tả đầy đủ nằm ở `/docs` khi backend đang chạy. `POST /api/chat` là API cũ và bị tắt ở production.

## Kiểm tra

```bash
make check             # lint, test và eval offline của backend
make check-frontend    # lint, kiểu, unit test, build và test trình duyệt
```

Hai lệnh này không gọi LLM thật. Test cần PostgreSQL hoặc Docker sẽ bị bỏ qua nếu thiếu biến môi
trường; CI chạy đủ. Eval có gọi LLM (tốn phí) chạy tay qua workflow `eval-online.yml`.

## Tài liệu

- [Kiến trúc](operations/architecture.txt)
- [Vận hành, triển khai và xử lý sự cố](operations/runbook.txt)
- [Viết và duyệt skill](operations/skill-packages.txt)
- [Hợp đồng với provider LLM](operations/llm-run-contracts.txt)

## Giới hạn hiện tại

- Chưa có SSO; người dùng được khai báo trong cấu hình server.
- KPI, link và topology chưa có nguồn dữ liệu trực tiếp; các skill mẫu nhận số liệu do người vận hành nhập.
- Người dùng bị giới hạn theo trạm chỉ dùng được các công cụ theo trạm, không xem được số tổng toàn mạng.
