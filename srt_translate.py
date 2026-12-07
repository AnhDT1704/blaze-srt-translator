"""Dịch phụ đề SRT bằng Blaze (hoặc ChatGPT), giữ nguyên số thứ tự và thời gian.

Dùng trong giao diện srt_translator_app.py hoặc chạy trực tiếp:

    python srt_translate.py "phim.srt" --from zh --to vi
"""
from __future__ import annotations

import argparse
import os
import re
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import requests
from dotenv import dotenv_values

APP_DIR = Path(__file__).resolve().parent
ENV_PATH = APP_DIR / ".env"

BLAZE_TRANSLATE_URL = "https://api.blaze.vn/v1/translate-advanced"
OPENAI_CHAT_URL = "https://api.openai.com/v1/chat/completions"
DEFAULT_OPENAI_MODEL = "gpt-5-mini"

TIMESTAMP_RE = re.compile(
    r"^\s*(\d{2}:\d{2}:\d{2},\d{3})\s+-->\s+"
    r"(\d{2}:\d{2}:\d{2},\d{3})(?:\s+.*)?$"
)

TARGET_LANGUAGES: dict[str, str] = {
    "vi": "Tiếng Việt",
    "en": "Tiếng Anh",
    "zh": "Tiếng Trung",
    "ja": "Tiếng Nhật",
    "ko": "Tiếng Hàn",
    "th": "Tiếng Thái",
    "lo": "Tiếng Lào",
    "km": "Tiếng Khmer",
    "id": "Tiếng Indonesia",
    "ms": "Tiếng Malaysia",
    "tl": "Tiếng Tagalog (Philippines)",
    "hi": "Tiếng Hindi",
    "fr": "Tiếng Pháp",
    "de": "Tiếng Đức",
    "es": "Tiếng Tây Ban Nha",
    "pt": "Tiếng Bồ Đào Nha",
    "it": "Tiếng Ý",
    "ru": "Tiếng Nga",
    "ar": "Tiếng Ả Rập",
}

LANGUAGE_NAMES_EN: dict[str, str] = {
    "vi": "Vietnamese", "en": "English", "zh": "Simplified Chinese",
    "ja": "Japanese", "ko": "Korean", "th": "Thai", "lo": "Lao", "km": "Khmer",
    "id": "Indonesian", "ms": "Malay", "tl": "Tagalog", "hi": "Hindi",
    "fr": "French", "de": "German", "es": "Spanish", "pt": "Portuguese",
    "it": "Italian", "ru": "Russian", "ar": "Arabic",
}

PROVIDER_BLAZE = "blaze"

PROVIDER_OPENAI = "openai"

TRANSLATE_BATCH = 80  # Gửi cả đoạn dài để model hiểu ngữ cảnh/xưng hô.

TRANSLATE_FALLBACK_BATCH = 20

RETRY_STATUS = {429, 500, 502, 503, 504}

CONTEXT_LINES = 12  # Số câu đã dịch gửi kèm làm ngữ cảnh cho lô tiếp theo.

GENDER_TAGS = {"male": "male", "female": "female"}

TAG_RE = re.compile(r"^\((?:male|female|unknown|nam|nữ|\?)\)\s*", re.IGNORECASE)

MARKER_RE = re.compile(r"^\s*\[(\d+)\]\s?(.*)$")

LogFn = Callable[[str], None]

ProgressFn = Callable[[int, int], None]


@dataclass(frozen=True)
class Cue:
    index: int
    start_ms: int
    end_ms: int
    text: str


def parse_timestamp(value: str) -> int:
    hours, minutes, remainder = value.split(":")
    seconds, milliseconds = remainder.split(",")
    return (
        ((int(hours) * 60 + int(minutes)) * 60 + int(seconds)) * 1000
        + int(milliseconds)
    )


def parse_srt(path: Path) -> list[Cue]:
    content = path.read_text(encoding="utf-8-sig")
    blocks = re.split(r"\r?\n\s*\r?\n", content.strip())
    cues: list[Cue] = []

    for block_number, block in enumerate(blocks, start=1):
        lines = block.splitlines()
        timing_line = next(
            (line_index for line_index, line in enumerate(lines) if TIMESTAMP_RE.match(line)),
            None,
        )
        if timing_line is None:
            raise ValueError(f"SRT block {block_number} has no valid timestamp line.")

        match = TIMESTAMP_RE.match(lines[timing_line])
        assert match is not None
        start_ms = parse_timestamp(match.group(1))
        end_ms = parse_timestamp(match.group(2))
        text = "\n".join(lines[timing_line + 1 :]).strip()
        if end_ms <= start_ms:
            raise ValueError(f"SRT block {block_number} ends before it starts.")
        if not text:
            raise ValueError(f"SRT block {block_number} has no subtitle text.")

        cues.append(Cue(len(cues) + 1, start_ms, end_ms, text))

    if not cues:
        raise ValueError(f"No subtitle cues found in {path}.")

    for previous, current in zip(cues, cues[1:]):
        if current.start_ms < previous.start_ms:
            raise ValueError(
                f"Subtitle cue {current.index} starts before cue {previous.index}; "
                "cues must be in chronological order."
            )

    return cues


class ToolError(RuntimeError):
    """Lỗi hiển thị được cho người dùng."""


def _noop_log(_message: str) -> None:
    pass


def _noop_progress(_done: int, _total: int) -> None:
    pass


def env_value(name: str) -> str | None:
    value = dotenv_values(ENV_PATH).get(name) or os.environ.get(name)
    if isinstance(value, str) and value.strip():
        return value.strip().strip('"').strip("'")
    return None


def format_timestamp(ms: int) -> str:
    ms = max(int(ms), 0)
    hours, remainder = divmod(ms, 3_600_000)
    minutes, remainder = divmod(remainder, 60_000)
    seconds, millis = divmod(remainder, 1000)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d},{millis:03d}"


def write_srt(cues: list[Cue], path: Path) -> None:
    blocks = [
        f"{number}\n{format_timestamp(cue.start_ms)} --> {format_timestamp(cue.end_ms)}\n{cue.text.strip()}"
        for number, cue in enumerate(cues, start=1)
    ]
    path.write_text("\n\n".join(blocks) + "\n", encoding="utf-8")


def _post_with_retry(
    send: Callable[[], requests.Response], what: str, log: LogFn, attempts: int = 5
) -> requests.Response:
    delay = 3.0
    for attempt in range(1, attempts + 1):
        try:
            response = send()
        except requests.RequestException as exc:
            if attempt == attempts:
                raise ToolError(f"Lỗi kết nối khi {what}: {exc}") from exc
            log(f"Lỗi kết nối khi {what}, thử lại sau {delay:.0f} giây ({attempt}/{attempts})...")
        else:
            if response.status_code not in RETRY_STATUS or attempt == attempts:
                return response
            retry_after = response.headers.get("Retry-After")
            wait = float(retry_after) if retry_after and retry_after.isdigit() else delay
            try:  # Blaze ghi thời gian chờ trong body: {"detail": {"retry_after_seconds": 42.9}}
                detail = response.json().get("detail")
                if isinstance(detail, dict) and detail.get("retry_after_seconds"):
                    wait = float(detail["retry_after_seconds"]) + 1
            except (ValueError, AttributeError, TypeError):
                pass
            log(
                f"Máy chủ trả HTTP {response.status_code} khi {what}, "
                f"thử lại sau {wait:.0f} giây ({attempt}/{attempts})..."
            )
            delay = wait
        time.sleep(delay)
        delay = min(delay * 2, 60)
    raise AssertionError("unreachable")


def _numbered(texts: list[str], tags: list[str | None] | None = None) -> str:
    lines = []
    for number, text in enumerate(texts, start=1):
        tag = f"({GENDER_TAGS.get(tags[number - 1] or '', 'unknown')}) " if tags else ""
        lines.append(f"[{number}] {tag}{' '.join(text.split())}")
    return "\n".join(lines)


def _parse_numbered(output: str, expected: int) -> list[str] | None:
    found: dict[int, str] = {}
    current: int | None = None
    for line in output.splitlines():
        match = MARKER_RE.match(line)
        if match:
            current = int(match.group(1))
            found[current] = TAG_RE.sub("", match.group(2).strip())
        elif current is not None and line.strip():
            found[current] = f"{found[current]} {line.strip()}".strip()
    if set(found) != set(range(1, expected + 1)):
        return None
    if any(not found[number] for number in found):
        return None
    return [found[number] for number in range(1, expected + 1)]


PROPER_NAME_RULE = (
    "Do NOT translate titles and brand names: names of games, films, shows, apps, channels, "
    "brands and products must use their official international name (usually the English title, "
    "e.g. the horror game 恐怖老奶奶 / 恐怖奶奶 is 'Granny', 恐怖老奶奶2 is 'Granny 2', "
    "波比的游戏时间 is 'Poppy Playtime'), never a literal translation. Words already written in "
    "Latin letters (names, English words, usernames) stay exactly as written."
)


def _instructions(
    target: str, tagged: bool = False, context: str = "", source: str = "auto", extra: str = ""
) -> str:
    name = LANGUAGE_NAMES_EN.get(target, target)
    source_part = (
        f" from {LANGUAGE_NAMES_EN.get(source, source)}" if source and source != "auto" else ""
    )
    rules = [
        f"You translate the dialogue of a film/drama{source_part} into natural spoken {name} "
        "for dubbing.",
        "First read ALL the lines to understand the story, who the characters are, their genders, "
        "ages and relationships (family, spouses, neighbours, boss/staff, older/younger).",
        "Each line starts with a marker like [1]. Translate every line separately and keep its marker. "
        "Output exactly one line per input line, in the same order, with the same markers, and nothing "
        "else. Do not merge, split, skip or explain lines.",
    ]
    if tagged:
        rules.append(
            "After the marker, (male)/(female) is the gender of the person speaking that line "
            "((unknown) = not detected). Use it only to choose pronouns; do not output the tag."
        )
    if target == "vi":
        rules.append(
            "Vietnamese pronouns (xưng hô) MUST stay consistent: decide once how each pair of "
            "characters addresses each other (e.g. anh/em, chị/em, tôi/cô, tôi/cậu, mày/tao, "
            "con/bố) from their relationship, and keep exactly that pairing in every line of the "
            "whole script. Only change it if the story clearly changes the relationship."
        )
    else:
        rules.append("Keep how characters address each other consistent across the whole script.")
    rules.append(
        "Keep character names consistent (same romanization every time). Keep lines concise and "
        "natural for voice-over."
    )
    rules.append(PROPER_NAME_RULE)
    if extra:
        rules.append(extra)
    if context:
        rules.append(
            "Earlier lines of the same script and how they were already translated (for context "
            "only, do not output them; keep the same pronouns and names):\n" + context
        )
    return "\n".join(rules)


def _blaze_call(
    text: str, source: str, target: str, requirements: str, blaze_key: str, log: LogFn
) -> str:
    body = {
        "text": text,
        "source_language": source or "auto",
        "target_language": target,
        "format": "TEXT",
        "additional_requirements": requirements,
        "stream": False,
    }
    response = _post_with_retry(
        lambda: requests.post(
            BLAZE_TRANSLATE_URL,
            headers={"Authorization": f"Bearer {blaze_key}"},
            json=body,
            timeout=(20, 300),
        ),
        "gọi Blaze dịch",
        log,
    )
    if response.status_code == 401:
        raise ToolError("BLAZE_API_KEY không hợp lệ hoặc đã hết hạn.")
    if response.status_code != 200:
        raise ToolError(f"Blaze dịch lỗi HTTP {response.status_code}: {response.text[:400]}")
    try:
        return str(response.json().get("translation_text") or "")
    except ValueError as exc:
        raise ToolError("Blaze dịch trả về dữ liệu không phải JSON.") from exc


def _openai_call(system: str, user: str, openai_key: str, model: str, log: LogFn) -> str:
    body = {
        "model": model,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
    }
    response = _post_with_retry(
        lambda: requests.post(
            OPENAI_CHAT_URL,
            headers={"Authorization": f"Bearer {openai_key}"},
            json=body,
            timeout=(20, 300),
        ),
        "gọi ChatGPT",
        log,
    )
    if response.status_code != 200:
        detail = response.text[:400]
        try:
            error = response.json().get("error") or {}
            detail = error.get("message") or detail
            code = error.get("code") or ""
        except ValueError:
            code = ""
        if response.status_code == 401:
            raise ToolError("OPENAI_API_KEY không hợp lệ. Kiểm tra lại key trong file .env.")
        if code == "insufficient_quota":
            raise ToolError(
                "Tài khoản OpenAI API chưa có số dư. Gói ChatGPT (Go/Plus) không dùng "
                "được cho API; cần nạp tiền tại platform.openai.com → Billing."
            )
        if code == "model_not_found":
            raise ToolError(
                f"Model '{model}' không dùng được với key này. Đổi OPENAI_MODEL trong .env."
            )
        raise ToolError(f"ChatGPT lỗi HTTP {response.status_code}: {detail}")
    try:
        return str(response.json()["choices"][0]["message"]["content"] or "")
    except (ValueError, KeyError, IndexError) as exc:
        raise ToolError("ChatGPT trả về dữ liệu không đúng định dạng.") from exc


# ---------------------------------------------------------------------------
# Bảng thuật ngữ: lập 1 lần từ cả kịch bản, dùng cho mọi lô để tên gọi nhất quán.
# ---------------------------------------------------------------------------

GlossaryEntry = tuple[str, str, str]  # (chữ trong file gốc, chữ gốc đã sửa, bản dịch)
GLOSSARY_MAX = 60
GLOSSARY_HEADER = """# Bảng thuật ngữ cho lần dịch file phụ đề cùng tên.
# Mỗi dòng: chữ trong file gốc => chữ đúng (nếu file gốc nhận dạng sai) => bản dịch
# Sửa bản dịch ở cột cuối rồi bấm Dịch lại: app sẽ dùng đúng các từ này cho cả phim.
# Xóa file này để app tự lập lại bảng mới.
"""


def _glossary_request(target: str, asr_source: bool) -> str:
    name = LANGUAGE_NAMES_EN.get(target, target)
    rules = [
        "Do NOT translate the text. Read the whole subtitle script and output ONLY a glossary of "
        "the recurring characters (how they are called), proper names, items, tools, places and "
        "game/story terms.",
    ]
    if asr_source:
        rules.append(
            "The script comes from automatic speech recognition, so many words are written with "
            "WRONG characters that only sound alike (e.g. 保野柜 is really 保险柜, 二了 is really "
            "二老, 兰山钥匙 is really 蓝色钥匙). Use the story context to find the correct word "
            "for every entry, and add a separate entry for EVERY wrong spelling found in the "
            "script, all mapped to the same correct word and the same translation."
        )
    rules.append(
        "Format, one entry per line: <term exactly as written in the script> => <correct "
        f"spelling> => <{name} translation>. Choose exactly ONE {name} translation per entity "
        "(no alternatives, no slashes, no notes). Write the translation in lowercase unless it is "
        "a person's name or a title. Translate meaning, do not transliterate common words. "
        f"At most {GLOSSARY_MAX} lines, no numbering, no other text."
    )
    rules.append(PROPER_NAME_RULE + " In the glossary, such titles use the official name as "
                 "their translation column.")
    return "\n".join(rules)


def parse_glossary(text: str) -> list[GlossaryEntry]:
    entries: list[GlossaryEntry] = []
    seen: set[str] = set()
    for line in text.splitlines():
        line = line.strip().lstrip("-*• ").strip()
        if not line or line.startswith("#") or "=>" not in line:
            continue
        parts = [part.strip() for part in line.split("=>")]
        if len(parts) == 2:
            parts = [parts[0], parts[0], parts[1]]
        term, fixed, translation = parts[0], parts[1] or parts[0], parts[-1]
        translation = re.split(r"\s*/\s*", translation)[0].strip()  # chỉ giữ 1 cách dịch
        if not term or not translation or term in seen:
            continue
        seen.add(term)
        entries.append((term, fixed, translation))
    return entries[:GLOSSARY_MAX]


def write_glossary(entries: list[GlossaryEntry], path: Path) -> None:
    lines = [f"{term} => {fixed} => {translation}" for term, fixed, translation in entries]
    path.write_text(GLOSSARY_HEADER + "\n".join(lines) + "\n", encoding="utf-8")


GLOBAL_GLOSSARY_PATH = APP_DIR / "tu_dien_chung.txt"
GLOBAL_GLOSSARY_TEMPLATE = """# Từ điển tên riêng dùng cho MỌI lần dịch (ưu tiên cao nhất, hơn bảng thuật ngữ tự lập).
# Mỗi dòng:  chữ trong phụ đề gốc => cách viết bắt buộc trong bản dịch
# (hoặc 3 cột như bảng thuật ngữ: chữ trong file => chữ đúng => bản dịch).
# Dùng để giữ nguyên tên game, phim, kênh, nhân vật... Dòng bắt đầu bằng # bị bỏ qua.
恐怖老奶奶 => Granny
恐怖奶奶 => Granny
波比的游戏时间 => Poppy Playtime
"""


def load_global_glossary(path: Path = GLOBAL_GLOSSARY_PATH) -> list[GlossaryEntry]:
    if not path.is_file():
        return []
    return parse_glossary(path.read_text(encoding="utf-8-sig"))


def ensure_global_glossary(path: Path = GLOBAL_GLOSSARY_PATH) -> Path:
    if not path.is_file():
        path.write_text(GLOBAL_GLOSSARY_TEMPLATE, encoding="utf-8")
    return path


def glossary_path_for(source: Path) -> Path:
    return source.with_name(f"{source.stem}_thuat_ngu.txt")


def _instructions_extra(
    glossary: list[GlossaryEntry], asr_source: bool, fixed: list[GlossaryEntry] | None = None
) -> str:
    rules = []
    if fixed:
        rules.append(
            "FIXED NAMES chosen by the user (highest priority, override everything else). Whenever "
            "the source term (or a misrecognized spelling of it) appears, write exactly the given "
            "form:\n"
            + "\n".join(f"{term} => {translation}" for term, _fixed, translation in fixed)
        )
    if asr_source:
        rules.append(
            "The source lines come from automatic speech recognition and may contain homophone "
            "errors (wrong characters that sound alike). When a line looks wrong or meaningless, "
            "infer the most likely intended words from the surrounding lines and the glossary, "
            "then translate that meaning. Do not add content that is not in the line."
        )
    if glossary:
        rules.append(
            "Glossary (source term => correct spelling => required translation). Every time a "
            "term or its corrected spelling appears, use exactly this translation, never a "
            "different one:\n"
            + "\n".join(f"{term} => {fixed} => {translation}" for term, fixed, translation in glossary)
        )
    return "\n".join(rules)


def translate_srt(
    source: Path,
    output: Path,
    target: str,
    provider: str = PROVIDER_BLAZE,
    log: LogFn = _noop_log,
    progress: ProgressFn = _noop_progress,
    genders: dict[int, str | None] | None = None,
    source_language: str = "auto",
    use_glossary: bool = True,
    asr_source: bool = True,
    glossary_path: Path | None = None,
) -> int:
    """Dịch SRT theo ngữ cảnh cả kịch bản, giữ nguyên timestamp. Trả về số dòng đã dịch.

    genders: giới tính người nói từng dòng (theo Cue.index) để chọn xưng hô cho đúng.
    source_language: mã ngôn ngữ gốc (vd. "zh"), "auto" để tự nhận diện.
    use_glossary: lập (hoặc dùng lại) bảng thuật ngữ để tên gọi nhất quán cả phim.
    asr_source: file gốc tạo từ nhận dạng giọng nói → cho phép đoán lại chữ bị nhận sai.
    glossary_path: nơi lưu bảng thuật ngữ (mặc định <tên file gốc>_thuat_ngu.txt).
    """
    cues = parse_srt(source)
    if provider == PROVIDER_OPENAI:
        key = env_value("OPENAI_API_KEY")
        if not key:
            raise ToolError(
                "Chưa có OPENAI_API_KEY trong file .env. Tạo key tại "
                "platform.openai.com/api-keys (cần nạp tiền API riêng, gói ChatGPT không dùng được)."
            )
        model = env_value("OPENAI_MODEL") or DEFAULT_OPENAI_MODEL

        def raw_call(text: str, requirements: str) -> str:
            return _openai_call(requirements, text, key, model, log)

        log(f"Dịch bằng ChatGPT (model {model}) sang {TARGET_LANGUAGES.get(target, target)}...")
    else:
        key = env_value("BLAZE_API_KEY")
        if not key:
            raise ToolError("Chưa có BLAZE_API_KEY trong file .env.")

        def raw_call(text: str, requirements: str) -> str:
            return _blaze_call(text, source_language, target, requirements, key, log)

        log(f"Dịch bằng Blaze sang {TARGET_LANGUAGES.get(target, target)}...")

    glossary: list[GlossaryEntry] = []
    if use_glossary:
        path = glossary_path or glossary_path_for(source)
        if path.is_file():
            glossary = parse_glossary(path.read_text(encoding="utf-8-sig"))
            log(f"Dùng bảng thuật ngữ có sẵn ({len(glossary)} mục): {path.name}")
        else:
            log("Đang đọc cả kịch bản để lập bảng thuật ngữ (tên nhân vật, đồ vật...)...")
            script = "\n".join(" ".join(cue.text.split()) for cue in cues)
            try:
                glossary = parse_glossary(raw_call(script, _glossary_request(target, asr_source)))
            except ToolError as exc:
                log(f"Không lập được bảng thuật ngữ, dịch tiếp không dùng bảng: {exc}")
            if glossary:
                write_glossary(glossary, path)
                log(f"Đã lập bảng thuật ngữ {len(glossary)} mục, lưu tại {path.name} (sửa được).")
        for term, fixed, translation in glossary:
            shown = term if fixed == term else f"{term} ({fixed})"
            log(f"  {shown} → {translation}")
    fixed = load_global_glossary()
    if fixed:
        fixed_terms = {term for term, _f, _t in fixed}
        glossary = [entry for entry in glossary if entry[0] not in fixed_terms]
        log(f"Dùng từ điển tên riêng chung ({len(fixed)} mục): {GLOBAL_GLOSSARY_PATH.name}")
    extra = _instructions_extra(glossary, asr_source, fixed)

    def call(texts: list[str], tags: list[str | None] | None, context: str) -> str:
        return raw_call(
            _numbered(texts, tags),
            _instructions(target, bool(tags), context, source_language, extra),
        )

    all_tags = [genders.get(cue.index) for cue in cues] if genders else None
    if all_tags:
        log("Dịch theo ngữ cảnh cả kịch bản, kèm giới tính người nói để giữ xưng hô nhất quán.")
    else:
        log("Dịch theo ngữ cảnh cả kịch bản để giữ xưng hô nhất quán.")

    translated: list[str] = []
    total = len(cues)

    def context_for(position: int) -> str:
        start = max(0, position - CONTEXT_LINES)
        return "\n".join(
            f"{' '.join(cues[i].text.split())} => {translated[i]}" for i in range(start, position)
        )

    def translate_range(start: int, end: int, size: int) -> list[str]:
        """Dịch cues[start:end]; nếu lệch số dòng thì chia nhỏ dần (lô nhỏ hơn → từng dòng)."""
        texts = [cue.text for cue in cues[start:end]]
        tags = all_tags[start:end] if all_tags else None
        result = _parse_numbered(call(texts, tags, context_for(start) if start else ""), len(texts))
        if result is not None:
            return result
        if end - start == 1:
            raise ToolError(
                f"Không dịch được dòng: {texts[0][:80]!r}. Hãy thử lại hoặc đổi nhà cung cấp."
            )
        smaller = 1 if size <= TRANSLATE_FALLBACK_BATCH else TRANSLATE_FALLBACK_BATCH
        log(
            f"Dòng {start + 1}-{end}: kết quả bị lệch số dòng, dịch lại theo lô "
            f"{smaller} dòng..."
        )
        parts: list[str] = []
        for sub in range(start, end, smaller):
            parts.extend(translate_range(sub, min(sub + smaller, end), smaller))
            # Câu vừa dịch xong làm ngữ cảnh cho lô nhỏ kế tiếp.
            del translated[start:]
            translated.extend(parts)
        del translated[start:]
        return parts

    progress(0, total)
    for start in range(0, total, TRANSLATE_BATCH):
        end = min(start + TRANSLATE_BATCH, total)
        translated.extend(translate_range(start, end, TRANSLATE_BATCH))
        progress(len(translated), total)
        log(f"Đã dịch {len(translated)}/{total} dòng.")

    translated = [_match_end_period(cue.text, text) for cue, text in zip(cues, translated)]
    write_srt(
        [Cue(cue.index, cue.start_ms, cue.end_ms, text) for cue, text in zip(cues, translated)],
        output,
    )
    return total


def _match_end_period(original: str, translation: str) -> str:
    """Phụ đề gốc không có dấu chấm cuối câu thì bản dịch cũng không (model hay tự thêm)."""
    if original.rstrip().endswith((".", "。")):
        return translation
    if translation.endswith(".") and not translation.endswith(".."):
        return translation[:-1].rstrip()
    return translation


def default_output_path(source: Path, target: str, folder: Path | None = None) -> Path:
    """<tên>_<đích>.srt; bỏ đuôi ngôn ngữ cũ (phim_zh.srt → phim_vi.srt)."""
    stem = source.stem
    for code in TARGET_LANGUAGES:
        if stem.lower().endswith(f"_{code}"):
            stem = stem[: -len(code) - 1]
            break
    return (folder or source.parent) / f"{stem}_{target}.srt"


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
    except (AttributeError, ValueError):
        pass
    parser = argparse.ArgumentParser(description="Dịch file SRT, giữ nguyên thời gian.")
    parser.add_argument("input", type=Path)
    parser.add_argument("--from", dest="source", default="zh", help="Ngôn ngữ gốc (mặc định zh, 'auto' = tự nhận diện)")
    parser.add_argument("--to", dest="target", default="vi", help="Ngôn ngữ đích (mặc định vi)")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--provider", default=PROVIDER_BLAZE, choices=[PROVIDER_BLAZE, PROVIDER_OPENAI])
    parser.add_argument("--no-glossary", action="store_true", help="Không lập/dùng bảng thuật ngữ")
    parser.add_argument("--clean-source", action="store_true",
                        help="File gốc là phụ đề chuẩn (không phải nhận dạng giọng nói)")
    args = parser.parse_args()
    output = args.output or default_output_path(args.input, args.target)
    try:
        count = translate_srt(
            args.input, output, args.target, args.provider, log=print, source_language=args.source,
            use_glossary=not args.no_glossary, asr_source=not args.clean_source,
        )
    except (ToolError, ValueError, OSError) as exc:
        print(f"Lỗi: {exc}", file=sys.stderr)
        return 1
    print(f"Xong: {count} dòng → {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
