"""Choose which pending files go on the next disc."""
import os
import time

import scanner

BLOCK = 2048  # UDF sector size


def space_on_disc(size):
    """Bytes a file really takes on a UDF disc: data rounded up to a sector, plus a file-entry sector."""
    return -(-size // BLOCK) * BLOCK + BLOCK


def plan_disc(cat, log=print, cancel=None, progress=None):
    """Fill the next disc, fingerprinting only the files picked for it.

    First-fit in path order. A file that isn't fingerprinted yet holds a reservation while it is read. If it
    turns out to be on a disc already (moved, renamed or a duplicate copy), its space is released and the files
    that didn't fit are tried again. Returns (disc or None, oversized files, number of files changed since scan).
    """
    progress = progress or (lambda text, pct: None)
    usable = cat.usable_bytes()
    pending = cat.pending_files()
    taken = cat.disc_shas()
    target = max(min(usable, sum(f["size"] for f in pending)), 1)
    order = {f["id"]: n for n, f in enumerate(pending)}
    chosen, oversized, waiting = {}, [], []     # chosen: sha -> file; the first path wins among copies
    used = reserved = files_read = dupes = changed = 0
    freed = False
    queue, i = pending, 0
    last_commit = time.monotonic()

    def choose(f, sha, need):
        nonlocal used
        chosen[sha] = f
        used += need

    def next_item():
        nonlocal queue, i, freed, reserved, changed
        while True:
            if i >= len(queue):
                if not (waiting and freed):
                    return None
                queue, i, freed = waiting[:], 0, False      # space was released: try the leftovers again
                waiting.clear()
            f = queue[i]
            i += 1
            need = space_on_disc(f["size"])
            if need > usable:
                oversized.append(f)
            elif used + reserved + need > usable:
                waiting.append(f)
            elif f["sha256"] is not None:
                if f["sha256"] not in chosen:
                    choose(f, f["sha256"], need)
            else:
                path = os.path.join(f["source_path"], *f["rel_path"].split("/"))
                try:
                    st = os.stat(path)
                    unchanged = st.st_size == f["size"] and st.st_mtime_ns // 1_000_000_000 == f["mtime"]
                except OSError:
                    unchanged = False
                if unchanged:
                    reserved += need
                    return path, (f, need)
                changed += 1
                if changed <= 20:
                    log(f"  Changed or missing since the last scan, left out: {path}")

    def on_done(payload, sha, error):
        nonlocal reserved, files_read, dupes, freed
        f, need = payload
        reserved -= need
        if error:
            log(f"  Could not read {error.filename or f['rel_path']}: {error}")
            return
        cat.set_sha(f["id"], sha)
        files_read += 1
        if sha in taken or sha in chosen:
            dupes += 1
            freed = True
            if sha in chosen and order[f["id"]] < order[chosen[sha]["id"]]:
                chosen[sha] = f                         # same content and size: keep the earlier path
        else:
            choose(f, sha, need)

    def report(done_bytes, rate):
        nonlocal last_commit
        if time.monotonic() - last_commit > scanner.COMMIT_EVERY:
            cat.commit()
            last_commit = time.monotonic()
        filled = min(used, target)
        left = f", about {scanner._fmt_time((target - filled) / rate)} left" if rate > 0 else ""
        progress(f"Fingerprinting for the next disc: {filled / 1e9:,.1f} of ~{target / 1e9:,.1f} GB filled, "
                 f"{files_read:,} files read, {rate / 1e6:,.0f} MB/s{left}", 100 * filled / target)

    finished = scanner.hash_parallel(next_item, on_done, cancel, report)
    cat.commit()
    if changed > 20:
        log(f"  ... and {changed - 20:,} more changed or missing files.")
    if not finished:
        log("Planning cancelled. Fingerprints so far are saved, so the next plan starts faster.")
        return None, oversized, changed
    if dupes:
        log(f"  {dupes:,} file(s) are already on a disc (moved, renamed or duplicate copies) and were skipped.")
    if not chosen:
        return None, oversized, changed
    return cat.create_disc(sorted(chosen.values(), key=lambda f: order[f["id"]]), used), oversized, changed
