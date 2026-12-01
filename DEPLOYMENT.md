# Triển khai SmartMart AI: Vercel, Render và Azure SQL

Tài liệu này chuẩn bị deployment, không khẳng định ứng dụng đã được deploy.
Tài khoản Vercel, Render, Azure, domain, credentials và dữ liệu nguồn chưa được
cấu hình trong môi trường phát triển này.

## 1. Kiến trúc đã kiểm tra

- Frontend tĩnh: `frontend/` (HTML, CSS, JavaScript).
- FastAPI: `backend/app/main.py`; dependencies: `backend/requirements.txt`;
  cấu hình: `backend/app/config.py`; SQLAlchemy/pyodbc: `backend/app/database.py`.
- Docker backend cài Microsoft ODBC Driver 18 và bind vào cổng `PORT` do Render
  cấp; SQLite fallback bị tắt trong production.
- Frontend gọi các đường dẫn tương đối `/api/...` khi public. `vercel.json` proxy
  chúng tới Render nên browser không cần URL localhost hoặc CORS cross-origin.
- CORS backend chỉ nhận HTTPS origins có trong `CORS_ALLOWED_ORIGINS`. HTTP
  localhost chỉ được thêm khi `DEBUG=true`.
- SQL Server connection được tạo từ `DATABASE_URL` qua
  `mssql+pyodbc://...`; lỗi kết nối không được thay bằng SQLite ở production.

Các API chính:

| Method | Path | Mục đích |
|---|---|---|
| GET | `/api/health` | Health và trạng thái SQL/Gemini |
| GET | `/api/categories`, `/api/filters` | Danh mục và bộ lọc |
| GET | `/api/products`, `/api/products/search` | Tìm kiếm sản phẩm |
| GET | `/api/products/{id}`, `/api/products/{id}/image`, `/api/products/default-image` | Chi tiết/ảnh sản phẩm |
| GET | `/api/products/{id}/recipes` | Công thức theo sản phẩm |
| GET | `/api/recipe-ingredient-image` | Ảnh nguyên liệu |
| GET | `/api/recipes/images/default`, `/api/recipes/images/{id}`, `/api/recipes/images/{id}/status` | Ảnh món ăn |
| POST | `/api/chat`, `/api/chat/stream` | Chat đồng bộ và streaming |
| POST | `/api/chat/session` | Tạo/lưu session hội thoại |
| GET | `/api/chat/session/{id}` | Khôi phục hội thoại |
| POST | `/api/chat/recommendations/displayed` | Ghi nhận sản phẩm đã đề xuất |
| POST | `/api/chat/search-by-image` | Upload ảnh để tìm sản phẩm |
| GET | `/api/chat/search-by-image/{id}` | Đọc kết quả tìm ảnh |
| POST | `/api/visual-search/feedback` | Gửi feedback tìm ảnh |
| GET | `/api/admin/performance`, `/api/admin/gemini/status`, `/api/admin/visual-search/status`, `/api/admin/visual-search/errors` | Thông tin quản trị; cần `ADMIN_API_TOKEN` |
| POST | `/api/admin/visual-search/sync`, `/api/admin/visual-search/retry-failed`, `/api/admin/sync-embeddings`, `/api/admin/rebuild-index` | Tác vụ quản trị; cần `ADMIN_API_TOKEN` |

`database/create_database.sql` mô tả các bảng nền `DanhMuc`, `SanPham`,
`SanPhamAnh` và các bảng `AI_*` cho alias, tìm kiếm, embedding, knowledge, hội
thoại/tin nhắn, summary, feedback, tồn kho và lịch sử giá. Các migration có trong
repository gồm `database/migrations/002_product_recipes.sql` (công thức),
`003_product_knowledge.sql` (knowledge sản phẩm và `ChiTietSanPham`) và
`004_chat_history_session.sql` (`SessionKey` cho hội thoại). Không chạy các file
tạo/migration lên database đang có chỉ để deploy; xem mục migration bên dưới.

Schema được version-control không định nghĩa bảng tài khoản người dùng riêng.
`AI_Conversation.CustomerKey` chỉ là khóa tùy chọn. Nếu SQL Server đang chạy có
bảng tài khoản tùy chỉnh ngoài repository, xuất nguyên database để giữ các bảng
đó; ứng dụng hiện tại không cung cấp luồng đăng nhập/tài khoản.

### Ảnh và dữ liệu ngoài Git

Ứng dụng phục vụ ảnh sản phẩm từ file local trong
`backend/static/Images/Products/`; `SanPham.Anh` và
`SanPhamAnh.DuongDanAnhDataset` là đường dẫn file, không phải URL công khai.
Code hiện tại không import ảnh từ cột SQL binary legacy nếu cơ sở dữ liệu có
cột như vậy. Ảnh sản phẩm không được commit cùng mã nguồn. Vì vậy BACPAC không
mang theo các file ảnh và deploy chỉ với repository sẽ hiển thị placeholder nếu
chưa cung cấp lại ảnh.

Upload ảnh tìm sản phẩm được xử lý trong request; tuy nhiên model/FAISS cần ảnh
danh mục để tạo index. Ảnh món ăn do Gemini sinh được lưu trên filesystem.
Render Free dùng filesystem tạm: ảnh, cache/index cục bộ có thể mất khi service
ngủ, restart hoặc deploy lại. Gói Free cũng có giới hạn RAM/CPU; Torch,
OpenCLIP, FAISS và tải model có thể vượt khả năng service hoặc gây OOM. Để giữ
ảnh lâu dài cần persistent storage (Render paid disk) hoặc bổ sung/tích hợp
object storage và sửa code đọc ảnh/index theo storage đó. Không chạy
thay đổi schema chỉ để né giới hạn này khi chưa backup và xác nhận kế hoạch.

## 2. Vercel (frontend)

`vercel.json` đặt output directory là `frontend/` và proxy `/api/*` tới
`https://smartmart-ai-api.onrender.com/api/*`.

1. Import repository `manhtruong-web/smartmart-ai` vào Vercel.
2. Với project đã có Production Branch là `main`, push branch
   `deploy/prepare-production` sẽ tạo Preview Deployment; Root Directory là
   repository root (không đổi thành `frontend`), Framework Preset `Other`. Giữ
   output directory theo `vercel.json`.
3. Vercel không cần API key hay database credentials; API được proxy qua Render.
   Preview URL có thể bị giới hạn bởi Deployment Protection. Kiểm tra quyền
   truy cập bằng cửa sổ riêng tư trước khi chia sẻ; không tắt bảo vệ Production
   để mở Preview.
4. Sau khi tạo Render service, kiểm tra URL thật của nó. Nếu khác
   `https://smartmart-ai-api.onrender.com`, sửa destination trong
   `vercel.json` rồi deploy lại.
5. Nếu Vercel cấp domain khác `https://smartmart-ai.vercel.app`, cập nhật
   `CORS_ALLOWED_ORIGINS` trên Render, ví dụ thêm custom domain theo dạng
   `https://shop.example.com` (không có dấu `/` cuối).

**Lưu ý:** deployment đầu tiên của một Vercel project mới luôn được đánh dấu
Production, kể cả khi chọn branch review. Nếu cần Preview để kiểm thử an toàn,
dùng project hiện có có Production Branch là `main`; nếu tạo project mới, xem
kỹ branch/domain trước khi xác nhận lần deploy đầu.

Để có production domain trước khi merge `main`, cần chủ động cấu hình
`deploy/prepare-production` làm Production Branch hoặc promote deployment sau
khi đã kiểm tra API/database. Đây là thay đổi trong Vercel Dashboard, không tự
thực hiện ở bước Preview; sau này nếu chuyển production về `main`, phải đổi cấu
hình branch tương ứng.

## 3. Render (backend)

`render.yaml` tạo Blueprint web service `smartmart-ai-api`, Docker runtime,
region Singapore, health check `/api/health`, branch
`deploy/prepare-production`. Blueprint chọn Free để thử nghiệm; xem giới hạn
quan trọng ở mục chi phí.

1. Kết nối tài khoản GitHub với Render và cấp quyền đọc repository.
2. Chọn **New > Blueprint**, repository `manhtruong-web/smartmart-ai`, branch
   `deploy/prepare-production`, xác nhận `render.yaml`.
3. Render sẽ yêu cầu `DATABASE_URL` và `GEMINI_API_KEY`; nhập trong Dashboard
   Secrets, không đưa vào Git. `ADMIN_API_TOKEN` được Render tạo tự động.
4. Kiểm tra `CORS_ALLOWED_ORIGINS` đúng domain Vercel, sau đó deploy Blueprint.
5. Mở `https://<render-service>.onrender.com/api/health`. Chỉ coi database sẵn
   sàng khi JSON có `database.status` là `connected` và
   `database.using_fallback` là `false`.
6. Trên Render, mở service **Connect > Outbound** và thêm các CIDR outbound IP
   của service vào firewall Azure SQL. Không mở firewall database cho toàn bộ
   Internet.

Không có lệnh migration tự chạy trong Blueprint. Render cấp `PORT` (thường là
10000); Docker command dùng giá trị đó và lắng nghe `0.0.0.0`.
Sau khi branch này được duyệt và merge, đổi service branch trong `render.yaml`
thành `main` trong một thay đổi được review riêng; lần triển khai hiện tại không
đụng tới `main`.

## 4. Azure SQL và chuyển dữ liệu từ SQL Server Express

Azure SQL Database là dịch vụ database đích; không tạo một database rỗng rồi
trỏ ứng dụng vào đó nếu cần giữ catalog/hội thoại. Không xóa database cũ, không
chạy `database/create_database.sql` lên database đang hoạt động và không ghi
đè database Azure đã có dữ liệu.

### Chuẩn bị và đánh giá tương thích

1. Trong SSMS, tạo full backup `.bak` của `SmartMartAI`; lưu ngoài repository ở
   nơi riêng tư. Dừng thao tác ghi trong thời gian xuất cuối cùng để có bản dữ
   liệu nhất quán.
2. Chạy Microsoft Data Migration Assistant (DMA) để đánh giá tương thích
   SQL Server Express → Azure SQL Database. Xử lý các cảnh báo trước khi cutover.
3. Xuất BACPAC từ SQL Express bằng SSMS **Tasks > Export Data-tier
   Application** hoặc SqlPackage. Ví dụ Windows (điều chỉnh instance/path):

   ```powershell
   SqlPackage /Action:Export /SourceConnectionString:"Data Source=.\SQLEXPRESS;Initial Catalog=SmartMartAI;Integrated Security=True;Encrypt=False;TrustServerCertificate=True" /TargetFile:"C:\SecureBackups\SmartMartAI.bacpac"
   ```

4. Tạo Azure SQL logical server và database tên `SmartMartAI` trong cùng region
   gần Render nếu có thể. Dùng SQL authentication hoặc Microsoft Entra theo
   chính sách tổ chức; không dùng chung admin password cho ứng dụng.
5. Import BACPAC vào **database Azure mới** bằng SSMS/Portal hoặc SqlPackage.
   Không import đè lên database khác. BACPAC mang schema và dữ liệu database;
   file ảnh local không nằm trong BACPAC.
6. Kiểm tra số dòng từng bảng nguồn/đích, khóa identity, quan hệ khóa ngoại,
   giá/tồn kho/sản phẩm, `AI_Conversation`, `AI_ChatMessage` và các bảng dữ
   liệu bổ sung. Kiểm tra một số hội thoại/ảnh thực tế. Chỉ chuyển ứng dụng
   sang Azure sau khi kết quả khớp.
7. Thêm firewall rule cho IP quản trị tạm thời và CIDR outbound của Render.
   Dùng chế độ Selected networks; không bật truy cập tùy tiện từ mọi IP.
8. Giữ nguyên SQL Express và `.bak` cho rollback. Chỉ cho phép ghi vào một
   database tại một thời điểm; sau cutover kiểm tra lại các lượt ghi mới trước
   khi dừng máy cũ.

Ví dụ `DATABASE_URL` cho Driver 18 (thay placeholder; URL-encode password nếu
có ký tự đặc biệt):

```text
mssql+pyodbc://<sql-user>:<url-encoded-password>@<server>.database.windows.net:1433/SmartMartAI?driver=ODBC+Driver+18+for+SQL+Server&Encrypt=yes&TrustServerCertificate=no&Connection+Timeout=30
```

Với database lớn hoặc BACPAC không tương thích, dùng Azure Database Migration
Service hoặc quy trình migration online/offline đã được DBA đánh giá; không
chuyển dữ liệu bằng cách sửa schema tùy tiện. Azure SQL Database Free tier có
100,000 vCore-seconds, 32 GB data và 32 GB backup mỗi tháng, nhưng Microsoft
không cho restore/convert database hiện có vào Free tier. Vì vậy không dùng nó
làm đích trực tiếp nếu phải giữ database SQL Express hiện tại.

Để giữ nguyên dữ liệu với chi phí thấp, lấy trước kích thước database và so sánh
giá theo region trong Azure Pricing Calculator. Nếu database không quá 2 GB và
thử tải đạt, Azure SQL Basic DTU là mức provisioned nhỏ nhất (5 DTU); giới hạn
compute/connection thấp nên không mặc định phù hợp production. Với traffic thưa,
so sánh General Purpose serverless ở mức vCore thấp và auto-pause: compute có
thể về 0 khi pause, nhưng vẫn tính storage/backup và lần truy cập đầu có độ trễ
resume. Import BACPAC vào database mới ở tier phù hợp, giữ SQL Express làm
rollback, rồi chỉ chuyển `DATABASE_URL` sau khi đối chiếu dữ liệu. Không thể
chốt loại rẻ nhất nếu chưa biết kích thước DB, traffic, region và quota.

## 5. Environment Variables

| Biến | Nơi cấu hình | Bắt buộc / ghi chú |
|---|---|---|
| `DATABASE_URL` | Render Secret | Bắt buộc; Azure SQL + ODBC Driver 18, TLS |
| `GEMINI_API_KEY` | Render Secret | Bắt buộc nếu bật Gemini |
| `ADMIN_API_TOKEN` | Render Secret | Bảo vệ admin APIs; Blueprint sinh giá trị |
| `CORS_ALLOWED_ORIGINS` | Render | HTTPS domain Vercel chính xác; phân cách nhiều origin bằng dấu phẩy |
| `DEBUG` | Render | `false` |
| `DATABASE_ALLOW_SQLITE_FALLBACK` | Render | `false`; không bật trên production |
| `DATABASE_CONNECT_TIMEOUT_SECONDS` | Render, tùy chọn | Timeout mở kết nối |
| `DATABASE_QUERY_TIMEOUT_SECONDS` | Render, tùy chọn | Timeout truy vấn |
| `DATABASE_POOL_SIZE`, `DATABASE_MAX_OVERFLOW` | Render, tùy chọn | Blueprint giới hạn tối đa 3 kết nối để tương thích Azure SQL Basic; điều chỉnh theo tier và số instance |
| `FAISS_INDEX_DIR` | Render Blueprint/Docker | `/app/data/faiss_index`; đường dẫn ghi được trong container, nhưng ephemeral trên Free |
| `GEMINI_API_KEYS`, `GEMINI_API_KEY_1...` | Render, tùy chọn | Danh sách key; biến danh sách dùng dấu phẩy; vẫn là secret |
| `GEMINI_PRIMARY_KEY` | Render, tùy chọn | Chọn biến key chính |
| `GEMINI_MODEL`, `GEMINI_VISION_MODEL`, `GEMINI_RECIPE_MODEL`, `GEMINI_IMAGE_MODEL` | Render, tùy chọn | Mặc định lấy từ `config.py` |
| `VISUAL_SEARCH_VISION_ENABLED` | Render, tùy chọn | Cho phép gửi ảnh tới Gemini Vision |
| `WEB_SEARCH_API_KEY`, `WEB_SEARCH_CX` | Render, tùy chọn | Chỉ khi chọn provider cần key |
| `DATASET_DIR` | Render, tùy chọn | Cần cung cấp dataset nếu các đường dẫn ảnh trong SQL trỏ vào dataset đó |
| `PORT` | Render tự cấp | Không tự đặt cổng cố định trên Render |

Các biến Gemini timeout/retry/quota, web search, allowed image types và giới hạn
upload có trong `backend/.env.example`. Vercel không cần Environment Variables
trong cấu hình proxy hiện tại. Không lưu secrets ở Vercel vì frontend là static
site và mọi biến client-side đều có thể bị công khai.

## 6. Kiểm tra sau khi cấu hình

1. Backend: gọi `GET https://<render-service>.onrender.com/api/health`, xác nhận
   `status=ok`, `database.status=connected`, `using_fallback=false`.
2. Frontend: gọi `https://<vercel-domain>/api/health`; response phải đi qua
   rewrite và giống backend.
3. Catalog: mở trang, tìm một sản phẩm, kiểm tra giá/tồn kho từ Azure SQL.
4. Chat: gửi câu hỏi sản phẩm; xác nhận Gemini thành công và tạo bản ghi trong
   `AI_Conversation`/`AI_ChatMessage`. Trạng thái Gemini có thể `unknown` trước
   request thật.
5. Hội thoại: tải lại trang và kiểm tra session/history được khôi phục.
6. Ảnh: POST một ảnh JPEG/PNG/WebP nhỏ tới
   `/api/chat/search-by-image`; xác nhận sản phẩm khớp và ảnh catalog có thể
   tải. Chức năng đầy đủ cần asset ảnh và index sẵn sàng.
7. Admin: kiểm tra endpoint cần token bằng `X-Admin-Token`; không đưa token vào
   frontend static hoặc URL.
8. Kiểm tra Render logs không có lỗi ODBC, SQL firewall, thiếu migration, model
   download hoặc OOM. Thử lại sau khi service Free ngủ để biết độ trễ cold start.

## 7. Kiểm thử cục bộ và lệnh

```powershell
python -m unittest tests.test_deployment_config tests.test_visual_search tests.test_image_search -v
node --check frontend\app.js
node --check frontend\visual-search-admin.js
```

Sau khi cập nhật cấu hình cần triển khai:

```powershell
git status --short
git diff --check
git remote -v
```

Sau khi rà soát diff, commit các file triển khai trên một worktree/branch sạch
được tạo từ `main`, rồi push bằng remote đã xác minh trỏ chính xác tới
`https://github.com/manhtruong-web/smartmart-ai`. Tên remote có thể khác giữa
các máy; không mặc định `origin` là repository đích. Không add `.env`, database
backup hay ảnh sản phẩm.

## 8. Giới hạn và xử lý lỗi

- **CORS block:** kiểm tra Origin chính xác, HTTPS, không có slash cuối; cập nhật
  `CORS_ALLOWED_ORIGINS` rồi restart Render. Không đặt `*`.
- **Vercel 404/502:** xác nhận `vercel.json` ở repository root, output directory
  `frontend`, Render service URL trong rewrite và Render deploy đang healthy.
- **Render không nhận request:** kiểm tra container bind `0.0.0.0:$PORT`; không
  cố định port 8000 trên Render.
- **SQL timeout/login failed:** kiểm tra Azure firewall/CIDR Render, database
  name, username, password URL-encoding, ODBC Driver 18, TLS flags và
  `DATABASE_URL`. Không mở firewall cho toàn Internet.
- **SQLite hoặc catalog rỗng:** production phải có Azure SQL `DATABASE_URL`;
  giữ `DEBUG=false` và `DATABASE_ALLOW_SQLITE_FALLBACK=false`.
- **Ảnh placeholder/no indexed products:** cung cấp ảnh ở storage mà app truy
  cập được, giữ nguyên các đường dẫn `SanPham.Anh`, tạo lại FAISS index. Docker
  đặt cache/index ở `/app/data/faiss_index` để tránh ghi vào `/faiss_index` ở
  filesystem root; Render Free vẫn làm mất cache/index sau restart.
- **Lịch sử chat lỗi:** xác nhận migrations cần thiết đã có, đặc biệt cột
  `AI_Conversation.SessionKey`, và kiểm tra quyền ghi vào `AI_Conversation` /
  `AI_ChatMessage`.
- **Gemini unavailable/429:** kiểm tra secret `GEMINI_API_KEY`, model được tài
  khoản hỗ trợ, quota và Render outbound access. Không in key trong logs.
- **Render free chậm, restart hoặc OOM:** service ngủ sau 15 phút không có
  request, thường mất khoảng một phút để thức dậy, filesystem tạm và không có
  persistent disk. Render cũng cảnh báo Free không dành cho production và có
  thể suspend service phát sinh nhiều outbound traffic. Không dùng cho dữ liệu
  cần lưu bền vững, model ảnh nặng hoặc production cần SLA.
- **Azure SQL free tier:** kiểm tra quota, eligibility và chi phí trước khi
  import; khi vượt quota có thể pause hoặc phát sinh phí tùy lựa chọn.
- **Azure SQL Basic connection limit:** Basic chỉ cho tối đa 3 external
  connections/database; Blueprint giới hạn pool tổng cộng 3. Nếu scale số
  instance hoặc chọn cấu hình khác, tính tổng connections của tất cả instance
  trước khi tăng pool.

## Tham khảo chính thức

- [Vercel rewrites](https://vercel.com/docs/routing/rewrites) và
  [vercel.json](https://vercel.com/docs/project-configuration/vercel-json).
- [Render Blueprint specification](https://render.com/docs/blueprint-spec),
  [port binding](https://render.com/docs/web-services#port-binding),
  [free instance limitations](https://render.com/docs/free) và
  [outbound IP ranges](https://render.com/docs/outbound-ip-addresses).
- [Microsoft: export database to BACPAC](https://learn.microsoft.com/en-us/azure/azure-sql/database/database-export?view=azuresql)
  và [Azure SQL free tier](https://learn.microsoft.com/en-us/azure/azure-sql/database/free-tier?view=azuresql),
  [Basic DTU limits](https://learn.microsoft.com/en-us/azure/azure-sql/database/resource-limits-dtu-single-databases?view=azuresql),
  [serverless compute](https://learn.microsoft.com/en-us/azure/azure-sql/database/serverless-tier-overview?view=azuresql).
- [Vercel Preview/Production environments and first deployment](https://vercel.com/docs/deployments/environments).
