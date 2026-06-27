# CLAUDE.md

Guidance for working in this repo.

## What this is
A single Python program, `compress.py` (stdlib only + `ffmpeg`/`ffprobe` subprocess calls), that reencodes video files to HEVC/AAC mp4 to reduce size, with strict safety constraints. See [REQUIREMENTS.md](REQUIREMENTS.md) for the full spec. The earlier bash scripts (`compress_videos.sh`, `compress_recursive.sh`) were replaced by this and removed.

## Hard rules
- Original source files must never be deleted or modified, on any code path (including errors/interrupts).
- All encodes go to a `tmp_*` file first; only `os.replace(tmp, dst)` after the file passes safety checks.
- On failure (encode error or failed safety check), the tmp file is **left on disk**, not deleted — the error is flagged to the user. The only place a tmp file is removed before success is the start of a *fresh* attempt (`tmp.unlink()` at the top of `encode_one`), so tmp files are never reused/resumed.
- Re-running must be idempotent — file mode skips when `<name>_compressed_*.mp4` exists; folder mode skips when the mirrored destination already exists.

## Architecture (compress.py)
- **Config block** at the top is the single source of truth (codec, `SRC_EXTENSIONS`, scale/bitrate/fps caps, check thresholds). `SCALE_FILTER` is downscale-only (`min(iw,W)`/`min(ih,H)`) so small sources are never upscaled.
- `infer_mode(paths)` decides file vs folder mode from positional args and validates them up front (multi-file: every arg must be an existing media file, else exit before encoding).
- `encode_one(src, dst, opts)` owns the tmp lifecycle and is the unit dispatched to `ProcessPoolExecutor` for parallel folder encodes.
- `run_checks` = `check_duration` + `check_audio` + `check_frames`; returns a list of failure reasons (empty = pass). All checks run so the user sees every problem at once.
- `plan_folder` is **side-effect-free** (computes dirs/copy/video/skip jobs); `run_folder_mode` performs mkdir + `shutil.copy2` only on a real (non-`--dry-run`) run.
- Hidden `_check` subcommand (`python3 compress.py _check --src ... --out ...`) runs the safety checks standalone — used for smoke tests.

## ffmpeg gotchas (learned the hard way)
- The `ssim`/`psnr`/`astats` filters print their summaries at **info** loglevel. Do NOT pass `-v error` for those calls or you get empty output — use `-hide_banner -v info` and regex stderr.
- SSIM/PSNR require **equal dimensions**. Output may be legitimately downscaled, so `check_frames` probes the output's dimensions and extracts the source frame pre-scaled to match (`scale2ref` is deprecated/buggy in ffmpeg 7.1 — don't use it).
- Frames are compared by **timestamp** (`-ss frac*duration`), not frame index, so the fps cap doesn't desync the comparison. Because fps resampling (e.g. 60→30) leaves the nearest source/output frames a few ms apart — which tanks SSIM on high motion by itself — `check_frames` searches `±FRAME_MATCH_WINDOW` output-frame intervals in the source per sample point and scores against the best-matching frame (temporal alignment, not exact timestamp).

## Conventions
- Python 3 (dev machine runs 3.14; note `audioop` is gone in 3.13+, which is why audio loudness uses ffmpeg `astats`, not `audioop`/`numpy`).
- Keep it stdlib-only; shell out to ffmpeg/ffprobe rather than adding media libraries.
- Hardware engine targets macOS Apple Silicon (`hevc_videotoolbox`) only for now; no nvenc/qsv.

## Testing
`python3 -m unittest discover -s tests` (from repo root) runs `tests/test_compress.py` — a stdlib `unittest` suite (no pip). It imports `compress.py` directly and covers mode inference/validation (no ffmpeg) plus integration tests that encode and run the safety checks. Check-scenario clips are generated on the fly with `ffmpeg -f lavfi`; a couple of tests use the small fixture `tests/fixtures/bbb_small_hevc.mp4`. Integration tests skip cleanly if ffmpeg or the fixture is absent.

`tests/fixtures/` holds short Big Buck Bunny excerpts (CC BY 3.0, Blender Foundation; see `tests/fixtures/README.md`) covering h264/vp9/hevc and mov/webm/mp4/mkv — open-licensed so they're safe to publish. Each has a distinct filename **stem** (the tool derives output/temp names from the stem, so same-stem-different-extension sources collide). Note synthetic patterns (`testsrc`, `smptebars`) score low on SSIM by nature — when smoke-testing the *success* path with synthetic clips, relax `--ssim-threshold` or use a fixture.
