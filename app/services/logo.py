import os
import tempfile
from pathlib import Path
from typing import BinaryIO
from uuid import uuid4

from loguru import logger
from PIL import Image

from app.utils import file_security, utils


# Logos are small brand assets — a generous cap that still rejects anything unreasonable
# (e.g. someone accidentally selecting a full-resolution photo dump) without adding friction.
MAX_LOGO_UPLOAD_BYTES = 10 * 1024 * 1024
_COPY_CHUNK_BYTES = 1024 * 1024
_INTERNAL_UPLOAD_PREFIX = ".logo-upload-"
_WINDOWS_INVALID_FILENAME_CHARS = frozenset('<>:"|?*')
_WINDOWS_RESERVED_FILENAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{index}" for index in range(1, 10)}
    | {f"LPT{index}" for index in range(1, 10)}
)
# PNG/WEBP are listed first since logos usually need a transparent background to overlay
# cleanly onto video — JPEG is still accepted for users who only have a flattened logo.
SUPPORTED_LOGO_EXTENSIONS = (".png", ".webp", ".jpg", ".jpeg")


class LogoUploadError(ValueError):
    """Uploaded file does not satisfy the logo image's safety/format requirements."""


class LogoServiceError(RuntimeError):
    """Filesystem or image-decoding failure on the service side."""


def uploaded_logo_dir(create: bool = True) -> str:
    """Persistent storage for user-uploaded logos — same storage/ convention as BGM uploads
    (survives container rebuilds, never touches the Git working tree)."""
    return utils.storage_dir("logos", create=create)


def _remove_staged_file(file_path: str) -> None:
    if not file_path or not os.path.exists(file_path):
        return
    try:
        os.remove(file_path)
    except OSError as exc:
        logger.warning(
            f"failed to remove staged logo upload: path={file_path}, error={str(exc)}"
        )


def sanitize_upload_filename(filename: str) -> str:
    """Extracts a cross-platform-safe display filename and rejects invalid names or
    unsupported extensions — mirrors app/services/bgm.py's sanitize_upload_filename."""
    safe_name = (filename or "").replace("\\", "/").split("/")[-1].strip()
    if (
        not safe_name
        or safe_name in {".", ".."}
        or len(safe_name) > 255
        or any(ord(character) < 32 for character in safe_name)
        or any(character in _WINDOWS_INVALID_FILENAME_CHARS for character in safe_name)
        or safe_name.lower().startswith(_INTERNAL_UPLOAD_PREFIX)
    ):
        raise LogoUploadError("invalid logo filename")

    windows_basename = safe_name.split(".", 1)[0].rstrip(" .").upper()
    if windows_basename in _WINDOWS_RESERVED_FILENAMES:
        raise LogoUploadError("invalid logo filename")
    if Path(safe_name).suffix.lower() not in SUPPORTED_LOGO_EXTENSIONS:
        supported_formats = ", ".join(
            extension.removeprefix(".").upper() for extension in SUPPORTED_LOGO_EXTENSIONS
        )
        raise LogoUploadError(
            f"unsupported logo image format; supported formats: {supported_formats}"
        )
    return safe_name


def _validate_image(file_path: str) -> None:
    """Confirms the file is a genuinely decodable image with usable dimensions. Image.verify()
    invalidates the handle for further use, so the file must be reopened to read .size — a
    documented PIL idiom, not a workaround."""
    try:
        with Image.open(file_path) as img:
            img.verify()
        with Image.open(file_path) as img:
            width, height = img.size
    except Exception as exc:
        raise LogoUploadError("uploaded file must be a valid image") from exc
    if width <= 0 or height <= 0:
        raise LogoUploadError("uploaded logo image has invalid dimensions")


def _stage_logo_upload(filename: str, source: BinaryIO) -> tuple[str, str, int]:
    """Writes the upload stream to a same-directory temp file — mirrors
    app/services/bgm.py's _stage_bgm_upload so preview validation and final persistence share
    identical chunking/size-limit/filename rules."""
    safe_name = sanitize_upload_filename(filename)
    try:
        target_dir = uploaded_logo_dir(create=True)
    except OSError as exc:
        raise LogoServiceError("failed to prepare logo storage") from exc
    temp_path = ""
    total_bytes = 0

    try:
        try:
            source.seek(0)
        except (AttributeError, OSError) as exc:
            raise LogoUploadError("logo upload is not seekable") from exc

        descriptor, temp_path = tempfile.mkstemp(
            prefix=_INTERNAL_UPLOAD_PREFIX,
            suffix=Path(safe_name).suffix.lower(),
            dir=target_dir,
        )
        with os.fdopen(descriptor, "wb") as output:
            while True:
                chunk = source.read(_COPY_CHUNK_BYTES)
                if not chunk:
                    break
                if not isinstance(chunk, (bytes, bytearray, memoryview)):
                    raise LogoUploadError("logo upload must be binary")
                total_bytes += len(chunk)
                if total_bytes > MAX_LOGO_UPLOAD_BYTES:
                    raise LogoUploadError("logo file exceeds the 10 MB limit")
                output.write(chunk)
            output.flush()
            os.fsync(output.fileno())

        if total_bytes == 0:
            raise LogoUploadError("logo file is empty")
        return safe_name, temp_path, total_bytes
    except Exception as exc:
        _remove_staged_file(temp_path)
        if isinstance(exc, LogoUploadError):
            raise
        if isinstance(exc, OSError):
            raise LogoServiceError("failed to stage logo upload") from exc
        raise
    finally:
        try:
            source.seek(0)
        except (AttributeError, OSError):
            pass


def validate_logo_upload(filename: str, source: BinaryIO) -> str:
    """Fully validates an uploaded image without persisting it — used by the WebUI to show a
    "ready" preview before the user submits."""
    safe_name, temp_path, total_bytes = _stage_logo_upload(filename, source)
    try:
        _validate_image(temp_path)
        logger.debug(
            f"logo upload validated: name={safe_name}, size={total_bytes} bytes"
        )
        return safe_name
    finally:
        _remove_staged_file(temp_path)


def save_logo_upload(filename: str, source: BinaryIO) -> str:
    """Persists a user logo via stage-then-atomic-replace, same rationale as
    bgm.py's save_bgm_upload: a UUID-suffixed target name means an in-flight generation always
    keeps referencing the exact file it was submitted with, even if the user re-uploads a
    same-named logo mid-run."""
    safe_name, temp_path, total_bytes = _stage_logo_upload(filename, source)
    stored_name = f"{uuid4().hex}{Path(safe_name).suffix.lower()}"
    target_path = os.path.join(os.path.dirname(temp_path), stored_name)

    try:
        _validate_image(temp_path)
        try:
            os.replace(temp_path, target_path)
        except OSError as exc:
            raise LogoServiceError("failed to persist logo upload") from exc
        temp_path = ""
        logger.info(
            f"logo uploaded: original_name={safe_name}, stored_name={stored_name}, "
            f"size={total_bytes} bytes"
        )
        return target_path
    finally:
        _remove_staged_file(temp_path)


def list_logo_files() -> list[str]:
    """Lists previously uploaded logos so the WebUI can offer reuse without re-uploading the
    same brand asset on every generation."""
    directory = uploaded_logo_dir(create=True)
    if not os.path.isdir(directory):
        return []
    files_by_name: dict[str, str] = {}
    for name in sorted(os.listdir(directory), key=str.lower):
        if name.startswith(_INTERNAL_UPLOAD_PREFIX):
            continue
        if Path(name).suffix.lower() not in SUPPORTED_LOGO_EXTENSIONS:
            continue
        file_path = os.path.join(directory, name)
        try:
            resolved_path = file_security.resolve_path_within_directory(directory, file_path)
        except ValueError as exc:
            logger.warning(f"skip unsafe logo file: name={name}, error={str(exc)}")
            continue
        files_by_name[name] = resolved_path
    return [files_by_name[name] for name in sorted(files_by_name, key=str.lower)]


def resolve_logo_file(unsafe_path: str) -> str:
    """Resolves a logo path against the uploaded-logo directory, rejecting anything outside
    it — mirrors bgm.py's resolve_bgm_file (single directory here, no built-in-assets dir)."""
    if not unsafe_path or Path(unsafe_path).suffix.lower() not in SUPPORTED_LOGO_EXTENSIONS:
        raise ValueError("unsupported logo file path")

    candidates = [unsafe_path]
    if not os.path.isabs(unsafe_path):
        candidates.append(os.path.join(utils.root_dir(), unsafe_path))

    directory = uploaded_logo_dir(create=True)
    last_error = ValueError("logo file does not exist")
    for candidate in candidates:
        try:
            return file_security.resolve_path_within_directory(directory, candidate)
        except ValueError as exc:
            last_error = exc
    raise ValueError(str(last_error)) from last_error
