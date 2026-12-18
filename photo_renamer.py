#!/usr/bin/env python3
"""Bulk photo renamer: rename photos by the date they were taken.

Renames photos in a folder using a pattern template such as
``{date}_{seq:03d}``.  For JPEG files the date is read from the EXIF
``DateTimeOriginal`` tag (parsed here with the standard library only);
for everything else the file modification time is used.

Safety first: running without ``--apply`` is a dry run that only prints
the plan.  Existing files are never overwritten, renames happen in two
phases (via temporary names) so name swaps cannot clobber each other,
and every applied run writes a JSON undo log that ``--undo`` can use
to restore the original names.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import struct
import sys
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from string import Formatter
from typing import Iterable, Optional, Sequence

__version__ = "1.0.0"

DEFAULT_EXTENSIONS = (
    "jpg", "jpeg", "png", "gif", "bmp", "tif", "tiff", "webp", "heic", "heif",
)
DEFAULT_PATTERN = "{date}_{seq:03d}"

KNOWN_PLACEHOLDERS = (
    "date", "time", "datetime", "year", "month", "day", "seq", "original", "ext",
)

_SEQ_SPEC_RE = re.compile(r"^(?:0\d+|\d+)?d$")
_INVALID_FILENAME_CHARS = re.compile(r'[\\/:*?"<>|\x00-\x1f]')


class PatternError(ValueError):
    """Raised when a rename pattern is invalid."""


# ---------------------------------------------------------------------------
# EXIF parsing (minimal, standard library only)
# ---------------------------------------------------------------------------

# TIFF field type -> size in bytes of one value.
_TIFF_TYPE_SIZES = {1: 1, 2: 1, 3: 2, 4: 4, 5: 8, 6: 1, 7: 1, 8: 2, 9: 4, 10: 8, 11: 4, 12: 8}

_TAG_DATETIME = 0x0132            # IFD0 DateTime
_TAG_EXIF_IFD_POINTER = 0x8769    # IFD0 -> Exif IFD
_TAG_DATETIME_ORIGINAL = 0x9003   # Exif IFD
_TAG_DATETIME_DIGITIZED = 0x9004  # Exif IFD


def _parse_tiff_datetime(tiff: bytes) -> Optional[datetime]:
    """Extract a date/time from raw TIFF bytes (the part after ``Exif\\0\\0``)."""
    if len(tiff) < 8:
        return None
    byte_order = tiff[:2]
    if byte_order == b"II":
        endian = "<"
    elif byte_order == b"MM":
        endian = ">"
    else:
        return None

    def unpack(fmt: str, offset: int):
        size = struct.calcsize(fmt)
        if offset < 0 or offset + size > len(tiff):
            raise ValueError("offset out of range")
        return struct.unpack_from(fmt, tiff, offset)

    try:
        (magic,) = unpack(endian + "H", 2)
        if magic != 42:
            return None
        (ifd0_offset,) = unpack(endian + "I", 4)

        def read_ifd(offset: int) -> dict[int, bytes]:
            """Return {tag: raw value bytes} for one IFD."""
            (count,) = unpack(endian + "H", offset)
            entries: dict[int, bytes] = {}
            for i in range(count):
                entry_offset = offset + 2 + i * 12
                tag, field_type, value_count = unpack(endian + "HHI", entry_offset)
                type_size = _TIFF_TYPE_SIZES.get(field_type)
                if type_size is None:
                    continue
                total = type_size * value_count
                if total <= 4:
                    raw = tiff[entry_offset + 8: entry_offset + 8 + total]
                else:
                    (value_offset,) = unpack(endian + "I", entry_offset + 8)
                    if value_offset + total > len(tiff):
                        continue
                    raw = tiff[value_offset: value_offset + total]
                entries[tag] = raw
            return entries

        def as_text(raw: Optional[bytes]) -> Optional[datetime]:
            if not raw:
                return None
            text = raw.split(b"\x00", 1)[0].decode("ascii", errors="ignore").strip()
            for fmt in ("%Y:%m:%d %H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y:%m:%d"):
                try:
                    return datetime.strptime(text, fmt)
                except ValueError:
                    continue
            return None

        ifd0 = read_ifd(ifd0_offset)

        exif_pointer = ifd0.get(_TAG_EXIF_IFD_POINTER)
        if exif_pointer is not None and len(exif_pointer) >= 4:
            (exif_offset,) = struct.unpack(endian + "I", exif_pointer[:4])
            exif_ifd = read_ifd(exif_offset)
            for tag in (_TAG_DATETIME_ORIGINAL, _TAG_DATETIME_DIGITIZED):
                result = as_text(exif_ifd.get(tag))
                if result is not None:
                    return result

        return as_text(ifd0.get(_TAG_DATETIME))
    except (ValueError, struct.error, IndexError):
        return None


def parse_exif_datetime(path: Path) -> Optional[datetime]:
    """Return the EXIF date/time of a JPEG file, or ``None``.

    Only the JPEG APP1/Exif segment is read; any malformed or missing
    data simply yields ``None`` so the caller can fall back to mtime.
    """
    try:
        with open(path, "rb") as handle:
            data = handle.read(1024 * 1024)  # EXIF lives near the start.
    except OSError:
        return None

    if len(data) < 4 or data[:2] != b"\xff\xd8":  # JPEG SOI
        return None

    pos = 2
    while pos + 4 <= len(data):
        if data[pos] != 0xFF:
            return None
        marker = data[pos + 1]
        if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
            pos += 2  # standalone markers have no length field
            continue
        if marker == 0xDA:  # start of scan: image data begins, stop looking
            return None
        (segment_length,) = struct.unpack_from(">H", data, pos + 2)
        if segment_length < 2:
            return None
        segment = data[pos + 4: pos + 2 + segment_length]
        if marker == 0xE1 and segment[:6] == b"Exif\x00\x00":
            return _parse_tiff_datetime(segment[6:])
        pos += 2 + segment_length
    return None


def get_photo_datetime(path: Path) -> tuple[datetime, str]:
    """Return ``(datetime, source)`` where source is ``"exif"`` or ``"mtime"``."""
    if path.suffix.lower() in (".jpg", ".jpeg"):
        exif_dt = parse_exif_datetime(path)
        if exif_dt is not None:
            return exif_dt, "exif"
    return datetime.fromtimestamp(path.stat().st_mtime), "mtime"


# ---------------------------------------------------------------------------
# Pattern handling
# ---------------------------------------------------------------------------

def validate_pattern(pattern: str) -> None:
    """Raise :class:`PatternError` with a friendly message if invalid."""
    if not pattern or not pattern.strip():
        raise PatternError("Pattern must not be empty.")
    try:
        parsed = list(Formatter().parse(pattern))
    except ValueError as exc:
        raise PatternError(f"Invalid pattern {pattern!r}: {exc}") from exc

    for _literal, field_name, format_spec, conversion in parsed:
        if field_name is None:
            continue
        if conversion:
            raise PatternError(
                f"Conversion '!{conversion}' is not supported in pattern {pattern!r}."
            )
        name = field_name.strip()
        if name not in KNOWN_PLACEHOLDERS:
            known = ", ".join("{%s}" % item for item in KNOWN_PLACEHOLDERS)
            raise PatternError(
                f"Unknown placeholder {{{field_name}}} in pattern. "
                f"Known placeholders: {known}."
            )
        if format_spec:
            if name != "seq":
                raise PatternError(
                    f"Format spec ':{format_spec}' is only supported for "
                    f"{{seq}} (for example {{seq:03d}}), not for {{{name}}}."
                )
            if not _SEQ_SPEC_RE.match(format_spec):
                raise PatternError(
                    f"Invalid format spec ':{format_spec}' for {{seq}}. "
                    "Use a padding like {seq:03d}."
                )


def _sanitize_filename(name: str) -> str:
    """Make a formatted name safe to use as a single file name."""
    cleaned = _INVALID_FILENAME_CHARS.sub("_", name).strip().strip(".")
    return cleaned.strip()


def format_pattern(
    pattern: str,
    taken_at: datetime,
    seq: int,
    original_stem: str,
    ext: str,
    prefix: str = "",
) -> str:
    """Format *pattern* into a new file name (extension handled for you).

    ``ext`` is the extension without a dot (for example ``"jpg"``).  If the
    pattern contains ``{ext}`` the formatted result is used as-is;
    otherwise ``.<ext>`` is appended automatically.
    """
    validate_pattern(pattern)
    ext_clean = ext.lower().lstrip(".")
    values = {
        "date": taken_at.strftime("%Y-%m-%d"),
        "time": taken_at.strftime("%H%M%S"),
        "datetime": taken_at.strftime("%Y-%m-%d_%H%M%S"),
        "year": taken_at.strftime("%Y"),
        "month": taken_at.strftime("%m"),
        "day": taken_at.strftime("%d"),
        "seq": seq,
        "original": original_stem,
        "ext": ext_clean,
    }
    formatted = pattern.format(**values)

    if prefix:
        separator = "" if prefix.endswith(("_", "-")) else "_"
        formatted = f"{prefix}{separator}{formatted}"

    formatted = _sanitize_filename(formatted)
    if not formatted:
        raise PatternError(f"Pattern {pattern!r} produced an empty file name.")

    if "{ext}" not in pattern and ext_clean:
        formatted = f"{formatted}.{ext_clean}"
    return formatted


# ---------------------------------------------------------------------------
# Planning
# ---------------------------------------------------------------------------

@dataclass
class RenameItem:
    """One planned (or completed) rename."""

    source: Path
    target: Path
    taken_at: Optional[datetime] = None
    date_source: str = "mtime"
    status: str = "planned"  # planned | renamed | skipped | error
    reason: str = ""

    def to_dict(self) -> dict:
        return {
            "source": str(self.source),
            "target": str(self.target),
            "datetime": self.taken_at.isoformat(sep=" ") if self.taken_at else None,
            "date_source": self.date_source,
            "status": self.status,
            "reason": self.reason,
        }


@dataclass
class Plan:
    """Result of scanning a folder and planning renames."""

    folder: Path
    items: list[RenameItem] = field(default_factory=list)
    scanned: int = 0

    @property
    def planned(self) -> list[RenameItem]:
        return [item for item in self.items if item.status == "planned"]

    @property
    def skipped(self) -> list[RenameItem]:
        return [item for item in self.items if item.status == "skipped"]

    @property
    def errors(self) -> list[RenameItem]:
        return [item for item in self.items if item.status == "error"]


def parse_extensions(raw: Optional[str]) -> tuple[str, ...]:
    """Parse a ``--ext jpg,png`` value into a tuple of lowercase extensions."""
    if not raw:
        return DEFAULT_EXTENSIONS
    extensions = tuple(
        part.strip().lower().lstrip(".")
        for part in raw.split(",")
        if part.strip().strip(".")
    )
    if not extensions:
        raise PatternError("--ext must list at least one extension, e.g. --ext jpg,png")
    return extensions


def scan_folder(folder: Path, recursive: bool, extensions: Iterable[str]) -> list[Path]:
    """List matching photo files in *folder* (optionally recursively)."""
    wanted = {ext.lower().lstrip(".") for ext in extensions}
    candidates = folder.rglob("*") if recursive else folder.iterdir()
    files = [
        path for path in candidates
        if path.is_file() and path.suffix.lower().lstrip(".") in wanted
    ]
    return files


def _unique_target(target: Path, occupied: set[str]) -> Path:
    """Return *target*, or a ``-1``/``-2`` suffixed variant, if taken.

    ``occupied`` holds case-folded absolute paths that must not be reused;
    the chosen path is added to it.
    """
    candidate = target
    counter = 1
    while str(candidate).casefold() in occupied:
        candidate = target.with_name(f"{target.stem}-{counter}{target.suffix}")
        counter += 1
    occupied.add(str(candidate).casefold())
    return candidate


def plan_renames(
    folder: Path,
    pattern: str = DEFAULT_PATTERN,
    recursive: bool = False,
    extensions: Iterable[str] = DEFAULT_EXTENSIONS,
    prefix: str = "",
    seq_start: int = 1,
) -> Plan:
    """Scan *folder* and build a deterministic rename plan.

    Files are sorted by photo date, then by name, and numbered from
    *seq_start*.  Targets never overwrite an existing file: collisions
    get a ``-1``, ``-2``, ... suffix.  Files whose name already matches
    the pattern are skipped.
    """
    validate_pattern(pattern)
    folder = Path(folder)
    files = scan_folder(folder, recursive, extensions)

    dated: list[tuple[datetime, str, Path, str]] = []
    plan = Plan(folder=folder, scanned=len(files))
    for path in files:
        try:
            taken_at, source = get_photo_datetime(path)
        except OSError as exc:
            plan.items.append(RenameItem(
                source=path, target=path, status="error",
                reason=f"could not read file date: {exc}",
            ))
            continue
        dated.append((taken_at, path.name.casefold(), path, source))

    dated.sort(key=lambda entry: (entry[0], entry[1], str(entry[2])))

    # First pass: desired target for every file.
    desired: list[RenameItem] = []
    seq = seq_start
    for taken_at, _name, path, source in dated:
        new_name = format_pattern(
            pattern, taken_at, seq, path.stem, path.suffix.lstrip("."), prefix=prefix,
        )
        seq += 1
        desired.append(RenameItem(
            source=path,
            target=path.with_name(new_name),
            taken_at=taken_at,
            date_source=source,
        ))

    # Names that stay occupied: everything already on disk except sources
    # that are actually moving away (so swaps/chains still work).
    moving_sources = {
        str(item.source).casefold()
        for item in desired if item.target != item.source
    }
    occupied: set[str] = set()
    for parent in {item.source.parent for item in desired}:
        try:
            for sibling in parent.iterdir():
                key = str(sibling).casefold()
                if key not in moving_sources:
                    occupied.add(key)
        except OSError:
            pass

    for item in desired:
        if item.target == item.source:
            item.status = "skipped"
            item.reason = "name already matches pattern"
            occupied.add(str(item.source).casefold())
            continue
        unique = _unique_target(item.target, occupied)
        if unique != item.target:
            item.reason = f"target existed, renamed to {unique.name} instead"
            item.target = unique
        item.status = "planned"

    plan.items.extend(desired)
    # Keep a stable, readable order: by date then source name.
    plan.items.sort(key=lambda item: (
        item.taken_at or datetime.min, item.source.name.casefold(), str(item.source),
    ))
    return plan


# ---------------------------------------------------------------------------
# Applying / undoing (two-phase, never overwrites)
# ---------------------------------------------------------------------------

def _temp_path(directory: Path, suffix: str) -> Path:
    while True:
        candidate = directory / f".photo-renamer-tmp-{uuid.uuid4().hex[:12]}{suffix}"
        if not candidate.exists():
            return candidate


def _two_phase_rename(pairs: Sequence[tuple[Path, Path]]) -> list[tuple[Path, Path, str]]:
    """Rename each ``(source, target)`` pair via temporary names.

    Returns a list of ``(source, target, error)``; error is empty on success.
    Moving everything to temp names first means swaps and chains
    (a -> b, b -> a) cannot clobber each other.
    """
    results: list[tuple[Path, Path, str]] = []
    staged: list[tuple[Path, Path, Path]] = []  # source, temp, target

    pair_sources = {str(pair[0]).casefold() for pair in pairs}
    for source, target in pairs:
        if target.exists() and str(target).casefold() not in pair_sources:
            results.append((source, target, "target already exists, not overwritten"))
            continue
        temp = _temp_path(source.parent, source.suffix)
        try:
            os.rename(source, temp)
            staged.append((source, temp, target))
        except OSError as exc:
            results.append((source, target, f"could not stage rename: {exc}"))

    for source, temp, target in staged:
        if target.exists():
            # Something unexpected appeared; put the file back.
            try:
                os.rename(temp, source)
            except OSError:
                pass
            results.append((source, target, "target already exists, not overwritten"))
            continue
        try:
            os.rename(temp, target)
            results.append((source, target, ""))
        except OSError as exc:
            try:
                os.rename(temp, source)
            except OSError:
                pass
            results.append((source, target, f"could not rename: {exc}"))

    order = {str(source): index for index, (source, _t) in enumerate(pairs)}
    results.sort(key=lambda entry: order.get(str(entry[0]), 0))
    return results


def apply_plan(plan: Plan, undo_log_path: Optional[Path] = None) -> Optional[Path]:
    """Execute the planned renames and write a JSON undo log.

    Returns the undo log path, or ``None`` when nothing was renamed.
    """
    pairs = [(item.source, item.target) for item in plan.planned]
    if not pairs:
        return None

    by_source = {str(item.source): item for item in plan.planned}
    done: list[dict[str, str]] = []
    for source, target, error in _two_phase_rename(pairs):
        item = by_source[str(source)]
        if error:
            item.status = "error"
            item.reason = error
        else:
            item.status = "renamed"
            done.append({"from": str(source), "to": str(target)})

    if not done:
        return None

    if undo_log_path is None:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        undo_log_path = plan.folder / f"photo-renamer-undo-{stamp}.json"
        counter = 1
        while undo_log_path.exists():
            undo_log_path = plan.folder / f"photo-renamer-undo-{stamp}-{counter}.json"
            counter += 1

    log = {
        "version": 1,
        "tool": "photo-renamer",
        "created_at": datetime.now().isoformat(sep=" ", timespec="seconds"),
        "folder": str(plan.folder),
        "renames": done,
    }
    undo_log_path.write_text(json.dumps(log, indent=2) + "\n", encoding="utf-8")
    return undo_log_path


@dataclass
class UndoResult:
    restored: list[tuple[Path, Path]] = field(default_factory=list)
    skipped: list[tuple[Path, str]] = field(default_factory=list)
    planned: list[tuple[Path, Path]] = field(default_factory=list)


def undo(log_path: Path, dry_run: bool = False) -> UndoResult:
    """Restore original names recorded in an undo log.

    Conflicts (original name taken again, renamed file missing) are
    skipped and reported, never overwritten.
    """
    data = json.loads(Path(log_path).read_text(encoding="utf-8"))
    renames = data.get("renames")
    if not isinstance(renames, list):
        raise ValueError(f"{log_path} is not a photo-renamer undo log.")

    result = UndoResult()
    pairs: list[tuple[Path, Path]] = []  # current name -> original name
    moving = {str(Path(entry["to"])).casefold() for entry in renames
              if isinstance(entry, dict) and "to" in entry}

    for entry in reversed(renames):
        if not isinstance(entry, dict) or "from" not in entry or "to" not in entry:
            continue
        original = Path(entry["from"])
        current = Path(entry["to"])
        if not current.exists():
            result.skipped.append((current, "renamed file no longer exists"))
            continue
        if original.exists() and str(original).casefold() not in moving:
            result.skipped.append((current, f"original name {original.name} is taken"))
            continue
        pairs.append((current, original))

    result.planned = list(pairs)
    if dry_run:
        return result

    for current, original, error in _two_phase_rename(pairs):
        if error:
            result.skipped.append((current, error))
        else:
            result.restored.append((current, original))
    return result


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="photo_renamer.py",
        description=(
            "Bulk rename photos by date taken (EXIF DateTimeOriginal for "
            "JPEG, file modification time otherwise). Dry run by default; "
            "pass --apply to actually rename."
        ),
        epilog=(
            'Examples:\n'
            '  python3 photo_renamer.py ~/Pictures/trip\n'
            '  python3 photo_renamer.py ~/Pictures/trip --pattern "{date}_{seq:03d}" --apply\n'
            '  python3 photo_renamer.py ~/Pictures --recursive --prefix vacation --apply\n'
            '  python3 photo_renamer.py --undo ~/Pictures/trip/photo-renamer-undo-20260101-120000.json'
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("folder", nargs="?", help="folder containing photos")
    parser.add_argument(
        "--pattern", default=DEFAULT_PATTERN,
        help='name pattern, e.g. "{date}_{seq:03d}" (default: %(default)s). '
             "Placeholders: {date} {time} {datetime} {year} {month} {day} "
             "{seq} {seq:03d} {original} {ext}",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true",
                      help="only show the plan (this is the default)")
    mode.add_argument("--apply", action="store_true",
                      help="actually rename files and write an undo log")
    parser.add_argument("--recursive", action="store_true",
                        help="also process subfolders")
    parser.add_argument("--ext", metavar="LIST",
                        help="comma-separated extensions to include, e.g. jpg,png "
                             f"(default: {','.join(DEFAULT_EXTENSIONS)})")
    parser.add_argument("--prefix", default="",
                        help="prefix added before every new name, e.g. --prefix vacation")
    parser.add_argument("--seq-start", type=int, default=1,
                        help="first sequence number (default: %(default)s)")
    parser.add_argument("--undo", metavar="LOGFILE",
                        help="restore original names from an undo log JSON file")
    parser.add_argument("--json", action="store_true",
                        help="print machine-readable JSON instead of text")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return parser


def _print_plan(plan: Plan, applied: bool, undo_log: Optional[Path]) -> None:
    label = "renamed" if applied else "dry-run"
    for item in plan.items:
        date_text = (
            item.taken_at.strftime("%Y-%m-%d %H:%M:%S") if item.taken_at else "unknown"
        )
        if item.status in ("planned", "renamed"):
            line = (
                f"[{label}] {item.source.name} -> {item.target.name} "
                f"(date: {item.date_source} {date_text})"
            )
            if item.reason:
                line += f" [{item.reason}]"
            print(line)
        elif item.status == "skipped":
            print(f"[skipped] {item.source.name} ({item.reason})")
        else:
            print(f"[error] {item.source.name} ({item.reason})")

    renamed = sum(1 for item in plan.items if item.status == "renamed")
    planned = sum(1 for item in plan.items if item.status == "planned")
    print(
        f"Summary: scanned={plan.scanned} "
        f"{'renamed' if applied else 'planned'}={renamed if applied else planned} "
        f"skipped={len(plan.skipped)} errors={len(plan.errors)}"
    )
    if applied and undo_log is not None:
        print(f"Undo log: {undo_log}")
    if not applied:
        print("Dry run only - no files changed. Re-run with --apply to rename.")


def _run_undo(args: argparse.Namespace) -> int:
    log_path = Path(args.undo)
    if not log_path.is_file():
        print(f"Error: undo log not found: {log_path}", file=sys.stderr)
        return 2
    try:
        result = undo(log_path, dry_run=args.dry_run)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"Error: could not read undo log: {exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps({
            "mode": "undo",
            "dry_run": bool(args.dry_run),
            "restored": [{"from": str(a), "to": str(b)} for a, b in result.restored],
            "planned": [{"from": str(a), "to": str(b)} for a, b in result.planned],
            "skipped": [{"path": str(p), "reason": r} for p, r in result.skipped],
            "summary": {
                "restored": len(result.restored),
                "planned": len(result.planned),
                "skipped": len(result.skipped),
            },
        }, indent=2))
    else:
        label = "dry-run" if args.dry_run else "restored"
        shown = result.planned if args.dry_run else result.restored
        for current, original in shown:
            print(f"[{label}] {current.name} -> {original.name}")
        for path, reason in result.skipped:
            print(f"[skipped] {path.name} ({reason})")
        count = len(result.planned) if args.dry_run else len(result.restored)
        print(
            f"Summary: {'planned' if args.dry_run else 'restored'}={count} "
            f"skipped={len(result.skipped)}"
        )
        if args.dry_run:
            print("Dry run only - no files changed. Re-run without --dry-run to undo.")
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.undo:
        return _run_undo(args)

    if not args.folder:
        parser.error("a folder is required (or use --undo LOGFILE)")
    folder = Path(args.folder).expanduser()
    if not folder.is_dir():
        print(f"Error: folder not found: {folder}", file=sys.stderr)
        return 2
    if args.seq_start < 0:
        print("Error: --seq-start must be 0 or greater.", file=sys.stderr)
        return 2

    try:
        extensions = parse_extensions(args.ext)
        plan = plan_renames(
            folder,
            pattern=args.pattern,
            recursive=args.recursive,
            extensions=extensions,
            prefix=args.prefix,
            seq_start=args.seq_start,
        )
    except PatternError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    undo_log: Optional[Path] = None
    if args.apply:
        undo_log = apply_plan(plan)

    if args.json:
        renamed = sum(1 for item in plan.items if item.status == "renamed")
        print(json.dumps({
            "mode": "apply" if args.apply else "dry-run",
            "folder": str(folder),
            "pattern": args.pattern,
            "undo_log": str(undo_log) if undo_log else None,
            "items": [item.to_dict() for item in plan.items],
            "summary": {
                "scanned": plan.scanned,
                "planned": len(plan.planned),
                "renamed": renamed,
                "skipped": len(plan.skipped),
                "errors": len(plan.errors),
            },
        }, indent=2))
    else:
        _print_plan(plan, applied=args.apply, undo_log=undo_log)

    return 1 if plan.errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
