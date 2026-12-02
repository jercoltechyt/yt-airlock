"""YouTube Data API v3 integration with least-privilege OAuth 2.0 and Shorts thumbnail engine."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import mimetypes
import os
from pathlib import Path
import random
import threading
import time
from typing import Any, Optional

from google.auth.exceptions import RefreshError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import Resource, build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaFileUpload
import httplib2

from app.jobs import JobManager
from app.models import AuthStatusResponse, PublishReceipt, PublishRequest
from app.outbox import (
    BASE_DIR,
    MAX_THUMBNAIL_BYTES,
    OUTBOX_DIR,
    PUBLISHED_DIR,
    archive_published_folder,
    find_thumbnail_file,
    find_video_file,
    format_bytes,
    resolve_slug_dir,
    save_approved_metadata,
)

# ============================================================================
# STRICT OAUTH 2.0 SCOPE LOCK (ZERO DELETE / ZERO CHANNEL MUTATION)
# ============================================================================
SAFE_SCOPES: tuple[str, str] = (
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube.readonly",
)

FORBIDDEN_SCOPES: frozenset[str] = frozenset(
    {
        "https://www.googleapis.com/auth/youtube",
        "https://www.googleapis.com/auth/youtube.force-ssl",
        "https://www.googleapis.com/auth/youtubepartner",
    }
)

CLIENT_SECRETS_FILE = BASE_DIR / "client_secrets.json"
TOKEN_FILE = BASE_DIR / "token.json"

CHUNK_SIZE_BYTES = 5 * 1024 * 1024  # 5 MB resumable chunks
MAX_UPLOAD_RETRIES = 6
RETRIABLE_HTTP_STATUSES = frozenset({500, 502, 503, 504})
PROCESSING_POLL_INTERVAL_SECONDS = int(os.getenv("YT_AIRLOCK_POLL_INTERVAL", "5"))
DEFAULT_PROCESSING_TIMEOUT_SECONDS = int(os.getenv("YT_AIRLOCK_PROCESSING_TIMEOUT", "300"))

_oauth_lock = threading.Lock()


class ScopeSecurityError(RuntimeError):
    """Raised if a token ever attempts to grant destructive YouTube scopes."""


def _verify_safe_scopes(scopes: Optional[list[str] | set[str]]) -> tuple[bool, list[str]]:
    scope_list = sorted(set(scopes or []))
    forbidden_found = [s for s in scope_list if s in FORBIDDEN_SCOPES]
    if forbidden_found:
        return False, scope_list
    return True, scope_list


def _extract_http_error_reason(err: HttpError) -> str:
    try:
        raw = err.content.decode("utf-8", errors="replace")
        parsed = json.loads(raw)
        error_obj = parsed.get("error", {})
        message = error_obj.get("message") or str(err)
        reasons = [
            e.get("reason", "")
            for e in error_obj.get("errors", [])
            if isinstance(e, dict) and e.get("reason")
        ]
        if reasons:
            return f"{message} (reason: {', '.join(reasons)})"
        return str(message)
    except Exception:
        return str(err)


def _save_credentials(creds: Credentials) -> None:
    TOKEN_FILE.write_text(creds.to_json(), encoding="utf-8")


def load_valid_credentials() -> Credentials:
    """Load and automatically refresh token.json while enforcing SAFE_SCOPES."""
    with _oauth_lock:
        if not TOKEN_FILE.is_file():
            raise FileNotFoundError(
                "token.json not found. Connect your Google account from the top bar first."
            )

        token_data = json.loads(TOKEN_FILE.read_text(encoding="utf-8"))
        raw_scopes = token_data.get("scopes") or list(SAFE_SCOPES)
        safe_ok, scope_list = _verify_safe_scopes(raw_scopes)
        if not safe_ok:
            raise ScopeSecurityError(
                f"Security lock tripped: token.json contains forbidden scope(s): {scope_list}. "
                "Delete token.json and re-authenticate with YT Airlock."
            )

        creds = Credentials.from_authorized_user_info(token_data, scopes=list(SAFE_SCOPES))

        if creds and creds.expired and creds.refresh_token:
            try:
                creds.refresh(Request())
                _save_credentials(creds)
            except RefreshError as exc:
                raise RuntimeError(
                    "OAuth token refresh failed (likely 'invalid_grant' caused by Google Cloud's "
                    "7-day 'Testing' publishing status expiration). Click 'Connect Google Account' "
                    "to re-authorize, or set your OAuth Consent Screen to 'In production'. "
                    f"Details: {exc}"
                ) from exc

        if not creds or not creds.valid:
            raise RuntimeError(
                "Stored OAuth token is invalid or missing a refresh token. "
                "Click 'Connect Google Account' to re-authorize."
            )

        return creds


def build_youtube_client(creds: Optional[Credentials] = None) -> Resource:
    active_creds = creds or load_valid_credentials()
    return build("youtube", "v3", credentials=active_creds, cache_discovery=False)


def get_auth_status() -> AuthStatusResponse:
    """Inspect client_secrets.json and token.json without launching a browser."""
    secrets_present = CLIENT_SECRETS_FILE.is_file()
    token_present = TOKEN_FILE.is_file()

    if not secrets_present:
        return AuthStatusResponse(
            client_secrets_present=False,
            token_present=token_present,
            authenticated=False,
            scopes=list(SAFE_SCOPES),
            safe_scopes_verified=True,
            error="Missing client_secrets.json in project root.",
        )

    if not token_present:
        return AuthStatusResponse(
            client_secrets_present=True,
            token_present=False,
            authenticated=False,
            scopes=list(SAFE_SCOPES),
            safe_scopes_verified=True,
        )

    try:
        creds = load_valid_credentials()
        safe_ok, active_scopes = _verify_safe_scopes(creds.scopes or list(SAFE_SCOPES))
        channel_title: Optional[str] = None
        channel_id: Optional[str] = None

        try:
            youtube = build_youtube_client(creds)
            resp = youtube.channels().list(part="snippet", mine=True).execute()
            items = resp.get("items") or []
            if items:
                channel_id = items[0].get("id")
                channel_title = items[0].get("snippet", {}).get("title")
        except Exception:
            # Channel lookup is purely informational; token validity still stands.
            pass

        return AuthStatusResponse(
            client_secrets_present=True,
            token_present=True,
            authenticated=True,
            scopes=active_scopes or list(SAFE_SCOPES),
            safe_scopes_verified=safe_ok,
            channel_title=channel_title,
            channel_id=channel_id,
        )
    except ScopeSecurityError as exc:
        return AuthStatusResponse(
            client_secrets_present=secrets_present,
            token_present=token_present,
            authenticated=False,
            scopes=[],
            safe_scopes_verified=False,
            error=str(exc),
        )
    except Exception as exc:
        return AuthStatusResponse(
            client_secrets_present=secrets_present,
            token_present=token_present,
            authenticated=False,
            scopes=list(SAFE_SCOPES),
            safe_scopes_verified=True,
            error=str(exc),
        )


def run_desktop_oauth_flow() -> AuthStatusResponse:
    """Launch local InstalledAppFlow in the user's browser with strictly SAFE_SCOPES."""
    if not CLIENT_SECRETS_FILE.is_file():
        raise FileNotFoundError(
            "client_secrets.json was not found in the repository root. "
            "Follow the README guide to create Desktop OAuth 2.0 credentials in Google Cloud Console."
        )

    with _oauth_lock:
        flow = InstalledAppFlow.from_client_secrets_file(
            str(CLIENT_SECRETS_FILE),
            scopes=list(SAFE_SCOPES),
        )
        creds = flow.run_local_server(
            port=0,
            access_type="offline",
            prompt="consent",
            open_browser=True,
        )
        safe_ok, granted_scopes = _verify_safe_scopes(creds.scopes)
        if not safe_ok:
            raise ScopeSecurityError(
                f"Refusing to store token with forbidden scopes: {granted_scopes}"
            )
        _save_credentials(creds)

    return get_auth_status()


def _detect_video_mime(video_path: Path) -> str:
    ext = video_path.suffix.lower()
    mapping = {
        ".mp4": "video/mp4",
        ".mov": "video/quicktime",
        ".webm": "video/webm",
    }
    return mapping.get(ext) or mimetypes.guess_type(str(video_path))[0] or "application/octet-stream"


def _detect_thumbnail_mime(thumb_path: Path) -> str:
    ext = thumb_path.suffix.lower()
    if ext == ".png":
        return "image/png"
    if ext in {".jpg", ".jpeg"}:
        return "image/jpeg"
    raise ValueError(f"Unsupported thumbnail extension '{ext}'. Expected .png or .jpg.")


def _close_media_upload(media: Optional[MediaFileUpload]) -> None:
    """Explicitly close MediaFileUpload's underlying file handle to prevent WinError 32 locks on Windows."""
    if media is None:
        return
    fd = getattr(media, "_fd", None)
    if fd is not None and not getattr(fd, "closed", True):
        try:
            fd.close()
        except OSError:
            pass


def _resumable_upload_video(
    youtube: Resource,
    video_path: Path,
    payload: PublishRequest,
    job_id: str,
    jobs: JobManager,
) -> str:
    """Execute videos.insert with 5 MB resumable chunks, live progress, and exponential backoff."""
    # Safety lock: never allow empty/None privacyStatus, and verify publishAt invariant
    privacy_status = payload.privacyStatus or "private"
    if payload.publishAt and privacy_status != "private":
        raise ValueError("Scheduled uploads (publishAt) require privacyStatus == 'private'.")

    status_body: dict[str, Any] = {
        "privacyStatus": privacy_status,
        "selfDeclaredMadeForKids": bool(payload.selfDeclaredMadeForKids),
        "containsSyntheticMedia": bool(payload.containsSyntheticMedia),
    }
    if payload.publishAt:
        status_body["publishAt"] = payload.publishAt

    request_body: dict[str, Any] = {
        "snippet": {
            "title": payload.title,
            "description": payload.description,
            "tags": payload.tags,
            "categoryId": payload.categoryId,
        },
        "status": status_body,
        "paidProductPlacementDetails": {
            "hasPaidProductPlacement": bool(payload.hasPaidProductPlacement),
        },
    }

    mime_type = _detect_video_mime(video_path)
    media = MediaFileUpload(
        str(video_path),
        mimetype=mime_type,
        chunksize=CHUNK_SIZE_BYTES,
        resumable=True,
    )

    insert_request = youtube.videos().insert(
        part="snippet,status,paidProductPlacementDetails",
        body=request_body,
        media_body=media,
        notifySubscribers=bool(payload.notifySubscribers),
    )

    jobs.update(
        job_id,
        status="uploading",
        upload_progress=0.0,
        log_message=(
            f"Starting resumable upload of '{video_path.name}' "
            f"({format_bytes(video_path.stat().st_size)}, 5 MB chunks, privacy={privacy_status})."
        ),
    )

    response: Optional[dict[str, Any]] = None
    retry_attempt = 0

    try:
        while response is None:
            try:
                status, response = insert_request.next_chunk()
                retry_attempt = 0  # Reset backoff counter after a successful chunk
                if status is not None:
                    pct = round(status.progress() * 100.0, 1)
                    jobs.update(job_id, upload_progress=pct)
                    jobs.log(job_id, f"Uploading '{video_path.name}': {pct:.1f}%...")
            except HttpError as exc:
                status_code = getattr(exc.resp, "status", None)
                if status_code in RETRIABLE_HTTP_STATUSES and retry_attempt < MAX_UPLOAD_RETRIES:
                    retry_attempt += 1
                    delay = min(60.0, (2**retry_attempt) + random.uniform(0.1, 1.0))
                    jobs.log(
                        job_id,
                        f"Transient HTTP {status_code} during upload; retry {retry_attempt}/{MAX_UPLOAD_RETRIES} in {delay:.1f}s.",
                    )
                    time.sleep(delay)
                    continue
                reason = _extract_http_error_reason(exc)
                raise RuntimeError(f"YouTube videos.insert failed (HTTP {status_code}): {reason}") from exc
            except (httplib2.HttpLib2Error, OSError, TimeoutError) as exc:
                if retry_attempt < MAX_UPLOAD_RETRIES:
                    retry_attempt += 1
                    delay = min(60.0, (2**retry_attempt) + random.uniform(0.1, 1.0))
                    jobs.log(
                        job_id,
                        f"Network interruption ({type(exc).__name__}); retry {retry_attempt}/{MAX_UPLOAD_RETRIES} in {delay:.1f}s.",
                    )
                    time.sleep(delay)
                    continue
                raise RuntimeError(f"Upload aborted after {MAX_UPLOAD_RETRIES} network retries: {exc}") from exc
    finally:
        _close_media_upload(media)

    video_id = response.get("id")
    if not video_id:
        raise RuntimeError("YouTube videos.insert finished without returning a video ID.")

    jobs.update(
        job_id,
        upload_progress=100.0,
        video_id=video_id,
        studio_url=f"https://studio.youtube.com/video/{video_id}/edit",
        watch_url=f"https://www.youtube.com/watch?v={video_id}",
        log_message=f"Finished uploading '{video_path.name}' (100%). Assigned videoId: {video_id}.",
    )
    return str(video_id)


def _wait_for_youtube_processing(
    youtube: Resource,
    video_id: str,
    timeout_seconds: int,
    job_id: str,
    jobs: JobManager,
) -> None:
    """Poll videos.list(part='processingDetails') every 5s until processingStatus == 'succeeded'."""
    jobs.update(
        job_id,
        status="processing",
        log_message=(
            f"Waiting for YouTube media processing to succeed before setting thumbnail "
            f"(polling every {PROCESSING_POLL_INTERVAL_SECONDS}s, timeout={timeout_seconds}s)..."
        ),
    )

    deadline = time.monotonic() + timeout_seconds
    last_reported_state: Optional[str] = None

    while time.monotonic() < deadline:
        time.sleep(PROCESSING_POLL_INTERVAL_SECONDS)
        try:
            resp = youtube.videos().list(part="processingDetails", id=video_id).execute()
        except HttpError as exc:
            status_code = getattr(exc.resp, "status", None)
            if status_code in RETRIABLE_HTTP_STATUSES:
                jobs.log(job_id, f"Transient HTTP {status_code} while polling processingDetails; continuing...")
                continue
            reason = _extract_http_error_reason(exc)
            raise RuntimeError(
                f"Failed polling videos.list(processingDetails) (HTTP {status_code}): {reason}"
            ) from exc

        items = resp.get("items") or []
        if not items:
            jobs.log(job_id, "Video record not yet indexed in videos.list; waiting...")
            continue

        proc_details = items[0].get("processingDetails") or {}
        proc_status = proc_details.get("processingStatus", "unknown")

        if proc_status != last_reported_state:
            jobs.log(job_id, f"YouTube processingDetails.processingStatus = '{proc_status}'.")
            last_reported_state = proc_status

        if proc_status == "succeeded":
            jobs.log(job_id, "YouTube video processing succeeded.")
            return

        if proc_status in {"failed", "terminated"}:
            failure_reason = proc_details.get("processingFailureReason", "unspecified")
            raise RuntimeError(
                f"YouTube video processing {proc_status} (reason: {failure_reason})."
            )

    raise TimeoutError(
        f"Timed out after {timeout_seconds}s waiting for YouTube processingStatus == 'succeeded' "
        f"(video ID: {video_id}). The video was uploaded safely; you can inspect it in YouTube Studio."
    )


def _apply_custom_thumbnail(
    youtube: Resource,
    video_id: str,
    thumbnail_path: Path,
    job_id: str,
    jobs: JobManager,
) -> None:
    """Upload custom thumbnail once YouTube processing has succeeded."""
    thumb_size = thumbnail_path.stat().st_size
    if thumb_size <= 0:
        raise ValueError(f"Thumbnail '{thumbnail_path.name}' is empty (0 bytes).")
    if thumb_size > MAX_THUMBNAIL_BYTES:
        raise ValueError(
            f"Thumbnail '{thumbnail_path.name}' ({format_bytes(thumb_size)}) exceeds the 50 MB limit."
        )

    mime_type = _detect_thumbnail_mime(thumbnail_path)
    jobs.update(
        job_id,
        status="setting_thumbnail",
        log_message=f"Applying custom thumbnail '{thumbnail_path.name}' ({format_bytes(thumb_size)})...",
    )

    use_resumable = thumb_size > CHUNK_SIZE_BYTES
    media = MediaFileUpload(
        str(thumbnail_path),
        mimetype=mime_type,
        chunksize=CHUNK_SIZE_BYTES if use_resumable else -1,
        resumable=use_resumable,
    )

    try:
        req = youtube.thumbnails().set(videoId=video_id, media_body=media)
        if use_resumable:
            resp = None
            while resp is None:
                _, resp = req.next_chunk()
        else:
            req.execute()
    except HttpError as exc:
        status_code = getattr(exc.resp, "status", None)
        reason = _extract_http_error_reason(exc)
        if status_code == 403:
            raise RuntimeError(
                "Video uploaded safely, but thumbnails.set returned HTTP 403 Forbidden: "
                "Your YouTube channel requires Phone Verification ('Intermediate features') in "
                "YouTube Studio -> Settings -> Channel -> Feature eligibility before custom "
                f"thumbnails can be set via the API. ({reason})"
            ) from exc
        raise RuntimeError(
            f"Video uploaded safely, but thumbnails.set failed (HTTP {status_code}): {reason}"
        ) from exc
    finally:
        _close_media_upload(media)

    jobs.update(
        job_id,
        thumbnail_applied=True,
        log_message=f"Custom thumbnail '{thumbnail_path.name}' applied successfully via thumbnails.set.",
    )


def execute_publish_job(
    job_id: str,
    slug: str,
    payload: PublishRequest,
    jobs: JobManager,
    outbox_root: Path = OUTBOX_DIR,
    published_root: Path = PUBLISHED_DIR,
) -> None:
    """Full background pipeline: validate files -> save approved metadata -> upload -> poll -> thumbnail -> archive."""
    try:
        folder = resolve_slug_dir(slug, root_dir=outbox_root)
        video_path = find_video_file(folder)
        if not video_path or video_path.stat().st_size <= 0:
            raise FileNotFoundError(
                f"No non-empty video file (.mp4/.mov/.webm) found in outbox/{slug}."
            )

        thumb_path = find_thumbnail_file(folder)
        if thumb_path:
            thumb_size = thumb_path.stat().st_size
            if thumb_size > MAX_THUMBNAIL_BYTES:
                raise ValueError(
                    f"Thumbnail '{thumb_path.name}' ({format_bytes(thumb_size)}) exceeds maximum allowed 50 MB."
                )
            _detect_thumbnail_mime(thumb_path)

        video_filename = video_path.name
        thumb_filename = thumb_path.name if thumb_path else None
        jobs.log(
            job_id,
            f"Detected video '{video_filename}'"
            + (f" and thumbnail '{thumb_filename}'." if thumb_filename else " (no custom thumbnail)."),
        )

        # Persist human-reviewed metadata back to outbox/<slug>/metadata.json
        save_approved_metadata(folder, payload)
        jobs.log(job_id, "Saved human-approved metadata to metadata.json.")

        creds = load_valid_credentials()
        youtube = build_youtube_client(creds)

        video_id = _resumable_upload_video(youtube, video_path, payload, job_id, jobs)

        if thumb_path:
            timeout_sec = payload.processingTimeoutSeconds or DEFAULT_PROCESSING_TIMEOUT_SECONDS
            _wait_for_youtube_processing(youtube, video_id, timeout_sec, job_id, jobs)
            _apply_custom_thumbnail(youtube, video_id, thumb_path, job_id, jobs)
        else:
            jobs.log(
                job_id,
                "No custom thumbnail detected in folder; skipping processing poll and thumbnails.set.",
            )

        studio_url = f"https://studio.youtube.com/video/{video_id}/edit"
        youtube_url = f"https://www.youtube.com/watch?v={video_id}"
        published_at_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        receipt = PublishReceipt(
            video_id=video_id,
            studio_url=studio_url,
            youtube_url=youtube_url,
            published_at_utc=published_at_utc,
            title=payload.title,
            privacy_status=payload.privacyStatus,
            video_file=video_filename,
            thumbnail_file=thumb_filename,
        )

        archived_slug: Optional[str] = None
        try:
            dest_dir = archive_published_folder(
                slug,
                receipt,
                outbox_root=outbox_root,
                published_root=published_root,
            )
            archived_slug = dest_dir.name
            jobs.log(
                job_id,
                f"Wrote publish_receipt.json and archived bundle to published/{archived_slug}/.",
            )
        except Exception as archive_exc:
            jobs.log(
                job_id,
                f"WARNING: Video is live ({video_id}), but archiving to published/ failed: {archive_exc}",
            )

        jobs.update(
            job_id,
            status="completed",
            archived_slug=archived_slug,
            log_message=f"Publish pipeline completed. Review in YouTube Studio: {studio_url}",
        )
    except Exception as exc:
        jobs.update(
            job_id,
            status="failed",
            error=str(exc),
            log_message=f"ERROR: {exc}",
        )
