"""Module tạo giọng đọc tiếng Việt và phụ đề SRT đồng bộ thời gian bằng edge-tts."""

from __future__ import annotations

import asyncio
import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional, Tuple, Union

import edge_tts

logger = logging.getLogger(__name__)

DEFAULT_VOICE = "vi-VN-HoaiMyNeural"  # Nữ tự nhiên; có thể đổi sang vi-VN-NamMinhNeural
DEFAULT_RATE = "+5%"  # Đọc nhanh nhẹ một chút cho hợp nhịp video ngắn Shopee

# Ngưỡng gom từ thành một dòng phụ đề ngắn dễ đọc trên điện thoại
_DEFAULT_MAX_WORDS_PER_CUE = 6
_PUNCTUATION_BREAK = (".", ",", "!", "?", ";", ":", "…")
_PAUSE_BREAK_NS = 350_000_000  # 0.35s (edge-tts offset/duration tính theo đơn vị 100ns)


@dataclass
class _TimedWord:
    text: str
    start_ticks: int  # 1 tick = 100 nanoseconds
    end_ticks: int


def _ticks_to_srt_timestamp(ticks: int) -> str:
    """Chuyển đơn vị 100ns của edge-tts sang định dạng SRT HH:MM:SS,mmm."""
    total_ms = max(0, int(round(ticks / 10_000)))
    hours, rem = divmod(total_ms, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    seconds, ms = divmod(rem, 1_000)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d},{ms:03d}"


def _build_short_srt_from_words(
    words: List[_TimedWord],
    max_words: int = _DEFAULT_MAX_WORDS_PER_CUE,
) -> str:
    """Gom các từ thành từng cụm ngắn 4–6 từ để phụ đề dọc 9:16 dễ đọc."""
    if not words:
        return ""

    cues: List[Tuple[int, int, str]] = []
    bucket: List[_TimedWord] = []

    def flush_bucket() -> None:
        if not bucket:
            return
        start = bucket[0].start_ticks
        end = max(bucket[-1].end_ticks, start + 1_000_000)  # tối thiểu 0.1s
        text = " ".join(w.text for w in bucket).strip()
        if text:
            cues.append((start, end, text))
        bucket.clear()

    for idx, word in enumerate(words):
        if bucket:
            # Tách dòng nếu có khoảng nghỉ rõ giữa hai từ
            gap_ns = (word.start_ticks - bucket[-1].end_ticks) * 100
            if gap_ns >= _PAUSE_BREAK_NS:
                flush_bucket()

        bucket.append(word)

        ends_punct = word.text.endswith(_PUNCTUATION_BREAK)
        word_count = sum(len(w.text.split()) for w in bucket)
        reached_limit = word_count >= max_words
        is_last = idx == len(words) - 1

        if ends_punct or reached_limit or is_last:
            flush_bucket()

    lines: List[str] = []
    for index, (start, end, text) in enumerate(cues, start=1):
        lines.append(
            f"{index}\n"
            f"{_ticks_to_srt_timestamp(start)} --> {_ticks_to_srt_timestamp(end)}\n"
            f"{text}\n"
        )
    return "\n".join(lines).strip() + "\n"


async def _synthesize_with_boundary(
    text: str,
    voice: str,
    rate: str,
    volume: str,
    pitch: str,
    audio_path: Path,
    boundary: str,
    max_words_per_cue: int,
) -> str:
    """Thực thi stream edge-tts với chế độ boundary chỉ định."""
    communicate = edge_tts.Communicate(
        text=text,
        voice=voice,
        rate=rate,
        volume=volume,
        pitch=pitch,
        boundary=boundary,
    )
    sub_maker = edge_tts.SubMaker()
    word_events: List[_TimedWord] = []

    with audio_path.open("wb") as audio_file:
        async for chunk in communicate.stream():
            chunk_type = chunk.get("type")
            if chunk_type == "audio":
                audio_file.write(chunk["data"])
            elif chunk_type == "WordBoundary":
                offset = int(chunk["offset"])
                duration = int(chunk["duration"])
                word_text = str(chunk["text"]).strip()
                if word_text:
                    word_events.append(
                        _TimedWord(
                            text=word_text,
                            start_ticks=offset,
                            end_ticks=offset + duration,
                        )
                    )
                sub_maker.feed(chunk)
            elif chunk_type == "SentenceBoundary":
                sub_maker.feed(chunk)

    if boundary == "WordBoundary" and word_events:
        return _build_short_srt_from_words(word_events, max_words=max_words_per_cue)

    return sub_maker.get_srt()


async def generate_tts_async(
    text: str,
    audio_path: Union[str, Path] = "output/voice.mp3",
    srt_path: Union[str, Path] = "output/sub.srt",
    *,
    voice: Optional[str] = None,
    rate: str = DEFAULT_RATE,
    volume: str = "+0%",
    pitch: str = "+0Hz",
    max_words_per_cue: int = _DEFAULT_MAX_WORDS_PER_CUE,
) -> Tuple[Path, Path]:
    """Hàm async tạo file âm thanh MP3 và phụ đề SRT bằng edge-tts."""
    cleaned_text = (text or "").strip()
    if not cleaned_text:
        raise ValueError("Nội dung kịch bản đưa vào TTS không được để trống.")

    resolved_voice = (voice or os.getenv("TTS_VOICE") or DEFAULT_VOICE).strip()
    audio_out = Path(audio_path)
    srt_out = Path(srt_path)
    audio_out.parent.mkdir(parents=True, exist_ok=True)
    srt_out.parent.mkdir(parents=True, exist_ok=True)

    logger.info("Đang tạo giọng đọc (%s, rate=%s)...", resolved_voice, rate)

    try:
        srt_content = await _synthesize_with_boundary(
            text=cleaned_text,
            voice=resolved_voice,
            rate=rate,
            volume=volume,
            pitch=pitch,
            audio_path=audio_out,
            boundary="WordBoundary",
            max_words_per_cue=max_words_per_cue,
        )
        # Fallback sang SentenceBoundary nếu giọng đọc không trả dữ liệu WordBoundary
        if not srt_content.strip():
            logger.warning(
                "Không nhận được WordBoundary từ giọng %s, chuyển sang SentenceBoundary.",
                resolved_voice,
            )
            srt_content = await _synthesize_with_boundary(
                text=cleaned_text,
                voice=resolved_voice,
                rate=rate,
                volume=volume,
                pitch=pitch,
                audio_path=audio_out,
                boundary="SentenceBoundary",
                max_words_per_cue=max_words_per_cue,
            )
    except Exception as exc:
        raise RuntimeError(
            f"Lỗi khi tạo giọng đọc bằng edge-tts (kiểm tra kết nối mạng và tên giọng '{resolved_voice}'): {exc}"
        ) from exc

    if not audio_out.exists() or audio_out.stat().st_size == 0:
        raise RuntimeError(f"File âm thanh xuất ra bị rỗng: {audio_out}")

    if not srt_content.strip():
        raise RuntimeError("edge-tts không tạo được dữ liệu phụ đề SRT.")

    srt_out.write_text(srt_content, encoding="utf-8")
    logger.info("Đã xuất âm thanh: %s (%d bytes)", audio_out, audio_out.stat().st_size)
    logger.info("Đã xuất phụ đề: %s", srt_out)
    return audio_out, srt_out


def generate_tts(
    text: str,
    audio_path: Union[str, Path] = "output/voice.mp3",
    srt_path: Union[str, Path] = "output/sub.srt",
    *,
    voice: Optional[str] = None,
    rate: str = DEFAULT_RATE,
    volume: str = "+0%",
    pitch: str = "+0Hz",
    max_words_per_cue: int = _DEFAULT_MAX_WORDS_PER_CUE,
) -> Tuple[Path, Path]:
    """Hàm đồng bộ tạo file voice.mp3 và sub.srt từ lời thoại."""
    return asyncio.run(
        generate_tts_async(
            text=text,
            audio_path=audio_path,
            srt_path=srt_path,
            voice=voice,
            rate=rate,
            volume=volume,
            pitch=pitch,
            max_words_per_cue=max_words_per_cue,
        )
    )
