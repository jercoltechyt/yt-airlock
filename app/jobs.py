"""Thread-safe in-memory manager for asynchronous YouTube publishing jobs."""

from __future__ import annotations

from datetime import datetime, timezone
import threading
from typing import Optional
import uuid

from app.models import JobState, JobStatus


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _log_prefix() -> str:
    return datetime.now(timezone.utc).strftime("%H:%M:%S UTC")


class JobManager:
    """Tracks live upload, processing, and thumbnail application progress in memory."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._jobs: dict[str, JobStatus] = {}
        self._active_by_slug: dict[str, str] = {}

    def get_active_job_for_slug(self, slug: str) -> Optional[JobStatus]:
        with self._lock:
            job_id = self._active_by_slug.get(slug)
            if not job_id:
                return None
            job = self._jobs.get(job_id)
            if job and job.status in {"queued", "uploading", "processing", "setting_thumbnail"}:
                return job.model_copy(deep=True)
            self._active_by_slug.pop(slug, None)
            return None

    def create_job(self, slug: str, *, has_thumbnail: bool) -> JobStatus:
        with self._lock:
            existing_id = self._active_by_slug.get(slug)
            if existing_id and existing_id in self._jobs:
                existing = self._jobs[existing_id]
                if existing.status in {"queued", "uploading", "processing", "setting_thumbnail"}:
                    raise RuntimeError(
                        f"An active publish job ({existing_id}) is already running for '{slug}'."
                    )

            now = _utc_now_iso()
            job_id = uuid.uuid4().hex[:12]
            job = JobStatus(
                job_id=job_id,
                slug=slug,
                status="queued",
                upload_progress=0.0,
                has_thumbnail=has_thumbnail,
                thumbnail_applied=False,
                logs=[f"[{_log_prefix()}] Job {job_id} queued for outbox/{slug}."],
                created_at=now,
                updated_at=now,
            )
            self._jobs[job_id] = job
            self._active_by_slug[slug] = job_id
            return job.model_copy(deep=True)

    def get_job(self, job_id: str) -> Optional[JobStatus]:
        with self._lock:
            job = self._jobs.get(job_id)
            return job.model_copy(deep=True) if job else None

    def list_jobs(self) -> list[JobStatus]:
        with self._lock:
            return [
                job.model_copy(deep=True)
                for job in sorted(
                    self._jobs.values(),
                    key=lambda item: item.created_at,
                    reverse=True,
                )
            ]

    def log(self, job_id: str, message: str) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            if not job:
                return
            job.logs.append(f"[{_log_prefix()}] {message}")
            job.updated_at = _utc_now_iso()

    def update(
        self,
        job_id: str,
        *,
        status: Optional[JobState] = None,
        archived_slug: Optional[str] = None,
        upload_progress: Optional[float] = None,
        thumbnail_applied: Optional[bool] = None,
        video_id: Optional[str] = None,
        studio_url: Optional[str] = None,
        watch_url: Optional[str] = None,
        error: Optional[str] = None,
        log_message: Optional[str] = None,
    ) -> Optional[JobStatus]:
        with self._lock:
            job = self._jobs.get(job_id)
            if not job:
                return None

            if status is not None:
                job.status = status
                if status in {"completed", "failed"}:
                    if self._active_by_slug.get(job.slug) == job_id:
                        self._active_by_slug.pop(job.slug, None)

            if archived_slug is not None:
                job.archived_slug = archived_slug
            if upload_progress is not None:
                job.upload_progress = max(0.0, min(100.0, round(upload_progress, 1)))
            if thumbnail_applied is not None:
                job.thumbnail_applied = thumbnail_applied
            if video_id is not None:
                job.video_id = video_id
            if studio_url is not None:
                job.studio_url = studio_url
            if watch_url is not None:
                job.watch_url = watch_url
            if error is not None:
                job.error = error
            if log_message:
                job.logs.append(f"[{_log_prefix()}] {log_message}")

            job.updated_at = _utc_now_iso()
            return job.model_copy(deep=True)


job_manager = JobManager()
