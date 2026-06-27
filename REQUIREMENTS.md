# Requirements

## Goal
Reencode video files to significantly reduce size while preserving perceptible quality, with strong safety guarantees around originals.

## Modes

### Scope (Dimension 1)
- **File mode**: reencode a single file, output lives near the original (same folder).
- **Folder mode**: recursively walk a folder tree.
  - Recreate the exact same folder structure at a new destination.
  - Destination folder name = `<original>_<suffix>` (e.g. `_reencoded`).
  - All non-video files: copied as-is to the new structure.
  - All video files: reencoded into the new structure (same relative path, same base name, normalized extension).
  - Original tree is never modified.

### Speed/Engine (Dimension 2)
- **Software (preferred)**: x265 (`libx265`), best compression efficiency.
- **Hardware**: platform encoder (e.g. `hevc_videotoolbox` on macOS, could extend to `hevc_nvenc`/`hevc_qsv` later), faster but lower compression efficiency.
- Selectable via flag; software is the default.

## Safety Checks (post-encode, pre-publish)
Run against every reencoded file before it's accepted:
1. Output duration is set (non-zero/non-null) and matches source duration within a small tolerance (e.g. ±0.5s).
2. Output has at least one audio stream if the source did, and the audio is not just nominally present:
   - audio stream duration matches source duration within tolerance,
   - channel count and sample rate match (or are an intentional, configured downmix/resample),
   - decode both audio tracks to PCM and compare (e.g. mean/peak amplitude, or correlation/cross-correlation) to catch a present-but-silent or corrupted track — presence of a stream alone is not sufficient.
3. Extract frames at relative positions in the video timeline — **0% (start), 10%, 50%, 90%** — from both source and output; compute perceptual diff (e.g. via `ffmpeg`'s `ssim`/`psnr` filter or pixel diff) between corresponding pairs.
4. All diffs must be below a configured threshold; otherwise the encode is rejected.

If any check fails: the tmp output is **left on disk as-is** (not deleted) and the failure is reported to the user (file path + reason) for inspection; the original and the final destination path are untouched.

## Rollback / Atomicity
1. Before encoding, if a tmp file already exists at the target tmp path (e.g. from a previous interrupted run), it is **always deleted first** — tmp files are never reused/resumed, only freshly created.
2. Encode into a tmp file (in the destination directory, distinguishable name, e.g. `tmp_<name>`).
3. Run safety checks against the tmp file.
4. On success: move (rename) tmp file to the final destination path.
5. On failure (encode error or check failure): the tmp file is **left in place** (not deleted) so it can be inspected, and the failure is flagged to the user; nothing is written to the final destination path; original is untouched.
6. On interrupt (e.g. Ctrl-C) mid-encode: whatever partial tmp file exists is left on disk; it will be deleted automatically at the start of the next run for that same target (per point 1), not resumed.

## Hard Constraints
- Original source files/folders are **never deleted or modified**, under any code path, including failure paths.
- Tmp files are **never reused** — any pre-existing tmp file for a given target is deleted before a new encode attempt starts, even if a prior failed encode left one behind.
- Re-running must be safe (idempotent): already-reencoded outputs are detected and skipped.

## Performance
- Multiple files are encoded in parallel (process pool) in folder mode, bounded by CPU core count. Benchmarked on an 8-core Apple Silicon machine (8 clips): **software ~2.1× at -j 8**, **hardware ~2.6× at -j 4** (plateauing by 4–8). Both engines default to core count (max 8): software work is encode-bound, and hardware work is dominated by the CPU-bound safety checks (the videotoolbox encode itself is nearly free), so both scale with cores rather than serializing on the encoder.

## Testing
The repo must contain:
- A small set of sample/test video clips (short, synthetic or low-res, checked into the repo or fetchable/generatable by a script) covering: a file with audio, a file without audio, a portrait video, a video with non-standard fps.
- Example invocations covering: single file (software), single file (hardware), folder mode (software), folder mode (hardware), a deliberately-corrupt/failing case verifying rollback leaves no partial output and originals intact.

## Answered Questions
- **Does multithreading help multi-file jobs?** Yes, for both engines. Benchmarked ~2.1× (software, -j 8) and ~2.6× (hardware, -j 4) on an 8-core Apple Silicon machine. Default `-j` is core count (max 8) for both — see Performance above.
