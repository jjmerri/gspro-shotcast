# Canned line packs

Tools for writing, voicing and packaging pre-written commentary ("canned" lines) so a user can turn canned
on per line type instead of generating every line live. A pack is one language and persona, e.g. `en-roast`.
Canned lines carry no round facts: they can use the `{name}`, `{feet}` or `{course}` placeholders in their
text form, but the voiced form is said without them.

| File | What it does |
|---|---|
| `matrix.py` | Every scenario (cell) a pack covers, e.g. `putt/long/birdie/holed`, and what each may say |
| `qa.py` | Line checks for the writer, plus transcript and audio checks for the render |
| `write_text.py` | Writes `WORK/text/<cell>.json`, checked items per cell (`matrix.target`), resumable |
| `copilot_llm.py` | Sends writer requests through the Copilot CLI (default) or Claude Code instead of an API key |
| `render.py` | Voices every line with Chatterbox and checks it with Whisper; resumable, stops on a `STOP` file |
| `build.py` | Normalises loudness, encodes Opus and zips the pack (every line type) with a manifest |
| `publish.py` | Puts built packs on the `packs` release, where the app downloads them |

## 1. Write the text (Mac)

```sh
PYTHONPATH=.:scoring/src python -m tools.packs.write_text WORK/en-roast --persona roast
```

Defaults: Copilot CLI, `claude-opus-5.5`, 50 items per cell, more for the busiest cells (`matrix.TARGETS`,
about four weeks of airs on the sim PC). A deep cell fills 60 items a call and stops when the model runs dry. Personas: `broadcast`, `roast`, `adult`. Rerun the
same command to resume; `--only putt,flight/tee` limits it to cells starting with those prefixes.

## 2. Render the audio (sim PC, GPU)

Copy `matrix.py`, `qa.py` and `render.py` plus `WORK/en-<persona>/text/` to the PC. Add the reference clips
and a `voices.json` (see the `render.py` docstring) to the work folder, then in the Chatterbox venv:

```bat
python render.py C:\ShotcastTools\packs\en-roast --workers 2
python render.py C:\ShotcastTools\packs\en-roast status
```

Two workers fit a 16 GB card (about 20 lines a minute); a third spills out of VRAM and crawls.

Create `STOP` in the work folder to stop after the running lines (the run deletes it as it exits); rerun to
resume. `--retry-failed` gives
failed lines another set of takes. Use `--whisper-device cpu` if four workers run out of GPU memory.

## 3. Build the downloads

```bat
python build.py C:\ShotcastTools\packs\en-roast C:\ShotcastTools\packs\out --pack en-roast --version 2
```

Writes `en-roast.zip` (every line type, about 500 MB) and lists cells that ended up with fewer than 30
items. Give each build a higher `--version` than the one published: that's what makes apps download it again.

## 4. Publish (Mac)

```sh
python tools/packs/publish.py OUT/en-broadcast.zip OUT/en-roast.zip OUT/en-adult.zip            # shows the plan
python tools/packs/publish.py OUT/en-broadcast.zip OUT/en-roast.zip OUT/en-adult.zip --upload   # publishes
```

Uploads each pack as `<pack>-v<version>.zip` to the `packs` release (made, never as the latest release, if
it isn't there), then replaces its `packs.json` index, then deletes the pack's older file. The tray downloads
the chosen pack when canned lines are on and it's missing or older than the one published (on start, on
Settings saved and every six hours), resuming a stopped download and checking its SHA-256.
