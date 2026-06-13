"""Store images the user attaches to a chat message and re-inline them for the
model.

Mirrors voice.py / image.py: write the bytes under the media directory and hand
back a servable URL path. The twist for vision: OpenRouter's servers can't reach
our local /media URLs, so when building the prompt we re-read the file and inline
it as a base64 data-URI (`to_data_uri`). The on-disk copy is only for serving the
chat history to the frontend."""

import asyncio
import base64
import logging
import os
from uuid import uuid4

from ..config import settings

logger = logging.getLogger(__name__)

# Accepted upload types -> file extension. Keep this in sync with what vision
# models commonly accept.
_ALLOWED: dict[str, str] = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
}
# Reverse map (extension -> mime) for re-encoding on read.
_EXT_MIME: dict[str, str] = {ext: mime for mime, ext in _ALLOWED.items()}

_URL_PREFIX = "/media/uploads/"


def _parse_data_uri(data_uri: str) -> tuple[str | None, bytes | None, str | None]:
    """Split a `data:<mime>;base64,<data>` URI into (mime, bytes, error)."""
    text = (data_uri or "").strip()
    if not text.startswith("data:") or "base64," not in text:
        return None, None, "Not a base64 image data URI."
    header, b64 = text.split("base64,", 1)
    # header looks like "data:image/png;"
    mime = header[len("data:"):].rstrip(";").split(";")[0].strip().lower()
    if mime not in _ALLOWED:
        return None, None, f"Unsupported image type: {mime or 'unknown'}."
    try:
        raw = base64.b64decode(b64, validate=True)
    except (ValueError, base64.binascii.Error):
        return None, None, "Image data is not valid base64."
    return mime, raw, None


def _write(path: str, data: bytes) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)


async def store_data_uri(data_uri: str) -> tuple[str | None, str | None]:
    """Validate + persist a user-attached image.

    Returns ``(image_url, None)`` on success (a relative ``/media/uploads/...``
    path) or ``(None, error)`` on failure."""
    mime, raw, err = _parse_data_uri(data_uri)
    if err:
        return None, err
    if not raw:
        return None, "Empty image."
    if len(raw) > settings.upload_max_bytes:
        mb = settings.upload_max_bytes / (1024 * 1024)
        return None, f"Image too large (max {mb:.0f} MB)."

    filename = f"{uuid4().hex}{_ALLOWED[mime]}"
    path = os.path.join(settings.media_dir, "uploads", filename)
    try:
        await asyncio.to_thread(_write, path, raw)
    except OSError as exc:
        logger.warning("Could not write upload: %s", exc)
        return None, "Could not store the image."
    logger.info("User image stored (%d bytes) -> %s", len(raw), filename)
    return f"{_URL_PREFIX}{filename}", None


def to_data_uri(image_url: str) -> str | None:
    """Re-read a stored upload and return it as a base64 data-URI for the model.

    Only handles our own ``/media/uploads/<name>`` paths; the basename guard
    prevents path traversal. Returns None if anything is off (caller falls back
    to a text placeholder)."""
    if not image_url or not image_url.startswith(_URL_PREFIX):
        return None
    name = os.path.basename(image_url)
    ext = os.path.splitext(name)[1].lower()
    mime = _EXT_MIME.get(ext)
    if mime is None:
        return None
    path = os.path.join(settings.media_dir, "uploads", name)
    try:
        with open(path, "rb") as f:
            raw = f.read()
    except OSError as exc:
        logger.warning("Could not read upload %s: %s", name, exc)
        return None
    b64 = base64.b64encode(raw).decode("ascii")
    return f"data:{mime};base64,{b64}"
