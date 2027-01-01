"""Module dựng video dọc 9:16 (1080x1920) từ ảnh, giọng đọc và phụ đề bằng FFmpeg."""

from __future__ import annotations

import logging
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import List, Literal, Sequence, Union

logger = logging.getLogger(__name__)

VIDEO_WIDTH = 1080
VIDEO_HEIGHT = 1920
DEFAULT_FPS = 30
SUPPORTED_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}

FitMode = Literal["blur", "crop"]

# Style phụ đề ASS cho libass (hệ quy chiếu mặc định PlayResY=288 khi đọc SRT).
# MarginV=52 tương ứng ~18% từ đáy màn hình -> nằm trên thanh UI giỏ hàng Shopee Video.
DEFAULT_SUBTITLE_STYLE = (
    "FontName=Noto Sans,"
    "FontSize=14,"
    "Bold=1,"
    "PrimaryColour=&H00FFFFFF,"
    "OutlineColour=&H00000000,"
    "BackColour=&H66000000,"
    "BorderStyle=1,"
    "Outline=2,"
    "Shadow=1,"
    "Alignment=2,"
    "MarginV=52,"
    "MarginL=24,"
    "MarginR=24"
)


def _natural_sort_key(path: Path) -> List[Union[int, str]]:
    """Sắp xếp tự nhiên tên file (vd: img_2.jpg đứng trước img_10.jpg)."""
    parts = re.split(r"(\d+)", path.name.lower())
    return [int(part) if part.isdigit() else part for part in parts]


def check_ffmpeg_installed() -> None:
    """Kiểm tra xem ffmpeg và ffprobe đã được cài đặt trên máy hay chưa."""
    missing = [tool for tool in ("ffmpeg", "ffprobe") if shutil.which(tool) is None]
    if missing:
        tools_str = ", ".join(missing)
        raise RuntimeError(
            f"Không tìm thấy {tools_str} trong PATH. Vui lòng cài FFmpeg trước khi chạy:\n"
            "  - Ubuntu/Debian: sudo apt-get update && sudo apt-get install -y ffmpeg\n"
            "  - macOS: brew install ffmpeg\n"
            "  - Windows: winget install Gyan.FFmpeg"
        )


def collect_images(image_source: Union[str, Path, Sequence[Union[str, Path]]]) -> List[Path]:
    """Lấy và kiểm tra danh sách ảnh hợp lệ từ thư mục hoặc danh sách đường dẫn."""
    if isinstance(image_source, (str, Path)):
        folder = Path(image_source)
        if not folder.exists():
            raise FileNotFoundError(f"Không tìm thấy thư mục ảnh: {folder}")
        if not folder.is_dir():
            raise ValueError(f"Đường dẫn không phải là thư mục: {folder}")

        images = [
            p for p in folder.iterdir()
            if p.is_file() and p.suffix.lower() in SUPPORTED_IMAGE_EXTS
        ]
        images.sort(key=_natural_sort_key)
    else:
        images = [Path(p) for p in image_source]
        for img in images:
            if not img.exists() or not img.is_file():
                raise FileNotFoundError(f"Không tìm thấy file ảnh: {img}")
            if img.suffix.lower() not in SUPPORTED_IMAGE_EXTS:
                raise ValueError(f"Định dạng ảnh không được hỗ trợ: {img.name}")

    if not images:
        exts = ", ".join(sorted(SUPPORTED_IMAGE_EXTS))
        raise ValueError(
            f"Không có ảnh hợp lệ nào trong nguồn đầu vào. "
            f"Hãy thêm ít nhất 1 ảnh ({exts}) vào thư mục input_images/."
        )
    return [img.resolve() for img in images]


def get_audio_duration(audio_path: Union[str, Path]) -> float:
    """Đọc chính xác thời lượng file âm thanh (giây) bằng ffprobe."""
    path = Path(audio_path).resolve()
    if not path.exists() or path.stat().st_size == 0:
        raise FileNotFoundError(f"File âm thanh không tồn tại hoặc rỗng: {path}")

    cmd = [
        "ffprobe",
        "-v", "error",
        "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1",
        str(path),
    ]
    result = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if result.returncode != 0:
        raise RuntimeError(f"ffprobe không đọc được file âm thanh: {result.stderr.strip()}")

    try:
        duration = float(result.stdout.strip())
    except ValueError as exc:
        raise RuntimeError(
            f"Không thể parse thời lượng âm thanh từ output: {result.stdout!r}"
        ) from exc

    if duration <= 0:
        raise RuntimeError(f"Thời lượng âm thanh không hợp lệ: {duration}s")
    return duration


def _build_frame_distribution(total_frames: int, num_images: int) -> List[int]:
    """Chia đều tổng số frame cho các ảnh, đảm bảo tổng chính xác bằng total_frames."""
    base, remainder = divmod(total_frames, num_images)
    return [base + (1 if i < remainder else 0) for i in range(num_images)]


def _build_image_filter_chain(
    index: int,
    frames: int,
    fps: int,
    fit_mode: FitMode,
    zoom_amount: float,
) -> str:
    """Tạo chuỗi filter FFmpeg chuẩn hóa 1080x1920 + Ken Burns zoom nhẹ."""
    w, h = VIDEO_WIDTH, VIDEO_HEIGHT
    # Upscale 2x trước zoompan để chuyển động zoom mượt, không bị rung giật pixel
    up_w, up_h = w * 2, h * 2
    denom = max(frames - 1, 1)

    # Xen kẽ zoom-in và zoom-out giữa các ảnh liên tiếp cho sinh động
    if index % 2 == 0:
        zoom_expr = f"1+{zoom_amount:.4f}*on/{denom}"
    else:
        zoom_expr = f"{1 + zoom_amount:.4f}-{zoom_amount:.4f}*on/{denom}"

    if fit_mode == "crop":
        compose = (
            f"[{index}:v]"
            f"scale={w}:{h}:force_original_aspect_ratio=increase:flags=lanczos,"
            f"crop={w}:{h},"
            f"setsar=1"
        )
    else:
        # Chế độ nền mờ: giữ trọn vẹn sản phẩm ở giữa, không bị cắt góc
        compose = (
            f"[{index}:v]split=2[bg{index}][fg{index}];"
            f"[bg{index}]scale={w}:{h}:force_original_aspect_ratio=increase,"
            f"crop={w}:{h},boxblur=25:5,eq=brightness=-0.06[bgb{index}];"
            f"[fg{index}]scale={w}:{h}:force_original_aspect_ratio=decrease:flags=lanczos[fgs{index}];"
            f"[bgb{index}][fgs{index}]overlay=(W-w)/2:(H-h)/2,setsar=1"
        )

    ken_burns = (
        f"scale={up_w}:{up_h}:flags=lanczos,"
        f"zoompan=z='{zoom_expr}':"
        f"x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':"
        f"d={frames}:s={w}x{h}:fps={fps},"
        f"format=yuv420p,setsar=1[v{index}]"
    )
    return f"{compose},{ken_burns}"


def build_video(
    image_source: Union[str, Path, Sequence[Union[str, Path]]],
    audio_path: Union[str, Path],
    srt_path: Union[str, Path],
    output_path: Union[str, Path] = "output/final_video.mp4",
    *,
    fps: int = DEFAULT_FPS,
    fit_mode: FitMode = "blur",
    zoom_amount: float = 0.08,
    subtitle_style: str = DEFAULT_SUBTITLE_STYLE,
) -> Path:
    """Dựng file MP4 1080x1920 hoàn chỉnh có hiệu ứng Ken Burns, âm thanh và phụ đề.

    Args:
        image_source: Đường dẫn thư mục ảnh (vd: "input_images") hoặc list đường dẫn ảnh.
        audio_path: Đường dẫn file voice.mp3.
        srt_path: Đường dẫn file phụ đề sub.srt.
        output_path: Đường dẫn file MP4 đầu ra.
        fps: Số khung hình/giây (mặc định 30).
        fit_mode: "blur" (nền mờ giữ trọn ảnh sản phẩm) hoặc "crop" (cắt full khung 9:16).
        zoom_amount: Biên độ zoom nhẹ (0.08 tương đương zoom 8%).
        subtitle_style: Chuỗi force_style của bộ lọc subtitles (libass).

    Returns:
        Path tới file video hoàn chỉnh.
    """
    check_ffmpeg_installed()

    images = collect_images(image_source)
    audio_file = Path(audio_path).resolve()
    srt_file = Path(srt_path).resolve()
    out_file = Path(output_path).resolve()

    if not srt_file.exists() or srt_file.stat().st_size == 0:
        raise FileNotFoundError(f"File phụ đề SRT không tồn tại hoặc rỗng: {srt_file}")

    if fit_mode not in ("blur", "crop"):
        raise ValueError("fit_mode chỉ chấp nhận 'blur' hoặc 'crop'.")

    duration = get_audio_duration(audio_file)
    total_frames = max(int(round(duration * fps)), len(images))
    frame_counts = _build_frame_distribution(total_frames, len(images))

    per_img_sec = duration / len(images)
    logger.info(
        "Thời lượng audio: %.2fs | Số ảnh: %d | ~%.2fs/ảnh | Khung hình: %dx%d @ %dfps (%s)",
        duration, len(images), per_img_sec, VIDEO_WIDTH, VIDEO_HEIGHT, fps, fit_mode,
    )

    out_file.parent.mkdir(parents=True, exist_ok=True)

    # Copy SRT vào thư mục tạm với tên ASCII đơn giản và đặt cwd ở đó
    # để tránh mọi lỗi escape ký tự đặc biệt/tiếng Việt trên Windows/Linux/macOS.
    with tempfile.TemporaryDirectory(prefix="shopee_vid_") as tmp_dir:
        tmp_srt = Path(tmp_dir) / "sub.srt"
        shutil.copy2(srt_file, tmp_srt)

        filter_parts: List[str] = []
        concat_inputs: List[str] = []
        for idx, frames in enumerate(frame_counts):
            filter_parts.append(
                _build_image_filter_chain(idx, frames, fps, fit_mode, zoom_amount)
            )
            concat_inputs.append(f"[v{idx}]")

        # Nối toàn bộ cảnh ảnh và burn-in phụ đề SRT
        filter_parts.append(
            f"{''.join(concat_inputs)}concat=n={len(images)}:v=1:a=0[vconcat];"
            f"[vconcat]subtitles=sub.srt:charenc=UTF-8:force_style='{subtitle_style}'[vout]"
        )
        filter_complex = ";".join(filter_parts)

        cmd: List[str] = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "warning"]
        for img in images:
            cmd.extend(["-i", str(img)])
        cmd.extend(["-i", str(audio_file)])

        audio_input_idx = len(images)
        cmd.extend([
            "-filter_complex", filter_complex,
            "-map", "[vout]",
            "-map", f"{audio_input_idx}:a",
            "-c:v", "libx264",
            "-preset", "medium",
            "-crf", "20",
            "-pix_fmt", "yuv420p",
            "-r", str(fps),
            "-c:a", "aac",
            "-b:a", "192k",
            "-ar", "44100",
            "-t", f"{duration:.3f}",
            "-movflags", "+faststart",
            str(out_file),
        ])

        logger.info("Đang render video bằng FFmpeg...")
        result = subprocess.run(
            cmd,
            cwd=tmp_dir,
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode != 0:
            raise RuntimeError(
                f"FFmpeg render thất bại (exit code {result.returncode}):\n{result.stderr.strip()}"
            )

    if not out_file.exists() or out_file.stat().st_size == 0:
        raise RuntimeError(f"Video đầu ra không được tạo hoặc bị rỗng: {out_file}")

    size_mb = out_file.stat().st_size / (1024 * 1024)
    logger.info("Hoàn tất xuất video: %s (%.2f MB)", out_file, size_mb)
    return out_file
