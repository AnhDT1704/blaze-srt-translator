"""Nhận dạng giọng nói (Blaze STT) từ video/audio thành file SRT.

Dùng trong srt_translator_app.py (đầu vào là video) hoặc chạy trực tiếp:

    python srt_stt.py "video.mp4" --language zh        # ra video_zh.srt
"""
from __future__ import annotations

import argparse
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import requests

from srt_translate import (
    APP_DIR,
    Cue,
    LogFn,
    ProgressFn,
    ToolError,
    _noop_log,
    _noop_progress,
    _post_with_retry,
    env_value,
    write_srt,
)

BLAZE_BASE_URL = "https://api.blaze.vn"
FFMPEG_PATH = APP_DIR / "ffmpeg" / "ffmpeg.exe"

BLAZE_STT_URL = f"{BLAZE_BASE_URL}/v1/stt/execute"
# blaze-stt-3: hỗ trợ tiếng Trung và trả mốc thời gian theo từ/câu.
BLAZE_STT_MODEL = "blaze-stt-3"
# Ngôn ngữ Blaze STT hỗ trợ. Phần tử đầu tiên là mặc định trong giao diện.
STT_LANGUAGES: dict[str, str] = {
    "zh": "Tiếng Trung",
    "vi": "Tiếng Việt",
    "en": "Tiếng Anh",
    "ja": "Tiếng Nhật",
    "th": "Tiếng Thái",
    "id": "Tiếng Indonesia",
    "ms": "Tiếng Malaysia",
    "tl": "Tiếng Tagalog (Philippines)",
}
CHUNK_SECONDS = 600  # Cắt audio dài thành đoạn 10 phút để tránh timeout.
MAX_CUE_CHARS = 80
MAX_CUE_CHARS_CJK = 32  # Chữ Trung/Nhật dày hơn nên mỗi dòng ngắn hơn.
NO_SPACE_LANGUAGES = {"zh", "ja"}
PAUSE_BREAK_MS = 800  # Ngắt dòng khi người nói dừng lâu hơn mức này.
MEDIA_SUFFIXES = (
    ".mp4", ".mkv", ".mov", ".avi", ".webm", ".flv", ".wmv",
    ".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg", ".opus", ".wma",
)


def _split_by_words(text: str, max_chars: int) -> list[str]:
    pieces: list[str] = []
    current = ""
    for word in text.split():
        # Ngôn ngữ không dùng dấu cách (Trung/Nhật/Thái): cắt cứng theo ký tự.
        while len(word) > max_chars:
            if current:
                pieces.append(current)
                current = ""
            pieces.append(word[:max_chars])
            word = word[max_chars:]
        if current and len(current) + 1 + len(word) > max_chars:
            pieces.append(current)
            current = word
        else:
            current = f"{current} {word}".strip()
    if current:
        pieces.append(current)
    return pieces


def split_subtitle_text(text: str, max_chars: int = MAX_CUE_CHARS) -> list[str]:
    """Chia đoạn văn dài thành các dòng phụ đề, ưu tiên ranh giới câu rồi dấu phẩy."""
    text = " ".join(text.split())
    if not text:
        return []
    if len(text) <= max_chars:
        return [text]
    pieces: list[str] = []
    for sentence in re.split(r"(?<=[。！？])\s*|(?<=[.!?…])\s+", text):
        if not sentence:
            continue
        if len(sentence) <= max_chars:
            pieces.append(sentence)
            continue
        for clause in re.split(r"(?<=[，、；：])\s*|(?<=[,;:])\s+", sentence):
            if not clause:
                continue
            if len(clause) <= max_chars:
                pieces.append(clause)
            else:
                pieces.extend(_split_by_words(clause, max_chars))
    merged: list[str] = []
    for piece in pieces:
        if not piece:
            continue
        joiner = "" if _is_cjk(piece) else " "
        if merged and len(merged[-1]) + len(joiner) + len(piece) <= max_chars:
            merged[-1] = f"{merged[-1]}{joiner}{piece}"
        else:
            merged.append(piece)
    return merged


def _is_cjk(text: str) -> bool:
    return bool(re.search(r"[぀-ヿ㐀-鿿]", text))


def _split_timed(start: int, end: int, pieces: list[str]) -> list[tuple[int, int, str]]:
    """Chia khoảng thời gian [start, end] cho các phần theo tỉ lệ số ký tự."""
    total_chars = sum(len(piece) for piece in pieces) or 1
    result: list[tuple[int, int, str]] = []
    cursor = start
    consumed = 0
    for position, piece in enumerate(pieces):
        consumed += len(piece)
        piece_end = (
            end
            if position == len(pieces) - 1
            else start + round((end - start) * consumed / total_chars)
        )
        piece_end = max(piece_end, cursor + 1)
        result.append((cursor, piece_end, piece))
        cursor = piece_end
    return result


def words_to_cues(
    segments: list[dict], offset_ms: int = 0, language: str = "vi"
) -> list[Cue]:
    """Ghép từ (có mốc thời gian thật của blaze-stt-3) thành các dòng phụ đề.

    Ngắt dòng khi: đủ độ dài tối đa, hết câu, hoặc người nói dừng lâu.
    Segment không có danh sách từ thì chia thời gian theo tỉ lệ số ký tự.
    """
    # Quyết định theo chữ Blaze thực sự trả về, không theo ngôn ngữ người dùng chọn:
    # chọn "Tiếng Nhật" nhưng audio là tiếng Việt thì vẫn phải giữ dấu cách.
    sample = " ".join(str(segment.get("text") or "") for segment in segments[:20])
    if sample.strip():
        cjk_chars = len(re.findall(r"[぀-ヿ㐀-鿿]", sample))
        latin_chars = len(re.findall(r"[A-Za-zÀ-ỹ]", sample))
        no_space = cjk_chars > latin_chars
    else:
        no_space = language in NO_SPACE_LANGUAGES
    max_chars = MAX_CUE_CHARS_CJK if no_space else MAX_CUE_CHARS
    min_sentence_chars = 6 if no_space else 15
    joiner = "" if no_space else " "
    cues: list[Cue] = []

    def add(start: int, end: int, text: str) -> None:
        # Bỏ dấu câu thừa ở đầu dòng (dấu chấm của câu trước bị STT gán sang dòng sau).
        text = text.strip().lstrip("。，、；：,.;: ").strip()
        if text:
            cues.append(Cue(len(cues) + 1, start, max(end, start + 200), text))

    for segment in segments:
        seg_start = _ms(segment.get("startTime", segment.get("start")), offset_ms)
        seg_end = _ms(segment.get("endTime", segment.get("end")), offset_ms)
        items: list[tuple[int, int, str]] = []
        for word in segment.get("words") or []:
            text = " ".join(str(word.get("text") or "").split())
            if not text:
                continue
            start = _ms(word.get("start"), offset_ms)
            end = _ms(word.get("end"), offset_ms)
            if start is None or end is None:
                continue
            if len(text) > max_chars:
                items.extend(_split_timed(start, end, split_subtitle_text(text, max_chars)))
            else:
                items.append((start, end, text))
        if not items:
            text = str(segment.get("text") or "")
            if seg_start is None or seg_end is None:
                continue
            pieces = split_subtitle_text(text, max_chars)
            if pieces:
                for start, end, piece in _split_timed(seg_start, max(seg_end, seg_start + 500 * len(pieces)), pieces):
                    add(start, end, piece)
            continue

        current: list[tuple[int, int, str]] = []
        for item in items:
            if current:
                candidate = joiner.join(text for _s, _e, text in current + [item])
                if len(candidate) > max_chars or item[0] - current[-1][1] > PAUSE_BREAK_MS:
                    add(current[0][0], current[-1][1], joiner.join(t for _s, _e, t in current))
                    current = []
            current.append(item)
            text_now = joiner.join(t for _s, _e, t in current)
            if re.search(r"[.!?…。！？]$", item[2]) and len(text_now) >= min_sentence_chars:
                add(current[0][0], current[-1][1], text_now)
                current = []
        if current:
            add(current[0][0], current[-1][1], joiner.join(t for _s, _e, t in current))
    return cues


def _ms(value: object, offset_ms: int) -> int | None:
    try:
        return offset_ms + round(float(value) * 1000)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def _ffmpeg(command: list[str]) -> None:
    result = subprocess.run(
        command,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if result.returncode:
        raise ToolError(
            "FFmpeg không xử lý được file đầu vào: "
            + (result.stderr[-600:].strip() or str(result.returncode))
        )


def prepare_audio_chunks(ffmpeg: str, source: Path, work_dir: Path) -> list[Path]:
    """Tách âm thanh (cả từ video) thành MP3 mono 16 kHz, mỗi đoạn tối đa 10 phút."""
    pattern = work_dir / "chunk_%04d.mp3"
    _ffmpeg(
        [
            ffmpeg, "-y", "-i", str(source), "-vn", "-ac", "1", "-ar", "16000",
            "-c:a", "libmp3lame", "-b:a", "48k",
            "-f", "segment", "-segment_time", str(CHUNK_SECONDS),
            "-reset_timestamps", "1", str(pattern),
        ]
    )
    chunks = sorted(work_dir.glob("chunk_*.mp3"))
    if not chunks:
        raise ToolError("File không có luồng âm thanh để chuyển thành văn bản.")
    return chunks


def probe_duration_ms(ffmpeg: str, path: Path) -> int | None:
    result = subprocess.run(
        [ffmpeg, "-i", str(path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    match = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", result.stderr)
    if not match:
        return None
    hours, minutes, seconds = match.groups()
    return round((int(hours) * 3600 + int(minutes) * 60 + float(seconds)) * 1000)


def transcribe_chunk(
    chunk: Path, blaze_key: str, language: str, num_speakers: int | None, log: LogFn
) -> dict:
    params = {
        "model": BLAZE_STT_MODEL,
        "language": language,
        "enable_segments": "true",
        "lazy_process": "false",
    }
    if num_speakers:
        params["num_speakers"] = str(num_speakers)

    def send() -> requests.Response:
        with chunk.open("rb") as handle:
            return requests.post(
                BLAZE_STT_URL,
                headers={"Authorization": f"Bearer {blaze_key}"},
                params=params,
                files={"audio_file": (chunk.name, handle, "audio/mpeg")},
                timeout=(20, 1800),
            )

    response = _post_with_retry(send, "gọi Blaze STT", log)
    if response.status_code == 401:
        raise ToolError("BLAZE_API_KEY không hợp lệ hoặc đã hết hạn.")
    if response.status_code != 200:
        raise ToolError(
            f"Blaze STT lỗi HTTP {response.status_code}: {response.text[:400]}"
        )
    try:
        payload = response.json()
    except ValueError as exc:
        raise ToolError("Blaze STT trả về dữ liệu không phải JSON.") from exc
    result = payload.get("result") if isinstance(payload, dict) else None
    if str(payload.get("job_status", "completed")).lower() != "completed" or not isinstance(result, dict):
        raise ToolError(f"Blaze STT báo lỗi: {str(payload)[:400]}")
    if result.get("error") or result.get("status_code") not in (None, 200):
        raise ToolError(f"Blaze STT báo lỗi: {result.get('error') or result.get('status_code')}")
    data = result.get("data")
    if not isinstance(data, dict):
        raise ToolError("Blaze STT trả về kết quả không đúng định dạng.")
    return data


def find_ffmpeg() -> str | None:
    """ffmpeg.exe trong thư mục ffmpeg/ của app, hoặc trên PATH."""
    return str(FFMPEG_PATH) if FFMPEG_PATH.is_file() else shutil.which("ffmpeg")


def is_media(path: Path) -> bool:
    return path.suffix.lower() in MEDIA_SUFFIXES


def stt_language_for(source_language: str) -> str:
    """Ngôn ngữ gửi cho Blaze STT: dùng ngôn ngữ gốc nếu STT hỗ trợ, không thì tiếng Trung."""
    return source_language if source_language in STT_LANGUAGES else "zh"


def transcribe_to_srt(
    source: Path,
    output: Path,
    language: str = "zh",
    log: LogFn = _noop_log,
    progress: ProgressFn = _noop_progress,
) -> int:
    """Video/audio → SRT bằng Blaze STT (blaze-stt-3). Trả về số dòng phụ đề."""
    blaze_key = env_value("BLAZE_API_KEY")
    if not blaze_key:
        raise ToolError("Chưa có BLAZE_API_KEY trong file .env.")
    ffmpeg = find_ffmpeg()
    if not ffmpeg:
        raise ToolError(
            "Không tìm thấy FFmpeg (cần để đọc video/audio). Cài FFmpeg và thêm vào PATH, "
            "hoặc đặt ffmpeg.exe vào thư mục ffmpeg/ cạnh ứng dụng."
        )
    cues: list[Cue] = []
    with tempfile.TemporaryDirectory(prefix="blaze_stt_") as temp:
        log("Đang tách âm thanh bằng FFmpeg...")
        chunks = prepare_audio_chunks(ffmpeg, source, Path(temp))
        log(f"Chia thành {len(chunks)} đoạn audio, đang gửi lên Blaze STT ({language})...")
        progress(0, len(chunks))
        offset_ms = 0
        for number, chunk in enumerate(chunks, start=1):
            started = time.monotonic()
            data = transcribe_chunk(chunk, blaze_key, language, None, log)
            duration_ms = probe_duration_ms(ffmpeg, chunk) or CHUNK_SECONDS * 1000
            segments = data.get("segments") or []
            text = str(data.get("transcription") or "").strip()
            if not segments and text:
                segments = [{"startTime": 0, "endTime": duration_ms / 1000, "text": text}]
            chunk_cues = words_to_cues(segments, offset_ms, language)
            for cue in chunk_cues:
                cues.append(Cue(len(cues) + 1, cue.start_ms, cue.end_ms, cue.text))
            log(
                f"Đoạn {number}/{len(chunks)}: {len(chunk_cues)} dòng phụ đề "
                f"({time.monotonic() - started:.1f} giây)."
            )
            offset_ms += duration_ms
            progress(number, len(chunks))
    if not cues:
        raise ToolError("Blaze không nhận diện được lời nói trong file này.")
    write_srt(cues, output)
    return len(cues)


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
    except (AttributeError, ValueError):
        pass
    parser = argparse.ArgumentParser(description="Video/audio → SRT bằng Blaze STT.")
    parser.add_argument("input", type=Path)
    parser.add_argument("--language", default="zh", choices=sorted(STT_LANGUAGES))
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    output = args.output or args.input.with_name(f"{args.input.stem}_{args.language}.srt")
    try:
        count = transcribe_to_srt(args.input, output, args.language, log=print)
    except (ToolError, OSError) as exc:
        print(f"Lỗi: {exc}", file=sys.stderr)
        return 1
    print(f"Xong: {count} dòng → {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
