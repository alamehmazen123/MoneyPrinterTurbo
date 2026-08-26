"""Canva Connect API client: OAuth2 (PKCE) connect flow, browsing the user's Canva
content library, and uploading local files as Canva assets.

This is a thin wrapper around https://www.canva.dev/docs/connect/ — endpoints and field
names below were checked against Canva's published OpenAPI spec, not guessed. A few
API-level constraints worth knowing before changing this file:

- The Connect API's asset_id shortcut on "create design" only accepts image assets, and
  its folder-listing endpoint never returns video items at all. That means there is no
  reliable way to have Canva auto-build a video design from an uploaded video through this
  API — the honest thing this module can do is upload the video as a content-library asset
  and hand the user a link to finish the rest inside Canva themselves.
- Content-library assets only ever expose a thumbnail URL, not a full-resolution download,
  so anything pulled in from Canva (e.g. a brand logo) is thumbnail-resolution.
- The OAuth callback is handled by a separate FastAPI process (app/controllers/v1/canva.py)
  from the Streamlit process that starts the flow (build_authorize_url), so the PKCE
  code_verifier is handed off between them via a small file under storage/canva/, not an
  in-memory variable.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import tempfile
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import requests
from loguru import logger

from app.config import config
from app.utils import utils

AUTHORIZE_URL = "https://www.canva.com/api/oauth/authorize"
# The token endpoint's non-deprecated server per Canva's OpenAPI spec.
TOKEN_URL = "https://api.canva.com/auth/v1/oauth/token"
API_BASE = "https://api.canva.com/rest"
DEFAULT_REDIRECT_URI = "http://127.0.0.1:8080/api/v1/canva/callback"

# Least-privilege set matching exactly what this module does: browse+upload assets, read
# folders to browse them, show which account is connected, and (design:content:write)
# create the throwaway per-image designs export_asset_full_resolution() needs to get a
# real-resolution download of a content-library asset — the folder-listing endpoint only
# ever returns a thumbnail, see that function's docstring.
SCOPES = (
    "asset:read asset:write folder:read profile:read "
    "design:content:write design:content:read"
)

# Canva's published per-request limits for the asset-uploads endpoint.
MAX_IMAGE_UPLOAD_BYTES = 50 * 1024 * 1024
MAX_VIDEO_UPLOAD_BYTES = 500 * 1024 * 1024
_VIDEO_EXTENSIONS = {".mp4", ".mov", ".mkv", ".webm", ".m4v", ".mpeg", ".mpg"}

_ASSET_UPLOAD_POLL_INTERVAL_SECONDS = 2
_ASSET_UPLOAD_POLL_TIMEOUT_SECONDS = 300
# How long a started-but-not-completed OAuth attempt stays valid; matches the ballpark of
# how long a user might reasonably take on Canva's consent screen.
_PENDING_OAUTH_TTL_SECONDS = 600


class CanvaError(RuntimeError):
    """Canva request, protocol, or configuration failure."""


class CanvaNotConfiguredError(CanvaError):
    """client_id/client_secret are not set in config.toml's [canva] section."""


class CanvaNotConnectedError(CanvaError):
    """No usable stored token; the user hasn't connected yet or must reconnect."""


# ---------------------------------------------------------------------------
# Local state (config + on-disk token/pending-oauth files)
# ---------------------------------------------------------------------------


def client_id() -> str:
    return str(config.canva.get("client_id", "") or "").strip()


def client_secret() -> str:
    return str(config.canva.get("client_secret", "") or "").strip()


def redirect_uri() -> str:
    return (
        str(config.canva.get("redirect_uri", "") or "").strip() or DEFAULT_REDIRECT_URI
    )


def is_configured() -> bool:
    return bool(client_id() and client_secret())


def _tls_verify() -> bool:
    tls_verify = config.app.get("tls_verify", True)
    if isinstance(tls_verify, str):
        tls_verify = tls_verify.strip().lower() not in ("0", "false", "no", "off")
    return bool(tls_verify)


def _storage_dir() -> str:
    return utils.storage_dir("canva", create=True)


def _token_file() -> Path:
    return Path(_storage_dir()) / "token.json"


def _pending_oauth_file() -> Path:
    return Path(_storage_dir()) / "pending_oauth.json"


def _write_json_atomic(target: Path, payload: dict) -> None:
    """Same atomic-write-then-replace pattern as app/services/task_artifacts.py, so an
    interrupted write never leaves a half-written token or pending-oauth file behind."""
    temp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=target.parent,
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as temp_file:
            temp_path = Path(temp_file.name)
            json.dump(payload, temp_file, ensure_ascii=False, indent=2)
            temp_file.flush()
            os.fsync(temp_file.fileno())
        os.replace(temp_path, target)
        temp_path = None
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


def _read_json(path: Path) -> dict:
    try:
        with path.open("r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except FileNotFoundError:
        return {}
    except Exception as exc:
        logger.warning(f"failed to read Canva state file: path={path}, error={exc}")
        return {}


# ---------------------------------------------------------------------------
# Step 1: build the authorize URL (PKCE)
# ---------------------------------------------------------------------------


def _generate_pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
    return verifier, challenge


def _save_pending_oauth(state: str, code_verifier: str) -> None:
    pending = _read_json(_pending_oauth_file())
    now = time.time()
    pending = {
        key: value
        for key, value in pending.items()
        if isinstance(value, dict)
        and now - float(value.get("created_at", 0)) < _PENDING_OAUTH_TTL_SECONDS
    }
    pending[state] = {"code_verifier": code_verifier, "created_at": now}
    _write_json_atomic(_pending_oauth_file(), pending)


def _pop_pending_oauth(state: str) -> str | None:
    pending = _read_json(_pending_oauth_file())
    entry = pending.pop(state, None)
    _write_json_atomic(_pending_oauth_file(), pending)
    if not isinstance(entry, dict):
        return None
    if time.time() - float(entry.get("created_at", 0)) > _PENDING_OAUTH_TTL_SECONDS:
        return None
    code_verifier = entry.get("code_verifier")
    return code_verifier if isinstance(code_verifier, str) else None


def build_authorize_url() -> str:
    """Starts a new OAuth2 PKCE flow: generates state+verifier, persists the verifier keyed
    by state, and returns the URL to send the user's browser to. The verifier is persisted
    (not just held in memory) because the callback that needs it runs in the separate FastAPI
    process, not this one."""
    if not is_configured():
        raise CanvaNotConfiguredError("Canva client_id/client_secret are not configured")

    verifier, challenge = _generate_pkce_pair()
    state = secrets.token_urlsafe(24)
    _save_pending_oauth(state, verifier)

    params = {
        "client_id": client_id(),
        "response_type": "code",
        "redirect_uri": redirect_uri(),
        "scope": SCOPES,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "state": state,
    }
    return f"{AUTHORIZE_URL}?{urlencode(params)}"


# ---------------------------------------------------------------------------
# Step 2: token exchange, refresh, and storage
# ---------------------------------------------------------------------------


def _basic_auth_header() -> dict:
    credentials = f"{client_id()}:{client_secret()}".encode("utf-8")
    return {"Authorization": f"Basic {base64.b64encode(credentials).decode('ascii')}"}


def _safe_response_error(response: requests.Response) -> str:
    body = (response.text or "").strip().replace("\n", " ")[:500]
    return body or response.reason or "request failed"


def _save_token(token_response: dict) -> None:
    payload = {
        "access_token": token_response["access_token"],
        # Canva issues a new refresh token on every use (each one is single-use) — the
        # response always carries the one to persist for next time.
        "refresh_token": token_response["refresh_token"],
        "token_type": token_response.get("token_type", "Bearer"),
        "scope": token_response.get("scope", SCOPES),
        "obtained_at": time.time(),
        "expires_at": time.time() + float(token_response.get("expires_in", 0) or 0),
    }
    _write_json_atomic(_token_file(), payload)


def load_token() -> dict | None:
    token = _read_json(_token_file())
    return token or None


def is_connected() -> bool:
    return bool(load_token())


def disconnect() -> None:
    try:
        _token_file().unlink(missing_ok=True)
    except OSError as exc:
        logger.warning(f"failed to remove stored Canva token: {exc}")


def exchange_code_for_token(code: str, state: str) -> dict:
    """Called by the OAuth callback route once Canva redirects back with a code."""
    if not is_configured():
        raise CanvaNotConfiguredError("Canva client_id/client_secret are not configured")
    code_verifier = _pop_pending_oauth(state)
    if not code_verifier:
        raise CanvaError(
            "Canva authorization request expired or wasn't recognized; try connecting again"
        )

    try:
        response = requests.post(
            TOKEN_URL,
            headers=_basic_auth_header(),
            data={
                "grant_type": "authorization_code",
                "code": code,
                "code_verifier": code_verifier,
                "redirect_uri": redirect_uri(),
            },
            timeout=(15, 30),
            verify=_tls_verify(),
        )
    except requests.RequestException as exc:
        raise CanvaError(f"failed to reach Canva's token endpoint: {exc}") from exc
    if not response.ok:
        raise CanvaError(
            f"Canva token exchange failed ({response.status_code}): "
            f"{_safe_response_error(response)}"
        )
    token_response = response.json()
    _save_token(token_response)
    logger.info("Canva account connected")
    return token_response


def _refresh_token() -> dict:
    token = load_token()
    if not token or not token.get("refresh_token"):
        raise CanvaNotConnectedError("Canva is not connected")
    try:
        response = requests.post(
            TOKEN_URL,
            headers=_basic_auth_header(),
            data={
                "grant_type": "refresh_token",
                "refresh_token": token["refresh_token"],
            },
            timeout=(15, 30),
            verify=_tls_verify(),
        )
    except requests.RequestException as exc:
        raise CanvaError(f"failed to reach Canva's token endpoint: {exc}") from exc
    if not response.ok:
        # Refresh tokens are single-use and can expire outright; a failed refresh means
        # the user needs to reconnect, not that the caller should retry.
        disconnect()
        raise CanvaNotConnectedError(
            f"Canva session expired, please reconnect ({response.status_code}): "
            f"{_safe_response_error(response)}"
        )
    token_response = response.json()
    _save_token(token_response)
    return token_response


def _access_token() -> str:
    token = load_token()
    if not token:
        raise CanvaNotConnectedError("Canva is not connected")
    # Refresh a little ahead of expiry so a multi-step operation (e.g. upload + poll)
    # doesn't get cut off mid-way.
    if time.time() > float(token.get("expires_at", 0)) - 60:
        token = _refresh_token()
    return token["access_token"]


def _auth_headers() -> dict:
    return {"Authorization": f"Bearer {_access_token()}"}


def _request_timeout() -> tuple[int, int]:
    return 15, 60


# ---------------------------------------------------------------------------
# Account / browsing (pull direction)
# ---------------------------------------------------------------------------


def get_connected_profile() -> dict[str, str]:
    """Returns {"user_id", "team_id", "display_name"} for the connected account. Used by the
    WebUI to show "Connected as ..." instead of just a boolean."""
    try:
        me_response = requests.get(
            f"{API_BASE}/v1/users/me",
            headers=_auth_headers(),
            timeout=_request_timeout(),
            verify=_tls_verify(),
        )
    except requests.RequestException as exc:
        raise CanvaError(f"failed to reach Canva: {exc}") from exc
    if not me_response.ok:
        raise CanvaError(
            f"failed to load the connected Canva account ({me_response.status_code}): "
            f"{_safe_response_error(me_response)}"
        )
    team_user = me_response.json().get("team_user") or {}

    display_name = ""
    try:
        profile_response = requests.get(
            f"{API_BASE}/v1/users/me/profile",
            headers=_auth_headers(),
            timeout=_request_timeout(),
            verify=_tls_verify(),
        )
        if profile_response.ok:
            display_name = (profile_response.json().get("profile") or {}).get(
                "display_name", ""
            )
    except requests.RequestException:
        pass  # display name is a nicety here, not required to confirm the connection

    return {
        "user_id": team_user.get("user_id", ""),
        "team_id": team_user.get("team_id", ""),
        "display_name": display_name,
    }


def list_folder_items(
    folder_id: str = "root",
    item_types: tuple[str, ...] = ("image", "folder"),
    continuation: str | None = None,
    limit: int = 24,
) -> dict[str, Any]:
    """Browses a Canva folder. ``"root"`` is Canva's alias for the top-level Projects view
    (items with no folder). Video assets are never returned by this endpoint — the Connect
    API's folder listing only exposes design/folder/image/brand_template items — so this is
    only useful for picking an image (e.g. a brand logo), not a video clip."""
    params: dict[str, Any] = {
        "item_types": ",".join(item_types),
        "limit": max(1, min(100, limit)),
    }
    if continuation:
        params["continuation"] = continuation
    try:
        response = requests.get(
            f"{API_BASE}/v1/folders/{folder_id}/items",
            headers=_auth_headers(),
            params=params,
            timeout=_request_timeout(),
            verify=_tls_verify(),
        )
    except requests.RequestException as exc:
        raise CanvaError(f"failed to reach Canva: {exc}") from exc
    if not response.ok:
        raise CanvaError(
            f"failed to list the Canva folder ({response.status_code}): "
            f"{_safe_response_error(response)}"
        )
    return response.json()


def _download_presigned_url(url: str, what: str) -> bytes:
    """Pre-signed Canva download URLs (thumbnails, export outputs) need no auth header of
    their own — the signature in the URL is the credential."""
    try:
        response = requests.get(url, timeout=_request_timeout(), verify=_tls_verify())
    except requests.RequestException as exc:
        raise CanvaError(f"failed to download the Canva {what}: {exc}") from exc
    if not response.ok:
        raise CanvaError(f"failed to download the Canva {what} ({response.status_code})")
    return response.content


def download_thumbnail(url: str) -> bytes:
    """Downloads a Canva-hosted thumbnail from a pre-signed URL returned by the folder listing
    API. Thumbnail resolution only — the Connect API doesn't expose a full-resolution original
    download for content-library assets directly; see export_asset_full_resolution() for the
    workaround (wrap the asset in a throwaway design, then export that design)."""
    return _download_presigned_url(url, "thumbnail")


# ---------------------------------------------------------------------------
# Full-resolution export workaround (see module docstring / canva.md)
#
# The folder-listing endpoint above only ever returns thumbnail URLs for content-library
# assets — confirmed against Canva's OpenAPI spec, not a gap in this code. The one path that
# *does* return full resolution is: wrap the asset in a design, then export that design.
# Each call here is one extra design created (and left behind — Canva has no "delete design"
# endpoint in the Connect API to clean these up) per image pulled in as material.
# ---------------------------------------------------------------------------


_RATE_LIMIT_MAX_ATTEMPTS = 3
_RATE_LIMIT_DEFAULT_WAIT_SECONDS = 3


def _post_with_rate_limit_retry(url: str, **kwargs) -> requests.Response:
    """POSTs with a bounded retry on 429 — fetch_canva_images() creates one throwaway design
    per material image in a tight loop and Canva's createDesign endpoint has a per-second
    limit, so hitting 429 under normal use here is expected, not exceptional. Honors
    Retry-After when Canva sends one; otherwise waits a fixed short interval. Gives up and
    returns the last (still-429) response after _RATE_LIMIT_MAX_ATTEMPTS — the caller's
    existing response.ok check turns that into a normal CanvaError."""
    for attempt in range(_RATE_LIMIT_MAX_ATTEMPTS):
        try:
            response = requests.post(url, **kwargs)
        except requests.RequestException as exc:
            raise CanvaError(f"failed to reach Canva: {exc}") from exc
        if response.status_code != 429 or attempt == _RATE_LIMIT_MAX_ATTEMPTS - 1:
            return response
        wait_seconds = _RATE_LIMIT_DEFAULT_WAIT_SECONDS
        try:
            wait_seconds = max(wait_seconds, int(response.headers.get("Retry-After", 0)))
        except ValueError:
            pass
        time.sleep(wait_seconds)
    return response  # pragma: no cover - loop always returns above


def create_design_from_asset(
    asset_id: str, width: int, height: int, title: str = "MoneyPrinterTurbo material"
) -> dict[str, Any]:
    """Creates a single-page custom-size Canva design whose only content is the given image
    asset, filling the page. This is the Connect API's documented way to get a design_id for
    an existing content-library asset without re-uploading it."""
    response = _post_with_rate_limit_retry(
        f"{API_BASE}/v1/designs",
        headers=_auth_headers(),
        json={
            "design_type": {"type": "custom", "width": width, "height": height},
            "asset_id": asset_id,
            "title": title[:50],
        },
        timeout=_request_timeout(),
        verify=_tls_verify(),
    )
    if not response.ok:
        raise CanvaError(
            f"failed to create a Canva design from asset {asset_id} "
            f"({response.status_code}): {_safe_response_error(response)}"
        )
    return (response.json() or {}).get("design") or {}


def _start_export(design_id: str, width: int, height: int) -> str:
    response = _post_with_rate_limit_retry(
        f"{API_BASE}/v1/exports",
        headers=_auth_headers(),
        json={
            "design_id": design_id,
            "format": {"type": "png", "width": width, "height": height},
        },
        timeout=_request_timeout(),
        verify=_tls_verify(),
    )
    if not response.ok:
        raise CanvaError(
            f"failed to start Canva export for design {design_id} "
            f"({response.status_code}): {_safe_response_error(response)}"
        )
    job_id = ((response.json() or {}).get("job") or {}).get("id")
    if not job_id:
        raise CanvaError("Canva did not return an export job id")
    return job_id


def _get_export_job(export_id: str) -> dict:
    try:
        response = requests.get(
            f"{API_BASE}/v1/exports/{export_id}",
            headers=_auth_headers(),
            timeout=_request_timeout(),
            verify=_tls_verify(),
        )
    except requests.RequestException as exc:
        raise CanvaError(f"failed to reach Canva: {exc}") from exc
    if not response.ok:
        raise CanvaError(
            f"failed to check the Canva export job ({response.status_code}): "
            f"{_safe_response_error(response)}"
        )
    return (response.json() or {}).get("job") or {}


def export_asset_full_resolution(asset_id: str, width: int, height: int) -> bytes:
    """Works around the thumbnail-only limitation above: wraps `asset_id` in a throwaway
    design sized width x height, exports that design as PNG, waits for the async export job,
    and returns the resulting full-resolution image bytes. Raises CanvaError on any failure
    (design creation, export start, export failure, or timeout) — callers already treat a
    per-image CanvaError as skip-and-continue (see material.fetch_canva_images)."""
    design = create_design_from_asset(asset_id, width, height)
    design_id = design.get("id")
    if not design_id:
        raise CanvaError(f"Canva did not return a design id for asset {asset_id}")

    export_id = _start_export(design_id, width, height)

    deadline = time.time() + _ASSET_UPLOAD_POLL_TIMEOUT_SECONDS
    while True:
        job = _get_export_job(export_id)
        status = job.get("status")
        if status == "success":
            urls = job.get("urls") or []
            if not urls:
                raise CanvaError(f"Canva export job {export_id} succeeded with no urls")
            return _download_presigned_url(urls[0], "export")
        if status == "failed":
            error_message = (job.get("error") or {}).get("message", "unknown error")
            raise CanvaError(f"Canva export job failed: {error_message}")
        if time.time() > deadline:
            raise CanvaError("timed out waiting for Canva to finish the export")
        time.sleep(_ASSET_UPLOAD_POLL_INTERVAL_SECONDS)


# ---------------------------------------------------------------------------
# Upload (push direction)
# ---------------------------------------------------------------------------


def _get_asset_upload_job(job_id: str) -> dict:
    try:
        response = requests.get(
            f"{API_BASE}/v1/asset-uploads/{job_id}",
            headers=_auth_headers(),
            timeout=_request_timeout(),
            verify=_tls_verify(),
        )
    except requests.RequestException as exc:
        raise CanvaError(f"failed to reach Canva: {exc}") from exc
    if not response.ok:
        raise CanvaError(
            f"failed to check the Canva upload job ({response.status_code}): "
            f"{_safe_response_error(response)}"
        )
    return response.json().get("job") or {}


def upload_asset(file_path: str, name: str | None = None) -> dict[str, Any]:
    """Uploads a local file (image or the finished video) to the connected user's Canva
    content library and waits for the async job to finish. Returns the resulting asset dict
    (id/name/thumbnail/...). Raises CanvaError on failure, including if the job reports
    ``status: failed`` or the file exceeds Canva's per-type size limit."""
    if not os.path.isfile(file_path):
        raise CanvaError(f"file does not exist: {file_path}")

    file_size = os.path.getsize(file_path)
    is_video = Path(file_path).suffix.lower() in _VIDEO_EXTENSIONS
    size_limit = MAX_VIDEO_UPLOAD_BYTES if is_video else MAX_IMAGE_UPLOAD_BYTES
    if file_size > size_limit:
        raise CanvaError(
            f"file exceeds Canva's {size_limit // (1024 * 1024)} MB upload limit "
            f"({file_size // (1024 * 1024)} MB): {file_path}"
        )

    display_name = (name or Path(file_path).stem).strip()[:50] or "MoneyPrinterTurbo upload"
    name_base64 = base64.b64encode(display_name.encode("utf-8")).decode("ascii")

    with open(file_path, "rb") as upload_file:
        try:
            response = requests.post(
                f"{API_BASE}/v1/asset-uploads",
                headers={
                    **_auth_headers(),
                    "Content-Type": "application/octet-stream",
                    "Asset-Upload-Metadata": json.dumps({"name_base64": name_base64}),
                },
                data=upload_file,
                timeout=(15, 300),
                verify=_tls_verify(),
            )
        except requests.RequestException as exc:
            raise CanvaError(f"failed to upload to Canva: {exc}") from exc
    if not response.ok:
        raise CanvaError(
            f"Canva upload failed ({response.status_code}): {_safe_response_error(response)}"
        )

    job_id = (response.json().get("job") or {}).get("id")
    if not job_id:
        raise CanvaError("Canva did not return an upload job id")

    deadline = time.time() + _ASSET_UPLOAD_POLL_TIMEOUT_SECONDS
    while True:
        job = _get_asset_upload_job(job_id)
        status = job.get("status")
        if status == "success":
            asset = job.get("asset") or {}
            logger.info(
                f"Canva asset uploaded: file={file_path}, asset_id={asset.get('id')}"
            )
            return asset
        if status == "failed":
            error_message = (job.get("error") or {}).get("message", "unknown error")
            raise CanvaError(f"Canva upload job failed: {error_message}")
        if time.time() > deadline:
            raise CanvaError("timed out waiting for Canva to finish processing the upload")
        time.sleep(_ASSET_UPLOAD_POLL_INTERVAL_SECONDS)
