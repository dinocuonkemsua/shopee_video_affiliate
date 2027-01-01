"""Module sinh kịch bản voiceover bằng Gemini REST API (chỉ dùng urllib chuẩn)."""

from __future__ import annotations

import json
import logging
import os
import re
import urllib.error
import urllib.request
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

DEFAULT_MODEL = "gemini-2.5-flash"
GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta/models"
REQUEST_TIMEOUT_SECONDS = 30

SYSTEM_INSTRUCTION = """Bạn là chuyên gia viết kịch bản Shopee Video Affiliate tiếng Việt ngắn gọn, tự nhiên và cuốn hút.

YÊU CẦU BẮT BUỘC:
1. Độ dài chính xác: khoảng 45–55 chữ tiếng Việt (đọc vừa khít ~15 giây, hợp với 10 ảnh chuyển nhanh).
2. Cấu trúc:
   - Câu mở đầu (hook) đánh trúng nhu cầu ngay 3 giây đầu.
   - Nêu ngắn gọn 1–2 ưu điểm thực tế nhất và nhắc mức giá hấp dẫn.
   - Câu chốt đơn gọn, tự nhiên ở cuối (ví dụ: bấm giỏ hàng góc trái chốt ngay).
3. Tối ưu cho giọng đọc TTS tiếng Việt:
   - Viết giá và đơn vị bằng chữ dễ đọc tự nhiên (ví dụ: "159 nghìn đồng", không viết "159.000đ" hay "159k"). Nếu giá chưa rõ số cụ thể, hãy nhắc tự nhiên là "mức giá siêu mềm đang có trong giỏ hàng".
   - Ngắt nhịp gọn bằng dấu phẩy và dấu chấm.
   - CHỈ trả về đúng lời thoại thuần túy.
   - TUYỆT ĐỐI KHÔNG thêm ghi chú cảnh quay, nhãn ("Hook:", "Lời thoại:"), nội dung trong ngoặc vuông/ngoặc đơn, markdown (*, #), hashtag hay emoji.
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


def load_env_file(env_path: Optional[Path] = None) -> None:
    """Đọc file .env bằng thư viện chuẩn (ưu tiên python-dotenv nếu có)."""
    target = env_path or (Path(__file__).resolve().parent.parent / ".env")
    if not target.exists():
        # Thử thêm .env ở thư mục làm việc hiện tại
        cwd_env = Path.cwd() / ".env"
        if cwd_env.exists():
            target = cwd_env
        else:
            return

    try:
        from dotenv import load_dotenv

        load_dotenv(dotenv_path=target, override=False)
        return
    except ImportError:
        pass

    # Fallback thuần Python không cần cài python-dotenv
    for raw_line in target.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
            value = value[1:-1]
        if key and key not in os.environ:
            os.environ[key] = value


def clean_voiceover_text(raw_text: str) -> str:
    """Làm sạch văn bản đầu ra để đảm bảo chỉ còn lời thoại thuần cho TTS."""
    text = raw_text.strip()
    # Bỏ dấu ngoặc kép bao toàn bộ đoạn nếu LLM tự thêm vào
    if len(text) >= 2 and text[0] in {'"', "“"} and text[-1] in {'"', "”"}:
        text = text[1:-1].strip()

    text = _BRACKET_NOTE_RE.sub(" ", text)
    text = _HASHTAG_RE.sub(" ", text)
    text = _EMOJI_RE.sub(" ", text)
    text = _MARKDOWN_RE.sub("", text).strip()
    text = _LABEL_PREFIX_RE.sub("", text)
    # Chuẩn hóa xuống dòng và khoảng trắng thừa
    text = re.sub(r"\s+", " ", text).strip()
    return text


def _extract_gemini_text(payload: dict) -> str:
    """Trích xuất chuỗi text từ JSON phản hồi của Gemini REST API."""
    candidates = payload.get("candidates") or []
    if not candidates:
        block_reason = (payload.get("promptFeedback") or {}).get("blockReason")
        if block_reason:
            raise RuntimeError(f"Gemini từ chối tạo nội dung (blockReason={block_reason}).")
        raise RuntimeError("Gemini API không trả về ứng viên nội dung nào.")

    content = candidates[0].get("content") or {}
    parts = content.get("parts") or []
    texts = [str(part.get("text", "")) for part in parts if isinstance(part, dict) and part.get("text")]
    return " ".join(texts).strip()


def _parse_http_error(exc: urllib.error.HTTPError) -> str:
    """Rút gọn thông báo lỗi HTTP trả về từ Gemini API."""
    raw_body = exc.read().decode("utf-8", errors="replace")
    try:
        data = json.loads(raw_body)
        message = (data.get("error") or {}).get("message")
        if message:
            return f"HTTP {exc.code}: {message}"
    except json.JSONDecodeError:
        pass
    return f"HTTP {exc.code}: {raw_body[:300] or exc.reason}"


def generate_script(
    product_name: str,
    price: str,
    description: str,
    *,
    model: Optional[str] = None,
    api_key: Optional[str] = None,
) -> str:
    """Gọi Gemini REST API bằng urllib.request để tạo kịch bản 45–55 chữ (~15 giây).

    Args:
        product_name: Tên sản phẩm.
        price: Giá bán (ví dụ: "159 nghìn đồng" hoặc "159.000đ").
        description: Mô tả ngắn về công dụng / điểm nổi bật.
        model: Tên model Gemini (mặc định đọc từ GEMINI_MODEL trong .env).
        api_key: API key tùy chọn (mặc định đọc từ GEMINI_API_KEY trong .env).

    Returns:
        Chuỗi lời thoại thuần, sẵn sàng đưa vào edge-tts.
    """
    load_env_file()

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
    url = f"{GEMINI_API_BASE}/{resolved_model}:generateContent"

    user_prompt = (
        "Hãy viết kịch bản voiceover ngắn gọn đúng 45–55 chữ tiếng Việt "
        "(đọc khoảng 15 giây, hợp với 10 ảnh chuyển nhanh) cho sản phẩm Shopee sau:\n"
        f"- Tên sản phẩm: {product_name}\n"
        f"- Giá bán: {price}\n"
        f"- Mô tả ngắn: {description}\n\n"
        "Chỉ trả về đúng lời thoại thuần bằng tiếng Việt."
    )

    body = {
        "system_instruction": {
            "parts": [{"text": SYSTEM_INSTRUCTION}],
        },
        "contents": [
            {
                "role": "user",
                "parts": [{"text": user_prompt}],
            }
        ],
        "generationConfig": {
            "temperature": 0.7,
            "maxOutputTokens": 512,
        },
    }

    request = urllib.request.Request(
        url=url,
        data=json.dumps(body).encode("utf-8"),
        headers={
            "Content-Type": "application/json; charset=utf-8",
            "x-goog-api-key": resolved_key,
        },
        method="POST",
    )

    logger.info("Đang gọi Gemini REST API (%s) để tạo kịch bản...", resolved_model)

    try:
        with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS) as resp:
            response_data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"Lỗi khi gọi Gemini API ({_parse_http_error(exc)})") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Không thể kết nối tới Gemini API: {exc.reason}") from exc
    except TimeoutError as exc:
        raise RuntimeError("Quá thời gian chờ phản hồi từ Gemini API.") from exc
    except json.JSONDecodeError as exc:
        raise RuntimeError("Phản hồi từ Gemini API không đúng định dạng JSON.") from exc

    raw_text = _extract_gemini_text(response_data)
    if not raw_text:
        raise RuntimeError("Gemini API trả về nội dung rỗng. Vui lòng thử lại.")

    script = clean_voiceover_text(raw_text)
    if not script:
        raise RuntimeError("Kịch bản sau khi làm sạch bị rỗng.")

    word_count = len(script.split())
    logger.info("Đã tạo kịch bản (%d chữ): %s", word_count, script)
    return script
