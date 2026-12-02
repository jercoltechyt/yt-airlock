"""Scanner, natural-filename media detector, and archiver for outbox/ and published/."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from math import gcd
from pathlib import Path
import re
import shutil
import struct
from typing import Optional

from pydantic import ValidationError

from app.models import (
    MediaAspectType,
    OutboxItem,
    PublishedItem,
    PublishReceipt,
    VideoMetadata,
)

BASE_DIR = Path(__file__).resolve().parent.parent
OUTBOX_DIR = BASE_DIR / "outbox"
PUBLISHED_DIR = BASE_DIR / "published"

VIDEO_EXTENSIONS = (".mp4", ".mov", ".webm")
THUMBNAIL_EXTENSIONS = (".png", ".jpg", ".jpeg")
MAX_THUMBNAIL_BYTES = 50 * 1024 * 1024  # 50 MB contract ceiling
STANDARD_API_THUMBNAIL_HINT_BYTES = 2 * 1024 * 1024  # 2 MB informational note
SLUG_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def ensure_outbox_dir(outbox_root: Path = OUTBOX_DIR) -> Path:
    outbox_root.mkdir(parents=True, exist_ok=True)
    return outbox_root


def ensure_published_dir(published_root: Path = PUBLISHED_DIR) -> Path:
    published_root.mkdir(parents=True, exist_ok=True)
    return published_root


def format_bytes(num_bytes: int) -> str:
    if num_bytes <= 0:
        return "0 B"
    units = ("B", "KB", "MB", "GB", "TB")
    size = float(num_bytes)
    for unit in units:
        if size < 1024.0 or unit == units[-1]:
            return f"{int(size)} {unit}" if unit == "B" else f"{size:.2f} {unit}"
        size /= 1024.0
    return f"{num_bytes} B"


def resolve_slug_dir(slug: str, root_dir: Path = OUTBOX_DIR) -> Path:
    """Validate slug and prevent any path traversal outside root_dir."""
    if not slug or not SLUG_PATTERN.match(slug) or ".." in slug:
        raise ValueError(f"Invalid folder slug: '{slug}'.")

    root_resolved = root_dir.resolve()
    target_resolved = (root_resolved / slug).resolve()
    if target_resolved.parent != root_resolved or not target_resolved.is_dir():
        raise FileNotFoundError(f"Folder '{root_dir.name}/{slug}' was not found.")
    return target_resolved


def find_video_file(folder: Path) -> Optional[Path]:
    """Detect the first valid video file (.mp4, .mov, .webm) sorted alphabetically,
    preserving its original filename."""
    candidates = sorted(
        (
            p
            for p in folder.iterdir()
            if p.is_file() and p.suffix.lower() in VIDEO_EXTENSIONS
        ),
        key=lambda p: (p.name.lower(), p.name),
    )
    if not candidates:
        return None

    for candidate in candidates:
        if candidate.stat().st_size > 0:
            return candidate
    return candidates[0]


def _list_image_candidates(folder: Path) -> list[Path]:
    return sorted(
        (
            p
            for p in folder.iterdir()
            if p.is_file() and p.suffix.lower() in THUMBNAIL_EXTENSIONS
        ),
        key=lambda p: (p.name.lower(), p.name),
    )


def find_thumbnail_file(folder: Path) -> Optional[Path]:
    """Detect the first valid image (.png, .jpg, .jpeg, <= 50 MB) sorted alphabetically,
    preserving its original filename."""
    for candidate in _list_image_candidates(folder):
        size = candidate.stat().st_size
        if 0 < size <= MAX_THUMBNAIL_BYTES:
            return candidate
    return None


def _read_image_dimensions(path: Path) -> Optional[tuple[int, int]]:
    """Extract (width, height) from PNG or JPEG headers using pure Python stdlib."""
    try:
        with path.open("rb") as fh:
            header = fh.read(32)
            if len(header) < 24:
                return None

            # PNG signature + IHDR chunk
            if header.startswith(b"\x89PNG\r\n\x1a\n") and header[12:16] == b"IHDR":
                width, height = struct.unpack(">II", header[16:24])
                if width > 0 and height > 0:
                    return width, height
                return None

            # JPEG SOI marker
            if header[:2] == b"\xff\xd8":
                fh.seek(2)
                sof_markers = {
                    0xC0, 0xC1, 0xC2, 0xC3,
                    0xC5, 0xC6, 0xC7,
                    0xC9, 0xCA, 0xCB,
                    0xCD, 0xCE, 0xCF,
                }
                while True:
                    byte = fh.read(1)
                    if not byte:
                        break
                    if byte != b"\xff":
                        continue
                    while byte == b"\xff":
                        byte = fh.read(1)
                    if not byte:
                        break
                    marker = byte[0]
                    if marker in {0xD8, 0xD9} or 0xD0 <= marker <= 0xD7:
                        continue
                    length_bytes = fh.read(2)
                    if len(length_bytes) < 2:
                        break
                    segment_len = struct.unpack(">H", length_bytes)[0]
                    if segment_len < 2:
                        break
                    if marker in sof_markers:
                        sof_data = fh.read(5)
                        if len(sof_data) < 5:
                            break
                        height, width = struct.unpack(">HH", sof_data[1:5])
                        if width > 0 and height > 0:
                            return width, height
                        break
                    fh.seek(segment_len - 2, 1)
    except OSError:
        return None
    return None


def _read_mp4_dimensions(path: Path) -> Optional[tuple[int, int]]:
    """Best-effort MP4/MOV tkhd atom scanner for aspect ratio detection when no thumbnail exists."""
    if path.suffix.lower() not in {".mp4", ".mov"}:
        return None
    try:
        with path.open("rb") as fh:
            file_size = path.stat().st_size
            chunks = [fh.read(min(file_size, 2 * 1024 * 1024))]
            if file_size > 2 * 1024 * 1024:
                fh.seek(max(0, file_size - 2 * 1024 * 1024))
                chunks.append(fh.read(2 * 1024 * 1024))

        for data in chunks:
            idx = 0
            while True:
                pos = data.find(b"tkhd", idx)
                if pos == -1 or pos < 4:
                    break
                version = data[pos + 4] if pos + 4 < len(data) else 0
                offset = pos + (92 if version == 1 else 80)
                if offset + 8 <= len(data):
                    w_fixed, h_fixed = struct.unpack(">II", data[offset : offset + 8])
                    width = w_fixed >> 16
                    height = h_fixed >> 16
                    if width > 0 and height > 0:
                        return width, height
                idx = pos + 4
    except OSError:
        return None
    return None


def _classify_aspect(width: int, height: int) -> tuple[str, MediaAspectType]:
    ratio = width / height
    if abs(ratio - (9 / 16)) < 0.08 or ratio < 0.8:
        return "9:16", "short"
    if abs(ratio - (16 / 9)) < 0.12 or ratio > 1.25:
        return "16:9", "standard"
    if abs(ratio - 1.0) <= 0.12:
        return "1:1", "square"
    divisor = gcd(width, height)
    return f"{width // divisor}:{height // divisor}", "unknown"


def _load_folder_metadata(folder: Path, slug: str) -> tuple[VideoMetadata, bool, bool, list[str]]:
    """Load metadata.json with UTF-8 safety lock; returns (metadata, has_file, defaulted, warnings)."""
    warnings: list[str] = []
    metadata_file = folder / "metadata.json"
    has_metadata_file = metadata_file.is_file()
    privacy_was_defaulted = False

    if has_metadata_file:
        try:
            raw_text = metadata_file.read_text(encoding="utf-8")
            raw_data = json.loads(raw_text)
            if not isinstance(raw_data, dict):
                raise ValueError("metadata.json root must be a JSON object.")

            if "privacyStatus" not in raw_data or raw_data.get("privacyStatus") in (None, ""):
                privacy_was_defaulted = True
                warnings.append(
                    "privacyStatus was omitted in metadata.json; forced to 'private' by safety lock."
                )

            metadata = VideoMetadata.model_validate(raw_data)
        except (OSError, json.JSONDecodeError, ValidationError, ValueError) as exc:
            warnings.append(f"Invalid metadata.json ({exc}); loaded safe 'private' defaults.")
            privacy_was_defaulted = True
            fallback_title = slug.replace("_", " ").replace("-", " ").strip().title() or "Untitled Video"
            metadata = VideoMetadata(title=fallback_title[:100], privacyStatus="private")
    else:
        privacy_was_defaulted = True
        warnings.append("metadata.json not found; initialized safe 'private' defaults.")
        fallback_title = slug.replace("_", " ").replace("-", " ").strip().title() or "Untitled Video"
        metadata = VideoMetadata(title=fallback_title[:100], privacyStatus="private")

    return metadata, has_metadata_file, privacy_was_defaulted, warnings


def inspect_outbox_folder(folder: Path) -> OutboxItem:
    """Inspect a single outbox/<slug>/ folder and build its validated OutboxItem."""
    slug = folder.name
    warnings: list[str] = []

    video_file = find_video_file(folder)
    has_video = video_file is not None
    video_size = video_file.stat().st_size if video_file else 0

    if not has_video:
        warnings.append("No video file detected (.mp4, .mov, or .webm).")
    elif video_size == 0:
        warnings.append(f"Video file '{video_file.name}' is empty (0 bytes).")

    all_images = _list_image_candidates(folder)
    thumb_file = find_thumbnail_file(folder)
    has_thumbnail = thumb_file is not None
    thumb_size = thumb_file.stat().st_size if thumb_file else 0
    thumb_dims_str: Optional[str] = None
    aspect_ratio: Optional[str] = None
    media_type: MediaAspectType = "unknown"

    if all_images and not thumb_file:
        first_bad = all_images[0]
        bad_size = first_bad.stat().st_size
        if bad_size == 0:
            warnings.append(f"Image '{first_bad.name}' is empty (0 bytes) and cannot be used.")
        else:
            warnings.append(
                f"Image '{first_bad.name}' ({format_bytes(bad_size)}) exceeds the 50 MB limit."
            )

    if thumb_file:
        if thumb_size > STANDARD_API_THUMBNAIL_HINT_BYTES:
            warnings.append(
                f"Thumbnail '{thumb_file.name}' is {format_bytes(thumb_size)} (valid <= 50 MB locally; note some YouTube tiers cap API uploads at 2 MB)."
            )

        dims = _read_image_dimensions(thumb_file)
        if dims:
            thumb_dims_str = f"{dims[0]}x{dims[1]}"
            aspect_ratio, media_type = _classify_aspect(dims[0], dims[1])

    if aspect_ratio is None and video_file:
        v_dims = _read_mp4_dimensions(video_file)
        if v_dims:
            aspect_ratio, media_type = _classify_aspect(v_dims[0], v_dims[1])

    metadata, has_metadata_file, privacy_was_defaulted, meta_warnings = _load_folder_metadata(
        folder, slug
    )
    warnings.extend(meta_warnings)

    metadata_file = folder / "metadata.json"
    mtime_candidates = [folder.stat().st_mtime]
    if video_file:
        mtime_candidates.append(video_file.stat().st_mtime)
    if thumb_file:
        mtime_candidates.append(thumb_file.stat().st_mtime)
    if has_metadata_file:
        mtime_candidates.append(metadata_file.stat().st_mtime)

    updated_at = datetime.fromtimestamp(max(mtime_candidates), tz=timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )

    oversized_blocking = bool(all_images and not thumb_file)
    ready_to_publish = bool(has_video and video_size > 0 and not oversized_blocking)

    return OutboxItem(
        slug=slug,
        has_video=has_video,
        video_filename=video_file.name if video_file else None,
        video_size_bytes=video_size,
        video_size_human=format_bytes(video_size),
        video_extension=video_file.suffix.lower() if video_file else None,
        has_thumbnail=has_thumbnail,
        thumbnail_filename=thumb_file.name if thumb_file else None,
        thumbnail_size_bytes=thumb_size,
        thumbnail_size_human=format_bytes(thumb_size),
        thumbnail_dimensions=thumb_dims_str,
        aspect_ratio=aspect_ratio,
        media_type=media_type,
        has_metadata_file=has_metadata_file,
        privacy_was_defaulted=privacy_was_defaulted,
        metadata=metadata,
        warnings=warnings,
        ready_to_publish=ready_to_publish,
        updated_at=updated_at,
    )


def scan_outbox(outbox_root: Path = OUTBOX_DIR) -> list[OutboxItem]:
    """Scan all valid subdirectories inside outbox/ sorted newest first."""
    ensure_outbox_dir(outbox_root)
    items: list[OutboxItem] = []
    if not outbox_root.exists():
        return items

    for entry in outbox_root.iterdir():
        if not entry.is_dir() or entry.name.startswith("."):
            continue
        if not SLUG_PATTERN.match(entry.name):
            continue
        item = inspect_outbox_folder(entry)
        # Skip completely empty folders (e.g. when files were deleted but the folder shell remained)
        if not item.has_video and not item.has_thumbnail and not item.has_metadata_file:
            continue
        items.append(item)

    items.sort(key=lambda item: (item.updated_at, item.slug), reverse=True)
    return items


def save_approved_metadata(folder: Path, metadata: VideoMetadata) -> None:
    """Persist the human-approved metadata back to outbox/<slug>/metadata.json in UTF-8."""
    metadata_path = folder / "metadata.json"
    payload = metadata.model_dump(mode="json")
    metadata_path.write_text(
        json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


def archive_published_folder(
    slug: str,
    receipt: PublishReceipt,
    *,
    outbox_root: Path = OUTBOX_DIR,
    published_root: Path = PUBLISHED_DIR,
) -> Path:
    """Write publish_receipt.json inside outbox/<slug>/ and move the folder to published/."""
    source_dir = resolve_slug_dir(slug, root_dir=outbox_root)
    ensure_published_dir(published_root)

    receipt_path = source_dir / "publish_receipt.json"
    receipt_path.write_text(
        json.dumps(receipt.model_dump(mode="json"), indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    dest_dir = published_root / slug
    if dest_dir.exists():
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        dest_dir = published_root / f"{slug}_{stamp}"
        counter = 1
        while dest_dir.exists():
            dest_dir = published_root / f"{slug}_{stamp}_{counter}"
            counter += 1

    shutil.move(str(source_dir), str(dest_dir))
    return dest_dir


def inspect_published_folder(folder: Path) -> Optional[PublishedItem]:
    """Inspect an archived published/<slug>/ folder and load publish_receipt.json."""
    slug = folder.name
    receipt_file = folder / "publish_receipt.json"
    if not receipt_file.is_file():
        return None

    try:
        raw_receipt = json.loads(receipt_file.read_text(encoding="utf-8"))
        receipt = PublishReceipt.model_validate(raw_receipt)
    except (OSError, json.JSONDecodeError, ValidationError):
        return None

    metadata, _, _, _ = _load_folder_metadata(folder, slug)

    # Resolve video file (prefer exact receipt filename if still present, else scan)
    video_path: Optional[Path] = None
    if receipt.video_file and (folder / receipt.video_file).is_file():
        video_path = folder / receipt.video_file
    else:
        video_path = find_video_file(folder)
    video_size = video_path.stat().st_size if video_path else 0

    # Resolve thumbnail file (prefer exact receipt filename if still present, else scan)
    thumb_path: Optional[Path] = None
    if receipt.thumbnail_file and (folder / receipt.thumbnail_file).is_file():
        thumb_path = folder / receipt.thumbnail_file
    else:
        thumb_path = find_thumbnail_file(folder)

    has_thumbnail = thumb_path is not None
    thumb_size = thumb_path.stat().st_size if thumb_path else 0
    thumb_dims_str: Optional[str] = None
    aspect_ratio: Optional[str] = None
    media_type: MediaAspectType = "unknown"

    if thumb_path:
        dims = _read_image_dimensions(thumb_path)
        if dims:
            thumb_dims_str = f"{dims[0]}x{dims[1]}"
            aspect_ratio, media_type = _classify_aspect(dims[0], dims[1])

    if aspect_ratio is None and video_path:
        v_dims = _read_mp4_dimensions(video_path)
        if v_dims:
            aspect_ratio, media_type = _classify_aspect(v_dims[0], v_dims[1])

    return PublishedItem(
        slug=slug,
        video_id=receipt.video_id,
        studio_url=receipt.studio_url,
        youtube_url=receipt.youtube_url,
        published_at_utc=receipt.published_at_utc,
        title=receipt.title,
        privacy_status=receipt.privacy_status,
        video_file=receipt.video_file,
        thumbnail_file=receipt.thumbnail_file,
        video_size_bytes=video_size,
        video_size_human=format_bytes(video_size),
        has_thumbnail=has_thumbnail,
        thumbnail_size_bytes=thumb_size,
        thumbnail_size_human=format_bytes(thumb_size),
        thumbnail_dimensions=thumb_dims_str,
        aspect_ratio=aspect_ratio,
        media_type=media_type,
        metadata=metadata,
    )


def find_published_thumbnail_file(folder: Path) -> Optional[Path]:
    """Locate the archived thumbnail referenced in publish_receipt.json or folder scan."""
    receipt_file = folder / "publish_receipt.json"
    if receipt_file.is_file():
        try:
            raw = json.loads(receipt_file.read_text(encoding="utf-8"))
            thumb_name = raw.get("thumbnail_file")
            if thumb_name and isinstance(thumb_name, str):
                candidate = (folder / thumb_name).resolve()
                if candidate.parent == folder.resolve() and candidate.is_file():
                    return candidate
        except (OSError, json.JSONDecodeError):
            pass
    return find_thumbnail_file(folder)


def scan_published(published_root: Path = PUBLISHED_DIR) -> list[PublishedItem]:
    """Scan all archived subdirectories inside published/ sorted newest first."""
    ensure_published_dir(published_root)
    items: list[PublishedItem] = []
    if not published_root.exists():
        return items

    for entry in published_root.iterdir():
        if not entry.is_dir() or entry.name.startswith("."):
            continue
        if not SLUG_PATTERN.match(entry.name):
            continue
        parsed = inspect_published_folder(entry)
        if parsed is not None:
            items.append(parsed)

    items.sort(key=lambda item: (item.published_at_utc, item.slug), reverse=True)
    return items
