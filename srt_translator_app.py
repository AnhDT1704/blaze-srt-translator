"""Ứng dụng dịch phụ đề: chọn file SRT hoặc video/audio → nhận file SRT đã dịch.

Video/audio được nhận dạng giọng nói bằng Blaze STT thành SRT ngôn ngữ gốc trước, rồi dịch.
Mặc định: tiếng Trung → tiếng Việt. Giữ nguyên số thứ tự và thời gian từng dòng.
Dùng BLAZE_API_KEY (hoặc OPENAI_API_KEY) trong file .env cùng thư mục.
"""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
import queue
import re
import shutil
import threading
import time
import uuid
import webbrowser
import tkinter as tk
from dataclasses import dataclass, field
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from dotenv import dotenv_values

from srt_translate import (
    ENV_PATH,
    PROVIDER_BLAZE,
    PROVIDER_GEMINI,
    PROVIDER_OPENAI,
    TARGET_LANGUAGES,
    ToolError,
    default_output_path,
    env_value,
    ensure_global_glossary,
    glossary_path_for,
    translate_srt,
)
from srt_stt import MEDIA_SUFFIXES, STT_LANGUAGES, is_media, stt_language_for, transcribe_to_srt

AUTO = "auto"
SOURCE_CHOICES: dict[str, str] = {"zh": "Tiếng Trung", AUTO: "Tự nhận diện"}
SOURCE_CHOICES.update({code: name for code, name in TARGET_LANGUAGES.items() if code != "zh"})
PROVIDERS = {
    PROVIDER_GEMINI: "Gemini (dịch hay hơn, cần key Gemini trong .env)",
    PROVIDER_BLAZE: "Blaze",
    PROVIDER_OPENAI: "ChatGPT (cần OPENAI_API_KEY)",
}


def default_provider() -> str:
    """Có key Gemini thì mặc định dịch bằng Gemini, không thì Blaze."""
    if env_value("GEMINI_API_KEYS") or any(
        name.startswith("GEMINI_KEY_") and value for name, value in dotenv_values(ENV_PATH).items()
    ):
        return PROVIDER_GEMINI
    return PROVIDER_BLAZE
DEFAULT_SOURCE = "zh"
DEFAULT_TARGET = "vi"


def _label(code: str, names: dict[str, str]) -> str:
    return f"{names[code]} ({code})" if code != AUTO else names[code]


# Giới hạn độ dài tên thư mục: tên video Douyin rất dài dễ vượt giới hạn đường dẫn của Windows.
MAX_FOLDER_NAME = 60


def video_dir(source: Path, folder: Path | None) -> Path:
    """Thư mục riêng của một video: <thư mục lưu>/<tên video> (phim.mp4 và phim_zh.srt chung một chỗ)."""
    base = folder or source.parent
    stem = source.stem
    for code in TARGET_LANGUAGES:
        if stem.lower().endswith(f"_{code}"):
            stem = stem[: -len(code) - 1]
            break
    name = stem.rstrip(" .")  # Windows không cho tên thư mục kết thúc bằng dấu cách/dấu chấm
    if len(name) > MAX_FOLDER_NAME:
        digest = hashlib.sha256(name.encode("utf-8")).hexdigest()[:6]
        name = f"{name[:MAX_FOLDER_NAME].rstrip(' .')}_{digest}"
    if not name or base.name == name:
        return base  # file đã nằm sẵn trong thư mục riêng của nó
    return base / name


def output_path_for(source: Path, target: str, folder: Path | None) -> Path:
    return default_output_path(source, target, video_dir(source, folder))


def source_srt_for(media: Path, language: str, folder: Path | None) -> Path:
    """SRT ngôn ngữ gốc tạo từ video: <tên video>_<mã gốc>.srt trong thư mục riêng."""
    return video_dir(media, folder) / f"{media.stem}_{language}.srt"


def reuse_old_file(old: Path, new: Path) -> None:
    """Bản cũ lưu chung một thư mục: chép sang thư mục riêng để khỏi phải tạo lại."""
    if old != new and old.is_file() and not new.exists():
        shutil.copy2(old, new)


MEDIA_PATTERN = " ".join(f"*{suffix}" for suffix in MEDIA_SUFFIXES)

# Trang tải video người dùng tự thao tác (app chỉ mở trang + chép link, không tự tải).
DOWNLOAD_SITE = os.environ.get("DOWNLOAD_SITE_URL") or "https://tainhanhvideo.com/"
WATCH_TIMEOUT_SECONDS = 15 * 60
PARTIAL_SUFFIXES = (".crdownload", ".part", ".partial", ".download", ".tmp")
URL_RE = re.compile(r"https?://[^\s\"'<>，。]+")


def downloads_dir() -> Path:
    """Thư mục Downloads thật của Windows (kể cả khi đã đổi sang ổ khác)."""
    try:
        folder_id = uuid.UUID("{374DE290-123F-4565-9164-39C4925E467B}")
        buffer = ctypes.c_wchar_p()
        guid = ctypes.c_byte * 16
        result = ctypes.windll.shell32.SHGetKnownFolderPath(  # type: ignore[attr-defined]
            ctypes.byref(guid.from_buffer_copy(folder_id.bytes_le)), 0, None,
            ctypes.byref(buffer),
        )
        if result == 0 and buffer.value:
            path = Path(buffer.value)
            ctypes.windll.ole32.CoTaskMemFree(buffer)  # type: ignore[attr-defined]
            return path
    except (AttributeError, OSError, ValueError):
        pass
    return Path.home() / "Downloads"


def extract_url(text: str) -> str | None:
    """Lấy link từ đoạn chia sẻ của Douyin (thường kèm chữ, vd. '复制打开抖音 https://v.douyin.com/xx/')."""
    match = URL_RE.search(text)
    return match.group(0) if match else None


WAITING = "Chờ"
RUNNING = "Đang dịch"
DONE = "Xong"
FAILED = "Lỗi"

SETTINGS_PATH = Path(__file__).resolve().with_name("settings.json")


@dataclass
class Job:
    path: Path
    status: str = WAITING
    output: Path | None = None
    iid: str = field(default_factory=lambda: uuid.uuid4().hex)


@dataclass(frozen=True)
class RunSettings:
    """Cài đặt chụp lại lúc bấm Dịch; file thêm vào giữa chừng dùng chung cài đặt này."""
    source: str
    target: str
    provider: str
    use_glossary: bool
    asr_source: bool
    folder: Path | None


def load_settings() -> dict:
    try:
        data = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


class TranslatorApp:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        root.title("Blaze SRT Translator - Dịch phụ đề SRT")
        root.geometry("800x780")
        root.minsize(640, 520)

        # Hàng đợi: chỉ file trạng thái "Chờ" được dịch; file đã xong không bao giờ dịch lại
        # trừ khi người dùng thêm lại chính file đó.
        self.jobs: list[Job] = []
        self.jobs_lock = threading.Lock()
        self.running = False  # worker đang chạy (đọc/ghi khi giữ jobs_lock)
        self.run_settings: RunSettings | None = None
        self.events: queue.Queue = queue.Queue()
        self.worker: threading.Thread | None = None
        self.batch_done = 0
        self.batch_failed: list[str] = []

        self.source_labels = {_label(c, SOURCE_CHOICES): c for c in SOURCE_CHOICES}
        self.target_labels = {_label(c, TARGET_LANGUAGES): c for c in TARGET_LANGUAGES}
        self.provider_labels = {name: code for code, name in PROVIDERS.items()}

        saved = load_settings()
        source = saved.get("source") if saved.get("source") in SOURCE_CHOICES else DEFAULT_SOURCE
        target = saved.get("target") if saved.get("target") in TARGET_LANGUAGES else DEFAULT_TARGET
        provider = saved.get("provider") if saved.get("provider") in PROVIDERS else default_provider()
        output_dir = saved.get("output_dir") if isinstance(saved.get("output_dir"), str) else ""

        self.source_var = tk.StringVar(value=_label(source, SOURCE_CHOICES))
        self.target_var = tk.StringVar(value=_label(target, TARGET_LANGUAGES))
        self.provider_var = tk.StringVar(value=PROVIDERS[provider])
        self.output_dir_var = tk.StringVar(value=output_dir)
        self.glossary_var = tk.BooleanVar(value=saved.get("use_glossary", True) is not False)
        self.asr_var = tk.BooleanVar(value=saved.get("asr_source", True) is not False)
        self.status_var = tk.StringVar(value="Chọn file SRT hoặc video để bắt đầu.")
        self.link_var = tk.StringVar(value="")
        self.watch_job: str | None = None
        self.watch_dir: Path | None = None
        self.watch_since = 0.0
        self.watch_activity = 0.0
        self.watch_sizes: dict[Path, int] = {}
        self.watch_taken: set[Path] = set()

        self._build()
        for var in (
            self.source_var, self.target_var, self.provider_var, self.output_dir_var,
            self.glossary_var, self.asr_var,
        ):
            var.trace_add("write", lambda *_args: self.save_settings())
        root.protocol("WM_DELETE_WINDOW", self.on_close)
        root.after(100, self._poll)

    # ------------------------------------------------------------ cài đặt
    def save_settings(self) -> None:
        """Nhớ thư mục lưu, ngôn ngữ, cách dịch cho lần mở sau (settings.json cạnh app)."""
        data = {
            "source": self.source_labels.get(self.source_var.get(), DEFAULT_SOURCE),
            "target": self.target_labels.get(self.target_var.get(), DEFAULT_TARGET),
            "provider": self.provider_labels.get(self.provider_var.get(), default_provider()),
            "output_dir": self.output_dir_var.get().strip(),
            "use_glossary": bool(self.glossary_var.get()),
            "asr_source": bool(self.asr_var.get()),
        }
        try:
            SETTINGS_PATH.write_text(
                json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        except OSError:
            pass

    def on_close(self) -> None:
        if self.running and not messagebox.askyesno(
            "Đang dịch", "App đang dịch dở. Vẫn đóng (file đang dịch sẽ bị bỏ dở)?"
        ):
            return
        self.save_settings()
        self.root.destroy()

    # ------------------------------------------------------------------ UI
    def _build(self) -> None:
        pad = {"padx": 10, "pady": 4}
        self._build_link()
        frame = ttk.Frame(self.root, padding=10)
        frame.pack(fill="both", expand=True)
        frame.columnconfigure(1, weight=1)

        # Hàng đợi file
        ttk.Label(frame, text="Danh sách\nfile:").grid(row=0, column=0, sticky="nw", **pad)
        files_box = ttk.Frame(frame)
        files_box.grid(row=0, column=1, sticky="nsew", **pad)
        files_box.columnconfigure(0, weight=1)
        self.file_list = ttk.Treeview(
            files_box, columns=("status",), height=6, selectmode="extended"
        )
        self.file_list.heading("#0", text="File")
        self.file_list.heading("status", text="Trạng thái")
        self.file_list.column("#0", width=420, stretch=True)
        self.file_list.column("status", width=90, stretch=False, anchor="center")
        self.file_list.grid(row=0, column=0, sticky="nsew")
        self.file_list.bind("<Delete>", lambda _event: self.remove_selected())
        scroll = ttk.Scrollbar(files_box, orient="vertical", command=self.file_list.yview)
        scroll.grid(row=0, column=1, sticky="ns")
        self.file_list.configure(yscrollcommand=scroll.set)
        buttons = ttk.Frame(frame)
        buttons.grid(row=0, column=2, sticky="n", **pad)
        ttk.Button(buttons, text="Thêm file...", command=self.pick_files).pack(fill="x")
        ttk.Button(buttons, text="Bỏ file đã chọn", command=self.remove_selected).pack(
            fill="x", pady=(4, 0)
        )
        ttk.Button(buttons, text="Xóa danh sách", command=self.clear_files).pack(fill="x", pady=4)
        ttk.Button(
            buttons, text="Tên riêng giữ nguyên...", command=self.open_global_glossary
        ).pack(fill="x")

        # Ngôn ngữ
        ttk.Label(frame, text="Ngôn ngữ gốc:").grid(row=1, column=0, sticky="w", **pad)
        ttk.Combobox(
            frame, textvariable=self.source_var, values=list(self.source_labels),
            state="readonly", width=32,
        ).grid(row=1, column=1, sticky="w", **pad)

        ttk.Label(frame, text="Dịch sang:").grid(row=2, column=0, sticky="w", **pad)
        ttk.Combobox(
            frame, textvariable=self.target_var, values=list(self.target_labels),
            state="readonly", width=32,
        ).grid(row=2, column=1, sticky="w", **pad)

        ttk.Label(frame, text="Dịch bằng:").grid(row=3, column=0, sticky="w", **pad)
        ttk.Combobox(
            frame, textvariable=self.provider_var, values=list(self.provider_labels),
            state="readonly", width=32,
        ).grid(row=3, column=1, sticky="w", **pad)

        # Thư mục lưu
        ttk.Label(frame, text="Lưu vào:").grid(row=4, column=0, sticky="w", **pad)
        ttk.Entry(frame, textvariable=self.output_dir_var).grid(row=4, column=1, sticky="ew", **pad)
        ttk.Button(frame, text="Chọn thư mục...", command=self.pick_output_dir).grid(
            row=4, column=2, sticky="ew", **pad
        )
        ttk.Label(
            frame, foreground="#666",
            text="Mỗi video có thư mục riêng nằm trong đây. Để trống = tạo cạnh file gốc. App nhớ thư mục, ngôn ngữ "
            "và cách dịch cho lần mở sau.",
            wraplength=520,
        ).grid(row=5, column=1, columnspan=2, sticky="w", padx=10)

        # Tùy chọn chất lượng dịch
        options = ttk.Frame(frame)
        options.grid(row=6, column=1, columnspan=2, sticky="w", padx=10, pady=(8, 0))
        ttk.Checkbutton(
            options, variable=self.glossary_var,
            text="Tự lập bảng thuật ngữ để tên nhân vật, đồ vật thống nhất cả phim",
        ).pack(anchor="w")
        ttk.Checkbutton(
            options, variable=self.asr_var,
            text="File gốc tạo từ nhận dạng giọng nói (cho phép đoán lại chữ bị nhận sai)",
        ).pack(anchor="w")
        ttk.Label(
            options, foreground="#666",
            text="Bảng thuật ngữ lưu thành <tên>_thuat_ngu.txt trong thư mục của video. Sửa file đó rồi "
            "dịch lại để dùng đúng từ bạn muốn; xóa file để app lập lại.",
            wraplength=560,
        ).pack(anchor="w", pady=(2, 0))

        # Nút dịch + tiến độ
        action = ttk.Frame(frame)
        action.grid(row=7, column=0, columnspan=3, sticky="ew", padx=10, pady=(12, 4))
        action.columnconfigure(1, weight=1)
        self.translate_button = ttk.Button(action, text="Dịch", command=self.start)
        self.translate_button.grid(row=0, column=0, ipadx=20, ipady=4)
        self.progress = ttk.Progressbar(action, mode="determinate")
        self.progress.grid(row=0, column=1, sticky="ew", padx=10)
        self.open_button = ttk.Button(
            action, text="Mở thư mục", command=self.open_output_folder, state="disabled"
        )
        self.open_button.grid(row=0, column=2)
        ttk.Label(frame, textvariable=self.status_var).grid(
            row=8, column=0, columnspan=3, sticky="w", padx=10
        )

        # Nhật ký
        log_frame = ttk.LabelFrame(frame, text="Nhật ký")
        log_frame.grid(row=9, column=0, columnspan=3, sticky="nsew", padx=10, pady=(6, 0))
        frame.rowconfigure(9, weight=1)
        log_frame.columnconfigure(0, weight=1)
        log_frame.rowconfigure(0, weight=1)
        self.log_text = tk.Text(log_frame, height=10, wrap="word", state="disabled")
        self.log_text.grid(row=0, column=0, sticky="nsew")
        log_scroll = ttk.Scrollbar(log_frame, orient="vertical", command=self.log_text.yview)
        log_scroll.grid(row=0, column=1, sticky="ns")
        self.log_text.configure(yscrollcommand=log_scroll.set)

        self.last_output: Path | None = None

    def _build_link(self) -> None:
        box = ttk.LabelFrame(self.root, text="Link video (Douyin...) - tải qua web", padding=(10, 6))
        box.pack(fill="x", padx=10, pady=(10, 0))
        box.columnconfigure(0, weight=1)
        entry = ttk.Entry(box, textvariable=self.link_var)
        entry.grid(row=0, column=0, sticky="ew")
        entry.bind("<Return>", lambda _event: self.web_download())
        ttk.Button(box, text="Tải qua web", command=self.web_download).grid(
            row=0, column=1, padx=(8, 0)
        )
        self.stop_watch_button = ttk.Button(
            box, text="Dừng theo dõi", state="disabled",
            command=lambda: self.stop_watching("Đã dừng theo dõi thư mục tải về."),
        )
        self.stop_watch_button.grid(row=0, column=2, padx=(8, 0))
        ttk.Label(
            box, foreground="#666", wraplength=720,
            text=(
                f"Dán link rồi bấm Tải qua web: app chép link và mở {DOWNLOAD_SITE}. Bạn dán link "
                "(Ctrl+V) và bấm tải trên trang. Mỗi file về thư mục Downloads được tự thêm vào "
                "danh sách và dịch lần lượt; cứ dán link tiếp và bấm Tải qua web cho video sau."
            ),
        ).grid(row=1, column=0, columnspan=3, sticky="w", pady=(4, 0))

    # ------------------------------------------------------ tải qua web
    def web_download(self) -> None:
        url = extract_url(self.link_var.get())
        if not url:
            messagebox.showinfo("Thiếu link", "Hãy dán link video (vd. https://v.douyin.com/...).")
            return
        self.root.clipboard_clear()
        self.root.clipboard_append(url)
        self.root.update()  # giữ nội dung clipboard sau khi Tk trả quyền
        webbrowser.open(DOWNLOAD_SITE)
        self.link_var.set("")
        self._append_log(f"Đã chép link vào bộ nhớ tạm và mở {DOWNLOAD_SITE}. Dán link (Ctrl+V) "
                         "và bấm tải video/audio.")
        self.start_watching()

    def start_watching(self) -> None:
        self.watch_activity = time.time()
        if self.watch_job is not None:
            return  # đang theo dõi sẵn: chỉ gia hạn thời gian chờ
        self.watch_dir = downloads_dir()
        self.watch_since = time.time() - 2
        self.watch_sizes = {}
        self.stop_watch_button.configure(state="normal")
        self.status_var.set(f"Đang theo dõi file tải về trong {self.watch_dir} ...")
        self._append_log(f"Đang theo dõi thư mục {self.watch_dir}.")
        self.watch_job = self.root.after(1000, self._watch_tick)

    def stop_watching(self, message: str) -> None:
        if self.watch_job is not None:
            self.root.after_cancel(self.watch_job)
        self.watch_job = None
        self.stop_watch_button.configure(state="disabled")
        self.status_var.set(message)
        self._append_log(message)

    def _finished_downloads(self) -> list[Path]:
        """File media mới trong Downloads, đã tải xong (kích thước đứng yên qua 2 lần kiểm tra)."""
        assert self.watch_dir is not None
        try:
            entries = list(self.watch_dir.iterdir())
        except OSError:
            return []
        names = {entry.name.lower() for entry in entries}
        found: list[Path] = []
        for entry in entries:
            if entry in self.watch_taken:
                continue
            if entry.suffix.lower() not in MEDIA_SUFFIXES or not entry.is_file():
                continue
            try:
                stat = entry.stat()
            except OSError:
                continue
            if stat.st_mtime < self.watch_since:
                continue
            if any(f"{entry.name.lower()}{suffix}" in names for suffix in PARTIAL_SUFFIXES):
                continue  # Firefox: file đích + file .part khi đang tải
            previous = self.watch_sizes.get(entry)
            self.watch_sizes[entry] = stat.st_size
            if stat.st_size > 0 and previous == stat.st_size:
                found.append(entry)
        return found

    def _watch_tick(self) -> None:
        self.watch_job = None
        if time.time() - self.watch_activity > WATCH_TIMEOUT_SECONDS:
            self.stop_watching("Quá 15 phút không có file tải về mới, đã dừng theo dõi.")
            return
        for found in self._finished_downloads():
            self.watch_taken.add(found)
            self.watch_activity = time.time()
            self._append_log(f"Đã nhận file tải về: {found.name}")
            self.add_files([found])
            if not self.running:
                self.start(auto=True)
        self.watch_job = self.root.after(1000, self._watch_tick)

    # ------------------------------------------------------------ hàng đợi
    def add_files(self, paths: list[Path]) -> int:
        """Thêm file vào hàng đợi. File đã có mà xong/lỗi thì đặt lại thành Chờ (dịch lại)."""
        added = 0
        with self.jobs_lock:
            for path in paths:
                existing = next((job for job in self.jobs if job.path == path), None)
                if existing is None:
                    job = Job(path)
                    self.jobs.append(job)
                    self.file_list.insert("", "end", iid=job.iid, text=str(path), values=(WAITING,))
                    added += 1
                elif existing.status in (DONE, FAILED):
                    existing.status = WAITING
                    self.file_list.set(existing.iid, "status", WAITING)
                    added += 1
        if added and self.running:
            self._append_log(f"Đã thêm {added} file vào hàng đợi, sẽ dịch sau file hiện tại.")
        return added

    def _set_job_status(self, job: Job, status: str) -> None:
        job.status = status
        self.events.put(("job", (job.iid, status)))

    def waiting_jobs(self) -> list[Job]:
        with self.jobs_lock:
            return [job for job in self.jobs if job.status == WAITING]

    def pick_files(self) -> None:
        chosen = filedialog.askopenfilenames(
            title="Chọn file SRT hoặc video/audio",
            filetypes=[
                ("Phụ đề hoặc video/audio", f"*.srt {MEDIA_PATTERN}"),
                ("Phụ đề SRT", "*.srt"),
                ("Video/audio", MEDIA_PATTERN),
                ("Tất cả", "*.*"),
            ],
        )
        self.add_files([Path(name) for name in chosen])
        if not self.running:
            waiting = len(self.waiting_jobs())
            if waiting:
                self.status_var.set(f"{waiting} file đang chờ. Bấm Dịch.")

    def remove_selected(self) -> None:
        selected = set(self.file_list.selection())
        with self.jobs_lock:
            keep = []
            for job in self.jobs:
                if job.iid in selected and job.status != RUNNING:
                    self.file_list.delete(job.iid)
                else:
                    keep.append(job)
            self.jobs = keep

    def clear_files(self) -> None:
        """Xóa mọi file khỏi danh sách, trừ file đang dịch."""
        with self.jobs_lock:
            keep = []
            for job in self.jobs:
                if job.status == RUNNING:
                    keep.append(job)
                else:
                    self.file_list.delete(job.iid)
            self.jobs = keep
        if not self.running:
            self.status_var.set("Chọn file SRT hoặc video để bắt đầu.")

    def pick_output_dir(self) -> None:
        folder = filedialog.askdirectory(
            title="Chọn thư mục lưu file dịch",
            initialdir=self.output_dir_var.get().strip() or None,
        )
        if folder:
            self.output_dir_var.set(folder)

    def open_global_glossary(self) -> None:
        """Mở từ điển tên riêng chung (tên game, phim, nhân vật...) để người dùng thêm/sửa."""
        path = ensure_global_glossary()
        os.startfile(path)  # type: ignore[attr-defined]

    def open_output_folder(self) -> None:
        if self.last_output and self.last_output.parent.exists():
            os.startfile(self.last_output.parent)  # type: ignore[attr-defined]

    def busy(self) -> bool:
        return self.running

    def log(self, message: str) -> None:
        self.events.put(("log", message))

    def _append_log(self, message: str) -> None:
        self.log_text.configure(state="normal")
        self.log_text.insert("end", message + "\n")
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def _read_settings(self) -> RunSettings | None:
        source = self.source_labels[self.source_var.get()]
        target = self.target_labels[self.target_var.get()]
        if source == target:
            messagebox.showwarning("Trùng ngôn ngữ", "Ngôn ngữ gốc và ngôn ngữ đích đang giống nhau.")
            return None
        folder_text = self.output_dir_var.get().strip()
        folder = Path(folder_text) if folder_text else None
        if folder and not folder.is_dir():
            messagebox.showwarning("Sai thư mục", f"Không tìm thấy thư mục:\n{folder}")
            return None
        return RunSettings(
            source=source, target=target,
            provider=self.provider_labels[self.provider_var.get()],
            use_glossary=self.glossary_var.get(), asr_source=self.asr_var.get(), folder=folder,
        )

    def start(self, auto: bool = False) -> None:
        """Dịch lần lượt các file đang Chờ. File thêm vào trong lúc chạy cũng được dịch tiếp."""
        if self.running:
            return
        waiting = self.waiting_jobs()
        if not waiting:
            if not auto:
                messagebox.showinfo("Thiếu file", "Không có file nào đang chờ dịch. Hãy thêm file.")
            return
        settings = self._read_settings()
        if settings is None:
            return
        if settings.source not in STT_LANGUAGES and any(is_media(job.path) for job in waiting):
            supported = ", ".join(STT_LANGUAGES.values())
            if not messagebox.askokcancel(
                "Nhận dạng giọng nói",
                f"Blaze STT chỉ nhận dạng được: {supported}.\n"
                "Với video, app sẽ nhận dạng giọng nói theo Tiếng Trung. Tiếp tục?",
            ):
                return
        existing = [
            out for out in (
                output_path_for(job.path, settings.target, settings.folder) for job in waiting
            ) if out.exists()
        ]
        if existing and not messagebox.askyesno(
            "Ghi đè?",
            f"{len(existing)} file kết quả đã tồn tại (vd. {existing[0].name}).\nGhi đè lên?",
        ):
            return

        self.save_settings()
        self.run_settings = settings
        self.batch_done = 0
        self.batch_failed = []
        with self.jobs_lock:
            self.running = True
        self.translate_button.configure(state="disabled")
        self.progress.configure(value=0, maximum=100)
        self.worker = threading.Thread(target=self._run, args=(settings,), daemon=True)
        self.worker.start()

    def _next_job(self) -> Job | None:
        """Lấy file Chờ kế tiếp; hết file thì tắt cờ running (trong cùng khóa để không sót file)."""
        with self.jobs_lock:
            for job in self.jobs:
                if job.status == WAITING:
                    job.status = RUNNING
                    return job
            self.running = False
            return None

    def _queue_position(self) -> tuple[int, int]:
        with self.jobs_lock:
            finished = sum(1 for job in self.jobs if job.status in (DONE, FAILED))
            pending = sum(1 for job in self.jobs if job.status in (WAITING, RUNNING))
        return finished, pending

    def _run(self, settings: RunSettings) -> None:
        while True:
            job = self._next_job()
            if job is None:
                break
            self.events.put(("job", (job.iid, RUNNING)))
            ok, output = self._translate_one(job.path, settings)
            job.output = output
            self._set_job_status(job, DONE if ok else FAILED)
            self.events.put(("result", (ok, job.path.name, output)))
        self.events.put(("finished", None))

    def _translate_one(self, src: Path, settings: RunSettings) -> tuple[bool, Path | None]:
        out = output_path_for(src, settings.target, settings.folder)
        finished, pending = self._queue_position()
        label = f"{finished + 1}/{finished + pending}"
        self.events.put(("status", f"Đang dịch file {label}: {src.name}"))
        self.log(f"=== {src.name} → {out.name}")
        self.events.put(("progress", 0))

        media = is_media(src)
        # Video: nửa đầu thanh tiến độ cho nhận dạng giọng nói, nửa sau cho dịch.
        phases = (0.0, 0.5, 1.0) if media else (0.0, 0.0, 1.0)

        def reporter(phase: int):
            low, high = phases[phase], phases[phase + 1]

            def progress(done: int, total: int) -> None:
                part = low + (high - low) * (done / total if total else 1)
                self.events.put(("progress", part * 100))

            return progress

        try:
            out.parent.mkdir(parents=True, exist_ok=True)
            base = settings.folder or src.parent
            srt_source = src
            file_source_language = settings.source
            file_asr = settings.asr_source
            if media:
                stt_language = stt_language_for(settings.source)
                srt_source = source_srt_for(src, stt_language, settings.folder)
                file_source_language = stt_language
                reuse_old_file(base / srt_source.name, srt_source)
                file_asr = True  # phụ đề từ nhận dạng giọng nói luôn có thể sai chữ
                if srt_source.is_file():
                    self.log(
                        f"Dùng lại phụ đề gốc đã nhận dạng trước đó: {srt_source.name} "
                        "(xóa file này nếu muốn nhận dạng lại)."
                    )
                else:
                    self.events.put(("status", f"Đang nhận dạng giọng nói {label}: {src.name}"))
                    lines = transcribe_to_srt(
                        src, srt_source, stt_language, log=self.log, progress=reporter(0)
                    )
                    self.log(f"Đã tạo phụ đề gốc {lines} dòng → {srt_source.name}")
                self.events.put(("status", f"Đang dịch file {label}: {src.name}"))
            glossary_path = out.parent / glossary_path_for(srt_source).name
            # Video: SRT/bảng thuật ngữ cũ ở thư mục lưu. SRT: bảng thuật ngữ cũ cạnh file gốc.
            old_dir = base if media else src.parent
            reuse_old_file(old_dir / glossary_path.name, glossary_path)
            count = translate_srt(
                srt_source, out, settings.target, settings.provider, log=self.log,
                progress=reporter(1), source_language=file_source_language,
                use_glossary=settings.use_glossary, asr_source=file_asr,
                glossary_path=glossary_path,
            )
        except (ToolError, ValueError, OSError) as exc:
            self.log(f"Lỗi: {exc}")
            return False, None
        except Exception as exc:  # noqa: BLE001 - báo mọi lỗi lên giao diện
            self.log(f"Lỗi không mong muốn: {exc!r}")
            return False, None
        self.log(f"Xong: {count} dòng → {out}")
        return True, out

    def _poll(self) -> None:
        try:
            while True:
                kind, value = self.events.get_nowait()
                if kind == "log":
                    self._append_log(value)
                elif kind == "status":
                    self.status_var.set(value)
                elif kind == "progress":
                    self.progress.configure(value=value)
                elif kind == "job":
                    iid, status = value
                    if self.file_list.exists(iid):
                        self.file_list.set(iid, "status", status)
                elif kind == "result":
                    ok, name, output = value
                    if ok:
                        self.batch_done += 1
                        self.last_output = output
                        self.open_button.configure(state="normal")
                    else:
                        self.batch_failed.append(name)
                elif kind == "finished":
                    self._finish_batch()
        except queue.Empty:
            pass
        self.root.after(100, self._poll)

    def _finish_batch(self) -> None:
        if self.running:
            return  # đã có lượt dịch mới bắt đầu ngay sau khi worker cũ kết thúc
        self.translate_button.configure(state="normal")
        done, failed = self.batch_done, self.batch_failed
        self.progress.configure(value=100 if done else 0)
        if failed:
            self.status_var.set(f"Xong {done} file, lỗi {len(failed)} file.")
            messagebox.showwarning(
                "Có lỗi", "Không dịch được:\n" + "\n".join(failed)
                + "\n\nXem chi tiết trong Nhật ký."
            )
        else:
            self.status_var.set(f"Đã dịch xong {done} file.")
        if self.waiting_jobs():  # file thêm vào đúng lúc worker vừa kết thúc
            self.start(auto=True)


def main() -> None:
    root = tk.Tk()
    try:
        ttk.Style(root).theme_use("vista")
    except tk.TclError:
        pass
    TranslatorApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
