# video-compressor

A single Python script (`compress.py`) that reencodes video files to x265/HEVC to cut file size, with safety checks and rollback so **originals are never touched**.

Requires `ffmpeg` and `ffprobe` on your PATH (e.g. `brew install ffmpeg` / `apt install ffmpeg`). Pure standard library otherwise — no Python dependencies.

## Install

Install from git on any machine (gives you a `video-compressor` command). Replace `OWNER` with the GitHub account/repo:

```bash
# with pipx (recommended — isolated)
pipx install git+https://github.com/OWNER/video-compressor.git

# or with pip
pip install git+https://github.com/OWNER/video-compressor.git
```

From a local clone:

```bash
pip install .            # or: pipx install .
```

Then run `video-compressor ...` anywhere. You can also skip installing and just run the script directly: `python3 compress.py ...` (it has no dependencies). The two forms are interchangeable in every example below.

## Usage

The mode is inferred from the arguments you pass — no `--scope` flag:

```bash
# folder mode over the current directory -> mirrors into <cwd>_reencoded
python3 compress.py

# folder mode over a specific tree -> mirrors into <root>_reencoded
python3 compress.py /path/to/videos

# file mode: one media file -> writes <name>_compressed_<date>.mp4 next to it
python3 compress.py clip.mov

# file mode: several files (all must be media files; validated up front)
python3 compress.py a.mp4 b.mov c.webm
```

Useful flags:

```bash
--engine software|hardware   # libx265 (default) vs hevc_videotoolbox (Apple Silicon)
--suffix NAME                # folder-mode destination suffix (default: reencoded)
-j N                         # parallel encodes in folder mode
--maxrate 1000k              # optional hard peak-bitrate ceiling (default: none, CRF-driven)
--dry-run                    # folder mode: show the plan, write nothing
--no-progress                # disable the live progress display
--ssim-threshold / --psnr-threshold / --duration-tolerance / --audio-diff-threshold
```

## Progress output

When run in a terminal, a live display shows each encoding file with its percent
complete, input duration and average input bitrate, live output bitrate and
speed, plus a `done / running / queued` counter (and a `verifying` state while
safety checks run) — e.g. `in 5s @ 5.1Mbit/s  out 980kbits/s`. In folder mode
every concurrently-encoding file gets its own line. The display auto-disables
when stdout isn't a TTY (pipes, CI, logs) — there you get one completion line per
file instead — or you can force that with `--no-progress`.

Quality is controlled by CRF (constant quality); there is **no bitrate cap by
default**, so the encoder spends what each clip needs and high-detail/motion
footage isn't degraded. Pass `--maxrate` only when you need a guaranteed peak
bitrate (e.g. slides/screen recordings, where it shrinks output further).

## Modes
- **File mode** — output lands next to the original as `<name>_compressed_<date>.mp4`.
- **Folder mode** — mirrors the whole tree into `<root>_<suffix>`: every video is reencoded (normalized to `.mp4`), every non-video file is copied verbatim, directory structure is reproduced exactly. The original tree is never modified.

## Engines
- **software** (default) — `libx265`, best compression efficiency.
- **hardware** — `hevc_videotoolbox` on Apple Silicon (M1+), faster, lower compression. Fails fast if the encoder isn't available.

## Safety checks (before any output is accepted)
1. Output duration is set and matches the source (within tolerance).
2. Audio: stream present if the source had one, channels/sample-rate/duration match, and the track isn't silent/corrupted (RMS comparison).
3. Frame SSIM/PSNR at 0%, 10%, 50%, 90% of the timeline, all above threshold.

## Guarantees
- Originals are never modified or deleted.
- Output is written to a `tmp_*` file first; only moved into place after encoding **and** safety checks pass.
- A failed encode or check **leaves its tmp file on disk** (for inspection) and flags the error — the original and final destination are untouched.
- Tmp files are never reused: any leftover from a prior attempt is deleted before a new encode starts.
- Re-running is safe: already-reencoded outputs are detected and skipped.

See [REQUIREMENTS.md](REQUIREMENTS.md) for the full spec.
