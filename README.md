# Blaze SRT Translator

Ứng dụng Windows đơn giản để dịch phụ đề `.srt` bằng [Blaze API](https://blaze.vn): chọn file SRT, bấm **Dịch**, nhận file SRT đã dịch.

- Mặc định: **Tiếng Trung → Tiếng Việt** (đổi được sang nhiều ngôn ngữ khác).
- Giữ nguyên số thứ tự và thời gian từng dòng, chỉ dịch nội dung.
- Dịch theo ngữ cảnh cả phim để xưng hô nhất quán.
- **Bảng thuật ngữ tự động**: đọc cả kịch bản trước để tên nhân vật, đồ vật được dịch thống nhất; lưu ra file `<tên>_thuat_ngu.txt` để bạn sửa tay rồi dịch lại.
- Hỗ trợ phụ đề tạo từ nhận dạng giọng nói (tự đoán lại chữ bị nhận sai).
- Dịch nhiều file một lần. Có thể dùng ChatGPT thay cho Blaze.

## Cài đặt

1. Cài [Python 3.10+](https://www.python.org/downloads/) (tích **Add Python to PATH**).
2. Tải repo về, copy `.env.example` thành `.env` và điền key:
   ```
   BLAZE_API_KEY=key_của_bạn
   ```
3. Nhấp đúp **`Mở ứng dụng.bat`**. Lần đầu sẽ tự tạo môi trường Python và cài thư viện.

## Dùng bằng dòng lệnh

```bash
python srt_translate.py "phim.srt"                       # zh → vi, ra phim_vi.srt
python srt_translate.py "phim.srt" --from auto --to en
python srt_translate.py "phim.srt" --clean-source        # file gốc là phụ đề chuẩn
python srt_translate.py "phim.srt" --no-glossary         # không dùng bảng thuật ngữ
```

## Lưu ý

- Chất lượng bản dịch phụ thuộc chữ trong file gốc: phụ đề nhận dạng giọng nói sai nặng thì bản dịch có thể sai theo.
- Không commit file `.env` (đã có trong `.gitignore`).

Hướng dẫn chi tiết cho AI agent: xem [AGENTS.md](AGENTS.md).
