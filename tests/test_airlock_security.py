"""Automated security and November 2026 YouTube API compliance tests for YT Airlock."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from pydantic import ValidationError

from app.models import PublishReceipt, VideoMetadata
from app.outbox import archive_published_folder, inspect_outbox_folder, resolve_slug_dir
from app.youtube import FORBIDDEN_SCOPES, SAFE_SCOPES, ScopeSecurityError, load_valid_credentials
import app.youtube as yt_mod


class TestAirlockSecurityAndCompliance(unittest.TestCase):
    def test_least_privilege_scopes_block_delete_scopes(self) -> None:
        self.assertEqual(
            set(SAFE_SCOPES),
            {
                "https://www.googleapis.com/auth/youtube.upload",
                "https://www.googleapis.com/auth/youtube.readonly",
            },
        )
        for bad in (
            "https://www.googleapis.com/auth/youtube",
            "https://www.googleapis.com/auth/youtube.force-ssl",
            "https://www.googleapis.com/auth/youtubepartner",
        ):
            self.assertIn(bad, FORBIDDEN_SCOPES)

    def test_runtime_token_inspector_rejects_broad_mcp_token(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_token = Path(tmp) / "token.json"
            fake_token.write_text(
                json.dumps(
                    {
                        "token": "redacted",
                        "refresh_token": "redacted",
                        "scopes": ["https://www.googleapis.com/auth/youtube.force-ssl"],
                    }
                ),
                encoding="utf-8",
            )
            orig = yt_mod.TOKEN_FILE
            try:
                yt_mod.TOKEN_FILE = fake_token
                with self.assertRaises(ScopeSecurityError):
                    load_valid_credentials()
            finally:
                yt_mod.TOKEN_FILE = orig

    def test_omitted_privacy_status_never_leaks_public(self) -> None:
        # YouTube Data API v3 defaults omitted status.privacyStatus to 'public'.
        meta_missing = VideoMetadata.model_validate({"title": "Test Upload"})
        self.assertEqual(meta_missing.privacyStatus, "private")

        meta_blank = VideoMetadata.model_validate({"title": "Test Upload", "privacyStatus": "   "})
        self.assertEqual(meta_blank.privacyStatus, "private")

    def test_november_2026_explicit_boolean_declarations(self) -> None:
        meta = VideoMetadata.model_validate({"title": "Nov 2026 Check"})
        dumped = meta.model_dump(mode="json")
        self.assertIs(dumped["hasPaidProductPlacement"], False)
        self.assertIs(dumped["selfDeclaredMadeForKids"], False)
        self.assertIs(dumped["containsSyntheticMedia"], False)
        self.assertIs(dumped["notifySubscribers"], True)

    def test_scheduled_upload_requires_private_status(self) -> None:
        with self.assertRaises(ValidationError):
            VideoMetadata.model_validate(
                {
                    "title": "Bad Schedule",
                    "privacyStatus": "public",
                    "publishAt": "2026-12-20T15:17:00Z",
                }
            )

        valid_sched = VideoMetadata.model_validate(
            {
                "title": "Good Schedule",
                "privacyStatus": "private",
                "publishAt": "2026-12-20T10:17:00-05:00",
            }
        )
        self.assertEqual(valid_sched.publishAt, "2026-12-20T15:17:00Z")

    def test_slug_traversal_protection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with self.assertRaises(ValueError):
                resolve_slug_dir("../outside", root_dir=root)

    def test_stage_to_outbox_and_archive_flow(self) -> None:
        repo_root = Path(__file__).resolve().parents[1]
        helper = repo_root / ".agents" / "skills" / "yt-airlock" / "scripts" / "stage_to_outbox.py"

        with tempfile.TemporaryDirectory() as tmp:
            airlock_dir = Path(tmp)
            (airlock_dir / "outbox").mkdir()
            (airlock_dir / "published").mkdir()

            src_video = airlock_dir / "sample.mp4"
            src_video.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 128)

            # Minimal valid 16x9 PNG header (1280x720)
            png_1280x720 = (
                b"\x89PNG\r\n\x1a\n"
                b"\x00\x00\x00\rIHDR"
                b"\x00\x00\x05\x00\x00\x00\x02\xd0"
                b"\x08\x02\x00\x00\x00\x00\x00\x00\x00"
            )
            src_thumb = airlock_dir / "cover.png"
            src_thumb.write_bytes(png_1280x720)

            meta_arg = json.dumps(
                {
                    "title": "Agent Upload <Draft>",
                    "description": "0:00 Intro <tag>",
                    "tags": ["ai", "youtube"],
                    "categoryId": "28",
                }
            )

            proc = subprocess.run(
                [
                    sys.executable,
                    str(helper),
                    "--airlock-root",
                    str(airlock_dir),
                    "--slug",
                    "demo_bundle",
                    "--video",
                    str(src_video),
                    "--thumbnail",
                    str(src_thumb),
                    "--metadata-json",
                    meta_arg,
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            result = json.loads(proc.stdout)
            self.assertEqual(result["status"], "staged")
            self.assertEqual(result["privacyStatus"], "private")

            inspected = inspect_outbox_folder(airlock_dir / "outbox" / "demo_bundle")
            self.assertTrue(inspected.ready_to_publish)
            self.assertEqual(inspected.aspect_ratio, "16:9")
            # Angle brackets sanitized so YouTube Data API v3 never throws invalidTitle
            self.assertNotIn("<", inspected.metadata.title)
            self.assertNotIn(">", inspected.metadata.description)

            receipt = PublishReceipt(
                video_id="dQw4w9WgXcQ",
                studio_url="https://studio.youtube.com/video/dQw4w9WgXcQ/edit",
                youtube_url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                published_at_utc="2026-12-01T18:00:00Z",
                title=inspected.metadata.title,
                privacy_status="private",
                video_file="sample.mp4",
                thumbnail_file="cover.png",
            )
            archived = archive_published_folder(
                "demo_bundle",
                receipt,
                outbox_root=airlock_dir / "outbox",
                published_root=airlock_dir / "published",
            )
            self.assertTrue((archived / "publish_receipt.json").is_file())
            self.assertFalse((airlock_dir / "outbox" / "demo_bundle").exists())


if __name__ == "__main__":
    unittest.main()
