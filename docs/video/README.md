# Video demonstration

Everything needed to produce the demo, plus what was and was not produced on
the build machine.

| File | Purpose |
|---|---|
| [demo-script.md](demo-script.md) | Timed script with the shot list |
| [scene-plan.md](scene-plan.md) | Thirteen scenes, capture settings, pre-flight |
| [narration.md](narration.md) | Voice-over text, ~600 words |
| `../../scripts/record_walkthrough.py` | Records the UI scenes from the live app |
| `../../scripts/capture_screenshots.py` | Captures the README screenshots |

## Status

| Asset | State |
|---|---|
| Script, scene plan, narration | Written |
| Screenshots | **Captured** from the running Docker stack — `docs/images/*.png` (7 files) |
| UI walkthrough footage | **Recorded** — WebM, 1500×1000, produced by `record_walkthrough.py` |
| Final MP4 with captions and narration | **Not rendered.** `ffmpeg` is not installed on the build machine and is not a dependency of this project. Commands below. |

Recordings are git-ignored (the WebM is ~11 MB). Regenerate with the command
in the next section rather than committing the binary.

## Reproducing it

```bash
# 1. a clean stack
docker compose down -v
docker compose up --build -d
python scripts/smoke_test.py --attach     # confirm the mesh is healthy

# 2. screenshots for the README
python scripts/capture_screenshots.py --seed

# 3. the UI walkthrough as WebM
python scripts/record_walkthrough.py
#    -> docs/video/recordings/walkthrough-<timestamp>.webm
```

Requires `pip install playwright && python -m playwright install chromium`.

The recorder drives the real application: it submits a document, waits out the
actual workflow, opens the findings, research, guardrail and audit tabs,
switches to the tampered document to show the injection events, approves the
review and opens the resulting ticket. If a step fails it says so rather than
continuing past it, so a recording that completes is a recording of the system
working.

## Rendering the final video

Install ffmpeg, then:

```bash
WEBM=docs/video/recordings/walkthrough-*.webm

# 1. WebM -> MP4
ffmpeg -i $WEBM -c:v libx264 -crf 20 -preset slow -pix_fmt yuv420p \
       -vf "scale=1920:1080:flags=lanczos" walkthrough.mp4

# 2. narration recorded separately against narration.md
ffmpeg -i walkthrough.mp4 -i narration.wav \
       -c:v copy -c:a aac -b:a 192k -shortest walkthrough-narrated.mp4

# 3. captions from the scene plan's Caption column
ffmpeg -i walkthrough-narrated.mp4 -vf "subtitles=captions.srt:force_style=\
'FontName=Inter,FontSize=22,PrimaryColour=&Hffffff,BackColour=&H80000000,\
BorderStyle=4,MarginV=60'" -c:a copy agent-mesh-demo.mp4
```

The terminal scenes (7, 12, 13) are captured separately — the walkthrough
script only drives the browser. Record those with any screen recorder at the
same resolution and cut them in at the timings in the scene plan.

## Ground rules

Stated in the script, repeated here because they are the point:

- Everything on screen is the application actually running.
- No mocked UI, no edited terminal output, no re-typed results.
- Ticket ids, review ids and timestamps are whatever the run produced.
- The provider is the deterministic mock, and the narration says so in the
  first 25 seconds.
- No accuracy claims. There is no labelled evaluation set behind this corpus,
  so no number would be honest.
