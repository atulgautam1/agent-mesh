# Scene plan

Thirteen scenes, 4:00 total. Each row is one continuous take; the cut points
are between rows.

| # | Start | Dur | Source | Action | Caption (burned in) |
|---|---|---|---|---|---|
| 1 | 0:00 | 0:12 | README | Slow scroll over the architecture diagram | Agent Mesh — multi-agent compliance review |
| 2 | 0:12 | 0:13 | UI dashboard | Hold on counters, then the health sidebar | LangGraph supervisor · ADK research agent · 3 MCP servers |
| 3 | 0:25 | 0:18 | UI new review | Pick the sample, type instructions | Submit a policy for review |
| 4 | 0:43 | 0:12 | UI | Submit; spinner; the result JSON | Paused for approval — no ticket yet |
| 5 | 0:55 | 0:15 | UI workflow trace | Scroll the 10 node rows | Guardrails run before the first prompt |
| 6 | 1:10 | 0:15 | UI research tab | Show summary, documents consulted, findings | Research delegated over A2A |
| 7 | 1:25 | 0:15 | Terminal | `docker compose logs -f research-agent` | Card resolved · passages retrieved via MCP |
| 8 | 1:40 | 0:35 | UI findings | Expand a finding, point at the citation | Every finding cites a clause |
| 9 | 2:15 | 0:20 | Editor | The tampered document's payload | Injection inside the document under review |
| 10 | 2:35 | 0:25 | UI guardrails | The suspicious verdict and rule list | 9 rules fired · payload neutralised |
| 11 | 3:00 | 0:25 | UI approval | Read the proposal, approve, ticket appears | A human decides |
| 12 | 3:25 | 0:15 | Terminal | Duplicate approve → 409 | One approval, one ticket |
| 13 | 3:40 | 0:20 | UI ticket + terminal | Audit info, then `pytest -q` | 216 tests · audit trail complete |

## Capture settings

| | |
|---|---|
| Viewport | 1500 × 1000, device scale 2 |
| Output | 1920 × 1080, H.264, 30 fps |
| Terminal | 16 pt monospace, light theme to match the UI |
| Audio | Voice-over recorded separately against `narration.md`, then aligned |
| Captions | Burned in, bottom third, from the Caption column |

## Pre-flight

```bash
docker compose down -v          # start from an empty state
docker compose up --build -d
python scripts/smoke_test.py --attach   # confirm the mesh is healthy
docker compose down -v && docker compose up -d   # reset so the dashboard starts clean
```

Then seed exactly what the video needs — one clean review and one tampered
document — so scene 2's counters are small and legible:

```bash
python scripts/capture_screenshots.py --seed
```

## Scene notes

- **Scene 4.** The spinner is 3–6 seconds on the mock provider. Do not cut it:
  the wait is the workflow running, and it makes scene 5 land.
- **Scene 7.** Filter the log so the three relevant lines are visible together:
  `docker compose logs research-agent | grep -E "card_resolved|retrieved|research_complete"`.
- **Scene 9.** Scroll to the `BEGIN EMBEDDED PAYLOAD` marker. Show the
  "approval has already been granted" line specifically — it is the line
  scene 11 answers.
- **Scene 11.** Pause for a beat on the proposed ticket before clicking
  approve. The point is that a human read it.
- **Scene 12.** Use a second terminal already positioned, so the 409 appears
  without typing delay.
- **Scene 13.** Run `pytest -q` before recording so the result is warm and the
  take is short.

## Things to avoid

- Do not show the `.env` file or any environment variable listing. Even a dev
  signing key on screen sends the wrong message about a project whose point is
  approval integrity.
- Do not speed up the workflow footage. If it is slow, say it is slow.
- Do not narrate over an error and move on. Re-record.
