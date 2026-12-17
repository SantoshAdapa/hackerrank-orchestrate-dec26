"""Bounded local asset inspection. A decoded frame is not a semantic claim."""

import hashlib
import io
import re
import shutil
import subprocess
from pathlib import Path


def resolve_asset(dataset, media_path):
    media_root = (Path(dataset) / "media").resolve()
    path = (Path(dataset) / media_path).resolve()
    if not path.is_relative_to(media_root) or not path.is_file():
        raise ValueError(f"Unusable catalog media path: {media_path}")
    return path


def video_frame(dataset, media_path, at_ms, ffmpeg=None):
    path = resolve_asset(dataset, media_path)
    if path.suffix.lower() != ".mp4" or at_ms < 0:
        raise ValueError("Expected a video and a nonnegative original timestamp")
    executable = ffmpeg or shutil.which("ffmpeg")
    if not executable:
        try:
            from imageio_ffmpeg import get_ffmpeg_exe
        except ImportError as error:
            raise RuntimeError("FFmpeg is required to inspect video windows") from error
        executable = get_ffmpeg_exe()
    result = subprocess.run(
        [executable, "-nostdin", "-v", "error", "-ss", f"{at_ms // 1000}.{at_ms % 1000:03d}",
         "-i", str(path), "-map", "0:v:0", "-frames:v", "1", "-f", "image2pipe",
         "-c:v", "mjpeg", "pipe:1"],
        capture_output=True, timeout=15, check=True,
    )
    if not result.stdout.startswith(b"\xff\xd8"):
        raise ValueError("No decodable frame in the requested playback window")
    return result.stdout


def fingerprint(frame):
    return hashlib.sha256(frame).hexdigest()


def normalized_jpeg(data, crop_top=None):
    """Decode by content, orient, crop if requested, and encode a portable RGB JPEG."""
    from PIL import Image, ImageOps

    with Image.open(io.BytesIO(data)) as source:
        image = ImageOps.exif_transpose(source).convert("RGB")
        if crop_top is not None:
            image = image.crop((0, 0, image.width, max(1, image.height * crop_top // 100)))
        image.thumbnail((1200, 1200), Image.Resampling.LANCZOS)
        output = io.BytesIO()
        image.save(output, "JPEG", quality=93)
    return output.getvalue()


def store_asset(root, case_id, image_id, data):
    if not all(re.fullmatch(r"[A-Za-z0-9_-]+", v) for v in (case_id, image_id)):
        raise ValueError("Invalid case or asset identifier")
    digest = fingerprint(data)
    relative = f"assets/{case_id}/{image_id}-{digest[:16]}.jpg"
    target = (Path(root) / relative).resolve()
    if not target.is_relative_to(Path(root).resolve()):
        raise ValueError("Asset destination escapes the review stage")
    target.parent.mkdir(parents=True, exist_ok=True)
    if not target.is_file() or fingerprint(target.read_bytes()) != digest:
        target.write_bytes(data)
    return relative


def verified_asset(root, case_id, item):
    """Resolve only the expected retained JPEG and independently check its bytes."""
    tag, digest = item.get("image_id", ""), item.get("sha256", "")
    if not isinstance(tag, str) or not isinstance(digest, str):
        return False
    if not (re.fullmatch(r"[A-Za-z0-9_-]+", case_id) and re.fullmatch(r"[A-Za-z0-9_-]+", tag)
            and re.fullmatch(r"[a-f0-9]{64}", digest)):
        return False
    relative = f"assets/{case_id}/{tag}-{digest[:16]}.jpg"
    if item.get("asset_file") != relative:
        return False
    path = (Path(root) / relative).resolve()
    if not path.is_relative_to(Path(root).resolve()):
        return False
    try:
        data = path.read_bytes()
    except OSError:
        return False
    return data.startswith(b"\xff\xd8") and fingerprint(data) == digest
