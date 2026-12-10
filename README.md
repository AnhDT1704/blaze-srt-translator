# Blaze SRT Translator

Ứng dụng Windows đơn giản để dịch phụ đề bằng [Blaze API](https://blaze.vn): chọn **file SRT hoặc video/audio**, bấm **Dịch**, nhận file SRT đã dịch.

- **Nạp thẳng video/audio** (mp4, mkv, mov, mp3, wav...): app dùng Blaze STT nhận dạng giọng nói thành SRT tiếng Trung (`<tên>_zh.srt`), rồi dịch sang tiếng Việt (`<tên>_vi.srt`).
- **Link Douyin (bán tự động)**: dán link vào ô *Link video* → bấm **Tải qua web**. App chép link và mở trang tải (mặc định tainhanhvideo.com); bạn dán link, bấm tải trên trang. App theo dõi thư mục Downloads liên tục: mỗi file tải về được tự thêm vào danh sách và dịch lần lượt, nên có thể dán link và tải nhiều video liền nhau (bấm **Dừng theo dõi** khi xong; tự dừng sau 15 phút không có file mới). Đổi trang tải bằng biến `DOWNLOAD_SITE_URL` trong môi trường.
- Mặc định: **Tiếng Trung → Tiếng Việt** (đổi được sang nhiều ngôn ngữ khác).
- Giữ nguyên số thứ tự và thời gian từng dòng, chỉ dịch nội dung.
- Dịch theo ngữ cảnh cả phim để xưng hô nhất quán.
- **Bảng thuật ngữ tự động**: đọc cả kịch bản trước để tên nhân vật, đồ vật được dịch thống nhất; lưu ra file `<tên>_thuat_ngu.txt` để bạn sửa tay rồi dịch lại.
- **Giữ nguyên tên riêng**: tên game, phim, thương hiệu dùng tên chính thức (vd. 恐怖老奶奶 → Granny), không dịch nghĩa. Thêm tên của bạn vào `tu_dien_chung.txt` (nút **Tên riêng giữ nguyên...** trong app) để ép dùng đúng cách viết cho mọi lần dịch.
- Hỗ trợ phụ đề tạo từ nhận dạng giọng nói (tự đoán lại chữ bị nhận sai).
- **Dịch bằng Gemini (mặc định khi có key, dịch hay hơn)**: nhiều key dùng lần lượt, key hết hạn mức tự chuyển key kế tiếp; model mới nhất quá tải thì tự lùi model. Hoặc chọn Blaze / ChatGPT.
- **Hàng đợi nhiều file**: danh sách có cột trạng thái (Chờ / Đang dịch / Xong / Lỗi). Chỉ file *Chờ* được dịch, file đã xong không bị dịch lại. Có thể thêm file trong lúc đang dịch, app tự dịch tiếp. Bỏ file bằng nút **Bỏ file đã chọn** hoặc phím Delete.
- **Mỗi video một thư mục riêng**: phụ đề gốc, bản dịch và bảng thuật ngữ nằm trong thư mục mang tên video, tạo bên trong thư mục lưu (hoặc cạnh file gốc nếu ô *Lưu vào* để trống). File video gốc không bị di chuyển.
- **Nhớ cài đặt**: thư mục lưu, ngôn ngữ, cách dịch và các tùy chọn được lưu vào `settings.json` cạnh app, lần mở sau dùng lại.
- Streamer gọi người xem (宝宝, 宝贝, 宝子...) luôn dịch là **"bảo bối" / "các bảo bối"** (app tự sửa nếu model lỡ viết "bé yêu", "cục cưng").

## Cài đặt

1. Cài [Python 3.10+](https://www.python.org/downloads/) (tích **Add Python to PATH**).
2. Tải repo về, copy `.env.example` thành `.env` và điền key:
   ```
   BLAZE_API_KEY=key_của_bạn
   ```
   Muốn dịch bằng Gemini (khuyên dùng), thêm một hoặc nhiều key (lấy tại aistudio.google.com/apikey), mỗi key một dòng, app dùng lần lượt theo số thứ tự:
   ```
   GEMINI_KEY_1=key_thứ_nhất
   GEMINI_KEY_2=key_thứ_hai
   ```
   Tùy chọn: `GEMINI_MODELS=gemini-3.8-flash,gemini-3.6-flash` để đổi thứ tự model.
3. Nếu muốn nạp video: cài [FFmpeg](https://ffmpeg.org/download.html) và thêm vào PATH (vd. `winget install Gyan.FFmpeg`), hoặc đặt `ffmpeg.exe` vào thư mục `ffmpeg/` cạnh app. Chỉ dịch SRT thì không cần.
4. Nhấp đúp **`Mở ứng dụng.bat`**. Lần đầu sẽ tự tạo môi trường Python và cài thư viện.

## Dùng bằng dòng lệnh

```bash
python srt_translate.py "phim.srt"                       # zh → vi, ra phim_vi.srt
python srt_translate.py "phim.srt" --from auto --to en
python srt_translate.py "phim.srt" --clean-source        # file gốc là phụ đề chuẩn
python srt_translate.py "phim.srt" --no-glossary         # không dùng bảng thuật ngữ
python srt_stt.py "video.mp4" --language zh              # chỉ nhận dạng giọng nói, ra video_zh.srt
```

## Lưu ý

- Chất lượng bản dịch phụ thuộc chữ trong file gốc: phụ đề nhận dạng giọng nói sai nặng thì bản dịch có thể sai theo.
- Video đã nhận dạng một lần sẽ dùng lại file `<tên>_zh.srt` ở lần sau (đỡ tốn thời gian/phí). Xóa file đó nếu muốn nhận dạng lại.
- Không commit file `.env` (đã có trong `.gitignore`).

Hướng dẫn chi tiết cho AI agent: xem [AGENTS.md](AGENTS.md).
