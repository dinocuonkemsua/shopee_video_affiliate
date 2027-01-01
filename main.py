"""Điểm chạy chính (CLI) tạo video ngắn Shopee Video Affiliate 9:16."""

from __future__ import annotations

import argparse
import logging
import sys
import time
from pathlib import Path

from src.script_gen import generate_script, load_env_file
from src.shopee_scraper import fetch_shopee_product
from src.tts_gen import DEFAULT_RATE, DEFAULT_VOICE, generate_tts
from src.video_builder import build_video, check_ffmpeg_installed, collect_images

# =============================================================================
# THÔNG TIN SẢN PHẨM MẪU (dùng khi không truyền --url hoặc tham số CLI)
# =============================================================================
DEFAULT_PRODUCT = {
    "name": "Bình giữ nhiệt inox 304 kèm ống hút pastel 700ml",
    "price": "159 nghìn đồng",
    "description": (
        "Chất liệu inox 304 an toàn, giữ lạnh tới 12 giờ và giữ nóng 6 giờ, "
        "thiết kế màu xanh pastel gọn nhẹ, nắp kín chống tràn mang đi học đi làm cực tiện."
    ),
}

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_IMAGES_DIR = BASE_DIR / "input_images"
DEFAULT_OUTPUT_DIR = BASE_DIR / "output"


def setup_logging() -> None:
    """Cấu hình log rõ ràng cho từng bước chạy."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)-7s | %(message)s",
        datefmt="%H:%M:%S",
    )


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Tạo video ngắn tự động (1080x1920) cho Shopee Video Affiliate."
    )
    parser.add_argument(
        "--url",
        default=None,
        help="Link sản phẩm Shopee (đầy đủ hoặc rút gọn) để tự lấy thông tin và tải ảnh",
    )
    parser.add_argument(
        "--max-images",
        type=int,
        default=10,
        help="Số lượng ảnh tối đa tải về khi dùng --url (mặc định: 10)",
    )
    parser.add_argument("--name", default=DEFAULT_PRODUCT["name"], help="Tên sản phẩm")
    parser.add_argument("--price", default=DEFAULT_PRODUCT["price"], help="Giá sản phẩm")
    parser.add_argument(
        "--desc", default=DEFAULT_PRODUCT["description"], help="Mô tả ngắn sản phẩm"
    )
    parser.add_argument(
        "--images",
        type=Path,
        default=DEFAULT_IMAGES_DIR,
        help="Thư mục chứa ảnh sản phẩm (mặc định: input_images/)",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=DEFAULT_OUTPUT_DIR,
        help="Thư mục xuất file kết quả (mặc định: output/)",
    )
    parser.add_argument(
        "--voice",
        default=None,
        help=f"Giọng đọc edge-tts (mặc định đọc TTS_VOICE trong .env hoặc {DEFAULT_VOICE})",
    )
    parser.add_argument(
        "--rate",
        default=DEFAULT_RATE,
        help="Tốc độ đọc TTS (mặc định tăng nhẹ cho nhịp video ngắn; ví dụ: +0, +10, -10)",
    )
    parser.add_argument(
        "--fit-mode",
        choices=("blur", "crop"),
        default="blur",
        help="Cách chuẩn hóa khung 9:16: 'blur' (nền mờ giữ trọn sản phẩm) hoặc 'crop'",
    )
    parser.add_argument(
        "--script-text",
        default=None,
        help="Tùy chọn: dùng sẵn lời thoại này (bỏ qua bước gọi Gemini API để test nhanh)",
    )
    return parser.parse_args()


def run_pipeline(args: argparse.Namespace) -> Path:
    logger = logging.getLogger(__name__)
    started_at = time.perf_counter()

    logger.info("=== KIỂM TRA MÔI TRƯỜNG ===")
    check_ffmpeg_installed()

    product_name = args.name
    product_price = args.price
    product_desc = args.desc

    if args.url:
        logger.info("=== BƯỚC 0/3: LẤY THÔNG TIN & ẢNH TỪ SHOPEE ===")
        product = fetch_shopee_product(
            url=args.url,
            output_dir=args.images,
            max_images=args.max_images,
        )
        product_name = str(product["name"])
        product_price = str(product["price"])
        product_desc = str(product["desc"])
        images = [Path(p) for p in product["images"]]
        logger.info("Sản phẩm: %s | Giá: %s | Đã tải: %d ảnh", product_name, product_price, len(images))
    else:
        images = collect_images(args.images)
        logger.info("Đã sẵn sàng FFmpeg và tìm thấy %d ảnh trong '%s'.", len(images), args.images)

    output_dir: Path = args.output_dir
    output_dir.mkdir(parents=True, exist_ok=True)
    script_file = output_dir / "script.txt"
    voice_file = output_dir / "voice.mp3"
    srt_file = output_dir / "sub.srt"
    final_video = output_dir / "final_video.mp4"

    # Bước 1: Tạo kịch bản bằng Gemini API
    logger.info("=== BƯỚC 1/3: TẠO KỊCH BẢN VOICEOVER ===")
    if args.script_text:
        script_text = args.script_text.strip()
        logger.info("Sử dụng kịch bản truyền qua --script-text (%d chữ).", len(script_text.split()))
    else:
        script_text = generate_script(
            product_name=product_name,
            price=product_price,
            description=product_desc,
        )
    script_file.write_text(script_text, encoding="utf-8")
    logger.info("Đã lưu kịch bản tại: %s", script_file)
    logger.info('Nội dung lời thoại:\n"%s"', script_text)

    # Bước 2: Chuyển kịch bản thành giọng đọc MP3 + phụ đề SRT
    logger.info("=== BƯỚC 2/3: TẠO GIỌNG ĐỌC & PHỤ ĐỀ (EDGE-TTS) ===")
    generate_tts(
        text=script_text,
        audio_path=voice_file,
        srt_path=srt_file,
        voice=args.voice,
        rate=args.rate,
    )

    # Bước 3: Dựng video MP4 1080x1920 bằng FFmpeg
    logger.info("=== BƯỚC 3/3: DỰNG VIDEO MP4 9:16 (FFMPEG) ===")
    result_path = build_video(
        image_source=images,
        audio_path=voice_file,
        srt_path=srt_file,
        output_path=final_video,
        fit_mode=args.fit_mode,
    )

    elapsed = time.perf_counter() - started_at
    logger.info("=== HOÀN TẤT TOÀN BỘ PIPELINE TRONG %.1f GIÂY ===", elapsed)
    logger.info("Video thành phẩm: %s", result_path)
    return result_path


def main() -> int:
    load_env_file()
    setup_logging()
    args = parse_args()

    try:
        run_pipeline(args)
        return 0
    except KeyboardInterrupt:
        logging.getLogger(__name__).warning("Đã hủy bởi người dùng.")
        return 130
    except Exception as exc:
        logging.getLogger(__name__).error("PIPELINE DỪNG LẠI DO LỖI: %s", exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())
