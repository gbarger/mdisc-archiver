"""tkinter UI for M-Disc Archiver."""
import os
import queue
import subprocess
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

import burner
import planner
import restore
import scanner
from catalog import Catalog


def gb(n):
    return f"{n / 1e9:,.1f} GB"


class App:
    def __init__(self, root, catalog_path):
        self.root = root
        self.catalog_path = catalog_path
        self.cat = Catalog(catalog_path)          # used only on the UI thread
        self.events = queue.Queue()
        self.cancel = threading.Event()
        self.busy = False
        self.drives = []
        self.media = None                         # last media_info() for the selected drive

        root.title("M-Disc Archiver")
        root.geometry("980x680")
        root.protocol("WM_DELETE_WINDOW", self.on_close)

        top = ttk.Frame(root, padding=(10, 8))
        top.pack(fill="x")
        ttk.Label(top, text="Burner:").pack(side="left")
        self.drive_var = tk.StringVar()
        self.drive_box = ttk.Combobox(top, textvariable=self.drive_var, state="readonly", width=55)
        self.drive_box.pack(side="left", padx=6)
        self.drive_box.bind("<<ComboboxSelected>>", lambda _: self.check_disc())
        ttk.Button(top, text="Refresh drives", command=self.refresh_drives).pack(side="left")
        ttk.Button(top, text="Check disc", command=self.check_disc).pack(side="left", padx=(6, 0))
        self.media_var = tk.StringVar()
        ttk.Label(top, textvariable=self.media_var, foreground="#444").pack(side="left", padx=(10, 0))
        self.stats_var = tk.StringVar()
        ttk.Label(top, textvariable=self.stats_var, foreground="#444").pack(side="right")

        nb = ttk.Notebook(root)
        nb.pack(fill="both", expand=True, padx=10)
        self._build_archive(nb)
        self._build_search(nb)
        self._build_discs(nb)
        self._build_sources(nb)
        self._build_restore(nb)
        self._build_settings(nb)

        self.status_var = tk.StringVar()
        ttk.Label(root, textvariable=self.status_var, padding=(10, 4, 10, 0)).pack(fill="x")
        bottom = ttk.Frame(root, padding=(10, 6))
        bottom.pack(fill="x")
        self.progress = ttk.Progressbar(bottom, mode="determinate", maximum=100)
        self.progress.pack(side="left", fill="x", expand=True)
        self.cancel_btn = ttk.Button(bottom, text="Cancel", command=self.cancel.set, state="disabled")
        self.cancel_btn.pack(side="left", padx=(8, 0))

        self.refresh_all()
        if burner.IS_WINDOWS:
            self.refresh_drives()
        else:
            self.log("Burning is only available on Windows. Scanning, planning and search still work.")
        root.after(100, self.poll)

    # ---------------------------------------------------------------- tabs
    def _build_archive(self, nb):
        f = ttk.Frame(nb, padding=10)
        nb.add(f, text="Archive")

        steps = ttk.Frame(f)
        steps.pack(fill="x")
        self.btn_scan = ttk.Button(steps, text="1. Scan for new files", command=self.do_scan)
        self.btn_plan = ttk.Button(steps, text="2. Plan next disc", command=self.do_plan)
        self.btn_burn = ttk.Button(steps, text="3. Burn disc", command=self.do_burn)
        self.btn_verify = ttk.Button(steps, text="4. Verify disc", command=self.do_verify_planned)
        for b in (self.btn_scan, self.btn_plan, self.btn_burn, self.btn_verify):
            b.pack(side="left", padx=(0, 6))

        card = ttk.LabelFrame(f, text="Next disc", padding=10)
        card.pack(fill="x", pady=10)
        self.disc_label_var = tk.StringVar(value="—")
        ttk.Label(card, textvariable=self.disc_label_var, font=("Segoe UI", 32, "bold")).pack(side="left", padx=(0, 20))
        info = ttk.Frame(card)
        info.pack(side="left", fill="x", expand=True)
        self.disc_info_var = tk.StringVar(value="No disc planned.")
        ttk.Label(info, textvariable=self.disc_info_var, justify="left").pack(anchor="w")
        alt = ttk.Frame(info)
        alt.pack(anchor="w", pady=(8, 0))
        self.btn_cancel_plan = ttk.Button(alt, text="Cancel plan", command=self.do_cancel_plan)
        self.btn_iso = ttk.Button(alt, text="Save ISO instead…", command=self.do_iso)
        self.btn_folder = ttk.Button(alt, text="Export folder instead…", command=self.do_folder)
        self.btn_mark = ttk.Button(alt, text="Mark burned (burned elsewhere)", command=self.do_mark_burned)
        for b in (self.btn_cancel_plan, self.btn_iso, self.btn_folder, self.btn_mark):
            b.pack(side="left", padx=(0, 6))

        self.log_text = tk.Text(f, height=14, wrap="word", state="disabled")
        self.log_text.pack(fill="both", expand=True)

    def _build_search(self, nb):
        f = ttk.Frame(nb, padding=10)
        nb.add(f, text="Search")
        row = ttk.Frame(f)
        row.pack(fill="x")
        self.search_var = tk.StringVar()
        e = ttk.Entry(row, textvariable=self.search_var)
        e.pack(side="left", fill="x", expand=True)
        e.bind("<Return>", lambda _: self.do_search())
        ttk.Button(row, text="Search", command=self.do_search).pack(side="left", padx=6)
        cols = ("path", "size", "disc", "on_disc_as")
        self.search_tree = ttk.Treeview(f, columns=cols, show="headings")
        for c, w, t in zip(cols, (430, 90, 90, 330), ("File", "Size", "Disc", "Path on disc")):
            self.search_tree.heading(c, text=t)
            self.search_tree.column(c, width=w, anchor="w")
        self.search_tree.pack(fill="both", expand=True, pady=(8, 0))

    def _build_discs(self, nb):
        f = ttk.Frame(nb, padding=10)
        nb.add(f, text="Discs")
        cols = ("label", "status", "files", "size", "created", "burned", "verified")
        self.disc_tree = ttk.Treeview(f, columns=cols, show="headings", selectmode="browse")
        for c, w in zip(cols, (90, 80, 70, 90, 150, 150, 150)):
            self.disc_tree.heading(c, text=c.capitalize())
            self.disc_tree.column(c, width=w, anchor="w")
        self.disc_tree.pack(fill="both", expand=True)
        row = ttk.Frame(f)
        row.pack(fill="x", pady=(8, 0))
        ttk.Button(row, text="Verify selected disc", command=self.do_verify_selected).pack(side="left")
        ttk.Button(row, text="Export catalog.csv", command=self.do_export_csv).pack(side="left", padx=6)

    def _build_sources(self, nb):
        f = ttk.Frame(nb, padding=10)
        nb.add(f, text="Sources")
        ttk.Label(f, text="Folders to back up (photos, videos, ...):").pack(anchor="w")
        self.src_list = tk.Listbox(f, height=10)
        self.src_list.pack(fill="both", expand=True, pady=6)
        row = ttk.Frame(f)
        row.pack(fill="x")
        ttk.Button(row, text="Add folder…", command=self.do_add_source).pack(side="left")
        ttk.Button(row, text="Remove selected", command=self.do_remove_source).pack(side="left", padx=6)

    def _build_restore(self, nb):
        f = ttk.Frame(nb, padding=10)
        nb.add(f, text="Restore")
        ttk.Label(f, justify="left", wraplength=900, text=(
            "Rebuild your library from the discs. Every file comes back at its current place in your folders, "
            "as its latest version, and is checked against its checksum while it is copied. "
            "Files that are already in the destination are never overwritten, so you can stop and continue later."
        )).grid(row=0, column=0, columnspan=3, sticky="w", pady=(0, 10))

        ttk.Label(f, text="Catalog to use:").grid(row=1, column=0, sticky="nw", pady=4)
        self.restore_from_var = tk.StringVar(value="local")
        box = ttk.Frame(f)
        box.grid(row=1, column=1, columnspan=2, sticky="w", padx=8)
        ttk.Radiobutton(box, text="This computer's catalog", variable=self.restore_from_var,
                        value="local").pack(anchor="w")
        ttk.Radiobutton(box, text="The catalog on the disc in the drive (insert your newest disc first)",
                        variable=self.restore_from_var, value="disc").pack(anchor="w")

        ttk.Label(f, text="Restore into folder:").grid(row=2, column=0, sticky="w", pady=4)
        self.restore_dest_var = tk.StringVar()
        pick = ttk.Frame(f)
        pick.grid(row=2, column=1, columnspan=2, sticky="w", padx=8)
        ttk.Entry(pick, textvariable=self.restore_dest_var, width=70).pack(side="left")
        ttk.Button(pick, text="Browse…", command=self.pick_restore_dest).pack(side="left", padx=6)
        f.columnconfigure(2, weight=1)      # spare width goes to the right, not between the columns

        self.restore_deleted_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(f, text="Also restore files that were deleted from your folders after they were burned",
                        variable=self.restore_deleted_var).grid(row=3, column=1, columnspan=2, sticky="w",
                                                                padx=8, pady=4)

        row = ttk.Frame(f)
        row.grid(row=4, column=1, columnspan=2, sticky="w", padx=8, pady=10)
        self.btn_restore_preview = ttk.Button(row, text="Preview", command=self.do_restore_preview)
        self.btn_restore = ttk.Button(row, text="Start restore", command=self.do_restore)
        self.btn_restore_preview.pack(side="left")
        self.btn_restore.pack(side="left", padx=6)
        self.restore_info_var = tk.StringVar(value="Preview shows how many files and which discs are needed.")
        ttk.Label(f, textvariable=self.restore_info_var, justify="left", wraplength=900,
                  foreground="#444").grid(row=5, column=0, columnspan=3, sticky="w")

    def _build_settings(self, nb):
        f = ttk.Frame(nb, padding=10)
        nb.add(f, text="Settings")
        self.set_vars = {}
        fields = [
            ("capacity_bytes", "Disc capacity (bytes). Measured from a blank disc in the burner"),
            ("reserve_bytes", "Space kept free for the index and filesystem (bytes)"),
        ]
        for i, (key, text) in enumerate(fields):
            ttk.Label(f, text=text).grid(row=i, column=0, sticky="w", pady=4)
            v = tk.StringVar(value=self.cat.get(key))
            ttk.Entry(f, textvariable=v, width=50).grid(row=i, column=1, sticky="w", padx=8)
            self.set_vars[key] = v
        ttk.Label(f, text="Files and folders that are never backed up (.DS_Store, Thumbs.db, ...)").grid(
            row=2, column=0, sticky="w", pady=4)
        ttk.Button(f, text="Edit ignore list…", command=self.edit_ignore_list).grid(row=2, column=1, sticky="w", padx=8)
        self.verify_var = tk.BooleanVar(value=self.cat.get("verify_after_burn") == "1")
        ttk.Checkbutton(f, text="Verify every file after burning", variable=self.verify_var).grid(
            row=3, column=0, columnspan=2, sticky="w", pady=4)
        ttk.Button(f, text="Save settings", command=self.do_save_settings).grid(row=4, column=0, sticky="w", pady=8)
        ttk.Label(f, text=f"Catalog: {self.catalog_path}").grid(row=5, column=0, columnspan=2, sticky="w", pady=(16, 0))
        ttk.Button(f, text="Open catalog folder", command=self.open_catalog_folder).grid(row=6, column=0, sticky="w")
        ttk.Label(f, text="Keep a copy of this folder in another backup too (cloud, external drive).",
                  foreground="#666").grid(row=7, column=0, columnspan=2, sticky="w")

    # ------------------------------------------------------------- helpers
    def log(self, msg):
        self.log_text.configure(state="normal")
        self.log_text.insert("end", msg + "\n")
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def current_drive(self):
        i = self.drive_box.current()
        return self.drives[i] if 0 <= i < len(self.drives) else None

    def selected_drive(self):
        drive = self.current_drive()
        if not drive:
            messagebox.showwarning("No burner", "Choose a burner drive at the top of the window first.")
        return drive

    def refresh_all(self):
        s = self.cat.stats()
        usable = self.cat.usable_bytes()
        need = -(-s["pending_bytes"] // usable) if s["pending_bytes"] else 0
        self.stats_var.set(f"On disc: {s['archived_files']:,} files ({gb(s['archived_bytes'])}) on {s['discs']} discs   |   "
                           f"Not yet backed up: {s['pending_files']:,} files ({gb(s['pending_bytes'])}, ~{need} disc(s))")
        d = self.cat.planned_disc()
        if d:
            self.disc_label_var.set(d["label"])
            n = len(self.cat.disc_contents(d["id"]))
            text = f"{n:,} files, {gb(d['bytes_used'])}.\nWrite \"{d['label']}\" on the disc after burning."
            m = self.media
            if m and m.get("writable") and m.get("blank") and d["bytes_used"] > m["free_bytes"]:
                text += (f"\nToo big for the disc in the drive ({gb(m['free_bytes'])} free). "
                         "Cancel the plan and plan again with this disc inserted.")
            self.disc_info_var.set(text)
        else:
            self.disc_label_var.set("—")
            self.disc_info_var.set("No disc planned. Scan, then click 'Plan next disc'.")
        self.disc_tree.delete(*self.disc_tree.get_children())
        for r in self.cat.discs():
            self.disc_tree.insert("", "end", iid=str(r["id"]), values=(
                r["label"], r["status"], r["file_count"], gb(r["bytes_used"]),
                r["created_at"] or "", r["burned_at"] or "", r["verified_at"] or ""))
        self.src_list.delete(0, "end")
        self.sources = self.cat.active_sources()
        for s in self.sources:
            self.src_list.insert("end", f"{s['label']}   —   {s['path']}")
        self.update_buttons()

    def update_buttons(self):
        planned = self.cat.planned_disc() is not None
        win = burner.IS_WINDOWS

        def st(b, ok):
            b.configure(state="normal" if ok and not self.busy else "disabled")
        st(self.btn_scan, True)
        st(self.btn_plan, not planned)
        st(self.btn_burn, planned and win)
        st(self.btn_iso, planned and win)
        st(self.btn_folder, planned)
        st(self.btn_mark, planned)
        st(self.btn_cancel_plan, planned)
        st(self.btn_verify, win)
        st(self.btn_restore_preview, True)
        st(self.btn_restore, True)
        self.cancel_btn.configure(state="normal" if self.busy else "disabled")

    # --------------------------------------------------- background jobs
    def run_job(self, title, fn):
        """Run fn(cat, emit) on a worker thread with its own DB connection."""
        if self.busy:
            return
        self.busy = True
        self.cancel.clear()
        self.progress.configure(mode="determinate", value=0)
        self.update_buttons()
        self.log(f"--- {title} ---")

        def worker():
            cat = Catalog(self.catalog_path)
            try:
                fn(cat, lambda kind, payload=None: self.events.put((kind, payload)))
                self.events.put(("done", None))
            except Exception as e:  # report every failure in the UI
                self.events.put(("error", str(e)))
            finally:
                cat.close()
        threading.Thread(target=worker, daemon=True).start()

    def poll(self):
        try:
            while True:
                kind, payload = self.events.get_nowait()
                if kind == "log":
                    self.log(payload)
                elif kind == "progress":
                    self.progress.stop()
                    self.progress.configure(mode="determinate", value=payload)
                elif kind == "status":
                    text, pct = payload
                    self.status_var.set(text)
                    if pct is None:
                        if str(self.progress["mode"]) != "indeterminate":
                            self.progress.configure(mode="indeterminate")
                            self.progress.start(15)
                    else:
                        self.progress.stop()
                        self.progress.configure(mode="determinate", value=pct)
                elif kind == "spin":
                    self.progress.configure(mode="indeterminate")
                    self.progress.start(15)
                elif kind == "info":
                    messagebox.showinfo("M-Disc Archiver", payload)
                elif kind == "drives":
                    self.drives = payload
                    self.drive_box["values"] = [f"{d.get('volume') or '?'}  {d.get('name', '')}" for d in payload]
                    if payload and self.drive_box.current() < 0:
                        self.drive_box.current(0)
                elif kind == "restore_info":
                    self.restore_info_var.set(payload)
                elif kind == "media":
                    self.media = payload
                    self.media_var.set(burner.describe_media(payload))
                    self.set_vars["capacity_bytes"].set(self.cat.get("capacity_bytes"))
                elif kind in ("done", "error"):
                    self.busy = False
                    self.status_var.set("")
                    self.progress.stop()
                    self.progress.configure(mode="determinate", value=0 if kind == "error" else 100)
                    if kind == "error":
                        self.log("ERROR: " + payload)
                        messagebox.showerror("M-Disc Archiver", payload)
                    self.refresh_all()
        except queue.Empty:
            pass
        self.root.after(100, self.poll)

    @staticmethod
    def ps_event_handler(emit, label="disc"):
        first = {}      # time and byte count of the first "write" event, for the speed

        def handle(ev):
            t = ev.get("type")
            if t == "write":
                done, total = ev["done"], max(ev["total"], 1)
                now = time.monotonic()
                first.setdefault("t", now)
                first.setdefault("done", done)
                if done >= total:
                    emit("log", "All files written. Finishing the disc; this can take a few minutes. "
                                "Do not unplug the drive.")
                    emit("status", (f"Finishing {label} ...", None))
                    return
                rate = (done - first["done"]) / max(now - first["t"], 0.001)
                left = f", about {scanner._fmt_time((total - done) / rate)} left" if rate > 0 else ""
                emit("status", (f"Writing {label}: {done / 1e9:,.1f} of {total / 1e9:,.1f} GB, "
                                f"{rate / 1e6:,.1f} MB/s{left}   |   {ev.get('file', '')}", 100 * done / total))
            elif t == "file":
                size = ev.get("size", 0)
                emit("log", f"  Writing {ev.get('file', '')} "
                            f"({gb(size) if size >= 1e8 else f'{size / 1e6:,.1f} MB'})")
            elif t == "progress":
                emit("progress", ev.get("pct", 0))
            elif t == "stage":
                emit("progress", ev["done"] * 100 // max(ev["total"], 1))
            elif t == "phase":
                emit("log", ev.get("msg", ""))
                if ev.get("spin"):
                    emit("spin")
            elif t in ("log", "error"):
                emit("log", ev.get("msg", ""))
        return handle

    # ------------------------------------------------------------ actions
    @staticmethod
    def _check_media(cat, emit, drive):
        """Read the disc in the drive and, if it's blank, use its free space as the disc capacity."""
        log = lambda m: emit("log", m)
        try:
            info = burner.media_info(drive["id"])
        except RuntimeError as e:
            log(f"Couldn't read the disc in the drive: {e}")
            return None
        burner.use_disc_capacity(cat, info, log)
        emit("media", info)
        log("Disc in drive: " + burner.describe_media(info))
        return info

    def refresh_drives(self):
        i = max(self.drive_box.current(), 0)

        def job(cat, emit):
            drives = burner.list_drives()
            emit("drives", drives)
            emit("log", f"Found {len(drives)} burner(s).")
            if drives:
                self._check_media(cat, emit, drives[min(i, len(drives) - 1)])
        self.run_job("Looking for burners", job)

    def check_disc(self):
        drive = self.selected_drive()
        if drive:
            self.run_job("Checking the disc in the drive", lambda cat, emit: self._check_media(cat, emit, drive))

    def do_scan(self):
        if not self.cat.active_sources():
            messagebox.showinfo("No sources", "Add your photo/video folders on the Sources tab first.")
            return

        def job(cat, emit):
            emit("spin")
            new, errors = scanner.scan(cat, log=lambda m: emit("log", m), cancel=self.cancel,
                                       progress=lambda text, pct: emit("status", (text, pct)))
            emit("log", f"Scan done: {new:,} new or changed file(s), {errors} unreadable.")
        self.run_job("Scanning", job)

    def do_plan(self):
        if not self.cat.pending_files():
            messagebox.showinfo("Nothing to do", "Everything is already backed up. Run Scan to look for new files.")
            return

        drive = self.current_drive() if burner.IS_WINDOWS else None

        def job(cat, emit):
            log = lambda m: emit("log", m)
            info = self._check_media(cat, emit, drive) if drive else None
            if not (info and info.get("writable") and info.get("blank")):
                log(f"No blank disc in the burner, so planning for the saved capacity of "
                    f"{gb(int(cat.get('capacity_bytes')))}. Insert a blank disc first to measure it.")
            d, oversized, changed = planner.plan_disc(cat, log, self.cancel,
                                                      progress=lambda text, pct: emit("status", (text, pct)))
            for f in oversized:
                log(f"Too big for one disc, skipped: {f['source_label']}/{f['rel_path']} ({gb(f['size'])})")
            if changed:
                log(f"{changed:,} file(s) changed since the last scan and were left out. Run Scan to include them.")
            if d:
                log(f"Planned {d['label']}: {len(cat.disc_contents(d['id'])):,} files, {gb(d['bytes_used'])}.")
            elif not self.cancel.is_set():
                emit("info", "Nothing to put on a disc: everything left is already backed up, too big, "
                             "or changed since the last scan.")
        self.run_job("Planning next disc", job)

    def do_cancel_plan(self):
        d = self.cat.planned_disc()
        if d and messagebox.askyesno("Cancel plan", f"Discard the plan for {d['label']}? (Nothing has been burned.)"):
            self.cat.cancel_plan(d["id"])
            self.refresh_all()

    def do_burn(self):
        d = self.cat.planned_disc()
        drive = self.selected_drive()
        if not d or not drive:
            return
        if not messagebox.askokcancel("Burn", f"Insert a blank disc in {drive.get('volume')} and click OK to burn {d['label']}."):
            return
        verify_after = self.cat.get("verify_after_burn") == "1"

        def job(cat, emit):
            log = lambda m: emit("log", m)
            info = self._check_media(cat, emit, drive)
            if info and info.get("writable"):
                if not info["blank"]:
                    raise RuntimeError("The disc in the drive is not blank. Insert a blank disc.")
                if d["bytes_used"] > info["free_bytes"]:
                    raise RuntimeError(f"{d['label']} holds {gb(d['bytes_used'])} but the disc in the drive has only "
                                       f"{gb(info['free_bytes'])} free. Click 'Cancel plan', then 'Plan next disc' "
                                       "with this disc in the drive so the plan fits it.")
            manifest, index_dir = burner.prepare(cat, d, log)
            burner.burn(manifest, index_dir, d["label"], drive["id"], self.ps_event_handler(emit, d["label"]))
            cat.set_status(d["id"], "burned")
            cat.export_csv(os.path.join(os.path.dirname(cat.path), "catalog.csv"))
            log(f"{d['label']} burned. Write \"{d['label']}\" on the disc.")
            if verify_after:
                self._verify_job(cat, emit, cat.disc(d["id"]), drive, reload=True)
        self.run_job(f"Burning {d['label']}", job)

    def _verify_job(self, cat, emit, d, drive, reload=False):
        log = lambda m: emit("log", m)
        volume = drive.get("volume")
        if not volume:
            raise RuntimeError("The drive has no drive letter, so the disc can't be read back.")
        if reload:
            log("Ejecting and reloading the disc so Windows reads it fresh...")
            try:
                burner.eject_and_reload(drive["id"], self.ps_event_handler(emit))
            except RuntimeError as e:
                log(f"Eject/reload failed: {e}")
            emit("spin")
            if not burner.wait_for_disc(volume, d["label"]):
                emit("info", f"Couldn't read {d['label']} yet. Reinsert the disc, then click "
                             "'Verify selected disc' on the Discs tab.")
                return
        emit("progress", 0)
        problems = burner.verify(cat, d, volume, log, cancel=self.cancel,
                                 progress=lambda text, pct: emit("status", (text, pct)))
        if problems:
            for p in problems[:50]:
                log("  " + p)
            cat.set_status(d["id"], "failed")
            emit("info", f"{d['label']} FAILED verification ({len(problems)} problem(s)). Its files will go "
                         "on a future disc. Mark this disc as bad.")
        else:
            cat.set_status(d["id"], "verified")
            cat.export_csv(os.path.join(os.path.dirname(cat.path), "catalog.csv"))
            emit("info", f"{d['label']} verified: every file matches.")

    def do_verify_planned(self):
        # "Verify" on the Archive tab: the most recent burned-but-unverified disc.
        rows = [r for r in self.cat.discs() if r["status"] == "burned"]
        if not rows:
            messagebox.showinfo("Verify", "No burned, unverified disc. Use the Discs tab to re-verify any disc.")
            return
        self._start_verify(rows[-1])

    def do_verify_selected(self):
        sel = self.disc_tree.selection()
        if not sel:
            messagebox.showinfo("Verify", "Select a disc in the list first.")
            return
        d = self.cat.disc(int(sel[0]))
        if d["status"] == "planned":
            messagebox.showinfo("Verify", "That disc hasn't been burned yet.")
            return
        self._start_verify(d)

    def _start_verify(self, d):
        drive = self.selected_drive()
        if not drive:
            return
        if not messagebox.askokcancel("Verify", f"Insert disc {d['label']} in {drive.get('volume')} and click OK."):
            return
        self.run_job(f"Verifying {d['label']}", lambda cat, emit: self._verify_job(cat, emit, d, drive))

    def do_iso(self):
        d = self.cat.planned_disc()
        out = filedialog.asksaveasfilename(defaultextension=".iso", initialfile=f"{d['label']}.iso",
                                           filetypes=[("Disc image", "*.iso")])
        if not out:
            return

        def job(cat, emit):
            manifest, index_dir = burner.prepare(cat, d, lambda m: emit("log", m))
            burner.make_iso(manifest, index_dir, d["label"], out, self.ps_event_handler(emit))
            emit("info", f"Saved {out}.\nBurn it with ImgBurn or Windows Disc Image Burner, then click "
                         "'Mark burned' and verify the disc.")
        self.run_job(f"Saving ISO for {d['label']}", job)

    def do_folder(self):
        d = self.cat.planned_disc()
        dest = filedialog.askdirectory(title="Folder to copy the disc's files into (needs up to 100 GB free)")
        if not dest:
            return

        def job(cat, emit):
            log = lambda m: emit("log", m)
            _, index_dir = burner.prepare(cat, d, log)
            emit("spin")
            out = burner.export_folder(cat, d, index_dir, dest, log, self.cancel)
            emit("info", f"Copied to {out}.\nBurn the CONTENTS of that folder as a UDF disc labelled {d['label']} "
                         "(e.g. ImgBurn 'Write files/folders to disc'), then click 'Mark burned' and verify.")
        self.run_job(f"Exporting {d['label']}", job)

    def do_mark_burned(self):
        d = self.cat.planned_disc()
        if d and messagebox.askyesno("Mark burned", f"Did you burn {d['label']} with another program?"):
            self.cat.set_status(d["id"], "burned")
            self.cat.export_csv(os.path.join(os.path.dirname(self.cat.path), "catalog.csv"))
            self.log(f"{d['label']} marked as burned. Click 'Verify disc' to check it.")
            self.refresh_all()

    # ------------------------------------------------------------ restore
    def pick_restore_dest(self):
        path = filedialog.askdirectory(title="Folder to restore your files into")
        if path:
            self.restore_dest_var.set(os.path.normpath(path))

    def _restore_volume(self):
        """Where discs are read from: the selected drive, or a folder if there is no drive."""
        drive = self.current_drive()
        if drive and drive.get("volume"):
            return drive["volume"]
        return filedialog.askdirectory(title="Where can the discs be read? (drive or folder)") or None

    def _restore_catalog(self, cat, from_disc, volume, log):
        """The catalog to restore from: the job's own, or a copy of the one on the disc in the drive."""
        if not from_disc:
            return cat
        path, label = burner.copy_disc_catalog(volume, os.path.dirname(os.path.abspath(self.catalog_path)))
        log(f"Using the catalog from disc {label}.")
        return Catalog(path)

    @staticmethod
    def _restore_summary(p, include_deleted):
        text = f"{p['files']:,} files, {gb(p['bytes'])}, from {len(p['discs'])} disc(s)"
        if p["discs"]:
            text += ": " + ", ".join(p["discs"][:12]) + (" …" if len(p["discs"]) > 12 else "")
        if include_deleted:
            text += f"\nIncludes {p['deleted']:,} deleted file(s)."
        if p["not_backed_up"]:
            text += f"\n{p['not_backed_up']:,} file(s) in the catalog are not on any disc yet and can't be restored."
        return text

    def do_restore_preview(self):
        from_disc = self.restore_from_var.get() == "disc"
        volume = self._restore_volume() if from_disc else None
        if from_disc and not volume:
            return
        include_deleted = self.restore_deleted_var.get()

        def job(cat, emit):
            log = lambda m: emit("log", m)
            rcat = self._restore_catalog(cat, from_disc, volume, log)
            try:
                text = self._restore_summary(restore.preview(rcat, include_deleted), include_deleted)
            finally:
                if rcat is not cat:
                    rcat.close()
            log(text)
            emit("restore_info", text)
        self.run_job("Restore preview", job)

    def do_restore(self):
        dest = self.restore_dest_var.get().strip()
        if not dest:
            messagebox.showinfo("Restore", "Choose the folder to restore into first.")
            return
        from_disc = self.restore_from_var.get() == "disc"
        volume = self._restore_volume()
        if not volume:
            return
        include_deleted = self.restore_deleted_var.get()
        if not messagebox.askokcancel("Restore", f"Restore your files into\n{dest}\n\nDiscs are read from {volume}. "
                                                 "You'll be asked for each disc in turn. "
                                                 "Existing files are not overwritten."):
            return

        def job(cat, emit):
            log = lambda m: emit("log", m)

            def locate(label):
                if burner.disc_label_at(volume) != label:
                    emit("status", (f"Waiting for disc {label} in {volume} ...", None))
                    emit("info", f"Insert disc {label} in {volume}.\n"
                                 "The restore continues by itself once the disc is read.")
                    if not burner.wait_for_disc(volume, label, timeout=None, cancel=self.cancel):
                        return None
                return volume

            rcat = self._restore_catalog(cat, from_disc, volume, log)
            try:
                s = restore.run(rcat, dest, locate, include_deleted, log, cancel=self.cancel,
                                progress=lambda text, pct: emit("status", (text, pct)))
            finally:
                if rcat is not cat:
                    rcat.close()
            for p in s["problems"][:50]:
                log("  " + p)
            if len(s["problems"]) > 50:
                log(f"  ... and {len(s['problems']) - 50:,} more problem(s).")
            text = (f"{'Restore stopped' if s['cancelled'] else 'Restore finished'}: {s['restored']:,} file(s) "
                    f"restored, {s['already_there']:,} already there, {len(s['problems']):,} problem(s).")
            if s["not_backed_up"]:
                text += f"\n{len(s['not_backed_up']):,} file(s) were never burned to a disc and couldn't be restored."
            if s["cancelled"]:
                text += "\nStart the restore again to continue where it stopped."
            emit("restore_info", text)
            emit("info", text)
        self.run_job(f"Restoring into {dest}", job)

    def do_search(self):
        self.search_tree.delete(*self.search_tree.get_children())
        term = self.search_var.get().strip()
        if not term:
            return
        for r in self.cat.search(term):
            name = r["path"] + ("   (deleted)" if r["is_deleted"] else "" if r["present"] else "   (old version)")
            self.search_tree.insert("", "end", values=(
                name, gb(r["size"]) if r["size"] >= 1e8 else f"{r['size'] / 1e6:,.1f} MB",
                r["disc_label"] or "not on disc yet", r["disc_path"] or ""))

    def do_export_csv(self):
        out = filedialog.asksaveasfilename(defaultextension=".csv", initialfile="catalog.csv")
        if out:
            self.cat.export_csv(out)
            self.log(f"Exported {out}")

    def do_add_source(self):
        path = filedialog.askdirectory(title="Choose a folder to back up")
        if path:
            self.cat.add_source(path)
            self.refresh_all()

    def do_remove_source(self):
        sel = self.src_list.curselection()
        if sel and messagebox.askyesno("Remove", "Stop backing up this folder? Discs already burned are kept in the catalog."):
            self.cat.remove_source(self.sources[sel[0]]["id"])
            self.refresh_all()

    def do_save_settings(self):
        try:
            for key in ("capacity_bytes", "reserve_bytes"):
                int(self.set_vars[key].get())
        except ValueError:
            messagebox.showerror("Settings", "Capacity and reserve must be whole numbers of bytes.")
            return
        for key, v in self.set_vars.items():
            self.cat.set(key, v.get().strip())
        self.cat.set("verify_after_burn", "1" if self.verify_var.get() else "0")
        self.log("Settings saved.")
        self.refresh_all()

    def edit_ignore_list(self):
        win = tk.Toplevel(self.root)
        win.title("Ignore list")
        win.geometry("560x600")
        win.transient(self.root)
        ttk.Label(win, text=self.cat.ignore_path(), foreground="#666", padding=(10, 8, 10, 4)).pack(anchor="w")
        text = tk.Text(win, wrap="none", undo=True, font=("Consolas", 10))
        text.insert("1.0", self.cat.ignore_text())
        text.pack(fill="both", expand=True, padx=10)
        row = ttk.Frame(win, padding=10)
        row.pack(fill="x")

        def save():
            self.cat.save_ignore_text(text.get("1.0", "end-1c"))
            self.log("Ignore list saved. It applies to the next scan.")
            win.destroy()
        ttk.Button(row, text="Save", command=save).pack(side="right")
        ttk.Button(row, text="Cancel", command=win.destroy).pack(side="right", padx=6)

    def open_catalog_folder(self):
        folder = os.path.dirname(os.path.abspath(self.catalog_path))
        if burner.IS_WINDOWS:
            os.startfile(folder)
        else:
            subprocess.run(["open", folder])

    def on_close(self):
        if self.busy and not messagebox.askyesno("Quit", "A job is running. Quit anyway? (Never quit during a burn.)"):
            return
        self.root.destroy()


def main(catalog_path):
    root = tk.Tk()
    try:
        ttk.Style().theme_use("vista")
    except tk.TclError:
        pass
    App(root, catalog_path)
    root.mainloop()
