#!/usr/bin/env python3
"""Standardize photo & video filenames in place from EXIF/QuickTime metadata.

Format: YYYYMMDD-hhmmss_Camera.ext (or YYYYMMDD-hhmmss.ext when camera is unknown)
Collisions: YYYYMMDD-hhmmss.SSS_Camera.ext when EXIF sub-seconds exist, falling back to -02, -03.
Never moves or deletes files; supports dry-run reports and two-phase reversible --undo.
"""

from __future__ import annotations

import argparse
import collections
import concurrent.futures
import csv
import datetime as dt
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

STATE_DIR = Path(os.environ.get("XDG_DATA_HOME") or (Path.home() / ".local" / "share")) / "photo-rename"
SKIPPED_CACHE_FILE = STATE_DIR / "skipped-cache.json"
DEFAULT_REPORT_DIR = STATE_DIR / "reports"

STANDARDIZED_NAME_RE = re.compile(
    r"^(199\d|20[0-3]\d)(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])-"
    r"([01]\d|2[0-3])([0-5]\d)([0-5]\d)"
    r"(?:\.\d{1,3})?"
    r"(?:_[A-Za-z0-9+.-]+)?"
    r"(?:-\d{2,})?"
    r"\.[a-z0-9]+$"
)

PHOTO_EXTS = {
    ".jpg", ".jpeg", ".png", ".heic", ".heif", ".webp",
    ".tif", ".tiff", ".arw", ".cr2", ".nef", ".dng", ".raf", ".orf", ".rw2",
    ".bmp", ".gif",
}
VIDEO_EXTS = {".mov", ".mp4", ".avi", ".m4v", ".3gp"}
SIDECAR_EXTS = {".aae", ".xmp", ".thm"}
MEDIA_EXTS = PHOTO_EXTS | VIDEO_EXTS

EXT_NORMALIZE = {
    ".jpeg": ".jpg",
    ".tiff": ".tif",
}

SKIP_DIR_NAMES = {".sync", "@eaDir", ".Trash", ".Trash-1000", "#recycle"}
BUNDLE_MARKER_EXTS = {".pi2", ".dbf", ".cdx", ".fpt", ".doentry"}
SCANNER_KEYWORDS = ("epson", "noritsu", "doxie", "scanjet", "scansnap", "fujitsu", "plustek", "vuescan", "nikon super coolscan", "mp560")

# Valid EXIF / QuickTime timestamp: "2026:02:10 13:12:22" or "2026:02:10 13:12:22-05:00" or "2026:02:10 13:12:22.341"
EXIF_DT_RE = re.compile(r"^(\d{4}):(\d{2}):(\d{2})\s+(\d{2}):(\d{2}):(\d{2})(?:\.(\d+))?")

# Filename timestamp fallbacks (when EXIF is absent)
FN_DT_PATTERNS = [
    # 20201117_213043 or 20201117-213043
    re.compile(r"(?<!\d)(199\d|20[0-3]\d)(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])[_-]([01]\d|2[0-3])([0-5]\d)([0-5]\d)(?!\d)"),
    # 2013-05-24 19.19.40 or 2013-08-13_13-45-20 or Screenshot 2024-05-01 at 14.22.05
    re.compile(r"(?<!\d)(199\d|20[0-3]\d)-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])[\s_T]+(?:at\s+)?([01]\d|2[0-3])[.:-]([0-5]\d)[.:-]([0-5]\d)(?!\d)"),
]

DEFAULT_CAMERAS_FILE = Path(__file__).resolve().parent / "cameras.json"


def load_camera_aliases(path: Path | None = None) -> dict[str, str]:
    p = path or DEFAULT_CAMERAS_FILE
    if not p.is_file():
        return {}
    data = json.loads(p.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        return {}
    return {str(k).strip().lower(): str(v).strip() for k, v in data.items() if str(v).strip()}


def normalize_ext(ext: str) -> str:
    low = ext.lower()
    return EXT_NORMALIZE.get(low, low)


def parse_exif_datetime(raw: Any) -> tuple[str, str, str] | None:
    """Return (YYYYMMDD, hhmmss, embedded_subsec) if valid, else None."""
    if not raw:
        return None
    s = str(raw).strip()
    m = EXIF_DT_RE.match(s)
    if not m:
        return None
    y, mo, d, hh, mm, ss, sub = m.groups()
    yi, moi, di, hhi, mmi, ssi = int(y), int(mo), int(d), int(hh), int(mm), int(ss)
    if yi < 1990 or yi > 2035:
        return None
    try:
        dt.datetime(yi, moi, di, hhi, mmi, ssi)
    except ValueError:
        return None
    return f"{y}{mo}{d}", f"{hh}{mm}{ss}", (sub or "")


def parse_filename_datetime(filename: str) -> tuple[str, str] | None:
    stem = Path(filename).stem
    for pat in FN_DT_PATTERNS:
        m = pat.search(stem)
        if not m:
            continue
        y, mo, d, hh, mm, ss = m.groups()
        try:
            dt.datetime(int(y), int(mo), int(d), int(hh), int(mm), int(ss))
        except ValueError:
            continue
        return f"{y}{mo}{d}", f"{hh}{mm}{ss}"
    return None


def clean_subsec(raw: Any) -> str:
    if raw is None:
        return ""
    digits = re.sub(r"\D", "", str(raw).strip())
    if not digits:
        return ""
    return digits[:3]


def is_scanner_camera(make: str, model: str) -> bool:
    blob = f"{make} {model}".lower()
    return any(k in blob for k in SCANNER_KEYWORDS)


def normalize_camera_name(make: str, model: str, aliases: dict[str, str] | None = None) -> str:
    aliases = aliases or {}
    mk = (make or "").strip()
    md = (model or "").strip()
    if not mk and not md:
        return ""

    # 1. Exact alias lookup by "make|model" or "model"
    for key in (f"{mk}|{md}".lower(), md.lower()):
        if key and key in aliases:
            return aliases[key]

    # 2. Clean generic fallback
    mk_clean = re.sub(r"\b(CORPORATION|CORP\.?|INC\.?|CO\.?,?\s*LTD\.?|IMAGING\s+CORP\.?|OPTICAL\s+CO\.?)\b", "", mk, flags=re.I).strip(" ,.-")
    if mk_clean.lower() == "nikon":
        mk_clean = "Nikon"
    elif mk_clean.lower() == "sony":
        mk_clean = "Sony"
    elif mk_clean.lower() == "canon":
        mk_clean = "Canon"
    elif mk_clean.lower() == "samsung":
        mk_clean = "Samsung"
    elif mk_clean.lower() == "fujifilm":
        mk_clean = "Fujifilm"
    elif mk_clean.lower() == "olympus":
        mk_clean = "Olympus"
    elif mk_clean.lower() == "panasonic":
        mk_clean = "Panasonic"
    elif mk_clean.lower() == "google":
        mk_clean = "Google"
    elif mk_clean.lower() == "apple":
        mk_clean = "Apple"

    if not md:
        combined = mk_clean
    elif mk_clean.lower() == "apple" and md.lower().startswith(("iphone", "ipad", "ipod")):
        combined = md
    elif mk_clean and md.lower().startswith(mk_clean.lower()):
        combined = md
    elif mk_clean and mk_clean.lower() in md.lower():
        combined = md
    elif mk_clean:
        combined = f"{mk_clean} {md}"
    else:
        combined = md

    # Normalize casing on all-caps brand prefix inside model (e.g. "NIKON D7500" -> "Nikon D7500")
    combined = re.sub(r"^NIKON\b", "Nikon", combined)
    combined = re.sub(r"^SONY\b", "Sony", combined)
    combined = re.sub(r"^CANON\b", "Canon", combined)
    combined = re.sub(r"^SAMSUNG[- ]+", "Samsung ", combined, flags=re.I)
    combined = re.sub(r"^FUJIFILM\b", "Fujifilm", combined)

    # Convert to safe hyphenated token
    slug = re.sub(r"[^A-Za-z0-9+]+", "-", combined).strip("-")
    slug = re.sub(r"-{2,}", "-", slug)
    return slug


def is_standardized_name(filename: str) -> bool:
    """True when filename already matches YYYYMMDD-hhmmss[.SSS][_Camera][-NN].<normalized_ext>."""
    ext = Path(filename).suffix
    if not ext or ext != normalize_ext(ext):
        return False
    return bool(STANDARDIZED_NAME_RE.match(filename))


def load_skipped_cache(path: Path = SKIPPED_CACHE_FILE) -> dict[str, list[int]]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_skipped_cache(cache: dict[str, list[int]], path: Path = SKIPPED_CACHE_FILE) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f".tmp.{os.getpid()}")
    tmp.write_text(json.dumps(cache) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def notify(title: str, body: str) -> None:
    if shutil.which("notify-send"):
        subprocess.run(
            ["notify-send", "-a", "Photo Rename", "-i", "camera-photo", title, body],
            check=False,
        )


def is_scanned_folder(rel_dir: Path) -> bool:
    if not rel_dir.parts:
        return False
    return "scanned" in rel_dir.parts[0].lower()


def collect_directories_and_files(
    root: Path,
    include_videos: bool = True,
    include_scanned: bool = False,
) -> tuple[list[tuple[Path, list[Path]]], list[dict[str, str]]]:
    """Walk root and return ([(dir_path, media_and_sidecar_files)], skipped_dirs)."""
    root = root.resolve()
    allowed_media = MEDIA_EXTS if include_videos else PHOTO_EXTS
    allowed_all = allowed_media | SIDECAR_EXTS

    dir_entries: list[tuple[Path, list[Path]]] = []
    skipped_dirs: list[dict[str, str]] = []

    for dirpath, dirnames, filenames in os.walk(root):
        dpath = Path(dirpath)
        rel = dpath.relative_to(root)

        if dpath.name.endswith(".dayone"):
            skipped_dirs.append({"dir": str(rel), "reason": "Day One journal bundle"})
            dirnames[:] = []
            continue

        if not include_scanned and is_scanned_folder(rel):
            skipped_dirs.append({"dir": str(rel), "reason": "Scanned photo folder (excluded by default)"})
            dirnames[:] = []
            continue

        exts_here = {Path(fn).suffix.lower() for fn in filenames if not fn.startswith(".")}
        if exts_here & BUNDLE_MARKER_EXTS:
            skipped_dirs.append({"dir": str(rel), "reason": f"App/catalog bundle ({', '.join(sorted(exts_here & BUNDLE_MARKER_EXTS))})"})
            dirnames[:] = []
            continue
        if ".html" in exts_here and len(filenames) > 2:
            skipped_dirs.append({"dir": str(rel), "reason": "HTML export folder (may link to image filenames)"})
            dirnames[:] = []
            continue

        dirnames[:] = sorted(
            d for d in dirnames
            if not d.startswith(".") and d not in SKIP_DIR_NAMES and not d.endswith(".dayone")
        )

        matched = [
            dpath / fn
            for fn in sorted(filenames)
            if not fn.startswith(".")
            and not fn.endswith((".!sync", ".rsls", ".tmp", ".part", ".crdownload"))
            and Path(fn).suffix.lower() in allowed_all
        ]
        # Only keep sidecars if a matching-stem media file exists in this folder
        media_stems = {p.stem.lower() for p in matched if p.suffix.lower() in allowed_media}
        filtered = [
            p for p in matched
            if p.suffix.lower() in allowed_media or p.stem.lower() in media_stems
        ]
        if filtered:
            dir_entries.append((dpath, filtered))

    return dir_entries, skipped_dirs


def read_exif_batch(files: list[Path], workers: int = 8) -> dict[str, dict[str, Any]]:
    photo_paths = [str(p) for p in files if p.suffix.lower() in PHOTO_EXTS]
    video_paths = [str(p) for p in files if p.suffix.lower() in VIDEO_EXTS]

    chunks: list[tuple[list[str], bool]] = []
    for i in range(0, len(photo_paths), 400):
        chunks.append((photo_paths[i : i + 400], False))
    for i in range(0, len(video_paths), 150):
        chunks.append((video_paths[i : i + 150], True))

    def _run(args: tuple[list[str], bool]) -> list[dict[str, Any]]:
        chunk, is_video = args
        cmd = ["exiftool", "-json", "-q", "-q"]
        if is_video:
            cmd.extend(["-api", "QuickTimeUTC"])
        else:
            cmd.append("-fast2")
        cmd.extend([
            "-DateTimeOriginal",
            "-CreateDate",
            "-DateCreated",
            "-CreationDate",
            "-MediaCreateDate",
            "-SubSecTimeOriginal",
            "-SubSecCreateDate",
            "-Make",
            "-Model",
            "-AndroidModel",
            *chunk,
        ])
        proc = subprocess.run(cmd, capture_output=True, text=True)
        if not proc.stdout.strip():
            return []
        try:
            return json.loads(proc.stdout)
        except Exception:
            return []

    meta: dict[str, dict[str, Any]] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
        for rows in ex.map(_run, chunks):
            for r in rows:
                sf = r.get("SourceFile")
                if sf:
                    meta[str(Path(sf).resolve())] = r
    return meta


def extract_best_metadata(
    path: Path,
    exif: dict[str, Any],
    aliases: dict[str, str],
    allow_filename_date: bool = True,
) -> dict[str, Any]:
    is_video = path.suffix.lower() in VIDEO_EXTS
    date_source = None
    ymd = ""
    hms = ""
    subsec = ""

    # Priority order: CreationDate first for videos (preserves local TZ!), DateTimeOriginal first for photos
    tag_order = (
        ("CreationDate", "DateTimeOriginal", "CreateDate", "MediaCreateDate", "DateCreated")
        if is_video
        else ("DateTimeOriginal", "CreateDate", "DateCreated", "CreationDate", "MediaCreateDate")
    )
    for tag in tag_order:
        parsed = parse_exif_datetime(exif.get(tag))
        if parsed:
            ymd, hms, emb_sub = parsed
            date_source = f"exif:{tag}"
            subsec = clean_subsec(exif.get("SubSecTimeOriginal") or emb_sub or exif.get("SubSecCreateDate"))
            break

    if not date_source and allow_filename_date:
        fn_parsed = parse_filename_datetime(path.name)
        if fn_parsed:
            ymd, hms = fn_parsed
            date_source = "filename"

    make = str(exif.get("Make") or "").strip()
    model = str(exif.get("Model") or exif.get("AndroidModel") or "").strip()
    camera = normalize_camera_name(make, model, aliases)
    scanner_flag = is_scanner_camera(make, model)

    return {
        "ymd": ymd,
        "hms": hms,
        "subsec": subsec,
        "date_source": date_source,
        "make": make,
        "model": model,
        "camera": camera,
        "is_scanner": scanner_flag,
    }


def extract_seq_num(stem: str) -> int:
    nums = re.findall(r"\d+", stem)
    return int(nums[-1]) if nums else 0


def plan_directory_renames(
    dpath: Path,
    files: list[Path],
    meta_by_path: dict[str, dict[str, Any]],
    aliases: dict[str, str],
    allow_filename_date: bool = True,
    skip_scanners: bool = True,
) -> list[dict[str, Any]]:
    """Plan collision-free in-place renames for one directory, keeping paired files (RAW+JPG, Live Photos, AAE) together."""
    # Group by original lowercase stem
    groups_by_stem: dict[str, list[Path]] = collections.defaultdict(list)
    for p in files:
        groups_by_stem[p.stem.lower()].append(p)

    # All existing filenames in directory (including non-media files we won't touch)
    all_existing_lower = {p.name.lower() for p in dpath.iterdir()}

    records: list[dict[str, Any]] = []
    candidate_groups: list[dict[str, Any]] = []

    for orig_stem, members in sorted(groups_by_stem.items()):
        # Sort members so photo comes first, then video, then sidecar
        def _role_rank(p: Path) -> int:
            ext = p.suffix.lower()
            if ext in PHOTO_EXTS:
                return 0
            if ext in VIDEO_EXTS:
                return 1
            return 2

        members_sorted = sorted(members, key=lambda p: (_role_rank(p), p.suffix.lower()))

        # Pick best metadata across media members (preferring EXIF over filename date)
        chosen_meta: dict[str, Any] | None = None
        for m in members_sorted:
            if m.suffix.lower() in SIDECAR_EXTS:
                continue
            ex = meta_by_path.get(str(m.resolve()), {})
            info = extract_best_metadata(m, ex, aliases, allow_filename_date=allow_filename_date)
            if chosen_meta is None:
                chosen_meta = info
            elif (not chosen_meta["date_source"] or chosen_meta["date_source"] == "filename") and info["date_source"] and info["date_source"].startswith("exif:"):
                chosen_meta = info
            elif chosen_meta["date_source"] and not chosen_meta["camera"] and info["camera"]:
                chosen_meta["camera"] = info["camera"]
                chosen_meta["make"] = info["make"]
                chosen_meta["model"] = info["model"]

        if not chosen_meta or not chosen_meta["date_source"]:
            for m in members_sorted:
                records.append({
                    "dir": str(dpath),
                    "old_path": str(m),
                    "new_path": str(m),
                    "old_name": m.name,
                    "new_name": m.name,
                    "status": "skipped_no_date",
                    "date_source": None,
                    "camera": chosen_meta["camera"] if chosen_meta else "",
                    "subsec": "",
                    "reason": "No EXIF/QuickTime date or filename timestamp found.",
                })
            continue

        if skip_scanners and chosen_meta["is_scanner"]:
            for m in members_sorted:
                records.append({
                    "dir": str(dpath),
                    "old_path": str(m),
                    "new_path": str(m),
                    "old_name": m.name,
                    "new_name": m.name,
                    "status": "skipped_scanner_exif",
                    "date_source": chosen_meta["date_source"],
                    "camera": chosen_meta["camera"],
                    "subsec": chosen_meta["subsec"],
                    "reason": f"Scanner EXIF ({chosen_meta['make']} {chosen_meta['model']}).",
                })
            continue

        base = f"{chosen_meta['ymd']}-{chosen_meta['hms']}"
        cam_suffix = f"_{chosen_meta['camera']}" if chosen_meta["camera"] else ""
        candidate_groups.append({
            "orig_stem": orig_stem,
            "members": members_sorted,
            "meta": chosen_meta,
            "base_dt": base,
            "cam_suffix": cam_suffix,
            "base_stem": f"{base}{cam_suffix}",
        })

    # Reserved names: files in dpath NOT participating in any candidate group
    moving_lower = {m.name.lower() for g in candidate_groups for m in g["members"]}
    reserved_lower = all_existing_lower - moving_lower

    # Group candidates by base_stem to handle same-second collisions
    by_base: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    for g in candidate_groups:
        by_base[g["base_stem"].lower()].append(g)

    for _base_key, colliding in sorted(by_base.items()):
        # Sort deterministically: subsec, then original sequence number, then original stem
        colliding.sort(key=lambda g: (
            g["meta"]["subsec"].ljust(3, "0") if g["meta"]["subsec"] else "999",
            extract_seq_num(g["orig_stem"]),
            g["orig_stem"],
        ))

        is_collision = len(colliding) > 1
        for g in colliding:
            sub = g["meta"]["subsec"]
            if is_collision and sub:
                desired_stem = f"{g['base_dt']}.{sub}{g['cam_suffix']}"
            else:
                desired_stem = g["base_stem"]

            # Check if every member with desired_stem is free (including across-extension check)
            def _fits(stem: str) -> bool:
                seen_exts: set[str] = set()
                for m in g["members"]:
                    ext = normalize_ext(m.suffix)
                    # Guard if e.g. both foo.jpg and foo.jpeg existed with same stem
                    if ext in seen_exts:
                        return False
                    seen_exts.add(ext)
                    if f"{stem}{ext}".lower() in reserved_lower:
                        return False
                return True

            final_stem = desired_stem
            used_seq_fallback = False
            if not _fits(final_stem):
                used_seq_fallback = True
                for seq in range(2, 10000):
                    cand = f"{desired_stem}-{seq:02d}"
                    if _fits(cand):
                        final_stem = cand
                        break

            # Reserve final names (handling rare same-stem .jpg + .jpeg pair individually if needed)
            used_exts_in_group: set[str] = set()
            for m in g["members"]:
                ext = normalize_ext(m.suffix)
                member_stem = final_stem
                if ext in used_exts_in_group or f"{member_stem}{ext}".lower() in reserved_lower:
                    for seq in range(2, 10000):
                        cand = f"{final_stem}-{seq:02d}"
                        if f"{cand}{ext}".lower() not in reserved_lower:
                            member_stem = cand
                            used_seq_fallback = True
                            break
                used_exts_in_group.add(ext)
                new_name = f"{member_stem}{ext}"
                reserved_lower.add(new_name.lower())

                status = "unchanged" if new_name == m.name else "rename"
                reason_parts = [g["meta"]["date_source"]]
                if is_collision and sub:
                    reason_parts.append(f"subsec=.{sub}")
                if used_seq_fallback:
                    reason_parts.append("collision-seq")
                if len(g["members"]) > 1:
                    reason_parts.append("paired")

                records.append({
                    "dir": str(dpath),
                    "old_path": str(m),
                    "new_path": str(dpath / new_name),
                    "old_name": m.name,
                    "new_name": new_name,
                    "status": status,
                    "date_source": g["meta"]["date_source"],
                    "camera": g["meta"]["camera"],
                    "subsec": sub if (is_collision and sub) else "",
                    "reason": ", ".join(reason_parts),
                })

    return records


def execute_directory_renames(records: list[dict[str, Any]], dry_run: bool = False) -> list[dict[str, Any]]:
    """Apply renames for one directory safely using two-phase temp staging to prevent cycles or case collisions."""
    to_rename = [r for r in records if r["status"] == "rename"]
    if not to_rename or dry_run:
        if dry_run:
            for r in to_rename:
                r["status"] = "would_rename"
        return records

    pid = os.getpid()
    staged: list[tuple[dict[str, Any], Path, Path]] = []

    # Phase 1: move every changing file to a unique temp name in the SAME directory
    for idx, r in enumerate(to_rename):
        src = Path(r["old_path"])
        dest = Path(r["new_path"])
        assert dest.parent.resolve() == src.parent.resolve(), "Refusing cross-directory move!"
        tmp = src.parent / f".photo-rename-tmp-{pid}-{idx}-{src.name}"
        try:
            os.rename(src, tmp)
            staged.append((r, tmp, dest))
        except Exception as exc:
            r["status"] = "error"
            r["error"] = f"stage rename failed: {exc}"

    # Phase 2: move staged temp files to final destination
    for r, tmp, dest in staged:
        try:
            if dest.exists():
                raise FileExistsError(f"Destination already exists: {dest}")
            os.rename(tmp, dest)
            r["status"] = "renamed"
        except Exception as exc:
            # Roll back this single file to its original name if phase 2 failed
            try:
                os.rename(tmp, Path(r["old_path"]))
            except OSError:
                pass
            r["status"] = "error"
            r["error"] = f"final rename failed: {exc}"

    return records


def write_reports(
    records: list[dict[str, Any]],
    skipped_dirs: list[dict[str, str]],
    root: Path,
    report_md: Path,
    report_csv: Path,
    log_path: Path,
    dry_run: bool,
    started_at: str,
    elapsed_sec: float,
) -> None:
    report_md.parent.mkdir(parents=True, exist_ok=True)
    counts = collections.Counter(r["status"] for r in records)
    cameras = collections.Counter(r.get("camera") or "(no camera)" for r in records if r["status"] in ("renamed", "would_rename", "unchanged"))
    subsec_used = sum(1 for r in records if r.get("subsec"))
    seq_used = sum(1 for r in records if "collision-seq" in (r.get("reason") or ""))

    # Write CSV
    fieldnames = ["status", "rel_dir", "old_name", "new_name", "date_source", "camera", "subsec", "reason", "error", "old_path", "new_path"]
    with report_csv.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
        w.writeheader()
        for r in records:
            row = dict(r)
            try:
                row["rel_dir"] = str(Path(r["dir"]).relative_to(root))
            except ValueError:
                row["rel_dir"] = r["dir"]
            w.writerow(row)

    # Write Markdown summary
    mode_label = "DRY RUN (no files modified)" if dry_run else "LIVE RENAME IN PLACE"
    lines = [
        f"# Photo Rename Report — `{root}` ({mode_label})",
        "",
        f"- **Started:** {started_at}",
        f"- **Elapsed:** {elapsed_sec:.1f}s",
        f"- **Total media/sidecar files scanned:** {len(records):,}",
        f"- **Renamed (or would rename):** {counts['renamed'] + counts['would_rename']:,}",
        f"- **Already standardized (unchanged):** {counts['unchanged']:,}",
        f"- **Skipped (no EXIF or filename date):** {counts['skipped_no_date']:,}",
        f"- **Skipped (scanner EXIF):** {counts['skipped_scanner_exif']:,}",
        f"- **Errors:** {counts['error']:,}",
        f"- **Burst collisions resolved via EXIF sub-seconds (`.SSS`):** {subsec_used:,}",
        f"- **Collisions resolved via `-02`/`-03` suffix:** {seq_used:,}",
        f"- **Full CSV report:** `{report_csv}`",
        f"- **JSONL undo log:** `{log_path}`",
        "",
        "### Undo / Rollback",
        "```bash",
        f"photo-rename --undo \"{log_path}\"",
        "```",
        "",
        "## Camera Names Used (Top 40)",
        "",
        "| Friendly Camera Name | Files |",
        "|---|---:|",
    ]
    for cam, cnt in cameras.most_common(40):
        lines.append(f"| `{cam}` | {cnt:,} |")

    if skipped_dirs:
        lines.extend([
            "",
            f"## Skipped Folders ({len(skipped_dirs)})",
            "",
            "| Folder | Reason |",
            "|---|---|",
        ])
        for sd in skipped_dirs:
            lines.append(f"| `{sd['dir']}` | {sd['reason']} |")

    sample_changes = [r for r in records if r["status"] in ("renamed", "would_rename")][:100]
    if sample_changes:
        lines.extend([
            "",
            f"## Sample Renames (first {len(sample_changes)} of {counts['renamed'] + counts['would_rename']:,} — see CSV for full list)",
            "",
            "| Folder | Old Filename | New Filename | Details |",
            "|---|---|---|---|",
        ])
        for r in sample_changes:
            try:
                rdir = str(Path(r["dir"]).relative_to(root))
            except ValueError:
                rdir = r["dir"]
            lines.append(f"| `{rdir}` | `{r['old_name']}` | `{r['new_name']}` | {r.get('reason', '')} |")

    report_md.write_text("\n".join(lines) + "\n", encoding="utf-8")


def run_undo(log_path: Path, dry_run: bool = False) -> int:
    if not log_path.is_file():
        raise SystemExit(f"Error: log file not found: {log_path}")
    records = [json.loads(l) for l in log_path.read_text(encoding="utf-8").splitlines() if l.strip()]
    by_dir: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    for r in records:
        if r.get("status") == "renamed" and r.get("old_path") and r.get("new_path"):
            by_dir[r["dir"]].append(r)

    reverted = 0
    skipped = 0
    pid = os.getpid()

    for _d, items in by_dir.items():
        staged: list[tuple[Path, Path]] = []
        for idx, r in enumerate(items):
            cur = Path(r["new_path"])
            orig = Path(r["old_path"])
            if not cur.is_file():
                skipped += 1
                continue
            if dry_run:
                reverted += 1
                continue
            tmp = cur.parent / f".photo-undo-tmp-{pid}-{idx}-{cur.name}"
            os.rename(cur, tmp)
            staged.append((tmp, orig))
        for tmp, orig in staged:
            os.rename(tmp, orig)
            reverted += 1

    print(f"{'Would revert' if dry_run else 'Reverted'} {reverted:,} files ({skipped:,} skipped).")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Standardize photo/video filenames in place using EXIF/QuickTime metadata.")
    parser.add_argument("--root", default=str(Path.home() / "photos"), help="Root directory (default: ~/photos)")
    parser.add_argument("--cameras", default=str(DEFAULT_CAMERAS_FILE), help="Path to friendly camera alias JSON")
    parser.add_argument("--dry-run", action="store_true", help="Plan and write reports without modifying files")
    parser.add_argument("--photos-only", action="store_true", help="Skip videos (.mov/.mp4/.avi)")
    parser.add_argument("--include-scanned", action="store_true", help="Also scan 'Scanned - *' folders")
    parser.add_argument("--exif-only", action="store_true", help="Do not fall back to filename timestamps when EXIF is absent")
    parser.add_argument("--workers", type=int, default=8, help="Parallel exiftool workers (default: 8)")
    parser.add_argument("--incremental", action="store_true", help="Fast scheduled mode: skip already-standardized files and previously skipped no-date files")
    parser.add_argument("--min-age-sec", type=int, default=0, help="Skip files modified within the last N seconds (recommended >=60 with sync clients)")
    parser.add_argument("--notify", action="store_true", help="Send a desktop notification when files are renamed")
    parser.add_argument("--report-dir", default=str(DEFAULT_REPORT_DIR), help="Output directory for reports & undo logs")
    parser.add_argument("--undo", help="Revert all renames from a JSONL log file")
    args = parser.parse_args()

    if args.undo:
        return run_undo(Path(args.undo).expanduser(), dry_run=args.dry_run)

    t0 = time.time()
    now_ts = time.time()
    min_age = args.min_age_sec if args.min_age_sec > 0 else (60 if args.incremental else 0)
    started_at = dt.datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")
    stamp = dt.datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    suffix = f"{stamp}-dryrun" if args.dry_run else stamp

    root = Path(args.root).expanduser().resolve()
    aliases = load_camera_aliases(Path(args.cameras).expanduser())
    report_dir = Path(args.report_dir).expanduser()
    skipped_cache = load_skipped_cache() if args.incremental else {}

    mode_str = "INCREMENTAL DRY RUN" if (args.incremental and args.dry_run) else (
        "INCREMENTAL LIVE" if args.incremental else ("DRY RUN" if args.dry_run else "LIVE")
    )
    print(f"Scanning {root} ({mode_str})...", flush=True)
    dir_entries, skipped_dirs = collect_directories_and_files(
        root,
        include_videos=not args.photos_only,
        include_scanned=args.include_scanned,
    )

    if args.incremental:
        filtered_dirs: list[tuple[Path, list[Path]]] = []
        skipped_fresh = 0
        for dpath, flist in dir_entries:
            # Group by lowercase stem so paired files stay together
            by_stem: dict[str, list[Path]] = collections.defaultdict(list)
            for p in flist:
                by_stem[p.stem.lower()].append(p)
            active_files: list[Path] = []
            for _st, members in by_stem.items():
                # Skip group if every member is already standardized
                if all(is_standardized_name(m.name) for m in members):
                    continue
                # Skip group if any member was modified too recently (may still be syncing)
                too_new = False
                cached_skip = True
                for m in members:
                    try:
                        st = m.stat()
                    except FileNotFoundError:
                        too_new = True
                        break
                    if min_age and (now_ts - st.st_mtime) < min_age:
                        too_new = True
                        break
                    prev = skipped_cache.get(str(m))
                    if prev != [st.st_size, st.st_mtime_ns]:
                        cached_skip = False
                if too_new:
                    skipped_fresh += len(members)
                    continue
                if cached_skip:
                    continue
                active_files.extend(members)
            if active_files:
                filtered_dirs.append((dpath, active_files))
        dir_entries = filtered_dirs
        if not dir_entries:
            msg = f"No new unstandardized files found in {time.time() - t0:.2f}s"
            if skipped_fresh:
                msg += f" ({skipped_fresh} recently modified file(s) deferred for sync safety)"
            print(msg + ".", flush=True)
            return 0

    all_files = [p for _d, flist in dir_entries for p in flist]
    print(f"Found {len(all_files):,} file(s) to check across {len(dir_entries):,} folder(s) (skipped {len(skipped_dirs)} protected/scanned dirs).", flush=True)

    print(f"Reading EXIF/QuickTime metadata with {args.workers} exiftool workers...", flush=True)
    meta_by_path = read_exif_batch(all_files, workers=args.workers)
    print(f"Metadata loaded in {time.time() - t0:.1f}s. Planning & executing renames...", flush=True)

    all_records: list[dict[str, Any]] = []
    for dpath, flist in dir_entries:
        planned = plan_directory_renames(
            dpath,
            flist,
            meta_by_path,
            aliases,
            allow_filename_date=not args.exif_only,
        )
        executed = execute_directory_renames(planned, dry_run=args.dry_run)
        all_records.extend(executed)

    if args.incremental and not args.dry_run:
        cache_dirty = False
        for r in all_records:
            if r["status"] in ("skipped_no_date", "skipped_scanner_exif"):
                p = Path(r["old_path"])
                try:
                    st = p.stat()
                    skipped_cache[str(p)] = [st.st_size, st.st_mtime_ns]
                    cache_dirty = True
                except OSError:
                    pass
        if cache_dirty:
            save_skipped_cache(skipped_cache)

    counts = collections.Counter(r["status"] for r in all_records)
    changed_count = counts["renamed"] + counts["would_rename"]
    elapsed = time.time() - t0

    # In incremental mode, skip writing report files when nothing was renamed
    if args.incremental and changed_count == 0 and counts["error"] == 0:
        print(
            f"Done in {elapsed:.1f}s — 0 files renamed "
            f"(unchanged={counts['unchanged']:,}, skipped_no_date={counts['skipped_no_date']:,}, "
            f"skipped_scanner={counts['skipped_scanner_exif']:,}).",
            flush=True,
        )
        return 0

    report_dir.mkdir(parents=True, exist_ok=True)
    log_path = report_dir / f"photo-rename-{suffix}.jsonl"
    report_md = report_dir / f"photo-rename-report-{suffix}.md"
    report_csv = report_dir / f"photo-rename-report-{suffix}.csv"
    with log_path.open("w", encoding="utf-8") as log_f:
        for r in all_records:
            log_f.write(json.dumps(r) + "\n")

    write_reports(all_records, skipped_dirs, root, report_md, report_csv, log_path, args.dry_run, started_at, elapsed)
    print(
        f"Done in {elapsed:.1f}s! Renamed/would: {changed_count:,} | "
        f"Unchanged: {counts['unchanged']:,} | Skipped(no date): {counts['skipped_no_date']:,} | "
        f"Errors: {counts['error']:,}",
        flush=True,
    )
    print(f"  Report: {report_md}\n  CSV:    {report_csv}\n  Log:    {log_path}", flush=True)

    if args.notify and not args.dry_run and changed_count > 0:
        notify(
            "Photos Standardized",
            f"Renamed {changed_count:,} new photo/video file{'s' if changed_count != 1 else ''} in {root.name}",
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
