"""Module sinh kịch bản voiceover bằng Gemini API (thư viện google-genai)."""

from __future__ import annotations

import logging
import os
import re
from typing import Optional

from dotenv import load_dotenv
from google import genai
from google.genai import types
from google.genai.errors import APIError

logger = logging.getLogger(__name__)

DEFAULT_MODEL = "gemini-2.5-flash"

SYSTEM_INSTRUCTION = """Bạn là chuyên gia viết kịch bản Shopee Video Affiliate tiếng Việt ngắn gọn, tự nhiên và giàu sức thuyết phục.

YÊU CẦU BẮT BUỘC:
1. Thời lượng đọc: 15–20 giây (khoảng 45–60 chữ tiếng Việt).
2. Cấu trúc:
   - Câu mở đầu (hook) thu hút ngay trong 3 giây đầu tiên.
   - Nêu 1–2 ưu điểm thực tế, dễ hình dung nhất của sản phẩm và đề cập giá hợp lý.
   - Câu chốt đơn gọn, tự nhiên ở cuối (ví dụ: bấm vào giỏ hàng góc trái để săn ngay).
3. Cách viết cho công cụ đọc giọng nói (TTS):
   - Viết giá và đơn vị bằng lời dễ đọc tự nhiên (ví dụ: "199 nghìn đồng" thay vì "199.000đ" hay "199k").
   - Ngắt câu hợp lý bằng dấu phẩy và dấu chấm để giọng đọc có nhịp nghỉ tự nhiên.
   - CHỈ trả về đúng phần lời thoại thuần túy.
   - TUYỆT ĐỐI KHÔNG thêm ghi chú cảnh quay, nhãn như "Hook:", "Lời thoại:", nội dung trong ngoặc vuông/ngoặc đơn, markdown (*, #), hashtag, hay emoji.
"""

# Regex lọc các ký tự không phù hợp khi đưa vào TTS
_BRACKET_NOTE_RE = re.compile(r"\[[^\]]*\]|\([^\)]*\)")
_LABEL_PREFIX_RE = re.compile(
    r"^(?:hook|mở bài|thân bài|kết bài|cta|lời thoại|voiceover)\s*[:\-]\s*",
    flags=re.IGNORECASE | re.MULTILINE,
)
_MARKDOWN_RE = re.compile(r"[*_`#>~]+")
_HASHTAG_RE = re.compile(r"#\S+")
_EMOJI_RE = re.compile(
    "["
    "\U0001F300-\U0001F9FF"
    "\U0001FA00-\U0001FAFF"
    "\U00002600-\U000027BF"
    "\U0000FE0F"
    "\U0000200D"
    "]+",
    flags=re.UNICODE,
)


def clean_voiceover_text(raw_text: str) -> str:
    """Làm sạch văn bản đầu ra để đảm bảo chỉ còn lời thoại thuần cho TTS."""
    text = raw_text.strip()
    # Bỏ dấu ngoặc kép bao toàn bộ đoạn nếu LLM tự thêm vào
    if len(text) >= 2 and text[0] in {'"', "“"} and text[-1] in {'"', "”"}:
        text = text[1:-1].strip()

    text = _BRACKET_NOTE_RE.sub(" ", text)
    text = _HASHTAG_RE.sub(" ", text)
    text = _EMOJI_RE.sub(" ", text)
    text = _LABEL_PREFIX_RE.sub("", text)
    text = _MARKDOWN_RE.sub("", text)
    # Chuẩn hóa xuống dòng và khoảng trắng thừa
    text = re.sub(r"\s+", " ", text).strip()
    return text


def generate_script(
    product_name: str,
    price: str,
    description: str,
    *,
    model: Optional[str] = None,
    api_key: Optional[str] = None,
) -> str:
    """Gọi Gemini API để tạo kịch bản voiceover 15–20 giây (45–60 chữ).

    Args:
        product_name: Tên sản phẩm.
        price: Giá bán (ví dụ: "189.000đ" hoặc "189 nghìn đồng").
        description: Mô tả ngắn về công dụng / điểm nổi bật.
        model: Tên model Gemini (mặc định đọc từ biến môi trường GEMINI_MODEL).
        api_key: API key tùy chọn (mặc định đọc từ GEMINI_API_KEY trong .env).

    Returns:
        Chuỗi lời thoại thuần, sẵn sàng truyền vào edge-tts.
    """
    load_dotenv()

    product_name = (product_name or "").strip()
    price = (price or "").strip()
    description = (description or "").strip()

    if not product_name:
        raise ValueError("Tên sản phẩm không được để trống.")
    if not price:
        raise ValueError("Giá sản phẩm không được để trống.")
    if not description:
        raise ValueError("Mô tả sản phẩm không được để trống.")

    resolved_key = (api_key or os.getenv("GEMINI_API_KEY") or "").strip()
    if not resolved_key or resolved_key == "your_gemini_api_key_here":
        raise RuntimeError(
            "Chưa cấu hình GEMINI_API_KEY. Hãy copy file .env.example thành .env "
            "và điền API key lấy từ https://aistudio.google.com/apikey."
        )

    resolved_model = (model or os.getenv("GEMINI_MODEL") or DEFAULT_MODEL).strip()

    user_prompt = (
        "Hãy viết kịch bản voiceover 15–20 giây (45–60 chữ) cho sản phẩm Shopee sau:\n"
        f"- Tên sản phẩm: {product_name}\n"
        f"- Giá bán: {price}\n"
        f"- Mô tả ngắn: {description}\n\n"
        "Chỉ trả về đúng lời thoại thuần bằng tiếng Việt."
    )

    logger.info("Đang gọi Gemini (%s) để tạo kịch bản...", resolved_model)

    try:
        client = genai.Client(api_key=resolved_key)
        response = client.models.generate_content(
            model=resolved_model,
            contents=user_prompt,
            config=types.GenerateContentConfig(
                system_instruction=SYSTEM_INSTRUCTION,
                temperature=0.7,
                max_output_tokens=256,
            ),
        )
    except APIError as exc:
        raise RuntimeError(f"Lỗi khi gọi Gemini API ({exc.code}): {exc.message}") from exc
    except Exception as exc:
        raise RuntimeError(f"Không thể kết nối tới Gemini API: {exc}") from exc

    raw_text = (response.text or "").strip()
    if not raw_text:
        raise RuntimeError("Gemini API trả về nội dung rỗng. Vui lòng thử lại.")

    script = clean_voiceover_text(raw_text)
    if not script:
        raise RuntimeError("Kịch bản sau khi làm sạch bị rỗng.")

    word_count = len(script.split())
    logger.info("Đã tạo kịch bản (%d từ): %s", word_count, script)
    return script
