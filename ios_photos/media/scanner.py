"""Durchsucht DCIM-artige Ordner und fasst zusammengehörige Dateien zu Objekten zusammen.

Ein Objekt (Asset) entspricht einem Eintrag in Apple Fotos, z. B.:
  IMG_1234.HEIC + IMG_1234.MOV (Live Photo) + IMG_1234.AAE (Bearbeitung)
  IMG_E1234.HEIC (bearbeitete Version) + IMG_O1234.AAE
  DSC00071.JPG + DSC00071.ARW (RAW + JPEG)
"""

import hashlib
import logging
import os
import re
import shutil
import sqlite3
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory

PHOTO_EXT = {".heic", ".heif", ".jpg", ".jpeg", ".png", ".gif", ".tif", ".tiff", ".webp"}
RAW_EXT = {".dng", ".arw", ".cr2", ".cr3", ".nef", ".raf", ".orf", ".rw2"}
VIDEO_EXT = {".mov", ".mp4", ".m4v", ".3gp", ".avi"}
SIDECAR_EXT = {".aae", ".xmp"}
MEDIA_EXT = PHOTO_EXT | RAW_EXT | VIDEO_EXT
log = logging.getLogger(__name__)


def normalize_dcim_rel(path):
    path = os.path.normpath(str(path).replace("\\", os.sep)).replace(os.sep, "/")
    if path.casefold().startswith("dcim/"):
        path = path[5:]
    if path in ("", ".", "..") or path.startswith("../") or path.startswith("/"):
        return None
    return path.casefold()


def _read_iphone_asset_rows(db, *, not_indexed=False):
    columns = {row[1] for row in db.execute("PRAGMA table_info(ZASSET)")}
    if not columns:
        raise sqlite3.DatabaseError("ZASSET-Tabelle nicht gefunden")
    required = {"ZDIRECTORY", "ZFILENAME"}
    if not required <= columns:
        missing = ", ".join(sorted(required - columns))
        available = ", ".join(sorted(columns)) or "(keine)"
        raise sqlite3.DatabaseError(
            f"ZASSET fehlen Spalten {missing}; vorhanden: {available}"
        )
    flags = [column for column in ("ZFAVORITE", "ZHIDDEN") if column in columns]
    if not flags:
        available = ", ".join(sorted(columns)) or "(keine)"
        raise sqlite3.DatabaseError(
            f"ZASSET enthält keine Statusspalten; vorhanden: {available}"
        )
    selected = ", ".join(["ZDIRECTORY", "ZFILENAME", *flags])
    condition = " OR ".join(f"{column}=1" for column in flags)
    table_scan = " NOT INDEXED" if not_indexed else ""
    rows = db.execute(
        f"SELECT {selected} FROM ZASSET{table_scan} WHERE {condition}"
    ).fetchall()
    return columns, flags, rows


def _read_iphone_asset_rows_with_fallback(db):
    try:
        return _read_iphone_asset_rows(db)
    except sqlite3.DatabaseError as exc:
        if _is_duplicate_schema_object_error(exc):
            log.warning(
                "SQLite meldet einen doppelten Schemaeintrag; "
                "lese das Schema read-only tolerant: %s",
                exc,
            )
            db.execute("PRAGMA writable_schema=ON")
            try:
                return _read_iphone_asset_rows(db)
            except sqlite3.DatabaseError as fallback_exc:
                if not _is_malformed_database_image(fallback_exc):
                    raise
                exc = fallback_exc
        elif _is_orphan_index_schema_error(exc):
            log.warning(
                "SQLite meldet einen verwaisten Index; "
                "lese ZASSET mit tolerantem Schema und ohne Sekundärindizes: %s",
                exc,
            )
            db.execute("PRAGMA writable_schema=ON")
            return _read_iphone_asset_rows(db, not_indexed=True)
        elif not _is_malformed_database_image(exc):
            raise
        log.warning(
            "SQLite meldet eine beschädigte Datenbankseite; "
            "lese ZASSET ohne Sekundärindizes: %s",
            exc,
        )
        return _read_iphone_asset_rows(db, not_indexed=True)


def _is_malformed_database_image(exc):
    return str(exc) == "database disk image is malformed"


def _file_signature(path):
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    return stat.st_size, stat.st_mtime_ns


def _file_digest(path):
    try:
        with path.open("rb") as source:
            size = source.seek(0, os.SEEK_END)
            source.seek(0)
            digest = hashlib.file_digest(source, "sha256").hexdigest()
    except FileNotFoundError:
        return None
    return size, digest


def _database_structure(db):
    schema = db.execute(
        "SELECT type, name, tbl_name, sql FROM sqlite_schema "
        "ORDER BY type, name, tbl_name, sql"
    ).fetchall()
    digest = hashlib.sha256()
    for row in schema:
        digest.update(
            "\0".join("" if value is None else str(value) for value in row)
            .encode("utf-8")
        )
        digest.update(b"\n")
    columns = db.execute("PRAGMA table_info(ZASSET)").fetchall()
    asset_columns = ", ".join(f"{row[1]}:{row[2]}" for row in columns) or "(nicht lesbar)"
    return len(schema), digest.hexdigest(), asset_columns


def _log_snapshot_diagnostics(database, snapshot):
    files = (
        ("Photos.sqlite", database, snapshot),
        ("Photos.sqlite-wal", Path(f"{database}-wal"), Path(f"{snapshot}-wal")),
    )
    for label, source, local_copy in files:
        try:
            source_digest = _file_digest(source)
            copy_digest = _file_digest(local_copy)
        except OSError as exc:
            reason = exc.strerror or type(exc).__name__
            log.warning(
                "SQLite-Diagnose %s: SHA-256-Prüfung fehlgeschlagen "
                "(%s, errno=%s): %s",
                label,
                type(exc).__name__,
                exc.errno,
                reason,
            )
            continue
        source_status = source_digest or "fehlt"
        copy_status = copy_digest or "fehlt"
        identical = (
            "beide_fehlend"
            if source_digest is None and copy_digest is None
            else source_digest == copy_digest
        )
        log.warning(
            "SQLite-Diagnose %s: Quelle=%s Snapshot=%s identisch=%s",
            label,
            source_status,
            copy_status,
            identical,
        )

    snapshot_uri = snapshot.as_uri() + "?mode=ro"
    try:
        with closing(sqlite3.connect(snapshot_uri, uri=True)) as db:
            db.execute("PRAGMA writable_schema=ON")
            object_count, digest, asset_columns = _database_structure(db)
            log.warning(
                "SQLite-Diagnose Schema: Objekte=%s SHA-256=%s ZASSET-Spalten=%s",
                object_count,
                digest,
                asset_columns,
            )
    except sqlite3.Error as exc:
        log.warning(
            "SQLite-Diagnose Schema-Prüfung fehlgeschlagen (%s): %s",
            type(exc).__name__,
            exc,
        )

    try:
        with closing(sqlite3.connect(snapshot_uri, uri=True)) as db:
            db.execute("PRAGMA writable_schema=ON")
            results = db.execute("PRAGMA integrity_check").fetchmany(6)
        summary = " | ".join(str(row[0]) for row in results[:5]) or "(keine Ausgabe)"
        if len(results) > 5:
            summary += " | weitere Fehler ausgelassen"
        log.warning("SQLite-Diagnose integrity_check: %s", summary)
    except sqlite3.Error as exc:
        log.warning(
            "SQLite-Diagnose integrity_check fehlgeschlagen (%s): %s",
            type(exc).__name__,
            exc,
        )


def _copy_iphone_database_files(database, snapshot):
    wal = Path(f"{database}-wal")
    before = (_file_signature(database), _file_signature(wal))
    shutil.copyfile(database, snapshot)
    if before[1] is not None:
        shutil.copyfile(wal, Path(f"{snapshot}-wal"))
    if before != (_file_signature(database), _file_signature(wal)):
        raise sqlite3.DatabaseError(
            "iPhone-Fotosdatenbank änderte sich während des lokalen Kopierens"
        )


def _is_duplicate_schema_object_error(exc):
    message = str(exc)
    return (
        message.startswith("malformed database schema (")
        and (") - index " in message or ") - table " in message)
        and message.endswith(" already exists")
    )


def _is_orphan_index_schema_error(exc):
    message = str(exc)
    return (
        message.startswith("malformed database schema (")
        and message.endswith(" - orphan index")
    )


def read_iphone_asset_flags(mountpoint, *, require_hidden=False):
    """Liest Favoriten- und Ausgeblendet-Pfade read-only aus der Fotos-Datenbank."""
    database = Path(mountpoint) / "PhotoData" / "Photos.sqlite"
    try:
        with TemporaryDirectory(prefix="ios-photos-") as temporary_directory:
            snapshot = Path(temporary_directory) / "Photos.sqlite"
            try:
                _copy_iphone_database_files(database, snapshot)
                log.info("SQLite-Dateien lokal kopiert")
                snapshot_uri = snapshot.as_uri() + "?mode=ro"
                with closing(sqlite3.connect(snapshot_uri, uri=True)) as db:
                    columns, flags, rows = _read_iphone_asset_rows_with_fallback(db)
                    object_count, digest, asset_columns = _database_structure(db)
                    log.info(
                        "iPhone-SQLite-Struktur: Objekte=%s Schema-SHA-256=%s "
                        "ZASSET-Spalten=%s",
                        object_count,
                        digest,
                        asset_columns,
                    )
            except (OSError, ValueError, sqlite3.Error):
                _log_snapshot_diagnostics(database, snapshot)
                raise
    except (OSError, ValueError, sqlite3.Error) as exc:
        detail = (
            f"{exc.strerror or type(exc).__name__} (errno={exc.errno})"
            if isinstance(exc, OSError)
            else str(exc)
        )
        log.warning(
            "iPhone-Fotomarkierungen aus PhotoData/Photos.sqlite nicht lesbar (%s): %s",
            type(exc).__name__,
            detail,
        )
        if require_hidden:
            raise RuntimeError(
                f"Status ausgeblendeter iPhone-Objekte ist nicht lesbar: "
                f"{type(exc).__name__}: {detail}"
            ) from exc
        return None, None
    result = {
        "ZFAVORITE": set() if "ZFAVORITE" in flags else None,
        "ZHIDDEN": set() if "ZHIDDEN" in flags else None,
    }
    for row in rows:
        directory, filename, *values = row
        if isinstance(directory, str) and isinstance(filename, str):
            rel = normalize_dcim_rel(os.path.join(directory, filename))
            if rel is not None:
                for column, value in zip(flags, values):
                    if value:
                        result[column].add(rel)
    if result["ZHIDDEN"] is None:
        log.warning(
            "iPhone-Datenbank enthält keine ZHIDDEN-Spalte; ZASSET-Spalten: %s",
            ", ".join(sorted(columns)) or "(keine)",
        )
        if require_hidden:
            raise RuntimeError(
                "Status ausgeblendeter iPhone-Objekte ist nicht lesbar: "
                "Die ZHIDDEN-Spalte fehlt in PhotoData/Photos.sqlite."
            )
    else:
        log.info(
            "iPhone-Fotomarkierungen gelesen: ZASSET-Spalten=%s, Favoriten=%s, "
            "Ausgeblendet=%s",
            ", ".join(sorted(columns)),
            len(result["ZFAVORITE"]) if result["ZFAVORITE"] is not None else "nicht vorhanden",
            len(result["ZHIDDEN"]),
        )
    return result["ZFAVORITE"], result["ZHIDDEN"]


def read_iphone_favorites(mountpoint):
    """Liest Favoritenpfade read-only aus der internen Fotos-Datenbank."""
    return read_iphone_asset_flags(mountpoint)[0]


class ScanResult(list):
    def __init__(self):
        super().__init__()
        self.scan_errors = 0


_EDIT_RE = re.compile(r"^([A-Za-z]+)_([EO])(\d{3,})$")


def file_type(name):
    ext = os.path.splitext(name)[1].lower()
    if ext in PHOTO_EXT:
        return "photo"
    if ext in RAW_EXT:
        return "raw"
    if ext in VIDEO_EXT:
        return "video"
    if ext in SIDECAR_EXT:
        return "sidecar"
    return None


def base_and_variant(stem):
    """IMG_E1234 -> ('IMG_1234', 'E'); IMG_1234 -> ('IMG_1234', '')."""
    m = _EDIT_RE.match(stem)
    if m:
        return f"{m.group(1)}_{m.group(3)}", m.group(2).upper()
    return stem, ""


def name_key(name):
    return name.upper()


@dataclass(eq=False)
class SourceFile:
    path: str          # absoluter Pfad
    rel: str           # relativ zur Quelle (z. B. "100APPLE/IMG_1234.HEIC")
    name: str
    size: int
    mtime: float
    ftype: str         # photo | raw | video | sidecar
    variant: str = ""  # "" | "E" (bearbeitet) | "O" (Original-Anpassungen)

    @property
    def fingerprint(self):
        return (name_key(self.name), self.size)


@dataclass
class Asset:
    key: str
    files: list
    kind: str = "photo"           # photo | video | live
    raw: bool = False
    screenshot: bool = False
    edited: bool = False
    date: datetime | None = None
    duration: float | None = None
    width: int | None = None
    height: int | None = None
    status: str = "new"           # new | imported
    extra: dict = field(default_factory=dict)

    @property
    def primary(self):
        """Originaldatei, die das Objekt repräsentiert (Datum, Fingerprint)."""
        def rank(f):
            order = {"photo": 0, "raw": 1, "video": 2, "sidecar": 3}[f.ftype]
            return (f.variant != "", order, f.name)
        return min(self.files, key=rank)

    @property
    def display(self):
        """Datei für Vorschaubilder – wie Apple die bearbeitete Version, falls vorhanden."""
        edited = [f for f in self.files if f.variant == "E" and f.ftype in ("photo", "video")]
        if edited and self.kind != "video":
            stills = [f for f in edited if f.ftype == "photo"]
            if stills:
                return stills[0]
        if self.kind == "video":
            vids = [f for f in self.files if f.ftype == "video"]
            return sorted(vids, key=lambda f: f.variant != "E")[0]
        return self.primary

    @property
    def live_video(self):
        if self.kind != "live":
            return None
        vids = [f for f in self.files if f.ftype == "video" and f.variant == ""]
        return vids[0] if vids else None

    @property
    def size(self):
        return sum(f.size for f in self.files)

    @property
    def sort_date(self):
        return self.date or datetime.fromtimestamp(self.primary.mtime)

    @property
    def media_files(self):
        return [f for f in self.files if f.ftype != "sidecar"]


def build_assets(files, key_prefix="", hidden_rels=None):
    """Gruppiert eine Liste von SourceFile (eines Ordners) zu Assets."""
    hidden_rels = hidden_rels or set()
    groups = {}
    for f in files:
        stem = os.path.splitext(f.name)[0]
        base, variant = base_and_variant(stem)
        f.variant = variant
        groups.setdefault(base.upper(), []).append(f)

    assets = []
    for base, members in groups.items():
        if not any(m.ftype != "sidecar" for m in members):
            continue  # verwaiste .AAE-Dateien
        originals = [m for m in members if m.variant == ""]
        has_still = any(m.ftype in ("photo", "raw") for m in originals)
        has_video = any(m.ftype == "video" for m in originals)
        if not originals:
            has_still = any(m.ftype in ("photo", "raw") for m in members)
            has_video = any(m.ftype == "video" for m in members)
        if has_still and has_video:
            kind = "live"
        elif has_video:
            kind = "video"
        else:
            kind = "photo"
        stills = [m for m in members if m.ftype == "photo"]
        folder = os.path.dirname(members[0].rel)
        a = Asset(
            key=f"{key_prefix}{folder}/{base}" if folder else f"{key_prefix}{base}",
            files=sorted(members, key=lambda m: m.name),
            kind=kind,
            raw=any(m.ftype == "raw" for m in members),
            edited=any(m.variant == "E" for m in members)
            or any(m.ftype == "sidecar" and m.variant == "" for m in members),
            screenshot=bool(stills) and all(s.name.lower().endswith(".png") for s in stills),
        )
        a.extra["hidden"] = any(
            m.ftype != "sidecar" and m.rel.upper() in hidden_rels
            for m in members
        )
        assets.append(a)
    return assets


def scan_tree(root, skip_dirs=(".ios-photos",), progress=None, hidden_rels=None, cancel=None):
    """Durchsucht `root` rekursiv (versteckte Ordner werden übersprungen). None bei Abbruch."""
    assets = ScanResult()
    count = 0

    def report_error(exc, relative_path):
        assets.scan_errors += 1
        reason = exc.strerror or type(exc).__name__
        log.warning(
            "Unvollständiger Scan: %s nicht lesbar (%s, errno=%s)",
            relative_path,
            reason,
            exc.errno,
        )

    def on_walk_error(exc):
        path = exc.filename or root
        report_error(exc, os.path.relpath(path, root))

    for dirpath, dirnames, filenames in os.walk(root, onerror=on_walk_error):
        if cancel is not None and cancel.is_set():
            return None
        dirnames[:] = sorted(d for d in dirnames if not d.startswith(".") and d not in skip_dirs)
        files = []
        for name in sorted(filenames):
            if name.startswith("."):
                continue
            ftype = file_type(name)
            if not ftype:
                continue
            path = os.path.join(dirpath, name)
            try:
                st = os.stat(path)
            except OSError as exc:
                report_error(exc, os.path.relpath(path, root))
                continue
            rel = os.path.relpath(path, root).replace(os.sep, "/")
            files.append(SourceFile(path, rel, name, st.st_size, st.st_mtime, ftype))
        if files:
            dir_assets = build_assets(files, hidden_rels=hidden_rels)
            assets.extend(dir_assets)
            count += len(files)
            if progress:
                progress(count)
    return assets


def scan_dcim(mountpoint, progress=None, cancel=None):
    """Durchsucht den DCIM-Ordner eines iPhones. None, wenn DCIM fehlt (gesperrt) oder abgebrochen."""
    dcim = os.path.join(mountpoint, "DCIM")
    if not os.path.isdir(dcim):
        return None
    return scan_tree(dcim, progress=progress, cancel=cancel)
