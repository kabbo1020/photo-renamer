# photo-renamer — Bulk Photo Renamer by Date Taken (EXIF Renamer)

**photo-renamer** is a free, open-source **bulk photo renamer** that lets you
**rename photos by date taken** in seconds. This **EXIF renamer** reads the
real capture date from each JPEG's EXIF `DateTimeOriginal` tag (falling back
to the file modification time), then renames a whole folder with a pattern
like `{date}_{seq:03d}` — turning `IMG_4021.jpg`, `IMG_4022.jpg` into
`2024-06-15_001.jpg`, `2024-06-15_002.jpg`. It is a safe batch rename tool:
dry-run by default, never overwrites existing files, and every run can be
undone. No dependencies — pure Python 3.10+ standard library.

## Features

- **Rename photos by EXIF date** — parses JPEG EXIF `DateTimeOriginal`
  itself (no Pillow or other packages needed); falls back to file
  modification time and tells you which source was used for every file.
- **Flexible pattern templates** — `{date}`, `{time}`, `{datetime}`,
  `{year}`, `{month}`, `{day}`, `{seq}` with zero-padding like `{seq:03d}`,
  `{original}`, and `{ext}`, plus an optional `--prefix`.
- **Safe by default** — without `--apply` it only prints a dry-run plan.
  Existing files are never overwritten: name collisions automatically get a
  `-1`, `-2`, ... suffix.
- **Two-phase renaming** — files move via temporary names first, so name
  swaps and chains can never clobber each other.
- **Undo log** — every applied run writes a JSON undo log; `--undo` restores
  the original names and safely skips/reports conflicts.
- **Deterministic order** — photos are sorted by date taken, then by name,
  and numbered in that order (`--seq-start` to start elsewhere).
- **Recursive mode and extension filter** — process subfolders with
  `--recursive`, limit file types with `--ext jpg,png`.
- **Machine-readable output** — `--json` prints the full plan/result,
  including the date source (`exif` or `mtime`) per file.

## Requirements

- Python 3.10 or newer
- No third-party packages (standard library only)
- Works on Windows, macOS, and Linux

## Quick start

```bash
git clone https://github.com/kabbo1020/photo-renamer.git
cd photo-renamer

# 1. Preview the rename plan (dry run, nothing changes):
python3 photo_renamer.py ~/Pictures/trip

# 2. Happy with the plan? Apply it:
python3 photo_renamer.py ~/Pictures/trip --pattern "{date}_{seq:03d}" --apply
```

## Usage

```text
python3 photo_renamer.py <folder> [--pattern "{date}_{seq:03d}"] [--apply]
                         [--dry-run] [--recursive] [--ext jpg,png,...]
                         [--prefix ...] [--seq-start N] [--json]
python3 photo_renamer.py --undo <logfile> [--dry-run] [--json]
```

| Option | Description |
| --- | --- |
| `folder` | Folder containing the photos |
| `--pattern` | Name pattern (default `"{date}_{seq:03d}"`) |
| `--apply` | Actually rename files and write an undo log |
| `--dry-run` | Only show the plan (this is the default) |
| `--recursive` | Also process photos in subfolders |
| `--ext` | Comma-separated extensions to include, e.g. `--ext jpg,png` (default: `jpg,jpeg,png,gif,bmp,tif,tiff,webp,heic,heif`) |
| `--prefix` | Prefix added before every new name, e.g. `--prefix vacation` |
| `--seq-start` | First sequence number (default `1`) |
| `--undo` | Restore original names from an undo log JSON file |
| `--json` | Print machine-readable JSON instead of text |

### Example: dry run, then apply

```bash
$ python3 photo_renamer.py ~/Pictures/trip
[dry-run] IMG_4021.jpg -> 2024-06-15_001.jpg (date: exif 2024-06-15 18:42:10)
[dry-run] IMG_4022.jpg -> 2024-06-15_002.jpg (date: exif 2024-06-15 18:45:03)
[dry-run] screenshot.png -> 2024-06-16_003.png (date: mtime 2024-06-16 09:00:00)
Summary: scanned=3 planned=3 skipped=0 errors=0
Dry run only - no files changed. Re-run with --apply to rename.

$ python3 photo_renamer.py ~/Pictures/trip --pattern "{date}_{seq:03d}" --apply
[renamed] IMG_4021.jpg -> 2024-06-15_001.jpg (date: exif 2024-06-15 18:42:10)
[renamed] IMG_4022.jpg -> 2024-06-15_002.jpg (date: exif 2024-06-15 18:45:03)
[renamed] screenshot.png -> 2024-06-16_003.png (date: mtime 2024-06-16 09:00:00)
Summary: scanned=3 renamed=3 skipped=0 errors=0
Undo log: /home/you/Pictures/trip/photo-renamer-undo-20261218-052701.json
```

### More examples

```bash
# Keep the original name after the date:
python3 photo_renamer.py ~/Pictures --pattern "{date}_{original}" --apply

# Full timestamp names, recursively, only JPEGs, with a prefix:
python3 photo_renamer.py ~/Pictures --recursive --ext jpg,jpeg \
    --prefix vacation --pattern "{datetime}_{seq:03d}" --apply

# Start numbering at 100 and get JSON output:
python3 photo_renamer.py ~/Pictures/trip --seq-start 100 --json
```

## Pattern reference

| Placeholder | Meaning | Example |
| --- | --- | --- |
| `{date}` | Date taken, `YYYY-MM-DD` | `2024-06-15` |
| `{time}` | Time taken, `HHMMSS` | `184210` |
| `{datetime}` | Date and time, `YYYY-MM-DD_HHMMSS` | `2024-06-15_184210` |
| `{year}` | Year, `YYYY` | `2024` |
| `{month}` | Month, `MM` | `06` |
| `{day}` | Day, `DD` | `15` |
| `{seq}` | Sequence number in date order | `7` |
| `{seq:03d}` | Sequence number, zero-padded | `007` |
| `{original}` | Original file name without extension | `IMG_4021` |
| `{ext}` | Extension without the dot | `jpg` |

The original extension is appended automatically unless your pattern
already contains `{ext}`. Unknown placeholders are rejected with a friendly
error listing the known ones, so a typo can never produce bad names.

## Safety and undo

- **Dry run by default.** Nothing is renamed until you pass `--apply`.
- **Never overwrites.** If a target name is taken, the photo gets a `-1`,
  `-2`, ... suffix instead, and the report says so. Files whose name
  already matches the pattern are skipped.
- **Two-phase rename.** Every file first moves to a temporary name, then to
  its final name, so swaps like `a.jpg -> b.jpg` + `b.jpg -> a.jpg` are safe.
- **Undo anytime.** Each applied run writes
  `photo-renamer-undo-YYYYMMDD-HHMMSS.json` in the folder. Restore the
  original names with:

  ```bash
  python3 photo_renamer.py --undo ~/Pictures/trip/photo-renamer-undo-20261218-052701.json

  # Preview an undo first:
  python3 photo_renamer.py --undo ~/Pictures/trip/photo-renamer-undo-20261218-052701.json --dry-run
  ```

  If an original name has been taken again, or a renamed file is missing,
  that file is skipped and reported — undo never overwrites anything.

## Running the tests

```bash
python3 -m unittest discover -s tests -v
```

## Keywords

bulk photo renamer, rename photos by date, EXIF renamer, rename photos by
date taken, batch rename photos, photo organizer, rename images by EXIF
date, mass rename files by date, python photo renamer, CLI photo renamer,
rename JPG by date, organize photos by date, date-based file renamer,
undo rename, dry-run renamer

## License

MIT — see [LICENSE](LICENSE).

Built by Abdullah Tools.
