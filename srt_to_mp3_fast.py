#!/usr/bin/env python3
"""Chuyển file SRT thành MP3 đọc liền mạch bằng nhiều luồng.

- Không căn thời gian theo subtitle.
- Tạo giọng từng đoạn bằng gTTS song song.
- Ghép tất cả audio đúng thứ tự thành một file MP3.
"""

from __future__ import annotations

import argparse
import html
import re
import shutil
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Sequence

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
HTML_TAG_RE = re.compile(r"<[^>]+>")
SRT_STYLE_RE = re.compile(r"\{\\.*?\}")
MULTISPACE_RE = re.compile(r"\s+")
SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?。！？…])\s+")


@dataclass(frozen=True)
class SpeechPart:
    index: int
    text: str


@dataclass(frozen=True)
class SpeechResult:
    index: int
    path: Path
    text: str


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


def parse_srt_text(srt_text: str) -> list[str]:
    """Tách SRT thành danh sách câu/đoạn cần đọc theo thứ tự xuất hiện."""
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
    """Tạo danh sách phần đọc cuối cùng, đánh số liên tục để ghép đúng thứ tự."""
    parts: list[SpeechPart] = []
    for caption in captions:
        for chunk in split_long_text(caption, max_chars_per_part):
            parts.append(SpeechPart(index=len(parts), text=chunk))
    return parts


def estimate_natural_pause_ms(text: str, min_pause_ms: int = 220, max_pause_ms: int = 900) -> int:
    """Ước lượng khoảng nghỉ tự nhiên dựa trên dấu câu và độ dài câu."""
    cleaned = clean_caption_text(text).rstrip(' "\'”’)]}»').strip()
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
    """Trả về số ms nghỉ giữa hai đoạn, hỗ trợ chế độ natural/auto."""
    if isinstance(pause_ms, str):
        normalized = pause_ms.strip().lower()
        if normalized in {"natural", "auto", "tu-nhien", "tu nhien", "tự nhiên"}:
            return estimate_natural_pause_ms(text)
        return max(0, int(normalized))
    return max(0, int(pause_ms))


def synthesize_part(
    part: SpeechPart,
    temp_dir: Path,
    lang: str,
    tld: str,
    slow: bool,
    retries: int,
    retry_delay: float,
) -> SpeechResult:
    """Tạo một file MP3 tạm cho một phần text, có retry khi lỗi mạng/API."""
    out_path = temp_dir / f"part_{part.index:06d}.mp3"
    last_error: Exception | None = None

    for attempt in range(1, retries + 1):
        try:
            tts = gTTS(text=part.text, lang=lang, tld=tld, slow=slow)
            tts.save(str(out_path))
            if out_path.exists() and out_path.stat().st_size > 0:
                return SpeechResult(index=part.index, path=out_path, text=part.text)
            raise RuntimeError(f"File audio rỗng: {out_path}")
        except Exception as exc:  # noqa: BLE001 - cần retry mọi lỗi mạng/TTS
            last_error = exc
            if attempt < retries:
                time.sleep(retry_delay * attempt)

    raise RuntimeError(f"Không tạo được audio cho phần #{part.index}: {part.text[:80]!r}") from last_error


def synthesize_all(
    parts: Sequence[SpeechPart],
    temp_dir: Path,
    lang: str,
    tld: str,
    slow: bool,
    workers: int,
    retries: int,
    retry_delay: float,
) -> list[SpeechResult]:
    """Tạo audio bằng nhiều luồng và trả kết quả đã sắp theo thứ tự."""
    if not parts:
        return []

    workers = max(1, min(workers, len(parts)))
    results: list[SpeechResult] = []

    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = [
            executor.submit(
                synthesize_part,
                part,
                temp_dir,
                lang,
                tld,
                slow,
                retries,
                retry_delay,
            )
            for part in parts
        ]

        for future in tqdm(as_completed(futures), total=len(futures), desc="Tạo giọng", unit="đoạn"):
            results.append(future.result())

    return sorted(results, key=lambda item: item.index)


def concat_mp3(
    results: Sequence[SpeechResult],
    output_path: Path,
    pause_ms: int | str = "natural",
    bitrate: str = "192k",
) -> None:
    """Ghép các MP3 tạm thành file MP3 hoàn chỉnh theo đúng thứ tự."""
    if not results:
        raise ValueError("Không có đoạn audio nào để ghép")

    combined = AudioSegment.empty()

    for pos, result in enumerate(tqdm(results, desc="Ghép MP3", unit="đoạn")):
        combined += AudioSegment.from_file(result.path, format="mp3")
        if pos < len(results) - 1:
            current_pause_ms = resolve_pause_ms(result.text, pause_ms)
            if current_pause_ms > 0:
                combined += AudioSegment.silent(duration=current_pause_ms)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    combined.export(output_path, format="mp3", bitrate=bitrate)


def convert_srt_to_mp3(
    input_path: Path,
    output_path: Path,
    lang: str = "vi",
    tld: str = "com",
    workers: int = 8,
    slow: bool = False,
    pause_ms: int | str = "natural",
    max_chars_per_part: int = 350,
    retries: int = 3,
    retry_delay: float = 1.5,
    bitrate: str = "192k",
    keep_temp: bool = False,
) -> Path:
    """Pipeline hoàn chỉnh: đọc SRT, TTS đa luồng, ghép MP3."""
    input_path = input_path.expanduser().resolve()
    output_path = output_path.expanduser().resolve()

    if not input_path.exists():
        raise FileNotFoundError(f"Không tìm thấy file SRT: {input_path}")

    srt_text = read_text_auto(input_path)
    captions = parse_srt_text(srt_text)
    parts = build_speech_parts(captions, max_chars_per_part=max_chars_per_part)

    if not captions:
        raise ValueError("File SRT không có nội dung lời thoại để đọc")
    if not parts:
        raise ValueError("Không tạo được phần đọc nào từ file SRT")

    temp_dir = Path(tempfile.mkdtemp(prefix="srt_tts_"))
    print(f"Số block có lời: {len(captions)}")
    print(f"Số đoạn TTS sau khi chia: {len(parts)}")
    print(f"Khoảng nghỉ giữa câu: {pause_ms}")
    print(f"Thư mục tạm: {temp_dir}")

    try:
        results = synthesize_all(
            parts=parts,
            temp_dir=temp_dir,
            lang=lang,
            tld=tld,
            slow=slow,
            workers=workers,
            retries=retries,
            retry_delay=retry_delay,
        )
        concat_mp3(results, output_path=output_path, pause_ms=pause_ms, bitrate=bitrate)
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
        description="Đọc file SRT thành MP3 liền mạch bằng gTTS đa luồng, không căn timing subtitle."
    )
    parser.add_argument("input", type=Path, help="Đường dẫn file .srt")
    parser.add_argument("-o", "--output", type=Path, default=Path("output.mp3"), help="File MP3 đầu ra")
    parser.add_argument("--lang", default="vi", help="Mã ngôn ngữ gTTS, ví dụ: vi, en, ja, ko")
    parser.add_argument("--tld", default="com", help="Google TTS top-level domain, mặc định: com")
    parser.add_argument("--workers", type=positive_int, default=8, help="Số luồng tạo giọng song song")
    parser.add_argument("--slow", action="store_true", help="Đọc chậm; mặc định là tốc độ bình thường")
    parser.add_argument(
        "--pause-ms",
        type=pause_value,
        default="natural",
        help="Khoảng nghỉ giữa các đoạn: natural/auto hoặc số ms cố định",
    )
    parser.add_argument("--max-chars", type=positive_int, default=350, help="Số ký tự tối đa mỗi request TTS")
    parser.add_argument("--retries", type=positive_int, default=3, help="Số lần thử lại khi tạo một đoạn lỗi")
    parser.add_argument("--retry-delay", type=float, default=1.5, help="Thời gian chờ retry cơ bản, giây")
    parser.add_argument("--bitrate", default="192k", help="Bitrate MP3 đầu ra")
    parser.add_argument("--keep-temp", action="store_true", help="Giữ lại các MP3 tạm để debug")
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
            workers=args.workers,
            slow=args.slow,
            pause_ms=args.pause_ms,
            max_chars_per_part=args.max_chars,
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
