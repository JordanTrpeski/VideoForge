# Improvements backlog

For after the pipeline works end to end. Nothing here is started yet.

## Script

- [ ] Tune prompts after reviewing real output (ideas, blueprint, writer)
- [ ] Prompt 1: rule-style threats still frequent — monitor

## Voice

- [ ] Set `target_wpm`/speed so videos land at ~10 min (Michael ≈ 169 wpm at 1.0); test speed 0.9 for dread
- [ ] Sound effects layer (e.g. dryer thumps, phone ring) timed to beats

## Audio mix

- [ ] Better default ambient volume (-24 dB is nearly inaudible)
- [ ] Longer ambient tracks or blending two tracks (a 1:30 track loops 7× in a 9-min video)

## Visuals

- [ ] Auto-pick scores darkness/mood; add "dark/night/moody" to queries (~27% of picks needed swapping on job 001)
- [ ] Filter brands/logos and clear faces where possible
- [ ] Cap artifacts at max 2 per template type (job 001 had 4 paper forms)
- [ ] Optional subtitle file upload (not burned in)
- [ ] Local SDXL for 3–4 key moments per video (GTX 1070)

## Tech

- [ ] JSON schemas are near the Windows 8,191-character command-line limit — pass them another way
- [ ] Storage step: Sync button (DB + per-job recipe files to Google Drive, versioned, last-pushed warnings), cleanup of rebuildable/large files
- [ ] Content ledger: stories table (title, narrator name/job/gender, ending type, voice, ambient, artifacts, thumbnail, YouTube id) + ledger page; feed "recently used" lists into prompts
- [ ] YouTube analytics feedback loop (which titles/thumbnails/stories perform)

## Repo cleanup (before showing the repo to anyone)

- [ ] Remove/fix `reddit_stories` description templates that claim AI fiction is true ("This actually happened", "real stories")
- [ ] Delete the stray `-w` file, update CLAUDE.md / ROADMAP.md / README, fix mojibake
- [ ] README with architecture diagram, case study, demo video
