#!/usr/bin/env python3
"""Chuyển file SRT thành MP3 đọc tự nhiên bằng nhiều luồng.

- Không căn thời gian theo subtitle.
- Tự gom các block SRT bị ngắt giữa câu thành câu hoàn chỉnh.
- Mặc định dùng Edge TTS để tránh lỗi 429/rate-limit thường gặp của gTTS.
- Vẫn hỗ trợ gTTS nếu cần.
- Có thể dùng OpenAI GPT API để nhận diện câu/cụm đọc tự nhiên hơn.
- Ghép tất cả audio đúng thứ tự thành một file MP3.
"""

from __future__ import annotations

import argparse
import asyncio
import html
import json
import os
import random
import re
import shutil
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Sequence

import edge_tts
import requests
from gtts import gTTS
from pydub import AudioSegment
from tqdm.auto import tqdm


DEFAULT_ENCODINGS = (
    "utf-8-sig",
    "utf-8",
    "utf-16",
    "utf-16-le",
    "utf-16-be",
    "cp1258",
    "cp1252",
    "latin-1",
)

TIME_LINE_RE = re.compile(
    r"^\s*\d{1,2}:\d{2}:\d{2}[,.]\d{1,3}\s*-->\s*\d{1,2}:\d{2}:\d{2}[,.]\d{1,3}.*$"
)
TIME_RANGE_RE = re.compile(
    r"(?P<start>\d{1,2}:\d{2}:\d{2}[,.]\d{1,3})\s*-->\s*(?P<end>\d{1,2}:\d{2}:\d{2}[,.]\d{1,3})"
)
HTML_TAG_RE = re.compile(r"<[^>]+>")
SRT_STYLE_RE = re.compile(r"\{\\.*?\}")
MULTISPACE_RE = re.compile(r"\s+")
SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?。！？…])\s+")
SENTENCE_END_RE = re.compile(r"[.!?。！？…]+[\"'”’\)\]\}»]*$")
CLOSING_CHARS = " \t\n\r\"'”’)]}»"
DEFAULT_PROVIDER = "edge"
DEFAULT_EDGE_VOICE_BY_LANG = {
    "vi": "vi-VN-HoaiMyNeural",
    "en": "en-US-JennyNeural",
    "ja": "ja-JP-NanamiNeural",
    "ko": "ko-KR-SunHiNeural",
    "zh-cn": "zh-CN-XiaoxiaoNeural",
    "zh": "zh-CN-XiaoxiaoNeural",
}
SUPPORTED_PROVIDERS = {"edge", "gtts"}
DEFAULT_AI_SEGMENT_PROVIDER = "gpt"
SUPPORTED_AI_SEGMENT_PROVIDERS = {"gpt", "gemini"}
DEFAULT_OPENAI_MODEL = "gpt-4o-mini"
OPENAI_CHAT_COMPLETIONS_URL = "https://api.openai.com/v1/chat/completions"
DEFAULT_GEMINI_MODEL = "gemini-2.0-flash"
GEMINI_API_URL_TEMPLATE = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"


@dataclass(frozen=True)
class SpeechPart:
    index: int
    text: str
    sentence_index: int
    is_sentence_end: bool


@dataclass(frozen=True)
class SpeechResult:
    index: int
    path: Path
    text: str
    sentence_index: int
    is_sentence_end: bool


def read_text_auto(path: Path, encodings: Sequence[str] = DEFAULT_ENCODINGS) -> str:
    """Đọc text với nhiều encoding phổ biến để tránh lỗi file phụ đề tiếng Việt."""
    last_error: Exception | None = None
    for encoding in encodings:
        try:
            return path.read_text(encoding=encoding)
        except UnicodeDecodeError as exc:
            last_error = exc

    if last_error is not None:
        raise UnicodeDecodeError(
            last_error.encoding,
            last_error.object,
            last_error.start,
            last_error.end,
            f"Không đọc được file bằng các encoding: {', '.join(encodings)}",
        ) from last_error

    raise ValueError(f"Không có encoding nào để đọc file: {path}")


def clean_caption_text(text: str) -> str:
    """Làm sạch nội dung subtitle để đưa vào TTS."""
    text = html.unescape(text)
    text = SRT_STYLE_RE.sub(" ", text)
    text = HTML_TAG_RE.sub(" ", text)
    text = text.replace("♪", " ")
    text = MULTISPACE_RE.sub(" ", text)
    return text.strip()


def has_sentence_end(text: str) -> bool:
    """Nhận diện một đoạn đã kết thúc câu hay chưa dựa trên dấu câu."""
    cleaned = clean_caption_text(text).rstrip(CLOSING_CHARS).strip()
    return bool(cleaned and SENTENCE_END_RE.search(cleaned))


def parse_srt_timestamp_to_ms(value: str) -> int:
    """Đổi timestamp SRT thành millisecond."""
    hours_text, minutes_text, seconds_text = value.replace(",", ".").split(":")
    seconds_parts = seconds_text.split(".", maxsplit=1)
    seconds = int(seconds_parts[0])
    millis = int(seconds_parts[1].ljust(3, "0")[:3]) if len(seconds_parts) == 2 else 0
    return (
        int(hours_text) * 3_600_000
        + int(minutes_text) * 60_000
        + seconds * 1_000
        + millis
    )


def get_srt_duration_ms(srt_text: str) -> int | None:
    """Lấy thời lượng mục tiêu từ timestamp cuối trong file SRT."""
    ends: list[int] = []
    for match in TIME_RANGE_RE.finditer(srt_text):
        ends.append(parse_srt_timestamp_to_ms(match.group("end")))
    return max(ends) if ends else None


def parse_srt_text(srt_text: str) -> list[str]:
    """Tách SRT thành danh sách block lời thoại theo thứ tự xuất hiện."""
    normalized = srt_text.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not normalized:
        return []

    captions: list[str] = []
    blocks = re.split(r"\n\s*\n+", normalized)

    for block in blocks:
        lines = [line.strip("\ufeff ") for line in block.split("\n") if line.strip()]
        if not lines:
            continue

        text_lines: list[str] = []
        for pos, line in enumerate(lines):
            if pos == 0 and line.isdigit():
                continue
            if "-->" in line or TIME_LINE_RE.match(line):
                continue
            text_lines.append(line)

        caption = clean_caption_text(" ".join(text_lines))
        if caption:
            captions.append(caption)

    return captions


def fallback_split_text_into_sentences(text: str, max_sentence_chars: int = 700) -> list[str]:
    """Tách câu fallback bằng dấu câu và ngưỡng độ dài."""
    text = clean_caption_text(text)
    if not text:
        return []

    pieces = re.split(r"(?<=[.!?。！？…])\s+", text)
    sentences: list[str] = []
    for piece in pieces:
        piece = clean_caption_text(piece)
        if not piece:
            continue
        if len(piece) <= max_sentence_chars:
            sentences.append(piece)
        else:
            sentences.extend(split_by_words(piece, max_sentence_chars))
    return sentences


def merge_incomplete_sentences(captions: Iterable[str], max_sentence_chars: int = 700) -> list[str]:
    """Gom các block SRT bị ngắt giữa câu thành câu/đoạn hoàn chỉnh.

    Chỉ khi gặp dấu kết câu như `.`, `?`, `!`, `…` mới xem là hết câu.
    Nếu phụ đề không có dấu câu, `max_sentence_chars` sẽ chặn để không tạo request TTS quá dài.
    """
    merged: list[str] = []
    buffer: list[str] = []
    max_sentence_chars = max(1, max_sentence_chars)

    for caption in captions:
        caption = clean_caption_text(caption)
        if not caption:
            continue

        buffer.append(caption)
        current = clean_caption_text(" ".join(buffer))

        if has_sentence_end(current) or len(current) >= max_sentence_chars:
            merged.extend(fallback_split_text_into_sentences(current, max_sentence_chars=max_sentence_chars))
            buffer = []

    if buffer:
        merged.extend(fallback_split_text_into_sentences(" ".join(buffer), max_sentence_chars=max_sentence_chars))

    return merged


def chunk_captions_for_ai(captions: Sequence[str], max_chars: int = 9000) -> list[str]:
    """Gộp caption thành các chunk vừa đủ để gửi AI."""
    chunks: list[str] = []
    current: list[str] = []
    current_len = 0

    for caption in captions:
        caption = clean_caption_text(caption)
        if not caption:
            continue
        addition_len = len(caption) + 1
        if current and current_len + addition_len > max_chars:
            chunks.append("\n".join(current))
            current = []
            current_len = 0
        current.append(caption)
        current_len += addition_len

    if current:
        chunks.append("\n".join(current))

    return chunks


def extract_gemini_text(response_json: dict) -> str:
    """Lấy text trả về từ Gemini generateContent."""
    candidates = response_json.get("candidates") or []
    if not candidates:
        return ""
    parts = candidates[0].get("content", {}).get("parts", [])
    return "\n".join(part.get("text", "") for part in parts if isinstance(part, dict)).strip()


def parse_ai_sentences(raw_text: str, max_sentence_chars: int = 700) -> list[str]:
    """Parse JSON từ AI, fallback về tách dòng nếu model trả không chuẩn."""
    cleaned = raw_text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned).strip()

    sentences: list[str] = []
    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict):
            parsed = parsed.get("sentences", [])
        if isinstance(parsed, list):
            sentences = [clean_caption_text(str(item)) for item in parsed if clean_caption_text(str(item))]
    except json.JSONDecodeError:
        sentences = [clean_caption_text(line.lstrip("-•0123456789. ")) for line in cleaned.splitlines()]
        sentences = [line for line in sentences if line]

    normalized: list[str] = []
    for sentence in sentences:
        normalized.extend(fallback_split_text_into_sentences(sentence, max_sentence_chars=max_sentence_chars))
    return normalized


def build_ai_segmentation_prompt(chunk: str) -> str:
    """Prompt yêu cầu AI ghép phụ đề bị cắt dòng và tách câu/cụm đọc tự nhiên."""
    return f"""
Bạn là công cụ chuẩn hóa phụ đề tiếng Việt để text-to-speech.
Nhiệm vụ: ghép các dòng phụ đề bị ngắt giữa câu và tách thành danh sách câu/cụm đọc tự nhiên.
Yêu cầu:
- Giữ nguyên nội dung, không viết lại, không thêm ý mới.
- Sửa xuống dòng thành khoảng trắng.
- Một câu hoàn chỉnh nên là một item.
- Nếu câu quá dài, chia thành cụm đọc tự nhiên ngắn hơn, ưu tiên tại dấu phẩy/liên từ, không cắt giữa cụm từ.
- Mỗi item sẽ được đọc rồi nghỉ tự nhiên, nên đừng gom quá nhiều câu vào một item.
- Không đánh số, không markdown.
- Chỉ trả về JSON object dạng: {{"sentences": ["Câu 1.", "Câu 2?"]}}

Nội dung phụ đề:
{chunk}
""".strip()


def ai_segment_sentences_with_gpt(
    captions: Sequence[str],
    api_key: str,
    model: str = DEFAULT_OPENAI_MODEL,
    max_sentence_chars: int = 700,
    timeout: int = 90,
) -> list[str]:
    """Dùng OpenAI GPT để nhận diện ranh giới câu tự nhiên từ các block SRT."""
    if not api_key:
        return []

    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    all_sentences: list[str] = []

    for chunk in tqdm(chunk_captions_for_ai(captions), desc="GPT tách câu", unit="chunk"):
        payload = {
            "model": model,
            "messages": [
                {
                    "role": "system",
                    "content": "Bạn chỉ trả JSON hợp lệ theo schema {\"sentences\": [\"...\"]}.",
                },
                {"role": "user", "content": build_ai_segmentation_prompt(chunk)},
            ],
            "temperature": 0.1,
            "response_format": {"type": "json_object"},
        }
        response = requests.post(OPENAI_CHAT_COMPLETIONS_URL, headers=headers, json=payload, timeout=timeout)
        response.raise_for_status()
        raw_text = response.json()["choices"][0]["message"]["content"]
        sentences = parse_ai_sentences(raw_text, max_sentence_chars=max_sentence_chars)
        all_sentences.extend(sentences)

    return all_sentences


def ai_segment_sentences_with_gemini(
    captions: Sequence[str],
    api_key: str,
    model: str = DEFAULT_GEMINI_MODEL,
    max_sentence_chars: int = 700,
    timeout: int = 90,
) -> list[str]:
    """Dùng Gemini để nhận diện ranh giới câu tự nhiên từ các block SRT."""
    if not api_key:
        return []

    url = GEMINI_API_URL_TEMPLATE.format(model=model)
    headers = {"Content-Type": "application/json", "x-goog-api-key": api_key}
    all_sentences: list[str] = []

    for chunk in tqdm(chunk_captions_for_ai(captions), desc="Gemini tách câu", unit="chunk"):
        payload = {
            "contents": [{"parts": [{"text": build_ai_segmentation_prompt(chunk)}]}],
            "generationConfig": {
                "temperature": 0.1,
                "responseMimeType": "application/json",
            },
        }
        response = requests.post(url, headers=headers, json=payload, timeout=timeout)
        response.raise_for_status()
        raw_text = extract_gemini_text(response.json())
        sentences = parse_ai_sentences(raw_text, max_sentence_chars=max_sentence_chars)
        all_sentences.extend(sentences)

    return all_sentences


def normalize_ai_segment_provider(ai_provider: str) -> str:
    normalized = ai_provider.strip().lower()
    if normalized not in SUPPORTED_AI_SEGMENT_PROVIDERS:
        raise ValueError(f"AI segment provider không hỗ trợ: {ai_provider}. Chọn: gpt hoặc gemini")
    return normalized


def split_long_text(text: str, max_chars: int) -> list[str]:
    """Chia đoạn quá dài thành phần nhỏ hơn để gTTS ổn định."""
    text = clean_caption_text(text)
    if not text:
        return []
    if max_chars <= 0 or len(text) <= max_chars:
        return [text]

    sentences = [part.strip() for part in SENTENCE_SPLIT_RE.split(text) if part.strip()]
    chunks: list[str] = []
    current = ""

    for sentence in sentences:
        if len(sentence) > max_chars:
            if current:
                chunks.append(current)
                current = ""
            chunks.extend(split_by_words(sentence, max_chars))
            continue

        candidate = f"{current} {sentence}".strip()
        if len(candidate) <= max_chars:
            current = candidate
        else:
            if current:
                chunks.append(current)
            current = sentence

    if current:
        chunks.append(current)

    return chunks


def split_by_words(text: str, max_chars: int) -> list[str]:
    """Chia theo từ khi một câu đơn lẻ vẫn quá dài."""
    words = text.split()
    chunks: list[str] = []
    current = ""

    for word in words:
        candidate = f"{current} {word}".strip()
        if current and len(candidate) > max_chars:
            chunks.append(current)
            current = word
        else:
            current = candidate

    if current:
        chunks.append(current)

    return chunks


def build_speech_parts(captions: Iterable[str], max_chars_per_part: int) -> list[SpeechPart]:
    """Tạo danh sách phần đọc cuối cùng, đánh số liên tục để ghép đúng thứ tự.

    Một câu quá dài có thể phải chia thành nhiều request TTS, nhưng các mảnh đó
    được đánh dấu `is_sentence_end=False` để khi ghép sẽ không chèn nghỉ giữa câu.
    """
    parts: list[SpeechPart] = []
    for sentence_index, caption in enumerate(captions):
        chunks = split_long_text(caption, max_chars_per_part)
        for chunk_pos, chunk in enumerate(chunks):
            parts.append(
                SpeechPart(
                    index=len(parts),
                    text=chunk,
                    sentence_index=sentence_index,
                    is_sentence_end=chunk_pos == len(chunks) - 1,
                )
            )
    return parts


def estimate_natural_pause_ms(text: str, min_pause_ms: int = 220, max_pause_ms: int = 900) -> int:
    """Ước lượng khoảng nghỉ tự nhiên dựa trên dấu câu và độ dài câu."""
    cleaned = clean_caption_text(text).rstrip(CLOSING_CHARS).strip()
    if not cleaned:
        return 0

    if cleaned.endswith(("...", "…")):
        pause = 760
    elif cleaned.endswith(("?", "？", "!", "！")):
        pause = 560
    elif cleaned.endswith((".", "。")):
        pause = 480
    elif cleaned.endswith((";", "；", ":", "：")):
        pause = 380
    elif cleaned.endswith((",", "，")):
        pause = 280
    else:
        pause = 320

    text_len = len(cleaned)
    if text_len >= 180:
        pause += 180
    elif text_len >= 120:
        pause += 130
    elif text_len >= 70:
        pause += 70

    return max(min_pause_ms, min(max_pause_ms, pause))


def resolve_pause_ms(text: str, pause_ms: int | str) -> int:
    """Trả về số ms nghỉ giữa hai câu, hỗ trợ chế độ natural/auto."""
    if isinstance(pause_ms, str):
        normalized = pause_ms.strip().lower()
        if normalized in {"natural", "auto", "tu-nhien", "tu nhien", "tự nhiên"}:
            return estimate_natural_pause_ms(text)
        return max(0, int(normalized))
    return max(0, int(pause_ms))


def normalize_provider(provider: str) -> str:
    normalized = provider.strip().lower()
    if normalized not in SUPPORTED_PROVIDERS:
        raise ValueError(f"Provider không hỗ trợ: {provider}. Chọn: edge hoặc gtts")
    return normalized


def default_edge_voice(lang: str) -> str:
    return DEFAULT_EDGE_VOICE_BY_LANG.get(lang.strip().lower(), "en-US-JennyNeural")


def edge_rate_value(rate: str) -> str:
    rate = str(rate).strip()
    if rate in {"", "0", "+0", "+0%", "0%"}:
        return "+0%"
    if rate.endswith("%"):
        value = int(rate[:-1])
        return f"{value:+d}%"
    value = int(rate)
    return f"{value:+d}%"


def run_async(coro):
    """Chạy coroutine an toàn trong script thường và notebook Colab."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)

    import nest_asyncio

    nest_asyncio.apply(loop)
    return loop.run_until_complete(coro)


async def save_edge_tts(text: str, out_path: Path, voice: str, rate: str) -> None:
    communicate = edge_tts.Communicate(text=text, voice=voice, rate=edge_rate_value(rate))
    await communicate.save(str(out_path))


def save_gtts(text: str, out_path: Path, lang: str, tld: str, slow: bool) -> None:
    tts = gTTS(text=text, lang=lang, tld=tld, slow=slow)
    tts.save(str(out_path))


def synthesize_part(
    part: SpeechPart,
    temp_dir: Path,
    provider: str,
    lang: str,
    tld: str,
    slow: bool,
    edge_voice: str,
    edge_rate: str,
    retries: int,
    retry_delay: float,
) -> SpeechResult:
    """Tạo một file MP3 tạm cho một phần text, có retry/backoff khi lỗi mạng/API."""
    out_path = temp_dir / f"part_{part.index:06d}.mp3"
    provider = normalize_provider(provider)
    last_error: Exception | None = None

    for attempt in range(1, retries + 1):
        try:
            if provider == "edge":
                run_async(save_edge_tts(part.text, out_path, voice=edge_voice, rate=edge_rate))
            else:
                save_gtts(part.text, out_path, lang=lang, tld=tld, slow=slow)

            if out_path.exists() and out_path.stat().st_size > 0:
                return SpeechResult(
                    index=part.index,
                    path=out_path,
                    text=part.text,
                    sentence_index=part.sentence_index,
                    is_sentence_end=part.is_sentence_end,
                )
            raise RuntimeError(f"File audio rỗng: {out_path}")
        except Exception as exc:  # noqa: BLE001 - cần retry mọi lỗi mạng/TTS
            last_error = exc
            if attempt < retries:
                sleep_seconds = retry_delay * (2 ** (attempt - 1)) + random.uniform(0.2, 0.8)
                time.sleep(sleep_seconds)

    raise RuntimeError(
        f"Không tạo được audio cho phần #{part.index} bằng provider {provider}: {part.text[:80]!r}"
    ) from last_error


def synthesize_all(
    parts: Sequence[SpeechPart],
    temp_dir: Path,
    provider: str,
    lang: str,
    tld: str,
    slow: bool,
    edge_voice: str,
    edge_rate: str,
    workers: int,
    retries: int,
    retry_delay: float,
) -> list[SpeechResult]:
    """Tạo audio bằng nhiều luồng và trả kết quả đã sắp theo thứ tự."""
    if not parts:
        return []

    provider = normalize_provider(provider)
    if provider == "edge":
        # Edge TTS ổn định hơn khi chạy ít luồng; vẫn nhanh và tránh bị chặn.
        workers = min(workers, 3)
    workers = max(1, min(workers, len(parts)))
    results: list[SpeechResult] = []

    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = [
            executor.submit(
                synthesize_part,
                part,
                temp_dir,
                provider,
                lang,
                tld,
                slow,
                edge_voice,
                edge_rate,
                retries,
                retry_delay,
            )
            for part in parts
        ]

        for future in tqdm(as_completed(futures), total=len(futures), desc="Tạo giọng", unit="đoạn"):
            results.append(future.result())

    return sorted(results, key=lambda item: item.index)


def calculate_fit_speed_factor(
    current_duration_ms: int,
    srt_duration_ms: int | None,
    target_extra_seconds: float = 2.0,
    max_speed_factor: float = 1.5,
) -> float:
    """Tính hệ số tăng tốc để MP3 chỉ lố SRT khoảng `target_extra_seconds`."""
    if not srt_duration_ms or srt_duration_ms <= 0:
        return 1.0

    allowed_duration_ms = srt_duration_ms + int(max(0.0, target_extra_seconds) * 1000)
    if current_duration_ms <= allowed_duration_ms:
        return 1.0

    needed_factor = current_duration_ms / allowed_duration_ms
    return min(max(1.01, needed_factor), max(1.01, max_speed_factor))


def build_atempo_filter(speed_factor: float) -> str:
    """Tạo chuỗi ffmpeg atempo để tăng tốc nhưng giữ cao độ giọng ổn định."""
    factors: list[float] = []
    remaining = max(1.0, speed_factor)
    while remaining > 2.0:
        factors.append(2.0)
        remaining /= 2.0
    factors.append(remaining)
    return ",".join(f"atempo={factor:.6f}" for factor in factors)


def concat_mp3(
    results: Sequence[SpeechResult],
    output_path: Path,
    pause_ms: int | str = "natural",
    bitrate: str = "192k",
    srt_duration_ms: int | None = None,
    fit_to_srt_duration: bool = True,
    target_extra_seconds: float = 2.0,
    max_speed_factor: float = 1.5,
) -> None:
    """Ghép các MP3 tạm thành file MP3 hoàn chỉnh theo đúng thứ tự.

    Chỉ chèn khoảng nghỉ sau khi kết thúc một câu. Nếu một câu dài bị chia thành
    nhiều request TTS thì các mảnh trong cùng câu được ghép sát nhau.
    """
    if not results:
        raise ValueError("Không có đoạn audio nào để ghép")

    combined = AudioSegment.empty()

    for pos, result in enumerate(tqdm(results, desc="Ghép MP3", unit="đoạn")):
        combined += AudioSegment.from_file(result.path, format="mp3")
        if result.is_sentence_end and pos < len(results) - 1:
            current_pause_ms = resolve_pause_ms(result.text, pause_ms)
            if current_pause_ms > 0:
                combined += AudioSegment.silent(duration=current_pause_ms)

    before_fit_ms = len(combined)
    speed_factor = (
        calculate_fit_speed_factor(
            current_duration_ms=before_fit_ms,
            srt_duration_ms=srt_duration_ms,
            target_extra_seconds=target_extra_seconds,
            max_speed_factor=max_speed_factor,
        )
        if fit_to_srt_duration
        else 1.0
    )
    estimated_final_ms = int(before_fit_ms / speed_factor)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    export_kwargs: dict[str, object] = {"format": "mp3", "bitrate": bitrate}
    if speed_factor > 1.0:
        export_kwargs["parameters"] = ["-filter:a", build_atempo_filter(speed_factor)]
    combined.export(output_path, **export_kwargs)

    final_duration_ms = estimated_final_ms
    try:
        final_duration_ms = len(AudioSegment.from_file(output_path, format="mp3"))
    except Exception:
        pass

    if srt_duration_ms:
        print(f"Thời lượng SRT: {srt_duration_ms / 1000:.2f}s")
        print(f"Mục tiêu tối đa: {(srt_duration_ms / 1000) + target_extra_seconds:.2f}s")
    print(f"Thời lượng MP3 trước tinh chỉnh: {before_fit_ms / 1000:.2f}s")
    if speed_factor > 1.0:
        print(f"Đã tăng tốc audio bằng ffmpeg atempo: x{speed_factor:.3f}")
    print(f"Thời lượng MP3 cuối: {final_duration_ms / 1000:.2f}s")


def convert_srt_to_mp3(
    input_path: Path,
    output_path: Path,
    lang: str = "vi",
    tld: str = "com",
    provider: str = DEFAULT_PROVIDER,
    edge_voice: str | None = None,
    edge_rate: str = "+0%",
    workers: int = 8,
    slow: bool = False,
    pause_ms: int | str = "natural",
    max_chars_per_part: int = 700,
    max_sentence_chars: int = 700,
    merge_sentences: bool = True,
    ai_segment: bool = False,
    ai_segment_provider: str = DEFAULT_AI_SEGMENT_PROVIDER,
    openai_api_key: str | None = None,
    openai_model: str = DEFAULT_OPENAI_MODEL,
    gemini_api_key: str | None = None,
    gemini_model: str = DEFAULT_GEMINI_MODEL,
    fit_to_srt_duration: bool = True,
    target_extra_seconds: float = 2.0,
    max_speed_factor: float = 1.5,
    retries: int = 5,
    retry_delay: float = 3.0,
    bitrate: str = "192k",
    keep_temp: bool = False,
) -> Path:
    """Pipeline hoàn chỉnh: đọc SRT, gom câu, TTS đa luồng, ghép MP3."""
    input_path = input_path.expanduser().resolve()
    output_path = output_path.expanduser().resolve()

    if not input_path.exists():
        raise FileNotFoundError(f"Không tìm thấy file SRT: {input_path}")

    provider = normalize_provider(provider)
    edge_voice = edge_voice or default_edge_voice(lang)

    srt_text = read_text_auto(input_path)
    srt_duration_ms = get_srt_duration_ms(srt_text)
    raw_captions = parse_srt_text(srt_text)
    captions: list[str]
    resolved_ai_provider = normalize_ai_segment_provider(ai_segment_provider)
    resolved_openai_key = openai_api_key or os.getenv("OPENAI_API_KEY")
    resolved_gemini_key = gemini_api_key or os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY")
    used_ai_segment = False

    if ai_segment:
        try:
            if resolved_ai_provider == "gpt":
                if not resolved_openai_key:
                    raise RuntimeError("chưa có OPENAI_API_KEY")
                captions = ai_segment_sentences_with_gpt(
                    raw_captions,
                    api_key=resolved_openai_key,
                    model=openai_model,
                    max_sentence_chars=max_sentence_chars,
                )
            else:
                if not resolved_gemini_key:
                    raise RuntimeError("chưa có GEMINI_API_KEY hoặc GOOGLE_API_KEY")
                captions = ai_segment_sentences_with_gemini(
                    raw_captions,
                    api_key=resolved_gemini_key,
                    model=gemini_model,
                    max_sentence_chars=max_sentence_chars,
                )

            if not captions:
                raise RuntimeError(f"{resolved_ai_provider} không trả về câu nào")
            used_ai_segment = True
        except Exception as exc:  # noqa: BLE001 - fallback để không mất job TTS
            print(f"Cảnh báo: AI tách câu bằng {resolved_ai_provider} lỗi, fallback về tách câu thường: {exc}")
            captions = (
                merge_incomplete_sentences(raw_captions, max_sentence_chars=max_sentence_chars)
                if merge_sentences
                else fallback_split_text_into_sentences(" ".join(raw_captions), max_sentence_chars=max_sentence_chars)
            )
    else:
        captions = (
            merge_incomplete_sentences(raw_captions, max_sentence_chars=max_sentence_chars)
            if merge_sentences
            else fallback_split_text_into_sentences(" ".join(raw_captions), max_sentence_chars=max_sentence_chars)
        )

    parts = build_speech_parts(captions, max_chars_per_part=max_chars_per_part)

    if not raw_captions:
        raise ValueError("File SRT không có nội dung lời thoại để đọc")
    if not parts:
        raise ValueError("Không tạo được phần đọc nào từ file SRT")

    temp_dir = Path(tempfile.mkdtemp(prefix="srt_tts_"))
    print(f"Số block có lời trong SRT: {len(raw_captions)}")
    print(f"Số câu/cụm đọc sau khi tách: {len(captions)}")
    print(f"Số đoạn TTS sau khi chia kỹ thuật: {len(parts)}")
    if srt_duration_ms:
        print(f"Thời lượng mục tiêu từ SRT: {srt_duration_ms / 1000:.2f}s")
    print(f"AI tách câu: {used_ai_segment} (provider: {resolved_ai_provider})")
    print(f"Gom block bị ngắt giữa câu: {merge_sentences}")
    print(f"Provider TTS: {provider}")
    if provider == "edge":
        print(f"Edge voice: {edge_voice}")
        print(f"Edge rate: {edge_rate}")
    print(f"Khoảng nghỉ giữa câu: {pause_ms}")
    print(f"Tự tinh chỉnh tốc độ theo SRT: {fit_to_srt_duration}")
    print(f"Thư mục tạm: {temp_dir}")

    try:
        results = synthesize_all(
            parts=parts,
            temp_dir=temp_dir,
            provider=provider,
            lang=lang,
            tld=tld,
            slow=slow,
            edge_voice=edge_voice,
            edge_rate=edge_rate,
            workers=workers,
            retries=retries,
            retry_delay=retry_delay,
        )
        concat_mp3(
            results,
            output_path=output_path,
            pause_ms=pause_ms,
            bitrate=bitrate,
            srt_duration_ms=srt_duration_ms,
            fit_to_srt_duration=fit_to_srt_duration,
            target_extra_seconds=target_extra_seconds,
            max_speed_factor=max_speed_factor,
        )
    finally:
        if keep_temp:
            print(f"Giữ file tạm tại: {temp_dir}")
        else:
            shutil.rmtree(temp_dir, ignore_errors=True)

    print(f"Hoàn tất: {output_path}")
    return output_path


def positive_int(value: str) -> int:
    parsed = int(value)
    if parsed < 1:
        raise argparse.ArgumentTypeError("Giá trị phải >= 1")
    return parsed


def non_negative_int(value: str) -> int:
    parsed = int(value)
    if parsed < 0:
        raise argparse.ArgumentTypeError("Giá trị phải >= 0")
    return parsed


def pause_value(value: str) -> int | str:
    normalized = value.strip().lower()
    if normalized in {"natural", "auto", "tu-nhien", "tu nhien", "tự nhiên"}:
        return "natural"
    return non_negative_int(value)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Đọc file SRT thành MP3 bằng Edge TTS/gTTS, gom các block bị ngắt giữa câu."
    )
    parser.add_argument("input", type=Path, help="Đường dẫn file .srt")
    parser.add_argument("-o", "--output", type=Path, default=Path("output.mp3"), help="File MP3 đầu ra")
    parser.add_argument("--lang", default="vi", help="Mã ngôn ngữ, ví dụ: vi, en, ja, ko")
    parser.add_argument("--tld", default="com", help="Google TTS top-level domain nếu dùng provider gtts")
    parser.add_argument("--provider", choices=sorted(SUPPORTED_PROVIDERS), default=DEFAULT_PROVIDER, help="TTS provider")
    parser.add_argument("--edge-voice", default=None, help="Voice Edge TTS, ví dụ: vi-VN-HoaiMyNeural")
    parser.add_argument("--edge-rate", default="+0%", help="Tốc độ Edge TTS, ví dụ: +0%, +10%, -10%")
    parser.add_argument("--workers", type=positive_int, default=8, help="Số luồng tạo giọng song song")
    parser.add_argument("--slow", action="store_true", help="Đọc chậm; mặc định là tốc độ bình thường")
    parser.add_argument(
        "--pause-ms",
        type=pause_value,
        default="natural",
        help="Khoảng nghỉ giữa các câu: natural/auto hoặc số ms cố định",
    )
    parser.add_argument("--max-chars", type=positive_int, default=700, help="Số ký tự tối đa mỗi request TTS")
    parser.add_argument(
        "--max-sentence-chars",
        type=positive_int,
        default=700,
        help="Độ dài tối đa khi gom các block bị ngắt giữa câu",
    )
    parser.add_argument(
        "--no-merge-sentences",
        action="store_false",
        dest="merge_sentences",
        help="Tắt gom block SRT thành câu hoàn chỉnh",
    )
    parser.add_argument("--ai-segment", action="store_true", help="Dùng AI API để nhận diện/tách câu tự nhiên")
    parser.add_argument(
        "--ai-segment-provider",
        choices=sorted(SUPPORTED_AI_SEGMENT_PROVIDERS),
        default=DEFAULT_AI_SEGMENT_PROVIDER,
        help="Provider AI dùng để tách câu, mặc định gpt",
    )
    parser.add_argument("--openai-api-key", default=None, help="OpenAI API key; nếu bỏ trống sẽ đọc OPENAI_API_KEY")
    parser.add_argument("--openai-model", default=DEFAULT_OPENAI_MODEL, help="OpenAI GPT model dùng để tách câu")
    parser.add_argument(
        "--gemini-api-key",
        default=None,
        help="Gemini API key; nếu bỏ trống sẽ đọc GEMINI_API_KEY hoặc GOOGLE_API_KEY",
    )
    parser.add_argument("--gemini-model", default=DEFAULT_GEMINI_MODEL, help="Gemini model dùng để tách câu")
    parser.add_argument(
        "--no-fit-duration",
        action="store_false",
        dest="fit_to_srt_duration",
        help="Tắt tự tăng tốc nếu MP3 dài hơn thời lượng SRT quá nhiều",
    )
    parser.add_argument(
        "--target-extra-seconds",
        type=float,
        default=2.0,
        help="Cho phép MP3 dài hơn SRT bao nhiêu giây trước khi tăng tốc",
    )
    parser.add_argument(
        "--max-speed-factor",
        type=float,
        default=1.5,
        help="Mức tăng tốc tối đa khi fit thời lượng, ví dụ 1.5 = nhanh hơn 50%",
    )
    parser.add_argument("--retries", type=positive_int, default=5, help="Số lần thử lại khi tạo một đoạn lỗi")
    parser.add_argument("--retry-delay", type=float, default=3.0, help="Thời gian chờ retry cơ bản, giây")
    parser.add_argument("--bitrate", default="192k", help="Bitrate MP3 đầu ra")
    parser.add_argument("--keep-temp", action="store_true", help="Giữ lại các MP3 tạm để debug")
    parser.set_defaults(merge_sentences=True, fit_to_srt_duration=True)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        convert_srt_to_mp3(
            input_path=args.input,
            output_path=args.output,
            lang=args.lang,
            tld=args.tld,
            provider=args.provider,
            edge_voice=args.edge_voice,
            edge_rate=args.edge_rate,
            workers=args.workers,
            slow=args.slow,
            pause_ms=args.pause_ms,
            max_chars_per_part=args.max_chars,
            max_sentence_chars=args.max_sentence_chars,
            merge_sentences=args.merge_sentences,
            ai_segment=args.ai_segment,
            ai_segment_provider=args.ai_segment_provider,
            openai_api_key=args.openai_api_key,
            openai_model=args.openai_model,
            gemini_api_key=args.gemini_api_key,
            gemini_model=args.gemini_model,
            fit_to_srt_duration=args.fit_to_srt_duration,
            target_extra_seconds=args.target_extra_seconds,
            max_speed_factor=args.max_speed_factor,
            retries=args.retries,
            retry_delay=args.retry_delay,
            bitrate=args.bitrate,
            keep_temp=args.keep_temp,
        )
    except Exception as exc:  # noqa: BLE001 - CLI cần báo lỗi rõ
        print(f"Lỗi: {exc}", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
