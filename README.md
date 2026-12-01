# SmartMart AI

Website siêu thị tích hợp chatbot AI tiếng Việt và tìm kiếm sản phẩm bằng hình ảnh.

SmartMart AI Shopping Assistant hỗ trợ hội thoại, gợi ý theo tồn kho và kiểm
soát không bịa dữ liệu.

## Chức năng chính

- Chatbot tiếng Việt dùng Gemini, có fallback truy vấn SQL khi Gemini không khả dụng.
- Tìm kiếm sản phẩm theo từ khóa, giá, danh mục và tồn kho trên SQL Server.
- Tìm sản phẩm tương tự bằng ảnh với OpenCLIP/FAISS; Gemini Vision là tùy chọn.
- Tư vấn món ăn và tạo công thức AI có cấu trúc độc lập với kho công thức đã duyệt;
  công thức mới hiển thị ngay trong hội thoại dưới dạng gợi ý tham khảo.
- Giao diện quản trị để đồng bộ chỉ mục ảnh, được bảo vệ bằng token quản trị.

## Cấu trúc dự án

- `backend/app/`: API FastAPI, truy vấn SQL, chatbot, tìm ảnh và công thức.
- `backend/static/`: thư mục ảnh sản phẩm cục bộ; ảnh danh mục không được đóng gói trong Git.
- `database/`: schema cơ sở dữ liệu và migration.
- `frontend/`: giao diện HTML/CSS/JavaScript thuần.
- `scripts/`: công cụ đồng bộ ảnh, đánh giá tìm kiếm và tạo công thức.
- `tests/`: kiểm thử backend và tìm kiếm ảnh.

## Yêu cầu môi trường

- Windows 10/11 hoặc Linux/macOS; Python 3.11 hoặc 3.12.
- SQL Server truy cập được từ máy chạy backend và Microsoft ODBC Driver 17/18.
- Gemini API key nếu muốn bật trả lời Gemini; chức năng SQL vẫn có fallback.
- Node.js không bắt buộc để chạy frontend.

## Cài đặt và chạy nhanh

Clone repository, tạo môi trường Python và cài dependencies:

```powershell
git clone https://github.com/manhtruong-web/smartmart-ai.git
cd smartmart-ai
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -r backend\requirements.txt
Copy-Item backend\.env.example backend\.env
```

Sau khi cập nhật cấu hình trong `backend/.env`, chạy backend từ thư mục gốc:

```powershell
python -m uvicorn app.main:app --app-dir backend --host 127.0.0.1 --port 8010 --reload
```

Mở terminal thứ hai tại thư mục gốc để chạy frontend:

```powershell
python -m http.server 5500 --directory frontend
```

Truy cập `http://127.0.0.1:5500`; API mặc định ở `http://127.0.0.1:8010`.
Kiểm tra backend tại `http://127.0.0.1:8010/api/health`.
Phản hồi health giữ trường `chat_ai_configured` để tương thích, đồng thời báo
trạng thái database và trạng thái Gemini gần nhất. Health không gọi Gemini trực
tiếp: Gemini chỉ được đánh dấu `available` sau khi một lần sinh nội dung thực
tế thành công; trước đó trạng thái là `unknown`.

### Triển khai bằng Docker Compose

Docker Compose chạy API và frontend phía sau Nginx; SQL Server vẫn là dịch vụ
bên ngoài. Tạo `backend/.env` từ `backend/.env.example`, đặt `DATABASE_URL`,
Gemini key và các biến bí mật trực tiếp trên máy triển khai, sau đó chạy từ thư
mục gốc:

```powershell
Copy-Item backend\.env.example backend\.env
docker compose up --build -d
```

Mở `http://localhost:8080`; kiểm tra API tại
`http://localhost:8080/api/health`. Giao diện dùng API cùng origin ở môi trường
triển khai; khi chạy frontend trên cổng phát triển 5500, API mặc định là cổng
8010. Có thể đặt `window.SMARTMART_API_BASE` trước `app.js` để chỉ định URL API
khác. Không đưa `backend/.env` vào image hoặc Git. Gắn dữ liệu ảnh, dataset,
index FAISS và hồ sơ sản phẩm đã xác minh từ môi trường triển khai; các dữ liệu
này không được đóng gói trong repository.

Hướng dẫn triển khai frontend Vercel, backend Render, cấu hình Azure SQL,
Environment Variables và giới hạn lưu trữ xem tại [DEPLOYMENT.md](DEPLOYMENT.md).

### Cấu hình database và Gemini

Các biến `DATABASE_CONNECT_TIMEOUT_SECONDS`, `DATABASE_POOL_SIZE`,
`DATABASE_MAX_OVERFLOW`, `DATABASE_POOL_TIMEOUT_SECONDS` và
`DATABASE_POOL_RECYCLE_SECONDS` điều khiển thời gian chờ kết nối và connection
pool. Mặc định ứng dụng không khởi động bằng SQLite khi SQL Server lỗi hoặc
`DATABASE_URL` chưa được cấu hình. Chỉ bật catalog SQLite ngoại tuyến trong môi
trường phát triển bằng cả `DEBUG=true` và
`DATABASE_ALLOW_SQLITE_FALLBACK=true`; không bật tùy chọn này trong production.

Trong `backend/.env`, đặt `DATABASE_URL` theo SQLAlchemy/pyodbc. Giữ thông tin
đăng nhập thật trong `backend/.env` (đã được Git ignore), mã hóa URL các ký tự
đặc biệt, và kiểm tra `backend/.env.example` chỉ chứa placeholder trước khi
commit.

Đặt `GEMINI_API_KEY` bằng key được cấp riêng. `GEMINI_MODEL` mặc định là
`gemini-3.8-flash`; có thể đổi theo model khả dụng cho tài khoản. Không cần OpenAI key.
`GEMINI_USE_ENVIRONMENT_PROXY` mặc định là `false` để tránh kế thừa proxy hệ
thống không khả dụng; đặt `true` khi môi trường triển khai có proxy đang hoạt động.
`VISUAL_SEARCH_VISION_ENABLED` mặc định là `false`; bật chỉ khi chấp thuận gửi
ảnh đã resize tới Gemini Vision.

Để đọc số liệu độ trễ theo cửa sổ mẫu trong bộ nhớ, cấu hình
`ADMIN_API_TOKEN`, khởi động lại backend, rồi gọi
`GET /api/admin/performance` kèm header `X-Admin-Token`. Endpoint trả thống kê
average/P50/P95 cho request HTTP, truy vấn database, tìm kiếm, chatbot, embedding,
truy xuất/rerank ảnh và AI API khi các đường xử lý đó được sử dụng. Các mẫu được
giới hạn theo metric và mất khi tiến trình khởi động lại.

Có thể cấu hình `GEMINI_API_KEYS=key_1,key_2,key_3` hoặc các biến
`GEMINI_API_KEY_1`, `GEMINI_API_KEY_2`, ...; `GEMINI_API_KEY` cũ vẫn được hỗ
trợ. Chọn key ưu tiên bằng `GEMINI_PRIMARY_KEY` (tên biến hoặc số thứ tự).
Lỗi xác thực 401/403 đánh dấu key đó không hợp lệ và chuyển sang key kế tiếp.
Lỗi quota/rate-limit 429 đặt cooldown riêng cho key bị giới hạn rồi thử từng
key còn lại tối đa một lần trong request hiện tại. Nếu tất cả key đều bị giới
hạn, chatbot trả lỗi quota có thời gian chờ; các key thuộc cùng Cloud project
có thể dùng chung quota nên đổi key không vượt được giới hạn cấp project.

Lỗi 5xx/504 và timeout được retry hữu hạn trên cùng key với exponential
backoff/jitter và tôn trọng `Retry-After`; chúng không kích hoạt failover vì
không chứng minh key bị lỗi. Retry timeout có thể tạo request sinh trùng nếu
phản hồi lần trước bị mất. Lỗi model/request như 400/404 không đổi key. Mặc định
mỗi lần gọi có timeout 30 giây cho chat và 45 giây cho công thức; tổng ngân sách
lần lượt là 90/95 giây, tối đa một lần retry, hai request Gemini đồng thời và
chờ hàng đợi tối đa 3 giây. Log và trạng thái chỉ ghi nhãn key, không ghi giá trị
key hoặc prompt. Xem key đang hoạt động gần nhất tại
`GET /api/admin/gemini/status` sau khi cấu hình `ADMIN_API_TOKEN`. Khởi động lại
backend sau khi đổi key hoặc danh sách key.

Với database `SmartMartAI` đã có dữ liệu, không chạy lại
`database/create_database.sql`. Xác minh migration `002_product_recipes.sql`
đã được áp dụng nếu cần công thức; sau đó sao lưu database và chạy
`database/migrations/003_product_knowledge.sql` trong đúng database.
Migration 003 chỉ thêm hồ sơ cho sản phẩm chưa có hồ sơ;
không thay đổi dữ liệu catalog. Mô tả `dbo.SanPham.MoTa` được sao chép nguyên văn
vào hồ sơ mới với nguồn được ghi rõ. Các thuộc tính khác chỉ được Gemini sử dụng
khi trường nằm trong `TruongDaXacMinhJson` và có nguồn tham chiếu tương ứng trong
`NguonDuLieuJson`; cập nhật chúng từ nhãn/tài liệu có thể kiểm chứng, không điền
suy đoán. Không dùng `SanPham.HanSuDung` từ seed làm hạn sử dụng chính thức của
lô hàng. Bộ 100 câu hỏi kiểm thử nằm ở
`backend/knowledge/product_knowledge_test_questions.json`; hiện chưa đánh dấu
chúng là kết quả chạy chatbot.

Có thể nạp các tệp sản phẩm JSON/CSV vào hồ sơ chi tiết bằng `MaSP`:

```powershell
python scripts\import_products_knowledge.py --file "C:\path\products.json" --csv "C:\path\details.csv"
python scripts\import_products_knowledge.py --file "C:\path\products.json" --csv "C:\path\details.csv" --apply
```

Lệnh đầu chỉ kiểm tra trước; thêm `--apply` để ghi vào `dbo.ChiTietSanPham`.
Lệnh yêu cầu đủ mã sản phẩm và tên khớp catalog, chỉ điền trường chi tiết còn
trống, không thay đổi giá, tồn kho, ảnh hay hạn lô trong catalog. Nội dung từ
các tệp này được lưu là ghi chú chưa xác minh; Gemini chỉ được trích dẫn chúng
kèm cảnh báo, không coi trạng thái xác minh tổng quát của tệp là xác minh theo
từng trường.

Các bản nháp biên tập lấy đúng 200 bản ghi catalog, luôn `unverified_draft` và
không được chatbot đọc, nằm ở `backend/knowledge/product_knowledge_drafts.json`.
Tạo lại bằng `python scripts\generate_product_knowledge_drafts.py`; script từ
chối ghi đè file đã có nếu không truyền `--overwrite`.

Kết nối database được cấp quyền và nạp catalog riêng trước khi kiểm tra các chức
năng sản phẩm; không coi dữ liệu seed là thông tin xác minh của nhà sản xuất.

Ảnh sản phẩm, dữ liệu catalog đã xuất, index FAISS, dataset, bản sao lưu database
và file `.env` không được đưa lên GitHub. Cần đặt ảnh sản phẩm có quyền sử dụng
trong `backend/static/Images/Products/` theo đường dẫn trong SQL Server; chỉ mục
ảnh có thể được tạo lại từ dữ liệu của môi trường triển khai.

### Chạy kiểm thử

```powershell
python -m unittest tests.test_core tests.test_api tests.test_recipes tests.test_visual_search tests.test_product_knowledge tests.test_product_knowledge_drafts -v
node --check frontend\app.js
```

### Xử lý lỗi thường gặp

- **Không kết nối được SQL Server:** kiểm tra dịch vụ/host, cổng, quyền tài khoản,
  ODBC Driver và định dạng `DATABASE_URL`.
- **Chatbot chỉ dùng câu trả lời dự phòng:** kiểm tra `GEMINI_API_KEY`, model và
  khả năng truy cập Google Gemini API; các truy vấn SQL vẫn có thể hoạt động.
- **Không thấy ảnh sản phẩm:** kiểm tra đường dẫn `SanPham.Anh`, file ảnh cục bộ
  và quyền đọc thư mục `backend/static`.
- **Frontend không gọi được API:** chạy cả hai server trên đúng cổng và kiểm tra
  lỗi trong Console của trình duyệt.

## Tạo index dataset (tùy chọn)

Từ thư mục gốc dự án:

```bash
chmod +x scripts/download_dataset.sh
./scripts/download_dataset.sh
python scripts/dataset_reader.py
```

Lệnh đọc sẽ báo số ảnh của `train`, `val`, `test` và số lớp trong `classes.csv`.
Mỗi dòng split chính thức có đường dẫn ảnh, nhãn fine-grained và nhãn coarse-grained.

Cài dependency backend rồi tạo index chỉ từ tập train:

```bash
python -m venv .venv
source .venv/bin/activate       # Windows: .venv\Scripts\activate
pip install -r backend/requirements.txt
python scripts/build_index.py
```

Mô hình ResNet18 pretrained được dùng để trích xuất vector 512 chiều, chuẩn hóa
L2 và lưu bằng `faiss.IndexFlatIP` (inner product tương đương cosine similarity
sau chuẩn hóa). Tập validation/test không được đưa vào index.

Đánh giá truy hồi trên tập test:

```bash
python scripts/evaluate.py
```

## Chạy FastAPI

Sao chép `backend/.env.example` thành `backend/.env`, điền `DATABASE_URL` và
`GEMINI_API_KEY` nếu muốn bật chatbot Gemini. Sau đó:

```bash
cd backend
uvicorn app.main:app --reload
```

Mở `frontend/index.html` bằng trình duyệt. Nếu trình duyệt chặn gọi API từ
file cục bộ, chạy `python -m http.server 5500 --directory frontend` rồi mở
`http://localhost:5500`.

### Hình ảnh sản phẩm

`dbo.SanPham.Anh` lưu đường dẫn tương đối trong thư mục `backend/static` (ví dụ
`Images/Products/sua-dutch-lady.jpg`). API danh sách và chi tiết trả trường
`Anh` dưới dạng `/api/products/{MaSP}/image`; endpoint này chỉ phục vụ JPG,
JPEG, PNG và WebP nằm trong thư mục ảnh cho phép. Dấu `/` và `\` đều được hỗ
trợ, còn đường dẫn ngoài thư mục bị từ chối. Ảnh hiển thị chỉ lấy từ đúng
đường dẫn file lưu cho sản phẩm trong SQL Server; nếu ảnh trống, không tồn tại
hoặc không hợp lệ, API trả placeholder và không thay bằng ảnh dataset. Dataset
không được dùng làm ảnh sản phẩm hoặc nguồn embedding thay thế. API trả
`X-Image-Source` là `product` hoặc `placeholder`; frontend gắn phiên bản vào URL
ảnh để tránh dùng lại ảnh cũ từ cache.

### Tìm kiếm sản phẩm bằng ảnh

Ảnh được kiểm tra và xem trước trong khung chat; chọn ảnh không gửi request.
Khách có thể gửi kèm câu hỏi hoặc chỉ gửi ảnh. Nếu API lỗi, ảnh và nội dung
được giữ lại để thử lại; chỉ xóa preview sau khi tìm kiếm thành công.

`POST /api/chat/search-by-image` đọc ảnh tải lên trong bộ nhớ, kiểm tra định dạng
JPG/JPEG/PNG/WebP, giới hạn dung lượng 8 MB, 20 megapixel và thu nhỏ ảnh đầu vào
trước khi suy luận. SQL Server vẫn là nguồn duy nhất về tên, danh mục, thương
hiệu, giá và tồn kho. Ảnh tải lên chỉ được xử lý trong bộ nhớ; ảnh sản phẩm được
lập chỉ mục phải resolve tới file thực trong `backend/static`. Không thay ảnh
SQL bằng ảnh dataset và không thay đổi bảng sản phẩm.

OpenCLIP `ViT-B-32` (`laion2b_s34b_b79k`) tạo embedding ảnh-văn bản 512 chiều.
FAISS kết hợp truy hồi ảnh, truy hồi văn bản sản phẩm và metadata; ResNet18 hiện
có được dùng làm tín hiệu hình ảnh phụ, không phải tiêu chí kết luận duy nhất.
Ứng viên phải đạt điểm liên quan kết hợp tối thiểu 0,30; ảnh tổng hợp không giống
sản phẩm đã bị loại trong kiểm thử hồi quy.
Cache tại `faiss_index/visual_product_embeddings.json` lưu embedding theo hash
nội dung ảnh, embedding metadata theo hash văn bản, dấu thời gian và lỗi xử lý.
Các ảnh trùng nội dung dùng chung một vector; nhiều ảnh cùng sản phẩm được đọc
từ `SanPham.Anh` và các đường dẫn ảnh hợp lệ trong `SanPhamAnh`. Giá và tồn kho
được đọc lại trực tiếp từ SQL Server khi trả kết quả.

Khi tìm thấy sản phẩm, backend gửi tối đa 10 kết quả đã xác thực từ SQL Server
cùng lịch sử liên quan và ý định hội thoại tới Gemini để tư vấn; Gemini không
thay thế bước tìm kiếm và không được tự tạo tên, giá hoặc tồn kho. Khi khách chọn
một sản phẩm, frontend ưu tiên mã sản phẩm đó cho các câu hỏi tiếp nối; giá và
tồn kho được truy vấn lại từ SQL Server.

Gemini Vision dùng cho OCR/nhận diện nhiều vật thể là tùy chọn và tắt mặc định.
Chỉ bật `VISUAL_SEARCH_VISION_ENABLED=true` nếu chấp thuận gửi ảnh đã resize tới
Google; không bật thì OpenCLIP, ResNet và metadata vẫn hoạt động cục bộ, nhưng
OCR/nhận diện vật thể riêng biệt có thể hạn chế hơn. Ảnh người dùng không được
lưu vào cache.

Sau khi cấu hình `ADMIN_API_TOKEN` trong `backend/.env` và khởi động lại backend,
mở `frontend/visual-search-admin.html`, nhập token rồi chọn **Quét toàn bộ sản
phẩm**. Dashboard và thao tác đồng bộ dùng token; chỉ mục được build theo batch
trong background. **Xử lý lại ảnh lỗi** giữ lại vector hợp lệ và thử lại các ảnh
thất bại. API phân trang tối đa 10 kết quả mỗi trang; lựa chọn và đánh giá hữu
ích được ghi thành telemetry không kèm ảnh hay nội dung truy vấn.

Kiểm thử tìm kiếm bao gồm ảnh catalog, ảnh nghiêng, ảnh ghép hai sản phẩm, nền
tổng hợp và ảnh không liên quan. Kiểm thử trên ảnh catalog gốc không đại diện
cho độ chính xác ngoài thực tế; cần tập ảnh truy vấn có nhãn riêng để đánh giá
góc chụp, ánh sáng, nền phức tạp và ảnh bị che.

### Danh mục và bộ lọc sản phẩm

Giao diện dùng sidebar để lọc danh mục, một hoặc nhiều thương hiệu, khoảng giá
và tình trạng tồn kho; có thể sắp xếp hoặc chuyển giữa dạng lưới và danh sách.
`GET /api/filters` trả tổng số sản phẩm, khoảng giá và số lượng theo danh mục/
thương hiệu trực tiếp từ SQL Server. Các bộ lọc được gửi tới
`GET /api/products/search`; tham số `brand` cũ vẫn được hỗ trợ, còn `brands`
có thể lặp lại để lọc nhiều thương hiệu. `out_of_stock_only=true` lọc sản phẩm
hết hàng.

### Chatbot hoàn chỉnh

Chatbot nhận diện các nhóm câu hỏi chào hỏi, giá, tồn kho, tìm theo ngân sách,
tìm kiếm và gợi ý. Các bộ lọc được chuyển thành truy vấn tham số hóa tới
SQL Server trước khi gọi Gemini. Gemini chỉ diễn đạt lại dữ liệu đã truy vấn;
nếu thiếu `GEMINI_API_KEY` hoặc API tạm lỗi, hệ thống dùng câu trả lời dự phòng
từ SQL Server và không tự tạo thông tin sản phẩm.

Ví dụ:

- `Sản phẩm này giá bao nhiêu?`
- `Có sữa còn hàng không?`
- `Gợi ý sản phẩm dưới 100.000 đồng`
- `Tư vấn sản phẩm phù hợp ngân sách 200k`

API `POST /api/chat` nhận:

```json
{
  "question": "Gợi ý sản phẩm dưới 100.000 đồng",
  "history": []
}
```

### Phân loại sản phẩm và tạo công thức

Recipe Generator đọc tên, danh mục, mô tả, thương hiệu và đơn vị tính từ
`dbo.SanPham`; không gửi giá bán hoặc tồn kho cho Gemini. Migration
`database/migrations/002_product_recipes.sql` chỉ bổ sung các bảng công thức và
phân loại, không sửa dữ liệu sản phẩm.

Đặt `GEMINI_API_KEY` và `DATABASE_URL` trong `backend/.env`, sau đó chạy từ thư
mục gốc để xem phạm vi hoặc xử lý theo lô:

```powershell
python scripts\generate_recipes.py --dry-run
python scripts\generate_recipes.py --batch-size 5
python scripts\generate_recipes.py --product-ids 81,165
```

Lệnh có thể tiếp tục sau lỗi từng sản phẩm; chạy lại sẽ bỏ qua dữ liệu đã xử lý
nếu thông tin sản phẩm không đổi. `--force` tạo lại kết quả đã xử lý. Nội dung
Gemini được lưu ở trạng thái `ai_generated`/`needs_review`, không phải nội dung
đã được nhà sản xuất xác nhận. Nguyên liệu chỉ liên kết tới sản phẩm thực có
trong catalog; nguyên liệu không tìm thấy được ghi là ngoài siêu thị. Sản phẩm
phi thực phẩm bị chặn khỏi việc tạo công thức. Có thể truy vấn công thức theo
mã sản phẩm qua `GET /api/products/{product_id}/recipes`.

Ảnh nguyên liệu trên thẻ luôn lấy từ mã sản phẩm thực tế. Ảnh món ăn được tạo riêng
bằng Gemini Image qua `POST /api/recipes/images`, lưu WebP cùng metadata JSON trong
`backend/static/Images/Recipes` theo mã băm ổn định của tên món, nguyên liệu và
phương pháp nấu. URL và mã ảnh đã có trong payload công thức; tải lại hoặc mở lại cùng công thức sẽ dùng lại ảnh đã lưu; không
dùng ảnh hàng hóa thay cho ảnh món ăn. Có thể cấu hình `GEMINI_IMAGE_MODEL` và
`GEMINI_IMAGE_TIMEOUT_MS` trong `backend/.env`. Nếu model ảnh hết quota, card vẫn
hiển thị trạng thái lỗi và nút thử lại; quota ảnh được cách ly khỏi Gemini chat.
Model ảnh cần quota tạo ảnh được bật trên project Gemini. Với lỗi `RESOURCE_EXHAUSTED`,
hãy dùng project có quyền/quota ảnh hoặc chọn model ảnh khác được cấp quyền; hệ thống
không thay ảnh món bằng ảnh sản phẩm để che lỗi.

Mỗi nguyên liệu được đối chiếu riêng với sản phẩm đang kinh doanh trong SQL Server.
Chỉ sản phẩm khớp tên/từ đồng nghĩa an toàn mới có mã, ảnh, thương hiệu, quy cách,
giá và tồn kho; nguyên liệu không khớp hiện rõ là chưa có sản phẩm phù hợp. Card
giữ bố cục ngang, có thể thu gọn, lưu yêu thích, đổi khẩu phần, theo dõi bước nấu,
xem sản phẩm hoặc thêm sản phẩm còn hàng vào giỏ. Thông tin dinh dưỡng do Gemini
ước tính theo khẩu phần và được gắn nhãn tham khảo.

Trong hội thoại, câu hỏi nêu nguyên liệu có thể yêu cầu Gemini gợi ý 3–5 món;
câu hỏi chọn món nhận đúng công thức có định lượng, khẩu phần, thời gian, dụng cụ,
các bước, mẹo và lưu ý an toàn. Câu hỏi tiếp nối (kể cả chọn món thứ nhất) và yêu
cầu thay thế nguyên liệu dùng ngữ cảnh đã lưu. Công thức được tạo trực tiếp cho
cuộc trò chuyện, không phụ thuộc việc đã có công thức duyệt trong SQL Server và
không được ghi vào kho công thức đã duyệt. Mỗi nguyên liệu được đối chiếu với
catalog; chỉ sản phẩm khớp mới hiển thị tên, giá, tồn kho và ảnh từ SQL Server.
Nguyên liệu không có sản phẩm tương ứng vẫn được giữ trong công thức và ghi rõ
chưa tìm thấy trong catalog. Nếu Gemini không khả dụng, chatbot báo thử lại thay
vì giả dạng công thức database; nếu dịch vụ tạo ảnh không khả dụng, card giữ
placeholder và cho phép thử lại.

`POST /api/chat` chấp nhận `conversation_id` (UUID). Backend dùng các bảng
`AI_Conversation` và `AI_ChatMessage` hiện có để tải và lưu lịch sử; nếu gửi một
UUID không tồn tại, hệ thống mở cuộc trò chuyện mới và không nhập lịch sử từ
conversation khác. Frontend tự lưu UUID và xóa nó khi bắt đầu cuộc trò chuyện
mới. Hãy xem UUID như dữ liệu riêng tư; xác thực người dùng chưa được triển khai.
Trạng thái gợi ý sản phẩm được lưu trong `AI_Conversation.MetadataJson` riêng
theo UUID. Backend chỉ đánh dấu đã gợi ý sau khi frontend hiển thị thẻ sản phẩm
và xác nhận qua `POST /api/chat/recommendations/displayed`; khi tải lại trang,
trạng thái được khôi phục từ đúng cuộc trò chuyện. Mỗi phản hồi tư vấn chọn sản
phẩm giới hạn tối đa 3 kết quả liên quan; chatbot không tự gợi ý tiếp trừ khi
người dùng chủ động yêu cầu xem thêm hoặc so sánh. Câu hỏi thông tin về sản phẩm
được trả lời trọng tâm mà không lặp lại thẻ sản phẩm.
Có thể chạy kiểm thử bộ nhớ hội thoại và tạo công thức bằng:

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -p "test_conversation_service.py" -v
.\.venv\Scripts\python.exe -m unittest discover -s tests -p "test_recipes.py" -v
```

## Cài đặt database

1. Mở SQL Server Management Studio hoặc Azure Data Studio.
2. Mở file `database/create_database.sql`.
3. Chạy toàn bộ script để tạo database và các bảng nền.
4. Chạy migration công thức nếu cần các API recipe:
   `database/migrations/002_product_recipes.sql`.
5. Nạp catalog từ nguồn được cấp phép và kiểm tra các bảng `DanhMuc`,
   `SanPham` và `SanPhamAnh`.

Chưa có dữ liệu giá bán hoặc tồn kho mẫu trong giai đoạn này. Những dữ liệu đó
phải được nhập từ nguồn kinh doanh thật của siêu thị, không lấy từ
`GroceryStoreDataset`.
