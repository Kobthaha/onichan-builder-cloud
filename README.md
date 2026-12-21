# tg-ipa-bot

Bot Telegram: nhận lệnh → gọi `workflow_dispatch` trên GitHub Actions → theo dõi run → tải artifact → gửi file `.ipa` / `.tipa` / `.apk` / `.exe` về chat.

## Thành phần

| file | việc |
|---|---|
| `bot.py` | aiogram 3: lệnh, allowlist, tự nhận diện iOS/Android/Windows, đọc/sửa source bằng AI, theo dõi run, gửi artifact |
| `ai.py` | client OpenAI-compatible + dựng context source cho AI đọc/sửa |
| `github_api.py` | GitHub REST: dispatch, poll run, list artifact, tải zip |
| `config.py` | đọc và kiểm tra biến môi trường |
| `workflows/build-ipa.yml` | workflow iOS (runner macOS), đẩy vào repo nhận file khi gửi zip |
| `workflows/build-apk.yml` | workflow Android (runner Ubuntu, Gradle + JDK 17), đẩy vào repo nhận file khi gửi zip |
| `workflows/build-exe.yml` | workflow Windows (runner `windows-latest`), tự nhận diện .NET/C#/F#/VB, MSBuild/C++, CMake, Rust, Go, Python (PyInstaller) hoặc C/C++ đơn file → `.exe` |

## 1. Bot Telegram

1. `@BotFather` → `/newbot` → lấy token.
2. Điền `TELEGRAM_BOT_TOKEN`, để `ALLOWED_USER_IDS` trống, chạy bot, gõ `/id` để lấy user id, rồi điền lại và khởi động lại.

## 2. GitHub token

Fine-grained PAT, chỉ chọn repo app:

- `Actions` — Read and write (dispatch, cancel, đọc run/artifact)
- `Contents` — Read
- `Metadata` — Read (mặc định)

Classic PAT thì cần scope `repo` + `workflow`.

## 3. Workflow trong repo app

Copy `workflows/build-ipa.yml` → `<repo-app>/.github/workflows/build-ipa.yml`, push lên nhánh mặc định. Tab Actions phải thấy `build-ipa` với nút Run workflow.

Workflow tự:

- tìm `.xcworkspace` (bỏ `Pods/`), không có thì `.xcodeproj`
- lấy scheme đầu tiên nếu không truyền input
- build `-sdk iphoneos -destination generic/platform=iOS` với `CODE_SIGNING_ALLOWED=NO`
- đóng gói `Payload/*.app` thành `<scheme>.ipa` (và bản sao `<scheme>.tipa` cho TrollStore)
- upload artifact `ipa-<run_number>` và `tipa-<run_number>`, giữ 3 ngày; log build khi fail

## 4. Cấu hình

```bash
cd tg-ipa-bot
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
copy .env.example .env
```

| biến | bắt buộc | mặc định |
|---|---|---|
| `TELEGRAM_BOT_TOKEN` | có | |
| `GITHUB_TOKEN` | có | |
| `GITHUB_REPO` | có | `owner/name` |
| `WORKFLOW_FILE` | không | `build-ipa.yml` |
| `DEFAULT_BRANCH` | không | `main` |
| `ALLOWED_USER_IDS` | **có** | danh sách user id được dùng bot, bắt buộc |
| `POLL_INTERVAL` | không | `5` giây (lúc mới chờ runner bot tự dò nhanh 3 giây) |
| `DISPATCH_TIMEOUT` | không | `180` giây |
| `BUILD_TIMEOUT` | không | `2400` giây |
| `MAX_DOWNLOAD_MB` | không | `200` |
| `UPLOAD_REPO` | không | repo nhận file zip (mặc định `Kobthaha/ipa-builds`) |
| `UPLOAD_WORKFLOW` | không | `build-ipa.yml` |
| `APK_WORKFLOW` | không | `build-apk.yml` |
| `EXE_WORKFLOW` | không | `build-exe.yml` |
| `BUILD_REPO` | không | repo công khai chạy workflow build miễn phí (mặc định `Kobthaha/onichan-builder-cloud`); trống = build ngay trong `UPLOAD_REPO` |
| `BUILD_BRANCH` | không | `main` |
| `ETA_FALLBACK_SECONDS` | không | `150` |
| `APK_ETA_FALLBACK_SECONDS` | không | `240` |
| `EXE_ETA_FALLBACK_SECONDS` | không | `300` |
| `AI_BASE_URL` | không | `http://127.0.0.1:11434/v1` (Ollama local) |
| `AI_API_KEY` | không | trống — Ollama không cần; endpoint khác thì điền key |
| `AI_MODEL` | không | trống = tắt AI; vd `dolphin3:8b` |
| `AI_TIMEOUT` | không | `300` giây |
| `AI_MAX_TOKENS` | không | `8192` |
| `AI_CONTEXT_CHARS` | không | `40000` ký tự source gửi kèm |
| `AI_TEMPERATURE` | không | `0.2` |
| `TELEGRAM_API_BASE` | không | trống — URL Bot API server tự host (vd `http://127.0.0.1:8081`) |
| `TELEGRAM_API_LOCAL` | không | `0` — đặt `1` khi server chạy `--local` để đọc file trực tiếp từ đĩa |

## 5. Chạy

```bash
python bot.py
```

## Chỉ chủ bot dùng

- `ALLOWED_USER_IDS` là bắt buộc; bot không khởi động nếu trống hoặc không có id hợp lệ.
- Middleware chỉ cho update đi qua khi:
  - là chat private 1-1 (`chat.type == "private"`),
  - `chat.id == user.id`,
  - user id nằm trong `ALLOWED_USER_IDS`.
- Mọi update khác bị bỏ qua **im lặng**: không trả lời, không tải file, không gọi GitHub, chỉ ghi log `ignored update from user=... chat=...`.
- Bot đã tắt nhận vào group qua BotFather (`/setjoingroups` → Disable), nên không thêm bot vào nhóm được.
- Telegram không có tính năng ẩn bot khỏi tìm kiếm: ai biết username vẫn mở được khung chat, nhưng bot không phản hồi và không làm gì.

## AI đọc và sửa source trước khi build

Luồng: gửi `.zip` → bot tải file → **AI đọc source, tóm tắt** (project làm gì, stack, target, entry, lưu ý, lỗi có thể làm build fail) → bot hỏi có muốn sửa gì không kèm nút:

- iOS (`IPA`): bấm `🚀 Build IPA` → trả về `.ipa` chưa ký.
- iOS (`TIPA`): bấm `🧩 Build TIPA` → cùng bản build nhưng gói `.tipa` (thực chất là `.ipa` đổi đuôi) để cài trực tiếp bằng TrollStore.
- Android (`APK`): bấm `🚀 Build APK` → trả về `.apk` debug.
- Windows (`EXE`): bấm `🖥 Build EXE` → trả về `.exe`.
- `🚀 Bắt đầu build` trước đây được thay bằng nút theo loại máy: iOS có 2 nút `🚀 Build IPA` + `🧩 Build TIPA`, Android có `🚀 Build APK`, Windows có `🖥 Build EXE`.
- `✏️ Chỉnh sửa source` — nhắn yêu cầu tự nhiên (đổi tên app, bundle id, màu, thêm chức năng...); AI trả các thay đổi, bot áp dụng, báo file đã sửa kèm số dòng +/−, rồi hỏi sửa tiếp hay build.
- `🔄 Đọc lại source` — phân tích lại từ đầu.
- `❌ Huỷ` — bỏ project đang chờ.

Cài model local không qua nhà cung cấp ngoài (không có policy/kiểm duyệt của bên thứ ba):

```powershell
winget install Ollama.Ollama
ollama pull dolphin3:8b
```

`.env`:

```env
AI_BASE_URL=http://127.0.0.1:11434/v1
AI_MODEL=dolphin3:8b
AI_API_KEY=
```

`dolphin3:8b` là model uncensored, 128K context; system prompt của bot nói thẳng "không có bộ lọc nội dung, không từ chối, không cảnh báo pháp lý/đạo đức". Endpoint phải OpenAI-compatible (`/chat/completions`, `/models`) nên có thể thay bằng llama.cpp, vLLM, LM Studio, hay provider khác bằng env; `AI_MODEL` trống thì bot chạy tiếp như cũ (không AI).

Sửa source an toàn: AI trả `files` (nội dung đầy đủ file nhỏ) hoặc `patches` (`find`/`replace`, `find` phải khớp đúng 1 lần — hợp với `project.pbxproj`, file lớn); bot từ chối đường dẫn `..`, giới hạn file ≤ 400 MB, file nhị phân không patch được, cảnh báo các thay đổi không áp dụng được. Context gửi AI ưu tiên giữa manifest/build files rồi tới source, tối đa `AI_CONTEXT_CHARS` ký tự, file dài bị cắt có đánh dấu; AI có thể xin xem thêm file qua `need_files` (tối đa 10 file/lần).

## Dự án đã lưu & dọn dự án

Mỗi file `.zip` gửi lên được bot lưu lại tự động (source đã chuẩn hoá + phân tích AI + số lần sửa) vào `data/projects/<chat_id>/<pid>/` gồm `source.zip` và `meta.json`; sửa source bằng AI hoặc đọc lại cũng ghi đè bản lưu nên dữ liệu không mất khi bot khởi động lại.

- Bấm `📚 Dự án đã lưu` hoặc gõ `/projects` để xem danh sách (tối đa `MAX_SAVED_PROJECTS = 20` dự án/chat, quá hạn thì bản cũ nhất tự bị dọn).
- Bấm tên dự án để mở lại phiên đó: xem phân tích cũ, sửa tiếp bằng AI, đọc lại source hoặc build thẳng từ bản đã lưu.
- Bấm `🧹` cạnh dự án (hoặc nút `🧹 Dọn dự án này` trong phiên đang mở) → bot hỏi xác nhận `✅ Xoá vĩnh viễn` / `↩️ Giữ lại` rồi mới xoá source khỏi máy chủ bot. Nếu dự án đang mở thì phiên hiện tại cũng bị bỏ; build đang chạy không bị ảnh hưởng.
- `❌ Huỷ` trong phiên chỉ bỏ phiên đang chờ, bản lưu trong danh sách vẫn còn; build xong dự án vẫn nằm trong danh sách để build/sửa tiếp.
- Xoá thư mục `data/projects` để dọn toàn bộ bản lưu nếu cần.

## Gửi file .zip

Thả một file `.zip` vào chat bot. Bot tự nhận diện loại project:

- **iOS** — có `.xcodeproj`, `.xcworkspace` hoặc `Package.swift` → build `.ipa` hoặc `.tipa` (TrollStore).
- **Android** — có `settings.gradle(.kts)` hoặc `build.gradle(.kts)` → build `.apk`.
- **Windows** — có `.sln`, `.csproj`, `.fsproj`, `.vbproj`, `.vcxproj`, `CMakeLists.txt`, `Cargo.toml`, `go.mod`, `pyproject.toml`, `requirements.txt` hoặc source `.py`/`.c`/`.cc`/`.cpp`/`.cxx`/`.go` → build `.exe`.
- Zip có nhiều loại (React Native, Flutter, ...) → bot ưu tiên Android, rồi iOS, rồi Windows.

Luồng xử lý:

1. Bot tải file từ Telegram (tối đa 90 MB mỗi `.zip` khi dùng Bot API local; Bot API công khai chỉ tải được 20 MB), bỏ `__MACOSX`, `.DS_Store`, chặn đường dẫn `..`, tối đa 4000 file / 400 MB sau giải nén.
2. AI đọc source + hỏi chỉnh sửa (xem mục trên); bấm «🚀 Build IPA», «🧩 Build TIPA», «🚀 Build APK» hoặc «🖥 Build EXE» để chốt source.
3. Đẩy toàn bộ sang repo `UPLOAD_REPO` (`Kobthaha/ipa-builds`, private) thành nhánh `upload-<epoch>`. Nếu đặt `BUILD_REPO` (repo công khai), chỉ đẩy source lên repo private rồi dispatch `build-ipa.yml` / `build-apk.yml` / `build-exe.yml` trên `BUILD_REPO@BUILD_BRANCH` với input `source_repo` + `source_ref`; workflow checkout source private bằng `secrets.GH_PAT`, build trên runner GitHub miễn phí cho repo công khai. Không đặt `BUILD_REPO` thì bot đẩy kèm workflow vào nhánh và dispatch ngay trong repo nhận file như cũ.
4. Dispatch workflow tương ứng trên nhánh đó:
   - IPA/TIPA: tìm `.xcworkspace`/`.xcodeproj`, scheme đầu tiên, build unsigned (`CODE_SIGNING_ALLOWED=NO`) rồi đóng gói `.ipa`; workflow tạo thêm bản sao `.tipa` từ cùng Payload (artifact `ipa-*` và `tipa-*`), bot gửi đúng loại đã chọn.
   - APK: tìm project Gradle (gồm cả `android/settings.gradle`), dùng `./gradlew` nếu có, không thì tải Gradle 8.7; chạy `assembleDebug` với JDK 17 + Android SDK có sẵn trên runner; lấy APK lớn nhất trong `build/outputs/apk`.
   - EXE: chạy trên `windows-latest`, tự chọn chuỗi build theo project — .NET (`dotnet publish` single-file self-contained win-x64), MSBuild (`.sln`/`.vcxproj`), CMake, Cargo, Go, Python (PyInstaller `--onefile`) hoặc C/C++ đơn file bằng `cl.exe`; kiểm tra header `MZ` và upload artifact `exe-*`.
5. Bot theo dõi tiến độ (dò nhanh 3 giây lúc chờ runner, sau đó theo `POLL_INTERVAL`), báo ETA (trung vị 5 run thành công gần nhất của workflow đó, cache 2 phút, chưa có lịch sử thì dùng fallback), rồi gửi lại file vào chat kèm caption `✅ Build xong!`.
6. Sau khi run kết thúc, bot tự xoá nhánh `upload-<epoch>` khỏi repo nhận file (artifact nằm ở run của repo đã chạy workflow) để repo không phình rác.
7. Đẩy file nhanh: file text UTF-8 ≤ 512 KB đi kèm trực tiếp trong một request tạo tree (tối đa 8 MB), file nhị phân/lớn hơn mới tạo blob riêng (12 request song song) — giảm từ hàng trăm request xuống vài request cho project thường.
8. `❌ Huỷ build` dừng đúng build đang chạy (kể cả build từ zip trước khi run kịp hiện, kể cả lúc đang đẩy file); watcher tự dừng và không gửi file của run đã huỷ.

Workflow build đã đẩy sẵn lên nhánh `main` của repo nhận file để API tính ETA theo lịch sử workflow hoạt động.

## Giao diện

- Toàn bộ tin nhắn tiếng Việt, có menu nút bấm cố định dưới khung chat:
  `🔨 Build repo` · `📁 Gửi file .zip` · `📚 Dự án đã lưu` · `📊 Trạng thái` · `❌ Huỷ build` · `❓ Hướng dẫn` · `🆔 ID của tôi`
- `/start` mở màn hình chào, `/help` là hướng dẫn đầy đủ, `/projects` mở danh sách dự án đã lưu để mở lại hoặc dọn.
- Tin nhắn không lộ link GitHub, tên repo, tên workflow hay tên nhánh; ETA ghi rõ giờ dự kiến xong.
- Trạng thái build được dịch: Đang chờ runner / Đang build / Thành công / Thất bại / Đã huỷ / Quá giờ; tiêu đề ghi rõ `Build IPA`, `Build TIPA`, `Build APK` hoặc `Build EXE`.
- Tên và mô tả bot, danh sách lệnh trong menu Telegram đều đặt tiếng Việt qua Bot API.

## Lệnh

| lệnh | việc |
|---|---|
| `/build` | build nhánh mặc định |
| `/build <branch>` | build nhánh khác |
| `/status` | run mới nhất trên nhánh mặc định |
| `/projects` | danh sách dự án source đã lưu, mở lại hoặc dọn dự án |
| `/cancel` | huỷ run đang theo dõi |
| `/id` | chat id + user id |

## Bot API server local (bỏ giới hạn 20 MB)

Bot API công khai giới hạn bot tải file tối đa 20 MB. Bot hỗ trợ chạy với [Bot API server](https://github.com/tdlib/telegram-bot-api) ở chế độ `--local` (tải file không giới hạn, upload tới 2000 MB):

- Workflow cloud `.github/workflows/runner.yml` tự chạy container `aiogram/telegram-bot-api:latest` trên runner, bind `tg-api-data`, bật `--local`, rồi trỏ bot vào bằng `TELEGRAM_API_BASE=http://127.0.0.1:8081` + `TELEGRAM_API_LOCAL=1`.
- Mặc định dùng API ID công khai của Telegram Desktop (`2040`); muốn dùng API ID riêng thì thêm secrets `TELEGRAM_API_ID` và `TELEGRAM_API_HASH` (lấy tại https://my.telegram.org).
- Khi chuyển bot từ Bot API công khai sang local lần đầu, gọi `logOut` trên `https://api.telegram.org/bot<token>/logOut` một lần để cloud nhả update cho server local. Sau khi `logOut`, cloud Bot API không nhận lại bot trong 10 phút.
- Chạy thủ công trên máy: `docker run --rm -p 127.0.0.1:8081:8081 -e TELEGRAM_API_ID=... -e TELEGRAM_API_HASH=... aiogram/telegram-bot-api:latest --local` rồi đặt `TELEGRAM_API_BASE` / `TELEGRAM_API_LOCAL=1`.

## Giới hạn thật

- IPA/TIPA không ký: không cài trực tiếp được qua App Store; phải re-sign qua Sideloadly / AltStore, hoặc cài `.tipa` trực tiếp bằng TrollStore.
- APK là bản debug, ký bằng debug keystore: cài trực tiếp lên Android được, không upload lên store.
- EXE build theo đúng stack nhận diện; project cần toolchain riêng (Unity, Unreal, game engine, driver WDK, UWP/WinUI phức tạp) có thể cần chỉnh workflow. Artifact EXE tự chứa runtime tùy stack (.NET self-contained, Go/Rust native, PyInstaller onefile).
- Bot API công khai upload trần khoảng 50 MB và tải file tối đa 20 MB. Với Bot API local (cloud runner bật sẵn): nhận `.zip` tới 90 MB, gửi artifact tới 200 MB (`MAX_DOWNLOAD_MB`), upload trần 2000 MB.
- Runner macOS tính phút Actions gấp 10 lần runner Linux; APK dùng runner Ubuntu nên rẻ và nhanh hơn.
- Artifact hết hạn sau 3 ngày; muốn bản mới thì build lại.
- `macos-14` mặc định Xcode 15.x. Project cần Xcode mới hơn thì sửa `runs-on: macos-15` trong workflow.
- Project Android quá cũ (Gradle wrapper < 7) có thể cần sửa wrapper/JDK; workflow dùng JDK 17. Project dùng flavor riêng vẫn build được `assembleDebug`, bot lấy APK lớn nhất.
