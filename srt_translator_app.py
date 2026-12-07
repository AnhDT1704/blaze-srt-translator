"""Ứng dụng dịch phụ đề: chọn file SRT hoặc video/audio → nhận file SRT đã dịch.

Video/audio được nhận dạng giọng nói bằng Blaze STT thành SRT ngôn ngữ gốc trước, rồi dịch.
Mặc định: tiếng Trung → tiếng Việt. Giữ nguyên số thứ tự và thời gian từng dòng.
Dùng BLAZE_API_KEY (hoặc OPENAI_API_KEY) trong file .env cùng thư mục.
"""

from __future__ import annotations

import os
import queue
import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from srt_translate import (
    PROVIDER_BLAZE,
    PROVIDER_OPENAI,
    TARGET_LANGUAGES,
    ToolError,
    default_output_path,
    ensure_global_glossary,
    glossary_path_for,
    translate_srt,
)
from srt_stt import MEDIA_SUFFIXES, STT_LANGUAGES, is_media, stt_language_for, transcribe_to_srt

AUTO = "auto"
SOURCE_CHOICES: dict[str, str] = {"zh": "Tiếng Trung", AUTO: "Tự nhận diện"}
SOURCE_CHOICES.update({code: name for code, name in TARGET_LANGUAGES.items() if code != "zh"})
PROVIDERS = {PROVIDER_BLAZE: "Blaze", PROVIDER_OPENAI: "ChatGPT (cần OPENAI_API_KEY)"}
DEFAULT_SOURCE = "zh"
DEFAULT_TARGET = "vi"


def _label(code: str, names: dict[str, str]) -> str:
    return f"{names[code]} ({code})" if code != AUTO else names[code]


def output_path_for(source: Path, target: str, folder: Path | None) -> Path:
    return default_output_path(source, target, folder)


def source_srt_for(media: Path, language: str, folder: Path | None) -> Path:
    """SRT ngôn ngữ gốc tạo từ video: <tên video>_<mã gốc>.srt."""
    return (folder or media.parent) / f"{media.stem}_{language}.srt"


MEDIA_PATTERN = " ".join(f"*{suffix}" for suffix in MEDIA_SUFFIXES)


class TranslatorApp:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        root.title("Blaze SRT Translator - Dịch phụ đề SRT")
        root.geometry("780x640")
        root.minsize(620, 460)

        self.files: list[Path] = []
        self.events: queue.Queue = queue.Queue()
        self.worker: threading.Thread | None = None

        self.source_labels = {_label(c, SOURCE_CHOICES): c for c in SOURCE_CHOICES}
        self.target_labels = {_label(c, TARGET_LANGUAGES): c for c in TARGET_LANGUAGES}
        self.provider_labels = {name: code for code, name in PROVIDERS.items()}

        self.source_var = tk.StringVar(value=_label(DEFAULT_SOURCE, SOURCE_CHOICES))
        self.target_var = tk.StringVar(value=_label(DEFAULT_TARGET, TARGET_LANGUAGES))
        self.provider_var = tk.StringVar(value=PROVIDERS[PROVIDER_BLAZE])
        self.output_dir_var = tk.StringVar(value="")
        self.glossary_var = tk.BooleanVar(value=True)
        self.asr_var = tk.BooleanVar(value=True)
        self.status_var = tk.StringVar(value="Chọn file SRT hoặc video để bắt đầu.")

        self._build()
        root.after(100, self._poll)

    # ------------------------------------------------------------------ UI
    def _build(self) -> None:
        pad = {"padx": 10, "pady": 4}
        frame = ttk.Frame(self.root, padding=10)
        frame.pack(fill="both", expand=True)
        frame.columnconfigure(1, weight=1)

        # File đầu vào
        ttk.Label(frame, text="File SRT\nhoặc video:").grid(row=0, column=0, sticky="nw", **pad)
        files_box = ttk.Frame(frame)
        files_box.grid(row=0, column=1, sticky="nsew", **pad)
        files_box.columnconfigure(0, weight=1)
        self.file_list = tk.Listbox(files_box, height=5, activestyle="none")
        self.file_list.grid(row=0, column=0, sticky="nsew")
        scroll = ttk.Scrollbar(files_box, orient="vertical", command=self.file_list.yview)
        scroll.grid(row=0, column=1, sticky="ns")
        self.file_list.configure(yscrollcommand=scroll.set)
        buttons = ttk.Frame(frame)
        buttons.grid(row=0, column=2, sticky="n", **pad)
        ttk.Button(buttons, text="Chọn file...", command=self.pick_files).pack(fill="x")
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
            frame, text="Để trống = lưu cạnh file gốc, tên dạng <tên>_vi.srt",
            foreground="#666",
        ).grid(row=5, column=1, sticky="w", padx=10)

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
            text="Bảng thuật ngữ lưu thành <tên>_thuat_ngu.txt cạnh file gốc. Sửa file đó rồi "
            "dịch lại để dùng đúng từ bạn muốn; xóa file để app lập lại.",
            wraplength=560,
        ).pack(anchor="w", pady=(2, 0))

        # Nút dịch + tiến độ
        action = ttk.Frame(frame)
        action.grid(row=7,column=0, columnspan=3, sticky="ew", padx=10, pady=(12, 4))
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

    # ------------------------------------------------------------ actions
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
        for name in chosen:
            path = Path(name)
            if path not in self.files:
                self.files.append(path)
                self.file_list.insert("end", str(path))
        if self.files:
            self.status_var.set(f"Đã chọn {len(self.files)} file. Bấm Dịch.")

    def clear_files(self) -> None:
        if self.busy():
            return
        self.files.clear()
        self.file_list.delete(0, "end")
        self.status_var.set("Chọn file SRT hoặc video để bắt đầu.")

    def pick_output_dir(self) -> None:
        folder = filedialog.askdirectory(title="Chọn thư mục lưu file dịch")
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
        return self.worker is not None and self.worker.is_alive()

    def log(self, message: str) -> None:
        self.events.put(("log", message))

    def _append_log(self, message: str) -> None:
        self.log_text.configure(state="normal")
        self.log_text.insert("end", message + "\n")
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def start(self) -> None:
        if self.busy():
            return
        if not self.files:
            messagebox.showinfo("Thiếu file", "Hãy chọn ít nhất một file SRT hoặc video.")
            return
        source = self.source_labels[self.source_var.get()]
        target = self.target_labels[self.target_var.get()]
        if source == target:
            messagebox.showwarning("Trùng ngôn ngữ", "Ngôn ngữ gốc và ngôn ngữ đích đang giống nhau.")
            return
        provider = self.provider_labels[self.provider_var.get()]
        folder_text = self.output_dir_var.get().strip()
        folder = Path(folder_text) if folder_text else None
        if folder and not folder.is_dir():
            messagebox.showwarning("Sai thư mục", f"Không tìm thấy thư mục:\n{folder}")
            return
        if source not in STT_LANGUAGES and any(is_media(path) for path in self.files):
            supported = ", ".join(STT_LANGUAGES.values())
            if not messagebox.askokcancel(
                "Nhận dạng giọng nói",
                f"Blaze STT chỉ nhận dạng được: {supported}.\n"
                "Với video, app sẽ nhận dạng giọng nói theo Tiếng Trung. Tiếp tục?",
            ):
                return

        jobs = [(path, output_path_for(path, target, folder)) for path in self.files]
        existing = [out for _, out in jobs if out.exists()]
        if existing and not messagebox.askyesno(
            "Ghi đè?",
            f"{len(existing)} file kết quả đã tồn tại (vd. {existing[0].name}).\nGhi đè lên?",
        ):
            return

        self.translate_button.configure(state="disabled")
        self.open_button.configure(state="disabled")
        self.progress.configure(value=0, maximum=100)
        self.worker = threading.Thread(
            target=self._run,
            args=(
                jobs, source, target, provider, self.glossary_var.get(), self.asr_var.get(), folder,
            ),
            daemon=True,
        )
        self.worker.start()

    def _run(
        self, jobs: list[tuple[Path, Path]], source: str, target: str, provider: str,
        use_glossary: bool, asr_source: bool, folder: Path | None = None,
    ) -> None:
        done_files = 0
        failed: list[str] = []
        for number, (src, out) in enumerate(jobs, 1):
            self.events.put(("status", f"Đang dịch file {number}/{len(jobs)}: {src.name}"))
            self.log(f"=== {src.name} → {out.name}")

            media = is_media(src)
            # Video: nửa đầu thanh tiến độ cho nhận dạng giọng nói, nửa sau cho dịch.
            phases = (0.0, 0.5, 1.0) if media else (0.0, 0.0, 1.0)

            def reporter(phase: int, number: int = number):
                low, high = phases[phase], phases[phase + 1]

                def progress(done: int, total: int) -> None:
                    part = low + (high - low) * (done / total if total else 1)
                    self.events.put(("progress", ((number - 1) + part) / len(jobs) * 100))

                return progress

            try:
                srt_source = src
                file_source_language = source
                file_asr = asr_source
                if media:
                    stt_language = stt_language_for(source)
                    srt_source = source_srt_for(src, stt_language, folder)
                    file_source_language = stt_language
                    file_asr = True  # phụ đề từ nhận dạng giọng nói luôn có thể sai chữ
                    if srt_source.is_file():
                        self.log(
                            f"Dùng lại phụ đề gốc đã nhận dạng trước đó: {srt_source.name} "
                            "(xóa file này nếu muốn nhận dạng lại)."
                        )
                    else:
                        self.events.put(
                            ("status", f"Đang nhận dạng giọng nói {number}/{len(jobs)}: {src.name}")
                        )
                        lines = transcribe_to_srt(
                            src, srt_source, stt_language, log=self.log, progress=reporter(0)
                        )
                        self.log(f"Đã tạo phụ đề gốc {lines} dòng → {srt_source.name}")
                    self.events.put(("status", f"Đang dịch file {number}/{len(jobs)}: {src.name}"))
                count = translate_srt(
                    srt_source, out, target, provider, log=self.log, progress=reporter(1),
                    source_language=file_source_language, use_glossary=use_glossary,
                    asr_source=file_asr, glossary_path=glossary_path_for(srt_source),
                )
            except (ToolError, ValueError, OSError) as exc:
                failed.append(src.name)
                self.log(f"Lỗi: {exc}")
                continue
            except Exception as exc:  # noqa: BLE001 - báo mọi lỗi lên giao diện
                failed.append(src.name)
                self.log(f"Lỗi không mong muốn: {exc!r}")
                continue
            done_files += 1
            self.events.put(("output", out))
            self.log(f"Xong: {count} dòng → {out}")
        self.events.put(("finished", (done_files, failed)))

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
                elif kind == "output":
                    self.last_output = value
                    self.open_button.configure(state="normal")
                elif kind == "finished":
                    done, failed = value
                    self.translate_button.configure(state="normal")
                    self.progress.configure(value=100 if done else 0)
                    if failed:
                        self.status_var.set(f"Xong {done} file, lỗi {len(failed)} file.")
                        messagebox.showwarning(
                            "Có lỗi", "Không dịch được:\n" + "\n".join(failed)
                            + "\n\nXem chi tiết trong Nhật ký."
                        )
                    else:
                        self.status_var.set(f"Đã dịch xong {done} file.")
        except queue.Empty:
            pass
        self.root.after(100, self._poll)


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
