#!/usr/bin/env python3
"""Deterministic helper for AI agents to stage and validate a YT Airlock outbox bundle."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil
import sys
from typing import Any

VIDEO_EXTENSIONS = {".mp4", ".mov", ".webm"}
THUMBNAIL_EXTENSIONS = {".png", ".jpg", ".jpeg"}
MAX_THUMBNAIL_BYTES = 50 * 1024 * 1024  # 50 MB
SLUG_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def resolve_airlock_root(explicit: str | None) -> Path:
    candidates: list[Path] = []
    if explicit:
        candidates.append(Path(explicit).expanduser())
    if os.getenv("YT_AIRLOCK_ROOT"):
        candidates.append(Path(os.environ["YT_AIRLOCK_ROOT"]).expanduser())

    # Relative to this script (.agents/skills/yt-airlock/scripts/stage_to_outbox.py -> repo root)
    script_repo_root = Path(__file__).resolve().parents[4]
    candidates.extend(
        [
            Path.cwd(),
            script_repo_root,
            Path.cwd().parent / "yt_airlock",
            Path.home() / "Documents" / "yt_airlock",
            Path.home() / "yt_airlock",
            Path.home() / "projects" / "yt_airlock",
        ]
    )

    for candidate in candidates:
        resolved = candidate.resolve()
        if (resolved / "app" / "outbox.py").is_file() or (resolved / "outbox").is_dir():
            return resolved

    raise FileNotFoundError(
        "Could not automatically locate yt_airlock root. Pass --airlock-root <path> or set YT_AIRLOCK_ROOT."
    )


def sanitize_youtube_text(text: str) -> str:
    """Replace literal '<' and '>' which YouTube Data API v3 rejects in titles/descriptions."""
    return text.replace("<", "‹").replace(">", "›")


def build_validated_metadata(raw: dict[str, Any]) -> dict[str, Any]:
    title = sanitize_youtube_text(str(raw.get("title") or "").strip())
    if not title:
        raise ValueError("metadata.title cannot be empty.")
    if len(title) > 100:
        raise ValueError(f"metadata.title exceeds 100 characters ({len(title)} chars).")

    description = sanitize_youtube_text(str(raw.get("description") or ""))
    if len(description) > 5000:
        raise ValueError(f"metadata.description exceeds 5000 characters ({len(description)} chars).")

    raw_tags = raw.get("tags") or []
    if isinstance(raw_tags, str):
        tags = [t.strip() for t in raw_tags.split(",") if t.strip()]
    elif isinstance(raw_tags, list):
        tags = [str(t).strip() for t in raw_tags if str(t).strip()]
    else:
        raise ValueError("metadata.tags must be a list of strings or a comma-separated string.")

    category_id = str(raw.get("categoryId") or "28").strip()
    if not category_id.isdigit():
        raise ValueError(f"metadata.categoryId must be numeric, got '{category_id}'.")

    privacy = str(raw.get("privacyStatus") or "private").strip().lower()
    if privacy not in {"private", "unlisted", "public"}:
        raise ValueError("metadata.privacyStatus must be 'private', 'unlisted', or 'public'.")

    publish_at_raw = raw.get("publishAt")
    publish_at: str | None = None
    if publish_at_raw not in (None, ""):
        iso_str = str(publish_at_raw).strip()
        candidate = iso_str[:-1] + "+00:00" if iso_str.endswith(("Z", "z")) else iso_str
        parsed = datetime.fromisoformat(candidate)
        if parsed.tzinfo is None:
            raise ValueError("metadata.publishAt must include an explicit timezone or 'Z'.")
        publish_at = parsed.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        if privacy != "private":
            raise ValueError("When publishAt is set, privacyStatus must be 'private'.")

    return {
        "title": title,
        "description": description,
        "tags": tags,
        "categoryId": category_id,
        "privacyStatus": privacy,
        "publishAt": publish_at,
        "notifySubscribers": bool(raw.get("notifySubscribers", True)),
        "selfDeclaredMadeForKids": bool(raw.get("selfDeclaredMadeForKids", False)),
        "hasPaidProductPlacement": bool(raw.get("hasPaidProductPlacement", False)),
        "containsSyntheticMedia": bool(raw.get("containsSyntheticMedia", False)),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Stage a video bundle into YT Airlock outbox/.")
    parser.add_argument("--airlock-root", help="Path to local yt_airlock repository.")
    parser.add_argument("--slug", required=True, help="Target subfolder name inside outbox/<slug>/.")
    parser.add_argument("--video", required=True, help="Path to source video (.mp4, .mov, .webm).")
    parser.add_argument("--thumbnail", help="Optional path to cover image (.png, .jpg, .jpeg <= 50 MB).")
    parser.add_argument("--metadata-file", help="Path to a source metadata JSON file.")
    parser.add_argument("--metadata-json", help="Inline JSON string for metadata.")
    args = parser.parse_args()

    if not SLUG_PATTERN.match(args.slug) or ".." in args.slug:
        print(f"ERROR: Invalid slug '{args.slug}'.", file=sys.stderr)
        return 1

    video_src = Path(args.video).expanduser().resolve()
    if not video_src.is_file() or video_src.suffix.lower() not in VIDEO_EXTENSIONS:
        print(f"ERROR: Video '{video_src}' must be an existing .mp4, .mov, or .webm file.", file=sys.stderr)
        return 1
    if video_src.stat().st_size <= 0:
        print(f"ERROR: Video '{video_src.name}' is empty (0 bytes).", file=sys.stderr)
        return 1

    thumb_src: Path | None = None
    if args.thumbnail:
        thumb_src = Path(args.thumbnail).expanduser().resolve()
        if not thumb_src.is_file() or thumb_src.suffix.lower() not in THUMBNAIL_EXTENSIONS:
            print(f"ERROR: Thumbnail '{thumb_src}' must be an existing .png, .jpg, or .jpeg file.", file=sys.stderr)
            return 1
        t_size = thumb_src.stat().st_size
        if t_size <= 0 or t_size > MAX_THUMBNAIL_BYTES:
            print(f"ERROR: Thumbnail '{thumb_src.name}' must be > 0 B and <= 50 MB.", file=sys.stderr)
            return 1

    if args.metadata_file:
        raw_meta = json.loads(Path(args.metadata_file).expanduser().read_text(encoding="utf-8"))
    elif args.metadata_json:
        raw_meta = json.loads(args.metadata_json)
    else:
        print("ERROR: Provide either --metadata-file or --metadata-json.", file=sys.stderr)
        return 1

    validated_meta = build_validated_metadata(raw_meta)
    airlock_root = resolve_airlock_root(args.airlock_root)
    target_dir = (airlock_root / "outbox" / args.slug).resolve()
    target_dir.mkdir(parents=True, exist_ok=True)

    dest_video = target_dir / video_src.name
    if video_src != dest_video:
        shutil.copy2(video_src, dest_video)

    dest_thumb: Path | None = None
    if thumb_src:
        dest_thumb = target_dir / thumb_src.name
        if thumb_src != dest_thumb:
            shutil.copy2(thumb_src, dest_thumb)

    meta_out = target_dir / "metadata.json"
    meta_out.write_text(
        json.dumps(validated_meta, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    summary = {
        "status": "staged",
        "bundle_dir": str(target_dir),
        "video_file": dest_video.name,
        "thumbnail_file": dest_thumb.name if dest_thumb else None,
        "privacyStatus": validated_meta["privacyStatus"],
        "review_url": "http://localhost:8000",
    }
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
