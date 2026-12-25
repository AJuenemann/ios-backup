"""Automatisches, datensparsames Diagnoseprotokoll."""

import logging
import platform
import sqlite3
import subprocess
import sys
from importlib.metadata import version
from logging.handlers import RotatingFileHandler
from pathlib import Path

from .config import app_version, diagnostics_log_path

_log = logging.getLogger("ios_photos")


def _system_packages():
    try:
        result = subprocess.run(
            [
                "dpkg-query",
                "-W",
                "-f=${binary:Package}=${Version}\\n",
                "ifuse",
                "libimobiledevice-utils",
                "usbmuxd",
            ],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"nicht verfügbar ({type(exc).__name__})"
    packages = "; ".join(line for line in result.stdout.splitlines() if line)
    return packages or f"nicht verfügbar (dpkg-query exit {result.returncode})"


def configure_diagnostics():
    path = diagnostics_log_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if not any(
            isinstance(handler, RotatingFileHandler)
            and Path(handler.baseFilename) == path.resolve()
            for handler in _log.handlers
        ):
            handler = RotatingFileHandler(
                path, maxBytes=2_000_000, backupCount=1, encoding="utf-8"
            )
            handler.setFormatter(logging.Formatter(
                "%(asctime)s %(levelname)s %(name)s: %(message)s"
            ))
            _log.addHandler(handler)
    except OSError as exc:
        reason = exc.strerror or type(exc).__name__
        print(f"Diagnoseprotokoll konnte nicht angelegt werden: {reason}", file=sys.stderr)
        return None

    _log.setLevel(logging.INFO)
    try:
        os_name = platform.freedesktop_os_release().get("PRETTY_NAME", "unbekannt")
    except OSError:
        os_name = "unbekannt"
    _log.info(
        "Start: app=%s Python=%s OS=%s Kernel=%s Architektur=%s SQLite=%s",
        app_version(),
        platform.python_version(),
        os_name,
        platform.release(),
        platform.machine(),
        sqlite3.sqlite_version,
    )
    _log.info("Systempakete: %s", _system_packages())
    _log.info(
        "Bilddecoder: Pillow=%s PyAV=%s pillow-heif=%s",
        version("Pillow"),
        version("av"),
        version("pillow-heif"),
    )
    return path
