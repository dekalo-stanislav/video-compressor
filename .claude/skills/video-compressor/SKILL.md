---
name: video-compressor
description: Reduce/compress video file sizes by reencoding to HEVC/H.265 (x265 or Apple Silicon hardware), for a single file or a whole folder tree, with safety checks that guarantee originals are never modified. Use when the user wants to shrink videos, reencode/transcode footage, batch-compress a directory of videos, mirror a folder with compressed copies, preview what a compression run would do, tune quality vs size, or inspect why a compressed output was rejected.
---

# video-compressor

A standalone tool (`compress.py`) that reencodes videos to HEVC/AAC mp4 to cut
size, with post-encode safety checks and atomic rollback. **Originals are never
deleted or modified on any code path.**

## Invocation

Prefer the installed command if present, otherwise run the script from the repo:

```bash
video-compressor [paths...] [flags]        # if pip/pipx-installed
python3 /path/to/compress.py [paths...] [flags]   # from a clone (no deps)
```

Requires `ffmpeg` and `ffprobe` on PATH. Check with `command -v ffmpeg ffprobe`;
if missing, tell the user to install (`brew install ffmpeg` / `apt install ffmpeg`).

## Mode is inferred from the positional arguments — there is no --scope flag

| You pass | Mode | Result |
|---|---|---|
| nothing | folder | mirrors the **current dir** into `<cwd>_reencoded` |
| one directory | folder | mirrors that tree into `<dir>_reencoded` |
| one media file | file | writes `<name>_compressed_<date>.mp4` next to it |
| several media files | file | each compressed next to its source; **all args are validated up front** — if any is a non-media file or a directory, it errors before encoding anything |

Folder mode reproduces the directory structure exactly: every video is
reencoded (extension normalized to `.mp4`), every **non-video file is copied
verbatim**, and the original tree is untouched. Re-running is idempotent — files
whose output already exists are skipped.

## Key flags

- `--engine software|hardware` — `software` (default) = libx265, best compression;
  `hardware` = `hevc_videotoolbox` (Apple Silicon only, faster). Errors fast if
  the hardware encoder isn't available.
- `--maxrate 1000k` — optional hard peak-bitrate ceiling. **Off by default**
  (CRF-driven). Only add it for slides/screen recordings where you want a small
  guaranteed bitrate; it degrades quality on high-motion/detailed footage.
- `-j N` — parallel encodes in folder mode (default: CPU count, max 8).
- `--dry-run` — folder mode only: print the plan (dirs, copies, encodes, skips)
  and write nothing. **Always offer a dry run before a large folder job.**
- `--no-progress` — disable the live progress display. A live per-file display
  (name, %, input duration + average input bitrate, live output bitrate, speed,
  done/running/queued counter) shows automatically on a TTY and auto-disables
  when output isn't a terminal, so you don't need this flag when capturing
  output programmatically.
- `--suffix NAME` — folder destination suffix (default `reencoded`).
- Safety thresholds: `--ssim-threshold` (default 0.90), `--psnr-threshold`
  (30), `--duration-tolerance` (0.5s), `--audio-diff-threshold` (0.15).

## Safety checks and how to handle failures

Before any output is accepted, the tool verifies: output duration matches the
source; audio is present/non-silent with matching channels & sample rate (if the
source had audio); and frame SSIM/PSNR at 0/10/50/90% of the timeline clear the
thresholds. If checks fail:

- The encode goes to a `tmp_*` file; **on failure that tmp file is left on disk**
  (not deleted) and the error names the path and every failing reason. Nothing is
  written to the final destination; the original is untouched.
- Exit code is non-zero and stderr lists the reasons.

When a run reports failures, do this:
1. Read the reported reasons (per file). Common cases:
   - **SSIM/PSNR below threshold** → the encode lost too much quality. If the
     user had passed `--maxrate`, the cap is the likely cause — retry without it.
     For genuinely hard content the user can accept lower quality via a smaller
     `--ssim-threshold`, but explain the tradeoff first.
   - **audio silent / missing / channel mismatch** → investigate the source's
     audio; don't blindly relax `--audio-diff-threshold`.
   - **duration mismatch** → usually a truncated/corrupt encode; inspect the tmp.
2. The leftover `tmp_*` file is there for inspection — you can `ffprobe` it or
   play a frame. It is removed automatically at the start of the next attempt
   (tmp files are never reused).
3. Re-run after adjusting flags. Never delete or overwrite the user's originals.

## Common workflows

- **Compress one video:** `video-compressor input.mov`
- **Compress a folder (preview first):**
  `video-compressor /path/to/videos --dry-run` then re-run without `--dry-run`.
- **Faster on Apple Silicon:** add `--engine hardware`.
- **Diagnose a rejected file:** read the failing reasons, inspect the named
  `tmp_*` file, adjust `--maxrate`/thresholds, re-run.

## Guardrails (do not violate)

- Never delete or move the user's source files; the tool guarantees this and you
  must not work around it.
- Don't lower a safety threshold to force a pass without explaining the quality
  cost and getting the user's intent.
- For large/long folder jobs, confirm scope and offer `--dry-run` first.
- After a run, report concrete results: which files succeeded, size reduction,
  and any failures with their tmp paths and reasons.

## Tests

The repo ships a stdlib test suite: `python3 -m unittest discover -s tests`
(needs ffmpeg). Run it after changing `compress.py`.
