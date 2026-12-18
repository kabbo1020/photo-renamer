"""Tests for photo_renamer. Run from the project root:

    python3 -m unittest discover -s tests -v
"""

import io
import json
import os
import struct
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import photo_renamer as pr


def make_jpeg_with_exif(dt_text="2023:05:17 14:30:05", endian="<"):
    """Build a minimal synthetic JPEG carrying an EXIF DateTimeOriginal."""
    order = b"II" if endian == "<" else b"MM"
    # Layout: header(8) IFD0(18) ExifIFD(18) datetime string(20)
    ifd0_offset = 8
    exif_offset = ifd0_offset + 18
    string_offset = exif_offset + 18
    encoded = dt_text.encode("ascii") + b"\x00"
    assert len(encoded) == 20

    tiff = bytearray()
    tiff += order
    tiff += struct.pack(endian + "H", 42)
    tiff += struct.pack(endian + "I", ifd0_offset)
    # IFD0: one entry, Exif IFD pointer.
    tiff += struct.pack(endian + "H", 1)
    tiff += struct.pack(endian + "HHI", 0x8769, 4, 1)
    tiff += struct.pack(endian + "I", exif_offset)
    tiff += struct.pack(endian + "I", 0)  # next IFD
    # Exif IFD: one entry, DateTimeOriginal (ASCII, 20 bytes).
    tiff += struct.pack(endian + "H", 1)
    tiff += struct.pack(endian + "HHI", 0x9003, 2, len(encoded))
    tiff += struct.pack(endian + "I", string_offset)
    tiff += struct.pack(endian + "I", 0)
    tiff += encoded

    payload = b"Exif\x00\x00" + bytes(tiff)
    jpeg = b"\xff\xd8"  # SOI
    jpeg += b"\xff\xe1" + struct.pack(">H", len(payload) + 2) + payload  # APP1
    jpeg += b"\xff\xd9"  # EOI
    return jpeg


def set_mtime(path, dt):
    stamp = dt.timestamp()
    os.utime(path, (stamp, stamp))


class PatternTests(unittest.TestCase):
    def setUp(self):
        self.dt = datetime(2024, 3, 9, 7, 5, 1)

    def test_date_placeholder(self):
        self.assertEqual(
            pr.format_pattern("{date}_{seq}", self.dt, 1, "IMG_1", "jpg"),
            "2024-03-09_1.jpg",
        )

    def test_seq_padding(self):
        self.assertEqual(
            pr.format_pattern("{seq:03d}", self.dt, 7, "IMG_1", "jpg"), "007.jpg"
        )
        self.assertEqual(
            pr.format_pattern("{seq:05d}", self.dt, 42, "IMG_1", "png"), "00042.png"
        )

    def test_seq_without_padding(self):
        self.assertEqual(
            pr.format_pattern("photo-{seq}", self.dt, 123, "IMG_1", "jpg"),
            "photo-123.jpg",
        )

    def test_time_and_datetime_placeholders(self):
        self.assertEqual(
            pr.format_pattern("{datetime}", self.dt, 1, "x", "jpg"),
            "2024-03-09_070501.jpg",
        )
        self.assertEqual(
            pr.format_pattern("{time}", self.dt, 1, "x", "jpg"), "070501.jpg"
        )

    def test_year_month_day_placeholders(self):
        self.assertEqual(
            pr.format_pattern("{year}/{month}-{day}", self.dt, 1, "x", "jpg"),
            "2024_03-09.jpg",  # slash is sanitized, never creates folders
        )

    def test_original_and_ext_placeholders(self):
        self.assertEqual(
            pr.format_pattern("{date}_{original}.{ext}", self.dt, 1, "beach", "JPG"),
            "2024-03-09_beach.jpg",
        )

    def test_ext_not_duplicated(self):
        name = pr.format_pattern("{original}.{ext}", self.dt, 1, "beach", "jpg")
        self.assertEqual(name, "beach.jpg")

    def test_prefix(self):
        self.assertEqual(
            pr.format_pattern("{date}", self.dt, 1, "x", "jpg", prefix="vacation"),
            "vacation_2024-03-09.jpg",
        )

    def test_unknown_placeholder_raises_friendly_error(self):
        with self.assertRaises(pr.PatternError) as ctx:
            pr.validate_pattern("{camera}_{seq}")
        self.assertIn("Unknown placeholder {camera}", str(ctx.exception))
        self.assertIn("{date}", str(ctx.exception))

    def test_invalid_seq_format_raises(self):
        with self.assertRaises(pr.PatternError):
            pr.validate_pattern("{seq:abc}")

    def test_format_spec_on_non_seq_raises(self):
        with self.assertRaises(pr.PatternError):
            pr.validate_pattern("{date:03d}")


class ExifTests(unittest.TestCase):
    def test_exif_datetime_little_endian(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "a.jpg"
            path.write_bytes(make_jpeg_with_exif("2023:05:17 14:30:05", "<"))
            self.assertEqual(
                pr.parse_exif_datetime(path), datetime(2023, 5, 17, 14, 30, 5)
            )

    def test_exif_datetime_big_endian(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "a.jpg"
            path.write_bytes(make_jpeg_with_exif("2020:12:31 23:59:58", ">"))
            self.assertEqual(
                pr.parse_exif_datetime(path), datetime(2020, 12, 31, 23, 59, 58)
            )

    def test_non_jpeg_has_no_exif(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "a.png"
            path.write_bytes(b"\x89PNG not really a png")
            self.assertIsNone(pr.parse_exif_datetime(path))

    def test_jpeg_without_exif_falls_back_to_mtime(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "a.jpg"
            path.write_bytes(b"\xff\xd8\xff\xd9")
            set_mtime(path, datetime(2022, 1, 2, 3, 4, 5))
            taken, source = pr.get_photo_datetime(path)
            self.assertEqual(source, "mtime")
            self.assertEqual(taken, datetime(2022, 1, 2, 3, 4, 5))

    def test_exif_preferred_over_mtime(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "a.jpg"
            path.write_bytes(make_jpeg_with_exif())
            set_mtime(path, datetime(1999, 1, 1))
            taken, source = pr.get_photo_datetime(path)
            self.assertEqual(source, "exif")
            self.assertEqual(taken, datetime(2023, 5, 17, 14, 30, 5))


class RenameTests(unittest.TestCase):
    def make_photo(self, folder, name, dt, content=b"photo"):
        path = Path(folder) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        set_mtime(path, dt)
        return path

    def run_cli(self, args):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = pr.main(args)
        return code, out.getvalue(), err.getvalue()

    def test_dry_run_changes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.make_photo(tmp, "IMG_1.jpg", datetime(2024, 3, 9, 10, 0, 0))
            code, out, _ = self.run_cli([tmp])
            self.assertEqual(code, 0)
            self.assertIn("dry-run", out)
            self.assertIn("2024-03-09_001.jpg", out)
            self.assertTrue((Path(tmp) / "IMG_1.jpg").exists())
            self.assertFalse((Path(tmp) / "2024-03-09_001.jpg").exists())

    def test_apply_renames_and_writes_undo_log(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.make_photo(tmp, "IMG_1.jpg", datetime(2024, 3, 9, 10, 0, 0))
            self.make_photo(tmp, "IMG_2.jpg", datetime(2024, 3, 9, 11, 0, 0))
            code, out, _ = self.run_cli([tmp, "--apply"])
            self.assertEqual(code, 0)
            self.assertTrue((Path(tmp) / "2024-03-09_001.jpg").exists())
            self.assertTrue((Path(tmp) / "2024-03-09_002.jpg").exists())
            logs = list(Path(tmp).glob("photo-renamer-undo-*.json"))
            self.assertEqual(len(logs), 1)
            data = json.loads(logs[0].read_text())
            self.assertEqual(len(data["renames"]), 2)

    def test_apply_then_undo_round_trip(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.make_photo(tmp, "IMG_1.jpg", datetime(2024, 3, 9, 10, 0, 0))
            self.make_photo(tmp, "IMG_2.jpg", datetime(2024, 3, 10, 10, 0, 0))
            self.run_cli([tmp, "--apply"])
            log = next(Path(tmp).glob("photo-renamer-undo-*.json"))
            code, out, _ = self.run_cli(["--undo", str(log)])
            self.assertEqual(code, 0)
            self.assertTrue((Path(tmp) / "IMG_1.jpg").exists())
            self.assertTrue((Path(tmp) / "IMG_2.jpg").exists())
            self.assertFalse((Path(tmp) / "2024-03-09_001.jpg").exists())

    def test_undo_dry_run_changes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.make_photo(tmp, "IMG_1.jpg", datetime(2024, 3, 9, 10, 0, 0))
            self.run_cli([tmp, "--apply"])
            log = next(Path(tmp).glob("photo-renamer-undo-*.json"))
            code, out, _ = self.run_cli(["--undo", str(log), "--dry-run"])
            self.assertEqual(code, 0)
            self.assertTrue((Path(tmp) / "2024-03-09_001.jpg").exists())

    def test_undo_skips_when_original_name_taken(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.make_photo(tmp, "IMG_1.jpg", datetime(2024, 3, 9, 10, 0, 0))
            self.run_cli([tmp, "--apply"])
            self.make_photo(tmp, "IMG_1.jpg", datetime(2024, 4, 1), content=b"new")
            log = next(Path(tmp).glob("photo-renamer-undo-*.json"))
            code, out, _ = self.run_cli(["--undo", str(log)])
            self.assertIn("skipped", out)
            # Neither file was overwritten.
            self.assertEqual((Path(tmp) / "IMG_1.jpg").read_bytes(), b"new")
            self.assertTrue((Path(tmp) / "2024-03-09_001.jpg").exists())

    def test_collision_gets_suffix_never_overwrites(self):
        with tempfile.TemporaryDirectory() as tmp:
            # A directory already occupies the target name; it is not a
            # photo being renamed, so the photo must get a -1 suffix.
            blocker = Path(tmp) / "2024-03-09_001.jpg"
            blocker.mkdir()
            (blocker / "keep.txt").write_bytes(b"keep me")
            self.make_photo(tmp, "IMG_9.jpg", datetime(2024, 3, 9, 10, 0, 0),
                            content=b"new photo")
            plan = pr.plan_renames(Path(tmp), pattern="{date}_{seq:03d}")
            pr.apply_plan(plan)
            self.assertEqual((blocker / "keep.txt").read_bytes(), b"keep me")
            renamed = Path(tmp) / "2024-03-09_001-1.jpg"
            self.assertEqual(renamed.read_bytes(), b"new photo")

    def test_duplicate_targets_get_suffixes(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.make_photo(tmp, "a.jpg", datetime(2024, 3, 9, 10, 0, 0))
            self.make_photo(tmp, "b.jpg", datetime(2024, 3, 9, 11, 0, 0))
            code, _, _ = self.run_cli([tmp, "--pattern", "{date}", "--apply"])
            self.assertEqual(code, 0)
            self.assertTrue((Path(tmp) / "2024-03-09.jpg").exists())
            self.assertTrue((Path(tmp) / "2024-03-09-1.jpg").exists())

    def test_swap_names_two_phase(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.make_photo(tmp, "first.jpg", datetime(2024, 1, 2), content=b"one")
            self.make_photo(tmp, "second.jpg", datetime(2024, 1, 1), content=b"two")
            plan = pr.Plan(folder=Path(tmp), scanned=2)
            plan.items = [
                pr.RenameItem(Path(tmp) / "first.jpg", Path(tmp) / "second.jpg"),
                pr.RenameItem(Path(tmp) / "second.jpg", Path(tmp) / "first.jpg"),
            ]
            pr.apply_plan(plan)
            self.assertEqual((Path(tmp) / "first.jpg").read_bytes(), b"two")
            self.assertEqual((Path(tmp) / "second.jpg").read_bytes(), b"one")

    def test_recursive(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.make_photo(tmp, "top.jpg", datetime(2024, 3, 9, 10, 0, 0))
            self.make_photo(tmp, "sub/nested.jpg", datetime(2024, 3, 9, 9, 0, 0))
            code, out, _ = self.run_cli([tmp, "--apply"])
            self.assertTrue((Path(tmp) / "sub" / "nested.jpg").exists())
            code, out, _ = self.run_cli([tmp, "--recursive", "--apply"])
            self.assertFalse((Path(tmp) / "sub" / "nested.jpg").exists())
            self.assertEqual(len(list((Path(tmp) / "sub").glob("*.jpg"))), 1)

    def test_extension_filter(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.make_photo(tmp, "a.jpg", datetime(2024, 3, 9, 10, 0, 0))
            self.make_photo(tmp, "b.png", datetime(2024, 3, 9, 11, 0, 0))
            self.make_photo(tmp, "notes.txt", datetime(2024, 3, 9, 12, 0, 0))
            code, out, _ = self.run_cli([tmp, "--ext", "png", "--apply"])
            self.assertEqual(code, 0)
            self.assertTrue((Path(tmp) / "a.jpg").exists())
            self.assertTrue((Path(tmp) / "2024-03-09_001.png").exists())
            self.assertTrue((Path(tmp) / "notes.txt").exists())

    def test_seq_start(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.make_photo(tmp, "a.jpg", datetime(2024, 3, 9, 10, 0, 0))
            self.run_cli([tmp, "--seq-start", "100", "--apply"])
            self.assertTrue((Path(tmp) / "2024-03-09_100.jpg").exists())

    def test_sort_by_date_then_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.make_photo(tmp, "z.jpg", datetime(2024, 3, 9, 10, 0, 0))
            self.make_photo(tmp, "a.jpg", datetime(2024, 3, 9, 10, 0, 0))
            self.make_photo(tmp, "m.jpg", datetime(2024, 3, 8, 10, 0, 0))
            plan = pr.plan_renames(Path(tmp))
            sources = [item.source.name for item in plan.items]
            self.assertEqual(sources, ["m.jpg", "a.jpg", "z.jpg"])

    def test_already_named_file_is_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.make_photo(tmp, "2024-03-09_001.jpg", datetime(2024, 3, 9, 10, 0, 0))
            code, out, _ = self.run_cli([tmp, "--apply"])
            self.assertEqual(code, 0)
            self.assertIn("skipped=1", out)
            self.assertTrue((Path(tmp) / "2024-03-09_001.jpg").exists())

    def test_json_output_reports_date_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            exif_path = Path(tmp) / "exif.jpg"
            exif_path.write_bytes(make_jpeg_with_exif())
            self.make_photo(tmp, "plain.png", datetime(2024, 3, 9, 10, 0, 0))
            code, out, _ = self.run_cli([tmp, "--json"])
            self.assertEqual(code, 0)
            data = json.loads(out)
            self.assertEqual(data["summary"]["scanned"], 2)
            by_name = {Path(i["source"]).name: i for i in data["items"]}
            self.assertEqual(by_name["exif.jpg"]["date_source"], "exif")
            self.assertEqual(by_name["plain.png"]["date_source"], "mtime")

    def test_unknown_placeholder_cli_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.make_photo(tmp, "a.jpg", datetime(2024, 3, 9, 10, 0, 0))
            code, _, err = self.run_cli([tmp, "--pattern", "{camera}"])
            self.assertEqual(code, 2)
            self.assertIn("Unknown placeholder", err)

    def test_missing_folder_error(self):
        code, _, err = self.run_cli(["/definitely/not/a/folder"])
        self.assertEqual(code, 2)
        self.assertIn("folder not found", err)


if __name__ == "__main__":
    unittest.main()
