#!/usr/bin/env python3
"""
Reencode video files to HEVC/AAC .mp4, shrinking file size while preserving
perceptible quality, with strict safety guarantees around the originals.

See REQUIREMENTS.md for the full behavior spec. Highlights:

  - Mode is inferred from the positional arguments (no --scope flag):
      * no args                 -> folder mode over the current directory
      * one directory           -> folder mode over that directory
      * one media file          -> file mode
      * many media files        -> file mode (all validated up front)
  - File mode writes "<name>_compressed_<YYYYMMDD>.mp4" next to each source.
  - Folder mode mirrors the whole tree into "<root>_<suffix>": videos are
    reencoded, every non-video file is copied verbatim, the original tree is
    never touched.
  - Two engines: software (libx265, default, best compression) or hardware
    (hevc_videotoolbox on Apple Silicon, faster).
  - Every encode is written to a tmp file, safety-checked (duration, audio,
    frame SSIM/PSNR), and only then atomically moved into place. On failure the
    tmp file is LEFT ON DISK for inspection. Originals are NEVER deleted.

Requires ffmpeg/ffprobe on PATH. Pure standard library otherwise.
"""

import argparse
import concurrent.futures
import json
import math
import multiprocessing
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from datetime import date
from pathlib import Path

__version__ = "1.0.1"

# ===== Encoding config (single source of truth) =====
SRC_EXTENSIONS = ("webm", "mp4", "mov", "mkv")
SUFFIX_TAG = "compressed"          # per-file output marker (file mode)
DATE_SUFFIX = date.today().strftime("%Y%m%d")

VIDEO_TAG = "hvc1"
AUDIO_CODEC = "aac"
AUDIO_BITRATE = "128k"
HWACCEL = "videotoolbox"           # decode-side acceleration (both engines)
MAX_WIDTH = 1280
MAX_HEIGHT = 720
MAX_FPS = 30
# No hard bitrate ceiling by default: CRF drives quality and still shrinks files.
# A cap (e.g. "1000k") forces the encoder below the CRF target on high-detail /
# motion content, visibly degrading it. Set one via --maxrate only when you need
# a guaranteed peak bitrate (e.g. slides/screen recordings). bufsize tracks 2x.
DEFAULT_MAXRATE = None
QUALITY = 28                       # primary CRF / quality (lower = better/bigger)
QUALITY_RETRY_STEPS = (32, 36, 40)  # retried in order if output > source size

# Fits within MAX_WIDTH x MAX_HEIGHT preserving aspect ratio, never upscales
# (min(iw,W)/min(ih,H) caps the target box to the source so smaller sources are
# left untouched); caps fps to MAX_FPS without forcing slower sources up.
SCALE_FILTER = (
    "fps=fps='min({fps},source_fps)',"
    "scale=w='min(iw,{w})':h='min(ih,{h})':"
    "force_original_aspect_ratio=decrease:force_divisible_by=2"
).format(fps=MAX_FPS, w=MAX_WIDTH, h=MAX_HEIGHT)

# ===== Safety-check defaults =====
DEFAULT_DURATION_TOLERANCE = 0.5   # seconds
# Primary gate. 0.90 is the level that cleanly separates a good CRF encode from a
# visibly degraded one on real footage: well-encoded high-motion clips bottom out
# around 0.92-0.93 (partly frame-sampling jitter, see FRAME_MATCH_WINDOW), while a
# bitrate-starved encode with smeared detail scores ~0.84-0.86. 0.93 was a touch
# too strict and false-flagged good output; raise it back if you want a stricter bar.
DEFAULT_SSIM_THRESHOLD = 0.90
DEFAULT_PSNR_THRESHOLD = 30.0      # min PSNR (dB), secondary corroborating signal
DEFAULT_AUDIO_DIFF_THRESHOLD = 0.15  # max normalized RMS amplitude diff
FRAME_SAMPLE_POINTS = (0.0, 0.1, 0.5, 0.9)  # fractions of the timeline
# When fps is resampled (e.g. 60fps source -> 30fps output), the source and
# output frames nearest a given timestamp can be a few ms apart; on high-motion
# content that offset alone tanks SSIM even when the encode is fine. So at each
# sample point we search +/- this many output-frame intervals in the source for
# the best-matching frame and score against that (temporal alignment, not exact
# timestamp). 0 disables the search (exact-timestamp comparison).
FRAME_MATCH_WINDOW = 2
AUDIBLE_FLOOR_DBFS = -60.0         # source above this is considered "has sound"
# Output below this is treated as true (near-inf) digital silence. Kept well
# below typical quiet-but-real audio (~-50 dBFS) so a faithfully preserved quiet
# track is NOT flagged; genuine dead tracks (volume=0 -> -inf) still are. Merely
# quiet output is then judged by the amplitude-diff check instead.
SILENCE_FLOOR_DBFS = -70.0
# ====================================================


# --------------------------------------------------------------------------
# subprocess helpers
# --------------------------------------------------------------------------
def _run(cmd):
    """Run a command, capturing stdout/stderr as text. Never raises on nonzero."""
    return subprocess.run(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
    )


def _have_encoder(name):
    res = _run(["ffmpeg", "-hide_banner", "-encoders"])
    return name in res.stdout


def is_video(path):
    return Path(path).suffix.lower().lstrip(".") in SRC_EXTENSIONS


# --------------------------------------------------------------------------
# ffprobe metadata
# --------------------------------------------------------------------------
def probe_duration(path):
    """Container duration in seconds, or None if unset/unreadable."""
    res = _run([
        "ffprobe", "-v", "error", "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1", str(path),
    ])
    val = res.stdout.strip()
    try:
        d = float(val)
        return d if d > 0 else None
    except ValueError:
        return None


def probe_video_dims(path):
    """(width, height) of the first video stream, or None."""
    res = _run([
        "ffprobe", "-v", "error", "-select_streams", "v:0",
        "-show_entries", "stream=width,height",
        "-of", "csv=p=0:s=x", str(path),
    ])
    m = re.match(r"(\d+)x(\d+)", res.stdout.strip())
    return (int(m.group(1)), int(m.group(2))) if m else None


def probe_audio_streams(path):
    """List of first-class audio stream dicts (codec_type/channels/sample_rate/duration)."""
    res = _run([
        "ffprobe", "-v", "error", "-select_streams", "a",
        "-show_entries", "stream=codec_type,channels,sample_rate,duration",
        "-of", "json", str(path),
    ])
    try:
        return json.loads(res.stdout).get("streams", [])
    except json.JSONDecodeError:
        return []


_RMS_RE = re.compile(r"RMS level dB:\s*(-?inf|-?\d+(?:\.\d+)?)", re.IGNORECASE)


def probe_audio_rms_dbfs(path):
    """Overall RMS level (dBFS) of the first audio stream via astats, or None."""
    # astats prints its summary at info level, so don't suppress below that.
    res = _run([
        "ffmpeg", "-hide_banner", "-v", "info", "-i", str(path), "-map", "0:a:0",
        "-af", "astats=metadata=0:reset=0", "-f", "null", "-",
    ])
    matches = _RMS_RE.findall(res.stderr)
    if not matches:
        return None
    # astats prints per-channel then an "Overall" block; take the last value.
    last = matches[-1].lower()
    if last == "-inf":
        return float("-inf")
    try:
        return float(last)
    except ValueError:
        return None


# --------------------------------------------------------------------------
# Safety checks
# --------------------------------------------------------------------------
def _dbfs_to_linear(db):
    if db == float("-inf"):
        return 0.0
    return 10.0 ** (db / 20.0)


def check_duration(src, out, tolerance):
    reasons = []
    src_d = probe_duration(src)
    out_d = probe_duration(out)
    if src_d is None:
        reasons.append("source duration is unreadable/unset")
    if out_d is None:
        reasons.append("output duration is unreadable/unset")
    if src_d is not None and out_d is not None:
        if abs(src_d - out_d) > tolerance:
            reasons.append(
                f"duration mismatch: source {src_d:.2f}s vs output {out_d:.2f}s "
                f"(>{tolerance}s tolerance)"
            )
    return reasons


def check_audio(src, out, duration_tolerance, audio_diff_threshold):
    reasons = []
    src_streams = probe_audio_streams(src)
    out_streams = probe_audio_streams(out)

    if not src_streams:
        # Source has no audio; nothing to verify.
        return reasons
    if not out_streams:
        reasons.append("audio stream missing in output (source has audio)")
        return reasons

    s, o = src_streams[0], out_streams[0]
    if s.get("channels") != o.get("channels"):
        reasons.append(
            f"audio channel count changed: source {s.get('channels')} "
            f"vs output {o.get('channels')}"
        )
    if s.get("sample_rate") != o.get("sample_rate"):
        reasons.append(
            f"audio sample rate changed: source {s.get('sample_rate')} "
            f"vs output {o.get('sample_rate')}"
        )

    # Audio stream duration (fall back to container duration when absent).
    def _audio_dur(stream, path):
        try:
            return float(stream.get("duration"))
        except (TypeError, ValueError):
            return probe_duration(path)

    s_dur, o_dur = _audio_dur(s, src), _audio_dur(o, out)
    if s_dur and o_dur and abs(s_dur - o_dur) > duration_tolerance:
        reasons.append(
            f"audio duration mismatch: source {s_dur:.2f}s vs output {o_dur:.2f}s"
        )

    # Loudness / silence via RMS.
    src_rms = probe_audio_rms_dbfs(src)
    out_rms = probe_audio_rms_dbfs(out)
    if src_rms is not None and out_rms is not None:
        if src_rms > AUDIBLE_FLOOR_DBFS and out_rms < SILENCE_FLOOR_DBFS:
            reasons.append(
                f"output audio is silent or near-silent "
                f"(source {src_rms:.1f} dBFS, output {out_rms:.1f} dBFS)"
            )
        else:
            src_amp = _dbfs_to_linear(src_rms)
            out_amp = _dbfs_to_linear(out_rms)
            if src_amp > 0:
                diff = abs(out_amp - src_amp) / src_amp
                if diff > audio_diff_threshold:
                    reasons.append(
                        f"audio amplitude diff {diff:.2f} exceeds "
                        f"threshold {audio_diff_threshold} "
                        f"(source {src_rms:.1f} dBFS, output {out_rms:.1f} dBFS)"
                    )
    return reasons


_SSIM_RE = re.compile(r"All:\s*([0-9.]+)")
_PSNR_RE = re.compile(r"average:\s*([0-9.]+|inf)")


def _extract_frame(path, seek, dst_png, scale=None):
    cmd = ["ffmpeg", "-v", "error", "-y", "-ss", f"{seek:.3f}", "-i", str(path)]
    if scale is not None:
        cmd += ["-vf", f"scale={scale[0]}:{scale[1]}"]
    cmd += ["-frames:v", "1", str(dst_png)]
    res = _run(cmd)
    return res.returncode == 0 and Path(dst_png).exists()


def _frame_ssim(ref_png, cmp_png):
    """Overall SSIM between two equal-size PNGs, or None. (info loglevel needed.)"""
    res = _run([
        "ffmpeg", "-hide_banner", "-v", "info", "-i", ref_png, "-i", cmp_png,
        "-lavfi", "ssim", "-f", "null", "-",
    ])
    m = _SSIM_RE.search(res.stderr)
    return float(m.group(1)) if m else None


def _frame_psnr(ref_png, cmp_png):
    """Average PSNR (dB) between two equal-size PNGs, or None (inf -> math.inf)."""
    res = _run([
        "ffmpeg", "-hide_banner", "-v", "info", "-i", ref_png, "-i", cmp_png,
        "-lavfi", "psnr", "-f", "null", "-",
    ])
    m = _PSNR_RE.search(res.stderr)
    if not m:
        return None
    return math.inf if m.group(1) == "inf" else float(m.group(1))


def check_frames(src, out, ssim_threshold, psnr_threshold):
    reasons = []
    src_d = probe_duration(src)
    if src_d is None:
        return ["cannot sample frames: source duration unknown"]
    # The output may legitimately be downscaled vs the source; SSIM/PSNR require
    # equal dimensions, so extract the source frame pre-scaled to the output's.
    out_dims = probe_video_dims(out)
    step = 1.0 / MAX_FPS
    offsets = [k * step for k in range(-FRAME_MATCH_WINDOW, FRAME_MATCH_WINDOW + 1)]

    with tempfile.TemporaryDirectory(prefix="vc_frames_") as tmpdir:
        for p in FRAME_SAMPLE_POINTS:
            pct = int(p * 100)
            # Clamp away from the exact start/end to dodge decode edge cases.
            seek = min(max(p * src_d, 0.0), max(src_d - 0.2, 0.0))
            out_png = os.path.join(tmpdir, f"out_{pct}.png")
            if not _extract_frame(out, seek, out_png):
                reasons.append(f"could not extract output frame at {pct}%")
                continue

            # Score the output frame against the best temporally-aligned source
            # frame within the search window (see FRAME_MATCH_WINDOW).
            best_ssim, best_src_png = None, None
            for i, off in enumerate(offsets):
                cand = min(max(seek + off, 0.0), max(src_d - 0.05, 0.0))
                src_png = os.path.join(tmpdir, f"src_{pct}_{i}.png")
                if not _extract_frame(src, cand, src_png, scale=out_dims):
                    continue
                ssim = _frame_ssim(src_png, out_png)
                if ssim is not None and (best_ssim is None or ssim > best_ssim):
                    best_ssim, best_src_png = ssim, src_png

            if best_ssim is None:
                reasons.append(f"could not compute SSIM at {pct}%")
                continue
            if best_ssim < ssim_threshold:
                reasons.append(f"SSIM {best_ssim:.3f} below {ssim_threshold} at {pct}%")
            # PSNR is the secondary signal; measure it on the best-matching pair.
            psnr = _frame_psnr(best_src_png, out_png)
            if psnr is not None and psnr < psnr_threshold:
                reasons.append(f"PSNR {psnr:.1f}dB below {psnr_threshold}dB at {pct}%")
    return reasons


def run_checks(src, out, opts):
    """Return a list of failure reasons; empty list == all checks passed."""
    reasons = []
    reasons += check_duration(src, out, opts.duration_tolerance)
    reasons += check_audio(src, out, opts.duration_tolerance, opts.audio_diff_threshold)
    reasons += check_frames(src, out, opts.ssim_threshold, opts.psnr_threshold)
    return reasons


# --------------------------------------------------------------------------
# Encoding
# --------------------------------------------------------------------------
def _maxrate_args(maxrate):
    """ffmpeg -maxrate/-bufsize args for a cap like '1000k', or [] for no cap."""
    if not maxrate:
        return []
    return ["-maxrate", maxrate, "-bufsize", _double_rate(maxrate)]


def _double_rate(rate):
    """'1000k' -> '2000k'. Falls back to the input if it can't be parsed."""
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([kKmM]?)", rate.strip())
    if not m:
        return rate
    return f"{int(float(m.group(1)) * 2)}{m.group(2)}"


def _build_ffmpeg_cmd(src, tmp_dst, quality, engine, maxrate, progress=False):
    if engine == "hardware":
        video_args = [
            "-c:v", "hevc_videotoolbox", "-q:v", str(quality),
            "-tag:v", VIDEO_TAG,
        ]
    else:
        video_args = [
            "-c:v", "libx265", "-crf", str(quality), "-preset", "fast",
            "-tag:v", VIDEO_TAG,
        ]
    # `-progress pipe:1` writes machine-readable key=value progress to stdout.
    progress_args = ["-progress", "pipe:1", "-nostats"] if progress else []
    return [
        "ffmpeg", "-y", *progress_args, "-hwaccel", HWACCEL, "-i", str(src),
        "-vf", SCALE_FILTER,
        *video_args,
        *_maxrate_args(maxrate),
        "-c:a", AUDIO_CODEC, "-b:a", AUDIO_BITRATE,
        str(tmp_dst), "-loglevel", "error",
    ]


def _progress_stats(block, total_dur):
    """Turn one ffmpeg -progress key=value block into a display dict."""
    secs = None
    us = block.get("out_time_us")
    if us and us.lstrip("-").isdigit():
        secs = int(us) / 1_000_000
    elif block.get("out_time") and ":" in block["out_time"]:
        try:
            h, m, s = block["out_time"].split(":")
            secs = int(h) * 3600 + int(m) * 60 + float(s)
        except ValueError:
            secs = None
    pct = None
    if secs is not None and total_dur:
        pct = max(0.0, min(100.0, 100.0 * secs / total_dur))
    return {
        "pct": pct,
        "bitrate": (block.get("bitrate") or "").strip(),
        "speed": (block.get("speed") or "").strip(),
        "size": (block.get("total_size") or "").strip(),
    }


def _stream_encode(cmd, total_dur, on_progress):
    """Run an ffmpeg encode, parsing -progress output and calling on_progress.

    Returns (returncode, stderr_text). stderr is drained on a thread so a large
    error message can't deadlock against the stdout progress pipe.
    """
    proc = subprocess.Popen(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
    )
    err = []
    et = threading.Thread(target=lambda: err.append(proc.stderr.read()), daemon=True)
    et.start()
    block = {}
    try:
        for line in proc.stdout:
            line = line.strip()
            if not line or "=" not in line:
                continue
            key, val = line.split("=", 1)
            block[key] = val
            if key == "progress":  # end of one progress block
                on_progress(_progress_stats(block, total_dur))
                block = {}
    finally:
        proc.wait()
        et.join(timeout=1)
    return proc.returncode, "".join(err)


def encode_one(src, dst, opts, emit=None):
    """
    Encode `src` to `dst` via a tmp file, run safety checks, and atomically move
    into place on success. Returns (ok: bool, message: str).

    Originals are never touched. On any failure the tmp file is LEFT on disk.

    `emit`, if given, is a callable receiving progress event dicts (start /
    progress / check). When None the encode runs without progress streaming.
    """
    src = Path(src)
    dst = Path(dst)
    name = src.stem
    tmp_dst = dst.parent / f"tmp_{name}_{SUFFIX_TAG}_{DATE_SUFFIX}.mp4"

    # Tmp files are never reused: clear any leftover from a prior attempt first.
    if tmp_dst.exists():
        tmp_dst.unlink()

    try:
        src_size = src.stat().st_size
    except OSError as e:
        return False, f"cannot stat source: {e}"

    total_dur = probe_duration(src) or 0
    if emit:
        in_bitrate = _human_bitrate(src_size * 8 / total_dur) if total_dur else "-"
        emit({"type": "start", "file": src.name, "dur": total_dur,
              "in_bitrate": in_bitrate})

    attempt_qualities = (QUALITY, *QUALITY_RETRY_STEPS) if opts.engine == "software" \
        else (QUALITY,)
    # Hardware encoder retries are pointless (it does not honor CRF the same
    # way); software retries at lower quality only if the result is too large.
    last_size = None
    for q in attempt_qualities:
        cmd = _build_ffmpeg_cmd(src, tmp_dst, q, opts.engine, opts.maxrate,
                                progress=bool(emit))
        if emit:
            def _cb(stats, _f=src.name):
                emit({"type": "progress", "file": _f, **stats})
            rc, errtext = _stream_encode(cmd, total_dur, _cb)
        else:
            res = _run(cmd)
            rc, errtext = res.returncode, res.stderr
        if rc != 0:
            return False, (
                f"ffmpeg failed (q={q}); tmp left at {tmp_dst}\n{errtext.strip()}"
            )
        last_size = tmp_dst.stat().st_size
        if last_size <= src_size:
            break
        # else retry at lower quality (software only); loop continues.

    # Safety checks against the tmp output.
    if emit:
        emit({"type": "check", "file": src.name})
    reasons = run_checks(src, tmp_dst, opts)
    if reasons:
        detail = "; ".join(reasons)
        return False, f"safety check FAILED; tmp left at {tmp_dst}\n    {detail}"

    os.replace(tmp_dst, dst)
    pct = 100 * last_size // src_size if src_size else 0
    return True, (
        f"{src.name}: {src_size // 1024 // 1024}MB -> "
        f"{last_size // 1024 // 1024}MB ({pct}% of original)"
    )


# --------------------------------------------------------------------------
# File mode
# --------------------------------------------------------------------------
def file_mode_dst(src):
    src = Path(src)
    return src.parent / f"{src.stem}_{SUFFIX_TAG}_{DATE_SUFFIX}.mp4"


def already_compressed_file_mode(src):
    src = Path(src)
    return any(src.parent.glob(f"{src.stem}_{SUFFIX_TAG}_*.mp4"))


def run_file_mode(files, opts):
    jobs = []
    for src in files:
        if already_compressed_file_mode(src):
            print(f"SKIP (already compressed): {src}")
            continue
        jobs.append((str(src), str(file_mode_dst(src))))
    return _run_jobs(jobs, opts)


# --------------------------------------------------------------------------
# Folder mode
# --------------------------------------------------------------------------
def plan_folder(root, suffix):
    """
    Compute the mirror plan for `root` -> `<root>_<suffix>` WITHOUT side effects.
    Returns (dest_root, dirs, copy_jobs, video_jobs, skip_jobs) where each *_jobs
    is a list of (src, dst) pairs. Video destinations are skip jobs when they
    already exist (idempotency); only the final path counts, not any tmp_*.
    """
    root = Path(root).resolve()
    dest_root = root.parent / f"{root.name}_{suffix}"
    dirs, copy_jobs, video_jobs, skip_jobs = [], [], [], []

    for cur_dir, dirnames, filenames in os.walk(root):
        cur = Path(cur_dir)
        # Never descend into our own output tree if it sits under root.
        if dest_root == cur or dest_root in cur.parents:
            continue
        rel = cur.relative_to(root)
        mirror_dir = dest_root / rel
        dirs.append(mirror_dir)

        for fn in filenames:
            src = cur / fn
            if is_video(fn):
                dst = mirror_dir / f"{Path(fn).stem}.mp4"
                (skip_jobs if dst.exists() else video_jobs).append((str(src), str(dst)))
            else:
                copy_jobs.append((str(src), str(mirror_dir / fn)))

    return dest_root, dirs, copy_jobs, video_jobs, skip_jobs


def run_folder_mode(root, opts):
    dest_root, dirs, copy_jobs, video_jobs, skip_jobs = plan_folder(root, opts.suffix)

    if opts.dry_run:
        print(f"[dry-run] mirror destination: {dest_root}")
        print(f"[dry-run] directories to create: {len(dirs)}")
        print(f"[dry-run] non-video files to copy: {len(copy_jobs)}")
        print(f"[dry-run] videos already done (skip): {len(skip_jobs)}")
        print(f"[dry-run] videos to encode: {len(video_jobs)}")
        for s, d in video_jobs:
            print(f"    ENCODE {s} -> {d}")
        return 0

    # Side effects happen only on a real run: create dirs, copy non-video files.
    for d in dirs:
        d.mkdir(parents=True, exist_ok=True)
    for s, d in copy_jobs:
        shutil.copy2(s, d)

    print(f"Mirror destination: {dest_root}")
    print(f"Copied {len(copy_jobs)} non-video file(s).")
    for s, d in skip_jobs:
        print(f"SKIP (already exists): {d}")
    return _run_jobs(video_jobs, opts)


# --------------------------------------------------------------------------
# Progress reporting
# --------------------------------------------------------------------------
class _QueueEmitter:
    """Picklable callable that forwards progress events into a queue (workers)."""

    def __init__(self, queue):
        self.queue = queue

    def __call__(self, event):
        try:
            self.queue.put(event)
        except Exception:
            pass


def _fmt_dur(seconds):
    if not seconds:
        return "?"
    return f"{int(seconds) // 60}:{int(seconds) % 60:02d}" if seconds >= 60 \
        else f"{seconds:.0f}s"


def _human_bitrate(bits_per_sec):
    """Format a bitrate (bits/s) like '5.1Mbit/s' / '850kbit/s', or '-'."""
    if not bits_per_sec or bits_per_sec <= 0:
        return "-"
    if bits_per_sec >= 1_000_000:
        return f"{bits_per_sec / 1_000_000:.1f}Mbit/s"
    return f"{bits_per_sec / 1_000:.0f}kbit/s"


class ProgressReporter:
    """Renders encode progress. Live multi-line block on a TTY; otherwise a
    plain completion line per file (CI/log friendly). Thread-safe so a queue
    drainer thread and the main thread can both update it."""

    def __init__(self, total, live):
        self.total = total
        self.live = live
        self.lock = threading.Lock()
        self.active = {}        # name -> latest stats
        self.completed = 0
        self.failures = 0
        self._lines = 0         # height of the live block currently drawn

    # -- events from encode_one (start/progress/check) --
    def handle(self, ev):
        with self.lock:
            name, t = ev["file"], ev["type"]
            if t == "start":
                self.active[name] = {"dur": ev.get("dur"),
                                     "in_bitrate": ev.get("in_bitrate", "-"),
                                     "pct": None, "bitrate": "", "speed": "",
                                     "state": "encoding"}
            elif t == "progress" and name in self.active:
                self.active[name].update(pct=ev.get("pct"), bitrate=ev.get("bitrate"),
                                         speed=ev.get("speed"), size=ev.get("size"))
            elif t == "check" and name in self.active:
                self.active[name]["state"] = "verifying"
            if self.live:
                self._render()

    # -- final result for a file (from the main thread) --
    def end(self, name, ok, msg):
        with self.lock:
            self.active.pop(name, None)
            self.completed += 1
            if not ok:
                self.failures += 1
            if self.live:
                self._clear()
            tag = "OK" if ok else "FAIL"
            stream = sys.stdout if (ok or self.live) else sys.stderr
            print(f"[{self.completed}/{self.total}] {tag}: {msg}", file=stream)
            if self.live:
                self._render()

    def finish(self):
        with self.lock:
            if self.live:
                self._clear()
            print(f"\nDone. {self.total - self.failures}/{self.total} succeeded. "
                  f"Originals were not touched.")

    # -- live rendering (caller holds the lock) --
    def _clear(self):
        if self._lines:
            sys.stdout.write(f"\033[{self._lines}A\033[J")
            self._lines = 0

    def _render(self):
        self._clear()
        running = len(self.active)
        queued = max(0, self.total - self.completed - running)
        lines = [f"Encoding: {self.completed}/{self.total} done · "
                 f"{running} running · {queued} queued"]
        for name, st in self.active.items():
            pct = st.get("pct")
            pctstr = f"{pct:4.0f}%" if pct is not None else "  --%"
            state = st.get("state", "encoding")
            bitrate = st.get("bitrate") or "-"
            speed = st.get("speed") or "-"
            in_br = st.get("in_bitrate", "-")
            lines.append(
                f"  {name[:26]:<26} {state:<9} {pctstr}  "
                f"in {_fmt_dur(st.get('dur')):>5} @ {in_br:>9}  "
                f"out {bitrate:>12}  {speed:>6}"
            )
        sys.stdout.write("\n".join(lines) + "\n")
        sys.stdout.flush()
        self._lines = len(lines)


def _settings_summary(opts):
    if opts.engine == "hardware":
        codec = f"hevc_videotoolbox q:v {QUALITY}"
    else:
        codec = f"libx265 CRF {QUALITY} preset fast"
    return (f"Settings: engine={opts.engine} ({codec}), "
            f"scale<={MAX_WIDTH}x{MAX_HEIGHT}@{MAX_FPS}fps, "
            f"maxrate={opts.maxrate or 'none'}, jobs={opts.jobs}")


# --------------------------------------------------------------------------
# Parallel job runner (shared by file & folder modes)
# --------------------------------------------------------------------------
def _run_jobs(jobs, opts):
    if not jobs:
        print("Nothing to encode.")
        return 0

    total = len(jobs)
    live = sys.stdout.isatty() and not getattr(opts, "no_progress", False)
    print(_settings_summary(opts))
    reporter = ProgressReporter(total, live)

    if opts.jobs <= 1 or total == 1:
        emit = reporter.handle if live else None
        for src, dst in jobs:
            ok, msg = encode_one(src, dst, opts, emit=emit)
            reporter.end(Path(src).name, ok, msg)
    else:
        manager = drainer = queue = None
        emitter = None
        if live:
            manager = multiprocessing.Manager()
            queue = manager.Queue()
            emitter = _QueueEmitter(queue)
            drainer = threading.Thread(
                target=_drain_progress, args=(queue, reporter), daemon=True)
            drainer.start()
        try:
            with concurrent.futures.ProcessPoolExecutor(max_workers=opts.jobs) as ex:
                futures = {
                    ex.submit(encode_one, src, dst, opts, emitter): src
                    for src, dst in jobs
                }
                for fut in concurrent.futures.as_completed(futures):
                    ok, msg = fut.result()
                    reporter.end(Path(futures[fut]).name, ok, msg)
        finally:
            if live:
                queue.put(None)
                drainer.join(timeout=2)
                manager.shutdown()

    reporter.finish()
    return 1 if reporter.failures else 0


def _drain_progress(queue, reporter):
    while True:
        ev = queue.get()
        if ev is None:
            break
        reporter.handle(ev)


# --------------------------------------------------------------------------
# Argument parsing & mode inference
# --------------------------------------------------------------------------
def default_jobs():
    # Both engines benefit from per-file parallelism and are ultimately CPU-bound
    # (software by the libx265 encode; hardware by the safety checks, since the
    # videotoolbox encode itself is nearly free). Benchmarked ~2x (sw) / ~2.6x
    # (hw) at full core count on an 8-core M-series, so default to core count.
    return min(os.cpu_count() or 1, 8)


def build_parser():
    p = argparse.ArgumentParser(
        # prog defaults to the invoked name: "video-compressor" when installed,
        # "compress.py" when run directly.
        description="Reencode videos to HEVC/AAC mp4 with safety checks. "
                    "Mode is inferred from the paths you pass.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Paths:\n"
            "  (none)            folder mode over the current directory\n"
            "  one directory     folder mode over that directory\n"
            "  one media file    file mode\n"
            "  many media files  file mode (all must be media files)\n"
        ),
    )
    p.add_argument("paths", nargs="*", help="file(s) or a directory")
    p.add_argument("--engine", choices=("software", "hardware"),
                   default="software",
                   help="software=libx265 (default), hardware=hevc_videotoolbox")
    p.add_argument("--suffix", default="reencoded",
                   help="folder mode: destination dir = <root>_<suffix>")
    p.add_argument("--maxrate", default=DEFAULT_MAXRATE,
                   help="hard peak bitrate ceiling, e.g. 1000k (default: none, "
                        "CRF-driven; bufsize is set to 2x automatically)")
    p.add_argument("-j", "--jobs", type=int, default=None,
                   help="parallel encodes in folder mode (default: CPU count, max 8)")
    p.add_argument("--duration-tolerance", type=float,
                   default=DEFAULT_DURATION_TOLERANCE)
    p.add_argument("--ssim-threshold", type=float, default=DEFAULT_SSIM_THRESHOLD)
    p.add_argument("--psnr-threshold", type=float, default=DEFAULT_PSNR_THRESHOLD)
    p.add_argument("--audio-diff-threshold", type=float,
                   default=DEFAULT_AUDIO_DIFF_THRESHOLD)
    p.add_argument("--dry-run", action="store_true",
                   help="folder mode: show the plan, encode nothing")
    p.add_argument("--no-progress", action="store_true",
                   help="disable the live progress display (auto-off when not a TTY)")
    p.add_argument("-v", "--version", action="version", version=f"%(prog)s {__version__}")
    return p


def infer_mode(paths):
    """
    Return ("folder", Path) or ("file", [Path,...]). Raises ValueError with a
    user-facing message if the args are invalid (validated up front).
    """
    if not paths:
        return "folder", Path.cwd()

    resolved = [Path(p) for p in paths]

    if len(resolved) == 1 and resolved[0].is_dir():
        return "folder", resolved[0]

    # One or more files -> file mode. Validate every one before doing anything.
    bad = []
    for p in resolved:
        if p.is_dir():
            bad.append(f"{p} (is a directory; cannot mix with files)")
        elif not p.exists():
            bad.append(f"{p} (does not exist)")
        elif not is_video(p):
            bad.append(f"{p} (not a recognized media file: "
                       f"{', '.join(SRC_EXTENSIONS)})")
    if bad:
        raise ValueError("invalid arguments:\n  " + "\n  ".join(bad))
    return "file", resolved


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)

    # Hidden subcommand for smoke-testing individual checks directly.
    if argv and argv[0] == "_check":
        return _check_cli(argv[1:])

    opts = build_parser().parse_args(argv)
    if opts.jobs is None:
        opts.jobs = default_jobs()

    if shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None:
        print("Error: ffmpeg and ffprobe must be installed and on PATH.",
              file=sys.stderr)
        return 2
    if opts.engine == "hardware" and not _have_encoder("hevc_videotoolbox"):
        print("Error: --engine hardware requested but hevc_videotoolbox is not "
              "available in this ffmpeg build.", file=sys.stderr)
        return 2

    try:
        mode, target = infer_mode(opts.paths)
    except ValueError as e:
        print(f"Error: {e}", file=sys.stderr)
        return 2

    if mode == "folder":
        return run_folder_mode(target, opts)
    return run_file_mode(target, opts)


def _check_cli(argv):
    """`compress.py _check --src S --out O [thresholds]` -> prints PASS/FAIL."""
    p = argparse.ArgumentParser(prog="compress.py _check")
    p.add_argument("--src", required=True)
    p.add_argument("--out", required=True)
    p.add_argument("--duration-tolerance", type=float,
                   default=DEFAULT_DURATION_TOLERANCE)
    p.add_argument("--ssim-threshold", type=float, default=DEFAULT_SSIM_THRESHOLD)
    p.add_argument("--psnr-threshold", type=float, default=DEFAULT_PSNR_THRESHOLD)
    p.add_argument("--audio-diff-threshold", type=float,
                   default=DEFAULT_AUDIO_DIFF_THRESHOLD)
    opts = p.parse_args(argv)
    reasons = run_checks(opts.src, opts.out, opts)
    if reasons:
        print("FAIL:", file=sys.stderr)
        for r in reasons:
            print(f"  - {r}", file=sys.stderr)
        return 1
    print("PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
