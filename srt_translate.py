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
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
# Thứ tự ưu tiên: model mới/tốt nhất trước; quá tải (503) thì lùi xuống model kế tiếp.
# Dòng Pro không có hạn mức miễn phí nên không đưa vào mặc định (đổi bằng GEMINI_MODELS trong .env).
DEFAULT_GEMINI_MODELS = ("gemini-3.8-flash", "gemini-3.7-flash", "gemini-3.6-flash", "gemini-3.5-flash")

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

PROVIDER_GEMINI = "gemini"

TRANSLATE_BATCH = 80  # Gửi cả đoạn dài để model hiểu ngữ cảnh/xưng hô.
LLM_TRANSLATE_BATCH = 150  # Gemini/ChatGPT đọc được ngữ cảnh dài hơn nên lô lớn hơn.
CJK_RE = re.compile(r"[一-鿿぀-ヿ]")  # chữ Hán, kana
CJK_TARGETS = {"zh", "ja"}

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
    "PROPER NAMES ARE NEVER TRANSLATED BY MEANING. Names of games, films, shows, apps, channels, "
    "brands, products, maps, levels, bosses and monsters must use their official international "
    "name (usually the English title, e.g. the horror game 恐怖老奶奶 / 恐怖奶奶 is 'Granny', "
    "恐怖老奶奶2 is 'Granny 2', 波比的游戏时间 is 'Poppy Playtime', 屋里有人 is 'Someone's "
    "Inside'). If you are not sure of the official name, keep a short faithful English title "
    "rather than a Vietnamese description. Chinese personal names use their Sino-Vietnamese "
    "(Hán-Việt) reading (杨超越 → Dương Siêu Việt); nicknames/usernames stay as written. Words "
    "already in Latin letters (names, English words, usernames, OK, nice) stay exactly as written. "
    "Never copy Chinese/Japanese title or bracket marks (《》〈〉「」『』【】) or angle brackets "
    "(< >) into the translation: they are read aloud as 'less than / greater than' by the "
    "voice-over. Write titles in plain double quotes instead (《Title》 → \"Title\") or with "
    "no marks at all."
)

# Dấu ngoặc kiểu Trung/Nhật và dấu < > bị giọng đọc TTS đọc thành "nhỏ hơn / lớn hơn":
# cặp dấu → ngoặc kép thường, dấu lẻ → bỏ (riêng < > lẻ giữ lại vì có thể là phép so sánh "5 < 6").
# Chạy sau khi dịch với mọi ngôn ngữ đích không phải zh/ja.
TITLE_PAIR_RE = re.compile(r"[《〈「『【<«‹≪〔［]\s*([^《》〈〉「」『』【】<>«»‹›≪≫〔〕［］\n]*?)\s*[》〉」』】>»›≫〕］]")
TITLE_MARK_RE = re.compile(r"[《》〈〉「」『』【】«»‹›≪≫〔〕［］]")
SRT_TAG_RE = re.compile(r"</?(?:i|b|u|s|font)\b[^<>]*>", re.IGNORECASE)


def strip_title_marks(text: str) -> str:
    text = SRT_TAG_RE.sub("", text)  # thẻ định dạng SRT (<i>, </b>, <font ...>) không phải tên
    text = TITLE_PAIR_RE.sub(lambda m: f'"{m.group(1)}"' if m.group(1) else "", text)
    text = TITLE_MARK_RE.sub("", text)
    return re.sub(r"[ \t]{2,}", " ", text).strip()

STYLE_RULE_VI = (
    "Write like a native Vietnamese subtitle/dubbing translator, not word-by-word: translate the "
    "meaning and tone of the whole sentence in context, use natural everyday spoken Vietnamese, "
    "translate idioms, slang and memes by their meaning, keep the speaker's emotion (excited, "
    "scared, joking, sarcastic) and interjections natural (ơ, ái chà, trời ơi...). For gaming or "
    "streamer videos use the usual Vietnamese gamer wording (speedrun, phá đảo, máu, quái, "
    "boss, skill...). Whenever the streamer addresses the viewers with a term of endearment "
    "(宝宝, 宝宝们, 宝贝, 宝贝们, 宝子, 宝子们, 宝贝儿, 亲爱的, 家人们...), ALWAYS write "
    "'bảo bối' / 'các bảo bối' (never 'bé yêu', 'các bé', 'cưng', 'cục cưng'); a streamer referring to themself as 主播 (speech recognition often writes "
    "主包) speaks in first person: 'mình' (never 'streamer' or 'chủ bao'); but when viewers "
    "call out to the streamer (vocative, e.g. a quoted question \"主播，主播…\") write "
    "'streamer ơi'. Prefer plain "
    "everyday Vietnamese over literary Sino-Vietnamese idioms the audience may not know "
    "(秦王绕柱 → chạy vòng quanh cột). Keep each line about as short as the original so it fits "
    "the dubbing time. The output must contain no Chinese characters."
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
    if target == "vi":
        rules.append(STYLE_RULE_VI)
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
# Gemini: nhiều key dùng lần lượt, nhiều model lùi dần khi quá tải.
# ---------------------------------------------------------------------------

GEMINI_RETRY_OVERLOAD = 2  # Số lần thử lại 1 model khi Google báo quá tải trước khi đổi model.
GEMINI_READ_TIMEOUT = 180  # Lô 150 dòng thường xong trong ~1 phút; quá 3 phút coi như model treo.
GEMINI_MAX_CYCLES = 3  # Mọi model đều bận: chờ rồi thử lại từ đầu tối đa 3 vòng.
GEMINI_CYCLE_WAIT = 30
GEMINI_QUOTA_COOLDOWN = 600  # Key báo hết hạn mức được thử lại sau 10 phút (có thể chỉ là hạn mức/phút).


_GEMINI_POOL: GeminiPool | None = None  # giữ vị trí key giữa các file trong cùng phiên app


class GeminiPool:
    """Dùng key theo thứ tự: key hết hạn mức (429) → key kế tiếp; key hỏng → bỏ hẳn.

    Model đang chạy tốt được giữ nguyên cho cả file để giọng dịch thống nhất; chỉ khi model
    quá tải liên tục hoặc mọi key đều hết hạn mức với model đó mới lùi xuống model kế tiếp.
    """

    def __init__(self, keys: list[str], models: list[str], log: LogFn) -> None:
        self.keys = keys
        self.models = models
        self.log = log
        self.key_index = 0
        self.model_index = 0
        self.dead_keys: set[int] = set()
        self.cycles = 0  # số vòng đã chờ vì mọi model đều bận
        self.exhausted: dict[tuple[int, int], float] = {}  # (model, key) → lúc báo hết hạn mức

    @classmethod
    def from_env(cls, log: LogFn) -> GeminiPool:
        raw = env_value("GEMINI_API_KEYS") or ""
        keys = [key.strip() for key in re.split(r"[,\s]+", raw) if key.strip()]
        # Cách viết dễ đọc: mỗi key 1 dòng GEMINI_KEY_1=..., GEMINI_KEY_2=... (dùng theo số thứ tự).
        numbered = sorted(
            (int(match.group(1)), str(value).strip())
            for name, value in dotenv_values(ENV_PATH).items()
            if value and (match := re.fullmatch(r"GEMINI_KEY_(\d+)", name))
        )
        keys += [value for _number, value in numbered if value not in keys]
        # Chỉ dùng đúng danh sách GEMINI_API_KEYS người dùng khai báo (không tự lấy thêm key khác).
        if not keys:
            raise ToolError("Chưa có key Gemini (GEMINI_KEY_1=..., hoặc GEMINI_API_KEYS) trong file .env.")
        models_raw = env_value("GEMINI_MODELS")
        models = (
            [m.strip() for m in models_raw.split(",") if m.strip()]
            if models_raw else list(DEFAULT_GEMINI_MODELS)
        )
        global _GEMINI_POOL
        pool = _GEMINI_POOL
        if pool is not None and pool.keys == keys and pool.models == models:
            pool.log = log
            pool.model_index = 0  # mỗi file thử lại model tốt nhất trước
            pool.cycles = 0
        else:
            pool = cls(keys, models, log)
            _GEMINI_POOL = pool
        return pool

    @property
    def model(self) -> str:
        return self.models[self.model_index]

    def _usable_keys(self) -> list[int]:
        count = len(self.keys)
        order = [(self.key_index + step) % count for step in range(count)]
        return [
            i for i in order
            if i not in self.dead_keys
            and time.time() - self.exhausted.get((self.model_index, i), 0) > GEMINI_QUOTA_COOLDOWN
        ]

    def _next_model(self, reason: str) -> None:
        if self.model_index + 1 >= len(self.models):
            if self.cycles < GEMINI_MAX_CYCLES:
                # Google quá tải thường chỉ vài chục giây: chờ rồi thử lại từ model tốt nhất.
                self.cycles += 1
                self.log(
                    f"Gemini: {self.model} {reason}; mọi model đều bận, chờ {GEMINI_CYCLE_WAIT} "
                    f"giây rồi thử lại từ đầu (lần {self.cycles}/{GEMINI_MAX_CYCLES})..."
                )
                time.sleep(GEMINI_CYCLE_WAIT)
                self.model_index = 0
                return
            raise ToolError(
                f"Gemini không dùng được: {reason}. Đã thử hết {len(self.models)} model và "
                f"{len(self.keys)} key. Thử lại sau hoặc chọn Blaze."
            )
        old = self.model
        self.model_index += 1
        self.log(f"Gemini: {old} {reason}, chuyển sang model {self.model}.")

    def generate(self, system: str, user: str) -> str:
        body = {
            "systemInstruction": {"parts": [{"text": system}]},
            "contents": [{"role": "user", "parts": [{"text": user}]}],
        }
        overloaded = 0
        while True:
            usable = self._usable_keys()
            if not usable:
                self._next_model("đã hết hạn mức trên mọi key")
                overloaded = 0
                continue
            index = usable[0]
            if index != self.key_index:
                self.log(f"Gemini: chuyển sang key số {index + 1}/{len(self.keys)}.")
                self.key_index = index
            try:
                response = requests.post(
                    GEMINI_URL.format(model=self.model),
                    headers={"x-goog-api-key": self.keys[index]},
                    json=body,
                    timeout=(20, GEMINI_READ_TIMEOUT),
                )
            except requests.Timeout:
                # Model treo khi quá tải: đổi model ngay thay vì chờ thêm vài phút
                # (model cuối danh sách thì thử lại vài lần rồi mới báo lỗi).
                overloaded += 1
                last = self.model_index + 1 >= len(self.models)
                if not last or overloaded > GEMINI_RETRY_OVERLOAD:
                    self._next_model(f"không trả lời sau {GEMINI_READ_TIMEOUT} giây")
                    overloaded = 0
                else:
                    self.log(f"Gemini: {self.model} trả lời quá chậm, thử lại...")
                continue
            except requests.RequestException as exc:
                overloaded += 1
                if overloaded > GEMINI_RETRY_OVERLOAD:
                    self._next_model(f"lỗi kết nối ({type(exc).__name__})")
                    overloaded = 0
                else:
                    self.log(f"Gemini: lỗi kết nối ({type(exc).__name__}), thử lại...")
                    time.sleep(5)
                continue
            if response.status_code == 200:
                return self._text(response)
            try:
                error = response.json().get("error") or {}
            except ValueError:
                error = {}
            status = str(error.get("status") or response.status_code)
            message = str(error.get("message") or response.text[:200])
            if response.status_code == 429:
                self.exhausted[(self.model_index, index)] = time.time()
                self.log(f"Gemini: key số {index + 1} hết hạn mức với {self.model}.")
                continue
            if response.status_code in (400, 401, 403) and (
                "API_KEY" in message.upper() or status in ("PERMISSION_DENIED", "UNAUTHENTICATED")
                or "API key" in message
            ):
                self.dead_keys.add(index)
                self.log(f"Gemini: key số {index + 1} không dùng được ({status}), bỏ qua.")
                continue
            if response.status_code == 404:
                self._next_model("không có với tài khoản này")
                overloaded = 0
                continue
            if response.status_code in (500, 502, 503, 504):
                overloaded += 1
                if overloaded > GEMINI_RETRY_OVERLOAD:
                    self._next_model("đang quá tải")
                    overloaded = 0
                else:
                    time.sleep(5 * overloaded)
                continue
            raise ToolError(f"Gemini lỗi HTTP {response.status_code} ({status}): {message[:300]}")

    @staticmethod
    def _text(response: requests.Response) -> str:
        try:
            payload = response.json()
            candidate = (payload.get("candidates") or [{}])[0]
            parts = (candidate.get("content") or {}).get("parts") or []
        except (ValueError, AttributeError, IndexError) as exc:
            raise ToolError("Gemini trả về dữ liệu không đúng định dạng.") from exc
        text = "".join(part.get("text", "") for part in parts if not part.get("thought"))
        if not text.strip():
            reason = candidate.get("finishReason") or (payload.get("promptFeedback") or {})
            raise ToolError(f"Gemini không trả về nội dung (lý do: {reason}).")
        return text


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
    rules.append(
        "Do not list how the speaker refers to themself or to the audience (我, 主播/主包, "
        "宝宝, 大家...), pronouns, or ordinary words; only real names and recurring things."
    )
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
    elif provider == PROVIDER_GEMINI:
        pool = GeminiPool.from_env(log)

        def raw_call(text: str, requirements: str) -> str:
            return pool.generate(requirements, text)

        log(
            f"Dịch bằng Gemini ({pool.model}, {len(pool.keys)} key dùng lần lượt) sang "
            f"{TARGET_LANGUAGES.get(target, target)}..."
        )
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
    llm = provider in (PROVIDER_GEMINI, PROVIDER_OPENAI)
    batch_size = LLM_TRANSLATE_BATCH if llm else TRANSLATE_BATCH
    if llm and len(cues) > batch_size:
        # Model lớn đọc được cả kịch bản: gửi kèm toàn bộ bản gốc để hiểu ngữ cảnh mọi lô.
        script_lines = "\n".join(" ".join(cue.text.split()) for cue in cues)
        extra = (extra + "\n" if extra else "") + (
            "The WHOLE original script, for understanding the story only (translate only the "
            "numbered lines you are given):\n" + script_lines
        )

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
    for start in range(0, total, batch_size):
        end = min(start + batch_size, total)
        translated.extend(translate_range(start, end, batch_size))
        progress(len(translated), total)
        log(f"Đã dịch {len(translated)}/{total} dòng.")

    if target not in CJK_TARGETS:
        # Model đôi khi để lọt chữ Trung giữa câu (vd. "bên右"): gom các dòng đó dịch lại
        # trong 1 lần gọi (tiết kiệm hạn mức), tối đa 2 vòng.
        for _round in range(2):
            bad = [i for i, text in enumerate(translated) if CJK_RE.search(text)]
            if not bad:
                break
            log(f"{len(bad)} dòng còn sót chữ gốc, dịch lại: {', '.join(str(i + 1) for i in bad[:15])}")
            texts = [cues[i].text for i in bad]
            tags = [all_tags[i] for i in bad] if all_tags else None
            pairs = "\n".join(
                f"{' '.join(cues[i].text.split())} => {translated[i]}" for i in bad
            )
            hint = (
                "These lines were translated before but still contain untranslated Chinese "
                "characters. Translate them fully into the target language:\n" + pairs
            )
            retry = _parse_numbered(call(texts, tags, hint), len(bad))
            if retry:
                for i, text in zip(bad, retry):
                    if not CJK_RE.search(text):
                        translated[i] = text
        for i, text in enumerate(translated):
            if CJK_RE.search(text):
                log(f"Dòng {i + 1} vẫn còn chữ gốc chưa dịch: {text[:60]}")

    translated = [_match_end_period(cue.text, text) for cue, text in zip(cues, translated)]
    if target not in CJK_TARGETS:
        translated = [strip_title_marks(text) for text in translated]
    if target == "vi":
        translated = [fix_viewer_terms(text) for text in translated]
    write_srt(
        [Cue(cue.index, cue.start_ms, cue.end_ms, text) for cue, text in zip(cues, translated)],
        output,
    )
    return total


# Cách gọi người xem phải luôn là "bảo bối" (yêu cầu người dùng): sửa cứng sau khi dịch,
# kể cả khi model lỡ dùng "bé yêu"/"cục cưng".
VIEWER_TERM_RE = re.compile(r"\b(cục cưng|bé yêu)\b", re.IGNORECASE)


def fix_viewer_terms(text: str) -> str:
    def replace(match: re.Match[str]) -> str:
        word = match.group(0)
        return "Bảo bối" if word[:1].isupper() else "bảo bối"

    return VIEWER_TERM_RE.sub(replace, text)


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
    parser.add_argument("--provider", default=PROVIDER_BLAZE, choices=[PROVIDER_BLAZE, PROVIDER_GEMINI, PROVIDER_OPENAI])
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
