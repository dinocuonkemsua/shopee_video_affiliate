"""Web App mobile-first (stdlib Python): dán 1 link Shopee tự động xuất video 9:16."""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import sys
import threading
import time
import urllib.parse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Dict, List, Tuple

from src.script_gen import generate_script, load_env_file
from src.shopee_scraper import fetch_shopee_product
from src.tts_gen import generate_tts
from src.video_builder import (
    SUPPORTED_IMAGE_EXTS,
    build_video,
    check_ffmpeg_installed,
    collect_images,
    get_audio_duration,
)

BASE_DIR = Path(__file__).resolve().parent
INPUT_IMAGES_DIR = BASE_DIR / "input_images"
OUTPUT_DIR = BASE_DIR / "output"
PRODUCT_META_PATH = OUTPUT_DIR / "product.json"
SCRIPT_PATH = OUTPUT_DIR / "script.txt"
VOICE_PATH = OUTPUT_DIR / "voice.mp3"
SRT_PATH = OUTPUT_DIR / "sub.srt"
VIDEO_PATH = OUTPUT_DIR / "final_video.mp4"

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8000
MAX_UPLOAD_BYTES = 100 * 1024 * 1024  # 100 MB (dư cho ~10+ ảnh độ phân giải cao)
MAX_SHOPEE_IMAGES = 10

ALLOWED_VOICES = {
    "vi-VN-HoaiMyNeural",
    "vi-VN-NamMinhNeural",
}
ALLOWED_RATES = {"+0%", "+10%", "-10%"}
ALLOWED_FIT_MODES = {"blur", "crop"}

# Khóa tránh bấm đúp nút khi FFmpeg đang render
PIPELINE_LOCK = threading.Lock()

logger = logging.getLogger(__name__)


def _sanitize_stem(filename: str) -> str:
    """Chuẩn hóa tên file ảnh an toàn (tránh path traversal và ký tự lạ)."""
    stem = Path(filename).stem
    cleaned = re.sub(r"[^a-zA-Z0-9_-]+", "_", stem).strip("_")
    return (cleaned[:40] or "img").lower()


def _parse_content_disposition(header_value: str) -> Tuple[str, str]:
    """Đọc name và filename từ header Content-Disposition."""
    name = ""
    filename = ""
    for part in header_value.split(";"):
        part = part.strip()
        if "=" not in part:
            continue
        key, val = part.split("=", 1)
        key = key.strip().lower()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] == '"':
            val = val[1:-1]

        if key == "name":
            name = val
        elif key == "filename" and not filename:
            filename = val
        elif key == "filename*":
            if "''" in val:
                _, encoded = val.split("''", 1)
                filename = urllib.parse.unquote(encoded)
            else:
                filename = urllib.parse.unquote(val)
    return name, filename


def parse_multipart_form(
    content_type: str,
    body: bytes,
) -> Tuple[Dict[str, str], List[Tuple[str, str, bytes]]]:
    """Parse multipart/form-data thuần Python (không dùng module cgi đã bỏ ở Python 3.14)."""
    boundary = ""
    for part in content_type.split(";"):
        part = part.strip()
        if part.lower().startswith("boundary="):
            boundary = part.split("=", 1)[1].strip().strip('"')
            break

    if not boundary:
        raise ValueError("Thiếu boundary trong header Content-Type.")

    delimiter = b"--" + boundary.encode("latin-1")
    chunks = body.split(delimiter)

    fields: Dict[str, str] = {}
    files: List[Tuple[str, str, bytes]] = []

    for chunk in chunks[1:]:
        if not chunk or chunk.startswith(b"--"):
            break
        if chunk.startswith(b"\r\n"):
            chunk = chunk[2:]
        if chunk.endswith(b"\r\n"):
            chunk = chunk[:-2]

        header_end = chunk.find(b"\r\n\r\n")
        if header_end == -1:
            continue

        raw_headers = chunk[:header_end].decode("utf-8", errors="replace")
        payload = chunk[header_end + 4:]

        disposition = ""
        for line in raw_headers.split("\r\n"):
            if line.lower().startswith("content-disposition:"):
                disposition = line.split(":", 1)[1].strip()
                break

        if not disposition:
            continue

        field_name, filename = _parse_content_disposition(disposition)
        if not field_name:
            continue

        if filename:
            if payload:
                files.append((field_name, Path(filename).name, payload))
        else:
            fields[field_name] = payload.decode("utf-8", errors="replace")

    return fields, files


def _list_existing_images() -> List[Path]:
    if not INPUT_IMAGES_DIR.exists():
        return []
    try:
        return collect_images(INPUT_IMAGES_DIR)
    except (FileNotFoundError, ValueError):
        return []


def _save_uploaded_images(uploaded_files: List[Tuple[str, str, bytes]]) -> List[Path]:
    """Xóa ảnh cũ và lưu lô ảnh mới vào input_images/ theo đúng thứ tự chọn."""
    valid_items: List[Tuple[str, bytes]] = []
    for field_name, filename, data in uploaded_files:
        if field_name != "images" or not data:
            continue
        ext = Path(filename).suffix.lower()
        if ext not in SUPPORTED_IMAGE_EXTS:
            allowed = ", ".join(sorted(SUPPORTED_IMAGE_EXTS))
            raise ValueError(
                f"File '{filename}' không đúng định dạng ảnh hỗ trợ ({allowed})."
            )
        valid_items.append((filename, data))

    if not valid_items:
        return []

    INPUT_IMAGES_DIR.mkdir(parents=True, exist_ok=True)
    for old in INPUT_IMAGES_DIR.iterdir():
        if old.is_file() and old.suffix.lower() in SUPPORTED_IMAGE_EXTS:
            old.unlink(missing_ok=True)

    saved_paths: List[Path] = []
    for idx, (filename, data) in enumerate(valid_items, start=1):
        ext = Path(filename).suffix.lower()
        safe_stem = _sanitize_stem(filename)
        target = INPUT_IMAGES_DIR / f"{idx:02d}_{safe_stem}{ext}"
        target.write_bytes(data)
        saved_paths.append(target.resolve())

    logger.info("Đã lưu %d ảnh mới vào %s.", len(saved_paths), INPUT_IMAGES_DIR)
    return saved_paths


def _validate_render_options(voice: str, rate: str, fit_mode: str) -> Tuple[str, str, str]:
    v = (voice or "vi-VN-HoaiMyNeural").strip()
    r = (rate or "+0%").strip()
    f = (fit_mode or "blur").strip()
    if v not in ALLOWED_VOICES:
        raise ValueError(f"Giọng đọc không hợp lệ: {v}")
    if r not in ALLOWED_RATES:
        raise ValueError(f"Tốc độ đọc không hợp lệ: {r}")
    if f not in ALLOWED_FIT_MODES:
        raise ValueError(f"Kiểu khung hình không hợp lệ: {f}")
    return v, r, f


def _run_video_pipeline(
    *,
    name: str,
    price: str,
    desc: str,
    images: List[Path],
    voice: str,
    rate: str,
    fit_mode: str,
    custom_script: str = "",
    started_at: float,
) -> Dict[str, object]:
    """Chạy chung pipeline: Gemini (hoặc script sẵn) -> edge-tts -> FFmpeg."""
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    if custom_script:
        script_text = custom_script.strip()
        logger.info("Dùng kịch bản tự nhập (%d chữ).", len(script_text.split()))
    else:
        script_text = generate_script(product_name=name, price=price, description=desc)

    SCRIPT_PATH.write_text(script_text, encoding="utf-8")

    product_meta = {
        "name": name,
        "price": price,
        "desc": desc,
        "image_count": len(images),
    }
    PRODUCT_META_PATH.write_text(
        json.dumps(product_meta, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    generate_tts(
        text=script_text,
        audio_path=VOICE_PATH,
        srt_path=SRT_PATH,
        voice=voice,
        rate=rate,
    )

    build_video(
        image_source=images,
        audio_path=VOICE_PATH,
        srt_path=SRT_PATH,
        output_path=VIDEO_PATH,
        fit_mode=fit_mode,
    )

    duration_sec = round(get_audio_duration(VOICE_PATH), 1)
    elapsed_sec = round(time.perf_counter() - started_at, 1)
    ts = int(time.time())

    return {
        "ok": True,
        "product": product_meta,
        "script": script_text,
        "word_count": len(script_text.split()),
        "image_count": len(images),
        "duration_sec": duration_sec,
        "elapsed_sec": elapsed_sec,
        "video_url": f"/video?t={ts}",
        "download_url": f"/video?download=1&t={ts}",
    }


def _has_valid_gemini_key() -> bool:
    load_env_file()
    key = (os.getenv("GEMINI_API_KEY") or "").strip()
    return bool(key and key != "your_gemini_api_key_here")


def _has_shopee_cookie() -> bool:
    load_env_file()
    return bool((os.getenv("SHOPEE_COOKIE") or "").strip())


HTML_PAGE = r"""<!DOCTYPE html>
<html lang="vi">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0" />
  <title>Shopee Video Studio</title>
  <style>
    :root {
      --bg: #0b0d12;
      --surface: #141821;
      --surface-2: #1c2230;
      --border: #2a3242;
      --text: #f3f5f9;
      --muted: #98a2b3;
      --accent: #ff5722;
      --accent-soft: rgba(255, 87, 34, 0.14);
      --ok: #22c55e;
      --ok-soft: rgba(34, 197, 94, 0.14);
      --err: #ef4444;
      --err-soft: rgba(239, 68, 68, 0.14);
      --radius: 14px;
    }

    * { box-sizing: border-box; -webkit-tap-highlight-color: transparent; }

    html, body {
      margin: 0;
      padding: 0;
      background: var(--bg);
      color: var(--text);
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Noto Sans", sans-serif;
      font-size: 15px;
      line-height: 1.45;
    }

    .container {
      width: 100%;
      max-width: 620px;
      margin: 0 auto;
      padding: 16px 14px 44px;
    }

    header {
      display: flex;
      align-items: center;
      gap: 11px;
      margin-bottom: 12px;
    }

    .logo {
      width: 42px;
      height: 42px;
      border-radius: 12px;
      background: linear-gradient(135deg, #ff5722, #ff8a50);
      display: grid;
      place-items: center;
      font-weight: 800;
      font-size: 20px;
      color: #fff;
      flex-shrink: 0;
      box-shadow: 0 6px 18px rgba(255, 87, 34, 0.3);
    }

    h1 { font-size: 19px; margin: 0; font-weight: 800; }
    .subtitle { font-size: 12.5px; color: var(--muted); }

    .status-pills {
      display: flex;
      flex-wrap: wrap;
      gap: 6px;
      margin-bottom: 14px;
    }

    .pill {
      font-size: 11.5px;
      padding: 4px 10px;
      border-radius: 999px;
      background: var(--surface);
      border: 1px solid var(--border);
      color: var(--muted);
      display: inline-flex;
      align-items: center;
      gap: 5px;
    }
    .pill.ok { color: #86efac; border-color: rgba(34, 197, 94, 0.35); background: var(--ok-soft); }
    .pill.warn { color: #fca5a5; border-color: rgba(239, 68, 68, 0.35); background: var(--err-soft); }

    .card {
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: var(--radius);
      padding: 15px;
      margin-bottom: 14px;
    }

    .card-hero {
      border-color: rgba(255, 87, 34, 0.45);
      box-shadow: 0 10px 30px rgba(0, 0, 0, 0.25);
    }

    .card-title {
      font-size: 14.5px;
      font-weight: 700;
      margin: 0 0 10px;
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
    }

    .badge {
      font-size: 11px;
      font-weight: 600;
      padding: 2px 8px;
      border-radius: 999px;
      background: var(--surface-2);
      color: var(--muted);
      border: 1px solid var(--border);
    }

    label {
      display: block;
      font-size: 13px;
      font-weight: 600;
      color: #d0d5dd;
      margin-bottom: 6px;
    }

    .field { margin-bottom: 12px; }
    .field:last-child { margin-bottom: 0; }

    input[type="url"], input[type="text"], textarea {
      width: 100%;
      background: var(--surface-2);
      border: 1px solid var(--border);
      border-radius: 11px;
      color: var(--text);
      padding: 13px 12px;
      font-size: 15px;
      font-family: inherit;
      outline: none;
      transition: border-color 0.15s ease, box-shadow 0.15s ease;
    }

    input[type="url"]:focus, input[type="text"]:focus, textarea:focus {
      border-color: var(--accent);
      box-shadow: 0 0 0 3px var(--accent-soft);
    }

    textarea { min-height: 76px; resize: vertical; }

    .hint { font-size: 12px; color: var(--muted); margin-top: 6px; }

    /* Nhóm nút chọn nhanh giọng đọc, tốc độ, khung hình */
    .opt-group { margin-top: 12px; }
    .opt-label { font-size: 12px; color: var(--muted); font-weight: 600; margin-bottom: 6px; display: block; }
    .seg-row { display: grid; gap: 7px; grid-template-columns: repeat(2, 1fr); }
    .seg-row.cols-3 { grid-template-columns: repeat(3, 1fr); }

    .seg-btn {
      border: 1px solid var(--border);
      background: var(--surface-2);
      color: #d0d5dd;
      border-radius: 10px;
      padding: 9px 8px;
      font-size: 13px;
      font-weight: 600;
      cursor: pointer;
      transition: all 0.12s ease;
      text-align: center;
    }
    .seg-btn.active {
      border-color: var(--accent);
      background: var(--accent-soft);
      color: #ffab91;
    }

    .btn-primary {
      width: 100%;
      margin-top: 14px;
      border: none;
      border-radius: 12px;
      background: linear-gradient(135deg, #ff5722, #ff7043);
      color: #fff;
      font-size: 16px;
      font-weight: 700;
      padding: 15px 18px;
      cursor: pointer;
      display: inline-flex;
      align-items: center;
      justify-content: center;
      gap: 10px;
      box-shadow: 0 8px 22px rgba(255, 87, 34, 0.28);
    }
    .btn-primary:disabled { opacity: 0.65; cursor: not-allowed; }
    .btn-primary:active { transform: scale(0.99); }

    .btn-secondary {
      width: 100%;
      margin-top: 10px;
      border: 1px solid var(--border);
      border-radius: 11px;
      background: var(--surface-2);
      color: var(--text);
      font-size: 14.5px;
      font-weight: 700;
      padding: 13px 16px;
      cursor: pointer;
      display: inline-flex;
      align-items: center;
      justify-content: center;
      gap: 8px;
    }
    .btn-secondary:disabled { opacity: 0.6; cursor: not-allowed; }

    .spinner {
      width: 18px;
      height: 18px;
      border: 2.5px solid rgba(255, 255, 255, 0.35);
      border-top-color: #fff;
      border-radius: 50%;
      animation: spin 0.75s linear infinite;
      display: none;
    }
    .loading .spinner { display: inline-block; }
    @keyframes spin { to { transform: rotate(360deg); } }

    .alert {
      display: none;
      padding: 12px 13px;
      border-radius: 11px;
      font-size: 13.5px;
      margin-top: 12px;
      white-space: pre-wrap;
      word-break: break-word;
    }
    .alert.show { display: block; }
    .alert.error { background: var(--err-soft); border: 1px solid rgba(239, 68, 68, 0.4); color: #fecaca; }
    .alert.info { background: var(--accent-soft); border: 1px solid rgba(255, 87, 34, 0.35); color: #fed7aa; }

    /* Mục thu gọn nhập tay dự phòng */
    details.fallback {
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: var(--radius);
      margin-bottom: 14px;
      overflow: hidden;
    }
    details.fallback summary {
      padding: 14px 15px;
      cursor: pointer;
      font-size: 14px;
      font-weight: 700;
      color: #d0d5dd;
      list-style: none;
      display: flex;
      align-items: center;
      justify-content: space-between;
    }
    details.fallback summary::-webkit-details-marker { display: none; }
    details.fallback summary::after {
      content: "▾";
      font-size: 15px;
      color: var(--muted);
      transition: transform 0.15s ease;
    }
    details.fallback[open] summary::after { transform: rotate(180deg); }
    details.fallback .fallback-body {
      padding: 2px 15px 15px;
      border-top: 1px solid var(--border);
      padding-top: 14px;
    }

    .upload-row { display: flex; gap: 8px; flex-wrap: wrap; }
    .btn-pick {
      flex: 1;
      min-width: 170px;
      display: inline-flex;
      align-items: center;
      justify-content: center;
      background: var(--surface-2);
      border: 1.5px dashed #475467;
      color: var(--text);
      border-radius: 10px;
      padding: 12px;
      font-size: 13.5px;
      font-weight: 600;
      cursor: pointer;
    }
    .btn-clear {
      background: var(--surface-2);
      border: 1px solid var(--border);
      color: var(--muted);
      border-radius: 10px;
      padding: 10px 12px;
      font-size: 13px;
      font-weight: 600;
      cursor: pointer;
    }

    .thumbs {
      display: grid;
      grid-template-columns: repeat(auto-fill, minmax(72px, 1fr));
      gap: 7px;
      margin-top: 10px;
    }
    .thumb {
      position: relative;
      aspect-ratio: 1 / 1;
      border-radius: 8px;
      overflow: hidden;
      background: var(--surface-2);
      border: 1px solid var(--border);
    }
    .thumb img { width: 100%; height: 100%; object-fit: cover; display: block; }
    .thumb .order {
      position: absolute; top: 3px; left: 3px;
      min-width: 19px; height: 19px; padding: 0 4px;
      border-radius: 999px; background: rgba(255, 87, 34, 0.94);
      color: #fff; font-size: 10.5px; font-weight: 800;
      display: grid; place-items: center;
    }
    .thumb .rm {
      position: absolute; top: 3px; right: 3px;
      width: 21px; height: 21px; border: none; border-radius: 999px;
      background: rgba(11, 13, 18, 0.82); color: #fff;
      font-size: 13px; cursor: pointer; display: grid; place-items: center;
    }

    .result-card { display: none; }
    .result-card.show { display: block; }

    .product-info {
      background: var(--surface-2);
      border: 1px solid var(--border);
      border-radius: 11px;
      padding: 11px 12px;
      margin-bottom: 12px;
    }
    .product-name { font-size: 14.5px; font-weight: 700; margin: 0 0 4px; }
    .product-price { font-size: 15px; font-weight: 800; color: #ff8a65; margin: 0; }

    .meta-row {
      display: flex;
      flex-wrap: wrap;
      gap: 7px;
      margin: 10px 0 12px;
    }

    .script-box {
      background: var(--surface-2);
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 11px 12px;
      font-size: 13.5px;
      color: #e4e7ec;
      margin-bottom: 13px;
      white-space: pre-wrap;
    }
    .script-label { font-size: 11.5px; color: var(--muted); font-weight: 700; margin-bottom: 4px; text-transform: uppercase; letter-spacing: 0.04em; }

    .video-wrap {
      width: 100%;
      max-width: 310px;
      margin: 0 auto 14px;
      aspect-ratio: 9 / 16;
      background: #000;
      border-radius: 14px;
      overflow: hidden;
      border: 1px solid var(--border);
    }
    video { width: 100%; height: 100%; display: block; object-fit: contain; background: #000; }

    .btn-download {
      width: 100%;
      display: inline-flex;
      align-items: center;
      justify-content: center;
      text-decoration: none;
      background: #16a34a;
      color: #fff;
      font-weight: 700;
      font-size: 15.5px;
      padding: 14px;
      border-radius: 12px;
    }

    .hidden-input { display: none; }
  </style>
</head>
<body>
  <div class="container">
    <header>
      <div class="logo">S</div>
      <div>
        <h1>Shopee Video Studio</h1>
        <div class="subtitle">Dán 1 link Shopee → Tự xuất video dọc 9:16 (~15 giây)</div>
      </div>
    </header>

    <div class="status-pills">
      <span class="pill" id="pillFfmpeg">FFmpeg...</span>
      <span class="pill" id="pillGemini">Gemini Key...</span>
      <span class="pill" id="pillCookie">Cookie Shopee...</span>
      <span class="pill" id="pillImages">Ảnh sẵn có...</span>
    </div>

    <!-- LUỒNG CHÍNH: Dán link Shopee -->
    <form class="card card-hero" id="urlForm">
      <div class="card-title">
        <span>Dán link Shopee sản phẩm</span>
        <span class="badge">~10 ảnh • 15s</span>
      </div>

      <input
        type="url"
        id="shopeeUrl"
        placeholder="https://s.shopee.vn/... hoặc https://shopee.vn/..."
        autocomplete="off"
        inputmode="url"
      />
      <div class="hint">
        Hỗ trợ link đầy đủ lẫn link rút gọn (<code>s.shopee.vn</code>, <code>shp.ee</code>, <code>vn.shp.ee</code>).
      </div>

      <div class="opt-group">
        <span class="opt-label">Giọng đọc tiếng Việt</span>
        <div class="seg-row" data-opt="voice">
          <button type="button" class="seg-btn active" data-val="vi-VN-HoaiMyNeural">Hoài My (Nữ)</button>
          <button type="button" class="seg-btn" data-val="vi-VN-NamMinhNeural">Nam Minh (Nam)</button>
        </div>
      </div>

      <div class="opt-group">
        <span class="opt-label">Tốc độ đọc</span>
        <div class="seg-row cols-3" data-opt="rate">
          <button type="button" class="seg-btn" data-val="-10%">-10%</button>
          <button type="button" class="seg-btn active" data-val="+0%">+0%</button>
          <button type="button" class="seg-btn" data-val="+10%">+10%</button>
        </div>
      </div>

      <div class="opt-group">
        <span class="opt-label">Kiểu khung hình 9:16</span>
        <div class="seg-row" data-opt="fit_mode">
          <button type="button" class="seg-btn active" data-val="blur">blur (Nền mờ)</button>
          <button type="button" class="seg-btn" data-val="crop">crop (Full khung)</button>
        </div>
      </div>

      <button type="submit" class="btn-primary" id="btnUrlSubmit">
        <span class="spinner" aria-hidden="true"></span>
        <span id="btnUrlText">Tự lấy thông tin &amp; Tạo Video</span>
      </button>

      <div class="alert info" id="progressBox"></div>
      <div class="alert error" id="errorBox"></div>
    </form>

    <!-- DỰ PHÒNG: Thu gọn khi link bị chặn -->
    <details class="fallback" id="manualFallback">
      <summary>Nhập tay dự phòng nếu link bị chặn</summary>
      <form class="fallback-body" id="manualForm">
        <div class="field">
          <label for="manualName">Tên sản phẩm</label>
          <input type="text" id="manualName" placeholder="VD: Bình giữ nhiệt inox 304 pastel 700ml" />
        </div>

        <div class="field">
          <label for="manualPrice">Giá bán</label>
          <input type="text" id="manualPrice" placeholder="VD: 159.000đ" />
        </div>

        <div class="field">
          <label for="manualDesc">Mô tả ngắn</label>
          <textarea id="manualDesc" placeholder="VD: Giữ lạnh 12 giờ, giữ nóng 6 giờ, kèm ống hút chống tràn..."></textarea>
        </div>

        <div class="field">
          <label for="manualScript">Kịch bản tự nhập <span class="badge">Tùy chọn</span></label>
          <textarea id="manualScript" placeholder="Để trống nếu muốn Gemini tự viết từ thông tin trên."></textarea>
        </div>

        <div class="field">
          <label>Ảnh sản phẩm từ máy <span class="badge" id="manualImgBadge">Dùng ảnh sẵn có</span></label>
          <input class="hidden-input" type="file" id="manualImages" accept="image/*" multiple />
          <div class="upload-row">
            <label class="btn-pick" for="manualImages">+ Chọn ảnh (~10 ảnh)</label>
            <button type="button" class="btn-clear" id="btnClearImages" style="display:none;">Xóa</button>
          </div>
          <div class="thumbs" id="thumbGrid"></div>
        </div>

        <button type="submit" class="btn-secondary" id="btnManualSubmit">
          <span class="spinner" aria-hidden="true"></span>
          <span id="btnManualText">Tạo Video từ dữ liệu nhập tay</span>
        </button>
      </form>
    </details>

    <!-- KẾT QUẢ -->
    <div class="card result-card" id="resultCard">
      <div class="card-title">
        <span>Kết quả video 9:16</span>
        <span class="badge" id="resultBadge">Sẵn sàng</span>
      </div>

      <div class="product-info" id="resultProductBox" style="display:none;">
        <p class="product-name" id="resultName"></p>
        <p class="product-price" id="resultPrice"></p>
      </div>

      <div class="meta-row" id="resultStats"></div>

      <div class="script-box" id="resultScriptBox" style="display:none;">
        <div class="script-label">Kịch bản AI / Voiceover</div>
        <div id="resultScript"></div>
      </div>

      <div class="video-wrap">
        <video id="previewVideo" controls playsinline preload="metadata"></video>
      </div>

      <a class="btn-download" id="btnDownload" href="/video?download=1" download="shopee_video.mp4">
        Tải Video MP4 về máy
      </a>
    </div>
  </div>

  <script>
    (function () {
      const options = {
        voice: "vi-VN-HoaiMyNeural",
        rate: "+0%",
        fit_mode: "blur",
      };

      const urlForm = document.getElementById("urlForm");
      const shopeeUrl = document.getElementById("shopeeUrl");
      const btnUrlSubmit = document.getElementById("btnUrlSubmit");
      const btnUrlText = document.getElementById("btnUrlText");

      const manualFallback = document.getElementById("manualFallback");
      const manualForm = document.getElementById("manualForm");
      const manualImages = document.getElementById("manualImages");
      const manualImgBadge = document.getElementById("manualImgBadge");
      const btnClearImages = document.getElementById("btnClearImages");
      const thumbGrid = document.getElementById("thumbGrid");
      const btnManualSubmit = document.getElementById("btnManualSubmit");
      const btnManualText = document.getElementById("btnManualText");

      const progressBox = document.getElementById("progressBox");
      const errorBox = document.getElementById("errorBox");

      const resultCard = document.getElementById("resultCard");
      const resultBadge = document.getElementById("resultBadge");
      const resultProductBox = document.getElementById("resultProductBox");
      const resultName = document.getElementById("resultName");
      const resultPrice = document.getElementById("resultPrice");
      const resultStats = document.getElementById("resultStats");
      const resultScriptBox = document.getElementById("resultScriptBox");
      const resultScript = document.getElementById("resultScript");
      const previewVideo = document.getElementById("previewVideo");
      const btnDownload = document.getElementById("btnDownload");

      const pillFfmpeg = document.getElementById("pillFfmpeg");
      const pillGemini = document.getElementById("pillGemini");
      const pillCookie = document.getElementById("pillCookie");
      const pillImages = document.getElementById("pillImages");

      let selectedFiles = [];
      let objectUrls = [];
      let timerId = null;

      // Xử lý các nhóm nút chọn nhanh
      document.querySelectorAll(".seg-row").forEach((row) => {
        const optKey = row.getAttribute("data-opt");
        row.querySelectorAll(".seg-btn").forEach((btn) => {
          btn.addEventListener("click", () => {
            row.querySelectorAll(".seg-btn").forEach((b) => b.classList.remove("active"));
            btn.classList.add("active");
            options[optKey] = btn.getAttribute("data-val");
          });
        });
      });

      function setPill(el, text, cls) {
        el.textContent = text;
        el.className = "pill" + (cls ? " " + cls : "");
      }

      function clearAlerts() {
        errorBox.classList.remove("show");
        errorBox.textContent = "";
        progressBox.classList.remove("show");
        progressBox.textContent = "";
      }

      function showError(msg, openFallback) {
        errorBox.textContent = msg;
        errorBox.classList.add("show");
        if (openFallback) {
          manualFallback.open = true;
        }
      }

      function setBusy(busy, labelPrefix) {
        btnUrlSubmit.disabled = busy;
        btnManualSubmit.disabled = busy;
        btnUrlSubmit.classList.toggle("loading", busy && labelPrefix === "url");
        btnManualSubmit.classList.toggle("loading", busy && labelPrefix === "manual");

        if (busy) {
          let sec = 0;
          const activeText = labelPrefix === "url" ? btnUrlText : btnManualText;
          progressBox.textContent =
            labelPrefix === "url"
              ? "Đang lấy thông tin & ảnh từ Shopee, viết kịch bản, tạo giọng đọc và dựng video 9:16..."
              : "Đang viết kịch bản, tạo giọng đọc và dựng video 9:16 bằng FFmpeg...";
          progressBox.classList.add("show");
          activeText.textContent = "Đang xử lý... 0s";
          timerId = setInterval(() => {
            sec += 1;
            activeText.textContent = "Đang xử lý... " + sec + "s";
          }, 1000);
        } else {
          if (timerId) {
            clearInterval(timerId);
            timerId = null;
          }
          btnUrlText.textContent = "Tự lấy thông tin & Tạo Video";
          btnManualText.textContent = "Tạo Video từ dữ liệu nhập tay";
          progressBox.classList.remove("show");
        }
      }

      function renderResult(data, badgeLabel) {
        if (data.product && data.product.name) {
          resultName.textContent = data.product.name;
          resultPrice.textContent = data.product.price || "";
          resultProductBox.style.display = "block";
        } else {
          resultProductBox.style.display = "none";
        }

        resultStats.textContent = "";
        const badges = [];
        if (data.image_count != null) badges.push(data.image_count + " ảnh");
        if (data.duration_sec != null) badges.push(data.duration_sec + "s");
        if (data.word_count != null) badges.push(data.word_count + " chữ");
        badges.forEach((txt) => {
          const span = document.createElement("span");
          span.className = "pill ok";
          span.textContent = txt;
          resultStats.appendChild(span);
        });

        if (data.script) {
          resultScript.textContent = data.script;
          resultScriptBox.style.display = "block";
        } else {
          resultScriptBox.style.display = "none";
        }

        if (data.video_url) {
          previewVideo.src = data.video_url;
          previewVideo.load();
        }
        if (data.download_url) {
          btnDownload.href = data.download_url;
        }
        if (data.image_count != null) {
          setPill(pillImages, "Ảnh: " + data.image_count, "ok");
        }

        resultBadge.textContent = badgeLabel;
        resultCard.classList.add("show");
        resultCard.scrollIntoView({ behavior: "smooth", block: "start" });
      }

      function renderThumbs() {
        objectUrls.forEach((u) => URL.revokeObjectURL(u));
        objectUrls = [];
        thumbGrid.textContent = "";

        const count = selectedFiles.length;
        manualImgBadge.textContent = count > 0 ? count + " ảnh đã chọn" : "Dùng ảnh sẵn có";
        btnClearImages.style.display = count > 0 ? "inline-flex" : "none";

        selectedFiles.forEach((file, idx) => {
          const card = document.createElement("div");
          card.className = "thumb";

          const img = document.createElement("img");
          const url = URL.createObjectURL(file);
          objectUrls.push(url);
          img.src = url;
          img.alt = file.name;

          const order = document.createElement("div");
          order.className = "order";
          order.textContent = String(idx + 1);

          const rm = document.createElement("button");
          rm.type = "button";
          rm.className = "rm";
          rm.textContent = "×";
          rm.addEventListener("click", () => {
            selectedFiles.splice(idx, 1);
            renderThumbs();
          });

          card.appendChild(img);
          card.appendChild(order);
          card.appendChild(rm);
          thumbGrid.appendChild(card);
        });
      }

      manualImages.addEventListener("change", () => {
        const picked = Array.from(manualImages.files || []);
        if (picked.length > 0) {
          selectedFiles = selectedFiles.concat(picked);
          renderThumbs();
        }
        manualImages.value = "";
      });

      btnClearImages.addEventListener("click", () => {
        selectedFiles = [];
        renderThumbs();
      });

      async function loadStatus() {
        try {
          const resp = await fetch("/api/status");
          const data = await resp.json();

          setPill(pillFfmpeg, data.ffmpeg_ok ? "FFmpeg: OK" : "Thiếu FFmpeg", data.ffmpeg_ok ? "ok" : "warn");
          setPill(pillGemini, data.has_gemini_key ? "Gemini: OK" : "Chưa có Key", data.has_gemini_key ? "ok" : "warn");
          setPill(pillCookie, data.has_shopee_cookie ? "Cookie: Đã nạp" : "Cookie: Không có", data.has_shopee_cookie ? "ok" : "");
          setPill(pillImages, data.image_count > 0 ? "Ảnh: " + data.image_count : "Chưa có ảnh", data.image_count > 0 ? "ok" : "");

          if (data.has_video) {
            const ts = Date.now();
            renderResult(
              {
                product: data.last_product || null,
                script: data.last_script || "",
                image_count: data.image_count,
                video_url: "/video?t=" + ts,
                download_url: "/video?download=1&t=" + ts,
              },
              "Bản gần nhất"
            );
          }
        } catch (_err) {
          setPill(pillFfmpeg, "Mất kết nối server", "warn");
        }
      }

      // Luồng chính: Dán link Shopee -> gọi /api/generate-from-url
      urlForm.addEventListener("submit", async (e) => {
        e.preventDefault();
        clearAlerts();

        const url = shopeeUrl.value.trim();
        if (!url) {
          showError("Vui lòng dán link sản phẩm Shopee trước khi bấm tạo video.", false);
          shopeeUrl.focus();
          return;
        }

        setBusy(true, "url");
        try {
          const resp = await fetch("/api/generate-from-url", {
            method: "POST",
            headers: { "Content-Type": "application/json; charset=utf-8" },
            body: JSON.stringify({
              url: url,
              voice: options.voice,
              rate: options.rate,
              fit_mode: options.fit_mode,
            }),
          });
          const data = await resp.json();
          if (!resp.ok || !data.ok) {
            throw new Error(data.error || "Không thể tạo video từ link này.");
          }
          renderResult(data, "Hoàn tất (" + data.elapsed_sec + "s)");
        } catch (err) {
          const msg = err.message || String(err);
          const blocked = /403|captcha|chặn|cookie|nhập tay/i.test(msg);
          showError(msg, blocked);
        } finally {
          setBusy(false, "url");
        }
      });

      // Luồng dự phòng: Nhập tay -> gọi /api/generate
      manualForm.addEventListener("submit", async (e) => {
        e.preventDefault();
        clearAlerts();

        const name = document.getElementById("manualName").value.trim();
        const price = document.getElementById("manualPrice").value.trim();
        const desc = document.getElementById("manualDesc").value.trim();
        const customScript = document.getElementById("manualScript").value.trim();

        if (!customScript && (!name || !price || !desc)) {
          showError("Hãy nhập Tên sản phẩm, Giá bán và Mô tả ngắn (hoặc điền sẵn Kịch bản).", false);
          return;
        }

        const fd = new FormData();
        fd.append("name", name || "Sản phẩm Shopee");
        fd.append("price", price || "Xem giá trong giỏ hàng");
        fd.append("desc", desc || name);
        fd.append("custom_script", customScript);
        fd.append("voice", options.voice);
        fd.append("rate", options.rate);
        fd.append("fit_mode", options.fit_mode);
        selectedFiles.forEach((f) => fd.append("images", f, f.name));

        setBusy(true, "manual");
        try {
          const resp = await fetch("/api/generate", { method: "POST", body: fd });
          const data = await resp.json();
          if (!resp.ok || !data.ok) {
            throw new Error(data.error || "Có lỗi khi tạo video từ dữ liệu nhập tay.");
          }
          renderResult(data, "Hoàn tất (" + data.elapsed_sec + "s)");
        } catch (err) {
          showError(err.message || String(err), false);
        } finally {
          setBusy(false, "manual");
        }
      });

      renderThumbs();
      loadStatus();
    })();
  </script>
</body>
</html>
"""


class ShopeeVideoHandler(BaseHTTPRequestHandler):
    """HTTP Request Handler nhẹ hỗ trợ URL-first, upload multipart và stream video Range."""

    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: object) -> None:
        logger.info("%s - %s", self.address_string(), format % args)

    def _send_bytes(
        self,
        status: int,
        content_type: str,
        data: bytes,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _send_json(self, status: int, payload: dict) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send_bytes(status, "application/json; charset=utf-8", raw)

    def _read_body(self) -> bytes:
        try:
            content_length = int(self.headers.get("Content-Length", "0"))
        except ValueError as exc:
            raise ValueError("Header Content-Length không hợp lệ.") from exc
        if content_length <= 0:
            raise ValueError("Dữ liệu gửi lên bị rỗng.")
        if content_length > MAX_UPLOAD_BYTES:
            raise ValueError("Tổng dung lượng tải lên vượt quá giới hạn 100 MB.")
        return self.rfile.read(content_length)

    def _handle_video(self, query: str, send_body: bool = True) -> None:
        if not VIDEO_PATH.exists() or VIDEO_PATH.stat().st_size == 0:
            self._send_json(
                HTTPStatus.NOT_FOUND,
                {"ok": False, "error": "Chưa có video nào được tạo."},
            )
            return

        params = urllib.parse.parse_qs(query)
        is_download = params.get("download", ["0"])[0] == "1"
        file_size = VIDEO_PATH.stat().st_size

        start = 0
        end = file_size - 1
        status = HTTPStatus.OK
        range_header = self.headers.get("Range")

        if range_header and not is_download:
            match = re.match(r"bytes=(\d*)-(\d*)", range_header.strip())
            if match:
                start_s, end_s = match.groups()
                if start_s:
                    start = int(start_s)
                if end_s:
                    end = min(int(end_s), file_size - 1)
                if start > end or start >= file_size:
                    self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                    self.send_header("Content-Range", f"bytes */{file_size}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                status = HTTPStatus.PARTIAL_CONTENT

        content_length = end - start + 1
        self.send_response(status)
        self.send_header("Content-Type", "video/mp4")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(content_length))
        self.send_header("Cache-Control", "no-store")
        if status == HTTPStatus.PARTIAL_CONTENT:
            self.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
        if is_download:
            fname = f"shopee_video_{int(time.time())}.mp4"
            self.send_header("Content-Disposition", f'attachment; filename="{fname}"')
        self.end_headers()

        if not send_body:
            return

        with VIDEO_PATH.open("rb") as video_file:
            video_file.seek(start)
            remaining = content_length
            while remaining > 0:
                chunk = video_file.read(min(64 * 1024, remaining))
                if not chunk:
                    break
                try:
                    self.wfile.write(chunk)
                except (BrokenPipeError, ConnectionResetError):
                    break
                remaining -= len(chunk)

    def do_HEAD(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/video":
            self._handle_video(parsed.query, send_body=False)
            return
        self.send_response(HTTPStatus.NOT_FOUND)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        route = parsed.path

        if route == "/":
            self._send_bytes(HTTPStatus.OK, "text/html; charset=utf-8", HTML_PAGE.encode("utf-8"))
            return

        if route == "/favicon.ico":
            self.send_response(HTTPStatus.NO_CONTENT)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        if route == "/api/status":
            images = _list_existing_images()
            last_script = ""
            if SCRIPT_PATH.exists():
                last_script = SCRIPT_PATH.read_text(encoding="utf-8", errors="replace").strip()

            last_product = None
            if PRODUCT_META_PATH.exists():
                try:
                    last_product = json.loads(PRODUCT_META_PATH.read_text(encoding="utf-8"))
                except Exception:
                    last_product = None

            self._send_json(
                HTTPStatus.OK,
                {
                    "image_count": len(images),
                    "has_video": VIDEO_PATH.exists() and VIDEO_PATH.stat().st_size > 0,
                    "last_product": last_product,
                    "last_script": last_script,
                    "ffmpeg_ok": bool(shutil.which("ffmpeg") and shutil.which("ffprobe")),
                    "has_gemini_key": _has_valid_gemini_key(),
                    "has_shopee_cookie": _has_shopee_cookie(),
                    "busy": PIPELINE_LOCK.locked(),
                },
            )
            return

        if route == "/video":
            self._handle_video(parsed.query, send_body=True)
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Không tìm thấy đường dẫn."})

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path not in ("/api/generate-from-url", "/api/generate"):
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Không tìm thấy API."})
            return

        if not PIPELINE_LOCK.acquire(blocking=False):
            self._send_json(
                HTTPStatus.CONFLICT,
                {"ok": False, "error": "Đang có một video khác đang render. Vui lòng chờ hoàn tất."},
            )
            return

        try:
            started_at = time.perf_counter()
            check_ffmpeg_installed()

            if parsed.path == "/api/generate-from-url":
                body = self._read_body()
                try:
                    payload = json.loads(body.decode("utf-8"))
                except json.JSONDecodeError as exc:
                    raise ValueError("Payload JSON không hợp lệ.") from exc

                url = str(payload.get("url", "")).strip()
                voice, rate, fit_mode = _validate_render_options(
                    str(payload.get("voice", "vi-VN-HoaiMyNeural")),
                    str(payload.get("rate", "+0%")),
                    str(payload.get("fit_mode", "blur")),
                )

                product = fetch_shopee_product(
                    url=url,
                    output_dir=INPUT_IMAGES_DIR,
                    max_images=MAX_SHOPEE_IMAGES,
                )
                images = [Path(p) for p in product["images"]]

                result = _run_video_pipeline(
                    name=str(product["name"]),
                    price=str(product["price"]),
                    desc=str(product["desc"]),
                    images=images,
                    voice=voice,
                    rate=rate,
                    fit_mode=fit_mode,
                    started_at=started_at,
                )
                self._send_json(HTTPStatus.OK, result)
                return

            # Luồng nhập tay dự phòng (/api/generate)
            content_type = self.headers.get("Content-Type", "")
            if "multipart/form-data" not in content_type.lower():
                raise ValueError("Yêu cầu phải có định dạng multipart/form-data.")

            body = self._read_body()
            fields, uploaded_files = parse_multipart_form(content_type, body)

            saved_images = _save_uploaded_images(uploaded_files)
            images = saved_images if saved_images else collect_images(INPUT_IMAGES_DIR)

            name = fields.get("name", "").strip()
            price = fields.get("price", "").strip()
            desc = fields.get("desc", "").strip()
            custom_script = fields.get("custom_script", "").strip()

            voice, rate, fit_mode = _validate_render_options(
                fields.get("voice", "vi-VN-HoaiMyNeural"),
                fields.get("rate", "+0%"),
                fields.get("fit_mode", "blur"),
            )

            result = _run_video_pipeline(
                name=name or "Sản phẩm Shopee",
                price=price or "Xem giá trong giỏ hàng",
                desc=desc or name,
                images=images,
                voice=voice,
                rate=rate,
                fit_mode=fit_mode,
                custom_script=custom_script,
                started_at=started_at,
            )
            self._send_json(HTTPStatus.OK, result)
        except (ValueError, FileNotFoundError) as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
        except Exception as exc:
            logger.exception("Lỗi xử lý tạo video")
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": str(exc)})
        finally:
            PIPELINE_LOCK.release()


def main() -> int:
    load_env_file()
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)-7s | %(message)s",
        datefmt="%H:%M:%S",
    )

    host = os.getenv("HOST", DEFAULT_HOST).strip() or DEFAULT_HOST
    try:
        port = int(os.getenv("PORT", str(DEFAULT_PORT)))
    except ValueError:
        port = DEFAULT_PORT

    server = ThreadingHTTPServer((host, port), ShopeeVideoHandler)
    logger.info("Shopee Video Studio đang chạy tại: http://%s:%d", host, port)
    logger.info("Mở địa chỉ trên bằng trình duyệt Chrome/Android. Nhấn Ctrl+C để dừng.")

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        logger.info("Đang dừng server...")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
