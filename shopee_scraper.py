"""Module lấy thông tin sản phẩm & tải ảnh từ link Shopee (chỉ dùng thư viện chuẩn)."""

from __future__ import annotations

import html
import json
import logging
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from src.script_gen import load_env_file

logger = logging.getLogger(__name__)

CDN_BASE = "https://down-vn.img.susercontent.com/file/"
REQUEST_TIMEOUT = 15
MAX_REDIRECT_HOPS = 8
MAX_DESC_CHARS = 400
SUPPORTED_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}

_SHOPEE_ALLOWED_SUFFIXES = (
    "shopee.vn",
    "shp.ee",
    "shope.ee",
)

# Các mẫu regex trích xuất shop_id và item_id từ URL Shopee
_ID_PATTERNS = (
    re.compile(r"-i\.(\d+)\.(\d+)(?:[/?#]|$)"),
    re.compile(r"/i\.(\d+)\.(\d+)(?:[/?#]|$)"),
    re.compile(r"/product/(\d+)/(\d+)(?:[/?#]|$)"),
    re.compile(r"/item/(\d+)/(\d+)(?:[/?#]|$)"),
)

_CDN_URL_RE = re.compile(
    r"https?://(?:down-[a-z]{2}\.img\.susercontent\.com|cf\.shopee\.vn)/file/([a-zA-Z0-9_-]+)"
)
_TAG_STRIP_RE = re.compile(r"<[^>]+>")
_PRICE_TEXT_RE = re.compile(r"(\d[\d\.\,]{2,})\s*(?:₫|đ|vnd)?", flags=re.IGNORECASE)

_USER_AGENT_DESKTOP = (
    "Mozilla/5.0 (Linux; Android 14; Pixel 8) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Mobile Safari/537.36"
)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Tự quản lý từng bước redirect để bắt shop_id/item_id ở cả URL trung gian."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class _MetaAndJsonLdParser(HTMLParser):
    """Trích xuất thẻ <meta>, <title> và <script type='application/ld+json'> từ HTML."""

    def __init__(self) -> None:
        super().__init__()
        self.meta_pairs: List[Tuple[str, str]] = []
        self.json_ld_blocks: List[str] = []
        self.title_parts: List[str] = []
        self._in_json_ld = False
        self._in_title = False
        self._current_json_ld: List[str] = []

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        tag_l = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}

        if tag_l == "meta":
            key = (attr_map.get("property") or attr_map.get("name") or "").strip().lower()
            content = attr_map.get("content", "").strip()
            if key and content:
                self.meta_pairs.append((key, html.unescape(content)))
        elif tag_l == "script":
            if "ld+json" in attr_map.get("type", "").lower():
                self._in_json_ld = True
                self._current_json_ld = []
        elif tag_l == "title":
            self._in_title = True

    def handle_endtag(self, tag: str) -> None:
        tag_l = tag.lower()
        if tag_l == "script" and self._in_json_ld:
            block = "".join(self._current_json_ld).strip()
            if block:
                self.json_ld_blocks.append(block)
            self._in_json_ld = False
            self._current_json_ld = []
        elif tag_l == "title":
            self._in_title = False

    def handle_data(self, data: str) -> None:
        if self._in_json_ld:
            self._current_json_ld.append(data)
        elif self._in_title:
            self.title_parts.append(data)


def _is_shopee_host(host: str) -> bool:
    h = host.lower().strip(".")
    return any(h == suffix or h.endswith("." + suffix) for suffix in _SHOPEE_ALLOWED_SUFFIXES)


def _validate_url(url: str) -> str:
    cleaned = (url or "").strip()
    if not cleaned:
        raise ValueError("Vui lòng dán đường dẫn sản phẩm Shopee.")
    if not cleaned.startswith(("http://", "https://")):
        cleaned = "https://" + cleaned

    parsed = urllib.parse.urlparse(cleaned)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("Link không hợp lệ. Vui lòng kiểm tra lại đường dẫn Shopee.")
    if not _is_shopee_host(parsed.hostname or ""):
        raise ValueError(
            "Chỉ hỗ trợ link từ Shopee (shopee.vn, s.shopee.vn, shp.ee, vn.shp.ee)."
        )
    return cleaned


def extract_ids_from_url(url: str) -> Tuple[Optional[str], Optional[str]]:
    """Trích xuất (shop_id, item_id) từ URL Shopee dạng i.shop.item hoặc /product/shop/item."""
    decoded = urllib.parse.unquote(url)
    for pattern in _ID_PATTERNS:
        match = pattern.search(decoded)
        if match:
            return match.group(1), match.group(2)

    parsed = urllib.parse.urlparse(decoded)
    qs = urllib.parse.parse_qs(parsed.query)
    lower_qs = {k.lower(): v for k, v in qs.items()}
    shop_id = (lower_qs.get("shopid") or lower_qs.get("shop_id") or [None])[0]
    item_id = (lower_qs.get("itemid") or lower_qs.get("item_id") or [None])[0]
    if shop_id and item_id and shop_id.isdigit() and item_id.isdigit():
        return shop_id, item_id
    return None, None


def _build_headers(
    referer: str = "https://shopee.vn/",
    cookie: str = "",
    is_api: bool = False,
) -> Dict[str, str]:
    headers = {
        "User-Agent": _USER_AGENT_DESKTOP,
        "Accept-Language": "vi-VN,vi;q=0.9,en-US;q=0.8,en;q=0.7",
        "Referer": referer,
    }
    if is_api:
        headers.update({
            "Accept": "application/json",
            "X-Requested-With": "XMLHttpRequest",
            "X-API-SOURCE": "pc",
        })
    else:
        headers.update({
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8",
        })
    if cookie:
        headers["Cookie"] = cookie
    return headers


def resolve_shopee_url(
    url: str,
    cookie: str = "",
) -> Tuple[str, Optional[str], Optional[str]]:
    """Follow redirect link rút gọn Shopee và bắt (final_url, shop_id, item_id)."""
    current = _validate_url(url)
    shop_id, item_id = extract_ids_from_url(current)
    if shop_id and item_id:
        return current, shop_id, item_id

    opener = urllib.request.build_opener(_NoRedirectHandler())
    for _ in range(MAX_REDIRECT_HOPS):
        req = urllib.request.Request(
            current,
            headers=_build_headers(referer="https://shopee.vn/", cookie=cookie, is_api=False),
            method="GET",
        )
        try:
            with opener.open(req, timeout=REQUEST_TIMEOUT) as resp:
                final_url = resp.geturl() or current
                s_id, i_id = extract_ids_from_url(final_url)
                return final_url, s_id or shop_id, i_id or item_id
        except urllib.error.HTTPError as exc:
            if exc.code in (301, 302, 303, 307, 308):
                location = exc.headers.get("Location", "").strip()
                if not location:
                    break
                next_url = urllib.parse.urljoin(current, location)
                s_id, i_id = extract_ids_from_url(next_url)
                if s_id and i_id:
                    return next_url, s_id, i_id
                current = next_url
                continue
            logger.warning("Resolve link Shopee gặp HTTP %s tại %s", exc.code, current)
            break
        except Exception as exc:
            logger.warning("Không follow redirect được (%s): %s", current, exc)
            break

    s_id, i_id = extract_ids_from_url(current)
    return current, s_id or shop_id, i_id or item_id


def _format_vnd(raw_price: Optional[float | int | str]) -> str:
    """Chuyển giá Shopee API (nhân 100.000) hoặc giá chuỗi sang định dạng VND dễ đọc."""
    if raw_price is None or raw_price == "":
        return "Xem giá trong giỏ hàng"

    if isinstance(raw_price, str):
        text = raw_price.strip()
        # Chuỗi dạng "159000" hoặc "159.000"
        digits = re.sub(r"[^\d]", "", text)
        if not digits:
            return text
        amount = int(digits)
    else:
        amount = float(raw_price)
        # Giá API v4 Shopee thường nhân 100000 (vd: 15900000000 -> 159.000đ)
        if amount >= 10_000_000:
            amount = amount / 100_000
        amount = int(round(amount))

    if amount <= 0:
        return "Xem giá trong giỏ hàng"
    formatted = f"{amount:,}".replace(",", ".")
    return f"{formatted}đ"


def _clean_description(raw_desc: str, max_chars: int = MAX_DESC_CHARS) -> str:
    """Làm sạch HTML và rút gọn mô tả sản phẩm cho gọn khi gửi sang Gemini."""
    text = html.unescape(raw_desc or "")
    text = _TAG_STRIP_RE.sub(" ", text)
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) <= max_chars:
        return text
    cut = text[:max_chars].rsplit(" ", 1)[0].strip()
    return (cut or text[:max_chars]).rstrip(".,;:") + "..."


def _normalize_image_url(value: str) -> str:
    """Chuyển mã hash ảnh Shopee hoặc đường dẫn tương đối thành URL CDN đầy đủ."""
    item = (value or "").strip()
    if not item:
        return ""
    if item.startswith("http://") or item.startswith("https://"):
        return item
    if item.startswith("//"):
        return "https:" + item
    return f"{CDN_BASE}{item}"


def _dedupe_urls(urls: List[str], limit: int) -> List[str]:
    seen = set()
    result: List[str] = []
    for raw in urls:
        url = _normalize_image_url(raw)
        if not url or url in seen:
            continue
        seen.add(url)
        result.append(url)
        if len(result) >= limit:
            break
    return result


def _parse_api_payload(payload: dict, max_images: int) -> Optional[Dict[str, object]]:
    """Bóc tách dữ liệu sản phẩm từ JSON phản hồi của endpoint v4 item/get hoặc pdp/get_pc."""
    if not isinstance(payload, dict):
        return None

    data = payload.get("data")
    if not isinstance(data, dict) or not data:
        return None

    item = data.get("item") if isinstance(data.get("item"), dict) else data
    name = str(item.get("name") or item.get("title") or "").strip()
    if not name:
        return None

    raw_price = (
        item.get("price_min")
        or item.get("price")
        or item.get("price_max")
        or data.get("price_min")
        or data.get("price")
    )
    price = _format_vnd(raw_price)

    raw_desc = str(item.get("description") or data.get("description") or "").strip()
    desc = _clean_description(raw_desc) if raw_desc else name

    image_candidates: List[str] = []
    cover = item.get("image")
    if isinstance(cover, str) and cover.strip():
        image_candidates.append(cover)

    for key in ("images",):
        imgs = item.get(key)
        if isinstance(imgs, list):
            image_candidates.extend(str(x) for x in imgs if x)

    # Định dạng pdp/get_pc có thể đặt danh sách ảnh ở data.product_images.images
    product_images = data.get("product_images")
    if isinstance(product_images, dict) and isinstance(product_images.get("images"), list):
        image_candidates.extend(str(x) for x in product_images["images"] if x)

    image_urls = _dedupe_urls(image_candidates, max_images)
    if not image_urls:
        return None

    return {
        "name": name,
        "price": price,
        "desc": desc,
        "image_urls": image_urls,
    }


def _fetch_via_api(
    shop_id: str,
    item_id: str,
    cookie: str,
    max_images: int,
) -> Optional[Dict[str, object]]:
    """Lớp 1: Gọi Shopee API v4 (item/get và pdp/get_pc)."""
    referer = f"https://shopee.vn/product/{shop_id}/{item_id}"
    endpoints = (
        f"https://shopee.vn/api/v4/item/get?itemid={item_id}&shopid={shop_id}",
        f"https://shopee.vn/api/v4/pdp/get_pc?item_id={item_id}&shop_id={shop_id}",
    )

    for endpoint in endpoints:
        logger.info("Lớp 1 (API): Đang thử %s", endpoint)
        req = urllib.request.Request(
            endpoint,
            headers=_build_headers(referer=referer, cookie=cookie, is_api=True),
            method="GET",
        )
        try:
            with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
            payload = json.loads(raw)
        except urllib.error.HTTPError as exc:
            logger.warning("API trả HTTP %s (%s).", exc.code, endpoint)
            continue
        except Exception as exc:
            logger.warning("API lỗi (%s): %s", endpoint, exc)
            continue

        if payload.get("error") not in (None, 0):
            logger.warning(
                "Shopee API trả error=%s (%s) — có thể bị chặn bot/captcha.",
                payload.get("error"),
                endpoint,
            )
            continue

        parsed = _parse_api_payload(payload, max_images=max_images)
        if parsed:
            logger.info("Lấy dữ liệu sản phẩm thành công qua API.")
            return parsed

    return None


def _is_blocked_html(page_html: str, final_url: str) -> bool:
    lower_url = final_url.lower()
    if any(token in lower_url for token in ("/verify/", "captcha", "/buyer/login")):
        return True
    lower_html = page_html[:4000].lower()
    if "verify/traffic" in lower_html and "og:title" not in page_html.lower():
        return True
    return False


def _parse_json_ld_product(blocks: List[str]) -> Dict[str, object]:
    """Bóc thông tin Product từ các thẻ JSON-LD trong HTML."""
    result: Dict[str, object] = {"images": []}
    for block in blocks:
        try:
            data = json.loads(block)
        except json.JSONDecodeError:
            continue

        nodes = data if isinstance(data, list) else [data]
        for node in nodes:
            if not isinstance(node, dict):
                continue
            node_type = str(node.get("@type", "")).lower()
            if "product" not in node_type:
                continue

            if node.get("name") and not result.get("name"):
                result["name"] = html.unescape(str(node["name"])).strip()
            if node.get("description") and not result.get("desc"):
                result["desc"] = str(node["description"]).strip()

            img = node.get("image")
            if isinstance(img, str):
                result["images"].append(img)
            elif isinstance(img, list):
                result["images"].extend(str(x) for x in img if isinstance(x, str))

            offers = node.get("offers")
            offer_obj = offers[0] if isinstance(offers, list) and offers else offers
            if isinstance(offer_obj, dict) and not result.get("price"):
                p = offer_obj.get("price") or offer_obj.get("lowPrice")
                if p is not None:
                    result["price"] = str(p)
    return result


def _parse_html_product(page_html: str, max_images: int) -> Optional[Dict[str, object]]:
    """Lớp 2 parser: Bóc JSON-LD, OpenGraph meta và link ảnh CDN từ HTML."""
    parser = _MetaAndJsonLdParser()
    parser.feed(page_html)

    meta_dict: Dict[str, str] = {}
    og_images: List[str] = []
    for key, val in parser.meta_pairs:
        if key in ("og:image", "og:image:secure_url", "twitter:image"):
            og_images.append(val)
        elif key not in meta_dict:
            meta_dict[key] = val

    ld = _parse_json_ld_product(parser.json_ld_blocks)

    raw_name = (
        str(ld.get("name") or "").strip()
        or meta_dict.get("og:title", "").strip()
        or html.unescape("".join(parser.title_parts)).strip()
    )
    # Bỏ hậu tố "| Shopee Việt Nam"
    name = re.sub(r"\s*\|\s*Shopee\s*Việt\s*Nam.*$", "", raw_name, flags=re.IGNORECASE).strip()
    if not name or name.lower() in {"shopee việt nam", "shopee"}:
        return None

    raw_price = ld.get("price") or meta_dict.get("product:price:amount")
    if not raw_price:
        # Thử tìm giá trực tiếp từ og:description nếu có
        og_desc_preview = meta_dict.get("og:description", "")
        m_price = _PRICE_TEXT_RE.search(og_desc_preview)
        if m_price and ("₫" in m_price.group(0) or "đ" in m_price.group(0).lower()):
            raw_price = m_price.group(1)
    price = _format_vnd(raw_price) if raw_price else "Xem giá trong giỏ hàng"

    raw_desc = (
        str(ld.get("desc") or "").strip()
        or meta_dict.get("og:description", "").strip()
        or meta_dict.get("description", "").strip()
    )
    desc = _clean_description(raw_desc) if raw_desc else name

    image_candidates: List[str] = []
    image_candidates.extend(ld.get("images") or [])
    image_candidates.extend(og_images)
    for img_hash in _CDN_URL_RE.findall(page_html):
        image_candidates.append(img_hash)

    image_urls = _dedupe_urls(image_candidates, max_images)
    if not image_urls:
        return None

    return {
        "name": name,
        "price": price,
        "desc": desc,
        "image_urls": image_urls,
    }


def _fetch_via_html(
    page_url: str,
    cookie: str,
    max_images: int,
) -> Optional[Dict[str, object]]:
    """Lớp 2 (fallback): Tải HTML trang sản phẩm và bóc OG tags / JSON-LD."""
    logger.info("Lớp 2 (HTML fallback): Đang thử %s", page_url)
    req = urllib.request.Request(
        page_url,
        headers=_build_headers(referer="https://shopee.vn/", cookie=cookie, is_api=False),
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT) as resp:
            final_url = resp.geturl() or page_url
            page_html = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        logger.warning("HTML trả HTTP %s (%s).", exc.code, page_url)
        return None
    except Exception as exc:
        logger.warning("Không tải được HTML (%s): %s", page_url, exc)
        return None

    if _is_blocked_html(page_html, final_url):
        logger.warning("Trang HTML bị Shopee chuyển hướng captcha/login: %s", final_url)
        return None

    parsed = _parse_html_product(page_html, max_images=max_images)
    if parsed:
        logger.info("Lấy dữ liệu sản phẩm thành công qua HTML fallback.")
    return parsed


def _looks_like_image(data: bytes) -> bool:
    """Kiểm tra magic bytes để tránh lưu nhầm trang lỗi HTML vào file .jpg."""
    if len(data) < 1024:
        return False
    if data.startswith(b"\xff\xd8\xff"):  # JPEG
        return True
    if data.startswith(b"\x89PNG\r\n\x1a\n"):  # PNG
        return True
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":  # WebP
        return True
    if data.startswith((b"GIF87a", b"GIF89a")):  # GIF
        return True
    return False


def _download_images(image_urls: List[str], output_dir: Path, max_images: int) -> List[Path]:
    """Tải tối đa max_images ảnh hợp lệ; chỉ xóa ảnh cũ sau khi tải được ít nhất 1 ảnh."""
    downloaded: List[bytes] = []
    for url in image_urls:
        if len(downloaded) >= max_images:
            break
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": _USER_AGENT_DESKTOP,
                "Referer": "https://shopee.vn/",
                "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
            },
            method="GET",
        )
        try:
            with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT) as resp:
                data = resp.read()
        except Exception as exc:
            logger.warning("Bỏ qua ảnh lỗi (%s): %s", url, exc)
            continue

        if _looks_like_image(data):
            downloaded.append(data)
        else:
            logger.warning("Bỏ qua dữ liệu không phải ảnh hợp lệ (%s).", url)

    if not downloaded:
        return []

    output_dir.mkdir(parents=True, exist_ok=True)
    for old in output_dir.iterdir():
        if old.is_file() and old.suffix.lower() in SUPPORTED_IMAGE_EXTS:
            old.unlink(missing_ok=True)

    saved_paths: List[Path] = []
    for idx, data in enumerate(downloaded, start=1):
        target = output_dir / f"{idx:02d}.jpg"
        target.write_bytes(data)
        saved_paths.append(target.resolve())

    logger.info("Đã tải và lưu %d ảnh vào %s.", len(saved_paths), output_dir)
    return saved_paths


def fetch_shopee_product(
    url: str,
    output_dir: Path = Path("input_images"),
    max_images: int = 10,
) -> Dict[str, object]:
    """Lấy tên, giá, mô tả ngắn và tải ảnh sản phẩm từ link Shopee.

    Args:
        url: Link đầy đủ hoặc link rút gọn Shopee (s.shopee.vn, shp.ee, vn.shp.ee).
        output_dir: Thư mục lưu ảnh sản phẩm (mặc định input_images/).
        max_images: Số lượng ảnh tối đa cần tải (mặc định 10).

    Returns:
        Dict dạng {"name": str, "price": str, "desc": str, "images": list[str]}.
    """
    load_env_file()
    cookie = (os.getenv("SHOPEE_COOKIE") or "").strip()
    out_dir = Path(output_dir)

    if max_images <= 0:
        raise ValueError("max_images phải lớn hơn 0.")

    logger.info("Đang phân giải link Shopee: %s", url)
    resolved_url, shop_id, item_id = resolve_shopee_url(url, cookie=cookie)
    logger.info("Kết quả phân giải -> shop_id=%s, item_id=%s", shop_id, item_id)

    product_data: Optional[Dict[str, object]] = None

    # Lớp 1: Shopee API v4
    if shop_id and item_id:
        product_data = _fetch_via_api(shop_id, item_id, cookie=cookie, max_images=max_images)

    # Lớp 2: Fallback HTML (OG tags / JSON-LD)
    if product_data is None:
        html_targets: List[str] = []
        if shop_id and item_id:
            html_targets.append(f"https://shopee.vn/product/{shop_id}/{item_id}")
        if resolved_url and resolved_url not in html_targets:
            html_targets.append(resolved_url)
        for target in html_targets:
            product_data = _fetch_via_html(target, cookie=cookie, max_images=max_images)
            if product_data is not None:
                break

    if product_data is None:
        raise RuntimeError(
            "Shopee đã chặn truy cập tự động (HTTP 403 / CAPTCHA) ở cả 2 lớp API và HTML.\n"
            "Cách xử lý:\n"
            "1) Thêm biến SHOPEE_COOKIE vào file .env (lấy từ trình duyệt đã đăng nhập Shopee), hoặc\n"
            "2) Mở mục 'Nhập tay dự phòng nếu link bị chặn' trên Web App để dán thông tin và chọn ảnh."
        )

    image_urls = list(product_data.get("image_urls") or [])
    saved_images = _download_images(image_urls, out_dir, max_images=max_images)
    if not saved_images:
        raise RuntimeError(
            "Đã lấy được thông tin sản phẩm nhưng không tải được ảnh hợp lệ từ Shopee CDN. "
            "Bạn có thể thêm SHOPEE_COOKIE vào .env hoặc dùng mục 'Nhập tay dự phòng'."
        )

    return {
        "name": str(product_data["name"]),
        "price": str(product_data["price"]),
        "desc": str(product_data["desc"]),
        "images": [str(p) for p in saved_images],
    }
