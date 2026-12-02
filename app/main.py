"""FastAPI entry point, decoupled REST API (/api/*), and static editorial UI mount."""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import AsyncIterator

from fastapi import BackgroundTasks, FastAPI, HTTPException, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from app import __version__
from app.jobs import job_manager
from app.models import (
    AuthStatusResponse,
    JobStatus,
    OutboxItem,
    PublishAcceptedResponse,
    PublishedItem,
    PublishRequest,
)
from app.outbox import (
    BASE_DIR,
    MAX_THUMBNAIL_BYTES,
    OUTBOX_DIR,
    PUBLISHED_DIR,
    ensure_outbox_dir,
    ensure_published_dir,
    find_published_thumbnail_file,
    find_thumbnail_file,
    find_video_file,
    format_bytes,
    inspect_outbox_folder,
    inspect_published_folder,
    resolve_slug_dir,
    scan_outbox,
    scan_published,
)
from app.youtube import (
    ScopeSecurityError,
    execute_publish_job,
    get_auth_status,
    load_valid_credentials,
    run_desktop_oauth_flow,
)

STATIC_DIR = BASE_DIR / "static"


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    ensure_outbox_dir()
    ensure_published_dir()
    STATIC_DIR.mkdir(parents=True, exist_ok=True)
    yield


app = FastAPI(
    title="YT Airlock API",
    description=(
        "Local Human-in-the-Loop airlock bridging AI agents and YouTube Data API v3 "
        "with strict least-privilege OAuth scopes (upload + readonly, zero delete)."
    ),
    version=__version__,
    lifespan=lifespan,
)

# Decoupled CORS policy so a local Next.js / Vite frontend can consume /api/* directly
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:3000",
        "http://127.0.0.1:3000",
        "http://localhost:8000",
        "http://127.0.0.1:8000",
    ],
    allow_credentials=False,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["*"],
)


# ============================================================================
# REST API ENDPOINTS (/api/*)
# ============================================================================


@app.get("/api/auth/status", response_model=AuthStatusResponse, tags=["auth"])
def api_auth_status() -> AuthStatusResponse:
    """Check whether client_secrets.json exists and token.json holds valid safe scopes."""
    return get_auth_status()


@app.post("/api/auth/connect", response_model=AuthStatusResponse, tags=["auth"])
def api_auth_connect() -> AuthStatusResponse:
    """Trigger the local Desktop OAuth 2.0 browser flow using strictly safe scopes."""
    try:
        return run_desktop_oauth_flow()
    except FileNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except ScopeSecurityError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"OAuth authorization flow failed: {exc}",
        ) from exc


@app.get("/api/outbox", response_model=list[OutboxItem], tags=["outbox"])
def api_list_outbox() -> list[OutboxItem]:
    """Scan outbox/ and return every detected video folder with metadata and media info."""
    return scan_outbox()


@app.get("/api/outbox/{slug}", response_model=OutboxItem, tags=["outbox"])
def api_get_outbox_item(slug: str) -> OutboxItem:
    """Inspect a single outbox/<slug>/ folder."""
    try:
        folder = resolve_slug_dir(slug, root_dir=OUTBOX_DIR)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    return inspect_outbox_folder(folder)


@app.get("/api/outbox/{slug}/thumbnail", tags=["outbox"])
def api_get_outbox_thumbnail(slug: str) -> FileResponse:
    """Serve the cover thumbnail image for live UI preview."""
    try:
        folder = resolve_slug_dir(slug, root_dir=OUTBOX_DIR)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc

    thumb_path = find_thumbnail_file(folder)
    if not thumb_path:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"No valid thumbnail (.png/.jpg/.jpeg) found in outbox/{slug}.",
        )

    ext = thumb_path.suffix.lower()
    media_type = "image/png" if ext == ".png" else "image/jpeg"
    return FileResponse(
        path=thumb_path,
        media_type=media_type,
        headers={"Cache-Control": "no-store, max-age=0"},
    )


@app.get("/api/published", response_model=list[PublishedItem], tags=["published"])
def api_list_published() -> list[PublishedItem]:
    """List archived folders in published/ sorted newest to oldest from publish_receipt.json."""
    return scan_published()


@app.get("/api/published/{slug}", response_model=PublishedItem, tags=["published"])
def api_get_published_item(slug: str) -> PublishedItem:
    """Inspect a single archived published/<slug>/ folder."""
    try:
        folder = resolve_slug_dir(slug, root_dir=PUBLISHED_DIR)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc

    item = inspect_published_folder(folder)
    if item is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"publish_receipt.json missing or invalid in published/{slug}.",
        )
    return item


@app.get("/api/published/{slug}/thumbnail", tags=["published"])
def api_get_published_thumbnail(slug: str) -> FileResponse:
    """Serve the archived thumbnail image from published/<slug>/ for history preview."""
    try:
        folder = resolve_slug_dir(slug, root_dir=PUBLISHED_DIR)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc

    thumb_path = find_published_thumbnail_file(folder)
    if not thumb_path:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"No archived thumbnail found in published/{slug}.",
        )

    ext = thumb_path.suffix.lower()
    media_type = "image/png" if ext == ".png" else "image/jpeg"
    return FileResponse(
        path=thumb_path,
        media_type=media_type,
        headers={"Cache-Control": "no-store, max-age=0"},
    )


@app.post(
    "/api/publish/{slug}",
    response_model=PublishAcceptedResponse,
    status_code=status.HTTP_202_ACCEPTED,
    tags=["publish"],
)
def api_publish_item(
    slug: str,
    payload: PublishRequest,
    background_tasks: BackgroundTasks,
) -> PublishAcceptedResponse:
    """Validate outbox assets + OAuth readiness and launch the asynchronous publish job."""
    try:
        folder = resolve_slug_dir(slug, root_dir=OUTBOX_DIR)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc

    video_path = find_video_file(folder)
    if not video_path or video_path.stat().st_size <= 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Cannot publish '{slug}': missing or empty video file (.mp4/.mov/.webm).",
        )

    thumb_path = find_thumbnail_file(folder)
    if thumb_path:
        thumb_size = thumb_path.stat().st_size
        if thumb_size <= 0 or thumb_size > MAX_THUMBNAIL_BYTES:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    f"Cannot publish '{slug}': thumbnail '{thumb_path.name}' "
                    f"({format_bytes(thumb_size)}) must be non-empty and <= 50 MB."
                ),
            )

    # Verify OAuth token before creating a job so auth errors fail fast with HTTP 401
    try:
        load_valid_credentials()
    except FileNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=str(exc)) from exc
    except ScopeSecurityError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=str(exc)) from exc

    try:
        job = job_manager.create_job(slug, has_thumbnail=thumb_path is not None)
    except RuntimeError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    background_tasks.add_task(execute_publish_job, job.job_id, slug, payload, job_manager)
    return PublishAcceptedResponse(job_id=job.job_id, slug=slug, status=job.status)


@app.get("/api/jobs", response_model=list[JobStatus], tags=["jobs"])
def api_list_jobs() -> list[JobStatus]:
    """List all jobs tracked in memory during the current server session."""
    return job_manager.list_jobs()


@app.get("/api/jobs/{job_id}", response_model=JobStatus, tags=["jobs"])
def api_get_job(job_id: str) -> JobStatus:
    """Return real-time upload, processing, thumbnail, and Studio URL state for a job."""
    job = job_manager.get_job(job_id)
    if not job:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Job '{job_id}' was not found.",
        )
    return job


# ============================================================================
# STATIC FRONTEND MOUNT
# ============================================================================

app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/", include_in_schema=False)
def serve_index() -> FileResponse:
    index_file = STATIC_DIR / "index.html"
    if not index_file.is_file():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="static/index.html missing.")
    return FileResponse(path=index_file, media_type="text/html; charset=utf-8")
