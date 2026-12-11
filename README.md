# GSPro Shotcast

[![tests](https://github.com/jjmerri/gspro-shotcast/actions/workflows/tests.yml/badge.svg)](https://github.com/jjmerri/gspro-shotcast/actions/workflows/tests.yml)

Shot tracking, season stats and an AI broadcast booth for **GSPro 3.1.x** simulator golf.

- **Shot tracking.** GSPro shows a scorecard and forgets it. Shotcast keeps every swing: launch
  data, where it finished, what it scored, plus every round's card and stats (fairways, greens,
  putts, scrambling). It all goes into one local SQLite file. No cloud services, accounts or API
  keys needed.
- **Stats web page.** Strokes gained, club gapping and dispersion, approach and putting by
  distance, scorecards with round summaries and shareable score cards, hole replays with each
  shot's flight (from the side and overhead, too), shot shapes, a handicap index, and season highlights, in a local page over that file. Optionally published online
  after every round, behind a password, so the whole league can check their numbers from a phone,
  with a **Live** tab streaming the sim's screen and sound while a round is on.
- **The booth.** Two AI commentators call your round live through the speakers. They know the
  launch numbers, the course, your league's standings and storylines, and what you did last
  week. Bring your own league: put your roster, schedule and storylines in a league file and the
  booth calls your players by name.

Use the tracking on its own, or turn the booth on for the full broadcast.

**Try the self-hosted demo: [self-hosted-demo.shotcastgolf.com](https://self-hosted-demo.shotcastgolf.com/)**.
It's the published stats page a self-hosted booth puts up, with no password, so you can click
around everything a league sees; a short guided tour offers itself on the first visit (and the
**Tour** button runs it again). The rounds, shots,
round replays and booth commentary are real, from the author's sim, with the players' names
changed. For a moment from a recorded round,
[watch this birdie putt on 8 at Premonition](https://self-hosted-demo.shotcastgolf.com/#vods?player=Josh+Mercer&vod=20261104-133911-67149a&at=1504).
The league is made up from those rounds: a
finished week, its standings, and the booth's recap video of it. The **Live** tab loops one
recorded hole as if it were on now, and its chat is scripted: what you type there shows only to
you, and no booth reads it out (the real one does). The demo is built and hosted separately
([`tools/demo/`](tools/demo/)), so nothing in it changes what you install, and it's rebuilt
whenever the stats site changes on `main`.

https://github.com/user-attachments/assets/a3582249-23be-48c9-bf14-c5d1197671f8

*The booth calling a hole at Kapalua (sound on): the opener during course load, calls in flight,
a mulligan, and the hole wrap-up.*

## Shot tracking and stats

![Players: season table, strokes gained, night-by-night trends, club gapping](docs/screenshots/players.png)

| | |
|---|---|
| ![Rounds: hole-by-hole scorecards](docs/screenshots/rounds.png) | ![Highlights: season records and top shots](docs/screenshots/highlights.png) |

![Broadcasts: a night's commentary, shot by shot](docs/screenshots/broadcasts.png)

**Hole replays.** Click a hole on any scorecard to watch the group play it again: every shot
drawn over GSPro's minimap of the hole, with the club and where it finished, and penalty
areas marked. On GSPro 3.59 and later each shot follows GSPro's own tracked flight and roll; tap
one to watch it from the side and overhead (apex, carry, hang time, landing angle).

<img src="docs/screenshots/replay.png" alt="Hole replay: three players' shots on Paynes Valley 18, drawn over the hole's minimap" width="360">

Every swing goes into `logs/season.db` with its launch data,
where it finished and what it scored, plus each round's card and stats. The stats page shows
strokes gained, club gapping, approach and putting by distance, scorecards, and
season highlights, plus each player's handicap index. Records run over the past year, or from
your league's season start if you set one (Settings → League, like `10-01`). On the sim PC a whole round can be excluded, deleted or moved
between league, tournament and practice. On GSPro's driving range or in its practice mode the booth
stays quiet and records nothing. Works with any launch monitor GSPro supports; see
[what's recorded with yours](docs/tracking.md#launch-monitors). Lefties who use GSPro's mirrored
HUD are read too: the layout is detected per player, shot by shot.

**Share it with your league.** The booth can publish the stats page as a password-protected
website (your own AWS account: S3 behind CloudFront, pennies a month or free) and update it on its
own after every round. A player can narrow the page to themselves (from their player page, or a bookmarked link) to see
just their rounds and records, and send a link to a round, a hole replay, or a record shot on video. It can live on your own domain if you have
one. Setup is one CloudFormation stack; see
[Sharing the stats page](docs/tracking.md#sharing-the-stats-page).

**Watch live.** The published page's **Live** tab plays GSPro's screen and sound, the booth's
voices included, while a round is on, about 20 seconds behind and behind the same password. One
tray action downloads and sets up [OBS Studio](https://obsproject.com/) to make the stream; the
booth starts it when a round starts and stops it after the sign-off (or OFF AIR, or 20 minutes
with no shots); no YouTube or Twitch account is needed. Each stream is kept for a week on the
**Round replays** tab, to watch a round from its first tee shot, then deleted; a round, hole
or shot on the stats page has a **▶ Watch** button that jumps to that moment in it. It costs about a cent
and a half an hour of uploads plus about 50 cents a month to keep a busy week, and watching is
within CloudFront's free tier for a league. See [Live stream](docs/tracking.md#live-stream). Viewers
can chat alongside it, and the booth talks about the chat on air between shots; each round starts
with an empty chat. See [Live chat](docs/tracking.md#live-chat). Players can add the page to their
phone's home screen (**📲 Get the app**) and get alerts when the booth goes live, a league or tournament round is posted, a
league record falls, someone makes an eagle or ace, or the league recap is up. See
[Alerts](docs/tracking.md#alerts). With
SuperSaaS bookings on, a **Schedule** tab shows who has the sim booked for the next two weeks.

**Local vs published.** The tray's stats page is local: it runs on the sim PC over the database and
needs no setup. Publishing it puts the same page online and adds the rest:

| | Local page (sim PC) | Published page |
|---|:---:|:---:|
| Home; Rounds, Courses; Players, Head-to-head, Records; Broadcasts, Booth; round and player pages | ✅ | ✅ |
| Hole replays, round summaries, Share card | ✅ | ✅ |
| Exclude, delete or re-tag a round (league, tournament, practice) | ✅ | |
| Updated | whenever the database changes | after every round, and a minute after an edit on the local page or a change to its settings |
| Open from a phone or anywhere, behind a password | | ✅ |
| Share links other people can open | | ✅ |
| **Live** tab and its chat (needs the [live stream](docs/tracking.md#live-stream)) | | ✅ |
| **Round replays** tab and **▶ Watch** buttons (needs the live stream; on the PC, its videos kept there) | ✅ | ✅ |
| Home-screen app and phone alerts (needs the [chat](docs/tracking.md#live-chat)) | | ✅ |
| **Schedule** tab (needs SuperSaaS bookings) | | ✅ |

## The booth

Two voices call the action: **Nigel** on play-by-play, a calm British delivery, and **Duke** on
color, an ex mini-tour grinder who reads the launch numbers like a coach. They call the shot
while it's in the air, react to where it finished, read putts, open and close the round, and
track your league's standings, closest-to-the-pin and net scores. Each player is judged against
their own game, not the longest hitter in the room: a drive is "short" only by that player's
usual numbers. From a few holes in, the booth also gets a round-so-far stat sheet and picks out
whatever pattern stands out tonight. The booth speaks English by default, or French, Spanish,
German, Italian, Portuguese or Dutch with the cloud voices; see [Languages](docs/booth.md#languages).
About $0.40-0.60 per 18-hole round with the default cloud models,
or $0 fully local.

On a PC paired with **Shotcast Cloud**, Shotcast supplies the models and streams the Google
voices selected in the booth settings; no provider keys are needed. No hole is charged until GSPro
accepts a stroke on it, so the opener airs after the first drive. If there's no allowance for the
next hole, the tray explains why commentary is quiet and shots keep recording. An already admitted
hole can finish. Unpaired, the self-hosted
providers, fallbacks and settings are unchanged. See [Models and voices](docs/booth.md#models-and-voices).

Between shots they can drop in an aside, kept occasional so the golf stays first: a recent golf
headline, a bit of history about the course you're playing, or a live score check. Name your
teams and the booth keeps an eye on their games: "Last I saw, the Bruins were up two to one, late
in the second." It also follows the tour leaderboard while an event is on, and checks back later
in the round with an update rather than a repeat. The booth knows the time of day too and, given
a location, the weather outside; see [Asides](docs/booth.md#asides-news-scores-and-course-trivia).

If your league scores in [Squabbit](https://squabbit.com), the booth can sign in (read-only) to
pull each player's live handicap, give strokes exactly as Squabbit does, and know what the other
teams have posted this week and where the season standings sit; see
[Leagues, formats and handicaps](docs/leagues.md#rounds-formats-and-handicaps).

If the sim is booked through [SuperSaaS](https://www.supersaas.com), the booth can also read its
bookings (optional, off by default, `booking:` in `config.yaml`, an API key in `.env`). A round
played in a booking marked "Practice" is called as practice, even on this week's course with a full
team; any other booking, or none, leaves the usual league matching to decide.

A round GSPro reports to the [Simulator Golf Tour](https://simulatorgolftour.com) (SGT) is spotted from
GSPro's log and called and recorded as a tournament round, so stats split league, tournament and
practice; see [Leagues](docs/leagues.md).

Excerpts from real league nights. The opener:

> **Nigel:** Good evening, and welcome to the Tuesday Night Sim League, week six, the back nine at Cabot Cliffs.<br>
> **Nigel:** Two titles in a row for that pair, and both have a habit of winning closest-to-the-pin prizes.<br>
> **Duke:** Holes 14 and 16 offer those tonight, so keep an eye out.

An approach, called in the air and then where it finished, and the putt:

> **Nigel:** A smooth strike, holding its line toward the flag. *(ball in the air)*<br>
> **Nigel:** Ray's pitching wedge lands ten feet away.<br>
> **Duke:** There's the answer to those right starts, Nigel. That one began right and worked gently back.<br>
> **Nigel:** Ray's putt slides by, just as called, and runs past the cup.

Water, then a mulligan:

> **Nigel:** Bending right, the water down the right is coming into play. *(ball in the air)*<br>
> **Nigel:** That's found the water, a costly penalty on this par five.<br>
> **Nigel:** Marcus replays stroke one after the mulligan, sending it straight at the target.<br>
> **Nigel:** Marcus catches this three-wood cleanly, and it carries 255 before rolling out to 269 in the fairway.<br>
> **Duke:** Five fairways running, Nigel. Much tidier than that driver that tried to escape right.

A putt call, and the wrap-up:

> **Nigel:** Marcus for birdie to reach plus two; uphill from eleven feet.<br>
> **Duke:** I'm calling this one to slide by, Nigel.<br>
> **Nigel:** Marcus leaves the uphill birdie putt short; the tap-in remains.<br>
> ...<br>
> **Nigel:** That's the night at Cabot Cliffs, Duke, and Toby was the steady hand throughout.<br>
> **Duke:** Only two fairways found, Nigel, yet he kept scrambling to greens.<br>
> **Nigel:** And Marcus's tee shot on sixteen, inside ten feet, is in the closest-to-the-pin chase this week.<br>
> **Duke:** Toby and Marcus post net three under. We'll see if it holds. Goodnight, Nigel.

```
Launch monitor ─► GSPconnect or GSPro log ─► ball data ──────────┐
GSPro output_log.txt ───────────► strokes/lie/pin/penalties ─────┤
Screen (framebuffer) ─► OCR ────► who's up, HUD tiles, minimap ──┼─► engine ─► LLM ─► TTS ─► speakers
GSPro course files ─────────────► par, stroke index, yardage ────┤          │
League file + Squabbit ─────────► standings, handicaps, stories ─┘          └─► logs/transcript, logs/usage.jsonl, logs/season.db
```

## Requirements

- A Windows PC running **GSPro 3.1.x** (or 4.0 or the 3.59 public beta, see below), windowed or
  borderless (not exclusive fullscreen).
  Shotcast runs on the same PC. It reads GSPro's screen; checked on 16:10 (3450×2160) and 16:9
  (1920×1080) screens, and `screen-check --fix` fits it to others.
- Any launch monitor GSPro supports. Built and tested with a **Uneekor EYE XO2**; others record
  the same shots and scores, with club data only when the monitor sends it
  ([Launch monitors](docs/tracking.md#launch-monitors)).
- For the self-hosted booth only: speakers, and an **OpenAI API key** and an **Anthropic API key** for the
  default setup ([Cost](docs/booth.md#cost)). An Anthropic key alone works with voices on the PC,
  and fully local models and voices need no keys ([Choosing a setup](docs/booth.md#choosing-a-setup)).
  The tray's **Set up the AI booth...** walks you through picking one and adding its keys.

## Tested on, and known limits

Shotcast has run a season of weekly league nights on one setup: a Windows PC with GSPro 3.1.x
on a 3450×2160 (16:10) screen and a Uneekor EYE XO2 through GSPconnect. Anything
beyond that is supported on paper but not yet run live:

- **Other launch monitors.** Shots should come through GSPconnect or GSPro's own log for any
  monitor, but only the EYE XO2 has been used ([Launch monitors](docs/tracking.md#launch-monitors)).
- **Other screen sizes.** At 1920×1080 (16:9) the setup screen and the tee HUD have been checked
  live; the shot data tiles, the other lies, the scorecard and the ON AIR badge have not.
  The tee HUD has also been checked live in a resized GSPro window at 4:3 (1600×1200, 2400×1800),
  21:9 (2560×1080, 3440×1440) and 32:9 (3584×1008, 3840×1080); the setup screen was checked on
  21:9 screenshots only. Run `screen-check` first on any screen.
- **GSPro must stay visible.** The screen is read live, so GSPro has to be on screen and not
  covered. A GSPro window smaller than the screen is read as its own screen.
- **English GSPro and yards.** The screen and log reads expect GSPro's interface in English, with
  yards and mph. Metres or another interface language will likely misread. (The commentary itself
  can be in another language.)
- **GSPro updates.** Built against 3.1.x. The 3.59 public beta and 4.0 (new menus and HUD, the log
  in `Player.log`, 4.0 installed in `Core\GSPv4`) are detected from the version GSPro logs, and the
  booth switches its log, setup screen and HUD reads to match. The beta has been checked on
  recordings of one 3.59.11 session; 4.0 on one live session of two holes. `screen-check` and the
  tray's GSPro folder check work on all three. On the beta, the `gspro_log` shot source takes its
  numbers from the shot files GSPro saves once the ball stops (the beta logs no `LaunchExt Vars`), so
  those shots air a few seconds late with no mid-flight call; 4.0 logs `LaunchExt Vars` again, so its
  shots come through at once, as on 3.1. 4.0 also logs its green and fairway firmness, which each
  round stores as the raw numbers GSPro writes (which number is which menu setting isn't confirmed).
  A release that moves the HUD or changes the log can break reads until the code catches up;
  `screen-check` shows which boxes stopped reading.
- **Windows only** for tracking and the booth. The stats page runs anywhere with Python.

## Quick start

### The Windows app (easiest)

1. Download **`Shotcast-Setup-<version>.exe`** from the latest
   [release](https://github.com/jjmerri/gspro-shotcast/releases/latest) and run it. It installs
   for your Windows user only (no administrator prompt) and brings its own Python. The installer
   isn't code-signed yet, so Windows SmartScreen may say "Windows protected your PC": choose
   **More info → Run anyway**. Releases are built from this repository by GitHub Actions
   ([windows-app.yml](.github/workflows/windows-app.yml)), and each lists the installer's
   SHA-256 next to it. The installer finds GSPro (usually `C:\GSProV1`)
   and asks for its folder if it can't.
2. Shotcast starts in the **tray** (the golf ball by the clock; it may be under the ^ arrow) and,
   unless you untick **Options → Start with Windows** in its menu, every time Windows starts. It records every shot and round without any
   API keys. Click the icon for the **stats page**; right-click it for the menu:
   - **Check the screen read...**: start GSPro, get to a hole, choose this and bring GSPro to the
     front. Every line should say OK (see [Checking the screen read](docs/setup.md#checking-the-screen-read)).
   - **Turn the AI booth on**: the first time, opens **Set up the AI booth...**, which asks which
     models and voices to use (OpenAI + Anthropic, the default; OpenAI or Claude alone; OpenRouter with OpenAI;
     or ones on the PC), takes just the keys that setup needs (each with a **Check**, and links to
     make one and add credit), then tests it. A booth that's on but missing a key says which, and offers the setup or
     to turn the AI booth off.
   - **Test the booth...**: tries each model once and has both commentators say a line through
     the speakers, with what to do about anything that fails (a key turned down, an account with
     no credit, the wrong sound output). Run it between rounds (or `shotcast test-booth` from **More →
     Command prompt**).
   - **Settings...**: every feature setting. The booth (what it calls, voices, the ON AIR badge),
     asides (news, weather, scores, course trivia), the live chat, API keys (each with a **Check**),
     the GSPro folder and shot source, the league, sharing and backups, the live stream and videos,
     and health alerts. Screen calibration, timings and the AI models stay in `config.yaml`
     (**Settings → Advanced**). After Save the booth restarts on its own between rounds; during a
     round (or when it can't tell) it asks first.
   - **Set up the live stream...** (needs the stats page shared): downloads OBS Studio (224 MB) into
     the Shotcast folder and sets it up for the page's Live tab. If Windows Firewall then asks
     about OBS Studio, choose **Cancel**: nothing needs it reachable from other machines.
     Once it's on, **Start/Stop the live stream** works it by hand, and the setup is under **More →
     Set up the live stream again (OBS)...**.
   - **More**: open the Shotcast folder, the logs or (with round videos kept on the PC) the
     recordings folder, edit `config.yaml` or `.env` by hand, and the command prompt.
   - **Create a problem report**: zips the booth's and GSPro's logs, the prompts the booth sent the
     AI models and what they answered, the perf log (every 5 s: how much CPU, memory and GPU the
     booth, GSPro and OBS used, and what the booth was busy with; `perf_log: false` turns it off),
     the health checks, the screens
     the booth kept when a read came up empty, the hole maps, the monitor layout (and which monitor
     GSPro is on) and `config.yaml` into `logs\reports`, for whoever is helping you. It has player
     names and screenshots (whatever was on the screen) but never the API keys in `.env`, and your
     Windows account name is taken out of every file path in it. It then offers to send it to
     Shotcast support and gives you a short code to pass on instead of the file (reports sent are
     deleted after two weeks).
   - **Warnings** (when there are any), **Restart the booth**, **Back up now** (the menu shows the
     last backup), **Check for updates** / **Restart to update**, **What's new**, **About Shotcast**, **Quit** (it asks first).
   - **Options**: the switches you set once: **Check for updates automatically**, **Install updates
     automatically**, **Start with Windows** and **Notify when the booth is ready**.

   The menu keeps the AI booth's items together (restart, turn on or off, test, set up), then the
   live stream, the screen check, backups and problem reports, then **Settings...** and **More**.

   The icon's light is grey while the booth starts (a few seconds; a notification says when it's
   ready, with any warnings, unless you untick **Options → Notify when the booth is ready** in the menu), then green when everything's fine, orange with warnings, red when
   the booth isn't running. Updates are checked every few hours (unless you untick it under **Options**; see the
   [privacy policy](PRIVACY.md)), downloaded and offered in the menu. A downloaded update installs
   itself when Shotcast next starts (before the booth does), or once GSPro's been closed for 30
   minutes, or GSPro's open but nobody's hit a shot for 30 minutes (then a window counts down a
   minute first, with **Postpone** to wait another 30); always with no round on and the stream off
   air, never mid-round. Untick **Options → Install updates
   automatically** to only update from the menu. One that didn't take isn't tried by itself again. An update that changes the season database's format first copies it to
   `pre-update-*.db.gz` in the backup folder (the last three are kept; `shotcast restore` puts one
   back for going back to the earlier version), and the booth doesn't start if that copy can't be
   made. Updating shows the installer's progress, then Shotcast starts again, shows
   **What's new** since the version it replaced ([the changelog](commentator/changelog.md)) and
   republishes the stats page a minute later; the stats page shows its part once on Home. Your settings, season database and backups are in
   `%LOCALAPPDATA%\Shotcast`, which updating and uninstalling leave alone.
3. **Where things are.** The docs give paths from the Shotcast folder (`%LOCALAPPDATA%\Shotcast`;
   **More → Open the Shotcast folder**): `logs\season.db`, `config.yaml`, `.env`, and a league
   file you add as `data\league.json`.
4. **Commands** such as `publish`, `import-league` and `restore` run from **More → Command
   prompt**: type `shotcast <command>` there (`shotcast --help` lists them; they're the
   `python -m commentator <command>` in the docs).
5. **Uninstall** from Windows Settings → Apps → Shotcast. It removes the app and its "Start with
   Windows" entry and keeps `%LOCALAPPDATA%\Shotcast`; delete that folder too to remove your
   settings and season.

No league file is needed; players are recorded and called by their GSPro names. Add one later to
split league and practice rounds and get standings, net scores and storylines
([Leagues](docs/leagues.md)). To run from source for development, see
[Setup](docs/setup.md#running-from-source-development).

## Documentation

| | |
|---|---|
| [Shot tracking and stats](docs/tracking.md) | Where the data comes from, launch monitors, the database tables, the stats page, publishing it, the live stream, example queries |
| [The booth](docs/booth.md) | How a shot is called, models and voices, cost, privacy, the ON AIR badge |
| [Leagues, formats and handicaps](docs/leagues.md) | The league file, league vs practice (and SuperSaaS bookings), formats, handicaps, Squabbit, closest to the pin |
| [Setup, operation and development](docs/setup.md) | Full setup, bring-up, troubleshooting, health checks, phone pushes, commands, tests and tools |
| [DEPLOY.md](DEPLOY.md) | Installing and updating on the sim PC, and where every file and log lives |
| [Privacy policy](PRIVACY.md) | What stays on the PC, and what each optional feature sends where |
| [ARCHITECTURE.md](ARCHITECTURE.md) | The module map and data model, for working on the code |

## License

[PolyForm Noncommercial 1.0.0](LICENSE): free for personal, hobby and other noncommercial use; no commercial use. Versions released before this license (v0.1.38 and earlier) were published under MIT.
