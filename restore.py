"""Rebuild the library from the discs, using the catalog to decide what goes where."""
import hashlib
import os
import sys

from scanner import Meter

CHUNK = 4 * 1024 * 1024


def _long(path):
    """Windows: allow paths over 260 characters."""
    if sys.platform != "win32":
        return path
    path = os.path.abspath(path)
    if path.startswith("\\\\?\\"):
        return path
    return "\\\\?\\UNC\\" + path[2:] if path.startswith("\\\\") else "\\\\?\\" + path


def _safe_parts(rel):
    parts = rel.split("/")
    bad = ":\\" if sys.platform == "win32" else ""
    if any(p in ("", ".", "..") or any(c in p for c in bad) for p in parts):
        raise ValueError(f"unsafe path in catalog: {rel}")
    return parts


def build(cat, include_deleted=False):
    """Decide what to restore. Returns (items, not_backed_up).

    One item per path in the library as the catalog last saw it: the newest version of each path, matched
    by content to a copy on a burned or verified disc. So a file that was moved after it was burned comes
    back at its current path, and an edited file comes back as its latest version. Deleted paths are left
    out unless include_deleted. not_backed_up lists paths with no copy on any disc.
    """
    newest = {}
    for f in cat.restore_candidates(include_deleted):       # oldest first, so the newest version wins
        newest[(f["source_label"], f["rel_path"])] = f
    copies = cat.disc_copies()
    items, not_backed_up = [], []
    for (label, rel), f in newest.items():
        target = f"{label}/{rel}"
        copy = copies.get(f["sha256"])
        if not copy:
            not_backed_up.append(target)
            continue
        items.append({"target": target, "size": f["size"], "mtime": f["mtime"], "sha256": f["sha256"],
                      "disc_id": copy[0], "disc_label": copy[1], "disc_path": copy[2],
                      "deleted": bool(f["is_deleted"])})
    items.sort(key=lambda it: (it["disc_id"], it["disc_path"]))      # disc by disc, in on-disc order
    return items, not_backed_up


def preview(cat, include_deleted=False):
    items, not_backed_up = build(cat, include_deleted)
    discs = []
    for it in items:
        if it["disc_label"] not in discs:
            discs.append(it["disc_label"])
    return {"files": len(items), "bytes": sum(it["size"] for it in items), "discs": discs,
            "deleted": sum(it["deleted"] for it in items), "not_backed_up": len(not_backed_up)}


def _copy_checked(src, dst, cancel, on_chunk):
    """Copy src to dst and return the sha256 of what was read."""
    h = hashlib.sha256()
    with open(src, "rb", buffering=0) as fin, open(dst, "wb") as fout:
        while True:
            if cancel and cancel.is_set():
                raise InterruptedError("cancelled")
            data = fin.read(CHUNK)
            if not data:
                break
            h.update(data)
            fout.write(data)
            on_chunk(len(data))
    return h.hexdigest()


def run(cat, dest, locate_disc, include_deleted=False, log=print, progress=None, cancel=None):
    """Copy every file in the restore list into dest/<source folder>/<path>.

    locate_disc(label) returns the folder or drive where that disc can be read (e.g. 'E:\\'), or None to
    stop. Each file is checked against its SHA-256 while it is copied. Existing files are never overwritten:
    one with the right size and time is treated as already restored, anything else is reported.
    Returns a summary dict; summary["problems"] lists what went wrong.
    """
    items, not_backed_up = build(cat, include_deleted)
    s = {"restored": 0, "already_there": 0, "problems": [], "not_backed_up": not_backed_up, "cancelled": False}
    meter = Meter("Restoring", sum(it["size"] for it in items), progress)
    volume = current = None
    for it in items:
        if cancel and cancel.is_set():
            s["cancelled"] = True
            break
        before = meter.done
        try:
            out = _long(os.path.join(dest, *_safe_parts(it["target"])))
            if os.path.lexists(out):
                st = os.stat(out)
                if st.st_size == it["size"] and st.st_mtime_ns // 1_000_000_000 == it["mtime"]:
                    s["already_there"] += 1
                else:
                    s["problems"].append(f"a different file is already there, left alone: {it['target']}")
                continue
            if it["disc_label"] != current:
                volume = locate_disc(it["disc_label"])
                if volume is None:
                    s["cancelled"] = True
                    break
                current = it["disc_label"]
                log(f"Restoring from {current} ...")
            src = _long(os.path.join(volume, *_safe_parts(it["disc_path"])))
            part = out + ".partial"
            os.makedirs(os.path.dirname(out), exist_ok=True)
            try:
                sha = _copy_checked(src, part, cancel, meter.add)
                if sha != it["sha256"]:
                    raise ValueError("checksum mismatch (the disc may be damaged)")
                os.utime(part, (it["mtime"], it["mtime"]))
                os.replace(part, out)
                s["restored"] += 1
            finally:
                if os.path.lexists(part):
                    os.remove(part)
        except InterruptedError:
            s["cancelled"] = True
            break
        except (OSError, ValueError) as e:
            s["problems"].append(f"{it['target']} (from {it['disc_label']}): {e}")
        finally:
            meter.done = before + it["size"]
    meter.report()
    log(f"Restore {'cancelled' if s['cancelled'] else 'finished'}: {s['restored']:,} file(s) restored, "
        f"{s['already_there']:,} already there, {len(s['problems']):,} problem(s), "
        f"{len(not_backed_up):,} not on any disc.")
    return s
