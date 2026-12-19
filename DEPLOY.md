# Deploy and operate on the sim PC

RoundLocker runs on the Windows PC that runs GSPro, installed from
[Releases](https://github.com/jjmerri/roundlocker/releases) (see the
[README](README.md#the-windows-app-easiest)). To work on the code, see
[Setup and development](docs/setup.md).

Your own machine details (host, user, SSH key, paths) belong in `DEPLOY.local.md`, which is
gitignored. Keep personal notes there, not here.

## The Windows app

The installer puts a private Python with RoundLocker in `%LOCALAPPDATA%\Programs\RoundLocker` (a PC updated from
Shotcast, the app's name before, keeps its `Programs\Shotcast` folder) and runs
`roundlocker tray`, which keeps the booth running (restarting it after a crash, up to 3 times in 10
minutes), serves the stats page on this PC and offers updates. Everything else (config.yaml, .env,
the league file, `logs\` with season.db, backups and the booth, tray and `booth-errors.log` logs)
lives in `%LOCALAPPDATA%\RoundLocker`.

**Updating.** The tray offers new releases (**Check for updates** / **Restart to update**). With
**Options → Install updates automatically** ticked in the menu (the default), a downloaded update also
installs by itself as RoundLocker starts, or once GSPro's been closed for 30 minutes, or open with
nobody hitting a shot for 30 minutes (after an on-screen countdown you can postpone), never with a
round on or the stream on air. Untick it to install only from **Restart to update**. An update
closes the booth, installs, and starts RoundLocker again, so don't update mid-round.

**Publishing the stats page** (optional): with sharing set up in **Settings**, the booth uploads
the page right after each round's sign-off
([Sharing the stats page](docs/tracking.md#sharing-the-stats-page)).

Don't run two booths: if another one is running (say, from a source checkout), the tray doesn't
start its own and says so; **Restart the booth** in its menu stops the other and starts its own.

## The rename from Shotcast

The app was called Shotcast. A PC updated from it changes like this (the self-hosted booth included):

- **Your folder.** At the tray's first start, `%LOCALAPPDATA%\Shotcast` is renamed to
  `%LOCALAPPDATA%\RoundLocker` (with the cloud pairing's `cloud` folder in it; on a Mac or Linux that
  one is under `~/Library/Application Support` or `~/.config`, and moves too), and config.yaml's and
  OBS's paths into it follow. If Windows won't rename it
  (a file in it open), the app keeps using the old folder and tries again at the next start. A
  `--home` inside the old folder isn't moved. Run from a source checkout, nothing moves till the tray runs.
- **Start with Windows.** The `Shotcast` Run value becomes `RoundLocker` (same command); the Start menu
  and desktop shortcuts are RoundLocker's. The app stays in `Programs\Shotcast` (the installer keeps
  Shotcast's AppId, so it updates in place).
- **The tray's settings** (update checks, the GSPro folder, ...) move from `HKCU\Software\Shotcast` to
  `HKCU\Software\RoundLocker` at the tray's first start: each value the new key doesn't have yet is
  copied, then the old key is deleted (till then they're read from the old one). Uninstalling deletes both.
- **OBS.** The portable OBS's profile and scene collection named `Shotcast` are renamed `RoundLocker`,
  with your changes to them kept (not while OBS is running: then at the next start), and its paths into
  the old folder follow. **Your own OBS** (`live.obs_path`) isn't touched: point its output at the new
  folder's `live` by hand, or the live stream stops.
- **Relative paths** in `config.yaml` that climb out of the folder by its old name (`../Shotcast/...`)
  aren't repointed: change them by hand.
- **The stats page's title** is RoundLocker unless `publish.site_name` is set; its icons and logo are new.
- **Environment variables** are `ROUNDLOCKER_*` (`ROUNDLOCKER_CLOUD_PREVIEW`, `ROUNDLOCKER_READY_FILE`, ...);
  the `SHOTCAST_*` names still work.
- **The command** is `roundlocker`. The `shotcast` command is gone (an update deletes it): a script or
  scheduled task that runs `shotcast` must run `roundlocker` instead.
- **Updates and releases** come from `jjmerri/roundlocker`, as `RoundLocker-Setup-<version>.exe`. Each
  release also carries the same installer as `Shotcast-Setup-<version>.exe`, which is what versions from
  before the rename update from.
- **What the app sends out:** its User-Agents (news, scores, trivia, Azure voices, the cloud) and the
  OpenRouter and ntfy titles say RoundLocker; a paired PC sends each `X-Shotcast-*` header as
  `X-RoundLocker-*` too, and a pairing made at a `*.shotcastgolf.com` address is used at its
  `*.roundlocker.com` twin.
- **Problem reports** are saved as `roundlocker-report-*.zip`, and their summary starts "RoundLocker problem
  report". The report-drop stack keeps those and older apps' "Shotcast problem report" ones, once it's
  been updated with this `tools/aws/report-drop.yaml`: **redeploy the existing stack before releasing
  an app with the new name in its reports**, or the old stack deletes every report it sends.
- **RoundLocker Cloud.** The pass stored on a paired PC is protected under RoundLocker's name now: one
  stored before the rename is still read, and stored anew the next time the PC uses the cloud, so it
  stays paired. The fingerprint a PC pairs with is worked out under the new name, so a PC paired before
  the rename shows another fingerprint when it's paired again, and the site takes it for a new PC
  rather than the one it replaces.
- **The stats page** moves what a browser kept under `shotcast.*` (what's new it's seen, the handicap
  view, alerts and their subscription) to `roundlocker.*` the first time it's opened: alerts stay on.
- **The demo's deploy role** trusts the repository by its OIDC subject, which has the repository's name
  in it: `tools/demo/demo-site.yaml`'s `GitHubRepo` is `roundlocker` now, but the deployed stack keeps
  its old value till it's updated. **Update the demo stack's `GitHubRepo` parameter** once the
  repository is renamed, or demo.yml can't deploy.

## Releases

Before tagging, add the release to [`commentator/changelog.md`](commentator/changelog.md) under
its version (`## 0.2.0`), in plain words: **Stats page** items show on the stats page and in the
app's What's new window, **Booth** items only in the app.

Releases are built by `.github/workflows/windows-app.yml` when a `v*` tag is pushed (the tag is
the version); running the workflow by hand makes a test build in the run's artifacts. The build
runs the whole test suite on the Python it packages, with the packages pip resolved that day, so a
dependency release that breaks the app fails the build instead of shipping. To build
locally on Windows with Inno Setup 6: `powershell -ExecutionPolicy Bypass -File tools\windows\build.ps1 -Version 0.2.0`.

## Problem-report drop (maintainers only)

Users don't need this, and neither does publishing a stats page: it's where the tray's **Create a
problem report** sends its zip when the user says yes, so they can pass on a short code instead of
a file. The app's default `report.upload_url` (`REPORT_DROP_URL` in `commentator/config.py`) points
at the maintainer's; a fork can deploy its own and point that at it, or leave it empty so reports
are only saved.

[`tools/aws/report-drop.yaml`](tools/aws/report-drop.yaml) is its own stack, separate from the
stats page's: a private bucket, a Lambda function URL that hands out one-time upload links, and a
DynamoDB table counting uploads. Nobody can list or download through it, so it's no use as
storage: each upload is one zip of at most 25 MB, a few per IP and 100 in all per day, anything
that isn't a RoundLocker report is deleted as it lands, and everything is deleted after 14 days. At a
handful of reports it costs nothing (free tier, or cents).

```
aws cloudformation deploy --stack-name shotcast-report-drop --template-file tools/aws/report-drop.yaml \
  --capabilities CAPABILITY_IAM
aws cloudformation describe-stacks --stack-name shotcast-report-drop --query "Stacks[0].Outputs"
```

The stack name must be lowercase (it names the bucket). The maintainer's keeps its name from before the
rename (`shotcast-report-drop`, `fetch-report`'s default `--stack`): another name is another stack,
with another bucket and `UploadUrl`. Deploy the template again over the existing stack whenever it
changes, before releasing an app that needs it (the rename's "RoundLocker problem report" does). Put the `UploadUrl` output in
`REPORT_DROP_URL` (or a user's `report.upload_url`). To read a report someone sent, with this AWS
account's credentials and `pip install -e ".[publish]"`:

```
roundlocker fetch-report ABCD-EFGH        # saves roundlocker-report-ABCD-EFGH.zip here
```

## Remote administration (optional)

If you manage the PC over SSH (Windows OpenSSH server):

- SSH sessions run Windows `cmd`, so quote-heavy `python -c` one-liners get mangled. Ship a script
  file and run it instead.
- Screen capture (`screen-check`, `calibrate`, `ocr-test`) does **not** work over a plain SSH
  session, because the capture APIs need an interactive desktop. Run it from a logged-in session,
  or from a scheduled task created with `schtasks /it`.
- The PC may be asleep and SSH may time out. Retry or wake it before assuming something failed.

## What comes from where

The booth reads GSPro and the launch monitor out of files GSPro and GSPconnect already write.
It only reads these; it never writes to them. Paths are GSPro's defaults; change them in
`config.yaml` under `source:` if your install differs.

| Source | Default path | Gives the booth |
|---|---|---|
| GSPconnect debug log (`source.type: connector_log`) | `C:\GSProV1\Core\GSPC\ConnectDebug.txt` | Ball and club data per shot from GSPconnect's built-in connectors (e.g. Uneekor) |
| GSPro Unity log (`source.gspro_log_truth: true`) | `%USERPROFILE%\AppData\LocalLow\GSPro\GSPro\output_log.txt` (the 3.59 beta writes `Player.log` in the same folder; the booth follows whichever GSPro is writing) | Authoritative strokes, penalties, resting-lie material, distance to pin, hole-outs, concessions, course and par |
| GSPro course files (`source.gspro_courses_dirs`) | `C:\GSProV1\Courses` and `C:\GSProV1\Core\GSP\Courses` | Par, stroke index, tee yardages, altitude |
| Screen (OCR + vision) | live framebuffer (`screen.capture: monitor`) | Who is up, HUD carry/total tiles, minimap lie and slope, the hole image for the hazard read |
| GSPro's own DB | `%USERPROFILE%\AppData\LocalLow\GSPro\GSPro\GSPro.db` | GSPro's internal store. The booth does not read or write this; listed only so it is not mistaken for ours |

The alternate `gspro_sniffer` source reads the same shot data off GSPro's Open Connect loopback
socket (port 921) with scapy. It needs Npcap with loopback support and an Administrator terminal,
and is the option for third-party connectors that don't go through GSPconnect's debug log.

## Files on the PC

```
%LOCALAPPDATA%\Programs\RoundLocker\  the app: its own Python, RoundLocker, roundlocker.cmd (replaced by updates)
%LOCALAPPDATA%\RoundLocker\            your files (kept by updates and uninstall)
  config.yaml            your config. Secrets are NOT here
  .env                   secrets only
  data\
    league.json          your league (teams, players, aliases, handicaps, schedule, stories)
    history.json         earlier seasons, from import-league (optional)
  logs\                  everything the booth writes (below)
  obs\                   OBS Studio for the live stream, with its settings (from Set up the live stream)
  live\                  the live stream's files while it's on (OBS writes, the booth uploads)
  updates\               downloaded installers and the last update's install log
```

`logs\` holds, per day:

- `booth-YYYY-MM-DD.log` the booth's own debug log (OCR reads, timings, decisions).
- `transcript-YYYY-MM-DD.txt` every line spoken, timestamped.
- `usage.jsonl` per-call LLM token counts, per-request voice timing and audio, per-line wait, with estimated costs, for `cost`.
- `season.db` the SQLite shot and round database (every shot, round, scorecard and spoken line
  across nights; see [docs/tracking.md](docs/tracking.md)). Back this up: it's the only copy.
- `calibrate.png`, `setup*.png`, `load*.png` and similar: debug screenshots.
- `shots\` per-shot debug snapshots when `screen.save_review_images` is on (off by default;
  it is a lot of disk).

## Config and secrets

Most settings are in the tray's **Settings** window; the rest are in `config.yaml` (**Settings →
Advanced**).

- **`config.yaml`** is per machine. Keep a `config.yaml.bak` before big edits as a rollback point.
- **`.env` holds only secrets** (the Settings window's API keys go here). Keys the booth reads:
  - `ANTHROPIC_API_KEY` for Claude calls.
  - `OPENAI_API_KEY` for GPT models and the OpenAI voices.
  - `OPENROUTER_API_KEY` for models reached through OpenRouter (`provider: openrouter`).
  - `GOOGLE_TTS_API_KEY` for the Google voices (`tts.provider: google`).
  - `AZURE_SPEECH_KEY` for the Azure voices (`tts.provider: azure`, or `azure` in `tts.fallback`).
  - `SQUABBIT_EMAIL` and `SQUABBIT_PASSWORD` for the live-handicap pull (only if
    `squabbit.enabled: true`).
  - `OBS_WEBSOCKET_PASSWORD` for starting and stopping OBS's stream (`live`; the tray's live stream
    setup writes it).

## Quick checks

From the tray's **More → Command prompt** (or `%LOCALAPPDATA%\Programs\RoundLocker\python\Scripts\roundlocker.cmd`
from `%LOCALAPPDATA%\RoundLocker`):

```
roundlocker check                     # league loads, models answer
type logs\transcript-<today>.txt   # what was said tonight
roundlocker cost                      # tonight's spend
```

In `cmd`, read the end of a log with PowerShell `Get-Content ... | Select-Object -Last 20`, since
`cmd` has no `tail`.
