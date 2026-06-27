# Test fixtures

Short (4–5s) clips used by `tests/test_compress.py`, covering a codec/container
mix so the tool is exercised across decoders and audio codecs:

| File | Video | Audio | Container |
|------|-------|-------|-----------|
| `bbb_mov_h264.mov` | h264 | aac | mov |
| `bbb_webm_vp9.webm` | vp9 | opus | webm |
| `bbb_mp4_hevc.mp4` | hevc | aac | mp4 |
| `bbb_mkv_h264.mkv` | h264 | opus | mkv |
| `bbb_small_hevc.mp4` | hevc | aac | mp4 (smallest; used by the test suite) |

Each fixture has a **distinct filename stem** on purpose: the tool derives output
and temp names from the stem (`<stem>_compressed_<date>.mp4`), so two sources that
differ only by extension would collide. Keep stems unique when adding fixtures.

## License / source

These are short transcoded excerpts of **Big Buck Bunny**
(© [Blender Foundation](https://www.bigbuckbunny.org/),
[peach.blender.org](https://peach.blender.org/)), licensed
**[Creative Commons Attribution 3.0](https://creativecommons.org/licenses/by/3.0/)**.
Freely redistributable with attribution. They are downscaled, re-encoded test
excerpts, not the original work.

## Regenerating / adding fixtures

Pull a short segment from the source and transcode (no full download needed —
ffmpeg range-requests around the seek point):

```bash
URL="https://download.blender.org/peach/bigbuckbunny_movies/BigBuckBunny_640x360.m4v"
# clean intermediate (even dimensions, with audio)
ffmpeg -ss 120 -t 6 -i "$URL" -vf scale=640:360 -c:v libx264 -crf 18 -c:a aac /tmp/bbb_src.mp4
# then derive variety, e.g.:
ffmpeg -i /tmp/bbb_src.mp4 -t 5 -c:v libx265 -crf 22 -tag:v hvc1 -c:a aac bbb_mp4_hevc.mp4
```

For ad-hoc check-scenario testing you don't need these; synthetic clips work:

```bash
ffmpeg -f lavfi -i testsrc=size=640x480:rate=30:duration=5 \
       -f lavfi -i sine=frequency=440:duration=5 -shortest /tmp/sample_with_audio.mp4
```
