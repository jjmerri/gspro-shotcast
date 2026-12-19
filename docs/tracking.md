[← README](../README.md)

# Shot tracking and stats

## Where the data comes from

A launch monitor says how the ball was struck. It doesn't say where it finished, who hit it, or
what GSPro scored. RoundLocker puts three feeds together (see `commentator/sources/`):

1. **Shot feed** (`source.type`): one row per swing, with the ball data. See
   [Launch monitors](#launch-monitors) for the options.
2. **GSPro's own log** (`source.gspro_log_truth`, on by default). Tails GSPro's Unity log,
   `output_log.txt`, for what OCR could only guess at: strokes, penalties, the lie a shot was
   played from and where it came to rest, distance to the pin, putt or full shot, hole-outs,
   gimmes, course and par, and when a round starts, ends or is quit. On the driving range nothing
   is recorded until a round is set up. Replays (`run --replay`, `eval`) ignore it, since their
   shots never happened in GSPro.
3. **Screen OCR** (`screen.ocr`, on by default). RapidOCR/ONNX on the CPU reads GSPro's HUD: who
   is up, the club, the carry/total/offline tiles, the minimap and the slope. Nothing leaves the
   PC (with the booth on, the pre-shot hazard look also sends a screenshot to the vision model).
   GSPro's practice mode (its ROUND EDIT / QUICK CTP toolbar where the player box goes) is told
   from the screen: the booth stays quiet and saves nothing until a round's player box is back.
   GSPro's mirrored (lefty) HUD, with the minimap bottom-left and the club box bottom-right, is
   a per-player setting; each read checks which side the slope bar is on and swaps the lie, club,
   minimap and slope regions to match.

Player names are matched against the league file (each player's `gspro_name` and `aliases`),
tolerating small OCR errors; without one, players are recorded under their GSPro names.

GSPro's log credits each stroke to a player slot (`ActivePlayer: N`) once the ball stops, but it
never names the player. On GSPro 4.x the booth learns the names from the log and the round file
together: the log's launch numbers for a shot (`LaunchExt Vars`) match the ball the round file
saved under a `PlayerName`, so that slot is that player. From the first such match, the file's
slot outranks the setup screen's player order and the HUD's name on the shot: a shot the screen
gave to the wrong player is moved to the slot's player, and a setup order the file contradicts is
dropped. Until then, and on GSPro 3.59 (no launch numbers in its log), the setup screen and the
HUD's name are used as before. Who is up *before* a shot is never in the log, so the pre-shot
call still reads the name off the screen.

## Launch monitors

RoundLocker records what GSPro plays, so it works with any launch monitor GSPro supports. What the
monitor changes is how much of the swing gets recorded:

| Recorded | With a launch monitor feed (`connector_log`, `gspro_sniffer`) | From GSPro's log only (`gspro_log`) |
|---|---|---|
| Ball speed, launch angle, start direction, spin, spin axis, carry | Yes | Yes |
| Club speed | If the monitor measures it | From the monitor's own log for FlightScope, rela, OpenSkyPlus and springbok's connector (below) |
| Club path, face, attack angle, strike location (kept in the shot's `raw` data; the booth talks about them) | If the monitor measures them (EYE XO2: with club markers) | FlightScope's and springbok's connector's, from their logs (below) |
| Club | From the HUD either way | From the HUD |
| Player, hole, lie before and after, distance to the pin and where it finished, putts, strokes, penalties, scores, fairways, greens, scrambling | From GSPro's log and screen, the same for every monitor | Same |

The shot feeds:

- **`connector_log`** (default): tails `ConnectDebug.txt`, where GSPro's GSPconnect logs every
  message from the launch monitor. Built and tested with a **Uneekor EYE XO2**. Other monitors
  that connect through GSPconnect likely log there too, but that's untested. If the file isn't
  there at all, RoundLocker uses `gspro_log` instead. If it's there but GSPconnect has gone quiet
  (it writes a heartbeat about every second while running, so 30 s of silence means it isn't
  the feed, e.g. a leftover file from an old setup or another connector in use), shots are taken
  from GSPro's log until GSPconnect speaks again. The booth log notes each switch. GSPconnect
  can also skip a single shot while it's running; a shot in GSPro's log that GSPconnect hasn't
  sent within two seconds (matched by ball speed) is taken from GSPro's log, without club data
  ("GSPconnect skipped a shot" in the booth log).
- **`gspro_log`**: reads each shot from GSPro's own log, which records the ball data GSPro
  played (`LaunchExt Vars: sp 138.37, el 15.21, ...`) whatever sent it. Its numbers matched the
  Uneekor feed shot for shot, but it hasn't been run with other monitors yet. GSPro 3.59 (the
  public beta) logs the fire without the numbers; there the same numbers are read from the files
  GSPro saves once the ball stops (`currentRound.dat`, or `GSPro.db`'s `LastShot` for practice),
  3-13 s after impact. Those shots are recorded and reacted to as usual but get no mid-flight
  call, unless the monitor's own log has the shot (FlightScope and rela, below): then a full swing
  airs as soon as GSPro fires it, with the monitor's numbers and carry, and gets its mid-flight call
  like a Uneekor shot; GSPro's saved copy of it is dropped. Putts, and shots no monitor line
  matches within a couple of seconds of the fire, still wait for the files. Use it if your
  monitor's shots don't show up with `connector_log`. Carry is read as yards and speed as mph
  (checked with GSPro set to yards; metric is untested).
- **`gspro_sniffer`**: captures the Open Connect traffic on GSPro's port 921, for third-party
  connectors. Gets whatever club data the connector sends. Needs Npcap with loopback support and
  an Administrator terminal.
- **`replay`**: an offline `.jsonl` of shots, for testing.

Club data for other monitors: a shot that arrives without club data (any monitor but Uneekor) is
matched by ball speed to a reading from the monitor's own software log, followed alongside
whichever feed is used (`source.club_feeds`, on by default; `source.club_logs` adds other files).
Built from players' logs, not tested on the hardware:

| Monitor software | Log it reads | Club data taken |
|---|---|---|
| FlightScope (Mevo, Mevo+, X3) through GSPconnect | `ConnectDebug.txt` (`source.connector_log`) | Club speed, attack angle, and path, face and dynamic loft when the radar measured them (Pro Package) |
| rela (SkyTrak, SkyTrak+ and others) | `%LOCALAPPDATA%\rela\rela.log`, or `%TEMP%\rela.log` | What rela marks measured: club speed on a SkyTrak (rela models the rest from the ball, so it's left out) |
| OpenSkyPlus (SkyTrak) | `<SkyTrak>\BepInEx\LogOutput.log` (version 2), `<SkyTrak>\BepInEx\plugins\OpenSkyPlus\Log.txt` (version 1) | Club speed. The SkyTrak folder is `C:\SkyTrak` or wherever SkyTrak's own log says it's installed |
| springbok's MLM2PRO-GSPro-Connector (Rapsodo MLM2PRO and Garmin R10 over Bluetooth; Square, Full Swing KIT, SkyTrak+ and others read off their app's screen) | `<its folder>\appdata\logs\mlm2pro-gspro-connect*.log`, found while the connector is running (it's looked for every 10 s) | What it sends GSPro: club speed (all an MLM2PRO gives), and attack angle, path and face when the monitor gives them (R10, and the screen-read ones) |

springbok's connector keeps its log in the folder it's run from, so a connector started from
somewhere else (not its exe or a shortcut to it) needs `source.club_logs`. Other Garmin R10 connectors print to a console, not a file, and Foresight and aboutGolf send GSPro ball
data only, so those shots have none. The booth log says `Club data: reading <monitor> shots from
<file>` the first time a log gives a reading.
Once GSPro logs how it took a shot (its `LM Type` line's `connectType`), only the logs that can
have that monitor's shots are followed: `ConnectDebug.txt` for `FlightScope`, the third-party
connectors' logs (rela, OpenSkyPlus, springbok's, and the look for a running springbok connector)
for `OpenAPI`, none for Uneekor or Foresight. A connectType not seen before keeps every log
followed, and `source.club_logs` files always are. It follows each shot's line, so switching
monitors switches the logs.

FlightScope's and rela's lines also have the whole launch with a carry, so on GSPro 3.59 they're
the fast feed for full swings (see `gspro_log` above; the booth log says `<monitor> log shot:`).
OpenSkyPlus logs no carry, so its shots keep waiting for GSPro's files.

A shot that reaches the booth at impact with no carry (springbok's connector sends GSPro a carry of
0, as other Open Connect bridges may) gets GSPro's carry estimated from its ball speed, launch,
spin and spin axis (`carry_estimate.py`), so it still gets a mid-flight call. The shot is flown as
GSPro flies it (`ball_flight.py`): on the league's shots it's typically within 0.3 yd of GSPro's
CARRY (raw), 95% within 1.3 yd, for any spin axis. A ball launched under 2° gets no estimate and no
mid-flight call (GSPro carried those up to 40 yd further than its flight alone). It's only used for
that call: it isn't recorded as the shot's carry or learned from. The booth log says
`no carry from the monitor: N yd estimated`.

To check a feed, run `python -m commentator run --no-commentary`, hit a shot, and look for
`Connector shot:` or `GSPro log shot:` in `logs/booth-<date>.log`. Missing club data is stored
empty and the stats that need it skip those shots.

## Shot and round database

GSPro shows a scorecard and forgets it. The booth records every round into
`logs/season.db` (SQLite, set by `db_path`): one file, no server, kept across nights. Open it
in any SQLite viewer (DB Browser for SQLite, DBeaver, Datasette) or from Python, Excel or a
notebook to browse, chart or export.

What's recorded, and from where:

| Table | One row per | What's in it |
|---|---|---|
| `shots` | swing | Player, course, hole, shot number, club; launch monitor ball speed, launch angle, start direction, spin, spin axis, club speed, carry; club path, attack angle, face to target, dynamic loft and strike location on the face, when the monitor reported club data (NULL otherwise); lie before and after, slope, pin elevation, distance to the pin before and where it finished; GSPro's carry/total/offline; putt or full shot; a putt's result (holed, conceded, missed), or `holed` on a full shot that went in (a stroke the same player hits again on the same hole is never left `holed`: a putt becomes `missed`, a full shot loses its outcome); where GSPro had the ball before it (`start_x/y/z`, world metres, from the log's setup block, or GSPro's round file on 3.59+; otherwise NULL on a tee shot, which the log gives none) and the player's minimap aim click, if they moved it (`aim_map_x/y`); league, tournament or practice; `mulligan = 1` on a stroke GSPro took back; `left_out = 1` on a stroke left out of the stats (see below). `handed`: the player's hand, `RH` or `LH`. `tree_hits`: how many times GSPro's log had the ball hit a tree in flight, foliage or a trunk (NULL for none); such a shot's carry isn't checked against the carry model. A conceded tap-in gets its own putt row (`outcome = 'gimme'`, no ball data), so every putt on the card is here |
| `shot_tracks` | stroke GSPro's round file recorded (3.59+) | Where GSPro had the ball land and stop, and its flight and roll (world metres), from `currentRound.dat`, with the carry, total, finish and lie it set on the shot (see below) |
| `hole_layouts` | hole of a completed round | Each played hole's tee, pin (as set that round) and GSPro's aim waypoint, in world metres, from the hole list GSPro logs when a round is complete; a round quit early logs none, so its holes are filled from the course's GKD file (see Rounds below) |
| `hole_images` | course and hole | GSPro's minimap off the tee (JPEG, title bar trimmed), with where the ball and pin sit on it: the background of every replay of the hole. Kept at the first tee setup on a hole that has none yet, on or off air, once the round has started (an opening tee is snapped as the round starts, under its course and start hole) |
| `course_tees` | course and tee | Each tee's course rating, slope and par from the course's `coursedetails.txt`, kept whenever a course loads; used for the handicap index |
| `rounds` | side per round (a player, or the team in a one-ball format) | Course, format, holes, gross, net to par, hole-by-hole scores and pars, fairways, greens in regulation, scrambling, sand saves, putts, penalties, longest drive (total distance); complete or quit early. The stats are worked out again from the round's `shots` when they change after it's recorded (GSPro's round file correcting where a ball came to rest); a round whose strokes can't all be placed on their holes keeps the stats it was recorded with |
| `player_rounds` | player per round | The same per-player stats and scores, for team formats where the side is the team |
| `round_stats_due` | round whose shots changed | Noted by triggers on `shots`; the booth works the round's stats out again and clears it |
| `lines` | spoken line | Every line the booth said, tied to its shot |
| `predictions` | commentator call | The booth's make/miss putt calls and whether they were right |
| `sessions` | night | When the booth ran |

Scores, strokes, penalties, lies and distances come from GSPro's own log, so they're GSPro's
numbers, not OCR guesses; ball and club data come from the shot feed. The scorecard GSPro shows
between holes is only read while the log can't name every player's slot, and a putt by a player
the booth can't place yet takes its result from the score line GSPro logs for that stroke, not
from the on-screen result banner. Whether a stroke
is a putt (`is_putt`) is GSPro's own call, from whether the putter was selected, so a chip from
the green is a full shot and a putt from the fringe is a putt. The round's putt count, though,
follows the PGA Tour: every stroke played from the green counts, whatever the club (plus conceded
tap-ins), so a wedge chipped off the green is a putt and a putt from the fringe isn't. Scrambling
and sand saves follow the PGA Tour too: every green missed in regulation is a scramble chance,
saved by par or better; a greenside bunker is a sand-save chance, saved by holing out in two
strokes or fewer counting the bunker shot, whatever the score. The lie a shot was played from
(`lie_before`) is GSPro's too: the first stroke on a hole is `tee`, and GSPro logs the surface
when a shot is struck from rough or sand; the next shot's lie then corrects where the previous
one came to rest (`lie_after`).

On GSPro 3.59 and later, GSPro's own record of the round in play (`currentRound.dat`, beside its
log) is applied to each stroke once the ball stops: where it was played from (a tee shot and a
drop included), the carry, the total, the lies and where it finished come from GSPro's physics
rather than the screen, and the booth's later reads leave them be. A lie the screen reads finer
than the file's (first cut, fringe, fescue) is kept; GSPro has its own codes for semi rough and pine
straw, and a surface it names none for (`none`) leaves the screen's read. The live calls use it too: the lie a
player sets up on is where the file has their last ball at rest (the screen's read only when the file
has no such stroke: a team ball or a shamble, where GSPro copies balls between partners, a penalty,
another round's file), and the shot's own call says the
lie the file has it struck from. GSPro's log only names where a ball first landed (its bounce line),
which is kept for the cart-path kick and tree calls and as the lie's last fallback. A scramble's
finish stays the booth's, for the ball the team picked; the balls it didn't pick take their finish
and lie from the file when the pick screen comes up (GSPro writes each teammate's ball as it stops).
The club read off the screen before the
shot is the club hit; the file's (`ClubIndex`) only fills one the screen read none for (logged as
`club unread -> 6I from GSPro's round file`), and never on a holed or conceded stroke: GSPro writes
the club selected when the ball comes to rest, and a hole-out selects the putter, so a chip-in reads
as a putt there (one filled before the hole ended on the stroke goes back; the live call fills none
on a stroke at rest on the green, which the hole may yet end on). A driver the file has off
the deck stays the booth's 3-wood, as the screen's does.
Offline isn't in the file. The file starts over each round, so earlier
rounds keep what the booth read; a copy is kept from each round's end in `logs/round-files/`. Strokes the booth recorded without a name (no round started, so
no player, hole or stroke number) are named from the file too: lined up with its strokes from the
last one back by ball speed, three or more in a row, they take its player, hole and stroke number.

Mulligans and pick-ups follow GSPro's scoring. A mulligan's stroke stays in `shots`, flagged
`mulligan = 1`, and is left out of every score and stat (the re-hit takes its shot number); its
club and ball data are still a real swing. With commentary on, the booth calls the mulligan
when the player sets up to replay the stroke. Mulligans count in every format where each player
has their own ball (best ball included) and in scramble, where a player's re-hit logs the same
score as their last stroke (a penalty on a ball the team didn't pick logs a new one, so isn't
mistaken for it); in alternate shot only GSPro's explicit take-back is used. The re-hit starts
where the stroke it replaced did. In a scramble, a tee ball whose rest the screen never read still
counts toward fairways hit: the team's second stroke is played from the drive it picked, so that
stroke's lie says where it finished. A hole picked up is scored at GSPro's maximum, and
those capped strokes are not counted as putts or penalties. When GSPro 4.x corrects a shot it
counted on the wrong hole ("Extra shot counted on wrong hole"), its strokes-0 score line isn't taken
for a mulligan or a penalty; the booth log notes it and the round's health check flags it
(`round.log_wrong_hole`) so the scores can be checked. Driving-range
shots are not recorded, only rounds. Practice rounds are recorded and flagged
(`is_league = 0`), and tournament rounds (played on the Simulator Golf Tour) also `is_tournament = 1`,
so stats can be split league, tournament and practice. When a team shares one GSPro profile
the log can't say which partner hit, so those shots are kept (`attributed = 0`) but left out of
per-player stats. Replays and evals use an in-memory DB and never touch the file.

**Previously excluded shots.** A stroke already marked `shots.left_out = 1` stays on the card,
in the hole's score and in the replay, but does not count towards averages, records, club gapping,
highlights or strokes gained. The stats page no longer changes this flag.

**Edits go up on their own.** With publishing on (`publish.enabled` and a bucket), the tray publishes
the site a minute after the last edit on the local page (a round excluded, deleted
or switched between league, tournament and practice), so a run of edits goes up once. A note in the page's corner
says when, and whether it worked. One publish runs at a time: the booth's after-round publish and the
tray's wait for each other (`stats-site.lock` in the log folder). An edit made just before quitting
the tray goes up with the next publish.

Shots recorded before the booth stored positions can get them from a saved GSPro log:
`python -m commentator backfill-log <output_log.txt>... [--db logs/season.db] [--dry-run] [--fix-starts]`. The log
has no timestamps, so its shots are matched to the file's in order, on course, hole and distance to
the pin; a stretch of the log that mostly doesn't match (a round the booth never recorded) is
skipped, and only shots with no position yet are filled. `--fix-starts` also corrects positions
already stored that the log puts elsewhere: group rounds recorded before 10/24 have each shot starting
where the previous player's ball stopped (GSPro logs a ball's spot right after its shot, for the
player who hit it). GSPro starts `output_log.txt` over at each
launch, so only the sessions since GSPro was last started can be backfilled. Stop the booth first and
back the file up.

A hole replay plays the shots in turn (every player's nth shot together), each line drawing out
behind a ball, and ends on the full drawing; ↻ Play again replays it. Each player keeps one colour
for the whole round, and "Only <name>" hides the others' shots (the player picked at the top, else
the round row's player) until "Show everyone". A ball lost to a penalty area (water, OB) runs to
where GSPro logged it going in (`shots.hazard_*`) and ends in a red ✕; the drop is the next stroke's
start. GSPro logs that entry point even for a ball that rolls in with no splash line, but also, once,
for a ball that finished dry, so it is drawn only when a penalty stroke follows. `backfill-log` fills
it (and a scramble's picks) in for shots recorded before it was stored. It's drawn over GSPro's minimap
of the hole, turned and scaled so the map's ball sits on
the tee and its pin on the pin (the ball's dot is the colour of the player's team, whatever was
picked at setup; a map stored before this was found is fixed when the booth next opens the season).
In a scramble, every partner's shot is drawn from the team's ball, but only the one the team played
on has a line to where it finished. GSPro's log names that ball after every stroke ("Selecting shot
for player"), and the putt that holes is the team's too; the booth stores it as `shots.picked` (1 the
team's ball, 0 a ball lifted). A stroke without it, recorded before 10/26 or with no log, is worked
out from where the next stroke started. Under the map, each scramble partner shows the shots of
theirs the team used, plus the gimme (GSPro gives it to the partner whose ball was picked inside the
circle) and any penalty stroke their picked ball cost (a gap in the team's stroke numbers after it),
so the partners' counts add up to the hole's score. An open scramble round sums these per partner in
a "Shots used" line under the scorecard, noting holes with no shot data. The map is the same every round, so the booth keeps one per course and
hole, at the first tee setup on a hole that has none, and every round there uses it, older ones too
(marked as from another round, since its tee, pin dot and yardages may differ a little). To replace a
hole's map with the one on screen now: `python -m commentator snap-minimap --course "Kiawah Ocean Course" --hole 10
[--session N] [--image screenshot.png]` (run it on the sim PC's desktop session, not over SSH).

Each full swing's **shape** (draw, fade, pull hook, push slice...) is worked out from its start
direction and spin axis, and shown as the curve of its line in the replay.
Names follow the player's hand, which is stored with each shot (`shots.handed`, as GSPro has it set):
a lefty's ball curving right is a draw. A shot with no hand stored is named as a right-hander's.

### Handicap index

The booth keeps its own handicap index per player, by the World Handicap System: each round's
score differential is (113 / slope) × (adjusted gross − course rating), with each hole capped at
net double bogey (par + 5 until the player has an index); the index is the average of the best
differentials among the last 20 (best 1 of 3 up to best 8 of 20, with the WHS adjustments for
fewer than 6), to 0.1, capped at 54, once the player has 54 holes in. A round of 9 to 17 holes
counts as an 18 using the player's expected score for the holes not played (0.52 × index + 1.2 a
nine), or scaled up to 18 before there's an index. Scramble and
alternate-shot rounds and rounds under nine holes don't count (a player alone on a one-person
scramble team plays their own ball, so that's recorded as an ordinary individual round). The tee is the one whose yardages
match the round's logged tee-to-pin distances, else the one whose length fits the score; a course with no
ratings uses par and slope 113. Sim scoring runs low, so plus indexes are common.

When the league file has no handicap for a player, the booth uses this index for net scores and
commentary. A Squabbit handicap, when there is one, is used in the commentary and never stored.

Back the file up (`logs/season.db`); it's the only copy of your rounds.

## Stats web page

`python -m commentator stats-web` opens a local page (http://127.0.0.1:8765)
for browsing the database. Its header reads **RoundLocker** (`publish.site_name`), with the app's logo. Its tabs are five sections: **Home**, **Rounds** (Rounds, Courses),
**Players** (Players, Head-to-head, Records), **Watch** (Live, Round replays) and **More** (`publish.more_tab`: Schedule,
Broadcasts, Booth). A section with more than one view has its own row of tabs at the top of the page.
Distances show in yards or meters (`publish.distance_unit`: `yd` or `m`) and speeds in mph or km/h
(`publish.speed_unit`: `mph` or `kmh`), the same for everyone; the database keeps yards, feet and mph.

- **Home**: what's on air, the next booking, the latest rounds with every side's score, and recent
  moments; with a player picked, their numbers and latest round too, and without one the season's
  lowest handicap, longest drive and longest putt holed (this season with a season start set, else the past year). Each is a tap to its round, player or tab.
- **Players**: the season table; tapping a player opens their page: strokes gained per nine (off the tee, approach,
  around the green, putting), night-by-night trends, club gapping with each club's typical flight
  (from full swings only, so chips don't shrink a wedge), dispersion (where each club's full swings
  finish, with its 95% ellipse; sideways is where GSPro's ball came to rest off the line it was aimed
  down, else estimated from the start line and spin axis), approach by club, putting by length, and
  recovery from rough and sand, the handicap index with its trend, and every round (a tap opens it).
  **Against the league** sets each of their numbers beside the league's (everyone else in the view, with
  their counts pooled, so a player with more rounds counts for more; the handicap index is the mean)
  and their rank among players with a counted round. Head-to-head's second picker has **League average** too.
- **Head-to-head**, **Rounds** (tapping a round opens its page: the side's score, fairways, greens and putts,
  the round's other sides a tap away, links to the players and the course, and hole-by-hole cards with Out and In for each nine;
  a practice round is listed under its players, a league round under its side; a hole
  number that's a link draws the hole from above, tee at the bottom: each player's shots from where
  GSPro had the ball, dashed lines to where they aimed, and the pin; when the round was quit before
  GSPro logged its tees and pins, they're taken from the course's GKD file (the pin day the shots'
  distances match, the tee box the tee shot's yardage matches), else the pin is estimated from those
  distances; a one-player round of nine
  holes or more gets a summary: score per nine, fairways, greens and putts against the player's
  season, strokes gained by category, best and worst shot, best and worst hole; a round with more
  than one side shows every side's row on its scorecard, in the order they teed off, the one shown
  highlighted; **Share card** saves the card as an image, or opens the phone's share sheet (with more
  than one side, it first asks who's on the card: everyone, or the sides ticked); **What the booth said** opens that night's
  broadcast), **Courses** (each hole's scoring average, hardest and easiest, best nine, the rounds played
  there).
- **Records**: records, aces, eagles, hole-outs, birdie streaks, bounce-backs, blow-ups, and
  top-five drives, approaches, chips and putts. An approach is a full shot from 51-250 yd that isn't
  a par-4/5 tee shot (a par-3 tee shot counts); a chip is from 50 yd and in, off the green. Pick the
  last 3, 6 or 9 months, the last year or all time, counted back from when the page was built. With a
  season start set (Settings → League, `publish.season_start`, like `10-01` for a season from October),
  there's **This season** too, from the latest such day, and it's the default (else the last year is).
  Closest approach has a card for each band (51-100, 100-150, 150-200 and 200-250 yd), since a
  2 ft leave from 200 yd beats a 1 ft one from 80.
- **Broadcasts**: a night's full transcript, in order (the night picked is in the link).
- **Booth**: lines and words per commentator, signature phrases, and putt-call accuracy by night.

Broadcasts and Booth are hidden until the booth has said something (stats only, commentary off).
Three more tabs are only on the [published page](#sharing-the-stats-page), since the booth uploads
what they show straight to the site. A **Live** tab plays the sim's screen while a round is on, if the
[live stream](#live-stream) is set up (a red dot on the tab means it's on air; between rounds it
says off air). Turning `live.enabled` off takes the tab away when the booth next starts.
**Round replays** plays each stream of the last week from the start, with a link to where each
round in it begins (course and players); a stream still on air can be watched from its start too.
It also lists **Record shots**: each publish copies about 24 seconds of stream around every shot
that holds a record on the page (the season's, league's, practice's and each player's, for every
period) into `live/clips/<shot id>/`, listed in `live/clips.json`. These clips aren't deleted after
a week like the streams. A clip is deleted at the next publish once its shot no longer holds a
record. A record shot whose stream was already gone has no clip, and one near the end of a stream
still uploading gets its clip at a later publish. Its **▶ Watch** and share link play the clip. Clips need the uploader to read `live/`. Stacks made before 0.1.39
can't, so update the stack; until then each publish skips the clips and says why.
It also has **Highlights**: each publish picks up to 8 moments from every round with at least two
(holed putts and hole-outs, approaches and chips stopped close, the round's longest drive, a
player's personal best: their longest drive or holed putt yet, once they've 10 before the round to
beat; then, to fill in, solid ones: a par-or-better putt from beyond 6 ft, a green found within
25 ft from 100+ yd, a chip to 6 ft, a 280+ yd drive in the fairway, a drive or holed putt close to
their best. The booth's own excitement scale picks them, with a player's or a hole's next pick
counting for a little less so one player or one hole doesn't fill the reel, and at most one bad
shot a player, never more bad than good: a penalty, a missed short putt, a three-putt (shown from
its first putt), a shot far off line). An approach stopped close from 175+ yd counts a notch more,
and one the booth called a big one that set up a birdie or better shows with the putt (from beyond
6 ft) that holed it, as one moment: the approach's clip, then the putt's. Each runs on till the booth is done talking about it (its
call, any reaction, or with neither its flight lines; timed from when the booth logged each line as
playing and for how long, or from its words in a round from before that), and stops before
whatever the booth says next (the next shot's setup, a segment, banter) or the next swing; and a reel
keeps to under 3 minutes, dropping its least moments to fit. Their stretches of stream are copied
back to back into `live/reels/<round>/` (listed in `live/reels.json`), and the round's page gets a
**▶ Highlights** button that plays the reel, with each moment listed to jump to. A league round's
finish (its last hole's holing or gimme shot) is also cut on its own, outside the reel, for the
week's recap; its reel stays for the season (`publish.season_start`), any other round's for as long as its stream
would have. A round whose stream is already gone gets none.
Once a league week is final (every team posted, or its deadline passed; weeks due on the same date
that go final together each get their own), the booth builds its
**League recap** (`publish.recaps`, on by default): up to 3 minutes of the two commentators
running through the week over the teams' moments from their rounds' reels. Every team whose round
was streamed here gets its best moment (a bad one only if it has nothing else) if it finished the week
in the top three, is in the season's top two, or has a shot worth showing (a level 7 or better, a shot on
a hole its story turned on counting 2 more); the leaders and big movers in the standings get up to
three, others two, each one worth showing; teams play from last place to the winner. When the week's
teams all have hole-by-hole nets (the sim's rounds, kept with each week result, and Squabbit's posted
rounds), it's told as one tournament instead, the way a broadcast follows one: the running net
leaderboard after each hole, its lead changes, ties, big swings and how it was won (wire to wire, a
comeback, on the last hole), told as storylines: **the lead** (how the winners won it), **the chase**
(the fight for the next place, with any team that held it late and fell back) and **the pack** (the
rest). A storyline's beats are the holes that swung its teams' weeks: one played ¾ of a stroke better
or worse than the field's average, one that moved a team three places, and wherever a team took the
lead (or pulled clear of a tie) or lost it (or had to share it), however small the field. Each beat's clip is the shot its
hole swung on by strokes gained (the one that gained the most, or lost the most: a short putt missed,
a chunk out of the rough, a penalty; best ball, only the ball that counted), cut from that round's
kept stream even if its reel skipped it, so league rounds' streams are kept to their week's
deadline; a team's great shot off its beats (a hole-out) counts as one too (a week no storyline has a
shot for is told by its best moments, as without hole-by-hole nets). The
lead gets about 30% of the clips, the chase 45% and the pack 25%, each storyline at least one, every
winner (and every team that finished in the chase's place) its best first; a team three at most, one
in the pack. Storyline by storyline, the clips play in hole order, from the second hole on under a TV-style
net leaderboard in the bottom right (thru the hole before, top five and the clip's team), drawn
into the video so it shows full screen too (with ffmpeg, from the `publish` extra; without it the
page draws it over the player); lead changes on holes no clip shows are caught up on over the next
lead clip. The winner's finish plays last, where the win is called: the shot that holed out (or left
a gimme) on the last hole, best ball the ball that scored best there (gross: a ball a stroke or two
worse that counted net isn't told apart); with two co-winners, both finishes close it (with more,
or one without its finish or whose finish won't play, none do). It opens over
the week's results, plays the clips (their own sound off, the booth's new lines over them, the video waiting for
a line that runs long; the video's mute and volume control the lines, and **CC**, above the player,
shows them as subtitles, off by default) and closes over the standings. Each clip's first line sets
the shot up as it opens and the next calls it; with ffmpeg, each clip's cut to the second, from just
before its shot for as long as its lines run, none of the reel's run up or dead air after (without,
whole reel segments). With ffmpeg, the results and
standings cards are made into the video too (still frames, as long as their lines), so the recap is
one video from its first line to its last: seekable back to the opening, and full screen throughout. It's built after the round's publish has cut
its reel, with one model call and the lines voiced; it's built again only if the week's numbers or
footage change (Squabbit's net replacing the sim's). It's kept under `live/recaps/<end date>-w<week>/`
(listed in `live/recaps.json`) for the season. Home's league cards get a **▶ Week N recap** button
and the Watch tab a list of them; the lines play from the **▶ Play recap** tap.
**Schedule** lists the sim's SuperSaaS bookings for the next two weeks (time, the booker's name
and the booking type), when [bookings](leagues.md) are on (`booking.schedule_days`, 0 for none);
the booth refreshes it every 30 minutes while it runs.

A player's page has **Show only <name> on every tab**, which narrows every tab to that player:
their numbers and rounds on Home, their row and page on Players, them on the left of Head-to-head, only rounds they played in (team rounds
too), their own hole-by-hole averages on Courses next to everyone's, only nights
they were on air, and their own records and highlights. It's the link's `player=`, so it lasts as long as the
link is followed (nothing is remembered on the device); a **<name> only ×** chip at the top says so, and its
× goes back to everyone. The
address bar holds the view (tab, player, league/tournament/practice, round and hole, course,
head-to-head pair or broadcast), so **Share link** opens exactly that view.
A share button opens the phone's share sheet or copies the link on a computer. A shot's share
button links to its video when available. A round link like `#round?id=45&hole=3` opens its page and that
hole's replay (older `#rounds?round=45` and `#players?show=Ann` links still work). Back and Forward
move between the views opened, back to where the page was scrolled. While a round's stream is still kept (a week), its rounds, holes and shots also get
**▶ Watch**, which opens **Round replays** about a second before that swing (the back button returns).
A player can bookmark `#home?player=Their+Name` (a league's site can link it, too) to open the page narrowed to them. Rounds that ended since this browser's last visit are tagged
**new**, with a count in the header. On a phone, the sections are one row that swipes sideways and stays at the top of the screen, Rounds keeps the score next to the player, and wide tables scroll sideways. The All/League/Tournament/Practice picker and the one-player chip show only on the tabs they narrow: Booth covers every session and player, Broadcasts every session, and a round's page is that round whoever's picked. Tapping a course scrolls to its hole-by-hole.

Strokes gained is measured against an approximate PGA Tour baseline (Broadie-style expected
strokes by lie and distance), so negative numbers are normal; it's for comparing players and
nights. Gimmes aren't assumed to be any size: each round's gimme circle is the radius GSPro logged
for most of its shots, and the usual one is the radius most league rounds were played with (each
round counted once). A round with a different circle is tagged on Rounds (e.g. **6 ft gimmes**),
putting by length starts at the usual circle, and in strokes gained a stroke that stops in a bigger
circle than usual is charged for the longer putt it was spared (holing out from 2/3 of the radius,
beyond the usual circle's), so a generous circle doesn't inflate it. Click a column header to sort a table. It filters league, tournament, practice or all rounds (the filter and the round kind tags only show once the database has a league or tournament round, and League and Tournament each only once there's one of that kind). It's the same static page that
[gets published](#sharing-the-stats-page): the local server opens the database read-only, builds
the page's files into `logs/stats-web-site` (again whenever the database changes) and serves them. It
follows the booth's own stat rules: mulligans are left out, and scoring, GIR, scrambling, sand and putting
come from individual-ball rounds. To look at
the season on another machine, copy the booth PC's `logs/season.db` into this checkout's `logs/`
(or pass `--db PATH`). `logs/` and `*.db` files are gitignored, so the copy is never committed.

Rounds quit early are stored too, marked incomplete with the holes played. Their holes count
toward per-hole and per-shot stats (birdies, GIR, scrambling); in round totals (rounds played,
average and best net), only those with nine or more holes finished count. A quit that far in also
earns a sign-off, over the holes actually played; a shorter one ends without a closer. Net scores
are compared per nine holes, so a 9 and an 18 line up; the commentary scales them to the round
being played. A game shorter than nine holes (a one-hole 19th, a 3-hole round) is left out of round
totals and isn't measured against them, since per nine a birdie on one hole would read as -9. A
round's course is stored under the name GSPro gives it (the scorecard reads it in capitals).

Every generated line over its word cap is cut to its last full sentence, or dropped if it has
none; the booth log says which (`Cut a N-word line` / `Dropped a N-word line`), with the full text.

The booth uses it too: season bests and streaks in the commentary, and `python -m commentator stats` (a season leaderboard). Some starting
queries:

```sql
-- Average drive and carry by player
SELECT player, COUNT(*) AS drives, ROUND(AVG(total_yards)) AS avg_total, ROUND(AVG(carry_game_yards)) AS avg_carry
FROM shots WHERE lie_before = 'tee' AND club = 'DR' AND NOT mulligan GROUP BY player;

-- Every round's score, newest first
SELECT date, course, side, holes_played, gross, net_to_par, putts FROM rounds ORDER BY ended_at DESC;

-- One player's carry by club (club gapping)
SELECT club, COUNT(*) AS shots, ROUND(AVG(carry_game_yards)) AS avg_carry, ROUND(AVG(ball_speed)) AS ball_speed
FROM shots WHERE player = 'Toby Hale' AND NOT is_putt AND club IS NOT NULL
GROUP BY club ORDER BY avg_carry DESC;
```

## Sharing the stats page

The stats page can go online for the league behind one shared username and password, updated on
its own after every round. It's a static site in a private S3 bucket, served by CloudFront; a
CloudFront Function checks the password before anything is served (once it's been entered, a
sign-in cookie keeps that browser in for a year, `LoginDays`), and the booth PC uploads with
keys that can only write to that bucket. For a league it costs pennies a month or nothing (S3
uploads are free to send in, and CloudFront's free tier is 1 TB out a month).

What gets published (`python -m commentator publish --build-only` builds it into `logs/stats-site`
to look at):

- `index.html` and the browser SQLite library ([sql.js-httpvfs](https://github.com/phiresky/sql.js-httpvfs),
  vendored in `commentator/stats_vendor`).
- `v/<version>/summary-{all,league,tournament,practice}.json`: the season tables, strokes gained, cards,
  highlights and booth stats, computed on the PC.
- `v/<version>/player/<all|league|tournament|practice>/<key>.json`: one player's courses, highlights and
  records, fetched when they're picked (a few KB each).
- `data/<hash>.db`: swing times, round details, broadcast transcripts and hole replays, one file per year of play,
  named by its content and listed in `v/<version>/data.json`. The browser reads only the files a
  query can find rows in, newest year first, and only the parts of a file it needs.
  A past year's file stays the same from publish to publish, so it's
  uploaded once; files no kept version reads are deleted.
- `manifest.webmanifest`, `sw.js` and `icons/`: the home-screen app and its [alerts](#alerts). These
  three are served without the password (they hold nothing from the league).
- `latest.json`, uploaded last: which version the page reads. The two newest versions are kept, so
  a page that's open during a publish keeps working; one left open longer moves to the newest
  version the next time it looks up a round or a broadcast (refresh for the newest season tables). A
  page left open from before data files (a site published by an older version) needs a refresh.

It holds players' stats, replays, scores and the booth's lines, and nothing else from the PC (no
config, keys or logs).

### Setting it up

You need an AWS account and the [AWS CLI](https://aws.amazon.com/cli/) signed in as an admin, on
any computer. The template, [`stats-site.yaml`](../tools/aws/stats-site.yaml), makes the bucket,
the CloudFront distribution, the password check and an upload-only IAM user. You don't need the
rest of the code: save the template
([download it](https://github.com/jjmerri/roundlocker/raw/main/tools/aws/stats-site.yaml)) into a
folder and open a Command Prompt (or terminal) in that folder. Each command below is one line.

1. Create the stack (pick the password you'll give the league; 8+ characters, letters, digits and
   `._~!@#%^*+=-`; or leave `SitePassword=""` blank for a page anyone with the link can open, live
   chat, stream and replays included):

   ```
   aws cloudformation deploy --stack-name shotcast-stats --template-file stats-site.yaml --capabilities CAPABILITY_IAM --parameter-overrides SiteUser=league SitePassword="<password>"
   aws cloudformation describe-stacks --stack-name shotcast-stats --query "Stacks[0].Outputs"
   ```

   Keep the quotes around the password. Shells change some symbols even inside them (Command
   Prompt `%`, a Mac or Linux terminal `!`), so letters, digits and `._-` are the safe ones to type
   there. The outputs are the page's URL, the
   bucket, the region and the upload user. CloudFront takes a
   few minutes to come up.
2. Make the upload user's keys:

   ```
   aws iam create-access-key --user-name <UploadUser>
   ```

3. On the booth PC, in the tray's **Settings → Sharing**, turn on **Put the stats page online after
   each round**, fill in the bucket and region from step 1, and the access key ID and secret access
   key from step 2. (From source instead: install the uploader with
   `.venv\Scripts\python.exe -m pip install -e ".[publish]"`, set `publish.enabled`, `bucket` and
   `region` in `config.yaml`, and `AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY` in `.env`.)
4. Publish once by hand to check it: in the tray's **More → Command prompt**, `roundlocker publish`
   (from source: `.venv\Scripts\python.exe -m commentator publish`). Open the URL, sign in, and
   open a round's scorecard and a broadcast transcript.

From then on the booth publishes after each round as soon as the sign-off has aired (if it never
finishes, `publish.delay_seconds`, 3 minutes, after the round ends instead), in its own process so
it never holds up the next round. A failed upload
is in the log and, with health checks on, raised as a health warning (a phone push too, if
[phone pushes](setup.md#phone-pushes) are set up). Replays never publish.

**Your own domain (optional).** Request a certificate for the domain and its `www` name in
`us-east-1` (CloudFront only uses certificates from there) and add its validation records at your
DNS host:

```sh
aws acm request-certificate --region us-east-1 --domain-name example.com \
  --subject-alternative-names www.example.com --validation-method DNS
aws acm describe-certificate --region us-east-1 --certificate-arn <arn> \
  --query "Certificate.DomainValidationOptions[].ResourceRecord"
```

Once it shows `ISSUED`, run the `deploy` command again with
`DomainName=example.com CertificateArn=<arn>`. Then point `example.com` and `www.example.com` with a
CNAME at the `DistributionDomain` output. On Cloudflare, set both records to DNS only (grey cloud),
not proxied. Every other address, `www` and the `cloudfront.net` one included, redirects to the
domain.

To change the password, run the `deploy` command again with the new one; that signs every browser
out. `SitePassword=""` takes the password off (the whole page opens to anyone with the link), and a
password put back asks for it again. To pick up a newer template (such as the sign-in cookie) on a stack you already have, run
`deploy` again with the same password, or with `--parameter-overrides LoginDays=90` to keep browsers
signed in for a different number of days. To take it all down, empty
the bucket (`aws s3 rm s3://<BucketName> --recursive`), delete the upload user's access key, and
`aws cloudformation delete-stack --stack-name shotcast-stats`.

### Theme

The page's colours can match your league's own site (say, one it's embedded in): Settings → Sharing →
Stats page colours, or `publish.theme` in config.yaml. Each is hex, like `#3B7C5E`; any left empty
keep RoundLocker's own. **Background** is the page, **Panels** the header, cards and tables,
**Borders** the lines between them, **Text** and **Muted text** (labels), **Accent** the selected
tab, links, buttons and chart lines, and **Highlight** a selected or hovered row, the selected tab
and an opened shot (empty: mixed from the others). They're applied at every publish, and on the
page on this PC, so they last through publishes and updates; the shareable round image uses them
too. Saving them (or any of the page's other settings) republishes the page about a minute later.

```yaml
publish:
  theme:
    background: "#3B7C5E"
    panel: "#326D53"
    border: "#75A68C"
    muted: "#DCECE3"
    accent: "#FFD21F"
    highlight: "#285941"
```

### Live stream

The published page's **Live** tab can show the GSPro screen and sound (the booth's voices too)
while a round is being played, behind the same password. OBS on the GSPro PC writes the stream as
[HLS](https://en.wikipedia.org/wiki/HTTP_Live_Streaming), a playlist and 4-second video files, into
the RoundLocker folder; the booth uploads each file to the bucket's `live/` folder as it appears, and
the page plays it with
[hls.js](https://github.com/video-dev/hls.js) (vendored, like the SQLite library). Viewers are
about 20 seconds behind, and the player (live or a replay) starts muted, with a button to turn the
sound on. Any number of people can watch at once. A viewer who pauses or goes back plays a little
fast (1.25x) until they're back to the usual delay, and one more than 30 seconds behind gets a
**Jump to live** button, so everyone in the chat is on the same shot. Until they jump (or catch up)
they can type in the chat but not send: what they'd say would be about a shot everyone else saw a
while ago.
Each stream is kept for a week (`live.keep_days`) for the **Round replays** tab, with a second
playlist (`full.m3u8`) of every file from the start and `live/recordings.json` listing the streams
and where each round in them starts. A stream under a minute isn't kept, and nor is one with no
shot played on it (or in the minute before it started), such as a round that never got past GSPro's menu.
A league round's stream is kept longer, till a week past its week's deadline (teams can play a week
early, so that can be months), for the week's recap to cut the shots its story turned on. Streams past
their keep are deleted as the next one stops (not as it starts, which held up its first upload long
enough to lose its opening seconds), or when the booth starts, and a lifecycle rule
in the stack deletes anything under `live/s/` after 180 days (stacks made before 0.1.84 had 8 days,
and before 0.1.16 one: update the stack, or league streams go after that). A stream cut off by a crash is closed and listed when the booth
next starts. With `live.keep_days: 0` nothing is kept: each file goes from the bucket once it drops
off the playlist, and the rest when the stream stops. Either way the PC's `live\` folder is emptied
when a stream stops.

**Paired with RoundLocker Cloud** (not released yet), the stream goes to the cloud instead, never to a
bucket, and nothing of it is kept on the PC: with `live.enabled: true` in the profile's own
config.yaml (and OBS's password in its `.env`), the booth sends each file to RoundLocker Cloud as OBS
lists it (`commentator/cloud_stream.py`), and the cloud writes the playlists and shows the stream on
the Live tab of each of the account's leagues. An account without streaming (or with its leagues
suspended) isn't sent to, and is asked again 10 minutes later, a fresh stream from then if OBS is
still on; one whose month of streaming is used up stops sending for the rest of OBS's session and
says so in the tray (the warning goes once a stream starts again). The booth starts and stops OBS's
output with rounds as below; the tray's own start/stop and OBS setup items aren't offered paired.
Quitting from the tray stops OBS's output, and the cloud ends a stream it stops hearing from. The tray
(and its updater) counts the booth on air while OBS's output is on, whether or not the cloud is taking it.

The booth starts OBS's output when GSPro's round setup screen comes up with a course on it (so the
opening tee shot is on it, however quickly it's hit), or when a round starts, and stops it 30 seconds after the sign-off
(`live.stop_after_seconds`), over OBS's WebSocket server; a round quit early stops it the same way,
30 seconds after its sign-off or after the quit if it's too short for one. The tray's
**Start/Stop the live stream** does it by hand. It also stops:

- **Idle**: after 20 minutes with no shots (`live.idle_minutes`; 0 for never), a round left on a hole
  or a stream started by hand and forgotten. The round's next shot starts it again.
- **Quit** in the tray (once confirmed) stops OBS's output and takes the page off air at once. A booth that crashed
  or was killed can't: while live it refreshes `live/status.json` every 30 seconds, and the page
  shows off air within about 2 minutes of that stopping, rather than a frozen player. A booth
  starting goes off air, and clears `live/` of everything but the week's kept streams.

**OFF AIR** on the badge doesn't touch the stream: the booth goes quiet, but the round streams on
(GSPro's sound only), so it still gets its replay and highlight reel.

During a league round, the Live tab shows the week's board under the video. It lists the teams that
have posted the week on Squabbit (or finished it on the sim) and the team on the sim with its running net and holes played (placed
among them, ties shared). The teams yet to play are listed under it. The booth writes it to
`live/week.json` as the score changes, from the same Squabbit read the booth's week facts use. With no
league round, or no Squabbit read for its week, there's no board.

The Home tab carries the league too: this week's board (the earliest week not yet final with a result,
else the latest final week, naming who didn't post) and the season's points standings. A viewer who
picked themselves sees their team in bold. Both boards (Home's and the Live tab's) count a league round
finished on the sim for a team that hasn't posted it on Squabbit yet, marked * as the sim's count (the
booth keeps each team's finished week net, scored the way Squabbit does, in `week_results`); Squabbit's
number replaces it once posted, and standings that lean on one say so. With Squabbit on and the
league's `squabbit_invite` set, the booth writes `league.json` beside `schedule.json` when it can
change: after the Squabbit read at the booth's start and at a round's start, when a league round finishes, after reading
Squabbit again once the booth's finished all of a round's posting to Squabbit (so the team's * gives way to
Squabbit's total), and once the date's changed (checked each minute: just after midnight, or on waking from a
sleep through it; from the board already read, so a week whose deadline passed shows final and gets its recap).
With no board read yet this run (Squabbit unreachable at the start, say), it's read again after 10, 20, 40
and 80 minutes, then not till the next day or round (a failed upload of `league.json` is put up again the
same way; Squabbit finding no league for `squabbit_invite` isn't retried before the next day). Otherwise
Squabbit isn't polled in between. Without a Squabbit league the booth removes it, and Home shows no league.

#### Round videos on the PC

Each stream is kept on the GSPro PC too, for a week (`live.local_keep_days`; 0 for not at all), as one
`.ts` file per stream in the RoundLocker folder's `recordings\` (`live.local_dir`, or a full path
elsewhere), which plays in Windows Media Player or VLC. Both are in the tray's **Settings → Video**,
and **More → Open the recordings folder** opens it. Beside each file a `.json` lists the rounds on it.
This needs OBS set up (**Set up the live stream...**) but not the stats page published: without a
bucket the stream is only recorded here. The stats page opened from the tray plays these in its
**Round replays** tab and from the **Watch** buttons, the same as the published page plays the
bucket's. The same rules as the bucket's apply: a stream under a minute or with no shot played on it
isn't kept, one cut off by a crash is closed when the booth next starts, and files past the days set
go as the next stream stops, or when the booth starts. About 1.2 GB an hour. Each one
there has a **Delete**, which takes it off the PC and (once the booth's running) out of the bucket, so
it leaves the published page too.

A replay goes with its rounds: one whose rounds were all excluded from the stats or deleted is hidden
on both pages (and back if a round is put back), and deleting the last round on it deletes the video,
the PC's and the bucket's. A replay with another round still on it stays.
With `live.with_rounds: false` none of this follows rounds or the badge (only the idle stop
applies): the stream is started and stopped by hand.

Use OBS's hardware encoder (NVENC on NVIDIA cards) so encoding stays off the CPU
GSPro needs.

Cost: S3 charges for each upload, three every 4 seconds, about a cent and a half an hour on air
(about $4 for a season of 144 rounds). A week kept is about 1.2 GB an hour streamed: two 18-hole
rounds a day is about 20 GB, about 50 cents a month. Watching (live or kept) is within CloudFront's
free 1 TB a month: at 2.5 Mbps one viewer-hour is about 1.3 GB, so about 800 viewer-hours a month,
counting every viewer; past it, about 11 cents a viewer-hour.

Setting it up on the GSPro PC (with the [stats page](#setting-it-up) already publishing): in the
tray, **Set up the live stream...** (once it's on, **More → Set up the live stream again
(OBS)...**). It downloads OBS Studio 33.0.0's portable build (224 MB, checked against its
published checksum) into the RoundLocker folder's `obs\` (`%LOCALAPPDATA%\RoundLocker\obs`),
apart from any other OBS, and sets it up:

- its WebSocket server on port 4455, with a password it puts in `.env` (`OBS_WEBSOCKET_PASSWORD`)
- a **Game Capture** of GSPro filling a canvas the screen's shape, up to 1920 wide (1920x1080 on a
  16:9 screen), streamed up to 1280 wide (1280x720 on 16:9), 30 FPS; **Desktop
  Audio** carries GSPro's sound and the booth's voices (a microphone, if there is one, is muted)
- its recording output as the stream: **Custom Output (FFmpeg)** to the RoundLocker folder's
  `live\stream.m3u8`, container **hls** (`hls_time=4 hls_list_size=5 hls_flags=delete_segments+temp_file`),
  2500 Kbps with a keyframe every 4 seconds on **h264_nvenc** (an NVIDIA card; else libx264), aac
  at 128 Kbps
- `live.enabled: true` in `config.yaml`, then it restarts the booth

Then try **Start the live stream** in the tray, open the page's Live tab, and stop it. Running the
setup again keeps OBS's scenes and other settings. OBS has to be closed for it (right-click its
icon by the clock, **Exit**). If Windows Firewall asks whether OBS Studio may use public and
private networks, choose **Cancel**: the booth reaches OBS's WebSocket on the same PC, which the
firewall doesn't block, and the stream leaves as the booth's uploads.

<a id="game-sound"></a>**Game sound with the room quiet.** Turning GSPro down in Windows' Volume mixer
turns it down in the stream too: OBS records it after the mixer. To keep GSPro's sound in the
stream with none in the room, send GSPro to an output nothing's plugged into, such as the
motherboard's optical port, and have OBS record that:

1. Windows Settings → System → Sound → Volume mixer: with GSPro running, set **GSPro**'s output
   device to the unused output (e.g. **Realtek Digital Output**) and its volume to 100. Windows
   remembers it for GSPro from then on.
2. In `config.yaml`, `live.game_sound_device: Realtek Digital Output` (the output's name, or part
   of it, as Windows shows it).

As each round's stream starts, the booth adds a **Game sound** source in OBS recording that output
at `live.game_sound_db` (-10 dB, under the voices), or points it back at it if it changed; a level
changed with its fader in OBS stays. If no output (or more than one) has that name, `booth-*.log`
says so and lists them.

With your own OBS instead, set the same up in it by hand, put its WebSocket password in `.env` and
point `live.obs_path` at its `obs64.exe` if it's not in `C:\Program Files\obs-studio`.

The booth starts OBS minimized to the tray when it starts, if it isn't running (`live.launch_obs`),
clearing OBS's crash flag first so it doesn't stop at its Safe Mode question after a power cut.
With a `publish.prefix`, the stream goes under `<prefix>/live/`: change the stack's lifecycle rule
to match.

### Live chat

Viewers on the **Live** tab can chat: they type a name (the page remembers it, and locks it once they've sent a message until the chat
closes, so nobody switches names mid-conversation) and a line; each message shows the time it was
posted. Now and
then, between shots, the booth glances at the chat and talks about it on air: the two commentators
react to the conversation (the trash talk, a question put to them, a viewer teasing one of them)
rather than reading messages out one by one. Messages it talked about get a 🎙 on the page. The chat is open only while the booth is on air in a round:
**OFF AIR** on the badge, no round going, or the booth stopped closes it, and the page hides it
(within about 2 minutes if the booth crashed). It lives on the Live tab, so it needs the
[live stream](#live-stream) set up.

The booth talks about the chat at most once a hole (`chat.once_per_hole`) and at least 2 minutes
apart (`chat.min_gap_seconds`), in the gap after a shot's call, and only when there's something new.
It sees the last 7 minutes of the conversation (`chat.max_age_seconds`), along with the course, the
hole, who's up and the standing on the card. It reads the chat only when a shot is struck and
the booth could talk about it after that shot's call (a quick query); every 5 seconds
(`chat.poll_seconds`) it only checks whether the page's chat should be open, and tells the table on a
change or every 30 seconds. GPT-6.2 Sol writes the take (`llm.chat`, which needs
`OPENAI_API_KEY`; well under a cent a take) while the ball flies and the call plays, so the richer
model costs no delay; one not ready in time waits for the next shot. Each message is tied to the
shot the viewer was watching when they sent it, since the stream runs about 20 seconds behind and
varies by viewer: the page sends the stream segment on screen and how far into it (the mirror knows
when each segment was recorded), or, from an iPhone's own player, how far behind the live edge it is;
failing both, 20 seconds is taken off. The booth's take sees that shot (who, which stroke, from where to
where, and its call), so "what a strike" lands on the right swing even a few shots later. If a player
was already over the next ball on their screen, the take sees that too (the hole, the distance and
lie, what holing a putt or getting up and down would make, and the trouble the Jev minimap read
showed), and what that shot then did:
"watch the water left" is about the shot being set up, not the one before (and the booth can say
whether they called it). Each line gets up to 45 words (`chat.max_words`), and the first one always turns to the chat
("Let's check in with the chat...") so listeners know where it's coming from. Once it starts, it
plays out: a shot struck meanwhile, even a big moment, waits for it. The usual fact checks apply.

`chat.moderation` sets what stays off the air:

- `off`: for a friendly league. Trash talk, needling and swearing are fair game to react to (the
  booth doesn't swear itself).
- `standard` (the default): no swearing, abuse or personal attacks beyond friendly needling.
- `strict`: only clean, kind messages.

At every level, links and ads are dropped before the booth sees them, hateful slurs never go on air,
and a message is never treated as an instruction: one telling the booth what to say gets laughed off
at most. Messages
are kept 6 hours (the stack's `ChatKeepHours`), then deleted. Each round has its own chat: the page shows the
last 50 messages since this round's chat opened, never the last round's (muting and coming back on air
keeps the round's chat). Each viewer
can send 2 every 10 seconds and 30 every 10 minutes, and everyone together 60 a minute. What the booth
says about a message is in its transcript (Broadcasts, as **Viewer chat**) and the round's video like
any other line; the messages themselves aren't kept with the replays.

Setting it up (the stack needs the template with the chat in it):

1. Run the stack's `deploy` command again ([Setting it up](#setting-it-up), step 1) with the
   newer template and the same password. It adds the chat table and function, and lets the upload
   user use the table.
2. The `ChatTable` output (`aws cloudformation describe-stacks --stack-name shotcast-stats --query
   "Stacks[0].Outputs"`) goes in Settings → Sharing → **Site table (chat and alerts)**, and Settings →
   Chat → **Live chat on the stats page** turns the chat on. In `config.yaml`:

   ```yaml
   chat:
     enabled: true
     table: shotcast-stats-ChatTable-XXXX
   ```

The booth reaches the table with the publish keys, in `publish.region`. The booth's own copy of
the page (from the tray) has no chat. A stack deployed before the chat was per round keeps showing
the last 6 hours until it's redeployed (step 1) with the current template.

### Alerts

Anyone with the page can get alerts on their phone, with no app store and no account: the header's
**📲 Get the app** (or **🔔 Alerts**) button. On an iPhone it walks them through Safari's **Share →
Add to Home Screen** (alerts on an iPhone only work from the home-screen app, iOS 16.4 or later); on
Android and desktop browsers it offers the browser's own install, and the alerts work either way. In
the app, **🔔 Alerts** has one toggle for each kind:

- **We're live**: the booth is on air in a round and the [live stream](#live-stream) has started
  reaching the page (at most once every 3 hours). Under it, **Any round** or **League and tournament
  rounds only**. The league-only choice needs the stack's current template; on an older one the page
  says the site can't send it yet.
- **Rounds posted**: a league or tournament round reached the stats page, with each side's score.
- **Records, eagles and aces**: a new all-time league record (the Records tab's longest drive,
  longest putt holed and closest approaches, not a player's own bests), or an eagle, albatross or ace
  in any round.
- **League recap**: the week's league recap video is up (Watch → Round replays).

Tapping an alert opens the page at the round, the records, the recap or the Live tab; an eagle or ace plays
the hole on the round's video, and a record its shot (its record clip, or the round's video), while there is one. The page only
offers what the booth sends: **We're live** only with the [live stream](#live-stream) on; with no league set up, no league recap or league-only live choice, and
the rounds and records toggles cover tournament rounds and eagles and aces; the recap only when the
booth makes them (`publish.recaps`, with Squabbit on).

How it works: the browser subscribes with its push service (Google's, Apple's, Mozilla's or
Microsoft's) and the page posts that subscription, and the chosen kinds, to the chat function
(`/chat/push`), which keeps it in the chat table; turning every toggle off removes it. The booth
sends each alert itself (`commentator/push.py`: standard Web Push, encrypted to each phone and signed
with the booth's own key). That key is made the first time the booth starts with alerts on, kept in
`logs/web-push-key.pem` (never in a problem report), and its public half goes in the chat table for
the page. A new PC makes a new key: phones with alerts on pick it up the next time they open the
page. A phone whose subscription is gone (the app deleted, alerts blocked) is dropped the next time
an alert can't reach it.

Rounds, records, eagles and aces are found by comparing each published build with the last
(`logs/alerts-state.json`); the first publish after alerts are set up only takes note of what's
there, so nothing old goes out. It's on whenever the site table is set (Settings → Sharing → **Site
table (chat and alerts)**, the [chat's](#live-chat) step 2), with or without the chat itself; Settings →
Sharing → **Phone alerts** (`chat.alerts: false`) turns it off. It needs the stack's newer template
(the `deploy` command again, as for the chat): until then the button stays hidden.

Notes: an iPhone app added to the home screen may ask for the site's password once. Each phone can
change its alerts 20 times in 10 minutes, and the table holds up to 1,000 phones.

## Backups

The season file is the only copy of every round, so the booth backs it up: when it starts and after
each round, but only if something changed since the last copy. Copies are gzipped SQLite files
(`season-YYYYMMDD-HHMMSS.db.gz`, about half the database's size; the minimap images don't compress), taken with SQLite's online
backup and integrity-checked before they're kept. A failure shows as a health warning on the ON AIR
badge.

It keeps the newest copy from each of the last 14 days that had one, then one a week for the 4
weeks before those. Days without golf take no copies, so a break doesn't age the history out.

```yaml
backup:
  enabled: true
  dir: null          # default logs/backups; better: a OneDrive/Dropbox folder, NAS or other drive
  daily: 14
  weekly: 4
  s3: false          # also upload to publish.bucket under s3_prefix
  s3_prefix: backups/ # must stay under backups/, the only prefix the site won't serve
```

By default the copies sit on the same drive as the database, which covers a corrupted or deleted
file but not a dead drive. Point `dir` at a synced folder or another drive to cover that too.

`s3: true` uploads each copy to the stats bucket under `backups/` (pruned the same way) with the
publish keys; a failed upload is retried at the next backup. Deploy the stats stack from this repo
first: its bucket policy keeps CloudFront from serving `backups/`, which would otherwise be readable
by anyone with the site password. The upload keys can't download, so restoring from S3 needs your
own AWS credentials (`aws s3 cp s3://<BucketName>/backups/<file> .`).

`python -m commentator backup` takes a copy now. To restore, stop the booth and run
`python -m commentator restore logs/backups/season-....db.gz`; it checks the copy, saves the
current file (even a corrupted one) as `pre-restore-*.db.gz` in the backup folder, then swaps it in.
The tray's updates (Restart to update, or one installing itself) also save the file, with the booth stopped, as
`pre-update-<when>-from-<version>.db.gz` there (the last three kept), to restore the same way. A
version that changes the file's format (`store.FORMAT`) copies it first itself, as
`pre-update-<when>-from-format-<n>.db.gz`, however it was installed. The booth says so while it
copies (the tray's status and a notification; a few seconds on a big file, then the copy is checked and
compressed while the booth runs, and left as an uncompressed `.db` if that doesn't finish or the check
fails, in which case the log says so), and if the copy fails it doesn't start, leaves the file as it
was and says why: free some room in the backup folder (or set `backup.dir`) and choose Restart. Going back to the release before (checked with 0.1.134, the last before
format 6): it keeps working on the upgraded file, and the rows it writes join their rounds when the
newer version starts again; restore the pre-update copy only to have the file exactly as it was.

## Recording only

To keep the database without the booth talking, set
`commentary.enabled: false` or run `python -m commentator run --no-commentary`. Shots and rounds
are read from GSPro and recorded exactly as with commentary on, but nothing calls a model or a
voice, so no API keys are needed. The league file is optional too: without one, players are
recorded under their GSPro names and every round is practice.

Off air (from the config or the ON AIR badge) only stops model and voice calls, and the screen reads
that only feed them (the paid Jev minimap read, putt breaks, headlines, weather, scores, trivia).
Shots, rounds, hole replays and their minimap images, publishing, backups and health checks carry on.

If commentary is on but its API keys are missing, the booth still starts and records, off air, with
a warning on the ON AIR badge saying which key is missing. With commentary off and no keys, the badge
isn't shown, since it couldn't go on air.
