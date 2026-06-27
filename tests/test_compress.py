#!/usr/bin/env python3
"""
Test suite for compress.py. Pure stdlib (unittest) so it runs without pip.

Run:   python3 -m unittest discover -s tests        (from repo root)
  or:  python3 tests/test_compress.py

Tests split into two groups:
  - Unit tests for mode inference / arg validation (no ffmpeg needed).
  - Integration tests that actually encode and run safety checks. These need
    ffmpeg/ffprobe on PATH; check-scenario clips are generated on the fly with
    `ffmpeg -f lavfi`, and a couple of tests use the small real fixture
    breathing_hevc.mp4 (synthetic patterns score too low on SSIM to validate a
    passing encode). Integration tests skip cleanly if ffmpeg or the fixture
    is missing.
"""

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import compress  # noqa: E402

FIXTURES = Path(__file__).resolve().parent / "fixtures"
SMALL_FIXTURE = FIXTURES / "bbb_small_hevc.mp4"  # ~180K, passes checks at defaults
HAVE_FFMPEG = shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None


def make_opts(**overrides):
    """A minimal opts namespace with safety-check + encode defaults."""
    base = dict(
        engine="software",
        maxrate=compress.DEFAULT_MAXRATE,
        jobs=1,
        suffix="reencoded",
        dry_run=False,
        duration_tolerance=compress.DEFAULT_DURATION_TOLERANCE,
        ssim_threshold=compress.DEFAULT_SSIM_THRESHOLD,
        psnr_threshold=compress.DEFAULT_PSNR_THRESHOLD,
        audio_diff_threshold=compress.DEFAULT_AUDIO_DIFF_THRESHOLD,
    )
    base.update(overrides)
    return argparse.Namespace(**base)


def _ffmpeg(*args):
    subprocess.run(["ffmpeg", "-y", "-v", "error", *args], check=True)


def make_clip(path, duration=2, audio=True, size="320x240"):
    """Generate a small synthetic test clip."""
    args = ["-f", "lavfi", "-i", f"testsrc=size={size}:rate=30:duration={duration}"]
    if audio:
        args += ["-f", "lavfi", "-i", f"sine=frequency=440:duration={duration}",
                 "-shortest", "-c:a", "aac"]
    args += ["-c:v", "libx264", str(path)]
    _ffmpeg(*args)


# --------------------------------------------------------------------------
# Unit tests: mode inference & validation (no ffmpeg)
# --------------------------------------------------------------------------
class TestInferMode(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def test_no_args_is_folder_over_cwd(self):
        mode, target = compress.infer_mode([])
        self.assertEqual(mode, "folder")
        self.assertEqual(target, Path.cwd())

    def test_single_dir_is_folder(self):
        mode, target = compress.infer_mode([str(self.tmp)])
        self.assertEqual(mode, "folder")
        self.assertEqual(target, self.tmp)

    def test_single_media_file_is_file_mode(self):
        f = self.tmp / "a.mp4"
        f.touch()
        mode, targets = compress.infer_mode([str(f)])
        self.assertEqual(mode, "file")
        self.assertEqual(targets, [f])

    def test_multiple_media_files_is_file_mode(self):
        files = []
        for n in ("a.mp4", "b.mov", "c.webm"):
            p = self.tmp / n
            p.touch()
            files.append(p)
        mode, targets = compress.infer_mode([str(p) for p in files])
        self.assertEqual(mode, "file")
        self.assertEqual(targets, files)

    def test_non_media_file_rejected(self):
        f = self.tmp / "notes.txt"
        f.touch()
        with self.assertRaises(ValueError):
            compress.infer_mode([str(f)])

    def test_missing_path_rejected(self):
        with self.assertRaises(ValueError):
            compress.infer_mode([str(self.tmp / "nope.mp4")])

    def test_mixing_dir_and_file_rejected(self):
        f = self.tmp / "a.mp4"
        f.touch()
        with self.assertRaises(ValueError):
            compress.infer_mode([str(f), str(self.tmp)])

    def test_is_video_extensions(self):
        self.assertTrue(compress.is_video("x.MP4"))
        self.assertTrue(compress.is_video("x.mkv"))
        self.assertFalse(compress.is_video("x.txt"))


class TestHelpers(unittest.TestCase):
    def test_double_rate(self):
        self.assertEqual(compress._double_rate("1000k"), "2000k")
        self.assertEqual(compress._double_rate("2M"), "4M")

    def test_maxrate_args_none(self):
        self.assertEqual(compress._maxrate_args(None), [])

    def test_maxrate_args_set(self):
        self.assertEqual(
            compress._maxrate_args("1000k"),
            ["-maxrate", "1000k", "-bufsize", "2000k"],
        )

    def test_software_cmd_has_no_cap_by_default(self):
        cmd = compress._build_ffmpeg_cmd("s.mp4", "t.mp4", 28, "software", None)
        self.assertIn("libx265", cmd)
        self.assertNotIn("-maxrate", cmd)

    def test_hardware_cmd_uses_videotoolbox(self):
        cmd = compress._build_ffmpeg_cmd("s.mp4", "t.mp4", 28, "hardware", "1000k")
        self.assertIn("hevc_videotoolbox", cmd)
        self.assertIn("-maxrate", cmd)

    def test_progress_flag_adds_pipe(self):
        on = compress._build_ffmpeg_cmd("s.mp4", "t.mp4", 28, "software", None, progress=True)
        self.assertIn("-progress", on)
        self.assertIn("pipe:1", on)
        off = compress._build_ffmpeg_cmd("s.mp4", "t.mp4", 28, "software", None)
        self.assertNotIn("-progress", off)

    def test_progress_stats_percent(self):
        block = {"out_time_us": "3000000", "bitrate": "850.0kbits/s",
                 "speed": "3.2x", "total_size": "1024", "progress": "continue"}
        st = compress._progress_stats(block, total_dur=6.0)
        self.assertAlmostEqual(st["pct"], 50.0, places=1)
        self.assertEqual(st["bitrate"], "850.0kbits/s")
        self.assertEqual(st["speed"], "3.2x")

    def test_progress_stats_unknown_duration(self):
        st = compress._progress_stats({"out_time_us": "1000000"}, total_dur=0)
        self.assertIsNone(st["pct"])

    def test_human_bitrate(self):
        self.assertEqual(compress._human_bitrate(5_100_000), "5.1Mbit/s")
        self.assertEqual(compress._human_bitrate(850_000), "850kbit/s")
        self.assertEqual(compress._human_bitrate(0), "-")
        self.assertEqual(compress._human_bitrate(None), "-")


# --------------------------------------------------------------------------
# Integration tests: safety checks (synthetic clips)
# --------------------------------------------------------------------------
@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg/ffprobe not on PATH")
class TestSafetyChecks(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp())
        cls.src = cls.tmp / "src.mp4"
        make_clip(cls.src, duration=3, audio=True)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_identical_passes(self):
        # A file compared against itself must pass all checks.
        reasons = compress.run_checks(self.src, self.src, make_opts(ssim_threshold=0.90))
        self.assertEqual(reasons, [], reasons)

    def test_duration_mismatch_caught(self):
        out = self.tmp / "trunc.mp4"
        _ffmpeg("-i", str(self.src), "-t", "1", "-c", "copy", str(out))
        reasons = compress.run_checks(self.src, out, make_opts())
        self.assertTrue(any("duration" in r for r in reasons), reasons)

    def test_audio_missing_caught(self):
        out = self.tmp / "noaudio.mp4"
        _ffmpeg("-i", str(self.src), "-an", "-c:v", "copy", str(out))
        reasons = compress.run_checks(self.src, out, make_opts())
        self.assertTrue(any("audio stream missing" in r for r in reasons), reasons)

    def test_silent_audio_caught(self):
        out = self.tmp / "silent.mp4"
        _ffmpeg("-i", str(self.src), "-af", "volume=0", "-c:v", "copy", str(out))
        reasons = compress.run_checks(self.src, out, make_opts())
        self.assertTrue(any("silent" in r for r in reasons), reasons)

    def test_video_corruption_caught(self):
        out = self.tmp / "blur.mp4"
        _ffmpeg("-i", str(self.src), "-vf", "boxblur=20:5", "-c:a", "copy", str(out))
        reasons = compress.run_checks(self.src, out, make_opts(ssim_threshold=0.90))
        self.assertTrue(any("SSIM" in r for r in reasons), reasons)


# --------------------------------------------------------------------------
# Integration tests: encode pipeline (real fixture)
# --------------------------------------------------------------------------
@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg/ffprobe not on PATH")
@unittest.skipUnless(SMALL_FIXTURE.exists(), f"missing fixture {SMALL_FIXTURE}")
class TestEncodePipeline(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.src = self.tmp / "clip.mp4"
        shutil.copy2(SMALL_FIXTURE, self.src)
        self.src_bytes = self.src.read_bytes()

    def _assert_original_intact(self):
        self.assertEqual(self.src.read_bytes(), self.src_bytes,
                         "original source file was modified")

    def test_success_moves_to_final_and_leaves_no_tmp(self):
        dst = compress.file_mode_dst(self.src)
        ok, msg = compress.encode_one(self.src, dst, make_opts())
        self.assertTrue(ok, msg)
        self.assertTrue(Path(dst).exists())
        self.assertEqual(list(self.tmp.glob("tmp_*")), [])
        self._assert_original_intact()

    def test_failed_check_leaves_tmp_and_no_final(self):
        dst = compress.file_mode_dst(self.src)
        # Impossible SSIM threshold -> safety check always fails.
        ok, msg = compress.encode_one(self.src, dst, make_opts(ssim_threshold=0.99999))
        self.assertFalse(ok)
        self.assertFalse(Path(dst).exists())
        self.assertTrue(list(self.tmp.glob("tmp_*")), "tmp file should be left on disk")
        self._assert_original_intact()

    def test_idempotent_skip(self):
        # First run produces output; second run should skip it.
        rc = compress.run_file_mode([self.src], make_opts())
        self.assertEqual(rc, 0)
        self.assertTrue(compress.already_compressed_file_mode(self.src))

    def test_multi_arg_validation_rejects_nonmedia(self):
        bad = self.tmp / "notes.txt"
        bad.write_text("x")
        with self.assertRaises(ValueError):
            compress.infer_mode([str(self.src), str(bad)])


@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg/ffprobe not on PATH")
@unittest.skipUnless(SMALL_FIXTURE.exists(), f"missing fixture {SMALL_FIXTURE}")
class TestFolderMode(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.root = self.tmp / "tree"
        (self.root / "sub").mkdir(parents=True)
        shutil.copy2(SMALL_FIXTURE, self.root / "a.mp4")
        shutil.copy2(SMALL_FIXTURE, self.root / "sub" / "b.mp4")
        (self.root / "sub" / "notes.txt").write_text("hello")
        (self.root / "readme.md").write_text("readme")

    def test_plan_is_side_effect_free(self):
        dest_root, dirs, copy_jobs, video_jobs, skip_jobs = \
            compress.plan_folder(self.root, "reencoded")
        self.assertFalse(dest_root.exists(), "plan_folder must not create output")
        self.assertEqual(len(video_jobs), 2)
        self.assertEqual(len(copy_jobs), 2)

    def test_dry_run_writes_nothing(self):
        dest_root = self.tmp / "tree_reencoded"
        compress.run_folder_mode(self.root, make_opts(dry_run=True))
        self.assertFalse(dest_root.exists())

    def test_mirror_copies_nonvideo_and_reencodes_video(self):
        compress.run_folder_mode(self.root, make_opts())
        dest = self.tmp / "tree_reencoded"
        # structure + non-video copies are byte-identical
        self.assertEqual((dest / "sub" / "notes.txt").read_text(), "hello")
        self.assertEqual((dest / "readme.md").read_text(), "readme")
        self.assertEqual((self.root / "sub" / "notes.txt").read_bytes(),
                         (dest / "sub" / "notes.txt").read_bytes())
        # videos reencoded to .mp4 in mirrored locations
        self.assertTrue((dest / "a.mp4").exists())
        self.assertTrue((dest / "sub" / "b.mp4").exists())
        # original tree untouched
        self.assertTrue((self.root / "a.mp4").exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
