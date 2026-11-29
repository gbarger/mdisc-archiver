# M-Disc Archiver
This application is designed to write 100 GB M-Discs on Windows. It writes new files to the M-Disc discs. Only changed files are written again. A SQLite catalog is used to store all files on all discs. Every single M-Disc always has a copy of this catalog.

## Why?
This is one tool you can use to help you with the 3-2-1 backpu strategy: https://www.backblaze.com/blog/the-3-2-1-backup-strategy/

## Setup (Windows)
1. Install Python 3 from https://www.python.org/downloads/windows/ (the standard installer includes the Tk window toolkit) or chocolatey, or something similar.
2. Copy the `mdisc-archiver` folder anywhere, for example `C:\Tools\mdisc-archiver`.
3. Double-click `run.bat`.

Burning uses Windows' built-in IMAPI2 burning service through `burn_windows.ps1`, so no burning software is needed.

## Workflow
1. **Sources tab:** add your folders.
2. **Archive tab → 1. Scan:** lists your folders and finds new or changed files. It doesn't read file contents, so it takes seconds even for a large library.
3. **2. Plan next disc:** fills the next disc (`MD-0001`, `MD-0002`, …) with files that aren't backed up yet. It fingerprints (SHA-256) only the files picked for that disc, about 100 GB, which takes roughly 10–30 minutes depending on your drive. Files whose content is already on a disc (moved, renamed or copied) are skipped and the space goes to other files. If you cancel, the fingerprints done so far are kept.
4. **3. Burn disc:** insert a blank disc and confirm. Burning 100 GB can take an hour or more. The status line shows how much has been written, the speed, the time left and the file being written; the log lists the files as they go on the disc.
5. **4. Verify:** by default this runs automatically after a burn. It reads every file back and checks its checksum. A full 100 GB disc takes about an hour, because the drive has to read the whole disc; the status line shows the speed and time left.
6. Write the disc number (e.g. `MD-0001`) on the disc with a disc-safe marker.

Repeat whenever you add files. **Search tab** tells you which disc holds a file, with no disc inserted.

## What's on each disc
```
Photos\2024\...           your files, exactly as they are in your folders
_index\catalog.sqlite     catalog of every disc burned so far, including this one
_index\catalog.csv        the same list as a spreadsheet
_index\DISC_LABEL.txt     the disc number
_index\README.txt
```
Any disc can tell you where every file is. The newest disc has the most complete index.

## Good to know
- **Disc capacity** is measured from the blank disc in the burner when the app starts, when you click **Check disc**, and before planning and burning. A blank 100 GB BD-R reports about 96.9 GB (Windows shows this as 90.2 GB because it counts in GiB). Without a blank disc in the drive, the last measured capacity is used. **Burn** refuses a disc that is too small for the planned disc, before anything is written.
- **Network folders (NAS):** files are opened one at a time while the disc is written, rather than all at once, so large discs from network shares work. If a file still can't be added, the error names the file, its details and an error code.
- **Catalog location:** `%USERPROFILE%\MDiscArchive\catalog.sqlite`. Back up this folder somewhere else too (cloud, external drive). You can use a different file with `pyw mdisc_archiver.py --catalog D:\path\catalog.sqlite`.
- **Moved or renamed files** aren't burned again, because files are matched by content. Search shows both the current path and the path on the disc.
- **Edited files** are burned again as a new version, at the same path, on the next disc. The old version stays listed on its original disc.
- **"Not yet backed up"** can count a few too many files until they're fingerprinted, because moved files and copies are only recognized when a disc is planned. For the same reason, Search finds a moved file's disc only after that.
- **Failed verification:** the disc is marked `failed` and its files go on the next disc. Throw away or mark the bad disc.
- **Ignored files:** Settings tab → **Edit ignore list…** opens `ignore.txt` (next to the catalog), one pattern per line. It comes preloaded with common Windows, Mac and NAS clutter (`Thumbs.db`, `desktop.ini`, `.DS_Store`, `._*`, `@eaDir`, …). Matching ignores upper/lower case. Files that were already scanned but now match the list are dropped from "not yet backed up" on the next full scan.

## Restoring everything
Use the **Restore tab**: choose a folder to restore into and click **Start restore**. The app asks for each disc in turn and rebuilds your library as the catalog last saw it:
- Every file comes back as `<folder name>/<path inside that folder>`, the same layout as on your computer.
- A file that was **moved or renamed** after it was burned comes back at its current location.
- An **edited file** comes back as its latest version.
- **Duplicate copies** come back at every path, although they were burned once.
- **Deleted files** are left out. Tick "Also restore files that were deleted" to bring them back too.
- Every file is checked against its checksum while it is copied. Files already in the destination are never overwritten, so a restore can be stopped and continued later.

**Preview** shows how many files and which discs are needed. Files that were never burned can't be restored and are counted separately.

**On a new or wiped computer** (no catalog): install the app, insert your newest disc, and choose "The catalog on the disc in the drive". The app copies the catalog from the disc and restores from that. It reflects your library as it was when that disc was burned.

Without the app, every disc is still plain files and folders: copy the discs into one folder in order, oldest (`MD-0001`) first, and let newer files overwrite older ones. Done that way, moved files end up at their old location and deleted files come back.

**How deleted files are tracked:** when a scan finishes and a file is no longer in its folder, the catalog marks it deleted. An edited file is not "deleted"; its old version is just replaced. If a whole source folder suddenly looks empty (an unplugged drive or unmounted share), nothing is marked deleted and the scan warns you instead. Search shows deleted files as "(deleted)".

## First-time test (recommended)
IMAPI2 support for 100 GB BDXL media varies by drive, so test before archiving your whole library:
1. Use `--catalog C:\temp\test.sqlite` and add a small test folder.
2. Scan → Plan → **Save ISO instead…** and open the ISO in Explorer to check the files.
3. Burn one real disc and let it verify.

## If Windows burning doesn't work with your drive
- **Save ISO instead…:** writes a disc image. Burn it with ImgBurn or Windows Disc Image Burner.
- **Export folder instead…:** copies the disc's files (up to 100 GB) into a folder. Burn that folder's *contents* as a UDF disc with the label shown (e.g. ImgBurn → "Write files/folders to disc").

After either one, click **Mark burned**, insert the disc, and click **Verify disc**.

## Development
`python -m unittest tests/test_core.py`
