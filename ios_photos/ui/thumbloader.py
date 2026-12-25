"""Lädt Vorschaubilder asynchron mit Vorrang für gebundene Kacheln."""

import heapq
import itertools
import logging
import os
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field

from gi.repository import Gdk, GLib

from ..media.thumbnails import (
    PREVIEW_SIZE,
    THUMB_SIZE,
    THUMBNAIL_VERSION,
    cache_path,
    get_thumbnail,
    is_ifuse_path,
)

log = logging.getLogger(__name__)

MEM_ITEMS = 400
VISIBLE = 0
NEAR_VIEWPORT = 1
BACKGROUND = 2


@dataclass
class _Job:
    key: tuple
    file: object
    source: str
    state: str
    priority: int
    counts_progress: bool
    mode: str
    owners: set = field(default_factory=set)
    callbacks: dict = field(default_factory=dict)
    version: int = 0
    sequence: int = 0
    cancelled: bool = False


class ThumbLoader:
    def __init__(self, cache_root, size=THUMB_SIZE, workers=3, mem_items=MEM_ITEMS):
        self.cache_root = str(cache_root)
        self.size = size
        self.mem_items = mem_items
        self._mem = OrderedDict()
        self._jobs = {}
        self._completed = set()
        self._failed = {}
        self._failure_errors = {}
        self._queues = {"device": [], "local": [], "video": []}
        self._sequence = itertools.count()
        self._ifuse_active = False
        self._cond = threading.Condition()
        self._stopped = False
        self._worker_threads = []
        for i in range(max(0, workers)):
            worker = threading.Thread(target=self._work, name=f"thumbs-{i}", daemon=True)
            worker.start()
            self._worker_threads.append(worker)
        if workers > 0:
            video_worker = threading.Thread(target=self._video_work, name="thumbs-video", daemon=True)
            video_worker.start()
            self._worker_threads.append(video_worker)

    def key_for(self, f):
        return (f.path, getattr(f, "mtime", 0), getattr(f, "size", 0),
                self.size, THUMBNAIL_VERSION)

    def snapshot(self, files):
        return tuple(dict.fromkeys(self.key_for(f) for f in files))

    def progress(self, snapshot):
        with self._cond:
            counts = {
                "total": len(snapshot),
                "queued": 0,
                "running": 0,
                "succeeded": 0,
                "failed": 0,
            }
            for key in snapshot:
                job = self._jobs.get(key)
                if job and job.counts_progress:
                    counts[job.state] += 1
                elif key in self._completed:
                    counts["succeeded"] += 1
                elif key in self._failed:
                    counts["failed"] += 1
                else:
                    counts["queued"] += 1
            return counts

    def pending_count(self):
        with self._cond:
            return sum(job.state in ("queued", "running") for job in self._jobs.values())

    def queued_count(self):
        with self._cond:
            return sum(job.state == "queued" for job in self._jobs.values())

    def failed_count(self, paths=None):
        with self._cond:
            if paths is None:
                return len(self._failed)
            return sum(path in self._failed for path in set(paths))

    def failed_paths(self, snapshot):
        with self._cond:
            return tuple(key[0] for key in snapshot if key in self._failed)

    def retry_failed(self, files):
        keys = self.snapshot(files)
        with self._cond:
            failed = [key for key in keys if key in self._failed]
            for key in failed:
                self._failed.pop(key)
                self._failure_errors.pop(key, None)
            return len(failed)

    def failure_reason(self, file):
        key = self.key_for(file)
        with self._cond:
            return self._failure_errors.get(key)

    def schedule(self, files, owner):
        files = list(files)
        keys = self.snapshot(files)
        wanted = set(keys)
        with self._cond:
            for job in list(self._jobs.values()):
                if owner in job.owners and job.key not in wanted:
                    job.owners.discard(owner)
                    for callback, callback_owner in list(job.callbacks.items()):
                        if callback_owner == owner:
                            job.callbacks.pop(callback)
                    self._cancel_if_unowned_locked(job)

            by_key = {}
            for f in files:
                by_key.setdefault(self.key_for(f), f)
            for key in keys:
                f = by_key[key]
                if key in self._mem:
                    self._mem.move_to_end(key)
                    self._completed.add(key)
                    self._failed.pop(key, None)
                    self._failure_errors.pop(key, None)
                    continue
                job = self._jobs.get(key)
                if job is not None:
                    job.owners.add(owner)
                    job.counts_progress = True
                    job.cancelled = False
                    continue
                cached_path = cache_path(
                    self.cache_root, f.path, self.size,
                    getattr(f, "mtime", 0), getattr(f, "size", 0),
                )
                if key in self._completed and os.path.exists(cached_path):
                    continue
                self._completed.discard(key)
                if os.path.exists(cached_path):
                    self._failed.pop(key, None)
                    self._failure_errors.pop(key, None)
                    self._completed.add(key)
                    continue
                self._failed.pop(key, None)
                self._failure_errors.pop(key, None)
                job = self._new_job(
                    f, owner=owner, priority=BACKGROUND,
                    counts_progress=True, mode="generate",
                )
                self._jobs[key] = job
                self._enqueue_locked(job)
            self._cond.notify_all()
        return keys

    def prioritize(self, visible=(), near=(), previous=()):
        visible = list(visible)
        near = list(near)
        current = {self.key_for(f) for f in visible}
        current.update(self.key_for(f) for f in near)
        with self._cond:
            for f in previous:
                key = self.key_for(f)
                if key not in current:
                    self._set_priority_locked(key, BACKGROUND)
            for f in near:
                self._set_priority_locked(self.key_for(f), NEAR_VIEWPORT)
            for f in visible:
                self._set_priority_locked(self.key_for(f), VISIBLE)
            self._cond.notify_all()

    def stop(self):
        with self._cond:
            self._stopped = True
            self._cond.notify_all()

    def peek(self, f):
        key = self.key_for(f)
        with self._cond:
            tex = self._mem.get(key)
            if tex is not None:
                self._mem.move_to_end(key)
            return tex

    def request(self, f, callback, owner=None):
        """Gibt die Textur sofort zurück, falls bekannt; sonst wird `callback(texture|None)` später gerufen."""
        key = self.key_for(f)
        with self._cond:
            tex = self._mem.get(key)
            if tex is not None:
                self._mem.move_to_end(key)
                return tex
            job = self._jobs.get(key)
            if job is not None:
                job.callbacks[callback] = owner
                job.cancelled = False
                if job.state == "queued":
                    self._set_priority_locked(key, VISIBLE)
            elif key in self._failed:
                GLib.idle_add(callback, None)
                return None
            else:
                mode = "hydrate" if key in self._completed else "generate"
                job = self._new_job(
                    f, owner=None, priority=VISIBLE,
                    counts_progress=False, mode=mode,
                )
                job.callbacks[callback] = owner
                self._jobs[key] = job
                self._enqueue_locked(job)
            self._cond.notify()
        return None

    def cancel(self, f, callback):
        with self._cond:
            job = self._jobs.get(self.key_for(f))
            if job is None or callback not in job.callbacks:
                return
            job.callbacks.pop(callback)
            self._cancel_if_unowned_locked(job)

    def cancel_owner(self, owner):
        with self._cond:
            for job in list(self._jobs.values()):
                job.owners.discard(owner)
                for callback, callback_owner in list(job.callbacks.items()):
                    if callback_owner == owner:
                        job.callbacks.pop(callback)
                self._cancel_if_unowned_locked(job)
            self._cond.notify_all()

    def _new_job(self, f, owner, priority, counts_progress, mode):
        key = self.key_for(f)
        source = ("device" if is_ifuse_path(f.path) else
                  "video" if getattr(f, "ftype", "") == "video" else "local")
        owners = {owner} if owner is not None else set()
        return _Job(key, f, source, "queued", priority, counts_progress, mode, owners)

    def _enqueue_locked(self, job):
        job.state = "queued"
        job.version += 1
        job.sequence = next(self._sequence)
        heapq.heappush(
            self._queues[job.source],
            (job.priority, job.sequence, job.version, job.key),
        )

    def _set_priority_locked(self, key, priority):
        job = self._jobs.get(key)
        if job is not None and job.state == "queued" and job.priority != priority:
            job.priority = priority
            self._enqueue_locked(job)

    def _cancel_if_unowned_locked(self, job):
        if job.owners or job.callbacks:
            return
        job.cancelled = True
        if job.state == "queued":
            job.state = "cancelled"
            job.version += 1
            self._jobs.pop(job.key, None)

    def _discard_stale_locked(self, source):
        queue = self._queues[source]
        while queue:
            _priority, _sequence, version, key = queue[0]
            job = self._jobs.get(key)
            if job is not None and job.state == "queued" and job.version == version:
                return
            heapq.heappop(queue)

    def _take_locked(self, sources):
        candidates = []
        for source in sources:
            if source == "device" and self._ifuse_active:
                continue
            self._discard_stale_locked(source)
            queue = self._queues[source]
            if queue:
                candidates.append((queue[0], source))
        if not candidates:
            return None, None
        _entry, source = min(candidates)
        _priority, _sequence, version, key = heapq.heappop(self._queues[source])
        job = self._jobs.get(key)
        if job is None or job.version != version or job.state != "queued":
            return None, None
        job.state = "running"
        if source == "device":
            self._ifuse_active = True
        return job, source

    def _work(self):
        while True:
            with self._cond:
                job, source = self._take_locked(("device", "local"))
                while job is None and not self._stopped:
                    self._cond.wait()
                    job, source = self._take_locked(("device", "local"))
                if self._stopped:
                    return
            try:
                self._process(job)
            finally:
                if source == "device":
                    with self._cond:
                        self._ifuse_active = False
                        self._cond.notify_all()

    def _video_work(self):
        while True:
            with self._cond:
                job, _source = self._take_locked(("video",))
                while job is None and not self._stopped:
                    self._cond.wait()
                    job, _source = self._take_locked(("video",))
                if self._stopped:
                    return
            self._process(job)

    def _process(self, job):
        path = None
        tex = None
        error = None
        for attempt in range(3):
            try:
                f = job.file
                with self._cond:
                    needs_texture = bool(job.callbacks)
                path = get_thumbnail(
                    self.cache_root, f.path, self.size, f.mtime, f.size,
                    validate_cache=needs_texture,
                )
                if needs_texture:
                    tex = Gdk.Texture.new_from_filename(path)
                break
            except Exception as e:  # noqa: BLE001
                path = None
                tex = None
                error = e
                if attempt < 2:
                    time.sleep(0.25 * (attempt + 1))
                else:
                    log.exception(
                        "Vorschau fehlgeschlagen für %s",
                        os.path.basename(f.path),
                    )
        GLib.idle_add(self._deliver, job, tex, path, error)

    def _deliver(self, job, tex, path=None, error=None):
        with self._cond:
            if self._jobs.get(job.key) is not job:
                return False
            self._jobs.pop(job.key, None)
            callbacks = dict(job.callbacks)
            job.callbacks.clear()
            succeeded = path is not None or tex is not None
            if not succeeded:
                if not job.cancelled:
                    self._failed[job.key] = time.monotonic()
                    reason = str(error).strip() if error is not None else "Unbekannter Fehler"
                    self._failure_errors[job.key] = reason
                    self._completed.discard(job.key)
            else:
                self._failed.pop(job.key, None)
                self._failure_errors.pop(job.key, None)
                self._completed.add(job.key)
                if tex is not None and callbacks:
                    self._mem[job.key] = tex
                    self._mem.move_to_end(job.key)
                    while len(self._mem) > self.mem_items:
                        self._mem.popitem(last=False)
                elif callbacks:
                    hydrate = self._new_job(
                        job.file, owner=None, priority=VISIBLE,
                        counts_progress=False, mode="hydrate",
                    )
                    hydrate.callbacks.update(callbacks)
                    self._jobs[job.key] = hydrate
                    self._enqueue_locked(hydrate)
                    self._cond.notify_all()
        if succeeded and tex is not None:
            for callback in callbacks:
                callback(tex)
        elif not succeeded:
            for callback in callbacks:
                callback(None)
        return False


def load_preview(cache_root, f, callback):
    """Lädt eine große Vorschau (PREVIEW_SIZE) im Hintergrund."""

    def work():
        tex = None
        try:
            path = get_thumbnail(str(cache_root), f.path, PREVIEW_SIZE, f.mtime, f.size)
            tex = Gdk.Texture.new_from_filename(path)
        except Exception:  # noqa: BLE001
            log.exception(
                "Große Vorschau fehlgeschlagen für %s",
                os.path.basename(f.path),
            )
        GLib.idle_add(callback, f, tex)

    threading.Thread(target=work, daemon=True).start()
