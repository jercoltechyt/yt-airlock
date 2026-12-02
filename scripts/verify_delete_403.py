#!/usr/bin/env python3
"""Verify YT Airlock's zero-delete OAuth 2.0 scope lock (offline & live API proof).

Modes:
  --offline  Deterministic local check ($0, zero network calls) verifying SAFE_SCOPES,
             ScopeSecurityError on broad YouTube scopes, and Nov 2026 metadata defaults.
  --live     Loads the local token.json (without printing any token or secret values) and
             attempts a real YouTube Data API v3 `videos.delete` call against a harmless
             non-existent probe ID to prove Google rejects deletion server-side with
             HTTP 403 Forbidden (insufficientPermissions).
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import sys
import tempfile

# Ensure repo root is importable when executed as `python scripts/verify_delete_403.py`
REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from googleapiclient.errors import HttpError

from app.models import VideoMetadata
from app.youtube import (
    FORBIDDEN_SCOPES,
    SAFE_SCOPES,
    ScopeSecurityError,
    _extract_http_error_reason,
    _verify_safe_scopes,
    build_youtube_client,
    load_valid_credentials,
)

# ANSI palette aligned with clean engineering terminal output
BLUE = "\033[38;2;61;123;255m"
RED = "\033[38;2;222;124;114m"
SILVER = "\033[38;2;226;232;240m"
GRAY = "\033[38;2;143;156;174m"
BOLD = "\033[1m"
RESET = "\033[0m"


def run_offline_checks() -> int:
    print(f"{BOLD}{SILVER}=== YT AIRLOCK SECURITY & NOV 2026 API COMPLIANCE AUDIT (OFFLINE) ==={RESET}\n")

    # 1. Verify least-privilege scope allowlist
    safe_ok, active = _verify_safe_scopes(list(SAFE_SCOPES))
    assert safe_ok is True, "SAFE_SCOPES failed validation"
    print(f"{BLUE}[PASS]{RESET} Least-privilege scopes verified:")
    for scope in active:
        print(f"       {GRAY}-{RESET} {scope}")

    # 2. Verify broad MCP/script scopes are rejected at runtime
    for bad_scope in sorted(FORBIDDEN_SCOPES):
        ok, _ = _verify_safe_scopes([SAFE_SCOPES[0], bad_scope])
        assert ok is False, f"Forbidden scope {bad_scope} was not blocked"
    print(f"{BLUE}[PASS]{RESET} Broad destructive scopes blocked ({len(FORBIDDEN_SCOPES)}/3 rejected): youtube, youtube.force-ssl, youtubepartner")

    # 3. Verify privacyStatus omission lock (YouTube API v3 defaults omitted privacyStatus to 'public')
    meta_omitted = VideoMetadata.model_validate({"title": "Agent Draft Check"})
    assert meta_omitted.privacyStatus == "private"
    assert meta_omitted.hasPaidProductPlacement is False
    assert meta_omitted.selfDeclaredMadeForKids is False
    assert meta_omitted.containsSyntheticMedia is False
    print(f"{BLUE}[PASS]{RESET} Safety defaults locked: privacyStatus='private', hasPaidProductPlacement=False (Nov 16, 2026 rule)")

    print(f"\n{BOLD}{BLUE}RESULT: ALL OFFLINE SECURITY GUARANTEES VERIFIED (0 ERRORS){RESET}")
    return 0


def run_live_delete_probe(probe_id: str, token_file: Path | None) -> int:
    print(f"{BOLD}{SILVER}=== YT AIRLOCK LIVE ZERO-DELETE PROOF (YOUTUBE DATA API v3) ==={RESET}\n")

    import app.youtube as yt_mod

    original_token_file = yt_mod.TOKEN_FILE
    env_token = os.getenv("YT_AIRLOCK_TOKEN_FILE")
    resolved_override = token_file or (Path(env_token) if env_token else None)
    try:
        if resolved_override is not None:
            yt_mod.TOKEN_FILE = resolved_override.expanduser().resolve()

        creds = load_valid_credentials()
        granted_scopes = sorted(set(creds.scopes or list(SAFE_SCOPES)))
        print(f"{SILVER}1. Loaded local OAuth 2.0 token (credentials redacted){RESET}")
        for s in granted_scopes:
            short_name = s.rsplit("/", 1)[-1]
            print(f"   {BLUE}ALLOWED SCOPE:{RESET} {short_name}  {GRAY}({s}){RESET}")

        youtube = build_youtube_client(creds)
        print(f"\n{SILVER}2. Attempting destructive API call:{RESET} youtube.videos().delete(id='{probe_id}')")

        try:
            youtube.videos().delete(id=probe_id).execute()
        except HttpError as exc:
            status_code = getattr(exc.resp, "status", None)
            reason = _extract_http_error_reason(exc)
            if status_code == 403:
                print(f"\n{BOLD}{RED}[BLOCKED BY GOOGLE SERVER] HTTP 403 FORBIDDEN{RESET}")
                print(f"{RED}Details:{RESET} {reason}")
                print(
                    f"\n{BOLD}{BLUE}VERIFIED:{RESET} Even if a script or agent tried to call videos.delete, "
                    "Google rejects the token server-side (zero delete permission)."
                )
                return 0

            print(f"\n{RED}[UNEXPECTED HTTP {status_code}]{RESET} {reason}", file=sys.stderr)
            return 1

        print(
            f"\n{RED}[SECURITY FAILURE]{RESET} videos.delete did not return HTTP 403! Revoke this token immediately.",
            file=sys.stderr,
        )
        return 2
    except (FileNotFoundError, ScopeSecurityError, RuntimeError) as exc:
        print(f"{RED}[AUTH CHECK]{RESET} {exc}", file=sys.stderr)
        return 1
    finally:
        yt_mod.TOKEN_FILE = original_token_file


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Verify YT Airlock least-privilege scopes and server-side HTTP 403 on videos.delete."
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--offline",
        action="store_true",
        help="Run deterministic local scope & Nov 2026 schema checks ($0, zero network calls).",
    )
    mode.add_argument(
        "--live",
        action="store_true",
        help="Execute a live YouTube Data API v3 videos.delete probe expecting HTTP 403 Forbidden.",
    )
    parser.add_argument(
        "--probe-id",
        default="AIRLOCK_ZERO_DELETE_PROBE",
        help="Harmless probe ID passed to videos.delete in --live mode.",
    )
    parser.add_argument(
        "--token-path",
        type=Path,
        default=None,
        help="Optional custom path to token.json for --live verification.",
    )
    args = parser.parse_args()

    if args.live:
        return run_live_delete_probe(args.probe_id, args.token_path)
    return run_offline_checks()


if __name__ == "__main__":
    raise SystemExit(main())
