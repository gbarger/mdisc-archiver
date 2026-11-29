"""Walk source folders and record new or changed files in the catalog."""
import fnmatch
import hashlib
import os
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait

SKIP_DIRS = {"$RECYCLE.BIN", "System Volume Information"}
HASH_WORKERS = 4        # parallel reads hide per-file latency (antivirus, network shares)
REPORT_EVERY = 0.25     # seconds between progress updates
COMMIT_EVERY = 2.0      # seconds between commits while hashing
# Windows: file content lives in the cloud (OneDrive "online-only"); reading it downloads it first.
CLOUD_ONLY = 0x00400000 | 0x00040000 | 0x00001000   # RECALL_ON_DATA_ACCESS | RECALL_ON_OPEN | OFFLINE


def sha256_file(path, cancel=None, on_chunk=None, chunk=1024 * 1024):
    h = hashlib.sha256()
    with open(path, "rb", buffering=0) as fh:
        while True:
            if cancel and cancel.is_set():
                raise InterruptedError("cancelled")
            data = fh.read(chunk)
            if not data:
                break
            h.update(data)
            if on_chunk:
                on_chunk(len(data))
    return h.hexdigest()


class Meter:
    """Counts bytes for a long job and reports "x of y GB, speed, time left" a few times per second."""

    def __init__(self, what, total, progress):
        self.what, self.total, self.progress = what, max(total, 1), progress
        self.done = 0
        self.started = self.last = time.monotonic()

    def add(self, n):
        self.done += n
        now = time.monotonic()
        if now - self.last > REPORT_EVERY:
            self.last = now
            self.report()

    def report(self):
        if not self.progress:
            return
        rate = self.done / max(time.monotonic() - self.started, 0.001)
        left = f", about {_fmt_time((self.total - self.done) / rate)} left" if rate > 0 and self.done < self.total else ""
        self.progress(f"{self.what}: {self.done / 1e9:,.1f} of {self.total / 1e9:,.1f} GB, "
                      f"{rate / 1e6:,.1f} MB/s{left}", min(100 * self.done / self.total, 100))


def _excluded(name, patterns):
    """patterns must already be lowercase: matching ignores case on every OS."""
    name = name.lower()
    return any(fnmatch.fnmatchcase(name, p) for p in patterns)


def _walk(top, patterns, cancel, on_error):
    """Yield (rel_path, DirEntry) for files under top. DirEntry.stat() is free on Windows."""
    stack = [("", top)]
    while stack:
        if cancel and cancel.is_set():
            return
        rel_dir, path = stack.pop()
        try:
            with os.scandir(path) as it:
                entries = sorted(it, key=lambda e: e.name)
        except OSError as e:
            on_error(f"  Could not read folder {path}: {e}")
            continue
        subdirs = []
        for e in entries:
            if _excluded(e.name, patterns):
                continue
            rel = rel_dir + e.name
            try:
                if e.is_dir(follow_symlinks=False):
                    if e.name not in SKIP_DIRS:
                        subdirs.append((rel + "/", e.path))
                elif e.is_file():
                    yield rel, e
            except OSError as err:
                on_error(f"  Could not read {e.path}: {err}")
        stack.extend(reversed(subdirs))


def _fmt_time(sec):
    if sec >= 3600:
        return f"{sec / 3600:.1f} h"
    return f"{sec / 60:.0f} min" if sec >= 60 else f"{sec:.0f} s"


def hash_parallel(next_item, on_done, cancel=None, report=None):
    """Fingerprint files on HASH_WORKERS threads; the database is only touched on the calling thread.

    next_item() -> (path, payload) or None, called whenever a worker is free (None means "nothing right now").
    on_done(payload, sha, error) is called for each file; error is an OSError, or None on success.
    report(done_bytes, rate) is called a few times per second and once at the end.
    Returns False if cancelled.
    """
    done_bytes = 0
    lock = threading.Lock()

    def add_bytes(n):
        nonlocal done_bytes
        with lock:
            done_bytes += n

    def work(path, payload):
        try:
            return payload, sha256_file(path, cancel, add_bytes), None
        except InterruptedError:
            raise
        except OSError as e:
            return payload, None, e

    def cancelled():
        return cancel is not None and cancel.is_set()

    started = last = time.monotonic()
    running = set()
    with ThreadPoolExecutor(HASH_WORKERS) as pool:
        while True:
            while len(running) < HASH_WORKERS * 2 and not cancelled():
                item = next_item()
                if item is None:
                    break
                running.add(pool.submit(work, *item))
            if not running:
                break
            finished, running = wait(running, timeout=REPORT_EVERY, return_when=FIRST_COMPLETED)
            for fut in finished:
                try:
                    on_done(*fut.result())
                except InterruptedError:
                    pass
            now = time.monotonic()
            if report and now - last > REPORT_EVERY:
                last = now
                report(done_bytes, done_bytes / max(now - started, 0.001))
    if report:
        report(done_bytes, done_bytes / max(time.monotonic() - started, 0.001))
    return not cancelled()


def scan(cat, log=print, cancel=None, progress=None):
    """List every active source and record new or changed files. File contents are not read here:
    new files are fingerprinted when a disc is planned. Returns (new_files, errors).

    progress(text, pct) is called a few times per second; pct is None because the total is unknown.
    """
    progress = progress or (lambda text, pct: None)
    patterns = [p.lower() for p in cat.excludes()]
    scan_id = cat.next_scan_id()
    errors = 0

    def error(msg):
        nonlocal errors
        errors += 1
        log(msg)

    sources = []
    checked, new_count, new_bytes, cloud_only, last = 0, 0, 0, 0, 0.0
    for src in cat.active_sources():
        if not os.path.isdir(src["path"]):
            log(f"Source not found, skipped: {src['path']}")
            continue
        log(f"Listing {src['path']} ...")
        before = checked
        for rel, entry in _walk(src["path"], patterns, cancel, error):
            try:
                st = entry.stat()
            except OSError as e:
                error(f"  Could not read {entry.path}: {e}")
                continue
            mtime = st.st_mtime_ns // 1_000_000_000
            if not cat.touch_file(src["id"], rel, st.st_size, mtime, scan_id):
                cat.add_file(src["id"], rel, st.st_size, mtime, None, scan_id)
                new_count += 1
                new_bytes += st.st_size
                if getattr(st, "st_file_attributes", 0) & CLOUD_ONLY:
                    cloud_only += 1
            checked += 1
            if time.monotonic() - last > REPORT_EVERY:
                last = time.monotonic()
                progress(f"Listing files: {checked:,} found, {new_count:,} new or changed", None)
        if checked == before and cat.present_count(src["id"]):
            # An unplugged drive or an unmounted share looks like an empty folder. Don't call that "deleted".
            log(f"  WARNING: {src['path']} looks empty, but it had files before. Nothing was marked as deleted. "
                "If you really emptied it, remove it on the Sources tab.")
        else:
            sources.append(src)
    cat.commit()
    if cancel and cancel.is_set():
        log("Scan cancelled. New files found so far are saved; run Scan again to finish.")
        return new_count, errors
    for src in sources:
        cat.finish_source_scan(src["id"], scan_id)
    log(f"  {checked:,} files checked, {new_count:,} new or changed ({new_bytes / 1e9:,.1f} GB). "
        "They are fingerprinted when you plan a disc.")
    if cloud_only:
        log(f"  Note: {cloud_only:,} of them are online-only cloud files (e.g. OneDrive). Planning a disc "
            "downloads them first, which is slow and uses local disk space. Set the folder to "
            "'Always keep on this device' to download them in advance.")
    return new_count, errors
