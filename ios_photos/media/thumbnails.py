"""Erzeugt Vorschaubilder (HEIC, JPEG, PNG, RAW, Video) mit Festplatten-Cache."""

import hashlib
import io
import logging
import os
import shutil
import subprocess
import threading
from contextlib import nullcontext
from PIL import Image, ImageOps

from ..config import runtime_dir

try:
    import av
except ImportError:  # pragma: no cover
    av = None

try:
    import pillow_heif
    pillow_heif.register_heif_opener(decode_threads=1)
except ImportError:  # pragma: no cover
    pillow_heif = None

from .scanner import RAW_EXT, VIDEO_EXT

log = logging.getLogger(__name__)

THUMB_SIZE = 360
PREVIEW_SIZE = 2048
THUMBNAIL_VERSION = 12
_IFUSE_ROOT = os.path.abspath(runtime_dir()) + os.sep
_SOURCE_DECODE_LOCK = threading.Lock()


def is_ifuse_path(path):
    return os.path.abspath(path).startswith(_IFUSE_ROOT)


def cache_path(cache_root, src_path, size, mtime, fsize):
    h = hashlib.sha1(
        f"{src_path}|{size}|{mtime:.9f}|{fsize}|thumbnail-v{THUMBNAIL_VERSION}".encode()
    ).hexdigest()
    return os.path.join(cache_root, str(size), h[:2], h + ".jpg")


def _load_embedded_preview(data):
    preview = Image.open(io.BytesIO(data))
    preview.verify()
    preview = Image.open(io.BytesIO(data))
    preview.load()
    if preview.width < 16 or preview.height < 16:
        raise OSError("Zu kleine eingebettete Vorschau")
    return preview


def _open_raw(path):
    for tag in ("-PreviewImage", "-JpgFromRaw", "-ThumbnailImage"):
        try:
            data = subprocess.run(["exiftool", "-b", tag, path], capture_output=True, timeout=60).stdout
        except (OSError, subprocess.SubprocessError):
            data = b""
        if data:
            try:
                im = _load_embedded_preview(data)
                orient = subprocess.run(
                    ["exiftool", "-n", "-s3", "-Orientation", path], capture_output=True, timeout=30
                ).stdout.strip()
                rot = {b"3": 180, b"6": 270, b"8": 90}.get(orient)
                return im.rotate(rot, expand=True) if rot else im
            except (OSError, ValueError):
                continue
    raise OSError("Keine Vorschau im RAW gefunden")


def _open_video(path, size):
    if shutil.which("exiftool"):
        for tag in ("-PreviewImage", "-JpgFromRaw", "-ThumbnailImage"):
            try:
                data = subprocess.run(
                    ["exiftool", "-b", tag, path],
                    capture_output=True,
                    timeout=15,
                ).stdout
            except (OSError, subprocess.SubprocessError):
                data = b""
            if data:
                try:
                    return _load_embedded_preview(data)
                except (OSError, ValueError):
                    continue
    if av is not None:
        with av.open(path) as container:
            if not container.streams.video:
                raise OSError("Kein Videostream")
            stream = container.streams.video[0]
            stream.thread_type = "SLICE"
            for frame in container.decode(stream):
                im = frame.to_image()
                rotation = getattr(frame, "rotation", 0) or 0
                if rotation:
                    im = im.rotate(rotation, expand=True)
                return im
    raise OSError("Kein Videobild oder keine eingebettete Vorschau")


def open_image(path, size):
    """Öffnet ein Bild/Video als richtig ausgerichtetes PIL-Bild (ungefähr in `size`)."""
    ext = os.path.splitext(path)[1].lower()
    lock = _SOURCE_DECODE_LOCK if is_ifuse_path(path) else nullcontext()
    with lock:
        if ext in VIDEO_EXT:
            return _open_video(path, size)
        if ext in RAW_EXT:
            im = _open_raw(path)
        else:
            with Image.open(path) as source:
                if source.format == "JPEG":
                    source.draft("RGB", (size, size))
                ImageOps.exif_transpose(source, in_place=True)
                im = source
        return im


def make_thumbnail(path, dest, size=THUMB_SIZE):
    im = open_image(path, size)
    im.load()
    if im.width < 2 or im.height < 2:
        raise OSError("Leere oder unvollständige Bilddaten")
    if im.mode not in ("RGB", "L"):
        bg = Image.new("RGB", im.size, (255, 255, 255))
        im = im.convert("RGBA")
        bg.paste(im, mask=im.getchannel("A"))
        im = bg
    im.thumbnail((size, size), Image.Resampling.LANCZOS)
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    tmp = dest + f".tmp-{os.getpid()}-{threading.get_ident()}"
    try:
        im.convert("RGB").save(tmp, "JPEG", quality=88)
        with Image.open(tmp) as check:
            check.load()
            if check.size[0] < 1 or check.size[1] < 1:
                raise OSError("Leere Vorschau erzeugt")
        os.replace(tmp, dest)
    finally:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
    return dest


def get_thumbnail(cache_root, path, size=THUMB_SIZE, mtime=None, fsize=None, validate_cache=True):
    """Gibt ein gecachtes JPEG zurück oder erzeugt es; atomare Cache-Dateien können ungeprüft gelesen werden."""
    if mtime is None or fsize is None:
        st = os.stat(path)
        mtime, fsize = st.st_mtime, st.st_size
    dest = cache_path(cache_root, path, size, mtime, fsize)
    if os.path.exists(dest):
        if not validate_cache:
            return dest
        try:
            with Image.open(dest) as cached:
                cached.verify()
            return dest
        except (OSError, ValueError):
            os.unlink(dest)
    return make_thumbnail(path, dest, size)
