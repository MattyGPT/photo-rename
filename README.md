# photo-rename

Fast, safe, in-place photo and video filename standardizer using **EXIF / QuickTime** metadata (`exiftool`), with friendly camera names, sub-second burst collision handling, paired sidecar support, two-phase atomic renames, full `--undo`, and an incremental 12-hour `systemd --user` timer.

## Naming Format

- **Standard:** `YYYYMMDD-hhmmss_Camera.ext` *(or `YYYYMMDD-hhmmss.ext` when camera metadata is absent)*
  - Example: `20260517-082916_Sony-a7CR.jpg`, `20250519-092242_iPhone-16-Pro-Max.mov`
- **Same-second bursts / collisions:**
  - Uses EXIF sub-seconds when available: `20100511-111437.16_Nikon-D200.jpg`, `20100511-111437.81_Nikon-D200.jpg`
  - Falls back to `-02`, `-03` when sub-seconds are missing or still identical
- **Normalized lowercase extensions:** `.JPG` / `.jpeg` → `.jpg`, `.TIF` / `.tiff` → `.tif`, `.MOV` → `.mov`, `.PNG` → `.png`, `.HEIC` → `.heic`, `.ARW` → `.arw`

---

## Features & Safety

- **Strictly in-place:** never moves files across directories and never deletes anything.
- **Two-phase atomic renames:** stages renames through temporary names within the same directory so cyclic or case-only renames (`.JPG` → `.jpg`) never clobber files on case-insensitive sync peers (Synology Drive, macOS, Windows).
- **Paired file locking:** keeps RAW+JPEG (`.arw`+`.jpg`), Apple Live Photos (`.heic`/`.jpg`+`.mov`), camera `.avi`+`.thm`, and Apple `.aae` / `.xmp` edit sidecars locked to the exact same base stem.
- **Accurate video local timestamps:** uses `exiftool -api QuickTimeUTC` so QuickTime/MP4 UTC `CreateDate` fields convert cleanly to local time while preserving timezone-tagged `CreationDate`.
- **Friendly camera aliases (`cameras.json`):** maps cryptic EXIF model strings (e.g., `SONY|ILCE-7CR` → `Sony-a7CR`, `samsung|SM-G998U` → `Samsung-Galaxy-S21-Ultra`, `Canon|Canon EOS 6D` → `Canon-EOS-6D`).
- **Protected bundle skipping:** automatically skips hidden dirs, `@eaDir`, `.sync`, Day One `.dayone` bundles, HTML export folders, photo-CD catalogs, scanner EXIF (`Doxie`, `Noritsu`, `Epson`, etc.), and `Scanned*` folders (unless `--include-scanned` is passed).
- **Fast `--incremental` mode:** walks 120K+ files in < 1s, skips already-standardized files, caches permanently undated files so `exiftool` isn't re-run needlessly, defers files modified in the last 60s (`--min-age-sec 60`) for sync safety, and sends an optional desktop notification (`--notify`) when new files are renamed.
- **Full reports & 1-command rollback:** writes Markdown + CSV reports and a JSONL undo manifest (`photo-rename --undo <log.jsonl>`).

---

## Requirements

- **Python 3.11+** (stdlib only — zero pip packages)
- **`exiftool`** (`perl-image-exiftool` on Arch, `libimage-exiftool-perl` on Debian/Ubuntu, `brew install exiftool` on macOS)
- Optional: `libnotify` (`notify-send`) for desktop notifications

---

## Quick Start

```bash
git clone https://github.com/MattyGPT/photo-rename.git
cd photo-rename
./install.sh
```

`install.sh` symlinks `photo-rename` into `~/.local/bin/` and enables a `systemd --user` timer (`photo-rename.timer`) that runs `--incremental` on `~/photos` every **12 hours**.

---

## Usage

```bash
# Dry-run preview on your whole photo library (no files modified)
photo-rename --root ~/photos --dry-run

# Live in-place rename
photo-rename --root ~/photos

# Fast incremental pass for newly added photos (what the 12-hour timer runs)
photo-rename --root ~/photos --incremental --min-age-sec 60 --notify

# Photos only, or strictly EXIF-only (no filename timestamp fallback)
photo-rename --root ~/photos --photos-only --exif-only

# Roll back an entire run cleanly
photo-rename --undo ~/.local/share/photo-rename/reports/photo-rename-<timestamp>.jsonl --dry-run
photo-rename --undo ~/.local/share/photo-rename/reports/photo-rename-<timestamp>.jsonl

# Check scheduled 12-hour timer & logs
systemctl --user list-timers photo-rename.timer
journalctl --user -u photo-rename.service -n 50
```

---

## Running Tests

```bash
python3 -m unittest discover -s tests -v
```

---

## License

MIT — see [LICENSE](LICENSE).
