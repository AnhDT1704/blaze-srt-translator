# Blaze SRT Translator — hướng dẫn cho agent

Ứng dụng desktop (Tkinter, Windows) dịch phụ đề bằng Blaze API. Đầu vào: file `.srt`, hoặc video/audio (Blaze STT → SRT ngôn ngữ gốc → dịch).
Mặc định: **Tiếng Trung (zh) → Tiếng Việt (vi)**. Giữ nguyên số thứ tự và timestamp, chỉ dịch nội dung.

## Cấu trúc

| File | Vai trò |
|---|---|
| `srt_translator_app.py` | Giao diện (chọn file, ngôn ngữ, nút Dịch, tiến độ, nhật ký). Điểm vào: `main()`. |
| `srt_translate.py` | Logic dịch + CLI (provider `blaze`, `gemini`, `openai`). Hàm chính: `translate_srt(source, output, target, provider, log, progress, genders, source_language, use_glossary, asr_source, glossary_path)`. |
| `srt_stt.py` | Video/audio → SRT bằng Blaze STT (`blaze-stt-3`, `POST /v1/stt/execute`). FFmpeg tách audio mono 16 kHz, cắt đoạn 10 phút. Hàm chính: `transcribe_to_srt(source, output, language, log, progress)`. Có CLI. |
| `Mở ứng dụng.bat` | Launcher cho người dùng: tạo `.venv`, cài thư viện, mở app bằng `pythonw`. |
| `tu_dien_chung.txt` | Từ điển tên riêng của người dùng, dùng cho MỌI lần dịch, ưu tiên cao nhất. Dòng `chữ gốc => cách viết bắt buộc`. Có trong repo; app tự tạo lại từ mẫu nếu bị xóa. |
| `requirements.txt` | `requests`, `python-dotenv`. Tkinter đi kèm Python chuẩn. |
| `.env` | API key (KHÔNG đọc ra, in ra, commit hay gửi đi). Mẫu: `.env.example`. |

Thư mục tự chứa, không phụ thuộc `../SRT Voice Generator`.

## Yêu cầu

- Windows, Python 3.10+ có Tkinter.
- FFmpeg (chỉ cần khi đầu vào là video/audio): `ffmpeg/ffmpeg.exe` trong thư mục app, hoặc trên PATH (`find_ffmpeg()`).
- `.env` có `GEMINI_KEY_1=...`, `GEMINI_KEY_2=...` (dùng theo số thứ tự; `GEMINI_API_KEYS=k1,k2` cũng được; KHÔNG tự lấy `GEMINI_API_KEY`) (provider `gemini`, mặc định trong app khi có key). `GEMINI_MODELS` tùy chọn (mặc định `DEFAULT_GEMINI_MODELS`: 3.8-flash → 3.7 → 3.6 → 3.5; dòng Pro không có quota free).
- `.env` có `BLAZE_API_KEY=...` (bắt buộc với provider `blaze`). `OPENAI_API_KEY` chỉ cần khi chọn ChatGPT.
- Kiểm tra key tồn tại mà không lộ giá trị: `grep -o '^[A-Z_]*=' .env`

## Khởi động

Cách cho người dùng: nhấp đúp `Mở ứng dụng.bat`.

Cách cho agent (từ thư mục này):

```bash
# Lần đầu: tạo môi trường
py -3 -m venv .venv
.venv/Scripts/python.exe -m pip install -r requirements.txt

# Mở giao diện (không giữ terminal)
.venv/Scripts/pythonw.exe srt_translator_app.py
```

PowerShell: `Start-Process .venv\Scripts\pythonw.exe srt_translator_app.py`

Không chạy GUI ở foreground trong tool có timeout — `mainloop()` chặn đến khi đóng cửa sổ. Dùng `pythonw`/`Start-Process` hoặc chạy nền.

## Dịch không cần giao diện (CLI)

```bash
.venv/Scripts/python.exe srt_translate.py "D:/path/phim.srt"                 # zh → vi, ra phim_vi.srt
.venv/Scripts/python.exe srt_translate.py "phim.srt" --from auto --to en --output out.srt
.venv/Scripts/python.exe srt_translate.py "phim.srt" --provider openai
.venv/Scripts/python.exe srt_stt.py "video.mp4" --language zh                 # chỉ STT, ra video_zh.srt
.venv/Scripts/python.exe srt_translate.py "phim.srt" --no-glossary --clean-source   # tắt bảng thuật ngữ / file gốc là phụ đề chuẩn
```

Exit code 0 = thành công, in `Xong: N dòng → <file>`; 1 = lỗi (in `Lỗi: ...` ra stderr).

## Kiểm tra nhanh sau khi sửa code

```bash
.venv/Scripts/python.exe -m py_compile srt_translate.py srt_stt.py srt_translator_app.py
# Dựng giao diện rồi tự đóng sau 1 giây (phát hiện lỗi khởi tạo)
.venv/Scripts/python.exe -X utf8 -c "import tkinter as tk, srt_translator_app as m; r=tk.Tk(); a=m.TranslatorApp(r); print(a.source_var.get(), '->', a.target_var.get()); r.after(1000, r.destroy); r.mainloop()"
```

Kỳ vọng in: `Tiếng Trung (zh) -> Tiếng Việt (vi)` (nếu `settings.json` lưu ngôn ngữ khác thì in theo file đó).

## Hành vi cần biết

- **Tải qua web (link Douyin)**: app KHÔNG tự tải từ Douyin (Douyin chặn tải tự động; không lách). Nút *Tải qua web* chỉ: lấy URL từ đoạn chia sẻ (`extract_url`), chép vào clipboard, mở `DOWNLOAD_SITE` (mặc định `https://tainhanhvideo.com/`, đổi bằng env `DOWNLOAD_SITE_URL`) trên trình duyệt; người dùng tự bấm tải. App theo dõi thư mục Downloads thật (`downloads_dir()`, Known Folder của Windows) mỗi giây, nhận file media có mtime sau lúc bắt đầu theo dõi, bỏ qua file đang tải (`.crdownload`, `.part`...), chờ kích thước đứng yên qua 2 lần kiểm tra, rồi `add_files([file])` + `start(auto=True)` nếu đang rảnh. Theo dõi LIÊN TỤC (không dừng sau file đầu): file đã nhận ghi vào `watch_taken`; mỗi file mới hoặc mỗi lần bấm *Tải qua web* gia hạn 15 phút (`WATCH_TIMEOUT_SECONDS`). Nút *Dừng theo dõi* để dừng.
- **Hàng đợi** (`self.jobs: list[Job]`, Treeview cột Trạng thái): `Chờ` → `Đang dịch` → `Xong`/`Lỗi`. `start()` chỉ chạy khi có file Chờ, chụp cài đặt vào `RunSettings`, hỏi ghi đè cho các file Chờ lúc đó. Worker `_run` lấy từng file Chờ qua `_next_job()` (dưới `jobs_lock`; hết file thì tắt `running` trong cùng khóa) nên file thêm giữa chừng được dịch tiếp bằng cùng cài đặt. File Xong không bao giờ chạy lại, trừ khi thêm lại đúng file đó (đặt lại thành Chờ). *Xóa danh sách* / *Bỏ file đã chọn* / phím Delete không xóa file đang dịch.
- **Cài đặt nhớ** (`settings.json` cạnh app, gitignore): `source`, `target`, `provider`, `output_dir`, `use_glossary`, `asr_source`. Đọc lúc mở (giá trị sai bị bỏ qua, dùng mặc định), ghi mỗi khi đổi, khi bấm Dịch và khi đóng.
- **Đầu vào video/audio** (`MEDIA_SUFFIXES`): STT theo ngôn ngữ gốc (nếu STT không hỗ trợ ngôn ngữ đó thì dùng `zh`) → `<tên video>_<mã gốc>.srt` (nếu đã có thì DÙNG LẠI, không gọi STT) → dịch ra `<tên video>_<mã đích>.srt`, bảng thuật ngữ `<tên video>_<mã gốc>_thuat_ngu.txt`. Với video, `asr_source` luôn bật. Thanh tiến độ: 50% STT + 50% dịch.
- **Mỗi video một thư mục riêng (app)**: `video_dir()` = `<ô Lưu vào hoặc thư mục file gốc>/<tên video>/` (bỏ đuôi ngôn ngữ, nên `phim.mp4` và `phim_zh.srt` chung thư mục; tên dài hơn 60 ký tự bị cắt + hash; file đã nằm trong thư mục cùng tên thì không lồng thêm). Chứa SRT gốc, SRT dịch, bảng thuật ngữ; video gốc giữ nguyên chỗ. SRT gốc/bảng thuật ngữ ở vị trí cũ được chép sang (`reuse_old_file`). CLI KHÔNG tạo thư mục riêng.
- Tên file ra: `<tên gốc>_<mã đích>.srt` (đuôi `_zh` cũ được bỏ: `phim_zh.srt` → `phim_vi.srt`). Hỏi trước khi ghi đè.
- **Bảng thuật ngữ** (mặc định bật): trước khi dịch, gửi cả kịch bản cho Blaze 1 lần để lập bảng `chữ trong file => chữ đúng => bản dịch` (tên nhân vật, đồ vật...). Lưu ở `<tên file gốc>_thuat_ngu.txt` trong thư mục riêng của video (CLI: cạnh file gốc); nếu file đã có thì dùng lại (người dùng có thể sửa tay). Bảng được gửi kèm mọi lô để tên gọi thống nhất cả phim.
- **Chế độ file gốc nhận dạng giọng nói** (mặc định bật, `asr_source`): báo model rằng file gốc có thể sai chữ đồng âm (vd. 保野柜 = 保险柜) để nó đoán lại nghĩa đúng. Tắt bằng `--clean-source` khi file gốc là phụ đề chuẩn.
- Tên game/phim/thương hiệu được giữ tên chính thức quốc tế (`PROPER_NAME_RULE`), chữ Latin có sẵn giữ nguyên. Mục trong `tu_dien_chung.txt` ghi đè mục cùng tên trong bảng thuật ngữ của file.
- **Gemini** (`GeminiPool`): key dùng lần lượt, vị trí key giữ giữa các file trong cùng phiên; 429 → key kế tiếp (key đó thử lại sau 10 phút); 400/403 key hỏng → bỏ; 503/timeout → lùi model kế tiếp (mỗi file thử lại model tốt nhất trước). Lô 150 dòng (`LLM_TRANSLATE_BATCH`) + gửi kèm toàn bộ kịch bản gốc làm ngữ cảnh. Dòng dịch còn sót chữ Hán/kana được dịch lại riêng (tối đa 2 lần).
- Quy tắc văn phong tiếng Việt (`STYLE_RULE_VI`): dịch theo nghĩa/ngữ cảnh, giọng streamer gaming, gọi người xem (宝宝/宝贝/宝子/亲爱的...) → "bảo bối"/"các bảo bối" (với đích `vi`, `fix_viewer_terms` còn sửa cứng "bé yêu"/"cục cưng" → "bảo bối" sau khi dịch), 主播/主包 tự xưng → "mình", tránh thành ngữ Hán-Việt khó hiểu, không để sót chữ Trung.
- Bỏ dấu chấm cuối câu mà model tự thêm nếu dòng gốc không có.
- **Dấu ngoặc tên kiểu Trung/Nhật** (《》〈〉「」『』【】, và cặp `< >`): TTS đọc thành "nhỏ hơn / lớn hơn". `PROPER_NAME_RULE` cấm model chép các dấu này; sau khi dịch (đích không phải zh/ja), `strip_title_marks` đổi cặp dấu thành ngoặc kép `"..."`, bỏ dấu lẻ và thẻ định dạng SRT (`<i>`...). Dấu `<`/`>` đứng lẻ (phép so sánh) được giữ.
- Dịch theo lô 80 dòng kèm 12 dòng đã dịch trước đó làm ngữ cảnh để giữ xưng hô/tên nhân vật nhất quán. Nếu model trả lệch số dòng, tự chia nhỏ (20 dòng → từng dòng).
- HTTP 429/5xx được tự chờ và thử lại (đọc `detail.retry_after_seconds` của Blaze).
- Chất lượng bản dịch phụ thuộc chữ gốc: SRT tạo bằng nhận dạng giọng nói có thể sai chữ → dịch sai theo.
- Endpoint: `POST https://api.blaze.vn/v1/translate-advanced` (Bearer `BLAZE_API_KEY`).
